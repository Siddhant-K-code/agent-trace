"""Trace storage.

Traces are stored as directories:
  .agent-traces/
    .gitignore        # "*": keeps the whole store out of git
    <session-id>/
      meta.json       # session metadata
      events.ndjson   # newline-delimited JSON events

  With workspace isolation:
  .agent-traces/
    workspaces/
      <workspace-id>/
        <session-id>/
          meta.json
          events.ndjson

NDJSON is append-only during capture. Assigning a tenant to an already-active
session performs one atomic rewrite and rebuilds its hash chain. No database.
No dependencies. Just files.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import stat
import sys
import threading
import time
import unicodedata
import uuid
from array import array
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import BinaryIO, NamedTuple

from .fileutil import fsync_directory as _fsync_directory
from .fileutil import lock_descriptor as _lock_descriptor
from .fileutil import open_regular_file as _open_regular_file
from .fileutil import open_regular_file_for_append as _open_regular_file_for_append
from .fileutil import split_lf_lines as _split_lf_lines
from .fileutil import unlock_descriptor as _unlock_descriptor
from .fileutil import write_atomic as _write_atomic
from .models import (
    MAX_EVENT_DEPTH,
    EventType,
    SessionMeta,
    TraceEvent,
    event_nests_too_deep,
    extra_fields,
    usable_time,
)
from .redact import redact_data_with_status, redaction_enabled

DEFAULT_TRACE_DIR = ".agent-traces"
TRACE_DIR_ENV = "AGENT_TRACE_DIR"


def default_trace_dir() -> str:
    """Return the trace store used when no directory is given explicitly.

    ``$AGENT_TRACE_DIR`` wins when it is set to a non-empty value; an empty
    value is treated as unset. Relative values are returned unchanged, so
    they resolve against the current working directory. Read on every call
    so hook writers and CLI readers agree on the same store.
    """
    return os.environ.get(TRACE_DIR_ENV) or DEFAULT_TRACE_DIR


def resolve_trace_dir(trace_dir: str | Path | None) -> str | Path:
    """Return ``trace_dir`` when given, else :func:`default_trace_dir`.

    Only ``None`` means "not given": any explicit value, including ``""``,
    wins over ``$AGENT_TRACE_DIR``. The env is read at call time, not import.
    """
    return default_trace_dir() if trace_dir is None else trace_dir


# Env var for workspace isolation — sessions are stored under
# .agent-traces/workspaces/<workspace-id>/ when this is set.
_WORKSPACE_ENV = "AGENT_STRACE_WORKSPACE"
_TENANT_ENV = "AGENT_STRACE_TENANT_ID"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TENANT_ADMIN_AUXILIARY_DIRS = {
    ".approvals",
    ".tenant-journal",
    "checkpoints",
    "datasets",
}


def _has_control_character(value: str) -> bool:
    return any(unicodedata.category(char) == "Cc" for char in value)


def validate_tenant_id(tenant_id: object) -> str:
    """Return a normalised tenant ID or raise ``ValueError``.

    Tenant IDs are data tags rather than paths, but rejecting control
    characters prevents terminal/log injection and a modest length limit
    keeps exported attributes bounded.
    """
    if not isinstance(tenant_id, str):
        raise ValueError("tenant ID must be a string")
    value = tenant_id.strip()
    if not value:
        raise ValueError("tenant ID cannot be empty")
    if len(value) > 256:
        raise ValueError("tenant ID cannot exceed 256 characters")
    if _has_control_character(value):
        raise ValueError("tenant ID cannot contain control characters")
    return value


def validate_optional_tenant_id(tenant_id: object) -> str:
    """Return an empty or normalised tenant ID, rejecting non-strings."""
    if not isinstance(tenant_id, str):
        raise ValueError("tenant ID must be a string")
    if tenant_id == "":
        return ""
    return validate_tenant_id(tenant_id)


def validate_session_id(session_id: str) -> str:
    """Validate an opaque session identifier before any path construction."""
    value = str(session_id)
    if not _SAFE_ID_RE.fullmatch(value) or value in {".", ".."}:
        raise ValueError(
            "session ID must be 1-128 ASCII letters, digits, dots, underscores, or hyphens"
        )
    return value


def validate_stored_id(value: str, kind: str = "stored identifier") -> str:
    """Validate a containment-safe legacy directory basename.

    Historical stores may contain spaces, Unicode, or identifiers longer than
    the current external-ingress limit. Those names remain readable as long as
    they are one safe path component and contain no control characters.
    """
    value = str(value)
    if (
        not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or _has_control_character(value)
    ):
        raise ValueError(f"invalid {kind}")
    return value


class InvalidSessionIDError(ValueError):
    """A session ID or prefix cannot name a session directory.

    It is empty, ``.`` or ``..``, or holds ``/``, ``\\`` or a control
    character. The message shows the value with repr(), so a control
    character never reaches a terminal. It is a ValueError, and the CLI
    prints it the same way as AmbiguousSessionPrefixError.
    """

    def __init__(self, value: str) -> None:
        super().__init__(f"invalid session ID or prefix: {value!r}")
        self.value = value


def validate_session_argument(value: object) -> str:
    """Return ``value`` as a session ID or prefix, or raise InvalidSessionIDError."""
    value = str(value)
    try:
        return validate_stored_id(value, "stored session ID")
    except ValueError:
        raise InvalidSessionIDError(value) from None


def validate_workspace_id(workspace_id: str) -> str:
    """Validate a workspace directory identifier."""
    value = str(workspace_id)
    if not _SAFE_ID_RE.fullmatch(value) or value in {".", ".."}:
        raise ValueError(
            "workspace ID must be 1-128 ASCII letters, digits, dots, underscores, or hyphens"
        )
    return value


def _validate_meta_ids(meta: SessionMeta, *, strict_session: bool = False) -> None:
    validator = validate_session_id if strict_session else validate_stored_id
    meta.session_id = validator(meta.session_id)
    if meta.parent_session_id:
        meta.parent_session_id = validate_stored_id(
            meta.parent_session_id, "stored parent session ID"
        )


class CorruptSessionMetaError(ValueError):
    """A session's meta.json cannot be read as its metadata.

    It is a ValueError, so readers that skip or refuse corrupt sessions
    handle it as before. The CLI and the collector print its message, which
    names the session but no file content, instead of a traceback.
    """

    def __init__(self, session_id: str, reason: object) -> None:
        super().__init__(f"session {session_id} has a corrupt meta.json: {reason}")
        self.session_id = session_id
        self.reason = str(reason)


_AMBIGUOUS_NAMED = 5


class AmbiguousSessionPrefixError(ValueError):
    """A session ID prefix matches two or more sessions.

    ``matches`` holds the matching IDs in sorted order. The message names at
    most five of them. It is a ValueError, like CorruptSessionMetaError, and
    the CLI and the collector print it the same way.
    """

    def __init__(self, prefix: str, matches: Iterable[str]) -> None:
        self.prefix = prefix
        self.matches = sorted(matches)
        named = ", ".join(self.matches[:_AMBIGUOUS_NAMED])
        more = len(self.matches) - _AMBIGUOUS_NAMED
        if more > 0:
            named += f" and {more} more"
        super().__init__(
            f"session ID prefix {prefix} matches {len(self.matches)} sessions: {named}"
        )


def _read_meta_file(path: Path, session_id: str) -> SessionMeta:
    """Parse the meta.json at ``path``, or raise CorruptSessionMetaError.

    A missing or unreadable file raises OSError, as before. So does a path
    that is not a regular file when it is opened: the open does not wait
    for a writer.
    """
    try:
        with open(_open_regular_file(path)) as handle:
            return SessionMeta.from_json(handle.read())
    except ValueError as exc:
        raise CorruptSessionMetaError(session_id, exc) from exc


def _carry_parent_link(meta: SessionMeta, existing: SessionMeta) -> bool:
    """Copy ``existing``'s parent link onto ``meta`` where ``meta`` lacks it.

    Returns True when ``meta`` changed. A different parent already on ``meta``
    is left alone so the caller's own checks still reject it.
    """
    if not existing.parent_session_id:
        return False
    if not meta.parent_session_id:
        meta.parent_session_id = existing.parent_session_id
        meta.parent_event_id = existing.parent_event_id
        meta.depth = existing.depth
        return True
    if meta.parent_session_id != existing.parent_session_id:
        return False
    changed = False
    if not meta.parent_event_id and existing.parent_event_id:
        meta.parent_event_id = existing.parent_event_id
        changed = True
    if not meta.depth and existing.depth:
        meta.depth = existing.depth
        changed = True
    return changed


def _depth_below(parent_depth: object) -> int:
    """Return the depth of a child of a session at ``parent_depth``.

    Stored meta can hold any JSON value as its depth. One that is not a
    non-negative integer counts as 0.
    """
    if not isinstance(parent_depth, int) or isinstance(parent_depth, bool) or parent_depth < 0:
        parent_depth = 0
    return parent_depth + 1


def _newest_first_key(meta: SessionMeta) -> tuple[float, str]:
    """Sort key for listing sessions newest first.

    Stored meta can hold any JSON value as its started_at. One that is not a
    usable time sorts as 0, so it lists last instead of breaking the sort.
    """
    started = usable_time(meta.started_at)
    return (0.0 if started is None else started, meta.session_id)


class RefusedSessionError(ValueError):
    """The store refuses to read a session.

    The message names the session by its directory ID. It never holds an ID or
    a value from the session's files, which may belong to another session or
    tenant. ``reason`` is the message without the session, for a caller that
    names the session itself.
    """

    def __init__(self, session_id: str, reason: str) -> None:
        super().__init__(f"cannot read session {session_id}: {reason}")
        self.session_id = session_id
        self.reason = reason


class SessionMismatchError(RefusedSessionError):
    """An event names another session or another tenant."""


class UnreadableEventLineError(RefusedSessionError):
    """A line of events.ndjson is not an event the store can read."""


class TenantMismatchError(ValueError):
    """An event to append has a tenant ID other than its session's.

    It is a ValueError, so a caller that refuses the event handles it as
    before. The collector reports it with its own refusal code.
    """


def refusal_reason(exc: BaseException) -> str:
    """Return the message of ``exc``, without the session if it is a refusal."""
    if isinstance(exc, CorruptSessionMetaError):
        return f"corrupt meta.json: {exc.reason}"
    if isinstance(exc, RefusedSessionError):
        return exc.reason
    return str(exc)


_EVENT_TYPE_VALUES = frozenset(event_type.value for event_type in EventType)


def _json_type_phrase(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    return "an array"


# Text decoded with errors="surrogateescape" holds each byte that is not UTF-8
# as one code point from U+DC80 to U+DCFF. Strict UTF-8 never decodes to those
# code points, and a JSON escape such as \udcff stays six ASCII characters.
_NOT_UTF8 = re.compile("[\udc80-\udcff]")


def is_not_utf8(text: str) -> bool:
    """Return whether text decoded with errors="surrogateescape" was not UTF-8."""
    return not text.isascii() and _NOT_UTF8.search(text) is not None


def refuse_lines_not_utf8(session_id: str, text: str) -> None:
    """Raise UnreadableEventLineError when a line of events.ndjson is not UTF-8.

    For code that reads events.ndjson without load_events. ``text`` is the file
    decoded with errors="surrogateescape". The message is the one load_events
    gives when no event names another session or tenant.
    """
    if not is_not_utf8(text):
        return
    unreadable = []
    for line_number, line in _event_lines(text.replace("\r\n", "\n").replace("\r", "\n")):
        _record, problem = _read_event_record(line)
        if problem:
            unreadable.append((line_number, problem))
    raise UnreadableEventLineError(session_id, unreadable_lines_reason(unreadable))


def _event_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield the number and text of each line load_events reads.

    ``text`` has LF line endings. Empty lines, and blank lines at the start
    and the end, are skipped.
    """
    # Leading blank lines are stripped below but still count as lines.
    line_number = text.count("\n", 0, len(text) - len(text.lstrip()))
    for line in _split_lf_lines(text.strip()):
        line_number += 1
        if line:
            yield line_number, line


def _read_event_record(line: str) -> tuple[dict, str]:
    """Return the decoded event line, or a phrase that says why it is unreadable.

    The phrase never quotes the line, its event_type or the decoder message.
    """
    # json.loads accepts the code points that stand for bytes that are not UTF-8.
    if is_not_utf8(line):
        return {}, "is not valid UTF-8"
    try:
        record = json.loads(line)
    except RecursionError:
        return {}, "is nested too deeply"
    except json.JSONDecodeError:
        return {}, "is not valid JSON"
    except ValueError:
        # json.loads raises a plain ValueError for an integer with more
        # digits than int() accepts.
        return {}, "has a number with too many digits"
    # Parsed, but deeper than to_json and the exporters can recurse.
    if event_nests_too_deep(record):
        return {}, "is nested too deeply"
    if not isinstance(record, dict):
        return {}, f"is {_json_type_phrase(record)}, not an object"
    if "event_type" not in record:
        return {}, "has no event_type"
    event_type = record["event_type"]
    if not isinstance(event_type, str) or event_type not in _EVENT_TYPE_VALUES:
        return {}, "has an unknown event_type"
    return record, ""


def unreadable_lines_reason(unreadable: list[tuple[int, str]]) -> str:
    """Return the reason UnreadableEventLineError gives for these (line number, phrase) pairs."""
    line_number, problem = unreadable[0]
    reason = f"line {line_number} of events.ndjson {problem}"
    others = len(unreadable) - 1
    if others == 1:
        reason += "; 1 more line is unreadable"
    elif others:
        reason += f"; {others} more lines are unreadable"
    return reason


def _refuse_non_finite_timestamp(event: TraceEvent) -> None:
    """Raise ValueError when the event timestamp is a NaN or infinite float.

    to_json would write it as null, which readers do not take as a time.
    """
    if isinstance(event.timestamp, float) and not math.isfinite(event.timestamp):
        raise ValueError("event timestamp must be a finite number")


_PUBLISH_MARKER = ".publish.json"


def _discard_interrupted_publish(meta_path: Path, events_path: Path, marker_path: Path) -> bool:
    """Undo what a killed ``publish_session`` left; return False if other data is there.

    The caller holds the store lock. The marker records the size and digest
    of the event stream that call wrote. A stream that differs holds events
    a hook appended since, and is left as it is, marker included.
    """
    if not meta_path.exists():
        try:
            record = json.loads(marker_path.read_text(encoding="utf-8"))
            size, digest = record["events_bytes"], record["events_sha256"]
        except (OSError, ValueError, KeyError, TypeError):
            return False
        if events_path.exists() and events_path.stat().st_size:
            if events_path.stat().st_size != size:
                return False
            if hashlib.sha256(events_path.read_bytes()).hexdigest() != digest:
                return False
            os.truncate(events_path, 0)
    # With meta.json in place, the call that left the marker wrote the session whole.
    with contextlib.suppress(OSError):
        marker_path.unlink()
    return True


def _refuse_unwritable_event(event: TraceEvent) -> None:
    """Raise ValueError for an event the store would write but not read back.

    The depth is checked before redaction, which recurses too.
    """
    _refuse_non_finite_timestamp(event)
    if event.nests_too_deep():
        raise ValueError(f"event nests more than {MAX_EVENT_DEPTH} levels")


def _lock_file(file_obj) -> None:
    """Exclusive lock shared by event append and tenant tagging.

    Uses ``flock`` on POSIX and ``msvcrt.locking`` on Windows (see
    ``fileutil.lock_descriptor``). Filesystems that cannot lock fall back to
    running unlocked.
    """
    _lock_descriptor(file_obj.fileno(), description=getattr(file_obj, "name", "file"))


def _unlock_file(file_obj) -> None:
    _unlock_descriptor(file_obj.fileno())


_GITIGNORE_NAME = ".gitignore"
_GITIGNORE_CONTENT = (
    "# Created by agent-strace: traces may contain prompts and tool output.\n"
    "*\n"
)


def ensure_trace_dir_gitignore(directory: str | Path) -> None:
    """Make an existing trace directory ignore itself in git.

    Writes ``<directory>/.gitignore`` containing ``*`` (the same approach as
    ``.pytest_cache``) unless a ``.gitignore`` already exists. The directory
    is never created, an existing file is never modified, and filesystem
    errors are swallowed so read-only stores keep working.
    """
    path = Path(directory)
    target = path / _GITIGNORE_NAME
    try:
        if os.path.lexists(target):
            return
        if path.is_symlink() or not path.is_dir():
            return
        # A misconfigured trace dir that is a repository root, or the working
        # directory or one of its parents, must not have its tree ignored.
        if os.path.lexists(path / ".git"):
            return
        resolved = path.resolve()
        cwd = Path.cwd().resolve()
        if resolved == cwd or resolved in cwd.parents:
            return
        descriptor = os.open(
            target,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o644,
        )
    except OSError:
        return
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as gitignore:
            gitignore.write(_GITIGNORE_CONTENT)
    except OSError:
        # Do not leave an empty file that would block a later retry.
        try:
            target.unlink()
        except OSError:
            pass


@contextlib.contextmanager
def _store_write_lock(base_dir: Path, storage_root: Path | None = None):
    """Serialise event append and atomic session retag operations."""
    base_dir.mkdir(parents=True, exist_ok=True)
    ensure_trace_dir_gitignore(base_dir if storage_root is None else storage_root)
    lock_path = base_dir / ".store.lock"
    if lock_path.is_symlink() or (lock_path.exists() and not lock_path.is_file()):
        raise ValueError("unsafe trace store lock path")
    if lock_path.resolve(strict=False).parent != base_dir.resolve():
        raise ValueError("trace store lock path escapes the store")
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        _lock_file(lock_file)
        try:
            yield
        finally:
            _unlock_file(lock_file)


# ---------------------------------------------------------------------------
# What a session's event stream holds, read once and then as it grows
# ---------------------------------------------------------------------------

# The largest seq the store counts: the largest integer that a JSON number
# holds exactly in every language, 2^53 - 1.
MAX_SEQ = 2**53 - 1

# EventIndex compares this many bytes before the point where it stopped
# reading, so a stream that changed there is read again from the start.
_INDEX_CHECK_BYTES = 4096

# A read keeps each seq lower than the highest so far and merges them into the
# runs once it holds this many, or as many as there are runs if that is more.
# A merge walks every run, so waiting for as many values as runs keeps the
# work of all merges linear in the lines: a stream stored in falling order
# costs a few merges, not a move of every run per line or a walk of every run
# per fixed batch.
_MERGE_BATCH = 65536

# _SeqRuns.update inserts fewer values than this one at a time: moving the
# runs takes less time than a merge, which walks them in Python.
_FEW_VALUES = 256


def stored_seq(value: object) -> int | None:
    """Return ``value`` if it is a usable ``seq``, else None.

    A usable seq is a JSON integer from 1 to MAX_SEQ. A bool, a float such
    as ``2.0``, a string and null are not.
    """
    if type(value) is int and 1 <= value <= MAX_SEQ:
        return value
    return None


class _SeqRuns:
    """A set of seq values, kept as sorted runs of consecutive values.

    A client numbers a session's lines 1, 2, 3 and so on, so its seqs are
    usually one run. The set takes 16 bytes per run, not per value, and
    ``starts[i]`` to ``ends[i]`` is run i. No two runs touch.
    """

    __slots__ = ("starts", "ends")

    def __init__(self) -> None:
        self.starts = array("q")
        self.ends = array("q")

    def __len__(self) -> int:
        """Return the number of runs."""
        return len(self.starts)

    def __contains__(self, seq: int) -> bool:
        i = bisect_right(self.starts, seq) - 1
        return i >= 0 and seq <= self.ends[i]

    @property
    def highest(self) -> int:
        """Return the largest value, or 0 for an empty set."""
        return self.ends[-1] if self.ends else 0

    def add(self, seq: int) -> None:
        # Run i is the first that starts after seq; run i - 1 may hold it.
        i = bisect_right(self.starts, seq)
        if i and seq <= self.ends[i - 1]:
            return
        joins_left = i > 0 and self.ends[i - 1] == seq - 1
        joins_right = i < len(self.starts) and self.starts[i] == seq + 1
        if joins_left and joins_right:
            self.ends[i - 1] = self.ends[i]
            del self.starts[i]
            del self.ends[i]
        elif joins_left:
            self.ends[i - 1] = seq
        elif joins_right:
            self.starts[i] = seq
        else:
            self.starts.insert(i, seq)
            self.ends.insert(i, seq)

    def update(self, values: list[int]) -> None:
        """Add *values*, in any order, in time linear in the runs and the values.

        add() moves every run after the one it inserts, so adding a long
        falling sequence one value at a time takes quadratic time.
        """
        if len(values) < _FEW_VALUES:
            for seq in values:
                self.add(seq)
            return
        starts, ends = array("q"), array("q")

        def push(low: int, high: int) -> None:
            if ends and low <= ends[-1] + 1:
                ends[-1] = max(ends[-1], high)
            else:
                starts.append(low)
                ends.append(high)

        old = 0
        for seq in sorted(values):
            while old < len(self.starts) and self.starts[old] <= seq:
                push(self.starts[old], self.ends[old])
                old += 1
            push(seq, seq)
        for rest in range(old, len(self.starts)):
            push(self.starts[rest], self.ends[rest])
        self.starts, self.ends = starts, ends


def _line_facts(raw: bytes) -> tuple[str, bool, bool, int, tuple[int, ...]]:
    """Return what one line of events.ndjson, without its LF, tells the index.

    The facts are, in order: the text append_event hashes when the line is
    the last one, whether the line holds more than whitespace, whether it is
    not UTF-8, how many events load_events reads in it, and their usable seqs.
    """
    line = raw.decode("utf-8", "surrogateescape")
    readable = 0
    seqs: list[int] = []
    # load_events reads with universal newlines, so a CR ends a line there
    # too; JSON never holds a raw CR in a string. It strips the whole text,
    # so the first and the last line lose whitespace that JSON does not
    # allow, such as U+2028. A line in between keeps it and is unreadable,
    # and then load_events reads no line of the session. Stripping each line
    # gives the count that load_events reads whenever it reads the session.
    for piece in line.split("\r"):
        stripped = piece.strip()
        if not stripped:
            continue
        record, problem = _read_event_record(stripped)
        if not problem:
            readable += 1
            seq = stored_seq(record.get("seq"))
            if seq is not None:
                seqs.append(seq)
    return line.rstrip("\r"), bool(line.strip()), is_not_utf8(line), readable, tuple(seqs)


def _line_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


class _Tail(NamedTuple):
    """The facts of a last line that has no LF yet, as _line_facts gives them."""

    digest: str  # sha256 of the text append_event hashes, "" for none
    has_text: bool
    not_utf8: bool
    readable: int  # events load_events reads in it
    seqs: tuple[int, ...]  # their usable seq values


class StreamIndex:
    """What EventIndex knows of one events.ndjson.

    The lines up to ``done``, the offset after the last LF read, are
    counted. A last line without an LF, which a writer may still be writing,
    is the tail: it counts until the stream grows, and is then read again.
    """

    __slots__ = (
        "ident", "size", "stamp", "done", "check", "count", "seqs",
        "last_digest", "has_text", "not_utf8", "tail",
    )

    def __init__(self, ident: tuple[int, int] | None = None) -> None:
        self.ident = ident  # (st_dev, st_ino) of the file read
        self.size = -1  # bytes read, the tail included; -1 before any read
        self.stamp = (-1, -1)  # (st_mtime_ns, st_ctime_ns) when read
        self.done = 0
        self.check = b""  # digest of the _INDEX_CHECK_BYTES before done
        self.count = 0  # events load_events reads before done
        self.seqs = _SeqRuns()  # their usable seq values
        self.last_digest = ""  # sha256 of the last line before done with text
        self.has_text = False  # a line before done holds more than whitespace
        self.not_utf8 = False  # a line before done is not UTF-8
        self.tail: _Tail | None = None

    @property
    def event_count(self) -> int:
        """Return the number of events load_events reads from the stream."""
        return self.count + (self.tail.readable if self.tail is not None else 0)

    @property
    def max_seq(self) -> int:
        """Return the highest usable seq of a line that reads as an event, or 0."""
        tail_seqs = self.tail.seqs if self.tail is not None else ()
        return max((self.seqs.highest, *tail_seqs))

    @property
    def has_bytes_not_utf8(self) -> bool:
        """Return True when a line is not UTF-8, which append_event refuses."""
        return self.not_utf8 or (self.tail is not None and self.tail.not_utf8)

    @property
    def prev_hash(self) -> str:
        """Return the prev_hash that append_event gives an event appended now.

        It is the one append_event computes from the whole stream: the
        sha256 of the last line that holds more than CRs, without its
        trailing CRs, or "" when the stream is only whitespace. A stream
        that is not UTF-8 has none; append_event refuses it.
        """
        tail = self.tail
        if tail is not None and tail.digest:
            digest = tail.digest
        else:
            digest = self.last_digest
        has_text = self.has_text or (tail is not None and tail.has_text)
        return digest if has_text else ""

    def holds(self, seq: int) -> bool:
        """Return True when a line that reads as an event has this seq."""
        return seq in self.seqs or (self.tail is not None and seq in self.tail.seqs)

    def _check_digest(self, handle: BinaryIO) -> bytes:
        start = max(0, self.done - _INDEX_CHECK_BYTES)
        handle.seek(start)
        return hashlib.sha256(handle.read(self.done - start)).digest()

    def continues(self, handle: BinaryIO, info: os.stat_result) -> bool:
        """Return True when the file still holds the bytes this index read.

        The same file grew, or did not change at all. Another file at the
        path, such as one an atomic rewrite put there, a shorter file, a
        file of the same size that was written since, as its mtime or ctime
        shows, or a change in the bytes just before ``done`` returns False.
        """
        if (info.st_dev, info.st_ino) != self.ident:
            return False
        if info.st_size == self.size:
            # A tool that rewrites in place and puts the mtime back, such as
            # cp -p, touch -r or rsync -t --inplace, still moves the ctime:
            # POSIX sets it on every write and on utime. On Windows
            # st_ctime_ns is the creation time, so only the mtime counts.
            return (info.st_mtime_ns, info.st_ctime_ns) == self.stamp
        if info.st_size < self.size:
            return False
        return self._check_digest(handle) == self.check

    def read_on(self, handle: BinaryIO, info: os.stat_result) -> None:
        """Read the bytes after ``done``, which ``continues`` approved."""
        if info.st_size == self.size and (info.st_mtime_ns, info.st_ctime_ns) == self.stamp:
            return
        handle.seek(self.done)
        last_text = None
        tail = b""
        lower: list[int] = []  # seqs below the highest, merged in batches
        for raw in handle:
            if not raw.endswith(b"\n"):
                tail = raw
                break
            self.done += len(raw)
            text, has_text, not_utf8, readable, seqs = _line_facts(raw[:-1])
            if text:
                last_text = text
            self.has_text = self.has_text or has_text
            self.not_utf8 = self.not_utf8 or not_utf8
            self.count += readable
            for seq in seqs:
                if seq > self.seqs.highest:
                    self.seqs.add(seq)
                else:
                    lower.append(seq)
                    if len(lower) >= max(_MERGE_BATCH, len(self.seqs)):
                        self.seqs.update(lower)
                        lower = []
        self.seqs.update(lower)
        if last_text is not None:
            self.last_digest = _line_digest(last_text)
        self.tail = None
        if tail:
            text, has_text, not_utf8, readable, seqs = _line_facts(tail)
            self.tail = _Tail(
                _line_digest(text) if text else "", has_text, not_utf8, readable, seqs
            )
        self.size = self.done + len(tail)
        self.stamp = (info.st_mtime_ns, info.st_ctime_ns)
        self.check = self._check_digest(handle)


class EventIndex:
    """The event counts and seq values of session streams, kept between reads.

    The collector asks it, for one events.ndjson, how many lines read as
    events, which seq values they hold, and the prev_hash of the next line.
    The first read of a stream reads all of it. A later read reads only the
    bytes appended since, unless the file was replaced, got shorter, kept
    its size but was written since, as its mtime or ctime shows, or changed
    in the bytes before the point where the last read stopped; then it reads
    the whole file again. So a program that writes the store, such
    as a hook or ``agent-strace tenant``, never leaves it stale, and nothing
    is stored besides events.ndjson.

    At most *max_sessions* streams, holding at most *max_runs* runs of
    consecutive seq values between them, are kept. The least recently read
    stream goes first, and is read whole again the next time. The stream just
    read is always kept: one with more runs than *max_runs* is kept alone,
    until another stream is read, so a batch of lines for it reads it once.
    """

    def __init__(self, *, max_sessions: int = 1024, max_runs: int = 1_000_000) -> None:
        if max_sessions < 1 or max_runs < 1:
            raise ValueError("an event index keeps at least one session and one run")
        self._max_sessions = max_sessions
        self._max_runs = max_runs
        self._streams: OrderedDict[str, StreamIndex] = OrderedDict()
        self._runs = 0
        self._lock = threading.Lock()

    def __len__(self) -> int:
        """Return the number of streams kept."""
        return len(self._streams)

    @property
    def runs(self) -> int:
        """Return the number of seq runs kept, over all streams."""
        return self._runs

    def read(self, path: Path) -> StreamIndex:
        """Return what the events.ndjson at *path* holds now.

        A missing file holds nothing. *path* is not followed when it is a
        symlink, and a FIFO or device there raises ValueError at once. To
        decide what to write, call this with the store write lock held, and
        write before the lock is released.
        """
        key = os.path.abspath(path)
        with self._lock:
            stream = self._streams.pop(key, None)
            if stream is not None:
                self._runs -= len(stream.seqs)
            # O_NONBLOCK makes the open of a FIFO return at once instead of
            # waiting for a writer. It changes nothing for a regular file.
            flags = (
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_BINARY", 0)
            )
            try:
                descriptor = os.open(path, flags)
            except FileNotFoundError:
                return StreamIndex()
            with os.fdopen(descriptor, "rb") as handle:
                info = os.fstat(handle.fileno())
                # The caller checked the path, but another program can put a
                # FIFO or a device there before the open.
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("event stream is not a regular file")
                if stream is None or not stream.continues(handle, info):
                    stream = StreamIndex((info.st_dev, info.st_ino))
                stream.read_on(handle, info)
            # The stream just read is kept even past the limits; the others go
            # first. Reading it built its runs anyway, and dropping it would
            # read it whole again for the next line of the same batch.
            self._streams[key] = stream
            self._runs += len(stream.seqs)
            while len(self._streams) > 1 and (
                len(self._streams) > self._max_sessions or self._runs > self._max_runs
            ):
                _, dropped = self._streams.popitem(last=False)
                self._runs -= len(dropped.seqs)
            return stream


def _workspace_base(base_dir: str | Path, workspace_id: str) -> Path:
    """Return the workspace-scoped subdirectory path."""
    return Path(base_dir) / "workspaces" / validate_workspace_id(workspace_id)


class TraceStore:
    def __init__(
        self,
        base_dir: str | Path = DEFAULT_TRACE_DIR,
        workspace_id: str = "",
        redact: bool | None = None,
        use_workspace_env: bool = True,
        allow_legacy_workspace_id: bool = False,
        read_only: bool = False,
    ):
        """Create a TraceStore.

        read_only=True skips the .gitignore setup and journal recovery done
        at startup and makes every write operation raise PermissionError.
        Pending journals are recovered by the next writable TraceStore.

        workspace_id scopes all reads/writes to a subdirectory:
          <base_dir>/workspaces/<workspace_id>/

        If workspace_id is empty, the AGENT_STRACE_WORKSPACE env var is
        checked. If that is also empty, the flat layout is used.
        """
        self.storage_root = Path(base_dir)
        wid = workspace_id or (
            os.environ.get(_WORKSPACE_ENV, "") if use_workspace_env else ""
        )
        if wid:
            validated_wid = (
                validate_stored_id(wid, "stored workspace ID")
                if allow_legacy_workspace_id else validate_workspace_id(wid)
            )
            workspace_root = self.storage_root / "workspaces"
            candidate = workspace_root / validated_wid
            if workspace_root.is_symlink() or candidate.is_symlink():
                raise ValueError("refusing symlinked workspace path")
            if candidate.resolve(strict=False).parent != workspace_root.resolve():
                raise ValueError("workspace path escapes the trace store")
            self.base_dir = candidate
            self.workspace_id = validated_wid
        else:
            self.base_dir = Path(base_dir)
            self.workspace_id = ""
        self.redact = redaction_enabled() if redact is None else redact
        self._erasure_audit_mtime_ns = -1
        self._erased_session_hashes: set[str] = set()
        self.read_only = read_only
        if read_only:
            return
        ensure_trace_dir_gitignore(self.storage_root)
        self._recover_tag_journals()
        self._recover_delete_journals()

    def _warn_redacted(self, item: str) -> None:
        sys.stderr.write(f"agent-strace: redacted secrets from {item}\n")

    def _redact_event(self, event: TraceEvent) -> None:
        if not self.redact:
            return
        from .read_context import pop_content_digests, restore_content_digests

        clean_data, saved_digests = pop_content_digests(event.event_type, event.data)
        redacted_data, changed = redact_data_with_status(clean_data)
        if changed:
            event.data = restore_content_digests(redacted_data, saved_digests)
            if not event.redacted:
                self._warn_redacted("trace event")
            event.redacted = True

    def _redact_meta(self, meta: SessionMeta) -> None:
        if not self.redact:
            return
        redacted, changed = redact_data_with_status({
            "agent_name": meta.agent_name,
            "command": meta.command,
            "attribution": meta.attribution,
            "tickets": meta.tickets,
        })
        if changed:
            already_redacted = meta.redacted
            meta.agent_name = redacted.get("agent_name", meta.agent_name)
            meta.command = redacted.get("command", meta.command)
            meta.attribution = redacted.get("attribution", meta.attribution)
            meta.tickets = redacted.get("tickets", meta.tickets)
            meta.redacted = True
            if not already_redacted:
                self._warn_redacted("session metadata")

    def _session_dir(self, session_id: str) -> Path:
        session_id = validate_session_argument(session_id)
        # The ID must still be the one name below the store once the joined
        # path is normalized. The path is built from that checked name, so
        # every session path this returns comes from a contained value, as
        # CodeQL's path-injection query requires. Keep the startswith: it is
        # the check CodeQL recognizes, even though the name check below
        # refuses the same IDs.
        base = os.path.abspath(self.base_dir)
        prefix = os.path.join(base, "")
        target = os.path.abspath(os.path.join(base, session_id))
        if not target.startswith(prefix):
            raise ValueError("session path escapes the trace store")
        name = target[len(prefix):]
        if name != session_id:
            # Windows drops a trailing dot or space, so "run1." names "run1".
            raise ValueError("session ID names another directory in the trace store")
        candidate = self.base_dir / name
        if candidate.is_symlink():
            raise ValueError("refusing symlinked session directory")
        base_resolved = self.base_dir.resolve()
        candidate_resolved = candidate.resolve(strict=False)
        if candidate_resolved.parent != base_resolved:
            raise ValueError("session path escapes the trace store")
        return candidate

    def _store_file(self, name: str, kind: str) -> Path:
        """Return a non-symlinked regular-file location under the store."""
        candidate = self.base_dir / name
        if candidate.is_symlink():
            raise ValueError(f"refusing symlinked {kind}")
        if candidate.resolve(strict=False).parent != self.base_dir.resolve():
            raise ValueError(f"{kind} escapes the trace store")
        if candidate.exists() and not candidate.is_file():
            raise ValueError(f"{kind} is not a regular file")
        return candidate

    def _auxiliary_dir(self, name: str, kind: str) -> Path:
        """Return a safe direct child directory without following symlinks."""
        candidate = self.base_dir / name
        if candidate.is_symlink():
            raise ValueError(f"refusing symlinked {kind}")
        if candidate.resolve(strict=False).parent != self.base_dir.resolve():
            raise ValueError(f"{kind} escapes the trace store")
        if candidate.exists() and not candidate.is_dir():
            raise ValueError(f"{kind} is not a directory")
        return candidate

    def _session_file(self, session_id: str, name: str, kind: str) -> Path:
        directory = self._session_dir(session_id)
        candidate = directory / name
        if candidate.is_symlink():
            raise ValueError(f"refusing symlinked {kind}")
        if candidate.resolve(strict=False).parent != directory.resolve(strict=False):
            raise ValueError(f"{kind} escapes the session directory")
        if candidate.exists() and not candidate.is_file():
            raise ValueError(f"{kind} is not a regular file")
        return candidate

    def checkpoint_path(self, session_id: str) -> Path:
        """Return a checkpoint path after rejecting symlink components."""
        session_id = validate_session_argument(session_id)
        directory = self._auxiliary_dir("checkpoints", "checkpoint directory")
        candidate = directory / f"{session_id}.md"
        if candidate.is_symlink():
            raise ValueError("refusing symlinked checkpoint")
        if candidate.resolve(strict=False).parent != directory.resolve(strict=False):
            raise ValueError("checkpoint escapes the trace store")
        if candidate.exists() and not candidate.is_file():
            raise ValueError("checkpoint is not a regular file")
        return candidate

    def _external_record_plan(self, session_ids: set[str]) -> tuple[list[dict], list[Path], list[tuple[Path, str]]]:
        """Collect matching external records and precompute safe deletion edits."""
        records: list[dict] = []
        remove_files: list[Path] = []
        rewrites: list[tuple[Path, str]] = []

        approvals = self._auxiliary_dir(".approvals", "approval directory")
        if approvals.exists():
            for path in sorted(approvals.glob("*.json")):
                if path.is_symlink():
                    raise ValueError("refusing symlinked approval record")
                if not path.is_file():
                    raise ValueError("approval record is not a regular file")
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("session_id") in session_ids:
                    records.append({
                        "kind": "approval",
                        "path": path.relative_to(self.base_dir).as_posix(),
                        "record": record,
                    })
                    remove_files.append(path)

        def scan_jsonl(path: Path, kind: str) -> None:
            if path.is_symlink():
                raise ValueError(f"refusing symlinked {kind} records")
            if path.exists() and not path.is_file():
                raise ValueError(f"{kind} records are not a regular file")
            if not path.exists():
                return
            with open(path, "r", encoding="utf-8", newline="") as record_file:
                lines = record_file.readlines()
            kept: list[str] = []
            changed = False
            for line_number, line in enumerate(lines, 1):
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    kept.append(line)
                    continue
                if isinstance(record, dict) and record.get("session_id") in session_ids:
                    records.append({
                        "kind": kind,
                        "path": path.relative_to(self.base_dir).as_posix(),
                        "line": line_number,
                        "record": record,
                    })
                    changed = True
                else:
                    kept.append(line)
            if changed:
                rewrites.append((path, "".join(kept)))

        datasets = self._auxiliary_dir("datasets", "dataset directory")
        if datasets.exists():
            for path in sorted(datasets.glob("*.jsonl")):
                scan_jsonl(path, "dataset")
        scan_jsonl(self._store_file("retention.log", "retention log"), "retention")
        return records, remove_files, rewrites

    def external_session_records(self, session_ids: set[str]) -> list[dict]:
        """Return approval, dataset, and retention records for sessions."""
        records, _, _ = self._external_record_plan(session_ids)
        return records

    def _delete_external_session_records_locked(self, session_ids: set[str]) -> None:
        """Atomically filter external per-session records, preserving others."""
        _, remove_files, rewrites = self._external_record_plan(session_ids)
        for path, text in rewrites:
            _write_atomic(path, text)
        touched_directories: set[Path] = set()
        for path in remove_files:
            path.unlink(missing_ok=True)
            touched_directories.add(path.parent)
        for directory in touched_directories:
            _fsync_directory(directory)

    def write_lock(self):
        """Return the store-wide write lock context manager."""
        if self.read_only:
            raise PermissionError("trace store is read-only")
        return _store_write_lock(self.base_dir, self.storage_root)

    def _session_was_erased(self, session_id: str) -> bool:
        """Return True when a tenant-erasure tombstone covers session_id."""
        audit_path = self._store_file(
            "tenant-deletions.ndjson", "tenant deletion audit"
        )
        if not audit_path.exists():
            return False
        digest = hashlib.sha256(session_id.encode()).hexdigest()
        try:
            mtime_ns = audit_path.stat().st_mtime_ns
            if mtime_ns == self._erasure_audit_mtime_ns:
                return digest in self._erased_session_hashes
            erased_hashes: set[str] = set()
            for line in _split_lf_lines(audit_path.read_text(encoding="utf-8")):
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                values = record.get("session_id_sha256", [])
                if isinstance(values, list):
                    erased_hashes.update(str(value) for value in values)
            self._erased_session_hashes = erased_hashes
            self._erasure_audit_mtime_ns = mtime_ns
        except OSError:
            return False
        return digest in self._erased_session_hashes

    def _journal_dir(self) -> Path:
        return self._auxiliary_dir(".tenant-journal", "tenant journal directory")

    def _audit_has_operation(self, path: Path, operation_id: str) -> bool:
        if path.is_symlink():
            raise ValueError("refusing symlinked tenant audit")
        try:
            # The open does not wait for a writer, and a path that is not a
            # regular file reads as no operation, as a missing one does.
            with open(_open_regular_file(path), encoding="utf-8") as handle:
                text = handle.read()
            for line in _split_lf_lines(text):
                try:
                    if json.loads(line).get("operation_id") == operation_id:
                        return True
                except json.JSONDecodeError:
                    continue
        except OSError:
            return False
        return False

    def _append_tenant_audit(self, record: dict) -> Path:
        path = self._store_file("tenant-audit.ndjson", "tenant audit")
        path.parent.mkdir(parents=True, exist_ok=True)
        # _store_file checked the path; the open checks the file it opens.
        descriptor = _open_regular_file_for_append(path, follow_symlinks=False)
        with open(descriptor, "a", encoding="utf-8", newline="\n") as audit_file:
            audit_file.write(json.dumps(record, separators=(",", ":")) + "\n")
            audit_file.flush()
            os.fsync(audit_file.fileno())
        return path

    def _complete_tag_journal_locked(self, journal_path: Path, record: dict) -> int:
        """Idempotently roll a durable tenant-tag intent forward."""
        session_id = validate_stored_id(record.get("session_id", ""), "stored session ID")
        tenant_id = validate_tenant_id(record.get("tenant_id", ""))
        operation_id = str(record.get("operation_id", ""))
        if not operation_id:
            raise ValueError("tenant journal is missing operation_id")
        path = self._session_file(session_id, "events.ndjson", "event stream")
        meta_path = self._session_file(session_id, "meta.json", "session metadata")
        meta = self.load_meta(session_id)
        meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
        if meta.tenant_id and meta.tenant_id != tenant_id:
            raise ValueError(
                f"session {session_id} is already assigned to another tenant"
            )
        raw_text = path.read_text(encoding="utf-8") if path.exists() else ""
        raw_lines = [line for line in _split_lf_lines(raw_text) if line]
        tagged_lines: list[str] = []
        previous_line = ""
        for raw_line in raw_lines:
            event = TraceEvent.from_json(raw_line)
            if event.session_id and event.session_id != session_id:
                raise ValueError("event session ID does not match its directory")
            event.session_id = session_id
            event.tenant_id = validate_optional_tenant_id(event.tenant_id)
            if event.tenant_id and event.tenant_id != tenant_id:
                raise ValueError(f"event {event.event_id} belongs to another tenant")
            event.tenant_id = tenant_id
            event.prev_hash = (
                hashlib.sha256(previous_line.encode()).hexdigest()
                if previous_line else ""
            )
            # Keep the NaN, Infinity and -Infinity tokens older releases
            # stored. Tagging changes only session_id, tenant_id and prev_hash.
            serialised = event.to_json(allow_nan=True)
            tagged_lines.append(serialised)
            previous_line = serialised
        tagged_text = "\n".join(tagged_lines) + ("\n" if tagged_lines else "")
        new_terminal_hash = (
            hashlib.sha256(tagged_lines[-1].encode()).hexdigest()
            if tagged_lines else ""
        )

        _write_atomic(path, tagged_text)
        record["phase"] = "events_replaced"
        record["new_terminal_hash"] = new_terminal_hash
        _write_atomic(journal_path, json.dumps(record, separators=(",", ":")))

        meta.tenant_id = tenant_id
        _write_atomic(meta_path, meta.to_json())
        record["phase"] = "metadata_replaced"
        _write_atomic(journal_path, json.dumps(record, separators=(",", ":")))

        record["phase"] = "commit"
        _write_atomic(journal_path, json.dumps(record, separators=(",", ":")))

        audit_path = self._store_file("tenant-audit.ndjson", "tenant audit")
        if not self._audit_has_operation(audit_path, operation_id):
            self._append_tenant_audit({
                "action": "session_tenant_assigned",
                "assigned_at": time.time(),
                "operation_id": operation_id,
                "session_id_sha256": hashlib.sha256(session_id.encode()).hexdigest(),
                "tenant_id_sha256": hashlib.sha256(tenant_id.encode()).hexdigest(),
                "previous_terminal_hash": record.get("previous_terminal_hash", ""),
                "new_terminal_hash": new_terminal_hash,
            })
        record["phase"] = "committed"
        _write_atomic(journal_path, json.dumps(record, separators=(",", ":")))
        journal_path.unlink(missing_ok=True)
        _fsync_directory(journal_path.parent)
        return len(tagged_lines)

    def _recover_tag_journals(self) -> None:
        journal_dir = self._journal_dir()
        if not journal_dir.exists() or journal_dir.is_symlink():
            return
        with self.write_lock():
            for journal_path in sorted(journal_dir.glob("tag-*.json")):
                if journal_path.is_symlink():
                    continue
                try:
                    record = json.loads(journal_path.read_text(encoding="utf-8"))
                    if record.get("operation") != "tag_session":
                        continue
                    self._complete_tag_journal_locked(journal_path, record)
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    # Keep the journal for an operator or a later successful
                    # recovery attempt; never guess through corrupt intent.
                    continue

    def _deletion_audit_has(self, operation_id: str, status: str) -> bool:
        path = self._store_file(
            "tenant-deletions.ndjson", "tenant deletion audit"
        )
        try:
            for line in _split_lf_lines(path.read_text(encoding="utf-8")):
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (
                    record.get("operation_id") == operation_id
                    and record.get("status") == status
                ):
                    return True
        except OSError:
            return False
        return False

    def _append_deletion_audit(self, record: dict) -> Path:
        path = self._store_file(
            "tenant-deletions.ndjson", "tenant deletion audit"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as audit_file:
            audit_file.write(json.dumps(record, separators=(",", ":")) + "\n")
            audit_file.flush()
            os.fsync(audit_file.fileno())
        return path

    def _hashed_deletion_record(self, journal: dict, status: str) -> dict:
        tenant_id = journal["tenant_id"]
        items = journal.get("sessions", [])
        failed = [item["session_id"] for item in items if item.get("failed")]
        deleted = [item for item in items if item.get("deleted")]
        record = {
            "action": "tenant_data_deletion",
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "operation_id": journal["operation_id"],
            "tenant_id_sha256": hashlib.sha256(tenant_id.encode()).hexdigest(),
            "session_id_sha256": [
                hashlib.sha256(item["session_id"].encode()).hexdigest()
                for item in items
            ],
            "workspace_id_sha256": (
                hashlib.sha256(self.workspace_id.encode()).hexdigest()
                if self.workspace_id else ""
            ),
            "sessions_deleted": len(deleted),
            "events_deleted": sum(
                int(item.get("event_count", 0)) for item in deleted
            ),
            "status": status,
        }
        if failed:
            record["failed_session_id_sha256"] = [
                hashlib.sha256(session_id.encode()).hexdigest()
                for session_id in failed
            ]
        return record

    def _cleanup_deleted_hook_state(self, deleted_ids: set[str]) -> None:
        """Remove scoped hook state and unambiguous legacy root markers."""
        def suffix_session_id(suffix: str) -> str | None:
            if suffix.startswith(".v2."):
                parts = suffix.split(".")
                if len(parts) != 5 or not re.fullmatch(r"[0-9a-f]{64}", parts[4]):
                    return None
                try:
                    session_id = bytes.fromhex(parts[3]).decode("utf-8")
                    return validate_stored_id(session_id, "hook state session ID")
                except (UnicodeDecodeError, ValueError):
                    return None
            if not suffix.startswith("."):
                return None
            try:
                raw_session_id = validate_stored_id(
                    suffix[1:], "legacy hook state suffix"
                )
            except ValueError:
                return None
            return raw_session_id[:16]

        def has_surviving_session(session_id: str) -> bool:
            # Root markers predate workspace-scoped state. Do not guess which
            # workspace they belong to when the same session ID survives in
            # any flat or workspace store.
            flat = self.storage_root / session_id
            if not flat.is_symlink() and (flat / "meta.json").is_file():
                return True
            workspaces = self.storage_root / "workspaces"
            if not workspaces.exists() or workspaces.is_symlink():
                return False
            try:
                directories = workspaces.iterdir()
                for workspace in directories:
                    if workspace.is_symlink() or not workspace.is_dir():
                        continue
                    candidate = workspace / session_id
                    if not candidate.is_symlink() and (candidate / "meta.json").is_file():
                        return True
            except OSError:
                # Preserve legacy state if uniqueness cannot be established.
                return True
            return False

        def cleanup(root: Path, *, require_unambiguous: bool) -> None:
            if not root.exists():
                return
            for marker in root.glob(".active-session*"):
                if marker.is_symlink():
                    continue
                try:
                    session_id = marker.read_text(encoding="utf-8").strip()
                    if session_id not in deleted_ids:
                        continue
                    if require_unambiguous and has_surviving_session(session_id):
                        continue
                    suffix = marker.name[len(".active-session"):]
                    marker.unlink()
                    (root / f".pending-calls{suffix}.json").unlink(missing_ok=True)
                except OSError:
                    continue
            # Markerless pending calls are deleted only when their safe,
            # attributable suffix maps to one of the erased local sessions.
            for pending in root.glob(".pending-calls*.json"):
                if pending.is_symlink():
                    continue
                suffix = pending.name[len(".pending-calls"):-len(".json")]
                marker = root / f".active-session{suffix}"
                try:
                    if (
                        not marker.exists()
                        and suffix_session_id(suffix) in deleted_ids
                    ):
                        pending.unlink()
                except OSError:
                    continue
            for session_id in deleted_ids:
                if require_unambiguous and has_surviving_session(session_id):
                    continue
                for kind in ("run-start", "working-tree"):
                    state = root / f".{kind}.{session_id.encode('utf-8').hex()}.json"
                    try:
                        if not state.is_symlink():
                            state.unlink(missing_ok=True)
                    except OSError:
                        continue

        if self.base_dir != self.storage_root:
            cleanup(self.base_dir, require_unambiguous=False)
        cleanup(self.storage_root, require_unambiguous=True)

    def _complete_delete_journal_locked(
        self, journal_path: Path, journal: dict,
    ) -> dict:
        """Idempotently roll a durable tenant-deletion intent forward."""
        tenant_id = validate_tenant_id(journal.get("tenant_id", ""))
        operation_id = str(journal.get("operation_id", ""))
        if not operation_id:
            raise ValueError("deletion journal is missing operation_id")
        items = journal.get("sessions", [])
        if not isinstance(items, list):
            raise ValueError("deletion journal sessions must be a list")
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("invalid deletion journal session")
            validate_stored_id(item.get("session_id", ""), "stored session ID")

        # Validate every remaining core path before removing shared external
        # records. A symlinked checkpoint, meta, or event stream must leave
        # both the trace and any outside target untouched.
        for item in items:
            if item.get("deleted"):
                continue
            session_id = item["session_id"]
            session_dir = self._session_dir(session_id)
            self.checkpoint_path(session_id)
            if session_dir.exists():
                meta = self.load_meta(session_id)
                meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
                self._session_file(session_id, "events.ndjson", "event stream")
                if meta.tenant_id != tenant_id:
                    raise ValueError(
                        "deletion journal tenant does not match session"
                    )
        if not journal.get("external_records_cleaned"):
            self._external_record_plan({item["session_id"] for item in items})

        # Persist a hash-only tombstone only after every path passes preflight,
        # but before deleting trace bytes or external records.
        if not self._deletion_audit_has(operation_id, "pending"):
            self._append_deletion_audit(
                self._hashed_deletion_record(journal, "pending")
            )
        self._erasure_audit_mtime_ns = -1

        if not journal.get("external_records_cleaned"):
            self._delete_external_session_records_locked({
                item["session_id"] for item in items
            })
            journal["external_records_cleaned"] = True
            journal["phase"] = "external_records_cleaned"
            _write_atomic(journal_path, json.dumps(journal, separators=(",", ":")))

        for item in items:
            if item.get("deleted"):
                continue
            session_id = item["session_id"]
            try:
                session_dir = self._session_dir(session_id)
                if session_dir.exists():
                    meta = self.load_meta(session_id)
                    meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
                    if meta.tenant_id != tenant_id:
                        raise ValueError(
                            "deletion journal tenant does not match session"
                        )
                    checkpoint = self.checkpoint_path(session_id)
                    checkpoint.unlink(missing_ok=True)
                    shutil.rmtree(session_dir)
                item["deleted"] = True
                item.pop("failed", None)
            except (OSError, ValueError):
                item["failed"] = True
            _write_atomic(journal_path, json.dumps(journal, separators=(",", ":")))

        deleted_ids = {
            item["session_id"] for item in items if item.get("deleted")
        }
        self._cleanup_deleted_hook_state(deleted_ids)
        failed = [item["session_id"] for item in items if item.get("failed")]
        status = "partial" if failed else "completed"
        if not self._deletion_audit_has(operation_id, status):
            self._append_deletion_audit(
                self._hashed_deletion_record(journal, status)
            )
        self._erasure_audit_mtime_ns = -1
        if failed:
            journal["phase"] = "partial"
            _write_atomic(journal_path, json.dumps(journal, separators=(",", ":")))
        else:
            journal_path.unlink(missing_ok=True)
            _fsync_directory(journal_path.parent)
        deleted_items = [item for item in items if item.get("deleted")]
        return {
            "tenant_id": tenant_id,
            "deleted_sessions": len(deleted_items),
            "deleted_events": sum(
                int(item.get("event_count", 0)) for item in deleted_items
            ),
            "failed_session_ids": tuple(failed),
            "audit_path": self._store_file(
                "tenant-deletions.ndjson", "tenant deletion audit"
            ),
        }

    def _recover_delete_journals(self) -> None:
        journal_dir = self._journal_dir()
        if not journal_dir.exists() or journal_dir.is_symlink():
            return
        with self.write_lock():
            for journal_path in sorted(journal_dir.glob("delete-*.json")):
                if journal_path.is_symlink():
                    continue
                try:
                    journal = json.loads(journal_path.read_text(encoding="utf-8"))
                    if journal.get("operation") != "delete_tenant":
                        continue
                    self._complete_delete_journal_locked(journal_path, journal)
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    # Keep malformed or temporarily unexecutable intent for
                    # an operator or a later successful startup.
                    continue

    def recover_delete_journals(self) -> None:
        """Retry interrupted tenant deletions for this scoped store."""
        self._recover_delete_journals()

    def _enforce_parent_tenant(self, meta: SessionMeta, *, inherit: bool) -> None:
        """Resolve a parent in this store and enforce a safe tenant boundary."""
        if not meta.parent_session_id:
            return
        if meta.parent_session_id == meta.session_id:
            raise ValueError("a session cannot be its own parent")
        try:
            parent = self.load_meta(meta.parent_session_id)
        except FileNotFoundError as exc:
            raise ValueError("parent session must exist in the same scoped store") from exc
        parent.tenant_id = validate_optional_tenant_id(parent.tenant_id)
        if parent.tenant_id == meta.tenant_id:
            return  # includes the explicit legacy untagged→untagged case
        if inherit and parent.tenant_id and not meta.tenant_id:
            meta.tenant_id = parent.tenant_id
            return
        if not parent.tenant_id and meta.tenant_id:
            raise ValueError("tag the legacy untagged parent before linking a tagged child")
        raise ValueError("cross-tenant parent link rejected")

    def _enforce_tag_tenant_links(self, meta: SessionMeta, tenant_id: str) -> None:
        """Reject a tag that would split an existing parent/child tree."""
        if meta.parent_session_id:
            try:
                parent = self.load_meta(meta.parent_session_id)
            except FileNotFoundError as exc:
                raise ValueError(
                    "parent session must exist in the same scoped store"
                ) from exc
            parent.tenant_id = validate_optional_tenant_id(parent.tenant_id)
            if parent.tenant_id != tenant_id:
                raise ValueError(
                    "tagging session would create a cross-tenant parent link"
                )
        for child in self.list_sessions():
            if child.parent_session_id != meta.session_id:
                continue
            child.tenant_id = validate_optional_tenant_id(child.tenant_id)
            if child.tenant_id != tenant_id:
                raise ValueError(
                    "tagging session would create a cross-tenant child link"
                )

    def _stamp_new_meta(self, meta: SessionMeta) -> None:
        """Give new metadata its workspace and tenant, then redact it.

        The caller holds the write lock.
        """
        # Stamp workspace_id onto meta so it's visible in exports/reports
        if self.workspace_id and not getattr(meta, "workspace_id", ""):
            meta.workspace_id = self.workspace_id
        meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
        if meta.tenant_id == "":
            meta.tenant_id = os.environ.get(_TENANT_ENV, "").strip()
            meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
        self._enforce_parent_tenant(meta, inherit=True)
        self._redact_meta(meta)

    def create_session(
        self,
        meta: SessionMeta,
        *,
        if_missing: bool = False,
        preserve_parent_link: bool = False,
    ) -> Path | None:
        """Write session metadata and an empty event stream.

        With ``if_missing=True`` an existing ``meta.json`` is left untouched and
        ``None`` is returned; the existence check and the write share one lock.
        With ``preserve_parent_link=True`` a parent link already stored for the
        session is kept when ``meta`` carries none.
        """
        with self.write_lock():
            _validate_meta_ids(meta, strict_session=True)
            if self._session_was_erased(meta.session_id):
                raise ValueError(f"session {meta.session_id} was erased and cannot be recreated")
            self._stamp_new_meta(meta)
            d = self._session_dir(meta.session_id)
            existing_meta_path = self._session_file(
                meta.session_id, "meta.json", "session metadata"
            )
            if existing_meta_path.exists():
                if if_missing:
                    return None
                existing = _read_meta_file(existing_meta_path, meta.session_id)
                existing.tenant_id = validate_optional_tenant_id(existing.tenant_id)
                if existing.tenant_id and not meta.tenant_id:
                    meta.tenant_id = existing.tenant_id
                elif existing.tenant_id != meta.tenant_id:
                    raise ValueError(
                        f"session {meta.session_id} tenant cannot be changed during creation"
                    )
                if preserve_parent_link and _carry_parent_link(meta, existing):
                    self._enforce_parent_tenant(meta, inherit=False)
                if existing.parent_session_id != meta.parent_session_id:
                    raise ValueError("use update_meta to change a session parent")
            # Serialized before the directory exists, so metadata that
            # to_json refuses leaves no incomplete session directory behind.
            text = meta.to_json()
            d.mkdir(parents=True, exist_ok=True)
            self._session_file(
                meta.session_id, "meta.json", "session metadata"
            ).write_text(text, encoding="utf-8", newline="\n")
            # create empty events file
            self._session_file(
                meta.session_id, "events.ndjson", "event stream"
            ).touch()
            return d

    def append_event(
        self,
        session_id: str,
        event: TraceEvent,
        *,
        index: EventIndex | None = None,
    ) -> bool:
        """Append *event* to the session's stream; return False if it is not written.

        With *index*, the prev_hash that chains the event comes from the
        index, which reads only the bytes appended since its last read,
        instead of from a read of the whole stream. And an event whose
        ``seq`` (see stored_seq) a line of the stream already has is not
        written: False is returned. The check and the write hold one store
        lock, so two writers never both store one seq. Every refusal raises
        first, so an event that would be refused is refused as a repeat too.
        """
        seq = stored_seq(extra_fields(event).get("seq")) if index is not None else None
        _refuse_unwritable_event(event)
        try:
            session_id = validate_session_id(session_id)
        except ValueError:
            session_id = validate_stored_id(session_id, "stored session ID")
            if not self._session_file(
                session_id, "meta.json", "session metadata"
            ).exists():
                raise
        if event.session_id and event.session_id != session_id:
            raise ValueError("event session ID does not match target session")
        event.session_id = session_id
        event.tenant_id = validate_optional_tenant_id(event.tenant_id)
        f = self._session_file(session_id, "events.ndjson", "event stream")
        # The only supported empty→tagged metadata transition is tag_session,
        # which atomically updates historical events and records hash evidence.
        tag_under_lock = False
        if event.tenant_id:
            if self._session_was_erased(session_id):
                raise ValueError(f"session {session_id} was erased and cannot accept events")
            existing = self.load_meta(session_id)
            if not existing.tenant_id:
                if index is not None and seq is not None:
                    # A repeat of a stored line is not written, so it must not
                    # tag the session either. The tag checks the seq under the
                    # lock below, which the write holds too, so no writer can
                    # store the seq between the check and the tag, or between
                    # the tag and the write.
                    tag_under_lock = True
                else:
                    self.tag_session(session_id, event.tenant_id)
        if index is not None:
            # The first read of a stream reads all of it. Doing it before the
            # lock leaves the read under the lock only the bytes added since.
            index.read(f)
        with self.write_lock():
            if self._session_was_erased(session_id):
                raise ValueError(f"session {session_id} was erased and cannot accept events")
            # Another writer may have tagged it since; the check below then
            # refuses an event of another tenant, as a repeat or not. The
            # store lock is not reentrant, so this takes tag_session's locked
            # half rather than tag_session.
            if tag_under_lock and not validate_optional_tenant_id(
                self.load_meta(session_id).tenant_id
            ):
                if self._tag_session_locked(
                    session_id, event.tenant_id, unless_held=(index, seq)
                ) is None:
                    return False
            # Session metadata is authoritative.  This prevents a changed
            # environment (or malformed remote event) from mixing tenants in
            # one session. An untagged legacy session adopts its first tag.
            try:
                meta = self.load_meta(session_id)
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                meta = None
            if meta is not None:
                meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
                if meta.tenant_id:
                    if event.tenant_id and event.tenant_id != meta.tenant_id:
                        raise TenantMismatchError(
                            f"event tenant {event.tenant_id!r} does not match "
                            f"session tenant {meta.tenant_id!r}"
                        )
                    event.tenant_id = validate_tenant_id(meta.tenant_id)
            stream = index.read(f) if index is not None else None
            if stream is not None and seq is not None and stream.holds(seq):
                return False
            self._redact_event(event)
            f.parent.mkdir(parents=True, exist_ok=True)
            # newline="\n" writes LF on every OS. It also turns off newline
            # translation on read, so strip the "\r" that older Windows
            # versions wrote: prev_hash covers the line without its ending.
            # to_json writes ASCII, so errors= changes only the read.
            with open(
                f, "a+", encoding="utf-8", errors="surrogateescape", newline="\n"
            ) as fh:
                # Compute the hash and append while holding one lock so a
                # concurrent tenant-tag operation cannot split the chain.
                if not event.prev_hash:
                    if stream is not None and not stream.has_bytes_not_utf8:
                        event.prev_hash = stream.prev_hash
                    else:
                        fh.seek(0)
                        text = fh.read()
                        refuse_lines_not_utf8(session_id, text)
                        last_line = text.rstrip("\r\n").rsplit("\n", 1)[-1] if text.strip() else ""
                        event.prev_hash = hashlib.sha256(last_line.encode()).hexdigest() if last_line else ""
                fh.write(event.to_json() + "\n")
                fh.flush()
        return True

    def stream_counts(self, session_id: str, index: EventIndex) -> tuple[int, int]:
        """Return the session's event count and highest seq, read through *index*.

        The count is the lines of events.ndjson that load_events reads as
        events. The highest seq is that of such a line, or 0 when none has
        one. A session without events.ndjson has (0, 0).
        """
        stream = index.read(self._session_file(session_id, "events.ndjson", "event stream"))
        return stream.event_count, stream.max_seq

    def append_events(self, session_id: str, events: Iterable[TraceEvent]) -> None:
        """Append events in order under one lock and one read of the stream.

        Same checks, redaction, and hash chain as calling ``append_event`` for
        each event.  Events that carry a tenant ID go through ``append_event``.
        """
        events = list(events)
        if not events:
            return
        # Check the whole batch first. The tenant branch below writes the
        # events one at a time.
        for event in events:
            _refuse_unwritable_event(event)
        for event in events:
            event.tenant_id = validate_optional_tenant_id(event.tenant_id)
        if any(event.tenant_id for event in events):
            for event in events:
                self.append_event(session_id, event)
            return
        try:
            session_id = validate_session_id(session_id)
        except ValueError:
            session_id = validate_stored_id(session_id, "stored session ID")
            if not self._session_file(
                session_id, "meta.json", "session metadata"
            ).exists():
                raise
        for event in events:
            if event.session_id and event.session_id != session_id:
                raise ValueError("event session ID does not match target session")
        f = self._session_file(session_id, "events.ndjson", "event stream")
        with self.write_lock():
            if self._session_was_erased(session_id):
                raise ValueError(f"session {session_id} was erased and cannot accept events")
            try:
                meta = self.load_meta(session_id)
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                meta = None
            tenant_id = (
                validate_optional_tenant_id(meta.tenant_id)
                if meta is not None else ""
            )
            f.parent.mkdir(parents=True, exist_ok=True)
            with open(
                f, "a+", encoding="utf-8", errors="surrogateescape", newline="\n"
            ) as fh:
                fh.seek(0)
                text = fh.read()
                refuse_lines_not_utf8(session_id, text)
                last_line = text.rstrip("\r\n").rsplit("\n", 1)[-1] if text.strip() else ""
                fh.write("".join(self._chained_lines(session_id, events, tenant_id, last_line)))
                fh.flush()

    def _chained_lines(
        self, session_id: str, events: list[TraceEvent], tenant_id: str, last_line: str,
    ) -> list[str]:
        """Redact events and chain their hashes on from ``last_line``; return their lines."""
        lines = []
        for event in events:
            event.session_id = session_id
            if tenant_id:
                event.tenant_id = tenant_id
            self._redact_event(event)
            if not event.prev_hash:
                event.prev_hash = hashlib.sha256(last_line.encode()).hexdigest() if last_line else ""
            last_line = event.to_json()
            lines.append(last_line + "\n")
        return lines

    def publish_session(
        self,
        meta: SessionMeta,
        events: Iterable[TraceEvent],
        *,
        aliases: Iterable[str] = (),
    ) -> Path | None:
        """Write a new session's metadata and events as one transaction.

        The existence check, both writes and any cleanup hold one store lock,
        and ``meta.json`` is written last, atomically, so no reader or retry
        sees the session before its events are in place. When the session's
        ``meta.json`` exists, its event stream already holds events (a hook
        wrote them before the metadata), or a session is stored under one of
        ``aliases`` (other IDs of the same session, such as the agent's full
        session ID), nothing is written and None is returned. A session erased
        under its ID or an alias raises ValueError naming the session ID: an
        alias, which can hold text kept out of the metadata, is never printed.
        A failed write removes only what this call wrote. A process killed
        before ``meta.json`` is written leaves a marker, and the next call
        removes the events that process wrote and writes the session, unless
        the stream has changed since: then it holds a hook's events, and
        nothing is written.
        """
        events = list(events)
        for event in events:
            _refuse_unwritable_event(event)
            event.tenant_id = validate_optional_tenant_id(event.tenant_id)
        aliases = [alias for alias in aliases if alias]
        with self.write_lock():
            _validate_meta_ids(meta, strict_session=True)
            session_id = meta.session_id
            if any(self._session_was_erased(name) for name in (session_id, *aliases)):
                raise ValueError(f"session {session_id} was erased and cannot be recreated")
            meta_path = self._session_file(session_id, "meta.json", "session metadata")
            events_path = self._session_file(session_id, "events.ndjson", "event stream")
            marker_path = self._session_file(session_id, _PUBLISH_MARKER, "publish marker")
            if marker_path.exists() and not _discard_interrupted_publish(
                meta_path, events_path, marker_path
            ):
                return None
            # A hook can append events before it writes the session's
            # metadata. Such a session is already captured, and mixing its
            # events with these would duplicate them and break its counters.
            if meta_path.exists() or (events_path.exists() and events_path.stat().st_size):
                return None
            for alias in aliases:
                # An alias the store refuses as a directory name names no session.
                with contextlib.suppress(ValueError):
                    if self._meta_exists(alias):
                        return None
            self._stamp_new_meta(meta)
            for event in events:
                if event.session_id and event.session_id != session_id:
                    raise ValueError("event session ID does not match target session")
                if event.tenant_id and event.tenant_id != meta.tenant_id:
                    raise ValueError(
                        f"event tenant {event.tenant_id!r} does not match "
                        f"session tenant {meta.tenant_id!r}"
                    )
            text = meta.to_json()
            lines = "".join(self._chained_lines(session_id, events, meta.tenant_id, ""))
            stream = lines.encode("utf-8")
            directory = self._session_dir(session_id)
            new_directory = not directory.exists()
            new_stream = not events_path.exists()
            try:
                directory.mkdir(parents=True, exist_ok=True)
                # Created as create_session creates it; the other files take its mode.
                events_path.touch()
                mode = stat.S_IMODE(events_path.stat().st_mode)
                # A process killed before meta.json is written leaves this
                # marker, so a later call can tell its events from a hook's.
                _write_atomic(marker_path, json.dumps({
                    "events_bytes": len(stream),
                    "events_sha256": hashlib.sha256(stream).hexdigest(),
                }), mode=mode)
                _write_atomic(events_path, lines, mode=mode)
                _write_atomic(meta_path, text, mode=mode)
            except BaseException:
                # meta.json is written last: once it exists the session is
                # whole and is kept. Every store writer holds the lock, so the
                # stream holds only what this call wrote.
                if not meta_path.exists():
                    try:
                        if new_stream:
                            events_path.unlink(missing_ok=True)
                        else:
                            os.truncate(events_path, 0)
                    except OSError:
                        pass
                    else:
                        with contextlib.suppress(OSError):
                            marker_path.unlink(missing_ok=True)
                        if new_directory:
                            with contextlib.suppress(OSError):
                                directory.rmdir()
                raise
            # A marker left here is removed by the next call.
            with contextlib.suppress(OSError):
                marker_path.unlink()
        return directory

    def update_meta(
        self, meta: SessionMeta, *, preserve_parent_link: bool = False
    ) -> None:
        """Atomically replace ``meta.json`` for an existing session.

        With ``preserve_parent_link=True`` a parent link stored by another
        writer since ``meta`` was loaded is kept rather than dropped.
        """
        _validate_meta_ids(meta)
        with self.write_lock():
            self._replace_meta_locked(
                meta, preserve_parent_link=preserve_parent_link
            )

    def mutate_meta(
        self,
        session_id: str,
        mutate: Callable[[SessionMeta], None],
        *,
        preserve_parent_link: bool = False,
    ) -> SessionMeta:
        """Load ``meta.json``, apply ``mutate`` and rewrite it under one lock.

        Use this for read-modify-write updates such as counter increments:
        concurrent hook processes would otherwise load the same metadata and
        lose each other's changes. ``mutate`` runs while the store write lock
        is held, so it must not call back into this store. Returns the
        written metadata. Raises ``FileNotFoundError`` for a missing session.
        """
        with self.write_lock():
            meta = self.load_meta(session_id)
            mutate(meta)
            _validate_meta_ids(meta)
            self._replace_meta_locked(
                meta, preserve_parent_link=preserve_parent_link
            )
        return meta

    def link_parent(
        self,
        session_id: str,
        parent_session_id: str,
        parent_event_id: str | None = None,
    ) -> SessionMeta:
        """Link a session to its parent at the parent's depth plus one.

        The parent's depth is read and the session's meta is rewritten under
        one store lock, so the link never uses a depth another link is
        changing. When the session's depth changes, the sessions below it
        get their depth from it, so a child linked before its parent's own
        link landed still ends one level below it. ``parent_event_id=None``
        keeps the stored event ID. Returns the written metadata. Raises
        ``ValueError`` for a parent the store refuses, as ``update_meta``
        does, and ``FileNotFoundError`` for a missing session.
        """
        with self.write_lock():
            try:
                parent = self.load_meta(parent_session_id)
            except FileNotFoundError as exc:
                raise ValueError(
                    "parent session must exist in the same scoped store"
                ) from exc
            meta = self.load_meta(session_id)
            depth = _depth_below(parent.depth)
            before = (meta.parent_session_id, meta.parent_event_id, meta.depth)
            meta.parent_session_id = parent_session_id
            if parent_event_id is not None:
                meta.parent_event_id = parent_event_id
            meta.depth = depth
            if (meta.parent_session_id, meta.parent_event_id, meta.depth) == before:
                return meta
            _validate_meta_ids(meta)
            self._replace_meta_locked(meta, preserve_parent_link=False)
            if before[2] != depth:
                self._redepth_descendants_locked(meta)
        return meta

    def _redepth_descendants_locked(self, root: SessionMeta) -> None:
        """Set each session below ``root`` one level below its parent.

        Best effort: a descendant the store cannot rewrite keeps its depth.
        The caller holds the write lock.
        """
        children: dict[str, list[SessionMeta]] = {}
        for meta in self.list_sessions():
            if meta.parent_session_id:
                children.setdefault(meta.parent_session_id, []).append(meta)
        seen = {root.session_id}
        queue = [(root.session_id, root.depth)]
        while queue:
            parent_id, parent_depth = queue.pop()
            for child in children.get(parent_id, []):
                if child.session_id in seen:
                    continue
                seen.add(child.session_id)
                depth = _depth_below(parent_depth)
                if child.depth != depth:
                    child.depth = depth
                    try:
                        self._replace_meta_locked(child, preserve_parent_link=False)
                    except (ValueError, OSError):
                        continue
                queue.append((child.session_id, depth))

    def _replace_meta_locked(
        self, meta: SessionMeta, *, preserve_parent_link: bool
    ) -> None:
        """Validate and atomically write ``meta``; the caller holds the lock."""
        f = self._session_file(
            meta.session_id, "meta.json", "session metadata"
        )
        if not f.exists():
            raise FileNotFoundError(f"session not found: {meta.session_id}")
        existing = _read_meta_file(f, meta.session_id)
        if existing.session_id != meta.session_id:
            raise CorruptSessionMetaError(
                meta.session_id, "metadata session ID does not match its directory"
            )
        existing.tenant_id = validate_optional_tenant_id(existing.tenant_id)
        meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
        if existing.tenant_id != meta.tenant_id:
            if not existing.tenant_id and meta.tenant_id:
                raise ValueError("use tag_session for the first tenant assignment")
            raise ValueError("session tenant cannot be cleared or changed")
        if preserve_parent_link:
            _carry_parent_link(meta, existing)
        self._enforce_parent_tenant(meta, inherit=False)
        self._redact_meta(meta)
        _write_atomic(f, meta.to_json())

    def load_meta(self, session_id: str) -> SessionMeta:
        """Return the session's metadata.

        Raises CorruptSessionMetaError, a ValueError, when meta.json does not
        hold this session's metadata, and OSError when it cannot be read.
        """
        f = self._session_file(session_id, "meta.json", "session metadata")
        session_id = validate_stored_id(session_id, "stored session ID")
        meta = _read_meta_file(f, session_id)
        if meta.session_id != session_id:
            raise CorruptSessionMetaError(
                session_id, "metadata session ID does not match its directory"
            )
        try:
            _validate_meta_ids(meta)
        except ValueError as exc:
            raise CorruptSessionMetaError(session_id, exc) from exc
        return meta

    def load_events(
        self,
        session_id: str,
        *,
        validate_tenant_ids: bool = False,
        strict_event_tenants: bool = False,
        unreadable_lines: list[tuple[int, str]] | None = None,
    ) -> list[TraceEvent]:
        """Read a session's events.

        An event tenant must match the session tenant when the session has
        one. ``strict_event_tenants`` also refuses an event tenant when the
        session has none. ``validate_tenant_ids`` checks each tenant ID.

        Raises CorruptSessionMetaError first, when meta.json does not hold
        this session's metadata. Raises SessionMismatchError when an event
        names another session or another tenant. Otherwise raises
        UnreadableEventLineError when a line is not an event, after reading
        every line, so a mismatch wins. When ``unreadable_lines`` is a list,
        each such line is added to it as (line number, phrase) instead, for
        unreadable_lines_reason(), and the other events are returned.
        """
        session_id = validate_session_argument(session_id)
        f = self._session_file(session_id, "events.ndjson", "event stream")
        meta = self.load_meta(session_id)
        if validate_tenant_ids:
            meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
        events = []
        unreadable: list[tuple[int, str]] = []
        # A byte that is not UTF-8 makes its line unreadable, not the file.
        # _session_file checked the path, but the open checks the file it
        # opens, so a path that is no longer a regular file raises OSError
        # instead of waiting for a writer.
        with open(_open_regular_file(f), encoding="utf-8", errors="surrogateescape") as handle:
            text = handle.read()
        for line_number, line in _event_lines(text):
            record, problem = _read_event_record(line)
            if problem:
                unreadable.append((line_number, problem))
                continue
            event = TraceEvent.from_record(record)
            if event.session_id and event.session_id != session_id:
                raise SessionMismatchError(
                    session_id, "event session ID does not match its directory"
                )
            event.session_id = session_id
            if validate_tenant_ids:
                event.tenant_id = validate_optional_tenant_id(event.tenant_id)
            if (
                event.tenant_id
                and event.tenant_id != meta.tenant_id
                and (meta.tenant_id or strict_event_tenants)
            ):
                raise SessionMismatchError(
                    session_id, "event tenant does not match session metadata"
                )
            events.append(event)
        if unreadable and unreadable_lines is not None:
            unreadable_lines.extend(unreadable)
        elif unreadable:
            raise UnreadableEventLineError(
                session_id, unreadable_lines_reason(unreadable)
            )
        # Session-level tenancy is authoritative and also makes the single
        # pre-watch event of an active session tenant-aware to all readers.
        tenant_id = meta.tenant_id
        if tenant_id:
            for event in events:
                event.tenant_id = tenant_id
        return events

    def list_sessions(self, tenant_id: str | None = None) -> list[SessionMeta]:
        """Return valid sessions sorted newest first by started_at, then descending session ID."""
        if tenant_id is not None:
            tenant_id = validate_optional_tenant_id(tenant_id)
        if not self.base_dir.exists():
            return []
        sessions = []
        for d in self.base_dir.iterdir():
            if d.is_symlink() or not d.is_dir():
                continue
            meta_file = d / "meta.json"
            if meta_file.is_symlink():
                continue
            if meta_file.exists() and meta_file.is_file():
                try:
                    meta = SessionMeta.from_json(meta_file.read_text())
                    _validate_meta_ids(meta)
                    validate_stored_id(d.name, "stored session directory")
                    if meta.session_id != d.name:
                        continue
                    if tenant_id is None or meta.tenant_id == tenant_id:
                        sessions.append(meta)
                except (json.JSONDecodeError, TypeError, ValueError, OSError):
                    continue
        return sorted(sessions, key=_newest_first_key, reverse=True)

    def list_sessions_strict(
        self,
        tenant_id: str | None = None,
        *,
        validate_events: bool = True,
        strict_event_tenants: bool = True,
    ) -> list[SessionMeta]:
        """Strictly discover sessions for report/export/erasure workflows.

        Ordinary listing intentionally skips corrupt entries. Tenant
        administration must instead fail closed so it cannot report an
        incomplete result or claim deletion succeeded while data was omitted.

        ``strict_event_tenants`` also refuses a session whose metadata has no
        tenant but whose events carry one. Tenant administration needs this.
        A reader that does not filter by tenant can pass False. Event tenant
        IDs must be valid either way.
        """
        if tenant_id is not None:
            tenant_id = validate_optional_tenant_id(tenant_id)
        if self.base_dir.is_symlink():
            raise ValueError("refusing symlinked trace store")
        if not self.base_dir.exists():
            return []
        if not self.base_dir.is_dir():
            raise ValueError("trace store is not a directory")

        sessions: list[SessionMeta] = []
        for entry in sorted(self.base_dir.iterdir(), key=lambda item: item.name):
            if entry.is_symlink():
                raise ValueError(f"unsafe symlinked trace store entry: {entry.name}")
            if not entry.is_dir():
                continue

            meta_path = entry / "meta.json"
            events_path = entry / "events.ndjson"
            is_flat_workspace_root = (
                not self.workspace_id and entry.name == "workspaces"
            )
            is_auxiliary = entry.name in _TENANT_ADMIN_AUXILIARY_DIRS
            if (is_flat_workspace_root or is_auxiliary) and not (
                meta_path.exists() or events_path.exists()
            ):
                continue

            try:
                session_id = validate_stored_id(
                    entry.name, "stored session directory"
                )
            except ValueError as exc:
                raise ValueError(
                    f"unsafe session directory in tenant store: {entry.name!r}"
                ) from exc
            if not meta_path.exists() or not events_path.exists():
                raise ValueError(
                    f"unrecognized or incomplete session directory: {session_id}"
                )
            if meta_path.is_symlink() or events_path.is_symlink():
                raise ValueError(f"unsafe symlinked core file for session {session_id}")
            if not meta_path.is_file() or not events_path.is_file():
                raise ValueError(f"invalid core file for session {session_id}")
            try:
                meta = self.load_meta(session_id)
                meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
                if usable_time(meta.started_at) is None:
                    raise ValueError("started_at is not a usable time")
                if validate_events:
                    self.load_events(
                        session_id,
                        validate_tenant_ids=True,
                        strict_event_tenants=strict_event_tenants,
                    )
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                raise ValueError(
                    f"corrupt session in tenant store: {session_id}"
                ) from exc
            if tenant_id is None or meta.tenant_id == tenant_id:
                sessions.append(meta)

        return sorted(sessions, key=_newest_first_key, reverse=True)

    def get_latest_session(self, tenant_id: str | None = None) -> SessionMeta | None:
        """Return the newest session metadata, or None when the store is empty."""
        sessions = self.list_sessions(tenant_id=tenant_id)
        if not sessions:
            return None
        return sessions[0]

    def get_latest_session_id(self, tenant_id: str | None = None) -> str | None:
        """Return the newest session ID, or None when the store is empty."""
        latest = self.get_latest_session(tenant_id=tenant_id)
        if not latest:
            return None
        return latest.session_id

    def _meta_exists(self, session_id: str) -> bool:
        """Return True when meta.json exists. Raise ValueError for a refused session.

        Write paths and a2a use this, so a session the store refuses stays
        refused there and does not read as missing.
        """
        return self._session_file(
            session_id, "meta.json", "session metadata"
        ).exists()

    def session_exists(self, session_id: str) -> bool:
        """Return True when the store holds the session's meta.json.

        A session the store refuses to read returns False, and nothing
        follows the symlink: its directory or meta.json is a symlink, or its
        meta.json is not a regular file. An invalid session ID raises
        InvalidSessionIDError.
        """
        try:
            return self._meta_exists(session_id)
        except InvalidSessionIDError:
            raise
        except ValueError:
            return False

    def find_session(self, prefix: str, tenant_id: str | None = None) -> str | None:
        """Return the ID of the session that ``prefix`` names.

        The candidates are the readable sessions whose ID starts with
        ``prefix``. A session with a corrupt meta.json is a candidate too.
        A lookup with ``tenant_id`` counts only that tenant's readable
        sessions, because a corrupt session's tenant cannot be read.

        A candidate whose ID equals ``prefix`` wins. Otherwise a lone
        candidate wins. This returns the winner's ID, or raises its
        CorruptSessionMetaError. Two or more candidates and no exact one
        raise AmbiguousSessionPrefixError. No candidate returns None.

        Without ``tenant_id``, an entry named ``prefix`` that is not a
        candidate returns None, so a longer ID never stands in for it.
        A directory without meta.json and a symlink are such entries.
        A lookup with ``tenant_id`` skips this check. There, an entry
        that is not that tenant's readable session stays invisible.

        A prefix that cannot name a session directory raises
        InvalidSessionIDError.
        """
        validate_session_argument(prefix)
        if tenant_id is not None:
            tenant_id = validate_optional_tenant_id(tenant_id)
        if not self.base_dir.exists():
            return None
        # Each candidate maps to None when readable, or to its corrupt error.
        candidates: dict[str, CorruptSessionMetaError | None] = {}
        for d in self.base_dir.iterdir():
            if d.is_symlink() or not d.is_dir() or not d.name.startswith(prefix):
                continue
            try:
                validate_stored_id(d.name, "stored session directory")
                meta = self.load_meta(d.name)
            except CorruptSessionMetaError as exc:
                if tenant_id is None:
                    candidates[d.name] = exc
                continue
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
            if tenant_id is None or meta.tenant_id == tenant_id:
                candidates[d.name] = None
        if prefix in candidates:
            chosen = prefix
        elif tenant_id is None and os.path.lexists(self.base_dir / prefix):
            # An entry named exactly prefix exists but is not a session.
            # Do not pick a longer ID in its place.
            return None
        elif len(candidates) == 1:
            (chosen,) = candidates
        elif candidates:
            raise AmbiguousSessionPrefixError(prefix, candidates)
        else:
            return None
        corrupt = candidates[chosen]
        if corrupt is not None:
            raise corrupt
        return chosen

    def tag_session(
        self,
        session_id: str,
        tenant_id: str,
        *,
        unless_held: tuple[EventIndex, int] | None = None,
    ) -> int | None:
        """Assign *tenant_id* to a session and every persisted event.

        Returns the number of existing events tagged.  Retagging a session to
        a different tenant is rejected so a query boundary cannot be moved by
        accident.  The event hash chain is rebuilt while holding the same
        advisory lock used by append_event.

        *unless_held*, an (index, seq) pair, is for append_event: when a line
        of the stream, read through the index, already has the seq, nothing
        is tagged and None is returned. The check holds the lock the tag
        holds, so no writer can store the seq between the two.
        """
        session_id = validate_stored_id(session_id, "stored session ID")
        tenant_id = validate_tenant_id(tenant_id)
        self._session_file(session_id, "events.ndjson", "event stream")
        self._session_file(session_id, "meta.json", "session metadata")
        with self.write_lock():
            return self._tag_session_locked(session_id, tenant_id, unless_held=unless_held)

    def _tag_session_locked(
        self,
        session_id: str,
        tenant_id: str,
        *,
        unless_held: tuple[EventIndex, int] | None = None,
    ) -> int | None:
        """Do the work of tag_session. The caller holds the store write lock."""
        session_id = validate_stored_id(session_id, "stored session ID")
        tenant_id = validate_tenant_id(tenant_id)
        path = self._session_file(session_id, "events.ndjson", "event stream")
        meta_path = self._session_file(session_id, "meta.json", "session metadata")
        if unless_held is not None:
            index, seq = unless_held
            if index.read(path).holds(seq):
                return None
        meta = self.load_meta(session_id)
        meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
        self._store_file("tenant-audit.ndjson", "tenant audit")
        if meta.tenant_id and meta.tenant_id != tenant_id:
            raise ValueError(
                f"session {session_id} is already assigned to tenant {meta.tenant_id!r}"
            )
        self._enforce_tag_tenant_links(meta, tenant_id)
        # Read the bytes untranslated so a rollback restores them exactly,
        # including CRLF endings written by older Windows versions.
        raw_text = (
            path.read_bytes().decode("utf-8", "surrogateescape")
            if path.exists() else ""
        )
        refuse_lines_not_utf8(session_id, raw_text)
        raw_lines = [line for line in _split_lf_lines(raw_text) if line]
        for raw_line in raw_lines:
            event = TraceEvent.from_json(raw_line)
            if event.session_id and event.session_id != session_id:
                raise ValueError("event session ID does not match its directory")
            event.tenant_id = validate_optional_tenant_id(event.tenant_id)
            if event.tenant_id and event.tenant_id != tenant_id:
                raise ValueError(f"event {event.event_id} belongs to another tenant")
        previous_terminal_hash = (
            hashlib.sha256(raw_lines[-1].encode()).hexdigest() if raw_lines else ""
        )
        original_meta_text = meta_path.read_bytes().decode("utf-8")
        operation_id = uuid.uuid4().hex
        journal_dir = self._journal_dir()
        journal_dir.mkdir(parents=True, exist_ok=True)
        journal_path = journal_dir / f"tag-{operation_id}.json"
        record = {
            "operation": "tag_session",
            "operation_id": operation_id,
            "session_id": session_id,
            "tenant_id": tenant_id,
            "phase": "intent",
            "previous_terminal_hash": previous_terminal_hash,
        }
        _write_atomic(journal_path, json.dumps(record, separators=(",", ":")))
        try:
            return self._complete_tag_journal_locked(journal_path, record)
        except Exception:
            # Once both trace files are durable, commit/committed phases
            # are roll-forward only. This prevents a post-audit failure
            # from rolling data back while leaving false audit evidence.
            if record.get("phase") in {"commit", "committed"}:
                raise
            # Pre-commit exceptions can safely restore the exact input.
            _write_atomic(path, raw_text)
            if meta_path.read_bytes().decode("utf-8") != original_meta_text:
                _write_atomic(meta_path, original_meta_text)
            journal_path.unlink(missing_ok=True)
            _fsync_directory(journal_path.parent)
            raise

    def annotations_path(self, session_id: str) -> Path:
        """Return the path to the annotations sidecar file."""
        return self._session_file(
            session_id, "annotations.jsonl", "annotations sidecar"
        )

    def eval_results_path(self, session_id: str) -> Path:
        """Return the path to the eval results that `eval run` and `eval ci` write."""
        return self._session_file(session_id, "eval.json", "eval results")
