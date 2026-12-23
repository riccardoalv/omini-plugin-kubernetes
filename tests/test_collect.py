import json
import logging

import pytest
from omini_sdk import Config, PluginError
from omini_sdk.plugin import Plugin

from omini_kubernetes.collect import collect, quantity, wait_s
from omini_kubernetes.collect import test as connection_test

from .conftest import TOKEN


def by_key(devices):
    return {d.key: d for d in devices}


def kinds(devices, model):
    return [d for d in devices if d.model == model]


# --- nodes --------------------------------------------------------------------------


def test_nodes_are_the_machines_on_the_map(k8s, cfg):
    devices = by_key(collect(cfg))
    cp = devices["k8s:node:k3s-01"]
    assert cp.name == "k3s-01" and cp.role == "server" and cp.vendor == "Kubernetes"
    # No MAC in the API: Omini merges it by its address into the machine.
    assert cp.host == "192.168.1.52" and cp.macs is None
    assert cp.ips == ["192.168.1.52", "2001:db8:1::52"]
    assert cp.model is None  # the machine's own model is not Kubernetes' to say
    assert cp.os_version == "Ubuntu 24.04.1 LTS"
    assert cp.cpu_count == 4 and cp.mem_total_bytes == 16318588 * 1024
    [kubelet] = cp.services
    assert kubelet.name == "kubelet" and kubelet.running is True and kubelet.enabled is True
    assert kubelet.description == (
        "v1.31.4+k3s1 · control-plane, etcd, master · containerd://1.7.23-k3s2"
        " · kernel 6.8.0-49-generic"
    )


def test_a_worker_with_pressure_and_a_node_that_stopped_reporting(k8s, cfg):
    devices = by_key(collect(cfg))
    worker = devices["k8s:node:k3s-02"].services[0]
    assert worker.running is True
    assert "· worker · disk pressure ·" in worker.description
    lost = devices["k8s:node:k3s-03"]
    assert lost.os_version == "Debian GNU/Linux 12 (bookworm)"
    assert lost.services[0].running is False  # Ready: Unknown
    assert "status unknown · cordoned" in lost.services[0].description


@pytest.mark.parametrize(
    ("value", "number"),
    [
        ("4", 4),
        ("16318588Ki", 16318588 * 1024),
        ("8Gi", 8 * 2**30),
        ("1G", 10**9),
        ("2500m", None),
        ("", None),
        (None, None),
    ],
)
def test_quantities(value, number):
    assert quantity(value) == number


# --- pods -------------------------------------------------------------------------------


def test_pods_hang_under_the_node_that_runs_them(k8s, cfg):
    devices = by_key(collect(cfg))
    grafana = devices["k8s:pod:monitoring/grafana"]
    assert grafana.name == "grafana"  # its Deployment: stable across rollouts
    assert grafana.model == "Kubernetes pod" and grafana.vendor == "Kubernetes"
    assert grafana.os_version == "docker.io/grafana/grafana:11.4.0"
    # The pod IP is private to the cluster: never the pod's address on the map.
    assert grafana.host is None and grafana.ips is None and grafana.macs is None
    [nb] = grafana.neighbors
    assert (nb.protocol, nb.remote_key, nb.remote_name, nb.remote_ip) == (
        "other",
        "k8s:node:k3s-02",
        "k3s-02",
        "192.168.1.53",
    )
    assert nb.remote_platform == "Kubernetes"
    ct = grafana.container
    assert (ct.name, ct.image, ct.stack, ct.state) == (
        "grafana",
        "docker.io/grafana/grafana:11.4.0",
        "monitoring",
        "running",
    )
    assert ct.ports is None  # it publishes nothing on its node
    # The pod itself, for the panel of the app it merges into.
    assert (ct.instance, ct.ip, ct.health, ct.restarts) == (
        "grafana-6d8f7b9c5d-q4r7t",
        "10.42.1.6",
        "ready",
        0,
    )
    assert ct.started_at.isoformat() == "2026-11-02T10:14:07+00:00"
    svc = grafana.services[0]  # then the URL its Ingress publishes
    assert (svc.name, svc.running) == ("grafana", True)
    assert svc.description == "docker.io/grafana/grafana:11.4.0 · ready · 10.42.1.6"


def test_every_pod_has_a_node(k8s, cfg):
    devices = collect(cfg)
    nodes = {d.key for d in devices if d.key.startswith("k8s:node:")}
    pods = kinds(devices, "Kubernetes pod")
    assert len(pods) == 12  # the ServiceLB pods are left out
    for p in pods:
        [nb] = p.neighbors
        assert nb.remote_key in nodes, p.key


def test_an_older_omini_gets_no_pod_facts(k8s, cfg, monkeypatch):
    # An Omini before 1.14 rejects the Container fields it does not know.
    from omini_sdk.models import Container

    fields = {k: v for k, v in Container.model_fields.items() if k not in POD_FACTS}
    monkeypatch.setattr(Container, "model_fields", fields)
    ct = by_key(collect(cfg))["k8s:pod:monitoring/grafana"].container
    assert all(getattr(ct, k) is None for k in POD_FACTS)


POD_FACTS = ("instance", "ip", "health", "restarts", "started_at")


def test_completed_evicted_and_unscheduled_pods_are_left_out(k8s, cfg):
    keys = {d.key for d in kinds(collect(cfg), "Kubernetes pod")}
    assert not any("helm-install-" in k for k in keys)  # Job pods that completed
    assert "k8s:pod:media/jellyfin#2" not in keys  # evicted (the running one is "jellyfin")
    assert "k8s:pod:media/jellyfin" in keys
    assert not any("report-builder" in k for k in keys)  # pending, on no node yet


def test_replicas_and_daemonsets_get_stable_keys(k8s, cfg):
    devices = by_key(collect(cfg))
    # Two replicas of one Deployment on one node.
    assert devices["k8s:pod:apps/whoami"].name == "whoami"
    assert devices["k8s:pod:apps/whoami#2"].name == "whoami.2"
    # A DaemonSet's pod is one per node.
    d = devices["k8s:pod:monitoring/node-exporter@k3s-01"]
    assert d.name == "node-exporter" and d.neighbors[0].remote_key == "k8s:node:k3s-01"
    # A StatefulSet's pods have stable names of their own.
    assert devices["k8s:pod:homeassistant/home-assistant-0"].name == "home-assistant-0"


def test_a_crashing_pod_says_why(k8s, cfg):
    pod = by_key(collect(cfg))["k8s:pod:apps/broken-api"]
    assert pod.container.state == "CrashLoopBackOff"
    api, shipper = pod.services[:2]
    assert api.running is False
    assert api.description == (
        "ghcr.io/acme-lab/broken-api:2.3.1 · CrashLoopBackOff · 14 restarts (last: Error)"
        " · 10.42.2.4"
    )
    assert shipper.running is True and shipper.name == "log-shipper"


def test_a_pod_being_deleted_is_terminating(k8s, cfg):
    assert by_key(collect(cfg))["k8s:pod:apps/old-site"].container.state == "terminating"


def test_ports_published_on_the_node(k8s, cfg):
    devices = by_key(collect(cfg))
    # The host network: every container port is the node's.
    ha = devices["k8s:pod:homeassistant/home-assistant-0"]
    assert [p.port for p in ha.container.ports] == [8123]
    assert ha.neighbors[0].local_port == "host"
    assert ha.services[0].description.endswith(" · host network")


def test_a_host_port(k8s, cfg):
    whoami = next(
        p
        for p in k8s.routes["/api/v1/pods"]["items"]
        if p["metadata"]["name"] == "whoami-5d8c7b6f9-b8d4k"
    )
    whoami["spec"]["containers"][0]["ports"][0]["hostPort"] = 8088
    ct = by_key(collect(cfg))["k8s:pod:apps/whoami"].container
    [port] = ct.ports
    assert (port.port, port.protocol, port.target_port) == (8088, "tcp", 80)


def test_a_load_balancer_is_published_by_the_pods_behind_it(k8s, cfg):
    devices = by_key(collect(cfg))
    # k3s's ServiceLB pods forward the node's 80 and 443 to Traefik: plumbing
    # of the Service, not shown (each would double the app).
    assert not any("svclb-" in k for k in devices)
    # Traefik publishes them, on the load balancer's addresses (every node).
    traefik = devices["k8s:pod:kube-system/traefik"]
    assert traefik.neighbors[0].remote_ip == "192.168.1.53"
    ct = traefik.container
    assert [(p.port, p.protocol, p.target_port) for p in ct.ports] == [
        (80, "tcp", 8000),
        (443, "tcp", 8443),
    ]
    assert ct.addresses == ["192.168.1.52"]  # besides its own node's


def test_system_pods_are_shown_by_default_and_can_be_hidden(k8s, cfg):
    assert any(d.container.stack == "kube-system" for d in kinds(collect(cfg), "Kubernetes pod"))
    cfg = Config({**cfg, "system_pods": False})
    pods = kinds(collect(cfg), "Kubernetes pod")
    assert pods and all(p.container.stack != "kube-system" for p in pods)


# --- Ingress and IngressRoute URLs ----------------------------------------------------------


def urls(device):
    """The URLs an Ingress or IngressRoute publishes to a pod, by name."""
    return {s.name: s for s in device.services or [] if "://" in s.name}


def test_an_ingress_url_is_a_service_of_the_pod_behind_it(k8s, cfg):
    devices = collect(cfg)
    # No device of its own: the pod stays one container under its node.
    assert not [d for d in devices if d.key.startswith("k8s:app:")]
    grafana = by_key(devices)["k8s:pod:monitoring/grafana"]
    assert grafana.neighbors[0].remote_key == "k8s:node:k3s-02"
    assert grafana.container.ports is None  # reached through the Ingress, not its node
    # Ingress → Service grafana (port "service") → EndpointSlice → the pod.
    [url] = urls(grafana).values()
    assert (url.name, url.running) == ("https://grafana.home.lan/", True)
    assert url.description == "Ingress monitoring/grafana → service grafana"
    assert grafana.services[0].name == "grafana"  # its containers come first


def test_every_host_of_a_service_is_on_its_pod(k8s, cfg):
    jellyfin = by_key(collect(cfg))["k8s:pod:media/jellyfin"]
    assert list(urls(jellyfin)) == ["http://watch.example.net/", "https://jellyfin.home.lan/"]


def test_an_ingressroute_with_two_hosts_on_both_replicas(k8s, cfg):
    devices = by_key(collect(cfg))
    for key in ("k8s:pod:apps/whoami", "k8s:pod:apps/whoami#2"):
        found = urls(devices[key])
        assert list(found) == ["http://who.home.lan/", "http://whoami.home.lan/"], key
        assert all(
            s.description == "IngressRoute apps/whoami → service whoami" for s in found.values()
        )


def test_a_url_is_down_while_its_pod_is_not_ready(k8s, cfg):
    pod = by_key(collect(cfg))["k8s:pod:apps/broken-api"]
    [url] = urls(pod).values()
    assert (url.name, url.running) == ("http://api.home.lan/v2", False)


def test_a_pod_that_publishes_ports_keeps_them_and_gets_its_url(k8s, cfg):
    # Home Assistant is on the host network: still the app the scan finds on
    # its node's port 8123, now with the URL its Ingress publishes.
    ha = by_key(collect(cfg))["k8s:pod:homeassistant/home-assistant-0"]
    assert [p.port for p in ha.container.ports] == [8123]
    assert list(urls(ha)) == ["https://ha.home.lan/"]


def test_urls_without_pods_of_their_own_are_left_out(k8s, cfg):
    found = {(d.key, u) for d in collect(cfg) for u in urls(d)}
    assert {u for _, u in found} == {
        "http://api.home.lan/v2",
        "http://watch.example.net/",
        "http://who.home.lan/",
        "http://whoami.home.lan/",
        "https://grafana.home.lan/",
        "https://ha.home.lan/",
        "https://jellyfin.home.lan/",
    }
    # docs: an ExternalName Service; ghost.home.lan: no such Service; the
    # Traefik dashboard: a TraefikService.


def test_without_endpointslices_the_selector_picks_the_pods(k8s, cfg):
    k8s.errors["/apis/discovery.k8s.io/"] = 403
    devices = by_key(collect(cfg))
    assert list(urls(devices["k8s:pod:monitoring/grafana"])) == ["https://grafana.home.lan/"]
    assert urls(devices["k8s:pod:apps/whoami"]) and urls(devices["k8s:pod:apps/whoami#2"])


def test_hidden_system_pods_take_their_urls_along(k8s, cfg):
    k8s.routes["/apis/traefik.io/v1alpha1/ingressroutes"]["items"].append(
        {
            "metadata": {"name": "dns", "namespace": "kube-system"},
            "spec": {
                "entryPoints": ["web"],
                "routes": [
                    {
                        "match": "Host(`dns.home.lan`)",
                        "kind": "Rule",
                        "services": [{"name": "kube-dns", "port": 9153}],
                    }
                ],
            },
        }
    )

    def dns(devices):
        return [d.key for d in devices if "http://dns.home.lan/" in urls(d)]

    assert dns(collect(cfg)) == ["k8s:pod:kube-system/coredns"]
    assert dns(collect(Config({**cfg, "system_pods": False}))) == []


# --- what is missing or refused -------------------------------------------------------


def test_missing_traefik_crds_are_no_error(k8s, cfg, caplog):
    del k8s.routes["/apis/traefik.io/v1alpha1/ingressroutes"]
    with caplog.at_level(logging.WARNING, logger="omini_sdk"):
        devices = by_key(collect(cfg))
    assert "/apis/traefik.containo.us/v1alpha1/ingressroutes" in k8s.paths()
    assert not urls(devices["k8s:pod:apps/whoami"])  # it came from an IngressRoute
    assert urls(devices["k8s:pod:monitoring/grafana"])
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_ingressroutes_of_the_older_api_group(k8s, cfg):
    k8s.routes["/apis/traefik.containo.us/v1alpha1/ingressroutes"] = k8s.routes.pop(
        "/apis/traefik.io/v1alpha1/ingressroutes"
    )
    assert urls(by_key(collect(cfg))["k8s:pod:apps/whoami"])


def test_the_same_ingressroute_in_both_groups_is_one(k8s, cfg):
    k8s.routes["/apis/traefik.containo.us/v1alpha1/ingressroutes"] = k8s.routes[
        "/apis/traefik.io/v1alpha1/ingressroutes"
    ]
    assert len(urls(by_key(collect(cfg))["k8s:pod:apps/whoami"])) == 2


def test_refused_optional_reads_are_listed_by_the_connection_test(k8s, cfg):
    k8s.errors["/apis/traefik.io/"] = 403
    k8s.errors["/apis/networking.k8s.io/"] = 403
    msg = connection_test(cfg)
    assert msg.startswith("Connected to Kubernetes v1.31.4+k3s1: 3 nodes, 12 pods")
    assert (
        "Not allowed: list ingresses.networking.k8s.io (the omini ClusterRole in the README)" in msg
    )
    assert "list ingressroutes.traefik.io" in msg


def test_without_pods_the_nodes_are_still_read(k8s, cfg):
    k8s.errors["/api/v1/pods"] = 403
    devices = collect(cfg)
    assert [d.key for d in devices] == ["k8s:node:k3s-01", "k8s:node:k3s-02", "k8s:node:k3s-03"]


def test_nodes_are_essential(k8s, cfg):
    k8s.errors["/api/v1/nodes"] = 403
    with pytest.raises(PluginError, match="may not list nodes: apply the omini ClusterRole"):
        collect(cfg)


def test_a_wrong_token_says_so(k8s, cfg):
    k8s.token = "another-token"
    with pytest.raises(PluginError, match="the Kubernetes API rejected the token"):
        collect(cfg)
    with pytest.raises(PluginError, match="rejected the token"):
        connection_test(cfg)


def test_the_token_never_reaches_logs_or_errors(k8s, cfg, caplog):
    run = Plugin()
    run.collect(collect)
    run.test(connection_test)
    request = {"protocol": 1, "config": dict(cfg), "state_dir": "/tmp/state"}
    k8s.errors["/apis/traefik.io/"] = 403
    k8s.errors["/api/v1/services"] = 500
    with caplog.at_level(logging.DEBUG):
        ok, _ = run.handle(json.dumps({**request, "action": "collect"}))
        k8s.token = "rotated"
        failed, _ = run.handle(json.dumps({**request, "action": "test"}))
    assert "devices" in ok and "error" in failed
    assert TOKEN not in json.dumps(ok) and TOKEN not in json.dumps(failed)
    text = caplog.text + "".join(str(r.args) for r in caplog.records)
    assert TOKEN not in text and TOKEN[:20] not in text
    # Sent only as the bearer token.
    assert k8s.calls[0].headers["authorization"] == f"Bearer {TOKEN}"


def test_a_token_with_a_line_break_inside_is_refused_without_repeating_it(k8s):
    bad = TOKEN[:40] + "\nX-Evil: 1"
    with pytest.raises(PluginError) as e:
        collect(Config({"url": "https://192.168.1.52:6443", "token": bad}))
    assert TOKEN[:40] not in str(e.value)
    assert not k8s.calls


def test_the_address_and_token_are_required(k8s):
    with pytest.raises(PluginError, match="required"):
        collect(Config({"url": "https://192.168.1.52:6443"}))
    with pytest.raises(PluginError, match="required"):
        collect(Config({"token": TOKEN}))


def test_lists_are_read_in_pages(k8s, cfg):
    k8s.page = 4
    devices = collect(cfg)
    assert len(kinds(devices, "Kubernetes pod")) == 12
    pod_reads = [r for r in k8s.calls if r.url.path == "/api/v1/pods"]
    assert len(pod_reads) == 5  # 18 pods, 4 a page
    assert pod_reads[1].url.params["continue"] == "4"
    assert all(r.url.params["limit"] == "500" for r in pod_reads)


def test_only_reads(k8s, cfg):
    collect(cfg)
    connection_test(cfg)
    assert {r.method for r in k8s.calls} == {"GET"}


def test_connection_test(k8s, cfg):
    assert connection_test(cfg) == (
        "Connected to Kubernetes v1.31.4+k3s1: 3 nodes, 12 pods (4 in kube-system), "
        "1 not on a node yet, 7 URLs on 6 pods from 6 Ingresses and 2 IngressRoutes"
    )


def test_not_a_kubernetes_api(k8s, cfg):
    k8s.errors["/version"] = 404
    with pytest.raises(PluginError, match="does not look like a Kubernetes API"):
        connection_test(cfg)


def test_timeouts():
    assert wait_s(Config({})) == 15
    assert wait_s(Config({"timeout_s": 1})) == 5
    assert wait_s(Config({"timeout_s": 600})) == 120


def test_the_sdk_accepts_the_devices(k8s, cfg):
    run = Plugin()
    run.collect(collect)
    response, code = run.handle(
        json.dumps({"protocol": 1, "action": "collect", "config": dict(cfg), "state_dir": "/tmp/s"})
    )
    assert code == 0 and len(response["devices"]) == 3 + 12
