-- When a phone message may buzz (app/buzzes/); buzz_kinds holds only the kinds that were changed.
CREATE TABLE IF NOT EXISTS buzz_kinds (
    kind        TEXT PRIMARY KEY,
    "on"        BOOLEAN NOT NULL,
    repeats     TEXT,
    at_night    BOOLEAN NOT NULL,
    muted_at    TIMESTAMPTZ,
    changed_at  TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS buzzes (
    id             UUID PRIMARY KEY,
    at             TIMESTAMPTZ NOT NULL,
    last_at        TIMESTAMPTZ NOT NULL,
    kind           TEXT NOT NULL,
    subjects       TEXT[] NOT NULL DEFAULT '{}',
    open_subjects  TEXT[] NOT NULL DEFAULT '{}',
    level          INTEGER,
    title          TEXT NOT NULL,
    message        TEXT NOT NULL,
    refs           JSONB NOT NULL DEFAULT '{}',
    url            TEXT,
    state          TEXT NOT NULL CHECK (state IN ('waiting', 'buzzed', 'held')),
    why            TEXT NOT NULL,
    times          INTEGER NOT NULL DEFAULT 1,
    buzzed_at      TIMESTAMPTZ,
    opened_at      TIMESTAMPTZ,
    seen_at        TIMESTAMPTZ,
    cleared_at     TIMESTAMPTZ,
    correction     JSONB
);

CREATE INDEX IF NOT EXISTS buzzes_kind_at ON buzzes (kind, at DESC);
CREATE INDEX IF NOT EXISTS buzzes_last_at ON buzzes (last_at);
