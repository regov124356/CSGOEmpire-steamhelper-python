-- Attribute purchases to the account that made them.
--
-- Why: the fleet runs two Steam/Empire/CSFloat accounts (the split exists because
-- Steam caps an inventory at 1000 items). Until now purchased_skins pooled both,
-- so there was no way to answer "which account is holding this stock" -- and the
-- sell report reads inventory PER account (separate CSFloat keys) while costing it
-- against the pooled table.
--
-- Backfill: rows written before this migration keep account_id NULL. They cannot be
-- attributed from the data we hold -- purchased_skins.asset_id is the SELLER-side id
-- from the Steam offer, so it matches nothing on our side, and neither Empire nor
-- CSFloat ids are stored per account. Attributing history would mean replaying each
-- account's Empire trade history and matching empire_tradeoffer_id. Left undone on
-- purpose; NULL reads as "unknown (pre-2026-07-31)".
--
-- Idempotent: safe to run twice.
--   psql -h 127.0.0.1 -U trader -d trading_steam -f db/migrate_2026-07-31_accounts.sql

BEGIN;

-- id = accounts.account_id(user): the sanitised Steam username, e.g.
-- 'turkey_regginov'. Same value TradeBot already carries as `label`
-- (fleet_run.py passes label=rt.account_id), so the write path needs no new
-- plumbing to know who it is.
CREATE TABLE IF NOT EXISTS accounts (
    id            text PRIMARY KEY,
    steam_id      bigint UNIQUE,   -- known once we log in / read CSFloat /me
    csfloat_user  text,            -- CSFloat username, for cross-checking a key
    note          text
);

ALTER TABLE purchased_skins
    ADD COLUMN IF NOT EXISTS account_id text REFERENCES accounts(id);

-- The sell report's hot path: "newest purchases of this item on this account".
CREATE INDEX IF NOT EXISTS purchased_skins_account_item_date_idx
    ON purchased_skins (account_id, item_id, purchased_date DESC);

INSERT INTO accounts (id, steam_id, csfloat_user, note) VALUES
    ('turkey_regginov',  76561199438849473, 'second',
     'config users[0]; CSFloat /me confirmed 2026-07-31'),
    ('turkey_regginov2', NULL, NULL,
     'config users[1]; steam_id + CSFloat username not yet read')
ON CONFLICT (id) DO NOTHING;

COMMIT;
