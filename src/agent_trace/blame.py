"""Find the session and event that wrote a line: ``agent-strace blame FILE:LINE``.

1. ``git blame`` names the commit the line comes from.
2. The commit is linked to sessions: by its ``Agent-Strace-Session`` and
   ``Amp-Thread-ID`` trailers when it has any, else as ``review`` links a pull
   request to the sessions that wrote its files (see
   :class:`agent_trace.reviewability._LinkContext`), here for one file and one
   commit.
3. The writes those sessions made to the file before the commit are followed
   in time order, to find the one that added the line (see :class:`_Copies`).

The confidence says how far that got: ``exact`` when a recorded write added
the line and no later one took it out, ``commit_linked`` when a session is
linked to the commit but no such write is recorded, and ``unknown`` otherwise.

Only git and the trace store are read, and nothing is written. Trailers and
traces are untrusted input: IDs, tool names and prompts print through
``inert``, and a prompt is redacted before it is cut short. The line's own
text is never printed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from .cognitive_debt import _DIFF_KEYS, _EDIT_PAIRS, _PATCH_SECTION, _patch_text
from .correlation import correlate_tool_events
from .event_data import (
    PATCH_TOOLS,
    app_generated_prompt,
    edited_paths,
    event_id_of,
    is_edit,
    parent_id_of,
    require_object_event_data,
    require_usable_timestamps,
    str_field,
    tool_arguments,
)
from .external_evidence import AMP_THREAD_TRAILER, AMP_THREAD_URL
from .fileutil import split_lf_lines
from .inert import inert
from .models import EventType, SessionMeta, TraceEvent, usable_text, usable_time
from .pr_comment import _patch_refused, _unapplied_patches
from .redact import redact_value
from .review_note import MAX_SESSIONS, _git_error, _git_text, _run_git
from .reviewability import (
    _MAX_LINK_SCAN,
    _WINDOW_AFTER,
    _WINDOW_BEFORE,
    LINK_LABELS,
    PRFiles,
    _event_time,
    _event_writes,
    _LinkContext,
    _SessionData,
    _written_path,
)
from .session_paths import normalise_path, session_cwd
from .store import TraceStore

SCHEMA_VERSION = 1
EXACT, COMMIT_LINKED, UNKNOWN = "exact", "commit_linked", "unknown"
TRAILERS = ("Agent-Strace-Session", AMP_THREAD_TRAILER)
TRAILER_LINK = "commit_trailer"

_LABELS = {
    TRAILER_LINK: "named by a trailer in the commit",
    "file_overlap": "session wrote the file",
    "file_overlap_unverified": "session wrote the file, but its repository is not known",
}
_WEAK_LINK = "file_overlap_unverified"
_PROMPT_CHARS = 120
# Lines compared on each side of the line when a file holds its text more than once.
_CONTEXT_LINES = 10
# Copies of the line followed in one file. The ones least like the line are left out.
_MAX_COPIES = 200
# Keys that hold a whole file, and keys that can hold a part of one.
_FILE_KEYS = ("content", "file_text")
_PART_KEYS = ("new_source", "code_edit", "text", "replacement")
_UNCOMMITTED = re.compile(r"0+")
_WORD = re.compile(r"\w")


class BlameError(ValueError):
    """The line cannot be blamed: bad argument, no repository, or git failed."""


# ---------------------------------------------------------------------------
# The line and its commit
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BlamedLine:
    """One line, as ``git blame`` gives it.

    ``commit`` is "" for a line that is not committed. ``path`` and
    ``number`` are the file and the line in that commit, which can differ
    from the ones asked for. ``time`` is when it was committed, or now.
    ``window`` is when a session can have worked on it. ``context`` is the
    file in that commit, by line, and ``namesakes`` are the paths there or in
    the index with the same file name, its own included. ``cut`` is True when
    the history ends at this commit because the clone is shallow.
    """

    commit: str
    path: str
    number: int
    text: str
    time: float
    window: tuple[float, float]
    context: tuple[str, ...] = ()
    namesakes: tuple[str, ...] = ()
    trailers: tuple[str, ...] = ()
    cut: bool = False


def parse_target(value: str) -> tuple[str, int]:
    """Split ``FILE:LINE``. The last colon counts, so ``C:\\x.py:3`` works."""
    path, _, line = value.rpartition(":")
    if not path or not re.fullmatch(r"[0-9]{1,9}", line) or not int(line):
        raise BlameError(f"expected FILE:LINE with a line number from 1, got {value!r}")
    return path, int(line)


def _lines(data: bytes) -> tuple[str, ...]:
    return tuple(split_lf_lines(data.decode("utf-8", "replace")))


def _namesakes(path: str, commit: str, cwd: str) -> tuple[str, ...]:
    """Return *path* and the other files with its file name, in the index or in *commit*."""
    name = path.rpartition("/")[2]
    same = {path}
    commands = [["ls-files", "-z", "--full-name", "--", ":/"]]
    if commit:
        commands.append(["ls-tree", "-r", "-z", "--name-only", "--full-tree", commit])
    for args in commands:
        result = _run_git(args, cwd=cwd)
        if result is not None and result.returncode == 0:
            listed = result.stdout.decode("utf-8", "replace").split("\0")
            same.update(other for other in listed if other.rpartition("/")[2] == name)
    return tuple(sorted(same))


def _unquoted(path: str) -> str:
    """Undo git's C quoting of a path with a quote, backslash or control character."""
    if not (len(path) > 1 and path.startswith('"') and path.endswith('"')):
        return path
    names = {"a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r"}
    return re.sub(
        r"\\([0-7]{3}|.)",
        lambda match: chr(int(match[1], 8)) if len(match[1]) == 3 else names.get(match[1], match[1]),
        path[1:-1],
    )


def _uncommitted(file: Path, name: str, line: int, text: str | None = None) -> BlamedLine:
    """Return a line of the working tree that no commit has. *text* is read from *file* if None."""
    cwd, now = str(file.parent), time.time()
    try:
        context = _lines(file.read_bytes())
    except OSError:
        context = ()
    if text is None:
        if line > len(context):
            raise BlameError(f"{inert(name)} has only {len(context)} lines")
        text = context[line - 1]
    return BlamedLine(
        "", name, line, text, now, (now - _WINDOW_BEFORE, now + _WINDOW_AFTER), context,
        _namesakes(name, "", cwd),
    )


def _untracked_name(file: Path) -> str:
    """Return the repository path of a file git does not track, or "" for any other."""
    cwd = str(file.parent)
    # 1 is for a path that is not in the index, 128 for no repository.
    listed = _run_git(["ls-files", "--error-unmatch", "--", f":(literal){file.name}"], cwd=cwd)
    if listed is None or listed.returncode != 1:
        return ""
    prefix = _git_text(["rev-parse", "--show-prefix"], cwd=cwd)
    return "" if prefix is None else prefix.removesuffix("\n") + file.name


def blame_line(path: str, line: int) -> BlamedLine:
    """Run ``git blame`` for one line of the working tree file."""
    file = Path(path)
    if not file.is_file():
        raise BlameError(f"no such file: {inert(path)}")
    cwd = str(file.parent)
    result = _run_git(
        ["-c", "core.quotePath=false", "blame", "--porcelain", "--no-textconv",
         "-L", f"{line},{line}", "--", file.name],
        cwd=cwd,
    )
    if result is None or result.returncode != 0:
        # git blame does not read a file that was never added.
        untracked = _untracked_name(file)
        if untracked:
            return _uncommitted(file, untracked, line)
        raise BlameError(f"git blame failed: {_git_error(result)}")
    rows = result.stdout.decode("utf-8", "replace").split("\n")
    first = rows[0].split(" ")
    header: dict[str, str] = {}
    text = ""
    for row in rows[1:]:
        if row.startswith("\t"):
            text = row[1:]
            break
        key, _, value = row.partition(" ")
        header[key] = value
    try:
        commit, number = first[0], int(first[1])
        times = [int(header[key]) for key in ("author-time", "committer-time")]
        name = _unquoted(header["filename"])
    except (IndexError, KeyError, ValueError):
        raise BlameError("git blame gave output that could not be read") from None
    if _UNCOMMITTED.fullmatch(commit):
        return _uncommitted(file, name, line, text)
    blob = _run_git(["cat-file", "blob", f"{commit}:{name}"], cwd=cwd)
    trailers = _git_text(
        ["-c", "log.showSignature=false", "show", "-s",
         f"--format=%(trailers:{','.join(f'key={key}' for key in TRAILERS)},valueonly)",
         commit, "--"],
        cwd=cwd,
    )
    # The oldest commit of a shallow clone is given every line older than it.
    cut = "boundary" in header and (
        _git_text(["rev-parse", "--is-shallow-repository"], cwd=cwd) or ""
    ).strip() == "true"
    return BlamedLine(
        commit, name, number, text, float(times[1]),
        (float(min(times) - _WINDOW_BEFORE), float(times[1] + _WINDOW_AFTER)),
        _lines(blob.stdout) if blob is not None and blob.returncode == 0 else (),
        _namesakes(name, commit, cwd),
        # Amp links the thread. A recorded or imported thread's session ID is the thread ID.
        tuple(dict.fromkeys(
            value.strip().removeprefix(AMP_THREAD_URL)
            for value in (trailers or "").split("\n") if value.strip()
        ))[:MAX_SESSIONS],
        cut,
    )


# ---------------------------------------------------------------------------
# What a write changed
# ---------------------------------------------------------------------------

@dataclass
class _Change:
    """The text one write took out of a file and put in, by line.

    ``whole`` says that ``new`` is the whole file, and ``part`` that it is a
    part of the file, which can repeat lines that were there. In a patch,
    None stands between two hunks, so lines on each side of it do not adjoin.
    """

    old: list[str | None] = field(default_factory=list)
    new: list[str | None] = field(default_factory=list)
    whole: bool = False
    part: bool = False

    def add(self, row: str) -> None:
        """Add one line of a patch or a unified diff."""
        if row.startswith("@@"):
            self.old.append(None)
            self.new.append(None)
        elif row.startswith("-"):
            self.old.append(row[1:])
        elif row.startswith("+"):
            self.new.append(row[1:])
        elif row.startswith(" ") or not row:
            self.old.append(row[1:])
            self.new.append(row[1:])


def _diff_change(text: str) -> _Change:
    """Read a unified diff. Lines before its first hunk are headers."""
    change = _Change()
    rows = split_lf_lines(text)
    start = next((index for index, row in enumerate(rows) if row.startswith("@@")), 0)
    for row in rows[start:]:
        change.add(row)
    return change


def _patch_changes(text: str) -> Iterator[tuple[str, _Change]]:
    """Yield the path and change of each file section of an ``apply_patch`` text."""
    path, change = "", _Change()
    for row in split_lf_lines(text):
        match = _PATCH_SECTION.match(row)
        if match and match[1] == "Move to":
            path = match[2].strip() or path
        elif match:
            if path:
                yield path, change
            path, change = match[2].strip(), _Change(whole=match[1] != "Update File")
        elif not row.startswith("***"):
            change.add(row)
    if path:
        yield path, change


def _codex_changes(changes: object) -> Iterator[tuple[str, _Change]]:
    """Yield the path and change of each file in an imported Codex ``changes`` argument."""
    if isinstance(changes, Mapping):
        items = list(changes.items())
    elif isinstance(changes, list):
        items = [(change.get("path"), change) for change in changes if isinstance(change, Mapping)]
    else:
        return
    for path, change in items:
        if not isinstance(path, str) or not isinstance(change, Mapping):
            continue
        update, add, kind = change.get("update"), change.get("add"), change.get("kind")
        kind = kind.get("type") if isinstance(kind, Mapping) else kind or change.get("type")
        if isinstance(add, Mapping) or kind == "add":
            source = add if isinstance(add, Mapping) else change
            content = source.get("content", source.get("diff"))
            if isinstance(content, str):
                yield path, _Change(new=list(split_lf_lines(content)), whole=True)
            continue
        source = update if isinstance(update, Mapping) else change
        diff = source.get("unified_diff", source.get("diff"))
        if isinstance(diff, str):
            moved = source.get("move_path")
            yield moved if isinstance(moved, str) and moved else path, _diff_change(diff)


def _pair_change(source: Mapping[str, Any]) -> _Change | None:
    """Read an (old text, new text) edit, or None when *source* is not one."""
    for old_key, new_key in _EDIT_PAIRS:
        new = source.get(new_key)
        if isinstance(new, str):
            old = source.get(old_key)
            return _Change(list(split_lf_lines(old)) if isinstance(old, str) else [],
                           list(split_lf_lines(new)))
    return None


def _content_changes(source: Mapping[str, Any]) -> list[_Change]:
    """Read the changes that a one-file write records, in order."""
    edits = source.get("edits")
    if isinstance(edits, list):
        pairs = [_pair_change(edit) for edit in edits if isinstance(edit, Mapping)]
        known = [pair for pair in pairs if pair is not None]
        if known:
            return known
    pair = _pair_change(source)
    if pair is not None:
        return [pair]
    for key in (*_FILE_KEYS, *_PART_KEYS):
        value = source.get(key)
        if isinstance(value, str):
            whole = key in _FILE_KEYS
            return [_Change(new=list(split_lf_lines(value)), whole=whole, part=not whole)]
    for key in _DIFF_KEYS:
        value = source.get(key)
        if isinstance(value, str) and value:
            return [_diff_change(value)]
    return []


def _event_changes(event: TraceEvent) -> Iterator[tuple[str | None, _Change]]:
    """Yield what a write event changed. The path is None for the event's one file."""
    if event.event_type != EventType.TOOL_CALL:
        yield from ((None, change) for change in _content_changes(event.data))
        return
    args, raw = tool_arguments(event)
    if args.get("dryRun") is True:
        return
    if str_field(event.data, "tool_name", "").lower() in PATCH_TOOLS:
        patch = _patch_text(args, raw)
        if patch is not None:
            yield from _patch_changes(patch)
            return
        yield from _codex_changes(args.get("changes"))
    yield from ((None, change) for change in _content_changes(args))


# ---------------------------------------------------------------------------
# Following the line
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Session:
    """A session linked to the commit."""

    session_id: str
    link: str
    meta: SessionMeta
    events: list[TraceEvent]


@dataclass(frozen=True)
class _Write:
    """What event *index* of a session changed in the file, in the working tree *tree*."""

    when: float
    session: _Session
    index: int
    tree: str
    changes: tuple[_Change, ...]


@dataclass
class _Copy:
    """One place where the file holds the line's text.

    ``above`` and ``below`` are the lines next to it, or None when they are
    not known. ``agreeing`` counts the adjoining lines that are the commit's
    too, the line included. ``write`` is the write that added it.
    """

    above: str | None
    below: str | None
    agreeing: int
    write: _Write | None = None


# How two copies can be known to be the same one, surest first.
_SAME: tuple[Callable[[_Copy], object], ...] = (
    lambda copy: None if None in (copy.above, copy.below) else (copy.above, copy.below),
    lambda copy: copy.above,
    lambda copy: copy.below,
)


def _paired(old: list[_Copy], new: list[_Copy], *, near: bool = False) -> list[tuple[_Copy, _Copy]]:
    """Pair the copies that are the same one before and after a write.

    Copies are the same when a line next to them is. One with no known line
    next to it can be any of them. A single copy on both sides is the same
    one whatever is next to it, unless *near*.
    """
    if not near and len(old) == len(new) == 1:
        return [(old[0], new[0])]
    pairs: list[tuple[_Copy, _Copy]] = []

    def pair(before: _Copy, after: _Copy) -> None:
        pairs.append((before, after))
        taken.update((id(before), id(after)))

    taken: set[int] = set()
    for key in _SAME:
        places: dict[object, deque[_Copy]] = {}
        for copy in old:
            if id(copy) not in taken and key(copy) is not None:
                places.setdefault(key(copy), deque()).append(copy)
        for copy in new:
            if id(copy) not in taken and places.get(key(copy)):
                pair(places[key(copy)].popleft(), copy)
    left_old = [copy for copy in old if id(copy) not in taken]
    left_new = deque(copy for copy in new if id(copy) not in taken)
    bare = deque(copy for copy in left_new if copy.above is copy.below is None)
    for copy in left_old:
        if copy.above is copy.below is None:
            while left_new and id(left_new[0]) in taken:
                left_new.popleft()
            if left_new:
                pair(copy, left_new[0])
        else:
            while bare and id(bare[0]) in taken:
                bare.popleft()
            if bare:
                pair(copy, bare[0])
    return pairs


def _plain(rows: Sequence[str | None]) -> list[str | None]:
    """Leave out spaces at the end of lines, and a byte order mark."""
    plain = [row if row is None else row.rstrip() for row in rows]
    if plain and plain[0]:
        plain[0] = plain[0].removeprefix("\ufeff")
    return plain


def _plain_text(line: BlamedLine) -> str:
    """The text of *line*, as ``_plain`` gives it for a row of the file."""
    return (line.text.removeprefix("\ufeff") if line.number == 1 else line.text).rstrip()


class _Copies:
    """The copies of one line's text in a file, followed through the recorded writes.

    Give :meth:`read` each write in time order. A copy keeps the write that
    added it when a later write moves it, quotes it, or writes the whole file
    again, and is dropped when a write takes it out.
    """

    def __init__(self, line: BlamedLine) -> None:
        context, at = _plain(line.context), line.number - 1
        self.text = _plain_text(line)
        # Without the commit's own file, the line stands alone.
        if not 0 <= at < len(context) or context[at] != self.text:
            context, at = [self.text], 0
        self.before = context[max(0, at - _CONTEXT_LINES):at][::-1]
        self.after = context[at + 1:at + 1 + _CONTEXT_LINES]
        self.live: list[_Copy] = []

    def _in(self, rows: list[str | None], write: _Write, whole: bool = False) -> list[_Copy]:
        """The copies *rows* hold."""
        copies = []
        # The ends of a whole file are known; no line can hold these.
        top, bottom = ("\n^", "\n$") if whole else (None, None)
        for at, row in enumerate(rows):
            if row != self.text:
                continue
            same = [row]
            for wanted, step in ((self.before, -1), (self.after, 1)):
                place = at + step
                for text in wanted:
                    if not 0 <= place < len(rows) or rows[place] != text:
                        break
                    same.append(text)
                    place += step
            copies.append(_Copy(
                rows[at - 1] if at else top,
                rows[at + 1] if at + 1 < len(rows) else bottom,
                # Lines such as a lone brace are in every file.
                len(same) if any(_WORD.search(text) for text in same) else 0,
                write,
            ))
        return self._closest(copies)

    @staticmethod
    def _closest(copies: list[_Copy]) -> list[_Copy]:
        if len(copies) <= _MAX_COPIES:
            return copies
        return sorted(copies, key=lambda copy: -copy.agreeing)[:_MAX_COPIES]

    def read(self, write: _Write) -> None:
        for change in write.changes:
            new = self._in(_plain(change.new), write, change.whole)
            if change.whole or change.part:
                pairs = _paired(self.live, new, near=change.part)
                for before, after in pairs:
                    after.write = before.write
                if change.part:
                    kept = {id(before) for before, _ in pairs}
                    new = [copy for copy in self.live if id(copy) not in kept] + new
                self.live = self._closest(new)
                continue
            old = self._in(_plain(change.old), write)
            if not old and not new:
                continue
            here = {id(before): copy for copy, before in _paired(self.live, old, near=True)}
            stays = {id(after): before for before, after in _paired(old, new)}
            gone = {id(copy) for copy in here.values()}
            live = [copy for copy in self.live if id(copy) not in gone]
            for copy in new:
                before = stays.get(id(copy))
                if before is None:
                    live.append(copy)
                    continue
                # A copy that was there before the first recorded write has none.
                known = here.get(id(before))
                if known is not None:
                    live.append(_Copy(copy.above or known.above, copy.below or known.below,
                                      max(copy.agreeing, known.agreeing), known.write))
            self.live = self._closest(live)

    def best(self) -> _Copy | None:
        """The copy most like the line, or None."""
        return max((copy for copy in self.live if copy.agreeing),
                   key=lambda copy: copy.agreeing, default=None)


def _writes(session: _Session, data: _SessionData, context: _LinkContext, path: str) -> list[_Write]:
    """Return the writes a session made to *path* in the window, in recorded order."""
    events = session.events
    cwd = session_cwd(events)
    unapplied = _unapplied_patches(events)
    refused = {
        call for result, call in correlate_tool_events(events).outcome_calls.items()
        if _patch_refused(events[result])
    }
    calls = {
        event_id_of(event) for event in events
        if event.event_type == EventType.TOOL_CALL and is_edit(event)
    } - {""}

    # A path that no working tree holds is matched by its end in the session's
    # own directory. With no directory, or one that is gone, that is this
    # checkout as far as anyone knows. A directory that is still there and is
    # not a working tree is another checkout: another file for an unverified
    # session, and its own tree for one known to be from this repository.
    place = data.place.cwd
    own = context.trees.own_tree(data.place)
    listed = context.trees.is_listed(place)
    other = bool(place) and Path(place).is_dir() and not listed

    def tree_of(written: str, when: float | None) -> str | None:
        """The working tree in which *written* is the file, or None when it is another file."""
        files, tree = context.files_at(written, when, data)
        # A path that could be one of two files with the same name is neither.
        if not (path in files and (len(files) == 1 or written == path)):
            return None
        if tree != own or listed:
            return tree
        if not other:
            return context.trees.root
        return None if session.link == _WEAK_LINK else tree

    writes = []
    last = data.span[0] if data.span else float("-inf")
    for index, event in enumerate(events):
        when = _event_time(event)
        last = last if when is None else when
        # A file write event under an edit call is that same write again.
        if index in refused or not context.in_window(when, data) or (
            event.event_type == EventType.FILE_WRITE and parent_id_of(event) in calls
        ):
            continue
        # edited_paths also reads the path keys of the less common edit tools.
        paths = [*_event_writes(event, index, cwd, unapplied), *(
            _written_path(normalise_path(named, cwd), cwd)
            for named in edited_paths(event) if index not in unapplied
        )]
        trees = (tree_of(written, when) for written in paths if written)
        home = next((tree for tree in trees if tree is not None), None)
        if home is None:
            continue
        # One patch can change the file in two working trees.
        changes: dict[str, list[_Change]] = {home: []}
        for named, change in _event_changes(event):
            tree: str | None = home
            if named is not None:
                written = _written_path(normalise_path(named, cwd), cwd)
                tree = tree_of(written, when) if written else None
            if tree is not None:
                changes.setdefault(tree, []).append(change)
        writes.extend(_Write(last, session, index, tree, tuple(made))
                      for tree, made in changes.items())
    return writes


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def _equal_lines(line: BlamedLine) -> int:
    """Count the lines of the file that have this line's text, the line included."""
    text = _plain_text(line)
    return max(1, sum(row == text for row in _plain(line.context)))


@dataclass(frozen=True)
class BlameResult:
    """The answer for one line. ``reason`` says why it is not ``exact``.

    ``equal`` counts the lines of the file that have this text, the line
    included. They are told apart by the lines next to them, which can fail.
    """

    path: str
    line: int
    blamed: BlamedLine
    confidence: str
    reason: str = ""
    session_id: str = ""
    link: str = ""
    number: int = 0
    event: TraceEvent | None = None
    prompt: str = ""
    also: tuple[str, ...] = ()

    @property
    def equal(self) -> int:
        return _equal_lines(self.blamed)

    def to_dict(self) -> dict[str, Any]:
        blamed, event = self.blamed, self.event
        return {
            "schema_version": SCHEMA_VERSION,
            "file": self.path,
            "line": self.line,
            "confidence": self.confidence,
            "reason": self.reason or None,
            "commit": {
                "id": blamed.commit, "file": blamed.path, "line": blamed.number,
            } if blamed.commit else None,
            "session_id": self.session_id or None,
            "link": self.link or None,
            "event": {
                "number": self.number,
                "event_id": event_id_of(event) or None,
                "type": event.event_type.value,
                "tool": _tool(event) or None,
                "timestamp": event.timestamp,
            } if event is not None else None,
            "prompt": self.prompt or None,
            "equal_lines": self.equal,
            "other_sessions": list(self.also),
        }


def _tool(event: TraceEvent) -> str:
    return str_field(event.data, "tool_name", "") if event.event_type == EventType.TOOL_CALL else ""


def _events(store: TraceStore, session_id: str) -> list[TraceEvent]:
    """Return a session's events, or [] when they cannot be read."""
    try:
        events = store.load_events(session_id)
        require_object_event_data(events, session_id=session_id)
        require_usable_timestamps(events, session_id=session_id)
    except (OSError, ValueError, TypeError):
        return []
    return events


def _prompt(store: TraceStore, meta: SessionMeta, events: Sequence[TraceEvent], index: int) -> str:
    """Return the last prompt a person wrote before event *index*, redacted and cut.

    A subagent's prompts come from the agent that started it, so the prompt
    is looked up in the session that started it, before the call that did.
    """
    seen = {meta.session_id}
    parent = usable_text(meta.parent_session_id)
    while parent:
        if parent in seen:
            return ""
        seen.add(parent)
        try:
            above = store.load_meta(parent)
        except (OSError, ValueError, TypeError):
            return ""
        when, events = events[index].timestamp, _events(store, parent)
        started_by = usable_text(meta.parent_event_id)
        index = next(
            (place for place, event in enumerate(events)
             if started_by and event_id_of(event) == started_by),
            sum(event.timestamp <= when for event in events) - 1,
        )
        if index < 0:
            return ""
        meta, parent = above, usable_text(above.parent_session_id)
    for event in reversed(events[:index]):
        if event.event_type == EventType.USER_PROMPT and not app_generated_prompt(event):
            text = " ".join(redact_value(str_field(event.data, "prompt", "")).split())
            return text if len(text) <= _PROMPT_CHARS else text[:_PROMPT_CHARS - 3].rstrip() + "..."
    return ""


def _by_trailer(store: TraceStore, line: BlamedLine) -> tuple[list[SessionMeta], bool]:
    """Return the sessions the commit's trailers name, each with its subagents,
    and whether one of them is not in the store."""
    children: dict[str, list[SessionMeta]] = {}
    for meta in store.list_sessions():
        children.setdefault(usable_text(meta.parent_session_id), []).append(meta)
    found: dict[str, SessionMeta] = {}
    missing = False
    for value in line.trailers:
        try:
            queue = [store.load_meta(value)] if store.session_exists(value) else []
        except (OSError, ValueError, TypeError):
            queue = []
        missing = missing or not queue
        for meta in queue:
            if meta.session_id not in found:
                found[meta.session_id] = meta
                queue.extend(children.get(meta.session_id, ()))
    return list(found.values()), missing


def _by_time(store: TraceStore, line: BlamedLine) -> list[SessionMeta]:
    """Return the newest 200 sessions that did not start after the commit."""
    return [
        meta for meta in store.list_sessions() if (usable_time(meta.started_at) or 0.0) <= line.window[1]
    ][:_MAX_LINK_SCAN]


def _linked(
    store: TraceStore, line: BlamedLine, metas: Sequence[SessionMeta], cwd: str,
) -> tuple[list[_Session], list[_Write]]:
    """Return the sessions linked to the commit, and their writes to the file.

    Without a trailer these are review's ``file_overlap`` links, for one
    commit. No branch is given: a commit does not say which one it was made on.
    """
    window = None if line.trailers else line.window
    context = _LinkContext(PRFiles(line.namesakes, window), branch="", cwd=cwd)
    read = []
    for meta in metas:
        events = _events(store, meta.session_id)
        read.append((context.add(meta, events), events))
    context.resolve()
    sessions, writes = [], []
    for data, events in read:
        link = TRAILER_LINK if line.trailers else "file_overlap" if data.match else _WEAK_LINK
        session = _Session(data.meta.session_id, link, data.meta, events)
        found = _writes(session, data, context, line.path) if data.match is not False else []
        if found or line.trailers:
            sessions.append(session)
            writes.extend(found)
    return sessions, writes


def _follow(
    line: BlamedLine, sessions: Sequence[_Session], writes: Sequence[_Write],
) -> list[_Copy]:
    """Follow the line through the *writes* of *sessions*, given in time order.

    Each working tree has its own file, so each is followed by itself. The
    best copy in each one that has the line is returned.
    """
    ids = {session.session_id for session in sessions}
    trees: dict[str, _Copies] = {}
    for write in writes:
        if write.session.session_id not in ids:
            continue
        if write.tree not in trees:
            trees[write.tree] = _Copies(line)
        trees[write.tree].read(write)
    return [copy for copy in (copies.best() for copies in trees.values()) if copy is not None]


def _rival(line: BlamedLine) -> int:
    """The most lines that another line of the file with this text shares with this one.

    Counted as ``agreeing`` is: the adjoining equal lines, the line included.
    """
    context, at = _plain(line.context), line.number - 1
    text = _plain_text(line)
    if not 0 <= at < len(context) or context[at] != text:
        return 1
    best = 1
    for other, row in enumerate(context):
        if other == at or row != text:
            continue
        same = 1
        for step in (-1, 1):
            for distance in range(1, _CONTEXT_LINES + 1):
                mine, theirs = at + step * distance, other + step * distance
                if not (0 <= mine < len(context) and 0 <= theirs < len(context)) or (
                    context[mine] != context[theirs]
                ):
                    break
                same += 1
        best = max(best, same)
    return best


def _choose(line: BlamedLine, copies: Sequence[_Copy]) -> tuple[_Copy | None, str]:
    """Return the copy most like the line, or None and why none can be named."""
    agreeing = max((copy.agreeing for copy in copies), default=0)
    if not agreeing:
        return None, ""
    equal = _equal_lines(line)
    if agreeing < 2 and equal > 1:
        return None, (f"the file has the line's text on {equal} lines, and no recorded write "
                      "of it has a line next to it that matches")
    if equal > 1 and agreeing <= _rival(line):
        return None, (f"the file has the line's text on {equal} lines, and the lines next to a "
                      "recorded write of it match another of them as well")
    best = [copy for copy in copies if copy.agreeing == agreeing]
    # One event that wrote the line in two trees is still one answer.
    if len({(copy.write.session.session_id, copy.write.index) for copy in best}) > 1:
        return None, "more than one recorded write matches the line equally well"
    return best[0], ""


def blame(store: TraceStore, path: str, line: int) -> BlameResult:
    """Find the session and the event that wrote one line of a file."""
    blamed = blame_line(path, line)
    if blamed.cut:
        return BlameResult(path, line, blamed, UNKNOWN,
                           "the clone is shallow, so the commit that wrote the line is not known")
    metas, missing = _by_trailer(store, blamed) if blamed.trailers else (_by_time(store, blamed), False)
    linked, writes = _linked(store, blamed, metas, str(Path(path).parent))
    # git cuts the time of a commit to a whole second.
    writes = sorted((write for write in writes if write.when < blamed.time + 1),
                    key=lambda write: write.when)
    strong = [session for session in linked if session.link != _WEAK_LINK]
    copies = _follow(blamed, strong, writes)
    if not copies:
        # A session not known to be from this repository is read by itself, and
        # counts only when no other has the line.
        copies = [copy for session in linked if session.link == _WEAK_LINK
                  for copy in _follow(blamed, [session], writes)]
    found, unsure = _choose(blamed, copies)
    if found is not None:
        session, index = found.write.session, found.write.index
        return BlameResult(
            path, line, blamed, EXACT, "", session.session_id, session.link, index + 1,
            session.events[index], _prompt(store, session.meta, session.events, index),
            tuple(other.session_id for other in linked
                  if other.link == session.link and other is not session),
        )
    # A line that is not committed has no commit to be linked by.
    if strong and blamed.commit:
        latest = {write.session.session_id: write.when for write in writes}
        session, *others = sorted(
            strong, key=lambda session: -latest.get(session.session_id, float("-inf")))
        reason = unsure or (
            "no recorded write to the file before the commit added the line's text"
            if session.events else "the session's events could not be read")
        return BlameResult(path, line, blamed, COMMIT_LINKED, reason, session.session_id,
                           session.link, also=tuple(other.session_id for other in others))
    if missing:
        reason = "the commit's trailer names a session that is not in the trace store"
    elif linked:
        reason = unsure or "a session wrote the file, but no recorded write added the line's text"
        if not strong:
            reason += ", and its session is not known to be from this repository"
    else:
        reason = "no recorded session wrote the file " + (
            "while the commit was made" if blamed.commit else "in the last 24 hours")
    return BlameResult(path, line, blamed, UNKNOWN, reason)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def format_blame(result: BlameResult, out: TextIO) -> None:
    w = out.write
    blamed = result.blamed
    w(f"\n{inert(result.path)}:{result.line}\n\n")
    where = f"{inert(blamed.path)}:{blamed.number}"
    w(f"  Commit:      {f'{blamed.commit[:12]} ({where})' if blamed.commit else 'not committed yet'}\n")
    w(f"  Confidence:  {result.confidence}\n")
    if result.session_id:
        label = _LABELS.get(result.link) or LINK_LABELS.get(result.link, result.link)
        w(f"  Session:     {inert(result.session_id)} ({label})\n")
    if result.event is not None:
        # import stores 0 for a time it could not read.
        when = result.event.timestamp
        moment = (f"{datetime.fromtimestamp(when, tz=timezone.utc):%Y-%m-%d %H:%M:%S} UTC"
                  if when else "time not recorded")
        name = _tool(result.event) or result.event.event_type.value
        w(f"  Event:       #{result.number} {inert(name)}, {moment}\n")
        w(f"  Prompt:      {inert(result.prompt) if result.prompt else 'not recorded'}\n")
        if result.equal > 1:
            w(f"  Equal lines: {result.equal} in the file, told apart by the lines next to them\n")
    if result.also:
        ids = ", ".join(inert(value) for value in result.also[:5])
        more = f" and {len(result.also) - 5} more" if len(result.also) > 5 else ""
        w(f"  Also linked: {ids}{more}\n")
    if result.reason:
        w(f"  Reason:      {result.reason}\n")
    if result.event is not None:
        w(f"\nWhat led to it: agent-strace why {inert(result.session_id)} {result.number}\n")
    w("\n")


def cmd_blame(args: argparse.Namespace) -> int:
    """CLI handler for ``agent-strace blame``."""
    try:
        path, line = parse_target(args.target)
        result = blame(TraceStore(args.trace_dir, read_only=True), path, line)
    except (BlameError, OSError) as exc:
        sys.stderr.write(f"blame: {exc}\n")
        return 1
    if args.json:
        sys.stdout.write(json.dumps(result.to_dict(), indent=2) + "\n")
    else:
        format_blame(result, sys.stdout)
    return 0


__all__ = [
    "BlameError",
    "BlameResult",
    "BlamedLine",
    "blame",
    "blame_line",
    "cmd_blame",
    "format_blame",
    "parse_target",
]
