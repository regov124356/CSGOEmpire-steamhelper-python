import argparse
import asyncio
import multiprocessing
import os
import signal

from dotenv import load_dotenv

# Load .env for native (non-docker) runs. override=False so real env vars set by
# docker compose (DB_HOST=postgres etc.) always win inside a container.
load_dotenv(override=False)

from config_loader import load_config, select_user
from csfloatclient import CSFloatClient
from csgoempire_client import CSGOEmpireClient
from db import DB

from bidder_main import run_bidder_process
from bidding_bot import BiddingBot
from logger import logger
from price_bus import PricePublisher
from price_cache import PriceCache
from price_service import PriceService
from steam_client import SteamClient
from telegram import Telegram
from trade_bot import TradeBot

# When the bidder is stopped (Ctrl+C), TradeBot keeps running this long so it can
# still receive a late trade offer — a seller has up to 30 min to send, plus slack.
# Overridable via env (mainly for testing the drain without waiting 33 min).
DRAIN_AFTER_BIDDER_STOP = int(os.environ.get("BIDDER_DRAIN_SECONDS", 33 * 60))


async def run_all(isolated: bool = False):
    # The bidder always runs alongside TradeBot. Trade-bot-only is never a start
    # mode — it's only reached at runtime by Ctrl+C draining the bidder.
    data = load_config()
    user = select_user(data["users"])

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

    redis_cfg = data.get("redis", {})
    redis_host = os.environ.get("REDIS_HOST") or redis_cfg.get("host", "127.0.0.1")
    redis_port = int(os.environ.get("REDIS_PORT") or redis_cfg.get("port", 6379))

    db = DB(user=db_user, password=db_password, host=db_host, database=db_database,
            port=db_port)
    await db.connect()

    steam_client = SteamClient(api_key=api_key_steam, username=username, password=password,
                               steam_guard=steam_guard_path)

    # In isolated mode the bidder runs in its own process with its own client, so
    # main's client only serves TradeBot -> its rate-limit slice is 40/60s. In the
    # in-process modes one client (default 120/60s) is shared by TradeBot + bidder.
    main_max_requests = 40 if isolated else 120
    async with CSGOEmpireClient(bearer_auth, max_requests=main_max_requests) as empire, \
            CSFloatClient(api_key_float) as csfloat:
        bot = TradeBot(steam=steam_client, empire=empire, db=db,
                       telegram=telegram, divider=divider)
        # In-process price mirror only matters when the bidder runs in-process; in
        # isolated mode the child seeds its own cache from Redis instead.
        price_cache = None if isolated else PriceCache()
        # Publish every refresh to Redis so an isolated bidder can read prices
        # across the process boundary. Harmless (best-effort) in the other modes.
        price_publisher = PricePublisher(host=redis_host, port=redis_port)
        price_service = PriceService(client=csfloat, db=db, divider=divider,
                                     cache=price_cache, publisher=price_publisher)

        tasks = [
            asyncio.ensure_future(bot.run()),
            asyncio.ensure_future(price_service.run()),
        ]

        try:
            if isolated:
                ctx = multiprocessing.get_context("spawn")
                stop_event = ctx.Event()
                cfg = {
                    "empire_key": bearer_auth,
                    "max_requests": 80,
                    "redis_host": redis_host,
                    "redis_port": redis_port,
                }
                proc = ctx.Process(target=run_bidder_process, args=(cfg, stop_event),
                                   name="bidder")
                proc.start()
                logger.info(f"[launch] isolated bidder spawned (pid {proc.pid})")
                await _run_with_isolated_bidder(proc, stop_event, tasks)
                return

            # Seed already-priced items so the bidder isn't blind until PriceService
            # finishes its first refresh pass (~14 min for the full set).
            warm_rows = await db.get_all_item_prices()
            price_cache.warm(warm_rows)
            priced = sum(1 for _, p, ts in warm_rows if p is not None and ts is not None)
            logger.info(f"[cache] warmed {priced}/{len(warm_rows)} items from DB")
            bidder = BiddingBot(empire=empire, cache=price_cache)
            bidder_task = asyncio.ensure_future(bidder.run())
            tasks.append(bidder_task)

            await _run_with_graceful_bidder(bidder, tasks)
        finally:
            await price_publisher.close()
            await db.close()


async def _run_with_graceful_bidder(bidder: BiddingBot, tasks: list) -> None:
    """Run until Ctrl+C. First Ctrl+C stops the bidder and keeps TradeBot
    running for DRAIN_AFTER_BIDDER_STOP; a second Ctrl+C quits immediately.

    Uses signal.signal (not loop.add_signal_handler, which is unavailable on
    Windows) so the same code path works on every platform. SIGBREAK (Ctrl+Break,
    Windows only) is treated the same as SIGINT.
    """
    loop = asyncio.get_running_loop()
    stop_bidder = asyncio.Event()
    force_quit = asyncio.Event()
    sigint_count = 0

    def _on_sigint(_signum, _frame):
        nonlocal sigint_count
        sigint_count += 1
        loop.call_soon_threadsafe(
            stop_bidder.set if sigint_count == 1 else force_quit.set)

    prev_int = signal.signal(signal.SIGINT, _on_sigint)
    prev_break = (signal.signal(signal.SIGBREAK, _on_sigint)
                  if hasattr(signal, "SIGBREAK") else None)
    stop_wait = asyncio.ensure_future(stop_bidder.wait())
    try:
        # Wake on the first Ctrl+C, or if any task dies on its own.
        await asyncio.wait([stop_wait, *tasks], return_when=asyncio.FIRST_COMPLETED)

        if stop_bidder.is_set():
            logger.info(
                f"[shutdown] Ctrl+C — stopping bidder; TradeBot drains for "
                f"{DRAIN_AFTER_BIDDER_STOP // 60} min "
                f"(Ctrl+C again to quit now)")
            await bidder.stop()
            try:
                await asyncio.wait_for(force_quit.wait(), DRAIN_AFTER_BIDDER_STOP)
                logger.info("[shutdown] second Ctrl+C — quitting now")
            except asyncio.TimeoutError:
                logger.info("[shutdown] drain window elapsed — quitting")
    finally:
        signal.signal(signal.SIGINT, prev_int)
        if prev_break is not None:
            signal.signal(signal.SIGBREAK, prev_break)
        stop_wait.cancel()
        for t in tasks:
            t.cancel()
        results = await asyncio.gather(*tasks, stop_wait, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
                logger.error(f"[shutdown] task ended with error: {r!r}")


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
            await asyncio.to_thread(proc.join, 30)
            try:
                await asyncio.wait_for(force_quit.wait(), DRAIN_AFTER_BIDDER_STOP)
                logger.info("[shutdown] second Ctrl+C — quitting now")
            except asyncio.TimeoutError:
                logger.info("[shutdown] drain window elapsed — quitting")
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


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SteamTrading bot")
    # The bidder always runs alongside TradeBot; an isolated bidder process is the
    # default. Trade-bot-only is reached at runtime by Ctrl+C draining the bidder,
    # never as a start mode.
    parser.add_argument(
        "--bidder", action="store_true",
        help="explicit alias for the default mode (isolated bidder process); kept "
             "for backwards compatibility.")
    parser.add_argument(
        "--bidder-inprocess", action="store_true",
        help="fallback/rollback: run the bidder inside the main process instead of "
             "its own (shares TradeBot's rate-limit window, no Redis needed).")
    return parser.parse_args()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    args = _parse_args()
    # Isolated bidder is the default; --bidder-inprocess switches to in-process.
    isolated = not args.bidder_inprocess
    asyncio.run(run_all(isolated=isolated))
