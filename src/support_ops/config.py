from decimal import Decimal
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_ADMIN_TOKEN = "dev-admin-token-change-me"
DEFAULT_MCP_TOKEN = "dev-mcp-token-change-me"
DEFAULT_MCP_RUNTIME_TOKEN = "dev-mcp-runtime-token-change-me"
DEFAULT_APPROVAL_EXECUTOR_TOKEN = "dev-approval-executor-token-change-me"
DEV_ENVS = {"dev", "development", "test"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: str = "development"
    database_url: str = (
        "postgresql+psycopg://support_ops:support_ops@localhost:5432/support_ops"
    )
    max_refund_cap: Decimal = Decimal("250.00")

    api_admin_token: str = DEFAULT_ADMIN_TOKEN
    api_mcp_token: str = DEFAULT_MCP_TOKEN
    mcp_runtime_token: str = DEFAULT_MCP_RUNTIME_TOKEN
    api_approval_executor_token: str = DEFAULT_APPROVAL_EXECUTOR_TOKEN

    approval_ttl_minutes: int = 60
    otel_exporter_otlp_endpoint: str = ""

    api_base_url: str = "http://localhost:8000"
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8001

    # Milestone 2: custom agent loop settings
    agent_model: str = "gemini-3.5-flash-lite"
    gemini_api_key: str = ""
    gemini_api_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    agent_max_steps: int = 8
    agent_model_timeout_seconds: float = 30.0
    agent_tool_timeout_seconds: float = 15.0
    agent_max_retries: int = 3
    agent_backoff_base_seconds: float = 0.5
    agent_lease_seconds: int = 60
    agent_heartbeat_seconds: float = 15.0
    agent_max_claim_attempts: int = 5
    agent_max_rate_limit_attempts: int = 5
    agent_rpm_limit: int = 12
    # Official Gemini Developer API Paid-tier pricing for gemini-3.5-flash-lite
    # Source: https://ai.google.dev/gemini-api/docs/pricing
    agent_input_cost_per_million: Decimal = Decimal("0.30")
    agent_output_cost_per_million: Decimal = Decimal("2.50")
    mcp_url: str = "http://localhost:8001/mcp"


def validate_startup_secrets(settings: Settings) -> None:
    """Refuse to start outside development/test if default or duplicate tokens are configured."""
    tokens = [
        ("API_ADMIN_TOKEN", settings.api_admin_token),
        ("API_MCP_TOKEN", settings.api_mcp_token),
        ("MCP_RUNTIME_TOKEN", settings.mcp_runtime_token),
        ("API_APPROVAL_EXECUTOR_TOKEN", settings.api_approval_executor_token),
    ]
    # API_APPROVAL_EXECUTOR_TOKEN must NEVER match another token, in ANY environment.
    for name, val in tokens[:-1]:
        if settings.api_approval_executor_token and val == settings.api_approval_executor_token:
            raise RuntimeError(
                f"Refusing to start: API_APPROVAL_EXECUTOR_TOKEN must not match {name}."
            )

    if settings.env.strip().lower() in DEV_ENVS:
        return

    defaults = {
        "API_ADMIN_TOKEN": (settings.api_admin_token, DEFAULT_ADMIN_TOKEN),
        "API_MCP_TOKEN": (settings.api_mcp_token, DEFAULT_MCP_TOKEN),
        "MCP_RUNTIME_TOKEN": (settings.mcp_runtime_token, DEFAULT_MCP_RUNTIME_TOKEN),
        "API_APPROVAL_EXECUTOR_TOKEN": (
            settings.api_approval_executor_token,
            DEFAULT_APPROVAL_EXECUTOR_TOKEN,
        ),
    }
    bad = [
        name
        for name, (val, default_val) in defaults.items()
        if not val or not val.strip() or val == default_val
    ]
    if bad:
        raise RuntimeError(
            f"Refusing to start in ENV={settings.env!r} with default/empty secrets: "
            + ", ".join(bad)
        )
    if settings.api_admin_token == settings.api_mcp_token:
        raise RuntimeError(
            "Refusing to start: API_ADMIN_TOKEN and API_MCP_TOKEN must be distinct."
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
