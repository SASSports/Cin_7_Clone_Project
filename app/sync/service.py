"""Full and quick (incremental) sync from Cin7 Omni into Postgres."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.cin7.client import Cin7BudgetExceeded, Cin7Client
from app.config import get_settings
from app.db import get_engine, session_scope
from app.models import (
    Branch,
    DailyUsage,
    OptionPrice,
    Product,
    ProductOption,
    StockLevel,
    SyncRun,
    SyncState,
)
from app.sync import parse

log = logging.getLogger(__name__)

LOCK_KEY = 74_200_731  # pg advisory lock id: only one sync at a time across all processes
PRODUCTS_CURSOR = "products_cursor"
STOCK_CURSOR = "stock_cursor"
UPSERT_CHUNK = 1000


class Pager(Protocol):
    calls: int

    def paginate(
        self, path: str, *, where: str | None = None, order: str | None = None
    ) -> Iterable[list[dict[str, Any]]]: ...

    def close(self) -> None: ...


ClientFactory = Callable[[Callable[[], None]], Pager]


@dataclass
class Stats:
    product_ids: set[int] = field(default_factory=set)
    options_upserted: int = 0
    stock_rows_upserted: int = 0
    deactivated: int = 0
    notes: list[str] = field(default_factory=list)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _upsert(session: Session, model: type, rows: list[dict[str, Any]], keys: list[str]) -> None:
    if not rows:
        return
    rows = list({tuple(r[k] for k in keys): r for r in rows}.values())
    cols = [c for c in rows[0] if c not in keys]
    for i in range(0, len(rows), UPSERT_CHUNK):
        stmt = pg_insert(model).values(rows[i : i + UPSERT_CHUNK])
        stmt = stmt.on_conflict_do_update(
            index_elements=keys, set_={c: stmt.excluded[c] for c in cols}
        )
        session.execute(stmt)


def _process_products_page(session: Session, page: list[dict[str, Any]], stats: Stats) -> None:
    now = utcnow()
    products: dict[int, dict] = {}
    options: dict[int, dict] = {}
    prices: list[dict] = []
    for p in page:
        prow = parse.product_row(p, now)
        if prow is None:
            continue
        products[prow["id"]] = prow
        for o in p.get("productOptions") or []:
            orow = parse.option_row(o, prow["id"], now)
            if orow is None:
                continue
            options[orow["id"]] = orow
            prices.extend(parse.price_rows(o, orow["id"]))
    if not products:
        return

    _upsert(session, Product, list(products.values()), ["id"])
    _upsert(session, ProductOption, list(options.values()), ["id"])
    option_ids = list(options)
    if option_ids:
        # Replace the price set so removed price columns disappear too.
        session.execute(delete(OptionPrice).where(OptionPrice.option_id.in_(option_ids)))
        _upsert(session, OptionPrice, prices, ["option_id", "name"])
    # Options that vanished from a product we just received are no longer sellable.
    session.execute(
        update(ProductOption)
        .where(
            ProductOption.product_id.in_(list(products)),
            ProductOption.id.not_in(option_ids),
            ProductOption.active.is_(True),
        )
        .values(active=False)
        .execution_options(synchronize_session=False)
    )
    stats.product_ids.update(products)
    stats.options_upserted += len(options)


def _process_stock_page(session: Session, page: list[dict[str, Any]], stats: Stats) -> None:
    now = utcnow()
    rows: dict[tuple[int, int], dict] = {}
    branches: dict[int, dict] = {}
    for item in page:
        row = parse.stock_row(item, now)
        if row is None:
            continue
        rows[(row["option_id"], row["branch_id"])] = row
        branches[row["branch_id"]] = {"id": row["branch_id"], "name": row["branch_name"], "synced_at": now}
    _upsert(session, Branch, list(branches.values()), ["id"])
    _upsert(session, StockLevel, list(rows.values()), ["option_id", "branch_id"])
    stats.stock_rows_upserted += len(rows)


def _deactivate_stale(session: Session, started: datetime, stats: Stats, ratio: float) -> None:
    """After a full sync, anything not touched during the run no longer exists in Cin7."""
    active = session.scalar(select(func.count()).select_from(Product).where(Product.active.is_(True)))
    seen = len(stats.product_ids)
    if active and seen < ratio * active:
        msg = f"Skipped product deactivation: saw {seen} products but {active} are active"
        log.warning(msg)
        stats.notes.append(msg)
    else:
        res = session.execute(
            update(Product)
            .where(Product.active.is_(True), Product.synced_at < started)
            .values(active=False)
            .execution_options(synchronize_session=False)
        )
        stats.deactivated += res.rowcount or 0
        session.execute(
            update(ProductOption)
            .where(ProductOption.active.is_(True), ProductOption.synced_at < started)
            .values(active=False)
            .execution_options(synchronize_session=False)
        )

    stock_total = session.scalar(select(func.count()).select_from(StockLevel))
    if stock_total and stats.stock_rows_upserted < ratio * stock_total:
        msg = f"Skipped stale stock clean-up: saw {stats.stock_rows_upserted} of {stock_total} rows"
        log.warning(msg)
        stats.notes.append(msg)
    else:
        res = session.execute(delete(StockLevel).where(StockLevel.synced_at < started))
        if res.rowcount:
            stats.notes.append(f"Removed {res.rowcount} stale stock rows")


def _get_cursor(session: Session, key: str) -> datetime | None:
    state = session.get(SyncState, key)
    return parse.parse_dt(state.value) if state else None


def _set_cursor(session: Session, key: str, value: datetime) -> None:
    stmt = pg_insert(SyncState).values(key=key, value=value.isoformat(), updated_at=utcnow())
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=["key"], set_={"value": stmt.excluded.value, "updated_at": stmt.excluded.updated_at}
        )
    )


def _modified_since(dt: datetime) -> str:
    return f"modifiedDate>'{dt.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}'"


def calls_today(session: Session) -> int:
    usage = session.get(DailyUsage, utcnow().date())
    return usage.calls if usage else 0


def _budget_guard(budget: int) -> Callable[[], None]:
    def on_call() -> None:
        stmt = pg_insert(DailyUsage).values(day=utcnow().date(), calls=1)
        stmt = stmt.on_conflict_do_update(
            index_elements=["day"], set_={"calls": DailyUsage.calls + 1}
        ).returning(DailyUsage.calls)
        with session_scope() as s:
            calls = s.execute(stmt).scalar_one()
            s.commit()
        if calls > budget:
            raise Cin7BudgetExceeded(f"Daily Cin7 call budget of {budget} reached")

    return on_call


def _default_client_factory(on_call: Callable[[], None]) -> Pager:
    return Cin7Client(get_settings(), on_call=on_call)


def run_sync(kind: str, client_factory: ClientFactory | None = None) -> SyncRun | None:
    """Run a sync. Returns the SyncRun, or None if another sync holds the lock."""
    if kind not in ("full", "quick"):
        raise ValueError("kind must be 'full' or 'quick'")
    with get_engine().connect() as lock_conn:
        got = lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}).scalar()
        lock_conn.commit()
        if not got:
            log.info("Another sync is running; skipping %s sync", kind)
            return None
        try:
            return _run_locked(kind, client_factory or _default_client_factory)
        finally:
            lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})
            lock_conn.commit()


def _run_locked(kind: str, client_factory: ClientFactory) -> SyncRun:
    settings = get_settings()
    started = utcnow()
    with session_scope() as s:
        products_cursor = _get_cursor(s, PRODUCTS_CURSOR)
        stock_cursor = _get_cursor(s, STOCK_CURSOR)
        has_full = s.scalar(
            select(func.count()).select_from(SyncRun).where(SyncRun.kind == "full", SyncRun.status == "success")
        )
        if kind == "quick" and (not has_full or products_cursor is None):
            log.info("No successful full sync yet; running a full sync instead")
            kind = "full"
        run = SyncRun(kind=kind, status="running", started_at=started)
        s.add(run)
        s.commit()
        run_id = run.id

    log.info("Starting %s sync (run %s)", kind, run_id)
    stats = Stats()
    client: Pager | None = None
    status, error = "success", None
    try:
        client = client_factory(_budget_guard(settings.cin7_daily_call_budget))
        overlap = timedelta(minutes=settings.incremental_overlap_minutes)
        product_where = None if kind == "full" else _modified_since(products_cursor - overlap)
        stock_where = None
        if kind == "quick" and settings.stock_incremental and stock_cursor is not None:
            stock_where = _modified_since(stock_cursor - overlap)

        for page in client.paginate("Products", where=product_where, order="id"):
            with session_scope() as s:
                _process_products_page(s, page, stats)
                s.commit()
        for page in client.paginate("Stock", where=stock_where):
            with session_scope() as s:
                _process_stock_page(s, page, stats)
                s.commit()
        with session_scope() as s:
            if kind == "full":
                _deactivate_stale(s, started, stats, settings.deactivate_safety_ratio)
            # Cursor = run start time, so anything changed during the run is re-read next time.
            _set_cursor(s, PRODUCTS_CURSOR, started)
            _set_cursor(s, STOCK_CURSOR, started)
            s.commit()
    except Exception as exc:  # recorded on the run; the scheduler keeps going
        status, error = "failed", f"{type(exc).__name__}: {exc}"
        log.exception("%s sync (run %s) failed", kind, run_id)
    finally:
        if client is not None:
            client.close()

    with session_scope() as s:
        run = s.get(SyncRun, run_id)
        run.status = status
        run.error = error
        run.finished_at = utcnow()
        run.products_upserted = len(stats.product_ids)
        run.options_upserted = stats.options_upserted
        run.stock_rows_upserted = stats.stock_rows_upserted
        run.deactivated = stats.deactivated
        run.api_calls = client.calls if client is not None else 0
        run.notes = "\n".join(stats.notes) or None
        s.commit()
    log.info(
        "%s sync (run %s) %s: %d products, %d options, %d stock rows, %d API calls",
        kind, run_id, status, run.products_upserted, run.options_upserted,
        run.stock_rows_upserted, run.api_calls,
    )
    return run
