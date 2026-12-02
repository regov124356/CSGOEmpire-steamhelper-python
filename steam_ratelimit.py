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
import time

from csgoempire_client import _RateLimiter
from logger import logger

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

# After an inventory 429 the IP is throttled for hours. Stop hitting the inventory
# endpoint (fleet-wide: it is the same IP) for this long, doubling on each repeat 429
# up to the max; one probe per cool-down tells us when it has lifted.
INVENTORY_429_BACKOFF_MIN = 15 * 60.0
INVENTORY_429_BACKOFF_MAX = 2 * 3600.0


class SteamRateLimiter:
    def __init__(self, max_requests: int = STEAM_RL_MAX,
                 window: float = STEAM_RL_WINDOW, *, clock=time.monotonic):
        self._rl = _RateLimiter(max_requests, window)
        # Fleet-wide mutex: only ONE Steam login runs at a time (see STEAM_LOGIN_SETTLE).
        self.login_lock = asyncio.Lock()
        self._clock = clock
        self._inv_blocked_until = 0.0
        self._inv_backoff = INVENTORY_429_BACKOFF_MIN

    async def acquire(self, priority: int = STEAM_PRIO_OFFERS) -> None:
        await self._rl.acquire(priority)

    async def guard(self, priority, fn, *args, _slots: int = 1, **kwargs):
        """Acquire ``_slots`` Steam slots (priority-ordered) then run the blocking
        steampy call in a worker thread. Pass ``_slots`` > 1 for a call that makes
        several HTTP requests (e.g. one inventory page per CS2 context), so the
        guardrail counts real requests, not calls."""
        for _ in range(max(1, _slots)):
            await self._rl.acquire(priority)
        return await asyncio.to_thread(lambda: fn(*args, **kwargs))

    # -- inventory endpoint cool-down (IP-wide) ------------------------------------
    def inventory_blocked_for(self) -> float:
        """Seconds left in the inventory cool-down (0 = free to call)."""
        return max(0.0, self._inv_blocked_until - self._clock())

    def note_inventory_429(self) -> float:
        """Steam throttled the inventory endpoint: start (or extend) the IP-wide
        cool-down. Returns its length in seconds."""
        wait = self._inv_backoff
        self._inv_blocked_until = self._clock() + wait
        self._inv_backoff = min(self._inv_backoff * 2, INVENTORY_429_BACKOFF_MAX)
        logger.error(f"[steam-rl] inventory 429 — IP throttled; no inventory calls "
                     f"for {wait / 60:.0f} min")
        return wait

    def note_inventory_ok(self) -> None:
        """A successful inventory read: reset the cool-down escalation."""
        self._inv_backoff = INVENTORY_429_BACKOFF_MIN
