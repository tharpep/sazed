"""Finance tools: the account and recurring charge API replaces the budget and subscription tools."""

import json

import pytest

from app.agent import tools
from app.config import settings

OLD_SUBSCRIPTION_NAMES = (
    "get_subscriptions", "add_subscription", "update_subscription", "delete_subscription",
)

NEW_TOOLS = {
    "finance_overview": ("GET", "/finance/overview", []),
    "add_balance": ("POST", "/finance/accounts/{account_id}/snapshots", ["account_id"]),
    "correct_balance": ("POST", "/finance/snapshots/{snapshot_id}/correct", ["snapshot_id"]),
    "add_account": ("POST", "/finance/accounts", []),
    "update_account": ("PATCH", "/finance/accounts/{account_id}", ["account_id"]),
    "get_recurring_charges": ("GET", "/finance/charges", []),
    "add_recurring_charge": ("POST", "/finance/charges", []),
    "update_recurring_charge": ("PATCH", "/finance/charges/{charge_id}", ["charge_id"]),
    "delete_recurring_charge": ("DELETE", "/finance/charges/{charge_id}", ["charge_id"]),
}

FINANCE_WRITES = (
    "add_balance", "correct_balance", "add_account", "update_account",
    "add_recurring_charge", "update_recurring_charge", "delete_recurring_charge",
)


def _by_name() -> dict[str, tools.ToolDef]:
    return {t.name: t for t in tools.TOOLS}


def test_no_tool_mentions_budget_or_old_subscription_names():
    for tool in tools.TOOLS:
        text = json.dumps([tool.name, tool.description, tool.input_schema, tool.endpoint]).lower()
        assert "budget" not in text, tool.name
        assert tool.name not in OLD_SUBSCRIPTION_NAMES


def test_no_list_or_set_mentions_budget_or_old_subscription_names():
    collections = {
        "_CACHEABLE_TOOLS": tools._CACHEABLE_TOOLS,
        "THINK_TOOLS": tools.THINK_TOOLS,
        "_WRITE_CATEGORIES": set(tools._WRITE_CATEGORIES),
        "sonnet_write_tools": set(settings.sonnet_write_tools),
        "sensitive_tools": set(settings.sensitive_tools),
        "untrusted_content_tools": set(settings.untrusted_content_tools),
    }
    for category, names in tools._CATEGORY_READS.items():
        collections[f"_CATEGORY_READS[{category}]"] = set(names)
    for category, names in tools.TOOL_CATEGORIES.items():
        collections[f"TOOL_CATEGORIES[{category}]"] = set(names)
    for label, names in collections.items():
        for name in names:
            assert "budget" not in name, label
            assert name not in OLD_SUBSCRIPTION_NAMES, label


@pytest.mark.parametrize("name", NEW_TOOLS)
def test_new_tool_has_method_endpoint_and_path_params(name):
    method, endpoint, path_params = NEW_TOOLS[name]
    tool = _by_name()[name]
    assert (tool.method, tool.endpoint, list(tool.path_params)) == (method, endpoint, path_params)


def test_required_arguments():
    by_name = _by_name()
    assert set(by_name["add_balance"].input_schema["required"]) == {"account_id", "value"}
    assert set(by_name["correct_balance"].input_schema["required"]) == {"snapshot_id", "value"}


def test_finance_overview_is_cacheable_a_finance_read_and_a_think_tool():
    assert "finance_overview" in tools._CACHEABLE_TOOLS
    assert "finance_overview" in tools._CATEGORY_READS["finance"]
    assert "finance_overview" in tools.THINK_TOOLS


def test_no_finance_write_is_a_think_tool():
    for name in FINANCE_WRITES:
        assert name not in tools.THINK_TOOLS


@pytest.mark.parametrize("name", FINANCE_WRITES)
def test_finance_write_maps_to_the_finance_category(name):
    assert tools._WRITE_CATEGORIES[name] == "finance"
    assert name in tools.TOOL_CATEGORIES["finance"]
    assert name in settings.sonnet_write_tools


def test_finance_write_clears_the_cached_overview():
    key = ("finance_overview", ())
    tools._TOOL_CACHE[key] = "cached"
    tools.invalidate_tool_cache("add_balance")
    assert key not in tools._TOOL_CACHE


def test_deleting_a_recurring_charge_is_sensitive():
    assert "delete_recurring_charge" in settings.sensitive_tools


@pytest.mark.parametrize("message", ["checking is 2,340", "what is my net worth"])
def test_balance_messages_select_finance(message):
    assert "finance" in tools.select_categories(message)
