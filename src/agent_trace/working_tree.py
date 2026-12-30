"""Record what changed in the git working tree while a session ran.

An edit made through the shell leaves no file event: ``sed -i``, ``cp``,
``python - <<E`` and a script can all write a file the trace never names. So
the session-start and session-end hooks record the state of the working tree,
as ``working_tree`` in the event's data::

    {"version": 1, "head": "1f0c2e9a7b3d",
     "changes": [{"path": "invoice.py", "added": 7, "removed": 4},
                 {"path": "old.py", "added": 0, "removed": 9, "deleted": true},
                 {"path": "notes.txt"}],
     "tree_digest": "<32 hex digits>", "duration_ms": 80}

``changes`` lists what differs from ``head``, with git's line counts. An
untracked file and a binary file have none. When there is no state to record,
``unavailable`` holds one of ``code_state.REASONS`` instead, and outside a git
repository the field is left out.

The state at the end also has ``since_start``: the paths whose content is not
what it was when the session started. ``changes`` alone cannot say that. A file
can have been changed before the session, the counts can stay the same after
another edit, and a commit empties the list. The start hook therefore keeps the
blob IDs in a state file beside the trace, which the end hook reads and removes.
No content and no blob ID is stored in the trace.

When HEAD moved, only what is not committed and what the reflog says was
committed or reverted here counts. What a pull, a merge, a rebase or a checkout
brought in was not written by the session.

:func:`working_tree_report` compares ``since_start`` with the file events of the
session. ``explain``, ``health`` and ``review`` show the paths no event names.
The agent can write the state file, so both events have its ``state_digest``,
and a session whose two digests differ is not compared.

Git runs as :mod:`agent_trace.code_state` runs it: on a temporary index and a
copy of the config, with a time limit, and never with a command that the
repository's own config names.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .code_state import (
    GIT_ERROR,
    NOT_A_REPOSITORY,
    _OBJECT_ID,
    _elapsed_ms,
    _files_since,
    _Git,
    _index_working_files,
    _inside,
    _is_under,
    _unavailable,
    _Unavailable,
    _working_changes,
)
from .event_data import WORKING_TREE_KEY, edited_paths, object_field, str_list_field
from .fileutil import open_regular_file, write_atomic
from .global_scope import git_root
from .models import EventType, TraceEvent, usable_count, usable_time
from .session_paths import normalise_path, resolve_path, session_cwd, shell_writes

if TYPE_CHECKING:
    from .store import TraceStore

VERSION = 1
START_TIME_LIMIT = 1.0  # seconds
# Agents stop a session-end hook early (Codex after 1 to 3 seconds), and the
# session_end event is written after the capture.
END_TIME_LIMIT = 0.8
_MAX_STATE = 4 * 1024 * 1024  # bytes
_MAX_LINKS = 1000
_HEAD_DIGITS = 12
_DIGEST_DIGITS = 32  # 40 or more would be redacted as a secret
_STATE_CHANGED = "state_changed"

# A reflog line of a commit made here. Git writes "commit (merge)" and
# "commit (cherry-pick)" for work that came from somewhere else.
_COMMITTED = re.compile(
    rb"(?P<old>[0-9a-f]{40,64}) (?P<new>[0-9a-f]{40,64}) [^\t]*\t(?:commit(?: \((?:amend|initial)\))?|revert): "
)


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------

def record_start(directory: str | None, trace_dir: Path, state_file: Path | None) -> dict[str, Any] | None:
    """Return the state a session starts with, and keep in *state_file*, if any, what the end needs."""
    state, kept = _record(directory, trace_dir, START_TIME_LIMIT, None)
    if state_file is None:
        return state
    try:
        if kept is None:
            state_file.unlink(missing_ok=True)
        else:
            state["state_digest"] = _state_digest(kept)
            write_atomic(state_file, json.dumps(kept), mode=0o600)
    except (OSError, ValueError):
        pass  # the end then has no since_start
    return state


def record_end(directory: str | None, trace_dir: Path, state_file: Path) -> dict[str, Any] | None:
    """Return the state a session ends with, compared with the one in *state_file*."""
    start = _read_state(state_file)
    if start is not None and not _holds(start["directory"], directory, trace_dir):
        start = None
    # The agent can have changed directory since, even to another repository.
    state = _record(start["directory"] if start else directory, trace_dir, END_TIME_LIMIT, start)[0]
    if state is not None and "since_start" in state:
        state["state_digest"] = _state_digest(start)
    return state


def _holds(started: str, directory: str | None, trace_dir: Path) -> bool:
    """Return True when *started* is in the same repository as the end's directory or the traces.

    *started* is from the state file, and must not lead git to a repository
    the session has nothing to do with, such as one that only contains the
    session's repository.
    """
    root = git_root(Path(os.path.realpath(started)))
    return root is not None and root in {
        git_root(Path(os.path.realpath(path))) for path in (directory or os.getcwd(), trace_dir)
    }


def _state_digest(kept: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(kept, sort_keys=True).encode("utf-8")).hexdigest()[:_DIGEST_DIGITS]


def _read_state(path: Path) -> dict[str, Any] | None:
    """Return the state the start hook kept, or None.

    The agent can write this file, and what it holds is passed to git outside
    the agent's sandbox, so every value must be of the kind the hook wrote.
    """
    try:
        with open(open_regular_file(path), "rb") as file:
            text = file.read(_MAX_STATE + 1)
        state = json.loads(text) if len(text) <= _MAX_STATE else None
        if (
            isinstance(state["directory"], str) and _OBJECT_ID.fullmatch(state["head"])
            and type(state["reflog"]) is int and state["reflog"] >= 0
            and usable_time(state["time"]) is not None
            and isinstance(state["files"], dict)
            and all(isinstance(value, str) and _in_repository(path) for path, value in state["files"].items())
        ):
            return state
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def _in_repository(path: str) -> bool:
    """Return True for a path as git lists it, which cannot lead out of the repository."""
    return path[1:2] != ":" and "\\" not in path and not {"", ".", ".."}.intersection(path.split("/"))


def _record(
    directory: str | None, trace_dir: Path, limit: float, start: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return the state for the event and the one for the state file. Never raises."""
    started = time.monotonic()
    try:
        state, kept = _capture(Path(directory or os.getcwd()), trace_dir, started + limit, start)
    except _Unavailable as exc:
        if exc.reason == NOT_A_REPOSITORY:
            return None, None
        return _unavailable(exc.reason, _elapsed_ms(started)), None
    except (Exception, KeyboardInterrupt):  # an interrupt must not lose the event
        return _unavailable(GIT_ERROR, _elapsed_ms(started)), None
    return {"version": VERSION, **state, "duration_ms": _elapsed_ms(started)}, kept


def _capture(
    directory: Path, trace_dir: Path, deadline: float, start: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not directory.is_dir():  # such as a worktree that is gone; a parent could be in another repository
        raise _Unavailable(NOT_A_REPOSITORY)
    real = os.path.realpath(directory)
    found = git_root(Path(real))
    if found is None:
        raise _Unavailable(NOT_A_REPOSITORY)
    with tempfile.TemporaryDirectory(prefix="agent-strace-", ignore_cleanup_errors=True) as temporary:
        git = _Git(str(found), Path(temporary), deadline)
        # Before open(): its copy of the repository has no reflog.
        reflog = os.path.join(found, os.fsdecode(git.run("rev-parse", "--git-path", "logs/HEAD").rstrip(b"\r\n")))
        root, head = git.open()
        changed = _working_changes(git, root, trace_dir)
        # The slowest call, so only when it has something to count, and before
        # the index has blob IDs whose content git does not have.
        counts = _line_counts(git.run(
            "diff", "--numstat", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", head, "--",
        )) if changed.tracked or changed.deleted else {}
        _index_working_files(git, changed)
        files = _by_path(_files_since(git, head), root) if changed.any() else {}
        changes = [
            {"path": path, **counts.get(path, {}), **({"deleted": True} if state == _DELETED else {})}
            for path, state in sorted(files.items())
        ]
        state: dict[str, Any] = {
            "head": head[:_HEAD_DIGITS],
            "changes": changes,
            "tree_digest": _digest(changes, files),
        }
        real_root = os.path.realpath(root)
        prefix = os.path.relpath(real, real_root).replace(os.sep, "/")
        if prefix != ".":
            state["directory"] = prefix
        if os.path.normcase(real) != os.path.normcase(os.path.abspath(directory)):
            state["root"] = real_root.replace(os.sep, "/")
        if start is not None:
            state["since_start"] = _since_start(
                git, root, start, head, files, changes,
                _committed_paths(git, reflog, start["reflog"], _inside(root, trace_dir), Path(temporary) / "reflog")
                if head != start["head"] else set(),
            )
    return state, {"directory": real, "head": head, "reflog": _size(reflog), "time": time.time(), "files": files}


_DELETED = "deleted"
_SENSITIVE = "sensitive"


def _by_path(files: Iterable[Mapping[str, Any]], root: str) -> dict[str, str]:
    """Return the content of each changed file, as text to compare."""
    return {
        entry["path"]: (
            _sensitive(os.path.join(root, entry["path"])) if "omitted" in entry
            else _DELETED if "deleted" in entry
            else f"{entry['mode']} {entry['blob']}"
        )
        for entry in files
    }


def _sensitive(path: str) -> str:
    """Return the size and time of a sensitive file: no hash of it is kept, not even beside the trace."""
    try:
        status = os.lstat(path)
    except OSError:
        return _DELETED
    return f"{_SENSITIVE} {status.st_size} {status.st_mtime_ns}"


def _line_counts(numstat: bytes) -> dict[str, dict[str, int]]:
    """Read ``diff --numstat -z`` output. A binary file has "-" for both counts."""
    counts = {}
    for record in numstat.split(b"\0"):
        added, _, rest = record.partition(b"\t")
        removed, _, path = rest.partition(b"\t")
        if added.isdigit() and removed.isdigit():
            counts[path.decode("utf-8", "surrogateescape")] = {"added": int(added), "removed": int(removed)}
    return counts


def _digest(changes: Sequence[Mapping[str, Any]], files: Mapping[str, str]) -> str:
    listed = json.dumps([
        [change, _SENSITIVE if (state := files[change["path"]]).startswith(_SENSITIVE) else state]
        for change in changes
    ], sort_keys=True)
    return hashlib.sha256(listed.encode("utf-8")).hexdigest()[:_DIGEST_DIGITS]


def _since_start(
    git: _Git, root: str, start: Mapping[str, Any], head: str, files: Mapping[str, str],
    changes: Sequence[Mapping[str, Any]], committed: set[str],
) -> list[dict[str, Any]]:
    """Return the paths whose content differs from the start of the session."""
    before = start["files"]
    if head == start["head"]:
        now: Mapping[str, str] = files
        candidates = {*files, *before}
    else:
        now = _by_path(_files_since(git, start["head"]), root)
        # A file that was changed at the start and now is as in that HEAD was put back.
        candidates = {*files, *committed, *(path for path in before if path not in now)}
    # A path in neither has the content of the start's HEAD.
    paths = [path for path in sorted(candidates) if now.get(path) != before.get(path)]
    if not paths:
        return []
    indexed, links = _index_entries(git, root)
    paths = [path for path in paths if not _only_ignore_rules(os.path.join(root, path), path, before, indexed, start)]
    listed = {change["path"]: change for change in changes}
    result = []
    for path in paths:
        if path not in before and path in listed and head == start["head"]:
            result.append(dict(listed[path]))  # every counted line is from this session
        else:
            result.append({"path": path, **({"deleted": True} if now.get(path) == _DELETED else {})})
        names = [link + path[len(target):] for link, target in links if _is_at_or_under(path, target)]
        if names:
            result[-1]["links"] = names
    return result


def _is_at_or_under(path: str, directory: str) -> bool:
    return path == directory or path.startswith(directory + "/")


def _index_entries(git: _Git, root: str) -> tuple[set[str], list[tuple[str, str]]]:
    """Return the paths in the index, and each symlink that leads to another path in the repository."""
    paths, links = set(), []
    real_root = os.path.realpath(root)
    for record in git.run("ls-files", "-s", "-z").split(b"\0"):
        entry, _, name = record.partition(b"\t")
        path = name.decode("utf-8", "surrogateescape")
        paths.add(path)
        if entry.startswith(b"120000 ") and len(links) < _MAX_LINKS:
            target = os.path.relpath(os.path.realpath(os.path.join(root, path)), real_root).replace(os.sep, "/")
            if target.split("/")[0] not in ("..", "."):
                links.append((path, target))
    return paths, links


def _only_ignore_rules(
    file: str, path: str, before: Mapping[str, str], indexed: set[str], start: Mapping[str, Any],
) -> bool:
    """Return True when only the ignore rules changed, not the file."""
    try:
        status = os.lstat(file)
    except OSError:
        return False
    if path in before:
        return path not in indexed  # untracked then, ignored now
    # Ignored then, listed now. The margin is for file systems with coarse times.
    return max(status.st_mtime, status.st_ctime) < start["time"] - 2


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _committed_paths(git: _Git, reflog: str, offset: int, traces: bytes, copy: Path) -> set[str]:
    """Return the paths of the commits the reflog gained after its first *offset* bytes.

    Empty when the repository keeps no reflog. *copy* is where to copy it to.
    """
    git._copy(reflog, copy)
    if not copy.exists():
        return set()
    with copy.open("rb") as file:
        file.seek(offset)
        commits = [
            # The first commit of a branch without history has no old one.
            (found["new"],) if not found["old"].strip(b"0") else found.group("new", "old")
            for line in file if (found := _COMMITTED.match(line))
        ]
    if not commits:
        return set()
    # "<commit> <parent>" compares the two, so an amended commit is compared
    # with the one it replaced.
    listed = git.run(
        "diff-tree", "--stdin", "--root", "-r", "--no-commit-id", "--name-only", "-z", "--no-renames",
        stdin=b"".join(b" ".join(pair) + b"\n" for pair in commits),
    )
    return {
        path.decode("utf-8", "surrogateescape")
        for path in listed.split(b"\0") if path and not _is_under(path, traces)
    }


# ---------------------------------------------------------------------------
# Comparison with the file events
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class UnrecordedChange:
    """A file whose content changed during a session that has no file event for it.

    ``path`` is relative to the repository's root. ``shell_target`` is true
    when a recorded shell command names the file as a redirect or ``tee`` target.
    """

    path: str
    added: int | None = None
    removed: int | None = None
    deleted: bool = False
    shell_target: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"path": self.path}
        if self.added is not None and self.removed is not None:
            data.update(added=self.added, removed=self.removed)
        if self.deleted:
            data["deleted"] = True
        if self.shell_target:
            data["shell_target"] = True
        return data

    def describe(self) -> str:
        """Return the notes shown after the path, or ""."""
        notes = []
        if self.deleted:
            notes.append("deleted")
        elif self.added is not None and self.removed is not None:
            notes.append(f"+{self.added} -{self.removed}")
        if self.shell_target:
            notes.append("shell redirect")
        return f" ({', '.join(notes)})" if notes else ""


@dataclass(frozen=True)
class WorkingTreeReport:
    """What the recorded states say about one session.

    ``compared`` is true when an end was compared with its start. If not,
    ``unavailable`` can say why: a reason of ``code_state``, or
    ``state_changed`` when the state file was not the one the start wrote.
    """

    compared: bool
    unavailable: str
    unrecorded: tuple[UnrecordedChange, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "compared": self.compared,
            "unavailable": self.unavailable or None,
            "unrecorded_change": [change.to_dict() for change in self.unrecorded],
        }


def working_tree_report(
    events: Sequence[TraceEvent], others: Iterable[Sequence[TraceEvent]] = (),
) -> WorkingTreeReport | None:
    """Compare the working tree of a session with its file events.

    A write that one of *others*, such as a subagent's session, recorded
    counts too. None when the session recorded no state.
    """
    events = _readable(events)
    states = [state for event in events if (state := _state(event)) is not None]
    if not states:
        return None
    changed: dict[str, Mapping[str, Any]] = {}
    ends, reasons, digest = [], [], None
    for state in states:
        if reason := _text(state.get("unavailable")):
            reasons.append(reason)
        if not isinstance(state.get("since_start"), list):
            digest = state.get("state_digest", digest)  # a start that kept the first state has none
        elif state.get("state_digest") == digest:
            ends.append(state)
        else:
            reasons.append(_STATE_CHANGED)
    for state in ends:
        changed.update(
            (entry["path"], entry) for entry in state["since_start"]
            if isinstance(entry, Mapping) and isinstance(entry.get("path"), str)
        )
    unrecorded: list[UnrecordedChange] = []
    if changed:
        edited, targets = _Paths(), _Paths()
        for group in (events, *map(_readable, others)):
            edits = _edits(group)
            place = _Place()
            for index, event in enumerate(group):
                place = _Place.of(event) or place
                for path in edits.get(index, ()):
                    edited.add(path, place)
                for path in shell_writes(event, place.cwd):
                    targets.add(path, place)
        unrecorded = [
            UnrecordedChange(
                path,
                *_counts(entry),
                deleted=entry.get("deleted") is True,
                shell_target=path in targets,
            )
            for path, entry in sorted(changed.items())
            if not any(name in edited for name in (path, *str_list_field(entry, "links", ())))
        ]
    return WorkingTreeReport(bool(ends), "" if ends else next(iter(reasons), ""), tuple(unrecorded))


def session_working_tree(
    store: TraceStore, session_id: str, events: Sequence[TraceEvent], others: Sequence[Sequence[TraceEvent]] = (),
) -> WorkingTreeReport | None:
    """Return the report of a stored session, with its subagents' sessions read when they matter."""
    report = working_tree_report(events, others)
    if report is None or not report.unrecorded:
        return report
    children = list(_descendant_events(store, session_id))
    return working_tree_report(events, [*others, *children]) if children else report


def _descendant_events(store: TraceStore, session_id: str) -> Iterator[list[TraceEvent]]:
    children: dict[str, list[str]] = {}
    for meta in store.list_sessions():
        if isinstance(meta.parent_session_id, str) and meta.parent_session_id:
            children.setdefault(meta.parent_session_id, []).append(meta.session_id)
    seen, queue = {session_id}, [session_id]
    while queue:
        for child in children.get(queue.pop(), ()):
            if child in seen:
                continue
            seen.add(child)
            queue.append(child)
            try:
                yield store.load_events(child)
            except (OSError, ValueError, TypeError, KeyError):
                continue


def _state(event: TraceEvent) -> Mapping[str, Any] | None:
    if event.event_type not in (EventType.SESSION_START, EventType.SESSION_END) or not isinstance(event.data, Mapping):
        return None
    return object_field(event.data, WORKING_TREE_KEY)


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _counts(entry: Mapping[str, Any]) -> tuple[int | None, int | None]:
    if "added" not in entry or "removed" not in entry:
        return None, None
    return usable_count(entry["added"]), usable_count(entry["removed"])


def _readable(events: Sequence[TraceEvent]) -> list[TraceEvent]:
    return [event for event in events if isinstance(event.data, Mapping)]


def _edits(events: Sequence[TraceEvent]) -> dict[int, list[str]]:
    """Return the paths of each edit, by index. An edit that is known to have failed is left out."""
    from .own_scripts import edits_by_event, readable_events  # that module loads the PR comment

    positions = readable_events(events)
    found = edits_by_event([events[position] for position in positions])
    edits = {positions[index]: paths for index, paths in found.items()}
    # Without a usable time, an edit cannot be joined to its result. It still names its file.
    for index in {*range(len(events))}.difference(positions):
        edits[index] = edited_paths(events[index])
    return edits


@dataclass(frozen=True)
class _Place:
    """Where the agent worked, from a session start: ``directory`` of the repository at ``root``."""

    cwd: str = ""
    directory: str = ""
    root: str = ""

    @classmethod
    def of(cls, event: TraceEvent) -> _Place | None:
        cwd = session_cwd([event])
        if not cwd:
            return None
        state = _state(event) or {}
        return cls(cwd, _text(state.get("directory")), _text(state.get("root")))

    def in_repository(self, path: str) -> str | None:
        """Return *path* relative to the repository's root, or None when it is outside."""
        path = resolve_path(path, self.cwd)
        inside = normalise_path(path, self.cwd)
        if not _is_absolute(inside):
            return posixpath.normpath(posixpath.join(self.directory, inside))
        roots = [self.root]
        if not self.directory:
            roots.append(self.cwd)
        elif self.cwd.endswith("/" + self.directory):
            roots.append(self.cwd[:-len(self.directory) - 1])
        for root in filter(None, roots):
            inside = normalise_path(path, root)
            if not _is_absolute(inside):
                return inside
        return None


def _is_absolute(path: str) -> bool:
    return path.startswith("/") or path[1:3] == ":/"


class _Paths:
    """Recorded paths, to look up by their path in the repository.

    Case does not count: on a case-insensitive disk the agent and git can
    write one name in two ways.
    """

    def __init__(self) -> None:
        self._paths: set[str] = set()

    def add(self, path: str, place: _Place) -> None:
        if place.cwd:
            found = place.in_repository(path)
            if found is not None:
                self._paths.add(found.casefold())
            return
        # Without a directory to resolve it, any end of the path can be the one in the repository.
        parts = resolve_path(path).replace("\\", "/").casefold().strip("/").split("/")
        self._paths.update("/".join(parts[index:]) for index in range(len(parts)))

    def __contains__(self, path: str) -> bool:
        return path.casefold() in self._paths


__all__ = [
    "UnrecordedChange", "WorkingTreeReport", "record_end", "record_start", "session_working_tree",
    "working_tree_report",
]
