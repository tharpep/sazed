-- Pryce's devices and their presence (app/devices/). Presence lives here, never in process memory:
-- conn_id names the socket that owns a device, and a device is online only while last_seen_at is
-- fresh, so a crashed process that left conn_id set reads offline within DEVICE_SILENT_S.
CREATE TABLE IF NOT EXISTS devices (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name          TEXT NOT NULL,
    kind          TEXT NOT NULL
        CHECK (kind IN ('desktop', 'laptop', 'phone', 'display', 'console')),
    platform      TEXT NOT NULL DEFAULT '',
    version       TEXT NOT NULL DEFAULT '',
    actions       JSONB NOT NULL DEFAULT '[]',
    token_hash    TEXT NOT NULL UNIQUE,
    approved_at   TIMESTAMPTZ,
    state         TEXT CHECK (state IN ('active', 'idle', 'locked')),
    conn_id       UUID,
    connected_at  TIMESTAMPTZ,
    last_seen_at  TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
