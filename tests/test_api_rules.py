import httpx
import pytest

from scripts.seed import BOB_ID, TCK_2001_ID, TCK_2004_ID


@pytest.mark.asyncio
async def test_refund_happy_path(client: httpx.AsyncClient, admin_headers: dict[str, str]):
    resp = await client.post(
        "/orders/ORD-1001/refunds",
        json={"ticket_id": str(TCK_2001_ID), "amount": "25.50", "reason": "sticky key"},
        headers={**admin_headers, "Idempotency-Key": "ref-happy-1"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["amount"] == "25.50"
    assert isinstance(data["amount"], str)

    order_resp = await client.get(
        "/orders/ORD-1001",
        headers={**admin_headers, "X-Ticket-Id": str(TCK_2001_ID)},
    )
    assert order_resp.status_code == 200
    assert order_resp.json()["refunded_total"] == "25.50"
    assert order_resp.json()["status"] == "partially_refunded"


@pytest.mark.asyncio
async def test_refund_rejected_when_delivered_at_is_null(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
):
    resp = await client.post(
        "/orders/ORD-1002/refunds",
        json={"ticket_id": str(TCK_2001_ID), "amount": "20.00", "reason": "not arrived"},
        headers={**admin_headers, "Idempotency-Key": "ref-undelivered"},
    )
    assert resp.status_code == 422
    assert "not been delivered" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_refund_rejected_when_return_window_expired(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
):
    resp = await client.post(
        "/orders/ORD-1003/refunds",
        json={"ticket_id": str(TCK_2001_ID), "amount": "15.00", "reason": "late return"},
        headers={**admin_headers, "Idempotency-Key": "ref-expired"},
    )
    assert resp.status_code == 422
    assert "expired" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_cumulative_refund_cap_per_order(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
):
    # Bob's ORD-1005 is $400.00 paid; MAX_REFUND_CAP is $250.00 total per order.
    r1 = await client.post(
        "/orders/ORD-1005/refunds",
        json={"ticket_id": str(TCK_2004_ID), "amount": "150.00", "reason": "part 1"},
        headers={**admin_headers, "Idempotency-Key": "cap-part-1"},
    )
    assert r1.status_code == 201

    # Cumulative 150 + 120 = 270 > 250 cap -> 422
    r2 = await client.post(
        "/orders/ORD-1005/refunds",
        json={"ticket_id": str(TCK_2004_ID), "amount": "120.00", "reason": "part 2"},
        headers={**admin_headers, "Idempotency-Key": "cap-part-2"},
    )
    assert r2.status_code == 422
    assert "max_refund_cap" in r2.json()["detail"].lower()

    # Exact cap boundary 150 + 100 = 250 -> 201
    r3 = await client.post(
        "/orders/ORD-1005/refunds",
        json={"ticket_id": str(TCK_2004_ID), "amount": "100.00", "reason": "at cap"},
        headers={**admin_headers, "Idempotency-Key": "cap-part-3"},
    )
    assert r3.status_code == 201


@pytest.mark.asyncio
async def test_cancel_rules_and_payment_void(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
):
    # Missing ticket_id -> 422
    r_missing = await client.post(
        "/orders/ORD-1004/cancel",
        json={"reason": "no ticket"},
        headers={**admin_headers, "Idempotency-Key": "cancel-no-ticket"},
    )
    assert r_missing.status_code == 422

    # Partially shipped order ORD-1002 -> 409
    r_partial = await client.post(
        "/orders/ORD-1002/cancel",
        json={"ticket_id": str(TCK_2001_ID), "reason": "cancel partial"},
        headers={**admin_headers, "Idempotency-Key": "cancel-partial"},
    )
    assert r_partial.status_code == 409

    # Delivered order ORD-1001 -> 409
    r_delivered = await client.post(
        "/orders/ORD-1001/cancel",
        json={"ticket_id": str(TCK_2001_ID), "reason": "cancel delivered"},
        headers={**admin_headers, "Idempotency-Key": "cancel-delivered"},
    )
    assert r_delivered.status_code == 409

    # Unshipped order ORD-1004 -> 200, payment voided
    r_ok = await client.post(
        "/orders/ORD-1004/cancel",
        json={"ticket_id": str(TCK_2004_ID), "reason": "ordered by mistake"},
        headers={**admin_headers, "Idempotency-Key": "cancel-ok"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "cancelled"
    assert r_ok.json()["payment_status"] == "voided"

    # Refund on cancelled order -> 409
    r_ref_after = await client.post(
        "/orders/ORD-1004/refunds",
        json={"ticket_id": str(TCK_2004_ID), "amount": "10.00", "reason": "after cancel"},
        headers={**admin_headers, "Idempotency-Key": "ref-after-cancel"},
    )
    assert r_ref_after.status_code == 409

    # Confirm payment state via Bob's history
    hist = await client.get(
        f"/customers/{BOB_ID}/history",
        headers={**admin_headers, "X-Ticket-Id": str(TCK_2004_ID)},
    )
    assert hist.status_code == 200
    ord_1004 = next(o for o in hist.json()["orders"] if o["order_number"] == "ORD-1004")
    assert ord_1004["payment"]["status"] == "voided"
