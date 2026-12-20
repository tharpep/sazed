"""Replay the latest change_record rows through the policy with and without class changes."""

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

import asyncpg
import yaml

from app.policy.replay import Overrides, replay, validate_overrides

HELP = (
    "Prints rows whose verdict changes under the overrides. "
    "Reads without taints are never recorded, so tightening them cannot show here. "
    "Before uses this machine's settings."
)


def load_overrides(path: Path) -> Overrides:
    overrides = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    validate_overrides(overrides)
    return overrides


def changed_verdicts(rows: list[dict[str, Any]], overrides: Overrides) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        before = replay(row).verdict
        after = replay(row, overrides).verdict
        if before != after:
            out.append(
                {
                    "tool": row["tool"],
                    "actor": row["actor"],
                    "tainted": row["tainted"],
                    "before": before,
                    "after": after,
                }
            )
    return out


async def fetch_rows(dsn: str, limit: int) -> list[dict[str, Any]]:
    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        async with conn.transaction(readonly=True):
            found = await conn.fetch(
                "SELECT tool, args, actor, interactive, tainted, undo_of"
                " FROM change_record ORDER BY id DESC LIMIT $1",
                limit,
            )
    finally:
        await conn.close()
    return [
        {**r, "args": json.loads(r["args"]) if isinstance(r["args"], str) else r["args"]}
        for r in found
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=HELP)
    parser.add_argument("--overrides", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=500)
    args = parser.parse_args()
    rows = asyncio.run(fetch_rows(os.environ["DATABASE_URL"], args.limit))
    for diff in changed_verdicts(rows, load_overrides(args.overrides)):
        print(
            f"{diff['tool']}\t{diff['actor']}\ttainted={diff['tainted']}\t"
            f"{diff['before']} -> {diff['after']}"
        )


if __name__ == "__main__":
    main()
