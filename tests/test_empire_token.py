"""Unit tests for the Empire Steam-access-token refresher (trade_bot.refresh_empire_token_once)
and the fleet's post-crash drain (fleet_run._drain_after_crash). Run: python test_empire_token.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio

from trade_bot import (refresh_empire_token_once, _parse_token_expiry,
                       EMPIRE_TOKEN_REFRESH_MARGIN, EMPIRE_TOKEN_MAX_SLEEP,
                       EMPIRE_TOKEN_RECHECK, EMPIRE_TOKEN_ERROR_BACKOFF)
from fleet_run import _drain_after_crash

NOW = 1_800_000_000.0


class FakeLog:
    def __init__(self):
        self.lines = []

    def info(self, m): self.lines.append(("info", m))
    def warning(self, m): self.lines.append(("warning", m))
    def error(self, m): self.lines.append(("error", m))
    def exception(self, m): self.lines.append(("exception", m))


class FakeEmpire:
    def __init__(self, status, update_result=None):
        self.status = status
        self.update_result = update_result or {"success": True}
        self.pushed = []

    async def get_automation_status(self):
        return self.status

    async def update_access_token(self, token):
        self.pushed.append(token)
        return self.update_result


def _getter(token="tok"):
    calls = []

    async def get():
        calls.append(1)
        return token
    return get, calls


def _status(has, expires=None):
    data = {"has_access_token": has}
    if expires is not None:
        data["access_token_expires_at"] = expires
    return {"success": True, "data": data}


async def _once(empire, get):
    return await refresh_empire_token_once(empire, get, FakeLog(), now_fn=lambda: NOW)


async def test_no_token_pushes_fresh_one():
    emp = FakeEmpire(_status(False))
    get, calls = _getter("abc")
    delay = await _once(emp, get)
    assert emp.pushed == ["abc"] and calls == [1]
    assert delay == EMPIRE_TOKEN_RECHECK


async def test_valid_token_sleeps_until_margin_without_push():
    emp = FakeEmpire(_status(True, NOW + 2000))
    get, calls = _getter()
    delay = await _once(emp, get)
    assert emp.pushed == [] and calls == []
    assert delay == 2000 - EMPIRE_TOKEN_REFRESH_MARGIN


async def test_long_lived_token_rechecks_hourly():
    emp = FakeEmpire(_status(True, NOW + 86_400))
    get, _ = _getter()
    assert await _once(emp, get) == EMPIRE_TOKEN_MAX_SLEEP


async def test_expiring_soon_is_refreshed_proactively():
    emp = FakeEmpire(_status(True, NOW + EMPIRE_TOKEN_REFRESH_MARGIN - 1))
    get, _ = _getter("new")
    await _once(emp, get)
    assert emp.pushed == ["new"]


async def test_expired_but_flag_still_true_is_refreshed():
    # The old loop slept 60s forever here (has_access_token stayed True past expiry).
    emp = FakeEmpire(_status(True, NOW - 10))
    get, _ = _getter("new")
    await _once(emp, get)
    assert emp.pushed == ["new"]


async def test_iso_expiry_is_parsed():
    assert _parse_token_expiry("2027-01-15T12:00:00Z") == _parse_token_expiry(
        "2027-01-15T12:00:00+00:00")
    assert _parse_token_expiry("2027-01-15T12:00:00") == _parse_token_expiry(
        "2027-01-15T12:00:00Z")                       # naive = UTC
    assert _parse_token_expiry(1_800_000_000) == 1_800_000_000.0
    assert _parse_token_expiry("garbage") is None and _parse_token_expiry(None) is None


async def test_status_not_success_backs_off():
    emp = FakeEmpire({"success": False})
    get, calls = _getter()
    assert await _once(emp, get) == EMPIRE_TOKEN_ERROR_BACKOFF
    assert calls == [] and emp.pushed == []


async def test_failed_update_rechecks_soon():
    emp = FakeEmpire(_status(False), update_result={"success": False})
    get, _ = _getter()
    assert await _once(emp, get) == EMPIRE_TOKEN_RECHECK


# --------------------------------------------------------------------------- #
# post-crash drain
# --------------------------------------------------------------------------- #
class _Filler:
    def __init__(self):
        self.shutdowns = 0

    async def shutdown_all(self):
        self.shutdowns += 1


class _Fleet:
    def __init__(self, drain_after=0.0):
        self.drain_after = drain_after
        self.waited = False

    async def wait_drained(self, poll=5.0):
        await asyncio.sleep(self.drain_after)
        self.waited = True


class _Telegram:
    def __init__(self):
        self.sent = []

    async def send_message(self, msg):
        self.sent.append(msg)
        return True


async def test_crash_stops_bidders_alerts_and_drains():
    filler, fleet, tg = _Filler(), _Fleet(0.01), _Telegram()
    await _drain_after_crash(RuntimeError("boom"), fleet, filler, tg, asyncio.Event())
    assert filler.shutdowns == 1
    assert fleet.waited is True                         # kept accepting until drained
    assert len(tg.sent) == 1 and "boom" in tg.sent[0]


async def test_crash_drain_abandoned_on_force_quit():
    filler, fleet = _Filler(), _Fleet(drain_after=60)
    fq = asyncio.Event()
    asyncio.get_running_loop().call_later(0.01, fq.set)
    await asyncio.wait_for(
        _drain_after_crash(RuntimeError("x"), fleet, filler, None, fq), timeout=2)
    assert fleet.waited is False and filler.shutdowns == 1


async def _run():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and asyncio.iscoroutinefunction(v)]
    for t in tests:
        await t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    asyncio.run(_run())
