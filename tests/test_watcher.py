"""Unit tests for watcher.py pure logic (Stage 3a). Run: python test_watcher.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


from watcher import (is_outstanding, needs_steam, outstanding_count, nearest_expiry,
                     next_poll_delay, ACTIONABLE_STATUSES, OUTSTANDING_STATUSES,
                     HOT_INTERVAL, COLD_INTERVAL, DISPUTE_INTERVAL, MIN_SLEEP)
from trade_bot import DISPUTE_THRESHOLD_SECONDS as DT


def _wd(status, expires_at=None):
    w = {"status": status}
    if expires_at is not None:
        w["metadata"] = {"expires_at": expires_at}
    return w


def test_status_sets():
    assert ACTIONABLE_STATUSES == {5, 11}
    for s in (0, 2, 3, 4, 5, 11, -1):
        assert is_outstanding(s)
    for s in (1, 6, 7, 8, 9, 10, 13, 14, 15):
        assert not is_outstanding(s)


def test_needs_steam():
    assert not needs_steam([_wd(3), _wd(4)])          # all pre-send -> no Steam
    assert needs_steam([_wd(3), _wd(5)])              # a SENT offer -> Steam
    assert needs_steam([_wd(11)])                     # dispute -> Steam


def test_outstanding_count():
    wds = [_wd(3), _wd(13), _wd(5), _wd(6), _wd(-1)]
    assert outstanding_count(wds) == 3                # 3, 5, -1


def test_nearest_expiry_only_sent():
    # Only SENT (5) carries a dispute deadline. Terminal (13), pre-send (3) and an
    # already-DISPUTED (11) item are all ignored by the floor.
    wds = [_wd(13, 100), _wd(5, 500), _wd(3, 300), _wd(11, 200)]
    assert nearest_expiry(wds) == 500                 # only the SENT one counts
    assert nearest_expiry([_wd(11, 100), _wd(11, 50)]) is None  # dispute-only -> no floor
    assert nearest_expiry([_wd(6, 100)]) is None      # terminal -> None
    assert nearest_expiry([_wd(5)]) is None           # SENT but no expires_at -> None


def test_delay_no_expiry():
    assert next_poll_delay(0, True, None) == HOT_INTERVAL
    assert next_poll_delay(0, False, None) == COLD_INTERVAL


def test_delay_far_expiry_uses_tier():
    now = 1000.0
    exp = now + 12 * 3600            # 12h away
    assert next_poll_delay(now, False, exp) == COLD_INTERVAL


def test_delay_tightens_before_window():
    now = 1000.0
    # window opens (exp - DT) in 300s -> sleep capped to 300 (< cold)
    exp = now + DT + 300
    assert next_poll_delay(now, False, exp) == 300


def test_delay_inside_dispute_window_polls_tight():
    now = 1000.0
    exp = now + 200                  # 200s to expiry, < DT (540) -> inside window
    assert next_poll_delay(now, False, exp) == DISPUTE_INTERVAL


def test_delay_min_sleep_floor():
    now = 1000.0
    exp = now + DT + 2               # window opens in 2s -> floored to MIN_SLEEP
    assert next_poll_delay(now, False, exp) == MIN_SLEEP


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")



def test_pending_trade_caps_cold_cadence():
    from watcher import PENDING_INTERVAL, has_pending
    assert next_poll_delay(0, False, None, pending=True) == PENDING_INTERVAL
    assert next_poll_delay(0, True, None, pending=True) == HOT_INTERVAL   # hot stays faster
    assert has_pending([{"status": 3}]) and has_pending([{"status": 5}])
    assert not has_pending([{"status": 11}, {"status": -1}, {"status": 6}])
