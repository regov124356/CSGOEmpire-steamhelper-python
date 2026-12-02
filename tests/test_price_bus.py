"""Unit tests for PriceSubscriber supervision (price_bus.listen/run) with a fake pub/sub.
Run: python test_price_bus.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio
import json

import price_bus
from price_bus import PriceSubscriber
from price_cache import PriceCache


def _msg(name, price):
    return json.dumps({"market_name": name, "price_empire": price,
                       "updated_at": "2026-12-02T10:00:00"}).encode()


class FakePubSub:
    """get_message replays a script: a dict (message), None (idle), or an Exception
    (raised). Exhausted script -> idle forever."""

    def __init__(self, script):
        self.script = list(script)
        self.pings = 0
        self.closed = False

    async def subscribe(self, channel):
        pass

    async def get_message(self, timeout=None):
        await asyncio.sleep(0)
        if not self.script:
            await asyncio.sleep(min(timeout or 0, 0.001))
            return None
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    async def ping(self):
        self.pings += 1

    async def aclose(self):
        self.closed = True


class FakeRedis:
    def __init__(self, pubsubs, snapshot):
        self._pubsubs = list(pubsubs)
        self.snapshot = snapshot
        self.seeds = 0

    def pubsub(self):
        return self._pubsubs.pop(0)

    async def hgetall(self, key):
        self.seeds += 1
        return dict(self.snapshot)


def _sub(pubsubs, snapshot=None):
    cache = PriceCache()
    s = PriceSubscriber.__new__(PriceSubscriber)
    s._cache = cache
    s._redis = FakeRedis(pubsubs, snapshot or {})
    s._pubsub = None
    s.count = 0
    return s, cache


class _Tunables:
    """Shrink the liveness timings so the tests run in milliseconds."""
    def __init__(self, **kw):
        self.kw = kw

    def __enter__(self):
        self.orig = {k: getattr(price_bus, k) for k in self.kw}
        for k, v in self.kw.items():
            setattr(price_bus, k, v)

    def __exit__(self, *exc):
        for k, v in self.orig.items():
            setattr(price_bus, k, v)


async def test_listen_applies_messages():
    ps = FakePubSub([{"type": "subscribe", "data": 1},
                     {"type": "message", "data": _msg("AK", 500)},
                     ConnectionError("gone")])
    s, cache = _sub([ps])
    await s.start()
    try:
        await s.listen()
    except ConnectionError:
        pass
    assert cache.get("AK")[0] == 500


async def test_listen_pings_then_declares_silent_link_dead():
    ps = FakePubSub([])                              # never delivers anything
    s, _ = _sub([ps])
    await s.start()
    with _Tunables(SUB_POLL_TIMEOUT=0.001, SUB_PING_EVERY=0.01, SUB_DEAD_AFTER=0.05):
        raised = False
        try:
            await asyncio.wait_for(s.listen(), timeout=2)
        except ConnectionError:
            raised = True
    assert raised and ps.pings >= 1                  # pinged, then gave up on it


async def test_run_reconnects_and_reseeds_after_failure():
    first = FakePubSub([ConnectionError("redis restarted")])
    second = FakePubSub([{"type": "message", "data": _msg("M4", 900)}])
    s, cache = _sub([first, second], snapshot={"AWP": _msg("AWP", 700)})
    await s.start()
    with _Tunables(SUB_BACKOFF_MIN=0.001, SUB_DEAD_AFTER=60.0):
        task = asyncio.ensure_future(s.run())
        await asyncio.sleep(0.05)
        assert not task.done()                       # still supervising
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert first.closed                              # old link dropped
    assert s._redis.seeds == 2                       # re-seeded on reconnect
    assert cache.get("AWP")[0] == 700 and cache.get("M4")[0] == 900


async def _run():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and asyncio.iscoroutinefunction(v)]
    for t in tests:
        await t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    asyncio.run(_run())
