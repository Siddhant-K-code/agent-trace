"""Merge-gate files for ``agent-strace review``.

``--junit FILE`` writes the review as JUnit XML. GitLab merge requests, Azure
Pipelines, Bitbucket Pipelines and Jenkins show that test report format next
to the test results, so the review reads the same on each of them. Each
finding is one test case. A finding that fails the threshold is a failure. An
inconclusive finding that does not fail it is skipped. The cognitive debt and
disclosure checks, when on, are one case each. The report has a failure
exactly when the review exits 1.

The file holds no prompt text, command strings or timestamps, so the same
review gives the same file.

``--change-record FILE`` writes one JSON record for the pull or merge request.
It names the change and pipeline from the CI environment, the linked agent
sessions and where each one's evidence came from, what the findings show
about the request, scope, testing and human oversight, and the gate result.
A session read from the trace directory or from Entire checkpoints carries
the digest its evidence packet records. The forge keeps the approval, so the record names the keys to
join it on. It holds no prompt text or command strings.

``--approvals`` also reads a GitHub pull request's reviews and commits from the
GitHub API into the record's approval block, and says whether an approval of
the head the record describes came from someone other than the pull request's
author, a commit author or a linked session's operator. A bot's approval, and
one that a linked session submitted, is listed but never counts as independent.
It never changes the gate.

Both files are written before the review prints, and only when the review
exits 0 or 1. When both are asked for, both are written or neither is, and
they cannot name the same file.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from xml.sax.saxutils import escape, quoteattr

from . import __version__
from .ci_crosscheck import _parse_timestamp
from .delegated_review import for_pull_request
from .entire_checkpoint import ImportedSession
from .entire_signature import CheckpointSignature
from .evidence_packet import canonical_digest, source_trace_digest
from .external_evidence import final_trailer_block
from .fileutil import commit_atomic, discard_staged, stage_atomic
from .http_post import post_error_detail, printable_ascii
from .inert import escape_surrogates, inert
from .models import usable_time
from .pr_comment import (
    _SHA_RE,
    DEFAULT_GITHUB_API_URL,
    PRCommentError,
    _ci_source_branch,
    _full_sha,
    _git,
    merge_queue_pull_request,
    _platform_token,
    _request_json,
    _valid_project,
    _validate_api_url,
    pull_request_base_branch,
    pull_request_head_sha,
)
from .recorded_setup import (
    recorded_setups,
    session_agent_version,
    session_models,
    setup_changed,
    setup_digest,
)
from .reviewability import (
    _LINKED_LINKS,
    _NOT_WRITTEN,
    _PATH_PREVIEW,
    _SESSION_PREVIEW,
    LINK_LABELS,
    LinkedSession,
    ReviewReport,
    _headline,
    _not_written,
    _scope_paths,
    report_reads_ci,
    session_source,
)
from .store import TraceStore
from .team_report import session_engineer_attribution
from .tickets import recorded_tickets

JUNIT_SUITE = "agent-trace review"
JUNIT_CLASSNAME = "agent-trace.review"
CHANGE_RECORD_SCHEMA = "agent-strace-change-record/v1"
# finding -> (change record section, the change-management question it answers)
CHANGE_SECTIONS = {
    "rationale": ("request", "Was the original request captured?"),
    "scope": ("scope", "Do the files written match what was asked for or read?"),
    "validation": ("testing", "Which tests and checks ran in the session, and did they pass?"),
    "stewardship": (
        "human_oversight",
        "Did a person steer, intervene or decide approvals while the agent worked?",
    ),
    "evidence": (
        "evidence_health",
        "Is the captured evidence complete, and how was the session linked?",
    ),
}
MAPS_TO = (
    {"framework": "AICPA Trust Services Criteria (SOC 2)", "criterion": "CC8.1"},
    {"framework": "ISO/IEC 27001:2022", "criterion": "Annex A 8.32 Change management"},
)
_CHANGE_KEYS = (
    "forge", "ci", "repository", "id", "url", "source_branch", "target_branch",
    "head_sha", "event", "pipeline_url",
)
_DOCS = "See https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/review.md"
_FOOTER = f"Captured session evidence only. CI results are not read. {_DOCS}"
_CI_FOOTER = f"Captured session evidence and CI on the head commit. {_DOCS}"
# A GitHub login: letters, digits and hyphens, at most 39, not starting with a
# hyphen. A GitHub App's bot account adds "[bot]".
_LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_BOT_SUFFIX = "[bot]"
_BOT_TYPE = "Bot"
_ACCOUNT_TYPE_RE = re.compile(r"[A-Za-z]{1,32}")
_PULL_NUMBER_RE = re.compile(r"[1-9][0-9]{0,18}")
# The account GitHub names as the committer of a change made in its web UI.
_WEB_COMMITTER = "web-flow"
# GitHub's noreply email domain: ID+login@ or, for older accounts, login@.
_NOREPLY_DOMAIN = "users.noreply.github.com"
# An approval with any of these is not independent of the change.
_NOT_INDEPENDENT = (
    "is_author", "is_assignee", "authored_commits", "is_coauthor", "matches_operator", "submitted_by_session",
)
# How many seconds the clock that timed a tool call may be off from GitHub's.
_CLOCK_DIFFERENCE = 30
_PAGE_SIZE = 100
_REVIEW_PAGES = 10
# GitHub lists at most 250 commits of a pull request.
_COMMIT_PAGES = 3
# A reviewer's latest review in one of these states is their decision.
_DECISIVE_STATES = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
# Why --approvals recorded nothing -> what the warning and limits say.
APPROVAL_REASONS = {
    "not_github": "the change is not a GitHub pull request",
    "no_pull_request": "the change names no pull request",
    "invalid_change": "the repository or pull request number is not valid",
    "no_token": "no GITHUB_TOKEN or GH_TOKEN is set",
    "invalid_token": (
        "the GitHub token holds a character that is not printable ASCII, such as a newline"
    ),
    "unreadable": "the GitHub API could not be read",
}


def _text(value: object) -> str:
    return escape(inert(value))


def _attr(value: object) -> str:
    return quoteattr(inert(value))


def _preview(paths: list[str], total: int) -> str:
    shown = paths[:_PATH_PREVIEW]
    more = f" (+{total - len(shown)} more)" if total > len(shown) else ""
    return ", ".join(shown) + more


def _case(name: str, outcome: str, kind: str, message: str, lines: list[str]) -> dict[str, str]:
    return {
        "name": name,
        "outcome": outcome,
        "type": kind,
        "message": message,
        "body": "\n".join(_text(line) for line in lines),
    }


def _finding_cases(report: ReviewReport) -> list[dict[str, str]]:
    cases = []
    for finding in report.findings:
        message = f"{finding.status}, {finding.confidence} confidence: {finding.detail}"
        lines = [message]
        paths = _scope_paths(finding)
        if paths:
            lines.append(f"Not named or read: {_preview(paths, len(paths))}")
        missing, count, total = _not_written(finding)
        if missing:
            lines.append(f"{_NOT_WRITTEN} ({count} of {total}): {_preview(missing, count)}")
        lines.append(f"Source: {finding.source}")
        if report.threshold.fails(finding):
            outcome = "failure"
        elif finding.status == "inconclusive":
            outcome = "skipped"
        else:
            outcome = "passed"
        cases.append(_case(finding.label, outcome, finding.status, message, lines))
    return cases


def _cognitive_debt_case(report: ReviewReport) -> dict[str, str] | None:
    artifacts = report.artifacts
    if artifacts is None or (
        artifacts.cognitive_debt is None and artifacts.cognitive_debt_mode != "check"
    ):
        return None
    debt = artifacts.cognitive_debt
    result = debt.result if debt is not None else "unavailable"
    reason = debt.reason if debt is not None else "report not given"
    message = f"{result}: {reason} (mode {artifacts.cognitive_debt_mode})"
    if artifacts.cognitive_debt_fails:
        outcome = "failure"
    elif result == "pass":
        outcome = "passed"
    else:
        outcome = "skipped"
    return _case("Cognitive debt", outcome, f"cognitive_debt_{result}", message, [message])


def _disclosure_case(report: ReviewReport) -> dict[str, str] | None:
    disclosure = report.disclosure
    if disclosure is None:
        return None
    message = f"{disclosure.state} (mode {disclosure.mode}): {disclosure.detail}"
    if disclosure.fails_check:
        outcome = "failure"
    elif disclosure.graded:
        outcome = "passed"
    else:
        # report mode never grades the disclosure.
        outcome = "skipped"
    lines = [message]
    lines.extend(f"{label}: {value}" for label, value in disclosure.lines())
    return _case("Disclosure", outcome, f"disclosure_{disclosure.state}", message, lines)


def _cases(report: ReviewReport) -> list[dict[str, str]]:
    cases = _finding_cases(report)
    for extra in (_cognitive_debt_case(report), _disclosure_case(report)):
        if extra is not None:
            cases.append(extra)
    return cases


def _properties(report: ReviewReport) -> list[tuple[str, str]]:
    properties = [
        ("result", "pass" if report.passed else "fail"),
        ("review_result", "pass" if report.review_passed else "fail"),
        ("evidence", report.evidence),
        ("branch", report.branch or "unknown"),
        (
            "threshold",
            f"{report.threshold.describe().replace('`', '')} ({report.threshold.source})",
        ),
    ]
    sessions = report.sessions[:_SESSION_PREVIEW]
    properties.extend(
        ("session", f"{linked.session_id} ({session_source(linked.link)}, {linked.link})")
        for linked in sessions
    )
    if len(report.sessions) > len(sessions):
        properties.append(("session", f"+{len(report.sessions) - len(sessions)} more"))
    if not report.sessions:
        properties.append(("session", "none"))
    return properties


def render_junit(report: ReviewReport) -> str:
    """Return *report* as a JUnit XML document.

    It has a failure exactly when ``report.exit_code`` is 1.
    """
    cases = _cases(report)
    tests = len(cases)
    failures = sum(case["outcome"] == "failure" for case in cases)
    skipped = sum(case["outcome"] == "skipped" for case in cases)
    counts = f'tests="{tests}" failures="{failures}" errors="0" skipped="{skipped}"'
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f"<testsuites name={_attr(JUNIT_SUITE)} {counts}>",
        f"  <testsuite name={_attr(JUNIT_SUITE)} {counts}>",
        "    <properties>",
    ]
    lines.extend(
        f"      <property name={_attr(name)} value={_attr(value)}/>"
        for name, value in _properties(report)
    )
    lines.append("    </properties>")
    for case in cases:
        lines.append(
            f"    <testcase name={_attr(case['name'])} classname={_attr(JUNIT_CLASSNAME)}>"
        )
        if case["outcome"] == "failure":
            lines.append(
                f"      <failure type={_attr(case['type'])} message={_attr(case['message'])}>"
                f"{case['body']}</failure>"
            )
        elif case["outcome"] == "skipped":
            lines.append(f"      <skipped message={_attr(case['message'])}/>")
            lines.append(f"      <system-out>{case['body']}</system-out>")
        else:
            lines.append(f"      <system-out>{case['body']}</system-out>")
        lines.append("    </testcase>")
    headline, detail = _headline(report)
    summary = " ".join(part for part in (f"{headline}." if headline else "", detail) if part)
    closing = _CI_FOOTER if report_reads_ci(report) else _FOOTER
    footer = [line for line in (summary, closing) if line]
    lines.append(f"    <system-out>{chr(10).join(_text(line) for line in footer)}</system-out>")
    lines.extend(["  </testsuite>", "</testsuites>", ""])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The change under review, from the CI environment
# ---------------------------------------------------------------------------

def _value(value: Any) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _sha(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and _SHA_RE.match(value.strip()) else None


def _env(name: str) -> str | None:
    return _value(os.environ.get(name, ""))


def _branch(value: Any) -> str | None:
    """Return the branch a ``refs/heads/`` ref names, or None."""
    text = _value(value) or ""
    return (text[len("refs/heads/"):] or None) if text.startswith("refs/heads/") else None


# A pull_request job's GITHUB_REF.
_PULL_REF_RE = re.compile(r"^refs/pull/([1-9][0-9]{0,9})/(?:merge|head)$")


def _github_payload() -> dict[str, Any]:
    path = os.environ.get("GITHUB_EVENT_PATH", "")
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _github(queue_head_branch: str = "") -> dict[str, Any]:
    server = (_env("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
    repo = _env("GITHUB_REPOSITORY")
    payload = _github_payload()
    change: dict[str, Any] = {
        "forge": "github",
        "ci": "github-actions",
        "repository": repo,
        "event": _env("GITHUB_EVENT_NAME"),
    }
    pull = payload.get("pull_request")
    group = payload.get("merge_group")
    if isinstance(pull, dict):
        head = pull.get("head") if isinstance(pull.get("head"), dict) else {}
        base = pull.get("base") if isinstance(pull.get("base"), dict) else {}
        number = _value(pull.get("number"))
        change.update(
            id=number,
            url=f"{server}/{repo}/pull/{number}" if number and repo else None,
            source_branch=_value(head.get("ref")),
            target_branch=_value(base.get("ref")),
            head_sha=_sha(head.get("sha")),
        )
    elif isinstance(group, dict) or change["event"] == "merge_group":
        # The merge queue tests a temporary branch that names the pull request.
        # Its commit merges the pull request into the queue, so it is not the
        # pull request's head, and the event names neither that head nor its
        # branch. review reads the branch from the API: *queue_head_branch*.
        group = group if isinstance(group, dict) else {}
        queue = _branch(group.get("head_ref")) or _branch(os.environ.get("GITHUB_REF", ""))
        number = _value(merge_queue_pull_request(queue or ""))
        change.update(
            id=number,
            url=f"{server}/{repo}/pull/{number}" if number and repo else None,
            source_branch=_value(queue_head_branch) or queue,
            target_branch=_branch(group.get("base_ref")),
        )
    elif _env("GITHUB_HEAD_REF"):
        # A pull request job whose event payload cannot be read. GITHUB_SHA is
        # a merge commit (pull_request) or the base branch (pull_request_target),
        # so the head is not named, as pull_request_head_sha does.
        match = _PULL_REF_RE.match(os.environ.get("GITHUB_REF", "").strip())
        number = match.group(1) if match else None
        change.update(
            id=number,
            url=f"{server}/{repo}/pull/{number}" if number and repo else None,
            source_branch=_value(_ci_source_branch()),
            target_branch=_value(pull_request_base_branch()),
        )
    else:
        change.update(
            source_branch=_branch(os.environ.get("GITHUB_REF", "")),
            head_sha=_sha(os.environ.get("GITHUB_SHA")),
        )
    run_id = _env("GITHUB_RUN_ID")
    if repo and run_id:
        change["pipeline_url"] = f"{server}/{repo}/actions/runs/{run_id}"
    return change


def _gitlab() -> dict[str, Any]:
    iid = _env("CI_MERGE_REQUEST_IID")
    change: dict[str, Any] = {
        "forge": "gitlab",
        "ci": "gitlab-ci",
        # A merge request from a fork runs in the fork; its IID is the target project's.
        "repository": _env("CI_MERGE_REQUEST_PROJECT_PATH") or _env("CI_PROJECT_PATH"),
        "event": _env("CI_PIPELINE_SOURCE"),
        "pipeline_url": _env("CI_PIPELINE_URL"),
    }
    if iid:
        project_url = _env("CI_MERGE_REQUEST_PROJECT_URL") or _env("CI_PROJECT_URL")
        change.update(
            id=iid,
            url=f"{project_url.rstrip('/')}/-/merge_requests/{iid}" if project_url else None,
            source_branch=_env("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME"),
            target_branch=_env("CI_MERGE_REQUEST_TARGET_BRANCH_NAME"),
            # Merged results pipelines build a merge commit; this is the head.
            head_sha=(
                _sha(os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_SHA"))
                or _sha(os.environ.get("CI_COMMIT_SHA"))
            ),
        )
    else:
        change.update(
            source_branch=_env("CI_COMMIT_REF_NAME"),
            head_sha=_sha(os.environ.get("CI_COMMIT_SHA")),
        )
    return change


# Bitbucket Pipelines, Azure Pipelines and the Jenkins Gerrit Trigger read the
# source branch, target branch and head with the helpers review links sessions
# by, so the record names the branch and commit that were reviewed.

def _bitbucket(cwd: str) -> dict[str, Any]:
    # Bitbucket Pipelines runs only for Bitbucket Cloud repositories.
    base = "https://bitbucket.org"
    repo = _env("BITBUCKET_REPO_FULL_NAME")
    pr = _env("BITBUCKET_PR_ID")
    build = _env("BITBUCKET_BUILD_NUMBER")
    return {
        "forge": "bitbucket",
        "ci": "bitbucket-pipelines",
        "repository": repo,
        "id": pr,
        "url": f"{base}/{repo}/pull-requests/{pr}" if repo and pr else None,
        "source_branch": _value(_ci_source_branch()),
        "target_branch": pull_request_base_branch() or None,
        # A pull request pipeline abbreviates it, so git expands it.
        "head_sha": _full_sha(cwd, os.environ.get("BITBUCKET_COMMIT", "").strip()) or None,
        "event": "pull_request" if pr else None,
        "pipeline_url": f"{base}/{repo}/pipelines/results/{build}" if repo and build else None,
    }


_AZURE_FORGES = {
    "TfsGit": "azure-repos",
    "GitHub": "github",
    "GitHubEnterprise": "github",
    "Bitbucket": "bitbucket",
}


def _azure_repository(forge: str | None, uri: str) -> str | None:
    """Name the repository as its host does, as approvals are joined on.

    ``BUILD_REPOSITORY_NAME`` is ``owner/repo`` for a GitHub repository but
    only the repository's own name in Azure Repos, so the path before
    ``/_git/`` in ``BUILD_REPOSITORY_URI`` (organization and project) is
    added to it.
    """
    name = _env("BUILD_REPOSITORY_NAME")
    try:
        parts = urlsplit(uri)
    except ValueError:
        return name
    if parts.scheme not in ("http", "https"):
        return name
    if forge == "github":
        if name and "/" in name:
            return name
        path = unquote(parts.path).strip("/").removesuffix(".git")
        return _value(path) if path.count("/") == 1 else name
    if forge == "azure-repos" and "/_git/" in parts.path:
        prefix, _, repo = parts.path.partition("/_git/")
        repo = name or unquote(repo).strip("/")
        prefix = unquote(prefix).strip("/")
        return _value(f"{prefix}/{repo}" if prefix and repo else repo)
    return name


def _azure(cwd: str) -> dict[str, Any]:
    collection = (_env("SYSTEM_COLLECTIONURI") or "").rstrip("/")
    project = _env("SYSTEM_TEAMPROJECT")
    provider = _env("BUILD_REPOSITORY_PROVIDER")
    repo_uri = (_env("BUILD_REPOSITORY_URI") or "").rstrip("/")
    build = _env("BUILD_BUILDID")
    forge = _AZURE_FORGES.get(provider or "", provider.lower() if provider else None)
    # GitHub pull requests have a number; Azure Repos ones only an ID.
    pr = _env("SYSTEM_PULLREQUEST_PULLREQUESTNUMBER") if forge == "github" else None
    pr = pr or _env("SYSTEM_PULLREQUEST_PULLREQUESTID")
    in_pull_request, head = pull_request_head_sha(cwd)
    url = None
    if pr and repo_uri.startswith("https://") and forge == "github":
        url = f"{repo_uri.removesuffix('.git')}/pull/{pr}"
    elif pr and repo_uri.startswith("https://") and forge == "azure-repos":
        url = f"{repo_uri}/pullrequest/{pr}"
    return {
        "forge": forge,
        "ci": "azure-pipelines",
        "repository": _azure_repository(forge, repo_uri),
        "id": pr,
        "url": url,
        "source_branch": _value(_ci_source_branch()),
        "target_branch": pull_request_base_branch() or None,
        # A pull request build checks out a merge commit, so BUILD_SOURCEVERSION
        # is the head only outside one.
        "head_sha": (
            (head or None) if in_pull_request else _sha(os.environ.get("BUILD_SOURCEVERSION"))
        ),
        "event": _env("BUILD_REASON"),
        "pipeline_url": (
            f"{collection}/{quote(project)}/_build/results?buildId={quote(build)}"
            if collection and project and build else None
        ),
    }


def _gerrit(cwd: str) -> dict[str, Any]:
    change = _env("GERRIT_CHANGE_NUMBER")
    patchset = _env("GERRIT_PATCHSET_NUMBER")
    return {
        "forge": "gerrit",
        "ci": "jenkins" if _env("JENKINS_URL") else None,
        "repository": _env("GERRIT_PROJECT"),
        "id": f"{change},{patchset}" if change and patchset else change,
        "url": _env("GERRIT_CHANGE_URL"),
        "source_branch": None,
        "target_branch": pull_request_base_branch() or None,
        "head_sha": pull_request_head_sha(cwd)[1] or None,
        "event": _env("GERRIT_EVENT_TYPE"),
        "pipeline_url": _env("BUILD_URL"),
    }


def change_context(cwd: str = ".", *, queue_head_branch: str = "") -> dict[str, Any]:
    """Name the change under review from the CI environment.

    Reads GitHub Actions, GitLab CI, Bitbucket Pipelines, Azure Pipelines and
    the Jenkins Gerrit Trigger. Outside CI, ``forge`` is None and
    ``head_sha`` is the local ``HEAD``. In a GitHub merge queue job,
    *queue_head_branch* is the head branch of the pull request, as review
    read it; without it, the source branch is the queue's branch.
    """
    change: dict[str, Any] = dict.fromkeys(_CHANGE_KEYS)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        change.update(_github(queue_head_branch))
    elif os.environ.get("GITLAB_CI") == "true":
        change.update(_gitlab())
    elif os.environ.get("BITBUCKET_BUILD_NUMBER"):
        change.update(_bitbucket(cwd))
    elif os.environ.get("TF_BUILD", "").lower() == "true":
        change.update(_azure(cwd))
    elif os.environ.get("GERRIT_CHANGE_NUMBER"):
        change.update(_gerrit(cwd))
    else:
        change["head_sha"] = _sha(_git(cwd, "rev-parse", "HEAD"))
    return change


# ---------------------------------------------------------------------------
# Change record
# ---------------------------------------------------------------------------

def _iso(value: Any) -> str | None:
    moment = usable_time(value)
    if moment is None:
        return None
    try:
        stamp = datetime.fromtimestamp(moment, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return stamp.isoformat().replace("+00:00", "Z")


def _scrub(value: Any) -> Any:
    """Return *value* with lone surrogates escaped, so it encodes as UTF-8."""
    if isinstance(value, dict):
        return {escape_surrogates(key): _scrub(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(item) for item in value]
    return escape_surrogates(value)


def _trace_digest(meta: Any, events: Sequence[Any]) -> str | None:
    try:
        return source_trace_digest(meta, events)
    except ValueError:
        # Text that is not valid Unicode, or a NaN or infinite number, is not
        # canonical JSON. Its evidence packet cannot be built either, so there
        # is nothing to join.
        return None


def _entry(linked: LinkedSession, source: str, **fields: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "session_id": linked.session_id,
        "link": linked.link,
        "link_strength": "strong" if linked.link in _LINKED_LINKS else "weak",
        "evidence_source": source,
        "agent": None,
        "agent_version": None,
        "models": None,
        "inventory_sha256": None,
        "inventory_complete": None,
        "inventory_changed": None,
        "started_at": None,
        "ended_at": None,
        "driven_by": None,
        "tickets": None,
        "source_trace_sha256": None,
        "entire_checkpoints": None,
        "review_note": None,
    }
    entry.update(fields)
    return entry


def _setup_fields(meta: Any, events: Sequence[Any]) -> dict[str, Any]:
    """Return the models, agent version and recorded setup of a session.

    The setup is that of the latest start with a digest. ``inventory_changed``
    says whether an earlier start recorded another one.
    """
    fields: dict[str, Any] = {
        "agent_version": session_agent_version(events, meta) or None,
        "models": session_models(events),
    }
    setups = [setup for setup in recorded_setups(events) if setup_digest(setup)]
    if setups:
        fields.update(
            inventory_sha256=setup_digest(setups[-1]),
            inventory_complete=setups[-1].get("complete") is True,
            inventory_changed=setup_changed(setups),
        )
    return fields


def session_entries(
    report: ReviewReport,
    store: TraceStore,
    entire: Mapping[str, ImportedSession] | None = None,
) -> list[dict[str, Any]]:
    """Describe each linked session for the change record.

    A session is described from the metadata and events its findings were
    assessed from, so events a running agent appends later do not change its
    digest. *store* is read only for a session the report does not hold, so
    call it while *store* holds the report's sessions. *entire* maps a
    session read from Entire checkpoints to what was read. A session from a
    review note is described from the note, so *store* is not read for it.
    """
    note = report.note
    if note is not None and note.state == "used" and note.note is not None:
        listed = {item["session_id"]: item for item in note.note["sessions"]}
        entries = []
        for linked in report.sessions:
            item = listed.get(linked.session_id, {})
            entries.append(_entry(linked, "review_note", review_note={
                "commit": note.commit or None,
                "match": note.match or None,
                "event_count": item.get("event_count"),
                "events_sha256": item.get("events_sha256"),
                "chain": item.get("chain"),
            }))
        return entries
    entire = entire or {}
    entries = []
    for linked in report.sessions:
        meta, events = report.assessed.get(linked.session_id) or (
            store.load_meta(linked.session_id), store.load_events(linked.session_id),
        )
        identifier, confidence = session_engineer_attribution(meta)
        from_entire = linked.link == "entire_checkpoint"
        imported = entire.get(linked.session_id) if from_entire else None
        # An undated checkpoint is stored at the time it was read, which
        # changes on every run, so its times and digest are not written.
        undated = imported is not None and imported.undated
        entries.append(_entry(
            linked,
            "entire_checkpoint" if from_entire else "trace",
            agent=meta.agent_name or None,
            **_setup_fields(meta, events),
            started_at=None if undated else _iso(meta.started_at),
            ended_at=None if undated else _iso(meta.ended_at),
            driven_by=identifier if confidence == "explicit" else None,
            # A checkpoint does not hold tickets.
            tickets=None if from_entire else recorded_tickets(meta.tickets),
            source_trace_sha256=None if undated else _trace_digest(meta, events),
            entire_checkpoints=(
                list(imported.checkpoint_ids if imported else ()) if from_entire else None
            ),
        ))
    return entries


# ---------------------------------------------------------------------------
# Approvals, read from the GitHub API with --approvals
# ---------------------------------------------------------------------------

class _Unexpected(Exception):
    """The GitHub API answered with something other than what it documents."""


def _login(account: Any) -> str | None:
    """Return the login of a GitHub user object, or None when it is not a valid one."""
    if not isinstance(account, dict) or not isinstance(account.get("login"), str):
        return None
    login = account["login"]
    name = login.removesuffix(_BOT_SUFFIX) if account.get("type") == _BOT_TYPE else login
    return login if _LOGIN_RE.fullmatch(name) else None


def _moment(value: Any) -> float | None:
    """Return an API time such as ``2026-01-02T03:04:05Z`` in Unix seconds, or None."""
    try:
        parsed = _parse_timestamp(value)
        return usable_time(parsed.timestamp()) if parsed else None
    except (OverflowError, OSError, ValueError):
        return None


def _account_type(account: Any) -> str | None:
    kind = account.get("type") if isinstance(account, dict) else None
    return kind if isinstance(kind, str) and _ACCOUNT_TYPE_RE.fullmatch(kind) else None


def _github_pages(
    url: str, token: str, pages: int, opener: Callable[..., Any] | None,
) -> tuple[list[Any], bool]:
    """Return the items on the first *pages* pages of a GitHub list, and whether more may follow."""
    items: list[Any] = []
    for page in range(1, pages + 1):
        chunk = _request_json("GET", f"{url}&page={page}", token, platform="github", opener=opener)
        if not isinstance(chunk, list):
            raise _Unexpected("a page of reviews or commits is not a list")
        items.extend(chunk)
        if len(chunk) < _PAGE_SIZE:
            return items, False
    return items, True


def _unread(reason: str, detail: str = "") -> dict[str, Any]:
    return {"reason": reason, "detail": detail or APPROVAL_REASONS[reason]}


def _time_of(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        return when.astimezone(timezone.utc) if when.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _minutes(
    pull: dict, timeline: list | None, committed: datetime | None, submitted: datetime,
) -> int | None:
    if timeline is None or committed is None:
        return None
    ready = _time_of(pull.get("created_at"))
    # Use the last transition as of this approval, not the current draft flag.
    transitions = []
    for event in timeline:
        if not isinstance(event, dict) or not isinstance(event.get("event"), str):
            return None
        kind = event.get("event")
        if kind in ("ready_for_review", "converted_to_draft"):
            when = _time_of(event.get("created_at"))
            if when is None:
                return None
            transitions.append((when, kind))
    transitions.sort(key=lambda item: item[0])
    # A first transition to ready means the PR opened as a draft.
    if (transitions and transitions[0][1] == "ready_for_review") or (not transitions and pull.get("draft")):
        ready = None
    for when, kind in transitions:
        if when > submitted:
            break
        ready = when if kind == "ready_for_review" else None
    if ready is None or submitted < max(ready, committed):
        return None
    return int((submitted - max(ready, committed)).total_seconds() // 60)


def _is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _lines_changed(diff: dict) -> int | None:
    added, removed = diff.get("additions"), diff.get("deletions")
    return added + removed if _is_count(added) and _is_count(removed) else None


def _activity(
    login: str, sha: str, submitted: datetime, reviews: list, comments: list | None,
    dismissed: Mapping[int, str],
) -> tuple[int | None, bool | None]:
    """Count public, submitted feedback only, including the approval itself."""
    count, complete = 0, comments is not None
    earlier = False if sha else None
    submitted_reviews = {}
    for review in reviews:
        if not isinstance(review, dict) or (_login(review.get("user")) or "").lower() != login:
            continue
        when = _time_of(review.get("submitted_at"))
        if _is_count(review.get("id")):
            submitted_reviews[review["id"]] = when
        if when is None or when > submitted:
            continue
        body = review.get("body")
        if isinstance(body, str) and body.strip():
            count += 1
        other = _sha(review.get("commit_id"))
        state = review.get("state")
        if state == "DISMISSED" and when < submitted and (not other or other.lower() != sha):
            state = dismissed.get(review["id"]) if _is_count(review.get("id")) else None
            if state not in ("APPROVED", "COMMENTED", "CHANGES_REQUESTED") and not earlier:
                earlier = None
        if when < submitted and state in ("COMMENTED", "CHANGES_REQUESTED"):
            if other and sha and other.lower() != sha:
                earlier = True
            elif not other and not earlier:
                earlier = None
    for comment in comments or ():
        if not isinstance(comment, dict):
            complete = False
            continue
        if (_login(comment.get("user")) or "").lower() != login:
            continue
        # A pending review can have inline comments written before approval
        # but published later. Count them only once the review is submitted.
        review_id = comment.get("pull_request_review_id")
        if _is_count(review_id) and review_id in submitted_reviews:
            published = submitted_reviews[review_id]
            if published is None or published > submitted:
                continue
        when = _time_of(comment.get("created_at"))
        if when is None:
            complete = False
        elif when <= submitted:
            count += 1
            original = _sha(comment.get("original_commit_id"))
            if original and sha and original.lower() != sha and when < submitted:
                earlier = True
    return count if complete else None, earlier


def _approval_facts(
    decisions: dict, approved: dict[str, datetime], reviews: list, commits: list,
    pull: dict, head: str, repo_url: str, number: str, token: str, opener: Callable | None,
) -> None:
    """Enrich the final approvals only. Missing optional evidence never loses a decision."""
    if not approved:
        return
    errors = (_Unexpected, PRCommentError, OSError, ValueError, http.client.HTTPException, RecursionError)

    stopped = False

    def stop_on_limit(error: BaseException) -> None:
        nonlocal stopped
        cause = error.__cause__ if isinstance(error, PRCommentError) else error
        if isinstance(cause, HTTPError):
            stopped = cause.code in (403, 429)
        elif isinstance(cause, URLError):
            stopped = isinstance(cause.reason, TimeoutError)
        else:
            stopped = isinstance(cause, TimeoutError)

    def pages(path: str) -> list | None:
        if stopped:
            return None
        try:
            rows, more = _github_pages(
                f"{repo_url}/{path}?per_page={_PAGE_SIZE}", token, _REVIEW_PAGES, opener,
            )
            return None if more else rows
        except errors as exc:
            stop_on_limit(exc)
            return None

    timeline = pages(f"issues/{number}/timeline")
    comments = pages(f"pulls/{number}/comments")
    dismissed = {}
    for event in timeline or ():
        if not isinstance(event, dict) or event.get("event") != "review_dismissed":
            continue
        row = event.get("dismissed_review")
        if isinstance(row, dict) and _is_count(row.get("review_id")) and isinstance(row.get("state"), str):
            dismissed[row["review_id"]] = row["state"].upper()
    dates = {}
    for row in commits:
        if isinstance(row, dict) and isinstance(row.get("commit"), dict):
            committer = row["commit"].get("committer")
            if isinstance(committer, dict) and _sha(row.get("sha")):
                dates[row["sha"].lower()] = _time_of(committer.get("date"))

    # The pull totals describe only its current head. Bound and share historical
    # comparisons across reviewers. GitHub caps the comparison at 300 files.
    base = _sha(pull["base"].get("sha")) if isinstance(pull.get("base"), dict) else None
    sizes = {}
    changed = pull.get("changed_files")
    sizes[head.lower()] = (_lines_changed(pull), changed if _is_count(changed) else None)
    for login, submitted in approved.items():
        decision = decisions[login]
        sha = (decision["commit_id"] or "").lower()
        if not stopped and sha and base and sha not in sizes and len(sizes) <= 10:
            sizes[sha] = (None, None)
            try:
                diff = _request_json("GET", f"{repo_url}/compare/{base}...{sha}?per_page=1",
                                     token, platform="github", opener=opener)
            except errors as exc:
                stop_on_limit(exc)
                diff = None
            files = diff.get("files") if isinstance(diff, dict) else None
            if isinstance(files, list) and len(files) < 300:
                lines = [_lines_changed(f) if isinstance(f, dict) else None for f in files]
                sizes[sha] = (sum(lines) if None not in lines else None, len(files))
        lines, files_changed = sizes.get(sha, (None, None))
        count, earlier = _activity(login, sha, submitted, reviews, comments, dismissed)
        decision["facts"] = {
            "minutes_to_approve": _minutes(pull, timeline, dates.get(sha), submitted),
            "lines_changed": lines,
            "files_changed": files_changed,
            "comments": count,
            "earlier_reviews": earlier,
        }


def read_github_approvals(
    change: Mapping[str, Any], *, opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Read the reviews and commits of the GitHub pull request *change* names.

    Returns the pull request's author and its head SHA on GitHub now, each
    reviewer's latest review in a deciding state (``APPROVED``,
    ``CHANGES_REQUESTED`` or ``DISMISSED``; a comment never changes it), when
    each approval was submitted, also those that are not the latest, the
    logins that authored or committed its commits, and whether a list had
    more than was read. When a bot opened the pull request, also returns its
    non-bot assignees, the logins its commits' ``Co-authored-by`` trailers may
    name, and the GitHub accounts those trailers name by noreply address,
    other than accounts GitHub reports as bots on the pull request. Commit
    messages, trailer names and emails are not returned. For timed approvals,
    optional facts summarize the approved diff, elapsed time and feedback.
    Neither review nor comment text is returned.

    When nothing can be read, returns ``reason``, a key of
    :data:`APPROVAL_REASONS`, and ``detail`` for one warning line, which
    holds neither the token nor a response body. An error other than an HTTP
    or network one is named only by its type, since a header error repeats
    the header and so the token. Every value is checked: an entry whose login
    is not valid is skipped, a SHA that is not valid is None, and a response
    of the wrong shape means nothing was read.
    """
    if change.get("forge") != "github":
        return _unread("not_github")
    repository, number = change.get("repository"), change.get("id")
    if not number:
        return _unread("no_pull_request")
    if not (
        isinstance(repository, str) and _valid_project(repository, "github")
        and all(part.strip(".") for part in repository.split("/"))
        and isinstance(number, str) and _PULL_NUMBER_RE.fullmatch(number)
    ):
        return _unread("invalid_change")
    token = _platform_token("github")[0]
    if not token:
        return _unread("no_token")
    if not printable_ascii(token):
        return _unread("invalid_token")
    try:
        api = _validate_api_url(os.environ.get("GITHUB_API_URL", "") or DEFAULT_GITHUB_API_URL)
        pull_url = f"{api}/repos/{repository}/pulls/{number}"
        pull = _request_json("GET", pull_url, token, platform="github", opener=opener)
        if not isinstance(pull, dict):
            raise _Unexpected("the pull request is not an object")
        head = pull.get("head")
        author = _login(pull.get("user"))
        head_sha = _sha(head.get("sha")) if isinstance(head, dict) else None
        if author is None or head_sha is None:
            raise _Unexpected("the pull request has no valid author or head")
        reviews, more_reviews = _github_pages(
            f"{pull_url}/reviews?per_page={_PAGE_SIZE}", token, _REVIEW_PAGES, opener,
        )
        commits, more_commits = _github_pages(
            f"{pull_url}/commits?per_page={_PAGE_SIZE}", token, _COMMIT_PAGES, opener,
        )
    except _Unexpected as exc:
        return _unread("unreadable", f"GitHub API returned an unexpected response: {exc}")
    except PRCommentError as exc:
        return _unread("unreadable", inert(exc))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return _unread("unreadable", f"GitHub API request failed: {post_error_detail(exc)}")
    decisions: dict[str, dict[str, Any]] = {}
    approved: dict[str, datetime] = {}
    submitted: list[tuple[str, float]] = []
    # GitHub lists reviews oldest first, so a later one replaces an earlier one.
    for review in reviews:
        if not isinstance(review, dict) or review.get("state") not in _DECISIVE_STATES:
            continue
        reviewer = _login(review.get("user"))
        if reviewer is None:
            continue
        at = _moment(review.get("submitted_at"))
        # A dismissed review was an approval or asked for changes. Which one is not known.
        if at is not None and review["state"] != "CHANGES_REQUESTED":
            submitted.append((reviewer.lower(), at))
        decisions[reviewer.lower()] = {
            "reviewer": reviewer,
            "reviewer_type": _account_type(review.get("user")),
            "state": review["state"],
            "commit_id": _sha(review.get("commit_id")),
            "submitted_at": at,
        }
        approved_at = _time_of(review.get("submitted_at"))
        if review["state"] == "APPROVED" and approved_at is not None:
            approved[reviewer.lower()] = approved_at
        else:
            approved.pop(reviewer.lower(), None)
    _approval_facts(decisions, approved, reviews, commits, pull, head_sha,
                    f"{api}/repos/{repository}", number, token, opener)
    bot_author = _account_type(pull["user"]) == _BOT_TYPE
    # Every account GitHub reports as a bot, so a trailer naming one is not a person.
    agents = {_account_name(author)} | {
        _account_name(item["reviewer"]) for item in decisions.values()
        if item["reviewer_type"] == _BOT_TYPE
    }
    assignees = set()
    if bot_author and isinstance(pull.get("assignees"), list):
        for account in pull["assignees"]:
            login = _login(account)
            if login and _account_type(account) == _BOT_TYPE:
                agents.add(_account_name(login))
            elif login:
                assignees.add(login.lower())
    coauthors, noreply = set(), set()
    authors: dict[str, str] = {}
    for commit in commits:
        if not isinstance(commit, dict):
            continue
        if bot_author and isinstance(commit.get("commit"), dict):
            for identity in _coauthor_identities(commit["commit"].get("message")):
                login = _operator_login(identity)
                if _LOGIN_RE.fullmatch(login):
                    coauthors.add(login)
                account = _noreply_login(identity)
                if account is not None:
                    noreply.add(account)
        for role in ("author", "committer"):
            login = _login(commit.get(role))
            if login is not None and login.lower() != _WEB_COMMITTER:
                authors.setdefault(login.lower(), login)
                if _account_type(commit.get(role)) == _BOT_TYPE:
                    agents.add(_account_name(login))
    count = pull.get("commits")
    unlisted = isinstance(count, int) and not isinstance(count, bool) and count > len(commits)
    return {
        "author": author,
        "bot_author": bot_author,
        "assignees": sorted(assignees),
        "coauthors": sorted(coauthors),
        # An agent often credits itself in a trailer, so a bot's account does
        # not show who asked for the change.
        "named_coauthors": sorted(noreply - agents),
        "head_sha": head_sha,
        "decisions": [decisions[key] for key in sorted(decisions)],
        "submitted": submitted,
        "commit_authors": [authors[key] for key in sorted(authors)],
        "truncated": more_reviews or more_commits or unlisted,
    }


def _account_name(login: str) -> str:
    """Return *login* in lower case without a bot's ``[bot]`` suffix."""
    return login.lower().removesuffix(_BOT_SUFFIX)


def _operator_login(identity: str) -> str:
    """Return the GitHub login *identity* may name, in lower case.

    A login is returned as is. An email gives its local part, or the login in
    GitHub's noreply form ``ID+login``. A name, or an email in another form,
    does not give the person's login, so a non-match is not proof of a
    different person.
    """
    text = identity.strip().lower()
    local, at, _domain = text.rpartition("@")
    if not at:
        return text
    prefix, plus, name = local.partition("+")
    return name if plus and re.fullmatch(r"[0-9]+", prefix) else local


def _noreply_login(identity: str) -> str | None:
    """Return the login a GitHub noreply address names, or None for any other text.

    A noreply address names a GitHub account by its form, so unlike the local
    part of another email it is not a guess at one.
    """
    _local, at, domain = identity.strip().lower().rpartition("@")
    if not at or domain != _NOREPLY_DOMAIN:
        return None
    login = _operator_login(identity)
    return login if _LOGIN_RE.fullmatch(login) else None


def _coauthor_identities(message: Any) -> list[str]:
    """Return the login or email of each ``Co-authored-by`` trailer, without its name."""
    identities: list[str] = []
    if not isinstance(message, str):
        return identities
    for line in final_trailer_block(message):
        key, _, value = line.partition(":")
        if key.lower() != "co-authored-by":
            continue
        value = value.strip()
        match = re.fullmatch(r"[^<>]*<([^<>]+)>", value)
        identity = match[1] if match else value
        if re.fullmatch(r"[^<>\s@]+(?:@[^<>\s@]+)?", identity):
            identities.append(identity)
    return identities


def _session_approvals(
    submitted: Sequence[tuple[str, float]],
    join_on: Mapping[str, Any],
    sessions: Sequence[Mapping[str, Any]],
    actions: Sequence[Mapping[str, Any]],
) -> tuple[set[tuple[str, float]], int]:
    """Return those of the *submitted* reviews that a tool call of a session sent.

    A call names neither the account nor the commit, so the review is found by
    time: of those submitted between the call and its result, the one closest
    to the result. Also return how many calls had more than one to choose
    from. *actions* are Stewardship's ``forge_actions``.
    """
    # The calls of an undated Entire checkpoint carry the time it was read.
    undated = {
        session["session_id"] for session in sessions
        if session["evidence_source"] == "entire_checkpoint" and session["started_at"] is None
    }
    calls = set()
    for action in actions:
        start, end = usable_time(action["timestamp"]), usable_time(action["result_timestamp"])
        if (
            (action["action"], action["forge"]) != ("approve", "github")
            or action["result"] == "failed" or start is None or action["session_id"] in undated
        ):
            continue
        # A call that names no pull request, or only its number, may be for this one.
        if any(
            named and named.lower() != str(join_on[key]).lower()
            for named, key in ((action["repository"], "repository"), (action["number"], "change_id"))
        ):
            continue
        calls.add((start, start if end is None else end))
    found, unsure = set(), 0
    for start, end in calls:
        near = [
            (abs(at - end), at, login) for login, at in submitted
            if start - _CLOCK_DIFFERENCE <= at <= end + _CLOCK_DIFFERENCE
        ]
        if near:
            _, at, login = min(near)
            found.add((login, at))
        unsure += len(near) > 1
    return found, unsure


def _approval(
    join_on: dict[str, Any],
    read: Mapping[str, Any] | None,
    sessions: Sequence[Mapping[str, Any]],
    by_session: Collection[tuple[str, float]],
) -> dict[str, Any]:
    """Return the change record's approval block from what --approvals read.

    Approvals are compared with the head the record describes,
    ``join_on["head_sha"]``, so they are the approvals of the commit the
    findings are about. Only when the record names no head, as in a merge
    queue, are they compared with the head GitHub reports now. *by_session*
    comes from :func:`_session_approvals`.
    """
    if read is None:
        return {"recorded": False, "join_on": join_on}
    if "reason" in read:
        return {"recorded": False, "source": "github", "reason": read["reason"], "join_on": join_on}
    reviewed = join_on["head_sha"] or read["head_sha"]
    head, author = reviewed.lower(), read["author"].lower()
    committers = {login.lower() for login in read["commit_authors"]}
    bot_author = bool(read.get("bot_author"))
    assignees = set(read.get("assignees", ()))
    coauthors = set(read.get("coauthors", ()))
    operators = {
        _operator_login(s["driven_by"]) for s in sessions if isinstance(s.get("driven_by"), str)
    }
    approvals, changes_requested = [], []
    for decision in read["decisions"]:
        reviewer = decision["reviewer"]
        login = reviewer.lower()
        on_head = (decision["commit_id"] or "").lower() == head
        if decision["state"] == "APPROVED":
            approval = {
                "reviewer": reviewer,
                "reviewer_type": decision["reviewer_type"],
                "commit_id": decision["commit_id"],
                "on_head": on_head,
                "is_author": login == author,
                "authored_commits": login in committers,
                "matches_operator": login in operators,
            }
            if sessions:
                approval["submitted_by_session"] = (login, decision.get("submitted_at")) in by_session
            if bot_author:
                approval["is_assignee"] = login in assignees
                approval["is_coauthor"] = login in coauthors
            approval.update(decision.get("facts", {}))
            approvals.append(approval)
        elif decision["state"] == "CHANGES_REQUESTED":
            changes_requested.append(
                {"reviewer": reviewer, "commit_id": decision["commit_id"], "on_head": on_head}
            )
    on_head = [item for item in approvals if item["on_head"]]
    # A bot approves for whoever set it up, so its approval is never independent.
    if any(
        item["reviewer_type"] != _BOT_TYPE and not any(item.get(key) for key in _NOT_INDEPENDENT)
        for item in on_head
    ):
        # Without a sign of who asked the bot for the change, they may be the approver.
        named = assignees or read.get("named_coauthors") or any(
            _LOGIN_RE.fullmatch(operator) for operator in operators
        )
        independent = "unknown" if bot_author and not named else "yes"
    else:
        independent = "no" if on_head else "none"
    return {
        "recorded": True,
        "source": "github",
        "author": read["author"],
        "head_sha": reviewed,
        "approvals": approvals,
        "changes_requested": changes_requested,
        "commit_authors": list(read["commit_authors"]),
        "independent": independent,
        "truncated": bool(read["truncated"]),
        "join_on": join_on,
    }


_MAX_APPROVAL_BYTES = 4 * 1024 * 1024


def _open_record(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def approval_summary(path: str, change: Mapping[str, Any]) -> str:
    """Render only facts on this head from the action's existing record."""
    try:
        with open(path, "rb", opener=_open_record) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return ""
            data = handle.read(_MAX_APPROVAL_BYTES + 1)
        if len(data) > _MAX_APPROVAL_BYTES:
            return ""
        record = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return ""
    if not isinstance(record, dict) or record.get("schema") != CHANGE_RECORD_SCHEMA:
        return ""
    block, source = record.get("approval"), record.get("change")
    if not isinstance(block, dict) or not isinstance(source, dict) or not block.get("recorded"):
        return ""
    if change.get("forge") != "github" or not change.get("id") or not change.get("repository"):
        return ""
    if any(source.get(key) != change.get(key) for key in ("forge", "repository", "id", "head_sha")):
        return ""
    head = _sha(block.get("head_sha"))
    if not head or (change.get("head_sha") or head) != head:
        return ""
    if not isinstance(block.get("approvals"), list):
        return ""

    def number(value: Any) -> str:
        return str(value) if _is_count(value) else "unknown"

    rows = []
    for item in block["approvals"]:
        if not isinstance(item, dict) or item.get("on_head") is not True:
            continue
        login = _login({"login": item.get("reviewer"), "type": item.get("reviewer_type")})
        if not login or (_sha(item.get("commit_id")) or "").lower() != head.lower():
            continue
        if "minutes_to_approve" not in item:
            continue
        values = [number(item.get(k)) for k in ("minutes_to_approve", "lines_changed", "files_changed", "comments")]
        earlier = item.get("earlier_reviews")
        values.append("yes" if earlier is True else "no" if earlier is False else "unknown")
        rows.append(f"| `{login}` | " + " | ".join(values) + " |")
    if not rows:
        return ""
    return "\n".join([
        "### Approvals on the reviewed head", "",
        "| Reviewer | Minutes to approve | Lines changed | Files changed | Comments | Earlier reviews |",
        "| --- | ---: | ---: | ---: | ---: | --- |", *rows,
    ])


def _approval_limits(
    approval: Mapping[str, Any], sessions: list[dict[str, Any]], github_head: str | None,
    unsure_calls: int = 0,
) -> list[str]:
    reason = approval.get("reason")
    if not approval["recorded"] and reason is None:
        return ["Approval is not recorded here. The forge holds it: join on approval.join_on."]
    if not approval["recorded"]:
        return [
            f"Approval could not be read ({reason}): {APPROVAL_REASONS.get(reason, reason)}. "
            "The forge holds it: join on approval.join_on."
        ]
    limits = [
        "Approvals were read from GitHub when the record was written and can change later. "
        "The forge holds the current state: join on approval.join_on.",
        "An approver matches a session operator only when driven_by is the approver's login, "
        "or an email whose local part is the login or GitHub's noreply form (ID+login). "
        "driven_by can be an email or a name, so a different format is a non-match, "
        "not proof of a different person.",
    ]
    if any("minutes_to_approve" in item for item in approval["approvals"]):
        limits.append(
            "The committer date is set by whoever made the commit and may precede the push. "
            "The reviewer may have had less time."
        )
    if approval["independent"] == "unknown":
        limits.append(
            "A bot opened the pull request, and no human assignee, Co-authored-by trailer "
            "with a person's GitHub noreply address, or session driven_by that could be a "
            "login was found, so the person who asked for the change may have approved it."
        )
    reviewed = approval["head_sha"]
    if github_head is not None and github_head.lower() != reviewed.lower():
        limits.append(
            "The pull request's head on GitHub has moved on from the reviewed head "
            f"{reviewed[:12]} to {github_head[:12]}. Approvals are compared with "
            f"{reviewed[:12]}, so an approval of {github_head[:12]} is not on_head."
        )
    unattributed = sum(session["driven_by"] is None for session in sessions)
    if unattributed:
        limits.append(
            f"{unattributed} session(s) have no driven_by, so their operator was not "
            "compared with the approvers."
        )
    bots = sum(item["reviewer_type"] == _BOT_TYPE for item in approval["approvals"])
    if bots:
        limits.append(
            f"{bots} approval(s) are from accounts GitHub reports as bots. They are listed "
            "but do not count as independent."
        )
    submitted = sum(item.get("submitted_by_session", False) for item in approval["approvals"])
    if submitted:
        limits.append(
            f"{submitted} approval(s) were submitted by a tool call of a linked session, going "
            "by the time of the call. They are listed but do not count as independent."
        )
    if unsure_calls:
        limits.append(
            f"{unsure_calls} tool call(s) that approved had more than one review in their time, "
            "so the approval marked for them may be another one."
        )
    notes = sum(session["evidence_source"] == "review_note" for session in sessions)
    if notes:
        limits.append(
            f"{notes} session(s) come from a review note, which does not list their tool calls, "
            "so an approval that one of them submitted is not marked."
        )
    if approval["truncated"]:
        limits.append(
            "GitHub listed more reviews or commits than were read, so the approvals and "
            "commit authors may be incomplete."
        )
    return limits


def _limits(
    change: dict[str, Any],
    sessions: list[dict[str, Any]],
    refused: Sequence[LinkedSession],
    approval: Mapping[str, Any],
    github_head: str | None = None,
    *, unsure_calls: int = 0,
    reads_ci: bool = False,
    signatures: Sequence[CheckpointSignature] = (),
) -> list[str]:
    states = {item.checkpoint_id: item.state for item in signatures}
    limits = [
        *_approval_limits(approval, sessions, github_head, unsure_calls),
        "CI check runs and statuses on the head commit were read once, into "
        "evidence.testing.facts.crosscheck.ci. The pipeline record holds them in full."
        if reads_ci else "CI results are not read. The pipeline record holds them.",
        "Findings come from captured session evidence. Prompt text and command strings "
        "are not written.",
    ]
    if change["forge"] is None:
        limits.append("No CI system was detected, so the change and pipeline are not named.")
    if change["ci"] == "github-actions" and change["event"] == "merge_group":
        limits.append(
            "The merge queue tests a temporary merge commit and does not name the pull "
            "request's head, so head_sha is not recorded. Join on the pull request ID."
        )
        if merge_queue_pull_request(change["source_branch"] or "") is not None:
            limits.append(
                "The pull request's head branch was not read, so source_branch is the "
                "merge queue's branch."
            )
    elif change["forge"] is not None and change["head_sha"] is None:
        limits.append(
            "The CI environment does not name the change's head commit, so head_sha is "
            "null. Join on the change ID."
        )
    if not sessions:
        limits.append("No agent session was linked. That does not show that no agent took part.")
    if refused:
        limits.append(
            f"--strict-links refused {len(refused)} weakly linked session(s), listed in "
            "agent_involvement.refused_sessions. Their evidence is not assessed here."
        )
    for session in sessions:
        name = session["session_id"]
        if session["link_strength"] == "weak":
            limits.append(
                f"Session {name} was linked by {LINK_LABELS.get(session['link'], session['link'])}. "
                "Confirm it belongs to this change."
            )
        if session["evidence_source"] == "review_note":
            limits.append(
                f"Session {name} comes from a review note. The author's machine computed its "
                "findings, and the note is author-reported and unsigned."
            )
        elif session["evidence_source"] == "entire_checkpoint":
            checked = [
                f"checkpoint {cid} is {states[cid]}"
                for cid in session["entire_checkpoints"] or () if cid in states
            ]
            limits.append(
                f"Session {name} was read from an Entire checkpoint the author pushed. "
                "The checkpoint is the author's own record. "
                + (
                    "Its signature shows who wrote it, not that it is true: "
                    + ", ".join(checked) + "."
                    if checked else "agent-trace did not check its signature."
                )
            )
        if session.get("inventory_complete") is False:
            limits.append(
                f"Part of session {name}'s setup could not be read when it started, so "
                "inventory_sha256 does not cover all of it."
            )
        if session.get("inventory_changed"):
            limits.append(
                f"Session {name} was started more than once, with different setups. "
                "inventory_sha256 is the setup of the latest start."
            )
    for session in sessions:
        if session["evidence_source"] == "review_note" or session["source_trace_sha256"]:
            continue
        if session["evidence_source"] == "entire_checkpoint" and session["started_at"] is None:
            # A dated checkpoint session always has a start; see session_entries.
            limits.append(
                f"Session {session['session_id']} has no start, end or source trace digest: "
                "its Entire checkpoint carries no timestamps."
            )
        else:
            limits.append(
                f"Session {session['session_id']} has no source trace digest: its trace "
                "holds text that is not valid Unicode or a number that is not valid JSON."
            )
    unattributed = sum(session["driven_by"] is None for session in sessions)
    if unattributed:
        limits.append(
            f"Who drove {unattributed} session(s) is not recorded. Only explicit "
            "attribution (actor, engineer, user or git author) is written, never an "
            "OS user or host name."
        )
    return limits


def build_change_record(
    report: ReviewReport,
    sessions: Sequence[dict[str, Any]],
    *,
    change: dict[str, Any] | None = None,
    approvals: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the change record for *report*. It never holds prompt text.

    *sessions* comes from :func:`session_entries`. *approvals* comes from
    :func:`read_github_approvals`; without it, approval is not recorded.
    """
    change = change_context() if change is None else change
    sessions = [dict(session) for session in sessions]
    evidence = {}
    dependencies = None
    network = None
    actions: Sequence[Mapping[str, Any]] = ()
    for finding in report.findings:
        section, question = CHANGE_SECTIONS[finding.name]
        facts = dict(finding.facts)
        if finding.name == "scope":
            dependencies = facts.pop("dependencies", None)
            network = facts.pop("network", None)
        elif finding.name == "stewardship":
            actions = facts.get("forge_actions", ())
        evidence[section] = {
            "finding": finding.name,
            "question": question,
            "status": finding.status,
            "confidence": finding.confidence,
            "fails_gate": report.threshold.fails(finding),
            "source": finding.source,
            "detail": finding.detail,
            "facts": facts,
        }
    gate: dict[str, Any] = {
        "result": "pass" if report.passed else "fail",
        "review_result": "pass" if report.review_passed else "fail",
        "exit_code": report.exit_code,
        "threshold": report.threshold.to_dict(),
        "failing": [finding.name for finding in report.failing],
    }
    if report.artifacts is not None:
        gate["artifacts"] = report.artifacts.to_dict()
    if report.disclosure is not None:
        gate["disclosure"] = report.disclosure.to_dict()
    join_on = {
        "forge": change["forge"],
        "repository": change["repository"],
        "change_id": change["id"],
        "head_sha": change["head_sha"],
    }
    by_session, unsure_calls = _session_approvals(
        (approvals or {}).get("submitted", ()), join_on, sessions, actions,
    )
    approval = _approval(join_on, approvals, sessions, by_session)
    record: dict[str, Any] = {
        "schema": CHANGE_RECORD_SCHEMA,
        "generated_by": {"tool": "agent-strace", "version": __version__, "command": "review"},
        "change": change,
        "agent_involvement": {
            "linked_branch": report.branch or None,
            "evidence": report.evidence,
            "sessions": sessions,
            "strict_links": report.strict_links,
            "refused_sessions": [
                {"session_id": linked.session_id, "link": linked.link}
                for linked in report.refused
            ],
        },
        "evidence": evidence,
        "dependencies": dependencies,
        "network": network,
        "approval": approval,
        "gate": gate,
        "maps_to": {
            "criteria": [dict(item) for item in MAPS_TO],
            "note": "Evidence toward these change-management criteria. "
                    "Not an attestation that they are met.",
        },
        "limits": _limits(
            change, sessions, report.refused, approval,
            approvals.get("head_sha") if approvals is not None else None,
            unsure_calls=unsure_calls,
            reads_ci=report_reads_ci(report),
            signatures=report.checkpoint_signatures,
        ),
        "integrity": {
            "algorithm": "sha256",
            "source_trace_digest_scope": (
                "canonical session metadata and decoded ordered source events; "
                "equals source_trace_sha256 in the session's evidence packet manifest"
            ),
            "record_digest_scope": "canonical record with integrity.record_sha256 omitted",
        },
    }
    if report.delegated_reviews and change["forge"] == "github":
        reviews = for_pull_request(
            report.delegated_reviews, change["repository"], change["id"], change["head_sha"],
        )
        if reviews:
            record["delegated_reviews"] = reviews
    record = _scrub(record)
    record["integrity"]["record_sha256"] = canonical_digest(record)
    return record


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class GateOutputError(Exception):
    """A merge-gate file cannot be rendered or written. The message names the flag."""


def add_gate_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the merge-gate file flags to the ``review`` parser."""
    parser.add_argument(
        "--junit", default="", metavar="FILE",
        help="also write the review as JUnit XML, for CI test reports and merge checks",
    )
    parser.add_argument(
        "--change-record", default="", metavar="FILE",
        help="also write a JSON change record of the pull request, for change-management evidence",
    )
    parser.add_argument(
        "--approvals", action="store_true",
        help="with --change-record, read the GitHub pull request's approvals into the record",
    )


def _ignores_case(directory: str) -> bool:
    """Return True when names in *directory* that differ only in case name one file."""
    try:
        handle, probe = tempfile.mkstemp(dir=directory, prefix=".agent-strace-case-")
    except OSError:
        # Nothing can be written there, so staging the file will say why.
        return False
    os.close(handle)
    try:
        head, name = os.path.split(probe)
        return os.path.samefile(probe, os.path.join(head, name.swapcase()))
    except OSError:
        return False
    finally:
        discard_staged(probe)


def _same_file(first: str, second: str) -> bool:
    """Return True when *first* and *second* name one file, or will once written."""
    first, second = os.path.realpath(first), os.path.realpath(second)
    if os.path.normcase(first) == os.path.normcase(second):
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        pass
    if os.path.lexists(first) or os.path.lexists(second):
        # Had they been one file, the other name would have found it.
        return False
    if first.casefold() != second.casefold():
        return False
    # Neither is there yet and the names differ only in case, so they name
    # one file exactly when the file system ignores case. Ask the deepest
    # directory they share that exists: a new directory keeps its parent's rule.
    try:
        directory = os.path.commonpath([first, second])
    except ValueError:
        return False
    while not os.path.isdir(directory) and os.path.dirname(directory) != directory:
        directory = os.path.dirname(directory)
    return _ignores_case(directory)


def _refuse_non_regular(path: str) -> None:
    """Raise ValueError when *path* is there but is not a regular file, such as a directory."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return
    if not stat.S_ISREG(mode):
        raise ValueError(f"not a regular file: {path}")


def _keep_copy(path: str) -> str | None:
    """Copy the file at *path* to a new hidden sibling and return its name, or None."""
    if not os.path.lexists(path):
        return None
    directory, name = os.path.split(os.path.abspath(path))
    handle, previous = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=".previous")
    os.close(handle)
    try:
        shutil.copyfile(path, previous)
        shutil.copymode(path, previous)
    except BaseException:
        discard_staged(previous)
        raise
    return previous


def _put_back(done: Sequence[tuple[str, str | None]]) -> list[str]:
    """Undo *done*: give each path its previous file back, or remove the new one.

    Return the names of previous files that could not be put back. They are
    kept, not removed.
    """
    kept = []
    for path, previous in reversed(done):
        try:
            if previous is None:
                os.unlink(path)
            else:
                commit_atomic(previous, path)
        except FileNotFoundError:
            pass
        except OSError:
            if previous is not None:
                kept.append(previous)
    return kept


def _commit_together(staged: Sequence[tuple[str, str, str]]) -> None:
    """Replace each path with its staged file, or leave every path as it was."""
    done: list[tuple[str, str | None]] = []
    for position, (flag, path, temporary) in enumerate(staged):
        previous = None
        try:
            # A later rename can still fail, so keep a copy of what each
            # path held. The last rename has nothing after it to undo.
            if position < len(staged) - 1:
                previous = _keep_copy(path)
            commit_atomic(temporary, path)
        except OSError as exc:
            if previous is not None:
                discard_staged(previous)
            message = f"cannot write {flag}: {exc}"
            for kept in _put_back(done):
                message += f"; the previous file is kept as {kept}"
            raise GateOutputError(message) from exc
        done.append((path, previous))
    for _path, previous in done:
        if previous is not None:
            discard_staged(previous)


def write_gate_outputs(
    report: ReviewReport,
    *,
    junit: str = "",
    change_record: str = "",
    sessions: Sequence[dict[str, Any]] = (),
    change: dict[str, Any] | None = None,
    approvals: bool = False,
) -> None:
    """Render every requested file, then write them atomically together.

    Both are written or neither is: every file is staged next to its path
    before any path is replaced, and a path that is there but is not a
    regular file is refused first. When a rename still fails, each file
    already replaced gets its previous content back. Raises GateOutputError.

    With *approvals*, the change record holds the approvals read from
    GitHub. When they cannot be read, the record says why and one warning
    line goes to stderr; the files are still written.
    """
    if junit and change_record and _same_file(junit, change_record):
        raise GateOutputError("--junit and --change-record name the same file")
    outputs = []
    try:
        if junit:
            outputs.append(("--junit", junit, render_junit(report)))
        if change_record:
            change = change_context() if change is None else change
            read = read_github_approvals(change) if approvals else None
            if read is not None and "reason" in read:
                sys.stderr.write(
                    f"review: approval not recorded ({read['reason']}): {read['detail']}\n"
                )
            record = build_change_record(report, sessions, change=change, approvals=read)
            text = json.dumps(record, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
            outputs.append(("--change-record", change_record, text))
    except ValueError as exc:
        raise GateOutputError(f"cannot render the merge-gate files: {exc}") from exc
    staged: list[tuple[str, str, str]] = []
    try:
        for flag, path, text in outputs:
            try:
                _refuse_non_regular(path)
                staged.append((flag, path, stage_atomic(path, text)))
            except (OSError, ValueError) as exc:
                raise GateOutputError(f"cannot write {flag}: {exc}") from exc
        _commit_together(staged)
    finally:
        for _flag, _path, temporary in staged:
            discard_staged(temporary)


__all__ = [
    "APPROVAL_REASONS",
    "CHANGE_RECORD_SCHEMA",
    "JUNIT_SUITE",
    "GateOutputError",
    "add_gate_arguments",
    "approval_summary",
    "build_change_record",
    "change_context",
    "read_github_approvals",
    "render_junit",
    "session_entries",
    "write_gate_outputs",
]
