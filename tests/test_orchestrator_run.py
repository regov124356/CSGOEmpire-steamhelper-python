"""Unit tests for the Orchestrator driver (Stage 4b) with fakes.
Run: python test_orchestrator_run.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio
import json
import time

from orchestrator import Orchestrator, AccountHandle, MIN_POOL_COINCENTS


class FakeTip:
    def __init__(self, ok=True, skipped=False, amount=0, reason=""):
        self.ok = ok
        self.skipped = skipped
        self.amount = amount
        self.reason = reason


class FakeWorld:
    """A fake fleet: holds balances, moves them on tip, records fill start/stop, and
    reports an account as capped as soon as its bidder starts (so it rotates at once)."""

    def __init__(self, balances):
        self.balances = dict(balances)
        self.tips = []          # (sender, receiver, amount)
        self.balance_reads = []  # live balance_of() calls (should be avoided at startup)
        self.started = []
        self.stopped = []
        self.watched = []
        self.activated = []     # accounts pinned hot while actively filling
        self.deactivated = []   # accounts released (rotated off)
        self.capped = set()

    # ports --------------------------------------------------------------
    async def tipper(self, sender, receiver):
        amt = self.balances.get(sender.account_id, 0)
        if amt < MIN_POOL_COINCENTS:
            return FakeTip(ok=True, skipped=True, amount=amt)
        self.balances[receiver.account_id] = self.balances.get(receiver.account_id, 0) + amt
        self.balances[sender.account_id] = 0
        self.tips.append((sender.account_id, receiver.account_id, amt))
        return FakeTip(ok=True, amount=amt)

    async def balance_of(self, h):
        self.balance_reads.append(h.account_id)
        return self.balances.get(h.account_id, 0)

    async def cap_source(self, h):
        stopped = h.account_id in self.capped
        used = 951 if stopped else 10
        return json.dumps({"used": used, "stopped": stopped, "ts": time.time()})

    def add_watch(self, h, hot):
        self.watched.append((h.account_id, hot))

    def activate_watch(self, h):
        self.activated.append(h.account_id)

    def deactivate_watch(self, h):
        self.deactivated.append(h.account_id)

    # filler port --------------------------------------------------------
    async def start(self, h):
        self.started.append(h.account_id)
        self.capped.add(h.account_id)      # once filling, report capped -> rotate

    async def stop(self, h):
        self.stopped.append(h.account_id)
        self.capped.discard(h.account_id)


class NoCapWorld(FakeWorld):
    async def start(self, h):
        self.started.append(h.account_id)   # never caps -> only an external stop ends it

    async def stop(self, h):
        self.stopped.append(h.account_id)


class FakeFleet:
    def __init__(self, outstanding=0):
        self._out = outstanding
        self.stopped = False
        self.drained = False

    def fleet_outstanding(self):
        return self._out

    async def wait_drained(self, poll=5.0):
        self.drained = True

    async def stop(self):
        self.stopped = True


def _orch(handles, world, fleet, **kw):
    return Orchestrator(handles, fleet, tipper=world.tipper,
                        balance_of=world.balance_of, filler=world,
                        cap_source=world.cap_source, add_watch=world.add_watch,
                        activate_watch=world.activate_watch,
                        deactivate_watch=world.deactivate_watch,
                        sustain=0.0, poll_interval=0.001, **kw)


async def test_fill_single_caps_and_drains():
    world = FakeWorld({"a": 50_000})
    fleet = FakeFleet()
    h = AccountHandle("a", empire_user_id=1, free_space=800, balance=50_000)
    await _orch([h], world, fleet).run()
    assert world.started == ["a"] and world.stopped == ["a"]
    assert ("a", True) in world.watched          # active account watched, hot
    assert fleet.drained and fleet.stopped       # drained then torn down


async def test_rotates_pool_across_accounts():
    world = FakeWorld({"a": 50_000})             # whole pool starts on a
    fleet = FakeFleet()
    ha = AccountHandle("a", 1, free_space=800, balance=50_000)
    hb = AccountHandle("b", 2, free_space=500, balance=0)
    await _orch([ha, hb], world, fleet).run()
    assert world.started == ["a", "b"]           # filled a then b
    assert world.tips == [("a", "b", 50_000)]     # pool forwarded a -> b on rotation
    assert world.balances["a"] == 0 and world.balances["b"] == 50_000  # pool moved onto b
    assert {w[0] for w in world.watched} == {"a", "b"}   # both active accounts watched hot
    assert all(hot for _, hot in world.watched)


async def test_stop_before_fill_halts_but_drains():
    world = FakeWorld({"a": 50_000})
    fleet = FakeFleet()
    stop = asyncio.Event(); stop.set()
    h = AccountHandle("a", 1, free_space=800, balance=50_000)
    await _orch([h], world, fleet, stop=stop).run()
    assert world.started == []                   # never started filling
    assert fleet.drained and fleet.stopped        # still drains outstanding trades


async def test_external_stop_during_fill():
    world = NoCapWorld({"a": 50_000})            # would fill forever without a stop
    fleet = FakeFleet()
    stop = asyncio.Event()
    h = AccountHandle("a", 1, free_space=800, balance=50_000)
    orch = _orch([h], world, fleet, stop=stop)
    task = asyncio.ensure_future(orch.run())
    await asyncio.sleep(0.02)                     # let it start filling
    stop.set()
    await asyncio.wait_for(task, timeout=1.0)
    assert world.started == ["a"] and world.stopped == ["a"]  # started then stopped
    assert fleet.drained


async def test_dust_pool_skips_fill():
    world = FakeWorld({"a": 50})                 # < 1 coin after consolidation
    fleet = FakeFleet()
    h = AccountHandle("a", 1, free_space=800, balance=50)
    await _orch([h], world, fleet).run()
    assert world.started == []                   # never fills a broke account
    assert fleet.drained


async def test_seeds_watch_for_outstanding_tail():
    world = FakeWorld({"a": 50_000})
    fleet = FakeFleet()
    ha = AccountHandle("a", 1, free_space=800, balance=50_000)
    # b is FULL (free 0 -> not in plan) but has an outstanding buy-now tail to accept
    hb = AccountHandle("b", 2, free_space=0, outstanding=3, balance=0)
    await _orch([ha, hb], world, fleet).run()
    assert ("b", False) in world.watched         # tail seeded COLD despite never filling b
    assert ("a", True) in world.watched          # a filled -> watched hot
    assert world.started == ["a"]                # only a is fillable


async def test_first_fill_uses_census_no_live_balance_read():
    # Pool already on the most-free account: the first fill must NOT read live balance
    # (census is fresh) — that avoids a startup /metadata/socket 429 that stalls the bidder.
    world = FakeWorld({"a": 50_000})
    fleet = FakeFleet()
    h = AccountHandle("a", 1, free_space=800, balance=50_000)
    await _orch([h], world, fleet).run()
    assert world.started == ["a"]
    assert world.balance_reads == []             # census balance used, no metadata hit


async def test_active_account_pinned_hot_then_released():
    # The active fill account ALSO has outstanding trades -> seeded COLD by _seed_watches,
    # then pinned HOT while it fills, and released (33-min tail) when it rotates off.
    world = FakeWorld({"a": 50_000})
    fleet = FakeFleet()
    ha = AccountHandle("a", 1, free_space=800, outstanding=3, balance=50_000)
    await _orch([ha], world, fleet).run()
    assert ("a", False) in world.watched         # seeded cold as a tail first
    assert world.activated == ["a"]              # pinned hot while filling
    assert world.deactivated == ["a"]            # released on stop/rotate
    assert world.started == ["a"]


async def test_no_fillable_still_drains():
    world = FakeWorld({})
    fleet = FakeFleet()
    hb = AccountHandle("b", 2, free_space=0, outstanding=2, balance=0)
    await _orch([hb], world, fleet).run()
    assert world.started == []
    assert ("b", False) in world.watched and fleet.drained


class LiveTrackingFleet(FakeFleet):
    """FakeFleet that knows which accounts still have a live watch."""

    def __init__(self, live=()):
        super().__init__()
        self.live = set(live)

    def is_watching(self, account_id):
        return account_id in self.live


async def test_drained_tail_rewatched_when_it_becomes_active():
    # b is a census tail (seeded cold), whose watch later finished (not live) by the
    # time the pool rotates onto it -> it must get a FRESH watch, not run unwatched.
    world = FakeWorld({"a": 50_000})
    fleet = LiveTrackingFleet(live=())                  # every seeded watch has died
    ha = AccountHandle("a", 1, free_space=800, balance=50_000)
    hb = AccountHandle("b", 2, free_space=500, balance=0, outstanding=3)
    await _orch([ha, hb], world, fleet).run()
    assert ("b", False) in world.watched                # seeded cold tail
    assert ("b", True) in world.watched                 # re-added hot when activated


async def test_live_watch_not_duplicated():
    world = FakeWorld({"a": 50_000})
    fleet = LiveTrackingFleet(live={"a", "b"})
    ha = AccountHandle("a", 1, free_space=800, balance=50_000)
    hb = AccountHandle("b", 2, free_space=500, balance=0, outstanding=3)
    await _orch([ha, hb], world, fleet).run()
    assert [w for w in world.watched if w[0] == "b"] == [("b", False)]


class FailStartWorld(FakeWorld):
    async def start(self, h):
        self.started.append(h.account_id)
        raise RuntimeError("steam login failed")


async def test_failed_fill_start_unpins_and_stops():
    world = FailStartWorld({"a": 50_000})
    fleet = FakeFleet()
    h = AccountHandle("a", 1, free_space=800, balance=50_000)
    raised = False
    try:
        await _orch([h], world, fleet).run()
    except RuntimeError:
        raised = True
    assert raised                                       # crash still surfaces
    assert world.stopped == ["a"]                       # partial start torn down
    assert world.deactivated == ["a"]                   # watch unpinned -> can drain


class FlakyCapWorld(FakeWorld):
    def __init__(self, balances):
        super().__init__(balances)
        self.cap_calls = 0

    async def cap_source(self, h):
        self.cap_calls += 1
        if self.cap_calls == 1:
            raise ConnectionError("redis blip")
        return await super().cap_source(h)


async def test_cap_read_error_does_not_abort():
    world = FlakyCapWorld({"a": 50_000})
    fleet = FakeFleet()
    h = AccountHandle("a", 1, free_space=800, balance=50_000)
    await _orch([h], world, fleet).run()
    assert world.cap_calls >= 2                         # retried after the blip
    assert fleet.drained and world.stopped == ["a"]


class DyingBidderWorld(FakeWorld):
    """Bidder 'dies' right after each start for the first ``deaths`` starts; after
    that it runs and caps normally. Never-capping until healthy."""

    def __init__(self, balances, deaths):
        super().__init__(balances)
        self.deaths = deaths
        self.alive = False

    async def start(self, h):
        self.started.append(h.account_id)
        if len(self.started) > self.deaths:
            self.alive = True
            self.capped.add(h.account_id)
        else:
            self.alive = False

    def is_alive(self, h):
        return self.alive


def _alerts():
    sent = []
    return sent, sent.append


async def test_dead_bidder_is_restarted_and_alerted():
    world = DyingBidderWorld({"a": 50_000}, deaths=2)
    fleet = FakeFleet()
    sent, alert = _alerts()
    h = AccountHandle("a", 1, free_space=800, balance=50_000)
    await _orch([h], world, fleet, alert=alert, bidder_restart_delay=0.0).run()
    assert world.started == ["a", "a", "a"]          # 2 restarts, then healthy
    assert len([m for m in sent if "restarting" in m]) == 2
    assert fleet.drained


async def test_bidder_that_keeps_dying_gives_up():
    world = DyingBidderWorld({"a": 50_000}, deaths=99)
    fleet = FakeFleet()
    sent, alert = _alerts()
    h = AccountHandle("a", 1, free_space=800, balance=50_000)
    raised = False
    try:
        await _orch([h], world, fleet, alert=alert, bidder_restart_delay=0.0,
                    max_bidder_restarts=2).run()
    except RuntimeError as e:
        raised = "keeps dying" in str(e)
    assert raised                                    # -> run_fleet alert + drain
    assert world.started == ["a", "a", "a"]          # first start + 2 restarts
    assert world.stopped[-1] == "a" and world.deactivated == ["a"]


class SilentBidderWorld(FakeWorld):
    """Process alive but publishes no cap state (hung)."""

    def __init__(self, balances):
        super().__init__(balances)

    async def start(self, h):
        self.started.append(h.account_id)

    async def cap_source(self, h):
        return None

    def is_alive(self, h):
        return True


async def test_hung_bidder_without_cap_state_is_restarted():
    world = SilentBidderWorld({"a": 50_000})
    fleet = FakeFleet()
    sent, alert = _alerts()
    h = AccountHandle("a", 1, free_space=800, balance=50_000)
    try:
        await _orch([h], world, fleet, alert=alert, bidder_restart_delay=0.0,
                    max_bidder_restarts=1, cap_stale_ttl=0.01).run()
    except RuntimeError:
        pass
    assert world.started == ["a", "a"]               # hang detected -> restarted once


class StaleSnapshotWorld(NoCapWorld):
    async def cap_source(self, h):
        return json.dumps({"used": 10, "stopped": False, "ts": time.time(),
                           "snapshot_fresh": False})


async def test_stale_snapshot_alerts_once():
    world = StaleSnapshotWorld({"a": 50_000})
    fleet = FakeFleet()
    sent, alert = _alerts()
    stop = asyncio.Event()
    h = AccountHandle("a", 1, free_space=800, balance=50_000)
    orch = _orch([h], world, fleet, alert=alert, stop=stop,
                 snapshot_stale_alert_after=0.0)
    task = asyncio.ensure_future(orch.run())
    await asyncio.sleep(0.05)
    stop.set()
    await task
    assert len([m for m in sent if "no fresh inventory snapshot" in m]) == 1


def test_prefer_funded_keeps_pool_within_margin():
    from orchestrator import prefer_funded
    a = AccountHandle("a", 1, free_space=938, balance=0)
    b = AccountHandle("b", 2, free_space=937, balance=242_137)
    assert [h.account_id for h in prefer_funded([a, b], 50)] == ["b", "a"]
    a.free_space = 990                                   # 53 more free -> rebalance
    assert [h.account_id for h in prefer_funded([a, b], 50)] == ["a", "b"]
    b.balance = 0                                        # nobody funded -> unchanged
    assert [h.account_id for h in prefer_funded([a, b], 50)] == ["a", "b"]


async def test_run_skips_tip_when_funded_account_within_margin():
    world = FakeWorld({"b": 50_000})
    fleet = FakeFleet()
    ha = AccountHandle("a", 1, free_space=938, balance=0)
    hb = AccountHandle("b", 2, free_space=937, balance=50_000)
    await _orch([ha, hb], world, fleet).run()
    assert world.started[0] == "b"                       # filled where the pool is


async def _run():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and asyncio.iscoroutinefunction(v)]
    for t in tests:
        await t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    asyncio.run(_run())
