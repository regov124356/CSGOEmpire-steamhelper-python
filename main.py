import asyncio
import multiprocessing
import os
import signal
import subprocess
import threading

from dotenv import load_dotenv

# Load .env for native (non-docker) runs. override=False so real env vars set by
# docker compose (DB_HOST=postgres etc.) always win inside a container.
load_dotenv(override=False)

from config_loader import load_config, select_user
from csfloatclient import CSFloatClient
from csgoempire_client import CSGOEmpireClient
from db import DB

from accounts import account_id, empire_rl_key, invcap_snapshot_key
from bidder_main import run_bidder_process
from inventory_cap import InventoryCountPublisher, state_key as invcap_state_key
from logger import logger
from steam_ratelimit import SteamRateLimiter
from price_bus import PricePublisher
from price_service import PriceService
from shared_ratelimit import make_redis
from steam_client import SteamClient
from telegram import Telegram
from trade_bot import TradeBot

# Shared account-wide rate-limit budget (main + bidder combined) and the local
# per-process FALLBACK budgets used only when Redis is down (must stay well under
# the shared cap so the two can't both storm: 40+70 < 110*2). See
# PLAN_shared_ratelimit.md.
SHARED_RL_MAX = 110       # requests / 60s, account-wide via Redis
MAIN_FALLBACK_MAX = 40    # main's local budget on redis-down
BIDDER_FALLBACK_MAX = 70  # bidder's local budget on redis-down

# When the bidder is stopped (Ctrl+C), TradeBot keeps running this long so it can
# still receive a late trade offer — a seller has up to 30 min to send, plus slack.
# Overridable via env (mainly for testing the drain without waiting 33 min).
DRAIN_AFTER_BIDDER_STOP = int(os.environ.get("BIDDER_DRAIN_SECONDS", 33 * 60))


async def run_all():
    # Always runs TradeBot + an isolated bidder process together — that's the only
    # start mode. Trade-bot-only is reached only at runtime, by Ctrl+C draining the
    # bidder.
    data = load_config()
    user = select_user(data["users"])
    # Stable per-account id (namespaces the Empire rate-limit budget etc.). With one
    # account this is just a longer, per-account Redis key; it enables multi-account
    # isolation without changing single-account behaviour. See PLAN_multi_account_fill.md.
    acct_id = account_id(user)

    api_key_float = user["float"]["api_key"]
    api_key_steam = user["steam"]["api_key"]
    username = user["steam"]["username"]
    password = user["steam"]["password"]
    steam_guard_path = user["steam"].get("steam_guard_path")

    bearer_auth = user["empire"]["api_key"]

    t_token = data["telegram"]["token"]
    t_chat_id = data["telegram"]["chat_id"]
    telegram = Telegram(t_token, t_chat_id)

    # Env wins over config.json so a single compose .env drives both the postgres
    # service and the app; config.json stays the source for native (non-docker) runs.
    # Creds fall back to the POSTGRES_* names the postgres image already needs, so
    # .env holds them once (no DB_USER/DB_PASSWORD/DB_NAME duplication). DB_HOST/
    # DB_PORT have no POSTGRES_* equivalent (the container *is* the host).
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

    steam_client = SteamClient(api_key=api_key_steam, username=username, password=password,
                               steam_guard=steam_guard_path)

    # One Redis handle for the SHARED cross-process rate limiter: main + the isolated
    # bidder each build their own handle pointing at the same empire:rl:* keys, so
    # their combined request rate obeys ONE account-wide budget (SHARED_RL_MAX/60s)
    # and a 429 in either process pauses both. On a Redis error each client falls
    # back to a local per-process budget (fallback_max). The bidder builds its own
    # handle in-child (a live connection can't cross the spawn boundary).
    limiter_redis = make_redis(redis_host, redis_port)

    async with CSGOEmpireClient(bearer_auth, redis=limiter_redis,
                                shared_max=SHARED_RL_MAX,
                                fallback_max=MAIN_FALLBACK_MAX,
                                shared_key=empire_rl_key(acct_id),
                                warm_bid_connection=False) as empire, \
            CSFloatClient(api_key_float) as csfloat:
        # One process-local Steam IP guardrail shared by everything that touches Steam
        # (TradeBot + the inventory-cap publisher) — protects the shared IP from the
        # ~6h per-IP 429 block. Steam is main-only, so a single in-process limiter
        # covers the whole IP. See PLAN_multi_account_fill.md.
        steam_rl = SteamRateLimiter()
        bot = TradeBot(steam=steam_client, empire=empire, db=db,
                       telegram=telegram, divider=divider, steam_rl=steam_rl)
        # Publish every refresh to Redis so the isolated bidder reads prices across
        # the process boundary (it seeds its own cache from Redis, then live deltas).
        price_publisher = PricePublisher(host=redis_host, port=redis_port)
        price_service = PriceService(client=csfloat, db=db, divider=divider,
                                     cache=None, publisher=price_publisher)

        # Publishes the authoritative inventory count (Steam ctx 2+16 + in-flight
        # withdrawals) to Redis so the isolated bidder can enforce the item cap.
        # Main owns the Steam client, so the Steam-side count lives here.
        inv_cap_cfg = data.get("inventory_cap", {})
        # Per-account snapshot key so the publisher and this account's bidder share one
        # namespace (harmless with a single account; required once accounts rotate).
        snap_key = invcap_snapshot_key(acct_id)
        inv_publisher = InventoryCountPublisher(
            steam_client, empire, limiter_redis,
            interval=inv_cap_cfg.get("poll_interval_seconds", 300.0),
            key=snap_key, steam_rl=steam_rl)

        tasks = [
            asyncio.ensure_future(bot.run()),
            asyncio.ensure_future(price_service.run()),
            asyncio.ensure_future(inv_publisher.run()),
        ]

        try:
            ctx = multiprocessing.get_context("spawn")
            stop_event = ctx.Event()
            cfg = {
                "empire_key": bearer_auth,
                "account_id": acct_id,
                "shared_max": SHARED_RL_MAX,
                "fallback_max": BIDDER_FALLBACK_MAX,
                "redis_host": redis_host,
                "redis_port": redis_port,
                # Inventory cap (bidder-enforced) + Telegram creds for its pause/
                # resume alerts. cfg must be picklable primitives (spawn boundary).
                "inventory_cap": data.get("inventory_cap", {}),
                "invcap_snapshot_key": snap_key,
                "invcap_state_key": invcap_state_key(snap_key),
                "telegram_token": t_token,
                "telegram_chat_id": t_chat_id,
            }
            proc = ctx.Process(target=run_bidder_process, args=(cfg, stop_event),
                               name="bidder")
            proc.start()
            logger.info(f"[launch] isolated bidder spawned (pid {proc.pid})")
            await _run_with_isolated_bidder(proc, stop_event, tasks)
        finally:
            await price_publisher.close()
            try:
                await limiter_redis.aclose()
            except Exception:
                pass
            await db.close()


async def _shutdown_windows() -> None:
    """Shut the machine down (chosen after the first Ctrl+C). Best-effort."""
    logger.info("[shutdown] shutting down Windows now")
    try:
        subprocess.run(["shutdown", "/s", "/t", "0"], check=False)
    except Exception as e:
        logger.error(f"[shutdown] Windows shutdown command failed: {e}")


async def _ask_shutdown_after_drain() -> bool:
    """Prompt (right after the first Ctrl+C) whether to power off Windows once the
    TradeBot drain finishes. input() runs in a DAEMON thread so it never (a) blocks
    the drain/quit while we wait, nor (b) hangs process exit if left unanswered
    (asyncio.run joins non-daemon executor threads on shutdown). Default = just exit."""
    prompt = ("[shutdown] After the TradeBot drain: [s] shut down Windows, "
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


async def _watch_proc(proc) -> None:
    """Resolve when the child process exits on its own."""
    while proc.is_alive():
        await asyncio.sleep(1)


async def _run_with_isolated_bidder(proc, stop_event, tasks: list) -> None:
    """Supervise the isolated bidder child + main's TradeBot/PriceService tasks.
    First Ctrl+C asks the child to stop (stop_event) and keeps TradeBot draining
    for DRAIN_AFTER_BIDDER_STOP; second Ctrl+C quits now. v1: a child that dies on
    its own is logged, not restarted."""
    loop = asyncio.get_running_loop()
    stop_bidder = asyncio.Event()
    force_quit = asyncio.Event()
    sigint_count = 0
    do_shutdown = False  # set by the post-Ctrl+C prompt; acted on after cleanup

    def _on_sigint(_signum, _frame):
        nonlocal sigint_count
        sigint_count += 1
        loop.call_soon_threadsafe(
            stop_bidder.set if sigint_count == 1 else force_quit.set)

    prev_int = signal.signal(signal.SIGINT, _on_sigint)
    prev_break = (signal.signal(signal.SIGBREAK, _on_sigint)
                  if hasattr(signal, "SIGBREAK") else None)
    stop_wait = asyncio.ensure_future(stop_bidder.wait())
    child_watch = asyncio.ensure_future(_watch_proc(proc))
    try:
        await asyncio.wait([stop_wait, child_watch, *tasks],
                           return_when=asyncio.FIRST_COMPLETED)

        if stop_bidder.is_set():
            logger.info(
                f"[shutdown] Ctrl+C — stopping bidder; TradeBot drains for "
                f"{DRAIN_AFTER_BIDDER_STOP // 60} min (Ctrl+C again to quit now)")
            stop_event.set()
            # Ask CONCURRENTLY with the drain: the 33-min drain and the second-Ctrl+C
            # quit must not wait on the user answering the prompt (an unanswered prompt
            # must never stall the drain or block quit-now).
            ask_task = asyncio.ensure_future(_ask_shutdown_after_drain())
            await asyncio.to_thread(proc.join, 30)
            try:
                await asyncio.wait_for(force_quit.wait(), DRAIN_AFTER_BIDDER_STOP)
                logger.info("[shutdown] second Ctrl+C — quitting now")
            except asyncio.TimeoutError:
                logger.info("[shutdown] drain window elapsed — quitting")
            # Use the choice only if actually answered; unanswered defaults to no shutdown.
            do_shutdown = ask_task.result() if ask_task.done() else False
            ask_task.cancel()
        elif child_watch.done():
            # v1: log-only, no auto-restart (see PLAN_bidder_isolation.md).
            logger.error(f"[bidder-proc] child exited on its own (code "
                         f"{proc.exitcode}); bidder is down until restart")
    finally:
        signal.signal(signal.SIGINT, prev_int)
        if prev_break is not None:
            signal.signal(signal.SIGBREAK, prev_break)
        stop_event.set()
        if proc.is_alive():
            await asyncio.to_thread(proc.join, 10)
            if proc.is_alive():
                proc.terminate()
        for t in (stop_wait, child_watch, *tasks):
            t.cancel()
        results = await asyncio.gather(stop_wait, child_watch, *tasks,
                                       return_exceptions=True)
        for r in results:
            if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
                logger.error(f"[shutdown] task ended with error: {r!r}")

    # After everything is cleaned up, power off if that was chosen post-Ctrl+C.
    if do_shutdown:
        await _shutdown_windows()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    asyncio.run(run_all())
