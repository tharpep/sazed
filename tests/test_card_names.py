"""Short card names without a database: what is refused, and when the namer runs."""

import asyncio

import pytest
import pytest_asyncio

from app.board import names
from app.config import settings


@pytest.mark.parametrize(
    "answer",
    [
        "Photos are safe " + "a" * 45,
        "one two three four five six seven eight nine ten eleven",
        "Photos are safe\nand sound",
        "See https://example.test/photos",
        "See www.example.test",
        "",
        "   ",
        None,
        7,
    ],
    ids=[
        "over-60-characters",
        "eleven-words",
        "line-break",
        "link",
        "bare-www-link",
        "empty",
        "blank",
        "null",
        "number",
    ],
)
def test_an_answer_that_is_not_a_short_plain_line_is_refused(answer):
    assert names.clean(answer) is None


@pytest.mark.parametrize(
    "answer",
    [
        "Old photos are backed up every night",
        "one two three four five six seven eight nine ten",
        "a" * 60,
    ],
)
def test_a_short_plain_line_is_kept_as_written(answer):
    assert names.clean(answer) == answer


class Runs:
    """Stands in for one naming run, counting them and failing when told to."""

    def __init__(self) -> None:
        self.count = 0
        self.fail = False

    async def __call__(self) -> int:
        self.count += 1
        if self.fail:
            raise RuntimeError("the model is down")
        return 0


@pytest_asyncio.fixture
async def runs(monkeypatch):
    runs = Runs()
    monkeypatch.setattr(names, "name_due", runs)
    monkeypatch.setattr(names, "SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(settings, "worker_key", "worker-key")
    monkeypatch.setattr(settings, "database_url", "postgresql://unused.test/sazed")
    yield runs
    await names.stop()


async def until(reached, seconds: float = 2.0) -> None:
    async with asyncio.timeout(seconds):
        while not reached():
            await asyncio.sleep(0.01)


async def test_missed_cards_are_picked_up_on_a_timer(runs, monkeypatch):
    monkeypatch.setattr(names, "CHECK_SECONDS", 0.02)
    await names.start()
    await until(lambda: runs.count >= 3)


async def test_filing_or_renaming_runs_the_namer_before_the_timer_is_due(runs, monkeypatch):
    monkeypatch.setattr(names, "CHECK_SECONDS", 60)
    await names.start()
    await until(lambda: runs.count == 1)

    names.name_soon()

    await until(lambda: runs.count == 2)


async def test_a_failed_run_is_not_tried_again_at_once_even_when_cards_are_filed(runs, monkeypatch):
    monkeypatch.setattr(names, "CHECK_SECONDS", 60)
    runs.fail = True
    await names.start()
    await until(lambda: runs.count == 1)

    for _ in range(20):
        names.name_soon()
        await asyncio.sleep(0.01)

    assert runs.count == 1


async def test_a_failed_run_is_tried_again_later(runs, monkeypatch):
    monkeypatch.setattr(names, "CHECK_SECONDS", 0.02)
    runs.fail = True
    await names.start()
    await until(lambda: runs.count >= 2)


async def test_nothing_runs_away_from_the_homelab(runs, monkeypatch):
    monkeypatch.setattr(settings, "worker_key", "")
    monkeypatch.setattr(names, "CHECK_SECONDS", 0.01)

    await names.start()
    names.name_soon()
    await asyncio.sleep(0.1)

    assert runs.count == 0
