"""Write an agent-strace session as one row of NVIDIA AutoFA's trajectory JSONL.

Experimental. ``agent-strace export --format autofa`` writes the session as
one JSON object on one line: the standalone trajectory JSONL that AutoFA's
generic file loader reads for failure discovery (AutoFA ``docs/datasets.md``,
"Compatibility inputs for failure discovery"). Append one line per session to
build a dataset, then give the file to ``autofa new --input``.

The row uses AutoFA's names:

- ``model_id``, ``benchmark``, ``problem_id`` and ``run_idx`` identify the
  rollout. ``problem_id`` is the agent-strace session ID and ``run_idx`` is 0.
  AutoFA's JSONL loader takes the model and benchmark from an
  ``eval_metadata.json`` next to the file, so the row's own values are for
  readers that read them per row.
- ``is_correct`` and ``reward`` hold the label: ``pass`` is ``true`` and 1.0,
  ``fail`` is ``false`` and 0.0. Without a label both are left out and AutoFA
  treats the outcome as unknown.
- ``question`` is the first user prompt.
- ``agent`` has the agent's name and version, and ``config_inventory`` the
  setup the session started with, as names and digests, when hooks recorded it.
- ``steps`` is the trajectory, in trace order: ``user`` and ``agent``
  messages, an ``agent`` step per tool call with the call's result or error
  as its ``observation``, and an ``environment`` step per error that is not a
  tool's.

Nothing is invented. A step says ``is_error`` only when the trace recorded a
failure, and carries ``exit_code`` only when one was recorded. No step says a
call succeeded. Events with no trajectory form, such as session boundaries and
token usage, are counted, not written. Text is written as stored, after
agent-strace's redaction.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .correlation import correlate_tool_events
from .fileutil import write_atomic
from .models import EventType, SessionMeta, TraceEvent
from .pairing import event_model
from .recorded_setup import export_setup, session_agent_version

SCHEMA_VERSION = "agent-strace-autofa/0"
BENCHMARK = "agent-strace"
LABELS = ("pass", "fail")
LABEL_SOURCES = ("review",)
# The side file --label-from review writes when no --output names one. It sits
# in the current directory then, and updates one entry per problem_id.
CHECKS_FILENAME = "autofa-checks.json"
# A str never holds a valid surrogate pair as two code points, so any
# surrogate code point is a lone one, which UTF-8 cannot encode.
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
# Deeper values are replaced, so json.dumps never hits the recursion limit.
_MAX_DEPTH = 200


@dataclass
class ExportSummary:
    """What :func:`session_to_autofa` wrote and left out."""

    steps: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)
    replaced: Counter[str] = field(default_factory=Counter)
    results_on_calls: int = 0
    label: str | None = None
    label_from: str | None = None
    label_reason: str = ""
    checks_file: str = ""

    @property
    def total_steps(self) -> int:
        return sum(self.steps.values())


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _failed(event: TraceEvent) -> bool:
    data = event.data
    return (
        event.event_type == EventType.ERROR
        or data.get("is_error") is True
        or data.get("success") is False
    )


def _sidechain_agent(data: Mapping[str, Any]) -> str:
    if data.get("is_sidechain") is True or _text(data.get("agent_id")):
        return _text(data.get("agent_id")) or _text(data.get("source_agent_id"))
    return ""


class _Builder:
    def __init__(self, events: Sequence[TraceEvent], meta: SessionMeta | None) -> None:
        self.events = events
        self.meta = meta
        self.summary = ExportSummary()
        self.steps: list[dict[str, Any]] = []
        self.call_steps: dict[int, dict[str, Any]] = {}
        self.calls_with_outcome: set[int] = set()
        self.outcome_calls = correlate_tool_events(events).outcome_calls
        self.question = ""
        self.model = ""
        self.agent_name = _text(getattr(meta, "agent_name", "")) if meta else ""
        self.agent_version = ""

    def _step(self, kind: str, event: TraceEvent, step: dict[str, Any]) -> dict[str, Any]:
        agent = _sidechain_agent(event.data)
        if agent:
            step["agent_id"] = agent
        self.steps.append(step)
        self.summary.steps[kind] += 1
        return step

    def _note_model(self, data: Mapping[str, Any]) -> str:
        model = event_model(data)
        if model and not self.model:
            self.model = model
        return model

    def session_start(self, event: TraceEvent) -> None:
        data = event.data
        self._note_model(data)
        if not self.agent_name:
            self.agent_name = _text(data.get("engine")) or _text(data.get("provider"))
        self.agent_version = self.agent_version or _text(data.get("agent_version"))
        self.summary.skipped["session_start"] += 1

    def user_prompt(self, event: TraceEvent) -> None:
        prompt = event.data.get("prompt")
        if isinstance(prompt, (Mapping, list)) and prompt:
            # Some imports keep a prompt's content blocks; keep them as JSON text.
            prompt = json.dumps(prompt, ensure_ascii=False, default=str)
        if not isinstance(prompt, str) or not prompt:
            self.summary.skipped["user_prompt (no prompt text)"] += 1
            return
        if not self.question:
            self.question = prompt
        self._step("user message", event, {"source": "user", "message": prompt})

    def assistant(self, event: TraceEvent) -> None:
        data = event.data
        text = data.get("text")
        reasoning = data.get("reasoning")
        if not (isinstance(text, str) and text) and not (isinstance(reasoning, str) and reasoning):
            self.summary.skipped["assistant_response (no text)"] += 1
            return
        step: dict[str, Any] = {"source": "agent"}
        if isinstance(text, str) and text:
            step["message"] = text
        if isinstance(reasoning, str) and reasoning:
            step["reasoning_content"] = reasoning
        model = self._note_model(data)
        if model:
            step["model_name"] = model
        self._step("agent message", event, step)

    def tool_call(self, position: int, event: TraceEvent) -> None:
        data = event.data
        arguments = data.get("arguments")
        if arguments is None or arguments == "":
            command = data.get("command")
            arguments = {"command": command} if isinstance(command, str) and command else {}
        call: dict[str, Any] = {
            "name": _text(data.get("tool_name")) or "unknown",
            "arguments": arguments,
        }
        call_id = _text(data.get("tool_use_id"))
        if call_id:
            call["id"] = call_id
        step: dict[str, Any] = {"source": "agent", "tool_calls": [call]}
        model = self._note_model(data)
        if model:
            step["model_name"] = model
        if data.get("input_truncated") is True:
            step["input_truncated"] = True
        self.call_steps[position] = self._step("tool call", event, step)

    def _outcome_fields(self, event: TraceEvent) -> dict[str, Any]:
        data = event.data
        result = data.get("result")
        if result is None:
            # The MCP proxy keeps a result's text as content_preview.
            result = data.get("content_preview")
        fields: dict[str, Any] = {}
        observation = result
        if _failed(event):
            fields["is_error"] = True
            for key in ("error", "message"):
                value = data.get(key)
                if value not in (None, ""):
                    observation = value
                    break
        if observation not in (None, ""):
            fields["observation"] = observation
        exit_code = data.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            fields["exit_code"] = exit_code
        if data.get("output_truncated") is True:
            fields["output_truncated"] = True
        return fields

    def tool_outcome(self, position: int, event: TraceEvent) -> None:
        fields = self._outcome_fields(event)
        call = self.outcome_calls.get(position)
        step = self.call_steps.get(call) if call is not None else None
        if step is not None and call not in self.calls_with_outcome:
            step.update(fields)
            self.calls_with_outcome.add(call)
            self.summary.results_on_calls += 1
            return
        tool = _text(event.data.get("tool_name"))
        if not tool and call is not None:
            tool = _text(self.events[call].data.get("tool_name"))
        own: dict[str, Any] = {"source": "tool"}
        if tool:
            own["tool_name"] = tool
        own.update(fields)
        self._step("tool result (no call)", event, own)

    def session_error(self, event: TraceEvent) -> None:
        data = event.data
        step: dict[str, Any] = {"source": "environment", "is_error": True}
        for key in ("error", "message"):
            value = data.get(key)
            if value not in (None, ""):
                step["observation"] = value
                break
        error_type = _text(data.get("error_type"))
        if error_type:
            step["error_type"] = error_type
        self._step("session error", event, step)

    def build(self) -> None:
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
            elif kind == EventType.TOOL_CALL:
                self.tool_call(position, event)
            elif kind == EventType.TOOL_RESULT:
                self.tool_outcome(position, event)
            elif kind == EventType.ERROR:
                # A tool's error pairs with its call or names the tool or call,
                # as aw-session reads it; any other error, such as a failed model
                # request, is the session's.
                if (
                    position in self.outcome_calls
                    or _text(event.data.get("tool_use_id"))
                    or _text(event.data.get("tool_name"))
                ):
                    self.tool_outcome(position, event)
                else:
                    self.session_error(event)
            else:
                if kind in (EventType.LLM_RESPONSE, EventType.LLM_REQUEST):
                    self._note_model(event.data)
                self.summary.skipped[kind.value] += 1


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


def session_to_autofa(
    events: Sequence[TraceEvent],
    meta: SessionMeta | None = None,
    *,
    session_id: str = "",
    label: str | None = None,
) -> tuple[bytes, ExportSummary]:
    """Return the session as one AutoFA trajectory JSONL line, and what was written.

    ``label`` is ``"pass"``, ``"fail"`` or None for an unknown outcome.
    """
    if label is not None and label not in LABELS:
        raise ValueError(f"label must be pass or fail, got {label!r}")
    builder = _Builder(events, meta)
    builder.build()
    summary = builder.summary
    summary.label = label
    agent: dict[str, Any] = {"name": builder.agent_name or "unknown"}
    version = builder.agent_version or session_agent_version(events, meta)
    if version:
        agent["version"] = version
    row: dict[str, Any] = {
        "model_id": builder.model or "unknown",
        "benchmark": BENCHMARK,
        "problem_id": session_id or _text(getattr(meta, "session_id", "")) or "session",
        "run_idx": 0,
    }
    if label is not None:
        row["is_correct"] = label == "pass"
        row["reward"] = 1.0 if label == "pass" else 0.0
    row.update({
        "question": builder.question,
        "schema_version": SCHEMA_VERSION,
        "agent": agent,
        **export_setup(events),
        "steps": builder.steps,
    })
    row = _clean(row, summary.replaced)
    line = json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return line.encode("utf-8") + b"\n", summary


def integrity_facts(
    events: Sequence[TraceEvent], meta: SessionMeta | None = None,
) -> dict[str, Any]:
    """Return the session's integrity facts that withhold a ``pass`` label.

    The checks that produce them are not built yet (a retry that weakened the
    tests, and whether a pass can be trusted). This is the one function to
    extend; any fact it returns stops :func:`review_checks` from labelling the
    row ``pass`` and is recorded in the row's checks.
    """
    return {}


def review_checks(
    findings: Sequence[Any], integrity: Mapping[str, Any] | None = None,
) -> tuple[str | None, dict[str, Any]]:
    """Map review findings to an AutoFA label and the row's ``checks`` record.

    Validation ``present`` at ``medium`` or ``high`` confidence is ``pass`` when
    no integrity fact is present; ``missing`` or ``partial`` is ``fail``; an
    ``inconclusive`` finding, or a ``present`` one at ``low`` confidence, gives
    no label and records the reason. ``findings`` are the ``review`` findings
    (objects with name, status, confidence and detail).
    """
    facts = dict(integrity or {})
    entries: list[dict[str, Any]] = []
    validation = None
    for finding in findings:
        entries.append({
            "name": finding.name,
            "status": finding.status,
            "confidence": finding.confidence,
        })
        if finding.name == "validation":
            validation = finding
    label: str | None = None
    reason = ""
    if validation is None:
        reason = "review returned no Validation finding"
    elif validation.status in ("missing", "partial"):
        label = "fail"
    elif validation.status == "present":
        if validation.confidence in ("medium", "high"):
            if facts:
                reason = "integrity facts withheld pass: " + ", ".join(sorted(facts))
            else:
                label = "pass"
        else:
            reason = f"Validation present at {validation.confidence} confidence"
    else:
        reason = validation.detail or f"Validation {validation.status}"
    checks: dict[str, Any] = {
        "label": label,
        "findings": entries,
        "integrity": facts,
    }
    if label is None:
        checks["reason"] = reason
    return label, checks


def checks_path_for(output_path: str) -> str:
    """Return the side file path for checks: next to --output, else the cwd."""
    if not output_path:
        return CHECKS_FILENAME
    return str(Path(output_path).with_suffix(".checks.json"))


def read_checks(path: str | Path) -> dict[str, Any]:
    """Return the checks side file keyed by ``problem_id``, or ``{}`` if absent.

    Raises ``ValueError`` when the file is not valid JSON or not a JSON object,
    and ``OSError`` when it cannot be read.
    """
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        loaded = json.loads(raw)
    except ValueError as exc:
        raise ValueError("existing checks file is not valid JSON") from exc
    if not isinstance(loaded, dict):
        raise ValueError("existing checks file must be a JSON object keyed by problem_id")
    return loaded


def write_checks(
    path: str | Path,
    problem_id: str,
    checks: Mapping[str, Any],
    *,
    existing: Mapping[str, Any] | None = None,
) -> None:
    """Merge one session's checks into the side file, keyed by ``problem_id``.

    *existing* is the mapping :func:`read_checks` returned; the file is read
    here when it is omitted. The file is replaced atomically, so a failed write
    leaves the earlier entries in place. A new file gets mode 0600, and a
    symlinked path is refused.
    """
    merged: dict[str, Any] = dict(existing if existing is not None else read_checks(path))
    merged[problem_id] = dict(checks)
    write_atomic(
        path,
        json.dumps(merged, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True) + "\n",
    )


def summary_lines(summary: ExportSummary) -> str:
    """Return the lines ``export`` prints to stderr after writing the row."""
    total = summary.total_steps
    noun = "step" if total == 1 else "steps"
    if summary.label is not None:
        label = summary.label + (f" (from {summary.label_from})" if summary.label_from else "")
    elif summary.label_from:
        label = f"none (from {summary.label_from}: {summary.label_reason or 'no label'})"
    else:
        label = "none (outcome unknown to AutoFA)"
    lines = f"  1 row, {total} {noun}, label: {label}\n"
    if summary.steps:
        parts = sorted(summary.steps.items(), key=lambda item: (-item[1], item[0]))
        shown = []
        for name, count in parts:
            text = f"{name} {count}"
            if name == "tool call":
                text += f" ({summary.results_on_calls} with their result or error)"
            shown.append(text)
        lines += "  Steps: " + ", ".join(shown) + "\n"
    if summary.label is None and not summary.label_from:
        lines += (
            "  Pass --label pass or --label fail to set is_correct; discovery needs "
            "failed rows\n"
        )
    if summary.checks_file:
        lines += f"  Checks: {summary.checks_file} (keyed by problem_id)\n"
    if summary.replaced:
        parts = sorted(summary.replaced.items())
        lines += "  Replaced: " + ", ".join(f"{name} {count}" for name, count in parts) + "\n"
    if summary.skipped:
        counts = sorted(summary.skipped.items(), key=lambda item: (-item[1], item[0]))
        lines += "  Not exported: " + ", ".join(f"{name} {count}" for name, count in counts) + "\n"
    return lines


__all__ = [
    "BENCHMARK",
    "CHECKS_FILENAME",
    "ExportSummary",
    "LABEL_SOURCES",
    "LABELS",
    "SCHEMA_VERSION",
    "checks_path_for",
    "integrity_facts",
    "read_checks",
    "review_checks",
    "session_to_autofa",
    "summary_lines",
    "write_checks",
]
