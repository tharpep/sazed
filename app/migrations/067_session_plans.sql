-- The plan a session's main thread last reported (app/sessions/, the `plan` event): a list of
-- {title, status, began_at}, with the (ts, seq) of the event that set it.
ALTER TABLE agent_sessions ADD COLUMN IF NOT EXISTS plan JSONB;
ALTER TABLE agent_sessions ADD COLUMN IF NOT EXISTS plan_ts DOUBLE PRECISION;
ALTER TABLE agent_sessions ADD COLUMN IF NOT EXISTS plan_seq INT;
