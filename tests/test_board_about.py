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
        ("- Router: turn it on\n- TV: pair it", "Router: turn it on"),
        ("1. [ ] Pair the remote", "Pair the remote"),
        ("**1. Router** - turn it on", "Router - turn it on"),
        ("**Goal:** code decides.\n\n**Today:** it guesses.", "Code decides."),
        ("## Plan\n\n**Steps**\nRead `x.py` and [a page](https://a.org).", "Read x.py and a page."),
        ("**Goal:** code decides\n**Today:** it guesses", "Code decides"),
        ("1. **Router**\n   Turn it on.", "Turn it on."),
        ("Skip `**/dist` and `**/build`.", "Skip **/dist and **/build."),
        ("**Use `x.py` now** or wait.", "Use x.py now or wait."),
        ("> Wait until\n> it is here.", "Wait until it is here."),
        ("---\n```bash\nls\n```\nList the files.", "List the files."),
        ("Wait until\nthe router is here.\n- Then go", "Wait until the router is here."),
        ("Try version 2.14, e.g. Firefox. Then go live.", "Try version 2.14, e.g. Firefox."),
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
        "job_id": None, "workstream_id": None, "plan_id": None, "plan_section": None, "part": None,
        "plan_version": None, "created_at": now, "updated_at": now, "decided_at": None,
        "session_label": None, "session_branch": None, "pr_repo": None, "pr_number": None,
    }  # fmt: skip
    return service._item_card(item, [], {})


def test_only_a_ranked_card_carries_it():
    assert _card(1)["about"] == "Do this."
    assert _card(None)["about"] is None
