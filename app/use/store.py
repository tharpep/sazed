"""Postgres access for the use counts: page_opens (migration 063), and reads of buzzes."""

from datetime import date, datetime

from asyncpg import Record

from app.db import get_pool


async def add(day: date, page: str, device: str) -> None:
    await get_pool().execute(
        "INSERT INTO page_opens (day, page, device, opens) VALUES ($1, $2, $3, 1)"
        " ON CONFLICT (day, page, device) DO UPDATE SET opens = page_opens.opens + 1",
        day,
        page,
        device,
    )


async def first_day() -> date | None:
    return await get_pool().fetchval("SELECT min(day) FROM page_opens")


async def opens(first: date, last: date) -> list[Record]:
    """Each page and device's opens from `first` to `last`, both counted."""
    return await get_pool().fetch(
        "SELECT page, device, sum(opens)::int AS opens FROM page_opens"
        " WHERE day BETWEEN $1 AND $2 GROUP BY page, device",
        first,
        last,
    )


async def buzzes(start: datetime, end: datetime) -> Record:
    """What reached the phone, was opened and was marked wrong from `start` to before `end`.

    One press marks every row of its kind and state, so those rows count once.
    """
    return await get_pool().fetchrow(
        "SELECT count(*) FILTER (WHERE buzzed_at >= $1 AND buzzed_at < $2) AS reached,"
        " count(*) FILTER (WHERE buzzed_at >= $1 AND buzzed_at < $2 AND opened_at IS NOT NULL)"
        " AS opened,"
        " count(DISTINCT CASE WHEN correction ? 'waiting' THEN id::text ELSE kind || ' ' || state END)"
        " FILTER (WHERE at >= $1 AND at < $2 AND correction IS NOT NULL) AS wrong"
        " FROM buzzes",
        start,
        end,
    )


async def oldest_buzz() -> datetime | None:
    return await get_pool().fetchval("SELECT min(at) FROM buzzes")
