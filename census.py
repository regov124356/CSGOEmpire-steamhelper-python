"""Pre-start census (multi-account, Stage 1). READ-ONLY.

For every configured account, gather what the orchestrator needs to plan the fill:
balance, free inventory space, and outstanding trades — plus a hard pairing sanity
check that the Empire key and the Steam login belong to the SAME account (a mismatch
would let us accept/mark-receive on the wrong account). Accounts are sorted most-free
first (the fill order). No side effects — safe to run any time.

Run standalone to print the table:  python census.py
"""

import asyncio
from dataclasses import dataclass

from accounts import account_id, empire_rl_key
from config_loader import load_config
from csgoempire_client import CSGOEmpireClient
from inventory_cap import IN_FLIGHT_WITHDRAWAL_STATUSES
from logger import logger
from steam_client import (CS2_INVENTORY_CONTEXTS, SteamClient,
                          SteamInventoryRateLimited)
from steam_ratelimit import STEAM_LOGIN_SETTLE, STEAM_PRIO_INVENTORY, STEAM_PRIO_LOGIN

DEFAULT_CAP = 950
# Not-yet-terminal withdrawals the fleet watcher must keep tracking (in-flight, which
# reserve a slot, plus ERROR which is ambiguous — don't assume resolved).
OUTSTANDING_WITHDRAWAL_STATUSES = frozenset(IN_FLIGHT_WITHDRAWAL_STATUSES | {-1})


@dataclass
class AccountCensus:
    account_id: str
    ok: bool
    empire_user_id: int | None = None   # tip target
    steam_id: str | None = None
    balance: int = 0                     # coincents
    inventory: int = 0                   # physical CS2 items (ctx 2+16)
    in_flight: int = 0                   # withdrawals not yet delivered
    free_space: int = 0                  # room to the cap
    outstanding: int = 0                 # trades the watcher must track
    error: str | None = None
    # The live, already-logged-in + pairing-verified SteamClient from the census, handed
    # to the runtime so it REUSES this session instead of logging in a second time (see
    # PLAN_multi_account_fill.md — halves startup logins, avoids login collisions).
    steam: object = None


# ------------------------------------------------------------------ #
# pure helpers (unit-tested)
# ------------------------------------------------------------------ #
def free_space(cap: int, inventory: int, in_flight: int) -> int:
    """Room left to the cap; never negative."""
    return max(0, cap - inventory - in_flight)


def count_statuses(withdrawals: list, statuses) -> int:
    return sum(1 for w in withdrawals if w.get("status") in statuses)


def pairing_ok(empire_steam_id, steam_login_id) -> bool:
    """The Empire account's linked Steam id must equal the configured Steam login."""
    return str(empire_steam_id) == str(steam_login_id)


def sort_census(results: list) -> list:
    """Most free space first; failed accounts (ok=False) sink to the bottom."""
    return sorted(results, key=lambda c: (c.ok, c.free_space), reverse=True)


# ------------------------------------------------------------------ #
# live census
# ------------------------------------------------------------------ #
def _default_steam_factory(user: dict) -> SteamClient:
    s = user["steam"]
    return SteamClient(api_key=s["api_key"], username=s["username"],
                       password=s["password"], steam_guard=s.get("steam_guard_path"))


async def _login(user: dict, steam_rl, factory):
    """Log in off the event loop. With a guardrail: under the fleet-wide login mutex,
    at login priority, then settle before releasing it — the same discipline as
    fleet_run, so census logins can't collide (steampy KeyError 'refresh_token')."""
    if steam_rl is None:
        return await asyncio.to_thread(factory, user)
    async with steam_rl.login_lock:
        await steam_rl.acquire(STEAM_PRIO_LOGIN)
        try:
            return await asyncio.to_thread(factory, user)
        finally:
            await asyncio.sleep(STEAM_LOGIN_SETTLE)


async def _count_inventory(steam, steam_rl) -> int:
    """Steam inventory count through the IP guardrail: one slot per HTTP request,
    honouring (and on a 429 starting) the IP-wide inventory cool-down."""
    if steam_rl is None:
        return await asyncio.to_thread(steam.count_cs2_items)
    wait = steam_rl.inventory_blocked_for()
    if wait > 0:
        raise SteamInventoryRateLimited(
            f"inventory cool-down after Steam 429, {wait / 60:.0f} min left")
    try:
        total = await steam_rl.guard(STEAM_PRIO_INVENTORY, steam.count_cs2_items,
                                     _slots=len(CS2_INVENTORY_CONTEXTS))
    except SteamInventoryRateLimited:
        steam_rl.note_inventory_429()
        raise
    steam_rl.note_inventory_ok()
    return total


async def census_account(user: dict, *, cap: int = DEFAULT_CAP, redis=None,
                         empire=None, steam_rl=None,
                         steam_factory=None) -> AccountCensus:
    """Census one account. If ``empire`` is given, use that persistent client (so its
    metadata read shares the SAME per-account rate-limit bucket as the run's later
    tip/balance reads — avoids a startup 429 from census + runtime double-reading the
    tightly-limited /metadata/socket). Otherwise open an ephemeral client (standalone).
    ``steam_rl`` gates the Steam login + inventory read on the shared IP.

    Never raises for one account's problem: a failed census (including SteamClient's
    sys.exit() on bad credentials) marks just this account not-ok, so one broken
    account can't take the whole fleet down at startup."""
    acct = account_id(user)
    factory = steam_factory or _default_steam_factory
    try:
        steam = await _login(user, steam_rl, factory)
        steam_login_id = await asyncio.to_thread(steam.get_steam_id)

        if empire is not None:
            return await _census_with_client(user, acct, steam, steam_login_id, empire,
                                             cap, steam_rl)
        async with CSGOEmpireClient(user["empire"]["api_key"], redis=redis,
                                    shared_key=empire_rl_key(acct),
                                    warm_bid_connection=False) as own_empire:
            return await _census_with_client(user, acct, steam, steam_login_id,
                                             own_empire, cap, steam_rl)
    except (Exception, SystemExit) as e:   # SteamClient sys.exit()s on bad credentials
        logger.error(f"[census] {acct} failed: {e!r}")
        return AccountCensus(acct, ok=False, error=repr(e))


async def _census_with_client(user, acct, steam, steam_login_id, empire, cap,
                              steam_rl=None) -> AccountCensus:
    meta = await empire.get_metadata()
    u = meta["user"]
    empire_user_id = int(u["id"])
    empire_steam_id = str(u["steam_id"])
    balance = int(u.get("balance", 0))

    if not pairing_ok(empire_steam_id, steam_login_id):
        return AccountCensus(
            acct, ok=False, empire_user_id=empire_user_id, steam_id=empire_steam_id,
            error=(f"pairing mismatch: Empire steam_id {empire_steam_id} != "
                   f"Steam login {steam_login_id}"))

    trades = await empire.get_active_trades()
    wds = trades.get("data", {}).get("withdrawals", [])
    in_flight = count_statuses(wds, IN_FLIGHT_WITHDRAWAL_STATUSES)
    outstanding = count_statuses(wds, OUTSTANDING_WITHDRAWAL_STATUSES)

    inventory = await _count_inventory(steam, steam_rl)
    return AccountCensus(
        acct, ok=True, empire_user_id=empire_user_id, steam_id=empire_steam_id,
        balance=balance, inventory=inventory, in_flight=in_flight,
        free_space=free_space(cap, inventory, in_flight), outstanding=outstanding,
        steam=steam)   # reuse this session in the runtime (no second login)


async def run_census(users: list, *, cap: int = DEFAULT_CAP, redis=None,
                     steam_rl=None) -> list:
    """Census every account. Sequential so the per-account Steam logins/inventory reads
    naturally pace under the shared IP (the orchestrator uses the Steam guardrail too).
    Returns the accounts sorted most-free first."""
    results = []
    for user in users:
        results.append(await census_account(user, cap=cap, redis=redis,
                                            steam_rl=steam_rl))
    return sort_census(results)


def _print_table(results: list) -> None:
    print("=" * 78)
    print(f"{'account':<20} {'ok':<3} {'free':>6} {'inv':>5} {'inflt':>6} "
          f"{'out':>4} {'balance':>10} {'user_id':>10}")
    print("-" * 78)
    for c in results:
        bal = f"{c.balance / 100:.2f}" if c.ok else "-"
        print(f"{c.account_id:<20} {'Y' if c.ok else 'N':<3} {c.free_space:>6} "
              f"{c.inventory:>5} {c.in_flight:>6} {c.outstanding:>4} {bal:>10} "
              f"{c.empire_user_id or '-':>10}")
        if c.error:
            print(f"    ! {c.error}")
    print("=" * 78)


async def _main() -> None:
    data = load_config()
    cap = int(data.get("inventory_cap", {}).get("stop", DEFAULT_CAP))
    from steam_ratelimit import SteamRateLimiter
    results = await run_census(data["users"], cap=cap, steam_rl=SteamRateLimiter())
    _print_table(results)


if __name__ == "__main__":
    asyncio.run(_main())
