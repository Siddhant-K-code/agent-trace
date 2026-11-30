"""Tests for the merge-gate files of ``agent-strace review`` (review_gate.py)."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from agent_trace.cli import build_parser
from agent_trace.disclosure_check import DisclosureResult
from agent_trace.review_gate import render_junit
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
)
from agent_trace.store import TraceStore

try:
    from test_reviewability import BRANCH, SECRET_PROMPT, _good_session
except ImportError:  # pragma: no cover - run as a package module
    from tests.test_reviewability import BRANCH, SECRET_PROMPT, _good_session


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


if __name__ == "__main__":
    unittest.main()
