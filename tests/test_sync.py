from decimal import Decimal

from sqlalchemy import select, text

from app.db import get_engine, session_scope
from app.models import Branch, OptionPrice, Product, ProductOption, StockLevel, SyncRun, SyncState
from app.sync.service import LOCK_KEY, run_sync
from tests.conftest import FakeCin7, make_option, make_product, make_stock


def sync(kind, fake):
    return run_sync(kind, client_factory=lambda on_call: fake)


def test_full_sync_loads_everything(catalog):
    products, stock = catalog
    fake = FakeCin7(products, stock)
    run = sync("full", fake)

    assert run.status == "success", run.error
    assert (run.products_upserted, run.options_upserted, run.stock_rows_upserted) == (3, 4, 5)
    assert fake.requests == [("Products", None), ("Stock", None)]
    with session_scope() as s:
        assert s.scalar(select(ProductOption.sku).where(ProductOption.id == 11)) == "W-RED"
        prices = {p.name: p.price for p in s.scalars(select(OptionPrice).where(OptionPrice.option_id == 11))}
        assert prices == {"retailNZD": Decimal("19.99"), "costNZD": Decimal("5"), "wholesaleNZD": Decimal("12.5")}
        assert {b.name for b in s.scalars(select(Branch))} == {"Auckland", "Wellington"}
        assert s.get(StockLevel, (11, 200)).available == Decimal("3")
        assert s.get(SyncState, "products_cursor") is not None


def test_quick_without_prior_full_runs_full(catalog):
    run = sync("quick", FakeCin7(*catalog))
    assert run.kind == "full"


def test_quick_sync_uses_modified_filter_and_updates(catalog):
    products, stock = catalog
    sync("full", FakeCin7(products, stock))

    changed = [make_product(1, "Widget v2", [make_option(11, 1, "W-RED", 24.99)], modified="2026-11-02T00:00:00Z")]
    changed_stock = [make_stock(11, 1, "W-RED", 100, "Auckland", 1, 2)]
    fake = FakeCin7(changed, changed_stock)
    run = sync("quick", fake)

    assert run.kind == "quick" and run.status == "success", run.error
    (p_path, p_where), (s_path, s_where) = fake.requests
    assert p_where.startswith("modifiedDate>'") and s_where.startswith("modifiedDate>'")
    with session_scope() as s:
        assert s.get(Product, 1).name == "Widget v2"
        assert s.scalar(select(OptionPrice.price).where(OptionPrice.option_id == 11, OptionPrice.name == "retailNZD")) == Decimal("24.99")
        # W-BLUE was dropped from product 1's payload -> inactive
        assert s.get(ProductOption, 12).active is False
        assert s.get(StockLevel, (11, 100)).available == Decimal("1")
        # untouched rows stay
        assert s.get(Product, 2).active is True
        assert s.get(StockLevel, (31, 200)).available == Decimal("7")


def test_full_sync_deactivates_removed_products(catalog):
    products, stock = catalog
    sync("full", FakeCin7(products, stock))

    remaining = [p for p in products if p["id"] != 2]
    remaining_stock = [r for r in stock if r["productId"] != 2]
    run = sync("full", FakeCin7(remaining, remaining_stock))

    assert run.status == "success" and run.deactivated == 1
    with session_scope() as s:
        assert s.get(Product, 2).active is False
        assert s.get(ProductOption, 21).active is False
        assert s.get(StockLevel, (21, 100)) is None
        assert s.get(Product, 1).active is True


def test_full_sync_safety_guard_on_empty_response(catalog):
    sync("full", FakeCin7(*catalog))
    run = sync("full", FakeCin7([], []))

    assert run.status == "success" and run.deactivated == 0
    assert "Skipped product deactivation" in run.notes
    with session_scope() as s:
        assert s.scalar(select(text("count(*)")).select_from(Product).where(Product.active.is_(True))) == 3
        assert s.scalar(select(text("count(*)")).select_from(StockLevel)) == 5


def test_failure_is_recorded_and_cursor_not_advanced(catalog):
    sync("full", FakeCin7(*catalog))
    with session_scope() as s:
        cursor_before = s.get(SyncState, "products_cursor").value

    run = sync("quick", FakeCin7(*catalog, fail_on="Stock"))
    assert run.status == "failed" and "boom on Stock" in run.error
    with session_scope() as s:
        assert s.get(SyncState, "products_cursor").value == cursor_before
        assert s.get(SyncRun, run.id).finished_at is not None


def test_concurrent_sync_is_skipped(catalog):
    with get_engine().connect() as other:
        other.execute(text("SELECT pg_advisory_lock(:k)"), {"k": LOCK_KEY})
        assert sync("full", FakeCin7(*catalog)) is None
        other.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})
    assert sync("full", FakeCin7(*catalog)).status == "success"
