"""Auction event handlers, the active-auction id->name map, and the price
freshness gate."""

import asyncio
import time
from datetime import datetime, timezone

from logger import logger as _logger
logger = _logger.prefixed("bidder")

from csgoempire_client import CSGOEmpireError
from .constants import *  # noqa: F401,F403 — shared tunables


from dash_settings import SettingsCache

_DEFAULT_SETTINGS = SettingsCache(None)   # read-only defaults (no dashboard)


def _coins(v):
    return None if v is None else v / 100


class AuctionsMixin:
    # Class-level fallbacks so a bare instance (tests build via __new__) works.
    _dash = None
    _settings = _DEFAULT_SETTINGS
    _last_bid_error = None

    # ------------------------------------------------------------------ #
    # dashboard feed
    # ------------------------------------------------------------------ #
    def _feed(self, item: dict, decision: str, reason: str, *, detail=None,
              bid_max=None, tracked=None) -> None:
        """One dashboard feed event describing what we did with a listing. No-op
        without a dashboard bus; never raises into the bidding path."""
        if self._dash is None:
            return
        try:
            name = item.get("market_name")
            search = item.get("item_search") or {}
            stats = item.get("depositor_stats") or {}
            mv = item.get("market_value")
            self._dash.emit(
                "feed", item_id=item.get("id"), market_name=name,
                market_value=mv / 100 if mv is not None else None,
                max=bid_max / 100 if bid_max is not None else None,
                tracked=(self.cache.get(name) is not None) if tracked is None else tracked,
                decision=decision, reason=reason, detail=detail,
                auction_ends_at=item.get("auction_ends_at"),
                auction=bool(item.get("auction_ends_at")),
                category=search.get("category"), type=search.get("type"),
                sub_type=search.get("sub_type"), rarity=search.get("rarity"),
                seller_delivery_rate=stats.get("delivery_rate_recent"),
                above_recommended=item.get("above_recommended_price"),
                icon_url=item.get("icon_url"), name_color=item.get("name_color"),
                wear_name=item.get("wear_name"), wear=item.get("wear"),
                purchase_price=_coins(item.get("purchase_price")),
                suggested_price=_coins(item.get("suggested_price")),
                seller_delivery_rate_long=stats.get("delivery_rate_long"),
                seller_delivery_minutes_recent=stats.get("delivery_time_minutes_recent"),
                bids_count=item.get("auction_number_of_bids"),
                highest_bid=_coins(item.get("auction_highest_bid")))
        except Exception:
            pass

    def _price_status(self, market_name: str):
        """('ok', bid_max) | ('not_tracked', None) | ('stale', None)."""
        if self.cache.get(market_name) is None:
            return "not_tracked", None
        bid_max = self._fresh_bid_max(market_name)
        return ("ok", bid_max) if bid_max is not None else ("stale", None)

    @staticmethod
    def _bid_reason(result) -> str:
        return {BidResult.INV_CAPPED: "inv_capped", BidResult.SELLER_CAP: "seller_cap",
                BidResult.RATE_LIMITED: "rate_limited",
                BidResult.NO_BALANCE: "no_balance",
                BidResult.FINISHED: "auction_finished"}.get(result, "other")

    def _fail_reason(self, result):
        detail = self._last_bid_error
        if result is BidResult.FAILED and detail and "maximum offer value" in detail:
            return "max_offer_cap", detail
        return self._bid_reason(result), detail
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
        settings = self._settings
        search = item.get("item_search") or {}

        # The Empire filter is wide (every listing), so gate here. A listing without
        # an auction end is a plain buy-now listing — never bid on it (buy-now deals
        # go through the market-scan path).
        if not item.get("auction_ends_at"):
            self._feed(item, "skip", "not_auction")
            return
        if settings.excluded(market_name, search):
            self._feed(item, "skip", "excluded")
            return
        if settings.disabled(market_name):
            self._feed(item, "skip", "disabled")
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
                self._feed(item, "skip", "seller_backoff")
                return
            del self._name_backoff[market_name]

        status, bid_max = self._price_status(market_name)
        if status == "not_tracked":
            detail = None
            if (self._dash is not None and market_name not in self._track_requested
                    and settings.wants_tracking(market_name, search)):
                self._track_requested.add(market_name)
                self._dash.request_track(market_name)
                detail = "zgłoszono do śledzenia (reguła include)"
            self._feed(item, "skip", "not_tracked", detail=detail, tracked=False)
            return
        if status == "stale":
            self._feed(item, "skip", "stale_price", tracked=True)
            return
        cap = settings.get("max_bid")
        if cap is not None and int(cap * 100) < bid_max:
            bid_max = int(cap * 100)
            if bid_max < market_value:
                self._feed(item, "skip", "over_max_bid", bid_max=bid_max)
                return
        if bid_max < market_value:
            self._feed(item, "skip", "over_max", bid_max=bid_max)
            return
        # Skip what we can't afford; otherwise Empire rejects every attempt with
        # "not enough coins" and the auction_update stream re-triggers it in a loop.
        if market_value > self._balance:
            self._feed(item, "skip", "over_balance", bid_max=bid_max)
            return
        if settings.get("bidding_paused"):
            self._feed(item, "skip", "paused", bid_max=bid_max)
            return

        # Coalesce: skip if a bid chain for this item is already in flight.
        if item_id in self._bidding_items:
            self._feed(item, "skip", "in_flight", bid_max=bid_max)
            return
        self._bidding_items.add(item_id)
        try:
            logger.info(f"[auction] {item_id} {market_name} — "
                        f"market {market_value / 100:.2f} C / max {bid_max / 100:.2f} C")
            self._last_bid_error = None
            result = await self._place_bid(item_id, int(market_value), bid_max)
            if result is BidResult.SUCCESS:
                # Remember this win locally (we have id+name from the event) BEFORE
                # releasing the in-flight marker, so a replayed/next outbid can find
                # the name and defend it.
                await self._remember_auction(item_id, market_name)
                self._auction_info[item_id] = {
                    "ends_at": item.get("auction_ends_at"), "max": bid_max,
                    "name": market_name}
        finally:
            # Release right after the bid: everything below may wait on the rate
            # limiter, and an outbid arriving meanwhile must not be coalesced away.
            self._end_chain(item_id)

        if result is BidResult.SUCCESS:
            self._feed(item, "bid", "bid_placed", bid_max=bid_max,
                       detail=f"{self._my_bids.get(item_id, market_value) / 100:.2f} C")
        else:
            reason, detail = self._fail_reason(result)
            self._feed(item, "fail", reason, bid_max=bid_max, detail=detail)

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

    def _mark_auction_finished(self, item_id) -> None:
        """Forget an auction that ended under us: no more bids, off the dashboard."""
        finished = self.__dict__.setdefault("_finished_auctions", set())
        if len(finished) > 1000:                       # bounded; ids are one-shot
            finished.clear()
        finished.add(item_id)
        for name in ("_missed_updates", "_my_bids", "_auction_info", "_last_highest"):
            d = getattr(self, name, None)
            if d is not None:
                d.pop(item_id, None)

    def _end_chain(self, item_id) -> None:
        """Release an item's in-flight marker and replay any auction_update that was
        coalesced away while the chain ran (an outbid during our own POST)."""
        self._bidding_items.discard(item_id)
        missed = self._missed_updates.pop(item_id, None)
        if missed is not None:
            self._spawn(self._consider_auction_update(missed))

    async def _on_auction_update(self, items) -> None:
        if self._dash is not None:
            # Market history (listing_recorder): latest highest bid of EVERY auction,
            # one batched event per socket message.
            self._dash.emit("auction_updates", items=[
                {"item_id": i.get("id"), "highest_bid": _coins(i.get("auction_highest_bid")),
                 "bids_count": i.get("auction_number_of_bids")}
                for i in items if i.get("id") is not None])
        await asyncio.gather(*(self._consider_auction_update(i) for i in items))

    def _feed_auction_won(self, data: dict, status) -> None:
        """A withdrawal created for an auction we were bidding on = we won it.
        Emitted once per item, on its first pre-send status (dashboard counter)."""
        if self._dash is None or status not in (0, 2, 3, 4):
            return
        item_id = data.get("item_id") or (data.get("item") or {}).get("id")
        if item_id is None or item_id not in self._my_bids:
            return
        won = self.__dict__.setdefault("_won_reported", set())
        if item_id in won:
            return
        won.add(item_id)
        item = data.get("item") or {}
        self._feed({"id": item_id, "market_name": item.get("market_name"),
                    "market_value": data.get("total_value"),
                    "icon_url": item.get("icon_url"), "name_color": item.get("name_color")},
                   "won", "auction_won",
                   detail=f"{(data.get('total_value') or 0) / 100:.2f} C")

    async def _on_deleted_item(self, items) -> None:
        """A listing left the market (sold, won or withdrawn) — history only."""
        if self._dash is None:
            return
        ids = [i.get("id") if isinstance(i, dict) else i
               for i in (items if isinstance(items, list) else [items])]
        ids = [i for i in ids if isinstance(i, int)]
        if ids:
            self._dash.emit("listings_removed", ids=ids)

    async def _consider_auction_update(self, item) -> None:
        item_id = item.get("id")
        highest = item.get("auction_highest_bid")
        if item_id is None or highest is None:
            return
        if item_id in self.__dict__.get("_finished_auctions", ()):
            return

        market_name = await self._market_name_for(item_id)
        if not market_name:
            return
        if item_id in self._my_bids:
            self._last_highest[item_id] = highest      # dashboard: leading/outbid
            ends = item.get("auction_ends_at")
            if ends and item_id in self._auction_info:  # late bid may extend it
                self._auction_info[item_id]["ends_at"] = ends
        if item.get("auction_highest_bidder") == self._user["id"]:
            return

        # Stale-event guard: if the event's highest bid is at or below our own
        # last placed bid, we're still winning and this is an out-of-date update —
        # bidding now would only raise our own price. (The bidder-id check above
        # misses this because a stale event carries the pre-bid highest_bidder.)
        if highest <= self._my_bids.get(item_id, 0):
            return

        ev = {"id": item_id, "market_name": market_name,
              "auction_ends_at": (self._auction_info.get(item_id) or {}).get("ends_at")}
        settings = self._settings
        if settings.excluded(market_name) or settings.disabled(market_name):
            self._feed(ev, "skip", "excluded", detail="przebici — reguła wyklucza")
            return
        bid_max = self._fresh_bid_max(market_name)
        if bid_max is None:
            self._feed(ev, "skip", "stale_price", detail="przebici")
            return
        cap = settings.get("max_bid")
        if cap is not None:
            bid_max = min(bid_max, int(cap * 100))

        # Empire requires exactly 1% above (rounded half away from zero); the
        # client helper implements that rule so the bid isn't rejected.
        bid = self.empire.min_next_bid(highest)
        if bid_max < bid:
            self._feed(ev, "skip", "outbid", bid_max=bid_max,
                       detail=f"najwyższa {highest / 100:.2f} C > nasz max")
            return
        # Skip what we can't afford (see _consider_new_item) — stops the futile
        # outbid loop while others keep raising an auction past our balance.
        if bid > self._balance:
            self._feed(ev, "skip", "over_balance", bid_max=bid_max, detail="przebici")
            return
        if settings.get("bidding_paused"):
            self._feed(ev, "skip", "paused", bid_max=bid_max, detail="przebici")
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
            self._last_bid_error = None
            result = await self._place_bid(item_id, bid, bid_max=bid_max)
            if result is BidResult.SUCCESS:
                self._feed(ev, "outbid", "outbid_placed", bid_max=bid_max,
                           detail=f"{highest / 100:.2f} -> "
                                  f"{self._my_bids.get(item_id, bid) / 100:.2f} C")
            else:
                reason, detail = self._fail_reason(result)
                self._feed(ev, "fail", reason, bid_max=bid_max, detail=detail)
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
            self._feed_auction_won(data, status)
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
        # Same pruning for the dashboard-only maps (bounded to live auctions).
        self._auction_info = {i: v for i, v in self._auction_info.items()
                              if i in self._active_auctions}
        self._last_highest = {i: v for i, v in self._last_highest.items()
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
