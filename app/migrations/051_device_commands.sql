CREATE TABLE IF NOT EXISTS device_commands (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id     UUID NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    action        TEXT NOT NULL CHECK (action IN ('notify', 'receive')),
    args          JSONB NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sent', 'done', 'failed', 'expired')),
    requested_by  TEXT NOT NULL,
    fallback      TEXT CHECK (fallback IN ('pushover')),
    result        JSONB,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at    TIMESTAMPTZ NOT NULL,
    sent_at       TIMESTAMPTZ,
    done_at       TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_device_commands_device
    ON device_commands (device_id, status, created_at);

CREATE OR REPLACE FUNCTION device_command_notify() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('device_command', NEW.device_id::text);
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS device_command_notify_trg ON device_commands;
CREATE TRIGGER device_command_notify_trg AFTER INSERT ON device_commands
    FOR EACH ROW EXECUTE FUNCTION device_command_notify();

CREATE OR REPLACE FUNCTION activity_on_device_command() RETURNS trigger AS $$
DECLARE
    dname TEXT;
    what  TEXT;
BEGIN
    SELECT name INTO dname FROM devices WHERE id = NEW.device_id;
    dname := coalesce(dname, 'a device');
    what := CASE
        WHEN NEW.action = 'notify' THEN 'a notification'
        WHEN NEW.args ? 'url' THEN 'a link'
        ELSE 'text'
    END;
    IF TG_OP = 'INSERT' THEN
        PERFORM activity_emit(
            'device',
            CASE WHEN NEW.fallback = 'pushover'
                THEN dname || ' is offline; sent ' || what || ' to the phone'
                ELSE 'Sent ' || what || ' to ' || dname
            END,
            'info', 'device:' || NEW.id,
            jsonb_build_object('device', NEW.device_id, 'device_command', NEW.id),
            jsonb_build_object('action', NEW.action, 'requested_by', NEW.requested_by), NULL);
    ELSIF NEW.status IS DISTINCT FROM OLD.status
          AND NEW.status IN ('done', 'failed', 'expired') THEN
        PERFORM activity_emit(
            'device',
            CASE
                WHEN NEW.status = 'done' THEN dname || ' showed ' || what
                WHEN NEW.status = 'failed' THEN dname || ' could not show ' || what
                WHEN NEW.fallback = 'pushover' THEN dname || ' missed ' || what
                                                    || '; sent to the phone'
                ELSE dname || ' never got ' || what
            END,
            CASE NEW.status WHEN 'done' THEN 'ok' WHEN 'failed' THEN 'error' ELSE 'info' END,
            'device:' || NEW.id,
            jsonb_build_object('device', NEW.device_id, 'device_command', NEW.id),
            jsonb_build_object('action', NEW.action, 'requested_by', NEW.requested_by,
                               'result', NEW.result, 'fallback', NEW.fallback), NULL);
    END IF;
    RETURN NEW;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'activity_on_device_command: %', SQLERRM;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS activity_device_command_trg ON device_commands;
CREATE TRIGGER activity_device_command_trg AFTER INSERT OR UPDATE OF status ON device_commands
    FOR EACH ROW EXECUTE FUNCTION activity_on_device_command();
