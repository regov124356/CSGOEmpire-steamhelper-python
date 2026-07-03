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

import json
from dataclasses import dataclass

# A bidder's cap latch must hold this long before the orchestrator rotates the pool —
# guards against a transient latch that the resume hysteresis (< resume) would clear
# (a pending buy that failed/refunded genuinely freed room => keep filling this account).
ROTATE_SUSTAIN_SECONDS = 180.0
# Pool below 1 coin (100 coincents) can't buy anything => terminal. 1 coin = 100 cc.
MIN_POOL_COINCENTS = 100
# Cap-state older than this is "unknown" (the bidder stopped publishing) — never a
# rotation trigger; the orchestrator waits rather than rotate off a possibly-fine account.
CAP_STATE_STALE_TTL = 660.0


def build_plan(census_results: list) -> list:
    """The fill order: accounts that are OK and still have room, already sorted
    most-free-first by the census. Failed accounts and full ones (free_space == 0) are
    dropped — nothing to fill there."""
    return [c for c in census_results if c.ok and c.free_space > 0]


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
