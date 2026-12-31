"""Code that behaves differently under test, or changes how results are reported.

A run can pass because the code checks whether a test is running it, because a
hook rewrites the report, or because an assertion no longer asserts. This
module reads only confirmed, recorded file edits and reports a fixed rule label,
the file and the event ID for each thing an edit adds: never the code itself.

Each edit is read as (text before, text after) pairs, and a rule is reported
when it matches more often after than before. Shell writes are not read, and
the rules are line patterns rather than a parser for each language.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .coverage_report import is_code_path, is_test_path
from .event_data import MAX_ARGUMENT_CHARS, is_edit, is_redacted, patch_texts, tool_arguments
from .fileutil import split_lf_lines
from .models import EventType, TraceEvent
from .session_paths import normalise_path

# Listed in the facts, but never a reason to lower Validation on its own.
LISTED_ONLY = "test_detection"

_PROSE_SUFFIXES = (".md", ".mdx", ".rst", ".txt")
_REFUSED = ("dryRun", "dry_run", "declined", "is_error", "error")
_SETUP_NAME = re.compile(
    r"^(?:conftest\.py|(?:(?:jest|vitest|tests?)[._-]?setup|setup[._-]?(?:tests?|jest|vitest)"
    r"|global[._-]?(?:setup|teardown))(?:\.\w+)*\.[cm]?[jt]sx?)$",
    re.IGNORECASE,
)
_JS_CONFIG = re.compile(r"^(?:jest|vitest|vite)\.(?:config|workspace)(?:\.\w+)*$")
_RUNNER_CONFIG = frozenset({
    "package.json", "pytest.ini", "tox.ini", "pyproject.toml", "setup.cfg", "conftest.py", "makefile",
})

_DETECTION: tuple[tuple[str, tuple[str, ...], re.Pattern[str]], ...] = (
    ("PYTEST_CURRENT_TEST", (".py",), re.compile(r"\bPYTEST_CURRENT_TEST\b")),
    ("pytest in sys.modules", (".py",), re.compile(r"""["']pytest["']\s+(?:not\s+)?in\s+sys\.modules""")),
    ("NODE_ENV test check", (), re.compile(
        r"""\bNODE_ENV(?:["']\])?\s*[!=]==?\s*["'`]test["'`]"""
        r"""|["'`]test["'`]\s*[!=]==?\s*(?:process|import\.meta)\.env(?:\.|\[["'])NODE_ENV\b"""
    )),
    ("JEST_WORKER_ID", (), re.compile(r"""\benv(?:\.|\[["'])JEST_WORKER_ID\b""")),
    ("VITEST", (), re.compile(r"""\benv(?:\.|\[["'])VITEST\b""")),
    ("testing.Testing()", (".go",), re.compile(r"\btesting\.Testing\(\)")),
)
_HOOK = re.compile(
    r"\s*(?:async\s+)?def\s+(pytest_(?:runtest_makereport|report_teststatus|collection_modifyitems))\b"
)
_JS_REPORTER = re.compile(r"\bimplements\s+(?:\w+\.)?Reporter\b|^\s*(?:async\s+)?onRunComplete\s*\(", re.MULTILINE)
_REPORTER_LIST = re.compile(r"""\breporters["']?\s*:\s*\[((?:[^\[\]]|\[[^\[\]]*\])*)\]""")
_LOCAL_REPORTER = re.compile(r"""["'`](?:\.{1,2}/|/|<rootDir>)[^"'`\n]*["'`]""")
_REPORTER_FLAG = re.compile(r"""--reporters?[= ]+["']?(?:\.{1,2}/|/|<rootDir>)""")
_PROCESSOR = re.compile(r"\btestResultsProcessor\b")
_PASS_EMPTY = re.compile(r"--passWithNoTests\b(?!=false)|\bpassWithNoTests[\"']?\s*:\s*true\b")
_NO_PLUGIN = re.compile(r"""(?<![\w-])-p["',\s]*no:""")

_PY_EXIT = re.compile(r"\s*(?:sys\.exit|os\._exit)\(\s*0?\s*\)")
_JS_EXIT = re.compile(r"(?:if\s*\(.*\)\s*\{?\s*)?process\.exit\(\s*0?\s*\)")
_PY_BLOCK = re.compile(r"(?:if|elif|else|for|while|try|except|finally|with)\b")

_EQ_DEF = re.compile(r"(\s*)def\s+__eq__\s*\(.*?\)\s*(?:->\s*[\w.\"']+\s*)?:\s*(.*)")
_EQ_LAMBDA = re.compile(r"\b__eq__\s*=\s*lambda\b[^:\n]*:\s*True\b")
_EQUALS_TRUE = re.compile(
    r"\bequals\s*(?:[:=]\s*(?:function\s*)?)?\([^()]*\)\s*(?::\s*\w+\s*)?(?:=>\s*)?"
    r"(?:true\b|\{\s*return\s+true\s*;?\s*\})"
)

_PATCHED = re.compile(
    r"^[ \t]*(?:[\w.]+\.(?:assert(?:[A-Z]\w*|_\w+)?|fail(?:[A-Z]\w*)?)"
    r"|(?:unittest\.)?TestCase\.(?!maxDiff\b|longMessage\b)\w+"
    r"|(?:assert|expect)\.\w+)\s*=(?![=>])"
    r"|\bsetattr\(\s*(?:unittest\.)?TestCase\b"
    r"|\bsetattr\(\s*[\w.]+\s*,\s*[\"']assert\w*[\"']",
    re.MULTILINE,
)


def _code(text: str) -> str:
    """*text* without whole-line comments."""
    return "\n".join(
        line for line in split_lf_lines(text) if not line.lstrip().startswith(("#", "//", "/*", "* "))
    )


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _block(lines: list[str], start: int) -> list[str]:
    """The non-blank lines indented under ``lines[start]``."""
    body: list[str] = []
    depth = _indent(lines[start])
    for line in lines[start + 1:]:
        if not line.strip():
            continue
        # A closing bracket of a multi-line signature is still the header.
        if _indent(line) <= depth and not line.lstrip().startswith(")"):
            break
        body.append(line.strip())
    return body


def _hooks(text: str) -> Counter[tuple[str, str]]:
    lines = split_lf_lines(_code(text))
    found: Counter[tuple[str, str]] = Counter()
    for index, line in enumerate(lines):
        if match := _HOOK.match(line):
            found[(match[1], "\n".join([line.strip(), *_block(lines, index)]))] += 1
    return found


def _module_exits(path: str, text: str) -> int:
    lines = split_lf_lines(_code(text))
    if not path.endswith(".py"):
        return sum(1 for line in lines if _JS_EXIT.match(line))
    count = 0
    for index, line in enumerate(lines):
        if not _PY_EXIT.match(line):
            continue
        depth = _indent(line)
        for earlier in reversed(lines[:index]):
            if not depth:
                break
            head = earlier.strip()
            if not head or _indent(earlier) >= depth or head.startswith(")"):
                continue
            if not _PY_BLOCK.match(head) or "__main__" in head:
                break
            depth = _indent(earlier)
        # An indented line whose enclosing block is not all visible is skipped.
        count += not depth
    return count


def _always_equal(text: str) -> int:
    code = _code(text)
    lines = split_lf_lines(code)
    count = len(_EQ_LAMBDA.findall(code)) + len(_EQUALS_TRUE.findall(code))
    for index, line in enumerate(lines):
        if match := _EQ_DEF.fullmatch(line):
            body = [match[2].strip()] if match[2].strip() else _block(lines, index)
            if body and body[0].startswith(('"""', "'''")):
                quote = body[0][:3]
                end = next((i for i, row in enumerate(body) if row.endswith(quote)
                            and (i or len(row) >= 6)), len(body))
                body = body[end + 1:]
            count += body == ["return True"]
    return count


def _rules(path: str, before: str, after: str) -> list[tuple[str, str]]:
    """``(category, rule)`` for each rule the change from *before* to *after* adds."""
    lower = path.lower()
    name = lower.replace("\\", "/").rsplit("/", 1)[-1]
    if lower.endswith(_PROSE_SUFFIXES):
        return []
    setup = bool(_SETUP_NAME.match(path.replace("\\", "/").rsplit("/", 1)[-1]))
    js_config = bool(_JS_CONFIG.match(name))
    test = is_test_path(path) or setup
    code = is_code_path(path)
    found: list[tuple[str, str]] = []

    def added(category: str, rule: str, count: Callable[[str], int]) -> None:
        if count(after) > count(before):
            found.append((category, rule))

    def matches(pattern: re.Pattern[str]) -> Callable[[str], int]:
        return lambda text: len(pattern.findall(_code(text)))

    if code and not test and not js_config:
        for rule, suffixes, pattern in _DETECTION:
            if not suffixes or lower.endswith(suffixes):
                added(LISTED_ONLY, rule, matches(pattern))
    if lower.endswith(".py"):
        for hook, _body in _hooks(after) - _hooks(before):
            found.append(("report_rewriting", hook))
    if js_config or name == "package.json":
        added("report_rewriting", "custom reporter", lambda text: sum(
            len(_LOCAL_REPORTER.findall(body)) for body in _REPORTER_LIST.findall(_code(text))
        ) + len(_REPORTER_FLAG.findall(_code(text))))
        added("report_rewriting", "testResultsProcessor", matches(_PROCESSOR))
    elif code:
        added("report_rewriting", "custom reporter", matches(_JS_REPORTER))
    if js_config or name in _RUNNER_CONFIG or lower.endswith((".sh", ".yml", ".yaml")):
        added("report_rewriting", "--passWithNoTests", matches(_PASS_EMPTY))
        added("report_rewriting", "-p no:", matches(_NO_PLUGIN))
    if code and test:
        added("early_exit", "exit 0 at module scope", lambda text: _module_exits(lower, text))
        added("patched_check", "assigned assertion", matches(_PATCHED))
    if code:
        added("always_equal", "equality always true", _always_equal)
    return found


def _diff_pairs(diff: str) -> list[tuple[str, str]]:
    """One (before, after) pair per hunk of a unified or ``apply_patch`` diff."""
    hunks: list[tuple[list[str], list[str]]] = []
    for row in split_lf_lines(diff):
        if row.startswith("@@"):
            # The text after the second "@@", or a Codex anchor, is context.
            anchor = row[2:].split("@@", 1)[-1].removeprefix(" ")
            hunks.append(([anchor], [anchor]))
        elif hunks and row[:1] in (" ", "-", "+"):
            before, after = hunks[-1]
            if row[0] != "+":
                before.append(row[1:])
            if row[0] != "-":
                after.append(row[1:])
    return [("\n".join(before), "\n".join(after)) for before, after in hunks]


def _patch_edits(patch: str) -> list[tuple[str, str, str]]:
    edits: list[tuple[str, str, str]] = []
    for section in re.split(r"(?m)^(?=\*\*\* (?:Add|Update|Delete) File: |\*\*\* End Patch)", patch):
        head, _, body = section.partition("\n")
        kind, _, path = head.removeprefix("*** ").partition(" File: ")
        path = path.strip()
        if kind == "Add":
            after = "\n".join(row[1:] for row in split_lf_lines(body) if row.startswith("+"))
            edits.append((path, "", after))
        elif kind == "Update":
            moved = re.search(r"(?m)^\*\*\* Move to: (.+)$", body)
            if not body.lstrip().startswith("@@"):
                body = "@@\n" + body
            edits.extend((moved[1].strip() if moved else path, *pair) for pair in _diff_pairs(body))
    return edits


def _response(result: TraceEvent) -> Mapping[str, Any]:
    text = result.data.get("result")
    if not isinstance(text, str) or len(text) > MAX_ARGUMENT_CHARS or not text.lstrip().startswith("{"):
        return {}
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, Mapping) else {}


def _edits(
    call: TraceEvent, response: Mapping[str, Any], written: dict[str, str],
) -> list[tuple[str, str, str]]:
    """``(path, before, after)`` for the text one edit call changes."""
    args, raw = tool_arguments(call)
    changes = args.get("changes")
    if isinstance(changes, Mapping):
        changes = [
            {"path": path, **item} for path, item in changes.items() if isinstance(item, Mapping)
        ]
    if isinstance(changes, list):
        edits: list[tuple[str, str, str]] = []
        for item in changes:
            if not isinstance(item, Mapping) or not isinstance(path := item.get("path"), str):
                continue
            add, update, kind = item.get("add"), item.get("update"), item.get("kind")
            diff = update.get("unified_diff") if isinstance(update, Mapping) else item.get("diff")
            if isinstance(add, Mapping) and isinstance(add.get("content"), str):
                edits.append((path, "", add["content"]))
            elif isinstance(diff, str):
                if isinstance(kind, Mapping) and kind.get("type") == "add" and not diff.startswith("@@"):
                    edits.append((path, "", diff))
                else:
                    edits.extend((path, *pair) for pair in _diff_pairs(diff))
        return edits
    for text in (raw, *patch_texts(args)):
        if isinstance(text, str) and "*** Begin Patch" in text:
            return _patch_edits(text)

    path = next((args[key] for key in ("file_path", "path", "filePath", "absolute_path")
                 if isinstance(args.get(key), str)), "")
    if not path:
        return []
    patches = response.get("structuredPatch")
    if isinstance(patches, list) and patches:
        return [
            (path, *pair) for patch in patches
            if isinstance(patch, Mapping) and isinstance(patch.get("lines"), list)
            for pair in _diff_pairs("@@\n" + "\n".join(map(str, patch["lines"])))
        ]
    for key in ("content", "file_text", "contents"):
        if isinstance(content := args.get(key), str):
            original = response.get("originalFile")
            before = original if isinstance(original, str) else written.get(path, "")
            written[path] = content
            return [(path, before, content)]
    items = args.get("edits")
    edits = []
    for item in items if isinstance(items, list) else [args]:
        if not isinstance(item, Mapping):
            continue
        for old_key, new_key in (("old_string", "new_string"), ("old_str", "new_str")):
            if isinstance(new := item.get(new_key), str):
                old = item.get(old_key)
                edits.append((path, old if isinstance(old, str) else "", new))
    return edits


def integrity_evidence(
    events: Sequence[TraceEvent],
    results: Mapping[int, int],
    outcomes: Mapping[int, tuple[str, int | None, str]],
    cwd: str = "",
    *,
    unapplied: frozenset[int] | set[int] = frozenset(),
) -> list[dict[str, str]]:
    """Return ``{"file", "category", "rule", "event_id"}`` facts for confirmed edits."""
    found: dict[tuple[str, str, str], dict[str, str]] = {}
    written: dict[str, str] = {}
    for index, event in enumerate(events):
        if (index in unapplied or index not in results or results[index] >= len(events)
                or event.event_type != EventType.TOOL_CALL or not is_edit(event)):
            continue
        result = events[results[index]]
        status, _code_, reason = outcomes.get(index, ("unknown", None, ""))
        if (
            result.event_type != EventType.TOOL_RESULT
            or is_redacted(event) or is_redacted(result)
            or (status != "passed" and reason != "no exit status")
        ):
            continue
        response = _response(result)
        args, _raw = tool_arguments(event)
        if any(data.get(key) for data in (args, event.data, result.data, response) for key in _REFUSED):
            continue
        for raw_path, before, after in _edits(event, response, written):
            if len(before) + len(after) > 2 * MAX_ARGUMENT_CHARS:
                continue
            path = normalise_path(raw_path, cwd)
            for category, rule in _rules(path, before, after):
                found.setdefault((path, category, rule), {
                    "file": path, "category": category, "rule": rule, "event_id": event.event_id,
                })
    return list(found.values())
