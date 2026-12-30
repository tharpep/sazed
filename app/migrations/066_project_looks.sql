-- When Pryce was last on a project's page, and what he opened there (app/board/looks.py).
CREATE TABLE IF NOT EXISTS project_looks (
    project_id  UUID PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    since       TIMESTAMPTZ,                -- the visit before this one; NULL on the first
    looked_at   TIMESTAMPTZ NOT NULL,
    opened      JSONB NOT NULL DEFAULT '[]'::jsonb,
    parts       JSONB NOT NULL DEFAULT '[]'::jsonb,  -- the map's part ids at `since`
    seen        JSONB NOT NULL DEFAULT '[]'::jsonb   -- the map's part ids at `looked_at`
);
