"""
Entry point for the isolated bidder process (Phase 1, see PLAN_bidder_isolation.md).

Runs BiddingBot in its OWN process/event loop so it never shares the GIL with
PriceService's CSFloat JSON parsing — the event-loop contention that inflated
first-bid latency to seconds. It owns a dedicated CSGOEmpireClient (its own
rate-limit slice) and reads prices from Redis (seeded once, then live), never
touching the DB, Steam, or CSFloat.

``run_bidder_process`` is the multiprocessing target: a top-level, picklable
function spawned by main.py. On Windows (spawn) the child re-imports this module,
so keep imports of logging-configured modules inside the function — the log file
must be retargeted BEFORE anything logs.
"""

import asyncio


def run_bidder_process(cfg: dict, stop_event) -> None:
    """Child-process entry. cfg carries the Empire key, rate-limit slice and Redis
    address; stop_event is a multiprocessing.Event the parent sets to ask the
    bidder to shut down."""
    import signal
    # Console Ctrl+C reaches both processes; the parent coordinates our shutdown
    # via stop_event, so ignore the raw signal here to avoid an abrupt exit
    # mid-bid. The parent terminates us if the graceful path stalls.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, signal.SIG_IGN)

    from logger import logger
    # Per-account log file + prefix so a multi-account fleet's bidder logs are separable.
    _acct = cfg.get("account_id") or "bidder"
    logger.set_logfile_suffix_safe(f"bidder-{_acct}")  # own log file before anything logs
    try:
        asyncio.run(_run(cfg, stop_event))
    except Exception as e:
        from logger import logger as lg
        lg.exception(f"[bidder-proc] crashed: {e}")


async def _run(cfg: dict, stop_event) -> None:
    from csgoempire_client import CSGOEmpireClient
    from bidding_bot import BiddingBot
    from price_cache import PriceCache
    from price_bus import PriceSubscriber
    from shared_ratelimit import make_redis
    from logger import logger as _logger
    logger = _logger.prefixed(f"bidder:{cfg.get('account_id') or 'bidder'}")

    cache = PriceCache()
    # Own Redis handle for the SHARED cross-process rate limiter (same empire:rl:*
    # keys as main): the combined main+bidder rate obeys one account-wide budget
    # and a 429 in either process pauses both. On a Redis error the client falls
    # back to a local per-process budget (fallback_max).
    from accounts import empire_rl_key
    limiter_redis = make_redis(cfg["redis_host"], cfg["redis_port"])
    async with CSGOEmpireClient(cfg["empire_key"], redis=limiter_redis,
                                shared_max=cfg["shared_max"],
                                fallback_max=cfg["fallback_max"],
                                shared_key=empire_rl_key(cfg["account_id"])) as empire:
        subscriber = PriceSubscriber(cache, host=cfg["redis_host"],
                                     port=cfg["redis_port"])
        # Seed the full price snapshot before bidding so we aren't blind.
        await subscriber.start()
        logger.info(f"[cache] seeded {subscriber.count} items from Redis")

        # Supervised: reconnects + re-seeds on any Redis failure (see PriceSubscriber.run).
        sub_task = asyncio.ensure_future(subscriber.run())
        # Rebuild Telegram in-child (the parent's instance can't cross the spawn
        # boundary); used only for inventory-cap pause/resume alerts. Skipped if no
        # token was passed.
        telegram = None
        if cfg.get("telegram_token") and cfg.get("telegram_chat_id"):
            from telegram import Telegram
            telegram = Telegram(cfg["telegram_token"], cfg["telegram_chat_id"])
        from dash_bus import DashBus
        from dash_settings import SettingsCache
        bidder = BiddingBot(empire=empire, cache=cache,
                            settings=SettingsCache(limiter_redis),
                            dash=DashBus(limiter_redis, source="bidder",
                                         account=cfg.get("account_id") or ""),
                            cap_cfg=cfg.get("inventory_cap"), telegram=telegram,
                            redis=limiter_redis,
                            invcap_key=cfg.get("invcap_snapshot_key"),
                            invcap_state_key=cfg.get("invcap_state_key"),
                            account_label=cfg.get("account_id") or "")
        bidder_task = asyncio.ensure_future(bidder.run())

        # Watch the cross-process stop flag (sync mp.Event; poll, don't block).
        # Exit if EITHER task ends: a bidder that keeps running on a dead price feed
        # would bid on frozen prices. Exiting lets the parent's orchestrator see the
        # process gone and restart it cleanly.
        try:
            while (not stop_event.is_set() and not bidder_task.done()
                   and not sub_task.done()):
                await asyncio.sleep(0.5)
            for name, t in (("bidder", bidder_task), ("price subscriber", sub_task)):
                if t.done() and not t.cancelled():
                    exc = t.exception()
                    logger.error(f"[bidder-proc] {name} task ended unexpectedly: "
                                 f"{exc!r} — exiting so the bidder gets restarted")
        finally:
            logger.info("[shutdown] stop signal — stopping bidder")
            await bidder.stop()
            for t in (sub_task, bidder_task):
                t.cancel()
            await asyncio.gather(sub_task, bidder_task, return_exceptions=True)
            await subscriber.close()
            try:
                await limiter_redis.aclose()
            except Exception:
                pass
