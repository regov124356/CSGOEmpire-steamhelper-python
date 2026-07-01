-- One-off migration of the LIVE purchased_skins table (2026-07-01).
-- Run ONCE, with the app STOPPED (old code uses the trade_id column and would
-- break mid-run), then start the new code via run.bat.
--
--   docker exec -i steamtrading-postgres-1 psql -U trader -d trading_steam \
--     -v ON_ERROR_STOP=1 -f - < db/migrate_2026-07-01_purchased_utc.sql
--   PowerShell: Get-Content db/migrate_2026-07-01_purchased_utc.sql -Raw |
--     docker exec -i steamtrading-postgres-1 psql -U trader -d trading_steam -v ON_ERROR_STOP=1 -f -
--
-- Idempotency: NOT idempotent (the UTC shift would apply twice). The guards below
-- abort if it looks already-applied (column already renamed / backup exists).

\set ON_ERROR_STOP on
BEGIN;

-- Guard: bail if already migrated (empire_tradeoffer_id present means done).
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_name = 'purchased_skins'
               AND column_name = 'empire_tradeoffer_id') THEN
    RAISE EXCEPTION 'purchased_skins already migrated (empire_tradeoffer_id exists) — aborting';
  END IF;
END $$;

-- 1. Backup the whole table first (drop the bak manually once satisfied).
CREATE TABLE purchased_skins_bak_20260701 AS SELECT * FROM purchased_skins;

-- 2. Rename trade_id -> empire_tradeoffer_id (same source/semantics: Empire's own
--    tradeoffer id), and add the new columns (null for these historical rows).
ALTER TABLE purchased_skins RENAME COLUMN trade_id TO empire_tradeoffer_id;
ALTER TABLE purchased_skins ADD COLUMN steam_tradeoffer_id bigint;
ALTER TABLE purchased_skins ADD COLUMN empire_created_at   timestamp;
ALTER TABLE purchased_skins ADD COLUMN empire_confirmed_at timestamp;

-- 3. Convert existing purchased_date from local (Europe/Warsaw wall-clock) to naive
--    UTC — DST-aware via Postgres' tz db. New writes are already UTC.
UPDATE purchased_skins
SET purchased_date = (purchased_date AT TIME ZONE 'Europe/Warsaw') AT TIME ZONE 'UTC'
WHERE purchased_date IS NOT NULL;

COMMIT;

-- Sanity (run manually after): row counts match backup, spot-check a converted date.
--   SELECT count(*) FROM purchased_skins;             -- unchanged
--   SELECT count(*) FROM purchased_skins_bak_20260701;
--   SELECT asset_id, purchased_date FROM purchased_skins ORDER BY purchased_date DESC LIMIT 3;
