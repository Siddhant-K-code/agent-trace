"""Post agent session summaries to GitHub PRs or GitLab merge requests.

The module deliberately uses only the Python standard library.  Rendering and
session analysis are pure/local operations; the small HTTP boundary accepts an
optional opener so callers and tests can prevent or inspect external writes.
"""

from __future__ import annotations

import argparse
import html
import http.client
import json
import os
import re
import string
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .correlation import correlate_tool_events
from .cost import cost_inputs_captured, estimate_cost
from .entire_checkpoint import EntireCheckpointError
from .event_data import (
    PATCH_TOOLS,
    NonObjectEventDataError,
    UnusableTimestampError,
    editor_access,
    patch_targets as _patch_targets,
    require_object_event_data,
    require_usable_timestamps,
)
from .explain import explain_session
from .failures import count_session_errors
from .file_writes import patch_refused as _patch_refused
from .http_post import no_redirect_opener, printable_ascii, redirect_hint, same_origin_opener
from .inert import inert
from .lint import lint_session
from .models import (
    EventType,
    SessionMeta,
    TraceEvent,
    usable_count,
    usable_number,
    usable_object,
    usable_time,
)
from .session_paths import normalise_path, session_cwd, shell_reads, shell_writes
from .store import TraceStore


COMMENT_MARKER = "<!-- agent-trace-pr-comment -->"
_NOT_CAPTURED = "not captured"
DEFAULT_GITHUB_API_URL = "https://api.github.com"
DEFAULT_GITLAB_API_URL = "https://gitlab.com/api/v4"
_HTTP_TIMEOUT = 15
_MAX_API_PAGES = 1000

_READ_TOOLS = {"read", "read_file", "file_read", "view"}
_WRITE_TOOLS = {
    "write", "write_file", "edit", "edit_file", "create", "create_file", "multiedit",
    "replace", "str_replace", "str_replace_based_edit_tool", "notebook_edit",
}
_SHELL_TOOLS = {"bash", "shell", "run", "exec", "exec_command", "shell_command", "mac_shell"}
_TEST_COMMAND_RE = re.compile(
    r"(?:^|(?:&&|;|\|\|)\s*)"
    r"(?:python\s+-m\s+(?:pytest|unittest)|pytest|tox|nox|go\s+test|"
    r"cargo\s+test|npm\s+(?:run\s+)?test|pnpm\s+(?:run\s+)?test|"
    r"yarn\s+(?:run\s+)?test)(?:\s|$)",
    re.IGNORECASE,
)


class PRCommentError(RuntimeError):
    """A safe, user-facing failure while resolving or posting a comment."""


@dataclass(frozen=True)
class ReviewTarget:
    """A GitHub pull request or GitLab merge request comment target."""

    platform: str
    project: str
    number: int
    api_url: str


@dataclass
class SessionSummary:
    """Reviewer-facing, non-sensitive metrics derived from one trace."""

    session_id: str
    duration_seconds: float
    # None when the trace records no model name or token usage.
    cost_usd: float | None
    tool_calls: int
    models: list[str]
    status: str
    files_read: list[str] = field(default_factory=list)
    files_modified: list[str] = field(default_factory=list)
    phases: list[str] = field(default_factory=list)
    test_runs: int = 0
    context_resets: int = 0
    lint_violations: int = 0
    lint_errors: int = 0
    lint_warnings: int = 0
    # Lint rules that raised, so the lint counts above are incomplete.
    lint_rules_not_run: list[str] = field(default_factory=list)
    redundant_reads: dict[str, int] = field(default_factory=dict)
    errors: int = 0

    @property
    def redundant_read_count(self) -> int:
        return sum(max(0, count - 1) for count in self.redundant_reads.values())


def _path_from_event(event: TraceEvent) -> str:
    args = event.data.get("arguments", {})
    if not isinstance(args, dict):
        args = {}
    return str(
        args.get("file_path")
        or args.get("path")
        or event.data.get("file_path")
        or event.data.get("path")
        or event.data.get("uri")
        or ""
    ).strip()


def _is_apply_patch(event: TraceEvent) -> bool:
    """True for a call to a PATCH_TOOLS tool, such as ``apply_patch`` or
    OpenCode's ``patch``."""
    return (
        event.event_type == EventType.TOOL_CALL
        and str(event.data.get("tool_name", "")).lower() in PATCH_TOOLS
    )


def _unapplied_patches(events: list[TraceEvent]) -> set[int]:
    """Indexes of patch calls (see :func:`_is_apply_patch`) whose one
    correlated result says the patch failed or was declined, so it changed
    no file."""
    if not any(map(_is_apply_patch, events)):
        return set()
    correlation = correlate_tool_events(events)
    return {
        call for result, call in correlation.outcome_calls.items()
        if _is_apply_patch(events[call]) and _patch_refused(events[result])
    }


def _file_activity(
    events: list[TraceEvent], cwd: str | None = None
) -> tuple[list[str], list[str], dict[str, int]]:
    """Return explicit file event ``(reads, writes, redundant reads)``.

    With ``cwd``, paths are made relative to it first, so ``/tmp/x/a.py``,
    ``/private/tmp/x/a.py`` and ``./a.py`` count as one file. A patch call,
    such as ``apply_patch`` or OpenCode's ``patch``, writes every file it
    names, unless its result says it failed or was declined. A text editor
    call reads or writes as :func:`~agent_trace.event_data.editor_access`
    says, so a ``view`` is a read.
    """
    read_counts: Counter[str] = Counter()
    modified: set[str] = set()
    unapplied = _unapplied_patches(events)

    for index, event in enumerate(events):
        if _is_apply_patch(event):
            if index in unapplied:
                continue
            for patched in _patch_targets(event):
                modified.add(normalise_path(patched, cwd) if cwd is not None else patched)
            continue
        path = _path_from_event(event)
        if path and cwd is not None:
            path = normalise_path(path, cwd)
        if not path:
            continue
        if event.event_type == EventType.FILE_READ:
            read_counts[path] += 1
        elif event.event_type == EventType.FILE_WRITE:
            modified.add(path)
        elif event.event_type == EventType.TOOL_CALL:
            tool = str(event.data.get("tool_name", "")).lower()
            access = editor_access(event) or (
                "read" if tool in _READ_TOOLS
                else "write" if tool in _WRITE_TOOLS or "write" in tool or "edit" in tool
                else ""
            )
            if access == "read":
                read_counts[path] += 1
            elif access == "write":
                modified.add(path)

    redundant = {
        path: count for path, count in sorted(read_counts.items()) if count > 1
    }
    return sorted(read_counts), sorted(modified), redundant


@dataclass(frozen=True)
class FileActivity:
    """Files one session read and wrote, relative to its working directory.

    ``read`` and ``written`` combine explicit file events with the files a
    shell command read or wrote (see :mod:`agent_trace.shell_split`).
    ``explicit_written`` holds the writes seen as file or edit events.
    ``redundant`` counts repeated explicit reads only.
    """

    read: list[str]
    written: list[str]
    explicit_written: frozenset[str]
    redundant: dict[str, int]


def session_file_activity(events: list[TraceEvent]) -> FileActivity:
    """Return the file activity the PR summary and the Scope finding share."""

    cwd = session_cwd(events)
    reads, writes, redundant = _file_activity(events, cwd)
    read = set(reads)
    written = set(writes)
    for event in events:
        if _is_apply_patch(event):
            continue
        read.update(shell_reads(event, cwd))
        written.update(shell_writes(event, cwd))
    read.discard("")
    written.discard("")
    return FileActivity(
        read=sorted(read),
        written=sorted(written),
        explicit_written=frozenset(writes),
        redundant=redundant,
    )


def _models(events: list[TraceEvent]) -> list[str]:
    found: list[str] = []
    for event in events:
        for key in ("model", "model_id", "modelId", "model_name"):
            value = event.data.get(key)
            model = str(value).strip() if value else ""
            if model and model not in found:
                found.append(model)
                break
    return found


def _duration(meta: SessionMeta, events: list[TraceEvent]) -> float:
    total_ms = usable_number(meta.total_duration_ms)
    if total_ms:
        return total_ms / 1000.0
    started = usable_time(meta.started_at)
    ended = usable_time(meta.ended_at)
    if started is not None and ended is not None and ended >= started:
        return meta.ended_at - meta.started_at
    if len(events) >= 2:
        return max(0.0, events[-1].timestamp - events[0].timestamp)
    return 0.0


def _status(meta: SessionMeta, events: list[TraceEvent]) -> str:
    ended = usable_time(meta.ended_at) is not None
    failed = False
    for event in events:
        if event.event_type == EventType.SESSION_END:
            ended = True
            exit_code = event.data.get("exit_code")
            if exit_code not in (None, "", 0, "0"):
                failed = True
    if failed:
        return "failed"
    if ended:
        return "completed"
    return "in progress"


def _context_resets(events: list[TraceEvent]) -> int:
    resets = 0
    last_request: float | None = None
    for event in events:
        if event.event_type != EventType.LLM_REQUEST:
            continue
        if last_request is not None and event.timestamp - last_request > 120:
            resets += 1
        last_request = event.timestamp
    return resets


def _test_runs(events: list[TraceEvent]) -> int:
    count = 0
    for event in events:
        if event.event_type != EventType.TOOL_CALL:
            continue
        tool = str(event.data.get("tool_name", "")).lower()
        if tool not in _SHELL_TOOLS:
            continue
        args = event.data.get("arguments", {})
        if not isinstance(args, dict):
            continue
        command = str(args.get("command") or args.get("cmd") or "")
        if _TEST_COMMAND_RE.search(command):
            count += 1
    return count


def _categorical_phases(phases: list[Any]) -> list[str]:
    """Return fixed, non-sensitive labels for explain-session phases.

    ``explain_session`` names phases from user prompts.  Those labels are
    useful locally but must not be copied into an external PR comment.  Derive
    a small vocabulary from structural activity instead.
    """

    labels: list[str] = []

    def add(label: str) -> None:
        if label not in labels:
            labels.append(label)

    for phase in phases:
        events = list(getattr(phase, "events", []) or [])
        reads, writes, _redundant = _file_activity(events)
        test_runs = _test_runs(events)
        has_shell = any(
            event.event_type == EventType.TOOL_CALL
            and str(event.data.get("tool_name", "")).lower()
            in _SHELL_TOOLS
            for event in events
        )
        has_llm = any(
            event.event_type in {EventType.LLM_REQUEST, EventType.LLM_RESPONSE}
            for event in events
        )

        if reads:
            add("explore")
        if writes:
            add("implement")
        if test_runs:
            add("verify")
        elif has_shell:
            add("execute")
        if not reads and not writes and not has_shell and has_llm:
            add("plan")
        if getattr(phase, "failed", False):
            add("recover")

    return labels


def summarize_session(store: TraceStore, session_id: str) -> SessionSummary:
    """Build the structured PR summary for one stored session."""

    meta = store.load_meta(session_id)
    events = store.load_events(session_id)
    models = _models(events)
    activity = session_file_activity(events)
    explanation = explain_session(store, session_id)
    lint = lint_session(store, session_id)
    non_redundant_findings = [
        finding for finding in lint.findings if finding.rule != "redundant-read"
    ]

    cost: float | None = None
    if models or cost_inputs_captured(events):
        try:
            cost = estimate_cost(
                store,
                session_id,
                model=models[0] if models else "sonnet",
            ).total_cost
        except (OSError, ValueError, TypeError):
            cost = None

    error_events = count_session_errors(events)
    tool_events = sum(1 for event in events if event.event_type == EventType.TOOL_CALL)

    return SessionSummary(
        session_id=session_id,
        duration_seconds=_duration(meta, events),
        cost_usd=cost,
        tool_calls=tool_events or usable_count(meta.tool_calls),
        models=models,
        status=_status(meta, events),
        files_read=activity.read,
        files_modified=activity.written,
        phases=_categorical_phases(explanation.phases),
        test_runs=_test_runs(events),
        context_resets=_context_resets(events),
        lint_violations=len(non_redundant_findings),
        lint_errors=sum(1 for finding in non_redundant_findings if finding.level == "ERROR"),
        lint_warnings=sum(1 for finding in non_redundant_findings if finding.level == "WARN"),
        lint_rules_not_run=[error.rule for error in lint.rule_errors],
        redundant_reads=activity.redundant,
        errors=max(usable_count(meta.errors), error_events),
    )


def _git(cwd: str | Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _branch_name(value: str, *, bare: bool = True) -> str:
    """Return the branch a CI variable names, or "" for any other ref.

    ``refs/heads/NAME`` gives NAME. With *bare*, a value that is not a ref is
    already a branch name: Azure Pipelines gives one for GitHub repositories.
    """

    value = value.strip()
    if value.startswith("refs/heads/"):
        return value[len("refs/heads/"):]
    return value if bare and not value.startswith("refs/") else ""


def current_branch(cwd: str | Path = ".") -> str:
    """Return the source branch in CI or the current local Git branch.

    Bitbucket Pipelines and Azure Pipelines check out a detached ``HEAD``, so
    their source branch comes from ``BITBUCKET_BRANCH``, and from
    ``SYSTEM_PULLREQUEST_SOURCEBRANCH`` or a ``refs/heads/`` value of
    ``BUILD_SOURCEBRANCH``.
    """

    return _ci_source_branch() or _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")


def _ci_source_branch() -> str:
    """Return the source branch the CI variables name, or "" without one."""
    return (
        os.environ.get("GITHUB_HEAD_REF", "")
        or os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", "")
        or os.environ.get("CI_COMMIT_REF_NAME", "")
        or os.environ.get("BITBUCKET_BRANCH", "")
        or _branch_name(os.environ.get("SYSTEM_PULLREQUEST_SOURCEBRANCH", ""))
        or _branch_name(os.environ.get("BUILD_SOURCEBRANCH", ""), bare=False)
    )


def pull_request_base_branch() -> str:
    """Return the branch a pull request job targets, or "" outside one.

    GitHub sets ``GITHUB_BASE_REF``, GitLab
    ``CI_MERGE_REQUEST_TARGET_BRANCH_NAME``, Bitbucket Pipelines
    ``BITBUCKET_PR_DESTINATION_BRANCH``, Azure Pipelines
    ``SYSTEM_PULLREQUEST_TARGETBRANCH``, and the Jenkins Gerrit Trigger
    ``GERRIT_BRANCH`` for a change.
    """

    gerrit = os.environ.get("GERRIT_BRANCH", "") if os.environ.get("GERRIT_CHANGE_NUMBER") else ""
    return (
        os.environ.get("GITHUB_BASE_REF", "")
        or os.environ.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "")
        or os.environ.get("BITBUCKET_PR_DESTINATION_BRANCH", "")
        or _branch_name(os.environ.get("SYSTEM_PULLREQUEST_TARGETBRANCH", ""))
        or gerrit
    ).strip()


_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")

# Bitbucket pull request pipelines give a 12-character BITBUCKET_COMMIT.
_SHORT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

# (variable set only in a pull request job, variable holding its head SHA,
#  whether the SHA may be abbreviated)
_PULL_REQUEST_HEAD_VARS = (
    ("BITBUCKET_PR_ID", "BITBUCKET_COMMIT", True),
    ("SYSTEM_PULLREQUEST_PULLREQUESTID", "SYSTEM_PULLREQUEST_SOURCECOMMITID", False),
    ("GERRIT_CHANGE_NUMBER", "GERRIT_PATCHSET_REVISION", False),
)


def _full_sha(cwd: str | Path, sha: str) -> str:
    """Return the full SHA of the commit *sha* abbreviates, or "" if git cannot."""
    if _SHA_RE.match(sha):
        return sha
    if not _SHORT_SHA_RE.match(sha):
        return ""
    full = _git(cwd, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
    return full if _SHA_RE.match(full) and full.lower().startswith(sha.lower()) else ""


def pull_request_head_sha(cwd: str | Path = ".") -> tuple[bool, str]:
    """Return ``(in_pull_request, head_sha)`` from CI event data.

    In a GitHub pull request job the checkout is usually a synthetic merge
    commit, so ``HEAD`` is not the PR head. The head SHA comes from the event
    payload. GitLab merged results pipelines expose it in
    ``CI_MERGE_REQUEST_SOURCE_BRANCH_SHA``. Azure Pipelines also builds a
    merge commit and names the head in ``SYSTEM_PULLREQUEST_SOURCECOMMITID``.
    Bitbucket Pipelines names it in ``BITBUCKET_COMMIT``, abbreviated in a
    pull request pipeline, so git expands it in *cwd*. The Jenkins Gerrit
    Trigger names it in ``GERRIT_PATCHSET_REVISION``. The SHA is empty when
    the job is a pull request but the head cannot be read.
    """

    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if event_path:
        try:
            payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        pull = payload.get("pull_request") if isinstance(payload, dict) else None
        if isinstance(pull, dict):
            head = pull.get("head")
            sha = head.get("sha") if isinstance(head, dict) else None
            return True, sha if isinstance(sha, str) and _SHA_RE.match(sha) else ""
    if os.environ.get("GITHUB_HEAD_REF"):
        return True, ""
    if os.environ.get("CI_MERGE_REQUEST_IID"):
        sha = (
            os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_SHA", "")
            or os.environ.get("CI_COMMIT_SHA", "")
        )
        return True, sha if _SHA_RE.match(sha) else ""
    for marker, key, abbreviated in _PULL_REQUEST_HEAD_VARS:
        if os.environ.get(marker):
            sha = os.environ.get(key, "").strip()
            if abbreviated:
                return True, _full_sha(cwd, sha)
            return True, sha if _SHA_RE.match(sha) else ""
    return False, ""


def merge_group_range() -> str:
    """Return ``base_sha...head_sha`` from a GitHub ``merge_group`` event, or "".

    ``base_sha`` is the merge group's parent commit, so the range holds the
    changes of the pull request being merged and none from pull requests
    ahead of it in the queue.
    """

    group = _github_event().get("merge_group")
    if not isinstance(group, dict):
        return ""
    base, head = group.get("base_sha"), group.get("head_sha")
    if not (isinstance(base, str) and isinstance(head, str)):
        return ""
    if not (_SHA_RE.match(base) and _SHA_RE.match(head)):
        return ""
    return f"{base}...{head}"


# GitHub names the branch it tests a merge group on
# gh-readonly-queue/<base branch>/pr-<number>-<head SHA>.
_MERGE_QUEUE_RE = re.compile(
    r"^(?:refs/heads/)?gh-readonly-queue/.+/pr-([1-9][0-9]{0,9})-[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$"
)
# A pull request head branch read back from the API.
_HEAD_REF_RE = re.compile(r"^[^\x00-\x20\x7f~^:?*\[\\]{1,255}$")


def merge_queue_pull_request(branch: str) -> int | None:
    """Return the pull request number a GitHub merge queue branch tests, or None."""
    match = _MERGE_QUEUE_RE.match(branch.strip())
    return int(match.group(1)) if match else None


def merge_queue_branch(branch: str) -> str:
    """Return the GitHub merge queue branch this job tests, or "".

    That is *branch* when it is a merge queue branch, else ``GITHUB_REF`` in a
    ``merge_group`` job, whose checkout can be a detached ``HEAD``.
    """

    if merge_queue_pull_request(branch) is not None:
        return branch.strip()
    if os.environ.get("GITHUB_EVENT_NAME") == "merge_group":
        ref = os.environ.get("GITHUB_REF", "")
        if merge_queue_pull_request(ref) is not None:
            return ref.strip()
    return ""


def merge_queue_head_ref(
    branch: str, *, opener: Callable[..., Any] | None = None, offline: bool = False,
) -> str | None:
    """Return the head branch of the pull request a merge queue job tests.

    Returns "" when :func:`merge_queue_branch` finds no merge queue branch or
    the job is not a GitHub Actions job. Reads
    ``GET /repos/{GITHUB_REPOSITORY}/pulls/{N}`` with ``GITHUB_TOKEN`` or
    ``GH_TOKEN``. Raises PRCommentError when the pull request cannot be read.
    With *offline*, as in a dry run, returns None where it would send that
    request.
    """

    number = merge_queue_pull_request(merge_queue_branch(branch))
    if number is None or os.environ.get("GITHUB_ACTIONS") != "true":
        return ""
    project = os.environ.get("GITHUB_REPOSITORY", "")
    if not _valid_project(project, "github"):
        raise PRCommentError("GITHUB_REPOSITORY is not an owner/repo name")
    api_url = _validate_api_url(os.environ.get("GITHUB_API_URL", "") or DEFAULT_GITHUB_API_URL)
    if offline:
        return None
    token, _ = _platform_token("github")
    data = _request_json(
        "GET", f"{api_url}/repos/{project}/pulls/{number}", token,
        platform="github", opener=opener,
    )
    head = data.get("head") if isinstance(data, dict) else None
    ref = head.get("ref") if isinstance(head, dict) else None
    if not isinstance(ref, str) or not _HEAD_REF_RE.match(ref):
        raise PRCommentError(f"GitHub API returned no head branch for pull request #{number}")
    return ref


def resolve_merge_queue_branch(
    branch: str, *, prog: str, opener: Callable[..., Any] | None = None, offline: bool = False,
) -> str:
    """Return the branch to link sessions by in a GitHub merge queue job.

    In a merge queue job that is the head branch of the pull request being
    merged. When that cannot be read, a warning is written and the merge
    queue branch is returned: :func:`reviewability.link_by_changed_files`
    treats it as unknown, so sessions are linked by the files the pull
    request changes. With *offline*, as in a dry run, the pull request is
    not read: a line says so and the merge queue branch is returned.
    Outside a merge queue job *branch* is returned.
    """

    queue = merge_queue_branch(branch)
    if not queue:
        return branch
    number = merge_queue_pull_request(queue)
    try:
        ref = merge_queue_head_ref(queue, opener=opener, offline=offline)
    except PRCommentError as exc:
        sys.stderr.write(
            f"{prog}: cannot read the head branch of pull request "
            f"#{number} in the merge queue: {exc}. "
            "Sessions are linked by the files it changes, not by branch.\n"
        )
        return queue
    if ref is None:
        sys.stderr.write(
            f"{prog}: the head branch of pull request #{number} in the merge queue is not "
            "read in a dry run. Sessions are linked by the files it changes, not by branch.\n"
        )
        return queue
    return ref or queue


def head_commit_timestamp(cwd: str | Path = ".") -> float | None:
    """Commit time of the branch head, or None when it cannot be resolved.

    Outside a pull request job this is ``HEAD``. Inside one it is the PR head
    commit, which must be present in the clone.
    """

    in_pull_request, sha = pull_request_head_sha(cwd)
    if in_pull_request:
        if not sha:
            return None
        raw = _git(cwd, "show", "-s", "--format=%ct", f"{sha}^{{commit}}")
    else:
        raw = _git(cwd, "log", "-1", "--format=%ct")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def select_sessions_with_link(
    store: TraceStore,
    requested_session: str | None = None,
    *,
    branch: str = "",
    cwd: str | Path = ".",
) -> tuple[list[str], str]:
    """Resolve sessions like :func:`select_sessions` and say how they were linked.

    The link is ``explicit`` for a named session, ``branch`` when session
    attribution matches the branch, ``commit_time`` when the session start
    closest to the head commit time was chosen, and ``latest`` otherwise. In
    a pull request job the head commit is the PR head, never the synthetic
    merge commit. When that head is not available there is no commit match.
    Only a session whose start time is usable can be the commit match. When
    no session has one, the link is ``latest``.
    """

    if requested_session:
        session_id = store.find_session(requested_session)
        if not session_id:
            raise PRCommentError(f"Session not found: {requested_session}")
        return [session_id], "explicit"

    sessions = store.list_sessions()
    if not sessions:
        raise PRCommentError("No agent-trace sessions found")

    active_branch = branch or current_branch(cwd)
    if active_branch and active_branch != "HEAD":
        matching = [
            meta for meta in sessions
            if str(usable_object(meta.attribution).get("git_branch", "")) == active_branch
        ]
        if matching:
            return [meta.session_id for meta in reversed(matching)], "branch"

    timestamp = head_commit_timestamp(cwd)
    starts = [
        (started, meta) for meta in sessions
        if (started := usable_time(meta.started_at)) is not None
    ]
    if timestamp is None or not starts:
        return [sessions[0].session_id], "latest"

    _, closest = min(
        starts,
        key=lambda item: (abs(item[0] - timestamp), -item[0]),
    )
    return [closest.session_id], "commit_time"


def select_sessions(
    store: TraceStore,
    requested_session: str | None = None,
    *,
    branch: str = "",
    cwd: str | Path = ".",
) -> list[str]:
    """Resolve an explicit session or all sessions attributed to the branch.

    Older/imported traces can lack branch attribution.  For those, the session
    whose usable start time is closest to the current commit timestamp is
    selected, as specified by the issue, with the latest trace as a final
    fallback. The latest trace is also used when no session has a usable
    start time.
    """

    return select_sessions_with_link(
        store, requested_session, branch=branch, cwd=cwd
    )[0]


_INLINE_MARKDOWN_RE = re.compile(r"([\\*_[\]()~])")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _normalise_display_text(value: Any) -> str:
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def _safe_text(value: Any) -> str:
    """Escape trace-derived text for an inline GitHub/GitLab Markdown context."""

    normalised = inert(_normalise_display_text(value))
    escaped = html.escape(normalised, quote=False)
    escaped = _INLINE_MARKDOWN_RE.sub(r"\\\1", escaped)
    # Prevent trace-derived text from creating bot-authored mentions or ending
    # an inline-code span used elsewhere in the comment.
    return escaped.replace("@", "&#64;").replace("`", "&#96;")


_BACKTICKS_RE = re.compile(r"`+")


def _code_span(value: Any, *, table: bool = False) -> str:
    """Return trace-derived text as a Markdown code span that shows it as recorded.

    GitHub and GitLab show the text of a code span as it is: an entity such
    as ``&gt;`` shows as those characters, and no HTML, link or @-mention
    is made. So the text is not escaped. It is made inert and kept on one
    line, as other trace text is. The span's backticks are one more than the
    longest run of backticks in the text, and a space pads text that starts
    or ends with a backtick, which CommonMark strips again, so the text
    cannot end the span. In a table cell a ``|`` ends the cell even inside a
    code span, so *table* writes it as ``\\|``, which shows as ``|``.
    """

    text = inert(_normalise_display_text(value))
    if not text:
        return "` `"
    if table:
        text = text.replace("|", "\\|")
    fence = "`" * (max((len(run) for run in _BACKTICKS_RE.findall(text)), default=0) + 1)
    if text.startswith("`") or text.endswith("`"):
        text = f" {text} "
    return f"{fence}{text}{fence}"


def _outside_code_spans(text: str, escape: Callable[[str], str]) -> str:
    """Apply *escape* to the parts of one Markdown line that are not code spans.

    Spans are found as CommonMark pairs backtick runs: a run of backticks
    opens one when a later run of the same length closes it, and otherwise
    the run is text. Outside a span, a backslash before a backtick makes it
    text. A link or a GFM autolink can take a backtick before a span does,
    so the text around the spans must hold no backtick of its own: only
    spans from _code_span, fixed text, and text escaped by _safe_text.
    """

    parts: list[str] = []
    start = index = 0
    # The position after which no run of that length closes a span.
    unclosed: dict[int, int] = {}
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] in string.punctuation:
            index += 2
            continue
        if char != "`":
            index += 1
            continue
        end = _BACKTICKS_RE.match(text, index).end()
        length = end - index
        closer = None
        if unclosed.get(length, len(text)) > end:
            closer = next(
                (run.end() for run in _BACKTICKS_RE.finditer(text, end) if len(run.group()) == length),
                None,
            )
            if closer is None:
                unclosed[length] = end
        if closer is None:
            index = end
            continue
        parts.extend((escape(text[start:index]), text[index:closer]))
        start = index = closer
    parts.append(escape(text[start:]))
    return "".join(parts)


def _table_text(value: Any) -> str:
    return _safe_text(value).replace("|", "\\|").replace("\n", " ")


def _display_path(value: str) -> str:
    """Return a reviewer-useful path without workstation identity details."""

    raw = _normalise_display_text(value).replace("\\", "/")
    if raw.startswith("file://"):
        raw = urllib.parse.unquote(urllib.parse.urlsplit(raw).path)

    raw = _EMAIL_RE.sub("<email>", raw)
    home_prefix = re.match(
        r"^(?:[A-Za-z]:)?/(?:home|Users)/[^/]+/", raw, re.IGNORECASE
    )
    if home_prefix:
        raw = "…/" + raw[home_prefix.end():]
    username = (
        os.environ.get("USER", "")
        or os.environ.get("USERNAME", "")
        or os.environ.get("LOGNAME", "")
    )
    if username and len(username) >= 3:
        raw = re.sub(rf"(?<![A-Za-z0-9_.-]){re.escape(username)}(?![A-Za-z0-9_.-])", "<user>", raw)

    is_absolute = raw.startswith("/") or bool(re.match(r"^[A-Za-z]:/", raw))
    traverses_up = raw == ".." or raw.startswith("../") or "/../" in raw
    if is_absolute or traverses_up:
        parts = [part for part in raw.split("/") if part not in {"", ".", ".."}]
        # The final three components normally retain project directory + file
        # context while hiding usernames and machine-specific roots.
        raw = "…/" + "/".join(parts[-3:]) if parts else "…"
    return raw or "(unknown)"


def _format_path_preview(paths: list[str], limit: int = 8) -> str:
    shown = [_code_span(_display_path(path)) for path in paths[:limit]]
    if len(paths) > limit:
        shown.append(f"+{len(paths) - limit} more")
    return ", ".join(shown)


def _format_duration(seconds: float) -> str:
    """The same duration format as the review's insight blocks: 2 min 14 s."""
    from .html_view import fmt_duration

    return fmt_duration(seconds)


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else (plural or f"{singular}s")


def _safe_share_url(raw_url: str, session_id: str) -> str:
    value = raw_url.replace("{session_id}", urllib.parse.quote(session_id, safe=""))
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    path = urllib.parse.quote(parsed.path, safe="/%:@-._~!$&'()*+,;=")
    query = urllib.parse.quote_plus(parsed.query, safe="=&%:@-._~")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, query, ""))


def _session_table(summaries: list[SessionSummary], *, drop_uncaptured: bool = False) -> list[str]:
    """Return the session summary table.

    With ``drop_uncaptured``, the Cost and Model rows or columns are left out
    when no session captured them.
    """

    show_cost = not drop_uncaptured or any(s.cost_usd is not None for s in summaries)
    show_model = not drop_uncaptured or any(s.models for s in summaries)
    if len(summaries) == 1:
        summary = summaries[0]
        model = ", ".join(summary.models) if summary.models else _NOT_CAPTURED
        cost = (
            f"{_NOT_CAPTURED}: no model or token usage recorded"
            if summary.cost_usd is None
            else f"${summary.cost_usd:.4f} (estimate)"
        )
        lines = [
            "| | |",
            "|---|---|",
            f"| **Session** | {_code_span(summary.session_id, table=True)} |",
            f"| **Duration** | {_format_duration(summary.duration_seconds)} |",
        ]
        if show_cost:
            lines.append(f"| **Cost** | {cost} |")
        lines.append(f"| **Tool calls** | {summary.tool_calls} |")
        if show_model:
            lines.append(f"| **Model** | {_table_text(model)} |")
        lines.append(f"| **Status** | {_table_text(summary.status)} |")
        return lines

    columns = [("Session", "---"), ("Duration", "---:")]
    if show_cost:
        columns.append(("Est. cost", "---:"))
    columns.append(("Tool calls", "---:"))
    if show_model:
        columns.append(("Model", "---"))
    columns.append(("Status", "---"))
    lines = [
        "| " + " | ".join(name for name, _ in columns) + " |",
        "|" + "|".join(align for _, align in columns) + "|",
    ]
    for summary in summaries:
        model = ", ".join(summary.models) if summary.models else _NOT_CAPTURED
        cost = (
            _NOT_CAPTURED if summary.cost_usd is None else f"${summary.cost_usd:.4f}"
        )
        cells = [
            _code_span(summary.session_id, table=True),
            _format_duration(summary.duration_seconds),
        ]
        if show_cost:
            cells.append(cost)
        cells.append(str(summary.tool_calls))
        if show_model:
            cells.append(_table_text(model))
        cells.append(_table_text(summary.status))
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def _activity_lines(summaries: list[SessionSummary]) -> list[str]:
    """Return the "What the agent did" and "Flags" sections, each after a blank line."""

    lines: list[str] = []
    files_read = {path for summary in summaries for path in summary.files_read}
    files_modified = {path for summary in summaries for path in summary.files_modified}
    phases: list[str] = []
    for summary in summaries:
        for phase in summary.phases:
            if phase and phase not in phases:
                phases.append(phase)
    test_runs = sum(summary.test_runs for summary in summaries)
    context_resets = sum(summary.context_resets for summary in summaries)
    lines.extend([
        "",
        "### What the agent did",
        f"- Read {len(files_read)} {_plural(len(files_read), 'file')}, modified {len(files_modified)}",
    ])
    if files_modified:
        lines.append(f"- Modified: {_format_path_preview(sorted(files_modified))}")
    if phases:
        phase_text = " → ".join(_safe_text(phase) for phase in phases[:8])
        if len(phases) > 8:
            phase_text += f" → +{len(phases) - 8} more"
        test_text = f" ({test_runs} {_plural(test_runs, 'test run')})" if test_runs else ""
        lines.append(f"- Phases: {phase_text}{test_text}")
    if context_resets:
        lines.append(
            f"- {context_resets} context {_plural(context_resets, 'reset')} detected"
        )

    redundant_total = sum(summary.redundant_read_count for summary in summaries)
    redundant_files: Counter[str] = Counter()
    for summary in summaries:
        for path, count in summary.redundant_reads.items():
            redundant_files[path] += count
    lint_count = sum(summary.lint_violations for summary in summaries)
    lint_errors = sum(summary.lint_errors for summary in summaries)
    lint_warnings = sum(summary.lint_warnings for summary in summaries)
    lint_not_run = sorted({
        rule for summary in summaries for rule in summary.lint_rules_not_run
    })
    error_count = sum(summary.errors for summary in summaries)

    lines.extend(["", "### Flags"])
    if redundant_total:
        detail = ", ".join(
            f"{_code_span(_display_path(path))} read {count}×"
            for path, count in redundant_files.most_common(3)
        )
        lines.append(
            f"- ⚠️ {redundant_total} redundant {_plural(redundant_total, 'read')} ({detail})"
        )
    else:
        lines.append("- ✅ No redundant reads")
    if lint_count:
        severity = []
        if lint_errors:
            severity.append(f"{lint_errors} {_plural(lint_errors, 'error')}")
        if lint_warnings:
            severity.append(f"{lint_warnings} {_plural(lint_warnings, 'warning')}")
        suffix = f" ({', '.join(severity)})" if severity else ""
        lines.append(
            f"- ⚠️ {lint_count} lint {_plural(lint_count, 'violation')}{suffix}"
        )
    elif not lint_not_run:
        lines.append("- ✅ No lint violations")
    if lint_not_run:
        names = ", ".join(_code_span(rule) for rule in lint_not_run)
        lines.append(
            f"- ⚠️ Lint could not run {len(lint_not_run)} "
            f"{_plural(len(lint_not_run), 'rule')}: {names}"
        )
    if error_count:
        lines.append(f"- ❌ {error_count} {_plural(error_count, 'error')}")
    else:
        lines.append("- ✅ No errors")
    return lines


def _replay_lines(summaries: list[SessionSummary], share_url: str) -> list[str]:
    """Return the replay commands in a bash block, then any HTML replay links."""

    lines = ["```bash"]
    for summary in summaries:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", summary.session_id)
        lines.append(f"agent-strace replay {safe_id}")
    lines.extend(["```", ""])

    links = [
        _safe_share_url(share_url, summary.session_id)
        for summary in summaries
        if share_url
    ]
    links = [link for link in links if link]
    if len(links) == 1:
        lines.append(f"Or [view the HTML replay](<{links[0]}>)")
    elif links:
        lines.append("HTML replays: " + " · ".join(f"[session {index + 1}](<{link}>)" for index, link in enumerate(links)))
    return lines


def render_comment(
    summaries: list[SessionSummary],
    share_url: str = "",
    review_section: str = "",
) -> str:
    """Render one idempotently identifiable Markdown PR comment.

    ``review_section`` is optional Markdown from ``pr-comment --review``. With
    it, the comment leads with the review, and the session table, flags and
    replay commands follow in a collapsed block.
    """

    if not summaries:
        raise ValueError("at least one session summary is required")

    if review_section:
        lines = [
            COMMENT_MARKER, "## agent-trace review", "", review_section.rstrip("\n"), "",
            "<details>", "<summary>Session details</summary>", "",
        ]
        lines.extend(_session_table(summaries, drop_uncaptured=True))
        lines.extend(_activity_lines(summaries))
        lines.extend(["", "### Replay", ""])
        lines.extend(_replay_lines(summaries, share_url))
        if lines[-1]:
            lines.append("")
        lines.extend(["</details>", ""])
        return "\n".join(lines)

    lines = [COMMENT_MARKER, "## agent-trace session summary", ""]
    lines.extend(_session_table(summaries))
    lines.extend(_activity_lines(summaries))
    lines.extend(["", "<details>", "<summary>Replay this session</summary>", ""])
    lines.extend(_replay_lines(summaries, share_url))
    lines.extend(["", "</details>", ""])
    return "\n".join(lines)


# Kept for importers. The no-session comment no longer prints it: the review
# section already says no session is linked.
NO_SESSION_NOTE = (
    "No agent-trace session was linked to this branch, so there is no session "
    "summary. The findings read no session evidence. External evidence, when "
    "requested, is listed as found."
)


ENTIRE_LEAD = (
    "No agent-trace session was linked to this pull request, so the findings "
    "below read the Entire checkpoints named in its commits. "
    "Checkpoints are reported by the author, not derived in CI."
)


def render_review_comment(review_section: str, lead: str | None = None) -> str:
    """Render the PR comment for ``pr-comment --review`` when no session exists.

    It carries the same marker as :func:`render_comment`, so a later run with
    a session updates the same comment. The review section leads with the
    check result, then says that no session is linked. *lead*, as when the
    findings come from a review note or Entire checkpoints, follows the check
    result.
    """

    if not review_section:
        raise ValueError("a review section is required")
    section = review_section.rstrip("\n")
    if lead:
        verdict, _, rest = section.partition("\n\n")
        section = f"{verdict}\n\n{lead}" + (f"\n\n{rest}" if rest else "")
    lines = [COMMENT_MARKER, "## agent-trace review", "", section, ""]
    return "\n".join(lines)


def _validate_api_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value.rstrip("/"))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise PRCommentError("API URL must be an absolute HTTP(S) URL")
    return value.rstrip("/")


def _request_json(
    method: str,
    url: str,
    token: str,
    *,
    platform: str,
    payload: dict[str, Any] | None = None,
    opener: Callable[..., Any] | None = None,
    token_header: str = "",
    max_bytes: int | None = None,
) -> Any:
    if token and not printable_ascii(token):
        raise PRCommentError(
            f"{platform.title()} API request not sent: the token holds a character "
            "that is not printable ASCII, such as a newline"
        )
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Accept": "application/vnd.github+json" if platform == "github" else "application/json",
        "User-Agent": "agent-strace-pr-comment",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        if platform == "github":
            headers["Authorization"] = f"Bearer {token}"
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        else:
            headers[token_header or "PRIVATE-TOKEN"] = token

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    # GETs follow a redirect only to the same scheme, host and port, so the
    # token stays on that host. GitHub answers a GET for a renamed
    # repository with 301 to the same host. Other methods never follow one:
    # urllib would re-send a redirected POST as a GET with no body, still
    # carrying the token.
    no_redirect = opener is None and method != "GET"
    if opener is not None:
        open_url = opener
    elif no_redirect:
        open_url = no_redirect_opener().open
    else:
        open_url = same_origin_opener().open
    try:
        with open_url(request, timeout=_HTTP_TIMEOUT) as response:
            # A caller that expects one small object reads at most one byte
            # past its limit, so an oversized body never sits in memory.
            raw = response.read() if max_bytes is None else response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        hint = redirect_hint(exc) if no_redirect else ""
        raise PRCommentError(
            f"{platform.title()} API request failed with HTTP {exc.code}: "
            f"{inert(exc.reason)}{hint}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        # A proxy that refuses CONNECT puts its own reason phrase in exc. A
        # response cut short raises IncompleteRead, an HTTPException.
        raise PRCommentError(f"{platform.title()} API request failed: {inert(exc)}") from exc

    if max_bytes is not None and len(raw) > max_bytes:
        raise PRCommentError(f"{platform.title()} API response exceeded {max_bytes} bytes")
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PRCommentError(f"{platform.title()} API returned invalid JSON") from exc


def _find_marker_comment(
    list_url: str,
    token: str,
    *,
    platform: str,
    opener: Callable[..., Any] | None = None,
    token_header: str = "",
) -> dict[str, Any] | None:
    """Find the marker across every API page without silently duplicating it."""

    separator = "&" if "?" in list_url else "?"
    for page in range(1, _MAX_API_PAGES + 1):
        items = _request_json(
            "GET",
            f"{list_url}{separator}page={page}",
            token,
            platform=platform,
            opener=opener,
            token_header=token_header,
        )
        if not isinstance(items, list):
            raise PRCommentError(
                f"{platform.title()} API returned an invalid comment list"
            )
        existing = next(
            (
                item for item in items
                if isinstance(item, dict)
                and COMMENT_MARKER in str(item.get("body", ""))
            ),
            None,
        )
        if existing is not None:
            return existing
        if len(items) < 100:
            return None

    raise PRCommentError(
        f"{platform.title()} comment list exceeded {_MAX_API_PAGES} pages"
    )


def _repo_from_remote(remote: str) -> str:
    value = remote.strip().rstrip("/")
    if not value:
        return ""
    if "://" in value:
        path = urllib.parse.urlsplit(value).path
    elif re.match(r"^[^/]+@[^:]+:", value):
        path = value.split(":", 1)[1]
    else:
        path = value
    return path.strip("/").removesuffix(".git")


def _remote_project(cwd: str | Path, remote_name: str) -> str:
    if not remote_name or remote_name == ".":
        return ""
    return _repo_from_remote(_git(cwd, "remote", "get-url", remote_name))


def _github_head_owner(
    event: dict[str, Any],
    project: str,
    branch: str,
    cwd: str | Path,
) -> str:
    """Resolve the account that owns the PR head branch, including forks."""

    pull_request = event.get("pull_request") or {}
    head = pull_request.get("head") or {}
    head_repo = head.get("repo") or {}
    head_owner = head_repo.get("owner") or head.get("user") or {}
    event_owner = head_owner.get("login") if isinstance(head_owner, dict) else ""
    env_head = os.environ.get("GITHUB_HEAD_REPOSITORY", "")
    env_owner = env_head.split("/", 1)[0] if "/" in env_head else ""

    tracked_remote = _git(cwd, "config", "--get", f"branch.{branch}.remote")
    tracked_project = _remote_project(cwd, tracked_remote)
    tracked_owner = tracked_project.split("/", 1)[0] if "/" in tracked_project else ""

    return str(event_owner or env_owner or tracked_owner or project.split("/", 1)[0])


def _valid_project(project: str, platform: str) -> bool:
    segments = project.split("/")
    expected = len(segments) == 2 if platform == "github" else len(segments) >= 2
    return expected and all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in segments)


def pull_request_merged_at() -> str:
    """Return the pull request's ``merged_at`` timestamp from GitHub event data, or ""."""
    event = _github_event()
    pull = event.get("pull_request")
    if not isinstance(pull, dict):
        return ""
    merged_at = pull.get("merged_at")
    return merged_at.strip() if isinstance(merged_at, str) and merged_at.strip() else ""


def _github_event() -> dict[str, Any]:
    path = os.environ.get("GITHUB_EVENT_PATH", "")
    if not path:
        return {}
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _event_number(event: dict[str, Any]) -> int:
    value = (event.get("pull_request") or {}).get("number") or event.get("number")
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def resolve_target(
    platform: str,
    token: str,
    *,
    project: str = "",
    number: int | str | None = None,
    api_url: str = "",
    branch: str = "",
    cwd: str | Path = ".",
    opener: Callable[..., Any] | None = None,
    token_header: str = "",
) -> ReviewTarget:
    """Resolve repository/project and open PR/MR number from CI or Git."""

    if platform not in {"github", "gitlab"}:
        raise PRCommentError(f"Unsupported platform: {platform}")

    event = _github_event() if platform == "github" else {}
    event_repo = ((event.get("repository") or {}).get("full_name") or "")
    origin_project = _remote_project(cwd, "origin")
    upstream_project = _remote_project(cwd, "upstream") if platform == "github" else ""
    inferred_project = (
        project
        or (os.environ.get("GITHUB_REPOSITORY", "") if platform == "github" else os.environ.get("CI_PROJECT_PATH", ""))
        or event_repo
        or upstream_project
        or origin_project
    )
    if not _valid_project(inferred_project, platform):
        raise PRCommentError(
            "Could not determine a valid repository; pass --repo OWNER/REPO"
            if platform == "github"
            else "Could not determine a valid project; pass --repo GROUP/PROJECT"
        )

    base_url = _validate_api_url(
        api_url
        or (os.environ.get("GITHUB_API_URL", "") if platform == "github" else os.environ.get("CI_API_V4_URL", ""))
        or (DEFAULT_GITHUB_API_URL if platform == "github" else DEFAULT_GITLAB_API_URL)
    )

    raw_number = number
    if not raw_number:
        raw_number = (
            _event_number(event)
            if platform == "github"
            else os.environ.get("CI_MERGE_REQUEST_IID", "")
        )
    try:
        resolved_number = int(raw_number or 0)
    except (TypeError, ValueError):
        resolved_number = 0

    if resolved_number <= 0:
        source_branch = branch or current_branch(cwd)
        if not source_branch or source_branch == "HEAD":
            raise PRCommentError("Could not determine the current source branch")
        if platform == "github":
            owner = _github_head_owner(
                event, inferred_project, source_branch, cwd
            )
            query = urllib.parse.urlencode({
                "state": "open",
                "head": f"{owner}:{source_branch}",
                "per_page": 100,
            })
            url = f"{base_url}/repos/{inferred_project}/pulls?{query}"
        else:
            encoded_project = urllib.parse.quote(inferred_project, safe="")
            query = urllib.parse.urlencode({
                "state": "opened",
                "source_branch": source_branch,
                "per_page": 100,
            })
            url = f"{base_url}/projects/{encoded_project}/merge_requests?{query}"
        matches = _request_json(
            "GET", url, token, platform=platform, opener=opener, token_header=token_header
        )
        if not isinstance(matches, list) or not matches:
            noun = "pull request" if platform == "github" else "merge request"
            raise PRCommentError(f"No open {noun} found for branch {source_branch!r}")
        key = "number" if platform == "github" else "iid"
        try:
            resolved_number = int(matches[0][key])
        except (KeyError, TypeError, ValueError) as exc:
            raise PRCommentError(f"{platform.title()} API returned an invalid review number") from exc

    return ReviewTarget(platform, inferred_project, resolved_number, base_url)


def post_or_update_comment(
    target: ReviewTarget,
    body: str,
    token: str,
    *,
    opener: Callable[..., Any] | None = None,
    token_header: str = "",
) -> str:
    """Create the marker comment, or update it when it already exists."""

    if not token:
        raise PRCommentError(f"A {target.platform.title()} token is required to post comments")
    if COMMENT_MARKER not in body:
        raise ValueError("comment body is missing the idempotency marker")

    if target.platform == "github":
        comments_url = (
            f"{target.api_url}/repos/{target.project}/issues/"
            f"{target.number}/comments?per_page=100"
        )
        existing = _find_marker_comment(
            comments_url, token, platform="github", opener=opener
        )
        if existing:
            comment_id = int(existing["id"])
            url = f"{target.api_url}/repos/{target.project}/issues/comments/{comment_id}"
            method = "PATCH"
            action = "updated"
        else:
            url = comments_url.split("?", 1)[0]
            method = "POST"
            action = "created"
        _request_json(
            method, url, token, platform="github", payload={"body": body}, opener=opener
        )
        return action

    if target.platform == "gitlab":
        encoded_project = urllib.parse.quote(target.project, safe="")
        notes_url = (
            f"{target.api_url}/projects/{encoded_project}/merge_requests/"
            f"{target.number}/notes?per_page=100"
        )
        existing = _find_marker_comment(
            notes_url, token, platform="gitlab", opener=opener,
            token_header=token_header,
        )
        if existing:
            note_id = int(existing["id"])
            url = notes_url.split("?", 1)[0] + f"/{note_id}"
            method = "PUT"
            action = "updated"
        else:
            url = notes_url.split("?", 1)[0]
            method = "POST"
            action = "created"
        _request_json(
            method, url, token, platform="gitlab", payload={"body": body},
            opener=opener, token_header=token_header,
        )
        return action

    raise PRCommentError(f"Unsupported platform: {target.platform}")


def _platform_token(platform: str) -> tuple[str, str]:
    if platform == "github":
        return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN", ""), ""
    # CI_JOB_TOKEN can read MR notes but GitLab does not permit it to create or
    # update them. Posting requires a personal/project access token.
    private_token = (
        os.environ.get("GITLAB_TOKEN")
        or os.environ.get("GITLAB_ACCESS_TOKEN")
        or os.environ.get("PRIVATE_TOKEN", "")
    )
    return private_token, "PRIVATE-TOKEN"


def cmd_pr_comment(args: argparse.Namespace) -> int:
    """CLI handler for ``agent-strace pr-comment``."""

    use_entire = bool(getattr(args, "entire", False))
    # --entire reads the store only to find a linked session; it never writes it.
    store = TraceStore(args.trace_dir, read_only=use_entire)
    platform = str(getattr(args, "platform", "github") or "github").lower()
    requested = getattr(args, "session_id", None)
    review = bool(getattr(args, "review", False))
    from_note = bool(getattr(args, "from_note", False))
    rev_range = getattr(args, "commits", "") or ""
    ci_checks = bool(getattr(args, "ci_checks", False))
    coverage_path = getattr(args, "coverage", "") or ""
    # A dry run sends no request: each read that needs one is skipped, with a line saying so.
    dry_run = bool(getattr(args, "dry_run", False))
    review_exit = 0
    lead = None

    for flag, given in (
        ("--from-note", from_note),
        ("--entire", use_entire),
        ("--strict-links", bool(getattr(args, "strict_links", False))),
        ("--ci-checks", ci_checks),
        ("--coverage", bool(coverage_path)),
    ):
        if given and not review:
            sys.stderr.write(f"pr-comment: {flag} needs --review\n")
            return 2
    if review:
        from .external_evidence import ExternalEvidenceError, external_from_args
        from .reviewability import (
            ReviewConfigError,
            artifacts_from_args,
            disclosure_from_args,
            evidence_args_error,
            threshold_from_args,
        )

        error = evidence_args_error(
            use_entire=use_entire, rev_range=rev_range, from_note=from_note,
        )
        if error:
            sys.stderr.write(f"pr-comment: {error}\n")
            return 2
        try:
            threshold = threshold_from_args(args)
            disclosure = disclosure_from_args(args)
            artifacts = artifacts_from_args(args)
            external = external_from_args(args)
        except (ReviewConfigError, ExternalEvidenceError) as exc:
            sys.stderr.write(f"pr-comment: {exc}\n")
            return 2

    branch = current_branch()
    if platform == "github":
        branch = resolve_merge_queue_branch(branch, prog="pr-comment", offline=dry_run)
    try:
        review_section = ""
        if review:
            from .ci_crosscheck import read_ci
            from .code_match import with_code_state
            from .git_trailer import UnknownTrailerSession
            from .review_note import comment_lead
            from .reviewability import (
                coverage_from_args,
                link_sessions,
                pr_changed_files,
                render_markdown,
                report_by_evidence_order,
                strict_link_split,
                with_coverage,
            )

            changed = pr_changed_files(external.commits if external else "")
            unknown_list: list[UnknownTrailerSession] = []
            linked = link_sessions(
                store,
                [requested] if requested else [],
                branch=branch,
                changed_files=changed,
                commits=rev_range,
                cwd=".",
                unknown_trailers=unknown_list,
            )
            strict = bool(getattr(args, "strict_links", False))
            report, source = report_by_evidence_order(
                store, linked, threshold, branch=branch, artifacts=artifacts,
                external=external, disclosure=disclosure, use_entire=use_entire,
                from_note=from_note, rev_range=rev_range, prog="pr-comment",
                changed_files=changed, strict_links=strict,
                ci=read_ci(rev_range=rev_range, prog="pr-comment", offline=dry_run) if ci_checks else None,
                offline=dry_run,
                unknown_trailers=unknown_list,
            )
            report = with_code_state(
                report, rev_range=rev_range, trace_dir=args.trace_dir, offline=dry_run, prog="pr-comment",
            )
            report = with_coverage(
                report, coverage_from_args(args, prog="pr-comment"), changed
            )
            if strict:
                # The comment summarizes only the sessions the review kept.
                linked, _ = strict_link_split(linked)
            if source == "entire":
                # The findings did not read the sessions linked here, so the
                # comment neither checks nor summarizes them.
                session_ids = []
                lead = ENTIRE_LEAD
            else:
                session_ids = [item.session_id for item in linked]
                if source == "note":
                    lead = comment_lead(report)
            review_section = render_markdown(report, heading="")
            approval_path = os.environ.get("AGENT_STRACE_APPROVAL_RECORD")
            override = any(getattr(args, key, None) for key in ("repo", "pr", "api_url"))
            if approval_path and platform == "github" and not override:
                from .review_gate import approval_summary, change_context

                summary = approval_summary(approval_path, change_context(queue_head_branch=branch))
                if summary:
                    review_section = review_section.rstrip() + "\n\n" + summary + "\n"
            review_exit = report.exit_code
        else:
            session_ids, _ = select_sessions_with_link(store, requested, branch=branch)
        # summarize_session reads the data and the timestamp of every event.
        for session_id in session_ids:
            events = store.load_events(session_id)
            require_object_event_data(events, session_id=session_id)
            require_usable_timestamps(events, session_id=session_id)
        summaries = [summarize_session(store, session_id) for session_id in session_ids]
        share_url = (
            getattr(args, "share_url", "")
            or os.environ.get("AGENT_STRACE_REPLAY_URL", "")
        )
        if summaries:
            body = render_comment(
                summaries, share_url=share_url, review_section=review_section
            )
        else:
            body = render_review_comment(review_section, lead)

        if dry_run:
            sys.stdout.write(body)
            return review_exit

        token, token_header = _platform_token(platform)
        if not token:
            names = (
                "GITHUB_TOKEN or GH_TOKEN"
                if platform == "github"
                else "GITLAB_TOKEN, GITLAB_ACCESS_TOKEN, or PRIVATE_TOKEN "
                "(personal/project access token)"
            )
            raise PRCommentError(f"Set {names} to post the comment")

        target = resolve_target(
            platform,
            token,
            project=getattr(args, "repo", "") or "",
            number=getattr(args, "pr", None),
            api_url=getattr(args, "api_url", "") or "",
            branch=branch,
            token_header=token_header,
        )
        action = post_or_update_comment(
            target, body, token, token_header=token_header
        )
    except (NonObjectEventDataError, UnusableTimestampError):
        raise
    except EntireCheckpointError as exc:
        # An unreadable or too long --commits range is a usage error, as in review.
        sys.stderr.write(f"pr-comment: {exc}\n")
        return 2
    except (PRCommentError, OSError, ValueError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"pr-comment: {exc}\n")
        return 1

    noun = "PR" if platform == "github" else "MR"
    sys.stdout.write(f"{action.title()} agent-trace comment on {noun} #{target.number}.\n")
    if review_exit:
        sys.stderr.write("pr-comment: reviewability check failed the threshold.\n")
    return review_exit


__all__ = [
    "COMMENT_MARKER",
    "FileActivity",
    "PRCommentError",
    "ReviewTarget",
    "SessionSummary",
    "cmd_pr_comment",
    "current_branch",
    "head_commit_timestamp",
    "post_or_update_comment",
    "pull_request_base_branch",
    "pull_request_head_sha",
    "render_comment",
    "render_review_comment",
    "resolve_target",
    "select_sessions",
    "select_sessions_with_link",
    "session_file_activity",
    "summarize_session",
]
