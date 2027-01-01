"""Check the session's test claims and runs against each other and against CI.

An agent often ends a session with "all tests pass". :func:`claim_phrase`
finds that kind of sentence in assistant text, offline and always. The
validation finding then compares the latest claim with the test runs the
session recorded. With ``review --ci-checks``, :func:`read_ci` also reads the
GitHub check runs and commit statuses on the pull request's head commit.

Only the matched phrase of a claim is kept, never the sentence around it.
Check and status names are text from the GitHub API: render them through
:func:`agent_trace.inert.inert`.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from .check_selection import uncovered_failures
from .fileutil import write_atomic
from .inert import inert
from .pr_comment import (
    DEFAULT_GITHUB_API_URL,
    PRCommentError,
    _SHA_RE,
    _git,
    _platform_token,
    _repo_from_remote,
    _request_json,
    _valid_project,
    _validate_api_url,
    merge_group_range,
    pull_request_head_sha,
    pull_request_merged_at,
)

OUTCOMES = (
    "ci_contradicts",
    "claimed_after_failure",
    "claimed_not_run",
    "failed_then_opened",
    "ci_confirms",
)
CI_STATES = ("passed", "failed", "pending", "none", "unreadable")

_MAX_PHRASE = 80
_MAX_SENTENCE = 500
_MAX_NAME = 100
_MAX_NAMES = 10
_MAX_REASON = 200
_MAX_CACHE_NOTE = 10 * (_MAX_NAME + _MAX_REASON) + 32
_MAX_CHECK_PAGES = 10
_PER_PAGE = 100
_NAMED_IN_DETAIL = 3
# Set by the Action's check step, so its review runs and the pull request
# comment read CI once and agree. Not a user setting.
CACHE_ENV = "AGENT_STRACE_CI_CHECKS_CACHE"
_MAX_CACHE_BYTES = 1 << 20
# The reason an offline read, as in pr-comment --dry-run, gives for CI it did not read.
NOT_READ_OFFLINE = "a dry run sends no request"

_RUNNERS = r"(?:pytest|jest|vitest|mocha|rspec|go\s+test|cargo\s+test|npm\s+test|unittest)"
# "The test passes an empty list to parse()" says what a test does, not that
# it passed: a pass verb followed by an object is no claim. The object is a
# determiner, a quoted value, or up to three short words before "to", "into"
# or "through", such as "invalid input to the parser" or "[] to parse()". The
# first word is not one that starts a clause instead: "pass thanks to the
# fix", "passed after I switched to 3.12". Fixed counts and lengths keep the
# lookahead linear.
_OBJECT_WORD = r"[\w\[\]{}.()-]{1,40}"
_CLAUSE_WORD = (
    r"(?:due|thanks|according|prior|up|next|close|and|but|so|or|now|again|already|still"
    r"|locally|successfully|cleanly|fine|here|there|too|on|in|at|with|after|when|since"
    r"|while|under|for|from|across|as|against)\b"
)
_NO_OBJECT = (
    r"(?!\s+(?:a|an|the|this|that|these|those|its|their|it|them|each|every|any|both)\b"
    r"|\s+[`'\"]"
    r"|\s+(?!" + _CLAUSE_WORD + r")" + _OBJECT_WORD + r"(?:\s+" + _OBJECT_WORD + r"){0,2}"
    r"\s+(?:to|into|through)\b)"
)
_PASS_VERB = (
    r"(?:now\s+|still\s+|all\s+)?"
    r"(?:pass(?:es|ed|ing)?\b" + _NO_OBJECT
    + r"|(?:are|is|were)\s+(?:now\s+|all\s+|still\s+)?(?:passing|green)\b)"
)
# One qualifier such as "unit" or "end-to-end". It starts a word and is
# bounded, so a long hyphenated word cannot make the search quadratic.
_WORD = r"(?:(?<![\w-])[a-z][a-z0-9-]{0,30}\s+)?"
_CLAIM_RE = re.compile(
    r"\ball\s+(?:of\s+)?(?:the\s+)?(?:[1-9]\d{0,5}\s+)?" + _WORD + r"tests?\s+" + _PASS_VERB
    + r"|\b(?:the\s+)?" + _WORD + r"test\s+suite\s+" + _PASS_VERB
    + r"|\b(?:the\s+)?" + _WORD + r"tests?\s+" + _PASS_VERB
    + r"|\b" + _RUNNERS + r"\s+" + _PASS_VERB
    # A runner summary such as pytest's "42 passed". "0 passed" is no claim.
    + r"|(?<![\d/.,])\b[1-9]\d{0,5}\s+(?:(?:unit|integration|e2e)\s+)?(?:tests?\s+)?passed\b",
    re.IGNORECASE,
)
# A sentence with any of these does not claim that tests passed: it is
# negated, reports a failure, counts only some tests, or hedges about a future
# or wished-for result.
_HEDGE_RE = re.compile(
    r"\b(?:not|no|none|neither|never|unable|cannot|without|should|would|will|may|might|could"
    r"|if|once|until|unless|before|needs?|ensures?|verify|try|trying"
    r"|only|some|most|few|half|several|partially)\b"
    r"|n['\u2019]t\b|['\u2019]ll\b|fail|errors?\b|\bexpect|\bmake\s+sure\b",
    re.IGNORECASE,
)
# "3/42 tests passed" or "3 of 42 passed" says some did not.
_PARTIAL_RE = re.compile(r"\b(\d+)\s*(?:/|of|out\s+of)\s*(?!\1\b)\d+\b", re.IGNORECASE)
_BULLET_RE = re.compile(r"^\s*(?:[-*+\u2022]|\d{1,3}[.)])\s+")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")


def _sentences(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        line = _BULLET_RE.sub("", line)
        out.extend(part for part in _SENTENCE_END_RE.split(line) if part.strip())
    return out


def _is_question(sentence: str) -> bool:
    return sentence.rstrip().rstrip("*_`\"')]").endswith("?")


def claim_phrase(text: object) -> str:
    """Return the last phrase in *text* that says tests passed, or "".

    A sentence that is a question, or that negates, hedges, reports a
    failure or counts only some tests as passed, is never a claim, nor is
    one longer than 500 characters. Only the matched phrase is returned, with
    its whitespace collapsed and at most 80 characters.
    """
    if not isinstance(text, str) or not text:
        return ""
    phrase = ""
    for sentence in _sentences(text):
        if len(sentence) > _MAX_SENTENCE:
            continue
        if _is_question(sentence) or _HEDGE_RE.search(sentence) or _PARTIAL_RE.search(sentence):
            continue
        match = _CLAIM_RE.search(sentence)
        if match:
            phrase = " ".join(match.group(0).split())[:_MAX_PHRASE]
    return phrase


@dataclass(frozen=True)
class Claim:
    """The latest test claim in the linked sessions."""

    phrase: str
    session_id: str
    key: tuple[float, int, int]

    def to_dict(self) -> dict[str, str]:
        return {"phrase": self.phrase, "session_id": self.session_id}


# ---------------------------------------------------------------------------
# CI
# ---------------------------------------------------------------------------

class _CIReadError(Exception):
    pass


@dataclass(frozen=True)
class CIResult:
    """The CI state of one commit, read from GitHub."""

    state: str
    sha: str = ""
    repo: str = ""
    ok: int = 0
    failed_count: int = 0
    pending_count: int = 0
    ignored: int = 0
    failed: tuple[str, ...] = field(default_factory=tuple)
    pending: tuple[str, ...] = field(default_factory=tuple)
    truncated: bool = False
    reason: str = ""
    status_notes: tuple[str, ...] = ()
    status_history_incomplete: bool = False
    status_notes_omitted: int = 0
    post_merge: tuple[str, ...] = field(default_factory=tuple)
    post_merge_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "sha": self.sha,
            "repo": self.repo,
            "counts": {
                "ok": self.ok,
                "failed": self.failed_count,
                "pending": self.pending_count,
                "ignored": self.ignored,
            },
            "failed": list(self.failed[:_MAX_NAMES]),
            "pending": list(self.pending[:_MAX_NAMES]),
            "truncated": self.truncated,
            "reason": self.reason,
            **({"status_notes": list(self.status_notes)} if self.status_notes else {}),
            **({"status_history_incomplete": True} if self.status_history_incomplete else {}),
            **({"status_notes_omitted": self.status_notes_omitted} if self.status_notes_omitted else {}),
            **({"post_merge": list(self.post_merge[:_MAX_NAMES])} if self.post_merge else {}),
            **({"post_merge_count": self.post_merge_count} if self.post_merge_count else {}),
        }

    @property
    def read(self) -> bool:
        return self.state != "unreadable"

    def names(self, which: tuple[str, ...]) -> str:
        shown = [inert(name) for name in which[:_NAMED_IN_DETAIL]]
        more = len(which) - len(shown)
        return ", ".join(shown) + (f", +{more} more" if more > 0 else "")

    def post_merge_sentence(self) -> str:
        """One sentence naming checks or statuses that completed after PR merge, or ""."""
        if not self.post_merge:
            return ""
        return f"Completed after merge: {self.names(self.post_merge)}."

    def sentence(self) -> str:
        """One sentence on the CI state, for the validation detail."""
        on = f"CI on {self.sha[:7]}"
        if self.state == "failed":
            base = f"{on} failed: {self.names(self.failed)}."
        elif self.state == "pending":
            running = f": {self.names(self.pending)}" if self.pending else ""
            base = f"{on} is still running{running}."
        elif self.state == "passed":
            base = f"{on} passed."
        elif self.state == "none":
            base = f"No CI check runs or statuses found on {self.sha[:7]}."
        else:
            return f"CI could not be read: {self.reason}."
        after = self.post_merge_sentence()
        return f"{base} {after}" if after else base


_OK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _name(value: object) -> str:
    return (_str(value) or "unnamed")[:_MAX_NAME]


def _parse_timestamp(value: object) -> datetime | None:
    """Parse an RFC3339 / ISO-8601 timestamp with timezone into UTC, or None."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def classify_ci(
    sha: str,
    repo: str,
    check_runs: Sequence[object],
    statuses: Sequence[object],
    *,
    run_id: str = "",
    truncated: bool = False,
    merged_at: str = "",
) -> CIResult:
    """Classify check runs and commit statuses into one CI state.

    A check run that has not completed is pending. The one exception is the
    review job's own check run: when exactly one check run of the workflow
    run *run_id* is in progress, it is the review job and is ignored. Any
    other unfinished check run of that run, queued or running, is pending,
    since a test job running beside the review has not passed yet. A
    completed check run passes on success, neutral or skipped, and fails on
    any other conclusion. A commit status passes on success, is pending on
    pending, and fails otherwise.

    When *merged_at* is a valid ISO-8601 timestamp, completed check runs and
    non-pending commit statuses that finished after *merged_at* are recorded
    in ``post_merge`` while remaining part of the aggregate counts and state.
    """
    own = f"/actions/runs/{run_id}/" if run_id else ""
    merge_ts = _parse_timestamp(merged_at)
    ok = 0
    failed: list[str] = []
    pending: list[str] = []
    own_running: list[str] = []
    post_merge: list[str] = []
    for run in check_runs:
        if not isinstance(run, dict):
            continue
        name = _name(run.get("name"))
        status = _str(run.get("status"))
        if status != "completed":
            urls = [_str(run.get(key)) for key in ("details_url", "html_url")]
            if own and status == "in_progress" and any(own in url for url in urls):
                own_running.append(name)
            else:
                pending.append(name)
        else:
            if _str(run.get("conclusion")) in _OK_CONCLUSIONS:
                ok += 1
            else:
                failed.append(name)
            if merge_ts is not None:
                done_ts = _parse_timestamp(run.get("completed_at"))
                if done_ts is not None and done_ts > merge_ts:
                    post_merge.append(name)
    ignored = 0
    if len(own_running) == 1:
        ignored = 1
    else:
        pending.extend(own_running)
    for status in statuses:
        if not isinstance(status, dict):
            continue
        name = _name(status.get("context"))
        state = _str(status.get("state"))
        if state == "success":
            ok += 1
        elif state == "pending":
            pending.append(name)
        else:
            failed.append(name)
        if merge_ts is not None and state != "pending":
            done_ts = _parse_timestamp(status.get("updated_at")) or _parse_timestamp(
                status.get("created_at")
            )
            if done_ts is not None and done_ts > merge_ts:
                post_merge.append(name)
    if failed:
        state = "failed"
    elif pending:
        state = "pending"
    elif ok:
        state = "passed"
    else:
        state = "none"
    # Count distinct names: the CI line's "+N more" is the names beyond those shown.
    after_merge = tuple(sorted(set(post_merge)))
    return CIResult(
        state, sha, repo, ok, len(failed), len(pending), ignored,
        tuple(sorted(set(failed))), tuple(sorted(set(pending))), truncated,
        post_merge=after_merge,
        post_merge_count=len(after_merge),
    )


def _remote_host(url: str) -> str:
    if "://" in url:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    match = re.match(r"^(?:[^@/]+@)?([^:/]+):", url)
    return match.group(1).lower() if match else ""


def _github_repo(cwd: str | Path, api_url: str) -> str:
    project = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not project:
        url = _git(cwd, "remote", "get-url", "origin")
        api_host = (urllib.parse.urlsplit(api_url).hostname or "").lower()
        hosts = {"github.com", api_host.removeprefix("api.")}
        if not url or _remote_host(url) not in hosts:
            raise _CIReadError("not a GitHub repository: set GITHUB_REPOSITORY")
        project = _repo_from_remote(url)
    # The name goes into the API path, so "." and ".." are refused too.
    if not _valid_project(project, "github") or {".", ".."} & set(project.split("/")):
        raise _CIReadError("the repository is not an owner/repo name")
    return project


def _range_end(rev_range: str) -> str:
    for separator in ("...", ".."):
        if separator in rev_range:
            return rev_range.split(separator, 1)[1] or "HEAD"
    return rev_range


def head_sha(rev_range: str = "", cwd: str | Path = ".") -> str:
    """Return the commit whose CI is read. Raises _CIReadError when unknown.

    In a pull request job that is the pull request's head commit, not the
    merge commit the job checks out. Otherwise it is the end of
    ``--commits``, the queued commit in a ``merge_group`` job, or ``HEAD``.
    """
    in_pull_request, sha = pull_request_head_sha(cwd)
    if in_pull_request:
        if not sha:
            raise _CIReadError("the pull request's head commit is unknown")
        return sha.lower()
    rev = _range_end(rev_range) if rev_range else _range_end(merge_group_range()) or "HEAD"
    if rev.startswith("-"):
        raise _CIReadError("the --commits range is not a revision range")
    # A replacement object that is a tag would give another commit.
    full = _git(cwd, "--no-replace-objects", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    if not _SHA_RE.match(full):
        raise _CIReadError("the head commit cannot be resolved")
    return full.lower()


def _fetch(
    api_url: str, repo: str, sha: str, token: str, opener: Callable[..., Any] | None,
) -> tuple[list[object], list[object], bool]:
    base = f"{api_url}/repos/{repo}/commits/{sha}"
    runs: list[object] = []
    truncated = True
    for page in range(1, _MAX_CHECK_PAGES + 1):
        data = _request_json(
            "GET", f"{base}/check-runs?per_page={_PER_PAGE}&filter=latest&page={page}",
            token, platform="github", opener=opener,
        )
        batch = data.get("check_runs") if isinstance(data, dict) else None
        if not isinstance(batch, list):
            raise _CIReadError("GitHub API returned no check runs list")
        runs.extend(batch)
        total = data.get("total_count")
        if len(batch) < _PER_PAGE or (isinstance(total, int) and len(runs) >= total):
            truncated = False
            break
    data = _request_json(
        "GET", f"{base}/status?per_page={_PER_PAGE}", token, platform="github", opener=opener,
    )
    statuses = data.get("statuses") if isinstance(data, dict) else None
    if not isinstance(statuses, list):
        raise _CIReadError("GitHub API returned no commit statuses list")
    total = data.get("total_count")
    if isinstance(total, int) and total > len(statuses):
        truncated = True
    return runs, statuses, truncated


def _fetch_status_history(
    api_url: str, repo: str, sha: str, token: str, opener: Callable[..., Any] | None,
) -> tuple[list[object], bool]:
    """Read bounded newest-first history without making it required for CI."""
    history: list[object] = []
    for page in range(1, _MAX_CHECK_PAGES + 1):
        try:
            batch = _request_json(
                "GET", f"{api_url}/repos/{repo}/commits/{sha}/statuses?per_page={_PER_PAGE}&page={page}",
                token, platform="github", opener=opener,
            )
        except (PRCommentError, RecursionError):
            return history, True
        if not isinstance(batch, list):
            return history, True
        history.extend(batch)
        if len(batch) < _PER_PAGE:
            return history, False
    return history, True


def _status_notes(latest: Sequence[object], history: Sequence[object]) -> tuple[tuple[str, ...], int]:
    current = {
        _str(status.get("context")): status
        for status in latest
        if isinstance(status, dict) and _str(status.get("context"))
    }
    successful = {name for name, status in current.items() if status.get("state") == "success"}
    found_latest: set[str] = set()
    reversals: dict[str, str] = {}
    for status in history:
        if not isinstance(status, dict):
            continue
        name = _str(status.get("context"))
        if name not in successful or name in reversals:
            continue
        state = _str(status.get("state"))
        if name not in found_latest:
            snapshot_id = current[name].get("id")
            # Anchor to the combined response: a newer update can arrive while
            # the history is being read, but must not change that snapshot.
            if state == "success" and (snapshot_id is None or snapshot_id == status.get("id")):
                found_latest.add(name)
        elif state in {"failure", "error"}:
            reversals[name] = state

    notes: list[str] = []
    omitted = 0
    for name in sorted(current, key=lambda name: (name not in reversals, name)):
        description = inert(_str(current[name].get("description"))[:_MAX_REASON])
        if name in reversals:
            transition = f"{reversals[name]} -> success"
            description = f"{transition}; {description}" if description else transition
        if description:
            if len(notes) < _MAX_NAMES:
                notes.append(f"{inert(_name(name))}: {description}")
            else:
                omitted += 1
    return tuple(notes), omitted


def _names(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        return None
    return tuple(_name(name) for name in value)


def _load_cache(path: str, repo: str, sha: str) -> CIResult | None:
    """The result cached at *path* for *repo* at *sha*, or None.

    A missing, oversized or malformed file, or one for another commit, is
    ignored.
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read(_MAX_CACHE_BYTES + 1)
        data = json.loads(raw.decode("utf-8")) if len(raw) <= _MAX_CACHE_BYTES else None
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    if data.get("repo") != repo or data.get("sha") != sha or data.get("state") not in CI_STATES:
        return None
    counts = [data.get(key) for key in ("ok", "failed_count", "pending_count", "ignored")]
    failed, pending = _names(data.get("failed")), _names(data.get("pending"))
    truncated, reason = data.get("truncated"), data.get("reason")
    notes = data.get("status_notes", [])
    history_incomplete = data.get("status_history_incomplete", False)
    notes_omitted = data.get("status_notes_omitted", 0)
    post_merge = _names(data.get("post_merge", []))
    post_merge_count = data.get("post_merge_count", 0)
    if (
        not all(type(count) is int and count >= 0 for count in counts)
        or failed is None or pending is None or post_merge is None
        or not isinstance(truncated, bool) or not isinstance(reason, str)
        or not isinstance(notes, list)
        or not all(isinstance(note, str) for note in notes)
        or not isinstance(history_incomplete, bool)
        or type(notes_omitted) is not int or notes_omitted < 0
        or type(post_merge_count) is not int or post_merge_count < 0
    ):
        return None
    return CIResult(
        data["state"], sha, repo, *counts, failed, pending, truncated,
        inert(reason)[:_MAX_REASON],
        tuple(inert(note[:_MAX_CACHE_NOTE]) for note in notes[:_MAX_NAMES]),
        history_incomplete, notes_omitted, post_merge, post_merge_count,
    )


def _store_cache(path: str, result: CIResult) -> None:
    try:
        write_atomic(path, json.dumps({"version": 1, **asdict(result)}, sort_keys=True))
    except (OSError, ValueError):
        pass


def read_ci(
    *,
    rev_range: str = "",
    cwd: str | Path = ".",
    opener: Callable[..., Any] | None = None,
    prog: str = "review",
    offline: bool = False,
) -> CIResult:
    """Read the GitHub check runs and commit statuses on the head commit.

    Uses ``GITHUB_REPOSITORY`` (else the ``origin`` remote on GitHub),
    ``GITHUB_API_URL`` and ``GITHUB_TOKEN`` or ``GH_TOKEN``. When CI cannot
    be read, one warning goes to stderr and the state is ``unreadable``.

    With ``AGENT_STRACE_CI_CHECKS_CACHE`` set to a file path, a result cached
    there for the same repository and head commit is returned without a
    request, and a new result, unreadable or not, is written there.

    With *offline*, as in a dry run, nothing is requested or written: where
    it would send a request, a line says CI was not read and the state is
    ``unreadable``. A cached result is still returned.
    """
    sha = repo = ""
    cache = os.environ.get(CACHE_ENV, "").strip()
    try:
        api_url = _validate_api_url(os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL)
        repo = _github_repo(cwd, api_url)
        sha = head_sha(rev_range, cwd)
        cached = _load_cache(cache, repo, sha) if cache else None
        if cached is not None:
            return cached
        token, _ = _platform_token("github")
        if not token:
            raise _CIReadError("set GITHUB_TOKEN or GH_TOKEN")
        if offline:
            sys.stderr.write(f"{prog}: CI checks not read in a dry run\n")
            return CIResult("unreadable", sha, repo, reason=NOT_READ_OFFLINE)
        try:
            runs, statuses, truncated = _fetch(api_url, repo, sha, token, opener)
            result = classify_ci(
                sha, repo, runs, statuses,
                run_id=os.environ.get("GITHUB_RUN_ID", "").strip(),
                truncated=truncated,
                merged_at=pull_request_merged_at(),
            )
            history: list[object] = []
            history_incomplete = False
            if any(isinstance(status, dict) and status.get("state") == "success" for status in statuses):
                history, history_incomplete = _fetch_status_history(api_url, repo, sha, token, opener)
            notes, omitted = _status_notes(statuses, history)
            result = replace(
                result,
                status_notes=notes,
                status_notes_omitted=omitted,
                status_history_incomplete=history_incomplete,
            )
        except (TypeError, ValueError, KeyError, RecursionError) as exc:
            raise _CIReadError("GitHub API returned an unexpected response") from exc
    except (_CIReadError, PRCommentError) as exc:
        reason = inert(exc)[:_MAX_REASON]
        sys.stderr.write(f"{prog}: --ci-checks cannot read CI: {reason}\n")
        result = CIResult("unreadable", sha, repo, reason=reason)
    if cache and repo and sha:
        _store_cache(cache, result)
    return result


# ---------------------------------------------------------------------------
# Outcome
# ---------------------------------------------------------------------------

def _code(run: dict[str, Any]) -> str:
    return "" if run.get("exit_code") is None else f", exit {run['exit_code']}"


def _exact(run: dict[str, Any]) -> str:
    return "high" if run.get("exit_code") is not None else "medium"


def _session_outcome(
    tests: list[dict[str, Any]],
    final: list[dict[str, Any]],
    claim: Claim | None,
    tool_calls: int,
    described_test: bool = False,
) -> tuple[str, str, str] | None:
    if claim is not None:
        for label in sorted({run["label"] for run in tests}):
            runs = [run for run in tests if run["label"] == label]
            before = [run for run in runs if run["key"] < claim.key]
            if not before or before[-1]["outcome"] != "failed":
                continue
            last = before[-1]
            if any(run["outcome"] == "passed" for run in runs if run["key"] > last["key"]):
                continue
            return (
                "claimed_after_failure", _exact(last),
                f'The agent said "{claim.phrase}" after {label} failed{_code(last)}, '
                f"and no later {label} run passed.",
            )
        if not tests and tool_calls and described_test:
            # The agent's description only makes the finding less sure. The
            # command or the description is never repeated here.
            return (
                "claimed_not_run", "low",
                f'The agent said "{claim.phrase}". It described a command as a test run, '
                "but agent-trace does not recognize it as one, so whether tests ran is unknown.",
            )
        if not tests and tool_calls:
            return (
                "claimed_not_run", "medium",
                f'The agent said "{claim.phrase}", but the session ran no test command.',
            )
    for run in final:
        if run["outcome"] == "failed" and (claim is None or claim.key < run["key"]):
            # The detail already names the failing last run.
            return "failed_then_opened", _exact(run), ""
    return None


def apply_crosscheck(
    finding: Any,
    runs: Sequence[dict[str, Any]],
    claim: Claim | None,
    *,
    tool_calls: int,
    ci: CIResult | None = None,
    reported_passed: bool = False,
    described_test: bool = False,
) -> Any:
    """Return the validation *finding* with the claim and CI cross-check.

    *runs* are the session's runs in finish order, as assess_validation
    builds them. *reported_passed* says the finding reports that every last
    run passed without holding the runs, as a review note's ``present``
    validation does. *described_test* says the agent described a shell
    command as a test run; when no recognized test ran, it lowers a
    ``claimed_not_run`` outcome to low confidence. Only a ``ci_contradicts``
    outcome changes the status: ``present`` becomes ``partial``. A failure that
    no later pass covered blocks ``ci_confirms``. With no
    claim, no session outcome and no CI read, the finding comes back
    unchanged.
    """
    tests = [run for run in runs if run["kind"] == "test"]
    latest: dict[str, dict[str, Any]] = {}
    for run in tests:
        latest[run["label"]] = run
    final = [latest[label] for label in sorted(latest)]
    from_runs = bool(final) and all(run["outcome"] == "passed" for run in final)
    noted = reported_passed and not final
    all_passed = from_runs or noted

    session = _session_outcome(tests, final, claim, tool_calls, described_test)
    outcome: tuple[str, str, str] | None = None
    if ci is not None and ci.state == "failed" and (claim is not None or all_passed):
        if claim is not None:
            against = f'the agent said "{claim.phrase}"'
        elif noted:
            against = "the review note reports that the session's last runs passed"
        else:
            against = "the session's last test runs passed"
        outcome = (
            "ci_contradicts", "high",
            f"CI on {ci.sha[:7]} failed ({ci.names(ci.failed)}), but {against}.",
        )
    elif session is not None:
        outcome = session
    elif ci is not None and ci.state == "passed" and all_passed and not uncovered_failures(runs):
        runs_named = "the last runs in the review note" if noted else "the session's last test runs"
        outcome = ("ci_confirms", "high", f"CI on {ci.sha[:7]} passed, matching {runs_named}.")
    if claim is None and outcome is None and ci is None:
        return finding

    sentences = [outcome[2]] if outcome and outcome[2] else []
    if ci is not None and (outcome is None or not outcome[0].startswith("ci_")):
        sentences.append(ci.sentence())
    elif ci is not None and ci.post_merge:
        sentences.append(ci.post_merge_sentence())
    facts = dict(finding.facts)
    crosscheck: dict[str, Any] = {
        "outcome": outcome[0] if outcome else None,
        "confidence": outcome[1] if outcome else None,
        "claim": claim.to_dict() if claim is not None else None,
    }
    if ci is not None:
        crosscheck["ci"] = ci.to_dict()
    if outcome is not None and outcome[:2] == ("claimed_not_run", "low"):
        crosscheck["described_test"] = True
    facts["crosscheck"] = crosscheck
    status = finding.status
    if outcome and outcome[0] == "ci_contradicts" and status == "present":
        status = "partial"
    source = finding.source
    if ci is not None and ci.read:
        source = source.replace(" (not CI)", "") + "; CI check runs and statuses on the head commit"
    detail = " ".join([finding.detail, *sentences]) if sentences else finding.detail
    return replace(finding, status=status, source=source, detail=detail, facts=facts)


def _ci_facts(facts: dict[str, Any]) -> dict[str, Any]:
    crosscheck = facts.get("crosscheck")
    ci = crosscheck.get("ci") if isinstance(crosscheck, dict) else None
    return ci if isinstance(ci, dict) else {}


def ci_history_is_incomplete(facts: dict[str, Any]) -> bool:
    return _ci_facts(facts).get("status_history_incomplete") is True


def ci_note_lines(facts: dict[str, Any]) -> list[str]:
    """Return the commit-status notes and an overflow marker when needed."""
    ci = _ci_facts(facts)
    notes = [inert(note) for note in (ci.get("status_notes") or [])]
    omitted = ci.get("status_notes_omitted", 0)
    if type(omitted) is int and omitted > 0:
        notes.append(f"+{omitted} more")
    return notes


def ci_line(facts: dict[str, Any]) -> str:
    """The text output line for the CI block in validation *facts*, or ""."""
    ci = _ci_facts(facts)
    if not ci:
        return ""
    if ci.get("state") == "unreadable":
        return f"CI: unreadable ({inert(ci.get('reason', ''))})"
    line = f"CI: {inert(ci.get('state', ''))} on {inert(str(ci.get('sha', ''))[:7])}"
    if ci_history_is_incomplete(facts):
        line += " (status history incomplete)"
    for key in ("failed", "pending"):
        names = ci.get(key) or []
        if names:
            line += f"; {key}: " + ", ".join(inert(name) for name in names)
    post_merge = ci.get("post_merge") or []
    if post_merge:
        rendered = ", ".join(inert(name) for name in post_merge)
        total = ci.get("post_merge_count", len(post_merge))
        extra = total - len(post_merge) if type(total) is int else 0
        if extra > 0:
            rendered += f", +{extra} more"
        line += f"; completed after merge: {rendered}"
    if ci.get("truncated"):
        line += " (more checks than were read)"
    return line


def crosscheck_line(facts: dict[str, Any]) -> str:
    """The text output line for the cross-check outcome, or ""."""
    crosscheck = facts.get("crosscheck")
    if not isinstance(crosscheck, dict) or not crosscheck.get("outcome"):
        return ""
    return f"Cross-check: {inert(crosscheck['outcome'])} ({inert(crosscheck.get('confidence'))})"


def reads_ci(facts: dict[str, Any]) -> bool:
    """True when validation *facts* hold CI that was read."""
    crosscheck = facts.get("crosscheck")
    ci = crosscheck.get("ci") if isinstance(crosscheck, dict) else None
    return isinstance(ci, dict) and ci.get("state") not in (None, "unreadable")


__all__ = [
    "CACHE_ENV",
    "CIResult",
    "CI_STATES",
    "Claim",
    "OUTCOMES",
    "apply_crosscheck",
    "ci_history_is_incomplete",
    "ci_line",
    "ci_note_lines",
    "claim_phrase",
    "classify_ci",
    "crosscheck_line",
    "head_sha",
    "read_ci",
    "reads_ci",
]
