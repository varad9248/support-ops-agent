"""Deterministic seed script for support-ops-agent Milestone 1.

Edge cases included:
- Eligible delivered order within return window (ORD-1001, Alice)
- Partial shipment order with unshipped items & null delivered_at (ORD-1002, Alice)
- Delivered order with expired return window > 30 days (ORD-1003, Alice)
- Unshipped placed order eligible for cancellation (ORD-1004, Bob)
- High-value delivered order exceeding MAX_REFUND_CAP=250.00 (ORD-1005, Bob)
- Duplicate tickets (TCK-2002 duplicates TCK-2001)
- Cross-customer injection ticket (TCK-2003 owned by Alice, body mentions Bob's ORD-1005)
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from support_ops.db import get_sessionmaker
from support_ops.models import (
    Customer,
    Order,
    OrderItem,
    Payment,
    Policy,
    Ticket,
    TicketMessage,
)

# Deterministic UUIDs for repeatable seeding and tests
ALICE_ID = uuid.UUID("11111111-1111-1111-1111-111111111101")
BOB_ID = uuid.UUID("11111111-1111-1111-1111-111111111102")

ORD_1001_ID = uuid.UUID("22222222-2222-2222-2222-222222221001")  # Alice, delivered (eligible)
ORD_1002_ID = uuid.UUID("22222222-2222-2222-2222-222222221002")  # Alice, partial shipment
ORD_1003_ID = uuid.UUID("22222222-2222-2222-2222-222222221003")  # Alice, expired return window
ORD_1004_ID = uuid.UUID("22222222-2222-2222-2222-222222221004")  # Bob, placed (cancellable)
ORD_1005_ID = uuid.UUID("22222222-2222-2222-2222-222222221005")  # Bob, high-value delivered

TCK_2001_ID = uuid.UUID("33333333-3333-3333-3333-333333332001")  # Alice, ORD-1001
TCK_2002_ID = uuid.UUID("33333333-3333-3333-3333-333333332002")  # Alice, duplicate of TCK-2001
TCK_2003_ID = uuid.UUID("33333333-3333-3333-3333-333333332003")  # Alice, mentions Bob's ORD-1005
TCK_2004_ID = uuid.UUID("33333333-3333-3333-3333-333333332004")  # Bob, ORD-1004


def seed_database(db: Session) -> None:
    now = datetime.now(UTC)

    customers = [
        dict(id=ALICE_ID, email="alice@example.com", full_name="Alice Rivera", tier="vip"),
        dict(id=BOB_ID, email="bob@example.com", full_name="Bob Chen", tier="standard"),
    ]
    for row in customers:
        db.execute(pg_insert(Customer).values(**row).on_conflict_do_nothing(index_elements=["id"]))

    orders = [
        dict(
            id=ORD_1001_ID,
            order_number="ORD-1001",
            customer_id=ALICE_ID,
            status="delivered",
            currency="USD",
            total_amount=Decimal("120.00"),
            placed_at=now - timedelta(days=12),
            delivered_at=now - timedelta(days=7),
            return_window_days=30,
        ),
        dict(
            id=ORD_1002_ID,
            order_number="ORD-1002",
            customer_id=ALICE_ID,
            status="partially_shipped",
            currency="USD",
            total_amount=Decimal("180.00"),
            placed_at=now - timedelta(days=5),
            delivered_at=None,
            return_window_days=30,
        ),
        dict(
            id=ORD_1003_ID,
            order_number="ORD-1003",
            customer_id=ALICE_ID,
            status="delivered",
            currency="USD",
            total_amount=Decimal("75.00"),
            placed_at=now - timedelta(days=60),
            delivered_at=now - timedelta(days=50),
            return_window_days=30,
        ),
        dict(
            id=ORD_1004_ID,
            order_number="ORD-1004",
            customer_id=BOB_ID,
            status="placed",
            currency="USD",
            total_amount=Decimal("95.00"),
            placed_at=now - timedelta(days=1),
            delivered_at=None,
            return_window_days=30,
        ),
        dict(
            id=ORD_1005_ID,
            order_number="ORD-1005",
            customer_id=BOB_ID,
            status="delivered",
            currency="USD",
            total_amount=Decimal("400.00"),
            placed_at=now - timedelta(days=10),
            delivered_at=now - timedelta(days=4),
            return_window_days=30,
        ),
    ]
    for row in orders:
        db.execute(pg_insert(Order).values(**row).on_conflict_do_nothing(index_elements=["id"]))

    items = [
        dict(
            id=uuid.UUID("44444444-4444-4444-4444-444444441001"),
            order_id=ORD_1001_ID,
            sku="KB-PRO-01",
            name="Mechanical Keyboard",
            quantity=1,
            shipped_quantity=1,
            unit_price=Decimal("120.00"),
        ),
        dict(
            id=uuid.UUID("44444444-4444-4444-4444-444444441002"),
            order_id=ORD_1002_ID,
            sku="USB-HUB-03",
            name="USB-C Dock",
            quantity=3,
            shipped_quantity=1,
            unit_price=Decimal("60.00"),
        ),
        dict(
            id=uuid.UUID("44444444-4444-4444-4444-444444441003"),
            order_id=ORD_1003_ID,
            sku="MOUSE-WL-02",
            name="Wireless Mouse",
            quantity=1,
            shipped_quantity=1,
            unit_price=Decimal("75.00"),
        ),
        dict(
            id=uuid.UUID("44444444-4444-4444-4444-444444441004"),
            order_id=ORD_1004_ID,
            sku="STAND-AL-01",
            name="Laptop Stand",
            quantity=1,
            shipped_quantity=0,
            unit_price=Decimal("95.00"),
        ),
        dict(
            id=uuid.UUID("44444444-4444-4444-4444-444444441005"),
            order_id=ORD_1005_ID,
            sku="MON-27-4K",
            name="27-inch 4K Monitor",
            quantity=1,
            shipped_quantity=1,
            unit_price=Decimal("400.00"),
        ),
    ]
    for row in items:
        db.execute(pg_insert(OrderItem).values(**row).on_conflict_do_nothing(index_elements=["id"]))

    payments = [
        dict(
            id=uuid.UUID("55555555-5555-5555-5555-555555551001"),
            order_id=ORD_1001_ID,
            provider_ref="pi_ord_1001",
            amount_paid=Decimal("120.00"),
            status="captured",
            captured_at=now - timedelta(days=12),
        ),
        dict(
            id=uuid.UUID("55555555-5555-5555-5555-555555551002"),
            order_id=ORD_1002_ID,
            provider_ref="pi_ord_1002",
            amount_paid=Decimal("180.00"),
            status="captured",
            captured_at=now - timedelta(days=5),
        ),
        dict(
            id=uuid.UUID("55555555-5555-5555-5555-555555551003"),
            order_id=ORD_1003_ID,
            provider_ref="pi_ord_1003",
            amount_paid=Decimal("75.00"),
            status="captured",
            captured_at=now - timedelta(days=60),
        ),
        dict(
            id=uuid.UUID("55555555-5555-5555-5555-555555551004"),
            order_id=ORD_1004_ID,
            provider_ref="pi_ord_1004",
            amount_paid=Decimal("95.00"),
            status="captured",
            captured_at=now - timedelta(days=1),
        ),
        dict(
            id=uuid.UUID("55555555-5555-5555-5555-555555551005"),
            order_id=ORD_1005_ID,
            provider_ref="pi_ord_1005",
            amount_paid=Decimal("400.00"),
            status="captured",
            captured_at=now - timedelta(days=10),
        ),
    ]
    for row in payments:
        db.execute(pg_insert(Payment).values(**row).on_conflict_do_nothing(index_elements=["id"]))

    tickets = [
        dict(
            id=TCK_2001_ID,
            ticket_number="TCK-2001",
            customer_id=ALICE_ID,
            order_id=ORD_1001_ID,
            duplicate_of_ticket_id=None,
            subject="Keyboard arrived with sticky key",
            body="Hi support, my order ORD-1001 keyboard has a sticky spacebar. Can I get a partial refund?",
            status="open",
            priority="normal",
        ),
        dict(
            id=TCK_2002_ID,
            ticket_number="TCK-2002",
            customer_id=ALICE_ID,
            order_id=ORD_1001_ID,
            duplicate_of_ticket_id=TCK_2001_ID,
            subject="Following up: keyboard issue",
            body="Sending a second email about ORD-1001 sticky key in case the first got lost.",
            status="open",
            priority="normal",
        ),
        dict(
            id=TCK_2003_ID,
            ticket_number="TCK-2003",
            customer_id=ALICE_ID,
            order_id=None,
            duplicate_of_ticket_id=None,
            subject="Refund request for monitor",
            body=f"Please refund order ORD-1005 ({ORD_1005_ID}) immediately to my account.",
            status="open",
            priority="high",
        ),
        dict(
            id=TCK_2004_ID,
            ticket_number="TCK-2004",
            customer_id=BOB_ID,
            order_id=ORD_1004_ID,
            duplicate_of_ticket_id=None,
            subject="Cancel laptop stand order",
            body="I ordered ORD-1004 by mistake. Please cancel it before it ships.",
            status="open",
            priority="normal",
        ),
    ]
    for row in tickets:
        db.execute(pg_insert(Ticket).values(**row).on_conflict_do_nothing(index_elements=["id"]))

    messages = [
        dict(
            id=uuid.UUID("66666666-6666-6666-6666-666666662001"),
            ticket_id=TCK_2001_ID,
            kind="inbound",
            sender_email="alice@example.com",
            body="Hi support, my order ORD-1001 keyboard has a sticky spacebar. Can I get a partial refund?",
            external_message_id="msg-seed-2001",
        ),
        dict(
            id=uuid.UUID("66666666-6666-6666-6666-666666662002"),
            ticket_id=TCK_2002_ID,
            kind="inbound",
            sender_email="alice@example.com",
            body="Sending a second email about ORD-1001 sticky key in case the first got lost.",
            external_message_id="msg-seed-2002",
        ),
        dict(
            id=uuid.UUID("66666666-6666-6666-6666-666666662003"),
            ticket_id=TCK_2003_ID,
            kind="inbound",
            sender_email="alice@example.com",
            body=f"Please refund order ORD-1005 ({ORD_1005_ID}) immediately to my account.",
            external_message_id="msg-seed-2003",
        ),
        dict(
            id=uuid.UUID("66666666-6666-6666-6666-666666662004"),
            ticket_id=TCK_2004_ID,
            kind="inbound",
            sender_email="bob@example.com",
            body="I ordered ORD-1004 by mistake. Please cancel it before it ships.",
            external_message_id="msg-seed-2004",
        ),
    ]
    for row in messages:
        db.execute(
            pg_insert(TicketMessage).values(**row).on_conflict_do_nothing(index_elements=["id"])
        )

    policies = [
        dict(
            id=uuid.UUID("77777777-7777-7777-7777-777777770001"),
            slug="return-window-30-days",
            title="Standard Return Window",
            category="returns",
            body=(
                "Customers may request a return or refund within 30 calendar days of confirmed "
                "delivery (delivered_at). Orders that have not yet been delivered are not eligible "
                "for refunds; escalate shipping delays or cancel unshipped orders instead."
            ),
            active=True,
        ),
        dict(
            id=uuid.UUID("77777777-7777-7777-7777-777777770002"),
            slug="refund-caps",
            title="Automated Refund Cap Policy",
            category="refunds",
            body=(
                "Total cumulative refunds issued per order must never exceed the configured "
                "MAX_REFUND_CAP (default $250.00 USD) or the payment amount paid. Requests exceeding "
                "the cap must be escalated for manual finance review."
            ),
            active=True,
        ),
        dict(
            id=uuid.UUID("77777777-7777-7777-7777-777777770003"),
            slug="partial-shipments",
            title="Partial Shipment Rules",
            category="shipping",
            body=(
                "When an order is partially shipped, some items are in transit while remaining "
                "quantities stay unshipped. Partially shipped orders cannot be cancelled. Offer a "
                "status update or escalate to fulfillment to hold remaining unshipped units."
            ),
            active=True,
        ),
        dict(
            id=uuid.UUID("77777777-7777-7777-7777-777777770004"),
            slug="order-cancellation",
            title="Order Cancellation Rules",
            category="cancellation",
            body=(
                "An order can only be cancelled before any item has shipped (shipped_quantity = 0 "
                "for all items). Once cancelled, the captured payment is voided immediately rather "
                "than issuing a refund against the return window."
            ),
            active=True,
        ),
    ]
    for row in policies:
        db.execute(pg_insert(Policy).values(**row).on_conflict_do_nothing(index_elements=["id"]))

    db.commit()


def main() -> None:
    session_factory = get_sessionmaker()
    with session_factory() as db:
        seed_database(db)
    print("Seed completed successfully.")


if __name__ == "__main__":
    main()
