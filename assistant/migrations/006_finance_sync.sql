-- Index additions (derived from the vault)
ALTER TABLE finance_bills ADD COLUMN items INTEGER;      -- sum of the items the bank listed
ALTER TABLE finance_sources ADD COLUMN proposed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE finance_sources ADD COLUMN approved TEXT;    -- AAAA-MM-DD

-- Machine state: losing it costs a sync, never data
CREATE TABLE finance_sync_run (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    attempted_at TEXT,           -- UTC ISO
    finished_at TEXT,
    error TEXT
);

CREATE TABLE finance_sync_items (
    item TEXT PRIMARY KEY,
    checked_at TEXT NOT NULL,
    status TEXT,
    updated_at TEXT,             -- when the bank data was last refreshed
    error TEXT
);

CREATE TABLE finance_sync_accounts (
    id TEXT PRIMARY KEY,         -- the provider's account id
    item TEXT NOT NULL,
    kind TEXT NOT NULL,          -- BANK | CREDIT
    name TEXT NOT NULL,          -- masked
    last_success TEXT,
    error TEXT,
    held INTEGER NOT NULL DEFAULT 0
);

-- A row absent from a complete read is removed only when a later refresh agrees
CREATE TABLE finance_sync_missing (
    source TEXT NOT NULL,
    row_id TEXT NOT NULL,
    first_refresh TEXT NOT NULL,
    PRIMARY KEY (source, row_id)
);
