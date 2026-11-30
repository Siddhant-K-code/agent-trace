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

Both files are written before the review prints, and only when the review
exits 0 or 1. When both are asked for, both are written or neither is, and
they cannot name the same file.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, unquote, urlsplit
from xml.sax.saxutils import escape, quoteattr

from . import __version__
from .entire_checkpoint import ImportedSession
from .evidence_packet import canonical_digest, source_trace_digest
from .fileutil import commit_atomic, discard_staged, stage_atomic
from .inert import escape_surrogates, inert
from .models import usable_time
from .pr_comment import (
    _SHA_RE,
    _ci_source_branch,
    _full_sha,
    _git,
    merge_queue_pull_request,
    pull_request_base_branch,
    pull_request_head_sha,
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
        "started_at": None,
        "ended_at": None,
        "driven_by": None,
        "source_trace_sha256": None,
        "entire_checkpoints": None,
        "review_note": None,
    }
    entry.update(fields)
    return entry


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
            started_at=None if undated else _iso(meta.started_at),
            ended_at=None if undated else _iso(meta.ended_at),
            driven_by=identifier if confidence == "explicit" else None,
            source_trace_sha256=None if undated else _trace_digest(meta, events),
            entire_checkpoints=(
                list(imported.checkpoint_ids if imported else ()) if from_entire else None
            ),
        ))
    return entries


def _limits(
    change: dict[str, Any], sessions: list[dict[str, Any]], refused: Sequence[LinkedSession],
    *, reads_ci: bool = False,
) -> list[str]:
    limits = [
        "Approval is not recorded here. The forge holds it: join on approval.join_on.",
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
            limits.append(
                f"Session {name} was read from an Entire checkpoint the author pushed. "
                "The checkpoint is author-reported and unsigned."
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
) -> dict[str, Any]:
    """Return the change record for *report*. It never holds prompt text.

    *sessions* comes from :func:`session_entries`.
    """
    change = change_context() if change is None else change
    sessions = [dict(session) for session in sessions]
    evidence = {}
    for finding in report.findings:
        section, question = CHANGE_SECTIONS[finding.name]
        evidence[section] = {
            "finding": finding.name,
            "question": question,
            "status": finding.status,
            "confidence": finding.confidence,
            "fails_gate": report.threshold.fails(finding),
            "source": finding.source,
            "detail": finding.detail,
            "facts": finding.facts,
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
        "approval": {
            "recorded": False,
            "join_on": {
                "forge": change["forge"],
                "repository": change["repository"],
                "change_id": change["id"],
                "head_sha": change["head_sha"],
            },
        },
        "gate": gate,
        "maps_to": {
            "criteria": [dict(item) for item in MAPS_TO],
            "note": "Evidence toward these change-management criteria. "
                    "Not an attestation that they are met.",
        },
        "limits": _limits(change, sessions, report.refused, reads_ci=report_reads_ci(report)),
        "integrity": {
            "algorithm": "sha256",
            "source_trace_digest_scope": (
                "canonical session metadata and decoded ordered source events; "
                "equals source_trace_sha256 in the session's evidence packet manifest"
            ),
            "record_digest_scope": "canonical record with integrity.record_sha256 omitted",
        },
    }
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
) -> None:
    """Render every requested file, then write them atomically together.

    Both are written or neither is: every file is staged next to its path
    before any path is replaced, and a path that is there but is not a
    regular file is refused first. When a rename still fails, each file
    already replaced gets its previous content back. Raises GateOutputError.
    """
    if junit and change_record and _same_file(junit, change_record):
        raise GateOutputError("--junit and --change-record name the same file")
    outputs = []
    try:
        if junit:
            outputs.append(("--junit", junit, render_junit(report)))
        if change_record:
            record = build_change_record(report, sessions, change=change)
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
    "CHANGE_RECORD_SCHEMA",
    "JUNIT_SUITE",
    "GateOutputError",
    "add_gate_arguments",
    "build_change_record",
    "change_context",
    "render_junit",
    "session_entries",
    "write_gate_outputs",
]
