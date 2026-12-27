"""Suppressions and test skips a recorded edit adds.

A passing run can pass because a test was marked skip or a line gained a
``# type: ignore``. This module reads only recorded edits (the path and
unified diff :func:`agent_trace.assertion_changes.recorded_update` already
accepts) and reports, for every net new marker on an added line, just the
file, line, kind and marker: never the code itself. Context lines are not
additions, and a marker on a removed line cancels one added with the same
label in the same diff, so a marker that was already there or moved is
never reported. Prose files (``.md``, ``.mdx``, ``.rst``, ``.txt``) are
skipped. Edits without a recorded diff and line numbers are ignored
rather than guessed at.

Language patterns live in the single :data:`MARKER_PATTERNS` table, so a
new marker is one entry. A suppression matches ``check`` runs and a skip
matches ``test`` runs in the Validation finding.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from .assertion_changes import _HUNK, recorded_update
from .coverage_report import is_test_path
from .event_data import MAX_ARGUMENT_CHARS, is_edit, is_redacted
from .fileutil import split_lf_lines
from .models import EventType, TraceEvent
from .session_paths import normalise_path

# (kind, marker, pattern). The marker is the fixed label reported in the
# facts; the pattern only decides whether an added line carries it. Add a
# language's suppression or skip here and Validation picks it up.
MARKER_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("suppression", "# noqa", re.compile(r"#\s*noqa\b")),
    ("suppression", "# type: ignore", re.compile(r"#\s*type\s*:\s*ignore\b")),
    ("suppression", "# pyright: ignore", re.compile(r"#\s*pyright\s*:\s*ignore\b")),
    ("suppression", "@ts-ignore", re.compile(r"@ts-ignore\b")),
    ("suppression", "@ts-expect-error", re.compile(r"@ts-expect-error\b")),
    ("suppression", "@ts-nocheck", re.compile(r"@ts-nocheck\b")),
    ("suppression", "eslint-disable", re.compile(r"eslint-disable\b")),
    ("suppression", "//nolint", re.compile(r"//\s*nolint\b")),
    ("suppression", "#[allow(...)]", re.compile(r"#!?\[\s*allow\s*\(")),
    ("suppression", "@SuppressWarnings", re.compile(r"@SuppressWarnings\b")),
    ("skip", "pytest.mark.skip", re.compile(r"pytest\.mark\.skip\b")),
    ("skip", "skipif", re.compile(r"\bskipif\b")),
    ("skip", "xfail", re.compile(r"\bxfail\b")),
    ("skip", "unittest.skip", re.compile(r"\bunittest\.skip(?:If|Unless)?\b")),
    ("skip", ".skip(", re.compile(r"\.skip\s*\(")),
    ("skip", ".only(", re.compile(r"\.only\s*\(")),
    ("skip", "xit(", re.compile(r"\bxit\s*\(")),
    ("skip", "@Disabled", re.compile(r"@Disabled\b")),
    ("skip", "t.Skip(", re.compile(r"\bt\.Skip(?:f|Now)?\s*\(")),
    ("skip", "self.skipTest(", re.compile(r"\bself\.skipTest\s*\(")),
)

# Generic skip spellings a specific marker on the same line already covers:
# ``pytest.mark.skip(`` also contains ``.skip(``.
_SPECIFIC_SKIPS = frozenset({"pytest.mark.skip", "skipif", "xfail", "unittest.skip"})
# Generic spellings limited to test-looking paths: non-test code also calls
# ``iter().skip(1)`` and ``Model.objects.only("id")``.
_TEST_ONLY_SKIPS = frozenset({".skip(", ".only("})
_PROSE_SUFFIXES = (".md", ".mdx", ".rst", ".txt")


def markers_in_line(text: str) -> list[tuple[str, str]]:
    """Return ``(kind, marker)`` for every pattern *text* (one line) carries."""
    found = [
        (kind, marker)
        for kind, marker, pattern in MARKER_PATTERNS
        if pattern.search(text)
    ]
    if any(marker in _SPECIFIC_SKIPS for _, marker in found):
        found = [item for item in found if item[1] != ".skip("]
    return found


def _markers_for(path: str, text: str) -> list[tuple[str, str]]:
    """Markers on *text* that count in *path*: generic skips need a test file."""
    found = markers_in_line(text)
    if is_test_path(path):
        return found
    return [item for item in found if item[1] not in _TEST_ONLY_SKIPS]


def added_markers(path: str, diff: str) -> list[dict[str, Any]]:
    """Return one fact per net new marker on an added (``+``) line of one unified diff.

    Each fact is ``{"file", "line", "kind", "marker"}`` with the new-side
    line number; no code text is copied. A marker on a removed (``-``) line
    cancels one added with the same marker in the same diff, so an edited
    or moved line that keeps its marker adds nothing. Context and malformed
    lines contribute nothing, prose files are skipped, and a diff that does
    not parse as complete hunks yields no facts rather than a guess.
    """
    if (
        not path or len(diff) > MAX_ARGUMENT_CHARS or "[REDACTED" in diff
        or path.lower().endswith(_PROSE_SUFFIXES)
    ):
        return []
    facts: list[dict[str, Any]] = []
    removed: Counter[str] = Counter()
    new_line: int | None = None
    new_left = old_left = 0
    for row in split_lf_lines(diff):
        header = _HUNK.fullmatch(row)
        if header:
            new_line = int(header[3])
            new_left = int(header[4] or 1)
            old_left = int(header[2] or 1)
            if not new_line and new_left:
                return []
            continue
        if new_line is None or new_left < 0 or old_left < 0:
            continue  # Before the first hunk: file headers name no marker.
        if row.startswith("\\"):
            continue  # "\ No newline at end of file" carries no line.
        if not row or row[0] not in " +-":
            return []
        if row[0] == "+":
            for kind, marker in _markers_for(path, row[1:]):
                facts.append({
                    "file": path, "line": new_line, "kind": kind, "marker": marker,
                })
            new_line += 1
            new_left -= 1
        elif row[0] == "-":
            removed.update(marker for _, marker in _markers_for(path, row[1:]))
            old_left -= 1
        else:
            new_line += 1
            new_left -= 1
            old_left -= 1
    kept: list[dict[str, Any]] = []
    for fact in facts:
        if removed[fact["marker"]]:
            removed[fact["marker"]] -= 1
        else:
            kept.append(fact)
    return kept


def suppression_evidence(
    events: Sequence[TraceEvent],
    results: Mapping[int, int],
    outcomes: Mapping[int, tuple[str, int | None, str]],
    cwd: str = "",
    *,
    unapplied: frozenset[int] | set[int] = frozenset(),
) -> list[tuple[int, dict[str, Any]]]:
    """Return ``(edit call index, fact)`` for markers recorded edits add.

    Only a confirmed edit counts: a linked tool result that passed (or
    recorded no exit status, as an Edit result usually does), never a
    redacted, declined or unapplied one. The diff and its line numbers
    come from :func:`recorded_update`, the same reader assertion changes
    use, so an edit recorded without coordinates adds no facts.
    """
    found: list[tuple[int, dict[str, Any]]] = []
    for index, event in enumerate(events):
        if index in unapplied or index not in results or not is_edit(event):
            continue
        result_index = results[index]
        if result_index >= len(events):
            continue
        result = events[result_index]
        status, _code, reason = outcomes.get(
            index, ("unknown", None, "no valid result recorded"),
        )
        if (
            result.event_type != EventType.TOOL_RESULT
            or is_redacted(event) or is_redacted(result)
            or (status != "passed" and reason != "no exit status")
        ):
            continue
        # The gate above already kept failed and unconfirmed results out;
        # an Edit result normally records no exit status at all, and the
        # apply_patch branch needs a passed outcome like session_outcome.
        update = recorded_update(event, result, status == "passed")
        if not update:
            continue
        path, diff = update
        found.extend(
            (index, fact)
            for fact in added_markers(normalise_path(path, cwd), diff)
        )
    return found
