import json
from functools import partial
from pathlib import Path

import httpx
import pytest
from omini_sdk import Config

import omini_kubernetes.collect as collect_module
from omini_kubernetes.client import Client

FIXTURES = Path(__file__).parent / "fixtures"
# A made-up ServiceAccount token (a JWT's shape; it signs nothing).
TOKEN = (
    "eyJhbGciOiJSUzI1NiIsImtpZCI6Ik9taW5pVGVzdEtleSJ9."
    "eyJpc3MiOiJrdWJlcm5ldGVzL3NlcnZpY2VhY2NvdW50Iiwic3ViIjoic3lzdGVtOnNlcnZpY2VhY2NvdW50Om9taW5pOm9taW5pIn0."
    "c2lnbmF0dXJlLW9mLWEtdGVzdC10b2tlbi1ub3QtYS1yZWFsLW9uZQ"
)


def status(code: int) -> dict:
    return json.loads((FIXTURES / f"status__{code}.json").read_text())


class FakeKubernetes:
    """Answers like a k3s v1.31 API server, from the JSON files in fixtures/
    (`api__v1__pods.json` is GET /api/v1/pods). Paths it has no file for
    answer 404, as a cluster without Traefik's traefik.containo.us CRDs does;
    a request without the right bearer token answers 401."""

    def __init__(self):
        self.routes = {}
        for f in FIXTURES.glob("*.json"):
            if not f.stem.startswith("status__"):
                self.routes["/" + f.stem.replace("__", "/")] = json.loads(f.read_text())
        self.routes["/version"] = self.routes.pop("/version")
        self.errors: dict[str, int] = {}  # path prefix → HTTP status
        self.calls: list[httpx.Request] = []
        self.page = 0  # objects per page (0: every object in one answer)
        self.token = TOKEN

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json=status(401))
        for prefix, code in self.errors.items():
            if path.startswith(prefix):
                return httpx.Response(code, json=status(code) if code in (403, 404) else {})
        if path not in self.routes:
            return httpx.Response(404, json=status(404))
        body = self.routes[path]
        if self.page and "items" in body:
            start = int(request.url.params.get("continue") or 0)
            items = body["items"][start : start + self.page]
            more = start + self.page < len(body["items"])
            body = {
                **body,
                "items": items,
                "metadata": {
                    **body["metadata"],
                    "continue": str(start + self.page) if more else "",
                },
            }
        return httpx.Response(200, json=body)

    def paths(self) -> list[str]:
        return [r.url.path for r in self.calls]


@pytest.fixture
def k8s(monkeypatch):
    fake = FakeKubernetes()
    monkeypatch.setattr(
        collect_module, "Client", partial(Client, transport=httpx.MockTransport(fake.handler))
    )
    return fake


@pytest.fixture
def cfg():
    return Config({"url": "https://192.168.1.52:6443", "token": TOKEN})
