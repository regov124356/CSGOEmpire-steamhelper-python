"""Auction event handlers, the active-auction id->name map, and the price
freshness gate."""

import asyncio
import time
from datetime import datetime, timezone

from logger import logger as _logger
logger = _logger.prefixed("bidder")

from csgoempire_client import CSGOEmpireError
from .constants import *  # noqa: F401,F403 — shared tunables


class AuctionsMixin:
    # ------------------------------------------------------------------ #
    # auction events
    # ------------------------------------------------------------------ #
    async def _on_new_item(self, items) -> None:
        # Sequential (not gather): bids serialize on _bid_lock anyway, so gather bought
        # no real parallelism — and processing in order lets a seller-cap on one item
        # set the name backoff (T2) BEFORE the next identical item in the SAME batch is
        # considered, so the rest of a one-batch dump is skipped too (closes N1).
        for item in items:
            await self._consider_new_item(item)

    async def _consider_new_item(self, item) -> None:
        item_id = item.get("id")
        market_name = item.get("market_name")
        market_value = item.get("market_value")
        if item_id is None or market_name is None or market_value is None:
            return

        # T2: skip a name we were just seller-capped on — a burst of identical cases
        # is one seller's dump, so bidding the rest would only re-cap and burn POSTs.
        # Still extend the buy-now watch to THIS auction's end, so the later market
        # sweep covers the whole dump (not just the auction that first tripped the
        # cap) — the dump lands on buy-now over several seconds.
        until = self._name_backoff.get(market_name)
        if until is not None:
            if time.time() < until:
                self._watch_for_buynow(market_name, item.get("auction_ends_at"))
                return
            del self._name_backoff[market_name]

        bid_max = self._fresh_bid_max(market_name)
        if bid_max is None:
            return
        if bid_max < market_value:
            return
        # Skip what we can't afford; otherwise Empire rejects every attempt with
        # "not enough coins" and the auction_update stream re-triggers it in a loop.
        if market_value > self._balance:
            return

        # Coalesce: skip if a bid chain for this item is already in flight.
        if item_id in self._bidding_items:
            return
        self._bidding_items.add(item_id)
        try:
            logger.info(f"[auction] {item_id} {market_name} — "
                        f"market {market_value / 100:.2f} C / max {bid_max / 100:.2f} C")
            result = await self._place_bid(item_id, int(market_value), bid_max)
            if result is BidResult.SUCCESS:
                # Remember this win locally (we have id+name from the event) BEFORE
                # releasing the in-flight marker, so a replayed/next outbid can find
                # the name and defend it.
                await self._remember_auction(item_id, market_name)
        finally:
            # Release right after the bid: everything below may wait on the rate
            # limiter, and an outbid arriving meanwhile must not be coalesced away.
            self._end_chain(item_id)

        if result is BidResult.SUCCESS:
            # The authoritative GET is debounced so a seller-dump storm doesn't fire
            # one get_active_auctions per win (a top 429 amplifier). In the
            # background: it queues at NORMAL priority and must not stall the next
            # items of this batch (_on_new_item handles them one by one).
            self._spawn(self._refresh_active_auctions())
            return
        try:
            if result is BidResult.NO_BALANCE:
                await self._refresh_user_and_filters()
            elif result in (BidResult.SELLER_CAP, BidResult.RATE_LIMITED):
                # Couldn't bid (seller cap or rate-limit). If this skin's auctions
                # expire unsold they land on buy-now, so register the name for a
                # deferred market sweep once the auction would have ended. (Only here,
                # not on the contested auction_update path — a contested auction is
                # won and never falls to buy-now.)
                self._watch_for_buynow(market_name, item.get("auction_ends_at"))
                logger.info(f"[market] {market_name} — will sweep buy-now after "
                            f"auction ends (couldn't bid)")
                if result is BidResult.SELLER_CAP:
                    # Pause new auctions of this name — skip the rest of the dump.
                    self._name_backoff[market_name] = time.time() + NAME_BACKOFF
        except Exception as err:
            # Contain it: _on_new_item handles a batch one item at a time, so a
            # raise here (metadata 429, websocket down while updating filters)
            # would drop every remaining item of the batch.
            logger.error(f"[auction] {item_id} {market_name} follow-up failed: {err!r}")

    def _spawn(self, coro) -> None:
        """Run a coroutine in the background, holding a strong ref until it ends."""
        task = asyncio.ensure_future(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _end_chain(self, item_id) -> None:
        """Release an item's in-flight marker and replay any auction_update that was
        coalesced away while the chain ran (an outbid during our own POST)."""
        self._bidding_items.discard(item_id)
        missed = self._missed_updates.pop(item_id, None)
        if missed is not None:
            self._spawn(self._consider_auction_update(missed))

    async def _on_auction_update(self, items) -> None:
        await asyncio.gather(*(self._consider_auction_update(i) for i in items))

    async def _consider_auction_update(self, item) -> None:
        item_id = item.get("id")
        highest = item.get("auction_highest_bid")
        if item_id is None or highest is None:
            return

        market_name = await self._market_name_for(item_id)
        if not market_name or item.get("auction_highest_bidder") == self._user["id"]:
            return

        # Stale-event guard: if the event's highest bid is at or below our own
        # last placed bid, we're still winning and this is an out-of-date update —
        # bidding now would only raise our own price. (The bidder-id check above
        # misses this because a stale event carries the pre-bid highest_bidder.)
        if highest <= self._my_bids.get(item_id, 0):
            return

        bid_max = self._fresh_bid_max(market_name)
        if bid_max is None:
            return

        # Empire requires exactly 1% above (rounded half away from zero); the
        # client helper implements that rule so the bid isn't rejected.
        bid = self.empire.min_next_bid(highest)
        if bid_max < bid:
            return
        # Skip what we can't afford (see _consider_new_item) — stops the futile
        # outbid loop while others keep raising an auction past our balance.
        if bid > self._balance:
            return

        # Coalesce: a single in-flight chain already escalates this item to the
        # live highest via next_bid, so don't start a second one — but keep the
        # latest update, replayed when the chain ends (_end_chain): if the in-flight
        # bid lands BELOW this highest (we were outbid during our own POST) nobody
        # would otherwise answer it.
        if item_id in self._bidding_items:
            self._missed_updates[item_id] = item
            return
        self._bidding_items.add(item_id)
        try:
            logger.info(f"[outbid] {item_id} {market_name}: {highest / 100:.2f} -> {bid / 100:.2f} C")
            # Pass the real bid_max so _place_bid can immediately escalate when the
            # server rejects with a higher next_bid — avoids a full socket-event
            # round-trip per outbid step in fast-moving auctions.
            result = await self._place_bid(item_id, bid, bid_max=bid_max)
            if result is BidResult.NO_BALANCE:
                await self._refresh_user_and_filters()
            # No buy-now watch here: an auction_update only fires when someone else
            # is the highest bidder, so this auction is contested — it'll be won and
            # never falls through to buy-now. Registering it would be pointless (and
            # spams the watch on every outbid). Only _consider_new_item watches.
        finally:
            self._end_chain(item_id)

    async def _on_trade_status(self, items) -> None:
        needs_refresh = False
        freed_slot = False
        for item in items:
            data = item.get("data") or {}
            status = data.get("status")
            if status is None:
                continue
            market_name = data.get("item", {}).get("market_name")
            logger.info(f"[trade] status {status} — {market_name} (id {data.get('id')})")

            if item.get("type") != "withdrawal":
                continue
            if status in TRADE_SLOT_FREED_STATUSES:
                freed_slot = True
            if status == 5:
                partner = data.get("metadata", {}).get("partner", {})
                logger.info(f"[recv] {market_name} {data.get('total_value', 0) / 100:.2f} C "
                            f"from {partner.get('steam_name')} "
                            f"(tradeId {data.get('id')}, steamId {partner.get('steam_id')})")
            if status == 13:
                logger.info(f"[recv] {market_name} (id {data.get('id')})")
            if status in (4, 8, 9, 10, 11):
                needs_refresh = True

        # Refresh balance on balance-changing states, and also whenever a slot
        # freed so a retry sweep sees current coins before spending.
        if needs_refresh or freed_slot:
            await self._refresh_user_and_filters()
        if freed_slot:
            # A finished trade freed a seller slot — retry any buy-now sweep that a
            # per-seller cap blocked (the freed seller may be the one we needed).
            await self._retry_buynow()

    # ------------------------------------------------------------------ #
    # active-auction map
    # ------------------------------------------------------------------ #
    async def _remember_auction(self, item_id, market_name: str) -> None:
        """Add a just-won auction to the id->name map from the event data we already
        hold, so we can defend it against later outbids without a get_active_auctions
        GET. A win burst would otherwise fire one GET each (the main GET amplifier in
        a seller-dump storm)."""
        async with self._auctions_lock:
            self._active_auctions[item_id] = market_name

    async def _refresh_active_auctions(self, *, force: bool = False) -> None:
        """Debounced authoritative refresh (rebuilds the id->name map + prunes
        _my_bids). Per-win map updates are done locally by _remember_auction, so this
        only needs to run occasionally — a win burst no longer storms GET /auctions."""
        now = time.monotonic()
        if not force and now - self._last_auctions_refresh < AUCTIONS_REFRESH_INTERVAL:
            return
        prev = self._last_auctions_refresh
        self._last_auctions_refresh = now  # reserve the slot so races don't stack GETs
        if not await self._get_active_auctions():
            # GET failed — roll the stamp back so the next trigger retries instead of
            # sitting out the full debounce with a stale map (N2).
            self._last_auctions_refresh = prev

    async def _get_active_auctions(self) -> bool:
        """Rebuild the id->name map + prune _my_bids from the authoritative list.
        Returns False on a fetch error so the debounce can retry sooner."""
        try:
            resp = await self.empire.get_active_auctions()
        except CSGOEmpireError as err:
            logger.error(f"[auction] fetch active failed: {err}")
            return False
        auctions = resp.get("active_auctions") or []
        async with self._auctions_lock:
            self._active_auctions = {a["id"]: a["market_name"] for a in auctions}
        # Drop remembered bids for auctions that have ended, so _my_bids tracks
        # only live auctions and doesn't grow unbounded over a long session.
        self._my_bids = {i: b for i, b in self._my_bids.items()
                         if i in self._active_auctions}
        if not auctions:
            logger.info("[auction] none active")
        return True

    async def _market_name_for(self, item_id) -> str | None:
        async with self._auctions_lock:
            return self._active_auctions.get(item_id)

    def _fresh_bid_max(self, market_name: str) -> int | None:
        """Our max bid for an item, or None if it isn't priced or the price is
        stale. A stale/NULL price_updated_at means PriceService isn't keeping up,
        so we refuse to bid on a valuation we can't trust."""
        row = self.cache.get(market_name)
        if row is None:
            return None
        price, updated_at = row
        if updated_at is None:
            logger.info(f"[skip] {market_name} — no price timestamp")
            return None
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC, matches DB
        age = (now_utc - updated_at).total_seconds()
        if age > PRICE_MAX_AGE:
            logger.info(f"[skip] {market_name} — stale price ({age / 60:.0f} min old)")
            return None
        return int(price)
