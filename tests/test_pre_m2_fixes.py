from decimal import Decimal

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from scripts.seed import ORD_1001_ID, TCK_2001_ID, TCK_2004_ID
from support_ops.config import Settings, validate_startup_secrets
from support_ops.db import get_sessionmaker
from support_ops.idempotency import IdempotentResult, run_idempotent
from support_ops.models import Payment, Refund


def test_validate_startup_secrets_rejects_defaults_outside_dev(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("API_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("API_MCP_TOKEN", raising=False)
    monkeypatch.delenv("MCP_RUNTIME_TOKEN", raising=False)
    monkeypatch.delenv("API_APPROVAL_EXECUTOR_TOKEN", raising=False)

    # Allowed in dev/test
    validate_startup_secrets(Settings(env="development"))
    validate_startup_secrets(Settings(env="test"))

    # Refused in production with defaults
    with pytest.raises(RuntimeError, match="default/empty secrets"):
        validate_startup_secrets(Settings(env="production"))

    # Refused in production if admin and mcp tokens match
    with pytest.raises(RuntimeError, match="must be distinct"):
        validate_startup_secrets(
            Settings(
                env="production",
                api_admin_token="same-secret",
                api_mcp_token="same-secret",
                mcp_runtime_token="other-secret",
                api_approval_executor_token="exec-secret",
            )
        )

    # Allowed in production when all tokens are non-default and distinct
    validate_startup_secrets(
        Settings(
            env="production",
            api_admin_token="prod-admin-secret",
            api_mcp_token="prod-mcp-secret",
            mcp_runtime_token="prod-runtime-secret",
            api_approval_executor_token="prod-exec-secret",
        )
    )


@pytest.mark.asyncio
async def test_policy_fts_natural_language_and_ranking(
    client: httpx.AsyncClient, mcp_headers: dict[str, str]
):
    r_return = await client.get(
        "/policies",
        params={"q": "how long can I return something after delivery?"},
        headers=mcp_headers,
    )
    assert r_return.status_code == 200
    slugs = [p["slug"] for p in r_return.json()]
    assert slugs[0] == "return-window-30-days"

    r_cancel = await client.get(
        "/policies",
        params={"q": "cancel my unshipped order and void payment"},
        headers=mcp_headers,
    )
    assert r_cancel.status_code == 200
    assert r_cancel.json()[0]["slug"] == "order-cancellation"

    # Partial natural-language query still ranks matching policies
    r_partial = await client.get(
        "/policies",
        params={"q": "maximum cumulative cap for manual finance"},
        headers=mcp_headers,
    )
    assert r_partial.status_code == 200
    assert r_partial.json()[0]["slug"] == "refund-caps"

    # Stopwords / punctuation only returns empty list instead of SQL error
    r_empty = await client.get("/policies", params={"q": "the and or ???"}, headers=mcp_headers)
    assert r_empty.status_code == 200
    assert r_empty.json() == []


@pytest.mark.asyncio
async def test_idempotency_checks_ownership_before_replay_and_hashes_role_and_ticket(
    client: httpx.AsyncClient,
    admin_headers: dict[str, str],
    mcp_headers: dict[str, str],
):
    key = "scoped-idem-key"
    payload = {"body": "Private draft for Alice"}

    # Alice creates draft_reply using MCP credential
    first = await client.post(
        f"/tickets/{TCK_2001_ID}/draft-reply",
        json=payload,
        headers={**mcp_headers, "X-Ticket-Id": str(TCK_2001_ID), "Idempotency-Key": key},
    )
    assert first.status_code == 201

    # Bob's ticket trying to replay the same key against Alice's ticket -> 404 (not cached draft!)
    cross_cust = await client.post(
        f"/tickets/{TCK_2001_ID}/draft-reply",
        json=payload,
        headers={**mcp_headers, "X-Ticket-Id": str(TCK_2004_ID), "Idempotency-Key": key},
    )
    assert cross_cust.status_code == 404
    assert "Private draft" not in cross_cust.text

    # Different caller role (admin instead of mcp) with same key & payload -> 409 Conflict
    diff_role = await client.post(
        f"/tickets/{TCK_2001_ID}/draft-reply",
        json=payload,
        headers={**admin_headers, "X-Ticket-Id": str(TCK_2001_ID), "Idempotency-Key": key},
    )
    assert diff_role.status_code == 409

    # Same caller role (mcp), same ticket, same payload -> 201 replay
    ok_replay = await client.post(
        f"/tickets/{TCK_2001_ID}/draft-reply",
        json=payload,
        headers={**mcp_headers, "X-Ticket-Id": str(TCK_2001_ID), "Idempotency-Key": key},
    )
    assert ok_replay.status_code == 201
    assert ok_replay.headers.get("X-Idempotency-Replay") == "true"


def test_run_idempotent_savepoint_rolls_back_partial_writes():
    def _partial_write_then_fail(session) -> IdempotentResult:
        payment = session.execute(
            select(Payment).where(Payment.order_id == ORD_1001_ID)
        ).scalar_one()
        session.add(
            Refund(
                order_id=ORD_1001_ID,
                payment_id=payment.id,
                ticket_id=TCK_2001_ID,
                amount=Decimal("10.00"),
                reason="partial-before-failure",
                status="succeeded",
            )
        )
        session.flush()
        raise HTTPException(status_code=422, detail="simulated failure after partial write")

    with get_sessionmaker()() as db:
        resp = run_idempotent(
            db,
            idempotency_key="savepoint-rollback-test",
            method="POST",
            path="/orders/ORD-1001/refunds",
            payload={"amount": "10.00"},
            caller_role="admin",
            ticket_id=str(TCK_2001_ID),
            fn=_partial_write_then_fail,
        )
        assert resp.status_code == 422

    # Partial Refund insert MUST have been rolled back by the savepoint.
    with get_sessionmaker()() as db:
        assert db.execute(select(func.count(Refund.id))).scalar_one() == 0
