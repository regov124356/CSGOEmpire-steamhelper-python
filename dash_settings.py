"""Live, dashboard-editable bot settings (stored as one JSON doc in Redis).

The dashboard writes ``dash:settings``; the bidder (separate process) and the main
process' PriceService read it through a ``SettingsCache`` that refreshes in the
background, so the bidding hot path never awaits Redis. Missing / invalid fields
fall back to DEFAULTS, so a bot started without a dashboard behaves exactly as
before (nothing paused, nothing excluded, original pricing guards).

Item rules (``include_patterns`` / ``exclude_patterns``): a rule is a glob over the
market name ("* Case", "Sticker | *") or ``field:glob`` over Empire's item_search
fields — category, type, sub_type, rarity ("category:Container", "type:Knife").
Matching is case-insensitive.
"""

import asyncio
import fnmatch
import json
import time

SETTINGS_KEY = "dash:settings"
TRACK_REQUESTS_KEY = "dash:track_requests"   # set of names the bidder wants priced
CONTROL_KEY = "dash:control"                 # one pending bot command (stop/restart/quit)
CONTROL_ACTIONS = ("stop", "restart", "quit")
RESTART_EXIT_CODE = 3                        # main.py exit code asking run.bat to relaunch

RULE_FIELDS = ("category", "type", "sub_type", "rarity")

DEFAULTS = {
    "bidding_paused": False,
    "buynow_enabled": True,
    "blacklist": [],            # exact market names never bid on
    "max_bid": None,            # coins; global cap on any single bid (None = off)
    "bo_cap_factor": 1.10,      # valuation <= buy order x this (>= $1 items)
    "max_price_jump": 0.25,     # > this above last valuation -> buy order only
    "include_patterns": [],     # auto-track names matching these (if auto_track)
    "exclude_patterns": [],     # never bid on matches
    "disabled_items": [],       # tracked but switched off (not priced, not bid)
    "auto_track": False,
    "max_tracked": 60,          # pricing throughput cap (CSFloat /listings 200/h)
}

_LIMITS = {
    "bo_cap_factor": (1.0, 2.0),
    "max_price_jump": (0.05, 2.0),
    "max_tracked": (1, 500),
}


class SettingsError(ValueError):
    pass


def _str_list(value, field):
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise SettingsError(f"{field}: expected a list of strings")
    out = []
    for v in value:
        v = v.strip()
        if v and v not in out:
            out.append(v)
    return out


def validate(patch: dict) -> dict:
    """Validate a partial update; returns the cleaned patch or raises SettingsError."""
    if not isinstance(patch, dict):
        raise SettingsError("expected a JSON object")
    clean = {}
    for key, value in patch.items():
        if key not in DEFAULTS:
            raise SettingsError(f"unknown setting: {key}")
        if key in ("bidding_paused", "buynow_enabled", "auto_track"):
            if not isinstance(value, bool):
                raise SettingsError(f"{key}: expected true/false")
            clean[key] = value
        elif key in ("blacklist", "include_patterns", "exclude_patterns", "disabled_items"):
            clean[key] = _str_list(value, key)
        elif key == "max_bid":
            if value is None:
                clean[key] = None
            elif isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                clean[key] = float(value)
            else:
                raise SettingsError("max_bid: expected a positive number or null")
        else:
            lo, hi = _LIMITS[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not lo <= value <= hi:
                raise SettingsError(f"{key}: expected a number in [{lo}, {hi}]")
            clean[key] = int(value) if key == "max_tracked" else float(value)
    return clean


def merged(raw) -> dict:
    """DEFAULTS overlaid with whatever valid fields the stored doc holds."""
    out = dict(DEFAULTS)
    if not raw:
        return out
    try:
        stored = json.loads(raw)
    except (TypeError, ValueError):
        return out
    if not isinstance(stored, dict):
        return out
    for key, value in stored.items():
        try:
            out.update(validate({key: value}))
        except SettingsError:
            pass   # one bad field never disables the rest
    return out


async def load(redis) -> dict:
    return merged(await redis.get(SETTINGS_KEY))


async def update(redis, patch: dict) -> dict:
    """Validate + merge a partial update into the stored doc; returns the result."""
    clean = validate(patch)
    current = await load(redis)
    current.update(clean)
    await redis.set(SETTINGS_KEY, json.dumps(current))
    return current


# --------------------------------------------------------------------------- #
# rule matching
# --------------------------------------------------------------------------- #
def rule_matches(rule: str, market_name: str, search: dict | None = None) -> bool:
    rule = rule.strip()
    if not rule:
        return False
    field, sep, pattern = rule.partition(":")
    if sep and field.strip().lower() in RULE_FIELDS:
        value = (search or {}).get(field.strip().lower())
        return value is not None and fnmatch.fnmatchcase(
            str(value).lower(), pattern.strip().lower())
    return fnmatch.fnmatchcase((market_name or "").lower(), rule.lower())


def any_rule(rules, market_name: str, search: dict | None = None) -> bool:
    return any(rule_matches(r, market_name, search) for r in rules)


# --------------------------------------------------------------------------- #
# cached reader (no I/O on the hot path)
# --------------------------------------------------------------------------- #
class SettingsCache:
    """Holds the latest settings; ``run()`` refreshes them from Redis every
    ``interval`` seconds. Reads (``get``/attributes) are plain dict lookups. On a
    Redis error the last good settings stay in force."""

    def __init__(self, redis=None, interval: float = 2.0):
        self.redis = redis
        self.interval = interval
        self.data = dict(DEFAULTS)
        self.loaded_at = 0.0

    def get(self, key):
        return self.data.get(key, DEFAULTS.get(key))

    async def refresh(self) -> None:
        if self.redis is None:
            return
        self.data = merged(await self.redis.get(SETTINGS_KEY))
        self.loaded_at = time.time()

    async def run(self) -> None:
        while True:
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(self.interval)

    # convenience predicates -------------------------------------------------
    def excluded(self, market_name: str, search: dict | None = None) -> bool:
        return (market_name in self.get("blacklist")
                or any_rule(self.get("exclude_patterns"), market_name, search))

    def disabled(self, market_name: str) -> bool:
        return market_name in self.get("disabled_items")

    def wants_tracking(self, market_name: str, search: dict | None = None) -> bool:
        return (bool(self.get("auto_track"))
                and any_rule(self.get("include_patterns"), market_name, search)
                and not self.excluded(market_name, search))
