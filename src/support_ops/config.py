from decimal import Decimal
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_ADMIN_TOKEN = "dev-admin-token-change-me"
DEFAULT_MCP_TOKEN = "dev-mcp-token-change-me"
DEFAULT_MCP_RUNTIME_TOKEN = "dev-mcp-runtime-token-change-me"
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

    api_base_url: str = "http://localhost:8000"
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8001


def validate_startup_secrets(settings: Settings) -> None:
    """Refuse to start outside development/test if default or duplicate tokens are configured."""
    if settings.env.strip().lower() in DEV_ENVS:
        return

    defaults = {
        "API_ADMIN_TOKEN": (settings.api_admin_token, DEFAULT_ADMIN_TOKEN),
        "API_MCP_TOKEN": (settings.api_mcp_token, DEFAULT_MCP_TOKEN),
        "MCP_RUNTIME_TOKEN": (settings.mcp_runtime_token, DEFAULT_MCP_RUNTIME_TOKEN),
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
