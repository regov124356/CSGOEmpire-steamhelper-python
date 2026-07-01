-- Normalize seeded purchased_date to UTC (runs once on fresh volume, after the
-- seed in 05). The migrated historical rows carry local wall-clock (Europe/Warsaw)
-- purchased_date; the app now writes UTC, so convert the seed to match. Interprets
-- the naive value as Europe/Warsaw (DST-aware via Postgres' own tz db) and stores
-- the naive UTC instant. Idempotency: only the seeded rows exist at fresh init, so
-- this runs exactly once against local-time data — do NOT re-run on a live DB.
UPDATE purchased_skins
SET purchased_date = (purchased_date AT TIME ZONE 'Europe/Warsaw') AT TIME ZONE 'UTC'
WHERE purchased_date IS NOT NULL;
