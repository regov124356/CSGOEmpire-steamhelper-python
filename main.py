import asyncio
import multiprocessing
import os
import signal
import subprocess
import threading
from contextlib import AsyncExitStack

from dotenv import load_dotenv

from dash_settings import CONTROL_ACTIONS, CONTROL_KEY, RESTART_EXIT_CODE

# Load .env for native (non-docker) runs. override=False so real env vars set by
# docker compose (DB_HOST=postgres etc.) always win inside a container.
load_dotenv(override=False)

from config_loader import load_config
from csfloatclient import CSFloatClient
from db import DB

from fleet_run import run_fleet
from logger import logger
from steam_ratelimit import SteamRateLimiter
from price_bus import PricePublisher
from price_service import PriceService
from shared_ratelimit import make_redis
from telegram import Telegram

# Shared account-wide rate-limit budget (main + bidder combined) and the local
# per-process FALLBACK budgets used only when Redis is down (must stay well under
# the shared cap so the two can't both storm: 40+70 < 110*2). These are PER ACCOUNT
# (each Empire key namespaces its own empire:rl:<account> budget). See
# PLAN_shared_ratelimit.md.
SHARED_RL_MAX = 110       # requests / 60s, account-wide via Redis
MAIN_FALLBACK_MAX = 40    # main's local budget on redis-down
BIDDER_FALLBACK_MAX = 70  # bidder's local budget on redis-down


async def run_all():
    # Multi-account orchestrated run: census the whole configured fleet, tip the pool
    # onto the most-free account, fill it, rotate on a sustained cap, drain the fleet
    # watcher, exit. A single configured account is just a census of one (no rotation),
    # so this path also covers the old single-account run. See PLAN_multi_account_fill.md.
    data = load_config()
    users = data.get("users") or []
    if not users:
        raise ValueError("config has no users to run")

    t_token = data["telegram"]["token"]
    t_chat_id = data["telegram"]["chat_id"]
    telegram = Telegram(t_token, t_chat_id)

    # Env wins over config.json so a single compose .env drives both the postgres
    # service and the app; config.json stays the source for native (non-docker) runs.
    db_cfg = data.get("db", {})
    db_user = os.environ.get("DB_USER") or os.environ.get("POSTGRES_USER") or db_cfg.get("user")
    db_password = (os.environ.get("DB_PASSWORD") or os.environ.get("POSTGRES_PASSWORD")
                   or db_cfg.get("password"))
    db_database = os.environ.get("DB_NAME") or os.environ.get("POSTGRES_DB") or db_cfg.get("database")
    db_host = os.environ.get("DB_HOST") or db_cfg.get("host")
    db_port = int(os.environ.get("DB_PORT") or db_cfg.get("port", 5432))

    divider = float(data["divider"])
    if divider <= 0:
        # Guard the price math (empire_price = ... / divider): a 0/negative divider
        # would ZeroDivision / mis-price every item, silently starving the bidder.
        raise ValueError(f"config 'divider' must be > 0, got {divider}")

    redis_cfg = data.get("redis", {})
    redis_host = os.environ.get("REDIS_HOST") or redis_cfg.get("host", "127.0.0.1")
    redis_port = int(os.environ.get("REDIS_PORT") or redis_cfg.get("port", 6379))

    db = DB(user=db_user, password=db_password, host=db_host, database=db_database,
            port=db_port)
    await db.connect()

    # One Redis handle for the SHARED cross-process rate limiter; each account's main +
    # bidder clients point at the same empire:rl:<account> keys. The bidder subprocesses
    # build their own handles in-child (a live connection can't cross the spawn boundary).
    limiter_redis = make_redis(redis_host, redis_port)

    # Pricing is ACCOUNT-AGNOSTIC: one global PriceService (one CSFloat key) for the whole
    # fleet, decoupled from which account is trading. It writes valuations to the DB + the
    # Redis price bus; every account's bidder reads the same snapshot. See the plan's
    # Pricing section.
    # Every distinct CSFloat key in the config prices in parallel (each key has its
    # own 200/h /listings budget). sell_report shares the key of the account it runs on.
    float_keys = list(dict.fromkeys(
        (u.get("float") or {}).get("api_key") for u in users
        if (u.get("float") or {}).get("api_key")))
    if not float_keys:
        raise ValueError("config has no CSFloat api_key")

    async with AsyncExitStack() as float_stack:
        csfloats = [await float_stack.enter_async_context(CSFloatClient(k))
                    for k in float_keys]
        logger.info(f"[price] {len(csfloats)} CSFloat key(s) for pricing")
        # One process-local Steam IP guardrail shared by everything that touches Steam
        # across all accounts (per-account publishers + the fleet watcher) — protects
        # the shared IP from the ~6h per-IP 429 block. Steam is main-only.
        steam_rl = SteamRateLimiter()
        price_publisher = PricePublisher(host=redis_host, port=redis_port)
        # Dashboard plumbing (observer only): live settings + event/state bus over
        # the same Redis. Never on a hot path; Redis down = dashboard goes quiet.
        from dash_bus import DashBus
        from dash_settings import SettingsCache
        dash = DashBus(limiter_redis, source="main")
        dash_task = asyncio.ensure_future(dash.run())
        # Market history: every listing the bidder sees -> empire_listings.
        from listing_recorder import ListingRecorder
        recorder_task = asyncio.ensure_future(
            ListingRecorder(redis_host, redis_port, db).run())
        price_service = PriceService(client=csfloats, db=db, divider=divider,
                                     cache=None, publisher=price_publisher,
                                     settings=SettingsCache(limiter_redis),
                                     redis=limiter_redis, dash=dash)
        price_task = asyncio.ensure_future(price_service.run())

        stop = asyncio.Event()
        force_quit = asyncio.Event()
        do_shutdown = False
        restart = False
        try:
            do_shutdown, restart = await _run_fleet_supervised(
                data, db=db, telegram=telegram, divider=divider, steam_rl=steam_rl,
                dash=dash,
                limiter_redis=limiter_redis, redis_host=redis_host, redis_port=redis_port,
                stop=stop, force_quit=force_quit)
        finally:
            price_task.cancel()
            dash_task.cancel()
            recorder_task.cancel()
            await asyncio.gather(price_task, dash_task, recorder_task,
                                 return_exceptions=True)
            await price_publisher.close()
            try:
                await limiter_redis.aclose()
            except Exception:
                pass
            await db.close()

    # After everything is cleaned up, power off if that was chosen post-Ctrl+C.
    if do_shutdown:
        await _shutdown_windows()
    return RESTART_EXIT_CODE if restart else 0


async def _run_fleet_supervised(data, *, db, telegram, divider, steam_rl, limiter_redis,
                                dash=None,
                                redis_host, redis_port, stop, force_quit) -> bool:
    """Install the Ctrl+C handling around the orchestrated fleet run. First Ctrl+C sets
    ``stop`` (halt fills, drain the fleet watcher) and — concurrently, so an unanswered
    prompt never stalls the drain — asks whether to power off after. Second Ctrl+C sets
    ``force_quit`` (abandon the drain, quit now). Returns whether to shut Windows down."""
    loop = asyncio.get_running_loop()
    sigint_count = 0

    def _on_sigint(_signum, _frame):
        nonlocal sigint_count
        sigint_count += 1
        loop.call_soon_threadsafe(stop.set if sigint_count == 1 else force_quit.set)

    prev_int = signal.signal(signal.SIGINT, _on_sigint)
    prev_break = (signal.signal(signal.SIGBREAK, _on_sigint)
                  if hasattr(signal, "SIGBREAK") else None)

    fleet_task = asyncio.ensure_future(run_fleet(
        data, db=db, telegram=telegram, divider=divider, steam_rl=steam_rl,
        limiter_redis=limiter_redis, redis_host=redis_host, redis_port=redis_port,
        shared_max=SHARED_RL_MAX, main_fallback_max=MAIN_FALLBACK_MAX,
        bidder_fallback_max=BIDDER_FALLBACK_MAX, stop=stop, force_quit=force_quit,
        dash=dash))
    stop_wait = asyncio.ensure_future(stop.wait())
    control = {"source": None, "restart": False}
    control_task = asyncio.ensure_future(
        _control_loop(limiter_redis, stop, force_quit, control))
    do_shutdown = False
    try:
        await asyncio.wait([fleet_task, stop_wait], return_when=asyncio.FIRST_COMPLETED)
        if not fleet_task.done():
            if control["source"] == "dashboard":
                # Stop/restart/quit from the dashboard: no console prompt.
                await fleet_task
            else:
                # First Ctrl+C: fills halt and the fleet drains inside run_fleet. Ask
                # about a post-drain shutdown concurrently; a second Ctrl+C sets
                # force_quit -> run_fleet abandons the drain and returns.
                logger.info("[shutdown] Ctrl+C — halting fills, draining the fleet "
                            "(Ctrl+C again to quit now)")
                ask_task = asyncio.ensure_future(_ask_shutdown_after_drain())
                await fleet_task
                do_shutdown = ask_task.result() if ask_task.done() else False
                ask_task.cancel()
    finally:
        control_task.cancel()
        await asyncio.gather(control_task, return_exceptions=True)
        signal.signal(signal.SIGINT, prev_int)
        if prev_break is not None:
            signal.signal(signal.SIGBREAK, prev_break)
        stop_wait.cancel()
        if not fleet_task.done():
            force_quit.set()
            await asyncio.gather(fleet_task, return_exceptions=True)
        else:
            exc = fleet_task.exception()
            if exc is not None:
                logger.error(f"[shutdown] fleet run ended with error: {exc!r}")
        await asyncio.gather(stop_wait, return_exceptions=True)
    return do_shutdown, control["restart"]


async def _control_loop(redis, stop: asyncio.Event, force_quit: asyncio.Event,
                        control: dict, interval: float = 2.0) -> None:
    """Apply bot commands queued by the dashboard (Redis ``dash:control``):
      stop    -> like the first Ctrl+C: halt fills, keep draining open trades
      quit    -> like a second Ctrl+C: stop bidders and exit now
      restart -> stop bidders, exit with RESTART_EXIT_CODE (run.bat relaunches;
                 the new census picks up any open trades)
    Each command is consumed once (GETDEL). Redis errors are ignored."""
    while True:
        await asyncio.sleep(interval)
        try:
            raw = await redis.getdel(CONTROL_KEY)
        except asyncio.CancelledError:
            raise
        except Exception:
            continue
        if not raw:
            continue
        action = raw.decode() if isinstance(raw, bytes) else str(raw)
        if action not in CONTROL_ACTIONS:
            logger.warning(f"[control] ignoring unknown command {action!r}")
            continue
        logger.warning(f"[control] dashboard command: {action}")
        control["source"] = "dashboard"
        if action == "restart":
            control["restart"] = True
        stop.set()
        if action in ("quit", "restart"):
            force_quit.set()


async def _shutdown_windows() -> None:
    """Shut the machine down (chosen after the first Ctrl+C). Best-effort."""
    logger.info("[shutdown] shutting down Windows now")
    try:
        subprocess.run(["shutdown", "/s", "/t", "0"], check=False)
    except Exception as e:
        logger.error(f"[shutdown] Windows shutdown command failed: {e}")


async def _ask_shutdown_after_drain() -> bool:
    """Prompt (right after the first Ctrl+C) whether to power off Windows once the fleet
    drain finishes. input() runs in a DAEMON thread so it never (a) blocks the drain/quit
    while we wait, nor (b) hangs process exit if left unanswered (asyncio.run joins
    non-daemon executor threads on shutdown). Default = just exit."""
    prompt = ("[shutdown] After the fleet drain: [s] shut down Windows, "
              "[Enter] just exit? ")
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()

    def _read():
        try:
            ans = input(prompt)
        except Exception:
            ans = ""
        loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(ans))

    threading.Thread(target=_read, daemon=True).start()
    try:
        ans = await fut
    except asyncio.CancelledError:
        return False
    return ans.strip().lower() == "s"


if __name__ == "__main__":
    import sys
    multiprocessing.freeze_support()
    sys.exit(asyncio.run(run_all()) or 0)
