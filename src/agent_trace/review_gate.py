"""Merge-gate files for ``agent-strace review``.

``--junit FILE`` writes the review as JUnit XML. GitLab merge requests, Azure
Pipelines, Bitbucket Pipelines and Jenkins show that test report format next
to the test results, so the review reads the same on each of them. Each
finding is one test case. A finding that fails the threshold is a failure. An
inconclusive finding that does not fail it is skipped. The cognitive debt and
disclosure checks, when on, are one case each. The report has a failure
exactly when the review exits 1.

The file holds no prompt text, command strings or timestamps, so the same
review gives the same file. It is written before the review prints, and only
when the review exits 0 or 1.
"""

from __future__ import annotations

import argparse
from xml.sax.saxutils import escape, quoteattr

from .fileutil import write_atomic
from .inert import inert
from .reviewability import (
    _NOT_WRITTEN,
    _PATH_PREVIEW,
    _SESSION_PREVIEW,
    ReviewReport,
    _headline,
    _not_written,
    _scope_paths,
    session_source,
)

JUNIT_SUITE = "agent-trace review"
JUNIT_CLASSNAME = "agent-trace.review"
_FOOTER = (
    "Captured session evidence only. CI results are not read. "
    "See https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/review.md"
)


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
    footer = [line for line in (summary, _FOOTER) if line]
    lines.append(f"    <system-out>{chr(10).join(_text(line) for line in footer)}</system-out>")
    lines.extend(["  </testsuite>", "</testsuites>", ""])
    return "\n".join(lines)


def add_gate_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the merge-gate file flags to the ``review`` parser."""
    parser.add_argument(
        "--junit", default="", metavar="FILE",
        help="also write the review as JUnit XML, for CI test reports and merge checks",
    )


def write_gate_outputs(report: ReviewReport, *, junit: str = "") -> None:
    """Render every requested file, then write each one atomically.

    Raises OSError or ValueError when a file cannot be written.
    """
    outputs = []
    if junit:
        outputs.append((junit, render_junit(report)))
    for path, text in outputs:
        write_atomic(path, text)


__all__ = [
    "JUNIT_SUITE",
    "add_gate_arguments",
    "render_junit",
    "write_gate_outputs",
]
