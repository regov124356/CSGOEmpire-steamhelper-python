"""BiddingBot: composes the connection, auction, bidding and buy-now mixins over
one shared state object built in __init__."""

import asyncio

import socketio

from logger import logger as _logger
logger = _logger.prefixed("bidder")

from price_cache import PriceCache
from csgoempire_client import CSGOEmpireClient
from inventory_cap import InventoryCap

from ._connection import ConnectionMixin
from ._auctions import AuctionsMixin
from ._bidding import BiddingMixin
from ._buynow import BuyNowMixin


class BiddingBot(ConnectionMixin, AuctionsMixin, BiddingMixin, BuyNowMixin):
    def __init__(self, empire: CSGOEmpireClient, cache: PriceCache,
                 cap_cfg: dict | None = None, telegram=None, redis=None,
                 invcap_key: str | None = None, invcap_state_key: str | None = None,
                 account_label: str = "", settings=None, dash=None):
        self.empire = empire
        # Live dashboard-editable settings (pause, max bid, include/exclude rules…)
        # read from a background-refreshed cache — never awaited on the hot path.
        # Without one, defaults apply (= the pre-dashboard behaviour).
        from dash_settings import SettingsCache
        self._settings = settings if settings is not None else SettingsCache(None)
        # Dashboard event bus (fire-and-forget); None = no dashboard output.
        self._dash = dash
        self._account_label = account_label
        self._last_bid_error: str | None = None
        self._auction_info: dict[int, dict] = {}   # item_id -> {ends_at, max}
        self._last_highest: dict[int, int] = {}    # item_id -> last seen highest bid
        self._track_requested: set[str] = set()
        self._redis = redis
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
        # ssl_verify on: the socket auth (token + signature) crosses this link.
        self._sio = socketio.AsyncClient(ssl_verify=True, reconnection=False,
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
        # Auctions Empire told us already ended: their late auction_updates are ignored.
        self._finished_auctions: set = set()
        # Items with an in-flight bid chain. A single _place_bid already escalates
        # to the current highest via the server's next_bid, so concurrent
        # auction_update events for the same item (the websocket delivers several
        # per batch) are redundant — bidding on them in parallel storms the bid
        # endpoint into a 429 and bids us against ourselves. Coalesce to one chain.
        self._bidding_items: set[int] = set()
        # Latest auction_update that arrived for an item while its chain was in
        # flight (coalesced away). Replayed once the chain ends, so an outbid that
        # landed during our own bid POST is still answered (the stale-event guard
        # drops it if our bid already tops it).
        self._missed_updates: dict[int, dict] = {}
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
