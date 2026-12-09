"""Admin console API: sign-in, users, API keys with grants, and the access log."""

import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.api.deps import SESSION_COOKIE, client_ip, current_user, require_admin
from app.api.middleware import origin_cache
from app.api.schemas import Page
from app.auth import (
    VALID_ROLES,
    apply_grants,
    authenticate,
    check_password_policy,
    create_api_client,
    create_session,
    create_user,
    end_all_sessions,
    end_session,
    hash_password,
    revoke_api_client,
)
from app.config import get_settings
from app.db import get_db
from app.models import AccessLog, ApiClient, ApiClientUsage, User

auth_router = APIRouter(prefix="/auth", tags=["console auth"])
admin_router = APIRouter(prefix="/admin/api", tags=["console admin"], dependencies=[Depends(current_user)])


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(422, str(exc))


# --- Schemas ---------------------------------------------------------------------------------


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    email: str
    name: str
    role: str
    active: bool
    created_at: datetime
    last_login_at: datetime | None


class LoginIn(BaseModel):
    email: str
    password: str


class UserCreate(BaseModel):
    email: str
    name: str = ""
    password: str
    role: str = "viewer"


class UserUpdate(BaseModel):
    name: str | None = None
    role: str | None = None
    active: bool | None = None
    password: str | None = None


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


class KeyGrants(BaseModel):
    scopes: str = Field("read", description='"read" or "read read:cost"')
    rate_limit_per_minute: int | None = Field(None, description="Requests per minute; null = server default")
    daily_quota: int | None = Field(None, description="Requests per UTC day; null = unlimited")
    allowed_origins: list[str] = Field(
        default_factory=list, description="Websites allowed to call from a browser, e.g. https://shop.example.com"
    )
    allowed_ips: list[str] = Field(default_factory=list, description="IPs or CIDR ranges; empty = any")
    expires_at: datetime | None = Field(None, description="null = never expires")


class KeyCreate(KeyGrants):
    name: str
    notes: str | None = None


class KeyUpdate(BaseModel):
    """Only fields that are sent are changed (send null to clear a limit)."""

    name: str | None = None
    notes: str | None = None
    scopes: str | None = None
    rate_limit_per_minute: int | None = None
    daily_quota: int | None = None
    allowed_origins: list[str] | None = None
    allowed_ips: list[str] | None = None
    expires_at: datetime | None = None


class KeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    key_prefix: str
    notes: str | None
    scopes: str
    active: bool
    status: str
    rate_limit_per_minute: int | None
    effective_rate_limit_per_minute: int
    daily_quota: int | None
    allowed_origins: list[str]
    allowed_ips: list[str]
    expires_at: datetime | None
    created_at: datetime
    created_by: str | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    requests_today: int


class KeyCreated(KeyOut):
    api_key: str = Field(description="The full key. Shown only once; store it securely.")


class AccessLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    ts: datetime
    client_id: int | None
    client_name: str | None
    user_id: int | None
    user_email: str | None
    method: str
    path: str
    query: str | None
    status: int
    duration_ms: int
    ip: str | None
    origin: str | None
    user_agent: str | None
    error: str | None


class UsageRow(BaseModel):
    client_id: int | None
    client_name: str | None
    requests: int
    errors: int
    denied: int
    avg_ms: float
    last_seen: datetime | None


# --- Sign-in ---------------------------------------------------------------------------------


class _LoginThrottle:
    """In-memory failed-login counter per email+IP (15 minute window)."""

    WINDOW = 15 * 60

    def __init__(self) -> None:
        self._fails: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str) -> deque[float]:
        q = self._fails.setdefault(key, deque())
        now = time.monotonic()
        while q and now - q[0] > self.WINDOW:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._recent(key)) >= get_settings().login_max_failures

    def fail(self, key: str) -> None:
        with self._lock:
            self._recent(key).append(time.monotonic())

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


login_throttle = _LoginThrottle()


@auth_router.post("/login", response_model=UserOut, summary="Sign in to the admin console")
def login(body: LoginIn, request: Request, response: Response, session: Session = Depends(get_db)):
    ip = client_ip(request)
    throttle_key = f"{body.email.strip().lower()}|{ip}"
    if login_throttle.blocked(throttle_key):
        request.state.auth_error = "Too many failed sign-ins"
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many failed sign-ins. Try again in 15 minutes.")
    user = authenticate(session, body.email, body.password)
    if user is None:
        login_throttle.fail(throttle_key)
        request.state.auth_error = f"Failed sign-in for {body.email.strip().lower()[:100]}"
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Email or password is incorrect")
    login_throttle.reset(throttle_key)
    token = create_session(session, user, ip, request.headers.get("user-agent"))
    request.state.user_id = user.id
    settings = get_settings()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_hours * 3600,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
    )
    return user


@auth_router.post("/logout", status_code=204, summary="Sign out")
def logout(request: Request, response: Response, session: Session = Depends(get_db)):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        end_session(session, token)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.status_code = 204
    return response


@auth_router.get("/me", response_model=UserOut, summary="The signed-in user")
def me(user: User = Depends(current_user)):
    return user


@auth_router.post("/password", status_code=204, summary="Change your own password")
def change_password(body: PasswordChange, user: User = Depends(current_user), session: Session = Depends(get_db)):
    if authenticate(session, user.email, body.current_password) is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Current password is incorrect")
    try:
        check_password_policy(body.new_password)
    except ValueError as e:
        raise _bad_request(e) from None
    user = session.merge(user)
    user.password_hash = hash_password(body.new_password)
    session.commit()
    return Response(status_code=204)


# --- Users -----------------------------------------------------------------------------------


@admin_router.get("/users", response_model=list[UserOut], summary="List console users")
def list_users(session: Session = Depends(get_db)):
    return session.scalars(select(User).order_by(User.id)).all()


@admin_router.post("/users", response_model=UserOut, status_code=201, summary="Create a console user")
def add_user(body: UserCreate, session: Session = Depends(get_db), _: User = Depends(require_admin)):
    try:
        return create_user(session, body.email, body.password, body.role, body.name)
    except ValueError as e:
        raise _bad_request(e) from None


def _active_admins(session: Session, excluding: int) -> int:
    return session.scalar(
        select(func.count()).select_from(User).where(User.role == "admin", User.active.is_(True), User.id != excluding)
    )


@admin_router.patch("/users/{user_id}", response_model=UserOut, summary="Change a user's role, status or password")
def update_user(
    user_id: int, body: UserUpdate, session: Session = Depends(get_db), _: User = Depends(require_admin)
):
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found")
    demoting = (body.role is not None and body.role != "admin") or body.active is False
    if user.is_admin and user.active and demoting and _active_admins(session, user.id) == 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "Keep at least one active admin")
    if body.role is not None:
        if body.role not in VALID_ROLES:
            raise HTTPException(422, f"Role must be one of: {', '.join(sorted(VALID_ROLES))}")
        user.role = body.role
    if body.name is not None:
        user.name = body.name.strip()
    if body.password is not None:
        try:
            check_password_policy(body.password)
        except ValueError as e:
            raise _bad_request(e) from None
        user.password_hash = hash_password(body.password)
        end_all_sessions(session, user.id)
    if body.active is not None:
        user.active = body.active
        if not body.active:
            end_all_sessions(session, user.id)
    session.commit()
    return user


# --- API keys --------------------------------------------------------------------------------


def _key_out(session: Session, clients: list[ApiClient]) -> list[KeyOut]:
    if not clients:
        return []
    ids = [c.id for c in clients]
    today = _now().date()
    usage = dict(
        session.execute(
            select(ApiClientUsage.client_id, ApiClientUsage.requests).where(
                ApiClientUsage.client_id.in_(ids), ApiClientUsage.day == today
            )
        ).all()
    )
    creator_ids = {c.created_by_user_id for c in clients if c.created_by_user_id}
    creators = (
        dict(session.execute(select(User.id, User.email).where(User.id.in_(creator_ids))).all()) if creator_ids else {}
    )
    default_rate = get_settings().api_rate_limit_per_minute
    now = _now()
    out = []
    for c in clients:
        if not c.active:
            state = "revoked"
        elif c.expires_at is not None and c.expires_at <= now:
            state = "expired"
        else:
            state = "active"
        out.append(
            KeyOut(
                id=c.id,
                name=c.name,
                key_prefix=c.key_prefix,
                notes=c.notes,
                scopes=c.scopes,
                active=c.active,
                status=state,
                rate_limit_per_minute=c.rate_limit_per_minute,
                effective_rate_limit_per_minute=c.rate_limit_per_minute or default_rate,
                daily_quota=c.daily_quota,
                allowed_origins=c.allowed_origins or [],
                allowed_ips=c.allowed_ips or [],
                expires_at=c.expires_at,
                created_at=c.created_at,
                created_by=creators.get(c.created_by_user_id),
                revoked_at=c.revoked_at,
                last_used_at=c.last_used_at,
                requests_today=usage.get(c.id, 0),
            )
        )
    return out


def _get_key(session: Session, key_id: int) -> ApiClient:
    client = session.get(ApiClient, key_id)
    if client is None:
        raise HTTPException(404, "API key not found")
    return client


@admin_router.get("/keys", response_model=list[KeyOut], summary="List API keys with their grants and usage today")
def list_keys(include_revoked: bool = True, session: Session = Depends(get_db)):
    stmt = select(ApiClient).order_by(ApiClient.active.desc(), ApiClient.id.desc())
    if not include_revoked:
        stmt = stmt.where(ApiClient.active.is_(True))
    return _key_out(session, list(session.scalars(stmt)))


@admin_router.get("/keys/{key_id}", response_model=KeyOut, summary="One API key")
def get_key(key_id: int, session: Session = Depends(get_db)):
    return _key_out(session, [_get_key(session, key_id)])[0]


@admin_router.post("/keys", response_model=KeyCreated, status_code=201, summary="Create an API key")
def add_key(body: KeyCreate, session: Session = Depends(get_db), admin: User = Depends(require_admin)):
    try:
        client, raw = create_api_client(
            session,
            body.name,
            body.scopes,
            notes=body.notes,
            rate_limit_per_minute=body.rate_limit_per_minute,
            daily_quota=body.daily_quota,
            allowed_origins=body.allowed_origins,
            allowed_ips=body.allowed_ips,
            expires_at=body.expires_at,
            created_by=admin,
        )
    except ValueError as e:
        raise _bad_request(e) from None
    origin_cache.invalidate()
    return KeyCreated(**_key_out(session, [client])[0].model_dump(), api_key=raw)


@admin_router.patch("/keys/{key_id}", response_model=KeyOut, summary="Change an API key's name or grants")
def update_key(key_id: int, body: KeyUpdate, session: Session = Depends(get_db), _: User = Depends(require_admin)):
    client = _get_key(session, key_id)
    sent = body.model_fields_set
    if "name" in sent:
        if not (body.name or "").strip():
            raise HTTPException(422, "Name is required")
        client.name = body.name.strip()
    if "notes" in sent:
        client.notes = body.notes or None
    try:
        apply_grants(client, **body.model_dump(exclude={"name", "notes"}), fields=sent)
    except ValueError as e:
        session.rollback()
        raise _bad_request(e) from None
    session.commit()
    origin_cache.invalidate()
    return _key_out(session, [client])[0]


@admin_router.post("/keys/{key_id}/revoke", response_model=KeyOut, summary="Revoke an API key (cannot be undone)")
def revoke_key(key_id: int, session: Session = Depends(get_db), _: User = Depends(require_admin)):
    client = _get_key(session, key_id)
    revoke_api_client(session, client)
    origin_cache.invalidate()
    return _key_out(session, [client])[0]


# --- Access log ------------------------------------------------------------------------------


def _log_filters(
    client_id: int | None,
    user_id: int | None,
    status_class: str | None,
    path: str | None,
    ip: str | None,
    since: datetime | None,
    until: datetime | None,
    kind: str | None,
):
    conds = []
    if client_id is not None:
        conds.append(AccessLog.client_id == client_id)
    if user_id is not None:
        conds.append(AccessLog.user_id == user_id)
    if kind == "api":
        conds.append(AccessLog.path.like("/v1/%"))
    elif kind == "console":
        conds.append(~AccessLog.path.like("/v1/%"))
    if status_class:
        if status_class in ("2xx", "3xx", "4xx", "5xx"):
            lo = int(status_class[0]) * 100
            conds.append(AccessLog.status.between(lo, lo + 99))
        elif status_class.isdigit():
            conds.append(AccessLog.status == int(status_class))
        else:
            raise HTTPException(422, "status must be 2xx, 3xx, 4xx, 5xx or a code like 429")
    if path:
        conds.append(AccessLog.path.ilike(f"%{path}%"))
    if ip:
        conds.append(AccessLog.ip == ip)
    if since:
        conds.append(AccessLog.ts >= since)
    if until:
        conds.append(AccessLog.ts < until)
    return conds


@admin_router.get("/access-logs", response_model=Page[AccessLogOut], summary="Read the access log (newest first)")
def access_logs(
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=1000),
    client_id: int | None = Query(None, description="Only this API key"),
    user_id: int | None = Query(None, description="Only this console user"),
    kind: str | None = Query(None, pattern="^(api|console)$", description="api = /v1 calls, console = admin/auth"),
    status_code: str | None = Query(None, alias="status", description="2xx, 4xx, 5xx or an exact code, e.g. 429"),
    path: str | None = Query(None, description="Path contains"),
    ip: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    session: Session = Depends(get_db),
):
    conds = _log_filters(client_id, user_id, status_code, path, ip, since, until, kind)
    total = session.scalar(select(func.count()).select_from(AccessLog).where(*conds))
    rows = session.execute(
        select(AccessLog, ApiClient.name, User.email)
        .outerjoin(ApiClient, ApiClient.id == AccessLog.client_id)
        .outerjoin(User, User.id == AccessLog.user_id)
        .where(*conds)
        .order_by(AccessLog.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()
    data = [
        AccessLogOut(
            **{k: getattr(log, k) for k in AccessLogOut.model_fields if hasattr(log, k)},
            client_name=name,
            user_email=email,
        )
        for log, name, email in rows
    ]
    return Page(data=data, page=page, limit=limit, total=total)


@admin_router.get("/access-logs/usage", response_model=list[UsageRow], summary="Requests per API key")
def access_usage(
    since: datetime | None = Query(None, description="Default: 24 hours ago"),
    until: datetime | None = None,
    session: Session = Depends(get_db),
):
    since = since or _now() - timedelta(hours=24)
    conds = [AccessLog.path.like("/v1/%"), AccessLog.ts >= since]
    if until:
        conds.append(AccessLog.ts < until)
    rows = session.execute(
        select(
            AccessLog.client_id,
            func.max(ApiClient.name),
            func.count(),
            func.count(case((AccessLog.status >= 500, 1))),
            func.count(case((AccessLog.status.between(400, 499), 1))),
            func.coalesce(func.avg(AccessLog.duration_ms), 0),
            func.max(AccessLog.ts),
        )
        .outerjoin(ApiClient, ApiClient.id == AccessLog.client_id)
        .where(*conds)
        .group_by(AccessLog.client_id)
        .order_by(func.count().desc())
    ).all()
    return [
        UsageRow(client_id=c, client_name=n, requests=r, errors=e, denied=d, avg_ms=round(float(a), 1), last_seen=ls)
        for c, n, r, e, d, a, ls in rows
    ]
