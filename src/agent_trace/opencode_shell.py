"""Correlate OpenCode background shell acknowledgements and terminal notices.

The provider's shell ID lives in a full native session, which may span many
runs. Neither a tool name, output text, nor an assistant's reply is a join key.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .correlation import ToolCorrelation, correlate_tool_events
from .event_data import event_id_of
from .models import EventType, TraceEvent, usable_time


def shell_ref(payload: dict) -> str:
    """Keep a session-scoped digest instead of a provider-supplied string."""
    sid, shell = payload.get("session_id"), payload.get("shell_id")
    if not isinstance(sid, str) or not sid or not sid.isascii() or not isinstance(shell, str):
        return ""
    if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", shell):
        return ""
    return hashlib.sha256(f"{sid}\0{shell}".encode("utf-8")).hexdigest()[:24]


def shell_time(ms: object) -> float | None:
    if type(ms) is int and 0 < ms < 2**53:
        return usable_time(ms / 1000)
    return None


def _exit(value: object) -> int | None:
    return value if type(value) is int and -(2**31) <= value < 2**31 else None


def completion_data(payload: dict) -> dict:
    """Whitelist only the provider lifecycle fields. Never keep output or a path."""
    ref = shell_ref(payload)
    completed = shell_time(payload.get("completed_ms"))
    state = payload.get("state")
    if not ref or completed is None or state not in ("completed", "cancelled", "error"):
        return {}
    return {
        "provider": "opencode",
        "opencode_shell_ref": ref,
        "completed_at": completed,
        "status": state,
        "exit_code": _exit(payload.get("exit_code")),
        "interrupted": bool(payload.get("interrupted")),
    }


@dataclass(frozen=True)
class ShellEvidence:
    completion_index: int | None
    outcome: tuple[str, int | None, str]
    facts: dict[str, Any]


def _ref(data: dict) -> str:
    ref = data.get("opencode_shell_ref")
    return ref if isinstance(ref, str) and re.fullmatch("[0-9a-f]{24}", ref) else ""


def _id(event: TraceEvent) -> str | None:
    # Reviews must not echo arbitrary text in a trace's event IDs.
    value = event_id_of(event)
    return value if re.fullmatch("[0-9a-f]{12}", value) else None


def shell_evidence(
    events: Sequence[TraceEvent], *, before: float | None = None,
    correlation: ToolCorrelation | None = None,
) -> dict[int, ShellEvidence]:
    """Return evidence by call index, optionally assessed strictly before a cutoff.

    The acknowledgement stays the call's only tool result. The terminal event
    adds a separate observation. A successful process exit says nothing about
    the tree or the revision tested.
    """
    launches: dict[int, str] = {}
    receipts: dict[str, list[int]] = defaultdict(list)
    for i, event in enumerate(events):
        if not isinstance(event.data, dict) or event.data.get("provider") != "opencode":
            continue
        if (event.event_type == EventType.TOOL_RESULT and event.data.get("tool_name") == "shell"
                and event.data.get("background_shell") is True):
            launches[i] = _ref(event.data)
        if event.event_type == EventType.SHELL_COMPLETION and (ref := _ref(event.data)):
            # A streamed hook can be delivered again. Contradictory receipts
            # make the result ambiguous, even if one looks like a success.
            indices = receipts[ref]
            if not indices or events[indices[0]].data != event.data:
                indices.append(i)
    if not launches:
        return {}
    links = correlation or correlate_tool_events(events)
    counts = Counter(launches.values())
    evidence: dict[int, ShellEvidence] = {}
    for ack_index, ref in launches.items():
        index = links.outcome_calls.get(ack_index)
        if index is None or links.call_outcomes.get(index) != "recorded_result":
            continue
        call, ack = events[index], events[ack_index]
        if call.data.get("tool_name") != "shell" or call.session_id != ack.session_id:
            continue
        launched = usable_time(call.data.get("shell_launched_at")) or usable_time(call.timestamp)
        facts = {
            "call_event_id": _id(call), "ack_event_id": _id(ack),
            "launched_at": launched, "completed_at": None, "completion_event_id": None,
            "status": "unknown", "exit_code": None,
        }
        done = None
        outcome = "unknown"
        code = None
        if not ref:
            reason = "background shell has no usable job reference"
        elif counts[ref] != 1 or len(receipts[ref]) > 1:
            reason = "ambiguous background shell evidence"
        elif not receipts[ref]:
            reason = "background shell completion not recorded"
        else:
            terminal = receipts[ref][0]
            event = events[terminal]
            data = event.data
            completed = usable_time(data.get("completed_at"))
            status = data.get("status")
            if (terminal <= ack_index or event.session_id != call.session_id
                    or (event.parent_id and event.parent_id != call.event_id)
                    or completed is None or launched is None or completed < launched
                    or status not in ("completed", "error", "cancelled")):
                reason = "inconsistent background shell evidence"
            else:
                done = terminal
                code = _exit(data.get("exit_code"))
                facts.update(status=status, exit_code=code, completed_at=completed, completion_event_id=_id(event))
                if before is not None and (usable_time(before) is None or completed >= before):
                    reason = "background shell finished at or after cutoff"
                elif status == "cancelled":
                    reason = "background shell cancelled"
                elif status == "error" or data.get("interrupted") or (code is not None and code != 0):
                    outcome, reason = "failed", "background shell failed"
                elif code is None:
                    reason = "background shell has no exit status"
                else:
                    outcome, reason = "passed", ""
        facts["reason"] = reason
        evidence[index] = ShellEvidence(done, (outcome, code, reason), facts)
    return evidence
