"""The API-key check: constant-time comparison, both header forms, 401 otherwise."""

import hmac

import pytest
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import verify_api_key

KEY = "s3cret-key"


@pytest.fixture
def client():
    app = FastAPI()

    @app.get("/guarded", dependencies=[Depends(verify_api_key)])
    async def guarded():
        return {"ok": True}

    return TestClient(app)


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(settings, "api_key", KEY)


@pytest.fixture
def digest_calls(monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    return calls


@pytest.mark.parametrize(("sent", "status"), [(KEY, 200), ("wrong", 401)])
def test_every_key_goes_through_compare_digest(client, keyed, digest_calls, sent, status):
    assert client.get("/guarded", headers={"X-API-Key": sent}).status_code == status
    assert digest_calls == [(sent.encode(), KEY.encode())]


@pytest.mark.parametrize("value", [f"Bearer {KEY}", f"bearer {KEY}", f"BEARER   {KEY}"])
def test_a_bearer_token_is_accepted(client, keyed, value):
    assert client.get("/guarded", headers={"Authorization": value}).status_code == 200


@pytest.mark.parametrize(("x_api_key", "bearer"), [(KEY, "wrong"), ("", KEY)])
def test_the_bearer_token_counts_only_without_an_x_api_key(client, keyed, x_api_key, bearer):
    headers = {"X-API-Key": x_api_key, "Authorization": f"Bearer {bearer}"}
    assert client.get("/guarded", headers=headers).status_code == 200


def test_a_missing_key_is_401(client, keyed):
    resp = client.get("/guarded")
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Invalid or missing API key"}


@pytest.mark.parametrize(
    "headers",
    [
        {"X-API-Key": ""},
        {"X-API-Key": KEY[:-1]},
        {"X-API-Key": KEY + "!"},
        {"X-API-Key": KEY.upper()},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "Bearer"},
        {"Authorization": f"Digest {KEY}"},
        {"Authorization": KEY},
        {"X-API-Key": "wrong", "Authorization": f"Bearer {KEY}"},
    ],
    ids=str,
)
def test_a_wrong_key_is_401(client, keyed, headers):
    assert client.get("/guarded", headers=headers).status_code == 401


def test_a_non_ascii_key_is_401_not_a_crash(client, keyed):
    headers = {"X-API-Key": "caf\u00e9".encode("latin-1")}
    assert client.get("/guarded", headers=headers).status_code == 401


def request_with_raw_key(raw: bytes) -> Request:
    """A request as uvicorn builds it: TestClient re-encodes header bytes as UTF-8."""
    return Request({"type": "http", "headers": [(b"x-api-key", raw)]})


def test_a_non_ascii_key_setting_is_matched_exactly(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "caf\u00e9")
    verify_api_key(request_with_raw_key(b"caf\xe9"))
    for wrong in (b"caf", b"caf\xe8", "caf\u00e9".encode()):
        with pytest.raises(HTTPException) as refused:
            verify_api_key(request_with_raw_key(wrong))
        assert refused.value.status_code == 401


def test_an_empty_api_key_setting_turns_auth_off(client, monkeypatch, digest_calls):
    monkeypatch.setattr(settings, "api_key", "")
    assert client.get("/guarded").status_code == 200
    assert client.get("/guarded", headers={"X-API-Key": "anything"}).status_code == 200
    assert digest_calls == []
