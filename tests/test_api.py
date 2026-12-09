import pytest
from fastapi.testclient import TestClient

from app.api import deps
from app.api.main import app
from app.auth import create_api_client
from app.db import session_scope
from app.models import ApiClient
from app.sync.service import run_sync
from tests.conftest import FakeCin7


@pytest.fixture
def api(catalog):
    run_sync("full", client_factory=lambda on_call: FakeCin7(*catalog))
    return TestClient(app)


def key(scopes="read"):
    with session_scope() as s:
        return create_api_client(s, "test", scopes)[1]


def test_health_needs_no_key(api):
    assert api.get("/health").json() == {"status": "ok"}


def test_requires_valid_key(api):
    assert api.get("/v1/products").status_code == 401
    assert api.get("/v1/products", headers={"X-API-Key": "c7k_nope"}).status_code == 401


def test_revoked_key_rejected(api):
    k = key()
    with session_scope() as s:
        s.query(ApiClient).update({"active": False})
        s.commit()
    assert api.get("/v1/products", headers={"X-API-Key": k}).status_code == 401


def test_list_products_hides_cost_by_default(api):
    body = api.get("/v1/products", headers={"X-API-Key": key()}).json()
    assert body["total"] == 3
    widget = body["data"][0]
    red = widget["options"][0]
    assert red["sku"] == "W-RED"
    assert red["prices"] == {"retailNZD": 19.99, "wholesaleNZD": 12.5}
    assert red["total_available"] == 11.0
    assert {s["branch_name"] for s in red["stock"]} == {"Auckland", "Wellington"}


def test_cost_scope_sees_cost(api):
    body = api.get("/v1/skus/W-RED", headers={"X-API-Key": key("read read:cost")}).json()
    assert body["prices"]["costNZD"] == 5.0
    assert body["product"]["name"] == "Widget"


def test_product_filters(api):
    h = {"X-API-Key": key()}
    assert [p["id"] for p in api.get("/v1/products?sku=G-1,D-1", headers=h).json()["data"]] == [2, 3]
    assert api.get("/v1/products?q=gadg", headers=h).json()["total"] == 1
    assert api.get("/v1/products?limit=2&page=2", headers=h).json()["data"][0]["id"] == 3
    assert api.get("/v1/products/999", headers=h).status_code == 404
    assert api.get("/v1/skus/NOPE", headers=h).status_code == 404


def test_stock_and_prices_endpoints(api):
    h = {"X-API-Key": key()}
    stock = api.get("/v1/stock?sku=W-RED&branch_id=100", headers=h).json()
    assert stock["total"] == 1 and stock["data"][0]["available"] == 8.0
    prices = api.get("/v1/prices?sku=W-RED,G-1&column=retailNZD", headers=h).json()
    assert [p["prices"] for p in prices["data"]] == [{"retailNZD": 19.99}, {"retailNZD": 99.0}]
    assert api.get("/v1/prices?column=costNZD", headers=h).json()["data"][0]["prices"] == {}
    assert len(api.get("/v1/branches", headers=h).json()) == 2


def test_sync_status(api):
    body = api.get("/v1/sync/status", headers={"X-API-Key": key()}).json()
    assert body["stale"] is False
    assert body["last_full_success"]["products_upserted"] == 3


def test_rate_limit(api, monkeypatch):
    monkeypatch.setattr(deps.rate_limiter, "per_minute", 2)
    monkeypatch.setattr(deps.rate_limiter, "_hits", {})
    h = {"X-API-Key": key()}
    codes = [api.get("/v1/branches", headers=h).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_dashboard_page_is_served(api):
    res = api.get("/")
    assert res.status_code == 200 and "text/html" in res.headers["content-type"]
    assert "Item summary" in res.text


def test_summary(api):
    body = api.get("/v1/summary", headers={"X-API-Key": key()}).json()
    assert (body["products"], body["skus"], body["branches"]) == (3, 4, 2)
    assert body["units_on_hand"] == 24.0 and body["units_available"] == 22.0
    assert body["skus_out_of_stock"] == 1  # W-BLUE
    akl = next(b for b in body["by_branch"] if b["branch_name"] == "Auckland")
    assert akl["skus_in_stock"] == 2 and akl["available"] == 12.0


def test_items_search_and_stock_filter(api):
    h = {"X-API-Key": key()}
    body = api.get("/v1/items", headers=h).json()
    assert body["total"] == 4
    assert [i["sku"] for i in body["data"]] == ["D-1", "G-1", "W-BLUE", "W-RED"]
    red = body["data"][3]
    assert red["available"] == 11.0 and red["on_hand"] == 13.0 and "costNZD" not in red["prices"]
    assert red["option"] == "Red / M"
    assert [i["sku"] for i in api.get("/v1/items?q=widget", headers=h).json()["data"]] == ["W-BLUE", "W-RED"]
    assert [i["sku"] for i in api.get("/v1/items?in_stock=false", headers=h).json()["data"]] == ["W-BLUE"]
    assert api.get("/v1/items?q=STYLE-2", headers=h).json()["data"][0]["sku"] == "G-1"
