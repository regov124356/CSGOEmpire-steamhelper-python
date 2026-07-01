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
    logger.set_logfile_suffix_safe("bidder")  # own log file before anything logs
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
    from logger import logger as _logger
    logger = _logger.prefixed("bidder")

    cache = PriceCache()
    async with CSGOEmpireClient(cfg["empire_key"],
                                max_requests=cfg["max_requests"]) as empire:
        subscriber = PriceSubscriber(cache, host=cfg["redis_host"],
                                     port=cfg["redis_port"])
        # Seed the full price snapshot before bidding so we aren't blind.
        await subscriber.start()
        logger.info(f"[cache] seeded {subscriber.count} items from Redis")

        sub_task = asyncio.ensure_future(subscriber.listen())
        bidder = BiddingBot(empire=empire, cache=cache)
        bidder_task = asyncio.ensure_future(bidder.run())

        # Watch the cross-process stop flag (sync mp.Event; poll, don't block).
        try:
            while not stop_event.is_set() and not bidder_task.done():
                await asyncio.sleep(0.5)
        finally:
            logger.info("[shutdown] stop signal — stopping bidder")
            await bidder.stop()
            for t in (sub_task, bidder_task):
                t.cancel()
            await asyncio.gather(sub_task, bidder_task, return_exceptions=True)
            await subscriber.close()
