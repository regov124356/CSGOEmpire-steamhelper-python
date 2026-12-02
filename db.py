from logger import logger
import asyncio
from decimal import Decimal

import asyncpg

# Postgres SQLSTATE classes that mean "connection dropped" -> retry once the pool
# hands back a fresh connection. 08xxx = connection exceptions, 57P = admin
# shutdown / crash. Most reconnection is handled by the pool itself.
_CONNECTION_SQLSTATES = {"08000", "08003", "08006", "08001", "08004",
                         "57P01", "57P02", "57P03"}


class DBError(Exception):
    """Raised when a query keeps failing after exhausting retries."""


def _num(v) -> Decimal | None:
    """Coerce a float/int price to Decimal for a numeric column (asyncpg rejects
    raw float for numeric). None passes through."""
    return None if v is None else Decimal(str(v))


class DB:
    def __init__(self, user: str, password: str, host: str, database: str,
                 *, port: int = 5432, retries: int = 3, retry_delay: float = 3.0,
                 min_size: int = 1, max_size: int = 5):
        self._conn_kwargs = dict(user=user, password=password, host=host,
                                 port=port, database=database,
                                 min_size=min_size, max_size=max_size)
        self._retries = retries
        self._retry_delay = retry_delay
        self._pool: asyncpg.Pool | None = None

    # ------------------------------------------------------------------ #
    # connection management
    # ------------------------------------------------------------------ #
    async def connect(self) -> None:
        """Open the connection pool. Must be awaited once before any query."""
        try:
            self._pool = await asyncpg.create_pool(**self._conn_kwargs)
            logger.info("Connected to the database.")
        except (asyncpg.PostgresError, OSError) as err:
            logger.exception(f"Error in connect: {err}")
            raise

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @staticmethod
    def is_connection_error(err: Exception) -> bool:
        if isinstance(err, (asyncpg.PostgresConnectionError,
                            asyncpg.ConnectionDoesNotExistError,
                            asyncpg.InterfaceError, OSError)):
            return True
        sqlstate = getattr(err, "sqlstate", None)
        return sqlstate in _CONNECTION_SQLSTATES

    # ------------------------------------------------------------------ #
    # generic execution: one place for retries on transient errors
    # ------------------------------------------------------------------ #
    async def _run(self, query: str, args: tuple = (), *, fetch: str | None = None):
        """Run a query with retry on transient connection errors. The pool serves a
        live connection per call (no shared single connection, no manual locking).

        fetch: None | "one" | "all". Returns fetched row(s) as tuple/list[tuple],
        or None. Raises DBError if every attempt fails.
        """
        if self._pool is None:
            raise DBError("DB.connect() was not awaited before use")
        last_err = None
        for _ in range(self._retries):
            try:
                async with self._pool.acquire() as conn:
                    if fetch == "all":
                        rows = await conn.fetch(query, *args)
                        return [tuple(r) for r in rows]
                    if fetch == "one":
                        row = await conn.fetchrow(query, *args)
                        return tuple(row) if row is not None else None
                    # Return the command status (e.g. "INSERT 0 1"); callers that
                    # don't care ignore it, add_purchase_skin parses the row count.
                    return await conn.execute(query, *args)
            except (asyncpg.PostgresError, OSError) as err:
                last_err = err
                logger.exception(
                    f"DB error [{getattr(err, 'sqlstate', None)}] on query: {query}")
                if not self.is_connection_error(err):
                    break  # logic/constraint error won't fix itself; fail fast
                await asyncio.sleep(self._retry_delay)
        raise DBError(f"Query failed: {query}") from last_err

    # ------------------------------------------------------------------ #
    # queries
    # ------------------------------------------------------------------ #
    async def check_item_prices(self) -> list[tuple]:
        query = (
            "SELECT i.id, i.market_hash_name "
            "FROM items i JOIN item_prices ip ON i.id = ip.item_id"
        )
        return await self._run(query, fetch="all")

    async def get_all_item_prices(self) -> list[tuple]:
        """Every priced item as ``(market_hash_name, price_empire,
        price_updated_at)``. Warms PriceCache at startup; ``price_updated_at`` is
        naive UTC and may be NULL."""
        query = (
            "SELECT i.market_hash_name, ip.price_empire, ip.price_updated_at "
            "FROM item_prices ip JOIN items i ON ip.item_id = i.id"
        )
        return await self._run(query, fetch="all")

    async def get_item_price(self, market_hash_name: str) -> tuple | None:
        """Our max Empire price and when it was last refreshed, as
        ``(price_empire, price_updated_at)``, or None if untracked/unpriced.
        ``price_updated_at`` is naive UTC and may be NULL; caller decides freshness."""
        query = (
            "SELECT ip.price_empire, ip.price_updated_at FROM item_prices ip "
            "JOIN items i ON ip.item_id = i.id "
            "WHERE i.market_hash_name = $1"
        )
        return await self._run(query, (market_hash_name,), fetch="one")

    async def get_tracked_names(self) -> set[str]:
        """Every market_hash_name we track. Unlike check_item_prices this does not
        require a price row, so an item we bought but never priced still counts."""
        rows = await self._run("SELECT market_hash_name FROM items", fetch="all")
        return {r[0] for r in rows}

    async def get_locked_pipeline(self, hold_days: int = 7) -> list[tuple]:
        """Stock still inside the Steam trade hold, as
        ``(market_hash_name, account_id, qty, avg_float, first_unlock, last_unlock)``.

        Unlike anything cost-basis related, this needs no assumption about what was
        sold: an item bought inside the hold window CANNOT have been transferred, so
        every such purchase is still ours. That makes it the one exact number here.

        The release time is ``purchased_date + hold``, rounded UP to the next full
        hour -- Steam does that rounding (a 18:57:07 buy released at 19:00:00), and
        without it an item reads as sellable up to an hour early.
        """
        query = (
            "WITH p AS ("
            "  SELECT i.market_hash_name AS name, ps.account_id,"
            "         ps.purchase_price_float AS price,"
            "         date_trunc('hour', ps.purchased_date + make_interval(days => $1))"
            "           + CASE WHEN date_trunc('hour', ps.purchased_date"
            "                                  + make_interval(days => $1))"
            "                       < ps.purchased_date + make_interval(days => $1)"
            "                  THEN interval '1 hour' ELSE interval '0' END AS unlock_at"
            "  FROM purchased_skins ps JOIN items i ON ps.item_id = i.id"
            "  WHERE ps.purchase_price_float IS NOT NULL"
            # Prune the scan: nothing older than the hold can still be locked.
            "    AND ps.purchased_date > (now() at time zone 'utc')"
            "        - make_interval(days => $1 + 1)"
            ") "
            "SELECT name, account_id, count(*), avg(price), min(unlock_at), max(unlock_at) "
            "FROM p WHERE unlock_at > (now() at time zone 'utc') "
            "GROUP BY name, account_id ORDER BY name, account_id"
        )
        return await self._run(query, (hold_days,), fetch="all")

    async def get_cost_basis(self, market_hash_name: str, window_from, window_to
                             ) -> tuple | None:
        """Average realised cost for one item, as
        ``(avg_float, samples, source)``, or None when we never bought it.

        ``avg_float`` is ``purchase_price_float`` (see trade_bot.from_empire_to_
        float_converter: ``coins * divider / 0.98``), i.e. the CSFloat LIST price
        that returns what we paid -- the 2% fee is already baked in, so it compares
        directly against a listing price with no further adjustment.

        Falls back down a chain when the requested window has no purchases: the
        window, then the last 30 days, then all history. ``source`` says which one
        answered, so the caller can show what the number is standing on.
        """
        query = (
            "WITH scoped AS ("
            "  SELECT ps.purchase_price_float AS p, ps.purchased_date AS d"
            "  FROM purchased_skins ps JOIN items i ON ps.item_id = i.id"
            "  WHERE i.market_hash_name = $1 AND ps.purchase_price_float IS NOT NULL"
            "), ranked AS ("
            "  SELECT 1 AS rank, 'window' AS source, AVG(p) AS avg_float,"
            "         COUNT(*) AS samples FROM scoped WHERE d > $2 AND d < $3"
            "  UNION ALL "
            "  SELECT 2, '30d', AVG(p), COUNT(*) FROM scoped"
            "    WHERE d > (now() at time zone 'utc') - interval '30 days'"
            "  UNION ALL "
            "  SELECT 3, 'all', AVG(p), COUNT(*) FROM scoped"
            ") "
            "SELECT avg_float, samples, source FROM ranked "
            "WHERE samples > 0 ORDER BY rank LIMIT 1"
        )
        return await self._run(query, (market_hash_name, window_from, window_to),
                               fetch="one")

    async def update_items_prices(self, id: int, price_empire: float,
                                  price_float: float) -> None:
        query = (
            "UPDATE item_prices "
            "SET price_empire = $1, price_float = $2, "
            "    price_updated_at = (now() at time zone 'utc') "
            "WHERE item_id = $3"
        )
        await self._run(query, (_num(price_empire), _num(price_float), id))

    async def executemany(self, query: str, rows: list[tuple]) -> None:
        """Batch write (listing history). One retry on a dropped connection."""
        if not rows:
            return
        for attempt in range(2):
            try:
                async with self._pool.acquire() as conn:
                    await conn.executemany(query, rows)
                return
            except Exception as err:
                if attempt == 0 and self.is_connection_error(err):
                    await asyncio.sleep(self._retry_delay)
                    continue
                raise

    async def add_tracked_item(self, market_hash_name: str) -> bool:
        """Start tracking (pricing) an item: ensure its `items` row and an empty
        `item_prices` row, which PriceService then fills. True if newly tracked."""
        await self._run("INSERT INTO items (market_hash_name) VALUES ($1) "
                        "ON CONFLICT (market_hash_name) DO NOTHING", (market_hash_name,))
        row = await self._run(
            "INSERT INTO item_prices (item_id) SELECT id FROM items "
            "WHERE market_hash_name = $1 ON CONFLICT (item_id) DO NOTHING "
            "RETURNING item_id", (market_hash_name,), fetch="one")
        return row is not None

    async def count_tracked_items(self) -> int:
        row = await self._run("SELECT count(*) FROM item_prices", fetch="one")
        return int(row[0]) if row else 0

    async def get_tracked_items(self) -> list[tuple]:
        """Every tracked item: (id, market_hash_name, price_empire, price_float,
        price_updated_at) — price fields NULL until first priced."""
        return await self._run(
            "SELECT i.id, i.market_hash_name, ip.price_empire, ip.price_float, "
            "ip.price_updated_at FROM item_prices ip JOIN items i ON i.id = ip.item_id "
            "ORDER BY i.market_hash_name", fetch="all")

    async def get_recent_purchases(self, limit: int = 30) -> list[tuple]:
        return await self._run(
            "SELECT ps.purchased_date, i.market_hash_name, ps.purchase_price_empire, "
            "ps.account_id FROM purchased_skins ps JOIN items i ON i.id = ps.item_id "
            "ORDER BY ps.purchased_date DESC NULLS LAST LIMIT $1", (limit,), fetch="all")

    async def get_item_price_float(self, item_id: int) -> float | None:
        """The last stored CSFloat valuation (cents) for an item, or None if it was
        never priced. PriceService compares a fresh valuation against it to catch a
        sudden pumped jump."""
        row = await self._run("SELECT price_float FROM item_prices WHERE item_id = $1",
                              (item_id,), fetch="one")
        if row is None or row[0] is None:
            return None
        return float(row[0])

    async def add_seller(self, steamid: int, name: str, profile_url: str) -> None:
        # Was the AddSeller proc (insert-if-absent). ON CONFLICT keeps it idempotent.
        query = (
            "INSERT INTO sellers (steamid, name, profile_url) VALUES ($1, $2, $3) "
            "ON CONFLICT (steamid) DO NOTHING"
        )
        await self._run(query, (steamid, name, profile_url))

    async def ensure_account(self, account_id: str) -> None:
        """Register an account id so purchased_skins.account_id can reference it.

        Callers hold the id already (TradeBot's ``label``); this just makes the FK
        satisfiable without every entry point having to seed the table."""
        await self._run(
            "INSERT INTO accounts (id) VALUES ($1) ON CONFLICT (id) DO NOTHING",
            (account_id,))

    async def add_purchase_skin(self, asset_id: int, market_hash_name: str,
                                purchase_price_empire: float, purchase_price_float: float,
                                seller_id: int, empire_tradeoffer_id: int,
                                steam_tradeoffer_id: int, purchased_date: str,
                                empire_created_at: str | None,
                                empire_confirmed_at: str | None,
                                account_id: str | None = None) -> bool:
        # Was the AddPurchasedSkin proc: resolve item_id by name and snapshot our
        # valuation (price_empire/price_float) alongside what we paid. The record is
        # DECOUPLED from the valuation: item_prices is LEFT-joined (so an unpriced
        # item still records, valuation NULL) with a fallback to the latest
        # item_price_history point (covers a price row that was cleared). The purchase
        # is only lost if the item name isn't in `items` at all -> 0 rows inserted;
        # the caller alerts on that. Returns True if a row was inserted.
        #
        # Ids: empire_tradeoffer_id = Empire's own tradeoffer id (dedup key, from the
        # withdrawal object); steam_tradeoffer_id = the real Steam offer we accepted
        # (taken from the accepted Steam offer, not Empire — a user could hand-make a
        # Steam offer and poison Empire's copy). Timestamps are all naive UTC:
        # purchased_date = acceptance time (now UTC), empire_created_at/_confirmed_at =
        # Empire's created_at/updated_at (Empire serves these in UTC).
        query = (
            "INSERT INTO purchased_skins "
            "  (asset_id, item_id, purchase_price_empire, price_empire, "
            "   purchase_price_float, price_float, seller_id, empire_tradeoffer_id, "
            "   steam_tradeoffer_id, purchased_date, empire_created_at, empire_confirmed_at, "
            "   account_id) "
            # ::text::timestamp keeps the date params text (asyncpg would otherwise infer
            # timestamp from a bare ::timestamp cast and reject the 'Y-m-d H:M:S' str);
            # a NULL param casts through to NULL. COALESCE prefers the live price, then
            # the most recent history point, then NULL.
            "SELECT $1, i.id, $2, COALESCE(ip.price_empire, hist.price_empire), "
            "       $3, COALESCE(ip.price_float, hist.price_float), $4, $5, $6, "
            "       $7::text::timestamp, $8::text::timestamp, $9::text::timestamp, $11 "
            "FROM items i "
            "LEFT JOIN item_prices ip ON ip.item_id = i.id "
            "LEFT JOIN LATERAL ("
            "    SELECT price_empire, price_float FROM item_price_history h "
            "    WHERE h.item_id = i.id AND h.price_empire IS NOT NULL "
            "    ORDER BY recorded_at DESC LIMIT 1"
            ") hist ON true "
            "WHERE i.market_hash_name = $10"
        )
        status = await self._run(query, (
            asset_id, _num(purchase_price_empire), _num(purchase_price_float),
            seller_id, empire_tradeoffer_id, steam_tradeoffer_id, purchased_date,
            empire_created_at, empire_confirmed_at, market_hash_name, account_id))
        # asyncpg execute returns "INSERT <oid> <rows>"; 0 rows => item name unknown.
        rows = int(status.rsplit(" ", 1)[-1]) if status else 0
        return rows > 0

    async def check_trade_id_exists(self, empire_tradeoffer_id: int) -> bool:
        # Dedup guard before disputing, keyed on Empire's tradeoffer id — a stable id
        # present on the withdrawal object whenever we check. Column was renamed from
        # trade_id to empire_tradeoffer_id (same source/semantics).
        query = "SELECT 1 FROM purchased_skins WHERE empire_tradeoffer_id = $1"
        row = await self._run(query, (empire_tradeoffer_id,), fetch="one")
        return row is not None
