"""Derive bounded verification labels while the original events are still local."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Sequence

from .check_selection import Selection, SelectionReader, ran_no_tests
from .coverage_report import is_test_path
from .event_data import event_arguments
from .file_writes import written_paths
from .health import reply_state, tool_evidence_for
from .models import EventType, TraceEvent
from .opencode_shell import shell_evidence
from .read_context import OUTPUT_COUNTS_KEY
from .runner_summary import NO_TESTS_FOUND_RE, NoPass, counted_outcome, output_text, summary_evidence
from .session_outcome import tool_result_status
from .session_paths import command_text, normalise_path, runs_command, session_cwd
from .shell_split import changed_paths, has_quoted_operator, simple_commands
from .validation_commands import ShellShape, run_shape, segment_label, strip_prefixes


# A successful request for help, discovery or compilation can run zero tests,
# and a check told to exit zero cannot fail.
_INSPECT_FLAGS = frozenset({
    "--help", "-h", "--version", "--collect-only", "--co", "--fixtures", "--fixtures-per-test",
    "--setup-only", "--setup-plan", "--list", "--list-tests", "--listtests", "--showconfig",
    "--dry-run", "--no-run", "--show-files", "--show-settings", "--exit-zero",
})


def _inspection(label: str, words: tuple[str, ...]) -> bool:
    args = strip_prefixes(words)
    flags = {arg.partition("=")[0].lower() for arg in args}
    maven = label in ("mvn test", "mvn verify")
    # Maven's -V prints its version and goes on to build.
    if not _INSPECT_FLAGS.isdisjoint(flags) or ("-V" in args and not maven):
        return True
    if label == "pytest":
        return not {"--collectonly", "--markers", "--funcargs", "--setuponly", "--setupplan"}.isdisjoint(flags)
    if label == "tsc":
        return not {"-v", "--init", "--listfilesonly", "--all"}.isdisjoint(flags)
    if label == "nox":
        return not {"-l", "--list-sessions"}.isdisjoint(flags)
    if label == "tox":
        return (len(args) > 1 and args[1] in {"list", "config", "c", "devenv"}) or not {
            "-l", "-a", "--listenvs", "--listenvs-all", "--showconfig", "--notest",
        }.isdisjoint(flags)
    if maven:
        return "-v" in args or any(arg.lower() in (
            "-dskiptests", "-dskiptests=true", "-dmaven.test.skip", "-dmaven.test.skip=true",
            "-dmaven.test.skip.exec", "-dmaven.test.skip.exec=true",
        ) for arg in args)
    if label == "golangci-lint":
        return args[1:2] != ["run"]
    if label == "swift test":
        return args[2:3] == ["list"]
    if label == "jest":
        return not {"--clearcache", "--init"}.isdisjoint(flags)
    if label == "eslint":
        return not {"--print-config", "--init", "--env-info"}.isdisjoint(flags)
    if label == "gradle test":
        return "-m" in flags
    if label == "go test":
        # Go flags are case sensitive: -C changes directory and still runs.
        return not {"-list", "-test.list", "-c", "-n"}.isdisjoint(arg.partition("=")[0] for arg in args)
    if label in ("make test", "make check", "make lint"):
        return not {"-n", "--just-print", "--recon"}.isdisjoint(flags)
    if label == "ruff":
        return len(args) < 2 or args[1] != "check"
    if label == "cargo nextest":
        return len(args) < 3 or args[2] != "run"
    return label == "vitest" and "list" in args[1:]


@dataclass(frozen=True)
class _Run:
    call_seq: int
    result_index: int
    invocation: tuple[str, ...] | None
    selection: Selection | None
    # The directory the runner ran in, and what it ran under (see _setup).
    place: str | None
    setup: tuple | None
    # How many calls changed shell state before and after this one, or None
    # for a call that names its directory and so starts its own shell.
    shell: tuple[int, int] | None
    # How many calls changed a test file before and after this one.
    test_edits: tuple[int, int]


# A failed call is an error event; health reports no reply for one.
_LINKED = frozenset({"recorded_result", "recorded_error"})


def _stable_id(value: str) -> bool:
    return bool(value and value == value.strip() and value != "[OMITTED]" and len(value.encode()) <= 128)


def _compare(left: object, right: object) -> str:
    if left is None or right is None:
        return "unknown"
    return "same" if left == right else "different"


def _invocation(command: str, label: str) -> tuple[str, ...] | None:
    """Identify one literal runner, independent of how the shell displays its output.

    ShellShape keeps file descriptor numbers and rejects multiline exit
    attribution. Neither decides which words are arguments to the runner.
    """
    match = None
    for words, separator in simple_commands(command) or ():
        # A clobber redirect (>|) can look like a pipeline and hide later arguments.
        if ">" in separator or "<" in separator:
            return None
        if (segment_label(words) or ("",))[0] != label:
            # An unrecognized wrapper, interpreter flag or versioned Python
            # can launch a second test. Do not isolate just the visible run.
            if label in ("pytest", "unittest") and any(
                word.rsplit("/", 1)[-1] in ("pytest", "py.test", "-mpytest", "-munittest")
                or (word == "unittest" and i > 0 and words[i - 1] == "-m")
                for i, word in enumerate(words)
            ):
                return None
            continue
        if match is not None or any(word.startswith("~") or any(c in word for c in "$`*?[]{}") for word in words):
            return None
        match = tuple(words)
    return match


# Builtins that change the variables, aliases or command lookup a later runner inherits.
_SHELL_STATE = frozenset({
    "export", "unset", "source", ".", "declare", "typeset", "eval", "readonly", "local", "read",
    "mapfile", "readarray", "let", "alias", "hash", "shopt", "enable",
})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _sets_state(words: tuple[str, ...]) -> bool:
    """True for a bare assignment or a builtin above, also after ``command``, ``builtin``, ``time`` or an assignment."""
    rest = list(words)
    while rest and (_ASSIGNMENT.match(rest[0]) or rest[0] in ("command", "builtin", "time")):
        rest.pop(0)
    if not rest:
        return bool(words) and all(_ASSIGNMENT.match(word) for word in words)
    # printf -v NAME and printf -vNAME both assign.
    return rest[0] in _SHELL_STATE or (rest[0] == "printf" and any(word.startswith("-v") for word in rest[1:]))


# One of those where a command can start, in a call the parser does not split,
# such as an if, a loop or a case arm, or a function definition.
_STATE_WORD = re.compile(
    r"(?:^|[;&|(){\n!]|\b(?:then|do|else|elif|time|command|builtin)\b)\s*(?:[A-Za-z_][A-Za-z0-9_]*="
    r"|(?:" + "|".join(re.escape(word) for word in sorted(_SHELL_STATE)) + r"|printf\s+-v)(?=[\s;&|)]|$))"
    r"|\bfunction\s|\(\s*\)\s*[{(]"
)


def _changes_shell(command: str) -> bool:
    """True when a shell that keeps its variables between calls can keep a change from this call."""
    commands = simple_commands(command)
    if commands is None:
        return _STATE_WORD.search(command) is not None
    return any(_sets_state(tuple(words)) for words, _ in commands)


def _setup(command: str, label: str) -> tuple | None:
    """Return what the runner runs under, or None when that is not literal.

    That is each other command of the call that sets variables or loads a file
    into the shell, such as ``export`` or ``source``, then the other commands
    before the runner except ``cd``, such as a shell function that activates
    an environment, then the assignments, wrappers and program in front of the
    runner's arguments, such as ``uv run``, ``.venv/bin/pytest`` or
    ``python3 -m``. A variable or another environment can decide which tests
    a runner collects or skips.
    """
    commands = [tuple(words) for words, _ in simple_commands(command) or ()]
    runners = [n for n, words in enumerate(commands) if (segment_label(words) or ("",))[0] == label]
    if len(runners) != 1:
        return None
    state = tuple(words for n, words in enumerate(commands) if n != runners[0] and _sets_state(words))
    # The place covers cd. Any other earlier command must match, as conda activate must.
    earlier = tuple(words for words in commands[:runners[0]] if words[0] != "cd" and not _sets_state(words))
    if any(word.startswith("~") or any(c in word for c in "$`*?[]{}")
           for words in state + earlier for word in words):
        return None
    words = commands[runners[0]]
    rest = strip_prefixes(words)
    # The program: pytest, python -m pytest and .venv/bin/pytest can each
    # start another interpreter with other plugins.
    return state, earlier, (*words[:len(words) - len(rest)], *rest[:1])


def _same_shell(prior: _Run, run: _Run) -> bool:
    # A call that starts its own shell keeps nothing from earlier calls.
    # Otherwise no call between the two may change variables that a shell can keep.
    if run.shell is None:
        return True
    return prior.shell is not None and run.shell[0] == prior.shell[1]


def _edits_test(event: TraceEvent, cwd: str) -> bool:
    """True when a call visibly writes, moves or removes a test file."""
    paths = written_paths(event)
    if not paths and runs_command(event):
        for change in changed_paths(command_text(event)):
            if change.removed:
                # A removed folder takes its files with it.
                paths += [change.path, f"{change.path}/_"]
            else:
                # A shell also saves logs under tests/, but a fixture or an expected output is part of the test.
                paths += [path for path in (change.path, change.inside) if path and not path.endswith(".log")]
    return any(is_test_path(normalise_path(path, cwd)) for path in paths)


def _compare_invocation(prior: _Run, run: _Run) -> str:
    """Compare the runner's own words, but call them the same only where and as they ran."""
    if prior.place is None or run.place is None:
        return "unknown"
    words = _compare(prior.invocation, run.invocation)
    if words == "same" and (prior.place != run.place or prior.setup is None or prior.setup != run.setup
                            or not _same_shell(prior, run)):
        return "unknown"
    return words


def _compare_selection(prior: _Run, run: _Run) -> str:
    # A selection compares only under the same assignments, wrappers and
    # earlier commands, and only when no command, such as export or source,
    # can change them in either call or between the two.
    if prior.setup is None or prior.setup != run.setup or prior.setup[0] or not _same_shell(prior, run):
        return "unknown"
    selection = _compare(prior.selection, run.selection)
    # The same names do not select the same tests once a test file changed.
    if selection == "same" and prior.test_edits[0] != run.test_edits[1]:
        return "unknown"
    return selection


def _empty_go_test(result: TraceEvent) -> bool:
    """An empty package in a multi-package run need not describe the rest.

    With -json, every test that passed has its own pass row, also when
    the result is cached, so rows without one mean that no test passed.
    A package whose tests were all skipped still ends with a pass row.
    """
    markers = ("[no test files]", "[no tests to run]")
    text = output_text(result)
    # A lone go test -json event can look like a provider wrapper.
    if text is None and isinstance(raw := result.data.get("result"), str):
        text = raw
    lines = (text or "").splitlines()
    json_rows = False
    for line in lines:
        if not line.startswith("{") or '"Action"' not in line:
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or not row.get("Package"):
            continue
        if row.get("Action") == "pass" and row.get("Test"):
            return False
        json_rows = True
    if json_rows:
        return True
    if not any(line.rstrip().endswith(markers) for line in lines):
        return False
    return not any(
        line.startswith(("ok ", "ok\t")) and not line.rstrip().endswith(markers)
        for line in lines
    )


def _empty_run(label: str, result: TraceEvent) -> bool:
    if label == "go test":
        return _empty_go_test(result)
    if label == "cargo test":
        counts = re.findall(r"(?m)^test result: ok\. (\d+) passed;", output_text(result) or "")
        return bool(counts) and all(n == "0" for n in counts)
    if label in ("jest", "vitest", "npm test", "pnpm test", "yarn test"):
        # Also "No tests found related to files changed since last commit."
        return bool(NO_TESTS_FOUND_RE.search(output_text(result) or ""))
    if label == "rspec":
        # "0 examples, 0 failures", or every example pending.
        found = re.search(r"(?m)^(\d+) examples?, 0 failures(?:, (\d+) pending)?\s*$", output_text(result) or "")
        return bool(found) and found.group(1) == (found.group(2) or "0")
    pattern = {"mocha": r"^\s*0 passing\b", "deno test": r"^ok \| 0 passed \|", "bun test": r"^\s*0 pass$"}.get(label)
    return bool(pattern and re.search(f"(?m){pattern}", output_text(result) or ""))


def _outcome(shape: ShellShape, label: str, result: TraceEvent, *, summary_only: bool) -> tuple[str, str]:
    status, code, reason = tool_result_status(result, read_exit_text=True)
    if reason == "conflicting status":
        return "unknown", "conflict"
    if status == "unknown" and reason != "no exit status":
        return "unknown", "none"
    if status == "passed" and _empty_run(label, result):
        return "unknown", "none"
    summary = summary_evidence([label], result).get(label)
    if isinstance(summary, NoPass) or ran_no_tests(label, code if shape.single else None, result):
        return "unknown", "none"
    # A pipeline's status belongs to the pipeline, and any part of an &&
    # chain can fail. Do not attribute a wrapper's success flag to a test.
    owns_code = shape.single or (shape.and_chain and code == 0)
    if owns_code and status != "unknown" and summary and summary != status:
        return "unknown", "conflict"
    if owns_code and code is not None and not summary_only:
        return status, "exit_code"
    if summary:
        return summary, "runner_summary"
    return "unknown", "none"


def _cut_outcome(shape: ShellShape, label: str, result: TraceEvent, *, summary_only: bool) -> tuple[str, str]:
    """Return the outcome and source for a reply that a hook cut (ADR-0019)."""
    # A command can print an exit line of its own, so only the tool's report makes a cut reply a failure.
    reported = tool_result_status(result, read_exit_text=False)[0] == "failed"
    status, code, reason = tool_result_status(result, read_exit_text=True)
    # The hook counts only a result, so counts on an error are not its own.
    saved = result.data.get(OUTPUT_COUNTS_KEY) if result.event_type == EventType.TOOL_RESULT else None
    counted = counted_outcome(label, saved)
    if counted and (status != "unknown" or reason == "no exit status"):
        if status != "unknown" and status != counted and (shape.single or (shape.and_chain and code == 0)):
            return "unknown", "conflict"
        owns_failure = reported and shape.single and code is not None and not summary_only
        return counted, "exit_code" if owns_failure else "runner_summary"
    if result.redacted:
        return "unknown", "none"
    outcome, source = _outcome(shape, label, result, summary_only=summary_only)
    # Without counts, a cut reply can hide that no test ran, so it never shows a pass.
    if (outcome, source) != ("failed", "exit_code") or not reported:
        return "unknown", "none"
    return outcome, source


def verification_for(events: Sequence[TraceEvent], seqs: Sequence[int]) -> dict[int, dict]:
    """Return facts by result index. Comparisons refer to physical call lines.

    Inspect a fixed session prefix. No command is run, and no string from
    the recording is part of the returned labels.
    """
    if not events:
        return {}
    ids = Counter(event.event_id for event in events)
    links = {row.call_event - 1: row for row in tool_evidence_for(events)}
    background = shell_evidence(events)
    reader = SelectionReader(events[0].session_id, "")
    previous: dict[str, _Run] = {}
    facts = {}
    changes = edits = 0
    cwd = session_cwd(events)
    for index, event in enumerate(events):
        if event.event_type == EventType.SESSION_START:
            previous.clear()
            reader = SelectionReader(event.session_id, "")
            reader.start(event)
        test_edits = (edits, edits + _edits_test(event, cwd))
        edits = test_edits[1]
        if not runs_command(event):
            continue
        command = command_text(event)
        selected = reader.read(event, command, for_verification=True)
        # A terminal that stays open keeps exported variables and aliases
        # between calls, as it keeps a cd.
        shell = None
        if not reader.named_directory:
            shell = (changes, changes + _changes_shell(command))
            changes = shell[1]
        shape = run_shape(command)
        runs = [(words, runner) for words in shape.segments if (runner := segment_label(words))]
        if not runs:
            continue
        # A test and a linter can share a shell. Report only the test,
        # and only if it has a unique runner summary of its own.
        summary_only = len(runs) > 1
        if summary_only:
            for _, (name, kind) in runs:
                if kind != "test":
                    previous.pop(name, None)
            runs = [(words, runner) for words, runner in runs if runner[1] == "test"]
            if len(runs) != 1:
                for _, (name, _) in runs:
                    previous.pop(name, None)
                continue
        words, (label, kind) = runs[0]
        prior = previous.pop(label, None)
        args = event_arguments(event)
        recorded = args.get("command") or args.get("cmd") or event.data.get("command")
        link = links.get(index)
        if (not link or link.outcome not in _LINKED or not link.outcome_event
                or not isinstance(recorded, str) or has_quoted_operator(command) or _inspection(label, words)
                or kind not in ("test", "check") or event.redacted or event.data.get("input_truncated")
                or event.data.get("capture") == "metadata-only" or index in background):
            continue
        end = link.outcome_event - 1
        result = events[end]
        if (end <= index or not _stable_id(event.event_id) or not _stable_id(result.event_id)
                or result.parent_id != event.event_id or ids[event.event_id] != 1 or ids[result.event_id] != 1):
            continue
        if prior and prior.result_index >= index:
            prior = None
        invocation = _invocation(command, label)
        run = _Run(seqs[index], end, invocation, selected.get(label) if invocation else None,
                   reader.ran_in.get(label), _setup(command, label), shell, test_edits)
        reply = link.reply or reply_state(result)
        outcome, source = "unknown", "none"
        if reply == "truncated":
            outcome, source = _cut_outcome(shape, label, result, summary_only=summary_only)
        elif reply == "recorded" and not result.redacted:
            outcome, source = _outcome(shape, label, result, summary_only=summary_only)
        if summary_only and source != "runner_summary":
            continue
        previous[label] = run
        facts[end] = {
            "kind": kind, "outcome": outcome, "source": source, "reply": reply,
            "prior_seq": prior.call_seq if prior else 0,
            "invocation": _compare_invocation(prior, run) if prior else "unknown",
            "selection": _compare_selection(prior, run) if prior else "unknown",
        }
    return facts
