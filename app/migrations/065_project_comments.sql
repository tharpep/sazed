-- Comments pinned to a project's boxes, steps and finished steps (app/board/comments.py).
CREATE TABLE IF NOT EXISTS project_comments (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id  UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    on_kind     TEXT NOT NULL CHECK (on_kind IN ('part', 'step', 'past', 'project')),
    on_id       TEXT NOT NULL,
    on_name     TEXT NOT NULL,              -- the name at the time
    text        TEXT NOT NULL CHECK (char_length(text) BETWEEN 1 AND 2000),
    reader      TEXT NOT NULL CHECK (reader IN ('claude', 'sazed')),
    state       TEXT NOT NULL
                CHECK (state IN ('sent', 'reading', 'working', 'asks', 'done', 'failed', 'kept')),
    answer      TEXT,
    choices     JSONB,
    picked      TEXT,
    changes     JSONB NOT NULL DEFAULT '[]'::jsonb,
    press       TEXT,                       -- a card id to open
    taken_by    TEXT,
    undone_at   TIMESTAMPTZ,
    closed_at   TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS project_comments_open
    ON project_comments (project_id) WHERE closed_at IS NULL;
