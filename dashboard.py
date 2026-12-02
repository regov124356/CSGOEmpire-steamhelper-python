"""Local trading dashboard: REST + WebSocket backend serving dashboard/static.

Run alongside the bot (it is an observer; start/stop it any time):

    python dashboard.py            # http://127.0.0.1:8080

Data sources — no extra load on the bot's hot paths:
  * Redis ``dash:feed`` / ``dash:events``   auction decisions published by the bidder
  * Redis ``dash:state:*``                   fleet + per-bidder snapshots
  * Redis invcap snapshot/state keys         inventory usage per account
  * Redis ``dash:settings``                  live settings (read + write here)
  * Postgres                                 tracked items / prices / purchases
  * Empire REST (get_active_trades)          trades + deadlines, every 20s per
                                             account through the SAME shared
                                             rate-limit budget the bot uses

Security: binds 127.0.0.1 only. State-changing requests need the custom header
``X-Dash: 1`` (forces a CORS preflight a foreign site can't pass) and a local
Origin, so another web page open in the browser can't change settings.
"""

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import WSMsgType, web
from dotenv import load_dotenv

load_dotenv(override=False)

import dash_settings
from accounts import account_id, empire_rl_key, invcap_snapshot_key
from config_loader import load_config
from csgoempire_client import CSGOEmpireClient
from dash_bus import EVENTS_CHANNEL, FEED_KEY, STATE_PREFIX
from db import DB
from inventory_cap import state_key as invcap_state_key
from logger import logger as _logger
from shared_ratelimit import make_redis
from trade_bot import DISPUTE_THRESHOLD_SECONDS

log = _logger.prefixed("dash")

STATIC_DIR = Path(__file__).parent / "dashboard" / "static"
HOST = "127.0.0.1"
PORT = int(os.environ.get("DASH_PORT", "8080"))
TRADES_INTERVAL = 20.0
DB_INTERVAL = 15.0
STATE_INTERVAL = 2.0
FEED_FLUSH = 0.5
FEED_SNAPSHOT = 500
ICONS_KEY = "dash:icons"   # market_name -> Steam icon hash (learned from events)
# CSFloat /listings = 200/h is the binding limit: one call per item per cycle.
SECONDS_PER_ITEM = 3600 / 200

STATUS_NAMES = {0: "INIT", 2: "PROCESSING", 3: "CONFIRMING", 4: "SENDING",
                5: "SENT", 6: "COMPLETED", 7: "TIMEDOUT", 8: "CANCELED",
                9: "REVERTED", 10: "DECLINED", 11: "DISPUTED", 13: "RECEIVED",
                -1: "ERROR"}


def _iso(value) -> str | None:
    """Naive-UTC datetime or Empire 'YYYY-mm-dd HH:MM:SS' string -> ISO 8601 Z."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.strptime(value[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _age(value) -> float | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - value).total_seconds()


def _num(v, scale=100):
    return None if v is None else float(v) / scale


def _loads(raw):
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


class Dashboard:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.users = cfg.get("users") or []
        self.accounts = [account_id(u) for u in self.users]
        rcfg = cfg.get("redis", {})
        self.redis = make_redis(os.environ.get("REDIS_HOST") or rcfg.get("host", "127.0.0.1"),
                                int(os.environ.get("REDIS_PORT") or rcfg.get("port", 6379)))
        # Pub/sub must block on reads, so it gets a handle without the limiter's
        # 0.5s socket timeout.
        import redis.asyncio as aioredis
        self.sub_redis = aioredis.Redis(
            host=os.environ.get("REDIS_HOST") or rcfg.get("host", "127.0.0.1"),
            port=int(os.environ.get("REDIS_PORT") or rcfg.get("port", 6379)))
        dcfg = cfg.get("db", {})
        self.db = DB(
            user=os.environ.get("DB_USER") or os.environ.get("POSTGRES_USER") or dcfg.get("user"),
            password=(os.environ.get("DB_PASSWORD") or os.environ.get("POSTGRES_PASSWORD")
                      or dcfg.get("password")),
            host=os.environ.get("DB_HOST") or dcfg.get("host"),
            database=os.environ.get("DB_NAME") or os.environ.get("POSTGRES_DB") or dcfg.get("database"),
            port=int(os.environ.get("DB_PORT") or dcfg.get("port", 5432)))
        self.cap_stop = int(cfg.get("inventory_cap", {}).get("stop", 950))
        self.clients: set[web.WebSocketResponse] = set()
        self.sections: dict = {"trades": {}, "items": None, "prices": [],
                               "purchases": [], "fleet": None, "my_auctions": {}}
        self._feed_buf: list = []
        self._empires: dict = {}
        self.icons: dict[str, dict] = {}   # name -> {icon_url, name_color}

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def start(self, app) -> None:
        await self.db.connect()
        try:
            for name, raw in (await self.redis.hgetall(ICONS_KEY)).items():
                info = _loads(raw)
                if info:
                    self.icons[name.decode() if isinstance(name, bytes) else name] = info
        except Exception as e:
            log.warning(f"icon cache load failed: {e!r}")
        for user in self.users:
            aid = account_id(user)
            client = CSGOEmpireClient(user["empire"]["api_key"], redis=self.redis,
                                      shared_max=110, fallback_max=5,
                                      shared_key=empire_rl_key(aid),
                                      warm_bid_connection=False)
            await client.__aenter__()
            self._empires[aid] = client
        self._tasks = [asyncio.ensure_future(c) for c in (
            self._events_loop(), self._feed_flush_loop(), self._state_loop(),
            self._trades_loop(), self._db_loop())]

    async def stop(self, app) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for ws in list(self.clients):
            await ws.close()
        for client in self._empires.values():
            await client.__aexit__(None, None, None)
        await self.db.close()
        for r in (self.redis, self.sub_redis):
            try:
                await r.aclose()
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # broadcasting
    # ------------------------------------------------------------------ #
    async def broadcast(self, kind: str, data) -> None:
        if not self.clients:
            return
        msg = json.dumps({"type": kind, "data": data}, default=str)
        for ws in list(self.clients):
            try:
                await ws.send_str(msg)
            except Exception:
                self.clients.discard(ws)

    async def _set_section(self, name: str, data) -> None:
        if self.sections.get(name) != data:
            self.sections[name] = data
            await self.broadcast(name, data)

    # ------------------------------------------------------------------ #
    # producers
    # ------------------------------------------------------------------ #
    async def _events_loop(self) -> None:
        while True:
            pubsub = self.sub_redis.pubsub()
            try:
                await pubsub.subscribe(EVENTS_CHANNEL)
                async for msg in pubsub.listen():
                    if msg.get("type") != "message":
                        continue
                    event = _loads(msg["data"])
                    if event and event.get("kind") == "feed":
                        await self._learn_icon(event.get("market_name"), event)
                        if not event.get("icon_url"):
                            event.update({k: v for k, v in
                                          self._icon(event.get("market_name")).items() if v})
                        self._feed_buf.append(event)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning(f"events subscription failed: {e!r} — retrying")
                await asyncio.sleep(3)
            finally:
                try:
                    await pubsub.aclose()
                except Exception:
                    pass

    async def _learn_icon(self, name, src: dict) -> None:
        """Remember a name's Steam icon (persisted in Redis) so items / purchases /
        my-auctions rows — which carry no icon themselves — can show it."""
        icon = src.get("icon_url") if src else None
        if not name or not icon:
            return
        info = {"icon_url": icon, "name_color": src.get("name_color")}
        if self.icons.get(name) != info:
            self.icons[name] = info
            try:
                await self.redis.hset(ICONS_KEY, name, json.dumps(info))
            except Exception:
                pass

    def _icon(self, name) -> dict:
        info = self.icons.get(name) or {}
        return {"icon_url": info.get("icon_url"), "name_color": info.get("name_color")}

    async def _feed_flush_loop(self) -> None:
        while True:
            await asyncio.sleep(FEED_FLUSH)
            if self._feed_buf:
                batch, self._feed_buf = self._feed_buf, []
                await self.broadcast("feed", batch)

    async def feed_snapshot(self) -> list:
        raw = await self.redis.lrange(FEED_KEY, 0, FEED_SNAPSHOT - 1)
        events = [e for e in (_loads(r) for r in raw) if e and e.get("kind") == "feed"]
        for e in events:
            if not e.get("icon_url"):
                e.update({k: v for k, v in self._icon(e.get("market_name")).items() if v})
        return list(reversed(events))     # oldest first

    async def _state_loop(self) -> None:
        while True:
            try:
                await self._set_section("fleet", await self._fleet())
                await self._set_section("my_auctions", await self._my_auctions())
                await self._set_section("settings", await dash_settings.load(self.redis))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning(f"state refresh failed: {e!r}")
            await asyncio.sleep(STATE_INTERVAL)

    async def _bidder_state(self, aid: str):
        return _loads(await self.redis.get(f"{STATE_PREFIX}bidder:{aid}"))

    async def _fleet(self) -> dict:
        fleet = _loads(await self.redis.get(f"{STATE_PREFIX}fleet")) or {}
        by_id = {a["id"]: a for a in fleet.get("accounts", [])}
        accounts = []
        for aid in self.accounts:
            a = dict(by_id.get(aid) or {"id": aid, "active": False,
                                        "bidder_alive": None, "balance": None,
                                        "watch": None})
            snap_key = invcap_snapshot_key(aid)
            cap = _loads(await self.redis.get(invcap_state_key(snap_key)))
            snap = _loads(await self.redis.get(snap_key))
            bidder = await self._bidder_state(aid)
            fresh_cap = cap if cap and time.time() - float(cap.get("ts", 0)) < 660 else None
            a["cap_stop"] = self.cap_stop
            a["inventory_used"] = (fresh_cap or {}).get("used") or (snap or {}).get("base")
            a["cap_stopped"] = fresh_cap.get("stopped") if fresh_cap else None
            a["snapshot_fresh"] = (fresh_cap.get("snapshot_fresh") if fresh_cap else
                                   (time.time() - float(snap["ts"]) < 660 if snap else None))
            if bidder:
                a["balance"] = bidder.get("balance")
            accounts.append(a)
        # No fallback to "now": a missing/expired fleet state must read as stale
        # so the page can show "bot nie odpowiada".
        return {"updated": fleet.get("updated"),
                "active_account": fleet.get("active_account"),
                "phase": fleet.get("phase"), "stopping": fleet.get("stopping", False),
                "steam_inventory_cooldown_s": fleet.get("steam_inventory_cooldown_s", 0),
                "accounts": accounts}

    async def _my_auctions(self) -> dict:
        out = {}
        for aid in self.accounts:
            state = await self._bidder_state(aid)
            if state:
                out[aid] = [{**a, **self._icon(a.get("market_name"))}
                            for a in state.get("auctions", [])]
        return out

    async def _trades_loop(self) -> None:
        while True:
            for aid, client in self._empires.items():
                try:
                    resp = await client.get_active_trades()
                    rows = []
                    for w in resp.get("data", {}).get("withdrawals", []):
                        exp = (w.get("metadata") or {}).get("expires_at")
                        exp = int(exp) if exp else None
                        partner = (w.get("metadata") or {}).get("partner") or {}
                        item = w.get("item") or {}
                        await self._learn_icon(item.get("market_name"), item)
                        rows.append({
                            "icon_url": item.get("icon_url"),
                            "name_color": item.get("name_color"),
                            "wear_name": item.get("wear_name"),
                            "id": w.get("id"), "status": w.get("status"),
                            "status_name": STATUS_NAMES.get(w.get("status"), "?"),
                            "market_name": (w.get("item") or {}).get("market_name"),
                            "value": _num(w.get("total_value")),
                            "created_at": _iso(w.get("created_at")),
                            "expires_at": exp,
                            "dispute_window_at": (exp - DISPUTE_THRESHOLD_SECONDS
                                                  if exp else None),
                            "partner_name": partner.get("steam_name")})
                    trades = dict(self.sections["trades"])
                    trades[aid] = rows
                    await self._set_section("trades", trades)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning(f"trades poll {aid} failed: {e!r}")
            await asyncio.sleep(TRADES_INTERVAL)

    async def _db_loop(self) -> None:
        while True:
            try:
                await self._set_section("items", await self.items_payload())
                await self._set_section("prices", self._prices(self.sections["items"]))
                await self._set_section("purchases", await self._purchases())
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning(f"db refresh failed: {e!r}")
            await asyncio.sleep(DB_INTERVAL)

    async def items_payload(self) -> dict:
        settings = await dash_settings.load(self.redis)
        disabled = set(settings["disabled_items"])
        auto = {m.decode() if isinstance(m, bytes) else m
                for m in await self.redis.smembers("dash:auto_tracked")}
        items = []
        for item_id, name, p_emp, p_float, updated in await self.db.get_tracked_items():
            items.append({"id": item_id, "market_hash_name": name,
                          "enabled": name not in disabled,
                          "price_empire": _num(p_emp), "price_float_usd": _num(p_float),
                          "updated_at": _iso(updated), "age_s": _age(updated),
                          "auto": name in auto, **self._icon(name)})
        enabled = sum(1 for i in items if i["enabled"])
        return {"items": items, "max_tracked": settings["max_tracked"],
                "est_cycle_min": round((enabled * SECONDS_PER_ITEM + 5) / 60, 1)}

    @staticmethod
    def _prices(items_payload) -> list:
        return [{"market_hash_name": i["market_hash_name"],
                 "price_empire": i["price_empire"],
                 "price_float_usd": i["price_float_usd"],
                 "updated_at": i["updated_at"], "age_s": i["age_s"]}
                for i in (items_payload or {}).get("items", []) if i["enabled"]]

    async def _purchases(self) -> list:
        return [{"ts": _iso(ts), "market_name": name, "price": _num(price),
                 "account": acct, **self._icon(name)}
                for ts, name, price, acct in await self.db.get_recent_purchases(30)]

    async def stats(self, hours: int) -> dict:
        """Market analysis over empire_listings for the last ``hours``."""
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
        q = self.db._run
        f = lambda v: None if v is None else float(v)   # noqa: E731

        t = await q("""
            SELECT count(*), count(*) FILTER (WHERE is_auction),
                   count(*) FILTER (WHERE is_auction IS FALSE),
                   count(DISTINCT market_name),
                   avg(CASE WHEN tracked THEN 1.0 ELSE 0.0 END),
                   count(*) FILTER (WHERE decision IN ('bid', 'outbid')),
                   avg(seller_delivery_rate_recent),
                   avg(CASE WHEN bids_count > 0 THEN 1.0 ELSE 0.0 END) FILTER (WHERE is_auction),
                   avg(bids_count) FILTER (WHERE is_auction),
                   avg(highest_bid / NULLIF(market_value, 0))
                       FILTER (WHERE is_auction AND removed_at IS NOT NULL AND bids_count > 0)
            FROM empire_listings WHERE seen_at >= $1""", (since,), fetch="one")
        totals = {"listings": t[0], "auctions": t[1], "buynow": t[2], "unique_names": t[3],
                  "tracked_share": f(t[4]), "our_bids": t[5], "avg_seller_delivery": f(t[6]),
                  "auctions_with_bids_share": f(t[7]), "avg_bids_per_auction": f(t[8]),
                  "avg_final_over_start": f(t[9])}

        def named(rows, keys):
            out = []
            for r in rows:
                d = dict(zip(keys, r))
                for k, v in d.items():
                    if k not in ("market_name", "count", "auctions", "tracked"):
                        d[k] = f(v) if not isinstance(v, (str, bool)) else v
                d.update(self._icon(d.get("market_name")))
                out.append(d)
            return out

        top = await q("""
            SELECT market_name, count(*), count(*) FILTER (WHERE is_auction),
                   avg(market_value), min(market_value), max(market_value),
                   avg(highest_bid) FILTER (WHERE is_auction AND removed_at IS NOT NULL
                                            AND bids_count > 0),
                   bool_or(tracked)
            FROM empire_listings WHERE seen_at >= $1 AND market_name IS NOT NULL
            GROUP BY 1 ORDER BY 2 DESC LIMIT 30""", (since,), fetch="all")
        opp = await q("""
            SELECT market_name, count(*), avg(market_value),
                   avg(highest_bid) FILTER (WHERE removed_at IS NOT NULL AND bids_count > 0)
            FROM empire_listings
            WHERE seen_at >= $1 AND is_auction AND NOT coalesce(tracked, false)
              AND market_name IS NOT NULL
            GROUP BY 1 ORDER BY 2 DESC LIMIT 20""", (since,), fetch="all")
        cat = await q("""SELECT coalesce(category, '?'), count(*), avg(market_value)
                         FROM empire_listings WHERE seen_at >= $1
                         GROUP BY 1 ORDER BY 2 DESC""", (since,), fetch="all")
        rar = await q("""SELECT coalesce(rarity, '?'), count(*), avg(market_value)
                         FROM empire_listings WHERE seen_at >= $1
                         GROUP BY 1 ORDER BY 2 DESC""", (since,), fetch="all")
        bucket = "hour" if hours <= 72 else "day"
        hourly = await q(f"""
            SELECT date_trunc('{bucket}', seen_at), count(*), count(*) FILTER (WHERE is_auction)
            FROM empire_listings WHERE seen_at >= $1 GROUP BY 1 ORDER BY 1""",
                         (since,), fetch="all")
        reasons = await q("""SELECT coalesce(reason, '?'), count(*) FROM empire_listings
                             WHERE seen_at >= $1 GROUP BY 1 ORDER BY 2 DESC""",
                          (since,), fetch="all")
        buckets = await q("""
            SELECT CASE WHEN market_value < 1 THEN 0 WHEN market_value < 5 THEN 1
                        WHEN market_value < 20 THEN 2 WHEN market_value < 100 THEN 3
                        WHEN market_value < 500 THEN 4 ELSE 5 END, count(*)
            FROM empire_listings WHERE seen_at >= $1 AND market_value IS NOT NULL
            GROUP BY 1 ORDER BY 1""", (since,), fetch="all")
        labels = ["<1 C", "1–5 C", "5–20 C", "20–100 C", "100–500 C", ">500 C"]
        counts = {int(b): c for b, c in buckets}
        return {
            "hours": hours, "since": _iso(since), "generated_at": _iso(datetime.now(timezone.utc)),
            "bucket": bucket, "totals": totals,
            "top_names": named(top, ["market_name", "count", "auctions", "avg_value",
                                     "min_value", "max_value", "avg_final_bid", "tracked"]),
            "opportunities": named(opp, ["market_name", "auctions", "avg_value",
                                         "avg_final_bid"]),
            "by_category": [{"category": c, "count": n, "avg_value": f(a)} for c, n, a in cat],
            "by_rarity": [{"rarity": r, "count": n, "avg_value": f(a)} for r, n, a in rar],
            "by_hour": [{"hour": h.replace(tzinfo=timezone.utc).timestamp(), "count": n,
                         "auctions": a} for h, n, a in hourly],
            "reasons": [{"reason": r, "count": n} for r, n in reasons],
            "price_buckets": [{"label": labels[i], "count": counts.get(i, 0)}
                              for i in range(len(labels))],
        }

    def public_config(self) -> dict:
        cfg = self.cfg
        return {"divider": cfg.get("divider"),
                "inventory_cap": cfg.get("inventory_cap", {}),
                "orchestrator": cfg.get("orchestrator", {}),
                "accounts": self.accounts,
                "dashboard": {"host": HOST, "port": PORT,
                              "trades_poll_s": TRADES_INTERVAL}}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
LOCAL_ORIGINS = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}


def _check_write(request) -> None:
    if request.headers.get("X-Dash") != "1":
        raise web.HTTPForbidden(text="missing X-Dash header")
    origin = request.headers.get("Origin")
    if origin and origin not in LOCAL_ORIGINS:
        raise web.HTTPForbidden(text="foreign origin")


@web.middleware
async def _no_cache(request, handler):
    """Make the browser revalidate the static page/JS/CSS on every load, so a
    dashboard update shows up on a normal refresh (no stale app.js from cache)."""
    resp = await handler(request)
    if not request.path.startswith("/api/") and request.path != "/ws":
        resp.headers["Cache-Control"] = "no-cache"
    return resp


def make_app(dash: Dashboard) -> web.Application:
    app = web.Application(middlewares=[_no_cache])
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(request):
        return web.FileResponse(STATIC_DIR / "index.html")

    @routes.get("/api/state")
    async def state(request):
        s = dash.sections
        return web.json_response({
            "fleet": s["fleet"] or await dash._fleet(),
            "trades": s["trades"], "my_auctions": s["my_auctions"],
            "prices": s["prices"], "purchases": s["purchases"],
            "items": s["items"],
            "settings": await dash_settings.load(dash.redis),
            "config": dash.public_config(),
            "feed": await dash.feed_snapshot()}, dumps=lambda o: json.dumps(o, default=str))

    @routes.get("/api/settings")
    async def get_settings(request):
        return web.json_response(await dash_settings.load(dash.redis))

    @routes.post("/api/settings")
    async def post_settings(request):
        _check_write(request)
        try:
            patch = await request.json()
            result = await dash_settings.update(dash.redis, patch)
        except dash_settings.SettingsError as e:
            raise web.HTTPBadRequest(text=str(e))
        except ValueError:
            raise web.HTTPBadRequest(text="invalid JSON")
        log.info(f"settings updated: {sorted(patch)}")
        await dash._set_section("settings", result)
        return web.json_response(result)

    @routes.get("/api/stats")
    async def get_stats(request):
        try:
            hours = int(request.query.get("hours", "24"))
        except ValueError:
            raise web.HTTPBadRequest(text="hours must be an integer")
        if not 1 <= hours <= 720:
            raise web.HTTPBadRequest(text="hours must be in 1..720")
        return web.json_response(await dash.stats(hours),
                                 dumps=lambda o: json.dumps(o, default=str))

    @routes.post("/api/control")
    async def post_control(request):
        _check_write(request)
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="invalid JSON")
        action = body.get("action") if isinstance(body, dict) else None
        if action not in dash_settings.CONTROL_ACTIONS:
            raise web.HTTPBadRequest(
                text=f"action must be one of {', '.join(dash_settings.CONTROL_ACTIONS)}")
        # Picked up by main.py's control loop within ~2s; expires if the bot is down.
        await dash.redis.set(dash_settings.CONTROL_KEY, action, ex=60)
        log.warning(f"bot control requested: {action}")
        return web.json_response({"ok": True, "action": action})

    @routes.get("/api/items")
    async def get_items(request):
        return web.json_response(await dash.items_payload())

    @routes.post("/api/items")
    async def post_items(request):
        _check_write(request)
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="invalid JSON")
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="expected a JSON object")
        settings = await dash_settings.load(dash.redis)
        disabled = list(settings["disabled_items"])
        for key in ("add", "enable", "disable"):
            names = body.get(key) or []
            if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                raise web.HTTPBadRequest(text=f"{key}: expected a list of names")
        add = [n.strip() for n in body.get("add") or [] if n.strip()]
        if add:
            count = await dash.db.count_tracked_items()
            if count + len(add) > settings["max_tracked"]:
                raise web.HTTPBadRequest(
                    text=f"limit max_tracked={settings['max_tracked']} "
                         f"(śledzone: {count}) — podnieś go w ustawieniach")
            for name in add:
                await dash.db.add_tracked_item(name)
        for name in body.get("enable") or []:
            if name in disabled:
                disabled.remove(name)
        for name in body.get("disable") or []:
            if name not in disabled:
                disabled.append(name)
        if body.get("enable") or body.get("disable"):
            await dash_settings.update(dash.redis, {"disabled_items": disabled})
        log.info(f"items updated: add={add} enable={body.get('enable')} "
                 f"disable={body.get('disable')}")
        payload = await dash.items_payload()
        await dash._set_section("items", payload)
        await dash._set_section("prices", dash._prices(payload))
        return web.json_response(payload)

    @routes.get("/ws")
    async def ws_handler(request):
        origin = request.headers.get("Origin")
        if origin and origin not in LOCAL_ORIGINS:
            raise web.HTTPForbidden(text="foreign origin")
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        dash.clients.add(ws)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            dash.clients.discard(ws)
        return ws

    routes.static("/", STATIC_DIR)
    app.add_routes(routes)
    app.on_startup.append(dash.start)
    app.on_cleanup.append(dash.stop)
    return app


def main() -> None:
    # Own log file: the bot's main process already writes steam_trading_<date>.log
    # and FileHandler is not multi-process safe.
    _logger.set_logfile_suffix_safe("dashboard")
    dash = Dashboard(load_config())
    print(f"Dashboard: http://{HOST}:{PORT}")
    web.run_app(make_app(dash), host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
