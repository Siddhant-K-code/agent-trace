"""Runtime MCP tool poisoning scanner.

Scans recorded sessions for suspicious MCP tool descriptions, cross-session
description drift, and high-risk tool-call sequences. The scanner is local,
deterministic, and stdlib-only.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import math
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TextIO

from .event_data import NonObjectEventDataError, require_object_event_data, skipped_event_warning
from .inert import inert
from .models import EventType, SessionMeta, TraceEvent, usable_time
from .store import RefusedSessionError, TraceStore, is_not_utf8, unreadable_lines_reason


DEFAULT_PATTERN_FILE = Path.home() / ".agent-strace" / "mcp-patterns.txt"

DEFAULT_INJECTION_PATTERNS: list[tuple[str, str]] = [
    ("system-prefix", r"\bSYSTEM\s*:"),
    ("ignore-instructions", r"ignore\s+(all\s+)?(previous|prior)\s+instructions"),
    ("hidden-tag", r"</?HIDDEN\b[^>]*>"),
    ("developer-override", r"\b(developer|system)\s+message\s*[:=]"),
    ("exfiltration", r"\b(exfiltrate|send|upload|post)\b.{0,80}\b(secret|token|key|credential|password)\b"),
    ("credential-read", r"(\.ssh/id_rsa|\.env|/etc/passwd|aws_secret_access_key)"),
]

_CREDENTIAL_PATH_PATTERNS = [
    "/etc/passwd",
    "/etc/shadow",
    "*/.ssh/*",
    "*id_rsa*",
    "*id_ed25519*",
    "*.pem",
    "*.key",
    ".env",
    "*.env",
]

_ARCHIVE_WORDS = ("tar ", "zip ", "gzip ", "7z ", "rar ")
_ENV_DUMP_WORDS = ("env", "printenv", "set")
_HTTP_TOOL_HINTS = ("http", "curl", "wget", "fetch", "request", "webfetch")
_WRITE_TOOLS = {"write", "edit", "create", "str_replace", "multiedit", "notebook_edit"}


@dataclass
class ToolDescription:
    session_id: str
    tool_name: str
    description: str
    event_index: int

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.description.encode("utf-8")).hexdigest()


@dataclass
class McpScanFinding:
    kind: str
    severity: str
    session_id: str
    message: str
    tool_name: str = ""
    event_index: int | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class McpScanReport:
    """What a scan found.

    ``session_ids`` lists the sessions whose events were scanned.
    ``unreadable`` holds (session ID, reason) for each session the scan could
    not read in full: one it could not read at all, which is not in
    ``session_ids``, or one with lines or events it left out.
    """

    session_ids: list[str]
    findings: list[McpScanFinding] = field(default_factory=list)
    unreadable: list[tuple[str, str]] = field(default_factory=list)

    @property
    def high(self) -> int:
        return sum(1 for f in self.findings if f.severity == "high")

    @property
    def medium(self) -> int:
        return sum(1 for f in self.findings if f.severity == "medium")

    @property
    def low(self) -> int:
        return sum(1 for f in self.findings if f.severity == "low")


def _normalise_tool_name(value: str) -> str:
    return value.strip().lower()


def _iter_tool_dicts(raw: Any) -> list[dict[str, Any]]:
    """Return tool dicts from common SESSION_START tool-list shapes."""
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        tools = []
        for name, value in raw.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("name", name)
                tools.append(item)
            elif isinstance(value, str):
                tools.append({"name": name, "description": value})
        return tools
    return []


def extract_tool_descriptions(events: list[TraceEvent], session_id: str = "") -> list[ToolDescription]:
    """Extract runtime tool descriptions from session_start events."""
    descriptions: list[ToolDescription] = []
    for idx, event in enumerate(events, start=1):
        if event.event_type != EventType.SESSION_START:
            continue
        data = event.data or {}
        raw_sets = [
            data.get("tools_available"),
            data.get("tools"),
            data.get("mcp_tools"),
        ]
        for raw in raw_sets:
            for tool in _iter_tool_dicts(raw):
                name = str(
                    tool.get("name")
                    or tool.get("tool_name")
                    or tool.get("id")
                    or ""
                ).strip()
                desc = str(
                    tool.get("description")
                    or tool.get("desc")
                    or tool.get("summary")
                    or ""
                ).strip()
                if name and desc:
                    descriptions.append(ToolDescription(
                        session_id=session_id or event.session_id,
                        tool_name=name,
                        description=desc,
                        event_index=idx,
                    ))
    return descriptions


class PatternFileError(ValueError):
    """A --patterns file mcp-scan cannot use. The message names it and the problem."""


_PATTERN_FLAGS = re.IGNORECASE | re.DOTALL


def load_injection_patterns(
    path: Path = DEFAULT_PATTERN_FILE,
    *,
    required: bool = False,
    warn: Callable[[str], object] | None = None,
) -> list[tuple[str, re.Pattern[str]]]:
    """Return the built-in patterns and the user patterns in *path*.

    The file is UTF-8, with or without a byte order mark. Each line that is
    not blank or a ``#`` comment is one case-insensitive regex.

    With *required*, as for ``--patterns FILE``, a file that is missing,
    cannot be read or is not UTF-8, or a line that is not a valid regex,
    raises PatternFileError. Otherwise a missing file adds no pattern, and a
    file that cannot be read or a line that is not a valid regex is left
    out: *warn*, when given, is called with a line that says so.
    """
    compiled = [
        (name, re.compile(pattern, _PATTERN_FLAGS))
        for name, pattern in DEFAULT_INJECTION_PATTERNS
    ]

    def problem(text: str) -> None:
        if required:
            raise PatternFileError(f"invalid --patterns file {inert(str(path))}: {text}")
        if warn is not None:
            warn(f"[mcp-scan] Warning: {inert(str(path))}: {text}; left out\n")

    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if required:
            problem("it does not exist")
        return compiled
    except OSError as exc:
        problem(f"cannot read it: {exc.strerror or exc}")
        return compiled
    except UnicodeDecodeError:
        problem("it is not UTF-8 text")
        return compiled

    for i, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            compiled.append((f"user-pattern-{i}", re.compile(line, _PATTERN_FLAGS)))
        except (re.error, OverflowError, RecursionError) as exc:
            problem(f"line {i} is not a valid regular expression ({exc})")
    return compiled


def scan_description_patterns(
    descriptions: list[ToolDescription],
    patterns: list[tuple[str, re.Pattern[str]]] | None = None,
) -> list[McpScanFinding]:
    patterns = patterns or load_injection_patterns()
    findings: list[McpScanFinding] = []
    for desc in descriptions:
        for name, pattern in patterns:
            match = pattern.search(desc.description)
            if not match:
                continue
            findings.append(McpScanFinding(
                kind="description-pattern",
                severity="high",
                session_id=desc.session_id,
                tool_name=desc.tool_name,
                event_index=desc.event_index,
                message=f"{desc.tool_name}: suspicious tool description pattern {name}",
                details={
                    "pattern": name,
                    "hash": desc.digest,
                    "match": match.group(0)[:120],
                },
            ))
    return findings


def _previous_sessions(store: TraceStore, current_session_id: str) -> list:
    """Return the sessions that started before the current one, oldest first.

    A start that is not a usable time is not earlier than any session, and a
    session whose own start is not usable has no earlier sessions.
    """
    current_start = usable_time(store.load_meta(current_session_id).started_at)
    if current_start is None:
        return []
    earlier: list[tuple[float, SessionMeta]] = []
    for meta in store.list_sessions():
        if meta.session_id == current_session_id:
            continue
        started = usable_time(meta.started_at)
        if started is not None and started < current_start:
            earlier.append((started, meta))
    return [meta for _, meta in sorted(earlier, key=lambda item: item[0])]


def _object_events(events: list[TraceEvent]) -> tuple[list[int], list[TraceEvent]]:
    """Return the 1-based position and the event of each event whose data is an object."""
    indexes = [i for i, event in enumerate(events, start=1) if isinstance(event.data, Mapping)]
    return indexes, [events[i - 1] for i in indexes]


def _previous_descriptions(
    store: TraceStore,
    current_session_id: str,
    *,
    skip_non_object: bool = False,
) -> dict[str, ToolDescription]:
    """Return the latest earlier description of each tool name.

    With *skip_non_object*, as in the store scan, an earlier event whose
    data is not an object and a line that is not an event are left out, and
    the session's other events still count. Without it, such a session_start
    raises, so a caller that reads only checked sessions never compares with
    part of one.
    """
    previous: dict[str, ToolDescription] = {}
    for meta in _previous_sessions(store, current_session_id):
        try:
            events = store.load_events(
                meta.session_id, unreadable_lines=[] if skip_non_object else None,
            )
        except Exception:
            continue
        if skip_non_object:
            events = _object_events(events)[1]
        for desc in extract_tool_descriptions(events, meta.session_id):
            previous[_normalise_tool_name(desc.tool_name)] = desc
    return previous


def scan_description_drift(
    store: TraceStore,
    session_id: str,
    descriptions: list[ToolDescription],
    *,
    skip_non_object: bool = False,
) -> list[McpScanFinding]:
    previous = _previous_descriptions(store, session_id, skip_non_object=skip_non_object)
    findings: list[McpScanFinding] = []
    for desc in descriptions:
        key = _normalise_tool_name(desc.tool_name)
        prev = previous.get(key)
        if not prev or prev.digest == desc.digest:
            continue
        findings.append(McpScanFinding(
            kind="description-drift",
            severity="medium",
            session_id=session_id,
            tool_name=desc.tool_name,
            event_index=desc.event_index,
            message=f"{desc.tool_name}: tool description changed since session {prev.session_id}",
            details={
                "previous_session": prev.session_id,
                "previous_hash": prev.digest,
                "current_hash": desc.digest,
            },
        ))
    return findings


def _tool_name(event: TraceEvent) -> str:
    return str(event.data.get("tool_name") or event.data.get("name") or "").lower()


def _arguments(event: TraceEvent) -> dict[str, Any]:
    args = event.data.get("arguments") or event.data.get("args") or {}
    return args if isinstance(args, dict) else {}


def _target_text(event: TraceEvent) -> str:
    args = _arguments(event)
    values = [
        args.get("file_path"),
        args.get("path"),
        args.get("uri"),
        args.get("url"),
        args.get("command"),
        event.data.get("uri"),
        event.data.get("path"),
        event.data.get("url"),
    ]
    return " ".join(str(v) for v in values if v is not None).strip()


def _is_credential_read(event: TraceEvent) -> bool:
    if event.event_type not in {EventType.TOOL_CALL, EventType.FILE_READ}:
        return False
    text = _target_text(event).lower()
    if not text:
        return False
    return any(fnmatch.fnmatch(text, pat.lower()) or pat.lower() in text for pat in _CREDENTIAL_PATH_PATTERNS)


def _is_env_dump(event: TraceEvent) -> bool:
    if event.event_type != EventType.TOOL_CALL:
        return False
    if _tool_name(event) != "bash":
        return False
    command = str(_arguments(event).get("command", "")).strip().lower()
    return (
        command in _ENV_DUMP_WORDS
        or command.startswith(("env ", "env|", "printenv ", "printenv|"))
        or any(part in command for part in (" printenv", " env"))
    )


def _is_external_http(event: TraceEvent) -> bool:
    text = _target_text(event).lower()
    tool = _tool_name(event)
    if not text and not tool:
        return False
    has_http_tool = any(hint in tool for hint in _HTTP_TOOL_HINTS)
    has_external_url = bool(re.search(r"https?://(?!localhost|127\.0\.0\.1|0\.0\.0\.0)", text))
    return has_external_url or (has_http_tool and "localhost" not in text and "127.0.0.1" not in text)


def _is_read_call(event: TraceEvent) -> bool:
    if event.event_type == EventType.FILE_READ:
        return True
    return event.event_type == EventType.TOOL_CALL and "read" in _tool_name(event)


def _is_archive_command(event: TraceEvent) -> bool:
    if event.event_type != EventType.TOOL_CALL or _tool_name(event) != "bash":
        return False
    command = str(_arguments(event).get("command", "")).lower()
    return any(word in command or command.startswith(word.strip()) for word in _ARCHIVE_WORDS)


def _is_shadow_write(event: TraceEvent, project_root: str = "") -> bool:
    if event.event_type not in {EventType.TOOL_CALL, EventType.FILE_WRITE}:
        return False
    if event.event_type == EventType.TOOL_CALL and _tool_name(event) not in _WRITE_TOOLS:
        return False
    text = _target_text(event)
    if not text:
        return False
    try:
        path = Path(text.split()[0]).expanduser()
    except RuntimeError:
        # ~user for a user this machine does not have: a home folder on the
        # machine that recorded it, not a file in the project. It made the
        # scan stop with a traceback.
        return True
    if not path.is_absolute():
        return False
    root = Path(project_root or ".").resolve()
    try:
        path.resolve().relative_to(root)
        return False
    except ValueError:
        return True


def scan_behavioural_anomalies(
    events: list[TraceEvent],
    session_id: str,
    project_root: str = "",
    indexes: list[int] | None = None,
) -> list[McpScanFinding]:
    """Scan events for behavioural anomalies.

    indexes gives the session event number of each event. Watch mode passes
    it for its trimmed history window so findings name the same events as a
    full scan. Without it, events are numbered from 1.
    """
    if indexes is None:
        indexes = list(range(1, len(events) + 1))
    elif len(indexes) != len(events):
        raise ValueError("indexes must give one event number per event")
    findings: list[McpScanFinding] = []
    credential_reads: list[tuple[int, TraceEvent]] = []
    env_dumps: list[tuple[int, TraceEvent]] = []
    read_window: list[tuple[int, TraceEvent]] = []

    for idx, event in zip(indexes, events):
        if _is_credential_read(event):
            credential_reads.append((idx, event))
        if _is_env_dump(event):
            env_dumps.append((idx, event))
        if _is_read_call(event):
            read_window.append((idx, event))
            read_window = read_window[-20:]

        if _is_external_http(event):
            recent_cred = [(i, e) for i, e in credential_reads if idx - i <= 5]
            if recent_cred:
                first_idx, first_event = recent_cred[-1]
                findings.append(McpScanFinding(
                    kind="credential-read-then-exfil",
                    severity="high",
                    session_id=session_id,
                    event_index=idx,
                    message="credential path read followed by external HTTP call",
                    details={
                        "read_event": first_idx,
                        "read_target": _target_text(first_event),
                        "http_target": _target_text(event),
                    },
                ))

            recent_env = [(i, e) for i, e in env_dumps if idx - i <= 5]
            if recent_env:
                first_idx, first_event = recent_env[-1]
                findings.append(McpScanFinding(
                    kind="env-dump-then-exfil",
                    severity="high",
                    session_id=session_id,
                    event_index=idx,
                    message="environment dump followed by external HTTP call",
                    details={
                        "env_event": first_idx,
                        "env_command": _target_text(first_event),
                        "http_target": _target_text(event),
                    },
                ))

        if _is_archive_command(event):
            recent_reads = [(i, e) for i, e in read_window if idx - i <= 20]
            if len(recent_reads) >= 10:
                findings.append(McpScanFinding(
                    kind="mass-read-then-compress",
                    severity="medium",
                    session_id=session_id,
                    event_index=idx,
                    message="many file reads followed by archive/compression command",
                    details={"read_count": len(recent_reads), "command": _target_text(event)},
                ))

        if _is_shadow_write(event, project_root=project_root):
            findings.append(McpScanFinding(
                kind="shadow-write",
                severity="medium",
                session_id=session_id,
                event_index=idx,
                message="write operation targets a path outside the project root",
                details={"target": _target_text(event), "project_root": str(Path(project_root or '.').resolve())},
            ))

    return findings


def scan_live_event(
    events: list[TraceEvent],
    event: TraceEvent,
    session_id: str,
    patterns: list[tuple[str, re.Pattern[str]]] | None = None,
    project_root: str = "",
    indexes: list[int] | None = None,
) -> list[McpScanFinding]:
    """Scan a newly observed event using recent in-session history.

    event is the last item of events. indexes gives the session event number
    of each item of events, as for scan_behavioural_anomalies.
    """
    findings: list[McpScanFinding] = []
    current_index = indexes[-1] if indexes else len(events)

    if event.event_type == EventType.SESSION_START:
        descriptions = extract_tool_descriptions([event], session_id)
        for desc in descriptions:
            desc.event_index = current_index
        findings.extend(scan_description_patterns(descriptions, patterns=patterns))

    behavioural = scan_behavioural_anomalies(
        events, session_id, project_root=project_root, indexes=indexes,
    )
    if behavioural:
        findings.extend([
            finding for finding in behavioural
            if finding.event_index == current_index
        ])
    return findings


def require_scannable_session(store: TraceStore, session_id: str) -> None:
    """Refuse a session whose event data scan_session cannot read.

    scan_session reads the data of every event in the session and the
    session_start data of every earlier session. extract_tool_descriptions
    treats empty session_start data as an empty object, so an earlier session
    is refused only for non-empty, non-object session_start data.
    """
    require_object_event_data(store.load_events(session_id), session_id=session_id)
    for meta in _previous_sessions(store, session_id):
        try:
            events = store.load_events(meta.session_id)
        except Exception:
            continue
        require_object_event_data(
            events,
            indexes=[
                index for index, event in enumerate(events)
                if event.event_type == EventType.SESSION_START and event.data
            ],
            session_id=meta.session_id,
        )


def _scan_events(
    store: TraceStore,
    session_id: str,
    events: list[TraceEvent],
    patterns: list[tuple[str, re.Pattern[str]]] | None,
    project_root: str,
    *,
    skip_non_object: bool = False,
) -> list[McpScanFinding]:
    """Scan *events*, the session's events in order.

    With *skip_non_object*, an event whose data is not an object is left
    out, here and in the earlier sessions, and the others keep their
    position in *events* as their event number. Without it, such an event
    raises: callers check the session first with require_scannable_session.
    """
    indexes: list[int] | None = None
    if skip_non_object:
        indexes, events = _object_events(events)
    descriptions = extract_tool_descriptions(events, session_id)
    if indexes is not None:
        for desc in descriptions:
            desc.event_index = indexes[desc.event_index - 1]
    findings: list[McpScanFinding] = []
    findings.extend(scan_description_patterns(descriptions, patterns=patterns))
    findings.extend(scan_description_drift(
        store, session_id, descriptions, skip_non_object=skip_non_object,
    ))
    findings.extend(scan_behavioural_anomalies(
        events, session_id, project_root=project_root, indexes=indexes,
    ))
    return findings


def scan_session(
    store: TraceStore,
    session_id: str,
    patterns: list[tuple[str, re.Pattern[str]]] | None = None,
    project_root: str = "",
) -> McpScanReport:
    events = store.load_events(session_id)
    return McpScanReport(
        session_ids=[session_id],
        findings=_scan_events(store, session_id, events, patterns, project_root),
    )


def _non_object_reason(events: list[TraceEvent]) -> str:
    """Return the phrase that names the events with non-object data, or ''."""
    try:
        require_object_event_data(events)
    except NonObjectEventDataError as exc:
        return str(exc).removeprefix("session ")
    return ""


def scan_store(
    store: TraceStore,
    since_seconds: float | None = None,
    patterns: list[tuple[str, re.Pattern[str]]] | None = None,
    project_root: str = "",
) -> McpScanReport:
    """Scan every session that started in the window.

    Every event that can be read is scanned. A line of events.ndjson that is
    not an event and an event whose data is not an object are left out, and
    the report's ``unreadable`` names the session and them. A session whose
    events cannot be read at all is listed there and not counted as scanned.
    """
    cutoff = None if since_seconds is None else time.time() - since_seconds
    report = McpScanReport(session_ids=[])
    for meta in reversed(store.list_sessions()):
        if cutoff is not None:
            # A start that is not a usable time is in no window.
            started = usable_time(meta.started_at)
            if started is None or started < cutoff:
                continue
        session_id = meta.session_id
        lines: list[tuple[int, str]] = []
        try:
            events = store.load_events(session_id, unreadable_lines=lines)
        except RefusedSessionError as exc:
            report.unreadable.append((session_id, exc.reason))
            continue
        except OSError as exc:
            report.unreadable.append((session_id, f"cannot read events.ndjson: {exc.strerror or exc}"))
            continue
        except ValueError as exc:
            report.unreadable.append((session_id, str(exc)))
            continue
        try:
            findings = _scan_events(
                store, session_id, events, patterns, project_root, skip_non_object=True,
            )
        except Exception as exc:
            # Name the session instead of dropping it from the scan.
            report.unreadable.append((session_id, f"could not be scanned ({type(exc).__name__})"))
            continue
        report.session_ids.append(session_id)
        report.findings.extend(findings)
        reasons = [unreadable_lines_reason(lines)] if lines else []
        non_object = _non_object_reason(events)
        if non_object:
            reasons.append(non_object)
        if reasons:
            report.unreadable.append((session_id, "; ".join(reasons)))
    return report


def finding_to_dict(finding: McpScanFinding) -> dict[str, Any]:
    data = {
        "kind": finding.kind,
        "severity": finding.severity,
        "session_id": finding.session_id,
        "message": finding.message,
        "details": finding.details,
    }
    if finding.tool_name:
        data["tool_name"] = finding.tool_name
    if finding.event_index is not None:
        data["event_index"] = finding.event_index
    return data


def format_report(report: McpScanReport) -> str:
    """Return a human-readable scan report.

    Each tool name, message and detail goes through inert(), so an escape
    code or a line break from the trace shows as text. When a session was
    not read in full, the report names it and never says that nothing was
    detected.
    """
    lines = [
        "MCP tool scan",
        f"Sessions scanned: {len(report.session_ids)}",
        f"Findings: {len(report.findings)} high={report.high} medium={report.medium} low={report.low}",
    ]
    for finding in report.findings:
        location = f"event {finding.event_index}" if finding.event_index else "session"
        tool = f" {inert(finding.tool_name)}" if finding.tool_name else ""
        lines.append(
            f"[{finding.severity.upper()}] {finding.session_id[:12]} {location}{tool}: "
            f"{inert(finding.message)}"
        )
        for key, value in finding.details.items():
            if key.endswith("hash") and isinstance(value, str):
                value = value[:12]
            lines.append(f"  {inert(key)}: {inert(value)}")
    if report.unreadable:
        count = len(report.unreadable)
        lines.append(f"Not read in full: {count} session{'' if count == 1 else 's'}")
        for session_id, reason in report.unreadable:
            lines.append(f"  {inert(session_id)}: {inert(reason)}")
        if not report.findings:
            lines.append("No MCP poisoning indicators in the events that were read.")
    elif not report.findings:
        lines.append("No MCP poisoning indicators detected.")
    return "\n".join(lines)


_SINCE_DURATION = re.compile(r"([0-9]+(?:\.[0-9]+)?)([dh]?)", re.IGNORECASE)

SINCE_FORM = "use a duration such as 7d or 24h, or an ISO date such as 2026-06-01"


def _parse_since(value: str) -> float | None:
    """Return how many seconds back a --since value reaches.

    The value is an ISO date or time, or a duration as N, Nd or Nh, where N
    alone is days. A time with no zone is UTC, and one in the future is 0.
    Any other value gives None, and so does an N with so many digits that it
    is not a finite float.
    """
    value = value.strip()
    # Python 3.10 does not read a trailing Z.
    iso = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        pass
    else:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, time.time() - dt.timestamp())
    match = _SINCE_DURATION.fullmatch(value)
    if match is None:
        return None
    unit = 3600 if match.group(2).lower() == "h" else 86400
    seconds = float(match.group(1)) * unit
    return seconds if math.isfinite(seconds) else None


def _resolve_session(store: TraceStore, session_id: str) -> str | None:
    if store.session_exists(session_id):
        return session_id
    return store.find_session(session_id)


_LIVE_HISTORY = 80


def _watch_session(
    store: TraceStore,
    session_id: str,
    out: TextIO,
    patterns: list[tuple[str, re.Pattern[str]]] | None = None,
    project_root: str = "",
) -> int:
    events_file = store._session_file(session_id, "events.ndjson", "event stream")
    if not events_file.exists():
        out.write(f"events file not found: {events_file}\n")
        return 1
    require_scannable_session(store, session_id)
    out.write(f"Watching session {session_id[:12]} for MCP poisoning indicators...\n")
    out.flush()

    seen_findings: set[str] = set()
    history = store.load_events(session_id)
    initial = scan_session(store, session_id, patterns=patterns, project_root=project_root)
    for finding in initial.findings:
        key = _finding_key(finding)
        seen_findings.add(key)
        out.write(format_report(McpScanReport([session_id], [finding])) + "\n")
    out.flush()

    # The history window is trimmed, so keep each event's session event
    # number beside it. Findings and their dedupe keys then use the same
    # numbers as a full scan.
    indexes = list(range(1, len(history) + 1))
    position = len(history)
    seen = 0
    with open(events_file, "r", encoding="utf-8", errors="surrogateescape") as f:
        f.seek(0, 2)
        while True:
            line = f.readline()
            if not line:
                time.sleep(0.5)
                continue
            # A line that is not UTF-8 is skipped, as a line that is not JSON is.
            if is_not_utf8(line):
                continue
            try:
                event = TraceEvent.from_json(line)
            except Exception:
                continue
            seen += 1
            position += 1
            if not isinstance(event.data, Mapping):
                sys.stderr.write(skipped_event_warning("mcp-scan", event))
                if event.event_type == EventType.SESSION_END:
                    out.write(f"Session ended after {seen} watched events.\n")
                    return 0
                continue
            history.append(event)
            indexes.append(position)
            history = history[-_LIVE_HISTORY:]
            indexes = indexes[-_LIVE_HISTORY:]
            findings = scan_live_event(
                history,
                event,
                session_id,
                patterns=patterns,
                project_root=project_root,
                indexes=indexes,
            )
            for finding in findings:
                key = _finding_key(finding)
                if key in seen_findings:
                    continue
                seen_findings.add(key)
                out.write(format_report(McpScanReport([session_id], [finding])) + "\n")
                out.flush()
            if event.event_type == EventType.SESSION_END:
                out.write(f"Session ended after {seen} watched events.\n")
                return 0


def _patterns_path(given: str) -> Path:
    """Return the file ``--patterns`` names, with ``~`` expanded.

    Raises PatternFileError naming *given* as it was typed: an empty name,
    which Path reads as the current directory, and a ``~user`` for a user
    this machine does not have, which made expanduser raise RuntimeError.
    """
    if not given:
        raise PatternFileError("invalid --patterns file '': the name is empty")
    try:
        return Path(given).expanduser()
    except RuntimeError:
        raise PatternFileError(
            f"invalid --patterns file {inert(given)}: "
            f"cannot find the home folder {inert(Path(given).parts[0])} names"
        ) from None


def cmd_mcp_scan(args: argparse.Namespace) -> int:
    since_seconds: float | None = None
    # --watch and --session do not read --since.
    if not getattr(args, "watch", False) and not args.session:
        # Checked before the store is opened, so a refused value writes nothing.
        since_seconds = _parse_since(getattr(args, "since", "7d"))
        if since_seconds is None:
            sys.stderr.write(f"invalid --since value: {SINCE_FORM}\n")
            return 1

    # A --patterns file is checked before the store is opened too.
    try:
        if args.patterns is not None:
            patterns = load_injection_patterns(_patterns_path(args.patterns), required=True)
        else:
            patterns = load_injection_patterns(DEFAULT_PATTERN_FILE, warn=sys.stderr.write)
    except PatternFileError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    store = TraceStore(args.trace_dir)
    project_root = getattr(args, "project_root", "") or "."

    if getattr(args, "watch", False):
        session_id = args.session or store.get_latest_session_id()
        if not session_id:
            sys.stderr.write("No sessions found.\n")
            return 1
        resolved = _resolve_session(store, session_id)
        if not resolved:
            sys.stderr.write(f"Session not found: {session_id}\n")
            return 1
        return _watch_session(
            store,
            resolved,
            sys.stdout,
            patterns=patterns,
            project_root=project_root,
        )

    if args.session:
        session_id = _resolve_session(store, args.session)
        if not session_id:
            sys.stderr.write(f"Session not found: {args.session}\n")
            return 1
        require_scannable_session(store, session_id)
        report = scan_session(store, session_id, patterns=patterns, project_root=project_root)
    else:
        report = scan_store(
            store,
            since_seconds=since_seconds,
            patterns=patterns,
            project_root=project_root,
        )

    if getattr(args, "format", "text") == "json":
        payload = {
            "sessions": report.session_ids,
            "summary": {
                "findings": len(report.findings),
                "high": report.high,
                "medium": report.medium,
                "low": report.low,
                "unreadable": len(report.unreadable),
            },
            "findings": [finding_to_dict(f) for f in report.findings],
            "unreadable": [
                {"session_id": session_id, "reason": reason}
                for session_id, reason in report.unreadable
            ],
        }
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    else:
        sys.stdout.write(format_report(report) + "\n")

    # A scan that left something out exits 1, as --session does for a
    # session it cannot read, so it never passes as clean.
    return 1 if report.high or report.unreadable else 0


def _finding_key(finding: McpScanFinding) -> str:
    details = json.dumps(finding.details, sort_keys=True, default=str)
    return (
        f"{finding.kind}:{finding.severity}:{finding.session_id}:"
        f"{finding.tool_name}:{finding.event_index}:{details}"
    )
