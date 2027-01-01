"""OpenTelemetry tracing helpers for support-ops-agent Milestone 3.

Fault-isolated: if the OTLP collector / Jaeger is down, runs continue without error.
Never record API keys, tokens, ticket text, or customer emails in span attributes.
"""

from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.trace import Span, SpanContext, TraceFlags
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from support_ops.config import get_settings

_PROPAGATOR = TraceContextTextMapPropagator()
_CONFIGURED = False

# Explicitly forbidden attribute names (defense-in-depth scrubbing).
_FORBIDDEN_ATTR_SUBSTRINGS = (
    "token",
    "secret",
    "api_key",
    "authorization",
    "email",
    "ticket_body",
    "ticket_subject",
    "password",
)


def _sanitize_attributes(attrs: dict[str, Any] | None) -> dict[str, Any]:
    if not attrs:
        return {}
    clean: dict[str, Any] = {}
    for k, v in attrs.items():
        lk = k.lower()
        if any(bad in lk for bad in _FORBIDDEN_ATTR_SUBSTRINGS):
            continue
        if v is None:
            continue
        if isinstance(v, (bool, int, float, str)):
            clean[k] = v
        else:
            clean[k] = str(v)
    return clean


def init_tracing(service_name: str = "support-ops-agent", *, exporter: SpanExporter | None = None) -> None:
    global _CONFIGURED
    if _CONFIGURED and exporter is None:
        return

    settings = get_settings()
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)

    if exporter is not None:
        provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=200))
    elif settings.otel_exporter_otlp_endpoint:
        try:
            otlp = OTLPSpanExporter(
                endpoint=settings.otel_exporter_otlp_endpoint,
                timeout=2,
            )
            provider.add_span_processor(
                BatchSpanProcessor(
                    otlp,
                    schedule_delay_millis=500,
                    export_timeout_millis=2000,
                )
            )
        except Exception:
            # Tracing configuration failure must never prevent startup.
            pass

    trace.set_tracer_provider(provider)
    _CONFIGURED = True


def get_tracer(name: str = "support_ops") -> trace.Tracer:
    return trace.get_tracer(name)


def make_traceparent(span: Span | None = None) -> str | None:
    target = span or trace.get_current_span()
    ctx = target.get_span_context()
    if not ctx or not ctx.is_valid:
        return None
    carrier: dict[str, str] = {}
    _PROPAGATOR.inject(carrier, context=trace.set_span_in_context(target))
    return carrier.get("traceparent")


def context_from_traceparent(traceparent: str | None):
    if not traceparent:
        return None
    return _PROPAGATOR.extract({"traceparent": traceparent})


def trace_id_hex(span: Span | None = None) -> str | None:
    target = span or trace.get_current_span()
    ctx = target.get_span_context()
    if not ctx or not ctx.is_valid:
        return None
    return format(ctx.trace_id, "032x")


@contextmanager
def start_span(
    name: str,
    *,
    parent_traceparent: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> Iterator[Span]:
    tracer = get_tracer()
    ctx = context_from_traceparent(parent_traceparent)
    with tracer.start_as_current_span(name, context=ctx) as span:
        for k, v in _sanitize_attributes(attributes).items():
            span.set_attribute(k, v)
        yield span


def record_approval_wait_span(
    *,
    parent_traceparent: str | None,
    run_id: str,
    approval_id: str,
    tool_name: str,
    outcome: str,
    created_at: datetime,
    decided_at: datetime,
) -> None:
    """Emit a completed approval.wait span retroactively from created_at to decided_at.

    Never holds a span open across processes.
    """
    try:
        tracer = get_tracer()
        ctx = context_from_traceparent(parent_traceparent)
        start_ns = int(created_at.timestamp() * 1_000_000_000)
        end_ns = max(start_ns, int(decided_at.timestamp() * 1_000_000_000))
        span = tracer.start_span(
            "approval.wait",
            context=ctx,
            start_time=start_ns,
            attributes=_sanitize_attributes(
                {
                    "run_id": run_id,
                    "approval_id": approval_id,
                    "tool_name": tool_name,
                    "outcome": outcome,
                    "latency_ms": int((end_ns - start_ns) / 1_000_000),
                }
            ),
        )
        span.end(end_time=end_ns)
    except Exception:
        pass
