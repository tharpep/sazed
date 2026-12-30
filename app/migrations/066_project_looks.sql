-- What a project's page said when Pryce was last on it, and the visit before (app/board/looks.py).
CREATE TABLE IF NOT EXISTS project_looks (
    project_id  UUID PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    since       TIMESTAMPTZ,                -- the visit before this one; NULL on the first
    looked_at   TIMESTAMPTZ NOT NULL,
    opened      JSONB NOT NULL DEFAULT '[]'::jsonb,
    before      JSONB,                      -- the page at `since`
    seen        JSONB NOT NULL              -- the page at `looked_at`
);
