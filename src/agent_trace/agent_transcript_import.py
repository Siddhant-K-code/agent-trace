"""Import GitHub Copilot ``events.jsonl`` files and Codex rollouts as sessions.

GitHub Copilot CLI and the Copilot app write every session to
``<COPILOT_HOME>/session-state/<id>/events.jsonl``. Codex writes each thread
to ``<CODEX_HOME>/sessions/**/rollout-*.jsonl``. ``agent-strace import``
reads both into a full session: prompts, assistant text, tool calls paired
with their outcomes, subagents, model usage and errors.

Neither format is documented, so every field is read defensively: a record
or field of an unexpected shape is skipped and counted, never trusted.
Reasoning text, encrypted content, Codex base instructions and the context
Codex injects as user and developer messages are never stored.

:func:`enrich_session` adds what Copilot hooks cannot see to a hook-captured
session: model usage, the outcome of a tool call that never got one (such as
a denied tool) and, only when asked, assistant response text. It never adds
content less redacted than the session already holds.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .aw_session_import import (
    _content_value,
    _cut,
    _native_usage,
    _whole_number,
    normalize_usage,
)
from .failures import count_session_errors
from .inert import inert
from .jsonl_import import _log_lines, _resolve, _too_deep, _usable_session_id
from .models import EventType, SessionMeta, TraceEvent, usable_number, usable_time
from .pairing import link_response
from .redact import redact_data_with_status
from .store import TraceStore
from .transcript_import import (
    _COPILOT_NOT_PROMPT,
    _mapping,
    _text,
    _timestamp,
    _unwrap_shell,
    default_copilot_dir,
    transcript_format,
)

COPILOT_IMPORT_MODE = "copilot-transcript-import"
CODEX_IMPORT_MODE = "codex-transcript-import"
ENRICH_MODE = "transcript-enrichment"
# session_start modes this module writes. Each records the redaction mode it
# applied, as hook starts do.
TRANSCRIPT_START_MODES = frozenset({COPILOT_IMPORT_MODE, CODEX_IMPORT_MODE, ENRICH_MODE})

COPILOT_AGENT = "github-copilot"
CODEX_AGENT = "openai-codex"

# AGENT_STRACE_ENRICH=1 enriches a Copilot hook session from its
# events.jsonl when it ends; "text" also adds assistant response text.
ENRICH_ENV = "AGENT_STRACE_ENRICH"
ENRICH_METADATA = "1"
ENRICH_TEXT = "text"
# The sessionEnd hook reads at most this much, for at most this long.
HOOK_MAX_BYTES = 64 * 1024 * 1024
HOOK_TIME_LIMIT = 3.0

_MAX_CONVERSATION_ID_LEN = 256
_UUID_IN_NAME = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
_EXIT_CODE_TEXT = re.compile(
    r"^(?:Exit code:|Process exited with code)\s*(-?\d+)", re.MULTILINE,
)
_SCRIPT_FAILED_TEXT = re.compile(r"^Script failed\b")
_FAILED_STATUSES = frozenset({"failed", "error", "errored", "declined", "denied", "cancelled"})

# Structural Copilot records: read for times and models, never listed as skipped.
_COPILOT_STRUCTURE = frozenset({
    "session.shutdown", "session.model_change",
    "assistant.turn_start", "assistant.turn_end",
})
_COPILOT_SUBAGENT_STOPS = frozenset({"subagent.completed", "subagent.failed"})
_CODEX_TOOL_ITEMS = frozenset({"CommandExecution", "McpToolCall", "FileChange"})


class TranscriptImportError(ValueError):
    """The transcript cannot be imported or used to enrich a session."""


class _Overrun(Exception):
    """A bounded read went over its size or time limit."""


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _read(
    path: Path, *, max_bytes: int | None = None, deadline: float | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Return ``(records, unreadable)``: the file's JSON objects and the lines that were not.

    With ``max_bytes`` or ``deadline`` (a ``time.monotonic()`` value) set, a
    file that is larger or takes longer raises :class:`_Overrun`.
    """
    if max_bytes is not None:
        try:
            size = os.stat(path).st_size
        except OSError:
            size = 0  # _log_lines reports a missing or unreadable file.
        if size > max_bytes:
            raise _Overrun(f"the transcript is {size} bytes, over the {max_bytes}-byte limit")
    records: list[dict[str, Any]] = []
    unreadable = 0
    read = 0
    for line in _log_lines(path):
        if deadline is not None and time.monotonic() > deadline:
            raise _Overrun("reading the transcript took too long")
        read += len(line)
        if max_bytes is not None and read > max_bytes:
            raise _Overrun(f"the transcript grew over the {max_bytes}-byte limit")
        line = line.strip()
        if not line:
            continue
        try:
            line.encode("utf-8")
            raw = json.loads(line)
        except (UnicodeEncodeError, ValueError, RecursionError):
            unreadable += 1
            continue
        if not isinstance(raw, dict) or _too_deep(raw):
            unreadable += 1
            continue
        records.append(raw)
    return records, unreadable


def _first_record(path: Path, limit: int = 4 * 1024 * 1024) -> Mapping[str, Any]:
    """Return the first JSON object of ``path``, or ``{}``; reads one line of at most ``limit`` characters."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            while True:
                line = handle.readline(limit + 1)
                if not line or len(line) > limit:
                    return {}
                if line.strip():
                    break
    except OSError:
        return {}
    try:
        raw = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if isinstance(value, dict) and not _too_deep(value):
        return value
    return None


def _conversation_id(raw: object, session_id: str) -> str:
    """Return the agent's own session ID when the local ID was derived from it, else "".

    The rule of ``hooks._native_conversation_id``.
    """
    if not isinstance(raw, str) or not raw or not session_id:
        return ""
    if len(raw) > _MAX_CONVERSATION_ID_LEN:
        return ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return ""
    return raw if raw[:16] == session_id else ""


def _first_time(records: list[dict[str, Any]], path: Path) -> float:
    for record in records:
        when = _timestamp(record.get("timestamp"))
        if when is not None:
            return when
    try:
        mtime = usable_time(os.stat(path).st_mtime)
    except OSError:
        mtime = None
    return mtime if mtime is not None else time.time()


def _last_time(records: list[dict[str, Any]]) -> float | None:
    times = [_timestamp(record.get("timestamp")) for record in records]
    usable = [when for when in times if when is not None]
    return max(usable) if usable else None


def _parts_text(content: object, types: tuple[str, ...]) -> str:
    """Join the text of content parts whose type is in ``types`` (case-insensitive)."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if not isinstance(part, Mapping):
            continue
        kind = _text(part.get("type")).lower()
        if kind in types and isinstance(part.get("text"), str):
            parts.append(part["text"])
        elif "image" in kind:
            parts.append("[image]")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Event builder
# ---------------------------------------------------------------------------

class _Builder:
    """Collect events in memory; times never go backwards."""

    def __init__(self, redact: bool, start: float) -> None:
        self.redact = redact
        self.last = start
        self.events: list[TraceEvent] = []
        self.hits: list[TraceEvent] = []
        self.skipped: Counter[str] = Counter()
        self.calls: dict[str, TraceEvent] = {}
        self.outcomes: set[str] = set()
        self.usage_ids: set[str] = set()
        self.message_ids: set[str] = set()
        self.total_tokens = 0
        self.usage_records = 0
        self.reordered = 0

    def add(
        self,
        event_type: EventType,
        raw_ts: object,
        data: dict[str, Any],
        record_type: str,
        scope: Mapping[str, Any] | None = None,
        *,
        hit: bool = False,
    ) -> TraceEvent:
        if scope:
            data.update(scope)
        data["source_type"] = record_type
        when = _timestamp(raw_ts)
        if when is None:
            when = self.last
        elif when < self.last:
            # Store order is time order: an earlier time is kept, not used.
            data["source_timestamp"] = when
            self.reordered += 1
            when = self.last
        self.last = when
        event = TraceEvent(event_type=event_type, timestamp=when, data=data)
        if hit:
            self.hits.append(event)
        self.events.append(event)
        return event

    def text(
        self, event_type: EventType, key: str, value: object, raw_ts: object,
        record_type: str, scope: Mapping[str, Any], extra: Mapping[str, Any] | None = None,
    ) -> TraceEvent:
        text, hit = _cut(value, self.redact)
        data: dict[str, Any] = {key: text}
        if extra:
            data.update(extra)
        return self.add(event_type, raw_ts, data, record_type, scope, hit=hit)

    def tool_call(
        self, call_id: str, tool_name: str, arguments: object, raw_ts: object,
        record_type: str, scope: Mapping[str, Any], extra: Mapping[str, Any] | None = None,
    ) -> TraceEvent | None:
        if call_id and call_id in self.calls:
            self.skipped[f"{record_type} (repeated call)"] += 1
            return None
        data: dict[str, Any] = {"tool_name": tool_name or "unknown"}
        hit = False
        if isinstance(arguments, str):
            parsed = _json_object(arguments)
            if parsed is not None:
                arguments = parsed
        if isinstance(arguments, Mapping):
            # The store redacts structured data when it writes it.
            data["arguments"] = dict(arguments)
        elif arguments not in (None, ""):
            data["arguments"], hit = _cut(arguments, self.redact)
        if extra:
            data.update(extra)
        if call_id:
            data["tool_use_id"] = call_id
        event = self.add(EventType.TOOL_CALL, raw_ts, data, record_type, scope, hit=hit)
        if call_id:
            self.calls[call_id] = event
        return event

    def tool_outcome(
        self, call_id: str, failed: bool | None, output: object, raw_ts: object,
        record_type: str, scope: Mapping[str, Any], *, error_type: str = "",
        exit_code: int | None = None, duration_ms: float | None = None,
    ) -> TraceEvent | None:
        call = self.calls.get(call_id) if call_id else None
        if call is None:
            self.skipped[f"{record_type} (no matching call)"] += 1
            return None
        if call_id in self.outcomes:
            self.skipped[f"{record_type} (repeated outcome)"] += 1
            return None
        self.outcomes.add(call_id)
        text, hit = _cut(output if output is not None else "", self.redact)
        data: dict[str, Any] = {"tool_name": call.data.get("tool_name", "unknown")}
        if failed:
            event_type = EventType.ERROR
            data["error"] = text
            if error_type:
                data["error_type"] = error_type
        else:
            event_type = EventType.TOOL_RESULT
            data["result"] = text
            if failed is False:
                data["success"] = True
        if exit_code is not None:
            data["exit_code"] = exit_code
        data["tool_use_id"] = call_id
        event = self.add(event_type, raw_ts, data, record_type, scope, hit=hit)
        link_response(event, call.event_id, call.timestamp)
        if duration_ms is not None:
            event.duration_ms = duration_ms
        return event

    def usage(
        self, message_id: str, model: str, provider: str, usage: dict[str, int],
        total: int, native: Mapping[str, Any], raw_ts: object, record_type: str,
        scope: Mapping[str, Any], duration_ms: float | None = None,
    ) -> TraceEvent | None:
        if message_id:
            if message_id in self.usage_ids:
                self.skipped[f"{record_type} (repeated usage)"] += 1
                return None
            self.usage_ids.add(message_id)
        data: dict[str, Any] = {}
        if model:
            data["model"] = model
        if provider:
            data["provider"] = provider
        if message_id:
            data["message_id"] = message_id
        data["usage"] = usage
        if native:
            data["native_usage"] = dict(native)
        event = self.add(EventType.ASSISTANT_RESPONSE, raw_ts, data, record_type, scope)
        if duration_ms is not None:
            event.duration_ms = duration_ms
        self.total_tokens += total
        self.usage_records += 1
        return event


def _finish(
    store: TraceStore,
    builder: _Builder,
    path: Path,
    records: list[dict[str, Any]],
    *,
    session_id: str,
    conversation_id: str,
    agent_name: str,
    command: str,
    start: float,
    start_data: dict[str, Any],
    merge: bool,
) -> tuple[str, bool]:
    from .hooks import REDACTION_MODE_KEY, REDACTION_OFF, REDACTION_ON

    last = _last_time(records)
    ended = max(builder.last, last if last is not None else start)
    start_data[REDACTION_MODE_KEY] = REDACTION_ON if store.redact else REDACTION_OFF
    tool_calls = sum(1 for event in builder.events if event.event_type == EventType.TOOL_CALL)
    errors = count_session_errors(builder.events)
    duration = usable_number((ended - start) * 1000) or 0.0
    meta = SessionMeta(
        session_id=session_id,
        started_at=start,
        ended_at=ended,
        agent_name=agent_name,
        command=command,
        tool_calls=tool_calls,
        # Usage records are model responses with no request event; validate
        # checks llm_requests against llm_request events.
        llm_requests=0,
        errors=errors,
        total_tokens=builder.total_tokens,
        total_duration_ms=duration,
        conversation_id=conversation_id,
    )
    end_data: dict[str, Any] = {
        "duration_ms": duration,
        "tool_calls": tool_calls,
        "total_tokens": builder.total_tokens,
        "usage_records": builder.usage_records,
        "source": str(path),
    }
    if builder.reordered:
        end_data["reordered_times"] = builder.reordered
    if builder.skipped:
        end_data["skipped_records"] = dict(sorted(builder.skipped.items()))
    events = [
        TraceEvent(event_type=EventType.SESSION_START, timestamp=start, data=start_data),
        *builder.events,
        TraceEvent(event_type=EventType.SESSION_END, timestamp=ended, data=end_data),
    ]
    for event in events:
        event.session_id = session_id
        # A resume start records the mode too.
        if (
            event.event_type == EventType.SESSION_START
            and REDACTION_MODE_KEY not in event.data
        ):
            event.data[REDACTION_MODE_KEY] = start_data[REDACTION_MODE_KEY]

    if merge:
        store.create_session(meta)
    elif store.create_session(meta, if_missing=True) is None:
        return session_id, False
    for event in builder.hits:
        event.redacted = True
        sys.stderr.write("agent-strace: redacted secrets from trace event\n")
    store.append_events(session_id, events)
    return session_id, True


# ---------------------------------------------------------------------------
# GitHub Copilot events.jsonl
# ---------------------------------------------------------------------------

def _copilot_agent_types(records: list[dict[str, Any]]) -> dict[str, str]:
    types: dict[str, str] = {}
    for record in records:
        if record.get("type") != "subagent.started":
            continue
        data = _mapping(record.get("data"))
        agent_type = _text(data.get("agentType")) or _text(data.get("agentName"))
        if not agent_type:
            continue
        for key in (_text(record.get("agentId")), _text(data.get("toolCallId"))):
            if key:
                types.setdefault(key, agent_type)
    return types


def _copilot_scope_id(record: Mapping[str, Any], data: Mapping[str, Any]) -> str:
    return _text(record.get("agentId")) or _text(data.get("parentToolCallId"))


def _copilot_scope(
    record: Mapping[str, Any], data: Mapping[str, Any], agent_types: Mapping[str, str],
) -> dict[str, Any]:
    agent_id = _copilot_scope_id(record, data)
    if not agent_id:
        return {"context_stream": "main"}
    scope: dict[str, Any] = {
        "agent_id": agent_id,
        "source_agent_id": agent_id,
        "is_sidechain": True,
        "context_stream": f"sidechain:{agent_id}",
    }
    agent_type = agent_types.get(agent_id)
    if agent_type:
        scope["agent_type"] = agent_type
    return scope


def _copilot_session_id(records: list[dict[str, Any]], path: Path) -> tuple[str, str]:
    """Return ``(session_id, conversation_id)`` for a Copilot events.jsonl."""
    native = _text(_mapping(records[0].get("data")).get("sessionId"))
    session_id = _usable_session_id(native[:16])
    if session_id:
        return session_id, _conversation_id(native, session_id)
    # The session-state directory is named after the session.
    session_id = _usable_session_id(path.parent.name[:16])
    if not session_id:
        raise TranscriptImportError("no usable session ID in the transcript or its directory name")
    return session_id, ""


def _copilot_error(data: Mapping[str, Any]) -> tuple[object, str]:
    """Return ``(message, error_type)`` from a failed tool completion."""
    error = data.get("error")
    if isinstance(error, Mapping):
        code = error.get("code")
        error_type = str(code) if isinstance(code, (str, int)) and not isinstance(code, bool) else ""
        message = error.get("message")
        if message not in (None, ""):
            return message, error_type
        return _copilot_result(data), error_type
    if isinstance(error, str) and error:
        return error, ""
    return _copilot_result(data), ""


def _copilot_result(data: Mapping[str, Any]) -> object:
    result = data.get("result")
    if isinstance(result, Mapping):
        for key in ("content", "detailedContent", "textResultForLlm"):
            value = result.get(key)
            if value not in (None, ""):
                return _content_value(value)
        return ""
    return _content_value(result) if result is not None else ""


def _copilot_usage(
    builder: _Builder, record: Mapping[str, Any], data: Mapping[str, Any],
    model: str, scope: Mapping[str, Any],
) -> None:
    record_type = record["type"]
    raw = data.get("usage")
    if not isinstance(raw, Mapping):
        builder.skipped[f"{record_type} (no usage)"] += 1
        return
    shaped = normalize_usage(
        {
            **raw,
            "inputTokensIncludeCache": True,
            "reasoningOutputTokens": raw.get("reasoningTokens"),
        },
        COPILOT_AGENT,
    )
    if shaped is None:
        builder.skipped[f"{record_type} (no usage)"] += 1
        return
    usage, whole_input = shaped
    accounting = _mapping(raw.get("accounting"))
    message_id = (
        _text(accounting.get("usageId")) or _text(raw.get("apiCallId"))
        or _text(raw.get("providerCallId"))
    )
    builder.usage(
        message_id,
        _text(raw.get("model")) or model,
        COPILOT_AGENT,
        usage,
        whole_input + usage.get("output_tokens", 0),
        _native_usage(raw),
        record.get("timestamp"),
        record_type,
        scope,
        usable_number(raw.get("duration")),
    )


def _copilot_subagent(
    builder: _Builder, record: Mapping[str, Any], data: Mapping[str, Any],
    agent_types: Mapping[str, str],
) -> None:
    record_type = record["type"]
    agent_id = _text(record.get("agentId")) or _text(data.get("toolCallId"))
    payload: dict[str, Any] = {}
    if agent_id:
        payload["agent_id"] = agent_id
    name = _text(data.get("agentName"))
    if name:
        payload["agent_name"] = name
    agent_type = _text(data.get("agentType")) or agent_types.get(agent_id, "") or name
    if agent_type:
        payload["agent_type"] = agent_type
    call_id = _text(data.get("toolCallId"))
    if call_id:
        payload["tool_use_id"] = call_id
    model = _text(data.get("model"))
    if model:
        payload["model"] = model
    if record_type == "subagent.failed":
        payload["outcome"] = "failed"
        error = data.get("error")
        if error not in (None, ""):
            payload["error"], hit = _cut(_content_value(error), builder.redact)
        else:
            hit = False
    else:
        hit = False
        if data.get("cancelled") is True:
            payload["outcome"] = "cancelled"
    for key, field in (
        ("durationMs", "duration_ms"), ("totalTokens", "total_tokens"),
        ("totalToolCalls", "total_tool_calls"),
    ):
        if usable_number(data.get(key)) is not None:
            payload[field] = data[key]
    event_type = (
        EventType.SUBAGENT_START if record_type == "subagent.started" else EventType.SUBAGENT_STOP
    )
    builder.add(event_type, record.get("timestamp"), payload, record_type,
                {"context_stream": "main"}, hit=hit)


def _map_copilot(
    builder: _Builder, records: list[dict[str, Any]], *, model: str,
) -> None:
    agent_types = _copilot_agent_types(records)
    for index, record in enumerate(records):
        record_type = record.get("type")
        if not isinstance(record_type, str) or not record_type:
            builder.skipped["(no type)"] += 1
            continue
        data = _mapping(record.get("data"))
        raw_ts = record.get("timestamp")
        scope = _copilot_scope(record, data, agent_types)
        if record_type == "session.start":
            if index:
                builder.skipped[f"{record_type} (repeated)"] += 1
        elif record_type == "session.resume":
            model = _text(data.get("selectedModel")) or model
            resume: dict[str, Any] = {"source": "resume", "mode": COPILOT_IMPORT_MODE}
            if model:
                resume["model"] = model
            cwd = _text(_mapping(data.get("context")).get("cwd"))
            if cwd:
                resume["cwd"] = cwd
            builder.add(EventType.SESSION_START, raw_ts, resume, record_type)
        elif record_type == "session.model_change":
            model = _text(data.get("newModel")) or model
        elif record_type in _COPILOT_STRUCTURE:
            continue
        elif record_type == "user.message":
            if _COPILOT_NOT_PROMPT.match(_text(data.get("source")).strip()):
                builder.skipped[f"{record_type} (not a prompt)"] += 1
                continue
            builder.text(EventType.USER_PROMPT, "prompt", _content_value(data.get("content")),
                         raw_ts, record_type, scope)
        elif record_type == "assistant.message":
            content = _content_value(data.get("content"))
            if not isinstance(content, str) or not content.strip():
                builder.skipped[f"{record_type} (no text)"] += 1
                continue
            message_id = _text(data.get("messageId"))
            if message_id and message_id in builder.message_ids:
                builder.skipped[f"{record_type} (repeated)"] += 1
                continue
            if message_id:
                builder.message_ids.add(message_id)
            extra: dict[str, Any] = {}
            message_model = _text(data.get("model")) or model
            if message_model:
                extra["model"] = message_model
            if message_id:
                extra["source_message_id"] = message_id
            builder.text(EventType.ASSISTANT_RESPONSE, "text", content, raw_ts,
                         record_type, scope, extra)
        elif record_type == "tool.execution_start":
            extra = {}
            server = _text(data.get("mcpServerName"))
            if server:
                extra["mcp_server_name"] = server
            builder.tool_call(
                _text(data.get("toolCallId")), _text(data.get("toolName")),
                data.get("arguments"), raw_ts, record_type, scope, extra,
            )
        elif record_type == "tool.execution_complete":
            failed = data.get("success") is False
            if failed:
                output, error_type = _copilot_error(data)
            else:
                output, error_type = _copilot_result(data), ""
            shell = _mapping(data.get("shellExecution"))
            builder.tool_outcome(
                _text(data.get("toolCallId")),
                True if failed else (False if data.get("success") is True else None),
                output, raw_ts, record_type, scope,
                error_type=error_type,
                exit_code=_whole_number(shell.get("exitCode")),
            )
        elif record_type == "session.usage_record":
            _copilot_usage(builder, record, data, model, scope)
        elif record_type == "subagent.started" or record_type in _COPILOT_SUBAGENT_STOPS:
            _copilot_subagent(builder, record, data, agent_types)
        elif record_type == "session.error":
            text, hit = _cut(_content_value(data.get("message")), builder.redact)
            payload: dict[str, Any] = {"error": text}
            error_type = _text(data.get("errorType"))
            if error_type:
                payload["error_type"] = error_type
            status = _whole_number(data.get("statusCode"))
            if status is not None:
                payload["status_code"] = status
            builder.add(EventType.ERROR, raw_ts, payload, record_type, scope, hit=hit)
        else:
            builder.skipped[record_type] += 1


def import_copilot_transcript(
    path: str | Path, store: TraceStore, *, merge: bool = False,
) -> tuple[str, bool]:
    """Import a Copilot ``events.jsonl`` into ``store``; return ``(session_id, written)``.

    The session ID is the first 16 characters of Copilot's session ID, the
    ID the Copilot hooks use, so a file imported twice, or a session the
    hooks captured, is not duplicated: ``written`` is False when the
    session already exists and ``merge`` is not set. Events are built in
    memory and written together, so a file that fails leaves nothing.
    """
    path = _resolve(path)
    records, unreadable = _read(path)
    if not records or transcript_format(records[0]) != "copilot":
        raise TranscriptImportError(
            "not a GitHub Copilot events.jsonl: its first record is not a "
            "session.start written by copilot-agent"
        )
    session_id, conversation_id = _copilot_session_id(records, path)
    first = _mapping(records[0].get("data"))
    context = _mapping(first.get("context"))
    model = _text(first.get("selectedModel"))
    start = _first_time(records, path)

    builder = _Builder(store.redact, start)
    if unreadable:
        builder.skipped["(unreadable line)"] += unreadable
    _map_copilot(builder, records, model=model)

    start_data: dict[str, Any] = {"mode": COPILOT_IMPORT_MODE, "transcript_path": str(path)}
    if model:
        start_data["model"] = model
    cwd = _text(context.get("cwd"))
    if cwd:
        start_data["cwd"] = cwd
    version = _text(first.get("copilotVersion"))
    if version:
        start_data["copilot_version"] = version
    return _finish(
        store, builder, path, records,
        session_id=session_id,
        conversation_id=conversation_id,
        agent_name=COPILOT_AGENT,
        command=f"imported from {path.parent.name}/{path.name} (GitHub Copilot transcript)",
        start=start,
        start_data=start_data,
        merge=merge,
    )


# ---------------------------------------------------------------------------
# Codex rollouts
# ---------------------------------------------------------------------------

def _codex_output(output: object) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return _parts_text(output, ("input_text", "output_text", "text"))
    if isinstance(output, Mapping):
        return _text(output.get("content")) or json.dumps(output, ensure_ascii=False, default=str)
    return ""


def _codex_failure(text: str, record_type: str) -> tuple[bool | None, int | None]:
    """Return ``(failed, exit_code)`` from a Codex tool output; ``failed`` None when unknown."""
    parsed = _json_object(text) if text.startswith("{") else None
    if parsed is not None:
        exit_code = _whole_number(_mapping(parsed.get("metadata")).get("exit_code"))
        if exit_code is not None:
            return exit_code != 0, exit_code
    match = _EXIT_CODE_TEXT.search(text[:4096])
    if match:
        exit_code = int(match.group(1))
        return exit_code != 0, exit_code
    if record_type == "custom_tool_call_output" and _SCRIPT_FAILED_TEXT.match(text):
        return True, None
    return None, None


def _codex_tool_name(payload: Mapping[str, Any]) -> str:
    name = _text(payload.get("name"))
    namespace = _text(payload.get("namespace"))
    if not namespace:
        return name
    # Codex hooks name a namespaced tool by joining the two, as
    # "collaborationspawn_agent"; an MCP namespace keeps its separator.
    if namespace.startswith("mcp__") and not namespace.endswith("_"):
        return f"{namespace}__{name}"
    return f"{namespace}{name}"


def _codex_item(
    builder: _Builder, record: Mapping[str, Any], payload: Mapping[str, Any],
    item: Mapping[str, Any], scope: Mapping[str, Any],
) -> None:
    kind = _text(item.get("type"))
    label = f"item_completed {kind}"
    item_id = _text(item.get("id"))
    if item_id and item_id in builder.calls:
        builder.skipped[f"{label} (already recorded)"] += 1
        return
    raw_ts = record.get("timestamp")
    status = _text(item.get("status")).lower()
    exit_code: int | None = None
    output: object
    if kind == "CommandExecution":
        command = item.get("command")
        if isinstance(command, list) and all(isinstance(part, str) for part in command):
            command = _unwrap_shell(command)
        arguments: object = {"command": command} if isinstance(command, str) else None
        cwd = _text(item.get("cwd"))
        if cwd and isinstance(arguments, dict):
            arguments["cwd"] = cwd
        tool_name = "Bash"
        exit_code = _whole_number(item.get("exit_code"))
        output = _text(item.get("aggregated_output"))
        failed = (exit_code is not None and exit_code != 0) or status in _FAILED_STATUSES
    elif kind == "McpToolCall":
        tool_name = f"mcp__{_text(item.get('server'))}__{_text(item.get('tool'))}"
        arguments = item.get("arguments")
        result = _mapping(item.get("result"))
        output = _parts_text(result.get("content"), ("text",)) if result else ""
        error = item.get("error")
        failed = result.get("isError") is True or status in _FAILED_STATUSES or bool(error)
        if failed and not output and error not in (None, ""):
            output = _content_value(error)
    else:
        tool_name = "apply_patch"
        changes = item.get("changes")
        arguments = {"changes": changes} if isinstance(changes, (Mapping, list)) else None
        output = "\n".join(
            text for text in (_text(item.get("stdout")), _text(item.get("stderr"))) if text
        )
        failed = status in _FAILED_STATUSES
    call_id = item_id or f"{_text(payload.get('turn_id'))}:{len(builder.calls)}"
    if builder.tool_call(call_id, tool_name, arguments, raw_ts, label, scope) is None:
        return
    started = usable_number(payload.get("started_at_ms"))
    completed = usable_number(payload.get("completed_at_ms"))
    duration = (
        completed - started if started is not None and completed is not None
        and completed >= started else None
    )
    builder.tool_outcome(
        call_id, failed if failed else (False if status == "completed" else None),
        output, raw_ts, label, scope,
        error_type=status if failed and status else "",
        exit_code=exit_code, duration_ms=duration,
    )


def _codex_usage(
    builder: _Builder, record: Mapping[str, Any], raw: object, message_id: str,
    model: str, provider: str, scope: Mapping[str, Any], label: str,
) -> None:
    if not isinstance(raw, Mapping):
        builder.skipped[f"{label} (no usage)"] += 1
        return
    usage = {
        key: value for key, value in raw.items()
        if isinstance(key, str) and _whole_number(value) is not None and value >= 0
    }
    if "input_tokens" not in usage and "output_tokens" not in usage:
        builder.skipped[f"{label} (no usage)"] += 1
        return
    total = usage.get("total_tokens")
    if total is None:
        total = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    builder.usage(message_id, model, provider, usage, total, {}, record.get("timestamp"),
                  label, scope)


def _codex_text_sources(records: list[dict[str, Any]]) -> tuple[str, str]:
    """Pick one source each for prompts and assistant text, so no text is stored twice."""
    user_items = agent_items = response_text = False
    for record in records:
        payload = _mapping(record.get("payload"))
        if record.get("type") == "event_msg" and payload.get("type") == "item_completed":
            kind = _text(_mapping(payload.get("item")).get("type"))
            user_items = user_items or kind == "UserMessage"
            agent_items = agent_items or kind == "AgentMessage"
        elif (
            record.get("type") == "response_item" and payload.get("type") == "message"
            and payload.get("role") == "assistant"
        ):
            response_text = True
    prompts = "item" if user_items else "event"
    replies = "item" if agent_items else ("response" if response_text else "event")
    return prompts, replies


def _map_codex(
    builder: _Builder, records: list[dict[str, Any]], *, model: str, provider: str,
) -> str:
    """Map rollout records after ``session_meta``; return the last model seen."""
    prompts, replies = _codex_text_sources(records)
    has_usage_records = any(record.get("type") == "token_usage_record" for record in records)
    last_total: object = None
    scope = {"context_stream": "main"}
    for record in records:
        record_type = record.get("type")
        if not isinstance(record_type, str) or not record_type:
            builder.skipped["(no type)"] += 1
            continue
        payload = _mapping(record.get("payload"))
        kind = _text(payload.get("type"))
        raw_ts = record.get("timestamp")
        label = f"{record_type} {kind}" if kind else record_type
        if record_type == "session_meta":
            builder.skipped[f"{record_type} (repeated)"] += 1
        elif record_type == "turn_context":
            model = _text(payload.get("model")) or model
        elif record_type == "token_usage_record" or kind == "token_usage_record":
            _codex_usage(builder, record, payload.get("usage"), _text(payload.get("response_id")),
                         model, provider, scope, "token_usage_record")
        elif record_type == "response_item":
            if kind in ("function_call", "custom_tool_call"):
                arguments = payload.get("arguments") if kind == "function_call" else payload.get("input")
                builder.tool_call(_text(payload.get("call_id")), _codex_tool_name(payload),
                                  arguments, raw_ts, kind, scope)
            elif kind in ("function_call_output", "custom_tool_call_output"):
                text = _codex_output(payload.get("output"))
                failed, exit_code = _codex_failure(text, kind)
                builder.tool_outcome(_text(payload.get("call_id")), failed, text, raw_ts, kind,
                                     scope, exit_code=exit_code)
            elif kind == "message" and payload.get("role") == "assistant" and replies == "response":
                text = _parts_text(payload.get("content"), ("output_text", "text"))
                if text.strip():
                    builder.text(EventType.ASSISTANT_RESPONSE, "text", text, raw_ts, label, scope,
                                 {"model": model} if model else None)
                else:
                    builder.skipped[f"{label} (no text)"] += 1
            elif kind == "message":
                role = _text(payload.get("role")) or "unknown"
                builder.skipped[f"{label} ({role})"] += 1
            else:
                builder.skipped[label] += 1
        elif record_type == "event_msg" and kind == "item_completed":
            item = _mapping(payload.get("item"))
            item_kind = _text(item.get("type"))
            if item_kind == "UserMessage" and prompts == "item":
                text = _parts_text(item.get("content"), ("text", "input_text"))
                builder.text(EventType.USER_PROMPT, "prompt", text, raw_ts,
                             f"item_completed {item_kind}", scope)
            elif item_kind == "AgentMessage" and replies == "item":
                text = _parts_text(item.get("content"), ("text", "output_text"))
                if text.strip():
                    builder.text(EventType.ASSISTANT_RESPONSE, "text", text, raw_ts,
                                 f"item_completed {item_kind}", scope,
                                 {"model": model} if model else None)
                else:
                    builder.skipped[f"item_completed {item_kind} (no text)"] += 1
            elif item_kind in _CODEX_TOOL_ITEMS:
                _codex_item(builder, record, payload, item, scope)
            else:
                builder.skipped[f"item_completed {item_kind or '(no type)'}"] += 1
        elif record_type == "event_msg" and kind == "user_message" and prompts == "event":
            builder.text(EventType.USER_PROMPT, "prompt", _text(payload.get("message")), raw_ts,
                         label, scope)
        elif record_type == "event_msg" and kind == "agent_message" and replies == "event":
            builder.text(EventType.ASSISTANT_RESPONSE, "text", _text(payload.get("message")),
                         raw_ts, label, scope, {"model": model} if model else None)
        elif record_type == "event_msg" and kind == "token_count" and not has_usage_records:
            info = _mapping(payload.get("info"))
            total = _mapping(info.get("total_token_usage")).get("total_tokens")
            if info and total != last_total:
                last_total = total
                _codex_usage(builder, record, info.get("last_token_usage"), "", model, provider,
                             scope, label)
            else:
                builder.skipped[f"{label} (unchanged)"] += 1
        else:
            builder.skipped[label] += 1
    return model


def _codex_session_id(meta: Mapping[str, Any], path: Path) -> tuple[str, str]:
    native = _text(meta.get("id")) or _text(meta.get("session_id"))
    if not native:
        match = _UUID_IN_NAME.search(path.stem)
        native = match.group(1) if match else ""
    session_id = _usable_session_id(native[:16])
    if not session_id:
        raise TranscriptImportError("no usable session ID in the rollout or its file name")
    return session_id, _conversation_id(native, session_id)


def import_codex_transcript(
    path: str | Path, store: TraceStore, *, merge: bool = False,
) -> tuple[str, bool]:
    """Import a Codex rollout into ``store``; return ``(session_id, written)``.

    The session ID is the first 16 characters of the thread ID, the ID the
    Codex hooks use. A forked thread's copy of its parent's history is
    skipped. A Guardian review thread is refused: it reviews another
    thread's actions and is not an agent session.
    """
    path = _resolve(path)
    records, unreadable = _read(path)
    if not records or transcript_format(records[0]) != "codex":
        raise TranscriptImportError("not a Codex rollout: its first record is not session_meta")
    meta = _mapping(records[0].get("payload"))
    if _text(meta.get("thread_source")) == "guardian_review":
        raise TranscriptImportError("it is a Codex Guardian review thread, not an agent session")
    session_id, conversation_id = _codex_session_id(meta, path)
    start = _first_time(records, path)

    builder = _Builder(store.redact, start)
    if unreadable:
        builder.skipped["(unreadable line)"] += unreadable
    body = records[1:]
    forked_from = _text(meta.get("forked_from_id"))
    ordinal = _whole_number(meta.get("subagent_history_start_ordinal"))
    if forked_from and ordinal is not None and 1 <= ordinal <= len(records):
        if ordinal > 1:
            builder.skipped["(copied from the parent thread)"] += ordinal - 1
        body = records[ordinal:]

    first_model = next(
        (
            _text(_mapping(record.get("payload")).get("model"))
            for record in body
            if record.get("type") == "turn_context"
            and _text(_mapping(record.get("payload")).get("model"))
        ),
        "",
    )
    provider = _text(meta.get("model_provider"))
    _map_codex(builder, body, model=first_model, provider=provider)

    start_data: dict[str, Any] = {"mode": CODEX_IMPORT_MODE, "transcript_path": str(path)}
    if first_model:
        start_data["model"] = first_model
    for key, field in (
        ("cwd", "cwd"), ("cli_version", "cli_version"), ("model_provider", "model_provider"),
        ("forked_from_id", "forked_from_id"), ("parent_thread_id", "parent_thread_id"),
        ("agent_nickname", "agent_nickname"),
    ):
        value = _text(meta.get(key))
        if value:
            start_data[field] = value
    return _finish(
        store, builder, path, records,
        session_id=session_id,
        conversation_id=conversation_id,
        agent_name=CODEX_AGENT,
        command=f"imported from {path.name} (Codex rollout)",
        start=start,
        start_data=start_data,
        merge=merge,
    )


def import_transcript(
    path: str | Path, store: TraceStore, fmt: str, *, merge: bool = False,
) -> tuple[str, bool]:
    """Import a transcript named by :func:`transcript_format` (``copilot`` or ``codex``)."""
    if fmt == "copilot":
        return import_copilot_transcript(path, store, merge=merge)
    if fmt == "codex":
        return import_codex_transcript(path, store, merge=merge)
    raise TranscriptImportError(f"unknown transcript format {fmt!r}")


def discover_transcripts(copilot_dir: str | None, codex_dir: str | None) -> list[dict[str, Any]]:
    """List the Copilot ``events.jsonl`` files and Codex rollouts that ``import`` reads.

    Each entry has ``format``, ``path``, ``session_id``, ``cwd`` and
    ``size_kb``. Only each file's first line is read. Files whose first
    record is not the agent's, and Codex Guardian review threads, are left
    out.
    """
    from .transcript_import import (
        default_codex_dir,
        discover_codex_rollouts,
        discover_copilot_sessions,
    )

    found: list[dict[str, Any]] = []
    candidates = [
        ("copilot", path) for path in discover_copilot_sessions(copilot_dir or default_copilot_dir())
    ] + [
        ("codex", path) for path in discover_codex_rollouts(codex_dir or default_codex_dir())
    ]
    for fmt, path in candidates:
        first = _first_record(path)
        if transcript_format(first) != fmt:
            continue
        if fmt == "copilot":
            data = _mapping(first.get("data"))
            native = _text(data.get("sessionId")) or path.parent.name
            cwd = _text(_mapping(data.get("context")).get("cwd"))
        else:
            data = _mapping(first.get("payload"))
            if _text(data.get("thread_source")) == "guardian_review":
                continue
            native = _text(data.get("id")) or path.stem
            cwd = _text(data.get("cwd"))
        try:
            size_kb = os.stat(path).st_size // 1024
        except OSError:
            continue
        found.append({
            "format": fmt, "path": path, "session_id": native[:16], "cwd": cwd,
            "size_kb": size_kb,
        })
    return found


def import_summary(
    events: list[TraceEvent], modes: tuple[str, ...] = (COPILOT_IMPORT_MODE, CODEX_IMPORT_MODE),
) -> str:
    """Return the extra lines ``agent-strace import`` prints for a session imported in ``modes``.

    Empty for any other session.
    """
    if not events or events[0].event_type != EventType.SESSION_START:
        return ""
    if not isinstance(events[0].data, dict) or events[0].data.get("mode") not in modes:
        return ""
    end = next(
        (event for event in reversed(events) if event.event_type == EventType.SESSION_END),
        None,
    )
    data = end.data if end is not None and isinstance(end.data, dict) else {}
    lines = ""
    usage = data.get("usage_records")
    if isinstance(usage, int):
        noun = "model call" if usage == 1 else "model calls"
        lines += f"  {usage} {noun} with recorded token usage\n"
    reordered = data.get("reordered_times")
    if isinstance(reordered, int) and reordered:
        noun = "event was" if reordered == 1 else "events were"
        lines += (
            f"  {reordered} {noun} recorded out of time order and kept in file order "
            "(source_timestamp)\n"
        )
    skipped = data.get("skipped_records")
    if isinstance(skipped, dict) and skipped:
        counts = sorted(
            ((count, name) for name, count in skipped.items() if isinstance(count, int)),
            key=lambda item: (-item[0], item[1]),
        )
        total = sum(count for count, _ in counts)
        # The names are record types from the transcript.
        listed = ", ".join(f"{inert(str(name))} {count}" for count, name in counts)
        lines += f"  Skipped {total} records not imported: {listed}\n"
    return lines


# ---------------------------------------------------------------------------
# Enrichment of hook-captured Copilot sessions
# ---------------------------------------------------------------------------

def _linked_outcomes(events: list[TraceEvent]) -> tuple[set[str], set[str]]:
    """Return the event IDs and tool_use_ids that already have an outcome."""
    parents: set[str] = set()
    tool_ids: set[str] = set()
    for event in events:
        if event.event_type not in (EventType.TOOL_RESULT, EventType.ERROR):
            continue
        if event.parent_id:
            parents.add(event.parent_id)
        data = event.data if isinstance(event.data, dict) else {}
        tool_id = data.get("tool_use_id")
        if isinstance(tool_id, str) and tool_id:
            tool_ids.add(tool_id)
    return parents, tool_ids


def _existing(events: list[TraceEvent], key: str) -> set[str]:
    found: set[str] = set()
    for event in events:
        if event.event_type != EventType.ASSISTANT_RESPONSE or not isinstance(event.data, dict):
            continue
        value = event.data.get(key)
        if isinstance(value, str) and value:
            found.add(value)
    return found


def _redaction_policy(
    store: TraceStore, meta: SessionMeta, events: list[TraceEvent],
) -> tuple[bool, bool, str, str]:
    """Return ``(metadata_only, redact, start_mode, note)`` for appended events.

    Appended events are never less redacted than the session: a
    metadata-only session gets metadata only, a session recorded with
    redaction on gets redaction, and a session that does not record its
    mode gets metadata only.
    """
    from .hooks import (
        _HOOK_MASKER,
        _HOOK_MASKING_ERROR,
        _HOOK_METADATA_ONLY,
        CAPTURE_METADATA_ONLY,
        CAPTURE_MODE_KEY,
        REDACTION_MODE_KEY,
        REDACTION_OFF,
        REDACTION_ON,
    )
    from .event_data import MASKING_KEY

    datas = [event.data for event in events if isinstance(event.data, dict)]
    metadata_only = bool(_HOOK_METADATA_ONLY.get()) or any(
        data.get(CAPTURE_MODE_KEY) == CAPTURE_METADATA_ONLY for data in datas
    )
    # The hooks masked identifiers in what they recorded; a transcript is not masked.
    masked = (
        _HOOK_MASKER.get() is not None or _HOOK_MASKING_ERROR.get() is not None
        or any(MASKING_KEY in data for data in datas)
    )
    modes = {
        event.data.get(REDACTION_MODE_KEY)
        for event in events
        if event.event_type == EventType.SESSION_START and isinstance(event.data, dict)
    }
    known = bool(modes & {REDACTION_ON, REDACTION_OFF}) or meta.redacted is True
    redact = (
        store.redact or meta.redacted is True or REDACTION_ON in modes
        or any(event.redacted for event in events) or metadata_only
    )
    note = ""
    if metadata_only:
        start_mode = REDACTION_ON
    elif masked:
        metadata_only = True
        start_mode = REDACTION_ON if redact else REDACTION_OFF
        note = "the session masks identifiers, so only metadata was added"
    elif not known:
        metadata_only = redact = True
        start_mode = ""
        note = "the session records no redaction mode, so only metadata was added"
    else:
        start_mode = REDACTION_ON if redact else REDACTION_OFF
    return metadata_only, redact, start_mode, note


def enrich_session(
    store: TraceStore,
    path: str | Path,
    *,
    session_id: str | None = None,
    with_text: bool = False,
    max_bytes: int | None = None,
    deadline: float | None = None,
) -> tuple[str, int, list[str]]:
    """Add what a Copilot transcript knows to the session the hooks captured.

    Returns ``(session_id, appended, notes)``. Only the main agent's records
    are read; subagents run under their own hook sessions. Added, each only
    once however often this runs:

    - an ``assistant_response`` with token usage for each model call;
    - an outcome for each tool call the hooks left without one, such as a
      denied tool;
    - with ``with_text``, the assistant response text.

    Raises :class:`TranscriptImportError` when the transcript is not a
    Copilot ``events.jsonl``, names another session, or its session is not
    in the store, and :class:`_Overrun` when a bounded read runs over.
    """
    from .hooks import (
        CAPTURE_METADATA_ONLY,
        CAPTURE_MODE_KEY,
        OMITTED,
        REDACTION_MODE_KEY,
        metadata_only_data,
    )

    path = _resolve(path)
    records, _ = _read(path, max_bytes=max_bytes, deadline=deadline)
    fmt = transcript_format(records[0]) if records else ""
    if fmt == "codex":
        raise TranscriptImportError(
            "--enrich reads GitHub Copilot events.jsonl files only; Codex hooks "
            "already record response text and token usage"
        )
    if fmt != "copilot":
        raise TranscriptImportError(
            "not a GitHub Copilot events.jsonl: its first record is not a "
            "session.start written by copilot-agent"
        )
    found, _ = _copilot_session_id(records, path)
    if session_id is not None and found != session_id:
        raise TranscriptImportError(f"the transcript is session {found}, not {session_id}")
    session_id = found
    try:
        meta = store.load_meta(session_id)
    except FileNotFoundError:
        raise TranscriptImportError(
            f"no session {session_id} in the store; import it without --enrich"
        ) from None
    events = store.load_events(session_id)
    metadata_only, redact, start_mode, note = _redaction_policy(store, meta, events)
    notes = [note] if note else []
    if with_text and metadata_only and not note:
        notes.append("the session was captured metadata-only, so no text was added")
    with_text = with_text and not metadata_only

    last = max((event.timestamp for event in events), default=_first_time(records, path))
    builder = _Builder(redact, last)
    builder.usage_ids = _existing(events, "message_id")
    builder.message_ids = _existing(events, "source_message_id")
    parents, answered = _linked_outcomes(events)
    for event in events:
        data = event.data if isinstance(event.data, dict) else {}
        call_id = data.get("tool_use_id")
        if (
            event.event_type == EventType.TOOL_CALL and isinstance(call_id, str) and call_id
            and event.event_id not in parents and call_id not in answered
        ):
            builder.calls[call_id] = event

    agent_types = _copilot_agent_types(records)
    model = _text(_mapping(records[0].get("data")).get("selectedModel"))
    subagent_records = 0
    for record in records:
        record_type = record.get("type")
        data = _mapping(record.get("data"))
        if _copilot_scope_id(record, data):
            subagent_records += 1
            continue
        scope = _copilot_scope(record, data, agent_types)
        raw_ts = record.get("timestamp")
        if record_type == "session.model_change":
            model = _text(data.get("newModel")) or model
        elif record_type == "session.resume":
            model = _text(data.get("selectedModel")) or model
        elif record_type == "session.usage_record":
            _copilot_usage(builder, record, data, model, scope)
        elif record_type == "assistant.message" and with_text:
            content = _content_value(data.get("content"))
            message_id = _text(data.get("messageId"))
            if not isinstance(content, str) or not content.strip():
                continue
            if message_id and message_id in builder.message_ids:
                continue
            if message_id:
                builder.message_ids.add(message_id)
            extra: dict[str, Any] = {}
            message_model = _text(data.get("model")) or model
            if message_model:
                extra["model"] = message_model
            if message_id:
                extra["source_message_id"] = message_id
            builder.text(EventType.ASSISTANT_RESPONSE, "text", content, raw_ts,
                         str(record_type), scope, extra)
        elif record_type == "tool.execution_complete":
            call_id = _text(data.get("toolCallId"))
            if call_id not in builder.calls or call_id in builder.outcomes:
                continue
            failed = data.get("success") is False
            if failed:
                output, error_type = _copilot_error(data)
            else:
                output, error_type = _copilot_result(data), ""
            builder.tool_outcome(
                call_id,
                True if failed else (False if data.get("success") is True else None),
                output if with_text else "", raw_ts, str(record_type), scope,
                error_type=error_type,
                exit_code=_whole_number(_mapping(data.get("shellExecution")).get("exitCode")),
            )
    if subagent_records:
        notes.append(
            f"{subagent_records} subagent records were not read; subagents have their own sessions"
        )
    added = builder.events
    if not added:
        return session_id, 0, notes

    ended = bool(events) and events[-1].event_type == EventType.SESSION_END
    # The hook writes session_end at the current time once this returns.
    cap = None if ended else max(time.time(), last)
    for event in added:
        if cap is not None and event.timestamp > cap:
            event.data.setdefault("source_timestamp", event.timestamp)
            event.timestamp = cap
        event.data["source_type"] = f"{event.data['source_type']} (enrichment)"
        if metadata_only:
            # Token counts, opaque IDs and record type names are metadata;
            # the IDs keep a second run from adding the same usage again.
            kept = {
                key: event.data[key] for key in ("usage", "message_id", "source_type")
                if key in event.data
            }
            event.data, omitted = metadata_only_data(event.data)
            event.data.update(kept)
            event.redacted = event.redacted or omitted
        if redact:
            event.data, changed = redact_data_with_status(event.data)
            event.redacted = event.redacted or changed
    for event in builder.hits:
        event.redacted = True

    written = list(added)
    if ended:
        # Events after the end belong to a continuation of the session.
        when = builder.last
        start_data: dict[str, Any] = {"source": "resume", "mode": ENRICH_MODE}
        if start_mode:
            start_data[REDACTION_MODE_KEY] = start_mode
        # The transcript path names the user's home directory.
        end_data: dict[str, Any] = {
            "mode": ENRICH_MODE, "source": OMITTED if metadata_only else str(path),
        }
        if metadata_only:
            start_data[CAPTURE_MODE_KEY] = CAPTURE_METADATA_ONLY
            end_data[CAPTURE_MODE_KEY] = CAPTURE_METADATA_ONLY
        written = [
            TraceEvent(event_type=EventType.SESSION_START, timestamp=last, data=start_data),
            *added,
            TraceEvent(event_type=EventType.SESSION_END, timestamp=when, data=end_data,
                       redacted=metadata_only),
        ]
    for event in written:
        event.session_id = session_id

    added_tokens = builder.total_tokens
    errors = count_session_errors([*events, *written])

    def _update(current: SessionMeta) -> None:
        tokens = current.total_tokens if isinstance(current.total_tokens, int) else 0
        current.total_tokens = max(tokens, 0) + added_tokens
        current.errors = errors

    store.append_events(session_id, written)
    store.mutate_meta(session_id, _update)
    return session_id, len(added), notes


def _hook_transcript_path(
    store: TraceStore, session_id: str, input_data: Mapping[str, Any],
) -> Path | None:
    candidate = _text(input_data.get("transcript_path"))
    if candidate and Path(candidate).is_absolute():
        return Path(candidate)
    try:
        events = store.load_events(session_id)
    except (OSError, ValueError):
        events = []
    for event in reversed(events):
        data = event.data if isinstance(event.data, dict) else {}
        recorded = _text(data.get("transcript_path"))
        # A metadata-only session records the path as OMITTED.
        if recorded and Path(recorded).is_absolute():
            return Path(recorded)
    native = _conversation_id(_text(input_data.get("session_id")), session_id)
    if not native:
        try:
            native = _conversation_id(store.load_meta(session_id).conversation_id, session_id)
        except (OSError, ValueError):
            native = ""
    if not native or "/" in native or "\\" in native or native in (".", ".."):
        return None
    return Path(default_copilot_dir()).expanduser() / "session-state" / native / "events.jsonl"


def enrich_on_session_end(
    store: TraceStore, session_id: str, input_data: Mapping[str, Any],
) -> None:
    """Enrich a Copilot hook session as it ends, when ``AGENT_STRACE_ENRICH`` asks.

    The read is bounded by :data:`HOOK_MAX_BYTES` and :data:`HOOK_TIME_LIMIT`.
    Any failure prints one note and adds nothing; it never fails the hook.
    """
    setting = os.environ.get(ENRICH_ENV, "").strip().lower()
    if setting not in (ENRICH_METADATA, ENRICH_TEXT):
        return
    from .hooks import _get_remote_endpoint

    if _get_remote_endpoint():
        # The events go to a collector; this store holds none of them.
        sys.stderr.write(
            "agent-strace: enrichment skipped: AGENT_STRACE_ENDPOINT sends events to a collector\n"
        )
        return
    try:
        path = _hook_transcript_path(store, session_id, input_data)
        if path is None:
            sys.stderr.write("agent-strace: enrichment skipped: no Copilot transcript path\n")
            return
        enrich_session(
            store, path,
            session_id=session_id,
            with_text=setting == ENRICH_TEXT,
            max_bytes=HOOK_MAX_BYTES,
            deadline=time.monotonic() + HOOK_TIME_LIMIT,
        )
    except Exception as exc:  # noqa: BLE001 - a hook must never fail on enrichment
        sys.stderr.write(f"agent-strace: enrichment skipped: {inert(str(exc))}\n")
