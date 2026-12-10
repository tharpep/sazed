"""Card 08add740: migration 053 gives change_record its target, effect, undo link and level."""

import re
from pathlib import Path

import pytest

MIGRATIONS = Path(__file__).parent.parent / "app" / "migrations"
COLUMNS = {"target": "text", "effect": "text", "undo_of": "bigint", "level": "text"}


@pytest.fixture
def sql_053() -> str:
    [path] = MIGRATIONS.glob("053_*.sql")
    return " ".join(re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8")).lower().split())


@pytest.mark.parametrize(("column", "sql_type"), COLUMNS.items())
def test_migration_053_adds_each_column_as_a_nullable_one_it_can_add_twice(
    sql_053, column, sql_type
):
    added = re.search(
        rf"alter table change_record add column if not exists {column} {sql_type}\b([^;,]*)",
        sql_053,
    )
    assert added is not None
    assert "not null" not in added.group(1)


def test_migration_053_adds_nothing_without_if_not_exists(sql_053):
    assert sql_053.count("add column") == sql_053.count("add column if not exists") == len(COLUMNS)
    assert "drop " not in sql_053
