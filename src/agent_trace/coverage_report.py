"""Compare a test coverage report with the pull request's changed source files.

Tests can pass while the code a pull request changes never runs. With
``review --coverage FILE``, :func:`read_coverage` reads the coverage report
the test run wrote, and :func:`compare_coverage` lists the changed source
files the report shows with zero executed lines. :func:`apply_coverage` adds
the result to the validation finding: a ``present`` validation with a
zero-coverage file becomes ``partial``.

A missing, unreadable or stale report, a file the report does not name, and
a file more than one report entry could name are all ``unknown``, which
never changes the status. Formats are read with the standard library only:
coverage.py JSON, Istanbul ``coverage-final.json``, LCOV, Cobertura XML and
Go cover profiles.

Paths come from the report and from git. Render them through
:func:`agent_trace.inert.inert`.
"""

from __future__ import annotations

import io
import json
import os
import posixpath
import re
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .inert import inert

# A report larger than this is not read.
MAX_BYTES = 64 * 1024 * 1024
# Facts list at most this many paths of each kind.
MAX_LISTED = 50

FORMATS = ("coverage.py", "istanbul", "lcov", "cobertura", "go")
# How the comparison went. Only ``compared`` lists zero-coverage files.
STATES = ("compared", "stale", "missing", "unreadable", "changed_files_unknown")
UNKNOWN_REASONS = ("not_in_report", "ambiguous", "stale", "missing", "unreadable")

_REASON_TEXT = {
    "not_in_report": "not in report",
    "ambiguous": "more than one report entry",
}

# Extensions of files a coverage tool measures. Type stubs and declaration
# files hold no statements.
_CODE_SUFFIXES = frozenset({
    "py", "pyx", "js", "jsx", "mjs", "cjs", "ts", "tsx", "mts", "cts", "vue", "svelte",
    "go", "rs", "java", "kt", "kts", "scala", "groovy", "clj", "rb", "php",
    "c", "h", "cc", "cpp", "cxx", "hh", "hpp", "hxx", "cs", "fs", "swift", "m", "mm",
    "ex", "exs", "erl", "dart", "lua", "pl", "pm", "r", "jl", "hs", "ml", "zig",
})
_TEST_DIRS = frozenset({"test", "tests", "__tests__", "spec", "specs", "testdata"})
_TEST_NAME_RE = re.compile(
    r"(?:^test_.*\.py$|^conftest\.py$|_test\.(?:py|go|exs?|dart|rb)$|_spec\.rb$"
    r"|\.(?:test|spec)\.[^.]+$|(?:Test|Tests|Spec)\.(?:java|kt|scala|groovy|cs|swift)$)"
)
_GO_LINE_RE = re.compile(r"^(.+):(\d+)\.(\d+),(\d+)\.(\d+) (\d+) (\d+)$")
_WINDOWS_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:/")


class CoverageFormatError(ValueError):
    """The report text is not a coverage report this module reads."""


@dataclass(frozen=True)
class FileCoverage:
    """The lines (or Go statements) a report can measure in a file, and how many ran."""

    measurable: int
    executed: int


@dataclass(frozen=True)
class CoverageReport:
    """A coverage report as read: ``read``, ``missing`` or ``unreadable``.

    *name* is the report's file name only, so no directory is printed.
    *mtime* is when the report was last written, for the stale check.
    """

    name: str
    state: str
    reason: str = ""
    format: str | None = None
    mtime: float | None = None
    files: Mapping[str, FileCoverage] = field(default_factory=dict, repr=False)


def read_coverage(path: str) -> CoverageReport:
    """Read the coverage report at *path*. Never raises."""
    name = Path(path).name or path
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return CoverageReport(name, "missing", "file not found")
    except (OSError, ValueError) as exc:
        return CoverageReport(name, "unreadable", _os_reason(exc))
    if not os.path.isfile(path):
        return CoverageReport(name, "unreadable", "not a regular file")
    if stat.st_size > MAX_BYTES:
        return CoverageReport(name, "unreadable", f"larger than {MAX_BYTES // (1024 * 1024)} MiB")
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return CoverageReport(name, "missing", "file not found")
    except (OSError, ValueError) as exc:
        return CoverageReport(name, "unreadable", _os_reason(exc))
    if len(raw) > MAX_BYTES:
        return CoverageReport(name, "unreadable", f"larger than {MAX_BYTES // (1024 * 1024)} MiB")
    try:
        kind, files = parse_coverage(raw)
    except CoverageFormatError as exc:
        return CoverageReport(name, "unreadable", str(exc))
    return CoverageReport(name, "read", "", kind, stat.st_mtime, files)


def _os_reason(exc: BaseException) -> str:
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror.lower()
    return type(exc).__name__


def parse_coverage(raw: bytes) -> tuple[str, dict[str, FileCoverage]]:
    """Return the report's format and its files. Raise CoverageFormatError."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CoverageFormatError("not UTF-8 text") from None
    head = text.lstrip()
    if head.startswith("{"):
        return _parse_json(text)
    if head.startswith("<"):
        return "cobertura", _parse_cobertura(raw)
    first = head.split("\n", 1)[0].strip()
    if first.startswith("mode:"):
        return "go", _parse_go(text)
    if re.search(r"(?m)^SF:", text) and re.search(r"(?m)^end_of_record\s*$", text):
        return "lcov", _parse_lcov(text)
    raise CoverageFormatError(
        "not a coverage.py JSON, Istanbul JSON, LCOV, Cobertura XML or Go cover profile report"
    )


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _line_numbers(value: Any) -> set[int] | None:
    if not isinstance(value, list):
        return None
    lines = set()
    for item in value:
        number = _count(item)
        if number is None:
            return None
        lines.add(number)
    return lines


def _parse_json(text: str) -> tuple[str, dict[str, FileCoverage]]:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise CoverageFormatError("not valid JSON") from None
    if not isinstance(data, dict):
        raise CoverageFormatError("not a coverage.py or Istanbul JSON report")
    if isinstance(data.get("files"), dict) and ("meta" in data or "totals" in data):
        return "coverage.py", _parse_coverage_py(data["files"])
    if data and all(
        isinstance(entry, dict) and isinstance(entry.get("s"), dict) for entry in data.values()
    ):
        return "istanbul", _parse_istanbul(data)
    raise CoverageFormatError("not a coverage.py or Istanbul JSON report")


def _parse_coverage_py(entries: dict[str, Any]) -> dict[str, FileCoverage]:
    files: dict[str, FileCoverage] = {}
    for path, entry in entries.items():
        if not isinstance(entry, dict):
            raise CoverageFormatError("a coverage.py file entry is not an object")
        executed = _line_numbers(entry.get("executed_lines"))
        missing = _line_numbers(entry.get("missing_lines"))
        if executed is not None and missing is not None:
            measured = FileCoverage(len(executed | missing), len(executed))
        else:
            summary = entry.get("summary")
            statements = _count(summary.get("num_statements")) if isinstance(summary, dict) else None
            covered = _count(summary.get("covered_lines")) if isinstance(summary, dict) else None
            if statements is None or covered is None:
                raise CoverageFormatError("a coverage.py file entry has no line counts")
            measured = FileCoverage(statements, min(covered, statements))
        _merge(files, path, measured)
    return files


def _parse_istanbul(data: dict[str, Any]) -> dict[str, FileCoverage]:
    files: dict[str, FileCoverage] = {}
    for key, entry in data.items():
        path = entry.get("path") if isinstance(entry.get("path"), str) else key
        counts = [_count(value) for value in entry["s"].values()]
        if any(value is None for value in counts):
            raise CoverageFormatError("an Istanbul statement count is not a whole number")
        _merge(files, path, FileCoverage(len(counts), sum(1 for value in counts if value)))
    return files


def _merge(files: dict[str, FileCoverage], path: Any, measured: FileCoverage) -> None:
    if not isinstance(path, str) or not path.strip():
        raise CoverageFormatError("a file entry has no path")
    key = _clean(path)
    old = files.get(key)
    if old is not None:
        # The same file twice: keep the entry that saw more run.
        measured = max(old, measured, key=lambda item: (item.executed, item.measurable))
    files[key] = measured


def _parse_lcov(text: str) -> dict[str, FileCoverage]:
    hits: dict[str, dict[int, int]] = {}
    totals: dict[str, tuple[int, int]] = {}
    current: str | None = None
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if line.startswith("SF:"):
            current = _clean(line[3:])
            if not current:
                raise CoverageFormatError(f"empty SF record at line {number}")
            hits.setdefault(current, {})
        elif line == "end_of_record":
            current = None
        elif current is None:
            continue
        elif line.startswith("DA:"):
            parts = line[3:].split(",")
            line_no = _int_text(parts[0]) if len(parts) >= 2 else None
            count = _int_text(parts[1]) if len(parts) >= 2 else None
            if line_no is None or count is None:
                raise CoverageFormatError(f"malformed DA record at line {number}")
            seen = hits[current]
            seen[line_no] = max(seen.get(line_no, 0), count)
        elif line.startswith(("LF:", "LH:")):
            value = _int_text(line[3:])
            if value is None:
                raise CoverageFormatError(f"malformed {line[:2]} record at line {number}")
            found, hit = totals.get(current, (0, 0))
            totals[current] = (max(found, value), hit) if line[1] == "F" else (found, max(hit, value))
    if not hits:
        raise CoverageFormatError("no SF records")
    files: dict[str, FileCoverage] = {}
    for path, seen in hits.items():
        if seen:
            files[path] = FileCoverage(len(seen), sum(1 for count in seen.values() if count))
        else:
            found, hit = totals.get(path, (0, 0))
            files[path] = FileCoverage(found, min(hit, found))
    return files


def _int_text(value: str) -> int | None:
    value = value.strip()
    if not value.isdigit():
        return None
    return int(value)


def _parse_cobertura(raw: bytes) -> dict[str, FileCoverage]:
    if re.search(rb"<!ENTITY", raw, re.IGNORECASE):
        raise CoverageFormatError("XML entity declarations are not read")
    hits: dict[str, dict[int, int]] = {}
    root_seen = False
    try:
        for event, element in ElementTree.iterparse(io.BytesIO(raw), events=("start", "end")):
            tag = element.tag.rsplit("}", 1)[-1] if isinstance(element.tag, str) else ""
            if event == "start":
                if not root_seen:
                    root_seen = True
                    if tag != "coverage":
                        raise CoverageFormatError("not a Cobertura XML report")
                continue
            if tag != "class":
                continue
            filename = element.get("filename")
            if not filename or not filename.strip():
                raise CoverageFormatError("a Cobertura class has no filename")
            seen = hits.setdefault(_clean(filename), {})
            lines = next((child for child in element if _local(child.tag) == "lines"), None)
            for line in lines if lines is not None else ():
                if _local(line.tag) != "line":
                    continue
                line_no = _int_text(line.get("number") or "")
                count = _int_text(line.get("hits") or "")
                if line_no is None or count is None:
                    raise CoverageFormatError("a Cobertura line has no whole number and hits")
                seen[line_no] = max(seen.get(line_no, 0), count)
            element.clear()
    except ElementTree.ParseError:
        raise CoverageFormatError("not well-formed XML") from None
    if not root_seen:
        raise CoverageFormatError("not a Cobertura XML report")
    return {
        path: FileCoverage(len(seen), sum(1 for count in seen.values() if count))
        for path, seen in hits.items()
    }


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _parse_go(text: str) -> dict[str, FileCoverage]:
    # Profiles merged by concatenation repeat blocks: a block ran when any copy ran.
    blocks: dict[tuple[str, str], tuple[int, bool]] = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("mode:"):
            continue
        match = _GO_LINE_RE.match(line)
        if match is None:
            raise CoverageFormatError(f"malformed cover profile line {number}")
        path = _clean(match.group(1))
        span = ".".join(match.group(2, 3)) + "," + ".".join(match.group(4, 5))
        statements, count = int(match.group(6)), int(match.group(7))
        old = blocks.get((path, span))
        ran = count > 0 or (old is not None and old[1])
        blocks[(path, span)] = (max(statements, old[0] if old else 0), ran)
    if not blocks:
        raise CoverageFormatError("a cover profile with no blocks")
    measured: dict[str, list[int]] = {}
    for (path, _), (statements, ran) in blocks.items():
        totals = measured.setdefault(path, [0, 0])
        totals[0] += statements
        if ran:
            totals[1] += statements
    return {path: FileCoverage(total, ran) for path, (total, ran) in measured.items()}


def _clean(path: str) -> str:
    value = path.strip().replace("\\", "/")
    if value.startswith("file://"):
        value = value[len("file://"):]
    if _is_absolute(value):
        return value if _WINDOWS_ABSOLUTE_RE.match(value) else posixpath.normpath(value)
    value = posixpath.normpath(value)
    return "" if value == "." else value


def _is_absolute(path: str) -> bool:
    return path.startswith("/") or bool(_WINDOWS_ABSOLUTE_RE.match(path))


def is_code_path(path: str) -> bool:
    """True for a file a coverage tool measures, by extension, tests included."""
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    if name.endswith(".d.ts") or "." not in name.strip("."):
        return False
    return name.rsplit(".", 1)[-1].lower() in _CODE_SUFFIXES


def is_test_path(path: str) -> bool:
    """True for a test file, by its name or a test directory in its path."""
    parts = path.replace("\\", "/").split("/")
    if any(part in _TEST_DIRS for part in parts[:-1]):
        return True
    return bool(_TEST_NAME_RE.search(parts[-1]))


def is_source_path(path: str) -> bool:
    """True for a code file that is not a test: the files coverage is compared for."""
    return is_code_path(path) and not is_test_path(path)


class _Trie:
    """Report entries by their last path components, so ``a/b.py`` finds ``x/a/b.py``."""

    __slots__ = ("children", "keys")

    def __init__(self) -> None:
        self.children: dict[str, _Trie] = {}
        self.keys: list[str] = []

    def add(self, key: str) -> None:
        node = self
        for part in reversed(key.split("/")):
            node = node.children.setdefault(part, _Trie())
            node.keys.append(key)

    def ending_with(self, path: str) -> list[str]:
        node: _Trie | None = self
        for part in reversed(path.split("/")):
            node = node.children.get(part) if node is not None else None
            if node is None:
                return []
        return node.keys


def _match(
    changed: Sequence[str],
    files: Mapping[str, FileCoverage],
    relative: Callable[[str], str] | None,
) -> dict[str, tuple[str, FileCoverage | None]]:
    """Return each changed path's report entry, or ``not_in_report`` or ``ambiguous``.

    An absolute report path inside this checkout is made relative to its
    root and must equal the changed path. Any other report path matches a
    changed path when one ends with the other's whole components, as a Go
    import path ends with the file's repository path. Such a match counts
    only when it is the changed path's only candidate and no other changed
    path names that entry.
    """
    entries: dict[str, list[FileCoverage]] = {}
    for path, measured in files.items():
        key = path
        if _is_absolute(path) and relative is not None:
            key = relative(path) or path
        entries.setdefault(key, []).append(measured)
    trie = _Trie()
    for key in entries:
        trie.add(key)
    candidates: dict[str, set[str]] = {}
    for path in changed:
        if path in entries:
            candidates[path] = {path}
            continue
        found = {key for key in trie.ending_with(path) if key != path}
        parts = path.split("/")
        for index in range(1, len(parts)):
            suffix = "/".join(parts[index:])
            if suffix in entries:
                found.add(suffix)
        candidates[path] = found
    claims: dict[str, int] = {}
    for found in candidates.values():
        for key in found:
            claims[key] = claims.get(key, 0) + 1
    result: dict[str, tuple[str, FileCoverage | None]] = {}
    for path in changed:
        found = candidates[path]
        if not found:
            result[path] = ("not_in_report", None)
            continue
        key = next(iter(found))
        exact = key == path
        if len(found) == 1 and len(entries[key]) == 1 and (exact or claims[key] == 1):
            result[path] = ("matched", entries[key][0])
        else:
            result[path] = ("ambiguous", None)
    return result


def compare_coverage(
    report: CoverageReport,
    changed: Sequence[str] | None,
    *,
    changed_from: str | None,
    relative: Callable[[str], str] | None = None,
    newer: Iterable[str] = (),
) -> dict[str, Any]:
    """Return the ``coverage`` facts for the validation finding.

    *changed* are the repository paths the pull request or the linked
    sessions changed, or None when they are not known; *changed_from* says
    which (``pr`` or ``sessions``). *relative* maps an absolute report path
    to a path relative to this checkout's root, or "" when it is outside.
    *newer* are changed paths written after the report was, which make it
    stale.
    """
    sources = sorted({path for path in changed or () if is_source_path(path)})
    stale = sorted(set(newer))
    facts: dict[str, Any] = {
        "state": "compared",
        "reason": "",
        "report": report.name,
        "format": report.format,
        "changed_from": changed_from if changed is not None else None,
        "source_files": len(sources),
        "zero": [],
        "zero_count": 0,
        "covered": 0,
        "no_statements": 0,
        "unknown": [],
        "unknown_count": 0,
        "newer": stale[:MAX_LISTED],
        "newer_count": len(stale),
    }
    unknown: list[dict[str, str]] = []
    if report.state != "read":
        facts.update(state=report.state, reason=report.reason)
        unknown = [{"path": path, "reason": report.state} for path in sources]
    elif changed is None:
        facts.update(state="changed_files_unknown", reason="no pull request range or session writes")
    elif stale:
        facts.update(state="stale", reason="changed files written after the report")
        unknown = [{"path": path, "reason": "stale"} for path in sources]
    else:
        zero: list[str] = []
        for path, (outcome, measured) in _match(sources, report.files, relative).items():
            if measured is None:
                unknown.append({"path": path, "reason": outcome})
            elif measured.measurable == 0:
                facts["no_statements"] += 1
            elif measured.executed == 0:
                zero.append(path)
            else:
                facts["covered"] += 1
        facts.update(zero=zero[:MAX_LISTED], zero_count=len(zero))
    facts.update(unknown=unknown[:MAX_LISTED], unknown_count=len(unknown))
    return facts


def _files(count: int) -> str:
    return "file" if count == 1 else "files"


def coverage_sentence(facts: Mapping[str, Any]) -> str:
    """The sentence the coverage facts add to the validation detail."""
    state = facts.get("state")
    name = facts.get("report") or "the coverage report"
    total = int(facts.get("source_files") or 0)
    if state == "missing":
        return f"No coverage report was found at {name}, so coverage is unknown."
    if state == "unreadable":
        return f"The coverage report {name} could not be read ({facts.get('reason')}), so coverage is unknown."
    if state == "changed_files_unknown":
        return "The changed files are not known, so the coverage report was not compared."
    if state == "stale":
        newer = int(facts.get("newer_count") or len(facts.get("newer") or ()))
        return (
            f"The coverage report {name} is older than a change to {newer} changed "
            f"{_files(newer)}, so coverage is unknown."
        )
    if not total:
        return "No changed file is a source file, so the coverage report was not compared."
    zero = int(facts.get("zero_count") or 0)
    unknown = int(facts.get("unknown_count") or 0)
    known = total - unknown
    if zero:
        sentence = (
            f"The coverage report {name} shows zero executed lines in {zero} of {total} "
            f"changed source {_files(total)}."
        )
    elif known == total:
        sentence = f"The coverage report {name} shows no changed source file with zero executed lines."
    elif known:
        sentence = (
            f"The coverage report {name} shows no zero executed lines in the {known} of "
            f"{total} changed source files it names."
        )
    else:
        sentence = ""
    if unknown:
        tail = f"Coverage of {unknown} of {total} changed source {_files(total)} is unknown."
        sentence = f"{sentence} {tail}" if sentence else tail
    return sentence


def apply_coverage(finding: Any, facts: dict[str, Any]) -> Any:
    """Return the validation *finding* with the coverage comparison.

    A zero-coverage file makes a ``present`` validation ``partial``.
    Unknown coverage never changes the status.
    """
    merged = dict(finding.facts)
    merged["coverage"] = facts
    status = finding.status
    if facts.get("zero_count") and status == "present":
        status = "partial"
    source = finding.source
    if facts.get("state") in ("compared", "stale"):
        source += "; coverage report"
    detail = f"{finding.detail} {coverage_sentence(facts)}".strip()
    return replace(finding, status=status, source=source, detail=detail, facts=merged)


def _unknown_items(coverage: Mapping[str, Any]) -> list[tuple[str, str]]:
    items = []
    for item in coverage.get("unknown") or ():
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            reason = str(item.get("reason") or "")
            items.append((item["path"], _REASON_TEXT.get(reason, reason)))
    return items


def coverage_lines(facts: Mapping[str, Any], preview: int = 5) -> list[str]:
    """The text output lines for the coverage block in validation *facts*."""
    coverage = facts.get("coverage")
    if not isinstance(coverage, dict):
        return []
    state = coverage.get("state")
    if state != "compared":
        reason = coverage.get("reason")
        label = str(state).replace("_", " ")
        return [f"Coverage: {inert(label)}" + (f" ({inert(reason)})" if reason else "")]
    total = int(coverage.get("source_files") or 0)
    lines = [
        f"Coverage: {inert(coverage.get('format'))} report, {total} changed source "
        f"{_files(total)}: {coverage.get('zero_count', 0)} zero, {coverage.get('covered', 0)} "
        f"covered, {coverage.get('no_statements', 0)} no statements, "
        f"{coverage.get('unknown_count', 0)} unknown"
    ]
    zero = [path for path in coverage.get("zero") or () if isinstance(path, str)]
    if zero:
        count = int(coverage.get("zero_count") or len(zero))
        shown = zero[:preview]
        more = f" (+{count - len(shown)} more)" if count > len(shown) else ""
        lines.append(f"Zero executed lines: {', '.join(inert(path) for path in shown)}{more}")
    unknown = _unknown_items(coverage)
    if unknown:
        count = int(coverage.get("unknown_count") or len(unknown))
        shown = unknown[:preview]
        more = f" (+{count - len(shown)} more)" if count > len(shown) else ""
        named = ", ".join(f"{inert(path)} ({inert(reason)})" for path, reason in shown)
        lines.append(f"Coverage unknown: {named}{more}")
    return lines


def coverage_cell(facts: Mapping[str, Any], code: Callable[[str], str], preview: int = 5) -> str:
    """Text for the validation finding's Markdown table cell, or "".

    *code* renders one path for the cell, such as an escaped code span.
    """
    coverage = facts.get("coverage")
    if not isinstance(coverage, dict) or coverage.get("state") != "compared":
        return ""
    total = int(coverage.get("source_files") or 0)
    text = ""
    zero = [path for path in coverage.get("zero") or () if isinstance(path, str)]
    if zero:
        count = int(coverage.get("zero_count") or len(zero))
        more = f" +{count - preview} more" if count > preview else ""
        shown = ", ".join(code(path) for path in zero[:preview])
        text += f" Zero executed lines ({count} of {total}): {shown}{more}"
    unknown = _unknown_items(coverage)
    if unknown:
        count = int(coverage.get("unknown_count") or len(unknown))
        more = f" +{count - preview} more" if count > preview else ""
        shown = ", ".join(f"{code(path)} ({reason})" for path, reason in unknown[:preview])
        text += f" Coverage unknown ({count} of {total}): {shown}{more}"
    return text


__all__ = [
    "CoverageFormatError",
    "CoverageReport",
    "FORMATS",
    "FileCoverage",
    "MAX_BYTES",
    "STATES",
    "UNKNOWN_REASONS",
    "apply_coverage",
    "compare_coverage",
    "coverage_cell",
    "coverage_lines",
    "coverage_sentence",
    "is_code_path",
    "is_source_path",
    "is_test_path",
    "parse_coverage",
    "read_coverage",
]
