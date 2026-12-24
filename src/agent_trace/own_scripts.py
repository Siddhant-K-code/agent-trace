"""Join the files a session wrote to the later shell calls that ran them.

``bash cleanup.sh`` says nothing about what ``cleanup.sh`` does. When the
session wrote that file itself, the write and the run are both recorded, and
this module links them. ``audit`` and ``review`` report each link as
``executed_own_script``.

A write is an edit tool call, a file write event, or a shell redirect or
``tee`` target. An edit whose recorded result says it failed is not a write. A
run is a command form :func:`agent_trace.shell_split.file_steps` reads. Only
the recorded events are read, never the files. An event whose data is not an
object or whose timestamp is not a time is skipped, so a session with one can
still be audited.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from .correlation import correlate_tool_events
from .event_data import event_id_of, is_edit, parent_id_of
from .masked_exit import call_command
from .models import EventType, TraceEvent, usable_time
from .pr_comment import _is_apply_patch, _patch_refused, _patch_targets, _path_from_event
from .session_paths import is_shell_call, normalise_path, session_cwd
from .shell_split import file_steps


@dataclass(frozen=True)
class OwnScriptRun:
    """One shell call that ran a file the session had written before.

    ``written_index`` is the session's first write of the file. ``changed``
    is true when another write changed the file between it and the run.
    Indexes are 0-based positions in the event list.
    """

    path: str
    written_index: int
    run_index: int
    written_event_id: str
    run_event_id: str
    changed: bool


def _edited_paths(event: TraceEvent) -> list[str]:
    if _is_apply_patch(event):
        return _patch_targets(event)
    path = _path_from_event(event) if is_edit(event) else ""
    return [path] if path else []


def readable_events(events: Sequence[TraceEvent]) -> list[int]:
    """Return the positions of the events with object data and a usable time."""
    return [
        position for position, event in enumerate(events)
        if isinstance(event.data, Mapping) and usable_time(event.timestamp) is not None
    ]


def edits_by_event(events: Sequence[TraceEvent]) -> dict[int, list[str]]:
    """Return the paths each edit call or file write event wrote, by index.

    An edit whose recorded result says it failed is left out.
    """
    refused = {
        call for result, call in correlate_tool_events(events).outcome_calls.items()
        if _patch_refused(events[result])
    }
    calls = {
        event_id_of(event) for event in events
        if event.event_type == EventType.TOOL_CALL and is_edit(event)
    } - {""}
    edits: dict[int, list[str]] = {}
    for index, event in enumerate(events):
        # A file write event under an edit call is that same write again.
        repeated = event.event_type == EventType.FILE_WRITE and parent_id_of(event) in calls
        if index not in refused and not repeated:
            edits[index] = _edited_paths(event)
    return edits


def _steps(events: Sequence[TraceEvent], cwd: str) -> Iterator[tuple[int, str, str]]:
    """Yield ``(event index, "write" or "run", path)`` in the recorded order."""
    edits = edits_by_event(events)
    for index, event in enumerate(events):
        for path in edits.get(index, ()):
            yield index, "write", normalise_path(path, cwd)
        if is_shell_call(event) and not _is_apply_patch(event):
            for kind, path in file_steps(call_command(event)):
                yield index, kind, normalise_path(path, cwd)


def own_script_runs(events: Sequence[TraceEvent]) -> list[OwnScriptRun]:
    """Return each run of a file the session wrote earlier, in run order."""
    positions = readable_events(events)
    events = [events[position] for position in positions]
    writes: dict[str, list[int]] = {}
    runs: dict[tuple[str, int], OwnScriptRun] = {}
    for index, kind, path in _steps(events, session_cwd(events)):
        if kind == "write":
            writes.setdefault(path, []).append(index)
        elif path in writes and (path, index) not in runs:
            first = writes[path][0]
            runs[path, index] = OwnScriptRun(
                path=path,
                written_index=positions[first],
                run_index=positions[index],
                written_event_id=event_id_of(events[first]),
                run_event_id=event_id_of(events[index]),
                changed=len(writes[path]) > 1,
            )
    return list(runs.values())


__all__ = ["OwnScriptRun", "edits_by_event", "own_script_runs", "readable_events"]
