"""Export eval scores and behavioral metrics to Langfuse and OTLP backends.

Langfuse path:
  - Sessions exported as Langfuse Traces
  - Tool calls exported as Spans (type=tool)
  - LLM requests/responses exported as Generations (with token counts)
  - eval.json judge scores exported as Langfuse Scores attached to the trace

OTLP metrics path:
  - Behavioral metrics (error_rate, retry_rate, cost, blast_radius, eval scores)
    exported as OTLP gauge metrics to any compatible backend

No new dependencies. All HTTP calls use urllib.request.
"""

from __future__ import annotations

import base64
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .compliance import _export_sessions
from .cost import TokenUsage, infer_provider
from .event_data import (
    UnusableTimestampError,
    event_id_of,
    require_object_event_data,
    require_usable_timestamps,
    str_field,
)
from .inert import inert
from .models import (
    SINCE_DAYS_FORM,
    EventType,
    SessionMeta,
    TraceEvent,
    parse_since_days,
    usable_count,
    usable_number,
    usable_text,
    usable_time,
)
from .failures import llm_failure, session_errors
from .http_post import no_redirect_opener, post_error_detail, url_endpoint
from .otlp import _reply_excerpt, model_request_usage
from .pairing import (
    LLM_REQUEST_TYPES,
    TOOL_REQUEST_TYPES,
    Pairer,
    event_model,
    llm_pairer,
    tool_pairer,
)
from .store import TraceStore, refusal_reason


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class LangfuseConfig:
    public_key: str = ""
    secret_key: str = ""
    host: str = "https://cloud.langfuse.com"

    @property
    def auth_header(self) -> str:
        token = base64.b64encode(
            f"{self.public_key}:{self.secret_key}".encode()
        ).decode()
        return f"Basic {token}"

    @property
    def configured(self) -> bool:
        return bool(self.public_key and self.secret_key)


@dataclass
class OtlpMetricsConfig:
    endpoint: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def configured(self) -> bool:
        return bool(self.endpoint)


# ---------------------------------------------------------------------------
# Eval score reading
# ---------------------------------------------------------------------------

@dataclass
class EvalScore:
    judge: str
    score: float
    passed: bool
    threshold: float = 1.0


def _load_eval_scores(store: TraceStore, session_id: str) -> list[EvalScore]:
    eval_path = store.base_dir / session_id / "eval.json"
    if not eval_path.exists():
        return []
    try:
        data = json.loads(eval_path.read_text())
        results = data.get("results") or data.get("judges") or []
        scores = []
        for r in results:
            name = r.get("scorer") or r.get("name") or "unknown"
            score = float(r.get("score", 0.0))
            threshold = float(r.get("threshold", 1.0))
            passed = bool(r.get("passed", score >= threshold))
            scores.append(EvalScore(judge=name, score=score, passed=passed, threshold=threshold))
        return scores
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Langfuse export
# ---------------------------------------------------------------------------

# The most of a 207 or 410 body that is read. A 207 body holds one short
# result per item of the batch.
_REPLY_LIMIT = 8 * 1024 * 1024
# The most of a message from Langfuse that is printed.
_MESSAGE_CHARS = 300


@dataclass
class LangfuseAnswer:
    """What Langfuse answered one POST.

    ``sent`` is True for a 2xx answer that rejected no item. ``rejected``
    counts the items that a 207 answer lists under ``errors``, and
    ``first_error`` is the first one's status and message. ``gone`` is
    Langfuse's message with a 410 answer, "" when it sent none or when a
    207 answer rejected an item with status 410, and None otherwise.
    """

    sent: bool
    rejected: int = 0
    first_error: str = ""
    gone: str | None = None


def _one_line(text: object) -> str:
    """Return *text* as one line of at most _MESSAGE_CHARS characters.

    A line break or other white space is a space, and every other
    character that str.isprintable() rejects is removed, so a message from
    the server cannot move the cursor or forge a line.
    """
    if not isinstance(text, str):
        return ""
    kept = "".join(" " if ch.isspace() else ch for ch in text if ch.isspace() or ch.isprintable())
    return " ".join(kept.split())[:_MESSAGE_CHARS].rstrip()


def _reply_object(read) -> dict | None:
    """Return the JSON object that *read* gives, or None when it gives none."""
    try:
        value = json.loads(read(_REPLY_LIMIT).decode("utf-8"))
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def _multi_status(reply: dict | None) -> LangfuseAnswer:
    """Read a 207 answer: {"successes": [...], "errors": [{"id", "status", "message"}]}.

    Each entry of ``errors`` is an item Langfuse did not take. A body
    without an ``errors`` list counts as every item taken. An item with
    status 410 sets ``gone``, as a 410 answer does, since Langfuse Cloud
    can refuse trace and observation items one by one.
    """
    errors = reply.get("errors") if reply is not None else None
    if not isinstance(errors, list) or not errors:
        return LangfuseAnswer(sent=True)
    first = errors[0] if isinstance(errors[0], dict) else {}
    status = first.get("status")
    # Only an HTTP status is printed: JSON can give an int of any length.
    parts = [str(status)] if type(status) is int and 100 <= status <= 599 else []
    message = _one_line(first.get("message"))
    if message:
        parts.append(message)
    gone = "" if any(isinstance(error, dict) and error.get("status") == 410 for error in errors) else None
    return LangfuseAnswer(sent=False, rejected=len(errors), first_error=" ".join(parts), gone=gone)


def _lf_post(config: LangfuseConfig, path: str, body: dict) -> LangfuseAnswer:
    """POST *body* to Langfuse and return its answer.

    Any 2xx answer is sent. The ingestion endpoint answers a batch with 207
    and a result for each item, so a 207 is read with _multi_status. A 410
    keeps Langfuse's message, and any other failure only that it failed.
    """
    url = config.host.rstrip("/") + path
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": config.auth_header,
        },
        method="POST",
    )
    try:
        with no_redirect_opener().open(req, timeout=30) as resp:
            status = resp.status
            if status == 207:
                return _multi_status(_reply_object(resp.read))
    except urllib.error.HTTPError as exc:
        gone = None
        if exc.code == 410:
            reply = _reply_object(exc.read)
            gone = _one_line(reply.get("message")) if reply is not None else ""
        exc.close()
        return LangfuseAnswer(sent=False, gone=gone)
    except urllib.error.URLError:
        return LangfuseAnswer(sent=False)
    return LangfuseAnswer(sent=200 <= status < 300)


def _otel_hint(config: LangfuseConfig, session_id: str) -> str:
    """Return how to send *session_id* to Langfuse's OpenTelemetry endpoint.

    The line names only the host's scheme://host[:port], as other export
    lines do.
    """
    host = url_endpoint(config.host) or "<Langfuse host>"
    return (
        "Send it to Langfuse's OpenTelemetry endpoint instead: "
        f"agent-strace export {session_id} --format otlp-genai --endpoint {host}/api/public/otel, "
        "with the headers in docs/production.md#langfuse"
    )


def _session_to_langfuse_trace(
    meta: SessionMeta,
    events: list[TraceEvent],
) -> dict:
    """Build a Langfuse Trace ingestion body."""
    total_ms = usable_number(meta.total_duration_ms)
    duration_s = total_ms / 1000 if total_ms else None
    agent_name = usable_text(meta.agent_name)
    return {
        "id": meta.session_id,
        "name": f"agent-session ({agent_name or 'agent'})",
        "timestamp": _iso(meta.started_at),
        "metadata": {
            "agent_name": agent_name,
            "command": usable_text(meta.command),
            "tool_calls": usable_count(meta.tool_calls),
            "llm_requests": usable_count(meta.llm_requests),
            "errors": usable_count(meta.errors),
            "total_tokens": usable_count(meta.total_tokens),
        },
        "tags": ["agent-strace"],
        **({"duration": duration_s} if duration_s else {}),
    }


# The Langfuse export turns the timestamps of these events into span and
# generation times: each tool result with its paired call, each LLM response
# with its paired request, and each error linked to a request. The check
# covers every event of these types, also an unpaired call or request and an
# error that is not exported.
LANGFUSE_TIMESTAMP_EVENT_TYPES = frozenset({
    EventType.TOOL_CALL,
    EventType.TOOL_RESULT,
    EventType.LLM_REQUEST,
    EventType.LLM_RESPONSE,
    EventType.ERROR,
})


def langfuse_data_indexes(events: list[TraceEvent]) -> list[int]:
    """Return the positions of the events whose data the Langfuse export reads.

    Every tool result and LLM response is read. A tool call or LLM request is
    read only when a later result or response pairs with it under the
    pairing.py rules. An error whose parent_id names a pending LLM request
    ends that request (see Pairer.match_parent), and both are read. Any other
    error is not read, but it can pair with a tool call, which then is not
    read either.
    """
    indexes = []
    calls: Pairer[int] = tool_pairer()
    requests: Pairer[int] = llm_pairer()
    for index, event in enumerate(events):
        if event.event_type in TOOL_REQUEST_TYPES:
            calls.add(event, index)
        elif event.event_type in LLM_REQUEST_TYPES:
            requests.add(event, index)
        elif event.event_type == EventType.ERROR:
            request_index = requests.match_parent(event)
            if request_index is not None:
                indexes.extend((index, request_index))
            else:
                calls.match(event)
        elif event.event_type in (EventType.TOOL_RESULT, EventType.LLM_RESPONSE):
            indexes.append(index)
            pairer = calls if event.event_type == EventType.TOOL_RESULT else requests
            parent = pairer.match(event)
            if parent is not None:
                indexes.append(parent)
    return indexes


_ONE_HOUR_CACHE_PROVIDERS = frozenset({"Anthropic", "AWS Bedrock"})


def _usage_details(usage: TokenUsage, model: str) -> dict[str, int]:
    """Return Langfuse ``usageDetails`` for a request that read or wrote a cache.

    Langfuse prices each usage type with the model price of the same key and
    expects exclusive buckets, so ``input`` is the uncached input and the
    cache reads and writes are separate keys. Langfuse lays these keys over
    the legacy ``usage`` object, which still carries the whole input for
    older servers. A request without cache usage returns ``{}`` so its
    generation is unchanged.
    """
    if not usage.cache_read_tokens and not usage.cache_write_tokens:
        return {}
    details = {"input": usage.uncached_input_tokens}
    if usage.cache_read_tokens:
        details["input_cached_tokens"] = usage.cache_read_tokens
    long_writes = 0
    if infer_provider(model) in _ONE_HOUR_CACHE_PROVIDERS:
        # Anthropic and Bedrock price 1-hour cache writes separately.
        # OpenAI's long lifetime is 12 hours, which Langfuse has no key for.
        long_writes = min(usage.cache_write_long_tokens, usage.cache_write_tokens)
    if usage.cache_write_tokens - long_writes:
        details["input_cache_creation"] = usage.cache_write_tokens - long_writes
    if long_writes:
        details["input_cache_creation_1h"] = long_writes
    details["output"] = usage.output_tokens
    details["total"] = usage.input_tokens + usage.output_tokens
    return details


def _generation(
    session_id: str,
    req_ev: TraceEvent | None,
    ev: TraceEvent,
) -> dict:
    """Build the GENERATION for one model request.

    ``ev`` ends the request: an LLM response, or an error linked to
    ``req_ev``. A failed or cancelled request gets level ERROR and a status
    message; a completed one has neither.
    """
    start_ts = req_ev.timestamp if req_ev else ev.timestamp
    usage, _, _ = model_request_usage(req_ev.data if req_ev else {}, ev.data)
    if req_ev:
        model = req_ev.data.get("model", "") or ""
    else:
        # A response with no request (Codex records each model
        # request this way) carries its own model and input count.
        model = event_model(ev.data)
    generation = {
        "id": event_id_of(ev) or None,
        "traceId": session_id,
        "type": "GENERATION",
        "name": "llm-call",
        "startTime": _iso(start_ts),
        "endTime": _iso(ev.timestamp),
        "model": model or None,
        "usage": {
            "input": usage.input_tokens,
            "output": usage.output_tokens,
            "total": usage.input_tokens + usage.output_tokens,
        },
        "input": req_ev.data.get("prompt") if req_ev else None,
        "output": ev.data.get("text"),
    }
    usage_details = _usage_details(usage, model)
    if usage_details:
        generation["usageDetails"] = usage_details
    failure = llm_failure(ev)
    if failure is not None:
        generation["level"] = "ERROR"
        if failure.message:
            generation["statusMessage"] = failure.message
        elif failure.cancelled:
            generation["statusMessage"] = "cancelled"
        else:
            generation["statusMessage"] = "failed"
        generation["metadata"] = {"error.type": failure.error_type}
    return generation


def _events_to_langfuse_observations(
    session_id: str,
    events: list[TraceEvent],
) -> list[dict]:
    """Convert trace events to Langfuse Span/Generation observations."""
    observations = []
    calls: Pairer[TraceEvent] = tool_pairer()
    requests: Pairer[TraceEvent] = llm_pairer()

    for ev in events:
        if ev.event_type == EventType.TOOL_CALL:
            calls.add(ev)

        elif ev.event_type == EventType.ERROR:
            req_ev = requests.match_parent(ev)
            if req_ev is not None:
                # An error linked to an LLM request ends that request as a
                # failed generation.
                observations.append(_generation(session_id, req_ev, ev))
            else:
                # Other errors are not exported, but an error ends its tool call.
                calls.match(ev)

        elif ev.event_type == EventType.TOOL_RESULT:
            call = calls.match(ev)
            tool_name = ev.data.get("tool_name") or (
                call.data.get("tool_name", "tool") if call else "tool"
            )
            start_ts = call.timestamp if call else ev.timestamp
            end_ts = ev.timestamp
            observations.append({
                "id": event_id_of(ev) or None,
                "traceId": session_id,
                "type": "SPAN",
                "name": f"tool/{tool_name}",
                "startTime": _iso(start_ts),
                "endTime": _iso(end_ts),
                "input": call.data.get("arguments") if call else None,
                "output": ev.data.get("result"),
                "metadata": {"tool_name": tool_name},
            })

        elif ev.event_type == EventType.LLM_REQUEST:
            requests.add(ev)

        elif ev.event_type == EventType.LLM_RESPONSE:
            observations.append(_generation(session_id, requests.match(ev), ev))

    return [o for o in observations if o]  # drop None entries


def _scores_to_langfuse(
    session_id: str,
    scores: list[EvalScore],
) -> list[dict]:
    """Convert eval scores to Langfuse Score objects."""
    return [
        {
            "traceId": session_id,
            "name": s.judge,
            "value": s.score,
            "comment": f"threshold={s.threshold} passed={s.passed}",
            "source": "API",
        }
        for s in scores
    ]


def export_session_to_langfuse(
    store: TraceStore,
    session_id: str,
    config: LangfuseConfig,
    include_scores: bool = True,
) -> bool:
    """Export one session (trace + observations + scores) to Langfuse."""
    try:
        meta = store.load_meta(session_id)
        events = store.load_events(session_id)
    except Exception as exc:
        sys.stderr.write(f"Failed to load session {session_id}: {refusal_reason(exc)}\n")
        return False

    # Batch ingestion endpoint
    batch: list[dict] = []

    trace_body = _session_to_langfuse_trace(meta, events)
    batch.append({"type": "trace-create", "body": trace_body})

    for obs in _events_to_langfuse_observations(session_id, events):
        batch.append({"type": "observation-create", "body": obs})

    if include_scores:
        scores = _load_eval_scores(store, session_id)
        for score_body in _scores_to_langfuse(session_id, scores):
            batch.append({"type": "score-create", "body": score_body})

    answer = _lf_post(config, "/api/public/ingestion", {"batch": batch})
    if answer.sent:
        sys.stderr.write(
            f"Langfuse: exported session {session_id[:12]} "
            f"({len(events)} events, {len(batch)} items)\n"
        )
    elif answer.rejected:
        first = f"; the first: {answer.first_error}" if answer.first_error else ""
        sys.stderr.write(
            f"Langfuse: rejected {answer.rejected} of {len(batch)} items "
            f"for session {session_id[:12]}{first}\n"
        )
        if answer.gone is not None:
            sys.stderr.write(f"  {_otel_hint(config, session_id)}\n")
    else:
        sys.stderr.write(f"Langfuse: export failed for session {session_id[:12]}\n")
        if answer.gone is not None:
            # Langfuse Cloud refuses trace and observation items here for
            # newer projects and takes them at its OpenTelemetry endpoint.
            said = f": {answer.gone}" if answer.gone else ""
            sys.stderr.write(f"  Langfuse answered 410 Gone{said}\n")
            sys.stderr.write(f"  {_otel_hint(config, session_id)}\n")
    return answer.sent


# ---------------------------------------------------------------------------
# OTLP metrics export
# ---------------------------------------------------------------------------

def _otlp_gauge(
    name: str,
    value: float,
    attributes: dict[str, str],
    timestamp_ns: int,
) -> dict:
    """Build a single OTLP gauge data point."""
    return {
        "name": name,
        "gauge": {
            "dataPoints": [{
                "attributes": [
                    {"key": k, "value": {"stringValue": str(v)}}
                    for k, v in attributes.items()
                ],
                "timeUnixNano": str(timestamp_ns),
                "asDouble": float(value),
            }]
        },
    }


# _session_metrics reads the data of every event of these types.
METRICS_DATA_EVENT_TYPES = frozenset({EventType.TOOL_CALL, EventType.FILE_WRITE})


def _session_metrics(
    store: TraceStore,
    meta: SessionMeta,
) -> dict[str, float]:
    """Extract behavioral metrics for a session.

    ``agent_strace.session.cost_usd`` is the `agent-strace cost` total. It is
    left out when the session cannot be priced: its events cannot be read,
    or that command refuses the session.
    """
    from .cost import session_cost

    loaded = True
    try:
        events = store.load_events(meta.session_id)
    except Exception:
        events = []
        loaded = False

    tool_calls = 0
    errors = session_errors(events).errors
    retries = 0
    files_written: set[str] = set()
    prev_tool: str | None = None
    run = 0

    for ev in events:
        if ev.event_type == EventType.TOOL_CALL:
            tool_calls += 1
            name = ev.data.get("tool_name", "")
            if name == prev_tool:
                run += 1
                if run >= 2:
                    retries += 1
            else:
                prev_tool = name
                run = 0
        elif ev.event_type == EventType.FILE_WRITE:
            path = str_field(ev.data, "path", "") or str_field(ev.data, "file_path", "")
            if path:
                files_written.add(path)

    metrics: dict[str, float] = {}
    if loaded:
        try:
            metrics["agent_strace.session.cost_usd"] = session_cost(
                events, session_id=meta.session_id
            )
        except ValueError:
            pass
    duration_s = (usable_number(meta.total_duration_ms) or 0.0) / 1000

    metrics.update({
        "agent_strace.session.error_rate": errors / max(tool_calls, 1),
        "agent_strace.session.retry_rate": retries / max(tool_calls, 1),
        "agent_strace.session.blast_radius": float(len(files_written)),
        "agent_strace.session.duration_s": duration_s,
        "agent_strace.session.tool_calls": float(tool_calls),
    })
    return metrics


def export_metrics_to_otlp(
    store: TraceStore,
    session_ids: list[str],
    config: OtlpMetricsConfig,
    include_scores: bool = True,
) -> bool:
    """Export behavioral metrics and eval scores as OTLP gauge metrics."""
    metrics: list[dict] = []
    ts_ns = int(time.time() * 1_000_000_000)

    for sid in session_ids:
        try:
            meta = store.load_meta(sid)
        except Exception:
            continue

        attrs = {
            "session_id": sid[:12],
            "agent_name": usable_text(meta.agent_name) or "unknown",
        }

        session_m = _session_metrics(store, meta)
        for metric_name, value in session_m.items():
            metrics.append(_otlp_gauge(metric_name, value, attrs, ts_ns))

        if include_scores:
            for score in _load_eval_scores(store, sid):
                score_attrs = {**attrs, "judge": score.judge}
                metrics.append(_otlp_gauge(
                    "agent_strace.eval.score", score.score, score_attrs, ts_ns
                ))

    if not metrics:
        sys.stderr.write("No metrics to export.\n")
        return True

    payload = json.dumps({
        "resourceMetrics": [{
            "resource": {
                "attributes": [
                    {"key": "service.name", "value": {"stringValue": "agent-strace"}}
                ]
            },
            "scopeMetrics": [{
                "scope": {"name": "agent-strace"},
                "metrics": metrics,
            }],
        }]
    }).encode()

    url = config.endpoint.rstrip("/") + "/v1/metrics"
    req_headers = {"Content-Type": "application/json"}
    req_headers.update(config.headers)
    # As trace export does: any 2xx answer is success, and a failure line
    # names only scheme://host[:port], because the rest can carry a token.
    shown = url_endpoint(url)
    target = f" to {shown}" if shown else ""

    try:
        req = urllib.request.Request(url, data=payload, headers=req_headers, method="POST")
        with no_redirect_opener().open(req, timeout=30) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        excerpt = _reply_excerpt(exc)
        sys.stderr.write(f"OTLP metrics export{target} failed: {post_error_detail(exc)}\n")
        if excerpt:
            sys.stderr.write(f"  {excerpt}\n")
        return False
    except Exception as exc:
        # http.client refuses a header with a newline by a ValueError that
        # repeats it, and a header can be a secret; post_error_detail gives
        # only its class name.
        sys.stderr.write(f"OTLP metrics export{target} failed: {post_error_detail(exc)}\n")
        return False
    if not 200 <= status < 300:
        # The opener raises HTTPError for every other status; this keeps a
        # non-2xx answer from ever being reported as exported.
        sys.stderr.write(f"OTLP metrics export{target} failed: HTTP {status}\n")
        return False

    sys.stderr.write(
        f"OTLP metrics: exported {len(metrics)} data points "
        f"for {len(session_ids)} session(s)\n"
    )
    return True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _iso(ts: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------

def _loadable_events(store: TraceStore, session_ids: list[str]):
    """Yield (session_id, events) for each session the export can load."""
    for sid in session_ids:
        try:
            store.load_meta(sid)
            events = store.load_events(sid)
        except Exception:
            continue
        yield sid, events


def _require_usable_started_at(meta: SessionMeta, *, session_id: str | None = None) -> None:
    """Raise UnusableTimestampError if started_at is not a Unix time in seconds.

    Langfuse reads started_at for the trace timestamp. It reads no ended_at,
    so ended_at is not checked. The message never includes the value.
    """
    if usable_time(meta.started_at) is None:
        subject = f"session {session_id}" if session_id else "session"
        raise UnusableTimestampError(f"{subject} started_at must be a Unix time in seconds")


def cmd_export_scores(args) -> int:
    """Handle: agent-strace export --scores --backend langfuse|otlp"""
    import os
    store = TraceStore(args.trace_dir)
    backend = getattr(args, "backend", "langfuse") or "langfuse"
    include_scores = getattr(args, "scores", False)
    since_raw = getattr(args, "since", None)
    session_arg = getattr(args, "session_id", None)

    # Resolve sessions
    if session_arg:
        found = store.find_session(session_arg)
        if not found:
            sys.stderr.write(f"Session not found: {session_arg}\n")
            return 1
        session_ids = [found]
    elif since_raw is not None:
        days = parse_since_days(since_raw)
        if days is None:
            sys.stderr.write(f"invalid --since value: {SINCE_DAYS_FORM}\n")
            return 1
        cutoff = time.time() - days * 86400
        try:
            sessions = _export_sessions(store, validate_events=False)
        except ValueError as exc:
            sys.stderr.write(f"Error: {inert(str(exc))}\n")
            return 1
        session_ids = [m.session_id for m in sessions if m.started_at >= cutoff]
    else:
        latest = store.get_latest_session_id()
        session_ids = [latest] if latest else []

    if not session_ids:
        sys.stderr.write("No sessions found.\n")
        return 1
    multi = not session_arg and since_raw is not None

    if backend == "langfuse":
        config = LangfuseConfig(
            public_key=(
                getattr(args, "langfuse_public_key", None)
                or os.environ.get("LANGFUSE_PUBLIC_KEY", "")
            ),
            secret_key=(
                getattr(args, "langfuse_secret_key", None)
                or os.environ.get("LANGFUSE_SECRET_KEY", "")
            ),
            host=(
                getattr(args, "langfuse_host", None)
                or os.environ.get("LANGFUSE_HOST", "https://cloud.langfuse.com")
            ),
        )
        if not config.configured:
            sys.stderr.write(
                "Langfuse credentials not set. "
                "Set LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY, "
                "or use --langfuse-public-key / --langfuse-secret-key.\n"
            )
            return 1

        for sid, events in _loadable_events(store, session_ids):
            require_object_event_data(
                events,
                indexes=langfuse_data_indexes(events),
                session_id=sid if multi else None,
            )
            require_usable_timestamps(
                events,
                event_types=LANGFUSE_TIMESTAMP_EVENT_TYPES,
                session_id=sid if multi else None,
            )
            _require_usable_started_at(store.load_meta(sid), session_id=sid if multi else None)
        success = 0
        for sid in session_ids:
            if export_session_to_langfuse(store, sid, config, include_scores=include_scores):
                success += 1
        sys.stdout.write(f"Langfuse: {success}/{len(session_ids)} sessions exported.\n")
        return 0 if success == len(session_ids) else 1

    elif backend == "otlp":
        endpoint = (
            getattr(args, "otlp_endpoint", None)
            or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "")
        )
        if not endpoint:
            sys.stderr.write(
                "OTLP endpoint not set. "
                "Set OTEL_EXPORTER_OTLP_ENDPOINT or use --otlp-endpoint.\n"
            )
            return 1

        headers_raw = (
            getattr(args, "otlp_headers", None)
            or os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", "")
        )
        headers: dict[str, str] = {}
        if headers_raw:
            for pair in headers_raw.split(","):
                if "=" in pair:
                    k, _, v = pair.partition("=")
                    headers[k.strip()] = v.strip()

        for sid, events in _loadable_events(store, session_ids):
            require_object_event_data(
                events,
                event_types=METRICS_DATA_EVENT_TYPES,
                session_id=sid if multi else None,
            )
        config_otlp = OtlpMetricsConfig(endpoint=endpoint, headers=headers)
        ok = export_metrics_to_otlp(
            store, session_ids, config_otlp, include_scores=include_scores
        )
        return 0 if ok else 1

    else:
        sys.stderr.write(f"Unknown backend: {backend!r}. Use 'langfuse' or 'otlp'.\n")
        return 1
