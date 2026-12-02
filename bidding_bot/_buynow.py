"""Buy-now fallback: skins we couldn't bid on (seller cap / rate-limit) get a
deferred marketplace sweep, plus the first-fresh-price standing-listing scan."""

import asyncio
import time

from logger import logger as _logger
logger = _logger.prefixed("bidder")

from csgoempire_client import CSGOEmpireError
from .constants import *  # noqa: F401,F403 — shared tunables


class BuyNowMixin:
    # ------------------------------------------------------------------ #
    # buy-now fallback (skins we couldn't bid on -> deferred market sweep)
    # ------------------------------------------------------------------ #
    def _watch_for_buynow(self, market_name: str | None, auction_ends_at) -> None:
        """Register a skin we couldn't bid on (seller cap or rate-limit) for a
        deferred market sweep. The deadline is the auction's end plus a buffer for
        server lag; a later reject for the same skin pushes the deadline out so the
        last auction is covered too. _buynow_sweeper fires the scan past it."""
        if not market_name:
            return
        end = auction_ends_at or (time.time() + AUCTION_DURATION)
        deadline = end + BUYNOW_SCAN_BUFFER
        prev = self._buynow_watch.get(market_name)
        if prev is None or deadline > prev:
            self._buynow_watch[market_name] = deadline

    async def _buynow_sweeper(self) -> None:
        """Background loop: once a watched skin's deadline passes, sweep the market
        for any buy-now listing of it below our valuation and buy it (see
        _scan_market_deal). Cancelled on shutdown. Survives any error: one bad pass
        (websocket down mid-refresh, odd API response) used to end the task for the
        rest of the process, silently switching the buy-now fallback off."""
        try:
            while True:
                await asyncio.sleep(BUYNOW_SWEEP_INTERVAL)
                try:
                    now = time.time()
                    due = [name for name, dl in self._buynow_watch.items()
                           if now >= dl]
                    for name in due:
                        self._buynow_watch.pop(name, None)
                        await self._scan_market_deal(name)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.exception(f"[buynow] sweeper pass failed: {e!r} — continuing")
        except asyncio.CancelledError:
            pass

    async def _retry_buynow(self) -> None:
        """Retry buy-now sweeps that a per-seller cap blocked, on a freed seller
        slot. Drops re-arms past their max age first; the freed seller may not be
        the one we needed, so a still-capped retry just re-arms (bounded by age)."""
        if not self._buynow_retry:
            return
        now = time.time()
        for name, exp in list(self._buynow_retry.items()):
            if now >= exp:
                self._buynow_retry.pop(name, None)
        for name in list(self._buynow_retry.keys()):
            await self._scan_market_deal(name)

    async def _buy_now(self, item_id: int, market_name: str,
                       price: int) -> BuyResult:
        """Buy a marketplace listing outright by id at ``price`` coincents. Returns
        CAPPED if blocked by the per-seller cap (caller stops the sweep and re-arms
        the skin), NO_BALANCE if we ran out of coins (caller stops the sweep — the
        remaining listings are pricier, so they're unaffordable too — but does NOT
        re-arm), BOUGHT on success, FAILED otherwise (gone, price moved).
        create_withdrawal rejects an unavailable item itself, so no pre-check is
        needed. Caller must hold _buynow_lock."""
        # Inventory cap: a buy-now is always a new Steam slot. Block at the cap so
        # Empire's item-limit block never engages.
        if not self._cap.allow_new(len(self._my_bids)):
            logger.info(f"[buynow] {item_id} {market_name} skipped — inventory cap")
            return BuyResult.INV_CAPPED
        try:
            await self.empire.create_withdrawal(item_id, int(price))
            logger.info(f"[buynow] bought {item_id} {market_name} @ "
                        f"{price / 100:.2f} C")
            # Count it immediately so a burst of buys before the next poll can't
            # overshoot (a buy-now never enters _my_bids, so winning_bids_held
            # won't reflect it).
            self._cap.note_acquired()
            self._feed({"id": item_id, "market_name": market_name,
                        "market_value": int(price)}, "bid", "buynow_bought",
                       detail="kupione z rynku (buy-now)")
        except CSGOEmpireError as err:
            payload = err.payload if isinstance(err.payload, dict) else {}
            msg = payload.get("message", "")
            if ERR_SELLER_CAP in msg:
                logger.info(f"[buynow] {item_id} {market_name} seller-capped — "
                            f"stopping sweep, retry on freed slot")
                return BuyResult.CAPPED
            if any(m in msg for m in ERR_NO_BALANCE):
                # Out of coins. The sweep buys cheapest-first, so every remaining
                # listing is pricier and just as unaffordable — stop now instead of
                # firing a burst of doomed withdraw POSTs (which only feed 429s).
                logger.info(f"[buynow] {item_id} {market_name} not enough balance "
                            f"— stopping sweep")
                return BuyResult.NO_BALANCE
            logger.info(f"[buynow] {item_id} {market_name} not bought — "
                        f"{msg or err}")
            return BuyResult.FAILED
        # Outside the withdraw try: the item IS bought. A failed balance/filter
        # refresh here used to fall into the except above and be reported as "not
        # bought" (FAILED) for an item we actually own.
        try:
            await self._refresh_user_and_filters()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[buynow] post-buy balance refresh failed: {e!r}")
        return BuyResult.BOUGHT

    # ------------------------------------------------------------------ #
    # market deal scan (standing buy-now listings below our valuation)
    # ------------------------------------------------------------------ #
    def _on_price_set(self, market_name: str, price_empire: int,
                      updated_at) -> None:
        """PriceCache listener: on a skin's first fresh price this run, kick off a
        one-off market sweep for buy-now deals already below our valuation. Sync
        (runs on the writer's task) so it only schedules the async scan."""
        if market_name in self._market_scanned:
            return
        self._market_scanned.add(market_name)
        task = asyncio.create_task(self._scan_market_deal(market_name))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _scan_market_deal(self, market_name: str) -> None:
        """Coalescing wrapper: skip if a sweep for this skin is already in flight.
        The three callers (first-price _on_price_set, deferred _buynow_sweeper,
        slot-free _retry_buynow) can fire for one name at nearly the same time;
        without this, both would get_listed_items then fight over the same listings,
        the loser wasting withdraw POSTs on items the winner already bought."""
        if market_name in self._scanning:
            return
        settings = self._settings
        if not settings.get("buynow_enabled") or settings.get("bidding_paused"):
            return
        if settings.excluded(market_name) or settings.disabled(market_name):
            return
        self._scanning.add(market_name)
        try:
            await self._scan_market_deal_impl(market_name)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Contain it here: every caller (sweeper loop, trade_status handler,
            # first-price task) would otherwise lose the rest of its work.
            logger.exception(f"[buynow] market scan for {market_name} failed: {e!r}")
        finally:
            self._scanning.discard(market_name)

    async def _scan_market_deal_impl(self, market_name: str) -> None:
        """Buy every standing buy-now listing of ``market_name`` priced below our
        valuation. Catches deals that already existed when the bot started — the
        auction stream only pushes new auctions, never standing buy-now listings."""
        if self._balance < MIN_BALANCE:
            logger.info(f"[market] {market_name} skipped — balance too low "
                        f"({self._balance / 100:.2f} C)")
            return
        bid_max = self._fresh_bid_max(market_name)
        if bid_max is None:
            logger.info(f"[market] {market_name} skipped — no fresh price")
            return
        try:
            resp = await self.empire.get_listed_items(
                per_page=MARKET_SCAN_PER_PAGE, page=1, search=market_name,
                auction=False, price_max=bid_max)
        except CSGOEmpireError as err:
            logger.error(f"[market] {market_name} scan failed: {err}")
            return

        now = time.time()
        deals = [it for it in (resp.get("data") or [])
                 if it.get("id") is not None
                 and it.get("market_name") == market_name
                 and it.get("market_value") is not None
                 and it["market_value"] < bid_max
                 and not it.get("auction_number_of_bids")
                 and not (it.get("auction_ends_at") and it["auction_ends_at"] > now)]
        if not deals:
            # Nothing standing — disarm any re-arm waiting on this skin (it's gone).
            self._buynow_retry.pop(market_name, None)
            logger.info(f"[market] {market_name} scanned — 0 deals "
                        f"(< {bid_max / 100:.2f} C)")
            return
        deals.sort(key=lambda it: it["market_value"])
        # Serialise concurrent sweeps so we never double-spend; buy cheapest first.
        # A seller-cap (or running out of coins) stops the sweep: the remaining
        # cheapest listings are likely the same capped seller's stack, so we don't
        # waste withdraw POSTs on them — a cap re-arms the skin to retry on a freed
        # slot (over-balance just waits for coins, no re-arm).
        bought = 0
        stopped = None
        async with self._buynow_lock:
            for it in deals:
                if it["market_value"] > self._balance:
                    stopped = "low balance"
                    break
                result = await self._buy_now(int(it["id"]), market_name,
                                             int(it["market_value"]))
                if result is BuyResult.BOUGHT:
                    bought += 1
                elif result is BuyResult.CAPPED:
                    stopped = "seller-cap"
                    self._buynow_retry.setdefault(
                        market_name, time.time() + BUYNOW_RETRY_MAX_AGE)
                    break
                elif result is BuyResult.INV_CAPPED:
                    # Inventory full — stop the sweep and re-arm so it retries when
                    # a slot frees (a completed trade fires _retry_buynow).
                    stopped = "inventory cap"
                    self._buynow_retry.setdefault(
                        market_name, time.time() + BUYNOW_RETRY_MAX_AGE)
                    break
                elif result is BuyResult.NO_BALANCE:
                    # Server confirmed we're out of coins (the local balance guard
                    # above can read stale-high within BALANCE_TTL). Stop, but don't
                    # re-arm: an armed name already waits for coins on a freed slot;
                    # a fresh one is intentionally forgotten.
                    stopped = "low balance"
                    break
        if stopped is None:
            # Reached the end with no cap/balance block — disarm any re-arm.
            self._buynow_retry.pop(market_name, None)
        summary = (f"[market] {market_name} scanned — bought {bought}, ignored "
                   f"{len(deals) - bought} of {len(deals)} (< {bid_max / 100:.2f} C)")
        if stopped:
            summary += f" [stopped: {stopped}]"
        logger.info(summary)
