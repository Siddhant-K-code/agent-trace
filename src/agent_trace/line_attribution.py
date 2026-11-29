"""Line attribution that other tools record: git-ai notes and Agent Trace records.

Two formats say which lines of which files an agent wrote:

- git-ai (https://github.com/git-ai-project/git-ai) attaches an authorship
  log to each commit as a git note under ``refs/notes/ai`` (Git AI Standard
  v3.0.0). ``--commits RANGE`` reads the note of every commit in the range.
- Agent Trace (https://agent-trace.dev/) is an open RFC from Cursor and
  Cognition for a JSON ``TraceRecord`` that lists files, conversations, and
  line ranges with a contributor type. ``--agent-trace-records FILE`` reads
  one record, a JSON array of records, or JSON Lines. agent-strace does not
  implement that spec; it reads its records.

Both inputs are untrusted: in CI they can come from a fork. Each note and each
file has a size cap and line numbers have a ceiling. A note or a record with a
wrong field type, a non-finite number, nesting too deep to parse, an unsafe
path, or a bad range is skipped whole and counted as malformed; no part of it
is used. Output holds counts, repository-relative paths (printed through
``inert``), and tool names that match a strict pattern. Prompts, URLs, author
identities, and custom attributes are never shown.

Attributed lines are reported, not graded, like every external signal.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .external_evidence import (
    MAX_COMMITS,
    SOURCE_AGENT_TRACE,
    SOURCE_GIT_AI,
    ExternalSignal,
    _git,
    _plural,
)
from .fileutil import split_lf_lines
from .inert import inert

NOTES_REF = "refs/notes/ai"
NOTES_FETCH = "git fetch origin 'refs/notes/ai:refs/notes/ai'"
MAX_NOTE_BYTES = 1 << 20
MAX_NOTES_BYTES = 16 << 20
MAX_RECORDS_BYTES = 16 << 20
MAX_LINE = 10_000_000
MAX_PATH = 4096

CONTRIBUTORS = ("ai", "mixed", "human", "unknown")
AGENT_CONTRIBUTORS = frozenset({"ai", "mixed"})

RANGE_UNREADABLE = "Could not read the commit range in this clone."

_HEX = "[0-9a-fA-F]"
_SCHEMA_RE = re.compile(r"^authorship/3\.\d{1,4}\.\d{1,4}$")
_SESSION_KEY_RE = re.compile(rf"^(s_{_HEX}{{14}})(?:::t_{_HEX}{{14}})?$")
_HUMAN_KEY_RE = re.compile(rf"^h_{_HEX}{{14}}$")
_LEGACY_KEY_RE = re.compile(rf"^(?:{_HEX}{{16}}|{_HEX}{{7}})$")
_RANGE_SPEC_RE = re.compile(r"^\d{1,8}(?:-\d{1,8})?(?:,\d{1,8}(?:-\d{1,8})?)*$")
_RECORD_VERSION_RE = re.compile(r"^[01]\.\d{1,4}(?:\.\d{1,4})?$")
_TIMESTAMP_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(\.\d{1,9})?([Zz]|[+-]\d{2}:\d{2})$"
)
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
# Tool names appear in Markdown and terminal text. No dot, colon, or at sign,
# so a name cannot become a link or a mention.
_TOOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,79}$")
_ID_MIN = 6


class _Malformed(ValueError):
    """A note or a record that is skipped whole."""


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Attribution:
    """Lines of one file at one revision that one contributor wrote."""

    revision: str
    path: str
    contributor: str
    conversation: str
    tool: str
    model: str
    ranges: tuple[tuple[int, int], ...]
    written_at: float | None = None


@dataclass(frozen=True)
class FileAttribution:
    """Line counts for one repository-relative path, summed over revisions."""

    path: str
    ai_lines: int = 0
    mixed_lines: int = 0
    human_lines: int = 0
    unknown_lines: int = 0
    already_captured_lines: int = 0
    written_at: float | None = None

    @property
    def agent_lines(self) -> int:
        return self.ai_lines + self.mixed_lines


@dataclass(frozen=True)
class AttributionSet:
    """Everything read from one source: a commit range or a records file.

    ``units_read`` is the commits read (git-ai) or the records seen (Agent
    Trace). ``units_with_data`` is the commits with a note, or the records
    seen. ``malformed`` counts notes or records skipped whole.
    """

    source: str
    subject: str
    items: tuple[Attribution, ...] = ()
    units_read: int = 0
    units_with_data: int = 0
    malformed: int = 0
    truncated: bool = False
    read_error: str = ""

    @property
    def all_malformed(self) -> bool:
        return self.units_with_data > 0 and self.malformed >= self.units_with_data

    @property
    def unreadable(self) -> bool:
        return bool(self.read_error) or self.all_malformed

    def files(self, captured: Iterable[str] = ()) -> list[FileAttribution]:
        """Return line counts per path. Lines from a captured conversation count
        as ``already_captured_lines``, not as ``ai`` or ``mixed``."""
        ids = _captured_ids(captured)
        groups: dict[tuple[str, str], list[Attribution]] = {}
        for item in self.items:
            groups.setdefault((item.revision, item.path), []).append(item)
        totals: dict[str, dict[str, Any]] = {}
        for (_revision, path), items in groups.items():
            counts, written_at = _count_group(items, ids)
            entry = totals.setdefault(path, {key: 0 for key in _COUNT_KEYS})
            for key in _COUNT_KEYS:
                entry[key] += counts[key]
            if written_at is not None:
                previous = entry.get("written_at")
                entry["written_at"] = written_at if previous is None else max(previous, written_at)
        return [
            FileAttribution(path, **{key: values[key] for key in _COUNT_KEYS},
                            written_at=values.get("written_at"))
            for path, values in sorted(totals.items())
        ]

    def totals(self, captured: Iterable[str] = ()) -> dict[str, int]:
        files = self.files(captured)
        result = {key: sum(getattr(item, key) for item in files) for key in _COUNT_KEYS}
        result["files"] = sum(1 for item in files if item.agent_lines)
        return result

    def tools(self) -> list[str]:
        return sorted({
            item.tool for item in self.items
            if item.contributor in AGENT_CONTRIBUTORS and _TOOL_RE.match(item.tool)
        })

    def models(self) -> list[str]:
        return sorted({
            item.model for item in self.items
            if item.contributor in AGENT_CONTRIBUTORS and _MODEL_RE.match(item.model)
        })


_COUNT_KEYS = (
    "ai_lines", "mixed_lines", "human_lines", "unknown_lines", "already_captured_lines",
)


# ---------------------------------------------------------------------------
# Line ranges
# ---------------------------------------------------------------------------

def merge_ranges(ranges: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sort inclusive ranges and join the ones that overlap or touch."""
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def subtract_ranges(
    ranges: Iterable[tuple[int, int]], remove: Iterable[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Return the lines of *ranges* that are not in *remove*."""
    cut = merge_ranges(remove)
    result: list[tuple[int, int]] = []
    index = 0
    for start, end in merge_ranges(ranges):
        current = start
        while index < len(cut) and cut[index][1] < current:
            index += 1
        probe = index
        while current <= end and probe < len(cut) and cut[probe][0] <= end:
            cut_start, cut_end = cut[probe]
            if cut_start > current:
                result.append((current, cut_start - 1))
            current = max(current, cut_end + 1)
            probe += 1
        if current <= end:
            result.append((current, end))
    return result


def count_lines(ranges: Iterable[tuple[int, int]]) -> int:
    return sum(end - start + 1 for start, end in ranges)


def _captured_ids(captured: Iterable[str]) -> frozenset[str]:
    return frozenset(
        value.strip() for value in captured
        if isinstance(value, str) and len(value.strip()) >= _ID_MIN
    )


def _is_captured(conversation: str, ids: frozenset[str]) -> bool:
    """True when the conversation ID, or one segment of a conversation URL, is
    a captured session or conversation ID."""
    if not conversation or not ids:
        return False
    if conversation in ids:
        return True
    return any(part in ids for part in re.split(r"[/?#&=]", conversation) if part)


def _count_group(
    items: Sequence[Attribution], ids: frozenset[str]
) -> tuple[dict[str, int], float | None]:
    """Count one path at one revision. Each line counts once: captured, then
    ai, then mixed, then human, then unknown."""
    def union(keep: Callable[[Attribution], bool]) -> list[tuple[int, int]]:
        return merge_ranges(span for item in items if keep(item) for span in item.ranges)

    def captured(item: Attribution) -> bool:
        return item.contributor in AGENT_CONTRIBUTORS and _is_captured(item.conversation, ids)

    done = union(captured)
    counts = {"already_captured_lines": count_lines(done)}
    for kind in CONTRIBUTORS:
        spans = subtract_ranges(
            union(lambda item, kind=kind: item.contributor == kind and not captured(item)), done
        )
        counts[f"{kind}_lines"] = count_lines(spans)
        done = merge_ranges([*done, *spans])
    times = [
        item.written_at for item in items
        if item.written_at is not None and item.contributor in AGENT_CONTRIBUTORS
        and not captured(item)
    ]
    return counts, (max(times) if times else None)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _reject_constant(name: str) -> Any:
    raise _Malformed(f"non-finite number {name}")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise _Malformed("non-finite number")
    return value


def _loads(text: str) -> Any:
    try:
        return json.loads(text, parse_constant=_reject_constant, parse_float=_finite_float)
    except RecursionError as exc:
        raise _Malformed("nested too deep") from exc
    except ValueError as exc:
        raise _Malformed("not JSON") from exc


def safe_path(value: Any) -> str:
    """Return a repository-relative path with ``/`` separators, or raise."""
    if not isinstance(value, str) or not value or len(value) > MAX_PATH or "\x00" in value:
        raise _Malformed("bad path")
    path = value.replace("\\", "/")
    if path.startswith("/") or _DRIVE_RE.match(path):
        raise _Malformed("absolute path")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        raise _Malformed("path leaves the repository")
    return "/".join(parts)


def _line_range(start: Any, end: Any) -> tuple[int, int]:
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (start, end)):
        raise _Malformed("line number is not an integer")
    if not 1 <= start <= end <= MAX_LINE:
        raise _Malformed("line range out of bounds")
    return start, end


def _string(value: Any, *, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise _Malformed("expected a string")
    return value


def _object(value: Any, *, optional: bool = True) -> dict[str, Any]:
    if value is None and optional:
        return {}
    if not isinstance(value, dict):
        raise _Malformed("expected an object")
    return value


# ---------------------------------------------------------------------------
# git-ai notes
# ---------------------------------------------------------------------------

def _parse_spec(spec: str) -> tuple[tuple[int, int], ...]:
    if not _RANGE_SPEC_RE.match(spec):
        raise _Malformed("bad line range")
    spans = []
    for part in spec.split(","):
        first, _, last = part.partition("-")
        spans.append(_line_range(int(first), int(last or first)))
    return tuple(merge_ranges(spans))


def _agent(record: Any) -> tuple[str, str, str]:
    """Return ``(tool, conversation id, model)`` from a session or prompt record."""
    if record is None:
        return "", "", ""
    agent = _object(_object(record, optional=False).get("agent_id"))
    return (
        _string(agent.get("tool")), _string(agent.get("id")), _string(agent.get("model")),
    )


def parse_git_ai_note(
    text: str, revision: str = "", written_at: float | None = None
) -> list[Attribution]:
    """Parse one Git AI Standard v3 authorship log. Raise ValueError when malformed."""
    lines = split_lf_lines(text)
    try:
        divider = lines.index("---")
    except ValueError:
        raise _Malformed("no --- divider") from None
    metadata = _object(_loads("\n".join(lines[divider + 1:])), optional=False)
    schema = metadata.get("schema_version")
    if not isinstance(schema, str) or not _SCHEMA_RE.match(schema):
        raise _Malformed("unsupported schema_version")
    _string(metadata.get("base_commit_sha"))
    prompts = _object(metadata.get("prompts"), optional=False)
    sessions = _object(metadata.get("sessions"))
    humans = _object(metadata.get("humans"))

    items: list[Attribution] = []
    path: str | None = None
    pending: str | None = None
    for line in lines[:divider]:
        if pending is not None:
            pending += "\n" + line
            if line.endswith('"'):
                path, pending = safe_path(pending[1:-1]), None
            continue
        if not line.strip():
            continue
        if line.startswith("  "):
            body = line[2:]
            key, separator, spec = body.partition(" ")
            if path is None or not key or not separator:
                raise _Malformed("attestation entry without a file")
            ranges = _parse_spec(spec)
            session = _SESSION_KEY_RE.match(key)
            if session:
                contributor = "ai"
                tool, conversation, model = _agent(sessions.get(session.group(1)))
            elif _HUMAN_KEY_RE.match(key):
                _object(humans.get(key))
                contributor, tool, conversation, model = "human", "", "", ""
            elif _LEGACY_KEY_RE.match(key):
                contributor = "ai"
                tool, conversation, model = _agent(prompts.get(key))
            else:
                raise _Malformed("unknown attestation key")
            items.append(Attribution(
                revision, path, contributor, conversation, tool, model, ranges, written_at,
            ))
        elif line[0] in " \t":
            raise _Malformed("attestation entry not indented by two spaces")
        elif line.startswith('"'):
            if len(line) >= 2 and line.endswith('"'):
                path = safe_path(line[1:-1])
            else:
                pending = line
        else:
            path = safe_path(line)
    if pending is not None:
        raise _Malformed("unterminated quoted path")
    return items


def _git_bytes(args: Sequence[str], cwd: str | None, data: bytes = b"") -> bytes | None:
    """Run a read-only git command with *data* on stdin. Return raw stdout."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, input=data, capture_output=True, timeout=60, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def notes_ref_exists(cwd: str | None = None) -> bool:
    return _git(["rev-parse", "--verify", "--quiet", NOTES_REF], cwd) is not None


def _note_blobs(cwd: str | None) -> dict[str, str] | None:
    """Map each annotated commit to its note blob."""
    out = _git(["notes", f"--ref={NOTES_REF}", "list"], cwd)
    if out is None:
        return None
    blobs: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and _SHA_RE.match(parts[0]) and _SHA_RE.match(parts[1]):
            blobs[parts[1]] = parts[0]
    return blobs


def _blob_sizes(blobs: Sequence[str], cwd: str | None) -> dict[str, int] | None:
    out = _git_bytes(["cat-file", "--batch-check"], cwd, "".join(f"{b}\n" for b in blobs).encode())
    if out is None:
        return None
    sizes: dict[str, int] = {}
    for line in out.decode("ascii", "replace").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] == "blob" and parts[2].isdigit():
            sizes[parts[0]] = int(parts[2])
    return sizes


def _read_blobs(blobs: Sequence[str], cwd: str | None) -> dict[str, bytes] | None:
    out = _git_bytes(["cat-file", "--batch"], cwd, "".join(f"{b}\n" for b in blobs).encode())
    if out is None:
        return None
    contents: dict[str, bytes] = {}
    position = 0
    while position < len(out):
        newline = out.find(b"\n", position)
        if newline < 0:
            break
        header = out[position:newline].decode("ascii", "replace").split()
        position = newline + 1
        if len(header) == 3 and header[1] == "blob" and header[2].isdigit():
            size = int(header[2])
            contents[header[0]] = out[position:position + size]
            position += size + 1
    return contents


def read_git_ai_notes(rev_range: str, cwd: str | None = None) -> AttributionSet | None:
    """Read the git-ai note of each commit in the range.

    Return None when the clone has no ``refs/notes/ai``. The range must
    already be validated.
    """
    if not notes_ref_exists(cwd):
        return None
    log = _git(
        ["log", f"--max-count={MAX_COMMITS + 1}", "--format=%H%x1f%ct", rev_range, "--"], cwd
    )
    if log is None:
        return AttributionSet(SOURCE_GIT_AI, rev_range, read_error=RANGE_UNREADABLE)
    commits: list[tuple[str, float | None]] = []
    for line in log.splitlines():
        sha, _, stamp = line.partition("\x1f")
        if _SHA_RE.match(sha):
            commits.append((sha, float(stamp) if stamp.isdigit() else None))
    truncated = len(commits) > MAX_COMMITS
    commits = commits[:MAX_COMMITS]
    blobs = _note_blobs(cwd)
    if blobs is None:
        return AttributionSet(
            SOURCE_GIT_AI, rev_range, units_read=len(commits),
            read_error="Could not list the git-ai notes in refs/notes/ai.",
        )
    noted = [(sha, stamp, blobs[sha]) for sha, stamp in commits if sha in blobs]
    sizes = _blob_sizes([blob for _, _, blob in noted], cwd) if noted else {}
    if sizes is None:
        return AttributionSet(
            SOURCE_GIT_AI, rev_range, units_read=len(commits), units_with_data=len(noted),
            read_error="Could not read the git-ai notes in refs/notes/ai.",
        )
    malformed = 0
    total = 0
    selected: list[tuple[str, float | None, str]] = []
    for sha, stamp, blob in noted:
        size = sizes.get(blob)
        if size is None or size > MAX_NOTE_BYTES:
            malformed += 1
            continue
        if total + size > MAX_NOTES_BYTES:
            truncated = True
            break
        total += size
        selected.append((sha, stamp, blob))
    contents = _read_blobs([blob for _, _, blob in selected], cwd) if selected else {}
    if contents is None:
        return AttributionSet(
            SOURCE_GIT_AI, rev_range, units_read=len(commits), units_with_data=len(noted),
            read_error="Could not read the git-ai notes in refs/notes/ai.",
        )
    items: list[Attribution] = []
    for sha, stamp, blob in selected:
        data = contents.get(blob)
        try:
            if data is None:
                raise _Malformed("note blob missing")
            items.extend(parse_git_ai_note(data.decode("utf-8", "replace"), sha, stamp))
        except ValueError:
            malformed += 1
    return AttributionSet(
        SOURCE_GIT_AI, rev_range, tuple(items), len(commits), len(noted), malformed, truncated,
    )


# ---------------------------------------------------------------------------
# Agent Trace records
# ---------------------------------------------------------------------------

def _timestamp(value: Any) -> float:
    match = _TIMESTAMP_RE.match(value) if isinstance(value, str) else None
    if not match:
        raise _Malformed("timestamp is not RFC 3339")
    day, clock, fraction, zone = match.groups()
    try:
        moment = datetime.strptime(f"{day}T{clock}", "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        raise _Malformed("timestamp is not RFC 3339") from None
    offset = 0
    if zone not in ("Z", "z"):
        hours, minutes = int(zone[1:3]), int(zone[4:6])
        if hours > 23 or minutes > 59:
            raise _Malformed("timestamp offset out of range")
        offset = (1 if zone[0] == "+" else -1) * (hours * 3600 + minutes * 60)
    return moment.replace(tzinfo=timezone.utc).timestamp() - offset + float(fraction or 0)


def _contributor(value: Any, default: tuple[str, str]) -> tuple[str, str]:
    """Return ``(type, model_id)``. A range that names another type does not
    keep the conversation's model."""
    if value is None:
        return default
    contributor = _object(value, optional=False)
    kind = _string(contributor.get("type"), default=default[0])
    kind = kind if kind in CONTRIBUTORS else "unknown"
    inherited = default[1] if kind == default[0] else ""
    return kind, _string(contributor.get("model_id"), default=inherited)


def parse_agent_trace_record(record: Any) -> list[Attribution]:
    """Parse one Agent Trace ``TraceRecord``. Raise ValueError when malformed."""
    record = _object(record, optional=False)
    version = record.get("version")
    if not isinstance(version, str) or not _RECORD_VERSION_RE.match(version):
        raise _Malformed("unsupported version")
    record_id = _string(record.get("id")).strip()
    if not record_id or len(record_id) > 256:
        raise _Malformed("bad id")
    written_at = _timestamp(record.get("timestamp"))
    files = record.get("files")
    if not isinstance(files, list):
        raise _Malformed("files is not a list")
    vcs = _object(record.get("vcs"))
    _string(vcs.get("type"))
    revision = _string(vcs.get("revision")).strip() or f"record:{record_id}"
    tool = _string(_object(record.get("tool")).get("name"))
    _object(record.get("metadata"))

    items: list[Attribution] = []
    for entry in files:
        entry = _object(entry, optional=False)
        path = safe_path(entry.get("path"))
        conversations = entry.get("conversations")
        if not isinstance(conversations, list):
            raise _Malformed("conversations is not a list")
        for conversation in conversations:
            conversation = _object(conversation, optional=False)
            url = _string(conversation.get("url"))
            default = _contributor(conversation.get("contributor"), ("unknown", ""))
            related = conversation.get("related")
            if related is not None and not isinstance(related, list):
                raise _Malformed("related is not a list")
            ranges = conversation.get("ranges")
            if not isinstance(ranges, list):
                raise _Malformed("ranges is not a list")
            spans: dict[tuple[str, str], list[tuple[int, int]]] = {}
            for span in ranges:
                span = _object(span, optional=False)
                line_range = _line_range(span.get("start_line"), span.get("end_line"))
                _string(span.get("content_hash"))
                key = _contributor(span.get("contributor"), default)
                spans.setdefault(key, []).append(line_range)
            for (kind, model), found in spans.items():
                items.append(Attribution(
                    revision, path, kind, url, tool, model,
                    tuple(merge_ranges(found)), written_at,
                ))
    return items


def read_agent_trace_records(path: str) -> AttributionSet:
    """Read Agent Trace records: one JSON record, a JSON array, or JSON Lines."""
    subject = inert(Path(path).name)
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_RECORDS_BYTES + 1)
    except OSError:
        return AttributionSet(
            SOURCE_AGENT_TRACE, subject, read_error="Could not read the records file.",
        )
    if len(data) > MAX_RECORDS_BYTES:
        return AttributionSet(
            SOURCE_AGENT_TRACE, subject,
            read_error=(
                f"The records file is larger than {MAX_RECORDS_BYTES >> 20} MiB, "
                "so it was not read."
            ),
        )
    text = data.decode("utf-8", "replace").removeprefix("\ufeff")
    payloads: list[Any] = []
    bad_lines = 0
    try:
        whole = _loads(text)
    except _Malformed:
        for line in split_lf_lines(text):
            if not line.strip():
                continue
            try:
                payloads.append(_loads(line))
            except _Malformed:
                bad_lines += 1
    else:
        payloads = whole if isinstance(whole, list) else [whole]
    items: list[Attribution] = []
    malformed = bad_lines
    for payload in payloads:
        try:
            items.extend(parse_agent_trace_record(payload))
        except ValueError:
            malformed += 1
    seen = len(payloads) + bad_lines
    return AttributionSet(SOURCE_AGENT_TRACE, subject, tuple(items), seen, seen, malformed)


# ---------------------------------------------------------------------------
# Signals and facts
# ---------------------------------------------------------------------------

def _line_summary(totals: dict[str, int]) -> str:
    files = totals["files"]
    return (
        f"Lines: {totals['ai_lines']} AI, {totals['mixed_lines']} mixed, "
        f"{totals['human_lines']} human, {totals['unknown_lines']} unknown. "
        f"{_plural(files, 'file')} {'has' if files == 1 else 'have'} agent lines"
    )


def attribution_facts(
    attr: AttributionSet, captured: Iterable[str] | None = None
) -> dict[str, Any]:
    """Counts for JSON output. With *captured*, lines from those conversations
    move to ``already_captured_lines``."""
    totals = attr.totals(captured or ())
    unit = "commits" if attr.source == SOURCE_GIT_AI else "records"
    facts: dict[str, Any] = {f"{unit}_read": attr.units_read}
    if attr.source == SOURCE_GIT_AI:
        facts["commits_with_notes"] = attr.units_with_data
    facts.update({
        "ai_lines": totals["ai_lines"],
        "mixed_lines": totals["mixed_lines"],
        "human_lines": totals["human_lines"],
        "unknown_lines": totals["unknown_lines"],
        **({"already_captured_lines": totals["already_captured_lines"]}
           if captured is not None else {}),
        "files": totals["files"],
        "tools": attr.tools(),
        "models": attr.models(),
        "malformed": attr.malformed,
        "truncated": attr.truncated,
    })
    return facts


def attribution_signal(attr: AttributionSet) -> ExternalSignal | None:
    """Return one signal for the set, or None when there is nothing to say.

    A git-ai range that cannot be read or has no commits gives None: the
    commit trailer signal already reports it.
    """
    git_ai = attr.source == SOURCE_GIT_AI
    if git_ai and (attr.read_error == RANGE_UNREADABLE or not attr.units_read):
        return None
    facts = attribution_facts(attr)
    what = "git-ai note" if git_ai else "Agent Trace record"
    if attr.read_error or attr.all_malformed:
        facts["read_error"] = True
        detail = attr.read_error or (
            f"Every {what} was malformed, so none was used "
            f"({_plural(attr.malformed, 'malformed ' + what)})."
        )
        return ExternalSignal(attr.source, "inconclusive", "low", detail, attr.subject, facts)
    if git_ai:
        verb = "has" if attr.units_with_data == 1 else "have"
        read = f"{attr.units_with_data} of {_plural(attr.units_read, 'commit')} {verb} a note"
        if attr.truncated:
            read += f" (capped at {MAX_COMMITS} commits or {MAX_NOTES_BYTES >> 20} MiB of notes)"
    else:
        read = f"{_plural(attr.units_read, 'record')} read"
    skipped = (
        f" {_plural(attr.malformed, 'malformed ' + what)} skipped." if attr.malformed else ""
    )
    weaker = attr.truncated or attr.malformed
    if git_ai and not attr.units_with_data:
        return ExternalSignal(
            attr.source, "missing", "medium" if weaker else "high",
            f"No git-ai note on any commit in the range; {read}.", attr.subject, facts,
        )
    if not attr.units_read:
        return ExternalSignal(
            attr.source, "missing", "high", "No Agent Trace records in the file.",
            attr.subject, facts,
        )
    summary = _line_summary(attr.totals())
    tools = facts["tools"]
    named = f" Tools: {', '.join(tools)}." if tools else ""
    if not facts["ai_lines"] and not facts["mixed_lines"]:
        return ExternalSignal(
            attr.source, "missing", "medium" if weaker else "high",
            f"No line is attributed to an agent. {summary}; {read}.{skipped}",
            attr.subject, facts,
        )
    return ExternalSignal(
        attr.source, "present", "medium",
        f"{summary}; {read}.{named}{skipped} Self-reported by the tool that wrote them; "
        "line numbers are per commit or record.",
        attr.subject, facts,
    )


def read_attributions(
    rev_range: str = "", records: str = "", *, cwd: str | None = None
) -> list[AttributionSet]:
    """Read every requested source. A clone without ``refs/notes/ai`` gives no
    git-ai set."""
    sets: list[AttributionSet] = []
    if rev_range:
        notes = read_git_ai_notes(rev_range, cwd)
        if notes is not None:
            sets.append(notes)
    if records:
        sets.append(read_agent_trace_records(records))
    return sets


def scope_facts(
    sets: Sequence[AttributionSet],
    captured: Iterable[str],
    written: Sequence[str],
    same_file: Callable[[str, str], bool],
) -> dict[str, Any] | None:
    """Compare attributed paths with the files linked sessions wrote.

    ``not_captured`` lists repository-relative paths with agent lines from a
    conversation no linked session captured, that no linked session wrote.
    """
    ids = list(captured)
    sources: list[dict[str, Any]] = []
    missing: set[str] = set()
    for attr in sets:
        if attr.unreadable:
            continue
        files = attr.files(ids)
        agent_files = [item for item in files if item.agent_lines]
        sources.append({
            "source": attr.source,
            "files": len(agent_files),
            "ai_lines": sum(item.ai_lines for item in files),
            "mixed_lines": sum(item.mixed_lines for item in files),
            "human_lines": sum(item.human_lines for item in files),
            "already_captured_lines": sum(item.already_captured_lines for item in files),
        })
        for item in agent_files:
            if not any(same_file(item.path, path) for path in written):
                missing.add(item.path)
    if not sources:
        return None
    return {"graded": False, "sources": sources, "not_captured": sorted(missing)}


__all__ = [
    "AGENT_CONTRIBUTORS",
    "Attribution",
    "AttributionSet",
    "CONTRIBUTORS",
    "FileAttribution",
    "MAX_LINE",
    "MAX_NOTE_BYTES",
    "MAX_NOTES_BYTES",
    "MAX_RECORDS_BYTES",
    "NOTES_FETCH",
    "NOTES_REF",
    "attribution_facts",
    "attribution_signal",
    "count_lines",
    "merge_ranges",
    "notes_ref_exists",
    "parse_agent_trace_record",
    "parse_git_ai_note",
    "read_agent_trace_records",
    "read_attributions",
    "read_git_ai_notes",
    "safe_path",
    "scope_facts",
    "subtract_ranges",
]
