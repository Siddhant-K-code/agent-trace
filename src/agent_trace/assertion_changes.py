"""Link a runner diagnostic to the old side of one recorded test edit.

No checkout access or code execution. The only public evidence is a fixed
description of the edit. A changed assertion can be a legitimate correction.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

from .event_data import MAX_ARGUMENT_CHARS, event_arguments, is_redacted
from .models import TraceEvent
from .runner_summary import _ANSI_RE, _pytest_totals, _single_retry_summary
from .session_paths import normalise_path

_NOTICES = {
    "removed": "An edit removed the failing assertion before this passing retry.",
    "relaxed": "An edit relaxed the failing assertion before this passing retry.",
}


def assertion_notice(change: object) -> str:
    """Never interpolate values from an imported evidence packet."""
    if isinstance(change, str) and change in _NOTICES:
        return _NOTICES[change] + " Check whether the original behavior still needs testing."
    return ""


def diff_rows(diff: str) -> list[str]:
    """Split a recorded diff or patch into rows, at line feeds only.

    ``str.splitlines`` also splits at a form feed, U+2028 and others, which can
    be part of a source line. That leaves a row without its ``+``, ``-`` or
    space, and the whole diff looks malformed.
    """
    return [row.removesuffix("\r") for row in diff.removesuffix("\n").split("\n")]


def codex_assertion_patch(call: TraceEvent) -> tuple[str, list[str]] | None:
    """Read one unnumbered Codex update. This alone cannot locate an assertion."""
    command = event_arguments(call).get("command")
    if (call.data.get("tool_name") != "apply_patch" or not isinstance(command, str)
            or len(command) > MAX_ARGUMENT_CHARS or is_redacted(call) or "[REDACTED" in command):
        return None
    lines = diff_rows(command)
    if (len(lines) < 5 or lines[0] != "*** Begin Patch" or not lines[1].startswith("*** Update File: ")
            or not re.fullmatch(r"@@(?: .*)?", lines[2]) or lines[-1] != "*** End Patch"):
        return None
    path = lines[1].removeprefix("*** Update File: ")
    if not path.endswith(".py") or any(row and not row.startswith((" ", "-", "+")) for row in lines[3:-1]):
        return None
    edits = [row for row in lines[3:-1] if row.startswith(("-", "+"))]
    if not edits or not edits[0].startswith("-") or not edits[0][1:].lstrip().startswith("assert "):
        return None
    if len(edits) > 1 and (len(edits) != 2 or not edits[1].startswith("+")
                           or lines.index(edits[1]) != lines.index(edits[0]) + 1):
        return None
    return path, edits


def recorded_update(
    call: TraceEvent, result: TraceEvent, success: bool, *, codex_line: int | None = None,
) -> tuple[str, str] | None:
    """Read a single line-numbered update. Bare old/new strings do not locate a line."""
    args = event_arguments(call)
    refused = ("dryRun", "dry_run", "replace_all", "replaceAll", "declined", "is_error", "error",
               "truncated", "output_truncated", "input_truncated", "content_omitted")
    if any(data.get(k) for data in (args, call.data, result.data) for k in refused):
        return None
    response = {}
    text = result.data.get("result", "")
    if not isinstance(text, str) or len(text) > MAX_ARGUMENT_CHARS or "[REDACTED" in text:
        return None
    if text.rstrip().endswith(("...", "... (truncated)")):
        return None
    if text.lstrip().startswith("{"):
        try:
            response = json.loads(text)
        except (ValueError, RecursionError):
            return None
        if not isinstance(response, dict) or any(response.get(k) for k in refused):
            return None
        if (response.get("success", True) is not True or response.get("ok", True) is not True
                or response.get("status", "success") not in ("completed", "success")
                or response.get("exit_code", 0) != 0):
            return None
    tool = call.data.get("tool_name")
    if type(codex_line) is int and 0 < codex_line < 10**9:
        patch = codex_assertion_patch(call)
        if not patch:
            return None
        path, edits = patch
        header = _CODEX_HEADER.match(text)
        if not header or header[1] != "0" or text[header.end():].rstrip() != (
            f"Success. Updated the following files:\nM {path}"
        ):
            return None
        # Only the original line number was retained from the completed
        # FileChange. Reuse the hook's own before/after text for the matcher.
        new = str(codex_line) if len(edits) == 2 else f"{codex_line - 1},0"
        return path, f"@@ -{codex_line} +{new} @@\n" + "\n".join(edits)
    if tool == "apply_patch" and success:
        changes = args.get("changes")
        if isinstance(changes, Mapping) and len(changes) == 1:
            path, item = next(iter(changes.items()))
            update = item.get("update") if isinstance(item, Mapping) and len(item) == 1 else None
            if not isinstance(update, Mapping) or update.get("move_path") or update.get("movePath"):
                return None
            diff = update.get("unified_diff")
        elif isinstance(changes, list) and len(changes) == 1 and isinstance(changes[0], Mapping):
            item = changes[0]
            kind = item.get("kind")
            if (not isinstance(kind, Mapping) or kind.get("type") != "update"
                    or kind.get("movePath") or kind.get("move_path")):
                return None
            path, diff = item.get("path"), item.get("diff")
        else:
            return None
        if isinstance(path, str) and isinstance(diff, str):
            return path, diff
    if tool == "Edit":
        # Claude reports a completed edit with a structuredPatch in its result.
        path = args.get("file_path")
        if not isinstance(path, str) or path != response.get("filePath"):
            return None
        for key, field in (("old_string", "oldString"), ("new_string", "newString")):
            if not isinstance(args.get(key), str) or args[key] != response.get(field):
                return None
        patches = response.get("structuredPatch")
        if not isinstance(patches, list) or len(patches) != 1 or not isinstance(patches[0], dict):
            return None
        patch = patches[0]
        lines = patch.get("lines")
        if not isinstance(lines, list) or not all(isinstance(s, str) and "\n" not in s for s in lines):
            return None
        coords = [patch.get(k) for k in ("oldStart", "oldLines", "newStart", "newLines")]
        if all(type(n) is int and 0 <= n < 10**9 for n in coords):
            return path, "@@ -{},{} +{},{} @@\n".format(*coords) + "\n".join(lines)
    return None


_HUNK = re.compile(r"@@ -([0-9]{1,9})(?:,([0-9]{1,9}))? \+([0-9]{1,9})(?:,([0-9]{1,9}))? @@(?: .*)?")
_BOUND = re.compile(r"assert\s+(len\(\w+\)|[A-Za-z_]\w*)\s*(==|<=|>=|<|>)\s*(-?[0-9]{1,15})")
_LENGTH = r"(0|[1-9][0-9]{0,14})"
_PAIR = re.compile(rf"assert\s+(len\([A-Za-z_]\w*\))\s+in\s*\(\s*{_LENGTH}\s*,\s*{_LENGTH}\s*\)")
_CONTAINS = re.compile(
    r'(assert|require)\.Contains\(t, ([A-Za-z_]\w*), ("[^"\\]+"|`[^`\\]+`)\)', re.ASCII,
)


def _relaxed(before: str, after: str, observed: str) -> bool:
    """Keep every old value and admit the observed failing integer."""
    old = _BOUND.fullmatch(before)
    value = re.fullmatch(r"assert (-?[0-9]{1,15}) (==|<=|>=|<|>) (-?[0-9]{1,15})", observed)
    if not old or not value or old.groups()[1:] != value.groups()[1:]:
        return False
    pair = _PAIR.fullmatch(after)
    if pair:
        return (old[2] == "==" and old[1] == pair[1] and old[3] != value[1]
                and {pair[2], pair[3]} == {old[3], value[1]})
    new = _BOUND.fullmatch(after)
    if not new or old[1] != new[1]:
        return False
    a, b, actual = int(old[3]), int(new[3]), int(value[1])
    if new[2] in (">", ">="):
        lower = b + (new[2] == ">")
        if old[2] == "==":
            return actual != a and lower <= min(a, actual)
        return old[2] in (">", ">=") and lower <= actual < a + (old[2] == ">")
    if new[2] in ("<", "<="):
        upper = b - (new[2] == "<")
        if old[2] == "==":
            return actual != a and upper >= max(a, actual)
        return old[2] in ("<", "<=") and upper >= actual > a - (old[2] == "<")
    return False


def _relaxed_contains(before: str, after: str, context: list[str], indent: str, output: str) -> bool:
    """A shorter literal is weaker for strings, but not for map keys or slice elements."""
    old, new = _CONTAINS.fullmatch(before), _CONTAINS.fullmatch(after)
    if not old or not new or old.groups()[:2] != new.groups()[:2]:
        return False
    target, replacement = old[3][1:-1], new[3][1:-1]
    if not target.isascii() or not target.isprintable() or replacement == target or replacement not in target:
        return False
    # Testify may print only the trace location. If the diagnostic is present,
    # reject a collection, a different needle or an incomplete error.
    for error in re.findall(r"^[ \t]*Error:[ \t]*(.*)$", output, re.M):
        if not error.startswith('"') or not error.rstrip().endswith(" does not contain " + json.dumps(target)):
            return False
    if any(re.search(r"\bstring\s*(?::=|=)|\b(?:var|func|type)\s+string\b", row) for row in context):
        return False
    # Require a visible conversion in this scope. Cross only unchanged blank
    # lines and simple Contains checks, never a possible rebinding or block.
    prefix = " " + indent
    for row in reversed(context):
        if not row.strip():
            continue
        if not row.startswith(prefix):
            return False
        statement = row[len(prefix):]
        if _CONTAINS.fullmatch(statement):
            continue
        declaration = re.fullmatch(r"([A-Za-z_]\w*) := string\([A-Za-z_]\w*\)", statement, re.ASCII)
        return declaration is not None and declaration[1] == old[2]
    return False


def _change(diff: str, line: int, assertion: str | None, observed: str = "") -> str | None:
    """Accept one complete unified hunk with an old-side location."""
    lines = diff_rows(diff)
    header = _HUNK.fullmatch(lines[0]) if lines else None
    if not header:
        return None
    start = int(header[1])
    old = new = deletes = 0
    deleted = ""
    added: list[int] = []
    position = 0
    for i, row in enumerate(lines[1:], 1):
        if not row or row[0] not in " +-":
            return None
        source = row[1:].strip()
        if row[0] == "-" and start + old == line:
            deleted = source
            position = i
        if row[0] == "+" and source and not source.startswith("#" if assertion else "//"):
            added.append(i)
        deletes += row[0] == "-"
        old += row[0] != "+"
        new += row[0] != "-"
    if not start or not deleted or old != int(header[2] or 1) or new != int(header[4] or 1):
        return None
    if assertion is not None:
        if deleted != assertion:
            return None
    elif not re.fullmatch(r"(?:assert|require)\.[A-Z]\w*\(t, .+\)", deleted):
        return None
    if not added:
        return "removed"
    if deletes != 1 or old != new or int(header[3]) != start or added != [position + 1]:
        return None
    left, right = lines[position][1:], lines[position + 1][1:]
    indent = left[:len(left) - len(left.lstrip())]
    if right != indent + right.lstrip():
        return None
    if assertion is not None:
        relaxed = _relaxed(deleted, right.strip(), observed)
    else:
        relaxed = _relaxed_contains(deleted, right.strip(), lines[1:position], indent, observed)
    return "relaxed" if relaxed else None


def _pytest_change(failed: str, passed: str, path: str, diff: str, cwd: str) -> str | None:
    failed, passed = _ANSI_RE.sub("", failed), _ANSI_RE.sub("", passed)
    if not all(_single_retry_summary("pytest", text) for text in (failed, passed)):
        return None
    before, gate1 = _pytest_totals(failed)
    after, gate2 = _pytest_totals(passed)
    if not before or not after or gate1 or gate2:
        return None
    if (before.keys() | after.keys()) - {"passed", "failed", "warning", "skipped", "xfailed"}:
        return None
    if before.get("failed") != 1 or after.get("failed") or after.get("passed") != before.get("passed", 0) + 1:
        return None
    if any(before.get(k) != after.get(k) for k in ("skipped", "xfailed")):
        return None
    # --tb=short shows the original source, then pytest's rewritten failure.
    # A class and parameter ID appear in the node ID, but not in the traceback function.
    nodes = re.findall(
        r"^FAILED (\S+\.py)::(?:\w+::)*(test\w*)(?:\[[^\]\n]*\])?[ \t]*(?:- .*)?$", failed, re.M,
    )
    frames = re.findall(
        r"^(\S+\.py):([0-9]{1,9}): in (test\w*)\n[ \t]+(assert [^\n]+)\nE[ \t]+(assert [^\n]+)",
        failed, re.M,
    )
    if len(nodes) != 1 or len(re.findall(r"^FAILED ", failed, re.M)) != 1 or re.search(r"^FAILED ", passed, re.M):
        return None
    if not frames:
        # Default long traceback. Require one marked assertion and one
        # AssertionError location in the same frame, in that order.
        marked = re.findall(r"^>[ \t]+(assert [^\n]+)\nE[ \t]+(assert [^\n]+)", failed, re.M)
        locations = re.findall(r"^(\S+\.py):([0-9]{1,9}): AssertionError$", failed, re.M)
        if len(marked) == len(locations) == 1 and re.search(
            r"^>[ \t]+assert [^\n]+\n(?:E[ \t][^\n]*\n)+\n\S+\.py:[0-9]{1,9}: AssertionError$", failed, re.M,
        ):
            frames = [(*locations[0], nodes[0][1], *marked[0])]
    if len(frames) != 1:
        return None
    file, line, name, source, observed = frames[0]
    if nodes[0][1] != name or any(normalise_path(p, cwd) != path for p in (file, nodes[0][0])):
        return None
    return _change(diff, int(line), source.strip(), observed.strip())


_WALL_TIME = r"Wall time: [0-9]+(?:\.[0-9]+)? ?(?:seconds?|s)\n"
_CODEX_HEADER = re.compile(
    rf"(?:Chunk ID: [0-9a-f]+\n{_WALL_TIME})?"
    rf"(?:Exit code: |Process exited with code )([01])\n(?:{_WALL_TIME})?"
    r"(?:Original token count: [0-9]+\n)?Output:\n"
)


def _go_run(text: str, verdict: str) -> tuple[str, dict[str, str], list[tuple[str, str, int]], str] | None:
    """One go test -json package, with a terminal verdict for each named run."""
    # Imported Codex function calls may retain the execution header. Never skip
    # arbitrary non-JSON lines or accept a header contradicting the package.
    header = _CODEX_HEADER.match(text)
    if header:
        if (header[1] == "0") != (verdict == "pass"):
            return None
        text = text[header.end():]
    package = ""
    started: set[str] = set()
    results: dict[str, str] = {}
    traces = []
    diagnostic: list[str] = []
    complete = False
    for line in text.splitlines():
        event = json.loads(line)
        if complete or not isinstance(event, dict):
            return None
        action, name = event.get("Action"), event.get("Test", "")
        if not isinstance(name, str) or not isinstance(action, str):
            return None
        if action == "start":
            if name or package or not isinstance(event.get("Package"), str):
                return None
            package = event["Package"]
        if not package or package != event.get("Package"):
            return None
        if action == "run":
            if not name or name in started:
                return None
            started.add(name)
        elif action == "output":
            output = event.get("Output")
            if not isinstance(output, str) or (not name and "(cached)" in output):
                return None
            match = re.fullmatch(r"Error Trace:[ \t]+(\S.*_test\.go):([0-9]{1,9})", output.strip())
            if match and (name not in started or name in results):
                return None
            if match:
                traces.append((name, match[1], int(match[2])))
            elif traces and name == traces[-1][0]:
                # go test -json can split a single Testify message over many events.
                diagnostic.append(output)
        elif action in ("pass", "fail", "skip"):
            if not name:
                if action != verdict:
                    return None
                complete = True
            elif name in results or name not in started:
                return None
            else:
                results[name] = action
        elif action not in ("start", "pause", "cont", "bench"):
            return None
    if complete and started == results.keys():
        return package, results, traces, "".join(diagnostic)
    return None


def _go_change(failed: str, passed: str, path: str, diff: str, cwd: str) -> str | None:
    red, green = _go_run(failed, "fail"), _go_run(passed, "pass")
    if not red or not green or red[0] != green[0] or len(red[2]) != 1 or green[2]:
        return None
    name, file, line = red[2][0]
    if not name.startswith("Test") or "/" in name or normalise_path(file, cwd) != path:
        return None
    if red[1].get(name) != "fail" or "fail" in green[1].values() or green[1] != {**red[1], name: "pass"}:
        return None
    return _change(diff, line, None, red[3])


def check_assertion_change(
    runner: str, failed: str, passed: str, path: str, diff: str, cwd: str,
) -> str | None:
    """Compare native runner outputs and one file's unified hunk, starting at @@.

    The caller establishes the run pair, exit statuses and edit provenance.
    None is insufficient evidence, never a conclusion that a check survived.
    """
    if not path or len(diff) > MAX_ARGUMENT_CHARS or max(len(failed), len(passed)) > 8_000_000:
        return None
    if any("[REDACTED" in s or s.rstrip().endswith(("...", "... (truncated)")) for s in (failed, passed, diff)):
        return None
    path = normalise_path(path, cwd)
    try:
        if runner == "pytest":
            return _pytest_change(failed, passed, path, diff, cwd)
        if runner == "go test":
            return _go_change(failed, passed, path, diff, cwd)
    except (ValueError, RecursionError):
        return None
    return None
