from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from sqlalchemy import text

from app.api.admin import admin_router, auth_router
from app.api.middleware import AccessMiddleware
from app.api.routes import router
from app.db import session_scope

app = FastAPI(
    title="Cin7 Omni Mirror API",
    version="1.0.0",
    description="Read-only access to products, prices and stock mirrored from Cin7 Omni. "
    "Authenticate with the `X-API-Key` header. Keys are managed in the admin console at `/admin`.",
)
app.add_middleware(AccessMiddleware)
app.include_router(router)
app.include_router(auth_router)
app.include_router(admin_router)


STATIC = Path(__file__).parent / "static"
DASHBOARD = STATIC / "dashboard.html"


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    """Item summary page. The page is public; its data is fetched from /v1 with the user's API key."""
    return FileResponse(DASHBOARD, media_type="text/html")


@app.get("/admin", include_in_schema=False)
def admin_console() -> FileResponse:
    """Admin console page. Its data comes from /admin/api, which requires a signed-in user."""
    return FileResponse(STATIC / "admin.html", media_type="text/html")


@app.get("/health", tags=["meta"])
def health() -> dict[str, str]:
    with session_scope() as s:
        s.execute(text("SELECT 1"))
    return {"status": "ok"}
