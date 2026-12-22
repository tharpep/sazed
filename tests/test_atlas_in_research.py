"""Research jobs carry the Atlas index in their prompt, and start without it when unreachable."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from app.jobs import service
from tests.test_job_profile_seeds import fake_registry

INDEX = "# Atlas\n## catalog\nservice-starter: Template for a {FastAPI} service"


@pytest.fixture
def gateway(monkeypatch):
    """The gateway played by a reply; returns the requests it saw."""
    seen: list[httpx.Request] = []

    async def create_job(**kwargs):
        return kwargs

    monkeypatch.setattr(service.settings, "worker_key", "test-key")
    monkeypatch.setattr(service.settings, "gateway_url", "http://gateway.test")
    monkeypatch.setattr(service.settings, "gateway_api_key", "gw-key")
    monkeypatch.setattr(service.store, "create_job", create_job)
    monkeypatch.setattr(service, "_check_cap", AsyncMock())
    fake_registry(monkeypatch)

    def use(reply: httpx.Response | Exception) -> list[httpx.Request]:
        def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if isinstance(reply, Exception):
                raise reply
            return reply

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        monkeypatch.setattr(service, "get_client", lambda: client)
        return seen

    return use


@pytest.mark.parametrize("depth", ["quick", "deep"])
async def test_the_prompt_carries_the_index_after_the_question(gateway, depth):
    seen = gateway(httpx.Response(200, text=INDEX + "\n"))
    job = await service.create_research("Best NVMe?", depth, "console", context="For Thor")
    prompt = job["prompt"]
    assert f"<atlas_index>\n{INDEX}\n</atlas_index>" in prompt
    order = ["Best NVMe?", "For Thor", "<atlas_index>", "</atlas_index>", "Reply in markdown"]
    assert [prompt.index(part) for part in order] == sorted(prompt.index(part) for part in order)
    assert job["params"]["atlas"] is True
    assert job["params"]["question"] == "Best NVMe?"
    assert [str(r.url) for r in seen] == ["http://gateway.test/atlas/index"]
    assert seen[0].headers["X-API-Key"] == "gw-key"


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(502, json={"detail": "Atlas index unreachable"}),
        httpx.Response(404),
        httpx.Response(200, text="  \n"),
        httpx.ConnectError("no route"),
        httpx.ReadTimeout("slow"),
    ],
    ids=["502", "404", "empty", "connection", "timeout"],
)
async def test_a_job_starts_without_the_index_when_it_cannot_be_had(gateway, reply):
    gateway(reply)
    job = await service.create_research("Best NVMe?", "quick", "console")
    assert "Question: Best NVMe?" in job["prompt"]
    assert "atlas" not in job["prompt"].lower()
    assert job["params"]["atlas"] is False


async def test_a_gateway_that_hangs_holds_a_job_only_for_the_wait_limit(gateway, monkeypatch):
    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    gateway(httpx.Response(200, text=INDEX))
    assert service.ATLAS_WAIT_SECONDS == 5
    monkeypatch.setattr(service, "ATLAS_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(service.get_client(), "get", hang)
    job = await asyncio.wait_for(service.create_research("Best NVMe?", "quick", "console"), 5)
    assert job["params"]["atlas"] is False


async def test_a_second_opinion_does_not_carry_the_index(gateway):
    seen = gateway(httpx.Response(200, text=INDEX))
    job = await service.create_second_opinion("Is this sound?", "console")
    assert "atlas" not in job["prompt"].lower()
    assert seen == []
