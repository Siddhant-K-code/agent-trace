"""Find the changes a session made to the files that control its capture.

Hooks run from config files the agent can write. ``audit`` and ``review``
report each change to one of them as ``capture_config_changed``, with the path
and the event that made it. The files are
:data:`agent_trace.sensitive_paths.CAPTURE_CONFIG_PATTERNS`, at any depth.

A change is an edit tool call, a file write event, or a shell command form
:func:`agent_trace.shell_split.changed_paths` reads. A command that removes or
moves away a whole folder of these files is one change, with the folder as its
path. An edit whose recorded result says it failed is not a change. Only the
recorded events are read, never the files. Unreadable events are skipped, as in
:mod:`agent_trace.own_scripts`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .event_data import event_id_of
from .masked_exit import call_command
from .models import TraceEvent
from .own_scripts import edits_by_event, readable_events
from .pr_comment import _is_apply_patch
from .sensitive_paths import is_capture_config_folder, is_capture_config_path
from .session_paths import is_shell_call, normalise_path, resolve_path, session_cwd
from .shell_split import ChangedPath, changed_paths


@dataclass(frozen=True)
class CaptureConfigChange:
    """One change to a file that controls capture, or to a folder of them.

    The index is 0-based.
    """

    path: str
    event_index: int
    event_id: str


def _config_path(change: ChangedPath, cwd: str) -> str:
    """Return the capture config that *change* is about, or "".

    Matched as a full path: the session may have started in .claude.
    """
    path = resolve_path(change.path, cwd)
    if is_capture_config_path(path):
        return change.path
    if is_capture_config_folder(path):
        if change.removed:
            return change.path
        if is_capture_config_path(resolve_path(change.inside, cwd)):
            return change.inside
    return ""


def capture_config_changes(events: Sequence[TraceEvent]) -> list[CaptureConfigChange]:
    """Return the changes in the recorded order, one per event and path."""
    positions = readable_events(events)
    events = [events[position] for position in positions]
    cwd = session_cwd(events)
    edits = edits_by_event(events)
    changes: dict[tuple[int, str], CaptureConfigChange] = {}
    for index, event in enumerate(events):
        found = [ChangedPath(path) for path in edits.get(index, ())]
        if is_shell_call(event) and not _is_apply_patch(event):
            found.extend(changed_paths(call_command(event)))
        for change in found:
            path = _config_path(change, cwd)
            if path:
                shown = normalise_path(path, cwd)
                changes[index, shown] = CaptureConfigChange(
                    path=shown, event_index=positions[index], event_id=event_id_of(event),
                )
    return list(changes.values())


__all__ = ["CaptureConfigChange", "capture_config_changes"]
