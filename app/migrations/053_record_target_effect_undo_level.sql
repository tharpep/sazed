-- pinned by tests/test_record_columns.py
ALTER TABLE change_record ADD COLUMN IF NOT EXISTS target TEXT;
ALTER TABLE change_record ADD COLUMN IF NOT EXISTS effect TEXT;
ALTER TABLE change_record ADD COLUMN IF NOT EXISTS undo_of BIGINT REFERENCES change_record(id);
ALTER TABLE change_record ADD COLUMN IF NOT EXISTS level TEXT;
