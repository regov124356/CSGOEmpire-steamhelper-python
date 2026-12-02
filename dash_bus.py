"""Fire-and-forget event/state publishing for the dashboard.

Producers (bidder, main process) call ``emit()`` / ``set_state()`` synchronously:
they only enqueue, never await, so the bidding hot path is unaffected. A background
``run()`` task drains the queue to Redis:

  PUBLISH dash:events <json>        live stream for connected dashboards
  LPUSH   dash:feed   <json>        history (trimmed) for a dashboard that opens later
  SET     dash:state:<name> <json>  latest snapshot (fleet, bidder:<acct>, ...)

If Redis is down events are dropped (the queue is bounded) — the dashboard is an
observer and must never back-pressure trading.
"""

import asyncio
import json
import time

EVENTS_CHANNEL = "dash:events"
FEED_KEY = "dash:feed"
FEED_MAX = 2000
STATE_PREFIX = "dash:state:"
STATE_TTL = 120          # a producer that stops publishing ages out


class DashBus:
    def __init__(self, redis=None, *, source: str = "", account: str = "",
                 max_queue: int = 5000):
        self.redis = redis
        self.source = source
        self.account = account
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=max_queue)
        self.dropped = 0

    def emit(self, kind: str, **data) -> None:
        if self.redis is None:
            return
        event = {"ts": time.time(), "kind": kind, "source": self.source,
                 "account": self.account, **data}
        self._put(("event", event))

    def request_track(self, market_name: str) -> None:
        """Ask the main process (PriceService) to start pricing this name."""
        if self.redis is None:
            return
        self._put(("track", market_name))

    def set_state(self, name: str, obj) -> None:
        if self.redis is None:
            return
        self._put(("state", (name, obj)))

    def _put(self, item) -> None:
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            self.dropped += 1

    async def run(self) -> None:
        while True:
            kind, payload = await self._queue.get()
            try:
                if kind == "event":
                    raw = json.dumps(payload, default=str)
                    async with self.redis.pipeline(transaction=False) as pipe:
                        pipe.publish(EVENTS_CHANNEL, raw)
                        pipe.lpush(FEED_KEY, raw)
                        pipe.ltrim(FEED_KEY, 0, FEED_MAX - 1)
                        await pipe.execute()
                elif kind == "track":
                    from dash_settings import TRACK_REQUESTS_KEY
                    await self.redis.sadd(TRACK_REQUESTS_KEY, payload)
                else:
                    name, obj = payload
                    await self.redis.set(STATE_PREFIX + name,
                                         json.dumps(obj, default=str), ex=STATE_TTL)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.dropped += 1
