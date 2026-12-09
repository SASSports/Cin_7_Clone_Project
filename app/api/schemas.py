from datetime import datetime
from decimal import Decimal
from typing import Annotated, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, PlainSerializer

# Decimals serialised as JSON numbers rather than strings.
Num = Annotated[
    Decimal | None,
    PlainSerializer(lambda v: None if v is None else float(v), return_type=float | None, when_used="json"),
]
T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    data: list[T]
    page: int
    limit: int
    total: int


class StockOut(BaseModel):
    branch_id: int
    branch_name: str | None
    available: Num
    stock_on_hand: Num
    open_sales: Num
    incoming: Num
    virtual: Num
    holding: Num
    cin7_modified_at: datetime | None
    synced_at: datetime


class StockRowOut(StockOut):
    option_id: int
    product_id: int | None
    sku: str | None


class OptionOut(BaseModel):
    id: int
    sku: str | None
    barcode: str | None
    supplier_code: str | None
    option1: str | None
    option2: str | None
    option3: str | None
    size: str | None
    status: str | None
    active: bool
    prices: dict[str, Num]
    special_price: Num
    specials_start_date: datetime | None
    special_days: int | None
    total_available: Num
    total_on_hand: Num
    stock: list[StockOut]
    synced_at: datetime


class ProductSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    style_code: str | None
    name: str | None
    brand: str | None
    category: str | None
    sub_category: str | None
    product_type: str | None
    status: str | None
    active: bool
    cin7_modified_at: datetime | None
    synced_at: datetime


class ProductOut(ProductSummary):
    options: list[OptionOut]


class SkuOut(OptionOut):
    product: ProductSummary


class PriceRowOut(BaseModel):
    option_id: int
    product_id: int
    sku: str | None
    prices: dict[str, Num]


class BranchOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str | None
    synced_at: datetime


class SyncRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    status: str
    started_at: datetime
    finished_at: datetime | None
    products_upserted: int
    options_upserted: int
    stock_rows_upserted: int
    deactivated: int
    api_calls: int
    notes: str | None
    error: str | None


class SyncStatusOut(BaseModel):
    data_as_of: datetime | None
    stale: bool
    last_full_success: SyncRunOut | None
    last_quick_success: SyncRunOut | None
    last_run: SyncRunOut | None
    cin7_calls_today: int
    cin7_daily_budget: int


class ItemOut(BaseModel):
    """One sellable SKU with its product details, prices and stock totals."""

    option_id: int
    product_id: int
    sku: str | None
    barcode: str | None
    product_name: str | None
    style_code: str | None
    brand: str | None
    category: str | None
    option: str | None
    prices: dict[str, Num]
    available: Num
    on_hand: Num


class BranchSummary(BaseModel):
    branch_id: int
    branch_name: str | None
    skus_in_stock: int
    on_hand: Num
    available: Num


class SummaryOut(BaseModel):
    products: int
    skus: int
    branches: int
    units_on_hand: Num
    units_available: Num
    skus_out_of_stock: int
    by_branch: list[BranchSummary]
