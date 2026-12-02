"""Tunables, error-string matchers and result enums for the bidder.

Split out of the old single-file bidding_bot so the strategy mixins can share
one source of truth (`from .constants import *`). Pure data — no behavior.
"""

from enum import Enum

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
# The auction ended (often seconds after it appeared: bought outright or pulled by
# the seller). Terminal — stop the chain and ignore its late auction_updates.
ERR_AUCTION_FINISHED = "auction already finished"


class BidResult(Enum):
    SUCCESS = 1
    FAILED = 0
    NO_BALANCE = 2
    SELLER_CAP = 3
    RATE_LIMITED = 4
    INV_CAPPED = 5   # blocked by the inventory cap (Steam item-limit guard)
    FINISHED = 6     # the auction already ended — nothing left to bid on


class BuyResult(Enum):
    """Outcome of a single buy-now withdraw, so a market sweep can both react
    (cap -> early-stop + re-arm; no-balance -> early-stop, no re-arm) and report
    counts (bought vs ignored)."""
    BOUGHT = 1
    CAPPED = 2
    FAILED = 3
    NO_BALANCE = 4
    INV_CAPPED = 5   # blocked by the inventory cap (Steam item-limit guard)


__all__ = [
    "WS_URL", "WS_PATH", "NAMESPACE",
    "MIN_BALANCE", "PRICE_MAX_ABOVE", "PRICE_MAX_AGE", "PER_PAGE",
    "RECONNECT_DELAY", "INIT_RETRY_DELAY", "MAX_ONE_TRADE_RETRIES",
    "AUCTION_DURATION", "BUYNOW_SCAN_BUFFER", "BUYNOW_SWEEP_INTERVAL",
    "BUYNOW_RETRY_MAX_AGE", "TRADE_SLOT_FREED_STATUSES", "MARKET_SCAN_PER_PAGE",
    "BALANCE_TTL", "AUCTIONS_REFRESH_INTERVAL", "NAME_BACKOFF",
    "ERR_ONE_TRADE", "ERR_NO_BALANCE", "ERR_OUTBID", "ERR_SELLER_CAP",
    "ERR_SELLER_UNAVAILABLE", "ERR_ALREADY_HIGHEST", "ERR_AUCTION_FINISHED",
    "BidResult", "BuyResult",
]
