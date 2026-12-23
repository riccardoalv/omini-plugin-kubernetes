"""Where web apps are published: the hosts of each Ingress and Traefik
IngressRoute, the Service behind each, and whether it is served over TLS."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Host(`a.example.com`), Host(`a`, `b`) (Traefik v2) and HostHeader(...),
# not negated (!Host(...)). HostRegexp and HostSNI name no single host.
HOST_RULE = re.compile(r"(?<![!\w])Host(?:Header)?\s*\(([^)]*)\)")
QUOTED = re.compile(r"`([^`]*)`|\"([^\"]*)\"")

# Traefik's entry point that k3s (and Traefik's Helm chart) serve over TLS.
TLS_ENTRY_POINTS = {"websecure", "https"}


@dataclass(frozen=True)
class Route:
    """One host (and path) published for one port of one Service."""

    namespace: str
    host: str
    path: str
    tls: bool
    service: str
    port: int | str | None  # the Service's port: its number or its name
    source: str  # "Ingress media/jellyfin", "IngressRoute apps/whoami"

    @property
    def url(self) -> str:
        scheme = "https" if self.tls else "http"
        path = self.path if self.path not in ("", "/") else "/"
        return f"{scheme}://{self.host}{path}"


def match_hosts(rule: str) -> list[str]:
    """The hosts a Traefik rule matches, in order:
    "Host(`a`) || Host(`b`) && PathPrefix(`/x`)" → ["a", "b"]."""
    out: list[str] = []
    for m in HOST_RULE.finditer(rule or ""):
        for q in QUOTED.finditer(m.group(1)):
            host = (q.group(1) if q.group(1) is not None else q.group(2) or "").strip().lower()
            if host and host not in out:
                out.append(host)
    return out


def match_path(rule: str) -> str:
    """The first PathPrefix(`/x`) or Path(`/x`) of a rule, else ""."""
    m = re.search(r"(?<![!\w])Path(?:Prefix)?\s*\(\s*[`\"]([^`\"]*)[`\"]", rule or "")
    return m.group(1) if m else ""


def port_of(backend_port: Any) -> int | str | None:
    """An Ingress backend's {number} or {name}, or an IngressRoute's port."""
    if isinstance(backend_port, dict):
        backend_port = backend_port.get("number") or backend_port.get("name")
    if isinstance(backend_port, bool):
        return None
    if isinstance(backend_port, int):
        return backend_port
    if isinstance(backend_port, str) and backend_port.strip():
        s = backend_port.strip()
        return int(s) if s.isdigit() else s
    return None


def lb_host(ingress: dict[str, Any]) -> str:
    """Where an Ingress without a host answers: its load balancer's address."""
    for lb in ((ingress.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []:
        if isinstance(lb, dict) and (lb.get("hostname") or lb.get("ip")):
            return str(lb.get("hostname") or lb.get("ip"))
    return ""


def ingress_tls(ingress: dict[str, Any], host: str) -> bool:
    """TLS for that host: listed under spec.tls (an entry without hosts
    covers every host), or Traefik's annotations asking for it."""
    for t in (ingress.get("spec") or {}).get("tls") or []:
        if not isinstance(t, dict):
            continue
        hosts = [str(h).lower() for h in t.get("hosts") or []]
        if not hosts or host in hosts:
            return True
    notes = (ingress.get("metadata") or {}).get("annotations") or {}
    if str(notes.get("traefik.ingress.kubernetes.io/router.tls", "")).lower() == "true":
        return True
    points = str(notes.get("traefik.ingress.kubernetes.io/router.entrypoints", ""))
    return any(p.strip().split("@")[0] in TLS_ENTRY_POINTS for p in points.split(","))


def ingress_routes(ingress: dict[str, Any]) -> list[Route]:
    """The routes of an Ingress (networking.k8s.io/v1)."""
    meta = ingress.get("metadata") or {}
    spec = ingress.get("spec") or {}
    ns, name = str(meta.get("namespace") or "default"), str(meta.get("name") or "")
    source = f"Ingress {ns}/{name}"
    out: list[Route] = []

    def add(host: str, path: str, backend: Any) -> None:
        svc = (backend or {}).get("service") if isinstance(backend, dict) else None
        if not isinstance(svc, dict) or not svc.get("name"):
            return  # a resource backend: no Service
        host = host.strip().lower() or lb_host(ingress)
        if not host or "*" in host:
            return  # no address to show, or a wildcard
        out.append(
            Route(
                namespace=ns,
                host=host,
                path=path,
                tls=ingress_tls(ingress, host),
                service=str(svc["name"]),
                port=port_of(svc.get("port")),
                source=source,
            )
        )

    for rule in spec.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        host = str(rule.get("host") or "")
        paths = ((rule.get("http") or {}).get("paths")) or []
        for p in paths:
            if isinstance(p, dict):
                add(host, str(p.get("path") or ""), p.get("backend"))
        if not paths and spec.get("defaultBackend"):
            add(host, "", spec.get("defaultBackend"))
    if not spec.get("rules") and spec.get("defaultBackend"):
        add("", "", spec.get("defaultBackend"))
    return out


def ingressroute_routes(obj: dict[str, Any]) -> list[Route]:
    """The routes of a Traefik IngressRoute (traefik.io or
    traefik.containo.us): each Host() of each route, to each Service (a
    TraefikService, such as the dashboard's api@internal, names no pods)."""
    meta = obj.get("metadata") or {}
    spec = obj.get("spec") or {}
    ns, name = str(meta.get("namespace") or "default"), str(meta.get("name") or "")
    points = {str(p).split("@")[0] for p in spec.get("entryPoints") or []}
    tls = spec.get("tls") is not None or bool(points & TLS_ENTRY_POINTS)
    out: list[Route] = []
    for route in spec.get("routes") or []:
        if not isinstance(route, dict) or str(route.get("kind") or "Rule") != "Rule":
            continue
        rule = str(route.get("match") or "")
        hosts, path = match_hosts(rule), match_path(rule)
        for svc in route.get("services") or []:
            if not isinstance(svc, dict) or str(svc.get("kind") or "Service") != "Service":
                continue
            if not svc.get("name"):
                continue
            for host in hosts:
                out.append(
                    Route(
                        namespace=str(svc.get("namespace") or ns),
                        host=host,
                        path=path,
                        tls=tls,
                        service=str(svc["name"]),
                        port=port_of(svc.get("port")),
                        source=f"IngressRoute {ns}/{name}",
                    )
                )
    return out
