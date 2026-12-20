"""Explicit Agent spans for Langfuse. Record control flow and opt-in LLM content."""

from base64 import b64encode
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
import hmac
import json
import logging
from pathlib import Path
import re
from traceback import extract_tb
import time
from urllib.parse import quote, urlsplit

from fastapi.encoders import jsonable_encoder
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, Status, StatusCode, Tracer
import requests

from app.core.errors import AppError
from app.core.config import Settings


logger = logging.getLogger("jobpilot")
APP_ROOT = Path(__file__).resolve().parents[1]
BOSS_SEARCH_SKIPPED = "MODEL_SKIPPED_EXPECTED_BOSS_SEARCH"
TOOLS = {"read_resume", "search_boss_jobs", "suggest_resume_changes", "create_learning_plan", "search_knowledge_base"}
RECEIPT_ROUTES = {"agent.chat", "boss.resume"}


@dataclass
class TraceRun:
    tracer: Tracer
    root: Span
    reference: dict[str, str]
    name: str
    content_settings: Settings | None = None
    first_issue: tuple[str, str] | None = None
    corrected: bool = False
    final_fields: dict = field(default_factory=dict)
    reported_exceptions: list[Exception] = field(default_factory=list)


_run: ContextVar[TraceRun | None] = ContextVar("agent_trace_run", default=None)


def trace_provider(settings):
    url = settings.langfuse_base_url
    public = settings.langfuse_public_key.get_secret_value()
    secret = settings.langfuse_secret_key.get_secret_value()
    if not (url or public or secret):
        return None
    if not (url and public and secret):
        logger.warning("langfuse_configuration_incomplete")
        return None
    token = b64encode(f"{public}:{secret}".encode()).decode("ascii")
    session = requests.Session()
    session.trust_env = False
    exporter = OTLPSpanExporter(
        endpoint=url + "/api/public/otel/v1/traces",
        headers={"Authorization": "Basic " + token, "x-langfuse-ingestion-version": "4"},
        timeout=3, session=session,
    )
    provider = TracerProvider(
        resource=Resource({"service.name": "jobpilot"}), shutdown_on_exit=False,
    )
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=500, max_queue_size=1024))
    return provider


def agent_trace_name(method, path):
    if method != "POST":
        return None
    if path == "/api/interviews":
        return "interview.prepare"
    if match := re.fullmatch(r"/api/interviews/[^/]+/(actions|learning-plan)", path):
        return "interview." + match[1].replace("-", "_")
    if path == "/api/agent/chat":
        return "agent.chat"
    if re.fullmatch(r"/api/agent/sessions/[^/]+/boss/resume", path):
        return "boss.resume"
    if path == "/api/jobs/boss/connection":
        return "boss.connection.start"
    if re.fullmatch(r"/api/jobs/boss/connection/[^/]+/(confirm|cancel)", path):
        return "boss.connection." + path.rsplit("/", 1)[-1]
    return None


def set_fields(target, **fields):
    for key, value in fields.items():
        if value is not None:
            target.set_attribute(f"langfuse.observation.metadata.{key}", value)


def error_code(code):
    return code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,79}", code) else "UNKNOWN_ERROR"


def tool_name(name):
    return name if isinstance(name, str) and name in TOOLS else "unknown"


def span_error(target, code):
    set_fields(target, error_code=error_code(code))
    target.set_status(Status(StatusCode.ERROR))


@contextmanager
def trace_request(tracer, settings, name, request_id):
    with tracer.start_as_current_span(name, record_exception=False, set_status_on_exception=False) as root:
        trace_id = format(root.get_span_context().trace_id, "032x")
        reference = {"trace_id": trace_id}
        if settings.langfuse_project_id:
            reference["trace_url"] = (
                f"{settings.langfuse_base_url}/project/{quote(settings.langfuse_project_id, safe='')}/traces/{trace_id}"
            )
        root.set_attribute("langfuse.trace.name", name)
        set_fields(root, request_id=request_id, environment=settings.environment)
        content_settings = settings if llm_content_enabled(settings) else None
        token = _run.set(TraceRun(tracer, root, reference, name, content_settings))
        try:
            yield root
        finally:
            _run.reset(token)


@contextmanager
def observe(name, kind="span", **fields):
    run = _run.get()
    if run is None:
        yield trace.INVALID_SPAN
        return
    with run.tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False,
        attributes={"langfuse.observation.type": kind, "langfuse.trace.name": run.name},
    ) as target:
        set_fields(target, **fields)
        try:
            yield target
        except AppError as exc:
            span_error(target, exc.code)
            raise
        except Exception as exc:
            span_error(target, "INTERNAL_ERROR")
            record_error("INTERNAL_ERROR", stage=name, exception=exc, unexpected=True)
            raise


def trace_reference():
    run = _run.get()
    return run.reference if run else {}


def trace_fields(**fields):
    run = _run.get()
    if run:
        set_fields(run.root, **fields)


def state_change(stage, **fields):
    with observe("state_changes", "event", stage=stage, **fields):
        pass


def record_error(code, *, stage, exception=None, unexpected=False, **fields):
    run = _run.get()
    if not run:
        return
    stack = None
    if unexpected and exception is not None:
        if any(item is exception for item in run.reported_exceptions):
            return
        run.reported_exceptions.append(exception)
        frames = []
        for frame in extract_tb(exception.__traceback__):
            path = Path(frame.filename)
            if path.is_relative_to(APP_ROOT):
                frames.append(f"{path.relative_to(APP_ROOT).as_posix()}:{frame.lineno} in {frame.name}")
        stack = "\n".join(frames[-10:])
    with observe("error_trace", "event", stage=stage, error_code=error_code(code),
                 exception_type=type(exception).__name__ if exception is not None else None,
                 stack=stack, **fields) as span:
        span.set_status(Status(StatusCode.ERROR))


def prompt_version(template):
    return sha256(template.encode("utf-8")).hexdigest()[:16]


def llm_content_enabled(settings):
    return (
        settings.langfuse_capture_llm_content
        and settings.environment == "development"
        and urlsplit(settings.langfuse_base_url).hostname in {"localhost", "127.0.0.1", "::1"}
    )


def llm_content_json(value, settings):
    serialized = json.dumps(value, ensure_ascii=False)
    for secret in (settings.llm_api_key, settings.langfuse_public_key, settings.langfuse_secret_key):
        key = secret.get_secret_value()
        if key:
            serialized = serialized.replace(json.dumps(key, ensure_ascii=False)[1:-1], "[redacted]")
    return re.sub(r"(?i)\b(?:Bearer +[A-Za-z0-9._~+/=-]+|(?:sk|pk)-[A-Za-z0-9_-]{8,})", "[redacted]", serialized)


def trace_content(span=None, *, input_data=None, output_data=None):
    run = _run.get()
    target = span if span is not None else trace.get_current_span()
    if run is None or run.content_settings is None or not target.is_recording():
        return
    for name, value in (("input", input_data), ("output", output_data)):
        if value is not None:
            try:
                serialized = llm_content_json(jsonable_encoder(value), run.content_settings)
                target.set_attribute(f"langfuse.observation.{name}", serialized)
            except (TypeError, ValueError):
                logger.warning("trace_content_serialization_failed field=%s", name)


def llm_request_fields(span, body, *, content_settings):
    if not span.is_recording():
        return
    span.set_attribute("langfuse.observation.model.name", body["model"])
    parameters = {
        key: body[key] for key in
        ("temperature", "top_p", "max_tokens", "response_format", "tool_choice", "enable_thinking")
        if key in body
    }
    if parameters:
        span.set_attribute("langfuse.observation.model.parameters", json.dumps(parameters, ensure_ascii=False))
    if content_settings is not None:
        span.set_attribute("langfuse.observation.input", llm_content_json(body["messages"], content_settings))


def llm_response_fields(span, response, choice, *, content_settings):
    if not span.is_recording():
        return
    usage = response.get("usage")
    if isinstance(usage, dict):
        details = {}
        for source, target in (("prompt_tokens", "input"), ("completion_tokens", "output"), ("total_tokens", "total")):
            value = usage.get(source)
            if type(value) is int and 0 <= value < 2**63:
                details[target] = value
        if details:
            span.set_attribute("langfuse.observation.usage_details", json.dumps(details))
    reason = choice.get("finish_reason")
    set_fields(span, finish_reason=reason if isinstance(reason, str) and reason in {
        "stop", "length", "tool_calls", "content_filter", "function_call",
    } else None)
    if content_settings is not None and isinstance(choice.get("message"), dict):
        span.set_attribute("langfuse.observation.output", llm_content_json(choice["message"], content_settings))


def model_failure(span, code, *, stage, attempt, will_retry=False, exception=None, **fields):
    span_error(span, code)
    span.set_attribute("langfuse.observation.level", "ERROR")
    span.set_attribute("langfuse.observation.status_message", f"{error_code(code)} ({stage})")
    set_fields(span, result_status="error", validation_stage=stage, will_retry=True if will_retry else None, **fields)
    record_error(code, stage=stage, exception=exception, attempt=attempt, will_retry=will_retry, **fields)


def failed_output_preview(span, settings, raw):
    if (not span.is_recording() or not isinstance(raw, str) or not settings.langfuse_capture_failed_output
            or settings.environment != "development"
            or urlsplit(settings.langfuse_base_url).hostname not in {"localhost", "127.0.0.1", "::1"}):
        return
    # Import locally because resume processing uses ModelClient.
    from app.services.resume_service import hide_contacts

    clean = hide_contacts(raw[:4096])
    clean = re.sub(r"(?i)\b(?:Bearer\s+\S+|(?:sk|pk)-[A-Za-z0-9_-]{8,})", "[redacted]", clean)
    set_fields(span, failed_output_preview=clean[:1600], output_preview_truncated=len(raw) > 1600)


def deviation(stage, code):
    run = _run.get()
    if run and run.first_issue is None:
        run.first_issue = (stage, error_code(code))
        set_fields(run.root, first_deviation_stage=stage, first_deviation_code=run.first_issue[1])


def corrected(code):
    run = _run.get()
    if run and run.first_issue and run.first_issue[1] == code:
        run.corrected = True
        set_fields(run.root, first_deviation_corrected=True)


def trace_http_error(code):
    run = _run.get()
    if run:
        deviation("request", code)
        span_error(run.root, code)
        set_fields(run.root, outcome="failed")
        run.final_fields.update(outcome="failed", error_code=error_code(code))
        record_error(code, stage="request")


def finish_agent(tool_steps, *, job_count=0, source_count=0, advice_count=0, needs_input=False, plan=()):
    run = _run.get()
    if not run:
        return
    failed = None
    if not needs_input or any(step["status"] == "failed" for step in plan):
        failed = next((step for step in tool_steps if step["status"] == "error"), None)
    if failed:
        deviation("tool_execution", failed.get("code"))
    if any(step["tool"] == "search_boss_jobs" and step["status"] == "success" for step in tool_steps):
        corrected(BOSS_SEARCH_SKIPPED)
    failure_code = None
    if failed or (run.first_issue and not run.corrected):
        outcome = "failed"
        failure_code = error_code(failed.get("code") if failed else run.first_issue[1])
        span_error(run.root, failure_code)
    elif run.corrected:
        outcome = "recovered"
    else:
        outcome = "needs_input" if needs_input else "completed"
    run.final_fields.update(outcome=outcome, tool_count=len(tool_steps), job_count=job_count,
                            knowledge_source_count=source_count, advice_count=advice_count, error_code=failure_code)
    set_fields(run.root, **run.final_fields)
    for status in ("completed", "failed", "needs_input", "skipped"):
        step_ids = [step["id"] for step in plan if step["status"] == status]
        if step_ids:
            run.final_fields[status + "_steps"] = ",".join(step_ids)


def record_final_result(http_status):
    run = _run.get()
    if run:
        fields = {"outcome": "completed" if http_status < 400 else "failed", **run.final_fields}
        with observe("final_result", "event", http_status=http_status,
                     delivery="backend_response_ready", **fields):
            pass


def _receipt_signature(secret, owner, data):
    message = f"jobpilot.trace-receipt.v1:{owner}:{data}".encode()
    return hmac.new(secret.encode(), message, "sha256").hexdigest()


def make_receipt(settings, owner, root, name):
    secret = settings.langfuse_secret_key.get_secret_value()
    if not secret or not owner or name not in RECEIPT_ROUTES:
        return None
    context = root.get_span_context()
    data = f"{context.trace_id:032x}:{context.span_id:016x}:{int(time.time())}:{name}"
    return data + ":" + _receipt_signature(secret, owner, data)


def record_receipt(tracer, settings, owner, receipt):
    secret = settings.langfuse_secret_key.get_secret_value()
    match = re.fullmatch(r"([0-9a-f]{32}):([0-9a-f]{16}):([0-9]{1,12}):(agent\.chat|boss\.resume):([0-9a-f]{64})", receipt)
    if not (tracer and secret and owner and match):
        return False
    trace_id, span_id, issued, name, signature = match.groups()
    if not 0 <= int(time.time()) - int(issued) <= 300:
        return False
    data = receipt.rsplit(":", 1)[0]
    if not hmac.compare_digest(signature, _receipt_signature(secret, owner, data)):
        return False
    parent = trace.SpanContext(int(trace_id, 16), int(span_id, 16), True, trace.TraceFlags(trace.TraceFlags.SAMPLED))
    if not parent.is_valid:
        return False
    with tracer.start_as_current_span(
        "final_result.receipt", context=trace.set_span_in_context(trace.NonRecordingSpan(parent)),
        attributes={"langfuse.observation.type": "event", "langfuse.trace.name": name},
        record_exception=False, set_status_on_exception=False,
    ) as span:
        set_fields(span, delivery="frontend_response_received")
    return True
