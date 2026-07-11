"""Websocket lifecycle, auth handshake and balance/filter refresh."""

import asyncio
import time

from logger import logger as _logger
logger = _logger.prefixed("bidder")

from .constants import *  # noqa: F401,F403 — shared tunables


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
        if self._balance < MIN_BALANCE:
            logger.info(f"[filters] balance too low to bid: {self._balance / 100:.2f} C")
            return
        await self._sio.emit("filters", {
            "price_max": self._balance,
            "per_page": PER_PAGE,
            "auction": "yes",
            "price_max_above": PRICE_MAX_ABOVE,
        }, namespace=NAMESPACE)
        logger.info(f"[filters] updated — balance {self._balance / 100:.2f} C")

    async def _refresh_user_and_filters(self) -> None:
        # Coalesce bursts: skip the REST refetch if we just refreshed; the cached
        # balance is good enough until the TTL elapses.
        if time.monotonic() - self._last_refresh >= BALANCE_TTL:
            await self._fetch_metadata()
        await self._update_filters()
