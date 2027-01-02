"""Write a session as a task that someone else can run again.

``agent-strace export SESSION --format task --commits RANGE`` writes one JSON
line in the layout that public task sets such as SWE-smith share: a repository,
a base commit, a problem statement, the reference ``patch`` and ``test_patch``,
the ``FAIL_TO_PASS`` tests that the change makes pass and the ``PASS_TO_PASS``
tests that must keep passing.

The reference patch is what git gives for the range, not a diff rebuilt from
recorded edits, which would miss what a shell command changed. The tests are the
ones the session ran before its first edit and again at the end, as ``review``
compares them. Nothing is guessed: a session that lacks a part is refused.

The line holds the answer. :func:`split_row` puts the fields a replayed agent
may see and the ones only a grader may see in two rows with one ``instance_id``.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cognitive_debt import _git, _repository, _resolve_checkout
from .compliance import _iso
from .coverage_report import is_test_path
from .external_evidence import ExternalEvidenceError, validate_range
from .models import EventType, SessionMeta, TraceEvent
from .outcomes import JUDGED, OutcomeCollector
from .pairing import event_model
from .review_note import _run_git, resolve_commit
from .sensitive_paths import is_sensitive_path
from .store import TraceStore

SCHEMA_VERSION = "agent-strace-task/0"
OUTCOME_DAYS = 14
# What only the grader may read. The rest is safe to show the agent.
GRADING_FIELDS = ("patch", "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS", "outcome")
_SHARED_FIELDS = ("schema_version", "instance_id")

_INSTRUCTION_KINDS = frozenset({"instructions", "rules", "import"})
_COMMIT_ID = re.compile(r"[0-9a-fA-F]{4,64}")
_FILE_HEADER = re.compile(rb"^diff --git ", re.MULTILINE)
# Read with plumbing, and with the settings that would change the text pinned,
# so the same range gives the same patch everywhere. Without the first one, git
# runs the program that the clone's config names.
_DIFF = (
    "-c", "core.fsmonitor=false", "-c", "core.quotePath=true", "-c", "diff.suppressBlankEmpty=false",
    "--no-replace-objects", "diff-tree", "-r", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv",
    "--no-relative", "--submodule=short",
)
_PATCH = (
    "-p", "--binary", "--full-index", "-U3", "--inter-hunk-context=0", "--diff-algorithm=myers",
    "--indent-heuristic", "--src-prefix=a/", "--dst-prefix=b/",
)


class TaskExportError(ValueError):
    """The session cannot be written as a task. The message says why."""


@dataclass(frozen=True)
class _Diff:
    patch: str
    test_patch: str
    files: int
    test_files: int
    sensitive: tuple[str, ...]


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------

def _git_bytes(args: Sequence[str], cwd: str) -> bytes:
    result = _run_git(args, cwd=cwd)
    if result is None or result.returncode != 0:
        raise TaskExportError("git could not read the --commits range")
    return result.stdout


def _range_ends(commits: str, cwd: str) -> tuple[str, str]:
    """Return the commit the range starts from and its last commit.

    Like a pull request, the range starts where its branch left the other side,
    so work that reached that side later is not in the patch.
    """
    try:
        text = validate_range(commits)
    except ExternalEvidenceError as exc:
        raise TaskExportError(str(exc)) from None
    first, dots, last = text.partition("..")
    if not dots:
        raise TaskExportError("--commits needs both ends of the range, such as origin/main..HEAD")
    last = last.removeprefix(".")
    ends = [resolve_commit(rev or "HEAD", cwd=cwd) for rev in (first, last)]
    if not all(ends):
        raise TaskExportError("the --commits range has an end that is not a commit in this clone")
    start = _git_bytes(("--no-replace-objects", "merge-base", *ends), cwd).decode("ascii", "replace").strip()
    return start, ends[1]


def _is_based_on(base: str, end: str, cwd: str) -> bool:
    """Return whether *base* is *end* or one of its ancestors. False when the two share no history."""
    result = _run_git(("--no-replace-objects", "merge-base", "--is-ancestor", base, end), cwd=cwd)
    if result is None or result.returncode not in (0, 1):
        raise TaskExportError("git could not read the --commits range")
    if result.returncode == 1 and _git_bytes(("rev-parse", "--is-shallow-repository"), cwd).strip() == b"true":
        raise TaskExportError(
            f"the clone is shallow, so git cannot tell whether {end[:12]} is based on {base[:12]}, "
            "the commit the session started on; run git fetch --unshallow first"
        )
    return result.returncode == 0


def _range_diff(start: str, end: str, cwd: str) -> _Diff:
    """Return git's diff of the range, with the test files apart from the rest."""
    listed = _git_bytes((*_DIFF, "--raw", "-z", start, end), cwd).split(b"\0")
    sections = []
    sensitive = []
    for entry, raw in zip(listed[::2], listed[1::2]):
        path = raw.decode("utf-8", "replace")
        if is_sensitive_path(path):
            sensitive.append(path)
        test = is_test_path(path)
        # git writes a change of type, such as a file that became a link, as two sections.
        sections.extend([test] * (2 if entry.endswith(b" T") else 1))
    if not sections:
        raise TaskExportError("the --commits range changes no file")
    text = _git_bytes((*_DIFF, *_PATCH, start, end), cwd)
    # A line of a file always has a " ", "+" or "-" before it, so only git starts a line this way.
    starts = [match.start() for match in _FILE_HEADER.finditer(text)]
    if len(starts) != len(sections):
        raise TaskExportError("git's diff of the --commits range cannot be split into files")
    parts: dict[bool, list[bytes]] = {False: [], True: []}
    for test, begin, stop in zip(sections, starts, [*starts[1:], len(text)]):
        parts[test].append(text[begin:stop])
    try:
        patch, test_patch = (b"".join(parts[test]).decode("utf-8") for test in (False, True))
    except UnicodeDecodeError:
        raise TaskExportError(
            "the --commits range changes a text file that is not UTF-8, which JSON cannot hold"
        ) from None
    return _Diff(patch, test_patch, len(parts[False]), len(parts[True]), tuple(sensitive))


# ---------------------------------------------------------------------------
# The session
# ---------------------------------------------------------------------------

def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _tests(findings: Sequence[Any], session_id: str) -> tuple[list[str], list[str], list[str]]:
    """Return the fixed and the still passing tests, and the runners that ran them."""
    facts = [
        fact for finding in findings if finding.name == "validation"
        for fact in finding.facts.get("transitions") or () if fact["session_id"] == session_id
    ]
    if not facts:
        raise TaskExportError("the session recorded no pytest, go test, jest or vitest run")
    for fact in facts:
        if fact["state"] == "no_baseline":
            raise TaskExportError(
                f"no_baseline: no named {fact['label']} results were recorded before the first edit, "
                "so the tests that the change fixed are unknown"
            )
        if fact["state"] != "compared":
            raise TaskExportError(
                f"{fact['state']}: no named {fact['label']} results were recorded after the first run"
            )
    fixed = sorted({name for fact in facts for name in fact["fixed"]})
    if not fixed:
        raise TaskExportError("no recorded test went from failing to passing, so nothing can grade the task")
    passing = sorted({name for fact in facts for name in fact["still_passing"]} - set(fixed))
    return fixed, passing, sorted({fact["label"] for fact in facts})


def _prompt(events: Sequence[TraceEvent]) -> str:
    for event in events:
        if event.event_type == EventType.USER_PROMPT:
            prompt = event.data.get("prompt")
            if isinstance(prompt, (Mapping, list)) and prompt:
                # Some imports keep a prompt's content blocks.
                return json.dumps(prompt, ensure_ascii=False, default=str)
            if isinstance(prompt, str) and prompt.strip():
                return prompt
    return ""


def _environment(events: Sequence[TraceEvent], meta: SessionMeta, runners: list[str]) -> dict[str, Any]:
    """Return the setup of the session. Runner labels only: a command can hold paths and secrets."""
    attribution = meta.attribution if isinstance(meta.attribution, Mapping) else {}
    inventory: Mapping[str, Any] = {}
    for event in events:
        found = event.data.get("config_inventory") if event.event_type == EventType.SESSION_START else None
        if isinstance(found, Mapping):
            inventory = found
            break
    files = inventory.get("files")
    instructions = [
        {key: item[key] for key in ("kind", "scope", "path", "digest") if _text(item.get(key))}
        for item in (files if isinstance(files, list) else ())
        if isinstance(item, Mapping) and item.get("kind") in _INSTRUCTION_KINDS and _text(item.get("digest"))
    ]
    agent = _text(inventory.get("agent")) or _text(attribution.get("agent_provider")) or _text(meta.agent_name)
    version = _text(inventory.get("agent_version"))
    if version in ("", "unknown"):
        version = _text(attribution.get("agent_version"))
    return {
        "runners": runners,
        "agent": agent or None,
        "agent_version": version or None,
        "models": list(dict.fromkeys(filter(None, (event_model(event.data) for event in events)))),
        "instructions": instructions,
    }


def _outcome(session_id: str, meta: SessionMeta, events: Sequence[TraceEvent]) -> dict[str, Any] | None:
    """Return what became of the session's lines after merge, or None when that is not known yet."""
    checkout = _resolve_checkout(meta)
    collector = OutcomeCollector(OUTCOME_DAYS)
    collector.add(session_id, checkout, _git(checkout.cwd, "rev-parse", "--show-toplevel"), events)
    found = collector.report().sessions[0]
    return {"state": found.outcome, "days": OUTCOME_DAYS} if found.outcome in JUDGED else None


def session_to_task(
    store: TraceStore,
    session_id: str,
    events: Sequence[TraceEvent],
    meta: SessionMeta,
    commits: str,
    *,
    include_prompt: bool = False,
    cwd: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Return the session as one task row, and a line that says what is in it.

    git reads the clone in *cwd*, by default the current directory. Raises
    :class:`TaskExportError` when a part of the task is not known.
    """
    from .reviewability import review_session_findings

    cwd = cwd or os.getcwd()
    fixed, passing, runners = _tests(review_session_findings(store, session_id), session_id)
    recorded = _text(meta.attribution.get("git_commit")) if isinstance(meta.attribution, Mapping) else ""
    if not _COMMIT_ID.fullmatch(recorded):
        raise TaskExportError("the session did not record the commit it started on")
    base = resolve_commit(recorded, cwd=cwd)
    if not base:
        raise TaskExportError(f"the commit the session started on, {recorded}, is not in this clone")
    start, end = _range_ends(commits, cwd)
    if start != base:
        # The commits between the two would be in neither base_commit nor the patch.
        after = _is_based_on(base, end, cwd)
        raise TaskExportError(
            f"the --commits range does not start at {base[:12]}, the commit the session started on; "
            + (f"use --commits {base[:12]}..{end[:12]}" if after else "its last commit is not based on that one")
        )
    diff = _range_diff(start, end, cwd)
    prompt = _prompt(events) if include_prompt else ""
    row: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "instance_id": session_id,
        "repo": _repository(meta, cwd),
        "base_commit": base,
        "created_at": _iso(meta.started_at),
        "problem_statement": prompt,
    }
    if not prompt:
        row["problem_statement_reason"] = (
            "no prompt was recorded" if include_prompt else "left out, since a prompt can hold private text"
        )
    row.update({
        "environment": _environment(events, meta, runners),
        "patch": diff.patch,
        "test_patch": diff.test_patch,
        "FAIL_TO_PASS": fixed,
        "PASS_TO_PASS": passing,
        "outcome": _outcome(session_id, meta, events),
    })
    summary = (
        f"  Base {base[:12]}, {diff.files} changed and {diff.test_files} test files, "
        f"{len(fixed)} tests to fix, {len(passing)} to keep passing"
    )
    if diff.sensitive:
        # As JSON, so a name cannot write control characters to the terminal.
        summary += "\n  Files that can hold secrets, not redacted: " + ", ".join(map(json.dumps, diff.sensitive))
    if not prompt:
        summary += "\n  Without a problem statement: " + (
            "no prompt was recorded" if include_prompt else "pass --include-prompt to add the first prompt"
        )
    return row, summary + "\n"


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def split_row(row: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the part of *row* that is safe to show the agent, and the grader's part."""
    task = {key: value for key, value in row.items() if key not in GRADING_FIELDS}
    grading = {key: row[key] for key in (*_SHARED_FIELDS, *GRADING_FIELDS)}
    return task, grading


def task_line(row: Mapping[str, Any]) -> str:
    # ASCII only, so text that UTF-8 cannot encode, such as half of a surrogate pair, stays as recorded.
    return json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n"


def grading_path_for(output_path: str) -> str:
    """Return the path of the grading file: next to --output."""
    return str(Path(output_path).with_suffix(".grading.jsonl"))


__all__ = [
    "GRADING_FIELDS",
    "OUTCOME_DAYS",
    "SCHEMA_VERSION",
    "TaskExportError",
    "grading_path_for",
    "session_to_task",
    "split_row",
    "task_line",
]
