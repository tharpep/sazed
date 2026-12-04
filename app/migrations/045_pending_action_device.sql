-- pinned by tests/test_pending_confirmation.py
ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS device TEXT;
