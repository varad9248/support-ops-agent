from decimal import Decimal
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = (
        "postgresql+psycopg://support_ops:support_ops@localhost:5432/support_ops"
    )
    max_refund_cap: Decimal = Decimal("250.00")

    api_admin_token: str = "dev-admin-token-change-me"
    api_mcp_token: str = "dev-mcp-token-change-me"

    api_base_url: str = "http://localhost:8000"
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8001


@lru_cache
def get_settings() -> Settings:
    return Settings()
