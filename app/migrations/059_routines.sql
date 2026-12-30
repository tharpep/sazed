-- Things done again and again (app/routines/); prev is the state before the last tap, rev counts its changes.
CREATE TABLE IF NOT EXISTS routines (
    id          UUID PRIMARY KEY,
    title       TEXT NOT NULL,
    rhythm      JSONB NOT NULL,
    last_done   DATE,
    next        DATE NOT NULL,
    gaps        INTEGER[] NOT NULL DEFAULT '{}',
    prev        JSONB,
    stopped     BOOLEAN NOT NULL DEFAULT FALSE,
    rev         INTEGER NOT NULL DEFAULT 1,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
