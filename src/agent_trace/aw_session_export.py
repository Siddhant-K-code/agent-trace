"""Write an agent-strace session as a gh-aw Unified Agent Session file.

``agent-strace export --format aw-session`` writes the session as
``aw_session.jsonl``: file-format version 1 of the Unified Agent Session
specification (draft 2.21.0) that GitHub Agentic Workflows writes for each
run. Tools that read gh-aw sessions can then read a session that a coding
agent recorded on a laptop, outside GitHub Actions. ``gh aw graders run``
reads the file on standard input and computes gh-aw's deterministic graders
on it.

The file is a ``session.format`` header, one record per exported event and a
``session.checkpoint`` over the bytes before it. Each record is RFC 8785
canonical JSON on its own line (T-UAS-098). Records keep the trace's order
and the times it recorded. Nothing is invented (T-UAS-005):

- a time is written only when the event recorded one, not when an import
  inferred it;
- a tool completion says ``success`` only when the trace recorded an outcome;
- token usage is written only when a model request recorded it, never from
  the size estimates ``cost`` falls back to;
- a usage record has ``durationMs`` only when the request's duration was
  recorded.

An intact gh-aw import can also supply the original agent event sequence
and main harness records. The latter keep their separate source identity.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .aw_session_checkpoint import checkpoint_line
from .aw_session_evidence import export_evidence
from .aw_session_usage import MAX_SAFE_TOKENS, USAGE_TYPES, UsageCounts, observed_usage
from .correlation import correlate_tool_events
from .cost import usage_detail_with_cache
from .event_data import event_id_of
from .models import EventType, SessionMeta, TraceEvent, usable_number
from .pairing import event_model
from .redact import contains_redaction_marker

FORMAT_VERSION = 1
# The logical source path in each record's provenance: where the events came
# from, relative and without "..", as the specification requires.
SOURCE_PATH = "agent-strace/events.ndjson"
_COLLECTOR = {
    "component": "collector",
    "phase": "conclusion",
    "path": "usage/aw_session.jsonl",
}
_UNTIMED = frozenset({"inferred", "untimed"})
_MAX_SAFE_INTEGER = 2**53


@dataclass
class ExportSummary:
    """What :func:`session_to_aw_session` wrote and left out."""

    records: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)
    usage_records: int = 0
    usage_without_duration: int = 0

    @property
    def total(self) -> int:
        """Records in the file, counting the header but not the checkpoint."""
        return sum(self.records.values())


class _Unserializable(ValueError):
    """A value RFC 8785 cannot represent: a non-finite number or a lone surrogate."""


# ---------------------------------------------------------------------------
# RFC 8785 serialization
# ---------------------------------------------------------------------------

def _number(value: int | float) -> str:
    """Return ``value`` as ECMAScript ``Number.prototype.toString`` writes it."""
    if isinstance(value, int):
        if -_MAX_SAFE_INTEGER <= value <= _MAX_SAFE_INTEGER:
            return str(value)
        try:
            value = float(value)
        except OverflowError:
            raise _Unserializable("integer too large for a JSON number") from None
    if not math.isfinite(value):
        raise _Unserializable("non-finite number")
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    # repr gives the shortest digits that round-trip, as ECMAScript does.
    text = repr(abs(value))
    mantissa, _, exponent = text.partition("e")
    whole, _, fraction = mantissa.partition(".")
    digits = (whole + fraction).lstrip("0")
    # n is the position of the decimal point relative to the first digit.
    n = len(whole) + int(exponent or 0) - (len(whole + fraction) - len(digits))
    digits = digits.rstrip("0") or "0"
    k = len(digits)
    if k <= n <= 21:
        out = digits + "0" * (n - k)
    elif 0 < n <= 21:
        out = f"{digits[:n]}.{digits[n:]}"
    elif -6 < n <= 0:
        out = "0." + "0" * -n + digits
    else:
        e = n - 1
        mark = "+" if e > 0 else "-"
        head = digits if k == 1 else f"{digits[0]}.{digits[1:]}"
        out = f"{head}e{mark}{abs(e)}"
    return sign + out


_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r",
            "\t": "\\t"}


def _string(value: str) -> str:
    out = []
    for char in value:
        code = ord(char)
        if 0xD800 <= code <= 0xDFFF:
            raise _Unserializable("lone surrogate")
        if char in _ESCAPES:
            out.append(_ESCAPES[char])
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def canonical_json(value: Any) -> str:
    """Return ``value`` as RFC 8785 canonical JSON.

    Object keys sort by UTF-16 code units; numbers use the ECMAScript form;
    strings escape only what JSON requires. Raises ``ValueError`` for a
    non-finite number or a lone surrogate, which the scheme cannot represent.
    """
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return _number(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, Mapping):
        members = {str(key): item for key, item in value.items()}
        if len(members) != len(value):
            raise _Unserializable("two keys with the same text")
        keys = sorted(members, key=lambda key: key.encode("utf-16-be"))
        return "{" + ",".join(
            f"{_string(key)}:{canonical_json(members[key])}" for key in keys
        ) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    raise _Unserializable(f"unsupported value of type {type(value).__name__}")


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------

def _iso(timestamp: float) -> str:
    """Return the time as ISO 8601 UTC, or "" when it is out of range (such as milliseconds)."""
    try:
        moment = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return ""
    if moment.year > 9999:
        return ""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _phase(data: Mapping[str, Any]) -> str:
    """Return the gh-aw phase: ``agent``, or the phase an imported gh-aw event had."""
    stream = _text(data.get("context_stream"))
    if not stream or stream == "main" or stream.startswith("sidechain:"):
        return "agent"
    return stream.split(":", 1)[0]


def _agent_id(data: Mapping[str, Any]) -> str:
    if data.get("is_sidechain") is True or _text(data.get("agent_id")):
        return _text(data.get("agent_id")) or _text(data.get("source_agent_id"))
    return ""


def _imported_usage(native: Mapping[str, Any], provider: str) -> dict[str, Any]:
    """Recompute from the UAS observations, including for older stored imports."""
    counts = UsageCounts.from_record(observed_usage(native), provider)
    fields: dict[str, Any] = {}
    whole = counts.inclusive_input
    if whole is not None:
        fields["inputTokens"] = whole
        fields["inputTokensIncludeCache"] = True
        if counts.output_tokens is not None and whole + counts.output_tokens <= MAX_SAFE_TOKENS:
            fields["totalTokens"] = whole + counts.output_tokens
    elif counts.input_tokens is not None:
        # Reusing cost's partial sum would turn an unobserved count into zero.
        fields["inputTokens"] = counts.input_tokens
        if counts.inclusive is not None:
            fields["inputTokensIncludeCache"] = counts.inclusive
    if counts.read is not None:
        fields["cacheReadInputTokens"] = counts.read
    if counts.write is not None:
        fields["cacheCreationInputTokens"] = counts.write
    if counts.output_tokens is not None:
        fields["outputTokens"] = counts.output_tokens
    return fields


def _usage(data: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return the request's recorded usage in the unified camelCase shape."""
    usage, has_input, has_output, has_cache = usage_detail_with_cache(data)
    if not (has_input or has_output):
        return None
    shaped: dict[str, Any] = {}
    if has_input:
        shaped["inputTokens"] = usage.input_tokens
        shaped["inputTokensIncludeCache"] = True
        if has_cache:
            # Only a split the provider recorded; otherwise the counts are unknown.
            shaped["cacheReadInputTokens"] = usage.cache_read_tokens
            shaped["cacheCreationInputTokens"] = usage.cache_write_tokens
    if has_output:
        shaped["outputTokens"] = usage.output_tokens
    if has_input and has_output:
        shaped["totalTokens"] = usage.input_tokens + usage.output_tokens
    return shaped


def _tool_input(data: Mapping[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    arguments = data.get("arguments")
    if arguments is not None and arguments != "":
        fields["input"] = arguments
    command = data.get("command")
    if isinstance(command, str) and command:
        fields["command"] = command
    if data.get("input_truncated") is True:
        fields["inputTruncated"] = True
    server = _text(data.get("mcp_server_name"))
    if server:
        fields["mcpServerName"] = server
    return fields


def _usable_id(value: object) -> str:
    """Return an ID that still identifies something: not empty and not redacted.

    The store redacts long hex runs, so different IDs can be stored as the
    same redacted text, which must not be read as one request.
    """
    text = _text(value)
    return "" if not text or contains_redaction_marker(text) else text


def _failed(event: TraceEvent) -> bool:
    data = event.data
    return (
        event.event_type == EventType.ERROR
        or data.get("is_error") is True
        or data.get("success") is False
    )


def _order_sources(lines: list[bytes]) -> list[bytes]:
    """Stable merge for exports with a harness source (gh-aw T-UAS-056).

    Untimed rows use the preceding source clock or its first observed clock
    for sorting only. Clock regressions never reverse a source's own order.
    """
    sources: dict[tuple[str, str, str], list[tuple[int, int | None]]] = {}
    for index, line in enumerate(lines):
        row = json.loads(line)
        prov = row["provenance"]
        source = (prov["component"], prov["phase"], prov["path"])
        stamp = row.get("timestamp", prov.get("timestampMs"))
        if isinstance(stamp, str):  # UTC milliseconds from _iso
            stamp = round(datetime.fromisoformat(stamp[:-1] + "+00:00").timestamp() * 1000)
        sources.setdefault(source, []).append((index, stamp))
    keys = [math.inf] * len(lines)
    for source_rows in sources.values():
        anchor = next((t for _, t in source_rows if t is not None), math.inf)
        for index, stamp in source_rows:
            if stamp is not None:
                anchor = max(anchor, stamp)
            keys[index] = anchor
    return [lines[i] for i in sorted(range(len(lines)), key=keys.__getitem__)]


class _Writer:
    def __init__(self, events: Sequence[TraceEvent], meta: SessionMeta | None) -> None:
        self.events = events
        self.meta = meta
        self.summary = ExportSummary()
        self.lines: list[bytes] = []
        self.phase_indexes: Counter[str] = Counter()
        correlation = correlate_tool_events(events)
        self.outcome_calls = correlation.outcome_calls
        self.call_ids: dict[int, str] = {}
        self.seen_messages: set[str] = set()
        self.kinds, self.harness = export_evidence(events)
        self.agent_kinds: list[str] = []

    def header(self) -> None:
        self._line({
            "type": "session.format",
            "data": {"version": FORMAT_VERSION},
            "provenance": {**_COLLECTOR, "index": 0},
        }, "session.format")

    def _line(self, record: dict[str, Any], record_type: str) -> bool:
        try:
            text = canonical_json(record)
        except (_Unserializable, RecursionError):
            self.summary.skipped[f"{record_type} (not representable as canonical JSON)"] += 1
            return False
        self.lines.append(text.encode("utf-8") + b"\n")
        self.summary.records[record_type] += 1
        return True

    def record(self, record_type: str, event: TraceEvent, data: dict[str, Any]) -> bool:
        phase = _phase(event.data)
        agent_id = _agent_id(event.data)
        if agent_id:
            data["agentId"] = agent_id
        record: dict[str, Any] = {
            "type": record_type,
            "data": data,
            "provenance": {
                "component": "agent", "phase": phase,
                "path": SOURCE_PATH, "index": self.phase_indexes[phase],
            },
        }
        timestamp = usable_number(event.timestamp)
        if (
            timestamp is not None and timestamp > 0
            and _text(event.data.get("timing")) not in _UNTIMED
        ):
            text = _iso(float(timestamp))
            if text:
                record["timestamp"] = text
        written = self._line(record, record_type)
        if written:
            if self.kinds is not None and phase == "agent":
                self.agent_kinds.append(record_type)
            self.phase_indexes[phase] += 1
        return written

    # -- events --------------------------------------------------------------

    def session_start(self, event: TraceEvent) -> None:
        data: dict[str, Any] = {}
        # The agent's own session ID, not agent-strace's local one.
        session_id = _text(getattr(self.meta, "conversation_id", "")) if self.meta else ""
        if session_id:
            data["sessionId"] = session_id
        engine = (
            _text(event.data.get("engine")) or _text(event.data.get("provider"))
            or (self.meta.agent_name if self.meta else "")
        )
        if engine:
            data["sourceEngine"] = engine
        model = event_model(event.data)
        if model:
            data["model"] = model
        version = _text(event.data.get("agent_version"))
        if version:
            data["agentVersion"] = version
        self.record("session.init", event, data)

    def user_prompt(self, event: TraceEvent) -> None:
        prompt = event.data.get("prompt")
        if prompt is None:
            self.summary.skipped["user_prompt (no prompt)"] += 1
            return
        self.record("user.message", event, {"content": prompt})

    def assistant(self, event: TraceEvent) -> None:
        text = event.data.get("text")
        wrote = False
        if isinstance(text, str) and text:
            data: dict[str, Any] = {"content": text}
            model = event_model(event.data)
            if model:
                data["model"] = model
            wrote = self.record("assistant.message", event, data)
        if not self.usage(event) and not wrote:
            self.summary.skipped["assistant_response (no text or usage)"] += 1

    def usage(self, event: TraceEvent) -> bool:
        """Write a ``usage.report`` when ``event`` recorded a request's token usage."""
        native = event.data.get("native_usage")
        provider = ""
        if _text(event.data.get("source_type")) in USAGE_TYPES:
            provider = _text(event.data.get("provider"))
            # Older stores omitted native_usage on failed requests.
            usage = _imported_usage(native, provider) if isinstance(native, Mapping) else (_usage(event.data) or {})
        else:
            usage = _usage(event.data)
        if usage is None:
            return False
        message_id = _usable_id(event.data.get("message_id"))
        if message_id and event.event_type == EventType.ASSISTANT_RESPONSE:
            # A message recorded on several assistant_response events is one
            # request, as cost counts it. Every llm_response is its own request.
            if message_id in self.seen_messages:
                self.summary.skipped["assistant_response (repeated message_id)"] += 1
                return True
            self.seen_messages.add(message_id)
        data: dict[str, Any] = {"usage": usage}
        model = event_model(event.data)
        if model:
            data["model"] = model
        # Only a UAS import supplies the model provider here. Hooks use this
        # key for the capture surface.
        if provider:
            data["provider"] = provider
        if message_id:
            data["requestId"] = message_id
        purpose = _text(event.data.get("purpose"))
        if purpose:
            data["purpose"] = purpose
        duration = usable_number(event.duration_ms)
        if duration is not None and duration >= 0:
            data["durationMs"] = duration
        if self.record("usage.report", event, data):
            self.summary.usage_records += 1
            if "durationMs" not in data:
                self.summary.usage_without_duration += 1
        return True

    def tool_call(self, position: int, event: TraceEvent) -> None:
        call_id = _text(event.data.get("tool_use_id")) or event_id_of(event)
        data: dict[str, Any] = {"toolName": _text(event.data.get("tool_name")) or "unknown"}
        if call_id:
            data["toolCallId"] = call_id
            self.call_ids[position] = call_id
        data.update(_tool_input(event.data))
        self.record("tool.execution_start", event, data)

    def tool_outcome(self, position: int, event: TraceEvent) -> None:
        call = self.outcome_calls.get(position)
        call_id = self.call_ids.get(call) if call is not None else None
        call_id = call_id or _text(event.data.get("tool_use_id"))
        tool_name = _text(event.data.get("tool_name"))
        if not tool_name and call is not None:
            tool_name = _text(self.events[call].data.get("tool_name"))
        data: dict[str, Any] = {"toolName": tool_name or "unknown"}
        if call_id:
            data["toolCallId"] = call_id
        result = event.data.get("result")
        if result is None:
            # The MCP proxy keeps a result's text as content_preview.
            result = event.data.get("content_preview")
        if _failed(event):
            data["success"] = False
            error = event.data.get("error")
            if error in (None, ""):
                error = event.data.get("message")
            if error in (None, ""):
                error = result
            if error not in (None, ""):
                data["error"] = error
        else:
            if result is not None:
                data["output"] = result
            if event.data.get("success") is True:
                data["success"] = True
        exit_code = event.data.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            data["exitCode"] = exit_code
        status = _text(event.data.get("status"))
        if status:
            data["status"] = status
        if event.data.get("output_truncated") is True:
            data["outputTruncated"] = True
        duration = usable_number(event.duration_ms)
        if duration is not None and duration >= 0:
            data["durationMs"] = duration
        self.record("tool.execution_complete", event, data)

    def session_error(self, event: TraceEvent) -> None:
        data: dict[str, Any] = {}
        error = event.data.get("error")
        if error in (None, ""):
            error = event.data.get("message")
        if error not in (None, ""):
            data["message"] = error
        error_type = event.data.get("error_type")
        if isinstance(error_type, str) and error_type:
            data["errorType"] = error_type
        self.record("session.error", event, data)

    def session_end(self, event: TraceEvent) -> None:
        data: dict[str, Any] = {}
        status = _text(event.data.get("status"))
        if status:
            data["status"] = status
        duration = usable_number(event.data.get("duration_ms"))
        if duration is not None and duration >= 0:
            data["durationMs"] = duration
        turns = event.data.get("num_turns")
        if isinstance(turns, int) and not isinstance(turns, bool) and 0 <= turns < _MAX_SAFE_INTEGER:
            data["numTurns"] = turns
        cost = usable_number(event.data.get("reported_cost_usd"))
        if cost is not None and cost >= 0:
            # Only a cost the agent reported; agent-strace's estimates are not evidence.
            data["totalCostUsd"] = cost
        self.record("session.result", event, data)

    def write(self) -> bytes:
        self.header()
        for position, event in enumerate(self.events):
            kind = event.event_type
            if not isinstance(event.data, dict):
                self.summary.skipped[f"{kind.value} (no data object)"] += 1
                continue
            if kind == EventType.SESSION_START:
                self.session_start(event)
            elif kind == EventType.USER_PROMPT:
                self.user_prompt(event)
            elif kind == EventType.ASSISTANT_RESPONSE:
                self.assistant(event)
            elif kind == EventType.LLM_RESPONSE:
                if not self.usage(event):
                    self.summary.skipped["llm_response (no recorded usage)"] += 1
            elif kind == EventType.TOOL_CALL:
                self.tool_call(position, event)
            elif kind == EventType.TOOL_RESULT:
                self.tool_outcome(position, event)
            elif kind == EventType.ERROR:
                # A tool's error pairs with its call or names the tool; any other
                # error, such as a failed model request, is the session's.
                if (
                    position in self.outcome_calls
                    or _text(event.data.get("tool_use_id"))
                    or _text(event.data.get("tool_name"))
                ):
                    self.tool_outcome(position, event)
                else:
                    self.session_error(event)
            elif kind == EventType.SESSION_END:
                self.session_end(event)
            else:
                self.summary.skipped[kind.value] += 1
        if self.harness:
            for record in self.harness:
                self._line(record, record["type"])
            self.lines[1:] = _order_sources(self.lines[1:])
        if self.kinds is not None and self.kinds != self.agent_kinds:
            self._line({
                "type": "trajectory.ir",
                "data": {"events": [{"index": i, "kind": kind} for i, kind in enumerate(self.kinds)]},
                "provenance": {"component": "agent", "phase": "agent",
                               "path": "agent-strace/trajectory.jsonl", "index": 0},
            }, "trajectory.ir")
        prefix = b"".join(self.lines)
        return prefix + checkpoint_line(prefix, len(self.lines))


def session_to_aw_session(
    events: Sequence[TraceEvent], meta: SessionMeta | None = None,
) -> tuple[bytes, ExportSummary]:
    """Return the session as ``aw_session.jsonl`` bytes and what was written.

    The bytes end with a ``session.checkpoint`` over everything before it, so
    they must be written unchanged: no newline translation.
    """
    writer = _Writer(events, meta)
    raw = writer.write()
    return raw, writer.summary


def summary_lines(summary: ExportSummary) -> str:
    """Return the lines ``export`` prints to stderr after writing the file."""
    total = summary.total
    noun = "record" if total == 1 else "records"
    lines = f"  {total} {noun} and a session.checkpoint\n"
    if summary.usage_records:
        noun = "model request" if summary.usage_records == 1 else "model requests"
        lines += f"  {summary.usage_records} {noun} with recorded token usage\n"
    else:
        lines += (
            "  No model request recorded its token usage: gh-aw's step, duration and "
            "context graders will be unavailable\n"
        )
    if summary.usage_without_duration:
        lines += (
            f"  {summary.usage_without_duration} of them recorded no duration: "
            "execution-duration will be unavailable\n"
        )
    if summary.skipped:
        counts = sorted(summary.skipped.items(), key=lambda item: (-item[1], item[0]))
        listed = ", ".join(f"{name} {count}" for name, count in counts)
        lines += f"  Not exported: {listed}\n"
    return lines


__all__ = [
    "ExportSummary",
    "FORMAT_VERSION",
    "SOURCE_PATH",
    "canonical_json",
    "session_to_aw_session",
    "summary_lines",
]
