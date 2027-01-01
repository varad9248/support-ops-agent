import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


def fmt_money(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01')):.2f}"


class OrderItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sku: str
    name: str
    quantity: int
    shipped_quantity: int
    unit_price: str


class PaymentOut(BaseModel):
    id: uuid.UUID
    provider_ref: str
    amount_paid: str
    status: str
    captured_at: datetime


class RefundOut(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    payment_id: uuid.UUID
    ticket_id: uuid.UUID | None
    amount: str
    reason: str
    status: str
    created_at: datetime


class OrderOut(BaseModel):
    id: uuid.UUID
    order_number: str
    customer_id: uuid.UUID
    status: str
    currency: str
    total_amount: str
    placed_at: datetime
    delivered_at: datetime | None
    return_window_days: int
    refunded_total: str
    items: list[OrderItemOut]
    payment: PaymentOut | None
    refunds: list[RefundOut]


class CancelOrderOut(BaseModel):
    order_id: uuid.UUID
    order_number: str
    status: str
    payment_status: str | None
    reason: str


class RefundCreate(BaseModel):
    ticket_id: uuid.UUID
    amount: Decimal = Field(gt=0, decimal_places=2)
    reason: str = Field(min_length=1, max_length=500)


class CancelOrderRequest(BaseModel):
    ticket_id: uuid.UUID
    reason: str = Field(min_length=1, max_length=500)


class CustomerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    full_name: str
    tier: str
    created_at: datetime


class TicketMessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ticket_id: uuid.UUID
    kind: str
    sender_email: str | None
    body: str
    external_message_id: str | None
    created_at: datetime


class TicketOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ticket_number: str
    customer_id: uuid.UUID
    order_id: uuid.UUID | None
    duplicate_of_ticket_id: uuid.UUID | None
    subject: str
    body: str
    status: str
    priority: str
    escalation_reason: str | None
    created_at: datetime
    updated_at: datetime
    messages: list[TicketMessageOut] = Field(default_factory=list)


class TicketSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ticket_number: str
    status: str
    created_at: datetime
    order_id: uuid.UUID | None


class CustomerHistoryOut(BaseModel):
    customer: CustomerOut
    orders: list[OrderOut]
    tickets: list[TicketSummaryOut]


class PolicyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    slug: str
    title: str
    category: str
    body: str
    updated_at: datetime


class InboundMessageCreate(BaseModel):
    sender_email: str = Field(min_length=3, max_length=320)
    subject: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=10000)
    external_message_id: str | None = Field(default=None, max_length=255)


class TicketCreate(BaseModel):
    sender_email: str = Field(min_length=3, max_length=320)
    subject: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=10000)
    order_id: uuid.UUID | None = None


class TicketNoteCreate(BaseModel):
    body: str = Field(min_length=1, max_length=10000)


class TicketEscalateRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)
    priority: Literal["normal", "high", "urgent"] = "high"


class OutboxEmailCreate(BaseModel):
    ticket_id: uuid.UUID
    subject: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=10000)


class OutboxEmailOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ticket_id: uuid.UUID
    recipient_email: str
    subject: str
    body: str
    approval_id: uuid.UUID
    idempotency_key: str
    created_at: datetime


class ApprovalDecisionRequest(BaseModel):
    decided_by: str = Field(min_length=1, max_length=200)
    reason: str | None = Field(default=None, max_length=1000)


class ApprovalOut(BaseModel):
    id: uuid.UUID
    run_id: uuid.UUID
    ticket_id: uuid.UUID
    tool_call_id: uuid.UUID
    tool_name: str
    exact_args: dict
    args_hash: str
    idempotency_key: str
    status: str
    expires_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    decision_reason: str | None
    executed_at: datetime | None
    execution_result: dict | None
    created_at: datetime
    updated_at: datetime
    # Enriched reviewer preview fields
    order_ref: str | None = None
    amount: str | None = None
    recipient_email: str | None = None


class ApprovalStatusOut(BaseModel):
    id: uuid.UUID
    status: str
    execution_result: dict | None
    executed_at: datetime | None
    expires_at: datetime
