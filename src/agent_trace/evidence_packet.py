"""Portable evidence packets for privacy-minimized session sharing."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import PurePath
from typing import Any, Callable, Mapping, Sequence

from . import __version__
from .annotate import Annotation, load_annotations
from .disclosure import DisclosurePreview, build_disclosure_preview
from .entire_checkpoint import (
    ENTIRE_MODE,
    ENTIRE_PROVIDER,
    FILES_TOUCHED_SOURCE,
    TIMESTAMP_SOURCES,
)
from .event_data import (
    event_id_of,
    parent_id_of,
    require_object_event_data,
    without_code_state,
)
from .external_evidence import is_checkpoint_id
from .health import HealthReport, assess_session, load_capture_matrix
from .models import EventType, SessionMeta, TraceEvent, usable_number, usable_text
from .reviewability import packet_checks, session_source
from .session_outcome import (
    _PATH_KEYS,
    BehaviorAnalysis as _BehaviorAnalysis,
    BehaviorSummary,
    _first_value,
    behavior_analysis as _behavior_analysis,
    recorded_exit_code,
    tool_outcome,
    tool_result_status,
)
from .store import TraceStore

EVIDENCE_PACKET_SCHEMA = "agent-strace.evidence-packet"
EVIDENCE_PACKET_SCHEMA_VERSION = 1
# The session_source() link for a session imported from an Entire checkpoint.
ENTIRE_SOURCE_LINK = "entire_checkpoint"
_SHORT_SHA_RE = re.compile(r"[0-9a-f]{7,40}")


@dataclass(frozen=True)
class EvidencePacket:
    """Selected events, annotations, and a disclosure manifest."""

    meta: SessionMeta
    events: tuple[TraceEvent, ...]
    annotations: tuple[Annotation, ...]
    preview: DisclosurePreview
    health: HealthReport
    behavior: BehaviorSummary
    manifest: dict[str, Any]


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _event_dict(event: TraceEvent) -> dict[str, Any]:
    payload = asdict(event)
    payload["event_type"] = event.event_type.value
    return payload


def canonical_digest(value: Any) -> str:
    """Return the ``sha256:`` digest of *value* as sorted, compact UTF-8 JSON."""
    return _digest(value)


def source_trace_digest(meta: SessionMeta, events: Sequence[TraceEvent]) -> str:
    """Return the digest a packet manifest records as ``source_trace_sha256``.

    It covers the stored session metadata and the ordered source events, so
    another record that carries it can be joined to the session's packet.
    """
    return _digest({
        "meta": json.loads(meta.to_json()),
        "events": [_event_dict(event) for event in events],
    })


def _annotation_dict(annotation: Annotation) -> dict[str, Any]:
    return asdict(annotation)


def _mapping_keys(value: object) -> list[str]:
    if not isinstance(value, Mapping):
        return []
    return sorted(str(key) for key in value)


def _path_category(value: object) -> dict[str, str]:
    if not isinstance(value, str) or not value:
        return {}
    if "://" in value:
        kind = "uri"
    elif value.startswith("~"):
        kind = "home_relative"
    elif os.path.isabs(value):
        kind = "absolute"
    else:
        kind = "relative"
    suffix = PurePath(value.split("?", 1)[0]).suffix.lower().lstrip(".")
    if not suffix or len(suffix) > 16 or not suffix.replace("_", "").isalnum():
        suffix = ""
    result = {"path_kind": kind}
    if suffix:
        result["file_type"] = suffix
    return result


def _tool_effect(tool_name: str) -> str:
    name = tool_name.strip().lower()
    if any(token in name for token in ("bash", "shell", "terminal", "exec", "command")):
        return "command"
    if any(token in name for token in ("write", "edit", "patch", "create", "delete", "move")):
        return "file_change"
    if any(token in name for token in ("read", "view", "open_file")):
        return "file_read"
    if any(token in name for token in ("search", "grep", "glob", "find", "rg")):
        return "search"
    if any(token in name for token in ("http", "curl", "fetch", "web")):
        return "network"
    if any(token in name for token in ("browser", "chrome", "playwright")):
        return "browser"
    return "tool"


def _copy_safe_fields(data: Mapping[str, Any], keys: Sequence[str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in keys:
        value = data.get(key)
        if key in ("success", "ok") and not isinstance(value, bool):
            continue
        if key == "exit_code":
            value = recorded_exit_code(value)
        if isinstance(value, (str, int, float, bool)) and value != "":
            result[key] = value
    return result


def _is_checkpoint_id(value: str) -> bool:
    return value.isascii() and value.isalnum() and is_checkpoint_id(value)


def _valid_strings(
    data: Mapping[str, Any],
    key: str,
    valid: Callable[[str], object],
) -> list[str]:
    values = data.get(key)
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(
        value for value in values if isinstance(value, str) and valid(value)
    ))


def _entire_start_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return the fields of an Entire import's session_start a packet keeps.

    Checkpoint IDs and short commit SHAs tie the session to the pull request
    and hold no session content. A value of any other shape is dropped.
    """
    result: dict[str, Any] = {
        "checkpoint_ids": _valid_strings(data, "checkpoint_ids", _is_checkpoint_id),
        "commits": _valid_strings(data, "commits", _SHORT_SHA_RE.fullmatch),
    }
    if isinstance(data.get("transcript"), bool):
        result["transcript"] = data["transcript"]
    if data.get("timestamps") in TIMESTAMP_SOURCES:
        result["timestamps"] = data["timestamps"]
    return result


def _is_entire_start(event: TraceEvent) -> bool:
    return event.event_type == EventType.SESSION_START and event.data.get("mode") == ENTIRE_MODE


def _entire_provenance(
    meta: SessionMeta,
    events: Sequence[TraceEvent],
) -> dict[str, Any] | None:
    """Return the checkpoint a session was imported from and what it does not record."""
    start = next((event.data for event in events if _is_entire_start(event)), None)
    if start is None:
        return None
    fields = _entire_start_fields(start)
    transcript = fields.get("transcript")
    if transcript is None and any(
        event.event_type == EventType.FILE_WRITE
        and event.data.get("source") == FILES_TOUCHED_SOURCE
        for event in events
    ):
        # An import made before the field: the reader writes files_touched
        # only when the checkpoint has no compact transcript.
        transcript = False
    not_recorded = []
    if fields.get("timestamps") == "import_time":
        not_recorded.append("started_at")
    stamps = [
        stamp
        for stamp in (usable_number(event.timestamp) for event in events)
        if stamp is not None
    ]
    if not stamps or max(stamps) <= min(stamps):
        not_recorded.append("duration")
    if transcript is False:
        not_recorded.extend(("tool_calls", "errors"))
    # The reader writes no model request events.
    not_recorded.append("llm_requests")
    if not usable_text(meta.agent_name):
        not_recorded.append("agent")
    return {
        "checkpoint_ids": fields["checkpoint_ids"],
        "commits": fields["commits"],
        "transcript": transcript,
        "timestamps": fields.get("timestamps"),
        "not_recorded": not_recorded,
    }


def _health_manifest_payload(health: HealthReport) -> dict[str, Any]:
    result = health.result
    reasons = []
    for reason in result.reasons:
        item = {
            "code": reason.code,
            "kind": reason.kind.value,
        }
        if reason.kind.value == "provider_limitation":
            item["message"] = reason.message
        reasons.append(item)
    entry = None
    if health.entry is not None:
        entry = {
            key: health.entry.get(key)
            for key in (
                "id",
                "name",
                "capture_method",
                "verification_status",
                "tested_version",
                "last_verified",
                "coverage",
            )
        }
    return {
        "schema_version": result.schema_version,
        "status": result.status.value,
        "session_finalized": health.session_finalized,
        "observed_start": result.observed_start,
        "observed_end": result.observed_end,
        "event_count": result.event_count,
        "event_types": dict(health.event_types),
        "reasons": reasons,
        "known_gaps": [spot.to_dict() for spot in health.blind_spots],
        "capture_matrix": {
            "schema_version": health.matrix.schema_version,
            "version": health.matrix.version,
            "entry": entry,
            "note": health.note or None,
        },
    }


def _minimized_data(
    event: TraceEvent,
    index: int,
    behavior: _BehaviorAnalysis,
) -> dict[str, Any]:
    data = event.data
    event_type = event.event_type

    if event_type == EventType.SESSION_START:
        result = _copy_safe_fields(
            data,
            ("provider", "source", "mode", "hook_event", "redaction"),
        )
        if _is_entire_start(event):
            result.update(_entire_start_fields(data))
        omitted = sorted(set(data) - set(result))
        if omitted:
            result["omitted_fields"] = omitted
        return result

    if event_type == EventType.SESSION_END:
        result = _copy_safe_fields(data, ("exit_code", "success"))
        omitted = sorted(set(data) - set(result))
        if omitted:
            result["omitted_fields"] = omitted
        return result

    if event_type == EventType.TOOL_CALL:
        tool_name = str(data.get("tool_name", data.get("name", "")))
        arguments = data.get("arguments")
        argument_map = arguments if isinstance(arguments, Mapping) else {}
        result: dict[str, Any] = {
            "tool_name": tool_name or "unknown",
            "effect": _tool_effect(tool_name),
            "input_fields": _mapping_keys(argument_map),
            "content_omitted": True,
        }
        path_value = _first_value(argument_map, _PATH_KEYS)
        if path_value is None:
            path_value = _first_value(data, _PATH_KEYS)
        result.update(_path_category(path_value))
        state = behavior.calls.get(index)
        if state is not None:
            result.update({
                "operation_ref": state.ref,
                "attempt": state.attempt,
                "retry": state.retry,
                "recovery_attempt": state.recovery_attempt,
            })
        return result

    if event_type == EventType.TOOL_RESULT:
        result = {
            "result_fields": sorted(str(key) for key in data),
            "content_omitted": True,
        }
        outcome = behavior.outcomes.get(index)
        if outcome is not None:
            call_index, status = outcome
            result["outcome"] = status
            if index in behavior.skipped_tests:
                result["skipped_tests"] = behavior.skipped_tests[index]
                if tool_result_status(event)[1] == 0:
                    result["exit_code"] = 0
            state = behavior.calls.get(call_index)
            if state is not None:
                result["operation_ref"] = state.ref
                result["recovered"] = status == "succeeded" and state.recovery_attempt
        else:
            # Even an unpaired result can have explicit failure evidence,
            # such as is_error, that the minimized packet omits.
            result["outcome"] = tool_outcome(event)
        result.update(_copy_safe_fields(data, ("exit_code", "success", "ok")))
        return result

    if event_type == EventType.ERROR:
        outcome = behavior.outcomes.get(index)
        status = outcome[1] if outcome is not None else tool_outcome(event)
        result = {
            "failure": status == "failed",
            "outcome": status,
            "error_fields": sorted(str(key) for key in data),
            "content_omitted": True,
        }
        if outcome is not None:
            call_index, _status = outcome
            state = behavior.calls.get(call_index)
            if state is not None:
                result["operation_ref"] = state.ref
        return result

    if event_type in (EventType.FILE_READ, EventType.FILE_WRITE):
        result = {
            "effect": event_type.value,
            "content_omitted": True,
        }
        result.update(_path_category(_first_value(data, _PATH_KEYS)))
        if event_type == EventType.FILE_WRITE and data.get("source") == FILES_TOUCHED_SOURCE:
            result["source"] = FILES_TOUCHED_SOURCE
        return result

    if event_type in (EventType.LLM_REQUEST, EventType.LLM_RESPONSE):
        result = _copy_safe_fields(
            data,
            (
                "message_count",
                "input_tokens",
                "output_tokens",
                "total_tokens",
            ),
        )
        result["content_fields"] = sorted(str(key) for key in data)
        result["content_omitted"] = True
        return result

    if event_type in (EventType.SUBAGENT_START, EventType.SUBAGENT_STOP):
        result = _copy_safe_fields(data, ("agent_type",))
        result["child_session_recorded"] = bool(data.get("child_session_id"))
        result["content_fields"] = sorted(str(key) for key in data)
        result["content_omitted"] = True
        return result

    return {
        "content_fields": sorted(str(key) for key in data),
        "content_omitted": bool(data),
    }


def _minimize_events(
    meta: SessionMeta,
    events: Sequence[TraceEvent],
    behavior: _BehaviorAnalysis,
) -> tuple[tuple[TraceEvent, ...], dict[str, str]]:
    event_indices: dict[str, list[int]] = {}
    for index, event in enumerate(events):
        event_id = event_id_of(event)
        if event_id:
            event_indices.setdefault(event_id, []).append(index)
    packet_refs = {
        index: f"event-{index + 1:06d}"
        for index in range(len(events))
    }
    unique_event_refs = {
        event_id: packet_refs[indices[0]]
        for event_id, indices in event_indices.items()
        if len(indices) == 1
    }
    tool_refs = {packet_refs[index] for index in behavior.calls}
    checks = packet_checks(meta, events)
    minimized: list[TraceEvent] = []
    for index, event in enumerate(events):
        selected = copy.copy(event)
        selected.data = _minimized_data(event, index, behavior)
        if index in checks:
            selected.data["checks"] = checks[index]
        selected.event_id = packet_refs[index]
        selected.parent_id = unique_event_refs.get(parent_id_of(event), "")
        # Preserve the original correlation before dropping tool_use_id.
        # A parent alone might have conflicted with it, and operation_ref
        # identifies a group of retries, not a particular call.
        if index in behavior.outcomes:
            call_index, _ = behavior.outcomes[index]
            selected.parent_id = packet_refs[call_index]
        elif event.event_type == EventType.TOOL_RESULT or (
            event.event_type == EventType.ERROR and selected.parent_id in tool_refs
        ):
            selected.parent_id = ""
        selected.prev_hash = ""
        selected.tenant_id = ""
        minimized.append(selected)
    return tuple(minimized), unique_event_refs


def _minimize_annotations(
    annotations: Sequence[Annotation],
    event_refs: Mapping[str, str],
) -> tuple[Annotation, ...]:
    selected: list[Annotation] = []
    for annotation in annotations:
        if annotation.shareable is not True:
            continue
        minimized = copy.copy(annotation)
        minimized.annotation_id = f"annotation-{len(selected) + 1:06d}"
        minimized.event_id = event_refs.get(annotation.event_id, "")
        minimized.author = ""
        selected.append(minimized)
    return tuple(selected)


def _limitations(include_content: bool) -> list[str]:
    limitations = [
        "The packet contains only captured evidence and cannot prove that uncaptured actions did not occur.",
        "Heuristic redaction can miss secrets and personal data.",
        "Local SHA-256 digests are integrity references, not independent signatures or timestamps.",
    ]
    if include_content:
        limitations.append(
            "Full-content mode may contain secrets, personal data, commands, paths, and proprietary material."
        )
    else:
        limitations.append(
            "Prompts, responses, commands, paths, tool inputs, tool results, and other content-rich values are omitted."
        )
    return limitations


def _build_manifest(
    *,
    meta: SessionMeta,
    source_events: Sequence[TraceEvent],
    selected_events: Sequence[TraceEvent],
    selected_annotations: Sequence[Annotation],
    preview: DisclosurePreview,
    health: HealthReport,
    behavior: BehaviorSummary,
    include_content: bool,
    entire: dict[str, Any] | None,
) -> dict[str, Any]:
    mode = "include_content" if include_content else "minimized"
    health_payload = _health_manifest_payload(health)
    manifest: dict[str, Any] = {
        "schema": EVIDENCE_PACKET_SCHEMA,
        "schema_version": EVIDENCE_PACKET_SCHEMA_VERSION,
        "tool": {"name": "agent-strace", "version": __version__},
        "mode": mode,
        "session": {
            "session_id": meta.session_id,
            "started_at": meta.started_at,
            "ended_at": meta.ended_at,
            "event_count": len(source_events),
        },
        "disclosure": preview.to_dict(),
        "provenance": {
            "provider": health.result.provider or "unknown",
            "provider_source": health.provider.source or "unknown",
            "conflicting_providers": list(health.provider.conflicting),
            "capture_method": health.result.capture_method or "unknown",
            "capture_matrix_version": health.result.capture_matrix_version or "unknown",
            "evidence_source": session_source(ENTIRE_SOURCE_LINK if entire else ""),
            "entire_checkpoint": entire,
        },
        "evidence_health": health_payload,
        "behavior": behavior.to_dict(),
        "privacy": {
            "source_trace_unchanged": True,
            "content": "included" if include_content else "omitted",
            "annotations": (
                "all_included"
                if include_content
                else "explicitly_shareable_only"
            ),
            "redaction": health.redaction.to_dict(),
            "anonymization": {
                "mode": "not_applied",
                "reason": (
                    "explicit_full_content_mode"
                    if include_content
                    else "identity-rich content omitted by packet minimization"
                ),
                "replacement_count": 0,
            },
        },
        "integrity": {
            "algorithm": "sha256",
            "source_trace_digest_scope": (
                "canonical session metadata and decoded ordered source events"
            ),
            "source_trace_sha256": source_trace_digest(meta, source_events),
            "packet_events_digest_scope": "canonical selected packet events",
            "packet_events_sha256": _digest(
                [_event_dict(event) for event in selected_events]
            ),
            "included_annotations_digest_scope": (
                "canonical annotations included in the selected packet mode"
            ),
            "included_annotations_sha256": _digest(
                [_annotation_dict(annotation) for annotation in selected_annotations]
            ),
            "manifest_digest_scope": "canonical manifest with manifest_sha256 omitted",
        },
        "limitations": _limitations(include_content),
    }
    manifest["integrity"]["manifest_sha256"] = _digest(manifest)
    return manifest


def build_evidence_packet(
    store: TraceStore,
    session_id: str,
    *,
    include_content: bool = False,
) -> EvidencePacket:
    """Build a packet without modifying the source trace or annotation sidecar."""
    meta = store.load_meta(session_id)
    source_events = tuple(store.load_events(session_id))
    require_object_event_data(source_events)
    source_annotations = tuple(load_annotations(store, session_id))
    behavior = _behavior_analysis(source_events)
    if include_content:
        # Code state holds file paths and content hashes for local use only.
        selected_events = tuple(copy.copy(event) for event in source_events)
        for event in selected_events:
            event.data = without_code_state(event.data)
        selected_annotations = source_annotations
    else:
        selected_events, event_refs = _minimize_events(meta, source_events, behavior)
        selected_annotations = _minimize_annotations(source_annotations, event_refs)
    health = assess_session(
        store,
        session_id,
        meta,
        source_events,
        load_capture_matrix(),
    )
    known_gap_count = sum(
        reason.kind.value == "provider_limitation"
        for reason in health.result.reasons
    )
    preview = build_disclosure_preview(
        source_events,
        annotation_count=len(selected_annotations),
        source_annotation_count=len(source_annotations),
        include_content=include_content,
        evidence_health_status=health.result.status.value,
        known_gap_count=known_gap_count,
        redaction_mode=health.redaction.mode,
        anonymization_mode=(
            "not_applied_explicit_content"
            if include_content
            else "not_needed_content_omitted"
        ),
        provider=health.result.provider or "unknown",
        capture_method=health.result.capture_method or "unknown",
        capture_matrix_version=health.result.capture_matrix_version or "unknown",
    )
    manifest = _build_manifest(
        meta=meta,
        source_events=source_events,
        selected_events=selected_events,
        selected_annotations=selected_annotations,
        preview=preview,
        health=health,
        behavior=behavior.summary,
        include_content=include_content,
        entire=(
            _entire_provenance(meta, source_events)
            if health.provider.provider == ENTIRE_PROVIDER
            else None
        ),
    )
    return EvidencePacket(
        meta=meta,
        events=selected_events,
        annotations=selected_annotations,
        preview=preview,
        health=health,
        behavior=behavior.summary,
        manifest=manifest,
    )
