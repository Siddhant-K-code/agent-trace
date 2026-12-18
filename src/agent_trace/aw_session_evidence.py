"""Source observations needed to regrade an unchanged gh-aw import.

The trajectory graders use the *order of event kinds*. Keeping that small
projection avoids retaining reasoning, message content or tool arguments.
Harness evidence is separate: an observed attempt is a process, not a tool.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from .aw_session_harness import harness_records
from .models import EventType, TraceEvent
from .redact import redact_data

IMPORT_MODE = "aw-session-import"
_MAX_KINDS = 5000  # gh-aw's trajectory grader limit
# Accept known event labels only. An arbitrary extension key or IR reference
# can contain user text. Never shorten the stream to just the recognized rows.
_KINDS = frozenset("""
    session.init session.start session.info session.result session.shutdown session.error
    session.task_complete session.compaction_start session.compaction_end
    assistant.message assistant.message_update assistant.reasoning assistant.refusal
    user.message tool.execution_start tool.execution_complete tool.execution_update
    dynamicWorkflows.background_tasks_changed dynamicWorkflows.task_started
    dynamicWorkflows.task_notification dynamicWorkflows.task_updated dynamicWorkflows.task_progress
    subagent.started subagent.completed subagent.failed subagent.stopped subagent.request
    usage.report engine.retry context.inference context.coverage history.retrieval
    tool_call observation state_change message safe_output
""".split())


def _valid_kinds(values: Any) -> bool:
    return isinstance(values, list) and len(values) <= _MAX_KINDS and all(
        isinstance(kind, str) and kind in _KINDS for kind in values
    )


def _explicit_kinds(data: Any) -> list[str] | None:
    """Only relay a pure event sequence. Richer IR has its own semantics."""
    if not isinstance(data, dict) or set(data) != {"events"}:
        return None
    items = data["events"]
    if not isinstance(items, list) or len(items) > _MAX_KINDS:
        return None
    result = []
    for i, item in enumerate(items):
        if not isinstance(item, dict) or set(item) != {"index", "kind"}:
            return None
        index = item["index"]
        if type(index) is not int or index != i:
            return None
        result.append(item["kind"])
    return result


def source_evidence(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Follow gh-aw's last agent-phase trajectory.ir, or its agent events."""
    kinds: list[str] = []
    explicit: Mapping[str, Any] | None = None
    inventory = None
    warnings: list[str] = []
    reported_warnings = None
    observed: Counter[tuple[str, str]] = Counter()
    for row in records:
        prov = row.get("provenance")
        if not isinstance(prov, Mapping):
            return {}
        if row.get("type") == "session.collection_warning":
            data = row.get("data")
            path = data.get("path") if isinstance(data, Mapping) else None
            if prov.get("component") != "collector" or not isinstance(path, str) or not path:
                return {}
            warnings.append(path)
        if row.get("type") == "session.collection" and prov.get("component") == "collector":
            data = row.get("data")
            if inventory is not None or not isinstance(data, Mapping) or not isinstance(data.get("sources"), list):
                return {}
            inventory = data["sources"]
            reported_warnings = data.get("warnings", 0)
            if type(reported_warnings) is not int:
                return {}
        if prov.get("phase") != "agent":
            continue
        component, path = prov.get("component"), prov.get("path")
        if component in ("harness", "agent"):
            if not isinstance(path, str) or not path or type(prov.get("index")) is not int:
                return {}
            key = (component, path)
            if prov["index"] != observed[key]:
                return {}
            observed[key] += 1
        if row.get("type") == "trajectory.ir":
            explicit = row
        elif component == "agent" and len(kinds) <= _MAX_KINDS:
            kinds.append(row.get("type"))
    # An incomplete source must not become complete just because a portable
    # export omits the collector's inventory.
    # A partial Pi log does not invalidate a separately observed harness.
    # Detection warnings do not apply to the main agent.
    affected = set()
    for path in warnings:
        components = {component for component, source_path in observed if source_path == path}
        if not components and not path.startswith(("threat-detection/", "usage/threat-detection/")):
            return {}
        affected.update(components)
    if inventory is not None:
        if reported_warnings != len(warnings):
            return {}
        for source in inventory:
            if not isinstance(source, Mapping):
                return {}
            component, path = source.get("component"), source.get("path")
            if source.get("phase") != "agent" or component not in ("agent", "harness"):
                continue
            if not isinstance(path, str) or type(source.get("events")) is not int:
                return {}
            if source["events"] != observed.pop((component, path), 0):
                return {}
        if observed:
            return {}
    sequence = _explicit_kinds(explicit.get("data")) if explicit is not None else kinds
    evidence: dict[str, Any] = {}
    if "agent" not in affected and _valid_kinds(sequence):
        evidence["kinds"] = sequence
    harness = harness_records(records) if "harness" not in affected else []
    if harness:
        evidence["harness"] = harness
    return evidence


def event_digest(events: Sequence[TraceEvent], *, redact: bool = False) -> str:
    """Detect edits, merges, filtering and reordering, not producer identity.

    Cover the same redacted payloads that the store will write. Exclude storage
    bookkeeping (hash links and tenant IDs) and the digest itself.
    """
    digest = hashlib.blake2s(digest_size=16)
    for event in events:
        data = event.data
        if event is events[-1]:
            data = dict(data)
            data.pop("aw_event_digest", None)
        if redact:
            data = redact_data(data)
        row = (event.event_type.value, event.event_id, event.parent_id, event.timestamp, event.duration_ms, data)
        digest.update(json.dumps(row, sort_keys=True, separators=(",", ":")).encode())
    return digest.hexdigest()


def export_evidence(events: Sequence[TraceEvent]) -> tuple[list[str] | None, list[dict[str, Any]]]:
    """Validate again at export. Older stores have no source projection."""
    if (
        len(events) < 2 or events[0].event_type != EventType.SESSION_START
        or events[-1].event_type != EventType.SESSION_END
        or not isinstance(events[0].data, dict) or events[0].data.get("mode") != IMPORT_MODE
        or not isinstance(events[-1].data, dict)
    ):
        return None, []
    end = events[-1].data
    evidence = end.get("aw_evidence")
    if not isinstance(evidence, dict) or not isinstance(end.get("aw_event_digest"), str):
        return None, []
    try:
        if end["aw_event_digest"] != event_digest(events):
            return None, []
    except (ValueError, TypeError, RecursionError):
        return None, []
    kinds = evidence.get("kinds")
    return kinds if _valid_kinds(kinds) else None, harness_records(evidence.get("harness", []))
