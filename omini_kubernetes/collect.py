"""Turns Kubernetes API answers into Omini devices: one per cluster node
(merged by its address into the machine already on the map), one per pod,
hung under the node that runs it, and one per Service an Ingress or a
Traefik IngressRoute publishes, hung under the pods that serve it.

A pod is a container (Device.container) without an address of its own:
its pod IP is private to the cluster, like a Docker bridge address, and a
pod on the host network shares its node's. A pod that publishes ports on its
node (hostPort, or the host network) is the app the network scan finds
there, as a Docker container is. An app published through an Ingress is a
container too, whose port is the Ingress port (443 with TLS, else 80) and
whose host is the pod that serves it, so Omini draws it as an app below
that pod, named and drawn after the pod's image."""

from __future__ import annotations

import ipaddress
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from omini_sdk import Config, Device, Neighbor, PluginError, Service, log
from omini_sdk import optional as sdk_optional
from omini_sdk.http import settings as http_settings
from omini_sdk.models import Container, ContainerPort

from omini_kubernetes.client import Client, Forbidden, NotFound, Unavailable
from omini_kubernetes.routes import Route, ingress_routes, ingressroute_routes

T = TypeVar("T")

VENDOR = "Kubernetes"
SYSTEM_NAMESPACES = {"kube-system"}

NODES = "/api/v1/nodes"
PODS = "/api/v1/pods"
SERVICES = "/api/v1/services"
SLICES = "/apis/discovery.k8s.io/v1/endpointslices"
INGRESSES = "/apis/networking.k8s.io/v1/ingresses"
# Traefik's CRDs: traefik.io (v2.10 and later), traefik.containo.us (older).
INGRESSROUTES = (
    "/apis/traefik.io/v1alpha1/ingressroutes",
    "/apis/traefik.containo.us/v1alpha1/ingressroutes",
)

ROLE_LABEL = "node-role.kubernetes.io/"
# The pods k3s's ServiceLB (klipper-lb) runs on every node for a LoadBalancer
# Service carry the Service's name in this label.
SERVICE_LB = "svccontroller.k3s.cattle.io/svcname"
PRESSURE = {
    "MemoryPressure": "memory pressure",
    "DiskPressure": "disk pressure",
    "PIDPressure": "PID pressure",
    "NetworkUnavailable": "network unavailable",
}

QUANTITY = re.compile(r"^(\d+(?:\.\d+)?)([a-zA-Z]*)$")
UNITS = {
    "": 1,
    "k": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
}


def wait_s(cfg: Config) -> float:
    """How long to wait for each answer: the "timeout_s" field (the SDK's
    default, 15 s), kept within 5 to 120 s."""
    return float(min(max(http_settings(cfg)["timeout"], 5), 120))


def client_from(cfg: Config) -> Client:
    url, token = cfg.str("url"), cfg.str("token")
    if not url.strip() or not token.strip():
        raise PluginError("the API address and the ServiceAccount token are required")
    return Client(
        url,
        token,
        ca=cfg.str("ca_cert"),
        **{**http_settings(cfg), "timeout": wait_s(cfg)},
    )


def optional(what: str, missing: list[str], fn: Callable[[], T], default: T) -> T:
    return sdk_optional(what, fn, default, missing=missing)


# --- parsing helpers -------------------------------------------------------


def address(ip: Any) -> str | None:
    """A usable address in its short form (IPv6 too), else None."""
    if not isinstance(ip, str) or not ip.strip():
        return None
    try:
        a = ipaddress.ip_address(ip.strip())
    except ValueError:
        return None
    if a.is_loopback or a.is_link_local or a.is_unspecified or a.is_multicast:
        return None
    return a.compressed


def quantity(value: Any) -> int | None:
    """A Kubernetes quantity ("16318588Ki", "4", "8Gi") as a number."""
    m = QUANTITY.match(str(value or "").strip())
    if not m or m.group(2) not in UNITS:
        return None
    return int(float(m.group(1)) * UNITS[m.group(2)])


def meta(obj: dict[str, Any]) -> dict[str, Any]:
    return obj.get("metadata") or {}


def ns_name(obj: dict[str, Any]) -> tuple[str, str]:
    m = meta(obj)
    return str(m.get("namespace") or "default"), str(m.get("name") or "")


def image_name(image: Any) -> str | None:
    """The image without its digest ("grafana:11@sha256:…" → "grafana:11")."""
    name = str(image or "").split("@", 1)[0].strip()
    return name or None


def plural(n: int, word: str) -> str:
    if n == 1:
        return f"{n} {word}"
    return f"{n} {word}{'es' if word.endswith('s') else 's'}"


# --- nodes -------------------------------------------------------------------------


@dataclass
class Node:
    """What a pod needs to know about the node that runs it."""

    key: str
    name: str
    address: str | None


def node_key(name: str) -> str:
    return f"k8s:node:{name}"


def node_ips(node: dict[str, Any]) -> list[str]:
    """Its InternalIP addresses, then its ExternalIP ones; IPv4 first."""
    out: list[str] = []
    for kind in ("InternalIP", "ExternalIP"):
        for a in (node.get("status") or {}).get("addresses") or []:
            if isinstance(a, dict) and a.get("type") == kind:
                ip = address(a.get("address"))
                if ip and ip not in out:
                    out.append(ip)
    internal = [ip for ip in out if is_internal(node, ip)]
    return sorted(internal, key=lambda ip: ":" in ip) + [ip for ip in out if ip not in internal]


def is_internal(node: dict[str, Any], ip: str) -> bool:
    return any(
        isinstance(a, dict) and a.get("type") == "InternalIP" and address(a.get("address")) == ip
        for a in (node.get("status") or {}).get("addresses") or []
    )


def node_roles(node: dict[str, Any]) -> list[str]:
    """control-plane, etcd, master... from its node-role labels; else worker."""
    labels = meta(node).get("labels") or {}
    roles = sorted(k[len(ROLE_LABEL) :] for k in labels if k.startswith(ROLE_LABEL))
    return [r for r in roles if r] or ["worker"]


def condition(obj: dict[str, Any], kind: str) -> str | None:
    for c in (obj.get("status") or {}).get("conditions") or []:
        if isinstance(c, dict) and c.get("type") == kind:
            return str(c.get("status") or "")
    return None


def kubelet_service(node: dict[str, Any]) -> Service:
    """The node's kubelet: its version, roles, runtime and kernel; running
    when the node is Ready."""
    info = (node.get("status") or {}).get("nodeInfo") or {}
    ready = condition(node, "Ready")
    parts = [str(info.get("kubeletVersion") or ""), ", ".join(node_roles(node))]
    if ready != "True":
        parts.append("not ready" if ready == "False" else "status unknown")
    parts += [label for kind, label in PRESSURE.items() if condition(node, kind) == "True"]
    if (node.get("spec") or {}).get("unschedulable"):
        parts.append("cordoned")
    if info.get("containerRuntimeVersion"):
        parts.append(str(info["containerRuntimeVersion"]))
    if info.get("kernelVersion"):
        parts.append(f"kernel {info['kernelVersion']}")
    return Service(
        name="kubelet",
        description=" · ".join(p for p in parts if p) or None,
        running=ready == "True",
        enabled=True,
    )


def node_device(node: dict[str, Any]) -> Device:
    """A cluster node: the machine it runs on, found on the map by its
    address (Kubernetes exposes no MAC address)."""
    name = str(meta(node).get("name") or "")
    ips = node_ips(node)
    info = (node.get("status") or {}).get("nodeInfo") or {}
    capacity = (node.get("status") or {}).get("capacity") or {}
    cpus = quantity(capacity.get("cpu"))
    return Device(
        key=node_key(name),
        name=name,
        host=ips[0] if ips else None,
        role="server",
        vendor=VENDOR,
        os_version=str(info.get("osImage") or "") or None,
        cpu_count=cpus or None,
        mem_total_bytes=quantity(capacity.get("memory")),
        ips=ips or None,
        services=[kubelet_service(node)],
    )


# --- pods -----------------------------------------------------------------------------


def owner(pod: dict[str, Any]) -> tuple[str, str]:
    """The controller of a pod: (kind, name), a ReplicaSet named after its
    Deployment ("grafana-6d8f7b9c5d" → Deployment grafana)."""
    for ref in meta(pod).get("ownerReferences") or []:
        if not isinstance(ref, dict) or not ref.get("controller"):
            continue
        kind, name = str(ref.get("kind") or ""), str(ref.get("name") or "")
        if kind == "ReplicaSet":
            pod_hash = str((meta(pod).get("labels") or {}).get("pod-template-hash") or "")
            if pod_hash and name.endswith("-" + pod_hash):
                return "Deployment", name[: -len(pod_hash) - 1]
        return kind, name
    return "", ""


def skipped(pod: dict[str, Any]) -> bool:
    """A pod that is no longer there: completed (a Job's, or any that
    succeeded), a failed Job's, or evicted."""
    status = pod.get("status") or {}
    phase = status.get("phase")
    if phase == "Succeeded":
        return True
    return phase == "Failed" and (owner(pod)[0] == "Job" or status.get("reason") == "Evicted")


def workload(pod: dict[str, Any]) -> str:
    """The name that stays across restarts and rollouts: its Deployment's,
    DaemonSet's or (its pods have stable names) the pod's own."""
    kind, name = owner(pod)
    if kind in ("Deployment", "ReplicaSet", "DaemonSet", "ReplicationController") and name:
        return name
    return ns_name(pod)[1]


def statuses(pod: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(s.get("name")): s
        for s in (pod.get("status") or {}).get("containerStatuses") or []
        if isinstance(s, dict)
    }


def pod_state(pod: dict[str, Any]) -> str | None:
    """Its state as kubectl shows it: Terminating, a container's waiting or
    terminated reason (CrashLoopBackOff, ImagePullBackOff), else its phase."""
    if meta(pod).get("deletionTimestamp"):
        return "terminating"
    status = pod.get("status") or {}
    if status.get("reason"):
        return str(status["reason"])
    for s in statuses(pod).values():
        state = s.get("state") or {}
        for kind in ("waiting", "terminated"):
            reason = (state.get(kind) or {}).get("reason")
            if reason and reason != "Completed":
                return str(reason)
    phase = str(status.get("phase") or "")
    return phase.lower() or None


def pod_facts(pod: dict[str, Any], pod_name: str, ip: str) -> dict[str, Any]:
    """What an app's panel shows of the pod behind it, for an Omini whose
    Container knows these fields (an older one rejects them): the pod's own
    name, its readiness, the restarts of its containers, its address and when
    it started."""
    status = pod.get("status") or {}
    counts = [s.get("restartCount") for s in statuses(pod).values()]
    facts = {
        "instance": pod_name,
        "ip": ip if ip and ip != "host network" else None,
        "health": "ready" if pod_ready(pod) else "not ready",
        "restarts": sum(c for c in counts if isinstance(c, int)) if counts else None,
        "started_at": status.get("startTime") or None,
    }
    return {k: v for k, v in facts.items() if v is not None and k in Container.model_fields}


def container_service(spec: dict[str, Any], status: dict[str, Any], ip: str) -> Service:
    """One of the pod's containers: its image, readiness, restarts and the
    pod's address."""
    state = status.get("state") or {}
    running = "running" in state
    parts = [image_name(spec.get("image") or status.get("image")) or ""]
    if running:
        parts.append("ready" if status.get("ready") else "not ready")
    else:
        reason = (state.get("waiting") or state.get("terminated") or {}).get("reason")
        parts.append(str(reason or "not running"))
    restarts = status.get("restartCount")
    if isinstance(restarts, int) and restarts > 0:
        last = ((status.get("lastState") or {}).get("terminated") or {}).get("reason")
        parts.append(plural(restarts, "restart") + (f" (last: {last})" if last else ""))
    if ip:
        parts.append(ip)
    return Service(
        name=str(spec.get("name") or ""),
        description=" · ".join(p for p in parts if p) or None,
        running=running,
    )


def published(pod: dict[str, Any]) -> list[ContainerPort]:
    """The ports a pod publishes on its node: hostPort, or every container
    port of a pod on the host network."""
    spec = pod.get("spec") or {}
    host_network = bool(spec.get("hostNetwork"))
    seen: dict[tuple[int, str], ContainerPort] = {}
    for c in spec.get("containers") or []:
        for p in (c or {}).get("ports") or []:
            if not isinstance(p, dict):
                continue
            target = p.get("containerPort")
            port = p.get("hostPort") or (target if host_network else None)
            if not isinstance(port, int) or not 0 < port < 65536:
                continue
            proto = str(p.get("protocol") or "TCP").lower()
            seen.setdefault(
                (port, proto),
                ContainerPort(
                    port=port,
                    protocol=proto if proto in ("tcp", "udp", "sctp") else None,
                    target_port=target if isinstance(target, int) and target != port else None,
                ),
            )
    return [seen[k] for k in sorted(seen)]


@dataclass
class Pod:
    """A pod reported as a device, with what an app needs to hang from it."""

    raw: dict[str, Any]
    key: str
    name: str
    node: Node
    device: Device | None = None
    ready: bool = False
    publishes: bool = False
    labels: dict[str, str] = field(default_factory=dict)


def pod_keys(pods: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """A stable (key, name) for each pod, by its workload: a Deployment's
    pods are named after it, a second replica "grafana.2" (by node, then pod
    name); a DaemonSet's pod is one per node."""
    by_workload: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for p in pods:
        kind = owner(p)[0]
        ns = ns_name(p)[0]
        name = workload(p)
        if kind == "DaemonSet":
            name = f"{name}@{(p.get('spec') or {}).get('nodeName')}"
        by_workload[(ns, name)].append(p)
    out: dict[int, tuple[str, str]] = {}
    for (ns, name), group in by_workload.items():
        group.sort(key=lambda p: (str((p.get("spec") or {}).get("nodeName")), ns_name(p)[1]))
        for i, p in enumerate(group, start=1):
            shown = name.split("@", 1)[0] + (f".{i}" if i > 1 else "")
            key = f"k8s:pod:{ns}/{name}" + (f"#{i}" if i > 1 else "")
            out[id(p)] = (key, shown)
    return [out[id(p)] for p in pods]


def pod_ready(pod: dict[str, Any]) -> bool:
    return condition(pod, "Ready") == "True"


def pod_device(pod: dict[str, Any], key: str, name: str, node: Node) -> Device:
    spec = pod.get("spec") or {}
    status = pod.get("status") or {}
    ns, pod_name = ns_name(pod)
    host_network = bool(spec.get("hostNetwork"))
    ip = "host network" if host_network else (address(status.get("podIP")) or "")
    st = statuses(pod)
    containers = [c for c in spec.get("containers") or [] if isinstance(c, dict)]
    services = [container_service(c, st.get(str(c.get("name")), {}), ip) for c in containers]
    image = image_name(containers[0].get("image")) if containers else None
    return Device(
        key=key,
        name=name,
        role="server",
        vendor=VENDOR,
        model="Kubernetes pod",
        os_version=image,
        services=services or None,
        neighbors=[
            Neighbor(
                local_port="host" if host_network else "eth0",
                protocol="other",
                remote_name=node.name,
                remote_key=node.key,
                remote_ip=node.address,
                remote_platform=VENDOR,
            )
        ],
        container=Container(
            **{
                k: v
                for k, v in {
                    "name": name,  # the workload: the app the scan finds is named after it
                    "image": image,
                    "stack": ns,
                    "state": pod_state(pod),
                    "ports": published(pod),
                }.items()
                if v not in (None, "", [])
            },
            **pod_facts(pod, pod_name, ip),
        ),
    )


# --- apps (Ingress, IngressRoute) ---------------------------------------------------


@dataclass
class Backend:
    """The pods behind one port of one Service, and the port they serve on."""

    pods: list[Pod]
    target: int | None


def service_port(svc: dict[str, Any], want: int | str | None) -> dict[str, Any] | None:
    ports = [p for p in (svc.get("spec") or {}).get("ports") or [] if isinstance(p, dict)]
    for p in ports:
        if want is None or p.get("port") == want or p.get("name") == want:
            return p
    return None


def container_port_named(pod: dict[str, Any], name: str) -> int | None:
    for c in (pod.get("spec") or {}).get("containers") or []:
        for p in (c or {}).get("ports") or []:
            if isinstance(p, dict) and p.get("name") == name:
                port = p.get("containerPort")
                return port if isinstance(port, int) else None
    return None


def selected(svc: dict[str, Any], pods: list[Pod]) -> list[Pod]:
    """The pods a Service's selector picks (a Service without one names none)."""
    selector = (svc.get("spec") or {}).get("selector") or {}
    if not selector:
        return []
    ns = ns_name(svc)[0]
    return [
        p
        for p in pods
        if ns_name(p.raw)[0] == ns and all(p.labels.get(k) == v for k, v in selector.items())
    ]


def backend(
    namespace: str,
    service: str,
    want: int | str | None,
    services: dict[tuple[str, str], dict[str, Any]],
    slices: dict[tuple[str, str], list[dict[str, Any]]],
    pods: dict[tuple[str, str], Pod],
) -> Backend | None:
    """Service → its EndpointSlices (or, without them, its selector) → pods,
    for one of its ports (its number or name; None: its first)."""
    svc = services.get((namespace, service))
    if svc is None or (svc.get("spec") or {}).get("type") == "ExternalName":
        return None
    port = service_port(svc, want)
    if port is None and want is not None:
        return None
    port_name = str((port or {}).get("name") or "")
    target: int | None = None
    found: list[Pod] = []
    rows = slices.get((namespace, service))
    if rows is not None:
        for sl in rows:
            numbers = [
                p.get("port")
                for p in sl.get("ports") or []
                if isinstance(p, dict) and str(p.get("name") or "") == port_name
            ]
            if numbers and isinstance(numbers[0], int):
                target = target or numbers[0]
            for ep in sl.get("endpoints") or []:
                ref = (ep or {}).get("targetRef") or {}
                if ref.get("kind") != "Pod":
                    continue
                pod = pods.get((str(ref.get("namespace") or namespace), str(ref.get("name"))))
                if pod is not None and all(pod is not f for f in found):
                    found.append(pod)
    else:
        all_pods = list(pods.values())
        found = selected(svc, all_pods)
    if target is None and port is not None:
        tp = port.get("targetPort", port.get("port"))
        if isinstance(tp, int):
            target = tp
        elif isinstance(tp, str) and found:
            target = container_port_named(found[0].raw, tp)
    return Backend(pods=found, target=target) if found else None


def serving_image(pods: list[Pod], target: int | None) -> str | None:
    """The image of the container that listens on the target port, else the
    pod's first container's."""
    for p in pods:
        containers = [c for c in (p.raw.get("spec") or {}).get("containers") or [] if c]
        for c in containers:
            if target and any(
                isinstance(x, dict) and x.get("containerPort") == target
                for x in c.get("ports") or []
            ):
                return image_name(c.get("image"))
        if containers:
            return image_name(containers[0].get("image"))
    return None


def app_devices(
    routes: list[Route],
    services: dict[tuple[str, str], dict[str, Any]],
    slices: dict[tuple[str, str], list[dict[str, Any]]],
    pods: dict[tuple[str, str], Pod],
) -> list[Device]:
    """One app per Service an Ingress or IngressRoute publishes, hung under
    the pods that serve it (the ready ones first)."""
    grouped: dict[tuple[str, str], list[Route]] = defaultdict(list)
    for r in routes:
        grouped[(r.namespace, r.service)].append(r)
    out: list[Device] = []
    for (ns, svc_name), rs in sorted(grouped.items()):
        b = None
        for r in rs:
            b = backend(r.namespace, r.service, r.port, services, slices, pods)
            if b is not None:
                break
        if b is None:
            log.info("%s: no pods behind service %s/%s", rs[0].source, ns, svc_name)
            continue
        if any(p.publishes for p in b.pods):
            # It is already the app the scan finds on its node's port.
            log.info("service %s/%s: its pods publish ports on their node", ns, svc_name)
            continue
        hosts = list(dict.fromkeys(r.host for r in rs))  # as the routes list them
        urls = sorted({r.url for r in rs})
        tls = any(r.tls for r in rs)
        image = serving_image(b.pods, b.target)
        ready = sum(1 for p in b.pods if p.ready)
        port = 443 if tls else 80
        order = sorted(b.pods, key=lambda p: (not p.ready, p.key))
        sources = sorted({r.source for r in rs})
        out.append(
            Device(
                key=f"k8s:app:{ns}/{svc_name}",
                name=hosts[0],
                role="server",
                vendor=VENDOR,
                model="Kubernetes ingress",
                os_version=image,
                services=[
                    Service(
                        name=url,
                        description=f"{', '.join(sources)} → service {svc_name}",
                        running=ready > 0,
                    )
                    for url in urls
                ],
                neighbors=[
                    Neighbor(
                        local_port="https" if tls else "http",
                        protocol="other",
                        remote_name=p.name,
                        remote_key=p.key,
                        remote_platform=VENDOR,
                    )
                    for p in order
                ],
                container=Container(
                    name=", ".join(hosts),
                    image=image,
                    stack=ns,
                    state="running" if ready else "not ready",
                    replicas=len(b.pods),
                    running=ready,
                    ports=[
                        ContainerPort(
                            port=port,
                            protocol="tcp",
                            target_port=b.target if b.target and b.target != port else None,
                        )
                    ],
                ),
            )
        )
    return out


def lb_addresses(svc: dict[str, Any]) -> list[str]:
    """The addresses a LoadBalancer Service answers on (its status)."""
    out = []
    for lb in ((svc.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []:
        ip = address((lb or {}).get("ip")) if isinstance(lb, dict) else None
        if ip and ip not in out:
            out.append(ip)
    return sorted(out, key=lambda ip: (":" in ip, ipaddress.ip_address(ip)))


def balanced(
    services: dict[tuple[str, str], dict[str, Any]],
    slices: dict[tuple[str, str], list[dict[str, Any]]],
    pods: dict[tuple[str, str], Pod],
) -> None:
    """A LoadBalancer Service's ports are published by the pods behind it,
    on its load balancer's addresses (k3s's ServiceLB: every node's), as a
    Swarm service through its routing mesh: Omini shows the pod as the app
    the scan finds on those ports, on any of those addresses."""
    for (ns, name), svc in sorted(services.items()):
        spec = svc.get("spec") or {}
        where = lb_addresses(svc)
        if spec.get("type") != "LoadBalancer" or not where:
            continue
        for port in spec.get("ports") or []:
            number = (port or {}).get("port")
            if not isinstance(number, int):
                continue
            b = backend(ns, name, number, services, slices, pods)
            proto = str(port.get("protocol") or "TCP").lower()
            for pod in b.pods if b else []:
                ct = pod.device.container if pod.device else None
                if ct is None:
                    continue
                have = list(ct.ports or [])
                if any(p.port == number and (p.protocol or "tcp") == proto for p in have):
                    continue
                have.append(
                    ContainerPort(
                        port=number,
                        protocol=proto if proto in ("tcp", "udp", "sctp") else None,
                        target_port=b.target if b.target and b.target != number else None,
                    )
                )
                addresses = sorted(
                    set(ct.addresses or []) | {ip for ip in where if ip != pod.node.address},
                    key=lambda ip: (":" in ip, ipaddress.ip_address(ip)),
                )
                ct.ports = sorted(have, key=lambda p: (p.port, p.protocol or ""))
                ct.addresses = addresses or None
                pod.publishes = True


# --- a collection ------------------------------------------------------------------


@dataclass
class Cluster:
    devices: list[Device]
    nodes: int = 0
    pods: int = 0
    system: int = 0
    unscheduled: int = 0
    apps: int = 0
    ingresses: int = 0
    ingressroutes: int = 0
    missing: list[str] = field(default_factory=list)


def read_nodes(c: Client) -> list[dict[str, Any]]:
    """The cluster's nodes. Essential: without them nothing hangs anywhere."""
    try:
        return c.list(NODES)
    except Forbidden as e:
        raise PluginError(
            "the token may not list nodes: apply the omini ClusterRole and its "
            "binding from the README"
        ) from e
    except NotFound as e:
        raise PluginError(f"{c.base} does not look like a Kubernetes API (no {NODES})") from e


def read_ingressroutes(c: Client, missing: list[str]) -> list[dict[str, Any]]:
    """Traefik's IngressRoutes of both API groups (a cluster without Traefik's
    CRDs answers 404: nothing to read); the same object in both is read once."""
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for path in INGRESSROUTES:
        group = path.split("/")[2]
        for obj in optional(f"IngressRoutes ({group})", missing, lambda p=path: c.list(p), []):
            seen.setdefault(ns_name(obj), obj)
    return [seen[k] for k in sorted(seen)]


def read_cluster(c: Client, cfg: Config) -> Cluster:
    missing: list[str] = []
    system_pods = cfg.bool("system_pods", True)
    nodes_raw = sorted(read_nodes(c), key=lambda n: str(meta(n).get("name")))
    nodes: dict[str, Node] = {}
    devices: list[Device] = []
    for n in nodes_raw:
        d = node_device(n)
        nodes[d.name] = Node(key=d.key, name=d.name, address=d.host)
        devices.append(d)

    raw_pods = optional("pods", missing, lambda: c.list(PODS), [])
    cluster = Cluster(devices=devices, nodes=len(nodes), missing=missing)
    shown: list[dict[str, Any]] = []
    for p in raw_pods:
        if skipped(p):
            continue
        if SERVICE_LB in (meta(p).get("labels") or {}):
            # k3s's ServiceLB: plumbing of its Service, whose ports are the
            # pods behind it (see balanced); shown, it doubles every app.
            continue
        if not system_pods and ns_name(p)[0] in SYSTEM_NAMESPACES:
            continue
        if str((p.get("spec") or {}).get("nodeName") or "") not in nodes:
            cluster.unscheduled += 1  # pending: not on a node yet
            continue
        shown.append(p)
    shown.sort(key=lambda p: ns_name(p))
    pods: dict[tuple[str, str], Pod] = {}
    for p, (key, name) in zip(shown, pod_keys(shown), strict=True):
        node = nodes[str((p.get("spec") or {}).get("nodeName"))]
        device = pod_device(p, key, name, node)
        pods[ns_name(p)] = Pod(
            raw=p,
            key=key,
            name=name,
            node=node,
            device=device,
            ready=pod_ready(p),
            publishes=bool(device.container and device.container.ports),
            labels={str(k): str(v) for k, v in (meta(p).get("labels") or {}).items()},
        )
        cluster.pods += 1
        cluster.system += ns_name(p)[0] in SYSTEM_NAMESPACES
    devices += [p.device for p in pods.values() if p.device is not None]
    if not pods:
        return cluster

    services = {ns_name(s): s for s in optional("Services", missing, lambda: c.list(SERVICES), [])}
    by_service: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    slice_rows = optional("EndpointSlices", missing, lambda: c.list(SLICES), None)
    for sl in slice_rows or []:
        svc = (meta(sl).get("labels") or {}).get("kubernetes.io/service-name")
        if svc:
            by_service[(ns_name(sl)[0], str(svc))].append(sl)
    # Without EndpointSlices, the Services' selectors pick the pods.
    slices = {k: by_service.get(k, []) for k in services} if slice_rows is not None else {}
    balanced(services, slices, pods)

    ingresses = optional("Ingresses", missing, lambda: c.list(INGRESSES), [])
    ingressroutes = read_ingressroutes(c, missing)
    routes = [r for i in ingresses for r in ingress_routes(i)]
    routes += [r for i in ingressroutes for r in ingressroute_routes(i)]
    cluster.ingresses, cluster.ingressroutes = len(ingresses), len(ingressroutes)
    apps = app_devices(routes, services, slices, pods)
    cluster.apps = len(apps)
    devices += apps
    return cluster


# --- plugin entry points -----------------------------------------------------------


def collect(cfg: Config) -> list[Device]:
    c = client_from(cfg)
    try:
        cluster = read_cluster(c, cfg)
        if cluster.missing:
            log.warning("not allowed: %s", "; ".join(sorted(set(cluster.missing))))
        return cluster.devices
    finally:
        c.close()


def test(cfg: Config) -> str:
    c = client_from(cfg)
    try:
        try:
            version = c.get("/version")
        except (Forbidden, NotFound) as e:
            raise PluginError(f"{c.base} does not look like a Kubernetes API (no version)") from e
        except Unavailable as e:
            if e.status is None:  # out of reach, or no answer in time
                raise
            raise PluginError(f"{c.base} does not look like a Kubernetes API (no version)") from e
        if not isinstance(version, dict) or not version.get("gitVersion"):
            raise PluginError(f"{c.base} does not look like a Kubernetes API (no version)")
        cluster = read_cluster(c, cfg)
        msg = f"Connected to Kubernetes {version['gitVersion']}: {plural(cluster.nodes, 'node')}"
        msg += f", {plural(cluster.pods, 'pod')}"
        if cluster.system:
            msg += f" ({cluster.system} in kube-system)"
        if cluster.unscheduled:
            msg += f", {cluster.unscheduled} not on a node yet"
        msg += f", {plural(cluster.apps, 'app')} published by "
        msg += plural(cluster.ingresses, "Ingress")
        msg += f" and {plural(cluster.ingressroutes, 'IngressRoute')}"
        if cluster.missing:
            msg += ". Not allowed: " + "; ".join(sorted(set(cluster.missing)))
        return msg
    finally:
        c.close()
