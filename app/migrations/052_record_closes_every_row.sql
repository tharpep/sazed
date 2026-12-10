-- pinned by tests/test_record_sweep.py
ALTER TABLE change_record DROP CONSTRAINT IF EXISTS change_record_status_check;
ALTER TABLE change_record ADD CONSTRAINT change_record_status_check CHECK (status IN (
    'checked', 'done', 'failed', 'held', 'released', 'denied', 'expired', 'interrupted'));
ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS run_id TEXT;
ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS tainted BOOLEAN NOT NULL DEFAULT false;
