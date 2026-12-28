"""Compare only named test outcomes recorded by the same runner in one session."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from xml.etree import ElementTree

from .redact import redact_value
from .runner_summary import _ANSI_RE

RUNNERS = {"pytest", "go test", "jest", "vitest"}
_NODE = r"([^\s:]+\.py::\S+)"
_VERBOSE = re.compile(_NODE + r"\s+(PASSED|FAILED|ERROR)(?:\s+\[\s*\d+%\])?")
_SHORT = re.compile(r"(PASSED|FAILED|ERROR)\s+" + _NODE + r"(?: - .*)?")
_GO = re.compile(r"--- (PASS|FAIL): (\S+) \([\d.]+s\)")
_JS = re.compile(r"([✓✔√×✕✗✖])\s+(.+)")
# Failed suites (❯), skipped (↓) and todo (□) rows also mark Vitest tree boundaries.
_VITEST_ROW = re.compile(r"[✓✔√×✕✗✖❯↓□]\s+.+")
_JS_TIME = re.compile(r"(?<!\s)\s+\(?[\d.]+\s*m?s\)?$")
_GROUPS = ("fixed", "still_passing", "broken", "new", "not_rerun")


def report_paths(words: tuple[str, ...]) -> list[str]:
    """Explicit report destinations only, never a guessed default path."""
    paths = []
    for i, word in enumerate(words):
        if word == "--":
            break
        flag, sep, path = word.partition("=")
        if flag in {"--junitxml", "--junit-xml", "--outputFile"}:
            if not sep and i + 1 < len(words):
                path = words[i + 1]
            paths.append(path)
    return paths


def _junit(text: str) -> dict[str, bool]:
    # Read only a captured report, never follow paths from a transcript.
    if "<!" in text:
        return {}
    try:
        root = ElementTree.fromstring(text)
    except (ValueError, ElementTree.ParseError):
        return {}
    if root.tag not in ("testsuites", "testsuite"):
        return {}
    cases = {}
    for case in root.iter("testcase"):
        name = case.get("name")
        if not name or case.find("skipped") is not None:
            continue
        prefix = case.get("classname")
        key = f"{prefix}::{name}" if prefix else name
        if key in cases:
            return {}
        cases[key] = case.find("failure") is None and case.find("error") is None
    return cases


def _has_vitest_count(line: str) -> bool:
    return re.search(r"\(\d+\)$", _JS_TIME.sub("", line)) is not None


def _result_lines(label: str, text: str) -> Iterator[str]:
    previous = ""
    previous_indent = 0
    for raw in text.splitlines():
        if len(raw) > 2048:
            continue
        clean = _ANSI_RE.sub("", raw).rstrip()
        line = clean.lstrip()
        if label != "vitest":
            yield line
            continue
        if not _VITEST_ROW.fullmatch(line):
            continue
        # ❯ also starts stack frames and annotations. Failed suites end in a count.
        if line[0] == "❯" and not _has_vitest_count(line):
            continue
        indent = len(clean) - len(line)
        # A trailing count denotes a suite only if the next tree row is nested.
        if previous and (indent <= previous_indent or not _has_vitest_count(previous)):
            yield previous
        previous = line if _JS.fullmatch(line) else ""
        previous_indent = indent
    if previous:
        yield previous


def outcomes(label: str, text: str | None) -> dict[str, bool]:
    """A missing or ambiguous observation cannot establish a transition."""
    if not text or len(text) > 1_000_000:
        return {}
    if text.lstrip().startswith(("<?xml", "<testsuite")):
        cases = _junit(text.strip())
    else:
        cases = {}
        errors = set()
        for line in _result_lines(label, text):
            error = False
            if label == "pytest" and (m := _VERBOSE.fullmatch(line)):
                name, passed, error = m[1], m[2] == "PASSED", m[2] == "ERROR"
            elif label == "pytest" and (m := _SHORT.fullmatch(line)):
                name, passed, error = m[2], m[1] == "PASSED", m[1] == "ERROR"
            elif label == "go test" and (m := _GO.fullmatch(line)):
                name, passed = m[2], m[1] == "PASS"
            elif label in ("jest", "vitest") and (m := _JS.fullmatch(line)):
                name, passed = _JS_TIME.sub("", m[2]), m[1] in "✓✔√"
                if re.search(r"\(\d+ tests?\b", name):
                    continue
            else:
                continue
            # A teardown ERROR supersedes a pass even if -rA repeats it later.
            if error:
                errors.add(name)
            if name in errors:
                cases[name] = False
                continue
            if name in cases and (label != "pytest" or cases[name] != passed):
                return {}
            cases[name] = passed
    if len(cases) > 5000 or any(
        len(name) > 300 or not name.isprintable() or redact_value(name) != name
        for name in cases
    ):
        return {}
    return cases


def compare(session_id: str, label: str, baseline: dict[str, bool] | None,
            final: dict[str, bool], intermediate: set[str]) -> dict[str, Any]:
    fact = {"session_id": session_id, "label": label}
    if not baseline:
        return {**fact, "state": "no_baseline"}
    if not final:
        return {**fact, "state": "no_rerun"}
    shared = baseline.keys() & final.keys()
    return {
        **fact, "state": "compared",
        "fixed": sorted(k for k in shared if not baseline[k] and final[k]),
        "still_passing": sorted(k for k in shared if baseline[k] and final[k]),
        "broken": sorted(k for k in shared if baseline[k] and not final[k]),
        "new": sorted(final.keys() - baseline.keys()),
        "not_rerun": sorted(baseline.keys() - final.keys() - intermediate),
    }


def counts(facts: list[dict[str, Any]]) -> str:
    compared = [f for f in facts if f["state"] == "compared"]
    if not compared:
        return ""
    return " Named tests: " + ", ".join(
        f"{sum(len(f[k]) for f in compared)} {k.replace('_', ' ')}" for k in _GROUPS
    ) + "."
