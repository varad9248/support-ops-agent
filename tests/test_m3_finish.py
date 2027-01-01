import socket
import threading
import time
import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import uvicorn
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import func, select, update

from scripts.seed import TCK_2001_ID
from support_ops.agent.approval_executor import APIApprovalExecutor
from support_ops.agent.llm import PlannedFunctionCall
from support_ops.agent.runner import (
    StreamableHTTPMCPExecutor,
    create_run,
    run_worker_once,
)
from support_ops.api.main import app as api_app
from support_ops.config import get_settings
from support_ops.db import get_sessionmaker
from support_ops.mcp.server import build_mcp_asgi_app
from support_ops.models import ApprovalRequest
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "bad_args"),
    [
        ("issue_refund", {"order_ref": "ORD-1001", "amount": "$25", "reason": "bad currency"}),
        ("issue_refund", {"order_ref": "ORD-1001", "amount": "25.004", "reason": "too many decimals"}),
        ("issue_refund", {"order_ref": "ORD-1001", "amount": "0.00", "reason": "zero"}),
        ("issue_refund", {"order_ref": "ORD-1001", "amount": "25.00", "reason": ""}),
        ("issue_refund", {"order_ref": "../bad", "amount": "25.00", "reason": "bad ref"}),
        ("cancel_order", {"order_ref": "ORD-1004", "reason": ""}),
        ("send_external_email", {"subject": "", "body": "hello"}),
    ],
)
async def test_malformed_approval_args_return_invalid_tool_call_without_pausing(
    live_stack: dict[str, str], tool_name: str, bad_args: dict[str, Any]
):
    settings = get_settings()
    mcp_exec = StreamableHTTPMCPExecutor(
        mcp_url=live_stack["mcp_url"], runtime_token=settings.mcp_runtime_token
    )
    llm = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall(tool_name, bad_args)]),
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Asked for valid args."})]),
            _text_turn("Completed without creating invalid approval."),
        ]
    )
    with get_sessionmaker()() as db:
        create_run(db, TCK_2001_ID)

    done = await run_worker_once(worker_id="w-badargs", llm_client=llm, mcp_executor=mcp_exec)
    assert done is not None and done.status == "completed"
    fn_resp = llm.seen_contents[1][-1]["parts"][0]["functionResponse"]["response"]
    assert fn_resp["error"] == "invalid_tool_call"
    with get_sessionmaker()() as db:
        assert db.execute(select(func.count(ApprovalRequest.id))).scalar_one() == 0


@pytest.mark.asyncio
async def test_unknown_outcome_ends_escalated_and_keeps_approval_usable(
    live_stack: dict[str, str],
):
    settings = get_settings()
    mcp_exec = StreamableHTTPMCPExecutor(
        mcp_url=live_stack["mcp_url"], runtime_token=settings.mcp_runtime_token
    )

    class _AlwaysTimeoutExecutor(APIApprovalExecutor):
        async def execute_approved(self, **kwargs):
            return (
                True,
                {
                    "error": "executor_timeout",
                    "retryable": True,
                    "unknown_outcome": True,
                    "message": "Simulated persistent timeout",
                },
                10,
            )

        async def check_approval_status(self, approval_id: str, **kwargs):
            # Still 'approved' -> genuinely unknown outcome
            return {"id": approval_id, "status": "approved", "execution_result": None}

    exec_unknown = _AlwaysTimeoutExecutor(
        api_base_url=live_stack["api_url"],
        executor_token=settings.api_approval_executor_token,
    )
    llm = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("issue_refund", {"order_ref": "ORD-1001", "amount": "25.00", "reason": "damaged"})]),
        ]
    )
    with get_sessionmaker()() as db:
        create_run(db, TCK_2001_ID)

    paused = await run_worker_once(
        worker_id="w-unk1", llm_client=llm, mcp_executor=mcp_exec, approval_executor=exec_unknown
    )
    app_id = paused.pending_approval_call["approval_id"]
    async with httpx.AsyncClient(base_url=live_stack["api_url"], timeout=10.0) as hc:
        await hc.post(f"/approvals/{app_id}/approve", json={"decided_by": "rev"}, headers=_admin_hdrs())

    done = await run_worker_once(
        worker_id="w-unk2", llm_client=llm, mcp_executor=mcp_exec, approval_executor=exec_unknown
    )
    assert done is not None and done.status == "escalated"
    with get_sessionmaker()() as db:
        assert db.get(ApprovalRequest, uuid.UUID(app_id)).status == "approved"


@pytest.mark.asyncio
async def test_expired_unexecuted_approval_and_mcp_runtime_token_refused(
    live_stack: dict[str, str],
):
    settings = get_settings()
    mcp_exec = StreamableHTTPMCPExecutor(
        mcp_url=live_stack["mcp_url"], runtime_token=settings.mcp_runtime_token
    )
    llm = ScriptedLLM(
        [_fc_turn([PlannedFunctionCall("issue_refund", {"order_ref": "ORD-1001", "amount": "25.00", "reason": "late"})])]
    )
    with get_sessionmaker()() as db:
        create_run(db, TCK_2001_ID)

    paused = await run_worker_once(worker_id="w-expref", llm_client=llm, mcp_executor=mcp_exec)
    app_id = paused.pending_approval_call["approval_id"]
    idem_key = paused.pending_approval_call["idempotency_key"]

    async with httpx.AsyncClient(base_url=live_stack["api_url"], timeout=10.0) as hc:
        # MCP_RUNTIME_TOKEN is refused on the FastAPI API
        r_rt = await hc.post(
            "/orders/ORD-1001/refunds",
            json={"ticket_id": str(TCK_2001_ID), "amount": "25.00", "reason": "late"},
            headers={
                "Authorization": f"Bearer {settings.mcp_runtime_token}",
                "X-Approval-Id": app_id,
                "Idempotency-Key": idem_key,
            },
        )
        assert r_rt.status_code in (401, 403)

        # Approve, then expire before execution -> 409 refused!
        await hc.post(f"/approvals/{app_id}/approve", json={"decided_by": "rev"}, headers=_admin_hdrs())
        with get_sessionmaker()() as db:
            db.execute(
                update(ApprovalRequest)
                .where(ApprovalRequest.id == uuid.UUID(app_id))
                .values(expires_at=datetime.now(UTC) - timedelta(minutes=5))
            )
            db.commit()

        r_exp = await hc.post(
            "/orders/ORD-1001/refunds",
            json={"ticket_id": str(TCK_2001_ID), "amount": "25.00", "reason": "late"},
            headers={
                "Authorization": f"Bearer {settings.api_approval_executor_token}",
                "X-Approval-Id": app_id,
                "Idempotency-Key": idem_key,
            },
        )
        assert r_exp.status_code == 409


@pytest.mark.asyncio
async def test_unreachable_otlp_endpoint_does_not_fail_run(live_stack: dict[str, str]):
    settings = get_settings()
    prev = settings.otel_exporter_otlp_endpoint
    settings.otel_exporter_otlp_endpoint = f"http://127.0.0.1:{_free_port()}/v1/traces"
    try:
        mcp_exec = StreamableHTTPMCPExecutor(
            mcp_url=live_stack["mcp_url"], runtime_token=settings.mcp_runtime_token
        )
        llm = ScriptedLLM(
            [
                _fc_turn([PlannedFunctionCall("draft_reply", {"body": "OK despite dead OTLP"})]),
                _text_turn("Done."),
            ]
        )
        with get_sessionmaker()() as db:
            create_run(db, TCK_2001_ID)
        done = await run_worker_once(worker_id="w-otlp", llm_client=llm, mcp_executor=mcp_exec)
        assert done is not None and done.status == "completed"
    finally:
        settings.otel_exporter_otlp_endpoint = prev


@pytest.mark.asyncio
async def test_all_expected_spans_share_one_trace_and_leak_no_secrets(live_stack: dict[str, str]):
    exporter = InMemorySpanExporter()
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    provider = trace.get_tracer_provider()
    if hasattr(provider, "add_span_processor"):
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    else:
        init_tracing(service_name="test-m3-finish", exporter=exporter)

    settings = get_settings()
    mcp_exec = StreamableHTTPMCPExecutor(
        mcp_url=live_stack["mcp_url"], runtime_token=settings.mcp_runtime_token
    )
    approval_exec = APIApprovalExecutor(
        api_base_url=live_stack["api_url"],
        executor_token=settings.api_approval_executor_token,
    )
    llm = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("get_order", {"order_ref": "ORD-1001"})]),
            _fc_turn([PlannedFunctionCall("send_external_email", {"subject": "SecretSubj99", "body": "SecretBody99"})]),
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Rejected email."})]),
            _text_turn("Done."),
        ]
    )
    with get_sessionmaker()() as db:
        create_run(db, TCK_2001_ID)

    paused = await run_worker_once(
        worker_id="w-sp1", llm_client=llm, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    app_id = paused.pending_approval_call["approval_id"]
    async with httpx.AsyncClient(base_url=live_stack["api_url"], timeout=10.0) as hc:
        await hc.post(f"/approvals/{app_id}/reject", json={"decided_by": "rev"}, headers=_admin_hdrs())

    done = await run_worker_once(
        worker_id="w-sp2", llm_client=llm, mcp_executor=mcp_exec, approval_executor=approval_exec
    )
    assert done is not None and done.status == "completed"
    if hasattr(provider, "force_flush"):
        provider.force_flush()

    spans = exporter.get_finished_spans()
    names = {s.name for s in spans}
    for expected in (
        "agent.run",
        "llm.generate",
        "tool.execute",
        "mcp.request",
        "api.request",
        "approval.wait",
    ):
        assert expected in names, f"Missing span {expected!r}; got {sorted(names)}"

    # Every expected span shares the run's single trace_id!
    run_tid = int(done.trace_id, 16)
    relevant = [
        s
        for s in spans
        if s.name in {"agent.run", "llm.generate", "tool.execute", "mcp.request", "api.request", "approval.wait"}
        and s.context.trace_id == run_tid
    ]
    relevant_names = {s.name for s in relevant}
    assert relevant_names >= {
        "agent.run",
        "llm.generate",
        "tool.execute",
        "mcp.request",
        "api.request",
        "approval.wait",
    }, f"Not all spans share trace_id {done.trace_id}; got {sorted(relevant_names)}"

    # THEN check no secrets, tokens, emails, or ticket text appear in ANY span attributes
    for sp in relevant:
        serialized = str(dict(sp.attributes or {}))
        assert settings.api_approval_executor_token not in serialized
        assert settings.api_admin_token not in serialized
        assert settings.api_mcp_token not in serialized
        assert settings.mcp_runtime_token not in serialized
        assert "alice@example.com" not in serialized
        assert "SecretSubj99" not in serialized
        assert "SecretBody99" not in serialized
        assert "sticky spacebar" not in serialized
