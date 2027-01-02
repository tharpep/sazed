"""What a waiting job asks, and whether it was answered, on Postgres."""

import json
import uuid

import pytest

from app.board import store as board
from app.jobs import store


async def _job(pool, status: str, parent: uuid.UUID | None = None, **meta) -> uuid.UUID:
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
    await pool.execute(
        "UPDATE jobs SET status = $2, meta = $3::jsonb WHERE id = $1",
        job["id"],
        status,
        json.dumps(meta),
    )
    return job["id"]


async def test_questions_come_with_their_choices(pool):
    offers = await _job(pool, "needs_input", question="Which?", choices=["Keep", "Drop"])
    older = await _job(pool, "needs_input", question="Why?")
    silent = await _job(pool, "needs_input")

    assert await board.questions([offers, older, silent]) == {
        str(offers): {"question": "Which?", "choices": ["Keep", "Drop"]},
        str(older): {"question": "Why?", "choices": []},
    }


@pytest.mark.parametrize(
    ("status", "answered"),
    [("queued", True), ("succeeded", True), ("failed", False), ("cancelled", False)],
)
async def test_a_question_is_answered_while_its_follow_up_stands(pool, status, answered):
    asked = await _job(pool, "needs_input", question="Which?")
    assert await store.is_answered(asked) is False
    await _job(pool, status, asked)
    assert await store.is_answered(asked) is answered


async def test_a_question_stays_answered_when_its_follow_up_was_redirected(pool):
    asked = await _job(pool, "needs_input", question="Which?")
    redirected = await _job(pool, "cancelled", asked)
    await _job(pool, "running", redirected)
    assert await store.is_answered(asked) is True
