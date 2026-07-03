"""Process-local IP guardrail for all Steam HTTP.

Steam rate-limits the community inventory endpoint per IP (~1 req/4s; a 429 blocks
the IP for ~6h, which would kill trading for EVERY account). The trade-offer Web API
is per-account, but the IP is still the catastrophic failure domain. ALL Steam HTTP
runs in the MAIN process (the bidder has no Steam client), so ONE in-process limiter
covers the whole IP — no cross-process Redis needed. See PLAN_multi_account_fill.md.

steampy is synchronous, so a Steam call is `asyncio.to_thread(steam.method, ...)`.
``SteamRateLimiter.guard`` acquires a priority slot on the event loop first, then
runs the blocking call in a worker thread — keeping call sites a one-liner.
"""

import asyncio

from csgoempire_client import _RateLimiter

# Priorities (lower is served first when the guardrail is saturated).
STEAM_PRIO_ACCEPT = 0      # money action — accept a trade offer, must never wait
STEAM_PRIO_OFFERS = 1      # get_trade_offers / decline (polling)
STEAM_PRIO_INVENTORY = 2   # count_cs2_items (inventory-cap poll)
STEAM_PRIO_LOGIN = 2       # login (rare, startup)

# Guardrail budget: ~1 req/4s average with a small burst tolerance. Generous enough
# that normal sparse usage (a poll every 60-300s, occasional accepts) never waits;
# it only paces an anomalous burst, keeping the IP under Steam's ceiling.
STEAM_RL_MAX = 5
STEAM_RL_WINDOW = 20.0

# Steam LOGINS must be serialized fleet-wide, NOT merely rate-limited: two concurrent
# logins from the same IP collide and steampy fails with KeyError 'refresh_token'
# (seen live with two watchers logging in at once). The token bucket allows a burst, so
# it does not serialize — a dedicated lock does. Space logins by this many seconds so
# Steam settles between them (login attempts are also throttled server-side).
STEAM_LOGIN_SETTLE = 4.0


class SteamRateLimiter:
    def __init__(self, max_requests: int = STEAM_RL_MAX,
                 window: float = STEAM_RL_WINDOW):
        self._rl = _RateLimiter(max_requests, window)
        # Fleet-wide mutex: only ONE Steam login runs at a time (see STEAM_LOGIN_SETTLE).
        self.login_lock = asyncio.Lock()

    async def acquire(self, priority: int = STEAM_PRIO_OFFERS) -> None:
        await self._rl.acquire(priority)

    async def guard(self, priority, fn, *args, **kwargs):
        """Acquire a Steam slot (priority-ordered) then run the blocking steampy call
        in a worker thread."""
        await self._rl.acquire(priority)
        return await asyncio.to_thread(lambda: fn(*args, **kwargs))
