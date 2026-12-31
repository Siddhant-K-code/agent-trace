"""A local, fixed-vocabulary check summary. No trace row belongs in its envelope."""

from __future__ import annotations

from collections import Counter
import secrets
from typing import Sequence

from .correlation import correlate_tool_events
from .file_writes import writes_files
from .event_data import event_arguments
from .models import EventType, TraceEvent
from .revision_evidence import revisions_for
from .session_outcome import tool_result_status
from .session_paths import command_text, runs_command
from .validation_commands import segment_label, shell_shape
from .verification import _inspection, verification_for


def _check_count(call: TraceEvent) -> int:
    count = 0
    if runs_command(call):
        for words in shell_shape(command_text(call)).segments:
            runner = segment_label(words)
            if runner and runner[1] in ("test", "check") and not _inspection(runner[0], words):
                count += 1
    return max(count, int(call.data.get("is_test") is True))


def _same_context(first: TraceEvent, second: TraceEvent) -> bool:
    # Compare the entire literal command as well as runner arguments. A
    # different export, wrapper, working directory or environment is a
    # reason to withhold credit. Shell state outside the calls is unknown.
    if command_text(first) != command_text(second):
        return False
    keys = ("cwd", "workdir", "working_directory", "working_dir", "env", "environment")
    return all(a.get(key) == b.get(key) for a, b in (
        (first.data, second.data), (event_arguments(first), event_arguments(second)),
    ) for key in keys)


def project(events: Sequence[TraceEvent], seqs: Sequence[int], *, chain_ok: bool) -> dict:
    """Summarize observations, never issue a security or release decision.

    Only a direct passing successor of a failure can count as a retry.
    A later write means the result deserves another look. Absence of a
    visible write is not proof of an unchanged working tree.
    """
    if (not events or len(events) != len(seqs) or len(events) > 50_000
            or any(type(n) is not int or n <= 0 for n in seqs)
            or any(b <= a for a, b in zip(seqs, seqs[1:]))
            or any(e.session_id != events[0].session_id for e in events)):
        raise ValueError("expected one ordered, nonempty session")

    links = correlate_tool_events(events, strict=True)
    results = {call: result for result, call in links.outcome_calls.items()}
    facts = verification_for(events, seqs)
    revisions = revisions_for(events, facts, chain_ok=chain_ok, attribution={}, github_run=None)
    last_write = -1
    gaps = errors = 0
    for i, event in enumerate(events):
        if writes_files(event):
            last_write = max(last_write, results.get(i, i))
        if event.event_type == EventType.ERROR:
            errors += 1
        if event.event_type == EventType.TOOL_RESULT and i not in links.outcome_calls:
            gaps += 1
    incomplete = set()
    for i, state in links.call_outcomes.items():
        if i not in results:
            gaps += 1
        elif state in ("recorded_result", "recorded_error"):
            # A single test summary can describe only part of a shell call.
            # Never let it hide another runner or a failed enclosing command.
            # A hooked failure is classified like a result, so it is held to the same rule.
            result = results[i]
            fact = facts.get(result)
            checks = _check_count(events[i])
            if (checks > 1 or (checks and not fact)
                    or (fact and fact["outcome"] == "passed"
                        and tool_result_status(events[result], read_exit_text=True)[0] == "failed")):
                incomplete.add(result)
    unclassified = len(incomplete)

    counts = Counter()
    failed = {}
    successors = Counter(f["prior_seq"] for f in facts.values() if f["prior_seq"])
    for result, fact in sorted(facts.items()):
        call = links.outcome_calls[result]
        outcome = fact["outcome"]
        counts[outcome] += 1
        if outcome == "failed":
            failed[seqs[call]] = (result, fact["kind"])
        if outcome != "passed":
            continue
        clean = revisions[result]["state"] == "local"
        stale = last_write > call
        counts["clean_passes"] += clean
        counts["stale_passes"] += stale
        prior = fact["prior_seq"]
        if (prior not in failed or successors[prior] != 1
                or fact["invocation"] != "same" or fact["selection"] != "same"):
            continue
        previous, kind = failed[prior]
        if result in incomplete or previous in incomplete:
            continue
        if kind != fact["kind"] or call <= previous or events[call].timestamp < events[previous].timestamp:
            continue
        if not _same_context(events[links.outcome_calls[previous]], events[call]):
            continue
        counts["matched_retries"] += 1
        counts["later_edits"] += stale
        counts["clean_retries"] += clean

    return {
        "version": 1, "chain_ok": chain_ok, "ended": events[-1].event_type == EventType.SESSION_END,
        "gaps": gaps, "errors": errors, "unclassified": unclassified,
        "passed": counts["passed"], "failed": counts["failed"], "unknown": counts["unknown"],
        "matched_retries": counts["matched_retries"], "later_edits": counts["later_edits"],
        "clean_retries": counts["clean_retries"], "clean_passes": counts["clean_passes"],
        "stale_passes": counts["stale_passes"],
    }


def envelope(report: dict) -> dict:
    """Use a fresh, unlinkable-by-ID handle. Repeated counts may still be distinctive."""
    return {"session_id": "ev1_" + secrets.token_hex(16), "upload_tier": "evidence-only", "evidence": report}
