"""Derive bounded verification labels while the original events are still local."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Sequence

from .check_selection import Selection, SelectionReader, ran_no_tests
from .event_data import event_arguments
from .health import tool_evidence_for
from .models import EventType, TraceEvent
from .opencode_shell import shell_evidence
from .runner_summary import NoPass, output_text, summary_evidence
from .session_outcome import tool_result_status
from .session_paths import command_text, runs_command
from .shell_split import has_quoted_operator, simple_commands
from .validation_commands import ShellShape, segment_label, shell_shape, strip_prefixes


# A successful request for help, discovery or compilation can run zero tests.
_INSPECT_FLAGS = frozenset({
    "--help", "-h", "--version", "--collect-only", "--co", "--fixtures", "--fixtures-per-test",
    "--setup-only", "--setup-plan", "--list", "--list-tests", "--listtests", "--showconfig",
    "--dry-run", "--no-run", "--show-files", "--show-settings",
})


def _inspection(label: str, words: tuple[str, ...]) -> bool:
    args = strip_prefixes(words)
    flags = {arg.partition("=")[0].lower() for arg in args}
    if not _INSPECT_FLAGS.isdisjoint(flags) or "-V" in args:
        return True
    if label == "pytest":
        return not {"--collectonly", "--markers", "--funcargs", "--setuponly", "--setupplan"}.isdisjoint(flags)
    if label == "tsc":
        return not {"-v", "--init", "--listfilesonly", "--all"}.isdisjoint(flags)
    if label == "nox":
        return not {"-l", "--list-sessions"}.isdisjoint(flags)
    if label == "tox":
        return (len(args) > 1 and args[1] in {"list", "config", "c", "devenv"}) or not {
            "-l", "--listenvs", "--showconfig", "--notest",
        }.isdisjoint(flags)
    if label in ("mvn test", "mvn verify"):
        return any(arg.lower() in ("-dskiptests", "-dskiptests=true", "-dmaven.test.skip", "-dmaven.test.skip=true")
                   for arg in args)
    if label == "golangci-lint":
        return args[1:2] != ["run"]
    if label == "swift test":
        return args[2:3] == ["list"]
    if label == "jest":
        return "--clearcache" in flags
    if label == "go test":
        return not {"-list", "-test.list", "-c", "-n"}.isdisjoint(flags)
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


def _empty_go_test(result: TraceEvent) -> bool:
    """An empty package in a multi-package run need not describe the rest."""
    markers = ("[no test files]", "[no tests to run]")
    text = output_text(result)
    # A lone go test -json event can look like a provider wrapper.
    if text is None and isinstance(raw := result.data.get("result"), str):
        text = raw
    lines = (text or "").splitlines()
    skipped_package = False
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
        message = row.get("Output")
        if not row.get("Test") and (row.get("Action") == "skip" or (
            row.get("Action") == "output" and isinstance(message, str) and message.rstrip().endswith(markers)
        )):
            skipped_package = True
    if skipped_package:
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
        return bool(re.search(r"(?im)^no test(?:s| files) found(?:,|$)", output_text(result) or ""))
    return False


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
    for index, event in enumerate(events):
        if event.event_type == EventType.SESSION_START:
            previous.clear()
            reader = SelectionReader(event.session_id, "")
            reader.start(event)
        if not runs_command(event):
            continue
        command = command_text(event)
        selected = reader.read(event, command, for_verification=True)
        shape = shell_shape(command)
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
        if (not link or link.outcome != "recorded_result" or not link.outcome_event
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
        run = _Run(seqs[index], end, invocation, selected.get(label) if invocation else None)
        outcome, source = "unknown", "none"
        if link.reply == "recorded" and not result.redacted:
            outcome, source = _outcome(shape, label, result, summary_only=summary_only)
        if summary_only and source != "runner_summary":
            continue
        previous[label] = run
        facts[end] = {
            "kind": kind, "outcome": outcome, "source": source, "reply": link.reply,
            "prior_seq": prior.call_seq if prior else 0,
            "invocation": _compare(prior.invocation, run.invocation) if prior else "unknown",
            "selection": _compare(prior.selection, run.selection) if prior else "unknown",
        }
    return facts
