import base64
import json
import sys
import threading
import time

from steampy.client import SteamClient as SteampyClient
from steampy.exceptions import InvalidCredentials

from logger import logger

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
