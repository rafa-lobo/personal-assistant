-- Links between transactions, as the pointing row's cells say. finance_transactions is
-- rebuilt from the ledgers, which are read again on startup.
ALTER TABLE finance_transactions ADD COLUMN link TEXT;
ALTER TABLE finance_transactions ADD COLUMN link_suggested TEXT;
CREATE INDEX finance_transactions_link ON finance_transactions(link) WHERE link IS NOT NULL;
-- Link suggestions look for an amount near a date, on every finance page.
CREATE INDEX finance_transactions_amount ON finance_transactions(cents, date);
