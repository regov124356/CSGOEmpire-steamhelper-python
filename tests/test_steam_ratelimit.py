"""Tests for the process-local Steam IP guardrail. Run: python test_steam_ratelimit.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio
import time

from steam_ratelimit import (SteamRateLimiter, STEAM_PRIO_ACCEPT,
                             STEAM_PRIO_INVENTORY, STEAM_PRIO_OFFERS)


def _noop(tag, order):
    order.append(tag)
    return tag


async def test_returns_value():
    rl = SteamRateLimiter(max_requests=5, window=1.0)
    out = await rl.guard(STEAM_PRIO_OFFERS, _noop, "x", [])
    assert out == "x"


async def test_under_budget_immediate():
    rl = SteamRateLimiter(max_requests=5, window=1.0)
    t0 = time.monotonic()
    await asyncio.gather(*(rl.guard(STEAM_PRIO_OFFERS, _noop, i, []) for i in range(3)))
    dt = time.monotonic() - t0
    assert dt < 0.2, f"under-budget should be immediate, got {dt:.2f}s"


async def test_burst_paced():
    # 4 calls with a 2-per-0.5s budget must span at least one window.
    rl = SteamRateLimiter(max_requests=2, window=0.5)
    t0 = time.monotonic()
    await asyncio.gather(*(rl.guard(STEAM_PRIO_OFFERS, _noop, i, []) for i in range(4)))
    dt = time.monotonic() - t0
    assert dt >= 0.5, f"burst over budget should be paced >= window, got {dt:.2f}s"


async def test_priority_accept_before_inventory():
    rl = SteamRateLimiter(max_requests=1, window=0.3)
    order: list = []
    await rl.guard(STEAM_PRIO_OFFERS, _noop, "fill", order)   # saturate the single slot
    # Enqueue inventory (low prio) FIRST, then accept (high prio), both while blocked.
    inv = asyncio.ensure_future(rl.guard(STEAM_PRIO_INVENTORY, _noop, "inv", order))
    await asyncio.sleep(0.02)
    acc = asyncio.ensure_future(rl.guard(STEAM_PRIO_ACCEPT, _noop, "acc", order))
    await asyncio.gather(inv, acc)
    # Despite inv queueing first, accept's higher priority is served first.
    assert order == ["fill", "acc", "inv"], f"priority order wrong: {order}"


async def _run():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and asyncio.iscoroutinefunction(v)]
    for t in tests:
        await t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    asyncio.run(_run())
