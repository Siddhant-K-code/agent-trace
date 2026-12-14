"""Session insights for the review's Markdown: the step summary and PR comment.

The same reading of a session as the HTML pages (:func:`html_view.build_view`),
in Markdown that GitHub renders anywhere: a sentence per session, then
collapsed blocks for what failed, gaps in the recording, the turns at a
glance, and where the time went.

A PR comment can be public, so nothing here shows trace content: no prompt,
command, path, output or error text. It shows tool names, turns, times, exit
codes and counts, and the capture matrix's fixed text on recording gaps.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Mapping, Sequence

from .html_view import (
    SessionView,
    Step,
    agent_title,
    build_view,
    fmt_clock,
    fmt_duration,
    plural,
    reason_sentence,
    session_tagline,
)
from .models import SessionMeta, TraceEvent
from .pr_comment import _duration, _safe_code_text

_MAX_SESSIONS = 3
_MAX_TURNS = 30
_MAX_FAILED = 10
_MAX_SLOW = 5


def _code(text: object) -> str:
    # A `|` ends a table cell even inside a code span; GFM unescapes `\|` there.
    escaped = _safe_code_text(text).replace("|", "\\|")
    return f"`{escaped}`"


def _usable(events: Sequence[TraceEvent]) -> bool:
    return all(
        isinstance(event.data, Mapping)
        and isinstance(event.timestamp, (int, float))
        and not isinstance(event.timestamp, bool)
        and math.isfinite(event.timestamp)
        for event in events
    )


def _views(
    assessed: Mapping[str, tuple[SessionMeta, list[TraceEvent]]],
    session_ids: Sequence[str],
) -> list[tuple[str, SessionView]]:
    """The linked sessions that have events to read, in link order."""
    views = []
    for session_id in session_ids:
        entry = assessed.get(session_id)
        if not entry:
            continue
        meta, events = entry
        if events and _usable(events):
            view = build_view(events, content=False)
            # The same length the session details block shows.
            seconds = _duration(meta, events)
            if seconds > 0:
                view.recorded_seconds = seconds
            views.append((session_id, view))
    return views


def _turn_number(view: SessionView, step: Step) -> str:
    for turn in view.turns:
        if turn.index == step.turn:
            return str(turn.number) if turn.number else "before the first prompt"
    return ""


def _exit_code(view: SessionView, step: Step) -> str:
    code = view.events[step.events[-1]].data.get("exit_code")
    if isinstance(code, int) and not isinstance(code, bool):
        return str(code)
    return "not recorded"


def _details(summary: str, body: list[str]) -> list[str]:
    # GitHub reads Markdown inside <details> only after a blank line.
    return ["", "<details>", f"<summary>{summary}</summary>", "", *body, "", "</details>"]


def _lead(views: list[tuple[str, SessionView]], health: Mapping[str, Mapping[str, Any]]) -> list[str]:
    def sentence(session_id: str, view: SessionView) -> str:
        name = agent_title(str(health.get(session_id, {}).get("provider") or ""))
        return f"{name}, {fmt_duration(view.duration)}. {session_tagline(view)}"

    if len(views) == 1:
        return [f"**At a glance.** {sentence(*views[0])}", ""]
    lines = ["**At a glance.**", ""]
    for session_id, view in views[:_MAX_SESSIONS]:
        lines.append(f"- {_code(session_id)}: {sentence(session_id, view)}")
    if len(views) > _MAX_SESSIONS:
        lines.append(f"- and {plural(len(views) - _MAX_SESSIONS, 'more session')}")
    return [*lines, ""]


def _failures(views: list[tuple[str, SessionView]]) -> list[str]:
    failed = [
        (session_id, view, step)
        for session_id, view in views
        for step in view.steps
        if step.outcome == "failed"
    ]
    if not failed:
        return []
    still = [item for item in reversed(failed) if not item[2].recovered]
    recovered = [item for item in failed if item[2].recovered]
    if still:
        summary = f"❌ What failed: {plural(len(still), 'step')} still failing"
        if recovered:
            summary += f", {len(recovered)} recovered"
    else:
        summary = f"⚠️ What failed, then recovered: {plural(len(recovered), 'step')}"
    many = len(views) > 1
    header = "| Step |" + (" Session |" if many else "") + " Turn | Started (UTC) | Exit code | Result |"
    align = "|---|" + ("---|" if many else "") + "---|---|---|---|"
    rows = []
    for session_id, view, step in (still + recovered)[:_MAX_FAILED]:
        cells = [_code(step.name)]
        if many:
            cells.append(_code(session_id))
        cells.extend([
            _turn_number(view, step),
            fmt_clock(view.base_ts + step.start, seconds=True),
            _exit_code(view, step),
            "Recovered on a later try" if step.recovered else "**Still failing**",
        ])
        rows.append("| " + " | ".join(cells) + " |")
    body = [header, align, *rows]
    if len(failed) > _MAX_FAILED:
        body.extend(["", f"And {plural(len(failed) - _MAX_FAILED, 'more failed step')}."])
    body.extend([
        "",
        "Error text is not shown here, as prompts and commands are not. Read it with "
        "`agent-strace replay <session>` where the trace is stored.",
    ])
    return _details(summary, body)


_GAP_TITLES = {
    "invalid": ("❌ The recording is not valid",
                "These problems make the trace unreliable for review."),
    "unknown": ("⚪ The recording can't be graded yet",
                "There is not enough recorded to grade the session."),
    "partial": ("⚠️ The recording has gaps",
                "The trace is usable for review, but it may not hold everything the agent did. "
                "None of these gaps means the agent's work failed."),
}


def _gaps(sessions: Sequence[Mapping[str, Any]]) -> list[str]:
    graded = [entry for entry in sessions if isinstance(entry, Mapping)]
    unhealthy = [entry for entry in graded if entry.get("status") != "healthy"]
    if not unhealthy:
        return []
    statuses = {str(entry.get("status")) for entry in unhealthy}
    worst = next((status for status in ("invalid", "unknown", "partial") if status in statuses), "partial")
    title, lede = _GAP_TITLES[worst]
    summary = title
    if len(graded) > 1:
        summary += f": {len(unhealthy)} of {len(graded)} sessions"
    body = [lede, ""]
    for entry in unhealthy:
        reasons = [str(text) for text in entry.get("limitations") or []]
        reasons.extend(
            reason_sentence(str(code), "")
            for code in entry.get("reason_codes") or []
            if code != "provider_blind_spot"
        )
        prefix = f"{_code(entry.get('session_id', ''))}: " if len(graded) > 1 else ""
        if not reasons:
            body.append(f"- {prefix}graded {entry.get('status')}, with no reason recorded.")
        for reason in reasons:
            body.append(f"- {prefix}{_cell(reason)}")
    return _details(summary, body)


def _cell(text: str) -> str:
    # Capture matrix text is fixed, but keep it from opening HTML or mentions.
    return text.replace("<", "&lt;").replace(">", "&gt;").replace("@", "&#64;")


def _mix(steps: Sequence[Step], limit: int = 3) -> str:
    counts = Counter(step.name for step in steps)
    return ", ".join(f"{_code(name)} {count}" for name, count in counts.most_common(limit))


def _glance(views: list[tuple[str, SessionView]]) -> list[str]:
    turns = sum(1 for _, view in views for turn in view.turns if turn.prompted)
    tools = sum(1 for _, view in views for step in view.steps if step.kind == "tool")
    noun = "sessions" if len(views) > 1 else "session"
    summary = f"The {noun}, at a glance: {plural(turns, 'turn')}, {plural(tools, 'tool call')}"
    body: list[str] = ["One row per turn: a prompt and the work after it."]
    for session_id, view in views[:_MAX_SESSIONS]:
        rows = [
            turn for turn in view.turns
            if turn.prompted or any(step.kind != "session" for step in turn.steps)
        ]
        body.append("")
        if len(views) > 1:
            body.extend([f"**Session {_code(session_id)}**", ""])
        body.extend([
            "| Turn | Started (UTC) | Took | Tool calls | Most used | Failed |",
            "|---:|---|---:|---:|---|---:|",
        ])
        for turn in rows[:_MAX_TURNS]:
            tool_steps = turn.tool_steps
            failed = len(turn.failed_steps)
            body.append(
                f"| {turn.number if turn.number else 'start'} "
                f"| {fmt_clock(view.base_ts + turn.start)} "
                f"| {fmt_duration(turn.duration)} | {len(tool_steps)} | {_mix(tool_steps)} "
                f"| {failed if failed else ''} |"
            )
        if len(rows) > _MAX_TURNS:
            body.extend(["", f"And {plural(len(rows) - _MAX_TURNS, 'more turn')}."])
    if len(views) > _MAX_SESSIONS:
        body.extend(["", f"And {plural(len(views) - _MAX_SESSIONS, 'more session')}."])
    return _details(summary, body)


def _time(views: list[tuple[str, SessionView]]) -> list[str]:
    tool_steps = [step for _, view in views for step in view.steps if step.kind == "tool"]
    tool_time = sum(step.duration or 0.0 for step in tool_steps)
    total = sum(view.duration for _, view in views)
    slow = sorted(
        (
            (session_id, view, step)
            for session_id, view in views
            for step in view.steps
            if step.duration and step.kind in ("tool", "model", "subagent")
        ),
        key=lambda item: item[2].duration or 0.0,
        reverse=True,
    )[:_MAX_SLOW]
    if not tool_time and not slow:
        return _details(
            "Where the time went: no step timings recorded",
            ["No step in the linked sessions records how long it took."],
        )
    summary = (
        f"Where the time went: tools ran for {fmt_duration(tool_time)} of {fmt_duration(total)}"
        if tool_time else "Where the time went"
    )
    body = ["The rest is model time and waiting between prompts.", ""] if tool_time else []
    many = len(views) > 1
    body.extend([
        "| Slowest steps |" + (" Session |" if many else "") + " Turn | Took |",
        "|---|" + ("---|" if many else "") + "---:|---:|",
    ])
    for session_id, view, step in slow:
        cells = [_code(step.name)] + ([_code(session_id)] if many else [])
        cells.extend([_turn_number(view, step), fmt_duration(step.duration)])
        body.append("| " + " | ".join(cells) + " |")
    counts = Counter(step.name for step in tool_steps)
    if counts:
        top = counts.most_common(8)
        used = ", ".join(f"{_code(name)} {count:,}" for name, count in top)
        rest = len(counts) - len(top)
        more = f", and {plural(rest, 'other tool')}" if rest > 0 else ""
        body.extend(["", f"Tools used: {used}{more}."])
    return _details(summary, body)


def insight_lines(
    assessed: Mapping[str, tuple[SessionMeta, list[TraceEvent]]],
    session_ids: Sequence[str],
    health_sessions: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[str], list[str]]:
    """Return the lead sentences and the collapsed insight blocks, as lines.

    *health_sessions* is the evidence finding's per-session facts. A session
    with no events, or whose events cannot be read as a trace, is left out.
    """
    views = _views(assessed, session_ids)
    health = {
        str(entry.get("session_id")): entry
        for entry in health_sessions
        if isinstance(entry, Mapping)
    }
    blocks = _gaps(health_sessions)
    if not views:
        return [], blocks
    return _lead(views, health), _failures(views) + blocks + _glance(views) + _time(views)


__all__ = ["insight_lines"]
