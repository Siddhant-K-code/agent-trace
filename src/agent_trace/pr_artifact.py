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
holds no prompt, command string, tool output or trace content.

The evidence packet of the first linked agent-trace session is published
next to it as the HTML artifact ``agent-trace evidence packet``, tied to the
same commit: the interactive page ``share`` writes, with the session's shape,
steps and timings. It is rendered again here, always privacy-minimized, so a
full-content packet is never published, whatever file ``--evidence-packet``
names. Sessions read from Entire checkpoints or a review note are not in the
trace store and get no packet.

Each artifact that cannot be published is one line on stderr. Neither ever
changes the review result.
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

# Bound here, not inside a function, so tests can patch every check.
from .event_data import (
    require_object_event_data,
    require_usable_session_times,
    require_usable_timestamps,
)
from .http_post import url_problem
from .inert import inert
from .runner_summary import NoPass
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
    from .store import TraceStore

ARTIFACT_NAME = "agent-trace review"
# GitHub's type for a Markdown artifact.
ARTIFACT_TYPE = "generic"
PACKET_NAME = "agent-trace evidence packet"
# GitHub's type for an HTML artifact: the body is the page.
PACKET_TYPE = "embedded_html"

# The lines ``review --pr-artifact`` writes to stderr. The GitHub Action
# reads them to tell a published report from a skipped or failed one.
PUBLISHED = "review: published the review to the Artifacts tab"
NOT_PUBLISHED = "review: did not publish the review to the Artifacts tab"
FAILED = "review: could not publish the review to the Artifacts tab"
PACKET_PUBLISHED = "review: published the evidence packet to the Artifacts tab"
PACKET_FAILED = "review: could not publish the evidence packet to the Artifacts tab"
NO_PACKET = "review: no evidence packet for the Artifacts tab"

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
    # The evidence packet's artifact page, when it was published.
    packet_url: str = ""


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


def check_lines(
    report: ReviewReport, *, check_links: dict[str, tuple[str, int]] | None = None,
) -> list[str]:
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
            check = _code_cell(label)
            if check_links and label in check_links:
                url, number = check_links[label]
                check += f" [Step {number}]({url})"
            result = _OUTCOMES.get(str(run.get("outcome")), "⚪ unknown, not a pass")
            if run.get("summary_from_log"):
                result += " (runner summary from a later log read)"
            elif run.get("outcome_source") == "runner_summary":
                result += " (runner summary, not exit code)"
            skipped = _int(run.get("skipped_tests"))
            if skipped is not None and 0 <= skipped < 10**15:
                result += f" ({NoPass(skipped).describe()})"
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
                f"| {check} | {_table_text(run.get('kind') or '')} "
                f"| {runs if runs else ''} | {result} "
                f"| {code if code is not None else 'not recorded'} | {changed_cell} |"
            )
        lines.extend([
            "",
            "Runs recorded in the linked sessions. A file changed after a check's last run "
            "means that run does not show the changed code passes.",
            "",
        ])
        if check_links:
            lines.extend([
                "Match the packet to this review's commit. If a link opens at the top, "
                "search the packet for its step number "
                "(for example, `Step 12`).",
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
    packet_url: str = "",
    packet_session: str = "",
    check_steps: dict[int, tuple[str, int]] | None = None,
) -> str:
    """Render the artifact body: the commit, the recorded checks, the review.

    With *packet_url*, it links the evidence packet artifact of
    *packet_session*.
    """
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
    if packet_url:
        session = f" for session {_code_cell(packet_session)}" if packet_session else ""
        lines.extend([
            "",
            f"**Step through the session** in the [evidence packet]({packet_url}){session}, "
            "for the same commit: its turns, steps, failures and timings, privacy-minimized, "
            "with no prompt, command or output.",
        ])
    lines.extend(["", "## Recorded checks", ""])
    check_links = {}
    finding = _validation(report)
    if packet_url and packet_session and check_steps and finding:
        for label, (session_id, index) in finding.check_calls.items():
            if session_id == packet_session and index in check_steps:
                key, number = check_steps[index]
                check_links[label] = (f"{packet_url}#p-{key}", number)
    lines.extend(check_lines(report, check_links=check_links))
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
    if code == 413:
        return ". The artifact is too large for GitHub"
    if code == 422:
        return ". GitHub refused the artifact"
    return ""


def _pull_url(target: ReviewTarget) -> str:
    return f"{target.api_url}/repos/{target.project}/pulls/{target.number}"


def pull_head(
    target: ReviewTarget, token: str, *, opener: Callable[..., Any] | None = None,
) -> str:
    """Return the pull request's head commit as GitHub has it now."""
    if not token:
        raise PRArtifactError("set GITHUB_TOKEN or GH_TOKEN")
    if target.platform != "github":
        raise PRArtifactError("pull request artifacts are a GitHub feature")
    pull = _request_json("GET", _pull_url(target), token, platform="github", opener=opener)
    head = pull.get("head") if isinstance(pull, dict) else None
    head_sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(head_sha, str) or not _FULL_SHA_RE.fullmatch(head_sha.lower()):
        raise PRArtifactError("the GitHub API returned no head commit for the pull request")
    return head_sha.lower()


def put_artifact(
    target: ReviewTarget,
    name: str,
    kind: str,
    body: str,
    commit: str,
    token: str,
    *,
    server: str = "",
    opener: Callable[..., Any] | None = None,
) -> str:
    """Create or update the artifact *name*, tied to *commit*.

    Saves a new version when the token's user already has an artifact with
    the name. Returns the artifact's page, or "" when it cannot be told.
    """
    if not _FULL_SHA_RE.fullmatch(commit):
        raise PRArtifactError("the reviewed commit is not a full SHA")
    url = f"{_pull_url(target)}/artifacts/{urllib.parse.quote(name, safe='')}"
    payload = {"type": kind, "body": body, "commit_oid": commit}
    saved = _request_json("PUT", url, token, platform="github", payload=payload, opener=opener)
    number = _int(saved.get("number")) if isinstance(saved, dict) else None
    if server and number is not None and number > 0:
        return f"{server}/{target.project}/pull/{target.number}/artifacts/{number}"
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
    """Publish *body* as the Markdown artifact *name* on *target*, tied to *commit*.

    The pull request is read first. When its head is not *commit*, nothing
    is published and the result is ``skipped``: a run for an older commit
    must not look like it covers a newer push.
    """
    if not _FULL_SHA_RE.fullmatch(commit):
        raise PRArtifactError("the reviewed commit is not a full SHA")
    head = pull_head(target, token, opener=opener)
    if head != commit:
        return PublishResult("skipped", target.number, commit, head=head)
    page = put_artifact(
        target, name, ARTIFACT_TYPE, body, commit, token, server=server, opener=opener,
    )
    return PublishResult("published", target.number, commit, url=page)


def packet_session(report: ReviewReport) -> str:
    """Return the first linked session that is in the trace store, or ""."""
    from .reviewability import SESSION_SOURCES

    return next(
        (linked.session_id for linked in report.sessions if linked.link not in SESSION_SOURCES),
        "",
    )


def render_packet(
    store: TraceStore, session_id: str, *, expected_digest: str = "",
    check_steps: dict[int, tuple[str, int]] | None = None,
) -> str:
    """Render the privacy-minimized evidence packet ``share SESSION`` writes.

    Refuses a session ``share`` refuses. It is never a full-content packet.
    """
    from .evidence_packet import build_evidence_packet
    from .share import render_html

    full = store.find_session(session_id)
    if not full:
        raise PRArtifactError(f"session {session_id} is not in the trace store")
    events = store.load_events(full)
    require_object_event_data(events)
    require_usable_timestamps(events)
    require_usable_session_times(store.load_meta(full))
    packet = build_evidence_packet(store, full, include_content=False)
    if packet.preview.mode == "include_content":  # pragma: no cover - defensive
        raise PRArtifactError("the evidence packet is not privacy-minimized")
    if expected_digest and packet.manifest["integrity"]["source_trace_sha256"] != expected_digest:
        raise PRArtifactError("the session changed after review")
    return render_html(store, full, include_content=False, packet=packet, check_steps=check_steps)


_EXPECTED = (PRArtifactError, PRCommentError, OSError, ValueError)


def _reason(exc: BaseException) -> str:
    if isinstance(exc, _EXPECTED):
        return f"{inert(str(exc))}{_hint(exc)}"
    return f"unexpected {type(exc).__name__}"


def _publish_packet(
    report: ReviewReport,
    store: TraceStore | None,
    target: ReviewTarget,
    commit: str,
    token: str,
    *,
    server: str,
    opener: Callable[..., Any] | None,
    stream: TextIO,
) -> tuple[str, str, dict[int, tuple[str, int]]]:
    """Publish the packet. Return its session, page and index of rendered checks.

    Writes one line: published, no packet and why, or could not be published.
    """
    session_id = packet_session(report)
    if store is None or not session_id:
        stream.write(f"{NO_PACKET}: no linked session is in the trace store.\n")
        return "", "", {}
    try:
        from .evidence_packet import source_trace_digest

        assessed = report.assessed.get(session_id)
        check_steps: dict[int, tuple[str, int]] = {}
        html = render_packet(
            store, session_id, expected_digest=source_trace_digest(*assessed) if assessed else "",
            check_steps=check_steps if assessed else None,
        )
        page = put_artifact(
            target, PACKET_NAME, PACKET_TYPE, html, commit, token,
            server=server, opener=opener,
        )
    except Exception as exc:  # noqa: BLE001 - publishing must never change the review result
        stream.write(f"{PACKET_FAILED}: {_reason(exc)}.\n")
        return "", "", {}
    where = f": {page}" if page else "."
    stream.write(
        f"{PACKET_PUBLISHED} of pull request #{target.number} for commit {commit[:12]}{where}\n"
    )
    return session_id, page, check_steps


def publish_review(
    report: ReviewReport,
    *,
    store: TraceStore | None = None,
    branch: str = "",
    cwd: str | Path = ".",
    opener: Callable[..., Any] | None = None,
    out: TextIO | None = None,
) -> PublishResult | None:
    """Publish *report* for ``review --pr-artifact``. Never raises.

    Reads the pull request's head once. When it is the reviewed commit, the
    evidence packet of the first linked session in *store* is published,
    then the review, which links the packet. Writes one line to *out*
    (stderr) for each: published, not published because the head moved on,
    or could not be published and why. Returns the review's result, or None
    when the review could not be published.
    """
    stream = out if out is not None else sys.stderr
    try:
        token, _ = _platform_token("github")
        if not token:
            raise PRArtifactError("set GITHUB_TOKEN or GH_TOKEN")
        commit = reviewed_commit(cwd)
        target = resolve_target("github", token, branch=branch, cwd=cwd, opener=opener)
        server = server_url(target.api_url)
        head = pull_head(target, token, opener=opener)
    except Exception as exc:  # noqa: BLE001 - publishing must never change the review result
        stream.write(f"{FAILED}: {_reason(exc)}.\n")
        return None
    if head != commit:
        stream.write(
            f"{NOT_PUBLISHED}: pull request #{target.number}'s head is now "
            f"{head[:12]}, not the reviewed commit {commit[:12]}. The run for the "
            "newer commit publishes its own report.\n"
        )
        return PublishResult("skipped", target.number, commit, head=head)

    packet_id, packet_url, check_steps = _publish_packet(
        report, store, target, commit, token, server=server, opener=opener, stream=stream,
    )
    try:
        body = render_artifact(
            report,
            commit=commit,
            pull_number=target.number,
            commit_url=f"{server}/{target.project}/commit/{commit}" if server else "",
            workflow_run_url=run_url(server, target.project),
            packet_url=packet_url,
            packet_session=packet_id,
            check_steps=check_steps,
        )
        page = put_artifact(
            target, ARTIFACT_NAME, ARTIFACT_TYPE, body, commit, token,
            server=server, opener=opener,
        )
    except Exception as exc:  # noqa: BLE001 - publishing must never change the review result
        stream.write(f"{FAILED}: {_reason(exc)}.\n")
        return None
    where = f": {page}" if page else "."
    stream.write(
        f"{PUBLISHED} of pull request #{target.number} for commit {commit[:12]}{where}\n"
    )
    return PublishResult("published", target.number, commit, url=page, packet_url=packet_url)


__all__ = [
    "ARTIFACT_NAME",
    "ARTIFACT_TYPE",
    "FAILED",
    "NOT_PUBLISHED",
    "NO_PACKET",
    "PACKET_FAILED",
    "PACKET_NAME",
    "PACKET_PUBLISHED",
    "PACKET_TYPE",
    "PRArtifactError",
    "PUBLISHED",
    "PublishResult",
    "check_lines",
    "packet_session",
    "publish",
    "publish_review",
    "pull_head",
    "put_artifact",
    "render_artifact",
    "render_packet",
    "reviewed_commit",
    "run_url",
    "server_url",
]
