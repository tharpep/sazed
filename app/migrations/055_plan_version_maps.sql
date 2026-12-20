-- Plan maps (plan 31 v3): each plan version holds its map as data beside its body, and a kind
-- of 'body' or 'map'. A map patch writes kind 'map' and copies the body; pinned by
-- tests/test_plan_map_routes.py and tests/db/test_plan_maps.py
ALTER TABLE plan_versions ADD COLUMN IF NOT EXISTS map JSONB;
ALTER TABLE plan_versions ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'body';
