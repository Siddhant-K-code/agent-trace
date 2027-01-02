"""Write an agent-strace session as an ATIF v2.0 trajectories document.

``agent-strace export --format atif`` writes the session in the Agent
Trajectory Interchange Format (ATIF), version ``ATIF-v2.0``: a
``trajectories`` document (``.atif.jsonl``) of one JSON record per line. Line
1 is the ``meta`` header with a manifest. A ``trajectory`` record and its
``step`` records follow, first for the session, then for each subagent the
session recorded. Tools that read ATIF can then read the session directly.
The specification is published at https://atif.harborframework.com/.

The mapping, in trace order:

- ``user_prompt`` is a ``user`` step with the prompt as content. A prompt
  that an import marked as a compaction summary is a ``system`` step with
  ``compaction.summary``.
- ``assistant_response`` and ``llm_response`` are ``agent`` steps, one per
  model turn, with its text, reasoning, model, stop reason and token counts.
  Events with the same ``message_id`` or ``response_id`` are one step.
- ``tool_call`` is an action of the open agent step, with the result or error
  the trace pairs with it as its output. A call after a recorded result opens
  a new agent step, because the model saw the result first.
- An ``error`` linked to a model request is an agent step that stopped with
  ``errored``. Any other error that is not a tool's is a ``system`` step with
  the error.
- Events of a subagent recorded inside the session (``agent_id``, or a Claude
  Code sidechain) go to a child trajectory with ``parent_reason`` ``subagent``.

Nothing is invented. A time is written only when the event recorded a usable
one, not when an import inferred it. Token counts, costs and exit codes are
written only when recorded, and agent-strace's own cost estimates never are.
An action has ``errored`` only when the trace recorded a failure or a non-zero
exit code. Text is written as stored, after agent-strace's redaction, and each
redaction marker is listed in the ``modified_fields`` of the object that holds
it.

ATIF readers must take lines of at least 16 MiB. A text, data object or
arguments object over MAX_INLINE_BYTES of JSON keeps a preview of its own
type, and the values of a step whose record would be over MAX_RECORD_BYTES
are cut further, each with a ``truncation`` entry in ``modified_fields``. No
line is over MAX_RECORD_BYTES: a record that would be over it even with every
value cut raises RecordTooLarge, and nothing is written.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .correlation import correlate_tool_events
from .cost import reasoning_output_tokens, usage_detail_with_cache
from .event_data import event_id_of, parent_id_of, tool_arguments
from .failures import ERROR_TYPE_OTHER, error_text, llm_failure
from .models import EventType, SessionMeta, TraceEvent, usable_number, usable_time
from .pairing import event_model
from .recorded_setup import export_setup, session_agent_version
from .session_outcome import (
    SESSION_END_REASON_KEYS,
    final_session_end,
    recorded_exit_code,
    recorded_session_status,
)
from .session_paths import SHELL_TOOLS, command_text, session_cwd

SCHEMA_VERSION = "ATIF-v2.0"
DOCUMENT_TYPE = "trajectories"
# The reverse-DNS namespace of the fields ATIF has no place for.
EXTENSION_NAMESPACE = "io.github.siddhant-k-code.agent-trace"
# A text, data object or arguments object longer than this many bytes of
# JSON is cut to a preview of its own type (SPEC.md Field Modifications rule 3).
MAX_INLINE_BYTES = 1024 * 1024
# No record line is over this many bytes, under the 16 MiB every ATIF reader
# must take. A step over it has its values cut further, and a record that is
# over it even with every value cut is refused (RecordTooLarge).
MAX_RECORD_BYTES = 15 * 1024 * 1024
SUBAGENT_REASON = "subagent"

_INT32_MIN, _INT32_MAX = -(2**31), 2**31 - 1
_INT64_MAX = 2**63 - 1
# Imports mark these events' times as not recorded.
_UNTIMED = frozenset({"inferred", "untimed"})
# A str never holds a valid surrogate pair as two code points, so any
# surrogate code point is a lone one, which UTF-8 cannot encode.
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
# Deeper values are replaced, so json.dumps never hits the recursion limit.
_MAX_DEPTH = 200
# A JSON preview follows the cut this many levels down, then ends there.
_PREVIEW_DEPTH = 32
# Returned by _json_head when not even an empty value of the type fits.
_NOTHING = object()
# The markers agent-strace's redaction writes: [REDACTED] and [REDACTED:kind].
_REDACTION_MARKER = re.compile(r"\[REDACTED(?::([a-z0-9-]+))?\]")
_ID_MARKER = "[REDACTED"
# Provider stop reasons, lowercased, and the ATIF Step.stop_reason for each.
_STOP_REASONS = {
    "end_turn": "completed",
    "stop": "completed",
    "stop_sequence": "completed",
    "completed": "completed",
    "complete": "completed",
    "tool_use": "tools",
    "tool_calls": "tools",
    "function_call": "tools",
    "tools": "tools",
    "max_tokens": "max_tokens",
    "max_output_tokens": "max_tokens",
    "length": "max_tokens",
    "model_context_window_exceeded": "context_limit",
    "context_limit": "context_limit",
    "refusal": "refused",
    "content_filter": "refused",
    "safety": "refused",
    "cancelled": "cancelled",
    "canceled": "cancelled",
}
_STOP_REASON_KEYS = ("stop_reason", "finish_reason", "finish")
_CANCELLED_STATUSES = frozenset({"cancelled", "canceled", "interrupted"})


@dataclass
class ExportSummary:
    """What :func:`session_to_atif` wrote and left out."""

    trajectories: int = 0
    subagents: int = 0
    steps: Counter[str] = field(default_factory=Counter)
    actions: int = 0
    results_on_calls: int = 0
    unpaired_outcomes: int = 0
    status: str = ""
    skipped: Counter[str] = field(default_factory=Counter)
    replaced: Counter[str] = field(default_factory=Counter)
    cut: int = 0

    @property
    def total_steps(self) -> int:
        return sum(self.steps.values())


@dataclass
class _Action:
    action_id: str
    name: str
    event_ids: list[str] = field(default_factory=list)
    arguments: dict[str, Any] | None = None
    output: list[dict[str, Any]] = field(default_factory=list)
    errored: bool = False
    error: dict[str, Any] | None = None
    executor: str = ""
    shell: dict[str, Any] | None = None
    mcp: dict[str, Any] | None = None
    start: int | None = None
    end: int | None = None
    modified: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class _Step:
    source: str
    event_ids: list[str] = field(default_factory=list)
    content: list[dict[str, Any]] = field(default_factory=list)
    actions: list[_Action] = field(default_factory=list)
    start: int | None = None
    end: int | None = None
    model: str = ""
    stop_reason: str = ""
    error: dict[str, Any] | None = None
    metrics: dict[str, Any] | None = None
    compaction: dict[str, Any] | None = None
    modified: dict[str, dict[str, Any]] = field(default_factory=dict)
    response_ids: set[str] = field(default_factory=set)
    has_text: bool = False
    observed: bool = False

    def at(self, ms: int | None) -> None:
        if ms is None:
            return
        self.start = ms if self.start is None else min(self.start, ms)
        self.end = ms if self.end is None else max(self.end, ms)


@dataclass
class _Trajectory:
    trajectory_id: str
    parent_id: str = ""
    parent_reason: str = ""
    parent_event_id: str = ""
    role: str = ""
    model: str = ""
    steps: list[_Step] = field(default_factory=list)
    current: _Step | None = None
    by_response: dict[str, _Step] = field(default_factory=dict)
    # The response_id written for each response ID the trace recorded, and
    # those taken, so two responses never share one once cleaned.
    response_names: dict[str, str] = field(default_factory=dict)
    written_responses: set[str] = field(default_factory=set)
    next_response_suffix: dict[str, int] = field(default_factory=dict)
    action_ids: set[str] = field(default_factory=set)
    # The next "#N" suffix to try for each base action ID.
    next_suffix: dict[str, int] = field(default_factory=dict)
    event_ids: set[str] = field(default_factory=set)
    first_ms: int | None = None
    last_ms: int | None = None


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------

def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _usable_id(value: object) -> str:
    """Return an ID that still identifies something: not empty and not redacted."""
    text = _text(value).strip()
    return "" if not text or _ID_MARKER in text else text


def _iso(ms: int) -> str:
    seconds, millis = divmod(ms, 1000)
    moment = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{millis:03d}Z"


def _event_ms(event: TraceEvent) -> int | None:
    """Return the event's time in Unix milliseconds, or None when it recorded none."""
    data = event.data if isinstance(event.data, Mapping) else {}
    if _text(data.get("timing")) in _UNTIMED:
        return None
    seconds = usable_time(event.timestamp)
    if seconds is None or seconds <= 0:
        return None
    return round(seconds * 1000)


def _count(value: object, maximum: int = _INT64_MAX) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= maximum else None


def _failed(event: TraceEvent) -> bool:
    data = event.data
    return (
        event.event_type == EventType.ERROR
        or data.get("is_error") is True
        or data.get("success") is False
    )


def _unique(base: str, taken: set[str], next_suffix: dict[str, int]) -> str:
    """Return ``base``, or ``base#N`` with the first N from 2 not taken, and take it.

    The next N for each base is kept, so k values with one base cost O(k).
    """
    candidate = base
    if candidate in taken:
        suffix = next_suffix.get(base, 2)
        while f"{base}#{suffix}" in taken:
            suffix += 1
        next_suffix[base] = suffix + 1
        candidate = f"{base}#{suffix}"
    taken.add(candidate)
    return candidate


def _clean_text(value: str, replaced: Counter[str]) -> str:
    if _LONE_SURROGATE.search(value):
        replaced["lone surrogate"] += 1
        return _LONE_SURROGATE.sub("\ufffd", value)
    return value


def _clean(value: Any, replaced: Counter[str], depth: int = 0) -> Any:
    """Return ``value`` with text UTF-8 can encode and numbers JSON can hold."""
    if depth > _MAX_DEPTH:
        replaced["value nested too deeply"] += 1
        return None
    if isinstance(value, str):
        return _clean_text(value, replaced)
    if isinstance(value, float) and not math.isfinite(value):
        replaced["non-finite number"] += 1
        return None
    if isinstance(value, Mapping):
        return {
            _clean_text(str(key), replaced): _clean(item, replaced, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_clean(item, replaced, depth + 1) for item in value]
    return value


def _markers(value: Any, found: Counter[str], depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        return
    if isinstance(value, str):
        if _ID_MARKER in value:
            for match in _REDACTION_MARKER.finditer(value):
                found[match.group(1) or ""] += 1
    elif isinstance(value, Mapping):
        for item in value.values():
            _markers(item, found, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _markers(item, found, depth + 1)


def _redactions(value: Any) -> list[dict[str, Any]]:
    """Return one ATIF RedactionInfo per kind of redaction marker in ``value``."""
    found: Counter[str] = Counter()
    _markers(value, found)
    entries = []
    for kind in sorted(found):
        entry: dict[str, Any] = {"strategy": "masked", "reason": "secret"}
        if kind:
            entry["code"] = kind
        entry["count"] = found[kind]
        entries.append(entry)
    return entries


def _note(modified: dict[str, dict[str, Any]], key: str, value: Any) -> None:
    """Record the redaction markers in ``value`` under ``modified[key]``."""
    entries = _redactions(value)
    if entries:
        modified.setdefault(key, {})["redactions"] = entries


class _Writer:
    """Builds content parts and notes their redaction markers.

    Long values are cut later, by :func:`_fit`, once the whole record is known.
    """

    def __init__(self, summary: ExportSummary) -> None:
        self.summary = summary

    def _inline(self, text: str, modified: dict[str, dict[str, Any]], key: str) -> str:
        text = _clean_text(text, self.summary.replaced)
        _note(modified, key, text)
        return text

    def text_part(self, text: str) -> dict[str, Any]:
        modified: dict[str, dict[str, Any]] = {}
        part: dict[str, Any] = {"type": "text", "text": self._inline(text, modified, "text")}
        if modified:
            part["modified_fields"] = modified
        return part

    def reasoning_part(self, text: str) -> dict[str, Any]:
        modified: dict[str, dict[str, Any]] = {}
        part: dict[str, Any] = {
            "type": "reasoning",
            "reasoning": {"text": self._inline(text, modified, "reasoning.text")},
        }
        if modified:
            part["modified_fields"] = modified
        return part

    def parts(self, value: Any) -> list[dict[str, Any]]:
        """Return a prompt or a tool result as ATIF content parts."""
        if value is None:
            return []
        if isinstance(value, str):
            return [self.text_part(value)] if value else []
        if isinstance(value, Mapping):
            part: dict[str, Any] = {"type": "data", "data": dict(value)}
            modified: dict[str, dict[str, Any]] = {}
            _note(modified, "data", value)
            if modified:
                part["modified_fields"] = modified
            return [part]
        if (
            isinstance(value, list) and value
            and all(
                isinstance(item, Mapping) and item.get("type") == "text"
                and isinstance(item.get("text"), str)
                for item in value
            )
        ):
            # MCP and Anthropic content blocks that are all text.
            return [self.text_part(item["text"]) for item in value if item["text"]]
        return [self.text_part(json.dumps(value, ensure_ascii=False, default=str))]

    def inline(self, text: str, modified: dict[str, dict[str, Any]], key: str) -> str:
        return self._inline(text, modified, key)


# ---------------------------------------------------------------------------
# Size limits
# ---------------------------------------------------------------------------

def _size(value: Any) -> int:
    """Return the bytes ``value`` takes in the document's compact JSON."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _cut_text(text: str, budget: int) -> str:
    """Return the longest head of ``text`` whose JSON string fits ``budget`` bytes."""
    budget -= 2  # the quotes
    head = text.encode("utf-8")[:max(budget, 0)].decode("utf-8", "ignore")
    if _size(head) - 2 <= budget:
        return head
    # Escapes such as \\n or \\u0000 take more bytes than the text.
    low, high = 0, len(head)
    while low < high:
        middle = (low + high + 1) // 2
        if _size(head[:middle]) - 2 <= budget:
            low = middle
        else:
            high = middle - 1
    return head[:low]


def _json_head(value: Any, budget: int, depth: int = 0) -> Any:
    """Return a head of ``value`` of the same JSON type in at most ``budget`` bytes.

    A string keeps its first characters, an object its first members and an
    array its first items, and the member or item that does not fit is cut
    the same way. Returns ``_NOTHING`` when not even an empty value fits.
    """
    if _size(value) <= budget:
        return value
    if budget < 2:
        return _NOTHING
    if isinstance(value, str):
        return _cut_text(value, budget)
    if isinstance(value, Mapping):
        members: dict[str, Any] = {}
        used = 2
        for key, item in value.items():
            cost = _size(key) + 1 + (1 if members else 0)
            item_size = _size(item)
            if used + cost + item_size <= budget:
                members[key] = item
                used += cost + item_size
                continue
            if depth < _PREVIEW_DEPTH and budget - used - cost >= 2:
                head = _json_head(item, budget - used - cost, depth + 1)
                if head is not _NOTHING:
                    members[key] = head
            break
        return members
    if isinstance(value, list):
        items: list[Any] = []
        used = 2
        for item in value:
            cost = 1 if items else 0
            item_size = _size(item)
            if used + cost + item_size <= budget:
                items.append(item)
                used += cost + item_size
                continue
            if depth < _PREVIEW_DEPTH and budget - used - cost >= 2:
                head = _json_head(item, budget - used - cost, depth + 1)
                if head is not _NOTHING:
                    items.append(head)
            break
        return items
    return _NOTHING


class RecordTooLarge(ValueError):
    """A record of the document would be over MAX_RECORD_BYTES even with every value cut."""


class _DoesNotFit(Exception):
    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.size = size


# A value the export may cut: (owner, key, holder, name, cut_at_capture).
# ``holder[name]`` is the value, and ``owner["modified_fields"][key]``
# records the cut, keyed by the local field path as SPEC.md asks.
# ``cut_at_capture`` is true when the stored value is itself a cut copy, so
# its size is not the original's.
_Slot = tuple[dict[str, Any], str, dict[str, Any], str, bool]
# What a "modified_fields" object adds to an owner that has none: ,"modified_fields":{}
_MODIFIED_FIELDS_BYTES = len(',"modified_fields":{}')


def _cut_at_capture(action: dict[str, Any], key: str) -> bool:
    return "truncation" in action.get("modified_fields", {}).get(key, {})


def _part_slots(part: dict[str, Any], cut_at_capture: bool = False) -> list[_Slot]:
    kind = part.get("type")
    if kind in ("text", "data"):
        return [(part, kind, part, kind, cut_at_capture)]
    if kind == "reasoning":
        return [(part, "reasoning.text", part["reasoning"], "text", cut_at_capture)]
    return []


def _step_slots(step: dict[str, Any]) -> list[_Slot]:
    """Return the values a step may have cut."""
    slots: list[_Slot] = []
    for part in step.get("content", []):
        slots.extend(_part_slots(part))
    for key in ("compaction", "error"):
        holder = step.get(key)
        name = "summary" if key == "compaction" else "message"
        if isinstance(holder, dict) and isinstance(holder.get(name), str):
            slots.append((step, f"{key}.{name}", holder, name, False))
    for action in step.get("actions", []):
        if isinstance(action.get("arguments"), dict):
            slots.append((action, "arguments", action, "arguments",
                          _cut_at_capture(action, "arguments")))
        # A result that capture cut has a truncation entry under "output".
        output_cut = _cut_at_capture(action, "output")
        for part in action.get("output", []):
            slots.extend(_part_slots(part, output_cut))
        error = action.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            slots.append((action, "error.message", error, "message", False))
        shell = action.get("canonical", {}).get("shell_command")
        if isinstance(shell, dict) and isinstance(shell.get("command"), str):
            slots.append((action, "canonical.shell_command.command", shell, "command", False))
    return slots


def _truncation(value: Any, size: int, cut_at_capture: bool) -> dict[str, Any]:
    if cut_at_capture:
        return {"strategy": "head"}
    original = len(value.encode("utf-8")) if isinstance(value, str) else size
    return {"original_bytes": original, "strategy": "head"}


def _entry_bytes(slot: _Slot, value: Any, size: int) -> int:
    """Return at most what recording a cut of ``value`` adds to the record."""
    owner, key, _, _, cut_at_capture = slot
    entry = _size(key) + 1 + _size({"truncation": _truncation(value, size, cut_at_capture)}) + 1
    return entry + (0 if "modified_fields" in owner else _MODIFIED_FIELDS_BYTES)


def _fit(record: dict[str, Any], slots: Sequence[_Slot], limit: int) -> int:
    """Cut the values in ``slots`` so each fits MAX_INLINE_BYTES and ``record``
    fits ``limit`` bytes of JSON; return how many values were cut.

    A value over MAX_INLINE_BYTES is cut to at most that. If the record is
    still over ``limit``, every value is cut to at most one preview size L,
    the largest that fits, down to an empty string or object. A value is
    kept whole when cutting it to L would not save more than its truncation
    entry adds. Each cut value keeps a valid head of its own type and gets a
    ``truncation`` entry in its owner's ``modified_fields``, with the value's
    original size unless capture had already cut it. Raises ``_DoesNotFit``
    when the record is over ``limit`` even with every value cut, and writes
    nothing to the record then.
    """
    values = [holder[name] for _, _, holder, name, _ in slots]
    sizes = [_size(value) for value in values]
    entries = [_entry_bytes(slot, value, size) for slot, value, size in zip(slots, values, sizes)]
    overhead = _size(record) - sum(sizes)

    def total(level: int) -> int:
        # A value cut to ``level`` costs the level plus its entry.
        return overhead + sum(
            level + entry if size > MAX_INLINE_BYTES or size > level + entry else size
            for size, entry in zip(sizes, entries)
        )

    level = MAX_INLINE_BYTES
    if total(level) > limit:
        if total(2) > limit:
            raise _DoesNotFit(total(2))
        low, high = 2, MAX_INLINE_BYTES
        while low < high:
            middle = (low + high + 1) // 2
            if total(middle) <= limit:
                low = middle
            else:
                high = middle - 1
        level = low
    cut = 0
    for slot, value, size, entry in zip(slots, values, sizes, entries):
        if size <= MAX_INLINE_BYTES and size <= level + entry:
            continue
        owner, key, holder, name, cut_at_capture = slot
        head = _json_head(value, level)
        if head is _NOTHING:
            head = "" if isinstance(value, str) else {}
        holder[name] = head
        modified = owner.setdefault("modified_fields", {}).setdefault(key, {})
        truncation = _truncation(value, size, cut_at_capture or "truncation" in modified)
        modified.setdefault("truncation", {}).update(truncation)
        cut += 1
    written = _size(record)
    if written > limit:  # pragma: no cover - the entries are counted above
        raise _DoesNotFit(written)
    return cut


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------

def _stop_reason(data: Mapping[str, Any]) -> str:
    for key in _STOP_REASON_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return _STOP_REASONS.get(value.strip().lower(), "")
    return ""


def _recorded_cost(*datas: Mapping[str, Any]) -> tuple[float | None, str]:
    """Return a cost the provider recorded and its ATIF cost_source."""
    for keys, source in ((("cost_usd", "total_cost_usd"), "reported"),
                         (("estimated_cost_usd",), "estimated")):
        for data in datas:
            for key in keys:
                value = usable_number(data.get(key))
                if value is not None:
                    return value, source
    for data in datas:
        parts = [
            usable_number(data.get(key))
            for key in ("input_cost_usd", "prompt_cost_usd", "output_cost_usd",
                        "completion_cost_usd")
        ]
        known = [value for value in parts if value is not None]
        if known:
            return sum(known), "reported"
    return None, ""


def _sidechain_key(data: Mapping[str, Any]) -> str:
    """Return the subagent an event belongs to, or "" for the session's own agent."""
    agent = _usable_id(data.get("agent_id"))
    if agent:
        return agent
    if data.get("is_sidechain") is True:
        explicit = _usable_id(data.get("source_agent_id"))
        if explicit:
            return explicit
        stream = _text(data.get("context_stream"))
        if stream.startswith("sidechain:") and stream[len("sidechain:"):]:
            return stream[len("sidechain:"):]
        return "sidechain"
    return ""


class _Builder:
    def __init__(
        self, events: Sequence[TraceEvent], meta: SessionMeta | None, session_id: str,
    ) -> None:
        self.events = events
        self.meta = meta
        self.summary = ExportSummary()
        self.writer = _Writer(self.summary)
        self.cleaned_ids: dict[str, str] = {}
        root_id = self._id(session_id or _text(getattr(meta, "session_id", "")) or "session")
        self.root = _Trajectory(root_id)
        self.trajectory_ids = {root_id}
        # The next "#N" suffix to try for each base subagent trajectory ID.
        self.next_trajectory_suffix: dict[str, int] = {}
        if meta is not None and _usable_id(meta.parent_session_id):
            self.root.parent_id = meta.parent_session_id
            self.root.parent_reason = SUBAGENT_REASON
            self.root.parent_event_id = _usable_id(meta.parent_event_id)
        self.children: dict[str, _Trajectory] = {}
        # The pairing reads each tool event's data object. An event without
        # one is not exported, so a stand-in keeps it out of the pairing.
        no_data = TraceEvent(EventType.DECISION, 0.0, event_id="", data={})
        correlation = correlate_tool_events(
            [event if isinstance(event.data, dict) else no_data for event in events]
        )
        self.outcome_calls = correlation.outcome_calls
        self.call_actions: dict[int, tuple[_Trajectory, _Step, _Action]] = {}
        self.calls_with_outcome: set[int] = set()
        self.requests: dict[str, int] = {}
        for position, event in enumerate(events):
            if event.event_type == EventType.LLM_REQUEST:
                event_id = event_id_of(event)
                if event_id:
                    self.requests.setdefault(event_id, position)
        # Requests whose response or error the export read.
        self.answered: set[int] = set()
        self.agent_name = _text(getattr(meta, "agent_name", "")).strip() if meta else ""
        self.agent_version = ""

    def _id(self, value: str) -> str:
        """Return an ID as it is written, with lone surrogates replaced.

        IDs are cleaned when they are made, not when their record is written,
        so two IDs that differ only in a lone surrogate are told apart. Each
        ID replaced is counted once.
        """
        if not _LONE_SURROGATE.search(value):
            return value
        cleaned = self.cleaned_ids.get(value)
        if cleaned is None:
            cleaned = self.cleaned_ids[value] = _clean_text(value, self.summary.replaced)
        return cleaned

    # -- trajectories and steps ---------------------------------------------

    def _child_id(self, key: str) -> str:
        """Return a new subagent trajectory ID, with "#N" when another has it.

        SPEC.md asks for a trajectory_id unique within the document, and two
        subagent IDs can be one once cleaned.
        """
        base = f"{self.root.trajectory_id}#{SUBAGENT_REASON}-{self._id(key)}"
        return _unique(base, self.trajectory_ids, self.next_trajectory_suffix)

    def _response_id(self, trajectory: _Trajectory, response_id: str) -> str:
        """Return the response_id written for a response ID the trace recorded.

        Steps are grouped by the recorded ID, so each response keeps one
        written ID. SPEC.md puts events that share a response_id in one step,
        so two responses whose IDs are one once cleaned get "#N" in the order
        they are first seen.
        """
        if not response_id:
            return ""
        name = trajectory.response_names.get(response_id)
        if name is None:
            name = trajectory.response_names[response_id] = _unique(
                self._id(response_id), trajectory.written_responses,
                trajectory.next_response_suffix,
            )
        return name

    def _trajectory(self, event: TraceEvent) -> _Trajectory:
        key = _sidechain_key(event.data)
        if not key:
            return self.root
        child = self.children.get(key)
        if child is None:
            child = _Trajectory(
                self._child_id(key),
                parent_id=self.root.trajectory_id,
                parent_reason=SUBAGENT_REASON,
            )
            self.children[key] = child
        if not child.role:
            child.role = _text(event.data.get("agent_type")).strip()
        return child

    def _open(self, trajectory: _Trajectory, source: str) -> _Step:
        step = _Step(source)
        trajectory.steps.append(step)
        trajectory.current = step if source == "agent" else None
        self.summary.steps[source] += 1
        return step

    def _agent_step(
        self, trajectory: _Trajectory, response_id: str, *,
        text: bool = False, metrics: bool = False, tool: bool = False, new: bool = False,
    ) -> _Step:
        """Return the agent step an event belongs to, opening one when needed.

        Events with one response ID are one step. Otherwise an event joins
        the open step unless the model has seen a tool result since, the
        step stopped for a reason other than tool use, or it already holds
        what the event brings: text, or token counts.
        """
        if response_id and response_id in trajectory.by_response:
            return trajectory.by_response[response_id]
        current = trajectory.current
        if (
            not new and current is not None and not current.observed
            and current.stop_reason in ("", "tools") and current.error is None
            and not (response_id and current.response_ids)
            and (tool or not ((text and current.has_text)
                              or (metrics and current.metrics is not None)))
        ):
            return current
        return self._open(trajectory, "agent")

    def _add_event(self, trajectory: _Trajectory, step: _Step, event: TraceEvent) -> int | None:
        """Add the event's ID and time to the step; return the time."""
        event_id = self._id(event_id_of(event))
        if event_id and event_id not in trajectory.event_ids:
            trajectory.event_ids.add(event_id)
            step.event_ids.append(event_id)
        ms = _event_ms(event)
        step.at(ms)
        return ms

    def _note_time(self, trajectory: _Trajectory, event: TraceEvent) -> None:
        ms = _event_ms(event)
        if ms is None:
            return
        for target in (trajectory, self.root):
            target.first_ms = ms if target.first_ms is None else min(target.first_ms, ms)
            target.last_ms = ms if target.last_ms is None else max(target.last_ms, ms)

    def _note_model(self, trajectory: _Trajectory, model: str) -> None:
        if model and not trajectory.model:
            trajectory.model = model

    # -- events --------------------------------------------------------------

    def session_start(self, event: TraceEvent) -> None:
        data = event.data
        self._note_model(self.root, event_model(data))
        if not self.agent_name:
            self.agent_name = (_text(data.get("engine")) or _text(data.get("provider"))).strip()
        self.agent_version = self.agent_version or _text(data.get("agent_version")).strip()

    def user_prompt(self, trajectory: _Trajectory, event: TraceEvent) -> None:
        data = event.data
        if data.get("is_compaction_summary") is True:
            summary = data.get("context_summary")
            if not (isinstance(summary, str) and summary):
                summary = data.get("prompt")
            if isinstance(summary, str) and summary:
                step = self._open(trajectory, "system")
                step.compaction = {
                    "summary": self.writer.inline(summary, step.modified, "compaction.summary"),
                }
                self._add_event(trajectory, step, event)
                return
        parts = self.writer.parts(data.get("prompt"))
        if not parts:
            self.summary.skipped["user_prompt (no prompt text)"] += 1
            return
        step = self._open(trajectory, "user")
        step.content.extend(parts)
        self._add_event(trajectory, step, event)

    def _metrics(
        self, event: TraceEvent, request: TraceEvent | None, response_id: str,
    ) -> dict[str, Any] | None:
        data = event.data
        request_data: Mapping[str, Any] = {}
        if request is not None and isinstance(request.data, Mapping):
            request_data = request.data
        response, response_in, response_out, response_cache = usage_detail_with_cache(data)
        asked, asked_in, asked_out, asked_cache = usage_detail_with_cache(request_data)
        # The input side from the request when it recorded one, the output
        # from the response when it recorded one, as the OTLP export reads it.
        inputs, has_input, has_cache = (
            (asked, True, asked_cache) if asked_in else (response, response_in, response_cache)
        )
        if response_out:
            output, has_output, output_data = response.output_tokens, True, data
        else:
            output, has_output, output_data = asked.output_tokens, asked_out, request_data
        metrics: dict[str, Any] = {}
        if has_input and _count(inputs.input_tokens) is not None:
            metrics["input_tokens"] = inputs.input_tokens
            if has_cache:
                # Every provider's cache split counts reads. Only some count
                # writes, so a zero write is the normalization's, not recorded.
                if _count(inputs.cache_read_tokens) is not None:
                    metrics["cache_read_tokens"] = inputs.cache_read_tokens
                if (_count(inputs.cache_write_tokens) or 0) > 0:
                    metrics["cache_write_tokens"] = inputs.cache_write_tokens
        if has_output and _count(output) is not None:
            metrics["output_tokens"] = output
            reasoning = min(reasoning_output_tokens(output_data), output)
            if reasoning > 0:
                metrics["reasoning_tokens"] = reasoning
        cost, source = _recorded_cost(data, request_data)
        if cost is not None:
            metrics["cost_usd"] = cost
            metrics["cost_source"] = source
        duration = usable_number(event.duration_ms)
        if duration is None:
            duration = usable_number(data.get("duration_ms"))
        if duration is not None and duration <= _INT64_MAX:
            metrics["duration_ms"] = int(duration) if float(duration).is_integer() else duration
        if not metrics:
            return None
        if response_id:
            metrics["response_id"] = response_id
        return metrics

    def inference(self, trajectory: _Trajectory, event: TraceEvent) -> None:
        """Map an assistant_response or llm_response to its agent step."""
        data = event.data
        request = None
        if event.event_type == EventType.LLM_RESPONSE:
            position = self.requests.get(parent_id_of(event))
            if position is not None:
                request = self.events[position]
                self.answered.add(position)
        text = data.get("text")
        text = text if isinstance(text, str) and text else ""
        reasoning = data.get("reasoning")
        reasoning = reasoning if isinstance(reasoning, str) and reasoning else ""
        response_id = _usable_id(data.get("message_id")) or _usable_id(data.get("response_id"))
        metrics = self._metrics(event, request, self._response_id(trajectory, response_id))
        stop = _stop_reason(data)
        failure = llm_failure(event) if event.event_type == EventType.LLM_RESPONSE else None
        if failure is not None:
            stop = "cancelled" if failure.cancelled else "errored"
        model = event_model(data)
        if not model and request is not None:
            model = event_model(request.data)
        if not (text or reasoning or metrics or stop):
            self.summary.skipped[f"{event.event_type.value} (no text or usage)"] += 1
            return
        step = self._agent_step(
            trajectory, response_id, text=bool(text or reasoning), metrics=metrics is not None,
        )
        if reasoning:
            step.content.append(self.writer.reasoning_part(reasoning))
        if text:
            step.content.append(self.writer.text_part(text))
            step.has_text = True
        if reasoning:
            step.has_text = True
        if metrics is not None:
            step.metrics = metrics
        if stop:
            step.stop_reason = stop
        if failure is not None and not failure.cancelled:
            step.error = self._error_info(step.modified, failure.error_type, data) or None
        if model:
            step.model = step.model or model
            self._note_model(trajectory, model)
        if response_id:
            step.response_ids.add(response_id)
            trajectory.by_response.setdefault(response_id, step)
        self._add_event(trajectory, step, event)

    def failed_request(
        self, trajectory: _Trajectory, event: TraceEvent, request: TraceEvent,
    ) -> None:
        """Map an error linked to a model request to an agent step that errored."""
        failure = llm_failure(event)
        step = self._agent_step(trajectory, "", new=True)
        step.stop_reason = "errored"
        step.error = self._error_info(
            step.modified, failure.error_type if failure is not None else "", event.data,
        ) or None
        model = event_model(request.data)
        if model:
            step.model = model
            self._note_model(trajectory, model)
        self._add_event(trajectory, step, event)

    def _error_info(
        self, modified: dict[str, dict[str, Any]], error_type: str, data: Mapping[str, Any],
    ) -> dict[str, Any]:
        info: dict[str, Any] = {}
        if error_type and error_type != ERROR_TYPE_OTHER:
            info["code"] = error_type
        elif _text(data.get("error_type")).strip():
            info["code"] = _text(data.get("error_type")).strip()
        message = error_text(data.get("error")) or error_text(data.get("message"))
        if message:
            info["message"] = self.writer.inline(message, modified, "error.message")
        return info

    def session_error(self, trajectory: _Trajectory, event: TraceEvent) -> None:
        step = self._open(trajectory, "system")
        step.error = self._error_info(step.modified, "", event.data)
        self._add_event(trajectory, step, event)

    def _action_id(self, trajectory: _Trajectory, event: TraceEvent, position: int) -> str:
        """Return a new action ID: the tool_use_id, else the event ID, else one with "#N".

        The next suffix for each base is kept, so k calls that share one
        event ID cost O(k), not O(k^2).
        """
        # SPEC.md asks for an action_id unique within the trajectory as written.
        event_id = self._id(event_id_of(event))
        for candidate in (self._id(_usable_id(event.data.get("tool_use_id"))), event_id):
            if candidate and candidate not in trajectory.action_ids:
                trajectory.action_ids.add(candidate)
                return candidate
        base = event_id or f"call-{position}"
        suffix = trajectory.next_suffix.get(base, 2)
        # A tool_use_id can already look like "<base>#<N>".
        while f"{base}#{suffix}" in trajectory.action_ids:
            suffix += 1
        trajectory.next_suffix[base] = suffix + 1
        trajectory.action_ids.add(f"{base}#{suffix}")
        return f"{base}#{suffix}"

    def tool_call(self, trajectory: _Trajectory, position: int, event: TraceEvent) -> None:
        data = event.data
        response_id = _usable_id(data.get("message_id"))
        # Named here too, so the response seen first keeps the plain ID.
        self._response_id(trajectory, response_id)
        step = self._agent_step(trajectory, response_id, tool=True)
        name = _text(data.get("tool_name")).strip() or "unknown"
        action = _Action(self._action_id(trajectory, event, position), name)
        arguments, raw = tool_arguments(event)
        if isinstance(data.get("arguments"), Mapping) or arguments:
            action.arguments = dict(arguments)
        elif raw is not None and raw != "":
            # ATIF arguments are an object; a tool's raw text input, such as an
            # apply_patch patch, is kept under "input" as ATIF's Codex adapter does.
            action.arguments = {"input": raw}
        else:
            stored = data.get("arguments")
            command = data.get("command")
            if stored not in (None, "") and not isinstance(stored, str):
                action.arguments = {"input": stored}
            elif isinstance(command, str) and command:
                action.arguments = {"command": command}
        if action.arguments is not None:
            _note(action.modified, "arguments", action.arguments)
        if data.get("input_truncated") is True:
            action.modified.setdefault("arguments", {})["truncation"] = {}
        command = command_text(event)
        if name.lower() in SHELL_TOOLS and command:
            action.shell = {"command": command}
            cwd = _text(data.get("cwd")).strip()
            if cwd:
                action.shell = {"cwd": cwd, "command": command}
        server = _text(data.get("mcp_server_name")).strip()
        if server:
            action.mcp = {"server_name": server, "tool_name": name}
            action.executor = "external"
        event_id = self._id(event_id_of(event))
        if event_id:
            action.event_ids.append(event_id)
        ms = self._add_event(trajectory, step, event)
        action.start = ms
        step.actions.append(action)
        step.content.append({"type": "action", "action_id": action.action_id})
        if response_id:
            step.response_ids.add(response_id)
            trajectory.by_response.setdefault(response_id, step)
        self._note_model(trajectory, event_model(data))
        self.call_actions[position] = (trajectory, step, action)
        self.summary.actions += 1

    def tool_outcome(self, position: int, event: TraceEvent) -> None:
        call = self.outcome_calls.get(position)
        record = self.call_actions.get(call) if call is not None else None
        if record is not None and call not in self.calls_with_outcome:
            self.calls_with_outcome.add(call)
            self.summary.results_on_calls += 1
            trajectory, step, action = record
        else:
            # A result with no call to pair with, or a second one for a call.
            trajectory = self._trajectory(event)
            step = trajectory.current or self._open(trajectory, "agent")
            name = _text(event.data.get("tool_name")).strip()
            if not name and call is not None:
                name = _text(self.events[call].data.get("tool_name")).strip()
            action = _Action(self._action_id(trajectory, event, position), name or "unknown")
            step.actions.append(action)
            step.content.append({"type": "action", "action_id": action.action_id})
            self.summary.actions += 1
            self.summary.unpaired_outcomes += 1
        self._merge_outcome(trajectory, step, action, event)

    def _merge_outcome(
        self, trajectory: _Trajectory, step: _Step, action: _Action, event: TraceEvent,
    ) -> None:
        data = event.data
        result = data.get("result")
        if result is None:
            # The MCP proxy keeps a result's text as content_preview.
            result = data.get("content_preview")
        action.output.extend(self.writer.parts(result))
        exit_code = recorded_exit_code(data.get("exit_code"))
        if exit_code is not None and not _INT32_MIN <= exit_code <= _INT32_MAX:
            exit_code = None
        if _failed(event) or (exit_code is not None and exit_code != 0):
            action.errored = True
        if _failed(event):
            info = self._error_info(action.modified, "", data)
            if info:
                action.error = info
        if exit_code is not None and action.shell is not None:
            action.shell["exit_code"] = exit_code
        if data.get("output_truncated") is True:
            action.modified.setdefault("output", {})["truncation"] = {}
        event_id = self._id(event_id_of(event))
        if event_id and event_id not in action.event_ids:
            action.event_ids.append(event_id)
        ms = _event_ms(event)
        if ms is not None:
            action.end = ms if action.end is None else max(action.end, ms)
            step.at(ms)
        if step is trajectory.current:
            step.observed = True

    def build(self) -> None:
        for position, event in enumerate(self.events):
            kind = event.event_type
            if not isinstance(event.data, dict):
                self.summary.skipped[f"{kind.value} (no data object)"] += 1
                continue
            trajectory = self._trajectory(event)
            self._note_time(trajectory, event)
            if kind == EventType.SESSION_START:
                self.session_start(event)
            elif kind == EventType.SESSION_END:
                continue
            elif kind == EventType.USER_PROMPT:
                self.user_prompt(trajectory, event)
            elif kind in (EventType.ASSISTANT_RESPONSE, EventType.LLM_RESPONSE):
                self.inference(trajectory, event)
            elif kind == EventType.TOOL_CALL:
                self.tool_call(trajectory, position, event)
            elif kind == EventType.TOOL_RESULT:
                self.tool_outcome(position, event)
            elif kind == EventType.ERROR:
                # A tool's error pairs with its call or names the tool or call,
                # as the other exports read it. An error linked to a model
                # request ends that request. Any other error is the session's.
                request = self.requests.get(parent_id_of(event))
                if (
                    position in self.outcome_calls
                    or _text(event.data.get("tool_use_id"))
                    or _text(event.data.get("tool_name"))
                ):
                    self.tool_outcome(position, event)
                elif request is not None:
                    self.answered.add(request)
                    self.failed_request(trajectory, event, self.events[request])
                else:
                    self.session_error(trajectory, event)
            elif kind != EventType.LLM_REQUEST:
                self.summary.skipped[kind.value] += 1
        # A request's model and token counts go on its response's step.
        unanswered = sum(
            1 for position, event in enumerate(self.events)
            if event.event_type == EventType.LLM_REQUEST and isinstance(event.data, dict)
            and position not in self.answered
        )
        if unanswered:
            self.summary.skipped["llm_request (no linked response)"] += unanswered

    # -- serialization -------------------------------------------------------

    def _action_json(self, action: _Action) -> dict[str, Any]:
        out: dict[str, Any] = {"action_id": action.action_id}
        if action.event_ids:
            out["event_ids"] = action.event_ids
        out["type"] = "tool"
        if action.executor:
            out["executor"] = action.executor
        if action.errored:
            out["errored"] = True
        if action.error:
            out["error"] = action.error
        out["name"] = action.name
        if action.arguments is not None:
            out["arguments"] = action.arguments
        if action.output:
            out["output"] = action.output
        canonical: dict[str, Any] = {}
        if action.shell is not None:
            canonical = {"type": "shell_command", "shell_command": action.shell}
        elif action.mcp is not None:
            canonical = {"type": "mcp_tool"}
        if action.mcp is not None:
            canonical["mcp"] = action.mcp
        if canonical:
            out["canonical"] = canonical
        if action.start is not None:
            out["start_time"] = _iso(action.start)
        if action.end is not None:
            out["end_time"] = _iso(action.end)
        if action.modified:
            out["modified_fields"] = action.modified
        return out

    def _step_json(self, step: _Step, step_id: int, trajectory: _Trajectory) -> dict[str, Any]:
        out: dict[str, Any] = {"step_id": step_id}
        if step.event_ids:
            out["event_ids"] = step.event_ids
        out["source"] = step.source
        end = step.end
        for action in step.actions:
            if action.end is not None and end is not None:
                end = max(end, action.end)
        if step.start is not None:
            out["start_time"] = _iso(step.start)
        if end is not None:
            out["end_time"] = _iso(end)
        if step.model and step.model != trajectory.model:
            out["model"] = {"name": step.model}
        if step.compaction is not None:
            out["compaction"] = step.compaction
        if step.content:
            out["content"] = step.content
        if step.actions:
            out["actions"] = [self._action_json(action) for action in step.actions]
        if step.error is not None:
            out["error"] = step.error
        if step.stop_reason:
            out["stop_reason"] = step.stop_reason
        if step.metrics is not None:
            out["metrics"] = step.metrics
        if step.modified:
            out["modified_fields"] = step.modified
        return out

    def _status(self) -> tuple[str, dict[str, Any] | None]:
        """Return the root trajectory's status and error from the final session_end."""
        recorded = recorded_session_status(self.events)
        if recorded == "not_recorded":
            return "", None
        end = final_session_end(self.events)
        data = end.data if end is not None and isinstance(end.data, Mapping) else {}
        explicit = _text(data.get("status")) or _text(data.get("session_status"))
        if explicit.strip().lower() in _CANCELLED_STATUSES:
            return "cancelled", None
        if recorded == "completed":
            return "completed", None
        error: dict[str, Any] = {"code": recorded}
        reason = " ".join(
            value for key in SESSION_END_REASON_KEYS if (value := _text(data.get(key)).strip())
        )
        if reason:
            error["message"] = reason
        return "failed", error


def _llm_calls(step: dict[str, Any]) -> int:
    """The LLM calls a step counts in ATIF's rollup (SPEC FinalMetrics.total_llm_calls)."""
    if "metrics" in step:
        return 1
    if step["source"] == "agent":
        content = step.get("content", [])
        if any(part.get("type") != "action" for part in content) or "stop_reason" in step:
            return 1
    return 0


def _ms_of(text: str) -> int:
    moment = datetime.strptime(text[:-1], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=timezone.utc)
    return round(moment.timestamp() * 1000)


def final_metrics(
    steps: Sequence[Mapping[str, Any]], start_time: str | None, end_time: str | None,
) -> dict[str, Any] | None:
    """Roll the steps up into ATIF FinalMetrics, as ATIF's hydration derives them.

    Returns None when no step has metrics. Token totals sum the steps that
    recorded each count; ``total_cost_usd`` is written only when every step
    that made an LLM call recorded a cost.
    """
    recorded = [step["metrics"] for step in steps if "metrics" in step]
    if not recorded:
        return None
    unmetered = any("metrics" not in step and _llm_calls(step) for step in steps)
    out: dict[str, Any] = {
        "total_steps": len(steps),
        "total_llm_calls": sum(_llm_calls(step) for step in steps),
    }
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                "reasoning_tokens"):
        values = [metrics[key] for metrics in recorded if key in metrics]
        if values and sum(values) <= _INT64_MAX:
            out[f"total_{key}"] = sum(values)
    costs = [metrics["cost_usd"] for metrics in recorded if "cost_usd" in metrics]
    if not unmetered and len(costs) == len(recorded):
        total = 0.0
        for cost in costs:
            total += cost
        out["total_cost_usd"] = total
        sources = {metrics.get("cost_source") for metrics in recorded}
        if len(sources) == 1 and None not in sources:
            out["cost_source"] = sources.pop()
    if start_time and end_time:
        duration = _ms_of(end_time) - _ms_of(start_time)
        if duration >= 0:
            out["total_duration_ms"] = duration
    return out


def _trajectory_times(steps: Sequence[Mapping[str, Any]]) -> tuple[str | None, str | None]:
    """Return the earliest step start and the latest step or action time."""
    starts = [_ms_of(step["start_time"]) for step in steps if "start_time" in step]
    ends: list[int] = []
    for step in steps:
        for key in ("start_time", "end_time"):
            if key in step:
                ends.append(_ms_of(step[key]))
        for action in step.get("actions", []):
            for key in ("start_time", "end_time"):
                if key in action:
                    ends.append(_ms_of(action[key]))
    return (
        _iso(min(starts)) if starts else None,
        _iso(max(ends)) if ends else None,
    )


def _without_nulls(value: Any) -> Any:
    """Return *value*, a recorded setup's fields, without the null ones."""
    if isinstance(value, Mapping):
        return {key: _without_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_without_nulls(item) for item in value if item is not None]
    return value


def session_to_atif(
    events: Sequence[TraceEvent],
    meta: SessionMeta | None = None,
    *,
    session_id: str = "",
    anonymized: bool = False,
) -> tuple[bytes, ExportSummary]:
    """Return the session as an ATIF v2.0 trajectories document, and what was written.

    The root trajectory's ``trajectory_id`` is the agent-strace session ID.
    Each record carries the agent's own session ID as ``session_id`` when the
    agent supplied one.

    Every event's timestamp must be usable, as ``export`` checks with
    :func:`~agent_trace.event_data.require_usable_timestamps` first: the
    tool pairing compares them. An event whose data is not an object is
    skipped and counted.

    Raises :class:`RecordTooLarge` when a record would be over
    MAX_RECORD_BYTES even with every value cut. IDs, names, codes, paths and
    times are never cut, so this is a step with tens of thousands of
    actions, or any record that holds a name, ID or path of many megabytes.
    A step is not split, as SPEC.md puts events that share a ``response_id``
    in one step.
    """
    builder = _Builder(events, meta, session_id)
    builder.build()
    summary = builder.summary
    conversation = _usable_id(getattr(meta, "conversation_id", "")) if meta else ""

    def envelope(record_type: str, trajectory_id: str, key: str, body: Any) -> dict[str, Any]:
        record: dict[str, Any] = {"type": record_type}
        if conversation:
            record["session_id"] = conversation
        record["trajectory_id"] = trajectory_id
        record[key] = body
        return record

    agent_name = builder.agent_name or "unknown"
    agent_version = builder.agent_version
    attribution: Mapping[str, Any] = {}
    if meta is not None and isinstance(meta.attribution, dict):
        attribution = meta.attribution
    if not agent_version:
        agent_version = session_agent_version(events, meta)
    status, status_error = builder._status()
    summary.status = status
    reported_cost = None
    end = final_session_end(events)
    if end is not None and isinstance(end.data, Mapping):
        # Only a cost the agent reported; agent-strace's estimates are not evidence.
        reported_cost = usable_number(end.data.get("reported_cost_usd"))

    bodies: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    trajectories = [builder.root] + [
        child for child in builder.children.values() if child.steps
    ]
    for trajectory in trajectories:
        is_root = trajectory is builder.root
        steps = [
            builder._step_json(step, index, trajectory)
            for index, step in enumerate(trajectory.steps, start=1)
        ]
        body: dict[str, Any] = {}
        if trajectory.parent_id:
            body["parent_trajectory_id"] = trajectory.parent_id
            body["parent_reason"] = trajectory.parent_reason
            if trajectory.parent_event_id:
                body["parent_event_id"] = trajectory.parent_event_id
        if is_root and status:
            body["status"] = status
            if status_error:
                body["error"] = status_error
        start_time, end_time = _trajectory_times(steps)
        if not steps and trajectory.first_ms is not None and trajectory.last_ms is not None:
            start_time, end_time = _iso(trajectory.first_ms), _iso(trajectory.last_ms)
        if start_time:
            body["start_time"] = start_time
        if end_time:
            body["end_time"] = end_time
        agent: dict[str, Any] = {"name": agent_name}
        if agent_version:
            agent["version"] = agent_version
        if trajectory.role:
            agent["role"] = trajectory.role
        if trajectory.model:
            agent["model"] = {"name": trajectory.model}
        body["agent"] = agent
        if is_root:
            environment: dict[str, Any] = {}
            cwd = session_cwd(events) or _text(attribution.get("working_dir")).strip()
            if cwd:
                environment["cwd"] = cwd
            vcs: dict[str, Any] = {}
            for source_key, target_key in (("git_repo", "repo_uri"), ("git_branch", "branch"),
                                           ("git_commit", "commit")):
                value = _text(attribution.get(source_key)).strip()
                if value:
                    vcs[target_key] = value
            if vcs:
                environment["vcs"] = {"system": "git", **vcs}
            if environment:
                body["environments"] = [environment]
        body["step_count"] = len(steps)
        if steps:
            body["first_step_id"] = 1
        metrics = final_metrics(steps, start_time, end_time)
        if is_root and reported_cost is not None:
            metrics = dict(metrics or {})
            metrics["total_cost_usd"] = reported_cost
            metrics["cost_source"] = "reported"
        if metrics is not None:
            body["final_metrics"] = metrics
        if is_root:
            extension: dict[str, Any] = {}
            redacted = (meta is not None and meta.redacted is True) or any(
                event.redacted is True for event in events
            )
            if redacted:
                extension["redacted"] = True
            tickets = getattr(meta, "tickets", None) if meta is not None else None
            if isinstance(tickets, list) and tickets:
                extension["tickets"] = tickets
            # ATIF treats a null and a missing field alike, and leaves it out.
            extension.update(_without_nulls(export_setup(events)))
            if extension:
                body["extensions"] = {EXTENSION_NAMESPACE: extension}
        bodies.append((
            envelope("trajectory", trajectory.trajectory_id, "trajectory", body),
            [envelope("step", trajectory.trajectory_id, "step", step) for step in steps],
        ))
        summary.trajectories += 1
        if not is_root:
            summary.subagents += 1

    manifest = []
    for record, _ in bodies:
        trajectory = record["trajectory"]
        preview: dict[str, Any] = {
            key: trajectory[key]
            for key in ("parent_trajectory_id", "parent_reason", "parent_event_id", "status",
                        "step_count", "first_step_id", "start_time", "end_time",
                        "final_metrics")
            if key in trajectory
        }
        agent = {
            key: trajectory["agent"][key]
            for key in ("name", "role", "model") if key in trajectory["agent"]
        }
        manifest.append({
            key: value for key, value in record.items() if key != "trajectory"
        } | {"trajectory": {"agent": agent, **preview}})
    document_extension: dict[str, Any] = {"exporter_version": __version__}
    if anonymized:
        document_extension["anonymized"] = True
    header = {
        "type": "meta",
        "meta": {
            "schema_version": SCHEMA_VERSION,
            "document_type": DOCUMENT_TYPE,
            "manifest": {"trajectories": manifest},
            "extensions": {EXTENSION_NAMESPACE: document_extension},
        },
    }
    records = [header]
    for record, steps in bodies:
        records.append(record)
        records.extend(steps)
    # Keyed by the cleaned ID, as each record is looked up after _clean.
    labels = {
        _clean_text(record["trajectory_id"], Counter()):
            "the session's trajectory" if index == 0 else f"subagent trajectory {index}"
        for index, (record, _) in enumerate(bodies)
    }
    lines = []
    for record in records:
        clean = _clean(record, summary.replaced)
        # Each record is cut to fit after cleaning, so the sizes are those written.
        kind = clean["type"]
        slots: list[_Slot] = []
        if kind == "step":
            slots = _step_slots(clean["step"])
        elif kind == "trajectory":
            body = clean["trajectory"]
            error = body.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                slots = [(body, "error.message", error, "message", False)]
        try:
            summary.cut += _fit(clean, slots, MAX_RECORD_BYTES)
        except _DoesNotFit as exc:
            if kind == "step":
                step = clean["step"]
                count = len(step.get("actions", []))
                what = f"step {step['step_id']} of {labels[clean['trajectory_id']]}"
                if count:
                    what += f", with {count} {'action' if count == 1 else 'actions'},"
            elif kind == "trajectory":
                what = f"the trajectory record of {labels[clean['trajectory_id']]}"
            else:
                what = "the meta record"
            limit = f"over the {_mib(MAX_RECORD_BYTES)} limit for one line"
            if slots:
                why = f"would be {_mib_up(exc.size)} even with every value cut, {limit}"
            else:
                # Nothing in the record is cut: one long value, or many short ones.
                why = (f"would be {_mib_up(exc.size)}, {limit}, because of IDs, names, codes, "
                       "paths and times in it, which the export does not cut")
            raise RecordTooLarge(f"session cannot be written as ATIF: {what} {why}") from None
        lines.append(
            json.dumps(clean, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
        )
    return "".join(lines).encode("utf-8"), summary


def _mib(size: int) -> str:
    return f"{size // (1024 * 1024)} MiB" if size % (1024 * 1024) == 0 else f"{size} bytes"


def _mib_up(size: int) -> str:
    """Return ``size`` in MiB to one decimal, rounded up, so a size over a
    limit never reads as the limit."""
    return f"{math.ceil(size * 10 / (1024 * 1024)) / 10:.1f} MiB"


def summary_lines(summary: ExportSummary) -> str:
    """Return the lines ``export`` prints to stderr after writing the document."""
    noun = "trajectory" if summary.trajectories == 1 else "trajectories"
    lines = f"  {summary.trajectories} {noun}"
    if summary.subagents:
        lines += f" ({summary.subagents} for subagents)"
    total = summary.total_steps
    lines += f", {total} {'step' if total == 1 else 'steps'}"
    if summary.steps:
        parts = sorted(summary.steps.items(), key=lambda item: (-item[1], item[0]))
        lines += " (" + ", ".join(f"{name} {count}" for name, count in parts) + ")"
    lines += (
        f", {summary.actions} {'action' if summary.actions == 1 else 'actions'}"
        f" ({summary.results_on_calls} with their result or error)\n"
    )
    if summary.unpaired_outcomes:
        lines += (
            f"  {summary.unpaired_outcomes} tool results or errors had no call to pair with; "
            "each is an action without arguments\n"
        )
    if summary.status:
        lines += f"  Status: {summary.status}\n"
    else:
        lines += (
            "  Status: not recorded (no final session_end), so ATIF derives it from the last step\n"
        )
    if summary.cut:
        lines += (
            f"  Cut to a preview: {summary.cut} {'value' if summary.cut == 1 else 'values'}"
            f" over {_mib(MAX_INLINE_BYTES)}, or in a step over {_mib(MAX_RECORD_BYTES)}\n"
        )
    if summary.replaced:
        parts = sorted(summary.replaced.items())
        lines += "  Replaced: " + ", ".join(f"{name} {count}" for name, count in parts) + "\n"
    if summary.skipped:
        counts = sorted(summary.skipped.items(), key=lambda item: (-item[1], item[0]))
        lines += "  Not exported: " + ", ".join(f"{name} {count}" for name, count in counts) + "\n"
    return lines


__all__ = [
    "DOCUMENT_TYPE",
    "EXTENSION_NAMESPACE",
    "ExportSummary",
    "MAX_INLINE_BYTES",
    "MAX_RECORD_BYTES",
    "RecordTooLarge",
    "SCHEMA_VERSION",
    "final_metrics",
    "session_to_atif",
    "summary_lines",
]
