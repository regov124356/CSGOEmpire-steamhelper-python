"""
Realtime auction bidder for CSGOEmpire.

Listens to the CSGOEmpire trade websocket and bids on auctions whose price is at
or below our own valuation (price_empire in the DB, produced by PriceService from
CSFloat resale value). Winning below our valuation is the margin.

This is the buying counterpart to TradeBot (which accepts the resulting trades).
It runs in its own isolated process (spawned by main.py) with its own
CSGOEmpireClient and rate-limit slice, reading prices from Redis across the
process boundary.

REST (place bid / list auctions / metadata) goes through CSGOEmpireClient; only
the websocket transport and the bidding strategy live here.
"""

import asyncio
import time
from datetime import datetime, timezone
from enum import Enum

import socketio

from logger import logger as _logger
logger = _logger.prefixed("bidder")
from price_cache import PriceCache
from csgoempire_client import CSGOEmpireClient, CSGOEmpireError
from inventory_cap import InventoryCap

# Websocket lives on a different host than the REST API.
WS_URL = "wss://trade.csgoempire.com"
WS_PATH = "/s/"
NAMESPACE = "/trade"

MIN_BALANCE = 30           # coincents; below this we can't meaningfully bid
PRICE_MAX_ABOVE = 20       # only surface auctions <= 20% above market value
# Don't trust a price older than this (PriceService stalled / process down) —
# bidding on a stale valuation risks overpaying. price_updated_at is naive UTC.
PRICE_MAX_AGE = 60 * 60
PER_PAGE = 2500
RECONNECT_DELAY = 5
INIT_RETRY_DELAY = 180
# Cap on retries while Empire reports "one trade at a time" (1s apart).
MAX_ONE_TRADE_RETRIES = 10
# A live Empire auction runs this long; used as the fallback auction-end when an
# event carries no auction_ends_at.
AUCTION_DURATION = 180
# Buy-now fallback: an auction we couldn't bid on (seller cap or rate-limit) may
# expire unsold and land on buy-now. After the auction would have ended (plus a
# buffer for server lag) we sweep the marketplace for any standing buy-now listing
# of that skin below our valuation and buy it. BUYNOW_SCAN_BUFFER is that lag
# margin; _buynow_sweeper polls the watched skins every BUYNOW_SWEEP_INTERVAL.
BUYNOW_SCAN_BUFFER = 30
BUYNOW_SWEEP_INTERVAL = 15
# If a buy-now sweep is blocked by the per-seller cap, we stop the sweep (the
# remaining cheapest listings are likely the same capped seller's stack) and
# re-arm the skin to retry on the next freed seller slot. The re-arm clock starts
# at the first cap and isn't refreshed, so retries are bounded to this age.
BUYNOW_RETRY_MAX_AGE = 60 * 60
# Trade statuses that end a trade with a seller and so free one of the 5 active-
# trade slots, used to retry a cap-blocked buy-now sweep: completed/received (6),
# declined (7), cancelled (8), timed out (9), credited/refunded (10), completed-
# but-reversible i.e. received (13), trade-reversed (14), timed-out-but-reversible
# (15). NOT freed — still active/open: 0-4, SENT (5 = "delivered but unconfirmed",
# item on its way but not received), DISPUTED (11), ERROR (-1, ambiguous). Over-
# triggering is safe (the retry sweep re-checks the cap).
TRADE_SLOT_FREED_STATUSES = (6, 7, 8, 9, 10, 13, 14, 15)
# Market scan page size: the marketplace browse used both by the first-fresh-price
# sweep and the deferred buy-now sweep above.
MARKET_SCAN_PER_PAGE = 100
# CSGOEmpire's websocket pushes no balance event, so balance is cached from
# metadata and only refetched at most once per this window (coalesces the burst
# of trade_status events that all signal the same balance change).
BALANCE_TTL = 5.0
# Debounce the authoritative get_active_auctions refresh. Each won auction is added
# to the id->name map locally (we already have id+name from the event), so we only
# need the full GET occasionally (to prune ended auctions + _my_bids). Without this,
# a seller-dump storm fires one get_active_auctions per win — a top 429 amplifier.
AUCTIONS_REFRESH_INTERVAL = 30.0
# After a seller-cap (or seller-unavailable) reject on a market_name, pause bidding
# NEW auctions of that name for this long. A burst of identical cases is one
# seller's dump, so the anonymous auctions can't be filtered by seller id — the name
# is the proxy: pausing it skips the rest of that seller's dump (which would all just
# re-cap and burn bid POSTs into a 429). The capped name is still buy-now-watched.
NAME_BACKOFF = 45.0

# Empire error messages we react to specifically.
ERR_ONE_TRADE = "You can only make one trade at a time. Please wait a moment and try again."
ERR_NO_BALANCE = ("You don't have enough coins to do that!",
                  "You don't have enough balance to do that!")
ERR_OUTBID = ("This item has already been bid on for a higher amount",
              "This offer was already placed by someone else!")
# Per-seller cap: we already hold 5 active trades with this seller, so the bid is
# refused. The skin is registered for a deferred buy-now sweep (see _watch_for_buynow).
ERR_SELLER_CAP = "You've reached the limit of active trades with this seller"
# A seller-level temporary block (distinct from the 5-trade cap): the seller can't
# trade with us right now. Same effect as the cap — treat it identically.
ERR_SELLER_UNAVAILABLE = "This seller cannot trade with you at the moment"
# Server's way of saying we're already winning this auction — terminal success,
# not an error: there is nothing to escalate.
ERR_ALREADY_HIGHEST = "Your current offer is already the highest one!"


class BidResult(Enum):
    SUCCESS = 1
    FAILED = 0
    NO_BALANCE = 2
    SELLER_CAP = 3
    RATE_LIMITED = 4
    INV_CAPPED = 5   # blocked by the inventory cap (Steam item-limit guard)


class BuyResult(Enum):
    """Outcome of a single buy-now withdraw, so a market sweep can both react
    (cap -> early-stop + re-arm; no-balance -> early-stop, no re-arm) and report
    counts (bought vs ignored)."""
    BOUGHT = 1
    CAPPED = 2
    FAILED = 3
    NO_BALANCE = 4
    INV_CAPPED = 5   # blocked by the inventory cap (Steam item-limit guard)


class BiddingBot:
    def __init__(self, empire: CSGOEmpireClient, cache: PriceCache,
                 cap_cfg: dict | None = None, telegram=None, redis=None,
                 invcap_key: str | None = None, invcap_state_key: str | None = None,
                 account_label: str = ""):
        self.empire = empire
        # Inventory cap: consulted before every NEW acquisition so the account never
        # hits Steam's ~1000-item limit. The authoritative count is published to
        # Redis by the main process (which owns the Steam client); the bidder reads
        # it here. Defaults are safe if no config is supplied. See
        # PLAN_inventory_cap.md.
        #
        # invcap_key / invcap_state_key are per-account in the multi-account run: the
        # bidder must read the SAME snapshot key its account's publisher writes, and
        # publish its cap state to the account's state key so the orchestrator's
        # rotation signal reads the right account. Default (None) -> the single-account
        # shared keys. See PLAN_multi_account_fill.md.
        cap_cfg = cap_cfg or {}
        cap_kwargs = {}
        if invcap_key is not None:
            cap_kwargs["key"] = invcap_key
        self._cap = InventoryCap(
            redis,
            stop=cap_cfg.get("stop", 950),
            resume=cap_cfg.get("resume", 940),
            poll_interval=cap_cfg.get("bidder_poll_seconds", 5.0),
            stale_ttl=cap_cfg.get("stale_ttl_seconds", 660.0),
            telegram=telegram, state_key=invcap_state_key, label=account_label,
            **cap_kwargs)
        # In-memory price mirror written by PriceService; read on every auction
        # event instead of hitting the DB on the bidding hot path.
        self.cache = cache
        # React to a skin's first fresh price by sweeping the market for buy-now
        # deals already below our valuation (see _on_price_set). The listener runs
        # on whichever task feeds the cache — PriceService in-process or the Redis
        # subscriber out-of-process — so it works the same in both deployments.
        self.cache.set_listener(self._on_price_set)
        # Skins already market-scanned this run, so we sweep each only once.
        self._market_scanned: set[str] = set()
        # Skins with a market sweep in flight right now, to coalesce the three
        # scan triggers (first-price, deferred sweeper, slot-free retry) that can
        # fire for one name near-simultaneously — see _scan_market_deal.
        self._scanning: set[str] = set()
        # Strong refs to in-flight scan tasks so they aren't garbage-collected.
        self._bg_tasks: set[asyncio.Task] = set()
        # handle_sigint=False: don't let socketio reinstall a SIGINT handler on
        # connect. In the isolated bidder process bidder_main.py sets SIG_IGN and
        # the parent drives shutdown via stop_event; socketio's handler would
        # override that and raise KeyboardInterrupt mid-shutdown, aborting the
        # graceful disconnect and leaking the aiohttp session.
        self._sio = socketio.AsyncClient(ssl_verify=False, reconnection=False,
                                         handle_sigint=False)
        self._auctions_lock = asyncio.Lock()
        # Empire processes one trade at a time, so serialise our bids instead of
        # firing them concurrently and fighting "one trade at a time" errors.
        self._bid_lock = asyncio.Lock()
        self._active_auctions: dict[int, str] = {}  # auction id -> market_name
        # Our last successfully-placed bid per auction. The websocket can deliver
        # a stale auction_update (old state, from before our bid landed) whose
        # highest_bidder isn't us, which would slip past the bidder-id check and
        # make us re-bid against our own winning bid. Guarding on this stops that
        # self-escalation while still reacting to genuine higher competitors.
        self._my_bids: dict[int, int] = {}  # auction id -> our last placed bid
        # Items with an in-flight bid chain. A single _place_bid already escalates
        # to the current highest via the server's next_bid, so concurrent
        # auction_update events for the same item (the websocket delivers several
        # per batch) are redundant — bidding on them in parallel storms the bid
        # endpoint into a 429 and bids us against ourselves. Coalesce to one chain.
        self._bidding_items: set[int] = set()
        # Skins we couldn't bid on (seller cap or rate-limit), keyed by market_name
        # -> deadline ts (auction end + buffer). Once the deadline passes,
        # _buynow_sweeper sweeps the marketplace for any buy-now listing of that
        # skin below our valuation and buys it. A lock serialises buying so two
        # scans can't double-spend.
        self._buynow_watch: dict[str, float] = {}
        # Skins whose buy-now sweep got blocked by the per-seller cap, keyed by
        # market_name -> expiry ts. Retried by _retry_buynow on the next freed
        # seller slot until bought, gone, or expired (BUYNOW_RETRY_MAX_AGE).
        self._buynow_retry: dict[str, float] = {}
        self._buynow_lock = asyncio.Lock()
        # market_name -> ts until which we pause bidding new auctions of it, set on a
        # seller-cap/unavailable reject to skip the rest of one seller's dump (T2).
        self._name_backoff: dict[str, float] = {}
        self._meta: dict | None = None
        self._balance: int = 0          # cached, coins*100
        self._last_refresh: float = 0.0  # monotonic time of last metadata fetch
        self._last_auctions_refresh: float = 0.0  # monotonic; debounces the GET
        self._stopping = False          # set by stop() for graceful shutdown
        self._register_handlers()

    @property
    def _user(self) -> dict:
        return self._meta["user"]

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def run(self) -> None:
        sweeper = asyncio.create_task(self._buynow_sweeper())
        cap_poll = asyncio.create_task(self._cap.run())
        try:
            while not self._stopping:
                try:
                    await self._connect_and_wait()
                except Exception as e:
                    if self._stopping:
                        break
                    logger.error(f"[ws] init failed: {e}")
                    await asyncio.sleep(INIT_RETRY_DELAY)
                    continue
                if self._stopping:
                    break
                logger.info(f"[ws] disconnected — reconnecting in {RECONNECT_DELAY}s")
                await asyncio.sleep(RECONNECT_DELAY)
        finally:
            sweeper.cancel()
            cap_poll.cancel()
        logger.info("[ws] bidder stopped")

    async def stop(self) -> None:
        """Graceful shutdown: stop reconnecting and drop the websocket. The
        process keeps running (TradeBot drains pending trades) until the caller
        decides to exit."""
        self._stopping = True
        try:
            await self._sio.disconnect()
        except Exception as e:
            logger.error(f"[ws] disconnect on stop failed: {e}")

    async def _connect_and_wait(self) -> None:
        # Fresh metadata each connection -> fresh socket token/signature/balance.
        await self._fetch_metadata()
        logger.info("[ws] connecting...")
        await self._sio.connect(
            WS_URL, namespaces=[NAMESPACE], socketio_path=WS_PATH,
            transports=["websocket"],
            headers={"User-Agent": f"{self._user['id']} API Bot"})
        await self._sio.wait()  # returns on disconnect

    def _register_handlers(self) -> None:
        self._sio.on("connect", self._on_connect, namespace=NAMESPACE)
        self._sio.on("init", self._on_init, namespace=NAMESPACE)
        self._sio.on("new_item", self._on_new_item, namespace=NAMESPACE)
        self._sio.on("auction_update", self._on_auction_update, namespace=NAMESPACE)
        self._sio.on("trade_status", self._on_trade_status, namespace=NAMESPACE)
        self._sio.on("disconnect", self._on_disconnect, namespace=NAMESPACE)

    # ------------------------------------------------------------------ #
    # connection / auth events
    # ------------------------------------------------------------------ #
    async def _on_connect(self) -> None:
        logger.info("[ws] connected")

    async def _on_init(self, data) -> None:
        if data and data.get("authenticated"):
            logger.info(f"[ws] authenticated as {data.get('name')}")
            await self._update_filters()
        else:
            await self._sio.emit("identify", {
                "uid": self._user["id"],
                "model": self._user,
                "authorizationToken": self._meta["socket_token"],
                "signature": self._meta["socket_signature"],
            }, namespace=NAMESPACE)

    async def _on_disconnect(self) -> None:
        logger.info("[ws] socket disconnected")

    async def _fetch_metadata(self) -> None:
        """Refetch metadata and refresh the cached balance."""
        self._meta = await self.empire.get_metadata()
        self._balance = self._user.get("balance", 0)
        self._last_refresh = time.monotonic()

    async def _update_filters(self) -> None:
        if self._balance < MIN_BALANCE:
            logger.info(f"[filters] balance too low to bid: {self._balance / 100:.2f} C")
            return
        await self._sio.emit("filters", {
            "price_max": self._balance,
            "per_page": PER_PAGE,
            "auction": "yes",
            "price_max_above": PRICE_MAX_ABOVE,
        }, namespace=NAMESPACE)
        logger.info(f"[filters] updated — balance {self._balance / 100:.2f} C")

    async def _refresh_user_and_filters(self) -> None:
        # Coalesce bursts: skip the REST refetch if we just refreshed; the cached
        # balance is good enough until the TTL elapses.
        if time.monotonic() - self._last_refresh >= BALANCE_TTL:
            await self._fetch_metadata()
        await self._update_filters()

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
                # Remember this win locally (we have id+name from the event); the
                # authoritative GET is debounced so a seller-dump storm doesn't fire
                # one get_active_auctions per win (a top 429 amplifier).
                await self._remember_auction(item_id, market_name)
                await self._refresh_active_auctions()
            elif result is BidResult.NO_BALANCE:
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
        finally:
            self._bidding_items.discard(item_id)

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
        # live highest via next_bid, so drop concurrent updates for it.
        if item_id in self._bidding_items:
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
            self._bidding_items.discard(item_id)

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
        _scan_market_deal). Cancelled on shutdown."""
        try:
            while True:
                await asyncio.sleep(BUYNOW_SWEEP_INTERVAL)
                now = time.time()
                due = [name for name, dl in self._buynow_watch.items()
                       if now >= dl]
                for name in due:
                    self._buynow_watch.pop(name, None)
                    await self._scan_market_deal(name)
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
            await self._refresh_user_and_filters()
            return BuyResult.BOUGHT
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
        self._scanning.add(market_name)
        try:
            await self._scan_market_deal_impl(market_name)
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

    # ------------------------------------------------------------------ #
    # bidding
    # ------------------------------------------------------------------ #
    async def _place_bid(self, item_id, bid_value: int, bid_max: int) -> BidResult:
        """Place a bid, escalating up to bid_max when outbid. Serialised by the
        bid lock so only one bid is in flight at a time (Empire requirement)."""
        async with self._bid_lock:
            # Inventory cap: block only a bid on an item we DON'T already hold (a
            # new item = a potential new Steam slot). Escalating a bid we already
            # hold (item_id in _my_bids) adds no item, so it's always allowed even
            # at the cap — otherwise we'd abandon auctions already reserved.
            if item_id not in self._my_bids and not self._cap.allow_new(len(self._my_bids)):
                logger.info(f"[bid] {item_id} skipped — inventory cap")
                return BidResult.INV_CAPPED

            one_trade_retries = 0
            # A competing bid (ERR_OUTBID) means the auction is contested: it'll be
            # won and never falls through to buy-now, so a cap/rate-limit bail on a
            # contested auction must NOT register a buy-now watch.
            saw_competitor = False
            while True:
                try:
                    await self.empire.place_bid(item_id, bid_value, fail_fast_429=True)
                    logger.info(f"[bid] {item_id} placed {bid_value / 100:.2f} C")
                    # Remember our winning bid so a stale auction_update can't make
                    # us re-bid against ourselves (see _consider_auction_update).
                    self._my_bids[item_id] = bid_value
                    return BidResult.SUCCESS
                except CSGOEmpireError as err:
                    payload = err.payload if isinstance(err.payload, dict) else {}
                    message = payload.get("message", "")

                    if err.status and err.status >= 500:
                        logger.error(f"[bid] {item_id} failed — server error")
                        return BidResult.FAILED

                    if err.status == 429:
                        # Rate-limited (server 429 or our own fail_fast bail). Only
                        # worth a buy-now watch if the auction wasn't contested.
                        if saw_competitor:
                            logger.info(f"[bid] {item_id} rate-limited (contested) "
                                        f"— leaving it")
                            return BidResult.FAILED
                        # Neutral log: whether this actually leads to a buy-now watch
                        # is the caller's call (only _consider_new_item watches; a
                        # contested auction_update discards this result). Don't claim
                        # "watching market" here or the log lies on the outbid path.
                        logger.info(f"[bid] {item_id} rate-limited")
                        return BidResult.RATE_LIMITED

                    if message == ERR_ALREADY_HIGHEST:
                        # We already hold the top bid; nothing to escalate. Treat
                        # as success and remember it so stale updates don't retry.
                        logger.info(f"[bid] {item_id} already highest — done")
                        self._my_bids[item_id] = max(
                            self._my_bids.get(item_id, 0), bid_value)
                        return BidResult.SUCCESS

                    if message == ERR_ONE_TRADE:
                        one_trade_retries += 1
                        if one_trade_retries > MAX_ONE_TRADE_RETRIES:
                            logger.error(f"[bid] {item_id} gave up — 'one trade at a time' persisted")
                            return BidResult.FAILED
                        await asyncio.sleep(1)
                        continue

                    if any(m in message for m in ERR_OUTBID):
                        # Being outbid is the normal rhythm of a live auction, not
                        # an error: log it as a plain outbid and climb one tick.
                        saw_competitor = True
                        next_bid = payload.get("data", {}).get("next_bid")
                        if next_bid is not None and int(next_bid) <= bid_max:
                            bid_value = int(next_bid)
                            logger.info(f"[outbid] {item_id} outbid — re-bidding at "
                                        f"{bid_value / 100:.2f} C")
                            continue
                        # Competitor pushed past our max valuation; we walk away.
                        logger.info(f"[outbid] {item_id} outbid above our max — leaving it")
                        return BidResult.FAILED

                    if any(m in message for m in ERR_NO_BALANCE):
                        logger.info(f"[bid] {item_id} not enough balance to bid")
                        return BidResult.NO_BALANCE

                    if ERR_SELLER_CAP in message or ERR_SELLER_UNAVAILABLE in message:
                        # 5-trade cap or a temporary seller block. Worth a buy-now
                        # watch + name backoff only if the auction wasn't contested (a
                        # contested one is won, never buy-now).
                        if saw_competitor:
                            logger.info(f"[bid] {item_id} seller cap/unavailable "
                                        f"(contested) — leaving it")
                            return BidResult.FAILED
                        logger.info(f"[bid] {item_id} seller cap/unavailable")
                        return BidResult.SELLER_CAP

                    # Anything we don't specifically handle is genuinely unexpected.
                    logger.error(f"[bid] {item_id} rejected — {message or err}")
                    return BidResult.FAILED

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
