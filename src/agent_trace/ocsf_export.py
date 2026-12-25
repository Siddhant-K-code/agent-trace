"""Write what an agent did in a session as OCSF events, one JSON object per line.

``agent-strace export --format ocsf`` maps a session to the Open Cybersecurity
Schema Framework, version :data:`OCSF_VERSION`, so a SIEM can apply the rules
it has for other sources:

- A shell command is a Process Activity (1007) with the activity Launch.
- A file read, write, edit or delete is a File System Activity (1001). A
  patch that changes three files gives three records.
- Any other tool call, such as an MCP tool or a web fetch, is an API Activity
  (6003).

A tool call and its result are one record: the result adds the status, the
exit code and the error text to the record of its call. Prompts, model
requests, session boundaries and other events have no record. They are
counted in :class:`ExportSummary`.

Nothing is invented. ``status_id`` is there only when the trace recorded a
failure, a success or an exit code. The user is there only when the session
has explicit attribution, never from the OS user. A command has no PID in a
trace, and OCSF wants a process to have an identifier, so ``process.uid`` is
the ID of the call. OCSF also requires a device, or a source endpoint for an
API Activity. It is the recorded host, and is named ``unknown`` without one.
A subagent's call has the subagent's ID as ``ai_agent.instance_uid``.

Text is written as stored, after agent-strace's redaction.
"""

from __future__ import annotations

import ntpath
import posixpath
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import __version__
from .correlation import correlate_tool_events
from .event_data import (
    PATCH_TEXT_KEYS,
    edited_paths,
    event_arguments,
    event_id_of,
    event_paths,
    is_edit,
    is_editor_view,
    str_field,
    tool_arguments,
)
from .failures import ERROR_MESSAGE_LIMIT, error_text
from .models import (
    EventType,
    SessionMeta,
    TraceEvent,
    finite_json_dumps,
    usable_object,
    usable_text,
    usable_time,
)
from .otlp import provider_name
from .pairing import event_model
from .read_context import FILE_READ_TOOLS, WEB_FETCH_TOOLS
from .session_paths import (
    absolute_cwd,
    command_text,
    is_shell_call,
    resolve_path,
    session_cwd,
)
from .team_report import session_engineer_attribution

OCSF_VERSION = "1.10.0"
# ai_operation adds ai_agent and ai_capability, host adds actor and device.
PROFILES = ("ai_operation", "host")

_FILE, _PROCESS, _API = 1001, 1007, 6003
# class_uid: (class name, category name). The category is the first digit.
_CLASSES = {
    _FILE: ("File System Activity", "System Activity"),
    _PROCESS: ("Process Activity", "System Activity"),
    _API: ("API Activity", "Application Activity"),
}
_CREATE, _READ, _UPDATE, _DELETE, _RENAME = 1, 2, 3, 4, 5
_FILE_ACTIVITIES = {
    _CREATE: "Create", _READ: "Read", _UPDATE: "Update", _DELETE: "Delete", _RENAME: "Rename",
}
_LAUNCH = 1
_OTHER = 99

# Claude Code tools whose ``command`` is a slash command.
_SLASH_COMMAND_TOOLS = frozenset({"skill", "slashcommand"})
_PATCH_FILE = re.compile(r"\*\*\* (Add|Update|Delete) File: (.*)")
_PATCH_MOVE = re.compile(r"\*\*\* Move to: (.*)")
_PATCH_ACTIVITIES = {"add": _CREATE, "update": _UPDATE, "delete": _DELETE}
_MCP_TOOL = re.compile(r"mcp__(.+?)__(.+)")
# OCSF's hostname_t.
_HOSTNAME = re.compile(
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)*[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
)


@dataclass
class ExportSummary:
    """What :func:`session_to_ocsf` wrote and left out."""

    records: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)

    def line(self) -> str:
        """Return the summary as one line for stderr."""
        written = ", ".join(f"{count} {name}" for name, count in sorted(self.records.items()))
        total = self.records.total()
        text = f"OCSF {OCSF_VERSION}: {total} record{'' if total == 1 else 's'}"
        if written:
            text += f" ({written})"
        if self.skipped:
            text += "; events without a record: " + ", ".join(
                f"{count} {name}" for name, count in sorted(self.skipped.items())
            )
        return text


def _host(meta: SessionMeta) -> dict[str, Any]:
    name = usable_text(usable_object(meta.attribution).get("hostname")).strip()
    if not name:
        return {"name": "unknown"}
    # --anonymize writes <hostname>, which hostname_t does not allow.
    return {"hostname": name} if _HOSTNAME.fullmatch(name) else {"name": name}


def _actor(meta: SessionMeta, session_id: str, user_name: str) -> dict[str, Any]:
    session: dict[str, Any] = {"uid": session_id}
    started = usable_time(meta.started_at)
    if started is not None:
        session["created_time"] = round(started * 1000)
    actor: dict[str, Any] = {"session": session}
    agent = usable_text(meta.agent_name).strip()
    if agent:
        actor["application"] = {"name": agent}
    identifier, confidence = session_engineer_attribution(meta)
    if confidence == "explicit":
        actor["user"] = {"name": user_name or identifier}
    return actor


def _agent(
    meta: SessionMeta, session_id: str, model: str, subagent_id: str,
) -> dict[str, Any]:
    agent: dict[str, Any] = {
        "name": usable_text(meta.agent_name).strip() or "unknown",
        "instance_uid": subagent_id or usable_text(meta.conversation_id) or session_id,
    }
    version = usable_text(usable_object(meta.attribution).get("agent_version")).strip()
    if version:
        agent["version"] = version
    if model:
        agent["ai_model"] = {"name": model, "ai_provider": provider_name(meta, model)}
    return agent


def _capability(tool: str) -> dict[str, Any]:
    """Return the tool as an ``ai_capability``; the source only for an MCP tool."""
    match = _MCP_TOOL.fullmatch(tool)
    if match is None:
        return {"name": tool, "type_id": 1}
    return {"name": match[2], "type_id": 1, "source_id": 1, "service": {"name": match[1]}}


def _file(path: str, cwd: str) -> dict[str, Any]:
    full = resolve_path(path, cwd)
    module = ntpath if ntpath.splitdrive(full)[0] else posixpath
    return {"name": module.basename(full.rstrip("/\\")) or full, "path": full, "type_id": 0}


def _patch_changes(event: TraceEvent) -> dict[str, tuple[int, str]]:
    """Return ``{path: (activity, path it moves to or "")}`` for an ``apply_patch`` call."""
    args, raw = tool_arguments(event)
    changes: dict[str, tuple[int, str]] = {}
    for text in (raw, *(args.get(key) for key in PATCH_TEXT_KEYS)):
        path = ""
        for line in text.splitlines() if isinstance(text, str) else ():
            if match := _PATCH_FILE.fullmatch(line):
                path = match[2].strip()
                changes[path] = (_PATCH_ACTIVITIES[match[1].lower()], "")
            elif path and (match := _PATCH_MOVE.fullmatch(line)):
                changes[path] = (_RENAME, match[1].strip())
    recorded = args.get("changes")
    if isinstance(recorded, Mapping):
        entries = list(recorded.items())
    elif isinstance(recorded, list):
        entries = [(item.get("path"), item) for item in recorded if isinstance(item, Mapping)]
    else:
        entries = []
    for path, change in entries:
        if isinstance(path, str) and isinstance(change, Mapping):
            changes[path.strip()] = _recorded_change(change)
    return changes


def _recorded_change(change: Mapping[str, Any]) -> tuple[int, str]:
    """Read one entry of a Codex ``changes`` argument.

    A rollout file has ``{"type": "update", "move_path": null}`` or
    ``{"update": {"move_path": null}}``. An app-server item has
    ``{"kind": {"type": "update", "move_path": null}}``.
    """
    kind = change.get("kind")
    detail = kind if isinstance(kind, Mapping) else change
    name = kind if isinstance(kind, str) else detail.get("type")
    for key in _PATCH_ACTIVITIES:
        if isinstance(detail.get(key), Mapping):
            name, detail = key, detail[key]
            break
    moved = detail.get("move_path")
    if isinstance(moved, str) and moved.strip():
        return _RENAME, moved.strip()
    return _PATCH_ACTIVITIES.get(name if isinstance(name, str) else "", _UPDATE), ""


def _file_actions(event: TraceEvent) -> list[tuple[int, str, str]]:
    """Return ``(activity, path, path it moves to)`` for each file an event names.

    The list is empty for an event that is not a file read or edit, or that
    names no file.
    """
    if event.event_type == EventType.FILE_READ:
        return [(_READ, path, "") for path in event_paths(event)[:1]]
    tool = str_field(event.data, "tool_name").strip().lower()
    if is_edit(event):
        if tool == "apply_patch":
            changes = _patch_changes(event)
            targets = {moved_to for _, moved_to in changes.values()}
            actions = []
            for path in edited_paths(event):
                if path not in targets:
                    activity, moved_to = changes.get(path, (_UPDATE, ""))
                    actions.append((activity, path, moved_to))
            return actions
        activity = {"create": _CREATE, "delete_file": _DELETE}.get(tool, _UPDATE)
        if event_arguments(event).get("command") == "create":
            activity = _CREATE
        return [(activity, path, "") for path in edited_paths(event)[:1]]
    if tool in FILE_READ_TOOLS or is_editor_view(event):
        return [(_READ, path, "") for path in event_paths(event)[:1]]
    return []


def _runs_command(event: TraceEvent) -> bool:
    """Return True for a shell call, not for another tool with a ``command`` argument.

    An edit without a path, an editor's ``view``, a slash command such as
    ``/review`` and an MCP tool start no process that the trace knows of.
    """
    tool = str_field(event.data, "tool_name").strip().lower()
    if (
        is_edit(event) or is_editor_view(event) or tool in _SLASH_COMMAND_TOOLS
        or _MCP_TOOL.fullmatch(tool)
    ):
        return False
    return is_shell_call(event)


class _Builder:
    def __init__(
        self, events: Sequence[TraceEvent], meta: SessionMeta, session_id: str, user_name: str,
    ) -> None:
        self.events = events
        self.meta = meta
        self.user_name = user_name
        self.session_id = session_id
        self.summary = ExportSummary()
        self.model = ""
        self.cwd = absolute_cwd(session_cwd(events)) or absolute_cwd(
            usable_object(meta.attribution).get("working_dir")
        )
        self.outcomes = {
            call: events[result]
            for result, call in correlate_tool_events(events).outcome_calls.items()
        }

    def records(self) -> Iterator[dict[str, Any]]:
        matched = {id(event) for event in self.outcomes.values()}
        for position, event in enumerate(self.events):
            self.model = event_model(event.data) or self.model
            if event.event_type in (EventType.TOOL_CALL, EventType.FILE_READ, EventType.FILE_WRITE):
                yield from self._action(position, event)
            elif id(event) not in matched:
                self.summary.skipped[event.event_type.value] += 1

    def _action(self, position: int, event: TraceEvent) -> Iterator[dict[str, Any]]:
        files = _file_actions(event)
        if files:
            for number, (activity, path, moved_to) in enumerate(files, 1):
                record = self._record(
                    position, event, _FILE, activity, _FILE_ACTIVITIES[activity], number,
                )
                record["file"] = _file(path, self._cwd(event))
                if moved_to:
                    record["file_result"] = _file(moved_to, self._cwd(event))
                yield record
        elif event.event_type != EventType.TOOL_CALL:
            self.summary.skipped[event.event_type.value] += 1
        elif _runs_command(event):
            yield self._process(position, event)
        else:
            yield self._api(position, event)

    def _cwd(self, event: TraceEvent) -> str:
        args = event_arguments(event)
        for value in (args.get("cwd"), args.get("workdir"), event.data.get("cwd")):
            if absolute_cwd(value):
                return str(value)
        return self.cwd

    def _process(self, position: int, event: TraceEvent) -> dict[str, Any]:
        record = self._record(position, event, _PROCESS, _LAUNCH, "Launch")
        process: dict[str, Any] = {
            "uid": event_id_of(event) or f"{self.session_id}:{position}",
        }
        command = command_text(event)
        if command:
            process["cmd_line"] = command
        cwd = self._cwd(event)
        if cwd:
            process["working_directory"] = cwd
        record["process"] = process
        outcome = self.outcomes.get(position)
        exit_code = outcome.data.get("exit_code") if outcome else None
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            record["exit_code"] = exit_code
        return record

    def _api(self, position: int, event: TraceEvent) -> dict[str, Any]:
        record = self._record(position, event, _API, _OTHER, "Call")
        tool = str_field(event.data, "tool_name").strip() or "unknown"
        capability = _capability(tool)
        api: dict[str, Any] = {
            "operation": capability["name"],
            "request": {"uid": event_id_of(event) or f"{self.session_id}:{position}"},
        }
        args = event_arguments(event)
        if args:
            api["request"]["data"] = dict(args)
        if "service" in capability:
            api["service"] = capability["service"]
        record["api"] = api
        record["src_endpoint"] = _host(self.meta)
        url = args.get("url")
        if tool.lower() in WEB_FETCH_TOOLS and isinstance(url, str) and url:
            record["http_request"] = {"url": {"url_string": url}}
        return record

    def _record(
        self, position: int, event: TraceEvent, class_uid: int,
        activity_id: int, activity: str, number: int = 1,
    ) -> dict[str, Any]:
        class_name, category = _CLASSES[class_uid]
        self.summary.records[class_name] += 1
        event_id = event_id_of(event)
        uid = f"{self.session_id}:{event_id or position}"
        metadata: dict[str, Any] = {
            "version": OCSF_VERSION,
            "profiles": list(PROFILES),
            "product": {"name": "agent-strace", "version": __version__},
            "uid": uid if number == 1 else f"{uid}:{number}",
            "correlation_uid": self.session_id,
            "sequence": position + 1,
        }
        if event_id:
            metadata["original_event_uid"] = event_id
        if usable_text(self.meta.tenant_id):
            metadata["tenant_uid"] = self.meta.tenant_id
        if usable_text(event.prev_hash):
            metadata["tags"] = [{"name": "agent_strace.previous_hash", "value": event.prev_hash}]
        record: dict[str, Any] = {
            "class_uid": class_uid,
            "class_name": class_name,
            "category_uid": class_uid // 1000,
            "category_name": category,
            "activity_id": activity_id,
            "activity_name": activity,
            "type_uid": class_uid * 100 + activity_id,
            "type_name": f"{class_name}: {activity if activity_id != _OTHER else 'Other'}",
            "severity_id": 1,
            "severity": "Informational",
            "time": round(event.timestamp * 1000),
            "metadata": metadata,
            "actor": _actor(self.meta, self.session_id, self.user_name),
            "device": {**_host(self.meta), "type_id": 0},
            "ai_agent": _agent(
                self.meta, self.session_id, self.model, str_field(event.data, "agent_id"),
            ),
        }
        tool = str_field(event.data, "tool_name").strip()
        if tool:
            record["ai_capability"] = _capability(tool)
        record.update(_status(self.outcomes.get(position)))
        return record


def _status(outcome: TraceEvent | None) -> dict[str, Any]:
    if outcome is None:
        return {}
    data = outcome.data
    exit_code = data.get("exit_code")
    exited = isinstance(exit_code, int) and not isinstance(exit_code, bool)
    if (
        outcome.event_type == EventType.ERROR
        or data.get("is_error") is True
        or data.get("success") is False
        or (exited and exit_code != 0)
    ):
        text = error_text(data.get("error")) or error_text(data.get("message"))
        status: dict[str, Any] = {"status_id": 2, "status": "Failure"}
        if text:
            status["status_detail"] = text[:ERROR_MESSAGE_LIMIT]
        return status
    if exited or data.get("is_error") is False or data.get("success") is True:
        return {"status_id": 1, "status": "Success"}
    return {}


def session_to_ocsf(
    events: Sequence[TraceEvent], meta: SessionMeta, *, session_id: str, user_name: str = "",
) -> tuple[list[dict[str, Any]], ExportSummary]:
    """Return the session's OCSF records, in trace order, and what was left out.

    Each event's data must be an object and each timestamp usable. The CLI
    checks both before it calls this. An anonymized export passes the
    ``user_name`` to write instead of the attributed user's.
    """
    builder = _Builder(events, meta, session_id, user_name)
    return list(builder.records()), builder.summary


def ocsf_lines(records: Sequence[Mapping[str, Any]]) -> str:
    """Return ``records`` as JSON lines."""
    return "".join(finite_json_dumps(record) + "\n" for record in records)
