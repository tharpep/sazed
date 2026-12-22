"""Migration 035 seeds the job profiles with the values of the code table it replaced, so a job
created after the switch runs exactly as one created before it."""

import re
from unittest.mock import AsyncMock

import pytest

from app.board import profiles as registry
from app.config import Settings
from app.jobs import profiles, service
from app.migrations import _MIGRATIONS_DIR


def _default(setting: str):
    return Settings.model_fields[setting].default


# The table app/jobs/profiles.py held until migration 035: name -> (engine, capability, model,
# timeout_s, max_tool_calls).
OLD_TABLE = {
    "research_quick": ("agy", "research", "gemini-3.8-flash-high", 300, 30),
    "research_deep": ("agy", "research", "gemini-3.8-flash-high", 600, 80),
    "second_opinion": ("agy", "research", "gemini-3.8-flash-high", 300, 20),
    "review": ("claude", "review", "claude-sonnet-5-5", 900, 150),
    "change": ("claude", "change", "claude-sonnet-5-5", 1800, 200),
}

_ROW = re.compile(
    r"\('(\w+)', '(\w+)', '(\w+)', '([^']+)', (NULL|'\w+'), (NULL|[\d.]+), (\d+), (NULL|\d+),"
)


def _seeded() -> dict[str, tuple]:
    sql = (_MIGRATIONS_DIR / "035_one_registry_and_run_states.sql").read_text(encoding="utf-8")
    return {m[0]: m[1:] for m in _ROW.findall(sql)}


def test_job_profiles_are_seeded_with_the_old_values():
    seeded = _seeded()
    for name, (engine, capability, model, timeout_s, max_tool_calls) in OLD_TABLE.items():
        row = seeded[name]
        assert row == (
            engine,
            capability,
            model,
            "NULL",
            "NULL",
            str(timeout_s),
            str(max_tool_calls),
        ), name


def test_flash_is_seeded_complete():
    assert _seeded()["flash"] == (
        "agy",
        "change",
        "gemini-3.8-flash-high",
        "'high'",
        "0.5",
        "1200",
        "NULL",
    )


_RETIRED = re.compile(r"AND model IN \(([^)]+)\)")
_SAME_EFFORT = re.compile(r"replace\(model, '([^']+)', '([^']+)'\)")
_BY_NAME = re.compile(r"WHEN name IN \(([^)]+)\) AND model = '([^']+)'\s+THEN '([^']+)'")


def _quoted(sql_list: str) -> list[str]:
    return re.findall(r"'([^']+)'", sql_list)


def _after_046(name: str, model: str) -> str:
    sql = (_MIGRATIONS_DIR / "046_agy_hydrogen_models.sql").read_text(encoding="utf-8")
    if model not in _quoted(_RETIRED.search(sql).group(1)):
        return model
    assert len(re.findall(r"\bWHEN\b", sql)) == 1
    names, from_model, to_model = _BY_NAME.search(sql).groups()
    if name in _quoted(names) and model == from_model:
        return to_model
    old, new = _SAME_EFFORT.search(sql).groups()
    return model.replace(old, new)


def test_no_seeded_agy_profile_is_left_on_a_model_job_creation_refuses():
    """Migration 046 moves every agy profile migration 035 seeded onto the allowlist."""
    seeded = {name: row[2] for name, row in _seeded().items() if row[0] == "agy"}
    assert set(seeded) == {"research_quick", "research_deep", "second_opinion", "flash"}
    after = {name: _after_046(name, model) for name, model in seeded.items()}
    assert set(after.values()) <= set(_default("agy_models"))


def test_flash_keeps_the_effort_its_effort_column_names():
    """agy refuses a model whose effort suffix disagrees with --effort; flash passes both."""
    flash = _seeded()["flash"]
    assert _after_046("flash", flash[2]).endswith("-" + flash[3].strip("'"))


def registry_rows() -> dict[str, dict]:
    """The job profiles as the registry returns them after migrations 035 and 046."""
    keys = ("engine", "capability", "model", "timeout_s", "max_tool_calls")
    rows = {name: dict(zip(keys, values, strict=True)) for name, values in OLD_TABLE.items()}
    for name, row in rows.items():
        row["model"] = _after_046(name, row["model"])
    return rows


def fake_registry(monkeypatch) -> dict[str, dict]:
    rows = registry_rows()

    async def fetch(name):
        return rows.get(name)

    monkeypatch.setattr(registry, "fetch", fetch)
    return rows


@pytest.mark.parametrize(
    ("name", "kwargs", "expected"),
    [
        ("research_quick", {}, ("agy", "gemini-4-hydrogen-high", "research", 300, 30)),
        (
            "research_quick",
            {"agent": "agy"},
            ("agy", "gemini-4-hydrogen-high", "research", 300, 30),
        ),
        ("research_deep", {}, ("agy", "gemini-4-hydrogen-xhigh", "research", 600, 80)),
        ("second_opinion", {}, ("agy", "gemini-4-hydrogen-xhigh", "research", 300, 20)),
        ("review", {}, ("claude", "claude-sonnet-5-5", "review", 900, 150)),
        ("change", {}, ("claude", "claude-sonnet-5-5", "change", 1800, 200)),
        (
            "change",
            {"model": "claude-opus-5-5"},
            ("claude", "claude-opus-5-5", "change", 1800, 200),
        ),
        ("review", {"source": "webhook"}, ("agy", "gemini-4-hydrogen-high", "review", 900, 150)),
        ("change", {"source": "webhook"}, ("claude", "claude-sonnet-5-5", "change", 1800, 200)),
    ],
)
async def test_each_job_resolves_as_it_did_from_the_code_table(monkeypatch, name, kwargs, expected):
    fake_registry(monkeypatch)
    run = await profiles.resolve(name, **{"source": "console", **kwargs})
    assert (run.agent, run.model, run.profile, run.timeout_s, run.max_tool_calls) == expected


async def test_a_registry_edit_reaches_the_next_job(monkeypatch):
    rows = fake_registry(monkeypatch)
    rows["research_deep"] = {**rows["research_deep"], "timeout_s": 900, "max_tool_calls": 120}
    run = await profiles.resolve("research_deep", source="console")
    assert (run.timeout_s, run.max_tool_calls) == (900, 120)


async def _created_research(monkeypatch, depth):
    created = []

    async def create_job(**kwargs):
        created.append(kwargs)
        return kwargs

    async def no_cap(*args):
        return None

    monkeypatch.setattr(service.settings, "worker_key", "test-key")
    monkeypatch.setattr(service.store, "create_job", create_job)
    monkeypatch.setattr(service, "_check_cap", no_cap)
    monkeypatch.setattr(service, "_atlas_index", AsyncMock(return_value=""))
    await service.create_research("Best NVMe?", depth, requested_by="console")
    return created[0]


async def test_deep_research_runs_on_its_own_profile_not_the_quick_one(monkeypatch):
    rows = fake_registry(monkeypatch)
    rows["research_quick"] = {**rows["research_quick"], "model": "gemini-quick-edit"}
    rows["research_deep"] = {**rows["research_deep"], "model": "gemini-3.8-pro"}
    monkeypatch.setattr(service.settings, "agy_models", ["gemini-3.8-pro", "gemini-quick-edit"])
    job = await _created_research(monkeypatch, "deep")
    assert (job["agent"], job["model"], job["params"]["timeout_s"]) == (
        "agy",
        "gemini-3.8-pro",
        600,
    )


async def test_a_registry_row_on_a_retired_model_is_refused_before_it_is_queued(monkeypatch):
    rows = fake_registry(monkeypatch)
    rows["research_deep"] = {**rows["research_deep"], "model": "gemini-3.8-flash-high"}
    with pytest.raises(service.JobError, match="not allowed for agy"):
        await _created_research(monkeypatch, "deep")


async def test_a_missing_job_profile_is_a_job_error(monkeypatch):
    rows = fake_registry(monkeypatch)
    del rows["research_deep"]
    with pytest.raises(service.JobError, match="research_deep"):
        await _created_research(monkeypatch, "deep")
