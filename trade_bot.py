"""
Orchestration layer for the CSGOEmpire buying bot.

Ties together three components, each with a single responsibility:
    - SteamClient        : Steam operations (accept/decline offers, tokens)
    - CSGOEmpireClient   : CSGOEmpire HTTP API
    - DB / Telegram      : persistence and notifications

TradeBot owns the business logic and the long-running loops.
"""

import asyncio
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from logger import logger as _logger
logger = _logger.prefixed("trade")
from db import DB
from telegram import Telegram
from steam_client import SteamClient
from price_service import CSFLOAT_FEE
from csgoempire_client import CSGOEmpireClient, CSGOEmpireError, TradeStatus
from steam_ratelimit import STEAM_PRIO_ACCEPT, STEAM_PRIO_OFFERS

# Withdrawals in these states still need our attention.
ACTIVE_WITHDRAWAL_STATUSES = (TradeStatus.SENT, TradeStatus.DISPUTED)
# Dispute a withdrawal once it has less than this many seconds left to live.
DISPUTE_THRESHOLD_SECONDS = 540
# Empire's created_at is naive UTC; notifications show it in local time. zoneinfo
# handles DST automatically (replaces a hardcoded +1h that was wrong every summer).
# Needs the tzdata package on Windows (native runs) — it's in requirements.txt.
LOCAL_TZ = ZoneInfo("Europe/Warsaw")

# Empire keeps its own copy of our Steam access token (trading automation). Push a new
# one this long BEFORE Empire's copy expires. Deliberately below
# steam_client.REFRESH_MARGIN (300s): by the time we ask, SteamClient already treats its
# own token as stale and re-logs in, so we push a NEW token instead of the dying one.
EMPIRE_TOKEN_REFRESH_MARGIN = 240
EMPIRE_TOKEN_MAX_SLEEP = 3600     # re-check at least hourly
EMPIRE_TOKEN_RECHECK = 60         # right after a push, confirm Empire took it
EMPIRE_TOKEN_ERROR_BACKOFF = 300  # on an API error / unexpected response


def _parse_token_expiry(value) -> float | None:
    """Empire's access_token_expires_at as epoch seconds (ISO string or a number)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


async def refresh_empire_token_once(empire, get_token, log, *, now_fn=time.time) -> float:
    """One pass of keeping Empire's copy of our Steam access token alive. Pushes a fresh
    token when Empire has none or its copy expires within EMPIRE_TOKEN_REFRESH_MARGIN.
    ``get_token`` is an async callable returning the current Steam access token.
    Returns how many seconds to sleep before the next pass."""
    status = await empire.get_automation_status()
    if not isinstance(status, dict) or not status.get("success"):
        log.warning(f"[token] automation status not ok: {status!r}")
        return EMPIRE_TOKEN_ERROR_BACKOFF
    data = status.get("data") or {}
    has_token = bool(data.get("has_access_token"))
    expiry = _parse_token_expiry(data.get("access_token_expires_at"))
    now = now_fn()
    if has_token:
        if expiry is None:
            return EMPIRE_TOKEN_MAX_SLEEP          # token present, expiry unknown
        left = expiry - now
        if left > EMPIRE_TOKEN_REFRESH_MARGIN:
            return min(left - EMPIRE_TOKEN_REFRESH_MARGIN, EMPIRE_TOKEN_MAX_SLEEP)

    token = await get_token()
    result = await empire.update_access_token(token)
    if isinstance(result, dict) and result.get("success"):
        log.info("[token] Steam access token refreshed on Empire")
    else:
        log.error(f"[token] update failed: {result!r}")
    return EMPIRE_TOKEN_RECHECK


async def empire_token_loop(empire, get_token, log) -> None:
    """Forever: keep Empire's copy of the Steam access token fresh (see
    refresh_empire_token_once). Errors are logged and retried; only cancellation ends it."""
    while True:
        try:
            delay = await refresh_empire_token_once(empire, get_token, log)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception(f"[token] refresh failed: {e!r}")
            delay = EMPIRE_TOKEN_ERROR_BACKOFF
        await asyncio.sleep(delay)


@dataclass
class CheckResult:
    """Outcome of one TradeBot.check_once pass, consumed by the fleet watcher."""
    withdrawals: list = field(default_factory=list)  # ALL withdrawals (every status)
    checked_steam: bool = False                      # did this pass hit Steam


class TradeBot:
    def __init__(self, steam: SteamClient, empire: CSGOEmpireClient, db: DB,
                 telegram: Telegram, divider: float, steam_rl=None, label: str = ""):
        self.steam = steam
        self.empire = empire
        self.db = db
        self.telegram = telegram
        self.divider = divider
        # Account tag prefixed onto Telegram alerts (dispute / unrecorded-purchase) so a
        # multi-account fleet's alerts name WHICH account. Empty in single-account use.
        self.label = label
        # One-shot guard so the accounts row is upserted once per process, not per buy.
        self._account_registered = False
        # Per-account log identity: every TradeBot line is tagged (source "trade:<account>")
        # so a multi-account fleet's [offers]/[accept]/[recv] logs are separable. Falls
        # back to the shared "trade" logger when unlabelled (single-account).
        self.log = _logger.prefixed(f"trade:{label}") if label else logger
        # Process-local Steam IP guardrail (shared with the inventory-cap publisher).
        # None -> no throttling (kept optional so tests/tools can build a bare TradeBot).
        self.steam_rl = steam_rl
        self._alert_tasks: set = set()

    def _tag(self, message: str) -> str:
        """Prefix a Telegram alert with the account tag (multi-account readability)."""
        return f"[{self.label}] {message}" if self.label else message

    def _notify(self, message: str) -> None:
        """Fire-and-forget Telegram alert (account-tagged). Scheduled as a background
        task so a slow/timing-out Telegram never blocks the trade-accept / dispute path
        (send_message retries internally). No-op if Telegram isn't configured."""
        if self.telegram is None:
            return
        task = asyncio.create_task(self.telegram.send_message(self._tag(message)))
        self._alert_tasks.add(task)
        task.add_done_callback(self._alert_tasks.discard)

    async def _steam_call(self, priority: int, fn, *args, **kwargs):
        """Run a blocking steampy call in a worker thread, gated by the Steam IP
        guardrail when one is configured (else plain to_thread)."""
        if self.steam_rl is not None:
            return await self.steam_rl.guard(priority, fn, *args, **kwargs)
        return await asyncio.to_thread(lambda: fn(*args, **kwargs))

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def usteamid_to_commid(accountid) -> str:
        """Convert a Steam account id to a 64-bit community id."""
        return str(76561197960265728 + accountid)

    @staticmethod
    def current_date_str() -> str:
        # Naive UTC to match the DB's UTC convention (item_prices.price_updated_at and
        # purchased_skins timestamps are all naive UTC). Was local time.
        return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    def from_empire_to_float_converter(self, price_empire: float) -> float:
        return round((price_empire * self.divider) / CSFLOAT_FEE, 2)

    # ------------------------------------------------------------------ #
    # entry point
    # ------------------------------------------------------------------ #
    async def run(self) -> None:
        await asyncio.gather(
            self.update_automation_loop(),
            self.check_new_offers_loop(),
        )

    # ------------------------------------------------------------------ #
    # loop: keep the Steam access token fresh on Empire
    # ------------------------------------------------------------------ #
    async def update_automation_loop(self) -> None:
        async def get_token():
            return await asyncio.to_thread(self.steam.get_access_token)

        await empire_token_loop(self.empire, get_token, self.log)

    # ------------------------------------------------------------------ #
    # loop: match incoming Steam offers to Empire withdrawals
    # ------------------------------------------------------------------ #
    async def check_new_offers_loop(self) -> None:
        while True:
            self.log.info("[offers] checking for new trade offers...")
            try:
                await self.check_once()
            except Exception as e:
                self.log.exception(f"[offers] check failed: {e}")
            finally:
                await asyncio.sleep(60 + random.randint(0, 120))

    async def _fetch_withdrawals(self) -> list:
        """ALL withdrawals from get_active_trades (every status). The fleet watcher
        needs the full list to compute outstanding-count + nearest-expiry cadence;
        matching itself only acts on the actionable ones."""
        try:
            response = await self.empire.get_active_trades()
        except CSGOEmpireError as e:
            self.log.error(f"[offers] fetch withdrawals failed: {e}")
            return []
        return response.get("data", {}).get("withdrawals", [])

    async def check_once(self, withdrawals: list | None = None) -> "CheckResult":
        """One matching pass: fetch withdrawals (or use a pre-fetched list, so the
        fleet watcher's Empire poll isn't repeated), and if any is actionable (SENT/
        DISPUTED = a Steam offer is out / a dispute is open) fetch Steam offers and
        accept-or-dispute them. Returns the raw withdrawals + whether Steam was hit,
        so a caller (the fleet watcher) can drive its own cadence off the full list."""
        if withdrawals is None:
            withdrawals = await self._fetch_withdrawals()
        actionable = [w for w in withdrawals
                      if w.get("status") in ACTIVE_WITHDRAWAL_STATUSES]
        checked_steam = False
        if actionable:
            offers_steam = await self._steam_call(
                STEAM_PRIO_OFFERS, self.steam.get_trade_offers, use_webtoken=True)
            await self.accept_matching_offers(actionable, offers_steam)
            checked_steam = True
        return CheckResult(withdrawals=withdrawals, checked_steam=checked_steam)

    # ------------------------------------------------------------------ #
    # core matching logic
    # ------------------------------------------------------------------ #
    async def accept_matching_offers(self, offers_empire: list, offers_steam: dict) -> None:
        offers_steam = offers_steam.get("response", {}).get("trade_offers_received", [])
        tasks = []

        for oe in offers_empire[:]:
            oe_steamid64 = oe.get("metadata", {}).get("partner", {}).get("steam_id")
            oe_market_name = oe.get("item", {}).get("market_name")
            oe_item_id = oe.get("item_id")
            expires_at = oe.get("metadata", {}).get("expires_at")
            oe_expires_soon = (expires_at is not None and
                               int(expires_at) - int(time.time()) < DISPUTE_THRESHOLD_SECONDS)
            oe_created_at = oe.get("created_at")      # Empire trade created (UTC)
            oe_updated_at = oe.get("updated_at")      # Empire trade last update (UTC)
            oe_total_value = oe.get("total_value")
            oe_profile_url = oe.get("metadata", {}).get("partner", {}).get("profile_url")
            oe_steam_name = oe.get("metadata", {}).get("partner", {}).get("steam_name")
            oe_tradeoffer_id = oe.get("tradeoffer_id")
            oe_status = oe.get('status')

            if oe_expires_soon and oe_status != TradeStatus.DISPUTED:
                if await self._already_purchased(oe_tradeoffer_id):
                    self.log.info(f"[dispute] skip {oe_tradeoffer_id} — already recorded as "
                                f"purchased (mark-received likely failed earlier)")
                else:
                    await self.dispute_and_notify(
                        item_id=oe_item_id, market_name=oe_market_name,
                        created_at=oe_created_at, total_value=oe_total_value,
                        steam_name=oe_steam_name, steam_id64=oe_steamid64,
                        profile_url=oe_profile_url)

            for so in offers_steam[:]:
                so_tradeoffer_id = so.get("tradeofferid")
                so_steamid64 = self.usteamid_to_commid(so.get("accountid_other"))

                if not so.get("items_to_give"):
                    so_asset_id = int(list(so.get("items_to_receive", {}).keys())[0])
                    so_market_hash_name = next(
                        iter(so.get("items_to_receive", {}).values()), {}).get("market_hash_name")

                    if so_steamid64 == oe_steamid64 and so_market_hash_name == oe_market_name:
                        try:
                            accepted = await self._steam_call(
                                STEAM_PRIO_ACCEPT, self.steam.accept_trade_offer, so_tradeoffer_id)
                        except Exception as err:
                            self.log.error(f"[accept] steam offer {so_tradeoffer_id} "
                                         f"({oe_market_name} from {oe_steam_name}) failed: {err}")
                            break

                        # steampy returns the raw Steam JSON with NO success check, and
                        # the shape differs by path: a direct accept carries a 'tradeid',
                        # but an offer that needs mobile confirmation is auto-confirmed by
                        # steampy (needs_mobile_confirmation -> _confirm_transaction) and
                        # returns the ajaxop confirm response {'success': True} with NO
                        # 'tradeid'. A failed accept (e.g. a second accept of an already-
                        # delivered asset) returns a *truthy* error dict like
                        # {'strError': '... (28)'}. Accept EITHER success shape (tradeid,
                        # or success:True) but never one carrying strError, so a confirmed
                        # trade isn't misread as failed (which would skip mark-received /
                        # the purchase record and later dispute an item we already got).
                        accepted_ok = (
                            isinstance(accepted, dict)
                            and not accepted.get("strError")
                            and (accepted.get("tradeid") or accepted.get("success") is True))
                        if not accepted_ok:
                            reason = (accepted.get("strError")
                                      if isinstance(accepted, dict) else accepted)
                            self.log.error(f"[accept] steam offer {so_tradeoffer_id} "
                                         f"({oe_market_name} from {oe_steam_name}) NOT accepted: "
                                         f"{reason!r} — skipping mark-received/record")
                            break

                        self.log.info(f"[accept] steam offer {so_tradeoffer_id} from "
                                    f"{oe_steam_name} ({so_steamid64}) — {oe_market_name} accepted")
                        tasks.append(asyncio.create_task(self._mark_received_safe(
                            oe_item_id, so_tradeoffer_id, oe_tradeoffer_id, so_market_hash_name, oe_steam_name, so_steamid64)))
                        await self._record_purchase(
                            asset_id=so_asset_id, market_name=oe_market_name,
                            total_value=oe_total_value, seller_id=int(oe_steamid64),
                            seller_name=oe_steam_name, profile_url=oe_profile_url,
                            empire_tradeoffer_id=oe_tradeoffer_id,
                            steam_tradeoffer_id=int(so_tradeoffer_id),
                            empire_created_at=oe_created_at,
                            empire_confirmed_at=oe_updated_at)
                        offers_steam.remove(so)

                        break
                else:
                    await self._steam_call(
                        STEAM_PRIO_OFFERS, self.steam.decline_trade_offer, so_tradeoffer_id)
                    self.log.info(f"[decline] offer {so_tradeoffer_id} from {so_steamid64} "
                                f"— wants items from us")
                    offers_steam.remove(so)

        if offers_steam:
            self.log.info(f"[offers] {len(offers_steam)} unmatched offer(s)")

        if tasks:
            await asyncio.gather(*tasks)

    # ------------------------------------------------------------------ #
    # per-trade actions
    # ------------------------------------------------------------------ #
    async def _already_purchased(self, trade_id) -> bool:
        """Guard before disputing: True if this trade is already in the DB. On a DB
        error assume not purchased so a genuinely expiring trade still gets disputed."""
        try:
            return await self.db.check_trade_id_exists(trade_id)
        except Exception as err:
            self.log.error(f"[dispute] cannot verify trade {trade_id} before dispute: {err}")
            return False

    async def _record_purchase(self, asset_id, market_name, total_value, seller_id,
                               seller_name, profile_url, empire_tradeoffer_id,
                               steam_tradeoffer_id, empire_created_at,
                               empire_confirmed_at) -> None:
        """Persist the purchase. The Steam trade is already accepted at this point,
        so a DB failure means an unrecorded buy -> alert via Telegram to fix by hand.
        empire_tradeoffer_id = Empire's tradeoffer id (dedup key); steam_tradeoffer_id
        = the accepted Steam offer id; empire_created_at/_confirmed_at = Empire UTC
        timestamps."""
        try:
            await self.db.add_seller(steamid=seller_id, name=seller_name, profile_url=profile_url)
            # `label` IS the account id (fleet_run passes label=rt.account_id), so the
            # buy can be attributed without new plumbing. Registered once per process
            # to satisfy the FK; unlabelled (single-account/test) writes stay NULL.
            if self.label and not self._account_registered:
                await self.db.ensure_account(self.label)
                self._account_registered = True
            recorded = await self.db.add_purchase_skin(
                asset_id=asset_id, market_hash_name=market_name,
                purchase_price_empire=total_value,
                purchase_price_float=self.from_empire_to_float_converter(float(total_value)),
                seller_id=seller_id, empire_tradeoffer_id=empire_tradeoffer_id,
                steam_tradeoffer_id=steam_tradeoffer_id,
                purchased_date=self.current_date_str(),
                empire_created_at=empire_created_at,
                empire_confirmed_at=empire_confirmed_at,
                account_id=self.label or None)
        except Exception as db_err:
            self.log.error(f"[db] write failed for accepted trade {empire_tradeoffer_id}: {db_err}")
            await self._alert_unrecorded(
                market_name, total_value, seller_name, seller_id,
                empire_tradeoffer_id, steam_tradeoffer_id, profile_url, reason=str(db_err))
            return
        if not recorded:
            # No exception, but 0 rows inserted -> the item name isn't in `items`, so
            # the buy would have vanished silently. Alert to add it by hand.
            self.log.error(f"[db] purchase of {market_name} not recorded — item not in "
                         f"`items` (trade {empire_tradeoffer_id})")
            await self._alert_unrecorded(
                market_name, total_value, seller_name, seller_id,
                empire_tradeoffer_id, steam_tradeoffer_id, profile_url,
                reason="item not in `items` (0 rows inserted)")

    async def _alert_unrecorded(self, market_name, total_value, seller_name, seller_id,
                                empire_tradeoffer_id, steam_tradeoffer_id, profile_url,
                                reason: str) -> None:
        """Telegram alert for a buy that was accepted on Steam but not persisted, so
        it can be added by hand. Fires on both a DB error and a silent 0-row insert."""
        self._notify(
            f"⚠️ Trade accepted but NOT recorded in DB — add manually!\n\n"
            f"reason: {reason}\n"
            f"{market_name},\n"
            f"value: {total_value / 100},\n"
            f"seller: {seller_name} ({seller_id}),\n"
            f"empire_tradeoffer_id: {empire_tradeoffer_id},\n"
            f"steam_tradeoffer_id: {steam_tradeoffer_id},\n"
            f"profile url: {profile_url}")

    async def _mark_received_safe(self, item_id, tradeoffer_id, empire_offer_id, market_name, steam_name, steamid64 ) -> None:
        # NOTE: Empire's dispute/received endpoints are passed item_id here (not
        # tradeoffer_id as the docs label the path) — matches the working setup.
        try:
            await self.empire.mark_as_received(item_id)
            self.log.info(f"[recv] {market_name} (empire item {item_id}, empire offer "
                        f"{empire_offer_id}) marked as received")
        except CSGOEmpireError as err:
            if err.status == 404:
                self.log.warning(f"[recv] {market_name} (steam offer {tradeoffer_id}) "
                               f"not found on Empire (mark-as-received)")
            else:
                self.log.error(f"[recv] {market_name} (empire item {item_id}) "
                             f"mark-as-received failed: {err}")

    async def dispute_and_notify(self, item_id, market_name: str, created_at: str,
                                 total_value: int, steam_name: str, steam_id64: str,
                                 profile_url: str) -> None:
        try:
            await self.empire.dispute_trade(item_id)
        except CSGOEmpireError as err:
            self.log.error(f"[dispute] {market_name} (empire item {item_id}) "
                         f"failed on CSGOEmpire: {err}")
            return

        bought = (datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S")
                  .replace(tzinfo=timezone.utc)
                  .astimezone(LOCAL_TZ)
                  .strftime("%Y-%m-%d %H:%M:%S"))
        # Fire-and-forget the alert (send_message retries internally) so a slow Telegram
        # never blocks the trade-accept path — the dispute itself is already filed above.
        self._notify(f"Withdraw disputed! \n\n"
                     f"{market_name},\n"
                     f"bought: {bought},\n"
                     f"value: {total_value / 100},\n"
                     f"nick: {steam_name}\n"
                     f"steamid: {steam_id64},\n"
                     f"profile url: {profile_url}")

        self.log.info(f"[dispute] {market_name} — value {total_value / 100:.2f} C, "
                    f"bought {bought}, seller {steam_name} ({steam_id64})")
