"""The daily digest: pure shaping of fetched change_record and automation_runs rows."""

from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Literal

from pydantic import BaseModel

MAX_LINES = 200
DETAIL_CHARS = 200
FILER_RUN = "notes-filer"
ASKED = {"held", "released", "denied", "expired"}
FAILED = {"failed", "interrupted"}

Kind = Literal["did", "asked", "failed"]
Outcome = Literal[
    "done",
    "waiting",
    "approved",
    "approved_failed",
    "denied",
    "expired",
    "failed",
    "refused",
    "interrupted",
    "error",
    "missed",
    "undone",
]


class DigestLine(BaseModel):
    id: str
    kind: Kind
    at: datetime
    who: str
    tool: str | None
    effect: str | None
    target: str | None
    outcome: Outcome
    detail: str | None
    verdict: Literal["fine"] | None
    undoable: bool


class Digest(BaseModel):
    timezone: str
    start: datetime
    end: datetime
    lines: list[DigestLine]
    unreviewed: int
    omitted: int


def window(now: datetime, days: int, tz: tzinfo) -> tuple[datetime, datetime]:
    """Local midnight `days - 1` days ago to the next local midnight, as UTC instants."""
    today = now.astimezone(tz).date()

    def midnight(day: date) -> datetime:
        return datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)

    return midnight(today - timedelta(days=days - 1)), midnight(today + timedelta(days=1))


def _first_line(text: str | None) -> str | None:
    lines = (text or "").strip().splitlines()
    return lines[0][:DETAIL_CHARS] if lines else None


def _who(row: dict[str, Any]) -> str:
    if row["actor"] == "think":
        return "Think mode"
    if row["run_id"] == FILER_RUN:
        return "Notes filer"
    return row["automation_name"] or "An automation"


def _asked_outcome(row: dict[str, Any], releases: dict[str, dict[str, Any]]) -> Outcome:
    if row["status"] == "released":
        release = releases.get(row["approval_id"])
        return "approved_failed" if release and release["status"] in FAILED else "approved"
    return "waiting" if row["status"] == "held" else row["status"]


def _record_line(row: dict[str, Any], releases: dict[str, dict[str, Any]]) -> DigestLine | None:
    status = row["status"]
    detail = None
    worked = row
    if status in ASKED:
        kind, outcome = "asked", _asked_outcome(row, releases)
        worked = releases.get(row["approval_id"]) or row
    elif row["approval_id"] is not None:
        return None
    elif status == "done":
        kind, outcome = "did", "done"
    elif status in FAILED:
        kind = "failed"
        if row["decision"] == "block":
            outcome, detail = "refused", _first_line(row["reason"])
        else:
            outcome, detail = status, _first_line(row["result_summary"])
    else:
        return None
    done = worked["status"] == "done"
    if done and worked["undo_of"]:
        outcome = "undone"
    return DigestLine(
        id=f"record:{row['id']}",
        kind=kind,
        at=row["at"],
        who=_who(row),
        tool=row["tool"],
        effect=row["effect"],
        target=row["target"],
        outcome=outcome,
        detail=detail,
        verdict=row["verdict"],
        undoable=done and bool(worked["undo"]) and not worked["undo_of"],
    )


def _run_line(run: dict[str, Any]) -> DigestLine:
    return DigestLine(
        id=f"run:{run['id']}",
        kind="failed",
        at=run["at"],
        who=run["name"],
        tool=None,
        effect=None,
        target=None,
        outcome=run["status"],
        detail=_first_line(run["error"]),
        verdict=run["verdict"],
        undoable=False,
    )


def build(
    records: list[dict[str, Any]],
    runs: list[dict[str, Any]],
    *,
    start: datetime,
    end: datetime,
    timezone: str,
) -> Digest:
    """Shape fetched rows into lines, pairing release rows with asks and folding failed runs."""
    settling = sorted(
        (r for r in records if r["approval_id"] and r["status"] in {"done", *FAILED}),
        key=lambda r: r["at"],
    )
    releases = {r["approval_id"]: r for r in settling}
    run_ids = {str(run["id"]) for run in runs}
    lines = [
        line
        for row in records
        if not (row["status"] in FAILED and row["run_id"] in run_ids)
        if (line := _record_line(row, releases)) is not None
    ]
    lines += [_run_line(run) for run in runs]
    lines.sort(key=lambda line: line.at, reverse=True)
    unreviewed = sum(
        1 for line in lines if line.verdict is None and line.outcome not in {"waiting", "undone"}
    )
    return Digest(
        timezone=timezone,
        start=start,
        end=end,
        lines=lines[:MAX_LINES],
        unreviewed=unreviewed,
        omitted=max(len(lines) - MAX_LINES, 0),
    )
