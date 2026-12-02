"""Unit tests for AccountWatch + FleetWatcher (Stage 3c) with fakes.
Run: python test_fleet_watcher.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio
import time

from watcher import (AccountWatch, FleetWatcher, LazySteam, HOT_DURATION,
                     HOT_INTERVAL, COLD_INTERVAL)


class FakeBot:
    """Scripted _fetch_withdrawals (one list per call) + a check_once recorder."""

    def __init__(self, script):
        self._script = [list(s) for s in script]
        self.check_calls = 0
        self.last_check_arg = None

    async def _fetch_withdrawals(self):
        return self._script.pop(0) if self._script else []

    async def check_once(self, withdrawals=None):
        self.check_calls += 1
        self.last_check_arg = withdrawals


class FakeEnsureSteam:
    def __init__(self):
        self.calls = 0

    async def __call__(self):
        self.calls += 1


def _watch(script):
    es = FakeEnsureSteam()
    w = AccountWatch("acc", FakeBot(script), es)
    return w, es


async def test_tick_presend_no_steam():
    w, es = _watch([[{"status": 3}, {"status": 4}]])
    await w.tick()
    assert es.calls == 0 and w.bot.check_calls == 0     # no Steam for pre-send
    assert w.outstanding == 2 and w.done is False


async def test_tick_actionable_uses_steam():
    w, es = _watch([[{"status": 3}, {"status": 5}]])
    await w.tick()
    assert es.calls == 1 and w.bot.check_calls == 1     # SENT -> Steam + accept
    assert w.bot.last_check_arg is not None             # pre-fetched list reused
    assert w.outstanding == 2 and w.done is False


async def test_tick_drains_to_done():
    w, es = _watch([[]])                                # nothing outstanding
    await w.tick()
    assert w.outstanding == 0 and w.done is True
    assert es.calls == 0


async def test_active_watch_not_done_when_empty():
    # The ACTIVE bidder starts with 0 outstanding and creates trades as it buys, so an
    # empty tick must NOT mark it done (that would kill acceptance for the whole fill).
    w, es = _watch([[]])
    w.active = True
    await w.tick()
    assert w.outstanding == 0 and w.done is False        # active -> stays alive
    w.active = False
    await w.tick()
    assert w.done is True                                 # released tail -> drains


async def test_next_delay_hot_vs_cold():
    now = 10_000.0
    w, _ = _watch([[]])
    w._nearest = None
    w.left_at = now                                     # just left -> hot
    assert w.next_delay(now) == HOT_INTERVAL
    w.left_at = now - HOT_DURATION - 1                  # long ago -> cold
    assert w.next_delay(now) == COLD_INTERVAL


async def test_active_pins_hot_regardless_of_left_at():
    now = 10_000.0
    w, _ = _watch([[]])
    w._nearest = None
    w.left_at = now - HOT_DURATION - 1                  # would be cold on left_at alone
    w.active = True                                     # but pinned hot while filling
    assert w.next_delay(now) == HOT_INTERVAL
    w.active = False
    assert w.next_delay(now) == COLD_INTERVAL           # released -> cold again


async def test_fleet_drains_and_aggregates():
    fw = FleetWatcher()
    w, _ = _watch([[]])                                 # drains on first tick
    fw.add(w)
    await asyncio.sleep(0.05)                           # let the task run one tick
    assert fw.all_drained() is True
    assert fw.fleet_outstanding() == 0
    await fw.stop()


async def test_fleet_empty_is_drained():
    fw = FleetWatcher()
    assert fw.all_drained() is True                     # no accounts -> drained


async def test_fleet_readd_after_done_replaces_dead_watch():
    fw = FleetWatcher()
    w1, _ = _watch([[]])                                # tail drains on first tick
    fw.add(w1)
    await asyncio.sleep(0.05)
    assert w1.done and fw.is_watching("acc") is False   # old watch finished for good
    w2, _ = _watch([[{"status": 2}]] * 50)              # same account becomes active
    w2.active = True
    fw.add(w2)
    await asyncio.sleep(0.05)
    assert fw.is_watching("acc") is True                # a live watch again
    assert fw.all_drained() is False
    await fw.stop()


async def test_fleet_readd_while_live_is_ignored():
    fw = FleetWatcher()
    w1, _ = _watch([[{"status": 2}]] * 50)
    fw.add(w1)
    await asyncio.sleep(0.02)
    w2, _ = _watch([[]])
    fw.add(w2)                                          # must not start a second watch
    assert fw._watches["acc"] is w1
    await fw.stop()


async def test_wake_cuts_cold_sleep_short():
    # A tail ticks while cold (30-min sleep), then becomes the active bidder: wake()
    # must make it tick again right away instead of after the cold interval.
    w, _ = _watch([[{"status": 11}], [{"status": 11}], [{"status": 11}]])
    w.left_at = time.time() - HOT_DURATION - 1          # cold
    stop = asyncio.Event()
    task = asyncio.ensure_future(w.run(stop))
    await asyncio.sleep(0.02)
    assert w.bot.check_calls == 1                       # first tick, now sleeping 30 min
    w.active = True
    w.wake()
    await asyncio.sleep(0.02)
    assert w.bot.check_calls == 2                       # ticked again immediately
    stop.set()
    await asyncio.wait_for(task, timeout=1)


class FakeSteamClient:
    def __init__(self, steam_id):
        self._id = steam_id

    def get_steam_id(self):
        return self._id


class FactorySpy:
    """Records how many times the login factory runs; returns a scripted client."""

    def __init__(self, steam_id):
        self.calls = 0
        self._client = FakeSteamClient(steam_id)

    def __call__(self, user):
        self.calls += 1
        return self._client


class _BotSlot:
    def __init__(self):
        self.steam = None


async def test_lazysteam_logs_in_once_and_attaches():
    bot = _BotSlot()
    factory = FactorySpy("765611980000001")
    ls = LazySteam({}, bot, "765611980000001", factory=factory)
    await ls()
    await ls()                                          # idempotent: second is a no-op
    assert factory.calls == 1                           # logged in exactly once
    assert bot.steam is factory._client                 # attached to the TradeBot


async def test_lazysteam_pairing_mismatch_raises():
    bot = _BotSlot()
    factory = FactorySpy("765611980000009")             # logs in as the WRONG account
    ls = LazySteam({}, bot, "765611980000001", factory=factory)
    raised = False
    try:
        await ls()
    except RuntimeError as e:
        raised = True
        assert "pairing mismatch" in str(e)
    assert raised is True                                # refused to accept on wrong acc
    assert bot.steam is None                             # never attached


async def _run():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and asyncio.iscoroutinefunction(v)]
    for t in tests:
        await t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    asyncio.run(_run())
