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
the websocket transport and the bidding strategy live here. The strategy is split
into mixins (connection / auctions / bidding / buy-now) composed by BiddingBot;
tunables and error matchers live in .constants.
"""

from .constants import *  # noqa: F401,F403 — re-export tunables/enums
from .constants import __all__ as _const_all
from ._bot import BiddingBot

__all__ = ["BiddingBot", *_const_all]
