"""Renumbering ranks is bookkeeping: it must not look like a card moved."""

import uuid
from unittest.mock import AsyncMock

from app.backlog import store


async def test_renumbering_ranks_leaves_updated_at_alone():
    conn = AsyncMock()
    await store._renumber(conn, [uuid.uuid4(), uuid.uuid4()])
    written = [call.args[0] for call in conn.execute.await_args_list]
    assert any("rank" in sql for sql in written)
    assert not any("updated_at" in sql for sql in written)
