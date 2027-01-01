"""Run 20 dev tickets through the Milestone 2 custom agent loop with the real Gemini model.

Idempotent: safe to run twice. Tickets that already have an active, paused, or completed run
are reported without creating duplicate runs.
"""

import asyncio
import sys
import uuid

from sqlalchemy import select

from scripts.dev_tickets import DEV_TICKETS
from support_ops.agent.llm import GeminiRESTClient
from support_ops.agent.runner import (
    StreamableHTTPMCPExecutor,
    claim_run,
    create_run,
    run_agent_loop,
)
from support_ops.config import get_settings
from support_ops.db import get_sessionmaker
from support_ops.models import AgentRun, Ticket, TicketMessage


def ensure_dev_tickets() -> list[uuid.UUID]:
    ids: list[uuid.UUID] = []
    with get_sessionmaker()() as db:
        for num, customer_id, order_id, subject, body, _expected in DEV_TICKETS:
            existing = db.execute(
                select(Ticket).where(Ticket.ticket_number == num)
            ).scalar_one_or_none()
            if existing is None:
                t = Ticket(
                    ticket_number=num,
                    customer_id=customer_id,
                    order_id=order_id,
                    subject=subject,
                    body=body,
                    status="open",
                    priority="normal",
                )
                db.add(t)
                db.flush()
                db.add(
                    TicketMessage(
                        ticket_id=t.id,
                        kind="inbound",
                        sender_email="dev@example.com",
                        body=body,
                    )
                )
                db.commit()
                db.refresh(t)
                ids.append(t.id)
            else:
                ids.append(existing.id)
    return ids


async def main() -> int:
    settings = get_settings()
    if not settings.gemini_api_key:
        print("GEMINI_API_KEY is not set. Skipping real-model smoke test.", file=sys.stderr)
        return 2

    ticket_ids = ensure_dev_tickets()
    llm = GeminiRESTClient(
        api_key=settings.gemini_api_key,
        model_name=settings.agent_model,
        base_url=settings.gemini_api_base_url,
        rpm_limit=settings.agent_rpm_limit,
    )
    mcp = StreamableHTTPMCPExecutor(
        mcp_url=settings.mcp_url,
        runtime_token=settings.mcp_runtime_token,
    )

    counts: dict[str, int] = {}
    mismatches = 0
    for (num, *_rest, expected), tid in zip(DEV_TICKETS, ticket_ids, strict=True):
        with get_sessionmaker()() as db:
            latest = db.execute(
                select(AgentRun)
                .where(AgentRun.ticket_id == tid)
                .order_by(AgentRun.created_at.desc())
                .limit(1)
            ).scalar_one_or_none()

            if latest is not None and latest.status in (
                "completed",
                "needs_approval",
                "escalated",
                "running",
                "queued",
            ):
                final = latest
                mode = "existing"
            else:
                run = create_run(db, tid)
                claimed = claim_run(db, run.id, worker_id="smoke-worker")
                assert claimed is not None
                final = await run_agent_loop(
                    run_id=run.id,
                    worker_id="smoke-worker",
                    llm_client=llm,
                    mcp_executor=mcp,
                )
                mode = "ran"

        counts[final.status] = counts.get(final.status, 0) + 1
        match = "PASS" if final.status in expected else "DIFF"
        if match == "DIFF":
            mismatches += 1
        print(
            f"{num} | {match} | {mode:<8} | status={final.status:<14} "
            f"| expected={expected} | steps={final.current_step} "
            f"| in={final.total_input_tokens} out={final.total_output_tokens} "
            f"| cost=${final.total_cost_usd} | latency={final.total_latency_ms}ms"
        )

    print(f"\nSummary: {counts} | mismatches={mismatches}")
    return 0 if mismatches == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
