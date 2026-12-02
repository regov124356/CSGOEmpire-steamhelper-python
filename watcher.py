"""Fleet trade-watcher for the multi-account fill (Stage 3).

Persistent, fleet-wide trade acceptance: trades don't stop when a bidder rotates off
an account (a buy-now's Steam offer can arrive up to 12h later; a dispute can resolve
any time), so acceptance must keep running for EVERY account with outstanding trades,
until fleet-wide outstanding == 0. Each account is a bound (empire, steam) pair —
never crossed. See PLAN_multi_account_fill.md.

This module holds the pure decision logic (status classification, nearest expiry,
adaptive cadence); the live per-account driving + the FleetWatcher manager build on it.
"""

import asyncio
import time

from logger import logger
from steam_client import SteamClient
from steam_ratelimit import STEAM_PRIO_LOGIN
from trade_bot import DISPUTE_THRESHOLD_SECONDS

# --- withdrawal status sets (see the plan's "Watcher status handling") -----------
# Needs a Steam session NOW: a Steam offer is sent (5) or a dispute is open (11).
ACTIONABLE_STATUSES = frozenset({5, 11})
# Pre-send: exists but no Steam offer yet -> poll Empire only, no Steam login.
PRESEND_STATUSES = frozenset({0, 2, 3, 4})
# Still-tracked (not terminal): pre-send + actionable + ambiguous ERROR(-1).
OUTSTANDING_STATUSES = frozenset(PRESEND_STATUSES | ACTIONABLE_STATUSES | {-1})
# Only a SENT (5) withdrawal still carries a dispute DEADLINE to beat: TradeBot files a
# dispute within DISPUTE_THRESHOLD of its expiry, and only if it isn't already disputed.
# An already-DISPUTED (11) withdrawal has no deadline left (dispute filed, resolution is
# server-side), so it must NOT drag the cadence tight — a dispute-only account polls at
# its normal tier (a cold tail stays 30 min; the active bidder stays hot on its own tier,
# since the floor only ever tightens, never slows).
DISPUTE_DEADLINE_STATUSES = frozenset({5})

# --- cadence constants -----------------------------------------------------------
HOT_DURATION = 33 * 60      # after a bidder leaves, poll hot for this long
HOT_INTERVAL = 90.0         # hot cadence (fast auction sends land within ~30 min)
COLD_INTERVAL = 30 * 60.0   # cold cadence for the long buy-now tail
DISPUTE_INTERVAL = 60.0     # tight cadence once inside a withdrawal's dispute window
# Cap for a cold account that still has a trade in flight (pre-send or SENT): the
# seller may send the Steam offer any time in its ~12h buy-now window, and an offer
# left unaccepted for 30 min can be cancelled by the seller. An Empire poll is cheap;
# Steam is only touched once something is actionable.
PENDING_INTERVAL = 5 * 60.0
MIN_SLEEP = 5.0             # never busy-loop

# Statuses that make a cold account poll at PENDING_INTERVAL (not DISPUTED 11 nor
# ERROR -1: nothing more is going to arrive for those).
PENDING_STATUSES = frozenset(PRESEND_STATUSES | {5})


def has_pending(withdrawals) -> bool:
    """True if a withdrawal still waits on the seller or on our accept."""
    return any(w.get("status") in PENDING_STATUSES for w in withdrawals)


def is_outstanding(status) -> bool:
    return status in OUTSTANDING_STATUSES


def needs_steam(withdrawals) -> bool:
    """True if any outstanding withdrawal is actionable (status 5/11) — i.e. a Steam
    session is required. Otherwise (all pre-send) an Empire poll suffices."""
    return any(w.get("status") in ACTIONABLE_STATUSES for w in withdrawals)


def outstanding_count(withdrawals) -> int:
    return sum(1 for w in withdrawals if w.get("status") in OUTSTANDING_STATUSES)


def nearest_expiry(withdrawals):
    """Soonest ``metadata.expires_at`` (epoch seconds) among withdrawals that still have
    a dispute DEADLINE — i.e. SENT (5), NOT already-disputed (11) nor pre-send. Or None.
    Drives the dispute-deadline cadence floor; an account whose only outstanding items
    are disputes (11) therefore returns None here and polls at its normal tier (a
    non-bidding tail = cold 30 min)."""
    expiries = []
    for w in withdrawals:
        if w.get("status") not in DISPUTE_DEADLINE_STATUSES:
            continue
        exp = (w.get("metadata") or {}).get("expires_at")
        if exp is not None:
            expiries.append(int(exp))
    return min(expiries) if expiries else None


def next_poll_delay(now: float, in_hot_phase: bool, nearest_exp, *,
                    hot_interval: float = HOT_INTERVAL,
                    cold_interval: float = COLD_INTERVAL,
                    dispute_threshold: float = DISPUTE_THRESHOLD_SECONDS,
                    dispute_interval: float = DISPUTE_INTERVAL,
                    min_sleep: float = MIN_SLEEP,
                    pending: bool = False,
                    pending_interval: float = PENDING_INTERVAL) -> float:
    """Seconds to sleep before the next poll of an account.

    Tiered: hot right after the bidder leaves, cold in the tail — but a HARD floor so
    a dispute deadline is never missed. A withdrawal can be disputed only within
    ``dispute_threshold`` (~9 min) of its expiry; so if a nearest expiry exists, don't
    sleep past when that window opens, and once inside it poll tightly."""
    sleep = hot_interval if in_hot_phase else cold_interval
    if pending:
        sleep = min(sleep, pending_interval)
    if nearest_exp is not None:
        window_opens_in = (nearest_exp - dispute_threshold) - now
        if window_opens_in <= 0:
            # inside the dispute window (or past) -> poll tightly to catch it in time
            sleep = min(sleep, dispute_interval)
        else:
            # wake as the window opens, never later than the tier interval
            sleep = min(sleep, window_opens_in)
    return max(min_sleep, sleep)


# ---------------------------------------------------------------------------- #
# per-account watch + fleet manager (Stage 3c)
# ---------------------------------------------------------------------------- #
class AccountWatch:
    """Watches ONE account's outstanding trades until they drain to 0.

    Bound to a single account's TradeBot (its own empire+steam pair). Steam is LAZY:
    each tick polls Empire (`_fetch_withdrawals`) and only calls `ensure_steam` +
    `check_once` when a withdrawal is actionable ({5,11}). The account is `done` once
    it has 0 outstanding withdrawals. `left_at` is when the bidder left the account
    (drives the hot cadence phase); pass an old value for census-discovered tails so
    they start cold.
    """

    def __init__(self, account_id: str, tradebot, ensure_steam, *, left_at=None,
                 active: bool = False):
        self.account_id = account_id
        self.bot = tradebot                 # needs _fetch_withdrawals + check_once
        self.ensure_steam = ensure_steam    # async, idempotent: log in + set bot.steam
        self.left_at = time.time() if left_at is None else left_at
        # While ``active`` (the account is the current bidder) the watch is PINNED hot —
        # it buys continuously, so accept its offers promptly the whole time. On rotate-off
        # active is cleared and left_at reset to now, giving a 33-min hot tail then cold.
        self.active = active
        self.outstanding: int | None = None
        self._nearest = None
        self._pending = False
        self.done = False
        # Set by wake(): cuts the current sleep short so a cadence change (e.g. the
        # account just became the active bidder) applies NOW, not after a cold sleep.
        self._wake = asyncio.Event()

    def wake(self) -> None:
        """Interrupt the current sleep and tick right away. Call after changing
        ``active``: without it a watch that last ticked while cold keeps sleeping up
        to COLD_INTERVAL (30 min) even though it is now pinned hot — long enough for a
        freshly SENT offer to run into its dispute window (seen live 2026-12-02)."""
        self._wake.set()

    async def _sleep(self, stop: asyncio.Event, timeout: float) -> None:
        """Sleep up to ``timeout``, returning early on stop or wake()."""
        waiters = [asyncio.ensure_future(stop.wait()),
                   asyncio.ensure_future(self._wake.wait())]
        try:
            await asyncio.wait(waiters, timeout=timeout,
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
        self._wake.clear()

    async def tick(self) -> None:
        withdrawals = await self.bot._fetch_withdrawals()
        if needs_steam(withdrawals):
            await self.ensure_steam()
            await self.bot.check_once(withdrawals)   # accept/dispute the {5,11}
        self.outstanding = outstanding_count(withdrawals)
        self._nearest = nearest_expiry(withdrawals)
        self._pending = has_pending(withdrawals)
        # `done` is the terminal drain condition for a TAIL account. The ACTIVE bidder
        # keeps creating new trades, so outstanding==0 on it is transient (it just
        # started, or momentarily between buys) — NOT terminal. Marking it done would
        # kill acceptance for the whole fill (the watch exits and never sees the SENT
        # offers the bidder produces seconds later). Only a rotated-off / cold tail
        # (active=False) may reach done.
        if self.outstanding == 0 and not self.active:
            self.done = True

    def next_delay(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        in_hot = self.active or (now - self.left_at) < HOT_DURATION
        return next_poll_delay(now, in_hot, self._nearest, pending=self._pending)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set() and not self.done:
            try:
                await self.tick()
            except Exception as e:
                logger.exception(f"[watch:{self.account_id}] tick failed: {e}")
            if self.done:
                break
            await self._sleep(stop, self.next_delay())
        logger.info(f"[watch:{self.account_id}] stopped "
                    f"(outstanding={self.outstanding}, done={self.done})")


class FleetWatcher:
    """Runs an AccountWatch per account; exits when the whole fleet has drained."""

    def __init__(self):
        self._watches: dict[str, AccountWatch] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._stop = asyncio.Event()

    def add(self, watch: AccountWatch) -> None:
        """Start watching an account. Re-adding an account whose previous watch already
        finished (drained -> done, task exited) replaces it with the new one; re-adding
        one that is still running is ignored, so an account never has two watches
        accepting the same offers."""
        if self.is_watching(watch.account_id):
            logger.warning(f"[fleet] {watch.account_id} already has a live watch — "
                           f"not adding a second one")
            return
        self._watches[watch.account_id] = watch
        self._tasks[watch.account_id] = asyncio.ensure_future(watch.run(self._stop))

    def is_watching(self, account_id: str) -> bool:
        """True while the account has a live watch (task still running, not done). A
        drained tail's watch exits for good, so the account must be re-added before it
        can accept offers again (e.g. when the pool later rotates onto it)."""
        task = self._tasks.get(account_id)
        watch = self._watches.get(account_id)
        return (task is not None and not task.done()
                and watch is not None and not watch.done)

    def fleet_outstanding(self) -> int:
        return sum((w.outstanding or 0) for w in self._watches.values())

    def all_drained(self) -> bool:
        return all(w.done for w in self._watches.values()) if self._watches else True

    async def wait_drained(self, poll: float = 5.0) -> None:
        """Block until every account has drained (outstanding == 0)."""
        while not self.all_drained():
            await asyncio.sleep(poll)

    async def stop(self) -> None:
        self._stop.set()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)


def _default_steam_factory(user: dict):
    s = user["steam"]
    return SteamClient(api_key=s["api_key"], username=s["username"],
                       password=s["password"], steam_guard=s.get("steam_guard_path"))


class LazySteam:
    """Idempotent lazy Steam login for one account's watch. Logs in only when first
    needed (a status-5/11 trade), gated by the Steam IP guardrail at login priority,
    and enforces the pairing guard: the logged-in Steam id MUST equal the account's
    census-verified Empire steam_id, else it aborts (never accept on the wrong
    account). On success it attaches the client to the account's TradeBot."""

    def __init__(self, user: dict, bot, expected_steam_id, *, steam_rl=None,
                 factory=None):
        self.user = user
        self.bot = bot
        self.expected_steam_id = str(expected_steam_id)
        self.steam_rl = steam_rl
        self._factory = factory or _default_steam_factory
        self._done = False

    async def __call__(self) -> None:
        if self._done:
            return
        if self.steam_rl is not None:
            await self.steam_rl.acquire(STEAM_PRIO_LOGIN)
        steam = await asyncio.to_thread(self._factory, self.user)
        got = str(steam.get_steam_id())
        if got != self.expected_steam_id:
            raise RuntimeError(
                f"[watch] Steam pairing mismatch: expected {self.expected_steam_id}, "
                f"logged in as {got} — refusing to accept on the wrong account")
        self.bot.steam = steam
        self._done = True
        logger.info(f"[watch] Steam session ready for {got}")
