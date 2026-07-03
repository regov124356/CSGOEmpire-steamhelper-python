"""Account identity helpers for the multi-account fill-and-rotate design
(see PLAN_multi_account_fill.md, Stage 0).

A stable per-account id derived from config is used to namespace everything that
must not be shared across accounts: the Empire rate-limit budget, the inventory-cap
snapshot, log files, and Telegram tags. The id comes from the Steam username (stable
+ human-readable) and is sanitised so it's safe in a Redis key / log filename.

The Empire user_id (the tip target) is NOT here — it needs a live metadata call and
is fetched at census via ``fetch_empire_user_id``.
"""

import re

_SAFE = re.compile(r"[^a-z0-9_-]+")


def account_id(user: dict) -> str:
    """Stable, sanitised id for a configured account, from its Steam username.

    Lowercased, with any character outside ``[a-z0-9_-]`` collapsed to ``_`` so it
    is safe as a Redis key segment and a log-file suffix."""
    name = (user.get("steam", {}) or {}).get("username") or ""
    name = name.strip().lower()
    if not name:
        raise ValueError("account has no steam.username to derive an id from")
    return _SAFE.sub("_", name).strip("_") or "account"


def empire_rl_key(acct_id: str) -> str:
    """Per-account Empire rate-limit prefix. Both a given account's main-side client
    and its bidder client must pass the SAME key so they coordinate one account-wide
    budget; different accounts get different keys so a 429 on one can't pause another."""
    return f"empire:rl:{acct_id}"


def invcap_snapshot_key(acct_id: str) -> str:
    """Per-account inventory-cap snapshot key, so an account's bidder never reads a
    stale count left by a different account during a rotation handoff."""
    return f"empire:invcap:{acct_id}"


async def fetch_empire_user_id(empire) -> int:
    """The account's Empire user id (the tip target), read from live metadata."""
    meta = await empire.get_metadata()
    return int(meta["user"]["id"])
