"""Map Cin7 Omni JSON payloads onto table rows."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

# Used when an option has no priceColumns object.
FALLBACK_PRICE_FIELDS = ("retailPrice", "wholesalePrice", "vipPrice")


def parse_dt(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def to_decimal(value: Any) -> Decimal | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def to_int(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def to_text(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def product_row(p: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    pid = to_int(p.get("id"))
    if not pid:
        return None
    return {
        "id": pid,
        "style_code": to_text(p.get("styleCode")),
        "name": to_text(p.get("name")),
        "brand": to_text(p.get("brand")),
        "category": to_text(p.get("category")),
        "sub_category": to_text(p.get("subCategory")),
        "product_type": to_text(p.get("productType")),
        "status": to_text(p.get("status")),
        "cin7_created_at": parse_dt(p.get("createdDate")),
        "cin7_modified_at": parse_dt(p.get("modifiedDate")),
        "active": True,
        "synced_at": now,
        "raw": {k: v for k, v in p.items() if k != "productOptions"},
    }


def option_row(o: dict[str, Any], product_id: int, now: datetime) -> dict[str, Any] | None:
    oid = to_int(o.get("id"))
    if not oid:
        return None
    return {
        "id": oid,
        "product_id": product_id,
        "sku": to_text(o.get("code")),
        "barcode": to_text(o.get("barcode")),
        "supplier_code": to_text(o.get("supplierCode")),
        "option1": to_text(o.get("option1")),
        "option2": to_text(o.get("option2")),
        "option3": to_text(o.get("option3")),
        "size": to_text(o.get("size")),
        "status": to_text(o.get("status")),
        "special_price": to_decimal(o.get("specialPrice")),
        "specials_start_date": parse_dt(o.get("specialsStartDate")),
        "special_days": to_int(o.get("specialDays")),
        "cin7_modified_at": parse_dt(o.get("modifiedDate")),
        "active": True,
        "synced_at": now,
        "raw": o,
    }


def price_rows(o: dict[str, Any], option_id: int) -> list[dict[str, Any]]:
    cols = o.get("priceColumns")
    if isinstance(cols, dict) and cols:
        items = cols.items()
    else:
        items = ((k, o[k]) for k in FALLBACK_PRICE_FIELDS if k in o)
    return [{"option_id": option_id, "name": str(k), "price": to_decimal(v)} for k, v in items]


def stock_row(s: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    option_id = to_int(s.get("productOptionId"))
    branch_id = to_int(s.get("branchId"))
    if not option_id or branch_id is None:
        return None
    return {
        "option_id": option_id,
        "branch_id": branch_id,
        "product_id": to_int(s.get("productId")),
        "sku": to_text(s.get("code")),
        "branch_name": to_text(s.get("branchName")),
        "available": to_decimal(s.get("available")),
        "stock_on_hand": to_decimal(s.get("stockOnHand")),
        "open_sales": to_decimal(s.get("openSales")),
        "incoming": to_decimal(s.get("incoming")),
        "virtual": to_decimal(s.get("virtual")),
        "holding": to_decimal(s.get("holding")),
        "cin7_modified_at": parse_dt(s.get("modifiedDate")),
        "synced_at": now,
    }
