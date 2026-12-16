"""Publish the review to a GitHub pull request's Artifacts tab.

GitHub pull request artifacts (public preview) are Markdown or HTML documents
attached to a pull request, each version tied to a commit. ``review
--pr-artifact`` publishes the review as one Markdown artifact, named
``agent-trace review``, tied to the commit the review covered: the pull
request's head in a pull request job, else ``HEAD``. Each run saves a new
version, so the report for an earlier commit keeps its commit.

A run that finishes after a newer push must not look like it covers the new
head. Before publishing, the pull request is read again, and when its head is
no longer the reviewed commit nothing is published: the run for the newer
commit publishes its own report.

The body is the review Markdown that the step summary and PR comment show,
after a header that names the commit and a table of the recorded checks. It
holds no prompt, command string, tool output or trace content. A report that
cannot be published is one line on stderr. It never changes the review result.
"""

from __future__ import annotations

import os
import re
import sys
import urllib.error
import urllib.parse
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, TextIO

from .http_post import url_problem
from .inert import inert
from .pr_comment import (
    PRCommentError,
    ReviewTarget,
    _git,
    _platform_token,
    _request_json,
    _safe_code_text,
    _table_text,
    merge_group_range,
    pull_request_head_sha,
    resolve_target,
)

if TYPE_CHECKING:
    from .reviewability import ReviewReport

ARTIFACT_NAME = "agent-trace review"
# GitHub's type for a Markdown artifact. HTML ones are embedded_html.
ARTIFACT_TYPE = "generic"

# The lines ``review --pr-artifact`` writes to stderr. The GitHub Action
# reads them to tell a published report from a skipped or failed one.
PUBLISHED = "review: published the review to the Artifacts tab"
NOT_PUBLISHED = "review: did not publish the review to the Artifacts tab"
FAILED = "review: could not publish the review to the Artifacts tab"

_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_DIGITS_RE = re.compile(r"[1-9][0-9]{0,19}")
_OUTCOMES = {"passed": "✅ passed", "failed": "❌ failed"}
_STATUS_MARKS = {"present": "✅", "partial": "🟡", "missing": "🟠", "inconclusive": "⚪"}


class PRArtifactError(RuntimeError):
    """The review cannot be published as a pull request artifact."""


@dataclass(frozen=True)
class PublishResult:
    """What a publish did: ``published`` or ``skipped``."""

    state: str
    pull_number: int
    commit: str
    url: str = ""
    # The pull request's head when it was read, for a skipped publish.
    head: str = ""


def reviewed_commit(cwd: str | Path = ".") -> str:
    """Return the full SHA of the commit the review covers.

    In a pull request job it is the pull request's head commit from the CI
    event, not the merge commit the job checks out; outside one it is
    ``HEAD``. A merge queue run reviews the queue's merge commit, which is
    no pull request's head, so it is refused.
    """
    if os.environ.get("GITHUB_EVENT_NAME") == "merge_group" or merge_group_range():
        raise PRArtifactError(
            "a merge queue run reviews the queue's merge commit, not the pull request's head"
        )
    in_pull_request, sha = pull_request_head_sha(cwd)
    if in_pull_request:
        if not _FULL_SHA_RE.fullmatch(sha.lower()):
            raise PRArtifactError("the CI event does not name the pull request's head commit")
        return sha.lower()
    full = _git(cwd, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").lower()
    if not _FULL_SHA_RE.fullmatch(full):
        raise PRArtifactError("the head commit cannot be resolved: run it in a git checkout")
    return full


def _base_url(value: str) -> str:
    """Return *value* without a trailing slash if it is a usable web base URL."""
    value = value.strip().rstrip("/")
    if not value or url_problem(value) is not None:
        return ""
    parts = urllib.parse.urlsplit(value)
    if parts.query or parts.fragment:
        return ""
    return value


def server_url(api_url: str) -> str:
    """Return the GitHub web URL for links, or "" when it cannot be told.

    ``GITHUB_SERVER_URL`` comes first. Otherwise it is read from the API URL:
    ``api.github.com`` and ``api.<host>`` serve ``<host>``, and GitHub
    Enterprise Server's ``<host>/api/v3`` serves ``<host>``.
    """
    env = _base_url(os.environ.get("GITHUB_SERVER_URL", ""))
    if env:
        return env
    api = _base_url(api_url)
    if not api:
        return ""
    parts = urllib.parse.urlsplit(api)
    if parts.path.rstrip("/").endswith("/api/v3"):
        return f"{parts.scheme}://{parts.netloc}"
    if parts.netloc.startswith("api.") and parts.path in ("", "/"):
        return f"{parts.scheme}://{parts.netloc[4:]}"
    return ""


def run_url(server: str, repo: str) -> str:
    """Return the URL of the GitHub Actions run this is, or ""."""
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if not server or not repo or not _DIGITS_RE.fullmatch(run_id):
        return ""
    if os.environ.get("GITHUB_REPOSITORY", "").strip() != repo:
        return ""
    url = f"{server}/{repo}/actions/runs/{run_id}"
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "").strip()
    return f"{url}/attempts/{attempt}" if _DIGITS_RE.fullmatch(attempt) else url


def _validation(report: ReviewReport) -> Any:
    return next((finding for finding in report.findings if finding.name == "validation"), None)


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _code_cell(text: str) -> str:
    # A `|` ends a table cell even inside a code span; GFM unescapes `\|` there.
    escaped = _safe_code_text(text).replace("|", "\\|")
    return f"`{escaped}`"


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word if count == 1 else word + 's'}"


def check_lines(report: ReviewReport) -> list[str]:
    """Return the Markdown lines for the recorded checks.

    A table holds the last run of each test or check the linked sessions
    ran: its result, how many times it ran, and how many files changed after
    it. A status line follows. Missing and inconclusive validation say they
    are not a pass, and so does a run with no known result.
    """
    finding = _validation(report)
    if finding is None:
        return ["No validation finding."]
    facts = finding.facts if isinstance(finding.facts, dict) else {}
    latest = [
        run for run in facts.get("latest") or ()
        if isinstance(run, dict) and isinstance(run.get("label"), str)
    ]
    counts = Counter(
        run.get("label") for run in facts.get("runs") or () if isinstance(run, dict)
    )
    lines: list[str] = []
    if latest:
        lines.extend([
            "| Check | Kind | Runs | Last result | Exit code | Files changed after the last run |",
            "|---|---|---:|---|---:|---|",
        ])
        for run in latest:
            label = run["label"]
            result = _OUTCOMES.get(str(run.get("outcome")), "⚪ unknown, not a pass")
            if run.get("outcome_source") == "runner_summary":
                result += " (runner summary, not exit code)"
            code = _int(run.get("exit_code"))
            changed = _int(run.get("changed_after"))
            if changed is None:
                changed_cell = "not recorded"
            elif changed > 0:
                changed_cell = f"⚠️ {_plural(changed, 'file')}, not run again"
            else:
                changed_cell = "none"
            runs = counts.get(label, 0)
            lines.append(
                f"| {_code_cell(label)} | {_table_text(run.get('kind') or '')} "
                f"| {runs if runs else ''} | {result} "
                f"| {code if code is not None else 'not recorded'} | {changed_cell} |"
            )
        lines.extend([
            "",
            "Runs recorded in the linked sessions. A file changed after a check's last run "
            "means that run does not show the changed code passes.",
            "",
        ])
    mark = _STATUS_MARKS.get(finding.status, "⚪")
    verdict = f"{mark} **Validation {_table_text(finding.status)}** ({_table_text(finding.confidence)} confidence)"
    if finding.status != "present":
        verdict += ", not a pass"
    detail = _table_text(finding.detail)
    lines.append(f"{verdict}. {detail}" if detail else f"{verdict}.")
    return lines


def render_artifact(
    report: ReviewReport,
    *,
    commit: str,
    pull_number: int = 0,
    commit_url: str = "",
    workflow_run_url: str = "",
) -> str:
    """Render the artifact body: the commit, the recorded checks, the review."""
    from .reviewability import render_markdown

    if not _FULL_SHA_RE.fullmatch(commit):
        raise ValueError("commit must be a full lowercase SHA")
    short = f"`{commit[:12]}`"
    shown = f"[{short}]({commit_url})" if commit_url else short
    head = f"the head of pull request #{pull_number}" if pull_number > 0 else "the head"
    lines = [
        "# agent-trace review",
        "",
        f"**Covers commit {shown}**, {head} when this review ran. A later push gets its "
        "own report, so check that this is the commit you are reviewing.",
    ]
    if workflow_run_url:
        lines.extend(["", f"Made by [this workflow run]({workflow_run_url})."])
    lines.extend(["", "## Recorded checks", ""])
    lines.extend(check_lines(report))
    lines.extend(["", render_markdown(report, heading="## Reviewability")])
    return "\n".join(lines)


def _hint(exc: BaseException) -> str:
    cause = exc.__cause__
    code = cause.code if isinstance(cause, urllib.error.HTTPError) else None
    if code in (401, 403):
        return ". Give the token pull-requests: write"
    if code == 404:
        return (
            ". Pull request artifacts are in public preview: the API may not be "
            "available for this repository, or the token cannot see the pull request"
        )
    if code == 422:
        return ". GitHub refused the artifact"
    return ""


def publish(
    target: ReviewTarget,
    body: str,
    commit: str,
    token: str,
    *,
    name: str = ARTIFACT_NAME,
    server: str = "",
    opener: Callable[..., Any] | None = None,
) -> PublishResult:
    """Publish *body* as the artifact *name* on *target*, tied to *commit*.

    The pull request is read first. When its head is not *commit*, nothing
    is published and the result is ``skipped``: a run for an older commit
    must not look like it covers a newer push.
    """
    if not token:
        raise PRArtifactError("set GITHUB_TOKEN or GH_TOKEN")
    if target.platform != "github":
        raise PRArtifactError("pull request artifacts are a GitHub feature")
    if not _FULL_SHA_RE.fullmatch(commit):
        raise PRArtifactError("the reviewed commit is not a full SHA")
    pull_url = f"{target.api_url}/repos/{target.project}/pulls/{target.number}"
    pull = _request_json("GET", pull_url, token, platform="github", opener=opener)
    head = pull.get("head") if isinstance(pull, dict) else None
    head_sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(head_sha, str) or not _FULL_SHA_RE.fullmatch(head_sha.lower()):
        raise PRArtifactError("the GitHub API returned no head commit for the pull request")
    head_sha = head_sha.lower()
    if head_sha != commit:
        return PublishResult("skipped", target.number, commit, head=head_sha)

    url = f"{pull_url}/artifacts/{urllib.parse.quote(name, safe='')}"
    payload = {"type": ARTIFACT_TYPE, "body": body, "commit_oid": commit}
    saved = _request_json("PUT", url, token, platform="github", payload=payload, opener=opener)
    number = _int(saved.get("number")) if isinstance(saved, dict) else None
    page = ""
    if server and number is not None and number > 0:
        page = f"{server}/{target.project}/pull/{target.number}/artifacts/{number}"
    return PublishResult("published", target.number, commit, url=page)


def publish_review(
    report: ReviewReport,
    *,
    branch: str = "",
    cwd: str | Path = ".",
    opener: Callable[..., Any] | None = None,
    out: TextIO | None = None,
) -> PublishResult | None:
    """Publish *report* for ``review --pr-artifact``. Never raises.

    Writes one line to *out* (stderr): published, not published because the
    pull request's head moved on, or could not be published and why. Returns
    the result, or None when it could not be published.
    """
    stream = out if out is not None else sys.stderr
    try:
        token, _ = _platform_token("github")
        if not token:
            raise PRArtifactError("set GITHUB_TOKEN or GH_TOKEN")
        commit = reviewed_commit(cwd)
        target = resolve_target("github", token, branch=branch, cwd=cwd, opener=opener)
        server = server_url(target.api_url)
        body = render_artifact(
            report,
            commit=commit,
            pull_number=target.number,
            commit_url=f"{server}/{target.project}/commit/{commit}" if server else "",
            workflow_run_url=run_url(server, target.project),
        )
        result = publish(target, body, commit, token, server=server, opener=opener)
    except (PRArtifactError, PRCommentError, OSError, ValueError) as exc:
        stream.write(f"{FAILED}: {inert(str(exc))}{_hint(exc)}.\n")
        return None
    except Exception as exc:  # noqa: BLE001 - publishing must never change the review result
        stream.write(f"{FAILED}: unexpected {type(exc).__name__}.\n")
        return None
    if result.state == "skipped":
        stream.write(
            f"{NOT_PUBLISHED}: pull request #{result.pull_number}'s head is now "
            f"{result.head[:12]}, not the reviewed commit {commit[:12]}. The run for the "
            "newer commit publishes its own report.\n"
        )
    else:
        where = f": {result.url}" if result.url else "."
        stream.write(
            f"{PUBLISHED} of pull request #{result.pull_number} for commit "
            f"{commit[:12]}{where}\n"
        )
    return result


__all__ = [
    "ARTIFACT_NAME",
    "ARTIFACT_TYPE",
    "FAILED",
    "NOT_PUBLISHED",
    "PRArtifactError",
    "PUBLISHED",
    "PublishResult",
    "check_lines",
    "publish",
    "publish_review",
    "render_artifact",
    "reviewed_commit",
    "run_url",
    "server_url",
]
