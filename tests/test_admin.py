from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.api import admin as admin_module
from app.api import deps
from app.api.main import app
from app.api.middleware import origin_cache
from app.auth import create_user, hash_password, verify_password
from app.db import session_scope
from app.sync.service import run_sync
from tests.conftest import FakeCin7

ADMIN = ("admin@example.com", "correct horse battery")
VIEWER = ("viewer@example.com", "viewer password 1")


@pytest.fixture(autouse=True)
def fresh_state():
    admin_module.login_throttle._fails.clear()
    deps.rate_limiter._hits.clear()
    origin_cache.invalidate()
    yield


@pytest.fixture
def users(catalog):
    run_sync("full", client_factory=lambda on_call: FakeCin7(*catalog))
    with session_scope() as s:
        create_user(s, ADMIN[0], ADMIN[1], "admin", "Ada Admin")
        create_user(s, VIEWER[0], VIEWER[1], "viewer")


def signed_in(creds, **kw) -> TestClient:
    c = TestClient(app, **kw)
    res = c.post("/auth/login", json={"email": creds[0], "password": creds[1]})
    assert res.status_code == 200, res.text
    return c


def new_key(admin: TestClient, **grants) -> dict:
    res = admin.post("/admin/api/keys", json={"name": "Shop", **grants})
    assert res.status_code == 201, res.text
    return res.json()


def test_password_hashing():
    h = hash_password("s3cret-password")
    assert h.startswith("scrypt$") and verify_password("s3cret-password", h)
    assert not verify_password("wrong", h) and not verify_password("x", "garbage")


def test_login_and_session(users):
    c = TestClient(app)
    assert c.get("/admin/api/keys").status_code == 401
    assert c.post("/auth/login", json={"email": ADMIN[0], "password": "nope"}).status_code == 401
    res = c.post("/auth/login", json={"email": "ADMIN@example.com ", "password": ADMIN[1]})
    assert res.status_code == 200 and res.json()["role"] == "admin"
    assert "httponly" in res.headers["set-cookie"].lower()
    assert c.get("/auth/me").json()["email"] == ADMIN[0]
    assert c.post("/auth/logout").status_code == 204
    assert c.get("/auth/me").status_code == 401


def test_login_throttled_after_repeated_failures(users):
    c = TestClient(app)
    codes = [c.post("/auth/login", json={"email": ADMIN[0], "password": "bad"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]
    # Even the right password is refused while throttled
    assert c.post("/auth/login", json={"email": ADMIN[0], "password": ADMIN[1]}).status_code == 429


def test_viewer_is_read_only(users):
    admin = signed_in(ADMIN)
    new_key(admin)
    viewer = signed_in(VIEWER)
    assert len(viewer.get("/admin/api/keys").json()) == 1
    assert viewer.get("/admin/api/access-logs").status_code == 200
    assert viewer.post("/admin/api/keys", json={"name": "x"}).status_code == 403
    assert viewer.post("/admin/api/users", json={"email": "a@b.c", "password": "0123456789"}).status_code == 403


def test_create_key_with_grants_and_use_it(users):
    admin = signed_in(ADMIN)
    k = new_key(
        admin,
        notes="Storefront",
        allowed_origins=["https://Shop.Example.com/"],
        daily_quota=1000,
        rate_limit_per_minute=30,
    )
    assert k["api_key"].startswith("c7k_") and k["status"] == "active"
    assert k["allowed_origins"] == ["https://shop.example.com"]
    assert k["created_by"] == ADMIN[0] and k["effective_rate_limit_per_minute"] == 30
    listed = admin.get("/admin/api/keys").json()[0]
    assert "api_key" not in listed

    api = TestClient(app)
    res = api.get("/v1/branches", headers={"X-API-Key": k["api_key"]})
    assert res.status_code == 200
    assert res.headers["X-Quota-Remaining"] == "999"
    assert admin.get(f"/admin/api/keys/{k['id']}").json()["requests_today"] == 1


def test_invalid_grants_rejected(users):
    admin = signed_in(ADMIN)
    for bad in (
        {"allowed_origins": ["shop.example.com"]},
        {"allowed_origins": ["https://x.com/path"]},
        {"allowed_ips": ["999.1.1.1"]},
        {"scopes": "read write"},
        {"daily_quota": 0},
    ):
        assert admin.post("/admin/api/keys", json={"name": "x", **bad}).status_code == 422, bad


def test_origin_grant_and_cors(users):
    admin = signed_in(ADMIN)
    key = new_key(admin, allowed_origins=["https://shop.example.com"])["api_key"]
    api = TestClient(app)
    ok = api.get("/v1/branches", headers={"X-API-Key": key, "Origin": "https://shop.example.com"})
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == "https://shop.example.com"
    bad = api.get("/v1/branches", headers={"X-API-Key": key, "Origin": "https://evil.example"})
    assert bad.status_code == 403 and "access-control-allow-origin" not in bad.headers

    pre = api.options(
        "/v1/branches",
        headers={"Origin": "https://shop.example.com", "Access-Control-Request-Method": "GET",
                 "Access-Control-Request-Headers": "x-api-key"},
    )
    assert pre.status_code == 204 and "X-API-Key" in pre.headers["access-control-allow-headers"]
    assert api.options("/v1/branches", headers={"Origin": "https://evil.example",
                                                "Access-Control-Request-Method": "GET"}).status_code == 403


def test_key_without_origins_gets_no_cors(users):
    admin = signed_in(ADMIN)
    key = new_key(admin)["api_key"]
    res = TestClient(app).get("/v1/branches", headers={"X-API-Key": key, "Origin": "https://other.example"})
    assert res.status_code == 200 and "access-control-allow-origin" not in res.headers


def test_ip_grant(users):
    admin = signed_in(ADMIN)
    key = new_key(admin, allowed_ips=["10.0.0.0/8"])["api_key"]
    inside = TestClient(app, client=("10.1.2.3", 5000))
    outside = TestClient(app, client=("192.0.2.7", 5000))
    assert inside.get("/v1/branches", headers={"X-API-Key": key}).status_code == 200
    assert outside.get("/v1/branches", headers={"X-API-Key": key}).status_code == 403


def test_expired_key(users):
    admin = signed_in(ADMIN)
    k = new_key(admin)
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    assert admin.patch(f"/admin/api/keys/{k['id']}", json={"expires_at": past}).json()["status"] == "expired"
    assert TestClient(app).get("/v1/branches", headers={"X-API-Key": k["api_key"]}).status_code == 401


def test_daily_quota_and_per_key_rate_limit(users):
    admin = signed_in(ADMIN)
    api = TestClient(app)
    q = new_key(admin, daily_quota=2)["api_key"]
    codes = [api.get("/v1/branches", headers={"X-API-Key": q}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    r = new_key(admin, rate_limit_per_minute=1)["api_key"]
    codes = [api.get("/v1/branches", headers={"X-API-Key": r}).status_code for _ in range(2)]
    assert codes == [200, 429]


def test_partial_update_and_revoke(users):
    admin = signed_in(ADMIN)
    k = new_key(admin, daily_quota=50, allowed_ips=["10.0.0.1"])
    upd = admin.patch(f"/admin/api/keys/{k['id']}", json={"name": "Renamed", "daily_quota": None}).json()
    assert upd["name"] == "Renamed" and upd["daily_quota"] is None and upd["allowed_ips"] == ["10.0.0.1/32"]
    rev = admin.post(f"/admin/api/keys/{k['id']}/revoke").json()
    assert rev["status"] == "revoked" and rev["revoked_at"]
    assert TestClient(app).get("/v1/branches", headers={"X-API-Key": k["api_key"]}).status_code == 401


def test_access_log(users):
    admin = signed_in(ADMIN)
    k = new_key(admin)
    api = TestClient(app)
    h = {"X-API-Key": k["api_key"], "User-Agent": "shop-sync/1.0"}
    api.get("/v1/branches", headers=h)
    api.get("/v1/skus/W-RED?x=1", headers=h)
    api.get("/v1/skus/NOPE", headers=h)
    api.get("/v1/branches", headers={"X-API-Key": "c7k_wrong"})

    page = admin.get(f"/admin/api/access-logs?client_id={k['id']}").json()
    assert page["total"] == 3
    newest = page["data"][0]
    assert (newest["path"], newest["status"], newest["client_name"]) == ("/v1/skus/NOPE", 404, "Shop")
    assert page["data"][1]["query"] == "x=1" and page["data"][1]["user_agent"] == "shop-sync/1.0"

    denied = admin.get("/admin/api/access-logs?kind=api&status=401").json()["data"]
    assert len(denied) == 1 and denied[0]["client_id"] is None and denied[0]["error"] == "Missing or invalid API key"
    console = admin.get("/admin/api/access-logs?kind=console&path=/auth/login").json()["data"]
    assert console[0]["user_email"] == ADMIN[0]

    usage = {u["client_name"]: u for u in admin.get("/admin/api/access-logs/usage").json()}
    assert usage["Shop"]["requests"] == 3 and usage["Shop"]["denied"] == 1
    assert admin.get("/admin/api/access-logs?status=abc").status_code == 422


def test_user_management(users):
    admin = signed_in(ADMIN)
    me = admin.get("/auth/me").json()
    assert admin.patch(f"/admin/api/users/{me['id']}", json={"role": "viewer"}).status_code == 409
    res = admin.post("/admin/api/users", json={"email": "new@example.com", "password": "short", "role": "viewer"})
    assert res.status_code == 422
    new = admin.post("/admin/api/users", json={"email": "new@example.com", "password": "long enough pw", "role": "viewer"})
    assert new.status_code == 201
    other = signed_in(("new@example.com", "long enough pw"))
    admin.patch(f"/admin/api/users/{new.json()['id']}", json={"active": False})
    assert other.get("/auth/me").status_code == 401
    assert TestClient(app).post("/auth/login", json={"email": "new@example.com", "password": "long enough pw"}).status_code == 401


def test_change_own_password(users):
    c = signed_in(VIEWER)
    assert c.post("/auth/password", json={"current_password": "wrong", "new_password": "another password"}).status_code == 400
    assert c.post("/auth/password", json={"current_password": VIEWER[1], "new_password": "another password"}).status_code == 204
    signed_in((VIEWER[0], "another password"))


def test_admin_page_is_served():
    res = TestClient(app).get("/admin")
    assert res.status_code == 200 and "Cin7 Mirror · Admin" in res.text
