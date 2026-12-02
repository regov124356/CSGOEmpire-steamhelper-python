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


# --------------------------------------------------------------------------- #
# inventory 429 cool-down + publisher integration
# --------------------------------------------------------------------------- #
class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


async def test_inventory_cooldown_escalates_and_resets():
    from steam_ratelimit import INVENTORY_429_BACKOFF_MIN, INVENTORY_429_BACKOFF_MAX
    clk = _Clock()
    rl = SteamRateLimiter(clock=clk)
    assert rl.inventory_blocked_for() == 0
    assert rl.note_inventory_429() == INVENTORY_429_BACKOFF_MIN
    assert rl.inventory_blocked_for() == INVENTORY_429_BACKOFF_MIN
    clk.t += INVENTORY_429_BACKOFF_MIN
    assert rl.inventory_blocked_for() == 0
    assert rl.note_inventory_429() == INVENTORY_429_BACKOFF_MIN * 2   # repeat -> longer
    for _ in range(10):
        rl.note_inventory_429()
    assert rl._inv_backoff == INVENTORY_429_BACKOFF_MAX               # capped
    rl.note_inventory_ok()
    assert rl._inv_backoff == INVENTORY_429_BACKOFF_MIN


async def test_guard_charges_one_slot_per_request():
    rl = SteamRateLimiter(max_requests=2, window=60.0)
    await rl.guard(STEAM_PRIO_OFFERS, _noop, "x", [], _slots=2)
    waited = False
    try:
        await asyncio.wait_for(rl.guard(STEAM_PRIO_OFFERS, _noop, "y", []), timeout=0.1)
    except asyncio.TimeoutError:
        waited = True
    assert waited                                    # both slots were used up


class _Steam:
    def __init__(self, exc=None):
        self.exc = exc
        self.calls = 0

    def count_cs2_items(self):
        self.calls += 1
        if self.exc:
            raise self.exc
        return 10


class _Empire:
    async def get_active_trades(self):
        return {"data": {"withdrawals": []}}


class _Redis:
    def __init__(self):
        self.sets = []

    async def set(self, k, v):
        self.sets.append((k, v))


async def test_publisher_429_starts_cooldown_then_skips_steam():
    from inventory_cap import InventoryCountPublisher
    from steam_client import SteamInventoryRateLimited
    rl = SteamRateLimiter()
    steam = _Steam(SteamInventoryRateLimited("429"))
    pub = InventoryCountPublisher(steam, _Empire(), _Redis(), steam_rl=rl)
    for _ in range(2):
        try:
            await pub.publish_once()
        except SteamInventoryRateLimited:
            pass
    assert steam.calls == 1                          # second pass never hit Steam
    assert rl.inventory_blocked_for() > 0
    assert pub.redis.sets == []                      # snapshot left to go stale


async def test_publisher_success_resets_escalation():
    from inventory_cap import InventoryCountPublisher
    rl = SteamRateLimiter()
    rl._inv_backoff = 9999
    pub = InventoryCountPublisher(_Steam(), _Empire(), _Redis(), steam_rl=rl)
    await pub.publish_once()
    assert len(pub.redis.sets) == 1 and rl._inv_backoff < 9999


async def _run():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and asyncio.iscoroutinefunction(v)]
    for t in tests:
        await t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    asyncio.run(_run())
