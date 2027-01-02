"""Tests for publishing the review to a pull request's Artifacts tab (pr_artifact.py)."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

try:
    from _no_telemetry import without_telemetry
except ImportError:  # pragma: no cover - run as a package module
    from tests._no_telemetry import without_telemetry

from agent_trace.cli import build_parser
from agent_trace.evidence_packet import build_evidence_packet
from agent_trace.models import EventType
from agent_trace.pr_artifact import (
    ARTIFACT_NAME,
    FAILED,
    NO_PACKET,
    NOT_PUBLISHED,
    PACKET_FAILED,
    PACKET_NAME,
    PACKET_PUBLISHED,
    PUBLISHED,
    PRArtifactError,
    check_lines,
    packet_session,
    publish,
    publish_review,
    render_artifact,
    render_packet,
    reviewed_commit,
    run_url,
    server_url,
)
from agent_trace.pr_comment import PRCommentError, ReviewTarget
from agent_trace.reviewability import LinkedSession, Threshold, build_report, cmd_review
from agent_trace.store import TraceStore

try:
    from test_reviewability import BRANCH, CWD, SECRET_PROMPT, _Builder, _good_session
except ImportError:  # pragma: no cover - run as a package module
    from tests.test_reviewability import BRANCH, CWD, SECRET_PROMPT, _Builder, _good_session

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pr-evidence.sh"
SHA_A = "a1b2c3d4e5f6" + "0" * 28
SHA_B = "b1b2c3d4e5f6" + "0" * 28
REPO = "octo/demo"
PULL = 12
SECRET_COMMAND = "python -m pytest tests -q --zebra-token=hunter2"
_CI_ENV = ("GITHUB_", "GH_", "CI_", "SYSTEM_", "BITBUCKET_", "GERRIT_", "BUILD_")


def _env(**extra: str):
    """Patch os.environ to hold no CI variables but *extra*."""
    base = {key: value for key, value in os.environ.items() if not key.startswith(_CI_ENV)}
    base.update(extra)
    return patch.dict(os.environ, base, clear=True)


def _edited_after_tests(store: TraceStore, session_id: str = "edit0001aaaa") -> str:
    """pytest passes, then the agent edits a file and does not run it again."""
    b = _Builder(store, session_id)
    b.prompt()
    b.tool("Read", file_path=f"{CWD}/src/auth.py")
    b.tool("Edit", file_path=f"{CWD}/src/auth.py")
    b.tool("Bash", result="{'stdout': 'ok', 'exit_code': 0}", command=SECRET_COMMAND)
    b.tool("Edit", file_path=f"{CWD}/src/auth.py")
    return b.save()


def _rerun_after_edit(store: TraceStore, session_id: str = "rerun001aaaa") -> str:
    """The next revision: the same edit, then pytest again, and it passes."""
    b = _Builder(store, session_id)
    b.prompt()
    b.tool("Read", file_path=f"{CWD}/src/auth.py")
    b.tool("Edit", file_path=f"{CWD}/src/auth.py")
    b.tool("Bash", result="{'stdout': 'ok', 'exit_code': 0}", command=SECRET_COMMAND)
    b.tool("Edit", file_path=f"{CWD}/src/auth.py")
    b.tool("Bash", result="{'stdout': 'ok', 'exit_code': 0}", command=SECRET_COMMAND)
    return b.save()


class _Response:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self.body


class FakeGitHub:
    """An opener for the pull request and its artifacts endpoints.

    Each artifact name gets its own number, from *number* up, as GitHub
    numbers a pull request's artifacts. *fail* names the artifacts whose
    PUT raises *put_error*; empty means every one.
    """

    def __init__(self, head: str = SHA_A, *, put_error: Exception | None = None,
                 get_error: Exception | None = None, number: object = 3,
                 fail: tuple[str, ...] = ()):
        self.head = head
        self.put_error = put_error
        self.get_error = get_error
        self.number = number
        self.fail = fail
        self.numbers: dict[str, object] = {}
        self.requests: list = []
        self.saved: list[dict] = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        path = urllib.parse.urlsplit(request.full_url).path
        method = request.get_method()
        if method == "GET" and path == f"/repos/{REPO}/pulls/{PULL}":
            if self.get_error is not None:
                raise self.get_error
            return _Response(json.dumps({"number": PULL, "head": {"sha": self.head}}).encode())
        prefix = f"/repos/{REPO}/pulls/{PULL}/artifacts/"
        if method == "PUT" and path.startswith(prefix):
            name = urllib.parse.unquote(path[len(prefix):])
            if self.put_error is not None and (not self.fail or name in self.fail):
                raise self.put_error
            payload = json.loads(request.data.decode("utf-8"))
            self.saved.append({"path": path, "name": name, "payload": payload,
                               "auth": request.get_header("Authorization")})
            if name not in self.numbers:
                first = self.number
                self.numbers[name] = (
                    first + len(self.numbers) if isinstance(first, int) else first
                )
            return _Response(json.dumps({
                "id": 99, "number": self.numbers[name], "name": name,
                "type": payload["type"], "commit_oid": payload["commit_oid"],
            }).encode())
        raise AssertionError(f"unexpected request {method} {request.full_url}")

    def named(self, name: str) -> list[dict]:
        return [saved for saved in self.saved if saved["name"] == name]


def _target() -> ReviewTarget:
    return ReviewTarget("github", REPO, PULL, "https://api.github.com")


class _NoNetwork:
    """An opener that refuses every request and remembers it.

    publish_review turns any exception into a line on stderr, so a refused
    request alone would not fail a test; the cleanup below does.
    """

    def __init__(self) -> None:
        self.attempts: list[str] = []

    def open(self, request, timeout=None):
        self.attempts.append(request.full_url)
        raise AssertionError(f"no network call expected: {request.full_url}")


class _StoreCase(unittest.TestCase):
    def setUp(self):
        # A request without a fake opener would reach the real GitHub API.
        network = _NoNetwork()
        self.addCleanup(
            lambda: self.assertEqual(network.attempts, [], "a test reached the network")
        )
        for name in ("same_origin_opener", "no_redirect_opener"):
            guard = patch(f"agent_trace.pr_comment.{name}", return_value=network)
            guard.start()
            self.addCleanup(guard.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TraceStore(os.path.join(self.tmp.name, "traces"))
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)

    def report(self, *session_ids: str):
        linked = [LinkedSession(sid, "branch") for sid in session_ids]
        return build_report(self.store, linked, Threshold(), branch=BRANCH)

    def event(self, head: str = SHA_A, number: int = PULL) -> str:
        path = Path(self.tmp.name) / "event.json"
        path.write_text(json.dumps({"pull_request": {"number": number, "head": {"sha": head}}}))
        return str(path)

    def pr_env(self, head: str = SHA_A, **extra: str):
        env = {"GITHUB_EVENT_PATH": self.event(head), "GITHUB_REPOSITORY": REPO,
               "GITHUB_TOKEN": "t0ken", "GITHUB_HEAD_REF": BRANCH}
        return _env(**{**env, **extra})


class TestRenderArtifact(_StoreCase):
    def test_flags_an_edit_after_the_passing_run(self):
        report = self.report(_edited_after_tests(self.store))
        body = render_artifact(
            report, commit=SHA_A, pull_number=PULL,
            commit_url=f"https://github.com/{REPO}/commit/{SHA_A}",
            workflow_run_url=f"https://github.com/{REPO}/actions/runs/7",
        )
        self.assertTrue(body.startswith("# agent-trace review\n"))
        self.assertIn(
            f"**Covers commit [`{SHA_A[:12]}`](https://github.com/{REPO}/commit/{SHA_A})**, "
            f"the head of pull request #{PULL} when this review ran.", body)
        self.assertIn(f"[this workflow run](https://github.com/{REPO}/actions/runs/7)", body)
        self.assertIn("| `pytest` | test | 1 | ✅ passed | 0 | ⚠️ 1 file, not run again |", body)
        self.assertIn("🟡 **Validation partial** (medium confidence), not a pass.", body)
        # The review the step summary and PR comment show follows.
        self.assertIn("\n## Reviewability\n", body)
        self.assertIn("| 🟡 | Validation | partial |", body)
        # No prompt, command string or option value reaches the artifact.
        self.assertNotIn(SECRET_PROMPT, body)
        self.assertNotIn("zebra", body)
        self.assertNotIn("hunter2", body)
        self.assertNotIn("python -m", body)

    def test_a_rerun_after_the_edit_is_a_clean_pass(self):
        report = self.report(_rerun_after_edit(self.store))
        body = render_artifact(report, commit=SHA_B, pull_number=PULL)
        self.assertIn(f"**Covers commit `{SHA_B[:12]}`**", body)
        self.assertIn("| `pytest` | test | 2 | ✅ passed | 0 | none |", body)
        self.assertIn("✅ **Validation present** (high confidence). Last run: pytest passed", body)
        self.assertNotIn("not a pass", body.split("## Reviewability")[0])
        self.assertNotIn("workflow run", body)

    def test_missing_and_inconclusive_are_not_a_pass(self):
        b = _Builder(self.store, "nocheck0aaaa")
        b.prompt()
        b.tool("Bash", result="{'exit_code': 0}", command="ls -la")
        missing = check_lines(self.report(b.save()))
        self.assertEqual(len(missing), 1)
        self.assertTrue(missing[0].startswith("🟠 **Validation missing** (medium confidence), not a pass."))
        self.assertNotIn("| Check |", "\n".join(missing))

        inconclusive = check_lines(self.report())
        self.assertTrue(inconclusive[0].startswith("⚪ **Validation inconclusive**"))
        self.assertIn("not a pass", inconclusive[0])

    def test_unknown_and_failed_results_are_not_a_pass(self):
        b = _Builder(self.store, "unknown0aaaa")
        b.prompt()
        b.tool("Bash", result=None, command="pytest -q")
        b.tool("Bash", result="Exited with exit code 1", command="ruff check src")
        lines = "\n".join(check_lines(self.report(b.save())))
        self.assertIn("| `pytest` | test | 1 | ⚪ unknown, not a pass | not recorded |", lines)
        self.assertIn("| `ruff` | check | 1 | ❌ failed | 1 | none |", lines)
        self.assertIn("**Validation partial**", lines)
        self.assertIn("not a pass", lines)

    def test_a_label_cannot_break_the_table(self):
        report = self.report(_good_session(self.store))
        validation = next(f for f in report.findings if f.name == "validation")
        validation.facts["latest"][0]["label"] = "py|test`@x<b>"
        lines = "\n".join(check_lines(report))
        # The label reads as recorded: a code span shows no HTML or mention.
        self.assertIn("| ``py\\|test`@x<b>`` | test |", lines)

    def test_the_packet_session_reads_as_recorded(self):
        # Outside a table a pipe needs no backslash, and a code span shows
        # an @ as it is.
        body = render_artifact(
            self.report(), commit=SHA_A, packet_url="https://example.invalid/a", packet_session="old|run@x",
        )
        self.assertIn("in the [evidence packet](https://example.invalid/a) for session `old|run@x`, ", body)

    def test_commit_must_be_a_full_sha(self):
        report = self.report()
        for bad in ("", "abc123", SHA_A.upper(), SHA_A + "\n"):
            with self.subTest(commit=bad), self.assertRaises(ValueError):
                render_artifact(report, commit=bad)


class TestReviewedCommit(_StoreCase):
    def test_pull_request_job_uses_the_event_head(self):
        with self.pr_env():
            self.assertEqual(reviewed_commit(), SHA_A)

    def test_pull_request_without_a_head_is_refused(self):
        with _env(GITHUB_HEAD_REF=BRANCH), self.assertRaises(PRArtifactError) as caught:
            reviewed_commit()
        self.assertIn("does not name the pull request's head commit", str(caught.exception))
        for head in (SHA_A + "\n", SHA_A[:12], "HEAD"):
            with self.subTest(head=head), _env(GITHUB_EVENT_PATH=self.event(head)), \
                    self.assertRaises(PRArtifactError):
                reviewed_commit()

    def test_merge_queue_is_refused(self):
        event = Path(self.tmp.name) / "group.json"
        event.write_text(json.dumps({"merge_group": {"base_sha": SHA_A, "head_sha": SHA_B}}))
        for env in ({"GITHUB_EVENT_NAME": "merge_group"}, {"GITHUB_EVENT_PATH": str(event)}):
            with self.subTest(env=env), _env(**env), self.assertRaises(PRArtifactError) as caught:
                reviewed_commit()
            self.assertIn("merge queue", str(caught.exception))

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_outside_a_pull_request_it_is_head(self):
        git_env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        run = {"cwd": repo, "check": True, "capture_output": True, "text": True,
               "env": {**os.environ, **git_env}}
        subprocess.run(["git", "init", "-q"], **run)
        subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-q",
                        "--allow-empty", "-m", "x"], **run)
        head = subprocess.run(["git", "rev-parse", "HEAD"], **run).stdout.strip()
        with _env():
            self.assertEqual(reviewed_commit(repo), head)
            with self.assertRaises(PRArtifactError):
                reviewed_commit(Path(self.tmp.name) / "not-a-repo")


class TestUrls(unittest.TestCase):
    def test_server_url(self):
        with _env():
            self.assertEqual(server_url("https://api.github.com"), "https://github.com")
            self.assertEqual(server_url("https://ghe.example.com/api/v3"), "https://ghe.example.com")
            self.assertEqual(server_url("https://api.octo.ghe.com"), "https://octo.ghe.com")
            self.assertEqual(server_url("https://proxy.example.com/gh"), "")
            self.assertEqual(server_url("javascript:alert(1)"), "")
        with _env(GITHUB_SERVER_URL="https://ghe.example.com/"):
            self.assertEqual(server_url("https://api.github.com"), "https://ghe.example.com")
        with _env(GITHUB_SERVER_URL="https://user:pw@evil.example"):
            self.assertEqual(server_url("https://api.github.com"), "https://github.com")

    def test_run_url_needs_the_run_and_the_same_repository(self):
        server = "https://github.com"
        with _env(GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="2"):
            self.assertEqual(run_url(server, REPO),
                             f"{server}/{REPO}/actions/runs/42/attempts/2")
            self.assertEqual(run_url(server, "other/repo"), "")
            self.assertEqual(run_url("", REPO), "")
        with _env(GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID="42; rm -rf /"):
            self.assertEqual(run_url(server, REPO), "")
        with _env(GITHUB_REPOSITORY=REPO, GITHUB_RUN_ID="42"):
            self.assertEqual(run_url(server, REPO), f"{server}/{REPO}/actions/runs/42")


class TestPublish(unittest.TestCase):
    def test_publishes_markdown_tied_to_the_reviewed_commit(self):
        github = FakeGitHub(head=SHA_A)
        result = publish(_target(), "# body", SHA_A, "t0ken", server="https://github.com",
                         opener=github)
        self.assertEqual(result.state, "published")
        self.assertEqual(result.url, f"https://github.com/{REPO}/pull/{PULL}/artifacts/3")
        [saved] = github.saved
        self.assertEqual(saved["path"], f"/repos/{REPO}/pulls/{PULL}/artifacts/agent-trace%20review")
        self.assertEqual(saved["payload"], {"type": "generic", "body": "# body", "commit_oid": SHA_A})
        self.assertEqual(saved["auth"], "Bearer t0ken")
        # The pull request is read before the write.
        self.assertEqual([r.get_method() for r in github.requests], ["GET", "PUT"])

    def test_a_late_run_for_an_older_commit_publishes_nothing(self):
        github = FakeGitHub(head=SHA_B)
        result = publish(_target(), "# body", SHA_A, "t0ken", opener=github)
        self.assertEqual(result.state, "skipped")
        self.assertEqual(result.head, SHA_B)
        self.assertEqual(github.saved, [])
        self.assertEqual([r.get_method() for r in github.requests], ["GET"])

    def test_head_comparison_ignores_case(self):
        github = FakeGitHub(head=SHA_A.upper())
        self.assertEqual(publish(_target(), "b", SHA_A, "t", opener=github).state, "published")

    def test_no_url_without_a_server_or_a_number(self):
        for server, number in (("", 3), ("https://github.com", None), ("https://github.com", "3")):
            with self.subTest(server=server, number=number):
                github = FakeGitHub(number=number)
                result = publish(_target(), "b", SHA_A, "t", server=server, opener=github)
                self.assertEqual(result.state, "published")
                self.assertEqual(result.url, "")

    def test_refusals(self):
        github = FakeGitHub()
        with self.assertRaises(PRArtifactError):
            publish(_target(), "b", SHA_A, "", opener=github)
        with self.assertRaises(PRArtifactError):
            publish(ReviewTarget("gitlab", "g/p", 1, "https://gitlab.com/api/v4"), "b", SHA_A,
                    "t", opener=github)
        with self.assertRaises(PRArtifactError):
            publish(_target(), "b", "abc", "t", opener=github)
        self.assertEqual(github.requests, [])
        with self.assertRaises(PRArtifactError):
            publish(_target(), "b", SHA_A, "t", opener=FakeGitHub(head="not-a-sha"))

    def test_api_errors_raise(self):
        error = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        with self.assertRaises(PRCommentError):
            publish(_target(), "b", SHA_A, "t", opener=FakeGitHub(put_error=error))


class TestPublishReview(_StoreCase):
    def publish(self, github: FakeGitHub, *, store: bool = True,
                **env: str) -> tuple[object, str]:
        err = io.StringIO()
        report = self.report(_edited_after_tests(self.store))
        with self.pr_env(**env):
            result = publish_review(report, store=self.store if store else None,
                                    branch=BRANCH, opener=github, out=err)
        return result, err.getvalue()

    def test_publishes_the_packet_then_the_review_that_links_it(self):
        github = FakeGitHub(head=SHA_A)
        result, err = self.publish(github, GITHUB_SERVER_URL="https://github.com",
                                   GITHUB_RUN_ID="5")
        packet_url = f"https://github.com/{REPO}/pull/{PULL}/artifacts/3"
        review_url = f"https://github.com/{REPO}/pull/{PULL}/artifacts/4"
        self.assertEqual(result.state, "published")
        self.assertEqual((result.url, result.packet_url), (review_url, packet_url))
        self.assertEqual(err.splitlines(), [
            f"{PACKET_PUBLISHED} of pull request #{PULL} for commit {SHA_A[:12]}: {packet_url}",
            f"{PUBLISHED} of pull request #{PULL} for commit {SHA_A[:12]}: {review_url}",
        ])
        [packet] = github.named(PACKET_NAME)
        self.assertEqual(packet["path"],
                         f"/repos/{REPO}/pulls/{PULL}/artifacts/agent-trace%20evidence%20packet")
        self.assertEqual(packet["payload"]["type"], "embedded_html")
        self.assertEqual(packet["payload"]["commit_oid"], SHA_A)
        [review] = github.named(ARTIFACT_NAME)
        self.assertEqual(review["payload"]["type"], "generic")
        self.assertEqual(review["payload"]["commit_oid"], SHA_A)
        body = review["payload"]["body"]
        self.assertIn(f"https://github.com/{REPO}/commit/{SHA_A}", body)
        self.assertIn(f"https://github.com/{REPO}/actions/runs/5", body)
        self.assertIn(f"in the [evidence packet]({packet_url}) for session `edit0001aaaa`", body)
        self.assertIn("⚠️ 1 file, not run again", body)
        for text in (body, packet["payload"]["body"]):
            self.assertNotIn(SECRET_PROMPT, text)
            self.assertNotIn("zebra", text)
            self.assertNotIn("hunter2", text)

    def test_the_packet_is_privacy_minimized_and_self_contained(self):
        github = FakeGitHub(head=SHA_A)
        self.publish(github)
        html = github.named(PACKET_NAME)[0]["payload"]["body"]
        self.assertIn("<title>agent-trace: edit0001aaaa</title>", html)
        self.assertIn("Privacy-minimized", html)
        self.assertNotIn("Full content", html)
        self.assertNotIn("auth.py", html)
        self.assertNotIn("python -m", html)
        self.assertNotRegex(html, r'(?:src|href)="https?://')

    def test_a_packet_that_fails_leaves_the_review_published(self):
        error = urllib.error.HTTPError("u", 413, "Payload Too Large", {}, None)
        github = FakeGitHub(head=SHA_A, put_error=error, fail=(PACKET_NAME,))
        result, err = self.publish(github, GITHUB_SERVER_URL="https://github.com")
        self.assertEqual(result.state, "published")
        self.assertEqual(result.packet_url, "")
        first, second = err.splitlines()
        self.assertTrue(first.startswith(f"{PACKET_FAILED}: "), first)
        self.assertIn("too large", first)
        self.assertTrue(second.startswith(f"{PUBLISHED} of pull request #{PULL}"), second)
        [review] = github.named(ARTIFACT_NAME)
        self.assertNotIn("evidence packet](", review["payload"]["body"])

    def test_no_packet_without_a_store_or_a_session_in_it(self):
        github = FakeGitHub(head=SHA_A)
        result, err = self.publish(github, store=False)
        self.assertEqual(result.state, "published")
        self.assertEqual(err.splitlines()[0],
                         f"{NO_PACKET}: no linked session is in the trace store.")
        self.assertEqual(github.named(PACKET_NAME), [])
        # A session read from an Entire checkpoint or a review note is not in
        # the trace store, so it has no packet.
        report = self.report(_edited_after_tests(self.store))
        for link in ("entire_checkpoint", "note"):
            with self.subTest(link=link):
                linked = replace(report, sessions=(LinkedSession("edit0001aaaa", link),))
                self.assertEqual(packet_session(linked), "")
        self.assertEqual(packet_session(report), "edit0001aaaa")
        self.assertEqual(packet_session(self.report()), "")

    def test_render_packet_refuses_a_session_share_refuses(self):
        with self.assertRaises(PRArtifactError):
            render_packet(self.store, "missing00000")

    def test_head_moved_line(self):
        github = FakeGitHub(head=SHA_B)
        result, err = self.publish(github)
        self.assertEqual(result.state, "skipped")
        self.assertEqual(err.count("\n"), 1)
        self.assertTrue(err.startswith(f"{NOT_PUBLISHED}: pull request #{PULL}'s head is now "
                                       f"{SHA_B[:12]}, not the reviewed commit {SHA_A[:12]}."))
        # Neither the packet nor the review is published.
        self.assertEqual(github.saved, [])

    def test_failures_are_one_line_each_and_never_raise(self):
        cases = (
            (urllib.error.HTTPError("u", 403, "Forbidden", {}, None), "pull-requests: write"),
            (urllib.error.HTTPError("u", 404, "Not Found", {}, None), "public preview"),
            (urllib.error.HTTPError("u", 422, "Unprocessable", {}, None), "refused the artifact"),
            (urllib.error.URLError("down"), "request failed"),
        )
        for error, hint in cases:
            with self.subTest(error=error):
                result, err = self.publish(FakeGitHub(put_error=error))
                self.assertIsNone(result)
                packet, review = err.splitlines()
                self.assertTrue(packet.startswith(f"{PACKET_FAILED}: "), packet)
                self.assertTrue(review.startswith(f"{FAILED}: "), review)
                self.assertIn(hint, review)
                self.assertNotIn("t0ken", err)
        error = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        result, err = self.publish(FakeGitHub(get_error=error))
        self.assertIsNone(result)
        self.assertEqual(err.count("\n"), 1)
        self.assertTrue(err.startswith(f"{FAILED}: "), err)

    def test_an_unexpected_error_is_one_line(self):
        with patch("agent_trace.pr_artifact.render_artifact", side_effect=KeyError("x")):
            result, err = self.publish(FakeGitHub(), store=False)
        self.assertIsNone(result)
        self.assertEqual(err.splitlines()[-1], f"{FAILED}: unexpected KeyError.")
        with patch("agent_trace.pr_artifact.render_packet", side_effect=KeyError("x")):
            result, err = self.publish(FakeGitHub())
        self.assertEqual(result.state, "published")
        self.assertEqual(err.splitlines()[0], f"{PACKET_FAILED}: unexpected KeyError.")

    def test_no_token(self):
        err = io.StringIO()
        with _env(GITHUB_EVENT_PATH=self.event(), GITHUB_REPOSITORY=REPO):
            self.assertIsNone(publish_review(self.report(), opener=FakeGitHub(), out=err))
        self.assertEqual(err.getvalue(), f"{FAILED}: set GITHUB_TOKEN or GH_TOKEN.\n")

    def test_example_two_revisions_keep_their_own_reports(self):
        # Revision A: pytest passed, then an edit. Revision B: pytest again.
        github = FakeGitHub(head=SHA_A)
        report_a = self.report(_edited_after_tests(self.store))
        report_b = self.report(_rerun_after_edit(self.store))
        err = io.StringIO()
        with self.pr_env(head=SHA_A):
            publish_review(report_a, store=self.store, branch=BRANCH, opener=github, out=err)
        github.head = SHA_B
        with self.pr_env(head=SHA_B):
            publish_review(report_b, store=self.store, branch=BRANCH, opener=github, out=err)
        # A late run for A, after the push of B, publishes nothing.
        with self.pr_env(head=SHA_A):
            publish_review(report_a, store=self.store, branch=BRANCH, opener=github, out=err)
        first, second = github.named(ARTIFACT_NAME)
        self.assertEqual(first["payload"]["commit_oid"], SHA_A)
        self.assertIn("⚠️ 1 file, not run again", first["payload"]["body"])
        self.assertEqual(second["payload"]["commit_oid"], SHA_B)
        url = f"https://github.com/{REPO}/pull/{PULL}/artifacts/3"
        self.assertIn(f"| `pytest` [Step 7]({url}#p-s10) | test | 2 | ✅ passed | 0 | none |",
                      second["payload"]["body"])
        packet_a, packet_b = github.named(PACKET_NAME)
        self.assertEqual(packet_a["payload"]["commit_oid"], SHA_A)
        self.assertIn("edit0001aaaa", packet_a["payload"]["body"])
        self.assertEqual(packet_b["payload"]["commit_oid"], SHA_B)
        self.assertIn("rerun001aaaa", packet_b["payload"]["body"])
        self.assertIn(NOT_PUBLISHED, err.getvalue().splitlines()[-1])


class TestRecordedCheckSteps(_StoreCase):
    def publish(self, report, *, number=3):
        github = FakeGitHub(number=number)
        err = io.StringIO()
        with self.pr_env():
            result = publish_review(report, store=self.store, branch=BRANCH, opener=github, out=err)
        self.assertEqual(result.state, "published", err.getvalue())
        [review] = github.named(ARTIFACT_NAME)
        packets = github.named(PACKET_NAME)
        return (review["payload"]["body"], packets[0]["payload"]["body"] if packets else "",
                err.getvalue())

    def test_only_review_labels_and_attributed_outcomes_reach_minimized_steps(self):
        b = _Builder(self.store, "checks01aaaa")
        call = b.tool("Bash", command="python3 -m unittest test_private --token hunter2",
                      result="{'stdout': 'private-output', 'exit_code': 0}")
        call.data["checks"] = [{"label": "forged-name", "kind": "test", "outcome": "passed"}]
        b.tool("Bash", command="ruff check secret_file.py", result="exit code 1")
        b.tool("Bash", command="go test ./private", result="private-output")
        b.tool("Bash", command="pytest | tail -1", result="exit code 0")
        b.tool("Bash", command="echo pytest", result="exit code 0")
        sid = b.save()
        packet = build_evidence_packet(self.store, sid)
        self.assertEqual(packet.events[1].data["checks"], [
            {"kind": "test", "label": "unittest", "outcome": "passed"},
        ])
        self.assertNotIn("checks", packet.events[9].data)
        self.assertEqual(self.store.load_events(sid)[1].data, call.data)
        html = render_packet(self.store, sid)
        for text in ("Test run: unittest (passed)", "Check: ruff (failed)",
                     "Test run: go test (exit status not recorded)", "Test run: pytest (outcome unknown)",
                     "Ran a command", "Fixed check labels"):
            self.assertIn(text, html)
        for text in ("python3 -m", "test_private", "hunter2", "private-output", "forged-name",
                     "secret_file.py", "./private", "tail -1", "Test run: pytest (passed)"):
            self.assertNotIn(text, html)

    def test_two_checks_share_one_call_and_a_masked_summary_keeps_its_result(self):
        b = _Builder(self.store, "checks02aaaa")
        b.tool("Bash", command="ruff check . && mypy .", result="exit code 0")
        b.tool("Bash", command="pytest | tail -1", result="== 1 failed in 0.1s ==\nexit code 0")
        body, html, _ = self.publish(self.report(b.save()))
        self.assertIn("Check: ruff (passed) · Check: mypy (passed)", html)
        self.assertIn("Test run: pytest (failed from runner summary)", html)
        self.assertIn("Runner failure recorded", html)
        self.assertNotIn('pill-green">No failures', html)
        self.assertNotIn("<dt>Status</dt><dd>OK</dd>", html)
        self.assertEqual(body.count("[Step 2]("), 2)
        self.assertEqual(body.count("#p-s1)"), 2)
        self.assertIn("[Step 3](", body)
        self.assertIn("#p-s3)", body)
        self.assertIn('data-check-step="3"', html)
        self.assertIn("Step 3 · Test run: pytest", html)
        self.assertIn("search the packet", body)

    def test_conflicting_status_is_not_missing(self):
        b = _Builder(self.store, "checks07aaaa")
        b.tool("Bash", command="pytest")
        b.events[-1].data = {"exit_code": 0, "success": False}
        html = render_packet(self.store, b.save())
        self.assertIn("Conflicting exit status", html)
        self.assertNotIn("Exit status not recorded", html)

    def test_link_follows_completion_order_and_points_at_the_call_panel(self):
        b = _Builder(self.store, "checks03aaaa")
        first = b.tool("Bash", command="pytest first", result=None)
        second = b.tool("Bash", command="pytest second", result=None)
        b.add(EventType.TOOL_RESULT, parent=second.event_id, exit_code=0)
        b.add(EventType.TOOL_RESULT, parent=first.event_id, exit_code=1)
        body, html, _ = self.publish(self.report(b.save()))
        self.assertIn(f"[Step 2](https://github.com/{REPO}/pull/{PULL}/artifacts/3#p-s1)", body)
        self.assertIn("| test | 2 | ❌ failed | 1 |", body)
        panel = html.split('id="p-s1"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Step 2 · Test run: pytest (failed)", panel)
        self.assertNotIn("#p-s2)", body)

    def test_latest_run_in_another_session_has_no_link_to_an_older_run(self):
        a = _Builder(self.store, "checks04aaaa")
        a.tool("Bash", command="pytest", result="exit code 0")
        a.tool("Bash", command="ruff", result=None)
        b = _Builder(self.store, "checks05aaaa", start=2000)
        b.tool("Bash", command="pytest", result="exit code 0")
        body, html, _ = self.publish(self.report(a.save(), b.save()))
        self.assertIn("| `pytest` | test | 2 |", body)
        self.assertIn("| `ruff` [Step 3](", body)
        self.assertNotIn("#p-s1)", body)
        self.assertIn("Step 3 · Check: ruff (exit status not recorded)", html)

    def test_changed_snapshot_does_not_publish_or_link_a_different_packet(self):
        b = _Builder(self.store, "checks06aaaa")
        b.tool("Bash", command="pytest", result="exit code 0")
        report = self.report(b.save(end=False))
        self.store.append_event(b.session_id, b.prompt("later prompt"))
        body, html, err = self.publish(report)
        self.assertIn("session changed after review", err)
        self.assertEqual(html, "")
        self.assertIn("| `pytest` | test | 1 |", body)
        self.assertNotIn("[Step ", body)

    def test_missing_packet_url_leaves_table_unlinked(self):
        body, html, _ = self.publish(self.report(_edited_after_tests(self.store)), number=None)
        self.assertIn("Test run: pytest", html)
        self.assertNotIn("[Step ", body)
        self.assertNotIn("search the packet", body)


class TestReviewFlag(_StoreCase):
    def run_review(self, *argv: str, **env: str) -> tuple[int, str, str]:
        args = build_parser().parse_args(["--trace-dir", str(self.store.base_dir), "review", *argv])
        out, err = io.StringIO(), io.StringIO()
        with self.pr_env(**env), redirect_stdout(out), redirect_stderr(err), \
                patch("agent_trace.reviewability.current_branch", return_value=BRANCH), \
                patch("agent_trace.reviewability.pr_changed_files", return_value=None):
            code = cmd_review(args)
        return code, out.getvalue(), err.getvalue()

    def test_flag_is_parsed(self):
        self.assertTrue(build_parser().parse_args(["review", "--pr-artifact"]).pr_artifact)
        self.assertFalse(build_parser().parse_args(["review"]).pr_artifact)

    def test_publishes_and_keeps_the_exit_code(self):
        _edited_after_tests(self.store)
        github = FakeGitHub(head=SHA_A)
        with patch("agent_trace.pr_artifact._request_json",
                   lambda method, url, token, **kw: _fake_json(github, method, url, kw)):
            for argv, expected in ((("--fail-on", "partial"), 1), (("--fail-on", "none"), 0)):
                with self.subTest(argv=argv):
                    code, out, err = self.run_review("--format", "markdown", "--pr-artifact", *argv)
                    self.assertEqual(code, expected)
                    self.assertIn(PUBLISHED, err)
                    # stdout is the review Markdown, unchanged by the flag.
                    self.assertTrue(out.startswith("## agent-trace reviewability\n"))
                    self.assertIn(out.split("\n", 1)[1].strip(),
                                  github.saved[-1]["payload"]["body"])

    def test_a_failed_publish_never_changes_the_exit_code(self):
        _edited_after_tests(self.store)
        for argv, expected in ((("--fail-on", "partial"), 1), (("--fail-on", "none"), 0)):
            with self.subTest(argv=argv):
                code, out, err = self.run_review("--pr-artifact", *argv, GITHUB_TOKEN="")
                self.assertEqual(code, expected)
                self.assertIn(f"{FAILED}: set GITHUB_TOKEN or GH_TOKEN.", err)
                self.assertIn("Reviewability:", out)

    def test_the_review_prints_in_full_when_publishing_breaks(self):
        _edited_after_tests(self.store)
        github = FakeGitHub(head=SHA_A)
        with patch("agent_trace.pr_artifact.render_artifact", side_effect=TypeError("x")), \
                patch("agent_trace.pr_artifact._request_json",
                      lambda method, url, token, **kw: _fake_json(github, method, url, kw)):
            code, out, err = self.run_review("--format", "markdown", "--pr-artifact",
                                             "--fail-on", "partial")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("## agent-trace reviewability\n"))
        self.assertIn("| ❌ | Validation | **partial** (fails) |", out)
        self.assertTrue(out.rstrip().endswith("</sub>"))
        self.assertIn(f"{FAILED}: unexpected TypeError.", err)

    def test_without_the_flag_nothing_is_published(self):
        _edited_after_tests(self.store)
        with patch("agent_trace.pr_artifact.publish_review") as publish_mock:
            code, _, err = self.run_review("--fail-on", "none")
        self.assertEqual(code, 0)
        publish_mock.assert_not_called()
        self.assertNotIn("Artifacts tab", err)


def _fake_json(github: FakeGitHub, method: str, url: str, kw: dict) -> object:
    """Answer _request_json from the FakeGitHub opener."""
    import urllib.request

    data = json.dumps(kw["payload"]).encode() if kw.get("payload") is not None else None
    request = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": "Bearer t0ken"})
    with github(request) as response:
        return json.loads(response.read())


class TestActionWiring(unittest.TestCase):
    def test_input_output_and_env(self):
        action = (ROOT / "action.yml").read_text(encoding="utf-8")
        # Opt-in: off unless the workflow turns it on.
        self.assertRegex(
            action, r'\n  publish-pr-artifact:\n    description: [^\n]+\n    default: "false"\n')
        self.assertIn("  pr-artifact-url:\n", action)
        self.assertIn("value: ${{ steps.review.outputs.pr-artifact-url }}", action)
        self.assertIn("  pr-artifact-packet-url:\n", action)
        self.assertIn("value: ${{ steps.review.outputs.pr-artifact-packet-url }}", action)
        self.assertEqual(action.count("PUBLISH_PR_ARTIFACT: ${{ inputs.publish-pr-artifact }}"), 1)
        check = action.split('scripts/pr-evidence.sh" check')[0].rsplit("\n    - name:", 1)[1]
        self.assertIn("PUBLISH_PR_ARTIFACT: ${{ inputs.publish-pr-artifact }}", check)
        self.assertIn("GITHUB_TOKEN: ${{ inputs.github-token }}", check)
        self.assertNotIn("—", action)
        script = SCRIPT.read_text(encoding="utf-8")
        # The script matches the lines review writes.
        self.assertIn(f"'^{PUBLISHED}'", script)
        self.assertIn(f"'^{NOT_PUBLISHED}'", script)
        self.assertNotIn("—", script)


_SHIM = """#!{python}
import json, os, sys
sys.path.insert(0, {src!r})
args = sys.argv[1:]
with open(os.environ["SHIM_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
from agent_trace.cli import main
sys.argv = ["agent-strace"] + args
main()
"""


class _FakeAPI(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, head: str) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.head = head
        self.put_status = 201
        self.lock = threading.Lock()
        self.puts: list[dict] = []
        self.numbers: dict[str, int] = {}

    def handle_error(self, request, client_address) -> None:
        pass


class _Handler(BaseHTTPRequestHandler):
    server: _FakeAPI

    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, body: object) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == f"/repos/{REPO}/pulls/{PULL}":
            self.reply(200, {"number": PULL, "head": {"sha": self.server.head}})
        else:
            self.reply(404, {"message": "Not Found"})

    def do_PUT(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length))
        name = urllib.parse.unquote(self.path.rsplit("/", 1)[-1])
        with self.server.lock:
            self.server.puts.append({"path": self.path, "name": name, "payload": payload,
                                     "auth": self.headers.get("Authorization")})
            number = self.server.numbers.setdefault(name, 4 + len(self.server.numbers))
        if self.server.put_status >= 400:
            self.reply(self.server.put_status, {"message": "Forbidden"})
        else:
            self.reply(self.server.put_status, {"id": 1, "number": number, "name": name})


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class TestActionScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.work = root / "work"
        self.work.mkdir()
        self.trace_dir = self.work / ".agent-traces"
        self.store = TraceStore(str(self.trace_dir))
        bin_dir = root / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "agent-strace"
        shim.write_text(_SHIM.format(python=sys.executable, src=str(ROOT / "src")))
        shim.chmod(0o755)
        self.log = root / "calls.log"
        self.output = root / "github_output"
        self.event = root / "event.json"
        self.event.write_text(json.dumps({"pull_request": {"number": PULL, "head": {"sha": SHA_A}}}))
        self.api = _FakeAPI(SHA_A)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        self.env = without_telemetry({
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": self.tmp.name,
            "TMPDIR": self.tmp.name,
            "SHIM_LOG": str(self.log),
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_HEAD_REF": BRANCH,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": str(self.event),
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_API_URL": self.api.url,
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_TOKEN": "t0ken",
            "PR_BASE_REPOSITORY": REPO,
            "PR_HEAD_REPOSITORY": REPO,
            "AGENT_TRACE_DIR": str(self.trace_dir),
            "PR_EVIDENCE_DIR": str(root / "out"),
            "COGNITIVE_DEBT_MODE": "false",
            "REVIEW_NOTE": "false",
            "REVIEW_FAIL_ON": "none",
        })

    def run_check(self, **env: str) -> subprocess.CompletedProcess:
        self.output.write_text("")
        self.log.unlink(missing_ok=True)
        return subprocess.run(
            ["bash", str(SCRIPT), "check"], cwd=self.work, env={**self.env, **env},
            capture_output=True, text=True, timeout=120,
        )

    def outputs(self) -> dict[str, str]:
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines() if line)

    def review_calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [row for row in rows if "review" in row and "--evidence-packet" in row]

    def test_off_by_default(self):
        _edited_after_tests(self.store)
        checked = self.run_check()
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertNotIn("--pr-artifact", json.dumps(self.review_calls()))
        self.assertEqual(self.api.puts, [])
        self.assertNotIn("pr-artifact-url", self.outputs())

    def test_publishes_review_md_for_the_head_commit(self):
        _edited_after_tests(self.store)
        checked = self.run_check(PUBLISH_PR_ARTIFACT="true")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        json_run, markdown_run = self.review_calls()
        self.assertNotIn("--pr-artifact", json_run)
        self.assertIn("--pr-artifact", markdown_run)
        packet, put = self.api.puts
        self.assertEqual(packet["name"], PACKET_NAME)
        self.assertEqual(packet["payload"]["type"], "embedded_html")
        self.assertEqual(packet["payload"]["commit_oid"], SHA_A)
        self.assertIn("Privacy-minimized", packet["payload"]["body"])
        self.assertNotIn("hunter2", packet["payload"]["body"])
        self.assertEqual(put["path"], f"/repos/{REPO}/pulls/{PULL}/artifacts/agent-trace%20review")
        self.assertEqual(put["payload"]["commit_oid"], SHA_A)
        self.assertEqual(put["payload"]["type"], "generic")
        self.assertEqual(put["auth"], "Bearer t0ken")
        out = self.outputs()
        self.assertEqual(out["pr-artifact-packet-url"],
                         f"https://github.com/{REPO}/pull/{PULL}/artifacts/4")
        self.assertEqual(out["pr-artifact-url"],
                         f"https://github.com/{REPO}/pull/{PULL}/artifacts/5")
        self.assertIn(f"[evidence packet]({out['pr-artifact-packet-url']})",
                      put["payload"]["body"])
        self.assertEqual(out["review-result"], "pass")
        # The artifact holds the same review Markdown as review.md.
        markdown = Path(out["review-markdown-path"]).read_text(encoding="utf-8")
        self.assertIn(markdown.split("\n", 1)[1].strip(), put["payload"]["body"])
        self.assertIn("⚠️ 1 file, not run again", put["payload"]["body"])
        self.assertNotIn("hunter2", put["payload"]["body"])
        self.assertNotIn(SECRET_PROMPT, put["payload"]["body"])
        self.assertIn(PUBLISHED, checked.stderr)
        self.assertNotIn("::warning::", checked.stdout)
        self.assertEqual(list(Path(self.tmp.name).glob("agent-trace-pr-artifact-*")), [])

    def test_a_moved_head_is_a_notice(self):
        _edited_after_tests(self.store)
        self.api.head = SHA_B
        checked = self.run_check(PUBLISH_PR_ARTIFACT="true")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual(self.api.puts, [])
        self.assertIn("::notice::The pull request's head moved on", checked.stdout)
        self.assertNotIn("::warning::", checked.stdout)
        self.assertNotIn("pr-artifact-url", self.outputs())

    def test_a_failed_publish_is_a_warning_and_keeps_the_result(self):
        _edited_after_tests(self.store)
        self.api.put_status = 403
        for fail_on, code, result in (("none", 0, "pass"), ("partial", 1, "fail")):
            with self.subTest(fail_on=fail_on):
                checked = self.run_check(PUBLISH_PR_ARTIFACT="true", REVIEW_FAIL_ON=fail_on)
                self.assertEqual(checked.returncode, code, checked.stdout + checked.stderr)
                self.assertIn("::warning::The review was not published to the pull request's "
                              "Artifacts tab.", checked.stdout)
                self.assertIn("::warning::The evidence packet was not published",
                              checked.stdout)
                self.assertNotIn("::error::", checked.stdout)
                self.assertEqual(self.outputs()["review-result"], result)
                self.assertIn("pull-requests: write", checked.stderr)
                self.assertNotIn("t0ken", checked.stdout + checked.stderr)

    def test_review_error_is_a_warning(self):
        _edited_after_tests(self.store)
        checked = self.run_check(PUBLISH_PR_ARTIFACT="true", REVIEW_FAIL_ON="nonsense")
        self.assertEqual(checked.returncode, 2)
        self.assertIn("::warning::The review ended in error, so it was not published", checked.stdout)
        self.assertEqual(self.api.puts, [])

    def test_forks_and_other_events_are_skipped(self):
        _edited_after_tests(self.store)
        forked = self.run_check(PUBLISH_PR_ARTIFACT="true", PR_HEAD_REPOSITORY="fork/demo")
        self.assertEqual(forked.returncode, 0, forked.stdout + forked.stderr)
        self.assertIn("::notice::Skipping the PR artifact for a fork", forked.stdout)
        self.assertNotIn("--pr-artifact", json.dumps(self.review_calls()))
        pushed = self.run_check(PUBLISH_PR_ARTIFACT="true", GITHUB_EVENT_NAME="push")
        self.assertEqual(pushed.returncode, 0, pushed.stdout + pushed.stderr)
        self.assertIn("::notice::publish-pr-artifact is true, but a push run", pushed.stdout)
        self.assertNotIn("--pr-artifact", json.dumps(self.review_calls()))
        self.assertEqual(self.api.puts, [])

    def test_invalid_value_fails_the_step(self):
        bad = self.run_check(PUBLISH_PR_ARTIFACT="yes")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("::error::publish-pr-artifact must be true or false.", bad.stdout)


if __name__ == "__main__":
    unittest.main()
