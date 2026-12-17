-- Index: the owner's own account at this bank is paid for this category (`proprio_banco`)
ALTER TABLE finance_categories ADD COLUMN own_bank TEXT;

-- Machine state: the daily review reminder
CREATE TABLE finance_alerts (
    day TEXT PRIMARY KEY,        -- local AAAA-MM-DD
    attempted_at TEXT NOT NULL,  -- UTC ISO
    result TEXT NOT NULL
);
