"""Read a test run's outcome from the runner's own final summary.

A shell call's exit status belongs to the whole invocation, so in
``pytest | tail -5`` it is the exit status of ``tail``. When that status
cannot be pinned on the test runner, the runner's final summary in the linked
output can still say how the run ended.

Parsing is deterministic and strict. Only the closing summary that the runner
itself prints counts. A summary that is absent, repeated, cut off, or that
contradicts itself gives no outcome. Output that was redacted, omitted, or
cut short by the recorder or an import is not read.

A hook sees the whole output before it cuts it. :func:`count_summaries` saves
what the summaries in it say as numbers and fixed words, and
:func:`counted_outcome` reads them with the same rules (ADR-0019).

Supported runners: unittest, pytest, jest, vitest. Runners without one
run-wide summary line (``go test``, ``cargo test``) print one line per package
or binary, and a ``tail`` can drop a failing one, so they are not read.
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable

from .event_data import is_redacted
from .models import EventType, TraceEvent

SUMMARY_RUNNERS = frozenset({"unittest", "pytest", "jest", "vitest"})
# Bun counts qualify for an advisory only. Never infer a command's status
# from a Bun footer in a pipe or an otherwise unattributed result.
RETRY_RUNNERS = SUMMARY_RUNNERS | {"bun test"}

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Ends of a result cut short: the marker the hook recorder appends, and the
# three dots the Claude Code and gh-aw imports and the proxy preview append.
_TRUNCATION_SUFFIXES = ("... (truncated)", "...")
_TEXT_KEYS = ("result", "output", "content_preview")
_STREAM_KEYS = ("stdout", "stderr", "output")


def _unwrap_mapping(text: str) -> str | None:
    """Return the streams of a result recorded as a dict, else ``text``.

    Hooks record a tool response object as JSON. Sessions recorded before
    that hold ``str(dict)``, which escapes newlines. Only a complete literal
    is read; anything else is left as is.
    """
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return text
    value: Any = None
    try:
        value = json.loads(stripped)
    except (ValueError, RecursionError):
        try:
            value = ast.literal_eval(stripped)
        except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError):
            return text
    return _streams(value) if isinstance(value, dict) else text


def _streams(value: dict) -> str | None:
    """Return the streams of a result object, or None when it has none or the agent cut it."""
    if value.get("truncated") or value.get("output_truncated") or value.get("content_omitted"):
        return None
    streams = [value[key] for key in _STREAM_KEYS if isinstance(value.get(key), str)]
    if any(stream.rstrip().endswith(_TRUNCATION_SUFFIXES) for stream in streams):
        return None
    return "\n".join(streams) if streams else None


def output_text(result: TraceEvent | None) -> str | None:
    """Return the readable output of one linked tool result, or None.

    None when there is no result, it is an error event, it was redacted, its
    content was omitted, or it was cut short: it is marked ``truncated`` or
    ``output_truncated``, or its stored text ends with the hook marker or with
    three dots.
    """
    if result is None or result.event_type != EventType.TOOL_RESULT or is_redacted(result):
        return None
    data = result.data if isinstance(result.data, dict) else {}
    if (
        data.get("content_omitted")
        or data.get("truncated") is True
        or data.get("output_truncated") is True
    ):
        return None
    text = next(
        (data[key] for key in _TEXT_KEYS if isinstance(data.get(key), str) and data[key].strip()),
        None,
    )
    if text is None:
        streams = [data[key] for key in ("stdout", "stderr") if isinstance(data.get(key), str)]
        if any(stream.rstrip().endswith(_TRUNCATION_SUFFIXES) for stream in streams):
            return None
        text = "\n".join(streams) if streams else None
    if text is None or "[REDACTED" in text or text.rstrip().endswith(_TRUNCATION_SUFFIXES):
        return None
    text = _unwrap_mapping(text)
    if text is None or "[REDACTED" in text:
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def received_text(tool_output: object) -> str | None:
    """Return the readable output in a hook payload, as :func:`output_text` reads a stored one.

    None when the payload holds no text or says that the agent already cut it.
    """
    if isinstance(tool_output, dict):
        text = _streams(tool_output)
    elif isinstance(tool_output, str) and not tool_output.rstrip().endswith(_TRUNCATION_SUFFIXES):
        text = _unwrap_mapping(tool_output)
    else:
        text = None
    return None if text is None else text.replace("\r\n", "\n").replace("\r", "\n")


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.split("\n")]


@dataclass(frozen=True)
class NoPass:
    """A complete summary reports skips or an empty run without a confirmed pass."""

    skipped: int

    def describe(self) -> str:
        if not self.skipped:
            return "no tests reported"
        noun = "skip" if self.skipped == 1 else "skips"
        return f"{self.skipped} {noun} reported, no pass confirmed"


@dataclass(frozen=True)
class _Run:
    """A known outcome may still lack a reliable count for comparing retries."""

    outcome: str
    count: int | None = None


_Summary = _Run | NoPass | None


# unittest -------------------------------------------------------------------

# Matched across whitespace, so a result recorded with its newlines collapsed
# reads the same as the original output.
_UNITTEST_RAN = re.compile(r"(?<!\S)Ran (\d+) tests? in \d+(?:\.\d+)?s(?!\S)")
_UNITTEST_SUMMARY = re.compile(
    r"(?<!\S)Ran (\d+) tests? in \d+(?:\.\d+)?s\s+(OK|FAILED|NO TESTS RAN)(?: \(([^()]*)\))?(?!\S)"
)
_UNITTEST_COUNT = re.compile(r"^(failures|errors|skipped|expected failures|unexpected successes)=(\d+)$")


def _count(value: str) -> int:
    # Bound conversions even on Python versions without an integer digit limit.
    if len(value) > 15:
        raise ValueError("test count too large")
    return int(value)


def _unittest_counts(detail: str | None) -> dict[str, int] | None:
    counts: dict[str, int] = {}
    for part in (detail.split(", ") if detail else []):
        match = _UNITTEST_COUNT.match(part)
        if match is None or match.group(1) in counts:
            return None
        counts[match.group(1)] = _count(match.group(2))
    return counts


def _unittest_outcome(total: int, word: object, counts: dict[str, int]) -> str | NoPass | None:
    bad = counts.get("failures", 0) + counts.get("errors", 0) + counts.get("unexpected successes", 0)
    ran_ok = total - counts.get("skipped", 0) - counts.get("expected failures", 0)
    if word == "OK" and not bad and ran_ok <= 0 and not counts.get("expected failures"):
        return NoPass(counts.get("skipped", 0))
    if word == "NO TESTS RAN" and not total and not counts:
        return NoPass(0)
    if word == "OK" and bad == 0 and ran_ok > 0:
        return "passed"
    if word == "FAILED" and bad > 0:
        return "failed"
    return None


def _unittest(text: str) -> _Summary:
    if len(_UNITTEST_RAN.findall(text)) != 1:
        return None
    summary = _UNITTEST_SUMMARY.search(text)
    if summary is None:
        return None
    total, word, detail = _count(summary.group(1)), summary.group(2), summary.group(3)
    counts = _unittest_counts(detail)
    if counts is None:
        return None
    outcome = _unittest_outcome(total, word, counts)
    if isinstance(outcome, NoPass) and word == "OK":
        # Fixture and subtest skips are counted separately from test methods.
        # A fixture skip and a passing test can also give Ran 1 / skipped=1.
        # Only use progress to withhold this qualification, never to infer
        # a pass in the absence of a successful exit status.
        before = text[:summary.start()].rstrip()
        progress = before.splitlines()
        if total and progress and progress[-1] == "-" * 70:
            lines = progress[:-1]
            if lines and re.fullmatch(r"[s.]+", lines[-1]) and "." in lines[-1]:
                return None
            if any(re.fullmatch(r"\S+ \([^)]+\) \.\.\. ok", line) for line in lines):
                return None
    if not isinstance(outcome, str):
        return outcome
    # Skips and failures can be counted per fixture or subtest. Do not
    # subtract them from a method count or accept an unfinished "(...".
    comparable = (
        counts.keys() <= {"failures"} and counts.get("failures", 0) <= total
        and not text[summary.end():].lstrip().startswith("(")
    )
    return _Run(outcome, total if comparable else None)


# pytest ---------------------------------------------------------------------

_PYTEST_DURATION = r"in \d+(?:\.\d+)?(?:s|\sseconds)(?: \(\d+:\d\d:\d\d(?:\.\d+)?\))?"
_PYTEST_LINE = re.compile(
    r"^(?:=+ )?(?P<items>\d+ [a-z]+(?:, \d+ [a-z]+)*|no tests ran) " + _PYTEST_DURATION + r"(?: =+)?$"
)
_PYTEST_WORDS = {
    "passed": "passed", "failed": "failed", "error": "error", "errors": "error",
    "skipped": "skipped", "xfailed": "xfailed", "xpassed": "xpassed",
    "warning": "warning", "warnings": "warning", "deselected": "deselected",
    "rerun": "rerun", "reruns": "rerun",
}
# A coverage gate fails the run after the summary says the tests passed.
_PYTEST_GATE = re.compile(
    r"Required test coverage of [\d.]+% not reached|Coverage failure: total of",
)


def _counts(items: list[str], words: dict[str, str]) -> dict[str, int] | None:
    counts: dict[str, int] = {}
    for item in items:
        number, _, word = item.partition(" ")
        key = words.get(word)
        if key is None or key in counts or not number.isdigit():
            return None
        counts[key] = _count(number)
    return counts


def _pytest_stopped(line: str) -> bool:
    return line.startswith("INTERNALERROR>") or (line.startswith("!!!") and (
        line.endswith("!!!")
        or line.lstrip("! ").startswith(("KeyboardInterrupt", "Interrupted:", "_pytest.outcomes.Exit"))
    ))


def _pytest_totals(text: str) -> tuple[dict[str, int] | None, bool]:
    lines = _lines(text)
    matches = [match for match in map(_PYTEST_LINE.match, lines) if match]
    if len(matches) != 1:
        return None, False
    # An interrupted run can print a passing subset just before exiting 2.
    # Retain explicit failures, but never infer a pass or compare these totals.
    gated = any(_PYTEST_GATE.search(line) or _pytest_stopped(line) for line in lines)
    if matches[0].group("items") == "no tests ran":
        return {}, gated
    return _counts(matches[0].group("items").split(", "), _PYTEST_WORDS), gated


def _pytest(text: str) -> _Summary:
    counts, gated = _pytest_totals(text)
    return None if counts is None else _pytest_outcome(counts, gated)


def _pytest_outcome(counts: dict[str, int], gated: bool) -> _Summary:
    if not counts:
        return None if gated else NoPass(0)
    count = None
    if not gated and counts.keys() <= {"passed", "failed", "skipped", "warning"}:
        count = counts.get("passed", 0) + counts.get("failed", 0)
    if counts.get("failed", 0) or counts.get("error", 0):
        return _Run("failed", count)
    if counts.get("skipped") and not gated and counts.keys() <= {"skipped", "warning", "deselected"}:
        return NoPass(counts["skipped"])
    if counts.get("passed", 0) and not gated:
        return _Run("passed", count)
    return None


# jest and vitest ------------------------------------------------------------

# Jest: "Tests:       1 failed, 2 passed, 3 total". When suites were skipped
# the suites line reads "1 passed, 1 of 2 total": the first number counts only
# failed and passed suites.
_JEST_LINE = re.compile(
    r"^(?P<name>Test Suites|Tests):\s+(?P<items>(?:\d+ [a-z]+, )*)"
    r"(?P<count>\d+)(?: of (?P<total>\d+))? total$"
)
_JEST_NAMES = ("Test Suites", "Tests")
_JEST_WORDS = {word: word for word in ("failed", "passed", "skipped", "todo")}
# Stop at the next start, so a long line that repeats it is still read in one pass.
_JEST_GATE = re.compile(r"coverage threshold for (?:(?!coverage threshold for (?!not met)).)* not met")
# Vitest: "Tests  1 failed | 2 passed (3)".
_VITEST_LINE = re.compile(
    r"^(?P<name>Test Files|Tests)\s+(?P<items>\d+ [a-z]+(?: \| \d+ [a-z]+)*) \((?P<count>\d+)\)$"
)
_VITEST_NAMES = ("Test Files", "Tests")
_VITEST_WORDS = {word: word for word in ("failed", "passed", "skipped", "todo")}
_VITEST_ERRORS = re.compile(r"^Errors\s+(\d+) errors?$")
_VITEST_GATE = re.compile(r"Coverage for \w+ \([\d.]+%\) does not meet (global )?threshold", re.IGNORECASE)


def has_summary_marker(runner: str, result: TraceEvent | None) -> bool:
    """Distinguish a progress update from a summary that could not be graded."""
    text = _ANSI_RE.sub("", output_text(result) or "")
    if runner == "unittest":
        return bool(_UNITTEST_RAN.search(text))
    markers = {
        "pytest": (_PYTEST_LINE, _PYTEST_GATE),
        "jest": (_JEST_LINE, _JEST_GATE),
        "vitest": (_VITEST_LINE, _VITEST_ERRORS, _VITEST_GATE),
    }.get(runner, ())
    return any(pattern.search(line) for line in _lines(text) for pattern in markers)


def _split_jest(items: str) -> list[str]:
    return [item for item in items.split(", ") if item]


def _split_vitest(items: str) -> list[str]:
    return items.split(" | ")


def _suite_counts(
    match: re.Match[str], split: Callable[[str], list[str]], words: dict[str, str],
) -> dict[str, int] | None:
    """Return the counts of one line with its ``total``, and ``ran`` for "ran of total"."""
    counts = _counts(split(match.group("items")), words)
    if counts is None:
        return None
    total = match.groupdict().get("total")
    if total is None:
        return {**counts, "total": _count(match.group("count"))}
    return {**counts, "ran": _count(match.group("count")), "total": _count(total)}


def _adds_up(name: str, counts: dict[str, int]) -> bool:
    listed = sum(number for word, number in counts.items() if word not in ("ran", "total"))
    if counts.get("total") is None:
        return False
    if "ran" not in counts:
        return listed == counts["total"]
    # "of N" only makes sense for suites.
    return (name == "Test Suites" and counts.get("failed", 0) + counts.get("passed", 0) == counts["ran"]
            and listed <= counts["total"])


def _suite_lines(
    lines: list[str], pattern: re.Pattern[str], split: Callable[[str], list[str]],
    words: dict[str, str], names: tuple[str, str],
) -> tuple[dict[str, int], dict[str, int]] | None:
    found: list[tuple[str, dict[str, int] | None]] = [
        (match.group("name"), _suite_counts(match, split, words))
        for match in map(pattern.match, lines) if match
    ]
    return _one_of_each(found, names)


def _one_of_each(
    found: list[tuple[str, dict[str, int] | None]], names: tuple[str, str],
) -> tuple[dict[str, int], dict[str, int]] | None:
    """Return the suite and the test counts when each is there once and adds up."""
    if sorted(name for name, _ in found) != sorted(names):
        return None
    entries = {}
    for name, counts in found:
        if counts is None or not _adds_up(name, counts):
            return None
        entries[name] = {word: number for word, number in counts.items() if word not in ("ran", "total")}
    return entries[names[0]], entries[names[1]]


def _suite_outcome(files: dict[str, int], tests: dict[str, int], gated: bool) -> _Summary:
    count = None
    if (
        not gated and (files.keys() | tests.keys()) <= {"passed", "failed", "skipped"}
        and files.get("failed", 0) <= tests.get("failed", 0)
        and bool(files.get("failed")) == bool(tests.get("failed"))
        and files.get("passed", 0) <= tests.get("passed", 0)
        and (files.get("failed") or files.get("passed"))
    ):
        count = tests.get("passed", 0) + tests.get("failed", 0)
    if files.get("failed", 0) or tests.get("failed", 0):
        return _Run("failed", count)
    if tests.get("skipped") and not gated and not tests.get("todo") and not tests.get("passed"):
        return NoPass(tests["skipped"])
    if tests.get("passed", 0) and not gated:
        return _Run("passed", count)
    return None


def _jest(text: str) -> _Summary:
    lines = _lines(text)
    parsed = _suite_lines(
        lines, _JEST_LINE, _split_jest, _JEST_WORDS, _JEST_NAMES,
    )
    if parsed is None:
        return None
    gated = any(_JEST_GATE.search(line) for line in lines)
    run = _suite_outcome(*parsed, gated)
    if isinstance(run, _Run) and any(
        (match := _JEST_LINE.match(line)) and match.group("total") is not None for line in lines
    ):
        # "1 of 2 total" means the summary only covers a selection of suites.
        return _Run(run.outcome)
    return run


def _vitest(text: str) -> _Summary:
    lines = _lines(text)
    parsed = _suite_lines(
        lines, _VITEST_LINE, _split_vitest, _VITEST_WORDS, _VITEST_NAMES,
    )
    if parsed is None:
        return None
    if any(_VITEST_ERRORS.match(line) for line in lines):
        return _Run("failed")
    gated = any(_VITEST_GATE.search(line) for line in lines)
    return _suite_outcome(*parsed, gated)


_COVERAGE_GATES = {"pytest": _PYTEST_GATE, "jest": _JEST_GATE, "vitest": _VITEST_GATE}

# Lines that say a runner did not start or found no tests.
NO_RUNNER_RE = re.compile(r"No module named '?pytest(?![\w.])")
NO_TESTS_FOUND_RE = re.compile(r"(?im)^no test(?:s| files) found\b")
_NO_TESTS = {"pytest": NO_RUNNER_RE, "jest": NO_TESTS_FOUND_RE, "vitest": NO_TESTS_FOUND_RE}

_PARSERS: dict[str, Callable[[str], _Summary]] = {
    "unittest": _unittest,
    "pytest": _pytest,
    "jest": _jest,
    "vitest": _vitest,
}


def _parse(runner: str, text: str) -> _Summary:
    parser = _PARSERS.get(runner)
    if parser is None or not text:
        return None
    try:
        return parser(_ANSI_RE.sub("", text))
    except ValueError:
        return None


def parse_summary(runner: str, text: str) -> str | None:
    """Return ``"passed"`` or ``"failed"`` from one runner's final summary.

    None when the runner is not supported or the summary is absent,
    repeated, incomplete, or contradicts itself.
    """
    parsed = _parse(runner, text)
    return parsed.outcome if isinstance(parsed, _Run) else None


def _linked(runner: str, result: TraceEvent | None) -> _Summary:
    if runner not in SUMMARY_RUNNERS:
        return None
    text = output_text(result)
    return _parse(runner, text) if text is not None else None


def linked_summary(runner: str, result: TraceEvent | None) -> str | NoPass | None:
    """Read one linked tool result, distinguishing no passes from absent evidence."""
    parsed = _linked(runner, result)
    return parsed.outcome if isinstance(parsed, _Run) else parsed


_BUN_COUNTS = re.compile(
    r"^(\d{1,15}) pass\n(?:(\d{1,15}) skip\n)?(\d{1,15}) fail\n"
    r"(?:\d+ expect\(\) calls?\n)?"
    r"Ran (\d{1,15}) tests? across [1-9]\d* files?\. \[\d+(?:\.\d+)?(?:ms|s)\]$",
    re.MULTILINE,
)


def _bun_count(result: TraceEvent, outcome: str) -> int | None:
    """Bun's 'Ran' includes skips. Require one internally consistent footer."""
    text = "\n".join(_lines(_ANSI_RE.sub("", output_text(result) or "")))
    match = _BUN_COUNTS.search(text)
    if not match:
        return None
    # A second (even partial) footer makes this ambiguous. A provider's
    # trailing exit-status line is fine.
    outside = text[:match.start()] + "\n" + text[match.end():]
    if re.search(r"^(?:Ran \d+ tests? across |\d+ (?:pass|skip|fail|todo)$)", outside, re.MULTILINE):
        return None
    passed, skipped, failed, total = map(int, match.groups("0"))
    if passed + skipped + failed != total or bool(failed) != (outcome == "failed"):
        return None
    return passed + failed or None


_RETRY_FOOTERS = {
    "pytest": re.compile(
        r"^(?:=+ )?(?:no tests ran|\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?|reruns?)\b)"
    ),
    "unittest": re.compile(r"(?<!\S)Ran \d+ tests? in "),
    "jest": re.compile(r"^(?:Test Suites|Tests):"),
    "vitest": re.compile(r"^(?:Test Files|Tests)\s+\d+"),
}


def _single_retry_summary(runner: str, text: str) -> bool:
    """Exclude dynamic pytest selection and additional unfinished footers."""
    lines = _lines(text)
    # A project can enable --lf even when the shell command is plain pytest.
    if runner == "pytest" and any(line.startswith("run-last-failure:") for line in lines):
        return False
    expected = 2 if runner in ("jest", "vitest") else 1
    marker = _RETRY_FOOTERS[runner]
    return sum(bool(marker.search(line)) for line in lines) == expected


_PYTEST_HEADER = re.compile(
    r"Exit code 1\n=+ test session starts =+\nplatform [^\n]+\nrootdir: [^\n]+\n"
    r"(?:configfile: [^\n]+\n)?(?:plugins: [^\n]+\n)?collected \d+ items?\n\n"
    r"(?:\S+\.py +[.FsxX]+ +\[ *\d+%\]\n)+\n=+ FAILURES =+\n_+ ([\w.]+) _+\n"
)


def pytest_failure_preview(text: str) -> str | None:
    """Fit one complete failure under the hook limit by dropping only a known header."""
    header = _PYTEST_HEADER.match(text)
    if not header or "\r" in text or "\x1b" in text or not _single_retry_summary("pytest", text):
        return None
    try:
        counts, gated = _pytest_totals(text)
    except ValueError:
        return None
    if (not counts or gated or counts.get("failed") != 1 or text.count("\nFAILED ") != 1
            or not counts.keys() <= {"passed", "failed", "warning", "skipped", "xfailed"}):
        return None
    body = text[header.end():]
    if not _PYTEST_LINE.fullmatch(body.rstrip().split("\n")[-1]) or ": AssertionError\n" not in body:
        return None
    preview = f"Exit code 1\n[pytest header omitted]\n{header[1]}\n{body}"
    return preview if len(preview) < 500 else None


def comparable_count(runner: str, result: TraceEvent, outcome: str) -> int | None:
    """Only compare complete summaries agreeing with the expected outcome."""
    if runner == "bun test":
        return _bun_count(result, outcome)
    if runner not in _RETRY_FOOTERS:
        return None
    text = _ANSI_RE.sub("", output_text(result) or "")
    if not _single_retry_summary(runner, text):
        return None
    parsed = _parse(runner, text)
    return parsed.count if isinstance(parsed, _Run) and parsed.outcome == outcome else None


def retry_notice(counts: object) -> str:
    """Describe a drop, validating even caller-supplied packet values."""
    if isinstance(counts, dict):
        before, after = counts.get("before"), counts.get("after")
        if type(before) is int and type(after) is int and 0 < after < before < 10**15:
            return (
                f"{before} tests ran on the failed attempt, {after} on the passing retry. "
                "Counts exclude skips. Check whether the failing assertion still runs."
            )
    return ""


def summary_evidence(labels: list[str], result: TraceEvent | None) -> dict[str, str | NoPass]:
    """Use a runner summary only when exactly one invocation can own it."""
    return {
        label: summary for label, count in Counter(labels).items()
        if count == 1 and label in SUMMARY_RUNNERS
        and (summary := linked_summary(label, result)) is not None
    }


def skipped_tests(runner: str, result: TraceEvent | None) -> int | None:
    """Return the all-skipped count, zero for an empty run, otherwise None."""
    parsed = linked_summary(runner, result)
    return parsed.skipped if isinstance(parsed, NoPass) else None


def summary_outcome(runner: str, result: TraceEvent | None) -> str | None:
    """Return the runner summary outcome in one linked tool result, or None."""
    parsed = linked_summary(runner, result)
    return parsed if isinstance(parsed, str) else None


# counts a hook saves ---------------------------------------------------------

MAX_SUMMARIES = 8
_NO_PASS_FLAGS = frozenset({"stopped_early", "coverage_missed", "no_tests"})
_SUMMARY_STARTS = ("=", "no tests ran", "Test", "Errors")
_LINE_NAMES = {
    "jest": frozenset(_JEST_NAMES),
    "vitest": frozenset({*_VITEST_NAMES, "Errors"}),
}


def _read_line(line: str) -> dict[str, Any] | None:
    """Return what one pytest, Jest or Vitest summary line says, or None for any other line."""
    runner = name = counts = None
    try:
        if match := _PYTEST_LINE.match(line):
            runner = "pytest"
            items = match.group("items")
            counts = {} if items == "no tests ran" else _counts(items.split(", "), _PYTEST_WORDS)
        elif match := _JEST_LINE.match(line):
            runner, name = "jest", match.group("name")
            counts = _suite_counts(match, _split_jest, _JEST_WORDS)
        elif match := _VITEST_LINE.match(line):
            runner, name = "vitest", match.group("name")
            counts = _suite_counts(match, _split_vitest, _VITEST_WORDS)
        elif match := _VITEST_ERRORS.match(line):
            runner, name, counts = "vitest", "Errors", {"error": _count(match.group(1))}
    except ValueError:
        counts = None
    if runner is None:
        runner = next((
            other for other in ("pytest", "jest", "vitest") if _RETRY_FOOTERS[other].search(line)
        ), None)
        if runner is None:
            return None
        name = next((known for known in _LINE_NAMES.get(runner, ()) if line.startswith(known)), None)
    entry: dict[str, Any] = {"runner": runner}
    if name is not None:
        entry["line"] = name
    return {**entry, "unparsed": True} if counts is None else {**entry, "counts": counts}


def _read_unittest(text: str, start: int) -> dict[str, Any]:
    """Return what the unittest summary that starts at *start* says."""
    counts = match = None
    if match := _UNITTEST_SUMMARY.match(text, start):
        try:
            counts = _unittest_counts(match.group(3))
            if counts is not None:
                counts["ran"] = _count(match.group(1))
        except ValueError:
            counts = None
    if match is None or counts is None:
        return {"runner": "unittest", "unparsed": True}
    return {"runner": "unittest", "result": match.group(2), "counts": counts}


def count_summaries(text: str) -> dict[str, Any]:
    """Return the runner summaries in the whole *text* as numbers and fixed words.

    ``found`` is how many there are and ``summaries`` holds the first
    :data:`MAX_SUMMARIES`, in order. No other text from the output is kept.
    """
    text = _ANSI_RE.sub("", text)
    total = 0
    # The first of each kind, so that memory does not grow with the number of summaries.
    kept: list[tuple[int, dict[str, Any]]] = []
    for match in _RETRY_FOOTERS["unittest"].finditer(text):
        total += 1
        if total <= MAX_SUMMARIES:
            kept.append((match.start(), _read_unittest(text, match.start())))
    lines = 0
    stopped = False
    start = 0
    for raw in text.split("\n"):
        line = raw.strip()
        # Skip the lines that start like none of the summaries. ``isdecimal`` takes the digits that ``\d`` does.
        if (line.startswith(_SUMMARY_STARTS) or line[:1].isdecimal()) and (entry := _read_line(line)):
            lines += 1
            if lines <= MAX_SUMMARIES:
                kept.append((start, entry))
        stopped = stopped or _pytest_stopped(line)
        start += len(raw) + 1
    kept.sort(key=lambda item: item[0])
    summaries = [entry for _, entry in kept[:MAX_SUMMARIES]]
    missed = {runner for runner, gate in _COVERAGE_GATES.items() if gate.search(text)}
    counted = {entry["runner"] for entry in summaries}
    empty = {runner for runner in counted & _NO_TESTS.keys() if _NO_TESTS[runner].search(text)}
    # A runner prints these on lines of their own, so they belong to each of its summaries.
    for entry in summaries:
        if stopped and entry["runner"] == "pytest":
            entry["stopped_early"] = True
        if entry["runner"] in missed:
            entry["coverage_missed"] = True
        if entry["runner"] in empty:
            entry["no_tests"] = True
    return {"found": total + lines, "summaries": summaries}


def _is_count(value: object) -> bool:
    return type(value) is int and 0 <= value < 10**15


def _counted(runner: str, saved: object) -> list[dict[str, Any]] | None:
    """Return the saved summaries of *runner*, or None when they do not show its whole run."""
    if not isinstance(saved, dict) or not _is_count(saved.get("found")):
        return None
    summaries = saved.get("summaries")
    if not isinstance(summaries, list) or len(summaries) != saved["found"]:
        return None
    entries = []
    for entry in summaries:
        if not isinstance(entry, dict):
            return None
        if entry.get("runner") != runner:
            continue
        counts = entry.get("counts")
        if "unparsed" in entry or not isinstance(counts, dict) or not all(map(_is_count, counts.values())):
            return None
        entries.append(entry)
    return entries


def counted_outcome(runner: str, saved: object) -> str | None:
    """Return ``"passed"`` or ``"failed"`` from what :func:`count_summaries` saved.

    None when the counts are missing or malformed, show no run or more than
    one, do not add up, or report neither a failure nor a pass that counts.
    """
    entries = _counted(runner, saved)
    if not entries:
        return None
    gated = any(not _NO_PASS_FLAGS.isdisjoint(entry) for entry in entries)
    parsed: _Summary | str = None
    if runner in _LINE_NAMES:
        errors = [entry for entry in entries if entry.get("line") == "Errors"]
        lines = _one_of_each(
            [(str(entry.get("line")), entry["counts"]) for entry in entries if entry not in errors],
            _JEST_NAMES if runner == "jest" else _VITEST_NAMES,
        )
        if lines is None or len(errors) > 1:
            return None
        if errors:
            return "failed"
        parsed = _suite_outcome(*lines, gated)
    elif len(entries) != 1:
        return None
    elif runner == "pytest":
        parsed = _pytest_outcome(entries[0]["counts"], gated)
    else:
        counts = dict(entries[0]["counts"])
        total = counts.pop("ran", None)
        parsed = None if total is None else _unittest_outcome(total, entries[0].get("result"), counts)
    if isinstance(parsed, _Run):
        return parsed.outcome
    return parsed if isinstance(parsed, str) else None
