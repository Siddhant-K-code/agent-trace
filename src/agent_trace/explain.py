"""Session explanation: group events into logical phases and detect retries.

Groups a flat event stream into human-readable phases based on user prompt
boundaries, tool call intent, and retry patterns.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import TextIO

from .event_data import (
    object_field,
    require_object_event_data,
    require_usable_timestamps,
    str_field,
)
from .inert import inert
from .mcp_feedback import stated_intent
from .models import EventType, TraceEvent, usable_number
from .review_hint import maybe_print_review_hint
from .stated_purpose import display_text, is_intent_marker, session_goal, stated_purpose
from .store import TraceStore
from .subagent import describe_subagent, in_session_subagents
from .working_tree import UnrecordedChange, session_working_tree


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class Phase:
    name: str
    index: int                          # 1-based phase number
    start_offset: float                 # seconds from session start
    end_offset: float
    events: list[TraceEvent] = field(default_factory=list)
    failed: bool = False
    retry_count: int = 0
    files_read: list[str] = field(default_factory=list)
    files_written: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    # What the agent said each command in ``commands`` was for, as it may be
    # shown, or "". Same order as ``commands``.
    command_purposes: list[str] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return self.end_offset - self.start_offset

    @property
    def event_count(self) -> int:
        return len(self.events)


@dataclass
class ExplainResult:
    session_id: str
    total_duration: float       # seconds
    total_events: int
    phases: list[Phase]
    total_retries: int
    wasted_seconds: float       # time spent in failed phases
    # The session goal the agent stated, as it may be shown, or "".
    goal: str = ""
    # Files that git says changed during the session and no file event names.
    unrecorded: tuple[UnrecordedChange, ...] = ()


# ---------------------------------------------------------------------------
# Phase detection
# ---------------------------------------------------------------------------

def _tool_command(event: TraceEvent) -> str:
    """Return a normalised command string for a tool_call event."""
    args = object_field(event.data, "arguments", {})
    name = str_field(event.data, "tool_name", "").lower()
    if name == "bash":
        return str(args.get("command", "")).strip()
    if name in ("read", "write", "edit"):
        return str(args.get("file_path", "")).strip()
    return ""


def _is_error(event: TraceEvent) -> bool:
    return event.event_type == EventType.ERROR


def _phase_label(events: list[TraceEvent], index: int) -> str:
    """Derive a short label for a phase from its events."""
    for e in events:
        if e.event_type == EventType.USER_PROMPT:
            text = str_field(e.data, "prompt", "")
            label = text[:50].replace("\n", " ").strip()
            if len(text) > 50:
                label += "..."
            return label
    # Fall back to dominant tool type
    tool_names = [
        str_field(e.data, "tool_name", "").lower()
        for e in events
        if e.event_type == EventType.TOOL_CALL
    ]
    if tool_names:
        dominant = max(set(tool_names), key=tool_names.count)
        return dominant.capitalize()
    return f"Phase {index}"


# build_phases reads the data of every tool_call and user_prompt event.
PHASE_DATA_EVENT_TYPES = frozenset({EventType.TOOL_CALL, EventType.USER_PROMPT})


def build_phases(events: list[TraceEvent], base_ts: float) -> list[Phase]:
    """Split events into phases, separated by USER_PROMPT boundaries."""
    if not events:
        return []

    phases: list[Phase] = []
    current: list[TraceEvent] = []

    def _flush(idx: int) -> None:
        if not current:
            return
        start = current[0].timestamp - base_ts
        end = current[-1].timestamp - base_ts
        p = Phase(
            name="",
            index=idx,
            start_offset=max(start, 0.0),
            end_offset=max(end, 0.0),
            events=list(current),
        )
        p.name = _phase_label(current, idx)
        _annotate_phase(p)
        phases.append(p)
        current.clear()

    idx = 1
    for event in events:
        # New user prompt starts a new phase (except at the very beginning)
        if event.event_type == EventType.USER_PROMPT and current:
            _flush(idx)
            idx += 1
        current.append(event)

    _flush(idx)
    return phases


def _annotate_phase(phase: Phase) -> None:
    """Populate files, commands, retry count, and failed flag on a phase."""
    seen_commands: list[str] = []
    has_error = False

    for event in phase.events:
        if event.event_type == EventType.ERROR:
            has_error = True

        elif event.event_type == EventType.TOOL_CALL:
            name = str_field(event.data, "tool_name", "").lower()
            args = object_field(event.data, "arguments", {})

            if name == "bash":
                cmd = str(args.get("command", "")).strip()
                if cmd and not is_intent_marker(event):
                    phase.commands.append(cmd)
                    phase.command_purposes.append(stated_purpose(event))
                    seen_commands.append(cmd)

            elif name == "read":
                path = str(args.get("file_path", "")).strip()
                if path and path not in phase.files_read:
                    phase.files_read.append(path)

            elif name in ("write", "edit"):
                path = str(args.get("file_path", "")).strip()
                if path and path not in phase.files_written:
                    phase.files_written.append(path)

    # Retry detection: same command appears more than once in this phase
    counts = Counter(seen_commands)
    phase.retry_count = sum(c - 1 for c in counts.values() if c > 1)
    phase.failed = has_error


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def _fmt_offset(seconds: float) -> str:
    m = int(seconds) // 60
    s = int(seconds) % 60
    return f"{m}:{s:02d}"


def _fmt_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    m = int(seconds) // 60
    s = int(seconds) % 60
    return f"{m}m {s:02d}s"


def _stated_intents(events: list[TraceEvent]) -> list[tuple[str, str]]:
    """Return (tool name, intent as it may be shown) for each tool call that
    carries telemetry.intent.

    MCP clients can add it to any call's arguments, so record and record-http
    capture it with the call. The agent wrote it, so it is shown as stated, not
    as something the trace proves, and only when display_text() accepts it.
    """
    stated = []
    for event in events:
        if event.event_type != EventType.TOOL_CALL:
            continue
        intent = display_text(stated_intent(object_field(event.data, "arguments", {})))
        if intent:
            stated.append((str_field(event.data, "tool_name", ""), intent))
    return stated


def format_explain(result: ExplainResult, out: TextIO = sys.stdout) -> None:
    """Write a human-readable explain report to *out*.

    Each value from the trace goes through inert(), so an escape code or a
    line break in it shows as text. In the phase name, each run of whitespace
    becomes one space first. Agent-stated text is shown only as display_text()
    returns it.
    """
    w = out.write

    w(f"\nSession: {result.session_id} "
      f"({_fmt_duration(result.total_duration)}, {result.total_events} events)\n")
    if result.goal:
        w(f"Goal (agent-stated, unverified): {inert(result.goal)}\n")
    w("\n")

    for phase in result.phases:
        status = " — FAILED" if phase.failed else ""

        time_range = (
            f"{_fmt_offset(phase.start_offset)}–{_fmt_offset(phase.end_offset)}"
        )
        name = inert(" ".join(phase.name.split()))
        w(f"Phase {phase.index}: {name}{status} "
          f"({time_range}, {phase.event_count} events)\n")

        if phase.files_read:
            preview = phase.files_read[:5]
            suffix = f" +{len(phase.files_read) - 5} more" if len(phase.files_read) > 5 else ""
            w(f"  Read: {inert(', '.join(preview))}{suffix}\n")

        if phase.files_written:
            preview = phase.files_written[:5]
            suffix = f" +{len(phase.files_written) - 5} more" if len(phase.files_written) > 5 else ""
            w(f"  Wrote: {inert(', '.join(preview))}{suffix}\n")

        for i, cmd in enumerate(phase.commands[:8]):
            cmd_display = cmd[:100] + ("..." if len(cmd) > 100 else "")
            suffix = ""
            if i > 0:
                # Check if this looks like a retry of a previous command
                prev_cmds = phase.commands[:i]
                if any(cmd == c for c in prev_cmds):
                    suffix = "  ← retry"
                elif phase.failed and i == len(phase.commands) - 1:
                    suffix = "  ← retry"
            w(f"  Ran: {inert(cmd_display)}{suffix}\n")
            purpose = phase.command_purposes[i] if i < len(phase.command_purposes) else ""
            if purpose:
                w(f"    Purpose (agent-stated): {inert(purpose)}\n")

        if len(phase.commands) > 8:
            w(f"  ... and {len(phase.commands) - 8} more commands\n")

        intents = _stated_intents(phase.events)
        for tool, intent in intents[:8]:
            w(f"  Intent (agent-stated): {inert(tool)}: {inert(intent)}\n")
        if len(intents) > 8:
            w(f"  ... and {len(intents) - 8} more intents\n")

        for sub in in_session_subagents(phase.events):
            w(f"  Subagent: {inert(describe_subagent(sub))}\n")

        w("\n")

    # Summary line
    files_read_total = sum(len(p.files_read) for p in result.phases)
    files_written_total = sum(len(p.files_written) for p in result.phases)
    w(f"Files touched: {files_read_total} read, {files_written_total} written\n")
    if result.unrecorded:
        shown = ", ".join(inert(change.path) + change.describe() for change in result.unrecorded[:5])
        more = f" (+{len(result.unrecorded) - 5} more)" if len(result.unrecorded) > 5 else ""
        w(f"Changed with no file event ({len(result.unrecorded)}): {shown}{more}\n")

    if result.total_retries > 0:
        pct = (result.wasted_seconds / result.total_duration * 100) if result.total_duration else 0
        w(f"Retries: {result.total_retries} "
          f"(wasted {_fmt_duration(result.wasted_seconds)}, {pct:.0f}% of session)\n")

    w("\n")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def explain_session(
    store: TraceStore,
    session_id: str,
) -> ExplainResult:
    """Build an ExplainResult for *session_id*."""
    meta = store.load_meta(session_id)
    events = store.load_events(session_id)

    base_ts = events[0].timestamp if events else meta.started_at
    total_duration = (usable_number(meta.total_duration_ms) or 0.0) / 1000

    phases = build_phases(events, base_ts)

    total_retries = sum(p.retry_count for p in phases)
    wasted_seconds = sum(p.duration for p in phases if p.failed)
    working_tree = session_working_tree(store, meta.session_id, events)

    return ExplainResult(
        session_id=meta.session_id,
        total_duration=total_duration,
        total_events=len(events),
        phases=phases,
        total_retries=total_retries,
        wasted_seconds=wasted_seconds,
        goal=session_goal(events),
        unrecorded=working_tree.unrecorded if working_tree else (),
    )


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------

def cmd_explain(args: argparse.Namespace) -> int:
    store = TraceStore(args.trace_dir)

    session_id = args.session_id
    if not session_id:
        session_id = store.get_latest_session_id()
    if not session_id:
        sys.stderr.write("No sessions found.\n")
        return 1
    full_id = store.find_session(session_id)
    if not full_id:
        sys.stderr.write(f"Session not found: {session_id}\n")
        return 1

    events = store.load_events(full_id)
    require_object_event_data(events, event_types=PHASE_DATA_EVENT_TYPES)
    require_usable_timestamps(events)
    result = explain_session(store, full_id)
    format_explain(result)
    maybe_print_review_hint(store, full_id, args.trace_dir)
    return 0
