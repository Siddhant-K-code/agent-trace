"""Tests for the merge-gate files of ``agent-strace review`` (review_gate.py)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from unittest.mock import patch

from agent_trace.ci_crosscheck import CIResult
from agent_trace.cli import build_parser
from agent_trace.disclosure_check import DisclosureResult
from agent_trace.evidence_packet import build_evidence_packet, canonical_digest
from agent_trace.fileutil import commit_atomic
from agent_trace.models import EventType, TraceEvent
from agent_trace.pr_comment import (
    PRCommentError,
    current_branch,
    pull_request_base_branch,
    pull_request_head_sha,
)
from agent_trace.review_gate import (
    CHANGE_RECORD_SCHEMA,
    CHANGE_SECTIONS,
    _same_file,
    build_change_record,
    change_context,
    render_junit,
    session_entries,
)
from agent_trace.review_note import NoteEvidence
from agent_trace.reviewability import (
    FINDING_LABELS,
    FINDINGS,
    Artifacts,
    CognitiveDebtEvidence,
    LinkedSession,
    Threshold,
    build_report,
    cmd_review,
    load_threshold,
    report_by_evidence_order,
)
from agent_trace.store import TraceStore

try:
    from test_reviewability import BRANCH, SECRET_PROMPT, _Builder, _good_session
except ImportError:  # pragma: no cover - run as a package module
    from tests.test_reviewability import BRANCH, SECRET_PROMPT, _Builder, _good_session

SHA = "0123456789abcdef0123456789abcdef01234567"
MERGE_SHA = "fedcba9876543210fedcba9876543210fedcba98"
# What a change record names when no CI system is detected.
LOCAL_CHANGE = {
    "forge": None, "ci": None, "repository": None, "id": None, "url": None,
    "source_branch": None, "target_branch": None, "head_sha": SHA, "event": None,
    "pipeline_url": None,
}


def _suite(xml: str) -> tuple[ET.Element, ET.Element]:
    root = ET.fromstring(xml)
    return root, root.find("testsuite")


def _cases(suite: ET.Element) -> dict[str, ET.Element]:
    return {case.get("name"): case for case in suite.findall("testcase")}


def _properties(suite: ET.Element) -> list[tuple[str, str]]:
    return [(p.get("name"), p.get("value")) for p in suite.find("properties")]


def _outcome(case: ET.Element) -> str:
    if case.find("failure") is not None:
        return "failure"
    if case.find("skipped") is not None:
        return "skipped"
    return "passed"


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TraceStore(os.path.join(self.tmp.name, "traces"))
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)

    def report(self, *session_ids, link="branch", threshold=None, branch=BRANCH, **kwargs):
        linked = [LinkedSession(sid, link) for sid in session_ids]
        report = build_report(
            self.store, linked, threshold or Threshold(), branch=branch,
            artifacts=kwargs.pop("artifacts", None),
        )
        if kwargs:
            from dataclasses import replace

            report = replace(report, **kwargs)
        return report


def _disclosure(mode: str, state: str) -> DisclosureResult:
    return DisclosureResult(
        mode=mode, state=state, comparison="", sources=("pr_body",), patterns=("AI-assisted",),
        pr_body_read=True,
    )


class TestJUnit(_Case):
    def test_passing_review_has_one_case_per_finding(self):
        report = self.report(_good_session(self.store))
        xml = render_junit(report)
        root, suite = _suite(xml)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(root.get("failures"), "0")
        self.assertEqual(suite.get("tests"), str(len(FINDINGS)))
        self.assertEqual(list(_cases(suite)), [FINDING_LABELS[name] for name in FINDINGS])
        properties = _properties(suite)
        self.assertIn(("result", "pass"), properties)
        self.assertIn(("evidence", "linked"), properties)
        self.assertIn(("session", "good0001aaaa (agent-trace session, branch)"), properties)
        self.assertNotIn(SECRET_PROMPT, xml)
        self.assertNotIn("pytest tests -q", xml)
        # No timestamps: the same review gives the same file.
        self.assertEqual(xml, render_junit(self.report("good0001aaaa")))

    def test_threshold_failure_is_a_failure_and_inconclusive_is_skipped(self):
        sid = _good_session(self.store)
        report = self.report(sid, threshold=load_threshold(fail_on="partial"))
        self.assertEqual(report.exit_code, 1)
        _, suite = _suite(render_junit(report))
        failure = _cases(suite)["Evidence health"].find("failure")
        self.assertIsNotNone(failure)
        self.assertEqual(failure.get("type"), "partial")
        self.assertTrue(failure.get("message").startswith("partial, "))
        self.assertIn("Source: ", failure.text)

        empty = self.report()
        _, suite = _suite(render_junit(empty))
        self.assertEqual(empty.exit_code, 0)
        for finding in empty.findings:
            self.assertEqual(finding.status, "inconclusive")
            self.assertEqual(_outcome(_cases(suite)[finding.label]), "skipped")
        self.assertIn(("session", "none"), _properties(suite))
        self.assertIn(("evidence", "none"), _properties(suite))
        self.assertIn("No session evidence.", suite.find("system-out").text)

    def test_failures_appear_exactly_when_review_exits_one(self):
        sid = _good_session(self.store)
        thresholds = [
            Threshold(),
            load_threshold(fail_on="partial"),
            load_threshold(fail_on="none"),
            load_threshold(fail_on="inconclusive", min_confidence="low"),
            load_threshold(fail_on="missing,partial,inconclusive", min_confidence="low"),
        ]
        for threshold in thresholds:
            for ids, link in (((sid,), "branch"), ((sid,), "commit_time"), ((), "branch")):
                with self.subTest(threshold=threshold.describe(), ids=ids, link=link):
                    report = self.report(*ids, link=link, threshold=threshold)
                    root, suite = _suite(render_junit(report))
                    self.assertIn(report.exit_code, (0, 1))
                    self.assertEqual(int(root.get("failures")) > 0, report.exit_code == 1)
                    self.assertEqual(
                        int(suite.get("skipped")),
                        sum(_outcome(case) == "skipped" for case in _cases(suite).values()),
                    )

    def test_cognitive_debt_case(self):
        sid = _good_session(self.store)
        for mode, debt, outcome in (
            ("check", None, "failure"),
            ("check", CognitiveDebtEvidence("unavailable", "unknown", "status unknown", "x"),
             "failure"),
            ("report", CognitiveDebtEvidence("fail", "above_threshold", "above", "x"), "skipped"),
            ("check", CognitiveDebtEvidence("pass", "clean", "clean", "x"), "passed"),
        ):
            with self.subTest(mode=mode, debt=debt):
                report = self.report(
                    sid, artifacts=Artifacts(cognitive_debt=debt, cognitive_debt_mode=mode)
                )
                root, suite = _suite(render_junit(report))
                self.assertEqual(_outcome(_cases(suite)["Cognitive debt"]), outcome)
                self.assertEqual(int(root.get("failures")) > 0, report.exit_code == 1)
        report = self.report(sid, artifacts=Artifacts())
        self.assertNotIn("Cognitive debt", _cases(_suite(render_junit(report))[1]))

    def test_disclosure_case(self):
        sid = _good_session(self.store)
        for mode, state, outcome in (
            ("check", "evidence_not_declared", "failure"),
            ("check", "consistent", "passed"),
            ("report", "evidence_not_declared", "skipped"),
            ("report", "consistent", "skipped"),
        ):
            with self.subTest(mode=mode, state=state):
                report = self.report(sid, disclosure=_disclosure(mode, state))
                root, suite = _suite(render_junit(report))
                case = _cases(suite)["Disclosure"]
                self.assertEqual(_outcome(case), outcome)
                self.assertEqual(int(root.get("failures")) > 0, report.exit_code == 1)
        self.assertNotIn("Disclosure", _cases(_suite(render_junit(self.report(sid)))[1]))

    def test_weak_link_and_many_sessions(self):
        ids = [_good_session(self.store, f"good{index:04d}aaaa") for index in range(12)]
        report = self.report(*ids, link="commit_time")
        _, suite = _suite(render_junit(report))
        sessions = [value for name, value in _properties(suite) if name == "session"]
        self.assertEqual(len(sessions), 11)
        self.assertEqual(sessions[-1], "+2 more")
        self.assertIn(("evidence", "weak"), _properties(suite))
        self.assertIn("Weak link", suite.find("system-out").text)

    def test_hostile_branch_and_session_text_stay_inert(self):
        branch = 'x"><evil/>&\x1b]8;;http://e\x07\u202e\ufffe'
        report = self.report(_good_session(self.store), branch=branch)
        xml = render_junit(report)
        _, suite = _suite(xml)
        value = dict(_properties(suite))["branch"]
        self.assertIn('x"><evil/>&', value)
        for char in ("\x1b", "\x07", "\u202e", "\ufffe"):
            self.assertNotIn(char, xml)
        self.assertIsNone(suite.find(".//evil"))


def _ci_env(**values: str):
    """Patch the environment to hold only *values* and what git needs."""
    env = {
        key: os.environ[key] for key in ("PATH", "HOME", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")
        if key in os.environ
    }
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, **values)
    return patch.dict(os.environ, env, clear=True)


class TestChangeContext(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def event(self, payload: dict) -> str:
        path = os.path.join(self.tmp.name, "event.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        return path

    def github(self, payload: dict, **values: str):
        return _ci_env(
            GITHUB_ACTIONS="true", GITHUB_REPOSITORY="octo/app", GITHUB_RUN_ID="55",
            GITHUB_EVENT_PATH=self.event(payload), GITHUB_SHA=MERGE_SHA, **values,
        )

    def test_github_pull_request(self):
        payload = {"pull_request": {
            "number": 12, "head": {"ref": "agent/fix", "sha": SHA}, "base": {"ref": "main"},
        }}
        with self.github(payload, GITHUB_EVENT_NAME="pull_request"):
            change = change_context()
        self.assertEqual(change, {
            "forge": "github", "ci": "github-actions", "repository": "octo/app", "id": "12",
            "url": "https://github.com/octo/app/pull/12", "source_branch": "agent/fix",
            "target_branch": "main", "head_sha": SHA, "event": "pull_request",
            "pipeline_url": "https://github.com/octo/app/actions/runs/55",
        })

    def test_github_merge_queue_names_the_pull_request(self):
        queue = f"gh-readonly-queue/main/pr-34-{SHA}"
        payload = {"merge_group": {
            "head_ref": f"refs/heads/{queue}", "base_ref": "refs/heads/main", "head_sha": MERGE_SHA,
        }}
        with self.github(payload, GITHUB_EVENT_NAME="merge_group"):
            change = change_context()
        self.assertEqual(change["id"], "34")
        self.assertEqual(change["url"], "https://github.com/octo/app/pull/34")
        self.assertEqual(change["source_branch"], queue)
        self.assertEqual(change["target_branch"], "main")
        # The queue's commit is not the pull request's head.
        self.assertIsNone(change["head_sha"])
        # review read the pull request's head branch, so the record names it.
        with self.github(payload, GITHUB_EVENT_NAME="merge_group"):
            change = change_context(queue_head_branch="agent/fix")
        self.assertEqual((change["id"], change["source_branch"]), ("34", "agent/fix"))
        # The pull request number is read as review reads it.
        for head_ref in ("refs/heads/some-other-queue",
                         "refs/heads/gh-readonly-queue/main/pr-34-0123abc",
                         f"refs/heads/gh-readonly-queue/main/pr-034-{SHA}"):
            with self.subTest(head_ref=head_ref):
                payload["merge_group"]["head_ref"] = head_ref
                with self.github(payload, GITHUB_EVENT_NAME="merge_group"):
                    change = change_context()
                self.assertEqual((change["id"], change["head_sha"]), (None, None))
        # Without the merge_group payload, GITHUB_REF names the queue's branch.
        with self.github({}, GITHUB_EVENT_NAME="merge_group", GITHUB_REF=f"refs/heads/{queue}"):
            change = change_context()
        self.assertEqual(
            (change["id"], change["source_branch"], change["target_branch"], change["head_sha"]),
            ("34", queue, None, None),
        )

    def test_github_pull_request_without_its_payload_names_no_head(self):
        bad = os.path.join(self.tmp.name, "bad.json")
        with open(bad, "w", encoding="utf-8") as handle:
            handle.write("{")
        cases = {
            "pull_request": ("refs/pull/12/merge", "12"),
            "pull_request_target": ("refs/heads/main", None),
        }
        for event, (ref, number) in cases.items():
            for path in (os.path.join(self.tmp.name, "missing.json"), bad):
                with self.subTest(event=event, path=os.path.basename(path)), _ci_env(
                    GITHUB_ACTIONS="true", GITHUB_REPOSITORY="octo/app", GITHUB_EVENT_PATH=path,
                    GITHUB_EVENT_NAME=event, GITHUB_REF=ref, GITHUB_SHA=MERGE_SHA,
                    GITHUB_HEAD_REF="agent/fix", GITHUB_BASE_REF="main",
                ):
                    change = change_context()
                    self.assertEqual(pull_request_head_sha("."), (True, ""))
                self.assertEqual(
                    (change["id"], change["source_branch"], change["target_branch"],
                     change["head_sha"]),
                    (number, "agent/fix", "main", None),
                )

    def test_github_push(self):
        with self.github({}, GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/main"):
            change = change_context()
        self.assertEqual(
            (change["id"], change["url"], change["source_branch"], change["head_sha"]),
            (None, None, "main", MERGE_SHA),
        )
        with self.github({}, GITHUB_EVENT_NAME="push", GITHUB_REF="refs/tags/v1"):
            self.assertIsNone(change_context()["source_branch"])

    def test_gitlab_merge_request_names_the_head_not_the_merge_commit(self):
        with _ci_env(
            GITLAB_CI="true", CI_PROJECT_PATH="group/app", CI_MERGE_REQUEST_IID="8",
            CI_MERGE_REQUEST_PROJECT_URL="https://gitlab.example/group/app/",
            CI_MERGE_REQUEST_SOURCE_BRANCH_NAME="agent/fix",
            CI_MERGE_REQUEST_TARGET_BRANCH_NAME="main",
            CI_MERGE_REQUEST_SOURCE_BRANCH_SHA=SHA, CI_COMMIT_SHA=MERGE_SHA,
            CI_PIPELINE_SOURCE="merge_request_event",
            CI_PIPELINE_URL="https://gitlab.example/group/app/-/pipelines/9",
        ):
            change = change_context()
        self.assertEqual(change, {
            "forge": "gitlab", "ci": "gitlab-ci", "repository": "group/app", "id": "8",
            "url": "https://gitlab.example/group/app/-/merge_requests/8",
            "source_branch": "agent/fix", "target_branch": "main", "head_sha": SHA,
            "event": "merge_request_event",
            "pipeline_url": "https://gitlab.example/group/app/-/pipelines/9",
        })

    def test_gitlab_fork_merge_request_names_the_target_project(self):
        with _ci_env(
            GITLAB_CI="true", CI_PROJECT_PATH="fork/app", CI_MERGE_REQUEST_IID="8",
            CI_MERGE_REQUEST_PROJECT_PATH="group/app",
            CI_MERGE_REQUEST_PROJECT_URL="https://gitlab.example/group/app",
        ):
            change = change_context()
        self.assertEqual(
            (change["repository"], change["id"], change["url"]),
            ("group/app", "8", "https://gitlab.example/group/app/-/merge_requests/8"),
        )

    def test_bitbucket_pull_request(self):
        with _ci_env(
            BITBUCKET_BUILD_NUMBER="3", BITBUCKET_REPO_FULL_NAME="team/app", BITBUCKET_PR_ID="4",
            BITBUCKET_BRANCH="agent/fix", BITBUCKET_PR_DESTINATION_BRANCH="main",
            BITBUCKET_COMMIT=SHA,
        ):
            change = change_context()
        self.assertEqual(change, {
            "forge": "bitbucket", "ci": "bitbucket-pipelines", "repository": "team/app",
            "id": "4", "url": "https://bitbucket.org/team/app/pull-requests/4",
            "source_branch": "agent/fix", "target_branch": "main", "head_sha": SHA,
            "event": "pull_request",
            "pipeline_url": "https://bitbucket.org/team/app/pipelines/results/3",
        })

    def test_bitbucket_short_head_is_expanded_in_the_directory_given(self):
        short = SHA[:12]
        env = dict(BITBUCKET_BUILD_NUMBER="3", BITBUCKET_PR_ID="4", BITBUCKET_COMMIT=short)
        for full, expected in ((SHA, SHA), ("", None), (MERGE_SHA, None)):
            with self.subTest(full=full), _ci_env(**env), \
                    patch("agent_trace.pr_comment._git", return_value=full) as git:
                self.assertEqual(change_context("repo")["head_sha"], expected)
                git.assert_called_once_with(
                    "repo", "rev-parse", "--verify", "--quiet", f"{short}^{{commit}}",
                )

    def test_bitbucket_azure_and_gerrit_name_what_review_reads(self):
        azure = dict(
            TF_BUILD="True", SYSTEM_PULLREQUEST_PULLREQUESTID="900",
            SYSTEM_PULLREQUEST_SOURCEBRANCH="refs/heads/agent/fix",
            SYSTEM_PULLREQUEST_TARGETBRANCH="refs/heads/main",
            BUILD_SOURCEVERSION=MERGE_SHA, BUILD_SOURCEBRANCH="refs/pull/5/merge",
        )
        cases = {
            "bitbucket": ({
                "BITBUCKET_BUILD_NUMBER": "3", "BITBUCKET_PR_ID": "4",
                "BITBUCKET_BRANCH": "agent/fix", "BITBUCKET_PR_DESTINATION_BRANCH": "main",
                "BITBUCKET_COMMIT": SHA[:12],
            }, ("agent/fix", "main", SHA)),
            "azure": ({**azure, "SYSTEM_PULLREQUEST_SOURCECOMMITID": SHA},
                      ("agent/fix", "main", SHA)),
            # The merge commit is not the head, so no head is named.
            "azure without the head": (azure, ("agent/fix", "main", None)),
            "azure branch build": ({
                "TF_BUILD": "True", "BUILD_SOURCEBRANCH": "refs/heads/main",
                "BUILD_SOURCEVERSION": MERGE_SHA,
            }, ("main", None, MERGE_SHA)),
            "gerrit": ({
                "GERRIT_CHANGE_NUMBER": "1234", "GERRIT_BRANCH": "main",
                "GERRIT_PATCHSET_REVISION": SHA,
            }, (None, "main", SHA)),
        }

        def git(_cwd, *args):
            return SHA if args[-1] == f"{SHA[:12]}^{{commit}}" else ""

        for name, (env, expected) in cases.items():
            with self.subTest(name), _ci_env(**env), \
                    patch("agent_trace.pr_comment._git", side_effect=git):
                change = change_context()
                self.assertEqual(
                    (change["source_branch"], change["target_branch"], change["head_sha"]),
                    expected,
                )
                in_pull_request, head = pull_request_head_sha()
                if in_pull_request:
                    self.assertEqual(change["head_sha"], head or None)
                self.assertEqual(change["target_branch"], pull_request_base_branch() or None)
                if change["forge"] != "gerrit":
                    self.assertEqual(change["source_branch"], current_branch())

    def join_on(self, change):
        store = TraceStore(os.path.join(self.tmp.name, "traces"))
        report = build_report(store, [], Threshold(), branch="b")
        return build_change_record(report, [], change=change)["approval"]["join_on"]

    def test_azure_pipelines_for_github_and_azure_repos(self):
        common = dict(
            TF_BUILD="True", SYSTEM_COLLECTIONURI="https://dev.azure.com/org/",
            SYSTEM_TEAMPROJECT="My Project", BUILD_BUILDID="77", BUILD_REASON="PullRequest",
            SYSTEM_PULLREQUEST_PULLREQUESTID="900",
            SYSTEM_PULLREQUEST_SOURCECOMMITID=SHA, BUILD_SOURCEVERSION=MERGE_SHA,
            BUILD_SOURCEBRANCH="refs/pull/5/merge",
        )
        with _ci_env(
            **common, BUILD_REPOSITORY_PROVIDER="GitHub", BUILD_REPOSITORY_NAME="octo/app",
            BUILD_REPOSITORY_URI="https://github.com/octo/app.git",
            SYSTEM_PULLREQUEST_PULLREQUESTNUMBER="5",
            SYSTEM_PULLREQUEST_SOURCEBRANCH="agent/fix", SYSTEM_PULLREQUEST_TARGETBRANCH="main",
        ):
            change = change_context()
        self.assertEqual(self.join_on(change), {
            "forge": "github", "repository": "octo/app", "change_id": "5", "head_sha": SHA,
        })
        self.assertEqual(change, {
            "forge": "github", "ci": "azure-pipelines", "repository": "octo/app", "id": "5",
            "url": "https://github.com/octo/app/pull/5", "source_branch": "agent/fix",
            "target_branch": "main", "head_sha": SHA, "event": "PullRequest",
            "pipeline_url": "https://dev.azure.com/org/My%20Project/_build/results?buildId=77",
        })
        with _ci_env(
            **common, BUILD_REPOSITORY_PROVIDER="TfsGit", BUILD_REPOSITORY_NAME="app",
            BUILD_REPOSITORY_URI="https://dev.azure.com/org/My%20Project/_git/app",
            SYSTEM_PULLREQUEST_SOURCEBRANCH="refs/heads/agent/fix",
            SYSTEM_PULLREQUEST_TARGETBRANCH="refs/heads/main",
        ):
            change = change_context()
        self.assertEqual(self.join_on(change), {
            "forge": "azure-repos", "repository": "org/My Project/app", "change_id": "900",
            "head_sha": SHA,
        })
        self.assertEqual(
            (change["forge"], change["id"], change["url"], change["source_branch"],
             change["target_branch"], change["head_sha"]),
            ("azure-repos", "900",
             "https://dev.azure.com/org/My%20Project/_git/app/pullrequest/900",
             "agent/fix", "main", SHA),
        )

    def test_azure_repository_is_named_as_its_host_names_it(self):
        cases = [
            ("GitHub", "app", "https://github.com/octo/app.git", "octo/app"),
            ("GitHub", "octo/app", "", "octo/app"),
            ("GitHub", "app", "not a url", "app"),
            ("TfsGit", "app", "https://org@dev.azure.com/org/My%20Project/_git/app", "org/My Project/app"),
            ("TfsGit", "app", "https://org.visualstudio.com/My%20Project/_git/app", "My Project/app"),
            ("TfsGit", "app", "https://host/tfs/Coll/Proj/_git/app", "tfs/Coll/Proj/app"),
            ("TfsGit", "", "https://dev.azure.com/org/Proj/_git/app", "org/Proj/app"),
            ("TfsGit", "app", "https://dev.azure.com/org/Proj/app", "app"),
            ("TfsGit", "app", "https://[bad/_git/app", "app"),
            ("Bitbucket", "ws/app", "https://bitbucket.org/ws/app.git", "ws/app"),
        ]
        for provider, name, uri, expected in cases:
            with self.subTest(provider=provider, uri=uri), _ci_env(
                TF_BUILD="True", BUILD_REPOSITORY_PROVIDER=provider,
                BUILD_REPOSITORY_NAME=name, BUILD_REPOSITORY_URI=uri,
            ):
                self.assertEqual(change_context()["repository"], expected)

    def test_gerrit(self):
        with _ci_env(
            GERRIT_CHANGE_NUMBER="1234", GERRIT_PATCHSET_NUMBER="3", GERRIT_PROJECT="app",
            GERRIT_BRANCH="main", GERRIT_PATCHSET_REVISION=SHA,
            GERRIT_CHANGE_URL="https://review.example/c/app/+/1234",
            GERRIT_EVENT_TYPE="patchset-created", JENKINS_URL="https://ci.example/",
            BUILD_URL="https://ci.example/job/app/9/",
        ):
            change = change_context()
        self.assertEqual(change, {
            "forge": "gerrit", "ci": "jenkins", "repository": "app", "id": "1234,3",
            "url": "https://review.example/c/app/+/1234", "source_branch": None,
            "target_branch": "main", "head_sha": SHA, "event": "patchset-created",
            "pipeline_url": "https://ci.example/job/app/9/",
        })

    def test_outside_ci_names_only_the_local_head(self):
        repo = self.tmp.name
        with _ci_env(
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
        ):
            subprocess.run(["git", "init", "-q", "--template=", repo], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "--allow-empty", "-m", "x"],
                           check=True)
            head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()
            change = change_context(repo)
        self.assertEqual(change, {**LOCAL_CHANGE, "head_sha": head})
        with _ci_env():
            self.assertEqual(change_context(os.path.join(repo, "missing")),
                             {**LOCAL_CHANGE, "head_sha": None})


class TestChangeRecord(_Case):
    def record(self, report, change=None, entire=None):
        sessions = session_entries(report, self.store, entire)
        return build_change_record(report, sessions, change=change or dict(LOCAL_CHANGE))

    def test_record_holds_the_evidence_and_no_prompt_or_command(self):
        sid = _good_session(self.store)
        report = self.report(sid)
        record = self.record(report)
        self.assertEqual(record["schema"], CHANGE_RECORD_SCHEMA)
        self.assertEqual(record["generated_by"]["command"], "review")
        self.assertEqual(list(record["evidence"]), [CHANGE_SECTIONS[name][0] for name in FINDINGS])
        testing = record["evidence"]["testing"]
        self.assertEqual(testing["finding"], "validation")
        self.assertFalse(testing["fails_gate"])
        self.assertEqual(record["gate"]["result"], "pass")
        self.assertEqual(record["gate"]["exit_code"], 0)
        self.assertEqual(record["approval"], {"recorded": False, "join_on": {
            "forge": None, "repository": None, "change_id": None, "head_sha": SHA,
        }})
        [session] = record["agent_involvement"]["sessions"]
        self.assertEqual(
            (session["session_id"], session["link"], session["link_strength"],
             session["evidence_source"], session["agent"], session["started_at"]),
            (sid, "branch", "strong", "trace", "claude-code", "1970-01-01T00:16:40Z"),
        )
        packet = build_evidence_packet(self.store, sid)
        self.assertEqual(session["source_trace_sha256"],
                         packet.manifest["integrity"]["source_trace_sha256"])
        unsigned = {key: value for key, value in record["integrity"].items()
                    if key != "record_sha256"}
        self.assertEqual(record["integrity"]["record_sha256"],
                         canonical_digest({**record, "integrity": unsigned}))
        text = json.dumps(record)
        for secret in (SECRET_PROMPT, "pytest tests -q", "ruff check src", "also run the linter"):
            self.assertNotIn(secret, text)
        # No generation time: the same review gives the same record.
        self.assertEqual(record, self.record(self.report(sid)))

    def test_failing_finding_is_marked(self):
        sid = _good_session(self.store)
        record = self.record(self.report(sid, threshold=load_threshold(fail_on="partial")))
        self.assertEqual(record["gate"]["result"], "fail")
        self.assertEqual(record["gate"]["exit_code"], 1)
        self.assertEqual(record["gate"]["failing"], ["evidence"])
        self.assertTrue(record["evidence"]["evidence_health"]["fails_gate"])

    def test_limits_name_weak_links_and_unattributed_sessions(self):
        driven = _Builder(self.store, "driven0001aa", attribution={"actor_id": "octocat"})
        driven.prompt()
        driven.save()
        host = _Builder(self.store, "hostuser01aa",
                        attribution={"os_user": "dev", "hostname": "laptop"})
        host.prompt()
        host.save()
        record = self.record(self.report("driven0001aa", "hostuser01aa", link="commit_time"))
        sessions = record["agent_involvement"]["sessions"]
        self.assertEqual([s["driven_by"] for s in sessions], ["octocat", None])
        self.assertEqual({s["link_strength"] for s in sessions}, {"weak"})
        text = json.dumps(record)
        self.assertNotIn("laptop", text)
        limits = record["limits"]
        self.assertIn("No CI system was detected, so the change and pipeline are not named.",
                      limits)
        self.assertEqual(sum("Confirm it belongs to this change." in line for line in limits), 2)
        self.assertEqual(sum(line.startswith("Who drove 1 session(s)") for line in limits), 1)

    def test_merge_queue_says_why_the_head_is_missing(self):
        change = {**LOCAL_CHANGE, "forge": "github", "ci": "github-actions",
                  "event": "merge_group", "head_sha": None, "source_branch": "agent/fix"}
        limits = self.record(self.report(), change=change)["limits"]
        self.assertEqual(sum("head_sha is not recorded" in line for line in limits), 1)
        self.assertFalse(any("head branch was not read" in line for line in limits))
        change["source_branch"] = f"gh-readonly-queue/main/pr-34-{SHA}"
        limits = self.record(self.report(), change=change)["limits"]
        self.assertEqual(sum("head branch was not read" in line for line in limits), 1)
        change["event"] = "pull_request"
        limits = self.record(self.report(), change=change)["limits"]
        self.assertFalse(any("head_sha is not recorded" in line for line in limits))
        self.assertFalse(any("head branch was not read" in line for line in limits))
        missing = "The CI environment does not name the change's head commit"
        self.assertEqual(sum(line.startswith(missing) for line in limits), 1)
        for value in ({"head_sha": SHA}, {"event": "merge_group"}, {"forge": None}):
            limits = self.record(self.report(), change={**change, **value})["limits"]
            self.assertFalse(any(line.startswith(missing) for line in limits), value)

    def test_strict_links_records_the_sessions_kept_and_refused(self):
        kept = _good_session(self.store)
        weak = _Builder(self.store, "weaklink0001", branch="feature/other")
        weak.prompt()
        weak.save()
        seen = []
        report, _ = report_by_evidence_order(
            self.store, [LinkedSession(kept, "branch"), LinkedSession("weaklink0001", "latest")],
            Threshold(), branch=BRANCH, artifacts=None, external=None, strict_links=True,
            on_report=lambda report, store, entire: seen.append(
                session_entries(report, store, entire)),
        )
        [sessions] = seen
        record = build_change_record(report, sessions, change=dict(LOCAL_CHANGE))
        involvement = record["agent_involvement"]
        self.assertEqual([s["session_id"] for s in involvement["sessions"]], [kept])
        self.assertTrue(involvement["strict_links"])
        self.assertEqual(involvement["refused_sessions"],
                         [{"session_id": "weaklink0001", "link": "latest"}])
        self.assertEqual(sum(line.startswith("--strict-links refused 1 weakly linked")
                             for line in record["limits"]), 1)
        record = self.record(self.report(kept))
        self.assertEqual((record["agent_involvement"]["strict_links"],
                          record["agent_involvement"]["refused_sessions"]), (False, []))
        self.assertFalse(any("--strict-links" in line for line in record["limits"]))

    def test_no_sessions(self):
        record = self.record(self.report(), change={**LOCAL_CHANGE, "forge": "github"})
        self.assertEqual(record["agent_involvement"]["sessions"], [])
        self.assertEqual(record["agent_involvement"]["evidence"], "none")
        self.assertIn(
            "No agent session was linked. That does not show that no agent took part.",
            record["limits"],
        )
        self.assertFalse(any("No CI system" in line for line in record["limits"]))

    def test_limits_say_when_ci_was_read(self):
        sid = _good_session(self.store)
        ci = CIResult("passed", "a" * 40, "octo/demo", ok=1)
        report = build_report(self.store, [LinkedSession(sid, "branch")], Threshold(),
                              branch=BRANCH, ci=ci)
        record = self.record(report)
        self.assertEqual(record["evidence"]["testing"]["facts"]["crosscheck"]["ci"]["state"],
                         "passed")
        self.assertIn("CI check runs and statuses on the head commit were read once, into "
                      "evidence.testing.facts.crosscheck.ci. The pipeline record holds them "
                      "in full.", record["limits"])
        self.assertFalse(any("CI results are not read" in line for line in record["limits"]))
        self.assertIn("CI results are not read. The pipeline record holds them.",
                      self.record(self.report(sid))["limits"])

    def test_review_note_session_is_described_from_the_note(self):
        sid = _good_session(self.store)
        note = {"sessions": [{
            "session_id": sid, "event_count": 9, "events_sha256": "a" * 64, "chain": "b" * 64,
        }]}
        report = self.report(sid, link="note", note=NoteEvidence(
            "used", note=note, match="head", commit=SHA,
        ))
        empty = TraceStore(os.path.join(self.tmp.name, "empty"))
        sessions = session_entries(report, empty)
        [session] = build_change_record(report, sessions, change=dict(LOCAL_CHANGE))[
            "agent_involvement"]["sessions"]
        self.assertEqual(session["evidence_source"], "review_note")
        self.assertEqual(session["review_note"], {
            "commit": SHA, "match": "head", "event_count": 9, "events_sha256": "a" * 64,
            "chain": "b" * 64,
        })
        self.assertIsNone(session["source_trace_sha256"])
        limits = build_change_record(report, sessions, change=dict(LOCAL_CHANGE))["limits"]
        self.assertTrue(any("author-reported and unsigned" in line for line in limits))
        self.assertFalse(any("no source trace digest" in line for line in limits))

    def test_text_that_is_not_unicode_is_escaped(self):
        sid = _good_session(self.store)
        record = self.record(self.report(sid, branch="agent/\udcff"))
        json.dumps(record, ensure_ascii=False).encode("utf-8")
        self.assertEqual(record["agent_involvement"]["linked_branch"], "agent/\\udcff")


class TestReviewJUnitFlag(_Case):
    def run_review(self, *argv):
        args = build_parser().parse_args(["--trace-dir", str(self.store.base_dir), "review", *argv])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                patch("agent_trace.reviewability.current_branch", return_value=BRANCH), \
                patch("agent_trace.reviewability.pr_changed_files", return_value=None):
            code = cmd_review(args)
        return code, out.getvalue(), err.getvalue()

    def test_writes_the_file_and_keeps_the_exit_code(self):
        _good_session(self.store)
        path = os.path.join(self.tmp.name, "reports", "review.junit.xml")
        for argv, expected in (((), 0), (("--fail-on", "partial"), 1)):
            with self.subTest(argv=argv):
                code, out, _ = self.run_review("--junit", path, *argv)
                self.assertEqual(code, expected)
                self.assertIn("Reviewability:", out)
                with open(path, encoding="utf-8") as handle:
                    root, _ = _suite(handle.read())
                self.assertEqual(int(root.get("failures")) > 0, code == 1)

    def test_unwritable_file_exits_two_and_prints_nothing(self):
        _good_session(self.store)
        blocker = os.path.join(self.tmp.name, "file")
        with open(blocker, "w", encoding="utf-8") as handle:
            handle.write("x")
        code, out, err = self.run_review("--junit", os.path.join(blocker, "review.xml"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("review: cannot write --junit:", err)

    def test_an_error_before_the_review_writes_no_file(self):
        path = os.path.join(self.tmp.name, "review.junit.xml")
        code, _, _ = self.run_review("nosuchsession", "--junit", path)
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(path))


class TestReviewChangeRecordFlag(TestReviewJUnitFlag):
    def run_review(self, *argv):
        with patch("agent_trace.review_gate.change_context", return_value=dict(LOCAL_CHANGE)):
            return super().run_review(*argv)

    def test_writes_both_files(self):
        sid = _good_session(self.store)
        junit = os.path.join(self.tmp.name, "out", "review.junit.xml")
        path = os.path.join(self.tmp.name, "out", "change.json")
        for argv, expected in (((), 0), (("--fail-on", "partial"), 1)):
            with self.subTest(argv=argv):
                code, out, _ = self.run_review("--junit", junit, "--change-record", path, *argv)
                self.assertEqual(code, expected)
                self.assertIn("Reviewability:", out)
                with open(path, encoding="utf-8") as handle:
                    record = json.load(handle)
                self.assertEqual(record["gate"]["exit_code"], code)
                [session] = record["agent_involvement"]["sessions"]
                self.assertEqual(session["session_id"], sid)
                self.assertIsNotNone(session["source_trace_sha256"])
                self.assertTrue(os.path.exists(junit))

    def test_a_failed_write_leaves_neither_file(self):
        _good_session(self.store)
        junit = os.path.join(self.tmp.name, "review.junit.xml")
        blocker = os.path.join(self.tmp.name, "file")
        with open(blocker, "w", encoding="utf-8") as handle:
            handle.write("x")
        code, out, err = self.run_review(
            "--junit", junit, "--change-record", os.path.join(blocker, "change.json"),
        )
        self.assertEqual((code, out), (2, ""))
        self.assertIn("review: cannot write --change-record:", err)
        self.assertFalse(os.path.exists(junit))

    def test_a_failed_write_keeps_an_existing_file(self):
        _good_session(self.store)
        junit = os.path.join(self.tmp.name, "review.junit.xml")
        with open(junit, "w", encoding="utf-8") as handle:
            handle.write("previous run")
        blocker = os.path.join(self.tmp.name, "file")
        with open(blocker, "w", encoding="utf-8") as handle:
            handle.write("x")
        before = sorted(os.listdir(self.tmp.name))
        code, out, _err = self.run_review(
            "--junit", junit, "--change-record", os.path.join(blocker, "change.json"),
        )
        self.assertEqual((code, out), (2, ""))
        with open(junit, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "previous run")
        # The staged file is gone too.
        self.assertEqual(sorted(os.listdir(self.tmp.name)), before)

    def test_a_failed_rename_removes_the_file_written(self):
        _good_session(self.store)
        junit = os.path.join(self.tmp.name, "review.junit.xml")
        record = os.path.join(self.tmp.name, "change.json")
        before = sorted(os.listdir(self.tmp.name))

        def commit(temporary, path):
            if str(path) == record:
                raise OSError("rename failed")
            commit_atomic(temporary, path)

        with patch("agent_trace.review_gate.commit_atomic", side_effect=commit):
            code, out, err = self.run_review("--junit", junit, "--change-record", record)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("review: cannot write --change-record: rename failed", err)
        self.assertEqual(sorted(os.listdir(self.tmp.name)), before)

    def test_a_failed_rename_puts_back_the_file_replaced(self):
        _good_session(self.store)
        junit = os.path.join(self.tmp.name, "review.junit.xml")
        record = os.path.join(self.tmp.name, "change.json")
        for path in (junit, record):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("previous run")
        before = sorted(os.listdir(self.tmp.name))

        def commit(temporary, path):
            if str(path) == record:
                raise OSError("rename failed")
            commit_atomic(temporary, path)

        with patch("agent_trace.review_gate.commit_atomic", side_effect=commit):
            code, out, err = self.run_review("--junit", junit, "--change-record", record)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("review: cannot write --change-record: rename failed", err)
        for path in (junit, record):
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "previous run")
        self.assertEqual(sorted(os.listdir(self.tmp.name)), before)

    def test_a_target_that_is_not_a_file_is_refused_before_anything_is_written(self):
        _good_session(self.store)
        junit = os.path.join(self.tmp.name, "review.junit.xml")
        with open(junit, "w", encoding="utf-8") as handle:
            handle.write("previous run")
        directory = os.path.join(self.tmp.name, "change.json")
        os.mkdir(directory)
        before = sorted(os.listdir(self.tmp.name))
        code, out, err = self.run_review("--junit", junit, "--change-record", directory)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("review: cannot write --change-record: not a regular file", err)
        with open(junit, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "previous run")
        self.assertEqual(sorted(os.listdir(self.tmp.name)), before)
        self.assertEqual(os.listdir(directory), [])

    def test_the_same_file_for_both_flags_is_refused(self):
        _good_session(self.store)
        path = os.path.join(self.tmp.name, "review.out")
        code, out, err = self.run_review("--junit", path, "--change-record", "./review.out")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("review: --junit and --change-record name the same file", err)
        self.assertFalse(os.path.exists(path))

    def test_names_that_differ_only_in_case_follow_the_file_system(self):
        _good_session(self.store)
        probe = os.path.join(self.tmp.name, "probe")
        with open(probe, "w", encoding="utf-8"):
            pass
        ignores_case = os.path.exists(os.path.join(self.tmp.name, "PROBE"))
        os.unlink(probe)
        junit = os.path.join(self.tmp.name, "out.xml")
        record = os.path.join(self.tmp.name, "OUT.xml")
        before = sorted(os.listdir(self.tmp.name))
        code, out, err = self.run_review("--junit", junit, "--change-record", record)
        if ignores_case:
            self.assertEqual((code, out), (2, ""))
            self.assertIn("review: --junit and --change-record name the same file", err)
            self.assertEqual(sorted(os.listdir(self.tmp.name)), before)
        else:
            self.assertEqual(code, 0)
            self.assertEqual(sorted(os.listdir(self.tmp.name)),
                             sorted([*before, "out.xml", "OUT.xml"]))
        # Once one exists, the file system answers directly.
        with open(junit, "w", encoding="utf-8") as handle:
            handle.write("previous run")
        self.assertEqual(_same_file(junit, record), ignores_case)

    def test_case_only_names_ask_the_nearest_directory_that_exists(self):
        base = os.path.join(self.tmp.name, "new")
        for ignores_case in (True, False):
            with self.subTest(ignores_case=ignores_case), \
                    patch("agent_trace.review_gate._ignores_case",
                          return_value=ignores_case) as probe:
                self.assertEqual(
                    _same_file(os.path.join(base, "Out", "a.xml"),
                               os.path.join(base, "out", "a.xml")),
                    ignores_case,
                )
                probe.assert_called_once_with(os.path.realpath(self.tmp.name))
                self.assertFalse(_same_file(os.path.join(base, "a.xml"),
                                            os.path.join(base, "b.xml")))
                probe.assert_called_once()

    def test_the_digest_is_of_the_events_the_findings_were_assessed_from(self):
        sid = _good_session(self.store)
        report = self.report(sid)
        packet = build_evidence_packet(self.store, sid)
        # A running agent appends an event after the review read the session.
        self.store.append_event(sid, TraceEvent(
            event_type=EventType.ERROR, timestamp=1100.0, session_id=sid,
            data={"message": "tests failed"},
        ))
        [session] = session_entries(report, self.store)
        self.assertEqual(session["source_trace_sha256"],
                         packet.manifest["integrity"]["source_trace_sha256"])

    def test_a_merge_queue_record_names_the_branch_review_linked(self):
        sid = _good_session(self.store)
        queue = f"gh-readonly-queue/main/pr-34-{SHA}"
        event = os.path.join(self.tmp.name, "event.json")
        with open(event, "w", encoding="utf-8") as handle:
            json.dump({"merge_group": {
                "head_ref": f"refs/heads/{queue}", "base_ref": "refs/heads/main",
                "head_sha": MERGE_SHA,
            }}, handle)
        path = os.path.join(self.tmp.name, "change.json")
        args = build_parser().parse_args([
            "--trace-dir", str(self.store.base_dir), "review", "--change-record", path,
        ])
        for head_ref, branch in ((lambda *_a, **_k: BRANCH, BRANCH),
                                 (PRCommentError("HTTP 404"), queue)):
            with self.subTest(branch=branch), _ci_env(
                GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="merge_group",
                GITHUB_REPOSITORY="octo/app", GITHUB_EVENT_PATH=event,
                GITHUB_REF=f"refs/heads/{queue}",
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                    patch("agent_trace.reviewability.current_branch", return_value="HEAD"), \
                    patch("agent_trace.reviewability.pr_changed_files", return_value=None), \
                    patch("agent_trace.pr_comment.merge_queue_head_ref", side_effect=head_ref):
                self.assertEqual(cmd_review(args), 0)
                with open(path, encoding="utf-8") as handle:
                    record = json.load(handle)
                change = record["change"]
                self.assertEqual(
                    (change["id"], change["source_branch"], change["target_branch"],
                     change["head_sha"]),
                    ("34", branch, "main", None),
                )
                if branch == BRANCH:
                    self.assertEqual(record["agent_involvement"]["linked_branch"], BRANCH)
                    [session] = record["agent_involvement"]["sessions"]
                    self.assertEqual((session["session_id"], session["link"]), (sid, "branch"))
                self.assertEqual(
                    any("head branch was not read" in line for line in record["limits"]),
                    branch == queue,
                )

    def test_a_number_that_is_not_json_leaves_the_digest_out(self):
        sid = _good_session(self.store)
        events = self.store._session_file(sid, "events.ndjson", "event stream")
        with open(events, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "event_type": "decision", "timestamp": 1100.0, "event_id": "nan000000001",
                "session_id": sid, "data": {"score": float("nan")},
            }) + "\n")
        path = os.path.join(self.tmp.name, "change.json")
        code, _out, err = self.run_review("--change-record", path)
        self.assertIn(code, (0, 1), err)
        with open(path, encoding="utf-8") as handle:
            record = json.load(handle)
        [session] = record["agent_involvement"]["sessions"]
        self.assertIsNone(session["source_trace_sha256"])
        self.assertTrue(any(f"Session {sid} has no source trace digest" in line
                            and "not valid JSON" in line for line in record["limits"]))


if __name__ == "__main__":
    unittest.main()
