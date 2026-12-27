"""Review evidence in a git note, so CI can review without committed traces.

``review --publish-note`` writes the findings for the linked sessions to
``refs/notes/agent-strace`` on HEAD. ``review --from-note`` and
``pr-comment --review --from-note`` read that note in CI when the trace
directory has no session. ``verify --note`` compares a note with the local
sessions it names. See ADR-0017 and docs/review.md.

A note is untrusted input: it can come from a fork. It is size-capped before
it is parsed, must be strict JSON with no non-finite number or duplicate key,
and every field is type-checked. Any problem makes the whole note
unsupported, and an unsupported note is never used. Its findings were
reported by the author's machine. CI does not derive them and the note is
not signed, so the report says so wherever it shows them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Sequence, TextIO

from . import __version__
from .audit import verify_chain_lines
from .ci_crosscheck import CIResult, apply_crosscheck
from .disclosure_check import DisclosureConfig, assess_disclosure
from .external_evidence import ExternalEvidence
from .inert import inert
from .pr_comment import _safe_code_text, _safe_text, pull_request_head_sha
from .reviewability import (
    CONFIDENCES,
    FINDINGS,
    LINK_LABELS,
    STATUSES,
    Artifacts,
    Finding,
    LinkedSession,
    ReviewReport,
    Threshold,
    _scope_paths,
    _with_external,
    _with_dependencies,
    _with_tickets,
    build_report,
)
from .store import TraceStore, validate_stored_id

NOTES_REF = "refs/notes/agent-strace"
SCHEMA = "agent-strace.review-note"
SCHEMA_VERSION = 1

MAX_NOTE_BYTES = 64 * 1024
MAX_NOTE_OBJECTS = 8
MAX_SESSIONS = 50
MAX_COMMITS = 500
MAX_PATHS = 50
MAX_SCAN_NOTES = 2000
MAX_SCAN_BYTES = 16 * 1024 * 1024
MAX_EVENT_COUNT = 10**12
MAX_TIME = 253402300799  # 9999-12-31T23:59:59Z

_LIMITS = {
    "tool": 64,
    "branch": 255,
    "session_id": 255,
    "source": 200,
    "detail": 2000,
    "path": 512,
}
NOTE_LINKS = ("explicit", "branch")
# How the tested code compares with the code under review. See code_match.py.
CODE_RESULTS = ("exact", "surroundings_changed", "changed", "unknown")
CHAIN_STATES = ("empty", "legacy", "partial", "unanchored", "broken", "missing")
MATCH_LINKS = {
    "head": "note",
    "rewritten": "note_rewritten",
    "commit": "note_commit",
    "patch_id": "note_patch_id",
}
TRUST_TEXT = (
    "Reported by the author's machine, not derived in CI. "
    "Unsigned; CI could not re-check it against a trace."
)
NOTE_LEAD = (
    "No agent-trace session is in the trace directory, so the findings below "
    "come from the review note the author published."
)
PUSH_HINT = f"git push origin {NOTES_REF}"

_OID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_JSON_WS_RE = re.compile(r"[ \t\n\r]*")
_GIT_TIMEOUT = 30
_PATCH_ID_TIMEOUT = 120

# Pin every option and config key that changes the diff patch-id hashes, so
# the author's machine and CI compute the same ID for the same change.
_PATCH_ID_CONFIG = (
    "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicPrefix=false",
    "-c", "diff.relative=false",
    "-c", "diff.srcPrefix=a/",
    "-c", "diff.dstPrefix=b/",
    "-c", "log.showSignature=false",
    # A root or shallow-boundary commit gets no diff and so no patch ID,
    # instead of a diff of the whole tree.
    "-c", "log.showRoot=false",
    "-c", "core.quotePath=true",
)
_PATCH_ID_LOG = (
    "log", "--no-walk=unsorted", "-p", "--no-merges", "--no-color",
    "--no-ext-diff", "--no-textconv", "--no-renames", "--diff-algorithm=myers",
    "-U3", "--inter-hunk-context=0", "--indent-heuristic", "--submodule=short",
    # A binary change is hashed by its object IDs, so they must not be abbreviated.
    "--full-index", "--no-notes", "--format=commit %H",
)


class ReviewNoteError(ValueError):
    """A review note could not be published or read."""


class UnsupportedNote(ValueError):
    """The data is not a supported review note."""


class _BadValue(ValueError):
    pass


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------

def _git_env(read_only: bool) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if read_only:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _run_git(
    args: Sequence[str],
    *,
    cwd: str | None = None,
    stdin: bytes | None = None,
    read_only: bool = True,
) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            input=stdin,
            capture_output=True,
            env=_git_env(read_only),
            timeout=_GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_text(args: Sequence[str], *, cwd: str | None = None) -> str | None:
    result = _run_git(args, cwd=cwd)
    if result is None or result.returncode != 0:
        return None
    try:
        return result.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _git_error(result: subprocess.CompletedProcess | None) -> str:
    if result is None:
        return "git could not be run"
    text = result.stderr.decode("utf-8", "replace").strip().splitlines()
    return inert(text[-1]) if text else f"git exited {result.returncode}"


def resolve_commit(rev: str, *, cwd: str | None = None) -> str:
    """Return the full commit ID for *rev*, or "" when it is not a commit.

    Replacement objects are ignored: one that is a tag would give another commit.
    """
    if not rev or rev.startswith("-"):
        return ""
    out = _git_text(["--no-replace-objects", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], cwd=cwd)
    sha = (out or "").strip()
    return sha if _OID_RE.fullmatch(sha) else ""


def _range_commits(commits_range: str, *, cwd: str | None = None) -> list[str] | None:
    """Return the non-merge commits in *commits_range*, newest first.

    *commits_range* must already be checked by ``validate_range``.
    """
    out = _git_text(
        ["rev-list", "--no-merges", f"--max-count={MAX_COMMITS + 1}", commits_range, "--"],
        cwd=cwd,
    )
    if out is None:
        return None
    shas = [line.strip() for line in out.splitlines() if line.strip()]
    return shas if all(_OID_RE.fullmatch(sha) for sha in shas) else None


def _unique(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def patch_ids(commits: Sequence[str], *, cwd: str | None = None) -> dict[str, str] | None:
    """Return ``{commit: stable patch ID}`` for the commits that have one.

    Merge, root, and shallow-boundary commits and commits with an empty diff
    have none. Returns None when git fails or times out.
    """
    commits = [sha for sha in commits if _OID_RE.fullmatch(sha)]
    # A commit missing from a shallow clone would fail the whole log.
    present = _object_types(commits, cwd=cwd)
    commits = [sha for sha in commits if present.get(sha) == "commit"]
    if not commits:
        return {}
    env = _git_env(True)
    log_cmd = ["git", *_PATCH_ID_CONFIG, *_PATCH_ID_LOG, *commits, "--"]
    try:
        log = subprocess.Popen(
            log_cmd, cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        pid = subprocess.Popen(
            ["git", "patch-id", "--stable"], cwd=cwd, env=env,
            stdin=log.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except OSError:
        log.kill()
        log.wait()
        return None
    if log.stdout is not None:
        log.stdout.close()
    try:
        out, _ = pid.communicate(timeout=_PATCH_ID_TIMEOUT)
        log_status = log.wait(timeout=_GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        for proc in (log, pid):
            proc.kill()
            proc.wait()
        return None
    if log_status != 0 or pid.returncode != 0:
        return None
    wanted = set(commits)
    result: dict[str, str] = {}
    for line in out.decode("ascii", "replace").splitlines():
        parts = line.split()
        if (
            len(parts) == 2
            and _OID_RE.fullmatch(parts[0])
            and parts[1] in wanted
        ):
            result[parts[1]] = parts[0]
    return result


def _list_notes(*, cwd: str | None = None) -> dict[str, str] | None:
    """Return ``{annotated object: note blob}`` for every note in NOTES_REF."""
    out = _git_text(["notes", f"--ref={NOTES_REF}", "list"], cwd=cwd)
    if out is None:
        return None
    notes: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and _OID_RE.fullmatch(parts[0]) and _OID_RE.fullmatch(parts[1]):
            notes[parts[1]] = parts[0]
    return notes


def _batch_check(oids: Sequence[str], *, cwd: str | None = None) -> dict[str, tuple[str, int]]:
    """Return ``{oid: (type, size)}`` for the objects in *oids* that exist."""
    if not oids:
        return {}
    result = _run_git(
        ["cat-file", "--batch-check"], cwd=cwd, stdin="".join(f"{oid}\n" for oid in oids).encode()
    )
    if result is None or result.returncode != 0:
        return {}
    found: dict[str, tuple[str, int]] = {}
    for line in result.stdout.decode("ascii", "replace").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[2].isdigit():
            found[parts[0]] = (parts[1], int(parts[2]))
    return found


def _object_types(oids: Sequence[str], *, cwd: str | None = None) -> dict[str, str]:
    return {oid: kind for oid, (kind, _) in _batch_check(oids, cwd=cwd).items()}


def _blob_sizes(blobs: Sequence[str], *, cwd: str | None = None) -> dict[str, int]:
    """Return the size of each object in *blobs* that is a blob."""
    return {
        oid: size for oid, (kind, size) in _batch_check(blobs, cwd=cwd).items() if kind == "blob"
    }


def _read_blobs(blobs: Sequence[str], *, cwd: str | None = None) -> dict[str, bytes]:
    """Read blobs that were already size-checked with ``_blob_sizes``."""
    if not blobs:
        return {}
    result = _run_git(
        ["cat-file", "--batch"], cwd=cwd, stdin="".join(f"{b}\n" for b in blobs).encode()
    )
    if result is None or result.returncode != 0:
        return {}
    data = result.stdout
    out: dict[str, bytes] = {}
    pos = 0
    while pos < len(data):
        end = data.find(b"\n", pos)
        if end < 0:
            break
        parts = data[pos:end].split()
        pos = end + 1
        if len(parts) != 3 or not parts[2].isdigit():
            continue
        size = int(parts[2])
        if pos + size > len(data):
            break
        out[parts[0].decode("ascii", "replace")] = data[pos:pos + size]
        pos += size + 1
    return out


def read_note_blob(blob: str, *, cwd: str | None = None) -> dict[str, Any]:
    """Read and parse one note blob. Raises UnsupportedNote."""
    size = _blob_sizes([blob], cwd=cwd).get(blob)
    if size is None:
        raise UnsupportedNote("the note could not be read")
    if size > MAX_NOTE_BYTES:
        raise UnsupportedNote(f"the note is {size} bytes, over the {MAX_NOTE_BYTES} byte limit")
    data = _read_blobs([blob], cwd=cwd).get(blob)
    if data is None:
        raise UnsupportedNote("the note could not be read")
    return parse_note(data)


# ---------------------------------------------------------------------------
# Note format
# ---------------------------------------------------------------------------

def encode_note(note: dict[str, Any]) -> bytes:
    """Encode a note as one ASCII JSON line."""
    return (
        json.dumps(note, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n"
    ).encode("ascii")


def _reject_constant(name: str) -> Any:
    raise _BadValue(f"the note holds {name}, which is not a finite number")


def _parse_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise _BadValue("the note holds a number that is not finite")
    return value


def _parse_int(text: str) -> int:
    if len(text.lstrip("-")) > 20:
        raise _BadValue("the note holds an integer that is too long")
    return int(text)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _BadValue("the note repeats a key")
        obj[key] = value
    return obj


_DECODER = json.JSONDecoder(
    parse_constant=_reject_constant,
    parse_float=_parse_float,
    parse_int=_parse_int,
    object_pairs_hook=_unique_object,
)


def parse_note(data: bytes) -> dict[str, Any]:
    """Parse and validate note data. Raises UnsupportedNote.

    ``git notes`` can join two notes into one (``notes.rewriteMode
    concatenate``, ``git notes merge -s cat_sort_uniq``), so the data may
    hold up to MAX_NOTE_OBJECTS JSON objects. Every one must be valid, and
    the newest ``published_at`` is returned.
    """
    if len(data) > MAX_NOTE_BYTES:
        raise UnsupportedNote(
            f"the note is {len(data)} bytes, over the {MAX_NOTE_BYTES} byte limit"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise UnsupportedNote("the note is not UTF-8") from None
    notes: list[dict[str, Any]] = []
    pos = 0
    while True:
        pos = _JSON_WS_RE.match(text, pos).end()  # type: ignore[union-attr]
        if pos >= len(text):
            break
        if len(notes) >= MAX_NOTE_OBJECTS:
            raise UnsupportedNote(f"the note holds more than {MAX_NOTE_OBJECTS} JSON objects")
        try:
            value, pos = _DECODER.raw_decode(text, pos)
        except RecursionError:
            raise UnsupportedNote("the note is nested too deeply") from None
        except _BadValue as exc:
            raise UnsupportedNote(str(exc)) from None
        except ValueError:
            raise UnsupportedNote("the note is not valid JSON") from None
        notes.append(validate_note(value))
    if not notes:
        raise UnsupportedNote("the note is empty")
    return max(notes, key=lambda note: note["published_at"])


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _text(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value or len(value) > limit or not value.isprintable():
        raise UnsupportedNote(f"{name} is not printable text of at most {limit} characters")
    return value


def _oid(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _OID_RE.fullmatch(value):
        raise UnsupportedNote(f"{name} is not a lowercase hex object ID")
    return value


def _object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise UnsupportedNote(f"{name} is not an object")
    return value


def _list(value: Any, name: str, low: int, high: int) -> list[Any]:
    if not isinstance(value, list) or not low <= len(value) <= high:
        raise UnsupportedNote(f"{name} is not a list of {low} to {high} items")
    return value


def validate_note(value: Any) -> dict[str, Any]:
    """Return a checked copy of one decoded note. Unknown keys are ignored."""
    note = _object(value, "the note")
    if note.get("schema") != SCHEMA:
        raise UnsupportedNote("it is not an agent-strace review note")
    version = note.get("schema_version")
    if not _is_int(version) or version < 1:
        raise UnsupportedNote("schema_version is not a positive integer")
    if version > SCHEMA_VERSION:
        raise UnsupportedNote(
            f"the note uses schema version {version}, newer than this agent-strace "
            f"supports ({SCHEMA_VERSION})"
        )
    tool = _object(note.get("tool"), "tool")
    published = note.get("published_at")
    if not _is_int(published) or not 0 <= published <= MAX_TIME:
        raise UnsupportedNote("published_at is not a Unix time in seconds")
    head = _oid(note.get("head"), "head")
    patch_id = note.get("head_patch_id")
    if patch_id is not None:
        _oid(patch_id, "head_patch_id")
    branch = note.get("branch")
    if branch is not None:
        _text(branch, "branch", _LIMITS["branch"])
    commits = [_oid(sha, "a commit") for sha in _list(note.get("commits"), "commits", 1, MAX_COMMITS)]
    if commits[0] != head or len(set(commits)) != len(commits):
        raise UnsupportedNote("commits must start with head and list each commit once")
    return {
        "schema": SCHEMA,
        "schema_version": version,
        "tool": {
            "name": _text(tool.get("name"), "tool.name", _LIMITS["tool"]),
            "version": _text(tool.get("version"), "tool.version", _LIMITS["tool"]),
        },
        "published_at": published,
        "head": head,
        "head_patch_id": patch_id,
        "branch": branch,
        "commits": commits,
        "sessions": _validate_sessions(note.get("sessions")),
        "findings": _validate_findings(note.get("findings")),
        "code_state": _validate_code_state(note.get("code_state")),
    }


def _validate_code_state(value: Any) -> dict[str, Any] | None:
    """Return the checked answer on the tested code. Older notes have none."""
    if value is None:
        return None
    value = _object(value, "code_state")
    if value.get("result") not in CODE_RESULTS:
        raise UnsupportedNote(f"the code_state result is not one of {', '.join(CODE_RESULTS)}")
    changed = [
        _text(path, "a changed path", _LIMITS["path"])
        for path in _list(value.get("changed", []), "code_state changed", 0, MAX_PATHS)
    ]
    count = value.get("changed_count", len(changed))
    if not _is_int(count) or not len(changed) <= count <= MAX_EVENT_COUNT:
        raise UnsupportedNote("the code_state changed_count is not a count")
    missing = value.get("not_in_commit", 0)
    if not _is_int(missing) or not 0 <= missing <= MAX_EVENT_COUNT:
        raise UnsupportedNote("the code_state not_in_commit is not a count")
    return {"result": value["result"], "changed": changed, "changed_count": count, "not_in_commit": missing}


def _validate_sessions(value: Any) -> list[dict[str, Any]]:
    sessions = []
    for item in _list(value, "sessions", 1, MAX_SESSIONS):
        item = _object(item, "a session")
        session_id = _text(item.get("session_id"), "session_id", _LIMITS["session_id"])
        try:
            validate_stored_id(session_id, "session ID")
        except ValueError:
            raise UnsupportedNote("a session ID is not a safe session directory name") from None
        link = item.get("link")
        if link not in NOTE_LINKS:
            raise UnsupportedNote("a session link is not explicit or branch")
        count = item.get("event_count")
        if not _is_int(count) or not 0 <= count <= MAX_EVENT_COUNT:
            raise UnsupportedNote("event_count is not a count")
        digest = item.get("events_sha256")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise UnsupportedNote("events_sha256 is not a lowercase SHA-256")
        chain = item.get("chain")
        if chain not in CHAIN_STATES:
            raise UnsupportedNote("chain is not a hash-chain state")
        sessions.append({
            "session_id": session_id,
            "link": link,
            "event_count": count,
            "events_sha256": digest,
            "chain": chain,
        })
    if len({item["session_id"] for item in sessions}) != len(sessions):
        raise UnsupportedNote("a session is listed twice")
    return sessions


def _validate_findings(value: Any) -> list[dict[str, Any]]:
    findings: dict[str, dict[str, Any]] = {}
    for item in _list(value, "findings", len(FINDINGS), len(FINDINGS)):
        item = _object(item, "a finding")
        name = item.get("name")
        if name not in FINDINGS or name in findings:
            raise UnsupportedNote("findings must list each finding once")
        if item.get("status") not in STATUSES:
            raise UnsupportedNote(f"the {name} status is not one of {', '.join(STATUSES)}")
        if item.get("confidence") not in CONFIDENCES:
            raise UnsupportedNote(f"the {name} confidence is not one of {', '.join(CONFIDENCES)}")
        paths = item.get("paths", [])
        paths = [
            _text(path, "a path", _LIMITS["path"])
            for path in _list(paths, f"{name} paths", 0, MAX_PATHS)
        ]
        findings[name] = {
            "name": name,
            "status": item["status"],
            "confidence": item["confidence"],
            "source": _text(item.get("source"), f"the {name} source", _LIMITS["source"]),
            "detail": _text(item.get("detail"), f"the {name} detail", _LIMITS["detail"]),
            "paths": paths,
        }
    return [findings[name] for name in FINDINGS]


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def _event_lines(store: TraceStore, session_id: str) -> list[bytes] | None:
    """Return the non-blank lines of events.ndjson, split as ``verify`` does."""
    path = store._session_file(session_id, "events.ndjson", "event stream")
    if not path.exists():
        return None
    return [line for line in path.read_bytes().splitlines() if line.strip()]


def _digest(lines: Iterable[bytes]) -> str:
    digest = hashlib.sha256()
    for line in lines:
        digest.update(line)
        digest.update(b"\n")
    return digest.hexdigest()


def _chain_state(lines: list[bytes] | None) -> str:
    if lines is None:
        return "missing"
    return verify_chain_lines([line.decode("utf-8", "surrogateescape") for line in lines]).state


def _clip(value: Any, limit: int) -> str:
    text = inert(str(value)) or "-"
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


# ---------------------------------------------------------------------------
# Publish
# ---------------------------------------------------------------------------

def build_note(
    store: TraceStore,
    report: ReviewReport,
    *,
    head: str,
    head_patch_id: str | None,
    commits: Sequence[str],
    published_at: int,
) -> dict[str, Any]:
    """Return the note for *report*, a report built from local sessions."""
    sessions = []
    for linked in report.sessions:
        lines = _event_lines(store, linked.session_id)
        sessions.append({
            "session_id": linked.session_id,
            "link": linked.link,
            "event_count": len(lines or []),
            "events_sha256": _digest(lines or []),
            "chain": _chain_state(lines),
        })
    findings = []
    code_state = None
    for finding in report.findings:
        if finding.name == "validation":
            code_state = finding.facts.get("code_state")
        item = {
            "name": finding.name,
            "status": finding.status,
            "confidence": finding.confidence,
            "source": _clip(finding.source, _LIMITS["source"]),
            "detail": _clip(finding.detail, _LIMITS["detail"]),
        }
        paths = _scope_paths(finding)[:MAX_PATHS]
        if paths:
            item["paths"] = [_clip(path, _LIMITS["path"]) for path in paths]
        findings.append(item)
    branch = report.branch
    if not branch or len(branch) > _LIMITS["branch"] or not branch.isprintable():
        branch = None
    return {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "tool": {"name": "agent-strace", "version": __version__},
        "published_at": published_at,
        "head": head,
        "head_patch_id": head_patch_id,
        "branch": branch,
        "commits": list(commits),
        "sessions": sessions,
        "findings": findings,
        # Only the answer. The recorded state stays in the local trace.
        **({"code_state": {
            "result": code_state["result"],
            **({
                "changed": [_clip(path, _LIMITS["path"]) for path in code_state["changed"]],
                "changed_count": code_state["changed_count"],
            } if code_state["result"] == "changed" else {}),
            **({"not_in_commit": code_state["not_in_commit"]} if code_state.get("not_in_commit") else {}),
        }} if code_state else {}),
    }


def publish_note(
    store: TraceStore,
    report: ReviewReport,
    *,
    commits_range: str = "",
    cwd: str | None = None,
    err: TextIO | None = None,
) -> tuple[str, int]:
    """Write the note for *report* on HEAD. Returns ``(head, size)``.

    Raises ReviewNoteError when no session or only a weakly linked one backs
    the report, or when git fails.
    """
    err = err or sys.stderr
    if not report.sessions:
        raise ReviewNoteError("no session is linked, so there is nothing to publish")
    weak = sorted({s.link for s in report.sessions if s.link not in NOTE_LINKS})
    if weak:
        raise ReviewNoteError(
            f"the session was linked by {', '.join(w.replace('_', ' ') for w in weak)}, "
            "a weak link. Name the session IDs, or review on the branch the session "
            "recorded."
        )
    if len(report.sessions) > MAX_SESSIONS:
        raise ReviewNoteError(f"a note holds at most {MAX_SESSIONS} sessions")
    head = resolve_commit("HEAD", cwd=cwd)
    if not head:
        raise ReviewNoteError("HEAD is not a commit")
    commits = [head]
    if commits_range:
        listed = _range_commits(commits_range, cwd=cwd)
        if listed is None:
            raise ReviewNoteError("the --commits range could not be read")
        commits = _unique([head, *listed])
    if len(commits) > MAX_COMMITS:
        raise ReviewNoteError(f"a note covers at most {MAX_COMMITS} commits")
    ids = patch_ids([head], cwd=cwd)
    note = build_note(
        store,
        report,
        head=head,
        head_patch_id=(ids or {}).get(head),
        commits=commits,
        published_at=int(time.time()),
    )
    data = encode_note(note)
    if len(data) > MAX_NOTE_BYTES:
        raise ReviewNoteError(
            f"the note would be {len(data)} bytes, over the {MAX_NOTE_BYTES} byte limit"
        )
    try:
        parse_note(data)
    except UnsupportedNote as exc:
        raise ReviewNoteError(f"the note failed its own check: {exc}") from None

    status = _git_text(["status", "--porcelain", "--untracked-files=no"], cwd=cwd)
    if status:
        err.write(
            "review: warning: the working tree has uncommitted changes. "
            "The note describes the sessions, and it is attached to HEAD.\n"
        )
    written = _run_git(
        ["hash-object", "-w", "--stdin", "--no-filters"], cwd=cwd, stdin=data, read_only=False
    )
    blob = written.stdout.decode("ascii", "replace").strip() if written else ""
    if written is None or written.returncode != 0 or not _OID_RE.fullmatch(blob):
        raise ReviewNoteError(f"the note could not be written: {_git_error(written)}")
    added = _run_git(
        ["notes", f"--ref={NOTES_REF}", "add", "-f", "-C", blob, head],
        cwd=cwd,
        read_only=False,
    )
    if added is None or added.returncode != 0:
        raise ReviewNoteError(f"the note could not be added: {_git_error(added)}")
    return head, len(data)


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NoteEvidence:
    """The review note found for the head commit, if any.

    ``state`` is ``used``, ``not_found``, ``unsupported``, or ``skipped``
    (sessions were in the trace directory, so no note was read). ``match``
    says how a used note was found: ``head`` (attached to the head commit
    and published for it), ``rewritten`` (attached to the head but
    published for another commit), ``commit`` (attached to an older commit
    in the range), or ``patch_id`` (published for a commit with the head's
    patch ID, as after a rebase). Only ``head`` is a strong link.
    """

    state: str
    reason: str = ""
    note: dict[str, Any] | None = None
    match: str = ""
    commit: str = ""
    head: str = ""
    newer_commits: int = 0
    covered: int = 0
    ci_commits: int = 0

    @property
    def link(self) -> str:
        return MATCH_LINKS.get(self.match, "none")

    @property
    def weak(self) -> bool:
        return self.state == "used" and self.match != "head"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ref": NOTES_REF,
            "state": self.state,
            "reason": self.reason or None,
            "head": self.head or None,
            "commit": self.commit or None,
            "ci_commits": self.ci_commits,
        }
        note = self.note
        if self.state == "used" and note is not None:
            payload.update({
                "match": self.match,
                "link": self.link,
                "weak": self.weak,
                "newer_commits": self.newer_commits,
                "covered_commits": self.covered,
                "reported_by": "author",
                "signed": False,
                "published_at": note["published_at"],
                "tool": dict(note["tool"]),
                "note_head": note["head"],
                "head_patch_id": note["head_patch_id"],
                "branch": note["branch"],
                "sessions": [dict(item) for item in note["sessions"]],
            })
        return payload

    def _lines(self, code: Callable[[str], str], text: Callable[[str], str]) -> list[str]:
        short = lambda sha: code(sha[:12])  # noqa: E731
        if self.state == "skipped":
            return ["Review note: not read. Sessions were found in the trace directory."]
        if self.state == "not_found":
            where = f" for {short(self.head)}" if self.head else ""
            return [f"Review note: none found in {code(NOTES_REF)}{where}. {text(self.reason)}."]
        if self.state == "unsupported":
            return [
                f"Review note: not used. The note on {short(self.commit)} is not "
                f"supported: {text(self.reason)}."
            ]
        note = self.note or {}
        if self.match == "head":
            how = "attached to the head commit"
        elif self.match == "rewritten":
            how = f"attached to the head commit, published for {short(note['head'])}"
        elif self.match == "commit":
            how = (
                f"attached to {short(self.commit)}, which has {self.newer_commits} newer "
                f"commit{'s' if self.newer_commits != 1 else ''} on the branch"
            )
        else:
            how = (
                f"published for {short(note['head'])}, which has the same patch ID as "
                f"{short(self.commit)}"
            )
        published = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(note["published_at"]))
        tool = note["tool"]
        branch = f" on branch {code(note['branch'])}" if note.get("branch") else ""
        lines = [
            f"Review note from {code(NOTES_REF)}, {how}.",
            f"Published {published} by {text(tool['name'])} {text(tool['version'])}{branch} "
            f"for {len(note['sessions'])} session{'s' if len(note['sessions']) != 1 else ''}. "
            f"Commits checked: {self.ci_commits}, of which the note names {self.covered}.",
            TRUST_TEXT,
        ]
        if self.weak:
            lines.append("Weak link: evidence confidence is low.")
        return lines

    def text_lines(self) -> list[str]:
        return self._lines(lambda value: inert(value), lambda value: inert(value))

    def markdown_lines(self) -> list[str]:
        return self._lines(lambda value: f"`{_safe_code_text(value)}`", _safe_text)


def find_note(*, commits_range: str = "", cwd: str | None = None) -> NoteEvidence:
    """Find the review note for the head commit.

    The head is the pull request head from the CI event, else HEAD. The
    commits checked are the head, then the non-merge commits in
    *commits_range*, newest first. For each, a note attached to it wins.
    Otherwise a note published for a commit with the same patch ID is used.
    """
    in_pr, head = pull_request_head_sha(cwd or ".")
    if in_pr and not head:
        return NoteEvidence("not_found", reason="the pull request head commit could not be read")
    head = head.lower() if head else resolve_commit("HEAD", cwd=cwd)
    if not head:
        return NoteEvidence("not_found", reason="HEAD is not a commit")
    commits = [head]
    if commits_range:
        listed = _range_commits(commits_range, cwd=cwd)
        if listed is not None:
            commits = _unique([head, *listed])[:MAX_COMMITS]
    base = {"head": head, "ci_commits": len(commits)}
    attached = _list_notes(cwd=cwd)
    if attached is None:
        return NoteEvidence("not_found", reason="the notes ref could not be read", **base)
    if not attached:
        return NoteEvidence("not_found", reason=f"{NOTES_REF} holds no notes", **base)

    ids: dict[str, str] | None = None
    index: dict[str, dict[str, Any]] | None = None
    for position, commit in enumerate(commits):
        blob = attached.get(commit)
        if blob:
            try:
                note = read_note_blob(blob, cwd=cwd)
            except UnsupportedNote as exc:
                return NoteEvidence("unsupported", reason=str(exc), commit=commit, **base)
            if position == 0:
                match = "head" if note["head"] == head else "rewritten"
            else:
                match = "commit"
            return _used(note, match, commit, position, commits, base)
        if ids is None:
            ids = patch_ids(commits, cwd=cwd) or {}
            index = _patch_index(attached, cwd=cwd)
        patch_id = ids.get(commit)
        if patch_id and index and patch_id in index:
            return _used(index[patch_id], "patch_id", commit, position, commits, base)
    return NoteEvidence(
        "not_found", reason="no note is attached to the commits checked or matches their patch IDs",
        **base,
    )


def _used(
    note: dict[str, Any],
    match: str,
    commit: str,
    position: int,
    commits: Sequence[str],
    base: dict[str, Any],
) -> NoteEvidence:
    listed = set(note["commits"])
    return NoteEvidence(
        "used",
        note=note,
        match=match,
        commit=commit,
        newer_commits=position,
        covered=sum(1 for sha in commits if sha in listed),
        **base,
    )


def _patch_index(attached: dict[str, str], *, cwd: str | None = None) -> dict[str, dict[str, Any]]:
    """Map head_patch_id to the newest valid note, within the scan limits."""
    blobs = _unique(attached.values())[:MAX_SCAN_NOTES]
    sizes = _blob_sizes(blobs, cwd=cwd)
    chosen: list[str] = []
    total = 0
    for blob in blobs:
        size = sizes.get(blob)
        if size is None or size > MAX_NOTE_BYTES or total + size > MAX_SCAN_BYTES:
            continue
        total += size
        chosen.append(blob)
    index: dict[str, dict[str, Any]] = {}
    for data in _read_blobs(chosen, cwd=cwd).values():
        try:
            note = parse_note(data)
        except UnsupportedNote:
            continue
        key = note["head_patch_id"]
        if key and (key not in index or note["published_at"] > index[key]["published_at"]):
            index[key] = note
    return index


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def report_from_note(
    evidence: NoteEvidence,
    threshold: Threshold,
    *,
    branch: str = "",
    artifacts: Artifacts | None = None,
    external: ExternalEvidence | None = None,
    disclosure: DisclosureConfig | None = None,
    cwd: str | None = None,
    changed_files: Sequence[str] | None = None,
    ci: CIResult | None = None,
) -> ReviewReport:
    """Build a report from the findings in a used note.

    The note holds no test runs or claims. Its ``present`` validation was
    graded on the author's machine, where it means every last run passed, so
    with *ci* a failed CI makes it ``partial`` (``ci_contradicts``) and a
    passed CI confirms it (``ci_confirms``).
    """
    note = evidence.note
    if evidence.state != "used" or note is None:
        raise ValueError("the note was not used")
    linked = tuple(LinkedSession(item["session_id"], evidence.link) for item in note["sessions"])
    findings: list[Finding] = []
    for item in note["findings"]:
        status, confidence, detail = item["status"], item["confidence"], item["detail"]
        facts: dict[str, Any] = {"reported_by": "author", "note_commit": evidence.commit}
        if item["paths"]:
            facts["ungrounded"] = list(item["paths"])
        if item["name"] == "evidence" and evidence.weak:
            confidence = "low"
            if status == "present":
                status = "partial"
            detail = f"{detail} Weak link: {LINK_LABELS[evidence.link]}."
        finding = Finding(
            item["name"],
            status,
            confidence,
            f"review note from the author's machine: {item['source']}",
            detail,
            facts,
        )
        if item["name"] == "rationale":
            finding = _with_tickets(finding, (), external)
        if item["name"] == "scope":
            finding = _with_dependencies(finding, (), changed_files)
        if item["name"] == "evidence":
            finding = _with_external(finding, external)
        if item["name"] == "validation" and ci is not None:
            finding = apply_crosscheck(
                finding, [], None, tool_calls=0, ci=ci, reported_passed=status == "present",
            )
        findings.append(finding)
    result = (
        assess_disclosure(disclosure, linked, external, cwd=cwd)
        if disclosure is not None and disclosure.enabled else None
    )
    return ReviewReport(
        branch, linked, tuple(findings), threshold, artifacts, external, result, note=evidence
    )


def report_with_note(
    store: TraceStore,
    linked: Sequence[LinkedSession],
    threshold: Threshold,
    *,
    branch: str = "",
    artifacts: Artifacts | None = None,
    external: ExternalEvidence | None = None,
    disclosure: DisclosureConfig | None = None,
    cwd: str | None = None,
    changed_files: Sequence[str] | None = None,
    ci: CIResult | None = None,
) -> ReviewReport:
    """Build the report from sessions, or from a review note when none is linked."""
    if linked:
        report = build_report(
            store, linked, threshold, branch=branch, artifacts=artifacts, external=external,
            disclosure=disclosure,
            changed_files=changed_files, ci=ci,
        )
        return replace(report, note=NoteEvidence("skipped"))
    evidence = find_note(commits_range=external.commits if external else "", cwd=cwd)
    if evidence.state == "used":
        return report_from_note(
            evidence, threshold, branch=branch, artifacts=artifacts, external=external,
            disclosure=disclosure, cwd=cwd, changed_files=changed_files, ci=ci,
        )
    report = build_report(
        store, [], threshold, branch=branch, artifacts=artifacts, external=external,
        disclosure=disclosure,
        changed_files=changed_files, ci=ci,
    )
    return replace(report, note=evidence)


def comment_lead(report: ReviewReport) -> str | None:
    """Return the PR comment lead for a report built from a note, else None."""
    note = getattr(report, "note", None)
    return NOTE_LEAD if note is not None and note.state == "used" else None


# ---------------------------------------------------------------------------
# verify --note
# ---------------------------------------------------------------------------

VERIFY_STATES = ("match", "extended", "differs", "missing", "unreadable")


def verify_note(store: TraceStore, rev: str = "HEAD", *, cwd: str | None = None) -> dict[str, Any]:
    """Compare the note attached to *rev* with the local sessions it names.

    Raises ReviewNoteError when *rev* is not a commit. The findings are not
    re-derived: only the event logs are compared.
    """
    commit = resolve_commit(rev, cwd=cwd)
    if not commit:
        raise ReviewNoteError(f"not a commit: {inert(rev)}")
    result: dict[str, Any] = {"ref": NOTES_REF, "commit": commit, "ok": False}
    attached = _list_notes(cwd=cwd)
    blob = (attached or {}).get(commit)
    if not blob:
        result.update(state="no_note", reason=f"no note in {NOTES_REF} is attached to this commit")
        return result
    try:
        note = read_note_blob(blob, cwd=cwd)
    except UnsupportedNote as exc:
        result.update(state="unsupported", reason=str(exc))
        return result
    sessions = []
    for item in note["sessions"]:
        sessions.append(_verify_session(store, item))
    result.update(
        state="checked",
        reason=None,
        note_head=note["head"],
        published_at=note["published_at"],
        tool=dict(note["tool"]),
        sessions=sessions,
        ok=all(item["state"] in ("match", "extended") for item in sessions),
    )
    return result


def _verify_session(store: TraceStore, item: dict[str, Any]) -> dict[str, Any]:
    session_id = item["session_id"]
    entry: dict[str, Any] = {
        "session_id": session_id,
        "note_events": item["event_count"],
        "note_chain": item["chain"],
        "events": None,
        "chain": None,
    }
    try:
        exists = store.session_exists(session_id)
        lines = _event_lines(store, session_id) if exists else None
    except (OSError, ValueError):
        entry["state"] = "unreadable"
        return entry
    if not exists:
        entry["state"] = "missing"
        return entry
    lines = lines or []
    count = item["event_count"]
    entry["events"] = len(lines)
    entry["chain"] = _chain_state(lines)
    if len(lines) < count or _digest(lines[:count]) != item["events_sha256"]:
        entry["state"] = "differs"
    else:
        entry["state"] = "match" if len(lines) == count else "extended"
    return entry


def format_verify(result: dict[str, Any], out: TextIO) -> None:
    w = out.write
    commit = result["commit"][:12]
    if result["state"] == "no_note":
        w(f"No review note on {commit}: {result['reason']}.\n")
        return
    if result["state"] == "unsupported":
        w(f"The review note on {commit} is not supported: {inert(result['reason'])}.\n")
        return
    published = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(result["published_at"]))
    tool = result["tool"]
    w(f"Review note on {commit} ({NOTES_REF})\n")
    w(f"Published {published} by {inert(tool['name'])} {inert(tool['version'])}")
    if result["note_head"] != result["commit"]:
        w(f" for {result['note_head'][:12]}")
    w(".\n")
    for item in result["sessions"]:
        state = item["state"]
        sid = inert(item["session_id"])
        if state == "missing":
            detail = "not in the trace directory"
        elif state == "unreadable":
            detail = "the event log could not be read"
        elif state == "differs":
            detail = (
                f"the first {item['note_events']} events differ from the note "
                f"({item['events']} local events)"
            )
        elif state == "extended":
            detail = f"the note's {item['note_events']} events match; {item['events']} events now"
        else:
            detail = f"{item['events']} events match"
        if item["chain"]:
            detail += f", chain {item['chain']}"
        w(f"  {state:<9} {sid}: {detail}\n")
    w(
        "Only the event logs are compared. The findings in the note are not "
        "re-derived.\n"
    )


def cmd_verify_note(args: argparse.Namespace) -> int:
    """CLI handler for ``agent-strace verify --note [REV]``."""
    store = TraceStore(args.trace_dir)
    try:
        result = verify_note(store, getattr(args, "note", "HEAD") or "HEAD")
    except ReviewNoteError as exc:
        sys.stderr.write(f"verify: {exc}\n")
        return 1
    if getattr(args, "format", "text") == "json":
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    else:
        format_verify(result, sys.stdout)
    return 0 if result["ok"] else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def add_note_arguments(parser: argparse.ArgumentParser, *, publish: bool) -> None:
    """Add ``--from-note`` and, for ``review``, ``--publish-note``."""
    if publish:
        parser.add_argument(
            "--publish-note", dest="publish_note", action="store_true",
            help=f"write the findings to a git note on HEAD in {NOTES_REF} "
                 "(needs a session named, or matched by branch and that wrote the PR's files)",
        )
    parser.add_argument(
        "--from-note", dest="from_note", action="store_true",
        help=f"when no session is linked, read the findings from the review note in "
             f"{NOTES_REF} for the head commit",
    )


__all__ = [
    "MAX_NOTE_BYTES",
    "NOTES_REF",
    "NoteEvidence",
    "ReviewNoteError",
    "SCHEMA",
    "SCHEMA_VERSION",
    "UnsupportedNote",
    "add_note_arguments",
    "build_note",
    "cmd_verify_note",
    "comment_lead",
    "encode_note",
    "find_note",
    "parse_note",
    "patch_ids",
    "publish_note",
    "report_from_note",
    "report_with_note",
    "validate_note",
    "verify_note",
]
