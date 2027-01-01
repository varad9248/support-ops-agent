# support-ops-agent (Milestone 1)

Milestone 1 provides the deterministic, code-enforced foundation for a support operations agent:
- **Orders/CRM + Sandbox Inbox FastAPI service** backed by PostgreSQL & Alembic
- **Separate service credentials** (`API_ADMIN_TOKEN` and `API_MCP_TOKEN`) on every endpoint except `/health`
- **Atomic PostgreSQL idempotency** (`Idempotency-Key` header claimed, business write executed, and response stored in a single transaction)
- **MCP Server (official Python SDK v2, `mcp==2.4.1`) over Streamable HTTP** with trusted `X-Ticket-Id` and `Idempotency-Key` headers and M1 safety refusal for approval-required tools

No agent loop, LLM calls, approvals UI, or Gmail/Sheets integration are included in Milestone 1.

## Business Rules

- **Authentication**: Every endpoint except `/health` requires `Authorization: Bearer <token>`. `API_MCP_TOKEN` is rejected with `403` on refund, cancel, inbox message ingestion, and ticket creation endpoints.
- **Customer scoping**:
  - `GET /orders/{order_ref}`, `POST /orders/{order_ref}/refunds`, and `POST /orders/{order_ref}/cancel` return `404` when `order.customer_id != ticket.customer_id` (avoids leaking order existence across customers).
  - `GET /customers/{customer_id}/history`, `GET /tickets/{ticket_id}`, and `GET /inbox/messages` are scoped to the trusted `X-Ticket-Id` customer and return `404` for another customer's records.
  - `POST /tickets` rejects an `order_id` that does not belong to the sender (`403`).
- **Idempotency**:
  - Every mutating endpoint requires an `Idempotency-Key` header. Claiming the key, executing the business write, and storing `(response_status, response_body)` happen in one PostgreSQL transaction.
  - **Deterministic error caching:** Expected client errors (`403`, `404`, `409`, `422`) make no business change and their exact response is stored against the `Idempotency-Key`. Retrying the same key with the same payload replays the stored error (`X-Idempotency-Replay: true`) without re-executing. Reusing the same key with a different payload returns `409 Conflict`. Unexpected `5xx` exceptions roll back the transaction so the key is not poisoned.
- **Refunds**:
  - `delivered_at` is `NULL` → rejected with `422` (refunds require confirmed delivery).
  - Outside `delivered_at + return_window_days` → rejected with `422`.
  - Cumulative refunded total per order > `MAX_REFUND_CAP` (default `250.00`) → rejected with `422`.
  - Cumulative refunded total per order > `payment.amount_paid` (locked via `SELECT ... FOR UPDATE`) → rejected with `409`.
- **Cancellations**:
  - `ticket_id` is required.
  - Rejected with `409` if any item has `shipped_quantity > 0` or order is partially shipped, shipped, delivered, or refunded.
  - On cancellation, the captured payment status is transitioned to `voided` (no refund row is created).
- **Money representation**: All MCP tool inputs and outputs use exact decimal strings (e.g. `"25.00"`), never floats.
- **MCP idempotency**: The MCP server never generates `Idempotency-Key`; safe-write tools require it from the runtime header and reject calls without it.

## Approval & Tracing Notes (Milestone 3)

- **Self-reported `decided_by`:** Because `API_ADMIN_TOKEN` is a shared service token in this milestone, `decided_by` on `POST /approvals/{id}/approve` and `/reject` is self-reported by the caller and is not backed by per-user identity.
- **Credential separation:** Only the worker process and the API (for verification) hold `API_APPROVAL_EXECUTOR_TOKEN`. It is intentionally omitted from the `mcp` container, model context, database, logs, and OpenTelemetry spans. Startup fails if `API_APPROVAL_EXECUTOR_TOKEN` matches any other token.
- **Local tracing:** Docker Compose runs Jaeger on `http://127.0.0.1:16686` (OTLP/HTTP on `http://127.0.0.1:4318`). Tracing is fault-isolated so Jaeger being down never fails a run.

## Quick Start (Docker Compose)

```bash
cp .env.example .env
docker compose up --build
```

Services:
- PostgreSQL: `localhost:5432`
- FastAPI: `http://localhost:8000` (health: `/health`)
- MCP Server (Streamable HTTP): `http://localhost:8001/mcp`

## Local Setup & Tests

```bash
uv sync
docker compose up -d postgres
uv run alembic upgrade head
uv run python scripts/seed.py
uv run pytest
```
