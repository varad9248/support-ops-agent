import asyncio
import socket
import threading
import time
import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
import uvicorn
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import func, select, update

from scripts.seed import ORD_1001_ID, ORD_1005_ID, TCK_2001_ID, TCK_2004_ID
from support_ops.agent.approval_executor import APIApprovalExecutor
from support_ops.agent.llm import PlannedFunctionCall
from support_ops.agent.runner import (
    StreamableHTTPMCPExecutor,
    create_run,
    expire_pending_approvals,
    run_worker_once,
)
from support_ops.api.main import app as api_app
from support_ops.config import Settings, get_settings, validate_startup_secrets
from support_ops.db import get_sessionmaker
from support_ops.mcp.server import build_mcp_asgi_app
from support_ops.models import AgentRun, AgentToolCall, ApprovalRequest, OutboxEmail, Refund
from support_ops.tracing import init_tracing
from tests.test_agent_loop import ScriptedLLM, _fc_turn, _text_turn


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_uvicorn(asgi_app: Any, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    server = uvicorn.Server(uvicorn.Config(asgi_app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started
    return server, thread


@pytest.fixture(scope="module")
def live_stack() -> Generator[dict[str, str], None, None]:
    api_port = _free_port()
    mcp_port = _free_port()
    settings = get_settings()
    prev_api = settings.api_base_url
    settings.api_base_url = f"http://127.0.0.1:{api_port}"

    api_srv, api_thr = _run_uvicorn(api_app, api_port)
    mcp_srv, mcp_thr = _run_uvicorn(build_mcp_asgi_app(host="127.0.0.1"), mcp_port)
    try:
        yield {
            "api_url": f"http://127.0.0.1:{api_port}",
            "mcp_url": f"http://127.0.0.1:{mcp_port}/mcp",
        }
    finally:
        mcp_srv.should_exit = True
        api_srv.should_exit = True
        mcp_thr.join(timeout=5)
        api_thr.join(timeout=5)
        settings.api_base_url = prev_api


def _admin_hdrs() -> dict[str, str]:
    return {"Authorization": f"Bearer {get_settings().api_admin_token}"}


def _exec_hdrs(approval_id: str | None = None, idem_key: str | None = None) -> dict[str, str]:
    h = {"Authorization": f"Bearer {get_settings().api_approval_executor_token}"}
    if approval_id is not None:
        h["X-Approval-Id"] = approval_id
    if idem_key is not None:
        h["Idempotency-Key"] = idem_key
    return h


def test_executor_token_must_be_distinct():
    with pytest.raises(RuntimeError, match="API_APPROVAL_EXECUTOR_TOKEN must not match"):
        validate_startup_secrets(
            Settings(
                env="test",
                api_admin_token="dup-tok",
                api_approval_executor_token="dup-tok",
            )
        )


@pytest.mark.asyncio
async def test_refused_without_approval_wrong_hash_reused_expired_and_mcp_token(
    live_stack: dict[str, str],
):
    api_url = live_stack["api_url"]
    mcp_url = live_stack["mcp_url"]
    settings = get_settings()

    llm = ScriptedLLM(
        [
            _fc_turn(
                [
                    PlannedFunctionCall(
                        "issue_refund",
                        {"order_ref": "ORD-1001", "amount": "25", "reason": "sticky key"},
                    )
                ]
            ),
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Refund processed."})]),
            _text_turn("Done."),
        ]
    )
    mcp_exec = StreamableHTTPMCPExecutor(mcp_url=mcp_url, runtime_token=settings.mcp_runtime_token)
    approval_exec = APIApprovalExecutor(
        api_base_url=api_url, executor_token=settings.api_approval_executor_token
    )

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)

    # Pause creates ApprovalRequest in the SAME transaction!
    paused = await run_worker_once(
        worker_id="w1", llm_client=llm, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    assert paused is not None and paused.status == "needs_approval"
    approval_id = paused.pending_approval_call["approval_id"]
    idem_key = paused.pending_approval_call["idempotency_key"]

    async with httpx.AsyncClient(base_url=api_url, timeout=10.0) as hc:
        # 1. Agent's own MCP token -> 403
        r_mcp = await hc.post(
            "/orders/ORD-1001/refunds",
            json={"ticket_id": str(TCK_2001_ID), "amount": "25.00", "reason": "sticky key"},
            headers={
                "Authorization": f"Bearer {settings.api_mcp_token}",
                "X-Approval-Id": approval_id,
                "Idempotency-Key": idem_key,
            },
        )
        assert r_mcp.status_code == 403

        # 2. Executor token WITHOUT approval header -> 403
        r_no_app = await hc.post(
            "/orders/ORD-1001/refunds",
            json={"ticket_id": str(TCK_2001_ID), "amount": "25.00", "reason": "sticky key"},
            headers=_exec_hdrs(idem_key=idem_key),
        )
        assert r_no_app.status_code == 403

        # 3. Approve via admin endpoint (concurrent double-approve: 1 succeeds, 1 gets 409)
        a1, a2 = await asyncio.gather(
            hc.post(
                f"/approvals/{approval_id}/approve",
                json={"decided_by": "reviewer-1", "reason": "looks good"},
                headers=_admin_hdrs(),
            ),
            hc.post(
                f"/approvals/{approval_id}/approve",
                json={"decided_by": "reviewer-2", "reason": "me too"},
                headers=_admin_hdrs(),
            ),
        )
        assert sorted([a1.status_code, a2.status_code]) == [200, 409]

        # 4. Changed arguments (amount 30.00 != 25.00) -> 403 hash mismatch, approval stays approved!
        r_changed = await hc.post(
            "/orders/ORD-1001/refunds",
            json={"ticket_id": str(TCK_2001_ID), "amount": "30.00", "reason": "sticky key"},
            headers=_exec_hdrs(approval_id=approval_id, idem_key=idem_key),
        )
        assert r_changed.status_code == 403

        # 5. Canonical match ("25" vs "25.00") succeeds!
        r_ok = await hc.post(
            "/orders/ORD-1001/refunds",
            json={"ticket_id": str(TCK_2001_ID), "amount": "25.00", "reason": "sticky key"},
            headers=_exec_hdrs(approval_id=approval_id, idem_key=idem_key),
        )
        assert r_ok.status_code == 201
        assert r_ok.json()["amount"] == "25.00"

        # 6. Expire the approval AFTER execution, then replay SAME key+hash+ticket -> STILL replays 201!
        with get_sessionmaker()() as db:
            db.execute(
                update(ApprovalRequest)
                .where(ApprovalRequest.id == uuid.UUID(approval_id))
                .values(expires_at=datetime.now(UTC) - timedelta(hours=1))
            )
            db.commit()

        r_replay = await hc.post(
            "/orders/ORD-1001/refunds",
            json={"ticket_id": str(TCK_2001_ID), "amount": "25.00", "reason": "sticky key"},
            headers=_exec_hdrs(approval_id=approval_id, idem_key=idem_key),
        )
        assert r_replay.status_code == 201
        assert r_replay.headers.get("X-Idempotency-Replay") == "true"
        assert r_replay.json()["id"] == r_ok.json()["id"]

        # 7. Reusing the executed approval with a NEW idempotency key -> 403 binding mismatch!
        r_reuse = await hc.post(
            "/orders/ORD-1001/refunds",
            json={"ticket_id": str(TCK_2001_ID), "amount": "25.00", "reason": "sticky key"},
            headers=_exec_hdrs(approval_id=approval_id, idem_key="brand-new-key"),
        )
        assert r_reuse.status_code == 403

    with get_sessionmaker()() as db:
        assert db.execute(select(func.count(Refund.id))).scalar_one() == 1


@pytest.mark.asyncio
async def test_reject_and_expiry_and_business_recheck_rollback(live_stack: dict[str, str]):
    api_url = live_stack["api_url"]
    mcp_url = live_stack["mcp_url"]
    settings = get_settings()
    mcp_exec = StreamableHTTPMCPExecutor(mcp_url=mcp_url, runtime_token=settings.mcp_runtime_token)
    approval_exec = APIApprovalExecutor(
        api_base_url=api_url, executor_token=settings.api_approval_executor_token
    )

    # A. Reject send_external_email -> zero outbox rows, clear approval_rejected to model
    llm_rej = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("send_external_email", {"subject": "Hi", "body": "Test"})]),
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Email was not approved."})]),
            _text_turn("Completed after rejection."),
        ]
    )
    with get_sessionmaker()() as db:
        run_rej = create_run(db, TCK_2001_ID)

    paused_rej = await run_worker_once(
        worker_id="w-rej", llm_client=llm_rej, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    app_id_rej = paused_rej.pending_approval_call["approval_id"]

    async with httpx.AsyncClient(base_url=api_url, timeout=10.0) as hc:
        r_rej = await hc.post(
            f"/approvals/{app_id_rej}/reject",
            json={"decided_by": "ops-lead", "reason": "needs edits"},
            headers=_admin_hdrs(),
        )
        assert r_rej.status_code == 200
        assert r_rej.json()["status"] == "rejected"

    done_rej = await run_worker_once(
        worker_id="w-rej2", llm_client=llm_rej, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    assert done_rej is not None and done_rej.status == "completed"
    assert llm_rej.seen_contents[1][-1]["parts"][0]["functionResponse"]["response"]["error"] == "approval_rejected"
    with get_sessionmaker()() as db:
        assert db.execute(select(func.count(OutboxEmail.id))).scalar_one() == 0

    # B. Expiry sweep requeues untouched approval with approval_expired result
    llm_exp = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("cancel_order", {"order_ref": "ORD-1004", "reason": "mistake"})]),
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Approval expired."})]),
            _text_turn("Completed after expiry."),
        ]
    )
    with get_sessionmaker()() as db:
        run_exp = create_run(db, TCK_2004_ID)

    paused_exp = await run_worker_once(
        worker_id="w-exp", llm_client=llm_exp, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    app_id_exp = paused_exp.pending_approval_call["approval_id"]
    with get_sessionmaker()() as db:
        db.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.id == uuid.UUID(app_id_exp))
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=5))
        )
        db.commit()
        assert expire_pending_approvals(db) == 1

    done_exp = await run_worker_once(
        worker_id="w-exp2", llm_client=llm_exp, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    assert done_exp is not None and done_exp.status == "completed"
    assert llm_exp.seen_contents[1][-1]["parts"][0]["functionResponse"]["response"]["error"] == "approval_expired"

    # C. Business rule recheck failure rolls back business write but commits execution_failed
    llm_cap = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("issue_refund", {"order_ref": "ORD-1005", "amount": "150.00", "reason": "cracked"})]),
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Cap exceeded."})]),
            _text_turn("Completed after cap failure."),
        ]
    )
    with get_sessionmaker()() as db:
        run_cap = create_run(db, TCK_2004_ID)

    paused_cap = await run_worker_once(
        worker_id="w-cap", llm_client=llm_cap, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    app_id_cap = paused_cap.pending_approval_call["approval_id"]
    async with httpx.AsyncClient(base_url=api_url, timeout=10.0) as hc:
        # Someone else refunds $150 first -> total with approval would be $300 > $250 cap!
        r_pre = await hc.post(
            "/orders/ORD-1005/refunds",
            json={"ticket_id": str(TCK_2004_ID), "amount": "150.00", "reason": "concurrent admin refund"},
            headers={**_admin_hdrs(), "Idempotency-Key": "pre-refund-cap"},
        )
        assert r_pre.status_code == 201
        await hc.post(
            f"/approvals/{app_id_cap}/approve",
            json={"decided_by": "ops-lead"},
            headers=_admin_hdrs(),
        )

    done_cap = await run_worker_once(
        worker_id="w-cap2", llm_client=llm_cap, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    assert done_cap is not None and done_cap.status == "completed"
    with get_sessionmaker()() as db:
        app_row = db.get(ApprovalRequest, uuid.UUID(app_id_cap))
        assert app_row.status == "execution_failed"
        total_ord_1005 = db.execute(
            select(func.coalesce(func.sum(Refund.amount), Decimal("0.00"))).where(
                Refund.order_id == ORD_1005_ID
            )
        ).scalar_one()
        assert total_ord_1005 == Decimal("150.00")


@pytest.mark.asyncio
async def test_real_timeout_after_api_commits_recovers_via_status_endpoint(
    live_stack: dict[str, str],
):
    api_url = live_stack["api_url"]
    mcp_url = live_stack["mcp_url"]
    settings = get_settings()
    mcp_exec = StreamableHTTPMCPExecutor(mcp_url=mcp_url, runtime_token=settings.mcp_runtime_token)

    class _TimeoutAfterCommitExecutor(APIApprovalExecutor):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.first_call = True

        async def execute_approved(self, **kwargs):
            if self.first_call:
                self.first_call = False
                # Execute for REAL against the API so PostgreSQL commits, then simulate lost response timeout!
                is_err, data, _ = await super().execute_approved(**kwargs)
                assert is_err is False
                return (
                    True,
                    {
                        "error": "executor_timeout",
                        "retryable": True,
                        "unknown_outcome": True,
                        "message": "Simulated timeout after API commit",
                    },
                    50,
                )
            return await super().execute_approved(**kwargs)

    exec_timeout = _TimeoutAfterCommitExecutor(
        api_base_url=api_url, executor_token=settings.api_approval_executor_token
    )
    llm = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("issue_refund", {"order_ref": "ORD-1001", "amount": "25.00", "reason": "timeout test"})]),
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Refund confirmed."})]),
            _text_turn("Completed after status recovery."),
        ]
    )
    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)

    paused = await run_worker_once(
        worker_id="w-to1", llm_client=llm, mcp_executor=mcp_exec, approval_executor=exec_timeout
    )
    app_id = paused.pending_approval_call["approval_id"]
    async with httpx.AsyncClient(base_url=api_url, timeout=10.0) as hc:
        r_app = await hc.post(
            f"/approvals/{app_id}/approve",
            json={"decided_by": "reviewer"},
            headers=_admin_hdrs(),
        )
        assert r_app.status_code == 200

    done = await run_worker_once(
        worker_id="w-to2", llm_client=llm, mcp_executor=mcp_exec, approval_executor=exec_timeout
    )
    assert done is not None and done.status == "completed"
    # Exactly ONE refund committed despite the simulated lost-response timeout!
    with get_sessionmaker()() as db:
        assert db.execute(select(func.count(Refund.id))).scalar_one() == 1
        app_row = db.get(ApprovalRequest, uuid.UUID(app_id))
        assert app_row.status == "executed"


@pytest.mark.asyncio
async def test_tracing_single_trace_across_pause_and_resume_no_secrets(live_stack: dict[str, str]):
    exporter = InMemorySpanExporter()
    init_tracing(service_name="test-support-ops", exporter=exporter)

    api_url = live_stack["api_url"]
    mcp_url = live_stack["mcp_url"]
    settings = get_settings()
    mcp_exec = StreamableHTTPMCPExecutor(mcp_url=mcp_url, runtime_token=settings.mcp_runtime_token)
    approval_exec = APIApprovalExecutor(
        api_base_url=api_url, executor_token=settings.api_approval_executor_token
    )
    llm = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("send_external_email", {"subject": "SecretSubject", "body": "SecretBody"})]),
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Done."})]),
            _text_turn("Done."),
        ]
    )
    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)

    paused = await run_worker_once(
        worker_id="w-tr1", llm_client=llm, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    assert paused.trace_id is not None
    app_id = paused.pending_approval_call["approval_id"]

    async with httpx.AsyncClient(base_url=api_url, timeout=10.0) as hc:
        await hc.post(
            f"/approvals/{app_id}/reject",
            json={"decided_by": "reviewer"},
            headers=_admin_hdrs(),
        )

    done = await run_worker_once(
        worker_id="w-tr2", llm_client=llm, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    assert done.trace_id == paused.trace_id

    # Force flush spans from BatchSpanProcessor
    from opentelemetry import trace
    trace.get_tracer_provider().force_flush()
    spans = exporter.get_finished_spans()
    for sp in spans:
        attrs = dict(sp.attributes or {})
        serialized = str(attrs)
        assert settings.api_approval_executor_token not in serialized
        assert settings.api_admin_token not in serialized
        assert settings.api_mcp_token not in serialized
        assert "alice@example.com" not in serialized
