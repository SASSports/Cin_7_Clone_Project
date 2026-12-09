from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://cin7:cin7@localhost:5432/cin7"

    # Cin7 Omni API
    cin7_base_url: str = "https://api.cin7.com/api/v1"
    cin7_username: str = ""
    cin7_api_key: str = ""
    cin7_page_size: int = 250  # Omni maximum
    cin7_max_per_second: int = 3
    cin7_max_per_minute: int = 60
    cin7_daily_call_budget: int = 4500  # Omni hard cap is 5000/day; keep headroom
    cin7_timeout_seconds: float = 60.0

    # Sync schedule
    full_sync_cron_hours: str = "0,6,12,18"
    quick_sync_interval_minutes: int = 30
    sync_timezone: str = "UTC"
    incremental_overlap_minutes: int = 10
    stock_incremental: bool = True
    # A full sync only deactivates/deletes missing records if it saw at least this
    # fraction of what is currently active (protects against a bad/empty API response).
    deactivate_safety_ratio: float = 0.5

    # Read API
    hidden_price_prefixes: str = "cost"
    api_rate_limit_per_minute: int = 120
    stale_after_minutes: int = 120

    # Admin console and access log
    session_hours: int = 12
    cookie_secure: bool = False  # set true when served over HTTPS
    access_log_retention_days: int = 90
    login_max_failures: int = 5  # per email+IP within 15 minutes


@lru_cache
def get_settings() -> Settings:
    return Settings()
