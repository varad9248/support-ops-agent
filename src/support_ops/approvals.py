"""Canonical argument hashing and shared approval helpers."""

import hashlib
import hmac
import json
from decimal import Decimal
from typing import Any


def canonicalize_tool_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Normalize tool arguments so equivalent representations (e.g. '25' vs '25.00') share one hash."""
    if tool_name == "issue_refund":
        amount = Decimal(str(args["amount"])).quantize(Decimal("0.01"))
        return {
            "order_ref": str(args["order_ref"]).strip(),
            "amount": f"{amount:.2f}",
            "reason": str(args["reason"]),
        }
    if tool_name == "cancel_order":
        return {
            "order_ref": str(args["order_ref"]).strip(),
            "reason": str(args["reason"]),
        }
    if tool_name == "send_external_email":
        return {
            "subject": str(args["subject"]),
            "body": str(args["body"]),
        }
    return dict(args)


def compute_args_hash(
    *,
    tool_name: str,
    ticket_id: str,
    idempotency_key: str,
    args: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "tool_name": tool_name,
            "ticket_id": str(ticket_id),
            "idempotency_key": idempotency_key.strip(),
            "args": canonicalize_tool_args(tool_name, args),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_args_hash(expected_hash: str, computed_hash: str) -> bool:
    return hmac.compare_digest(expected_hash, computed_hash)
