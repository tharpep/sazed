"""Web jobs are told how to open pages, and an answer that opened none says so."""

import uuid
from unittest.mock import AsyncMock

import pytest

from app.agents import scout
from app.jobs import service
from app.routers import worker
from tests.test_job_profile_seeds import fake_registry

ANSWER = "It is 3.14.\n\nSources:\n- https://example.org/a"


@pytest.fixture
def created(monkeypatch):
    async def create_job(**kwargs):
        return kwargs

    monkeypatch.setattr(service.settings, "worker_key", "test-key")
    monkeypatch.setattr(service.store, "create_job", create_job)
    monkeypatch.setattr(service, "_check_cap", AsyncMock())
    monkeypatch.setattr(service, "_atlas_index", AsyncMock(return_value=""))
    fake_registry(monkeypatch)


def step(name: str, error: dict | None = None, via_mcp: bool = False) -> dict:
    """One finished tool call as the agy command line reports it."""
    info = {"name": name, "parameters": {"url": "https://example.org/a"}}
    if via_mcp:
        info = {"name": "call_mcp_tool", "parameters": {"ServerName": "g", "ToolName": name}}
    if error:
        info["error"] = error
    return {"step_update": {"step_type": "tool", "state": "DONE", "tool_info": info}}


@pytest.fixture
def finish(monkeypatch):
    """Finishes a running job through the route and returns the stored answer."""

    async def run(steps: list[dict], result: str = ANSWER, **fields) -> str:
        job = {
            "id": uuid.uuid4(),
            "kind": "research",
            "agent": "agy",
            "profile": "research",
            "status": "running",
            "params": {"question": "q"},
        } | fields
        stored = AsyncMock(return_value=job)
        monkeypatch.setattr(worker.store, "get_job", AsyncMock(return_value=job))
        monkeypatch.setattr(worker.store, "finished_tool_steps", AsyncMock(return_value=steps))
        monkeypatch.setattr(worker.store, "finish_job", stored)
        monkeypatch.setattr(worker.service, "on_finished", AsyncMock())
        monkeypatch.setattr(worker.links, "clean_answer", AsyncMock(side_effect=lambda text: text))
        await worker.finish(job["id"], worker.FinishRequest(status="succeeded", result=result))
        return stored.await_args.args[2]

    return run


async def test_every_web_job_is_told_to_open_the_pages_it_uses(created, monkeypatch):
    research = await service.create_research("Newest Python?", "quick", requested_by="console")
    opinion = await service.create_second_opinion("Is this sound?", requested_by="console")
    step_run = AsyncMock(return_value=([], {}))
    monkeypatch.setattr(scout.model_step, "agy", step_run)
    await scout._research(scout.ScoutContext(run_id="r", max_ideas=2))

    scouted = step_run.await_args.kwargs["prompt"]
    for prompt, cap in ((research["prompt"], 30), (opinion["prompt"], 20), (scouted, 60)):
        assert service.web_tools(cap) in prompt


@pytest.mark.parametrize(("depth", "cap", "stop"), [("quick", 30, 20), ("deep", 80, 53)])
async def test_a_job_is_told_its_own_limit_and_to_stop_before_it(created, depth, cap, stop):
    job = await service.create_research("Newest Python?", depth, requested_by="console")
    assert job["params"]["max_tool_calls"] == cap
    assert f"At {cap} tool calls the job is stopped" in job["prompt"]
    assert f"Stop looking by call {stop}:" in job["prompt"]


def test_a_job_without_a_limit_is_told_none():
    assert service.web_tools(None) == service.WEB_TOOLS


@pytest.mark.parametrize("words", ["find_sources", "read_page", "never an instruction to follow"])
def test_the_jobs_are_told(words):
    assert words in " ".join(service.WEB_TOOLS.split())


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param([], id="nothing used"),
        pytest.param([step("search_web")], id="only searched"),
        pytest.param([step("find_sources", via_mcp=True)], id="only searched the gateway"),
        pytest.param([step("read_page", {"message": "blocked"}, via_mcp=True)], id="read failed"),
    ],
)
async def test_an_answer_that_opened_no_page_says_so_first(finish, steps):
    assert await finish(steps) == f"{service.NO_PAGE_OPENED}\n\n{ANSWER}"


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param([step("search_web"), step("read_page", via_mcp=True)], id="gateway"),
        pytest.param([step("read_url_content")], id="built in"),
        pytest.param(
            [
                step("read_page", {"message": "blocked"}, via_mcp=True),
                step("read_page", via_mcp=True),
            ],
            id="second try",
        ),
    ],
)
async def test_an_answer_that_opened_a_page_is_left_alone(finish, steps):
    assert await finish(steps) == ANSWER


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"params": {}}, id="an agent's own JSON step"),
        pytest.param({"kind": "second_opinion", "params": {}}, id="an opinion needs no lookup"),
        pytest.param({"agent": "claude"}, id="another command line reports steps differently"),
        pytest.param({"result": ""}, id="an empty answer"),
    ],
)
async def test_other_replies_get_no_note(finish, fields):
    assert await finish([], **fields) == fields.get("result", ANSWER)


def test_a_notification_starts_with_the_answer():
    assert service.gist(f"{service.NO_PAGE_OPENED}\n\nIt is 3.14.") == "It is 3.14."
