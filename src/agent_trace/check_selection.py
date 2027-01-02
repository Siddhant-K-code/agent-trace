"""Decide whether a later passing test run covers an earlier failed one.

Validation keeps the last run of each runner, so a pass of one suite can hide
the failure of another. This module compares which tests two ``pytest`` or
``unittest`` runs selected. A failure stays open only when both commands are
understood and the later passes left some of its tests out. Anything else
counts as covered, so an unfamiliar command never adds a warning.

Selections hold recorded paths and test IDs. They stay inside the process:
callers report only runner labels and session IDs.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from .event_data import event_arguments, is_redacted
from .models import TraceEvent
from .session_paths import absolute_cwd, session_cwd
from .shell_split import is_literal_word, simple_commands
from .validation_commands import run_script, segment_label, strip_prefixes

RUNNERS = frozenset({"pytest", "unittest"})

# ``dir_path`` is Gemini CLI's.
DIRECTORY_KEYS = (
    "workdir", "cwd", "working_directory", "working_dir", "workingDirectory", "directory", "dir_path",
)

# Options that change output or when a run stops, never which tests it selects.
_PLAIN_FLAGS = {
    "pytest": re.compile(
        r"-[qvsxl]+|-r[A-Za-z]+|--(?:quiet|verbose|exitfirst|showlocals|no-header|no-summary|no-cov)"
        r"|--(?:tb|color|maxfail|durations|capture|verbosity|cov|cov-report)=.*"
    ),
    "unittest": re.compile(r"-[qvfbc]+|--(?:quiet|verbose|failfast|buffer|catch|locals)"),
}
_VALUE_FLAGS = {
    "pytest": frozenset({"--tb", "--color", "--maxfail", "--durations", "--capture", "--verbosity", "--cov-report"}),
    "unittest": frozenset(),
}
_FILTERS = {"pytest": frozenset({"-k", "-m"}), "unittest": frozenset({"-k"})}

# The runner did not start, was called wrongly, or found no tests. That is not
# a failed test, so it cannot be one that a later pass hides.
_NO_TESTS_RAN = {"pytest": frozenset({4, 5, 126, 127}), "unittest": frozenset({5, 126, 127})}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# eval, source or . where a command can start, in a call the parser does not
# split, such as an if, a loop or a case arm.
_MOVES_LATER = re.compile(
    r"(?:^|[;&|(){\n!]|\b(?:then|do|else|elif|time|command|builtin)\b)\s*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:eval|source|\.)(?=[\s;&|)]|$)"
)


@dataclass(frozen=True)
class Selection:
    """The tests one run selected. No targets means the runner's default."""

    directory: str
    targets: frozenset[str]
    filters: frozenset[tuple[str, str]]


def _path_target(word: str, directory: str) -> str | None:
    path, separator, test = word.partition("::")
    if not is_literal_word(path) or path.startswith("@") or any(char in test for char in "$`*?{"):
        return None
    return posixpath.normpath(posixpath.join(directory, path)) + separator + test


def _name_target(word: str) -> str | None:
    if not is_literal_word(word) or word.startswith("/"):
        return None
    if word.endswith(".py"):
        # unittest reads tests/test_a.py as tests.test_a.
        word = posixpath.normpath(word)[:-3].replace("/", ".")
    return word


def _discovery(options: Sequence[str], directory: str) -> Selection | None:
    """Compare literal discovery inputs. Never expand a pattern or walk a directory."""
    if not absolute_cwd(directory) or not is_literal_word(directory):
        return None
    values: dict[str, str] = {}
    arguments = iter(options)
    for option in arguments:
        if option in ("-q", "-v", "--quiet", "--verbose"):
            continue
        if option not in ("-s", "-p", "-t") or option in values:
            return None
        value = next(arguments, "")
        if not is_literal_word(value):
            return None
        values[option] = value
    if "-s" not in values or "-p" not in values:
        return None
    return Selection(directory, frozenset(), frozenset(values.items()))


def _parse(label: str, words: Sequence[str], directory: str, *, for_verification: bool = False) -> Selection | None:
    """Read one runner command, or return None when any part is not understood."""
    words = strip_prefixes(words)
    # segment_label matched either ``pytest ...`` or ``python -m pytest ...``.
    direct = words[0].rsplit("/", 1)[-1].lower() in ("pytest", "py.test")
    rest = words[1:] if direct else words[3:]
    if label == "unittest" and rest[:1] == ["discover"]:
        rest = rest[1:]
        if any(not word.startswith("-") for word in rest):
            # Equality of discovery options is not a coverage rule for review.
            return _discovery(rest, directory) if for_verification else None
    targets: set[str] = set()
    filters: set[tuple[str, str]] = set()
    index = 0
    while index < len(rest):
        word = rest[index]
        index += 1
        if _PLAIN_FLAGS[label].fullmatch(word):
            continue
        if word in _VALUE_FLAGS[label] or word in _FILTERS[label]:
            if index == len(rest):
                return None
            if word in _FILTERS[label]:
                # pytest keeps the last -k or -m. A set loses this ordering.
                if for_verification and label == "pytest" and any(key == word for key, _ in filters):
                    return None
                filters.add((word, rest[index]))
            index += 1
            continue
        target = None
        if not word.startswith("-"):
            target = _path_target(word, directory) if label == "pytest" else _name_target(word)
        if target is None:
            return None
        targets.add(target)
    return Selection(directory, frozenset(targets), frozenset(filters))


class SelectionReader:
    """Read the selections of one session's shell calls, in event order.

    A shell can keep its directory between calls, or not. After a ``cd`` that
    moves it, the directory is unknown until a call names an absolute one.
    """

    def __init__(self, session_id: str, cwd: str) -> None:
        # Without a recorded directory, runs compare within the session only.
        self._here: str | None = cwd or session_id
        # The directory each runner of the last call ran in, or None when unknown.
        self.ran_in: dict[str, str | None] = {}
        # Whether the last call named its own directory, as a tool that starts each call afresh does.
        self.named_directory = False

    def start(self, event: TraceEvent) -> None:
        """Follow a resumed session into the directory it recorded."""
        self._here = session_cwd((event,)) or self._here

    def read(self, event: TraceEvent, command: str, *, for_verification: bool = False) -> dict[str, Selection]:
        """Return ``{runner label: selection}`` for the runs that are understood."""
        arguments = event_arguments(event)
        given = next((
            value for source in (arguments, event.data) for key in DIRECTORY_KEYS
            if isinstance(value := source.get(key), str) and value.strip()
        ), None)
        start = directory = self._here
        if given is not None:
            given = given.strip().replace("\\", "/")
            start = directory = None if self._here is None and not given.startswith("/") else (
                posixpath.normpath(posixpath.join(self._here or "", given))
            )
        # The script of one bash -c command is read as the call's commands. A
        # child shell runs it, so a cd in it does not move this shell.
        script = run_script(command)
        child = script != command
        commands = simple_commands(script)
        found: dict[str, Selection | None] = {}
        self.ran_in = {}
        self.named_directory = given is not None
        guarded_cd = False
        # eval, source and . can run a cd that a shell keeps for later calls.
        moves_later = for_verification and commands is None and _MOVES_LATER.search(script) is not None
        preceding = ""
        for words, separator in commands or ():
            if for_verification and next((
                word for word in words if word not in ("command", "builtin", "time") and not _ASSIGNMENT.match(word)
            ), "") in ("eval", "source", "."):
                moves_later = True
            if words[0] == "cd":
                # For retry comparisons a failed cd must not look like a known cwd.
                guarded_cd = for_verification
                literal = len(words) == 2 and is_literal_word(words[1]) and separator in ("&&", ";", "\n", "")
                # A cd on the right of || can be skipped. One in a pipeline
                # can run in a subshell without changing the runner's cwd.
                if for_verification and "|" in preceding:
                    literal = False
                if not literal or (directory is None and not words[1].startswith("/")):
                    directory = None
                else:
                    directory = posixpath.normpath(posixpath.join(directory or "", words[1]))
            elif words[0] in ("pushd", "popd"):
                directory = None
            elif (for_verification and (words[0] in ("command", "builtin", "time") or "=" in words[0])
                  and any(word in ("cd", "pushd", "popd") for word in words[1:])):
                # Prefixed shell builtins such as "command cd" or "CDPATH= cd"
                # can move the shell without starting a segment with "cd".
                directory = None
            preceding = separator
            label = (segment_label(words) or ("",))[0]
            if label:
                # A runner started twice in one call has no single directory.
                self.ran_in[label] = None if label in self.ran_in else directory
            if label in RUNNERS:
                # Two runs of one runner in a call share a single outcome.
                found[label] = (
                    None if label in found or directory is None
                    else _parse(label, words, directory, for_verification=for_verification)
                )
            if guarded_cd and separator != "&&":
                # In "cd dir && prepare; test", test can run even if cd failed.
                directory = None
        if given is None and not child and (directory != start or moves_later or (
            commands is None and re.search(r"\b(?:cd|pushd|popd)\b", command)
        )):
            self._here = None
        if is_redacted(event) or event.data.get("input_truncated") or "PYTEST_ADDOPTS" in command or not isinstance(
            arguments.get("command") or arguments.get("cmd") or event.data.get("command"), str
        ):
            # The stored text may not be the command that ran.
            return {}
        return {label: selection for label, selection in found.items() if selection is not None}


def ran_no_tests(label: str, exit_code: int | None, result: TraceEvent | None) -> bool:
    """True when a failed run says that its runner executed no test."""
    if exit_code in _NO_TESTS_RAN.get(label, ()):
        return True
    if label != "pytest":
        return False
    # Hooks load this module before every check and never call this.
    from .runner_summary import NO_RUNNER_RE

    data = result.data if result is not None and isinstance(result.data, Mapping) else {}
    return any(
        isinstance(text := data.get(key), str) and NO_RUNNER_RE.search(text) is not None
        for key in ("error", "result", "output", "stderr")
    )


def _within(target: str, wider: str, label: str) -> bool:
    separators = (".",) if label == "unittest" else ("/", "::", "[")
    return target == wider or target.startswith(tuple(wider + separator for separator in separators))


def _covers(label: str, failed: Selection, passes: Iterable[Selection | None]) -> bool:
    """False only when the passes are known to have left out some failed tests."""
    left: set[str | None] = set(failed.targets) or {None}
    for passed in passes:
        if passed is None or passed.directory != failed.directory:
            return True
        if passed.filters and passed.filters != failed.filters:
            return True
        if not passed.targets or passed.directory in passed.targets:
            return True
        if None in left:
            # A project can set its default tests to a directory, so a pass
            # there may be the whole suite. Named files and tests are not.
            if label == "pytest" and any("::" not in t and not t.endswith(".py") for t in passed.targets):
                return True
            continue
        left = {t for t in left if not any(_within(t, wider, label) for wider in passed.targets)}
        if not left:
            return True
    return False


def uncovered_failures(runs: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Return the failures that a later pass of the same runner hides.

    *runs* are Validation's runs in finish order. A runner whose failures have
    no later pass is left out: its last run already shows that. Each entry
    holds only the runner ``label`` and the ``session_id``, once per pair.
    """
    found: dict[tuple[str, str], None] = {}
    for index, run in enumerate(runs):
        failed = run.get("selection")
        if run["outcome"] != "failed" or failed is None:
            continue
        passes = [
            later.get("selection") for later in runs[index + 1:]
            if later["label"] == run["label"] and later["outcome"] == "passed"
        ]
        if passes and not _covers(run["label"], failed, passes):
            found[run["label"], run["session_id"]] = None
    return [{"label": label, "session_id": session_id} for label, session_id in found]


__all__ = ["RUNNERS", "Selection", "SelectionReader", "ran_no_tests", "uncovered_failures"]
