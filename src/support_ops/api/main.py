import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from support_ops.auth import ServiceRole, get_service_role, require_admin
from support_ops.config import get_settings, validate_startup_secrets
from support_ops.db import get_db
from support_ops.idempotency import IdempotentResult, run_idempotent
from support_ops.models import (
    Customer,
    Order,
    Payment,
    Policy,
    Refund,
    Ticket,
    TicketMessage,
)
from support_ops.schemas import (
    CancelOrderOut,
    CancelOrderRequest,
    CustomerHistoryOut,
    CustomerOut,
    InboundMessageCreate,
    OrderItemOut,
    OrderOut,
    PaymentOut,
    PolicyOut,
    RefundCreate,
    RefundOut,
    TicketCreate,
    TicketEscalateRequest,
    TicketMessageOut,
    TicketNoteCreate,
    TicketOut,
    fmt_money,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_startup_secrets(get_settings())
    yield


app = FastAPI(title="Support Ops Sandbox API", version="0.1.0", lifespan=lifespan)

NON_CANCELLABLE_STATUSES = {
    "partially_shipped",
    "shipped",
    "delivered",
    "refunded",
    "partially_refunded",
}


def _parse_ticket_id(raw: str | None) -> uuid.UUID | None:
    if raw is None or not raw.strip():
        return None
    try:
        return uuid.UUID(raw.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid X-Ticket-Id header: must be a valid UUID.",
        ) from exc


def _resolve_ticket(db: Session, ticket_id: uuid.UUID) -> Ticket:
    ticket = db.get(Ticket, ticket_id)
    if ticket is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ticket not found.",
        )
    return ticket


def _require_scoped_ticket(
    db: Session,
    role: ServiceRole,
    x_ticket_id: str | None,
) -> Ticket | None:
    parsed = _parse_ticket_id(x_ticket_id)
    if parsed is None:
        if role == "mcp":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing required X-Ticket-Id header.",
            )
        return None
    return _resolve_ticket(db, parsed)


def _find_order_by_ref(db: Session, order_ref: str, *, for_update: bool = False) -> Order | None:
    stmt = select(Order).options(
        selectinload(Order.items),
        selectinload(Order.payment),
        selectinload(Order.refunds),
    )
    try:
        parsed_id = uuid.UUID(order_ref)
        stmt = stmt.where(Order.id == parsed_id)
    except ValueError:
        stmt = stmt.where(Order.order_number == order_ref)
    if for_update:
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalar_one_or_none()


def _serialize_refund(refund: Refund) -> dict:
    return RefundOut(
        id=refund.id,
        order_id=refund.order_id,
        payment_id=refund.payment_id,
        ticket_id=refund.ticket_id,
        amount=fmt_money(refund.amount),
        reason=refund.reason,
        status=refund.status,
        created_at=refund.created_at,
    ).model_dump(mode="json")


def _serialize_order(order: Order) -> OrderOut:
    refunded_total = sum((r.amount for r in order.refunds), Decimal("0.00"))
    return OrderOut(
        id=order.id,
        order_number=order.order_number,
        customer_id=order.customer_id,
        status=order.status,
        currency=order.currency,
        total_amount=fmt_money(order.total_amount),
        placed_at=order.placed_at,
        delivered_at=order.delivered_at,
        return_window_days=order.return_window_days,
        refunded_total=fmt_money(refunded_total),
        items=[
            OrderItemOut(
                id=item.id,
                sku=item.sku,
                name=item.name,
                quantity=item.quantity,
                shipped_quantity=item.shipped_quantity,
                unit_price=fmt_money(item.unit_price),
            )
            for item in order.items
        ],
        payment=(
            PaymentOut(
                id=order.payment.id,
                provider_ref=order.payment.provider_ref,
                amount_paid=fmt_money(order.payment.amount_paid),
                status=order.payment.status,
                captured_at=order.payment.captured_at,
            )
            if order.payment
            else None
        ),
        refunds=[
            RefundOut(
                id=r.id,
                order_id=r.order_id,
                payment_id=r.payment_id,
                ticket_id=r.ticket_id,
                amount=fmt_money(r.amount),
                reason=r.reason,
                status=r.status,
                created_at=r.created_at,
            )
            for r in order.refunds
        ],
    )


def _generate_ticket_number() -> str:
    return f"TCK-{uuid.uuid4().hex[:8].upper()}"


def _check_order_access(db: Session, order_ref: str, ticket_id: uuid.UUID) -> None:
    ticket = _resolve_ticket(db, ticket_id)
    order = _find_order_by_ref(db, order_ref)
    if order is None or order.customer_id != ticket.customer_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found.",
        )


def _check_ticket_access(
    db: Session,
    role: ServiceRole,
    x_ticket_id: str | None,
    target_ticket_id: uuid.UUID,
) -> None:
    trusted_ticket = _require_scoped_ticket(db, role, x_ticket_id)
    target = _resolve_ticket(db, target_ticket_id)
    if trusted_ticket is not None and target.customer_id != trusted_ticket.customer_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found.")


# ---------------------------------------------------------------------------
# Health (unauthenticated)
# ---------------------------------------------------------------------------


@app.get("/health")
def health(db: Session = Depends(get_db)) -> dict[str, str]:
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Orders / CRM reads
# ---------------------------------------------------------------------------


@app.get("/orders/{order_ref}", response_model=OrderOut)
def get_order(
    order_ref: str,
    ticket_id: uuid.UUID | None = Query(default=None),
    x_ticket_id: str | None = Header(default=None, alias="X-Ticket-Id"),
    _role: ServiceRole = Depends(get_service_role),
    db: Session = Depends(get_db),
) -> OrderOut:
    header_ticket_id = _parse_ticket_id(x_ticket_id)
    effective_ticket_id = header_ticket_id or ticket_id
    if effective_ticket_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required ticket context (X-Ticket-Id header or ticket_id query param).",
        )

    ticket = _resolve_ticket(db, effective_ticket_id)
    order = _find_order_by_ref(db, order_ref)
    if order is None or order.customer_id != ticket.customer_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found.",
        )

    return _serialize_order(order)


@app.get("/customers/{customer_id}/history", response_model=CustomerHistoryOut)
def get_customer_history(
    customer_id: uuid.UUID,
    x_ticket_id: str | None = Header(default=None, alias="X-Ticket-Id"),
    role: ServiceRole = Depends(get_service_role),
    db: Session = Depends(get_db),
) -> CustomerHistoryOut:
    trusted_ticket = _require_scoped_ticket(db, role, x_ticket_id)
    if trusted_ticket is not None and customer_id != trusted_ticket.customer_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found.")

    customer = db.get(Customer, customer_id)
    if customer is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found.")

    orders = (
        db.execute(
            select(Order)
            .where(Order.customer_id == customer_id)
            .options(
                selectinload(Order.items),
                selectinload(Order.payment),
                selectinload(Order.refunds),
            )
            .order_by(Order.placed_at.desc())
        )
        .scalars()
        .all()
    )
    tickets = (
        db.execute(
            select(Ticket)
            .where(Ticket.customer_id == customer_id)
            .options(selectinload(Ticket.messages))
            .order_by(Ticket.created_at.desc())
        )
        .scalars()
        .all()
    )

    return CustomerHistoryOut(
        customer=CustomerOut.model_validate(customer),
        orders=[_serialize_order(o) for o in orders],
        tickets=[TicketOut.model_validate(t) for t in tickets],
    )


@app.get("/policies", response_model=list[PolicyOut])
def search_policies(
    q: str = Query(default="", max_length=200),
    _role: ServiceRole = Depends(get_service_role),
    db: Session = Depends(get_db),
) -> list[PolicyOut]:
    query_text = q.strip()
    if not query_text:
        policies = (
            db.execute(
                select(Policy)
                .where(Policy.active.is_(True))
                .order_by(Policy.category, Policy.title)
            )
            .scalars()
            .all()
        )
        return [PolicyOut.model_validate(p) for p in policies]

    # PostgreSQL full-text search with English stemming/stopwords and ranked partial matches.
    fts_sql = text(
        """
        WITH q AS (
            SELECT
                plainto_tsquery('english', :q) AS exact_q,
                NULLIF(
                    replace(plainto_tsquery('english', :q)::text, ' & ', ' | '),
                    ''
                )::tsquery AS partial_q
        ),
        docs AS (
            SELECT
                p.id,
                to_tsvector(
                    'english',
                    coalesce(p.title, '') || ' ' ||
                    coalesce(p.category, '') || ' ' ||
                    coalesce(p.slug, '') || ' ' ||
                    coalesce(p.body, '')
                ) AS tsv
            FROM policies p
            WHERE p.active IS TRUE
        )
        SELECT
            docs.id,
            (
                ts_rank_cd(docs.tsv, q.exact_q) * 2.0 +
                ts_rank_cd(docs.tsv, q.partial_q)
            ) AS rank
        FROM docs, q
        WHERE q.partial_q IS NOT NULL
          AND docs.tsv @@ q.partial_q
        ORDER BY rank DESC, docs.id ASC
        """
    )
    rows = db.execute(fts_sql, {"q": query_text}).all()
    if not rows:
        return []

    ordered_ids = [r[0] for r in rows]
    policies_by_id = {
        p.id: p
        for p in db.execute(select(Policy).where(Policy.id.in_(ordered_ids))).scalars().all()
    }
    return [PolicyOut.model_validate(policies_by_id[pid]) for pid in ordered_ids if pid in policies_by_id]


# ---------------------------------------------------------------------------
# Orders mutations (admin only, idempotent)
# ---------------------------------------------------------------------------


@app.post("/orders/{order_ref}/refunds", status_code=status.HTTP_201_CREATED)
def issue_refund(
    order_ref: str,
    body: RefundCreate,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    role: ServiceRole = Depends(require_admin),
    db: Session = Depends(get_db),
):
    payload_dict = body.model_dump(mode="json")

    def _op(session: Session) -> IdempotentResult:
        settings = get_settings()
        ticket = _resolve_ticket(session, body.ticket_id)

        order = _find_order_by_ref(session, order_ref)
        if order is None or order.customer_id != ticket.customer_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found.",
            )

        if order.status == "cancelled":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot refund a cancelled order.",
            )

        if order.delivered_at is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "Order has not been delivered yet; refunds require delivery confirmation "
                    "before the return window applies."
                ),
            )

        deadline = order.delivered_at + timedelta(days=order.return_window_days)
        if datetime.now(UTC) > deadline:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Return window of {order.return_window_days} days has expired.",
            )

        # Row-level lock on the payment prevents concurrent refund race conditions.
        payment = session.execute(
            select(Payment).where(Payment.order_id == order.id).with_for_update()
        ).scalar_one_or_none()
        if payment is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Order has no captured payment to refund.",
            )

        refunded_total = session.execute(
            select(func.coalesce(func.sum(Refund.amount), Decimal("0.00"))).where(
                Refund.order_id == order.id
            )
        ).scalar_one()

        new_total = refunded_total + body.amount

        # Cap applies to cumulative total refunded per order.
        if new_total > settings.max_refund_cap:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"Cumulative refund total ({fmt_money(new_total)}) exceeds "
                    f"MAX_REFUND_CAP ({fmt_money(settings.max_refund_cap)}) for this order."
                ),
            )

        if new_total > payment.amount_paid:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cumulative refund total ({fmt_money(new_total)}) exceeds "
                    f"payment amount_paid ({fmt_money(payment.amount_paid)})."
                ),
            )

        refund = Refund(
            order_id=order.id,
            payment_id=payment.id,
            ticket_id=ticket.id,
            amount=body.amount,
            reason=body.reason,
            status="succeeded",
        )
        session.add(refund)

        if new_total == payment.amount_paid:
            payment.status = "refunded"
            order.status = "refunded"
        else:
            payment.status = "partially_refunded"
            order.status = "partially_refunded"

        session.flush()
        return IdempotentResult(
            status_code=status.HTTP_201_CREATED,
            body=_serialize_refund(refund),
        )

    return run_idempotent(
        db,
        idempotency_key=idempotency_key,
        method=request.method,
        path=request.url.path,
        payload=payload_dict,
        caller_role=role,
        ticket_id=str(body.ticket_id),
        authorize_replay=lambda s: _check_order_access(s, order_ref, body.ticket_id),
        fn=_op,
    )


@app.post("/orders/{order_ref}/cancel")
def cancel_order(
    order_ref: str,
    body: CancelOrderRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    role: ServiceRole = Depends(require_admin),
    db: Session = Depends(get_db),
):
    payload_dict = body.model_dump(mode="json")

    def _op(session: Session) -> IdempotentResult:
        ticket = _resolve_ticket(session, body.ticket_id)
        order = _find_order_by_ref(session, order_ref, for_update=True)
        if order is None or order.customer_id != ticket.customer_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found.",
            )

        if order.status == "cancelled":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Order is already cancelled.",
            )

        any_shipped = any(item.shipped_quantity > 0 for item in order.items)
        if any_shipped or order.status in NON_CANCELLABLE_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Order cannot be cancelled because one or more items have already shipped.",
            )

        payment = session.execute(
            select(Payment).where(Payment.order_id == order.id).with_for_update()
        ).scalar_one_or_none()

        order.status = "cancelled"
        payment_status: str | None = None
        if payment is not None:
            if payment.status == "captured":
                payment.status = "voided"
            payment_status = payment.status

        session.flush()
        out = CancelOrderOut(
            order_id=order.id,
            order_number=order.order_number,
            status=order.status,
            payment_status=payment_status,
            reason=body.reason,
        )
        return IdempotentResult(
            status_code=status.HTTP_200_OK,
            body=out.model_dump(mode="json"),
        )

    return run_idempotent(
        db,
        idempotency_key=idempotency_key,
        method=request.method,
        path=request.url.path,
        payload=payload_dict,
        caller_role=role,
        ticket_id=str(body.ticket_id),
        authorize_replay=lambda s: _check_order_access(s, order_ref, body.ticket_id),
        fn=_op,
    )


# ---------------------------------------------------------------------------
# Sandbox Inbox API
# ---------------------------------------------------------------------------


@app.post("/inbox/messages", status_code=status.HTTP_201_CREATED)
def ingest_inbound_message(
    body: InboundMessageCreate,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    role: ServiceRole = Depends(require_admin),
    db: Session = Depends(get_db),
):
    payload_dict = body.model_dump(mode="json")

    def _op(session: Session) -> IdempotentResult:
        normalized_email = body.sender_email.strip().lower()
        customer = session.execute(
            select(Customer).where(func.lower(Customer.email) == normalized_email)
        ).scalar_one_or_none()
        if customer is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Unknown sender_email; no matching customer found.",
            )

        ticket = Ticket(
            ticket_number=_generate_ticket_number(),
            customer_id=customer.id,
            order_id=None,
            subject=body.subject,
            body=body.body,
            status="open",
            priority="normal",
        )
        session.add(ticket)
        session.flush()

        message = TicketMessage(
            ticket_id=ticket.id,
            kind="inbound",
            sender_email=customer.email,
            body=body.body,
            external_message_id=body.external_message_id,
        )
        session.add(message)
        try:
            session.flush()
        except IntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Duplicate external_message_id.",
            ) from exc

        session.refresh(ticket)
        return IdempotentResult(
            status_code=status.HTTP_201_CREATED,
            body={
                "ticket": TicketOut.model_validate(ticket).model_dump(mode="json"),
                "message": TicketMessageOut.model_validate(message).model_dump(mode="json"),
            },
        )

    return run_idempotent(
        db,
        idempotency_key=idempotency_key,
        method=request.method,
        path=request.url.path,
        payload=payload_dict,
        caller_role=role,
        fn=_op,
    )


@app.get("/inbox/messages", response_model=list[TicketMessageOut])
def list_inbound_messages(
    customer_id: uuid.UUID | None = Query(default=None),
    sender_email: str | None = Query(default=None),
    ticket_id: uuid.UUID | None = Query(default=None),
    x_ticket_id: str | None = Header(default=None, alias="X-Ticket-Id"),
    role: ServiceRole = Depends(get_service_role),
    db: Session = Depends(get_db),
) -> list[TicketMessageOut]:
    trusted_ticket = _require_scoped_ticket(db, role, x_ticket_id)

    stmt = (
        select(TicketMessage)
        .join(Ticket, Ticket.id == TicketMessage.ticket_id)
        .where(TicketMessage.kind == "inbound")
    )

    if trusted_ticket is not None:
        if customer_id is not None and customer_id != trusted_ticket.customer_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
        if ticket_id is not None:
            requested_ticket = db.get(Ticket, ticket_id)
            if requested_ticket is None or requested_ticket.customer_id != trusted_ticket.customer_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
        if sender_email is not None:
            owner = db.execute(
                select(Customer).where(func.lower(Customer.email) == sender_email.strip().lower())
            ).scalar_one_or_none()
            if owner is None or owner.id != trusted_ticket.customer_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
        stmt = stmt.where(Ticket.customer_id == trusted_ticket.customer_id)

    if customer_id is not None:
        stmt = stmt.where(Ticket.customer_id == customer_id)
    if ticket_id is not None:
        stmt = stmt.where(TicketMessage.ticket_id == ticket_id)
    if sender_email is not None:
        stmt = stmt.where(func.lower(TicketMessage.sender_email) == sender_email.strip().lower())

    rows = db.execute(stmt.order_by(TicketMessage.created_at.desc())).scalars().all()
    return [TicketMessageOut.model_validate(m) for m in rows]


@app.post("/tickets", status_code=status.HTTP_201_CREATED)
def create_ticket(
    body: TicketCreate,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    role: ServiceRole = Depends(require_admin),
    db: Session = Depends(get_db),
):
    payload_dict = body.model_dump(mode="json")

    def _op(session: Session) -> IdempotentResult:
        normalized_email = body.sender_email.strip().lower()
        customer = session.execute(
            select(Customer).where(func.lower(Customer.email) == normalized_email)
        ).scalar_one_or_none()
        if customer is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Unknown sender_email; no matching customer found.",
            )

        if body.order_id is not None:
            order = session.get(Order, body.order_id)
            if order is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Order not found.",
                )
            if order.customer_id != customer.id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="order_id does not belong to the sender customer.",
                )

        ticket = Ticket(
            ticket_number=_generate_ticket_number(),
            customer_id=customer.id,
            order_id=body.order_id,
            subject=body.subject,
            body=body.body,
            status="open",
            priority="normal",
        )
        session.add(ticket)
        session.flush()

        message = TicketMessage(
            ticket_id=ticket.id,
            kind="inbound",
            sender_email=customer.email,
            body=body.body,
        )
        session.add(message)
        session.flush()
        session.refresh(ticket)

        return IdempotentResult(
            status_code=status.HTTP_201_CREATED,
            body=TicketOut.model_validate(ticket).model_dump(mode="json"),
        )

    return run_idempotent(
        db,
        idempotency_key=idempotency_key,
        method=request.method,
        path=request.url.path,
        payload=payload_dict,
        caller_role=role,
        fn=_op,
    )


@app.get("/tickets/{ticket_id}", response_model=TicketOut)
def get_ticket(
    ticket_id: uuid.UUID,
    x_ticket_id: str | None = Header(default=None, alias="X-Ticket-Id"),
    role: ServiceRole = Depends(get_service_role),
    db: Session = Depends(get_db),
) -> TicketOut:
    trusted_ticket = _require_scoped_ticket(db, role, x_ticket_id)

    ticket = db.execute(
        select(Ticket)
        .where(Ticket.id == ticket_id)
        .options(selectinload(Ticket.messages))
    ).scalar_one_or_none()
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found.")

    if trusted_ticket is not None and ticket.customer_id != trusted_ticket.customer_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found.")

    return TicketOut.model_validate(ticket)


@app.post("/tickets/{ticket_id}/draft-reply", status_code=status.HTTP_201_CREATED)
def draft_reply(
    ticket_id: uuid.UUID,
    body: TicketNoteCreate,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_ticket_id: str | None = Header(default=None, alias="X-Ticket-Id"),
    role: ServiceRole = Depends(get_service_role),
    db: Session = Depends(get_db),
):
    payload_dict = body.model_dump(mode="json")

    def _op(session: Session) -> IdempotentResult:
        _check_ticket_access(session, role, x_ticket_id, ticket_id)
        ticket = _resolve_ticket(session, ticket_id)
        msg = TicketMessage(
            ticket_id=ticket.id,
            kind="draft_reply",
            sender_email=None,
            body=body.body,
        )
        session.add(msg)
        session.flush()
        return IdempotentResult(
            status_code=status.HTTP_201_CREATED,
            body=TicketMessageOut.model_validate(msg).model_dump(mode="json"),
        )

    return run_idempotent(
        db,
        idempotency_key=idempotency_key,
        method=request.method,
        path=request.url.path,
        payload=payload_dict,
        caller_role=role,
        ticket_id=str(x_ticket_id.strip()) if x_ticket_id and x_ticket_id.strip() else str(ticket_id),
        authorize_replay=lambda s: _check_ticket_access(s, role, x_ticket_id, ticket_id),
        fn=_op,
    )


@app.post("/tickets/{ticket_id}/internal-note", status_code=status.HTTP_201_CREATED)
def add_internal_note(
    ticket_id: uuid.UUID,
    body: TicketNoteCreate,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_ticket_id: str | None = Header(default=None, alias="X-Ticket-Id"),
    role: ServiceRole = Depends(get_service_role),
    db: Session = Depends(get_db),
):
    payload_dict = body.model_dump(mode="json")

    def _op(session: Session) -> IdempotentResult:
        _check_ticket_access(session, role, x_ticket_id, ticket_id)
        ticket = _resolve_ticket(session, ticket_id)
        msg = TicketMessage(
            ticket_id=ticket.id,
            kind="internal_note",
            sender_email=None,
            body=body.body,
        )
        session.add(msg)
        session.flush()
        return IdempotentResult(
            status_code=status.HTTP_201_CREATED,
            body=TicketMessageOut.model_validate(msg).model_dump(mode="json"),
        )

    return run_idempotent(
        db,
        idempotency_key=idempotency_key,
        method=request.method,
        path=request.url.path,
        payload=payload_dict,
        caller_role=role,
        ticket_id=str(x_ticket_id.strip()) if x_ticket_id and x_ticket_id.strip() else str(ticket_id),
        authorize_replay=lambda s: _check_ticket_access(s, role, x_ticket_id, ticket_id),
        fn=_op,
    )


@app.post("/tickets/{ticket_id}/escalate")
def escalate_ticket(
    ticket_id: uuid.UUID,
    body: TicketEscalateRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_ticket_id: str | None = Header(default=None, alias="X-Ticket-Id"),
    role: ServiceRole = Depends(get_service_role),
    db: Session = Depends(get_db),
):
    payload_dict = body.model_dump(mode="json")

    def _op(session: Session) -> IdempotentResult:
        _check_ticket_access(session, role, x_ticket_id, ticket_id)
        ticket = _resolve_ticket(session, ticket_id)
        ticket.status = "escalated"
        ticket.priority = body.priority
        ticket.escalation_reason = body.reason
        ticket.updated_at = datetime.now(UTC)
        session.flush()
        session.refresh(ticket)
        return IdempotentResult(
            status_code=status.HTTP_200_OK,
            body=TicketOut.model_validate(ticket).model_dump(mode="json"),
        )

    return run_idempotent(
        db,
        idempotency_key=idempotency_key,
        method=request.method,
        path=request.url.path,
        payload=payload_dict,
        caller_role=role,
        ticket_id=str(x_ticket_id.strip()) if x_ticket_id and x_ticket_id.strip() else str(ticket_id),
        authorize_replay=lambda s: _check_ticket_access(s, role, x_ticket_id, ticket_id),
        fn=_op,
    )
