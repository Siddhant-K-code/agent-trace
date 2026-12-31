"""The shared look of agent-strace's HTML pages.

``share`` writes an evidence packet and ``replay --format html`` a replay
viewer. Both show a session the same way: a cover with the session's shape,
its turns at a glance, what a reviewer should check, and a trace explorer
with a tree of steps beside the selected step's input, output and
attributes.

The style is one system: a navy cover, bold headings in the reader's system
font, solid colour fills and no gradients. Styles and script are inlined, so
a page makes no network request. Callers pass raw trace values; every one is
escaped here.
"""

from __future__ import annotations

import html
import json
import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .entire_checkpoint import FILES_TOUCHED_SOURCE
from .event_data import (
    duration_ms_of,
    event_id_of,
    object_field,
    parent_id_of,
    str_field,
    str_list_field,
)
from .explain import build_phases
from .models import EventType, TraceEvent, usable_count, usable_number
from .assertion_changes import assertion_notice
from .runner_summary import RETRY_RUNNERS, SUMMARY_RUNNERS, NoPass, retry_notice
from .session_outcome import (
    BehaviorSummary, behavior_analysis, retry_evidence, tool_outcome, tool_result_status,
)


def esc(value: object) -> str:
    """Escape *value* for HTML text or a quoted attribute.

    U+2028 and U+2029 become character references, so no line or paragraph
    separator reaches the page raw.
    """
    return (
        html.escape(str(value))
        .replace("\u2028", "&#8232;")
        .replace("\u2029", "&#8233;")
    )


# ---------------------------------------------------------------------------
# Words and numbers
# ---------------------------------------------------------------------------

def plural(count: int, singular: str, many: str = "") -> str:
    return f"{count:,} {singular if count == 1 else (many or singular + 's')}"


def fmt_duration(seconds: float | None) -> str:
    """A duration for people: 420 ms, 3.4 s, 45 s, 4 min 05 s, 1 h 02 min."""
    if seconds is None:
        return ""
    seconds = max(seconds, 0.0)
    if seconds == 0:
        return "0 s"
    if seconds < 0.9995:
        return f"{seconds * 1000:.0f} ms"
    if seconds < 9.95:
        return f"{seconds:.1f} s"
    if seconds < 59.5:
        return f"{seconds:.0f} s"
    minutes, secs = divmod(int(round(seconds)), 60)
    if minutes < 10:
        return f"{minutes} min {secs:02d} s"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def fmt_clock(timestamp: float, seconds: bool = False) -> str:
    try:
        moment = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return ""
    return moment.strftime("%H:%M:%S" if seconds else "%H:%M")


def fmt_date(timestamp: float) -> str:
    try:
        moment = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return ""
    return f"{moment.day} {moment.strftime('%b %Y, %H:%M')} UTC"


def _first_line(text: str, limit: int = 160) -> str:
    for line in text.strip().splitlines():
        if line.strip():
            return line.strip()[:limit]
    return ""


def _json(value: object) -> str:
    try:
        return json.dumps(value, indent=2, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return repr(value)


# ---------------------------------------------------------------------------
# One line per event
# ---------------------------------------------------------------------------

_COMMAND_KEYS = ("command", "cmd")
_BRIEF_KEYS = (
    "file_path", "path", "filePath", "notebook_path", "pattern", "query", "url", "description",
)


def _tool_brief(args: Mapping[str, Any]) -> tuple[str, bool]:
    """A one-line view of a tool call's arguments, and whether it is a command."""
    for key in _COMMAND_KEYS:
        value = args.get(key)
        if isinstance(value, list):
            value = " ".join(str(part) for part in value)
        if isinstance(value, str) and value.strip():
            return value, True
    for key in _BRIEF_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value, False
    return "", False


def event_summary(event: TraceEvent) -> str:
    """One line on *event*, from its own values, or ""."""
    d = event.data
    et = event.event_type
    if et == EventType.TOOL_CALL:
        name = str_field(d, "tool_name", "?")
        if d.get("content_omitted"):
            effect = d.get("effect", "tool")
            attempt = d.get("attempt", 1)
            suffix = ""
            if d.get("recovery_attempt"):
                suffix = f" recovery attempt {attempt}"
            elif d.get("retry"):
                suffix = f" retry {attempt}"
            return f"{name}: {effect} input omitted{suffix}"
        text, is_command = _tool_brief(object_field(d, "arguments", {}) or {})
        if is_command:
            return f"{name}: $ {text[:120]}"
        return f"{name}: {text}" if text else name
    if et == EventType.TOOL_RESULT:
        if d.get("content_omitted"):
            outcome = d.get("outcome", "recorded")
            suffix = " and recovered" if d.get("recovered") else ""
            return f"tool result {outcome}{suffix}; value omitted"
        result = str(d.get("result", d.get("content_preview", "")))[:100]
        return result or "(empty)"
    if et == EventType.USER_PROMPT:
        if d.get("content_omitted"):
            return "prompt omitted"
        return str(d.get("prompt", ""))[:120]
    if et == EventType.ASSISTANT_RESPONSE:
        if d.get("content_omitted"):
            return "response omitted"
        return str(d.get("text", ""))[:120]
    if et == EventType.ERROR:
        if d.get("content_omitted"):
            if d.get("outcome") == "unknown":
                return "outcome unknown; details omitted"
            return "failure recorded; details omitted"
        return str(d.get("message", d.get("error", "error")))[:120]
    if et == EventType.LLM_REQUEST:
        model = d.get("model", "")
        count = d.get("message_count", 0)
        return f"{model} ({count} messages)" if model else f"{count} messages"
    if et == EventType.LLM_RESPONSE:
        tokens = d.get("total_tokens", 0)
        return f"{tokens} tokens" if tokens else ""
    if et == EventType.FILE_READ:
        if d.get("content_omitted"):
            return f"file read; {d.get('path_kind', 'path')} value omitted"
        return str(d.get("uri", ""))
    if et == EventType.FILE_WRITE:
        listed = d.get("source") == FILES_TOUCHED_SOURCE
        if d.get("content_omitted"):
            if listed:
                return "file listed in checkpoint files_touched, not an observed write"
            return f"file write; {d.get('path_kind', 'path')} value omitted"
        path = str(d.get("uri") or d.get("path") or "")
        if listed:
            return f"{path} (listed in checkpoint files_touched, not an observed write)"
        return path
    if et == EventType.SESSION_START:
        cmd = d.get("command", [])
        if isinstance(cmd, list):
            return " ".join(str_list_field(d, "command", []))
        return str(cmd)
    if et == EventType.SESSION_END:
        return f"exit={d.get('exit_code', '?')}"
    if et in (EventType.SUBAGENT_START, EventType.SUBAGENT_STOP):
        if d.get("content_omitted"):
            agent = str(d.get("agent_type") or "subagent")
            return f"{agent}; content omitted"
        agent = str(d.get("agent_type") or d.get("agent_name") or "subagent")
        child = d.get("child_session_id", "")
        return f"{agent} child={child}" if child else agent
    return ""


# ---------------------------------------------------------------------------
# Steps and turns
# ---------------------------------------------------------------------------

# Kinds in the order the filter chips show them, with their chip names.
KIND_NAMES = {
    "prompt": "Prompts",
    "tool": "Tools",
    "model": "Model calls",
    "response": "Responses",
    "file": "Files",
    "subagent": "Subagents",
    "error": "Errors",
    "note": "Decisions",
    "session": "Start and end",
}
KIND_LABELS = {
    "prompt": "Prompt",
    "tool": "Tool call",
    "model": "Model call",
    "response": "Response",
    "file": "File",
    "subagent": "Subagent",
    "error": "Error",
    "note": "Decision",
    "session": "Session",
}
_KIND_OF = {
    EventType.USER_PROMPT: "prompt",
    EventType.TOOL_CALL: "tool",
    EventType.TOOL_RESULT: "tool",
    EventType.ASSISTANT_RESPONSE: "response",
    EventType.LLM_REQUEST: "model",
    EventType.LLM_RESPONSE: "model",
    EventType.FILE_READ: "file",
    EventType.FILE_WRITE: "file",
    EventType.ERROR: "error",
    EventType.SUBAGENT_START: "subagent",
    EventType.SUBAGENT_STOP: "subagent",
    EventType.SESSION_START: "session",
    EventType.SESSION_END: "session",
    EventType.DECISION: "note",
}
# What a privacy-minimized tool call did, from its effect category.
_EFFECT_BRIEF = {
    "command": "Ran a command",
    "file_change": "Changed a file",
    "file_read": "Read a file",
    "search": "Searched",
    "network": "Made a network request",
    "browser": "Used the browser",
}
_OUTCOMES = ("succeeded", "failed", "unknown")


@dataclass
class Step:
    """One row of the trace: an event, or a call with its outcome."""

    key: str
    kind: str
    name: str
    brief: str
    code: bool
    start: float
    duration: float | None
    events: tuple[int, ...]
    outcome: str = ""
    skipped_tests: dict[str, int] = field(default_factory=dict)
    exited_zero: bool = False
    retry: bool = False
    recovery: bool = False
    tokens: int | None = None
    turn: int = 0
    turn_label: str = ""
    # The operation a tool call repeats on a retry, and for a failed step the
    # error text the trace recorded and whether a later try succeeded.
    ref: str = ""
    reason: str = ""
    recovered: bool = False
    # True for a tool call, with or without its result. A result that could
    # not be paired, or an error event, is a step but not a call.
    call: bool = False
    # One-based position in the trace explorer, counting paired events once.
    check_number: int = 0
    check_failed: bool = False
    check_conflict: bool = False
    retry_warning: str = ""
    assertion_warning: str = ""


@dataclass
class Turn:
    """A prompt and the work after it, up to the next prompt.

    *index* is the explain phase index. *number* counts prompts, so the
    events before the first prompt, if any, are turn 0.
    """

    index: int
    title: str
    prompted: bool
    start: float
    end: float
    first_event: int
    number: int = 0
    steps: list[Step] = field(default_factory=list)
    files_written: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"Turn {self.number}" if self.number else "Before the first prompt"

    @property
    def duration(self) -> float:
        return max(self.end - self.start, 0.0)

    @property
    def failed_steps(self) -> list[Step]:
        return [step for step in self.steps if step.outcome == "failed"]

    @property
    def tool_steps(self) -> list[Step]:
        return [step for step in self.steps if step.call]


@dataclass
class SessionView:
    events: list[TraceEvent]
    base_ts: float
    turns: list[Turn]
    behavior: BehaviorSummary
    content: bool
    step_of_event: dict[str, str] = field(default_factory=dict)
    # The session's recorded length, when the caller has one to show.
    recorded_seconds: float | None = None

    @property
    def steps(self) -> list[Step]:
        return [step for turn in self.turns for step in turn.steps]

    @property
    def unknown_steps(self) -> int:
        return sum(step.outcome in ("unknown", "no result") for step in self.steps)

    @property
    def runner_failure(self) -> bool:
        """Runner failed even though the shell did not report a failure."""
        return any(step.check_failed and step.outcome != "failed" for step in self.steps)

    @property
    def unpaired_failures(self) -> int:
        return sum(step.outcome == "failed" and not step.call for step in self.steps)

    @property
    def duration(self) -> float:
        if self.recorded_seconds is not None:
            return self.recorded_seconds
        if not self.events:
            return 0.0
        return max(self.events[-1].timestamp - self.base_ts, 0.0)


def _text_of(data: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


_PROMPT_KEYS = ("prompt", "content", "text", "message")
_RESPONSE_KEYS = ("text", "content", "response", "message")


def _tokens(data: Mapping[str, Any]) -> int | None:
    total = usable_count(data.get("total_tokens"))
    if not total:
        total = usable_count(data.get("input_tokens")) + usable_count(data.get("output_tokens"))
    return total or None


def _duration(event: TraceEvent, end: TraceEvent | None) -> float | None:
    if end is not None:
        ms = usable_number(duration_ms_of(end))
        if ms is not None:
            return ms / 1000
        return max(end.timestamp - event.timestamp, 0.0)
    ms = usable_number(duration_ms_of(event))
    return ms / 1000 if ms is not None else None


def _conflicting_status(call: TraceEvent, result: TraceEvent) -> bool:
    from .session_outcome import tool_result_status
    from .session_paths import is_shell_call

    return is_shell_call(call) and tool_result_status(result)[2] == "conflicting status"


def _packet_checks(data: dict) -> list[dict[str, Any]]:
    """Validate even a caller-supplied minimized packet before displaying it."""
    checks = data.get("checks")
    if not data.get("content_omitted") or not isinstance(checks, list):
        return []
    from .reviewability import _VALIDATION_PREFIXES

    known = {(label, kind) for _, label, kind in _VALIDATION_PREFIXES}
    return [
        item for item in checks
        if isinstance(item, dict) and isinstance(item.get("label"), str)
        and isinstance(item.get("kind"), str) and (item["label"], item["kind"]) in known
        and item.get("outcome") in ("passed", "failed", "unknown")
    ]


def _check_brief(checks: list[dict[str, Any]]) -> str:
    parts = []
    for check in checks:
        kind = "Test run" if check["kind"] == "test" else "Check"
        outcome = check["outcome"]
        if check.get("outcome_source") == "runner_summary":
            outcome += " from runner summary"
        elif check.get("outcome_source") == "no_exit_status":
            outcome = "exit status not recorded"
        elif outcome == "unknown":
            outcome = "outcome unknown"
        parts.append(f"{kind}: {check['label']} ({outcome})")
    return " · ".join(parts)


def _label(event: TraceEvent) -> tuple[str, str, bool]:
    """The name, one-line brief, and whether the brief is code, of *event*."""
    d = event.data
    et = event.event_type
    omitted = bool(d.get("content_omitted"))
    if et == EventType.TOOL_CALL:
        name = str_field(d, "tool_name", "") or str_field(d, "name", "") or "tool"
        if omitted:
            return name, _EFFECT_BRIEF.get(str(d.get("effect", "")), ""), False
        text, _ = _tool_brief(object_field(d, "arguments", {}) or {})
        return name, _first_line(text), bool(text)
    if et == EventType.TOOL_RESULT:
        return "Tool result", "" if omitted else _first_line(event_summary(event)), not omitted
    if et == EventType.USER_PROMPT:
        return "Prompt", _first_line(_text_of(d, _PROMPT_KEYS)), False
    if et == EventType.ASSISTANT_RESPONSE:
        return "Response", _first_line(_text_of(d, _RESPONSE_KEYS)), False
    if et in (EventType.LLM_REQUEST, EventType.LLM_RESPONSE):
        model = str_field(d, "model", "")
        count = usable_count(d.get("message_count"))
        return model or "Model call", plural(count, "message") if count else "", False
    if et == EventType.ERROR:
        if omitted:
            return "Error", "Details left out", False
        message = d.get("message", d.get("error", ""))
        return "Error", _first_line(message if isinstance(message, str) else _json(message)), False
    if et in (EventType.FILE_READ, EventType.FILE_WRITE):
        name = "Read file" if et == EventType.FILE_READ else "Wrote file"
        if d.get("source") == FILES_TOUCHED_SOURCE:
            # Say it is listed, not an observed write, in the words the docs use.
            return "Listed file", _first_line(event_summary(event), 240), False
        if omitted:
            return name, str(d.get("path_kind", "")).replace("_", " "), False
        path = _first_line(str(d.get("uri") or d.get("path") or ""))
        return name, path, bool(path)
    if et in (EventType.SUBAGENT_START, EventType.SUBAGENT_STOP):
        agent = str_field(d, "agent_type", "") or str_field(d, "agent_name", "") or "Subagent"
        if omitted:
            return agent, "", False
        brief = _text_of(d, ("description", "prompt", "child_session_id"))
        return agent, _first_line(brief), False
    if et == EventType.SESSION_START:
        brief = _first_line(event_summary(event))
        return "Session started", brief, bool(brief)
    if et == EventType.SESSION_END:
        code = d.get("exit_code")
        ok = isinstance(code, int) and not isinstance(code, bool)
        return "Session ended", f"Exit code {code}" if ok else "", False
    if et == EventType.DECISION:
        return "Decision", _first_line(_text_of(d, ("decision", "choice", "reason", "summary"))), False
    return et.value.replace("_", " ").capitalize(), "", False


_REASON_KEYS = ("error", "message", "stderr", "detail", "result", "content", "output")


def failure_reason(data: Mapping[str, Any]) -> str:
    """One line on why a step failed, from the event that ended it, or "".

    The last line of a traceback names the error; otherwise the first line
    of the error text does. A non-zero exit code comes first.
    """
    if data.get("content_omitted"):
        text = ""
    else:
        text = _text_of(data, _REASON_KEYS)
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    line = ""
    if lines:
        line = lines[-1] if lines[0].startswith("Traceback") else lines[0]
    code = data.get("exit_code")
    if isinstance(code, int) and not isinstance(code, bool) and code != 0:
        line = f"Exit code {code}." + (f" {line}" if line else "")
    return line[:240]


def _pair_operations(events: Sequence[TraceEvent], taken: set[int]) -> dict[int, int]:
    """Read old minimized packets only when a ref identifies a unique pair."""
    calls: dict[str, list[int]] = {}
    outcomes: dict[str, list[int]] = {}
    for index, event in enumerate(events):
        ref = event.data.get("operation_ref")
        if not isinstance(ref, str) or not ref or not event.data.get("content_omitted"):
            continue
        if event.event_type == EventType.TOOL_CALL:
            calls.setdefault(ref, []).append(index)
        elif event.event_type in (EventType.TOOL_RESULT, EventType.ERROR):
            outcomes.setdefault(ref, []).append(index)
    pairs: dict[int, int] = {}
    for ref, indices in calls.items():
        if len(indices) != 1 or len(outcomes.get(ref, ())) != 1:
            continue
        call, end = indices[0], outcomes[ref][0]
        if call < end and call not in taken and end not in taken and not parent_id_of(events[end]):
            pairs[call] = end
    return pairs


def _pair_models(events: Sequence[TraceEvent]) -> dict[int, int]:
    requests: dict[str, list[int]] = {}
    for index, event in enumerate(events):
        if event.event_type == EventType.LLM_REQUEST and event_id_of(event):
            requests.setdefault(event_id_of(event), []).append(index)
    pairs: dict[int, int] = {}
    for index, event in enumerate(events):
        if event.event_type != EventType.LLM_RESPONSE:
            continue
        found = requests.get(parent_id_of(event)) or []
        if len(found) == 1 and found[0] < index and found[0] not in pairs:
            pairs[found[0]] = index
    return pairs


def _subagent_key(data: Mapping[str, Any]) -> str:
    for key in ("agent_id", "child_session_id", "agent_type", "agent_name"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return f"{key}={value}"
    return ""


def _pair_subagents(events: Sequence[TraceEvent]) -> dict[int, int]:
    started: dict[str, list[int]] = {}
    pairs: dict[int, int] = {}
    for index, event in enumerate(events):
        if event.event_type == EventType.SUBAGENT_START:
            started.setdefault(_subagent_key(event.data), []).append(index)
        elif event.event_type == EventType.SUBAGENT_STOP:
            open_starts = started.get(_subagent_key(event.data))
            if open_starts:
                pairs[open_starts.pop()] = index
    return pairs


def build_view(
    events: Sequence[TraceEvent],
    *,
    content: bool,
    behavior: BehaviorSummary | None = None,
) -> SessionView:
    """Group *events* into turns of steps.

    A tool call and its outcome are one step, paired the way the evidence
    packet pairs them. A model request and its response, and a subagent's
    start and stop, are one step too. Event data must be objects and
    timestamps numbers.
    """
    events = list(events)
    base = events[0].timestamp if events else 0.0
    phases = build_phases(events, base)
    analysis = behavior_analysis(events)
    partner: dict[int, int] = {}
    status_of: dict[int, str] = {}
    for index, (call, status) in sorted(analysis.outcomes.items()):
        if call not in partner:
            partner[call] = index
            status_of[call] = status
    retries = retry_evidence(events, partner) if content else {}
    taken = set(partner) | set(partner.values())
    if not content:
        for call, outcome in _pair_operations(events, taken).items():
            partner[call] = outcome
            taken.update((call, outcome))
    for pairs in (_pair_models(events), _pair_subagents(events)):
        for start, end in pairs.items():
            if start not in taken and end not in taken:
                partner[start] = end
                taken.update((start, end))
    consumed = set(partner.values())

    turns: list[Turn] = []
    turn_of_event: list[Turn] = []
    first = 0
    offset = 1 if phases and phases[0].events[0].event_type != EventType.USER_PROMPT else 0
    for phase in phases:
        opener = phase.events[0]
        prompted = opener.event_type == EventType.USER_PROMPT
        number = phase.index - offset
        title = _first_line(_text_of(opener.data, _PROMPT_KEYS), 140) if prompted else ""
        if not title:
            title = f"Turn {number}" if number else "Before the first prompt"
        turn = Turn(
            index=phase.index,
            title=title,
            prompted=prompted,
            start=phase.start_offset,
            end=phase.end_offset,
            first_event=first,
            number=number,
            files_written=list(phase.files_written),
        )
        turns.append(turn)
        turn_of_event.extend([turn] * len(phase.events))
        first += len(phase.events)

    step_of_event: dict[str, str] = {}
    for index, event in enumerate(events):
        if index in consumed:
            continue
        end_index = partner.get(index)
        end = events[end_index] if end_index is not None else None
        name, brief, code = _label(event)
        step = Step(
            key=f"s{index}",
            kind=_KIND_OF.get(event.event_type, "note"),
            name=name,
            brief=brief,
            code=code,
            start=max(event.timestamp - base, 0.0),
            duration=_duration(event, end),
            events=(index,) if end_index is None else (index, end_index),
        )
        data = event.data
        if event.event_type == EventType.TOOL_CALL:
            step.call = True
            if end is None:
                step.outcome = "no result"
            else:
                recorded = end.data.get("outcome")
                if not content and end.data.get("content_omitted") and recorded in _OUTCOMES:
                    step.outcome = recorded
                elif index in status_of:
                    step.outcome = status_of[index]
                else:
                    step.outcome = tool_outcome(end, event)
                if step.outcome == "unknown":
                    counts = analysis.skipped_tests.get(end_index, {})
                    if not content and end.data.get("content_omitted"):
                        counts = end.data.get("skipped_tests", {})
                    if isinstance(counts, dict):
                        step.skipped_tests = {
                            label: n for label, n in counts.items()
                            if label in SUMMARY_RUNNERS and type(n) is int and 0 <= n < 10**15
                        }
                    if step.skipped_tests:
                        step.exited_zero = tool_result_status(end)[1] == 0
            state = analysis.calls.get(index)
            minimized = data if not content and data.get("content_omitted") else {}
            retry, recovery = minimized.get("retry"), minimized.get("recovery_attempt")
            step.retry = retry if isinstance(retry, bool) else bool(state and state.retry)
            step.recovery = (
                recovery if isinstance(recovery, bool) else bool(state and state.recovery_attempt)
            )
            ref = minimized.get("operation_ref")
            step.ref = ref if isinstance(ref, str) and ref else (state.ref if state else "")
            if step.outcome == "failed" and end is not None:
                step.reason = failure_reason(end.data)
        elif event.event_type in (EventType.TOOL_RESULT, EventType.ERROR):
            recorded = data.get("outcome")
            step.outcome = (
                recorded if not content and data.get("content_omitted") and recorded in _OUTCOMES
                else tool_outcome(event)
            )
            if step.outcome == "failed":
                step.reason = failure_reason(data)
        elif step.kind == "model":
            step.tokens = (_tokens(end.data) if end is not None else None) or _tokens(data)
        turn = turn_of_event[index]
        step.turn = turn.index
        step.turn_label = turn.label
        turn.steps.append(step)
        if step.duration is not None:
            turn.end = max(turn.end, step.start + step.duration)
        if event.event_type == EventType.FILE_WRITE and code and brief not in turn.files_written:
            turn.files_written.append(brief)
        for member in step.events:
            event_id = event_id_of(events[member])
            if event_id:
                step_of_event.setdefault(event_id, step.key)

    # A failed call recovered when a later try of the same operation succeeded.
    succeeded_last: dict[str, int] = {}
    ordered = [step for turn in turns for step in turn.steps]
    for position, step in enumerate(ordered):
        if step.events[0] in retries:
            facts = retries[step.events[0]]
            step.retry_warning = retry_notice(facts.get("retry_test_counts"))
            step.assertion_warning = assertion_notice(facts.get("assertion_change"))
        if content and step.call and step.outcome == "unknown" and len(step.events) == 2:
            step.check_conflict = _conflicting_status(events[step.events[0]], events[step.events[1]])
        if step.call and not content:
            checks = _packet_checks(events[step.events[0]].data)
            if checks:
                step.check_number = position + 1
                step.check_failed = any(check["outcome"] == "failed" for check in checks)
                step.check_conflict = any(check.get("outcome_source") == "conflict" for check in checks)
                step.brief = f"Step {step.check_number} · {_check_brief(checks)}"
                if (step.recovery and len(checks) == 1 and checks[0]["outcome"] == "passed"
                        and step.outcome == "succeeded"):
                    if checks[0]["label"] in RETRY_RUNNERS:
                        step.retry_warning = retry_notice(checks[0].get("retry_test_counts"))
                    if checks[0]["label"] in ("pytest", "go test"):
                        step.assertion_warning = assertion_notice(checks[0].get("assertion_change"))
        if step.ref and step.outcome == "succeeded":
            succeeded_last[step.ref] = position
    for position, step in enumerate(ordered):
        if step.outcome == "failed" and step.ref:
            step.recovered = succeeded_last.get(step.ref, -1) > position

    return SessionView(
        events=events,
        base_ts=base,
        turns=turns,
        behavior=behavior or analysis.summary,
        content=content,
        step_of_event=step_of_event,
    )


# ---------------------------------------------------------------------------
# Cover
# ---------------------------------------------------------------------------

_AGENT_NAMES = {
    "claude": "Claude Code",
    "claude-code": "Claude Code",
    "claude_code": "Claude Code",
    "opencode": "OpenCode",
    "codex": "Codex",
    "copilot": "Copilot",
    "copilot-cli": "Copilot CLI",
    "gemini": "Gemini CLI",
    "gemini-cli": "Gemini CLI",
    "cursor": "Cursor",
    "entire": "Entire",
    "amp": "Amp",
}


def agent_title(name: str) -> str:
    """A heading for a session by the agent *name*."""
    name = name.strip()
    shown = _AGENT_NAMES.get(name.lower(), name)
    return f"{shown} session" if shown else "Agent session"


def session_tagline(view: SessionView) -> str:
    """Summarize the session, including gaps in tool outcome evidence."""
    turns = sum(1 for turn in view.turns if turn.prompted)
    tools = sum(1 for step in view.steps if step.call)
    behavior = view.behavior
    failed = behavior.failed_operation_count
    if behavior.unresolved_failed_operation_count:
        closing = f"{plural(behavior.unresolved_failed_operation_count, 'step')} still failing at the end."
    elif errors := view.unpaired_failures:
        closing = f"{plural(errors, 'error')} recorded."
    elif view.runner_failure:
        closing = "A runner reported a failure."
    elif failed:
        closing = f"{plural(failed, 'step')} failed, then recovered."
    else:
        closing = "No failures recorded."
    if any(step.retry_warning for step in view.steps):
        closing += " A passing retry ran fewer tests. Check the retry step."
    if any(step.assertion_warning for step in view.steps):
        closing += " A failing assertion changed before a passing retry. Check the retry step."
    skipped = sum(bool(step.skipped_tests) for step in view.steps)
    if skipped:
        closing += f" {plural(skipped, 'step')} with skipped or empty tests and no confirmed pass."
    if unknown := view.unknown_steps - skipped:
        closing += f" Outcome not recorded for {plural(unknown, 'step')}."
    lead = f"{plural(turns, 'turn')}." if turns else "No prompts recorded."
    return f"{lead} {plural(tools, 'tool call')}. {closing}"


def status_pill(view: SessionView) -> tuple[str, str]:
    behavior = view.behavior
    if behavior.unresolved_failed_operation_count:
        return f"Failed: {plural(behavior.unresolved_failed_operation_count, 'step')} still failing", "brick"
    if view.unpaired_failures:
        return "Failed", "brick"
    if view.runner_failure:
        return "Runner failure recorded", "line"
    if view.unknown_steps:
        if behavior.failed_operation_count:
            return "Outcome unknown", "line"
        return "No failures recorded", "line"
    if behavior.failed_operation_count:
        return "Recovered from failures", "sun"
    return "No failures", "green"


def _where(step: Step) -> str:
    if step.turn_label.startswith("Turn "):
        return "in turn " + step.turn_label[5:]
    return "before the first prompt"


def _why(view: SessionView, step: Step) -> str:
    if step.reason:
        return step.reason
    if not view.content:
        return "The error text is left out of this packet."
    return "The trace recorded no error text."


def failure_groups(view: SessionView) -> tuple[list[Step], list[Step], list[Step]]:
    """Failed calls still failing (latest first), errors not tied to a call,
    and failed calls a later try fixed."""
    failed = [step for step in view.steps if step.outcome == "failed"]
    still = [step for step in reversed(failed) if step.call and not step.recovered]
    errors = [step for step in failed if not step.call]
    recovered = [step for step in failed if step.call and step.recovered]
    return still, errors, recovered


def render_failures(view: SessionView) -> str:
    """What failed and why, for the cover: still-failing calls first."""
    still, errors, recovered = failure_groups(view)
    failed = still + errors + recovered
    if not failed:
        return ""
    shown = failed[:3]
    items = []
    for step in shown:
        clock = fmt_clock(view.base_ts + step.start)
        verb = "failed" if step.call else "recorded an error"
        after = ", then succeeded on a later try." if step.recovered else "."
        items.append(
            f'<li><a href="#p-{step.key}" data-goto="{step.key}">'
            f'<span class="fl-head"><b>{esc(step.name)}</b> {verb} {esc(_where(step))}'
            f" at {esc(clock)} UTC{after}</span>"
            f'<span class="fl-why{"" if step.reason else " plain"}">{esc(_why(view, step))}</span></a></li>'
        )
    more = (
        f'<p class="fl-more">And {plural(len(failed) - len(shown), "more failed step")} in the trace.</p>'
        if len(failed) > len(shown) else ""
    )
    if still or errors:
        tone, title = "brick", "What failed, and why."
    else:
        tone, title = "sun", "What failed, then recovered."
    return _pop_panel(tone, title, f'<ul class="pop-list">{"".join(items)}</ul>{more}')


def _pop_panel(tone: str, title: str, body: str) -> str:
    return (
        f'<div class="pop-panel pop-{tone}"><div class="pop-head"><p class="pop-title">{esc(title)}</p>'
        f'<button type="button" class="pop-close">Close</button></div>{body}</div>'
    )


def _pop_pill(text: str, tone: str, panel: str) -> str:
    """A pill that opens *panel* below it.

    A click, tap or Enter opens it and keeps it open. With a mouse, hovering
    opens it too, and it stays open once the pointer reaches the panel. It
    closes with its Close button, a click outside, or Escape.
    """
    return (
        f'<li class="pill-wrap"><details class="more-pill">'
        f'<summary class="pill pill-{tone}">{esc(text)}'
        f'<span class="pill-why">Why<span class="caret" aria-hidden="true"></span></span></summary>'
        f'<div class="pop">{panel}</div></details></li>'
    )


def render_status(view: SessionView, text: str, tone: str) -> str:
    """The status pill. With failures, it opens to say what failed and why."""
    panel = render_failures(view)
    if not panel:
        return f'<li class="pill pill-{tone}">{esc(text)}</li>'
    return _pop_pill(text, tone, panel)


def render_skyline(view: SessionView) -> str:
    """The session's shape: one bar per step, flags at prompts.

    Bars are in order, not to time scale. A taller bar took longer. Above
    320 bars, neighbours in a turn share one, as tall as the longest.
    """
    columns: list[tuple[str, list[Step], Turn]] = []
    for turn in view.turns:
        bars = [step for step in turn.steps if step.kind not in ("session", "prompt")]
        if turn.prompted:
            columns.append(("flag", [], turn))
        columns.extend(("bar", [step], turn) for step in bars)
    bar_count = sum(1 for kind, _, _ in columns if kind == "bar")
    if not bar_count:
        return ""
    limit = 320
    if bar_count > limit:
        factor = math.ceil(bar_count / limit)
        merged: list[tuple[str, list[Step], Turn]] = []
        for kind, steps, turn in columns:
            last = merged[-1] if merged else None
            if (
                kind == "bar" and last is not None and last[0] == "bar"
                and last[2] is turn and len(last[1]) < factor
            ):
                last[1].extend(steps)
            else:
                merged.append((kind, list(steps), turn))
        columns = merged

    width, ground, river = 1200.0, 128.0, 22.0
    pad = 20.0
    slot = (width - 2 * pad) / len(columns)
    longest = max((step.duration or 0.0) for _, steps, _ in columns for step in steps)
    scale = math.log1p(longest * 1000) or 1.0
    shapes: list[str] = [
        f'<rect x="0" y="{ground:.0f}" width="{width:.0f}" height="{river:.0f}" fill="#1763C6"/>'
    ]
    for x in (90, 330, 610, 870, 1080):
        shapes.append(f'<rect x="{x}" y="{ground + 10:.0f}" width="44" height="2" fill="#FFFFFF"/>')
    for n, (kind, steps, turn) in enumerate(columns):
        x = pad + n * slot
        if kind == "flag":
            mid = x + slot / 2
            flag = max(slot * 0.9, 9.0)
            shapes.append(
                f'<g class="sk" data-goto="t-{turn.index}"><title>{esc(turn.title)}</title>'
                f'<rect x="{mid - 0.75:.2f}" y="22" width="1.5" height="{ground - 22:.0f}" fill="#142D45"/>'
                f'<rect x="{mid:.2f}" y="22" width="{flag:.2f}" height="13" fill="#FFD34B"/></g>'
            )
            continue
        tallest = max(steps, key=lambda step: step.duration or 0.0)
        seconds = tallest.duration
        height = 12.0 if not seconds else 12.0 + 88.0 * math.log1p(seconds * 1000) / scale
        failed = any(step.outcome == "failed" for step in steps)
        colour = "#B73E35" if failed else _SKY_COLOURS.get(tallest.kind, "#1763C6")
        label = tallest.name + (f", {fmt_duration(seconds)}" if seconds else "")
        if len(steps) > 1:
            label = f"{plural(len(steps), 'step')}; longest {label}"
        shapes.append(
            f'<rect class="sk" data-goto="{tallest.key}" x="{x + slot * 0.18:.2f}" '
            f'y="{ground - height:.2f}" width="{max(slot * 0.64, 1.0):.2f}" '
            f'height="{height:.2f}" fill="{colour}"><title>{esc(label)}</title></rect>'
        )
    steps_total = sum(len(steps) for _, steps, _ in columns)
    label = (
        f"The session's shape: {plural(steps_total, 'step')} in "
        f"{plural(len(view.turns), 'turn')}. Taller bars took longer, red bars failed, "
        "and yellow flags mark prompts."
    )
    return (
        f'<div class="sky"><svg class="skyline" viewBox="0 0 {width:.0f} {ground + river:.0f}" '
        f'preserveAspectRatio="none" role="img" aria-label="{esc(label)}">'
        + "".join(shapes) + "</svg></div>"
    )


_SKY_COLOURS = {
    "tool": "#1763C6",
    "model": "#176B58",
    "response": "#142D45",
    "file": "#7A93AB",
    "subagent": "#142D45",
    "error": "#B73E35",
    "note": "#E3B500",
}


def render_cover(
    *,
    running: Sequence[str],
    mode: str,
    title: str,
    tagline: str,
    pills: Sequence[tuple[str, str] | str],
    stats: Sequence[tuple[str, str]],
    skyline: str,
) -> str:
    """The cover. A pill is (text, tone), or HTML from render_status()."""
    running_html = " / ".join(esc(part) for part in running)
    pills_html = "".join(
        pill if isinstance(pill, str) else f'<li class="pill pill-{pill[1]}">{esc(pill[0])}</li>'
        for pill in pills
    )
    stats_html = "".join(
        f"<div><dt>{esc(label)}</dt><dd>{esc(value)}</dd></div>" for label, value in stats
    )
    note = (
        '<p class="sky-note">Each bar is a step, in order. Taller bars took longer. '
        "Select one to open it in the trace.</p>"
        if skyline else ""
    )
    return f"""
<header class="cover">
  <div class="wrap">
    <div class="running"><span>{running_html}</span><b>{esc(mode)}</b></div>
    <h1>{esc(title)}</h1>
    <p class="tagline">{esc(tagline)}</p>
    <ul class="pills">{pills_html}</ul>
  </div>
  {skyline}
  <div class="wrap">
    {note}
    <dl class="stats">{stats_html}</dl>
  </div>
</header>"""


# ---------------------------------------------------------------------------
# At a glance, and what to check
# ---------------------------------------------------------------------------

def _turn_sentence(turn: Turn) -> str:
    tools = turn.tool_steps
    parts: list[str] = []
    if tools:
        mix = ", ".join(
            f"{name} {count}" for name, count in Counter(step.name for step in tools).most_common(3)
        )
        parts.append(f"{plural(len(tools), 'tool call')} in {fmt_duration(turn.duration)}: {mix}.")
    elif not turn.prompted:
        parts.append("The session started.")
    else:
        parts.append(f"No tool calls. {fmt_duration(turn.duration)}.")
    failed = len(turn.failed_steps)
    if failed:
        parts.append(f"{failed} failed.")
    if turn.files_written:
        parts.append(f"Changed {plural(len(turn.files_written), 'file')}.")
    return " ".join(parts)


def render_glance(view: SessionView) -> str:
    # A turn before the first prompt that only starts the session says nothing.
    turns = [
        turn for turn in view.turns
        if turn.prompted or any(step.kind != "session" for step in turn.steps)
    ]
    if not turns:
        return ""
    longest = max(turn.duration for turn in turns) or 1.0
    rows = []
    for turn in turns:
        failed = " is-failed" if turn.failed_steps else ""
        share = turn.duration / longest * 100
        rows.append(
            f'<li class="{failed.strip()}"><a href="#t-{turn.index}" data-goto="t-{turn.index}">'
            f'<span class="g-time">{esc(fmt_clock(view.base_ts + turn.start))}</span>'
            f'<span class="g-main"><span class="g-title">{esc(turn.title)}</span>'
            f'<span class="g-desc">{esc(_turn_sentence(turn))}</span></span>'
            f'<span class="g-side"><span class="g-dur">{esc(fmt_duration(turn.duration))}</span>'
            f'<span class="g-bar"><i style="width:{max(share, 1.5):.1f}%"></i></span></span>'
            "</a></li>"
        )
    return f"""
<section class="section" id="glance">
  <h2>The session, at a glance.</h2>
  <p class="lede">One row per turn: a prompt and the work after it. Times are UTC. Select a turn to open it in the trace.</p>
  <ol class="glance">{"".join(rows)}</ol>
</section>"""


@dataclass
class Health:
    status: str
    reasons: list[tuple[str, str]]
    provider: str
    capture: str
    source: str = ""


_HEALTH_TITLES = {
    "healthy": "The recording is complete.",
    "partial": "The recording has gaps.",
    "unknown": "The recording can't be graded yet.",
    "invalid": "The recording is not valid.",
}
# The cover pill for each evidence health grade, and the panel it opens.
_HEALTH_PILLS = {
    "healthy": ("Recording complete", "line"),
    "partial": ("Recording has gaps", "line"),
    "unknown": ("Recording not graded yet", "line"),
    "invalid": ("Recording not valid", "brick"),
}
_HEALTH_PANELS = {
    "healthy": ("Nothing known to be missing.",
                "agent-strace found no gaps in how this session was recorded."),
    "partial": ("What the recording may miss.",
                "The trace is usable for review, but it may not hold everything the agent did. "
                "These are the known gaps. None of them means the agent's work failed."),
    "unknown": ("Why it can't be graded yet.",
                "There is not enough recorded to grade this session:"),
    "invalid": ("What is wrong with the recording.",
                "These problems make the trace unreliable for review:"),
}
# A privacy-minimized packet keeps a reason's code but not always its
# message; these say the same thing as the message would.
_REASON_TEXT = {
    "session_active": "The session is still running, so no end marker is expected yet.",
    "missing_session_start": "The session start marker was not captured.",
    "missing_session_end": "The session end marker was not captured.",
    "no_events": "No captured events are available for review.",
    "events_after_session_end": "Events were recorded after the session ended.",
    "events_before_session_start": "Events were recorded before the session started.",
    "duplicate_session_start": "The session started more than once.",
    "duplicate_session_end": "The session ended more than once.",
    "duplicate_event_id": "Two events share one event ID.",
    "missing_event_id": "An event has no event ID.",
    "timestamp_regression": "Event times go backwards.",
    "invalid_timestamp": "An event has a time that cannot be read.",
    "mixed_session_ids": "Events from more than one session are mixed in.",
    "unlinked_error": "An error is not linked to the step it came from.",
    "orphan_error": "An error refers to a step that was not recorded.",
    "export_failure": "Exporting the trace failed.",
}


def reason_sentence(code: str, message: str) -> str:
    """A reason for an evidence health grade as a sentence, from its message or code."""
    text = (message or _REASON_TEXT.get(code) or code.replace("_", " ")).strip()
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else text + "."


def _health_source(health: Health) -> str:
    return (
        f"Source: {health.source or 'unknown'}. Recorded by {health.provider or 'an unknown provider'}"
        f" through {health.capture or 'unknown'} capture."
    )


def render_health_pill(health: Health) -> str:
    """The cover pill for the recording's evidence health, with its reasons."""
    text, tone = _HEALTH_PILLS.get(health.status, (f"Recording {health.status}", "line"))
    title, lede = _HEALTH_PANELS.get(health.status, ("Evidence health.", ""))
    items = "".join(
        f"<li>{esc(reason_sentence(code, message))}</li>" for code, message in health.reasons
    )
    if not items and health.status == "healthy":
        return f'<li class="pill pill-{tone}">{esc(text)}</li>'
    body = (
        f"<p>{esc(lede)}</p>" + (f'<ul class="pop-reasons">{items}</ul>' if items else "")
        + f'<p class="pop-small">{esc(_health_source(health))}</p>'
    )
    return _pop_pill(text, tone, _pop_panel("paper", title, body))


def _step_link(step: Step, value: str, why: str = "") -> str:
    brief = f'<span class="brief">{esc(step.brief)}</span>' if step.brief else "<span></span>"
    plain = " plain" if why and not step.reason else ""
    why_html = f'<span class="why{plain}">{esc(why)}</span>' if why else ""
    return (
        f'<li><a href="#p-{step.key}" data-goto="{step.key}"><b>{esc(step.name)}</b>'
        f'{brief}<span class="num">{esc(value)}</span>{why_html}</a></li>'
    )


def _health_card(health: Health) -> str:
    title = _HEALTH_TITLES.get(health.status, f"Evidence health: {health.status}.")
    tone = "sage" if health.status == "healthy" else "plain"
    items = "".join(
        f"<li>{esc(reason_sentence(code, message))}</li>" for code, message in health.reasons
    ) or "<li>No evidence gaps or structural issues were detected.</li>"
    return f"""
<article class="card card-wide card-{tone}">
  <h3>{esc(title)}</h3>
  <ul class="plain-list reasons">{items}</ul>
  <p class="small">{esc(_health_source(health))}</p>
</article>"""


_BEHAVIOR_NOTES = (
    ("retry_count", "retry", "retries"),
    ("recovery_attempt_count", "recovery attempt", ""),
    ("failure_event_count", "error event", ""),
    ("unobserved_operation_count", "step with no recorded result", "steps with no recorded result"),
    ("orphan_outcome_count", "result with no matching call", "results with no matching call"),
    ("ambiguous_outcome_count", "result that matches more than one call",
     "results that match more than one call"),
    ("duplicate_call_id_event_count", "event that reuses a call ID", "events that reuse a call ID"),
)


def _failure_card(view: SessionView) -> str:
    behavior = view.behavior
    failed = behavior.failed_operation_count
    unresolved = behavior.unresolved_failed_operation_count
    if unresolved:
        tone = "brick"
        title = f"{plural(unresolved, 'step')} still failing at the end."
    elif error_count := view.unpaired_failures:
        tone = "brick"
        title = f"{plural(error_count, 'error')} recorded."
    elif failed:
        tone = "butter"
        title = f"{plural(failed, 'step')} failed, then recovered."
    else:
        tone = "plain"
        title = "No failed steps recorded."
    notes = [
        plural(getattr(behavior, name), one, many)
        for name, one, many in _BEHAVIOR_NOTES
        if getattr(behavior, name)
    ]
    note_html = f'<p class="small">{esc(". ".join(notes))}.</p>' if notes else ""
    still, errors, recovered = failure_groups(view)
    failed_steps = still + errors + recovered
    links = "".join(
        _step_link(step, "recovered" if step.recovered else _where(step), _why(view, step))
        for step in failed_steps[:5]
    )
    more = (
        f'<p class="small">and {plural(len(failed_steps) - 5, "more failed step")}.</p>'
        if len(failed_steps) > 5 else ""
    )
    links_html = f'<ul class="card-list">{links}</ul>{more}' if links else ""
    return f"""
<article class="card card-{tone}">
  <h3>{esc(title)}</h3>
  {links_html}
  {note_html}
</article>"""


def _time_card(view: SessionView) -> str:
    timed = [step for step in view.steps if step.call and step.duration]
    tool_time = sum(step.duration or 0.0 for step in timed)
    total = view.duration
    if tool_time > total and view.events:
        total = max(view.events[-1].timestamp - view.base_ts, 0.0)
    if tool_time:
        title = f"Tools ran for {fmt_duration(tool_time)} of {fmt_duration(total)}."
        lede = "The rest is model time and waiting between prompts. The slowest steps:"
    else:
        title = "No tool timings were recorded."
        lede = "The slowest steps with a recorded duration:"
    slow = sorted(
        (step for step in view.steps if step.duration and step.kind in ("tool", "model", "subagent")),
        key=lambda step: step.duration or 0.0,
        reverse=True,
    )[:3]
    if not slow:
        return f"""
<article class="card card-butter">
  <h3>{esc(title)}</h3>
  <p class="small">No step in this session records how long it took.</p>
</article>"""
    links = "".join(_step_link(step, fmt_duration(step.duration)) for step in slow)
    return f"""
<article class="card card-butter">
  <h3>{esc(title)}</h3>
  <p>{esc(lede)}</p>
  <ul class="card-list">{links}</ul>
</article>"""


def _tools_card(view: SessionView) -> str:
    counts = Counter(step.name for step in view.steps if step.call)
    total = sum(counts.values())
    files: list[str] = []
    for turn in view.turns:
        for path in turn.files_written:
            if path not in files:
                files.append(path)
    if not total:
        body = '<p class="small">The agent made no tool calls.</p>'
        title = "No tools used."
    else:
        title = f"{plural(len(counts), 'tool')}, {plural(total, 'call')}."
        top = counts.most_common(6)
        widest = top[0][1]
        meters = "".join(
            f'<li class="meter"><span>{esc(name)}</span>'
            f'<span><i style="width:{count / widest * 100:.1f}%"></i></span>'
            f'<span class="num">{count:,}</span></li>'
            for name, count in top
        )
        rest = len(counts) - len(top)
        more = f'<p class="small">and {plural(rest, "other tool")}.</p>' if rest > 0 else ""
        body = f'<ul class="meters">{meters}</ul>{more}'
    if files:
        shown = "".join(f"<li><code>{esc(path)}</code></li>" for path in files[:6])
        extra = f"<li>and {plural(len(files) - 6, 'more file')}</li>" if len(files) > 6 else ""
        body += f'<h4>Files changed</h4><ul class="files">{shown}{extra}</ul>'
    elif not view.content:
        body += '<p class="small">File paths are left out of this packet.</p>'
    return f"""
<article class="card card-pale">
  <h3>{esc(title)}</h3>
  {body}
</article>"""


def render_checks(view: SessionView, health: Health | None = None) -> str:
    cards = [_failure_card(view), _time_card(view), _tools_card(view)]
    if health is not None:
        cards.insert(0, _health_card(health))
    return f"""
<section class="section" id="checks">
  <h2>What to check.</h2>
  <p class="lede">Read from the trace alone, with no model involved.</p>
  <div class="cards">{"".join(cards)}</div>
</section>"""


# ---------------------------------------------------------------------------
# Trace explorer
# ---------------------------------------------------------------------------

def step_facts(view: SessionView, step: Step) -> list[tuple[str, str]]:
    """Short facts on *step* for its detail panel, as (text, tone)."""
    facts: list[tuple[str, str]] = []
    if step.check_number:
        facts.append((step.brief, ""))
    if step.check_conflict:
        facts.append(("Conflicting exit status", "warn"))
    elif step.outcome == "failed":
        facts.append(("Shell failed" if step.check_number else "Failed", "failed"))
    elif step.outcome == "succeeded":
        facts.append(("Shell succeeded" if step.check_number else "Succeeded", "" if step.check_number else "ok"))
    elif step.outcome == "unknown":
        if step.skipped_tests:
            if step.exited_zero:
                facts.append(("Command exited 0", ""))
            for label, n in step.skipped_tests.items():
                facts.append((f"{label}: {NoPass(n).describe()}", "warn"))
        else:
            facts.append(("Exit status not recorded", ""))
    elif step.outcome == "no result":
        facts.append(("No result recorded", "warn"))
    if step.recovery:
        facts.append(("Recovery attempt", "warn"))
    elif step.retry:
        facts.append(("Retry", "warn"))
    if step.retry_warning:
        facts.append((step.retry_warning, "warn"))
    if step.assertion_warning:
        facts.append((step.assertion_warning, "warn"))
    if step.duration is not None:
        facts.append((f"Took {fmt_duration(step.duration)}", ""))
    clock = fmt_clock(view.base_ts + step.start, seconds=True)
    if clock:
        facts.append((f"Started {clock} UTC", ""))
    if step.tokens:
        facts.append((plural(step.tokens, "token"), ""))
    return facts


def _kicker(step: Step) -> str:
    return f"{KIND_LABELS.get(step.kind, 'Step')} / {step.turn_label}"


def _bar(turn: Turn, step: Step) -> str:
    span = turn.duration
    if span <= 0:
        return ""
    left = min(max((step.start - turn.start) / span * 100, 0.0), 99.4)
    width = min(max((step.duration or 0.0) / span * 100, 0.6), 100.0 - left)
    return f'<span class="bar" aria-hidden="true"><i style="left:{left:.2f}%;width:{width:.2f}%"></i></span>'


def _row(view: SessionView, turn: Turn, step: Step, lazy: bool) -> str:
    classes = f"row k-{step.kind}" + (" o-failed" if step.outcome == "failed" else "")
    tags = ""
    if step.outcome == "failed":
        tags = '<span class="tag">Failed</span>'
    elif step.recovery:
        tags = '<span class="tag tag-soft">Recovery</span>'
    elif step.retry:
        tags = '<span class="tag tag-soft">Retry</span>'
    brief_cls = "row-brief code" if step.code else "row-brief"
    # A lazy page builds each panel from EVENTS, so its rows carry what the
    # panel shows besides the events.
    extra = f' data-check-step="{step.check_number}"' if step.check_number else ""
    if lazy:
        facts = json.dumps(step_facts(view, step), ensure_ascii=False)
        extra += (
            f' data-i="{step.events[0]}" data-ev="{",".join(str(i) for i in step.events)}"'
            f' data-kicker="{esc(_kicker(step))}" data-facts="{esc(facts)}"'
        )
    return (
        f'<li><a class="{classes}" href="#p-{step.key}" '
        f'data-span="{step.key}" data-kind="{step.kind}"{extra}>'
        f'<span class="kind" aria-hidden="true"></span>'
        f'<span class="row-name">{esc(step.name)}{tags}</span>'
        f'<span class="{brief_cls}">{esc(step.brief)}</span>'
        f'<span class="row-dur">{esc(fmt_duration(step.duration))}</span>'
        f"{_bar(turn, step)}</a></li>"
    )


def render_trace(view: SessionView, panels: str = "", *, lede: str = "", lazy: bool = False) -> str:
    """The trace explorer. With *panels*, each step's panel is in the page;
    a *lazy* page builds them from its EVENTS script instead."""
    kinds = {step.kind for step in view.steps}
    chips = "".join(
        f'<button type="button" class="chip k-{kind}" data-kind="{kind}" aria-pressed="true">'
        f'<span class="sw" aria-hidden="true"></span>{esc(name)}</button>'
        for kind, name in KIND_NAMES.items()
        if kind in kinds
    )
    turns = []
    for turn in view.turns:
        failed = " is-failed" if turn.failed_steps else ""
        rows = "".join(_row(view, turn, step, lazy) for step in turn.steps)
        turns.append(
            f'<li class="turn{failed}" id="t-{turn.index}" data-i="{turn.first_event}">'
            f'<button type="button" class="turn-head" aria-expanded="true" aria-controls="ts-{turn.index}">'
            f'<span class="chev" aria-hidden="true"></span>'
            f'<span class="turn-time">{esc(fmt_clock(view.base_ts + turn.start))}</span>'
            f'<span class="turn-title">{esc(turn.title)}</span>'
            f'<span class="turn-dur">{esc(fmt_duration(turn.duration))}</span></button>'
            f'<ol class="spans" id="ts-{turn.index}">{rows}</ol></li>'
        )
    lede = lede or (
        "Select a step to see its input, output and attributes. "
        "Press / to search and the arrow keys to move between steps."
    )
    return f"""
<section class="section" id="trace">
  <h2>Every step, in order.</h2>
  <p class="lede">{esc(lede)}</p>
  <div class="toolbar">
    <input id="search" class="search" type="search" placeholder="Search steps, inputs and outputs" aria-label="Search steps" autocomplete="off" spellcheck="false">
    <div class="chips" role="group" aria-label="Show step types">{chips}</div>
    <button type="button" class="btn btn-quiet" id="toggle-all" data-open="true">Collapse all</button>
    <span class="count" id="search-count" aria-live="polite"></span>
  </div>
  <div class="explorer">
    <div class="tree-pane" id="tree-pane">
      <ol class="tree" id="tree">{"".join(turns)}</ol>
      <p class="no-match" id="no-match" hidden>No steps match. Clear the search or turn a filter back on.</p>
    </div>
    <div class="detail-pane" id="detail">
      <div class="detail-empty" id="detail-empty">
        <h3>Select a step.</h3>
        <p>Its input, output and attributes show here.</p>
      </div>
      {panels}
    </div>
  </div>
</section>"""


# Where a step's input and output live, by the type of its first event:
# (keys on the first event, keys on the event that ends it). A step of one
# event takes its output from that event when it has no input keys.
_IO_KEYS: dict[EventType, tuple[tuple[str, ...], tuple[str, ...]]] = {
    EventType.TOOL_CALL: (("arguments", "input", "args"),
                          ("result", "content", "output", "error", "message", "stdout")),
    EventType.USER_PROMPT: (_PROMPT_KEYS, ()),
    EventType.ASSISTANT_RESPONSE: ((), _RESPONSE_KEYS),
    EventType.LLM_REQUEST: (("messages", "prompt", "input"), ("content", "text", "response", "output")),
    EventType.LLM_RESPONSE: ((), ("content", "text", "response", "output")),
    EventType.ERROR: ((), ("message", "error", "detail", "traceback")),
    EventType.FILE_READ: (("uri", "path", "file_path"), ()),
    EventType.FILE_WRITE: (("uri", "path", "file_path"), ()),
    EventType.SUBAGENT_START: (("prompt", "description", "task"),
                               ("result", "output", "summary", "last_message")),
    EventType.TOOL_RESULT: ((), ("result", "content", "output", "error")),
}
_PROSE = {EventType.USER_PROMPT, EventType.ASSISTANT_RESPONSE, EventType.SUBAGENT_START}
_OMITTED_LISTS = ("input_fields", "result_fields", "content_fields", "error_fields", "omitted_fields")
_PAIR_CAPTIONS = {
    EventType.TOOL_CALL: ("Call", "Result"),
    EventType.LLM_REQUEST: ("Request", "Response"),
    EventType.SUBAGENT_START: ("Start", "Stop"),
}


def _pick(data: Mapping[str, Any], keys: Sequence[str], used: set[str]) -> tuple[bool, Any]:
    for key in keys:
        if key in data:
            used.add(key)
            return True, data[key]
    return False, None


def _value_html(value: object, prose: bool = False) -> str:
    if isinstance(value, str):
        return f'<div class="box"><pre class="{"prose" if prose else "code"}">{esc(value)}</pre></div>'
    if isinstance(value, Mapping) and value:
        rows = "".join(
            f"<dt>{esc(key)}</dt><dd><pre>{esc(item if isinstance(item, str) else _json(item))}</pre></dd>"
            for key, item in value.items()
        )
        return f'<div class="box"><dl class="kv">{rows}</dl></div>'
    return f'<div class="box"><pre class="code">{esc(_json(value))}</pre></div>'


def _omitted_names(data: Mapping[str, Any], used: set[str]) -> list[str]:
    names: list[str] = []
    for key in _OMITTED_LISTS:
        value = data.get(key)
        if isinstance(value, list):
            used.add(key)
            names.extend(str(item) for item in value if str(item) not in names)
    if "content_omitted" in data:
        used.add("content_omitted")
    return names


def render_panel(view: SessionView, step: Step, notes_html: str = "") -> str:
    events = [view.events[index] for index in step.events]
    first, end = events[0], (events[1] if len(events) > 1 else None)
    in_keys, out_keys = _IO_KEYS.get(first.event_type, ((), ()))
    used: list[set[str]] = [set() for _ in events]
    prose = first.event_type in _PROSE
    sections: list[str] = []

    has_in, value_in = _pick(first.data, in_keys, used[0])
    if end is not None:
        has_out, value_out = _pick(end.data, out_keys, used[1])
    elif not in_keys:
        has_out, value_out = _pick(first.data, out_keys, used[0])
    else:
        has_out, value_out = False, None

    left_in = _omitted_names(first.data, used[0])
    left_out = _omitted_names(end.data, used[1]) if end is not None else []
    if not in_keys and end is None:
        left_in, left_out = [], left_in
    if has_in:
        sections.append("<h4>Input</h4>" + _value_html(value_in, prose))
    elif left_in:
        sections.append(
            f'<h4>Input</h4><p class="omitted">Left out of this packet: {esc(", ".join(left_in))}.</p>'
        )
    if has_out:
        sections.append("<h4>Output</h4>" + _value_html(value_out, prose))
    elif left_out:
        sections.append(
            f'<h4>Output</h4><p class="omitted">Left out of this packet: {esc(", ".join(left_out))}.</p>'
        )
    elif first.event_type == EventType.TOOL_CALL and end is None:
        sections.append('<h4>Output</h4><p class="omitted">No result was recorded for this call.</p>')

    captions = _PAIR_CAPTIONS.get(first.event_type, ("Event", "Event")) if end else ("",)
    blocks = []
    for n, event in enumerate(events):
        rows: list[tuple[str, object]] = [
            ("event_type", event.event_type.value),
            ("event_id", event_id_of(event) or "none"),
            ("time", f"{fmt_clock(event.timestamp, seconds=True)} UTC, "
                     f"{fmt_duration(max(event.timestamp - view.base_ts, 0.0))} in"),
        ]
        duration_ms = usable_number(duration_ms_of(event))
        if duration_ms is not None:
            rows.append(("duration_ms", f"{duration_ms:g}"))
        if event.redacted:
            rows.append(("redacted", "yes"))
        rows.extend((key, value) for key, value in event.data.items() if key not in used[n])
        body = "".join(
            f"<dt>{esc(key)}</dt><dd><pre>{esc(value if isinstance(value, str) else _json(value))}</pre></dd>"
            for key, value in rows
        )
        caption = f"<h5>{esc(captions[n])}</h5>" if end is not None else ""
        blocks.append(f'{caption}<div class="box"><dl class="kv">{body}</dl></div>')
    sections.append("<h4>Attributes</h4>" + "".join(blocks))

    facts = "".join(
        f'<li class="fact{" fact-" + tone if tone else ""}">{esc(text)}</li>'
        for text, tone in step_facts(view, step)
    )
    return (
        f'<section class="panel" id="p-{step.key}" aria-labelledby="ph-{step.key}">'
        f'<p class="panel-kicker">{esc(_kicker(step))}</p>'
        f'<h3 id="ph-{step.key}">{esc(step.name)}</h3>'
        f'<ul class="facts">{facts}</ul>{notes_html}'
        + "".join(sections) + "</section>"
    )


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

def render_notice(content: bool) -> str:
    if content:
        return (
            '<div class="notice notice-risk" role="note"><b>Full-content packet.</b> '
            "This file may contain prompts, responses, commands, paths, tool inputs, tool results, "
            "secrets, personal data, and proprietary material. Review it before you share it.</div>"
        )
    return (
        '<div class="notice notice-safe" role="note"><b>Privacy-minimized packet.</b> '
        "Content-rich values are omitted: prompts, responses, commands, paths and tool values. "
        "Fixed check labels show the runner, kind and outcome without arguments or targets. "
        "Only annotations explicitly marked shareable are included.</div>"
    )


def render_footer(left: Sequence[str], right: str) -> str:
    return (
        f'<footer class="foot"><span>{" / ".join(esc(part) for part in left)}</span>'
        f"<span>{esc(right)}</span></footer>"
    )


def page(title: str, body: str, script: str = "", *, body_class: str = "") -> str:
    """A whole HTML document. *title* is plain text; *body* is HTML."""
    cls = f' class="{esc(body_class)}"' if body_class else ""
    body_tag = f"<body{cls}>" if cls else "<body>"
    script_html = f"<script>{script}</script>\n" if script else ""
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en" class="no-js">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{esc(title)}</title>\n"
        f"<style>{CSS}</style>\n"
        "</head>\n"
        f"{body_tag}\n{body}\n{script_html}</body>\n</html>\n"
    )


CSS = """
:root{
  --ink:#142D45;--ink-2:#22415F;--river:#1763C6;--brick:#B73E35;--green:#176B58;
  --sun:#FFD34B;--butter:#FFE49B;--mist:#EAF3FA;--pale:#DFEAFC;--sage:#EDF4F3;
  --paper:#FFFFFF;--muted:#4C6173;--line:#CBD8E3;--slate:#7A93AB;--hush:#C3D2E0;
  --font:system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans","Helvetica Neue",Arial,sans-serif;
  --code:ui-monospace,"SF Mono","Cascadia Code",Menlo,Consolas,"Liberation Mono",monospace;
}
*{box-sizing:border-box;margin:0;padding:0}
html{-webkit-text-size-adjust:100%;scroll-padding-top:72px}
body{background:var(--paper);color:var(--ink);font:15px/1.55 var(--font)}
a{color:var(--river)}
code{font:13px var(--code)}
:focus-visible{outline:3px solid var(--river);outline-offset:2px}
.cover :focus-visible,.player :focus-visible{outline-color:var(--sun)}
.wrap{max-width:1160px;margin:0 auto;padding:0 32px}
.small{font-size:13.5px;color:var(--muted)}

.cover{background:var(--ink);color:#fff}
.cover .wrap:first-child{padding-top:24px}
.running{display:flex;justify-content:space-between;gap:8px 16px;flex-wrap:wrap;font-size:13px;color:var(--hush)}
.running b{color:#fff;font-weight:700}
.cover h1{font-weight:800;font-size:clamp(36px,5.6vw,60px);line-height:1.04;letter-spacing:-.025em;margin:44px 0 14px;max-width:22ch;overflow-wrap:anywhere}
.tagline{font-size:clamp(19px,2.3vw,25px);line-height:1.35;max-width:46ch}
.pills{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin:26px 0 32px;list-style:none}
.pill{display:inline-flex;align-items:center;box-sizing:border-box;height:40px;padding:0 16px;font-weight:700;font-size:13px;line-height:1;border-radius:999px;white-space:nowrap}
.pill-sun{background:var(--sun);color:var(--ink)}
.pill-green{background:var(--green);color:#fff}
.pill-brick{background:var(--brick);color:#fff}
.pill-line{box-shadow:inset 0 0 0 1.5px #6F8AA5;color:#fff}
.pill-wrap{position:relative}
.more-pill>summary{position:relative;list-style:none;cursor:pointer;gap:10px;padding:0 5px 0 16px}
.more-pill>summary::-webkit-details-marker{display:none}
.more-pill>summary::after{content:"";position:absolute;inset:-10px -8px}
.pill-why{display:inline-flex;align-items:center;gap:7px;height:30px;padding:0 12px;border-radius:999px;background:#8E2D25;color:#fff}
.pill-sun .pill-why{background:var(--ink)}
.more-pill>summary:hover .pill-why,.more-pill[open] .pill-why{background:var(--ink)}
.caret{width:0;height:0;border-left:4px solid transparent;border-right:4px solid transparent;border-top:5px solid currentColor;transition:transform .15s}
.more-pill[open] .caret{transform:rotate(180deg)}
.pill-line .pill-why{background:#2E4D6B}
.pill-line.pill:hover .pill-why,.more-pill[open] .pill-line .pill-why{background:#3D6185}
.pop{position:absolute;top:100%;left:-8px;z-index:20;padding-top:12px;width:min(660px,calc(100vw - 40px))}
.pop-panel{border-radius:16px;padding:16px 20px 20px;border:2px solid var(--ink)}
.pop-head{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:10px}
.pop-close{font:700 13px/1 var(--font);padding:8px 12px;border-radius:999px;border:0;cursor:pointer;background:var(--mist);color:var(--ink)}
.pop-brick .pop-close{background:#8E2D25;color:#fff}
.pop-sun .pop-close{background:#FFF2C6}
.no-js .pop-close{display:none}
.pop-paper{background:var(--paper);color:var(--ink)}
.pop-paper>p{color:var(--muted)}
.pop-end{left:auto;right:-8px}
.pop-reasons{list-style:disc;margin:10px 0 0 20px;display:grid;gap:7px}
.pop-small{font-size:13px;margin-top:12px}
.pop-brick{background:var(--brick);color:#fff}
.pop-sun{background:var(--butter);color:var(--ink)}
.pop-title{font-weight:800;font-size:17px}
.pop-list{list-style:none;display:grid;gap:8px}
.pop-list a{display:block;padding:10px 14px;border-radius:10px;color:inherit;text-decoration:none}
.pop-brick .pop-list a{background:#9A3128}
.pop-sun .pop-list a{background:#FFF2C6}
.pop-list a:hover b,.pop-list a:focus-visible b{text-decoration:underline}
.fl-head{display:block}
.fl-why{display:block;margin-top:4px;font:13px/1.5 var(--code);overflow-wrap:anywhere}
.pop-brick .fl-why{color:#FBE4E0}
.fl-more{font-size:13px;margin-top:10px}
.why{grid-column:1/-1;font:12.5px/1.5 var(--code);overflow-wrap:anywhere;margin-top:-2px}
.fl-why.plain,.why.plain{font:14px/1.5 var(--font)}
.sky{background:var(--mist)}
.skyline{display:block;width:100%;height:150px}
.sk{cursor:pointer}
.sk:hover{opacity:.75}
.sky-note{font-size:13px;color:var(--hush);padding-top:14px}
.stats{display:flex;flex-wrap:wrap;gap:18px 52px;padding:18px 0 36px}
.stats div{display:flex;flex-direction:column-reverse}
.stats dd{font-weight:800;font-size:26px;line-height:1.15;letter-spacing:-.015em;font-variant-numeric:tabular-nums}
.stats dt{font-size:13px;color:var(--hush);margin-top:3px}

.notice{margin-top:28px;padding:16px 20px;border-radius:14px;font-size:14.5px}
.notice-safe{background:var(--sage)}
.notice-safe b{color:var(--green)}
.notice-risk{background:var(--brick);color:#fff}

.section{margin-top:76px}
.section>h2{font-weight:800;font-size:clamp(26px,3.4vw,36px);line-height:1.12;letter-spacing:-.02em}
.lede{color:var(--muted);max-width:70ch;margin:10px 0 24px}

.glance{list-style:none;border-top:1.5px solid var(--line)}
.glance li{border-bottom:1.5px solid var(--line)}
.glance a{display:grid;grid-template-columns:72px minmax(0,1fr) 170px;gap:20px;align-items:start;padding:16px 4px;color:inherit;text-decoration:none}
.glance a:hover .g-title{color:var(--river)}
.g-time{font-weight:800;font-size:14px;line-height:1.6;color:var(--river);font-variant-numeric:tabular-nums}
.g-title{font-weight:700;font-size:17px;line-height:1.35;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.g-desc{display:block;color:var(--muted);font-size:14px;margin-top:3px}
.g-side{display:grid;gap:7px;justify-items:end;padding-top:4px}
.g-dur{font-size:13px;color:var(--muted);font-variant-numeric:tabular-nums}
.g-bar{width:100%;height:8px;border-radius:4px;background:var(--mist);overflow:hidden}
.g-bar i{display:block;height:100%;background:var(--river);border-radius:4px}
.glance .is-failed .g-time{color:var(--brick)}
.glance .is-failed .g-bar i{background:var(--brick)}

.cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:18px;align-items:start}
.card{border-radius:18px;padding:22px 24px 24px}
.card-wide{grid-column:1/-1}
.reasons{columns:2 320px;column-gap:40px}
.reasons li{break-inside:avoid;margin-bottom:6px}
.card h3{font-weight:800;font-size:19px;line-height:1.3;letter-spacing:-.01em;margin-bottom:10px}
.card h4{font-weight:800;font-size:14px;margin:18px 0 8px}
.card p{margin-top:8px}
.card-sage{background:var(--sage)}
.card-sage h3{color:var(--green)}
.card-pale{background:var(--pale)}
.card-pale h3{color:var(--river)}
.card-butter{background:var(--butter)}
.card-plain{background:var(--paper);box-shadow:inset 0 0 0 1.5px var(--line)}
.card-brick{background:var(--brick);color:#fff}
.card-brick a{color:#fff}
.plain-list{margin:6px 0 0 18px}
.card-list,.meters,.files{list-style:none;display:grid;gap:8px;margin-top:12px}
.card-list a{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:10px;align-items:baseline;color:inherit;text-decoration:none}
.card-list a:hover b{text-decoration:underline}
.card-list .brief{color:var(--muted);font-size:13.5px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.card-brick .small,.card-brick .card-list .brief{color:#F9E1DD}
.num{font-size:13.5px;font-variant-numeric:tabular-nums;white-space:nowrap}
.meter{display:grid;grid-template-columns:minmax(0,120px) minmax(0,1fr) 44px;gap:12px;align-items:center;font-size:14px}
.meter span:first-child{font-weight:700;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.meter i{display:block;height:10px;border-radius:5px;background:var(--river)}
.meter .num{text-align:right}
.files code{font-size:12.5px;overflow-wrap:anywhere}

.toolbar{position:sticky;top:0;z-index:6;background:var(--paper);display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:12px 0;border-bottom:1.5px solid var(--line)}
.has-player .toolbar{top:60px}
.search{flex:1 1 260px;min-width:0;font:15px var(--font);color:var(--ink);padding:10px 14px;border:1.5px solid var(--line);border-radius:12px;background:var(--paper)}
.search:focus{outline:none;border-color:var(--river);box-shadow:0 0 0 3px var(--pale)}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{display:inline-flex;align-items:center;gap:7px;font:700 13px/1 var(--font);padding:8px 12px;border-radius:999px;border:0;background:var(--mist);color:var(--ink);cursor:pointer}
.chip[aria-pressed="false"]{background:transparent;color:var(--muted);box-shadow:inset 0 0 0 1.5px var(--line)}
.chip[aria-pressed="false"] .sw{opacity:.3}
.btn{font:700 13px/1 var(--font);padding:10px 14px;border-radius:12px;border:0;background:var(--ink);color:#fff;cursor:pointer;white-space:nowrap}
.btn-quiet{background:var(--mist);color:var(--ink)}
.count{font-size:13px;color:var(--muted);font-variant-numeric:tabular-nums;margin-left:auto}

.explorer{display:grid;grid-template-columns:minmax(0,5fr) minmax(0,7fr);margin-top:16px;border:1.5px solid var(--line);border-radius:18px;overflow:hidden}
.tree-pane{max-height:min(78vh,920px);overflow:auto;border-right:1.5px solid var(--line);overscroll-behavior:contain}
.detail-pane{max-height:min(78vh,920px);overflow:auto;padding:26px 30px 32px;overscroll-behavior:contain}
.tree,.spans{list-style:none}
.turn-head{position:sticky;top:0;z-index:2;width:100%;display:grid;grid-template-columns:12px 44px minmax(0,1fr) auto;gap:10px;align-items:baseline;padding:12px 16px;border:0;border-bottom:1.5px solid var(--line);background:var(--mist);color:var(--ink);font:inherit;text-align:left;cursor:pointer}
.chev{width:0;height:0;border-left:5px solid transparent;border-right:5px solid transparent;border-top:6px solid var(--muted);transform:translateY(-2px);transition:transform .15s}
.turn-head[aria-expanded="false"] .chev{transform:translateY(-2px) rotate(-90deg)}
.turn-time{font-weight:800;font-size:13px;color:var(--river);font-variant-numeric:tabular-nums}
.turn.is-failed .turn-time{color:var(--brick)}
.turn-title{font-weight:700;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.turn-dur,.row-dur{font-size:13px;color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap}
.row{display:grid;grid-template-columns:10px auto minmax(0,1fr) auto;column-gap:10px;row-gap:7px;align-items:center;padding:10px 16px 10px 38px;border-bottom:1px solid #E3EBF3;color:var(--ink);text-decoration:none}
.row:hover{background:#F4F8FC}
.row.is-selected{background:var(--pale);box-shadow:inset 4px 0 0 var(--river)}
.row-name{font-weight:700;white-space:nowrap}
.row-brief{color:var(--muted);font-size:13.5px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.row[data-check-step] .row-brief{white-space:normal;overflow-wrap:anywhere}
.row-brief.code{font:12.5px var(--code)}
.bar{grid-column:2/-1;position:relative;height:4px;border-radius:2px;background:var(--mist)}
.bar i{position:absolute;top:0;bottom:0;min-width:3px;border-radius:2px;background:var(--river)}
.kind,.sw{width:10px;height:10px;border-radius:3px;flex:none;background:var(--river)}
.k-prompt .kind,.k-prompt .sw{background:var(--sun);box-shadow:inset 0 0 0 1.5px #C99A00}
.k-response .kind,.k-response .sw,.k-response .bar i{background:var(--ink)}
.k-model .kind,.k-model .sw,.k-model .bar i{background:var(--green)}
.k-file .kind,.k-file .sw,.k-file .bar i{background:var(--slate)}
.k-subagent .kind,.k-subagent .sw{background:var(--paper);box-shadow:inset 0 0 0 2px var(--ink)}
.k-session .kind,.k-session .sw{background:var(--line)}
.k-note .kind,.k-note .sw{background:var(--butter);box-shadow:inset 0 0 0 1.5px #C99A00}
.k-prompt .bar i,.k-note .bar i{background:#E3B500}
.k-error .kind,.k-error .sw,.o-failed .kind,.o-failed .bar i{background:var(--brick)}
.o-failed .row-name{color:var(--brick)}
.tag{display:inline-block;font-weight:700;font-size:11.5px;line-height:1;padding:4px 8px;border-radius:999px;background:var(--brick);color:#fff;margin-left:8px;vertical-align:1px}
.tag-soft{background:var(--butter);color:var(--ink)}
.is-filtered,.is-future{display:none!important}
.no-match{padding:24px 16px;color:var(--muted)}

.detail-empty h3{font-weight:800;font-size:22px}
.detail-empty p{color:var(--muted);margin-top:6px}
.panel{display:none}
.panel.is-open,.no-js .panel:target{display:block}
.panel-kicker{font-size:13px;color:var(--muted)}
.panel h3{font-weight:800;font-size:26px;line-height:1.2;letter-spacing:-.015em;margin:4px 0 12px;overflow-wrap:anywhere}
.facts{display:flex;flex-wrap:wrap;gap:8px;list-style:none}
.fact{font-size:13px;padding:5px 11px;border-radius:999px;background:var(--mist);font-variant-numeric:tabular-nums}
.fact-ok{background:#DCEFE8;color:var(--green);font-weight:700}
.fact-failed{background:var(--brick);color:#fff;font-weight:700}
.fact-warn{background:var(--butter);font-weight:700}
.panel h4{font-weight:800;font-size:15px;margin:26px 0 8px}
.panel h5{font-weight:700;font-size:13px;color:var(--muted);margin:14px 0 6px}
.box{border:1.5px solid var(--line);border-radius:12px;padding:14px 16px;overflow:auto;max-height:480px}
pre{margin:0;white-space:pre-wrap;overflow-wrap:anywhere}
pre.code,.kv pre{font:12.5px/1.6 var(--code)}
pre.prose{font:15px/1.6 var(--font)}
.kv{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:8px 18px}
.kv dt{color:var(--muted);font-size:13.5px}
.omitted{color:var(--muted);font-size:14px}
.notes{list-style:none;display:grid;gap:10px;margin-top:18px}
.note{background:var(--butter);border-radius:12px;padding:12px 14px;font-size:14.5px}
.label{display:inline-block;font-weight:700;font-size:12px;line-height:1;padding:4px 8px;border-radius:999px;margin-right:8px;background:var(--ink);color:#fff;vertical-align:1px}
.label-brick{background:var(--brick)}.label-river{background:var(--river)}.label-green{background:var(--green)}.label-sun{background:var(--sun);color:var(--ink)}

.bookmarks{list-style:none;border-top:1.5px solid var(--line)}
.bookmarks li{border-bottom:1.5px solid var(--line)}
.bookmarks a{display:block;padding:14px 4px;color:inherit;text-decoration:none}
.bookmarks a:hover .bm-note{color:var(--river)}
.bm-note{font-weight:700}

.table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:14.5px}
.table th{text-align:left;font-weight:700;font-size:13px;color:var(--muted);padding:10px 12px;border-bottom:1.5px solid var(--ink)}
.table td{padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:top}
.table .num{text-align:right}
.table tr.is-failed td{color:var(--brick)}
.total{margin-top:14px;color:var(--muted)}
.total b{color:var(--ink)}

.agents{list-style:none;border-top:1.5px solid var(--line)}
.agents .agents{border-top:0;margin-left:28px}
.agent{display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px 16px;padding:12px 4px;border-bottom:1.5px solid var(--line)}
.agent-id{font:700 13px var(--code)}

.postmortem{background:#FBEAE8;border-radius:18px;padding:24px 26px;margin-top:28px}
.postmortem h2{font-weight:800;font-size:26px;letter-spacing:-.015em;color:var(--brick)}
.postmortem p{margin-top:8px}
.postmortem .root{color:var(--brick);font-weight:700}
.postmortem details{margin-top:14px}
.postmortem summary{cursor:pointer;font-weight:700}
.postmortem table{margin-top:10px;font-size:13.5px;border-collapse:collapse}
.postmortem td{padding:4px 14px 4px 0;vertical-align:top}
.postmortem td.t{color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap}
.postmortem tr.is-root td{color:var(--brick);font-weight:700}
.postmortem tr.is-retry td{color:#8A6100}
.postmortem tr.is-failure td{color:var(--brick)}
.postmortem ol,.postmortem ul{margin:6px 0 0 22px}

details.more{margin-top:18px;border:1.5px solid var(--line);border-radius:14px}
details.more>summary{cursor:pointer;padding:14px 18px;font-weight:700}
details.more>div{padding:0 18px 18px}
.facts-table{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:8px 24px;font-size:14.5px}
.facts-table dt{color:var(--muted)}

.player{position:sticky;top:0;z-index:7;background:var(--ink);color:#fff;border-top:1px solid #2B4A68}
.player .wrap{display:flex;flex-wrap:wrap;align-items:center;gap:12px 16px;padding-top:12px;padding-bottom:12px}
.player .btn{background:var(--sun);color:var(--ink)}
.player .btn-quiet{background:var(--ink-2);color:#fff}
#scrubber{flex:1 1 240px;accent-color:var(--sun)}
.pos{font-size:13px;color:var(--hush);font-variant-numeric:tabular-nums}
.cost{font-weight:800;font-size:16px;font-variant-numeric:tabular-nums}

.foot{display:flex;justify-content:space-between;gap:8px 16px;flex-wrap:wrap;margin-top:84px;padding:18px 0 44px;border-top:1.5px solid var(--ink);font-size:12.5px;color:var(--muted)}
.empty-page{padding:80px 0}

@media (max-width:1100px){.cards{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:860px){
  .wrap{padding:0 18px}
  .cards{grid-template-columns:1fr}
  .reasons{columns:1}
  .pop{position:static;width:auto;padding-top:10px}
  .glance a{grid-template-columns:56px minmax(0,1fr)}
  .g-side{display:none}
  .explorer{grid-template-columns:1fr}
  .tree-pane{border-right:0;border-bottom:1.5px solid var(--line);max-height:60vh}
  .detail-pane{max-height:none;padding:22px 18px}
  .skyline{height:110px}
  .row{padding-left:26px}
  .has-player .toolbar{position:static}
}
@media (prefers-reduced-motion:reduce){*{transition:none!important;scroll-behavior:auto!important}}
@media print{
  .toolbar,.player,.detail-pane{display:none}
  .explorer{display:block}
  .tree-pane{max-height:none;overflow:visible;border:0}
  .cover,.card,.pill,.notice{-webkit-print-color-adjust:exact;print-color-adjust:exact}
}
"""


EXPLORER_JS = r"""
document.documentElement.className = document.documentElement.className.replace('no-js', 'js');
(function () {
  // The status pill's panel. A click, tap or Enter opens it and keeps it
  // open. With a mouse, hovering opens it after a short pause, leaving gives
  // a grace period, and reaching the panel keeps it open. It closes with its
  // Close button, a click outside, or Escape.
  var hover = window.matchMedia && window.matchMedia('(hover: hover)').matches;
  var all = [];
  [].slice.call(document.querySelectorAll('details.more-pill')).forEach(function (box) {
    var pinned = false, openTimer = null, closeTimer = null;
    var summary = box.querySelector('summary');
    var pop = box.querySelector('.pop');
    var close = box.querySelector('.pop-close');
    function shut(focus) {
      clearTimeout(openTimer); clearTimeout(closeTimer);
      box.open = false; pinned = false;
      if (focus) summary.focus();
    }
    all.push({box: box, shut: shut});
    box.addEventListener('toggle', function () {
      if (!box.open) return;
      all.forEach(function (other) { if (other.box !== box) other.shut(false); });
      // Open toward the left when the panel would run off the right edge.
      if (pop) {
        pop.classList.remove('pop-end');
        if (pop.getBoundingClientRect().right > document.documentElement.clientWidth - 12) {
          pop.classList.add('pop-end');
        }
      }
    });
    if (hover) {
      box.addEventListener('mouseenter', function () {
        clearTimeout(closeTimer);
        if (!box.open) openTimer = setTimeout(function () { box.open = true; }, 150);
      });
      box.addEventListener('mouseleave', function () {
        clearTimeout(openTimer);
        if (!pinned) closeTimer = setTimeout(function () { box.open = false; }, 600);
      });
      if (pop) pop.addEventListener('mouseenter', function () { pinned = true; });
    }
    summary.addEventListener('click', function (e) {
      clearTimeout(openTimer); clearTimeout(closeTimer);
      if (box.open && !pinned) { e.preventDefault(); pinned = true; }
      else pinned = !box.open;
    });
    if (close) close.addEventListener('click', function () { shut(true); });
    box.addEventListener('click', function (e) {
      if (e.target.closest('[data-goto]')) shut(false);
    });
    document.addEventListener('click', function (e) {
      if (box.open && !box.contains(e.target)) shut(false);
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && box.open) shut(true);
    });
  });
})();
function initExplorer(opts) {
  opts = opts || {};
  var tree = document.getElementById('tree');
  if (!tree) return null;
  var trace = document.getElementById('trace');
  var pane = document.getElementById('tree-pane');
  var detail = document.getElementById('detail');
  var empty = document.getElementById('detail-empty');
  var noMatch = document.getElementById('no-match');
  var search = document.getElementById('search');
  var count = document.getElementById('search-count');
  var toggleAll = document.getElementById('toggle-all');
  var chips = [].slice.call(document.querySelectorAll('#trace .chip'));
  var rows = [].slice.call(tree.querySelectorAll('.row'));
  var turns = [].slice.call(tree.querySelectorAll('.turn'));
  var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var byKey = {};
  rows.forEach(function (row) { byKey[row.dataset.span] = row; });
  var active = {};
  chips.forEach(function (chip) { active[chip.dataset.kind] = true; });
  var cache = new Map();
  var current = null;

  function panelFor(row) {
    return opts.panelFor ? opts.panelFor(row) : document.getElementById('p-' + row.dataset.span);
  }
  function textOf(row) {
    var text = cache.get(row);
    if (text === undefined) {
      var extra = '';
      if (opts.textFor) extra = opts.textFor(row);
      else { var p = document.getElementById('p-' + row.dataset.span); extra = p ? p.textContent : ''; }
      text = (row.textContent + ' ' + extra).toLowerCase();
      cache.set(row, text);
    }
    return text;
  }
  function setOpen(turn, open) {
    var head = turn.querySelector('.turn-head');
    var list = turn.querySelector('.spans');
    head.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (list) list.hidden = !open;
  }
  function keepVisible(row) {
    var r = row.getBoundingClientRect(), p = pane.getBoundingClientRect();
    var head = 48;
    if (r.top < p.top + head) pane.scrollTop -= p.top + head - r.top;
    else if (r.bottom > p.bottom) pane.scrollTop += r.bottom - p.bottom;
  }
  function select(row, how) {
    how = how || {};
    if (!row) return;
    if (current && current !== row) {
      current.classList.remove('is-selected');
      current.removeAttribute('aria-current');
      var old = panelFor(current);
      if (old) old.classList.remove('is-open');
    }
    current = row;
    row.classList.add('is-selected');
    row.setAttribute('aria-current', 'step');
    var turn = row.closest('.turn');
    if (turn) setOpen(turn, true);
    var panel = panelFor(row);
    if (empty) empty.hidden = true;
    if (panel) { panel.classList.add('is-open'); detail.scrollTop = 0; }
    if (how.focus) row.focus({preventScroll: true});
    if (how.scroll !== false) keepVisible(row);
  }
  function visibleRows() {
    return rows.filter(function (row) { return row.offsetParent !== null; });
  }
  function move(delta) {
    var list = visibleRows();
    if (!list.length) return;
    var i = list.indexOf(current);
    select(list[i < 0 ? 0 : Math.max(0, Math.min(list.length - 1, i + delta))], {focus: true});
  }
  function apply() {
    var q = search ? search.value.trim().toLowerCase() : '';
    var step = /^step\s+(\d+)$/.exec(q);
    var exact = step && rows.some(function (row) { return row.dataset.checkStep === step[1]; });
    var shown = 0;
    rows.forEach(function (row) {
      var matches = exact ? row.dataset.checkStep === step[1]
        : !q || textOf(row).indexOf(q) !== -1;
      var ok = !!active[row.dataset.kind] && matches;
      row.parentElement.classList.toggle('is-filtered', !ok);
      if (ok) shown++;
    });
    turns.forEach(function (turn) {
      var any = !!turn.querySelector('.spans > li:not(.is-filtered)');
      turn.classList.toggle('is-filtered', !any);
      if (q && any) setOpen(turn, true);
    });
    var filtering = q || chips.some(function (c) { return c.getAttribute('aria-pressed') === 'false'; });
    if (count) count.textContent = filtering ? shown + ' of ' + rows.length + ' steps' : rows.length + ' steps';
    if (noMatch) noMatch.hidden = shown !== 0;
  }
  function goTo(target) {
    var row = null;
    if (byKey[target]) row = byKey[target];
    else {
      var turn = document.getElementById(target);
      if (turn) row = turn.querySelector('.row');
    }
    if (!row) return;
    if (row.parentElement.classList.contains('is-filtered')) {
      if (search) search.value = '';
      chips.forEach(function (c) { c.setAttribute('aria-pressed', 'true'); active[c.dataset.kind] = true; });
      apply();
    }
    trace.scrollIntoView({behavior: reduce ? 'auto' : 'smooth', block: 'start'});
    select(row);
  }

  tree.addEventListener('click', function (e) {
    var row = e.target.closest('.row');
    if (row) { e.preventDefault(); select(row, {scroll: false}); return; }
    var head = e.target.closest('.turn-head');
    if (head) setOpen(head.closest('.turn'), head.getAttribute('aria-expanded') !== 'true');
  });
  tree.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowDown' || e.key === 'j') { e.preventDefault(); move(1); }
    else if (e.key === 'ArrowUp' || e.key === 'k') { e.preventDefault(); move(-1); }
  });
  chips.forEach(function (chip) {
    chip.addEventListener('click', function () {
      var on = chip.getAttribute('aria-pressed') !== 'true';
      chip.setAttribute('aria-pressed', on ? 'true' : 'false');
      active[chip.dataset.kind] = on;
      apply();
    });
  });
  if (toggleAll) toggleAll.addEventListener('click', function () {
    var open = toggleAll.dataset.open !== 'true';
    turns.forEach(function (turn) { setOpen(turn, open); });
    toggleAll.dataset.open = open ? 'true' : 'false';
    toggleAll.textContent = open ? 'Collapse all' : 'Expand all';
  });
  var timer = null;
  if (search) search.addEventListener('input', function () {
    clearTimeout(timer);
    timer = setTimeout(apply, 120);
  });
  document.addEventListener('keydown', function (e) {
    var tag = document.activeElement ? document.activeElement.tagName : '';
    if (e.key === '/' && search && !/^(INPUT|TEXTAREA|SELECT)$/.test(tag)) {
      e.preventDefault(); search.focus(); search.select();
    } else if (e.key === 'Escape' && document.activeElement === search) {
      search.value = ''; apply(); search.blur();
    }
  });
  document.addEventListener('click', function (e) {
    var link = e.target.closest('[data-goto]');
    if (!link) return;
    e.preventDefault();
    goTo(link.getAttribute('data-goto'));
  });

  apply();
  var initial = null;
  var hash = location.hash.slice(1);
  if (hash.indexOf('p-') === 0) initial = byKey[hash.slice(2)];
  if (!initial && opts.initial) initial = opts.initial(rows);
  if (!initial) initial = tree.querySelector('.row.o-failed') || rows[0];
  if (initial) select(initial);
  return {select: select, rows: rows, byKey: byKey, current: function () { return current; }};
}
"""

SHARE_JS = EXPLORER_JS + "\ninitExplorer();\n"

# The replay page builds a step's panel from EVENTS when it is first
# selected, with the same layout render_panel() writes for share.
REPLAY_JS = r"""
(function () {
  var detail = document.getElementById('detail');
  var built = new Map();
  var IO = {
    tool_call: [['arguments', 'input', 'args'], ['result', 'content', 'output', 'error', 'message', 'stdout']],
    user_prompt: [['prompt', 'content', 'text', 'message'], []],
    assistant_response: [[], ['text', 'content', 'response', 'message']],
    llm_request: [['messages', 'prompt', 'input'], ['content', 'text', 'response', 'output']],
    llm_response: [[], ['content', 'text', 'response', 'output']],
    error: [[], ['message', 'error', 'detail', 'traceback']],
    file_read: [['uri', 'path', 'file_path'], []],
    file_write: [['uri', 'path', 'file_path'], []],
    subagent_start: [['prompt', 'description', 'task'], ['result', 'output', 'summary', 'last_message']],
    tool_result: [[], ['result', 'content', 'output', 'error']]
  };
  var PROSE = {user_prompt: true, assistant_response: true, subagent_start: true};
  var CAPTIONS = {tool_call: ['Call', 'Result'], llm_request: ['Request', 'Response'], subagent_start: ['Start', 'Stop']};

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }
  function json(value) {
    try { var text = JSON.stringify(value, null, 2); return text === undefined ? String(value) : text; }
    catch (err) { return String(value); }
  }
  function isObject(value) { return value !== null && typeof value === 'object' && !Array.isArray(value); }
  function kv(pairs) {
    var dl = el('dl', 'kv');
    pairs.forEach(function (pair) {
      dl.appendChild(el('dt', null, pair[0]));
      var dd = el('dd');
      dd.appendChild(el('pre', null, typeof pair[1] === 'string' ? pair[1] : json(pair[1])));
      dl.appendChild(dd);
    });
    return dl;
  }
  function box(value, prose) {
    var wrap = el('div', 'box');
    if (typeof value === 'string') wrap.appendChild(el('pre', prose ? 'prose' : 'code', value));
    else if (isObject(value) && Object.keys(value).length) {
      wrap.appendChild(kv(Object.keys(value).map(function (k) { return [k, value[k]]; })));
    } else wrap.appendChild(el('pre', 'code', json(value)));
    return wrap;
  }
  function pick(data, keys, used) {
    if (!isObject(data)) return {found: false};
    for (var i = 0; i < keys.length; i++) {
      if (Object.prototype.hasOwnProperty.call(data, keys[i])) {
        used[keys[i]] = true;
        return {found: true, value: data[keys[i]]};
      }
    }
    return {found: false};
  }
  function clock(offset) {
    var m = Math.floor(offset / 60), s = offset - m * 60;
    return m ? m + ' min ' + s.toFixed(0) + ' s in' : s.toFixed(1) + ' s in';
  }
  function buildPanel(row) {
    var idx = row.dataset.ev.split(',').map(Number);
    var events = idx.map(function (i) { return EVENTS[i]; });
    var first = events[0], end = events.length > 1 ? events[1] : null;
    var spec = IO[first.event_type] || [[], []];
    var used = [{}, {}];
    var prose = !!PROSE[first.event_type];
    var input = pick(first.data, spec[0], used[0]);
    var output = end ? pick(end.data, spec[1], used[1])
      : (spec[0].length ? {found: false} : pick(first.data, spec[1], used[0]));

    var panel = el('section', 'panel');
    panel.id = 'p-' + row.dataset.span;
    panel.appendChild(el('p', 'panel-kicker', row.dataset.kicker));
    panel.appendChild(el('h3', null, row.querySelector('.row-name').firstChild.textContent));
    var facts = el('ul', 'facts');
    JSON.parse(row.dataset.facts).forEach(function (fact) {
      facts.appendChild(el('li', fact[1] ? 'fact fact-' + fact[1] : 'fact', fact[0]));
    });
    panel.appendChild(facts);
    if (input.found) { panel.appendChild(el('h4', null, 'Input')); panel.appendChild(box(input.value, prose)); }
    if (output.found) { panel.appendChild(el('h4', null, 'Output')); panel.appendChild(box(output.value, prose)); }
    else if (first.event_type === 'tool_call' && !end) {
      panel.appendChild(el('h4', null, 'Output'));
      panel.appendChild(el('p', 'omitted', 'No result was recorded for this call.'));
    }
    panel.appendChild(el('h4', null, 'Attributes'));
    var captions = CAPTIONS[first.event_type] || ['Event', 'Event'];
    events.forEach(function (ev, n) {
      var pairs = [['event_type', ev.event_type], ['event_id', ev.event_id || 'none'], ['time', clock(ev._offset || 0)]];
      if (typeof ev.duration_ms === 'number') pairs.push(['duration_ms', String(ev.duration_ms)]);
      if (isObject(ev.data)) Object.keys(ev.data).forEach(function (k) { if (!used[n][k]) pairs.push([k, ev.data[k]]); });
      if (end) panel.appendChild(el('h5', null, captions[n]));
      var wrap = el('div', 'box');
      wrap.appendChild(kv(pairs));
      panel.appendChild(wrap);
    });
    return panel;
  }
  function panelFor(row) {
    var panel = built.get(row);
    if (!panel) { panel = buildPanel(row); detail.appendChild(panel); built.set(row, panel); }
    return panel;
  }
  function textFor(row) {
    return row.dataset.ev.split(',').map(function (i) { return json(EVENTS[+i].data); }).join(' ');
  }

  var explorer = initExplorer({panelFor: panelFor, textFor: textFor});
  var rows = explorer ? explorer.rows : [];
  var turns = [].slice.call(document.querySelectorAll('#tree .turn'));
  var scrub = document.getElementById('scrubber');
  var btn = document.getElementById('btn-play');
  var pos = document.getElementById('position');
  var costEl = document.getElementById('cost');
  var last = EVENTS.length - 1;
  var rowAt = [];
  var r = 0, latest = null;
  for (var i = 0; i <= last; i++) {
    while (r < rows.length && +rows[r].dataset.i <= i) { latest = rows[r]; r++; }
    rowAt.push(latest);
  }
  var idx = last, playing = false, timer = null;

  function show(i) {
    idx = i;
    rows.forEach(function (row) { row.parentElement.classList.toggle('is-future', +row.dataset.i > i); });
    turns.forEach(function (turn) { turn.classList.toggle('is-future', +turn.dataset.i > i); });
    scrub.value = i;
    pos.textContent = (i + 1) + ' of ' + EVENTS.length + ' events';
    var cost = COSTS[i];
    costEl.textContent = cost === null ? 'n/a' : '$' + cost.toFixed(4);
    var current = explorer && explorer.current();
    if (explorer && rowAt[i] && (!current || +current.dataset.i > i)) explorer.select(rowAt[i]);
  }
  function stop() {
    playing = false;
    clearTimeout(timer);
    btn.textContent = idx >= last ? 'Play from start' : 'Play';
    btn.setAttribute('aria-pressed', 'false');
  }
  function tick() {
    if (!playing) return;
    if (idx >= last) { stop(); return; }
    var next = idx + 1;
    show(next);
    if (explorer && rowAt[next] && +rowAt[next].dataset.i === next) explorer.select(rowAt[next]);
    var gap = next < last ? (EVENTS[next + 1]._offset - EVENTS[next]._offset) : 0;
    timer = setTimeout(tick, Math.max(80, Math.min(gap * 1000 / 4, 800)));
  }
  function togglePlay() {
    if (playing) { stop(); return; }
    if (idx >= last) show(0);
    playing = true;
    btn.textContent = 'Pause';
    btn.setAttribute('aria-pressed', 'true');
    timer = setTimeout(tick, 300);
  }
  function showAll() { stop(); show(last); stop(); }
  btn.addEventListener('click', togglePlay);
  document.getElementById('btn-all').addEventListener('click', showAll);
  scrub.addEventListener('input', function () { stop(); show(+scrub.value); stop(); });
  show(last);
  stop();
})();
"""
