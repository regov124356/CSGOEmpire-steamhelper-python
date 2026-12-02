"""
Pricing layer for the CSFloat side.

Owns everything CSFloatClient deliberately does not: the price math, the divider
conversion between CSFloat (USD cents) and Empire coins, the decision of what a
missing market means, and the continuous refresh loop over the tracked items.

Throughput is bounded by CSFloat's per-endpoint limits (/listings = 200/h is the
binding one). The client's adaptive limiter paces requests automatically, so the
loop just round-robins the items continuously; with ~45 items each is refreshed
roughly every ~14 minutes.
"""

import asyncio
import math
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

from logger import logger
from db import DB
from price_cache import PriceCache
from price_bus import PricePublisher
from csfloatclient import CSFloatClient, CSFloatError

CSFLOAT_FEE = 0.98  # CSFloat takes a 2% fee
# Valuation guards (>= $1 items, which value at the listing/buy-order midpoint):
# never value above the top buy order (the price we can sell at instantly) by more
# than this factor — a thin market (one $50 listing vs a $10 buy order) or someone
# buying out the cheap CSFloat listings would otherwise inflate our max bid.
BO_CAP_FACTOR = 1.10
# A fresh valuation more than this much above the last stored one is treated as a
# possible pump: that refresh values at the buy order alone. Drops always apply at
# once; a genuine rise shows up in the buy order too and passes on later refreshes.
MAX_PRICE_JUMP = 0.25
CYCLE_PAUSE = 5     # breather between full round-robin passes
ERROR_BACKOFF = 60  # longer wait when an entire pass failed (CSFloat down / 403 storm)


class PriceService:
    def __init__(self, client: CSFloatClient, db: DB, divider: float,
                 cache: Optional[PriceCache] = None,
                 publisher: Optional[PricePublisher] = None,
                 settings=None, redis=None, dash=None):
        # One or more CSFloat clients (one per API key). Each key has its own
        # /listings budget (200/h — the binding limit), so N keys refresh ~N× as many
        # items: the cycle is split across one worker per client.
        self.clients = list(client) if isinstance(client, (list, tuple)) else [client]
        self.client = self.clients[0]
        # Live dashboard settings (pricing guards, disabled items, auto-track cap);
        # None -> module defaults. ``redis`` drains the bidder's track requests,
        # ``dash`` publishes auto-track info events.
        self.settings = settings
        self.redis = redis
        self.dash = dash
        self.db = db
        self.divider = divider
        # Optional: when the bidder runs in-process, the same PriceCache is shared
        # so each refresh is mirrored in memory for the bidder's hot path.
        self.cache = cache
        # Optional: when the bidder runs in its own process, refreshes are also
        # published to Redis so the bidder can read them across the boundary.
        self.publisher = publisher

    # ------------------------------------------------------------------ #
    # price computation
    # ------------------------------------------------------------------ #
    async def check_price(self, market_hash_name: str,
                          prev_float: Optional[float] = None,
                          client=None) -> Optional[tuple[int, int]]:
        """Return (empire_price, float_price) in cents/coincents, or None if the
        item currently has no usable market (no listings or no plain buy orders).
        ``prev_float`` = last stored valuation (cents), for the jump guard.

        Raises CSFloatError on a fetch failure so the caller can keep the old
        price instead of overwriting it.
        """
        if self.divider is None:
            raise ValueError("divider not set")

        name = quote(market_hash_name, safe="")
        # get_all_listings returns {"listings": [...], "cursor": ...} (csfloat_api
        # >=1.1.0), not a bare list as in 1.0.2.
        client = client or self.client
        result = await client.get_all_listings(
            sort_by="lowest_price", type_="buy_now", market_hash_name=name)
        listings = result["listings"]
        if not listings:
            return None

        listing_price = listings[0].price

        buy_orders = await client.get_buy_orders(listing_id=listings[0].id)
        unconditional = [bo for bo in (buy_orders or []) if not bo.expression]
        if not unconditional:
            return None

        buy_order_price = unconditional[0].price
        s = self.settings
        float_price = math.floor(self.valuation(
            market_hash_name, listing_price, buy_order_price, prev_float,
            bo_cap_factor=s.get("bo_cap_factor") if s else BO_CAP_FACTOR,
            max_price_jump=s.get("max_price_jump") if s else MAX_PRICE_JUMP))
        empire_price = math.floor(math.floor(float_price * CSFLOAT_FEE) / self.divider)
        return empire_price, float_price

    @staticmethod
    def valuation(market_hash_name: str, listing_price: float, buy_order_price: float,
                  prev_float: Optional[float] = None, *,
                  bo_cap_factor: float = BO_CAP_FACTOR,
                  max_price_jump: float = MAX_PRICE_JUMP) -> float:
        """CSFloat value (cents) we price an item at. Under $1: the top buy order.
        From $1: the listing/buy-order midpoint, capped at buy order × BO_CAP_FACTOR;
        and if that is more than MAX_PRICE_JUMP above the last stored valuation, just
        the buy order for this refresh (possible pump)."""
        if listing_price < 100:
            return buy_order_price
        value = min((listing_price + buy_order_price) / 2,
                    buy_order_price * bo_cap_factor)
        if prev_float and value > prev_float * (1 + max_price_jump) \
                and value > buy_order_price:
            logger.warning(
                f"[price] {market_hash_name}: {value / 100:.2f}$ is "
                f"{(value / prev_float - 1) * 100:.0f}% above last "
                f"{prev_float / 100:.2f}$ — using buy order "
                f"{buy_order_price / 100:.2f}$ this refresh")
            return buy_order_price
        return value

    # ------------------------------------------------------------------ #
    # refresh loop
    # ------------------------------------------------------------------ #
    async def run(self) -> None:
        settings_task = (asyncio.ensure_future(self.settings.run())
                         if self.settings is not None and self.settings.redis is not None
                         else None)
        try:
            await self._run_loop()
        finally:
            if settings_task is not None:
                settings_task.cancel()

    async def _drain_track_requests(self) -> None:
        """Start pricing names the bidder saw that match an include rule (auto-track),
        up to the max_tracked cap. Best-effort: errors leave requests for next cycle."""
        if self.redis is None or self.settings is None:
            return
        from dash_settings import TRACK_REQUESTS_KEY
        try:
            names = await self.redis.smembers(TRACK_REQUESTS_KEY)
        except Exception as e:
            logger.warning(f"[price] track requests unreadable: {e!r}")
            return
        for raw in names:
            name = raw.decode() if isinstance(raw, bytes) else str(raw)
            try:
                await self.redis.srem(TRACK_REQUESTS_KEY, raw)
                if not self.settings.get("auto_track"):
                    continue
                if await self.db.count_tracked_items() >= self.settings.get("max_tracked"):
                    logger.warning(f"[price] auto-track {name} skipped — max_tracked "
                                   f"{self.settings.get('max_tracked')} reached")
                    continue
                if await self.db.add_tracked_item(name):
                    logger.info(f"[price] auto-tracking {name}")
                    await self.redis.sadd("dash:auto_tracked", name)  # dashboard "auto" tag
                    if self.dash is not None:
                        self.dash.emit("feed", item_id=f"track:{name}", market_name=name,
                                       decision="info", reason="auto_tracked",
                                       tracked=True, auction=True,
                                       detail="dodano do śledzenia (reguła include)")
            except Exception as e:
                logger.warning(f"[price] auto-track {name} failed: {e!r}")

    async def _run_loop(self) -> None:
        while True:
            try:
                await self._drain_track_requests()
                rows = await self.db.check_item_prices()
                if self.settings is not None:
                    off = set(self.settings.get("disabled_items"))
                    rows = [r for r in rows if r[1] not in off]
                if not rows:
                    logger.warning("No items to price; retrying in 60s.")
                    await asyncio.sleep(60)
                    continue

                logger.info(f"Refreshing prices for {len(rows)} items "
                            f"({len(self.clients)} CSFloat key(s))...")
                errors = await self._refresh_all(rows)

                # Whole pass failed (CSFloat outage / 403 storm) -> back off so we
                # don't tight-loop hammering the API; otherwise a short breather.
                if errors == len(rows):
                    logger.warning(f"All {errors} refreshes failed; backing off {ERROR_BACKOFF}s.")
                    await asyncio.sleep(ERROR_BACKOFF)
                else:
                    await asyncio.sleep(CYCLE_PAUSE)
            except Exception as e:
                logger.exception(f"Price loop error: {e}")
                await asyncio.sleep(ERROR_BACKOFF)

    async def _refresh_all(self, rows) -> int:
        """One pass over ``rows``: one worker per CSFloat client pulling from a
        shared queue, so each key paces its own budget and a slow/blocked key
        doesn't stall the others. Returns the number of failed refreshes."""
        queue: asyncio.Queue = asyncio.Queue()
        for row in rows:
            queue.put_nowait(row)
        errors = 0

        async def worker(client):
            nonlocal errors
            while True:
                try:
                    item_id, name = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                if not await self._refresh_one(item_id, name, client=client):
                    errors += 1

        await asyncio.gather(*(worker(c) for c in self.clients))
        return errors

    async def _refresh_one(self, item_id: int, market_hash_name: str,
                           client=None) -> bool:
        """Refresh one item. Returns False only on a fetch/DB error (a missing
        market is not an error), so the loop can detect a full-pass outage."""
        try:
            try:
                prev_float = await self.db.get_item_price_float(item_id)
            except Exception as e:
                # Fail open on the guard only (the BO cap still applies): a DB blip
                # must not freeze every price.
                logger.warning(f"[price] previous price read failed for "
                               f"{market_hash_name}: {e!r} — jump guard skipped")
                prev_float = None
            result = await self.check_price(market_hash_name, prev_float, client=client)
            if result is None:
                logger.info(f"No market data for {market_hash_name}; keeping old price.")
                return True
            empire_price, float_price = result
            await self.db.update_items_prices(
                id=item_id, price_empire=empire_price, price_float=float_price)
            # Naive UTC to match the DB's SYSUTCDATETIME() and the bidder's
            # freshness clock; tiny app/DB clock skew is irrelevant at the 1h
            # staleness threshold.
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            if self.cache is not None:
                self.cache.set(market_hash_name, empire_price, now_utc)
            if self.publisher is not None:
                await self.publisher.publish(market_hash_name, empire_price, now_utc)
            return True
        except CSFloatError as e:
            logger.error(f"Price fetch failed for {market_hash_name}: {e}")
            return False
        except Exception as e:
            logger.exception(f"Unexpected error pricing {market_hash_name}: {e}")
            return False
