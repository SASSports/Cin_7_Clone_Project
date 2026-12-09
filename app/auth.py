import base64
import hashlib
import hmac
import ipaddress
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import ApiClient, User, UserSession

KEY_PREFIX = "c7k_"
VALID_SCOPES = {"read", "read:cost"}
VALID_ROLES = {"admin", "viewer"}
MIN_PASSWORD_LENGTH = 10

# scrypt parameters (n=2^15, r=8, p=1 uses ~32 MiB and roughly 50-100 ms per hash)
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1


def _now() -> datetime:
    return datetime.now(timezone.utc)


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


# --- Passwords -------------------------------------------------------------------------------


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, maxmem=64 * 1024 * 1024
    )
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
            maxmem=64 * 1024 * 1024, dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# A hash to verify against when the email is unknown, so timing does not reveal which emails exist.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


def check_password_policy(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")


# --- Users and sessions ----------------------------------------------------------------------


def create_user(session: Session, email: str, password: str, role: str = "viewer", name: str = "") -> User:
    email = email.strip().lower()
    if "@" not in email:
        raise ValueError("Enter a valid email address")
    if role not in VALID_ROLES:
        raise ValueError(f"Role must be one of: {', '.join(sorted(VALID_ROLES))}")
    check_password_policy(password)
    if session.query(User).filter(User.email == email).first():
        raise ValueError(f"A user with email {email} already exists")
    user = User(
        email=email, name=name.strip(), password_hash=hash_password(password), role=role, active=True, created_at=_now()
    )
    session.add(user)
    session.commit()
    return user


def authenticate(session: Session, email: str, password: str) -> User | None:
    user = session.query(User).filter(User.email == email.strip().lower()).first()
    if user is None:
        verify_password(password, _DUMMY_HASH)
        return None
    if not verify_password(password, user.password_hash) or not user.active:
        return None
    return user


def create_session(session: Session, user: User, ip: str | None, user_agent: str | None) -> str:
    """Create a console session and return its raw token (only its hash is stored)."""
    token = secrets.token_urlsafe(32)
    now = _now()
    session.add(
        UserSession(
            token_hash=hash_key(token),
            user_id=user.id,
            created_at=now,
            expires_at=now + timedelta(hours=get_settings().session_hours),
            ip=ip,
            user_agent=(user_agent or "")[:300] or None,
        )
    )
    user.last_login_at = now
    session.commit()
    return token


def user_for_token(session: Session, token: str) -> User | None:
    row = (
        session.query(UserSession)
        .filter(UserSession.token_hash == hash_key(token), UserSession.expires_at > _now())
        .first()
    )
    if row is None or not row.user.active:
        return None
    return row.user


def end_session(session: Session, token: str) -> None:
    session.query(UserSession).filter(UserSession.token_hash == hash_key(token)).delete()
    session.commit()


def end_all_sessions(session: Session, user_id: int) -> None:
    session.query(UserSession).filter(UserSession.user_id == user_id).delete()


# --- API key grants --------------------------------------------------------------------------


def normalize_origin(value: str) -> str:
    """'https://Shop.Example.com/' -> 'https://shop.example.com'. '*' allows any site."""
    value = value.strip()
    if value == "*":
        return value
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.path not in ("", "/") or parts.query:
        raise ValueError(f"Invalid origin '{value}': use scheme://host[:port], e.g. https://shop.example.com")
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{parts.hostname.lower()}{port}"


def normalize_ip(value: str) -> str:
    try:
        return str(ipaddress.ip_network(value.strip(), strict=False))
    except ValueError:
        raise ValueError(f"Invalid IP address or CIDR range '{value}'") from None


def validate_scopes(scopes: str) -> str:
    items = scopes.split()
    unknown = set(items) - VALID_SCOPES
    if unknown:
        raise ValueError(f"Unknown scopes: {', '.join(sorted(unknown))}")
    if "read" not in items:
        raise ValueError("Scope 'read' is required")
    return " ".join(dict.fromkeys(items))


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def apply_grants(
    client: ApiClient,
    *,
    scopes: str | None = None,
    rate_limit_per_minute: int | None = None,
    daily_quota: int | None = None,
    allowed_origins: list[str] | None = None,
    allowed_ips: list[str] | None = None,
    expires_at: datetime | None = None,
    fields: set[str] | None = None,
) -> None:
    """Validate and set grant fields. `fields` limits which are applied (for partial updates)."""
    want = lambda f: fields is None or f in fields  # noqa: E731
    if want("scopes") and scopes is not None:
        client.scopes = validate_scopes(scopes)
    if want("rate_limit_per_minute"):
        if rate_limit_per_minute is not None and rate_limit_per_minute < 1:
            raise ValueError("Rate limit must be at least 1 request per minute")
        client.rate_limit_per_minute = rate_limit_per_minute
    if want("daily_quota"):
        if daily_quota is not None and daily_quota < 1:
            raise ValueError("Daily quota must be at least 1 request")
        client.daily_quota = daily_quota
    if want("allowed_origins"):
        client.allowed_origins = _dedupe([normalize_origin(o) for o in (allowed_origins or []) if o.strip()])
    if want("allowed_ips"):
        client.allowed_ips = _dedupe([normalize_ip(i) for i in (allowed_ips or []) if i.strip()])
    if want("expires_at"):
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        client.expires_at = expires_at


def create_api_client(
    session: Session,
    name: str,
    scopes: str = "read",
    *,
    notes: str | None = None,
    rate_limit_per_minute: int | None = None,
    daily_quota: int | None = None,
    allowed_origins: list[str] | None = None,
    allowed_ips: list[str] | None = None,
    expires_at: datetime | None = None,
    created_by: User | None = None,
) -> tuple[ApiClient, str]:
    """Create a client and return it with its raw key (shown once, never stored)."""
    if not name.strip():
        raise ValueError("Name is required")
    raw = generate_key()
    client = ApiClient(
        name=name.strip(),
        key_prefix=raw[:10],
        key_hash=hash_key(raw),
        active=True,
        created_at=_now(),
        notes=notes or None,
        created_by_user_id=created_by.id if created_by else None,
    )
    apply_grants(
        client,
        scopes=scopes,
        rate_limit_per_minute=rate_limit_per_minute,
        daily_quota=daily_quota,
        allowed_origins=allowed_origins,
        allowed_ips=allowed_ips,
        expires_at=expires_at,
    )
    session.add(client)
    session.commit()
    return client, raw


def revoke_api_client(session: Session, client: ApiClient) -> None:
    client.active = False
    client.revoked_at = client.revoked_at or _now()
    session.commit()


def origin_allowed(client: ApiClient, origin: str) -> bool:
    try:
        norm = normalize_origin(origin)
    except ValueError:
        return False
    return "*" in client.allowed_origins or norm in client.allowed_origins


def ip_allowed(client: ApiClient, ip: str | None) -> bool:
    if not client.allowed_ips:
        return True
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in ipaddress.ip_network(net) for net in client.allowed_ips)
