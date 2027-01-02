"""Evidence health for one recorded session (``agent-strace health``).

Adapts session metadata, hook state and the packaged capture matrix into
:func:`agent_trace.evidence_health.assess_evidence_health`. The core stays free
of file and metadata access; this module is the CLI adapter around it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from dataclasses import asdict, dataclass, replace
from importlib import resources
from typing import Any, Sequence, TextIO

from .agent_transcript_import import TRANSCRIPT_START_MODES
from .backfill import hook_agent_names
from .amp_import import IMPORT_MODE as AMP_MODE
from .amp_import import PROVIDER as AMP_PROVIDER
from .claude_action_import import IMPORT_MODE as CLAUDE_ACTION_MODE
from .claude_action_import import SOURCE as CLAUDE_ACTION_PROVIDER
from .correlation import correlate_tool_events
from .disclosure import count_redacted_events
from .entire_checkpoint import ENTIRE_MODE, ENTIRE_PROVIDER
from .entire_signature import (
    NOT_GRADED as SIGNATURE_NOT_GRADED,
    CheckpointSignature,
    check_signatures,
    describe_signature,
    signature_warnings,
)
from .event_data import (
    MASKING_ERROR,
    MASKING_ERROR_KEY,
    MASKING_KEY,
    MASKING_ON,
    MASKING_PACKS_KEY,
    MASKING_PATTERNS_KEY,
)
from .evidence_health import (
    EvidenceHealthReasonKind,
    EvidenceHealthResult,
    EvidenceHealthStatus,
    assess_evidence_health,
)
from .external_evidence import (
    NOT_GRADED,
    ExternalEvidence,
    ExternalEvidenceError,
    external_from_args,
    is_checkpoint_id,
    signal_lines,
)
from .hook_config import (
    claude_retention_warning,
    ADDED,
    CHANGED,
    ENTRY_REMOVED,
    REMOVED,
    HookConfigReport,
    hook_config_report,
)
from .hooks import (
    CAPTURE_METADATA_ONLY,
    CAPTURE_MODE_KEY,
    IMPLICIT_SESSION_SOURCE,
    OMITTED,
    REDACTION_MODE_KEY,
    REDACTION_OFF,
    REDACTION_ON,
    _PROVIDER_AGENT,
)
from .identifiers import PACKS, TAG_RE
from .inert import inert
from .models import EventType, SessionMeta, TraceEvent, usable_count, usable_object, usable_text, usable_time
from .store import (
    AmbiguousSessionPrefixError,
    CorruptSessionMetaError,
    InvalidSessionIDError,
    RefusedSessionError,
    TraceStore,
)
from .style import style_for
from .working_tree import WorkingTreeReport, session_working_tree

CAPTURE_MATRIX_RESOURCE = "capture_matrix.json"
CAPTURE_MATRIX_SCHEMA_VERSION = 1

REDACTION_MIXED = "mixed"
MASKING_MIXED = "mixed"
REDACTION_NOT_RECORDED = "not_recorded"
_RECORDED_REDACTION_MODES = (REDACTION_ON, REDACTION_OFF)
# Importer session_start modes that record the redaction mode they applied.
_RECORDING_IMPORT_MODES = TRANSCRIPT_START_MODES | {ENTIRE_MODE, CLAUDE_ACTION_MODE, AMP_MODE}
_REDACTION_LABELS = {
    REDACTION_ON: "on (recorded at session start)",
    REDACTION_OFF: "off (recorded at session start)",
    REDACTION_NOT_RECORDED: "not recorded (this trace does not show whether redaction was on)",
}

_AGENT_PROVIDER = {agent: provider for provider, agent in _PROVIDER_AGENT.items()}
_PASSING_STATUSES = frozenset({EvidenceHealthStatus.HEALTHY, EvidenceHealthStatus.PARTIAL})
_ENTRY_FIELDS = (
    "id",
    "name",
    "capture_method",
    "verification_status",
    "tested_version",
    "last_verified",
    "coverage",
)
_SOURCE_LABELS = {
    "hook_events": "hook events",
    "hook_metadata": "hook metadata",
    "checkpoint_import": "Entire checkpoint import",
    "action_output_import": "Claude Code Action output import",
    "thread_export_import": "Amp thread export import",
}
_HOOK_CONFIG_LABELS = {
    CHANGED: "the hook settings changed",
    ADDED: "hook settings added",
    REMOVED: "hook settings removed",
    ENTRY_REMOVED: "the agent-strace entry is gone",
}
_UNRECORDED_PREVIEW = 20
_FINALIZED_LABELS = {
    True: "yes",
    False: "no (active-session marker present)",
    None: "unknown",
}


@dataclass(frozen=True)
class CaptureMatrix:
    """The provider capture matrix shipped in the package."""

    schema_version: int
    version: str
    providers: tuple[dict[str, Any], ...]

    def entry(self, provider: str) -> dict[str, Any] | None:
        for entry in self.providers:
            if entry["id"] == provider:
                return entry
        return None


def load_capture_matrix() -> CaptureMatrix:
    """Load the packaged capture matrix.

    ``version`` is the SHA-256 of the packaged bytes: a stable reference to the
    exact matrix revision that declared a provider limitation.
    """
    raw = resources.files("agent_trace").joinpath(CAPTURE_MATRIX_RESOURCE).read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("schema_version") != CAPTURE_MATRIX_SCHEMA_VERSION:
        raise ValueError("unsupported capture matrix schema_version")
    providers = data.get("providers")
    if not isinstance(providers, list):
        raise ValueError("capture matrix providers must be a list")
    for entry in providers:
        if not (
            isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and isinstance(entry.get("capture_method"), str)
            and isinstance(entry.get("coverage"), dict)
            and isinstance(entry.get("known_gaps"), list)
            and all(isinstance(gap, str) for gap in entry["known_gaps"])
            and _valid_event_types(entry.get("events_before_start", []))
            and _valid_event_types(entry.get("results_without_requests", []))
        ):
            raise ValueError("capture matrix provider entry is malformed")
    return CaptureMatrix(
        schema_version=CAPTURE_MATRIX_SCHEMA_VERSION,
        version="sha256:" + hashlib.sha256(raw).hexdigest(),
        providers=tuple(providers),
    )


def _valid_event_types(value: object) -> bool:
    if not isinstance(value, list):
        return False
    known = {event_type.value for event_type in EventType}
    return all(isinstance(item, str) and item in known for item in value)


@dataclass(frozen=True)
class BlindSpot:
    """A provider limitation declared by a capture-matrix entry."""

    source: str
    text: str
    capability: str = ""

    def to_dict(self) -> dict[str, str]:
        payload = {"source": self.source, "text": self.text}
        if self.capability:
            payload["capability"] = self.capability
        return payload


def blind_spots_for(entry: dict[str, Any]) -> tuple[BlindSpot, ...]:
    """Return the limitations an entry declares, and nothing else.

    Every ``known_gaps`` string is used verbatim, followed by one line per
    ``coverage`` capability marked ``unavailable``. ``provider_defined``
    coverage adds no line; the entry's own gaps describe it.
    """
    spots = [
        BlindSpot("known_gaps", gap.strip())
        for gap in entry["known_gaps"]
        if gap.strip()
    ]
    name = entry.get("name") or entry["id"]
    for capability, value in entry["coverage"].items():
        if value == "unavailable":
            spots.append(
                BlindSpot(
                    "coverage",
                    f"Capture matrix: {capability} is unavailable for {name}.",
                    capability,
                )
            )
    return tuple(spots)


@dataclass(frozen=True)
class ProviderEvidence:
    """The hook provider of a session and where it was read from."""

    provider: str = ""
    source: str = ""
    conflicting: tuple[str, ...] = ()


def detect_provider(meta: SessionMeta, events: Sequence[TraceEvent]) -> ProviderEvidence:
    """Identify the hook provider from hook-written evidence only.

    The ``session_start`` and stop events written by hooks name the provider.
    Sessions whose first hook was not SessionStart fall back to the metadata
    the hooks write for them. A name chosen with ``record --name``, the SDK or
    an importer is never used, because it does not identify a hook surface.

    A session with no hook provider whose ``session_start`` was written by the
    Entire checkpoint reader gets the ``entire`` entry, and one the Claude
    Code Action reader wrote gets the ``claude-code-action`` entry. Their
    known gaps make the session ``partial`` at best, so the marker can only
    lower a status.

    An Amp thread import gets the ``amp-export`` entry even when hooks wrote
    to the session too: the plugin resumes an imported thread under the same
    session ID, and the imported part keeps its gaps.
    """
    if any(_is_import_start(event, AMP_MODE) for event in events):
        return ProviderEvidence(AMP_PROVIDER, "thread_export_import")
    providers = sorted({_AGENT_PROVIDER[name] for name in hook_agent_names(list(events))})
    if len(providers) > 1:
        return ProviderEvidence(conflicting=tuple(providers))
    if providers:
        return ProviderEvidence(providers[0], "hook_events")
    if _implicit_hook_session(meta):
        return ProviderEvidence(_AGENT_PROVIDER[meta.agent_name], "hook_metadata")
    if any(_is_import_start(event, ENTIRE_MODE) for event in events):
        return ProviderEvidence(ENTIRE_PROVIDER, "checkpoint_import")
    if any(_is_import_start(event, CLAUDE_ACTION_MODE) for event in events):
        return ProviderEvidence(CLAUDE_ACTION_PROVIDER, "action_output_import")
    return ProviderEvidence()


def _is_import_start(event: TraceEvent, mode: str) -> bool:
    return (
        event.event_type == EventType.SESSION_START
        and isinstance(event.data, dict)
        and event.data.get("mode") == mode
    )


@dataclass(frozen=True)
class DeclaredCapture:
    """Capture-matrix declarations passed to evidence health."""

    events_before_start: tuple[str, ...] = ()
    results_without_requests: tuple[str, ...] = ()


def declared_capture(
    meta: SessionMeta,
    events: Sequence[TraceEvent],
) -> DeclaredCapture:
    """Return what the hook provider's capture matrix entry declares.

    The provider comes from hook-written evidence only, as in
    :func:`detect_provider`. Only ``events_before_start`` and
    ``results_without_requests`` are read from its entry. A trace with no
    hook provider, a provider with no entry, and a matrix that cannot be
    loaded all declare nothing.
    """
    provider = detect_provider(meta, events).provider
    if not provider:
        return DeclaredCapture()
    try:
        entry = load_capture_matrix().entry(provider)
    except (OSError, ValueError):
        return DeclaredCapture()
    if entry is None:
        return DeclaredCapture()
    return DeclaredCapture(
        events_before_start=tuple(entry.get("events_before_start", [])),
        results_without_requests=tuple(entry.get("results_without_requests", [])),
    )


def _implicit_hook_session(meta: SessionMeta) -> bool:
    """Return True for metadata the hooks wrote because the first hook was not SessionStart."""
    agent_name = usable_text(meta.agent_name)
    implicit_command = f"{agent_name} ({IMPLICIT_SESSION_SOURCE})"
    return agent_name in _AGENT_PROVIDER and meta.command == implicit_command


def _has_active_marker(store: TraceStore, session_id: str) -> bool:
    """Return True when a hook active-session marker names ``session_id``."""
    try:
        markers = list(store.base_dir.glob(".active-session*"))
    except OSError:
        return False
    for marker in markers:
        try:
            if marker.is_symlink() or not marker.is_file():
                continue
            if marker.read_text(encoding="utf-8").strip() == session_id:
                return True
        except (OSError, ValueError):
            continue
    return False


def session_finalized_for(
    store: TraceStore,
    session_id: str,
    meta: SessionMeta,
    entry: dict[str, Any] | None,
) -> bool | None:
    """Return the ``session_finalized`` value passed to the core.

    ``True`` when the metadata records a usable end time. ``False`` only when
    the matrix says the provider captures ``session_end`` and a hook
    active-session marker still names the session. Otherwise ``None`` (not
    known).
    """
    if usable_time(meta.ended_at) is not None:
        return True
    if (
        entry is not None
        and entry["coverage"].get("session_end") == "captured"
        and _has_active_marker(store, session_id)
    ):
        return False
    return None


def _matrix_note(provider: ProviderEvidence, entry: dict[str, Any] | None) -> str:
    if entry is not None:
        return ""
    if provider.conflicting:
        return (
            f"Hook events name more than one provider ({', '.join(provider.conflicting)}); "
            "no capture-matrix entry was applied, so provider limitations were not assessed."
        )
    if not provider.provider:
        return (
            "Provider not identified from hook-written evidence; no capture-matrix entry "
            "was applied, so provider limitations were not assessed."
        )
    return (
        f"The capture matrix has no entry for provider {provider.provider!r}; "
        "provider limitations were not assessed."
    )


def event_type_counts(events: Sequence[TraceEvent]) -> dict[str, int]:
    """Count the observed event types, in ``EventType`` declaration order."""
    counts = Counter(event.event_type for event in events)
    return {kind.value: counts[kind] for kind in EventType if counts[kind]}


@dataclass(frozen=True)
class RedactionState:
    """Secret-redaction facts read from a trace. They never affect status.

    ``mode`` is what the session starts recorded: ``on`` or ``off`` when all
    of them recorded the same value, ``mixed`` when they differ or only some
    recorded one, and ``not_recorded`` when none did. ``session_start_modes``
    has one value per start, in order: an implicit start first when the first
    hook was not SessionStart, then each ``session_start`` event.
    """

    mode: str
    session_start_modes: tuple[str, ...]
    redacted_event_count: int
    metadata_redacted: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "session_start_modes": list(self.session_start_modes),
            "redacted_event_count": self.redacted_event_count,
            "metadata_redacted": self.metadata_redacted,
        }


def _session_start_redaction(event: TraceEvent) -> str:
    data = event.data if isinstance(event.data, dict) else {}
    mode = data.get(REDACTION_MODE_KEY)
    if mode in _RECORDED_REDACTION_MODES and (
        hook_agent_names([event]) or data.get("mode") in _RECORDING_IMPORT_MODES
    ):
        return mode
    return REDACTION_NOT_RECORDED


def redaction_state_for(meta: SessionMeta, events: Sequence[TraceEvent]) -> RedactionState:
    """Report redaction from what the trace records, without guessing the mode.

    Hooks record the mode on each ``session_start`` they write, and so do
    Copilot and Codex transcript imports, enrichment and the Entire checkpoint
    reader. Older traces and other capture paths read as ``not_recorded``.
    When the first hook was not SessionStart and resume or compact kept that
    metadata, the implicit start counts as ``not_recorded``. Zero redacted
    events does not prove that redaction was on.
    """
    starts = tuple(
        _session_start_redaction(event)
        for event in events
        if event.event_type == EventType.SESSION_START
    )
    if _implicit_hook_session(meta):
        starts = (REDACTION_NOT_RECORDED, *starts)
    recorded = set(starts) - {REDACTION_NOT_RECORDED}
    if not recorded:
        mode = REDACTION_NOT_RECORDED
    elif len(recorded) == 1 and REDACTION_NOT_RECORDED not in starts:
        mode = starts[0]
    else:
        mode = REDACTION_MIXED
    return RedactionState(
        mode=mode,
        session_start_modes=starts,
        redacted_event_count=count_redacted_events(events),
        metadata_redacted=meta.redacted is True,
    )


@dataclass(frozen=True)
class MaskingState:
    """Identifier masking as the session's starts recorded it. It never affects status.

    ``mode`` is ``on``, ``error`` when a start could not use its settings, or
    ``mixed`` when the starts differ or one recorded none.
    """

    mode: str
    identifiers: tuple[str, ...]
    pattern_count: int
    masked_event_count: int
    dropped_event_count: int

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "identifiers": list(self.identifiers)}


def masking_state_for(events: Sequence[TraceEvent]) -> MaskingState | None:
    """Report identifier masking from what the trace records, or None when it records none."""
    datas = [(event.event_type, usable_object(event.data)) for event in events]
    starts = [data for kind, data in datas if kind == EventType.SESSION_START]
    dropped = sum(MASKING_ERROR_KEY in data for _, data in datas)
    modes = {mode if (mode := data.get(MASKING_KEY)) in (MASKING_ON, MASKING_ERROR) else "" for data in starts}
    if modes <= {""} and not dropped:
        return None
    packs = [data.get(MASKING_PACKS_KEY) for data in starts]
    return MaskingState(
        mode=modes.pop() if len(modes) == 1 and modes != {""} else MASKING_MIXED,
        identifiers=tuple(pack for pack in PACKS if any(isinstance(names, list) and pack in names for names in packs)),
        pattern_count=max((usable_count(data.get(MASKING_PATTERNS_KEY)) for data in starts), default=0),
        masked_event_count=sum(
            TAG_RE.search(json.dumps(data, ensure_ascii=False, default=str)) is not None for _, data in datas
        ),
        dropped_event_count=dropped,
    )


@dataclass(frozen=True)
class ToolEvidence:
    """One call in stream order. Event numbers start at one, including non-tool events."""

    call_event: int
    outcome: str
    outcome_event: int | None = None
    reply: str | None = None


# hooks.handle_post_tool stores this in place of a failure with no output.
_NO_FAILURE_TEXT = "tool call failed"


def reply_state(event: TraceEvent) -> str:
    """Report explicit capture markers without judging the content or the tool.

    An error event, such as a hooked Claude Code PostToolUseFailure, keeps
    its text in ``error``.
    """
    data = usable_object(event.data)
    fields = ("result", "output", "content_preview", "stdout", "stderr")
    empty: tuple = (None, "", [], {})
    if event.event_type == EventType.ERROR:
        fields, empty = ("error", *fields), (*empty, _NO_FAILURE_TEXT)
    values = [data.get(key) for key in fields]
    if (
        data.get("content_omitted") is True
        or data.get(CAPTURE_MODE_KEY) == CAPTURE_METADATA_ONLY
        or OMITTED in values
    ):
        return "omitted"
    if (
        data.get("output_truncated") is True
        or data.get("truncated") is True
        or any(isinstance(v, str) and v.rstrip().endswith("... (truncated)") for v in values)
    ):
        return "truncated"
    return "recorded" if any(v not in empty for v in values) else "absent"


def tool_evidence_for(events: Sequence[TraceEvent]) -> tuple[ToolEvidence, ...]:
    """Describe only uncontested links, independently of the health grade."""
    links = correlate_tool_events(events, strict=True)
    outcomes = {call: result for result, call in links.outcome_calls.items()}
    rows = []
    for call, state in links.call_outcomes.items():
        outcome = outcomes.get(call)
        if outcome is None:
            reason = "ambiguous" if state == "ambiguous_result" else "missing"
            rows.append(ToolEvidence(call + 1, reason))
        else:
            reply = reply_state(events[outcome]) if state == "recorded_result" else None
            rows.append(ToolEvidence(call + 1, state, outcome + 1, reply))
    return tuple(rows)


@dataclass(frozen=True)
class HealthReport:
    """An evidence-health result plus the inputs the CLI supplied to the core."""

    session_id: str
    result: EvidenceHealthResult
    provider: ProviderEvidence
    session_finalized: bool | None
    matrix: CaptureMatrix
    entry: dict[str, Any] | None
    blind_spots: tuple[BlindSpot, ...]
    note: str
    event_types: dict[str, int]
    redaction: RedactionState
    external: ExternalEvidence | None = None
    # Set for an Entire session: the signature state of each of its checkpoints.
    checkpoint_signatures: tuple[CheckpointSignature, ...] | None = None
    # Set when the session's hooks recorded the hook settings they ran from.
    hook_config: HookConfigReport | None = None
    # Set when the session's hooks recorded the state of the working tree.
    working_tree: WorkingTreeReport | None = None
    retention_warning: str | None = None
    tool_evidence: tuple[ToolEvidence, ...] | None = None
    # Set when the session's hooks recorded that they mask identifiers.
    masking: MaskingState | None = None

    @property
    def exit_code(self) -> int:
        return 0 if self.result.status in _PASSING_STATUSES else 1

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"session_id": self.session_id}
        payload.update(self.result.to_dict())
        payload["session_finalized"] = self.session_finalized
        payload["provider_source"] = self.provider.source or None
        payload["event_types"] = dict(self.event_types)
        payload["redaction"] = self.redaction.to_dict()
        if self.masking is not None:
            payload["masking"] = self.masking.to_dict()
        payload["capture_matrix"] = {
            "schema_version": self.matrix.schema_version,
            "version": self.matrix.version,
            "entry": (
                None
                if self.entry is None
                else {key: self.entry.get(key) for key in _ENTRY_FIELDS}
            ),
            "blind_spots": [spot.to_dict() for spot in self.blind_spots],
            "note": self.note or None,
        }
        if self.external is not None:
            payload["external"] = self.external.to_dict()
        if self.checkpoint_signatures is not None:
            payload["checkpoint_signatures"] = [
                signature.to_dict() for signature in self.checkpoint_signatures
            ]
        if self.retention_warning:
            payload["retention_warning"] = self.retention_warning
        if self.hook_config is not None:
            payload["hook_config"] = self.hook_config.to_dict()
        if self.working_tree is not None:
            payload["working_tree"] = self.working_tree.to_dict()
        if self.tool_evidence is not None:
            payload["tool_evidence"] = [asdict(row) for row in self.tool_evidence]
        return payload


def assess_session(
    store: TraceStore,
    session_id: str,
    meta: SessionMeta,
    events: Sequence[TraceEvent],
    matrix: CaptureMatrix,
) -> HealthReport:
    """Assess one loaded session against its capture-matrix entry."""
    provider = detect_provider(meta, events)
    entry = matrix.entry(provider.provider) if provider.provider else None
    blind_spots = blind_spots_for(entry) if entry is not None else ()
    finalized = session_finalized_for(store, session_id, meta, entry)
    result = assess_evidence_health(
        events,
        provider=provider.provider,
        capture_method=entry["capture_method"] if entry is not None else "",
        capture_matrix_version=matrix.version if entry is not None else "",
        provider_blind_spots=[spot.text for spot in blind_spots],
        session_finalized=finalized,
        allowed_pre_start_event_types=(
            entry.get("events_before_start", []) if entry is not None else ()
        ),
        allowed_unrequested_result_types=(
            entry.get("results_without_requests", []) if entry is not None else ()
        ),
    )
    return HealthReport(
        session_id=session_id,
        result=result,
        provider=provider,
        session_finalized=finalized,
        matrix=matrix,
        entry=entry,
        blind_spots=blind_spots,
        note=_matrix_note(provider, entry),
        event_types=event_type_counts(events),
        redaction=redaction_state_for(meta, events),
        masking=masking_state_for(events),
    )


def _redaction_text(redaction: RedactionState) -> str:
    if redaction.mode == REDACTION_MIXED:
        starts = ", ".join(mode.replace("_", " ") for mode in redaction.session_start_modes)
        return f"mixed (session starts: {starts})"
    return _REDACTION_LABELS[redaction.mode]


def _hook_config_text(hook_config: HookConfigReport) -> str:
    earlier = hook_config.compared_with
    if hook_config.changes:
        return f"changed since session {earlier}" if earlier else "changed during this session"
    if hook_config.omitted:
        return "not compared: this copy omits the hook file paths, digests or directory"
    return f"unchanged since session {earlier}" if earlier else "no earlier session to compare with"


def _working_tree_text(working_tree: WorkingTreeReport) -> str:
    if not working_tree.compared:
        reason = working_tree.unavailable.replace("_", " ")
        return f"not compared ({inert(reason)})" if reason else "not compared: no state at both the start and the end"
    count = len(working_tree.unrecorded)
    if not count:
        return "no change without a file event"
    return f"{count} file{'s' if count != 1 else ''} changed with no file event"


_STATUS_COLOURS = {
    EvidenceHealthStatus.HEALTHY: "green",
    EvidenceHealthStatus.PARTIAL: "yellow",
    EvidenceHealthStatus.UNKNOWN: "yellow",
    EvidenceHealthStatus.INVALID: "red",
}


_MASKING_LABELS = {
    MASKING_ON: "on at session start",
    MASKING_ERROR: "its settings could not be used at session start",
    MASKING_MIXED: "not on at each session start",
}


def masking_text(masking: MaskingState) -> str:
    """Return one line on what was masked."""
    what = list(masking.identifiers)
    if masking.pattern_count:
        what.append(f"{masking.pattern_count} pattern{'s' if masking.pattern_count > 1 else ''}")
    text = _MASKING_LABELS[masking.mode] + (f" ({', '.join(what)})" if what else "")
    count = masking.masked_event_count
    text += f", tags in {count} event{'' if count == 1 else 's'}"
    if masking.dropped_event_count:
        text += f", content of {masking.dropped_event_count} dropped"
    return text


def format_health_text(report: HealthReport, out: TextIO) -> None:
    """Write the text report. Colour only when *out* is a terminal."""
    result = report.result
    s = style_for(out)
    w = out.write
    status = result.status.value
    w(f"Evidence health: {s.paint(status, 'bold', _STATUS_COLOURS.get(result.status, 'yellow'))}\n")
    w(f"Session:   {s.dim(report.session_id)}\n")
    if report.retention_warning:
        w(f"{s.paint('WARNING:', 'bold', 'yellow')} {report.retention_warning}\n")
    provider = result.provider or "unknown"
    if report.provider.source:
        provider += f" (from {_SOURCE_LABELS[report.provider.source]})"
    w(f"Provider:  {provider}\n")
    w(f"Finalized: {_FINALIZED_LABELS[report.session_finalized]}\n")
    w(f"Events:    {result.event_count}\n")
    types = ", ".join(f"{kind} {count}" for kind, count in report.event_types.items())
    w(f"Types:     {types or 'none'}\n")
    redaction = report.redaction
    w(f"Redaction: {_redaction_text(redaction)}\n")
    redacted = f"{redaction.redacted_event_count} of {result.event_count} events"
    if redaction.metadata_redacted:
        redacted += ", plus session metadata"
    w(f"Redacted:  {redacted}\n")
    if report.masking is not None:
        w(f"Masking:   {masking_text(report.masking)}\n")
    if report.hook_config is not None:
        w(f"Hooks:     {_hook_config_text(report.hook_config)}\n")
        for change in report.hook_config.changes:
            w(f"  - {inert(change.path)}: {_HOOK_CONFIG_LABELS[change.change]}\n")
    if report.working_tree is not None:
        w(f"Files:     {_working_tree_text(report.working_tree)}\n")
        for changed in report.working_tree.unrecorded[:_UNRECORDED_PREVIEW]:
            w(f"  - {inert(changed.path)}{changed.describe()}\n")
        if (more := len(report.working_tree.unrecorded) - _UNRECORDED_PREVIEW) > 0:
            w(f"  - and {more} more\n")

    observed = [r for r in result.reasons if r.kind == EvidenceHealthReasonKind.OBSERVED]
    limitations = [
        r for r in result.reasons if r.kind == EvidenceHealthReasonKind.PROVIDER_LIMITATION
    ]

    w(f"\nObserved ({len(observed)}):\n")
    for reason in observed:
        w(f"  - {reason.code}: {reason.message}\n")
    if not observed:
        w("  none\n")

    w(f"\nProvider limitations ({len(limitations)}):\n")
    for reason in limitations:
        w(f"  - {reason.message}\n")
    if not limitations:
        w("  none declared\n" if report.entry is not None else "  not assessed\n")

    w("\n")
    if report.entry is not None:
        entry = report.entry
        w(
            f"Capture matrix: {entry.get('name') or entry['id']} ({entry['id']}), "
            f"capture_method {entry['capture_method']}, "
            f"verification_status {entry.get('verification_status') or 'unknown'}\n"
        )
    else:
        w("Capture matrix: no entry applied\n")
        w(f"Note: {report.note}\n")
    w(f"Matrix version: {report.matrix.version}\n")
    if report.checkpoint_signatures is not None:
        format_signature_text(report.checkpoint_signatures, out)
    if report.external is not None:
        format_external_text(report.external, out)
    if report.tool_evidence is not None:
        w("\nTool evidence (events numbered from 1):\n")
        if not report.tool_evidence:
            w("  no tool calls recorded\n")
        for row in report.tool_evidence:
            detail = row.outcome
            if row.outcome_event is not None:
                kind = "result" if row.outcome == "recorded_result" else "error"
                detail = f"{kind} #{row.outcome_event}"
            if row.reply is not None:
                detail += f" (reply {row.reply})"
            w(f"  call #{row.call_event}: {detail}\n")


def format_signature_text(signatures: Sequence[CheckpointSignature], out: TextIO) -> None:
    w = out.write
    w(f"\nCheckpoint signatures ({len(signatures)}):\n")
    for signature in signatures:
        w(f"  - {describe_signature(signature)}\n")
    if not signatures:
        w("  none: the session names no checkpoint\n")
    for warning in signature_warnings(signatures):
        w(f"  WARNING: {warning}\n")
    w(f"  {SIGNATURE_NOT_GRADED}\n")


def entire_checkpoint_ids(events: Sequence[TraceEvent]) -> list[str]:
    """Return the checkpoint IDs an imported Entire session names, in order."""
    ids: list[str] = []
    for event in events:
        if not _is_import_start(event, ENTIRE_MODE):
            continue
        value = event.data.get("checkpoint_ids")
        if isinstance(value, list):
            ids.extend(item for item in value if isinstance(item, str) and is_checkpoint_id(item))
    return list(dict.fromkeys(ids))


def format_external_text(external: ExternalEvidence, out: TextIO) -> None:
    w = out.write
    w(f"\nExternal evidence ({external.inputs()}):\n")
    for line in signal_lines(external):
        w(f"  - {line}\n")
    w(f"  {NOT_GRADED}\n")


def _resolve_session(store: TraceStore, requested: str | None) -> str | None:
    if not requested:
        return store.get_latest_session_id()
    try:
        if store.session_exists(requested):
            return requested
        return store.find_session(requested)
    except (
        CorruptSessionMetaError,
        AmbiguousSessionPrefixError,
        InvalidSessionIDError,
    ):
        raise
    except ValueError:
        return None


def cmd_health(args: argparse.Namespace) -> int:
    """Report evidence health for one session. Exit 0 for healthy or partial."""
    store = TraceStore(args.trace_dir)
    requested = getattr(args, "session_id", None)
    session_id = _resolve_session(store, requested)
    if not session_id:
        if requested:
            sys.stderr.write(f"Session not found: {requested}\n")
        else:
            sys.stderr.write("No sessions found.\n")
        return 1

    try:
        matrix = load_capture_matrix()
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"Could not load the packaged capture matrix: {exc}\n")
        return 1

    try:
        meta = store.load_meta(session_id)
        events = store.load_events(session_id)
    except (CorruptSessionMetaError, RefusedSessionError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        sys.stderr.write(f"Could not read session {session_id}: {exc}\n")
        return 1

    report = assess_session(store, session_id, meta, events, matrix)
    try:
        external = external_from_args(args)
    except ExternalEvidenceError as exc:
        sys.stderr.write(f"health: {exc}\n")
        return 2
    if external is not None:
        report = replace(report, external=external)
    if report.provider.provider == "claude":
        from .retention import RetentionConfig

        try:
            warning = claude_retention_warning(RetentionConfig.load().min_age_days)
        except (OSError, ValueError):
            warning = "Could not read retention policy to compare transcript lifetime."
        report = replace(report, retention_warning=warning)
    if report.provider.provider == ENTIRE_PROVIDER:
        signatures = check_signatures(
            entire_checkpoint_ids(events), getattr(args, "commits", None) or "",
        )
        report = replace(report, checkpoint_signatures=signatures)
    report = replace(
        report,
        hook_config=hook_config_report(store, meta, events),
        working_tree=session_working_tree(store, session_id, events),
    )
    if getattr(args, "tool_evidence", False):
        report = replace(report, tool_evidence=tool_evidence_for(events))
    if getattr(args, "format", "text") == "json":
        sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
    else:
        format_health_text(report, sys.stdout)
    return report.exit_code
