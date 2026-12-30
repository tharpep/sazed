-- Things done again and again (app/routines/); prev is the state before the last tap, for its undo.
CREATE TABLE IF NOT EXISTS routines (
    id          UUID PRIMARY KEY,
    title       TEXT NOT NULL,
    rhythm      JSONB NOT NULL,
    last_done   DATE,
    next        DATE NOT NULL,
    gaps        INTEGER[] NOT NULL DEFAULT '{}',
    prev        JSONB,
    stopped     BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
