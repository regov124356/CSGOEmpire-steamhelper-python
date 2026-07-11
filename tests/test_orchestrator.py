"""Unit tests for orchestrator.py pure logic (Stage 4a). Run: python test_orchestrator.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import json

from orchestrator import (build_plan, parse_cap_state, CapMonitor, is_terminal,
                          ROTATE_SUSTAIN_SECONDS, MIN_POOL_COINCENTS, CAP_STATE_STALE_TTL)


class _C:
    """Minimal AccountCensus stand-in (ok + free_space are all build_plan reads)."""

    def __init__(self, account_id, ok, free_space):
        self.account_id = account_id
        self.ok = ok
        self.free_space = free_space


def test_build_plan_filters_and_keeps_order():
    # census already sorts most-free first; build_plan keeps order, drops !ok and full
    results = [_C("a", True, 800), _C("b", True, 0), _C("c", False, 500),
               _C("d", True, 120)]
    plan = build_plan(results)
    assert [c.account_id for c in plan] == ["a", "d"]     # b full, c failed -> dropped


def test_parse_cap_state_absent_or_bad():
    assert parse_cap_state(None, 1000.0) == (False, False)
    assert parse_cap_state("not json", 1000.0) == (False, False)
    assert parse_cap_state(json.dumps({"stopped": True}), 1000.0) == (False, False)  # no ts


def test_parse_cap_state_fresh_stopped():
    raw = json.dumps({"used": 951, "stopped": True, "ts": 1000.0})
    stopped, fresh = parse_cap_state(raw, 1000.0 + 10)
    assert stopped is True and fresh is True


def test_parse_cap_state_stale_never_stopped():
    raw = json.dumps({"used": 951, "stopped": True, "ts": 1000.0})
    stopped, fresh = parse_cap_state(raw, 1000.0 + CAP_STATE_STALE_TTL + 1)
    assert stopped is False and fresh is False            # stale -> can't trigger rotation


def test_parse_cap_state_fresh_not_stopped():
    raw = json.dumps({"used": 400, "stopped": False, "ts": 1000.0})
    assert parse_cap_state(raw, 1000.0 + 5) == (False, True)


def test_cap_monitor_needs_sustained_stop():
    m = CapMonitor(sustain=180.0)
    m.update(True, 1000.0)
    assert m.should_rotate(1000.0) is False               # just latched
    assert m.should_rotate(1000.0 + 179) is False          # not long enough
    assert m.should_rotate(1000.0 + 180) is True           # sustained -> rotate


def test_cap_monitor_reset_on_uncap():
    m = CapMonitor(sustain=100.0)
    m.update(True, 1000.0)
    m.update(False, 1000.0 + 50)                           # un-capped -> clock resets
    assert m.should_rotate(1000.0 + 200) is False
    m.update(True, 1000.0 + 200)                           # re-latched later
    assert m.should_rotate(1000.0 + 300) is True


def test_cap_monitor_explicit_reset():
    m = CapMonitor(sustain=100.0)
    m.update(True, 1000.0)
    m.reset()
    assert m.should_rotate(1000.0 + 1000) is False


def test_is_terminal():
    accts = [_C("a", True, 500)]
    assert is_terminal([], 10_000) is True                 # no accounts left
    assert is_terminal(accts, MIN_POOL_COINCENTS - 1) is True   # pool dust
    assert is_terminal(accts, MIN_POOL_COINCENTS) is False      # room + coins
    assert is_terminal(accts, 50_000) is False


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
