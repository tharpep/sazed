-- A card's short plain name (app/board/names.py) and the title it was written for; a rename
-- leaves short_for behind, which hides the name and marks the card for a new one.
ALTER TABLE backlog_items ADD COLUMN IF NOT EXISTS short TEXT;
ALTER TABLE backlog_items ADD COLUMN IF NOT EXISTS short_for TEXT;
