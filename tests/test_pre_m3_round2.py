from typing import Any

import httpx
import pytest
from mcp.shared.exceptions import MCPError
from sqlalchemy import select

from scripts.seed import TCK_2001_ID, TCK_2004_ID
from support_ops.agent.llm import PlannedFunctionCall
from support_ops.agent.runner import (
    MCPConnectionError,
    StreamableHTTPMCPExecutor,
    claim_run,
    create_run,
    resume_from_approval,
    run_agent_loop,
)
from support_ops.db import get_sessionmaker
from support_ops.models import AgentStep, AgentToolCall
from tests.test_agent_loop import FakeMCP, ScriptedLLM, _fc_turn, _text_turn


@pytest.mark.asyncio
async def test_multiple_successful_escalate_ticket_calls_do_not_crash():
    # Two observed successful escalate_ticket calls on the same run must finalize cleanly
    # instead of raising MultipleResultsFound.
    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        s1 = AgentStep(
            run_id=run.id,
            step_index=1,
            phase="tool_observed",
            model_name="fake",
            model_response_raw={"role": "model", "parts": [{"text": "esc1"}]},
        )
        db.add(s1)
        db.flush()
        db.add(
            AgentToolCall(
                step_id=s1.id,
                run_id=run.id,
                call_index=0,
                tool_name="escalate_ticket",
                tool_args={"reason": "first reason"},
                idempotency_key=f"multi-esc-1-{run.id}",
                status="observed",
                is_error=False,
                result={"status": "escalated"},
            )
        )
        s2 = AgentStep(
            run_id=run.id,
            step_index=2,
            phase="tool_observed",
            model_name="fake",
            model_response_raw={"role": "model", "parts": [{"text": "esc2"}]},
        )
        db.add(s2)
        db.flush()
        db.add(
            AgentToolCall(
                step_id=s2.id,
                run_id=run.id,
                call_index=0,
                tool_name="escalate_ticket",
                tool_args={"reason": "second reason"},
                idempotency_key=f"multi-esc-2-{run.id}",
                status="observed",
                is_error=False,
                result={"status": "escalated"},
            )
        )
        run.current_step = 2
        db.commit()
        claim_run(db, run.id, "w1")

    final = await run_agent_loop(
        run_id=run.id, worker_id="w1", llm_client=ScriptedLLM([]), mcp_executor=FakeMCP()
    )
    assert final.status == "escalated"


@pytest.mark.asyncio
async def test_after_successful_escalate_no_further_calls_and_no_approval_pause():
    llm = ScriptedLLM(
        [
            _fc_turn(
                [
                    PlannedFunctionCall("escalate_ticket", {"reason": "escalate now"}),
                    PlannedFunctionCall(
                        "issue_refund",
                        {"order_ref": "ORD-1001", "amount": "25.00", "reason": "should not pause"},
                    ),
                    PlannedFunctionCall("draft_reply", {"body": "should not run"}),
                ]
            )
        ]
    )
    mcp = FakeMCP()

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "w1")

    final = await run_agent_loop(run_id=run.id, worker_id="w1", llm_client=llm, mcp_executor=mcp)
    assert final.status == "escalated"
    # After escalate_ticket, draft_reply is allowed for a holding reply, but issue_refund is blocked!
    assert [c[0] for c in mcp.calls] == ["escalate_ticket", "draft_reply"]


@pytest.mark.asyncio
async def test_mcp_http_errors_retry_5xx_and_fail_fast_on_401_403(monkeypatch):
    import support_ops.agent.runner as runner_mod

    def _make_fake_streamable(status_code: int):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _fake_client(url, http_client=None):
            req = httpx.Request("POST", url)
            resp = httpx.Response(status_code, request=req)
            err = httpx.HTTPStatusError(f"HTTP {status_code}", request=req, response=resp)
            raise ExceptionGroup("mcp taskgroup error", [err])
            yield  # pragma: no cover

        return _fake_client

    executor = StreamableHTTPMCPExecutor(mcp_url="http://localhost:8001/mcp", runtime_token="tok")

    # 503 -> retryable=True
    monkeypatch.setattr(runner_mod, "streamable_http_client", _make_fake_streamable(503))
    is_err, payload, _ = await executor.call_tool(
        tool_name="get_order",
        arguments={"order_ref": "ORD-1001"},
        ticket_id=str(TCK_2001_ID),
        idempotency_key="http-503",
        timeout_seconds=5.0,
    )
    assert is_err is True
    assert payload["retryable"] is True

    with pytest.raises(MCPConnectionError) as exc503:
        await executor.list_tools()
    assert exc503.value.retryable is True

    # 401 -> retryable=False, clear auth error
    monkeypatch.setattr(runner_mod, "streamable_http_client", _make_fake_streamable(401))
    is_err, payload, _ = await executor.call_tool(
        tool_name="get_order",
        arguments={"order_ref": "ORD-1001"},
        ticket_id=str(TCK_2001_ID),
        idempotency_key="http-401",
        timeout_seconds=5.0,
    )
    assert is_err is True
    assert payload["retryable"] is False
    assert payload["error"] == "mcp_auth_error"

    with pytest.raises(MCPConnectionError) as exc401:
        await executor.list_tools()
    assert exc401.value.retryable is False
    assert exc401.value.error_code == "mcp_auth_error"

    # 403 -> retryable=False, clear auth error
    monkeypatch.setattr(runner_mod, "streamable_http_client", _make_fake_streamable(403))
    with pytest.raises(MCPConnectionError) as exc403:
        await executor.list_tools()
    assert exc403.value.retryable is False
    assert exc403.value.error_code == "mcp_auth_error"


@pytest.mark.asyncio
async def test_function_call_id_sent_back_in_function_response():
    turn = _fc_turn(
        [PlannedFunctionCall("draft_reply", {"body": "Reply with call id"}, call_id="call-xyz-123")]
    )
    # Include the id in raw_content as Gemini does.
    turn.raw_content["parts"][0]["functionCall"]["id"] = "call-xyz-123"

    llm = ScriptedLLM([turn, _text_turn("All done.")])
    mcp = FakeMCP()

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "w1")

    final = await run_agent_loop(run_id=run.id, worker_id="w1", llm_client=llm, mcp_executor=mcp)
    assert final.status == "completed"
    fn_resp = llm.seen_contents[1][-1]["parts"][0]["functionResponse"]
    assert fn_resp.get("id") == "call-xyz-123"


@pytest.mark.asyncio
async def test_resume_from_approval_approved_executes_stored_call_without_inventing_result():
    llm = ScriptedLLM(
        [
            _fc_turn(
                [
                    PlannedFunctionCall(
                        "issue_refund",
                        {"order_ref": "ORD-1001", "amount": "25.00", "reason": "damaged"},
                    ),
                    PlannedFunctionCall("draft_reply", {"body": "Refund issued!"}),
                ]
            ),
            _text_turn("Completed after approved refund."),
        ]
    )
    mcp = FakeMCP()
    approved_calls: list[tuple[str, dict[str, Any], str]] = []

    class _ApprovalExec(FakeMCP):
        async def call_tool(
            self,
            *,
            tool_name: str,
            arguments: dict[str, Any],
            ticket_id: str,
            idempotency_key: str,
            timeout_seconds: float,
        ) -> tuple[bool, dict[str, Any], int]:
            approved_calls.append((tool_name, arguments, idempotency_key))
            return False, {"refund_id": "ref-real-123", "amount": arguments["amount"]}, 7

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2004_ID)
        claim_run(db, run.id, "w1")

    paused = await run_agent_loop(run_id=run.id, worker_id="w1", llm_client=llm, mcp_executor=mcp)
    assert paused.status == "needs_approval"
    saved_key = paused.pending_approval_call["idempotency_key"]

    with get_sessionmaker()() as db:
        requeued = resume_from_approval(db, run.id, decision="approved")
        assert requeued.status == "queued"
        # MUST NOT have invented a result!
        pending_tc = db.execute(
            select(AgentToolCall).where(
                AgentToolCall.run_id == run.id,
                AgentToolCall.tool_name == "issue_refund",
            )
        ).scalar_one()
        assert pending_tc.result is None
        assert pending_tc.status == "approved_pending_execution"
        claim_run(db, run.id, "w2")

    final = await run_agent_loop(
        run_id=run.id,
        worker_id="w2",
        llm_client=llm,
        mcp_executor=mcp,
        approval_executor=_ApprovalExec(),
    )
    assert final.status == "completed"
    # Stored call was actually executed with exact stored args and idempotency key!
    assert len(approved_calls) == 1
    assert approved_calls[0] == (
        "issue_refund",
        {"order_ref": "ORD-1001", "amount": "25.00", "reason": "damaged"},
        saved_key,
    )
    # Subsequent skipped call (draft_reply) ran after it
    assert [c[0] for c in mcp.calls] == ["draft_reply"]
    # Model received the REAL refund result in functionResponse
    fn_parts = llm.seen_contents[1][-1]["parts"]
    assert fn_parts[0]["functionResponse"]["response"]["refund_id"] == "ref-real-123"
