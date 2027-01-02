"""Report what happened to a session's lines after they were merged.

``cognitive-debt`` uses this for its ``outcomes`` section:

1. The writes a session recorded are replayed per file, so at any time it is
   known which lines the session had put there.
2. The default branch is read merge by merge (its first-parent history). A
   merge, squash or direct commit is one :class:`_Step`. A step holds a
   session's work when the lines it adds are the session's (see
   :func:`_match`).
3. Those lines are followed through the later steps. A step that changes one
   is a revert, a fix, or another rewrite, by what its messages say.

Lines are matched by text, so squash and rebase merges work. Only local git
history is read. With a GitHub token, pull request titles and descriptions
are read too. Commit messages and traces are untrusted input.
"""

from __future__ import annotations

import http.client
import os
import re
import time
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TextIO

from .blame import _Change, _event_changes, _plain
from .cognitive_debt import (
    _Checkout,
    _failed_call_indexes,
    _github_get,
    _github_repo,
    _github_responses_cached,
    _is_write_event,
    _local_file_path,
    _path_from_event,
    _recorded_relative_path,
    _remote_identities,
)
from .correlation import correlate_tool_events
from .event_data import event_id_of, parent_id_of
from .fileutil import split_lf_lines
from .inert import inert
from .models import EventType, TraceEvent, usable_time
from .pr_comment import _patch_refused
from .review_note import _run_git

_DAY = 86400
# Commits this much older than the first write are read too, for clocks that differ.
_CLOCK_SLACK = _DAY

REVERTED, FIXED, REWRITTEN, UNTOUCHED = "reverted", "fixed", "rewritten", "untouched"
TOO_RECENT, NOT_MERGED, UNKNOWN = "too_recent", "not_merged", "unknown"
# Sessions whose days have passed, worst first. The others are not judged.
JUDGED = (REVERTED, FIXED, REWRITTEN, UNTOUCHED)
OUTCOMES = (*JUDGED, TOO_RECENT, NOT_MERGED, UNKNOWN)

_WORD = re.compile(r"\w")
# This many added lines in a row that are the session's link a commit to it.
_LINK_RUN = 3
# A rebase merge puts its commits on the branch within this many seconds.
_SAME_MERGE = 60.0
_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_FIX_WORDS = re.compile(
    r"\b(?:(?:bug|hot)?-?fix(?:es|ed|ing)?\b"
    # A bug report template or a regression test is not a fix.
    r"|(?:bug|regression)s?\b(?![ -](?:reports?|templates?|trackers?|tests?|testing|suites?)\b))",
    re.IGNORECASE,
)
# The subject git, GitHub, GitLab or Bitbucket writes for a merge names the branch.
_MERGE_SUBJECT = re.compile(
    r"Merge (?:pull request #\d+ (?:from|in) |(?:remote-tracking )?branch(?:es)? '|tags? '|commit ')"
    r"|Merged in \S+ \(pull request #\d+\)"
)
# Gitea and Forgejo put the title in the subject, and the branch after it.
_TITLED_MERGE = re.compile(r"(Merge pull request '.*' \([#!]\d+\)) from \S+ into \S+")
# The title a revert quotes is not its own wording.
_QUOTED_TITLE = re.compile(r'\b(?:Revert|Reapply) ".*"')
# The pull request a commit on the branch came from. Messages are untrusted, so
# a number has at most 10 digits: int() refuses a very long one.
_OWN_NUMBER = (
    re.compile(r"\AMerge pull request #(\d{1,10}) from "),
    re.compile(r"\A[^\n]*\(#(\d{1,10})\)[ \t]*(?:\n|\Z)"),
    re.compile(r"^See merge request \S*!(\d{1,10})[ \t]*$", re.MULTILINE),
)
_NAMED_NUMBER = re.compile(r"(?<![\w/#!-])[#!](\d{1,10})\b")
_NAMED_URL = re.compile(
    r"https?://([\w.:-]+/[\w./-]+?)(?:/-)?/(?:pull|merge_requests)/(\d{1,10})\b", re.IGNORECASE
)
_REVERTED_COMMIT = re.compile(r"\bThis reverts commit ([0-9a-f]{7,64})\b", re.IGNORECASE)
_REVERTED_NUMBER = (
    # GitHub's branch name for a revert, in the merge commit.
    re.compile(r"\AMerge pull request #\d+ from [^\s/]+/revert-(\d{1,10})-"),
    # A revert of a revert brings the work back.
    re.compile(r"^Revert \"(?!Revert \").*\(#(\d{1,10})\)\"", re.MULTILINE),
    re.compile(r"^This reverts merge request \S*!(\d{1,10})\b", re.MULTILINE),
)
# A pull that merged the shared branch into a local copy of it.
_PULL_MERGE = re.compile(r"Merge (?:branch '([^']+)' of |remote-tracking branch 'origin/([^']+)')")
_REVERTS_LINK = re.compile(r"^Reverts (?:([\w.-]+/[\w.-]+))?#(\d{1,10})\b", re.MULTILINE)


class _HistoryError(Exception):
    """Git could not give the history that is needed."""


def _git_bytes(cwd: str, *args: str, stdin: bytes | None = None) -> bytes:
    # Without the setting, git runs the program that the clone's config names.
    result = _run_git(["-c", "core.fsmonitor=false", "--no-replace-objects", *args], cwd=cwd, stdin=stdin)
    if result is None or result.returncode != 0:
        raise _HistoryError
    return result.stdout


def _git_line(cwd: str, *args: str) -> str:
    try:
        return _git_bytes(cwd, *args).decode("utf-8", "surrogateescape").strip()
    except _HistoryError:
        return ""


def _words(rows: Iterable[str]) -> int:
    """Count the lines that hold a word. A lone brace is in every file."""
    return sum(1 for row in rows if _WORD.search(row))


def _wording(message: str, *, merged: bool) -> list[str]:
    """Return the subject, or for a merge the title that the forges put below it.

    The subject git or a forge gives a merge names the branch, which is no wording.
    Only a whole subject is matched: a search at every place in it takes quadratic time.
    """
    rows = [row for row in message.split("\n") if row.strip()]
    # Bitbucket gives a squash, which has one parent, the subject of a merge.
    if (merged or message.startswith("Merged in ")) and _MERGE_SUBJECT.match(message):
        return rows[1:2]
    titled = _TITLED_MERGE.fullmatch(rows[0]) if merged and rows else None
    return [titled[1]] if titled else rows[:1]


# ---------------------------------------------------------------------------
# What a session wrote
# ---------------------------------------------------------------------------

@dataclass
class _File:
    """The lines a session has in one file, replayed write by write."""

    writes: list[tuple[float, _Change]] = field(default_factory=list)
    lines: Counter[str] = field(default_factory=Counter)
    # What the session had here when a step last added its lines. The lines
    # that did not make it into that step are not looked for again.
    settled: Counter[str] = field(default_factory=Counter)
    # The lines that steps added, and when the last one did.
    linked: Counter[str] = field(default_factory=Counter)
    linked_at: float = float("-inf")
    replayed: int = 0

    def replay(self, until: float) -> None:
        """Apply the writes made up to *until*."""
        while self.replayed < len(self.writes) and self.writes[self.replayed][0] <= until:
            change = self.writes[self.replayed][1]
            self.replayed += 1
            new = Counter(row for row in _plain(change.new) if row is not None)
            if change.whole:
                self.lines = new
                continue
            old = Counter(row for row in _plain(change.old) if row is not None)
            self.lines = (self.lines - (old - new)) + (new - old)

    def done(self, when: float) -> Counter[str]:
        """Return the lines that a step made at *when* is not searched for.

        The next commits of a rebase merge can hold the lines that the first
        one left out.
        """
        return self.linked if abs(when - self.linked_at) <= _SAME_MERGE else self.settled


@dataclass
class _Session:
    session_id: str
    files: dict[str, _File]
    merges: list[_Merge] = field(default_factory=list)


def _repository_path(checkout: _Checkout, trees: Sequence[str], path: str) -> str:
    """Return a recorded *path* relative to its working tree, or "" when it is in none.

    *trees* are the repository's working trees. One can be inside another, so
    the deepest one that holds the file counts. The file may be gone by now, so nothing is looked up in the checkout.
    """
    if checkout.fallback:
        return _recorded_relative_path(path, checkout.recorded_dir) or ""
    local = _local_file_path(path)
    if not local:
        return ""
    folder, name = os.path.split(os.path.join(os.path.abspath(checkout.cwd), local))
    full = os.path.join(os.path.realpath(folder), name)
    for tree in sorted(trees, key=len, reverse=True):
        try:
            relative = os.path.relpath(full, tree)
        except ValueError:  # another Windows drive
            continue
        if relative.split(os.sep)[0] != os.pardir and not os.path.isabs(relative):
            return relative.replace(os.sep, "/")
    return ""


def _working_trees(toplevel: str) -> list[str]:
    """Return the working trees of the repository, this one included."""
    listed = _git_line(toplevel, "worktree", "list", "--porcelain").split("\n")
    trees = {toplevel, *(row.removeprefix("worktree ") for row in listed if row.startswith("worktree "))}
    return [os.path.realpath(tree) for tree in trees]


def _session_files(
    checkout: _Checkout, trees: Sequence[str], events: Sequence[TraceEvent],
) -> dict[str, _File]:
    """Return the recorded writes of a session by repository path."""
    events = list(events)
    failed = _failed_call_indexes(events) | {
        call for result, call in correlate_tool_events(events).outcome_calls.items()
        if _patch_refused(events[result])
    }
    writes = [index for index, event in enumerate(events) if _is_write_event(event)]
    calls = {
        event_id_of(events[index]) for index in writes
        if events[index].event_type == EventType.TOOL_CALL
    } - {""}
    files: dict[str, _File] = {}
    paths: dict[str, str] = {}
    for index in writes:
        event = events[index]
        when = usable_time(event.timestamp)
        # A file write event under an edit call is that same write again.
        if index in failed or when is None or (
            event.event_type == EventType.FILE_WRITE and parent_id_of(event) in calls
        ):
            continue
        for named, change in _event_changes(event):
            path = named or _path_from_event(event)
            if path not in paths:
                paths[path] = _repository_path(checkout, trees, path) if path else ""
            if paths[path]:
                files.setdefault(paths[path], _File()).writes.append((when, change))
    for file in files.values():
        file.writes.sort(key=lambda write: write[0])
    return files


# ---------------------------------------------------------------------------
# The branch, merge by merge
# ---------------------------------------------------------------------------

@dataclass
class _Step:
    """One commit on the branch, with the commits it merged.

    ``files`` maps the new path of each changed file to its old path, and a
    deleted file's path to itself.
    """

    commit: str
    parent: str
    time: float
    message: str
    merged: dict[str, str]
    files: dict[str, str] = field(default_factory=dict)
    number: int | None = None
    # From GitHub, when a token was given.
    title: str = ""
    description: str = ""

    @property
    def headline(self) -> str:
        """The subject's wording, and the title of the pull request when a token was given."""
        return "\n".join((*_wording(self.message, merged=bool(self.merged)), self.title))

    @property
    def text(self) -> str:
        return "\n".join((self.message, *self.merged.values(), self.title, self.description))

    def reverts(self, other: _Step, repository: str, *, inner: bool) -> bool:
        """Return True if this step says it reverts *other*, or with *inner* a commit it merged."""
        commits = (other.commit, *(other.merged if inner else ()))
        texts = (self.message, *self.merged.values(), self.title, self.description)
        for text in texts:
            for match in _REVERTED_COMMIT.finditer(text):
                if any(commit.startswith(match[1].lower()) for commit in commits):
                    return True
            if other.number is None:
                continue
            for pattern in _REVERTED_NUMBER:
                if any(int(match[1]) == other.number for match in pattern.finditer(text)):
                    return True
            for match in _REVERTS_LINK.finditer(text):
                if int(match[2]) == other.number and (
                    not match[1] or not repository or match[1].lower() == repository
                ):
                    return True
        return False


@dataclass(frozen=True)
class _Hunk:
    old_start: int
    old_count: int
    new_start: int
    added: tuple[str, ...]


def _parse_hunks(diff: str) -> list[_Hunk]:
    """Read the hunks of a one-file diff that has no context lines."""
    hunks: list[_Hunk] = []
    rows = diff.split("\n")
    at = 0
    while at < len(rows):
        match = _HUNK.match(rows[at])
        at += 1
        if not match:
            continue
        old_count = int(match[2]) if match[2] is not None else 1
        new_count = int(match[4]) if match[4] is not None else 1
        added: list[str] = []
        removed = 0
        while at < len(rows) and (removed < old_count or len(added) < new_count):
            if rows[at].startswith("-"):
                removed += 1
            elif rows[at].startswith("+"):
                text = rows[at][1:].rstrip()
                if not added and int(match[3]) == 1:
                    text = text.removeprefix("\ufeff")
                added.append(text)
            elif not rows[at].startswith("\\"):
                break
            at += 1
        hunks.append(_Hunk(int(match[1]), old_count, int(match[3]), tuple(added)))
    return hunks


class _History:
    """The commits of one repository's default branch since a time.

    *chain* is the branch's own commits, oldest first, each with its parent on
    it and its time, for a caller that has read them. Their steps have no
    message and no merged commits.
    """

    def __init__(
        self, cwd: str, since: float, token: str, chain: Sequence[tuple[str, str, float]] | None = None,
    ) -> None:
        self.cwd = cwd
        self.token = token
        github = _github_repo(cwd)
        self.github = "/".join(github) if github else ""
        self.remotes = _remote_identities(cwd)
        ref, self.branch = ("", "") if chain is not None else _default_branch(cwd)
        # When the oldest commit of a shallow clone was made, if it is read.
        self.cut: float | None = None
        self.steps = self._read(ref, since) if chain is None else self._read_chain(chain, since)
        self._hunks: dict[tuple[str, str, bool], list[_Hunk]] = {}
        self._subjects: dict[tuple[str, str], str] = {}
        self._asked: set[str] = set()

    def _read_chain(self, chain: Sequence[tuple[str, str, float]], since: float) -> list[_Step]:
        """Return the steps of a given *chain* from the first commit made since *since*."""
        start = next((at for at, (_, _, when) in enumerate(chain) if when >= since - _CLOCK_SLACK), len(chain))
        steps = [_Step(commit, parent, when, "", {}) for commit, parent, when in chain[start:]]
        # The oldest commit of a shallow clone is given every line older than it.
        if any(not step.parent for step in steps) and (
            _git_line(self.cwd, "rev-parse", "--is-shallow-repository") == "true"
        ):
            steps = [step for step in steps if step.parent]
        self._read_files(steps)
        return steps

    def _read(self, ref: str, since: float) -> list[_Step]:
        tip = _git_line(self.cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        chain, base = self._chain(tip, since - _CLOCK_SLACK)
        if not chain:
            return []
        commits = self._log("%B", tip, *([f"^{base}"] if base else []))
        # The oldest commit of a shallow clone is given every line older than it.
        shallow = _git_line(self.cwd, "rev-parse", "--is-shallow-repository") == "true"
        steps: list[_Step] = []
        seen: set[str] = set()
        for commit, parent in reversed(chain):
            if commit not in commits:
                raise _HistoryError
            parents, when, message = commits[commit]
            seen.add(commit)
            merged: dict[str, str] = {}
            queue = [other for other in parents if other != parent]
            while queue:
                other = queue.pop()
                if other in commits and other not in seen:
                    seen.add(other)
                    merged[other] = commits[other][2]
                    queue.extend(commits[other][0])
            if not parents and shallow:
                self.cut = when
                continue
            step = _Step(commit, parent, when, message, merged)
            numbers = (pattern.search(message) for pattern in _OWN_NUMBER)
            step.number = next((int(match[1]) for match in numbers if match), None)
            steps.append(step)
        self._read_files(steps)
        return steps

    def _log(self, message: str, *revisions: str) -> dict[str, tuple[list[str], float, str]]:
        """Return the parents, time and *message* format of each commit in *revisions*."""
        raw = _git_bytes(
            self.cwd, "-c", "log.showSignature=false", "log", "-z", "--no-color",
            f"--format=%H%x00%P%x00%ct%x00{message}", *revisions, "--",
        ).decode("utf-8", "replace")
        fields = raw.split("\0")
        try:
            return {
                commit: (parents.split(), float(when), text)
                for commit, parents, when, text in zip(*(fields[at::4] for at in range(4)))
            }
        except ValueError:
            raise _HistoryError from None

    def _chain(self, tip: str, since: float) -> tuple[list[tuple[str, str]], str]:
        """Return the branch's own commits with their parent on it, newest first, and its base.

        That is the first parent, except in a merge that a ``git pull`` made:
        its first parent is the local commit, and the second the shared
        branch. The chain ends with the oldest commit made since *since*. One
        with a wrong clock does not cut it.
        """
        name = self.branch.removeprefix("origin/")
        commits = self._log("%s", tip)
        chain: list[tuple[str, str]] = []
        end = 0
        while tip in commits:
            parents, when, subject = commits[tip]
            parent = parents[0] if parents else ""
            pulled = _PULL_MERGE.match(subject)
            if len(parents) == 2 and pulled and (pulled[1] or pulled[2]) == name:
                parent = parents[1]
            chain.append((tip, parent))
            if when >= since:
                end = len(chain)
            tip = parent
        chain = chain[:end]
        return chain, chain[-1][1] if chain else ""

    def _read_files(self, steps: Sequence[_Step]) -> None:
        """Read the files each step changed, in one git call."""
        if not steps:
            return
        by_commit = {step.commit: step for step in steps}
        asked = "".join(f"{step.commit} {step.parent}".rstrip() + "\n" for step in steps)
        raw = _git_bytes(
            self.cwd, "diff-tree", "--stdin", "--root", "-r", "-M", "-z", "--name-status",
            stdin=asked.encode("ascii"),
        ).decode("utf-8", "surrogateescape")
        fields = iter(raw.split("\0"))
        step = None
        for value in fields:
            value = value.lstrip("\n")
            if value in by_commit:
                step = by_commit[value]
            elif value and step is not None:
                old = next(fields, "")
                step.files[next(fields, "") if value[0] in "RC" else old] = old

    def hunks(self, step: _Step, path: str, *, spaces: bool) -> list[_Hunk]:
        """Return what *step* changed in the file at its new *path*.

        Without *spaces*, a line that only changed its spaces did not change.
        """
        key = (step.commit, path, spaces)
        if key not in self._hunks:
            sides = [step.parent, step.commit] if step.parent else ["--root", step.commit]
            names = dict.fromkeys((step.files[path], path))
            self._hunks[key] = _parse_hunks(_git_bytes(
                self.cwd, "--literal-pathspecs", "diff-tree", "-r", "-p", "-U0", "-M",
                "--no-color", "--text", "--no-ext-diff", "--no-textconv", *(() if spaces else ("-w",)),
                *sides, "--", *names,
            ).decode("utf-8", "replace"))
        return self._hunks[key]

    def before(self, step: _Step, path: str) -> Counter[str]:
        """Return the lines of the file before *step*. A new file has none."""
        if not step.parent:
            return Counter()
        try:
            data = _git_bytes(self.cwd, "cat-file", "blob", f"{step.parent}:{step.files[path]}")
        except _HistoryError:
            return Counter()
        return Counter(_plain(split_lf_lines(data.decode("utf-8", "replace"))))

    def subjects(self, step: _Step, path: str) -> str:
        """Return the wording of the commits *step* merged that changed the file."""
        if not step.merged:
            return ""
        key = (step.commit, path)
        if key not in self._subjects:
            names = dict.fromkeys((step.files[path], path))
            listed = _git_line(
                self.cwd, "--literal-pathspecs", "log", "--no-color", "--format=%H",
                step.commit, f"^{step.parent}", "--", *names,
            ).split()
            # A merge inside the pull request is read as the one on the branch is.
            self._subjects[key] = "\n".join(
                row for commit in listed if commit in step.merged
                for row in _wording(step.merged[commit], merged=True)
            )
        return self._subjects[key]

    def ask_github(self, step: _Step) -> None:
        """Read the title and description of the pull request *step* merged."""
        if not self.token or not self.github or step.commit in self._asked:
            return
        self._asked.add(step.commit)
        try:
            found = _github_get(f"/repos/{self.github}/commits/{step.commit}/pulls", self.token)
        except (OSError, ValueError, http.client.HTTPException):
            return
        pulls = [
            pull for pull in (found if isinstance(found, list) else ())
            if isinstance(pull, dict) and isinstance(pull.get("number"), int) and pull.get("merged_at")
        ]
        exact = [pull for pull in pulls if pull.get("merge_commit_sha") == step.commit]
        pulls = exact or pulls
        if len(pulls) != 1:
            return
        pull = pulls[0]
        title, body = pull.get("title"), pull.get("body")
        step.number = pull["number"]
        step.title = title if isinstance(title, str) else ""
        step.description = body.replace("\r\n", "\n") if isinstance(body, str) else ""


def _default_branch(cwd: str) -> tuple[str, str]:
    """Return the ref that work is merged to, and its short name.

    That is the branch ``origin`` names as its default, else ``main`` or
    ``master``. The checked-out branch is no guess: its work may not be merged.
    The local branch is used when it has everything the remote one has.
    """
    remote = _git_line(cwd, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    names = [remote.removeprefix("refs/remotes/origin/")] if remote else []
    for name in (*names, "main", "master"):
        found = [
            ref for ref in (f"refs/remotes/origin/{name}", f"refs/heads/{name}")
            if _git_line(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        ]
        if len(found) == 2:
            base = _git_line(cwd, "merge-base", *found)
            ahead = base == _git_line(cwd, "rev-parse", f"{found[0]}^{{commit}}")
            return found[1 if ahead else 0], name if ahead else f"origin/{name}"
        if found:
            return found[0], found[0].removeprefix("refs/heads/").removeprefix("refs/remotes/")
    _git_bytes(cwd, "rev-parse", "--git-dir")
    raise _HistoryError("no default branch: origin names none and there is no main or master")


# ---------------------------------------------------------------------------
# Following the lines
# ---------------------------------------------------------------------------

@dataclass
class _Merge:
    """The lines of a session that one step added, and what became of them.

    ``live`` maps the current path of each file to the lines that are still as
    written, their numbers and texts in order, with the writes they come from. A file stays when it has none left, because a
    later commit can still say that it reverts the work.
    """

    step: _Step
    lines: int = 0
    # Whether a file has enough lines in a row, or only half of the lines.
    in_a_row: bool = False
    live: dict[str, tuple[_File, list[tuple[int, str]]]] = field(default_factory=dict)
    changes: list[_LineChange] = field(default_factory=list)


@dataclass
class _LineChange:
    kind: str
    step: _Step
    days: float
    lines: int
    in_time: bool
    by_session: bool = False


def _match(
    file: _File, when: float, before: Counter[str], hunks: Sequence[_Hunk], taken: Mapping[int, str],
) -> tuple[dict[int, str], bool]:
    """Return the lines added at *when* that are the session's, by number, or {}.

    The second value is True if enough of them are in a row. *taken* holds the
    ones that another session wrote first.

    One equal line proves little, so the step must add at least half of the
    lines the session had for this file and that were not there yet, or three
    of them in a row. Lines without a word, such as a brace, do not count.
    """
    wanted = file.lines - (before | file.done(when)) - Counter(taken.values())
    if not _words(wanted):
        return {}, False
    left = Counter(wanted)
    found: dict[int, str] = {}
    run = longest = 0
    for hunk in hunks:
        for number, text in enumerate(hunk.added, hunk.new_start):
            if left[text] <= 0 or number in taken:
                run = 0
                continue
            left[text] -= 1
            if number - 1 not in found:
                run = 0
            found[number] = text
            run += _words((text,))
            longest = max(longest, run)
    words = _words(found.values())
    if longest < _LINK_RUN and (not words or words * 2 < _words(wanted.elements())):
        return {}, False
    file.settled |= file.lines
    file.linked += Counter(found.values())
    file.linked_at = when
    return found, longest >= _LINK_RUN


def _move(
    lines: Sequence[tuple[int, str]], hunks: Sequence[_Hunk],
) -> tuple[list[tuple[int, str]], list[tuple[str, tuple[str, ...]]]]:
    """Return the lines that *hunks* leave, with their new numbers, and the ones they change.

    Each changed line is its text and the lines that its hunk adds.
    """
    kept: list[tuple[int, str]] = []
    changed: list[tuple[str, tuple[str, ...]]] = []
    at = shift = 0
    for hunk in hunks:
        # A hunk that removes nothing adds its lines after old_start.
        start = hunk.old_start if hunk.old_count else hunk.old_start + 1
        end = bisect_left(lines, (start,), at)
        kept.extend((number + shift, text) for number, text in lines[at:end])
        at = bisect_left(lines, (start + hunk.old_count,), end)
        changed.extend((text, hunk.added) for _, text in lines[end:at])
        shift += len(hunk.added) - hunk.old_count
    kept.extend((number + shift, text) for number, text in lines[at:])
    return kept, changed


def _new_paths(step: _Step) -> dict[str, str]:
    """Map the old path of each file *step* changed to its new one."""
    paths: dict[str, str] = {}
    for new, old in step.files.items():
        # A copy leaves the file where it was.
        if old not in paths or new == old:
            paths[old] = new
    return paths


def _add_merged(step: _Step, sessions: Sequence[_Session], history: _History) -> None:
    """Give each session the lines of its own that *step* adds."""
    for new, old in step.files.items():
        taken: dict[int, str] = {}
        for session in sessions:
            file = session.files.get(new) or session.files.get(old)
            # git cuts the time of a commit to a whole second.
            if file is None or file.writes[0][0] >= step.time + 1:
                continue
            file.replay(step.time + 1)
            if not _words(file.lines - file.done(step.time)):
                continue
            hunks = history.hunks(step, new, spaces=True)
            if not any(_WORD.search(text) and text in file.lines for hunk in hunks for text in hunk.added):
                continue
            lines, in_a_row = _match(file, step.time, history.before(step, new), hunks, taken)
            if not lines:
                continue
            taken.update(lines)
            if not session.merges or session.merges[-1].step is not step:
                session.merges.append(_Merge(step))
                history.ask_github(step)
            merge = session.merges[-1]
            merge.live[new] = file, list(lines.items())
            merge.lines += len(lines)
            merge.in_a_row = merge.in_a_row or in_a_row


def _is_fix(first: _Step, step: _Step, paths: Iterable[str], history: _History) -> bool:
    """Return True if *step* has fix wording, or names the pull request of *first*."""
    titles = "\n".join((step.headline, *(history.subjects(step, path) for path in paths)))
    if _FIX_WORDS.search(_QUOTED_TITLE.sub("", titles)):
        return True
    if first.number is None:
        return False
    return any(
        int(match[1]) == first.number for match in _NAMED_NUMBER.finditer(step.text)
    ) or any(
        int(match[2]) == first.number and match[1].lower() in history.remotes
        for match in _NAMED_URL.finditer(step.text)
    )


def _follow(step: _Step, session: _Session, history: _History, days: float) -> None:
    """Move the session's lines past *step*, and record the ones it changes."""
    moved = _new_paths(step)
    for old, new in moved.items():
        # The session may still merge work it did under the old name.
        if old in session.files:
            session.files.setdefault(new, session.files[old])
    for merge in session.merges:
        if merge.step is step:
            continue
        touched: list[str] = []
        changed = own = 0
        live: dict[str, tuple[_File, list[tuple[int, str]]]] = {}
        for path, (file, lines) in merge.live.items():
            new = moved.get(path)
            if new is not None:
                touched.append(new)
                kept = Counter(text for _, text in lines)
                lines, gone = _move(lines, history.hunks(step, new, spaces=False))
                file.replay(step.time + 1)
                # The session's own change puts in nothing, or a line it wrote that this merge does not hold.
                fresh = file.lines - kept
                taken_out = sum(
                    1 for text, put in gone
                    if not file.lines[text]
                    and (not _words(put) or any(fresh[row] for row in put if _WORD.search(row)))
                )
                merge.lines -= taken_out
                own += taken_out
                changed += len(gone) - taken_out
            # A file can take the name of one that was deleted and has no lines left.
            if lines or (new or path) not in live:
                live[new or path] = file, lines
        merge.live = live
        if not touched:
            continue
        if changed or own:
            history.ask_github(step)
            if merge.step.number is not None and step.number == merge.step.number:
                # The same pull request, merged as more than one commit.
                merge.lines -= changed
                continue
        age = step.time - merge.step.time
        in_time = age <= days * _DAY
        if step.reverts(merge.step, history.github.lower(), inner=changed > 0):
            kind = REVERTED
        elif (changed or own) and in_time:
            kind = FIXED if _is_fix(merge.step, step, touched, history) else REWRITTEN
        else:
            continue
        after = max(0.0, age / _DAY)
        if changed or not own:
            merge.changes.append(_LineChange(kind, step, after, changed, in_time))
        if own:
            merge.changes.append(_LineChange(kind, step, after, own, in_time, by_session=True))


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

@dataclass
class SessionOutcome:
    """What became of one session's lines. Counts are for the first days after each merge."""

    session_id: str
    outcome: str
    reason: str = ""
    branch: str = ""
    merged_lines: int = 0
    rewritten_lines: int = 0
    fixed_lines: int = 0
    merges: list[dict[str, Any]] = field(default_factory=list)
    changes: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "outcome": self.outcome,
            "reason": self.reason or None,
            "branch": self.branch or None,
            **_line_counts(self.merged_lines, self.rewritten_lines, self.fixed_lines),
            "merges": self.merges,
            "changes": self.changes,
        }


def _line_counts(merged: int, rewritten: int, fixed: int) -> dict[str, Any]:
    return {
        "merged_lines": merged,
        "rewritten_lines": rewritten,
        "rewritten_percent": rewritten * 100.0 / merged if merged else None,
        "fixed_lines": fixed,
        "untouched_lines": merged - rewritten,
    }


@dataclass
class OutcomeReport:
    days: int
    sessions: list[SessionOutcome]

    @property
    def judged(self) -> list[SessionOutcome]:
        return [session for session in self.sessions if session.outcome in JUDGED]

    def count(self, outcome: str) -> int:
        return sum(session.outcome == outcome for session in self.sessions)

    @property
    def lines(self) -> dict[str, Any]:
        """Line counts of the judged sessions."""
        judged = self.judged
        return _line_counts(
            sum(session.merged_lines for session in judged),
            sum(session.rewritten_lines for session in judged),
            sum(session.fixed_lines for session in judged),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "days": self.days,
            "totals": {
                "judged_sessions": len(self.judged),
                "sessions": {outcome: self.count(outcome) for outcome in OUTCOMES},
                **self.lines,
            },
            "sessions": [session.to_dict() for session in self.sessions],
        }


def _outcome(session: _Session, branch: str, now: float, days: float) -> SessionOutcome:
    merges = [merge for merge in session.merges if merge.lines > 0]
    if not merges:
        return SessionOutcome(
            session.session_id, NOT_MERGED, "no commit on the branch adds the recorded lines", branch
        )
    changes = [(merge, change) for merge in merges for change in merge.changes]
    # Later work of the session is no verdict on its lines, unless it reverts them.
    kinds = {change.kind for _, change in changes if not change.by_session or change.kind == REVERTED}
    if now < max(merge.step.time for merge in merges) + days * _DAY:
        outcome = TOO_RECENT
    else:
        outcome = next((kind for kind in JUDGED if kind in kinds), UNTOUCHED)
    in_time = [change for _, change in changes if change.in_time and not change.by_session]
    return SessionOutcome(
        session.session_id,
        outcome,
        branch=branch,
        merged_lines=sum(merge.lines for merge in merges),
        rewritten_lines=sum(change.lines for change in in_time),
        fixed_lines=sum(change.lines for change in in_time if change.kind == FIXED),
        merges=[
            {
                "commit": merge.step.commit,
                "pull_request": merge.step.number,
                "merged_at": merge.step.time,
                "lines": merge.lines,
                "link": "run" if merge.in_a_row else "half",
            }
            for merge in merges
        ],
        changes=[
            {
                "kind": change.kind,
                "commit": change.step.commit,
                "pull_request": change.step.number,
                "changed_commit": merge.step.commit,
                "days_after_merge": round(change.days, 2),
                "lines": change.lines,
                "by_session": change.by_session,
            }
            for merge, change in sorted(changes, key=lambda item: item[1].step.time)
        ],
    )


class OutcomeCollector:
    """Takes the sessions of a report as they are read, then follows their lines."""

    def __init__(self, days: int) -> None:
        self.days = days
        # Each repository's working tree, with its sessions.
        self._repositories: dict[str, tuple[str, list[_Session]]] = {}
        self._order: list[str] = []
        self._results: dict[str, SessionOutcome] = {}
        self.failed_requests = 0

    def add(
        self, session_id: str, checkout: _Checkout, toplevel: str, events: Sequence[TraceEvent],
    ) -> None:
        self._order.append(session_id)
        if not toplevel:
            self._results[session_id] = SessionOutcome(
                session_id, UNKNOWN, "the session's repository is not available"
            )
            return
        files = _session_files(checkout, _working_trees(toplevel), events)
        if not files:
            self._results[session_id] = SessionOutcome(
                session_id, UNKNOWN, "no recorded write holds the text of a file in the repository"
            )
            return
        # Working trees of one repository share its history.
        shared = _git_line(toplevel, "rev-parse", "--git-common-dir")
        key = os.path.realpath(os.path.join(toplevel, shared)) if shared else toplevel
        self._repositories.setdefault(key, (toplevel, []))[1].append(_Session(session_id, files))

    def report(self, github_token: str = "", now: float | None = None) -> OutcomeReport:
        now = time.time() if now is None else now
        with _github_responses_cached() as responses:
            for toplevel, sessions in self._repositories.values():
                for outcome in self._follow_repository(toplevel, sessions, github_token, now):
                    self._results[outcome.session_id] = outcome
        self.failed_requests = _failed_requests(responses)
        return OutcomeReport(self.days, [self._results[session_id] for session_id in self._order])

    def _follow_repository(
        self, toplevel: str, sessions: list[_Session], token: str, now: float,
    ) -> list[SessionOutcome]:
        def first_write(session: _Session) -> float:
            return min(file.writes[0][0] for file in session.files.values())

        # A line two sessions wrote belongs to the first.
        sessions = sorted(sessions, key=first_write)
        try:
            history = _History(toplevel, first_write(sessions[0]), token)
            for step in history.steps:
                _add_merged(step, sessions, history)
                for session in sessions:
                    _follow(step, session, history, self.days)
        except _HistoryError as exc:
            reason = str(exc) or "git history could not be read"
            return [SessionOutcome(session.session_id, UNKNOWN, reason) for session in sessions]

        def cut_off(session: _Session) -> bool:
            """Work merged before the cut is in the clone's oldest commit, which adds nothing."""
            return (
                history.cut is not None
                and first_write(session) < history.cut + 1
                and not any(merge.lines > 0 for merge in session.merges)
            )

        return [
            SessionOutcome(
                session.session_id, UNKNOWN,
                "the clone is shallow, so the commit that merged the lines may be missing",
                history.branch,
            ) if cut_off(session) else _outcome(session, history.branch, now, self.days)
            for session in sessions
        ]


def _failed_requests(responses: Mapping[str, Any]) -> int:
    return sum(isinstance(value, Exception) for value in responses.values())


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

_MAX_TEXT_SESSIONS = 10


def format_outcomes_text(report: OutcomeReport, out: TextIO) -> None:
    w = out.write
    unit = "day" if report.days == 1 else "days"
    w(f"\nAfter merge (first {report.days} {unit} on the default branch):\n")
    judged = report.judged
    counts = ", ".join(f"{report.count(outcome)} {outcome}" for outcome in JUDGED)
    w(f"  Sessions: {counts} of {len(judged)} judged\n")
    others = [
        f"{report.count(outcome)} {label}"
        for outcome, label in (
            (TOO_RECENT, "too recent"), (NOT_MERGED, "not merged"), (UNKNOWN, "unknown"),
        )
        if report.count(outcome)
    ]
    if others:
        w(f"  Not judged: {', '.join(others)}\n")
    lines = report.lines
    if lines["merged_lines"]:
        w(
            f"  Lines: {lines['rewritten_lines']} of {lines['merged_lines']} merged lines "
            f"rewritten ({lines['rewritten_percent']:.0f}%), {lines['fixed_lines']} of them by a fix\n"
        )
    # The worst first, then those with the most rewritten lines.
    shown = sorted(
        (session for session in judged if session.outcome != UNTOUCHED),
        key=lambda session: (JUDGED.index(session.outcome), -session.rewritten_lines),
    )
    for session in shown[:_MAX_TEXT_SESSIONS]:
        change = next(item for item in session.changes if item["kind"] == session.outcome)
        number = change["pull_request"]
        where = change["commit"][:12] + (f" (#{number})" if number is not None else "")
        w(
            f"  {inert(session.session_id[:12])}: {session.outcome}, {session.rewritten_lines} of "
            f"{session.merged_lines} lines rewritten, {change['days_after_merge']:.0f}d after merge "
            f"by {where}\n"
        )
    if len(shown) > _MAX_TEXT_SESSIONS:
        w(f"  and {len(shown) - _MAX_TEXT_SESSIONS} more in the JSON report\n")
