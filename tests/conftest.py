import os

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://cin7:cin7@localhost:5432/cin7_test")
os.environ["CIN7_USERNAME"] = "test-user"
os.environ["CIN7_API_KEY"] = "test-key"
os.environ["QUICK_SYNC_INTERVAL_MINUTES"] = "30"

import pytest  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402


def _ensure_database(url: str) -> None:
    u = make_url(url)
    admin = create_engine(u.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": u.database}).scalar()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{u.database}"'))
    admin.dispose()


@pytest.fixture(scope="session", autouse=True)
def database():
    _ensure_database(os.environ["DATABASE_URL"])
    from app.db import Base, get_engine, init_db

    Base.metadata.drop_all(get_engine())
    init_db()
    yield
    Base.metadata.drop_all(get_engine())


@pytest.fixture(autouse=True)
def clean_tables(database):
    from app.db import Base, get_engine

    names = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with get_engine().begin() as conn:
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    yield


def make_product(pid, name, options, modified="2026-11-01T10:00:00Z"):
    return {
        "id": pid,
        "status": "Public",
        "createdDate": "2026-01-01T00:00:00Z",
        "modifiedDate": modified,
        "styleCode": f"STYLE-{pid}",
        "name": name,
        "brand": "Acme",
        "category": "Widgets",
        "subCategory": "Small",
        "productType": "Physical",
        "productOptions": options,
    }


def make_option(oid, pid, sku, retail, cost=5, wholesale=None):
    cols = {"retailNZD": retail, "costNZD": cost}
    if wholesale is not None:
        cols["wholesaleNZD"] = wholesale
    return {
        "id": oid,
        "productId": pid,
        "code": sku,
        "barcode": f"94{oid:011d}",
        "supplierCode": f"SUP-{oid}",
        "option1": "Red",
        "option2": "",
        "option3": None,
        "size": "M",
        "status": "Primary",
        "specialPrice": 0,
        "specialsStartDate": None,
        "specialDays": 0,
        "modifiedDate": "2026-11-01T10:00:00Z",
        "priceColumns": cols,
    }


def make_stock(oid, pid, sku, branch_id, branch_name, available, on_hand):
    return {
        "productId": pid,
        "productOptionId": oid,
        "modifiedDate": "2026-11-01T10:00:00Z",
        "code": sku,
        "branchId": branch_id,
        "branchName": branch_name,
        "available": available,
        "stockOnHand": on_hand,
        "openSales": on_hand - available,
        "incoming": 0,
        "virtual": 0,
        "holding": 0,
    }


class FakeCin7:
    """Stands in for Cin7Client; serves fixed data in pages and records filters used."""

    def __init__(self, products, stock, page_size=2, fail_on=None):
        self.products = products
        self.stock = stock
        self.page_size = page_size
        self.fail_on = fail_on
        self.calls = 0
        self.requests = []

    def paginate(self, path, *, where=None, order=None):
        self.requests.append((path, where))
        if self.fail_on == path:
            raise RuntimeError(f"boom on {path}")
        data = self.products if path == "Products" else self.stock
        for i in range(0, len(data), self.page_size):
            self.calls += 1
            yield data[i : i + self.page_size]

    def close(self):
        pass


@pytest.fixture
def catalog():
    products = [
        make_product(1, "Widget", [make_option(11, 1, "W-RED", 19.99, wholesale=12.5), make_option(12, 1, "W-BLUE", 21)]),
        make_product(2, "Gadget", [make_option(21, 2, "G-1", 99)]),
        make_product(3, "Doohickey", [make_option(31, 3, "D-1", 5.5)]),
    ]
    stock = [
        make_stock(11, 1, "W-RED", 100, "Auckland", 8, 10),
        make_stock(11, 1, "W-RED", 200, "Wellington", 3, 3),
        make_stock(12, 1, "W-BLUE", 100, "Auckland", 0, 0),
        make_stock(21, 2, "G-1", 100, "Auckland", 4, 4),
        make_stock(31, 3, "D-1", 200, "Wellington", 7, 7),
    ]
    return products, stock
