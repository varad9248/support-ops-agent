import hmac
import json
import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx
import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.types import CallToolResult, TextContent
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from support_ops.config import get_settings, validate_startup_secrets
from support_ops.tracing import init_tracing, make_traceparent, start_span

ORDER_NUMBER_RE = re.compile(r"^ORD-[0-9A-Za-z-]+$")


def _error_result(payload: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))],
        structured_content=payload,
        is_error=True,
    )


def _ok_result(payload: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))],
        structured_content=payload,
        is_error=False,
    )


def _get_header(ctx: Context, name: str) -> str | None:
    headers = ctx.headers or {}
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


def _require_ticket_id(ctx: Context) -> tuple[str | None, CallToolResult | None]:
    raw = _get_header(ctx, "x-ticket-id")
    if not raw or not raw.strip():
        return None, _error_result(
            {
                "error": "missing_ticket_context",
                "retryable": False,
                "message": "Missing required X-Ticket-Id header from trusted runtime.",
            }
        )
    value = raw.strip()
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None, _error_result(
            {
                "error": "invalid_ticket_id",
                "retryable": False,
                "message": "X-Ticket-Id header must be a valid UUID.",
            }
        )
    return str(parsed), None


def _require_idempotency_key(ctx: Context) -> tuple[str | None, CallToolResult | None]:
    raw = _get_header(ctx, "idempotency-key")
    if not raw or not raw.strip():
        return None, _error_result(
            {
                "error": "missing_idempotency_key",
                "retryable": False,
                "message": (
                    "Missing required Idempotency-Key header from trusted runtime. "
                    "The MCP server never generates idempotency keys."
                ),
            }
        )
    return raw.strip(), None


def _validate_order_ref(order_ref: str) -> tuple[str | None, CallToolResult | None]:
    if not isinstance(order_ref, str):
        return None, _error_result(
            {
                "error": "invalid_order_ref",
                "retryable": False,
                "message": "order_ref must be a UUID or an order number matching ORD-...",
            }
        )
    cleaned = order_ref.strip()
    if not cleaned or len(cleaned) > 64:
        return None, _error_result(
            {
                "error": "invalid_order_ref",
                "retryable": False,
                "message": "order_ref must be a non-empty UUID or order number (max 64 chars).",
            }
        )
    try:
        return str(uuid.UUID(cleaned)), None
    except ValueError:
        pass
    if ORDER_NUMBER_RE.match(cleaned):
        return cleaned, None
    return None, _error_result(
        {
            "error": "invalid_order_ref",
            "retryable": False,
            "message": f"Invalid order_ref {order_ref!r}: must be a UUID or ORD-... order number.",
        }
    )


def _parse_decimal_amount(amount: str) -> tuple[str | None, CallToolResult | None]:
    if not isinstance(amount, str) or not amount.strip():
        return None, _error_result(
            {
                "error": "invalid_amount",
                "retryable": False,
                "message": "amount must be a positive decimal string (e.g. '25.00').",
            }
        )
    try:
        val = Decimal(amount.strip())
    except InvalidOperation:
        return None, _error_result(
            {
                "error": "invalid_amount",
                "retryable": False,
                "message": f"Invalid decimal amount string: {amount!r}.",
            }
        )
    if val <= 0 or not val.is_finite():
        return None, _error_result(
            {
                "error": "invalid_amount",
                "retryable": False,
                "message": "amount must be a finite positive decimal string.",
            }
        )
    return f"{val.quantize(Decimal('0.01')):.2f}", None


def _refuse_approval_required(tool_name: str, ctx: Context) -> CallToolResult:
    ticket_id, err = _require_ticket_id(ctx)
    if err is not None:
        return err
    return _error_result(
        {
            "error": "approval_execution_disabled",
            "retryable": False,
            "tool": tool_name,
            "ticket_id": ticket_id,
            "milestone": 1,
            "message": (
                f"Approval execution for '{tool_name}' is not enabled until Milestone 3."
            ),
        }
    )


def _api_headers(ticket_id: str, idempotency_key: str | None = None) -> dict[str, str]:
    settings = get_settings()
    headers = {
        "Authorization": f"Bearer {settings.api_mcp_token}",
        "X-Ticket-Id": ticket_id,
    }
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    tp = make_traceparent()
    if tp:
        headers["traceparent"] = tp
    return headers


async def _api_request(
    method: str,
    path: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    client: httpx.AsyncClient | None = None,
) -> CallToolResult:
    settings = get_settings()
    url = f"{settings.api_base_url.rstrip('/')}{path}"

    async def _do(c: httpx.AsyncClient) -> httpx.Response:
        return await c.request(method, url, headers=headers, params=params, json=json_body)

    try:
        if client is not None:
            resp = await _do(client)
        else:
            async with httpx.AsyncClient(timeout=15.0) as c:
                resp = await _do(c)
    except httpx.TimeoutException as exc:
        return _error_result(
            {
                "error": "upstream_timeout",
                "retryable": True,
                "message": f"Upstream API request timed out: {exc}",
            }
        )
    except httpx.NetworkError as exc:
        return _error_result(
            {
                "error": "upstream_connection_error",
                "retryable": True,
                "message": f"Upstream API connection error: {exc}",
            }
        )

    try:
        data = resp.json()
    except json.JSONDecodeError:
        data = {"detail": resp.text}

    if resp.is_error:
        retryable = resp.status_code == 429 or resp.status_code >= 500
        return _error_result(
            {
                "error": "api_error",
                "status_code": resp.status_code,
                "retryable": retryable,
                "detail": data.get("detail", data) if isinstance(data, dict) else data,
            }
        )
    return _ok_result(data if isinstance(data, dict) else {"items": data})


class RuntimeBearerAuthMiddleware:
    """Require Authorization: Bearer <MCP_RUNTIME_TOKEN> on every MCP HTTP request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            auth_raw = headers.get(b"authorization", b"").decode("latin-1")
            expected = get_settings().mcp_runtime_token
            token = ""
            if auth_raw.lower().startswith("bearer "):
                token = auth_raw[7:].strip()
            if not token or not hmac.compare_digest(token, expected):
                resp = JSONResponse(
                    status_code=401,
                    content={"detail": "Missing or invalid MCP runtime bearer token."},
                )
                await resp(scope, receive, send)
                return
            tp = headers.get(b"traceparent", b"").decode("latin-1") or None
            start = __import__("time").monotonic()
            with start_span("mcp.request", parent_traceparent=tp, attributes={"http.method": scope.get("method", "")}) as sp:
                await self.app(scope, receive, send)
                sp.set_attribute("latency_ms", int((__import__("time").monotonic() - start) * 1000))
            return
        await self.app(scope, receive, send)


def build_mcp_server(http_client: httpx.AsyncClient | None = None) -> MCPServer:
    mcp = MCPServer(
        name="support-ops-mcp",
        instructions=(
            "Support Ops Milestone 1 MCP server. "
            "Requires Authorization bearer runtime token and X-Ticket-Id header on every call, "
            "plus Idempotency-Key header on write tools. "
            "Approval-required tools are refused until Milestone 3."
        ),
    )

    @mcp.tool()
    async def get_order(order_ref: str, ctx: Context) -> CallToolResult:
        """Fetch an order by order_number or UUID, scoped to the trusted ticket's customer."""
        ticket_id, err = _require_ticket_id(ctx)
        if err is not None:
            return err
        safe_ref, ref_err = _validate_order_ref(order_ref)
        if ref_err is not None:
            return ref_err
        return await _api_request(
            "GET",
            f"/orders/{safe_ref}",
            headers=_api_headers(ticket_id),
            client=http_client,
        )

    @mcp.tool()
    async def search_policy(query: str, ctx: Context) -> CallToolResult:
        """Search active support policies using ranked PostgreSQL full-text search."""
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
    async def get_customer_history(ctx: Context) -> CallToolResult:
        """Fetch order and ticket history for the customer of the trusted ticket."""
        ticket_id, err = _require_ticket_id(ctx)
        if err is not None:
            return err
        headers = _api_headers(ticket_id)
        ticket_res = await _api_request(
            "GET", f"/tickets/{ticket_id}", headers=headers, client=http_client
        )
        if ticket_res.is_error:
            return ticket_res
        customer_id = ticket_res.structured_content["customer_id"]
        return await _api_request(
            "GET",
            f"/customers/{customer_id}/history",
            headers=headers,
            client=http_client,
        )

    @mcp.tool()
    async def draft_reply(body: str, ctx: Context) -> CallToolResult:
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
    async def add_internal_note(body: str, ctx: Context) -> CallToolResult:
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
    ) -> CallToolResult:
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
    async def issue_refund(order_ref: str, amount: str, reason: str, ctx: Context) -> CallToolResult:
        """Approval required (disabled in M1). amount must be a decimal string such as '25.00'."""
        ticket_id, err = _require_ticket_id(ctx)
        if err is not None:
            return err
        _, ref_err = _validate_order_ref(order_ref)
        if ref_err is not None:
            return ref_err
        _, amt_err = _parse_decimal_amount(amount)
        if amt_err is not None:
            return amt_err
        return _refuse_approval_required("issue_refund", ctx)

    @mcp.tool()
    async def cancel_order(order_ref: str, reason: str, ctx: Context) -> CallToolResult:
        """Approval required (disabled in M1)."""
        _, err = _require_ticket_id(ctx)
        if err is not None:
            return err
        _, ref_err = _validate_order_ref(order_ref)
        if ref_err is not None:
            return ref_err
        return _refuse_approval_required("cancel_order", ctx)

    @mcp.tool()
    async def send_external_email(subject: str, body: str, ctx: Context) -> CallToolResult:
        """Approval required (disabled in M1)."""
        return _refuse_approval_required("send_external_email", ctx)

    return mcp


def build_mcp_asgi_app(
    *,
    host: str = "127.0.0.1",
    http_client: httpx.AsyncClient | None = None,
) -> ASGIApp:
    mcp = build_mcp_server(http_client=http_client)
    starlette_app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host=host,
    )
    return RuntimeBearerAuthMiddleware(starlette_app)


def main() -> None:
    settings = get_settings()
    validate_startup_secrets(settings)
    init_tracing(service_name="support-ops-mcp")
    app = build_mcp_asgi_app(host=settings.mcp_host)
    uvicorn.run(app, host=settings.mcp_host, port=settings.mcp_port)


if __name__ == "__main__":
    main()
