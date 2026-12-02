"""Unit tests for PriceService.valuation (BO cap + jump guard). Run: python test_price_valuation.py"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


from price_service import PriceService, BO_CAP_FACTOR, MAX_PRICE_JUMP

v = PriceService.valuation


def test_under_one_dollar_uses_buy_order():
    assert v("x", 90, 80) == 80


def test_narrow_spread_keeps_midpoint():
    assert v("x", 1000, 960) == 980                  # midpoint 980 < 960*1.10


def test_wide_spread_capped_at_buy_order_factor():
    # one $50 listing vs a $10 buy order: was 3000 (=$30), now $11
    assert v("x", 5000, 1000) == 1000 * BO_CAP_FACTOR


def test_jump_above_threshold_uses_buy_order():
    prev = 1000
    # BO jumped to 1300: capped midpoint 1400 > prev*1.25 -> BO only this refresh
    assert v("x", 1500, 1300, prev) == 1300


def test_moderate_rise_passes():
    prev = 1000
    assert v("x", 1220, 1180, prev) == 1200          # +20% < +25%


def test_drop_always_applies():
    assert v("x", 600, 500, 1000) == 550


def test_no_previous_price_no_guard():
    assert v("x", 1500, 1300, None) == 1400
    assert v("x", 1500, 1300, 0) == 1400


if __name__ == "__main__":
    tests = [f for k, f in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
