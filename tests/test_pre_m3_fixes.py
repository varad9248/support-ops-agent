import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from scripts.dev_tickets import DEV_TICKETS
from scripts.seed import TCK_2001_ID, TCK_2004_ID
from support_ops.agent.llm import GeminiRESTClient, LLMError, ModelTurn, PlannedFunctionCall
from support_ops.agent.runner import (
    StreamableHTTPMCPExecutor,
    _detect_stuck_loop,
    claim_run,
    create_run,
    resume_from_approval,
    run_agent_loop,
    run_worker_once,
)
from support_ops.db import get_sessionmaker
from support_ops.models import AgentRun, AgentStep, AgentToolCall
from tests.test_agent_loop import FakeMCP, ScriptedLLM, _fc_turn, _text_turn


def _dead_port_url() -> str:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}/mcp"


@pytest.mark.asyncio
async def test_mcp_executor_handles_down_server_and_worker_loop_survives():
    dead_url = _dead_port_url()
    executor = StreamableHTTPMCPExecutor(mcp_url=dead_url, runtime_token="test-token")

    # call_tool against a server that is actually down returns retryable error (not ExceptionGroup)
    is_err, payload, _ = await executor.call_tool(
        tool_name="get_order",
        arguments={"order_ref": "ORD-1001"},
        ticket_id=str(TCK_2001_ID),
        idempotency_key="down-server-key",
        timeout_seconds=2.0,
    )
    assert is_err is True
    assert payload["retryable"] is True
    assert payload["error"] in {"mcp_connection_error", "tool_timeout"}

    # list_tools against a server that is actually down raises retryable MCPConnectionError
    with pytest.raises(Exception) as exc_info:
        await executor.list_tools()
    assert not isinstance(exc_info.value, BaseExceptionGroup)

    # Worker loop survives a failed run and processes the next queued run
    with get_sessionmaker()() as db:
        bad_run = create_run(db, TCK_2001_ID)
        good_run = create_run(db, TCK_2004_ID)

    class _BoomOnceLLM:
        model_name = "boom-llm"

        async def generate(self, **kwargs):
            raise RuntimeError("unexpected boom")

    r1 = await run_worker_once(
        worker_id="w-survive", llm_client=_BoomOnceLLM(), mcp_executor=FakeMCP()
    )
    assert r1 is not None and r1.id == bad_run.id and r1.status == "failed"

    llm_ok = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Second run OK"})]),
            _text_turn("Completed."),
        ]
    )
    r2 = await run_worker_once(worker_id="w-survive", llm_client=llm_ok, mcp_executor=FakeMCP())
    assert r2 is not None and r2.id == good_run.id and r2.status == "completed"


@pytest.mark.asyncio
async def test_needs_approval_commits_step_and_run_atomically():
    # Verify that if lease is lost right before needs_approval commit, neither step nor run
    # ends up partially committed as needs_approval.
    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "worker-1")

    llm = ScriptedLLM(
        [
            _fc_turn(
                [
                    PlannedFunctionCall(
                        "issue_refund",
                        {"order_ref": "ORD-1001", "amount": "20.00", "reason": "damaged"},
                    )
                ]
            )
        ]
    )

    class _StealLeaseMCP(FakeMCP):
        async def list_tools(self):
            # Steal the lease right before the step is finalized as needs_approval
            tools = await super().list_tools()
            with get_sessionmaker()() as db:
                db.execute(
                    update(AgentRun).where(AgentRun.id == run.id).values(worker_id="other-worker")
                )
                db.commit()
            return tools

    with pytest.raises(Exception):
        await run_agent_loop(
            run_id=run.id, worker_id="worker-1", llm_client=llm, mcp_executor=_StealLeaseMCP()
        )

    # Also verify normal needs_approval commits step + tool_call + run atomically in one step
    with get_sessionmaker()() as db:
        run2 = create_run(db, TCK_2004_ID)
        claim_run(db, run2.id, "worker-2")

    paused = await run_agent_loop(
        run_id=run2.id,
        worker_id="worker-2",
        llm_client=ScriptedLLM(
            [
                _fc_turn(
                    [
                        PlannedFunctionCall(
                            "issue_refund",
                            {"order_ref": "ORD-1005", "amount": "20.00", "reason": "damaged"},
                        )
                    ]
                )
            ]
        ),
        mcp_executor=FakeMCP(),
    )
    assert paused.status == "needs_approval"
    with get_sessionmaker()() as db:
        step = db.execute(select(AgentStep).where(AgentStep.run_id == run2.id)).scalar_one()
        assert step.phase == "needs_approval"


@pytest.mark.asyncio
async def test_resume_from_approval_rejected_gives_every_call_a_function_response():
    llm = ScriptedLLM(
        [
            _fc_turn(
                [
                    PlannedFunctionCall("get_order", {"order_ref": "ORD-1001"}),
                    PlannedFunctionCall(
                        "issue_refund",
                        {"order_ref": "ORD-1001", "amount": "25.00", "reason": "damaged"},
                    ),
                    PlannedFunctionCall("draft_reply", {"body": "Refund approved"}),
                ]
            ),
            # After rejection resume, model receives functionResponses for ALL 3 calls, then saves draft.
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Sorry, refund rejected."})]),
            _text_turn("Done after rejection."),
        ]
    )
    mcp = FakeMCP()

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "w1")

    paused = await run_agent_loop(run_id=run.id, worker_id="w1", llm_client=llm, mcp_executor=mcp)
    assert paused.status == "needs_approval"

    with get_sessionmaker()() as db:
        requeued = resume_from_approval(db, run.id, decision="rejected")
        assert requeued.status == "queued"
        claim_run(db, run.id, "w2")

    final = await run_agent_loop(run_id=run.id, worker_id="w2", llm_client=llm, mcp_executor=mcp)
    assert final.status == "completed"

    # Model's next turn after rejection MUST contain functionResponses for ALL 3 calls in order.
    fn_parts = llm.seen_contents[1][-1]["parts"]
    assert [p["functionResponse"]["name"] for p in fn_parts] == [
        "get_order",
        "issue_refund",
        "draft_reply",
    ]
    assert fn_parts[1]["functionResponse"]["response"]["error"] == "approval_rejected"
    assert fn_parts[2]["functionResponse"]["response"]["error"] == "skipped_due_to_rejection"


@pytest.mark.asyncio
async def test_resume_applies_successful_escalate_ticket_from_observed_state():
    # Simulate a crash right AFTER escalate_ticket was saved as observed (phase=tool_observed),
    # BEFORE AgentRun.status was finalized to 'escalated'.
    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        step = AgentStep(
            run_id=run.id,
            step_index=1,
            phase="tool_observed",
            model_name="fake",
            model_response_raw={"role": "model", "parts": [{"text": "escalating"}]},
        )
        db.add(step)
        db.flush()
        db.add(
            AgentToolCall(
                step_id=step.id,
                run_id=run.id,
                call_index=0,
                tool_name="escalate_ticket",
                tool_args={"reason": "needs human", "priority": "high"},
                idempotency_key=f"esc-resume-{run.id}",
                requires_approval=False,
                status="observed",
                is_error=False,
                result={"status": "escalated"},
            )
        )
        run.current_step = 1
        db.commit()
        claim_run(db, run.id, "w-resume")

    # LLM has NO turns; resumed worker must finalize as 'escalated' without calling LLM or MCP!
    llm = ScriptedLLM([])
    mcp = FakeMCP()
    final = await run_agent_loop(run_id=run.id, worker_id="w-resume", llm_client=llm, mcp_executor=mcp)
    assert final.status == "escalated"
    assert final.escalation_reason == "needs human"
    assert len(llm.seen_contents) == 0
    assert len(mcp.calls) == 0


def test_stuck_detection_only_counts_consecutive_identical_failures():
    # Step 1: fail get_order(ORD-1001)
    # Step 2: succeed draft_reply(...)  <-- breaks the consecutive streak!
    # Step 3: fail get_order(ORD-1001)
    s1 = AgentStep(
        step_index=1,
        phase="tool_observed",
        model_name="fake",
        tool_calls=[
            AgentToolCall(
                call_index=0,
                tool_name="get_order",
                tool_args={"order_ref": "ORD-1001"},
                idempotency_key="k1",
                status="observed",
                is_error=True,
            )
        ],
    )
    s2 = AgentStep(
        step_index=2,
        phase="tool_observed",
        model_name="fake",
        tool_calls=[
            AgentToolCall(
                call_index=0,
                tool_name="draft_reply",
                tool_args={"body": "ok"},
                idempotency_key="k2",
                status="observed",
                is_error=False,
            )
        ],
    )
    s3 = AgentStep(
        step_index=3,
        phase="tool_observed",
        model_name="fake",
        tool_calls=[
            AgentToolCall(
                call_index=0,
                tool_name="get_order",
                tool_args={"order_ref": "ORD-1001"},
                idempotency_key="k3",
                status="observed",
                is_error=True,
            )
        ],
    )
    assert _detect_stuck_loop([s1, s2, s3]) is None


@pytest.mark.asyncio
async def test_gemini_client_uses_header_key_and_catches_transport_error(monkeypatch):
    captured: dict[str, Any] = {}

    class _FakeTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            captured["headers"] = dict(request.headers)
            captured["url"] = str(request.url)
            raise httpx.RemoteProtocolError("protocol drop", request=request)

    orig_async_client = httpx.AsyncClient

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = _FakeTransport()
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _patched_client)

    client = GeminiRESTClient(api_key="super-secret-key", model_name="gemini-3.5-flash-lite")
    with pytest.raises(LLMError) as exc_info:
        await client.generate(
            system_instruction="sys",
            contents=[],
            tools=[],
            timeout_seconds=5.0,
        )
    assert exc_info.value.retryable is True
    assert exc_info.value.error_code == "model_connection_error"
    assert "super-secret-key" not in captured["url"]
    assert captured["headers"].get("x-goog-api-key") == "super-secret-key"


def test_dev_tickets_have_expected_outcomes():
    assert len(DEV_TICKETS) == 20
    for row in DEV_TICKETS:
        # (num, customer_id, order_id, subject, body, expected_statuses)
        assert len(row) == 6
        assert isinstance(row[5], tuple) and len(row[5]) >= 1
