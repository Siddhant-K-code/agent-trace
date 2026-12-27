"""Warning-only hints from completed, line-numbered numeric and time edits.

Patterns are deliberately lexical, not a type checker. Code is never exported.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from .assertion_changes import _HUNK, recorded_update
from .event_data import MAX_ARGUMENT_CHARS, is_edit, is_redacted
from .fileutil import split_lf_lines
from .models import EventType, TraceEvent
from .session_paths import normalise_path

_ROUND = re.compile(
    r"\b(?:round\s*\(|quantize\s*\(|ROUND_HALF_\w+|(?:Math\.[Rr]ound|math\.Round)\s*\(|"
    r"toFixed\s*\(|RoundingMode\b|setScale\s*\(|ROUND\s*\()"
)
_CONVERT = re.compile(r"\b(?:Decimal|float|BigDecimal|double|parseFloat|Number|int|parseInt)\s*\(")
_SCALE = re.compile(r"(?:[*/]\s*10{1,12}\b|\b10{1,12}\s*\*)")
_TIME = re.compile(
    r"\b(?:datetime\.utcnow\s*\(|datetime\.now\s*\(\s*\)|ZoneInfo\b|pytz\b|TZ\s*=|"
    r"timedelta\s*\([^)]{0,200}?\b(?:hours|days)\s*=|"
    r"\.(?:setHours|setDate)\s*\(|(?:plus|minus)(?:Hours|Days)\s*\()"
)
# Literal dates without an explicit offset; don't guess the timezone of variables.
_DATE = re.compile(r"""\b(?:Date\.parse|new\s+Date)\s*\(\s*(['"])(\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?)?)\1""")
_JS_NUMBER = re.compile(r"""\b(?:parseFloat\s*\(|Number\s*\(\s*['"])""")
_TYPES = (
    (re.compile(r"\bDecimal\b"), re.compile(r"\bfloat\b")),
    (re.compile(r"\bBigDecimal\b"), re.compile(r"\bdouble\b")),
    (re.compile(r"\b(?:NUMERIC|DECIMAL)\b", re.I), re.compile(r"\b(?:FLOAT|REAL)\b", re.I)),
)
_SOURCE_SUFFIXES = frozenset({
    ".py", ".pyx", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".java", ".kt", ".kts", ".scala", ".sql", ".cs", ".go", ".rs", ".rb", ".php",
    ".sh", ".bash", ".yaml", ".yml", ".env",
})


def confirmed_diffs(
    events: Sequence[TraceEvent],
    results: Mapping[int, int],
    outcomes: Mapping[int, tuple[str, int | None, str]],
    cwd: str,
    unapplied: set[int] | frozenset[int],
) -> Iterator[tuple[int, str, str]]:
    """Yield only completed, attributable, non-redacted updates."""
    for index, event in enumerate(events):
        if index in unapplied or index not in results or not is_edit(event):
            continue
        result_index = results[index]
        if not 0 <= result_index < len(events):
            continue
        result = events[result_index]
        status, _, reason = outcomes.get(index, ("unknown", None, "no valid result recorded"))
        if (result.event_type != EventType.TOOL_RESULT or is_redacted(event)
                or is_redacted(result) or (status != "passed" and reason != "no exit status")):
            continue
        update = recorded_update(event, result, status == "passed")
        if update:
            path, diff = update
            yield result_index, normalise_path(path, cwd), diff


def _hunks(diff: str) -> list[tuple[list[str], list[tuple[int, str]]]] | None:
    """Parse complete hunks with old and new coordinates, rejecting malformed diffs."""
    hunks: list[tuple[list[str], list[tuple[int, str]]]] = []
    old_left = new_left = line = 0
    for row in split_lf_lines(diff):
        header = _HUNK.fullmatch(row)
        if header:
            if old_left or new_left:
                return None
            old_left = int(header[2] or 1)
            new_left = int(header[4] or 1)
            line = int(header[3])
            if (new_left and not line) or (old_left and not int(header[1])):
                return None
            hunks.append(([], []))
            continue
        if not hunks:
            if row.startswith(("--- ", "+++ ", "diff ", "index ")):
                continue
            return None
        if row == "\\ No newline at end of file":
            continue
        if not row or row[0] not in " +-":
            return None
        old, added = hunks[-1]
        if row.startswith("-"):
            old_left -= 1
            old.append(row[1:])
        elif row.startswith("+"):
            new_left -= 1
            added.append((line, row[1:]))
            line += 1
        else:
            old_left -= 1
            new_left -= 1
            line += 1
        if old_left < 0 or new_left < 0:
            return None
    return hunks if not old_left and not new_left else None


def _comment_line(text: str) -> bool:
    return text.lstrip().startswith(("#", "//", "--", "/*"))


def _rules(path: str, text: str, old: frozenset[re.Pattern[str]]) -> set[str]:
    rules: set[str] = set()
    if _comment_line(text):
        return rules
    if _ROUND.search(text):
        rules.add("rounding")
    pairs = _TYPES[-1:] if path.lower().endswith(".sql") else _TYPES[:2]
    for exact, approximate in pairs:
        if ((exact in old and approximate.search(text))
                or (approximate in old and exact.search(text))):
            rules.add("number-type")
    if _JS_NUMBER.search(text) and path.lower().endswith((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")):
        rules.add("number-type")
    if _TIME.search(text) or _DATE.search(text):
        rules.add("time-zone")
    return rules


def numeric_changes(path: str, diff: str, paths: tuple[str, ...] = ()) -> list[dict[str, str | int]]:
    """Return changed-line locations and fixed rule labels (never source text).

    Type switches are inferred from removed lines only in the same hunk.
    Adjacent lines with the same rule are coalesced. An empty path list means
    all supported file types, and matches use normalized, case-sensitive globs.
    """
    if (not path or len(diff) > MAX_ARGUMENT_CHARS or "[REDACTED" in diff
            or (PurePosixPath(path).suffix.lower() not in _SOURCE_SUFFIXES
                and PurePosixPath(path).name not in (".env", "Dockerfile"))
            or paths and not any(fnmatchcase(path, glob) for glob in paths)):
        return []
    hunks = _hunks(diff)
    if hunks is None:
        return []
    hits: dict[str, set[int]] = {}
    for removed, added in hunks:
        removed_text = "\n".join(removed)
        old = frozenset(pattern for pair in _TYPES for pattern in pair if pattern.search(removed_text))
        new = {line: code for line, code in added if not _comment_line(code)}
        for line, code in new.items():
            rules = _rules(path, code, old)
            if _SCALE.search(code) and _CONVERT.search("\n".join(
                new.get(n, "") for n in range(line - 1, line + 2)
            )):
                rules.add("scale")
            for rule in rules:
                hits.setdefault(rule, set()).add(line)
    facts: list[dict[str, str | int]] = []
    for rule, lines in sorted(hits.items()):
        for line in sorted(lines):
            if facts and facts[-1]["rule"] == rule and facts[-1]["end_line"] == line - 1:
                facts[-1]["end_line"] = line
            else:
                facts.append({"file": path, "start_line": line, "end_line": line, "rule": rule})
    return sorted(facts, key=lambda item: (item["start_line"], item["rule"]))
