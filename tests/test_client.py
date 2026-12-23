import base64
import ssl

import pytest
from omini_sdk import PluginError

from omini_kubernetes.client import base_url, clean_token, resource_of, tls_context

from .conftest import FIXTURES, TOKEN

# A PEM block whose content is no certificate.
CA = """-----BEGIN CERTIFICATE-----
MIIBdzCCAR2gAwIBAgIUKqXl6B8P1x1zq3t5YQ8o0m2Jb8wwCgYIKoZIzj0EAwIw
ETEPMA0GA1UEAwwGazNzLWNhMB4XDTI2MTEwMTAwMDAwMFoXDTM2MTEwMTAwMDAw
MFowETEPMA0GA1UEAwwGazNzLWNhMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE
-----END CERTIFICATE-----"""


def test_base_url():
    assert base_url("192.168.1.52") == "https://192.168.1.52:6443"
    assert base_url("https://k3s.home.lan") == "https://k3s.home.lan:6443"
    assert base_url("https://k8s.example.com:443/") == "https://k8s.example.com:443"


def test_resource_names_as_rbac_writes_them():
    assert resource_of("/api/v1/pods") == "pods"
    assert resource_of("/apis/networking.k8s.io/v1/ingresses") == "ingresses.networking.k8s.io"
    assert resource_of("/apis/traefik.io/v1alpha1/ingressroutes") == "ingressroutes.traefik.io"
    assert resource_of("/version") is None


def test_tokens():
    assert clean_token(f"  {TOKEN}\n") == TOKEN
    assert clean_token(f"Bearer {TOKEN}") == TOKEN
    # Copied from the Secret without base64 -d.
    assert clean_token(base64.b64encode(TOKEN.encode()).decode()) == TOKEN


@pytest.mark.parametrize("bad", ["", "   ", 'abc"def', "abc;def", "tok\x00en"])
def test_a_token_with_odd_characters_is_refused_without_repeating_it(bad):
    with pytest.raises(PluginError) as e:
        clean_token(bad)
    if bad.strip():
        assert bad not in str(e.value)


def test_a_ca_that_is_no_certificate_is_refused():
    with pytest.raises(PluginError, match="neither a PEM certificate"):
        tls_context("not a certificate!")
    with pytest.raises(PluginError, match="no PEM certificate"):
        tls_context(base64.b64encode(b"hello").decode())
    # A PEM block whose content is no valid certificate.
    with pytest.raises(PluginError, match="not a valid certificate"):
        tls_context(CA)


def test_a_ca_pasted_as_pem_on_one_line_or_as_base64():
    # A test CA made for these tests (k3s names its CA k3s-server-ca@<time>).
    pem = (FIXTURES / "ca.pem").read_text()
    for value in (
        pem,
        pem.replace("\n", " "),  # the line breaks lost in a one-line field
        base64.b64encode(pem.encode()).decode(),  # certificate-authority-data
    ):
        ctx = tls_context(value)
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
        [ca] = ctx.get_ca_certs()
        assert ca["subject"] == ((("commonName", "k3s-server-ca@1726855331"),),)
