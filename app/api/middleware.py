"""Access logging and per-key CORS for the read API."""

import logging
import time
from datetime import datetime, timezone

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.auth import normalize_origin
from app.db import session_scope
from app.models import AccessLog, ApiClient

log = logging.getLogger("app.api.access")

LOGGED_PREFIXES = ("/v1/", "/admin/api/", "/auth/")
CORS_PREFIX = "/v1/"
CORS_CACHE_SECONDS = 30


class _OriginCache:
    """Union of allowed_origins across usable keys, refreshed every CORS_CACHE_SECONDS.

    Browsers send CORS preflights without the API key, so the preflight can only check that *some*
    key allows the site; the key itself is checked against its own list on the real request.
    """

    def __init__(self) -> None:
        self._origins: set[str] = set()
        self._loaded_at = 0.0

    def invalidate(self) -> None:
        self._loaded_at = 0.0

    def _load(self) -> set[str]:
        now = datetime.now(timezone.utc)
        with session_scope() as s:
            rows = s.scalars(
                select(ApiClient.allowed_origins).where(
                    ApiClient.active.is_(True),
                    (ApiClient.expires_at.is_(None)) | (ApiClient.expires_at > now),
                )
            ).all()
        return {o for origins in rows for o in origins}

    async def allows(self, origin: str) -> bool:
        if time.monotonic() - self._loaded_at > CORS_CACHE_SECONDS:
            self._origins = await run_in_threadpool(self._load)
            self._loaded_at = time.monotonic()
        if "*" in self._origins:
            return True
        try:
            return normalize_origin(origin) in self._origins
        except ValueError:
            return False


origin_cache = _OriginCache()


def _cors_headers(origin: str) -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Expose-Headers": "Retry-After, X-Quota-Limit, X-Quota-Remaining",
        "Vary": "Origin",
    }


def _write_log(entry: dict) -> None:
    try:
        with session_scope() as s:
            s.add(AccessLog(**entry))
            s.commit()
    except Exception:  # logging must never break a request
        log.exception("Could not write access log entry")


class AccessMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        origin = request.headers.get("origin")
        cors_ok = bool(origin) and path.startswith(CORS_PREFIX) and await origin_cache.allows(origin)

        if request.method == "OPTIONS" and path.startswith(CORS_PREFIX) and origin:
            if not cors_ok:
                return Response(status_code=403)
            return Response(
                status_code=204,
                headers={
                    **_cors_headers(origin),
                    "Access-Control-Allow-Methods": "GET, OPTIONS",
                    "Access-Control-Allow-Headers": "X-API-Key, Content-Type",
                    "Access-Control-Max-Age": "600",
                },
            )

        started = time.perf_counter()
        status, error = 500, None
        try:
            response = await call_next(request)
            status = response.status_code
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:500]
            raise
        finally:
            if path.startswith(LOGGED_PREFIXES):
                state = request.state
                entry = {
                    "ts": datetime.now(timezone.utc),
                    "client_id": getattr(state, "client_id", None),
                    "user_id": getattr(state, "user_id", None),
                    "method": request.method,
                    "path": path[:500],
                    "query": (request.url.query or None) and request.url.query[:1000],
                    "status": status,
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "ip": request.client.host if request.client else None,
                    "origin": (origin or None) and origin[:300],
                    "user_agent": (request.headers.get("user-agent") or None) and request.headers["user-agent"][:300],
                    "error": error or getattr(state, "auth_error", None),
                }
                await run_in_threadpool(_write_log, entry)

        if cors_ok:
            response.headers.update(_cors_headers(origin))
        for k, v in getattr(request.state, "quota_headers", {}).items():
            response.headers[k] = v
        return response
