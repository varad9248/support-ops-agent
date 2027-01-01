import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

_RETRY_DELAY_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)s?$")


@dataclass(frozen=True)
class PlannedFunctionCall:
    name: str
    args: dict[str, Any]
    call_id: str | None = None


@dataclass(frozen=True)
class ModelTurn:
    raw_content: dict[str, Any]
    text: str | None = None
    function_calls: list[PlannedFunctionCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    latency_ms: int = 0


class LLMError(Exception):
    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        retryable: bool,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


def _parse_retry_after(resp: httpx.Response) -> float | None:
    """Extract retry delay from Gemini error details (retryDelay) or Retry-After header."""
    try:
        data = resp.json()
        details = (data.get("error") or {}).get("details") or []
        for item in details:
            raw = item.get("retryDelay")
            if isinstance(raw, str):
                m = _RETRY_DELAY_RE.match(raw.strip())
                if m:
                    return float(m.group(1))
    except Exception:
        pass
    hdr = resp.headers.get("retry-after")
    if hdr:
        m = _RETRY_DELAY_RE.match(hdr.strip())
        if m:
            return float(m.group(1))
    return None


class LLMClient(Protocol):
    model_name: str

    async def generate(
        self,
        *,
        system_instruction: str,
        contents: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        timeout_seconds: float,
    ) -> ModelTurn: ...


def parse_gemini_response(data: dict[str, Any], latency_ms: int) -> ModelTurn:
    candidates = data.get("candidates") or []
    if not candidates:
        raise LLMError("empty_response", "Model returned no candidates.", retryable=True)

    content = candidates[0].get("content") or {"role": "model", "parts": []}
    parts = content.get("parts") or []

    texts: list[str] = []
    calls: list[PlannedFunctionCall] = []
    for part in parts:
        if part.get("thought") is True:
            continue
        if "text" in part and part["text"] is not None:
            texts.append(str(part["text"]))
        fc = part.get("functionCall") or part.get("function_call")
        if isinstance(fc, dict) and fc.get("name"):
            calls.append(
                PlannedFunctionCall(
                    name=str(fc["name"]),
                    args=dict(fc.get("args") or {}),
                    call_id=fc.get("id"),
                )
            )

    usage = data.get("usageMetadata") or {}
    return ModelTurn(
        raw_content=content,
        text="\n".join(texts).strip() if texts else None,
        function_calls=calls,
        input_tokens=int(usage.get("promptTokenCount") or 0),
        output_tokens=int(usage.get("candidatesTokenCount") or 0),
        thought_tokens=int(usage.get("thoughtsTokenCount") or 0),
        latency_ms=latency_ms,
    )


def mcp_tools_to_gemini_declarations(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    declarations: list[dict[str, Any]] = []
    for tool in tools:
        schema = tool.get("inputSchema") or {"type": "object", "properties": {}}
        # Remove JSON Schema keywords Gemini function declarations reject.
        cleaned_props: dict[str, Any] = {}
        for prop_name, prop_schema in (schema.get("properties") or {}).items():
            if not isinstance(prop_schema, dict):
                continue
            item: dict[str, Any] = {}
            for key in ("type", "description", "enum"):
                if key in prop_schema:
                    item[key] = prop_schema[key]
            if "type" not in item:
                item["type"] = "string"
            cleaned_props[prop_name] = item

        decl: dict[str, Any] = {
            "name": tool["name"],
            "description": tool.get("description") or "",
            "parameters": {
                "type": "object",
                "properties": cleaned_props,
            },
        }
        if schema.get("required"):
            decl["parameters"]["required"] = list(schema["required"])
        declarations.append(decl)
    return declarations


class GeminiRESTClient:
    """Thin httpx client for Gemini generateContent REST API (preserves thoughtSignature verbatim)."""

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        rpm_limit: int = 12,
    ) -> None:
        self.api_key = api_key
        self.model_name = model_name
        self.base_url = base_url.rstrip("/")
        self.rpm_limit = rpm_limit
        self._last_request_at: float | None = None
        self._rate_lock = asyncio.Lock()

    async def _throttle(self) -> None:
        if self.rpm_limit <= 0:
            return
        min_interval = 60.0 / self.rpm_limit
        async with self._rate_lock:
            now = time.monotonic()
            if self._last_request_at is not None:
                wait = min_interval - (now - self._last_request_at)
                if wait > 0:
                    await asyncio.sleep(wait)
            self._last_request_at = time.monotonic()

    async def generate(
        self,
        *,
        system_instruction: str,
        contents: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        timeout_seconds: float,
    ) -> ModelTurn:
        if not self.api_key:
            raise LLMError(
                "missing_api_key",
                "GEMINI_API_KEY is not configured.",
                retryable=False,
            )

        url = f"{self.base_url}/models/{self.model_name}:generateContent"
        body: dict[str, Any] = {
            "system_instruction": {"parts": [{"text": system_instruction}]},
            "contents": contents,
        }
        if tools:
            body["tools"] = [{"function_declarations": tools}]

        await self._throttle()
        start = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resp = await client.post(
                    url,
                    headers={"x-goog-api-key": self.api_key},
                    json=body,
                )
        except httpx.TimeoutException as exc:
            raise LLMError("model_timeout", f"Gemini request timed out: {exc}", retryable=True) from exc
        except httpx.TransportError as exc:
            raise LLMError(
                "model_connection_error", f"Gemini transport error: {exc}", retryable=True
            ) from exc

        latency_ms = int((time.monotonic() - start) * 1000)

        if resp.is_error:
            retryable = resp.status_code == 429 or resp.status_code >= 500
            retry_after = _parse_retry_after(resp) if retryable else None
            raise LLMError(
                f"model_http_{resp.status_code}",
                resp.text[:500],
                retryable=retryable,
                retry_after_seconds=retry_after,
            )

        return parse_gemini_response(resp.json(), latency_ms)
