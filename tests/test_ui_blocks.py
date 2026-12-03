"""Chat cards drawn from ui_blocks.yaml, checked against the console's card schemas."""

import json

import pytest

from app.agent.ui_blocks import _rules, build_ui_block
from tests.test_board_views import SCHEMAS, problems

EVENTS = [
    {
        "id": "e1",
        "title": "Standup",
        "start": "2026-12-03T09:00:00-05:00",
        "end": "2026-12-03T09:15:00-05:00",
        "all_day": False,
        "location": None,
    }
]


def _content(result):
    return f'<untrusted_data source="get_events">\n{json.dumps(result)}\n</untrusted_data>'


@pytest.mark.parametrize(
    ("tool_input", "days"),
    [
        ({"days": 1}, 1),
        ({"days": 7}, 7),
        ({"days": 30}, 30),
        ({}, 7),
        ({"days": None}, 7),
        ({"days": "7"}, 7),
        ({"days": True}, 7),
    ],
)
def test_every_calendar_request_draws_the_calendar_card_with_its_days(tool_input, days):
    block = build_ui_block("get_events", tool_input, _content({"events": EVENTS, "count": 1}))
    assert block == {"component": "CalendarWidget", "props": {"events": EVENTS, "days": days}}
    assert problems(block["props"], SCHEMAS["CalendarWidget"]) == []


def test_the_validator_rejects_days_below_one():
    assert problems({"events": [], "days": 0}, SCHEMAS["CalendarWidget"])


def test_every_get_events_rule_names_the_calendar_card():
    assert {rule["component"] for rule in _rules()["get_events"]} == {"CalendarWidget"}
