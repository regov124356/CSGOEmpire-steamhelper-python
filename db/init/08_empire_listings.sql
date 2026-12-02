-- Every listing that appears on CSGOEmpire (as seen by the active bidder's wide
-- websocket filter), for market analysis: what is listed most, at what price, how
-- auctions end, how reliable sellers are — plus what the bot decided and why.
-- Written by listing_recorder.py (main process) from the bidder's dashboard events.
-- Times are naive UTC like the rest of the schema; money is Empire coins.
-- Idempotent: also applied to existing DBs via db/migrate_2026-12-02_empire_listings.sql.

CREATE TABLE IF NOT EXISTS empire_listings (
    item_id                        bigint PRIMARY KEY,   -- Empire listing id
    seen_at                        timestamp NOT NULL,   -- first time we saw it
    account_id                     text,                 -- bidder account that saw it
    market_name                    text,
    market_value                   numeric(12, 2),       -- listed price (coins)
    purchase_price                 numeric(12, 2),
    suggested_price                numeric(12, 2),
    above_recommended              numeric(10, 2),       -- % vs Empire's recommended
    is_auction                     boolean,
    auction_ends_at                timestamp,
    category                       text,                 -- item_search.category
    item_type                      text,                 -- item_search.type
    sub_type                       text,
    rarity                         text,
    wear                           numeric(10, 8),
    wear_name                      text,
    seller_delivery_rate_recent    numeric(6, 4),
    seller_delivery_rate_long      numeric(6, 4),
    seller_delivery_minutes_recent numeric(10, 2),
    tracked                        boolean,              -- did we have a price for it
    decision                       text,                 -- bid / skip / fail / outbid
    reason                         text,                 -- why (see dashboard reasons)
    our_max                        numeric(12, 2),       -- our max bid at the time
    highest_bid                    numeric(12, 2),       -- last auction_update seen
    bids_count                     int,
    last_update_at                 timestamp,
    removed_at                     timestamp             -- listing gone (sold/withdrawn)
);

CREATE INDEX IF NOT EXISTS empire_listings_name_idx     ON empire_listings (market_name);
CREATE INDEX IF NOT EXISTS empire_listings_seen_idx     ON empire_listings (seen_at);
CREATE INDEX IF NOT EXISTS empire_listings_category_idx ON empire_listings (category, item_type);
