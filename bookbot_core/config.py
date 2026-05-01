"""
bookbot_core/config.py
Centralised settings loaded from Azure App Configuration + environment variables.
All secrets are read from Azure Key Vault at runtime via Managed Identity —
never from environment variables or config files.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BOOKBOT_",
        env_file=".env",          # only used locally / in dev
        env_file_encoding="utf-8",
        case_sensitive=False,
        # pydantic-settings 2.14+ matches every BOOKBOT_* env var by default
        # and rejects any not declared as model fields. Several BOOKBOT_INGEST_*
        # cost-guard knobs are read directly via os.getenv in
        # bookbot_ingestion/cost_guards.py and intentionally not modeled here;
        # ignore them so Settings() construction doesn't fail in those envs.
        extra="ignore",
    )

    # ── Azure resource identifiers ────────────────────────────────────────────
    azure_key_vault_url: str = Field(..., description="https://kv-bookbot-dev.vault.azure.net/")
    azure_service_bus_namespace: str = Field(..., description="sb-bookbot-dev.servicebus.windows.net")
    azure_storage_account_name: str = Field(..., description="stbookbotdev")
    azure_app_config_endpoint: str = Field(..., description="https://appcs-bookbot-dev.azconfig.io")
    azure_app_insights_connection_string: str = Field(default="")
    # Redis decommissioned (April 2026). The QBO rate limiter is now per-
    # process and the daily-budget counter uses an Azure Storage append
    # blob. Kept as optional legacy fields so .env files lingering from
    # before the cutover don't break startup; new deploys leave them blank.
    azure_redis_host: str = Field(default="", description="(deprecated)")
    azure_redis_port: int = Field(default=0, description="(deprecated)")
    azure_postgres_host: str = Field(..., description="psql-bookbot-dev.postgres.database.azure.com")
    azure_postgres_db: str = Field(default="bookbot")
    azure_postgres_user: str = Field(..., description="bookbot-app (Azure AD user)")

    # ── Runtime config (overridden by App Configuration) ──────────────────────
    confidence_threshold: float = Field(default=0.85)
    high_value_threshold_usd: float = Field(default=5000.0)
    qbo_rate_limit_per_min: int = Field(default=450)
    claude_model: str = Field(default="claude-sonnet-4-20250514")
    claude_model_simple: str = Field(default="claude-haiku-4-5-20251001")
    max_tokens_per_request: int = Field(default=4096)
    prompt_version: str = Field(default="v1.0")
    memory_update_min_confidence: float = Field(default=0.90)
    reconciliation_tolerance_pct: float = Field(default=0.1)
    exception_alert_delay_min: int = Field(default=120)

    # ── Service Bus queue names ───────────────────────────────────────────────
    tasks_queue_name: str = Field(default="bookbot-tasks")
    exceptions_queue_name: str = Field(default="bookbot-exceptions")

    # ── Teams webhook (for exception notifications) ───────────────────────────
    teams_webhook_url: str = Field(default="")

    # ── Azure deployment context ───────────────────────────────────────────────
    # Injected by main.bicep at deploy time so the orchestrator can call the
    # Azure Management API (e.g. start Postgres from stopped state).
    # Empty in local dev — cold-start wake logic is skipped when blank.
    azure_subscription_id: str = Field(default="")
    azure_resource_group: str = Field(default="")

    # ── Environment ───────────────────────────────────────────────────────────
    environment: str = Field(default="dev")
    log_level: str = Field(default="INFO")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
