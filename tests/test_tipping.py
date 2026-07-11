"""Unit tests for tipping.py with fake Empire clients (no network, no real coins).
Run: python test_tipping.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio

from tipping import tip_amount_and_confirm, tip_full_balance, MIN_TIP_COINCENTS

FAST = dict(retries=3, retry_delay=0.01, initial_delay=0.0,
            poll_interval=0.02, poll_timeout=0.3)


class FakeEmpire:
    """A fake account in a shared 'world' dict (user_id -> FakeEmpire). tip() moves
    coincents between them, optionally failing the first ``fail_times`` calls, or
    ``swallow``ing (debit sender, never credit receiver) to simulate a lost tip."""

    def __init__(self, user_id, balance, world, *, fail_times=0, swallow=False):
        self.user_id = user_id
        self._bal = balance
        self.world = world
        self.fail_times = fail_times
        self.swallow = swallow
        self.tip_calls = 0
        world[user_id] = self

    async def get_metadata(self):
        return {"user": {"id": self.user_id, "balance": self._bal}}

    async def tip(self, amount, *, user_id=None, steam_id=None):
        self.tip_calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("simulated tip failure")
        self._bal -= amount
        if not self.swallow:
            self.world[user_id]._bal += amount


async def test_full_balance_success():
    w = {}
    a = FakeEmpire(1, 1000, w)
    b = FakeEmpire(2, 0, w)
    r = await tip_full_balance(a, b, 2, **FAST)
    assert r.ok and not r.skipped
    assert r.amount == 1000
    assert b._bal == 1000 and a._bal == 0
    assert r.receiver_after == 1000


async def test_dust_is_skipped():
    w = {}
    a = FakeEmpire(1, MIN_TIP_COINCENTS - 1, w)   # 99 coincents < 1 coin
    b = FakeEmpire(2, 0, w)
    r = await tip_full_balance(a, b, 2, **FAST)
    assert r.ok and r.skipped
    assert a.tip_calls == 0            # never attempted
    assert b._bal == 0


async def test_retry_then_success():
    w = {}
    a = FakeEmpire(1, 500, w, fail_times=2)   # fails twice, succeeds on 3rd
    b = FakeEmpire(2, 0, w)
    r = await tip_amount_and_confirm(a, b, 2, 500, **FAST)
    assert r.ok
    assert a.tip_calls == 3
    assert b._bal == 500


async def test_all_retries_fail():
    w = {}
    a = FakeEmpire(1, 500, w, fail_times=99)
    b = FakeEmpire(2, 0, w)
    r = await tip_amount_and_confirm(a, b, 2, 500, **FAST)
    assert not r.ok
    assert "failed" in r.reason
    assert b._bal == 0 and a._bal == 500      # nothing moved


async def test_tip_sent_but_not_confirmed():
    w = {}
    a = FakeEmpire(1, 500, w, swallow=True)   # debits sender, never credits receiver
    b = FakeEmpire(2, 0, w)
    r = await tip_amount_and_confirm(a, b, 2, 500, **FAST)
    assert not r.ok
    assert "not confirmed" in r.reason


async def _run():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and asyncio.iscoroutinefunction(v)]
    for t in tests:
        await t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    asyncio.run(_run())
