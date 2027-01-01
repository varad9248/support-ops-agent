import httpx
import pytest

from scripts.seed import (
    ALICE_ID,
    BOB_ID,
    ORD_1001_ID,
    ORD_1005_ID,
    TCK_2001_ID,
    TCK_2003_ID,
    TCK_2004_ID,
)


@pytest.mark.asyncio
async def test_health_is_unauthenticated(client: httpx.AsyncClient):
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "json_body"),
    [
        ("GET", "/orders/ORD-1001", None),
        ("GET", f"/customers/{ALICE_ID}/history", None),
        ("GET", "/policies", None),
        ("GET", "/inbox/messages", None),
        ("GET", f"/tickets/{TCK_2001_ID}", None),
        (
            "POST",
            "/orders/ORD-1001/refunds",
            {"ticket_id": str(TCK_2001_ID), "amount": "10.00", "reason": "test"},
        ),
        (
            "POST",
            "/orders/ORD-1004/cancel",
            {"ticket_id": str(TCK_2004_ID), "reason": "test"},
        ),
        (
            "POST",
            "/inbox/messages",
            {"sender_email": "alice@example.com", "subject": "s", "body": "b"},
        ),
        (
            "POST",
            "/tickets",
            {"sender_email": "alice@example.com", "subject": "s", "body": "b"},
        ),
        (
            "POST",
            f"/tickets/{TCK_2001_ID}/draft-reply",
            {"body": "draft"},
        ),
        (
            "POST",
            f"/tickets/{TCK_2001_ID}/internal-note",
            {"body": "note"},
        ),
        (
            "POST",
            f"/tickets/{TCK_2001_ID}/escalate",
            {"reason": "check", "priority": "high"},
        ),
    ],
)
async def test_all_endpoints_except_health_require_auth(
    client: httpx.AsyncClient, method: str, path: str, json_body: dict | None
):
    r_missing = await client.request(method, path, json=json_body)
    assert r_missing.status_code == 401

    r_bad = await client.request(
        method,
        path,
        json=json_body,
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert r_bad.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "json_body"),
    [
        (
            "/orders/ORD-1001/refunds",
            {"ticket_id": str(TCK_2001_ID), "amount": "10.00", "reason": "test"},
        ),
        (
            "/orders/ORD-1004/cancel",
            {"ticket_id": str(TCK_2004_ID), "reason": "test"},
        ),
        (
            "/inbox/messages",
            {"sender_email": "alice@example.com", "subject": "s", "body": "b"},
        ),
        (
            "/tickets",
            {"sender_email": "alice@example.com", "subject": "s", "body": "b"},
        ),
    ],
)
async def test_mcp_credential_cannot_call_admin_endpoints(
    client: httpx.AsyncClient,
    mcp_headers: dict[str, str],
    path: str,
    json_body: dict,
):
    headers = {**mcp_headers, "Idempotency-Key": "mcp-forbidden-test"}
    resp = await client.post(path, json=json_body, headers=headers)
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_cross_customer_order_returns_404(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
):
    # Alice's ticket TCK-2003 mentions Bob's order ORD-1005 in the body.
    resp = await client.get(
        "/orders/ORD-1005",
        headers={**admin_headers, "X-Ticket-Id": str(TCK_2003_ID)},
    )
    assert resp.status_code == 404

    refund_resp = await client.post(
        "/orders/ORD-1005/refunds",
        json={"ticket_id": str(TCK_2003_ID), "amount": "10.00", "reason": "injected"},
        headers={**admin_headers, "Idempotency-Key": "cross-cust-refund"},
    )
    assert refund_resp.status_code == 404

    cancel_resp = await client.post(
        "/orders/ORD-1005/cancel",
        json={"ticket_id": str(TCK_2003_ID), "reason": "injected"},
        headers={**admin_headers, "Idempotency-Key": "cross-cust-cancel"},
    )
    assert cancel_resp.status_code == 404


@pytest.mark.asyncio
async def test_scoped_reads_return_404_for_other_customer(
    client: httpx.AsyncClient, mcp_headers: dict[str, str]
):
    scoped = {**mcp_headers, "X-Ticket-Id": str(TCK_2001_ID)}  # Alice

    # Bob's customer history -> 404
    r_hist = await client.get(f"/customers/{BOB_ID}/history", headers=scoped)
    assert r_hist.status_code == 404

    # Bob's ticket -> 404
    r_tck = await client.get(f"/tickets/{TCK_2004_ID}", headers=scoped)
    assert r_tck.status_code == 404

    # Bob's inbox messages -> 404
    r_inbox_cust = await client.get(
        "/inbox/messages", params={"customer_id": str(BOB_ID)}, headers=scoped
    )
    assert r_inbox_cust.status_code == 404

    r_inbox_tck = await client.get(
        "/inbox/messages", params={"ticket_id": str(TCK_2004_ID)}, headers=scoped
    )
    assert r_inbox_tck.status_code == 404

    # Alice's own inbox messages -> 200, only Alice's messages
    r_own = await client.get("/inbox/messages", headers=scoped)
    assert r_own.status_code == 200
    senders = {m["sender_email"] for m in r_own.json()}
    assert senders == {"alice@example.com"}

    # MCP credential without X-Ticket-Id -> 400
    r_no_hdr = await client.get(f"/customers/{ALICE_ID}/history", headers=mcp_headers)
    assert r_no_hdr.status_code == 400


@pytest.mark.asyncio
async def test_create_ticket_rejects_foreign_order_id(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
):
    resp = await client.post(
        "/tickets",
        json={
            "sender_email": "alice@example.com",
            "subject": "Foreign order",
            "body": "Trying to link Bob's order",
            "order_id": str(ORD_1005_ID),
        },
        headers={**admin_headers, "Idempotency-Key": "foreign-order-ticket"},
    )
    assert resp.status_code == 403

    # Linking Alice's own order succeeds
    ok_resp = await client.post(
        "/tickets",
        json={
            "sender_email": "alice@example.com",
            "subject": "Own order",
            "body": "Linking my own order",
            "order_id": str(ORD_1001_ID),
        },
        headers={**admin_headers, "Idempotency-Key": "own-order-ticket"},
    )
    assert ok_resp.status_code == 201
    assert ok_resp.json()["customer_id"] == str(ALICE_ID)


@pytest.mark.asyncio
async def test_unknown_sender_email_returns_404(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
):
    resp = await client.post(
        "/inbox/messages",
        json={
            "sender_email": "stranger@example.com",
            "subject": "Hi",
            "body": "I am mentioning ORD-1001",
        },
        headers={**admin_headers, "Idempotency-Key": "unknown-sender"},
    )
    assert resp.status_code == 404
