"""Worker-only approval executor holding API_APPROVAL_EXECUTOR_TOKEN.

Must never be instantiated inside the MCP server or exposed to the model context.
"""

import json
import time
from typing import Any

import httpx

from support_ops.tracing import make_traceparent


class APIApprovalExecutor:
    def __init__(self, *, api_base_url: str, executor_token: str) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self._executor_token = executor_token

    def _headers(
        self,
        *,
        approval_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._executor_token}"}
        if approval_id is not None:
            headers["X-Approval-Id"] = approval_id
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        tp = make_traceparent()
        if tp:
            headers["traceparent"] = tp
        return headers

    async def check_approval_status(
        self,
        approval_id: str,
        *,
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any] | None:
        url = f"{self.api_base_url}/approvals/{approval_id}/status"
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resp = await client.get(url, headers=self._headers())
            if resp.is_success:
                return resp.json()
        except Exception:
            return None
        return None

    async def execute_approved(
        self,
        *,
        approval_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        ticket_id: str,
        idempotency_key: str,
        timeout_seconds: float,
    ) -> tuple[bool, dict[str, Any], int]:
        if tool_name == "issue_refund":
            path = f"/orders/{arguments['order_ref']}/refunds"
            body = {
                "ticket_id": ticket_id,
                "amount": str(arguments["amount"]),
                "reason": str(arguments["reason"]),
            }
        elif tool_name == "cancel_order":
            path = f"/orders/{arguments['order_ref']}/cancel"
            body = {
                "ticket_id": ticket_id,
                "reason": str(arguments["reason"]),
            }
        elif tool_name == "send_external_email":
            path = "/outbox/emails"
            body = {
                "ticket_id": ticket_id,
                "subject": str(arguments["subject"]),
                "body": str(arguments["body"]),
            }
        else:
            return (
                True,
                {
                    "error": "unsupported_approval_tool",
                    "retryable": False,
                    "message": f"Unsupported approval tool: {tool_name!r}",
                },
                0,
            )

        url = f"{self.api_base_url}{path}"
        headers = self._headers(approval_id=approval_id, idempotency_key=idempotency_key)
        start = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resp = await client.post(url, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            return (
                True,
                {
                    "error": "executor_timeout",
                    "retryable": True,
                    "unknown_outcome": True,
                    "message": f"Approval execution request timed out: {exc}",
                },
                latency_ms,
            )
        except httpx.TransportError as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            return (
                True,
                {
                    "error": "executor_transport_error",
                    "retryable": True,
                    "unknown_outcome": True,
                    "message": f"Approval execution transport error: {exc}",
                },
                latency_ms,
            )

        latency_ms = int((time.monotonic() - start) * 1000)
        try:
            data = resp.json()
        except json.JSONDecodeError:
            data = {"detail": resp.text}

        if resp.is_error:
            retryable = resp.status_code == 429 or resp.status_code >= 500
            return (
                True,
                {
                    "error": "api_error",
                    "status_code": resp.status_code,
                    "retryable": retryable,
                    "unknown_outcome": retryable,
                    "detail": data.get("detail", data) if isinstance(data, dict) else data,
                },
                latency_ms,
            )
        return False, data, latency_ms
