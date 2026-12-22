"""atlas_search in chat: one gateway read, wrapped as data, that doesn't taint the run."""

import httpx
import pytest

from app import abilities
from app.agent import tools
from app.config import settings
from tests.tool_ctx import CHAT_CTX


@pytest.fixture
def gateway(monkeypatch):
    """The gateway played by a reply; returns the requests it saw."""
    seen: list[httpx.Request] = []
    monkeypatch.setattr(settings, "gateway_url", "http://gateway.test")

    def use(reply: httpx.Response) -> list[httpx.Request]:
        def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return reply

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        monkeypatch.setattr(tools, "get_client", lambda: client)
        return seen

    return use


async def test_it_reads_the_gateway_route_and_wraps_the_result(gateway, monkeypatch):
    monkeypatch.setattr(settings, "untrusted_content_tools", [])
    seen = gateway(httpx.Response(200, json={"entries": [{"id": "pryce-registry"}], "total": 1}))
    result = await tools.execute_tool("atlas_search", {"query": "toast", "limit": 5}, CHAT_CTX)
    assert result.status == "success"
    assert result.content.startswith('<untrusted_data source="atlas_search">\n')
    assert "pryce-registry" in result.content
    assert [(r.method, r.url.path, dict(r.url.params)) for r in seen] == [
        ("GET", "/atlas/search", {"query": "toast", "limit": "5"})
    ]


async def test_an_unreachable_atlas_is_an_error_the_model_can_report(gateway):
    gateway(httpx.Response(502, json={"detail": "Atlas index unreachable: no route"}))
    result = await tools.execute_tool("atlas_search", {"query": "toast"}, CHAT_CTX)
    assert result.status == "error"
    assert result.content.startswith('<untrusted_data source="atlas_search">\n')
    assert "Atlas index unreachable" in result.content


def test_it_is_a_plain_read_that_does_not_taint_or_send_data_out():
    c = abilities.classification("atlas_search")
    assert (c.ability, c.cls) == ("atlas", "read")
    assert not (c.taints or c.egress or c.outward or c.sensitive)


def test_chat_declares_it_and_the_prompt_says_atlas_is_reachable():
    declared = next(t for t in tools.CHAT_TOOLS if t["name"] == "atlas_search")
    assert set(declared["input_schema"]["properties"]) == {
        "query",
        "tag",
        "kind",
        "limit",
        "offset",
    }
    assert "- atlas: Atlas: " in tools.reach_paragraph()
