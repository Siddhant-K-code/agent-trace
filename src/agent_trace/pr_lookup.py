"""Offline investigation of a GitHub PR across operator-selected trace stores."""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import forge_actions
from .delegated_review import for_pull_request, session_reviews
from .event_data import event_id_of, require_object_event_data, require_usable_timestamps, str_field
from .models import EventType, SessionMeta, TraceEvent
from .opencode_shell import ShellEvidence
from .redact import redact_value
from .reviewability import _action_result, _call_outcomes, _event_actions
from .session_paths import is_shell_call
from .store import TraceStore

_REPO = r"([a-z0-9][a-z0-9-]{0,38}/[a-z0-9_.-]{1,100})"
_NUMBER = r"([1-9][0-9]{0,9})"
_OID = re.compile(r"[0-9a-fA-F]{40}")
_TOKEN = re.compile(r"(?<![a-zA-Z0-9])[a-fA-F0-9]{7,40}(?![a-zA-Z0-9])")
# A literal status line is a pointer into replay, never an action or a success signal.
_MARKER = re.compile(
    r"(?:#([1-9][0-9]{0,9})[ \t]+)?MERGED"
    r"(?:[ \t]+(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ))?"
    r"(?:[ \t]+([a-fA-F0-9]{7,40}|\[REDACTED:[\w-]+\]))?[ \t]*"
)


def parse_target(value: str) -> tuple[str, str]:
    flags = re.ASCII | re.I
    match = re.fullmatch(r"https://github\.com/" + _REPO + "/pull/" + _NUMBER
                         + r"(?:/[^\s?#]*)?(?:[?#]\S*)?", value, flags)
    if not match:
        match = re.fullmatch(_REPO + "#" + _NUMBER, value, flags)
    if not match or not match[1].partition("/")[2].strip("."):
        raise ValueError("invalid GitHub PR")
    return match[1].lower(), match[2]


@dataclass(frozen=True)
class Target:
    repository: str
    number: str
    head: str = ""
    merged_at: float | None = None
    merge_oid: str = ""


def _target(value: str, metadata: str | None) -> Target:
    repo, number = parse_target(value)
    if metadata is None:
        return Target(repo, number)
    if metadata == "-":
        raw = sys.stdin.read(65537)
    else:
        with Path(metadata).open(encoding="utf-8") as stream:
            raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("oversize metadata")
    obj = json.loads(raw)
    if not isinstance(obj, dict) or parse_target(obj["url"]) != (repo, number):
        raise ValueError("wrong PR")
    head = obj["headRefOid"]
    merge = obj.get("mergeCommit")
    oid = merge["oid"] if merge is not None else ""
    if not _OID.fullmatch(head) or (merge is not None and not _OID.fullmatch(oid)):
        raise ValueError("invalid revision")
    when = obj.get("mergedAt")
    merged = None
    if when is not None:
        merged = datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    return Target(repo, number, head.lower(), merged, oid.lower())


def _event_id(event: TraceEvent) -> str | None:
    value = event_id_of(event)
    return value if re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", value) and redact_value(value) == value else None


def _markers(event: TraceEvent, target: Target, *, numbered: bool) -> list[str]:
    """Compare only single-line labels. Never expose terminal output."""
    signals = []
    for field in ("result", "output", "stdout"):
        text = str_field(event.data, field)
        if "MERGED" not in text:
            continue
        for line in text.splitlines():
            match = _MARKER.fullmatch(line.strip())
            if not match or ((match[1] or numbered) and match[1] != target.number):
                continue
            signals.append("numbered_marker" if match[1] else "marker")
            if match[2] and target.merged_at is not None:
                stamp = datetime.fromtimestamp(target.merged_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                signals.append("merge_time" if match[2] == stamp else "different_time")
            if match[3] and not match[3].startswith("[") and target.merge_oid:
                sha = match[3].lower()
                if not target.merge_oid.startswith(sha):
                    signals.append("different_oid")
                else:
                    signals.append("merge_oid" if len(sha) == 40 else "merge_prefix")
    return sorted(set(signals))


def _mentions(events: list[TraceEvent], target: Target) -> list[dict[str, Any]]:
    """Legacy responses are retrieval hints, never classified decisions."""
    rows = []
    for event in events:
        if event.event_type != EventType.ASSISTANT_RESPONSE:
            continue
        text = str_field(event.data, "text").lower()
        if target.head[:7] not in text:
            continue
        sizes = [len(token) for token in _TOKEN.findall(text) if target.head.startswith(token)]
        if not sizes:
            continue
        timing = "unknown"
        if target.merged_at is not None and event.timestamp != target.merged_at:
            timing = "before_merge" if event.timestamp < target.merged_at else "after_merge"
        rows.append({
            "event_id": _event_id(event), "timestamp": event.timestamp, "timing": timing,
            "reason": "head_mention" if max(sizes) == 40 else "head_prefix_mention",
        })
    return rows


def _actions(events: list[TraceEvent], target: Target) -> list[dict[str, Any]]:
    # Do the full correlation once per relevant session, never by adjacency.
    candidates = {}
    numbered = set()
    unrelated = set()
    for index, event in enumerate(events):
        if event.event_type == EventType.TOOL_RESULT:
            if _markers(event, target, numbered=True):
                numbered.add(index)
        elif event.event_type == EventType.TOOL_CALL:
            command, actions = _event_actions(event)
            if any(a.forge == "github" and a.number == target.number for a in actions):
                # Preserve the host-agnostic stewardship reader. For a GitHub.com
                # lookup, check candidate commands before host normalization.
                if command:
                    actions = forge_actions.shell_actions(command, github_com_only=True)
                candidates[index] = (command, actions)
            elif actions:
                # Exclude output-only hints for calls with a different explicit action.
                unrelated.add(index)
    if not candidates and not numbered:
        return []
    jobs: dict[int, ShellEvidence] = {}
    outcomes, pairs = _call_outcomes(events, background=jobs, before=target.merged_at)
    rows = []
    for index in sorted(candidates.keys() | {i for i, j in pairs.items() if j in numbered and i not in unrelated}):
        event = events[index]
        j = pairs.get(index)
        result = events[j] if j is not None else None
        # A resumed plugin may record the notice later than the job ended.
        began = event.timestamp
        ended = result.timestamp if result else None
        if index in jobs:
            began = jobs[index].facts["launched_at"] or began
            ended = jobs[index].facts["completed_at"]
        timing = "unknown"
        merged = target.merged_at
        if merged is not None:
            if began > merged:
                timing = "started_after_merge"
            elif ended is not None and began <= ended < merged:
                timing = "ended_before_merge"
            elif ended is not None and began <= merged <= ended:
                timing = "overlaps_merge"
        base = {
            "timing": timing, "result_timestamp": ended,
            "event_id": _event_id(event), "timestamp": event.timestamp,
            "result_event_id": _event_id(result) if result else None,
        }
        if index not in candidates:
            if is_shell_call(event) and result:
                rows.append({
                    **base, "reason": "number_in_output_only", "action": None,
                    "result": "unknown", "signals": _markers(result, target, numbered=True),
                })
            continue
        command, actions = candidates[index]
        for action in actions:
            if action.forge != "github" or action.number != target.number:
                continue
            if action.repository and action.repository.lower() != target.repository:
                continue
            reason = "explicit_target" if action.repository else "repository_unresolved"
            if not action.repository and command:
                literal = forge_actions.literal_repository(command, action)
                if literal and literal.lower() != target.repository:
                    continue
                if literal:
                    reason = "same_script_assignment"
            outcome = outcomes.get(index, ("unknown", None, ""))
            row = {
                **base, "reason": reason, "action": action.action,
                "auto": action.auto, "admin": action.admin, "result": _action_result(command, outcome),
                "signals": _markers(result, target, numbered=len(actions) != 1)
                if result and command and action.action == "merge" else [],
            }
            if index in jobs:
                job = jobs[index]
                row["background"] = job.facts
            rows.append(row)
    return rows


def _session(store: TraceStore, meta: SessionMeta, target: Target, store_id: int) -> dict[str, list]:
    events = store.load_events(meta.session_id, validate_tenant_ids=True, strict_event_tenants=True)
    require_object_event_data(events)
    require_usable_timestamps(events)
    base = {
        "store": store_id, "session_id": redact_value(meta.session_id),
        "parent_session_id": redact_value(meta.parent_session_id) if meta.parent_session_id else None,
    }
    result: dict[str, list] = {"actions": [], "leads": [], "delegated_reviews": [], "head_mentions": []}
    for row in _actions(events, target):
        key = "actions" if row["reason"] == "explicit_target" else "leads"
        result[key].append({**base, **row})
    if target.head and meta.parent_session_id:
        result["head_mentions"] = [{**base, **row} for row in _mentions(events, target)]
    if any(e.event_type == EventType.SUBAGENT_START for e in events):
        reviews = for_pull_request(
            session_reviews(store, meta, events), target.repository, target.number,
            target.head, target.merged_at,
        )
        result["delegated_reviews"] = [{"store": store_id, **r} for r in reviews]
    return result


def lookup(target: Target, directories: list[str]) -> dict[str, Any]:
    """Search only named roots. Preserve store identity without printing local paths."""
    report: dict[str, Any] = {
        "repository": target.repository, "number": target.number,
        "metadata_supplied": bool(target.head), "coverage": [], "actions": [], "leads": [],
        "delegated_reviews": [], "head_mentions": [],
        "scope": "Selected traces only. Missing evidence does not rule out an action.",
    }
    for index, directory in enumerate(dict.fromkeys(directories), 1):
        coverage = {"store": index, "status": "complete", "read": 0, "skipped": 0}
        report["coverage"].append(coverage)
        try:
            store = TraceStore(directory, read_only=True)
            if not directory or not store.base_dir.is_dir():
                coverage["status"] = "missing"
                continue
            sessions = store.list_sessions_strict(validate_events=False)
        except (OSError, ValueError, TypeError, RecursionError):
            coverage["status"] = "unreadable"
            continue
        for meta in sessions:
            try:
                rows = _session(store, meta, target, index)
            except (OSError, ValueError, TypeError, RecursionError):
                coverage["status"] = "partial"
                coverage["skipped"] += 1
                continue
            coverage["read"] += 1
            for key, items in rows.items():
                report[key].extend(items)
    # Put calls in flight at the reported merge first. Preserve later observations.
    if target.merged_at is not None:
        for key in ("leads", "actions"):
            report[key].sort(key=lambda r: (r["timing"] != "overlaps_merge", r["timestamp"]))
    return report


def _text(report: dict[str, Any]) -> str:
    lines = [f"GitHub {report['repository']}#{report['number']}  |  {report['scope']}"]
    for item in report["coverage"]:
        lines.append("Store {store} ({status})  {read} sessions read, {skipped} skipped".format(**item))
    for key, title in (
        ("actions", "Explicit targets (result describes the tool call)"),
        ("leads", "Unresolved leads for replay"),
        ("head_mentions", "Child replies mentioning the head (inspect manually)"),
        ("delegated_reviews", "Delegated reviews (separate from GitHub approvals)"),
    ):
        lines.append(f"\n{title}  {len(report[key])}")
        for row in report[key]:
            if key == "delegated_reviews":
                row = {k: v if v is not None else "unavailable" for k, v in row.items()}
                lines.append("  [{store}] {reviewer_session_id}/{response_event_id}  {verdict}  "
                             "{revision_match}  {timing}  parent={parent_session_id}  "
                             "delegation={delegation_event_id}  time={decided_at}".format(**row))
                continue
            stamp = datetime.fromtimestamp(row["timestamp"], timezone.utc).isoformat()
            parts = [f"  [{row['store']}] {row['session_id']}/{row['event_id']}", stamp, row["reason"]]
            if row.get("action"):
                parts.extend([row["action"], row["result"]])
            if row.get("auto"):
                parts.append("auto")
            if row.get("admin"):
                parts.append("admin")
            if row.get("timing") and row["timing"] != "unknown":
                parts.append(row["timing"])
            if "background" in row:
                parts.append("background={status} exit={exit_code} completed={completed_at} {reason}".format(
                    **row["background"],
                ))
            if row.get("parent_session_id"):
                parts.append("parent=" + row["parent_session_id"])
            if row.get("result_event_id"):
                parts.append("result_event=" + row["result_event_id"])
            parts.extend(row.get("signals", []))
            lines.append("  ".join(parts))
    return "\n".join(lines)


def cmd_pr_lookup(args: argparse.Namespace) -> int:
    try:
        target = _target(args.pr, args.pr_metadata)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        print("Invalid GitHub PR or mismatched metadata. Use a PR URL or OWNER/REPO#N.", file=sys.stderr)
        return 2
    report = lookup(target, args.pr_store or [args.trace_dir])
    print(json.dumps(report, indent=2) if args.format == "json" else _text(report))
    return int(any(item["status"] != "complete" for item in report["coverage"]))
