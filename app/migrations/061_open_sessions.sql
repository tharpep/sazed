-- The Claude Code sessions a computer says are open (app/devices/, the `sessions` frame). heard_at is
-- the last frame that listed the session, so a closed one keeps the moment it was last seen open.
-- since is when the status last changed, NULL while it was never seen to change. A session first
-- listed as waiting with no hook record starts it at that first frame.
ALTER TABLE devices ADD COLUMN IF NOT EXISTS sessions_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS open_sessions (
    session_id   TEXT PRIMARY KEY,
    device_id    UUID NOT NULL REFERENCES devices (id) ON DELETE CASCADE,
    name         TEXT,
    status       TEXT NOT NULL CHECK (status IN ('busy', 'waiting', 'idle')),
    waiting_for  TEXT,
    started_at   TIMESTAMPTZ,
    since        TIMESTAMPTZ,
    heard_at     TIMESTAMPTZ NOT NULL,
    open         BOOLEAN NOT NULL,
    closed_at    TIMESTAMPTZ            -- the frame that first left it out; NULL while open
);
