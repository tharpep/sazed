-- What a finished card changed: a sentence, what to check and two pictures (app/board/results.py).
CREATE TABLE IF NOT EXISTS card_results (
    item_id     UUID PRIMARY KEY REFERENCES backlog_items(id) ON DELETE CASCADE,
    changed     TEXT,
    checks      JSONB NOT NULL DEFAULT '[]'::jsonb,
    before      BYTEA,
    after       BYTEA,
    written_at  TIMESTAMPTZ,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
