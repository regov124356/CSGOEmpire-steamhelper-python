"""Retry resilience for count_cs2_items page fetch (transient Steam 500 / success:false).
Run: python test_steam_inventory.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


from steam_client import SteamClient


class Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class Session:
    def __init__(self, responses):
        self._r = list(responses)
        self.calls = 0

    def get(self, url, timeout=None):
        self.calls += 1
        r = self._r.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _client(responses):
    sc = object.__new__(SteamClient)          # bypass __init__ (no real Steam login)
    sc._session = Session(responses)
    sc._INV_RETRY_BACKOFF = 0                  # no real sleeping in tests
    return sc


GOOD = Resp(200, {"success": 1, "assets": [1, 2, 3]})


def test_transient_500_then_success():
    sc = _client([Resp(500), GOOD])
    data = sc._fetch_inventory_page("u/730/2", 2)
    assert data["assets"] == [1, 2, 3]
    assert sc._session.calls == 2              # retried once


def test_success_false_then_true():
    sc = _client([Resp(200, {"success": 0}), GOOD])
    data = sc._fetch_inventory_page("u/730/16", 16)
    assert data["success"] == 1
    assert sc._session.calls == 2


def test_network_error_then_success():
    sc = _client([ConnectionError("boom"), GOOD])
    data = sc._fetch_inventory_page("u/730/2", 2)
    assert data["assets"] == [1, 2, 3]


def test_all_attempts_fail_raises():
    sc = _client([Resp(500), Resp(500), Resp(500), Resp(500)])
    raised = False
    try:
        sc._fetch_inventory_page("u/730/2", 2)
    except RuntimeError as e:
        raised = True
        assert "failed after" in str(e)
    assert raised and sc._session.calls == 4   # exhausted _INV_RETRIES


def test_429_raises_at_once_without_retry():
    from steam_client import SteamInventoryRateLimited
    sc = _client([Resp(429), GOOD])
    raised = False
    try:
        sc._fetch_inventory_page("u/730/2", 2)
    except SteamInventoryRateLimited:
        raised = True
    assert raised and sc._session.calls == 1   # never re-hit a throttled IP


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
