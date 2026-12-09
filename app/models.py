from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, Text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

Qty = Numeric(18, 4)


class Product(Base):
    """A Cin7 Omni product (style). SKUs live on ProductOption."""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    style_code: Mapped[str | None] = mapped_column(Text, index=True)
    name: Mapped[str | None] = mapped_column(Text)
    brand: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(Text)
    sub_category: Mapped[str | None] = mapped_column(Text)
    product_type: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(Text)
    cin7_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cin7_modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw: Mapped[dict] = mapped_column(JSONB, nullable=False)

    options: Mapped[list["ProductOption"]] = relationship(
        back_populates="product", order_by="ProductOption.id"
    )


class ProductOption(Base):
    """A sellable variant of a product - this is the SKU level in Cin7 Omni."""

    __tablename__ = "product_options"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    product_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("products.id", ondelete="CASCADE"), index=True
    )
    sku: Mapped[str | None] = mapped_column(Text, index=True)
    barcode: Mapped[str | None] = mapped_column(Text, index=True)
    supplier_code: Mapped[str | None] = mapped_column(Text)
    option1: Mapped[str | None] = mapped_column(Text)
    option2: Mapped[str | None] = mapped_column(Text)
    option3: Mapped[str | None] = mapped_column(Text)
    size: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(Text)
    special_price: Mapped[Decimal | None] = mapped_column(Qty)
    specials_start_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    special_days: Mapped[int | None] = mapped_column(Integer)
    cin7_modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw: Mapped[dict] = mapped_column(JSONB, nullable=False)

    product: Mapped[Product] = relationship(back_populates="options")
    prices: Mapped[list["OptionPrice"]] = relationship(
        order_by="OptionPrice.name", viewonly=True
    )
    # No FK: stock can arrive for an option before the product page containing it.
    stock: Mapped[list["StockLevel"]] = relationship(
        primaryjoin="ProductOption.id == foreign(StockLevel.option_id)",
        order_by="StockLevel.branch_id",
        viewonly=True,
    )


class OptionPrice(Base):
    """One price column for an option, e.g. retailNZD, wholesaleNZD, costNZD."""

    __tablename__ = "option_prices"

    option_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("product_options.id", ondelete="CASCADE"), primary_key=True
    )
    name: Mapped[str] = mapped_column(Text, primary_key=True)
    price: Mapped[Decimal | None] = mapped_column(Qty)


class Branch(Base):
    __tablename__ = "branches"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str | None] = mapped_column(Text)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class StockLevel(Base):
    """Stock for one option at one branch."""

    __tablename__ = "stock_levels"

    option_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    branch_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    product_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    sku: Mapped[str | None] = mapped_column(Text, index=True)
    branch_name: Mapped[str | None] = mapped_column(Text)
    available: Mapped[Decimal | None] = mapped_column(Qty)
    stock_on_hand: Mapped[Decimal | None] = mapped_column(Qty)
    open_sales: Mapped[Decimal | None] = mapped_column(Qty)
    incoming: Mapped[Decimal | None] = mapped_column(Qty)
    virtual: Mapped[Decimal | None] = mapped_column(Qty)
    holding: Mapped[Decimal | None] = mapped_column(Qty)
    cin7_modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SyncRun(Base):
    __tablename__ = "sync_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)  # full | quick
    status: Mapped[str] = mapped_column(Text)  # running | success | failed
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    products_upserted: Mapped[int] = mapped_column(Integer, default=0)
    options_upserted: Mapped[int] = mapped_column(Integer, default=0)
    stock_rows_upserted: Mapped[int] = mapped_column(Integer, default=0)
    deactivated: Mapped[int] = mapped_column(Integer, default=0)
    api_calls: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)


class SyncState(Base):
    """Key/value store for sync cursors."""

    __tablename__ = "sync_state"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DailyUsage(Base):
    """Cin7 API calls made per UTC day (Omni caps calls per day)."""

    __tablename__ = "cin7_daily_usage"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, default=0)


class User(Base):
    """A person who can sign in to the admin console. Role: admin (manage everything) or viewer (read-only)."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(Text, unique=True, index=True)  # stored lower-case
    name: Mapped[str] = mapped_column(Text, default="")
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text, default="viewer")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class UserSession(Base):
    """A signed-in admin console session. Only a SHA-256 hash of the token is stored."""

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(Text, unique=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ip: Mapped[str | None] = mapped_column(Text)
    user_agent: Mapped[str | None] = mapped_column(Text)

    user: Mapped[User] = relationship()


class ApiClient(Base):
    """A consumer of the read API. Only a SHA-256 hash of the key is stored.

    Grants: scopes, rate_limit_per_minute (None = server default), daily_quota (None = unlimited),
    allowed_origins (browser sites allowed to call with this key; empty = none), allowed_ips
    (IPs/CIDRs; empty = any), expires_at (None = never).
    """

    __tablename__ = "api_clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    key_prefix: Mapped[str] = mapped_column(Text)
    key_hash: Mapped[str] = mapped_column(Text, unique=True, index=True)
    scopes: Mapped[str] = mapped_column(Text, default="read")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)
    rate_limit_per_minute: Mapped[int | None] = mapped_column(Integer)
    daily_quota: Mapped[int | None] = mapped_column(Integer)
    allowed_origins: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, server_default="{}")
    allowed_ips: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, server_default="{}")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by_user_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def scope_list(self) -> list[str]:
        return self.scopes.split()


class ApiClientUsage(Base):
    """Requests per API client per UTC day, used for daily quotas."""

    __tablename__ = "api_client_usage"

    client_id: Mapped[int] = mapped_column(Integer, ForeignKey("api_clients.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    requests: Mapped[int] = mapped_column(Integer, default=0)


class AccessLog(Base):
    """One request to /v1 (API key) or /admin, /auth (console user)."""

    __tablename__ = "api_access_log"
    __table_args__ = (Index("ix_api_access_log_client_ts", "client_id", "ts"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    client_id: Mapped[int | None] = mapped_column(Integer)  # no FK: keep logs if a client row is ever removed
    user_id: Mapped[int | None] = mapped_column(Integer)
    method: Mapped[str] = mapped_column(Text)
    path: Mapped[str] = mapped_column(Text)
    query: Mapped[str | None] = mapped_column(Text)
    status: Mapped[int] = mapped_column(Integer, index=True)
    duration_ms: Mapped[int] = mapped_column(Integer)
    ip: Mapped[str | None] = mapped_column(Text)
    origin: Mapped[str | None] = mapped_column(Text)
    user_agent: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
