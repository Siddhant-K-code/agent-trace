"""Which events of a session wrote files, and which files they wrote.

lint's ``no-output`` rule, the modified files of ``compaction``, the
modified files of ``team-report`` and the files ``oncall`` lists read writes
here, so the four agree on which calls write and which files those calls
name. The definition is the one :mod:`agent_trace.event_data` shares:

- :func:`~agent_trace.event_data.is_edit` decides whether a call writes, so
  an EDIT_TOOLS tool such as ``Write``, ``Edit``, ``NotebookEdit``,
  ``write_file`` or ``apply_patch`` writes, and a text editor call writes
  unless its command is ``view``;
- :func:`~agent_trace.event_data.event_paths` and
  :func:`~agent_trace.event_data.patch_targets` name the files;
- a patch call whose result says it failed or was declined wrote nothing,
  as in review's file activity (see :func:`failed_patches`);
- a call whose ``dryRun`` argument is true wrote nothing, as in blame and
  cognitive-debt (see :func:`is_dry_run`).

The tool name is stripped and lower-cased, and an MCP tool counts as its
last part when that part is a write tool (see :func:`write_tool_name`).

Review's file activity, :func:`agent_trace.pr_comment._file_activity`, keeps
its own rule.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from .correlation import correlate_tool_events
from .event_data import EDIT_TOOLS, PATCH_TOOLS, edited_paths, is_edit, str_field, tool_arguments
from .models import EventType, TraceEvent

# Write tools that still count as the last part of an MCP tool name, such as
# mcp__filesystem__write_file or mcp__editor__str_replace_editor. The six
# words left out are too common in other MCP tools to count there. Unlike
# audit and cognitive-debt, which count only names with an underscore,
# MultiEdit and NotebookEdit count here too.
MCP_WRITE_TOOLS = EDIT_TOOLS - {"create", "edit", "insert", "patch", "replace", "write"}

# The event types whose data session_writes reads keys from: calls and file
# write events, and, in a session with a patch call, the results and errors
# that correlation links to calls (see write_data_event_types).
WRITE_DATA_EVENT_TYPES = frozenset({EventType.TOOL_CALL, EventType.FILE_WRITE})
PATCH_RESULT_DATA_EVENT_TYPES = frozenset({EventType.TOOL_RESULT, EventType.ERROR})


def write_tool_name(event: TraceEvent) -> str:
    """Return the name that decides whether a tool call writes.

    It is the call's ``tool_name``, stripped and lower-cased. An MCP tool,
    ``mcp__<server>__<tool>``, counts as its last part when that part is an
    MCP_WRITE_TOOLS tool. Any other name stays as it is.
    """
    name = str_field(event.data, "tool_name", "").strip().lower()
    if name.startswith("mcp__") and "__" in name[5:]:
        last = name.split("__")[-1]
        if last in MCP_WRITE_TOOLS:
            return last
    return name


def is_dry_run(event: TraceEvent) -> bool:
    """Return True for a tool call whose ``dryRun`` argument is true, such as
    the MCP filesystem server's ``edit_file`` preview. It changes no file, as
    blame and cognitive-debt read it."""
    return (
        event.event_type == EventType.TOOL_CALL
        and isinstance(event.data, Mapping)
        and tool_arguments(event)[0].get("dryRun") is True
    )


def writes_files(event: TraceEvent) -> bool:
    """Return True if *event* writes files, whether or not it names them.

    A FILE_WRITE event writes. A tool call writes when
    :func:`~agent_trace.event_data.is_edit` counts it under
    :func:`write_tool_name`, unless it is a dry run (see :func:`is_dry_run`).
    Shell commands never count.
    """
    if event.event_type == EventType.FILE_WRITE:
        return True
    if event.event_type != EventType.TOOL_CALL or not isinstance(event.data, Mapping):
        return False
    return is_edit(event, write_tool_name(event)) and not is_dry_run(event)


def written_paths(event: TraceEvent) -> list[str]:
    """Return the files *event* writes, in order, once each.

    A patch call, a PATCH_TOOLS tool such as ``apply_patch`` or OpenCode's
    ``patch``, writes each file its patch names, stripped (see
    :func:`~agent_trace.event_data.patch_targets`). Any other call that
    :func:`writes_files` counts writes each file its PATH_KEYS arguments
    name, and a FILE_WRITE event its ``path``, ``file_path`` or ``uri``, as
    stored (see :func:`~agent_trace.event_data.event_paths`). That is
    :func:`~agent_trace.event_data.edited_paths` under :func:`write_tool_name`.
    Whether a patch applied is left to :func:`failed_patches`.
    """
    if not writes_files(event):
        return []
    name = write_tool_name(event) if event.event_type == EventType.TOOL_CALL else None
    return edited_paths(event, name)


def is_patch_call(event: TraceEvent) -> bool:
    """Return True for a tool call whose :func:`write_tool_name` is a PATCH_TOOLS tool."""
    return (
        event.event_type == EventType.TOOL_CALL
        and isinstance(event.data, Mapping)
        and write_tool_name(event) in PATCH_TOOLS
    )


def patch_refused(result: TraceEvent) -> bool:
    """True when a patch result says it failed or was declined, and nothing
    in it says it applied."""
    data = result.data
    code = data.get("exit_code")
    code = code if isinstance(code, int) and not isinstance(code, bool) else None
    passed = data.get("success") is True or data.get("ok") is True or code == 0
    refused = (
        result.event_type == EventType.ERROR
        or data.get("is_error") is True
        or data.get("declined") is True
        or data.get("success") is False
        or data.get("ok") is False
        or (code is not None and code != 0)
    )
    return refused and not passed


def failed_patches(events: Sequence[TraceEvent]) -> set[int]:
    """Return the indexes of the patch calls that wrote nothing.

    A patch call (see :func:`is_patch_call`) wrote nothing when its one
    correlated result (see
    :func:`~agent_trace.correlation.correlate_tool_events`) says it failed or
    was declined (see :func:`patch_refused`), as review's file activity reads
    it. A call with no result, or with more than one, counts as applied. A
    session with no patch call reads no results, so their data need not be
    objects there (see :func:`write_data_event_types`).
    """
    if not any(map(is_patch_call, events)):
        return set()
    correlation = correlate_tool_events(events)
    return {
        call for result, call in correlation.outcome_calls.items()
        if is_patch_call(events[call]) and patch_refused(events[result])
    }


def write_data_event_types(events: Sequence[TraceEvent]) -> frozenset[EventType]:
    """Return the event types whose data :func:`session_writes` reads in *events*.

    That is WRITE_DATA_EVENT_TYPES, and also PATCH_RESULT_DATA_EVENT_TYPES
    when a call is a patch call, since :func:`failed_patches` then reads the
    results and errors. A caller refuses a session whose events of these
    types have data that is not an object, with the check in
    :mod:`agent_trace.event_data`, before it calls :func:`session_writes`.
    """
    if any(map(is_patch_call, events)):
        return WRITE_DATA_EVENT_TYPES | PATCH_RESULT_DATA_EVENT_TYPES
    return WRITE_DATA_EVENT_TYPES


def session_writes(events: Sequence[TraceEvent]) -> dict[int, list[str]]:
    """Return the events of a session that wrote files, and the files each wrote.

    The keys are the indexes, in order, of the events :func:`writes_files`
    counts, without the patch calls :func:`failed_patches` finds. Each value
    is :func:`written_paths` for that event, which is empty for a write call
    that names no file.
    """
    failed = failed_patches(events)
    return {
        index: written_paths(event)
        for index, event in enumerate(events)
        if index not in failed and writes_files(event)
    }
