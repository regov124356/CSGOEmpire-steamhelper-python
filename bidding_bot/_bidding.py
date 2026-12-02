"""The bid state machine: place a bid and react to Empire's rejection messages,
escalating up to our valuation."""

import asyncio

from logger import logger as _logger
logger = _logger.prefixed("bidder")

from csgoempire_client import CSGOEmpireError
from .constants import *  # noqa: F401,F403 — shared tunables


class BiddingMixin:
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
                    # Last rejection text, surfaced on the dashboard feed.
                    self._last_bid_error = message or str(err)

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

                    if ERR_AUCTION_FINISHED in message.lower():
                        # Ended under us (bought outright / pulled). Not an error;
                        # forget it so queued or late updates don't re-bid it.
                        logger.info(f"[bid] {item_id} auction already finished — "
                                    f"dropping it")
                        self._mark_auction_finished(item_id)
                        return BidResult.FINISHED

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
