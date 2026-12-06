-- pinned by tests/test_main_conversation.py
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS conversation TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS closed_by TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS last_user_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS sessions_conversation_created
    ON sessions (conversation, created_at DESC) WHERE conversation IS NOT NULL;
