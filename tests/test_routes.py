import json

import pytest

from omini_kubernetes.routes import (
    ingress_routes,
    ingressroute_routes,
    match_hosts,
    match_path,
)

from .conftest import FIXTURES


def fixture(name):
    return json.loads((FIXTURES / name).read_text())["items"]


@pytest.mark.parametrize(
    ("rule", "hosts"),
    [
        ("Host(`a.home.lan`)", ["a.home.lan"]),
        ("Host(`a.home.lan`) || Host(`b.home.lan`)", ["a.home.lan", "b.home.lan"]),
        ("Host(`a`) || Host(`b`) && PathPrefix(`/api`)", ["a", "b"]),
        ("Host(`a.lan`, `b.lan`)", ["a.lan", "b.lan"]),  # Traefik v2: several in one
        ('Host("quoted.lan")', ["quoted.lan"]),
        ("(Host(`A.Home.Lan`)) && Headers(`X-Env`, `prod`)", ["a.home.lan"]),
        ("HostHeader(`legacy.lan`)", ["legacy.lan"]),
        ("Host(`a`) || Host(`a`)", ["a"]),
        ("!Host(`not.this`) && PathPrefix(`/`)", []),
        ("HostRegexp(`^.+\\.home\\.lan$`)", []),
        ("HostSNI(`*`)", []),
        ("PathPrefix(`/`)", []),
        ("", []),
    ],
)
def test_traefik_rule_hosts(rule, hosts):
    assert match_hosts(rule) == hosts


def test_traefik_rule_path():
    assert match_path("Host(`a`) && PathPrefix(`/dashboard`)") == "/dashboard"
    assert match_path("Host(`a`)") == ""


def test_ingress_hosts_paths_and_tls():
    by_name = {
        i["metadata"]["name"]: i for i in fixture("apis__networking.k8s.io__v1__ingresses.json")
    }
    [grafana] = ingress_routes(by_name["grafana"])
    assert (grafana.host, grafana.tls, grafana.url) == (
        "grafana.home.lan",
        True,
        "https://grafana.home.lan/",
    )
    assert (grafana.service, grafana.port) == ("grafana", "service")  # a named port
    assert grafana.source == "Ingress monitoring/grafana"

    # TLS for one host only; host names are lowercased.
    jellyfin = {r.host: r for r in ingress_routes(by_name["jellyfin"])}
    assert jellyfin["jellyfin.home.lan"].url == "https://jellyfin.home.lan/"
    assert jellyfin["watch.example.net"].url == "http://watch.example.net/"
    assert jellyfin["watch.example.net"].port == 8096

    # Traefik's annotation asks for TLS without a tls section.
    [ha] = ingress_routes(by_name["home-assistant"])
    assert ha.tls is True

    [api] = ingress_routes(by_name["broken-api"])
    assert api.url == "http://api.home.lan/v2"


def test_an_ingress_without_a_host_is_its_load_balancer_address():
    ing = {
        "metadata": {"name": "web", "namespace": "default"},
        "spec": {"defaultBackend": {"service": {"name": "web", "port": {"number": 80}}}},
        "status": {"loadBalancer": {"ingress": [{"ip": "192.168.1.52"}]}},
    }
    [r] = ingress_routes(ing)
    assert (r.host, r.url, r.service, r.port) == ("192.168.1.52", "http://192.168.1.52/", "web", 80)


def test_wildcards_and_resource_backends_are_skipped():
    ing = {
        "metadata": {"name": "x", "namespace": "default"},
        "spec": {
            "rules": [
                {
                    "host": "*.home.lan",
                    "http": {
                        "paths": [
                            {
                                "path": "/",
                                "backend": {"service": {"name": "web", "port": {"number": 80}}},
                            }
                        ]
                    },
                },
                {
                    "host": "static.home.lan",
                    "http": {
                        "paths": [
                            {
                                "path": "/",
                                "backend": {
                                    "resource": {
                                        "apiGroup": "k8s.example.com",
                                        "kind": "Bucket",
                                        "name": "b",
                                    }
                                },
                            }
                        ]
                    },
                },
            ]
        },
    }
    assert ingress_routes(ing) == []


def test_ingressroutes():
    by_name = {
        i["metadata"]["name"]: i for i in fixture("apis__traefik.io__v1alpha1__ingressroutes.json")
    }
    whoami = ingressroute_routes(by_name["whoami"])
    assert [r.url for r in whoami] == ["http://whoami.home.lan/", "http://who.home.lan/"]
    assert {(r.service, r.port, r.namespace) for r in whoami} == {("whoami", 80, "apps")}
    assert whoami[0].source == "IngressRoute apps/whoami"
    # The dashboard is a TraefikService (api@internal): no pods behind it.
    assert ingressroute_routes(by_name["traefik-dashboard"]) == []


def test_ingressroute_tls_and_cross_namespace_services():
    obj = {
        "metadata": {"name": "r", "namespace": "edge"},
        "spec": {
            "entryPoints": ["websecure"],
            "routes": [
                {
                    "match": "Host(`app.home.lan`)",
                    "kind": "Rule",
                    "services": [{"name": "app", "namespace": "apps", "port": "http"}],
                },
            ],
        },
    }
    [r] = ingressroute_routes(obj)
    assert (r.tls, r.namespace, r.port) == (True, "apps", "http")  # websecure is TLS
    obj["spec"]["entryPoints"] = ["web"]
    assert ingressroute_routes(obj)[0].tls is False
    obj["spec"]["tls"] = {"certResolver": "letsencrypt"}
    assert ingressroute_routes(obj)[0].url == "https://app.home.lan/"
