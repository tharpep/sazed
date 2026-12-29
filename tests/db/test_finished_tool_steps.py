"""store.finished_tool_steps on Postgres: what a research answer read, follow-ups included."""

import json
import uuid

from app.jobs import store


async def _job(pool, parent: uuid.UUID | None = None) -> uuid.UUID:
    job = await store.create_job(
        kind="research",
        agent="agy",
        model="m",
        profile="research",
        title="t",
        prompt="p",
        params={"question": "q"},
        requested_by="console",
        parent_id=parent,
    )
    return job["id"]


async def _step(pool, job: uuid.UUID, name: str, state: str = "DONE", kind: str = "tool") -> None:
    event = {"step_update": {"step_type": kind, "state": state, "tool_info": {"name": name}}}
    await pool.execute(
        "INSERT INTO job_events (job_id, event) VALUES ($1, $2::jsonb)", job, json.dumps(event)
    )


async def _names(job: uuid.UUID) -> list[str]:
    steps = await store.finished_tool_steps(job)
    return [s["step_update"]["tool_info"]["name"] for s in steps]


async def test_a_follow_up_counts_what_the_jobs_before_it_read(pool):
    first = await _job(pool)
    second = await _job(pool, parent=first)
    third = await _job(pool, parent=second)
    await _step(pool, first, "read_page")
    await _step(pool, third, "search_web")

    assert await _names(third) == ["read_page", "search_web"]
    assert await _names(first) == ["read_page"]


async def test_only_finished_tool_calls_of_this_line_of_jobs_count(pool):
    job, stranger = await _job(pool), await _job(pool)
    await _step(pool, job, "started", state="ACTIVE")
    await _step(pool, job, "words", kind="agent_response")
    await _step(pool, stranger, "read_page")

    assert await _names(job) == []
