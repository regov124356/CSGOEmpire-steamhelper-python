"""Multi-account fill-and-rotate orchestrator (Stage 4).

Ties the pieces together: census the fleet -> sort most-free first -> tip the whole
coin pool onto the active account -> run its bidder + inventory-cap publisher while
the persistent fleet watcher accepts trades on EVERY account -> rotate the pool to the
next account when the active one is sustainedly capped -> stop starting bidders when no
account has free space (or the pool is spent) -> exit only once the fleet watcher
reports zero outstanding trades everywhere.

This module holds the pure decision logic (fill plan, rotation-signal debounce, terminal
condition, cap-state parsing); the live driver builds on it. See PLAN_multi_account_fill.md.
"""

import asyncio
import json
import time
from dataclasses import dataclass, field

from logger import logger

# A bidder's cap latch must hold this long before the orchestrator rotates the pool —
# guards against a transient latch that the resume hysteresis (< resume) would clear
# (a pending buy that failed/refunded genuinely freed room => keep filling this account).
ROTATE_SUSTAIN_SECONDS = 180.0
# Pool below 1 coin (100 coincents) can't buy anything => terminal. 1 coin = 100 cc.
MIN_POOL_COINCENTS = 100
# Cap-state older than this is "unknown" (the bidder stopped publishing) — never a
# rotation trigger; the orchestrator waits rather than rotate off a possibly-fine account.
CAP_STATE_STALE_TTL = 660.0
# A bidder that died (process exited) or hung (alive but no cap state for
# CAP_STATE_STALE_TTL) is restarted this many times per fill, waiting
# BIDDER_RESTART_DELAY between tries; past that the run gives up (raises) and the fleet
# falls back to alert + drain.
MAX_BIDDER_RESTARTS = 3
BIDDER_RESTART_DELAY = 60.0
# Alert once the bidder has been failing safe (no fresh inventory snapshot => every buy
# blocked) for this long — it will never cap, so the fill silently stalls otherwise.
SNAPSHOT_STALE_ALERT_AFTER = 900.0


def parse_snapshot_fresh(raw):
    """``snapshot_fresh`` from the bidder's cap state: True/False, or None when the
    state is absent/unparseable or predates the field."""
    if raw is None:
        return None
    try:
        val = json.loads(raw).get("snapshot_fresh")
    except (ValueError, AttributeError, TypeError):
        return None
    return None if val is None else bool(val)


def build_plan(census_results: list) -> list:
    """The fill order: accounts that are OK and still have room, already sorted
    most-free-first by the census. Failed accounts and full ones (free_space == 0) are
    dropped — nothing to fill there."""
    return [c for c in census_results if c.ok and c.free_space > 0]


# Don't move the whole pool to another account for a trivial free-space edge: the
# account already holding the pool keeps filling unless another has MORE than this
# many extra free slots (avoids a pointless full-balance tip on every restart).
REBALANCE_FREE_MARGIN = 50


def prefer_funded(plan: list, margin: int = REBALANCE_FREE_MARGIN) -> list:
    """Reorder the fill plan so the account already holding the most coins goes
    first, unless the most-free account beats it by more than ``margin`` slots.
    Only the first pick changes; the rest keep their most-free-first order."""
    if len(plan) < 2:
        return plan
    funded = max(plan, key=lambda h: getattr(h, "balance", 0) or 0)
    best = plan[0]
    if funded is best or (getattr(funded, "balance", 0) or 0) <= 0:
        return plan
    if best.free_space - funded.free_space > margin:
        return plan
    return [funded] + [h for h in plan if h is not funded]


def parse_cap_state(raw, now: float, *, stale_ttl: float = CAP_STATE_STALE_TTL):
    """Decode the bidder's published cap state. Returns (stopped, fresh):
    ``stopped`` is the hysteresis latch, ``fresh`` is False when there's no state or it
    is older than ``stale_ttl``. A stale/absent state is treated as not-stopped so it
    can never trigger a rotation (we only rotate on a CONFIRMED, current cap)."""
    if raw is None:
        return False, False
    try:
        data = json.loads(raw)
        ts = float(data["ts"])
        stopped = bool(data["stopped"])
    except (ValueError, KeyError, TypeError):
        return False, False
    fresh = (now - ts) <= stale_ttl
    return (stopped and fresh), fresh


class CapMonitor:
    """Debounces the active account's cap state into a sustained-rotation decision.

    Fed a ``stopped`` sample each poll; ``should_rotate`` is True only once the latch
    has held continuously for ``sustain`` seconds. Any not-stopped sample resets the
    clock (the account un-capped => keep filling it)."""

    def __init__(self, sustain: float = ROTATE_SUSTAIN_SECONDS):
        self.sustain = sustain
        self._stopped_since = None

    def update(self, stopped: bool, now: float) -> None:
        if stopped:
            if self._stopped_since is None:
                self._stopped_since = now
        else:
            self._stopped_since = None

    def should_rotate(self, now: float) -> bool:
        return (self._stopped_since is not None
                and (now - self._stopped_since) >= self.sustain)

    def reset(self) -> None:
        """Clear the debounce — call after rotating so the next account starts fresh."""
        self._stopped_since = None


def is_terminal(remaining: list, pool_coincents: int, *,
                min_pool: int = MIN_POOL_COINCENTS) -> bool:
    """Stop starting bidders when no fillable account remains OR the pool is spent
    (< 1 coin). (Draining the fleet watcher to 0 outstanding is a separate exit gate.)"""
    return not remaining or pool_coincents < min_pool


# ---------------------------------------------------------------------------- #
# live driver (Stage 4b)
# ---------------------------------------------------------------------------- #
@dataclass
class AccountHandle:
    """Everything the orchestrator needs about one account, resolved by the census.
    The heavy resources (persistent Empire client, Steam factory, bidder cfg) are
    reached through the injected ports, not held here — this stays a plain data record
    so the driver is testable with fakes. ``ok`` + ``free_space`` drive build_plan;
    ``outstanding`` decides whether the account is seeded into the fleet watcher."""
    account_id: str
    empire_user_id: int
    free_space: int
    outstanding: int = 0
    ok: bool = True
    balance: int = 0            # coincents at census (used to skip redundant startup reads)


class Orchestrator:
    """Drives the fill-and-rotate lifecycle over a censused fleet.

    Side effects go through injected async ports so the sequencing is unit-testable:
      - ``tipper(sender, receiver)``  -> TipResult-like (.ok, .skipped, .amount)
      - ``balance_of(handle)``        -> live balance in coincents
      - ``filler.start(handle)`` / ``filler.stop(handle)`` -> spawn/stop that account's
        bidder subprocess + point the inventory-cap publisher at it
      - ``cap_source(handle)``        -> raw Redis cap-state string (or None)
      - ``add_watch(handle)``         -> register the account with the fleet watcher
    ``fleet`` is a FleetWatcher (add / wait_drained / stop / fleet_outstanding).

    Flow: consolidate the whole pool onto each account in most-free-first order, fill it
    until a sustained cap (or an external stop), rotate to the next; then wait for the
    fleet watcher to drain every account before returning. ``stop`` (an asyncio.Event)
    halts starting/continuing fills but still drains outstanding trades."""

    def __init__(self, handles: list, fleet, *, tipper, balance_of, filler,
                 cap_source, add_watch, activate_watch=None, deactivate_watch=None,
                 stop: asyncio.Event | None = None,
                 sustain: float = ROTATE_SUSTAIN_SECONDS, poll_interval: float = 10.0,
                 min_pool: int = MIN_POOL_COINCENTS,
                 cap_stale_ttl: float = CAP_STATE_STALE_TTL,
                 alert=None,
                 max_bidder_restarts: int = MAX_BIDDER_RESTARTS,
                 bidder_restart_delay: float = BIDDER_RESTART_DELAY,
                 snapshot_stale_alert_after: float = SNAPSHOT_STALE_ALERT_AFTER,
                 rebalance_margin: int = REBALANCE_FREE_MARGIN,
                 now_fn=time.time):
        self.handles = handles
        self.fleet = fleet
        self.tipper = tipper
        self.balance_of = balance_of
        self.filler = filler
        self.cap_source = cap_source
        self.add_watch = add_watch
        # Pin an account's watch HOT while it is the active bidder / release it (33-min
        # hot tail then cold) when it rotates off. No-ops if not provided (tests).
        self.activate_watch = activate_watch
        self.deactivate_watch = deactivate_watch
        self.stop = stop or asyncio.Event()
        self.sustain = sustain
        self.poll_interval = poll_interval
        self.min_pool = min_pool
        self.cap_stale_ttl = cap_stale_ttl
        # Sync, fire-and-forget operator alert (Telegram in production); None = log only.
        self.alert = alert
        self.max_bidder_restarts = max_bidder_restarts
        self.bidder_restart_delay = bidder_restart_delay
        self.snapshot_stale_alert_after = snapshot_stale_alert_after
        self.rebalance_margin = rebalance_margin
        self._now = now_fn
        self._watched: set[str] = set()
        self.active_account: str | None = None   # account currently filling

    def _alert(self, message: str) -> None:
        logger.error(f"[orch] {message}")
        if self.alert is not None:
            try:
                self.alert(message)
            except Exception as e:
                logger.error(f"[orch] alert failed: {e!r}")

    def _bidder_alive(self, handle: AccountHandle) -> bool:
        """Ask the filler whether the account's bidder process is still running. A
        filler without the probe (older fakes) is assumed alive."""
        probe = getattr(self.filler, "is_alive", None)
        return True if probe is None else bool(probe(handle))

    async def _sleep_or_stop(self, seconds: float) -> bool:
        """Sleep, waking early on ``stop``. True if stop was requested."""
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return self.stop.is_set()

    # -- watches ---------------------------------------------------------------
    def _ensure_watch(self, handle: AccountHandle, *, hot: bool) -> None:
        """Make sure the account has a LIVE watch. Census-discovered tails are seeded up
        front (COLD); the active account is (also) ensured before it fills. HOT/COLD
        pinning while active is handled separately by activate/deactivate, so this only
        creates the watch.

        A seeded tail that drains to 0 outstanding finishes its watch for good. If the
        pool later rotates onto that account, the old watch is dead — re-add a fresh one,
        otherwise the account would buy for its whole fill with nothing accepting its
        Steam offers or filing disputes."""
        if handle.account_id in self._watched:
            is_watching = getattr(self.fleet, "is_watching", None)
            if is_watching is None or is_watching(handle.account_id):
                return
            logger.info(f"[orch] {handle.account_id} watch had finished — re-adding")
        self.add_watch(handle, hot)
        self._watched.add(handle.account_id)

    def _seed_watches(self) -> None:
        for h in self.handles:
            if h.outstanding > 0:
                self._ensure_watch(h, hot=False)      # tails start cold

    # -- pool movement ---------------------------------------------------------
    async def _consolidate_pool_to(self, target: AccountHandle, *,
                                   use_census: bool = False) -> int:
        """Tip every OTHER account's balance onto ``target`` so it holds the whole
        pool, then return target's balance. In steady single-hop rotation only the
        just-capped account still holds coins (the rest dust-skip); at a spread cold
        start this gathers them all. Tips are idempotent (dust-skip), so a mid-tip
        restart doesn't double-move.

        ``use_census`` (first fill only): trust the census balances instead of live
        metadata reads — skip census-dust senders and, if nothing moved, return the
        target's census balance. This avoids main hitting the tightly-limited
        /metadata/socket at startup (census already read it), leaving that per-account
        budget for the just-spawned bidder's socket auth — which otherwise 429s and
        blocks the account 65s (bidder then sees balance 0 and skips real deals)."""
        tipped = False
        for h in self.handles:
            if h.account_id == target.account_id:
                continue
            if use_census and h.balance < self.min_pool:
                continue                    # census says dust — no live read needed
            try:
                res = await self.tipper(h, target)
                if res.ok and not res.skipped:
                    tipped = True
                    logger.info(f"[orch] tipped {res.amount/100:.2f} C "
                                f"{h.account_id} -> {target.account_id}")
                elif not res.ok:
                    logger.error(f"[orch] tip {h.account_id} -> {target.account_id} "
                                 f"failed: {res.reason}")
            except Exception as e:
                logger.exception(f"[orch] tip {h.account_id} -> {target.account_id} "
                                 f"errored: {e}")
        if use_census and not tipped:
            # Pool already on target; census balance is still fresh (startup) — don't
            # re-read metadata (429-tight, and the bidder needs that budget now).
            return target.balance
        return await self.balance_of(target)

    # -- fill / rotation -------------------------------------------------------
    async def _await_cap_or_stop(self, active: AccountHandle) -> str:
        """Poll the active account's cap state until it is sustainedly capped
        ('capped'), an external stop is requested ('stop'), or the bidder is gone
        ('dead': its process exited, or it published no cap state for
        ``cap_stale_ttl`` — a hung bidder). Also alerts (once per episode) when the
        bidder has been failing safe on a stale inventory snapshot for too long."""
        mon = CapMonitor(self.sustain)
        started = self._now()
        last_fresh = started          # last time we saw a fresh cap state
        snap_stale_since = None
        snap_alerted = False
        while True:
            if self.stop.is_set():
                return "stop"
            if not self._bidder_alive(active):
                logger.error(f"[orch] {active.account_id} bidder process is not running")
                return "dead"
            try:
                raw = await self.cap_source(active)
            except Exception as e:
                # A Redis blip must not abort the whole run. No reading = unknown
                # state, which never triggers a rotation; try again next poll.
                logger.warning(f"[orch] cap state read for {active.account_id} "
                               f"failed: {e!r} — retrying next poll")
                raw = None
            now = self._now()
            stopped, fresh = parse_cap_state(raw, now, stale_ttl=self.cap_stale_ttl)
            if fresh:
                last_fresh = now
            elif now - last_fresh > self.cap_stale_ttl:
                logger.error(f"[orch] {active.account_id} bidder published no cap state "
                             f"for {now - last_fresh:.0f}s — treating it as hung")
                return "dead"
            snap = parse_snapshot_fresh(raw) if fresh else None
            if snap is False:
                if snap_stale_since is None:
                    snap_stale_since = now
                if (not snap_alerted
                        and now - snap_stale_since >= self.snapshot_stale_alert_after):
                    self._alert(f"⚠️ {active.account_id}: bidder blocked for "
                                f"{(now - snap_stale_since) / 60:.0f} min — no fresh "
                                f"inventory snapshot (Steam inventory count failing?)")
                    snap_alerted = True
            elif snap is True:
                if snap_alerted:
                    self._alert(f"✅ {active.account_id}: inventory snapshot fresh again "
                                f"— bidder unblocked")
                snap_stale_since = None
                snap_alerted = False
            mon.update(stopped, now)
            if mon.should_rotate(now):
                logger.info(f"[orch] {active.account_id} capped (sustained "
                            f"{self.sustain:.0f}s) — rotating pool")
                return "capped"
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=self.poll_interval)
                return "stop"
            except asyncio.TimeoutError:
                pass

    async def run(self) -> None:
        plan = prefer_funded(build_plan(self.handles), self.rebalance_margin)
        if plan and plan[0] is not build_plan(self.handles)[0]:
            logger.info(f"[orch] keeping the pool on {plan[0].account_id} (free "
                        f"{plan[0].free_space}) — most-free account is within "
                        f"{self.rebalance_margin} slots, no rebalance tip")
        self._seed_watches()
        if not plan:
            logger.info("[orch] no account has free space — nothing to fill")
        for idx, active in enumerate(plan):
            if self.stop.is_set():
                break
            # First fill trusts census balances (avoid a startup metadata 429 that
            # would stall the bidder); rotations re-read live (census is stale by then).
            pool = await self._consolidate_pool_to(active, use_census=(idx == 0))
            if pool < self.min_pool:
                logger.warning(f"[orch] pool {pool/100:.2f} C < 1 coin after "
                               f"consolidation onto {active.account_id} — done filling")
                break
            self._ensure_watch(active, hot=True)      # active account: prompt acceptance
            if self.activate_watch is not None:
                self.activate_watch(active)           # pin HOT for the whole fill
            self.active_account = active.account_id
            logger.info(f"[orch] filling {active.account_id} "
                        f"(free {active.free_space}, pool {pool/100:.2f} C)")
            try:
                # Inside the try: if start fails half-way (Steam login, pairing check)
                # the finally still stops whatever did start and unpins the watch, so
                # the account can drain instead of staying pinned active forever.
                await self.filler.start(active)
                outcome = await self._fill_until_done(active)
            finally:
                await self.filler.stop(active)
                if self.deactivate_watch is not None:
                    self.deactivate_watch(active)     # rotate off: 33-min hot tail then cold
                self.active_account = None
            if outcome == "stop":
                logger.info("[orch] stop requested — halting fills, draining trades")
                break
        await self._drain_and_exit()

    async def _fill_until_done(self, active: AccountHandle) -> str:
        """Run the active account's fill until capped or stopped, restarting a dead or
        hung bidder up to ``max_bidder_restarts`` times (alerting each time). Raises
        once the budget is spent — the caller's finally stops the filler, and
        run_fleet turns the exception into alert + drain."""
        restarts = 0
        while True:
            outcome = await self._await_cap_or_stop(active)
            if outcome != "dead":
                return outcome
            if restarts >= self.max_bidder_restarts:
                raise RuntimeError(
                    f"bidder for {active.account_id} keeps dying — gave up after "
                    f"{restarts} restart(s)")
            restarts += 1
            self._alert(f"⚠️ {active.account_id}: bidder died/hung — restarting "
                        f"({restarts}/{self.max_bidder_restarts})")
            await self.filler.stop(active)
            if await self._sleep_or_stop(self.bidder_restart_delay):
                return "stop"
            await self.filler.start(active)

    async def _drain_and_exit(self) -> None:
        """Keep the fleet watcher accepting until every account reports 0 outstanding,
        then tear it down. This is the real exit gate — buys made on any account may
        have Steam offers arrive hours later."""
        outstanding = self.fleet.fleet_outstanding()
        logger.info(f"[orch] filling done — draining fleet "
                    f"(outstanding={outstanding})")
        await self.fleet.wait_drained()
        await self.fleet.stop()
        logger.info("[orch] fleet drained — exiting")
