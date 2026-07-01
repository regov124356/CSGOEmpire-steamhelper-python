"""
In-memory, write-through cache of Empire max-prices.

PriceService (writer) and BiddingBot (reader) run as two tasks in the same event
loop (see main.py). The bidder consults a price on every auction websocket event,
which is the latency-sensitive hot path; serving that from memory removes a SQL
round-trip per event. PriceService keeps writing item_prices in the DB for
persistence across restarts and as the source of truth — this cache is a
read-through mirror, warmed from the DB at startup.

A cache entry is exactly what DB.get_item_price returns: ``(price_empire,
price_updated_at)`` with price_updated_at a naive-UTC datetime. Freshness is the
reader's concern (see BiddingBot.PRICE_MAX_AGE), so the cache never expires
entries itself; it just hands back the last value and timestamp it was given.

No locking: all access happens on the single asyncio loop and the get/set bodies
never await, so they can't interleave.
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable, Iterable, Optional


class PriceCache:
    def __init__(self) -> None:
        self._prices: dict[str, tuple[int, datetime]] = {}
        # Optional sync callback fired on every fresh set() (not on warm()), used
        # by the bidder to react to a freshly-priced skin. Kept sync so it can't
        # block the writer; the listener schedules its own async work.
        self._on_set: Optional[Callable[[str, int, datetime], None]] = None

    def set_listener(self, callback: Callable[[str, int, datetime], None]) -> None:
        """Register a listener invoked after each fresh set(). At most one; the
        bidder uses it to scan the market for a freshly-priced skin."""
        self._on_set = callback

    def get(self, market_name: str) -> Optional[tuple[int, datetime]]:
        """Latest ``(price_empire, price_updated_at)`` for an item, or None if we
        have never cached a price for it."""
        return self._prices.get(market_name)

    def set(self, market_name: str, price_empire: int,
            updated_at: datetime) -> None:
        """Record a freshly refreshed price. Called by PriceService right after it
        persists the same value to the DB (write-through)."""
        self._prices[market_name] = (price_empire, updated_at)
        if self._on_set is not None:
            self._on_set(market_name, price_empire, updated_at)

    def warm(self, rows: Iterable[tuple[str, int, datetime]]) -> None:
        """Seed the cache from the DB at startup so the bidder isn't blind to
        already-priced items until PriceService completes its first pass."""
        for market_name, price_empire, updated_at in rows:
            if price_empire is None or updated_at is None:
                continue
            self._prices[market_name] = (int(price_empire), updated_at)
