"""Per-account tagging regression guard (plan: alerts/logs must name the account).
Run: python test_observability.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio

from trade_bot import TradeBot
from inventory_cap import InventoryCap, InventoryCountPublisher


class FakeTelegram:
    def __init__(self):
        self.sent = []

    async def send_message(self, message):
        self.sent.append(message)


def test_tradebot_tag_prefixes_when_labelled():
    bot = TradeBot(steam=None, empire=None, db=None, telegram=None, divider=1.0,
                   label="turkey_regginov")
    assert bot._tag("boom") == "[turkey_regginov] boom"


def test_tradebot_tag_noop_without_label():
    bot = TradeBot(steam=None, empire=None, db=None, telegram=None, divider=1.0)
    assert bot._tag("boom") == "boom"                 # single-account: unchanged


async def test_invcap_alert_prefixes_account():
    tg = FakeTelegram()
    cap = InventoryCap(redis=None, telegram=tg, label="second")
    cap._alert("⛔ cap reached")                       # schedules a Telegram task
    await asyncio.sleep(0)                             # let it run
    assert tg.sent and tg.sent[0].startswith("[second] ")


def test_publisher_tag():
    pub = InventoryCountPublisher(steam=None, empire=None, redis=None, label="acc1")
    assert pub._tag == "[invcap:acc1]"
    bare = InventoryCountPublisher(steam=None, empire=None, redis=None)
    assert bare._tag == "[invcap]"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    for t in tests:
        if asyncio.iscoroutinefunction(t):
            asyncio.run(t())
        else:
            t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
