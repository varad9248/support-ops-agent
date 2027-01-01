"""Standalone Milestone 3 agent worker process.

Only this worker process and the API (for verification) hold API_APPROVAL_EXECUTOR_TOKEN.
"""

import asyncio

from support_ops.agent.approval_executor import APIApprovalExecutor
from support_ops.agent.llm import GeminiRESTClient
from support_ops.agent.runner import StreamableHTTPMCPExecutor, run_worker_loop
from support_ops.config import get_settings, validate_startup_secrets
from support_ops.tracing import init_tracing


def main() -> None:
    settings = get_settings()
    validate_startup_secrets(settings)
    if not settings.gemini_api_key or not settings.gemini_api_key.strip():
        raise RuntimeError("Refusing to start worker: GEMINI_API_KEY is required.")
    init_tracing(service_name="support-ops-worker")

    llm = GeminiRESTClient(
        api_key=settings.gemini_api_key,
        model_name=settings.agent_model,
        base_url=settings.gemini_api_base_url,
    )
    mcp = StreamableHTTPMCPExecutor(
        mcp_url=settings.mcp_url,
        runtime_token=settings.mcp_runtime_token,
    )
    approval_exec = APIApprovalExecutor(
        api_base_url=settings.api_base_url,
        executor_token=settings.api_approval_executor_token,
    )
    asyncio.run(
        run_worker_loop(
            worker_id="worker-1",
            llm_client=llm,
            mcp_executor=mcp,
            approval_executor=approval_exec,
        )
    )


if __name__ == "__main__":
    main()
