"""Static behaviour analysis: agent-strace lint.

Analyses a session's event stream and flags known bad patterns — tool loops,
reasoning spirals, budget proximity, context saturation, redundant reads,
error-retry loops, no-output sessions, test runs whose exit code a pipe masks,
and pass claims made on such an exit code without reading the output.

Each rule is a pure function:
    rule(events: list[TraceEvent], config: dict) -> list[LintResult]

Rules are independent — a failure in one never prevents others from running.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Collection, TextIO

from .cost import session_cost
from .event_data import (
    NonObjectEventDataError,
    number_field,
    object_field,
    require_object_event_data,
    str_field,
)
from .explain import PHASE_DATA_EVENT_TYPES
from .file_writes import PATCH_RESULT_DATA_EVENT_TYPES, session_writes
from .inert import inert
from .masked_exit import DEFAULT_RUNNERS, rule_masked_exit_code, rule_unread_pass_claim
from .models import EventType, TraceEvent, usable_number, usable_time
from .session_outcome import final_session_end_index
from .store import RefusedSessionError, TraceStore


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

class LintLevel:
    INFO = "INFO"
    WARN = "WARN"
    ERROR = "ERROR"


@dataclass
class LintResult:
    rule: str
    level: str          # INFO | WARN | ERROR
    message: str
    line_start: int | None = None   # 1-based event index where the issue starts
    line_end: int | None = None


@dataclass
class RuleError:
    """A rule that raised, so its findings are missing from the report."""

    rule: str
    error_type: str     # exception class name
    message: str        # str() of the exception


@dataclass
class LintReport:
    session_id: str
    findings: list[LintResult] = field(default_factory=list)
    rule_errors: list[RuleError] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """True when every enabled rule ran."""
        return not self.rule_errors

    @property
    def errors(self) -> int:
        return sum(1 for f in self.findings if f.level == LintLevel.ERROR)

    @property
    def warnings(self) -> int:
        return sum(1 for f in self.findings if f.level == LintLevel.WARN)

    @property
    def infos(self) -> int:
        return sum(1 for f in self.findings if f.level == LintLevel.INFO)


# ---------------------------------------------------------------------------
# Default rule configuration
# ---------------------------------------------------------------------------

DEFAULT_CONFIG: dict = {
    "tool-loop": {
        "enabled": True,
        "level": LintLevel.WARN,
        "threshold": 5,        # same call N+ times consecutively
        "match": "arguments",  # "name" ignores the arguments
    },
    "reasoning-spiral": {
        "enabled": True,
        "level": LintLevel.WARN,
        "threshold": 3,        # N+ consecutive LLM calls with no tool call
    },
    "budget-proximity": {
        "enabled": True,
        "level": LintLevel.ERROR,
        "threshold": 0.90,     # fraction of budget ceiling
    },
    "context-saturation": {
        "enabled": True,
        "level": LintLevel.INFO,
        "threshold": 0.80,     # fraction of context window
    },
    "post-compaction-regression": {
        "enabled": True,
        "level": LintLevel.WARN,
        "compaction_threshold": 0.50,
        "behavior_window": 50,
    },
    "redundant-read": {
        "enabled": True,
        "level": LintLevel.INFO,
        "threshold": 3,        # same file read N+ times
    },
    "error-retry-loop": {
        "enabled": True,
        "level": LintLevel.WARN,
        "threshold": 3,        # same tool errored and retried N+ times
    },
    "no-output": {
        "enabled": True,
        "level": LintLevel.WARN,
    },
    "masked-exit-code": {
        "enabled": True,
        "level": LintLevel.WARN,
        # Commands that start a test run; a list of strings replaces them.
        "runners": DEFAULT_RUNNERS,
    },
    "unread-pass-claim": {
        "enabled": True,
        "level": LintLevel.WARN,
        "runners": DEFAULT_RUNNERS,
    },
}

# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

# Events that a recorder writes for a call that has started. They sit between
# two calls in a row, so they do not end a tool-loop run.
_TOOL_OUTCOME_EVENT_TYPES = frozenset({EventType.TOOL_RESULT, EventType.ERROR})


def tool_runs(
    events: list[TraceEvent], match_arguments: bool = True,
) -> list[tuple[str, int, int, int]]:
    """Return the runs of consecutive calls of one tool, in order of their first call.

    Each is ``(tool, first index, last index, number of calls)``. The calls of
    a run have the same arguments, unless *match_arguments* is false. Subagents
    record in the parent session, and parallel ones interleave, so every
    ``agent_id`` has its own run. The results and errors of the calls do not
    end a run. Any other event of the same agent does.
    """
    runs: list[tuple[str, int, int, int]] = []
    current: dict[str, tuple[str, int, int, int]] = {}
    current_arguments: dict[str, str] = {}

    for i, ev in enumerate(events):
        if ev.event_type in _TOOL_OUTCOME_EVENT_TYPES:
            continue
        # Only the data of tool calls is checked to be an object.
        agent = str_field(ev.data, "agent_id", "") if isinstance(ev.data, dict) else ""
        run = current.pop(agent, None)
        if ev.event_type == EventType.TOOL_CALL:
            tool = str_field(ev.data, "tool_name", "")
            arguments = ""
            if match_arguments:
                arguments = json.dumps(ev.data.get("arguments"), sort_keys=True, default=str)
            same_arguments = current_arguments.get(agent) == arguments
            current_arguments[agent] = arguments
            if run and run[0] == tool and same_arguments:
                current[agent] = (tool, run[1], i, run[3] + 1)
                continue
            current[agent] = (tool, i, i, 1)
        if run:
            runs.append(run)

    return sorted(runs + list(current.values()), key=lambda run: run[1])


def _rule_tool_loop(events: list[TraceEvent], cfg: dict) -> list[LintResult]:
    """Same tool called N+ times consecutively by one agent, with the same arguments."""
    threshold = cfg.get("threshold", 5)
    match_arguments = cfg.get("match", "arguments") != "name"
    same = " with the same arguments" if match_arguments else ""
    level = cfg.get("level", LintLevel.WARN)
    return [
        LintResult(
            rule="tool-loop",
            level=level,
            message=(
                f"{tool!r} called {count} times consecutively{same} "
                f"(events {first + 1}–{last + 1}). Possible loop."
            ),
            line_start=first + 1,
            line_end=last + 1,
        )
        for tool, first, last, count in tool_runs(events, match_arguments)
        if count >= threshold
    ]


def _rule_reasoning_spiral(events: list[TraceEvent], cfg: dict) -> list[LintResult]:
    """N+ consecutive LLM calls with no tool call between them."""
    threshold = cfg.get("threshold", 3)
    level = cfg.get("level", LintLevel.WARN)
    results: list[LintResult] = []

    llm_types = {EventType.LLM_REQUEST, EventType.LLM_RESPONSE,
                 EventType.ASSISTANT_RESPONSE}

    # Other event types do not end a run, so its LLM calls need not be
    # adjacent: the range ends at the run's last LLM call.
    run_start = 0
    run_last = 0
    run_len = 0

    for i, ev in enumerate(events):
        if ev.event_type in llm_types:
            if run_len == 0:
                run_start = i
            run_last = i
            run_len += 1
        elif ev.event_type == EventType.TOOL_CALL:
            if run_len >= threshold:
                results.append(LintResult(
                    rule="reasoning-spiral",
                    level=level,
                    message=(
                        f"{run_len} consecutive LLM calls with no tool call "
                        f"(events {run_start + 1}–{run_last + 1}). "
                        "Agent may be over-reasoning."
                    ),
                    line_start=run_start + 1,
                    line_end=run_last + 1,
                ))
            run_len = 0

    if run_len >= threshold:
        results.append(LintResult(
            rule="reasoning-spiral",
            level=level,
            message=(
                f"{run_len} consecutive LLM calls with no tool call "
                f"(events {run_start + 1}–{run_last + 1}). "
                "Agent may be over-reasoning."
            ),
            line_start=run_start + 1,
            line_end=run_last + 1,
        ))

    return results


def _rule_budget_proximity(events: list[TraceEvent], cfg: dict) -> list[LintResult]:
    """Session cost exceeded N% of watchdog budget ceiling."""
    threshold = cfg.get("threshold", 0.90)
    level = cfg.get("level", LintLevel.ERROR)

    # Find budget ceiling from session events (written by watchdog)
    budget: float | None = None
    for ev in events:
        if ev.event_type == EventType.SESSION_START:
            budget = (
                number_field(ev.data, "budget_dollars", None)
                or number_field(ev.data, "max_cost_dollars", None)
            )
            if budget:
                break

    if not budget:
        return []

    # The `agent-strace cost` total. A session that command refuses raises
    # NonObjectEventDataError; lint_session refuses such a session before any
    # rule runs, and a direct caller of this rule gets the error.
    estimated_cost = session_cost(events, session_id=events[0].session_id or None)

    if estimated_cost >= budget * threshold:
        pct = estimated_cost / budget * 100
        return [LintResult(
            rule="budget-proximity",
            level=level,
            message=(
                f"Session reached {pct:.0f}% of a ${budget:.2f} budget ceiling "
                f"(estimated ${estimated_cost:.4f} spent). "
                "Consider raising or splitting the task."
            ),
        )]
    return []


_MODEL_EVENT_TYPES = frozenset({
    EventType.LLM_REQUEST, EventType.LLM_RESPONSE, EventType.ASSISTANT_RESPONSE,
})


def _rule_context_saturation(events: list[TraceEvent], cfg: dict) -> list[LintResult]:
    """Input tokens exceeded N% of model context window.

    Reads the input tokens that llm_request, llm_response and
    assistant_response events record, each against that event's context
    window. A count too large for a float reads as missing. When no such event
    has a usable count, the rule estimates the tokens from the JSON size of
    user prompts and llm_request events, four characters to a token, against
    the window of the first model event that names a model or records a
    window.
    """
    # Imported here, as in _rule_post_compaction_regression, to keep module
    # imports acyclic.
    from .compaction import (
        _CONTEXT_LIMIT_KEYS,
        _context_limit,
        _input_token_count,
        _model_name,
        _positive_int,
    )
    from .token_budget import DEFAULT_CONTEXT_LIMIT

    threshold = cfg.get("threshold", 0.80)
    level = cfg.get("level", LintLevel.INFO)

    def finding(index: int, tokens: str, window: int, share: float) -> LintResult:
        return LintResult(
            rule="context-saturation",
            level=level,
            message=(
                f"Input tokens exceeded {threshold * 100:.0f}% of model context window "
                f"at event {index + 1} ({tokens} tokens, "
                f"{share * 100:.0f}% of {window:,})."
            ),
            line_start=index + 1,
        )

    recorded = [
        (i, count, ev.data)
        for i, ev in enumerate(events)
        if ev.event_type in _MODEL_EVENT_TYPES
        and (count := _input_token_count(ev.data)) is not None
        and usable_number(count) is not None
    ]
    if recorded:
        for i, count, data in recorded:
            window = _context_limit(data)
            # int / int rounds correctly and gives 0.0 for a huge window.
            # window * threshold can round up: 200_000 * 0.55 > 110_000.
            share = count / window
            if share >= threshold:
                return [finding(i, f"{count:,}", window, share)]
        return []

    window = next(
        (
            _context_limit(ev.data)
            for ev in events
            if ev.event_type in _MODEL_EVENT_TYPES
            and (
                _model_name(ev.data)
                or any(_positive_int(ev.data.get(key)) for key in _CONTEXT_LIMIT_KEYS)
            )
        ),
        DEFAULT_CONTEXT_LIMIT,
    )
    cumulative_input = 0
    for i, ev in enumerate(events):
        if ev.event_type in {EventType.LLM_REQUEST, EventType.USER_PROMPT}:
            cumulative_input += len(json.dumps(ev.data)) // 4
            share = cumulative_input / window
            if share >= threshold:
                return [finding(i, f"~{cumulative_input:,}", window, share)]
    return []


def _rule_redundant_read(events: list[TraceEvent], cfg: dict) -> list[LintResult]:
    """Same file read N+ times in a session."""
    threshold = cfg.get("threshold", 3)
    level = cfg.get("level", LintLevel.INFO)

    from collections import Counter
    read_counts: Counter = Counter()

    for ev in events:
        if ev.event_type not in {EventType.TOOL_CALL, EventType.FILE_READ}:
            continue
        tool = str_field(ev.data, "tool_name", "").lower()
        if tool in ("read", "read_file", "file_read") or ev.event_type == EventType.FILE_READ:
            arguments = object_field(ev.data, "arguments", {})
            path = (
                str_field(arguments, "file_path", "")
                or str_field(arguments, "path", "")
                or str_field(ev.data, "path", "")
                or str_field(ev.data, "file_path", "")
            )
            if path:
                read_counts[str(path)] += 1

    results: list[LintResult] = []
    for path, count in read_counts.items():
        if count >= threshold:
            results.append(LintResult(
                rule="redundant-read",
                level=level,
                message=(
                    f"{path!r} read {count} times in this session. "
                    "Consider caching or restructuring the prompt."
                ),
            ))
    return results


def _rule_error_retry_loop(events: list[TraceEvent], cfg: dict) -> list[LintResult]:
    """Same tool errored and was retried N+ times."""
    threshold = cfg.get("threshold", 3)
    level = cfg.get("level", LintLevel.WARN)

    from collections import Counter
    error_counts: Counter = Counter()
    last_tool: str | None = None

    for ev in events:
        if ev.event_type == EventType.TOOL_CALL:
            last_tool = str_field(ev.data, "tool_name", "")
        elif ev.event_type == EventType.ERROR:
            if last_tool:
                error_counts[last_tool] += 1
        elif ev.event_type == EventType.TOOL_RESULT:
            # tool_result with is_error flag; a non-bool value reads as absent,
            # as the event_data readers do.
            if ev.data.get("is_error") is True and last_tool:
                error_counts[last_tool] += 1

    results: list[LintResult] = []
    for tool, count in error_counts.items():
        if count >= threshold:
            results.append(LintResult(
                rule="error-retry-loop",
                level=level,
                message=(
                    f"{tool!r} errored and was retried {count} times. "
                    "Check tool implementation or input validation."
                ),
            ))
    return results


def _rule_no_output(events: list[TraceEvent], cfg: dict) -> list[LintResult]:
    """Session completed with no write or file-modifying tool calls."""
    level = cfg.get("level", LintLevel.WARN)

    if final_session_end_index([e.event_type for e in events]) is None:
        return []  # session still in progress, or resumed after its last end

    # Writes as session_writes counts them: a text editor view only reads, a
    # patch whose result says it failed wrote nothing, and a write call counts
    # even when it names no file.
    if not session_writes(events):
        return [LintResult(
            rule="no-output",
            level=level,
            message=(
                "Session completed with no Write or file-modifying tool calls. "
                "Agent may have only read/reasoned without producing output."
            ),
        )]
    return []


def _rule_post_compaction_regression(
    events: list[TraceEvent], cfg: dict,
) -> list[LintResult]:
    """Run the compaction analyzer lazily to keep module imports acyclic."""
    from .compaction import _rule_post_compaction_regression as compaction_rule

    return compaction_rule(events, cfg)


# ---------------------------------------------------------------------------
# Rule registry
# ---------------------------------------------------------------------------

_RULES: dict[str, Callable[[list[TraceEvent], dict], list[LintResult]]] = {
    "tool-loop": _rule_tool_loop,
    "reasoning-spiral": _rule_reasoning_spiral,
    "budget-proximity": _rule_budget_proximity,
    "context-saturation": _rule_context_saturation,
    "post-compaction-regression": _rule_post_compaction_regression,
    "redundant-read": _rule_redundant_read,
    "error-retry-loop": _rule_error_retry_loop,
    "no-output": _rule_no_output,
    "masked-exit-code": rule_masked_exit_code,
    "unread-pass-claim": rule_unread_pass_claim,
}

# Event types whose data each rule reads keys from; None means every event.
# lint_session refuses a session when an event of these types, for the enabled
# rules, has data that is not an object. A rule missing here (one a caller
# registers in _RULES) is treated as reading every event.
_RULE_DATA_EVENT_TYPES: dict[str, frozenset[EventType] | None] = {
    "tool-loop": frozenset({EventType.TOOL_CALL}),
    "reasoning-spiral": frozenset(),
    # session_start for the budget, then session_cost, which reads what
    # `agent-strace cost` reads.
    "budget-proximity": frozenset({EventType.SESSION_START}) | PHASE_DATA_EVENT_TYPES,
    # Reads the token counts, model and context window of model events. The
    # estimate also measures the JSON size of user prompts, which reads no keys.
    "context-saturation": _MODEL_EVENT_TYPES,
    # Compaction detection reads the stream keys of every event.
    "post-compaction-regression": None,
    "redundant-read": frozenset({EventType.TOOL_CALL, EventType.FILE_READ}),
    "error-retry-loop": frozenset({EventType.TOOL_CALL, EventType.TOOL_RESULT}),
    # Calls, and the results and errors that correlation links to patch calls
    # (see file_writes.write_data_event_types). A file write event counts
    # whatever its data is.
    "no-output": frozenset({EventType.TOOL_CALL}) | PATCH_RESULT_DATA_EVENT_TYPES,
    # Shell calls, and the results and errors that correlation links to them.
    "masked-exit-code": frozenset({EventType.TOOL_CALL, EventType.TOOL_RESULT, EventType.ERROR}),
    # The same, plus the task notifications in user prompts and the replies.
    "unread-pass-claim": frozenset({
        EventType.TOOL_CALL, EventType.TOOL_RESULT, EventType.ERROR,
        EventType.USER_PROMPT, EventType.ASSISTANT_RESPONSE,
    }),
}


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def _load_config(config_path: str | None) -> dict:
    """Load rule config from file, merging with defaults."""
    config = {k: dict(v) for k, v in DEFAULT_CONFIG.items()}

    if not config_path:
        # Look for .agent-strace-lint.json in cwd
        default = Path(".agent-strace-lint.json")
        if default.exists():
            config_path = str(default)

    if config_path:
        try:
            overrides = json.loads(Path(config_path).read_text())
            for rule_name, rule_cfg in overrides.items():
                if rule_name in config:
                    config[rule_name].update(rule_cfg)
                else:
                    config[rule_name] = rule_cfg
        except Exception as exc:
            sys.stderr.write(f"[lint] Warning: could not load config {config_path}: {exc}\n")

    return config


# ---------------------------------------------------------------------------
# Core lint function
# ---------------------------------------------------------------------------

def _enabled_rules(config: dict) -> list[str]:
    return [
        rule_name for rule_name in _RULES
        if config.get(rule_name, {}).get("enabled", True)
    ]


def _checked_event_types(rule_names: list[str]) -> Collection[EventType] | None:
    """Return the event types the given rules read data from; None means all."""
    types: set[EventType] = set()
    for rule_name in rule_names:
        reads = _RULE_DATA_EVENT_TYPES.get(rule_name)
        if reads is None:
            return None
        types |= reads
    return types


def lint_session(
    store: TraceStore,
    session_id: str,
    config: dict | None = None,
    *,
    name_session: bool = True,
) -> LintReport:
    """Run all enabled rules against a session. Returns a LintReport.

    Raises :class:`~agent_trace.event_data.NonObjectEventDataError` before
    any rule runs when an event the enabled rules read has data that is not
    an object, as other commands refuse such a session. The message names the
    session unless ``name_session`` is False. A rule that raises anything else
    is recorded in ``report.rule_errors`` and the other rules still run, so
    callers can tell an incomplete report from a clean one.
    """
    if config is None:
        config = DEFAULT_CONFIG

    events = store.load_events(session_id)
    rule_names = _enabled_rules(config)
    checked = _checked_event_types(rule_names)
    if checked is None or checked:
        require_object_event_data(
            events,
            event_types=checked,
            session_id=session_id if name_session else None,
        )
    report = LintReport(session_id=session_id)

    for rule_name in rule_names:
        rule_fn = _RULES[rule_name]
        rule_cfg = config.get(rule_name, {})
        try:
            findings = rule_fn(events, rule_cfg)
            report.findings.extend(findings)
        except Exception as exc:
            report.rule_errors.append(RuleError(
                rule=rule_name,
                error_type=type(exc).__name__,
                message=str(exc),
            ))

    return report


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

_LEVEL_ORDER = {LintLevel.ERROR: 0, LintLevel.WARN: 1, LintLevel.INFO: 2}


def format_report(report: LintReport, out: TextIO = sys.stdout) -> None:
    """Print a lint report in human-readable form."""
    if not report.findings and not report.rule_errors:
        out.write(f"✓  No issues found in session {report.session_id[:12]}\n")
        return

    if report.rule_errors:
        count = len(report.rule_errors)
        out.write(
            f"Could not run {count} rule(s) in session {report.session_id[:12]}, "
            "so these findings are incomplete:\n"
        )
        for err in report.rule_errors:
            out.write(f"FAILED {err.rule:<22}  {err.error_type}: {inert(err.message)}\n")
        if report.findings:
            out.write("\n")

    # Sort: ERROR first, then WARN, then INFO
    sorted_findings = sorted(report.findings, key=lambda f: _LEVEL_ORDER.get(f.level, 99))

    for f in sorted_findings:
        loc = ""
        if f.line_start is not None:
            loc = f" (event {f.line_start}" + (f"–{f.line_end}" if f.line_end and f.line_end != f.line_start else "") + ")"
        out.write(f"{f.level:<5}  {f.rule:<22}  {f.message}{loc}\n")

    out.write(
        f"\n{report.errors} error(s), {report.warnings} warning(s), "
        f"{report.infos} info(s)."
    )
    if report.rule_errors:
        out.write(f" {len(report.rule_errors)} rule(s) could not run. Exit code: 1\n")
    elif report.errors == 0 and report.warnings == 0:
        out.write(" Exit code: 0\n")
    else:
        out.write(" Use --strict for non-zero exit on warnings.\n")


def format_report_json(report: LintReport) -> str:
    return json.dumps({
        "session_id": report.session_id,
        "errors": report.errors,
        "warnings": report.warnings,
        "infos": report.infos,
        "findings": [
            {
                "rule": f.rule,
                "level": f.level,
                "message": f.message,
                "line_start": f.line_start,
                "line_end": f.line_end,
            }
            for f in report.findings
        ],
        "rule_errors": [
            {
                "rule": err.rule,
                "error_type": err.error_type,
                "message": err.message,
            }
            for err in report.rule_errors
        ],
    }, indent=2)


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------

def cmd_lint(args: argparse.Namespace) -> int:
    store = TraceStore(args.trace_dir)
    config = _load_config(getattr(args, "config", None))
    strict = getattr(args, "strict", False)
    fmt = getattr(args, "format", "text")
    lint_all = getattr(args, "all", False)
    since_str = getattr(args, "since", None)

    # Resolve session IDs
    session_ids: list[str] = []

    if lint_all:
        sessions = store.list_sessions()
        if since_str:
            try:
                cutoff = _parse_since(since_str)
            except ValueError as exc:
                sys.stderr.write(f"Error: {exc}\n")
                return 1
            # A start that is not a usable time is in no window.
            sessions = [
                s for s in sessions
                if (started := usable_time(s.started_at)) is not None and started >= cutoff
            ]
        session_ids = [s.session_id for s in sessions]
        if not session_ids:
            sys.stderr.write("No sessions found.\n")
            return 1
    else:
        raw_id = getattr(args, "session_id", None)
        if not raw_id:
            latest = store.get_latest_session_id()
            if not latest:
                sys.stderr.write("No sessions found.\n")
                return 1
            raw_id = latest
        full_id = store.find_session(raw_id)
        if not full_id:
            sys.stderr.write(f"Session not found: {raw_id}\n")
            return 1
        session_ids = [full_id]

    reports: list[LintReport] = []
    refusals: list[ValueError] = []
    for sid in session_ids:
        if not lint_all:
            # Same message and exit code (via the CLI handler) as other
            # single-session commands.
            reports.append(lint_session(store, sid, config, name_session=False))
            continue
        try:
            reports.append(lint_session(store, sid, config))
        except (NonObjectEventDataError, RefusedSessionError) as exc:
            # One refused session must not hide the others' results.
            refusals.append(exc)

    if fmt == "json":
        if len(session_ids) == 1 and reports:
            sys.stdout.write(format_report_json(reports[0]) + "\n")
        else:
            sys.stdout.write(json.dumps([
                json.loads(format_report_json(r)) for r in reports
            ], indent=2) + "\n")
    else:
        for report in reports:
            if len(session_ids) > 1:
                sys.stdout.write(f"\n── Session {report.session_id[:12]} ──\n")
            format_report(report, sys.stdout)
    for exc in refusals:
        sys.stderr.write(f"Error: {exc}\n")

    # Exit code
    total_errors = sum(r.errors for r in reports)
    total_warnings = sum(r.warnings for r in reports)

    if refusals or any(r.rule_errors for r in reports):
        return 1
    if strict and (total_errors > 0 or total_warnings > 0):
        return 1
    if total_errors > 0:
        return 1
    return 0


def _parse_since(s: str) -> float:
    """Parse a duration ('7d', '24h', '15m', '30s') or ISO date/time into a UTC Unix cutoff."""
    import datetime
    import math
    import re
    import time as _time

    s = s.strip()
    multipliers = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([dDhHms])", s)
    if match is not None:
        offset = float(match.group(1)) * multipliers[match.group(2).lower()]
        if math.isfinite(offset):
            return _time.time() - offset
    # Python 3.10 does not read a trailing Z.
    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.datetime.fromisoformat(iso)
    except ValueError:
        pass
    else:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    raise ValueError(f"Cannot parse --since value: {s!r}")
