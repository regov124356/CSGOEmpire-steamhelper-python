"""
Request-level debug instrumentation, extracted from csgoempire_client so the
production client stays clean and the probes can be reused by any other module.

Two independent, opt-in tools:

  RequestRateProbe
      Rolling count of outgoing requests per endpoint within a trailing window.
      On a 429 it logs how many requests (and which endpoints) we fired in that
      window, to pin down which burst tripped the rate limit.

  JsonlTracer
      One JSON object per line pairing each request with its response (status,
      timings, body) for offline analysis. Writes to ``logs/empire_debug.jsonl``
      by default; point different callers at different files to keep traces apart.

Both honour the ``DEBUG_TRACE_ENABLED`` env var (default on). Set it to ``0`` to
turn every method into a cheap no-op without touching call sites.

NOTE: JsonlTracer.trace does a blocking file append per call. It is fine for the
ad-hoc debugging it exists for, but keep it off any latency-critical hot path in
production (disable via the env var) — see CODE_REVIEW.md.
"""

import json
import os
import time
from collections import Counter, deque
from typing import Optional

from logger import logger

DEFAULT_TRACE_PATH = "logs/empire_debug.jsonl"
_ENV_FLAG = "DEBUG_TRACE_ENABLED"


def trace_enabled_default() -> bool:
    """Whether tracing is on unless a caller overrides it. Off only when the env
    var is explicitly falsey, so the default stays on for ad-hoc debugging."""
    return os.environ.get(_ENV_FLAG, "1").lower() not in ("0", "false", "no", "")


class RequestRateProbe:
    """Counts outgoing requests per endpoint in a trailing ``window`` seconds and
    reports the breakdown when the API returns a 429."""

    def __init__(self, window: float, *, enabled: Optional[bool] = None):
        self.window = window
        self.enabled = trace_enabled_default() if enabled is None else enabled
        self._calls: deque[tuple[float, str]] = deque()

    def record(self, endpoint_key: str) -> None:
        """Note one outgoing request, keyed by a normalised endpoint string."""
        if not self.enabled:
            return
        now = time.monotonic()
        self._calls.append((now, endpoint_key))
        cutoff = now - self.window
        while self._calls and self._calls[0][0] < cutoff:
            self._calls.popleft()

    def report_429(self, method: str, path: str) -> None:
        """Log the trailing-window request count + per-endpoint breakdown."""
        if not self.enabled:
            return
        now = time.monotonic()
        cutoff = now - self.window
        recent = [ep for ts, ep in self._calls if ts >= cutoff]
        breakdown = ", ".join(f"{ep}={n}" for ep, n in Counter(recent).most_common())
        logger.warning(
            f"[ratelimit-debug] 429 on {method} {path} — "
            f"{len(recent)} requests this process in trailing "
            f"{self.window:.0f}s | {breakdown}")


class JsonlTracer:
    """Append one JSON line per request/response to ``path``. ``next_seq`` hands
    out monotonically increasing ids so a caller can correlate retries of one
    logical call across multiple trace lines."""

    def __init__(self, path: str = DEFAULT_TRACE_PATH, *,
                 enabled: Optional[bool] = None):
        self.path = path
        self.enabled = trace_enabled_default() if enabled is None else enabled
        self._seq = 0

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def trace(self, rec: dict) -> None:
        if not self.enabled:
            return
        try:
            rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            line = json.dumps(rec, default=str)
            if len(line) > 4000:  # keep bodies bounded but the line valid JSON
                rec["body"] = str(rec.get("body"))[:1500] + "...<truncated>"
                line = json.dumps(rec, default=str)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
