"""A ranked card's first sentence, read from Postgres."""

import uuid

from app.board import service


async def test_a_ranked_card_reads_its_first_sentence_from_the_table(pool):
    title = uuid.uuid4().hex
    await pool.execute(
        "INSERT INTO backlog_items (type, status, title, fingerprint, source, summary, rank)"
        " VALUES ('planned', 'new', $1, $1, 'console', 'Do this first. Then that.', 1)",
        title,
    )
    try:
        [card] = [c for c in await service.cards() if c["title"] == title]
    finally:
        await pool.execute("DELETE FROM backlog_items WHERE title = $1", title)
    assert card["about"] == "Do this first."
