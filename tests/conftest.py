import os
import sys
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://support_ops:support_ops@localhost:5432/support_ops",
)
os.environ.setdefault("MAX_REFUND_CAP", "250.00")
os.environ.setdefault("ENV", "test")
os.environ.setdefault("API_ADMIN_TOKEN", "test-admin-token")
os.environ.setdefault("API_MCP_TOKEN", "test-mcp-token")
os.environ.setdefault("MCP_RUNTIME_TOKEN", "test-mcp-runtime-token")
os.environ.setdefault("API_APPROVAL_EXECUTOR_TOKEN", "test-approval-executor-token")

from scripts.seed import seed_database  # noqa: E402
from support_ops.api.main import app  # noqa: E402
from support_ops.config import get_settings  # noqa: E402
from support_ops.db import get_engine, get_sessionmaker  # noqa: E402

get_settings.cache_clear()
get_engine.cache_clear()
get_sessionmaker.cache_clear()

TRUNCATE_SQL = """
TRUNCATE TABLE
    outbox_emails,
    approval_requests,
    agent_tool_calls,
    agent_steps,
    agent_runs,
    idempotency_keys,
    ticket_messages,
    refunds,
    tickets,
    payments,
    order_items,
    orders,
    policies,
    customers
CASCADE
"""


@pytest.fixture(autouse=True)
def reset_and_seed_db():
    engine = get_engine()
    with engine.begin() as conn:
        conn.execute(text(TRUNCATE_SQL))
    with get_sessionmaker()() as db:
        seed_database(db)
    yield


@pytest.fixture
def admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {get_settings().api_admin_token}"}


@pytest.fixture
def mcp_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {get_settings().api_mcp_token}"}


@pytest_asyncio.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac
