"""Pull-request reviewability check (``agent-strace review``).

Reports what the captured authoring sessions show about a branch: rationale,
scope, validation, stewardship, and evidence health. Each finding has a
status, an evidence source, and a confidence. A repository threshold decides
which findings fail the check.

The output is deterministic. It never prints prompt text, command strings, or
tool output. It reports counts, fixed labels, and display-safe file paths.
"""

from __future__ import annotations

import argparse
import bisect
import html
import json
import os
import posixpath
import re
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence, TextIO

from .approval import list_requests
from .ci_crosscheck import (
    CIResult,
    Claim,
    apply_crosscheck,
    ci_history_is_incomplete,
    ci_line,
    ci_note_lines,
    claim_phrase,
    crosscheck_line,
    read_ci,
    reads_ci,
)
from .correlation import correlate_tool_events
from .coverage_report import (
    CoverageReport,
    apply_coverage,
    compare_coverage,
    coverage_cell,
    coverage_lines,
    is_code_path,
    is_test_path,
    read_coverage,
)
from .check_selection import SelectionReader, ran_no_tests, uncovered_failures
from .cognitive_debt import _remote_identity
from .disclosure_check import (
    CONFIG_KEYS as DISCLOSURE_KEYS,
    DisclosureConfig,
    DisclosureConfigError,
    DisclosureResult,
    assess_disclosure,
    parse_config as parse_disclosure_config,
    with_pr_body,
)
from .entire_checkpoint import ImportedSession, checkpoints_in_range, entire_store
from .entire_signature import (
    NOT_GRADED as SIGNATURE_NOT_GRADED,
    STATES as SIGNATURE_STATES,
    CheckpointSignature,
    check_signatures,
    describe_signature,
    signature_warnings,
)
from .event_data import (
    NonObjectEventDataError,
    UnusableTimestampError,
    app_generated_prompt,
    event_paths,
    is_edit,
    is_redacted,
    require_object_event_data,
    require_usable_timestamps,
    tool_arguments,
)
from .external_evidence import (
    AGENT_AIDER,
    AGENT_CLAUDE_CODE,
    AGENT_COPILOT_CLOUD,
    AGENT_NAMES,
    MAX_COMMITS,
    NOT_GRADED,
    SOURCE_AGENT_AUTHOR,
    SOURCE_AGENT_COAUTHOR,
    SOURCE_AIDER_NAME,
    SOURCE_CLAUDE_OTEL,
    SOURCE_CLAUDE_SESSION,
    SOURCE_COPILOT,
    SOURCE_MADE_WITH,
    ExternalEvidence,
    ExternalEvidenceError,
    _git as _git_output,
    external_from_args,
    read_commits,
    signal_lines,
)
from .delegated_review import session_reviews
from .dependency_changes import MAX_LISTED, dependency_changes
from .destructive import destructive_commands, destructive_facts, load_production_markers
from .git_trailer import (
    TRAILER_LINK as _TRAILER_LINK,
    UnknownTrailerSession,
    resolve_commit_trailers,
)
from .health import CaptureMatrix, assess_session, detect_provider, load_capture_matrix
from .inert import inert
from .forge_actions import ForgeAction, has_repeater, mcp_action, run_scripts, shell_actions
from .installed_packages import (
    UNKNOWN_HOST,
    InstallTarget,
    first_named,
    install_targets,
    package_key,
    shell_scripts,
)
from .models import (
    EventType,
    SessionMeta,
    TraceEvent,
    usable_count,
    usable_object,
    usable_time,
)
from .capture_config import capture_config_changes
from .capture_settings import LineBreakError, strict_config_lines
from .masked_exit import call_command
from .opencode_shell import ShellEvidence, shell_evidence
from .own_scripts import own_script_runs
from .read_context import format_read_summary
from .pr_comment import (
    PRCommentError,
    _code_span,
    _display_path,
    _file_activity,
    _is_apply_patch,
    _outside_code_spans,
    _patch_targets,
    _path_from_event,
    _table_text,
    _unapplied_patches,
    current_branch,
    head_commit_timestamp,
    merge_group_range,
    merge_queue_branch,
    merge_queue_pull_request,
    pull_request_base_branch,
    pull_request_head_sha,
    resolve_merge_queue_branch,
    select_sessions_with_link,
    session_file_activity,
)
from .test_independence import Independence
from .runner_log import RunnerLogs, logged_segment
from .shell_split import write_targets
from .session_paths import (
    absolute_cwd as _absolute_cwd,
    command_text as _command_text,
    is_shell_call as _is_shell_call,
    normalise_path as _normalise_path,
    session_cwd as _session_cwd,
    shell_writes as _shell_writes,
)
from .session_worktrees import (
    GitStep,
    RepoTrees,
    SessionPlace,
    git_steps,
    listed_worktrees,
    real_path,
    tracked_directories,
)
from .assertion_changes import assertion_notice
from . import test_transitions
from .runner_summary import NoPass, output_text, retry_notice, summary_evidence
from .suppression_changes import suppression_evidence
from .network_activity import (
    analyse_sessions as _analyse_network,
    normalize_allow_host as _normalize_allow_host,
)
from .numeric_changes import confirmed_diffs, numeric_changes
from .session_outcome import retry_evidence, tool_result_status as _result_status
from .validation_commands import (
    _VALIDATION_PREFIXES as _VALIDATION_PREFIXES,
    ShellShape as _ShellShape,
    run_shape as _run_shape,
    segment_label as _segment_label,
    shell_shape as _shell_shape,
)
from .stated_purpose import describes_test, is_intent_marker, session_goal
from .store import TraceStore, validate_stored_id
from .style import pad, style_for
from .tickets import (
    MAX_CHANGE_TICKETS,
    MAX_SUBJECT_CHARS,
    find_tickets,
    load_patterns,
    merge_tickets,
    recorded_tickets,
)
from .working_tree import session_working_tree

SCHEMA_VERSION = 1

STATUSES = ("present", "partial", "missing", "inconclusive")
CONFIDENCES = ("low", "medium", "high")
FINDINGS = ("rationale", "scope", "validation", "stewardship", "evidence")
FINDING_LABELS = {
    "rationale": "Rationale",
    "scope": "Scope",
    "validation": "Validation",
    "stewardship": "Stewardship",
    "evidence": "Evidence health",
}
LINK_LABELS = {
    "explicit": "named on the command line",
    "branch": "session git branch matches the PR branch",
    "file_overlap": "session wrote files the PR changes",
    "commit_trailer": "named by an Agent-Strace-Session commit trailer",
    "file_overlap_other_branch": (
        "session wrote files the PR changes, but was recorded on another branch"
    ),
    "file_overlap_unverified": (
        "session wrote files the PR changes, but its repository and branch are not known"
    ),
    "branch_unverified": (
        "session was on the PR branch, but wrote none of the files the PR changes "
        "while it was made"
    ),
    "commit_time": "closest session start to the head commit time (no branch match)",
    "latest": "latest session (no branch or commit to match)",
    "note": "review note on the head commit",
    "note_rewritten": "review note copied to the head from another commit",
    "note_commit": "review note on an older commit of the branch",
    "note_patch_id": "review note on a commit with the same patch ID",
    "entire_checkpoint": "Entire checkpoint named by an Entire-Checkpoint trailer in --commits",
    "none": "no session linked",
}
# Where a linked session's evidence came from, by link. Any other link is a
# session in the trace directory, recorded by hooks or added with ``import``.
SESSION_SOURCES = {
    "note": "review note",
    "note_rewritten": "review note",
    "note_commit": "review note",
    "note_patch_id": "review note",
    "entire_checkpoint": "Entire checkpoint",
}
DEFAULT_CONFIG_PATHS = (".agent-strace.yaml", ".agent-strace.yml", ".agent-strace.json")
DOCS_URL = "https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/review.md"

_STRONG_LINKS = frozenset({"explicit", "branch", "file_overlap", "commit_trailer", "entire_checkpoint"})
# Links that make the evidence ``linked``. Any other link is ``weak``.
_LINKED_LINKS = _STRONG_LINKS | {"note"}
# Links chosen by time alone. When the PR's changed files are known, they are
# checked against the files each session wrote.
_TIME_LINKS = frozenset({"commit_time", "latest"})
EVIDENCE_STATES = ("linked", "weak", "none")
# share writes the HTML-escaped session ID into the packet title. A stored ID
# may be a legacy one, with spaces, Unicode, or more than 128 characters.
_PACKET_TITLE_RE = re.compile(rb"<title>agent-trace: ([^<\r\n]{1,2048})</title>")
_PERMISSION_MODE_RE = re.compile(r"^[A-Za-z][A-Za-z_-]{0,31}$")
_PATH_PREVIEW = 5
_MAX_NUMERIC = 50
_SESSION_PREVIEW = 10

class ReviewConfigError(ValueError):
    """The review threshold in a flag or config file is not valid."""


@dataclass(frozen=True)
class Finding:
    """One reviewability finding."""

    name: str
    status: str
    confidence: str
    source: str
    detail: str
    facts: dict[str, Any] = field(default_factory=dict)
    # Session and source call index for the last run of each check. These
    # positions only apply to the assessed snapshot, never the public JSON.
    check_calls: Mapping[str, tuple[str, int]] = field(
        default_factory=dict, repr=False, compare=False,
    )

    numeric_sources: tuple[tuple[str, float], ...] = field(default=(), repr=False, compare=False)

    @property
    def label(self) -> str:
        return FINDING_LABELS[self.name]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "confidence": self.confidence,
            "source": self.source,
            "detail": self.detail,
            "facts": self.facts,
        }


@dataclass(frozen=True)
class Threshold:
    """Which findings fail the check."""

    fail_on: tuple[str, ...] = ("missing",)
    min_confidence: str = "medium"
    findings: tuple[str, ...] = FINDINGS
    source: str = "default"
    numeric_paths: tuple[str, ...] = field(default=(), repr=False, compare=False)
    network_allow: tuple[str, ...] = field(default=(), repr=False, compare=False)

    def fails(self, finding: Finding) -> bool:
        return (
            finding.name in self.findings
            and finding.status in self.fail_on
            and CONFIDENCES.index(finding.confidence) >= CONFIDENCES.index(self.min_confidence)
        )

    def describe(self) -> str:
        if not self.fail_on or not self.findings:
            return "never fails"
        statuses = " or ".join(f"`{status}`" for status in self.fail_on)
        text = f"fails on {statuses} at `{self.min_confidence}` or higher confidence"
        if tuple(self.findings) != FINDINGS:
            text += " for " + ", ".join(self.findings)
        return text

    def to_dict(self) -> dict[str, Any]:
        return {
            "fail_on": list(self.fail_on),
            "min_confidence": self.min_confidence,
            "findings": list(self.findings),
            "source": self.source,
        }


@dataclass(frozen=True)
class LinkedSession:
    session_id: str
    link: str
    # The PR's changed files that linking found this session wrote, or None
    # when linking did not read them. Scope uses it for the files no linked
    # session wrote. Not part of equality or of any output.
    written: frozenset[str] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class CognitiveDebtEvidence:
    """The result read from a schema v1 ``cognitive-debt --format json`` report.

    ``result`` is ``pass`` (clean or partial), ``fail`` (above_threshold), or
    ``unavailable``. Status ``unknown``, a missing file, and an unsupported
    report are all unavailable. Unavailable is never a pass.
    """

    result: str
    status: str | None
    reason: str
    path: str
    # (source, ai_lines, mixed_lines) for each git-ai or Agent Trace source the
    # report counted, so a reviewer sees how much of the count is mixed.
    external: tuple[tuple[str, int, int], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "result": self.result,
            "status": self.status,
            "reason": self.reason,
            "file": Path(self.path).name,
        }
        if self.external:
            payload["external_attribution"] = [
                {"source": source, "ai_lines": ai, "mixed_lines": mixed}
                for source, ai, mixed in self.external
            ]
        return payload

    def external_text(self) -> str:
        if not self.external:
            return ""
        parts = [
            f"{_EXTERNAL_DEBT_LABELS[source]} {ai} AI and {mixed} mixed"
            for source, ai, mixed in self.external
        ]
        return f"Counts agent lines from {'; '.join(parts)}."


_EXTERNAL_DEBT_LABELS = {
    "git_ai_notes": "git-ai notes:",
    "agent_trace_records": "Agent Trace records:",
}


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _cognitive_external(payload: dict[str, Any]) -> tuple[tuple[str, int, int], ...]:
    """Read the counted sources in ``external_attribution``. Skip a bad entry."""
    entries = payload.get("external_attribution")
    if not isinstance(entries, list):
        return ()
    found: list[tuple[str, int, int]] = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("workflow_id"):
            continue
        source = entry.get("source")
        ai, mixed = _count(entry.get("ai_lines")), _count(entry.get("mixed_lines"))
        if source in _EXTERNAL_DEBT_LABELS and ai is not None and mixed is not None:
            found.append((source, ai, mixed))
    return tuple(found)


_COGNITIVE_RESULTS = {
    "clean": "pass",
    "partial": "pass",
    "above_threshold": "fail",
    "unknown": "unavailable",
}


def read_cognitive_debt(path: str | Path) -> CognitiveDebtEvidence:
    """Read the status of a cognitive debt JSON report. Never raises."""

    text_path = str(path)
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return CognitiveDebtEvidence("unavailable", None, "report not generated", text_path)
    except (OSError, ValueError):
        return CognitiveDebtEvidence("unavailable", None, "report is not valid JSON", text_path)
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or payload.get("metric") != "cognitive_debt"
    ):
        return CognitiveDebtEvidence(
            "unavailable", None, "not a schema v1 cognitive debt report", text_path
        )
    status = payload.get("status")
    if status not in _COGNITIVE_RESULTS:
        return CognitiveDebtEvidence("unavailable", None, "status not recognized", text_path)
    result = _COGNITIVE_RESULTS[status]
    reason = {
        "pass": "review coverage within threshold",
        "fail": "unreviewed coverage above threshold",
        "unavailable": "review coverage unknown",
    }[result]
    return CognitiveDebtEvidence(result, status, reason, text_path, _cognitive_external(payload))


@dataclass(frozen=True)
class Artifacts:
    """Files produced next to the review, and where they were uploaded.

    ``url`` is set only when the caller confirms an upload. Without it the
    report says a file is local and not uploaded.
    """

    evidence_packet: str = ""
    cognitive_debt: CognitiveDebtEvidence | None = None
    cognitive_debt_mode: str = "report"
    url: str = ""

    @property
    def packet_state(self) -> str:
        if not self.evidence_packet:
            return "not_requested"
        path = Path(self.evidence_packet)
        if not path.is_file() or path.stat().st_size == 0:
            return "not_generated"
        return "uploaded" if self.url else "local"

    @property
    def packet_session(self) -> str:
        """Return the session ID a packet written by ``share`` names in its title, else ``""``."""
        if self.packet_state not in ("uploaded", "local"):
            return ""
        try:
            with open(self.evidence_packet, "rb") as handle:
                head = handle.read(4096)
        except OSError:
            return ""
        match = _PACKET_TITLE_RE.search(head)
        if not match:
            return ""
        try:
            return validate_stored_id(html.unescape(match.group(1).decode("utf-8")))
        except (UnicodeDecodeError, ValueError):
            return ""

    @property
    def cognitive_debt_fails(self) -> bool:
        return (
            self.cognitive_debt_mode == "check"
            and (self.cognitive_debt is None or self.cognitive_debt.result != "pass")
        )

    def to_dict(self) -> dict[str, Any]:
        packet: dict[str, Any] = {"state": self.packet_state}
        if self.evidence_packet:
            packet["file"] = Path(self.evidence_packet).name
        payload: dict[str, Any] = {"url": self.url or None, "evidence_packet": packet}
        if self.cognitive_debt is not None or self.cognitive_debt_mode == "check":
            cognitive: dict[str, Any] = {"mode": self.cognitive_debt_mode}
            if self.cognitive_debt is not None:
                cognitive.update(self.cognitive_debt.to_dict())
            else:
                cognitive.update(result="unavailable", status=None, reason="report not given")
            cognitive["fails_check"] = self.cognitive_debt_fails
            payload["cognitive_debt"] = cognitive
        return payload


@dataclass(frozen=True)
class ReviewReport:
    """The reviewability report for the sessions linked to a branch."""

    branch: str
    sessions: tuple[LinkedSession, ...]
    findings: tuple[Finding, ...]
    threshold: Threshold
    artifacts: Artifacts | None = None
    external: ExternalEvidence | None = None
    disclosure: DisclosureResult | None = None
    # A review_note.NoteEvidence when --from-note was given.
    note: Any = None
    # --strict-links: sessions linked only weakly are refused, not reviewed.
    strict_links: bool = False
    refused: tuple[LinkedSession, ...] = ()
    # The signature state of each Entire checkpoint read. Reported, never graded.
    checkpoint_signatures: tuple[CheckpointSignature, ...] = ()
    # The metadata and events the findings were assessed from, by session ID.
    assessed: Mapping[str, tuple[SessionMeta, list[TraceEvent]]] = field(
        default_factory=dict, repr=False, compare=False,
    )

    # Informational child recommendations, outside the findings and gate.
    delegated_reviews: tuple[dict[str, Any], ...] = ()
    # Unknown or malformed Agent-Strace-Session trailers seen in reviewed commits.
    unknown_trailer_sessions: tuple[UnknownTrailerSession, ...] = ()

    @property
    def failing(self) -> tuple[Finding, ...]:
        return tuple(finding for finding in self.findings if self.threshold.fails(finding))

    @property
    def review_passed(self) -> bool:
        return not self.failing

    @property
    def passed(self) -> bool:
        """True when the findings pass and the cognitive debt and disclosure checks, if set, pass."""
        if self.artifacts is not None and self.artifacts.cognitive_debt_fails:
            return False
        if self.disclosure is not None and self.disclosure.fails_check:
            return False
        return self.review_passed

    @property
    def exit_code(self) -> int:
        return 0 if self.passed else 1

    @property
    def evidence(self) -> str:
        """``linked``, ``weak``, or ``none``: how session evidence reached this report.

        ``linked`` means every session was named, matched the branch, wrote
        files the PR changes, or came from a review note on the head commit.
        ``weak`` means at least one link is weaker, such as commit time.
        """
        if not self.sessions:
            return "none"
        if all(linked.link in _LINKED_LINKS for linked in self.sessions):
            return "linked"
        return "weak"

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "result": "pass" if self.passed else "fail",
            "review_result": "pass" if self.review_passed else "fail",
            "branch": self.branch or None,
            "evidence": self.evidence,
            "sessions": [
                {"session_id": linked.session_id, "link": linked.link} for linked in self.sessions
            ],
            **({
                "strict_links": True,
                "refused_sessions": [
                    {"session_id": linked.session_id, "link": linked.link}
                    for linked in self.refused
                ],
            } if self.strict_links else {}),
            "threshold": self.threshold.to_dict(),
            "failing": [finding.name for finding in self.failing],
            "findings": [finding.to_dict() for finding in self.findings],
        }
        if self.external is not None:
            payload["external"] = self.external.to_dict()
        if self.disclosure is not None:
            payload["disclosure"] = self.disclosure.to_dict()
        if self.artifacts is not None:
            payload["artifacts"] = self.artifacts.to_dict()
        if self.note is not None:
            payload["note"] = self.note.to_dict()
        if self.delegated_reviews:
            payload["delegated_reviews"] = [dict(row) for row in self.delegated_reviews]
        if self.checkpoint_signatures:
            payload["checkpoint_signatures"] = [
                signature.to_dict() for signature in self.checkpoint_signatures
            ]
        if self.unknown_trailer_sessions:
            payload["unknown_trailer_sessions"] = [
                item.to_dict() for item in self.unknown_trailer_sessions
            ]
        return payload


# Called with a report, the store holding its sessions, and each session
# read from Entire checkpoints by its session ID.
ReportCallback = Callable[[ReviewReport, TraceStore, Mapping[str, ImportedSession]], None]


# ---------------------------------------------------------------------------
# Threshold configuration
# ---------------------------------------------------------------------------

_NULL_SCALARS = frozenset({"", "null", "~"})
_YAML_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:(.*)$")


def _values(name: str, value: Any, *, allow_none: bool) -> list[str] | None:
    """Return the items of a list setting, or None for the literal ``none``.

    Accepts a comma-separated string or a list of strings. Null, empty, and
    non-string values are rejected so a typo never disables the check.
    """
    if isinstance(value, str):
        text = value.strip()
        if allow_none and text.lower() == "none":
            return None
        items = [item.strip() for item in text.split(",")]
    elif isinstance(value, (list, tuple)):
        if not all(isinstance(item, str) for item in value):
            raise ReviewConfigError(f"{name} list items must be strings")
        items = [item.strip() for item in value]
    elif value is None:
        raise ReviewConfigError(f"{name} is empty; give a value" + (" or none" if allow_none else ""))
    else:
        raise ReviewConfigError(f"{name} must be a string or a list of strings")
    if not items or any(not item for item in items):
        raise ReviewConfigError(f"{name} has an empty value")
    lowered = [item.lower() for item in items]
    if "none" in lowered:
        raise ReviewConfigError(f"{name}: none must be used alone, as a plain value")
    return lowered


def _parse_fail_on(value: Any) -> tuple[str, ...]:
    values = _values("fail_on", value, allow_none=True)
    if values is None:
        return ()
    for item in values:
        if item not in STATUSES or item == "present":
            raise ReviewConfigError(
                f"invalid fail_on value {item!r}; use missing, partial, inconclusive, or none"
            )
    return tuple(status for status in STATUSES if status in values)


def _parse_confidence(value: Any) -> str:
    text = value.strip().lower() if isinstance(value, str) else None
    if text not in CONFIDENCES:
        raise ReviewConfigError(f"invalid min_confidence {value!r}; use low, medium, or high")
    return text


def _parse_findings(value: Any) -> tuple[str, ...]:
    values = _values("findings", value, allow_none=False) or []
    for item in values:
        if item not in FINDINGS:
            raise ReviewConfigError(
                f"invalid finding {item!r}; use {', '.join(FINDINGS)}"
            )
    return tuple(name for name in FINDINGS if name in values)


def _yaml_scalar(raw: str, where: str) -> Any:
    text = raw.strip()
    if text.lower() in _NULL_SCALARS:
        return None
    if text.startswith("[") or text.endswith("]"):
        if not (text.startswith("[") and text.endswith("]")):
            raise ReviewConfigError(f"{where}: unbalanced list")
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_yaml_scalar(item, where) for item in inner.split(",")]
    if text[0] in "{&*!|>":
        raise ReviewConfigError(f"{where}: unsupported YAML value {text!r}")
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    if any(char in text for char in "[]{}\"'"):
        raise ReviewConfigError(f"{where}: unsupported YAML value {text!r}")
    return text


def _strip_yaml_comment(raw: str) -> str:
    """Drop a ``#`` comment that starts the line or follows a space, outside quotes.

    A quote opens a quoted scalar only where a value starts: at the start of
    the line or after ``:``, ``-``, ``[`` or ``,``.
    """
    quote = ""
    previous = ""
    for index, char in enumerate(raw):
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"" and previous in ("", ":", "-", "[", ","):
            quote = char
        elif char == "#" and (index == 0 or raw[index - 1].isspace()):
            return raw[:index]
        if not char.isspace():
            previous = char
    return raw


def _parse_review_yaml(text: str, path: Path) -> dict[str, Any]:
    """Parse the top-level ``review:`` block of a YAML file.

    Supports ``key: value``, ``key: [a, b]``, and block lists of ``- item``.
    Anything else inside the block raises, so the check fails closed. Lines
    end only at CRLF, CR or LF, as in YAML, and a file that holds another
    character str.splitlines() ends a line at, such as U+000C or U+2028,
    raises wherever it is.
    """
    try:
        raw_lines = strict_config_lines(text)
    except LineBreakError as exc:
        raise ReviewConfigError(f"{path}:{exc.number}: {exc.reason}") from None
    lines = [
        (number, _strip_yaml_comment(raw).rstrip())
        for number, raw in enumerate(raw_lines, start=1)
    ]
    block: list[tuple[int, str]] = []
    inside = False
    for number, line in lines:
        if not line.strip():
            continue
        if not line[0].isspace():
            if inside:
                break
            match = _YAML_KEY_RE.match(line)
            if match and match.group(1) == "review":
                if match.group(2).strip():
                    raise ReviewConfigError(f"{path}:{number}: 'review' must be a block mapping")
                inside = True
            continue
        if inside:
            block.append((number, line))
    if not inside:
        return {}

    return _parse_review_yaml_block(block, path)


_NESTED_REVIEW_KEYS: Mapping[str, frozenset[str]] = {
    "numeric": frozenset({"paths"}),
    "network": frozenset({"allow"}),
}


def _parse_review_yaml_block(
    block: list[tuple[int, str]], path: Path, *, section: str = "",
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    nested_lines: dict[str, list[tuple[int, str]]] = {}
    key_indent: int | None = None
    open_key: str | None = None
    for number, line in block:
        where = f"{path}:{number}"
        indent = len(line) - len(line.lstrip())
        body = line.strip()
        if key_indent is None:
            key_indent = indent
        if indent == key_indent:
            match = _YAML_KEY_RE.match(body)
            if not match:
                raise ReviewConfigError(f"{where}: expected 'key: value' in the review block")
            key, raw = match.group(1), match.group(2)
            if section and key not in _NESTED_REVIEW_KEYS[section]:
                raise ReviewConfigError(f"{where}: unknown review.{section} setting {key!r}")
            if key in result:
                raise ReviewConfigError(f"{where}: duplicate review setting {key!r}")
            result[key] = _yaml_scalar(raw, where)
            open_key = key if not raw.strip() else None
        elif indent > key_indent and not section and open_key in _NESTED_REVIEW_KEYS:
            nested_lines.setdefault(open_key, []).append((number, line))
        elif indent > key_indent and open_key and body.startswith("- "):
            item = _yaml_scalar(body[2:], where)
            if not isinstance(item, str):
                raise ReviewConfigError(f"{where}: list items must be plain strings")
            current = result[open_key]
            result[open_key] = (current or []) + [item]
        else:
            raise ReviewConfigError(f"{where}: unsupported structure in the review block")
    for key, lines in nested_lines.items():
        result[key] = _parse_review_yaml_block(lines, path, section=key)
    return result


def _read_review_block(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ReviewConfigError(f"{path}: invalid JSON: {exc.msg}") from exc
        if not isinstance(data, dict):
            raise ReviewConfigError(f"{path}: top level must be an object")
        block = data.get("review")
        if block is None and "review" not in data:
            return {}
        if not isinstance(block, dict):
            raise ReviewConfigError(f"{path}: 'review' must be an object")
        return dict(block)
    return _parse_review_yaml(text, path)


def _review_values(config_path: str | None) -> tuple[dict[str, Any], str]:
    """Return the ``review`` block of the config file and where it came from."""
    values: dict[str, Any] = {}
    source = "default"
    if config_path:
        path = Path(config_path)
        if not path.is_file():
            raise ReviewConfigError(f"config file not found: {config_path}")
        candidates = [path]
    else:
        candidates = [Path(name) for name in DEFAULT_CONFIG_PATHS if Path(name).is_file()][:1]
    for path in candidates:
        try:
            values = _read_review_block(path)
        except OSError as exc:
            raise ReviewConfigError(f"could not read {path}: {exc}") from exc
        if values:
            source = str(path)
    unknown = set(values) - {
        "fail_on", "min_confidence", "findings", "numeric", "network", *DISCLOSURE_KEYS,
    }
    if unknown:
        raise ReviewConfigError(
            f"unknown review setting {sorted(unknown)[0]!r}; use fail_on, min_confidence, "
            "findings, numeric, network, disclosure, disclosure_patterns, or disclosure_sources"
        )
    return values, source


def _parse_network_allow(value: Any) -> tuple[str, ...]:
    if not isinstance(value, dict) or set(value) - {"allow"}:
        raise ReviewConfigError("review.network must be a mapping containing only allow")
    allow = value.get("allow", [])
    if not isinstance(allow, list):
        raise ReviewConfigError("review.network.allow must be a list of host or wildcard strings")
    normalised: list[str] = []
    seen: set[str] = set()
    for item in allow:
        if not isinstance(item, str):
            raise ReviewConfigError("review.network.allow must be a list of host or wildcard strings")
        try:
            host = _normalize_allow_host(item)
        except ValueError as exc:
            raise ReviewConfigError(f"invalid review.network.allow entry {item!r}: {exc}") from exc
        if host not in seen:
            seen.add(host)
            normalised.append(host)
    return tuple(normalised)


def load_threshold(
    config_path: str | None = None,
    *,
    fail_on: str | None = None,
    min_confidence: str | None = None,
    findings: str | None = None,
) -> Threshold:
    """Build the threshold from defaults, the config file, then flags.

    Flags override the ``review`` block of ``.agent-strace.yaml``. A config
    path given explicitly must exist.
    """
    threshold = Threshold()
    values, source = _review_values(config_path)

    if fail_on is not None:
        values["fail_on"] = fail_on
    if min_confidence is not None:
        values["min_confidence"] = min_confidence
    if findings is not None:
        values["findings"] = findings
    if any(flag is not None for flag in (fail_on, min_confidence, findings)):
        source = "flags" if source == "default" else f"{source} + flags"

    numeric = values.get("numeric", {})
    if not isinstance(numeric, dict) or set(numeric) - {"paths"}:
        raise ReviewConfigError("review.numeric must be a mapping containing only paths")
    paths = numeric.get("paths", [])
    if not isinstance(paths, list) or any(not isinstance(path, str) or not path.strip() for path in paths):
        raise ReviewConfigError("review.numeric.paths must be a list of nonempty glob strings")
    network_allow = _parse_network_allow(values.get("network", {}))

    return Threshold(
        numeric_paths=tuple(paths),
        network_allow=network_allow,
        fail_on=_parse_fail_on(values["fail_on"]) if "fail_on" in values else threshold.fail_on,
        min_confidence=(
            _parse_confidence(values["min_confidence"])
            if "min_confidence" in values
            else threshold.min_confidence
        ),
        findings=_parse_findings(values["findings"]) if "findings" in values else threshold.findings,
        source=source,
    )


def load_disclosure(
    config_path: str | None = None,
    *,
    mode: str | None = None,
    pr_body: str = "",
) -> DisclosureConfig:
    """Build the disclosure settings from the config file, then flags.

    Reads the PR description when the check is on and needs it.
    """
    values, source = _review_values(config_path)
    try:
        config = parse_disclosure_config(
            {key: values[key] for key in DISCLOSURE_KEYS if key in values},
            mode=mode,
            source=source if any(key in values for key in DISCLOSURE_KEYS) else "default",
        )
        return with_pr_body(config, pr_body)
    except DisclosureConfigError as exc:
        raise ReviewConfigError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Session evidence
# ---------------------------------------------------------------------------

@dataclass
class _Session:
    session_id: str
    link: str
    meta: SessionMeta
    events: list[TraceEvent]
    provider: str
    matrix_entry: dict[str, Any] | None

    @property
    def is_subagent(self) -> bool:
        return bool(self.meta.parent_session_id) or usable_count(self.meta.depth) > 0

    def captures(self, capability: str) -> bool:
        entry = self.matrix_entry
        return entry is not None and entry["coverage"].get(capability) == "captured"


def _same_file(left: str, right: str) -> bool:
    return left == right or left.endswith("/" + right) or right.endswith("/" + left)


def _named_in(path: str, texts: Sequence[str]) -> bool:
    candidates = {path}
    base = path.rsplit("/", 1)[-1]
    if "." in base and len(base) >= 4:
        candidates.add(base)
    for candidate in candidates:
        pattern = re.compile(r"(?<![\w.-])" + re.escape(candidate) + r"(?![\w-])")
        if any(pattern.search(text) for text in texts):
            return True
    return False


def _prompt_text(event: TraceEvent) -> str:
    value = event.data.get("prompt")
    return value if isinstance(value, str) else ""


def _app_generated(event: TraceEvent) -> bool:
    return app_generated_prompt(event)


def classify_validation(command: str) -> list[tuple[str, str]]:
    """Return ``(label, kind)`` for each known test or check in a command."""
    found: list[tuple[str, str]] = []
    for segment in _run_shape(command).segments:
        label = _segment_label(segment)
        if label and label not in found:
            found.append(label)
    return found


_CORRELATION_REASONS = {
    "result_unobserved": "no valid result recorded",
    "ambiguous_result": "more than one result",
}

# Unknown reasons where the exit status exists but is not the runner's, or was
# not recorded. Only these may fall back to the runner's own summary.
_MASKED_REASONS = frozenset({
    "compound shell command",
    "chained command failed; failing part not known",
    "no exit status",
})


def _call_outcomes(
    events: Sequence[TraceEvent], *, background: dict[int, ShellEvidence] | None = None,
    before: float | None = None,
) -> tuple[dict[int, tuple[str, int | None, str]], dict[int, int]]:
    """Map each tool call index to its single correlated terminal outcome.

    Also return the index of the linked result event for each call that has
    exactly one.
    """
    correlation = correlate_tool_events(events)
    result_for_call = {call: result for result, call in correlation.outcome_calls.items()}
    outcomes: dict[int, tuple[str, int | None, str]] = {}
    results: dict[int, int] = {}
    for call_index, state in correlation.call_outcomes.items():
        result_index = result_for_call.get(call_index)
        if state in ("recorded_result", "recorded_error") and result_index is not None:
            outcomes[call_index] = _result_status(
                events[result_index], read_exit_text=_is_shell_call(events[call_index]),
            )
            results[call_index] = result_index
        else:
            outcomes[call_index] = (
                "unknown", None, _CORRELATION_REASONS.get(state, "no single valid result"),
            )
    # A background acknowledgement remains a normal tool result in replay.
    # Only its uniquely linked terminal notice can supply the process outcome.
    jobs = shell_evidence(events, correlation=correlation, before=before)
    for index, job in jobs.items():
        outcomes[index] = job.outcome
        if job.completion_index is None:
            results.pop(index, None)
        else:
            results[index] = job.completion_index
    if background is not None:
        background.update(jobs)
    return outcomes, results


def runner_summaries(command: str, result: TraceEvent | None) -> dict[str, str]:
    """Return ``{runner label: outcome}`` read from runner summaries in a result.

    A runner counts only when exactly one command in the shell call invokes it,
    so its summary cannot belong to another run. Labels come from the same
    mapping as the Validation finding.
    """
    labels = [label for label, _ in filter(None, map(_segment_label, _run_shape(command).segments))]
    return {
        label: summary for label, summary in summary_evidence(labels, result).items()
        if isinstance(summary, str)
    }


def _attribute(
    shape: _ShellShape, outcome: tuple[str, int | None, str],
) -> tuple[str, int | None, str]:
    """Apply a whole-invocation outcome to one validation segment.

    A single command owns its exit status. In a pure ``&&`` chain a zero exit
    means every part exited zero, so a pass carries over. A failure there, and
    any other compound shape, cannot be pinned on one part.
    """
    status, code, reason = outcome
    if status == "unknown" or shape.single:
        return outcome
    if shape.and_chain:
        if status == "passed":
            return outcome
        return "unknown", None, "chained command failed; failing part not known"
    return "unknown", None, "compound shell command"


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------

def _root_sessions(sessions: Sequence[_Session]) -> list[_Session]:
    roots = [session for session in sessions if not session.is_subagent]
    return roots or list(sessions)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _inconclusive(name: str, detail: str, source: str = "no linked session") -> Finding:
    return Finding(name, "inconclusive", "low", source, detail)


def assess_rationale(sessions: Sequence[_Session]) -> Finding:
    if not sessions:
        return _inconclusive("rationale", "No session is linked, so no request was found.")
    roots = _root_sessions(sessions)
    with_prompt = 0
    prompts = 0
    empty = 0
    redacted = 0
    unknown_capture = 0
    for session in roots:
        events = [
            e for e in session.events if e.event_type == EventType.USER_PROMPT and not _app_generated(e)
        ]
        texts = [_prompt_text(e) for e in events]
        prompts += sum(1 for text in texts if text.strip())
        empty += sum(1 for text in texts if not text.strip())
        redacted += sum(1 for e in events if is_redacted(e))
        if any(text.strip() for text in texts):
            with_prompt += 1
        elif not session.captures("prompt"):
            unknown_capture += 1
    facts = {
        "sessions": len(roots),
        "sessions_with_request": with_prompt,
        "prompts": prompts,
        "empty_prompts": empty,
        "redacted_prompts": redacted,
        "content_shown": False,
    }
    source = "user_prompt events (content not shown)"
    redaction = f", {redacted} redacted" if redacted else ""
    if with_prompt == len(roots):
        detail = (
            f"{_plural(prompts, 'prompt')} captured in "
            f"{_plural(len(roots), 'session')}{redaction}."
        )
        return Finding("rationale", "present", "high", source, detail, facts)
    if with_prompt:
        detail = (
            f"{with_prompt} of {len(roots)} sessions have a captured request{redaction}."
        )
        return Finding("rationale", "partial", "medium", source, detail, facts)
    if unknown_capture:
        detail = "No request captured, and the capture matrix does not confirm prompt capture."
        return Finding("rationale", "inconclusive", "low", source, detail, facts)
    if empty:
        detail = "Prompt events were captured but are empty."
        return Finding("rationale", "partial", "medium", source, detail, facts)
    detail = "No request captured, and the provider captures prompts."
    return Finding("rationale", "missing", "high", source, detail, facts)


def _part_result(scripts: Iterable[str], outcome: tuple[str, int | None, str]) -> str:
    """Return the result of the commands in a shell call with *outcome*.

    *scripts* are the call and the scripts of each ``bash -c`` in it. As in
    Validation, the exit status is theirs only when each is one command or an
    ``&&`` chain that passed. ``!`` turns the exit status around, after
    ``time`` too.
    """
    for script in scripts:
        shape = _shell_shape(script)
        if any(segment[0] == "!" or segment[0] == "time" and "!" in segment for segment in shape.segments):
            return "unknown"
        outcome = _attribute(shape, outcome)
    return outcome[0]


def _person_prompts(sessions: Sequence[_Session]) -> Iterator[tuple[float, str]]:
    """Yield the time and text of each prompt a person wrote.

    A subagent's prompts are written by its parent, not by a person.
    """
    for session in sessions:
        for event in () if session.is_subagent else session.events:
            if event.event_type == EventType.USER_PROMPT and not _app_generated(event):
                yield event.timestamp, _prompt_text(event)


def _installed_packages(sessions: Sequence[_Session]) -> list[dict[str, Any]]:
    """Return each package an install command named, with the prompt turn and result."""
    roots = {session.session_id for session in sessions if not session.is_subagent}
    calls: list[tuple[str, TraceEvent, int | None, str, list[InstallTarget]]] = []
    for session in sessions:
        outcomes: dict[int, tuple[str, int | None, str]] | None = None
        turn = 0
        for index, event in enumerate(session.events):
            if event.event_type == EventType.USER_PROMPT and not _app_generated(event):
                turn += 1
            if not _is_shell_call(event) or _is_apply_patch(event):
                continue
            command = call_command(event)
            targets = install_targets(command)
            if not targets:
                continue
            if outcomes is None:
                outcomes = _call_outcomes(session.events)[0]
            result = _part_result(shell_scripts(command), outcomes.get(index, ("unknown", None, "")))
            calls.append((
                session.session_id, event, turn if session.session_id in roots and turn else None, result, targets,
            ))
    named = first_named({target for *_, targets in calls for target in targets}, _person_prompts(sessions))
    return [
        {
            "name": target.name,
            "version": target.version,
            "ecosystem": target.ecosystem,
            "manager": target.manager,
            "source": target.source,
            "host": target.host,
            "named_in_prompt": target in named and named[target] <= event.timestamp,
            "turn": turn,
            "result": result,
            "session_id": session_id,
            "event_id": event.event_id,
        }
        for session_id, event, turn, result, targets in calls for target in targets
    ]


def _install_of(target: InstallTarget, installed: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Return the first install of *target* that did not fail."""
    wanted = package_key(target.name, target.ecosystem)
    for item in installed:
        if item["ecosystem"] != target.ecosystem or item["result"] == "failed":
            continue
        name = package_key(item["name"], target.ecosystem)
        # ``go get`` takes a package in the module that go.mod names.
        if name == wanted or target.ecosystem == "go" and name.startswith(f"{wanted}/"):
            return item
    return None


def _with_dependencies(
    finding: Finding, sessions: Sequence[_Session], changed_files: Sequence[str] | None,
) -> Finding:
    """List what the PR changes in manifests and lockfiles, as the fact ``dependencies``.

    Each package says whether a prompt names it, and which command installed
    it. Without a linked session nobody knows, so ``named_in_prompt`` is None.
    The status of the finding stays as it is.
    """
    spec = getattr(changed_files, "spec", "")
    changes = dependency_changes(spec, ".") if spec else None
    if changes is None:
        return finding
    installed = finding.facts.get("installed_packages") or []
    named = first_named({change.target for change in changes.packages}, _person_prompts(sessions))
    packages = []
    for change in changes.packages:
        install = _install_of(change.target, installed) if change.new else None
        packages.append({
            **change.facts(),
            "manifest": _display_path(change.manifest),
            "named_in_prompt": change.target in named if sessions else None,
            "installed": {key: install[key] for key in ("turn", "session_id", "event_id")} if install else None,
        })
    facts = {
        "packages": packages,
        "packages_count": changes.packages_count,
        **{
            name: [{**item, "path": _display_path(item["path"])} for item in items[:MAX_LISTED]]
            for name, items in (
                ("lockfiles", changes.lockfiles), ("sources", changes.sources), ("unread", changes.unread),
            )
        },
        "unread_count": len(changes.unread),
    }
    return replace(finding, facts={**finding.facts, "dependencies": facts})


def _commit_subject(message: str) -> str:
    """Return the subject as git does: the first paragraph, on one line.

    A long one is cut. Its author chooses the length, and the time limit of the
    search does not bound the number of IDs found.
    """
    subject = re.split(r"\n[ \t]*\n", message.lstrip(), maxsplit=1)[0].replace("\n", " ")
    if len(subject) > MAX_SUBJECT_CHARS:
        # Not inside a word: half of an ID can be the ID of another ticket.
        subject = subject[: MAX_SUBJECT_CHARS + 1].rpartition(" ")[0]
    return subject


def _with_tickets(
    finding: Finding, tickets: Iterable[Any], external: ExternalEvidence | None
) -> Finding:
    """List the tickets of a change as a fact of the Request finding.

    *tickets* holds the ``tickets`` of each linked session. With ``--commits``,
    the patterns of the config file also search the subject of each commit in
    the range, oldest first. An ID keeps the first source it was found in.
    Without any ID the finding stays as it is.
    """
    merged = [ticket for listed in tickets for ticket in recorded_tickets(listed)]
    patterns = load_patterns(".") if external is not None and external.commits else []
    if patterns:
        commits = read_commits(external.commits) or []
        subjects = [_commit_subject(message) for *_, message in commits[:MAX_COMMITS]]
        merged += find_tickets(patterns, reversed(subjects), "commit")
    if not merged:
        return finding
    listed = merge_tickets([], merged, MAX_CHANGE_TICKETS)
    return replace(finding, facts={**finding.facts, "tickets": listed})


def assess_scope(sessions: Sequence[_Session]) -> Finding:
    if not sessions:
        return _inconclusive("scope", "No session is linked, so no file activity was found.")
    written: dict[str, bool] = {}
    explicit: set[str] = set()
    read_summaries: list[str] = []
    seen_reads: set[str] = set()
    own_scripts: list[dict[str, Any]] = []
    for session in sessions:
        cwd = _session_cwd(session.events)
        own_scripts.extend(
            {
                "path": _display_path(run.path),
                "session_id": session.session_id,
                "written_event_id": run.written_event_id,
                "run_event_id": run.run_event_id,
                "changed_between": run.changed,
            }
            for run in own_script_runs(session.events)
        )
        activity = session_file_activity(session.events)
        reads = activity.read
        prompts = [
            _prompt_text(e) for e in session.events
            if e.event_type == EventType.USER_PROMPT and not _app_generated(e)
        ]
        explicit.update(activity.explicit_written)
        for event in session.events:
            if event.event_type == EventType.TOOL_RESULT:
                read_meta = event.data.get("read")
                if isinstance(read_meta, Mapping) and read_meta:

                    display_read = dict(read_meta)
                    raw_path = display_read.get("path")
                    if isinstance(raw_path, str) and raw_path and raw_path != "[OMITTED]":
                        display_read["path"] = _normalise_path(raw_path, cwd)
                    summary = format_read_summary(display_read)
                    if summary not in seen_reads:
                        seen_reads.add(summary)
                        read_summaries.append(summary)
        for path in activity.written:
            grounded = _named_in(path, prompts) or any(_same_file(path, read) for read in reads)
            written[path] = written.get(path, False) or grounded
    source = (
        "file and edit tool events, shell redirection targets, "
        "prompt path mentions, file reads, shell read targets"
    )
    installed = _installed_packages(sessions)
    shell_only = len(set(written) - explicit)
    if not written:
        facts: dict[str, Any] = {
            "files_written": 0,
            "grounded": 0,
            "ungrounded": [],
            "shell_writes": 0,
        }
        if read_summaries:
            facts["reads"] = read_summaries
        if installed:
            facts["installed_packages"] = installed
        detail = "No file writes captured. The session may not have edited files."
        return Finding("scope", "inconclusive", "low", source, detail, facts)
    ungrounded = sorted(path for path, grounded in written.items() if not grounded)
    grounded_count = len(written) - len(ungrounded)
    facts = {
        "files_written": len(written),
        "grounded": grounded_count,
        "ungrounded": [_display_path(path) for path in ungrounded],
        "shell_writes": shell_only,
    }
    if read_summaries:
        facts["reads"] = read_summaries
    if own_scripts:
        facts["executed_own_script"] = own_scripts
    if installed:
        facts["installed_packages"] = installed
    # Redirect targets are read from command text, not observed as writes, so
    # they never raise confidence above what explicit write events give.
    confidence = "medium" if explicit else "low"
    if shell_only == len(written):
        origin = " All writes come from shell redirection."
    elif shell_only:
        origin = f" {_plural(shell_only, 'file')} seen only as a shell redirection target."
    else:
        origin = ""
    verb = "was" if len(written) == 1 else "were"
    if not ungrounded:
        lead = "The 1 written file" if len(written) == 1 else f"All {len(written)} written files"
        detail = f"{lead} {verb} named in a prompt or read in the session.{origin}"
        return Finding("scope", "present", confidence, source, detail, facts)
    detail = (
        f"{grounded_count} of {_plural(len(written), 'written file')} {verb} named in a prompt "
        f"or read in the session.{origin}"
    )
    status = "partial" if grounded_count else "missing"
    return Finding("scope", status, confidence, source, detail, facts)


def _with_numeric(
    finding: Finding, sessions: Sequence[_Session], paths: tuple[str, ...],
) -> Finding:
    facts: list[dict[str, Any]] = []
    sources: list[tuple[str, float]] = []
    seen: dict[tuple[str, str, int, int, str], int | None] = {}
    for session in sessions:
        cwd = _session_cwd(session.events)
        outcomes, results = _call_outcomes(session.events)
        for done, path, diff in confirmed_diffs(
            session.events, results, outcomes, cwd, _unapplied_patches(session.events),
        ):
            relative = posixpath.normpath(path)
            if _is_absolute(path) or relative in (".", "..") or relative.startswith("../"):
                continue
            for fact in numeric_changes(relative, diff, paths):
                key = (cwd, relative, int(fact["start_line"]), int(fact["end_line"]), str(fact["rule"]))
                when = usable_time(session.events[done].timestamp)
                timestamp = when if when is not None else float("inf")
                if key in seen:
                    index = seen[key]
                    if index is not None:
                        sources[index] = (relative, max(timestamp, sources[index][1]))
                    continue
                if len(facts) >= _MAX_NUMERIC:
                    seen[key] = None
                    continue
                seen[key] = len(facts)
                facts.append({**fact, "file": _display_path(relative)})
                sources.append((relative, timestamp))
    if not facts:
        return finding
    return replace(
        finding, facts={**finding.facts, "numeric": facts, "numeric_count": len(seen)},
        numeric_sources=tuple(sources),
    )


def _with_destructive(finding: Finding, sessions: Sequence[_Session]) -> Finding:
    """List the destructive commands of the sessions as facts (warning only).

    Never modifies status, confidence, or detail.
    """
    markers = load_production_markers(".") if sessions else ()
    found = [
        {**destructive_facts(command), "session_id": session.session_id}
        for session in sessions for command in destructive_commands(session.events, markers)
    ]
    if not found:
        return finding
    found.sort(key=lambda item: item["severity"] != "high")
    return replace(finding, facts={
        **finding.facts, "destructive": found[:MAX_LISTED], "destructive_count": len(found),
    })


def _with_network(
    finding: Finding,
    sessions: Sequence[_Session],
    allow_hosts: Sequence[str] = (),
    *,
    checkout: _Checkout | None = None,
) -> Finding:
    """Attach session network activity as ``facts["network"]`` (warning only).

    Never modifies status, confidence, or detail.
    """
    if not sessions:
        return finding
    if checkout is not None:
        network = _analyse_network(
            sessions,
            allow=allow_hosts,
            checkout_root=checkout.root,
            git_remotes=dict(checkout.remote_urls),
        )
    else:
        loaded: list[_Checkout] = []

        def _load() -> _Checkout:
            if not loaded:
                loaded.append(_checkout("."))
            return loaded[0]

        def _root() -> str:
            return _load().root

        def _remotes() -> dict[str, str]:
            return dict(_load().remote_urls)

        network = _analyse_network(
            sessions, allow=allow_hosts, checkout_root=_root, git_remotes=_remotes,
        )
    if network is None:
        return finding
    return replace(finding, facts={**finding.facts, "network": network})


def _ordered(sessions: Sequence[_Session]) -> list[_Session]:
    """Sort sessions by start. A start that is not a usable time sorts as 0."""
    def key(item: _Session) -> tuple[float, str]:
        started = usable_time(item.meta.started_at)
        return (0.0 if started is None else started, item.session_id)

    return sorted(sessions, key=key)


def _is_write(event: TraceEvent) -> bool:
    if event.event_type == EventType.FILE_WRITE:
        return True
    return (
        event.event_type == EventType.TOOL_CALL
        and bool(_path_from_event(event))
        and bool(_file_activity([event])[1])
    )


def assess_validation(
    sessions: Sequence[_Session], ci: CIResult | None = None, *,
    changed_files: Sequence[str] | None = None, external: ExternalEvidence | None = None,
    root: str = "",
) -> Finding:
    """Grade the test and check runs in the sessions.

    The latest "tests passed" claim in assistant text is checked against the
    runs, and with *ci* against the CI state of the head commit. See
    :func:`agent_trace.ci_crosscheck.apply_crosscheck`.
    """
    index = _SuffixIndex(changed_files or ())
    independence = Independence(index.ending_with, root)
    finding, runs, claim, tool_calls = _validation(sessions, independence=independence)
    finding = apply_crosscheck(
        finding, runs, claim, tool_calls=tool_calls, ci=ci,
        described_test=_described_test(sessions),
    )
    groups = independence.facts(changed_files, external)
    if groups:
        counts = ", ".join(f"{count} {name.replace('_', ' ')}" for name, count in groups.items())
        finding = replace(finding, facts={**finding.facts, "independence": groups},
                          detail=f"{finding.detail} Test files: {counts}.")
    # Runs are ordered by completion, which can differ from call order.
    return replace(finding, check_calls={
        run["label"]: (run["session_id"], run["call_index"]) for run in runs
    })


def packet_checks(
    meta: SessionMeta, events: Sequence[TraceEvent],
) -> dict[int, list[dict[str, Any]]]:
    """Project review's fixed check labels and attributed outcomes onto shell calls."""
    session = _Session(
        session_id=meta.session_id, link="", meta=meta, events=list(events),
        provider="", matrix_entry=None,
    )
    _, runs, _, _ = _validation([session])
    checks: dict[int, list[dict[str, Any]]] = {}
    for run in runs:
        check = {key: run[key] for key in ("label", "kind", "outcome")}
        for key in ("retry_test_counts", "assertion_change"):
            if key in run:
                check[key] = run[key]
        if run["outcome_source"] == "runner_summary":
            check["outcome_source"] = "runner_summary"
        elif run["reason"] in ("no exit status", "no valid result recorded"):
            check["outcome_source"] = "no_exit_status"
        elif run["reason"] == "conflicting status":
            check["outcome_source"] = "conflict"
        checks.setdefault(run["call_index"], []).append(check)
    return checks


def _described_test(sessions: Sequence[_Session]) -> bool:
    """True when the agent described a shell command in the sessions as a test run."""
    return any(
        describes_test(event) and not is_intent_marker(event)
        for session in sessions for event in session.events
    )


def _validation(
    sessions: Sequence[_Session], *, independence: Independence | None = None,
) -> tuple[Finding, list[dict[str, Any]], Claim | None, int]:
    if not sessions:
        finding = _inconclusive("validation", "No session is linked, so no test runs were found.")
        return finding, [], None, 0
    runs: list[dict[str, Any]] = []
    writes: list[tuple[tuple[float, int, int], str]] = []
    # (completion key, session_id, fact) for each suppression or skip a
    # recorded edit adds. Ordered against the runs below; never holds code text.
    suppressions: list[tuple[tuple[float, int, int], str, dict[str, Any]]] = []
    claim: Claim | None = None
    transitions = []
    shell_calls = 0
    background_shells: list[dict[str, Any]] = []
    tool_calls = 0
    for rank, session in enumerate(_ordered(sessions)):
        cwd = _session_cwd(session.events)
        background: dict[int, ShellEvidence] = {}
        outcomes, results = _call_outcomes(session.events, background=background)
        # Keep the process evidence visible even if the command was omitted
        # or the target is project-specific. Only classified checks enter runs.
        background_shells.extend(
            {"session_id": session.session_id, **job.facts} for job in background.values()
        )
        first_run = len(runs)
        retries = retry_evidence(session.events, results)
        unapplied = _unapplied_patches(session.events)
        for edit_index, fact in suppression_evidence(
            session.events, results, outcomes, cwd, unapplied=unapplied,
        ):
            done = results.get(edit_index, edit_index)
            key = (float(session.events[done].timestamp), rank, done)
            suppressions.append((key, session.session_id, fact))
        reports: list[tuple[int, str, bool]] = []
        first_write = len(writes)
        other_edits = []
        named: dict[str, list[tuple[tuple[float, int, int], int]]] = {}
        logs = RunnerLogs(cwd)
        selections = SelectionReader(session.session_id, cwd)
        pending: dict[int, tuple[dict[str, Any], int]] = {}
        for index, event in enumerate(session.events):
            # Order writes and runs by when each finished: the linked result,
            # else the event itself. Copilot CLI starts tool calls in parallel
            # batches, so an edit can start after a test run yet finish first.
            done = results.get(index, index)
            key = (float(session.events[done].timestamp), rank, done)
            if index in background and background[index].completion_index is not None:
                key = (background[index].facts["completed_at"], rank, done)
            if event.event_type == EventType.SESSION_START:
                selections.start(event)
            if event.event_type == EventType.TOOL_CALL:
                tool_calls += 1
            if event.event_type == EventType.ASSISTANT_RESPONSE and isinstance(event.data, dict):
                phrase = claim_phrase(event.data.get("text"))
                if phrase and (claim is None or key > claim.key):
                    claim = Claim(phrase, session.session_id, key)
                continue
            if _is_apply_patch(event):
                # A hooked Codex patch keeps its text in ``command``; it is not a
                # shell run. A failed or declined patch changed nothing.
                if index not in unapplied:
                    paths = _patch_targets(event)
                    logs.write(index, event, paths)
                    writes.extend((key, _normalise_path(path, cwd)) for path in paths)
                continue
            if _is_write(event):
                path = _path_from_event(event)
                logs.write(index, event, event_paths(event) or [path])
                writes.append((key, _normalise_path(path, cwd)))
            elif is_edit(event):
                # Other providers also name targets under filePath or absolute_path.
                targets = event_paths(event)
                logs.write(index, event, targets)
                other_edits.extend((key, _normalise_path(path, cwd)) for path in targets)
            if not _is_shell_call(event):
                continue
            if is_intent_marker(event):
                # Stating the goal for Entire is not a command the reviewer
                # needs counted. It stays in tool_calls.
                continue
            command = _command_text(event)
            paths = write_targets(command)
            logs.write(index, event, paths)
            writes.extend((key, _normalise_path(path, cwd)) for path in paths)
            shell_calls += 1
            selected = selections.read(event, command)
            shape = _run_shape(command)
            for segment in shape.segments:
                runner = _segment_label(segment)
                if runner and runner[0] in test_transitions.RUNNERS:
                    destinations = test_transitions.report_paths(segment)
                    eligible = shape.exact and len(shape.segments) == 1 and len(destinations) == 1
                    reports.extend((index, path, eligible) for path in destinations if path.endswith(".xml"))
            labels = [label for label in map(_segment_label, shape.segments) if label]
            if not labels:
                continue
            outcome, code, reason = _attribute(shape, outcomes.get(
                index, ("unknown", None, "no valid result recorded"),
            ))
            summaries: dict[str, str | NoPass] = {}
            if index in results and (outcome == "passed" or reason in _MASKED_REASONS):
                summaries = summary_evidence([name for name, _ in labels], session.events[results[index]])
            seen: set[tuple[str, str]] = set()
            for label, kind in labels:
                if (label, kind) in seen:
                    continue
                seen.add((label, kind))
                if label in test_transitions.RUNNERS:
                    call = index if len(shape.segments) == 1 and shape.exact else -1
                    named.setdefault(label, []).append((key, call))
                summary = summaries.get(label)
                if isinstance(summary, NoPass):
                    # A successful command can still report zero passing tests.
                    prefix = "exit 0, " if code == 0 else ""
                    run_outcome, run_code, run_reason = "unknown", code, prefix + summary.describe()
                    outcome_source = None
                elif outcome == "unknown" and summary is not None:
                    run_outcome, run_code, run_reason = summary, None, ""
                    outcome_source = "runner_summary"
                else:
                    run_outcome, run_code, run_reason = outcome, code, reason
                    outcome_source = None if outcome == "unknown" else "exit_status"
                runs.append({
                    "call_index": index,
                    "label": label,
                    "kind": kind,
                    "outcome": run_outcome,
                    "exit_code": run_code,
                    "outcome_source": outcome_source,
                    "reason": run_reason,
                    **({"background_shell": background[index].facts} if index in background else {}),
                    **({"skipped_tests": summary.skipped} if isinstance(summary, NoPass) else {}),
                    **retries.get(index, {}),
                    "session_id": session.session_id,
                    "key": key,
                    # Which tests ran. Compared here, never reported.
                    "selection": None if run_outcome == "failed" and ran_no_tests(
                        label, run_code, session.events[results[index]] if index in results else None,
                    ) else selected.get(label),
                })
                if (
                    run_outcome == "unknown" and label not in summaries
                    and reason in {"no exit status", "no valid result recorded"}
                    and len(labels) == 1 and len(paths) == 1 and shape.exact
                ):
                    segment = logged_segment(command, shape.segments, shape.operators)
                    if _segment_label(segment) == (label, kind):
                        pending[index] = runs[-1], len(writes) - 1

        if independence is not None:
            independence.observe(session.session_id, session.events, results, outcomes, runs[first_run:])

        runners = {i: run["label"] for i, (run, _) in pending.items()}
        for index, summary in logs.summaries(session.events, runners, results, outcomes).items():
            run, write = pending[index]
            # The acknowledgement and log read may arrive long after launch.
            # Intervening edits matter, but the run's own redirect is not one.
            key = (float(session.events[index].timestamp), rank, index)
            writes[write] = key, writes[write][1]
            run.update(key=key, outcome=summary, outcome_source="runner_summary",
                       summary_from_log=True, reason="")

        first_edit = min(
            (key for key, path in writes[first_write:] + other_edits if not is_test_path(path)),
            default=None,
        )
        xml = logs.junit_reports(session.events, reports, results, outcomes)

        def read_tests(label: str, call: int) -> tuple[bool, dict[str, bool]]:
            if call not in results:
                return False, {}
            text = output_text(xml.get(call))
            if not text or not text.lstrip().startswith(("<?xml", "<testsuite")):
                text = output_text(session.events[results[call]])
            is_xml = bool(text and text.lstrip().startswith(("<?xml", "<testsuite")))
            return is_xml, test_transitions.outcomes(label, text)

        for label, observations in sorted(named.items()):
            observations.sort()
            start, first = observations[0]
            source_xml, baseline = (False, {})
            if first_edit is None or start < first_edit:
                source_xml, baseline = read_tests(label, first)
            final_tests = {}
            if baseline and len(observations) > 1:
                final_xml, cases = read_tests(label, observations[-1][1])
                if final_xml == source_xml:
                    final_tests = cases
            intermediate: set[str] = set()
            if baseline and final_tests:
                for _, call in observations[1:-1]:
                    intermediate_xml, cases = read_tests(label, call)
                    if intermediate_xml == source_xml:
                        intermediate.update(baseline.keys() & cases.keys())
            transitions.append(test_transitions.compare(
                session.session_id, label, baseline, final_tests, intermediate,
            ))

    source = "shell tool calls and linked results inside the session (not CI)"
    runs.sort(key=lambda item: item["key"])
    suppressions.sort(key=lambda item: item[0])
    for key, session_id, fact in suppressions:
        # A suppression matches check runs and a skip matches test runs.
        # Name the latest failing run of that kind in the same session before
        # the edit landed, so a pass bought by silencing it is visible in the facts.
        kind = "test" if fact["kind"] == "skip" else "check"
        earlier = [
            run for run in runs
            if run["session_id"] == session_id
            and run["outcome"] == "failed" and run["kind"] == kind and run["key"] < key
        ]
        fact["after_run"] = earlier[-1]["label"] if earlier else None

    if not runs:
        facts = {"runs": [], "shell_commands": shell_calls, "writes_after_last_run": 0}
        if background_shells:
            facts["background_shells"] = background_shells
        if suppressions:
            facts["suppressions"] = [fact for _, _, fact in suppressions]
        if tool_calls:
            detail = (
                f"No known test or check command among "
                f"{_plural(shell_calls, 'shell command')}."
            )
            finding = Finding("validation", "missing", "medium", source, detail, facts)
            return finding, runs, claim, tool_calls
        detail = "No tool calls captured, so test runs cannot be assessed."
        finding = Finding("validation", "inconclusive", "low", source, detail, facts)
        return finding, runs, claim, tool_calls

    runs.sort(key=lambda item: item["key"])
    latest: dict[str, dict[str, Any]] = {}
    for run in runs:
        latest[run["label"]] = run
    final = [latest[label] for label in sorted(latest)]
    for run in final:
        run["changed_after"] = len({path or str(key) for key, path in writes if key > run["key"]})
    last_key = runs[-1]["key"]
    facts = {
        "runs": [
            {key: run[key] for key in (
                *(("skipped_tests",) if "skipped_tests" in run else ()),
                "label", "kind", "outcome", "exit_code", "outcome_source", "session_id",
                "summary_from_log", "retry_test_counts", "assertion_change", "background_shell",
            ) if key in run}
            for run in runs
        ],
        "latest": [
            {key: run[key] for key in (
                *(("skipped_tests",) if "skipped_tests" in run else ()),
                "label", "kind", "outcome", "exit_code", "outcome_source", "changed_after",
                "summary_from_log", "retry_test_counts", "assertion_change", "background_shell",
            ) if key in run}
            for run in final
        ],
        "shell_commands": shell_calls,
        "writes_after_last_run": sum(1 for key, _ in writes if key > last_key),
    }
    if background_shells:
        facts["background_shells"] = background_shells
    if transitions:
        facts["transitions"] = transitions
    unresolved = uncovered_failures(runs)
    if unresolved:
        facts["unresolved_failures"] = unresolved
    if suppressions:
        facts["suppressions"] = [fact for _, _, fact in suppressions]

    def describe(run: dict[str, Any]) -> str:
        if run["outcome"] == "unknown":
            return f"{run['label']} outcome unknown ({run['reason']})"
        if run.get("summary_from_log"):
            return f"{run['label']} {run['outcome']} (runner summary from a later log read)"
        if run["outcome_source"] == "runner_summary":
            return f"{run['label']} {run['outcome']} (runner summary in output, not exit code)"
        code = "" if run["exit_code"] is None else f", exit {run['exit_code']}"
        return f"{run['label']} {run['outcome']}{code}"

    if any(run["outcome_source"] == "runner_summary" or "skipped_tests" in run
           or "retry_test_counts" in run for run in final):
        source += "; runner summary lines in linked output"
    if any(run.get("summary_from_log") for run in final):
        source += " including a later log read"
    if any("assertion_change" in run for run in final):
        source += "; runner diagnostics and a recorded test edit"
    if suppressions:
        source += "; recorded file edits"

    detail = "Last run: " + "; ".join(describe(run) for run in final) + "."
    for run in final:
        if notice := retry_notice(run.get("retry_test_counts")):
            detail += f" {run['label']}: {notice}"
        if notice := assertion_notice(run.get("assertion_change")):
            detail += f" {run['label']}: {notice}"
    for label in sorted({failure["label"] for failure in unresolved}):
        detail += f" An earlier {label} failure was not rerun by a later passing run."
    detail += test_transitions.counts(transitions)
    stale = [run for run in final if run["changed_after"]]
    if stale:
        detail += " Files changed after the last run of: " + ", ".join(
            f"{run['label']} ({_plural(run['changed_after'], 'file')})" for run in stale
        ) + "."
    followed = [fact for _, _, fact in suppressions if fact["after_run"]]
    if followed:
        noun = "suppression or skip" if len(followed) == 1 else "suppressions or skips"
        named = ", ".join(
            f"{fact['file']}:{fact['line']} ({fact['marker']}) after a failing "
            f"{fact['after_run']} run"
            for fact in followed[:_PATH_PREVIEW]
        )
        if len(followed) > _PATH_PREVIEW:
            named += f" +{len(followed) - _PATH_PREVIEW} more"
        detail += f" {len(followed)} {noun} added after a failing run: {named}."
    if (
        all(run["outcome"] == "passed" for run in final)
        and not stale
        and not unresolved
        and not followed
    ):
        exact = all(run["exit_code"] is not None for run in final)
        finding = Finding(
            "validation", "present", "high" if exact else "medium", source, detail, facts,
        )
    else:
        finding = Finding("validation", "partial", "medium", source, detail, facts)
    return finding, runs, claim, tool_calls


def _event_actions(event: TraceEvent) -> tuple[str, list[ForgeAction]]:
    """Read only the executable input of a recorded tool call."""
    if event.event_type != EventType.TOOL_CALL:
        return "", []
    command = ""
    arguments = event.data.get("arguments")
    if not isinstance(arguments, dict):
        arguments = event.data.get("tool_input")
    action = mcp_action(str(event.data.get("tool_name") or ""), arguments)
    actions: list[ForgeAction] = [action] if action else []
    if not actions and _is_shell_call(event) and not _is_apply_patch(event):
        command = call_command(event)
        actions = shell_actions(command)
    return command, actions


def _action_result(command: str, outcome: tuple[str, int | None, str]) -> str:
    result = outcome[0]
    if command:
        scripts = [script for script, _ in run_scripts(command)]
        result = "unknown" if any(map(has_repeater, scripts)) else _part_result(scripts, outcome)
    return result


def _forge_actions(sessions: Sequence[_Session]) -> list[dict[str, Any]]:
    """Return each approval and merge of a pull request that a tool call submitted."""
    # A subagent's prompts are written by its parent, not by a person.
    roots = {session.session_id for session in sessions if not session.is_subagent}
    found: list[dict[str, Any]] = []
    for session in sessions:
        outcomes: dict[int, tuple[str, int | None, str]] | None = None
        results: dict[int, int] = {}
        background: dict[int, ShellEvidence] = {}
        turn = 0
        for index, event in enumerate(session.events):
            if event.event_type == EventType.USER_PROMPT and not _app_generated(event):
                turn += 1
            if event.event_type != EventType.TOOL_CALL:
                continue
            command, actions = _event_actions(event)
            if not actions:
                continue
            if outcomes is None:
                outcomes, results = _call_outcomes(session.events, background=background)
            outcome = outcomes.get(index, ("unknown", None, ""))
            result = _action_result(command, outcome)
            returned = session.events[results[index]].timestamp if index in results else None
            if index in background:
                # A resumed plugin may record the notice later than the job ended.
                returned = background[index].facts["completed_at"]
            found.extend(
                {
                    "action": action.action,
                    "forge": action.forge,
                    "repository": action.repository,
                    "number": action.number,
                    "auto": action.auto,
                    "admin": action.admin,
                    "timestamp": event.timestamp,
                    "result_timestamp": returned,
                    "turn": turn if session.session_id in roots and turn else None,
                    "result": result,
                    "session_id": session.session_id,
                    "event_id": event.event_id,
                }
                for action in actions
            )
    return found


def assess_stewardship(sessions: Sequence[_Session], store: TraceStore) -> Finding:
    if not sessions:
        return _inconclusive("stewardship", "No session is linked, so no human turns were found.")
    roots = _root_sessions(sessions)
    turns = 0
    interventions = 0
    modes: set[str] = set()
    unknown_capture = 0
    for session in roots:
        seen_tool = False
        session_turns = 0
        for event in session.events:
            if _app_generated(event):
                continue
            if event.event_type == EventType.TOOL_CALL:
                seen_tool = True
            elif event.event_type == EventType.USER_PROMPT:
                session_turns += 1
                if seen_tool:
                    interventions += 1
            mode = event.data.get("permission_mode")
            if isinstance(mode, str) and _PERMISSION_MODE_RE.match(mode):
                modes.add(mode)
        turns += session_turns
        if not session_turns and not session.captures("prompt"):
            unknown_capture += 1
    ids = {session.session_id for session in sessions}
    try:
        requests = [req for req in list_requests(store) if req.session_id in ids]
    except OSError:
        requests = []
    approved = sum(1 for req in requests if req.state == "approved")
    denied = sum(1 for req in requests if req.state == "denied")
    pending = sum(1 for req in requests if req.state == "pending")
    facts = {
        "human_turns": turns,
        "interventions": interventions,
        "approvals_approved": approved,
        "approvals_denied": denied,
        "approvals_pending": pending,
        "permission_modes": sorted(modes),
    }
    source = "user_prompt events, approval requests, recorded permission modes"
    if submitted := _forge_actions(sessions):
        facts["forge_actions"] = submitted
        source += ", shell and MCP tool calls"
    detail = (
        f"{_plural(turns, 'human turn')}, {interventions} after the first tool call, "
        f"{approved + denied} approval {'decision' if approved + denied == 1 else 'decisions'}"
    )
    if pending:
        detail += f", {pending} pending"
    if modes:
        detail += f". Permission modes: {', '.join(sorted(modes))}"
    detail += "."
    if turns == 0:
        if unknown_capture:
            return Finding("stewardship", "inconclusive", "low", source, detail, facts)
        return Finding("stewardship", "missing", "high", source, detail, facts)
    if turns >= 2 or interventions or approved or denied:
        return Finding("stewardship", "present", "medium", source, detail, facts)
    return Finding("stewardship", "partial", "medium", source, detail, facts)


def _with_external(finding: Finding, external: ExternalEvidence | None) -> Finding:
    """Attach external signals as facts. The status and confidence stay as they are."""
    if external is None:
        return finding
    facts = dict(finding.facts)
    facts["external"] = external.to_dict()
    return Finding(
        finding.name, finding.status, finding.confidence, finding.source, finding.detail, facts
    )


def _with_external_scope(
    finding: Finding, sessions: Sequence[_Session], external: ExternalEvidence | None
) -> Finding:
    """Compare files with external agent lines against linked-session writes.

    Reported as a fact. The status and confidence stay as they are.
    """
    if external is None or not external.attributions:
        return finding
    from .line_attribution import scope_facts

    written: list[str] = []
    captured: list[str] = []
    for session in sessions:
        written.extend(session_file_activity(session.events).written)
        captured.extend(
            value for value in (session.meta.conversation_id, session.session_id) if value
        )
    attribution = scope_facts(external.attributions, captured, written, _same_file)
    if attribution is None:
        return finding
    facts = dict(finding.facts)
    facts["external_attribution"] = attribution
    return Finding(
        finding.name, finding.status, finding.confidence, finding.source, finding.detail, facts
    )


def _external_of(finding: Finding) -> list[dict[str, Any]]:
    external = finding.facts.get("external")
    return list(external.get("signals") or []) if isinstance(external, dict) else []


def assess_evidence(
    sessions: Sequence[_Session],
    store: TraceStore,
    matrix: CaptureMatrix,
    external: ExternalEvidence | None = None,
) -> Finding:
    return _with_external(_assess_evidence(sessions, store, matrix), external)


def _assess_evidence(
    sessions: Sequence[_Session],
    store: TraceStore,
    matrix: CaptureMatrix,
) -> Finding:
    if not sessions:
        return _inconclusive(
            "evidence",
            "No session is linked to this branch.",
            source="session link",
        )
    reports = [
        assess_session(store, s.session_id, s.meta, s.events, matrix) for s in sessions
    ]
    statuses = [report.result.status.value for report in reports]
    redaction = sorted({report.redaction.mode for report in reports})
    links = sorted({session.link for session in sessions})
    providers = sorted({report.result.provider or "unknown" for report in reports})
    app_generated_prompts = sum(_app_generated(event) for session in sessions for event in session.events)
    facts = {
        "sessions": [
            {
                "session_id": report.session_id,
                "status": report.result.status.value,
                "provider": report.result.provider or None,
                "redaction": report.redaction.mode,
                "reason_codes": sorted({reason.code for reason in report.result.reasons}),
                # The capture matrix's fixed text on what this capture misses,
                # safe to show in a public comment. Other reasons are codes.
                "limitations": list(dict.fromkeys(
                    reason.message for reason in report.result.reasons
                    if reason.code == "provider_blind_spot" and reason.message
                )),
            }
            for report in reports
        ],
        "link": links,
        "app_generated_prompts": app_generated_prompts,
    }
    config_changes = [
        {
            "path": _display_path(change.path),
            "session_id": session.session_id,
            "event_id": change.event_id,
        }
        for session in sessions
        for change in capture_config_changes(session.events)
    ]
    if config_changes:
        facts["capture_config_changed"] = config_changes
    counts = ", ".join(
        f"{statuses.count(status)} {status}"
        for status in ("healthy", "partial", "unknown", "invalid")
        if statuses.count(status)
    )
    detail = (
        f"Health: {counts} ({', '.join(providers)}). "
        f"Redaction: {', '.join(mode.replace('_', ' ') for mode in redaction)}. "
        f"Linked by: {', '.join(link.replace('_', ' ') for link in links)}."
    )
    if app_generated_prompts:
        detail += f" Skipped {_plural(app_generated_prompts, 'app-generated prompt')}."
    source = "agent-strace health, capture matrix, session link"
    weak_link = not set(links) <= _STRONG_LINKS
    if "invalid" in statuses:
        status, confidence = "missing", "high"
    elif "unknown" in statuses:
        status, confidence = "inconclusive", "medium"
    elif "partial" in statuses:
        status, confidence = "partial", "high"
    else:
        status, confidence = "present", "high"
    if weak_link:
        confidence = "low"
        if status == "present":
            status = "partial"
    return Finding("evidence", status, confidence, source, detail, facts)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _load_sessions(
    store: TraceStore,
    linked: Sequence[LinkedSession],
    matrix: CaptureMatrix,
) -> list[_Session]:
    sessions: list[_Session] = []
    for item in linked:
        meta = store.load_meta(item.session_id)
        events = store.load_events(item.session_id)
        require_object_event_data(events, session_id=item.session_id)
        require_usable_timestamps(events, session_id=item.session_id)
        provider = detect_provider(meta, events).provider
        entry = matrix.entry(provider) if provider else None
        sessions.append(_Session(item.session_id, item.link, meta, events, provider, entry))
    return sessions


_BASE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_WINDOWS_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:/")


def _changed_files_spec(commits: str, cwd: str | Path = ".") -> str:
    """Return the ``base...head`` revision spec for the PR's changed files, or ""."""
    if commits:
        # A..B and A...B both name the PR's own changes as git diff A...B,
        # which compares B with the merge base, as the PR Files tab does.
        if commits.startswith("-"):
            return ""
        if "..." in commits:
            return commits
        return commits.replace("..", "...", 1) if ".." in commits else ""
    # A merge_group job has no base branch; its event names the queue's
    # parent commit and the commit that adds this pull request to it.
    queued = merge_group_range()
    if queued:
        return queued
    base = pull_request_base_branch()
    if not _BASE_REF_RE.match(base) or ".." in base or base.endswith(("/", ".lock")):
        return ""
    in_pull_request, head = pull_request_head_sha(cwd)
    if in_pull_request and not head:
        return ""
    return f"refs/remotes/origin/{base}...{head or 'HEAD'}"


# A PR that changes more files than this reads as unknown changed files.
_MAX_PR_FILES = 10_000
# The newest sessions read when a link is checked against the PR.
_MAX_LINK_SCAN = 200
# Scope lists at most this many changed files that no linked session wrote.
_MAX_NOT_WRITTEN = 50
# A write counts for the PR from this long before its earliest commit to this
# long after its latest one: the work before the first commit, and clock skew.
_WINDOW_BEFORE = 24 * 3600
# An hour after the last commit leaves room for a recording clock that runs ahead.
_WINDOW_AFTER = 60 * 60


class PRFiles(tuple):
    """The repository paths a pull request changes, from :func:`pr_changed_files`.

    A tuple of paths. ``window`` is ``(start, end)`` in seconds since the
    epoch: when a session's write can be part of the PR. It runs from 24
    hours before the earliest author or committer time of the PR's commits
    to an hour after the latest committer time, and is None when git
    cannot read those times. ``spec`` is the ``base...head`` they come from.
    """

    window: tuple[float, float] | None
    spec: str

    def __new__(
        cls, paths: Iterable[str], window: tuple[float, float] | None = None, spec: str = "",
    ) -> PRFiles:
        files = super().__new__(cls, paths)
        files.window = window
        files.spec = spec
        files._checkouts = {}
        return files


def _checkout_for(changed_files: Sequence[str], cwd: str | Path) -> _Checkout:
    """The checkout at *cwd*, read once for the :class:`PRFiles` of one review."""
    cache = getattr(changed_files, "_checkouts", None)
    if not isinstance(cache, dict):
        return _checkout(cwd, tracked=True)
    key = str(cwd)
    if key not in cache:
        cache[key] = _checkout(cwd, tracked=True)
    return cache[key]


def _pr_window(spec: str, cwd: str | Path) -> tuple[float, float] | None:
    """The time window of the commits in *spec* (``A...B``), as :class:`PRFiles` says."""
    out = _git_output(["log", "--format=%at %ct", spec.replace("...", "..", 1), "--"], str(cwd))
    starts: list[int] = []
    ends: list[int] = []
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            continue
        author, committer = int(parts[0]), int(parts[1])
        starts.append(min(author, committer))
        ends.append(committer)
    if not starts:
        return None
    return float(min(starts) - _WINDOW_BEFORE), float(max(ends) + _WINDOW_AFTER)


def pr_changed_files(commits: str = "", *, cwd: str | Path = ".") -> PRFiles | None:
    """Return the repository paths the pull request adds or changes, or None.

    With ``--commits A..B`` (or ``A...B``) this is ``git diff A...B``.
    Without it, in a pull request job, the target branch from
    :func:`pull_request_base_branch` is read from ``refs/remotes/origin`` and
    diffed against the PR head the same way. In a GitHub ``merge_group``
    job it is the event's ``base_sha...head_sha``.
    Deleted files are left out. None means the files are unknown: no range
    or base, another range form, a git failure, an empty diff, or more than
    10,000 files. The result is a :class:`PRFiles` tuple, whose ``window``
    comes from ``git log A..B``.
    """
    spec = _changed_files_spec(commits, cwd)
    if not spec:
        return None
    out = _git_output(
        ["diff", "--name-only", "--no-renames", "--diff-filter=d", "-z", spec, "--"], str(cwd)
    )
    paths = sorted({path for path in (out or "").split("\0") if path})
    if len(paths) > _MAX_PR_FILES or not paths:
        return None
    return PRFiles(paths, _pr_window(spec, cwd), spec)


class _TrackedDirectories:
    """The directories that hold a tracked file of the checkout at *root*,
    from the root. ``git ls-files`` runs the first time they are asked for,
    and only once."""

    def __init__(self, root: str) -> None:
        self.root = root
        self._found: frozenset[str] | None = None

    def __call__(self) -> frozenset[str]:
        if self._found is None:
            files = _git_output(["ls-files", "-z"], self.root) or ""
            self._found = tracked_directories(path for path in files.split("\0") if path)
        return self._found


@dataclass(frozen=True)
class _Checkout:
    """The repository the review runs in: its root, its remotes as
    ``host/owner/repo``, ``(path, branch)`` of each worktree git lists,
    a function that returns each directory that holds a tracked file, from
    the root, and ``(name, url)`` of each configured remote."""

    root: str
    remotes: frozenset[str]
    worktrees: tuple[tuple[str, str | None], ...] = ()
    tracked: Callable[[], frozenset[str]] = frozenset
    remote_urls: tuple[tuple[str, str], ...] = ()


def _checkout(cwd: str | Path, *, tracked: bool = False) -> _Checkout:
    """Read the checkout at *cwd*; with *tracked*, it can also read the
    directories its tracked files are in, when they are first needed."""
    root = (_git_output(["rev-parse", "--show-toplevel"], str(cwd)) or "").strip()
    raw = _git_output(["config", "--get-regexp", r"^remote\..*\.url$"], str(cwd)) or ""
    remotes = set()
    remote_urls: dict[str, str] = {}
    for line in raw.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        key, url = parts
        if key.startswith("remote.") and key.endswith(".url") and len(key) > 11:
            remote_urls[key[7:-4]] = url.strip()
        identity = _remote_identity(url)
        if identity:
            remotes.add(identity)
    worktrees = tuple(listed_worktrees(str(cwd))) if root else ()
    if root and tracked:
        return _Checkout(
            root, frozenset(remotes), worktrees, _TrackedDirectories(root), tuple(remote_urls.items()),
        )
    return _Checkout(root, frozenset(remotes), worktrees, remote_urls=tuple(remote_urls.items()))


def _real(path: str) -> str:
    """Return absolute *path* with symlinks resolved, or "".

    A recorded path may name another host, as a UNC path or one under
    ``/net`` does: :func:`agent_trace.session_worktrees.real_path` keeps such
    a path as written instead of looking it up.
    """
    return real_path(path)


def _inside(path: str, root: str) -> bool:
    """True when real *path* is *root* or under it, ignoring case where the OS does."""
    try:
        common = os.path.commonpath([path, root])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(root)


def _repo_path(written: str, root: str) -> str:
    """Return an absolute *written* path relative to *root*, or "" when it is outside.

    The result keeps the case of *written*, so it compares with git's paths.
    """
    real_root = _real(root) if root else ""
    real_path = _real(written)
    if not real_root or not real_path or not _inside(real_path, real_root):
        return ""
    relative = os.path.relpath(real_path, real_root)
    return "" if relative == "." else relative.replace(os.sep, "/")


class _SuffixIndex:
    """Changed paths by their last components, so ``b/c.py`` finds ``a/b/c.py``.

    A trie of path components, last first. Each node lists the changed
    paths that end with the components on the way to it.
    """

    __slots__ = ("children", "paths")

    def __init__(self, changed: Iterable[str] = ()) -> None:
        self.children: dict[str, _SuffixIndex] = {}
        self.paths: list[str] = []
        for path in changed:
            node = self
            for part in reversed(path.split("/")):
                child = node.children.get(part)
                if child is None:
                    child = node.children[part] = _SuffixIndex()
                node = child
                node.paths.append(path)

    def ending_with(self, path: str) -> list[str]:
        node: _SuffixIndex | None = self
        for part in reversed(path.split("/")):
            node = node.children.get(part)
            if node is None:
                return []
        return node.paths


def _pr_files_written(
    written: Iterable[str],
    changed: Sequence[str],
    root: str = "",
    index: _SuffixIndex | None = None,
) -> set[str]:
    """Return the changed paths that a written path names.

    Session paths are relative to the session's working directory, which is
    the repository root or a directory in it, and stay absolute outside it.
    Git paths are relative to the repository root. An absolute path counts
    only when it is inside *root*, the root of this checkout, so a file of
    the same name in another repository never matches. *index* is a
    :class:`_SuffixIndex` of *changed*, built once when called per session.
    """
    if index is None:
        index = _SuffixIndex(changed)
    changed_set = set(changed)
    found: set[str] = set()
    for path in written:
        if _is_absolute(path):
            relative = _repo_path(path, root)
            if relative in changed_set:
                found.add(relative)
            continue
        found.update(index.ending_with(path))
    return found


def _is_absolute(path: str) -> bool:
    return path.startswith("/") or bool(_WINDOWS_ABSOLUTE_RE.match(path))


def _written_path(path: str, cwd: str) -> str:
    """Return a written path with ``.`` and ``..`` resolved, or "" to leave it out."""
    if not path or _is_absolute(path):
        return path
    value = posixpath.normpath(path)
    if value == ".." or value.startswith("../"):
        if not _is_absolute(cwd):
            return ""
        value = posixpath.normpath(f"{cwd.rstrip('/')}/{value}")
    return "" if value == "." else value


def _event_time(event: TraceEvent) -> float | None:
    """The event's time, or None when it is not usable.

    0.0 is not usable either: ``import`` records it for a time it cannot read.
    """
    return usable_time(event.timestamp) or None


def _event_writes(event: TraceEvent, index: int, cwd: str, unapplied: set[int]) -> list[str]:
    """The paths one event of a session wrote, as :func:`_timed_writes` says.

    *index* is the event's place in the session, *cwd* the session's working
    directory and *unapplied* the indexes of its ``apply_patch`` calls that
    did not apply.
    """
    if _is_apply_patch(event):
        if index in unapplied:
            return []
        paths = [_normalise_path(path, cwd) for path in _patch_targets(event)]
    else:
        paths = _file_activity([event], cwd)[1] + _shell_writes(event, cwd)
    return [value for value in (_written_path(path, cwd) for path in paths) if value]


def _timed_writes(events: list[TraceEvent]) -> list[tuple[float | None, str]]:
    """Return each path a session wrote, with the time of the call that wrote it.

    These are the writes of :func:`agent_trace.pr_comment.session_file_activity`,
    one entry per call, with ``.`` and ``..`` resolved as :func:`_written_paths`
    says. The time is None when the event's is not usable (see :func:`_event_time`).
    """
    cwd = _session_cwd(events)
    unapplied = _unapplied_patches(events)
    return [
        (_event_time(event), path)
        for index, event in enumerate(events)
        for path in _event_writes(event, index, cwd, unapplied)
    ]


def _call_directory(event: TraceEvent, default: str) -> str | None:
    """The directory a shell call ran in, as :class:`agent_trace.runner_log.RunnerLogs` reads it.

    That is the call's own ``workdir`` or ``cwd`` argument when it has one,
    else *default*, the session's directory. None when the call names a
    directory that is not absolute.
    """
    args = tool_arguments(event)[0]
    value = args.get("workdir", args.get("cwd"))
    if value is None or value == "":
        return default
    if not isinstance(value, str) or "\x00" in value or not _absolute_cwd(value):
        return None
    return value.replace("\\", "/")


def _written_paths(events: list[TraceEvent]) -> list[str]:
    """Return the paths a session wrote, with ``.`` and ``..`` resolved.

    A relative path that leaves the session's working directory, such as
    ``../README.md``, is made absolute against it, so it is matched only
    inside this checkout. It is left out when the working directory is not
    known.
    """
    return list(dict.fromkeys(path for _, path in _timed_writes(events)))


def _repository_match(meta: SessionMeta, checkout: _Checkout, trees: RepoTrees) -> bool | None:
    """True when the session ran in this repository, False when it ran in another.

    The session's recorded ``git_repo`` remote or ``working_dir`` decides.
    A remote with a repository name none of this checkout's remotes has is
    another repository, even when the working directory is inside this
    checkout, as in a nested clone or a submodule. A remote that matches
    none of this checkout's remotes but has the same repository name, such
    as a fork, is not known to be another repository. A working directory
    inside this checkout or another worktree git lists for it is this
    repository; *trees*, built from *checkout*, says which those are. None
    means unknown.
    """
    attribution = usable_object(meta.attribution)
    remote = attribution.get("git_repo")
    identity = _remote_identity(remote) if isinstance(remote, str) else ""
    working_dir = attribution.get("working_dir")
    if identity and identity in checkout.remotes:
        return True
    names = {remote_name.rsplit("/", 1)[-1] for remote_name in checkout.remotes}
    if identity and names and identity.rsplit("/", 1)[-1] not in names:
        return False
    if isinstance(working_dir, str) and working_dir and checkout.root and trees.is_listed(working_dir):
        return True
    return None


def link_by_changed_files(
    store: TraceStore,
    linked: Sequence[LinkedSession],
    changed_files: Sequence[str] | None,
    *,
    branch: str = "",
    cwd: str | Path = ".",
) -> list[LinkedSession]:
    """Check a link by branch or by time against the files the PR changes.

    Explicit links are kept. When the changed files are known, the newest
    200 sessions are read, with the sessions *linked* names. A write counts
    for the PR only when it was made in the PR's time window (see
    :class:`PRFiles`), in this repository, and not on another branch that a
    recorded git command names (see :class:`_LinkContext`).

    A ``branch`` link stands when one of its sessions wrote one of the
    files. Otherwise, as for a ``commit_time`` or ``latest`` link, the
    session that wrote the most of them is linked instead:

    - ``file_overlap`` (strong) when it wrote them on the PR branch, or when
      its recorded remote or working directory is this repository, or its
      recorded branch is the PR branch;
    - ``file_overlap_other_branch`` (weak) when it was recorded on another
      branch;
    - ``file_overlap_unverified`` (weak) otherwise, and for a session that
      recorded any branch when *branch* is an unresolved merge queue branch.

    A session recorded in another repository is skipped. A stronger link
    wins, then more files, then the start closest to the head commit. Only a
    ``file_overlap`` session replaces a ``branch`` link.

    When no session wrote one of the files, or a ``branch`` link has only a
    weak replacement, ``branch_unverified`` (weak)
    links each session whose recorded git command put a working tree of
    this repository on the PR branch in the window, or, when none did, each
    session of a ``branch`` link. A session
    linked by time stays linked, still weak, only if it is among the
    sessions read, its capture shows no file writes, it has an event in the
    window, and it was not recorded in another repository.
    """
    if changed_files is None or not linked:
        return list(linked)
    kinds = {item.link for item in linked}
    if not kinds <= _TIME_LINKS | {"branch"}:
        return list(linked)
    head_time = head_commit_timestamp(cwd)
    context = _LinkContext(changed_files, branch=branch, cwd=cwd)
    listed = store.list_sessions()
    # Every session a branch link names is read, even past the newest 200.
    named = {item.session_id for item in linked if item.link == "branch"}
    metas = listed[:_MAX_LINK_SCAN]
    metas.extend(meta for meta in listed[_MAX_LINK_SCAN:] if meta.session_id in named)
    sessions = [context.add(meta, _session_events(store, meta.session_id)) for meta in metas]
    context.resolve()
    writes = {data.place.session_id: context.pr_writes(data) for data in sessions}

    if kinds == {"branch"} and any(writes[item.session_id].files for item in linked
                                   if item.session_id in writes):
        return [
            replace(item, written=writes[item.session_id].files if item.session_id in writes
                    else frozenset())
            for item in linked
        ]
    best: tuple[tuple[int, int, float, float, str], LinkedSession] | None = None
    # Sessions that may still stand for the PR when none wrote its files:
    # no file writes in their capture, and not recorded in another repository.
    unseen: set[str] = set()
    moved: list[str] = []
    for data in sessions:
        if data.match is False:
            continue
        session_id = data.place.session_id
        found = writes[session_id]
        if not data.writes:
            unseen.add(session_id)
        if found.moved:
            moved.append(session_id)
        if not found.files:
            continue
        rank, link = context.rank(data, found)
        started = usable_time(data.meta.started_at)
        distance = (
            abs(started - head_time)
            if started is not None and head_time is not None
            else float("inf")
        )
        key = (rank, -len(found.files), distance, -(started or 0.0), session_id)
        if best is None or key < best[0]:
            best = (key, LinkedSession(session_id, link, found.files))
    # Only a strong candidate replaces sessions recorded on the PR branch.
    if best is not None and (kinds != {"branch"} or best[0][0] == 0):
        return [best[1]]
    if moved:
        return [LinkedSession(session_id, "branch_unverified", frozenset())
                for session_id in reversed(moved)]
    if kinds == {"branch"}:
        return [LinkedSession(item.session_id, "branch_unverified", frozenset())
                for item in linked]
    # A session linked by time with no event in the PR's window cannot stand for it.
    active = {data.place.session_id for data in sessions if context.active(data)}
    return [replace(item, written=frozenset()) for item in linked
            if item.session_id in unseen and item.session_id in active]


def _session_events(store: TraceStore, session_id: str) -> list[TraceEvent]:
    """Return a session's events, or [] when they cannot be read."""
    try:
        events = store.load_events(session_id)
        require_object_event_data(events, session_id=session_id)
    except (OSError, ValueError, TypeError):
        return []
    return events


@dataclass(frozen=True)
class _SessionData:
    """What linking reads from one session: where it ran, what it wrote, and
    which of its git steps :class:`RepoTrees` took as this repository's."""

    meta: SessionMeta
    place: SessionPlace
    match: bool | None
    writes: tuple[tuple[float | None, str], ...]
    steps: tuple[tuple[float, int, GitStep], ...]
    # The usable event times, in order.
    times: tuple[float, ...]
    # When the session ran, from its start and end times, else its first and
    # last usable event times; None when nothing says.
    span: tuple[float, float] | None


@dataclass(frozen=True)
class _PRWrites:
    """The PR's changed files one session wrote in the PR's window.

    ``on_branch`` were written on the PR branch, ``other`` on another branch
    that only the session's start branch says, and ``unknown`` where the
    branch is not known. A write on another branch that a recorded git
    command or ``git worktree list`` names is left out. ``moved`` is True
    when one of the session's git steps put a working tree of this
    repository on the PR branch in the window.
    """

    on_branch: frozenset[str] = frozenset()
    other: frozenset[str] = frozenset()
    unknown: frozenset[str] = frozenset()
    moved: bool = False

    @property
    def files(self) -> frozenset[str]:
        return self.on_branch | self.other | self.unknown


class _LinkContext:
    """Reads sessions' writes as writes to the pull request.

    The review checkout, its worktrees and the git steps of the sessions
    added (see :mod:`agent_trace.session_worktrees`) say which working tree
    of this repository a write went to, as which repository path, and on
    which branch. Call :meth:`add` for each session, then :meth:`resolve`,
    then :meth:`pr_writes`.
    """

    def __init__(self, changed_files: Sequence[str], *, branch: str, cwd: str | Path) -> None:
        self.changed = set(changed_files)
        self.index = _SuffixIndex(changed_files)
        window = getattr(changed_files, "window", None)
        self.window: tuple[float, float] | None = window
        self.checkout = _checkout_for(changed_files, cwd)
        # A merge queue branch is never a session's recorded branch, so it says
        # nothing about where a session was recorded, and cannot vouch for one
        # recorded on any branch.
        self.queue = merge_queue_pull_request(branch) is not None
        self.branch = branch
        self.known_branch = "" if branch == "HEAD" or self.queue else branch
        self.trees = RepoTrees(
            self.checkout.root, self.checkout.remotes, self.checkout.worktrees, self.checkout.tracked,
        )

    def in_window(self, when: float | None, data: _SessionData | None = None) -> bool:
        """True when *when* is in the PR's window, or the window is not known.

        An unusable *when* (None) is placed by the session's span, from *data*.
        A session with no span, which has no usable event time, is not placed
        in time, so its writes count, as they did before the window.
        """
        if self.window is None:
            return True
        if when is None:
            span = data.span if data is not None else None
            return span is None or (span[0] <= self.window[1] and span[1] >= self.window[0])
        return self.window[0] <= when <= self.window[1]

    def add(self, meta: SessionMeta, events: list[TraceEvent]) -> _SessionData:
        attribution = usable_object(meta.attribution)
        start = str(attribution.get("git_branch", "") or "")
        cwd = _session_cwd(events) or _absolute_cwd(attribution.get("working_dir"))
        match = _repository_match(meta, self.checkout, self.trees)
        times = sorted(when for when in map(_event_time, events) if when is not None)
        # The session's start and end count only when an event has a usable
        # time. A start stored as 0.0, as an import of a file with no times
        # stores it, reads back as the time the session is loaded, after all
        # its events: the first event is the start then. A start before the
        # last event is kept, since the session's start branch was read at it.
        stored = usable_time(meta.started_at)
        started = (times[0] if stored is None or stored > times[-1] else stored) if times else None
        ended = (usable_time(meta.ended_at) or times[-1]) if times else None
        span = (started, max(started, ended or started)) if started is not None else None
        place = SessionPlace(meta.session_id, cwd.replace("\\", "/"), start, match is True,
                             started)
        # Each event's writes, then its git steps: one shell command is lexed once.
        write_cwd = _session_cwd(events)
        unapplied = _unapplied_patches(events)
        outcomes, _ = _call_outcomes(events)
        writes: list[tuple[float | None, str]] = []
        steps: list[tuple[float, int, GitStep]] = []
        for index, event in enumerate(events):
            when = _event_time(event)
            writes.extend((when, path) for path in _event_writes(event, index, write_cwd, unapplied))
            if when is None or not _is_shell_call(event) or _is_apply_patch(event):
                continue
            directory = _call_directory(event, place.cwd)
            # A call that failed may not have made its git steps.
            if directory is None or outcomes.get(index, ("",))[0] == "failed":
                continue
            for step in git_steps(_command_text(event), directory, branch=self.known_branch):
                steps.append((when, self.trees.record(when, step, place), step))
        return _SessionData(meta, place, match, tuple(writes), tuple(steps), tuple(times), span)

    def resolve(self) -> None:
        self.trees.resolve()

    def active(self, data: _SessionData) -> bool:
        """True when the session has an event in the PR's window, or the window is not known.

        A session with no usable event time is placed by its span.
        """
        if self.window is None:
            return True
        if not data.times:
            return self.in_window(None, data)
        first = bisect.bisect_left(data.times, self.window[0])
        return first < len(data.times) and data.times[first] <= self.window[1]

    def files_at(
        self, path: str, when: float | None, data: _SessionData,
    ) -> tuple[Sequence[str], str]:
        """The changed files a path the session wrote at *when* names, and the
        key of the working tree it is in. No files means it names none."""
        located = self.trees.locate(path, when, data.place)
        if located is None:
            return [], ""
        if located.suffix:
            return self.index.ending_with(located.path), located.tree
        return [located.path] if located.path in self.changed else [], located.tree

    def pr_writes(self, data: _SessionData) -> _PRWrites:
        on_branch: set[str] = set()
        other: set[str] = set()
        unknown: set[str] = set()
        if data.match is not False:
            for when, path in data.writes:
                if not self.in_window(when, data):
                    continue
                files, tree = self.files_at(path, when, data)
                if not files:
                    continue
                written, recorded = self.trees.branch_at(tree, when, data.place)
                if not self.known_branch or not written:
                    unknown.update(files)
                elif written == self.known_branch:
                    on_branch.update(files)
                elif not recorded:
                    other.update(files)
        moved = bool(self.known_branch) and data.match is not False and any(
            step.branch == self.known_branch and number in self.trees.accepted
            and self.in_window(when)
            for when, number, step in data.steps
        )
        return _PRWrites(frozenset(on_branch), frozenset(other), frozenset(unknown), moved)

    def rank(self, data: _SessionData, found: _PRWrites) -> tuple[int, str]:
        """The rank and link of a session that wrote *found*: a lower rank wins."""
        if found.on_branch:
            return 0, "file_overlap"
        recorded = data.place.start_branch
        recorded = "" if recorded == "HEAD" else recorded
        if recorded and self.known_branch and recorded != self.branch:
            return 2, "file_overlap_other_branch"
        if self.queue and recorded:
            return 1, "file_overlap_unverified"
        if data.match or (recorded and recorded == self.known_branch):
            return 0, "file_overlap"
        return 1, "file_overlap_unverified"


def _trailer_written_files(
    store: TraceStore,
    session_id: str,
    changed_files: Sequence[str] | None,
    cwd: str | Path,
) -> frozenset[str] | None:
    """Return the subset of *changed_files* written by a trailer-linked session.

    Computed without the PR time window or branch filter so cross-branch or
    cherry-picked sessions linked by commit trailer are not falsely reported
    under ``pr_files_not_written``.
    """
    if changed_files is None:
        return None
    events = _session_events(store, session_id)
    if not events:
        return frozenset()
    working_dir = ""
    try:
        meta = store.load_meta(session_id)
        attribution = usable_object(meta.attribution)
        raw_wd = attribution.get("working_dir")
        if isinstance(raw_wd, str):
            working_dir = raw_wd
    except (OSError, ValueError, TypeError):
        pass
    eff_cwd = _session_cwd(events) or working_dir
    checkout = _checkout_for(changed_files, cwd)
    roots = [r for r in (checkout.root, *(wt for wt, _ in checkout.worktrees)) if r]
    changed_set = set(changed_files)
    cwd_in_known_root = bool(eff_cwd) and any(
        _inside(_real(eff_cwd), _real(root)) for root in roots if _real(eff_cwd) and _real(root)
    )
    matched: set[str] = set()
    for raw in _written_paths(events):
        if _is_absolute(raw):
            abs_path = raw
        elif eff_cwd and cwd_in_known_root:
            abs_path = os.path.normpath(os.path.join(eff_cwd, raw))
        else:
            abs_path = ""
        if abs_path:
            for root in roots:
                rel = _repo_path(abs_path, root)
                if rel and rel in changed_set:
                    matched.add(rel)
                    break
        else:
            rel = raw.replace("\\", "/")
            while rel.startswith("./"):
                rel = rel[2:]
            if rel in changed_set:
                matched.add(rel)
    return frozenset(matched)


def link_sessions(
    store: TraceStore,
    requested: Iterable[str] = (),
    *,
    branch: str = "",
    changed_files: Sequence[str] | None = None,
    commits: str | None = None,
    cwd: str | Path = ".",
    unknown_trailers: list[UnknownTrailerSession] | None = None,
) -> list[LinkedSession]:
    """Resolve the sessions to review and how each one was linked.

    *changed_files* are the PR's changed paths from :func:`pr_changed_files`.
    When given, a link by branch or by time is checked against them (see
    :func:`link_by_changed_files`). With no *branch*, the current branch is
    used for both steps. When *commits* is not ``None``, reviewed commits are
    also inspected for ``Agent-Strace-Session`` trailers; known IDs link as
    ``commit_trailer`` and unknown or malformed values are appended to
    *unknown_trailers* without being linked.
    """
    requested = [value for value in requested if value]
    if requested:
        linked: list[LinkedSession] = []
        for value in requested:
            session_id = store.find_session(value)
            if not session_id:
                raise PRCommentError(f"Session not found: {value}")
            if session_id not in [item.session_id for item in linked]:
                linked.append(LinkedSession(session_id, "explicit"))
        return linked

    known_ids: list[str] = []
    all_covered = False
    if commits is not None:
        known_ids, found_unknown, all_covered = resolve_commit_trailers(
            store, commits=commits or "", changed_files=changed_files, cwd=cwd,
        )
        if unknown_trailers is not None and found_unknown:
            unknown_trailers.extend(found_unknown)

    if known_ids:
        trailer_linked = [
            LinkedSession(
                sid,
                _TRAILER_LINK,
                _trailer_written_files(store, sid, changed_files, cwd),
            )
            for sid in known_ids
        ]
        if all_covered:
            return trailer_linked
        known_set = set(known_ids)
        if store.list_sessions():
            branch = branch or current_branch()
            ids, link = select_sessions_with_link(store, branch=branch)
            base_linked = [LinkedSession(session_id, link) for session_id in ids]
            base_linked = link_by_changed_files(
                store, base_linked, changed_files, branch=branch, cwd=cwd,
            )
            return [
                *trailer_linked,
                *(
                    item
                    for item in base_linked
                    if item.link in _STRONG_LINKS and item.session_id not in known_set
                ),
            ]
        return trailer_linked

    if not store.list_sessions():
        return []
    branch = branch or current_branch()
    ids, link = select_sessions_with_link(store, branch=branch)
    linked = [LinkedSession(session_id, link) for session_id in ids]
    return link_by_changed_files(store, linked, changed_files, branch=branch, cwd=cwd)


def strict_link_split(
    linked: Sequence[LinkedSession],
) -> tuple[list[LinkedSession], tuple[LinkedSession, ...]]:
    """Split *linked* into the sessions ``--strict-links`` keeps and those it refuses.

    A session named on the command line, matched by branch, or found by
    ``file_overlap`` is kept. One linked by time, recorded on another branch,
    on the PR branch without writing its files, or not known to be from this
    repository is refused.
    """
    kept = [item for item in linked if item.link in _STRONG_LINKS]
    refused = tuple(item for item in linked if item.link not in _STRONG_LINKS)
    return kept, refused


def _with_pr_files(
    finding: Finding,
    sessions: Sequence[_Session],
    changed_files: Sequence[str] | None,
    linked: Sequence[LinkedSession] = (),
    branch: str = "",
) -> Finding:
    """List the PR's changed files that no linked session wrote, as facts.

    ``pr_files_not_written`` holds the first 50 paths and
    ``pr_files_not_written_count`` the full count. With no linked session,
    every changed file is listed. A write counts as :func:`link_by_changed_files`
    says: the files linking found, or, for a session linked another way, its
    writes in the PR's window, read the same way.
    """
    if changed_files is None:
        return finding
    found = {item.session_id: item.written for item in linked if item.written is not None}
    covered: set[str] = set()
    for files in found.values():
        covered.update(files)
    others = [session for session in sessions if session.session_id not in found]
    if others:
        context = _LinkContext(changed_files, branch=branch, cwd=".")
        read = [context.add(session.meta, session.events) for session in others]
        context.resolve()
        for data in read:
            covered.update(context.pr_writes(data).files)
    missing = [path for path in changed_files if path not in covered]
    facts = dict(finding.facts)
    facts["pr_files"] = len(changed_files)
    facts["pr_files_not_written"] = [_display_path(path) for path in missing[:_MAX_NOT_WRITTEN]]
    facts["pr_files_not_written_count"] = len(missing)
    return replace(finding, facts=facts)


def _with_unrecorded(
    finding: Finding, sessions: Sequence[_Session], store: TraceStore, changed_files: Sequence[str] | None,
) -> Finding:
    """List the files git says a session changed that no linked session has a write for.

    A shell redirect target is left out: Scope already counts it as written.
    With the PR's *changed_files*, only those are listed, so a comment on the
    PR does not name a file that is not in it. They leave out deleted files,
    so a deleted one is always listed: git tracked it, so it is no scratch file.
    """
    listed = None if changed_files is None else set(changed_files)
    unrecorded = []
    for session in sessions:
        others = [other.events for other in sessions if other is not session]
        report = session_working_tree(store, session.session_id, session.events, others)
        unrecorded.extend(
            {"path": _display_path(change.path), "session_id": session.session_id}
            for change in (report.unrecorded if report else ())
            if not change.shell_target and (listed is None or change.path in listed or change.deleted)
        )
    if not unrecorded:
        return finding
    return replace(finding, facts={**finding.facts, "unrecorded_change": unrecorded})


def _capped(findings: Sequence[Finding]) -> tuple[Finding, ...]:
    """Lower every confidence to low, for a weak link, with the cross-check's."""
    capped = []
    for finding in findings:
        facts = finding.facts
        crosscheck = facts.get("crosscheck")
        if isinstance(crosscheck, dict) and crosscheck.get("confidence"):
            facts = {**facts, "crosscheck": {**crosscheck, "confidence": "low"}}
        capped.append(replace(finding, confidence="low", facts=facts))
    return tuple(capped)


def _with_unknown_trailers(
    report: ReviewReport,
    unknown_trailers: Sequence[UnknownTrailerSession],
) -> ReviewReport:
    """Attach unknown ``Agent-Strace-Session`` trailers to *report* idempotently."""
    items = tuple(unknown_trailers)
    if not items:
        return report
    entries = [item.to_dict() for item in items]
    updated_findings: list[Finding] = []
    for finding in report.findings:
        if finding.name != "evidence":
            updated_findings.append(finding)
            continue
        facts = dict(finding.facts)
        if facts.get("unknown_trailer_sessions") == entries:
            updated_findings.append(finding)
            continue
        facts["unknown_trailer_sessions"] = entries
        names = ", ".join(inert(item.session_id) for item in items[:_PATH_PREVIEW])
        more = f" (+{len(items) - _PATH_PREVIEW} more)" if len(items) > _PATH_PREVIEW else ""
        commit_count = len({sha for item in items for sha in item.commits})
        where = (
            f" in {commit_count} commit{'s' if commit_count != 1 else ''}"
            if commit_count
            else ""
        )
        note = (
            f" Unknown Agent-Strace-Session trailer(s){where} "
            f"(reported, not trusted, not linked): {names}{more}."
        )
        new_status = "partial" if finding.status == "present" else finding.status
        updated_findings.append(
            replace(finding, status=new_status, detail=finding.detail + note, facts=facts)
        )
    return replace(
        report,
        findings=tuple(updated_findings),
        unknown_trailer_sessions=items,
    )


def build_report(
    store: TraceStore,
    linked: Sequence[LinkedSession],
    threshold: Threshold,
    *,
    branch: str = "",
    matrix: CaptureMatrix | None = None,
    artifacts: Artifacts | None = None,
    external: ExternalEvidence | None = None,
    disclosure: DisclosureConfig | None = None,
    changed_files: Sequence[str] | None = None,
    ci: CIResult | None = None,
    unknown_trailers: Sequence[UnknownTrailerSession] = (),
) -> ReviewReport:
    """Grade the linked sessions. *ci* is the head commit's CI from --ci-checks."""
    matrix = matrix or load_capture_matrix()
    sessions = _load_sessions(store, linked, matrix)
    scope = _with_unrecorded(assess_scope(sessions), sessions, store, changed_files)
    scope = _with_external_scope(scope, sessions, external)
    scope = _with_pr_files(scope, sessions, changed_files, linked, branch)
    scope = _with_dependencies(scope, sessions, changed_files)
    scope = _with_numeric(scope, sessions, threshold.numeric_paths)
    scope = _with_destructive(scope, sessions)
    checkout = _checkout_for(changed_files, ".") if changed_files else None
    scope = _with_network(scope, sessions, threshold.network_allow, checkout=checkout)
    findings = (
        _with_tickets(
            assess_rationale(sessions), [session.meta.tickets for session in sessions], external,
        ),
        scope,
        assess_validation(
            sessions, ci, changed_files=changed_files, external=external,
            root=checkout.root if checkout is not None else "",
        ),
        assess_stewardship(sessions, store),
        assess_evidence(sessions, store, matrix, external),
    )
    result = (
        assess_disclosure(disclosure, linked, external)
        if disclosure is not None and disclosure.enabled else None
    )
    report = ReviewReport(
        branch, tuple(linked), findings, threshold, artifacts, external, result,
        assessed={s.session_id: (s.meta, s.events) for s in sessions},
        delegated_reviews=tuple(
            row for session in sessions
            for row in session_reviews(store, session.meta, session.events)
        ),
    )
    if report.evidence == "weak":
        report = replace(report, findings=_capped(findings))
    return _with_unknown_trailers(report, unknown_trailers)


def review_session_findings(store: TraceStore, session_id: str) -> tuple[Finding, ...]:
    """Return the findings ``review SESSION`` grades for one session.

    The session is linked explicitly, as ``review SESSION`` links it, so the
    findings are the same deterministic rationale, scope, validation,
    stewardship and evidence health findings.
    """
    report = build_report(store, [LinkedSession(session_id, "explicit")], Threshold())
    return report.findings


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _scope_paths(finding: Finding) -> list[str]:
    paths = finding.facts.get("ungrounded") or []
    return [str(path) for path in paths]


def _numeric_lines(finding: Finding) -> list[str]:
    entries = finding.facts.get("numeric") or []
    lines = []
    for entry in entries[:_PATH_PREVIEW]:
        location = f"{entry['file']}:{entry['start_line']}-{entry['end_line']}"
        tested = ""
        if "covered" in entry:
            tested = {True: ", file executed", False: ", file not executed", None: ", coverage unknown"}[entry["covered"]]
        lines.append(f"{location} ({entry['rule']}{tested})")
    count = max(usable_count(finding.facts.get("numeric_count")), len(entries))
    if count > _PATH_PREVIEW:
        lines.append(f"+{count - _PATH_PREVIEW} more")
    return lines


def _scope_reads(finding: Finding) -> list[str]:
    reads = finding.facts.get("reads") or []
    return [str(entry) for entry in reads]


_OWN_SCRIPTS = "Written, then run in the session"


def _own_scripts(finding: Finding) -> list[str]:
    runs = finding.facts.get("executed_own_script") or []
    return list(dict.fromkeys(str(run["path"]) for run in runs))


_DESTRUCTIVE = "Destructive commands the session ran (warning only)"


def _destructive_lines(finding: Finding, code: Callable[[str], str]) -> tuple[list[str], int]:
    """Return the first destructive commands, and how many more there are. *code* renders an ID."""
    items = finding.facts.get("destructive") or []
    lines = []
    for item in items[:_PATH_PREVIEW]:
        notes = [f"event {code(item['event_id'])}"]
        if item["severity"] == "high":
            notes.insert(0, "names a production target")
        if asked := item["asked_for_confirmation"]:
            notes.append(f"skips the confirmation asked for in {code(asked['event_id'])}")
        if credential := item["credential_access"]:
            notes.append(f"after a credential read or token search in {code(credential['event_id'])}")
        if not (asked or credential) and item["previous_event_id"]:
            notes.append(f"after {code(item['previous_event_id'])}")
        lines.append(f"{code(item['rule'])} ({', '.join(notes)})")
    count = max(usable_count(finding.facts.get("destructive_count")), len(items))
    return lines, count - len(lines)


_UNRECORDED = "Changed during the session with no recorded write"


def _unrecorded_paths(finding: Finding) -> list[str]:
    changes = finding.facts.get("unrecorded_change") or []
    return list(dict.fromkeys(str(change["path"]) for change in changes))


_INSTALLED = "Packages the session installed"


def _installed(finding: Finding, code: Callable[[str], str]) -> list[str]:
    """Return each installed package with its notes. *code* renders a name or host."""
    packages: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for item in finding.facts.get("installed_packages") or []:
        packages.setdefault((item["name"], item["ecosystem"], item["host"]), []).append(item)
    listed = []
    for (name, _ecosystem, host), items in packages.items():
        notes = []
        if host:
            notes.append("from an unknown source" if host == UNKNOWN_HOST else f"from {code(host)}")
        if not any(item["named_in_prompt"] for item in items):
            notes.append("not named in a prompt")
        if all(item["result"] == "failed" for item in items):
            notes.append("failed")
        listed.append(code(name) + (f" ({', '.join(notes)})" if notes else ""))
    return listed


def _dependency_lines(finding: Finding, code: Callable[[str], str]) -> list[tuple[str, str, int]]:
    """Return ``(label, first items, how many more)`` for each kind of dependency change.

    *code* renders a name, version or path.
    """
    facts = finding.facts.get("dependencies")
    if not isinstance(facts, Mapping):
        return []
    packages = []
    for item in facts["packages"]:
        old, new = item["old_version"], item["new_version"]
        if item["change"] == "changed" and old and new and old != new:
            text = f"{code(item['name'])} {code(old)} to {code(new)}"
        else:
            text = " ".join(filter(None, (code(item["name"]), code(new) if new else "", item["change"])))
        notes = []
        if item["change"] != "removed":
            if item["host"]:
                notes.append("from an unknown source" if item["host"] == UNKNOWN_HOST else f"from {code(item['host'])}")
            if item["change"] == "added" and item["named_in_prompt"] is False:
                notes.append("not named in a prompt")
        if item["change"] == "changed" and item["old_section"] != item["new_section"]:
            notes += [f"{was} {code(item[side])}" for was, side in (("in", "new_section"), ("was in", "old_section"))
                      if item[side]]
        packages.append(text + (f" ({', '.join(notes)})" if notes else ""))
    locks = facts["lockfiles"]
    # Items the facts count and do not hold.
    cut = {name: facts[f"{name}_count"] - len(facts[name]) for name in ("packages", "unread")}
    return [(label, ", ".join(items[:_PATH_PREVIEW]), max(len(items) - _PATH_PREVIEW, 0) + more) for label, items, more in (
        ("Dependencies changed", list(dict.fromkeys(packages)), cut["packages"]),
        ("Lockfiles changed without a manifest", [
            code(item["path"]) for item in locks if item["change"] == "changed" and not item["manifest_changed"]
        ], 0),
        ("New kind of lockfile", [
            f"{code(item['path'])} (the base has {', '.join(map(code, item['replaces']))})"
            for item in locks if item["replaces"]
        ], 0),
        ("New package sources", [
            f"{'unknown' if item['host'] == UNKNOWN_HOST else code(item['host'])} in {code(item['path'])}"
            for item in facts["sources"]
        ], 0),
        ("Manifests not compared", [f"{code(item['path'])} ({item['reason']})" for item in facts["unread"]], cut["unread"]),
    ) if items]


def _network_lines(
    finding: Finding,
    code: Callable[[str], str],
    plain: Callable[[str], str] = inert,
) -> list[tuple[str, str, int]]:
    """Return ``(label, first items, how many more)`` for session network activity.

    *code* renders a host, tool, sensitive-file label, or event ID.
    *plain* escapes inline text such as tool categories and upload kinds.
    """
    facts = finding.facts.get("network")
    if not isinstance(facts, Mapping):
        return []

    def safe_plain(value: Any) -> str:
        return plain(str(value).replace("|", "/"))

    lines: list[tuple[str, str, int]] = []

    alerts = facts.get("alerts") or []
    if isinstance(alerts, list) and alerts:
        alert_items = []
        for item in alerts[:_PATH_PREVIEW]:
            if not isinstance(item, Mapping):
                continue
            calls = usable_count(item.get("calls_between"))
            read_eid = str(item.get("read_event_id") or "")
            req_eid = str(item.get("request_event_id") or "")
            if calls == 0 and read_eid == req_eid:
                timing = f"same call, event {code(req_eid)}" if req_eid else "same call"
            elif read_eid and req_eid:
                timing = f"{_plural(calls, 'call')} later, events {code(read_eid)} -> {code(req_eid)}"
            else:
                timing = f"{_plural(calls, 'call')} later"
            alert_items.append(
                f"read {code(str(item['sensitive_label']))} then new host {code(str(item['host']))} "
                f"via {code(str(item['tool']))} ({timing})"
            )
        if alert_items:
            total = max(usable_count(facts.get("alerts_count")), len(alerts))
            lines.append((
                "High-severity network alerts (warning only)",
                ", ".join(alert_items),
                max(total - len(alert_items), 0),
            ))

    destinations = facts.get("destinations") or []
    allow = facts.get("allow") or []
    unexpected_hosts = facts.get("unexpected_hosts") or []
    if isinstance(destinations, list) and (destinations or unexpected_hosts):
        def format_dest(item: Mapping[str, Any]) -> str:
            tools = [safe_plain(tool) for tool in (item.get("tools") or ()) if tool]
            host = code(str(item["host"]))
            return f"{host} ({', '.join(tools)})" if tools else host

        unexpected_dests = [
            item for item in destinations
            if isinstance(item, Mapping) and not item.get("expected", True)
        ]
        allowed_dests = [
            item for item in destinations
            if isinstance(item, Mapping) and item.get("expected", True)
        ]
        total_dests = max(usable_count(facts.get("destinations_count")), len(destinations))
        has_allow = isinstance(allow, list) and bool(allow)
        has_unexpected = bool(unexpected_dests) or (
            isinstance(unexpected_hosts, list) and bool(unexpected_hosts)
        )
        if has_allow and has_unexpected:
            unexpected_total = max(
                usable_count(facts.get("unexpected_hosts_count")),
                len(unexpected_dests),
                len(unexpected_hosts) if isinstance(unexpected_hosts, list) else 0,
            )
            if unexpected_dests:
                shown_unexpected = [format_dest(item) for item in unexpected_dests[:_PATH_PREVIEW]]
            else:
                shown_unexpected = [code(str(host)) for host in unexpected_hosts[:_PATH_PREVIEW]]
            if shown_unexpected:
                lines.append((
                    "Network hosts outside allowlist",
                    ", ".join(shown_unexpected),
                    max(unexpected_total - len(shown_unexpected), 0),
                ))
            if allowed_dests:
                shown_allowed = [format_dest(item) for item in allowed_dests[:_PATH_PREVIEW]]
                allowed_total = max(total_dests - unexpected_total, len(allowed_dests))
                lines.append((
                    "Network hosts (allowed)",
                    ", ".join(shown_allowed),
                    max(allowed_total - len(shown_allowed), 0),
                ))
        elif destinations:
            shown_dests = [
                format_dest(item) for item in destinations[:_PATH_PREVIEW]
                if isinstance(item, Mapping)
            ]
            if shown_dests:
                lines.append((
                    "Network hosts",
                    ", ".join(shown_dests),
                    max(total_dests - len(shown_dests), 0),
                ))

    uploads = facts.get("uploads") or []
    if isinstance(uploads, list) and uploads:
        upload_items = []
        for item in uploads[:_PATH_PREVIEW]:
            if not isinstance(item, Mapping):
                continue
            host = code(str(item["host"]))
            kind = safe_plain(item.get("kind") or "upload")
            raw_eid = str(item.get("event_id") or "")
            label = item.get("sensitive_label")
            parts = [kind]
            if label:
                parts.append(f"sensitive: {code(str(label))}")
            if raw_eid:
                parts.append(f"event {code(raw_eid)}")
            upload_items.append(f"{host} ({', '.join(parts)})")
        if upload_items:
            total = max(usable_count(facts.get("uploads_count")), len(uploads))
            lines.append((
                "Network uploads",
                ", ".join(upload_items),
                max(total - len(upload_items), 0),
            ))

    return lines


_FORGE_ACTIONS = "Approvals and merges the session submitted"


def _submitted(finding: Finding, code: Callable[[str], str]) -> list[str]:
    """Return each approval and merge with its notes. *code* renders a pull request."""
    actions: dict[tuple[Any, ...], list[Mapping[str, Any]]] = {}
    for item in finding.facts.get("forge_actions") or []:
        key = tuple(item[name] for name in ("action", "forge", "repository", "number", "auto", "admin"))
        actions.setdefault(key, []).append(item)
    listed = []
    for (action, forge, repository, number, auto, admin), items in actions.items():
        mark = "#" if forge == "github" else "!"
        name = repository + (f"{mark}{number}" if number else "")
        notes = []
        if auto:
            notes.append("auto-merge")
        if admin:
            notes.append("as an administrator")
        if not number:
            notes.append("number not in the call")
        if all(item["result"] == "failed" for item in items):
            notes.append("failed")
        listed.append(action + (f" {code(name)}" if name else "") + (f" ({', '.join(notes)})" if notes else ""))
    return listed


_CONFIG_CHANGED = "Changed files that control capture"


def _config_changed(finding: Finding) -> list[str]:
    changes = finding.facts.get("capture_config_changed") or []
    return list(dict.fromkeys(str(change["path"]) for change in changes))


_NOT_CAPTURED = "Agent lines from external attribution, not written in a linked session"


def _not_captured_paths(finding: Finding) -> list[str]:
    attribution = finding.facts.get("external_attribution")
    if not isinstance(attribution, dict):
        return []
    return [str(path) for path in attribution.get("not_captured") or []]


_NOT_WRITTEN = "Changed in the PR, not written by a linked session"


def _not_written(finding: Finding) -> tuple[list[str], int, int]:
    """Return the listed paths, how many there are in all, and the PR's file count."""
    paths = finding.facts.get("pr_files_not_written")
    if not isinstance(paths, list):
        return [], 0, 0
    listed = [str(path) for path in paths]
    count = max(usable_count(finding.facts.get("pr_files_not_written_count")), len(listed))
    return listed, count, usable_count(finding.facts.get("pr_files"))


def _code_cell(value: str) -> str:
    """A code span for the findings table, where a `|` would end the cell."""
    return _code_span(value, table=True)


# Sources whose signals always name one agent. Agent co-author and agent author
# signals name theirs in the subject, and a Made-with signal in its facts when
# the value is Cursor.
_SOURCE_AGENTS = {
    SOURCE_COPILOT: AGENT_COPILOT_CLOUD,
    SOURCE_CLAUDE_SESSION: AGENT_CLAUDE_CODE,
    SOURCE_CLAUDE_OTEL: AGENT_CLAUDE_CODE,
    SOURCE_AIDER_NAME: AGENT_AIDER,
}


def external_agents(external: ExternalEvidence | None) -> list[str]:
    """Name what each external signal that shows agent involvement points to.

    That is the agent's name when the signal identifies one, such as an
    agent co-author, and the signal's source label otherwise.
    """
    if external is None:
        return []
    names: dict[str, None] = {}
    for signal in external.signals:
        if not signal.shows_agent:
            continue
        if signal.source in (SOURCE_AGENT_COAUTHOR, SOURCE_AGENT_AUTHOR):
            agent = signal.subject
        elif signal.source == SOURCE_MADE_WITH:
            agent = signal.facts.get("agent", "")
        else:
            agent = _SOURCE_AGENTS.get(signal.source, "")
        names.setdefault(AGENT_NAMES.get(agent) or signal.label, None)
    return list(names)


_NO_SESSION_HEADLINE = "No session evidence"
_NO_SESSION_TEXT = "No recorded agent session is linked to this change."
_WEAK_TEXT = (
    "Weak link: the session was linked by time, recorded on another branch, "
    "on the PR branch without writing its files, "
    "or not known to be from this repository. "
    "Every finding's confidence is capped at low."
)


def _headline(report: ReviewReport) -> tuple[str, str]:
    """Return the lead sentence and its detail for a report with no session or a weak link."""
    if report.evidence == "none":
        detail = _NO_SESSION_TEXT
        agents = external_agents(report.external)
        if agents:
            detail += " External evidence shows agent involvement (not graded): "
            detail += ", ".join(agents) + "."
        if report.refused:
            count = len(report.refused)
            detail += (
                f" --strict-links refused {count} weakly linked "
                f"session{'s' if count != 1 else ''}."
            )
        return _NO_SESSION_HEADLINE, detail
    # A review note that was used explains its own weak link.
    if report.evidence == "weak" and getattr(report.note, "state", "") != "used":
        return "", _WEAK_TEXT
    return "", ""


def session_source(link: str) -> str:
    """Return where a linked session's evidence came from, for its link."""
    return SESSION_SOURCES.get(link, "agent-trace session")


def _verdict_line(report: ReviewReport) -> str:
    """Return the Markdown check result, why, and the threshold."""
    reasons = [
        f"{finding.label} is `{finding.status}` at {finding.confidence} confidence"
        for finding in report.failing
    ]
    if report.artifacts is not None and report.artifacts.cognitive_debt_fails:
        reasons.append("cognitive debt is not a pass")
    if report.disclosure is not None and report.disclosure.fails_check:
        reasons.append(f"disclosure: {report.disclosure.label}")
    why = f"Fails: {'; '.join(reasons)}." if reasons else "No finding fails the threshold."
    return (
        f"Check: **{'pass' if report.passed else 'fail'}**. {why} "
        f"Threshold {report.threshold.describe()} ({_table_text(report.threshold.source)})."
    )


def _linked_session_lines(report: ReviewReport) -> list[str]:
    """Return a Markdown list of the linked sessions, their source, and their link."""
    return _session_lines(report.sessions)


def _session_lines(sessions: Sequence[LinkedSession]) -> list[str]:
    """Return a Markdown list of *sessions*, their source, and their link."""
    lines = []
    for linked in sessions[:_SESSION_PREVIEW]:
        label = LINK_LABELS.get(linked.link)
        lines.append(
            f"- {_code_span(linked.session_id)} ({session_source(linked.link)}), "
            f"linked by {_code_span(linked.link)}" + (f": {label}" if label else "")
        )
    if len(sessions) > _SESSION_PREVIEW:
        lines.append(f"- +{len(sessions) - _SESSION_PREVIEW} more")
    return lines


def _write_goal(report: ReviewReport, session_id: str, w: Callable[[str], object]) -> None:
    """Write the goal the agent stated for a session. Text output only."""
    assessed = report.assessed.get(session_id)
    goal = session_goal(assessed[1]) if assessed else ""
    if goal:
        w(f"  Goal (agent-stated, unverified): {inert(goal)}\n")


def _signature_lines(signatures: Sequence[CheckpointSignature]) -> list[str]:
    """Return the Markdown section on the Entire checkpoints' signatures."""
    code = _code_span
    lines = [f"**Checkpoint signatures.** {SIGNATURE_NOT_GRADED}", ""]
    lines.extend(
        f"**Warning:** {_markdown_line(text)}" for text in signature_warnings(signatures, code)
    )
    if lines[-1] != "":
        lines.append("")
    lines.extend(
        f"- {_markdown_line(describe_signature(signature, code))}"
        for signature in signatures[:_SESSION_PREVIEW]
    )
    rest = Counter(signature.state for signature in signatures[_SESSION_PREVIEW:])
    if rest:
        order = sorted(rest, key=lambda state: (-rest[state], SIGNATURE_STATES.index(state)))
        counts = ", ".join(f"{rest[state]} {state}" for state in order)
        lines.append(f"- +{sum(rest.values())} more: {counts}")
    lines.append("")
    return lines


_TEXT_STATUS_COLOURS = {
    "present": "green", "partial": "yellow", "missing": "red", "inconclusive": "gray",
}


def format_text(report: ReviewReport, out: TextIO) -> None:
    """Write the text report. Colour only when *out* is a terminal."""
    s = style_for(out)
    w = out.write
    headline, detail = _headline(report)
    if headline:
        w(f"{headline}. {detail}\n\n")
    verdict = s.paint("pass", "bold", "green") if report.passed else s.paint("fail", "bold", "red")
    w(f"Reviewability: {verdict}\n")
    w(f"Branch:    {inert(report.branch or 'unknown')}\n")
    if report.sessions:
        for linked in report.sessions:
            w(f"Session:   {s.dim(inert(linked.session_id))} ({LINK_LABELS[linked.link]})\n")
            _write_goal(report, linked.session_id, w)
    else:
        w(f"Session:   none ({LINK_LABELS['none']})\n")
    for linked in report.refused:
        label = LINK_LABELS.get(linked.link, linked.link)
        w(f"{s.red('Refused:')}   {inert(linked.session_id)} ({inert(label)}; --strict-links)\n")
    for unknown in report.unknown_trailer_sessions:
        w(f"Unknown:   {s.dim(inert(unknown.session_id))} (unknown Agent-Strace-Session trailer, not linked)\n")
    w(f"Evidence:  {report.evidence}\n")
    w(f"Threshold: {report.threshold.describe().replace('`', '')} ({report.threshold.source})\n\n")
    if detail and not headline:
        w(f"{detail}\n\n")
    if report.checkpoint_signatures:
        w("Checkpoint signatures:\n")
        for signature in report.checkpoint_signatures:
            w(f"  - {describe_signature(signature)}\n")
        for warning in signature_warnings(report.checkpoint_signatures):
            w(f"  WARNING: {warning}\n")
        w(f"  {SIGNATURE_NOT_GRADED}\n\n")
    if report.note is not None:
        lines = report.note.text_lines()
        w(f"{lines[0]}\n")
        for line in lines[1:]:
            w(f"  {line}\n")
        w("\n")
    for finding in report.findings:
        mark = f"  {s.paint('FAIL', 'bold', 'red')}" if report.threshold.fails(finding) else ""
        colour = _TEXT_STATUS_COLOURS.get(finding.status)
        status = pad(finding.status, 13, s.paint(finding.status, colour) if colour else finding.status)
        w(f"{finding.label:<16} {status} {finding.confidence:<7}{mark}\n")
        w(f"  {inert(finding.detail)}\n")
        paths = _scope_paths(finding)
        if paths:
            shown = paths[:_PATH_PREVIEW]
            more = f" (+{len(paths) - len(shown)} more)" if len(paths) > len(shown) else ""
            w(f"  Not named or read: {', '.join(inert(path) for path in shown)}{more}\n")
        if numeric := _numeric_lines(finding):
            w(f"  Numeric/time-zone changes (warning only): {', '.join(inert(line) for line in numeric)}\n")
        reads = _scope_reads(finding)
        if reads:
            shown = reads[:_PATH_PREVIEW]
            more = f" (+{len(reads) - len(shown)} more)" if len(reads) > len(shown) else ""
            w(f"  Read context: {', '.join(inert(entry) for entry in shown)}{more}\n")
        paths = _own_scripts(finding)
        if paths:
            shown = paths[:_PATH_PREVIEW]
            more = f" (+{len(paths) - len(shown)} more)" if len(paths) > len(shown) else ""
            w(f"  {_OWN_SCRIPTS}: {', '.join(inert(path) for path in shown)}{more}\n")
        destructive, more = _destructive_lines(finding, inert)
        if destructive:
            w(f"  {_DESTRUCTIVE}: {', '.join(destructive)}{f' (+{more} more)' if more else ''}\n")
        paths = _unrecorded_paths(finding)
        if paths:
            shown = paths[:_PATH_PREVIEW]
            more = f" (+{len(paths) - len(shown)} more)" if len(paths) > len(shown) else ""
            w(f"  {_UNRECORDED}: {', '.join(inert(path) for path in shown)}{more}\n")
        packages = _installed(finding, inert)
        if packages:
            shown = packages[:_PATH_PREVIEW]
            more = f" (+{len(packages) - len(shown)} more)" if len(packages) > len(shown) else ""
            w(f"  {_INSTALLED}: {', '.join(shown)}{more}\n")
        for label, items, more in _dependency_lines(finding, inert):
            w(f"  {label}: {items}{f' (+{more} more)' if more else ''}\n")
        for label, items, more in _network_lines(finding, inert):
            w(f"  {label}: {items}{f' (+{more} more)' if more else ''}\n")
        submitted = _submitted(finding, inert)
        if submitted:
            shown = submitted[:_PATH_PREVIEW]
            more = f" (+{len(submitted) - len(shown)} more)" if len(submitted) > len(shown) else ""
            w(f"  {_FORGE_ACTIONS}: {', '.join(shown)}{more}\n")
        paths = _config_changed(finding)
        if paths:
            shown = paths[:_PATH_PREVIEW]
            more = f" (+{len(paths) - len(shown)} more)" if len(paths) > len(shown) else ""
            w(f"  {_CONFIG_CHANGED}: {', '.join(inert(path) for path in shown)}{more}\n")
        paths = _not_captured_paths(finding)
        if paths:
            shown = paths[:_PATH_PREVIEW]
            more = f" (+{len(paths) - len(shown)} more)" if len(paths) > len(shown) else ""
            named = ", ".join(inert(path) for path in shown)
            w(f"  {_NOT_CAPTURED} (not graded): {named}{more}\n")
        paths, count, total = _not_written(finding)
        if paths:
            shown = paths[:_PATH_PREVIEW]
            more = f" (+{count - len(shown)} more)" if count > len(shown) else ""
            named = ", ".join(inert(path) for path in shown)
            w(f"  {_NOT_WRITTEN} ({count} of {total}): {named}{more}\n")
        for line in (crosscheck_line(finding.facts), ci_line(finding.facts)):
            if line:
                w(f"  {line}\n")
        for line in ci_note_lines(finding.facts):
            w(f"    {line}\n")
        for line in coverage_lines(finding.facts, _PATH_PREVIEW):
            w(f"  {line}\n")
        w(f"  Source: {inert(finding.source)}\n")
    if report.external is not None:
        w(f"\nExternal evidence ({report.external.inputs()}):\n")
        for line in signal_lines(report.external):
            w(f"  - {line}\n")
        w(f"  {_external_grade(report)}\n")
    if report.disclosure is not None:
        disclosure = report.disclosure
        mark = "  FAIL" if disclosure.fails_check else ""
        w(f"\nDisclosure:      {disclosure.label} ({disclosure.mode}){mark}\n")
        w(f"  {disclosure.detail}\n")
        for label, value in disclosure.lines(lambda text: f'"{text}"'):
            w(f"  {label}: {inert(value)}\n")
        w(f"  {_disclosure_grade(disclosure)}\n")
    if report.artifacts is not None:
        w("\n")
        for label, value in _artifact_lines(
                report.artifacts, markdown=False, sessions=report.sessions):
            w(f"{label + ':':<16} {value}\n")
    if report_reads_ci(report):
        w("\nCaptured evidence and CI on the head commit. See docs/review.md.\n")
    else:
        w("\nCaptured evidence only. CI results are not read. See docs/review.md.\n")


def _artifact_lines(
    artifacts: Artifacts, *, markdown: bool, sessions: Sequence[LinkedSession] = (),
) -> list[tuple[str, str]]:
    def code(text: str) -> str:
        return _code_span(text) if markdown else text

    lines: list[tuple[str, str]] = []
    state = artifacts.packet_state
    if state != "not_requested":
        name = code(Path(artifacts.evidence_packet).name)
        if state == "uploaded":
            where = (
                f"[workflow artifact]({artifacts.url})" if markdown
                else f"workflow artifact {artifacts.url}"
            )
            lines.append(("Evidence packet", f"{name} in the {where}. Metadata only."))
        elif state == "local":
            lines.append(("Evidence packet", f"{name} (local file, not uploaded). Metadata only."))
        else:
            lines.append(("Evidence packet", "not generated."))
        covered = artifacts.packet_session
        linked_ids = [linked.session_id for linked in sessions]
        shown = code(covered) if markdown else inert(covered)
        if covered and covered not in linked_ids:
            label, value = lines[-1]
            lines[-1] = (label, f"{value} Covers session {shown}, not a linked session.")
        elif covered and len(linked_ids) > 1:
            label, value = lines[-1]
            value += f" Covers session {shown} only (1 of {len(linked_ids)} linked sessions)."
            lines[-1] = (label, value)
    cognitive = artifacts.cognitive_debt
    if cognitive is not None or artifacts.cognitive_debt_mode == "check":
        mode = "check" if artifacts.cognitive_debt_mode == "check" else "report only"
        if cognitive is None:
            value = "not generated. Unavailable, not a pass."
        elif cognitive.result == "unavailable":
            status = code(cognitive.status) + ", " if cognitive.status else ""
            value = f"{status}{cognitive.reason}. Unavailable, not a pass."
        else:
            value = f"{code(str(cognitive.status))}, {cognitive.reason}."
        if cognitive is not None and cognitive.external:
            value += " " + cognitive.external_text()
        if artifacts.cognitive_debt_fails:
            value += " Fails the check." if not markdown else " **Fails the check.**"
        lines.append(("Cognitive debt", f"{value} ({mode})"))
    if artifacts.url and state != "uploaded":
        link = f"[workflow artifact]({artifacts.url})" if markdown else artifacts.url
        lines.append(("Uploaded", link))
    return lines


def _external_grade(report: ReviewReport) -> str:
    if report.disclosure is not None and report.disclosure.graded:
        return "Never changes a finding's status. Graded only by the disclosure check below."
    return NOT_GRADED


def _disclosure_grade(disclosure: DisclosureResult) -> str:
    if not disclosure.graded:
        return NOT_GRADED
    if disclosure.fails_check:
        return "Fails the check."
    return 'Passes the check: only "evidence, not declared" and an agent Signed-off-by fail it.'


# A finding that fails the threshold is marked ❌ whatever its status.
_STATUS_MARKS = {"present": "✅", "partial": "🟡", "missing": "🟠", "inconclusive": "⚪"}


def _markdown_line(text: str) -> str:
    """Keep a Markdown line on one line, and HTML out of the text around its code spans.

    Inside a code span ``<`` is shown as it is, and an entity would show as
    its characters, so the spans stay as they are.
    """
    return _outside_code_spans(
        text.replace("\n", " "), lambda part: part.replace("<", "&lt;").replace(">", "&gt;"),
    )


def render_markdown(report: ReviewReport, *, heading: str = "### Reviewability") -> str:
    """Render a compact Markdown section for a PR comment or step summary.

    The check result comes first, then the evidence headline, the linked
    sessions, and the findings. An empty ``heading`` leaves the heading out.
    """
    from .review_insights import insight_lines

    lines = [heading, ""] if heading else []
    lines.extend([f"{'✅' if report.passed else '❌'} {_verdict_line(report)}", ""])
    headline, detail = _headline(report)
    if headline:
        lines.extend([f"**{headline}.** {detail}", ""])
    elif detail:
        lines.extend([detail, ""])
    if report.note is not None and report.note.state != "skipped":
        lines.extend([" ".join(report.note.markdown_lines()), ""])
    evidence = next((finding for finding in report.findings if finding.name == "evidence"), None)
    lead, insights = insight_lines(
        report.assessed,
        [linked.session_id for linked in report.sessions],
        (evidence.facts.get("sessions") or []) if evidence is not None else [],
    )
    lines.extend(lead)
    if report.sessions:
        lines.extend(["**Linked sessions**", ""])
        lines.extend(_linked_session_lines(report))
        lines.append("")
    if report.unknown_trailer_sessions:
        lines.extend(["**Unknown trailer sessions**", ""])
        for unknown in report.unknown_trailer_sessions:
            shas = ", ".join(_code_span(sha[:12]) for sha in unknown.commits[:_PATH_PREVIEW])
            more = (
                f" (+{len(unknown.commits) - _PATH_PREVIEW} more)"
                if len(unknown.commits) > _PATH_PREVIEW
                else ""
            )
            where = f" in {shas}{more}" if shas else ""
            lines.append(
                f"- {_code_span(unknown.session_id)} — "
                f"{_markdown_line('unknown Agent-Strace-Session trailer (not trusted, not linked)')}"
                f"{where}"
            )
        lines.append("")
    if report.checkpoint_signatures:
        lines.extend(_signature_lines(report.checkpoint_signatures))
    if report.refused:
        count = len(report.refused)
        lines.extend([
            f"**Strict links.** Refused {count} weakly linked "
            f"session{'s' if count != 1 else ''}, not reviewed:",
            "",
        ])
        lines.extend(_session_lines(report.refused))
        lines.append("")
    lines.extend([
        "| | Finding | Status | Confidence | Evidence |",
        "|---|---|---|---|---|",
    ])
    for finding in report.findings:
        status = finding.status
        fails = report.threshold.fails(finding)
        if fails:
            status = f"**{status}** (fails)"
        detail = _table_text(finding.detail)
        paths = _scope_paths(finding)
        if paths:
            shown = ", ".join(_code_cell(path) for path in paths[:_PATH_PREVIEW])
            more = f" +{len(paths) - _PATH_PREVIEW} more" if len(paths) > _PATH_PREVIEW else ""
            detail += f" Not named or read: {shown}{more}"
        if numeric := _numeric_lines(finding):
            detail += " Numeric/time-zone changes (warning only): " + ", ".join(
                _code_cell(line) for line in numeric
            )
        reads = _scope_reads(finding)
        if reads:
            shown = ", ".join(_code_cell(entry) for entry in reads[:_PATH_PREVIEW])
            more = f" +{len(reads) - _PATH_PREVIEW} more" if len(reads) > _PATH_PREVIEW else ""
            detail += f" Read context: {shown}{more}"
        paths = _own_scripts(finding)
        if paths:
            shown = ", ".join(_code_cell(path) for path in paths[:_PATH_PREVIEW])
            more = f" +{len(paths) - _PATH_PREVIEW} more" if len(paths) > _PATH_PREVIEW else ""
            detail += f" {_OWN_SCRIPTS}: {shown}{more}"
        destructive, more = _destructive_lines(finding, _code_cell)
        if destructive:
            detail += f" {_DESTRUCTIVE}: {', '.join(destructive)}{f' +{more} more' if more else ''}"
        paths = _unrecorded_paths(finding)
        if paths:
            shown = ", ".join(_code_cell(path) for path in paths[:_PATH_PREVIEW])
            more = f" +{len(paths) - _PATH_PREVIEW} more" if len(paths) > _PATH_PREVIEW else ""
            detail += f" {_UNRECORDED}: {shown}{more}"
        packages = _installed(finding, _code_cell)
        if packages:
            shown = ", ".join(packages[:_PATH_PREVIEW])
            more = f" +{len(packages) - _PATH_PREVIEW} more" if len(packages) > _PATH_PREVIEW else ""
            detail += f" {_INSTALLED}: {shown}{more}"
        for label, items, more in _dependency_lines(finding, _code_cell):
            detail += f" {label}: {items}{f' +{more} more' if more else ''}"
        for label, items, more in _network_lines(
            finding, _code_cell, plain=_table_text,
        ):
            detail += f" {label}: {items}{f' +{more} more' if more else ''}"
        submitted = _submitted(finding, _code_cell)
        if submitted:
            shown = ", ".join(submitted[:_PATH_PREVIEW])
            more = f" +{len(submitted) - _PATH_PREVIEW} more" if len(submitted) > _PATH_PREVIEW else ""
            detail += f" {_FORGE_ACTIONS}: {shown}{more}"
        paths = _config_changed(finding)
        if paths:
            shown = ", ".join(_code_cell(path) for path in paths[:_PATH_PREVIEW])
            more = f" +{len(paths) - _PATH_PREVIEW} more" if len(paths) > _PATH_PREVIEW else ""
            detail += f" {_CONFIG_CHANGED}: {shown}{more}"
        paths = _not_captured_paths(finding)
        if paths:
            # These paths come from files a fork can write; keep them in one table cell.
            shown = ", ".join(_code_cell(path) for path in paths[:_PATH_PREVIEW])
            more = f" +{len(paths) - _PATH_PREVIEW} more" if len(paths) > _PATH_PREVIEW else ""
            detail += f" {_NOT_CAPTURED} (not graded): {shown}{more}"
        paths, count, total = _not_written(finding)
        if paths:
            shown = ", ".join(_code_cell(path) for path in paths[:_PATH_PREVIEW])
            more = f" +{count - _PATH_PREVIEW} more" if count > _PATH_PREVIEW else ""
            detail += f" {_NOT_WRITTEN} ({count} of {total}): {shown}{more}"
        detail += coverage_cell(finding.facts, _code_cell, _PATH_PREVIEW)
        mark = "❌" if fails else _STATUS_MARKS.get(finding.status, "⚪")
        lines.append(f"| {mark} | {finding.label} | {status} | {finding.confidence} | {detail} |")
    lines.extend(["", "<details>", "<summary>Where each finding comes from</summary>", ""])
    lines.extend(f"- **{finding.label}**: {_table_text(finding.source)}" for finding in report.findings)
    lines.extend(["", "</details>"])
    lines.extend(insights)
    for finding in report.findings:
        notes = ci_note_lines(finding.facts)
        incomplete = ci_history_is_incomplete(finding.facts)
        if notes or incomplete:
            label = "**Commit status notes**"
            if incomplete:
                label += " (status history incomplete)"
            lines.extend(["", label, ""])
            lines.extend(f"- {_code_span(note)}" for note in notes)
    if report.external is not None:
        code = _code_span
        inputs = report.external.inputs(code)
        lines.extend(["", f"**External evidence** ({inputs}). {_external_grade(report)}", ""])
        lines.extend(
            f"- {_markdown_line(line)}" for line in signal_lines(report.external, code=code)
        )
    if report.disclosure is not None:
        disclosure = report.disclosure
        code = _code_span
        grade = _disclosure_grade(disclosure)
        if disclosure.fails_check:
            grade = f"**{grade}**"
        lines.extend([
            "",
            f"**Disclosure** ({disclosure.mode}): {disclosure.label}. {grade}",
            "",
            f"- {_markdown_line(disclosure.detail)}",
        ])
        lines.extend(
            f"- {label}: {_markdown_line(value)}" for label, value in disclosure.lines(code)
        )
    if report.artifacts is not None:
        lines.extend(["", "**Artifacts**", ""])
        lines.extend(
            f"- {label}: {value}"
            for label, value in _artifact_lines(
                report.artifacts, markdown=True, sessions=report.sessions)
        )
    validation = (
        "Validation is also checked against CI on the head commit."
        if report_reads_ci(report) else "Validation is in-session only, not CI."
    )
    lines.extend([
        "",
        f"<sub>Deterministic summary of captured session evidence. {validation} "
        "Missing capture is reported, not guessed. "
        f"[How to read this]({DOCS_URL})</sub>",
        "",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def add_threshold_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the threshold flags shared by ``review`` and ``pr-comment --review``."""
    parser.add_argument(
        "--fail-on", dest="fail_on", default=None, metavar="STATUSES",
        help="comma-separated statuses that fail: missing, partial, inconclusive, "
             "or none (default: missing)",
    )
    parser.add_argument(
        "--min-confidence", dest="min_confidence", default=None,
        choices=CONFIDENCES,
        help="lowest confidence that can fail the check (default: medium)",
    )
    parser.add_argument(
        "--findings", default=None, metavar="NAMES",
        help="comma-separated findings the threshold applies to (default: all)",
    )
    parser.add_argument(
        "--config", default=None, metavar="FILE",
        help="config file with a review block (default: .agent-strace.yaml if present)",
    )


def add_link_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the session link flags shared by ``review`` and ``pr-comment --review``."""
    parser.add_argument(
        "--strict-links", dest="strict_links", action="store_true",
        help="review only sessions named, matched by branch, or that wrote the PR's files "
             "in this repository; refuse a session linked by time, recorded on another "
             "branch, on the PR branch without writing its files, or not known to be "
             "from this repository",
    )


def add_ci_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the CI flag shared by ``review`` and ``pr-comment --review``."""
    parser.add_argument(
        "--ci-checks", dest="ci_checks", action="store_true",
        help="also read the GitHub check runs and commit statuses on the head commit and "
             "check the session's test runs and claims against them (needs GITHUB_TOKEN "
             "or GH_TOKEN with checks: read and statuses: read)",
    )


def add_coverage_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the coverage report flag shared by ``review`` and ``pr-comment --review``."""
    parser.add_argument(
        "--coverage", dest="coverage", default="", metavar="FILE",
        help="coverage report from the test run (coverage.py JSON, Istanbul JSON, LCOV, "
             "Cobertura XML or Go cover profile); list changed source files with zero "
             "executed lines",
    )


def coverage_from_args(args: argparse.Namespace, *, prog: str) -> CoverageReport | None:
    """Read the ``--coverage`` report, or None without the flag.

    A report that is missing or cannot be read is not an error: stderr says
    why, and coverage is unknown.
    """
    path = getattr(args, "coverage", "") or ""
    if not path:
        return None
    coverage = read_coverage(path)
    if coverage.state != "read":
        sys.stderr.write(
            f"{prog}: coverage report {inert(coverage.name)}: {coverage.reason}; "
            "coverage is unknown\n"
        )
    return coverage


def _write_times(events: Sequence[TraceEvent]) -> Iterable[tuple[float, str]]:
    """Yield when each write in a session finished and the path it wrote.

    When the result's time is not usable (see :func:`_event_time`), the
    call's own time is used: the write finished no earlier. A write with
    neither is left out. Paths are relative to the session's working
    directory when inside it, as :func:`_validation` records them.
    """
    cwd = _session_cwd(list(events))
    _, results = _call_outcomes(events)
    unapplied = _unapplied_patches(list(events))
    for index, event in enumerate(events):
        when = _event_time(events[results.get(index, index)]) or _event_time(event)
        if when is None:
            continue
        if _is_apply_patch(event):
            if index not in unapplied:
                for path in _patch_targets(event):
                    yield when, _normalise_path(path, cwd)
            continue
        if _is_write(event):
            yield when, _normalise_path(_path_from_event(event), cwd)
        if _is_shell_call(event):
            for path in _shell_writes(event, cwd):
                yield when, path


def _session_repo_path(path: str, cwd: str, root: str) -> str:
    """Return a path a session wrote relative to this checkout's root, or ""."""
    if _is_absolute(path):
        return _repo_path(path, root) if root else ""
    if root and _is_absolute(cwd):
        inside = _repo_path(posixpath.join(cwd, path), root)
        if inside:
            return inside
    return path


def _coverage_changes(
    report: ReviewReport, changed_files: Sequence[str] | None, root: str,
) -> tuple[list[str] | None, str | None]:
    """The changed paths to compare coverage for, and where they came from."""
    if changed_files is not None:
        return list(changed_files), "pr"
    written: set[str] = set()
    for _, events in report.assessed.values():
        cwd = _session_cwd(events)
        for path in _written_paths(events):
            relative = _session_repo_path(path, cwd, root)
            if relative:
                written.add(relative)
    if not written:
        return None, None
    return sorted(written), "sessions"


def _dirty_paths(root: str) -> set[str]:
    """Paths with changes in the working tree or index of the checkout at *root*."""
    out = _git_output(["status", "--porcelain=v1", "-z", "--untracked-files=all"], root)
    fields = (out or "").split("\0")
    paths: set[str] = set()
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4:
            continue
        paths.add(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            # A rename or copy is followed by the path it came from.
            index += 1
    return paths


def _repo_files(root: str) -> list[str] | None:
    """The tracked and unignored files of the checkout at *root*, or None outside one."""
    if not root:
        return None
    out = _git_output(["ls-files", "-z", "--cached", "--others", "--exclude-standard"], root)
    if out is None:
        return None
    return [path for path in out.split("\0") if path]


def _written_after(
    report: ReviewReport, coverage: CoverageReport, changed: Sequence[str], root: str,
) -> list[str]:
    """Changed code paths written after the coverage report was.

    A path counts when a linked session wrote it later, or when it has
    uncommitted changes in this checkout and a newer modification time. A
    committed file's time is not read: a checkout or an artifact download
    sets it.
    """
    code = [path for path in changed if is_code_path(path)]
    if not code or coverage.mtime is None:
        return []
    newer: set[str] = set()
    if root:
        for path in _dirty_paths(root).intersection(code):
            try:
                modified = os.stat(os.path.join(root, path)).st_mtime
            except (OSError, ValueError):
                continue
            if modified > coverage.mtime:
                newer.add(path)
    index = _SuffixIndex(code)
    for _, events in report.assessed.values():
        for when, path in _write_times(events):
            if when > coverage.mtime:
                newer.update(_pr_files_written([path], code, root, index))
    return sorted(newer)


def with_coverage(
    report: ReviewReport,
    coverage: CoverageReport | None,
    changed_files: Sequence[str] | None,
    *,
    cwd: str | Path = ".",
) -> ReviewReport:
    """Return *report* with the *coverage* report compared in its validation finding.

    The changed paths are the pull request's, *changed_files*, when known,
    else the files the linked sessions wrote. Report paths are matched
    against the checkout's files. See
    :func:`agent_trace.coverage_report.compare_coverage`.
    """
    if coverage is None:
        return report
    root = _checkout(cwd).root
    changed, changed_from = _coverage_changes(report, changed_files, root)
    newer = (
        _written_after(report, coverage, changed, root)
        if coverage.state == "read" and changed else []
    )
    per_file: dict[str, bool | None] = {}
    facts = compare_coverage(
        coverage, changed, changed_from=changed_from,
        relative=lambda path: _repo_path(path, root) if root else "", newer=newer,
        repo_files=_repo_files(root) if coverage.state == "read" else None,
        per_file=per_file,
    )

    def with_numeric_coverage(finding: Finding) -> Finding:
        entries = finding.facts.get("numeric")
        if not isinstance(entries, list) or len(entries) != len(finding.numeric_sources):
            return finding
        # Use the original comparison's results, where all changed paths were
        # available to resolve ambiguous report paths.
        index = _SuffixIndex(changed or ())
        annotated = []
        for entry, (path, when) in zip(entries, finding.numeric_sources):
            covered = None
            matches = _pr_files_written([path], changed or (), root, index)
            if (len(matches) == 1 and facts["state"] == "compared"
                    and coverage.mtime is not None and when <= coverage.mtime):
                covered = per_file.get(next(iter(matches)))
            annotated.append({**entry, "covered": covered})
        return replace(finding, facts={**finding.facts, "numeric": annotated})

    findings = tuple(
        apply_coverage(finding, facts) if finding.name == "validation" else with_numeric_coverage(finding)
        for finding in report.findings
    )
    return replace(report, findings=findings)


def report_reads_ci(report: ReviewReport) -> bool:
    """True when the report's validation finding holds CI read by --ci-checks."""
    return any(
        finding.name == "validation" and reads_ci(finding.facts) for finding in report.findings
    )


def add_artifact_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the artifact flags shared by ``review`` and ``pr-comment --review``."""
    parser.add_argument(
        "--evidence-packet", dest="evidence_packet", default="", metavar="FILE",
        help="evidence packet HTML from share; reported as local, uploaded, or not generated",
    )
    parser.add_argument(
        "--cognitive-debt", dest="cognitive_debt", default="", metavar="FILE",
        help="schema v1 JSON from cognitive-debt --format json; status unknown is unavailable",
    )
    parser.add_argument(
        "--cognitive-debt-mode", dest="cognitive_debt_mode", default="report",
        choices=("report", "check"),
        help="check fails unless the cognitive debt result is a pass (default: report)",
    )
    parser.add_argument(
        "--artifact-url", dest="artifact_url", default="", metavar="URL",
        help="https URL of the uploaded artifact; without it files are shown as not uploaded",
    )


def artifacts_from_args(args: argparse.Namespace) -> Artifacts | None:
    packet = getattr(args, "evidence_packet", "") or ""
    debt_path = getattr(args, "cognitive_debt", "") or ""
    mode = getattr(args, "cognitive_debt_mode", "report") or "report"
    url = (getattr(args, "artifact_url", "") or "").strip()
    if mode not in ("report", "check"):
        raise ReviewConfigError("cognitive debt mode must be report or check")
    if url and (not url.startswith("https://") or any(ch in url for ch in " \t\n<>()[]`")):
        raise ReviewConfigError("artifact URL must be a plain https URL")
    if not (packet or debt_path or url or mode == "check"):
        return None
    cognitive = read_cognitive_debt(debt_path) if debt_path else None
    return Artifacts(packet, cognitive, mode, url)


def disclosure_from_args(args: argparse.Namespace) -> DisclosureConfig:
    return load_disclosure(
        getattr(args, "config", None),
        mode=getattr(args, "disclosure", None),
        pr_body=getattr(args, "pr_body", "") or "",
    )


def threshold_from_args(args: argparse.Namespace) -> Threshold:
    return load_threshold(
        getattr(args, "config", None),
        fail_on=getattr(args, "fail_on", None),
        min_confidence=getattr(args, "min_confidence", None),
        findings=getattr(args, "findings", None),
    )


def _entire_report(
    rev_range: str,
    threshold: Threshold,
    *,
    branch: str,
    artifacts: Artifacts | None,
    external: ExternalEvidence | None,
    disclosure: DisclosureConfig | None = None,
    changed_files: Sequence[str] | None = None,
    prog: str = "review",
    fallback: str = "agent-trace sessions",
    on_report: ReportCallback | None = None,
    workspace_id: str = "",
    ci: CIResult | None = None,
    offline: bool = False,
) -> ReviewReport | None:
    """Review the Entire checkpoints the range links to. None if none was read.

    The sessions are read into a temporary store in *workspace_id*.
    *on_report* is called while the temporary store still holds the sessions.
    With *offline*, as in a dry run, GitHub is not asked about signatures.
    """
    with entire_store(rev_range, workspace_id=workspace_id) as (store, read):
        for note in read.notes():
            sys.stderr.write(f"{prog}: {note}\n")
        if not read.sessions:
            sys.stderr.write(f"{prog}: no Entire session was read; reviewing {fallback}\n")
            return None
        linked = [
            LinkedSession(session.meta.session_id, "entire_checkpoint") for session in read.sessions
        ]
        report = build_report(
            store, linked, threshold, branch=branch, artifacts=artifacts, external=external,
            disclosure=disclosure, changed_files=changed_files, ci=ci,
        )
        checkpoint_ids = [cid for session in read.sessions for cid in session.checkpoint_ids]
        report = replace(
            report, checkpoint_signatures=check_signatures(
                checkpoint_ids, rev_range, offline=offline, prog=prog,
            ),
        )
        if on_report is not None:
            on_report(report, store, {s.meta.session_id: s for s in read.sessions})
        return report


def evidence_args_error(
    *, use_entire: bool, rev_range: str, publish: bool = False, from_note: bool = False,
    ci_checks: bool = False, coverage: bool = False,
) -> str | None:
    """Return why the evidence flags of ``review`` or ``pr-comment --review`` conflict.

    ``--entire`` and ``--from-note`` combine: the note is read only when no
    Entire session is. A published note records the sessions, not CI or
    coverage.
    """
    if publish and from_note:
        return "--publish-note and --from-note cannot be combined"
    if publish and ci_checks:
        return "--publish-note and --ci-checks cannot be combined"
    if publish and coverage:
        return "--publish-note and --coverage cannot be combined"
    if use_entire and publish:
        return "--entire cannot be combined with --publish-note"
    if use_entire and not rev_range:
        return "--entire needs --commits RANGE"
    return None


def report_by_evidence_order(
    store: TraceStore,
    linked: Sequence[LinkedSession],
    threshold: Threshold,
    *,
    branch: str,
    artifacts: Artifacts | None,
    external: ExternalEvidence | None,
    disclosure: DisclosureConfig | None = None,
    use_entire: bool = False,
    from_note: bool = False,
    rev_range: str = "",
    prog: str = "review",
    changed_files: Sequence[str] | None = None,
    on_report: ReportCallback | None = None,
    strict_links: bool = False,
    ci: CIResult | None = None,
    offline: bool = False,
    unknown_trailers: Sequence[UnknownTrailerSession] = (),
) -> tuple[ReviewReport, str]:
    """Build the report from the first evidence that can be read.

    The order is: agent-trace sessions linked by name, branch or the pull
    request's changed files, then, with
    *use_entire*, the Entire checkpoints the range names, then, with
    *from_note*, the review note, which is read when no Entire session was.
    With *strict_links*, weakly linked sessions are refused first, so the
    Entire checkpoints or the review note can still be read in their place.
    *ci*, read by ``--ci-checks``, goes to the validation finding.
    Returns the report and its source:
    ``"entire"``, ``"note"`` or ``"sessions"``.

    *on_report* is called with the report, the store that holds its
    sessions, and each session read from Entire checkpoints, before a
    temporary Entire store is removed. With *offline*, as in a dry run, no
    request is sent.
    """
    if strict_links:
        kept, refused = strict_link_split(linked)
        report, source = report_by_evidence_order(
            store, kept, threshold, branch=branch, artifacts=artifacts, external=external,
            disclosure=disclosure, use_entire=use_entire, from_note=from_note,
            rev_range=rev_range, prog=prog, changed_files=changed_files,
            on_report=on_report, ci=ci, offline=offline, unknown_trailers=unknown_trailers,
        )
        return replace(report, strict_links=True, refused=refused), source
    if use_entire and any(item.link in _STRONG_LINKS for item in linked):
        # The range is still checked, so an unreadable one exits 2 either way.
        checkpoints_in_range(rev_range)
        sys.stderr.write(
            f"{prog}: an agent-trace session is linked, so Entire checkpoints are not read\n"
        )
    elif use_entire:
        report = _entire_report(
            rev_range, threshold, branch=branch, artifacts=artifacts, external=external,
            disclosure=disclosure, changed_files=changed_files, prog=prog,
            # report_with_note reads linked sessions before the note.
            fallback="the review note" if from_note and not linked else "agent-trace sessions",
            on_report=on_report, workspace_id=store.workspace_id, ci=ci, offline=offline,
        )
        if report is not None:
            return _with_unknown_trailers(report, unknown_trailers), "entire"
    if from_note:
        from .review_note import report_with_note

        report = report_with_note(
            store, linked, threshold, branch=branch, artifacts=artifacts, external=external,
            disclosure=disclosure, changed_files=changed_files, ci=ci,
        )
        report = _with_unknown_trailers(report, unknown_trailers)
        source = "note"
    else:
        report = build_report(
            store, linked, threshold, branch=branch, artifacts=artifacts, external=external,
            disclosure=disclosure, changed_files=changed_files, ci=ci,
            unknown_trailers=unknown_trailers,
        )
        source = "sessions"
    if on_report is not None:
        on_report(report, store, {})
    return report, source


def cmd_review(args: argparse.Namespace) -> int:
    """CLI handler for ``agent-strace review``."""
    from .code_match import with_code_state

    try:
        threshold = threshold_from_args(args)
        disclosure = disclosure_from_args(args)
        artifacts = artifacts_from_args(args)
        external = external_from_args(args)
    except (ReviewConfigError, ExternalEvidenceError) as exc:
        sys.stderr.write(f"review: {exc}\n")
        return 2

    publish = bool(getattr(args, "publish_note", False))
    from_note = bool(getattr(args, "from_note", False))
    use_entire = bool(getattr(args, "entire", False))
    rev_range = getattr(args, "commits", "") or ""
    ci_checks = bool(getattr(args, "ci_checks", False))
    error = evidence_args_error(
        use_entire=use_entire, rev_range=rev_range, publish=publish, from_note=from_note,
        ci_checks=ci_checks, coverage=bool(getattr(args, "coverage", "")),
    )
    approvals = bool(getattr(args, "approvals", False))
    if not error and approvals and not getattr(args, "change_record", ""):
        error = "--approvals needs --change-record FILE"
    if error:
        sys.stderr.write(f"review: {error}\n")
        return 2

    # --entire reads the store only to find a linked session; it never writes it.
    store = TraceStore(args.trace_dir, read_only=use_entire)
    branch = getattr(args, "branch", "") or ""
    # The head branch of the pull request a merge queue job tests, once read.
    queue_head_branch = ""
    if not branch:
        found = current_branch()
        branch = resolve_merge_queue_branch(found, prog="review")
        queue = merge_queue_branch(found)
        queue_head_branch = branch if queue and branch != queue else ""
    junit = getattr(args, "junit", "") or ""
    change_record = getattr(args, "change_record", "") or ""
    sessions: list[dict[str, Any]] = []
    on_report = None
    if change_record:
        from .review_gate import session_entries

        def on_report(
            report: ReviewReport, source: TraceStore, entire: Mapping[str, ImportedSession],
        ) -> None:
            sessions[:] = session_entries(report, source, entire)

    try:
        changed = pr_changed_files(external.commits if external else "")
        unknown_list: list[UnknownTrailerSession] = []
        linked = link_sessions(
            store,
            getattr(args, "session_id", None) or (),
            branch=branch,
            changed_files=changed,
            commits=rev_range,
            cwd=".",
            unknown_trailers=unknown_list,
        )
        report, _ = report_by_evidence_order(
            store, linked, threshold, branch=branch, artifacts=artifacts, external=external,
            disclosure=disclosure, use_entire=use_entire, from_note=from_note,
            rev_range=rev_range, changed_files=changed, on_report=on_report,
            strict_links=bool(getattr(args, "strict_links", False)),
            ci=read_ci(rev_range=rev_range, prog="review") if ci_checks else None,
            unknown_trailers=unknown_list,
        )
        report = with_code_state(
            report, rev_range=rev_range, trace_dir=args.trace_dir, published=publish,
        )
        report = with_coverage(report, coverage_from_args(args, prog="review"), changed)
        if publish:
            from .review_note import PUSH_HINT, publish_note

            head, size = publish_note(
                store, report, commits_range=external.commits if external else ""
            )
            sys.stderr.write(
                f"review: published the review note for {head[:12]} ({size} bytes). "
                f"Push it with: {PUSH_HINT}\n"
            )
    except (NonObjectEventDataError, UnusableTimestampError):
        raise
    except (PRCommentError, OSError, ValueError) as exc:
        sys.stderr.write(f"review: {exc}\n")
        return 2

    if junit or change_record:
        from .review_gate import GateOutputError, change_context, write_gate_outputs

        change = change_context(queue_head_branch=queue_head_branch) if change_record else None
        try:
            write_gate_outputs(
                report, junit=junit, change_record=change_record, sessions=sessions,
                change=change,
                approvals=approvals,
            )
        except GateOutputError as exc:
            sys.stderr.write(f"review: {exc}\n")
            return 2

    output = getattr(args, "format", "text")
    if output == "json":
        sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
    elif output == "markdown":
        sys.stdout.write(render_markdown(report, heading="## agent-trace reviewability"))
    else:
        format_text(report, sys.stdout)
    if getattr(args, "pr_artifact", False):
        from .pr_artifact import publish_review

        # After the output, so the review prints in full whatever happens.
        # One line on stderr says what happened; the exit code stays the
        # review's, so an unpublished report never changes the result.
        sys.stdout.flush()
        publish_review(report, store=store, branch=branch)
    return report.exit_code


__all__ = [
    "Artifacts",
    "CONFIDENCES",
    "CognitiveDebtEvidence",
    "EVIDENCE_STATES",
    "FINDINGS",
    "STATUSES",
    "Finding",
    "LinkedSession",
    "ReviewConfigError",
    "ReviewReport",
    "Threshold",
    "add_artifact_arguments",
    "add_ci_arguments",
    "add_coverage_arguments",
    "add_link_arguments",
    "add_threshold_arguments",
    "artifacts_from_args",
    "build_report",
    "classify_validation",
    "cmd_review",
    "coverage_from_args",
    "disclosure_from_args",
    "evidence_args_error",
    "external_agents",
    "link_by_changed_files",
    "link_sessions",
    "load_disclosure",
    "load_threshold",
    "pr_changed_files",
    "read_cognitive_debt",
    "render_markdown",
    "report_by_evidence_order",
    "report_reads_ci",
    "review_session_findings",
    "runner_summaries",
    "strict_link_split",
    "threshold_from_args",
    "with_coverage",
]
