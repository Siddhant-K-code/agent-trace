"""Find the changes a session made to the files that control its capture.

Hooks run from config files the agent can write. ``audit`` and ``review``
report each change to one of them as ``capture_config_changed``, with the path
and the event that made it. The files are
:data:`agent_trace.sensitive_paths.CAPTURE_CONFIG_PATTERNS`, at any depth.

A change is an edit tool call, a file write event, or a shell command form
:func:`agent_trace.shell_split.changed_files` reads. An edit whose recorded
result says it failed is not a change. Only the recorded events are read, never
the files. Unreadable events are skipped, as in :mod:`agent_trace.own_scripts`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .event_data import event_id_of
from .masked_exit import call_command
from .models import TraceEvent
from .own_scripts import edits_by_event, readable_events
from .pr_comment import _is_apply_patch
from .sensitive_paths import is_capture_config_path
from .session_paths import is_shell_call, normalise_path, resolve_path, session_cwd
from .shell_split import changed_files


@dataclass(frozen=True)
class CaptureConfigChange:
    """One change to a file that controls capture. The index is 0-based."""

    path: str
    event_index: int
    event_id: str


def capture_config_changes(events: Sequence[TraceEvent]) -> list[CaptureConfigChange]:
    """Return the changes in the recorded order, one per event and path."""
    positions = readable_events(events)
    events = [events[position] for position in positions]
    cwd = session_cwd(events)
    edits = edits_by_event(events)
    changes: dict[tuple[int, str], CaptureConfigChange] = {}
    for index, event in enumerate(events):
        paths = list(edits.get(index, ()))
        if is_shell_call(event) and not _is_apply_patch(event):
            paths.extend(changed_files(call_command(event)))
        for path in paths:
            # Matched as a full path: the session may have started in .claude.
            if is_capture_config_path(resolve_path(path, cwd)):
                shown = normalise_path(path, cwd)
                changes[index, shown] = CaptureConfigChange(
                    path=shown, event_index=positions[index], event_id=event_id_of(event),
                )
    return list(changes.values())


__all__ = ["CaptureConfigChange", "capture_config_changes"]
