from typing import Any

import httpx
import pytest
from sqlalchemy import select

from scripts.seed import ALICE_ID, TCK_2001_ID
from support_ops.agent.llm import GeminiRESTClient, LLMError, PlannedFunctionCall
from support_ops.agent.runner import (
    _format_ticket_prompt,
    claim_run,
    create_run,
    run_agent_loop,
)
from support_ops.db import get_sessionmaker
from support_ops.models import AgentToolCall, Ticket
from tests.test_agent_loop import FakeMCP, ScriptedLLM, _fc_turn


@pytest.mark.asyncio
async def test_customer_history_omits_ticket_bodies_subjects_and_messages(
    client: httpx.AsyncClient, mcp_headers: dict[str, str]
):
    resp = await client.get(
        f"/customers/{ALICE_ID}/history",
        headers={**mcp_headers, "X-Ticket-Id": str(TCK_2001_ID)},
    )
    assert resp.status_code == 200
    tickets = resp.json()["tickets"]
    assert len(tickets) >= 1
    for t in tickets:
        assert set(t.keys()) == {"ticket_number", "status", "created_at", "order_id"}
        assert "body" not in t
        assert "subject" not in t
        assert "messages" not in t


def test_ticket_prompt_includes_server_date_utc():
    from datetime import UTC, datetime

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    with get_sessionmaker()() as db:
        ticket = db.get(Ticket, TCK_2001_ID)
    prompt = _format_ticket_prompt(ticket)
    assert today in prompt


@pytest.mark.asyncio
async def test_after_escalate_allows_draft_reply_and_note_but_blocks_other_actions():
    llm = ScriptedLLM(
        [
            _fc_turn(
                [
                    PlannedFunctionCall("escalate_ticket", {"reason": "exceeds cap"}),
                    PlannedFunctionCall("draft_reply", {"body": "Holding reply: escalated."}),
                    PlannedFunctionCall("add_internal_note", {"body": "Internal note: cap hit."}),
                    PlannedFunctionCall(
                        "issue_refund",
                        {"order_ref": "ORD-1001", "amount": "25.00", "reason": "must block"},
                    ),
                ]
            )
        ]
    )
    mcp = FakeMCP()

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "w-esc")

    final = await run_agent_loop(run_id=run.id, worker_id="w-esc", llm_client=llm, mcp_executor=mcp)
    assert final.status == "escalated"
    assert [c[0] for c in mcp.calls] == ["escalate_ticket", "draft_reply", "add_internal_note"]

    with get_sessionmaker()() as db:
        tcs = (
            db.execute(
                select(AgentToolCall)
                .where(AgentToolCall.run_id == run.id)
                .order_by(AgentToolCall.call_index)
            )
            .scalars()
            .all()
        )
        assert [t.status for t in tcs] == [
            "observed",
            "observed",
            "observed",
            "skipped_after_escalation",
        ]


@pytest.mark.asyncio
async def test_429_parses_retry_delay_and_requeues_instead_of_failing(monkeypatch):
    class _Fake429Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                headers={"Retry-After": "12"},
                json={
                    "error": {
                        "code": 429,
                        "message": "Quota exceeded",
                        "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "28s"}],
                    }
                },
                request=request,
            )

    orig = httpx.AsyncClient

    def _patched(*args, **kwargs):
        kwargs["transport"] = _Fake429Transport()
        return orig(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _patched)

    client = GeminiRESTClient(api_key="test-key", model_name="gemini-3.5-flash-lite", rpm_limit=0)
    with pytest.raises(LLMError) as exc_info:
        await client.generate(system_instruction="s", contents=[], tools=[], timeout_seconds=5.0)
    assert exc_info.value.error_code == "model_http_429"
    assert exc_info.value.retryable is True
    assert exc_info.value.retry_after_seconds == 28.0

    # Runner requeues the run on exhausted 429 instead of marking it failed
    from support_ops.config import get_settings

    monkeypatch.setattr(get_settings(), "agent_max_retries", 1)
    llm_429 = ScriptedLLM(
        [LLMError("model_http_429", "quota exceeded", retryable=True, retry_after_seconds=0.0)]
    )
    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)
        claim_run(db, run.id, "w-429")

    after = await run_agent_loop(run_id=run.id, worker_id="w-429", llm_client=llm_429, mcp_executor=FakeMCP())
    assert after.status == "queued"
    assert after.error_code == "rate_limited_requeued"
