"""Record one unittest run or compare this Amp thread's latest run to HEAD."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from agent_trace import code_state
from agent_trace.code_match import with_code_state
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.reviewability import LinkedSession, Threshold, build_report
from agent_trace.runner_summary import summary_outcome
from agent_trace.store import TraceStore

BASE = "refs/remotes/origin/main"
# Only save a standard unittest footer. Assertions and test output can contain secrets.
COUNT = r"(?:failures|errors|skipped|expected failures|unexpected successes)=[0-9]{1,15}"
FOOTER = re.compile(
    r"^Ran [0-9]{1,15} tests? in [0-9]{1,6}(?:\.[0-9]{1,9})?s\s+(?:OK|FAILED|NO TESTS RAN)"
    rf"(?: \({COUNT}(?:, {COUNT}){{0,4}}\))?\s*\Z", re.M,
)


def git(*args: str) -> str:
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args], text=True, timeout=10,
    ).strip()


def record(store: TraceStore, test_env: dict[str, str]) -> str:
    meta = SessionMeta(agent_name="amp-unittest")
    store.create_session(meta)

    def emit(kind, data, parent=""):
        event = TraceEvent(kind, session_id=meta.session_id, data=data, parent_id=parent)
        # Review treats exit_code=0 as a pass. Keep an inconclusive zero as
        # process metadata so that other readers reach the same conclusion.
        if (kind == EventType.TOOL_RESULT and data["exit_code"] == 0
                and summary_outcome("unittest", event) != "passed"):
            event.data["process_returncode"] = event.data.pop("exit_code")
        store.append_event(meta.session_id, event)
        return event.event_id

    emit(EventType.SESSION_START, {"agent_name": meta.agent_name})
    call = emit(EventType.TOOL_CALL, {
        "tool_name": "shell", "arguments": {"command": "python3 -m unittest discover"},
        "code_state": code_state.capture(Path.cwd(), store.base_dir),
    })
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120,
        # Suppressing writes alone still lets Python load stale timestamp-based
        # bytecode when a rebase changes a file's contents but not its size.
        env={**test_env, "PYTHONDONTWRITEBYTECODE": "1", "PYTHON_COLORS": "0",
             "PYTHONPYCACHEPREFIX": str(store.base_dir / meta.session_id / "pycache")},
    )
    after = code_state.capture(Path.cwd(), store.base_dir)
    log = proc.stderr.decode(errors="replace")
    footer = FOOTER.search(log) if len(re.findall(r"^Ran \d+ tests? in ", log, re.M)) == 1 else None
    emit(EventType.TOOL_RESULT, {
        "tool_name": "shell", "code_state": after, "exit_code": proc.returncode,
        "result": footer.group().strip() if footer else "",
    }, call)
    emit(EventType.SESSION_END, {})
    meta.tool_calls = 1
    meta.ended_at = time.time()
    meta.total_duration_ms = (meta.ended_at - meta.started_at) * 1000
    store.update_meta(meta)
    return meta.session_id


def compare(store: TraceStore, head: str, expected: str | None) -> dict:
    # Never fall back to an older passing result after an interrupted test.
    sessions = store.list_sessions_strict()
    if not sessions or not sessions[0].ended_at or (expected and sessions[0].session_id != expected):
        return {"candidate": head, "outcome": "unknown", "match": "unknown", "action": "stop",
                "reason": "no completed current run for this thread"}

    session = sessions[0].session_id
    report = build_report(store, [LinkedSession(session, "explicit")], Threshold())
    base = git("rev-parse", "--verify", f"{BASE}^{{commit}}")
    report = with_code_state(report, rev_range=f"{base}..{head}", trace_dir=store.base_dir)
    finding = next(f for f in report.findings if f.name == "validation")
    state = finding.facts.get("code_state", {})
    run, = finding.facts["runs"]
    _, call, result, _ = report.assessed[session][1]
    before = call.data["code_state"]
    # Git status alone can hide changes, for example with assume-unchanged.
    current = code_state.capture(Path.cwd(), store.base_dir)
    clean = (
        current.get("base") == head and current.get("tree") == git("rev-parse", f"{head}^{{tree}}")
        and not git("status", "--porcelain", "-unormal") and git("rev-parse", "HEAD") == head
    )
    match = state.get("result", "unknown") if state.get("commit") == head and clean else "unknown"

    # A zero exit alone can mean no tests ran. Also require a positive runner summary.
    outcome = run["outcome"]
    if outcome == "passed" and summary_outcome("unittest", result) != "passed":
        outcome = "unknown"
    action = "stop"
    if outcome == "passed" and run["exit_code"] == 0:
        if match in ("changed", "surroundings_changed"):
            action = "rerun"
        elif match == "exact" and finding.status == "present":
            action = "matches"
    return {
        "session": session, "check": run["label"], "test_base": before.get("base"),
        "tested_tree": before.get("tree"), "candidate": head, "clean": clean,
        "outcome": outcome, "exit_code": result.data.get("process_returncode", run["exit_code"]), "match": match,
        "validation": finding.status, "action": action,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("test", "compare"))
    parser.add_argument("thread")
    args = parser.parse_args()
    if not args.thread.startswith("T-") or git("rev-parse", "--show-prefix"):
        parser.error("expected an Amp thread and the repository root")

    # Always review this checkout, even if a CI job supplied a different target.
    test_env = os.environ.copy()
    for key in list(os.environ):
        if key.startswith(("GITHUB_", "GITLAB_", "CI_", "AGENT_STRACE_", "AGENT_TRACE_")):
            os.environ.pop(key)
    os.environ.update(CI="false", GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    key = hashlib.sha256(args.thread.encode()).hexdigest()
    traces = Path(git("rev-parse", "--absolute-git-dir")) / "amp-agent-trace" / key
    store = TraceStore(traces, redact=True, read_only=args.mode == "compare")
    expected = record(store, test_env) if args.mode == "test" else None
    print(json.dumps(compare(store, git("rev-parse", "HEAD"), expected)))


if __name__ == "__main__":
    main()
