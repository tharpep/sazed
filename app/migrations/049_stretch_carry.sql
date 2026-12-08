-- pinned by tests/test_stretch_carry.py
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS carry TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS stretch_summary TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS summarized_count INTEGER;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS kind TEXT;
