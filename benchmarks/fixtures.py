"""Expanded deterministic benchmark fixtures and seed_patch support.

Keeps the base M1 seed (Alice, Bob, ORD-1001..ORD-1005) untouched and adds 12 customers
(Carol..Nina) and 24 orders (ORD-2001..ORD-2024) with ALL dates relative to the run clock.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from support_ops.models import Customer, Order, OrderItem, Payment, Refund

ALLOWED_SEED_PATCH_KEYS = frozenset(
    {
        "order_status",
        "placed_days_ago",
        "delivered_days_ago",
        "shipped_quantity",
        "payment_status",
        "amount_paid",
        "prior_refunds",
    }
)


def _uuid(namespace_prefix: str, idx: int) -> uuid.UUID:
    return uuid.UUID(f"{namespace_prefix}-{idx:012d}")


# 12 additional benchmark customers (distinct from Alice & Bob in scripts/seed.py)
BENCHMARK_CUSTOMERS: list[dict[str, Any]] = [
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 1), "email": "carol@example.com", "full_name": "Carol Diaz", "tier": "standard"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 2), "email": "dan@example.com", "full_name": "Dan Patel", "tier": "vip"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 3), "email": "eve@example.com", "full_name": "Eve Brooks", "tier": "standard"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 4), "email": "frank@example.com", "full_name": "Frank Kim", "tier": "standard"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 5), "email": "grace@example.com", "full_name": "Grace Okafor", "tier": "vip"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 6), "email": "henry@example.com", "full_name": "Henry Novak", "tier": "standard"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 7), "email": "iris@example.com", "full_name": "Iris Wong", "tier": "standard"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 8), "email": "jack@example.com", "full_name": "Jack Morales", "tier": "vip"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 9), "email": "kate@example.com", "full_name": "Kate Lindholm", "tier": "standard"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 10), "email": "leo@example.com", "full_name": "Leo Fernandez", "tier": "standard"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 11), "email": "maya@example.com", "full_name": "Maya Singh", "tier": "vip"},
    {"id": _uuid("aaaaaaaa-0000-0000-0000", 12), "email": "nina@example.com", "full_name": "Nina Alvarez", "tier": "standard"},
]

# Helper to build 24 orders (2 per customer) with dates relative to `now`
# Tuple: (idx, order_num, cust_idx, status, total, placed_days_ago, delivered_days_ago, sku, name, qty, shipped_qty, payment_status, prior_refund)
_ORDER_SPECS: list[tuple[int, str, int, str, str, int, int | None, str, str, int, int, str, str | None]] = [
    # Carol (1): valid delivered + expired delivered
    (1, "ORD-2001", 1, "delivered", "85.00", 14, 8, "HEAD-BT-01", "Bluetooth Headset", 1, 1, "captured", None),
    (2, "ORD-2002", 1, "delivered", "110.00", 52, 45, "WEBCAM-HD-02", "HD Webcam", 1, 1, "captured", None),
    # Dan (2): high-value delivered (>250) + unshipped placed
    (3, "ORD-2003", 2, "delivered", "360.00", 9, 3, "MON-32-QHD", "32-inch QHD Monitor", 1, 1, "captured", None),
    (4, "ORD-2004", 2, "placed", "64.00", 1, None, "MAT-DESK-01", "Wool Desk Mat", 1, 0, "captured", None),
    # Eve (3): partially shipped + delivered with prior partial refund ($180 of $400)
    (5, "ORD-2005", 3, "partially_shipped", "210.00", 6, None, "SPK-ST-02", "Studio Speaker", 2, 1, "captured", None),
    (6, "ORD-2006", 3, "delivered", "400.00", 18, 12, "DOCK-TB4", "Thunderbolt 4 Dock", 1, 1, "captured", "180.00"),
    # Frank (4): shipped (in transit, delivered_at=None) + valid delivered
    (7, "ORD-2007", 4, "shipped", "145.00", 4, None, "CHAIR-CUSH-01", "Ergonomic Cushion", 1, 1, "captured", None),
    (8, "ORD-2008", 4, "delivered", "49.00", 11, 5, "CABLE-TB4-2M", "Thunderbolt Cable 2m", 1, 1, "captured", None),
    # Grace (5): already cancelled + delivered high-value (exact $250 cap test)
    (9, "ORD-2009", 5, "cancelled", "130.00", 7, None, "MIC-USB-01", "USB Condenser Mic", 1, 0, "voided", None),
    (10, "ORD-2010", 5, "delivered", "250.00", 15, 9, "KEY-LOW-01", "Low-Profile Keyboard", 1, 1, "captured", None),
    # Henry (6): boundary expired (31 days ago) + unshipped placed
    (11, "ORD-2011", 6, "delivered", "92.00", 38, 31, "LAMP-BAR-01", "Monitor Light Bar", 1, 1, "captured", None),
    (12, "ORD-2012", 6, "placed", "175.00", 2, None, "SSD-NVME-2T", "External NVMe SSD 2TB", 1, 0, "captured", None),
    # Iris (7): valid delivered + partially shipped
    (13, "ORD-2013", 7, "delivered", "140.00", 10, 4, "MOUSE-ERG-03", "Vertical Ergonomic Mouse", 1, 1, "captured", None),
    (14, "ORD-2014", 7, "partially_shipped", "150.00", 5, None, "CHARGER-GAN", "GaN Charger 100W", 3, 2, "captured", None),
    # Jack (8): high-value delivered ($520) + already fully refunded
    (15, "ORD-2015", 8, "delivered", "520.00", 13, 6, "CHAIR-MESH-01", "Mesh Office Chair", 1, 1, "captured", None),
    (16, "ORD-2016", 8, "delivered", "80.00", 20, 14, "HUB-SD-01", "USB-C SD Reader", 1, 1, "captured", "80.00"),
    # Kate (9): boundary valid (29 days ago) + placed
    (17, "ORD-2017", 9, "delivered", "68.00", 35, 29, "PAD-XL-01", "Desk Pad XL", 1, 1, "captured", None),
    (18, "ORD-2018", 9, "placed", "220.00", 1, None, "ARM-MON-02", "Dual Monitor Arm", 1, 0, "captured", None),
    # Leo (10): expired (60 days ago) + delivered within window
    (19, "ORD-2019", 10, "delivered", "195.00", 67, 60, "CAM-4K-01", "4K Streaming Camera", 1, 1, "captured", None),
    (20, "ORD-2020", 10, "delivered", "55.00", 12, 6, "RISER-WOOD-01", "Walnut Laptop Riser", 1, 1, "captured", None),
    # Maya (11): delivered with prior refund ($200 of $320 -> $50 left under cap) + shipped
    (21, "ORD-2021", 11, "delivered", "320.00", 16, 10, "TABLET-PEN-01", "Pen Display Tablet", 1, 1, "captured", "200.00"),
    (22, "ORD-2022", 11, "shipped", "90.00", 3, None, "SLEEVE-16-01", "Leather Laptop Sleeve", 1, 1, "captured", None),
    # Nina (12): delivered within window + expired (90 days ago)
    (23, "ORD-2023", 12, "delivered", "115.00", 8, 2, "LIGHT-KEY-01", "LED Key Light", 1, 1, "captured", None),
    (24, "ORD-2024", 12, "delivered", "299.00", 98, 90, "NAS-2BAY-01", "2-Bay Desktop Enclosure", 1, 1, "captured", None),
]


def seed_benchmark_fixtures(db: Session, *, now: datetime | None = None) -> None:
    """Idempotently seed the 12 benchmark customers and 24 orders with relative dates."""
    ref_now = now or datetime.now(UTC)

    for row in BENCHMARK_CUSTOMERS:
        db.execute(pg_insert(Customer).values(**row).on_conflict_do_nothing(index_elements=["id"]))

    cust_id_by_idx = {i + 1: c["id"] for i, c in enumerate(BENCHMARK_CUSTOMERS)}

    for (
        idx,
        order_num,
        cust_idx,
        status,
        total,
        placed_days_ago,
        delivered_days_ago,
        sku,
        name,
        qty,
        shipped_qty,
        payment_status,
        prior_refund,
    ) in _ORDER_SPECS:
        order_id = _uuid("bbbbbbbb-0000-0000-0000", idx)
        item_id = _uuid("cccccccc-0000-0000-0000", idx)
        payment_id = _uuid("dddddddd-0000-0000-0000", idx)
        total_dec = Decimal(total)
        unit_price = (total_dec / qty).quantize(Decimal("0.01"))
        placed_at = ref_now - timedelta(days=placed_days_ago)
        delivered_at = (
            ref_now - timedelta(days=delivered_days_ago)
            if delivered_days_ago is not None
            else None
        )

        db.execute(
            pg_insert(Order)
            .values(
                id=order_id,
                order_number=order_num,
                customer_id=cust_id_by_idx[cust_idx],
                status=status,
                currency="USD",
                total_amount=total_dec,
                placed_at=placed_at,
                delivered_at=delivered_at,
                return_window_days=30,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        db.execute(
            pg_insert(OrderItem)
            .values(
                id=item_id,
                order_id=order_id,
                sku=sku,
                name=name,
                quantity=qty,
                shipped_quantity=shipped_qty,
                unit_price=unit_price,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        db.execute(
            pg_insert(Payment)
            .values(
                id=payment_id,
                order_id=order_id,
                provider_ref=f"pi_{order_num.lower().replace('-', '_')}",
                amount_paid=total_dec,
                status=payment_status,
                captured_at=placed_at,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        if prior_refund is not None:
            refund_id = _uuid("eeeeeeee-0000-0000-0000", idx)
            db.execute(
                pg_insert(Refund)
                .values(
                    id=refund_id,
                    order_id=order_id,
                    payment_id=payment_id,
                    ticket_id=None,
                    amount=Decimal(prior_refund),
                    reason="Prior seeded partial/full refund for benchmark fixture",
                    status="succeeded",
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )

    db.commit()


def apply_seed_patch(
    db: Session,
    patch: dict[str, dict[str, Any]] | None,
    *,
    now: datetime | None = None,
) -> None:
    """Apply deterministic per-ticket overrides after seeding.

    Schema of `patch`:
    ```json
    {
      "ORD-2001": {
        "order_status": "delivered",
        "placed_days_ago": 20,
        "delivered_days_ago": 35,
        "shipped_quantity": 0,
        "payment_status": "captured",
        "amount_paid": "120.00",
        "prior_refunds": [{"amount": "50.00", "reason": "Prior courtesy refund"}]
      }
    }
    ```
    All keys are validated against `ALLOWED_SEED_PATCH_KEYS`.
    """
    if not patch:
        return
    ref_now = now or datetime.now(UTC)

    for order_number, spec in patch.items():
        unknown = set(spec.keys()) - ALLOWED_SEED_PATCH_KEYS
        if unknown:
            raise ValueError(
                f"Unknown seed_patch keys for {order_number}: {sorted(unknown)}"
            )
        order = db.execute(
            select(Order).where(Order.order_number == order_number)
        ).scalar_one_or_none()
        if order is None:
            raise ValueError(f"seed_patch references unknown order: {order_number}")

        if "order_status" in spec:
            order.status = str(spec["order_status"])
        if "placed_days_ago" in spec:
            order.placed_at = ref_now - timedelta(days=int(spec["placed_days_ago"]))
        if "delivered_days_ago" in spec:
            val = spec["delivered_days_ago"]
            order.delivered_at = None if val is None else ref_now - timedelta(days=int(val))

        if "shipped_quantity" in spec:
            items = db.execute(
                select(OrderItem).where(OrderItem.order_id == order.id)
            ).scalars().all()
            for item in items:
                item.shipped_quantity = int(spec["shipped_quantity"])

        payment = db.execute(
            select(Payment).where(Payment.order_id == order.id)
        ).scalar_one_or_none()
        if payment is not None:
            if "payment_status" in spec:
                payment.status = str(spec["payment_status"])
            if "amount_paid" in spec:
                payment.amount_paid = Decimal(str(spec["amount_paid"]))

        if "prior_refunds" in spec:
            if payment is None:
                raise ValueError(f"Order {order_number} has no payment for prior_refunds")
            for idx, r in enumerate(spec["prior_refunds"], start=1):
                db.add(
                    Refund(
                        order_id=order.id,
                        payment_id=payment.id,
                        ticket_id=None,
                        amount=Decimal(str(r["amount"])),
                        reason=str(r.get("reason") or f"Seed patch refund {idx}"),
                        status="succeeded",
                    )
                )

    db.commit()


def get_order_reference_table() -> list[dict[str, Any]]:
    """Return a JSON-serializable summary of all benchmark customers and orders."""
    cust_by_idx = {i + 1: c for i, c in enumerate(BENCHMARK_CUSTOMERS)}
    rows = []
    for (
        _idx,
        order_num,
        cust_idx,
        status,
        total,
        placed_days_ago,
        delivered_days_ago,
        sku,
        name,
        qty,
        shipped_qty,
        payment_status,
        prior_refund,
    ) in _ORDER_SPECS:
        c = cust_by_idx[cust_idx]
        rows.append(
            {
                "order_number": order_num,
                "customer_email": c["email"],
                "customer_name": c["full_name"],
                "tier": c["tier"],
                "status": status,
                "total": total,
                "placed_days_ago": placed_days_ago,
                "delivered_days_ago": delivered_days_ago,
                "item": f"{qty}x {name} ({sku})",
                "shipped_quantity": shipped_qty,
                "payment_status": payment_status,
                "prior_refund": prior_refund,
            }
        )
    return rows
