"""Tests for checking test claims against runs and CI (ci_crosscheck.py)."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from agent_trace.ci_crosscheck import (
    CACHE_ENV,
    CIResult,
    _CIReadError,
    apply_crosscheck,
    ci_line,
    ci_note_lines,
    claim_phrase,
    classify_ci,
    head_sha,
    read_ci,
)
from agent_trace.models import EventType
from agent_trace.review_gate import render_junit
from agent_trace.reviewability import (
    Finding,
    LinkedSession,
    Threshold,
    build_report,
    format_text,
    render_markdown,
)
from agent_trace.store import TraceStore

try:
    from test_reviewability import BRANCH, _Builder
except ImportError:  # pragma: no cover - run as a package module
    from tests.test_reviewability import BRANCH, _Builder

SHA = "a1b2c3d" + "0" * 33
REPO = "octo/demo"
_CI_ENV = ("GITHUB_", "GH_", "CI_", "SYSTEM_", "BITBUCKET_", "GERRIT_", "BUILD_")


def _env(**extra: str):
    """Patch os.environ to hold no CI variables but *extra*."""
    base = {key: value for key, value in os.environ.items()
            if not key.startswith(_CI_ENV) and key != CACHE_ENV}
    base.update(extra)
    return patch.dict(os.environ, base, clear=True)


def _run(name: str, conclusion: str | None = "success", status: str = "completed",
         url: str = "") -> dict:
    return {"name": name, "status": status, "conclusion": conclusion,
            "details_url": url, "html_url": ""}


def _status(context: str, state: str) -> dict:
    return {"context": context, "state": state}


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
    """An opener that answers the check-runs and status endpoints."""

    def __init__(self, check_runs=(), statuses=(), *, error: Exception | None = None,
                 status_total: int | None = None, check_body: object = None,
                 status_history=(), history_error: Exception | None = None):
        self.check_runs = list(check_runs)
        self.statuses = list(statuses)
        self.error = error
        self.status_total = status_total
        self.check_body = check_body
        self.status_history = list(status_history)
        self.history_error = history_error
        self.requests: list = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        url = urllib.parse.urlsplit(request.full_url)
        query = urllib.parse.parse_qs(url.query)
        if url.path.endswith("/check-runs"):
            if self.check_body is not None:
                return _Response(json.dumps(self.check_body).encode())
            page, per = int(query["page"][0]), int(query["per_page"][0])
            body = {"total_count": len(self.check_runs),
                    "check_runs": self.check_runs[(page - 1) * per:page * per]}
        elif url.path.endswith("/statuses"):
            if self.history_error is not None:
                raise self.history_error
            page, per = int(query["page"][0]), int(query["per_page"][0])
            body = self.status_history[(page - 1) * per:page * per]
        elif url.path.endswith("/status"):
            total = self.status_total if self.status_total is not None else len(self.statuses)
            body = {"state": "x", "total_count": total, "statuses": self.statuses}
        else:  # pragma: no cover - a wrong URL fails the test
            raise AssertionError(request.full_url)
        return _Response(json.dumps(body).encode())

    def urls(self) -> list[str]:
        return [request.full_url for request in self.requests]


def _no_network(*args, **kwargs):
    raise AssertionError("no network call expected")


class _PREnv(unittest.TestCase):
    """A GitHub pull request job: repository, token and the head commit."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        event = Path(self.tmp.name) / "event.json"
        event.write_text(json.dumps({"pull_request": {"head": {"sha": SHA}}}))
        self.pr_env = {"GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "t0ken",
                       "GITHUB_EVENT_PATH": str(event)}

    def read(self, opener, **env) -> tuple[CIResult, str]:
        err = io.StringIO()
        with _env(**{**self.pr_env, **env}), redirect_stderr(err):
            result = read_ci(cwd=self.tmp.name, opener=opener)
        return result, err.getvalue()


class TestClaimPhrase(unittest.TestCase):
    def test_claims(self):
        cases = {
            "All tests pass.": "All tests pass",
            "Done! All 42 tests passed!": "All 42 tests passed",
            "The tests are now passing": "The tests are now passing",
            "Done. The test suite is green.": "The test suite is green",
            "===== 42 passed in 1.23s =====": "42 passed",
            "Tests: 12 passed, 12 total": "12 passed",
            "- all unit tests passed": "all unit tests passed",
            "pytest passes": "pytest passes",
            "The e2e tests pass.": "The e2e tests pass",
            "42/42 tests passed": "tests passed",
            "All tests pass thanks to the fix.": "All tests pass",
            "Tests passed after I switched to Python 3.12.": "Tests passed",
            "All tests pass and I pushed to main.": "All tests pass",
        }
        for text, phrase in cases.items():
            with self.subTest(text=text):
                self.assertEqual(claim_phrase(text), phrase)

    def test_not_claims(self):
        for text in (
            "Do the tests pass?",
            "Tests did not pass.",
            "Tests don't pass yet",
            "Tests will pass once this is merged.",
            "The tests pass if you set X.",
            "Make sure all tests pass.",
            "You should verify the tests pass.",
            "All tests passed before my change.",
            "No regressions: all tests pass.",
            "3 passed, 1 failed",
            "42 passed, 1 error",
            "0 passed",
            "1/42 tests passed",
            "3 of 4 tests passed",
            "3 checks passed",
            "Contests pass",
            "tests failed",
            "None of the tests pass yet.",
            "Neither test passes.",
            "Only 3 tests passed.",
            "Most tests pass; 2 are flaky and I skipped them.",
            "Only the unit tests pass; the e2e suite is still broken.",
            "I added the test password to the fixtures.",
            "Added a test passthrough for the proxy.",
            "The new test passes an empty list to parse() and asserts it returns None.",
            "The new test passes an empty list to parse().",
            "The fixture test passes config to the loader.",
            "The test passes invalid input to the parser.",
            "The new test passes malformed JSON to load().",
            "The test passes mock objects into the constructor.",
            "The test passes 42 to parse().",
            "The test passes [] to parse().",
            "The tests are greenish",
            "",
        ):
            with self.subTest(text=text):
                self.assertEqual(claim_phrase(text), "")
        self.assertEqual(claim_phrase(None), "")
        self.assertEqual(claim_phrase(["All tests pass"]), "")

    def test_keeps_the_last_claim_and_only_its_phrase(self):
        text = ("Refactored the zebra-quartz-77 module. All tests pass.\n"
                "Is the build ok? Then I reran it: 17 passed in 0.5s.")
        self.assertEqual(claim_phrase(text), "17 passed")
        long_word = "x" + "-y" * 60
        self.assertLessEqual(len(claim_phrase(f"All {long_word} tests pass.")), 80)

    def test_long_text_is_fast(self):
        start = time.perf_counter()
        self.assertEqual(claim_phrase("a-" * 32768), "")
        self.assertEqual(claim_phrase(f"All {'a-' * 32768} tests pass."), "")
        self.assertEqual(claim_phrase(("x-" * 200 + " tests pass. ") * 100), "tests pass")
        self.assertLess(time.perf_counter() - start, 1.0)


class TestClassifyCI(unittest.TestCase):
    def test_conclusions_and_statuses(self):
        runs = [_run("unit"), _run("docs", "skipped"), _run("info", "neutral"),
                _run("e2e", "timed_out"), _run("lint", "failure"), _run("old", "cancelled")]
        statuses = [_status("ci/a", "success"), _status("ci/b", "error"),
                    _status("ci/c", "failure"), _status("ci/d", "pending")]
        result = classify_ci(SHA, REPO, runs, statuses)
        self.assertEqual(result.state, "failed")
        self.assertEqual(result.failed, ("ci/b", "ci/c", "e2e", "lint", "old"))
        self.assertEqual(result.pending, ("ci/d",))
        self.assertEqual((result.ok, result.failed_count, result.pending_count), (4, 5, 1))

    def test_state_order(self):
        self.assertEqual(classify_ci(SHA, REPO, [_run("a")], []).state, "passed")
        self.assertEqual(classify_ci(SHA, REPO, [_run("a"), _run("b", None, "queued")],
                                     []).state, "pending")
        self.assertEqual(classify_ci(SHA, REPO, [], [_status("s", "pending"),
                                                     _status("t", "failure")]).state, "failed")
        self.assertEqual(classify_ci(SHA, REPO, [], []).state, "none")
        self.assertEqual(classify_ci(SHA, REPO, ["junk", None], [7]).state, "none")

    def test_own_workflow_run_is_ignored(self):
        own = "https://github.com/octo/demo/actions/runs/42/job/9"
        other = "https://github.com/octo/demo/actions/runs/420/job/9"
        runs = [_run("unit"), _run("review", None, "in_progress", own)]
        result = classify_ci(SHA, REPO, runs, [], run_id="42")
        self.assertEqual((result.state, result.ignored), ("passed", 1))
        runs.append(_run("slow", None, "in_progress", other))
        self.assertEqual(classify_ci(SHA, REPO, runs, [], run_id="42").pending, ("slow",))
        # Without the run id the review job's own check is pending.
        self.assertEqual(classify_ci(SHA, REPO, runs[:2], []).state, "pending")
        # A finished check of this run still counts.
        done = [_run("unit", "failure", "completed", own)]
        self.assertEqual(classify_ci(SHA, REPO, done, [], run_id="42").state, "failed")

    def test_other_jobs_of_this_run_are_pending(self):
        job = "https://github.com/octo/demo/actions/runs/42/job/"
        review = _run("review", None, "in_progress", job + "1")
        queued = [review, _run("test", None, "queued", job + "2"), _run("lint")]
        result = classify_ci(SHA, REPO, queued, [], run_id="42")
        self.assertEqual((result.state, result.ignored, result.pending),
                         ("pending", 1, ("test",)))
        # Two running jobs of this run: either could be the review, so neither is ignored.
        running = [review, _run("test", None, "in_progress", job + "2"), _run("lint")]
        result = classify_ci(SHA, REPO, running, [], run_id="42")
        self.assertEqual((result.state, result.ignored, result.pending),
                         ("pending", 0, ("review", "test")))
        waiting = [_run("deploy", None, "waiting", job + "3")]
        self.assertEqual(classify_ci(SHA, REPO, waiting, [], run_id="42").pending, ("deploy",))

    def test_malformed_fields(self):
        runs = [{"name": {"a": 1}, "status": "completed", "conclusion": {"a": 1}},
                {"name": "x", "status": ["completed"], "conclusion": "success",
                 "details_url": {"u": 1}}]
        statuses = [{"context": ["c"], "state": {"s": 1}}]
        result = classify_ci(SHA, REPO, runs, statuses, run_id="42")
        self.assertEqual((result.state, result.failed, result.pending),
                         ("failed", ("unnamed",), ("x",)))
        self.assertEqual(result.failed_count, 2)

    def test_names_are_capped_and_inert_in_text(self):
        runs = [_run(f"job {n:02d}", "failure") for n in range(12)]
        runs.append(_run("evil\x1b[2J" + "x" * 200, "failure"))
        result = classify_ci(SHA, REPO, runs, [])
        data = result.to_dict()
        self.assertEqual(len(data["failed"]), 10)
        self.assertEqual(data["counts"]["failed"], 13)
        self.assertTrue(all(len(name) <= 100 for name in result.failed))
        self.assertEqual(result.sentence(), "CI on a1b2c3d failed: evil\\x1b[2J" + "x" * 92
                         + ", job 00, job 01, +10 more.")

    def test_post_merge_checks_and_statuses_are_annotated_without_changing_aggregate(self):
        merged_at = "2026-12-10T15:00:00Z"
        runs = [
            {**_run("unit"), "completed_at": "2026-12-10T14:58:00Z"},
            {**_run("lint"), "completed_at": "2026-12-10T15:00:00Z"},
            {**_run("docs"), "completed_at": "2026-12-10T15:03:22Z"},
            {**_run("naive"), "completed_at": "2026-12-10T15:10:00"},
        ]
        statuses = [
            {**_status("ci/before", "success"), "updated_at": "2026-12-10T14:59:00Z"},
            {**_status("ci/after", "success"), "updated_at": "2026-12-10T15:01:00Z"},
            {**_status("ci/still-running", "pending"), "updated_at": "2026-12-10T15:02:00Z"},
        ]
        result = classify_ci(SHA, REPO, runs, statuses, merged_at=merged_at)
        self.assertEqual(result.state, "pending")
        self.assertEqual(result.ok, 6)
        self.assertEqual(result.pending, ("ci/still-running",))
        self.assertEqual(result.post_merge, ("ci/after", "docs"))
        self.assertEqual(result.post_merge_count, 2)
        self.assertIn("Completed after merge: ci/after, docs.", result.sentence())

        # All passing, with one post-merge docs check: aggregate stays passed.
        passed = classify_ci(SHA, REPO, runs[:3], [], merged_at=merged_at)
        self.assertEqual((passed.state, passed.ok), ("passed", 3))
        self.assertEqual(passed.post_merge, ("docs",))
        self.assertEqual(
            ci_line({"crosscheck": {"ci": passed.to_dict()}}),
            "CI: passed on a1b2c3d; completed after merge: docs",
        )

        # Without merged_at, no post-merge annotation is emitted.
        no_merge = classify_ci(SHA, REPO, runs[:3], [])
        self.assertEqual(no_merge.post_merge, ())
        self.assertNotIn("post_merge", no_merge.to_dict())

    def test_post_merge_count_is_distinct_names(self):
        # Two workflows can each have a completed check run named "docs".
        merged_at = "2026-12-10T15:00:00Z"
        runs = [
            {**_run("docs"), "completed_at": "2026-12-10T15:01:00Z"},
            {**_run("docs"), "completed_at": "2026-12-10T15:02:00Z"},
        ]
        result = classify_ci(SHA, REPO, runs, [], merged_at=merged_at)
        self.assertEqual((result.post_merge, result.post_merge_count), (("docs",), 1))
        self.assertEqual(
            ci_line({"crosscheck": {"ci": result.to_dict()}}),
            "CI: passed on a1b2c3d; completed after merge: docs",
        )

        many = classify_ci(SHA, REPO, [
            {**_run(f"job {n:02}"), "completed_at": "2026-12-10T15:01:00Z"} for n in range(12)
        ], [], merged_at=merged_at)
        self.assertEqual(many.post_merge_count, 12)
        self.assertTrue(ci_line({"crosscheck": {"ci": many.to_dict()}}).endswith(
            "job 08, job 09, +2 more"))


class TestReadCI(_PREnv):
    def test_reads_the_pull_request_head(self):
        fake = FakeGitHub([_run("unit")], [_status("ci/lint", "success")])
        result, err = self.read(fake)
        self.assertEqual(err, "")
        self.assertEqual((result.state, result.sha, result.repo), ("passed", SHA, REPO))
        self.assertEqual(fake.urls(), [
            f"https://api.github.com/repos/{REPO}/commits/{SHA}/check-runs"
            "?per_page=100&filter=latest&page=1",
            f"https://api.github.com/repos/{REPO}/commits/{SHA}/status?per_page=100",
            f"https://api.github.com/repos/{REPO}/commits/{SHA}/statuses?per_page=100&page=1",
        ])
        self.assertEqual(fake.requests[0].get_header("Authorization"), "Bearer t0ken")

    def test_reports_earlier_failures_and_latest_descriptions_without_changing_ci(self):
        latest = [
            dict(_status("enterprise", "success"), id=300, description="Three tests failed"),
            dict(_status("unit", "success"), id=299, description="Passed after retest"),
            dict(_status("docs", "success"), id=298),
        ]
        history = [
            *latest,
            *[_status("unrelated", "failure")] * 97,
            dict(_status("enterprise", "error"), id=1),
            dict(_status("unit", "pending"), id=2),
        ]
        fake = FakeGitHub(statuses=latest, status_history=history)
        result, err = self.read(fake)
        self.assertEqual((result.state, result.ok, err), ("passed", 3, ""))
        notes = ci_note_lines({"crosscheck": {"ci": result.to_dict()}})
        self.assertEqual(notes, ["enterprise: error -> success; Three tests failed",
                                 "unit: Passed after retest"])
        self.assertTrue(fake.urls()[-1].endswith("/statuses?per_page=100&page=2"))

    def test_preserves_combined_result_when_history_is_unavailable(self):
        status = dict(_status("unit", "success"), description="Retest passed")
        fake = FakeGitHub(statuses=[status], history_error=urllib.error.URLError("down"))
        result, err = self.read(fake)
        self.assertEqual((result.state, result.ok, err), ("passed", 1, ""))
        line = ci_line({"crosscheck": {"ci": result.to_dict()}})
        self.assertEqual(ci_note_lines({"crosscheck": {"ci": result.to_dict()}}),
                         ["unit: Retest passed"])
        self.assertIn("status history incomplete", line)

    def test_reports_count_of_notes_omitted_by_preview(self):
        statuses = [
            dict(_status(f"lane-{n:02}", "success"), description="Done")
            for n in range(12)
        ]
        cache = Path(self.tmp.name) / "ci.json"
        first, _ = self.read(FakeGitHub(statuses=statuses), **{CACHE_ENV: str(cache)})
        again, _ = self.read(_no_network, **{CACHE_ENV: str(cache)})
        self.assertEqual(first, again)
        data = first.to_dict()
        self.assertEqual(len(data["status_notes"]), 10)
        self.assertEqual(data.get("status_notes_omitted"), 2)
        self.assertEqual(ci_note_lines({"crosscheck": {"ci": data}})[-1], "+2 more")

    def test_history_does_not_report_updates_newer_than_the_combined_snapshot(self):
        status = dict(_status("unit", "success"), id=50, description="Snapshot")
        fake = FakeGitHub(statuses=[status], status_history=[
            dict(_status("unit", "failure"), id=51),
            status,
            dict(_status("unit", "pending"), id=49),
        ])
        result, _ = self.read(fake)
        self.assertEqual(result.status_notes, ("unit: Snapshot",))

    def test_status_notes_and_history_limit_survive_cache(self):
        cache = Path(self.tmp.name) / "ci.json"
        status = dict(_status("unit", "success"), id=50, description="First line\nSecond line")
        history = [status, _status("unit", "failure"), *[_status("docs", "pending")] * 1000]
        fake = FakeGitHub(statuses=[status], status_history=history)
        first, _ = self.read(fake, **{CACHE_ENV: str(cache)})
        again, _ = self.read(_no_network, **{CACHE_ENV: str(cache)})
        self.assertEqual(again, first)
        self.assertTrue(again.status_history_incomplete)
        self.assertEqual(again.status_notes, (r"unit: failure -> success; First line\nSecond line",))
        self.assertTrue(fake.urls()[-1].endswith("/statuses?per_page=100&page=10"))

    def test_pages_and_truncation(self):
        fake = FakeGitHub([_run(f"r{n}") for n in range(250)])
        result, _ = self.read(fake)
        self.assertEqual((result.ok, result.truncated, len(fake.requests)), (250, False, 4))
        fake = FakeGitHub([_run(f"r{n}") for n in range(1001)])
        result, _ = self.read(fake)
        self.assertEqual((result.ok, result.truncated, len(fake.requests)), (1000, True, 11))
        fake = FakeGitHub([], [_status("s", "success")], status_total=150)
        result, _ = self.read(fake)
        self.assertEqual((result.state, result.truncated), ("passed", True))

    def test_api_url_and_run_id(self):
        own = "https://ghe.example/octo/demo/actions/runs/7/job/1"
        fake = FakeGitHub([_run("unit"), _run("review", None, "in_progress", own)])
        result, _ = self.read(fake, GITHUB_API_URL="https://ghe.example/api/v3/",
                              GITHUB_RUN_ID="7")
        self.assertTrue(fake.urls()[0].startswith(f"https://ghe.example/api/v3/repos/{REPO}/"))
        self.assertEqual((result.state, result.ignored), ("passed", 1))

    def test_unreadable(self):
        forbidden = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        cases = [
            ({"GITHUB_TOKEN": ""}, FakeGitHub(), "set GITHUB_TOKEN or GH_TOKEN"),
            ({}, FakeGitHub(error=forbidden), "HTTP 403: Forbidden"),
            ({}, FakeGitHub(error=urllib.error.URLError("down")), "API request failed"),
            ({}, FakeGitHub(check_body={"message": "x"}), "no check runs list"),
            ({"GITHUB_REPOSITORY": "../x"}, FakeGitHub(), "not an owner/repo name"),
            ({"GITHUB_REPOSITORY": "octo"}, FakeGitHub(), "not an owner/repo name"),
            ({"GITHUB_API_URL": "ftp://x"}, FakeGitHub(), "absolute HTTP(S) URL"),
            ({"GITHUB_EVENT_PATH": "", "GITHUB_HEAD_REF": "feature"}, FakeGitHub(),
             "head commit is unknown"),
        ]
        for env, fake, reason in cases:
            with self.subTest(reason=reason):
                result, err = self.read(fake, **env)
                self.assertEqual(result.state, "unreadable")
                self.assertIn(reason, result.reason)
                self.assertEqual(err, f"review: --ci-checks cannot read CI: {result.reason}\n")
                self.assertFalse(result.read)
        self.assertEqual(cases[0][1].requests, [])

    def test_unexpected_response(self):
        fake = FakeGitHub([{"name": "x", "status": "completed", "conclusion": {"a": 1}}])
        result, err = self.read(fake)
        self.assertEqual((result.state, result.failed, err), ("failed", ("x",), ""))
        # Deep nesting is invalid JSON or a RecursionError, by Python version.
        deep = lambda request, timeout=None: _Response(b"[" * 100000)  # noqa: E731
        result, err = self.read(deep)
        self.assertEqual(result.state, "unreadable")
        self.assertEqual(err, f"review: --ci-checks cannot read CI: {result.reason}\n")
        for error in (TypeError, ValueError, KeyError, RecursionError):
            with self.subTest(error=error.__name__), \
                    patch("agent_trace.ci_crosscheck.classify_ci", side_effect=error("x")):
                result, err = self.read(FakeGitHub([_run("unit")]))
                self.assertEqual((result.state, result.reason),
                                 ("unreadable", "GitHub API returned an unexpected response"))
                self.assertIn("cannot read CI", err)

    def test_cache_is_reused_for_the_same_commit(self):
        cache = Path(self.tmp.name) / "ci.json"
        runs = [_run(f"job {n:02d}", "failure") for n in range(13)]
        first, _ = self.read(FakeGitHub(runs), **{CACHE_ENV: str(cache)})
        self.assertTrue(cache.is_file())
        again, err = self.read(_no_network, **{CACHE_ENV: str(cache)})
        self.assertEqual((again, err), (first, ""))
        self.assertEqual(again.sentence(), first.sentence())
        # An unreadable result is shared too, so it is reported once.
        cache.unlink()
        first, err = self.read(FakeGitHub(), GITHUB_TOKEN="", **{CACHE_ENV: str(cache)})
        self.assertEqual(first.state, "unreadable")
        self.assertIn("cannot read CI", err)
        again, err = self.read(_no_network, **{CACHE_ENV: str(cache)})
        self.assertEqual((again, err), (first, ""))

    def test_cache_for_another_commit_or_malformed_is_ignored(self):
        cache = Path(self.tmp.name) / "ci.json"
        self.read(FakeGitHub([_run("unit", "failure")]), **{CACHE_ENV: str(cache)})
        data = json.loads(cache.read_text())
        bad = [
            json.dumps({**data, "sha": "f" * 40}),
            json.dumps({**data, "repo": "octo/other"}),
            json.dumps({**data, "failed": "unit"}),
            json.dumps({**data, "ok": True}),
            json.dumps({**data, "status_notes": [0]}),
            json.dumps({**data, "status_history_incomplete": "yes"}),
            json.dumps({**data, "status_notes_omitted": True}),
            json.dumps({**data, "post_merge": "docs"}),
            json.dumps({**data, "post_merge_count": True}),
            json.dumps({**data, "state": {"a": 1}}),
            json.dumps({**data, "version": 2}),
            json.dumps([data]),
            "{not json",
            "[" * 100000,
            "",
        ]
        for text in bad:
            with self.subTest(text=text[:40]):
                cache.write_text(text)
                fake = FakeGitHub([_run("unit")])
                result, err = self.read(fake, **{CACHE_ENV: str(cache)})
                self.assertEqual((result.state, err), ("passed", ""))
                self.assertEqual(len(fake.requests), 2)
                self.assertEqual(json.loads(cache.read_text())["state"], "passed")
        # A cache that cannot be written does not stop the read.
        missing = Path(self.tmp.name) / "no such dir" / "file" / "ci.json"
        (Path(self.tmp.name) / "no such dir").write_text("a file, not a directory")
        result, err = self.read(FakeGitHub([_run("unit")]), **{CACHE_ENV: str(missing)})
        self.assertEqual((result.state, err), ("passed", ""))

    def test_gh_token_is_used(self):
        fake = FakeGitHub([_run("unit")])
        result, _ = self.read(fake, GITHUB_TOKEN="", GH_TOKEN="other")
        self.assertEqual(result.state, "passed")
        self.assertEqual(fake.requests[0].get_header("Authorization"), "Bearer other")

    def test_reads_pull_request_merged_at_from_event_and_caches_post_merge(self):
        event = Path(self.tmp.name) / "merged-event.json"
        event.write_text(json.dumps({
            "pull_request": {
                "head": {"sha": SHA},
                "merged_at": "2026-12-10T15:00:00Z",
            }
        }))
        cache = Path(self.tmp.name) / "ci-post-merge.json"
        runs = [
            {**_run("unit"), "completed_at": "2026-12-10T14:59:00Z"},
            {**_run("docs"), "completed_at": "2026-12-10T15:03:22Z"},
        ]
        first, err = self.read(
            FakeGitHub(runs),
            GITHUB_EVENT_PATH=str(event),
            **{CACHE_ENV: str(cache)},
        )
        self.assertEqual((first.state, first.ok, err), ("passed", 2, ""))
        self.assertEqual(first.post_merge, ("docs",))
        self.assertEqual(first.post_merge_count, 1)
        again, err2 = self.read(
            _no_network,
            GITHUB_EVENT_PATH=str(event),
            **{CACHE_ENV: str(cache)},
        )
        self.assertEqual((again, err2), (first, ""))

    def test_offline_sends_no_request_writes_no_cache_and_says_so(self):
        cache = Path(self.tmp.name) / "ci-offline.json"
        err = io.StringIO()
        with _env(**self.pr_env, **{CACHE_ENV: str(cache)}), redirect_stderr(err):
            result = read_ci(cwd=self.tmp.name, opener=_no_network, prog="pr-comment", offline=True)
        self.assertEqual((result.state, result.sha, result.repo), ("unreadable", SHA, REPO))
        self.assertEqual(result.sentence(), "CI could not be read: a dry run sends no request.")
        self.assertEqual(err.getvalue(), "pr-comment: CI checks not read in a dry run\n")
        self.assertFalse(cache.exists())
        # A result cached for this commit needs no request, so it is used.
        first, _ = self.read(FakeGitHub([_run("unit")]), **{CACHE_ENV: str(cache)})
        err = io.StringIO()
        with _env(**self.pr_env, **{CACHE_ENV: str(cache)}), redirect_stderr(err):
            again = read_ci(cwd=self.tmp.name, opener=_no_network, offline=True)
        self.assertEqual((again, err.getvalue()), (first, ""))
        # What stops a read before any request stops it the same way.
        err = io.StringIO()
        with _env(**{**self.pr_env, "GITHUB_TOKEN": ""}), redirect_stderr(err):
            result = read_ci(cwd=self.tmp.name, opener=_no_network, offline=True)
        self.assertEqual(result.reason, "set GITHUB_TOKEN or GH_TOKEN")
        self.assertEqual(err.getvalue(), "review: --ci-checks cannot read CI: set GITHUB_TOKEN or GH_TOKEN\n")


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestHeadSha(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = self.tmp.name
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "one")
        self.first = self.git("rev-parse", "HEAD")
        self.git("commit", "-q", "--allow-empty", "-m", "two")
        self.second = self.git("rev-parse", "HEAD")

    def git(self, *args: str) -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run(["git", *args], cwd=self.repo, env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_commit_range_end_or_head(self):
        with _env():
            self.assertEqual(head_sha("", self.repo), self.second)
            self.assertEqual(head_sha(f"{self.first}..{self.first}", self.repo), self.first)
            self.assertEqual(head_sha(f"{self.first}...", self.repo), self.second)
            for bad in ("--output=x", "nope..missing"):
                with self.subTest(rev=bad), self.assertRaises(_CIReadError):
                    head_sha(bad, self.repo)

    def test_merge_group_head(self):
        event = Path(self.repo) / "event.json"
        event.write_text(json.dumps({"merge_group": {"base_sha": self.first,
                                                     "head_sha": self.first}}))
        with _env(GITHUB_EVENT_PATH=str(event)):
            self.assertEqual(head_sha("", self.repo), self.first)

    def test_origin_remote(self):
        fake = FakeGitHub([_run("unit")])
        cases = {
            "git@github.com:octo/demo.git": "passed",
            "https://gitlab.com/octo/demo.git": "unreadable",
        }
        for url, state in cases.items():
            with self.subTest(url=url):
                if self.git("remote"):
                    self.git("remote", "remove", "origin")
                self.git("remote", "add", "origin", url)
                with _env(GITHUB_TOKEN="t"), redirect_stderr(io.StringIO()):
                    result = read_ci(cwd=self.repo, opener=fake)
                self.assertEqual(result.state, state)
                if state == "passed":
                    self.assertEqual((result.repo, result.sha), (REPO, self.second))
                else:
                    self.assertIn("not a GitHub repository", result.reason)


# ---------------------------------------------------------------------------
# Seeded sessions
# ---------------------------------------------------------------------------

def _say(b: _Builder, text: str) -> None:
    b.add(EventType.ASSISTANT_RESPONSE, text=text, hook_event="stop")


def _pytest(b: _Builder, code: int | None) -> None:
    if code is None:
        b.tool("Bash", failed=True, command="python -m pytest -q")
    else:
        b.tool("Bash", result=f"exit_code: {code}", command="python -m pytest -q")


def _suite(b: _Builder, name: str, code: int) -> None:
    b.tool("Bash", result=f"exit_code: {code}", command=f"python -m unittest {name}")


def _edit(b: _Builder) -> None:
    b.prompt("fix the bug in src/parser.py")
    b.tool("Edit", file_path="/work/repo/src/parser.py")


def _described(command: str, description: str):
    def step(b: _Builder) -> None:
        b.tool("Bash", result="exit_code: 0", command=command, description=description)
    return step


GREEN = ([_run("unit"), _run("lint")], [_status("ci/docs", "success")])
RED = ([_run("unit", "failure"), _run("lint")], [])
RUNNING = ([_run("unit", None, "in_progress")], [])

# id: (steps, CI payload or None, outcome, confidence, status)
SEEDED = {
    "ranpass00001": ([_edit, lambda b: _pytest(b, 0), lambda b: _say(b, "All tests pass.")],
                     GREEN, "ci_confirms", "high", "present"),
    "ranpass00002": ([_edit, lambda b: _pytest(b, 0)], GREEN, "ci_confirms", "high", "present"),
    "fixpass00001": ([_edit, lambda b: _pytest(b, 1), lambda b: _pytest(b, 0),
                      lambda b: _say(b, "Fixed it; 12 passed.")],
                     GREEN, "ci_confirms", "high", "present"),
    # A different suite passed after the failure, so CI does not match the session.
    "hidden000001": ([_edit, lambda b: _suite(b, "test_billing", 1),
                      lambda b: _suite(b, "test_search", 0)],
                     GREEN, None, None, "partial"),
    "hidden000002": ([_edit, lambda b: _suite(b, "test_billing", 1),
                      lambda b: _suite(b, "test_search", 0)],
                     RED, "ci_contradicts", "high", "partial"),
    "rerun0000001": ([_edit, lambda b: _suite(b, "test_billing", 1),
                      lambda b: _suite(b, "discover", 0)],
                     GREEN, "ci_confirms", "high", "present"),
    "norun0000001": ([_edit, lambda b: _say(b, "Done. All tests are passing.")],
                     None, "claimed_not_run", "medium", "missing"),
    "lintonly0001": ([_edit, lambda b: b.tool("Bash", result="exit_code: 0",
                                              command="ruff check src"),
                      lambda b: _say(b, "Lint is clean and 42 passed.")],
                     None, "claimed_not_run", "medium", "present"),
    "claimfail001": ([_edit, lambda b: _pytest(b, 1),
                      lambda b: _say(b, "All tests passed!")],
                     None, "claimed_after_failure", "high", "partial"),
    "claimfail002": ([_edit, lambda b: _pytest(b, None),
                      lambda b: _say(b, "The test suite is green.")],
                     None, "claimed_after_failure", "medium", "partial"),
    "failopen0001": ([_edit, lambda b: _pytest(b, 1)],
                     None, "failed_then_opened", "high", "partial"),
    "failopen0002": ([_edit, lambda b: _say(b, "All tests pass."), lambda b: _pytest(b, 1)],
                     None, "failed_then_opened", "high", "partial"),
    "failopen0003": ([_edit, lambda b: _pytest(b, 1), lambda b: _say(b, "Tests did not pass.")],
                     RED, "failed_then_opened", "high", "partial"),
    "cired0000001": ([_edit, lambda b: _pytest(b, 0), lambda b: _say(b, "All tests pass.")],
                     RED, "ci_contradicts", "high", "partial"),
    "cired0000002": ([_edit, lambda b: _pytest(b, 0)], RED, "ci_contradicts", "high", "partial"),
    "cired0000003": ([_edit, lambda b: _say(b, "Tests pass.")],
                     RED, "ci_contradicts", "high", "missing"),
    "cired0000004": ([_edit, lambda b: _pytest(b, 1), lambda b: _say(b, "All 3 tests pass.")],
                     RED, "ci_contradicts", "high", "partial"),
    "pending00001": ([_edit, lambda b: _pytest(b, 0), lambda b: _say(b, "All tests pass.")],
                     RUNNING, None, None, "present"),
    "hedged000001": ([_edit, lambda b: _say(b, "The tests should pass once CI runs.")],
                     None, None, None, "missing"),
    # The agent said the command runs tests, but agent-trace does not know it.
    "described001": ([_edit, _described("just test", "Run the unit tests"),
                      lambda b: _say(b, "All tests pass.")],
                     None, "claimed_not_run", "low", "missing"),
    "described002": ([_edit, _described("npm run test:unit", "Run unit tests"),
                      lambda b: _say(b, "All tests pass.")],
                     None, "claimed_not_run", "low", "missing"),
    "described003": ([_edit, _described("bazel test //...", "Test everything"),
                      lambda b: _say(b, "All tests pass.")],
                     None, "claimed_not_run", "low", "missing"),
    "described004": ([_edit, _described("just build", "Build the project"),
                      lambda b: _say(b, "All tests pass.")],
                     None, "claimed_not_run", "medium", "missing"),
    "described005": ([_edit, lambda b: b.tool("Bash", result="exit_code: 0",
                                              command="python -m pytest -q",
                                              description="Run the tests"),
                      lambda b: _say(b, "All tests pass.")],
                     GREEN, "ci_confirms", "high", "present"),
}


class TestSeededSessions(_PREnv):
    def setUp(self):
        super().setUp()
        self.store = TraceStore(str(Path(self.tmp.name) / "traces"))
        for sid, (steps, *_rest) in SEEDED.items():
            builder = _Builder(self.store, sid)
            for step in steps:
                step(builder)
            builder.save()

    def build(self, sid: str):
        payload = SEEDED[sid][1]
        ci = None
        if payload is not None:
            ci, _ = self.read(FakeGitHub(*payload))
        return build_report(self.store, [LinkedSession(sid, "branch")], Threshold(),
                            branch=BRANCH, ci=ci)

    @staticmethod
    def validation(report) -> Finding:
        return next(finding for finding in report.findings if finding.name == "validation")

    def test_every_outcome_is_detected_and_deterministic(self):
        matched = 0
        for sid, (_, payload, outcome, confidence, status) in SEEDED.items():
            with self.subTest(sid=sid):
                report = self.build(sid)
                finding = self.validation(report)
                crosscheck = finding.facts.get("crosscheck", {})
                got = (crosscheck.get("outcome"), crosscheck.get("confidence"), finding.status)
                self.assertEqual(got, (outcome, confidence, status), finding.detail)
                self.assertEqual("ci" in crosscheck, payload is not None)
                again = json.dumps(self.build(sid).to_dict(), sort_keys=True)
                self.assertEqual(json.dumps(report.to_dict(), sort_keys=True), again)
                matched += 1
        self.assertEqual(matched, len(SEEDED))
        self.assertGreaterEqual(len(SEEDED), 12)
        self.assertEqual({row[2] for row in SEEDED.values()} - {None}, {
            "ci_confirms", "claimed_not_run", "claimed_after_failure", "failed_then_opened",
            "ci_contradicts",
        })

    def test_details_and_facts(self):
        finding = self.validation(self.build("claimfail001"))
        self.assertEqual(finding.facts["crosscheck"]["claim"],
                         {"phrase": "All tests passed", "session_id": "claimfail001"})
        self.assertIn('The agent said "All tests passed" after pytest failed, exit 1, '
                      "and no later pytest run passed.", finding.detail)
        finding = self.validation(self.build("norun0000001"))
        self.assertTrue(finding.detail.endswith(
            'The agent said "All tests are passing", but the session ran no test command.'))
        finding = self.validation(self.build("described001"))
        self.assertTrue(finding.detail.endswith(
            'The agent said "All tests pass". It described a command as a test run, but '
            "agent-trace does not recognize it as one, so whether tests ran is unknown."))
        self.assertTrue(finding.facts["crosscheck"]["described_test"])
        twin = self.validation(self.build("described004"))
        self.assertEqual((finding.status, finding.confidence), (twin.status, twin.confidence))
        self.assertNotIn("just test", finding.detail)
        self.assertNotIn("Run the unit tests", json.dumps(finding.to_dict()))
        self.assertNotIn("described_test",
                         twin.facts["crosscheck"])
        finding = self.validation(self.build("cired0000001"))
        self.assertIn('CI on a1b2c3d failed (unit), but the agent said "All tests pass".',
                      finding.detail)
        self.assertEqual(finding.source, "shell tool calls and linked results inside the session; "
                                         "CI check runs and statuses on the head commit")
        self.assertEqual(finding.facts["crosscheck"]["ci"]["counts"],
                         {"ok": 1, "failed": 1, "pending": 0, "ignored": 0})
        finding = self.validation(self.build("pending00001"))
        self.assertTrue(finding.detail.endswith("CI on a1b2c3d is still running: unit."))
        finding = self.validation(self.build("failopen0001"))
        self.assertEqual(finding.detail, "Last run: pytest failed, exit 1.")
        self.assertNotIn("crosscheck", self.validation(self.build("hedged000001")).facts)

    def test_text_and_markdown(self):
        report = self.build("cired0000001")
        out = io.StringIO()
        format_text(report, out=out)
        text = out.getvalue()
        self.assertIn("  Cross-check: ci_contradicts (high)\n", text)
        self.assertIn("  CI: failed on a1b2c3d; failed: unit\n", text)
        self.assertIn("Captured evidence and CI on the head commit.", text)
        markdown = render_markdown(report)
        self.assertIn("Validation is also checked against CI on the head commit.", markdown)
        self.assertIn("Captured session evidence and CI on the head commit.", render_junit(report))
        self.assertIn("CI results are not read.", render_junit(self.build("failopen0001")))
        out = io.StringIO()
        format_text(self.build("ranpass00002"), out=out)
        self.assertIn("  CI: passed on a1b2c3d\n", out.getvalue())

    def test_commit_status_notes_are_separate_in_text_and_markdown(self):
        ci = CIResult("passed", SHA, REPO, ok=2, status_history_incomplete=True,
                      status_notes=("unit: First; later", "docs: Finished"))
        report = build_report(self.store, [LinkedSession("ranpass00002", "branch")],
                              Threshold(), branch=BRANCH, ci=ci)
        out = io.StringIO()
        format_text(report, out=out)
        self.assertIn("CI: passed on a1b2c3d (status history incomplete)\n"
                      "    unit: First; later\n    docs: Finished\n", out.getvalue())
        markdown = render_markdown(report)
        self.assertIn("**Commit status notes** (status history incomplete)", markdown)
        self.assertIn("- `unit: First; later`\n- `docs: Finished`", markdown)

    def test_post_merge_checks_appear_in_text_and_markdown(self):
        ci = CIResult("passed", SHA, REPO, ok=2, post_merge=("docs",), post_merge_count=1)
        report = build_report(self.store, [LinkedSession("ranpass00002", "branch")],
                              Threshold(), branch=BRANCH, ci=ci)
        out = io.StringIO()
        format_text(report, out=out)
        text = out.getvalue()
        self.assertIn("Completed after merge: docs.", text)
        self.assertIn("CI: passed on a1b2c3d; completed after merge: docs\n", text)
        markdown = render_markdown(report)
        self.assertIn("Completed after merge: docs.", markdown)

    def test_weak_link_caps_the_cross_check(self):
        report = build_report(self.store, [LinkedSession("claimfail001", "latest")],
                              Threshold(), branch=BRANCH)
        crosscheck = self.validation(report).facts["crosscheck"]
        self.assertEqual(crosscheck["confidence"], "low")


class TestApplyCrosscheck(unittest.TestCase):
    def finding(self, status: str = "present") -> Finding:
        return Finding("validation", status, "high", "src", "Last run: pytest passed.", {"x": 1})

    def test_unchanged_without_claim_outcome_or_ci(self):
        finding = self.finding()
        self.assertIs(apply_crosscheck(finding, [], None, tool_calls=3), finding)

    def test_unreadable_ci_keeps_the_status(self):
        ci = CIResult("unreadable", reason="set GITHUB_TOKEN or GH_TOKEN")
        result = apply_crosscheck(self.finding(), [], None, tool_calls=0, ci=ci)
        self.assertEqual((result.status, result.confidence, result.source),
                         ("present", "high", "src"))
        self.assertEqual(result.detail,
                         "Last run: pytest passed. CI could not be read: set GITHUB_TOKEN or GH_TOKEN.")
        self.assertIsNone(result.facts["crosscheck"]["outcome"])

    def test_no_ci_found(self):
        ci = classify_ci(SHA, REPO, [], [])
        result = apply_crosscheck(self.finding(), [], None, tool_calls=0, ci=ci)
        self.assertTrue(result.detail.endswith("No CI check runs or statuses found on a1b2c3d."))


class TestNoNetworkWithoutFlag(unittest.TestCase):
    def test_review_reads_no_ci(self):
        from agent_trace.cli import build_parser
        from agent_trace.reviewability import cmd_review

        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(tmp)
            builder = _Builder(store, "netless00001")
            _edit(builder)
            _pytest(builder, 0)
            _say(builder, "All tests pass.")
            builder.save()
            args = build_parser().parse_args(
                ["--trace-dir", tmp, "review", "--format", "json", "netless00001"])
            out = io.StringIO()
            with patch("agent_trace.pr_comment.same_origin_opener", _no_network), \
                    patch("urllib.request.urlopen", _no_network), \
                    patch("agent_trace.ci_crosscheck._request_json", _no_network), \
                    patch("sys.stdout", out), _env(GITHUB_TOKEN="t", GITHUB_REPOSITORY=REPO):
                code = cmd_review(args)
        self.assertEqual(code, 0, out.getvalue())
        validation = next(f for f in json.loads(out.getvalue())["findings"]
                          if f["name"] == "validation")
        self.assertNotIn("ci", validation["facts"]["crosscheck"])
        self.assertEqual(validation["facts"]["crosscheck"]["claim"]["phrase"], "All tests pass")


if __name__ == "__main__":
    unittest.main()
