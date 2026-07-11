"""LIVE small-amount tip round-trip (Stage 2 validation). Moves REAL coins but is
NET-ZERO: tips 1 coin A->B, confirms, then tips 1 coin B->A to restore.

Run: python test_tip_small.py
"""

import os as _os, sys as _sys  # test-path bootstrap: put repo root on sys.path
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))


import asyncio

from accounts import account_id, empire_rl_key, fetch_empire_user_id
from config_loader import load_config
from csgoempire_client import CSGOEmpireClient
from tipping import tip_amount_and_confirm, balance_coincents

AMOUNT = 100  # coincents = 1 coin


async def main():
    data = load_config()
    ua, ub = data["users"][0], data["users"][1]

    async with CSGOEmpireClient(ua["empire"]["api_key"],
                                shared_key=empire_rl_key(account_id(ua)),
                                warm_bid_connection=False) as A, \
               CSGOEmpireClient(ub["empire"]["api_key"],
                                shared_key=empire_rl_key(account_id(ub)),
                                warm_bid_connection=False) as B:
        uid_a = await fetch_empire_user_id(A)
        uid_b = await fetch_empire_user_id(B)
        a0 = await balance_coincents(A)
        b0 = await balance_coincents(B)
        print(f"BEFORE: {account_id(ua)}={a0/100:.2f}C (uid {uid_a})  "
              f"{account_id(ub)}={b0/100:.2f}C (uid {uid_b})")

        print(f"\n--> tip {AMOUNT/100:.2f}C  A -> B")
        r1 = await tip_amount_and_confirm(A, B, uid_b, AMOUNT)
        print(f"    {r1}")
        assert r1.ok, "A->B tip not confirmed"

        print(f"\n<-- tip {AMOUNT/100:.2f}C  B -> A (restore)")
        r2 = await tip_amount_and_confirm(B, A, uid_a, AMOUNT)
        print(f"    {r2}")
        assert r2.ok, "B->A restore tip not confirmed"

        a1 = await balance_coincents(A)
        b1 = await balance_coincents(B)
        print(f"\nAFTER:  {account_id(ua)}={a1/100:.2f}C  {account_id(ub)}={b1/100:.2f}C")
        print(f"net change: A={ (a1-a0)/100:+.2f}C  B={(b1-b0)/100:+.2f}C")
        assert a1 == a0 and b1 == b0, "NOT net-zero — investigate!"
        print("\nOK — round-trip confirmed, net-zero.")


if __name__ == "__main__":
    asyncio.run(main())
