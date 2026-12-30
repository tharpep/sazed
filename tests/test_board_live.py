"""GET /board/live: the one payload the console's live board panel polls.

`open_units.pulse` and `assemble` are pure, so these tests drive them with plain dicts shaped
like the real inputs: `command.summary()`, `sessions.service.view()`, `command.working_view()`,
`projects.list_projects()` and `plans.list_plans()`.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.board import live, open_units
from app.routers import board as router

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
NOW_TS = NOW.timestamp()


def ago(seconds: float) -> datetime:
    return NOW - timedelta(seconds=seconds)


def iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None, f"{value!r} has no timezone"
    return parsed


def test_pulse_defaults_to_twelve_empty_buckets():
    assert open_units.pulse([], NOW) == [0] * 12


def test_pulse_counts_oldest_first_in_the_default_window():
    result = open_units.pulse([NOW_TS - 290, NOW_TS - 5], NOW)

    assert result == [1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1]


def test_pulse_buckets_split_just_either_side_of_an_edge():
    result = open_units.pulse([NOW_TS - 275.5, NOW_TS - 274.5], NOW)

    assert result[0] == 1
    assert result[1] == 1
    assert sum(result) == 2


def test_pulse_counts_every_timestamp_in_a_bucket():
    result = open_units.pulse([NOW_TS - 3, NOW_TS - 4, NOW_TS - 20], NOW)

    assert result[-1] == 3
    assert sum(result) == 3


def test_pulse_accepts_floats_and_aware_datetimes_together():
    result = open_units.pulse([NOW_TS - 10, ago(12), ago(140)], NOW)

    assert result[-1] == 2
    assert result[6] == 1
    assert sum(result) == 3


def test_pulse_ignores_a_timestamp_before_the_window():
    assert open_units.pulse([NOW_TS - 301, ago(3600)], NOW) == [0] * 12


def test_pulse_ignores_a_timestamp_in_the_future():
    assert open_units.pulse([NOW_TS + 1, NOW + timedelta(hours=1)], NOW) == [0] * 12


def test_pulse_takes_its_bucket_count_and_width():
    result = open_units.pulse([NOW_TS - 35, NOW_TS - 5], NOW, buckets=4, width_s=10)

    assert result == [1, 0, 0, 1]


def test_pulse_with_a_custom_window_drops_what_the_default_would_keep():
    assert open_units.pulse([NOW_TS - 100], NOW, buckets=4, width_s=10) == [0, 0, 0, 0]


def test_pulse_ends_its_newest_bucket_at_the_next_25_second_boundary():
    now = NOW + timedelta(seconds=7)

    result = open_units.pulse([NOW_TS + 3, NOW_TS - 1, NOW_TS - 26], now)

    assert result == [0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1]


def test_pulse_keeps_a_timestamp_in_the_part_of_the_newest_bucket_that_is_not_yet_over():
    now = NOW + timedelta(seconds=7)

    assert open_units.pulse([NOW_TS + 6], now)[-1] == 1
    assert open_units.pulse([NOW_TS + 7], now)[-1] == 1


def test_pulse_still_ignores_a_timestamp_after_now_inside_the_newest_bucket():
    now = NOW + timedelta(seconds=7)

    assert open_units.pulse([NOW_TS + 8, NOW_TS + 20, NOW + timedelta(seconds=24)], now) == [0] * 12


def test_pulse_polls_five_seconds_apart_in_one_bucket_see_the_same_bars():
    events = [NOW_TS - 160, NOW_TS - 21, NOW_TS - 1, NOW_TS + 1]

    first = open_units.pulse(events, NOW + timedelta(seconds=2))
    second = open_units.pulse(events, NOW + timedelta(seconds=7))

    assert first == second
    assert sum(first) == 4


def test_pulse_crossing_a_boundary_shifts_every_bar_one_bucket_older():
    events = [NOW_TS - 100, NOW_TS - 30, NOW_TS + 10]

    before = open_units.pulse(events, NOW + timedelta(seconds=24))
    after = open_units.pulse(events, NOW + timedelta(seconds=26))

    assert before[0] == 0
    assert after == before[1:] + [0]
    assert sum(before) == 3


def test_pulse_boundary_follows_a_fractional_now():
    result = open_units.pulse([NOW_TS], NOW + timedelta(milliseconds=1))

    assert result[10] == 1
    assert sum(result) == 1


def test_pulse_window_stays_twelve_buckets_from_the_boundary():
    now = NOW + timedelta(seconds=7)

    result = open_units.pulse([NOW_TS - 275, NOW_TS - 274], now)

    assert len(result) == 12
    assert result[0] == 1
    assert sum(result) == 1


def test_pulse_boundary_uses_the_width_it_is_given():
    now = NOW + timedelta(seconds=3)

    result = open_units.pulse([NOW_TS - 1], now, buckets=4, width_s=10)

    assert result == [0, 0, 1, 0]


def question(text="Which branch should I use?", asked_ago=600, agent_id=None):
    return {"text": text, "agent_id": agent_id, "asked_at": ago(asked_ago)}


def session(
    session_id="sess-1",
    *,
    state="running",
    status=None,
    heard_ago=10,
    started_ago=600,
    working_ago=None,
    repo="sazed",
    branch="feature/live",
    card=None,
    doing="editing the router",
    asking=None,
    project=None,
):
    return {
        "session_id": session_id,
        "role": None,
        "host": "desk",
        "cwd": "/work/sazed",
        "repo": repo,
        "branch": branch,
        "started_at": ago(started_ago),
        "working_since": ago(started_ago if working_ago is None else working_ago),
        "last_heard_at": ago(heard_ago),
        "ended_at": ago(5) if state == "ended" else None,
        "state": state,
        "status": status or state,
        "doing": doing,
        "doing_source": "task",
        "doing_at": ago(heard_ago),
        "question": asking,
        "link": {"status": "none", "card_id": None, "candidates": []},
        "card": card,
        "project": project,
        "pr": None,
    }


def job(job_id="job-1", *, title="Review the PR", elapsed_s=90, status="running"):
    return {
        "kind": "job",
        "job_id": job_id,
        "title": title,
        "status": status,
        "agent": "claude",
        "model": "sonnet",
        "profile": "review",
        "repo": "sazed",
        "steps": ["Read: app/main.py", "Grep: live"],
        "tools": 7,
        "elapsed_s": elapsed_s,
        "timeout_s": 1800,
        "actions": [],
    }


def dispatch_task(
    plan="plan-a", task="t1", *, title="Write the store", elapsed_s=40, running_s=None, beat_ago=20
):
    return {
        "kind": "dispatch",
        "plan": plan,
        "task": task,
        "title": title,
        "model": "sonnet",
        "profile": None,
        "elapsed_s": elapsed_s,
        "running_since": NOW_TS - (elapsed_s if running_s is None else running_s),
        "line": "running tests",
        "steps": ["Bash: pytest"],
        "tools": 3,
        "timeout_s": None,
        "actions": [],
        "heartbeat_at": ago(beat_ago) if beat_ago is not None else None,
    }


def needs_card(
    title="Pick a merge strategy",
    *,
    asking="Merge or squash?",
    updated_ago=3600,
    next_text="Answer its question",
    card_id="item:9d6f0c52-0000-4000-8000-000000000001",
):
    return {
        "id": card_id,
        "kind": "item",
        "source": "backlog",
        "title": title,
        "stage": "needs_me",
        "next": next_text,
        "updated_at": ago(updated_ago),
        "repo": "sazed",
        "job_id": "job-9",
        "job_status": "needs_input",
        "question": asking,
    }


def dispatch_need(title="Fix the plan", *, updated_ago=1800):
    return {
        "id": "dispatch:plan-a:t2",
        "kind": "dispatch",
        "title": title,
        "repo": "sazed",
        "next": "Fix the plan and run it again",
        "question": None,
        "actions": [],
        "updated_at": ago(updated_ago),
        "job_id": None,
    }


def plan_card(title="Design the feed", *, updated_ago=7200):
    return {
        "id": "item:9d6f0c52-0000-4000-8000-000000000002",
        "kind": "item",
        "source": "backlog",
        "title": title,
        "stage": "next",
        "next": "Plan to approve",
        "updated_at": ago(updated_ago),
        "repo": "sazed",
        "plan_id": "plan-id-1",
    }


def command(**over):
    base = {
        "needs": [],
        "working": [],
        "done": {"succeeded": 0, "failed": 0, "latest": [], "window_hours": 24},
        "sessions": [],
        "session_health": {
            "silent_after_s": 900,
            "idle_silent_after_s": 86_400,
            "last_heard_at": None,
            "stale_card_ids": [],
        },
        "plans_to_approve": [],
        "ready_to_start": 0,
    }
    return base | over


def assemble(**over):
    inputs = {
        "command": command(),
        "session_events": [],
        "job_events": {},
        "dispatch_steps": {},
        "automation_runs": [],
        "held": [],
        "confirmations": 0,
        "projects": [],
        "plans": [],
        "now": NOW,
    }
    return live.assemble(**(inputs | over))


def open_by_id(payload):
    return {u["id"]: u for u in payload["open"]}


def states(payload):
    return {u["id"]: u["state"] for u in payload["open"]}


def step(position, title, status, *, done=0, in_flight=0, needs_me=0, upcoming=0):
    return {
        "id": f"ws-{position}",
        "title": title,
        "summary": "",
        "position": position,
        "state": "done" if status == "done" else "open",
        "status": status,
        "depends_on": [],
        "progress": {
            "done": done,
            "in_flight": in_flight,
            "needs_me": needs_me,
            "next": upcoming,
            "total": done + in_flight + needs_me + upcoming,
        },
    }


def project(slug, title, steps, *, tier="active"):
    return {
        "id": f"id-{slug}",
        "slug": slug,
        "title": title,
        "state": "active" if tier else "paused",
        "tier": tier,
        "workstreams": steps,
    }


def saved_plan(slug, saved_ago, *, state="active", has_map=True):
    return {
        "has_map": has_map,
        "id": f"id-{slug}",
        "slug": slug,
        "title": slug.replace("-", " ").title(),
        "state": state,
        "project": "board",
        "last_saved_at": ago(saved_ago),
    }


def test_payload_has_exactly_the_documented_keys_and_empty_defaults():
    payload = assemble()

    assert set(payload) == {
        "now",
        "needs_you",
        "recent",
        "projects",
        "maps",
        "degraded",
        "computers",
        "open",
    }
    assert payload["open"] == []
    assert payload["computers"] == []
    assert iso(payload["now"]) == NOW
    assert payload["degraded"] == []
    assert payload["needs_you"] == []
    assert payload["recent"] == []
    assert payload["projects"] == []
    assert payload["maps"] == []


def test_a_full_payload_serialises_to_json_with_every_time_in_iso_with_a_timezone():
    payload = assemble(
        command=command(
            needs=[needs_card(), dispatch_need()],
            working=[job()],
            sessions=[session(asking=question())],
            plans_to_approve=[plan_card()],
        ),
        job_events={"job-1": [{"at": ago(30), "event": {"type": "tool"}}]},
        automation_runs=[{"id": "run-1", "name": "Nightly sync", "started_at": ago(120)}],
        held=[{"id": "held-1", "title": "Restart a container", "created_at": ago(900)}],
        confirmations=1,
        projects=[
            project("board", "Board", [step(1, "Feed", "in_flight", in_flight=1, upcoming=2)])
        ],
        plans=[saved_plan("board-map", 60)],
    )

    json.dumps(payload)
    for entry in payload["needs_you"]:
        if entry["since"] is not None:
            iso(entry["since"])
    for entry in payload["maps"]:
        iso(entry["updated_at"])
    assert {e["kind"] for e in payload["needs_you"]} == {
        "question",
        "held",
        "job",
        "dispatch",
        "plan",
        "confirmations",
    }


def test_each_needs_you_entry_has_the_documented_keys():
    payload = assemble(
        command=command(needs=[needs_card()], sessions=[session(asking=question())]),
        held=[{"id": "held-1", "title": "Restart a container", "created_at": ago(900)}],
        confirmations=2,
    )

    assert payload["needs_you"]
    for entry in payload["needs_you"]:
        assert set(entry) == {"kind", "title", "source", "since", "ref", "blocking"}
        assert isinstance(entry["blocking"], bool)
        assert isinstance(entry["title"], str)
        assert isinstance(entry["ref"], dict)


def test_needs_you_puts_blocking_first_then_oldest_first_with_confirmations_last():
    payload = assemble(
        command=command(
            needs=[needs_card(updated_ago=4 * 3600), dispatch_need(updated_ago=3600)],
            sessions=[session(asking=question(asked_ago=2 * 3600))],
            plans_to_approve=[plan_card(updated_ago=5 * 3600)],
        ),
        held=[{"id": "held-1", "title": "Restart a container", "created_at": ago(3 * 3600)}],
        confirmations=2,
    )

    assert [e["kind"] for e in payload["needs_you"]] == [
        "job",
        "held",
        "question",
        "dispatch",
        "plan",
        "confirmations",
    ]
    blocking = [e for e in payload["needs_you"] if e["blocking"]]
    rest = [e for e in payload["needs_you"][:-1] if not e["blocking"]]
    for part in (blocking, rest):
        since = [iso(e["since"]) for e in part]
        assert since == sorted(since)


def test_an_open_session_question_is_a_question_entry():
    payload = assemble(
        command=command(
            sessions=[session(repo="sazed", asking=question("Which branch?", asked_ago=300))]
        )
    )

    (entry,) = payload["needs_you"]
    assert entry["kind"] == "question"
    assert entry["title"] == "Which branch?"
    assert entry["source"] == "sazed"
    assert iso(entry["since"]) == ago(300)


def test_a_question_title_is_cut_to_one_line():
    text = "Which branch should I use?\nThere are two: main and feature/live."
    payload = assemble(command=command(sessions=[session(asking=question(text))]))

    (entry,) = payload["needs_you"]
    assert "\n" not in entry["title"]
    assert entry["title"].startswith("Which branch should I use?")


def test_a_question_without_a_repo_names_its_card_as_the_source():
    card = {"id": "item:x", "title": "Live board feed", "stage": "doing", "next": "In progress"}
    payload = assemble(command=command(sessions=[session(repo=None, card=card, asking=question())]))

    (entry,) = payload["needs_you"]
    assert entry["source"] == "Live board feed"


def test_a_session_without_a_question_adds_no_need():
    assert assemble(command=command(sessions=[session()]))["needs_you"] == []


def test_a_held_action_is_a_held_entry_with_its_age():
    payload = assemble(
        held=[{"id": "held-1", "title": "Restart a container", "created_at": ago(900)}]
    )

    (entry,) = payload["needs_you"]
    assert entry["kind"] == "held"
    assert entry["title"] == "Restart a container"
    assert iso(entry["since"]) == ago(900)


def test_a_needs_me_card_with_a_job_asking_is_a_job_entry():
    payload = assemble(
        command=command(needs=[needs_card("Pick a merge strategy", asking="Merge?")])
    )

    (entry,) = payload["needs_you"]
    assert entry["kind"] == "job"
    assert entry["title"] in {"Pick a merge strategy", "Merge?"}
    assert iso(entry["since"]) == ago(3600)


@pytest.mark.parametrize(
    "next_text", ["Approve the job", "Ready to merge", "CI still failing", "Answer its question"]
)
def test_a_needs_me_card_without_a_question_is_a_card_entry(next_text):
    card = needs_card(
        "Ship the feed", asking=None, updated_ago=900, next_text=next_text, card_id="item:card-7"
    )
    payload = assemble(command=command(needs=[card]))

    (entry,) = payload["needs_you"]
    assert entry["kind"] == "card"
    assert entry["title"] == next_text
    assert entry["source"] == "Ship the feed"
    assert iso(entry["since"]) == ago(900)
    assert entry["ref"] == {"card_id": "item:card-7"}


def test_a_question_card_stays_a_job_entry_and_adds_no_card_entry():
    asking = needs_card("Pick a merge strategy", asking="Merge?", card_id="item:card-1")
    waiting = needs_card(
        "Ship the feed", asking=None, next_text="Ready to merge", card_id="item:card-2"
    )
    payload = assemble(command=command(needs=[asking, waiting]))

    assert sorted(e["kind"] for e in payload["needs_you"]) == ["card", "job"]
    by_kind = {e["kind"]: e for e in payload["needs_you"]}
    assert by_kind["job"]["ref"]["card_id"] == "item:card-1"
    assert by_kind["card"]["ref"] == {"card_id": "item:card-2"}


def test_card_entries_sort_oldest_first_after_the_blocking_needs():
    payload = assemble(
        command=command(
            needs=[
                needs_card(
                    "Newer",
                    asking=None,
                    updated_ago=600,
                    next_text="Ready to merge",
                    card_id="item:new",
                ),
                needs_card(
                    "Older",
                    asking=None,
                    updated_ago=7200,
                    next_text="Ready to merge",
                    card_id="item:old",
                ),
                dispatch_need(updated_ago=3600),
            ]
        ),
        confirmations=1,
    )

    assert [e["kind"] for e in payload["needs_you"]] == [
        "dispatch",
        "card",
        "card",
        "confirmations",
    ]
    assert [e["source"] for e in payload["needs_you"][1:3]] == ["Older", "Newer"]


def test_a_dispatch_need_is_a_dispatch_entry():
    payload = assemble(command=command(needs=[dispatch_need("Fix the plan", updated_ago=1800)]))

    (entry,) = payload["needs_you"]
    assert entry["kind"] == "dispatch"
    assert entry["title"] == "Fix the plan"
    assert iso(entry["since"]) == ago(1800)


def test_a_plan_to_approve_is_a_plan_entry():
    payload = assemble(command=command(plans_to_approve=[plan_card("Design the feed")]))

    (entry,) = payload["needs_you"]
    assert entry["kind"] == "plan"
    assert entry["title"] == "Design the feed"
    assert iso(entry["since"]) == ago(7200)


def test_confirmations_add_one_entry_only_above_zero():
    assert assemble(confirmations=0)["needs_you"] == []

    payload = assemble(confirmations=3)

    (entry,) = payload["needs_you"]
    assert entry["kind"] == "confirmations"
    assert entry["title"] == "3 confirmations wait in chat"
    assert entry["since"] is None


def test_open_includes_live_sessions_working_jobs_dispatch_tasks_and_automation_runs():
    payload = assemble(
        command=command(
            sessions=[session("sess-1")],
            working=[job("job-1"), dispatch_task("plan-a", "t1")],
        ),
        automation_runs=[{"id": "run-1", "name": "Nightly sync", "started_at": ago(120)}],
    )

    assert sorted(u["kind"] for u in payload["open"]) == [
        "automation",
        "dispatch",
        "job",
        "session",
    ]
    assert len(open_by_id(payload)) == 4
    assert {u["state"] for u in payload["open"]} == {"working"}


def test_a_session_row_carries_its_id_doing_and_when_it_began_and_was_last_heard():
    payload = assemble(
        command=command(
            sessions=[session("sess-1", doing="editing the router", started_ago=600, heard_ago=10)]
        )
    )

    (row,) = payload["open"]
    assert (row["kind"], row["id"], row["state"]) == ("session", "sess-1", "working")
    assert row["doing"] == "Editing the router"
    assert iso(row["since"]) == ago(600)
    assert iso(row["last_step_at"]) == ago(10)


def test_an_ended_session_is_not_open():
    payload = assemble(
        command=command(sessions=[session("live-1"), session("done-1", state="ended")])
    )

    assert [u["id"] for u in payload["open"]] == ["live-1"]


def test_a_session_is_titled_by_its_linked_card():
    card = {"id": "item:x", "title": "Live board feed", "stage": "doing", "next": "In progress"}
    payload = assemble(command=command(sessions=[session(card=card)]))

    assert payload["open"][0]["title"] == "Live board feed"


def test_a_session_counts_from_when_it_began_working_and_not_from_its_first_start():
    weeks_old = session(started_ago=23 * 86_400, working_ago=1200)
    payload = assemble(command=command(sessions=[weeks_old]))

    assert iso(payload["open"][0]["since"]) == ago(1200)


def test_a_session_whose_card_closed_is_titled_by_repo_and_branch():
    card = {"id": "item:x", "title": "Shipped already", "stage": "done", "next": "Done"}
    payload = assemble(command=command(sessions=[session(card=card)]))

    assert payload["open"][0]["title"] == "sazed feature/live"


def test_a_session_with_no_name_still_shows():
    payload = assemble(command=command(sessions=[session(repo=None, branch=None)]))

    assert payload["open"][0]["title"] == "New session"


def test_a_session_without_a_card_is_titled_by_repo_and_branch():
    payload = assemble(command=command(sessions=[session(repo="sazed", branch="feature/live")]))

    title = payload["open"][0]["title"]
    assert "sazed" in title
    assert "feature/live" in title


def test_a_session_silent_too_long_stays_working_and_says_when_it_was_last_heard():
    payload = assemble(command=command(sessions=[session(status="not_heard_from", heard_ago=1800)]))

    (row,) = payload["open"]
    assert row["state"] == "working"
    assert iso(row["last_step_at"]) == ago(1800)


def test_a_running_session_asking_pryce_is_a_need_and_not_working():
    asking = session("ask-1", state="running", heard_ago=2 * 3600, asking=question())
    payload = assemble(command=command(sessions=[asking]))

    (row,) = payload["open"]
    assert (row["state"], row["asks"]) == ("needs_you", "Which branch should I use?")
    assert [n["kind"] for n in payload["needs_you"]] == ["question"]


def test_a_job_row_carries_its_job_id_title_and_when_it_started():
    payload = assemble(command=command(working=[job("job-1", title="Review the PR", elapsed_s=90)]))

    (row,) = payload["open"]
    assert (row["kind"], row["id"], row["title"]) == ("job", "job-1", "Review the PR")
    assert row["state"] == "working"
    assert iso(row["since"]) == ago(90)


def test_a_dispatch_task_is_an_open_row_with_its_title_and_start():
    payload = assemble(
        command=command(working=[dispatch_task("plan-a", "t1", title="Write the store")]),
    )

    (row,) = payload["open"]
    assert row["kind"] == "dispatch"
    assert row["title"] == "Write the store"
    assert iso(row["since"]) == ago(40)
    assert isinstance(row["id"], str)
    assert row["id"]


def test_two_dispatch_tasks_get_distinct_ids():
    payload = assemble(
        command=command(working=[dispatch_task("plan-a", "t1"), dispatch_task("plan-a", "t2")])
    )

    assert len(open_by_id(payload)) == 2


def test_an_automation_run_is_a_row_with_its_name_and_no_pulse():
    payload = assemble(
        automation_runs=[{"id": "run-1", "name": "Nightly sync", "started_at": ago(120)}]
    )

    (row,) = payload["open"]
    assert (row["kind"], row["id"], row["title"]) == ("automation", "run-1", "Nightly sync")
    assert row["state"] == "working"
    assert iso(row["since"]) == ago(120)
    assert row["pulse"] is None


def test_a_session_pulse_counts_only_its_own_events():
    payload = assemble(
        command=command(sessions=[session("s1"), session("s2")]),
        session_events=[
            {"session_id": "s1", "ts": NOW_TS - 5},
            {"session_id": "s1", "ts": NOW_TS - 8},
            {"session_id": "s1", "ts": NOW_TS - 290},
            {"session_id": "s2", "ts": NOW_TS - 160},
            {"session_id": "other", "ts": NOW_TS - 5},
        ],
    )

    by_id = open_by_id(payload)
    assert by_id["s1"]["pulse"] == open_units.pulse([NOW_TS - 5, NOW_TS - 8, NOW_TS - 290], NOW)
    assert by_id["s2"]["pulse"] == open_units.pulse([NOW_TS - 160], NOW)
    assert sum(by_id["s1"]["pulse"]) == 3
    assert sum(by_id["s2"]["pulse"]) == 1


def test_a_session_with_no_events_has_a_flat_pulse():
    payload = assemble(command=command(sessions=[session("s1")]))

    assert payload["open"][0]["pulse"] == [0] * 12


def test_a_job_pulse_counts_its_event_times():
    events = [
        {"at": ago(280), "event": {"type": "tool"}},
        {"at": ago(15), "event": {"type": "tool"}},
        {"at": ago(14), "event": {"type": "tool"}},
        {"at": ago(4000), "event": {"type": "tool"}},
    ]
    payload = assemble(
        command=command(working=[job("job-1"), job("job-2")]),
        job_events={"job-1": events, "job-2": []},
    )

    by_id = open_by_id(payload)
    assert by_id["job-1"]["pulse"] == open_units.pulse([ago(280), ago(15), ago(14)], NOW)
    assert sum(by_id["job-1"]["pulse"]) == 3
    assert by_id["job-2"]["pulse"] == [0] * 12


def test_a_job_missing_from_job_events_has_a_flat_pulse():
    payload = assemble(command=command(working=[job("job-1")]), job_events={})

    assert payload["open"][0]["pulse"] == [0] * 12


def test_working_rows_are_ordered_by_newest_start_whatever_was_last_active():
    payload = assemble(
        command=command(
            sessions=[
                session("old", working_ago=600, heard_ago=5),
                session("newest", working_ago=5, heard_ago=600),
                session("mid", working_ago=120, heard_ago=120),
            ],
            working=[job("job-1", elapsed_s=300)],
        ),
        job_events={"job-1": [{"at": ago(1), "event": {}}]},
    )

    assert [u["id"] for u in payload["open"]] == ["newest", "mid", "job-1", "old"]


def test_a_dispatch_pulse_counts_its_steps_by_the_id_the_unit_carries():
    working = [dispatch_task("plan-a", "t1"), dispatch_task("plan-a", "t2")]
    unit_ids = [u["id"] for u in assemble(command=command(working=working))["open"]]
    first, second = unit_ids
    steps = [
        {"ts": NOW_TS - 5},
        {"ts": NOW_TS - 8},
        {"ts": NOW_TS - 290},
    ]

    payload = assemble(
        command=command(working=working),
        dispatch_steps={first: steps, second: [{"ts": NOW_TS - 160}]},
    )

    by_id = open_by_id(payload)
    assert by_id[first]["pulse"] == open_units.pulse([NOW_TS - 5, NOW_TS - 8, NOW_TS - 290], NOW)
    assert sum(by_id[first]["pulse"]) == 3
    assert by_id[second]["pulse"] == open_units.pulse([NOW_TS - 160], NOW)


def test_a_dispatch_pulse_accepts_datetime_step_times():
    working = [dispatch_task()]
    (unit_id,) = [u["id"] for u in assemble(command=command(working=working))["open"]]

    payload = assemble(
        command=command(working=working),
        dispatch_steps={unit_id: [{"ts": ago(3)}, {"ts": NOW_TS - 4}]},
    )

    assert payload["open"][0]["pulse"][-1] == 2


def test_a_dispatch_task_with_no_steps_has_a_flat_pulse():
    payload = assemble(command=command(working=[dispatch_task()]), dispatch_steps={})

    assert payload["open"][0]["pulse"] == [0] * 12


def test_dispatch_steps_for_another_task_do_not_reach_this_one():
    working = [dispatch_task("plan-a", "t1")]

    payload = assemble(
        command=command(working=working), dispatch_steps={"plan-z:other": [{"ts": NOW_TS - 5}]}
    )

    assert payload["open"][0]["pulse"] == [0] * 12


def test_a_dispatch_task_was_last_active_at_its_newest_step():
    working = [dispatch_task(beat_ago=200)]
    (unit_id,) = [u["id"] for u in assemble(command=command(working=working))["open"]]

    payload = assemble(
        command=command(working=working),
        dispatch_steps={unit_id: [{"ts": NOW_TS - 90}, {"ts": NOW_TS - 6}, {"ts": NOW_TS - 30}]},
    )

    assert iso(payload["open"][0]["last_step_at"]) == ago(6)


def test_a_dispatch_task_without_steps_was_last_active_at_its_heartbeat():
    payload = assemble(command=command(working=[dispatch_task(beat_ago=20)]))

    assert iso(payload["open"][0]["last_step_at"]) == ago(20)


def test_a_dispatch_unit_counts_its_elapsed_time_from_when_the_run_started():
    task = dispatch_task(elapsed_s=15, running_s=600)

    payload = assemble(command=command(working=[task]))

    assert iso(payload["open"][0]["since"]) == ago(600)


def test_a_dispatch_unit_elapsed_time_does_not_follow_its_newest_row():
    young_row = dispatch_task("plan-a", "t1", elapsed_s=5, running_s=300)
    old_row = dispatch_task("plan-a", "t2", elapsed_s=200, running_s=300)

    payload = assemble(command=command(working=[young_row, old_row]))

    assert [iso(u["since"]) for u in payload["open"]] == [ago(300), ago(300)]


def test_an_automation_that_just_started_ranks_above_an_older_session():
    payload = assemble(
        command=command(sessions=[session("sess-1", heard_ago=60)]),
        automation_runs=[{"id": "run-1", "name": "Nightly sync", "started_at": ago(10)}],
    )

    assert [u["id"] for u in payload["open"]] == ["run-1", "sess-1"]


def test_automation_runs_rank_newest_start_first():
    payload = assemble(
        automation_runs=[
            {"id": "old", "name": "Old", "started_at": ago(900)},
            {"id": "new", "name": "New", "started_at": ago(30)},
            {"id": "mid", "name": "Mid", "started_at": ago(300)},
        ]
    )

    assert [u["id"] for u in payload["open"]] == ["new", "mid", "old"]


def test_an_automation_run_whose_steps_carry_no_times_has_no_pulse_or_last_step():
    run = {
        "id": "run-1",
        "name": "Nightly sync",
        "started_at": ago(120),
        "steps": [
            {"name": "fetch", "kind": "tool", "status": "ok", "duration_ms": 900},
            {"name": "summarise", "kind": "llm", "status": "running"},
        ],
    }

    (row,) = assemble(automation_runs=[run])["open"]

    assert (row["pulse"], row["last_step_at"]) == (None, None)


def test_only_active_tier_projects_appear():
    steps = [step(1, "Feed", "next", upcoming=2)]
    payload = assemble(
        projects=[
            project("live", "Live", steps, tier="active"),
            project("parked", "Parked", steps, tier="parked"),
            project("paused", "Paused", steps, tier=None),
        ]
    )

    assert [p["slug"] for p in payload["projects"]] == ["live"]


def test_projects_keep_the_order_they_were_given():
    steps = [step(1, "Feed", "next", upcoming=1)]
    payload = assemble(projects=[project("b-second", "B", steps), project("a-first", "A", steps)])

    assert [p["slug"] for p in payload["projects"]] == ["b-second", "a-first"]


def test_a_project_with_a_step_in_flight_is_running_and_shows_that_step():
    steps = [
        step(1, "Schema", "done", done=4),
        step(2, "Feed", "in_flight", done=1, in_flight=2, upcoming=1),
        step(3, "Panel", "next", upcoming=3),
    ]
    payload = assemble(projects=[project("board", "Board", steps)])

    (entry,) = payload["projects"]
    assert set(entry) == {"slug", "title", "state", "step"}
    assert entry["slug"] == "board"
    assert entry["title"] == "Board"
    assert entry["state"] == "running"
    assert entry["step"] == {"position": 2, "title": "Feed", "done": 1, "total": 4}


def test_a_project_with_no_step_in_flight_shows_its_first_next_step_as_ready():
    steps = [
        step(1, "Schema", "done", done=4),
        step(2, "Feed", "next", upcoming=3),
        step(3, "Panel", "planned", upcoming=2),
    ]
    payload = assemble(projects=[project("board", "Board", steps)])

    (entry,) = payload["projects"]
    assert entry["state"] == "ready"
    assert entry["step"] == {"position": 2, "title": "Feed", "done": 0, "total": 3}


def test_the_in_flight_step_wins_over_an_earlier_next_step():
    steps = [
        step(1, "Early", "next", upcoming=2),
        step(2, "Late", "in_flight", in_flight=1),
    ]
    payload = assemble(projects=[project("board", "Board", steps)])

    assert payload["projects"][0]["step"]["title"] == "Late"
    assert payload["projects"][0]["state"] == "running"


def test_a_next_step_with_no_next_cards_is_quiet():
    steps = [step(1, "Done", "done", done=2), step(2, "Feed", "next", done=1)]
    payload = assemble(projects=[project("board", "Board", steps)])

    (entry,) = payload["projects"]
    assert entry["state"] == "quiet"
    assert entry["step"] is not None
    assert entry["step"]["title"] == "Feed"


def test_a_project_with_every_step_done_is_quiet_with_no_step():
    steps = [step(1, "Schema", "done", done=4), step(2, "Feed", "done", done=2)]
    payload = assemble(projects=[project("board", "Board", steps)])

    (entry,) = payload["projects"]
    assert entry["state"] == "quiet"
    assert entry["step"] is None


def test_a_project_with_no_steps_is_quiet_with_no_step():
    payload = assemble(projects=[project("board", "Board", [])])

    (entry,) = payload["projects"]
    assert entry["state"] == "quiet"
    assert entry["step"] is None


def test_a_step_waiting_on_pryce_is_the_current_step_and_the_project_needs_you():
    steps = [
        step(1, "Schema", "done", done=4),
        step(2, "Feed", "needs_me", done=1, needs_me=1, upcoming=1),
        step(3, "Panel", "planned", upcoming=3),
    ]
    payload = assemble(projects=[project("board", "Board", steps)])

    (entry,) = payload["projects"]
    assert entry["state"] == "needs_you"
    assert entry["step"] == {"position": 2, "title": "Feed", "done": 1, "total": 3}


def test_a_needs_me_step_beats_an_earlier_next_step():
    steps = [
        step(1, "Early", "next", upcoming=2),
        step(2, "Late", "needs_me", needs_me=1),
    ]
    payload = assemble(projects=[project("board", "Board", steps)])

    (entry,) = payload["projects"]
    assert entry["state"] == "needs_you"
    assert entry["step"]["title"] == "Late"


def test_the_first_needs_me_or_in_flight_step_by_position_is_current():
    needs_first = [
        step(1, "Ask", "needs_me", needs_me=1),
        step(2, "Run", "in_flight", in_flight=1),
    ]
    running_first = [
        step(1, "Run", "in_flight", in_flight=1),
        step(2, "Ask", "needs_me", needs_me=1),
    ]
    payload = assemble(
        projects=[
            project("a", "A", needs_first),
            project("b", "B", running_first),
        ]
    )

    first, second = payload["projects"]
    assert (first["state"], first["step"]["title"]) == ("needs_you", "Ask")
    assert (second["state"], second["step"]["title"]) == ("running", "Run")


def test_a_step_with_cards_in_flight_and_waiting_needs_you():
    steps = [step(1, "Feed", "needs_me", in_flight=2, needs_me=1, upcoming=1)]
    payload = assemble(projects=[project("board", "Board", steps)])

    assert payload["projects"][0]["state"] == "needs_you"


def test_a_blocked_or_planned_step_is_never_current():
    steps = [
        step(1, "Schema", "done", done=2),
        step(2, "Waiting", "blocked", upcoming=2),
        step(3, "Later", "planned", upcoming=2),
    ]
    payload = assemble(projects=[project("board", "Board", steps)])

    (entry,) = payload["projects"]
    assert entry["state"] == "quiet"
    assert entry["step"] is None


def test_maps_list_active_plans_newest_saved_first():
    payload = assemble(
        plans=[
            saved_plan("older", 7200),
            saved_plan("newest", 60),
            saved_plan("middle", 3600),
        ]
    )

    assert [m["slug"] for m in payload["maps"]] == ["newest", "middle", "older"]


def test_a_map_has_its_slug_title_and_save_time():
    payload = assemble(plans=[saved_plan("board-map", 90)])

    (entry,) = payload["maps"]
    assert set(entry) == {"slug", "title", "updated_at"}
    assert entry["slug"] == "board-map"
    assert entry["title"] == "Board Map"
    assert iso(entry["updated_at"]) == ago(90)


def test_maps_are_capped_at_six_keeping_the_newest():
    plans = [saved_plan(f"plan-{n}", 100 * (n + 1)) for n in range(9)]
    payload = assemble(plans=list(reversed(plans)))

    assert [m["slug"] for m in payload["maps"]] == [f"plan-{n}" for n in range(6)]


def test_plans_that_are_not_active_are_not_maps():
    payload = assemble(
        plans=[
            saved_plan("live", 100),
            saved_plan("draft", 10, state="draft"),
            saved_plan("old", 20, state="superseded"),
            saved_plan("finished", 30, state="done"),
        ]
    )

    assert [m["slug"] for m in payload["maps"]] == ["live"]


def test_plans_without_a_map_are_left_out_before_the_cap():
    text_only = [saved_plan(f"text-{n}", n, has_map=False) for n in range(6)]
    payload = assemble(plans=[*text_only, saved_plan("drawn", 9000)])

    assert [m["slug"] for m in payload["maps"]] == ["drawn"]


def test_an_open_rows_pulse_ends_at_the_next_25_second_boundary():
    now = NOW + timedelta(seconds=7)
    payload = assemble(
        now=now,
        command=command(sessions=[session("s1", heard_ago=1)]),
        session_events=[{"session_id": "s1", "ts": NOW_TS - 1}],
    )

    assert payload["open"][0]["pulse"] == open_units.pulse([NOW_TS - 1], now)
    assert payload["open"][0]["pulse"][10] == 1


def test_a_need_that_blocks_is_flagged_and_one_that_does_not_is_not():
    payload = assemble(
        command=command(
            needs=[needs_card(), dispatch_need()],
            sessions=[session(asking=question())],
            plans_to_approve=[plan_card()],
        ),
        held=[{"id": "held-1", "title": "Restart a container", "created_at": ago(900)}],
        confirmations=1,
    )

    blocking = {e["kind"]: e["blocking"] for e in payload["needs_you"]}
    assert blocking == {
        "question": True,
        "held": True,
        "job": True,
        "dispatch": True,
        "plan": False,
        "confirmations": False,
    }


@pytest.mark.parametrize(
    ("next_text", "blocks"),
    [
        ("Approve the job", True),
        ("Ready to merge", False),
        ("CI still failing", False),
        ("Answer its question", True),
    ],
)
def test_a_card_need_blocks_when_it_waits_for_a_job_approval_or_an_answer(next_text, blocks):
    card = needs_card("Ship the feed", asking=None, next_text=next_text, card_id="item:card-7")

    (entry,) = assemble(command=command(needs=[card]))["needs_you"]

    assert entry["kind"] == "card"
    assert entry["blocking"] is blocks


def test_a_job_asking_is_blocking_whatever_its_card_says_next():
    card = needs_card("Pick a merge strategy", asking="Merge?", next_text="Ready to merge")

    (entry,) = assemble(command=command(needs=[card]))["needs_you"]

    assert entry["kind"] == "job"
    assert entry["blocking"] is True


def test_blocking_needs_come_first_each_part_oldest_first_and_confirmations_last():
    payload = assemble(
        command=command(
            needs=[
                needs_card(
                    "Merge it", asking=None, next_text="Ready to merge", updated_ago=4 * 3600
                ),
                needs_card(
                    "Approve it",
                    asking=None,
                    next_text="Approve the job",
                    updated_ago=1800,
                    card_id="item:approve",
                ),
            ],
            sessions=[session(asking=question(asked_ago=2 * 3600))],
            plans_to_approve=[plan_card(updated_ago=5 * 3600)],
        ),
        held=[{"id": "held-1", "title": "Restart a container", "created_at": ago(3 * 3600)}],
        confirmations=2,
    )

    assert [(e["kind"], e["blocking"]) for e in payload["needs_you"]] == [
        ("held", True),
        ("question", True),
        ("card", True),
        ("plan", False),
        ("card", False),
        ("confirmations", False),
    ]
    assert payload["needs_you"][2]["source"] == "Approve it"
    assert payload["needs_you"][4]["source"] == "Merge it"


def test_an_idle_session_is_your_turn_and_not_working():
    payload = assemble(
        command=command(
            sessions=[
                session("idle-1", state="idle", heard_ago=3 * 3600),
                session("busy-1", heard_ago=5),
            ]
        )
    )

    assert states(payload) == {"idle-1": "your_turn", "busy-1": "working"}


def test_only_the_busy_session_is_working_among_idle_asking_and_ended_ones():
    payload = assemble(
        command=command(
            sessions=[
                session("idle-1", state="idle"),
                session("idle-2", state="idle", heard_ago=7200),
                session("idle-3", state="idle", asking=question()),
                session("busy-1"),
                session("gone-1", state="ended"),
            ]
        )
    )

    assert states(payload) == {
        "idle-1": "your_turn",
        "idle-2": "your_turn",
        "idle-3": "needs_you",
        "busy-1": "working",
    }


def test_an_idle_session_with_a_question_needs_you_and_is_not_working():
    payload = assemble(
        command=command(sessions=[session("ask-1", state="idle", asking=question())])
    )

    assert states(payload) == {"ask-1": "needs_you"}
    assert [e["kind"] for e in payload["needs_you"]] == ["question"]


def test_an_idle_session_not_heard_from_for_too_long_counts_as_working():
    stalled = session("stalled-1", state="idle", status="not_heard_from", heard_ago=2 * 86_400)

    payload = assemble(command=command(sessions=[stalled]))

    assert states(payload) == {"stalled-1": "working"}


def test_sessions_jobs_and_dispatch_tasks_have_a_pulse_and_automations_do_not():
    payload = assemble(
        command=command(sessions=[session("s1")], working=[job("job-1"), dispatch_task()]),
        automation_runs=[{"id": "run-1", "name": "Nightly sync", "started_at": ago(120)}],
    )

    flags = {u["kind"]: u["pulse"] is not None for u in payload["open"]}
    assert flags == {"session": True, "job": True, "dispatch": True, "automation": False}


def finished(
    kind="job", unit_id="job-1", at=None, *, outcome="done", title="Review the PR", **over
):
    return {
        "kind": kind,
        "id": unit_id,
        "title": title,
        "outcome": outcome,
        "finished_at": at or ago(60),
        "project": None,
    } | over


def test_recent_entries_have_the_documented_keys_with_an_iso_finish_time():
    payload = assemble(recent=[finished("job", "job-1", ago(90), project="board")])

    json.dumps(payload)
    (entry,) = payload["recent"]
    assert entry == {
        "kind": "job",
        "id": "job-1",
        "title": "Review the PR",
        "outcome": "done",
        "finished_at": ago(90).isoformat(),
        "project": "board",
    }
    assert iso(entry["finished_at"]) == ago(90)


def test_recent_keeps_a_null_project_null():
    (entry,) = assemble(recent=[finished()])["recent"]

    assert entry["project"] is None


@pytest.mark.parametrize("kind", ["job", "session", "dispatch", "automation"])
@pytest.mark.parametrize("outcome", ["done", "failed", "timed_out"])
def test_recent_passes_every_kind_and_outcome_through(kind, outcome):
    (entry,) = assemble(recent=[finished(kind, "u-1", outcome=outcome)])["recent"]

    assert (entry["kind"], entry["outcome"]) == (kind, outcome)


def test_recent_is_newest_first_across_kinds():
    payload = assemble(
        recent=[
            finished("job", "old", ago(7200)),
            finished("automation", "newest", ago(30)),
            finished("session", "mid", ago(3600)),
            finished("dispatch", "second", ago(600)),
        ]
    )

    assert [e["id"] for e in payload["recent"]] == ["newest", "second", "mid", "old"]


def test_recent_is_capped_at_eight_keeping_the_newest():
    rows = [finished("job", f"job-{n}", ago(100 * (n + 1))) for n in range(11)]

    payload = assemble(recent=list(reversed(rows)))

    assert [e["id"] for e in payload["recent"]] == [f"job-{n}" for n in range(8)]


def test_recent_drops_what_finished_more_than_a_day_ago():
    payload = assemble(
        recent=[
            finished("job", "inside", ago(23 * 3600 + 3000)),
            finished("job", "outside", ago(24 * 3600 + 60)),
        ]
    )

    assert [e["id"] for e in payload["recent"]] == ["inside"]


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router.router, prefix="/board")
    return TestClient(app)


def test_get_board_live_returns_what_live_summary_returns(client, monkeypatch):
    payload = {
        "now": NOW.isoformat(),
        "needs_you": [],
        "running": [],
        "projects": [],
        "maps": [],
        "degraded": [],
    }

    async def fake_summary():
        return payload

    monkeypatch.setattr(live, "summary", fake_summary)

    response = client.get("/board/live")

    assert response.status_code == 200
    assert response.json() == payload


def test_get_board_live_is_not_read_as_a_card_id(client, monkeypatch):
    async def fake_summary():
        return {
            "now": NOW.isoformat(),
            "needs_you": [],
            "running": [],
            "projects": [],
            "maps": [],
            "degraded": [],
        }

    async def card_lookup(card_id):
        raise AssertionError(f"/board/live was routed to the card lookup as {card_id!r}")

    monkeypatch.setattr(live, "summary", fake_summary)
    monkeypatch.setattr(router.service, "card", card_lookup)

    assert client.get("/board/live").status_code == 200
