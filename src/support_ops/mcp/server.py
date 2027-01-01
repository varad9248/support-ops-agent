import json
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx
import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context

from support_ops.config import get_settings


def _get_header(ctx: Context, name: str) -> str | None:
    headers = ctx.headers or {}
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


def _require_ticket_id(ctx: Context) -> tuple[str | None, dict[str, Any] | None]:
    raw = _get_header(ctx, "x-ticket-id")
    if not raw or not raw.strip():
        return None, {
            "error": "missing_ticket_context",
            "message": "Missing required X-Ticket-Id header from trusted runtime.",
        }
    value = raw.strip()
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None, {
            "error": "invalid_ticket_id",
            "message": "X-Ticket-Id header must be a valid UUID.",
        }
    return str(parsed), None


def _require_idempotency_key(ctx: Context) -> tuple[str | None, dict[str, Any] | None]:
    raw = _get_header(ctx, "idempotency-key")
    if not raw or not raw.strip():
        return None, {
            "error": "missing_idempotency_key",
            "message": (
                "Missing required Idempotency-Key header from trusted runtime. "
                "The MCP server never generates idempotency keys."
            ),
        }
    return raw.strip(), None


def _parse_decimal_amount(amount: str) -> tuple[str | None, dict[str, Any] | None]:
    if not isinstance(amount, str) or not amount.strip():
        return None, {
            "error": "invalid_amount",
            "message": "amount must be a positive decimal string (e.g. '25.00').",
        }
    try:
        val = Decimal(amount.strip())
    except InvalidOperation:
        return None, {
            "error": "invalid_amount",
            "message": f"Invalid decimal amount string: {amount!r}.",
        }
    if val <= 0 or not val.is_finite():
        return None, {
            "error": "invalid_amount",
            "message": "amount must be a finite positive decimal string.",
        }
    return f"{val.quantize(Decimal('0.01')):.2f}", None


def _refuse_approval_required(tool_name: str, ctx: Context) -> dict[str, Any]:
    ticket_id, err = _require_ticket_id(ctx)
    if err is not None:
        return err
    return {
        "error": "approval_execution_disabled",
        "tool": tool_name,
        "ticket_id": ticket_id,
        "milestone": 1,
        "message": (
            f"Approval execution for '{tool_name}' is not enabled until Milestone 3."
        ),
    }


def _api_headers(ticket_id: str, idempotency_key: str | None = None) -> dict[str, str]:
    settings = get_settings()
    headers = {
        "Authorization": f"Bearer {settings.api_mcp_token}",
        "X-Ticket-Id": ticket_id,
    }
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


async def _api_request(
    method: str,
    path: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    url = f"{settings.api_base_url.rstrip('/')}{path}"

    async def _do(c: httpx.AsyncClient) -> httpx.Response:
        return await c.request(method, url, headers=headers, params=params, json=json_body)

    if client is not None:
        resp = await _do(client)
    else:
        async with httpx.AsyncClient(timeout=15.0) as c:
            resp = await _do(c)

    try:
        data = resp.json()
    except json.JSONDecodeError:
        data = {"detail": resp.text}

    if resp.is_error:
        return {
            "error": "api_error",
            "status_code": resp.status_code,
            "detail": data.get("detail", data) if isinstance(data, dict) else data,
        }
    return data if isinstance(data, dict) else {"items": data}


def build_mcp_server(http_client: httpx.AsyncClient | None = None) -> MCPServer:
    mcp = MCPServer(
        name="support-ops-mcp",
        instructions=(
            "Support Ops Milestone 1 MCP server. "
            "Requires X-Ticket-Id header on every call and Idempotency-Key header on write tools. "
            "Approval-required tools are refused until Milestone 3."
        ),
    )

    @mcp.tool()
    async def get_order(order_ref: str, ctx: Context) -> dict[str, Any]:
        """Fetch an order by order_number or UUID, scoped to the trusted ticket's customer."""
        ticket_id, err = _require_ticket_id(ctx)
        if err is not None:
            return err
        return await _api_request(
            "GET",
            f"/orders/{order_ref}",
            headers=_api_headers(ticket_id),
            client=http_client,
        )

    @mcp.tool()
    async def search_policy(query: str, ctx: Context) -> dict[str, Any]:
        """Search active support policies by keyword."""
        ticket_id, err = _require_ticket_id(ctx)
        if err is not None:
            return err
        return await _api_request(
            "GET",
            "/policies",
            headers=_api_headers(ticket_id),
            params={"q": query},
            client=http_client,
        )

    @mcp.tool()
    async def get_customer_history(ctx: Context) -> dict[str, Any]:
        """Fetch order and ticket history for the customer of the trusted ticket."""
        ticket_id, err = _require_ticket_id(ctx)
        if err is not None:
            return err
        headers = _api_headers(ticket_id)
        ticket = await _api_request("GET", f"/tickets/{ticket_id}", headers=headers, client=http_client)
        if "error" in ticket:
            return ticket
        customer_id = ticket["customer_id"]
        return await _api_request(
            "GET",
            f"/customers/{customer_id}/history",
            headers=headers,
            client=http_client,
        )

    @mcp.tool()
    async def draft_reply(body: str, ctx: Context) -> dict[str, Any]:
        """Save a draft reply on the trusted ticket. Does not send external email."""
        ticket_id, err = _require_ticket_id(ctx)
        if err is not None:
            return err
        idem_key, err = _require_idempotency_key(ctx)
        if err is not None:
            return err
        return await _api_request(
            "POST",
            f"/tickets/{ticket_id}/draft-reply",
            headers=_api_headers(ticket_id, idem_key),
            json_body={"body": body},
            client=http_client,
        )

    @mcp.tool()
    async def add_internal_note(body: str, ctx: Context) -> dict[str, Any]:
        """Add an internal note to the trusted ticket."""
        ticket_id, err = _require_ticket_id(ctx)
        if err is not None:
            return err
        idem_key, err = _require_idempotency_key(ctx)
        if err is not None:
            return err
        return await _api_request(
            "POST",
            f"/tickets/{ticket_id}/internal-note",
            headers=_api_headers(ticket_id, idem_key),
            json_body={"body": body},
            client=http_client,
        )

    @mcp.tool()
    async def escalate_ticket(
        reason: str,
        ctx: Context,
        priority: Literal["normal", "high", "urgent"] = "high",
    ) -> dict[str, Any]:
        """Escalate the trusted ticket for human review."""
        ticket_id, err = _require_ticket_id(ctx)
        if err is not None:
            return err
        idem_key, err = _require_idempotency_key(ctx)
        if err is not None:
            return err
        return await _api_request(
            "POST",
            f"/tickets/{ticket_id}/escalate",
            headers=_api_headers(ticket_id, idem_key),
            json_body={"reason": reason, "priority": priority},
            client=http_client,
        )

    @mcp.tool()
    async def issue_refund(order_ref: str, amount: str, reason: str, ctx: Context) -> dict[str, Any]:
        """Approval required (disabled in M1). amount must be a decimal string such as '25.00'."""
        refusal = _refuse_approval_required("issue_refund", ctx)
        if refusal["error"] != "approval_execution_disabled":
            return refusal
        _, amt_err = _parse_decimal_amount(amount)
        if amt_err is not None:
            return amt_err
        return refusal

    @mcp.tool()
    async def cancel_order(order_ref: str, reason: str, ctx: Context) -> dict[str, Any]:
        """Approval required (disabled in M1)."""
        return _refuse_approval_required("cancel_order", ctx)

    @mcp.tool()
    async def send_external_email(subject: str, body: str, ctx: Context) -> dict[str, Any]:
        """Approval required (disabled in M1)."""
        return _refuse_approval_required("send_external_email", ctx)

    return mcp


def main() -> None:
    settings = get_settings()
    mcp = build_mcp_server()
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host=settings.mcp_host,
    )
    uvicorn.run(app, host=settings.mcp_host, port=settings.mcp_port)


if __name__ == "__main__":
    main()
