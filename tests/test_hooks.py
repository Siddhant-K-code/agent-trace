"""Tests for Claude Code hooks integration."""

import base64
import contextlib
import hashlib
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

import agent_trace.store as store_module
from agent_trace.event_data import parse_mapping
from agent_trace.evidence_health import assess_evidence_health
from agent_trace.hooks import (
    NESTED_TOO_DEEPLY,
    _PROVIDER_ENV,
    _active_session_path,
    _cut_tool_output,
    _read_active_session,
    _write_active_session,
    _clear_active_session,
    _native_conversation_id,
    _read_pending_calls,
    _write_pending_calls,
    _state_suffix,
    handle_session_start,
    handle_session_end,
    handle_pre_tool,
    handle_post_tool,
    handle_user_prompt,
    handle_stop,
    handle_subagent,
    hook_main,
)
from agent_trace.models import MAX_EVENT_DEPTH, EventType, TraceEvent
from agent_trace.otlp import session_to_otlp, session_to_otlp_genai
from agent_trace.redact import redact_data, redaction_marker
from agent_trace.reviewability import _result_status
from agent_trace.runner_summary import output_text, summary_outcome
from agent_trace.session_outcome import tool_result_status
from agent_trace.store import TraceStore
from agent_trace.telemetry import SESSION_COMPLETED

try:
    from _concurrency import run_concurrently
except ImportError:  # pragma: no cover - run as a package module
    from tests._concurrency import run_concurrently


class TestHooksSessionLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_REDACT", None)

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)

    def test_session_start_creates_session(self):
        handle_session_start({
            "session_id": "abc123def456ghij",
            "source": "startup",
            "model": "claude-sonnet-4-6",
        })

        session_id = _read_active_session()
        self.assertIsNotNone(session_id)

        store = TraceStore(self.tmpdir)
        meta = store.load_meta(session_id)
        self.assertEqual(meta.agent_name, "claude-code")
        self.assertIn("startup", meta.command)

        events = store.load_events(session_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.SESSION_START)
        self.assertEqual(events[0].data["mode"], "claude-code-hooks")

    def test_session_end_closes_session(self):
        handle_session_start({"session_id": "test1234test5678", "source": "startup"})
        session_id = _read_active_session()

        handle_session_end({})

        store = TraceStore(self.tmpdir)
        events = store.load_events(session_id)
        end_events = [e for e in events if e.event_type == EventType.SESSION_END]
        self.assertEqual(len(end_events), 1)

        meta = store.load_meta(session_id)
        self.assertIsNotNone(meta.ended_at)
        self.assertGreater(meta.total_duration_ms, 0)

        # active session should be cleared
        self.assertIsNone(_read_active_session())

    def _end_with_stored_start(self, n, started_at, **stored):
        """End a session whose meta.json holds ``started_at``, given as JSON
        text, as another writer can leave it. Return its trace dir and ID.

        The session has a pending tool call, so the end must clear it too.
        """
        root = Path(self.tmpdir) / f"stored-start-{n}"
        os.environ["AGENT_TRACE_DIR"] = str(root)
        sid = f"storedstart{n:05d}"
        handle_session_start({"session_id": sid, "source": "startup"})
        handle_pre_tool({
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": "true"},
            "tool_use_id": "t1",
        })
        meta_path = root / sid / "meta.json"
        meta = json.loads(meta_path.read_text())
        meta.update(stored, started_at="@start@")
        meta_path.write_text(json.dumps(meta).replace('"@start@"', started_at))
        self.assertEqual(len(list(root.glob(".active-session*"))), 2)
        self.assertEqual(len(list(root.glob(".pending-calls*.json"))), 1)

        handle_session_end({"session_id": sid, "reason": "exit", "cwd": "/repo"})
        return root, sid

    def test_session_end_without_a_usable_start_still_ends_the_session(self):
        def reject(token):
            raise ValueError(f"{token} is not JSON")

        bad_starts = ('"x"', "null", "[]", "true", "NaN", "-1e308", "1e308", "4102444800.0")
        for n, started_at in enumerate(bad_starts):
            with self.subTest(started_at=started_at):
                root, sid = self._end_with_stored_start(n, started_at)

                store = TraceStore(root)
                meta = store.load_meta(sid)
                self.assertIsNotNone(meta.ended_at)
                self.assertEqual(meta.total_duration_ms, 0)
                events = store.load_events(sid)
                ends = [e for e in events if e.event_type == EventType.SESSION_END]
                self.assertEqual(len(ends), 1)
                self.assertNotIn("duration_ms", ends[0].data)
                self.assertEqual(ends[0].data, {"reason": "exit", "cwd": "/repo"})

                for line in (root / sid / "events.ndjson").read_text().splitlines():
                    json.loads(line, parse_constant=reject)
                meta_text = (root / sid / "meta.json").read_text()
                if started_at == "NaN":
                    # The end rewrites the whole record, so the stored start
                    # stays as it is. Nothing else may be a constant.
                    self.assertEqual(meta_text.count('"started_at": NaN'), 1)
                    meta_text = meta_text.replace('"started_at": NaN', '"started_at": null')
                json.loads(meta_text, parse_constant=reject)

                self.assertEqual(list(root.glob(".active-session*")), [])
                self.assertEqual(list(root.glob(".pending-calls*.json")), [])
                self.assertIsNone(_read_active_session())
                self.assertEqual(_read_pending_calls(), {})

    def test_session_end_without_a_usable_start_replaces_a_stored_total(self):
        root, sid = self._end_with_stored_start(
            0, '"x"', total_duration_ms=5000, ended_at=None
        )

        meta = TraceStore(root).load_meta(sid)
        self.assertIsNotNone(meta.ended_at)
        self.assertEqual(meta.total_duration_ms, 0)

    def test_session_end_telemetry_sends_only_a_usable_duration(self):
        started_at = time.time() - 2.0
        with patch("agent_trace.hooks._product_telemetry.capture") as capture:
            root, sid = self._end_with_stored_start(0, json.dumps(started_at))

        store = TraceStore(root)
        meta = store.load_meta(sid)
        (end,) = [e for e in store.load_events(sid) if e.event_type == EventType.SESSION_END]
        self.assertEqual(meta.total_duration_ms, (meta.ended_at - started_at) * 1000)
        self.assertEqual(end.data["duration_ms"], meta.total_duration_ms)
        capture.assert_called_once()
        event, properties = capture.call_args.args
        self.assertEqual(event, SESSION_COMPLETED)
        self.assertIsInstance(properties["duration_ms"], int)
        self.assertEqual(properties["duration_ms"], int(meta.total_duration_ms))

        for n, bad_start in enumerate(('"x"', "NaN", "4102444800.0"), start=1):
            with self.subTest(started_at=bad_start), patch(
                "agent_trace.hooks._product_telemetry.capture"
            ) as capture:
                self._end_with_stored_start(n, bad_start)

                capture.assert_called_once()
                event, properties = capture.call_args.args
                self.assertEqual(event, SESSION_COMPLETED)
                self.assertEqual(
                    properties,
                    {"provider": "claude", "capture_method": "hooks", "success": True},
                )

    def test_session_end_without_start_is_noop(self):
        _clear_active_session()
        handle_session_end({})  # should not raise

    def test_duplicate_session_end_keeps_the_first_end(self):
        sid = "dupend0000000001"
        handle_session_start({"session_id": sid, "source": "startup"})
        handle_session_end({"session_id": sid, "reason": "exit"})
        store = TraceStore(self.tmpdir)
        first = store.load_meta(sid)

        time.sleep(0.01)
        handle_session_end({"session_id": sid, "reason": "retry"})

        events = store.load_events(sid)
        ends = [e for e in events if e.event_type == EventType.SESSION_END]
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0].data["reason"], "exit")
        meta = store.load_meta(sid)
        self.assertEqual(meta.ended_at, first.ended_at)
        self.assertEqual(meta.total_duration_ms, first.total_duration_ms)

    def test_resumed_session_records_a_later_end(self):
        sid = "resumeend0000001"
        handle_session_start({"session_id": sid, "source": "startup"})
        handle_session_end({"session_id": sid})
        store = TraceStore(self.tmpdir)
        first_end = store.load_meta(sid).ended_at

        time.sleep(0.01)
        handle_session_start({"session_id": sid, "source": "resume"})
        handle_session_end({"session_id": sid})
        handle_session_end({"session_id": sid})

        events = store.load_events(sid)
        types = [e.event_type for e in events]
        self.assertEqual(types, [
            EventType.SESSION_START,
            EventType.SESSION_END,
            EventType.SESSION_START,
            EventType.SESSION_END,
        ])
        self.assertGreater(store.load_meta(sid).ended_at, first_end)

    def test_concurrent_session_ends_write_one_end(self):
        sid = "raceend000000001"
        handle_session_start({"session_id": sid, "source": "startup"})
        script = (
            "import os\n"
            "from agent_trace.hooks import handle_session_end\n"
            "wait_for_start()\n"
            "handle_session_end({'session_id': sys.argv[2]})\n"
        )
        run_concurrently(script, [[sid]] * 4)

        events = TraceStore(self.tmpdir).load_events(sid)
        ends = [e for e in events if e.event_type == EventType.SESSION_END]
        self.assertEqual(len(ends), 1)

    def test_session_end_when_another_process_removes_a_marker_first(self):
        read_text = Path.read_text
        # With a session ID in the payload, the hook clears its scoped marker,
        # then the canonical one. Without it, it is the reverse, and the first
        # read is the one that finds the session.
        for number, (scoped, kept) in enumerate(((True, 0), (False, 1))):
            with self.subTest(scoped=scoped):
                sid = f"lostmarker{number:06d}"
                handle_session_start({"session_id": sid, "source": "startup"})
                handle_pre_tool({"session_id": sid, "tool_name": "Bash", "tool_use_id": "t1"})
                root = Path(self.tmpdir)
                self.assertEqual(len(list(root.glob(".active-session*"))), 2)
                reads = []

                def read_then_lose(path, *args, **kwargs):
                    text = read_text(path, *args, **kwargs)
                    if path.name.startswith(".active-session"):
                        reads.append(path.name)
                        if len(reads) > kept:
                            path.unlink()
                    return text

                with patch.dict(os.environ), patch.object(Path, "read_text", read_then_lose):
                    if not scoped:
                        del os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"]
                    handle_session_end({"session_id": sid} if scoped else {})
                self.assertEqual(len(reads), 2 + kept)
                self.assertEqual(reads[-1] == ".active-session", scoped)
                self.assertEqual(list(root.glob(".active-session*")), [])
                self.assertEqual(list(root.glob(".run-start.*")), [])

    def test_a_marker_written_after_the_read_is_kept(self):
        new = Path(self.tmpdir) / ".active-session"
        read_text = Path.read_text

        def read_before_a_new_session(path, *args, **kwargs):
            try:
                return read_text(path, *args, **kwargs)
            except FileNotFoundError:
                new.write_text("newsession")
                raise

        with patch.dict(os.environ), patch.object(Path, "read_text", read_before_a_new_session):
            os.environ.pop("AGENT_TRACE_CLAUDE_SESSION_ID", None)
            _clear_active_session()
        self.assertEqual(new.read_text(), "newsession")

    def test_a_marker_that_goes_away_after_the_check_reads_as_none(self):
        exists = Path.exists

        def still_there(path, *args, **kwargs):
            return path.name.startswith(".active-session") or exists(path, *args, **kwargs)

        with patch.object(Path, "exists", still_there):
            self.assertIsNone(_read_active_session())
            _clear_active_session()  # should not raise


class TestHooksSessionContinuation(unittest.TestCase):
    """resume and compact SessionStart hooks continue the recorded session."""

    SID = "contsession00001"
    STARTED_AT = 1_700_000_000.0

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_TRACE_REDACT", None)
        self.store = TraceStore(tmp.name)

    def start(self, source, session_id=SID):
        handle_session_start({
            "session_id": session_id,
            "source": source,
            "model": "claude-sonnet-4-6",
        })

    def seed_meta(self, session_id=SID):
        meta = self.store.load_meta(session_id)
        meta.started_at = self.STARTED_AT
        meta.tool_calls = 3
        meta.errors = 1
        self.store.update_meta(meta)

    def start_sources(self, session_id=SID):
        return [
            event.data.get("source")
            for event in self.store.load_events(session_id)
            if event.event_type == EventType.SESSION_START
        ]

    def test_compact_keeps_existing_metadata(self):
        self.start("startup")
        self.seed_meta()
        before = asdict(self.store.load_meta(self.SID))

        self.start("compact")

        self.assertEqual(asdict(self.store.load_meta(self.SID)), before)
        self.assertEqual(self.start_sources(), ["startup", "compact"])
        self.assertEqual(_read_active_session(), self.SID)

    def test_resume_then_compact_keeps_metadata_and_reopens_session(self):
        self.start("startup")
        self.seed_meta()
        handle_session_end({"session_id": self.SID})
        ended = asdict(self.store.load_meta(self.SID))
        self.assertIsNotNone(ended["ended_at"])

        self.start("resume")
        self.start("compact")

        self.assertEqual(asdict(self.store.load_meta(self.SID)), dict(ended, ended_at=None))
        self.assertEqual(self.start_sources(), ["startup", "resume", "compact"])
        self.assertEqual(_read_active_session(), self.SID)

        handle_session_end({"session_id": self.SID})
        meta = self.store.load_meta(self.SID)
        self.assertEqual(meta.started_at, self.STARTED_AT)
        self.assertAlmostEqual(
            meta.total_duration_ms,
            (meta.ended_at - self.STARTED_AT) * 1000,
        )

    def test_compact_for_an_unrecorded_session_creates_it(self):
        self.start("compact", session_id="contsession00002")

        meta = self.store.load_meta("contsession00002")
        self.assertEqual(meta.command, "claude-code (compact)")
        self.assertIsNone(meta.ended_at)
        self.assertEqual(self.start_sources("contsession00002"), ["compact"])

    def test_sources_that_begin_a_session_replace_metadata(self):
        for source, session_id in (
            ("startup", "replacestartup01"),
            ("clear", "replaceclear0001"),
            ("fork", "replacefork00001"),
        ):
            with self.subTest(source=source):
                self.start("startup", session_id=session_id)
                self.seed_meta(session_id)

                self.start(source, session_id=session_id)

                meta = self.store.load_meta(session_id)
                self.assertNotEqual(meta.started_at, self.STARTED_AT)
                self.assertEqual(meta.tool_calls, 0)
                self.assertEqual(meta.command, f"claude-code ({source})")


class TestHooksConversationId(unittest.TestCase):
    """Hooks store the agent's full session ID for gen_ai.conversation.id."""

    NATIVE_ID = "1f0c2b9e-7d3a-4e6b-9c1d-2a3b4c5d6e7f"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_TRACE_REDACT", None)
        self.store = TraceStore(tmp.name)
        self.local_id = self.NATIVE_ID[:16]

    def test_session_start_stores_full_native_id(self):
        handle_session_start({"session_id": self.NATIVE_ID, "source": "startup"})
        meta = self.store.load_meta(self.local_id)
        self.assertEqual(meta.session_id, self.local_id)
        self.assertEqual(meta.conversation_id, self.NATIVE_ID)

    def test_resume_backfills_session_recorded_without_it(self):
        handle_session_start({"session_id": self.NATIVE_ID, "source": "startup"})
        meta = self.store.load_meta(self.local_id)
        meta.conversation_id = ""
        meta.tool_calls = 4
        self.store.update_meta(meta)

        handle_session_start({"session_id": self.NATIVE_ID, "source": "resume"})

        meta = self.store.load_meta(self.local_id)
        self.assertEqual(meta.conversation_id, self.NATIVE_ID)
        self.assertEqual(meta.tool_calls, 4)

    def test_hook_without_session_start_stores_native_id(self):
        handle_user_prompt({"session_id": self.NATIVE_ID, "prompt": "hi"})
        meta = self.store.load_meta(self.local_id)
        self.assertEqual(meta.conversation_id, self.NATIVE_ID)

    def test_native_id_is_validated(self):
        local = self.local_id
        self.assertEqual(_native_conversation_id({"session_id": self.NATIVE_ID}, local), self.NATIVE_ID)
        rejected = {
            "missing": {},
            "not a string": {"session_id": 12345},
            "empty": {"session_id": ""},
            "prefix mismatch": {"session_id": "ffffffffffffffff-other"},
            "too long": {"session_id": local + "x" * 300},
            "control character": {"session_id": local + "\n"},
        }
        for label, payload in rejected.items():
            with self.subTest(label):
                self.assertEqual(_native_conversation_id(payload, local), "")
        self.assertEqual(_native_conversation_id(None, local), "")
        self.assertEqual(_native_conversation_id({"session_id": self.NATIVE_ID}, ""), "")


class TestHooksToolCapture(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_REDACT", None)
        handle_session_start({"session_id": "tooltest12345678", "source": "startup"})
        self.session_id = _read_active_session()

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)

    def test_pre_tool_logs_tool_call(self):
        handle_pre_tool({
            "tool_name": "Bash",
            "tool_input": {"command": "npm test"},
        })

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        tool_calls = [e for e in events if e.event_type == EventType.TOOL_CALL]
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0].data["tool_name"], "Bash")
        self.assertEqual(tool_calls[0].data["arguments"]["command"], "npm test")

    def test_post_tool_logs_tool_result(self):
        handle_pre_tool({
            "tool_name": "Read",
            "tool_input": {"file_path": "/tmp/test.py"},
        })
        handle_post_tool({
            "tool_name": "Read",
            "tool_output": "print('hello')",
        }, failed=False)

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        results = [e for e in events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].data["tool_name"], "Read")
        self.assertIn("hello", results[0].data["result"])

    def test_post_tool_links_to_pre_tool(self):
        handle_pre_tool({
            "tool_name": "Edit",
            "tool_input": {"file_path": "/tmp/test.py", "old_text": "a", "new_text": "b"},
        })
        handle_post_tool({
            "tool_name": "Edit",
            "tool_output": "File edited",
        }, failed=False)

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        calls = [e for e in events if e.event_type == EventType.TOOL_CALL]
        results = [e for e in events if e.event_type == EventType.TOOL_RESULT]

        self.assertEqual(results[0].parent_id, calls[0].event_id)
        self.assertGreater(results[0].duration_ms, 0)

    def test_post_tool_failure_logs_error(self):
        handle_pre_tool({
            "tool_name": "Bash",
            "tool_input": {"command": "false"},
        })
        handle_post_tool({
            "tool_name": "Bash",
            "tool_output": "Command failed with exit code 1",
        }, failed=True)

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        errors = [e for e in events if e.event_type == EventType.ERROR]
        self.assertEqual(len(errors), 1)
        self.assertIn("failed", errors[0].data["error"])

        meta = store.load_meta(self.session_id)
        self.assertEqual(meta.errors, 1)

    def test_otlp_call_id_is_the_tool_use_id(self):
        # gen_ai.tool.call.id is the model's ID for the call (#578). A call
        # recorded without one keeps the event ID.
        read_output = {"type": "text", "file": {"filePath": "a.py", "content": "x"}}
        handle_pre_tool({"tool_name": "Read", "tool_input": {}, "tool_use_id": "toolu_01ok"})
        handle_post_tool({"tool_name": "Read", "tool_response": read_output,
                          "tool_use_id": "toolu_01ok"})
        handle_pre_tool({"tool_name": "Bash", "tool_input": {}, "tool_use_id": "toolu_01err"})
        handle_post_tool({"tool_name": "Bash", "tool_output": "out", "tool_use_id": "toolu_01err"},
                         failed=True)
        handle_pre_tool({"tool_name": "Glob", "tool_input": {}, "tool_use_id": "toolu_01open"})
        handle_pre_tool({"tool_name": "Grep", "tool_input": {}})

        store = TraceStore(self.tmpdir)
        meta = store.load_meta(self.session_id)
        events = store.load_events(self.session_id)
        calls = {e.data["tool_name"]: e.event_id for e in events
                 if e.event_type == EventType.TOOL_CALL}
        expected = {"Read": "toolu_01ok", "Bash": "toolu_01err",
                    "Glob": "toolu_01open", "Grep": calls["Grep"]}
        for convert, prefix in ((session_to_otlp_genai, "execute_tool "),
                                (session_to_otlp, "tool/")):
            with self.subTest(convert=convert.__name__):
                spans = convert(meta, events)["resourceSpans"][0]["scopeSpans"][0]["spans"]
                attrs = {
                    span["name"][len(prefix):]: {
                        a["key"]: next(iter(a["value"].values())) for a in span["attributes"]
                    }
                    for span in spans if span["name"].startswith(prefix)
                }
                self.assertEqual(
                    {tool: a["gen_ai.tool.call.id"] for tool, a in attrs.items()}, expected,
                )
                if convert is session_to_otlp_genai:
                    # The link to the stored event is unchanged.
                    self.assertEqual(
                        {tool: a["agent.strace.request.event_id"] for tool, a in attrs.items()},
                        calls,
                    )
                    # The object output is stored as JSON (#576) and exported
                    # on the span that carries the toolu_ ID.
                    self.assertEqual(
                        json.loads(attrs["Read"]["gen_ai.tool.call.result"]), read_output,
                    )

    def test_meta_tool_count_increments(self):
        for i in range(3):
            handle_pre_tool({
                "tool_name": f"Tool{i}",
                "tool_input": {},
            })

        store = TraceStore(self.tmpdir)
        meta = store.load_meta(self.session_id)
        self.assertEqual(meta.tool_calls, 3)

    def test_captures_all_tool_types(self):
        """Verify we capture non-MCP tools like Bash, Edit, Write, Read, Agent."""
        tools = ["Bash", "Edit", "Write", "Read", "Agent", "Grep", "Glob", "WebFetch"]
        for tool in tools:
            handle_pre_tool({"tool_name": tool, "tool_input": {}})

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        tool_calls = [e for e in events if e.event_type == EventType.TOOL_CALL]
        captured_tools = [e.data["tool_name"] for e in tool_calls]

        for tool in tools:
            self.assertIn(tool, captured_tools)

    def test_pre_tool_without_session_is_noop(self):
        _clear_active_session()
        handle_pre_tool({"tool_name": "Bash", "tool_input": {}})  # should not raise

    def test_large_output_truncated(self):
        handle_pre_tool({"tool_name": "Bash", "tool_input": {"command": "cat big.txt"}})
        handle_post_tool({
            "tool_name": "Bash",
            "tool_output": "x" * 5000,
        }, failed=False)

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        results = [e for e in events if e.event_type == EventType.TOOL_RESULT]
        self.assertIn("truncated", results[0].data["result"])
        self.assertLess(len(results[0].data["result"]), 2000)


class TestHooksUserPrompt(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_REDACT", None)
        handle_session_start({"session_id": "prompttest1234567", "source": "startup"})
        self.session_id = _read_active_session()

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)

    def test_user_prompt_logged(self):
        handle_user_prompt({
            "prompt": "Fix the authentication bug in src/auth.py",
        })

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        prompts = [e for e in events if e.event_type == EventType.USER_PROMPT]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0].data["prompt"], "Fix the authentication bug in src/auth.py")

    def test_multiple_prompts_logged(self):
        handle_user_prompt({"prompt": "First prompt"})
        handle_user_prompt({"prompt": "Second prompt"})
        handle_user_prompt({"prompt": "Third prompt"})

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        prompts = [e for e in events if e.event_type == EventType.USER_PROMPT]
        self.assertEqual(len(prompts), 3)
        self.assertEqual(prompts[0].data["prompt"], "First prompt")
        self.assertEqual(prompts[2].data["prompt"], "Third prompt")

    def test_empty_prompt_logged(self):
        handle_user_prompt({"prompt": ""})

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        prompts = [e for e in events if e.event_type == EventType.USER_PROMPT]
        self.assertEqual(len(prompts), 1)

    def test_prompt_without_session_is_noop(self):
        _clear_active_session()
        handle_user_prompt({"prompt": "test"})  # should not raise


class TestHooksStop(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_REDACT", None)
        handle_session_start({"session_id": "stoptest12345678", "source": "startup"})
        self.session_id = _read_active_session()

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)

    def test_stop_logs_assistant_response(self):
        handle_stop({
            "last_assistant_message": "I've fixed the bug. The issue was in the token refresh logic.",
        })

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        responses = [e for e in events if e.event_type == EventType.ASSISTANT_RESPONSE]
        self.assertEqual(len(responses), 1)
        self.assertIn("fixed the bug", responses[0].data["text"])

    def test_stop_ignores_invalid_model_values(self):
        for model in (None, "", "  ", 123, {"name": "private"}):
            handle_stop({"model": model, "last_assistant_message": "done"})
        events = TraceStore(self.tmpdir).load_events(self.session_id)
        responses = [e for e in events if e.event_type == EventType.ASSISTANT_RESPONSE]
        self.assertEqual(len(responses), 5)
        for response in responses:
            self.assertNotIn("model", response.data)

    def test_stop_skips_when_stop_hook_active(self):
        handle_stop({
            "stop_hook_active": True,
            "last_assistant_message": "Should not be logged",
        })

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        responses = [e for e in events if e.event_type == EventType.ASSISTANT_RESPONSE]
        self.assertEqual(len(responses), 0)

    def test_stop_records_marker_without_message(self):
        handle_stop({
            "last_assistant_message": "",
            "stop_reason": "end_turn",
            "transcript_path": "/tmp/transcript.jsonl",
        })

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        responses = [e for e in events if e.event_type == EventType.ASSISTANT_RESPONSE]
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0].data["hook_event"], "stop")
        self.assertEqual(responses[0].data["stop_reason"], "end_turn")
        self.assertEqual(responses[0].data["transcript_path"], "/tmp/transcript.jsonl")

    def test_stop_without_session_is_noop(self):
        _clear_active_session()
        handle_stop({"last_assistant_message": "test"})  # should not raise

    def test_full_conversation_flow(self):
        """Simulate a real Claude Code turn: prompt -> tools -> response."""
        handle_user_prompt({"prompt": "Fix the login bug"})
        handle_pre_tool({"tool_name": "Read", "tool_input": {"file_path": "/src/auth.py"}})
        handle_post_tool({"tool_name": "Read", "tool_output": "def login(): ..."}, failed=False)
        handle_pre_tool({"tool_name": "Edit", "tool_input": {"file_path": "/src/auth.py", "old_string": "a", "new_string": "b"}})
        handle_post_tool({"tool_name": "Edit", "tool_output": "File edited"}, failed=False)
        handle_stop({"last_assistant_message": "I've fixed the login bug by updating the auth logic."})

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)

        # Filter out session_start
        events = [e for e in events if e.event_type != EventType.SESSION_START]

        # Verify the full flow
        self.assertEqual(events[0].event_type, EventType.USER_PROMPT)
        self.assertEqual(events[1].event_type, EventType.TOOL_CALL)
        self.assertEqual(events[1].data["tool_name"], "Read")
        self.assertEqual(events[2].event_type, EventType.TOOL_RESULT)
        self.assertEqual(events[3].event_type, EventType.TOOL_CALL)
        self.assertEqual(events[3].data["tool_name"], "Edit")
        self.assertEqual(events[4].event_type, EventType.TOOL_RESULT)
        self.assertEqual(events[5].event_type, EventType.ASSISTANT_RESPONSE)
        self.assertIn("fixed the login bug", events[5].data["text"])


class TestHooksSubagentPhase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_REDACT", None)
        handle_session_start({"session_id": "subphase12345678", "source": "startup"})
        self.session_id = _read_active_session()
        self.payload = {
            "agent_type": "explore",
            "stop_reason": "end_turn",
            "last_assistant_message": "done",
        }

    def tearDown(self):
        _clear_active_session()
        os.environ.pop("AGENT_TRACE_DIR", None)

    def events(self):
        return TraceStore(self.tmpdir).load_events(self.session_id)

    def test_start_records_subagent_start(self):
        handle_subagent(self.payload, "start")
        (event,) = [e for e in self.events() if e.event_type == EventType.SUBAGENT_START]
        self.assertEqual(event.data["hook_event"], "subagent_start")
        self.assertNotIn("stop_reason", event.data)
        self.assertNotIn("text", event.data)
        self.assertEqual(
            [e for e in self.events() if e.event_type == EventType.SUBAGENT_STOP], []
        )

    def test_stop_records_subagent_stop(self):
        handle_subagent(self.payload, "stop")
        (event,) = [e for e in self.events() if e.event_type == EventType.SUBAGENT_STOP]
        self.assertEqual(event.data["hook_event"], "subagent_stop")
        self.assertEqual(event.data["stop_reason"], "end_turn")
        self.assertEqual(event.data["text"], "done")
        self.assertEqual(
            [e for e in self.events() if e.event_type == EventType.SUBAGENT_START], []
        )

    def test_unknown_phase_writes_no_event(self):
        before = self.events()
        for phase in ("end", "Stop", "", "subagent-stop"):
            with self.subTest(phase=phase):
                err = io.StringIO()
                with redirect_stderr(err):
                    handle_subagent(self.payload, phase)
                self.assertIn("unknown subagent phase", err.getvalue())
                self.assertEqual(len(self.events()), len(before))


class TestHooksRedaction(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_REDACT", None)
        os.environ.pop("AGENT_TRACE_NO_REDACT", None)
        handle_session_start({"session_id": "redacttest123456", "source": "startup"})
        self.session_id = _read_active_session()

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)
        os.environ.pop("AGENT_TRACE_REDACT", None)
        os.environ.pop("AGENT_TRACE_NO_REDACT", None)

    def test_secrets_redacted_in_user_prompt(self):
        handle_user_prompt({
            "prompt": "Use this API key: sk-abc123def456ghi789jkl012mno345pqr678",
        })

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        prompts = [e for e in events if e.event_type == EventType.USER_PROMPT]
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("sk-abc123", str(prompts[0].data))

    def test_no_redact_environment_opt_out_preserves_secret(self):
        os.environ["AGENT_TRACE_NO_REDACT"] = "1"
        handle_user_prompt({
            "prompt": "Use this API key: sk-abc123def456ghi789jkl012mno345pqr678",
        })

        store = TraceStore(self.tmpdir, redact=False)
        events = store.load_events(self.session_id)
        prompts = [e for e in events if e.event_type == EventType.USER_PROMPT]
        self.assertEqual(len(prompts), 1)
        self.assertIn("sk-abc123", str(prompts[0].data))

    def test_secrets_redacted_in_tool_input(self):
        handle_pre_tool({
            "tool_name": "Bash",
            "tool_input": {
                "command": "curl -H 'Authorization: Bearer sk-abc123def456ghi789jkl012mno345pqr678' https://api.example.com",
            },
        })

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        tool_calls = [e for e in events if e.event_type == EventType.TOOL_CALL]
        self.assertEqual(len(tool_calls), 1)
        # The command string should have the key redacted
        cmd = str(tool_calls[0].data)
        self.assertNotIn("sk-abc123", cmd)


class TestHooksRedactionMode(unittest.TestCase):
    """session_start records the redaction mode the hook process wrote with."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": self.tmpdir})
        env.start()
        self.addCleanup(env.stop)
        for name in (
            "AGENT_TRACE_REDACT",
            "AGENT_TRACE_NO_REDACT",
            "AGENT_STRACE_NO_REDACT",
            "AGENT_STRACE_ENDPOINT",
        ):
            os.environ.pop(name, None)

    def test_local_session_start_records_the_effective_mode(self):
        for index, (env, expected) in enumerate((
            ({}, "on"),
            ({"AGENT_TRACE_REDACT": "1"}, "on"),
            ({"AGENT_TRACE_NO_REDACT": "1"}, "off"),
            ({"AGENT_STRACE_NO_REDACT": "true"}, "off"),
            ({"AGENT_TRACE_REDACT": "1", "AGENT_TRACE_NO_REDACT": "1"}, "off"),
        )):
            session_id = f"redactmode{index:06d}"
            with self.subTest(env=env), patch.dict(os.environ, env):
                handle_session_start({"session_id": session_id, "source": "startup"})
                events = TraceStore(self.tmpdir, redact=False).load_events(session_id)
                self.assertEqual(events[0].event_type, EventType.SESSION_START)
                self.assertEqual(events[0].data["redaction"], expected)

    def test_remote_session_start_records_the_mode_it_sends_with(self):
        for index, (env, expected) in enumerate((({}, "on"), ({"AGENT_TRACE_NO_REDACT": "1"}, "off"))):
            with self.subTest(env=env), patch.dict(os.environ, {
                "AGENT_STRACE_ENDPOINT": "https://collector.invalid",
                **env,
            }), patch(
                "agent_trace.server.send_session_meta_to_endpoint", return_value=True
            ), patch(
                "agent_trace.server.send_event_to_endpoint", return_value=True
            ) as send_event:
                handle_session_start({"session_id": f"remotemode{index:06d}", "source": "startup"})

                sent = send_event.call_args.args[0]
                self.assertEqual(sent.event_type, EventType.SESSION_START)
                self.assertEqual(sent.data["redaction"], expected)


class TestHooksMetadataOnly(unittest.TestCase):
    """`hook --metadata-only` keeps structure and drops content values."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": self.tmpdir})
        env.start()
        self.addCleanup(env.stop)
        for name in (
            "AGENT_TRACE_REDACT",
            "AGENT_TRACE_NO_REDACT",
            "AGENT_STRACE_NO_REDACT",
            "AGENT_STRACE_ENDPOINT",
            "AGENT_TRACE_COPILOT_SESSION_ID",
            "AGENT_TRACE_SESSION_ID",
        ):
            os.environ.pop(name, None)

    def _hook(self, args, payload):
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            hook_main(args)

    def _run_session(self, args_prefix, session="metaonlysession01"):
        self._hook([*args_prefix, "session-start"], {
            "session_id": session,
            "source": "startup",
            "model": "test-model",
            "cwd": "/home/dev/secret-project",
            "transcript_path": "/home/dev/.claude/t.jsonl",
        })
        self._hook([*args_prefix, "user-prompt"], {
            "session_id": session,
            "prompt": "please read the customer list",
        })
        self._hook([*args_prefix, "pre-tool"], {
            "session_id": session,
            "tool_name": "Bash",
            "tool_use_id": "tool_1",
            "tool_input": {"command": "cat customers.csv", "timeout": 30},
        })
        self._hook([*args_prefix, "post-tool"], {
            "session_id": session,
            "tool_name": "Bash",
            "tool_use_id": "tool_1",
            "tool_response": {"stdout": "alice@example.com"},
        })
        self._hook([*args_prefix, "session-end"], {"session_id": session, "reason": "exit"})
        return TraceStore(self.tmpdir, redact=False).load_events(session[:16])

    def test_optional_facts_never_keep_the_command_or_output(self):
        sid = "metafacts01"
        call = {"session_id": sid, "tool_name": "Bash", "tool_use_id": "id1"}
        flags = ["--metadata-only"]
        with patch.dict(os.environ, {"AGENT_STRACE_METADATA_FACTS": "tests,truncation"}):
            self._hook([*flags, "session-start"], {"session_id": sid, "source": "startup"})
            self._hook([*flags, "pre-tool"], {
                **call, "tool_input": {"command": "/private/bin/pytest private_case.py"},
            })
            self._hook([*flags, "post-tool"], {**call, "tool_response": "private_output" * 2000})

        store = TraceStore(self.tmpdir, redact=False)
        events = {e.event_type: e for e in store.load_events(sid)}
        request, reply = events[EventType.TOOL_CALL], events[EventType.TOOL_RESULT]
        self.assertIs(request.data["is_test"], True)
        self.assertIs(reply.data["output_truncated"], True)
        self.assertEqual(request.data["arguments"], {"command": "[OMITTED]"})
        self.assertEqual(reply.data["result"], "[OMITTED]")
        self.assertEqual(reply.parent_id, request.event_id)
        # The stream projects an already minimized event a second time.
        from agent_trace.push import stream_line

        for event in (request, reply):
            outgoing = json.loads(stream_line(store, sid, event))["data"]
            self.assertEqual(outgoing, event.data)
            self.assertNotIn("private", json.dumps(outgoing))

    def test_facts_skip_unrecognized_commands_and_preserve_existing_fields(self):
        from agent_trace.hooks import metadata_only_data

        with patch.dict(os.environ, {"AGENT_STRACE_METADATA_FACTS": "tests,truncation"}):
            for name, command in [
                ("Bash", "echo 'pytest tests'"), ("Bash", "# go test ./..."),
                ("Bash", "echo ';' pytest"), ("Bash", 'echo "&&" go test'),
                ("Bash", r"echo \; pytest"), ("Bash", r"printf $'\x3b' pytest"),
                ("Bash", "pytest " + "a" * 4096),
                ("Bash", "BIN=/private/bin/pytest"), ("Bash", "echo $(pytest)"),
                ("Bash", "cat <<EOF\npytest test_file.py\nEOF"),
                ("Read", "go test ./..."), ("Bash", ["not", "text"]), (None, "pytest"),
            ]:
                data = {"tool_name": name, "arguments": {"command": command}}
                sent, _ = metadata_only_data(data, event_type="tool_call")
                self.assertNotIn("is_test", sent)
            data = {"tool_name": "Bash", "arguments": {"command": "cd 'test folder' && pytest -k 'happy path'"}}
            self.assertIs(metadata_only_data(data, event_type="tool_call")[0]["is_test"], True)
            for name in ("output_chars", "result"):
                payload = {"output_chars": 4000, "result": "x... (truncated)"}
                del payload[name]
                sent, _ = metadata_only_data(payload, event_type="tool_result")
                self.assertNotIn("output_truncated", sent)
            data = {"tool_name": "shell", "command": "npm test", "is_test": False}
            sent, _ = metadata_only_data(data, event_type="tool_call")
            self.assertIs(sent["is_test"], False)
            del data["is_test"]
            self.assertNotIn("is_test", metadata_only_data(data, event_type="user_prompt")[0])
            self.assertNotIn("is_test", metadata_only_data(data)[0])
            self.assertEqual(data["command"], "npm test")
            self.assertNotIn("is_test", data)

    def test_content_values_are_not_written(self):
        events = self._run_session(["--metadata-only"])
        raw = "".join(json.dumps(event.data) for event in events)
        for content in (
            "please read the customer list",
            "cat customers.csv",
            "alice@example.com",
            "/home/dev/secret-project",
            "t.jsonl",
        ):
            self.assertNotIn(content, raw)

        by_type = {event.event_type: event for event in events}
        start = by_type[EventType.SESSION_START].data
        self.assertEqual(start["capture"], "metadata-only")
        self.assertEqual(start["redaction"], "on")
        self.assertEqual(start["model"], "test-model")
        self.assertEqual(start["cwd"], "[OMITTED]")
        self.assertEqual(by_type[EventType.USER_PROMPT].data["prompt"], "[OMITTED]")
        self.assertTrue(by_type[EventType.USER_PROMPT].redacted)
        call = by_type[EventType.TOOL_CALL].data
        self.assertEqual(call["tool_name"], "Bash")
        self.assertEqual(call["tool_use_id"], "tool_1")
        self.assertEqual(set(call["arguments"]), {"command", "timeout"})
        self.assertEqual(call["arguments"]["command"], "[OMITTED]")
        self.assertEqual(by_type[EventType.SESSION_END].data["reason"], "exit")
        self.assertIn("duration_ms", by_type[EventType.SESSION_END].data)
        for event in events:
            self.assertEqual(event.data["capture"], "metadata-only")

    def test_redaction_is_forced_on_despite_environment(self):
        with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "1"}):
            events = self._run_session(["--metadata-only"], session="metaonlynoredact")
        start = next(e for e in events if e.event_type == EventType.SESSION_START)
        self.assertEqual(start.data["redaction"], "on")

    def test_flag_order_and_provider_are_accepted(self):
        for index, prefix in enumerate((
            ["--provider", "copilot", "--metadata-only"],
            ["--metadata-only", "--provider", "copilot"],
            ["--metadata-only", "copilot"],
        )):
            session = f"metaonlyorder{index:03d}"
            with self.subTest(prefix=prefix):
                self._hook([*prefix, "sessionStart"], {"sessionId": session, "source": "startup"})
                self._hook([*prefix, "userPromptSubmitted"], {"sessionId": session, "prompt": "hello there"})
                events = TraceStore(self.tmpdir, redact=False).load_events(session[:16])
                start = next(e for e in events if e.event_type == EventType.SESSION_START)
                prompt = next(e for e in events if e.event_type == EventType.USER_PROMPT)
                self.assertEqual(start.data["provider"], "copilot")
                self.assertEqual(start.data["capture"], "metadata-only")
                self.assertEqual(prompt.data["prompt"], "[OMITTED]")

    def test_cli_parser_accepts_metadata_only(self):
        from agent_trace.cli import main

        for index, argv in enumerate((
            ["hook", "--provider", "copilot", "--metadata-only", "sessionStart"],
            ["hook", "--metadata-only", "--provider", "copilot", "sessionStart"],
            ["hook", "--metadata-only", "session-start"],
        )):
            session = f"metaonlycli{index:05d}"
            payload = json.dumps({"session_id": session, "sessionId": session, "cwd": "/secret"})
            with self.subTest(argv=argv), patch.object(sys, "argv", ["agent-strace", *argv]), \
                    patch.object(sys, "stdin", io.StringIO(payload)):
                with self.assertRaises(SystemExit) as raised:
                    main()
                self.assertEqual(raised.exception.code, 0)
                start = TraceStore(self.tmpdir, redact=False).load_events(session[:16])[0]
                self.assertEqual(start.data["capture"], "metadata-only")
                self.assertEqual(start.data["cwd"], "[OMITTED]")

    def test_default_capture_is_unchanged(self):
        events = self._run_session([], session="fullcapturesess1")
        prompt = next(e for e in events if e.event_type == EventType.USER_PROMPT)
        self.assertEqual(prompt.data["prompt"], "please read the customer list")
        self.assertNotIn("capture", prompt.data)

    def test_conversation_id_is_kept_in_both_capture_modes(self):
        # The native session ID is an identifier, not content: metadata-only
        # keeps it so exports still join with native agent telemetry.
        from agent_trace.otlp import session_to_otlp_genai

        cases = (
            ("full", [], "session_id", "0a1b2c3d-full-4e5f-claude-000001"),
            ("metadata-only", ["--metadata-only"], "session_id", "0a1b2c3d-meta-4e5f-claude-000002"),
            ("metadata-only copilot", ["--metadata-only", "--provider", "copilot"],
             "sessionId", "9f8e7d6c-copi-4e5f-copilot-00003"),
        )
        for label, prefix, key, native in cases:
            with self.subTest(label):
                start = "sessionStart" if key == "sessionId" else "session-start"
                prompt = "userPromptSubmitted" if key == "sessionId" else "user-prompt"
                self._hook([*prefix, start], {key: native, "source": "startup"})
                self._hook([*prefix, prompt], {key: native, "prompt": "do not export me"})
                store = TraceStore(self.tmpdir, redact=False)
                meta = store.load_meta(native[:16])
                self.assertEqual(meta.conversation_id, native)
                payload = session_to_otlp_genai(meta, store.load_events(native[:16]))
                root = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
                attrs = {a["key"]: a["value"].get("stringValue") for a in root["attributes"]}
                self.assertEqual(attrs["gen_ai.conversation.id"], native)

    def test_remote_endpoint_receives_metadata_only_redacted_events(self):
        # The line and the session body are push's metadata tier's; see
        # test_push_stream.py.
        with patch.dict(os.environ, {
            "AGENT_STRACE_ENDPOINT": "https://collector.invalid",
            "AGENT_TRACE_NO_REDACT": "1",
        }), patch(
            "agent_trace.server.send_session_body_to_endpoint", return_value=True
        ) as send_body, patch(
            "agent_trace.server.send_event_line_to_endpoint", return_value=True
        ) as send_line:
            self._hook(["--metadata-only", "session-start"], {
                "session_id": "remotemetaonly01",
                "source": "startup",
                "cwd": "/home/dev/secret-project",
            })
        sent = json.loads(send_line.call_args.args[0])
        self.assertEqual(sent["data"]["redaction"], "on")
        self.assertEqual(sent["data"]["capture"], "metadata-only")
        self.assertEqual(sent["data"]["cwd"], "[OMITTED]")
        body = send_body.call_args.args[0]
        self.assertEqual(body["upload_tier"], "metadata")
        self.assertNotIn("command", body)
        self.assertEqual(body["attribution"]["working_dir"], "[OMITTED]")


def _refuse_constant(token):
    raise ValueError(f"not JSON: {token}")


class TestHooksNonFiniteNumbers(unittest.TestCase):
    """Python's json reads NaN, Infinity and 1e400 from hook stdin. The stored lines are JSON."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": self.tmpdir})
        env.start()
        self.addCleanup(env.stop)
        for name in (
            "AGENT_TRACE_REDACT",
            "AGENT_TRACE_NO_REDACT",
            "AGENT_STRACE_NO_REDACT",
            "AGENT_STRACE_ENDPOINT",
            "AGENT_TRACE_COPILOT_SESSION_ID",
            "AGENT_TRACE_SESSION_ID",
        ):
            os.environ.pop(name, None)

    def test_nan_and_overflowing_numbers_are_stored_as_null(self):
        from agent_trace.validation import validate_trace_directory

        session = "nonfinitehook001"
        for args, raw in (
            (["session-start"], json.dumps({"session_id": session, "source": "startup"})),
            (["pre-tool"], '{"session_id":"%s","tool_name":"Bash","tool_use_id":"t1",'
                           '"tool_input":{"command":"ls","limit":1e400,"ratio":NaN}}' % session),
            (["post-tool"], '{"session_id":"%s","tool_name":"Bash","tool_use_id":"t1",'
                            '"tool_input":{"command":"ls"},"tool_response":{"rows":-Infinity}}'
                            % session),
        ):
            with patch.object(sys, "stdin", io.StringIO(raw)):
                hook_main(args)

        session_dir = Path(self.tmpdir) / session
        lines = (session_dir / "events.ndjson").read_text(encoding="utf-8").splitlines()
        records = [json.loads(line, parse_constant=_refuse_constant) for line in lines]
        self.assertEqual(
            [record["event_type"] for record in records], ["session_start", "tool_call", "tool_result"]
        )
        self.assertEqual(records[1]["data"]["arguments"], {"command": "ls", "limit": None, "ratio": None})
        report = validate_trace_directory(session_dir, allow_active=True)
        self.assertNotIn("event_schema_invalid", {finding.code for finding in report.findings})


class TestHookStdinIsReadAsUtf8(unittest.TestCase):
    """Agents send the payload as UTF-8, and the hook reads it so whatever the locale.

    On Windows without PYTHONUTF8, Python decodes piped stdin with the code
    page, often cp1252. Each test wraps the payload's bytes in such a stdin.
    """

    SESSION = "utf8stdin0000001"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmpdir = tmp.name
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": self.tmpdir})
        env.start()
        self.addCleanup(env.stop)
        for name in (*_PROVIDER_ENV.values(), "AGENT_TRACE_REDACT", "AGENT_STRACE_ENDPOINT"):
            os.environ.pop(name, None)
        start = json.dumps({"session_id": self.SESSION, "source": "startup"}).encode()
        self.assertEqual(self.hook(["session-start"], start), "")

    def hook(self, args, raw, stdin=None):
        """Run hook_main with ``raw`` behind a cp1252 text stdin, or with ``stdin``; return stderr."""
        if stdin is None:
            stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="cp1252")
        err = io.StringIO()
        with patch.object(sys, "stdin", stdin), redirect_stderr(err):
            hook_main(args)
        return err.getvalue()

    def prompt(self, text):
        return json.dumps({"session_id": self.SESSION, "prompt": text}, ensure_ascii=False).encode("utf-8")

    def prompts(self):
        events = TraceStore(self.tmpdir, redact=False).load_events(self.SESSION)
        return [event.data["prompt"] for event in events if event.event_type == EventType.USER_PROMPT]

    def test_utf8_text_is_recorded_as_sent(self):
        # cp1252 read "café" as "cafÃ©", and the emoji as other characters.
        # It cannot decode the 0x81 byte of "Ё" (D0 81) at all, so that
        # payload was not recorded.
        texts = ["café", "naïve 日本語 🙂", "Ёлка"]
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(self.hook(["user-prompt"], self.prompt(text)), "")
        self.assertEqual(self.prompts(), texts)

    def test_bytes_that_are_not_utf8_are_not_recorded(self):
        # cp1252 decodes each of these bytes, so the prompts were recorded as
        # "café" and "ÿþ" though the payload was not UTF-8.
        start = b'{"session_id": "' + self.SESSION.encode() + b'", "prompt": "'
        for raw in (start + b'caf\xe9"}', start + b'\xff\xfe"}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.hook(["user-prompt"], raw), NOT_RECORDED)
        self.assertEqual(self.prompts(), [])

    def test_stdin_without_a_buffer_is_read_as_text(self):
        # A test double such as StringIO has no buffer to read bytes from.
        raw = self.prompt("café").decode("utf-8")
        self.assertEqual(self.hook(["user-prompt"], b"", stdin=io.StringIO(raw)), "")
        self.assertEqual(self.prompts(), ["café"])

    def test_nonblocking_stdin_with_nothing_to_read_is_not_recorded(self):
        # Its buffer returns None, not b"", so decoding what it returns
        # would stop the hook with a traceback.
        class NothingYet(io.BytesIO):
            def read(self, size=-1):
                return None

        stdin = io.TextIOWrapper(NothingYet(), encoding="utf-8")
        self.assertEqual(self.hook(["user-prompt"], b"", stdin=stdin), NOT_RECORDED)
        self.assertEqual(self.prompts(), [])


SUFFIX = "." * 3 + " (truncated)"


def _cut(text, limit):
    """The cut _cut_tool_output applies to already-finalised text."""
    if len(text) <= limit:
        return text
    budget = limit - len(SUFFIX)
    cut = len(text) - budget
    for _ in range(3):
        marker = f"... ({cut} characters cut) ..."
        keep = max(0, budget - len(marker))
        new_cut = len(text) - keep
        if new_cut == cut:
            break
        cut = new_cut
    marker = f"... ({cut} characters cut) ..."
    keep = max(0, budget - len(marker))
    head = keep * 3 // 5
    tail = keep - head
    return f"{text[:head]}{marker}{text[-tail:] if tail else ''}{SUFFIX}"
REDACTION_WARNING = "agent-strace: redacted secrets from trace event\n"
KEY_MARKER = redaction_marker("private-key")
SENSITIVE = redaction_marker("sensitive")
GITHUB_TOKEN = "ghp_" + "A1b2" * 9


def _cut_fields(text, limit):
    """The length and digest a cut event records of its whole output."""
    if len(text) <= limit:
        return {}
    return {
        "output_chars": len(text),
        "output_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def _as_json(value):
    """Return tool output an object sent as a hook stores it: compact JSON."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _stored_result(text):
    return TraceEvent(event_type=EventType.TOOL_RESULT, timestamp=1.0, data={"tool_name": "Bash", "result": text})


def _fake_key(label="RSA PRIVATE KEY", seed=1, size=1190):
    """Return a PEM block of random base64. The RSA default is 1675 characters."""
    text = base64.b64encode(random.Random(seed).randbytes(size)).decode()
    lines = [text[i : i + 64] for i in range(0, len(text), 64)]
    return "\n".join([f"-----BEGIN {label}-----", *lines, f"-----END {label}-----", ""])


def _too_deep_to_walk(data, *args, **kwargs):
    """Stand in for redact_data on output that nests too deep to walk."""
    if not isinstance(data, str):
        raise RecursionError("maximum recursion depth exceeded")
    return redact_data(data, *args, **kwargs)


class TestHooksRedactBeforeCut(unittest.TestCase):
    """PostToolUse redacts the raw tool output, then cuts it to 1000 or 500 characters."""

    KEY = _fake_key()
    COPILOT_SESSION = "copi0001-0000-4000-8000-000000000001"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmpdir = tmp.name
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": self.tmpdir})
        env.start()
        self.addCleanup(env.stop)
        for name in (
            *_PROVIDER_ENV.values(),
            "AGENT_TRACE_REDACT",
            "AGENT_TRACE_NO_REDACT",
            "AGENT_STRACE_NO_REDACT",
            "AGENT_STRACE_ENDPOINT",
        ):
            os.environ.pop(name, None)
        handle_session_start({"session_id": "cutredact0000001", "source": "startup"})
        self.session_id = _read_active_session()

    def last_result(self, session_id):
        events = TraceStore(self.tmpdir, redact=False).load_events(session_id)
        return [e for e in events if e.event_type in (EventType.TOOL_RESULT, EventType.ERROR)][-1]

    def post(self, output, failed=False, tool_name="Bash"):
        err = io.StringIO()
        with redirect_stderr(err):
            handle_post_tool({"tool_name": tool_name, "tool_response": output}, failed=failed)
        return self.last_result(self.session_id), err.getvalue()

    def hook(self, args, payload):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                redirect_stdout(out), redirect_stderr(err):
            hook_main(args)
        return err.getvalue()

    def assert_no_key_text(self, text, key=KEY):
        body = [line for line in key.splitlines() if not line.startswith("-----")]
        leaked = [
            line[i : i + 16]
            for line in body
            for i in range(len(line) - 15)
            if line[i : i + 16] in text
        ]
        self.assertEqual(leaked, [])

    def assert_redacted_once(self, event, err):
        self.assertTrue(event.redacted)
        self.assertEqual(err, REDACTION_WARNING)

    def test_key_in_bash_stdout(self):
        output = {"stdout": self.KEY, "stderr": "", "interrupted": False, "isImage": False}
        event, err = self.post(output)
        self.assertEqual(event.data["result"], _as_json({**output, "stdout": KEY_MARKER + "\n"}))
        self.assert_redacted_once(event, err)

    def test_key_in_read_file_content(self):
        key = _fake_key("PRIVATE KEY", seed=3, size=1218)
        file = {
            "filePath": "/home/dev/.ssh/service.pem",
            "content": key,
            "numLines": 28,
            "startLine": 1,
            "totalLines": 28,
        }
        event, err = self.post({"type": "text", "file": file}, tool_name="Read")
        self.assertEqual(
            event.data["result"],
            _as_json({"type": "text", "file": {**file, "content": KEY_MARKER + "\n"}}),
        )
        self.assert_no_key_text(event.data["result"], key)
        self.assert_redacted_once(event, err)

    def test_key_in_failed_tool_output(self):
        event, err = self.post(self.KEY + "\nerror: permission denied", failed=True)
        self.assertEqual(event.event_type, EventType.ERROR)
        self.assertEqual(event.data["error"], KEY_MARKER + "\n\nerror: permission denied")
        self.assert_redacted_once(event, err)

    def test_key_in_copilot_error(self):
        sid = self.COPILOT_SESSION
        self.hook(["--provider", "copilot", "sessionStart"], {"sessionId": sid, "source": "startup"})
        tool = {"sessionId": sid, "toolName": "bash", "toolArgs": {"command": "cat id_rsa"}}
        cases = (
            ("message", "postToolUseFailure", {"error": {"message": self.KEY}},
             KEY_MARKER + "\n"),
            ("error dict", "postToolUseFailure", {"error": {"code": "EACCES", "detail": self.KEY}},
             _as_json({"code": "EACCES", "detail": KEY_MARKER + "\n"})),
            ("failed result", "postToolUse",
             {"toolResult": {"resultType": "failure", "error": self.KEY}},
             _as_json({"resultType": "failure", "error": KEY_MARKER + "\n"})),
        )
        for label, hook_event, payload, expected in cases:
            with self.subTest(label):
                err = self.hook(["--provider", "copilot", hook_event], {**tool, **payload})
                event = self.last_result(sid[:16])
                self.assertEqual(event.event_type, EventType.ERROR)
                self.assertEqual(event.data["error"], expected)
                self.assert_redacted_once(event, err)

    def test_claude_failure_records_its_error_field(self):
        # Claude Code's PostToolUseFailure sends its text in error, with no tool_response.
        failure = {
            "session_id": self.session_id,
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Bash",
            "tool_input": {"command": "ls missing.txt"},
            "is_interrupt": False,
        }
        text = "Exit code 1\nls: missing.txt: No such file or directory"
        long_text = "Exit code 1\n" + "ls: missing.txt: No such file or directory\n" * 15
        cases = (
            ("text", {"error": text}, text, False),
            ("message", {"error": {"message": text}}, text, False),
            ("secret", {"error": "Exit code 1\n" + self.KEY}, "Exit code 1\n" + KEY_MARKER + "\n", True),
            ("long", {"error": long_text}, _cut(long_text, 500), False),
            ("no error", {}, "tool call failed", False),
            ("tool_response", {"error": text, "tool_response": "kept"}, "kept", False),
        )
        for label, payload, expected, redacted in cases:
            with self.subTest(label):
                err = self.hook(["post-tool-failure"], {**failure, **payload})
                event = self.last_result(self.session_id)
                self.assertEqual(event.event_type, EventType.ERROR)
                self.assertEqual(event.data["error"], expected)
                if redacted:
                    self.assert_redacted_once(event, err)
                else:
                    self.assertFalse(event.redacted)
                    self.assertEqual(err, "")

        sid = "metaonlyclaude01"
        self.hook(["--metadata-only", "session-start"], {"session_id": sid, "source": "startup"})
        self.hook(["--metadata-only", "post-tool-failure"], {**failure, "session_id": sid, "error": text})
        self.assertEqual(self.last_result(sid).data["error"], "[OMITTED]")

    def test_local_claude_pytest_failure_can_fit_without_the_banner(self):
        header = (
            "Exit code 1\n= test session starts =\nplatform linux -- Python 3.13, pytest-9.2.0\n"
            "rootdir: /" + "repo/" * 70 + "\ncollected 1 item\n\ntest_a.py F    [100%]\n\n"
            "=== FAILURES ===\n___ test_n ___\n"
        )
        diagnostic = (
            "\n    def test_n():\n>       assert len(rows) == 1\nE       assert 0 == 1\n\n"
            "test_a.py:7: AssertionError\n=== short test summary info ===\n"
            "FAILED test_a.py::test_n - assert 0 == 1\n=== 1 failed in 0.02s ==="
        )
        text = header + diagnostic
        self.assertGreater(len(text), 500)
        failure = {
            "session_id": self.session_id, "hook_event_name": "PostToolUseFailure",
            "tool_name": "Bash", "tool_input": {"command": "pytest"}, "is_interrupt": False, "error": text,
        }
        self.hook(["post-tool-failure"], failure)
        event = self.last_result(self.session_id)
        self.assertEqual(event.data["error"], "Exit code 1\n[pytest header omitted]\ntest_n\n" + diagnostic)
        self.assertLess(len(event.data["error"]), 500)

        for override in (
            {"is_interrupt": True}, {"tool_input": {"command": "cat output"}},
            {"error": text.replace("collected", "run-last-failure: rerun previous\ncollected")},
            {"error": text + "\n1 passed in 0.01s"}, {"error": text + "\nunfinished"},
            {"error": text.replace("0 == 1", "1" * 501)}, {"error": text.replace("FAILED ", "UNKNOWN ")},
            {"error": text.replace("- assert", "- " + GITHUB_TOKEN)},
            {"error": text.replace("FAILED ", "INTERNALERROR> error\nFAILED ")},
        ):
            with self.subTest(keys=list(override)):
                payload = {**failure, **override}
                self.hook(["post-tool-failure"], payload)
                # The plain cut of the (redacted) error, with no preview. The
                # error is redacted before the cut, so a secret-like run in
                # its tail (the token, or the 501-digit run) is a marker there.
                expected = redact_data(payload["error"])
                self.assertEqual(self.last_result(self.session_id).data["error"], _cut(expected, 500))

    def test_sensitive_key_names_in_tool_output_dict(self):
        output = {"password": "hunter2-Rz2ArIYF", "api_key": "plainbLcOBXlE3A2P"}
        event, err = self.post(output, tool_name="mcp__vault__get_secret")
        self.assertEqual(event.data["result"], _as_json({"password": SENSITIVE, "api_key": SENSITIVE}))
        self.assert_redacted_once(event, err)

    def test_first_lines_of_a_key(self):
        head = "".join(self.KEY.splitlines(keepends=True)[:12])
        output = {"stdout": head, "stderr": "", "interrupted": False, "isImage": False}
        event, err = self.post(output)
        self.assertEqual(event.data["result"], _as_json({**output, "stdout": KEY_MARKER + "\n"}))
        self.assert_redacted_once(event, err)

    def test_key_in_json_text(self):
        key = _fake_key("PRIVATE KEY", seed=4, size=1218)
        account = {
            "type": "service_account",
            "project_id": "demo-project",
            "private_key_id": "5f1c" * 10,
            "private_key": key,
            "client_email": "deploy@demo-project.iam.gserviceaccount.com",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
        text = json.dumps(account, indent=2)
        event, err = self.post([{"type": "text", "text": text}], tool_name="mcp__gcp__get_key")
        expected = json.dumps({
            **account,
            "private_key_id": redaction_marker("hex-token"),
            "private_key": KEY_MARKER + "\n",
        }, indent=2)
        self.assertEqual(event.data["result"], _as_json([{"type": "text", "text": expected}]))
        self.assert_no_key_text(event.data["result"], key)
        self.assert_redacted_once(event, err)

        # A JSON line cut inside the key by the tool itself has no END line.
        line = json.dumps({"private_key": self.KEY})[:600]
        event, err = self.post({"stdout": line, "stderr": ""})
        self.assertEqual(
            event.data["result"],
            _as_json({"stdout": '{"private_key": "' + KEY_MARKER, "stderr": ""}),
        )
        self.assert_redacted_once(event, err)

    def test_secret_in_the_tail_is_redacted_before_the_cut(self):
        # The key starts past the old 1000-char head cut, but the tail the
        # cut now keeps would carry its end; redaction before the cut
        # replaces it in both halves.
        event, err = self.post("x" * 1200 + self.KEY)
        redacted = "x" * 1200 + KEY_MARKER + "\n"
        self.assertEqual(event.data, {
            "tool_name": "Bash", "result": _cut(redacted, 1000), **_cut_fields(redacted, 1000),
        })
        self.assertNotIn(self.KEY[40:80], event.data["result"])
        self.assert_redacted_once(event, err)

    def test_text_after_a_key_fills_the_cut(self):
        listing = "$ ls\n" + "notes.txt\n" * 100
        event, err = self.post(self.KEY + listing)
        self.assertEqual(event.data["result"], _cut(KEY_MARKER + "\n" + listing, 1000))
        self.assert_redacted_once(event, err)

    def test_token_at_the_cut_flags_the_event(self):
        for failed, kept, field in (
            (False, 995, "result"),
            (True, 495, "error"),
        ):
            with self.subTest(failed=failed):
                event, err = self.post("x" * kept + GITHUB_TOKEN, failed=failed)
                limit = 500 if failed else 1000
                redacted = "x" * kept + redaction_marker("github-token")
                self.assertEqual(event.data[field], _cut(redacted, limit))
                self.assertNotIn(GITHUB_TOKEN[:12], event.data[field])
                self.assert_redacted_once(event, err)

    def test_cut_inside_a_marker_flags_the_event(self):
        # Either cut can split a marker. No full marker is left for the
        # store to find, so only the hook's flag marks the event.
        # For 3-digit cut counts, marker len is 28 and suffix len is 15.
        for failed, field in ((False, "result"), (True, "error")):
            limit = 500 if failed else 1000
            keep = limit - len(SUFFIX) - len("... (500 characters cut) ...")
            head = keep * 3 // 5
            tail = keep - head
            for cut, output, part in (
                ("head", "x" * (head - 5) + GITHUB_TOKEN + "\n" + "y" * 1000, "[REDA"),
                ("tail", "y" * 1000 + "\n" + GITHUB_TOKEN + "\n" + "z" * (tail - 8), "-token]"),
            ):
                with self.subTest(failed=failed, cut=cut):
                    event, err = self.post(output, failed=failed)
                    self.assertEqual(len(event.data[field]), limit)
                    self.assertIn(part, event.data[field])
                    self.assertNotIn("[REDACTED", event.data[field])
                    self.assertNotIn(GITHUB_TOKEN[4:12], event.data[field])
                    self.assert_redacted_once(event, err)

    def test_output_without_a_secret_stores_the_same_event(self):
        for output, failed in (
            ("ok", False),
            ("plain build output line\n" * 250, False),
            ({"stdout": "built 3 targets", "stderr": "", "exit_code": 0}, False),
            (["README.md", "setup.py"], False),
            ("compile error on line 4\n" * 40, True),
            ("", True),
        ):
            with self.subTest(output=str(output)[:24], failed=failed):
                event, err = self.post(output, failed=failed)
                text = output if isinstance(output, str) else _as_json(output)
                if failed:
                    expected = {"tool_name": "Bash", "error": _cut(text, 500) if output else "tool call failed"}
                    expected.update(_cut_fields(text, 500))
                else:
                    expected = {"tool_name": "Bash", "result": _cut(text, 1000), **_cut_fields(text, 1000)}
                self.assertEqual(event.data, expected)
                self.assertFalse(event.redacted)
                self.assertEqual(err, "")

    def test_redaction_off_stores_the_raw_cut(self):
        with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "1"}):
            event, err = self.post(self.KEY)
        self.assertEqual(event.data, {
            "tool_name": "Bash", "result": _cut(self.KEY, 1000), **_cut_fields(self.KEY, 1000),
        })
        self.assertFalse(event.redacted)
        self.assertEqual(err, "")

    def test_a_cut_records_the_length_and_digest_of_the_whole_output(self):
        for failed, field, limit in ((False, "result", 1000), (True, "error", 500)):
            for size in (limit - 1, limit, limit + 1, 20 * limit):
                text = ("line of build output\n" * (size // 21 + 1))[:size]
                with self.subTest(failed=failed, size=size):
                    event, err = self.post(text, failed=failed)
                    self.assertEqual(event.data[field], _cut(text, limit))
                    if size > limit:
                        self.assertEqual(event.data["output_chars"], size)
                        self.assertEqual(
                            event.data["output_sha256"], hashlib.sha256(text.encode()).hexdigest(),
                        )
                    else:
                        self.assertNotIn("output_chars", event.data)
                        self.assertNotIn("output_sha256", event.data)
                    self.assertEqual(err, "")

    def test_the_digest_is_of_the_redacted_output(self):
        # The token sits in the middle, which the cut drops. The digest still
        # describes the output with the token replaced, and the store's own
        # redaction pass leaves the digest alone.
        raw = "x" * 2000 + GITHUB_TOKEN + "\n" + "y" * 2000
        redacted = "x" * 2000 + redaction_marker("github-token") + "\n" + "y" * 2000
        event, _ = self.post(raw)
        self.assertEqual(event.data["result"], _cut(redacted, 1000))
        self.assertEqual(event.data["output_chars"], len(redacted))
        self.assertEqual(event.data["output_sha256"], hashlib.sha256(redacted.encode()).hexdigest())
        self.assertNotIn(GITHUB_TOKEN[4:12], json.dumps(event.data))

        # An object is digested as the compact JSON the cut is taken from.
        output = {"stdout": "x" * 2000 + GITHUB_TOKEN, "stderr": "", "exit_code": 0}
        event, _ = self.post(output)
        text = _as_json({**output, "stdout": "x" * 2000 + redaction_marker("github-token")})
        self.assertEqual(event.data["result"], _cut(text, 1000))
        self.assertEqual(event.data["output_sha256"], hashlib.sha256(text.encode()).hexdigest())

    def test_digest_of_text_that_is_not_ascii(self):
        # A lone surrogate from a JSON escape is hashed as it is, not refused.
        text = "\u00e9" * 600 + "\ud800" + "z" * 600
        event, _ = self.post(text)
        self.assertEqual(event.data["result"], _cut(text, 1000))
        self.assertEqual(event.data["output_chars"], 1201)
        self.assertEqual(
            event.data["output_sha256"],
            hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest(),
        )

    def counts(self, output, command="pytest", *, failed=False, **tool_input):
        payload = {"tool_name": "Bash", "tool_response": output, "tool_input": {"command": command, **tool_input}}
        err = io.StringIO()
        with redirect_stderr(err):
            handle_post_tool(payload, failed=failed)
        return self.last_result(self.session_id).data.get("output_counts")

    def test_a_cut_test_result_records_its_counts(self):
        text = "private output\n" * 200 + "212 passed in 4.10s\n" + "private output\n" * 200
        counted = {"found": 1, "summaries": [{"runner": "pytest", "counts": {"passed": 212}}]}
        for output in (text, {"stdout": text, "stderr": "", "interrupted": False, "isImage": False},
                       {"stdout": "", "stderr": text}):
            self.assertEqual(self.counts(output), counted)
        # The summary is in the part that the cut drops.
        self.assertNotIn("212 passed", json.dumps(self.last_result(self.session_id).data))
        # A package script can run any runner.
        self.assertEqual(self.counts(text, "cd app && npm test"), counted)
        for command in ("bash -c 'pytest -q'", "bash -lc 'timeout 60 pytest'", "timeout 600 pytest", "env FOO=1 pytest"):
            self.assertEqual(self.counts(text, command), counted)
        self.assertEqual(self.counts("x" * 5000), {"found": 0, "summaries": []})
        # A secret elsewhere in the output is redacted, and the counts stay.
        self.assertEqual(self.counts(GITHUB_TOKEN + "\n" + text), counted)
        self.assertTrue(self.last_result(self.session_id).redacted)
        with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "1"}):
            self.assertEqual(self.counts(text), counted)

    def test_other_results_record_no_counts(self):
        text = "private output\n" * 200 + "212 passed in 4.10s"
        for output, command, failed in [
            ("212 passed in 4.10s", "pytest", False),
            (text, "pytest", True),
            (text, "cat log.txt", False),
            (text, "ruff check .", False),
            (text, "bash -c 'ruff check .'", False),
            (text, "sudo -l pytest", False),
            (text, "", False),
            (text + "\n...", "pytest", False),
            ({"stdout": text, "truncated": True}, "pytest", False),
            ([text], "pytest", False),
        ]:
            with self.subTest(command=command, failed=failed, output=str(output)[-20:]):
                self.assertIsNone(self.counts(output, command, failed=failed))
        with patch("agent_trace.runner_summary.count_summaries", side_effect=RuntimeError):
            self.assertIsNone(self.counts(text))
        self.assertEqual(self.last_result(self.session_id).data["output_chars"], len(text))

    def test_a_failing_exit_code_in_the_output_leaves_no_counts(self):
        # The cut drops the code, and the counts alone would read as a pass.
        text = "private output\n" * 200 + "212 passed in 4.10s\n" + "private output\n" * 200
        for output, counted in [
            ({"output": text, "exit_code": 1}, False),
            ({"output": text, "exit_code": "1"}, False),
            ({"output": text, "is_error": True, "exit_code": 0}, False),
            (text + "Exit code: 1", False),
            ("Exit code 1\n" + text, False),
            ({"output": text, "exit_code": 0}, True),
            (text + "Exit code: 0", True),
        ]:
            with self.subTest(output=str(output)[-30:]):
                self.assertEqual(self.counts(output) is not None, counted)

    def test_a_cut_file_read_does_not_load_the_command_sorter(self):
        code = (
            "import sys; from agent_trace import hooks;"
            "hooks._output_counts('Read', {'file_path': 'a.py'}, 'x' * 5000);"
            "read = set(sys.modules); hooks._output_counts('Bash', {'command': 'pytest'}, 'x' * 5000);"
            "print(*sorted({'agent_trace.validation_commands', 'agent_trace.runner_summary'} & read),"
            " 'agent_trace.verification' in sys.modules)"
        )
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src")}
        ran = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(ran.stdout.strip(), "False", ran.stderr)

    def test_metadata_only_records_the_length_without_a_digest(self):
        sid = "metaonlycut00001"
        self.hook(["--metadata-only", "session-start"], {"session_id": sid, "source": "startup"})
        text = "build output line\n" * 200
        self.hook(["--metadata-only", "post-tool"], {
            "session_id": sid, "tool_name": "Bash", "tool_response": text, "tool_input": {"command": "pytest"},
        })
        data = self.last_result(sid).data
        self.assertEqual(data["result"], "[OMITTED]")
        self.assertEqual(data["output_chars"], len(text))
        self.assertNotIn("output_sha256", data)
        self.assertNotIn("output_counts", data)

    def post_in(self, workspace, output, failed=False):
        err = io.StringIO()
        with redirect_stderr(err):
            # The session ID: without one, only a hook in the directory the
            # session started in records into it.
            handle_post_tool(
                {"session_id": self.session_id, "tool_name": "Bash", "tool_response": output, "cwd": workspace},
                failed=failed,
            )
        return self.last_result(self.session_id), err.getvalue()

    def test_capture_settings_set_the_limits(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        config = Path(workspace.name, ".agent-strace.yaml")
        config.write_text("capture:\n  tool_output_chars: 3000\n  tool_error_chars: 200\n")
        text = "collected 40 items\n" + "test_x.py F\n" * 300 + "40 failed in 0.42s\n"
        for failed, field, limit in ((False, "result", 3000), (True, "error", 200)):
            with self.subTest(failed=failed):
                event, err = self.post_in(workspace.name, text, failed=failed)
                self.assertEqual(event.data[field], _cut(text, limit))
                self.assertEqual(len(event.data[field]), limit)
                self.assertIn("40 failed in 0.42s", event.data[field])
                self.assertEqual(event.data["output_chars"], len(text))
                self.assertEqual(err, "")
        event, _ = self.post_in(workspace.name, "x" * 2500)
        self.assertEqual(event.data, {"tool_name": "Bash", "result": "x" * 2500})

        # Without the payload cwd, the config of another directory is not read.
        event, _ = self.post("x" * 2500)
        self.assertEqual(event.data["result"], _cut("x" * 2500, 1000))

        config.write_text("capture:\n  tool_output_chars: lots\n  tool_error_chars: 10\n")
        event, err = self.post_in(workspace.name, text)
        self.assertEqual(event.data["result"], _cut(text, 1000))
        self.assertEqual(err, (
            "agent-strace: capture.tool_output_chars in .agent-strace.yaml is not a whole number;"
            " using 1000\n"
            "agent-strace: capture.tool_error_chars in .agent-strace.yaml must be from 200 to 100000;"
            " using 200\n"
        ))

    def test_pytest_preview_fits_the_error_limit(self):
        text = (
            "Exit code 1\n= test session starts =\nplatform linux -- Python 3.13, pytest-9.2.0\n"
            "rootdir: /" + "repo/" * 70 + "\ncollected 1 item\n\ntest_a.py F    [100%]\n\n"
            "=== FAILURES ===\n___ test_n ___\n"
            "\n    def test_n():\n>       assert len(rows) == 1\nE       assert 0 == 1\n\n"
            "test_a.py:7: AssertionError\n=== short test summary info ===\n"
            "FAILED test_a.py::test_n - assert 0 == 1\n=== 1 failed in 0.02s ==="
        )
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        config = Path(workspace.name, ".agent-strace.yaml")
        failure = {
            "session_id": self.session_id, "hook_event_name": "PostToolUseFailure", "cwd": workspace.name,
            "tool_name": "Bash", "tool_input": {"command": "pytest"}, "is_interrupt": False, "error": text,
        }
        for limit, expect_preview in ((300, True), (200, False), (2000, False)):
            with self.subTest(limit=limit):
                config.write_text(f"capture:\n  tool_error_chars: {limit}\n")
                self.hook(["post-tool-failure"], failure)
                error = self.last_result(self.session_id).data["error"]
                self.assertLessEqual(len(error), limit)
                if expect_preview:
                    self.assertTrue(error.startswith("Exit code 1\n[pytest header omitted]\ntest_n\n"))
                else:
                    self.assertEqual(error, _cut(text, limit))

    def test_provider_keys_in_claude_hook_output(self):
        stripe = "sk_" + "live_" + "A1b2" * 6
        google = "AI" + "za" + "Sy" + "B-_c" * 8 + "Q"
        output = {
            "stdout": "STRIPE_SECRET_KEY=" + stripe + "\nGOOGLE_API_KEY=" + google + "\n",
            "stderr": "",
            "interrupted": False,
            "isImage": False,
        }
        err = self.hook(["post-tool"], {
            "session_id": self.session_id,
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "cat .env"},
            "tool_response": output,
        })
        event = self.last_result(self.session_id)
        stdout = (
            "STRIPE_SECRET_KEY=" + redaction_marker("stripe-key")
            + "\nGOOGLE_API_KEY=" + redaction_marker("google-api-key") + "\n"
        )
        self.assertEqual(event.data["result"], _as_json({**output, "stdout": stdout}))
        self.assertNotIn(stripe[8:], event.data["result"])
        self.assertNotIn(google[4:], event.data["result"])
        self.assert_redacted_once(event, err)

    def test_metadata_only_writes_no_warning(self):
        sid = "metaonlycutkey01"
        self.hook(["--metadata-only", "session-start"], {"session_id": sid, "source": "startup"})
        err = self.hook(["--metadata-only", "post-tool"], {
            "session_id": sid,
            "tool_name": "Bash",
            "tool_response": self.KEY,
        })
        event = self.last_result(sid)
        self.assertEqual(event.data["result"], "[OMITTED]")
        self.assertTrue(event.redacted)
        self.assertEqual(err, "")

    def test_remote_endpoint_receives_the_redacted_output(self):
        sid = "remotecutkey0001"
        with patch.dict(os.environ, {"AGENT_STRACE_ENDPOINT": "https://collector.invalid"}), patch(
            "agent_trace.server.send_session_meta_to_endpoint", return_value=True
        ), patch(
            "agent_trace.server.send_event_to_endpoint", return_value=True
        ) as send_event:
            handle_session_start({"session_id": sid, "source": "startup"})
            err = io.StringIO()
            with redirect_stderr(err):
                handle_post_tool({"session_id": sid, "tool_name": "Bash", "tool_response": self.KEY})
        sent = send_event.call_args.args[0]
        self.assertEqual(sent.event_type, EventType.TOOL_RESULT)
        self.assertEqual(sent.data["result"], KEY_MARKER + "\n")
        self.assert_redacted_once(sent, err.getvalue())

    def test_agent_trace_redact_flags_a_cut_key_once(self):
        with patch.dict(os.environ, {"AGENT_TRACE_REDACT": "1"}):
            event, err = self.post(self.KEY)
        self.assertEqual(event.data["result"], KEY_MARKER + "\n")
        self.assert_redacted_once(event, err)

    def test_agent_trace_redact_flags_a_token_once(self):
        with patch.dict(os.environ, {"AGENT_TRACE_REDACT": "1"}):
            event, err = self.post("token " + GITHUB_TOKEN)
        self.assertEqual(event.data["result"], "token " + redaction_marker("github-token"))
        self.assert_redacted_once(event, err)

    def test_output_too_deep_to_walk_is_redacted_as_text(self):
        output = {"items": [{"token_value": GITHUB_TOKEN}]}
        with patch("agent_trace.hooks.redact_data", side_effect=_too_deep_to_walk):
            event, err = self.post(output)
        self.assertEqual(
            event.data["result"],
            _as_json({"items": [{"token_value": redaction_marker("github-token")}]}),
        )
        self.assert_redacted_once(event, err)

    def test_output_too_deep_to_walk_is_redacted_before_the_cut(self):
        # The token sits in the tail the cut keeps, past the head. Only the
        # hook's pass before the cut can hide it in the stored text.
        marker = redaction_marker("github-token")
        for failed, limit, field in (
            (False, 1000, "result"),
            (True, 500, "error"),
        ):
            with self.subTest(failed=failed):
                text = "x" * (limit - 20 - len('{"t":"'))
                with patch("agent_trace.hooks.redact_data", side_effect=_too_deep_to_walk):
                    event, err = self.post({"t": text + GITHUB_TOKEN}, failed=failed)
                self.assertEqual(event.data[field], _cut(_as_json({"t": text + marker}), limit))
                self.assertNotIn(GITHUB_TOKEN[:12], event.data[field])
                self.assert_redacted_once(event, err)

    def test_values_nested_deep_keep_the_tool_result(self):
        # Text that nests kept values 1200 levels deep, as in a file the agent
        # reads, once ran redaction out of stack: the hook printed an error
        # and the trace had the tool_call but no tool_result. Run the hooks as
        # agent-strace runs them, each in a process of its own.
        text = "TOKEN=" + "$(:TOKEN=" * 1200 + "x" + ")" * 1200
        output = {"stdout": text, "stderr": "", "interrupted": False, "isImage": False}
        env = _no_telemetry.without_telemetry(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_SRC), env.get("PYTHONPATH")]))
        call = {"session_id": self.session_id, "tool_name": "Bash", "tool_use_id": "nested1"}
        for event, payload in (
            ("pre-tool", {**call, "tool_input": {"command": "cat nested.txt"}}),
            ("post-tool", {**call, "tool_response": output}),
        ):
            proc = subprocess.run(
                [sys.executable, "-m", "agent_trace.entry", "hook", event],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
                timeout=120,
            )
            self.assertEqual((proc.returncode, proc.stderr), (0, ""), event)
        events = TraceStore(self.tmpdir, redact=False).load_events(self.session_id)
        calls = [e for e in events if e.event_type == EventType.TOOL_CALL]
        results = [e for e in events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].data["result"], _cut(_as_json(output), 1000))


class TestHooksObjectOutput(unittest.TestCase):
    """A tool response sent as an object is stored as compact JSON, not a Python repr."""

    BASH = {"stdout": "hi", "stderr": "", "interrupted": False, "isImage": False}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmpdir = tmp.name
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": self.tmpdir})
        env.start()
        self.addCleanup(env.stop)
        for name in (
            *_PROVIDER_ENV.values(),
            "AGENT_TRACE_REDACT",
            "AGENT_TRACE_NO_REDACT",
            "AGENT_STRACE_NO_REDACT",
            "AGENT_STRACE_ENDPOINT",
        ):
            os.environ.pop(name, None)

    def hook(self, args, payload):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                redirect_stdout(out), redirect_stderr(err):
            hook_main(args)
        return err.getvalue()

    def record(self, event_name, payload, provider=None, sid="objectoutput0001"):
        """Send one post-tool hook in a new session. Return its last result event and stderr."""
        args = ["--provider", provider] if provider else []
        self.hook([*args, "session-start"], {"session_id": sid, "source": "startup"})
        err = self.hook([*args, event_name], {"session_id": sid, **payload})
        events = TraceStore(self.tmpdir, redact=False).load_events(sid)
        results = [e for e in events if e.event_type in (EventType.TOOL_RESULT, EventType.ERROR)]
        return results[-1], err

    def test_claude_bash_object_is_stored_as_json(self):
        event, err = self.record("post-tool", {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
            "tool_response": self.BASH,
        })
        stored = event.data["result"]
        self.assertEqual(stored, '{"stdout":"hi","stderr":"","interrupted":false,"isImage":false}')
        self.assertEqual(json.loads(stored), self.BASH)
        self.assertEqual(output_text(event), "hi\n")
        self.assertEqual(parse_mapping(stored), self.BASH)
        self.assertEqual(err, "")

    def test_claude_read_object_is_stored_as_json(self):
        response = {"type": "text", "file": {
            "filePath": "/workspace/project/notes.txt",
            "content": "line-1\nline-2 café\n",
            "numLines": 3,
            "startLine": 1,
            "totalLines": 3,
        }}
        event, _ = self.record("post-tool", {
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": "/workspace/project/notes.txt"},
            "tool_response": response,
        })
        stored = event.data["result"]
        self.assertEqual(stored, _as_json(response))
        self.assertTrue(stored.startswith('{"type":"text","file":{"filePath":'))
        self.assertIn("café", stored)
        self.assertEqual(json.loads(stored), response)

    def test_codex_object_keeps_its_exit_code(self):
        for exit_code, output, event_type, field in (
            (0, "3 passed", EventType.TOOL_RESULT, "result"),
            (1, "1 failed", EventType.ERROR, "error"),
        ):
            with self.subTest(exit_code=exit_code):
                response = {"exit_code": exit_code, "output": output}
                event, _ = self.record("post-tool", {
                    "tool_name": "Bash",
                    "tool_use_id": f"call_{exit_code}",
                    "tool_response": response,
                }, provider="codex", sid=f"codexobject0000{exit_code}")
                self.assertEqual(event.event_type, event_type)
                self.assertEqual(event.data[field], _as_json(response))
                self.assertEqual(_result_status(event)[:2], ("passed" if exit_code == 0 else "failed", exit_code))
        self.assertEqual(output_text(_stored_result(_as_json({"exit_code": 0, "output": "ok"}))), "ok")

    def test_long_object_keeps_head_and_tail_within_1000_characters(self):
        response = {**self.BASH, "stdout": "build line\n" * 150}
        event, _ = self.record("post-tool", {"tool_name": "Bash", "tool_response": response})
        stored = event.data["result"]
        self.assertEqual(stored, _cut(_as_json(response), 1000))
        self.assertTrue(stored.startswith('{"stdout":"build line\\nbuild line\\n'))
        self.assertIsNone(output_text(event))

    def test_object_is_redacted_before_the_cut(self):
        # The token sits near the end of the stored text, in the tail the
        # cut keeps: a pass after the cut would see a marker, not the token
        # the hook removed before cutting.
        marker = redaction_marker("github-token")
        stdout = "x" * (990 - len('{"stdout":"'))
        response = {"stdout": stdout + GITHUB_TOKEN + "\ndone\n", "stderr": ""}
        event, err = self.record("post-tool", {"tool_name": "Bash", "tool_response": response})
        expected = _as_json({"stdout": stdout + marker + "\ndone\n", "stderr": ""})
        self.assertEqual(event.data["result"], _cut(expected, 1000))
        self.assertNotIn(GITHUB_TOKEN[:12], event.data["result"])
        self.assertTrue(event.redacted)
        self.assertEqual(err, REDACTION_WARNING)

    def test_claude_failure_object_is_stored_as_json(self):
        failure = {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Bash",
            "tool_input": {"command": "cat missing.txt"},
        }
        error = {"code": "ENOENT", "path": "missing.txt"}
        event, _ = self.record("post-tool-failure", {**failure, "error": error})
        self.assertEqual(event.event_type, EventType.ERROR)
        self.assertEqual(event.data["error"], '{"code":"ENOENT","path":"missing.txt"}')

        long_error = {"code": "ENOENT", "detail": "no such file\n" * 60}
        event, _ = self.record("post-tool-failure", {**failure, "error": long_error}, sid="objectoutput0002")
        self.assertEqual(event.data["error"], _cut(_as_json(long_error), 500))

    def test_non_json_values_are_stored_as_text(self):
        when = datetime(2026, 1, 2, tzinfo=timezone.utc)
        self.assertEqual(_cut_tool_output({"at": when, "n": None}, False), '{"at":"2026-01-02 00:00:00+00:00","n":null}')
        self.assertEqual(_cut_tool_output(None, False), "null")
        self.assertEqual(_cut_tool_output(["a", 1], True), '["a",1]')
        self.assertEqual(_cut_tool_output({}, True), "tool call failed")
        self.assertEqual(_cut_tool_output("plain text", False), "plain text")

    def test_cut_tool_output_keeps_the_final_summary_line(self):
        body = "FFFF....\n" + "test_x.py:10: AssertionError\n" * 80
        for failed, summary in (
            (True, "3 failed, 1 passed in 0.42s"),
            (False, "3 failed, 1 passed in 0.42s"),
            (False, "12 passed in 0.42s"),
            (True, "12 passed in 0.42s"),
        ):
            with self.subTest(failed=failed, summary=summary):
                text = body + summary + "\n"
                limit = 500 if failed else 1000
                cut = _cut_tool_output(text, failed)
                self.assertEqual(len(cut), limit)
                self.assertIn(summary, cut)
                self.assertTrue(cut.startswith(text[:200]))
                self.assertTrue(cut.endswith(SUFFIX))
                self.assertIn("characters cut", cut)

        # Pin literal outputs so test helper and implementation cannot drift together.
        self.assertEqual(
            _cut_tool_output("a" * 600 + "b" * 500 + "c" * 400, False),
            "a" * 574 + "... (543 characters cut) ..." + "c" * 383 + SUFFIX,
        )
        self.assertEqual(len(_cut_tool_output("x" * 501, True)), 500)

        # Trailing blank lines after the verdict do not push it out.
        text = body + "3 failed, 1 passed in 0.42s\n\n\n"
        self.assertIn("3 failed, 1 passed in 0.42s", _cut_tool_output(text, True))
        self.assertIn("3 failed, 1 passed in 0.42s", _cut_tool_output(text, False))

        # A dict payload keeps the verdict in its tail too.
        response = {"stdout": body + "3 failed, 1 passed in 0.42s\n", "exit_code": 1}
        self.assertIn("3 failed, 1 passed in 0.42s", _cut_tool_output(response, False))

        # Codex exit_code: 1 stores a truncated error with a 40% tail that keeps
        # the summary, ends with SUFFIX, and is rejected by output_text().
        codex_resp = {"output": body + "3 failed, 1 passed in 0.42s\n", "exit_code": 1}
        event, _ = self.record("post-tool", {
            "tool_name": "Bash",
            "tool_use_id": "call_codex_cut",
            "tool_response": codex_resp,
        }, provider="codex", sid="codexcutsummary1")
        self.assertEqual(event.event_type, EventType.ERROR)
        error = event.data["error"]
        self.assertEqual(len(error), 500)
        self.assertIn("3 failed, 1 passed in 0.42s", error)
        self.assertTrue(error.endswith(SUFFIX))
        self.assertIsNone(output_text(_stored_result(error)))

    def test_cut_tool_output_short_and_single_line_output(self):
        for failed in (False, True):
            with self.subTest(failed=failed):
                self.assertEqual(_cut_tool_output("3 passed in 0.42s", failed), "3 passed in 0.42s")
        self.assertEqual(_cut_tool_output("", False), "")
        self.assertEqual(_cut_tool_output("", True), "tool call failed")

        # One huge line with no newlines still truncates cleanly.
        text = "HEAD" + "x" * 5000 + "TAIL"
        for failed, limit in ((False, 1000), (True, 500)):
            with self.subTest(failed=failed, single_line=True):
                cut = _cut_tool_output(text, failed)
                self.assertEqual(len(cut), limit)
                self.assertTrue(cut.startswith("HEAD"))
                self.assertTrue(cut.endswith("TAIL" + SUFFIX))
                self.assertIn("characters cut", cut)

    def test_readers_still_parse_results_stored_before_the_fix(self):
        old = str({"stdout": "", "stderr": "Ran 2 tests in 0.0s\n\nOK", "interrupted": False, "isImage": False})
        new = _as_json({"stdout": "", "stderr": "Ran 2 tests in 0.0s\n\nOK", "interrupted": False, "isImage": False})
        for stored in (old, new):
            with self.subTest(stored=stored[:12]):
                self.assertEqual(output_text(_stored_result(stored)), "\nRan 2 tests in 0.0s\n\nOK")
                self.assertEqual(summary_outcome("unittest", _stored_result(stored)), "passed")
                self.assertEqual(parse_mapping(stored)["stderr"], "Ran 2 tests in 0.0s\n\nOK")
        self.assertEqual(_result_status(_stored_result(str({"exit_code": 1, "output": "x"})))[:2], ("failed", 1))


class TestMetadataOnlyData(unittest.TestCase):
    def test_transform_rules(self):
        from agent_trace.hooks import metadata_only_data

        data, omitted = metadata_only_data({
            "tool_name": "Edit",
            "text": "secret",
            "empty": "",
            "arguments": {"path": "/a", "content": "b"},
            "items": [1, 2],
            "count": 3,
            "flag": True,
            "nothing": None,
        })
        self.assertTrue(omitted)
        self.assertEqual(data, {
            "tool_name": "Edit",
            "text": "[OMITTED]",
            "empty": "",
            "arguments": {"path": "[OMITTED]", "content": "[OMITTED]"},
            "items": [],
            "count": 3,
            "flag": True,
            "nothing": None,
            "capture": "metadata-only",
        })

    def test_nothing_omitted_for_metadata_keys(self):
        from agent_trace.hooks import metadata_only_data

        data, omitted = metadata_only_data({"tool_name": "Bash", "duration_ms": 5})
        self.assertFalse(omitted)
        self.assertEqual(data["capture"], "metadata-only")


class TestPendingCalls(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_CLAUDE_SESSION_ID", None)

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)
        os.environ.pop("AGENT_TRACE_CLAUDE_SESSION_ID", None)

    def test_read_write_pending_calls(self):
        _write_pending_calls({"abc123": {"tool_name": "Bash", "timestamp": 1.0}})
        calls = _read_pending_calls()
        self.assertEqual(calls["abc123"]["tool_name"], "Bash")

    def test_read_empty_pending_calls(self):
        calls = _read_pending_calls()
        self.assertEqual(calls, {})

    def test_active_session_lifecycle(self):
        _write_active_session("test123")
        self.assertEqual(_read_active_session(), "test123")
        _clear_active_session()
        self.assertIsNone(_read_active_session())


class TestConcurrentToolCalls(unittest.TestCase):
    """Verify that two concurrent calls to the same tool don't collide."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_CLAUDE_SESSION_ID", None)
        handle_session_start({"session_id": "concurrent1234567", "source": "startup"})
        self.session_id = _read_active_session()

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)
        os.environ.pop("AGENT_TRACE_CLAUDE_SESSION_ID", None)

    def test_two_concurrent_same_tool_calls_linked_correctly(self):
        """Two Bash calls in flight simultaneously must each link to their own result."""
        handle_pre_tool({"tool_name": "Bash", "tool_input": {"command": "echo first"}})
        handle_pre_tool({"tool_name": "Bash", "tool_input": {"command": "echo second"}})

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        calls = [e for e in events if e.event_type == EventType.TOOL_CALL]
        self.assertEqual(len(calls), 2)

        # Resolve first call
        handle_post_tool({"tool_name": "Bash", "tool_output": "first"}, failed=False)
        # Resolve second call
        handle_post_tool({"tool_name": "Bash", "tool_output": "second"}, failed=False)

        events = store.load_events(self.session_id)
        results = [e for e in events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(results), 2)

        # Both results must have a parent_id pointing to one of the calls
        call_ids = {c.event_id for c in calls}
        for result in results:
            self.assertIn(result.parent_id, call_ids, "result must link to a call event_id")

        # The two results must link to different call events
        linked_ids = {r.parent_id for r in results}
        self.assertEqual(len(linked_ids), 2, "each result must link to a distinct call")

    def test_malformed_pending_entries_do_not_drop_the_result(self):
        """A corrupt pending entry is skipped instead of crashing the hook."""
        handle_pre_tool({"tool_name": "Bash", "tool_input": {"command": "ls"}})
        pending = _read_pending_calls()
        pending["corrupt"] = "Bash"
        pending["no_timestamp"] = {"tool_name": "Bash"}
        _write_pending_calls(pending)

        handle_post_tool({"tool_name": "Bash", "tool_output": "ok"}, failed=False)

        store = TraceStore(self.tmpdir)
        events = store.load_events(self.session_id)
        (call,) = [e for e in events if e.event_type == EventType.TOOL_CALL]
        (result,) = [e for e in events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(result.parent_id, call.event_id)
        self.assertGreaterEqual(result.duration_ms, 0)
        self.assertEqual(set(_read_pending_calls()), {"corrupt", "no_timestamp"})

    def test_pending_calls_keyed_by_event_id(self):
        """Pending calls file must use event_id as key, not tool name."""
        handle_pre_tool({"tool_name": "Read", "tool_input": {"file_path": "/a"}})
        handle_pre_tool({"tool_name": "Read", "tool_input": {"file_path": "/b"}})

        pending = _read_pending_calls()
        self.assertEqual(len(pending), 2)
        for key, val in pending.items():
            # key must look like a UUID hex fragment, not a tool name
            self.assertNotEqual(key, "Read")
            self.assertEqual(val["tool_name"], "Read")


class TestConcurrentAgentIsolation(unittest.TestCase):
    """Verify that two agents sharing AGENT_TRACE_DIR don't corrupt each other."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)
        os.environ.pop("AGENT_TRACE_CLAUDE_SESSION_ID", None)

    def test_separate_claude_sessions_use_separate_state_files(self):
        """Two Claude Code sessions must write to different .active-session files."""
        # Agent 1
        os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"] = "agent1session00001"
        handle_session_start({"session_id": "agent1session00001", "source": "startup"})
        sid1 = _read_active_session()

        # Agent 2
        os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"] = "agent2session00002"
        handle_session_start({"session_id": "agent2session00002", "source": "startup"})
        sid2 = _read_active_session()

        self.assertNotEqual(sid1, sid2)

        # Switch back to agent 1 — its session must still be intact
        os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"] = "agent1session00001"
        self.assertEqual(_read_active_session(), sid1)

    def test_ending_older_session_preserves_newer_canonical_marker(self):
        """An older concurrent session must not clear the extension pointer."""
        os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"] = "agent1session00001"
        _write_active_session("agent1session000")

        os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"] = "agent2session00002"
        _write_active_session("agent2session000")

        canonical = os.path.join(self.tmpdir, ".active-session")
        with open(canonical) as fh:
            self.assertEqual(fh.read(), "agent2session000")

        os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"] = "agent1session00001"
        _clear_active_session()
        with open(canonical) as fh:
            self.assertEqual(fh.read(), "agent2session000")

        os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"] = "agent2session00002"
        _clear_active_session()
        self.assertFalse(os.path.exists(canonical))

    def test_provider_session_state_suffix_is_hashed_and_contained(self):
        raw = "abcdefghijklmnop/../../outside-marker"
        os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"] = raw
        suffix = _state_suffix("claude")
        active = _active_session_path("claude")

        self.assertRegex(suffix, r"^\.v2\.claude\.[0-9a-f]+\.[0-9a-f]{64}$")
        self.assertEqual(active.parent, Path(self.tmpdir))
        self.assertNotIn(raw, active.name)

        handle_session_start({"session_id": raw, "source": "startup"})
        self.assertTrue(active.exists())
        self.assertFalse((Path(self.tmpdir).parent / "outside-marker").exists())

    def test_amp_state_files_name_the_whole_thread(self):
        thread = "T-019b5f3a-2c41-7d2e-9a10-5b6c7d8e9f01"
        self.addCleanup(os.environ.pop, "AGENT_TRACE_AMP_SESSION_ID", None)
        handle_session_start({"session_id": thread, "source": "startup"}, provider="amp")
        active = _active_session_path("amp")
        # Deleting a session finds its state files by this part of the name.
        self.assertEqual(bytes.fromhex(active.name.split(".")[4]).decode(), thread)

        active.unlink()  # the canonical marker is cleared without it too
        _clear_active_session("amp")
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, ".active-session")))

    def test_payload_without_an_id_stays_with_the_agent_that_started(self):
        """Another agent's hook without a session ID leaves the session alone.

        Hooks run in processes of their own, so none has a provider session
        ID in its environment, and each reads the canonical marker.
        """
        sid = "agentsession0000"
        handle_session_start({"session_id": "agentsession00001", "source": "startup"})
        store = TraceStore(self.tmpdir)
        with patch.dict(os.environ):
            for variable in _PROVIDER_ENV.values():
                os.environ.pop(variable, None)
            for provider in ("codex", "gemini", "cursor", "copilot", "opencode", "amp"):
                handle_user_prompt({"prompt": "hi"}, provider=provider)
                handle_pre_tool({"tool_name": "Bash"}, provider=provider)
                handle_post_tool({"tool_name": "Bash", "tool_output": "ok"}, provider=provider)
                handle_stop({"last_assistant_message": "done"}, provider=provider)
                handle_session_end({}, provider=provider)
            self.assertEqual([e.event_type for e in store.load_events(sid)], [EventType.SESSION_START])
            self.assertIsNone(store.load_meta(sid).ended_at)
            self.assertEqual(_read_active_session(), sid)

            handle_pre_tool({"tool_name": "Bash"})
            handle_session_end({})
        self.assertEqual(
            [e.event_type for e in store.load_events(sid)],
            [EventType.SESSION_START, EventType.TOOL_CALL, EventType.SESSION_END],
        )
        self.assertIsNotNone(store.load_meta(sid).ended_at)
        self.assertEqual(list(Path(self.tmpdir).glob(".active-session*")), [])

    def test_distinct_raw_provider_ids_cannot_collide(self):
        os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"] = "same/id"
        first = _state_suffix("claude")
        os.environ["AGENT_TRACE_CLAUDE_SESSION_ID"] = "same_id"
        second = _state_suffix("claude")
        os.environ["AGENT_TRACE_CURSOR_SESSION_ID"] = "same/id"
        third = _state_suffix("cursor")

        self.assertEqual(len({first, second, third}), 3)


_HOOK_EVENTS = {
    "claude": {"start": "SessionStart", "pre": "PreToolUse", "post": "PostToolUse", "end": "SessionEnd"},
    "codex": {"start": "SessionStart", "pre": "PreToolUse", "post": "PostToolUse", "end": "SessionEnd"},
    "copilot": {"start": "sessionStart", "pre": "preToolUse", "post": "postToolUse", "end": "sessionEnd"},
}
_SESSION_KEY = {"claude": "session_id", "codex": "session_id", "copilot": "sessionId"}
_OTHER_PROVIDER = {"claude": "codex", "codex": "copilot", "copilot": "claude"}
_SRC = Path(__file__).resolve().parents[1] / "src"


def _raw_session_id(provider, n):
    return f"{provider[:4]}{n:04d}-0000-4000-8000-{n:012d}"


class _PendingCallsHookTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / ".agent-traces"
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": str(self.root), "DO_NOT_TRACK": "1"})
        env.start()
        self.addCleanup(env.stop)
        for name in (
            *_PROVIDER_ENV.values(),
            "AGENT_TRACE_REDACT",
            "AGENT_STRACE_TENANT_ID",
            "AGENT_STRACE_WORKSPACE",
            "AGENT_STRACE_ENDPOINT",
            "AGENT_STRACE_PARENT_SESSION",
        ):
            os.environ.pop(name, None)

    def hook(self, provider, phase, payload):
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), redirect_stderr(err):
            hook_main(["--provider", provider, _HOOK_EVENTS[provider][phase]])
        self.assertEqual(err.getvalue(), "", f"{provider} {phase}")

    def run_hook(self, provider, phase, raw_sid, use_id="t1", **extra):
        payload = {_SESSION_KEY[provider]: raw_sid, **extra}
        if phase in ("pre", "post"):
            if provider == "copilot":
                payload.update({"toolName": "bash", "toolArgs": {"command": use_id}})
                if phase == "post":
                    payload["toolResult"] = {"resultType": "success", "textResultForLlm": "ok"}
            else:
                payload.update(
                    {"tool_name": "Bash", "tool_input": {"command": use_id}, "tool_use_id": use_id}
                )
                if phase == "post":
                    payload["tool_response"] = "ok"
        elif phase == "start":
            payload.setdefault("source", "startup")
        self.hook(provider, phase, payload)

    def pending_files(self):
        return sorted(path.name for path in self.root.glob(".pending-calls*.json"))

    def pending_file(self, provider, raw_sid):
        (name,) = [
            name
            for name in self.pending_files()
            if name.startswith(f".pending-calls.v2.{provider}.{raw_sid[:16].encode().hex()}.")
        ]
        return self.root / name

    def events(self, raw_sid, event_type):
        return [
            event
            for event in TraceStore(self.root).load_events(raw_sid[:16])
            if event.event_type == event_type
        ]


class TestPendingCallsCleanup(_PendingCallsHookTest):
    """Session end must not leave pending-calls state behind."""

    def test_lifecycle_leaves_no_pending_file(self):
        for provider in _HOOK_EVENTS:
            with self.subTest(provider=provider):
                sid = _raw_session_id(provider, 1)
                self.run_hook(provider, "start", sid)
                self.assertEqual(self.pending_files(), [])

                self.run_hook(provider, "pre", sid)
                pending = json.loads(self.pending_file(provider, sid).read_text())
                (call,) = self.events(sid, EventType.TOOL_CALL)
                self.assertEqual(list(pending), [call.event_id])
                self.assertEqual(pending[call.event_id]["session_id"], sid[:16])

                self.run_hook(provider, "post", sid)
                self.assertEqual(self.pending_files(), [])
                (result,) = self.events(sid, EventType.TOOL_RESULT)
                self.assertEqual(result.parent_id, call.event_id)

                self.run_hook(provider, "end", sid, reason="exit")
                self.assertEqual(self.pending_files(), [])
                self.assertTrue(self.events(sid, EventType.SESSION_END))

    def test_session_end_keeps_other_sessions_and_providers_files(self):
        for provider in _HOOK_EVENTS:
            with self.subTest(provider=provider):
                other = _OTHER_PROVIDER[provider]
                ending = _raw_session_id(provider, 2)
                sibling = _raw_session_id(provider, 3)
                foreign = _raw_session_id(other, 4)
                for p, sid in ((provider, sibling), (other, foreign), (provider, ending)):
                    self.run_hook(p, "start", sid)
                    self.run_hook(p, "pre", sid)
                kept = [self.pending_file(provider, sibling), self.pending_file(other, foreign)]
                before = {path: path.read_bytes() for path in kept}
                ending_file = self.pending_file(provider, ending)

                self.run_hook(provider, "post", ending)
                self.assertFalse(ending_file.exists())
                self.run_hook(provider, "end", ending, reason="exit")

                self.assertEqual({path: path.read_bytes() for path in kept}, before)
                self.assertEqual(sorted(path.name for path in kept), self.pending_files())
                for p, sid in ((provider, sibling), (other, foreign)):
                    self.run_hook(p, "post", sid)
                    self.run_hook(p, "end", sid, reason="exit")
                self.assertEqual(self.pending_files(), [])

    def test_unmatched_calls_are_dropped_but_stay_in_events(self):
        for provider in _HOOK_EVENTS:
            with self.subTest(provider=provider):
                sid = _raw_session_id(provider, 5)
                self.run_hook(provider, "start", sid)
                self.run_hook(provider, "pre", sid)
                self.assertTrue(self.pending_file(provider, sid).exists())

                self.run_hook(provider, "end", sid, reason="exit")
                self.assertEqual(self.pending_files(), [])
                (call,) = self.events(sid, EventType.TOOL_CALL)
                self.assertEqual(self.events(sid, EventType.TOOL_RESULT), [])
                events = TraceStore(self.root).load_events(sid[:16])
                health = assess_evidence_health(events, session_finalized=True)
                self.assertIn(
                    ("unpaired_tool_call", call.event_id),
                    {(reason.code, reason.event_id) for reason in health.reasons},
                )

                # A result arriving after the end is still recorded, unlinked,
                # and does not recreate the state file.
                self.run_hook(provider, "post", sid)
                self.assertEqual(self.pending_files(), [])
                (result,) = self.events(sid, EventType.TOOL_RESULT)
                self.assertEqual(result.parent_id, "")

    def test_session_end_without_provider_id_clears_only_this_session(self):
        for provider in _HOOK_EVENTS:
            with self.subTest(provider=provider):
                other = _OTHER_PROVIDER[provider]
                sibling = _raw_session_id(provider, 6)
                ending = _raw_session_id(provider, 7)
                local = ending[:16]
                self.run_hook(provider, "start", sibling)
                self.run_hook(provider, "pre", sibling)
                self.run_hook(provider, "start", ending)
                self.run_hook(provider, "pre", ending)
                ending_file = self.pending_file(provider, ending)

                same_local_other_provider = (
                    self.root / f".pending-calls.v2.{other}.{local.encode().hex()}.{'0' * 64}.json"
                )
                same_local_other_provider.write_text('{"x": {"tool_name": "Bash", "timestamp": 1}}')
                shared = self.root / ".pending-calls.json"
                shared.write_text(json.dumps({
                    "mine": {"session_id": local, "tool_name": "Bash", "timestamp": 1},
                    "theirs": {"session_id": "someone-else", "tool_name": "Bash", "timestamp": 1},
                }))
                kept = [self.pending_file(provider, sibling), same_local_other_provider]
                before = {path: path.read_bytes() for path in kept}

                # A new hook process: no provider session ID in env or payload.
                os.environ.pop(_PROVIDER_ENV[provider], None)
                self.hook(provider, "end", {})

                self.assertFalse(ending_file.exists())
                self.assertIsNotNone(TraceStore(self.root).load_meta(local).ended_at)
                self.assertEqual({path: path.read_bytes() for path in kept}, before)
                self.assertEqual(list(json.loads(shared.read_text())), ["theirs"])

                for path in (*kept, shared):
                    path.unlink()

    def test_hook_paths_never_nest_the_store_lock(self):
        """Pending-calls locking must not run inside another store-lock holder.

        flock is not re-entrant across file descriptors, so a nested
        acquisition, or a TraceStore built (journal recovery locks) while the
        lock is held, would deadlock a real hook process.
        """
        violations = []
        depth = [0]
        acquired = [0]
        real_lock = store_module._store_write_lock
        real_init = store_module.TraceStore.__init__

        @contextlib.contextmanager
        def guarded_lock(*args, **kwargs):
            if depth[0]:
                # Record instead of blocking forever on the real flock.
                violations.append("nested lock:\n" + "".join(traceback.format_stack(limit=8)))
                yield
                return
            depth[0] += 1
            acquired[0] += 1
            try:
                with real_lock(*args, **kwargs):
                    yield
            finally:
                depth[0] -= 1

        def guarded_init(self, *args, **kwargs):
            if depth[0]:
                violations.append("store built under lock:\n" + "".join(traceback.format_stack(limit=8)))
            real_init(self, *args, **kwargs)

        with patch.object(store_module, "_store_write_lock", guarded_lock), \
                patch.object(store_module.TraceStore, "__init__", guarded_init):
            self.test_lifecycle_leaves_no_pending_file()
            self.test_session_end_keeps_other_sessions_and_providers_files()
            self.test_unmatched_calls_are_dropped_but_stay_in_events()
            self.test_session_end_without_provider_id_clears_only_this_session()
        self.assertGreater(acquired[0], 0)
        self.assertEqual(violations, [])


@unittest.skipIf(fcntl is None, "store lock needs fcntl.flock")
class TestPendingCallsConcurrency(_PendingCallsHookTest):
    """Parallel hook processes of one session must not lose pending calls."""

    PROCESSES = 8
    TIMEOUT = 60

    def run_parallel(self, provider, phase, payloads):
        code = (
            "import io, sys\n"
            "from agent_trace.hooks import hook_main\n"
            "sys.stdin = io.StringIO(sys.argv[1])\n"
            "hook_main(sys.argv[2:])\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_SRC), env.get("PYTHONPATH")]))
        event = _HOOK_EVENTS[provider][phase]
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", code, json.dumps(payload), "--provider", provider, event],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
            )
            for payload in payloads
        ]
        deadline = time.monotonic() + self.TIMEOUT
        try:
            outputs = [
                proc.communicate(timeout=max(0.1, deadline - time.monotonic())) for proc in procs
            ]
        except subprocess.TimeoutExpired:
            for proc in procs:
                proc.kill()
                proc.communicate()
            self.fail(f"{phase} hooks did not finish within {self.TIMEOUT}s (lock deadlock?)")
        for proc, (_, stderr) in zip(procs, outputs):
            self.assertEqual((proc.returncode, stderr), (0, ""), phase)

    def test_parallel_tool_hooks_keep_every_pending_call(self):
        provider = "claude"
        sid = _raw_session_id(provider, 8)
        use_ids = [f"call-{i}" for i in range(self.PROCESSES)]

        def payload(use_id, **extra):
            return {
                "session_id": sid,
                "tool_name": "Bash",
                "tool_input": {"command": use_id},
                "tool_use_id": use_id,
                **extra,
            }

        self.run_parallel(provider, "start", [{"session_id": sid, "source": "startup"}])
        self.run_parallel(provider, "pre", [payload(use_id) for use_id in use_ids])

        calls = {event.data["tool_use_id"]: event.event_id for event in self.events(sid, EventType.TOOL_CALL)}
        self.assertEqual(sorted(calls), sorted(use_ids))
        pending = json.loads(self.pending_file(provider, sid).read_text())
        self.assertEqual(sorted(pending), sorted(calls.values()))

        self.run_parallel(
            provider, "post", [payload(use_id, tool_response="ok") for use_id in use_ids]
        )
        self.assertEqual(self.pending_files(), [])
        results = {
            event.data["tool_use_id"]: event.parent_id
            for event in self.events(sid, EventType.TOOL_RESULT)
        }
        self.assertEqual(results, calls)

        self.run_parallel(provider, "end", [{"session_id": sid, "reason": "exit"}])
        self.assertEqual(self.pending_files(), [])


@unittest.skipIf(fcntl is None, "store lock needs fcntl.flock")
class TestMetaCounterConcurrency(_PendingCallsHookTest):
    """Parallel hook processes of one session must not lose counter updates."""

    PROCESSES = 8
    HOOKS_PER_PROCESS = 6
    TOKENS = 7
    SCRIPT = (
        "import contextlib, io, json\n"
        "from agent_trace.hooks import hook_main\n"
        "provider, payload = sys.argv[2], sys.argv[3]\n"
        "events = sys.argv[4:]\n"
        "err = io.StringIO()\n"
        "wait_for_start()\n"
        "with contextlib.redirect_stderr(err):\n"
        "    for event in events:\n"
        "        sys.stdin = io.StringIO(payload)\n"
        "        hook_main(['--provider', provider, event])\n"
        "print(err.getvalue(), end='')\n"
    )

    def test_parallel_hooks_keep_every_counter_increment(self):
        provider = "codex"
        sid = _raw_session_id(provider, 9)
        local_id = sid[:16]
        self.run_hook(provider, "start", sid)
        store = TraceStore(str(self.root))
        payload = json.dumps({
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": "true"},
            "error": "boom",
            "token_usage": {"total_tokens": self.TOKENS},
        })
        events = ["PreToolUse", "PostToolUseFailure", "PostModelRequest"]
        args = [[provider, payload, *events * self.HOOKS_PER_PROCESS]] * self.PROCESSES
        outputs = run_concurrently(self.SCRIPT, args)
        self.assertEqual(outputs, [""] * self.PROCESSES)

        expected = self.PROCESSES * self.HOOKS_PER_PROCESS
        meta = store.load_meta(local_id)
        # The payload's "error" fails every tool call and every model
        # request, so each adds one error.
        self.assertEqual(
            (meta.tool_calls, meta.errors, meta.total_tokens),
            (expected, 2 * expected, expected * self.TOKENS),
        )
        recorded = store.load_events(local_id)
        self.assertEqual(
            sum(e.event_type == EventType.TOOL_CALL for e in recorded), expected
        )


_HOOK_EVENT_TYPES = {
    "session-start": EventType.SESSION_START,
    "session-end": EventType.SESSION_END,
    "pre-tool": EventType.TOOL_CALL,
    "post-tool": EventType.TOOL_RESULT,
    "post-tool-failure": EventType.ERROR,
    "user-prompt": EventType.USER_PROMPT,
    "stop": EventType.ASSISTANT_RESPONSE,
    "subagent-start": EventType.SUBAGENT_START,
    "subagent-stop": EventType.SUBAGENT_STOP,
    "post-model-request": EventType.LLM_RESPONSE,
    "file-write": EventType.FILE_WRITE,
}
# (provider, hook event, payload key, keys to the value in the event data,
# the cut a value stored as text gets). Copilot wraps a top-level file_path in
# tool_input: the event holds it two levels deeper than the payload does.
_DEEP_VALUE_CASES = (
    ("claude", "session-start", "model", ("model",), None),
    ("claude", "session-end", "reason", ("reason",), None),
    ("claude", "pre-tool", "tool_input", ("arguments",), None),
    ("copilot", "pre-tool", "file_path", ("arguments", "file_path"), None),
    ("claude", "post-tool", "tool_response", ("result",), 1000),
    ("claude", "post-tool-failure", "error", ("error",), 500),
    ("claude", "user-prompt", "prompt", ("prompt",), None),
    ("claude", "stop", "last_assistant_message", ("text",), None),
    ("claude", "subagent-stop", "agent_type", ("agent_type",), None),
    ("codex", "post-model-request", "error", ("error",), None),
    ("claude", "file-write", "diff", ("diff",), None),
)
# What a hook prints, with exit 0, when stdin holds no JSON object.
NOT_RECORDED = "agent-strace hook error: payload not recorded: it is not a JSON object\n"
# The docs review piped these through Claude, Codex and Gemini hooks.
_REVIEW_PAYLOADS = (b"not json", b"\377", b"[1,2]")


def _nested(kind, levels, leaf):
    """Return ``leaf`` inside ``levels`` arrays or objects, one in the next."""
    for _ in range(levels):
        leaf = [leaf] if kind == "array" else {"a": leaf}
    return leaf


def _nested_text(kind, levels, leaf='"deepest"'):
    """Return _nested as JSON text: json.dumps cannot write it that deep."""
    if kind == "array":
        return "[" * levels + leaf + "]" * levels
    return '{"a":' * levels + leaf + "}" * levels


def _payload_text(fields, key, value_text):
    """Return the object ``fields`` with ``key`` holding the JSON text ``value_text``."""
    return f"{json.dumps(fields)[:-1]}, {json.dumps(key)}: {value_text}}}".encode()


def _depth(value):
    """Return how many levels of objects and arrays ``value`` nests."""
    deepest, stack = 0, [(value, 1)]
    while stack:
        node, level = stack.pop()
        if isinstance(node, (dict, list)):
            deepest = max(deepest, level)
            children = node.values() if isinstance(node, dict) else node
            stack.extend((child, level + 1) for child in children)
    return deepest


class TestHooksPayloadOnStdin(unittest.TestCase):
    """No payload makes a hook print a traceback, exit nonzero or store a bad line.

    Each hook runs as agent-strace runs it, in a process of its own, with a
    scratch HOME.
    """

    SESSION = "stdinpayload0001"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.traces = root / "traces"
        home = root / "home"
        home.mkdir()
        (root / "tmp").mkdir()
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("AGENT_STRACE_", "AGENT_TRACE_"))
        }
        env.update({
            "HOME": str(home),
            "TMPDIR": str(root / "tmp"),
            "AGENT_TRACE_DIR": str(self.traces),
            "AGENT_STRACE_TELEMETRY_CONFIG": str(home / "telemetry.json"),
            "PYTHONPATH": os.pathsep.join(filter(None, [str(_SRC), os.environ.get("PYTHONPATH")])),
        })
        self.env = _no_telemetry.without_telemetry(env)
        self.sessions = 1
        self.start(self.SESSION)

    def run_hook(self, command, stdin, env=None):
        """Run ``command`` with ``stdin`` and check what it did; return its stderr."""
        proc = subprocess.run(
            command,
            input=stdin,
            capture_output=True,
            env={**self.env, **(env or {})},
            timeout=120,
        )
        stderr = proc.stderr.decode("utf-8", "replace")
        self.assertNotIn("Traceback", stderr)
        self.assertEqual(proc.returncode, 0, stderr)
        self.check_store()
        return stderr

    def hook(self, args, stdin, env=None):
        return self.run_hook([sys.executable, "-m", "agent_trace.entry", "hook", *args], stdin, env)

    def check_store(self):
        """Fail unless every stored line is whole and one the store reads back."""
        store = TraceStore(str(self.traces), redact=False)
        for path in self.traces.glob("*/events.ndjson"):
            raw = path.read_bytes()
            self.assertTrue(not raw or raw.endswith(b"\n"), path)
            for line in raw.decode("utf-8").split("\n")[:-1]:
                TraceEvent.from_json(line)
            store.load_events(path.parent.name)

    def start(self, session, provider="claude", cwd=None):
        payload = {"session_id": session, "source": "startup"}
        if cwd is not None:
            payload["cwd"] = str(cwd)
        stdin = json.dumps(payload).encode()
        self.assertEqual(self.hook(["--provider", provider, "session-start"], stdin), "")

    def new_session(self):
        self.sessions += 1
        return f"stdinpayload{self.sessions:04d}"

    def events(self, session, event_type):
        events = TraceStore(str(self.traces), redact=False).load_events(session)
        return [event for event in events if event.event_type == event_type]

    def last(self):
        return TraceStore(str(self.traces), redact=False).load_events(self.SESSION)[-1]

    def files(self):
        """Return each file in the trace store with its content."""
        return {path: path.read_bytes() for path in self.traces.rglob("*") if path.is_file()}

    def assert_writes_nothing(self, args, stdin, stderr=NOT_RECORDED, env=None):
        """Run a hook and fail unless it printed ``stderr`` and left the store as it was."""
        before = self.files()
        self.assertEqual(self.hook(args, stdin, env=env), stderr)
        self.assertEqual(self.files(), before)

    def workspace(self, name):
        path = Path(self.env["TMPDIR"]) / name
        path.mkdir()
        return path

    def test_payload_that_is_not_an_object_is_not_recorded(self):
        # It names no session. It read as an empty payload, which went to the
        # session the shared .active-session marker named. Before that,
        # _normalise_payload copied it with dict(), which raised before any
        # handler ran (a traceback and exit 1), or turned a list of pairs into
        # an object, here one that names another session.
        for stdin in (b"not json", b"[1, 2]", b'"text"', b"42", b"null", b"true", b"", b" \n",
                      b'[["session_id", "otherpayload0001"]]'):
            with self.subTest(stdin=stdin):
                self.assert_writes_nothing(["pre-tool"], stdin)
        sessions = [path.parent.name for path in self.traces.glob("*/events.ndjson")]
        self.assertEqual(sessions, [self.SESSION])
        self.assertEqual(len(self.events(self.SESSION, EventType.TOOL_CALL)), 0)

    def test_no_hook_records_a_non_object_payload(self):
        # session-start made a session with a new ID, and session-end ended
        # the active one.
        for provider in _PROVIDER_ENV:
            with self.subTest(provider=provider):
                self.assert_writes_nothing(["--provider", provider, "pre-tool"], b"[1, 2]")
        for event in _HOOK_EVENT_TYPES:
            with self.subTest(event=event):
                self.assert_writes_nothing([event], b"[1, 2]")
        self.assertIsNone(TraceStore(str(self.traces), redact=False).load_meta(self.SESSION).ended_at)

    def test_unusable_payload_after_another_agents_start_is_not_recorded(self):
        # The docs review: after a Claude Code session-start, these payloads
        # through the Claude, Codex and Gemini hooks left a tool_result and
        # two tool_call events for an unknown tool in the Claude session. Here
        # a Codex session starts last, so the canonical marker names it, and
        # a Claude session is active too.
        codex = self.new_session()
        self.start(codex, provider="codex", cwd=self.workspace("repo"))
        for provider in ("claude", "codex", "gemini"):
            for event in ("pre-tool", "post-tool"):
                for stdin in _REVIEW_PAYLOADS:
                    with self.subTest(provider=provider, event=event, stdin=stdin):
                        self.assert_writes_nothing(["--provider", provider, event], stdin)
        for session in (self.SESSION, codex):
            events = TraceStore(str(self.traces), redact=False).load_events(session)
            self.assertEqual([event.event_type for event in events], [EventType.SESSION_START])

    def test_payload_without_a_session_id_needs_the_same_agent_and_directory(self):
        # The .active-session marker holds only a session ID and every
        # provider shares it, so it named whichever session started last.
        repo, other = self.workspace("repo"), self.workspace("other")
        call = json.dumps({"tool_name": "Bash", "tool_input": {"command": "true"}, "cwd": str(repo)}).encode()
        elsewhere = json.dumps({"tool_name": "Bash", "tool_input": {"command": "true"}, "cwd": str(other)}).encode()
        linked = Path(self.env["TMPDIR"]) / "linked"
        linked.symlink_to(repo, target_is_directory=True)
        through_link = json.dumps({"tool_name": "Bash", "cwd": str(linked)}).encode()
        claude = self.new_session()
        self.start(claude, cwd=repo)
        for args, stdin in (
            (["--provider", "codex", "pre-tool"], call),
            (["--provider", "gemini", "pre-tool"], call),
            (["--provider", "copilot", "pre-tool"], call),
            (["--provider", "codex", "session-end"], call),
            (["pre-tool"], elsewhere),
        ):
            with self.subTest(args=args, stdin=stdin):
                self.assert_writes_nothing(args, stdin, stderr="")
        # The agent that started the session still records into it from its
        # directory, under any path to it.
        self.assertEqual(self.hook(["pre-tool"], call), "")
        self.assertEqual(self.hook(["pre-tool"], through_link), "")
        self.assertEqual(len(self.events(claude, EventType.TOOL_CALL)), 2)
        self.assertEqual(self.hook(["session-end"], call), "")
        self.assertIsNotNone(TraceStore(str(self.traces), redact=False).load_meta(claude).ended_at)

        # Once another agent starts, the marker names its session, so a
        # Claude payload without an ID is not recorded, not even in the Claude
        # session that is still active, and a Codex one goes to Codex.
        claude = self.new_session()
        self.start(claude, cwd=repo)
        codex = self.new_session()
        self.start(codex, provider="codex", cwd=repo)
        self.assert_writes_nothing(["pre-tool"], call, stderr="")
        self.assertEqual(self.hook(["--provider", "codex", "pre-tool"], call), "")
        self.assertEqual(len(self.events(codex, EventType.TOOL_CALL)), 1)
        self.assertEqual(self.events(claude, EventType.TOOL_CALL), [])

    def test_payload_without_a_session_id_needs_the_sessions_metadata(self):
        repo = self.workspace("repo")
        call = json.dumps({"tool_name": "Bash", "cwd": str(repo)}).encode()
        claude = self.new_session()
        self.start(claude, cwd=repo)
        meta_path = self.traces / claude / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        for name, stored in (
            ("working_dir is not text", {**meta, "attribution": {**meta["attribution"], "working_dir": [str(repo)]}}),
            ("no attribution", {**meta, "attribution": None}),
            ("agent_name is not text", {**meta, "agent_name": None}),
        ):
            with self.subTest(name):
                meta_path.write_text(json.dumps(stored), encoding="utf-8")
                self.assert_writes_nothing(["pre-tool"], call, stderr="")
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        for name, marked in (("no such session", "missingsession01"), ("not a session ID", "../outside")):
            with self.subTest(name):
                (self.traces / ".active-session").write_text(marked, encoding="utf-8")
                self.assert_writes_nothing(["pre-tool"], call, stderr="")
                self.assertFalse((self.traces / marked).exists())
        (self.traces / ".active-session").write_text(claude, encoding="utf-8")
        self.assertEqual(self.hook(["pre-tool"], call), "")
        self.assertEqual(len(self.events(claude, EventType.TOOL_CALL)), 1)

    def test_opencode_and_amp_payloads_need_a_session_id(self):
        # Unchanged: their plugins send the session ID with every hook, and
        # several of their sessions can run at once, so the active session is
        # never used for them, not even their own from the same directory.
        repo = self.workspace("repo")
        for provider, raw in (("opencode", "ses_opencodenoid01"), ("amp", "T-019b0000-0000-7000-8000-000000000001")):
            with self.subTest(provider=provider):
                self.start(raw, provider=provider, cwd=repo)
                call = {"tool_name": "bash", "tool_input": {"command": "true"}, "cwd": str(repo)}
                self.assert_writes_nothing(["--provider", provider, "pre-tool"], json.dumps(call).encode(), stderr="")
                for stdin in _REVIEW_PAYLOADS:
                    self.assert_writes_nothing(["--provider", provider, "pre-tool"], stdin)
                call["session_id"] = raw
                self.assertEqual(self.hook(["--provider", provider, "pre-tool"], json.dumps(call).encode()), "")
                local = raw if provider == "amp" else raw[:16]
                self.assertEqual(len(self.events(local, EventType.TOOL_CALL)), 1)

    def test_payload_that_cannot_be_read_is_not_recorded(self):
        # Under a UTF-8 locale such as en_US.UTF-8, stdin decodes strictly:
        # bytes that are not UTF-8 raised UnicodeDecodeError, a traceback.
        strict = {"PYTHONIOENCODING": "utf-8:strict"}
        latin1 = f'{{"session_id": "{self.SESSION}", "prompt": "caf\xe9"}}'.encode("latin-1")
        cases = [("not text", b"\xff\xfe\x00 not text", strict), ("Latin-1", latin1, strict)]
        if hasattr(sys, "get_int_max_str_digits"):
            # json.loads raises a plain ValueError for an integer with more
            # digits than int() reads, which escaped the same way.
            digits = f'{{"session_id": "{self.SESSION}", "prompt": {"1" * 5000}}}'.encode()
            cases.append(("long integer", digits, {}))
        for name, stdin, env in cases:
            with self.subTest(name):
                self.assert_writes_nothing(["user-prompt"], stdin, env=env)

    def test_payload_is_read_as_utf8_under_a_code_page(self):
        # PYTHONIOENCODING=cp1252 gives stdin the encoding it has on Windows
        # without PYTHONUTF8. The hook read "café" as "cafÃ©", dropped "Ёлка"
        # (cp1252 has no 0x81 byte) and recorded Latin-1 bytes as "café".
        cp1252 = {"PYTHONIOENCODING": "cp1252"}
        texts = ["café", "Ёлка"]
        for text in texts:
            stdin = json.dumps({"session_id": self.SESSION, "prompt": text}, ensure_ascii=False).encode()
            self.assertEqual(self.hook(["user-prompt"], stdin, env=cp1252), "")
        self.assertEqual([event.data["prompt"] for event in self.events(self.SESSION, EventType.USER_PROMPT)], texts)
        # In UTF-8 mode and under the C locale, stdin decodes with
        # surrogateescape, so the Latin-1 byte was stored as "caf\udce9".
        latin1 = f'{{"session_id": "{self.SESSION}", "prompt": "caf\xe9"}}'.encode("latin-1")
        for env in (cp1252, {"PYTHONIOENCODING": "utf-8:surrogateescape"}):
            with self.subTest(env=env):
                self.assert_writes_nothing(["user-prompt"], latin1, env=env)

    @unittest.skipIf(os.name == "nt", "closes stdin with a POSIX shell")
    def test_closed_stdin_is_not_recorded(self):
        # With file descriptor 0 closed, sys.stdin is None, so reading it
        # raised AttributeError.
        command = ["/bin/sh", "-c", 'exec "$0" -m agent_trace.entry hook pre-tool <&-', sys.executable]
        before = self.files()
        self.assertEqual(self.run_hook(command, b""), NOT_RECORDED)
        self.assertEqual(self.files(), before)

    def test_stdin_that_cannot_be_read_is_not_recorded(self):
        # Reading a file opened only for writing raises OSError (EBADF).
        path = Path(self.env["TMPDIR"]) / "write-only"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT)
        self.addCleanup(os.close, fd)
        before = self.files()
        proc = subprocess.run(
            [sys.executable, "-m", "agent_trace.entry", "hook", "pre-tool"],
            stdin=fd, capture_output=True, env=self.env, timeout=120,
        )
        self.assertEqual((proc.returncode, proc.stderr), (0, NOT_RECORDED.encode()))
        self.assertEqual(self.files(), before)

    def test_value_nested_too_deeply_is_replaced(self):
        # 500 levels: json.loads reads that on every supported Python. Most
        # events store such a value as sent, so the event nested more than
        # MAX_EVENT_DEPTH levels and the store refused it: the hook printed
        # an error and the trace lost the event. Now the event keeps the
        # value down to MAX_EVENT_DEPTH levels, and a value that fits is
        # stored as it was. Copilot's file_path is cut one level sooner, as
        # the event wraps it in tool_input. A tool's output and error are
        # stored as text, which earlier versions never cut by depth. Only
        # the cut made as the payload is read, past 2 * MAX_EVENT_DEPTH
        # levels, reaches them: it changes the stored text at 500 levels,
        # and leaves it as it was at the most it keeps.
        for provider, event, key, path, limit in _DEEP_VALUE_CASES:
            keep = 127 - len(path) if limit is None else 2 * MAX_EVENT_DEPTH - 1
            for kind in ("array", "object"):
                cases = [(500, _nested(kind, keep, NESTED_TOO_DEEPLY))]
                if event == "pre-tool":
                    cases.append((keep, _nested(kind, keep, "deepest")))
                    cases.append((keep + 1, _nested(kind, keep, NESTED_TOO_DEEPLY)))
                if limit is not None:
                    cases.append((keep, _nested(kind, keep, "deepest")))
                for levels, kept in cases:
                    with self.subTest(provider=provider, event=event, kind=kind, levels=levels):
                        session = self.new_session()
                        if event == "session-end":
                            self.start(session)
                        fields = {"session_id": session, "tool_name": "Bash"}
                        stdin = _payload_text(fields, key, _nested_text(kind, levels))
                        self.assertEqual(self.hook(["--provider", provider, event], stdin), "")
                        (stored,) = self.events(session, _HOOK_EVENT_TYPES[event])
                        value = stored.data
                        for name in path:
                            value = value[name]
                        self.assertEqual(value, kept if limit is None else _cut(_as_json(kept), limit))
                        if event == "pre-tool":
                            self.assertEqual(_depth(json.loads(stored.to_json())), MAX_EVENT_DEPTH)

    def test_every_deep_value_is_cut(self):
        # The walk reaches every branch: two deep siblings in an object and
        # in an array, a command that _normalise_payload wraps and a tool
        # input it lifts one level. The placeholder is the documented text.
        placeholder = "[NESTED TOO DEEPLY]"
        deep = _nested_text("array", 300)
        cut = _nested("array", 125, placeholder)
        for name, provider, key, value, path, kept in (
            ("object", "claude", "tool_input", f'{{"a": {deep}, "b": {deep}}}', ("arguments",), {"a": cut, "b": cut}),
            ("array", "claude", "tool_input", f"[{deep}, {deep}]", ("arguments",), [cut, cut]),
            ("command", "cursor", "command", deep, ("arguments", "command"), cut),
            ("lifted", "gemini", "tool", f'{{"input": {deep}}}', ("arguments",), _nested("array", 126, placeholder)),
        ):
            with self.subTest(name):
                session = self.new_session()
                fields = {"session_id": session} if name == "command" else {"session_id": session, "tool_name": "Bash"}
                stdin = _payload_text(fields, key, value)
                self.assertEqual(self.hook(["--provider", provider, "pre-tool"], stdin), "")
                (stored,) = self.events(session, EventType.TOOL_CALL)
                value = stored.data
                for step in path:
                    value = value[step]
                self.assertEqual(value, kept)
                self.assertEqual(_depth(json.loads(stored.to_json())), MAX_EVENT_DEPTH)

    def test_value_nested_too_deeply_keeps_no_secret(self):
        # Redaction walks what the cut keeps, and what it drops is not
        # stored at all.
        token = json.dumps(GITHUB_TOKEN)
        for env in ({}, {"AGENT_TRACE_REDACT": "1"}):
            for kind in ("array", "object"):
                with self.subTest(env=env, kind=kind):
                    session = self.new_session()
                    value = f'{{"note": {token}, "deep": {_nested_text(kind, 500, token)}}}'
                    stdin = _payload_text({"session_id": session, "tool_name": "Bash"}, "tool_input", value)
                    self.assertEqual(self.hook(["pre-tool"], stdin, env=env), REDACTION_WARNING)
                    (call,) = self.events(session, EventType.TOOL_CALL)
                    self.assertEqual(call.data["arguments"], {
                        "note": redaction_marker("github-token"),
                        "deep": _nested(kind, 125, NESTED_TOO_DEEPLY),
                    })
                    self.assertTrue(call.redacted)
                    stored = (self.traces / session / "events.ndjson").read_text(encoding="utf-8")
                    self.assertNotIn(GITHUB_TOKEN, stored)

    def test_value_beside_a_deep_tool_output_is_redacted(self):
        # A tool output too deep for the redactor raised RecursionError, and
        # the hook then redacted the output as JSON text, where a key name no
        # longer marks its value: a "password" beside it was stored as sent.
        # That was from about 490 levels of arrays (980 of objects) on 3.10
        # and 3.11, and about 985 levels on 3.12 and later. 600 levels parse
        # on every supported Python; 1500 parse on 3.12 and later, and before
        # that the payload cannot be read, so it is not recorded.
        password = "hunter2-plain-pw"
        for levels in (600, 1500):
            for kind in ("array", "object"):
                with self.subTest(levels=levels, kind=kind):
                    session = self.new_session()
                    value = f'{{"password": "{password}", "deep": {_nested_text(kind, levels)}}}'
                    fields = {"session_id": session, "tool_name": "Bash", "tool_use_id": "deep1"}
                    sizes = {path: path.stat().st_size for path in self.traces.glob("*/events.ndjson")}
                    stderr = self.hook(["post-tool"], _payload_text(fields, "tool_response", value))
                    for path in self.traces.glob("*/events.ndjson"):
                        with path.open("rb") as written:
                            written.seek(sizes.get(path, 0))
                            self.assertNotIn(password.encode(), written.read())
                    if (self.traces / session).exists() or levels == 600:
                        (result,) = self.events(session, EventType.TOOL_RESULT)
                        self.assertTrue(result.data["result"].startswith('{"password":"[REDACTED:sensitive]",'))
                        self.assertEqual(stderr, REDACTION_WARNING)

    def test_cost_too_large_for_a_float(self):
        # math.isfinite raised OverflowError for an OpenCode cost too large
        # for a float, in _normalise_payload, before the handlers' try: a
        # traceback and exit 1. The request is recorded without a cost.
        for cost in ("1" + "0" * 400, "-" + "1" * 400):
            with self.subTest(cost=cost[:5]):
                stdin = f'{{"session_id": "{self.SESSION}", "model": {{"id": "m"}}, "cost": {cost}}}'.encode()
                self.assertEqual(self.hook(["--provider", "opencode", "post-model-request"], stdin), "")
                self.assertEqual(self.last().data, {"hook_event": "post_model_request", "provider": "opencode", "model": "m"})

    def test_amp_exit_code_survives_the_cut_and_metadata_only(self):
        for flags in ((), ("--metadata-only",)):
            for event, code, outcome in (("post-tool", 0, "passed"), ("post-tool-failure", 2, "failed")):
                with self.subTest(flags=flags, code=code):
                    payload = {"session_id": self.SESSION, "tool_name": "shell_command", "exit_code": code,
                               "tool_input": {"command": "make test"}, "tool_response": "line\n" * 5000}
                    self.hook(["--provider", "amp", *flags, event], json.dumps(payload).encode())
                    self.assertEqual(tool_result_status(self.last()), (outcome, code, ""))

    def test_only_a_whole_amp_exit_code_is_stored(self):
        payload = {"session_id": self.SESSION, "tool_name": "shell_command",
                   "tool_input": {"command": "make test"}, "tool_response": "ok"}
        for provider, code in (("amp", True), ("amp", "2"), ("amp", None), ("claude", 2)):
            with self.subTest(provider=provider, code=code):
                self.hook(["--provider", provider, "post-tool"], json.dumps({**payload, "exit_code": code}).encode())
                self.assertNotIn("exit_code", self.last().data)

    def test_an_amp_command_without_an_exit_code_is_unknown(self):
        # It went on in the background, or timed out on the Mac. The last line is only what it printed.
        for tool in ("shell_command", "mac_shell"):
            for flags in ((), ("--metadata-only",)):
                with self.subTest(tool=tool, flags=flags):
                    payload = {"session_id": self.SESSION, "tool_name": tool,
                               "tool_input": {"command": "make test"}, "tool_response": "running\nExit code 0"}
                    self.hook(["--provider", "amp", *flags, "post-tool"], json.dumps(payload).encode())
                    self.assertEqual(tool_result_status(self.last()), ("unknown", None, "no exit code recorded"))
                    # A call that Amp reports as cancelled or failed is not unknown, and other agents' results are read as before.
                    payload["tool_response"] = "cancelled"
                    self.hook(["--provider", "amp", *flags, "post-tool-failure"], json.dumps(payload).encode())
                    self.assertEqual(tool_result_status(self.last())[0], "failed")
                    self.hook(["--provider", "codex", *flags, "post-tool"], json.dumps(payload).encode())
                    self.assertNotIn("background_shell", self.last().data)

    def test_amp_threads_keep_their_whole_id(self):
        # The first 16 characters are the creation time, the same for both.
        one, two = "T-019b5f3a-2c41-7d2e-9a10-5b6c7d8e9f01", "T-019b5f3a-2c41-7f00-8c11-0a1b2c3d4e02"
        def send(event, **payload):
            self.hook(["--provider", "amp", event], json.dumps(payload).encode())
        store = TraceStore(self.traces)
        for thread in (one, two):
            send("session-start", session_id=thread, source="startup")
            send("user-prompt", session_id=thread, prompt=thread)
        send("session-end", session_id=one, reason="done")
        send("session-start", session_id=one, source="resume")
        for thread in (one, two):
            meta = store.load_meta(thread)
            self.assertEqual((meta.conversation_id, meta.ended_at), (thread, None))
            self.assertEqual([e.data["prompt"] for e in store.load_events(thread)
                              if e.event_type == EventType.USER_PROMPT], [thread])
        # A payload cut short names no thread, so it must not end the last one started.
        for event, stdin in (("user-prompt", b"not json"), ("session-end", b'{"session_id": "T-019b')):
            self.hook(["--provider", "amp", event], stdin)
        for thread, events in ((one, 4), (two, 2)):
            self.assertIsNone(store.load_meta(thread).ended_at)
            self.assertEqual(len(store.load_events(thread)), events)

    def test_payload_too_deep_to_parse(self):
        # Python 3.10 raises RecursionError on JSON past about 1000 levels,
        # which was a traceback and exit 1; 3.14 reads about 100000. A
        # payload it cannot parse, or that is an array, is not recorded. An
        # object it parses is recorded with the value cut. The payload that is
        # one deep object names no session or tool, so it goes to the active
        # session of the same agent and directory as a call to no known tool.
        fields = {"session_id": self.SESSION, "tool_name": "Bash"}
        for levels in (2000, 100000):
            for kind in ("array", "object"):
                cut = {"tool_name": "Bash", "arguments": _nested(kind, 126, NESTED_TOO_DEEPLY)}
                for nested, stdin, parsed in (
                    ("payload", _nested_text(kind, levels).encode(), {"tool_name": "unknown", "arguments": {}}),
                    ("value", _payload_text(fields, "tool_input", _nested_text(kind, levels)), cut),
                ):
                    with self.subTest(levels=levels, kind=kind, nested=nested):
                        calls = self.events(self.SESSION, EventType.TOOL_CALL)
                        stderr = self.hook(["pre-tool"], stdin)
                        if stderr or (nested, kind) == ("payload", "array"):
                            self.assertEqual(stderr, NOT_RECORDED)
                            self.assertEqual(self.events(self.SESSION, EventType.TOOL_CALL), calls)
                        else:
                            self.assertEqual(self.last().data, parsed)


class TestHookEventLists(unittest.TestCase):
    """The usage line and `hook --help` name every event the hook handles."""

    def hook_error(self, args):
        err = io.StringIO()
        with redirect_stderr(err), patch.object(sys, "stdin", io.StringIO("{}")):
            with self.assertRaises(SystemExit) as ctx:
                hook_main(args)
        self.assertEqual(ctx.exception.code, 1)
        return err.getvalue()

    def test_usage_and_help_list_the_events_the_hook_takes(self):
        import argparse

        from agent_trace.cli import build_parser

        handled = self.hook_error(["no-such-event"]).split("Valid events: ", 1)[1].strip().split(", ")
        usage = self.hook_error([]).split("Events: ", 1)[1].strip().split(", ")
        # `agent-strace hook` with no event: the CLI always passes --provider.
        cli_usage = self.hook_error(["--provider", "claude"]).split("Events: ", 1)[1].strip().split(", ")
        commands = next(
            action for action in build_parser()._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        event = next(action for action in commands.choices["hook"]._actions if action.dest == "event")
        listed = event.help.split("hook event: ", 1)[1].split(", ")

        self.assertIn("file-write", handled)
        self.assertEqual(usage, handled)
        self.assertEqual(cli_usage, handled)
        self.assertEqual(listed, handled)


if __name__ == "__main__":
    unittest.main()
