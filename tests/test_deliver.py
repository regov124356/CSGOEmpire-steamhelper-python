"""Safety tests for deliver.py (accept/send/confirm CSFloat sales) with fakes.
Run: python test_deliver.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import argparse
import asyncio

import deliver
from deliver import plan_batch, split_already_sent, classify, _positive_int
from steam_ratelimit import SteamRateLimiter


def _trade(tid, *, state="pending", asset=None, offer=None, url="https://t/u?partner=1&token=x"):
    t = {"id": tid, "state": state, "trade_url": url,
         "contract": {"item": {"asset_id": asset or f"a{tid}",
                               "market_hash_name": f"Item{tid}"}, "price": 100}}
    if offer:
        t["steam_offer"] = offer
    return t


class FakeCSFloat:
    def __init__(self, trades):
        self.trades = trades
        self.accepted = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def get_active_trades(self):
        return [dict(t) for t in self.trades]

    async def accept_trades(self, ids):
        self.accepted += ids
        for t in self.trades:
            if t["id"] in ids:
                t["state"] = "pending"

    async def get_seller_history(self):
        return None


class FakeSteam:
    def __init__(self, client, *, outgoing=None, outgoing_error=None, send_error=None,
                 create_before_error=False):
        self.client = client
        self.outgoing = dict(outgoing or {})
        self.outgoing_error = outgoing_error
        self.send_error = send_error
        self.create_before_error = create_before_error
        self.sent = []
        self.confirmed = []

    def outgoing_offer_assets(self):
        if self.outgoing_error:
            raise self.outgoing_error
        return dict(self.outgoing)

    def send_trade_offer(self, assets, url):
        offer_id = f"o{len(self.sent) + 1}"
        if self.send_error:
            if self.create_before_error:          # offer created, then confirm raised
                for a in assets:
                    self.outgoing[str(a)] = (offer_id, 9)
            raise self.send_error
        self.sent.append(list(assets))
        for t in self.client.trades:              # CSFloat links it (immediately here)
            if t["contract"]["item"]["asset_id"] in assets:
                t["steam_offer"] = {"id": offer_id, "state": 2}
        return {"tradeofferid": offer_id}

    def pending_confirmation_count(self):
        return 1

    def confirm_trade_offer(self, offer_id):
        self.confirmed.append(offer_id)
        return {"success": True}

    def logout(self):
        pass


def _run_account(client, steam, *, limit=None, login_error=None):
    orig_client, orig_login = deliver.CSFloatClient, deliver._login_steam
    deliver.CSFloatClient = lambda key: client

    async def login(user, rl):
        if login_error:
            raise login_error
        return steam
    deliver._login_steam = login
    user = {"float": {"api_key": "k"}, "steam": {"username": "acc"}}
    try:
        asyncio.run(deliver.run_account(user, execute=True, limit=limit,
                                        steam_rl=SteamRateLimiter(100, 1.0)))
    finally:
        deliver.CSFloatClient, deliver._login_steam = orig_client, orig_login


# --------------------------------------------------------------------------- #
# pure helpers
# --------------------------------------------------------------------------- #
def test_limit_zero_rejected():
    raised = False
    try:
        _positive_int("0")
    except argparse.ArgumentTypeError:
        raised = True
    assert raised and _positive_int("3") == 3


def test_plan_backlog_first_and_total_capped():
    groups = classify([_trade(1, state="queued"), _trade(2, state="queued"),
                       _trade(3), _trade(4)])              # 3,4 = accepted, no offer
    acc, send, confirm = plan_batch(groups, 3)
    assert [t["id"] for t in send] == [3, 4]               # owed trades first
    assert [t["id"] for t in acc] == [1]                   # only the room left
    acc, send, _ = plan_batch(groups, 1)
    assert acc == [] and len(send) == 1                    # backlog fills the budget


def test_split_already_sent():
    fresh, already = split_already_sent([_trade(1), _trade(2)], {"a2": ("o9", 9)})
    assert [t["id"] for t in fresh] == [1]
    assert already[0][0]["id"] == 2 and already[0][1:] == ("o9", 9)


# --------------------------------------------------------------------------- #
# run_account safety
# --------------------------------------------------------------------------- #
def test_login_failure_accepts_nothing():
    client = FakeCSFloat([_trade(1, state="queued")])
    _run_account(client, None, login_error=SystemExit(1))   # SteamClient sys.exit()
    assert client.accepted == []


def test_accepted_sales_are_sent_in_same_run_under_limit():
    client = FakeCSFloat([_trade(1, state="queued"), _trade(2, state="queued")])
    steam = FakeSteam(client)
    _run_account(client, steam, limit=1)
    assert client.accepted == [1]
    assert steam.sent == [["a1"]]                          # accepted -> sent, nothing more


def test_asset_already_in_outgoing_offer_not_resent():
    client = FakeCSFloat([_trade(1)])                      # CSFloat: no offer linked yet
    steam = FakeSteam(client, outgoing={"a1": ("o7", 2)})  # but Steam has one
    _run_account(client, steam)
    assert steam.sent == []


def test_waiting_outgoing_offer_is_confirmed_not_resent():
    client = FakeCSFloat([_trade(1)])
    steam = FakeSteam(client, outgoing={"a1": ("o7", 9)})
    _run_account(client, steam)
    assert steam.sent == [] and steam.confirmed == ["o7"]


def test_unreadable_outgoing_offers_sends_nothing():
    client = FakeCSFloat([_trade(1)])
    steam = FakeSteam(client, outgoing_error=RuntimeError("steam down"))
    _run_account(client, steam)
    assert steam.sent == []


def test_send_error_but_offer_created_is_treated_as_sent_and_confirmed():
    client = FakeCSFloat([_trade(1, offer=None)])
    steam = FakeSteam(client, send_error=RuntimeError("ConfirmationExpected"),
                      create_before_error=True)
    orig = deliver.wait_for_registration

    async def no_wait(client, ids, **kw):
        return set()
    deliver.wait_for_registration = no_wait
    try:
        _run_account(client, steam)
    finally:
        deliver.wait_for_registration = orig
    assert steam.confirmed == ["o1"]                       # found + confirmed, not resent


if __name__ == "__main__":
    tests = [f for k, f in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
