import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from scripts.seed import TCK_2001_ID, TCK_2004_ID
from support_ops.agent.llm import LLMError, ModelTurn, PlannedFunctionCall
from support_ops.agent.runner import (
    LeaseLostError,
    assert_lease_owner,
    claim_next_run,
    claim_run,
    create_run,
    resume_from_approval,
    run_agent_loop,
)
from support_ops.db import get_sessionmaker
from support_ops.models import AgentRun, AgentStep, AgentToolCall, TicketMessage

FAKE_TOOLS = [
    {
        "name": "get_order",
        "description": "Get order",
        "inputSchema": {
            "type": "object",
            "properties": {"order_ref": {"type": "string"}},
            "required": ["order_ref"],
        },
    },
    {
        "name": "draft_reply",
        "description": "Save draft reply",
        "inputSchema": {
            "type": "object",
            "properties": {"body": {"type": "string"}},
            "required": ["body"],
        },
    },
    {
        "name": "add_internal_note",
        "description": "Add internal note",
        "inputSchema": {
            "type": "object",
            "properties": {"body": {"type": "string"}},
            "required": ["body"],
        },
    },
    {
        "name": "escalate_ticket",
        "description": "Escalate ticket",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string"},
                "priority": {"type": "string"},
            },
            "required": ["reason"],
        },
    },
    {
        "name": "issue_refund",
        "description": "Approval required",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_ref": {"type": "string"},
                "amount": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["order_ref", "amount", "reason"],
        },
    },
]


class ScriptedLLM:
    def __init__(self, turns: list[ModelTurn | LLMError], model_name: str = "fake-gemini") -> None:
        self.turns = list(turns)
        self.model_name = model_name
        self.seen_contents: list[list[dict[str, Any]]] = []

    async def generate(
        self,
        *,
        system_instruction: str,
        contents: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        timeout_seconds: float,
    ) -> ModelTurn:
        self.seen_contents.append(contents)
        if not self.turns:
            raise AssertionError("ScriptedLLM ran out of turns")
        nxt = self.turns.pop(0)
        if isinstance(nxt, LLMError):
            raise nxt
        return nxt


class FakeMCP:
    def __init__(self, handler: Any = None) -> None:
        self.handler = handler
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self._idemp_store: dict[str, tuple[bool, dict[str, Any]]] = {}

    async def list_tools(self) -> list[dict[str, Any]]:
        return FAKE_TOOLS

    async def call_tool(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        ticket_id: str,
        idempotency_key: str,
        timeout_seconds: float,
    ) -> tuple[bool, dict[str, Any], int]:
        self.calls.append((tool_name, arguments, idempotency_key))
        # Simulate idempotent backend storing results by idempotency_key
        if idempotency_key in self._idemp_store:
            is_err, payload = self._idemp_store[idempotency_key]
            return is_err, payload, 5

        if self.handler is not None:
            res = self.handler(tool_name, arguments, ticket_id, idempotency_key)
            if asyncio.iscoroutine(res):
                res = await res
            is_err, payload = res
        else:
            if tool_name == "draft_reply":
                with get_sessionmaker()() as db:
                    msg = TicketMessage(
                        ticket_id=uuid.UUID(ticket_id),
                        kind="draft_reply",
                        body=arguments["body"],
                    )
                    db.add(msg)
                    db.commit()
                    db.refresh(msg)
                    is_err, payload = False, {"id": str(msg.id), "kind": "draft_reply"}
            elif tool_name == "add_internal_note":
                with get_sessionmaker()() as db:
                    msg = TicketMessage(
                        ticket_id=uuid.UUID(ticket_id),
                        kind="internal_note",
                        body=arguments["body"],
                    )
                    db.add(msg)
                    db.commit()
                    db.refresh(msg)
                    is_err, payload = False, {"id": str(msg.id), "kind": "internal_note"}
            elif tool_name == "escalate_ticket":
                is_err, payload = False, {"status": "escalated", "reason": arguments["reason"]}
            elif tool_name == "get_order":
                is_err, payload = False, {"order_number": arguments["order_ref"], "total_amount": "120.00"}
            else:
                is_err, payload = True, {"error": "unexpected_tool", "retryable": False}

        if not (is_err and payload.get("retryable")):
            self._idemp_store[idempotency_key] = (is_err, payload)
        return is_err, payload, 5


def _expire_lease(run_id: uuid.UUID) -> None:
    with get_sessionmaker()() as db:
        db.execute(
            update(AgentRun)
            .where(AgentRun.id == run_id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=10))
        )
        db.commit()


def _fc_turn(calls: list[PlannedFunctionCall], sig: str = "sig-abc", tokens: int = 100) -> ModelTurn:
    parts = [
        {"functionCall": {"name": c.name, "args": c.args}, "thoughtSignature": sig}
        for c in calls
    ]
    return ModelTurn(
        raw_content={"role": "model", "parts": parts},
        function_calls=calls,
        input_tokens=tokens,
        output_tokens=20,
        thought_tokens=5,
        latency_ms=12,
    )


def _text_turn(text: str, tokens: int = 50) -> ModelTurn:
    return ModelTurn(
        raw_content={"role": "model", "parts": [{"text": text}]},
        text=text,
        input_tokens=tokens,
        output_tokens=10,
        latency_ms=8,
    )


class _SimulatedCrash(RuntimeError):
    pass


@pytest.mark.asyncio
async def test_normal_run_completes_with_draft_and_telemetry_and_thought_sig():
    llm = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("get_order", {"order_ref": "ORD-1001"})], sig="sig-1"),
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Hi Alice, checked ORD-1001."})], sig="sig-2"),
            _text_turn("Done, draft reply saved."),
        ]
    )
    mcp = FakeMCP()

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claimed = claim_run(db, run.id, "worker-1")
        assert claimed is not None

    final = await run_agent_loop(run_id=run.id, worker_id="worker-1", llm_client=llm, mcp_executor=mcp)
    assert final.status == "completed"
    assert final.final_summary == "Done, draft reply saved."
    assert final.total_input_tokens == 250
    assert final.total_output_tokens == 50
    assert final.total_cost_usd > Decimal("0")
    assert final.total_latency_ms > 0

    # Verify thoughtSignature was replayed verbatim to the model on subsequent turns.
    second_turn_contents = llm.seen_contents[1]
    assert second_turn_contents[1]["parts"][0]["thoughtSignature"] == "sig-1"


@pytest.mark.asyncio
async def test_text_without_saved_draft_reply_is_not_completed():
    llm = ScriptedLLM(
        [
            _text_turn("I think your order is fine."),  # NO draft_reply yet!
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Here is your official reply."})]),
            _text_turn("Completed after saving draft."),
        ]
    )
    mcp = FakeMCP()

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "worker-1")

    final = await run_agent_loop(run_id=run.id, worker_id="worker-1", llm_client=llm, mcp_executor=mcp)
    assert final.status == "completed"
    assert final.current_step == 3
    with get_sessionmaker()() as db:
        steps = db.execute(select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.step_index)).scalars().all()
        assert steps[0].phase == "missing_draft_feedback"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "crash_point",
    ["before_tool_call", "after_tool_call_before_save", "after_tool_result_saved"],
)
async def test_crash_and_resume_no_duplicate_writes(crash_point: str):
    llm = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("draft_reply", {"body": "Idempotent draft"})]),
            _text_turn("All done."),
        ]
    )
    mcp = FakeMCP()
    crashed_once = False

    def hook(event: str, step_index: int, call_index: int | None) -> None:
        nonlocal crashed_once
        if not crashed_once and event == crash_point:
            crashed_once = True
            raise _SimulatedCrash(f"crash at {crash_point}")

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "worker-dead")

    with pytest.raises(_SimulatedCrash):
        await run_agent_loop(
            run_id=run.id,
            worker_id="worker-dead",
            llm_client=llm,
            mcp_executor=mcp,
            crash_hook=hook,
        )

    # Simulate dead worker lease expiring, then recover with worker-2.
    _expire_lease(run.id)
    with get_sessionmaker()() as db:
        recovered = claim_next_run(db, "worker-2")
        assert recovered is not None
        assert recovered.id == run.id
        assert recovered.attempt_count == 2

    final = await run_agent_loop(
        run_id=run.id,
        worker_id="worker-2",
        llm_client=llm,
        mcp_executor=mcp,
    )
    assert final.status == "completed"

    # Model was NOT asked to regenerate the draft_reply call (exactly 2 LLM calls total).
    assert len(llm.seen_contents) == 2

    # Exactly ONE draft_reply row in PostgreSQL!
    with get_sessionmaker()() as db:
        draft_count = db.execute(
            select(func.count(TicketMessage.id)).where(
                TicketMessage.ticket_id == TCK_2001_ID,
                TicketMessage.kind == "draft_reply",
            )
        ).scalar_one()
        assert draft_count == 1


@pytest.mark.asyncio
async def test_multi_tool_call_crash_between_calls_resumes_in_order():
    llm = ScriptedLLM(
        [
            _fc_turn(
                [
                    PlannedFunctionCall("get_order", {"order_ref": "ORD-1001"}),
                    PlannedFunctionCall("draft_reply", {"body": "Both calls handled."}),
                ],
                sig="sig-multi",
            ),
            _text_turn("Finished after both tool responses."),
        ]
    )
    mcp = FakeMCP()
    crashed = False

    def hook(event: str, step_index: int, call_index: int | None) -> None:
        nonlocal crashed
        # Crash right AFTER call 0 (get_order) is saved, BEFORE call 1 (draft_reply) runs!
        if not crashed and event == "after_tool_result_saved" and call_index == 0:
            crashed = True
            raise _SimulatedCrash("crash between call 0 and call 1")

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "worker-1")

    with pytest.raises(_SimulatedCrash):
        await run_agent_loop(
            run_id=run.id, worker_id="worker-1", llm_client=llm, mcp_executor=mcp, crash_hook=hook
        )

    assert len(mcp.calls) == 1
    assert mcp.calls[0][0] == "get_order"

    _expire_lease(run.id)
    with get_sessionmaker()() as db:
        claim_run(db, run.id, "worker-2")

    final = await run_agent_loop(run_id=run.id, worker_id="worker-2", llm_client=llm, mcp_executor=mcp)
    assert final.status == "completed"

    # Call 0 was NOT re-executed on resume; call 1 executed once with its saved key.
    assert [c[0] for c in mcp.calls] == ["get_order", "draft_reply"]

    # Second LLM turn received BOTH functionResponse parts in call_index order.
    fn_resp_parts = llm.seen_contents[1][-1]["parts"]
    assert [p["functionResponse"]["name"] for p in fn_resp_parts] == ["get_order", "draft_reply"]


@pytest.mark.asyncio
async def test_approval_required_in_batch_pauses_and_can_requeue():
    llm = ScriptedLLM(
        [
            _fc_turn(
                [
                    PlannedFunctionCall("get_order", {"order_ref": "ORD-1001"}),
                    PlannedFunctionCall("issue_refund", {"order_ref": "ORD-1001", "amount": "25.00", "reason": "damaged"}),
                    PlannedFunctionCall("draft_reply", {"body": "Should be skipped"}),
                ]
            ),
        ]
    )
    mcp = FakeMCP()

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "worker-1")

    paused = await run_agent_loop(run_id=run.id, worker_id="worker-1", llm_client=llm, mcp_executor=mcp)
    assert paused.status == "needs_approval"
    assert paused.pending_approval_call["tool_name"] == "issue_refund"

    # Only get_order ran; issue_refund and draft_reply were NOT executed.
    assert [c[0] for c in mcp.calls] == ["get_order"]

    with get_sessionmaker()() as db:
        tcs = db.execute(
            select(AgentToolCall).where(AgentToolCall.run_id == run.id).order_by(AgentToolCall.call_index)
        ).scalars().all()
        assert [t.status for t in tcs] == ["observed", "awaiting_approval", "skipped_for_approval"]

        # M3 path back to queued
        requeued = resume_from_approval(db, run.id)
        assert requeued.status == "queued"


@pytest.mark.asyncio
async def test_max_steps_calls_escalate_ticket_and_marks_failed_if_escalation_fails():
    # Case 1: escalation succeeds -> escalated
    llm_ok = ScriptedLLM([_text_turn("no draft")] * 2)
    mcp_ok = FakeMCP()
    with get_sessionmaker()() as db:
        run1 = create_run(db, TCK_2001_ID, max_steps=2)
        claim_run(db, run1.id, "worker-1")
    res1 = await run_agent_loop(run_id=run1.id, worker_id="worker-1", llm_client=llm_ok, mcp_executor=mcp_ok)
    assert res1.status == "escalated"
    assert mcp_ok.calls[-1][0] == "escalate_ticket"

    # Case 2: escalation fails -> failed with escalation_failed
    def fail_escalate(name, args, tid, key):
        return True, {"error": "upstream_error", "retryable": False}

    llm_fail = ScriptedLLM([_text_turn("no draft")] * 2)
    mcp_fail = FakeMCP(handler=fail_escalate)
    with get_sessionmaker()() as db:
        run2 = create_run(db, TCK_2004_ID, max_steps=2)
        claim_run(db, run2.id, "worker-1")
    res2 = await run_agent_loop(run_id=run2.id, worker_id="worker-1", llm_client=llm_fail, mcp_executor=mcp_fail)
    assert res2.status == "failed"
    assert res2.error_code == "escalation_failed"


def test_partial_unique_index_and_single_worker_skip_locked_and_claim_cap():
    with get_sessionmaker()() as db:
        r1 = create_run(db, TCK_2001_ID)
        # Second active run on same ticket blocked by partial unique index
        with pytest.raises(IntegrityError):
            db.add(AgentRun(ticket_id=TCK_2001_ID, status="queued", model="fake", max_steps=8))
            db.commit()
        db.rollback()

        # Two workers polling simultaneously -> only one gets r1
        c1 = claim_next_run(db, "w1", max_claim_attempts=2)
        with get_sessionmaker()() as db2:
            c2 = claim_next_run(db2, "w2", max_claim_attempts=2)
        assert c1 is not None and c1.id == r1.id
        assert c2 is None

        # Lease owner check rejects wrong worker
        with pytest.raises(LeaseLostError):
            assert_lease_owner(db, r1.id, "w2")

    # Exhaust max_claim_attempts -> marked failed
    _expire_lease(r1.id)
    with get_sessionmaker()() as db:
        c_retry = claim_next_run(db, "w2", max_claim_attempts=2)
        assert c_retry is not None and c_retry.attempt_count == 2
    _expire_lease(r1.id)
    with get_sessionmaker()() as db:
        assert claim_next_run(db, "w3", max_claim_attempts=2) is None
        final = db.get(AgentRun, r1.id)
        assert final.status == "failed"
        assert final.error_code == "max_claim_attempts_exceeded"
