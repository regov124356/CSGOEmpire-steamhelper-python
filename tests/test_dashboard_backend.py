"""Unit tests for dashboard plumbing: settings validation/rules, listing recorder.
Run: python test_dashboard_backend.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import dash_settings as ds
from listing_recorder import ListingRecorder, feed_row


def test_validate_rejects_out_of_range_and_unknown():
    for bad in ({"bo_cap_factor": 5}, {"max_price_jump": 0}, {"max_bid": -1},
                {"bidding_paused": "yes"}, {"nope": 1}, {"blacklist": [1]}):
        try:
            ds.validate(bad)
        except ds.SettingsError:
            continue
        raise AssertionError(f"accepted {bad}")
    assert ds.validate({"max_bid": None, "bo_cap_factor": 1.2}) == \
        {"max_bid": None, "bo_cap_factor": 1.2}


def test_merged_ignores_bad_fields():
    out = ds.merged('{"bidding_paused": true, "bo_cap_factor": 99}')
    assert out["bidding_paused"] is True and out["bo_cap_factor"] == 1.10
    assert ds.merged("not json") == ds.DEFAULTS


def test_rules_name_glob_and_fields():
    search = {"category": "Container", "type": None, "rarity": "Base Grade"}
    assert ds.rule_matches("* case", "Revolution Case")             # case-insensitive
    assert ds.rule_matches("category:container", "Revolution Case", search)
    assert not ds.rule_matches("type:Knife", "Revolution Case", search)
    assert ds.rule_matches("StatTrak™ *", "StatTrak™ AK-47 | Redline (FT)")
    assert not ds.rule_matches("foo:bar", "foo:bar x")               # unknown field = name glob


def test_settings_cache_predicates():
    c = ds.SettingsCache(None)
    c.data = dict(ds.DEFAULTS, exclude_patterns=["type:Knife"], blacklist=["X"],
                  include_patterns=["* Case"], auto_track=True,
                  disabled_items=["Recoil Case"])
    assert c.excluded("★ Karambit", {"type": "Knife"}) and c.excluded("X")
    assert c.disabled("Recoil Case")
    assert c.wants_tracking("Revolution Case") and not c.wants_tracking("AWP | Asiimov")


def test_feed_row_skips_info_events():
    assert feed_row({"kind": "feed", "item_id": "track:AK"}) is None
    row = feed_row({"kind": "feed", "item_id": 5, "ts": 1_800_000_000,
                    "market_name": "A", "market_value": 1.5, "decision": "skip"})
    assert row[0] == 5 and row[3] == "A" and row[20] == "skip"


def test_recorder_keeps_first_details_and_latest_decision():
    r = ListingRecorder.__new__(ListingRecorder)
    r._feed, r._bids, r._removed = {}, {}, {}
    r.handle({"kind": "feed", "item_id": 7, "ts": 1, "market_name": "A",
              "market_value": 2.0, "category": "Container", "decision": "bid",
              "reason": "bid_placed", "max": 2.5})
    r.handle({"kind": "feed", "item_id": 7, "ts": 2, "market_name": "A",
              "decision": "outbid", "reason": "outbid_placed", "max": 2.6})
    row = r._feed[7]
    assert row[4] is not None and row[10] == "Container"   # first sighting kept
    assert row[20] == "outbid" and float(row[22]) == 2.6     # latest decision
    r.handle({"kind": "auction_updates", "ts": 3,
              "items": [{"item_id": 7, "highest_bid": 3.0, "bids_count": 4}]})
    r.handle({"kind": "listings_removed", "ts": 4, "ids": [7, "x"]})
    assert 7 in r._bids and list(r._removed) == [7]


if __name__ == "__main__":
    tests = [f for k, f in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
