"""Unit tests for fleet_run wiring (Stage 4c) with fakes. Run: python test_fleet_run.py

Subprocess spawning isn't exercised here (that's integration); this covers the pure
wiring: LockedSteam serialization, AccountRuntime lazy login + pairing guard, _find_user,
and the ports _make_ports builds (tip/balance/cap-state/add_watch)."""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio
import json
import threading
import time

from fleet_run import LockedSteam, AccountRuntime, _find_user, _make_ports


class _Census:
    def __init__(self, account_id, steam_id, user_id=1):
        self.account_id = account_id
        self.steam_id = steam_id
        self.empire_user_id = user_id


class FakeSteam:
    def __init__(self, steam_id, order):
        self._id = steam_id
        self._order = order
        self.calls = 0

    def get_steam_id(self):
        return self._id

    def slow(self):
        # record entry, hold briefly, record exit — interleaving would show if unlocked
        self._order.append(("enter", self.calls))
        time.sleep(0.02)
        self._order.append(("exit", self.calls))
        self.calls += 1
        return self.calls


def test_lockedsteam_passthrough_and_serializes():
    order = []
    raw = FakeSteam("x", order)
    locked = LockedSteam(raw, threading.Lock())
    assert locked.get_steam_id() == "x"           # callable proxied

    def hammer():
        locked.slow()

    threads = [threading.Thread(target=hammer) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # under the lock every enter is immediately followed by its exit (no interleave)
    for i in range(0, len(order), 2):
        assert order[i][0] == "enter" and order[i + 1][0] == "exit"


async def test_runtime_login_once_and_pairing_ok():
    calls = {"n": 0}

    def factory(user):
        calls["n"] += 1
        return FakeSteam("765x", [])

    rt = AccountRuntime({"steam": {}}, empire=object(),
                        census=_Census("acc", "765x"), steam_rl=None, factory=factory)
    s1 = await rt.get_steam()
    s2 = await rt.get_steam()
    assert calls["n"] == 1 and s1 is s2            # logged in once, cached
    assert isinstance(s1, LockedSteam)


async def test_runtime_pairing_mismatch_raises():
    def factory(user):
        return FakeSteam("WRONG", [])

    rt = AccountRuntime({"steam": {}}, empire=object(),
                        census=_Census("acc", "765x"), steam_rl=None, factory=factory)
    raised = False
    try:
        await rt.get_steam()
    except RuntimeError as e:
        raised = True
        assert "pairing mismatch" in str(e)
    assert raised and rt._steam is None            # never cached a wrong session


def test_find_user_by_account_id():
    users = [{"steam": {"username": "Turkey_Regginov"}},
             {"steam": {"username": "second_acc"}}]
    assert _find_user(users, "second_acc")["steam"]["username"] == "second_acc"
    raised = False
    try:
        _find_user(users, "nope")
    except KeyError:
        raised = True
    assert raised


class FakeEmpire:
    def __init__(self, balance):
        self._bal = balance
        self.tips = []

    async def get_metadata(self):
        return {"user": {"balance": self._bal, "id": 1}}

    async def tip(self, amount, user_id):
        self.tips.append((amount, user_id))


class FakeRedis:
    def __init__(self, data):
        self._data = data

    async def get(self, k):
        return self._data.get(k)


class FakeFleet:
    def __init__(self):
        self.added = []

    def add(self, w):
        self.added.append(w)


class _H:
    def __init__(self, account_id):
        self.account_id = account_id


async def test_make_ports_balance_cap_and_watch():
    rt = AccountRuntime({"steam": {}}, empire=FakeEmpire(4200),
                        census=_Census("acc", "765x", user_id=99), steam_rl=None,
                        factory=lambda u: FakeSteam("765x", []))
    rt.state_key = "empire:invcap:acc:state"
    runtimes = {"acc": rt}
    fleet = FakeFleet()
    redis = FakeRedis({"empire:invcap:acc:state":
                       json.dumps({"used": 951, "stopped": True, "ts": time.time()})})

    tipper, balance_of, cap_source, add_watch, activate_watch, deactivate_watch = \
        _make_ports(runtimes, fleet, filler=None, redis=redis,
                    db=None, telegram=None, divider=1.0, steam_rl=None)

    assert await balance_of(_H("acc")) == 4200         # reads live metadata balance
    raw = await cap_source(_H("acc"))
    assert json.loads(raw)["stopped"] is True          # reads the per-account state key

    add_watch(_H("acc"), False)                         # seed the watch COLD
    assert len(fleet.added) == 1
    w = fleet.added[0]
    assert w.account_id == "acc" and w.active is False
    activate_watch(_H("acc"))                           # active bidder -> pinned hot
    assert w.active is True
    cold_left_at = w.left_at
    deactivate_watch(_H("acc"))                         # rotate off -> hot tail then cold
    assert w.active is False and w.left_at >= cold_left_at


def test_metadata_wait_allows_one_recent_read():
    import fleet_run
    rt = AccountRuntime.__new__(AccountRuntime)
    now = time.time()
    rt.metadata_reads = [now]                      # census only
    assert rt.metadata_wait() == 0.0               # bidder read = 2nd, allowed
    rt.note_metadata(2)                            # a tip burst on the receiver
    w = rt.metadata_wait()
    assert 0 < w <= fleet_run.METADATA_WINDOW
    rt.metadata_reads = [now - fleet_run.METADATA_WINDOW - 1] * 3
    assert rt.metadata_wait() == 0.0               # old reads aged out


async def test_control_loop_applies_dashboard_commands():
    import main

    class R:
        def __init__(self, cmds):
            self.cmds = list(cmds)

        async def getdel(self, key):
            return self.cmds.pop(0) if self.cmds else None

    for cmd, stop_set, fq_set, restart in ((b"stop", True, False, False),
                                           (b"restart", True, True, True),
                                           (b"quit", True, True, False),
                                           (b"bogus", False, False, False)):
        stop, fq, ctl = asyncio.Event(), asyncio.Event(), {"source": None, "restart": False}
        task = asyncio.ensure_future(main._control_loop(R([cmd]), stop, fq, ctl, interval=0.001))
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert (stop.is_set(), fq.is_set(), ctl["restart"]) == (stop_set, fq_set, restart), cmd


async def _run():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and asyncio.iscoroutinefunction(v)]
    sync = [v for k, v in sorted(globals().items())
            if k.startswith("test_") and callable(v) and not asyncio.iscoroutinefunction(v)]
    for t in sync:
        t()
        print(f"  ok  {t.__name__}")
    for t in tests:
        await t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests) + len(sync)} passed")


if __name__ == "__main__":
    asyncio.run(_run())
