import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from fastapi import Cookie, Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.auth import hash_key, ip_allowed, origin_allowed, user_for_token
from app.config import get_settings
from app.db import get_db
from app.models import ApiClient, ApiClientUsage, User

SESSION_COOKIE = "c7_session"


class KeyRateLimiter:
    """In-memory, per-process sliding window limit per API client."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._hits: dict[int, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, client_id: int, limit: int | None = None) -> bool:
        limit = self.per_minute if limit is None else limit
        if limit <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(client_id, deque())
            while hits and now - hits[0] >= 60:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            return True


rate_limiter = KeyRateLimiter(get_settings().api_rate_limit_per_minute)


def client_ip(request: Request) -> str | None:
    # uvicorn --proxy-headers already resolves X-Forwarded-For from trusted proxies into request.client
    return request.client.host if request.client else None


def _deny(request: Request, code: int, message: str, headers: dict[str, str] | None = None) -> HTTPException:
    request.state.auth_error = message
    return HTTPException(code, message, headers=headers)


def _count_request(session: Session, client_id: int) -> int:
    """Add one request to today's usage for the client and return the new count."""
    today = datetime.now(timezone.utc).date()
    stmt = (
        insert(ApiClientUsage)
        .values(client_id=client_id, day=today, requests=1)
        .on_conflict_do_update(
            index_elements=[ApiClientUsage.client_id, ApiClientUsage.day],
            set_={"requests": ApiClientUsage.requests + 1},
        )
        .returning(ApiClientUsage.requests)
    )
    return session.execute(stmt).scalar_one()


def require_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    session: Session = Depends(get_db),
) -> ApiClient:
    # FastAPI caches this per request, so the checks and counters run once even when a route
    # also asks for the client.
    unauthorized = {"WWW-Authenticate": "ApiKey"}
    if not x_api_key:
        raise _deny(request, status.HTTP_401_UNAUTHORIZED, "Missing or invalid API key", unauthorized)
    client = session.scalar(
        select(ApiClient).where(ApiClient.key_hash == hash_key(x_api_key), ApiClient.active.is_(True))
    )
    if client is None or "read" not in client.scope_list:
        raise _deny(request, status.HTTP_401_UNAUTHORIZED, "Missing or invalid API key", unauthorized)
    request.state.client_id = client.id
    now = datetime.now(timezone.utc)

    if client.expires_at is not None and client.expires_at <= now:
        raise _deny(request, status.HTTP_401_UNAUTHORIZED, "API key has expired", unauthorized)
    if not ip_allowed(client, client_ip(request)):
        raise _deny(request, status.HTTP_403_FORBIDDEN, "API key is not allowed from this IP address")
    origin = request.headers.get("origin")
    if origin and client.allowed_origins and not origin_allowed(client, origin):
        raise _deny(request, status.HTTP_403_FORBIDDEN, "API key is not allowed from this website")
    if not rate_limiter.allow(client.id, client.rate_limit_per_minute):
        raise _deny(request, status.HTTP_429_TOO_MANY_REQUESTS, "Rate limit exceeded", {"Retry-After": "60"})

    used = _count_request(session, client.id)
    if client.last_used_at is None or now - client.last_used_at > timedelta(minutes=1):
        client.last_used_at = now
    session.commit()
    if client.daily_quota is not None:
        if used > client.daily_quota:
            midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), timezone.utc)
            raise _deny(
                request,
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Daily request quota exceeded",
                {"Retry-After": str(int((midnight - now).total_seconds()) + 1)},
            )
        request.state.quota_headers = {
            "X-Quota-Limit": str(client.daily_quota),
            "X-Quota-Remaining": str(client.daily_quota - used),
        }
    return client


def current_user(
    request: Request,
    session: Session = Depends(get_db),
    cookie_token: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    authorization: str | None = Header(default=None),
) -> User:
    """Console user from the session cookie, or `Authorization: Bearer <session token>` for scripts."""
    token = cookie_token
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    user = user_for_token(session, token) if token else None
    if user is None:
        raise _deny(request, status.HTTP_401_UNAUTHORIZED, "Sign in required")
    request.state.user_id = user.id
    return user


def require_admin(request: Request, user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise _deny(request, status.HTTP_403_FORBIDDEN, "Admin role required")
    return user
