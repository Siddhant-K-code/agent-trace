"""Fuzz how the trace store reads a session's meta.json and events.ndjson.

Input: meta.json bytes, a NUL byte, then events.ndjson bytes. See
trace_input.py.

The store must load the session or refuse it with one of its refusal
errors. Every event it loads must write a strict, ASCII JSON line, so the
commands that export or share a session can write it. That line must read
back as an event that also writes a strict, ASCII JSON line. The two lines
can differ: reading fills a null timestamp or event ID with a new one.

Run: PYTHONPATH=src python fuzz/fuzz_store_events.py CORPUS_DIR [libFuzzer flags]
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from trace_input import write_trace

from agent_trace.models import SessionMeta, TraceEvent
from agent_trace.store import CorruptSessionMetaError, RefusedSessionError, TraceStore

# How the store refuses a session it cannot read. Anything else is a bug.
EXPECTED_ERRORS = (CorruptSessionMetaError, RefusedSessionError)


def _refuse_constant(name: str) -> None:
    # JSON.parse in the VS Code extension and other readers refuses these.
    raise AssertionError(f"an event line holds {name}")


def _check_line(line: str) -> None:
    if not line.isascii():
        raise AssertionError("an event line is not ASCII")
    json.loads(line, parse_constant=_refuse_constant)


def test_one_input(data: bytes) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        session_id, _ = write_trace(base, data)
        store = TraceStore(base, use_workspace_env=False, read_only=True)
        store.list_sessions()
        try:
            meta = store.load_meta(session_id)
            events = store.load_events(session_id)
        except EXPECTED_ERRORS:
            return
    SessionMeta.from_json(meta.to_json())
    for event in events:
        line = event.to_json()
        _check_line(line)
        _check_line(TraceEvent.from_json(line).to_json())


def main() -> None:
    import atheris

    atheris.instrument_all()
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
