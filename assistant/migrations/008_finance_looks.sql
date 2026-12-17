-- Index: how accounts and categories are shown (from their notes)
ALTER TABLE finance_accounts ADD COLUMN institution TEXT;
ALTER TABLE finance_accounts ADD COLUMN initials TEXT;
ALTER TABLE finance_accounts ADD COLUMN color TEXT;
ALTER TABLE finance_categories ADD COLUMN icon TEXT;
