"""Trace replay and display.

Renders a captured trace as a human-readable timeline.
Supports filtering by event type and time range.
"""

from __future__ import annotations

import copy
import html
import json
import sys
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from .event_data import (
    duration_ms_of,
    event_id_of,
    object_field,
    require_object_event_data,
    require_usable_timestamps,
    str_field,
    str_list_field,
    without_code_state,
)
from .inert import inert
from .models import (
    EventType,
    SessionMeta,
    TraceEvent,
    usable_count,
    usable_number,
    usable_text,
    usable_time,
)
from .stated_purpose import command_intent, display_text, stated_purpose
from .store import TraceStore
from .style import colour_enabled, pad, style_for
from .subagent import _returned_preview, _event_agent_id, subagent_label
from .tickets import names_ticket


# ANSI colors
class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"
    GRAY = "\033[90m"


# The codes of C, longest first.
_C_CODES = sorted(
    {code for name, code in vars(C).items() if not name.startswith("_")},
    key=len,
    reverse=True,
)


def uncoloured(text: str) -> str:
    """Return *text* without the codes of C.

    Each value from the trace goes through inert() first, so an escape code
    in it is text by now and stays as it is.
    """
    for code in _C_CODES:
        text = text.replace(code, "")
    return text


def for_stream(text: str, stream: Any) -> str:
    """Return *text*, coloured with C, as it should go to *stream*.

    The colour stays where style.colour_enabled allows it: on a terminal,
    unless NO_COLOR or TERM=dumb is set, or with FORCE_COLOR. Elsewhere,
    such as in a pipe or a file, the codes go.
    """
    return text if colour_enabled(stream) else uncoloured(text)


class _Uncoloured:
    """A stream that writes text without the codes of C."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        return self._stream.write(uncoloured(text))


EVENT_COLORS = {
    EventType.SESSION_START: C.GREEN,
    EventType.SESSION_END: C.GREEN,
    EventType.TOOL_CALL: C.CYAN,
    EventType.TOOL_RESULT: C.BLUE,
    EventType.LLM_REQUEST: C.MAGENTA,
    EventType.LLM_RESPONSE: C.MAGENTA,
    EventType.FILE_READ: C.YELLOW,
    EventType.FILE_WRITE: C.YELLOW,
    EventType.DECISION: C.WHITE,
    EventType.ERROR: C.RED,
    EventType.USER_PROMPT: C.GREEN,
    EventType.ASSISTANT_RESPONSE: C.MAGENTA,
    EventType.SUBAGENT_START: C.CYAN,
    EventType.SUBAGENT_STOP: C.CYAN,
}

EVENT_ICONS = {
    EventType.SESSION_START: "▶",
    EventType.SESSION_END: "■",
    EventType.TOOL_CALL: "→",
    EventType.TOOL_RESULT: "←",
    EventType.LLM_REQUEST: "⬆",
    EventType.LLM_RESPONSE: "⬇",
    EventType.FILE_READ: "📖",
    EventType.FILE_WRITE: "📝",
    EventType.DECISION: "◆",
    EventType.ERROR: "✗",
    EventType.USER_PROMPT: "👤",
    EventType.ASSISTANT_RESPONSE: "🤖",
    EventType.SUBAGENT_START: "⤷",
    EventType.SUBAGENT_STOP: "⤶",
}


def _format_timestamp(ts: float, base_ts: float | None = None) -> str:
    """Format timestamp as relative offset or absolute time."""
    if base_ts is not None:
        offset = ts - base_ts
        if offset < 60:
            return f"+{offset:6.2f}s"
        minutes = int(offset // 60)
        seconds = offset % 60
        return f"+{minutes}m{seconds:05.2f}s"
    dt = datetime.fromtimestamp(ts).astimezone()
    return dt.strftime("%H:%M:%S.%f")[:-3]


def _format_duration(ms: float | None) -> str:
    if ms is None:
        return ""
    if ms < 1000:
        return f" ({ms:.0f}ms)"
    return f" ({ms / 1000:.2f}s)"


def _strip_markdown(text: str) -> str:
    """Remove markdown formatting for terminal display."""
    import re
    # Code blocks (fenced)
    text = re.sub(r'```[\s\S]*?```', '', text)
    # Bold and italic
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
    text = re.sub(r'\*(.+?)\*', r'\1', text)
    text = re.sub(r'__(.+?)__', r'\1', text)
    text = re.sub(r'_(.+?)_', r'\1', text)
    # Inline code
    text = re.sub(r'`(.+?)`', r'\1', text)
    # Headers
    text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)
    # Links [text](url) -> text
    text = re.sub(r'\[(.+?)\]\(.+?\)', r'\1', text)
    # Markdown tables: strip separator rows and pipe formatting
    text = re.sub(r'^\|?[-:| ]+\|[-:| ]+\|?$', '', text, flags=re.MULTILINE)
    text = re.sub(r'^\|(.+)\|$', lambda m: m.group(1).replace('|', ', ').strip(), text, flags=re.MULTILINE)
    # List markers
    text = re.sub(r'^[\s]*[-*+]\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'^[\s]*\d+\.\s+', '', text, flags=re.MULTILINE)
    # Collapse multiple spaces and newlines
    text = re.sub(r'\n{2,}', ' ', text)
    text = text.replace('\n', ' ')
    text = re.sub(r' {2,}', ' ', text)
    return text.strip()


def _tool_call_detail(tool_name: str, args: dict) -> str:
    """Extract the most useful detail from tool call arguments."""
    if not args:
        return ""
    name = tool_name.lower()

    # Bash: show the command
    if name == "bash" and "command" in args:
        cmd = str(args["command"])
        if len(cmd) > 120:
            cmd = cmd[:120] + "..."
        return f"$ {cmd}"

    # Read/Write: show the file path
    if name in ("read", "write") and "file_path" in args:
        return str(args["file_path"])

    # Edit: show file path and a hint of what changed
    if name == "edit":
        path = args.get("file_path", "")
        old = args.get("old_string", args.get("old_text", ""))
        if path and old:
            old = " ".join(str(old).split())
            old_preview = old[:60]
            if len(old) > 60:
                old_preview += "..."
            return f"{path} (replacing: {old_preview})"
        if path:
            return str(path)

    # Glob/Grep: show the pattern
    if name == "glob" and "pattern" in args:
        return str(args["pattern"])
    if name == "grep" and "pattern" in args:
        path = args.get("path", "")
        return f"/{args['pattern']}/ {path}".strip()

    # WebFetch: show URL
    if name == "webfetch" and "url" in args:
        return str(args["url"])

    # WebSearch: show query
    if name == "websearch" and "query" in args:
        return str(args["query"])

    # Agent: show the task
    if name == "agent" and "prompt" in args:
        prompt = " ".join(str(args["prompt"]).split())
        if len(prompt) > 120:
            prompt = prompt[:120] + "..."
        return prompt

    # MCP tools: show first string arg value
    for key, val in args.items():
        if isinstance(val, str) and val and len(val) < 150:
            return f"{key}: {val}"

    # Fallback: show arg keys
    return ", ".join(args.keys())


def _stated_line(event: TraceEvent) -> str:
    """What the agent said a shell call was for, or the goal a marker echo states."""
    intent = command_intent(event)
    if intent:
        shown = display_text(intent)
        return f"Session intent (agent-stated, unverified): {shown}" if shown else ""
    purpose = stated_purpose(event)
    return f"Purpose (agent-stated): {purpose}" if purpose else ""


def _file_target(data: dict) -> str:
    for key in ("path", "file_path", "uri"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def format_event(event: TraceEvent, base_ts: float | None = None) -> str:
    """Format a single event as a colored terminal line.

    Each value from the trace goes through inert() inside the colors, so an
    escape code or a line break in it shows as text. In free text, such as a
    prompt or a tool result, each run of whitespace becomes one space first.
    """
    color = EVENT_COLORS.get(event.event_type, C.WHITE)
    icon = EVENT_ICONS.get(event.event_type, " ")
    ts = _format_timestamp(event.timestamp, base_ts)
    duration = _format_duration(duration_ms_of(event))

    parts = [
        f"{C.GRAY}{ts}{C.RESET}",
        f"{color}{icon}{C.RESET}",
    ]

    if event.event_type == EventType.TOOL_CALL:
        name = str_field(event.data, "tool_name", "?")
        args = object_field(event.data, "arguments", {})
        parts.append(f"{color}{C.BOLD}tool_call{C.RESET} {C.WHITE}{inert(name)}{C.RESET}")
        _append_subagent_tag(parts, event)
        # Show the most useful argument value inline
        detail = _tool_call_detail(name, args)
        if detail:
            parts.append(f"\n{C.GRAY}{'':>14}  {inert(detail)}{C.RESET}")
        stated = _stated_line(event)
        if stated:
            parts.append(f"\n{C.GRAY}{'':>14}  {inert(stated)}{C.RESET}")

    elif event.event_type == EventType.TOOL_RESULT:
        name = event.data.get("tool_name", "")
        result = event.data.get("result", "")
        preview = event.data.get("content_preview", "")
        types = str_list_field(event.data, "content_types", [])
        type_str = ",".join(types) if types else ""
        parts.append(f"{color}tool_result{C.RESET}")
        if name:
            parts.append(f"{C.DIM}{inert(name)}{C.RESET}")
        _append_subagent_tag(parts, event)
        if type_str:
            parts.append(f"{C.DIM}[{inert(type_str)}]{C.RESET}")
        parts.append(f"{duration}")
        read_meta = event.data.get("read")
        if isinstance(read_meta, dict):
            from .read_context import format_read_summary

            parts.append(f"\n{C.GRAY}{'':>14}  {inert(format_read_summary(read_meta))}{C.RESET}")
        # Show a preview of the result
        output = result or preview
        if output:
            output = " ".join(_strip_markdown(str(output)).split())
            output_preview = output[:120]
            if len(output) > 120:
                output_preview += "..."
            parts.append(f"\n{C.GRAY}{'':>14}  {inert(output_preview)}{C.RESET}")

    elif event.event_type == EventType.LLM_REQUEST:
        model = event.data.get("model", "")
        count = event.data.get("message_count", 0)
        parts.append(f"{color}{C.BOLD}llm_request{C.RESET}")
        if model:
            parts.append(f"{C.DIM}{inert(model)}{C.RESET}")
        parts.append(f"{C.DIM}({inert(count)} messages){C.RESET}")

    elif event.event_type == EventType.LLM_RESPONSE:
        tokens = event.data.get("total_tokens", 0)
        parts.append(f"{color}llm_response{C.RESET}")
        if tokens:
            parts.append(f"{C.DIM}({inert(tokens)} tokens){C.RESET}")
        status = event.data.get("status")
        if status in ("failed", "cancelled"):
            parts.append(f"{C.RED}{status}{C.RESET}")
            error = event.data.get("error")
            if isinstance(error, str) and error.strip():
                parts.append(f"{C.DIM}{inert(' '.join(error.split())[:80])}{C.RESET}")
        _append_subagent_tag(parts, event)
        parts.append(f"{duration}")

    elif event.event_type in (EventType.FILE_READ, EventType.FILE_WRITE):
        # Hooks record "path"; the MCP proxy records "uri".
        target = _file_target(event.data)
        parts.append(f"{color}{event.event_type.value}{C.RESET} {C.DIM}{inert(target)}{C.RESET}")

    elif event.event_type == EventType.ERROR:
        msg = event.data.get("message", "") or event.data.get("error", "")
        name = event.data.get("tool_name", "")
        code = event.data.get("code", "")
        parts.append(f"{color}{C.BOLD}error{C.RESET}")
        if name:
            parts.append(f"{C.RED}{inert(name)}{C.RESET}")
        _append_subagent_tag(parts, event)
        if code:
            parts.append(f"{C.DIM}(code: {inert(code)}){C.RESET}")
        if msg:
            msg = " ".join(_strip_markdown(str(msg)).split())
            msg_preview = msg[:150]
            if len(msg) > 150:
                msg_preview += "..."
            parts.append(f"\n{C.GRAY}{'':>14}  {C.RED}{inert(msg_preview)}{C.RESET}")

    elif event.event_type == EventType.SESSION_START:
        cmd = str_list_field(event.data, "command", [])
        parts.append(f"{color}{C.BOLD}session_start{C.RESET}")
        if cmd:
            parts.append(f"{C.DIM}{inert(' '.join(cmd))}{C.RESET}")

    elif event.event_type == EventType.SESSION_END:
        exit_code = event.data.get("exit_code", "?")
        parts.append(f"{color}{C.BOLD}session_end{C.RESET}")
        parts.append(f"{C.DIM}exit={inert(exit_code)}{C.RESET}")
        parts.append(f"{duration}")

    elif event.event_type == EventType.DECISION:
        choice = event.data.get("choice", "")
        reason = str_field(event.data, "reason", "")
        parts.append(f"{color}{C.BOLD}decision{C.RESET} {C.WHITE}{inert(choice)}{C.RESET}")
        if reason:
            reason = " ".join(reason.split())
            parts.append(f"\n{C.GRAY}{'':>14}  reason: {inert(reason[:120])}{C.RESET}")

    elif event.event_type == EventType.USER_PROMPT:
        prompt = " ".join(str_field(event.data, "prompt", "").split())
        preview = prompt[:150]
        if len(prompt) > 150:
            preview += "..."
        parts.append(f"{color}{C.BOLD}user_prompt{C.RESET}")
        parts.append(f"\n{C.GRAY}{'':>14}  \"{inert(preview)}\"{C.RESET}")

    elif event.event_type == EventType.ASSISTANT_RESPONSE:
        text = str_field(event.data, "text", "")
        text = " ".join(_strip_markdown(text).split())
        preview = text[:200]
        if len(text) > 200:
            preview += "..."
        parts.append(f"{color}{C.BOLD}assistant_response{C.RESET}")
        if preview:
            parts.append(f"\n{C.GRAY}{'':>14}  \"{inert(preview)}\"{C.RESET}")

    elif event.event_type in (EventType.SUBAGENT_START, EventType.SUBAGENT_STOP):
        parts.append(f"{color}{C.BOLD}{event.event_type.value}{C.RESET}")
        agent = event.data.get("agent_type") or event.data.get("agent_name") or ""
        if agent:
            parts.append(f"{C.WHITE}{inert(agent)}{C.RESET}")
        child = event.data.get("child_session_id", "")
        if child:
            parts.append(f"{C.DIM}child={inert(child)}{C.RESET}")
        agent_id = _event_agent_id(event.data)
        if agent_id:
            parts.append(f"{C.DIM}agent={inert(agent_id)}{C.RESET}")
        stop_reason = event.data.get("stop_reason", "")
        if stop_reason:
            parts.append(f"{C.DIM}({inert(stop_reason)}){C.RESET}")
        returned = _returned_preview(event, limit=200)
        if returned:
            parts.append(f"\n{C.GRAY}{'':>14}  returned: \"{inert(returned)}\"{C.RESET}")

    return " ".join(parts)


def _append_subagent_tag(parts: list[str], event: TraceEvent) -> None:
    """Tag an event recorded inside an in-session subagent."""
    label = subagent_label(event.data)
    if label:
        parts.append(f"{C.MAGENTA}[subagent {inert(label)}]{C.RESET}")


# Shown for a time or duration that meta.json does not hold in a usable form.
_MISSING = "\u2014"


def _duration_seconds(meta: SessionMeta, started: float | None) -> float | None:
    """Return total_duration_ms in seconds, else ended_at - started_at.

    ``started`` is the usable started_at, or None. Returns None when the
    duration is unknown: the session never ended, or meta.json holds a
    value that is not a usable number or time.
    """
    total_ms = usable_number(meta.total_duration_ms)
    if total_ms:
        return total_ms / 1000
    ended = usable_time(meta.ended_at)
    if ended and started is not None:
        return ended - started
    return None


def _local_time(started: float | None) -> datetime | None:
    """Return ``started`` as an aware local datetime, or None.

    ``started`` comes from usable_time, so it is 9999-12-30T00:00:00Z or
    earlier, and ``astimezone()`` accepts it in every time zone. On Windows,
    ``astimezone()`` can still raise for a time that ``fromtimestamp``
    accepts: before 1970-01-02, or within a day of the Windows limit near the
    end of the year 3000.
    """
    if started is None:
        return None
    try:
        return datetime.fromtimestamp(started).astimezone()
    except (OverflowError, ValueError, OSError):
        return None


def format_summary(meta: SessionMeta) -> str:
    """Format session summary."""
    started = usable_time(meta.started_at)
    started_local = _local_time(started)
    if started_local is None:
        started_str = _MISSING
    else:
        started_str = started_local.strftime("%Y-%m-%d %H:%M:%S %Z")
    duration_s = _duration_seconds(meta, started)
    duration_str = f"{duration_s:.2f}s" if duration_s is not None else _MISSING

    lines = [
        "",
        f"{C.BOLD}Session Summary{C.RESET}",
        f"{C.GRAY}{'─' * 50}{C.RESET}",
        f"  Session:    {meta.session_id}",
        f"  Started:    {started_str}",
        f"  Duration:   {duration_str}",
        f"  Tool calls: {usable_count(meta.tool_calls)}",
        f"  LLM reqs:   {usable_count(meta.llm_requests)}",
        f"  Errors:     {usable_count(meta.errors)}",
    ]

    agent = usable_text(meta.agent_name)
    command = usable_text(meta.command)
    if agent:
        lines.insert(4, f"  Agent:      {inert(agent)}")
    if command:
        lines.insert(4, f"  Command:    {inert(command)}")

    lines.append(f"{C.GRAY}{'─' * 50}{C.RESET}")
    return "\n".join(lines)


_LARGE_SESSION_THRESHOLD = 200  # show progress indicator above this count


def replay_session(
    store: TraceStore,
    session_id: str,
    event_filter: set[EventType] | None = None,
    speed: float = 1.0,
    live: bool = False,
    out: TextIO = sys.stdout,
    limit: int | None = None,
) -> None:
    """Replay a trace session to the terminal.

    limit: cap the number of events rendered (most recent N are shown when
           combined with a filter; first N otherwise). Useful for quick
           inspection of large sessions without waiting for full render.
    """
    meta = store.load_meta(session_id)
    events = store.load_events(session_id)
    session_events = events

    if not events:
        out.write(f"No events found for session {session_id}\n")
        return

    if event_filter:
        events = [e for e in events if e.event_type in event_filter]

    total_before_limit = len(events)

    # Apply limit: show the first N events (head), not tail, so the timeline
    # reads chronologically. Emit a notice when events are truncated.
    if limit is not None and limit > 0 and len(events) > limit:
        events = events[:limit]
        truncated = total_before_limit - limit
    else:
        truncated = 0

    # format_event reads the data of every event it shows. Refuse before any
    # output; positions count from the start of the session.
    shown = {id(event) for event in events}
    require_object_event_data(
        session_events,
        indexes=[i for i, event in enumerate(session_events) if id(event) in shown],
    )
    # The offsets and the summary read timestamps. Check every event, also
    # the ones --filter and --limit hide.
    require_usable_timestamps(session_events)

    base_ts = events[0].timestamp if events else None

    # Progress indicator for large sessions (written to stderr so it doesn't
    # pollute piped output)
    large = total_before_limit > _LARGE_SESSION_THRESHOLD
    if large:
        sys.stderr.write(
            f"[replay] Loading {total_before_limit} events"
            + (f" (showing first {limit})" if truncated else "")
            + "...\n"
        )
        sys.stderr.flush()

    # Colour only where it shows as colour, as for_stream says.
    if not colour_enabled(out):
        out = _Uncoloured(out)
    out.write(format_summary(meta) + "\n\n")

    if truncated:
        out.write(
            f"{C.GRAY}[showing first {limit} of {total_before_limit} events — "
            f"use --limit {total_before_limit} to see all]{C.RESET}\n\n"
        )

    prev_ts = base_ts
    for event in events:
        if live and prev_ts and speed > 0:
            delay = (event.timestamp - prev_ts) / speed
            if delay > 0:
                time.sleep(min(delay, 2.0))  # cap at 2s between events
            prev_ts = event.timestamp

        out.write(format_event(event, base_ts) + "\n")

    if truncated:
        out.write(
            f"\n{C.GRAY}[{truncated} more events not shown — "
            f"use --limit {total_before_limit} to see all]{C.RESET}\n"
        )

    out.write("\n")


def list_sessions(
    store: TraceStore,
    out: TextIO = sys.stdout,
    tenant_id: str | None = None,
    ticket: str | None = None,
) -> None:
    """List all captured sessions, or only those that name *ticket*."""
    sessions = store.list_sessions(tenant_id=tenant_id)
    if ticket is not None:
        sessions = [meta for meta in sessions if names_ticket(meta.tickets, ticket)]

    if not sessions:
        out.write("No traces found.\n")
        return

    # The table and the session IDs get colour only where style.style_for
    # gives it, as for_stream says.
    style = style_for(out)
    if not style.enabled:
        out = _Uncoloured(out)
    out.write(f"\n{C.BOLD}Captured Sessions{C.RESET}\n")
    out.write(f"{C.GRAY}{'─' * 70}{C.RESET}\n")
    out.write(
        f"  {C.DIM}{'ID':<18} {'Started':<26} {'Duration':>10} {'Tools':>6} {'LLM':>5} {'Err':>4}{C.RESET}\n"
    )
    out.write(f"{C.GRAY}{'─' * 70}{C.RESET}\n")

    for meta in sessions:
        # Display in local time with timezone abbreviation (e.g. "06:45:46 IST")
        started = usable_time(meta.started_at)
        started_local = _local_time(started)
        if started_local is None:
            started_str = _MISSING
        else:
            started_str = started_local.strftime("%Y-%m-%d %H:%M:%S ") + started_local.strftime("%Z")

        # Show the missing marker for sessions that never completed (crashed
        # or still running) and for a time meta.json cannot give.
        duration_s = _duration_seconds(meta, started)
        if duration_s is not None:
            duration_str = f"{duration_s:>9.1f}s"
        else:
            duration_str = f"{C.DIM}{_MISSING:>9} {C.RESET}"

        # meta.json can hold any JSON value where a count belongs. One that
        # is not a usable count shows as 0, as a missing count does.
        errors = usable_count(meta.errors)
        err_color = C.RED if errors > 0 else C.DIM

        out.write(
            f"  {pad(meta.session_id, 18, style.cyan(meta.session_id))} "
            f"{started_str:<26} "
            f"{duration_str} "
            f"{usable_count(meta.tool_calls):>6} "
            f"{usable_count(meta.llm_requests):>5} "
            f"{err_color}{errors:>4}{C.RESET}\n"
        )

    out.write(f"{C.GRAY}{'─' * 70}{C.RESET}\n")
    out.write(f"  {len(sessions)} session(s)\n")
    if tenant_id is not None:
        out.write(f"  {C.DIM}Tenant: {tenant_id}{C.RESET}\n")
    if ticket is not None:
        out.write(f"  {C.DIM}Ticket: {ticket.strip()}{C.RESET}\n")
    out.write(
        f"  {C.DIM}Tools = tool calls  "
        f"LLM = model requests (hooks record none)  "
        f"Err = failed tool calls and protocol errors{C.RESET}\n\n"
    )


# ---------------------------------------------------------------------------
# HTML replay viewer (#40)
# ---------------------------------------------------------------------------

def _script_json(value: object) -> str:
    """Return compact JSON to embed in an HTML <script> element.

    The HTML parser ends a script at "</script" and treats "<!--" in it
    specially, whatever the JavaScript says. Writing every <, > and & as a
    Unicode escape keeps event text from doing either, and JavaScript reads
    the same value. The default ensure_ascii=True already escapes U+2028 and
    U+2029.
    """
    text = json.dumps(value, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _dict_rejected_indexes(events: list[TraceEvent]) -> list[int]:
    """Return the indexes of events whose data dict() cannot convert."""
    indexes = []
    for index, event in enumerate(events):
        if isinstance(event.data, Mapping):
            continue
        try:
            dict(event.data)
        except (TypeError, ValueError):
            indexes.append(index)
    return indexes


def replay_to_html(
    store: TraceStore,
    session_id: str,
    output_path: str | None = None,
) -> str:
    """Generate a self-contained HTML replay viewer for a session.

    Returns the HTML string. If output_path is given, also writes to disk.
    """
    from . import html_view as view_html
    from .cost import DEFAULT_MODEL, TokenUsage, _usage_dollars, session_cost, session_event_usage

    # Refuses a session whose meta.json is missing or corrupt.
    meta = store.load_meta(session_id)
    events = store.load_events(session_id)
    title = f"agent-strace: {session_id[:16]}"

    if not events:
        page = view_html.page(title, (
            '<main class="wrap empty-page">'
            f'<p class="small">agent-strace replay / {view_html.esc(session_id[:16])}</p>'
            '<h1 class="section">This session has no events yet.</h1>'
            '<p class="lede">Run the agent with agent-strace recording, then export the replay again.</p>'
            "</main>"
        ))
        if output_path:
            Path(output_path).write_text(page, encoding="utf-8")
        return page

    # The loop below copies each event's data with dict(), which accepts an
    # empty array or an array of pairs, so only refuse what dict() rejects.
    require_object_event_data(events, indexes=_dict_rejected_indexes(events))
    require_usable_timestamps(events)

    base_ts = events[0].timestamp

    # The counter shows the `agent-strace cost` estimate, so it is n/a for a
    # session that command refuses rather than a guess.
    try:
        session_cost(events, DEFAULT_MODEL, session_id=session_id)
        priced = True
    except ValueError:
        priced = False

    # Build event list with offset and running cost.  Pricing the running
    # usage total makes the last value equal session_cost exactly.
    events_data = []
    costs_data: list[float | None] = []
    view_events: list[TraceEvent] = []
    running = TokenUsage()
    for e, usage in zip(events, session_event_usage(events)):
        d = dict(without_code_state(e.data))
        d_out = {
            "event_type": e.event_type.value,
            "event_id": event_id_of(e),
            "_offset": round(e.timestamp - base_ts, 3),
            "duration_ms": duration_ms_of(e),
            "data": d,
        }
        running = running + usage
        events_data.append(d_out)
        costs_data.append(_usage_dollars(running, DEFAULT_MODEL) if priced else None)
        # The page reads each event's data as an object, so it gets the copy.
        shown = copy.copy(e)
        shown.data = d
        view_events.append(shown)

    view = view_html.build_view(view_events, content=True)
    final_cost = "n/a" if costs_data[-1] is None else f"${costs_data[-1]:.4f}"
    status_text, status_tone = view_html.status_pill(view)
    last = len(events) - 1
    cover = view_html.render_cover(
        running=("agent-strace replay", session_id[:16]),
        mode="Full content",
        title=view_html.agent_title(usable_text(meta.agent_name)),
        tagline=view_html.session_tagline(view),
        pills=(
            (view_html.fmt_date(base_ts), "sun"),
            view_html.render_status(view, status_text, status_tone),
        ),
        stats=(
            ("Duration", view_html.fmt_duration(view.duration)),
            ("Turns", f"{sum(1 for turn in view.turns if turn.prompted):,}"),
            ("Tool calls", f"{sum(1 for step in view.steps if step.kind == 'tool'):,}"),
            ("Events", f"{len(events):,}"),
            ("Est. cost", final_cost),
        ),
        skyline=view_html.render_skyline(view),
    )
    player = f"""
<div class="player" role="region" aria-label="Replay controls">
  <div class="wrap">
    <button type="button" class="btn" id="btn-play" aria-pressed="false">Play from start</button>
    <button type="button" class="btn btn-quiet" id="btn-all">Show all</button>
    <input type="range" id="scrubber" min="0" max="{last}" value="{last}" aria-label="Replay position">
    <span class="pos" id="position">{len(events)} of {len(events)} events</span>
    <span class="cost">Est. cost <span id="cost">{"$0.0000" if priced else "n/a"}</span></span>
  </div>
</div>"""
    trace = view_html.render_trace(view, lazy=True, lede=(
        "Play the session from the start, or drag the slider to any point. "
        "Select a step to see its input, output and attributes. Press / to search."
    ))
    footer = view_html.render_footer(
        ("agent-strace replay", view_html.plural(len(events), "event")),
        "Contains full event content",
    )
    body = (
        f"{cover}{player}\n<main class=\"wrap\">{view_html.render_glance(view)}"
        f"{view_html.render_checks(view)}{trace}{footer}</main>"
    )
    script = (
        f"\nconst EVENTS = {_script_json(events_data)};\n"
        f"const COSTS = {_script_json(costs_data)};\n"
        + view_html.EXPLORER_JS + view_html.REPLAY_JS
    )
    page = view_html.page(title, body, script, body_class="has-player")

    if output_path:
        Path(output_path).write_text(page, encoding="utf-8")

    return page


# ---------------------------------------------------------------------------
# Dual-session diff HTML viewer
# ---------------------------------------------------------------------------

_DIFF_HTML_TEMPLATE = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>agent-strace diff: {sid_a} vs {sid_b}</title>
<style>
  body{{font-family:monospace;background:#0d1117;color:#c9d1d9;margin:0;padding:16px}}
  h1{{font-size:1rem;color:#58a6ff;margin-bottom:4px}}
  .subtitle{{color:#8b949e;font-size:.8rem;margin-bottom:16px}}
  .grid{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}
  .col{{background:#161b22;border:1px solid #30363d;border-radius:6px;padding:12px;overflow-y:auto;max-height:80vh}}
  .col h2{{font-size:.85rem;color:#58a6ff;margin:0 0 8px}}
  .event{{padding:4px 6px;border-radius:4px;margin-bottom:4px;font-size:.78rem;border-left:3px solid transparent}}
  .event.tool_call{{border-color:#3fb950;background:#0d2b0d}}
  .event.tool_result{{border-color:#1f6feb;background:#0d1b2e}}
  .event.llm_request{{border-color:#d29922;background:#2b1d00}}
  .event.llm_response{{border-color:#d29922;background:#2b1d00}}
  .event.error{{border-color:#f85149;background:#2d0d0d}}
  .event.decision{{border-color:#bc8cff;background:#1a0d2e}}
  .event.only-a{{outline:2px solid #f85149}}
  .event.only-b{{outline:2px solid #3fb950}}
  .legend{{display:flex;gap:16px;font-size:.75rem;margin-bottom:12px;flex-wrap:wrap}}
  .legend span{{padding:2px 8px;border-radius:3px}}
  .leg-a{{background:#2d0d0d;border:1px solid #f85149;color:#f85149}}
  .leg-b{{background:#0d2b0d;border:1px solid #3fb950;color:#3fb950}}
  .leg-both{{background:#161b22;border:1px solid #30363d}}
  .stats{{display:flex;gap:24px;margin-bottom:12px;font-size:.8rem}}
  .stat{{color:#8b949e}}.stat b{{color:#c9d1d9}}
</style>
</head>
<body>
<h1>agent-strace diff</h1>
<div class="subtitle">{sid_a} &nbsp;vs&nbsp; {sid_b}</div>
<div class="legend">
  <span class="leg-a">only in A</span>
  <span class="leg-b">only in B</span>
  <span class="leg-both">in both</span>
</div>
<div class="stats">
  <div class="stat">A: <b>{count_a}</b> events &nbsp; <b>${cost_a:.4f}</b></div>
  <div class="stat">B: <b>{count_b}</b> events &nbsp; <b>${cost_b:.4f}</b></div>
  <div class="stat">Divergence index: <b>{divergence_index:.0%}</b></div>
</div>
<div class="grid">
  <div class="col">
    <h2>A &mdash; {sid_a}</h2>
    <div id="col-a"></div>
  </div>
  <div class="col">
    <h2>B &mdash; {sid_b}</h2>
    <div id="col-b"></div>
  </div>
</div>
<script>
const eventsA = {events_a_json};
const eventsB = {events_b_json};
const onlyA = new Set({only_a_json});
const onlyB = new Set({only_b_json});

function renderEvents(events, onlySet, colId) {{
  const col = document.getElementById(colId);
  events.forEach(e => {{
    const div = document.createElement('div');
    const et = e.event_type;
    div.className = 'event ' + et + (onlySet.has(e.event_id) ? (colId==='col-a' ? ' only-a' : ' only-b') : '');
    const tool = e.data.tool_name || e.data.model || '';
    const label = tool ? et + ' · ' + tool : et;
    const offset = e._offset !== undefined ? ' +' + e._offset.toFixed(1) + 's' : '';
    div.textContent = label + offset;
    div.title = JSON.stringify(e.data, null, 2);
    col.appendChild(div);
  }});
}}
renderEvents(eventsA, onlyA, 'col-a');
renderEvents(eventsB, onlyB, 'col-b');
</script>
</body>
</html>
"""


def replay_to_html_diff(
    store: TraceStore,
    session_a: str,
    session_b: str,
    output_path: str | None = None,
) -> str:
    """Generate a side-by-side HTML diff viewer for two sessions.

    Events present in only one session are highlighted with a coloured outline.
    Returns the HTML string; writes to output_path if given.
    """
    from .cost import session_cost
    from .diff import diff_sessions

    events_a = store.load_events(session_a)
    events_b = store.load_events(session_b)
    # _event_key reads the data of every event in both sessions.
    require_object_event_data(events_a, session_id=session_a)
    require_object_event_data(events_b, session_id=session_b)
    require_usable_timestamps(events_a, session_id=session_a)
    require_usable_timestamps(events_b, session_id=session_b)

    def _build_event_data(events: list) -> list[dict]:
        base_ts = events[0].timestamp if events else 0.0
        result = []
        for e in events:
            result.append({
                "event_type": e.event_type.value,
                "event_id": event_id_of(e),
                "_offset": round(e.timestamp - base_ts, 3),
                "duration_ms": duration_ms_of(e),
                "data": dict(without_code_state(e.data)),
            })
        return result

    # Compute which event_ids are unique to each session (by tool_name+type key)
    def _event_key(e) -> str:
        return f"{e.event_type.value}:{e.data.get('tool_name','')}"

    keys_a = {_event_key(e) for e in events_a}
    keys_b = {_event_key(e) for e in events_b}
    only_a_keys = keys_a - keys_b
    only_b_keys = keys_b - keys_a

    # An event without a usable ID is never highlighted: its "" would match
    # every other such event.
    only_a_ids = [
        event_id_of(e) for e in events_a
        if event_id_of(e) and _event_key(e) in only_a_keys
    ]
    only_b_ids = [
        event_id_of(e) for e in events_b
        if event_id_of(e) and _event_key(e) in only_b_keys
    ]

    # Divergence index from diff engine
    try:
        diff_result = diff_sessions(store, session_a, session_b)
        divergence_index = diff_result.divergence_index
    except Exception:
        divergence_index = 0.0

    page = _DIFF_HTML_TEMPLATE.format(
        sid_a=html.escape(session_a[:16]),
        sid_b=html.escape(session_b[:16]),
        count_a=len(events_a),
        count_b=len(events_b),
        # Both streams passed the full object-data check above, so
        # session_cost cannot refuse them.
        cost_a=session_cost(events_a, session_id=session_a),
        cost_b=session_cost(events_b, session_id=session_b),
        divergence_index=divergence_index,
        events_a_json=_script_json(_build_event_data(events_a)),
        events_b_json=_script_json(_build_event_data(events_b)),
        only_a_json=_script_json(only_a_ids),
        only_b_json=_script_json(only_b_ids),
    )

    if output_path:
        Path(output_path).write_text(page, encoding="utf-8")

    return page
