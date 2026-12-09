from collections.abc import Iterator
from functools import lru_cache

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


@lru_cache
def get_engine() -> Engine:
    return create_engine(get_settings().database_url, pool_pre_ping=True)


@lru_cache
def _sessionmaker() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


def session_scope() -> Session:
    return _sessionmaker()()


def get_db() -> Iterator[Session]:
    with session_scope() as session:
        yield session


def init_db() -> None:
    from app import models  # noqa: F401  (register tables)

    engine = get_engine()
    Base.metadata.create_all(engine)
    # create_all does not alter existing tables: add columns introduced after a table was first created.
    with engine.begin() as conn:
        for stmt in _UPGRADES:
            conn.execute(text(stmt))


_UPGRADES = [
    "ALTER TABLE api_clients ADD COLUMN IF NOT EXISTS notes text",
    "ALTER TABLE api_clients ADD COLUMN IF NOT EXISTS rate_limit_per_minute integer",
    "ALTER TABLE api_clients ADD COLUMN IF NOT EXISTS daily_quota integer",
    "ALTER TABLE api_clients ADD COLUMN IF NOT EXISTS allowed_origins text[] NOT NULL DEFAULT '{}'",
    "ALTER TABLE api_clients ADD COLUMN IF NOT EXISTS allowed_ips text[] NOT NULL DEFAULT '{}'",
    "ALTER TABLE api_clients ADD COLUMN IF NOT EXISTS expires_at timestamptz",
    "ALTER TABLE api_clients ADD COLUMN IF NOT EXISTS created_by_user_id integer REFERENCES users(id) ON DELETE SET NULL",
    "ALTER TABLE api_clients ADD COLUMN IF NOT EXISTS revoked_at timestamptz",
]
