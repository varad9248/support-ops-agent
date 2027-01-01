import asyncio
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import func, select

from scripts.seed import ORD_1001_ID, ORD_1005_ID, TCK_2001_ID, TCK_2004_ID
from support_ops.api.main import app
from support_ops.db import get_sessionmaker
from support_ops.models import Refund


@pytest.mark.asyncio
async def test_concurrent_refunds_never_exceed_amount_paid(admin_headers: dict[str, str]):
    """5 concurrent $50 refunds on a $120 order: exactly 2 succeed ($100), 3 fail with 409."""
    transport = httpx.ASGITransport(app=app)

    async def _attempt(idx: int) -> httpx.Response:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            return await ac.post(
                "/orders/ORD-1001/refunds",
                json={
                    "ticket_id": str(TCK_2001_ID),
                    "amount": "50.00",
                    "reason": f"concurrent-{idx}",
                },
                headers={**admin_headers, "Idempotency-Key": f"concurrent-refund-{idx}"},
            )

    responses = await asyncio.gather(*[_attempt(i) for i in range(5)])
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [201, 201, 409, 409, 409]

    with get_sessionmaker()() as db:
        total = db.execute(
            select(func.coalesce(func.sum(Refund.amount), Decimal("0.00"))).where(
                Refund.order_id == ORD_1001_ID
            )
        ).scalar_one()
        assert total == Decimal("100.00")


@pytest.mark.asyncio
async def test_concurrent_requests_same_idempotency_key(admin_headers: dict[str, str]):
    """5 concurrent requests with the exact same Idempotency-Key execute the write exactly once."""
    transport = httpx.ASGITransport(app=app)
    payload = {
        "ticket_id": str(TCK_2001_ID),
        "amount": "40.00",
        "reason": "same-key-race",
    }

    async def _attempt() -> httpx.Response:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            return await ac.post(
                "/orders/ORD-1001/refunds",
                json=payload,
                headers={**admin_headers, "Idempotency-Key": "shared-race-key"},
            )

    responses = await asyncio.gather(*[_attempt() for _ in range(5)])
    assert all(r.status_code == 201 for r in responses)
    refund_ids = {r.json()["id"] for r in responses}
    assert len(refund_ids) == 1

    with get_sessionmaker()() as db:
        count = db.execute(
            select(func.count(Refund.id)).where(Refund.order_id == ORD_1001_ID)
        ).scalar_one()
        assert count == 1


@pytest.mark.asyncio
async def test_concurrent_refunds_respect_250_cap_on_higher_paid_order(
    admin_headers: dict[str, str],
):
    """5 concurrent $100 refunds on ORD-1005 ($400 paid, $250 cap): exactly 2 succeed, 3 get 422."""
    transport = httpx.ASGITransport(app=app)

    async def _attempt(idx: int) -> httpx.Response:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            return await ac.post(
                "/orders/ORD-1005/refunds",
                json={
                    "ticket_id": str(TCK_2004_ID),
                    "amount": "100.00",
                    "reason": f"cap-race-{idx}",
                },
                headers={**admin_headers, "Idempotency-Key": f"cap-race-key-{idx}"},
            )

    responses = await asyncio.gather(*[_attempt(i) for i in range(5)])
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [201, 201, 422, 422, 422]

    with get_sessionmaker()() as db:
        total = db.execute(
            select(func.coalesce(func.sum(Refund.amount), Decimal("0.00"))).where(
                Refund.order_id == ORD_1005_ID
            )
        ).scalar_one()
        assert total == Decimal("200.00")
