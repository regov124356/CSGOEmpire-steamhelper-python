-- Avg purchase price per item over the current 8-day window (MSSQL port).
-- Window = same anchor/shift logic as the old DECLARE script: rolling 8-day
-- buckets from @anchor, shift_to_prev=1 picks the PREVIOUS completed bucket.
-- Run:  docker exec -i steamtrading-postgres-1 psql -U trader -d trading_steam -f - < db/avg_prices_window.sql
--   or:  psql -h 127.0.0.1 -U trader -d trading_steam -f db/avg_prices_window.sql

WITH params AS (
  SELECT
    -- anchor in UTC. Original local anchor was 2026-01-14 09:00 Europe/Warsaw
    -- (winter = UTC+1) → 08:00 UTC, so buckets keep landing on the same real
    -- instants now that purchased_date is stored in UTC.
    TIMESTAMP '2026-01-14 08:00:00' AS anchor,
    now()::timestamp                AS asof,
    1                               AS shift_to_prev      -- 1 = previous window
),
win AS (
  SELECT
    anchor + make_interval(days =>
      8 * ( (date_trunc('day', asof)::date - date_trunc('day', anchor)::date) / 8
            - shift_to_prev )
    ) AS date_from
  FROM params
),
win_range AS (
  SELECT date_from, date_from + interval '8 days' AS date_to FROM win
)
SELECT
  i.market_hash_name,
  round(a.avg_float_price, 4)  AS avg_float_price,
  a.float_count,
  round(a.avg_empire_price, 4) AS avg_empire_price,
  a.empire_count,
  w.date_from,
  w.date_to
FROM items i
CROSS JOIN win_range w
LEFT JOIN LATERAL get_avg_price(i.market_hash_name, w.date_from, w.date_to) a ON true
ORDER BY a.avg_float_price DESC NULLS LAST, i.market_hash_name;
