"""PriceService splits a refresh pass across one worker per CSFloat key."""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))

import asyncio

from price_service import PriceService


async def test_pass_uses_every_key_once_per_item():
    svc = PriceService(client=["k1", "k2"], db=None, divider=1.0)
    seen = []

    async def fake_refresh(item_id, name, client=None):
        seen.append((item_id, client))
        await asyncio.sleep(0.01)          # let the other worker run
        return item_id != 3                 # one failure

    svc._refresh_one = fake_refresh
    errors = await svc._refresh_all([(i, f"n{i}") for i in range(6)])
    assert sorted(i for i, _ in seen) == list(range(6))     # each item exactly once
    assert {c for _, c in seen} == {"k1", "k2"}              # both keys used
    assert errors == 1


async def test_single_client_still_supported():
    svc = PriceService(client="only", db=None, divider=1.0)
    assert svc.clients == ["only"] and svc.client == "only"
