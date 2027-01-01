"""List every change merged in a period, with the evidence each one has.

``agent-strace export --format changes --since DATE --until DATE`` writes the
population that a change-management test starts from: one row per pull request
merged to the default branch, and one per commit on that branch that no merged
pull request covers. Each row says which agent sessions are linked and which
evidence exists. Nothing is graded, and a row without evidence is still a row.

1. The branch's own commits come from local git (its first-parent history).
2. With a GitHub token, the merged pull requests come from the API. Without
   one, a pull request is a commit whose message names its number.
3. Sessions are linked by commit trailers, review notes, change records, and
   the lines that sessions in the trace store wrote.

An incomplete list that looks complete is worse than none, so a failed API
request or a shallow clone stops the export. Commit messages, API answers,
notes and change records are untrusted input.
"""

from __future__ import annotations

import csv
import hashlib
import http.client
import io
import json
import math
import os
import random
import re
import secrets
import time
import urllib.parse
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .blame import TRAILER_LINK, TRAILERS
from .ci_crosscheck import _remote_host
from .cognitive_debt import _github_get, _resolve_checkout
from .compliance import _parse_iso_time_bound
from .evidence_packet import canonical_digest
from .external_evidence import (
    _CLAUDE_SESSION_URL_RE,
    _COPILOT_URL_RE,
    AMP_THREAD_URL,
    _trailer_values,
    claude_session_urls,
    copilot_log_urls,
    printable_value,
)
from .fileutil import open_regular_file
from .http_post import post_error_detail
from .inert import inert
from .mcp_scan import _SINCE_DURATION
from .outcomes import (
    _OWN_NUMBER,
    _CLOCK_SLACK,
    _SAME_MERGE,
    _add_merged,
    _default_branch,
    _git_bytes,
    _git_line,
    _History,
    _HistoryError,
    _new_paths,
    _Session,
    _session_files,
    _Step,
    _working_trees,
)
from .pr_comment import _platform_token, _repo_from_remote, _valid_project
from .review_gate import CHANGE_RECORD_SCHEMA, _login, _moment, _sha
from .review_note import (
    MAX_SCAN_NOTES,
    NOTES_REF,
    UnsupportedNote,
    _list_notes,
    _patch_index,
    patch_ids,
    read_note_blob,
)
from .store import TraceStore
from .tickets import MAX_SUBJECT_CHARS, find_ticket_ids, load_patterns, recorded_tickets

SCHEMA_VERSION = "agent-strace-changes/v1"
CHANGE, DIRECT = "change", "direct_change"
NOTE_LINK, RECORD_LINK, LINES_LINK = "review_note", "change_record", "merged_lines"
SAMPLE_METHOD = (
    "rows with record=change in order, cut into SIZE groups of equal size; in each, in order, the row at "
    "int(random() * length), with one Python random.Random(SEED), where SEED is the string in sample.seed"
)

_DAY = 86400
_PAGE_SIZE = 100
_MAX_RECORD_BYTES = 4 * 1024 * 1024
# Commits named on one git command line, which Linux limits to 2 MB in all.
_COMMIT_BATCH = 500
# The subject git gives a merge of the shared branch into a local one: git pull, and git merge main.
# GitLab quotes the second name too, and its subject is that of a merge request.
_BRANCH_MERGE = re.compile(r"Merge (?:branch '([^']+)' (?:of |into (?!'))|remote-tracking branch 'origin/([^']+)')")
# The numbers in the merge messages of Bitbucket, of Gitea and Forgejo, and of
# Azure Repos. cognitive-debt reads the other forms only.
_NUMBERS = (
    *_OWN_NUMBER,
    re.compile(r"\AMerged in \S+ \(pull request #(\d{1,10})\)"),
    re.compile(r"\AMerge pull request #(\d{1,10}) in \S+ from "),
    re.compile(r"\APull request #(\d{1,10}): "),
    re.compile(r"\AMerge pull request '[^\n]*' \([#!](\d{1,10})\) from "),
    re.compile(r"\AMerged PR (\d{1,10}): "),
)
_SESSION_TRAILERS = tuple(
    re.compile(rf"^\s*(?:[*-]\s+)?{re.escape(name)}:\s*(\S.*)$", re.IGNORECASE) for name in TRAILERS
)
# A spreadsheet runs a cell that starts with one of these as a formula.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_GITHUB_API = "https://api.github.com"
PERIOD_FORM = (
    "use a date such as 2026-10-01, a time such as 2026-10-01T12:00:00Z, or a duration back from now such as 90d or 12h"
)


class ChangesExportError(ValueError):
    """The changes cannot be listed. The message says why."""


@dataclass
class _Record:
    """What the export uses of one change record file."""

    path: str
    sha256: str
    intact: bool
    head: str | None
    result: str | None
    approvals_read: bool
    independent: str | None
    sessions: list[str]
    tickets: list[str]


@dataclass
class _Row:
    """One pull request, or one commit that no pull request covers.

    ``steps`` are its commits on the branch, oldest first. A rebase merge has
    several, and a pull request that the clone does not have has none.
    """

    number: int | None
    when: float
    time_from: str
    steps: list[_Step] = field(default_factory=list)
    merge_commit: str | None = None
    authors: list[str] = field(default_factory=list)
    head_sha: str | None = None
    # Texts that can name a ticket: the title and the branch, from the API.
    texts: list[str] = field(default_factory=list)

    @property
    def commits(self) -> list[str]:
        """Return the commits a note can be attached to, newest first."""
        found = [self.head_sha] if self.head_sha else []
        for step in reversed(self.steps):
            found += [step.commit, *step.merged]
        return list(dict.fromkeys(found))

    @property
    def head(self) -> str | None:
        """Return the pull request's last commit, or None when that is not known."""
        if self.head_sha:
            return self.head_sha
        return next(iter(self.steps[-1].merged), None) if self.steps else None

    @property
    def messages(self) -> list[str]:
        return [text for step in self.steps for text in (step.message, *step.merged.values())]


@dataclass
class ChangesExport:
    header: dict[str, Any]
    rows: list[dict[str, Any]]

    def summary(self, where: str) -> str:
        """Return the lines for stderr: what was written, and what it does not show."""
        head = self.header
        lines = [
            f"{head['changes']} pull request(s) and {head['direct_changes']} direct change(s) from "
            f"{head['since']} to {head['until']} written to {where}"
        ]
        sample = head["sample"]
        if sample:
            lines.append(f"Sample: {sample['size']} of {sample['population']} pull requests, seed {sample['seed']}")
        return "".join(f"{line}\n" for line in (*lines, *(f"Limit: {text}" for text in head["limits"])))


# ---------------------------------------------------------------------------
# The branch
# ---------------------------------------------------------------------------

def _shared_branch(cwd: str) -> tuple[str, str]:
    """Return the ref and name of the default branch, as the remote has it.

    A commit that was not pushed is no change to the shared branch yet.
    """
    ref, name = _default_branch(cwd)
    remote = f"refs/remotes/origin/{name}"
    if ref.startswith("refs/heads/") and _git_line(cwd, "rev-parse", "--verify", "--quiet", remote):
        ref = remote
    return ref, name.removeprefix("origin/")


def _certain(times: Sequence[float], now: float) -> set[int]:
    """Return the positions in every longest run of *times* that never goes back.

    A date after *now* is wrong. When two dates contradict each other and
    nothing else tells which one is wrong, neither is returned.
    """
    used = [index for index, when in enumerate(times) if when <= now]

    def lengths(values: Iterable[float]) -> list[int]:
        """Return the length of the longest run that ends at each value."""
        tails: list[float] = []
        found = []
        for value in values:
            at = bisect_right(tails, value)
            tails[at:at + 1] = [value]
            found.append(at + 1)
        return found

    ending = lengths(times[index] for index in used)
    starting = lengths(-times[index] for index in reversed(used))[::-1]
    longest = max(ending, default=0)
    on_run = [
        (place, index) for place, rest, index in zip(ending, starting, used) if place + rest - 1 == longest
    ]
    places = Counter(place for place, _ in on_run)
    return {index for place, index in on_run if places[place] == 1}


def _landed(
    times: Sequence[float], since: float, until: float, now: float,
) -> dict[int, tuple[float, str]]:
    """Return the positions of the commits that reached the branch in the period: when, and how that is known.

    Git records when a commit was made, by the clock of who made it. Most
    clocks are right, so a date that does not fit between those of the commits
    around it is wrong. That commit can have arrived at any time between its
    neighbours. It is listed when that can be in the period, because
    otherwise a wrong date would hide it from every period.
    """
    found: dict[int, tuple[float, str]] = {}
    kept = _certain(times, now)
    after: dict[int, float] = {}
    above = now
    for index in range(len(times) - 1, -1, -1):
        after[index] = above
        if index in kept:
            above = times[index]
    below = float("-inf")
    for index, when in enumerate(times):
        if index in kept:
            below = when
            if since <= when <= until:
                found[index] = when, "commit"
            continue
        low, high = max(below, since), min(after[index], until)
        if low <= high:
            found[index] = (when, "commit") if since <= when <= min(until, now) else (
                min(max(when, low), high), "estimate"
            )
    return found


class _Branch:
    """The commits that reached the branch in a period, oldest first.

    That is its first-parent history. A merge that ``git pull`` or ``git merge
    main`` made has the local commits there, and the shared branch as its second
    parent, so that side is read as well. The subject of a merge is untrusted, so it only ever
    adds commits. A merge that names its pull request is no pull.
    """

    def __init__(self, cwd: str, tip: str, name: str, since: float, until: float, now: float) -> None:
        self._cwd = cwd
        commits = self._log("%ct%x00%s", tip)
        self.tip_time = float(commits[tip][1]) if tip in commits else 0.0
        # When each commit of the period landed. The steps have a day more on both sides,
        # because GitHub can merge a commit some time after it was made.
        self.landed: dict[str, tuple[float, str]] = {}
        chains = self._chains(tip, name, commits)
        self.parents = {commit: commits[commit][0] for commit in self.order}
        self.times = {commit: float(commits[commit][1]) for commit in self.order}
        if _git_line(cwd, "rev-parse", "--is-shallow-repository") == "true" and any(
            not commits[chain[0]][0] and float(commits[chain[0]][1]) >= since for _, chain in chains
        ):
            raise ChangesExportError(
                "the clone is shallow and starts inside the period; run git fetch --unshallow first"
            )
        for merge, chain in chains:
            # Another side was made between the commit it left from and its merge.
            around = [*commits[chain[0]][0][:1], *chain, merge] if merge else chain
            times = [float(commits[commit][1]) if commit in commits else 0.0 for commit in around]
            own = set(chain)
            self.landed.update(
                (around[index], when) for index, when in _landed(times, since, until, now).items()
                if around[index] in own
            )
        self._near = {
            commit for commit in self.order
            if commit in self.landed or since - _CLOCK_SLACK <= float(commits[commit][1]) <= until + _CLOCK_SLACK
        }
        self.authors: dict[str, str] = {}
        self.steps = self._steps(commits)

    def _log(self, form: str, *revisions: str) -> dict[str, tuple[list[str], str, str]]:
        """Return the parents and the two fields of *form* of each commit in *revisions*."""
        raw = _git_bytes(
            self._cwd, "-c", "log.showSignature=false", "log", "-z", "--no-color",
            f"--format=%H%x00%P%x00{form}", *revisions, "--",
        ).decode("utf-8", "replace").split("\0")
        return {
            commit: (parents.split(), first, second)
            for commit, parents, first, second in zip(*(raw[at::4] for at in range(4)))
        }

    def _chains(
        self, tip: str, name: str, commits: Mapping[str, tuple[list[str], str, str]],
    ) -> list[tuple[str, list[str]]]:
        """Return the branch, and each merge of the shared branch with its other side, each oldest first."""
        seen: set[str] = set()
        chains: list[tuple[str, list[str]]] = []
        sides: dict[str, list[str]] = {}
        waiting = [(tip, "")]
        while waiting:
            commit, merge = waiting.pop(0)
            chain: list[str] = []
            while commit in commits and commit not in seen:
                seen.add(commit)
                chain.append(commit)
                parents, _, subject = commits[commit]
                pulled = _BRANCH_MERGE.match(subject) if len(parents) == 2 else None
                if pulled and (pulled[1] or pulled[2]) == name and _message_number(subject) is None:
                    waiting.append((parents[1], commit))
                commit = parents[0] if parents else ""
            if chain:
                chain.reverse()
                chains.append((merge, chain))
                sides[merge] = chain
        # From the newest: a merge, then its other side, then what was below it.
        newest: list[str] = []
        stack = list(sides.get("", ()))
        while stack:
            commit = stack.pop()
            newest.append(commit)
            stack.extend(sides.get(commit, ()))
        self.pulls = len(chains) - 1 if chains else 0
        self.order = {commit: index for index, commit in enumerate(reversed(newest))}
        return chains

    def _steps(self, commits: Mapping[str, tuple[list[str], str, str]]) -> list[_Step]:
        """Return the commits in and near the period, each with the commits it merged."""
        ordered = sorted(self.order, key=self.order.__getitem__)
        first = next((index for index, commit in enumerate(ordered) if commit in self._near), None)
        if first is None:
            return []
        seen = set(ordered[:first])
        for commit in ordered[:first]:
            # What was merged before the period is not merged again in it.
            queue = commits[commit][0][1:]
            while queue:
                other = queue.pop()
                if other in commits and other not in seen:
                    seen.add(other)
                    queue.extend(commits[other][0])
        merged: dict[str, list[str]] = {}
        for commit in ordered[first:]:
            seen.add(commit)
            queue, found = commits[commit][0][:0:-1], []
            while queue:
                other = queue.pop()
                if other in commits and other not in seen and other not in self.order:
                    seen.add(other)
                    found.append(other)
                    queue.extend(commits[other][0])
            merged[commit] = found
        # Only the messages that are needed: those of a whole history can take gigabytes.
        needed = [commit for step in self._near for commit in (step, *merged[step])]
        details: dict[str, tuple[list[str], str, str]] = {}
        for at in range(0, len(needed), _COMMIT_BATCH):
            details.update(self._log("%an%x00%B", "--no-walk", *needed[at:at + _COMMIT_BATCH]))
        steps = []
        for commit in ordered[first:]:
            if commit in self._near:
                self.authors.update((name, details[name][1]) for name in (commit, *merged[commit]))
                steps.append(_Step(
                    commit, commits[commit][0][0] if commits[commit][0] else "", float(commits[commit][1]),
                    details[commit][2], {name: details[name][2] for name in merged[commit]},
                ))
        return steps


def _fill_authors(rows: Iterable[_Row], authors: Mapping[str, str]) -> None:
    """Fill in the git authors of the rows that have no author from GitHub.

    Who merged is not who wrote, so the authors of a merge are those of the
    commits it brought in.
    """
    for row in rows:
        if not row.authors:
            wrote = [commit for step in row.steps for commit in (step.merged or (step.commit,))]
            row.authors = list(dict.fromkeys(authors[commit] for commit in wrote if authors.get(commit)))


# ---------------------------------------------------------------------------
# Pull requests
# ---------------------------------------------------------------------------

def _repository(cwd: str) -> tuple[str, str]:
    """Return the path of ``origin``, such as ``owner/name``, and its host."""
    url = _git_line(cwd, "remote", "get-url", "origin")
    host = _remote_host(url)
    return (_repo_from_remote(url), host) if host else ("", "")


class _GitHub:
    """Reads merged pull requests.

    The export stops when their list cannot be read. Looking up a commit is
    optional: after one failure no other commit is asked about.
    """

    def __init__(self, repository: str, branch: str, token: str) -> None:
        self.root = f"/repos/{repository}"
        self.branch = branch
        self._token = token
        self.asked_commits = 0
        # Commits that were not asked about, because a request failed, and why.
        self.skipped = 0
        self.failure = ""
        self.list_path = (
            f"{self.root}/pulls?state=closed&base={urllib.parse.quote(branch, safe='')}"
            f"&sort=updated&direction=desc&per_page={_PAGE_SIZE}"
        )

    def _list(self, path: str) -> list[Any]:
        found = _github_get(path, self._token)
        if not isinstance(found, list):
            raise ChangesExportError("GitHub did not answer with a list of pull requests")
        return found

    def _pull(self, item: Any) -> _Row | None:
        """Return the row of a merged pull request, or None."""
        if not isinstance(item, dict) or type(item.get("number")) is not int:
            raise ChangesExportError("GitHub listed a pull request without a number")
        if item.get("merged_at") is None:
            return None
        when = _moment(item["merged_at"])
        if when is None:
            raise ChangesExportError(f"GitHub gave no readable merge time for pull request {item['number']}")
        head = item.get("head") if isinstance(item.get("head"), dict) else {}
        login = _login(item.get("user"))
        return _Row(
            item["number"], when, "github",
            merge_commit=_sha(item.get("merge_commit_sha")),
            authors=[login] if login else [],
            head_sha=_sha(head.get("sha")),
            texts=[text for text in (item.get("title"), head.get("ref")) if isinstance(text, str)],
        )

    def merged(self, since: float) -> dict[int, _Row]:
        """Return the pull requests merged from *since* on, by number."""
        rows: dict[int, _Row] = {}
        page = 1
        while True:
            try:
                items = self._list(f"{self.list_path}&page={page}")
            except (OSError, ValueError, http.client.HTTPException) as exc:
                if isinstance(exc, ChangesExportError):
                    raise
                raise ChangesExportError(
                    f"the merged pull requests could not be read from GitHub: {post_error_detail(exc)}. Without "
                    "GITHUB_TOKEN and GH_TOKEN they are found from commit messages instead"
                ) from None
            for item in items:
                row = self._pull(item)
                base = item.get("base")
                if row and row.number is not None and isinstance(base, dict) and base.get("ref") == self.branch:
                    rows.setdefault(row.number, row)
            # The list is by last update, and a merge is an update.
            oldest = _moment(items[-1].get("updated_at")) if items else None
            if len(items) < _PAGE_SIZE or (oldest is not None and oldest < since):
                return rows
            page += 1

    def of_commit(self, commit: str, on_branch: Mapping[str, int]) -> _Row | None:
        """Return the merged pull request that brought *commit* to the branch, or None.

        Its merge commit is on the branch. The name of its base is not
        compared, because the branch can have had another name then.
        """
        if self.failure:
            self.skipped += 1
            return None
        self.asked_commits += 1
        try:
            items = self._list(f"{self.root}/commits/{commit}/pulls")
        except (OSError, ValueError, http.client.HTTPException) as exc:
            self.skipped += 1
            self.failure = str(exc) if isinstance(exc, ChangesExportError) else post_error_detail(exc)
            return None
        found = [row for row in map(self._pull, items) if row and row.merge_commit in on_branch]
        return min(found, key=lambda row: row.when) if found else None


def _message_number(message: str) -> int | None:
    return next((int(match[1]) for match in (p.search(message) for p in _NUMBERS) if match), None)


def _by_message(branch: _Branch) -> list[_Row]:
    """Return a row for each pull request the messages name, and each other commit.

    Commits in a row that name the same number, made in one go, are one pull request. A later
    one is no part of it: the pull request was merged by then.
    """
    rows: list[_Row] = []
    named: set[int] = set()
    last = -1
    for step in branch.steps:
        if step.commit not in branch.landed:
            continue
        when, source = branch.landed[step.commit]
        number = _message_number(step.message)
        at = branch.order[step.commit]
        if (
            number is not None and rows and rows[-1].number == number and at == last + 1
            and abs(step.time - rows[-1].steps[-1].time) <= _SAME_MERGE
        ):
            row = rows[-1]
        else:
            row = _Row(None if number in named else number, when, source)
            rows.append(row)
        last = at
        if number is not None:
            named.add(number)
        row.steps.append(step)
        row.when, row.time_from, row.merge_commit = when, source, step.commit
    return rows


def _by_github(github: _GitHub, branch: _Branch, since: float) -> list[_Row]:
    """Return a row for each pull request GitHub lists, and each commit it has none for."""
    pulls = github.merged(since - _DAY)
    by_commit: dict[str, list[_Row]] = {}
    for row in pulls.values():
        if row.merge_commit:
            by_commit.setdefault(row.merge_commit, []).append(row)
    times = {step.commit: step.time for step in branch.steps}
    direct: list[_Row] = []
    rebased: _Row | None = None
    for step in branch.steps:
        rows = by_commit.get(step.commit, [])
        if rows:
            rebased = None
        elif rebased is not None and abs(times.get(rebased.merge_commit or "", 0.0) - step.time) <= _SAME_MERGE:
            # A rebase merge puts its commits on the branch in one go, so the ones up to the last are its own.
            rows = [rebased]
        elif step.commit not in branch.landed:
            continue
        else:
            rebased = None
            found = github.of_commit(step.commit, branch.order)
            if found is None or found.number is None:
                when, source = branch.landed[step.commit]
                direct.append(_Row(None, when, source, [step], step.commit))
                continue
            pull = pulls.get(found.number, found)
            merge = pull.merge_commit or step.commit
            if merge not in branch.order:
                # The list and this answer name different merge commits, and the clone lacks the list's.
                when, source = branch.landed[step.commit]
                direct.append(_Row(None, when, source, [step], step.commit))
                continue
            rows = [pulls.setdefault(found.number, pull)]
            if branch.order[merge] > branch.order[step.commit] and len(branch.parents[merge]) == 1:
                rebased = pull
        for row in rows:
            row.steps.append(step)
    return [*pulls.values(), *direct]


# ---------------------------------------------------------------------------
# Evidence
# ---------------------------------------------------------------------------

def _trailer_sessions(messages: Iterable[str]) -> list[str]:
    """Return the sessions that trailers name, on any line: a squash keeps them in the middle."""
    found: list[str] = []
    for message in messages:
        for pattern in _SESSION_TRAILERS:
            found += [
                printable_value(value.removeprefix(AMP_THREAD_URL)) for value in _trailer_values(message, pattern)
            ]
        found += [url for url in claude_session_urls(message) if _CLAUDE_SESSION_URL_RE.match(url)]
        found += [url for url in copilot_log_urls(message) if _COPILOT_URL_RE.match(url)]
    return [value for value in dict.fromkeys(found) if value]


def _merged_sessions(
    store: TraceStore, toplevel: str, branch: _Branch, until: float, wanted: set[str],
) -> tuple[dict[str, list[str]], int]:
    """Return the stored sessions whose lines each commit added, and how many were compared.

    The match is the one ``cognitive-debt`` uses for what happened after merge.
    *wanted* are the commits of the rows, and nothing after them is read.
    """
    try:
        metas = [
            meta for meta in store.list_sessions_strict(strict_event_tenants=False) if meta.started_at <= until
        ]
        shared = _common_dir(toplevel)
        trees = _working_trees(toplevel)
        sessions = []
        for meta in metas:
            checkout = _resolve_checkout(meta)
            if not os.path.isdir(checkout.cwd) or _common_dir(checkout.cwd) != shared:
                continue
            files = _session_files(checkout, trees, store.load_events(meta.session_id))
            if files:
                sessions.append(_Session(meta.session_id, files))
    except (OSError, TypeError, ValueError) as exc:
        raise ChangesExportError(f"the trace store could not be read: {inert(exc)}") from None
    if not sessions:
        return {}, 0

    def first_write(session: _Session) -> float:
        return min(file.writes[0][0] for file in session.files.values())

    # A line two sessions wrote belongs to the first.
    sessions.sort(key=first_write)
    chain = [(commit, next(iter(parents), ""), branch.times[commit]) for commit, parents in branch.parents.items()]
    last = max((at for at, (commit, _, _) in enumerate(chain) if commit in wanted), default=-1)
    history = _History(toplevel, first_write(sessions[0]), "", chain[:last + 1])
    for step in history.steps:
        _add_merged(step, sessions, history)
        for old, new in _new_paths(step).items():
            for session in sessions:
                # The session may still merge work it did under the old name.
                if old in session.files:
                    session.files.setdefault(new, session.files[old])
    found: dict[str, list[str]] = {}
    for session in sessions:
        for merge in session.merges:
            found.setdefault(merge.step.commit, []).append(session.session_id)
    return found, len(sessions)


def _common_dir(cwd: str) -> str:
    """Return the git directory that all working trees of the repository share, or ""."""
    shared = _git_line(cwd, "rev-parse", "--git-common-dir")
    return os.path.realpath(os.path.join(cwd, shared)) if shared else ""


class _Notes:
    """The review notes of the clone."""

    def __init__(self, cwd: str, rows: Sequence[_Row]) -> None:
        self._cwd = cwd
        self._attached = _list_notes(cwd=cwd) or {}
        self.unsupported = 0
        self.compared = len(self._attached) <= MAX_SCAN_NOTES
        self._patches: dict[str, str] = {}
        self._index: dict[str, dict[str, Any]] = {}
        # A squash or rebase merge makes a new commit, which can have the patch ID of the old one.
        unattached = [
            step.commit for row in rows if not self._attached.keys() & set(row.commits) for step in row.steps
        ] if self._attached else []
        if unattached:
            self._index = _patch_index(self._attached, cwd=cwd)
        if self._index:
            for at in range(0, len(unattached), _COMMIT_BATCH):
                found = patch_ids(unattached[at:at + _COMMIT_BATCH], cwd=cwd)
                self.compared = self.compared and found is not None
                self._patches.update(found or {})

    def limits(self) -> list[str]:
        if not self._attached:
            return [
                "This clone has no review notes. A clone does not fetch them: run "
                f"git fetch origin {NOTES_REF}:{NOTES_REF}"
            ]
        found = [f"{self.unsupported} review note(s) could not be read."] if self.unsupported else []
        if not self.compared:
            found.append("Not every review note could be compared with squash and rebase merges by patch ID.")
        return found

    def find(self, row: _Row) -> dict[str, Any] | None:
        for commit in row.commits:
            if commit not in self._attached:
                continue
            try:
                return read_note_blob(self._attached[commit], cwd=self._cwd)
            except UnsupportedNote:
                self.unsupported += 1
        for step in reversed(row.steps):
            note = self._index.get(self._patches.get(step.commit, ""))
            if note is not None:
                return note
        return None


def _natural(path: str) -> list[tuple[int, int, str]]:
    """Sort key that puts run 10 after run 9."""
    return [
        (1, int(part), "") if part.isascii() and part.isdigit() else (0, 0, part)
        for part in re.split(r"([0-9]{1,30})", path)
    ]


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


class _Records:
    """The change record of each row, from those saved in a directory.

    Every file is read and counted, one at a time. A directory can hold a
    record for each run of each pull request, so only the best one of a row is
    kept, and of that only what the export uses.
    """

    def __init__(self, folder: str, repository: str, rows: Iterable[_Row]) -> None:
        self.unreadable = self.changed = self.other_repository = 0
        self._rows = {str(row.number): row for row in rows if row.number is not None}
        self._best: dict[str, _Record] = {}
        root = Path(folder)
        if not root.is_dir():
            raise ChangesExportError("--change-records is not a directory")

        def stop(exc: OSError) -> None:
            raise ChangesExportError(f"--change-records could not be read: {exc.strerror or type(exc).__name__}")

        for directory, folders, names in os.walk(root, onerror=stop):
            folders.sort()
            for name in names:
                path = Path(directory, name)
                if name.endswith(".json"):
                    self._read(path, path.relative_to(root).as_posix(), repository.casefold())

    def _read(self, path: Path, name: str, repository: str) -> None:
        try:
            if path.is_symlink():
                raise ValueError
            with os.fdopen(open_regular_file(path), "rb") as file:
                raw = file.read(_MAX_RECORD_BYTES + 1)
            if len(raw) > _MAX_RECORD_BYTES:
                raise ValueError
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (OSError, ValueError, RecursionError):
            self.unreadable += 1
            return
        if not isinstance(data, dict) or data.get("schema") != CHANGE_RECORD_SCHEMA:
            return
        named, number = _part(data, "change", "repository"), _part(data, "change", "id")
        if not isinstance(named, str) or named.casefold() != repository or not isinstance(number, str):
            self.other_repository += 1
            return
        intact = _intact(data)
        self.changed += not intact
        row = self._rows.get(number)
        if row is None:
            return
        listed = _part(data, "agent_involvement", "sessions")
        sessions = [
            item.get("session_id") if isinstance(item, dict) else None
            for item in (listed if isinstance(listed, list) else ())
        ]
        record = _Record(
            name, hashlib.sha256(raw).hexdigest(), intact, _sha(_part(data, "change", "head_sha")),
            _one_of(_part(data, "gate", "result"), ("pass", "fail")),
            _part(data, "approval", "recorded") is True,
            _one_of(_part(data, "approval", "independent"), ("yes", "no", "unknown", "none")),
            [session for session in sessions if isinstance(session, str) and printable_value(session)],
            [
                ticket["id"] for ticket in recorded_tickets(_part(data, "evidence", "request", "facts", "tickets"))
                if printable_value(ticket["id"])
            ],
        )
        best = self._best.get(number)
        if best is None or _rank(record, row) > _rank(best, row):
            self._best[number] = record

    def find(self, row: _Row) -> _Record | None:
        """Return the record of the head that was merged, else of the latest run."""
        return self._best.get(str(row.number))


def _part(data: Any, *names: str) -> Any:
    for name in names:
        data = data.get(name) if isinstance(data, dict) else None
    return data


def _rank(record: _Record, row: _Row) -> tuple[Any, ...]:
    return (
        record.intact, row.head is not None and record.head == row.head, record.approvals_read, _natural(record.path),
    )


def _intact(data: dict[str, Any]) -> bool:
    """Return True if the record still has the digest it was written with."""
    integrity = data.get("integrity")
    if not isinstance(integrity, dict):
        return False
    rest = {**data, "integrity": {key: value for key, value in integrity.items() if key != "record_sha256"}}
    try:
        return canonical_digest(rest) == integrity.get("record_sha256")
    except (ValueError, RecursionError):
        return False


def _one_of(value: Any, allowed: Sequence[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _record_facts(row: _Row, record: _Record) -> dict[str, Any]:
    """Return what the export says about a change record. An edited one proves nothing more."""
    facts: dict[str, Any] = {
        "path": inert(record.path), "sha256": record.sha256, "intact": record.intact, "covers_merged_head": None,
    }
    if record.intact and record.head and row.head:
        facts["covers_merged_head"] = record.head == row.head
    return facts


def _row_dict(
    row: _Row, notes: _Notes, records: _Records | None, by_lines: Mapping[str, list[str]],
    session_tickets: Mapping[str, list[str]], tickets: Sequence[str],
) -> dict[str, Any]:
    note = notes.find(row)
    record = records.find(row) if records is not None else None
    facts = _record_facts(row, record) if record else None
    used = record if record is not None and record.intact else None
    # A verdict on an earlier head says nothing about the code that was merged.
    judged = used if facts and facts["covers_merged_head"] is not False else None
    links: dict[str, str] = {}
    for session in _trailer_sessions(row.messages):
        links.setdefault(session, TRAILER_LINK)
    for item in note["sessions"] if note else ():
        links.setdefault(item["session_id"], NOTE_LINK)
    for session in used.sessions if used else ():
        links.setdefault(session, RECORD_LINK)
    for step in row.steps:
        for commit in (step.commit, *step.merged):
            for session in by_lines.get(commit, ()):
                links.setdefault(session, LINES_LINK)

    review = None
    if judged:
        review = {"source": RECORD_LINK, "result": judged.result}
    elif note:
        # A note has no threshold, so it has findings but no verdict.
        review = {
            "source": NOTE_LINK, "result": None,
            "findings": {item["name"]: item["status"] for item in note["findings"]},
        }
    named = list(tickets)
    for session in links:
        named += session_tickets.get(session, ())
    if used:
        named += used.tickets
    unique: dict[str, str] = {}
    for ticket in named:
        unique.setdefault(ticket.casefold(), ticket)
    return {
        "record": CHANGE if row.number is not None else DIRECT,
        "number": row.number,
        "merge_commit": row.merge_commit,
        "merged_at": _utc(row.when),
        "time_from": row.time_from,
        "commits": [step.commit for step in row.steps],
        "authors": [inert(name) for name in row.authors],
        "agent_sessions": [{"session_id": session, "link": link} for session, link in links.items()],
        "review": review,
        "change_record": facts,
        "approval_independent": judged.independent if judged and judged.approvals_read else None,
        "tickets": list(unique.values()),
    }


def _row_tickets(rows: Sequence[_Row], limits: list[str]) -> list[list[str]]:
    """Return the ticket IDs in the subjects, titles and branches of each row."""
    patterns = load_patterns(".")
    if not patterns:
        return [[] for _ in rows]
    texts: list[str] = []
    owners: list[int] = []
    for index, row in enumerate(rows):
        for text in (*row.texts, *(message.split("\n", 1)[0] for message in row.messages)):
            if text:
                texts.append(text[:MAX_SUBJECT_CHARS])
                owners.append(index)
    found = find_ticket_ids(patterns, texts, "commit subjects")
    if found is None:
        limits.append("Ticket IDs in commit subjects, titles and branches could not be searched.")
    result: list[list[str]] = [[] for _ in rows]
    for index, ids in zip(owners, found or ()):
        result[index] += ids
    return result


# ---------------------------------------------------------------------------
# The export
# ---------------------------------------------------------------------------

def _utc(when: float) -> str:
    return datetime.fromtimestamp(int(when), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def draw_sample(numbers: Sequence[int], size: int, seed: str) -> set[int]:
    """Return *size* of *numbers*, one from each of *size* groups in order.

    The groups spread the sample over the period. Only ``random()`` is used:
    for one seed, every Python version gives the same numbers.
    """
    size = min(size, len(numbers))
    edges = [at * len(numbers) // size for at in range(size + 1)] if size else []
    draw = random.Random(seed)
    return {
        numbers[start + int(draw.random() * (end - start))] for start, end in zip(edges, edges[1:])
    }


def period_bound(value: str, *, end_of_day: bool = False) -> float | None:
    """Return the time a --since or --until value names, or None when it cannot be read.

    A date or a time with no zone is UTC, and a number alone is days, as for
    ``mcp-scan --since``. With *end_of_day*, a date covers that whole day.
    """
    value = value.strip()
    duration = _SINCE_DURATION.fullmatch(value)
    try:
        if duration:
            unit = 3600 if duration[2].lower() == "h" else _DAY
            found: float | None = time.time() - float(duration[1]) * unit
        else:
            found = _parse_iso_time_bound(value, end_of_day)
    except (ValueError, OverflowError):
        return None
    # From 1970 to 9999, the years that can be written as a date.
    return found if found is not None and math.isfinite(found) and 0 <= found < 253402300800 else None


def _read_changes(
    toplevel: str, branch: tuple[str, str], since: float, until: float, now: float,
) -> tuple[list[_Row], _Branch, dict[str, Any], list[str]]:
    """Return the rows of the period in order, the branch, the header's facts, and the limits."""
    ref, name = branch
    tip = _git_line(toplevel, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    found = _Branch(toplevel, tip, name, since, until, now)
    repository, host = _repository(toplevel)
    queries = [f"git log --first-parent {tip}"]
    if found.pulls:
        queries.append(f"git log --first-parent MERGE^2, for {found.pulls} merge(s) of {name} into a local branch")
    limits: list[str] = []
    token = _platform_token("github")[0]
    on_github = (
        host in ("github.com", "ssh.github.com") and _valid_project(repository, "github")
        and not {".", ".."} & set(repository.split("/"))
    )
    if token and on_github:
        github = _GitHub(repository, name, token)
        rows = _by_github(github, found, since)
        source = "github"
        queries.append(f"GET {_GITHUB_API}{github.list_path}")
        if github.asked_commits:
            queries.append(f"GET {_GITHUB_API}{github.root}/commits/COMMIT/pulls, for {github.asked_commits} commit(s)")
        if github.skipped:
            limits.append(
                f"{github.skipped} commit(s) could not be looked up on GitHub ({github.failure}). They are listed "
                "as direct changes, but can be from a pull request."
            )
    else:
        rows = _by_message(found)
        source = "commit_messages"
        why = "no GITHUB_TOKEN or GH_TOKEN is set" if on_github else "origin is not on github.com"
        limits.append(
            f"Pull requests were found from merge and squash commit messages, because {why}. One whose "
            "commits do not name its number is listed as direct changes, and a message can name a wrong number."
        )
    numbers = {row.number for row in rows}
    rows = sorted(
        (row for row in rows if since <= row.when <= until),
        key=lambda row: (row.number is None, row.when, row.number or 0),
    )
    _fill_authors(rows, found.authors)
    missing = sum(not row.steps and row.merge_commit not in found.order for row in rows)
    if missing:
        limits.append(
            f"{missing} pull request(s) have no commit on the branch in this clone. Run git fetch and "
            "export again: direct changes can be missing too. If that does not help, the branch was rewritten."
        )
    steps = {step.commit: step for row in rows for step in row.steps}
    hidden = [
        named for step in steps.values()
        if (named := {_message_number(text) for text in step.merged.values()} - numbers - {None})
    ]
    if hidden:
        unlisted = set().union(*hidden)
        limits.append(
            f"{len(hidden)} merge(s) brought in commits whose messages name {len(unlisted)} other "
            f"number(s), such as #{min(unlisted)}, that have no row of their own. A pull request that was "
            f"merged to {name} before such a merge can be missing."
        )
    moved = sum(row.time_from == "estimate" for row in rows)
    if moved:
        limits.append(
            f"{moved} row(s) have a commit whose date does not fit the commits around it. They are listed "
            "because they can be from this period, with the nearest time that fits."
        )
    facts = {
        "repository": repository or None, "branch": name, "tip": tip, "tip_committed_at": _utc(found.tip_time),
        "pull_requests_from": source, "queries": queries,
    }
    return rows, found, facts, limits


def export_changes(
    store: TraceStore, since: float, until: float | None, *, change_records: str = "",
    sample: int = 0, seed: str = "", as_csv: bool = False, now: float | None = None,
) -> tuple[ChangesExport, str]:
    """Return the changes from *since* to *until* (default: now) in the current directory's clone, and their text.

    Raises ChangesExportError when the list would not be complete.
    """
    now = time.time() if now is None else now
    until = now if until is None else until
    if since > now:
        raise ChangesExportError("--since is in the future")
    if since > until:
        raise ChangesExportError("--since is after --until")
    toplevel = _git_line(os.getcwd(), "rev-parse", "--show-toplevel")
    if not toplevel:
        raise ChangesExportError("the current directory is not in a git working tree")
    try:
        rows, branch, facts, limits = _read_changes(toplevel, _shared_branch(toplevel), since, until, now)
        wanted = {commit for row in rows for step in row.steps for commit in (step.commit, *step.merged)}
        by_lines, compared = _merged_sessions(store, toplevel, branch, until, wanted)
    except _HistoryError as exc:
        raise ChangesExportError(str(exc) or "git history could not be read") from None
    records = _Records(change_records, facts["repository"] or "", rows) if change_records else None
    notes = _Notes(toplevel, rows)
    session_tickets = {
        meta.session_id: [ticket["id"] for ticket in recorded_tickets(meta.tickets)] for meta in store.list_sessions()
    }
    tickets = _row_tickets(rows, limits)
    out = [
        _row_dict(row, notes, records, by_lines, session_tickets, found) for row, found in zip(rows, tickets)
    ]

    if until > now:
        limits.append("The period had not ended when this was written.")
    if not compared:
        limits.append("The trace store holds no session that wrote to this repository.")
    if records is None:
        limits.append("No change records were read, so verdicts and approvals are not known: see --change-records.")
    else:
        for count, text in (
            (records.unreadable, "JSON file(s) in the change records directory could not be read, or are links or over 4 MiB."),
            (records.changed, "change record(s) do not match their own digest, so what they say was not used."),
            (records.other_repository, "change record(s) name another repository or no pull request."),
        ):
            if count:
                limits.append(f"{count} {text}")
    limits += notes.limits()

    drawn = None
    if sample:
        seed = seed or secrets.token_hex(8)
        numbers = [row["number"] for row in out if row["record"] == CHANGE]
        chosen = draw_sample(numbers, sample, seed)
        for row in out:
            row["sampled"] = row["number"] in chosen
        drawn = {
            "requested": sample, "size": len(chosen), "population": len(numbers), "seed": seed,
            "method": SAMPLE_METHOD,
        }
    body = _csv_rows(out, sampled=bool(sample)) if as_csv else "".join(json.dumps(row) + "\n" for row in out)
    header = {
        "record": "header",
        "schema": SCHEMA_VERSION,
        "generated_by": f"agent-strace {__version__}",
        "generated_at": _utc(now),
        **facts,
        "since": _utc(since),
        "until": _utc(until),
        "timezone": "UTC",
        "row_count": len(out),
        "changes": sum(row["record"] == CHANGE for row in out),
        "direct_changes": sum(row["record"] == DIRECT for row in out),
        "rows_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "sample": drawn,
        "limits": limits,
    }
    lead = _csv_header(header) if as_csv else json.dumps(header) + "\n"
    return ChangesExport(header, out), lead + body


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    return f"'{inert(text)}" if text.startswith(_FORMULA_START) else inert(text)


def _csv_text(rows: Iterable[Sequence[Any]]) -> str:
    out = io.StringIO()
    csv.writer(out, quoting=csv.QUOTE_ALL).writerows([_cell(value) for value in row] for row in rows)
    return out.getvalue()


def _csv_header(header: Mapping[str, Any]) -> str:
    rows: list[tuple[str, Any]] = []
    for key, value in header.items():
        if key == "record":
            continue
        if isinstance(value, dict):
            rows += [(f"# {key}.{name}", part) for name, part in value.items()]
        elif isinstance(value, list):
            rows += [(f"# {key}", part) for part in value]
        else:
            rows.append((f"# {key}", value))
    return _csv_text(rows)


def _csv_rows(rows: Sequence[Mapping[str, Any]], *, sampled: bool) -> str:
    names = (
        "record", "number", "merge_commit", "merged_at", "time_from", "commits", "authors", "agent_sessions",
        "session_links", "review_result", "review_source", "review_findings", "change_record",
        "change_record_sha256", "change_record_intact", "covers_merged_head", "approval_independent", "tickets",
        *(("sampled",) if sampled else ()),
    )
    table: list[Sequence[Any]] = [names]
    for row in rows:
        review, record = row["review"] or {}, row["change_record"] or {}
        table.append([
            row["record"], row["number"], row["merge_commit"], row["merged_at"], row["time_from"],
            "; ".join(row["commits"]), "; ".join(row["authors"]),
            "; ".join(item["session_id"] for item in row["agent_sessions"]),
            "; ".join(item["link"] for item in row["agent_sessions"]),
            review.get("result"), review.get("source"),
            "; ".join(f"{name}={status}" for name, status in review.get("findings", {}).items()),
            record.get("path"), record.get("sha256"), record.get("intact"), record.get("covers_merged_head"),
            row["approval_independent"], "; ".join(row["tickets"]),
            *((row["sampled"],) if sampled else ()),
        ])
    return _csv_text(table)
