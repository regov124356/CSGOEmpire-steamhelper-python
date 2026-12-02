"""Unit tests for census.py pure helpers (Stage 1). Run: python test_census.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


from census import (AccountCensus, free_space, count_statuses, pairing_ok,
                    sort_census, OUTSTANDING_WITHDRAWAL_STATUSES)
from inventory_cap import IN_FLIGHT_WITHDRAWAL_STATUSES


def test_free_space_basic():
    assert free_space(950, 100, 9) == 841


def test_free_space_never_negative():
    assert free_space(950, 940, 30) == 0        # 970 used -> clamp to 0


def test_count_statuses():
    wds = [{"status": 3}, {"status": 13}, {"status": 5}, {"status": 11}, {"status": 6}]
    # in-flight {0,2,3,4,5,11}: statuses 3,5,11 -> 3
    assert count_statuses(wds, IN_FLIGHT_WITHDRAWAL_STATUSES) == 3
    # outstanding adds -1; none here, still 3
    assert count_statuses(wds, OUTSTANDING_WITHDRAWAL_STATUSES) == 3


def test_outstanding_includes_error():
    assert -1 in OUTSTANDING_WITHDRAWAL_STATUSES
    assert -1 not in IN_FLIGHT_WITHDRAWAL_STATUSES
    wds = [{"status": -1}, {"status": 3}]
    assert count_statuses(wds, OUTSTANDING_WITHDRAWAL_STATUSES) == 2
    assert count_statuses(wds, IN_FLIGHT_WITHDRAWAL_STATUSES) == 1


def test_pairing_ok():
    assert pairing_ok("76561199438849473", 76561199438849473) is True   # str vs int
    assert pairing_ok("76561199438849473", "76561199836993003") is False


def test_sort_most_free_first_failed_last():
    a = AccountCensus("a", ok=True, free_space=100)
    b = AccountCensus("b", ok=True, free_space=800)
    c = AccountCensus("c", ok=False, free_space=0, error="x")
    out = sort_census([a, b, c])
    assert [x.account_id for x in out] == ["b", "a", "c"]


# --------------------------------------------------------------------------- #
# census_account: Steam through the guardrail, one bad account never fatal
# --------------------------------------------------------------------------- #
import asyncio

from census import census_account
from steam_client import SteamInventoryRateLimited
from steam_ratelimit import SteamRateLimiter


class _Empire:
    async def get_metadata(self):
        return {"user": {"id": 5, "steam_id": "765", "balance": 1000}}

    async def get_active_trades(self):
        return {"data": {"withdrawals": []}}


class _Steam:
    def __init__(self, inv_exc=None):
        self.inv_exc = inv_exc
        self.counts = 0

    def get_steam_id(self):
        return 765

    def count_cs2_items(self):
        self.counts += 1
        if self.inv_exc:
            raise self.inv_exc
        return 100


USER = {"steam": {"username": "acc"}, "empire": {"api_key": "k"}}


def _census(factory, rl=None):
    import census as c
    orig = c.STEAM_LOGIN_SETTLE
    c.STEAM_LOGIN_SETTLE = 0
    try:
        return asyncio.run(census_account(USER, empire=_Empire(), steam_rl=rl,
                                          steam_factory=factory))
    finally:
        c.STEAM_LOGIN_SETTLE = orig


def test_bad_credentials_sys_exit_marks_account_failed():
    def factory(user):
        raise SystemExit()                       # SteamClient on InvalidCredentials
    res = _census(factory, SteamRateLimiter())
    assert res.ok is False                       # not a process-wide exit


def test_census_ok_through_guardrail():
    steam = _Steam()
    res = _census(lambda u: steam, SteamRateLimiter())
    assert res.ok and res.inventory == 100 and res.free_space == 850


def test_inventory_429_starts_cooldown():
    rl = SteamRateLimiter()
    res = _census(lambda u: _Steam(SteamInventoryRateLimited("429")), rl)
    assert res.ok is False and rl.inventory_blocked_for() > 0


def test_inventory_cooldown_skips_steam():
    rl = SteamRateLimiter()
    rl.note_inventory_429()
    steam = _Steam()
    res = _census(lambda u: steam, rl)
    assert res.ok is False and steam.counts == 0


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
