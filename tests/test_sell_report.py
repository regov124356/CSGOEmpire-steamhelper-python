"""Unit tests for sell_report.py pricing helpers. Run: python tests/test_sell_report.py

Covers the two paths live data never exercised: a buy-order book too thin to
absorb our stock, and the undercut branch that only opens on a real spread.
"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))

from datetime import datetime

import asyncio

from sell_report import (build_plan, place_listings, short_labels, suggest_price,
                         walk_book, window_range)


# --------------------------------------------------------------------------- #
# suggest_price: the buy order wins unless undercutting clears the threshold
# --------------------------------------------------------------------------- #
def test_default_is_the_buy_order():
    # Glove Case as measured: 6 cents of spread, but no threshold given -> instant.
    assert suggest_price(1160, 1166, None) == (1160, "instant")


def test_undercut_when_spread_clears_threshold():
    price, why = suggest_price(1160, 1166, 0.4)
    assert price == 1165  # one cent under the cheapest competitor
    assert why.startswith("undercut")


def test_no_undercut_when_spread_below_threshold():
    assert suggest_price(1160, 1166, 1.0) == (1160, "instant")


def test_zero_spread_never_prices_above_the_market():
    # Sealed Genesis Terminal: lowest listing == top buy order. Naively undercutting
    # to lowest-1 would sit BELOW the book; the floor must pull it back to the order.
    assert suggest_price(9, 9, 0.0) == (9, "instant")


def test_one_cent_spread_collapses_to_the_buy_order():
    # Recoil Case: lowest 31, order 30 -> undercutting lands exactly on the order,
    # so waiting gains nothing and the threshold must not report a phantom edge.
    assert suggest_price(30, 31, 0.0) == (30, "instant")


def test_missing_listing_falls_back_to_the_order():
    assert suggest_price(115, None, 0.0) == (115, "instant")


# --------------------------------------------------------------------------- #
# walk_book: what we really get once our stock outgrows the top level
# --------------------------------------------------------------------------- #
def test_top_level_absorbs_everything():
    book = [{"price": 115, "qty": 294}, {"price": 114, "qty": 120}]
    assert walk_book(book, 6) == (6, 6 * 115, 115)


def test_walks_down_when_the_top_is_thin():
    # 12 at 1160 then 35 at 1150: selling 20 clears the top and eats into the next.
    book = [{"price": 1160, "qty": 12}, {"price": 1150, "qty": 35}]
    filled, gross, worst = walk_book(book, 20)
    assert filled == 20
    assert gross == 12 * 1160 + 8 * 1150
    assert worst == 1150  # the level we had to reach, not the headline price


def test_partial_fill_when_the_book_runs_out():
    book = [{"price": 9, "qty": 54}, {"price": 8, "qty": 96}]
    filled, gross, worst = walk_book(book, 500)
    assert filled == 150  # everything the book can take
    assert gross == 54 * 9 + 96 * 8
    assert worst == 8


def test_empty_book():
    assert walk_book([], 5) == (0, 0, 0)


# --------------------------------------------------------------------------- #
# window_range: must agree with db/avg_prices_window.sql
# --------------------------------------------------------------------------- #
def test_previous_window_matches_the_sql_report():
    # psql printed 2026-07-17 08:00 .. 2026-07-25 08:00 for this date.
    date_from, date_to = window_range(datetime(2026, 7, 31, 4, 0), shift_to_prev=1)
    assert date_from == datetime(2026, 7, 17, 8, 0)
    assert date_to == datetime(2026, 7, 25, 8, 0)


def test_current_window_is_one_bucket_later():
    date_from, date_to = window_range(datetime(2026, 7, 31, 4, 0), shift_to_prev=0)
    assert date_from == datetime(2026, 7, 25, 8, 0)
    assert date_to == datetime(2026, 8, 2, 8, 0)


# --------------------------------------------------------------------------- #
# short_labels: keep the fleet's account column narrow
# --------------------------------------------------------------------------- #
def test_strips_the_shared_prefix():
    assert short_labels(["turkey_regginov", "turkey_regginov2"]) == {
        "turkey_regginov": "regginov", "turkey_regginov2": "regginov2"}


def test_single_account_is_left_alone():
    # Nothing to disambiguate, and commonprefix of one string is the whole string —
    # trimming it would leave an empty label.
    assert short_labels(["turkey_regginov"]) == {"turkey_regginov": "turkey_regginov"}


def test_identical_labels_keep_their_name():
    # commonprefix consumes everything; the fallback keeps the label readable.
    assert short_labels(["same", "same"]) == {"same": "same"}


def test_unrelated_labels_are_untouched():
    assert short_labels(["alpha", "beta"]) == {"alpha": "alpha", "beta": "beta"}


# --------------------------------------------------------------------------- #
# build_plan / place_listings: the part that spends money
# --------------------------------------------------------------------------- #
def _result():
    return {"rows": [
        {"name": "Glove Case", "qty": 3, "price": 1160,
         "assets": {"acct_a": ["A1", "A2"], "acct_b": ["B1"]}},
        {"name": "Kilowatt Case", "qty": 1, "price": 13, "assets": {"acct_a": ["A9"]}},
        {"name": "Bez rynku", "qty": 5, "error": "brak buy orderów"},
    ]}


def test_plan_is_one_entry_per_asset_at_the_row_price():
    plan = build_plan(_result())
    assert len(plan) == 4
    assert {p["asset_id"] for p in plan} == {"A1", "A2", "B1", "A9"}
    assert all(p["price"] == 1160 for p in plan if p["name"] == "Glove Case")


def test_plan_keeps_each_asset_on_its_own_account():
    # Assets are not interchangeable between CSFloat keys; listing B1 through
    # acct_a's client would address an item that account does not own.
    plan = build_plan(_result())
    assert {p["account"] for p in plan if p["asset_id"] == "B1"} == {"acct_b"}
    assert {p["account"] for p in plan if p["asset_id"] in ("A1", "A2", "A9")} == {"acct_a"}


def test_plan_skips_rows_with_no_market():
    # No buy orders means no price to list at -- must never reach the plan.
    assert all(p["name"] != "Bez rynku" for p in build_plan(_result()))


def test_plan_empty_when_nothing_held():
    assert build_plan({"rows": []}) == []


def test_dry_run_sends_nothing():
    # A client of None would explode on any real call; dry-run must not touch it.
    plan = build_plan(_result())
    out = asyncio.run(place_listings([("acct_a", None), ("acct_b", None)],
                                     plan, execute=False))
    assert [r["status"] for r in out] == ["dry-run"] * 4


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok  {name}")
            except AssertionError as err:
                failures += 1
                print(f"FAIL  {name}: {err}")
    print(f"\n{failures} failure(s)")
    raise SystemExit(1 if failures else 0)
