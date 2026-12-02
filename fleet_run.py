"""Live wiring for the multi-account fill-and-rotate orchestrator (Stage 4c).

Turns the censused fleet into the concrete async ports the Orchestrator drives:

- a persistent per-account Empire client (its own rate-limit budget);
- ONE bound Steam session per account, shared by the inventory-cap publisher and the
  fleet watcher and serialized by a threading.Lock (``LockedSteam``) so the count and
  the accept never touch the same steampy ``requests.Session`` concurrently — lighter on
  the shared IP than two sessions (the per-IP community-inventory 429 lasts ~6h);
- a ``BidderFiller`` that, per active account, logs in Steam (also verifying the pairing
  before any buy), starts the inventory-cap publisher, and spawns the account's isolated
  bidder subprocess;
- ``tipper`` / ``balance_of`` / ``cap_source`` readers over the persistent clients + Redis.

``run_fleet`` assembles these, runs the Orchestrator under a stop/force-quit supervisor
(1st Ctrl+C in main => stop fills + drain the fleet watcher; 2nd => abandon the drain and
quit), and tears everything down. See PLAN_multi_account_fill.md.
"""

import asyncio
import multiprocessing
import threading
import time
import traceback
from types import SimpleNamespace
from contextlib import AsyncExitStack

from accounts import account_id, empire_rl_key, invcap_snapshot_key
from bidder_main import run_bidder_process
from census import census_account, sort_census
from csgoempire_client import CSGOEmpireClient
from inventory_cap import InventoryCountPublisher, state_key as invcap_state_key
from logger import logger
from orchestrator import (Orchestrator, AccountHandle, ROTATE_SUSTAIN_SECONDS,
                          REBALANCE_FREE_MARGIN)
from steam_ratelimit import STEAM_PRIO_LOGIN, STEAM_LOGIN_SETTLE
from tipping import tip_full_balance, balance_coincents
from trade_bot import TradeBot, empire_token_loop
from watcher import AccountWatch, FleetWatcher, HOT_DURATION, _default_steam_factory


# Empire throttles GET /metadata/socket to ~2 per 20s per account (server-side,
# shared by main and the bidder process); wait this long after main's last read.
METADATA_WINDOW = 21.0


class LockedSteam:
    """Transparent proxy that serializes every call to one account's steampy client
    behind a threading.Lock, so the publisher's inventory count and the watcher's
    get-offers/accept (each run in a worker thread) never hit the shared
    ``requests.Session`` at the same time."""

    def __init__(self, steam, lock: threading.Lock):
        self._steam = steam
        self._lock = lock

    def __getattr__(self, name):
        attr = getattr(self._steam, name)
        if not callable(attr):
            return attr

        def wrapped(*a, **kw):
            with self._lock:
                return attr(*a, **kw)

        return wrapped


class AccountRuntime:
    """Per-account resources: the persistent Empire client + a lazily-logged-in, bound,
    lock-serialized Steam session. The Steam login is deferred until something actually
    needs it (the publisher at fill start, or the watcher on a status-5/11 trade)."""

    def __init__(self, user: dict, empire, census, steam_rl, *, factory=None):
        self.user = user
        self.account_id = census.account_id
        self.empire = empire
        self.empire_user_id = census.empire_user_id
        self.expected_steam_id = str(census.steam_id)
        self.census = census
        # Last-known balance in coincents (census, then tips / live reads) — shown
        # on the dashboard for accounts that aren't bidding (no metadata polling).
        self.known_balance = getattr(census, "balance", None)
        # When main last hit GET /metadata/socket for this account (census just did,
        # via this same client). The bidder's socket auth needs that endpoint too,
        # and Empire allows only ~2 per 20s per account across BOTH processes.
        self.metadata_reads: list[float] = [time.time()]
        self.steam_rl = steam_rl
        self.snapshot_key = invcap_snapshot_key(self.account_id)
        self.state_key = invcap_state_key(self.snapshot_key)
        self._factory = factory or _default_steam_factory
        self._steam_lock = threading.Lock()
        self._build = asyncio.Lock()
        # Reuse the census's already-logged-in + pairing-verified session (no second
        # login). Only a fresh/failed census would leave this None -> lazy login below.
        pre = getattr(census, "steam", None)
        self._steam = LockedSteam(pre, self._steam_lock) if pre is not None else None
        if self._steam is not None:
            logger.info(f"[fleet] reusing census Steam session for {self.account_id}")

    def note_metadata(self, n: int = 1) -> None:
        now = time.time()
        self.metadata_reads = [t for t in self.metadata_reads
                               if now - t < METADATA_WINDOW] + [now] * n

    def metadata_wait(self) -> float:
        """Seconds until at most one main-side read remains in the window, so the
        bidder's own read is the 2nd — within Empire's allowance."""
        now = time.time()
        recent = sorted(t for t in self.metadata_reads if now - t < METADATA_WINDOW)
        if len(recent) <= 1:
            return 0.0
        return recent[-2] + METADATA_WINDOW - now

    async def get_steam(self):
        """Log in this account's Steam once (serialized fleet-wide, pairing-checked),
        returning a lock-wrapped client shared by the publisher and the watcher."""
        async with self._build:
            if self._steam is not None:
                return self._steam
            raw = await self._login_with_retry()
            got = str(raw.get_steam_id())
            if got != self.expected_steam_id:
                raise RuntimeError(
                    f"[fleet] Steam pairing mismatch for {self.account_id}: expected "
                    f"{self.expected_steam_id}, logged in as {got} — refusing to trade "
                    f"on the wrong account")
            self._steam = LockedSteam(raw, self._steam_lock)
            logger.info(f"[fleet] Steam session ready for {self.account_id} ({got})")
            return self._steam

    async def _login_with_retry(self, attempts: int = 3, retry_delay: float = 5.0):
        """Log in under the fleet-wide login mutex so no two accounts log in at once
        (concurrent logins collide -> steampy KeyError 'refresh_token'). Space logins by
        STEAM_LOGIN_SETTLE inside the lock, and retry a few times since Steam login can
        transiently fail even serialized."""
        lock = self.steam_rl.login_lock if self.steam_rl is not None else None
        last = None
        for i in range(1, attempts + 1):
            if lock is not None:
                async with lock:
                    await self.steam_rl.acquire(STEAM_PRIO_LOGIN)
                    try:
                        return await asyncio.to_thread(self._factory, self.user)
                    except Exception as e:
                        last = e
                        logger.warning(f"[fleet] Steam login {i}/{attempts} for "
                                       f"{self.account_id} failed: {e!r}")
                    finally:
                        # Space the NEXT login (fleet-wide) — held inside the lock.
                        await asyncio.sleep(STEAM_LOGIN_SETTLE)
            else:
                return await asyncio.to_thread(self._factory, self.user)
            if i < attempts:
                await asyncio.sleep(retry_delay)
        raise RuntimeError(f"[fleet] Steam login failed for {self.account_id} after "
                           f"{attempts} attempts: {last!r}")


class BidderFiller:
    """Starts/stops one account's fill: its inventory-cap publisher + isolated bidder
    subprocess. Only the ACTIVE account has these running; rotating off stops them while
    the fleet watcher keeps accepting that account's outstanding trades."""

    def __init__(self, runtimes: dict, *, spawn_cfg: dict, redis, steam_rl,
                 inv_cap_cfg: dict):
        self.runtimes = runtimes
        self.spawn_cfg = spawn_cfg
        self.redis = redis
        self.steam_rl = steam_rl
        self.inv_cap_cfg = inv_cap_cfg
        self._ctx = multiprocessing.get_context("spawn")
        self._procs: dict = {}        # account_id -> (proc, stop_event)
        self._publishers: dict = {}   # account_id -> asyncio.Task

    async def start(self, handle) -> None:
        rt = self.runtimes[handle.account_id]
        # Steam up front: the publisher needs it to count inventory, and this verifies
        # the pairing BEFORE the bidder buys anything on this account.
        steam = await rt.get_steam()
        pub = InventoryCountPublisher(
            steam, rt.empire, self.redis,
            interval=self.inv_cap_cfg.get("poll_interval_seconds", 300.0),
            key=rt.snapshot_key, steam_rl=self.steam_rl, label=rt.account_id)
        self._publishers[rt.account_id] = asyncio.ensure_future(pub.run())

        # Let main's recent /metadata/socket reads (census, tip balance checks) age
        # out of Empire's ~2-per-20s window first, else the bidder's socket auth 429s
        # and the whole account is blocked for 65s (seen on every tipped start).
        wait = rt.metadata_wait()
        if wait > 0:
            logger.info(f"[fleet] {rt.account_id}: waiting {wait:.0f}s for the "
                        f"metadata rate window before starting the bidder")
            await asyncio.sleep(wait)

        cfg = dict(self.spawn_cfg)
        cfg.update({
            "empire_key": rt.user["empire"]["api_key"],
            "account_id": rt.account_id,
            "inventory_cap": self.inv_cap_cfg,
            "invcap_snapshot_key": rt.snapshot_key,
            "invcap_state_key": rt.state_key,
        })
        stop_event = self._ctx.Event()
        proc = self._ctx.Process(target=run_bidder_process, args=(cfg, stop_event),
                                 name=f"bidder-{rt.account_id}")
        proc.start()
        self._procs[rt.account_id] = (proc, stop_event)
        rt.note_metadata(1)   # bidder's socket auth reads it
        logger.info(f"[fleet] bidder spawned for {rt.account_id} (pid {proc.pid})")

    async def stop(self, handle) -> None:
        await self._stop_id(handle.account_id)

    def is_alive(self, handle) -> bool:
        """True while the account's bidder subprocess is running. The orchestrator
        polls this so a crashed bidder gets restarted instead of leaving the pool idle
        (a dead bidder never publishes a cap, so the fill would never rotate)."""
        pair = self._procs.get(handle.account_id)
        return pair is not None and pair[0].is_alive()

    async def _stop_id(self, aid: str) -> None:
        pair = self._procs.pop(aid, None)
        if pair is not None:
            proc, stop_event = pair
            stop_event.set()
            if proc.is_alive():
                await asyncio.to_thread(proc.join, 30)
                if proc.is_alive():
                    proc.terminate()
            logger.info(f"[fleet] bidder stopped for {aid}")
        task = self._publishers.pop(aid, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def shutdown_all(self) -> None:
        """Best-effort teardown of any bidder/publisher still running (force quit)."""
        for aid in list(self._procs.keys()) + \
                [a for a in self._publishers if a not in self._procs]:
            await self._stop_id(aid)


async def _publish_fleet_state(dash, orch, runtimes, filler, watches, steam_rl,
                               interval: float = 5.0) -> None:
    """Every few seconds publish fleet-wide state for the dashboard: which account
    is filling, each bidder's liveness, each trade watcher's cadence, and the Steam
    inventory cool-down. Pure reads of in-memory state — no API calls."""
    while True:
        try:
            now = time.time()
            accounts = []
            for aid, rt in runtimes.items():
                w = watches.get(aid)
                watch = None
                if w is not None:
                    watch = {"active": w.active, "outstanding": w.outstanding,
                             "done": w.done, "next_tick_in": None}
                accounts.append({
                    "id": aid, "active": aid == orch.active_account,
                    "bidder_alive": filler.is_alive(SimpleNamespace(account_id=aid))
                    if aid == orch.active_account else None,
                    "balance": (rt.known_balance / 100
                                if rt.known_balance is not None else None),
                    "watch": watch})
            stopping = orch.stop.is_set()
            phase = ("draining" if stopping else
                     "filling" if orch.active_account else "idle")
            dash.set_state("fleet", {
                "updated": now, "active_account": orch.active_account,
                "phase": phase, "stopping": stopping,
                "steam_inventory_cooldown_s":
                    steam_rl.inventory_blocked_for() if steam_rl else 0,
                "accounts": accounts})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[fleet] dashboard state publish failed: {e!r}")
        await asyncio.sleep(interval)


def _telegram_alerter(telegram):
    """Sync fire-and-forget alert callable for the Orchestrator (None if no Telegram).
    Holds strong refs to the send tasks — asyncio keeps only weak ones."""
    if telegram is None:
        return None
    pending: set = set()

    def alert(message: str) -> None:
        task = asyncio.ensure_future(telegram.send_message(message))
        pending.add(task)
        task.add_done_callback(pending.discard)
    return alert


def _token_getter(rt: "AccountRuntime", steam_rl):
    """Async callable returning this account's current Steam access token for Empire.
    Reading it can trigger a Steam re-login (SteamClient refreshes a near-expiry token
    on access), so it runs under the fleet-wide login mutex + login priority: two
    accounts re-logging in at once collide (steampy KeyError 'refresh_token')."""
    async def get_token():
        steam = await rt.get_steam()
        if steam_rl is None:
            return await asyncio.to_thread(steam.get_access_token)
        async with steam_rl.login_lock:
            await steam_rl.acquire(STEAM_PRIO_LOGIN)
            return await asyncio.to_thread(steam.get_access_token)
    return get_token


async def _drain_after_crash(exc: BaseException, fleet, filler, telegram,
                             force_quit: asyncio.Event) -> None:
    """The orchestrator died with an exception. Make it loud (log + Telegram), stop all
    buying, then KEEP the fleet watcher accepting/disputing until every account drains
    (or a second Ctrl+C) — tearing the watchers down right away would leave every
    outstanding trade unattended."""
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    logger.error(f"[fleet] orchestrator crashed — stopping bidders, draining "
                 f"trades:\n{tb}")
    await filler.shutdown_all()
    if telegram is not None:
        # Awaited (bounded) rather than fire-and-forget: if the fleet is already
        # drained run_fleet returns at once and a background send would be cancelled.
        # The per-account watches are their own tasks and keep accepting meanwhile.
        try:
            await asyncio.wait_for(telegram.send_message(
                f"⚠️ Fleet orchestrator crashed: {exc!r}\n"
                f"Buying stopped; still accepting trades until drained. "
                f"Restart the bot."), timeout=60)
        except Exception as e:
            logger.error(f"[fleet] crash alert not sent: {e!r}")
    drain = asyncio.ensure_future(fleet.wait_drained())
    fq = asyncio.ensure_future(force_quit.wait())
    try:
        await asyncio.wait([drain, fq], return_when=asyncio.FIRST_COMPLETED)
        if drain.done():
            logger.info("[fleet] fleet drained after orchestrator crash")
        else:
            logger.info("[fleet] force quit — abandoning post-crash drain")
    finally:
        for t in (drain, fq):
            t.cancel()
        await asyncio.gather(drain, fq, return_exceptions=True)


def _find_user(users: list, acct_id: str) -> dict:
    for u in users:
        if account_id(u) == acct_id:
            return u
    raise KeyError(f"no configured user maps to account id {acct_id!r}")


def _make_ports(runtimes: dict, fleet: FleetWatcher, filler: BidderFiller, redis, *,
                db, telegram, divider, steam_rl):
    """Bind the Orchestrator's async ports to the live runtimes + shared resources."""

    async def tipper(sender, receiver):
        s = runtimes[sender.account_id]
        r = runtimes[receiver.account_id]
        try:
            res = await tip_full_balance(s.empire, r.empire, r.empire_user_id)
        finally:
            # tip_full_balance reads the sender once and the receiver before and
            # after (polling) — count the receiver as a burst.
            s.note_metadata(1)
            r.note_metadata(2)
        if getattr(res, "ok", False) and not getattr(res, "skipped", False):
            # Dashboard's last-known balances (no extra metadata reads).
            s.known_balance = 0
            if r.known_balance is not None:
                r.known_balance += res.amount
        return res

    async def balance_of(handle):
        rt = runtimes[handle.account_id]
        try:
            bal = await balance_coincents(rt.empire)
        finally:
            rt.note_metadata(1)
        rt.known_balance = bal
        return bal

    async def cap_source(handle):
        return await redis.get(runtimes[handle.account_id].state_key)

    watches: dict = {}   # account_id -> AccountWatch (for hot-promotion on activation)

    def add_watch(handle, hot):
        rt = runtimes[handle.account_id]
        bot = TradeBot(steam=None, empire=rt.empire, db=db, telegram=telegram,
                       divider=divider, steam_rl=steam_rl, label=rt.account_id)

        async def ensure_steam():
            bot.steam = await rt.get_steam()

        # Hot = start in the fast-acceptance window (active account); cold = a
        # census-discovered tail that has been idle, poll it slowly.
        left_at = time.time() if hot else time.time() - HOT_DURATION - 1
        watch = AccountWatch(rt.account_id, bot, ensure_steam, left_at=left_at)
        watches[rt.account_id] = watch
        fleet.add(watch)

    add_watch.watches = watches   # read-only view for the dashboard publisher

    def activate_watch(handle):
        """The account is now the active bidder — pin its watch HOT for the whole fill
        (it buys continuously, so accept promptly), regardless of the 33-min window."""
        w = watches.get(handle.account_id)
        if w is not None and not w.active:
            w.active = True
            w.wake()      # apply the hot cadence now, not after its current cold sleep
            logger.info(f"[fleet] {handle.account_id} watch active — hot while filling")

    def deactivate_watch(handle):
        """The account rotated off — release the hot pin and start the 33-min hot tail
        (left_at=now) so recent sends are still caught, then it relaxes to cold."""
        w = watches.get(handle.account_id)
        if w is not None and w.active:
            w.active = False
            w.left_at = time.time()
            logger.info(f"[fleet] {handle.account_id} watch off — hot tail 33m then cold")

    return tipper, balance_of, cap_source, add_watch, activate_watch, deactivate_watch


async def run_fleet(data: dict, *, db, telegram, divider, steam_rl, limiter_redis,
                    redis_host: str, redis_port: int, shared_max: int,
                    main_fallback_max: int, bidder_fallback_max: int,
                    stop: asyncio.Event, force_quit: asyncio.Event,
                    dash=None) -> None:
    """Census the fleet, orchestrate the fill-and-rotate, drain, and tear down.

    Shared infra (db, redis, telegram, price service, Steam guardrail) is built by the
    caller and passed in; per-account Empire clients are opened here for the run's
    lifetime. ``stop`` halts starting/continuing fills and drains outstanding trades;
    ``force_quit`` abandons the drain and quits now."""
    inv_cap_cfg = data.get("inventory_cap", {})
    orch_cfg = data.get("orchestrator", {})
    cap = int(inv_cap_cfg.get("stop", 950))

    async with AsyncExitStack() as stack:
        # Open a persistent Empire client per configured user FIRST, then census THROUGH
        # it — so census's metadata read and the run's later tip/balance reads share ONE
        # per-account rate-limit bucket. Census + a fresh runtime client double-reading
        # the tightly-limited /metadata/socket was 429-ing the whole account for 65s.
        user_empires: list = []   # (user, persistent empire client)
        for user in data["users"]:
            aid = account_id(user)
            empire = await stack.enter_async_context(CSGOEmpireClient(
                user["empire"]["api_key"], redis=limiter_redis, shared_max=shared_max,
                fallback_max=main_fallback_max, shared_key=empire_rl_key(aid),
                warm_bid_connection=False))
            user_empires.append((user, empire))

        census: list = []
        for user, empire in user_empires:
            census.append(await census_account(user, cap=cap, redis=limiter_redis,
                                               empire=empire, steam_rl=steam_rl))
        census = sort_census(census)

        ok = [c for c in census if c.ok]
        for c in census:
            if not c.ok:
                logger.error(f"[fleet] skipping {c.account_id}: {c.error}")
        if not ok:
            logger.error("[fleet] no usable account after census — aborting")
            return
        logger.info("[fleet] census: " + ", ".join(
            f"{c.account_id} free={c.free_space} out={c.outstanding} "
            f"bal={c.balance/100:.2f}C" for c in ok))

        empire_by_acct = {account_id(u): e for u, e in user_empires}
        runtimes: dict = {}
        handles: list = []
        for c in ok:
            user = _find_user(data["users"], c.account_id)
            runtimes[c.account_id] = AccountRuntime(
                user, empire_by_acct[c.account_id], c, steam_rl)
            handles.append(AccountHandle(c.account_id, c.empire_user_id, c.free_space,
                                         outstanding=c.outstanding, balance=c.balance))

        fleet = FleetWatcher()
        spawn_cfg = {
            "shared_max": shared_max,
            "fallback_max": bidder_fallback_max,
            "redis_host": redis_host,
            "redis_port": redis_port,
            "telegram_token": data.get("telegram", {}).get("token"),
            "telegram_chat_id": data.get("telegram", {}).get("chat_id"),
        }
        filler = BidderFiller(runtimes, spawn_cfg=spawn_cfg, redis=limiter_redis,
                              steam_rl=steam_rl, inv_cap_cfg=inv_cap_cfg)
        tipper, balance_of, cap_source, add_watch, activate_watch, deactivate_watch = \
            _make_ports(runtimes, fleet, filler, limiter_redis,
                        db=db, telegram=telegram, divider=divider, steam_rl=steam_rl)

        orch = Orchestrator(
            handles, fleet, tipper=tipper, balance_of=balance_of, filler=filler,
            cap_source=cap_source, add_watch=add_watch, activate_watch=activate_watch,
            deactivate_watch=deactivate_watch, stop=stop,
            alert=_telegram_alerter(telegram),
            sustain=float(orch_cfg.get("rotate_sustain_seconds", ROTATE_SUSTAIN_SECONDS)),
            poll_interval=float(orch_cfg.get("cap_poll_seconds", 10.0)),
            rebalance_margin=int(orch_cfg.get("rebalance_free_margin",
                                              REBALANCE_FREE_MARGIN)))

        # Keep every account's Steam access token alive on Empire for the whole run
        # (bidding, filling and the drain). Was TradeBot.run()'s job in the old
        # single-account main; the fleet only calls check_once, so it ran nowhere.
        token_tasks = [asyncio.ensure_future(empire_token_loop(
                           rt.empire, _token_getter(rt, steam_rl),
                           logger.prefixed(f"token:{aid}")))
                       for aid, rt in runtimes.items()]
        if dash is not None:
            token_tasks.append(asyncio.ensure_future(_publish_fleet_state(
                dash, orch, runtimes, filler, add_watch.watches, steam_rl)))
        run_task = asyncio.ensure_future(orch.run())
        fq_task = asyncio.ensure_future(force_quit.wait())
        try:
            await asyncio.wait([run_task, fq_task], return_when=asyncio.FIRST_COMPLETED)
            if force_quit.is_set() and not run_task.done():
                logger.info("[fleet] force quit — abandoning drain, stopping bidders")
                run_task.cancel()
                await asyncio.gather(run_task, return_exceptions=True)
            elif run_task.done() and not run_task.cancelled() \
                    and run_task.exception() is not None:
                await _drain_after_crash(run_task.exception(), fleet, filler,
                                         telegram, force_quit)
        finally:
            for t in (fq_task, *token_tasks):
                t.cancel()
            await asyncio.gather(fq_task, *token_tasks, return_exceptions=True)
            await filler.shutdown_all()
            await fleet.stop()
