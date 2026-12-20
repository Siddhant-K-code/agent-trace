"""Lint rules for a test run whose exit code a pipe hides.

In ``pytest -q 2>&1 | tail -5`` the shell reports the exit code of ``tail``,
the last command of the pipeline, unless ``set -o pipefail`` is on. Coding
agents often run the suite this way. When a run outlasts the agent's command
timeout, Claude Code moves it to the background and later sends a
``<task-notification>`` whose summary gives only that exit code. An agent
that reports a pass from that notice, without reading the output, may report
a failing suite as passed.

- ``masked-exit-code`` flags a shell tool call that runs a test runner in a
  pipeline segment other than the last, with no ``pipefail`` or
  ``PIPESTATUS`` in the command.
- ``unread-pass-claim`` flags an assistant response that claims a pass after
  a task notification reported exit code 0 for such a command, when no tool
  call between the notice and the response read the notice's output file.

Both read the recorded events only. The output file itself is not read: it
is in a temporary directory and is usually gone when the session is linted.
This is a best-effort reading of shell text and prose, not a shell parser.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable, Sequence

from .event_data import str_field
from .inert import inert
from .models import EventType, TraceEvent
from .session_paths import command_text, is_shell_call
from .shell_split import is_break, is_operator, split_tokens

if TYPE_CHECKING:
    # lint imports this module lazily; the rules import LintResult when they run.
    from .lint import LintResult

# The runners each rule looks for, unless its ``runners`` setting replaces
# them. A runner is the words a command starts with, after environment
# assignments and a wrapper such as ``uv run`` or ``npx``. ``python`` also
# matches ``python3`` and ``python3.12``, and a path such as
# ``.venv/bin/pytest`` matches by its last part.
DEFAULT_RUNNERS: tuple[str, ...] = (
    "pytest",
    "py.test",
    "python -m pytest",
    "python -m unittest",
    "tox",
    "nox",
    "npm test",
    "npm run test",
    "pnpm test",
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
    "mocha",
    "make test",
)

_WRAPPERS: tuple[tuple[str, ...], ...] = (
    ("uv", "run"), ("poetry", "run"), ("pipenv", "run"), ("hatch", "run"),
    ("pdm", "run"), ("bundle", "exec"), ("npx",), ("bunx",), ("pnpm", "exec"),
    ("yarn", "exec"), ("env",), ("time",), ("command",), ("exec",), ("nice",),
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_RE = re.compile(r"python(?:3(?:\.\d{1,2})?t?)?")
_NAME_RE = re.compile(r"[A-Za-z0-9._+-]{1,40}")
# Turns the pipeline's exit code into the runner's, or reads the runner's:
# bash and zsh ``pipefail``, bash ``PIPESTATUS``, zsh and fish ``pipestatus``.
_GUARD_RE = re.compile(r"pipefail|pipestatus", re.IGNORECASE)


@dataclass(frozen=True)
class MaskedRun:
    """A test runner piped into another command."""

    runner: str   # the runner as configured, such as "python -m pytest"
    last: str     # the name of the pipeline's last command, or "" if not plain


def runner_words(cfg: dict) -> tuple[tuple[str, ...], ...]:
    """Return the configured runners as word tuples, in matching form.

    Raises TypeError when ``runners`` is not a list of non-empty strings, so
    lint reports the rule as not run instead of guessing.
    """
    runners = cfg.get("runners", DEFAULT_RUNNERS)
    if isinstance(runners, str) or not isinstance(runners, (list, tuple)):
        raise TypeError("runners must be a list of strings")
    words: list[tuple[str, ...]] = []
    for runner in runners:
        if not isinstance(runner, str) or not runner.split():
            raise TypeError("runners must be a list of non-empty strings")
        words.append(_normalise(runner.split()))
    return tuple(words)


def _normalise(words: Sequence[str]) -> tuple[str, ...]:
    lowered = [word.lower() for word in words]
    first = lowered[0]
    if "/" in first and not first.startswith("./"):
        first = first.rsplit("/", 1)[-1]
    if _PYTHON_RE.fullmatch(first):
        first = "python"
    return (first, *lowered[1:])


_DURATION_RE = re.compile(r"\d+(?:\.\d+)?[smhd]?")


def _command_words(segment: Sequence[str]) -> list[str]:
    """Return a simple command's words without assignments and wrappers."""
    words = list(segment)
    changed = True
    while changed and words:
        changed = False
        while words and _ENV_ASSIGN_RE.match(words[0]):
            words.pop(0)
            changed = True
        lowered = tuple(word.lower() for word in words)
        if lowered and lowered[0] == "timeout":
            # ``timeout [OPTION]... DURATION COMMAND``
            rest = 1
            while rest < len(words) and words[rest].startswith("-"):
                # -k and -s take a value: ``timeout -k 5 600 pytest``.
                rest += 2 if words[rest] in ("-k", "-s") else 1
            if rest < len(words) and _DURATION_RE.fullmatch(words[rest]):
                words = words[rest + 1:]
                changed = True
                continue
        for wrapper in _WRAPPERS:
            if lowered[: len(wrapper)] == wrapper:
                words = words[len(wrapper):]
                changed = True
                break
    return words


_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_SCRIPT_FLAG_RE = re.compile(r"-[a-z]*c[a-z]*")


def shell_script(words: Sequence[str]) -> str | None:
    """Return the script of ``bash -c SCRIPT`` (or ``-lc``, ``-ec``), else None."""
    if len(words) < 3 or words[0].rsplit("/", 1)[-1] not in _SHELLS:
        return None
    for index in range(1, len(words) - 1):
        word = words[index]
        if _SCRIPT_FLAG_RE.fullmatch(word):
            return words[index + 1]
        if not word.startswith("-"):
            return None
    return None


def _runner_of(segment: Sequence[str], runners: Iterable[tuple[str, ...]]) -> str:
    words = _command_words(segment)
    if not words:
        return ""
    normal = _normalise(words)
    for runner in runners:
        if normal[: len(runner)] == runner:
            return " ".join(runner)
    return ""


def _name_of(segment: Sequence[str]) -> str:
    words = _command_words(segment)
    if not words:
        return ""
    name = words[0].rsplit("/", 1)[-1]
    return name if _NAME_RE.fullmatch(name) else ""


def _is_pipe(token: str) -> bool:
    # shlex groups adjacent punctuation, so a pipe at a line end is ``|\n``.
    return token.rstrip("\n") in ("|", "|&")


def _pipelines(command: str) -> list[list[list[str]]]:
    """Split a command into pipelines, each a list of simple commands."""
    tokens, _ = split_tokens(command)
    pipelines: list[list[list[str]]] = []
    pipeline: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if is_operator(token) and _is_pipe(token):
            pipeline.append(current)
            current = []
        elif is_break(token):
            pipeline.append(current)
            pipelines.append(pipeline)
            pipeline, current = [], []
        else:
            current.append(token)
    pipeline.append(current)
    pipelines.append(pipeline)
    return [[segment for segment in item if segment] for item in pipelines]


def masked_run(
    command: str, runners: Iterable[tuple[str, ...]], _depth: int = 0,
) -> MaskedRun | None:
    """Return the first test runner a pipe masks in ``command``, or None.

    The script of a ``bash -c SCRIPT`` command is read the same way.
    """
    if not command or _GUARD_RE.search(command) or _depth > 3:
        return None
    runners = tuple(runners)
    for pipeline in _pipelines(command):
        if len(pipeline) >= 2:
            for segment in pipeline[:-1]:
                runner = _runner_of(segment, runners)
                if runner:
                    return MaskedRun(runner, _name_of(pipeline[-1]))
        for segment in pipeline:
            script = shell_script(_command_words(segment))
            if script is not None:
                found = masked_run(script, runners, _depth + 1)
                if found is not None:
                    return found
    return None


def call_command(event: TraceEvent) -> str:
    """Return the command a shell tool call ran.

    A command recorded as a list, as Codex records ``["bash", "-lc",
    SCRIPT]``, gives its script, so the script's pipes are not joined into
    the shell's arguments.
    """
    args = event.data.get("arguments")
    if not isinstance(args, dict):
        args = event.data.get("tool_input")
    value = args.get("command") if isinstance(args, dict) else event.data.get("command")
    if isinstance(value, list) and all(isinstance(part, str) for part in value):
        script = shell_script(value)
        if script is not None:
            return script
    return command_text(event)


# ---------------------------------------------------------------------------
# Background runs and task notifications
# ---------------------------------------------------------------------------

_TASK_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
_BACKGROUND_KEY_RE = re.compile(r"[\"']backgroundTaskId[\"']\s*:\s*[\"']([A-Za-z0-9_-]{1,100})[\"']")
_BACKGROUND_TEXT_RE = re.compile(r"running in background with ID:\s*([A-Za-z0-9_-]{1,100})\b")


def background_task_id(result: TraceEvent) -> str:
    """Return the background task ID a tool result names, or ""."""
    data = result.data
    value = data.get("backgroundTaskId")
    if isinstance(value, str) and _TASK_ID_RE.fullmatch(value):
        return value
    for key in ("result", "output"):
        text = data.get(key)
        if isinstance(text, dict):
            nested = text.get("backgroundTaskId")
            if isinstance(nested, str) and _TASK_ID_RE.fullmatch(nested):
                return nested
            continue
        if not isinstance(text, str):
            continue
        match = _BACKGROUND_KEY_RE.search(text) or _BACKGROUND_TEXT_RE.search(text)
        if match:
            return match.group(1)
    return ""


_NOTICE_RE = re.compile(r"<task-notification>(.*?)</task-notification>", re.DOTALL)


def _tag(body: str, name: str) -> str:
    match = re.search(rf"<{name}>(.*?)</{name}>", body, re.DOTALL)
    return match.group(1).strip() if match else ""


_EXIT_ZERO_RE = re.compile(r"\bexit code:?\s*0\b", re.IGNORECASE)
_SUMMARY_COMMAND_RE = re.compile(r'^Background command "(.*)" (?:completed|failed|exited)\b', re.DOTALL)


@dataclass(frozen=True)
class Notice:
    """One task notification in a user prompt."""

    task_id: str
    output_file: str
    command: str      # the command the summary quotes, or ""
    exit_zero: bool


def notices(prompt: str) -> list[Notice]:
    """Return the task notifications in a prompt's text."""
    found: list[Notice] = []
    for body in _NOTICE_RE.findall(prompt):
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


def _strings(value: object, depth: int = 0) -> Iterable[str]:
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

_PASS_RE = re.compile(
    r"\bpass(?:ed|es|ing)\b"
    r"|\bsucceed(?:ed|s)\b"
    r"|\bsuccessful(?:ly)?\b"
    r"|\bexit(?:ed)?(?:\s+with)?(?:\s+(?:code|status))?\s*[:=]?\s*0\b",
    re.IGNORECASE,
)
# Phrases that count no failures, removed before failures are looked for.
_ZERO_FAILURES_RE = re.compile(
    r"\b(?:0|no|zero|without(?:\s+any)?)\s+(?:\w+\s+)?"
    r"(?:failures?|failed|failing|errors?|regressions?|issues?|problems?)\b"
    r"|\b(?:failures?|failed|errors?)\s*[:=]?\s*0\b",
    re.IGNORECASE,
)
# A sentence with any of these does not report a pass: it negates, hedges
# about a future or wished-for result, or reports a failure.
_HEDGE_RE = re.compile(
    r"\b(?:not|no|never|neither|nor|unable|cannot|should|would|will|might|may|could"
    r"|if|once|until|unless|before|expect(?:s|ed)?|hope)\b"
    r"|n['’]t\b|\bfail|\berror",
    re.IGNORECASE,
)
# A reply with any of these is not a claim: it reports failing tests, or says
# the output was not read or that the exit code is the pipe's.
_FAILED_TESTS_RE = re.compile(
    r"\b[1-9]\d*\s+(?:\w+\s+)?(?:tests?\s+)?(?:failed|failures?|failing|errors?)\b"
    r"|\b(?:tests?|suite|run)\s+(?:still\s+)?(?:failed|fails|failing)\b",
    re.IGNORECASE,
)
_UNREAD_RE = re.compile(
    r"\b(?:never|not|didn['’]t|haven['’]t|hasn['’]t|without)\s+"
    r"(?:yet\s+|actually\s+|fully\s+)?"
    r"(?:read|reading|looked\s+at|look\s+at|looking\s+at|checked|check|checking|opened|open"
    r"|inspected|inspect|seen|see|reviewed|review|verified|verify|confirmed|confirm)\b"
    r"|\bunread\b|\bunverified\b|\bcan(?:not|['’]t)\s+(?:confirm|verify|tell)\b"
    r"|\b(?:tail|head|tee)['’]s\b|\bpipe(?:line)?['’]s\b|pipefail|pipestatus",
    re.IGNORECASE,
)
_BULLET_RE = re.compile(r"^\s*(?:[-*+•]|\d{1,3}[.)])\s+")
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

    A sentence claims a pass when it says passed, succeeded, successfully,
    or exit code 0, and does not negate, hedge or report a failure. A reply
    that reports failing tests, says the output was not read, or says the
    exit code is the pipe's, claims nothing.
    """
    if not isinstance(text, str) or not text:
        return False
    cleaned = _ZERO_FAILURES_RE.sub(" ", text)
    if _FAILED_TESTS_RE.search(cleaned) or _UNREAD_RE.search(cleaned):
        return False
    for sentence in _sentences(cleaned):
        if len(sentence) > _MAX_SENTENCE or sentence.rstrip().endswith("?"):
            continue
        if _PASS_RE.search(sentence) and not _HEDGE_RE.search(sentence):
            return True
    return False


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def _describe(run: MaskedRun) -> str:
    into = f"`{run.last}`" if run.last else "another command"
    return f"`{run.runner}` piped into {into}"


def _owner(run: MaskedRun) -> str:
    return f"`{run.last}`'s" if run.last else "the last command's"


def _masked_calls(
    events: Sequence[TraceEvent], runners: tuple[tuple[str, ...], ...],
) -> dict[int, MaskedRun]:
    found: dict[int, MaskedRun] = {}
    for index, event in enumerate(events):
        if event.event_type != EventType.TOOL_CALL or not is_shell_call(event):
            continue
        run = masked_run(call_command(event), runners)
        if run is not None:
            found[index] = run
    return found


def _background_ids(
    events: Sequence[TraceEvent], calls: dict[int, MaskedRun],
) -> dict[int, str]:
    """Map each masked call to the background task ID its result names."""
    if not calls:
        return {}
    # Imported here: correlation is only needed once a masked call is found.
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
    calls = _masked_calls(events, runner_words(cfg))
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
                f" The run went to the background (task {inert(task_id)}), so the agent "
                "is told only that exit code."
            )
        results.append(LintResult(
            rule="masked-exit-code", level=level, message=message, line_start=index + 1,
        ))
    return results


def rule_unread_pass_claim(events: list[TraceEvent], cfg: dict) -> list[LintResult]:
    """A pass claim rests on a masked exit code whose output was not read."""
    from .lint import LintLevel, LintResult

    level = cfg.get("level", LintLevel.WARN)
    runners = runner_words(cfg)
    calls = _masked_calls(events, runners)
    by_task = {task_id: calls[index] for index, task_id in _background_ids(events, calls).items()}
    responses = [
        index for index, event in enumerate(events)
        if event.event_type == EventType.ASSISTANT_RESPONSE
    ]
    last_response = responses[-1] if responses else None
    results = []
    seen: set[tuple[int, str, str]] = set()
    for index, event in enumerate(events):
        if event.event_type != EventType.USER_PROMPT:
            continue
        prompt = event.data.get("prompt")
        if not isinstance(prompt, str) or "<task-notification>" not in prompt:
            continue
        for notice in notices(prompt):
            if not notice.exit_zero or not (notice.output_file or notice.task_id):
                continue
            run = by_task.get(notice.task_id) if notice.task_id else None
            if run is None and notice.command:
                run = masked_run(notice.command, runners)
            if run is None:
                continue
            response = _unread_response(events, index, notice)
            if response is None:
                continue
            key = (response, notice.task_id, notice.output_file)
            if key in seen or not claims_pass(events[response].data.get("text")):
                continue
            seen.add(key)
            unread = (
                f"its output file {inert(notice.output_file)}"
                if notice.output_file
                else f"the output of task {inert(notice.task_id)}"
            )
            message = (
                f"Claims a pass after the task notification at event {index + 1} reported "
                f"exit code 0 for {_describe(run)}, without reading {unread} after the "
                f"notice. That exit code is {_owner(run)}, so it does not show the tests passed."
            )
            if response == last_response:
                message += " This is the session's last assistant response."
            results.append(LintResult(
                rule="unread-pass-claim", level=level, message=message,
                line_start=response + 1,
            ))
    return results


def _unread_response(events: Sequence[TraceEvent], notice_index: int, notice: Notice) -> int | None:
    """Return the first assistant response after a notice, unless the output was read first."""
    for index in range(notice_index + 1, len(events)):
        event = events[index]
        if event.event_type == EventType.TOOL_CALL and reads_output(event, notice):
            return None
        if event.event_type == EventType.ASSISTANT_RESPONSE:
            return index
    return None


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
    "shell_script",
]
