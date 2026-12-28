"""Human-in-the-loop approval workflow.

When a watch rule fires with action=require_approval, the agent is paused
(SIGSTOP) and an approval request is written to the trace directory.
A human reviews the request and approves or denies it via the CLI or
VS Code extension. The watcher polls for the decision and resumes or
kills the agent accordingly.

Approval requests are stored as JSON files:
  .agent-traces/.approvals/<request-id>.json

States: pending → approved | denied

The allowed states and transitions are defined once in ``APPROVAL_STATES``
and ``_TRANSITIONS``. Decisions are applied under the store write lock, so
exactly one of several concurrent approve/deny calls wins.

Usage:
    # List pending approval requests
    agent-strace approval list

    # Approve a request (resumes the agent)
    agent-strace approval approve <request-id>

    # Deny a request (kills the agent)
    agent-strace approval deny <request-id> [--reason TEXT]

    # Show details of a request
    agent-strace approval show <request-id>

show, approve and deny take a request ID or a unique prefix of one. An exact
ID wins. A prefix that matches several requests is refused.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from .fileutil import open_regular_file
from .inert import inert
from .process_identity import PID_REUSED_REASON, pid_reused
from .store import TraceStore, _write_atomic, validate_stored_id

ApprovalState = Literal["pending", "approved", "denied"]

PENDING: ApprovalState = "pending"
APPROVED: ApprovalState = "approved"
DENIED: ApprovalState = "denied"

APPROVAL_STATES: frozenset[str] = frozenset({PENDING, APPROVED, DENIED})
DECIDED_STATES: frozenset[str] = frozenset({APPROVED, DENIED})

# Allowed state transitions. Decided states are terminal.
_TRANSITIONS: dict[str, frozenset[str]] = {
    PENDING: frozenset({APPROVED, DENIED}),
    APPROVED: frozenset(),
    DENIED: frozenset(),
}

PollOutcome = Literal["approved", "denied", "timeout", "not_found", "invalid"]

_APPROVALS_DIR = ".approvals"


def can_transition(current: str, target: str) -> bool:
    """Return True when ``current`` -> ``target`` is an allowed transition."""
    return target in _TRANSITIONS.get(current, frozenset())


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class ApprovalRequest:
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    session_id: str = ""
    rule_name: str = ""
    tool_name: str = ""
    tool_input: dict = field(default_factory=dict)
    event_id: str = ""
    agent_pid: int = 0
    # Start-time identity of agent_pid when the request was made (see
    # process_identity.py). Empty when unknown, including older records.
    agent_start_time: str = ""
    state: ApprovalState = PENDING
    created_at: float = field(default_factory=time.time)
    decided_at: float | None = None
    decided_by: str = ""
    reason: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)

    @classmethod
    def from_json(cls, text: str) -> "ApprovalRequest":
        """Parse a stored request. Raises ``ValueError`` on an unknown state."""
        d = json.loads(text)
        if not isinstance(d, dict):
            raise ValueError("approval record must be a JSON object")
        state = d.get("state", PENDING)
        if not isinstance(state, str) or state not in APPROVAL_STATES:
            raise ValueError(f"invalid approval state: {state!r}")
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass(frozen=True)
class PollResult:
    """Result of :func:`wait_for_decision`.

    ``outcome`` is one of:
      - ``approved`` / ``denied``: a decision was recorded
      - ``timeout``: the request was still pending when the timeout expired
      - ``not_found``: no request file exists for the ID
      - ``invalid``: the request file exists but cannot be parsed or has an
        unknown state
    """

    outcome: PollOutcome
    request: ApprovalRequest | None = None

    @property
    def decided(self) -> bool:
        return self.outcome in DECIDED_STATES

    @property
    def timed_out(self) -> bool:
        return self.outcome == "timeout"


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------

def _approvals_dir(store: TraceStore) -> Path:
    return store.base_dir / _APPROVALS_DIR


def _request_path(store: TraceStore, request_id: str) -> Path:
    return _approvals_dir(store) / f"{request_id}.json"


def save_request(store: TraceStore, req: ApprovalRequest) -> Path:
    """Persist a request atomically so concurrent readers never see a partial file."""
    if req.state not in APPROVAL_STATES:
        raise ValueError(f"invalid approval state: {req.state!r}")
    path = _request_path(store, req.request_id)
    _write_atomic(path, req.to_json())
    return path


def load_request(store: TraceStore, request_id: str) -> ApprovalRequest | None:
    """Return the stored request, or None when it is missing or can't be read.

    Only a regular file is read, and the open does not wait for a writer,
    so watch can call this on every poll while it holds an approval pause.
    """
    path = _request_path(store, request_id)
    try:
        with open(open_regular_file(path)) as f:
            return ApprovalRequest.from_json(f.read())
    except Exception:
        return None


def list_requests(store: TraceStore,
                  state: ApprovalState | None = None) -> list[ApprovalRequest]:
    """Return all approval requests, optionally filtered by state."""
    d = _approvals_dir(store)
    if not d.exists():
        return []
    requests = []
    for f in sorted(d.glob("*.json")):
        try:
            req = ApprovalRequest.from_json(f.read_text())
            if state is None or req.state == state:
                requests.append(req)
        except Exception:
            continue
    return requests


def _request_id_error(request_id: object) -> str:
    """Return why ``request_id`` cannot name a request, or "" when it can.

    The message never quotes the argument, so a control character in it
    never reaches the terminal.
    """
    try:
        # A value that is not a string is refused like an empty one.
        validate_stored_id(
            request_id if isinstance(request_id, str) else "", "request ID",
        )
    except ValueError as exc:
        return str(exc)
    return ""


def _resolve_request(
    store: TraceStore, request_id: str,
) -> tuple[Path | None, ApprovalRequest | None, str]:
    """Resolve a request ID or prefix to (path, request, error).

    ``show``, ``approve`` and ``deny`` all use this lookup. An exact ID wins.
    Otherwise the argument must start exactly one request ID. It is compared
    as plain text, so ``*``, ``?`` and ``[`` match only themselves. A matching
    file counts even when its record cannot be read, and a symlink counts but
    is never followed, so a prefix never skips one request to reach another.
    ``error`` is set when the argument is refused, matches no request or
    several requests, or when the one request it names has an invalid record.
    """
    error = _request_id_error(request_id)
    if error:
        return None, None, error
    matches: dict[str, os.DirEntry] = {}
    try:
        with os.scandir(_approvals_dir(store)) as entries:
            for entry in entries:
                name = entry.name
                if (
                    name.endswith(".json")
                    and name[:-len(".json")].startswith(request_id)
                ):
                    matches[name[:-len(".json")]] = entry
    except OSError:
        # A missing or unreadable directory holds no requests. A listing that
        # fails part way is dropped, so a partial list never picks a request.
        matches = {}
    if request_id in matches:
        found = request_id
    elif len(matches) == 1:
        (found,) = matches
    elif not matches:
        return None, None, f"Request not found: {inert(request_id)}"
    else:
        ids = sorted(matches)
        named = ", ".join(inert(i) for i in ids[:5])
        if len(ids) > 5:
            named += f" and {len(ids) - 5} more"
        return None, None, (
            f"Request ID prefix {inert(request_id)} matches "
            f"{len(ids)} requests: {named}"
        )
    entry = matches[found]
    path = Path(entry.path)
    try:
        # A symlink counts as a match but is never followed. Reading a FIFO
        # or a device file could block, so only a regular file is opened.
        if entry.is_symlink():
            raise ValueError("is a symlink")
        if not entry.is_file(follow_symlinks=False):
            raise ValueError("not a regular file")
        return path, ApprovalRequest.from_json(path.read_text()), ""
    except (OSError, ValueError, RecursionError) as exc:
        return None, None, (
            f"Request {inert(found)} has an invalid record: {inert(exc)}"
        )


def find_request(store: TraceStore, prefix: str) -> ApprovalRequest | None:
    """Return the request that an ID or unique ID prefix names, or None.

    The rules are those of ``approval show``, ``approve`` and ``deny``. None
    means the argument was refused, matched no request or several requests,
    or named a request whose record cannot be read.
    """
    return _resolve_request(store, prefix)[1]


# ---------------------------------------------------------------------------
# Approval workflow
# ---------------------------------------------------------------------------

def create_approval_request(
    store: TraceStore,
    session_id: str,
    rule_name: str,
    tool_name: str = "",
    tool_input: dict | None = None,
    event_id: str = "",
    agent_pid: int = 0,
    agent_start_time: str = "",
) -> ApprovalRequest:
    """Create and persist a new pending approval request.

    ``agent_start_time`` is the identity of ``agent_pid`` from
    :func:`process_identity.process_identity`, taken when the PID was known
    to be the agent. Approve and deny refuse to signal when it no longer
    matches.
    """
    req = ApprovalRequest(
        session_id=session_id,
        rule_name=rule_name,
        tool_name=tool_name,
        tool_input=tool_input or {},
        event_id=event_id,
        agent_pid=agent_pid,
        agent_start_time=agent_start_time,
    )
    save_request(store, req)
    return req


def _decide(
    store: TraceStore,
    request_id: str,
    target: ApprovalState,
    decided_by: str,
    reason: str | None = None,
) -> tuple[ApprovalRequest | None, str]:
    """Apply ``pending -> target`` atomically under the store write lock.

    Returns (request, "") on success or (None, error message) otherwise. The
    load, state check, and write happen under one lock, so when several
    deciders race exactly one succeeds and the rest see the recorded state.
    """
    error = _request_id_error(request_id)
    if error:
        return None, error
    if not _approvals_dir(store).is_dir():
        return None, f"Request not found: {inert(request_id)}"
    with store.write_lock():
        path, req, error = _resolve_request(store, request_id)
        if req is None or path is None:
            return None, error
        if not can_transition(req.state, target):
            return None, f"Request already {req.state}"
        req.state = target
        req.decided_at = time.time()
        req.decided_by = decided_by or os.environ.get("USER", "")
        if reason is not None:
            req.reason = reason
        _write_atomic(path, req.to_json())
    return req, ""


def _known_pid(pid: object) -> int | None:
    """Return ``pid`` if it names a single process, else ``None``.

    0, negative values and non-integers are never signalled: ``os.kill``
    treats 0 and negative PIDs as process groups.
    """
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        return pid
    return None


def _signal_agent(
    pid: object, sig: int | None, done: str, skip_flag: str,
    start_time: object = "",
) -> str:
    """Send ``sig`` to the request's agent and describe what happened.

    ``sig`` is ``None`` when the caller opted out with ``skip_flag``. The
    decision is already recorded, so a missing PID, a PID that now belongs
    to another process, or a failed signal is reported, not treated as an
    error.
    """
    known = _known_pid(pid)
    if known is None:
        return (
            "decision recorded, but no agent was signalled because the request "
            "has no agent PID (run watch with --agent-pid to let approval "
            "decisions signal the agent)"
        )
    if sig is None:
        return f"agent {known} not signalled ({skip_flag})"
    if pid_reused(known, start_time):
        return (
            f"decision recorded, but agent {known} was not signalled: "
            f"{PID_REUSED_REASON} (the agent exited and PID {known} was reused)"
        )
    try:
        os.kill(known, sig)
    except ProcessLookupError:
        return f"decision recorded, but agent {known} was not signalled: no such process"
    except PermissionError:
        return f"decision recorded, but agent {known} was not signalled: permission denied"
    return f"agent {known} {done}"


def approve_request(
    store: TraceStore,
    request_id: str,
    decided_by: str = "",
    resume_agent: bool = True,
) -> tuple[bool, str]:
    """Approve a pending request. Optionally resumes the agent via SIGCONT.

    Returns (ok, message). If the request was already decided, including by
    a concurrent call, returns (False, "Request already <state>").
    """
    req, error = _decide(store, request_id, APPROVED, decided_by)
    if req is None:
        return False, error

    import signal
    return True, "Approved — " + _signal_agent(
        req.agent_pid, signal.SIGCONT if resume_agent else None,
        "resumed", "--no-resume", req.agent_start_time,
    )


def deny_request(
    store: TraceStore,
    request_id: str,
    reason: str = "",
    decided_by: str = "",
    kill_agent: bool = True,
) -> tuple[bool, str]:
    """Deny a pending request. Optionally kills the agent.

    Returns (ok, message). If the request was already decided, including by
    a concurrent call, returns (False, "Request already <state>").
    """
    req, error = _decide(store, request_id, DENIED, decided_by, reason=reason)
    if req is None:
        return False, error

    import signal
    return True, "Denied — " + _signal_agent(
        req.agent_pid, signal.SIGTERM if kill_agent else None,
        "terminated", "--no-kill", req.agent_start_time,
    )


def _check_decision(store: TraceStore, request_id: str) -> PollResult | None:
    """Return a final PollResult, or None while the request is still pending."""
    path = _request_path(store, request_id)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return PollResult("not_found")
    except OSError:
        return PollResult("invalid")
    try:
        req = ApprovalRequest.from_json(text)
    except ValueError:
        return PollResult("invalid")
    if req.state == PENDING:
        return None
    return PollResult(req.state, req)


def wait_for_decision(
    store: TraceStore,
    request_id: str,
    timeout: float = 300.0,
    poll_interval: float = 1.0,
) -> PollResult:
    """Block until the request is decided, missing, invalid, or the timeout expires.

    Unlike :func:`poll_for_decision`, every outcome is distinct: a decision
    (``approved``/``denied``), ``timeout`` (still pending at the deadline),
    ``not_found`` (no request file), or ``invalid`` (unreadable record or
    unknown state). ``not_found`` and ``invalid`` are returned immediately
    instead of waiting for the timeout. The request is always checked at
    least once, and once more at the deadline.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        result = _check_decision(store, request_id)
        if result is not None:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return PollResult("timeout", load_request(store, request_id))
        time.sleep(max(0.0, min(poll_interval, remaining)))


def poll_for_decision(
    store: TraceStore,
    request_id: str,
    timeout: float = 300.0,
    poll_interval: float = 1.0,
) -> ApprovalState:
    """Block until a decision is made or timeout expires.

    Returns 'approved' or 'denied' when decided. Returns 'pending' only when
    the timeout expired with the request still undecided.

    Raises ``LookupError`` if the request file does not exist and
    ``ValueError`` if it cannot be parsed or has an unknown state, rather
    than reporting 'pending'. Use :func:`wait_for_decision` to get these
    outcomes as values.
    """
    result = wait_for_decision(store, request_id, timeout, poll_interval)
    if result.outcome == "not_found":
        raise LookupError(f"approval request not found: {request_id}")
    if result.outcome == "invalid":
        raise ValueError(f"approval request has an invalid record: {request_id}")
    if result.outcome == "timeout":
        return PENDING
    return result.outcome  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------

def cmd_approval(args: argparse.Namespace) -> int:
    sub = getattr(args, "approval_cmd", None)
    if sub in ("show", "approve", "deny"):
        # Refuse an unsafe argument before the store touches any file.
        error = _request_id_error(args.request_id)
        if error:
            sys.stderr.write(f"{error}\n" if sub == "show" else f"❌ {error}\n")
            return 1
    store = TraceStore(args.trace_dir)

    if sub == "list":
        state_filter = getattr(args, "state", None) or None
        requests = list_requests(store, state=state_filter)
        if not requests:
            label = f" ({state_filter})" if state_filter else ""
            sys.stdout.write(f"No approval requests{label}.\n")
            return 0
        sys.stdout.write(f"\n{'ID':<14} {'State':<10} {'Rule':<24} {'Tool':<20} {'Age'}\n")
        sys.stdout.write(f"{'─'*14} {'─'*10} {'─'*24} {'─'*20} {'─'*8}\n")
        for req in requests:
            age = int(time.time() - req.created_at)
            age_str = f"{age//60}m{age%60}s" if age < 3600 else f"{age//3600}h"
            # A stored request can hold any text, so show escapes as text.
            sys.stdout.write(
                f"{inert(req.request_id):<14} {inert(req.state):<10} "
                f"{inert(req.rule_name[:24]):<24} "
                f"{inert(req.tool_name[:20]):<20} {age_str}\n"
            )
        sys.stdout.write("\n")
        return 0

    elif sub == "show":
        _, req, error = _resolve_request(store, args.request_id)
        if req is None:
            sys.stderr.write(f"{error}\n")
            return 1
        sys.stdout.write(json.dumps(asdict(req), indent=2) + "\n")
        return 0

    elif sub == "approve":
        ok, msg = approve_request(
            store, args.request_id,
            decided_by=getattr(args, "by", "") or "",
            resume_agent=not getattr(args, "no_resume", False),
        )
        if ok:
            sys.stdout.write(f"✅ {msg}\n")
            return 0
        sys.stderr.write(f"❌ {msg}\n")
        return 1

    elif sub == "deny":
        ok, msg = deny_request(
            store, args.request_id,
            reason=getattr(args, "reason", "") or "",
            decided_by=getattr(args, "by", "") or "",
            kill_agent=not getattr(args, "no_kill", False),
        )
        if ok:
            sys.stdout.write(f"✅ {msg}\n")
            return 0
        sys.stderr.write(f"❌ {msg}\n")
        return 1

    else:
        sys.stderr.write("Usage: agent-strace approval list|show|approve|deny\n")
        return 1
