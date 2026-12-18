-- Index (from account notes): the logo the owner chose, 'nenhum' for none
ALTER TABLE finance_accounts ADD COLUMN logo TEXT;

-- Machine state: losing it costs a sync, or starts Revisar's pages over
ALTER TABLE finance_sync_items ADD COLUMN connector TEXT;  -- picks the automatic logo

CREATE TABLE finance_review_pages (
    token TEXT PRIMARY KEY,
    previous TEXT NOT NULL,
    seen TEXT NOT NULL           -- JSON: ids of the rows shown until that page
);
