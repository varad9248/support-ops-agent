"""Canonical argument hashing, strict validation, and shared approval helpers."""

import hashlib
import hmac
import json
import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

ORDER_NUMBER_RE = re.compile(r"^ORD-[0-9A-Za-z-]+$")
MONEY_RE = re.compile(r"^\d+(\.\d{1,2})?$")


def _validate_order_ref_str(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return "order_ref must be a string."
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64:
        return "order_ref must be a non-empty UUID or ORD-... order number."
    try:
        uuid.UUID(cleaned)
        return None
    except ValueError:
        pass
    if ORDER_NUMBER_RE.match(cleaned):
        return None
    return f"Invalid order_ref {raw!r}: must be a UUID or ORD-... order number."


def validate_approval_tool_args(tool_name: str, args: Any) -> str | None:
    """Validate arguments for approval-required tools BEFORE creating an ApprovalRequest."""
    if not isinstance(args, dict):
        return "Tool arguments must be a JSON object."

    if tool_name == "issue_refund":
        ref_err = _validate_order_ref_str(args.get("order_ref"))
        if ref_err is not None:
            return ref_err
        raw_amount = args.get("amount")
        if not isinstance(raw_amount, str):
            return "amount must be a decimal string (e.g. '25.00')."
        cleaned_amt = raw_amount.strip()
        if not MONEY_RE.match(cleaned_amt):
            return f"Invalid amount {raw_amount!r}: must be a positive decimal with at most 2 decimal places (no currency symbols)."
        try:
            val = Decimal(cleaned_amt)
        except InvalidOperation:
            return f"Invalid decimal amount: {raw_amount!r}."
        if val <= 0 or not val.is_finite():
            return "amount must be greater than zero."
        reason = args.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return "reason must be a non-empty string."
        return None

    if tool_name == "cancel_order":
        ref_err = _validate_order_ref_str(args.get("order_ref"))
        if ref_err is not None:
            return ref_err
        reason = args.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return "reason must be a non-empty string."
        return None

    if tool_name == "send_external_email":
        subject = args.get("subject")
        if not isinstance(subject, str) or not subject.strip():
            return "subject must be a non-empty string."
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            return "body must be a non-empty string."
        return None

    return None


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
