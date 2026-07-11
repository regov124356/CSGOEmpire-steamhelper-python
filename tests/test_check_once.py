"""Unit tests for TradeBot.check_once (Stage 3b) with fakes. Run: python test_check_once.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio

from trade_bot import TradeBot, CheckResult, ACTIVE_WITHDRAWAL_STATUSES


class FakeEmpire:
    def __init__(self, withdrawals):
        self._w = withdrawals

    async def get_active_trades(self):
        return {"data": {"withdrawals": self._w}}


class FakeSteam:
    def __init__(self):
        self.offers_calls = 0

    def get_trade_offers(self, use_webtoken=False):
        self.offers_calls += 1
        return {"response": {"trade_offers_received": []}}


def _make_bot(withdrawals):
    bot = TradeBot(steam=FakeSteam(), empire=FakeEmpire(withdrawals),
                   db=None, telegram=None, divider=1.0)
    calls = []

    async def fake_accept(offers_empire, offers_steam):
        calls.append((offers_empire, offers_steam))

    bot.accept_matching_offers = fake_accept   # stub the heavy matcher
    return bot, calls


async def test_no_actionable_skips_steam():
    bot, calls = _make_bot([{"status": 3}, {"status": 13}])   # pre-send + terminal
    r = await bot.check_once()
    assert isinstance(r, CheckResult)
    assert r.checked_steam is False
    assert bot.steam.offers_calls == 0        # no Steam login/call
    assert calls == []                        # matcher not invoked
    assert len(r.withdrawals) == 2            # full list returned


async def test_actionable_hits_steam_with_subset():
    bot, calls = _make_bot([{"status": 3}, {"status": 5}, {"status": 11}])
    r = await bot.check_once()
    assert r.checked_steam is True
    assert bot.steam.offers_calls == 1
    assert len(calls) == 1
    passed = calls[0][0]                       # offers_empire passed to matcher
    assert all(w["status"] in ACTIVE_WITHDRAWAL_STATUSES for w in passed)
    assert len(passed) == 2                    # only the 5 and 11, not the pre-send 3
    assert len(r.withdrawals) == 3             # full list still returned


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and asyncio.iscoroutinefunction(v)]
    for t in tests:
        asyncio.run(t())
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
