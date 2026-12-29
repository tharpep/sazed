"""The sentence a ranked card carries to Home."""

import uuid
from datetime import UTC, datetime

import pytest

from app.board import service
from app.board.about import MAX_CHARS, about


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Install it on the PC. Use it for a week.", "Install it on the PC."),
        ("- Router: turn the setting on\n- TV: pair it", "Router: turn the setting on"),
        ("1. [ ] Pair the remote", "Pair the remote"),
        ("**Goal:** code decides.\n\n**Today:** it guesses.", "Code decides."),
        ("## Plan\n\n**Steps**\nRead `x.py` and [a page](https://example.org).", "Read x.py and a page."),
        ("Try version 2.14, e.g. on a test box. Then live.", "Try version 2.14, e.g. on a test box."),
        ("Found in the trial, 2026-12-06. (1) It listens.", "Found in the trial, 2026-12-06."),
        ('It says "done." Then it stops.', 'It says "done."'),
        ("## Only a heading", None),
        ("  \n", None),
        (None, None),
    ],
)  # fmt: skip
def test_the_first_sentence_reads_as_plain_words(text, expected):
    assert about(text) == expected


def test_a_long_sentence_is_cut_between_words():
    cut = about("word " * 100)
    assert cut.endswith("word…")
    assert len(cut) <= MAX_CHARS


def _card(rank):
    now = datetime.now(UTC)
    item = {
        "id": uuid.uuid4(), "type": "planned", "status": "shortlisted", "title": "Card",
        "repos": [], "effort": None, "impact": None, "rank": rank, "opening": "Do this. Then that.",
        "job_id": None, "workstream_id": None, "plan_id": None, "plan_section": None,
        "plan_version": None, "created_at": now, "updated_at": now, "decided_at": None,
        "session_label": None, "session_branch": None, "pr_repo": None, "pr_number": None,
    }  # fmt: skip
    return service._item_card(item, [], {})


def test_only_a_ranked_card_carries_it():
    assert _card(1)["about"] == "Do this."
    assert _card(None)["about"] is None
