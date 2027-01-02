from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from scripts.seed import TCK_2001_ID, TCK_2004_ID
from support_ops.agent.llm import LLMError, PlannedFunctionCall
from support_ops.agent.runner import (
    claim_next_run,
    claim_run,
    create_run,
    run_agent_loop,
)
from support_ops.config import get_settings
from support_ops.db import get_sessionmaker
from support_ops.models import AgentRun, TicketMessage
from tests.test_agent_loop import FakeMCP, ScriptedLLM, _fc_turn, _text_turn


@pytest.mark.asyncio
async def test_after_escalate_gives_one_draft_reply_only_turn_then_escalates():
    llm = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("escalate_ticket", {"reason": "exceeds cap"})]),
            _fc_turn(
                [
                    PlannedFunctionCall(
                        "draft_reply",
                        {"body": "Your request has been escalated for review."},
                    )
                ]
            ),
        ]
    )
    mcp = FakeMCP()

    # Record tool lists sent to the model on each turn.
    seen_tool_names: list[list[str]] = []
    orig_generate = llm.generate

    async def _tracking_generate(*, system_instruction, contents, tools, timeout_seconds):
        seen_tool_names.append([t["name"] for t in tools])
        return await orig_generate(
            system_instruction=system_instruction,
            contents=contents,
            tools=tools,
            timeout_seconds=timeout_seconds,
        )

    llm.generate = _tracking_generate

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "w-hold")

    final = await run_agent_loop(run_id=run.id, worker_id="w-hold", llm_client=llm, mcp_executor=mcp)
    assert final.status == "escalated"
    assert [c[0] for c in mcp.calls] == ["escalate_ticket", "draft_reply"]
    # The post-escalation turn MUST only expose draft_reply!
    assert seen_tool_names[1] == ["draft_reply"]

    with get_sessionmaker()() as db:
        draft_count = db.execute(
            select(func.count(TicketMessage.id)).where(
                TicketMessage.ticket_id == TCK_2001_ID,
                TicketMessage.kind == "draft_reply",
            )
        ).scalar_one()
        assert draft_count == 1


@pytest.mark.asyncio
async def test_after_escalate_still_ends_escalated_if_holding_reply_turn_fails():
    llm = ScriptedLLM(
        [
            _fc_turn([PlannedFunctionCall("escalate_ticket", {"reason": "prompt injection"})]),
            LLMError("model_http_500", "boom", retryable=False),
        ]
    )
    mcp = FakeMCP()

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2004_ID)
        claim_run(db, run.id, "w-hold-fail")

    final = await run_agent_loop(
        run_id=run.id, worker_id="w-hold-fail", llm_client=llm, mcp_executor=mcp
    )
    assert final.status == "escalated"


@pytest.mark.asyncio
async def test_429_requeue_does_not_burn_claim_attempt_delays_reclaim_and_caps(monkeypatch):
    monkeypatch.setattr(get_settings(), "agent_max_retries", 1)
    monkeypatch.setattr(get_settings(), "agent_max_rate_limit_attempts", 2)

    llm_429 = ScriptedLLM(
        [
            LLMError("model_http_429", "quota", retryable=True, retry_after_seconds=30.0),
            LLMError("model_http_429", "quota", retryable=True, retry_after_seconds=30.0),
        ]
    )
    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claimed = claim_run(db, run.id, "w-rl1")
        assert claimed.attempt_count == 1

    # First 429: requeued, attempt_count restored to 0, rate_limit_attempts=1, next_attempt_at in future!
    after1 = await run_agent_loop(
        run_id=run.id, worker_id="w-rl1", llm_client=llm_429, mcp_executor=FakeMCP()
    )
    assert after1.status == "queued"
    assert after1.error_code == "rate_limited_requeued"
    assert after1.attempt_count == 0
    assert after1.rate_limit_attempts == 1
    assert after1.next_attempt_at is not None
    assert after1.next_attempt_at > datetime.now(UTC)

    # Cannot be reclaimed before next_attempt_at!
    with get_sessionmaker()() as db:
        assert claim_next_run(db, "w-too-early") is None

    # Once delay elapses, can be reclaimed.
    with get_sessionmaker()() as db:
        db.execute(
            update(AgentRun)
            .where(AgentRun.id == run.id)
            .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        db.commit()
        claimed2 = claim_next_run(db, "w-rl2")
        assert claimed2 is not None and claimed2.id == run.id

    # Second 429 hits agent_max_rate_limit_attempts=2 -> fails clearly!
    after2 = await run_agent_loop(
        run_id=run.id, worker_id="w-rl2", llm_client=llm_429, mcp_executor=FakeMCP()
    )
    assert after2.status == "failed"
    assert after2.error_code == "rate_limit_exhausted"
    assert after2.rate_limit_attempts == 2
