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
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .html_view import (
    SessionView,
    Step,
    agent_title,
    build_view,
    failure_groups,
    fmt_clock,
    fmt_duration,
    plural,
    reason_sentence,
    session_tagline,
)
from .event_data import app_generated_prompt
from .models import SessionMeta, TraceEvent
from .pr_comment import _code_span, _duration
from .session_outcome import tool_result_status
from .session_paths import is_shell_call

_MAX_SESSIONS = 3
_MAX_TURNS = 30
_MAX_FAILED = 10
_MAX_SLOW = 5
_MAX_GAPS = 12
_NOT_RECORDED = "not recorded"
# Model and subagent steps are named from trace values; these say what they are.
_FIXED_NAMES = {"model": "Model call", "subagent": "Subagent"}


@dataclass
class _Session:
    session_id: str
    view: SessionView
    # What an Entire checkpoint does not record, as the evidence packet says.
    not_recorded: frozenset[str]

    @property
    def timed(self) -> bool:
        return "duration" not in self.not_recorded

    @property
    def stepped(self) -> bool:
        return "tool_calls" not in self.not_recorded

    def clock(self, offset: float, seconds: bool = False) -> str:
        if "started_at" in self.not_recorded:
            return _NOT_RECORDED
        return fmt_clock(self.view.base_ts + offset, seconds=seconds)

    def took(self, seconds: float | None) -> str:
        return fmt_duration(seconds) if self.timed else _NOT_RECORDED


def _code(text: object) -> str:
    return _code_span(text)


def _code_cell(text: object) -> str:
    """A code span for a table cell, where a `|` would end the cell."""
    return _code_span(text, table=True)


def _step_name(step: Step) -> str:
    fixed = _FIXED_NAMES.get(step.kind)
    return fixed if fixed else _code_cell(step.name)


def _usable(events: Sequence[TraceEvent]) -> bool:
    return all(
        isinstance(event.data, Mapping)
        and isinstance(event.timestamp, (int, float))
        and not isinstance(event.timestamp, bool)
        and math.isfinite(event.timestamp)
        for event in events
    )


def _sessions(
    assessed: Mapping[str, tuple[SessionMeta, list[TraceEvent]]],
    session_ids: Sequence[str],
) -> list[_Session]:
    """The linked sessions that have events to read, in link order."""
    from .evidence_packet import _entire_provenance

    sessions = []
    for session_id in session_ids:
        entry = assessed.get(session_id)
        if not entry:
            continue
        meta, events = entry
        if not events or not _usable(events):
            continue
        # These are source events, so do not trust minimized packet fields
        # such as outcome or operation_ref. Markdown selects safe fields below.
        # Exclude app-generated prompts so turn counts match Stewardship's
        # human_turns. The HTML view, replay and share show the full recording.
        review_events = [e for e in events if not app_generated_prompt(e)]
        view = build_view(review_events, content=True)
        # The same length the session details block shows. Use the full event
        # list so the session duration is not affected by filtering.
        seconds = _duration(meta, events)
        if seconds > 0:
            view.recorded_seconds = seconds
        entire = _entire_provenance(meta, events) or {}
        sessions.append(_Session(session_id, view, frozenset(entire.get("not_recorded") or ())))
    return sessions


def _turn_number(view: SessionView, step: Step) -> str:
    for turn in view.turns:
        if turn.index == step.turn:
            return str(turn.number) if turn.number else "before the first prompt"
    return ""


def _exit_code(view: SessionView, step: Step) -> str:
    _, code, _ = tool_result_status(
        view.events[step.events[-1]],
        read_exit_text=step.call and is_shell_call(view.events[step.events[0]]),
    )
    return str(code) if code is not None else _NOT_RECORDED


def _details(summary: str, body: list[str]) -> list[str]:
    # GitHub reads Markdown inside <details> only after a blank line.
    return ["", "<details>", f"<summary>{summary}</summary>", "", *body, "", "</details>"]


def _lead(sessions: list[_Session], health: Mapping[str, Mapping[str, Any]]) -> list[str]:
    def sentence(session: _Session) -> str:
        name = agent_title(str(health.get(session.session_id, {}).get("provider") or ""))
        if not session.stepped:
            return (
                f"{name}. Read from a checkpoint with no transcript, "
                "so its steps and times are not recorded."
            )
        length = fmt_duration(session.view.duration) if session.timed else "length not recorded"
        return f"{name}, {length}. {session_tagline(session.view)}"

    if len(sessions) == 1:
        return [f"**At a glance.** {sentence(sessions[0])}", ""]
    lines = ["**At a glance.**", ""]
    for session in sessions[:_MAX_SESSIONS]:
        lines.append(f"- {_code(session.session_id)}: {sentence(session)}")
    if len(sessions) > _MAX_SESSIONS:
        lines.append(f"- and {plural(len(sessions) - _MAX_SESSIONS, 'more session')}")
    return [*lines, ""]


def _failures(sessions: list[_Session]) -> list[str]:
    still: list[tuple[_Session, Step]] = []
    errors: list[tuple[_Session, Step]] = []
    recovered: list[tuple[_Session, Step]] = []
    for session in sessions:
        session_still, session_errors, session_recovered = failure_groups(session.view)
        still.extend((session, step) for step in session_still)
        errors.extend((session, step) for step in session_errors)
        recovered.extend((session, step) for step in session_recovered)
    listed = still + errors + recovered
    if not listed:
        return []
    extra = []
    if still:
        summary = f"❌ What failed: {plural(len(still), 'step')} still failing"
        if recovered:
            extra.append(f"{len(recovered)} recovered")
    elif errors:
        summary = f"❌ What failed: {plural(len(errors), 'error')} recorded"
        if recovered:
            extra.append(f"{len(recovered)} recovered")
    else:
        summary = f"⚠️ What failed, then recovered: {plural(len(recovered), 'step')}"
    if errors and still:
        extra.append(plural(len(errors), "error") + " recorded")
    if extra:
        summary += ", " + ", ".join(extra)
    many = len(sessions) > 1
    header = "| Step |" + (" Session |" if many else "") + " Turn | Started (UTC) | Exit code | Result |"
    align = "|---|" + ("---|" if many else "") + "---|---|---|---|"
    rows = []
    for session, step in listed[:_MAX_FAILED]:
        if not step.call:
            result = "Error recorded"
        elif step.recovered:
            result = "Recovered on a later try"
        else:
            result = "**Still failing**"
        cells = [_step_name(step)]
        if many:
            cells.append(_code_cell(session.session_id))
        cells.extend([
            _turn_number(session.view, step),
            session.clock(step.start, seconds=True),
            _exit_code(session.view, step),
            result,
        ])
        rows.append("| " + " | ".join(cells) + " |")
    body = [header, align, *rows]
    if len(listed) > _MAX_FAILED:
        body.extend(["", f"And {plural(len(listed) - _MAX_FAILED, 'more failed step')}."])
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
    # One line per reason, however many sessions share it.
    reasons: dict[str, int] = {}
    for entry in unhealthy:
        lines = [str(text) for text in entry.get("limitations") or []]
        lines.extend(
            reason_sentence(str(code), "")
            for code in entry.get("reason_codes") or []
            if code != "provider_blind_spot"
        )
        if not lines:
            lines = [f"A session was graded {entry.get('status')}, with no reason recorded."]
        for line in dict.fromkeys(lines):
            reasons[line] = reasons.get(line, 0) + 1
    body = [lede, ""]
    for reason, count in list(reasons.items())[:_MAX_GAPS]:
        share = f" ({count} of {len(graded)} sessions)" if len(graded) > 1 else ""
        body.append(f"- {_cell(reason)}{share}")
    if len(reasons) > _MAX_GAPS:
        body.append(f"- and {plural(len(reasons) - _MAX_GAPS, 'more reason')}")
    return _details(summary, body)


def _cell(text: str) -> str:
    # Capture matrix text is fixed, but keep it from opening HTML or mentions.
    return text.replace("<", "&lt;").replace(">", "&gt;").replace("@", "&#64;")


def _mix(steps: Sequence[Step], limit: int = 3) -> str:
    counts = Counter(step.name for step in steps)
    return ", ".join(f"{_code_cell(name)} {count}" for name, count in counts.most_common(limit))


def _glance(sessions: list[_Session]) -> list[str]:
    turns = sum(1 for session in sessions for turn in session.view.turns if turn.prompted)
    calls = sum(1 for session in sessions for step in session.view.steps if step.call)
    noun = "sessions" if len(sessions) > 1 else "session"
    summary = f"The {noun}, at a glance: {plural(turns, 'turn')}, {plural(calls, 'tool call')}"
    body: list[str] = ["One row per turn: a prompt and the work after it."]
    for session in sessions[:_MAX_SESSIONS]:
        view = session.view
        rows = [
            turn for turn in view.turns
            if turn.prompted or any(step.kind != "session" for step in turn.steps)
        ]
        body.append("")
        if len(sessions) > 1:
            body.extend([f"**Session {_code(session.session_id)}**", ""])
        body.extend([
            "| Turn | Started (UTC) | Took | Tool calls | Most used | Failed |",
            "|---:|---|---:|---:|---|---:|",
        ])
        for turn in rows[:_MAX_TURNS]:
            tool_steps = turn.tool_steps
            failed = sum(1 for step in turn.failed_steps if step.call)
            calls_cell = str(len(tool_steps)) if session.stepped else _NOT_RECORDED
            body.append(
                f"| {turn.number if turn.number else 'start'} | {session.clock(turn.start)} "
                f"| {session.took(turn.duration)} | {calls_cell} | {_mix(tool_steps)} "
                f"| {failed if failed else ''} |"
            )
        if len(rows) > _MAX_TURNS:
            body.extend(["", f"And {plural(len(rows) - _MAX_TURNS, 'more turn')}."])
    if len(sessions) > _MAX_SESSIONS:
        body.extend(["", f"And {plural(len(sessions) - _MAX_SESSIONS, 'more session')}."])
    return _details(summary, body)


def _time(sessions: list[_Session]) -> list[str]:
    timed = [session for session in sessions if session.timed]
    if not timed:
        return []
    calls = [step for session in timed for step in session.view.steps if step.call]
    tool_time = sum(step.duration or 0.0 for step in calls)
    total = sum(session.view.duration for session in timed)
    slow = sorted(
        (
            (session, step)
            for session in timed
            for step in session.view.steps
            if step.duration and (step.call or step.kind in _FIXED_NAMES)
        ),
        key=lambda item: item[1].duration or 0.0,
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
    many = len(timed) > 1
    body.extend([
        "| Slowest steps |" + (" Session |" if many else "") + " Turn | Took |",
        "|---|" + ("---|" if many else "") + "---:|---:|",
    ])
    for session, step in slow:
        cells = [_step_name(step)] + ([_code_cell(session.session_id)] if many else [])
        cells.extend([_turn_number(session.view, step), fmt_duration(step.duration)])
        body.append("| " + " | ".join(cells) + " |")
    counts = Counter(step.name for step in calls)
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
    with no events, or whose events cannot be read as a trace, is left out,
    and one read from a checkpoint with no transcript gets only its lead.
    """
    sessions = _sessions(assessed, session_ids)
    health = {
        str(entry.get("session_id")): entry
        for entry in health_sessions
        if isinstance(entry, Mapping)
    }
    blocks = _gaps(health_sessions)
    stepped = [session for session in sessions if session.stepped]
    if not sessions:
        return [], blocks
    if not stepped:
        return _lead(sessions, health), blocks
    return (
        _lead(sessions, health),
        _failures(stepped) + blocks + _glance(stepped) + _time(stepped),
    )


__all__ = ["insight_lines"]
