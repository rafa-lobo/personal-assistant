-- Operational state. Reindexing keeps this metadata and never reads workbooks.
CREATE TABLE shared_finance_exports (
    path TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    version TEXT NOT NULL,
    generated_at TEXT NOT NULL
);
CREATE TABLE shared_finance_export_run (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    attempted_at TEXT NOT NULL,
    last_success TEXT,
    error TEXT
);
