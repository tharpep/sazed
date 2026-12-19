-- pinned by tests/test_record_digest.py
ALTER TABLE change_record ADD COLUMN IF NOT EXISTS verdict TEXT CHECK (verdict IN ('fine'));
ALTER TABLE change_record ADD COLUMN IF NOT EXISTS verdict_at TIMESTAMPTZ;
ALTER TABLE automation_runs ADD COLUMN IF NOT EXISTS verdict TEXT CHECK (verdict IN ('fine'));
ALTER TABLE automation_runs ADD COLUMN IF NOT EXISTS verdict_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS change_record_at_idx ON change_record (at);
CREATE INDEX IF NOT EXISTS automation_runs_session_id_idx ON automation_runs (session_id);
CREATE INDEX IF NOT EXISTS change_record_approval_id_idx ON change_record (approval_id);
