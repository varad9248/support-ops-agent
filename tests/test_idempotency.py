import httpx
import pytest
from sqlalchemy import func, select

from scripts.seed import ORD_1005_ID, TCK_2001_ID
from support_ops.db import get_sessionmaker
from support_ops.models import Refund, Ticket


@pytest.mark.asyncio
async def test_missing_idempotency_key_returns_400(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
):
    resp = await client.post(
        "/orders/ORD-1001/refunds",
        json={"ticket_id": str(TCK_2001_ID), "amount": "10.00", "reason": "no key"},
        headers=admin_headers,
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_idempotency_replay_and_mismatch(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
):
    headers = {**admin_headers, "Idempotency-Key": "idem-key-123"}
    payload = {"ticket_id": str(TCK_2001_ID), "amount": "20.00", "reason": "duplicate test"}

    first = await client.post("/orders/ORD-1001/refunds", json=payload, headers=headers)
    assert first.status_code == 201
    assert first.headers.get("X-Idempotency-Replay") is None

    replay = await client.post("/orders/ORD-1001/refunds", json=payload, headers=headers)
    assert replay.status_code == 201
    assert replay.headers.get("X-Idempotency-Replay") == "true"
    assert replay.json() == first.json()

    mismatch = await client.post(
        "/orders/ORD-1001/refunds",
        json={"ticket_id": str(TCK_2001_ID), "amount": "30.00", "reason": "different"},
        headers=headers,
    )
    assert mismatch.status_code == 409

    with get_sessionmaker()() as db:
        count = db.execute(select(func.count(Refund.id))).scalar_one()
        assert count == 1


@pytest.mark.asyncio
async def test_idempotency_retry_after_403_409_422_makes_no_business_change(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
):
    # 403: POST /tickets linking Bob's order to Alice's ticket
    h_403 = {**admin_headers, "Idempotency-Key": "err-replay-403"}
    p_403 = {
        "sender_email": "alice@example.com",
        "subject": "Bad link",
        "body": "Trying Bob's order",
        "order_id": str(ORD_1005_ID),
    }
    first_403 = await client.post("/tickets", json=p_403, headers=h_403)
    assert first_403.status_code == 403
    replay_403 = await client.post("/tickets", json=p_403, headers=h_403)
    assert replay_403.status_code == 403
    assert replay_403.headers.get("X-Idempotency-Replay") == "true"
    assert replay_403.json() == first_403.json()

    # 409: POST /orders/ORD-1002/cancel (partially shipped)
    h_409 = {**admin_headers, "Idempotency-Key": "err-replay-409"}
    p_409 = {"ticket_id": str(TCK_2001_ID), "reason": "cancel shipped"}
    first_409 = await client.post("/orders/ORD-1002/cancel", json=p_409, headers=h_409)
    assert first_409.status_code == 409
    replay_409 = await client.post("/orders/ORD-1002/cancel", json=p_409, headers=h_409)
    assert replay_409.status_code == 409
    assert replay_409.headers.get("X-Idempotency-Replay") == "true"
    assert replay_409.json() == first_409.json()

    # 422: POST /orders/ORD-1003/refunds (expired return window)
    h_422 = {**admin_headers, "Idempotency-Key": "err-replay-422"}
    p_422 = {"ticket_id": str(TCK_2001_ID), "amount": "15.00", "reason": "expired"}
    first_422 = await client.post("/orders/ORD-1003/refunds", json=p_422, headers=h_422)
    assert first_422.status_code == 422
    replay_422 = await client.post("/orders/ORD-1003/refunds", json=p_422, headers=h_422)
    assert replay_422.status_code == 422
    assert replay_422.headers.get("X-Idempotency-Replay") == "true"
    assert replay_422.json() == first_422.json()

    # Verify zero business changes occurred from any of the failed calls
    with get_sessionmaker()() as db:
        assert db.execute(select(func.count(Refund.id))).scalar_one() == 0
        # Seeded tickets only (TCK-2001..TCK-2004 = 4)
        assert db.execute(select(func.count(Ticket.id))).scalar_one() == 4
