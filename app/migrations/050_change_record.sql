-- pinned by tests/test_change_record.py
CREATE TABLE IF NOT EXISTS change_record (
    id BIGSERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor TEXT NOT NULL,
    session_id UUID,
    run_id TEXT,
    interactive BOOLEAN NOT NULL,
    ability TEXT,
    tool TEXT NOT NULL,
    args JSONB NOT NULL DEFAULT '{}',
    class TEXT,
    outward BOOLEAN,
    tainted BOOLEAN NOT NULL DEFAULT false,
    decision TEXT,
    reason TEXT,
    status TEXT NOT NULL CHECK (status IN (
        'checked', 'done', 'failed', 'held', 'released', 'denied', 'expired')),
    approval_id TEXT,
    result_summary TEXT,
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS change_record_run_id_idx ON change_record (run_id);
CREATE INDEX IF NOT EXISTS change_record_session_id_idx ON change_record (session_id);
CREATE INDEX IF NOT EXISTS change_record_tool_at_idx ON change_record (tool, at);
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS consumed_at TIMESTAMPTZ;
ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS consumed_at TIMESTAMPTZ;
