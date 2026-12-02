"""Inventory cap — never let the account hit Steam's ~1000-item CS2 limit (going
over blocks incoming trades / risks a perma ban).

Split across the two processes:

- ``InventoryCountPublisher`` runs in MAIN (which owns the Steam client). Every
  ``interval`` it computes the authoritative base count and writes it to Redis:

      base = steam_total(ctx 2 + 16)  +  in-flight Empire withdrawals

  Steam is the source of truth because Empire's inventory API only sees context 2
  and misses the bulk of items in context 16 (see steam_client.count_cs2_items).
  In-flight withdrawals are items already won on Empire but not yet delivered into
  the Steam inventory, so they must be reserved on top of the physical count.

- ``InventoryCap`` runs in the BIDDER. It reads that base from Redis and adds its
  own live terms before every NEW acquisition:

      used = base(redis) + pending_delta(local buys since last snapshot)
                         + winning_bids_held(auctions we hold the top bid on)

Bias everywhere is to OVER-count (a won bid briefly counts as both a held bid and,
after the next snapshot, an in-flight withdrawal). Over-counting only stops us
earlier — the safe direction for a perma-ban risk. Fail-safe: no snapshot / a
stale snapshot => block. Hysteresis: stop at ``stop``, resume below ``resume``.

See PLAN_inventory_cap.md.
"""

import asyncio
import json
import time

from logger import logger

REDIS_KEY = "empire:invcap:snapshot"  # JSON {"base": int, "ts": epoch_seconds}


def state_key(snapshot_key: str) -> str:
    """Redis key for the bidder's published cap STATE (used/stopped), derived from the
    per-account snapshot key. The orchestrator reads it to detect a sustained cap and
    rotate the pool. Distinct from the snapshot key (which carries the main-published
    base count the bidder consumes)."""
    return f"{snapshot_key}:state"

# Withdrawal statuses meaning "item won on Empire but NOT yet in the Steam
# inventory" — each reserves a future slot, so count it on top of the physical
# Steam count. Delivered (1/6/13) already show up in the Steam count; dead ones
# (7/8/9/10/14/15) yield no item. Disputed (11) hasn't been received and may still
# resolve to a delivery, so count it (safe over-count).
IN_FLIGHT_WITHDRAWAL_STATUSES = frozenset({0, 2, 3, 4, 5, 11})


# ---------------------------------------------------------------------------- #
# MAIN side: compute the authoritative base and publish to Redis
# ---------------------------------------------------------------------------- #
class InventoryCountPublisher:
    def __init__(self, steam, empire, redis, *, interval: float = 300.0,
                 key: str = REDIS_KEY, steam_rl=None, label: str = ""):
        self.steam = steam
        self.empire = empire
        self.redis = redis
        self.interval = interval
        self.key = key
        # Process-local Steam IP guardrail (shared with TradeBot). None -> no throttling.
        self.steam_rl = steam_rl
        # Account tag for logs (which account's inventory this publishes).
        self._tag = f"[invcap:{label}]" if label else "[invcap]"

    async def publish_once(self) -> None:
        # Steam count is blocking (requests) — off the event loop, gated by the Steam
        # IP guardrail when configured.
        if self.steam_rl is not None:
            from steam_ratelimit import STEAM_PRIO_INVENTORY
            from steam_client import CS2_INVENTORY_CONTEXTS, SteamInventoryRateLimited
            wait = self.steam_rl.inventory_blocked_for()
            if wait > 0:
                # IP-wide cool-down after a 429 (maybe hit by another account): don't
                # touch the endpoint. Snapshot goes stale -> bidder fails safe.
                raise SteamInventoryRateLimited(
                    f"inventory cool-down after Steam 429, {wait / 60:.0f} min left")
            try:
                # One slot per HTTP request (a page per CS2 context), not per call.
                steam_total = await self.steam_rl.guard(
                    STEAM_PRIO_INVENTORY, self.steam.count_cs2_items,
                    _slots=len(CS2_INVENTORY_CONTEXTS))
            except SteamInventoryRateLimited:
                self.steam_rl.note_inventory_429()
                raise
            self.steam_rl.note_inventory_ok()
        else:
            steam_total = await asyncio.to_thread(self.steam.count_cs2_items)
        trades = await self.empire.get_active_trades()
        withdrawals = trades.get("data", {}).get("withdrawals", [])
        pending = sum(1 for w in withdrawals
                      if w.get("status") in IN_FLIGHT_WITHDRAWAL_STATUSES)
        base = int(steam_total) + pending
        await self.redis.set(self.key, json.dumps({"base": base, "ts": time.time()}))
        logger.info(f"{self._tag} published: steam_total={steam_total} "
                    f"pending_withdrawals={pending} base={base}")

    async def run(self) -> None:
        """Publish loop. On error, DON'T write a new snapshot so its timestamp goes
        stale and the bidder's fail-safe blocks acquisitions."""
        while True:
            try:
                await self.publish_once()
            except Exception as e:
                logger.error(f"{self._tag} publish failed: {e} — snapshot will go stale")
            await asyncio.sleep(self.interval)


# ---------------------------------------------------------------------------- #
# BIDDER side: read the base and gate new acquisitions
# ---------------------------------------------------------------------------- #
class InventoryCap:
    def __init__(self, redis, *, stop: int = 950, resume: int = 940,
                 poll_interval: float = 5.0, stale_ttl: float = 660.0,
                 telegram=None, key: str = REDIS_KEY, state_key: str | None = None,
                 label: str = ""):
        if resume >= stop:
            raise ValueError(f"resume ({resume}) must be < stop ({stop})")
        self.redis = redis
        # Account tag prefixed onto Telegram alerts so a multi-account fleet's cap
        # pause/resume messages say WHICH account (unactionable otherwise).
        self.label = label
        self.stop = stop
        self.resume = resume
        self.poll_interval = poll_interval
        self.stale_ttl = stale_ttl
        self.telegram = telegram
        self.key = key
        # Where to publish this bidder's cap STATE for the orchestrator's rotation
        # signal. None -> don't publish (single-account run doesn't rotate).
        self.state_key = state_key

        self._base = 0
        self._snapshot_ts = 0.0          # publisher epoch of the last read snapshot
        self._last_ts_seen = 0.0         # to detect a fresh snapshot (reset delta)
        self._pending_delta = 0          # local buys since the last fresh snapshot
        self._stopped = False            # hysteresis latch
        self._last_used = 0              # last computed used(), for state publishing
        self._stale_warned = False
        self._alert_tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ #
    # read snapshot from Redis
    # ------------------------------------------------------------------ #
    async def refresh(self) -> None:
        raw = await self.redis.get(self.key)
        if raw is None:
            return  # no snapshot yet -> leave stale -> fail-safe blocks
        data = json.loads(raw)
        ts = float(data["ts"])
        # A newer snapshot already reflects everything committed up to its time, so
        # drop the local delta we were carrying on top of the previous one.
        if ts > self._last_ts_seen:
            self._pending_delta = 0
            self._last_ts_seen = ts
        self._base = int(data["base"])
        self._snapshot_ts = ts

    async def run(self) -> None:
        while True:
            try:
                await self.refresh()
                await self._publish_state()
            except Exception as e:
                logger.error(f"[invcap] snapshot read failed: {e} — may go stale")
            await asyncio.sleep(self.poll_interval)

    async def _publish_state(self) -> None:
        """Publish the last-known cap state (used + hysteresis latch) so the
        orchestrator can detect a sustained cap and rotate the pool. Uses the value
        cached by the most recent ``allow_new`` — no hot-path I/O. No-op if no
        ``state_key`` (single-account run)."""
        if self.state_key is None:
            return
        # snapshot_fresh=False means the bidder is failing safe (blocking every buy)
        # because the inventory publisher stopped feeding it — the orchestrator alerts
        # on a sustained False instead of waiting forever for a cap that can't come.
        await self.redis.set(self.state_key, json.dumps(
            {"used": self._last_used, "stopped": self._stopped, "ts": time.time(),
             "snapshot_fresh": not self._is_stale()}))

    # ------------------------------------------------------------------ #
    # accounting + gate
    # ------------------------------------------------------------------ #
    def note_acquired(self, n: int = 1) -> None:
        """Record a buy-now win committed since the last snapshot (buys never enter
        _my_bids, so winning_bids_held won't reflect them until the next snapshot's
        in-flight withdrawals do)."""
        self._pending_delta += n

    def used(self, winning_bids_held: int) -> int:
        return self._base + self._pending_delta + winning_bids_held

    def _is_stale(self) -> bool:
        return (self._snapshot_ts == 0.0
                or (time.time() - self._snapshot_ts) > self.stale_ttl)

    def allow_new(self, winning_bids_held: int) -> bool:
        """True if a NEW acquisition is allowed. Fail-safe: no/stale snapshot =>
        block. Hysteresis: block at/over ``stop`` until it falls below ``resume``."""
        if self._is_stale():
            if not self._stale_warned:
                logger.warning("[invcap] no fresh inventory snapshot — failing safe, "
                               "blocking new bids/buys until one arrives")
                self._stale_warned = True
            return False
        self._stale_warned = False

        u = self.used(winning_bids_held)
        self._last_used = u          # cache for the orchestrator's state publish (no hot-path I/O)
        if self._stopped:
            if u < self.resume:
                self._stopped = False
                self._alert(f"✅ Inventory back under {self.resume} (now {u}) — "
                            f"bidding/buying resumed")
                logger.info(f"[invcap] resumed — used={u} < resume={self.resume}")
        else:
            if u >= self.stop:
                self._stopped = True
                self._alert(f"⛔ Inventory cap {self.stop} reached (now {u}) — "
                            f"bidding/buying paused to stay under Steam's item limit")
                logger.warning(f"[invcap] STOP — used={u} >= stop={self.stop}")
        return not self._stopped

    # ------------------------------------------------------------------ #
    # alerts
    # ------------------------------------------------------------------ #
    def _alert(self, message: str) -> None:
        if self.telegram is None:
            return
        if self.label:
            message = f"[{self.label}] {message}"
        task = asyncio.create_task(self.telegram.send_message(message))
        self._alert_tasks.add(task)
        task.add_done_callback(self._alert_tasks.discard)
