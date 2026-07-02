"""
Cross-process global rate limiter for the CSGOEmpire account, backed by Redis.

The main (TradeBot) and isolated bidder processes share ONE Empire key, so their
combined request rate must respect one account-wide limit. Each process's client
uses a SharedRateLimiter for the GLOBAL bucket: a Redis sliding-window log keyed on
the Redis server clock (so both processes agree on "now"), plus an account-wide hard
block set on a 429 (a 429 in either process pauses both). Per-endpoint limits stay
local (each is single-consumer).

Priority ordering is kept per-process by a local dispatcher (money > bid > poll >
warm); the Redis slot is the final account-cap gate (cross-process = FIFO at Redis).

On any Redis error the limiter falls back to a local _RateLimiter (passed in), so a
Redis hiccup degrades to per-process limiting instead of crashing or storming.

block_for()/blocked_remaining() keep the local _RateLimiter's SYNC signatures (the
client calls them without await): they use a fast LOCAL mirror of the block, while
acquire() (async) reads the authoritative Redis block and refreshes the mirror — so
a block set by the OTHER process is seen on this process's next acquire.
"""

import asyncio
import heapq
import time
import uuid
from typing import Optional

try:
    from redis.exceptions import RedisError
except Exception:  # pragma: no cover - redis is always installed
    class RedisError(Exception):
        ...

from logger import logger

PRIORITY_NORMAL = 2  # mirrors csgoempire_client's default; inlined to avoid a cycle
_REDIS_RETRY_AFTER = 5.0  # after a Redis error, use the local fallback for this long


def make_redis(host: str, port: int):
    """Redis handle tuned for the shared limiter: fast-fail so a down Redis
    degrades to the local fallback in ~0.5s instead of stalling the bid hot path
    on redis-py's default connect retry/backoff (~10s per attempt). Both processes
    build their own handle (a live connection can't cross the spawn boundary)."""
    import redis.asyncio as aioredis
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff
    return aioredis.Redis(host=host, port=port,
                          socket_connect_timeout=0.5, socket_timeout=0.5,
                          retry=Retry(NoBackoff(), 0))


class RateLimitBlocked(Exception):
    """A fail-fast acquirer hit a hard block; it bails instead of queueing."""

    def __init__(self, retry_after: float):
        super().__init__(f"rate-limit hard block, ~{retry_after:.0f}s remaining")
        self.retry_after = retry_after


# Atomically take a sliding-window slot using the Redis server clock.
# KEYS[1]=zset  ARGV[1]=window_ms  ARGV[2]=max  ARGV[3]=member(uuid)
# -> -1 if acquired, else ms until the oldest entry leaves the window.
_LUA_ACQUIRE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local win = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now - win)
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[2]) then
    redis.call('ZADD', KEYS[1], now, ARGV[3])
    redis.call('PEXPIRE', KEYS[1], win)
    return -1
end
local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
return math.max(1, tonumber(oldest[2]) + win - now)
"""

# blocked_until = max(existing, now + ms).  KEYS[1]=blockkey  ARGV[1]=ms  -> until_ms
_LUA_BLOCK = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local until_ms = now + tonumber(ARGV[1])
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
if until_ms > cur then
    redis.call('SET', KEYS[1], until_ms)
    redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return until_ms
"""

# ms remaining on the block (0 if none).  KEYS[1]=blockkey
_LUA_BLOCKED_REMAINING = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
if cur > now then return cur - now end
return 0
"""


class SharedRateLimiter:
    """Redis-backed global limiter with a local _RateLimiter fallback."""

    def __init__(self, redis, key_prefix: str, max_requests: int, window: float,
                 *, fallback):
        self._redis = redis
        self._zkey = f"{key_prefix}:global"
        self._blockkey = f"{key_prefix}:blocked_until"
        self.max_requests = max_requests
        self._window_ms = int(window * 1000)
        self._fallback = fallback  # local _RateLimiter (duck-typed)
        self._redis_down_until = 0.0  # monotonic; use fallback until then
        self._local_blocked_until = 0.0  # monotonic mirror for sync block queries
        self._waiters: list = []          # heap of (priority, seq, future)
        self._seq = 0
        self._dispatcher: Optional[asyncio.Task] = None
        self._bg: set = set()             # strong refs to fire-and-forget tasks

    # ------------------------------------------------------------------ #
    # redis health
    # ------------------------------------------------------------------ #
    def _redis_usable(self) -> bool:
        return time.monotonic() >= self._redis_down_until

    def _mark_down(self, err) -> None:
        if self._redis_usable():  # log only on the transition into the down state
            logger.error(f"[ratelimit] shared limiter Redis error — using local "
                         f"fallback for {_REDIS_RETRY_AFTER:.0f}s: {err}")
        self._redis_down_until = time.monotonic() + _REDIS_RETRY_AFTER

    def _spawn(self, coro) -> None:
        t = asyncio.ensure_future(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)

    # ------------------------------------------------------------------ #
    # interface mirroring _RateLimiter (block_for / blocked_remaining are SYNC)
    # ------------------------------------------------------------------ #
    def block_for(self, seconds: float) -> None:
        """Hard-pause. Updates the local mirror immediately (so THIS process sees it
        at once) and propagates to Redis in the background (so the OTHER process sees
        it on its next acquire)."""
        self._local_blocked_until = max(self._local_blocked_until,
                                        time.monotonic() + seconds)
        self._fallback.block_for(seconds)  # keep fallback in sync for redis-down mode
        if self._redis_usable():
            self._spawn(self._redis_block(seconds))
        self._ensure_dispatcher()

    def blocked_remaining(self) -> float:
        """Seconds left on the (local mirror of the) block; 0 if none."""
        return max(0.0, self._local_blocked_until - time.monotonic())

    async def acquire(self, priority: int = PRIORITY_NORMAL, *,
                      fail_fast: bool = False) -> None:
        if not self._redis_usable():
            return await self._fallback.acquire(priority, fail_fast=fail_fast)
        if fail_fast:
            # THIS process's own block_for is mirrored locally and set instantly
            # (Redis propagation is fire-and-forget); check it first so a just-set
            # local block bails without waiting on the async Redis round-trip.
            local_rem = self.blocked_remaining()
            if local_rem > 0:
                raise RateLimitBlocked(local_rem)
            try:
                rem_ms = await self._eval(_LUA_BLOCKED_REMAINING, self._blockkey)
            except RedisError as e:
                self._mark_down(e)
                return await self._fallback.acquire(priority, fail_fast=fail_fast)
            if rem_ms and rem_ms > 0:
                self._local_blocked_until = max(
                    self._local_blocked_until, time.monotonic() + rem_ms / 1000)
                raise RateLimitBlocked(rem_ms / 1000)
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (priority, self._seq, fut))
        self._seq += 1
        self._ensure_dispatcher()
        await fut

    # ------------------------------------------------------------------ #
    # dispatcher (priority order; Redis slot is the account-cap gate)
    # ------------------------------------------------------------------ #
    def _ensure_dispatcher(self) -> None:
        if self._dispatcher is None or self._dispatcher.done():
            self._dispatcher = asyncio.ensure_future(self._dispatch())

    async def _dispatch(self) -> None:
        while self._waiters:
            try:
                if not self._redis_usable():
                    await self._drain_one_via_fallback()
                    continue
                rem_ms = await self._eval(_LUA_BLOCKED_REMAINING, self._blockkey)
                if rem_ms and rem_ms > 0:
                    self._local_blocked_until = max(
                        self._local_blocked_until, time.monotonic() + rem_ms / 1000)
                    await asyncio.sleep(rem_ms / 1000)
                    continue
                wait_ms = await self._eval(_LUA_ACQUIRE, self._zkey, self._window_ms,
                                           self.max_requests, uuid.uuid4().hex)
                if wait_ms is not None and int(wait_ms) < 0:
                    _, _, fut = heapq.heappop(self._waiters)
                    if not fut.done():
                        fut.set_result(None)
                else:
                    await asyncio.sleep(int(wait_ms) / 1000)
            except asyncio.CancelledError:
                raise
            except RedisError as e:
                self._mark_down(e)  # loop again -> fallback branch
            except Exception:
                logger.exception("[ratelimit] shared dispatcher error — continuing")

    async def _drain_one_via_fallback(self) -> None:
        """Resolve the top waiter through the local limiter (Redis is down)."""
        priority, _, fut = heapq.heappop(self._waiters)
        if fut.done():
            return
        try:
            await self._fallback.acquire(priority)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # never strand the waiter; worst case it proceeds unthrottled
        if not fut.done():
            fut.set_result(None)

    # ------------------------------------------------------------------ #
    # redis helpers
    # ------------------------------------------------------------------ #
    async def _eval(self, script: str, key: str, *args):
        return await self._redis.eval(script, 1, key, *args)

    async def _redis_block(self, seconds: float) -> None:
        try:
            await self._eval(_LUA_BLOCK, self._blockkey, int(seconds * 1000))
        except RedisError as e:
            self._mark_down(e)
        except Exception:
            logger.exception("[ratelimit] shared block_for propagate failed")
