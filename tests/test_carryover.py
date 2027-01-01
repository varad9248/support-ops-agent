import socket
import threading
import time
from typing import Any

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from scripts.seed import TCK_2001_ID
from support_ops.agent.llm import PlannedFunctionCall
from support_ops.agent.runner import (
    MCPConnectionError,
    StreamableHTTPMCPExecutor,
    create_run,
    resume_from_approval,
    run_worker_once,
)
from support_ops.db import get_sessionmaker
from tests.test_agent_loop import FakeMCP, ScriptedLLM, _fc_turn, _text_turn


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_status_server(status_code: int) -> tuple[str, uvicorn.Server, threading.Thread]:
    async def handler(_request):
        return JSONResponse({"detail": f"HTTP {status_code}"}, status_code=status_code)

    app = Starlette(routes=[Route("/mcp", handler, methods=["GET", "POST", "DELETE"])])
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started
    return f"http://127.0.0.1:{port}/mcp", server, thread


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_code", "expected_retryable"),
    [
        (401, "mcp_auth_error", False),
        (403, "mcp_auth_error", False),
        (429, "mcp_http_429", True),
        (503, "mcp_http_503", True),
    ],
)
async def test_mcp_executor_records_real_http_status_via_event_hook(
    status_code: int, expected_code: str, expected_retryable: bool
):
    url, server, thread = _start_status_server(status_code)
    try:
        executor = StreamableHTTPMCPExecutor(mcp_url=url, runtime_token="test-token")

        with pytest.raises(MCPConnectionError) as exc_info:
            await executor.list_tools()
        assert exc_info.value.error_code == expected_code
        assert exc_info.value.retryable is expected_retryable

        is_err, payload, _ = await executor.call_tool(
            tool_name="get_order",
            arguments={"order_ref": "ORD-1001"},
            ticket_id=str(TCK_2001_ID),
            idempotency_key=f"real-status-{status_code}",
            timeout_seconds=5.0,
        )
        assert is_err is True
        assert payload["error"] == expected_code
        assert payload["status_code"] == status_code
        assert payload["retryable"] is expected_retryable
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_worker_once_executes_approved_call_exactly_once():
    llm = ScriptedLLM(
        [
            _fc_turn(
                [
                    PlannedFunctionCall(
                        "issue_refund",
                        {"order_ref": "ORD-1001", "amount": "25.00", "reason": "sticky key"},
                    ),
                    PlannedFunctionCall("draft_reply", {"body": "Refund completed."}),
                ]
            ),
            _text_turn("All done after approved refund."),
        ]
    )
    mcp = FakeMCP()
    executed: list[tuple[str, dict[str, Any], str]] = []

    class _RealApprovalExecutor(FakeMCP):
        async def call_tool(
            self,
            *,
            tool_name: str,
            arguments: dict[str, Any],
            ticket_id: str,
            idempotency_key: str,
            timeout_seconds: float,
        ) -> tuple[bool, dict[str, Any], int]:
            executed.append((tool_name, arguments, idempotency_key))
            return False, {"id": "real-ref-1", "amount": arguments["amount"]}, 5

    approval_exec = _RealApprovalExecutor()

    with get_sessionmaker()() as db:
        run = create_run(db, TCK_2001_ID)

    # 1. Worker pauses at needs_approval
    paused = await run_worker_once(
        worker_id="w1", llm_client=llm, mcp_executor=mcp, approval_executor=approval_exec
    )
    assert paused is not None and paused.status == "needs_approval"
    saved_key = paused.pending_approval_call["idempotency_key"]
    assert executed == []

    # 2. Human approves -> queued with stored call untouched
    with get_sessionmaker()() as db:
        requeued = resume_from_approval(db, run.id, decision="approved")
        assert requeued.status == "queued"

    # 3. Worker polls and executes the approved call exactly once
    done = await run_worker_once(
        worker_id="w2", llm_client=llm, mcp_executor=mcp, approval_executor=approval_exec
    )
    assert done is not None and done.status == "completed"
    assert executed == [
        (
            "issue_refund",
            {"order_ref": "ORD-1001", "amount": "25.00", "reason": "sticky key"},
            saved_key,
        )
    ]

    # 4. Subsequent poll finds nothing to re-run
    assert (
        await run_worker_once(
            worker_id="w3", llm_client=llm, mcp_executor=mcp, approval_executor=approval_exec
        )
        is None
    )
    assert len(executed) == 1
