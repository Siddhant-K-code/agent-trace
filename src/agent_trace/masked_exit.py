"""Lint rules for a test run whose exit code a pipe hides.

In ``pytest -q 2>&1 | tail -5`` the shell reports the exit code of ``tail``,
the last command of the pipeline, unless ``set -o pipefail`` is on. Coding
agents often run the suite this way. When a run outlasts the agent's command
timeout, Claude Code moves it to the background and later sends a
``<task-notification>`` whose summary gives only that exit code. An agent
that reports a pass from that notice, without reading the output, may report
a failing suite as passed.

- ``masked-exit-code`` flags a shell tool call that runs a test runner in a
  pipeline element other than the last, with no ``pipefail`` or
  ``PIPESTATUS`` in the command.
- ``unread-pass-claim`` flags the reply that ends the agent's turn when it
  claims a pass after a task notification reported exit code 0 for such a
  command, and no tool call after the notice read the output or ran the
  tests again unmasked.

Both read the recorded events only. The output file itself is not read: it
is in a temporary directory and is usually gone when the session is linted.
This is a best-effort reading of shell text and prose, not a shell parser.
"""

from __future__ import annotations

import ast
import json
import posixpath
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Iterable, Iterator, Sequence

from .event_data import str_field
from .inert import inert
from .models import EventType, TraceEvent
from .session_paths import command_text, is_shell_call
from .shell_split import is_operator, split_tokens

if TYPE_CHECKING:
    # lint imports this module at its top, so the rules import LintResult
    # when they run instead of here.
    from .lint import LintResult

# The runners each rule looks for, unless its ``runners`` setting replaces
# them. A runner is the words a command starts with, after environment
# assignments and a wrapper such as ``uv run`` or ``npx``.
DEFAULT_RUNNERS: tuple[str, ...] = (
    "pytest",
    "py.test",
    "python -m pytest",
    "python -m unittest",
    "tox",
    "nox",
    "npm test",
    "npm t",
    "npm run test",
    "pnpm test",
    "pnpm t",
    "pnpm run test",
    "yarn test",
    "yarn run test",
    "bun test",
    "deno test",
    "go test",
    "cargo test",
    "cargo nextest",
    "jest",
    "vitest",
    "yarn jest",
    "yarn vitest",
    "pnpm jest",
    "pnpm vitest",
    "mocha",
    "make test",
)

# Wrappers that run the command after them, with the options of each that
# take a value. Options are skipped, and so are their values.
_WRAPPERS: tuple[tuple[tuple[str, ...], frozenset[str]], ...] = (
    (("uv", "run"), frozenset({
        "--with", "--with-requirements", "--with-editable", "--python", "-p", "--project",
        "--directory", "--package", "--extra", "--group", "--env-file", "--index", "--from",
    })),
    (("poetry", "run"), frozenset()),
    (("pipenv", "run"), frozenset()),
    (("hatch", "run"), frozenset()),
    (("pdm", "run"), frozenset()),
    (("rye", "run"), frozenset()),
    (("bundle", "exec"), frozenset()),
    (("npx",), frozenset({"-p", "--package"})),
    (("bunx",), frozenset({"-p", "--package"})),
    (("pnpm", "exec"), frozenset()),
    (("yarn", "exec"), frozenset()),
    (("env",), frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"})),
    (("time",), frozenset({"-f", "--format", "-o", "--output"})),
    (("command",), frozenset()),
    (("exec",), frozenset({"-a"})),
    (("nice",), frozenset({"-n", "--adjustment"})),
    (("nohup",), frozenset()),
    (("sudo",), frozenset({"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U"})),
    (("stdbuf",), frozenset({"-i", "-o", "-e", "--input", "--output", "--error"})),
    (("xvfb-run",), frozenset({
        "-n", "--server-num", "-s", "--server-args", "-f", "--auth-file",
        "-e", "--error-file", "-p", "--xauth-protocol", "-w", "--wait",
    })),
    (("timeout",), frozenset({"-k", "--kill-after", "-s", "--signal"})),
)
# Reserved words that can start a command in a pipeline: ``! pytest | tail``,
# ``if pytest | tail; then``, ``do pytest | tail; done``.
_RESERVED = frozenset({"!", "if", "then", "elif", "else", "do", "while", "until", "coproc"})
# Options of a runner's first word that come before its subcommand and take a
# value: ``make -C dir test``, ``npm --prefix web test``, ``go -C mod test``.
_GLOBAL_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "make": frozenset({"-C", "--directory", "-f", "--file", "--makefile", "-I", "-o", "-W"}),
    "npm": frozenset({"--prefix", "-C", "-w", "--workspace"}),
    "pnpm": frozenset({"-C", "--dir", "-F", "--filter", "-w"}),
    "yarn": frozenset({"--cwd"}),
    "go": frozenset({"-C"}),
    # python options before -m: ``python -X dev -m pytest``.
    "python": frozenset({"-X", "-W", "-Q"}),
}
# Flags that make a runner list, describe or collect tests without running
# them, so its exit code says nothing about a pass.
_NOT_A_RUN = frozenset({
    "--collect-only", "--co", "--version", "--help", "-h", "--fixtures", "--markers",
    "--listtests", "--list", "-list",
})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_RE = re.compile(r"python(?:3(?:\.\d{1,2})?t?)?")
_DURATION_RE = re.compile(r"\d+(?:\.\d+)?[smhd]?")
_NAME_RE = re.compile(r"[A-Za-z0-9._+-]{1,40}")
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish"})
_SCRIPT_FLAG_RE = re.compile(r"-[a-z]*c[a-z]*")
_PIPESTATUS_RE = re.compile(r"\$\{?(?:PIPESTATUS|pipestatus)\b")
_OPTION_CLUSTER_RE = re.compile(r"-[A-Za-z]*o")


@dataclass(frozen=True)
class MaskedRun:
    """A test runner piped into another command."""

    runner: str   # the runner as configured, such as "python -m pytest"
    last: str     # the name of the pipeline's last command, or "" if not plain


@dataclass(frozen=True)
class _Runner:
    first: str                # a command name, or a path when it holds "/"
    rest: tuple[str, ...]
    label: str


def runner_words(cfg: dict) -> tuple[_Runner, ...]:
    """Return the configured runners in matching form.

    Raises TypeError when ``runners`` is not a list of non-empty strings, so
    lint reports the rule as not run instead of guessing.
    """
    runners = cfg.get("runners", DEFAULT_RUNNERS)
    if isinstance(runners, str) or not isinstance(runners, (list, tuple)):
        raise TypeError("runners must be a list of strings")
    found: list[_Runner] = []
    for runner in runners:
        if not isinstance(runner, str) or not runner.split():
            raise TypeError("runners must be a list of non-empty strings")
        words = runner.split()
        first = words[0].lower()
        while first.startswith("./"):
            first = first[2:]
        if "/" not in first and _PYTHON_RE.fullmatch(first):
            first = "python"
        found.append(_Runner(first, tuple(word.lower() for word in words[1:]), " ".join(words)))
    return tuple(found)


def _skip_options(words: list[str], start: int, takes_value: frozenset[str]) -> int:
    """Return the index of the first word after options that start at ``start``."""
    index = start
    while index < len(words) and words[index].startswith("-") and words[index] != "-":
        word = words[index]
        index += 1
        if word == "--":
            break
        if word in takes_value:
            index += 1
    return index


def _command_words(segment: Sequence[str], *, reserved: bool = True) -> list[str]:
    """Return a simple command's words without assignments, reserved words and wrappers.

    The words are the end of *segment*. With ``reserved=False`` a reserved
    word stays: ``! pytest`` is not a run of ``pytest`` whose exit status the
    call reports, since ``!`` turns it around.
    """
    count = len(segment)
    index = 0
    while index < count:
        word = segment[index]
        if _ENV_ASSIGN_RE.match(word) or (reserved and word in _RESERVED):
            index += 1
            continue
        first = word.lower()
        for wrapper, takes_value in _WRAPPERS:
            end = index + len(wrapper)
            if wrapper[0] != first or end > count:
                continue
            if tuple(part.lower() for part in segment[index + 1:end]) != wrapper[1:]:
                continue
            if wrapper == ("command",) and end < count and segment[end] in ("-v", "-V"):
                # ``command -v NAME`` looks a command up and runs nothing.
                return list(segment[index:])
            rest = _skip_options(segment, end, takes_value)
            if wrapper == ("timeout",):
                if rest >= count or not _DURATION_RE.fullmatch(segment[rest]):
                    return list(segment[index:])
                rest += 1
            index = rest
            break
        else:
            break
    return list(segment[index:])


def _first_matches(word: str, want: str) -> bool:
    word = word.lower()
    while word.startswith("./"):
        word = word[2:]
    if "/" in want:
        return word == want or word.endswith("/" + want)
    base = word.rsplit("/", 1)[-1]
    if _PYTHON_RE.fullmatch(base):
        base = "python"
    return base == want


def _runner_of(segment: Sequence[str], runners: Iterable[_Runner]) -> str:
    words = _command_words(segment)
    if not words or any(word.lower() in _NOT_A_RUN for word in words):
        return ""
    for runner in runners:
        if not _first_matches(words[0], runner.first):
            continue
        first = runner.first.rsplit("/", 1)[-1]
        # cargo takes a toolchain first: ``cargo +nightly test``.
        start = 2 if first == "cargo" and words[1:2] and words[1].startswith("+") else 1
        start = _skip_options(words, start, _GLOBAL_VALUE_OPTIONS.get(first, frozenset()))
        if first == "python" and runner.rest[:1] == ("-m",):
            # python's options end at -m, which _skip_options would skip.
            start = 1
            while start < len(words) and words[start] != "-m" and words[start].startswith("-"):
                start += 2 if words[start] in _GLOBAL_VALUE_OPTIONS["python"] else 1
        rest = tuple(word.lower() for word in words[start:start + len(runner.rest)])
        if rest == runner.rest:
            return runner.label
    return ""


def shell_script(words: Sequence[str]) -> str | None:
    """Return the script of ``bash -c SCRIPT`` (or ``-lc``, ``-ec``), else None."""
    if len(words) < 3 or words[0].rsplit("/", 1)[-1] not in _SHELLS:
        return None
    for index in range(1, len(words) - 1):
        word = words[index]
        if _SCRIPT_FLAG_RE.fullmatch(word):
            return words[index + 1]
        if not word.startswith("-") and words[index - 1] != "-o":
            return None
    return None


# ---------------------------------------------------------------------------
# Pipelines
# ---------------------------------------------------------------------------

# Redirection operators, longest first. They are not separators: ``>|``
# forces an overwrite and ``2>&1`` copies a descriptor.
_REDIRECTS = ("&>>", "<<<", "<<-", "&>", ">>", ">|", ">&", "<&", "<<", "<>", ">", "<")
_CONTROLS = (";;&", "&&", "||", ";;", ";&", "|&", "&", "|", ";", "(", ")", "\n")


def _operators(token: str) -> list[str]:
    """Split a punctuation token into control operators, dropping redirects."""
    found: list[str] = []
    index = 0
    while index < len(token):
        for redirect in _REDIRECTS:
            if token.startswith(redirect, index):
                index += len(redirect)
                break
        else:
            for control in _CONTROLS:
                if token.startswith(control, index):
                    found.append(control)
                    index += len(control)
                    break
            else:
                index += 1
    return found


# Words after which the next word still starts the command.
_STARTERS = _RESERVED | {"time"}
# Compound commands and the word that ends each.
_COMPOUND_END = {
    "if": "fi", "while": "done", "until": "done", "for": "done", "select": "done",
}
_CLOSE_PAREN = frozenset({")"})
_CLOSE_BRACE = frozenset({"}"})
_CASE_ITEM_END = frozenset({";;", ";&", ";;&"})
_ESAC = frozenset({"esac"})
_MAX_DEPTH = 20


@dataclass
class _Command:
    """One element of a pipeline: a simple command or a group.

    A group is a ``( )`` subshell, a ``{ }`` block, or a compound command:
    ``if ... fi``, ``while``, ``until``, ``for`` or ``select ... done``, or
    ``case ... esac``.
    """

    words: list[str] = field(default_factory=list)
    # Lists parsed from a group, or from ``$( )`` and ``<( )`` in the words.
    inner: list[list[list[_Command]]] = field(default_factory=list)
    group: bool = False
    # True while the next word is the command's first: only assignments and
    # reserved words such as ``!``, ``then`` or ``time`` came before it.
    at_start: bool = True
    # True after ``function``, whose next word names the function.
    naming: bool = False

    @property
    def empty(self) -> bool:
        return not self.words and not self.inner

    def add(self, word: str) -> None:
        self.words.append(word)
        if self.naming:
            # The body comes next: ``function f { ...; }``.
            self.naming = False
            self.at_start = True
        elif self.at_start and word == "function":
            self.naming = True
            self.at_start = False
        elif self.at_start and not (word in _STARTERS or _ENV_ASSIGN_RE.match(word)):
            self.at_start = False


def _items(command: str) -> list[tuple[bool, str]]:
    """Return ``(is_operator, text)`` for each word and control operator."""
    tokens, _ = split_tokens(command)
    items: list[tuple[bool, str]] = []
    for token in tokens:
        if is_operator(token):
            items.extend((True, operator) for operator in _operators(token))
        else:
            items.append((False, token))
    return items


_MAX_BODIES = 100


def _substitution_bodies(command: str) -> list[str]:
    """Return the bodies of live substitutions the tokens do not show.

    ``split_tokens`` drops quoting, so ``"$(pytest | tail)"`` comes out as
    one word, the same as a literal ``'$(pytest | tail)'``. This walk reads
    the raw text instead. It returns the body of each ``$( )`` inside double
    quotes and of each backtick substitution, at most 100. Single quotes,
    ``$'...'``, backslash escapes, comments and heredoc bodies are skipped,
    and an unquoted ``$( )`` is left to the tokens.
    """
    bodies: list[str] = []
    _walk(command, 0, "", 0, bodies)
    return bodies


def _walk(text: str, index: int, stop: str, depth: int, bodies: list[str]) -> int:
    """Walk ``text`` from ``index`` in one quoting context. Return the index after it.

    ``stop`` names the context: "" for the top level, ")" inside ``$( )``,
    '"' inside double quotes and "`" inside backticks. Each character is
    read once, so the walk is linear.
    """
    count = len(text)
    nest = 0
    heredocs: list[tuple[str, bool]] = []
    while index < count:
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if stop == "`":
            if char == "`":
                return index + 1
            index += 1
            continue
        if stop == '"':
            if char == '"':
                return index + 1
            if char == "`" or text.startswith("$(", index):
                index = _record(text, index, depth, bodies)
                continue
            index += 1
            continue
        # Code: the top level or the inside of $( ).
        if char == "\n" and heredocs:
            index = _skip_heredocs(text, index + 1, heredocs)
            heredocs = []
            continue
        if char == "'":
            end = text.find("'", index + 1)
            index = count if end < 0 else end + 1
            continue
        if text.startswith("$'", index):
            index = _ansi_end(text, index + 2)
            continue
        if char == "#" and (index == 0 or text[index - 1] in " \t\n;&|()"):
            end = text.find("\n", index)
            index = count if end < 0 else end
            continue
        if char == '"' or text.startswith("$(", index):
            if depth >= _MAX_DEPTH:
                return count
            inner = '"' if char == '"' else ")"
            index = _walk(text, index + (1 if inner == '"' else 2), inner, depth + 1, bodies)
            continue
        if char == "`":
            index = _record(text, index, depth, bodies)
            continue
        if text.startswith("<<<", index):
            # A herestring: its word follows on the same line, no body.
            index += 3
            continue
        if text.startswith("<<", index):
            index, heredoc = _heredoc_word(text, index + 2)
            if heredoc is not None:
                heredocs.append(heredoc)
            continue
        if stop == ")":
            if char == "(":
                nest += 1
            elif char == ")":
                if nest == 0:
                    return index + 1
                nest -= 1
        index += 1
    return count


def _record(text: str, index: int, depth: int, bodies: list[str]) -> int:
    """Record the ``$(`` or backtick substitution at ``index``. Return the index after it."""
    if depth >= _MAX_DEPTH:
        return len(text)
    backtick = text[index] == "`"
    start = index + (1 if backtick else 2)
    # Substitutions inside the body are read when the body is.
    end = _walk(text, start, "`" if backtick else ")", depth + 1, [])
    closer = "`" if backtick else ")"
    body = text[start:end - 1] if end > start and text[end - 1] == closer else text[start:end]
    if len(bodies) < _MAX_BODIES:
        bodies.append(body)
    return end


def _ansi_end(text: str, index: int) -> int:
    """Return the index after the ``'`` that ends a ``$'...'`` string."""
    while index < len(text):
        if text[index] == "\\":
            index += 2
        elif text[index] == "'":
            return index + 1
        else:
            index += 1
    return len(text)


def _heredoc_word(text: str, index: int) -> tuple[int, tuple[str, bool] | None]:
    """Read a heredoc's delimiter after ``<<``. Return the index after it and the heredoc."""
    count = len(text)
    strip = text.startswith("-", index)
    if strip:
        index += 1
    while index < count and text[index] in " \t":
        index += 1
    if index < count and text[index] in "'\"":
        end = text.find(text[index], index + 1)
        if end < 0:
            return count, None
        return end + 1, (text[index + 1:end], strip)
    if index >= count or not (text[index].isalpha() or text[index] in "_\\"):
        # Not a delimiter word: ``1<<2`` in ``(( ))`` or ``let`` shifts.
        return index, None
    start = index
    while index < count and text[index] not in " \t\n;&|()<>":
        index += 1
    word = text[start:index].replace("\\", "")
    return index, ((word, strip) if word else None)


def _skip_heredocs(text: str, index: int, heredocs: list[tuple[str, bool]]) -> int:
    """Skip the bodies of the heredocs a line opened. Return the index after the last."""
    count = len(text)
    for delimiter, strip in heredocs:
        while index < count:
            end = text.find("\n", index)
            line = text[index:] if end < 0 else text[index:end]
            index = count if end < 0 else end + 1
            line = line.rstrip("\r")
            if (line.lstrip("\t") if strip else line) == delimiter.rstrip("\r"):
                break
    return index


def _after_word(items: list[tuple[bool, str]], index: int, word: str) -> int:
    """Return the index after the next ``word``, or the end."""
    while index < len(items):
        if items[index] == (False, word):
            return index + 1
        index += 1
    return index


def _parse(
    items: list[tuple[bool, str]],
    index: int,
    depth: int,
    close_ops: frozenset[str] = frozenset(),
    close_words: frozenset[str] = frozenset(),
) -> tuple[list[list[_Command]], int, str]:
    """Parse a command list up to one of its closers.

    Return its pipelines, the index after the closer, and the closer, or ""
    when the input ended first. A closer word, such as ``}`` or ``fi``,
    counts only at the start of a command, as in the shell.
    """
    pipelines: list[list[_Command]] = []
    pipeline: list[_Command] = []
    command = _Command()

    def end_pipeline() -> None:
        nonlocal pipeline, command
        pipeline.append(command)
        kept = [item for item in pipeline if not item.empty]
        if kept:
            pipelines.append(kept)
        pipeline, command = [], _Command()

    count = len(items)
    while index < count:
        is_op, text = items[index]
        if is_op:
            if text in close_ops:
                end_pipeline()
                return pipelines, index + 1, text
            if text == "(" and index + 1 < count and items[index + 1] == (True, ")"):
                # ``name()``: a function definition, whose body comes next.
                command.at_start = True
                index += 2
                continue
            if text == "(" and depth < _MAX_DEPTH:
                inner, index, _ = _parse(items, index + 1, depth + 1, close_ops=_CLOSE_PAREN)
                # At the start of a command it opens a subshell. After a word
                # it is ``$(``, ``<(`` or ``>(``, part of that command.
                if command.at_start and not (command.words and command.words[-1].endswith("$")):
                    command.group = True
                    command.at_start = False
                command.inner.append(inner)
                continue
            if text in ("|", "|&"):
                pipeline.append(command)
                command = _Command()
            elif text == "\n" and command.empty:
                # A line break after ``|``, ``&&`` or another line ends nothing.
                pass
            else:
                end_pipeline()
        elif command.at_start and text in close_words:
            end_pipeline()
            return pipelines, index + 1, text
        elif command.at_start and depth < _MAX_DEPTH and (
            text in ("{", "case") or text in _COMPOUND_END
        ):
            if text == "{":
                inner, index, _ = _parse(items, index + 1, depth + 1, close_words=_CLOSE_BRACE)
                command.inner.append(inner)
            elif text == "case":
                index = _parse_case(items, index + 1, depth + 1, command)
            else:
                start = index + 1
                if text in ("for", "select"):
                    # The loop's words are not a command: ``for pytest in a b``.
                    start = _after_word(items, start, "do")
                inner, index, _ = _parse(
                    items, start, depth + 1, close_words=frozenset({_COMPOUND_END[text]}),
                )
                command.inner.append(inner)
            command.group = True
            command.at_start = False
            continue
        else:
            # ``coproc NAME { ...; }``: the name, then the body.
            named = (
                command.at_start and command.words[-1:] == ["coproc"]
                and index + 1 < count and items[index + 1] in ((False, "{"), (True, "("))
            )
            command.add(text)
            if named:
                command.at_start = True
        index += 1
    end_pipeline()
    return pipelines, index, ""


def _parse_case(
    items: list[tuple[bool, str]], index: int, depth: int, command: _Command,
) -> int:
    """Parse ``case WORD in ... esac`` from after ``case``. Return the index after it.

    Each item's patterns are skipped, so ``a|b)`` is not read as a pipe, and
    its command list goes into ``command.inner``.
    """
    count = len(items)
    index = _after_word(items, index, "in")
    while index < count:
        is_op, text = items[index]
        if not is_op and text == "esac":
            return index + 1
        if is_op and text in ("(", "\n", ";") or is_op and text in _CASE_ITEM_END:
            index += 1
            continue
        while index < count and items[index] != (True, ")"):
            index += 1
        if index >= count:
            return count
        inner, index, closer = _parse(
            items, index + 1, depth, close_ops=_CASE_ITEM_END, close_words=_ESAC,
        )
        command.inner.append(inner)
        if closer == "esac":
            return index
    return index


_GUARD_COMMANDS = frozenset({"set", "setopt"}) | _SHELLS


def _guarded(pipelines: list[list[_Command]]) -> bool:
    """True when the command turns on ``pipefail`` or reads ``PIPESTATUS``.

    ``set -o pipefail`` (or ``-euo pipefail``), ``bash -o pipefail``, zsh
    ``setopt pipefail`` (any case, with or without ``_``), and a
    ``$PIPESTATUS`` or ``$pipestatus`` expansion count, anywhere in the
    command. ``set +o pipefail`` turns it off and does not, and neither does
    ``-o pipefail`` given to another command. Comments and heredoc bodies are
    not read.
    """
    for command in _all_commands(pipelines):
        if any(_PIPESTATUS_RE.search(word) for word in command.words):
            return True
        if command.group:
            continue
        words = _command_words(command.words)
        if not words or words[0].rsplit("/", 1)[-1].lower() not in _GUARD_COMMANDS:
            continue
        name = words[0].rsplit("/", 1)[-1].lower()
        for index in range(1, len(words)):
            if words[index].lower().replace("_", "") != "pipefail":
                continue
            if name == "setopt" or _OPTION_CLUSTER_RE.fullmatch(words[index - 1]):
                return True
    return False


def _all_commands(pipelines: list[list[_Command]]) -> Iterator[_Command]:
    for pipeline in pipelines:
        for command in pipeline:
            yield command
            for inner in command.inner:
                yield from _all_commands(inner)


def _group_runner(
    command: _Command, runners: tuple[_Runner, ...], depth: int,
) -> str:
    """Return a runner the command runs, anywhere inside it when it is a group."""
    if not command.group:
        runner = _runner_of(command.words, runners)
        if runner:
            return runner
        script = shell_script(_command_words(command.words))
        if script is not None and depth < 3:
            for inner in _all_commands(_parse(_items(script), 0, 0)[0]):
                runner = _group_runner(inner, runners, depth + 1)
                if runner:
                    return runner
        return ""
    for inner_list in command.inner:
        for inner in _all_commands(inner_list):
            runner = _group_runner(inner, runners, depth)
            if runner:
                return runner
    return ""


def _name_of(command: _Command) -> str:
    if command.group:
        return ""
    words = _command_words(command.words)
    if not words:
        return ""
    name = words[0].rsplit("/", 1)[-1]
    return name if _NAME_RE.fullmatch(name) else ""


def _find_masked(
    pipelines: list[list[_Command]], runners: tuple[_Runner, ...], depth: int,
) -> MaskedRun | None:
    for pipeline in pipelines:
        for position, command in enumerate(pipeline):
            if position < len(pipeline) - 1:
                runner = _group_runner(command, runners, depth)
                if runner:
                    return MaskedRun(runner, _name_of(pipeline[-1]))
            for inner in command.inner:
                found = _find_masked(inner, runners, depth)
                if found is not None:
                    return found
            script = None if command.group else shell_script(_command_words(command.words))
            if script is not None:
                found = masked_run(script, runners, _depth=depth + 1)
                if found is not None:
                    return found
    return None


def masked_run(
    command: str, runners: Iterable[_Runner], _depth: int = 0,
) -> MaskedRun | None:
    """Return the first test runner a pipe masks in ``command``, or None.

    A runner inside a group, such as ``( )``, ``{ }`` or ``for ... done``,
    piped into another command is masked too. The script of a ``bash -c
    SCRIPT`` command is read the same way.
    """
    if not command or _depth > 3:
        return None
    runners = tuple(runners)
    pipelines = _parse(_items(command), 0, 0)[0]
    if _guarded(pipelines):
        return None
    found = _find_masked(pipelines, runners, _depth)
    if found is None and ("$(" in command or "`" in command):
        for body in _substitution_bodies(command):
            found = masked_run(body, runners, _depth=_depth + 1)
            if found is not None:
                break
    return found


def runs_tests(command: str, runners: Iterable[_Runner], _depth: int = 0) -> bool:
    """True when ``command`` runs a test runner anywhere."""
    if not command or _depth > 3:
        return False
    runners = tuple(runners)
    pipelines = _parse(_items(command), 0, 0)[0]
    if any(_group_runner(item, runners, 0) for item in _all_commands(pipelines)):
        return True
    if "$(" in command or "`" in command:
        return any(runs_tests(body, runners, _depth + 1) for body in _substitution_bodies(command))
    return False


def call_command(event: TraceEvent) -> str:
    """Return the command a shell tool call ran.

    A command recorded as a list, as Codex records ``["bash", "-lc",
    SCRIPT]``, gives its script, so the script's pipes are not joined into
    the shell's arguments.
    """
    args = event.data.get("arguments")
    if not isinstance(args, dict):
        args = event.data.get("tool_input")
    if isinstance(args, dict):
        value = args.get("command") or args.get("cmd")
    else:
        value = event.data.get("command")
    if isinstance(value, list) and all(isinstance(part, str) for part in value):
        script = shell_script(value)
        if script is not None:
            return script
    return command_text(event)


# ---------------------------------------------------------------------------
# Background runs and task notifications
# ---------------------------------------------------------------------------

_TASK_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
_BACKGROUND_TEXT_RE = re.compile(r"Command running in background with ID: ([A-Za-z0-9_-]{1,100})\b")
_MAX_SHOWN = 200


def _shown(text: str) -> str:
    """Return untrusted text for a message: inert, and at most 200 characters."""
    text = inert(text)
    return text if len(text) <= _MAX_SHOWN else text[:_MAX_SHOWN] + "…"


def _top_level(text: str) -> dict | None:
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")) or len(stripped) > 100_000:
        return None
    try:
        value = json.loads(stripped)
    except (ValueError, RecursionError):
        try:
            value = ast.literal_eval(stripped)
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            return None
    return value if isinstance(value, dict) else None


def background_task_id(result: TraceEvent) -> str:
    """Return the background task ID a tool result names, or "".

    Only a ``backgroundTaskId`` key at the top of the recorded response
    counts, so a foreground run whose output prints that key is not read as
    a background run.
    """
    data = result.data
    direct = data.get("backgroundTaskId")
    if isinstance(direct, str) and _TASK_ID_RE.fullmatch(direct):
        return direct
    for key in ("result", "output"):
        value = data.get(key)
        if isinstance(value, str):
            match = _BACKGROUND_TEXT_RE.match(value.strip())
            if match:
                return match.group(1)
            value = _top_level(value)
        if isinstance(value, dict):
            task_id = value.get("backgroundTaskId")
            if isinstance(task_id, str) and _TASK_ID_RE.fullmatch(task_id):
                return task_id
    return ""


_OPEN = "<task-notification>"
_CLOSE = "</task-notification>"
_MAX_NOTICES = 100
_EXIT_ZERO_RE = re.compile(r"\bexit code:?[ \t]{0,3}0\b", re.IGNORECASE)
_SUMMARY_COMMAND_RE = re.compile(r'Background command "(.*)" (?:completed|failed|exited)\b', re.DOTALL)


def _tag(body: str, name: str) -> str:
    start = body.find(f"<{name}>")
    if start < 0:
        return ""
    start += len(name) + 2
    end = body.find(f"</{name}>", start)
    return body[start:end].strip() if end >= 0 else ""


@dataclass(frozen=True)
class Notice:
    """One task notification in a user prompt."""

    task_id: str
    output_file: str
    command: str      # the command the summary quotes, or ""
    exit_zero: bool


def notices(prompt: str) -> list[Notice]:
    """Return the task notifications in a prompt's text, at most 100."""
    found: list[Notice] = []
    position = 0
    while len(found) < _MAX_NOTICES:
        start = prompt.find(_OPEN, position)
        if start < 0:
            break
        end = prompt.find(_CLOSE, start)
        if end < 0:
            break
        body = prompt[start + len(_OPEN):end]
        position = end + len(_CLOSE)
        summary = _tag(body, "summary")
        quoted = _SUMMARY_COMMAND_RE.match(summary)
        found.append(Notice(
            task_id=_tag(body, "task-id"),
            output_file=_tag(body, "output-file"),
            command=quoted.group(1) if quoted else "",
            exit_zero=bool(_EXIT_ZERO_RE.search(summary)),
        ))
    return found


_TASK_OUTPUT_TOOLS = frozenset({"taskoutput", "task_output", "bashoutput", "bash_output"})


def _path_forms(path: str) -> tuple[str, ...]:
    """Return a path and its macOS alias: ``/tmp`` is ``/private/tmp``."""
    if re.match(r"^/private/(?:tmp|var)/", path):
        return path, path[len("/private"):]
    if re.match(r"^/(?:tmp|var)/", path):
        return path, "/private" + path
    return (path,)


def _strings(value: object, depth: int = 0) -> Iterator[str]:
    if depth > 20:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, depth + 1)


def reads_output(call: TraceEvent, notice: Notice) -> bool:
    """True when a tool call reads the notice's output file or task output.

    A call reads it when an argument names the output file, by its path, its
    ``/private`` alias or its file name (a Read, a Grep or a shell command),
    or when a task-output tool names the task ID.
    """
    tool = str_field(call.data, "tool_name", "").lower()
    args = call.data.get("arguments")
    if not isinstance(args, dict):
        args = call.data.get("tool_input")
    texts = list(_strings(args)) + [command_text(call)]
    if notice.output_file:
        names = set(_path_forms(notice.output_file))
        base = posixpath.basename(notice.output_file)
        if len(base) >= 4:
            names.add(base)
        if any(name in text for text in texts for name in names):
            return True
    if notice.task_id and tool in _TASK_OUTPUT_TOOLS:
        return any(text.strip() == notice.task_id for text in texts)
    return False


# ---------------------------------------------------------------------------
# Pass claims
# ---------------------------------------------------------------------------

_MAX_TEXT = 100_000
_PASS_RE = re.compile(
    r"\bpass(?:ed|es|ing)\b"
    r"|\b(?:tests?|suite|everything|all|they|it)[ \t]{1,3}(?:now[ \t]{1,3}|all[ \t]{1,3}|still[ \t]{1,3})?pass\b"
    r"|\bexit(?:ed)?(?:[ \t]{1,3}with)?(?:[ \t]{1,3}(?:code|status))?[ \t]{0,3}[:=]?[ \t]{0,3}0\b",
    re.IGNORECASE,
)
# These words claim a pass only in a sentence about tests: "committed the
# fix successfully" is not one.
_SUCCESS_RE = re.compile(
    r"\bsucceed(?:ed|s)\b"
    r"|\bsuccessful(?:ly)?\b"
    r"|\b(?:is|are|now|all|stays?)[ \t]{1,3}green\b"
    r"|\b(?:completed|finished|ran)[ \t]{1,3}clean(?:ly)?\b",
    re.IGNORECASE,
)
_TEST_SUBJECT_RE = re.compile(
    r"\b(?:tests?|testing|suites?|specs?|run|checks?|ci|everything|pytest|unittest|jest|vitest"
    r"|mocha|tox|nox)\b",
    re.IGNORECASE,
)
# Phrases removed before failures are looked for: ones that count no
# failures, and ones that say failures were fixed.
_ZERO_FAILURES_RE = re.compile(
    r"\b(?:0|no|zero|without(?:[ \t]{1,3}any)?)[ \t]{1,3}(?:\w{1,30}[ \t]{1,3})?"
    r"(?:failures?|failed|failing|errors?|regressions?|issues?|problems?)\b"
    r"|\b(?:failures?|failed|errors?)[ \t]{0,3}[:=]?[ \t]{0,3}0\b",
    re.IGNORECASE,
)
_FIXED_FAILURES_RE = re.compile(
    r"\b(?:fix(?:ed|es|ing)?|resolv(?:ed|es|ing)|address(?:ed|es|ing)|repair(?:ed|s|ing)?"
    r"|previously|earlier|initially|originally)\b"
    r"(?:[ \t]{1,3}\S{1,40}){0,4}?[ \t]{1,3}(?:failures?|failing|failed|errors?|bugs?)\b"
    r"(?:[ \t]{1,3}tests?\b)?",
    re.IGNORECASE,
)
# A sentence with any of these does not report a pass: it negates, asks,
# states an intent or a wish, or reports a failure.
_HEDGE_RE = re.compile(
    r"\b(?:not|no|never|neither|nor|unable|cannot|should|would|will|might|may|could"
    r"|if|once|until|unless|before|whether|expect(?:s|ed)?|hope|let[ \t]{1,3}me|let['\u2019]s"
    r"|going[ \t]{1,3}to|need(?:s|ed)?[ \t]{1,3}to|want[ \t]{1,3}to|wait(?:ing)?[ \t]{1,3}for"
    r"|to[ \t]{1,3}(?:see|check|confirm|verify|make[ \t]{1,3}sure))\b"
    r"|n['\u2019]t\b|['\u2019]ll\b|\bfail|\berror|\bbroke(?:n)?\b",
    re.IGNORECASE,
)
# A reply with any of these is not a claim: it reports failing tests.
_FAILED_TESTS_RE = re.compile(
    r"\b[1-9]\d{0,6}[ \t]{1,3}(?:\w{1,30}[ \t]{1,3})?(?:tests?[ \t]{1,3})?(?:failed|failures?|failing|errors?)\b"
    r"|\b(?:tests?|suite|run)[ \t]{1,3}(?:still[ \t]{1,3})?(?:failed|fails|failing)\b",
    re.IGNORECASE,
)
# "test_parser failed": a name with "test" in it, then failed, fails or errored.
_FAIL_VERB_RE = re.compile(r"[ \t]{1,3}(?:failed|fails|errored)\b", re.IGNORECASE)
_NAME_PUNCTUATION = frozenset("_.:/[]-")
_MAX_NAME = 400
# "test" at the start of a name part, as in test_parser, tests/x.py or
# ParserTest, not inside a word such as "attestation" or "latest".
_TEST_PART_RE = re.compile(r"(?<![A-Za-z])[Tt]est|Test")
_RUNNER_NAMES = frozenset({
    "pytest", "py.test", "unittest", "tox", "nox", "jest", "vitest", "mocha", "nextest",
})


def _names_failed_test(text: str) -> bool:
    """True when a test's name comes right before failed, fails or errored.

    The name is read backwards from the verb, so each character is looked
    at a bounded number of times.
    """
    for match in _FAIL_VERB_RE.finditer(text):
        end = match.start()
        start = end
        while start > 0 and end - start <= _MAX_NAME:
            char = text[start - 1]
            if not (char.isalnum() or char in _NAME_PUNCTUATION):
                break
            start -= 1
        name = text[start:end]
        if 0 < end - start <= _MAX_NAME and (
            _TEST_PART_RE.search(name) or name.lower().rsplit("/", 1)[-1] in _RUNNER_NAMES
        ):
            return True
    return False
# pytest's and unittest's own failure lines.
_FAILED_LINE_RE = re.compile(r"\bFAILED\b|^FAIL:|\bERROR:", re.MULTILINE)
# A reply with any of these is not a claim: it says the output or result was
# not read, or that the exit code is the pipe's.
_OUTPUT_WORDS = r"(?:output|outputs|log|logs|results?|summary|file)"
_UNREAD_RE = re.compile(
    r"\b(?:never|not|didn['\u2019]t|haven['\u2019]t|hasn['\u2019]t|without)[ \t]{1,3}"
    r"(?:yet[ \t]{1,3}|actually[ \t]{1,3}|fully[ \t]{1,3})?"
    r"(?:read|reading|looked[ \t]{1,3}at|look[ \t]{1,3}at|looking[ \t]{1,3}at|checked|check|checking"
    r"|opened|open|inspected|inspect|seen|see|reviewed|review|verified|verify)"
    r"(?:[ \t]{1,3}(?:the|its|their|that|this|any))?(?:[ \t]{1,3}\w{1,30})?[ \t]{1,3}" + _OUTPUT_WORDS + r"\b"
    r"|\bunread\b|\bunverified\b|\bcan(?:not|['\u2019]t)[ \t]{1,3}(?:confirm|verify|tell)\b"
    r"|\b(?:tail|head|tee)['\u2019]s\b|\bpipe(?:line)?['\u2019]s\b|pipefail|pipestatus",
    re.IGNORECASE,
)
_BULLET_RE = re.compile(r"^\s*(?:[-*+\u2022]|\d{1,3}[.)])\s+")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")
_MAX_SENTENCE = 500


def _sentences(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        line = _BULLET_RE.sub("", line)
        out.extend(part for part in _SENTENCE_END_RE.split(line) if part.strip())
    return out


def claims_pass(text: object) -> bool:
    """True when a reply says a run passed and does not take that back.

    A sentence claims a pass when it says passed, pass or exit code 0, or
    says succeeded, successfully, green or completed cleanly about tests, a
    suite or a run, and does not negate, ask, state an intent or hedge, or
    report a failure. A reply that reports failing tests, says
    the output was not read, or says the exit code is the pipe's, claims
    nothing. "No failures", "0 failed" and "fixed the failing tests" are not
    failure reports.
    """
    if not isinstance(text, str) or not text:
        return False
    text = text[:_MAX_TEXT]
    if _FAILED_LINE_RE.search(text):
        return False
    cleaned = _FIXED_FAILURES_RE.sub(" ", _ZERO_FAILURES_RE.sub(" ", text))
    if (
        _FAILED_TESTS_RE.search(cleaned)
        or _names_failed_test(cleaned)
        or _UNREAD_RE.search(cleaned)
    ):
        return False
    for sentence in _sentences(cleaned):
        if len(sentence) > _MAX_SENTENCE or sentence.rstrip().rstrip("*_`\"')]").endswith("?"):
            continue
        claims = _PASS_RE.search(sentence) or (
            _SUCCESS_RE.search(sentence) and _TEST_SUBJECT_RE.search(sentence)
        )
        if claims and not _HEDGE_RE.search(sentence):
            return True
    return False


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def _describe(run: MaskedRun) -> str:
    into = f"`{run.last}`" if run.last else "another command"
    return f"`{_shown(run.runner)}` piped into {into}"


def _owner(run: MaskedRun) -> str:
    return f"`{run.last}`'s" if run.last else "the last command's"


def _shell_calls(events: Sequence[TraceEvent]) -> dict[int, str]:
    return {
        index: call_command(event)
        for index, event in enumerate(events)
        if event.event_type == EventType.TOOL_CALL and is_shell_call(event)
    }


def _masked_calls(
    shell: dict[int, str], runners: tuple[_Runner, ...],
) -> dict[int, MaskedRun]:
    found: dict[int, MaskedRun] = {}
    for index, command in shell.items():
        run = masked_run(command, runners)
        if run is not None:
            found[index] = run
    return found


def _background_ids(events: Sequence[TraceEvent], calls: Iterable[int]) -> dict[int, str]:
    """Map shell calls to the background task ID their result names."""
    calls = set(calls)
    if not calls:
        return {}
    # Imported here: correlation is only needed once a shell call is found.
    from .correlation import correlate_tool_events

    correlation = correlate_tool_events(events)
    found: dict[int, str] = {}
    for result_index, call_index in correlation.outcome_calls.items():
        if call_index in calls and events[result_index].event_type == EventType.TOOL_RESULT:
            task_id = background_task_id(events[result_index])
            if task_id:
                found[call_index] = task_id
    return found


def rule_masked_exit_code(events: list[TraceEvent], cfg: dict) -> list[LintResult]:
    """A shell call pipes a test runner into another command."""
    from .lint import LintLevel, LintResult

    level = cfg.get("level", LintLevel.WARN)
    calls = _masked_calls(_shell_calls(events), runner_words(cfg))
    background = _background_ids(events, calls)
    results = []
    for index, run in calls.items():
        message = (
            f"{_describe(run)}: the exit code is {_owner(run)}, not the test runner's. "
            "Use `set -o pipefail` or read `${PIPESTATUS[0]}`."
        )
        task_id = background.get(index)
        if task_id:
            message += (
                f" The run went to the background (task {task_id}), so the agent "
                "is told only that exit code."
            )
        results.append(LintResult(
            rule="masked-exit-code", level=level, message=message, line_start=index + 1,
        ))
    return results


def _reply_text(event: TraceEvent) -> str:
    text = event.data.get("text")
    return text if isinstance(text, str) and text.strip() else ""


def _is_notice_prompt(event: TraceEvent) -> bool:
    prompt = event.data.get("prompt")
    return isinstance(prompt, str) and _OPEN in prompt


def rule_unread_pass_claim(events: list[TraceEvent], cfg: dict) -> list[LintResult]:
    """A pass claim rests on a masked exit code whose output was not read."""
    from .lint import LintLevel, LintResult

    level = cfg.get("level", LintLevel.WARN)
    runners = runner_words(cfg)
    shell = _shell_calls(events)
    masked = _masked_calls(shell, runners)
    tasks = _background_ids(events, shell)
    replies = [
        index for index, event in enumerate(events)
        if event.event_type == EventType.ASSISTANT_RESPONSE and _reply_text(event)
        and not _sidechain(event)
    ]
    last_reply = replies[-1] if replies else None
    results = []
    claimed: dict[int, bool] = {}
    tested: dict[int, bool] = {}
    for index, event in enumerate(events):
        if (
            event.event_type != EventType.USER_PROMPT
            or not _is_notice_prompt(event)
            or _sidechain(event)
        ):
            continue
        for notice in notices(event.data["prompt"]):
            if not notice.exit_zero or not (notice.output_file or notice.task_id):
                continue
            run = _notice_run(notice, tasks, masked, runners)
            if run is None:
                continue
            reply = _unread_reply(events, index, notice, shell, tasks, runners, tested)
            if reply is None or reply in claimed:
                continue
            # One finding per reply, for the first notice it rests on.
            claimed[reply] = claims_pass(_reply_text(events[reply]))
            if not claimed[reply]:
                continue
            unread = (
                f"its output file {_shown(notice.output_file)}"
                if notice.output_file
                else f"the output of task {_shown(notice.task_id)}"
            )
            message = (
                f"Claims a pass after the task notification at event {index + 1} reported "
                f"exit code 0 for {_describe(run)}, without reading {unread} after the "
                f"notice. That exit code is {_owner(run)}, so it does not show the tests passed."
            )
            if reply == last_reply:
                message += " This is the session's last assistant response."
            results.append(LintResult(
                rule="unread-pass-claim", level=level, message=message, line_start=reply + 1,
            ))
    return results


def _notice_run(
    notice: Notice,
    tasks: dict[int, str],
    masked: dict[int, MaskedRun],
    runners: tuple[_Runner, ...],
) -> MaskedRun | None:
    """Return the masked run a notice reports, or None.

    The background task ID its call's result named decides. Only a notice
    whose task ID no recorded call named falls back to the command its
    summary quotes.
    """
    if notice.task_id:
        calls = [call for call, task_id in tasks.items() if task_id == notice.task_id]
        if calls:
            return next((masked[call] for call in calls if call in masked), None)
    return masked_run(notice.command, runners) if notice.command else None


def _sidechain(event: TraceEvent) -> bool:
    """True for an event of a subagent's conversation recorded inline."""
    stream = event.data.get("context_stream")
    return event.data.get("is_sidechain") is True or (
        isinstance(stream, str) and stream.startswith("sidechain:")
    )


def _ends_turn(event: TraceEvent) -> bool:
    """True when the recorder marks a response as the end of the agent's turn."""
    return event.data.get("hook_event") == "stop" or event.data.get("stop_reason") == "end_turn"


def _unread_reply(
    events: Sequence[TraceEvent],
    notice_index: int,
    notice: Notice,
    shell: dict[int, str],
    tasks: dict[int, str],
    runners: tuple[_Runner, ...],
    tested: dict[int, bool],
) -> int | None:
    """Return the reply that ends the agent's turn after a notice, if nothing was read.

    The turn runs to the next user prompt that is not a task notification,
    or to the next task notification that comes after the agent ended its
    turn: in a ``claude -p`` session every later prompt is a notification.
    The agent ended its turn when its last event before the notification is
    a response with text whose ``stop_reason`` is not ``tool_use``. A tool
    call or result after that text means the turn went on, so a notice that
    arrives mid-turn does not end it, and neither does a reply while a tool
    call has no result, which keeps the turn open until a prompt that is not
    a notice, an end marker or the session's end. A response the recorder marks as the turn's end, a
    hook's Stop event or a ``stop_reason`` of ``end_turn``, ends the turn
    there, with or without text. Events of a subagent's conversation
    recorded inline are skipped. Notices that arrive together, before
    any reply, share the reply after them. The reply is the turn's last
    assistant response with text in it. A tool call
    in the turn that reads the output, or a shell call that runs the tests
    again and did not go to the background, so the agent saw its output,
    means the agent did not rely on the notice alone: there is no reply to
    check. A read after the reply counts too, since an import can record the
    reply's text before the tool call that ends the turn.
    """
    end = len(events)
    ended = False
    pending = 0
    for index in range(notice_index + 1, len(events)):
        event = events[index]
        if _sidechain(event):
            continue
        kind = event.event_type
        if kind == EventType.USER_PROMPT and (ended or not _is_notice_prompt(event)):
            end = index
            break
        if kind == EventType.ASSISTANT_RESPONSE and _ends_turn(event):
            end = index + 1
            break
        if kind == EventType.ASSISTANT_RESPONSE and _reply_text(event):
            # A tool call with no result yet, as an interrupted one, keeps
            # the turn going.
            ended = event.data.get("stop_reason") != "tool_use" and pending == 0
        elif kind == EventType.TOOL_CALL:
            pending += 1
            ended = False
        elif kind == EventType.TOOL_RESULT:
            pending = max(0, pending - 1)
            ended = False
    reply = next(
        (
            index for index in range(end - 1, notice_index, -1)
            if events[index].event_type == EventType.ASSISTANT_RESPONSE
            and _reply_text(events[index]) and not _sidechain(events[index])
        ),
        None,
    )
    if reply is None:
        return None
    for index in range(notice_index + 1, end):
        event = events[index]
        if event.event_type != EventType.TOOL_CALL:
            continue
        if reads_output(event, notice):
            return None
        command = shell.get(index)
        if command and index not in tasks:
            if index not in tested:
                tested[index] = runs_tests(command, runners)
            if tested[index]:
                return None
    return reply


__all__ = [
    "DEFAULT_RUNNERS",
    "MaskedRun",
    "Notice",
    "background_task_id",
    "call_command",
    "claims_pass",
    "masked_run",
    "notices",
    "reads_output",
    "rule_masked_exit_code",
    "rule_unread_pass_claim",
    "runner_words",
    "runs_tests",
    "shell_script",
]
