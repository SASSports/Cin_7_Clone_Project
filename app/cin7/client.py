"""Minimal Cin7 Omni API v1 client: basic auth, rate limiting, retries, pagination."""

from __future__ import annotations

import logging
import random
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.config import Settings

log = logging.getLogger(__name__)

MAX_RETRIES = 5
# A Retry-After longer than this means a daily cap was hit: fail now instead of sleeping for hours.
MAX_RETRY_WAIT_SECONDS = 120


class Cin7Error(RuntimeError):
    pass


class Cin7AuthError(Cin7Error):
    pass


class Cin7BudgetExceeded(Cin7Error):
    pass


class Cin7RateLimited(Cin7Error):
    """Cin7 asked us to wait longer than we are willing to (usually the 5000/day cap)."""

    def __init__(self, retry_after_seconds: float) -> None:
        self.retry_after_seconds = retry_after_seconds
        resume = datetime.now(timezone.utc) + timedelta(seconds=retry_after_seconds)
        super().__init__(
            f"Cin7 rate limit hit (likely the 5000 calls/day cap); Retry-After {int(retry_after_seconds)}s, "
            f"calls allowed again around {resume:%Y-%m-%d %H:%M} UTC"
        )


class RateLimiter:
    """Sliding-window limiter enforcing several (window_seconds, max_calls) limits at once."""

    def __init__(
        self,
        limits: list[tuple[float, int]],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._limits = [(float(w), int(n), deque()) for w, n in limits if n > 0]
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()

    def acquire(self) -> None:
        with self._lock:
            while True:
                now = self._clock()
                wait = 0.0
                for window, max_calls, stamps in self._limits:
                    while stamps and now - stamps[0] >= window:
                        stamps.popleft()
                    if len(stamps) >= max_calls:
                        wait = max(wait, window - (now - stamps[0]))
                if wait <= 0:
                    for _, _, stamps in self._limits:
                        stamps.append(now)
                    return
                self._sleep(wait)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


class Cin7Client:
    def __init__(
        self,
        settings: Settings,
        *,
        http: httpx.Client | None = None,
        limiter: RateLimiter | None = None,
        on_call: Callable[[], None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if http is None:
            if not settings.cin7_username or not settings.cin7_api_key:
                raise Cin7Error("CIN7_USERNAME and CIN7_API_KEY must be set")
            http = httpx.Client(
                base_url=settings.cin7_base_url.rstrip("/") + "/",
                auth=(settings.cin7_username, settings.cin7_api_key),
                timeout=settings.cin7_timeout_seconds,
                headers={"Accept": "application/json"},
            )
        self.http = http
        self.page_size = settings.cin7_page_size
        self.limiter = limiter or RateLimiter(
            [(1.0, settings.cin7_max_per_second), (60.0, settings.cin7_max_per_minute)]
        )
        self.on_call = on_call
        self._sleep = sleep
        self.calls = 0

    def close(self) -> None:
        self.http.close()

    def _backoff(self, attempt: int, retry_after: str | None = None) -> None:
        delay = _retry_after_seconds(retry_after) or 0.0
        if delay <= 0:
            delay = min(60.0, 2.0**attempt) + random.random()
        self._sleep(delay)

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        attempt = 0
        while True:
            if self.on_call:
                self.on_call()  # may raise Cin7BudgetExceeded
            self.limiter.acquire()
            self.calls += 1
            try:
                resp = self.http.get(path, params=params)
            except httpx.TransportError as exc:
                if attempt >= MAX_RETRIES:
                    raise Cin7Error(f"GET {path} failed after retries: {exc}") from exc
                log.warning("GET %s transport error (%s), retrying", path, exc)
                self._backoff(attempt)
                attempt += 1
                continue

            if resp.status_code in (401, 403):
                raise Cin7AuthError(f"Cin7 rejected credentials ({resp.status_code})")
            if resp.status_code == 429:
                wait = _retry_after_seconds(resp.headers.get("Retry-After"))
                if wait is not None and wait > MAX_RETRY_WAIT_SECONDS:
                    raise Cin7RateLimited(wait)
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt >= MAX_RETRIES:
                    raise Cin7Error(f"GET {path} returned {resp.status_code} after retries")
                log.warning("GET %s returned %s, retrying", path, resp.status_code)
                self._backoff(attempt, resp.headers.get("Retry-After"))
                attempt += 1
                continue
            if resp.status_code >= 400:
                raise Cin7Error(f"GET {path} returned {resp.status_code}: {resp.text[:500]}")
            try:
                return resp.json()
            except ValueError as exc:
                raise Cin7Error(f"GET {path} returned invalid JSON") from exc

    def paginate(
        self, path: str, *, where: str | None = None, order: str | None = None
    ) -> Iterator[list[dict[str, Any]]]:
        page = 1
        while True:
            params: dict[str, Any] = {"page": page, "rows": self.page_size}
            if where:
                params["where"] = where
            if order:
                params["order"] = order
            batch = self.get(path, params)
            if not isinstance(batch, list):
                raise Cin7Error(f"GET {path} expected a list, got {type(batch).__name__}")
            if not batch:
                return
            yield batch
            if len(batch) < self.page_size:
                return
            page += 1
