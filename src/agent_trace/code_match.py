"""Compare the code a check ran on with the code under review.

``setup --code-state`` stores the state of the working tree before and after
each shell call that runs a check (see code_state.py). This module compares
the state around the last run of each check with the pull request's head
commit, and adds the answer to the validation finding:

- ``exact``: the tested files are the files under review.
- ``surroundings_changed``: the pull request's files are, other files differ.
- ``changed``: a file the pull request changes is not the one that was
  tested. A ``present`` finding becomes ``partial``.
- ``unknown``: there is no state, or it cannot be compared.

A review note carries the answer, not the state. When the note is from an
earlier commit, git says whether a pull request file changed since.

Traces and notes are untrusted input, so every value is checked before use.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from .ci_crosscheck import _CIReadError, head_sha
from .code_state import REASONS
from .event_data import CODE_STATE_KEY
from .models import TraceEvent
from .pr_comment import _display_path, merge_group_range
from .review_note import CODE_RESULTS, MAX_PATHS, _object_types, _run_git, resolve_commit
from .reviewability import Finding, ReviewReport, _call_outcomes, _changed_files_spec, _plural
from .sensitive_paths import is_sensitive_path

EXACT, SURROUNDINGS, CHANGED, UNKNOWN = CODE_RESULTS

_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_MODE = re.compile(r"[0-7]{6}")
_PATH_PREVIEW = 5
_DEFAULT_TRACE_DIR = ".agent-traces"
_MAX_FETCHES = 3
_MAX_BLOB_CHECKS = 50

_REASON_TEXT = {
    "timeout": "the capture timed out",
    "git_error": "git failed during the capture",
    "not_a_repository": "the check did not run in a git repository",
    "unsupported": "the capture does not support this case",
    "too_many_files": "too many files had changed",
    "not_recorded": "no code state was recorded",
    "no_result_state": "no code state was recorded after the check",
    "changed_during_run": "a pull request file changed while the check ran",
    "sensitive": "a sensitive file changed",
    "commit_missing": "a commit it was based on is not in this clone",
    "no_pr_files": "the pull request's files are not known; pass --commits",
    "no_head": "the head commit cannot be read",
    "merge_queue": "the merge queue's commit combines the pull request with other changes",
}


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------

def _git(args: Sequence[str], cwd: str) -> str | None:
    """Return the output of a git command that reads objects, or None when it fails.

    A replacement object (``git replace``) exists only in this clone, so CI and
    reviewers would not see what it shows.
    """
    result = _run_git(["--no-replace-objects", *args], cwd=cwd)
    if result is None or result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", "surrogateescape")


def _diff(left: str, right: str, cwd: str) -> dict[str, tuple[Any, Any]] | None:
    """Return ``{path: (entry in left, entry in right)}`` for the files that differ.

    An entry is the file's mode and blob ID, or None when it does not exist.
    """
    output = _git(
        ["diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-abbrev", "--ignore-submodules=none",
         left, right, "--"], cwd,
    )
    if output is None:
        return None
    fields = output.split("\0")
    found = {}
    for header, path in zip(fields[::2], fields[1::2]):
        old_mode, new_mode, old_blob, new_blob, status = header.lstrip(":").split(" ")
        found[path] = (
            None if status == "A" else (old_mode, old_blob),
            None if status == "D" else (new_mode, new_blob),
        )
    return found


def _commit(sha: str, target: _Target) -> str:
    """Return *sha* when the clone has that commit, fetching it in a CI job, else "".

    An offline target, as in a dry run, fetches nothing and records *sha* in
    ``not_fetched``.
    """
    found = resolve_commit(sha, cwd=target.cwd)
    # Only in CI: this fetch marks the clone as shallow.
    if (
        found or os.environ.get("CI", "").lower() not in ("true", "1")
        or sha in target.fetched or len(target.fetched) >= _MAX_FETCHES
    ):
        return found
    if target.offline:
        target.not_fetched.add(sha)
        return found
    target.fetched.add(sha)
    _run_git(
        ["fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--depth=1", "origin", sha],
        cwd=target.cwd, read_only=False,
    )
    return resolve_commit(sha, cwd=target.cwd)


def _pr_files(
    rev_range: str, head: str, cwd: str,
) -> tuple[dict[str, tuple[Any, Any]] | None, frozenset[str]]:
    """Return what the pull request changes, deleted files included.

    The first item is :func:`_diff` for its files. The second adds the files
    that one of its commits changed and a later one put back.
    """
    base = _changed_files_spec(rev_range, cwd).partition("...")[0]
    if not base and not rev_range:
        # Outside a pull request job, compare with the default branch.
        base = "refs/remotes/origin/HEAD"
    base = resolve_commit(base, cwd=cwd)
    base = (_git(["merge-base", base, head], cwd) or "").strip() if base else ""
    if not base:
        return None, frozenset()
    files = _diff(base, head, cwd)
    touched = _git(
        ["log", "--no-merges", "--no-renames", "--name-only", "--format=", "-z", f"{base}..{head}", "--"], cwd,
    )
    if files is None or touched is None:
        return None, frozenset()
    names = {name.lstrip("\n") for name in touched.split("\0")}
    paths = frozenset((names | set(files)) - {""})
    return (files, paths) if paths else (None, paths)


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Target:
    """The code under review."""

    cwd: str
    commit: str
    tree: str
    files: dict[str, tuple[Any, Any]] | None  # None when they are not known
    paths: frozenset[str]
    trace_dirs: tuple[str, ...]
    # A merge queue's squashed commit, which can hold files nobody has tested.
    combined: bool = False
    fetched: set[str] = field(default_factory=set)
    # A dry run fetches nothing: the commits it would have fetched.
    offline: bool = False
    not_fetched: set[str] = field(default_factory=set)

    def is_trace(self, path: str) -> bool:
        return any(path == name or path.startswith(name + "/") for name in self.trace_dirs)


@dataclass(frozen=True)
class _Match:
    result: str
    reason: str = ""
    changed: frozenset[str] = frozenset()
    others: frozenset[str] = frozenset()
    # The other files that the capture lists. A commit made after the check may not have them.
    listed: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Side:
    """How one recorded state differs from the code under review.

    ``differs`` maps a path to True, False, or None when that is not known.
    ``rest`` is the answer for every other path. ``listed`` holds the files
    that differed from the commit the check started from.
    """

    differs: Mapping[str, bool | None] = field(default_factory=dict)
    rest: bool | None = False
    reason: str = ""
    listed: frozenset[str] = frozenset()

    def of(self, path: str) -> bool | None:
        return self.differs.get(path, self.rest)


def _state(event: TraceEvent | None) -> tuple[dict[str, Any] | None, str]:
    """Return the event's checked code state, or None and the reason."""
    state = event.data.get(CODE_STATE_KEY) if event is not None else None
    if not isinstance(state, dict):
        return None, "not_recorded"
    reason = state.get("unavailable")
    if reason is not None:
        return None, reason if reason in REASONS else "not_recorded"
    if not all(isinstance(state.get(key), str) and _OBJECT_ID.fullmatch(state[key]) for key in ("base", "tree")):
        return None, "not_recorded"
    files = state.get("files", [])
    if not isinstance(files, list) or not all(
        isinstance(item, dict) and isinstance(item.get("path"), str) for item in files
    ):
        return None, "not_recorded"
    return state, ""


def _entry(item: Mapping[str, Any]) -> Any:
    """Return the recorded entry of a file, or False when it was not recorded."""
    if item.get("deleted") is True:
        return None
    mode, blob = item.get("mode"), item.get("blob")
    if not (isinstance(mode, str) and _MODE.fullmatch(mode) and isinstance(blob, str) and _OBJECT_ID.fullmatch(blob)):
        return False
    return mode, blob


def _side(state: Mapping[str, Any], target: _Target) -> _Side:
    if state["tree"] == target.tree:
        return _Side()
    recorded = {item["path"]: _entry(item) for item in state.get("files", [])}
    base = _commit(state["base"], target)
    diff = _diff(base, target.commit, target.cwd) if base else None
    differs: dict[str, bool | None] = {}
    if diff is None:
        # A squashed or unpushed commit, or another repository. Only the
        # recorded files can be compared, and only when this clone has one of
        # them, since a path alone could be another repository's.
        blobs = [entry[1] for entry in recorded.values() if entry]
        if _object_types(blobs[:_MAX_BLOB_CHECKS], cwd=target.cwd):
            for path, (_, reviewed) in (target.files or {}).items():
                if recorded.get(path, False) is not False:
                    differs[path] = recorded[path] != reviewed
        return _Side(differs, None, "commit_missing")
    for path, (_, reviewed) in diff.items():
        if path not in recorded:
            differs[path] = True
        elif recorded[path] is False:
            differs[path] = None  # a deleted sensitive file is recorded like a changed one
        else:
            differs[path] = recorded[path] != reviewed
    # The rest of the recorded files differ from base, and the head does not.
    differs.update((path, True) for path in recorded if path not in diff)
    if any("[REDACTED" in path for path in recorded):
        # A path was redacted, so any file missing from the list may be that one.
        return _Side({path: differs[path] for path in recorded}, None, "sensitive")
    return _Side(differs, False, "sensitive", frozenset(recorded))


def _compare(call: TraceEvent, result: TraceEvent | None, target: _Target) -> _Match:
    before, reason = _state(call)
    if before is None:
        return _Match(UNKNOWN, reason)
    after, reason = _state(result)
    if after is None:
        return _Match(UNKNOWN, "no_result_state" if reason == "not_recorded" else reason)
    first = _side(before, target)
    last = first if after["tree"] == before["tree"] else _side(after, target)

    changed: set[str] = set()
    others: set[str] = set()
    reason = ""
    differs = False
    for path in {*target.paths, *first.differs, *last.differs}:
        if target.is_trace(path):
            continue
        sides = first.of(path), last.of(path)
        differs = differs or sides != (False, False)
        if None in sides:
            reason = reason or (first.reason if sides[0] is None else last.reason)
        elif path not in target.paths:
            # One that only the check itself changed, such as a coverage file, does not count.
            if sides[0]:
                others.add(path)
        elif sides == (True, True):
            changed.add(path)
        elif True in sides:
            # The code under review was there before or after the run, not both.
            reason = reason or "changed_during_run"
    if changed and target.combined:
        return _Match(UNKNOWN, "merge_queue")
    if changed:
        return _Match(CHANGED, changed=frozenset(changed))
    if None in (first.rest, last.rest):
        reason = reason or "commit_missing"
    elif target.files is None and differs:
        reason = "no_pr_files"
    if reason:
        return _Match(UNKNOWN, reason)
    if others:
        return _Match(SURROUNDINGS, others=frozenset(others), listed=first.listed & others)
    return _Match(EXACT)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def with_code_state(
    report: ReviewReport,
    *,
    rev_range: str = "",
    trace_dir: str | Path = _DEFAULT_TRACE_DIR,
    published: bool = False,
    cwd: str | Path = ".",
    offline: bool = False,
    prog: str = "review",
) -> ReviewReport:
    """Return *report* with the tested code compared in its validation finding.

    The code under review is the pull request's head commit, or ``HEAD`` for
    a note that is about to be *published* there. The report comes back
    unchanged when no check has a recorded code state. With *offline*, as in
    a dry run, no commit is fetched, and a line on stderr says so when one
    would have been.
    """
    finding = next(item for item in report.findings if item.name == "validation")
    cwd = str(cwd)
    made: list[_Target] = []

    def target(published: bool) -> _Target | None:
        found = _target(rev_range, trace_dir, published, cwd, offline=offline)
        if found is not None:
            made.append(found)
        return found

    note = report.note.note if report.note is not None and report.note.state == "used" else None
    if note is not None:
        if note["code_state"] is None:
            return report
        compared = _from_note(finding, note, lambda: target(False))
    else:
        runs = _last_runs(report, finding)
        if not any(CODE_STATE_KEY in call.data for _, call, _ in runs):
            return report
        compared = _from_runs(finding, runs, target(published))
    if any(item.not_fetched for item in made):
        sys.stderr.write(
            f"{prog}: commits not in this clone are not fetched in a dry run, "
            "so a check based on one is compared as unknown\n"
        )
    return replace(report, findings=tuple(compared if item is finding else item for item in report.findings))


def _target(
    rev_range: str, trace_dir: str | Path, published: bool, cwd: str, *, offline: bool = False,
) -> _Target | None:
    try:
        commit = resolve_commit("HEAD" if published else head_sha(rev_range, cwd), cwd=cwd)
    except _CIReadError:
        return None
    combined = bool(commit) and commit == merge_group_range().rpartition("...")[2]
    if combined:
        # The queue tests a temporary commit. When it is a merge, its second
        # parent is the pull request's head.
        merged = (_git(["rev-parse", "--verify", "--quiet", f"{commit}^2"], cwd) or "").strip()
        commit, combined = merged or commit, not merged
    tree = _git(["rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}"], cwd) if commit else None
    root = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    if tree is None or root is None:
        return None
    trace_dirs = {_DEFAULT_TRACE_DIR}
    try:
        relative = os.path.relpath(
            os.path.realpath(os.path.join(cwd, trace_dir)),
            os.path.realpath(os.fsdecode(root.stdout.rstrip(b"\r\n")) or cwd),
        ).replace(os.sep, "/")
        if relative != "." and relative.split("/")[0] != "..":
            trace_dirs.add(relative)
    except ValueError:  # another Windows drive
        pass
    files, paths = _pr_files(rev_range, commit, cwd)
    return _Target(
        cwd, commit, tree.strip(), files, paths,
        tuple(sorted(trace_dirs)), combined, offline=offline,
    )


def _last_runs(report: ReviewReport, finding: Finding) -> list[tuple[str, TraceEvent, TraceEvent | None]]:
    """Return the label, call and result of the last run of each check."""
    results: dict[str, dict[int, int]] = {}
    runs = []
    for label, (session_id, index) in sorted(finding.check_calls.items()):
        events = report.assessed[session_id][1]
        if session_id not in results:
            results[session_id] = _call_outcomes(events)[1]
        done = results[session_id].get(index)
        runs.append((label, events[index], None if done is None else events[done]))
    return runs


def _from_runs(
    finding: Finding, runs: Sequence[tuple[str, TraceEvent, TraceEvent | None]], target: _Target | None,
) -> Finding:
    matches = [
        (label, _Match(UNKNOWN, "no_head") if target is None else _compare(call, result, target))
        for label, call, result in runs
    ]
    # The first of these that any run has.
    overall = next(name for name in (CHANGED, UNKNOWN, SURROUNDINGS, EXACT)
                   if any(match.result == name for _, match in matches))
    named = [(label, match) for label, match in matches if match.result == overall]
    labels = ", ".join(label for label, _ in named)
    runs_named = f"the last run of {labels}" if len(named) == 1 else f"the last runs of {labels}"
    facts: dict[str, Any] = {
        "result": overall,
        "commit": target.commit if target is not None else None,
        "runs": [
            {"label": label, "result": match.result, **({"reason": match.reason} if match.reason else {})}
            for label, match in matches
        ],
    }
    if overall == CHANGED:
        paths = frozenset().union(*(match.changed for _, match in named))
        facts.update(_path_facts(paths))
        noun = "is not the version" if len(paths) == 1 else "are not the versions"
        text = f"{_named(facts)} in {_short(target)} {noun} {runs_named} tested."
    elif overall == UNKNOWN:
        reasons = dict.fromkeys(_REASON_TEXT[match.reason] for _, match in named)
        text = f"Which code {runs_named} tested is unknown: {'; '.join(reasons)}."
    elif overall == SURROUNDINGS:
        absent = _not_in_commit(frozenset().union(*(match.listed for _, match in named)), target)
        missing = max(len(match.others & absent) for _, match in named)
        others = max(len(match.others - absent) for _, match in named)
        facts["other_files"] = others
        notes = []
        if missing:
            facts["not_in_commit"] = missing
            notes.append(f"{_plural(missing, 'tested file')} {'is' if missing == 1 else 'are'} not in the commit")
        if others:
            notes.append(f"{_plural(others, 'other file')} {'differs' if others == 1 else 'differ'}")
        text = (
            f"{runs_named[0].upper()}{runs_named[1:]} tested the pull request's files as they are in {_short(target)}; "
            f"{' and '.join(notes)}."
        )
    else:
        text = f"{runs_named[0].upper()}{runs_named[1:]} tested the code in {_short(target)}."
    return _graded(finding, facts, text)


def _not_in_commit(paths: frozenset[str], target: _Target | None) -> frozenset[str]:
    """Return the *paths* that the commit under review does not have."""
    if not paths or target is None:
        return frozenset()
    names = _git(["ls-tree", "-r", "-z", "--name-only", "--full-tree", target.commit], target.cwd)
    return frozenset() if names is None else paths - set(names.split("\0"))


def _from_note(finding: Finding, note: Mapping[str, Any], read_target: Any) -> Finding:
    """Bring the note's answer up to date with the commit under review.

    The note's own finding already says what its answer was, so only a newer
    commit adds to it.
    """
    state = note["code_state"]
    facts: dict[str, Any] = {
        "result": state["result"], "commit": note["head"], "reported_by": "author",
        **({"changed": state["changed"], "changed_count": state["changed_count"]}
           if state["result"] == CHANGED else {}),
        **({"not_in_commit": state["not_in_commit"]}
           if state["result"] == SURROUNDINGS and state["not_in_commit"] else {}),
    }
    if state["result"] in (CHANGED, UNKNOWN):
        return _graded(finding, facts, "")
    target = read_target()
    if target is not None and target.commit == note["head"]:
        return _graded(finding, facts, "")
    short = note["head"][:7]
    noted = _commit(note["head"], target) if target is not None else ""
    diff = _diff(noted, target.commit, target.cwd) if noted and target is not None else None
    reason = ""
    if target is None:
        reason = "no_head"
    elif diff is None:
        reason = "commit_missing"
    elif target.files is None:
        reason = "no_pr_files"
    if target is None or diff is None or target.files is None:
        facts.pop("not_in_commit", None)
        facts.update(result=UNKNOWN, reason=reason)
        where = f" in {_short(target)}" if target is not None else ""
        return _graded(finding, facts, (
            f"The note describes {short}. Whether the code{where} is the same is unknown: {_REASON_TEXT[reason]}."
        ))
    facts["commit"] = target.commit
    newer = {path for path in diff if not target.is_trace(path)}
    paths = newer & target.paths
    if paths:
        facts.pop("not_in_commit", None)
    if paths and target.combined:
        facts.update(result=UNKNOWN, reason="merge_queue")
        return _graded(finding, facts, (
            f"Whether the code in {_short(target)} is the code in {short} is unknown: {_REASON_TEXT['merge_queue']}."
        ))
    if paths:
        facts.update(result=CHANGED, **_path_facts(paths))
        return _graded(finding, facts, (
            f"{_named(facts)} in {_short(target)} changed after {short}, the commit the note describes."
        ))
    if newer:
        facts["result"] = SURROUNDINGS
    return _graded(finding, facts, f"The pull request's files are the same in {short} and {_short(target)}.")


def _path_facts(paths: Any) -> dict[str, Any]:
    """Return the changed paths to report. Sensitive ones are counted, not named."""
    named = [_display_path(path) for path in sorted(paths) if not is_sensitive_path(path)]
    return {"changed": named[:MAX_PATHS], "changed_count": len(paths)}


def _named(facts: Mapping[str, Any]) -> str:
    shown = facts["changed"][:_PATH_PREVIEW]
    more = facts["changed_count"] - len(shown)
    if not shown:
        return _plural(more, "sensitive file")
    return ", ".join(shown) + (f" +{more} more" if more else "")


def _short(target: _Target | None) -> str:
    return target.commit[:7] if target is not None else "the head commit"


def _graded(finding: Finding, code_state: dict[str, Any], text: str) -> Finding:
    status, confidence = finding.status, finding.confidence
    if code_state["result"] == CHANGED and status == "present":
        status = "partial"
        confidence = "medium" if confidence == "high" else confidence
    return replace(
        finding, status=status, confidence=confidence,
        source=finding.source + ("; recorded code state compared with git" if text else ""),
        detail=f"{finding.detail} {text}".rstrip(),
        facts={**finding.facts, "code_state": code_state},
    )


__all__ = ["with_code_state"]
