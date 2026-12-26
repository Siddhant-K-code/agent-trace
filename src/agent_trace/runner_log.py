"""Recover one runner's outcome from a later read of its log in one session.

Only recorded events are consulted. Paths, commands and text never leave the
index, and the exit status of a viewer is never attributed to a runner.
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace

from .event_data import (
    event_id_of, event_paths, is_redacted, parent_id_of, parse_mapping, str_field, tool_arguments,
)
from .models import EventType, TraceEvent
from .read_context import FILE_READ_TOOLS
from .runner_summary import SUMMARY_RUNNERS, has_summary_marker, summary_outcome
from .session_paths import SHELL_TOOLS, absolute_cwd, command_text, resolve_path
from .shell_split import is_operator, split_tokens, strip_comments

# Require the operator in the original command as well as the tokenized
# command. shlex strips quotes, so pytest -k '>' file can look like a redirect.
_FILE = r"""(?:[^\s"';&|<>()\\]+|"[^"\\]+"|'[^']+')"""
_LOG_END = re.compile(
    rf"""(?:(?<![>\\\d])[12]?>\s*({_FILE})(?:\s+2>&1)?|\|&?\s*tee\s+(?:--\s+)?({_FILE}))\s*&?\s*$"""
)


def _file_operand(path: str) -> bool:
    return (
        isinstance(path, str) and path == path.strip() and "\x00" not in path
        and posixpath.basename(path.replace("\\", "/")) not in ("", ".", "..")
    )


def logged_segment(
    command: str, segments: Sequence[Sequence[str]], operators: tuple[str, ...],
) -> Sequence[str]:
    """Return the command feeding a direct redirect or tee, optionally after cd."""
    # Check before write_targets collapses a directory spelling into a file.
    match = _LOG_END.search(strip_comments(command))
    if not match or not _file_operand((match[1] or match[2]).strip("'\"")):
        return ()
    if operators[:1] == ("&&",) and command.lstrip().startswith("cd "):
        operators = operators[1:]
        segments = segments[1:]
    if operators[-1:] == ("&",):
        operators = operators[:-1]
    if segments and operators in ((">",), ("&>",), (">", ">&"), ("|",), ("|&",), (">&", "|")):
        return segments[0]
    return ()


def _literal(word: str) -> bool:
    return bool(word) and not re.search(r"[$`*?\[\]{}]|^[~-]", word)


def _viewer(command: str) -> str | None:
    """One literal file operand, with a small set of unambiguous options."""
    words, parsed = split_tokens(command)
    directory = ""
    if len(words) >= 3 and words[0] == "cd" and _literal(words[1]) and words[2] == "&&":
        directory = words[1]
        words = words[3:]
    if not parsed or len(words) < 2 or any(is_operator(word) for word in words):
        return None
    name = words[0].rsplit("/", 1)[-1]
    if words[0] not in (name, "/bin/" + name, "/usr/bin/" + name):
        return None
    args = words[1:-1]
    path = words[-1]
    if not _literal(path):
        return None
    if name == "grep":
        # The pattern is an argument, never a path. Do not accept -f, extra
        # operands, recursive searches or output supplied by another command.
        if args and args[-1] == "--" and args.count("--") == 1:
            args.pop()
        if not args or args[-1].startswith("-") or "`" in args[-1] or "$(" in args[-1]:
            return None
        options = args[:-1]
        if options and options[-1] == "--":
            options.pop()
        while options:
            flag = options.pop()
            if flag.isdecimal() and options and options[-1] in ("-A", "-B", "-C"):
                options.pop()
            elif not re.fullmatch(r"-[EFiwxa]+|-[ABC]\d+", flag):
                return None
    elif name == "tail":
        if args and args[-1] == "--":
            args.pop()
        if args and not re.fullmatch(r"-(?:n ?)?\d+", " ".join(args)):
            return None
    elif name != "cat" or args not in ([], ["--"]):
        return None
    return posixpath.join(directory, path)


def _shell_text(event: TraceEvent) -> bool:
    # An argv array joined with spaces can invent shell syntax or extra files.
    if str_field(event.data, "tool_name").lower() not in SHELL_TOOLS:
        return False
    args = tool_arguments(event)[0]
    return isinstance(args.get("command") or args.get("cmd") or event.data.get("command"), str)


def _read(event: TraceEvent) -> str | None:
    if is_redacted(event):
        return None
    tool = str_field(event.data, "tool_name", "").lower()
    if tool in FILE_READ_TOOLS:
        paths = event_paths(event)
        return paths[0] if len(paths) == 1 else None
    return _viewer(command_text(event)) if _shell_text(event) else None


class RunnerLogs:
    """Index captured writes by path. Only unique writes can own a log."""

    def __init__(self, cwd: str):
        self.cwd = cwd
        self.writes: Counter[str] = Counter()
        self.paths: dict[int, str] = {}

    def _path(self, event: TraceEvent, path: str) -> str:
        args = tool_arguments(event)[0]
        cwd = args.get("workdir", args.get("cwd", self.cwd))
        if not isinstance(cwd, str) or "\x00" in cwd or (cwd and not absolute_cwd(cwd)):
            return ""
        if not _file_operand(path):
            return ""
        return posixpath.normpath(resolve_path(path, cwd))

    def _result(self, event: TraceEvent, result: TraceEvent, path: str) -> TraceEvent | None:
        # Claude Code's Read hook nests text in tool_response.file.content.
        # Keep the original redaction and truncation flags for summary_outcome.
        if str_field(event.data, "tool_name").lower() not in FILE_READ_TOOLS:
            return result
        text = str_field(result.data, "result")
        obj = parse_mapping(text) if "[REDACTED" not in text else None
        file = obj.get("file") if obj and obj.get("type") == "text" else None
        for meta in (result.data.get("read"), obj, file):
            if not isinstance(meta, Mapping):
                continue
            if meta.get("truncated") or meta.get("output_truncated") or meta.get("content_omitted"):
                return None
            if any(self._path(event, meta[k]) != path for k in ("filePath", "file_path", "path") if k in meta):
                return None
        if isinstance(file, dict) and isinstance(file.get("content"), str):
            return replace(result, data={**result.data, "result": file["content"]})
        return result

    def write(self, index: int, event: TraceEvent, paths: Sequence[str]) -> None:
        for path in paths:
            key = self._path(event, path)
            if not key:
                # A malformed cwd cannot make another writer to an absolute
                # path safe to ignore, even though this call is ineligible.
                if _file_operand(path) and absolute_cwd(path):
                    self.writes[resolve_path(path)] += 1
                continue
            self.writes[key] += 1
            if len(paths) == 1 and not is_redacted(event) and _shell_text(event):
                self.paths[index] = key

    def junit_reports(
        self, events: Sequence[TraceEvent], reports: Sequence[tuple[int, str, bool]],
        results: Mapping[int, int], outcomes: Mapping[int, tuple[str, int | None, str]],
    ) -> dict[int, TraceEvent]:
        """Only a single recorded read after a unique completed report writer."""
        if not reports:
            return {}
        # Ineligible commands can overwrite a report, even within a compound call.
        writers = [(i, self._path(events[i], path), ok) for i, path, ok in reports]
        counts = Counter(path for _, path, _ in writers)
        pending = {
            path: i for i, path, eligible in writers
            if eligible and path and counts[path] == 1 and not self.writes[path] and i in results
            and not is_redacted(events[i]) and not is_redacted(events[results[i]])
        }
        found: dict[int, list[TraceEvent | None]] = defaultdict(list)
        for index, result in results.items():
            path = _read(events[index])
            if not path:
                continue
            key = self._path(events[index], path)
            run = pending.get(key)
            if run is None or index <= results[run]:
                continue
            status, _, reason = outcomes[index]
            if status == "passed" or reason == "no exit status":
                found[run].append(self._result(events[index], events[result], key))
        return {i: items[0] for i, items in found.items()
                if len(items) == 1 and items[0] is not None}

    def summaries(
        self, events: Sequence[TraceEvent], runners: Mapping[int, str],
        results: Mapping[int, int], outcomes: Mapping[int, tuple[str, int | None, str]],
    ) -> dict[int, str]:
        """Match one complete later read to one launch, irrespective of delay."""
        pending = {
            path: index for index in runners
            if runners[index] in SUMMARY_RUNNERS
            and (path := self.paths.get(index)) and self.writes[path] == 1
            and (index not in results or not has_summary_marker(runners[index], events[results[index]]))
        }
        if not pending:
            return {}
        # A missing acknowledgement is allowed. A recorded result rejected by
        # correlation (e.g. it predates its call) must not look like a missing one.
        linked = set(results.values())
        unresolved = [event for i, event in enumerate(events) if i not in linked
                      and event.event_type in (EventType.TOOL_RESULT, EventType.ERROR)]
        parents = {parent_id_of(event) for event in unresolved} - {""}
        uses = {str_field(event.data, "tool_use_id", "") for event in unresolved} - {""}
        pending = {
            path: index for path, index in pending.items()
            if event_id_of(events[index]) not in parents
            and str_field(events[index].data, "tool_use_id", "") not in uses
        }
        found: dict[int, list[str | None]] = defaultdict(list)
        for index, result_index in results.items():
            status, _, reason = outcomes[index]
            if status != "passed" and reason != "no exit status":
                continue
            event = events[index]
            path = _read(event)
            if not path:
                continue
            key = self._path(event, path)
            run = pending.get(key)
            if run is None or index <= run or event.timestamp < events[run].timestamp:
                continue
            result = self._result(event, events[result_index], key)
            summary = summary_outcome(runners[run], result)
            # An unreadable verdict (e.g. two summaries in a single read)
            # still competes with any other read. Plain progress does not.
            if summary is not None or has_summary_marker(runners[run], result):
                found[run].append(summary)
        return {
            index: items[0] for index, items in found.items()
            if len(items) == 1 and items[0] is not None
        }
