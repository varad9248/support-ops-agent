import json
import socket
import threading
import time
from collections.abc import Generator
from typing import Any

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from scripts.seed import ALICE_ID, TCK_2001_ID, TCK_2003_ID
from support_ops.api.main import app as api_app
from support_ops.config import get_settings
from support_ops.mcp.server import build_mcp_server


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_uvicorn(asgi_app: Any, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    config = uvicorn.Config(asgi_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, f"uvicorn server on port {port} failed to start"
    return server, thread


@pytest.fixture(scope="module")
def live_mcp_url() -> Generator[str, None, None]:
    api_port = _free_port()
    mcp_port = _free_port()

    settings = get_settings()
    prev_base_url = settings.api_base_url
    settings.api_base_url = f"http://127.0.0.1:{api_port}"

    api_server, api_thread = _run_uvicorn(api_app, api_port)
    mcp_server_obj = build_mcp_server()
    mcp_app = mcp_server_obj.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host="127.0.0.1",
    )
    mcp_server, mcp_thread = _run_uvicorn(mcp_app, mcp_port)

    try:
        yield f"http://127.0.0.1:{mcp_port}/mcp"
    finally:
        mcp_server.should_exit = True
        api_server.should_exit = True
        mcp_thread.join(timeout=5)
        api_thread.join(timeout=5)
        settings.api_base_url = prev_base_url


def _extract_payload(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None) is not None:
        return result.structured_content
    if getattr(result, "structuredContent", None) is not None:
        return result.structuredContent
    text = result.content[0].text
    return json.loads(text)


async def _call_tool(
    url: str,
    tool_name: str,
    arguments: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    async with httpx.AsyncClient(headers=headers or {}, timeout=15.0) as http_client:
        async with streamable_http_client(url, http_client=http_client) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments)
                return _extract_payload(result)


@pytest.mark.asyncio
async def test_mcp_tool_schemas_hide_context_and_use_decimal_strings(live_mcp_url: str):
    async with httpx.AsyncClient(timeout=15.0) as http_client:
        async with streamable_http_client(live_mcp_url, http_client=http_client) as (
            read,
            write,
        ):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()

    tools = {t.name: t for t in listed.tools}
    expected = {
        "get_order",
        "search_policy",
        "get_customer_history",
        "draft_reply",
        "add_internal_note",
        "escalate_ticket",
        "issue_refund",
        "cancel_order",
        "send_external_email",
    }
    assert set(tools.keys()) == expected

    for name, tool in tools.items():
        schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
        props = schema.get("properties", {})
        assert "ticket_id" not in props, f"{name} leaked ticket_id into schema"
        assert "customer_id" not in props, f"{name} leaked customer_id into schema"
        assert "idempotency_key" not in props, f"{name} leaked idempotency_key into schema"

    refund_schema = (
        tools["issue_refund"].input_schema
        if hasattr(tools["issue_refund"], "input_schema")
        else tools["issue_refund"].inputSchema
    )
    assert refund_schema["properties"]["amount"]["type"] == "string"


@pytest.mark.asyncio
async def test_mcp_missing_and_invalid_ticket_header(live_mcp_url: str):
    missing = await _call_tool(live_mcp_url, "get_order", {"order_ref": "ORD-1001"})
    assert missing["error"] == "missing_ticket_context"

    invalid = await _call_tool(
        live_mcp_url,
        "get_order",
        {"order_ref": "ORD-1001"},
        headers={"X-Ticket-Id": "not-a-uuid"},
    )
    assert invalid["error"] == "invalid_ticket_id"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("issue_refund", {"order_ref": "ORD-1001", "amount": "25.00", "reason": "test"}),
        ("cancel_order", {"order_ref": "ORD-1004", "reason": "test"}),
        ("send_external_email", {"subject": "hi", "body": "hello"}),
    ],
)
async def test_mcp_refuses_approval_required_tools(
    live_mcp_url: str, tool_name: str, args: dict[str, Any]
):
    payload = await _call_tool(
        live_mcp_url,
        tool_name,
        args,
        headers={"X-Ticket-Id": str(TCK_2001_ID)},
    )
    assert payload["error"] == "approval_execution_disabled"
    assert payload["tool"] == tool_name
    assert "Milestone 3" in payload["message"]


@pytest.mark.asyncio
async def test_mcp_issue_refund_rejects_bad_decimal_string(live_mcp_url: str):
    payload = await _call_tool(
        live_mcp_url,
        "issue_refund",
        {"order_ref": "ORD-1001", "amount": "not-a-number", "reason": "test"},
        headers={"X-Ticket-Id": str(TCK_2001_ID)},
    )
    assert payload["error"] == "invalid_amount"


@pytest.mark.asyncio
async def test_mcp_reads_and_cross_customer_block_over_streamable_http(live_mcp_url: str):
    alice_headers = {"X-Ticket-Id": str(TCK_2001_ID)}

    order = await _call_tool(
        live_mcp_url, "get_order", {"order_ref": "ORD-1001"}, headers=alice_headers
    )
    assert order["order_number"] == "ORD-1001"
    assert order["total_amount"] == "120.00"
    assert isinstance(order["total_amount"], str)

    policies = await _call_tool(
        live_mcp_url, "search_policy", {"query": "return window"}, headers=alice_headers
    )
    assert len(policies["items"]) >= 1

    history = await _call_tool(
        live_mcp_url, "get_customer_history", {}, headers=alice_headers
    )
    assert history["customer"]["id"] == str(ALICE_ID)

    # Alice's ticket TCK-2003 attempting to read Bob's ORD-1005 -> 404
    blocked = await _call_tool(
        live_mcp_url,
        "get_order",
        {"order_ref": "ORD-1005"},
        headers={"X-Ticket-Id": str(TCK_2003_ID)},
    )
    assert blocked["error"] == "api_error"
    assert blocked["status_code"] == 404


@pytest.mark.asyncio
async def test_mcp_writes_require_runtime_idempotency_key_header(live_mcp_url: str):
    # Without Idempotency-Key -> rejected by MCP without calling API
    for tool_name, args in [
        ("draft_reply", {"body": "Draft without key"}),
        ("add_internal_note", {"body": "Note without key"}),
        ("escalate_ticket", {"reason": "Need human", "priority": "urgent"}),
    ]:
        missing = await _call_tool(
            live_mcp_url,
            tool_name,
            args,
            headers={"X-Ticket-Id": str(TCK_2001_ID)},
        )
        assert missing["error"] == "missing_idempotency_key"

    # With Idempotency-Key -> succeeds and replays identically
    hdrs = {"X-Ticket-Id": str(TCK_2001_ID), "Idempotency-Key": "mcp-draft-1"}
    r1 = await _call_tool(live_mcp_url, "draft_reply", {"body": "Hello Alice"}, headers=hdrs)
    r2 = await _call_tool(live_mcp_url, "draft_reply", {"body": "Hello Alice"}, headers=hdrs)
    assert r1["kind"] == "draft_reply"
    assert r1["id"] == r2["id"]
