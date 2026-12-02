"""Records every Empire listing the bidder sees into ``empire_listings`` (analysis).

Runs in the MAIN process: subscribes to the bidder's dashboard event channel and
batch-writes to Postgres every few seconds, so the bidder never touches the DB and
recording works whether or not the dashboard is open.

  feed             -> UPSERT one row per listing (first sighting + bot decision;
                      a later decision for the same listing, e.g. an outbid,
                      updates decision/reason/our_max without erasing details)
  auction_updates  -> latest highest bid / bid count per auction
  listings_removed -> removed_at (sold, won or withdrawn)

Best-effort: a Redis or DB failure drops that batch with a warning; trading is
never affected.
"""

import asyncio
import json
from datetime import datetime, timezone

from dash_bus import EVENTS_CHANNEL
from logger import logger as _logger

log = _logger.prefixed("listings")

FLUSH_EVERY = 3.0

UPSERT = """
INSERT INTO empire_listings (
    item_id, seen_at, account_id, market_name, market_value, purchase_price,
    suggested_price, above_recommended, is_auction, auction_ends_at, category,
    item_type, sub_type, rarity, wear, wear_name, seller_delivery_rate_recent,
    seller_delivery_rate_long, seller_delivery_minutes_recent, tracked, decision,
    reason, our_max, highest_bid, bids_count)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,
        $21,$22,$23,$24,$25)
ON CONFLICT (item_id) DO UPDATE SET
    decision = EXCLUDED.decision,
    reason = EXCLUDED.reason,
    our_max = COALESCE(EXCLUDED.our_max, empire_listings.our_max),
    market_name = COALESCE(empire_listings.market_name, EXCLUDED.market_name),
    market_value = COALESCE(empire_listings.market_value, EXCLUDED.market_value),
    category = COALESCE(empire_listings.category, EXCLUDED.category)
"""

UPDATE_BID = """
UPDATE empire_listings SET highest_bid = $2, bids_count = $3, last_update_at = $4
WHERE item_id = $1
"""

MARK_REMOVED = """
UPDATE empire_listings SET removed_at = $2 WHERE item_id = $1 AND removed_at IS NULL
"""


def _utc(ts) -> datetime | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OSError):
        return None


def _dec(v):
    from decimal import Decimal
    return None if v is None else Decimal(str(v))


def feed_row(e: dict) -> tuple | None:
    item_id = e.get("item_id")
    if not isinstance(item_id, int):          # e.g. "track:<name>" info events
        return None
    return (item_id, _utc(e.get("ts")), e.get("account") or None, e.get("market_name"),
            _dec(e.get("market_value")), _dec(e.get("purchase_price")),
            _dec(e.get("suggested_price")), _dec(e.get("above_recommended")),
            e.get("auction"), _utc(e.get("auction_ends_at")), e.get("category"),
            e.get("type"), e.get("sub_type"), e.get("rarity"), _dec(e.get("wear")),
            e.get("wear_name"), _dec(e.get("seller_delivery_rate")),
            _dec(e.get("seller_delivery_rate_long")),
            _dec(e.get("seller_delivery_minutes_recent")), e.get("tracked"),
            e.get("decision"), e.get("reason"), _dec(e.get("max")),
            _dec(e.get("highest_bid")), e.get("bids_count"))


class ListingRecorder:
    def __init__(self, redis_host: str, redis_port: int, db):
        import redis.asyncio as aioredis
        # Own handle: pub/sub blocks on reads, unlike the limiter's 0.5s-timeout one.
        self.redis = aioredis.Redis(host=redis_host, port=redis_port)
        self.db = db
        self._feed: dict[int, tuple] = {}
        self._bids: dict[int, tuple] = {}
        self._removed: dict[int, tuple] = {}
        self.written = 0

    def handle(self, event: dict) -> None:
        kind = event.get("kind")
        if kind == "feed":
            row = feed_row(event)
            if row is not None:
                prev = self._feed.get(row[0])
                # Keep the first sighting's details if both land in one batch.
                self._feed[row[0]] = row if prev is None else (
                    prev[:20] + row[20:23] + prev[23:])
        elif kind == "auction_updates":
            now = _utc(event.get("ts"))
            for it in event.get("items") or []:
                if isinstance(it.get("item_id"), int):
                    self._bids[it["item_id"]] = (it["item_id"], _dec(it.get("highest_bid")),
                                                 it.get("bids_count"), now)
        elif kind == "listings_removed":
            now = _utc(event.get("ts"))
            for item_id in event.get("ids") or []:
                if isinstance(item_id, int):
                    self._removed[item_id] = (item_id, now)

    async def flush(self) -> None:
        feed, self._feed = list(self._feed.values()), {}
        bids, self._bids = list(self._bids.values()), {}
        removed, self._removed = list(self._removed.values()), {}
        try:
            # Order matters: insert new listings before updating/removing them.
            await self.db.executemany(UPSERT, feed)
            await self.db.executemany(UPDATE_BID, bids)
            await self.db.executemany(MARK_REMOVED, removed)
            self.written += len(feed)
        except Exception as e:
            log.warning(f"listing batch dropped ({len(feed)} listings, {len(bids)} "
                        f"bid updates, {len(removed)} removals): {e!r}")

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_EVERY)
            await self.flush()

    async def run(self) -> None:
        flusher = asyncio.ensure_future(self._flush_loop())
        try:
            while True:
                pubsub = self.redis.pubsub()
                try:
                    await pubsub.subscribe(EVENTS_CHANNEL)
                    async for msg in pubsub.listen():
                        if msg.get("type") != "message":
                            continue
                        try:
                            self.handle(json.loads(msg["data"]))
                        except (TypeError, ValueError):
                            continue
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning(f"event subscription failed: {e!r} — retrying in 5s")
                    await asyncio.sleep(5)
                finally:
                    try:
                        await pubsub.aclose()
                    except Exception:
                        pass
        finally:
            flusher.cancel()
            await self.flush()
            try:
                await self.redis.aclose()
            except Exception:
                pass
