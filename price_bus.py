"""
Redis price bus between the pricing producer and the (future) isolated bidder.

PriceService runs in the main process and owns the price math + DB persistence.
Once the bidder moves to its own process (see PLAN_bidder_isolation.md) it can no
longer share an in-memory PriceCache, so prices cross the process boundary via a
local Redis instance instead.

Two structures, both carrying the same JSON message shape:
  hash  ``prices``          field = market_name, value = message  (full snapshot)
  chan  ``prices:updates``  payload = message                     (live deltas)

Message (JSON):
  {"market_name": str, "price_empire": int, "updated_at": <naive-UTC ISO>}

``updated_at`` is naive UTC (matching the DB's SYSUTCDATETIME and the bidder's
freshness clock) so PRICE_MAX_AGE staleness checks work unchanged.

Phase 0 ships only the publisher; the subscriber lands with the bidder process.
"""

import json
from datetime import datetime
from typing import Any, Optional

import redis.asyncio as aioredis

from logger import logger
from price_cache import PriceCache

PRICES_HASH = "prices"
PRICES_CHANNEL = "prices:updates"


def _message(market_name: str, price_empire: int, updated_at: datetime) -> str:
    return json.dumps({
        "market_name": market_name,
        "price_empire": int(price_empire),
        "updated_at": updated_at.isoformat(),
    })


class PricePublisher:
    """Mirrors each refreshed price into Redis. Best-effort: the DB stays the
    source of truth, so a Redis hiccup is logged and swallowed, never breaking the
    pricing loop."""

    def __init__(self, host: str = "127.0.0.1", port: int = 6379) -> None:
        self._redis = aioredis.Redis(host=host, port=port)

    async def publish(self, market_name: str, price_empire: int,
                      updated_at: datetime) -> None:
        msg = _message(market_name, price_empire, updated_at)
        try:
            # Snapshot (hash) and delta (channel) in one round-trip; the snapshot
            # lets a freshly-started bidder HGETALL the current prices, the channel
            # keeps it live afterwards.
            async with self._redis.pipeline(transaction=False) as pipe:
                pipe.hset(PRICES_HASH, market_name, msg)
                pipe.publish(PRICES_CHANNEL, msg)
                await pipe.execute()
        except Exception as e:
            logger.error(f"[pricebus] publish failed for {market_name}: {e}")

    async def close(self) -> None:
        try:
            await self._redis.aclose()
        except Exception:
            pass


class PriceSubscriber:
    """Feeds a local PriceCache from Redis in the bidder process: seeds the full
    snapshot once, then applies live deltas. Mirrors what the in-process
    PriceService.set used to do, but across the process boundary."""

    def __init__(self, cache: PriceCache, host: str = "127.0.0.1",
                 port: int = 6379) -> None:
        self._cache = cache
        self._redis = aioredis.Redis(host=host, port=port)
        self._pubsub: Any = None
        self.count = 0

    async def start(self) -> None:
        """Subscribe, then seed from the snapshot hash. Subscribe FIRST so any
        update published while we seed is buffered (and applied by listen()),
        never lost. Returns once the cache is seeded; call listen() afterwards."""
        self._pubsub = self._redis.pubsub()
        await self._pubsub.subscribe(PRICES_CHANNEL)
        snap = await self._redis.hgetall(PRICES_HASH)
        # Seed the bulk snapshot via warm() (NOT set()) so it does NOT fire the
        # cache's on-set listener — otherwise the bidder would kick off a market
        # scan for every seeded skin at once. Live deltas in listen() use set()
        # (triggering), which is the intended one-scan-per-fresh-price behaviour.
        rows = [r for r in (self._parse(raw) for raw in snap.values()) if r]
        self._cache.warm(rows)
        self.count = len(rows)

    async def listen(self) -> None:
        """Apply live price deltas until cancelled."""
        async for msg in self._pubsub.listen():
            if msg.get("type") == "message":
                self._apply(msg["data"])

    def _apply(self, raw: bytes) -> None:
        parsed = self._parse(raw)
        if parsed is not None:
            self._cache.set(*parsed)

    @staticmethod
    def _parse(raw: bytes):
        """Decode a bus message to ``(market_name, price_empire, updated_at)``, or
        None if it's malformed."""
        try:
            m = json.loads(raw)
            return (m["market_name"], int(m["price_empire"]),
                    datetime.fromisoformat(m["updated_at"]))
        except Exception as e:
            logger.error(f"[pricebus] bad message dropped: {e}")
            return None

    async def close(self) -> None:
        try:
            if self._pubsub is not None:
                await self._pubsub.aclose()
            await self._redis.aclose()
        except Exception:
            pass
