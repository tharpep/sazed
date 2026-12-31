"""The three lines per project (landed, half done, next) and the group they put it in."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from fastapi.encoders import jsonable_encoder

from app import db
from app.board import lines as lines_module
from app.board import live, projects, service, views

NOW = datetime(2026, 12, 9, 17, 0, tzinfo=UTC)
HOUR, DAY = timedelta(hours=1), timedelta(days=1)
STALE = 5 * DAY
_IDS = uuid.UUID("11111111-1111-1111-1111-111111111111")


def cid(key: str) -> str:
    return f"item:{uuid.uuid5(_IDS, key)}"


def sid(key: str) -> str:
    return str(uuid.uuid5(_IDS, f"step:{key}"))


def pr(state="open", checks="passing", verdict=None) -> dict:
    return {
        "repo": "someone/garden",
        "number": 7,
        "url": "https://github.com/someone/garden/pull/7",
        "state": state,
        "checks": {"state": checks, "total": 1, "passed": 1} if checks else None,
        "review": {"verdict": verdict, "source": "review", "url": "u"} if verdict else None,
        "additions": 3,
        "deletions": 1,
        "merged_at": None,
        "fetched_at": NOW,
    }


def card(
    key,
    stage="next",
    title=None,
    *,
    ago=HOUR,
    done=None,
    impact=None,
    effort=None,
    rank=None,
    plan=False,
    approved=False,
    changed=False,
    pull=None,
    session=None,
    short=None,
    made=30 * DAY,
    reason="",
    not_live=False,
) -> dict:
    """A board card. `ago` is how long since it moved, `done` how long since it finished,
    `reason` the board's words for its stage."""
    approval = None
    if approved or changed:
        approval = {"at": NOW - DAY, "by": "pryce", "changed_since": changed}
    link = None
    if session:
        status, heard = session
        link = {"session": "s", "session_status": status, "last_heard_at": NOW - heard}
    return {
        "id": cid(key),
        "kind": "item",
        "title": title or f"Do the {key}",
        "short": short,
        "stage": stage,
        "next": reason,
        "created_at": NOW - made,
        "updated_at": NOW - (done if done is not None else ago),
        "done_at": NOW - done if done is not None else None,
        "impact": impact,
        "effort": effort,
        "rank": rank,
        "plan_id": str(uuid.uuid5(_IDS, "plan")) if plan or approved or changed else None,
        "plan_approval": approval,
        "session_link": link,
        "pr": pull,
        "not_live": not_live,
    }


def step(key, *cards, state="open", status="next", position=1, title=None, parked=0) -> dict:
    """A rolled-up step; `parked` counts its parked cards, which are not among its cards."""
    return {
        "parked": parked,
        "id": sid(key),
        "title": title or f"Step {key}",
        "position": position,
        "state": state,
        "status": state if state != "open" else status,
        "cards": [c | {"workstream_id": sid(key)} for c in cards],
    }


def project(*steps, title="Garden", state="active", tier="active") -> dict:
    return {
        "id": str(uuid.uuid5(_IDS, title)),
        "slug": title.lower(),
        "title": title,
        "state": state,
        "tier": tier if state == "active" else None,
        "workstreams": list(steps),
    }


def read(found: dict, road=()) -> dict:
    """The lines as the route's JSON would carry them. `road` is the map's card ids in order."""
    return jsonable_encoder(lines_module.lines(found, NOW, list(road)))


def of(*cards, road=(), **fields) -> dict:
    """The lines of a project with one open step holding these cards."""
    return read(project(step("one", *cards), **fields), road)


def merge(key="merge", **kw):
    return card(key, "needs_me", pull=pr(verdict="approve"), reason="Ready to merge", **kw)


def reviewed(key="merge", **kw):
    """A card still being built, whose open pull request has an approving review."""
    return card(key, "doing", pull=pr(verdict="approve"), **kw)


def question(key="question", **kw):
    return card(key, "needs_me", **kw)


def failing(key="failing", **kw):
    return card(key, "doing", pull=pr(checks="failing"), **{"ago": STALE} | kw)


def in_review(key="review", **kw):
    return card(key, "doing", pull=pr(), **{"ago": STALE} | kw)


def draft(key="draft", **kw):
    return card(key, "doing", pull=pr(state="draft", checks=None), **{"ago": STALE} | kw)


def begun(key="begun", **kw):
    return card(key, "doing", **{"ago": STALE} | kw)


def merged(key="merged", **kw):
    return card(key, "doing", pull=pr(state="merged"), **{"ago": STALE} | kw)


def shut(key="shut", **kw):
    return card(key, "doing", pull=pr(state="closed"), **{"ago": STALE} | kw)


def fresh(key="fresh", **kw):
    return card(key, "doing", pull=pr(state="draft", checks=None), **kw)


def is_next(out: dict, act: str, key: str) -> None:
    assert (out["next"]["act"], out["next"]["card_id"]) == (act, cid(key))


def test_a_reviewed_pull_request_is_merged_before_a_question_is_answered():
    asked = question(rank=1)
    is_next(of(asked, merge()), "merge", "merge")
    is_next(of(asked), "answer", "question")


def test_a_question_is_answered_before_anything_stopped_is_fixed():
    is_next(of(failing(), question(ago=STALE)), "answer", "question")
    is_next(of(failing()), "fix", "failing")


def test_a_fix_comes_before_picking_up_a_draft():
    is_next(of(draft(impact="high"), failing(impact="low")), "fix", "failing")
    is_next(of(draft()), "resume", "draft")


def test_something_stopped_is_picked_up_before_the_road():
    ahead = card("road")
    is_next(of(ahead, begun(), road=[cid("road")]), "resume", "begun")
    is_next(of(ahead, road=[cid("road")]), "ask", "road")


def test_nothing_stopped_is_offered_while_something_in_the_project_moves():
    out = of(failing(), fresh(), card("later"))
    is_next(out, "ask", "later")


def test_the_road_comes_before_the_best_ranked_card():
    cards = [card("ranked", rank=1, approved=True), card("road")]
    is_next(of(*cards, road=[cid("road")]), "ask", "road")
    is_next(of(*cards), "start", "ranked")


def test_a_next_card_comes_before_closing_a_merged_one():
    is_next(of(merged(), card("later")), "ask", "later")
    is_next(of(merged()), "close", "merged")


def test_a_merged_card_never_closed_is_closed_before_waiting():
    is_next(of(fresh(), merged()), "close", "merged")
    assert of(fresh())["next"]["act"] == "wait"


def test_a_pull_request_closed_without_merging_is_closed_after_a_merged_one():
    is_next(of(shut(), merged()), "close", "merged")
    is_next(of(shut()), "close", "shut")


@pytest.mark.parametrize("ago", [timedelta(), HOUR, 2 * DAY, STALE], ids=str)
@pytest.mark.parametrize("make, key", [(merged, "merged"), (shut, "shut")])
def test_a_merged_or_closed_card_is_to_be_closed_at_once(make, key, ago):
    is_next(of(make(ago=ago)), "close", key)


@pytest.mark.parametrize("status", ["queued", "running", "paused"])
@pytest.mark.parametrize("make", [reviewed, merged, shut, failing])
def test_a_card_whose_job_is_at_work_is_moving_whatever_its_pull_request_says(make, status):
    out = of(make(ago=HOUR) | {"job_status": status})
    assert (out["next"]["act"], out["group"]) == ("wait", "moving")
    assert out["half"]["state"] == "moving"


@pytest.mark.parametrize("status", [None, "done", "failed"])
def test_a_job_that_is_over_leaves_the_pull_request_to_decide(status):
    is_next(of(merge() | {"job_status": status}), "merge", "merge")
    is_next(of(merged() | {"job_status": status}), "close", "merged")


def test_cards_just_merged_and_closed_are_not_waited_for():
    is_next(of(merged(ago=HOUR), shut(ago=HOUR)), "close", "merged")
    is_next(of(fresh(), merged(ago=HOUR)), "close", "merged")


def test_it_waits_before_it_closes_a_finished_step():
    full = step("full", card("a", "done", done=DAY), position=1)
    busy = step("busy", fresh(), position=2, status="in_flight")
    assert read(project(full, busy))["next"]["act"] == "wait"
    assert read(project(full))["next"]["act"] == "close_step"


def test_a_step_whose_cards_are_all_done_is_closed_before_an_empty_one_is_split():
    full = step("full", card("a", "done", done=DAY), position=2, status="planned")
    empty = step("empty", position=1, status="next")
    out = read(project(empty, full))["next"]
    assert (out["act"], out["workstream_id"]) == ("close_step", sid("full"))
    out = read(project(empty))["next"]
    assert (out["act"], out["workstream_id"]) == ("split", sid("empty"))


def test_an_empty_step_is_split_before_the_project_is_marked_finished():
    empty = step("empty", position=2)
    closed = step("closed", state="done", position=1)
    assert read(project(closed, empty))["next"]["act"] == "split"
    assert read(project(closed))["next"]["act"] == "finish"


@pytest.mark.parametrize("status", [("needs_me", "planned"), ("next", "planned")])
def test_finished_steps_are_closed_by_status_before_position(status):
    first, second = status
    done = card("a", "done", done=DAY)
    steps = [
        step("low", done, position=1, status=second),
        step("high", done | {"id": cid("b")}, position=2, status=first),
    ]
    assert read(project(*steps))["next"]["workstream_id"] == sid("high")


def test_empty_steps_of_one_status_are_split_in_position_order():
    steps = [step("b", position=2, status="planned"), step("a", position=1, status="planned")]
    assert read(project(*steps))["next"]["workstream_id"] == sid("a")


@pytest.mark.parametrize(
    "fields, act",
    [
        ({"approved": True}, "start"),
        ({"plan": True}, "plan"),
        ({"changed": True}, "plan"),
        ({}, "ask"),
    ],
)
def test_a_next_card_is_started_read_or_asked_for_by_the_state_of_its_plan(fields, act):
    is_next(of(card("a", **fields)), act, "a")


@pytest.mark.parametrize("title", ["Hand steps", "hand step", "HAND STEPS"])
def test_a_card_called_hand_steps_is_done_by_hand_and_waits_for_pryce(title):
    out = of(card("a", title=title, approved=True))
    is_next(out, "hand", "a")
    assert out["group"] == "you"


def test_a_title_that_only_starts_with_hand_steps_is_an_ordinary_card():
    is_next(of(card("a", title="Hand steps for the gate")), "ask", "a")


def test_the_road_skips_cards_already_started_or_finished_and_follows_its_own_order():
    cards = [
        card("finished", "done", done=DAY),
        card("moving", "doing"),
        card("second", rank=1),
        card("first", rank=9),
    ]
    road = [cid(k) for k in ("finished", "moving", "gone", "first", "second")]
    is_next(of(*cards, road=road), "ask", "first")


def test_a_road_with_nothing_left_to_start_falls_back_to_the_ranked_card():
    cards = [card("finished", "done", done=DAY), card("off", rank=1)]
    is_next(of(*cards, road=[cid("finished")]), "ask", "off")


def test_a_card_in_a_blocked_step_loses_to_any_other():
    blocked = step("b", card("blocked", rank=1, approved=True), status="blocked", position=1)
    other = step("o", card("other"), status="planned", position=2)
    is_next(read(project(blocked, other)), "ask", "other")


def test_a_card_in_a_blocked_step_is_offered_when_it_is_all_there_is():
    blocked = step("b", card("blocked"), status="blocked")
    is_next(read(project(blocked)), "ask", "blocked")


def test_a_card_in_a_dropped_step_is_never_offered():
    gone = step("gone", card("a", rank=1, approved=True), state="dropped")
    assert read(project(gone))["next"]["act"] == "finish"


@pytest.mark.parametrize("make, act", [(merge, "merge"), (question, "answer")])
def test_a_merge_or_an_answer_in_a_dropped_step_is_still_yours(make, act):
    gone = step("gone", make("dead"), state="dropped", position=1)
    out = read(project(gone, step("live", card("live"), position=2)))
    is_next(out, act, "dead")
    assert out["group"] == "you"


@pytest.mark.parametrize("make", [failing, draft, begun, merged, shut, card])
def test_a_card_in_a_dropped_step_shows_in_neither_next_nor_half_done(make):
    dead = make("dead")
    gone = step("gone", dead, state="dropped", position=1)
    live = step("live", card("live"), position=2)
    out = read(project(gone, live), road=[dead["id"]])
    is_next(out, "ask", "live")
    assert (out["half"], out["group"]) == (None, "open")
    alone = read(project(gone), road=[dead["id"]])
    assert (alone["next"]["act"], alone["next"]["card_id"]) == ("finish", None)
    assert (alone["half"], alone["group"]) == (None, "open")


def test_half_done_does_not_count_a_dropped_steps_cards():
    gone = step("gone", failing("a"), begun("b"), state="dropped", position=1)
    live = step("live", merge("c", rank=1), fresh("d"), position=2)
    out = read(project(gone, live))["half"]
    assert (out["card_id"], out["count"], out["moving"]) == (cid("d"), 1, 1)


def _pairs(*cases):
    """Each case: the winner is better on one key and worse on every key after it."""
    return pytest.mark.parametrize(
        "winner, loser", [pytest.param(w, lo, id=name) for name, w, lo in cases]
    )


@_pairs(
    (
        "reviewed",
        {"pull": pr(verdict="approve"), "rank": 9, "ago": HOUR},
        {"pull": pr(state="draft"), "rank": 1, "ago": STALE},
    ),
    ("rank", {"rank": 1, "ago": HOUR}, {"rank": 2, "ago": STALE}),
    ("ranked_first", {"rank": 40, "ago": HOUR}, {"ago": STALE}),
    ("longest_wait", {"ago": STALE}, {"ago": HOUR}),
)
def test_what_waits_for_pryce_is_taken_in_this_order(winner, loser):
    cards = [card("loser", "needs_me", **loser), card("winner", "needs_me", **winner)]
    for listed in (cards, cards[::-1]):
        assert of(*listed)["next"]["card_id"] == cid("winner")


def _stopped(kind, key, **kw):
    return {"fix": failing, "review": in_review, "draft": draft, "begun": begun}[kind](key, **kw)


@pytest.mark.parametrize("closer, further", [("fix", "review"), ("review", "draft")])
def test_the_stopped_card_closest_to_done_comes_first(closer, further):
    cards = [
        _stopped(further, "loser", impact="high", ago=3 * DAY),
        _stopped(closer, "winner", impact="low", ago=9 * DAY),
    ]
    for listed in (cards, cards[::-1]):
        assert of(*listed)["next"]["card_id"] == cid("winner")


def test_a_stopped_draft_comes_before_a_stopped_card_with_no_pull_request():
    is_next(of(begun(impact="high"), draft(impact="low")), "resume", "draft")


@_pairs(
    ("impact", {"impact": "high", "ago": 9 * DAY}, {"impact": "medium", "ago": 3 * DAY}),
    ("moved_last", {"ago": 3 * DAY}, {"ago": 9 * DAY}),
)
def test_stopped_cards_of_one_kind_go_by_impact_then_the_newest_move(winner, loser):
    cards = [begun("loser", **loser), begun("winner", **winner)]
    for listed in (cards, cards[::-1]):
        is_next(of(*listed), "resume", "winner")


_WORSE = {"impact": "low", "effort": "L", "made": DAY}


@_pairs(
    ("rank", {"rank": 1, **_WORSE}, {"rank": 2, "approved": True, "impact": "high"}),
    ("ranked_first", {"rank": 40, **_WORSE}, {"approved": True, "impact": "high"}),
    ("approved", {"approved": True, **_WORSE}, {"plan": True, "impact": "high", "effort": "S"}),
    ("impact_high", {"impact": "high", "effort": "L"}, {"impact": "medium", "effort": "S"}),
    ("impact_medium", {"impact": "medium", "effort": "L"}, {"effort": "S"}),
    ("no_impact_beats_low", {"effort": "L"}, {"impact": "low", "effort": "S"}),
    ("small", {"effort": "S", "made": DAY}, {"effort": "M", "made": 60 * DAY}),
    ("no_size_before_large", {"made": DAY}, {"effort": "L", "made": 60 * DAY}),
    ("medium_before_large", {"effort": "M", "made": DAY}, {"effort": "L", "made": 60 * DAY}),
    ("oldest", {"made": 60 * DAY}, {"made": DAY}),
)
def test_next_cards_are_taken_in_this_order(winner, loser):
    cards = [card("loser", **loser), card("winner", **winner)]
    for listed in (cards, cards[::-1]):
        assert of(*listed)["next"]["card_id"] == cid("winner")


@pytest.mark.parametrize(
    "current, other",
    [("needs_me", "in_flight"), ("in_flight", "next"), ("next", "planned")],
)
def test_the_current_step_wins_after_the_plan_and_before_impact(current, other):
    loser = step("l", card("loser", impact="high"), status=other, position=1)
    winner = step("w", card("winner", impact="low"), status=current, position=2)
    assert read(project(loser, winner))["next"]["card_id"] == cid("winner")


def test_an_approved_card_beats_the_current_step():
    loser = step("l", card("loser"), status="next", position=1)
    winner = step("w", card("winner", approved=True), status="planned", position=2)
    is_next(read(project(loser, winner)), "start", "winner")


@pytest.mark.parametrize("checks", ["failing", "running"])
def test_a_reviewed_pull_request_is_not_to_merge_while_its_checks_fail_or_run(checks):
    out = of(card("a", "doing", pull=pr(checks=checks, verdict="approve"), ago=STALE))
    assert out["next"]["act"] == ("fix" if checks == "failing" else "resume")
    assert out["group"] == "stopped"


def test_a_reviewed_pull_request_with_running_checks_that_just_moved_is_moving():
    out = of(card("a", "doing", pull=pr(checks="running", verdict="approve")))
    assert out["next"]["act"] == "wait"
    assert (out["half"]["state"], out["group"]) == ("moving", "moving")


@pytest.mark.parametrize("checks", ["passing", "none", None])
@pytest.mark.parametrize("verdict", ["approve", "approve_with_nits"])
def test_a_reviewed_pull_request_is_to_merge_once_its_card_needs_pryce(checks, verdict):
    pull = pr(checks=checks, verdict=verdict)
    out = of(card("a", "needs_me", pull=pull, reason="Ready to merge"))
    is_next(out, "merge", "a")
    assert out["group"] == "you"


@pytest.mark.parametrize("ago", [HOUR, STALE], ids=str)
@pytest.mark.parametrize("checks", ["passing", "none", None])
def test_a_card_still_being_built_is_never_yours_whatever_its_review(checks, ago):
    out = of(card("a", "doing", pull=pr(checks=checks, verdict="approve"), ago=ago))
    assert out["next"]["act"] not in ("merge", "answer")
    assert out["group"] != "you"


def hand_card(key="hand", stage="next", **kw):
    return card(key, stage, title="Hand steps", **kw)


@pytest.mark.parametrize(
    "other",
    [failing, in_review, draft, begun, merged, shut, fresh, card],
    ids=lambda make: make.__name__,
)
def test_an_open_hand_steps_card_leads_everything_that_is_not_waiting(other):
    mine = other("other", rank=1)
    out = of(mine, hand_card(), road=[mine["id"]])
    is_next(out, "hand", "hand")
    assert out["group"] == "you"


def test_a_started_hand_steps_card_that_stopped_is_still_done_by_hand():
    out = of(hand_card(stage="doing", ago=STALE))
    is_next(out, "hand", "hand")
    assert out["group"] == "you"


@pytest.mark.parametrize("make, act", [(merge, "merge"), (question, "answer")])
def test_what_is_yours_comes_before_a_hand_steps_card(make, act):
    is_next(of(hand_card(rank=1), make("mine")), act, "mine")


def test_a_hand_steps_card_in_a_blocked_step_still_waits():
    blocked = step("b", hand_card(), status="blocked", position=1)
    open_one = step("o", failing(), position=2)
    out = read(project(blocked, open_one))
    is_next(out, "hand", "hand")
    assert out["group"] == "you"


def test_a_hand_steps_card_in_a_dropped_step_does_not_wait():
    gone = step("gone", hand_card(), state="dropped", position=1)
    out = read(project(gone, step("live", card("live"), position=2)))
    is_next(out, "ask", "live")
    assert out["group"] == "open"


def broke():
    """A merged change that did not go live."""
    return card("broke", "done", done=DAY, pull=pr(state="merged"), not_live=True)


def test_a_change_that_did_not_go_live_is_what_the_project_does_next():
    out = of(card("later", rank=1, approved=True), failing(), broke())
    is_next(out, "merge", "broke")
    assert out["group"] == "you"


@pytest.mark.parametrize("state", ["open", "done"])
def test_a_project_whose_only_change_did_not_go_live_waits_for_pryce(state):
    out = read(project(step("one", broke(), state=state)))
    is_next(out, "merge", "broke")
    assert out["group"] == "you"


@pytest.mark.parametrize(
    "cards",
    [
        [merge()],
        [question()],
        [hand_card(), failing()],
        [hand_card(stage="done", done=DAY), card("a")],
        [reviewed()],
        [card("a", plan=True, reason="Plan to approve") | {"plan_active": True}],
        [begun(), fresh(), card("a")],
    ],
    ids=["merge", "answer", "hand", "done_hand", "reviewed", "plan", "none"],
)
def test_a_project_is_under_you_exactly_when_a_card_waits(cards):
    from app.board import waits

    waiting = any(waits.kind(c) in ("merge", "answer", "hand") for c in cards)
    assert (of(*cards)["group"] == "you") is waiting


def test_a_review_asking_for_changes_needs_a_fix_even_with_passing_checks():
    out = of(card("a", "doing", pull=pr(verdict="request_changes"), ago=STALE))
    is_next(out, "fix", "a")


def test_a_reviewed_draft_is_not_to_merge():
    out = of(card("a", "doing", pull=pr(state="draft", verdict="approve"), ago=STALE))
    is_next(out, "resume", "a")


@pytest.mark.parametrize(
    "pull",
    [
        pr("closed"),
        pr("merged"),
        pr("draft"),
        pr(checks="failing"),
        pr(checks="failing", verdict="approve"),
        pr(verdict="request_changes"),
    ],
)
def test_a_card_that_needs_pryce_never_says_merge_when_it_cannot_be_merged(pull):
    is_next(of(card("a", "needs_me", pull=pull, reason="Ready to merge")), "answer", "a")


def test_a_card_ready_to_merge_is_a_merge():
    is_next(of(card("a", "needs_me", pull=pr(), reason="Ready to merge")), "merge", "a")


@pytest.mark.parametrize("verdict", [None, "approve"])
@pytest.mark.parametrize(
    "reason",
    [
        "Approve the job",
        "Answer its question",
        "The job stopped; retry or dismiss it",
        "CI still failing after the fix-ups",
        "No CI result; check the PR",
    ],
)
def test_a_card_that_needs_pryce_for_anything_else_is_answered(reason, verdict):
    asked = card("a", "needs_me", pull=pr(verdict=verdict), reason=reason)
    is_next(of(asked), "answer", "a")


@pytest.mark.parametrize(
    "ago, act, state, group",
    [
        (2 * DAY - timedelta(seconds=1), "ask", "moving", "moving"),
        (2 * DAY, "ask", "moving", "moving"),
        (2 * DAY + timedelta(seconds=1), "resume", None, "stopped"),
    ],
)
def test_a_card_is_moving_up_to_exactly_two_days(ago, act, state, group):
    out = of(begun(ago=ago), card("later"))
    assert (out["next"]["act"], out["group"]) == (act, group)
    if state:
        assert (out["half"]["state"], out["half"]["moving"]) == (state, 1)
    else:
        assert out["half"] is None


def test_a_running_session_keeps_a_card_moving_however_long_since_it_changed():
    out = of(begun(session=("running", timedelta(minutes=1))), card("later"))
    is_next(out, "ask", "later")
    assert (out["half"]["state"], out["half"]["moving"], out["group"]) == ("moving", 1, "moving")


@pytest.mark.parametrize("status", ["idle", "ended", "not_heard_from"])
def test_a_session_that_is_not_running_does_not_keep_a_card_moving(status):
    is_next(of(begun(session=(status, HOUR))), "resume", "begun")


@pytest.mark.parametrize("still", [failing, in_review, draft, begun])
def test_an_unfinished_card_that_stopped_is_never_closed_while_another_moves(still):
    out = of(still(), fresh())
    assert (out["next"]["act"], out["next"]["card_id"]) == ("wait", None)
    assert out["half"]["count"] == 2


def finished(key, days, **kw):
    return card(key, "done", done=timedelta(days=days), **kw)


def test_landed_counts_every_card_of_the_seven_days_past_five():
    out = of(*[finished(f"c{i}", 1 + i * 0.5) for i in range(8)])["landed"]
    assert out["count"] == 8
    assert (out["from"], out["to"]) == ("2026-12-05", "2026-12-08")


def test_landed_never_counts_fewer_than_the_last_five():
    old = [finished(f"old{i}", 20 + i) for i in range(7)]
    out = of(finished("new", 1), *old)["landed"]
    assert out["count"] == 5
    assert (out["from"], out["to"]) == ("2026-11-16", "2026-12-08")


@pytest.mark.parametrize(
    "gap, count",
    [(7 * DAY, 7), (7 * DAY + timedelta(seconds=1), 6)],
)
def test_the_burst_reaches_exactly_seven_days_back_from_the_newest_finish(gap, count):
    burst = [finished(f"c{i}", 1 + i * 0.1) for i in range(6)]
    edge = card("edge", "done", done=DAY + gap)
    assert of(*burst, edge)["landed"]["count"] == count


def test_landed_looks_back_from_the_newest_finish_not_from_today():
    out = of(finished("a", 40), finished("b", 46))["landed"]
    assert out["count"] == 2
    assert (out["from"], out["to"]) == ("2026-10-24", "2026-10-30")


def test_the_card_named_has_the_highest_impact_and_then_the_newest_finish():
    cards = [
        finished("newest", 1, impact="medium"),
        finished("older_high", 4, impact="high"),
        finished("high", 2, impact="high"),
    ]
    assert of(*cards)["landed"]["card_id"] == cid("high")


def test_the_card_named_comes_from_the_seven_days_not_from_the_padding():
    cards = [finished("recent", 1, impact="low"), finished("big", 30, impact="high")]
    out = of(*cards)["landed"]
    assert (out["card_id"], out["count"]) == (cid("recent"), 2)


def test_a_card_closed_without_merging_did_not_land():
    given_up = finished("given_up", 1, impact="high", pull=pr(state="closed"))
    out = of(given_up, finished("real", 3))["landed"]
    assert (out["card_id"], out["count"], out["to"]) == (cid("real"), 1, "2026-12-06")


def test_the_dates_are_new_york_days():
    at = datetime(2026, 12, 8, 3, 0, tzinfo=UTC)
    out = of(card("a", "done", done=NOW - at))["landed"]
    assert (out["from"], out["to"]) == ("2026-12-07", "2026-12-07")


def test_with_no_finished_card_the_last_finished_step_landed_without_a_date():
    steps = [
        step("late", state="done", position=3, title="Slice 3: Hang the gate"),
        step("early", state="done", position=1, title="Dig the bed"),
        step("open", position=4),
    ]
    assert read(project(*steps))["landed"] == {
        "text": "Hang the gate",
        "card_id": None,
        "count": 0,
        "from": None,
        "to": None,
    }


def test_a_finished_card_beats_a_finished_step():
    steps = [step("closed", state="done"), step("open", finished("a", 1), position=2)]
    assert read(project(*steps))["landed"]["card_id"] == cid("a")


def test_the_next_step_is_never_shown_again_under_half_done():
    out = of(merge(), draft("other"))["half"]
    assert (out["count"], out["card_id"]) == (1, cid("other"))


@pytest.mark.parametrize("only", [merge, question, failing, draft, merged])
def test_a_project_whose_one_started_card_is_next_has_nothing_half_done(only):
    assert of(only())["half"] is None


def test_the_others_waiting_for_pryce_show_as_yours():
    out = of(merge("a", rank=1), merge("b", rank=2))["half"]
    assert (out["count"], out["card_id"], out["moving"]) == (1, cid("b"), 0)
    assert out["state"] == "yours"


def test_half_done_with_one_waiting_and_one_stopped_is_yours():
    out = of(merge("a", rank=1), merge("b", rank=2), begun("c"))["half"]
    assert (out["card_id"], out["count"], out["moving"], out["state"]) == (cid("b"), 2, 0, "yours")


def test_half_done_with_anything_moving_is_moving_even_when_one_waits_first():
    out = of(merge("a", rank=1), merge("b", rank=2), fresh("c"))["half"]
    assert (out["card_id"], out["moving"], out["state"]) == (cid("b"), 1, "moving")


@pytest.mark.parametrize("short", [None, "A shorter name"])
def test_a_hand_steps_card_reads_the_same_on_every_line(short):
    def hand(key, stage="next", **kw):
        return card(key, stage, title="Hand steps", short=short, **kw)

    said = "Things only you can do"
    out = of(hand("done", "done", done=DAY), hand("next"))
    assert (out["landed"]["text"], out["next"]["text"]) == (said, said)
    assert of(merge(rank=1), hand("started", "doing"))["half"]["text"] == said


def test_half_done_counts_what_is_started_and_how_much_of_it_moves():
    cards = [fresh("a"), fresh("b"), begun("c"), merged("d", ago=HOUR), card("e")]
    out = of(*cards, finished("f", 1))["half"]
    assert (out["count"], out["moving"], out["state"]) == (4, 2, "moving")


def test_half_done_that_stopped_says_since_its_newest_move():
    out = of(failing(ago=9 * DAY), draft(ago=4 * DAY), begun(ago=6 * DAY))["half"]
    assert (out["count"], out["moving"], out["state"]) == (2, 0, "stopped")
    assert out["since"] == "2026-12-05"


@pytest.mark.parametrize(
    "winner, loser",
    [
        pytest.param(merge("winner", rank=2, ago=STALE), fresh("loser"), id="yours_first"),
        pytest.param(begun("winner", ago=HOUR), failing("loser"), id="moving_before_stopped"),
        pytest.param(
            fresh("winner", impact="low", ago=2 * HOUR),
            begun("loser", impact="high", ago=HOUR),
            id="closest_to_done",
        ),
        pytest.param(
            fresh("winner", impact="high", ago=3 * HOUR), fresh("loser"), id="then_impact"
        ),
        pytest.param(fresh("winner"), fresh("loser", ago=3 * HOUR), id="then_newest_move"),
    ],
)
def test_the_half_done_card_named_is_taken_in_this_order(winner, loser):
    cards = [merge("top", rank=1), loser, winner]
    for listed in (cards, cards[::-1]):
        assert of(*listed)["half"]["card_id"] == cid("winner")


def test_something_waiting_outranks_something_moving():
    assert of(question(), fresh())["group"] == "you"


def test_something_moving_outranks_something_stopped():
    assert of(fresh(), begun(), card("later"))["group"] == "moving"


@pytest.mark.parametrize("only", [failing, begun])
def test_a_project_whose_next_step_is_the_stopped_card_is_stopped(only):
    assert of(only())["group"] == "stopped"


def test_a_project_with_something_left_over_half_done_is_stopped():
    assert of(merged(), card("later"))["group"] == "stopped"


def test_a_project_with_nothing_started_is_open():
    assert of(card("a"))["group"] == "open"


@pytest.mark.parametrize("fields", [{"state": "paused"}, {"tier": "parked"}], ids=str)
@pytest.mark.parametrize(
    "cards, act",
    [([merge()], "merge"), ([fresh()], "wait"), ([failing()], "fix"), ([card("a")], "ask")],
)
def test_a_paused_or_parked_project_rests_and_reads_by_the_same_rules(fields, cards, act):
    out = of(*cards, **fields)
    assert out["group"] == "rest"
    assert out["next"] == of(*cards)["next"]
    assert out["next"]["act"] == act


@pytest.mark.parametrize(
    "steps, act, text",
    [
        ([], "split", "No steps yet"),
        ([step("gone", state="dropped")], "finish", "Nothing left"),
    ],
    ids=["no_steps", "only_a_dropped_step"],
)
def test_a_project_with_nothing_in_it_is_split_or_finished(steps, act, text):
    out = read(project(*steps))
    assert (out["landed"], out["half"], out["group"]) == (None, None, "open")
    assert out["next"] == {
        "text": text,
        "act": act,
        "card_id": None,
        "workstream_id": None,
        "since": None,
    }


def dateless(found: dict) -> dict:
    return found | {"updated_at": None, "created_at": None, "done_at": None}


@pytest.mark.parametrize(
    "make, act",
    [
        (merge, "merge"),
        (question, "answer"),
        (failing, "fix"),
        (begun, "resume"),
        (card, "ask"),
        (merged, "close"),
    ],
)
def test_a_card_with_no_dates_is_read_and_says_no_since(make, act):
    out = of(dateless(make("a")))
    is_next(out, act, "a")
    assert out["next"]["since"] is None


def test_half_done_with_no_dates_says_no_since():
    out = of(merge("top", rank=1), dateless(begun("a")))["half"]
    assert (out["card_id"], out["since"]) == (cid("a"), None)


def test_half_done_takes_its_since_from_the_cards_that_have_a_date():
    out = of(merge("top", rank=1), dateless(begun("a")), begun("b", ago=6 * DAY))["half"]
    assert out["since"] == "2026-12-03"


def test_cards_with_no_dates_do_not_fail_among_dated_ones():
    cards = [dateless(card("a")), card("b"), dateless(card("c", "done"))]
    out = of(*cards)
    assert out["next"]["act"] == "ask"
    assert out["landed"] is None


def test_a_project_with_one_empty_step_is_to_be_split():
    out = read(project(step("a", title="The pond")))
    assert (out["landed"], out["half"], out["group"]) == (None, None, "open")
    assert out["next"] == {
        "text": "The pond",
        "act": "split",
        "card_id": None,
        "workstream_id": sid("a"),
        "since": None,
    }


@pytest.mark.parametrize("state", ["paused", "active"])
def test_an_empty_project_that_is_paused_rests(state):
    assert read(project(state=state))["group"] == ("rest" if state == "paused" else "open")


def test_waiting_says_it_is_moving_and_names_no_card():
    assert of(fresh())["next"] == {
        "text": "It is moving",
        "act": "wait",
        "card_id": None,
        "workstream_id": None,
        "since": None,
    }


@pytest.mark.parametrize(
    "make, act",
    [(merge, "merge"), (question, "answer"), (failing, "fix"), (begun, "resume")],
)
def test_merge_answer_fix_and_resume_say_since_when(make, act):
    out = of(make(ago=4 * DAY))["next"]
    assert (out["act"], out["since"], out["workstream_id"]) == (act, "2026-12-05", None)


@pytest.mark.parametrize(
    "cards",
    [
        [card("a", approved=True)],
        [card("a", plan=True)],
        [card("a")],
        [card("a", title="Hand steps")],
        [merged()],
    ],
    ids=["start", "plan", "ask", "hand", "close"],
)
def test_no_other_step_says_since_when(cards):
    out = of(*cards)["next"]
    assert (out["since"], out["workstream_id"]) == (None, None)


def test_a_short_name_is_what_every_line_says():
    title = "Slice 2: A long title nobody would read"
    cards = [
        finished("a", 1, title=title, short="The gate is hung"),
        merge("b", rank=1, title=title, short="The pond holds water"),
        fresh("c", title=title, short="The beds are dug"),
    ]
    out = of(*cards)
    assert out["landed"]["text"] == "The gate is hung"
    assert out["next"]["text"] == "The pond holds water"
    assert out["half"]["text"] == "The beds are dug"


@pytest.mark.parametrize(
    "title, text",
    [
        ("Paint the fence (north side) <draft>", "Paint the fence"),
        ("L12. Stack the firewood", "Stack the firewood"),
        ("slice 2: hang the gate", "Hang the gate"),
        ("Garden: dig the second bed", "Dig the second bed"),
        ("Shed roof: replace the felt", "Replace the felt"),
        ("Shed roof: felt, nails", "Shed roof"),
        ("Replace the old shed roof: felt and nails", "Replace the old shed roof"),
        (
            "Move the water butt to the far corner of the yard, then connect the overflow",
            "Move the water butt to the far corner of the yard",
        ),
        (
            "Move the water butt to the far corner because the path floods every winter",
            "Move the water butt to the far corner",
        ),
        ("Cut, sand, oil and hang the new gate", "Cut, sand, oil and hang the new gate"),
        (
            "Reorganise everythingintheshedintolabelledcratesbeforewinterarrives",
            "Reorganise everythingintheshedintolabelledcratesbeforewinterarrives",
        ),
    ],
)
def test_without_a_short_name_the_title_is_trimmed(title, text):
    out = of(finished("a", 1, title=title), card("b", title=title))
    assert (out["landed"]["text"], out["next"]["text"]) == (text, text)
    half = of(merge("top", rank=1), fresh("c", title=title))["half"]
    assert half["text"] == text


def test_a_steps_text_is_its_trimmed_title():
    full = step("a", card("x", "done", done=DAY), title="Phase 1: The pond (liner)")
    assert read(project(full))["next"]["text"] == "The pond"


def parked_next(*steps) -> tuple:
    out = read(project(*steps))["next"]
    assert (out["card_id"], out["since"]) == (None, None)
    return out["act"], out["text"], out["workstream_id"]


@pytest.mark.parametrize(
    "cards, state",
    [([], "open"), ([card("a", "done", done=DAY)], "open"), ([], "done")],
    ids=["not_split", "not_close_step", "not_finish"],
)
def test_a_step_holding_parked_cards_is_to_be_unparked(cards, state):
    one = step("a", *cards, state=state, parked=1)
    assert parked_next(one) == ("unpark", "1 parked card", sid("a"))


def test_parked_cards_are_counted_and_name_their_step_only_when_in_one():
    assert parked_next(step("a", parked=3)) == ("unpark", "3 parked cards", sid("a"))
    spread = [step("a", parked=1), step("b", parked=2, position=2)]
    assert parked_next(*spread) == ("unpark", "3 parked cards", None)


@pytest.mark.parametrize(
    "cards, act",
    [([card("a")], "ask"), ([fresh()], "wait"), ([merged()], "close"), ([begun()], "resume")],
    ids=["ask", "wait", "close", "resume"],
)
def test_unparking_is_offered_only_when_nothing_else_applies(cards, act):
    assert read(project(step("one", *cards, parked=2)))["next"]["act"] == act


@pytest.mark.parametrize(
    "cards, act", [([], "split"), ([card("a", "done", done=DAY)], "close_step")]
)
def test_a_step_with_nothing_parked_is_still_split_or_closed_beside_one_that_has(cards, act):
    held = step("held", card("b", "done", done=DAY), parked=1, position=1)
    clean = step("clean", *cards, position=2, status="planned")
    out = read(project(held, clean))["next"]
    assert (out["act"], out["workstream_id"]) == (act, sid("clean"))


def test_parked_cards_in_a_dropped_step_are_not_offered():
    gone = step("gone", state="dropped", parked=2, position=1)
    closed = step("closed", state="done", position=2)
    assert read(project(gone, closed))["next"]["act"] == "finish"
    held = step("held", parked=1, position=3)
    assert parked_next(gone, held) == ("unpark", "1 parked card", sid("held"))


def test_the_project_summary_sazed_reads_keeps_the_lines():
    found = {"slug": "garden", "title": "Garden", "lines": of(merge()), "workstreams": []}
    [brief] = views.projects_view([found], "summary")["projects"]
    assert brief["lines"] == found["lines"]


class CountingPool:
    """Answers the project and workstream reads, nothing else, and counts every question."""

    def __init__(self, count: int, state: str) -> None:
        then = datetime.now(UTC) - DAY
        self.asked = 0
        self.projects, self.steps, self.cards = [], [], []
        for i in range(count):
            pid, ws = uuid.uuid4(), uuid.uuid4()
            road = f"walks-{i}"
            self.projects.append(
                {
                    "id": pid,
                    "slug": f"p{i}",
                    "title": f"Project {i}",
                    "summary": "",
                    "state": state,
                    "rank": i + 1,
                    "repos": [],
                    "plan": road,
                    "latest_update": None,
                    "latest_update_at": None,
                    "updated_at": then,
                    "created_at": then,
                    "map": json.dumps(
                        {
                            "parts": [{"id": "place", "name": "Places", "what": "Where"}],
                            "links": [],
                            "road": road,
                        }
                    ),
                    "map_version": 1,
                    "map_saved_at": then,
                }
            )
            self.steps.append(
                {
                    "id": ws,
                    "project_id": pid,
                    "title": "A first walk",
                    "summary": "",
                    "position": 1,
                    "state": "open",
                    "depends_on": [],
                }
            )
            self.cards.append(card(f"card-{i}") | {"workstream_id": str(ws)})

    async def fetch(self, sql, *args):
        self.asked += 1
        words = " ".join(sql.split())
        if words.startswith("SELECT * FROM projects"):
            return self.projects
        if words.startswith("SELECT * FROM workstreams"):
            return self.steps
        return []

    async def fetchrow(self, sql, *args):
        self.asked += 1
        if " ".join(sql.split()).startswith("SELECT * FROM projects"):
            return next((p for p in self.projects if p["slug"] == args[0]), None)
        return None

    async def fetchval(self, sql, *args):
        self.asked += 1
        return None


def reading(monkeypatch, count=1, state="active") -> CountingPool:
    pool = CountingPool(count, state)
    monkeypatch.setattr(db, "_pool", pool)
    monkeypatch.setattr(projects.service, "cards", AsyncMock(return_value=pool.cards))
    monkeypatch.setattr(projects.board_store, "last_moves", AsyncMock(return_value={}))
    return pool


async def test_the_list_and_one_project_both_carry_its_lines(monkeypatch):
    reading(monkeypatch)
    [listed] = await projects.list_projects()
    one = await projects.get_project("p0")
    assert listed["lines"]["next"]["card_id"] == cid("card-0")
    assert jsonable_encoder(listed["lines"]) == jsonable_encoder(one["lines"])


async def test_a_paused_project_still_gets_its_lines(monkeypatch):
    reading(monkeypatch, state="paused")
    [listed] = await projects.list_projects()
    assert (listed["lines"]["group"], listed["lines"]["next"]["act"]) == ("rest", "ask")


async def test_reading_many_projects_asks_no_more_than_reading_two(monkeypatch):
    two = reading(monkeypatch, 2)
    await projects.list_projects()
    many = reading(monkeypatch, 25)
    listed = await projects.list_projects()
    assert [p["lines"]["next"]["card_id"] for p in listed] == [cid(f"card-{i}") for i in range(25)]
    assert many.asked == two.asked


def day_of(moment: datetime) -> str:
    return moment.astimezone(ZoneInfo("America/New_York")).date().isoformat()


@pytest.mark.parametrize(
    "edited, logged, still_since",
    [
        pytest.param(HOUR, 9 * DAY, 9 * DAY, id="an_edit_is_not_a_move"),
        pytest.param(9 * DAY, HOUR, None, id="a_logged_move_without_an_edit"),
        pytest.param(9 * DAY, None, 9 * DAY, id="not_in_the_log_and_old"),
        pytest.param(HOUR, None, None, id="not_in_the_log_and_new"),
    ],
)
async def test_a_cards_last_move_comes_from_the_move_log(monkeypatch, edited, logged, still_since):
    pool = reading(monkeypatch)
    now = datetime.now(UTC)
    found = card("a", "doing") | {
        "updated_at": now - edited,
        "workstream_id": str(pool.steps[0]["id"]),
    }
    pool.cards[:] = [found]
    moves = {uuid.UUID(found["id"].removeprefix("item:")): now - logged} if logged else {}
    monkeypatch.setattr(projects.board_store, "last_moves", AsyncMock(return_value=moves))
    [listed] = await projects.list_projects()
    for out in (listed["lines"], (await projects.get_project("p0"))["lines"]):
        if still_since:
            assert (out["next"]["act"], out["group"]) == ("resume", "stopped")
            assert out["next"]["since"] == day_of(now - still_since)
        else:
            assert (out["next"]["act"], out["group"]) == ("wait", "moving")


def item(key: str, workstream_id: uuid.UUID, made: datetime) -> dict:
    """A backlog row as the board's item read returns it."""
    empty = (
        "effort impact rank job_id plan_id plan_section plan_version part opening "
        "session_label session_branch pr_repo pr_number decided_at"
    )
    return dict.fromkeys(empty.split()) | {
        "id": uuid.uuid5(_IDS, key),
        "type": "planned",
        "status": "shortlisted",
        "title": key,
        "repos": [],
        "workstream_id": workstream_id,
        "created_at": made,
        "updated_at": datetime.now(UTC),
    }


def filed(monkeypatch, *ages) -> None:
    """One project whose cards are read from item rows, each filed `ages` ago."""
    pool = CountingPool(1, "active")
    now = datetime.now(UTC)
    rows = [item(key, pool.steps[0]["id"], now - age) for key, age in ages]
    monkeypatch.setattr(db, "_pool", pool)
    store = service.store
    monkeypatch.setattr(store, "items", AsyncMock(return_value=rows))
    for owner, name, value in (
        (store, "chains", {}),
        (store, "active_jobs", []),
        (store, "pr_snapshots", {}),
        (store, "last_moves", {}),
        (service.events, "states", {}),
        (service.sessions_store, "recent", []),
    ):
        monkeypatch.setattr(owner, name, AsyncMock(return_value=value))


@pytest.mark.parametrize(
    "ages",
    [[("older", 20 * DAY), ("newer", DAY)], [("newer", DAY), ("older", 20 * DAY)]],
    ids=["older_first", "newer_first"],
)
async def test_the_filing_date_reaches_the_lines_and_not_the_boards_cards(monkeypatch, ages):
    filed(monkeypatch, *ages)
    [listed] = await projects.list_projects()
    assert listed["lines"]["next"]["card_id"] == cid("older")
    cards = (await projects.board())["cards"]
    assert len(cards) == 2
    assert not any("created_at" in c for c in cards)


async def test_the_live_board_reads_projects_without_working_out_their_lines(monkeypatch):
    reading(monkeypatch)
    monkeypatch.setattr(live.record, "confirmations_pending", AsyncMock(return_value=0))
    worked_out = Mock(wraps=lines_module.lines)
    monkeypatch.setattr(lines_module, "lines", worked_out)
    out = await live.summary()
    assert [p["slug"] for p in out["projects"]] == ["p0"]
    assert worked_out.call_count == 0
