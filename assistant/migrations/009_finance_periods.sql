-- Index: what a date decides. The notes and ledgers are read again on startup.
ALTER TABLE finance_accounts ADD COLUMN cycles TEXT;         -- JSON [[month, closing, due]], JSON null = invalid
ALTER TABLE finance_accounts ADD COLUMN spaces TEXT;         -- JSON [[from, space]], JSON null = invalid
ALTER TABLE finance_accounts ADD COLUMN history_error TEXT;
-- finance_transactions.space is only the old cell: the space is derived when read
ALTER TABLE finance_transactions ADD COLUMN space_override TEXT;
