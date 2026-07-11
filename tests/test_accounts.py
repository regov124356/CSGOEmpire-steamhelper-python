"""Unit tests for accounts.py (Stage 0). Run: python test_accounts.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


from accounts import account_id, empire_rl_key, invcap_snapshot_key


def test_account_id_basic():
    assert account_id({"steam": {"username": "turkey_regginov"}}) == "turkey_regginov"


def test_account_id_lowercased():
    assert account_id({"steam": {"username": "Turkey_Regginov2"}}) == "turkey_regginov2"


def test_account_id_sanitises_unsafe_chars():
    assert account_id({"steam": {"username": "user name!@#x"}}) == "user_name_x"


def test_account_id_strips_edges():
    assert account_id({"steam": {"username": "  @weird@  "}}) == "weird"


def test_account_id_empty_raises():
    for bad in ({"steam": {"username": ""}}, {"steam": {}}, {}):
        try:
            account_id(bad)
            assert False, f"expected ValueError for {bad!r}"
        except ValueError:
            pass


def test_keys():
    assert empire_rl_key("turkey_regginov") == "empire:rl:turkey_regginov"
    assert invcap_snapshot_key("turkey_regginov") == "empire:invcap:turkey_regginov"


def test_two_accounts_distinct_keys():
    a = account_id({"steam": {"username": "acc_a"}})
    b = account_id({"steam": {"username": "acc_b"}})
    assert a != b
    assert empire_rl_key(a) != empire_rl_key(b)
    assert invcap_snapshot_key(a) != invcap_snapshot_key(b)


def test_same_account_same_key():
    # main + bidder derive the SAME key for one account -> they coordinate.
    u = {"steam": {"username": "turkey_regginov"}}
    assert empire_rl_key(account_id(u)) == empire_rl_key(account_id(u))


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
