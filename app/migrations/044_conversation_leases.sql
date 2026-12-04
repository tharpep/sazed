-- One writer per conversation (app/agent/writer.py): who holds a session's turn and until when.
-- No foreign key: a notice can lease a session before its row exists, and a lease outlives
-- nothing but its own expiry.
CREATE TABLE IF NOT EXISTS conversation_leases (
    session_id    UUID PRIMARY KEY,
    holder        UUID NOT NULL,
    device        TEXT,
    kind          TEXT NOT NULL CHECK (kind IN ('user', 'sazed')),
    acquired_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    heartbeat_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at    TIMESTAMPTZ NOT NULL
);
