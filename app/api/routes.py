from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import require_api_key
from app.api.schemas import (
    BranchOut,
    BranchSummary,
    ItemOut,
    OptionOut,
    Page,
    PriceRowOut,
    ProductOut,
    ProductSummary,
    SkuOut,
    SummaryOut,
    StockOut,
    StockRowOut,
    SyncRunOut,
    SyncStatusOut,
)
from app.config import get_settings
from app.db import get_db
from app.models import ApiClient, Branch, Product, ProductOption, StockLevel, SyncRun
from app.sync.service import calls_today

router = APIRouter(prefix="/v1", dependencies=[Depends(require_api_key)])

MAX_SKUS = 500
_OPTION_LOAD = (
    selectinload(ProductOption.prices),
    selectinload(ProductOption.stock),
)


def _skus(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    values = [v.strip() for v in raw.split(",") if v.strip()]
    if len(values) > MAX_SKUS:
        raise HTTPException(400, f"At most {MAX_SKUS} SKUs per request")
    return values or None


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _price_filter(client: ApiClient) -> Callable[[str], bool]:
    if "read:cost" in client.scope_list:
        return lambda name: True
    prefixes = tuple(p.strip().lower() for p in get_settings().hidden_price_prefixes.split(",") if p.strip())
    return lambda name: not name.lower().startswith(prefixes)


def _sum(values: list[Decimal | None]) -> Decimal:
    return sum((v for v in values if v is not None), Decimal(0))


def _stock_out(st: StockLevel) -> StockOut:
    return StockOut.model_validate(st, from_attributes=True)


def _option_out(o: ProductOption, visible: Callable[[str], bool]) -> dict:
    return {
        "id": o.id,
        "sku": o.sku,
        "barcode": o.barcode,
        "supplier_code": o.supplier_code,
        "option1": o.option1,
        "option2": o.option2,
        "option3": o.option3,
        "size": o.size,
        "status": o.status,
        "active": o.active,
        "prices": {p.name: p.price for p in o.prices if visible(p.name)},
        "special_price": o.special_price,
        "specials_start_date": o.specials_start_date,
        "special_days": o.special_days,
        "total_available": _sum([s.available for s in o.stock]),
        "total_on_hand": _sum([s.stock_on_hand for s in o.stock]),
        "stock": [_stock_out(s) for s in o.stock],
        "synced_at": o.synced_at,
    }


def _product_out(p: Product, visible: Callable[[str], bool], include_inactive: bool) -> ProductOut:
    options = [_option_out(o, visible) for o in p.options if include_inactive or o.active]
    return ProductOut(**ProductSummary.model_validate(p).model_dump(), options=options)


@router.get("/products", response_model=Page[ProductOut], summary="List products with prices and stock")
def list_products(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=500),
    sku: str | None = Query(None, description="Comma-separated SKUs"),
    style_code: str | None = None,
    q: str | None = Query(None, description="Case-insensitive name search"),
    updated_since: datetime | None = Query(None, description="Products modified in Cin7 at/after this time"),
    include_inactive: bool = False,
    session: Session = Depends(get_db),
    client: ApiClient = Depends(require_api_key),
):
    stmt = select(Product)
    if not include_inactive:
        stmt = stmt.where(Product.active.is_(True))
    if style_code:
        stmt = stmt.where(Product.style_code == style_code)
    if q:
        stmt = stmt.where(Product.name.ilike(f"%{q}%"))
    if skus := _skus(sku):
        stmt = stmt.where(Product.id.in_(select(ProductOption.product_id).where(ProductOption.sku.in_(skus))))
    if updated_since:
        stmt = stmt.where(Product.cin7_modified_at >= _utc(updated_since))
    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = session.scalars(
        stmt.order_by(Product.id)
        .offset((page - 1) * limit)
        .limit(limit)
        .options(selectinload(Product.options).options(*_OPTION_LOAD))
    ).all()
    visible = _price_filter(client)
    return Page(data=[_product_out(p, visible, include_inactive) for p in rows], page=page, limit=limit, total=total)


@router.get("/products/{product_id}", response_model=ProductOut, summary="Get one product")
def get_product(
    product_id: int,
    session: Session = Depends(get_db),
    client: ApiClient = Depends(require_api_key),
):
    product = session.scalar(
        select(Product)
        .where(Product.id == product_id)
        .options(selectinload(Product.options).options(*_OPTION_LOAD))
    )
    if product is None:
        raise HTTPException(404, "Product not found")
    return _product_out(product, _price_filter(client), include_inactive=True)


@router.get("/skus/{sku:path}", response_model=SkuOut, summary="Get one SKU with prices and stock by branch")
def get_sku(
    sku: str,
    session: Session = Depends(get_db),
    client: ApiClient = Depends(require_api_key),
):
    option = session.scalars(
        select(ProductOption)
        .where(ProductOption.sku == sku)
        .order_by(ProductOption.active.desc(), ProductOption.id)
        .options(*_OPTION_LOAD, selectinload(ProductOption.product))
        .limit(1)
    ).first()
    if option is None:
        raise HTTPException(404, "SKU not found")
    return SkuOut(**_option_out(option, _price_filter(client)), product=ProductSummary.model_validate(option.product))


@router.get("/stock", response_model=Page[StockRowOut], summary="Stock levels per SKU and branch")
def list_stock(
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=1000),
    sku: str | None = Query(None, description="Comma-separated SKUs"),
    branch_id: int | None = None,
    updated_since: datetime | None = Query(None, description="Stock rows modified in Cin7 at/after this time"),
    session: Session = Depends(get_db),
):
    stmt = select(StockLevel)
    if skus := _skus(sku):
        stmt = stmt.where(StockLevel.sku.in_(skus))
    if branch_id is not None:
        stmt = stmt.where(StockLevel.branch_id == branch_id)
    if updated_since:
        stmt = stmt.where(StockLevel.cin7_modified_at >= _utc(updated_since))
    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = session.scalars(
        stmt.order_by(StockLevel.option_id, StockLevel.branch_id).offset((page - 1) * limit).limit(limit)
    ).all()
    return Page(
        data=[StockRowOut.model_validate(r, from_attributes=True) for r in rows], page=page, limit=limit, total=total
    )


@router.get("/prices", response_model=Page[PriceRowOut], summary="Prices per SKU")
def list_prices(
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=1000),
    sku: str | None = Query(None, description="Comma-separated SKUs"),
    column: str | None = Query(None, description="Only this price column, e.g. retailNZD"),
    session: Session = Depends(get_db),
    client: ApiClient = Depends(require_api_key),
):
    stmt = select(ProductOption).where(ProductOption.active.is_(True))
    if skus := _skus(sku):
        stmt = stmt.where(ProductOption.sku.in_(skus))
    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = session.scalars(
        stmt.order_by(ProductOption.id)
        .offset((page - 1) * limit)
        .limit(limit)
        .options(selectinload(ProductOption.prices))
    ).all()
    visible = _price_filter(client)
    data = [
        PriceRowOut(
            option_id=o.id,
            product_id=o.product_id,
            sku=o.sku,
            prices={p.name: p.price for p in o.prices if visible(p.name) and (column is None or p.name == column)},
        )
        for o in rows
    ]
    return Page(data=data, page=page, limit=limit, total=total)


@router.get("/branches", response_model=list[BranchOut], summary="Branches / stock locations")
def list_branches(session: Session = Depends(get_db)):
    return session.scalars(select(Branch).order_by(Branch.id)).all()


@router.get("/sync/status", response_model=SyncStatusOut, summary="How fresh the mirrored data is")
def sync_status(session: Session = Depends(get_db)):
    def latest(*conds):
        return session.scalar(select(SyncRun).where(*conds).order_by(SyncRun.started_at.desc()).limit(1))

    last_full = latest(SyncRun.kind == "full", SyncRun.status == "success")
    last_quick = latest(SyncRun.kind == "quick", SyncRun.status == "success")
    successes = [r.started_at for r in (last_full, last_quick) if r is not None]
    data_as_of = max(successes) if successes else None
    settings = get_settings()
    stale = data_as_of is None or datetime.now(timezone.utc) - data_as_of > timedelta(
        minutes=settings.stale_after_minutes
    )
    to_out = lambda r: SyncRunOut.model_validate(r) if r else None  # noqa: E731
    return SyncStatusOut(
        data_as_of=data_as_of,
        stale=stale,
        last_full_success=to_out(last_full),
        last_quick_success=to_out(last_quick),
        last_run=to_out(latest()),
        cin7_calls_today=calls_today(session),
        cin7_daily_budget=settings.cin7_daily_call_budget,
    )


def _stock_totals():
    return (
        select(
            StockLevel.option_id,
            func.sum(StockLevel.available).label("available"),
            func.sum(StockLevel.stock_on_hand).label("on_hand"),
        )
        .group_by(StockLevel.option_id)
        .subquery()
    )


@router.get("/summary", response_model=SummaryOut, summary="Catalogue and stock totals")
def summary(session: Session = Depends(get_db)):
    active_options = (
        select(ProductOption.id)
        .join(Product, Product.id == ProductOption.product_id)
        .where(ProductOption.active.is_(True), Product.active.is_(True))
    )
    totals = _stock_totals()
    avail = func.coalesce(totals.c.available, 0)
    out_of_stock = session.scalar(
        select(func.count())
        .select_from(ProductOption)
        .outerjoin(totals, totals.c.option_id == ProductOption.id)
        .where(ProductOption.id.in_(active_options), avail <= 0)
    )
    branch_rows = session.execute(
        select(
            StockLevel.branch_id,
            func.max(StockLevel.branch_name),
            func.count(case((StockLevel.available > 0, 1))),
            func.coalesce(func.sum(StockLevel.stock_on_hand), 0),
            func.coalesce(func.sum(StockLevel.available), 0),
        )
        .where(StockLevel.option_id.in_(active_options))
        .group_by(StockLevel.branch_id)
        .order_by(StockLevel.branch_id)
    ).all()
    by_branch = [
        BranchSummary(branch_id=b, branch_name=n, skus_in_stock=c, on_hand=oh, available=av)
        for b, n, c, oh, av in branch_rows
    ]
    return SummaryOut(
        products=session.scalar(select(func.count()).select_from(Product).where(Product.active.is_(True))),
        skus=session.scalar(select(func.count()).select_from(active_options.subquery())),
        branches=session.scalar(select(func.count()).select_from(Branch)),
        units_on_hand=sum((b.on_hand for b in by_branch), Decimal(0)),
        units_available=sum((b.available for b in by_branch), Decimal(0)),
        skus_out_of_stock=out_of_stock,
        by_branch=by_branch,
    )


@router.get("/items", response_model=Page[ItemOut], summary="Flat SKU list with prices and stock totals")
def list_items(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=500),
    q: str | None = Query(None, description="Search SKU, barcode, style code or product name"),
    in_stock: bool | None = Query(None, description="true = available > 0, false = available <= 0"),
    session: Session = Depends(get_db),
    client: ApiClient = Depends(require_api_key),
):
    totals = _stock_totals()
    avail = func.coalesce(totals.c.available, 0)
    stmt = (
        select(ProductOption, Product, totals.c.available, totals.c.on_hand)
        .join(Product, Product.id == ProductOption.product_id)
        .outerjoin(totals, totals.c.option_id == ProductOption.id)
        .where(ProductOption.active.is_(True), Product.active.is_(True))
    )
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                ProductOption.sku.ilike(like),
                ProductOption.barcode.ilike(like),
                Product.style_code.ilike(like),
                Product.name.ilike(like),
            )
        )
    if in_stock is True:
        stmt = stmt.where(avail > 0)
    elif in_stock is False:
        stmt = stmt.where(avail <= 0)
    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = session.execute(
        stmt.order_by(ProductOption.sku.asc().nulls_last(), ProductOption.id)
        .offset((page - 1) * limit)
        .limit(limit)
        .options(selectinload(ProductOption.prices))
    ).all()
    visible = _price_filter(client)
    data = [
        ItemOut(
            option_id=o.id,
            product_id=p.id,
            sku=o.sku,
            barcode=o.barcode,
            product_name=p.name,
            style_code=p.style_code,
            brand=p.brand,
            category=p.category,
            option=" / ".join(v for v in (o.option1, o.option2, o.option3, o.size) if v) or None,
            prices={pr.name: pr.price for pr in o.prices if visible(pr.name)},
            available=available or Decimal(0),
            on_hand=on_hand or Decimal(0),
        )
        for o, p, available, on_hand in rows
    ]
    return Page(data=data, page=page, limit=limit, total=total)
