"""Compare a test coverage report with the pull request's changed source files.

Tests can pass while the code a pull request changes never runs. With
``review --coverage FILE``, :func:`read_coverage` reads the coverage report
the test run wrote, and :func:`compare_coverage` lists the changed source
files the report shows with zero executed lines. :func:`apply_coverage` adds
the result to the validation finding: a ``present`` validation with a
zero-coverage file becomes ``partial``.

A missing, unreadable or stale report, a file the report does not name, and
a file a report path could name when the report does not say which file
that path is, are all ``unknown``, which never changes the status. Formats
are read with the standard library only: coverage.py JSON, Istanbul
``coverage-final.json``, LCOV, Cobertura XML and Go cover profiles.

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
# A report path that more repository files than this end with casts no vote
# for where the report's paths are rooted.
_MAX_CANDIDATES = 50
# Longer digit runs are not counts any coverage tool writes.
_MAX_DIGITS = 18

FORMATS = ("coverage.py", "istanbul", "lcov", "cobertura", "go")
# How the comparison went. Only ``compared`` lists zero-coverage files.
STATES = ("compared", "stale", "missing", "unreadable", "changed_files_unknown")
UNKNOWN_REASONS = ("not_in_report", "ambiguous", "stale", "missing", "unreadable")

_REASON_TEXT = {
    "not_in_report": "not in report",
    "ambiguous": "report path could name more than one file",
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
    r"(?:^test_.*\.py$|^conftest\.py$|_test\.(?:py|go|exs?|dart|rb)$"
    r"|_spec\.(?:rb|js|jsx|ts|tsx)$"
    r"|\.(?:test|spec|cy)\.[^.]+$|(?:Test|Tests|Spec)\.(?:java|kt|scala|groovy|cs|swift)$)"
)
_GO_LINE_RE = re.compile(
    r"^(.+):([0-9]{1,18})\.([0-9]{1,18}),([0-9]{1,18})\.([0-9]{1,18}) ([0-9]{1,18}) ([0-9]{1,18})$"
)
_WINDOWS_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:/")


class CoverageFormatError(ValueError):
    """The report text is not a coverage report this module reads."""


@dataclass(frozen=True)
class FileCoverage:
    """The lines (or Go statements) a report can measure in a file, and how many ran.

    *alternatives* are set when the report does not say which of several
    paths the file is at: a Cobertura filename relative to one of several
    ``<source>`` roots.
    """

    measurable: int
    executed: int
    alternatives: tuple[str, ...] = ()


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
    except (ValueError, LookupError, RecursionError):
        return CoverageReport(name, "unreadable", "not a coverage report this module reads")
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
    if not (value.isascii() and value.isdigit()) or len(value) > _MAX_DIGITS:
        return None
    return int(value)


def _parse_cobertura(raw: bytes) -> dict[str, FileCoverage]:
    if re.search(rb"<!ENTITY", raw, re.IGNORECASE):
        raise CoverageFormatError("XML entity declarations are not read")
    hits: dict[str, dict[int, int]] = {}
    sources: list[str] = []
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
            if tag == "source":
                source = _clean(element.text or "")
                if source and source not in sources:
                    sources.append(source)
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
    except CoverageFormatError:
        raise
    except (ElementTree.ParseError, LookupError, ValueError):
        # LookupError and ValueError: an encoding Python cannot decode,
        # named in the XML declaration.
        raise CoverageFormatError("not well-formed XML") from None
    if not root_seen:
        raise CoverageFormatError("not a Cobertura XML report")
    files: dict[str, FileCoverage] = {}
    for path, seen in hits.items():
        measured = FileCoverage(len(seen), sum(1 for count in seen.values() if count))
        if _is_absolute(path) or not sources:
            files[path] = measured
        elif len(sources) == 1:
            # Filenames are relative to the <source> directory.
            files[_clean(posixpath.join(sources[0], path))] = measured
        else:
            files[path] = replace(measured, alternatives=tuple(
                _clean(posixpath.join(source, path)) for source in sources
            ))
    return files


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
    """Paths by their last components, so ``a/b.py`` finds ``x/a/b.py`` and the reverse."""

    __slots__ = ("children", "paths", "terminal")

    def __init__(self) -> None:
        self.children: dict[str, _Trie] = {}
        self.paths: list[str] = []
        self.terminal: str | None = None

    def add(self, path: str) -> None:
        node = self
        for part in reversed(path.split("/")):
            node = node.children.setdefault(part, _Trie())
            node.paths.append(path)
        node.terminal = path

    def ending_with(self, path: str) -> list[str]:
        """Paths that end with all of *path*'s components, *path* included."""
        node: _Trie | None = self
        for part in reversed(path.split("/")):
            node = node.children.get(part) if node is not None else None
            if node is None:
                return []
        return node.paths

    def suffixes_of(self, path: str) -> list[str]:
        """Paths that *path* ends with all the components of, *path* included."""
        found: list[str] = []
        node: _Trie | None = self
        for part in reversed(path.split("/")):
            node = node.children.get(part) if node is not None else None
            if node is None:
                break
            if node.terminal is not None:
                found.append(node.terminal)
        return found


# How report paths become repository paths: strip a prefix, or add one.
_Rooting = tuple[str, str]
_SAME: _Rooting = ("", "")


def _rootings(key: str, files: set[str], trie: _Trie) -> set[_Rooting]:
    """Every rooting that turns report path *key* into a repository file."""
    found: set[_Rooting] = set()
    if key in files:
        found.add(_SAME)
    for path in trie.suffixes_of(key):
        if path != key:
            found.add((key[: len(key) - len(path)], ""))
    if not _is_absolute(key):
        longer = trie.ending_with(key)
        if len(longer) <= _MAX_CANDIDATES:
            for path in longer:
                if path != key:
                    found.add(("", path[: len(path) - len(key)]))
    return found


def _rooting(
    entries: Iterable[Sequence[str]], files: set[str], trie: _Trie,
) -> _Rooting | None:
    """The rooting that explains most report entries and more than any other, or None.

    Each entry is the paths a report file could be at, usually one.

    A report's paths share one root: the directory the tests ran in, a
    ``<source>`` directory, or a Go module path. A rooting that explains
    only a few of them, such as one that turns a module's ``main.go`` into
    the repository's, is a coincidence, and a tie does not say which file a
    path names.
    """
    entries = [keys for keys in entries if keys]
    votes: dict[_Rooting, int] = {}
    for keys in entries:
        for rooting in set().union(set(), *(_rootings(key, files, trie) for key in keys)):
            votes[rooting] = votes.get(rooting, 0) + 1
    if not votes:
        return None
    most = max(votes.values())
    best = [rooting for rooting, count in votes.items() if count == most]
    if len(best) != 1 or most * 2 <= len(entries):
        return None
    return best[0]


def _fits(key: str, rooting: _Rooting) -> bool:
    strip, _prefix = rooting
    return key.startswith(strip) if strip else not _is_absolute(key)


def _rooted(key: str, rooting: _Rooting | None, files: set[str]) -> str:
    if rooting is None or not _fits(key, rooting):
        return ""
    strip, prefix = rooting
    path = prefix + key[len(strip):]
    return path if path in files else ""


def _match(
    changed: Sequence[str],
    report_files: Mapping[str, FileCoverage],
    relative: Callable[[str], str] | None,
    repo_files: Iterable[str] | None,
) -> dict[str, tuple[str, FileCoverage | None]]:
    """Return each changed path's coverage, or ``not_in_report`` or ``ambiguous``.

    An absolute report path inside this checkout is made relative to its
    root. Any other report path is rooted the one way that turns most
    report paths into files of this repository, *repo_files*: as it is,
    with a prefix stripped (another machine's checkout, a Go module path),
    or with a prefix added (a report written in a subdirectory). Without
    *repo_files*, only an equal path matches. A changed path that a report
    path could name, where the rooting does not say which file that report
    path is, is ``ambiguous``.
    """
    files = set(changed)
    if repo_files is not None:
        files.update(repo_files)
    trie = _Trie()
    for path in files:
        trie.add(path)

    known: dict[str, str] = {}

    def inside(path: str) -> str:
        # A path absolute only on another system, such as C:/ on POSIX,
        # is not in this checkout.
        if path not in known:
            known[path] = (
                (relative(path) or "")
                if relative is not None and _is_absolute(path) and os.path.isabs(path)
                else ""
            )
        return known[path]

    entries: dict[str, list[FileCoverage]] = {}
    pending: dict[str, FileCoverage] = {}
    groups: list[FileCoverage] = []
    for key, measured in report_files.items():
        if measured.alternatives:
            groups.append(measured)
        elif inside(key):
            entries.setdefault(inside(key), []).append(measured)
        else:
            pending[key] = measured
    if repo_files is None:
        rooting: _Rooting | None = _SAME
    else:
        rooting = _rooting(
            [*((key,) for key in pending),
             *(tuple(key for key in measured.alternatives if not inside(key))
               for measured in groups)],
            files, trie,
        )

    def unclear(key: str) -> bool:
        # The chosen rooting puts a report path it fits outside the repository.
        return repo_files is None or rooting is None or not _fits(key, rooting)

    unrooted: set[str] = set()
    for key, measured in pending.items():
        path = _rooted(key, rooting, files)
        if path:
            entries.setdefault(path, []).append(measured)
        elif unclear(key):
            unrooted.add(key)
    for measured in groups:
        paths = {inside(key) or _rooted(key, rooting, files) for key in measured.alternatives}
        paths.discard("")
        paths &= files
        if len(paths) == 1 and repo_files is not None:
            entries.setdefault(paths.pop(), []).append(measured)
        elif paths:
            unrooted.update(paths)
        else:
            unrooted.update(
                key for key in measured.alternatives if not inside(key) and unclear(key)
            )
    unknown = _Trie()
    for key in unrooted:
        unknown.add(key)
    result: dict[str, tuple[str, FileCoverage | None]] = {}
    for path in changed:
        found = entries.get(path)
        if found:
            # The same file more than once: it ran if any copy ran.
            result[path] = ("matched", max(found, key=lambda item: (item.executed, item.measurable)))
        elif unknown.ending_with(path) or unknown.suffixes_of(path):
            result[path] = ("ambiguous", None)
        else:
            result[path] = ("not_in_report", None)
    return result


def compare_coverage(
    report: CoverageReport,
    changed: Sequence[str] | None,
    *,
    changed_from: str | None,
    relative: Callable[[str], str] | None = None,
    newer: Iterable[str] = (),
    repo_files: Iterable[str] | None = None,
    per_file: dict[str, bool | None] | None = None,
) -> dict[str, Any]:
    """Return the ``coverage`` facts for the validation finding.

    *changed* are the repository paths the pull request or the linked
    sessions changed, or None when they are not known; *changed_from* says
    which (``pr`` or ``sessions``). *relative* maps an absolute report path
    to a path relative to this checkout's root, or "" when it is outside.
    *newer* are changed paths written after the report was, which make it
    stale. *repo_files* are this checkout's files, which report paths are
    rooted against; see :func:`_match`.
    """
    sources = sorted({path for path in changed or () if is_source_path(path)})
    if per_file is not None:
        # The optional caller-owned map is not part of the public JSON.
        per_file.clear()
        per_file.update(dict.fromkeys(sources))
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
        for path, (outcome, measured) in _match(sources, report.files, relative, repo_files).items():
            if measured is None:
                unknown.append({"path": path, "reason": outcome})
            elif measured.measurable == 0:
                facts["no_statements"] += 1
            elif measured.executed == 0:
                zero.append(path)
                if per_file is not None:
                    per_file[path] = False
            else:
                facts["covered"] += 1
                if per_file is not None:
                    per_file[path] = True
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
