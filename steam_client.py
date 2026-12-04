import base64
import json
import sys
import threading
import time

from steampy.client import SteamClient as SteampyClient
from steampy.exceptions import InvalidCredentials
from steampy.login import LoginExecutor
from steampy.models import SteamUrl
from steampy.utils import account_id_to_steam_id

from logger import logger


def _finalize_login(self):
    """steampy 1.2.0 posts /jwt/finalizelogin without Origin/Referer; Steam now
    answers that with an empty 403, which steampy reports as a JSONDecodeError.
    Same request, plus the headers the browser sends."""
    data = {
        "nonce": self.refresh_token,
        "sessionid": self.session.cookies["sessionid"],
        "redir": f"{SteamUrl.COMMUNITY_URL}/login/home/?goto=",
    }
    headers = {"Referer": f"{SteamUrl.COMMUNITY_URL}/", "Origin": SteamUrl.COMMUNITY_URL}
    return self.session.post(SteamUrl.LOGIN_URL + "/jwt/finalizelogin", data=data, headers=headers)


LoginExecutor._finalize_login = _finalize_login

# Refresh the login this many seconds before the access token actually expires,
# so a request never goes out on an about-to-die token.
REFRESH_MARGIN = 300
# Fallback when the token's exp can't be read (format change): re-login once the
# session is at least this old, instead of re-logging in on every request.
MAX_TOKEN_AGE = 12 * 3600

# CS2 (appid 730) inventory contexts that BOTH count toward Steam's 1000-item
# limit. Context 2 is the small "loose" inventory Empire's API reports; context 16
# holds the bulk (the cases the bot accumulates). The cap must sum both.
CS2_INVENTORY_CONTEXTS = (2, 16)


class SteamInventoryRateLimited(RuntimeError):
    """Steam answered the community inventory endpoint with 429: this IP is being
    throttled (for hours). Never retried in place — callers back off instead."""


class SteamClient(SteampyClient):
    """Steam-side operations only: login, trade offers, inventory tokens.

    steampy sets ``_access_token`` once at login and never refreshes it, and the
    logged-in session cookies expire with it. Rather than wrapping each call,
    ``__getattribute__`` ensures a live token (``_ensure_session``) before *any*
    public method runs, re-logging in only when the token is at/near expiry. So
    every steampy method that needs the webtoken/session — current or
    newly-used — is covered with no per-method boilerplate. The check is local
    (reads the JWT ``exp``); no network call unless a refresh is actually needed.

    CSGOEmpire API calls live in csgoempire_client.CSGOEmpireClient and the
    business logic wiring the two together lives in trade_bot.TradeBot.
    """

    # Public methods that must NOT trigger a token check: they either run *as
    # part of* the refresh (login) or are session-management primitives, so
    # wrapping them would recurse or fire before the session even exists.
    _NO_ENSURE = frozenset({"login", "logout", "is_session_alive"})

    def __init__(self, api_key: str, username: str, password: str, steam_guard: str):
        super().__init__(api_key=api_key)
        # Steam calls reach here via asyncio.to_thread and the Empire loop can
        # ask for the token concurrently with the offers loop; serialise refresh
        # so concurrent callers don't trigger overlapping re-logins.
        self._session_lock = threading.Lock()
        self._last_login = 0.0
        logger.info("Logging in to steam...")
        try:
            super().login(username=username, password=password, steam_guard=steam_guard)
            self._last_login = time.time()
            logger.info("Logged in.")
        except (InvalidCredentials, ValueError) as err:
            logger.error(f"Error: {err}")
            sys.exit()

    def _fetch_trade_partner_id(self, trade_offer_id: str) -> str:
        """steampy 1.2.0 scrapes `g_ulTradePartnerSteamID` from the offer page HTML;
        Steam no longer serves it there, so accept_trade_offer fails with
        'substring not found'. Take the partner from the API's accountid_other."""
        offer = self.get_trade_offer(trade_offer_id, use_webtoken=True)
        return account_id_to_steam_id(offer["response"]["offer"]["accountid_other"])

    # ------------------------------------------------------------------ #
    # token freshness
    # ------------------------------------------------------------------ #
    @staticmethod
    def _jwt_exp(token: str) -> int | None:
        """Read the ``exp`` claim from a JWT access token without verifying it."""
        try:
            payload_b64 = token.split(".")[1]
            payload_b64 += "=" * (-len(payload_b64) % 4)  # restore base64 padding
            payload = json.loads(base64.urlsafe_b64decode(payload_b64))
            return int(payload["exp"])
        except (AttributeError, IndexError, ValueError, KeyError, TypeError):
            return None

    def _token_expired(self) -> bool:
        if not self._access_token:
            return True
        exp = self._jwt_exp(self._access_token)
        if exp is not None:
            return time.time() >= exp - REFRESH_MARGIN
        # exp unreadable -> fall back to age so we don't re-login every request.
        return time.time() - self._last_login >= MAX_TOKEN_AGE

    def _refresh_session(self) -> None:
        logger.info("Steam token near/at expiry; re-logging in...")
        # steampy logs in on the *same* requests.Session; cookies left from the
        # previous login (a 'sessionid' on multiple domains) make its finalize
        # step raise CookieConflictError. Clear them so the re-login is clean.
        self._session.cookies.clear()
        self.was_login_executed = False
        self.login(self.username, self._password, self.steam_guard_string)
        self._last_login = time.time()

    def _ensure_session(self) -> None:
        """Re-login before a request if the access token is at/near expiry.
        Cheap and lock-guarded; no network unless a refresh is actually needed."""
        with self._session_lock:
            if self._token_expired():
                self._refresh_session()

    # ------------------------------------------------------------------ #
    # generic interception: ensure a live token before any public method
    # ------------------------------------------------------------------ #
    def __getattribute__(self, name: str):
        attr = super().__getattribute__(name)
        # Only public callables; skip dunders/privates, plain attributes, and the
        # methods used during the refresh itself (see _NO_ENSURE).
        if name.startswith("_") or not callable(attr):
            return attr
        if name in SteamClient._NO_ENSURE:
            return attr

        def _with_session(*args, **kwargs):
            self._ensure_session()
            return attr(*args, **kwargs)

        return _with_session

    def send_trade_offer(self, asset_ids, trade_offer_url: str,
                         message: str = "", contexts=CS2_INVENTORY_CONTEXTS) -> dict:
        """Send the items in `asset_ids` to the buyer's trade URL.

        Needed because nothing on CSFloat's side composes the delivery offer:
        measured 2026-07-31, neither /trades/bulk/accept nor GET /trades/{id}
        produced one over 7 minutes with the browser closed. Their extension does
        it, so a headless flow has to build the offer itself.

        CS2 splits an inventory across contexts 2 and 16 and only the owner knows
        which holds a given asset, so each context is tried in turn; Steam simply
        rejects the offer when the item is not in the one we asked for. steampy
        mobile-confirms the offer itself on success.
        """
        from steampy.models import Asset, GameOptions

        errors = []
        for context in contexts:
            game = GameOptions("730", str(context))
            items = [Asset(str(a), game) for a in asset_ids]
            response = self.make_offer_with_url(items, [], trade_offer_url, message)
            if response.get("tradeofferid"):
                logger.info(f"[steam] oferta {response['tradeofferid']} wysłana "
                            f"(kontekst {context})")
                return response
            errors.append(f"ctx {context}: {response.get('strError') or response}")
        raise RuntimeError("nie udało się złożyć oferty — " + "; ".join(errors))

    def pending_confirmation_count(self) -> int:
        """How many mobile confirmations are actually waiting.

        Cheap pre-check: an offer sent via make_offer_with_url is usually
        confirmed on the spot, yet CSFloat can keep reporting Steam state 9
        (CreatedNeedsConfirmation) for minutes afterwards. Without this, that
        stale state sends us confirming things that are already done, and steampy
        answers with a bare ConfirmationExpected that reads like a real failure.
        """
        from steampy.confirmation import ConfirmationExecutor

        # steampy already parsed the guard (file path OR json string) at login.
        guard = self.steam_guard
        executor = ConfirmationExecutor(guard["identity_secret"], guard["steamid"],
                                        self._session)
        try:
            return len(executor._get_confirmations())
        except Exception:
            # Non-200 from the confirmations page: unknown, not "none".
            return -1

    # Outgoing offers that still hold our items: Active (2), needs our mobile
    # confirmation (9), in escrow (11). Anything here must not be sent again.
    _OUTGOING_LIVE_STATES = frozenset({2, 9, 11})

    def outgoing_offer_assets(self) -> dict[str, tuple[str, int]]:
        """``{assetid: (tradeofferid, state)}`` for every item already in one of OUR
        live outgoing offers. The delivery dedup guard: CSFloat only links an offer
        we compose ~3 min later, and a send whose confirmation step raised still
        created the offer — without this, a rerun would send the item twice.

        steampy's get_trade_offers keeps only state 2, hiding offers still waiting
        on confirmation (9), so this reads the raw Web API response. Raises if Steam
        doesn't answer — the caller must then NOT send (unknown != none)."""
        params = {"access_token": self._access_token,
                  "get_sent_offers": 1, "get_received_offers": 0,
                  "get_descriptions": 0, "language": "english",
                  # active_only + a cutoff also returns every offer whose state
                  # changed in the last day, so a fresh state-9 offer is listed
                  # whether or not Steam counts it as "active"; we filter by
                  # state ourselves below.
                  "active_only": 1, "historical_only": 0,
                  "time_historical_cutoff": int(time.time()) - 86400}
        response = self._try_to_get_trade_offers(params, 3)
        if response is None or "response" not in response:
            raise RuntimeError("cannot read outgoing trade offers from Steam")
        out: dict[str, tuple[str, int]] = {}
        for offer in response["response"].get("trade_offers_sent", []):
            state = offer.get("trade_offer_state")
            if state not in self._OUTGOING_LIVE_STATES:
                continue
            for item in offer.get("items_to_give") or []:
                out[str(item.get("assetid"))] = (str(offer.get("tradeofferid")), state)
        return out

    def confirm_trade_offer(self, trade_offer_id: str) -> dict:
        """Mobile-confirm an OUTGOING offer that is waiting on us.

        CSFloat composes the delivery offer from our account after a sale is
        accepted; it lands in Steam state 9 (CreatedNeedsConfirmation) and ships
        only once confirmed with the identity_secret.

        Public on purpose: steampy's _confirm_transaction is private, so
        __getattribute__ would not run the token-freshness hook for it, and a
        stale session is exactly how a confirmation silently fails.
        """
        return self._confirm_transaction(trade_offer_id)

    def get_access_token(self) -> str:
        """Fresh Steam access token (used by TradeBot to feed CSGOEmpire).
        The token is kept live by __getattribute__'s _ensure_session hook."""
        return self._access_token

    # Steam's community inventory endpoint frequently returns a transient 500/429 or a
    # 200-with-success:false. A single failure would go stale -> the bidder fail-safe
    # blocks ALL buying, so retry a few times (blocking sleep; we're in a worker thread)
    # before giving up and letting the snapshot go stale.
    _INV_RETRIES = 4
    _INV_RETRY_BACKOFF = 1.5   # seconds, multiplied by attempt

    def _fetch_inventory_page(self, url: str, ctx) -> dict:
        last = None
        for attempt in range(1, self._INV_RETRIES + 1):
            try:
                resp = self._session.get(url, timeout=30)
                if resp.status_code == 429:
                    # Steam is throttling this IP (the block lasts hours). Retrying
                    # seconds later only feeds it — stop at once and let the caller
                    # back off (SteamRateLimiter.note_inventory_429).
                    raise SteamInventoryRateLimited(
                        f"steam inventory ctx {ctx}: HTTP 429 (IP throttled)")
                if resp.status_code >= 500:
                    last = f"HTTP {resp.status_code}"
                else:
                    resp.raise_for_status()
                    data = resp.json()
                    # 200 with success:false = throttled/transient; trusting it would
                    # UNDER-count (unsafe: the cap thinks there's room). Empty inventory
                    # legitimately returns success:1 with no assets.
                    if data.get("success"):
                        return data
                    last = f"success={data.get('success')!r}"
            except SteamInventoryRateLimited:
                raise
            except Exception as e:   # network / decode — retry
                last = repr(e)
            if attempt < self._INV_RETRIES:
                logger.warning(f"[steam-inv] ctx {ctx} attempt "
                               f"{attempt}/{self._INV_RETRIES} failed ({last}) — retrying")
                time.sleep(self._INV_RETRY_BACKOFF * attempt)
        raise RuntimeError(f"steam inventory ctx {ctx} fetch failed after "
                           f"{self._INV_RETRIES} attempts: {last}")

    def count_cs2_items(self, contexts=CS2_INVENTORY_CONTEXTS) -> int:
        """Total physical CS2 items across the inventory contexts that count toward
        Steam's 1000-item limit. CS2 (appid 730) splits items across TWO contexts —
        2 and 16 — and BOTH count toward the cap (Empire's inventory API only sees
        context 2, so it badly undercounts). Storage Unit *contents* are not listed
        here (a unit shows as one item), so they correctly don't count. Paginates via
        start_assetid. Retries transient Steam errors per page. Blocking (requests) —
        call via asyncio.to_thread."""
        steam_id = self.get_steam_id()
        total = 0
        for ctx in contexts:
            start = None
            while True:
                # count=1000: Steam's per-account CS2 cap is 1000 items, so one page
                # always covers a context — no point asking for more (smaller pages also
                # tend to 500 less on this flaky endpoint).
                url = (f"https://steamcommunity.com/inventory/{steam_id}/730/{ctx}"
                       f"?l=english&count=1000")
                if start:
                    url += f"&start_assetid={start}"
                data = self._fetch_inventory_page(url, ctx)
                total += len(data.get("assets", []))
                if data.get("more_items"):
                    start = data.get("last_assetid")
                    continue
                break
        return total
