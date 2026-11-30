import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.routers import finance


class FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response or httpx.Response(200, json={"ok": True})
        self.error = error
        self.calls = []

    async def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if self.error:
            raise self.error
        return self.response


@pytest.fixture
def make_client(monkeypatch):
    monkeypatch.setattr(settings, "gateway_url", "http://gateway.test")
    monkeypatch.setattr(settings, "gateway_api_key", "gw-key")

    def make(response=None, error=None):
        fake = FakeClient(response, error)
        monkeypatch.setattr(finance, "get_client", lambda: fake)
        app = FastAPI()
        app.include_router(finance.router, prefix="/finance")
        return TestClient(app), fake

    return make


def test_get_forwards_query_and_key(make_client):
    client, fake = make_client()
    r = client.get("/finance/overview?days=7")
    assert r.status_code == 200
    call = fake.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "http://gateway.test/finance/overview"
    assert dict(call["params"]) == {"days": "7"}
    assert call["headers"]["X-API-Key"] == "gw-key"
    assert "content" not in call


def test_post_forwards_json_body(make_client):
    client, fake = make_client()
    client.post("/finance/accounts/abc/snapshots", json={"balance": 12.5})
    call = fake.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "http://gateway.test/finance/accounts/abc/snapshots"
    assert call["content"] == b'{"balance":12.5}'
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["headers"]["X-API-Key"] == "gw-key"


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_other_methods_reach_same_path(make_client, method):
    client, fake = make_client()
    client.request(method, "/finance/charges/c1")
    assert fake.calls[0]["method"] == method
    assert fake.calls[0]["url"] == "http://gateway.test/finance/charges/c1"


def test_gateway_error_passes_through(make_client):
    resp = httpx.Response(409, json={"detail": "already exists"})
    client, _ = make_client(resp)
    r = client.post("/finance/income", json={"name": "Example Employer"})
    assert r.status_code == 409
    assert r.json() == {"detail": "already exists"}
    assert r.headers["content-type"] == "application/json"


def test_timeout_is_504(make_client):
    client, _ = make_client(error=httpx.ReadTimeout("slow"))
    assert client.get("/finance/summary").status_code == 504


def test_connection_error_is_502(make_client):
    client, _ = make_client(error=httpx.ConnectError("refused"))
    assert client.get("/finance/summary").status_code == 502


def test_no_gateway_url_is_503(make_client, monkeypatch):
    client, fake = make_client()
    monkeypatch.setattr(settings, "gateway_url", "")
    assert client.get("/finance/summary").status_code == 503
    assert fake.calls == []


def test_dot_dot_segment_is_not_forwarded(make_client):
    client, fake = make_client()
    r = client.get("/finance/%2e%2e/admin")
    assert r.status_code == 404
    assert fake.calls == []
