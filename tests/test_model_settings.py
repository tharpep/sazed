"""Every model a setting names by default is one job creation accepts."""

import pytest

from app.board import profiles as registry
from app.config import Settings

ALLOWLIST_BY_ENGINE = [("agy", "agy_models"), ("claude", "claude_models")]


def _default(setting: str):
    return Settings.model_fields[setting].default


@pytest.mark.parametrize("setting", ["scout_research_model", "scout_judge_model"])
def test_a_scout_model_is_on_the_agy_allowlist(setting):
    assert _default(setting) in _default("agy_models")


@pytest.mark.parametrize(("engine", "allowlist"), ALLOWLIST_BY_ENGINE)
def test_an_engines_default_model_is_on_its_allowlist(engine, allowlist):
    assert _default("default_model_by_engine")[engine] in _default(allowlist)


@pytest.mark.parametrize(("engine", "allowlist"), ALLOWLIST_BY_ENGINE)
def test_the_registry_can_hold_every_allowed_model(engine, allowlist):
    assert all(registry.MODELS[engine].match(model) for model in _default(allowlist))
