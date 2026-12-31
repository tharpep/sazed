"""What the merge view says, worked out by the pure functions of `board.merge_view`."""

import importlib

import pytest


def mv():
    return importlib.import_module("app.board.merge_view")


def body(*lines: str) -> str:
    return "\n".join(lines)


def test_changes_are_the_bullets_under_summary_and_stop_at_the_next_heading():
    text = body(
        "Intro that is not a change.",
        "",
        "## Summary",
        "- Waters the beds at dawn.",
        "* Skips a day after rain.",
        "",
        "## Test plan",
        "- Open the page.",
    )
    assert mv().changes(text) == ["Waters the beds at dawn.", "Skips a day after rain."]


def test_changes_drop_sub_bullets_at_any_depth():
    text = body(
        "## Summary",
        "- Waters the beds.",
        "  - only the east ones",
        "    - and only at dawn",
        "\t- a tabbed one",
        "- Skips rain.",
    )
    assert mv().changes(text) == ["Waters the beds.", "Skips rain."]


def test_a_wrapped_bullet_stays_one_whole_change():
    text = body("## Summary", "- Waters the beds at dawn", "  unless it rained.", "- Skips rain.")
    assert mv().changes(text) == [
        "Waters the beds at dawn unless it rained.",
        "Skips rain.",
    ]


@pytest.mark.parametrize(
    "bullet, plain",
    [
        ("**Waters** the *beds*.", "Waters the beds."),
        ("__Waters__ the beds.", "Waters the beds."),
        ("Calls `water_beds` at dawn.", "Calls water_beds at dawn."),
        ("Keeps head_sha and not_live as they are.", "Keeps head_sha and not_live as they are."),
        ("Reads [the guide](https://example.com/guide).", "Reads the guide."),
        ("Adds <b>bold</b> <em>words</em>.", "Adds bold words."),
        ("Waters the beds. <!-- hidden note -->", "Waters the beds."),
        ("~~Waters~~ the beds.", "Waters the beds."),
    ],
    ids=["bold_italic", "underscores", "code", "identifiers", "link", "html", "comment", "strike"],
)
def test_a_change_is_plain_text(bullet, plain):
    assert mv().changes(body("## Summary", f"- {bullet}")) == [plain]


def test_markup_that_would_load_or_run_something_never_comes_through():
    text = body(
        "## Summary",
        '- Shows ![a chart](https://example.com/t.png) <img src="x" onerror="go()">',
        "- Adds <script>go()</script> and [a link](javascript:go()).",
        '- <a href="https://example.com/x">Reads</a> the beds.',
    )
    found = mv().changes(text)
    assert len(found) == 3
    joined = " ".join(found)
    for unwanted in ("<", ">", "](", "![", "onerror", "href", "javascript:", "https://"):
        assert unwanted not in joined
    assert found[2] == "Reads the beds."


def test_at_most_twelve_changes_the_first_ones():
    text = body("## Summary", *[f"- Change {n}." for n in range(1, 21)])
    assert mv().changes(text) == [f"Change {n}." for n in range(1, 13)]


def test_each_change_is_at_most_400_characters():
    text = body("## Summary", "- " + "word " * 300, "- " + "x" * 2000, "- Short.")
    found = mv().changes(text)
    assert len(found) == 3
    assert all(len(c) <= 400 for c in found)
    assert found[0].startswith("word word")
    assert found[1].startswith("x" * 300)
    assert found[2] == "Short."


def test_a_body_with_windows_line_ends_reads_the_same():
    text = "## Summary\r\n- Waters the beds.\r\n- Skips rain.\r\n\r\n## Test plan\r\n- Look.\r\n"
    assert mv().changes(text) == ["Waters the beds.", "Skips rain."]
    assert mv().try_it(text) == ["Look."]


def test_with_no_summary_the_first_paragraph_is_the_one_change():
    text = body("Waters the **beds** at dawn", "and skips rain.", "", "A second paragraph.")
    assert mv().changes(text) == ["Waters the beds at dawn and skips rain."]


def test_a_long_first_paragraph_is_cut_to_400_characters():
    [only] = mv().changes("word " * 300)
    assert only.startswith("word word")
    assert len(only) <= 400


@pytest.mark.parametrize("text", [None, "", "  \n\n ", 42])
def test_a_body_with_no_words_has_no_changes_and_nothing_to_try(text):
    assert mv().changes(text) == []
    assert mv().try_it(text) == []
    assert mv().is_protected(text) is False


def test_try_it_takes_the_bullets_under_test_plan_as_plain_text():
    text = body(
        "## Summary",
        "- Waters the beds.",
        "## Test plan",
        "- [ ] Open the **garden** page.",
        "- [x] Press `Water`.",
        "## Review",
        "- Verdict: approve",
    )
    assert mv().try_it(text) == ["Open the garden page.", "Press Water."]


def test_try_it_takes_plain_lines_too():
    text = body("## Test plan", "", "Open the garden page.", "Press Water.", "")
    assert mv().try_it(text) == ["Open the garden page.", "Press Water."]


def test_try_it_is_at_most_six():
    text = body("## Test plan", *[f"- Step {n}." for n in range(1, 10)])
    assert mv().try_it(text) == [f"Step {n}." for n in range(1, 7)]


def test_without_a_test_plan_there_is_nothing_to_try():
    assert mv().try_it(body("## Summary", "- Waters the beds.")) == []


@pytest.mark.parametrize(
    "text, found",
    [
        ("## Summary\n- x\n\nKind: protected\n", True),
        ("Kind: protected\r\nCard: 1234abcd\r\n", True),
        ("Kind: fix\n", False),
        ("Kind: seen\n", False),
        ("This is not Kind: protected work.\n", False),
        ("## Summary\n- Explains protected changes.\n", False),
    ],
    ids=["line", "windows", "fix", "seen", "inside_a_sentence", "word_only"],
)
def test_protected_is_a_kind_protected_line_in_the_body(text, found):
    assert mv().is_protected(text) is found


@pytest.mark.parametrize(
    "source, by",
    [
        ("review-deep", "Claude Opus"),
        ("pryce:review-deep", "Claude Opus"),
        ("review-light", "Claude Sonnet"),
        ("pryce:review-light", "Claude Sonnet"),
        ("gemini", "Gemini"),
        ("agy", "Gemini"),
        ("claude", "Claude"),
        ("Claude Opus subagent, 2026-11-20", "Claude Opus subagent"),
        ("PR body", "PR body"),
    ],
)
def test_the_reviewer_is_named_plainly(source, by):
    assert mv().reviewer(source) == by


def test_a_reviewers_name_is_at_most_40_characters():
    found = mv().reviewer("A reviewer with a very long name that runs on and on, today")
    assert found.startswith("A reviewer with a very long name")
    assert len(found) <= 40


def facts(**changed) -> dict:
    """A pull request with nothing wrong with it."""
    return {
        "card_id": "item:11111111-1111-1111-1111-111111111111",
        "repo": "someone/garden",
        "number": 12,
        "url": "https://github.com/someone/garden/pull/12",
        "title": "Water the beds",
        "project": None,
        "part": None,
        "waiting_since": None,
        "state": "open",
        "head_sha": "a" * 40,
        "changes": ["Waters the beds."],
        "try_it": [],
        "why": None,
        "review": {"verdict": "approve", "by": "Claude Opus"},
        "checks": {"state": "passing", "passed": 2, "total": 2, "failed": []},
        "additions": 10,
        "deletions": 1,
        "refused": None,
        "deploys": {"by_itself": True, "minutes": 3},
        "merged_at": None,
        "live": None,
        "undo": None,
        "undoes": None,
        "next": None,
        "left": 0,
        "mergeable": True,
        "protected": False,
        "not_live": False,
        "age_s": 3600,
    } | changed


def checks(state: str, *failed: str) -> dict:
    total = 0 if state == "none" else 2
    passed = 2 - len(failed) if state in ("passing", "failing") else 0
    return {"state": state, "passed": passed, "total": total, "failed": list(failed)}


CHANGES = {"verdict": "request_changes", "by": "Claude Opus"}
UNDOES = {"number": 9, "was_live": True}


def test_a_clean_pull_request_has_no_warning_and_nothing_blocks_it():
    assert mv().warnings(facts()) == []
    assert mv().blocked(facts()) is None


@pytest.mark.parametrize(
    "changed, code",
    [
        ({"not_live": True, "state": "merged"}, "not_live"),
        ({"checks": checks("failing", "tests")}, "failing"),
        ({"review": CHANGES}, "changes_requested"),
        ({"mergeable": False}, "conflict"),
        ({"refused": "A required check has not run."}, "refused"),
        ({"protected": True}, "protected"),
        ({"review": None}, "unreviewed"),
        ({"checks": checks("none")}, "no_checks"),
        ({"additions": 2000}, "large"),
        ({"undoes": UNDOES}, "undo"),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_each_warning_alone(changed, code):
    assert mv().warnings(facts(**changed)) == [code]


def test_warnings_come_in_the_contracts_order():
    all_of_them = facts(
        not_live=True,
        checks=checks("failing", "tests"),
        review=CHANGES,
        mergeable=False,
        refused="No.",
        protected=True,
        additions=4775,
        undoes=UNDOES,
    )
    assert mv().warnings(all_of_them) == [
        "not_live",
        "failing",
        "changes_requested",
        "conflict",
        "refused",
        "protected",
        "large",
        "undo",
    ]
    quiet = facts(review=None, checks=checks("none"), protected=True, additions=2000)
    assert mv().warnings(quiet) == ["protected", "unreviewed", "no_checks", "large"]


@pytest.mark.parametrize("additions", [1999, 0, None])
def test_under_2000_added_lines_is_not_large(additions):
    assert mv().warnings(facts(additions=additions, deletions=90_000)) == []


def test_an_undos_own_card_is_never_unreviewed():
    assert mv().warnings(facts(review=None, undoes=UNDOES)) == ["undo"]


@pytest.mark.parametrize(
    "changed, code",
    [
        ({"state": "draft"}, "draft"),
        ({"state": "closed"}, "closed"),
        ({"checks": checks("failing", "tests")}, "failing"),
        ({"checks": checks("running")}, "running"),
        ({"review": CHANGES}, "changes_requested"),
        ({"mergeable": False}, "conflict"),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_each_reason_it_cannot_merge_now(changed, code):
    assert mv().blocked(facts(**changed)) == code


@pytest.mark.parametrize("state", ["draft", "closed"])
def test_a_draft_or_closed_pull_request_is_blocked_as_that_first(state):
    found = facts(state=state, checks=checks("failing", "tests"), mergeable=False)
    assert mv().blocked(found) == state


def test_failing_checks_block_even_when_github_has_not_said_it_fits():
    assert mv().blocked(facts(checks=checks("failing", "tests"), mergeable=None)) == "failing"


def test_an_unknown_mergeable_blocks_nothing_and_warns_of_nothing():
    assert mv().blocked(facts(mergeable=None)) is None
    assert mv().warnings(facts(mergeable=None)) == []


@pytest.mark.parametrize("age", [0, 30, 179])
def test_no_checks_on_a_pull_request_under_three_minutes_old_are_still_running(age):
    young = facts(checks=checks("none"), age_s=age)
    assert mv().blocked(young) == "running"
    assert "no_checks" not in mv().warnings(young)


def test_no_checks_after_three_minutes_warn_and_block_nothing():
    old = facts(checks=checks("none"), age_s=181)
    assert mv().blocked(old) is None
    assert mv().warnings(old) == ["no_checks"]


@pytest.mark.parametrize(
    "changed",
    [
        {"review": None},
        {"protected": True},
        {"additions": 9000},
        {"undoes": UNDOES},
        {"refused": "No."},
        {"review": {"verdict": "approve_with_nits", "by": "Gemini"}},
    ],
    ids=["unreviewed", "protected", "large", "undo", "refused", "nits"],
)
def test_a_warning_that_is_only_a_warning_blocks_nothing(changed):
    assert mv().blocked(facts(**changed)) is None
