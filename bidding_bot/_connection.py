"""Websocket lifecycle, auth handshake and balance/filter refresh."""

import asyncio
import time

from logger import logger as _logger
logger = _logger.prefixed("bidder")

from .constants import *  # noqa: F401,F403 — shared tunables


# Seconds past auction_ends_at before the dashboard stops listing an auction.
AUCTION_ENDED_GRACE = 15

class ConnectionMixin:
    @property
    def _user(self) -> dict:
        return self._meta["user"]

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def run(self) -> None:
        sweeper = asyncio.create_task(self._buynow_sweeper())
        cap_poll = asyncio.create_task(self._cap.run())
        extras = [asyncio.create_task(self._settings.run())]
        if self._dash is not None:
            extras.append(asyncio.create_task(self._dash.run()))
            extras.append(asyncio.create_task(self._publish_state_loop()))
        try:
            while not self._stopping:
                try:
                    await self._connect_and_wait()
                except Exception as e:
                    if self._stopping:
                        break
                    logger.error(f"[ws] init failed: {e}")
                    await asyncio.sleep(INIT_RETRY_DELAY)
                    continue
                if self._stopping:
                    break
                logger.info(f"[ws] disconnected — reconnecting in {RECONNECT_DELAY}s")
                await asyncio.sleep(RECONNECT_DELAY)
        finally:
            sweeper.cancel()
            cap_poll.cancel()
            for t in extras:
                t.cancel()
        logger.info("[ws] bidder stopped")

    async def stop(self) -> None:
        """Graceful shutdown: stop reconnecting and drop the websocket. The
        process keeps running (TradeBot drains pending trades) until the caller
        decides to exit."""
        self._stopping = True
        try:
            await self._sio.disconnect()
        except Exception as e:
            logger.error(f"[ws] disconnect on stop failed: {e}")

    async def _connect_and_wait(self) -> None:
        # Fresh metadata each connection -> fresh socket token/signature/balance.
        await self._fetch_metadata()
        logger.info("[ws] connecting...")
        await self._sio.connect(
            WS_URL, namespaces=[NAMESPACE], socketio_path=WS_PATH,
            transports=["websocket"],
            headers={"User-Agent": f"{self._user['id']} API Bot"})
        await self._sio.wait()  # returns on disconnect

    def _register_handlers(self) -> None:
        self._sio.on("connect", self._on_connect, namespace=NAMESPACE)
        self._sio.on("init", self._on_init, namespace=NAMESPACE)
        self._sio.on("new_item", self._on_new_item, namespace=NAMESPACE)
        self._sio.on("auction_update", self._on_auction_update, namespace=NAMESPACE)
        self._sio.on("deleted_item", self._on_deleted_item, namespace=NAMESPACE)
        self._sio.on("trade_status", self._on_trade_status, namespace=NAMESPACE)
        self._sio.on("disconnect", self._on_disconnect, namespace=NAMESPACE)

    # ------------------------------------------------------------------ #
    # connection / auth events
    # ------------------------------------------------------------------ #
    async def _on_connect(self) -> None:
        logger.info("[ws] connected")

    async def _on_init(self, data) -> None:
        if data and data.get("authenticated"):
            logger.info(f"[ws] authenticated as {data.get('name')}")
            await self._update_filters()
        else:
            await self._sio.emit("identify", {
                "uid": self._user["id"],
                "model": self._user,
                "authorizationToken": self._meta["socket_token"],
                "signature": self._meta["socket_signature"],
            }, namespace=NAMESPACE)

    async def _on_disconnect(self) -> None:
        logger.info("[ws] socket disconnected")

    async def _fetch_metadata(self) -> None:
        """Refetch metadata and refresh the cached balance."""
        self._meta = await self.empire.get_metadata()
        self._balance = self._user.get("balance", 0)
        self._last_refresh = time.monotonic()

    async def _update_filters(self) -> None:
        # Wide filter: receive EVERY new listing (auctions and buy-now, any price)
        # and decide locally (_consider_new_item), so the dashboard can show why
        # each one was or wasn't bid on. Volume is low (~20 listings/min) and every
        # check is an in-memory lookup. Balance/price/auction gating that used to
        # live in this server-side filter is enforced in _consider_new_item.
        if self._balance < MIN_BALANCE:
            logger.info(f"[filters] balance low: {self._balance / 100:.2f} C "
                        f"(still watching all listings)")
        await self._sio.emit("filters", {"per_page": PER_PAGE}, namespace=NAMESPACE)
        logger.info(f"[filters] updated — all listings; balance "
                    f"{self._balance / 100:.2f} C")

    async def _publish_state_loop(self) -> None:
        """Every few seconds, publish this bidder's live state for the dashboard:
        balance and the auctions we hold or contest (with our max and countdown)."""
        while True:
            try:
                self._dash.set_state(f"bidder:{self._account_label}",
                                     self._dash_state())
            except Exception:
                pass
            await asyncio.sleep(3)

    def _dash_state(self) -> dict:
        auctions = []
        now = time.time()
        won = self.__dict__.get("_won_reported") or set()
        for item_id, my_bid in list(self._my_bids.items()):
            info = self._auction_info.get(item_id, {})
            # _my_bids is pruned only on the debounced GET /auctions refresh, so an
            # ended/won auction would linger as "leading" on the dashboard.
            ends = info.get("ends_at")
            if item_id in won or (ends and now > ends + AUCTION_ENDED_GRACE):
                continue
            highest = self._last_highest.get(item_id)
            auctions.append({
                "item_id": item_id,
                "market_name": self._active_auctions.get(item_id) or info.get("name"),
                "my_bid": my_bid / 100,
                "max": info["max"] / 100 if info.get("max") is not None else None,
                "highest": highest / 100 if highest is not None else None,
                "leading": None if highest is None else highest <= my_bid,
                "ends_at": info.get("ends_at"),
            })
        return {"ts": time.time(), "account": self._account_label,
                "balance": self._balance / 100, "auctions": auctions,
                "settings_loaded_at": getattr(self._settings, "loaded_at", 0.0)}

    async def _refresh_user_and_filters(self) -> None:
        # Coalesce bursts: skip the REST refetch if we just refreshed; the cached
        # balance is good enough until the TTL elapses.
        if time.monotonic() - self._last_refresh >= BALANCE_TTL:
            await self._fetch_metadata()
        await self._update_filters()
