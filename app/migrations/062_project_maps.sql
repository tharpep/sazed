-- A project's map (app/board/project_map.py): the short list an agent writes, saved whole with a
-- version so two agents can't overwrite each other, and the part of it each card belongs to.
ALTER TABLE projects ADD COLUMN IF NOT EXISTS map JSONB;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS map_version INT NOT NULL DEFAULT 0;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS map_saved_at TIMESTAMPTZ;
ALTER TABLE backlog_items ADD COLUMN IF NOT EXISTS part TEXT;
