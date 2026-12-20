-- pinned by tests/test_undo.py and tests/db/test_migrations.py
ALTER TABLE change_record ADD COLUMN IF NOT EXISTS undo JSONB;
ALTER TABLE change_record ADD COLUMN IF NOT EXISTS target_version TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS change_record_one_live_undo_idx ON change_record (undo_of) WHERE status IN ('checked', 'done');
