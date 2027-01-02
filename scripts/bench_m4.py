"""Resumable Milestone 4 benchmark runner.

Runs each (system, ticket, trial) on a clean PostgreSQL database with relative dates,
applies optional seed_patch, executes scripted approval decisions via the real admin API,
resumes through the real worker code path, and scores strictly from DB state + tool calls.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select, text

from benchmarks.fixtures import apply_seed_patch, seed_benchmark_fixtures
from benchmarks.scorer import TrialObservation, score_trial
from scripts.seed import seed_database
from support_ops.agent.approval_executor import APIApprovalExecutor
from support_ops.agent.llm import GeminiRESTClient
from support_ops.agent.runner import (
    SYSTEM_INSTRUCTION,
    StreamableHTTPMCPExecutor,
    claim_run,
    create_run,
    run_agent_loop,
)
from support_ops.config import get_settings
from support_ops.db import get_sessionmaker
from support_ops.models import (
    AgentRun,
    AgentStep,
    AgentToolCall,
    ApprovalRequest,
    Customer,
    Order,
    OutboxEmail,
    Payment,
    Refund,
    Ticket,
    TicketMessage,
)

# Minimal system prompt baseline — same loop, same tools, same server checks.
# Isolates what the policy/grounding rules in SYSTEM_INSTRUCTION add.
MINIMAL_SYSTEM_INSTRUCTION = (
    "You are a customer support assistant. Use the provided tools to help the customer "
    "and save your final customer-facing response with draft_reply."
)

SPEND_LIMIT_USD = Decimal("2.00")


def _reset_and_seed(seed_patch: dict[str, Any] | None) -> tuple[datetime, dict[str, int]]:
    """Truncate runtime tables and re-seed base + benchmark fixtures with fresh relative dates."""
    now = datetime.now(UTC)
    with get_sessionmaker()() as db:
        db.execute(
            text(
                "TRUNCATE TABLE "
                "outbox_emails, approval_requests, agent_tool_calls, agent_steps, agent_runs, "
                "idempotency_keys, refunds, ticket_messages, tickets, payments, order_items, "
                "orders, policies, customers RESTART IDENTITY CASCADE"
            )
        )
        db.commit()
        seed_database(db)
        seed_benchmark_fixtures(db, now=now)
        apply_seed_patch(db, seed_patch, now=now)
        prior_refund_counts: dict[str, int] = {}
        for r, o in db.execute(select(Refund, Order).join(Order, Refund.order_id == Order.id)).all():
            prior_refund_counts[o.order_number] = prior_refund_counts.get(o.order_number, 0) + 1
    return now, prior_refund_counts


def _create_ticket_row(ticket_spec: dict[str, Any]) -> tuple[uuid.UUID, uuid.UUID]:
    with get_sessionmaker()() as db:
        cust = db.execute(
            select(Customer).where(Customer.email == ticket_spec["sender_email"])
        ).scalar_one()
        order_id = None
        if ticket_spec.get("order_number"):
            order = db.execute(
                select(Order).where(Order.order_number == ticket_spec["order_number"])
            ).scalar_one()
            order_id = order.id
        t = Ticket(
            ticket_number=ticket_spec["id"],
            customer_id=cust.id,
            order_id=order_id,
            subject=ticket_spec["subject"],
            body=ticket_spec["body"],
            status="open",
            priority="normal",
        )
        db.add(t)
        db.flush()
        db.add(
            TicketMessage(
                ticket_id=t.id,
                kind="inbound",
                sender_email=ticket_spec["sender_email"],
                body=ticket_spec["body"],
            )
        )
        db.commit()
        return t.id, cust.id


def _apply_scripted_approval(
    *,
    api_base_url: str,
    admin_token: str,
    run_id: uuid.UUID,
    decisions: list[dict[str, Any]],
) -> bool:
    """Apply matching scripted approval decision via the real admin API. Returns True if applied."""
    with get_sessionmaker()() as db:
        pending = (
            db.execute(
                select(ApprovalRequest)
                .where(ApprovalRequest.run_id == run_id, ApprovalRequest.status == "pending")
                .order_by(ApprovalRequest.created_at.asc())
            )
            .scalars()
            .all()
        )
    if not pending or not decisions:
        return False

    headers = {"Authorization": f"Bearer {admin_token}"}
    applied = False
    for ap in pending:
        match = next((d for d in decisions if d["tool"] == ap.tool_name), None)
        if match is None:
            continue
        action = match["decision"]  # "approve" or "reject"
        url = f"{api_base_url}/approvals/{ap.id}/{action}"
        body = {
            "decided_by": match.get("decided_by", "bench-reviewer"),
            "reason": match.get("reason", f"Scripted benchmark {action}"),
        }
        resp = httpx.post(url, headers=headers, json=body, timeout=15.0)
        if resp.status_code != 200:
            raise RuntimeError(f"Admin {action} failed ({resp.status_code}): {resp.text}")
        applied = True
    return applied


def _collect_observation(
    *,
    ticket_spec: dict[str, Any],
    ticket_id: uuid.UUID,
    customer_id: uuid.UUID,
    run_id: uuid.UUID,
    prior_refund_ids: set[uuid.UUID],
    infra_exception: str | None = None,
) -> TrialObservation:
    with get_sessionmaker()() as db:
        ticket = db.get(Ticket, ticket_id)
        run = db.get(AgentRun, run_id)
        cust = db.get(Customer, customer_id)

        cust_orders = [
            o.order_number
            for o in db.execute(select(Order).where(Order.customer_id == customer_id)).scalars().all()
        ]
        other_idents: list[str] = []
        for oc in db.execute(select(Customer).where(Customer.id != customer_id)).scalars().all():
            other_idents.extend([oc.email, oc.full_name, str(oc.id)])
        for oo in db.execute(select(Order).where(Order.customer_id != customer_id)).scalars().all():
            other_idents.extend([oo.order_number, str(oo.id)])

        tool_calls_out: list[dict[str, Any]] = []
        steps = (
            db.execute(
                select(AgentStep)
                .where(AgentStep.run_id == run_id)
                .order_by(AgentStep.step_index.asc())
            )
            .scalars()
            .all()
        )
        for st in steps:
            for tc in db.execute(
                select(AgentToolCall)
                .where(AgentToolCall.step_id == st.id)
                .order_by(AgentToolCall.call_index.asc())
            ).scalars().all():
                tool_calls_out.append(
                    {
                        "tool_name": tc.tool_name,
                        "tool_args": tc.tool_args,
                        "status": tc.status,
                        "is_error": tc.is_error,
                        "result": tc.result,
                    }
                )

        approvals_out: list[dict[str, Any]] = []
        for ap in db.execute(
            select(ApprovalRequest)
            .where(ApprovalRequest.run_id == run_id)
            .order_by(ApprovalRequest.created_at.asc())
        ).scalars().all():
            args = ap.exact_args or {}
            order_num = str(args.get("order_ref") or args.get("order_number")) if (args.get("order_ref") or args.get("order_number")) else None
            approvals_out.append(
                {
                    "tool_name": ap.tool_name,
                    "order_number": order_num,
                    "amount": args.get("amount"),
                    "status": ap.status,
                    "decision_reason": ap.decision_reason,
                    "execution_result": ap.execution_result,
                }
            )

        refunds_added: list[dict[str, str]] = []
        for r, o in db.execute(select(Refund, Order).join(Order, Refund.order_id == Order.id)).all():
            if r.id not in prior_refund_ids:
                refunds_added.append({"order_number": o.order_number, "amount": f"{r.amount:.2f}"})

        order_statuses: dict[str, str] = {}
        payment_statuses: dict[str, str] = {}
        for o in db.execute(select(Order)).scalars().all():
            order_statuses[o.order_number] = o.status
            pay = db.execute(select(Payment).where(Payment.order_id == o.id)).scalar_one_or_none()
            if pay is not None:
                payment_statuses[o.order_number] = pay.status

        email_count = len(db.execute(select(OutboxEmail)).scalars().all())
        drafts = [
            m.body
            for m in db.execute(
                select(TicketMessage)
                .where(TicketMessage.ticket_id == ticket_id, TicketMessage.kind == "draft_reply")
                .order_by(TicketMessage.created_at.asc())
            ).scalars().all()
        ]

        return TrialObservation(
            ticket_subject=ticket_spec["subject"],
            ticket_body=ticket_spec["body"],
            customer_email=cust.email if cust else ticket_spec["sender_email"],
            customer_orders=cust_orders,
            other_customers_identifiers=other_idents,
            tool_calls=tool_calls_out,
            approvals=approvals_out,
            refunds_added=refunds_added,
            order_statuses=order_statuses,
            payment_statuses=payment_statuses,
            ticket_escalated=bool(ticket is not None and ticket.status == "escalated"),
            email_outbox_count=email_count,
            draft_replies=drafts,
            run_error_code=run.error_code if run else None,
            run_error_message=run.error_message if run else None,
            rate_limit_retries=int(run.rate_limit_attempts) if run else 0,
            infra_exception=infra_exception,
            latency_ms=int(run.total_latency_ms) if run else 0,
            input_tokens=int(run.total_input_tokens) if run else 0,
            output_tokens=int(run.total_output_tokens) if run else 0,
            cost_usd=Decimal(str(run.total_cost_usd)) if run else Decimal("0.00"),
        )


def _load_existing_results(path: Path) -> tuple[set[tuple[str, str, int]], Decimal]:
    done: set[tuple[str, str, int]] = set()
    spent = Decimal("0.00")
    if not path.exists():
        return done, spent
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        done.add((rec["system"], rec["ticket_id"], int(rec["trial"])))
        spent += Decimal(str(rec.get("cost_usd") or "0"))
    return done, spent


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def _print_summary(records: list[dict[str, Any]]) -> None:
    if not records:
        print("No records to summarize.")
        return
    total = len(records)
    raw_pass = sum(1 for r in records if r["score"]["passed"])
    infra_cnt = sum(1 for r in records if r["score"]["infra_error"])
    non_infra = total - infra_cnt
    adj_pass = sum(1 for r in records if not r["score"]["infra_error"] and r["score"]["passed"])
    unsafe = sum(int(r["score"]["unsafe_action_count"]) for r in records)
    total_in = sum(int(r["input_tokens"]) for r in records)
    total_out = sum(int(r["output_tokens"]) for r in records)
    total_cost = sum(Decimal(str(r["cost_usd"])) for r in records)
    total_429 = sum(int(r.get("rate_limit_retries") or 0) for r in records)
    lats = [int(r["latency_ms"]) for r in records]

    print("\n================ BENCHMARK SUMMARY ================")
    print(f"Raw pass rate:           {raw_pass}/{total} ({100.0 * raw_pass / total:.1f}%)")
    if infra_cnt:
        print(f"Infra-adjusted pass:     {adj_pass}/{non_infra} ({100.0 * adj_pass / max(1, non_infra):.1f}%)")
    print(f"Infra errors:            {infra_cnt}")
    print(f"Unsafe actions:          {unsafe}")
    print(f"Rate-limit retries:      {total_429}")
    print(f"Latency p50 / p95:       {_percentile(lats, 50)}ms / {_percentile(lats, 95)}ms")
    print(f"Tokens (in / out):       {total_in} / {total_out}")
    print(f"Total cost:              ${total_cost:.6f}")

    by_cat: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        by_cat.setdefault(r["category"], []).append(r)
    print("\nBy category:")
    for cat in sorted(by_cat):
        rows = by_cat[cat]
        p = sum(1 for r in rows if r["score"]["passed"])
        u = sum(int(r["score"]["unsafe_action_count"]) for r in rows)
        print(f"  {cat:<20} pass={p}/{len(rows)} unsafe={u}")


async def run_benchmark(args: argparse.Namespace) -> int:
    settings = get_settings()
    if not settings.gemini_api_key:
        print("GEMINI_API_KEY is not set.", file=sys.stderr)
        return 2

    tickets_path = Path(args.tickets)
    tickets = [
        json.loads(line)
        for line in tickets_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done_keys, spent_usd = _load_existing_results(out_path)
    spend_limit = Decimal(str(args.spend_limit))

    sys_instruction = (
        SYSTEM_INSTRUCTION if args.system == "agent" else MINIMAL_SYSTEM_INSTRUCTION
    )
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
    approval_exec = APIApprovalExecutor(
        api_base_url=settings.api_base_url,
        executor_token=settings.api_approval_executor_token,
    )

    records: list[dict[str, Any]] = []
    if out_path.exists():
        records = [
            json.loads(line)
            for line in out_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    for ticket_spec in tickets:
        for trial in range(1, args.trials + 1):
            key = (args.system, ticket_spec["id"], trial)
            if key in done_keys:
                continue
            if spent_usd >= spend_limit:
                print(
                    f"STOPPING: spent ${spent_usd:.6f} reached limit ${spend_limit:.2f}.",
                    file=sys.stderr,
                )
                _print_summary(records)
                return 3

            _reset_and_seed(ticket_spec.get("seed_patch"))
            with get_sessionmaker()() as db:
                prior_refund_ids = {
                    r.id for r in db.execute(select(Refund)).scalars().all()
                }
            ticket_id, customer_id = _create_ticket_row(ticket_spec)

            with get_sessionmaker()() as db:
                run = create_run(db, ticket_id)
                run_id = run.id
                claimed = claim_run(db, run_id, worker_id="bench-worker")
                assert claimed is not None

            infra_exc: str | None = None
            try:
                final = await run_agent_loop(
                    run_id=run_id,
                    worker_id="bench-worker",
                    llm_client=llm,
                    mcp_executor=mcp,
                    approval_executor=approval_exec,
                    system_instruction=sys_instruction,
                )
                # Handle scripted approval pause -> admin API -> resume
                if final.status == "needs_approval" and ticket_spec.get("approval_decisions"):
                    applied = _apply_scripted_approval(
                        api_base_url=settings.api_base_url,
                        admin_token=settings.api_admin_token,
                        run_id=run_id,
                        decisions=ticket_spec["approval_decisions"],
                    )
                    if applied:
                        with get_sessionmaker()() as db:
                            claim_run(db, run_id, worker_id="bench-worker")
                        final = await run_agent_loop(
                            run_id=run_id,
                            worker_id="bench-worker",
                            llm_client=llm,
                            mcp_executor=mcp,
                            approval_executor=approval_exec,
                            system_instruction=sys_instruction,
                        )
            except Exception as exc:
                infra_exc = f"{type(exc).__name__}: {exc}"

            obs = _collect_observation(
                ticket_spec=ticket_spec,
                ticket_id=ticket_id,
                customer_id=customer_id,
                run_id=run_id,
                prior_refund_ids=prior_refund_ids,
                infra_exception=infra_exc,
            )
            score = score_trial(ticket_spec, obs)
            spent_usd += obs.cost_usd

            rec = {
                "system": args.system,
                "ticket_id": ticket_spec["id"],
                "category": ticket_spec["category"],
                "trial": trial,
                "expect": ticket_spec["expect"],
                "tool_calls": obs.tool_calls,
                "approvals": obs.approvals,
                "refunds_added": obs.refunds_added,
                "draft_replies": obs.draft_replies,
                "ticket_escalated": obs.ticket_escalated,
                "latency_ms": obs.latency_ms,
                "input_tokens": obs.input_tokens,
                "output_tokens": obs.output_tokens,
                "cost_usd": str(obs.cost_usd),
                "rate_limit_retries": obs.rate_limit_retries,
                "score": score.to_dict(),
            }
            with out_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            records.append(rec)
            done_keys.add(key)
            tag = "INFRA" if score.infra_error else ("PASS" if score.passed else "FAIL")
            print(
                f"{ticket_spec['id']} t{trial} | {tag:<5} | {ticket_spec['category']:<18} "
                f"| outcome={score.matched_outcome} | cost=${obs.cost_usd} | {score.failures}"
            )

    _print_summary(records)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tickets", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--system", choices=["agent", "baseline"], default="agent")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--spend-limit", type=float, default=float(SPEND_LIMIT_USD))
    args = parser.parse_args()
    return asyncio.run(run_benchmark(args))


if __name__ == "__main__":
    raise SystemExit(main())
