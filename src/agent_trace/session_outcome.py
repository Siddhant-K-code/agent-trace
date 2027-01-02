"""How a session's tool operations and the session itself ended.

:func:`behavior_analysis` counts failed, retried and recovered tool
operations, and :func:`recorded_session_status` reads the recorded end state.
Evidence packets, assignment bundles and the OTLP root span read them from
here, so they agree on what a session did. The eval gate's ``session_status``
scorer applies the same :func:`session_end_status` rules.

This module stays independent of the exporters and review so they can
share the same interpretation of recorded tool results.
"""

from __future__ import annotations

import ast
import json
import math
import re
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Mapping, Sequence

from .assertion_changes import check_assertion_change, recorded_update
from .correlation import correlate_tool_events
from .event_data import MAX_ARGUMENT_CHARS, event_arguments, is_edit, is_redacted, parent_id_of
from .models import EventType, TraceEvent, usable_number
from .runner_summary import (
    RETRY_RUNNERS,
    _ANSI_RE,
    NoPass,
    comparable_count,
    output_text,
    parse_summary,
    summary_evidence,
)
from .session_paths import command_text, is_shell_call, session_cwd
from .validation_commands import run_shape, segment_label, shell_shape

_COMMAND_KEYS = ("command", "cmd", "argv")
_PATH_KEYS = ("file_path", "path", "file", "uri", "cwd", "workdir")
_EXIT_FIELD = r"exit[ _]code(?:[ \t]*[:=][ \t]*|[ \t]+)(-?[0-9]+)"
_EXIT_LINE_RE = re.compile(
    rf"(?:Exited with |Command failed with )?{_EXIT_FIELD}(?: then {_EXIT_FIELD})?"
    r"|(?:Process |Command )?exited with code[ \t]+(-?[0-9]+)"
    r"|<shellId:[ \t]*[0-9]+ completed with exit code (-?[0-9]+)>",
    re.IGNORECASE,
)
_FAILURE_STATUSES = frozenset({"error", "failed", "failure", "cancelled", "timeout"})

SESSION_END_REASON_KEYS = ("reason", "stop_reason", "termination_reason")
_COMPLETED_STATUSES = frozenset({"completed", "complete", "success", "succeeded"})
_TIMEOUT_STATUSES = frozenset({"timeout", "timed_out"})
_TERMINATED_STATUSES = frozenset({
    "killed", "cancelled", "canceled", "interrupted", "terminated",
    "failed", "failure", "aborted", "error",
})
_TIMEOUT_REASON_WORDS = ("timeout", "timed out")
_TERMINATED_REASON_WORDS = ("kill", "cancel", "interrupt", "terminate", "abort", "error")


@dataclass(frozen=True)
class BehaviorSummary:
    """Value-free failure, retry, and recovery facts."""

    failure_event_count: int
    failed_operation_count: int
    retry_count: int
    recovery_attempt_count: int
    recovered_operation_count: int
    unresolved_failed_operation_count: int
    orphan_outcome_count: int
    ambiguous_outcome_count: int
    duplicate_call_id_event_count: int
    unobserved_operation_count: int

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True)
class OperationState:
    ref: str
    attempt: int
    retry: bool
    recovery_attempt: bool


@dataclass(frozen=True)
class BehaviorAnalysis:
    summary: BehaviorSummary
    calls: dict[int, OperationState]
    outcomes: dict[int, tuple[int, str]]
    unresolved_failures: tuple[int, ...] = ()
    """Positions of the failed outcomes of unresolved operations after their
    last success, in order."""
    skipped_tests: dict[int, dict[str, int]] = field(default_factory=dict)
    """Result index to runner and count, only for all-skipped or empty runs."""


def _first_value(data: Mapping[str, Any], keys: Sequence[str]) -> object:
    for key in keys:
        if key in data:
            return data[key]
    return None


def _tool_signature(event: TraceEvent) -> bytes:
    data = event.data
    arguments = data.get("arguments")
    signature = {
        "tool_name": data.get("tool_name", data.get("name", "")),
        "arguments": arguments if isinstance(arguments, Mapping) else arguments,
        "command": _first_value(data, _COMMAND_KEYS),
        "path": _first_value(data, _PATH_KEYS),
    }
    try:
        return json.dumps(
            signature,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        # NaN, an infinity, a lone surrogate or keys that do not sort have no
        # canonical JSON. Equal values still give equal text here.
        return repr(signature).encode("utf-8", "surrogatepass")


def recorded_exit_code(value: object) -> int | None:
    """Read a whole-number exit code without forwarding arbitrary text."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        try:
            return int(value.strip())
        except ValueError:  # More digits than Python permits.
            return None
    return None


def _shell_fields(text: str) -> Mapping[str, Any] | None:
    """Read top-level scalars from a shell object. Repeated keys are ambiguous."""
    text = text.strip()
    if not text.startswith("{"):
        return {}
    try:
        # Keep pairs until the outer object has been checked for duplicates.
        pairs = json.loads(text, object_pairs_hook=tuple)
    except (ValueError, RecursionError, MemoryError):
        # Older hooks stored the Python repr. Bound it like parse_mapping.
        if len(text) > MAX_ARGUMENT_CHARS:
            return {}
        try:
            node = ast.parse(text, mode="eval").body
            if not isinstance(node, ast.Dict):
                return {}
            fields = ast.literal_eval(node)
        except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError):
            return {}
        return fields if len(fields) == len(node.keys) else None
    fields = dict(pairs)
    return fields if len(fields) == len(pairs) else None


def tool_result_status(event: TraceEvent, *, read_exit_text: bool = True) -> tuple[str, int | None, str]:
    """Read one terminal outcome. Return ``(outcome, exit_code, reason)``.

    A pass requires a zero exit code or a true success flag. A failure
    status, error event or ``is_error: true`` also signals failure. Missing
    or contradictory signals give ``unknown``. Only command results may
    carry an exit code in their text, such as Copilot's shell footer.
    """
    data = event.data
    if data.get("background_shell") is True:
        if data.get("provider") == "opencode":
            return "unknown", None, "background shell launch acknowledged"
        return "unknown", None, "no exit code recorded"
    sources = [data]
    code = recorded_exit_code(data.get("exit_code"))
    codes = set() if code is None else {code}
    ambiguous_zero = False
    if read_exit_text:
        for key in ("result", "error"):
            text = data.get(key)
            if not isinstance(text, str):
                continue
            # Hooks can store an object as JSON or its older Python repr.
            # Never search its output or an arbitrary sentence for a code.
            obj = _shell_fields(text)
            if obj is None:
                return "unknown", None, "conflicting status"
            if obj:
                parsed = recorded_exit_code(obj.get("exit_code"))
                if parsed is not None:
                    codes.add(parsed)
                    sources.append(obj)
                continue
            # A test can print "exit code 0" anywhere in its output. Only
            # inspect a status line at the edge of the provider response.
            lines = text.strip().splitlines()
            if not lines:
                continue
            edges = (0, -1) if len(lines) > 1 else (-1,)
            for index in edges:
                match = _EXIT_LINE_RE.fullmatch(lines[index].strip())
                if not match:
                    continue
                for value in match.groups():
                    if value is None:
                        continue
                    parsed = recorded_exit_code(value)
                    if parsed is None:
                        return "unknown", None, "invalid exit code"
                    if index == 0 and parsed == 0 and not lines[1].strip().startswith(("Output:", "Wall time:")):
                        # A bare leading zero can contradict an error,
                        # but cannot prove a pass without a shell header.
                        ambiguous_zero = True
                    else:
                        codes.add(parsed)
    passed = 0 in codes
    failed = event.event_type == EventType.ERROR or any(code != 0 for code in codes)
    for fields in sources:
        status = fields.get("status")
        if fields.get("is_error") is True or (
            isinstance(status, str) and status.strip().lower() in _FAILURE_STATUSES
        ):
            failed = True
        for key in ("success", "ok"):
            flag = fields.get(key)
            if flag is True:
                passed = True
            elif flag is False:
                failed = True
    if len(codes) > 1 or (failed and (passed or ambiguous_zero)):
        return "unknown", None, "conflicting status"
    code = next(iter(codes)) if codes else None
    if failed:
        return "failed", code, ""
    if passed:
        return "passed", code, ""
    return "unknown", None, "no exit status"


def tool_outcome(event: TraceEvent, call: TraceEvent | None = None) -> str:
    """Classify a tool step without treating the presence of output as a pass."""
    return _tool_evidence(event, call)[0]


_FIXED_TEST_FLAGS = frozenset({
    "-m", "-s", "-v", "-vv", "-q", "-qq", "--quiet", "--verbose", "--runInBand", "--run",
})
_ACTOR = ("context_stream", "agent_id", "source_agent_id", "is_sidechain", "mcp_server_name")
_RETRY_SCOPE = (
    "tool_name", "arguments", "tool_input", *_COMMAND_KEYS, *_PATH_KEYS, "working_directory",
    "working_dir", "workingDirectory", "directory", "env", "environment", "shell",
    *_ACTOR,
)


def _comparable_runner(command: str) -> str | None:
    """A literal invocation. In particular, --lf and --onlyChanged can
    select different tests even when the command text is identical.
    """
    if not re.fullmatch(r"[\w./:= -]+", command) or "..." in command:
        return None
    if re.fullmatch(r"go test -json(?: [\w.][\w./-]*)?", command):
        return "go test"
    shape = shell_shape(command)
    if not shape.single:
        return None
    tokens = shape.segments[0]
    label = segment_label(tokens)
    if not label or label[0] not in RETRY_RUNNERS:
        return None
    flags = _FIXED_TEST_FLAGS
    if label[0] == "bun test":
        flags = frozenset({"--pass-with-no-tests"})
    elif label[0] == "vitest" and any(t in {"related", "watch", "dev"} for t in tokens):
        return None
    elif label[0] == "pytest":
        # Measuring coverage does not select tests. The summary parser
        # separately excludes a failed coverage threshold.
        flags = flags | {"--cov", "--tb=short"}
    if any((token.startswith("-") or "=" in token) and token not in flags for token in tokens):
        return None
    return label[0]


def _retry_result_matches(call: TraceEvent, result: TraceEvent) -> bool:
    return (
        call.session_id == result.session_id and call.tenant_id == result.tenant_id
        and all(result.data[k] == call.data.get(k) for k in (*_ACTOR, "tool_name") if k in result.data)
        and not any(result.data.get(k) for k in ("truncated", "input_truncated", "output_truncated", "content_omitted"))
    )


def _retry_failure(event: TraceEvent) -> TraceEvent | None:
    """Read imported and hooked failures only after the status check.

    Hooks cut errors to exactly 500 characters, keeping the start and the
    end. A complete summary in a cut error could be followed by a second,
    unrecorded run.
    """
    if event.event_type != EventType.ERROR:
        return event
    text = event.data.get("error")
    if not isinstance(text, str) or len(text) == 500 or any(
        k in event.data for k in ("result", "output", "content_preview", "stdout", "stderr")
    ):
        return None
    return replace(event, event_type=EventType.TOOL_RESULT, data={**event.data, "result": text})


def _assertion_edit(
    events: Sequence[TraceEvent], results: Mapping[int, int], first: int, retry: int,
    runner: str, cwd: str, before: TraceEvent,
) -> str | None:
    """Require a single confirmed edit entirely between the two commands."""
    edits = [i for i in range(first + 1, results[retry]) if is_edit(events[i])]
    if len(edits) != 1 or not results[first] < edits[0] < results.get(edits[0], -1) < retry:
        return None
    edit, result = events[edits[0]], events[results[edits[0]]]
    call = events[first]
    if any(edit.data.get(k) != call.data.get(k) for k in _ACTOR):
        return None
    after = events[results[retry]]
    if (edit.session_id != call.session_id or edit.tenant_id != call.tenant_id
            or not _retry_result_matches(edit, result) or is_redacted(edit) or is_redacted(result)):
        return None
    times = [usable_number(e.timestamp) for e in (before, edit, result, events[retry])]
    if None in times or times != sorted(times):
        return None
    # A success flag on a pending or declined edit does not establish completion.
    if "status" in result.data:
        state = result.data["status"]
        if not isinstance(state, str) or state.strip().lower() not in _COMPLETED_STATUSES:
            return None
    status, _, reason = tool_result_status(result, read_exit_text=False)
    if result.event_type != EventType.TOOL_RESULT or (status != "passed" and reason != "no exit status"):
        return None
    line = None
    if runner == "pytest" and edit.data.get("tool_name") == "apply_patch" and event_arguments(edit).get("command"):
        # SessionEnd can link an unnumbered Codex hook patch to the native
        # FileChange. Never follow a path from a stored trace during review.
        for i in range(results[retry] + 1, len(events)):
            end = events[i]
            if end.event_type == EventType.SESSION_START:
                break
            if end.event_type == EventType.SESSION_END:
                locations = end.data.get("codex_patch_lines")
                if (end.session_id == edit.session_id and end.tenant_id == edit.tenant_id and not is_redacted(end)
                        and not any(end.data.get(k) for k in ("content_omitted", "truncated", "output_truncated"))
                        and isinstance(locations, Mapping) and isinstance(edit.event_id, str)):
                    line = locations.get(edit.event_id)
                break
    update = recorded_update(edit, result, status == "passed", codex_line=line)
    if not update:
        return None
    for event in (call, edit):
        for data in (event.data, event_arguments(event)):
            for key in ("cwd", "workdir", "working_directory", "working_dir", "workingDirectory", "directory"):
                if data.get(key) and data[key] != cwd:
                    return None
    failed, passed = output_text(before), output_text(after)
    if not failed or not passed:
        return None
    return check_assertion_change(runner, failed, passed, *update, cwd)


def _same_bash_arguments(prior: TraceEvent, call: TraceEvent) -> bool:
    """Claude Code describes a retry differently even when it runs the same command."""
    arguments = []
    for event in (prior, call):
        args = event.data.get("arguments")
        if (event.data.get("tool_name") != "Bash" or not isinstance(args, dict)
                or not isinstance(args.get("command"), str) or not isinstance(args.get("description", ""), str)):
            return False
        arguments.append({key: value for key, value in args.items() if key != "description"})
    return arguments[0] == arguments[1]


def _pytest_hook_outcome(event: TraceEvent, status: tuple[str, int | None, str], expected: str) -> bool:
    """Accept only complete Bash output when either hook omits the exit code."""
    data = event.data
    outcome, code, reason = status
    if outcome != expected and reason != "no exit status":
        return False
    if code is not None and code != (1 if expected == "failed" else 0):
        return False
    if "exit_code" in data and (code is None or recorded_exit_code(data["exit_code"]) != code):
        return False
    text = data.get("result")
    if event.event_type != EventType.TOOL_RESULT or not isinstance(text, str):
        return False
    # Only the hook envelope may lack status. Never reinterpret malformed
    # status fields, background acknowledgements or a second output channel.
    allowed = {"result", "tool_name", "tool_use_id", "turn_id", "permission_mode", "exit_code", *_ACTOR}
    if expected == "failed" and data.get("error") == text:
        allowed.add("error")  # _retry_failure projected the error as a result.
    if data.keys() - allowed:
        return False
    if text.lstrip().startswith("{"):
        # Claude Code sends a shell object. Codex sends plain pytest output.
        obj = _shell_fields(text)
        if not obj or obj.keys() - {"stdout", "stderr", "interrupted", "isImage", "noOutputExpected"}:
            return False
        if (obj.get("interrupted") is not False or obj.get("isImage", False) is not False
                or obj.get("noOutputExpected", False) is not False or obj.get("stderr") != ""
                or not isinstance(obj.get("stdout"), str)):
            return False
    output = output_text(event)
    lines = _ANSI_RE.sub("", output or "").rstrip().splitlines()
    if lines and expected == "failed" and lines[0] == "Exit code 1":
        lines = lines[1:]
    if not lines or any(
        _EXIT_LINE_RE.match(line.strip())
        or line.strip().lower().startswith(("exit code", "exit_code", "process exited with code"))
        for line in lines
    ):
        return False
    # The assertion matcher separately verifies a single summary, matching
    # totals and the exact diagnostic. The summary here must be terminal.
    return parse_summary("pytest", lines[-1]) == expected


def retry_evidence(
    events: Sequence[TraceEvent], results: Mapping[int, int],
) -> dict[int, dict[str, Any]]:
    """Index advisory facts about passing retries by call position.

    Results map call to result indices from correlate_tool_events. Compare
    consecutive shell calls only. An intervening command could change
    the working directory or environment. Keep all inputs local.
    """
    facts: dict[int, dict[str, Any]] = {}
    cwd = ""
    previous: int | None = None
    for index, call in enumerate(events):
        if call.event_type in (EventType.SESSION_START, EventType.SESSION_END):
            previous = None
            # A resumed session can run the same tests in another checkout.
            cwd = session_cwd((call,))
            continue
        # Hooked apply_patch edits also have a command field.
        if not is_shell_call(call) or str(call.data.get("tool_name")).lower() == "apply_patch":
            continue
        first, previous = previous, index
        if first is None or first not in results or index not in results or results[first] >= index:
            continue
        before, after = events[results[first]], events[results[index]]
        prior = events[first]
        if call.session_id != prior.session_id or call.tenant_id != prior.tenant_id:
            continue
        if not _retry_result_matches(prior, before) or not _retry_result_matches(call, after):
            continue
        times = [usable_number(e.timestamp) for e in (prior, before, call, after)]
        if None in times or times != sorted(times):
            continue
        command = command_text(call)
        if not command or command != command_text(prior):
            continue
        args = event_arguments(call)
        if not isinstance(args.get("command") or args.get("cmd") or call.data.get("command"), str):
            # Joining argv with spaces can change which tests were selected.
            continue
        if any(
            is_redacted(event) or event.data.get("content_omitted")
            or event.data.get("truncated") or event.data.get("input_truncated") or event.data.get("output_truncated")
            for event in (prior, call)
        ):
            continue
        runner = _comparable_runner(command)
        if runner is None:
            continue
        differences = {key for key in _RETRY_SCOPE if call.data.get(key) != prior.data.get(key)}
        if differences and not (
            runner == "pytest" and differences == {"arguments"} and _same_bash_arguments(prior, call)
        ):
            continue
        # Even identical options can change the selected suite on retry
        # (for example, PYTEST_ADDOPTS=--lf).
        if runner == "pytest" and any(
            env and (not isinstance(env, Mapping) or env.get("PYTEST_ADDOPTS"))
            for source in (call.data, args)
            for env in (source.get("env"), source.get("environment"))
        ):
            continue
        red, green = tool_result_status(before), tool_result_status(after)
        explicit = red[0] == "failed" and green[0] == "passed"
        before = _retry_failure(before)
        if before is None:
            continue
        if explicit and not differences:
            initial = comparable_count(runner, before, "failed")
            retry = comparable_count(runner, after, "passed")
            if initial and retry and retry < initial < 10**15:
                facts[index] = {"retry_test_counts": {"before": initial, "after": retry}}
                continue
        elif not (
            runner == "pytest" and call.data.get("tool_name") == "Bash"
            and not any(source.get("run_in_background") for source in (prior.data, call.data, args))
            and _pytest_hook_outcome(before, red, "failed")
            and _pytest_hook_outcome(after, green, "passed")
        ):
            continue
        if runner in ("pytest", "go test"):
            change = _assertion_edit(events, results, first, index, runner, cwd, before)
            if change:
                facts[index] = {"assertion_change": change}
    return facts


def retry_test_counts(
    events: Sequence[TraceEvent], results: Mapping[int, int],
) -> dict[int, dict[str, int]]:
    """Only retries with a comparable drop in test count."""
    return {i: f["retry_test_counts"] for i, f in retry_evidence(events, results).items()
            if "retry_test_counts" in f}


def _tool_evidence(event: TraceEvent, call: TraceEvent | None) -> tuple[str, dict[str, int]]:
    # Unpaired errors can belong to a model request or the session itself.
    # Only a standalone named tool error has shell semantics without a call.
    if call is None and event.event_type == EventType.ERROR and (
        parent_id_of(event) or not event.data.get("tool_name")
    ):
        return "failed", {}
    shell = call is not None and is_shell_call(call)
    status, _, reason = tool_result_status(event, read_exit_text=shell)
    if shell and call is not None and (status == "passed" or reason == "no exit status"):
        shape = run_shape(command_text(call))
        labels = [label for label, _ in filter(None, map(segment_label, shape.segments))]
        skipped = {
            label: summary.skipped for label, summary in summary_evidence(labels, event).items()
            if isinstance(summary, NoPass)
        }
        if skipped:
            # Exit zero alone cannot establish recovery from a failed test run.
            return "unknown", skipped
    return ("succeeded" if status == "passed" else status), {}


def behavior_analysis(events: Sequence[TraceEvent]) -> BehaviorAnalysis:
    """Count failed, retried and recovered tool operations.

    An operation is a tool name with its arguments, command and path. An
    outcome belongs to a call only through :func:`correlate_tool_events`.
    A call that repeats an earlier call is a retry, and a recovery attempt
    when an earlier call of that operation failed. Outcomes are read in call
    order. Only a known success resolves a failure. A retry with unknown
    status counts as an attempt but leaves the previous known outcome intact.

    Event data must be objects and timestamps must be numbers.
    """
    failed_calls: set[int] = set()
    outcomes: dict[int, tuple[int, str]] = {}
    skipped_tests: dict[int, dict[str, int]] = {}
    correlation = correlate_tool_events(events)

    for index, call_index in correlation.outcome_calls.items():
        outcome, skipped = _tool_evidence(events[index], events[call_index])
        if skipped:
            skipped_tests[index] = skipped
        if outcome == "failed":
            failed_calls.add(call_index)
        outcomes[index] = (call_index, outcome)

    signatures: dict[bytes, tuple[str, list[int]]] = {}
    call_states: dict[int, OperationState] = {}
    recovery_refs: set[str] = set()
    recovered_refs: set[str] = set()

    for index, event in enumerate(events):
        if event.event_type != EventType.TOOL_CALL:
            continue
        signature = _tool_signature(event)
        if signature not in signatures:
            signatures[signature] = (f"operation-{len(signatures) + 1:03d}", [])
        ref, previous = signatures[signature]
        attempt = len(previous) + 1
        recovery_attempt = any(call_index in failed_calls for call_index in previous)
        if recovery_attempt:
            recovery_refs.add(ref)
        call_states[index] = OperationState(
            ref=ref,
            attempt=attempt,
            retry=attempt > 1,
            recovery_attempt=recovery_attempt,
        )
        previous.append(index)

    known_outcome = {
        call_index: index for index, (call_index, status) in outcomes.items() if status != "unknown"
    }
    unresolved_refs: set[str] = set()
    unresolved_indices: list[int] = []
    for ref, calls in signatures.values():
        observed = [
            (known_outcome[call_index], call_index in failed_calls)
            for call_index in calls
            if call_index in known_outcome
        ]
        if not any(failed for _, failed in observed):
            continue
        if not observed[-1][1]:
            recovered_refs.add(ref)
            continue
        unresolved_refs.add(ref)
        # Only the failures after the last success are still unresolved.
        for index, failed in reversed(observed):
            if not failed:
                break
            unresolved_indices.append(index)
    unresolved_failures = tuple(sorted(unresolved_indices))
    summary = BehaviorSummary(
        failure_event_count=sum(event.event_type == EventType.ERROR for event in events),
        failed_operation_count=len(failed_calls),
        retry_count=sum(state.retry for state in call_states.values()),
        recovery_attempt_count=len(recovery_refs),
        recovered_operation_count=len(recovered_refs),
        unresolved_failed_operation_count=len(unresolved_refs),
        orphan_outcome_count=correlation.quality["orphan_results"],
        ambiguous_outcome_count=sum(
            correlation.quality[key]
            for key in (
                "ambiguous_results",
                "ambiguous_tool_use_results",
                "multiple_results",
                "before_call_results",
            )
        ),
        duplicate_call_id_event_count=correlation.quality["duplicate_call_ids"],
        unobserved_operation_count=correlation.quality["missing_results"],
    )
    return BehaviorAnalysis(
        summary=summary,
        calls=call_states,
        outcomes=outcomes,
        skipped_tests=skipped_tests,
        unresolved_failures=unresolved_failures,
    )


def final_session_end_index(event_types: Sequence[str]) -> int | None:
    """Return the index of the ``session_end`` that ends the last segment.

    That is the last ``session_end``, unless a later ``session_start`` (a
    resume) reopened the session: then the session has not ended and this
    returns None. *event_types* holds each event's type, as an ``EventType``
    or its string value.
    """
    for index in range(len(event_types) - 1, -1, -1):
        if event_types[index] == EventType.SESSION_END:
            return index
        if event_types[index] == EventType.SESSION_START:
            return None
    return None


def final_session_end(events: Sequence[TraceEvent]) -> TraceEvent | None:
    """Return the ``session_end`` that ends the last segment, or None.

    See ``final_session_end_index``.
    """
    index = final_session_end_index([event.event_type for event in events])
    return None if index is None else events[index]


def session_end_status(
    status: str | None,
    reason: str,
    exit_code: int | float | None,
) -> str:
    """Return ``completed``, ``timeout`` or ``terminated`` for a ``session_end``.

    ``status`` is its ``status`` or ``session_status`` text, ``reason`` the
    text of its :data:`SESSION_END_REASON_KEYS` joined with spaces, and
    ``exit_code`` its exit code as a number. The status decides first, then
    the reason, then the exit code. Callers read these values from the event
    in their own way.
    """
    if status is not None:
        normalized = status.strip().lower().replace("-", "_")
        if normalized in _COMPLETED_STATUSES:
            return "completed"
        if normalized in _TIMEOUT_STATUSES:
            return "timeout"
        if normalized in _TERMINATED_STATUSES:
            return "terminated"
    reason = reason.lower()
    if any(word in reason for word in _TIMEOUT_REASON_WORDS):
        return "timeout"
    if any(word in reason for word in _TERMINATED_REASON_WORDS):
        return "terminated"
    if exit_code == 124:
        return "timeout"
    if exit_code is not None and exit_code != 0:
        return "terminated"
    return "completed"


def recorded_session_status(events: Sequence[TraceEvent]) -> str:
    """Return how the final ``session_end`` says the process ended.

    One of ``completed``, ``timeout``, ``terminated`` or ``not_recorded``
    (no ``session_end``, or a later ``session_start`` resumed the session).
    This is the recorded process status: ``completed`` does not mean the
    task succeeded.
    """
    end = final_session_end(events)
    if end is None:
        return "not_recorded"
    data = end.data if isinstance(end.data, dict) else {}
    explicit = data.get("status") or data.get("session_status")
    reason = " ".join(
        value for key in SESSION_END_REASON_KEYS
        if isinstance((value := data.get(key)), str)
    )
    exit_code = data.get("exit_code")
    # An int too large for a float is still a nonzero exit code.
    if not (
        (isinstance(exit_code, int) and not isinstance(exit_code, bool))
        or (isinstance(exit_code, float) and math.isfinite(exit_code))
    ):
        exit_code = None
    return session_end_status(
        explicit if isinstance(explicit, str) else None, reason, exit_code
    )


__all__ = [
    "BehaviorAnalysis",
    "BehaviorSummary",
    "OperationState",
    "SESSION_END_REASON_KEYS",
    "behavior_analysis",
    "final_session_end",
    "final_session_end_index",
    "recorded_exit_code",
    "recorded_session_status",
    "session_end_status",
    "tool_outcome",
    "tool_result_status",
]
