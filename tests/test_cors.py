"""Which other sites a browser lets read Sazed's answers."""

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app


@pytest.fixture
def client():
    return TestClient(app)


def _allowed_origin(client: TestClient, origin: str) -> str | None:
    answer = client.options(
        "/health", headers={"Origin": origin, "Access-Control-Request-Method": "GET"}
    )
    return answer.headers.get("access-control-allow-origin")


def test_only_local_dev_servers_are_trusted_by_default():
    default = Settings.model_fields["allowed_origins"].default
    assert default == ["http://localhost:3000", "http://localhost:3001"]


def test_a_local_dev_server_may_read_answers(client):
    assert _allowed_origin(client, "http://localhost:3000") == "http://localhost:3000"


def test_the_old_vercel_address_may_not(client):
    assert _allowed_origin(client, "https://sazed-frontend.vercel.app") is None
