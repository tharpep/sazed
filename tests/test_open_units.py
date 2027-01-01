"""`open_units.build`: the rows of the live board's `open` list, from plain dicts."""

import pytest

from tests.open_rows import NOW, ago, helper, hooks, question, report, ts

ONE_STEP = [0] * 11 + [1]


def build(*, sessions=(), reports=(), helpers=(), working=(), failed=(), **over):
    from app.board import open_units

    inputs = {
        "command": {
            "needs": [],
            "working": list(working),
            "sessions": list(sessions),
            "plans_to_approve": [],
        },
        "reports": list(reports),
        "helpers": list(helpers),
        "session_events": [],
        "job_events": {},
        "dispatch_steps": {},
        "automation_runs": [],
        "now": NOW,
        "failed": frozenset(failed),
    }
    return open_units.build(**(inputs | over))


def one(**inputs) -> dict:
    (row,) = build(**inputs)
    return row


def iso(seconds: float | None) -> str | None:
    return None if seconds is None else ago(seconds).isoformat()


def test_a_session_with_a_report_and_hooks_is_one_full_row():
    row = one(
        reports=[report(since=120)],
        sessions=[hooks(doing="step 2 of 7: Try it", source="task")],
        helpers=[helper(started=300)],
        session_events=[{"session_id": "s1", "ts": ts(2)}],
    )

    assert row == {
        "kind": "session",
        "id": "s1",
        "title": "Trail map runner setup",
        "state": "working",
        "since": iso(120),
        "doing": "Step 2 of 7: Try it",
        "asks": None,
        "last_step_at": iso(10),
        "helpers": [{"name": "Explore", "since": iso(300)}],
        "pulse": ONE_STEP,
        "computer": "PC",
        "project": None,
        "plan": None,
        "trail": None,
    }


def test_a_session_only_the_computer_reports_has_no_hook_fields():
    row = one(reports=[report(since=120)])

    assert row == {
        "kind": "session",
        "id": "s1",
        "title": "Trail map runner setup",
        "state": "working",
        "since": iso(120),
        "doing": None,
        "asks": None,
        "last_step_at": None,
        "helpers": [],
        "pulse": None,
        "computer": "PC",
        "project": None,
        "plan": None,
        "trail": None,
    }


def test_a_row_titled_by_its_card_carries_the_cards_name():
    card = {"id": "item:invented", "title": "Upload queue", "stage": "doing"}
    hooked = [hooks(card=card | {"short": "Photos are backed up"})]

    by_card = one(sessions=hooked)
    by_report = one(sessions=hooked, reports=[report()])

    assert (by_card["title"], by_card["short"]) == ("Upload queue", "Photos are backed up")
    assert by_report["title"] == "Trail map runner setup" and "short" not in by_report


BY_REPORT = ("needs_you", "PC")
BY_HOOKS = ("working", None)


@pytest.mark.parametrize(
    ("reported", "hooked", "expected"),
    [
        pytest.param({"heard": 59}, {"heard": 0}, BY_REPORT, id="computer-59s-hooks-newer"),
        pytest.param({"heard": 61}, {"heard": 0}, BY_HOOKS, id="computer-61s-hooks-newer"),
        pytest.param({"heard": 61}, {"heard": 2}, BY_REPORT, id="hooks-within-60s-of-computer"),
        pytest.param({"heard": 3600}, {"heard": 3600}, BY_REPORT, id="both-silent-for-an-hour"),
        pytest.param({"heard": 3600}, None, BY_REPORT, id="old-report-no-hooks"),
        pytest.param({"is_open": False, "heard": 600}, None, None, id="closed-no-hooks"),
        pytest.param(
            {"is_open": False, "heard": 900, "device": 600, "closed": 600},
            {"heard": 839},
            None,
            id="closed-later-hooks-stopped-before-the-close-was-noticed",
        ),
        pytest.param(
            {"is_open": False, "heard": 900, "device": 5, "closed": 600},
            {"heard": 541},
            None,
            id="closed-hooks-59s-after-the-close",
        ),
        pytest.param(
            {"is_open": False, "heard": 900, "device": 5, "closed": 600},
            {"heard": 540},
            None,
            id="closed-hooks-60s-after-the-close",
        ),
        pytest.param(
            {"is_open": False, "heard": 900, "device": 5, "closed": 600},
            {"heard": 539},
            BY_HOOKS,
            id="closed-hooks-61s-after-the-close",
        ),
        pytest.param(
            {"is_open": False, "heard": 600, "device": 5},
            {"heard": 598},
            None,
            id="closed-and-its-hooks-stopped-with-it",
        ),
        pytest.param({}, {"state": "ended", "ended": 2, "heard": 2}, None, id="ended-after-report"),
        pytest.param(
            {}, {"state": "ended", "ended": 35, "heard": 35}, None, id="listed-30s-after-the-end"
        ),
        pytest.param(
            {}, {"state": "ended", "ended": 65, "heard": 65}, None, id="listed-60s-after-the-end"
        ),
        pytest.param(
            {},
            {"state": "ended", "ended": 66, "heard": 66},
            BY_REPORT,
            id="listed-61s-after-the-end",
        ),
        pytest.param(
            {"is_open": False, "heard": 600},
            {"state": "ended", "ended": 100, "heard": 100},
            None,
            id="closed-and-ended-later",
        ),
        pytest.param(
            {}, {"state": "ended", "ended": 300, "heard": 300}, BY_REPORT, id="resumed-after-end"
        ),
        pytest.param(None, {}, BY_HOOKS, id="no-report"),
        pytest.param(None, {"state": "ended", "ended": 2}, None, id="ended-no-report"),
    ],
)
def test_which_source_decides(reported, hooked, expected):
    rows = build(
        reports=[] if reported is None else [report(status="waiting", **reported)],
        sessions=[] if hooked is None else [hooks(**hooked)],
    )

    assert [(r["state"], r["computer"]) for r in rows] == ([expected] if expected else [])


ENDS = [
    pytest.param(35, True, id="listed-30s-after-the-end"),
    pytest.param(65, True, id="listed-60s-after-the-end"),
    pytest.param(66, False, id="listed-61s-after-the-end"),
]


@pytest.mark.parametrize(("ended", "closed"), ENDS)
def test_an_end_the_command_no_longer_lists_closes_a_report_heard_up_to_60s_later(ended, closed):
    rows = build(reports=[report(heard=5)], ended={"s1": ago(ended)})

    assert [r["id"] for r in rows] == ([] if closed else ["s1"])


@pytest.mark.parametrize(("ended", "closed"), ENDS)
def test_recent_takes_an_unlisted_open_report_once_its_end_closes_it(ended, closed):
    from app.board import open_units

    rows = open_units.recent(
        [],
        command={"sessions": []},
        reports=[report(heard=5)],
        ended={"s1": ago(ended)},
        listed=set(),
    )

    expected = [("s1", "Trail map runner setup", ago(ended))] if closed else []
    assert [(r["id"], r["title"], r["finished_at"]) for r in rows] == expected


ASKING = {"asking": question()}


@pytest.mark.parametrize(
    ("status", "hooked", "helpers", "state", "asks"),
    [
        pytest.param("waiting", None, [], "needs_you", None, id="waiting"),
        pytest.param("busy", None, [], "working", None, id="busy"),
        pytest.param("idle", None, [], "your_turn", None, id="idle"),
        pytest.param("busy", ASKING, [], "working", None, id="busy-over-an-open-question"),
        pytest.param(None, ASKING, [], "needs_you", "Merge or squash?", id="hooks-question"),
        pytest.param(None, {"state": "idle"}, [], "your_turn", None, id="hooks-idle"),
        pytest.param(None, {"state": "idle"}, [helper()], "working", None, id="hooks-idle-helper"),
        pytest.param(None, {}, [], "working", None, id="hooks-running"),
        pytest.param(None, {"status": "not_heard_from"}, [], "working", None, id="hooks-silent"),
    ],
)
def test_state(status, hooked, helpers, state, asks):
    row = one(
        reports=[] if status is None else [report(status=status)],
        sessions=[] if hooked is None else [hooks(**hooked)],
        helpers=helpers,
    )

    assert (row["state"], row["asks"]) == (state, asks)


@pytest.mark.parametrize(
    ("waiting_for", "asked", "asks"),
    [
        ("permission prompt", "\n\n  Merge or squash?  \nThe rest", "Merge or squash?"),
        (None, "x" * 250, "x" * 200),
        ("permission prompt", None, "Wants your OK to go on"),
        ("sandbox request", None, "Wants your OK to go on"),
        ("worker request", None, "Wants your OK to go on"),
        ("input needed", None, "Asks you something"),
        ("dialog open", None, "Asks you something"),
        ("something new", None, None),
        (None, None, None),
    ],
)
def test_asks(waiting_for, asked, asks):
    row = one(
        reports=[report(status="waiting", waiting_for=waiting_for)],
        sessions=[hooks(asking=None if asked is None else question(asked))],
    )

    assert row["asks"] == asks


@pytest.mark.parametrize(
    ("reported", "hooked", "helpers", "since"),
    [
        pytest.param({"since": 120}, {}, [], 120, id="report-since"),
        pytest.param({}, {"working": 600}, [], 600, id="working-since"),
        pytest.param({"status": "waiting"}, ASKING, [], 300, id="question-asked-at"),
        pytest.param({"status": "waiting"}, {}, [], None, id="waiting-with-no-question"),
        pytest.param({"status": "idle"}, {"heard": 40}, [], 40, id="your-turn-last-heard"),
        pytest.param({"status": "idle"}, None, [], 7200, id="no-hooks-started-at"),
        pytest.param({"status": "idle", "started": None}, None, [], None, id="nothing-known"),
        pytest.param(
            {"heard": 3600, "since": 5000},
            {"working": 600},
            [],
            600,
            id="hooks-decide-so-report-since-is-unused",
        ),
        pytest.param(
            {"status": "idle", "since": 900},
            {},
            [
                helper("done", started=800, stopped=700),
                helper("new", started=200),
                helper("old", started=300),
            ],
            300,
            id="oldest-going-helper",
        ),
        pytest.param(
            {"status": "idle"},
            {},
            [helper("pruned", started=None, first=900, last=10), helper("new", started=300)],
            900,
            id="oldest-going-helper-had-its-start-pruned",
        ),
    ],
)
def test_since(reported, hooked, helpers, since):
    row = one(
        reports=[report(**reported)],
        sessions=[] if hooked is None else [hooks(**hooked)],
        helpers=helpers,
    )

    assert row["since"] == iso(since)


OPEN_CARD = {"id": "item:c1", "title": "Draw the trail map", "stage": "doing"}


@pytest.mark.parametrize(
    ("name", "hooked", "title"),
    [
        ("Recipe app handoff", {"card": OPEN_CARD}, "Recipe app handoff"),
        (None, {"card": OPEN_CARD}, "Draw the trail map"),
        (None, {"card": OPEN_CARD | {"stage": "done"}}, "trail-map feature/runner"),
        (None, {}, "trail-map feature/runner"),
        (None, {"repo": None, "branch": None}, "New session"),
        (None, None, "New session"),
    ],
)
def test_title(name, hooked, title):
    row = one(reports=[report(name=name)], sessions=[] if hooked is None else [hooks(**hooked)])

    assert row["title"] == title


@pytest.mark.parametrize(
    ("text", "source", "doing"),
    [
        ("step 2 of 7: Try it", "task", "Step 2 of 7: Try it"),
        ("add the runner", "commit", "Last commit on add the runner"),
        ("PR #12 waits for review", "pr", "PR #12 waits for review"),
        (None, None, None),
    ],
)
def test_doing(text, source, doing):
    assert one(sessions=[hooks(doing=text, source=source)])["doing"] == doing


@pytest.mark.parametrize(
    ("helpers", "listed"),
    [
        pytest.param([helper()], [("Explore", 300)], id="started"),
        pytest.param([helper(agent_type=None)], [("helper", 300)], id="no-type"),
        pytest.param([helper(stopped=100)], [], id="stopped"),
        pytest.param([helper(stopped=300)], [], id="stopped-at-its-start"),
        pytest.param([helper(stopped=100, last=50)], [], id="stopped-then-handed-back"),
        pytest.param([helper(started=100, stopped=200)], [("Explore", 100)], id="restarted"),
        pytest.param([helper(started=None, stopped=100)], [], id="stop-with-no-start"),
        pytest.param(
            [helper(started=None, first=900, last=40)],
            [("Explore", 900)],
            id="start-pruned-since-its-oldest-kept-step",
        ),
        pytest.param(
            [helper(started=100, first=500)], [("Explore", 100)], id="start-beats-an-older-step"
        ),
        pytest.param(
            [
                helper("b", started=300),
                helper("a", agent_type="Plan", started=None, first=900, last=10),
            ],
            [("Plan", 900), ("Explore", 300)],
            id="pruned-start-sorts-by-its-oldest-step",
        ),
        pytest.param(
            [helper(started=3600, last=29 * 60)], [("Explore", 3600)], id="heard-29-min-ago"
        ),
        pytest.param([helper(started=3600, last=31 * 60)], [], id="silent-31-min"),
        pytest.param(
            [helper("b", started=100), helper("a", agent_type="Plan", started=500)],
            [("Plan", 500), ("Explore", 100)],
            id="oldest-first",
        ),
        pytest.param([helper(session_id="other")], [], id="another-sessions"),
    ],
)
def test_helpers_still_going_are_listed_and_keep_an_idle_session_working(helpers, listed):
    row = one(reports=[report(status="idle")], helpers=helpers)

    assert row["helpers"] == [{"name": name, "since": iso(since)} for name, since in listed]
    assert row["state"] == ("working" if listed else "your_turn")


@pytest.mark.parametrize(("status", "failed"), [("idle", ()), ("busy", ("session_events",))])
def test_no_pulse_when_it_is_your_turn_or_the_steps_could_not_be_read(status, failed):
    row = one(
        reports=[report(status=status)],
        sessions=[hooks()],
        session_events=[{"session_id": "s1", "ts": ts(2)}],
        failed=failed,
    )

    assert row["pulse"] is None


JOB = {
    "kind": "job",
    "job_id": "job-1",
    "title": "Review the PR",
    "status": "running",
    "repo": "trail-map",
    "steps": ["Read: app/main.py"],
    "elapsed_s": 90,
}
TASK = {
    "kind": "dispatch",
    "plan": "plan-a",
    "task": "t1",
    "title": "Write the store",
    "line": "running tests",
    "steps": [],
    "elapsed_s": 40,
    "running_since": ts(40),
    "heartbeat_at": None,
}
RUN = {"id": "run-1", "name": "Nightly sync", "started_at": ago(70)}


def units(**over) -> list[dict]:
    inputs = {
        "working": [JOB, TASK],
        "automation_runs": [RUN],
        "job_events": {"job-1": [{"at": ago(2)}]},
        "dispatch_steps": {"plan-a:t1": [{"ts": ts(3)}]},
    }
    return build(**(inputs | over))


def test_jobs_dispatch_runs_and_automations_are_working_rows():
    def row(kind, unit_id, title, since, doing, last, pulse):
        return {
            "kind": kind,
            "id": unit_id,
            "title": title,
            "state": "working",
            "since": iso(since),
            "doing": doing,
            "asks": None,
            "last_step_at": iso(last),
            "helpers": [],
            "pulse": pulse,
            "computer": None,
            "project": None,
            "plan": None,
            "trail": None,
        }

    assert {r["id"]: r for r in units()} == {
        "job-1": row("job", "job-1", "Review the PR", 90, "Read: app/main.py", 2, ONE_STEP),
        "plan-a:t1": row(
            "dispatch", "plan-a:t1", "Write the store", 40, "running tests", 3, ONE_STEP
        ),
        "run-1": row("automation", "run-1", "Nightly sync", 70, None, None, None),
    }


def test_a_failed_step_read_leaves_that_unit_with_no_pulse():
    rows = units(job_events={}, dispatch_steps={}, failed=("job_events", "dispatch_steps"))

    assert {r["id"]: r["pulse"] for r in rows} == {"job-1": None, "plan-a:t1": None, "run-1": None}


@pytest.mark.parametrize("failed", [(), ("dispatch_steps",)])
@pytest.mark.parametrize("beat", [None, 20])
def test_a_dispatch_run_with_no_steps_has_only_its_heartbeat_to_go_by(beat, failed):
    task = TASK | {"heartbeat_at": None if beat is None else ago(beat)}

    [row] = units(working=[task], automation_runs=[], dispatch_steps={}, failed=failed)

    assert row["last_step_at"] == iso(beat)


def test_rows_are_ordered_by_state_then_newest_since_with_unknown_last():
    def waiting(session_id, since):
        return report(session_id, status="waiting", since=since, started=None)

    rows = build(
        reports=[
            report("yours", status="idle", since=5),
            report("work-old", since=900),
            waiting("ask-unknown", None),
            waiting("ask-old", 500),
            report("work-new", since=30),
            waiting("ask-new", 100),
        ],
        working=[JOB],
    )

    assert [r["id"] for r in rows] == [
        "ask-new",
        "ask-old",
        "ask-unknown",
        "work-new",
        "job-1",
        "work-old",
        "yours",
    ]
