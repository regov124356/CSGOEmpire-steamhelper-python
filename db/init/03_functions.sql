-- Postgres port of MSSQL sp_GetAvgPriceWithFreeCases (trading_steam).
-- Averages realised purchase prices for one market_hash_name over a date range.
-- The old @ilosc_zer "free case" padding (extra zero rows dragging the average
-- down) was dropped on purpose -- no longer needed.
-- Applied by the postgres image on first init only; run manually on an existing
-- volume:  psql ... -f db/init/03_functions.sql

CREATE OR REPLACE FUNCTION get_avg_price(
    p_market_hash_name text,
    p_date_from        timestamp,
    p_date_to          timestamp
)
RETURNS TABLE (
    avg_empire_price numeric,
    empire_count     bigint,
    avg_float_price  numeric,
    float_count      bigint
)
LANGUAGE sql
STABLE
AS $$
    SELECT
        AVG(ps.purchase_price_empire) / 100 AS avg_empire_price,
        COUNT(ps.purchase_price_empire)     AS empire_count,
        AVG(ps.purchase_price_float) / 100  AS avg_float_price,
        COUNT(ps.purchase_price_float)      AS float_count
    FROM purchased_skins ps
    JOIN items i ON ps.item_id = i.id
    WHERE ps.purchased_date > p_date_from
      AND ps.purchased_date < p_date_to
      AND i.market_hash_name = p_market_hash_name;
$$;
