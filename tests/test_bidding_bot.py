"""Characterization tests for bidding_bot.py — lock in current behavior before the
planned refactor. No network: BiddingBot is built via __new__ (bypassing the
socketio/redis/InventoryCap construction) and only the attributes each method
touches are set. Fakes stand in for the Empire client, price cache and inv cap.
Run: python test_bidding_bot.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio
from datetime import datetime, timedelta, timezone


def _utcnow():
    """Naive UTC, matching bidding_bot._fresh_bid_max's clock."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

from bidding_bot import (
    BiddingBot, BidResult, BuyResult,
    MAX_ONE_TRADE_RETRIES, PRICE_MAX_AGE, AUCTION_DURATION, BUYNOW_SCAN_BUFFER,
    ERR_ONE_TRADE, ERR_OUTBID, ERR_NO_BALANCE, ERR_ALREADY_HIGHEST,
    ERR_SELLER_CAP, ERR_SELLER_UNAVAILABLE,
)
from csgoempire_client import CSGOEmpireClient, CSGOEmpireError


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #
class FakeCap:
    """Inventory cap stub. allow_new returns a fixed verdict; note_acquired counts."""
    def __init__(self, allow=True):
        self._allow = allow
        self.acquired = 0

    def allow_new(self, held):
        return self._allow

    def note_acquired(self, n=1):
        self.acquired += n


class FakeCache:
    """Price mirror stub: get() returns a fixed (price, updated_at) row or None."""
    def __init__(self, row):
        self._row = row

    def get(self, name):
        return self._row


class BidEmpire:
    """place_bid replays a scripted sequence of outcomes. Each step is either
    ("ok",) or ("err", status, message, next_bid). Exhausted script -> ("ok",)."""
    min_next_bid = staticmethod(CSGOEmpireClient.min_next_bid)

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    async def place_bid(self, item_id, value, *, fail_fast_429=False):
        self.calls += 1
        step = self.script.pop(0) if self.script else ("ok",)
        if step[0] == "ok":
            return {"success": True}
        _, status, message, next_bid = step
        payload = {"message": message}
        if next_bid is not None:
            payload["data"] = {"next_bid": next_bid}
        raise CSGOEmpireError("boom", status=status, payload=payload)


class MarketEmpire:
    """get_listed_items returns a fixed listing page; create_withdrawal records a
    buy or raises whatever ``withdraw(item_id, price)`` returns (for cap/balance)."""
    def __init__(self, listings, *, withdraw=None):
        self.listings = listings
        self._withdraw = withdraw or (lambda item_id, price: None)
        self.bought = []

    async def get_listed_items(self, **kw):
        return {"data": self.listings}

    async def create_withdrawal(self, item_id, price):
        r = self._withdraw(item_id, price)
        if isinstance(r, Exception):
            raise r
        self.bought.append((item_id, price))


def _cap_error():
    return CSGOEmpireError("cap", status=400, payload={"message": ERR_SELLER_CAP})


def _nobal_error():
    return CSGOEmpireError("bal", status=400, payload={"message": ERR_NO_BALANCE[0]})


class _FastSleep:
    """Context manager: replace asyncio.sleep with a no-op so the 1s one-trade
    retry backoff doesn't make the test wait ~11s."""
    def __enter__(self):
        self._orig = asyncio.sleep
        async def _fast(_):
            return None
        asyncio.sleep = _fast
        return self

    def __exit__(self, *exc):
        asyncio.sleep = self._orig


# --------------------------------------------------------------------------- #
# builders
# --------------------------------------------------------------------------- #
def bid_bot(empire, *, held=None, cap_allow=True):
    bot = BiddingBot.__new__(BiddingBot)
    bot.empire = empire
    bot._bid_lock = asyncio.Lock()
    bot._my_bids = dict(held or {})
    bot._cap = FakeCap(cap_allow)
    return bot


async def _noop(*a, **k):
    return None


def scan_bot(empire, *, balance, price_row, cap_allow=True):
    bot = BiddingBot.__new__(BiddingBot)
    bot.empire = empire
    bot._balance = balance
    bot.cache = FakeCache(price_row)
    bot._buynow_lock = asyncio.Lock()
    bot._buynow_retry = {}
    bot._my_bids = {}
    bot._cap = FakeCap(cap_allow)
    bot._refresh_user_and_filters = _noop
    return bot


# --------------------------------------------------------------------------- #
# _place_bid state machine
# --------------------------------------------------------------------------- #
async def test_place_bid_success_records_my_bid():
    e = BidEmpire([("ok",)])
    bot = bid_bot(e)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.SUCCESS
    assert bot._my_bids[11] == 100
    assert e.calls == 1


async def test_place_bid_inv_capped_new_item_never_posts():
    e = BidEmpire([("ok",)])
    bot = bid_bot(e, held={}, cap_allow=False)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.INV_CAPPED
    assert e.calls == 0                       # blocked before any POST


async def test_place_bid_escalating_held_item_allowed_at_cap():
    # We already hold item 11 -> escalating it adds no Steam slot, so allowed even
    # though the cap is closed.
    e = BidEmpire([("ok",)])
    bot = bid_bot(e, held={11: 50}, cap_allow=False)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.SUCCESS
    assert e.calls == 1


async def test_place_bid_outbid_climbs_to_next_bid():
    e = BidEmpire([("err", 400, ERR_OUTBID[0], 150), ("ok",)])
    bot = bid_bot(e)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.SUCCESS
    assert bot._my_bids[11] == 150            # climbed to server's next_bid
    assert e.calls == 2


async def test_place_bid_outbid_above_max_walks_away():
    e = BidEmpire([("err", 400, ERR_OUTBID[0], 250)])
    bot = bid_bot(e)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.FAILED
    assert 11 not in bot._my_bids


async def test_place_bid_already_highest_is_success():
    e = BidEmpire([("err", 400, ERR_ALREADY_HIGHEST, None)])
    bot = bid_bot(e, held={11: 90})
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.SUCCESS
    assert bot._my_bids[11] == 100            # max(90, 100)


async def test_place_bid_one_trade_retries_then_succeeds():
    with _FastSleep():
        e = BidEmpire([("err", 400, ERR_ONE_TRADE, None),
                       ("err", 400, ERR_ONE_TRADE, None), ("ok",)])
        bot = bid_bot(e)
        r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.SUCCESS
    assert e.calls == 3


async def test_place_bid_one_trade_gives_up_after_max():
    with _FastSleep():
        e = BidEmpire([("err", 400, ERR_ONE_TRADE, None)] * (MAX_ONE_TRADE_RETRIES + 1))
        bot = bid_bot(e)
        r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.FAILED


async def test_place_bid_429_uncontested_is_rate_limited():
    e = BidEmpire([("err", 429, "rate limited", None)])
    bot = bid_bot(e)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.RATE_LIMITED       # caller may arm a buy-now watch


async def test_place_bid_429_after_competitor_is_failed():
    # A contested auction (we saw ERR_OUTBID first) that then 429s must NOT be
    # reported as RATE_LIMITED — it's won by someone, never falls to buy-now.
    e = BidEmpire([("err", 400, ERR_OUTBID[0], 150), ("err", 429, "rl", None)])
    bot = bid_bot(e)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.FAILED


async def test_place_bid_server_error_is_failed():
    e = BidEmpire([("err", 500, "boom", None)])
    bot = bid_bot(e)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.FAILED


async def test_place_bid_no_balance():
    e = BidEmpire([("err", 400, ERR_NO_BALANCE[1], None)])
    bot = bid_bot(e)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.NO_BALANCE


async def test_place_bid_seller_cap_uncontested():
    e = BidEmpire([("err", 400, ERR_SELLER_CAP, None)])
    bot = bid_bot(e)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.SELLER_CAP


async def test_place_bid_seller_unavailable_after_competitor_is_failed():
    e = BidEmpire([("err", 400, ERR_OUTBID[0], 150),
                   ("err", 400, ERR_SELLER_UNAVAILABLE, None)])
    bot = bid_bot(e)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.FAILED             # contested -> no buy-now escalation


async def test_place_bid_unknown_message_is_failed():
    e = BidEmpire([("err", 400, "some brand new error", None)])
    bot = bid_bot(e)
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.FAILED


# --------------------------------------------------------------------------- #
# _fresh_bid_max staleness gate
# --------------------------------------------------------------------------- #
def _bot_with_cache(row):
    bot = BiddingBot.__new__(BiddingBot)
    bot.cache = FakeCache(row)
    return bot


async def test_fresh_bid_max_none_when_unpriced():
    assert _bot_with_cache(None)._fresh_bid_max("AK") is None


async def test_fresh_bid_max_none_when_no_timestamp():
    assert _bot_with_cache((100, None))._fresh_bid_max("AK") is None


async def test_fresh_bid_max_none_when_stale():
    old = _utcnow() - timedelta(seconds=PRICE_MAX_AGE + 60)
    assert _bot_with_cache((100, old))._fresh_bid_max("AK") is None


async def test_fresh_bid_max_returns_price_when_fresh():
    fresh = _utcnow()
    assert _bot_with_cache((137, fresh))._fresh_bid_max("AK") == 137


# --------------------------------------------------------------------------- #
# _watch_for_buynow deadline bookkeeping
# --------------------------------------------------------------------------- #
def _watch_bot():
    bot = BiddingBot.__new__(BiddingBot)
    bot._buynow_watch = {}
    return bot


async def test_watch_sets_deadline_from_auction_end():
    bot = _watch_bot()
    bot._watch_for_buynow("AK", 1000.0)
    assert bot._buynow_watch["AK"] == 1000.0 + BUYNOW_SCAN_BUFFER


async def test_watch_extends_only_forward():
    bot = _watch_bot()
    bot._watch_for_buynow("AK", 1000.0)
    bot._watch_for_buynow("AK", 500.0)        # earlier -> ignored
    assert bot._buynow_watch["AK"] == 1000.0 + BUYNOW_SCAN_BUFFER
    bot._watch_for_buynow("AK", 2000.0)       # later -> pushes out
    assert bot._buynow_watch["AK"] == 2000.0 + BUYNOW_SCAN_BUFFER


async def test_watch_ignores_missing_name():
    bot = _watch_bot()
    bot._watch_for_buynow(None, 1000.0)
    assert bot._buynow_watch == {}


async def test_watch_uses_duration_fallback_without_end():
    import time
    bot = _watch_bot()
    before = time.time()
    bot._watch_for_buynow("AK", None)
    lo = before + AUCTION_DURATION + BUYNOW_SCAN_BUFFER
    assert bot._buynow_watch["AK"] >= lo - 1   # ~now + duration + buffer


# --------------------------------------------------------------------------- #
# _scan_market_deal_impl filter + buy loop
# --------------------------------------------------------------------------- #
async def test_scan_buys_valid_deals_cheapest_first_and_filters():
    now_future = 10 ** 12       # far-future ts -> looks like a live auction
    listings = [
        {"id": 1, "market_name": "AK", "market_value": 80},                     # deal
        {"id": 2, "market_name": "AK", "market_value": 60},                     # cheaper deal
        {"id": 3, "market_name": "AK", "market_value": 200},                    # >= bid_max, skip
        {"id": 4, "market_name": "M4", "market_value": 50},                     # wrong name, skip
        {"id": 5, "market_name": "AK", "market_value": 70,
         "auction_number_of_bids": 3},                                          # has bids, skip
        {"id": 6, "market_name": "AK", "market_value": 55,
         "auction_ends_at": now_future},                                        # live auction, skip
    ]
    e = MarketEmpire(listings)
    bot = scan_bot(e, balance=10_000, price_row=(100, _utcnow()))
    await bot._scan_market_deal_impl("AK")
    assert e.bought == [(2, 60), (1, 80)]     # only valid deals, cheapest first


async def test_scan_seller_cap_stops_and_rearms():
    listings = [
        {"id": 1, "market_name": "AK", "market_value": 60},
        {"id": 2, "market_name": "AK", "market_value": 80},
    ]
    # First buy OK, second seller-capped -> stop, re-arm the skin for retry.
    e = MarketEmpire(listings,
                     withdraw=lambda i, p: _cap_error() if i == 2 else None)
    bot = scan_bot(e, balance=10_000, price_row=(100, _utcnow()))
    await bot._scan_market_deal_impl("AK")
    assert e.bought == [(1, 60)]
    assert "AK" in bot._buynow_retry          # re-armed


async def test_scan_no_balance_stops_without_rearm():
    listings = [
        {"id": 1, "market_name": "AK", "market_value": 60},
        {"id": 2, "market_name": "AK", "market_value": 80},
    ]
    e = MarketEmpire(listings,
                     withdraw=lambda i, p: _nobal_error() if i == 2 else None)
    bot = scan_bot(e, balance=10_000, price_row=(100, _utcnow()))
    await bot._scan_market_deal_impl("AK")
    assert e.bought == [(1, 60)]
    assert "AK" not in bot._buynow_retry      # NOT re-armed on out-of-coins


async def test_scan_clean_finish_disarms_retry():
    listings = [{"id": 1, "market_name": "AK", "market_value": 60}]
    e = MarketEmpire(listings)
    bot = scan_bot(e, balance=10_000, price_row=(100, _utcnow()))
    bot._buynow_retry["AK"] = 10 ** 12        # pre-armed
    await bot._scan_market_deal_impl("AK")
    assert e.bought == [(1, 60)]
    assert "AK" not in bot._buynow_retry      # cleared after a clean sweep


async def test_scan_no_deals_disarms_retry():
    listings = [{"id": 3, "market_name": "AK", "market_value": 200}]  # >= bid_max
    e = MarketEmpire(listings)
    bot = scan_bot(e, balance=10_000, price_row=(100, _utcnow()))
    bot._buynow_retry["AK"] = 10 ** 12
    await bot._scan_market_deal_impl("AK")
    assert e.bought == []
    assert "AK" not in bot._buynow_retry


# --------------------------------------------------------------------------- #
# buy-now resilience (a failing pass must not kill the fallback)
# --------------------------------------------------------------------------- #
async def test_buy_now_bought_even_if_post_buy_refresh_fails():
    e = MarketEmpire([])
    bot = scan_bot(e, balance=10_000, price_row=None)

    async def boom():
        raise CSGOEmpireError("metadata 429", status=429, payload={})
    bot._refresh_user_and_filters = boom
    r = await bot._buy_now(5, "AK", 100)
    assert r is BuyResult.BOUGHT                    # was misreported as FAILED
    assert e.bought == [(5, 100)] and bot._cap.acquired == 1


async def test_scan_market_deal_contains_errors():
    bot = BiddingBot.__new__(BiddingBot)
    bot._scanning = set()

    async def impl(name):
        raise AttributeError("'str' object has no attribute 'get'")
    bot._scan_market_deal_impl = impl
    await bot._scan_market_deal("AK")               # must not raise
    assert bot._scanning == set()                   # in-flight marker released


async def test_buynow_sweeper_survives_failing_pass():
    import bidding_bot._buynow as bn
    bot = BiddingBot.__new__(BiddingBot)
    bot._buynow_watch = {"A": 0, "B": 0}
    scanned = []

    async def scan(name):
        scanned.append(name)
        if name == "A":
            raise RuntimeError("websocket down")
    bot._scan_market_deal = scan
    orig = bn.BUYNOW_SWEEP_INTERVAL
    bn.BUYNOW_SWEEP_INTERVAL = 0.001
    try:
        task = asyncio.ensure_future(bot._buynow_sweeper())
        await asyncio.sleep(0.02)
        bot._buynow_watch["C"] = 0                  # armed after the failure
        await asyncio.sleep(0.02)
        assert not task.done()                      # loop still alive
        assert "C" in scanned
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    finally:
        bn.BUYNOW_SWEEP_INTERVAL = orig


# --------------------------------------------------------------------------- #
# outbid coalescing: an outbid during our own chain must still be answered
# --------------------------------------------------------------------------- #
def auction_bot(*, gate=None):
    """BiddingBot wired for _consider_new_item / _consider_auction_update with a
    scripted _place_bid. ``gate`` (asyncio.Event) holds the FIRST bid in flight."""
    bot = BiddingBot.__new__(BiddingBot)
    bot.empire = BidEmpire([])
    bot.cache = FakeCache((10_000, _utcnow()))
    bot._balance = 1_000_000
    bot._meta = {"user": {"id": 1}}
    bot._my_bids = {}
    bot._bidding_items = set()
    bot._missed_updates = {}
    bot._bg_tasks = set()
    bot._name_backoff = {}
    bot._auctions_lock = asyncio.Lock()
    bot._active_auctions = {}
    bot._auction_info = {}
    bot._last_highest = {}
    bot._track_requested = set()
    bot.bids = []

    async def place(item_id, value, bid_max):
        bot.bids.append((item_id, value))
        if gate is not None and len(bot.bids) == 1:
            await gate.wait()
        bot._my_bids[item_id] = value
        return BidResult.SUCCESS
    bot._place_bid = place

    async def no_refresh(**kw):
        return None
    bot._refresh_active_auctions = no_refresh
    return bot


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def test_outbid_during_own_bid_is_replayed():
    gate = asyncio.Event()
    bot = auction_bot(gate=gate)
    first = asyncio.ensure_future(bot._consider_new_item(
        {"id": 7, "market_name": "AK", "market_value": 1000, "auction_ends_at": 9999999999}))
    await _settle()                                    # our first bid is in flight
    bot._active_auctions[7] = "AK"
    # competitor outbids while our POST is in flight -> coalesced, but kept
    await bot._consider_auction_update(
        {"id": 7, "auction_highest_bid": 1100, "auction_highest_bidder": 2})
    assert len(bot.bids) == 1 and 7 in bot._missed_updates
    gate.set()
    await first
    await _settle()
    assert len(bot.bids) == 2                          # replayed -> we bid again
    assert bot.bids[1][1] > 1100 and bot._bidding_items == set()


async def test_replayed_stale_update_does_not_rebid():
    gate = asyncio.Event()
    bot = auction_bot(gate=gate)
    bot._active_auctions[7] = "AK"
    first = asyncio.ensure_future(bot._consider_auction_update(
        {"id": 7, "auction_highest_bid": 1000, "auction_highest_bidder": 2}))
    await _settle()
    # an update at/below what we are bidding arrives meanwhile (stale)
    await bot._consider_auction_update(
        {"id": 7, "auction_highest_bid": 1000, "auction_highest_bidder": 2})
    gate.set()
    await first
    await _settle()
    assert len(bot.bids) == 1                          # stale guard dropped the replay


async def test_win_releases_marker_before_slow_refresh():
    bot = auction_bot()
    slow = asyncio.Event()

    async def slow_refresh(**kw):
        await slow.wait()                              # GET stuck behind the limiter
    bot._refresh_active_auctions = slow_refresh
    await asyncio.wait_for(bot._consider_new_item(
        {"id": 9, "market_name": "AK", "market_value": 1000, "auction_ends_at": 9999999999}), timeout=1)
    assert bot._bidding_items == set()                 # not held during the GET
    assert bot._active_auctions[9] == "AK"             # remembered for defence
    slow.set()
    await _settle()


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #
async def _run():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and asyncio.iscoroutinefunction(v)]
    for t in tests:
        await t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    asyncio.run(_run())


async def test_place_bid_auction_finished_drops_it():
    e = BidEmpire([("err", 400, "This auction already finished.", None)])
    bot = bid_bot(e, held={11: 90})
    bot._auction_info = {11: {"ends_at": 1, "max": 200}}
    r = await bot._place_bid(11, 100, bid_max=200)
    assert r is BidResult.FINISHED
    assert 11 not in bot._my_bids and 11 not in bot._auction_info
    assert 11 in bot._finished_auctions
    # a late auction_update for it is ignored (no second POST)
    await bot._consider_auction_update({"id": 11, "auction_highest_bid": 120,
                                        "auction_highest_bidder": 999})
    assert e.calls == 1
