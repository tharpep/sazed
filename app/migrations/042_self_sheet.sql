-- Sazed's self sheet: the character that words every reply. One current row and a history row
-- per save. No seed here: app/agent/self_sheet.py inserts app/agent/self_sheet_seed.json when the
-- table is empty, so the approved wording lives in one reviewed file.
CREATE TABLE IF NOT EXISTS self_sheet (
    id          SMALLINT PRIMARY KEY CHECK (id = 1),
    sheet       JSONB NOT NULL,
    version     INT NOT NULL,
    updated_by  TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS self_sheet_versions (
    version  INT PRIMARY KEY,
    author   TEXT NOT NULL,
    reason   TEXT NOT NULL,
    sheet    JSONB NOT NULL,
    at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
