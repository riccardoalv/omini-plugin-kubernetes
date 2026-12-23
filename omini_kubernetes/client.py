"""Read-only client for the Kubernetes API, authenticated with a
ServiceAccount bearer token, on the SDK's HTTP client: timeouts, retries, and
errors that name the permission the token lacks.

https://kubernetes.io/docs/reference/using-api/api-concepts/
"""

from __future__ import annotations

import base64
import binascii
import re
import ssl
from collections.abc import Iterator
from typing import Any

import httpx
from omini_sdk import PluginError
from omini_sdk.http import Client as HttpClient
from omini_sdk.http import Forbidden, NotFound, Unavailable, normalize_url

__all__ = [
    "DEFAULT_PORT",
    "Client",
    "Forbidden",
    "NotFound",
    "Unavailable",
    "base_url",
    "clean_token",
    "resource_of",
    "tls_context",
]

DEFAULT_PORT = 6443
PAGE = 500  # objects per list request; longer lists are read in pages

# What a bearer token may hold (a JWT: base64url parts joined by dots, or an
# opaque token). Anything else (a space, a line break) is refused before it
# reaches a header, where an error could repeat it.
TOKEN = re.compile(r"^[A-Za-z0-9._~+/=-]+$")
PEM = re.compile(r"-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", re.DOTALL)

# /api/v1/pods → pods; /apis/networking.k8s.io/v1/ingresses → ingresses.networking.k8s.io
API_PATH = re.compile(r"^/api/v1/(?P<res>[a-z]+)|^/apis/(?P<group>[^/]+)/[^/]+/(?P<gres>[a-z]+)")


def base_url(url: str) -> str:
    """'192.168.1.52' → 'https://192.168.1.52:6443'. An explicit port is kept
    (e.g. :443 for a managed cluster or a proxy in front of the API)."""
    return normalize_url(url, port={"https": DEFAULT_PORT, "http": 8080})


def resource_of(path: str) -> str | None:
    """The resource a list path reads, as RBAC names it."""
    m = API_PATH.match(path)
    if not m:
        return None
    if m.group("res"):
        return m.group("res")
    return f"{m.group('gres')}.{m.group('group')}"


def needs(method: str, path: str) -> str | None:
    """The permission a refused read needs (the ClusterRole in the README)."""
    res = resource_of(path)
    return f"list {res} (the omini ClusterRole in the README)" if res else None


def clean_token(value: str) -> str:
    """The token as Kubernetes expects it. A token copied from the Secret
    without decoding it (`.data.token` is base64 of the JWT, which starts
    with "eyJ") is decoded."""
    token = "".join(value.split())
    if not token:
        raise PluginError("the ServiceAccount token is required")
    if token.lower().startswith("bearer"):
        token = token[len("bearer") :]
    if token.startswith("ZXlK"):  # base64 of "eyJ"
        try:
            decoded = base64.b64decode(token, validate=True).decode("ascii").strip()
        except (binascii.Error, UnicodeDecodeError, ValueError):
            decoded = ""
        if decoded.startswith("eyJ"):
            token = decoded
    if not TOKEN.match(token):
        raise PluginError(
            "the ServiceAccount token has characters a token cannot have: "
            "copy it again with the command in the README"
        )
    return token


def tls_context(ca: str) -> ssl.SSLContext:
    """A context that trusts the cluster's CA: in PEM (its line breaks may
    be lost when pasted in one line), or base64 of the PEM as in a
    kubeconfig's certificate-authority-data."""
    text = ca.strip()
    if "-----BEGIN" not in text:
        try:
            text = base64.b64decode("".join(text.split()), validate=True).decode("ascii")
        except (binascii.Error, UnicodeDecodeError, ValueError) as e:
            raise PluginError(
                "the cluster CA is neither a PEM certificate nor base64 of one "
                "(certificate-authority-data in a kubeconfig)"
            ) from e
    blocks = PEM.findall(text)
    if not blocks:
        raise PluginError("the cluster CA has no PEM certificate (-----BEGIN CERTIFICATE-----)")
    pem = "".join(
        "-----BEGIN CERTIFICATE-----\n"
        + "\n".join(re.findall(".{1,64}", "".join(b.split())))
        + "\n-----END CERTIFICATE-----\n"
        for b in blocks
    )
    # Only the cluster's CA: a public CA must not vouch for the API server.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        ctx.load_verify_locations(cadata=pem)
    except ssl.SSLError as e:
        raise PluginError("the cluster CA is not a valid certificate") from e
    return ctx


class Client(HttpClient):
    def __init__(
        self,
        url: str,
        token: str,
        verify_tls: bool = False,
        timeout: float = 15,
        ca: str = "",
        transport: httpx.BaseTransport | None = None,
    ):
        # A CA given means the certificate is checked against it.
        verify: Any = tls_context(ca) if ca.strip() else verify_tls
        super().__init__(
            base_url(url),
            name="the Kubernetes API",
            verify_tls=verify,
            timeout=timeout,
            headers={"Authorization": f"Bearer {clean_token(token)}"},
            user_agent="omini-plugin-kubernetes",
            unauthorized=(
                "the Kubernetes API rejected the token: check it, or read it again "
                "from the omini Secret as the README explains"
            ),
            forbidden_hint=needs,
            transport=transport,
        )

    def items(self, path: str) -> Iterator[dict[str, Any]]:
        """Every object of a list, read in pages (limit / continue)."""
        token = ""
        while True:
            params: dict[str, Any] = {"limit": PAGE}
            if token:
                params["continue"] = token
            body = self.get(path, params=params)
            if not isinstance(body, dict) or not isinstance(body.get("items"), list):
                raise PluginError(f"{self.base} does not look like a Kubernetes API (no list)")
            yield from (i for i in body["items"] if isinstance(i, dict))
            token = str((body.get("metadata") or {}).get("continue") or "")
            if not token:
                return

    def list(self, path: str) -> list[dict[str, Any]]:
        return list(self.items(path))
