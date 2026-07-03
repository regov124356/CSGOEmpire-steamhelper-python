"""Fleet trade-watcher for the multi-account fill (Stage 3).

Persistent, fleet-wide trade acceptance: trades don't stop when a bidder rotates off
an account (a buy-now's Steam offer can arrive up to 12h later; a dispute can resolve
any time), so acceptance must keep running for EVERY account with outstanding trades,
until fleet-wide outstanding == 0. Each account is a bound (empire, steam) pair —
never crossed. See PLAN_multi_account_fill.md.

This module holds the pure decision logic (status classification, nearest expiry,
adaptive cadence); the live per-account driving + the FleetWatcher manager build on it.
"""

from trade_bot import DISPUTE_THRESHOLD_SECONDS

# --- withdrawal status sets (see the plan's "Watcher status handling") -----------
# Needs a Steam session NOW: a Steam offer is sent (5) or a dispute is open (11).
ACTIONABLE_STATUSES = frozenset({5, 11})
# Pre-send: exists but no Steam offer yet -> poll Empire only, no Steam login.
PRESEND_STATUSES = frozenset({0, 2, 3, 4})
# Still-tracked (not terminal): pre-send + actionable + ambiguous ERROR(-1).
OUTSTANDING_STATUSES = frozenset(PRESEND_STATUSES | ACTIONABLE_STATUSES | {-1})

# --- cadence constants -----------------------------------------------------------
HOT_DURATION = 33 * 60      # after a bidder leaves, poll hot for this long
HOT_INTERVAL = 90.0         # hot cadence (fast auction sends land within ~30 min)
COLD_INTERVAL = 30 * 60.0   # cold cadence for the long buy-now tail
DISPUTE_INTERVAL = 60.0     # tight cadence once inside a withdrawal's dispute window
MIN_SLEEP = 5.0             # never busy-loop


def is_outstanding(status) -> bool:
    return status in OUTSTANDING_STATUSES


def needs_steam(withdrawals) -> bool:
    """True if any outstanding withdrawal is actionable (status 5/11) — i.e. a Steam
    session is required. Otherwise (all pre-send) an Empire poll suffices."""
    return any(w.get("status") in ACTIONABLE_STATUSES for w in withdrawals)


def outstanding_count(withdrawals) -> int:
    return sum(1 for w in withdrawals if w.get("status") in OUTSTANDING_STATUSES)


def nearest_expiry(withdrawals):
    """Soonest ``metadata.expires_at`` (epoch seconds) among OUTSTANDING withdrawals,
    or None. Drives the dispute-deadline cadence floor."""
    expiries = []
    for w in withdrawals:
        if w.get("status") not in OUTSTANDING_STATUSES:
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
                    min_sleep: float = MIN_SLEEP) -> float:
    """Seconds to sleep before the next poll of an account.

    Tiered: hot right after the bidder leaves, cold in the tail — but a HARD floor so
    a dispute deadline is never missed. A withdrawal can be disputed only within
    ``dispute_threshold`` (~9 min) of its expiry; so if a nearest expiry exists, don't
    sleep past when that window opens, and once inside it poll tightly."""
    sleep = hot_interval if in_hot_phase else cold_interval
    if nearest_exp is not None:
        window_opens_in = (nearest_exp - dispute_threshold) - now
        if window_opens_in <= 0:
            # inside the dispute window (or past) -> poll tightly to catch it in time
            sleep = min(sleep, dispute_interval)
        else:
            # wake as the window opens, never later than the tier interval
            sleep = min(sleep, window_opens_in)
    return max(min_sleep, sleep)
