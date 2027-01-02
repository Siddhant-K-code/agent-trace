"""Tests for Claude Code JSONL import."""

import argparse
import contextlib
import errno
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import jsonl_import
from agent_trace.cli import cmd_stats
from agent_trace.cost import build_provider_cost_report, estimate_cost
from agent_trace.jsonl_import import cmd_import, discover_claude_sessions, import_jsonl
from agent_trace.models import EventType
from agent_trace.otlp import _ts_to_nanos, session_to_otlp, session_to_otlp_genai
from agent_trace.reviewability import LinkedSession, Threshold, build_report
from agent_trace.session_outcome import behavior_analysis
from agent_trace.store import TraceStore
from agent_trace.tenancy import delete_tenant_data, enumerate_trace_stores
from agent_trace.validation import validate_trace_directory


class TestJSONLImport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.store = TraceStore(self.tmpdir)

    def _write_jsonl(self, entries):
        """Write entries to a temp JSONL file."""
        path = os.path.join(self.tmpdir, "session.jsonl")
        with open(path, "w") as f:
            for entry in entries:
                f.write(json.dumps(entry) + "\n")
        return path

    def test_failed_tool_result_keeps_is_error(self):
        path = self._write_jsonl([
            {
                "type": "user",
                "sessionId": "err1",
                "timestamp": "2025-01-01T00:00:00Z",
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "boom", "is_error": True},
                    {"type": "tool_result", "tool_use_id": "t2", "content": "ok"},
                ]},
                "uuid": "u1",
            },
        ])

        session_id = import_jsonl(path, store=self.store)
        results = {
            event.data["tool_use_id"]: event.data
            for event in self.store.load_events(session_id)
            if event.event_type == EventType.TOOL_RESULT
        }

        self.assertIs(results["t1"]["is_error"], True)
        self.assertNotIn("is_error", results["t2"])

    def test_import_basic_session(self):
        path = self._write_jsonl([
            {
                "type": "user",
                "sessionId": "abc123",
                "gitBranch": "main",
                "version": "2.1.50",
                "timestamp": "2025-01-01T00:00:00Z",
                "message": {"role": "user", "content": "Hello"},
                "uuid": "u1",
            },
            {
                "type": "assistant",
                "sessionId": "abc123",
                "timestamp": "2025-01-01T00:00:01Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4-20250514",
                    "content": [{"type": "text", "text": "Hi there!"}],
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                },
                "uuid": "a1",
                "parentUuid": "u1",
            },
        ])

        session_id = import_jsonl(path, store=self.store)
        self.assertTrue(session_id)

        meta = self.store.load_meta(session_id)
        self.assertEqual(meta.agent_name, "claude-code")
        self.assertEqual(meta.total_tokens, 150)
        self.assertEqual(meta.llm_requests, 1)

        events = self.store.load_events(session_id)
        types = [e.event_type for e in events]
        self.assertIn(EventType.USER_PROMPT, types)
        self.assertIn(EventType.ASSISTANT_RESPONSE, types)
        self.assertIn(EventType.SESSION_END, types)
        response = next(
            event for event in events
            if event.event_type == EventType.ASSISTANT_RESPONSE
        )
        self.assertEqual(response.data["usage"]["input_tokens"], 100)
        self.assertEqual(response.data["context_stream"], "main")

    def test_import_counts_and_prices_each_response_usage_once(self):
        # Claude Code writes one line per content block of a response, and
        # every line repeats the response's usage.  Streaming can leave a
        # smaller output count on the earlier lines.
        usage = {
            "input_tokens": 10,
            "output_tokens": 200,
            "cache_creation_input_tokens": 1000,
            "cache_read_input_tokens": 5000,
        }
        lines = []
        for index, (content, output_tokens) in enumerate((
            ({"type": "thinking", "thinking": "Look first."}, 1),
            ({"type": "text", "text": "Listing the files."}, 1),
            ({"type": "tool_use", "id": "tool1", "name": "Bash",
              "input": {"command": "ls"}}, 200),
        )):
            lines.append({
                "type": "assistant",
                "sessionId": "dup123",
                "timestamp": f"2025-01-01T00:00:0{index + 1}Z",
                "message": {
                    "id": "msg_1",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [content],
                    "usage": {**usage, "output_tokens": output_tokens},
                },
                "uuid": f"a{index}",
            })
        path = self._write_jsonl([
            {
                "type": "user",
                "sessionId": "dup123",
                "timestamp": "2025-01-01T00:00:00Z",
                "message": {"role": "user", "content": "List the files"},
                "uuid": "u1",
            },
            *lines,
        ])

        session_id = import_jsonl(path, store=self.store)
        meta = self.store.load_meta(session_id)
        self.assertEqual(meta.llm_requests, 1)
        self.assertEqual(meta.total_tokens, 10 + 200 + 1000 + 5000)

        events = self.store.load_events(session_id)
        with_usage = [e for e in events if "usage" in e.data]
        self.assertEqual(len(with_usage), 1)
        self.assertEqual(with_usage[0].data["usage"]["output_tokens"], 200)
        texts = [e.data.get("text") for e in events
                 if e.event_type == EventType.ASSISTANT_RESPONSE and e.data.get("text")]
        self.assertEqual(texts, ["Listing the files."])

        # claude-sonnet-4-6: input 3, cache read 0.30, 5m write 3.75, output 15.
        report = build_provider_cost_report(self.store, since="2020-01-01")
        [record] = report.records
        self.assertEqual(
            (record.model, record.input_tokens, record.output_tokens,
             record.cache_read_tokens, record.cache_write_tokens),
            ("claude-sonnet-4-6", 6010, 200, 5000, 1000),
        )
        self.assertAlmostEqual(
            record.cost_usd, (10 * 3 + 5000 * 0.30 + 1000 * 3.75 + 200 * 15) / 1e6, places=12,
        )

    def test_import_tool_calls(self):
        path = self._write_jsonl([
            {
                "type": "assistant",
                "sessionId": "def456",
                "timestamp": "2025-01-01T00:00:00Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4-20250514",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tool1",
                            "name": "Bash",
                            "input": {"command": "ls -la"},
                            "caller": {"type": "direct"},
                        }
                    ],
                    "usage": {"input_tokens": 50, "output_tokens": 20},
                },
                "uuid": "a1",
            },
        ])

        session_id = import_jsonl(path, store=self.store)
        meta = self.store.load_meta(session_id)
        self.assertEqual(meta.tool_calls, 1)

        events = self.store.load_events(session_id)
        tool_calls = [e for e in events if e.event_type == EventType.TOOL_CALL]
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0].data["tool_name"], "Bash")
        self.assertEqual(tool_calls[0].data["arguments"]["command"], "ls -la")

    def test_import_subagent(self):
        path = self._write_jsonl([
            {
                "type": "assistant",
                "sessionId": "ghi789",
                "timestamp": "2025-01-01T00:00:00Z",
                "isSidechain": False,
                "message": {
                    "role": "assistant",
                    "model": "claude-opus-4-20250514",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "agent1",
                            "name": "Agent",
                            "input": {
                                "description": "Search code",
                                "subagent_type": "Explore",
                                "prompt": "Find all files",
                            },
                            "caller": {"type": "direct"},
                        }
                    ],
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                },
                "uuid": "a1",
            },
        ])

        session_id = import_jsonl(path, store=self.store)
        events = self.store.load_events(session_id)
        tool_calls = [e for e in events if e.event_type == EventType.TOOL_CALL]
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0].data["tool_name"], "Agent")
        self.assertEqual(tool_calls[0].data["subagent_type"], "Explore")

    def test_import_preserves_stable_sidechain_identity(self):
        path = self._write_jsonl([
            {
                "type": "assistant",
                "sessionId": "sidechains",
                "timestamp": "2025-01-01T00:00:00Z",
                "isSidechain": True,
                "agentId": "research",
                "uuid": "a1",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4",
                    "content": [],
                    "usage": {"input_tokens": 100, "output_tokens": 1},
                },
            },
            {
                "type": "assistant",
                "sessionId": "sidechains",
                "timestamp": "2025-01-01T00:00:01Z",
                "isSidechain": True,
                "agentId": "research",
                "uuid": "a2",
                "parentUuid": "a1",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4",
                    "content": [],
                    "usage": {"input_tokens": 90, "output_tokens": 1},
                },
            },
            {
                "type": "assistant",
                "sessionId": "sidechains",
                "timestamp": "2025-01-01T00:00:02Z",
                "isSidechain": True,
                "agentId": "review",
                "uuid": "b1",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4",
                    "content": [],
                    "usage": {"input_tokens": 80, "output_tokens": 1},
                },
            },
        ])

        session_id = import_jsonl(path, store=self.store)
        responses = [
            event for event in self.store.load_events(session_id)
            if event.event_type == EventType.ASSISTANT_RESPONSE
        ]

        self.assertEqual(responses[0].data["context_stream"], "sidechain:research")
        self.assertEqual(responses[1].data["context_stream"], "sidechain:research")
        self.assertEqual(responses[2].data["context_stream"], "sidechain:review")

    def test_boundary_embedded_summary_is_not_overwritten_by_next_user(self):
        path = self._write_jsonl([
            {
                "type": "system",
                "subtype": "compact_boundary",
                "sessionId": "embedded-summary",
                "timestamp": "2025-01-01T00:00:00Z",
                "uuid": "boundary",
                "content": "Retain the Redis compatibility constraint.",
            },
            {
                "type": "user",
                "sessionId": "embedded-summary",
                "timestamp": "2025-01-01T00:00:01Z",
                "uuid": "user",
                "parentUuid": "boundary",
                "message": {"role": "user", "content": "Please continue."},
            },
            {
                "type": "assistant",
                "sessionId": "embedded-summary",
                "timestamp": "2025-01-01T00:00:02Z",
                "uuid": "assistant",
                "parentUuid": "user",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4",
                    "content": [],
                    "usage": {"input_tokens": 10_000},
                },
            },
        ])

        session_id = import_jsonl(path, store=self.store)
        events = self.store.load_events(session_id)
        prompt = next(e for e in events if e.event_type == EventType.USER_PROMPT)
        response = next(
            e for e in events if e.event_type == EventType.ASSISTANT_RESPONSE
        )

        self.assertNotIn("is_compaction_summary", prompt.data)
        self.assertEqual(
            response.data["context_summary"],
            "Retain the Redis compatibility constraint.",
        )

    def test_import_queue_operations_skipped(self):
        path = self._write_jsonl([
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "sessionId": "q1",
                "timestamp": "2025-01-01T00:00:00Z",
            },
            {
                "type": "user",
                "sessionId": "q1",
                "timestamp": "2025-01-01T00:00:01Z",
                "message": {"role": "user", "content": "test"},
                "uuid": "u1",
            },
        ])

        session_id = import_jsonl(path, store=self.store)
        events = self.store.load_events(session_id)
        # queue-operation should not become an event
        for e in events:
            self.assertNotEqual(e.data.get("type"), "queue-operation")

    def test_import_nonexistent_file(self):
        with self.assertRaises(FileNotFoundError):
            import_jsonl("/nonexistent/path.jsonl", store=self.store)

    def test_import_records_cwd_in_session_start(self):
        path = self._write_jsonl([
            {"type": "user", "sessionId": "cwd1", "timestamp": "2025-01-01T00:00:00Z",
             "message": {"role": "user", "content": "hi"}, "uuid": "u1"},
            {"type": "user", "sessionId": "cwd1", "cwd": "/work/repo", "timestamp": "2025-01-01T00:00:01Z",
             "message": {"role": "user", "content": "again"}, "uuid": "u2"},
        ])

        session_id = import_jsonl(path, store=self.store)
        events = self.store.load_events(session_id)

        self.assertEqual(events[0].event_type, EventType.SESSION_START)
        self.assertEqual(events[0].data["cwd"], "/work/repo")
        self.assertEqual(events[0].data["provider"], "claude")
        self.assertEqual(sum(e.event_type == EventType.SESSION_START for e in events), 1)

    def test_import_without_cwd_still_starts_the_session(self):
        path = self._write_jsonl([
            {"type": "user", "sessionId": "nocwd", "timestamp": "2025-01-01T00:00:00Z",
             "message": {"role": "user", "content": "hi"}, "uuid": "u1"},
        ])

        session_id = import_jsonl(path, store=self.store)
        events = self.store.load_events(session_id)
        types = [e.event_type for e in events]

        self.assertEqual(types[0], EventType.SESSION_START)
        self.assertEqual(types[-1], EventType.SESSION_END)
        self.assertEqual(types.count(EventType.SESSION_START), 1)
        self.assertEqual(events[0].data, {"mode": "claude-jsonl-import", "provider": "claude"})

        report = validate_trace_directory(self.store.base_dir / session_id)
        codes = {finding.code for finding in report.findings}
        self.assertNotIn("missing_session_start", codes)
        self.assertNotIn("events_before_session_start", codes)

    def test_import_stores_claude_session_id_as_conversation_id(self):
        native = "5e2d8c1a-93b4-4f7e-8a6d-0c1b2a3f4e5d"
        path = self._write_jsonl([
            {"type": "user", "sessionId": native, "timestamp": "2025-01-01T00:00:00Z",
             "message": {"role": "user", "content": "Hi"}, "uuid": "u1"},
        ])
        session_id = import_jsonl(path, store=self.store)
        meta = self.store.load_meta(session_id)
        self.assertEqual(meta.conversation_id, native)

    def test_import_without_session_id_has_no_conversation_id(self):
        path = self._write_jsonl([
            {"type": "user", "timestamp": "2025-01-01T00:00:00Z",
             "message": {"role": "user", "content": "Hi"}, "uuid": "u1"},
        ])
        session_id = import_jsonl(path, store=self.store)
        self.assertEqual(session_id, "session")
        self.assertEqual(self.store.load_meta(session_id).conversation_id, "")

    def _reimport_log(self):
        return self._write_jsonl([
            {"type": "user", "sessionId": "again1", "timestamp": "2025-01-01T00:00:00Z",
             "message": {"role": "user", "content": "list files"}, "uuid": "u1"},
            {"type": "assistant", "sessionId": "again1", "timestamp": "2025-01-01T00:00:05Z",
             "message": {"role": "assistant", "model": "claude-sonnet-4", "content": [
                 {"type": "text", "text": "ok"},
                 {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
             ], "usage": {"input_tokens": 10, "output_tokens": 5}}, "uuid": "u2"},
        ])

    def test_reimport_writes_nothing(self):
        path = self._reimport_log()
        session_id = import_jsonl(path, store=self.store)
        session_dir = self.store.base_dir / session_id
        events_before = (session_dir / "events.ndjson").read_bytes()
        meta_before = (session_dir / "meta.json").read_bytes()

        self.assertEqual(import_jsonl(path, store=self.store), session_id)

        self.assertEqual((session_dir / "events.ndjson").read_bytes(), events_before)
        self.assertEqual((session_dir / "meta.json").read_bytes(), meta_before)
        types = [e.event_type for e in self.store.load_events(session_id)]
        self.assertEqual(types.count(EventType.SESSION_START), 1)
        self.assertEqual(types.count(EventType.TOOL_CALL), 1)

    def test_cli_reimport_reports_existing_session_and_exits_zero(self):
        path = self._reimport_log()
        args = argparse.Namespace(trace_dir=self.tmpdir, discover=False, path=path)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cmd_import(args), 0)
        events_before = (self.store.base_dir / "again1" / "events.ndjson").read_bytes()

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(cmd_import(args), 0)

        self.assertIn("Session again1 is already imported; nothing written.", err.getvalue())
        self.assertNotIn("Imported session", err.getvalue())
        self.assertEqual((self.store.base_dir / "again1" / "events.ndjson").read_bytes(), events_before)

    def test_log_that_fails_to_convert_leaves_no_partial_session(self):
        good = {"type": "user", "sessionId": "half1", "timestamp": "2025-01-01T00:00:00Z",
                "message": {"role": "user", "content": "hi"}, "uuid": "u1"}
        bad = {"type": "assistant", "sessionId": "half1", "timestamp": "2025-01-01T00:00:01Z",
               "message": {"role": "assistant", "content": "ok"}, "uuid": "u2"}
        path = self._write_jsonl([good, bad])
        real = jsonl_import._extract_text

        def fail_on_second(content):
            if content == "ok":
                raise RuntimeError("conversion failed")
            return real(content)

        with mock.patch.object(jsonl_import, "_extract_text", side_effect=fail_on_second):
            with self.assertRaises(RuntimeError):
                import_jsonl(path, store=self.store)
        self.assertFalse(self.store.session_exists("half1"))

        # The fixed log then imports in full instead of being reported as present.
        path = self._write_jsonl([good])
        self.assertEqual(import_jsonl(path, store=self.store), "half1")
        self.assertEqual(self.store.load_events("half1")[-1].event_type, EventType.SESSION_END)

    def _prompt_times(self, session_id):
        return {
            event.data["prompt"]: event.timestamp
            for event in self.store.load_events(session_id)
            if event.event_type == EventType.USER_PROMPT
        }

    def test_lines_that_are_not_objects_are_skipped(self):
        path = os.path.join(self.tmpdir, "session.jsonl")
        entry = {"type": "user", "sessionId": "notobj1", "timestamp": "2026-01-01T00:00:00.500Z",
                 "message": {"role": "user", "content": "kept"}, "uuid": "u1"}
        with open(path, "w") as f:
            f.write('[1, 2]\n"text"\n' + json.dumps(entry) + "\nnull\n42\n")
        args = argparse.Namespace(trace_dir=self.tmpdir, discover=False, path=path)

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cmd_import(args), 0)

        self.assertEqual(self._prompt_times("notobj1"), {"kept": 1767225600.5})

    def test_timestamp_that_is_not_a_unix_time_is_stored_as_zero(self):
        timestamps = {
            "good": "2026-01-01T00:00:00.500Z",
            "number": 1767225600,
            "bool": True,
            "object": {"seconds": 1767225600},
            "nan": float("nan"),
            "before-1970": "1900-01-01T00:00:00Z",
        }
        path = self._write_jsonl([
            {"type": "user", "sessionId": "badtime1", "timestamp": timestamp,
             "message": {"role": "user", "content": name}, "uuid": f"u{index}"}
            for index, (name, timestamp) in enumerate(timestamps.items())
        ])
        args = argparse.Namespace(trace_dir=self.tmpdir, discover=False, path=path)

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cmd_import(args), 0)

        expected = dict.fromkeys(timestamps, 0.0)
        expected["good"] = 1767225600.5
        self.assertEqual(self._prompt_times("badtime1"), expected)


NAN = float("nan")
INF = float("inf")
VALUES = ("x", "7", 5, -5, 1.5, NAN, INF, True, None, [1], {"a": 1}, 10**400)
NOT_STRINGS = tuple(value for value in VALUES if not isinstance(value, str))
NOT_TRUE = tuple(value for value in VALUES if value is not True)
TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
              "cache_read_input_tokens")
# json.loads raises RecursionError on this on every CI Python (see test_optimize.py).
TOO_DEEP = b"[" * 1_000_000 + b"]" * 1_000_000
_ABSENT = object()
NO_CLAUDE_RECORDS = ("no Claude Code transcript records; import reads Claude Code transcripts, "
                     "gh-aw aw_session.jsonl files, GitHub Copilot events.jsonl files, "
                     "Codex rollouts, Claude Code Action execution files and Amp thread exports only")


def _entry(sid="good1", **over):
    """One user prompt line. ``sid=None`` leaves out the sessionId."""
    entry = {"type": "user", "sessionId": sid, "uuid": "u1", "timestamp": "2026-01-01T00:00:00Z",
             "cwd": "/w", "message": {"role": "user", "content": "hello"}}
    if sid is None:
        del entry["sessionId"]
    entry.update(over)
    return entry


def _full_log(sid="full1"):
    """A log that uses every field the importer reads."""
    return [
        {"type": "user", "sessionId": sid, "uuid": "u1", "timestamp": "2026-01-01T00:00:00Z",
         "cwd": "/w", "gitBranch": "main", "version": "2.0.1",
         "message": {"role": "user", "content": "hello"}},
        {"type": "assistant", "sessionId": sid, "uuid": "a1", "parentUuid": "u1",
         "timestamp": "2026-01-01T00:00:01Z",
         "message": {"id": "m1", "model": "claude-sonnet-4", "role": "assistant",
                     "content": [{"type": "text", "text": "ok"},
                                 {"type": "tool_use", "id": "t1", "name": "Agent",
                                  "input": {"subagent_type": "x"}, "caller": {"type": "direct"}}],
                     "usage": {"input_tokens": 1, "output_tokens": 2,
                               "cache_creation_input_tokens": 3, "cache_read_input_tokens": 4}}},
        {"type": "user", "sessionId": sid, "uuid": "u2", "parentUuid": "a1",
         "timestamp": "2026-01-01T00:00:02Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "t1",
              "content": [{"type": "text", "text": "res"}]}]}},
        {"type": "user", "sessionId": sid, "uuid": "u3", "timestamp": "2026-01-01T00:00:03Z",
         "message": {"role": "user", "content": [{"type": "text", "text": "x"}]},
         "toolUseResult": {"stdout": "out", "stderr": "err"}},
        {"type": "system", "subtype": "turn_duration", "durationMs": 5, "sessionId": sid,
         "timestamp": "2026-01-01T00:00:04Z"},
        {"type": "system", "subtype": "compact_boundary", "content": "sum", "sessionId": sid,
         "timestamp": "2026-01-01T00:00:05Z"},
        {"type": "assistant", "sessionId": sid, "uuid": "a2", "isSidechain": True, "agentId": "ag1",
         "timestamp": "2026-01-01T00:00:06Z",
         "message": {"id": "m2", "model": "claude-sonnet-4", "role": "assistant", "content": "side",
                     "usage": {"input_tokens": 10, "output_tokens": 20}}},
    ]


def _with_field(line, dotted, value):
    """``_full_log()`` with one field set, or removed when value is _ABSENT."""
    log = _full_log()
    keys = [int(key) if key.isdigit() else key for key in dotted.split(".")]
    target = log[line]
    for key in keys[:-1]:
        target = target[key]
    if value is _ABSENT:
        target.pop(keys[-1], None)
    else:
        target[keys[-1]] = value
    return log


def _nested(kind, levels):
    """A value nested ``levels`` deep: dicts, or lists inside one dict."""
    value = "x"
    for _ in range(levels - 1):
        value = {"k": value} if kind == "dict" else [value]
    return {"k": value}


def _deep_tool_line(sid, kind, levels):
    """An assistant line whose tool input is ``_nested(kind, levels)``, as bytes.

    It is built as text because json.dumps cannot encode 5000 levels on 3.10.
    """
    if kind == "dict":
        deep = '{"k":' * levels + '"x"' + "}" * levels
    else:
        deep = '{"k":' + "[" * (levels - 1) + '"x"' + "]" * (levels - 1) + "}"
    line = {"type": "assistant", "sessionId": sid, "uuid": "a1",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {"id": "m1", "model": "claude-sonnet-4", "role": "assistant",
                        "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                     "input": "@"}]}}
    return json.dumps(line).replace('"@"', deep).encode()


_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def _straddle(limit):
    """Text whose GitHub token starts 24 characters before ``limit``, so a cut at ``limit`` splits it."""
    return "x" * (limit - 25) + " " + _TOKEN


class TestRedactBeforeCut(unittest.TestCase):
    """Import redacts the whole text before cutting it, as the hooks do."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _import(self, entries, redact=None):
        path = os.path.join(self.tmp, "session.jsonl")
        with open(path, "w") as f:
            for entry in entries:
                f.write(json.dumps(entry) + "\n")
        store = TraceStore(os.path.join(self.tmp, "trace"), redact=redact)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            sid = import_jsonl(path, store=store)
        return store.load_events(sid), err.getvalue()

    @staticmethod
    def _user(content, **extra):
        return {"type": "user", "sessionId": "red1", "uuid": "u1",
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {"role": "user", "content": content}, **extra}

    @staticmethod
    def _assistant(text):
        return {"type": "assistant", "sessionId": "red1", "uuid": "a1",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {"id": "m1", "model": "claude-sonnet-4", "role": "assistant",
                            "content": [{"type": "text", "text": text}]}}

    def _only(self, events, event_type):
        found = [e for e in events if e.event_type == event_type]
        self.assertEqual(len(found), 1)
        return found[0]

    def assert_redacted(self, event, text):
        self.assertNotIn("ghp_", text)
        self.assertIn("[REDACTED:github-token]", text)
        self.assertTrue(event.redacted)

    def test_tool_result_token_across_the_cut(self):
        events, err = self._import([self._user([
            {"type": "tool_result", "tool_use_id": "t1", "content": _straddle(2000)},
        ])])
        event = self._only(events, EventType.TOOL_RESULT)
        self.assert_redacted(event, event.data["content_preview"])
        self.assertIn("redacted secrets from trace event", err)

    def test_numbered_private_key_longer_than_the_cut(self):
        lines = (["-----BEGIN RSA PRIVATE KEY-----"]
                 + ["MIIJ" + "Q" * 60] * 47 + ["-----END RSA PRIVATE KEY-----"])
        numbered = "\n".join(f"{i:>6}\u2192{line}" for i, line in enumerate(lines, 1))
        self.assertGreater(len(numbered), 2000)
        events, _ = self._import([self._user([
            {"type": "tool_result", "tool_use_id": "t1", "content": numbered},
        ])])
        event = self._only(events, EventType.TOOL_RESULT)
        self.assertNotIn("MIIJ", event.data["content_preview"])
        self.assertTrue(event.redacted)

    def test_stdout_and_stderr_tokens_across_their_cuts(self):
        events, _ = self._import([self._user(
            [],
            toolUseResult={"stdout": _straddle(500), "stderr": _straddle(200)},
        )])
        event = self._only(events, EventType.TOOL_RESULT)
        self.assertEqual(event.data["result"].count("[REDACTED:github-token]"), 2)
        self.assert_redacted(event, event.data["result"])

    def test_prompt_token_across_the_cut(self):
        events, _ = self._import([self._user(_straddle(2000))])
        event = self._only(events, EventType.USER_PROMPT)
        self.assert_redacted(event, event.data["prompt"])

    def test_response_token_across_the_cut(self):
        events, _ = self._import([self._assistant(_straddle(2000))])
        event = self._only(events, EventType.ASSISTANT_RESPONSE)
        self.assert_redacted(event, event.data["text"])

    def test_text_without_secrets_is_cut_as_before(self):
        long = "y" * 2500
        events, err = self._import([
            self._user([{"type": "tool_result", "tool_use_id": "t1", "content": long}]),
            self._user([], uuid="u2", toolUseResult={"stdout": long, "stderr": long}),
            self._user(long, uuid="u3"),
            self._assistant(long),
        ])
        preview, result = [e.data for e in events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(preview["content_preview"], "y" * 2000 + "...")
        self.assertEqual(result["result"], "y" * 500 + " [stderr: " + "y" * 200 + "]")
        self.assertEqual(self._only(events, EventType.USER_PROMPT).data["prompt"], "y" * 2000)
        self.assertEqual(self._only(events, EventType.ASSISTANT_RESPONSE).data["text"], "y" * 2000)
        self.assertFalse(any(e.redacted for e in events))
        self.assertEqual(err, "")

    def test_redaction_off_keeps_the_cut_text(self):
        events, _ = self._import([self._user(_straddle(2000))], redact=False)
        event = self._only(events, EventType.USER_PROMPT)
        self.assertEqual(event.data["prompt"], _straddle(2000)[:2000])
        self.assertFalse(event.redacted)


class TestMalformedLog(unittest.TestCase):
    """A field of the wrong type reads as absent and a line that cannot be read is skipped."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_STRACE_WORKSPACE", None)
        os.environ.pop("AGENT_STRACE_TENANT_ID", None)
        self.trace = self.tmp / "trace"

    def _write(self, name, data):
        """Write bytes as they are, or a list of lines: a dict as JSON, bytes raw."""
        if not isinstance(data, bytes):
            data = b"".join(
                (line if isinstance(line, bytes) else json.dumps(line).encode()) + b"\n"
                for line in data
            )
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def _import(self, path):
        with contextlib.redirect_stderr(io.StringIO()):
            return import_jsonl(str(path), store=TraceStore(str(self.trace), use_workspace_env=False))

    def _cli(self, path):
        args = argparse.Namespace(trace_dir=str(self.trace), discover=False, path=str(path))
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cmd_import(args)
        return code, err.getvalue()

    def _session_dirs(self):
        if not self.trace.is_dir():
            return []
        return sorted(p.name for p in self.trace.iterdir() if p.is_dir() and not p.name.startswith("."))

    def _meta(self, sid):
        return json.loads((self.trace / sid / "meta.json").read_text(encoding="utf-8"))

    def _events(self, sid):
        lines = (self.trace / sid / "events.ndjson").read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def _prompts(self, sid):
        return [event["data"]["prompt"] for event in self._events(sid)
                if event["event_type"] == EventType.USER_PROMPT.value]

    def _session(self, log):
        """The whole imported session as text, with the random event IDs renumbered."""
        shutil.rmtree(self.trace, ignore_errors=True)
        sid = self._import(self._write("full1.jsonl", log))
        meta, events = self._meta(sid), self._events(sid)
        ids = {}
        for event in events:
            for key in ("event_id", "parent_id"):
                if event.get(key):
                    event[key] = ids.setdefault(event[key], f"E{len(ids)}")
            if "prev_hash" in event:
                event["prev_hash"] = "H"
        shutil.rmtree(self.trace)
        return json.dumps([meta, events], sort_keys=True)

    def _counts(self, log):
        """(tokens, duration, LLM requests, tool calls, events) of the imported session."""
        shutil.rmtree(self.trace, ignore_errors=True)
        sid = self._import(self._write("full1.jsonl", log))
        meta, events = self._meta(sid), self._events(sid)
        shutil.rmtree(self.trace)
        return (meta.get("total_tokens", 0), meta.get("total_duration_ms", 0),
                meta.get("llm_requests", 0), meta.get("tool_calls", 0), len(events))

    def test_field_of_the_wrong_type_reads_as_absent(self):
        cases = [(1, "message.usage", [v for v in VALUES if not isinstance(v, dict)])]
        cases += [(line, field, VALUES) for line, field in (
            (1, "message.content.1.caller"), (0, "message"), (1, "message"),
            (3, "toolUseResult"), (4, "subtype"), (5, "subtype"), (5, "content"), (0, "type"),
        )]
        cases += [(line, field, NOT_STRINGS) for line, field in (
            (1, "message.content.0.text"), (0, "message.content"), (1, "message.content"),
            (2, "message.content.0.content"), (2, "message.content.0.content.0.text"),
            (3, "toolUseResult.stdout"), (3, "toolUseResult.stderr"), (0, "cwd"), (0, "uuid"),
            (0, "parentUuid"), (6, "agentId"), (1, "message.id"), (1, "message.stop_reason"),
        )]
        cases.append((4, "durationMs", ("x", "7", -5, NAN, INF, True, None, [1], {"a": 1}, 10**400)))
        cases += [(line, field, NOT_TRUE) for line, field in (
            (2, "message.content.0.is_error"), (0, "isCompactSummary"),
            (0, "isCompactionSummary"), (6, "isSidechain"),
        )]
        for line, field, values in cases:
            absent = self._session(_with_field(line, field, _ABSENT))
            for value in values:
                with self.subTest(line=line, field=field, value=value):
                    self.assertEqual(self._session(_with_field(line, field, value)), absent)

    def test_only_a_whole_number_of_0_or_more_counts_as_tokens(self):
        for key in TOKEN_KEYS:
            field = f"message.usage.{key}"
            absent = self._counts(_with_field(1, field, _ABSENT))
            for value in ("x", "7", -5, 1.5, NAN, INF, True, None, [1], {"a": 1}):
                with self.subTest(key=key, value=value):
                    self.assertEqual(self._counts(_with_field(1, field, value)), absent)
            for value in (5, 10**400):
                with self.subTest(key=key, value=value):
                    self.assertEqual(self._counts(_with_field(1, field, value)),
                                     (absent[0] + value, *absent[1:]))

    def test_duration_that_would_make_the_total_too_large_is_skipped(self):
        def reject(token):
            raise ValueError(f"{token} is not JSON")

        for label, durations, total in (
            ("two 1e308 floats", [1e308, 1e308], 1e308),
            ("two 10**308 ints", [10**308, 10**308], 10**308),
            ("valid", [1500, 2500], 4000),
        ):
            with self.subTest(label):
                shutil.rmtree(self.trace, ignore_errors=True)
                turns = [{"type": "system", "subtype": "turn_duration", "durationMs": ms,
                          "timestamp": "2026-01-01T00:00:01Z"} for ms in durations]
                sid = self._import(self._write("sum1.jsonl", [_entry("sum1")] + turns))

                meta_text = (self.trace / sid / "meta.json").read_text(encoding="utf-8")
                stored = json.loads(meta_text, parse_constant=reject)["total_duration_ms"]
                self.assertEqual(stored, total)
                self.assertIs(type(stored), type(total))
                events_text = (self.trace / sid / "events.ndjson").read_text(encoding="utf-8")
                for line in events_text.splitlines():
                    json.loads(line, parse_constant=reject)

    def test_field_copied_raw_does_not_change_the_counts(self):
        for line, field in (
            (1, "message.content.1.input"), (1, "message.content.1.name"),
            (1, "message.content.1.id"), (1, "message.model"),
            (2, "message.content.0.tool_use_id"), (0, "gitBranch"), (0, "version"),
        ):
            absent = self._counts(_with_field(line, field, _ABSENT))
            for value in VALUES:
                with self.subTest(line=line, field=field, value=value):
                    self.assertEqual(self._counts(_with_field(line, field, value)), absent)

    def test_unusable_session_id_falls_back_to_the_file_name(self):
        for value in (123, True, 1.5, "../evil", "a/b", "has space", "a" * 300, [1],
                      "a\x1b[31mb", {}, ""):
            with self.subTest(value=value):
                shutil.rmtree(self.trace, ignore_errors=True)
                path = self._write("stem1.jsonl", [
                    _entry(value),
                    _entry(value, uuid="u2", message={"role": "user", "content": "two"}),
                ])

                self.assertEqual(self._import(path), "stem1")
                self.assertEqual(self._session_dirs(), ["stem1"])
                self.assertEqual(self._prompts("stem1"), ["hello", "two"])
                self.assertNotIn("conversation_id", self._meta("stem1"))

    def test_first_usable_session_id_wins(self):
        for name, first, later in (("stem2.jsonl", "../x", "later1"), ("stem3.jsonl", 7, "later2")):
            with self.subTest(first=first):
                path = self._write(name, [_entry(first), _entry(later, uuid="u2")])

                self.assertEqual(self._import(path), later)
                self.assertEqual(self._meta(later)["conversation_id"], later)

    def test_no_usable_session_id_fails_with_one_line(self):
        for name, line in (("has space.jsonl", _entry(None)), ("has space.jsonl", _entry("../evil")),
                           ("b" * 200 + ".jsonl", _entry(None))):
            with self.subTest(name=name, line=line):
                path = self._write(name, [line])

                code, err = self._cli(path)

                self.assertEqual(code, 1)
                self.assertEqual(
                    err, f"Cannot import {path}: no usable session ID in the log or the file name\n")
                self.assertEqual(self._session_dirs(), [])

    def test_usable_session_id_imports_with_an_unusable_file_name(self):
        code, _ = self._cli(self._write("has space.jsonl", [_entry("okid2")]))

        self.assertEqual(code, 0)
        self.assertEqual(self._session_dirs(), ["okid2"])

    def test_erased_session_fails_with_one_line(self):
        path = self._write("er1.jsonl", [_entry("erased1")])
        with mock.patch.dict(os.environ, {"AGENT_STRACE_TENANT_ID": "t1"}):
            self.assertEqual(self._cli(path)[0], 0)
        delete_tenant_data(enumerate_trace_stores(str(self.trace)), "t1")

        code, err = self._cli(path)

        self.assertEqual(code, 1)
        self.assertEqual(
            err, f"Cannot import {path}: session erased1 was erased and cannot be recreated\n")
        self.assertEqual(self._session_dirs(), [])

    def test_line_cut_mid_character_is_skipped(self):
        path = self._write("cut1.jsonl", json.dumps(_entry("cut1")).encode() + b"\n"
                           + b'{"type":"user","sessionId":"cut1","message":{"content":"caf\xc3')

        self.assertEqual(self._import(path), "cut1")
        self.assertEqual(self._prompts("cut1"), ["hello"])

    def test_line_that_is_not_utf8_is_skipped(self):
        # The bad byte sits inside a JSON string, so only the UTF-8 check can skip the line.
        path = self._write("bad1.jsonl", [
            _entry("bad1"),
            b'{"type":"user","sessionId":"bad1","uuid":"u2","timestamp":"2026-01-01T00:00:01Z",'
            b'"message":{"role":"user","content":"\xff"}}',
            _entry("bad1", uuid="u3", timestamp="2026-01-01T00:00:02Z",
                   message={"role": "user", "content": "after"}),
        ])

        self.assertEqual(self._import(path), "bad1")
        self.assertEqual(self._prompts("bad1"), ["hello", "after"])

    def test_carriage_return_line_ends_still_split_lines(self):
        for sid, end in (("crlf1", b"\r\n"), ("cr1", b"\r")):
            with self.subTest(end=end):
                lines = [_entry(sid), _entry(sid, uuid="u2", timestamp="2026-01-01T00:00:01Z",
                                             message={"role": "user", "content": "two"})]
                path = self._write(f"{sid}.jsonl", b"".join(json.dumps(line).encode() + end
                                                            for line in lines))

                self.assertEqual(self._import(path), sid)
                self.assertEqual(self._prompts(sid), ["hello", "two"])

    def test_line_nested_too_deep_or_with_a_huge_number_is_skipped(self):
        for sid, bad in (("deep1", TOO_DEEP),
                         ("digits1", b'{"type":"user","sessionId":"digits1","n":' + b"7" * 5000 + b"}")):
            with self.subTest(sid=sid):
                path = self._write(f"{sid}.jsonl", [
                    _entry(sid),
                    bad,
                    _entry(sid, uuid="u3", timestamp="2026-01-01T00:00:02Z",
                           message={"role": "user", "content": "after"}),
                ])

                self.assertEqual(self._import(path), sid)
                self.assertEqual(self._prompts(sid), ["hello", "after"])

    def test_line_nested_more_than_the_limit_is_skipped(self):
        # On 3.12 and later json.loads parses 5000 levels, so only the depth check skips them.
        for kind in ("dict", "list"):
            for levels in (600, 5000):
                sid = f"deep{kind}{levels}"
                with self.subTest(kind=kind, levels=levels):
                    path = self._write(f"{sid}.jsonl", [
                        _entry(sid),
                        _deep_tool_line(sid, kind, levels),
                        _entry(sid, uuid="u3", timestamp="2026-01-01T00:00:02Z",
                               message={"role": "user", "content": "after"}),
                    ])

                    code, err = self._cli(path)

                    self.assertEqual(code, 0, err)
                    self.assertEqual(self._prompts(sid), ["hello", "after"])
                    self.assertNotIn(EventType.TOOL_CALL.value,
                                     [event["event_type"] for event in self._events(sid)])
                    events = (self.trace / sid / "events.ndjson").read_bytes()

                    code, err = self._cli(path)

                    self.assertEqual(code, 0, err)
                    self.assertEqual(err.splitlines()[0],
                                     f"Session {sid} is already imported; nothing written.")
                    self.assertEqual((self.trace / sid / "events.ndjson").read_bytes(), events)

    def test_line_at_the_depth_limit_imports_and_one_level_more_is_skipped(self):
        without = _full_log()
        del without[1]
        for kind in ("dict", "list"):
            with self.subTest(kind=kind):
                # The tool input sits below 4 levels: the line, message, content and tool_use.
                # docs/commands.md promises 64 levels, so this does not read MAX_LINE_DEPTH.
                at_limit = _nested(kind, 64 - 4)
                _, events = json.loads(self._session(
                    _with_field(1, "message.content.1.input", at_limit)))
                self.assertEqual([event["data"]["arguments"] for event in events
                                  if event["event_type"] == EventType.TOOL_CALL.value], [at_limit])

                over = _with_field(1, "message.content.1.input", _nested(kind, 65 - 4))
                self.assertEqual(self._session(over), self._session(without))

    def test_log_of_only_unusable_lines_is_refused(self):
        path = self._write("empty2.jsonl", b'not json\n[1]\n'
                           b'{"type":"user","sessionId":"x1","message":{"content":"\xff"}}\n'
                           b'{"type":"user","sessionId":"x1","message":{"content":"caf\xc3')

        code, err = self._cli(path)

        self.assertEqual(code, 1)
        self.assertEqual(err, f"Cannot import {path}: {NO_CLAUDE_RECORDS}\n")
        self.assertEqual(self._session_dirs(), [])

    def test_codex_rollout_is_imported_as_codex_not_claude(self):
        meta = {"timestamp": "2026-01-01T00:00:00.000Z", "type": "session_meta",
                "payload": {"id": "rollout1", "timestamp": "2026-01-01T00:00:00.000Z",
                            "cwd": "/w", "cli_version": "0.143.0", "source": "cli"}}
        turn = {"timestamp": "2026-01-01T00:00:01.000Z", "type": "response_item",
                "payload": {"type": "function_call", "name": "exec_command",
                            "arguments": "{\"cmd\":\"ls\"}", "call_id": "c1"}}
        # The first usable record decides, after a line that is not JSON.
        path = self._write("rollout-2026-01-01T00-00-00-r1.jsonl", [b"not json", meta, turn, _entry("r1")])

        code, err = self._cli(path)

        self.assertEqual(code, 0, err)
        self.assertTrue(err.startswith("Imported session rollout1\n"), err)
        self.assertEqual(self._session_dirs(), ["rollout1"])
        events = self._events("rollout1")
        self.assertEqual(events[0]["data"]["mode"], "codex-transcript-import")
        self.assertEqual([event["data"]["tool_name"] for event in events
                          if event["event_type"] == EventType.TOOL_CALL.value], ["exec_command"])
        self.assertEqual(self._prompts("rollout1"), [])

    def test_copilot_events_import_once(self):
        start = {"type": "session.start", "id": "e1", "parentId": None,
                 "timestamp": "2026-01-01T00:00:00.000Z",
                 "data": {"sessionId": "cp1", "version": 1, "producer": "copilot-agent",
                          "copilotVersion": "1.0.112", "startTime": "2026-01-01T00:00:00.000Z",
                          "context": {"cwd": "/w"}}}
        prompt = {"type": "user.message", "id": "e2", "parentId": "e1",
                  "timestamp": "2026-01-01T00:00:01.000Z", "data": {"content": "hi"}}
        path = self._write("events.jsonl", [start, prompt])

        code, err = self._cli(path)
        self.assertEqual(code, 0, err)
        self.assertTrue(err.startswith("Imported session cp1\n"), err)
        self.assertEqual(self._cli(path), (0, (
            "Session cp1 is already imported; nothing written.\n"
            "  The Copilot hooks may have captured it. To add the transcript's token usage "
            "and missing tool outcomes:\n"
            f"  agent-strace import --enrich {path}\n"
            f"  To import it again, delete {self.trace / 'cp1'} first.\n")))
        self.assertEqual(self._session_dirs(), ["cp1"])

    def test_log_without_claude_records_gets_no_file_name_session(self):
        # A session.start from another producer is not recognised as Copilot.
        lines = [{"type": "session.start", "data": {"producer": "other"}},
                 {"type": "event_msg", "sessionId": "x1"}, {"sessionId": "x1", "message": {}},
                 {"type": "queue-operation", "sessionId": "x1"}]
        path = self._write("events.jsonl", lines)

        code, err = self._cli(path)

        self.assertEqual(code, 1)
        self.assertEqual(err, f"Cannot import {path}: {NO_CLAUDE_RECORDS}\n")
        self.assertEqual(self._session_dirs(), [])

    def test_transcript_with_unknown_lines_still_imports(self):
        for name, first in (("summary", {"type": "summary", "summary": "s", "leafUuid": "u0"}),
                            ("snapshot", {"type": "file-history-snapshot", "messageId": "m0"})):
            with self.subTest(first=name):
                sid = f"known{name}"
                path = self._write(f"{sid}.jsonl", [first, {"type": "later-kind"}, _entry(sid)])

                code, err = self._cli(path)

                self.assertEqual(code, 0, err)
                self.assertTrue(err.startswith(f"Imported session {sid}\n"))
                self.assertEqual(self._prompts(sid), ["hello"])

        path = self._write("summary1.jsonl", [{"type": "summary", "summary": "s", "leafUuid": "u0"}])
        self.assertEqual(self._cli(path)[0], 0)
        self.assertIn("summary1", self._session_dirs())

    @unittest.skipIf(os.name == "nt", "POSIX file modes and symlinks")
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores file modes")
    def test_log_that_cannot_be_read_fails_with_one_line(self):
        dir_log = self.tmp / "dir1.jsonl"
        dir_log.mkdir()
        perm_log = self._write("perm1.jsonl", [_entry("perm1")])
        perm_log.chmod(0)
        self.addCleanup(perm_log.chmod, 0o600)
        closed = self.tmp / "closed"
        closed.mkdir()
        closed_log = self._write("closed/in1.jsonl", [_entry("in1")])
        closed.chmod(0o600)
        self.addCleanup(closed.chmod, 0o700)
        loop_log = self.tmp / "loop1.jsonl"
        os.symlink("loop1.jsonl", loop_log)
        through_file = self._write("plain.txt", b"x") / "rp1.jsonl"

        for path, code in ((dir_log, errno.EISDIR), (perm_log, errno.EACCES),
                           (closed_log, errno.EACCES), (loop_log, errno.ELOOP),
                           (through_file, errno.ENOTDIR)):
            with self.subTest(path=path.name, code=errno.errorcode[code]):
                rc, err = self._cli(path)

                self.assertEqual(rc, 1)
                self.assertEqual(err, f"Cannot read session log {path}: {os.strerror(code)}\n")
                self.assertEqual(self._session_dirs(), [])

    def test_missing_log_keeps_its_message(self):
        path = self.tmp / "gone1.jsonl"

        code, err = self._cli(path)

        self.assertEqual(code, 1)
        self.assertEqual(err, f"Session log not found: {os.path.realpath(path)}\n")
        self.assertEqual(self._session_dirs(), [])

    def test_os_error_while_a_line_is_processed_is_not_converted(self):
        boom = OSError(errno.EIO, "boom")
        path = self._write("io1.jsonl", [_entry("io1")])

        with mock.patch.object(jsonl_import, "_parse_iso_timestamp", side_effect=boom):
            with self.assertRaises(OSError) as ctx:
                self._import(path)

        self.assertIs(ctx.exception, boom)

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores file modes")
    def test_store_that_cannot_be_written_still_raises(self):
        (self.trace / "sessions").mkdir(parents=True)
        self.trace.chmod(0o555)
        self.addCleanup(self.trace.chmod, 0o755)
        path = self._write("ro1.jsonl", [_entry("ro1")])

        with self.assertRaises(PermissionError):
            self._cli(path)

    def test_null_parent_uuid_is_not_stored(self):
        path = self._write("par1.jsonl", [
            _entry("par1", parentUuid=None),
            _entry("par1", uuid="u2", parentUuid="u1", message={"role": "user", "content": "two"}),
        ])

        self._import(path)

        self.assertEqual([event["data"].get("source_parent_uuid") for event in self._events("par1")
                          if event["event_type"] == EventType.USER_PROMPT.value], [None, "u1"])

    def test_usage_that_is_not_an_object_does_not_hide_an_earlier_one(self):
        def response(uuid, timestamp, text, usage):
            return {"type": "assistant", "sessionId": "us1", "uuid": uuid, "timestamp": timestamp,
                    "message": {"id": "m1", "role": "assistant",
                                "content": [{"type": "text", "text": text}], "usage": usage}}
        path = self._write("us1.jsonl", [
            _entry("us1"),
            response("a1", "2026-01-01T00:00:01Z", "t1", {"input_tokens": 1, "output_tokens": 2}),
            response("a2", "2026-01-01T00:00:02Z", "t2", "x"),
        ])

        self._import(path)

        meta = self._meta("us1")
        self.assertEqual((meta.get("total_tokens"), meta.get("llm_requests")), (3, 1))

    @unittest.skipIf(os.name == "nt", "POSIX symlinks and FIFOs")
    def test_discover_lists_only_regular_files(self):
        project = self.tmp / "claude" / "projects" / "-w"
        project.mkdir(parents=True)
        (project / "good1.jsonl").write_text(json.dumps(_entry("good1")) + "\n")
        os.symlink(self._write("target.jsonl", [_entry("linked")]), project / "linked.jsonl")
        os.symlink(self.tmp / "nowhere.jsonl", project / "dangle.jsonl")
        os.symlink("loop.jsonl", project / "loop.jsonl")
        (project / "dir.jsonl").mkdir()
        os.mkfifo(project / "fifo.jsonl")

        found = discover_claude_sessions(str(self.tmp / "claude"))

        self.assertEqual([session["session_id"] for session in found], ["good1", "linked"])

    @unittest.skipIf(os.name == "nt", "POSIX file modes and symlinks")
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores file modes")
    def test_discover_finds_nothing_in_a_directory_it_cannot_read(self):
        projects_file = self.tmp / "claude2"
        projects_file.mkdir()
        (projects_file / "projects").write_text("x")
        projects_closed = self.tmp / "claude3"
        (projects_closed / "projects" / "-w").mkdir(parents=True)
        (projects_closed / "projects").chmod(0)
        self.addCleanup((projects_closed / "projects").chmod, 0o700)
        claude_closed = self.tmp / "claude4"
        (claude_closed / "projects" / "-w").mkdir(parents=True)
        (claude_closed / "projects" / "-w" / "good4.jsonl").write_text(json.dumps(_entry("good4")))
        claude_closed.chmod(0)
        self.addCleanup(claude_closed.chmod, 0o700)
        claude_loop = self.tmp / "claude5"
        os.symlink("claude5", claude_loop)

        for claude_dir in (projects_file, projects_closed, claude_closed, claude_loop):
            with self.subTest(claude_dir=claude_dir.name):
                self.assertEqual(discover_claude_sessions(str(claude_dir)), [])


def _assistant_line(uuid, timestamp, message_id, content, usage, stop_reason=None,
                    sid="imp1", model="claude-sonnet-4-5"):
    return {
        "type": "assistant", "uuid": uuid, "sessionId": sid, "timestamp": timestamp,
        "message": {
            "id": message_id, "role": "assistant", "model": model,
            "stop_reason": stop_reason, "content": content, "usage": usage,
        },
    }


def _span_attrs(span):
    attrs = {}
    for attr in span["attributes"]:
        value = attr["value"]
        if "arrayValue" in value:
            attrs[attr["key"]] = [item["stringValue"] for item in value["arrayValue"]["values"]]
        else:
            attrs[attr["key"]] = next(iter(value.values()))
    return attrs


class _ImportedSessionTest(unittest.TestCase):
    """Imports a transcript into a fresh store and exports it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = TraceStore(str(self.tmp / "trace"), use_workspace_env=False)

    def _import(self, lines):
        path = self.tmp / "session.jsonl"
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        with contextlib.redirect_stderr(io.StringIO()):
            return import_jsonl(str(path), store=self.store)

    def _spans(self, sid, convert):
        payload = convert(self.store.load_meta(sid), self.store.load_events(sid))
        return payload["resourceSpans"][0]["scopeSpans"][0]["spans"]


class TestImportedModelUsage(_ImportedSessionTest):
    """The model and usage import records reach cost and both OTLP formats (#564)."""

    def _issue_transcript(self):
        """The repro transcript from issue #564."""
        return self._import([
            {"type": "user", "uuid": "u1", "sessionId": "imp1",
             "timestamp": "2026-01-01T10:00:00.000Z",
             "message": {"role": "user", "content": "Hi"}},
            _assistant_line(
                "a1", "2026-01-01T10:00:02.000Z", "msg_1",
                [{"type": "text", "text": "Hello."}],
                {"input_tokens": 25, "output_tokens": 6,
                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                stop_reason="end_turn",
            ),
        ])

    def _split_transcript(self):
        """One message over three lines that share message.id, then a second message."""
        usage = {"input_tokens": 10, "cache_creation_input_tokens": 1000,
                 "cache_read_input_tokens": 5000}
        return self._import([
            {"type": "user", "uuid": "u1", "sessionId": "imp1",
             "timestamp": "2026-01-01T10:00:00.000Z",
             "message": {"role": "user", "content": "List the files"}},
            _assistant_line("a1", "2026-01-01T10:00:01.000Z", "msg_1",
                            [{"type": "thinking", "thinking": "Look first."}],
                            {**usage, "output_tokens": 1}),
            _assistant_line("a2", "2026-01-01T10:00:02.000Z", "msg_1",
                            [{"type": "text", "text": "Listing the files."}],
                            {**usage, "output_tokens": 1}),
            _assistant_line("a3", "2026-01-01T10:00:03.000Z", "msg_1",
                            [{"type": "tool_use", "id": "t1", "name": "Bash",
                              "input": {"command": "ls"}}],
                            {**usage, "output_tokens": 200}, stop_reason="tool_use"),
            {"type": "user", "uuid": "u2", "sessionId": "imp1",
             "timestamp": "2026-01-01T10:00:04.000Z",
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "t1", "content": "a.py"}]}},
            _assistant_line("a4", "2026-01-01T10:00:06.000Z", "msg_2",
                            [{"type": "text", "text": "One file."}],
                            {"input_tokens": 30, "output_tokens": 5}, stop_reason="end_turn"),
        ])

    def test_import_stores_the_message_id_and_stop_reason(self):
        sid = self._issue_transcript()
        [response] = [e for e in self.store.load_events(sid)
                      if e.event_type == EventType.ASSISTANT_RESPONSE]
        self.assertEqual(response.data["message_id"], "msg_1")
        self.assertEqual(response.data["stop_reason"], "end_turn")

    def test_cost_prices_the_recorded_usage(self):
        sid = self._issue_transcript()
        result = estimate_cost(self.store, sid)
        self.assertEqual((result.input_tokens, result.output_tokens), (25, 6))

    def test_both_otlp_formats_export_a_chat_span_with_the_recorded_usage(self):
        sid = self._issue_transcript()
        events = self.store.load_events(sid)
        [prompt] = [e for e in events if e.event_type == EventType.USER_PROMPT]
        [response] = [e for e in events if e.event_type == EventType.ASSISTANT_RESPONSE]
        for convert, root_event in ((session_to_otlp, "assistant_response"),
                                    (session_to_otlp_genai, "gen_ai.assistant.message")):
            with self.subTest(convert=convert.__name__):
                root, *children = self._spans(sid, convert)
                [chat] = [s for s in children if s["name"] == "chat claude-sonnet-4-5"]
                self.assertEqual(chat["kind"], 3)
                self.assertEqual(chat["parentSpanId"], root["spanId"])
                attrs = _span_attrs(chat)
                self.assertEqual(attrs["gen_ai.operation.name"], "chat")
                self.assertEqual(attrs["gen_ai.request.model"], "claude-sonnet-4-5")
                self.assertEqual(attrs["gen_ai.response.model"], "claude-sonnet-4-5")
                self.assertEqual(attrs["gen_ai.response.id"], "msg_1")
                self.assertEqual(attrs["gen_ai.usage.input_tokens"], "25")
                self.assertEqual(attrs["gen_ai.usage.output_tokens"], "6")
                self.assertEqual(attrs["gen_ai.response.finish_reasons"], ["end_turn"])
                self.assertEqual(attrs["agent.strace.timing"], "inferred")
                # Inferred: from the prompt the model answered to the response.
                self.assertEqual(chat["startTimeUnixNano"], _ts_to_nanos(prompt.timestamp))
                self.assertEqual(chat["endTimeUnixNano"], _ts_to_nanos(response.timestamp))
                self.assertEqual(_span_attrs(root)["agent.llm_requests"], "1")
                self.assertIn(root_event, [e["name"] for e in root["events"]])

    def test_a_split_message_counts_once(self):
        sid = self._split_transcript()
        self.assertEqual(self.store.load_meta(sid).llm_requests, 2)
        result = estimate_cost(self.store, sid)
        self.assertEqual((result.input_tokens, result.output_tokens), (6010 + 30, 200 + 5))
        self.assertEqual((result.cache_read_tokens, result.cache_write_tokens), (5000, 1000))

        events = self.store.load_events(sid)
        by_time = {e.timestamp - events[0].timestamp: e for e in events}
        for convert in (session_to_otlp, session_to_otlp_genai):
            with self.subTest(convert=convert.__name__):
                root, *children = self._spans(sid, convert)
                chats = [s for s in children if s["name"].startswith("chat")]
                self.assertEqual(len(chats), 2)
                self.assertEqual(_span_attrs(root)["agent.llm_requests"], str(len(chats)))
                first, second = (_span_attrs(span) for span in chats)
                self.assertEqual(
                    (first["gen_ai.response.id"], first["gen_ai.usage.input_tokens"],
                     first["gen_ai.usage.output_tokens"],
                     first["gen_ai.usage.cache_read.input_tokens"],
                     first["gen_ai.usage.cache_write.input_tokens"],
                     first["gen_ai.response.finish_reasons"]),
                    ("msg_1", "6010", "200", "5000", "1000", ["tool_use"]),
                )
                self.assertEqual(second["gen_ai.response.id"], "msg_2")
                # The first starts at the prompt, the second at the tool result.
                self.assertEqual(
                    [(s["startTimeUnixNano"], s["endTimeUnixNano"]) for s in chats],
                    [(_ts_to_nanos(by_time[0].timestamp), _ts_to_nanos(by_time[3].timestamp)),
                     (_ts_to_nanos(by_time[4].timestamp), _ts_to_nanos(by_time[6].timestamp))],
                )

    def test_a_synthetic_api_error_message_has_no_span(self):
        # Claude Code writes an API error as its own "<synthetic>" message,
        # with zero usage, and sends no model request for it.
        synthetic = _assistant_line(
            "a1", "2026-01-01T10:00:05.100Z", "3f2c9e1a",
            [{"type": "text", "text": "Not logged in. Please run /login"}],
            {"input_tokens": 0, "output_tokens": 0,
             "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
            stop_reason="stop_sequence", model="<synthetic>",
        )
        synthetic["isApiErrorMessage"] = True
        sid = self._import([
            {"type": "user", "uuid": "u1", "sessionId": "imp1",
             "timestamp": "2026-01-01T10:00:00.000Z",
             "message": {"role": "user", "content": "Hi"}},
            synthetic,
            _assistant_line("a2", "2026-01-01T10:00:08.000Z", "msg_1",
                            [{"type": "text", "text": "Hello."}],
                            {"input_tokens": 25, "output_tokens": 6}, stop_reason="end_turn"),
        ])
        events = self.store.load_events(sid)
        [prompt] = [e for e in events if e.event_type == EventType.USER_PROMPT]
        for convert, root_event in ((session_to_otlp, "assistant_response"),
                                    (session_to_otlp_genai, "gen_ai.assistant.message")):
            with self.subTest(convert=convert.__name__):
                root, *children = self._spans(sid, convert)
                [chat] = [s for s in children if s["name"].startswith("chat")]
                self.assertEqual(chat["name"], "chat claude-sonnet-4-5")
                # The synthetic message does not move the response's start.
                self.assertEqual(chat["startTimeUnixNano"], _ts_to_nanos(prompt.timestamp))
                self.assertEqual([e["name"] for e in root["events"]].count(root_event), 2)


_USAGE = {"input_tokens": 10, "output_tokens": 5}


def _prompt_line(text="Find the Python files"):
    return {"type": "user", "uuid": "u1", "sessionId": "imp1",
            "timestamp": "2026-01-01T10:00:00.000Z",
            "message": {"role": "user", "content": text}}


def _tool_use(tool_use_id, name, **arguments):
    return {"type": "tool_use", "id": tool_use_id, "name": name, "input": arguments}


def _results_line(uuid, timestamp, *results):
    return {"type": "user", "uuid": uuid, "sessionId": "imp1", "timestamp": timestamp,
            "message": {"role": "user", "content": [
                {"type": "tool_result", **result} for result in results]}}


class TestImportedToolResults(_ImportedSessionTest):
    """An imported tool_result pairs with its tool_use, as a hook result does (#578)."""

    def _glob_transcript(self, content="a.py\nb.py", **result):
        return self._import([
            _prompt_line(),
            _assistant_line("a1", "2026-01-01T10:00:01.000Z", "msg_1",
                            [_tool_use("toolu_01Glob", "Glob", pattern="**/*.py")],
                            _USAGE, stop_reason="tool_use"),
            _results_line("u2", "2026-01-01T10:00:01.250Z",
                          {"tool_use_id": "toolu_01Glob", "content": content, **result}),
            _assistant_line("a2", "2026-01-01T10:00:02.000Z", "msg_2",
                            [{"type": "text", "text": "Two files."}], _USAGE,
                            stop_reason="end_turn"),
        ])

    def _tool_spans(self, sid, convert):
        return [span for span in self._spans(sid, convert)[1:]
                if not span["name"].startswith("chat")]

    def _call_and_result(self, sid):
        events = self.store.load_events(sid)
        [call] = [e for e in events if e.event_type == EventType.TOOL_CALL]
        [result] = [e for e in events if e.event_type == EventType.TOOL_RESULT]
        return call, result

    def test_a_result_is_linked_to_its_call(self):
        call, result = self._call_and_result(self._glob_transcript())
        self.assertEqual((call.data["tool_use_id"], call.data["request_id"]),
                         ("toolu_01Glob", "toolu_01Glob"))
        self.assertEqual(result.parent_id, call.event_id)
        self.assertAlmostEqual(result.duration_ms, 250.0)
        self.assertEqual(result.data["tool_name"], "Glob")
        self.assertEqual(result.data["result"], "a.py\nb.py")
        self.assertEqual(result.data["content_preview"], "a.py\nb.py")

    def test_a_tool_call_exports_one_span_with_its_result(self):
        sid = self._glob_transcript()
        call, result = self._call_and_result(sid)
        for convert, name, output_key in (
            (session_to_otlp_genai, "execute_tool Glob", "gen_ai.tool.call.result"),
            (session_to_otlp, "tool/Glob", "tool.output"),
        ):
            with self.subTest(convert=convert.__name__):
                [span] = self._tool_spans(sid, convert)
                self.assertEqual(span["name"], name)
                self.assertEqual(span["status"], {"code": 0})
                self.assertEqual(span["startTimeUnixNano"], _ts_to_nanos(call.timestamp))
                self.assertGreater(int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"]),
                                   249_000_000)
                attrs = _span_attrs(span)
                self.assertEqual(attrs["gen_ai.tool.call.id"], "toolu_01Glob")
                self.assertEqual(attrs[output_key], "a.py\nb.py")
                if convert is session_to_otlp_genai:
                    self.assertEqual(attrs["agent.strace.request.event_id"], call.event_id)
                    self.assertEqual(attrs["agent.strace.response.event_id"], result.event_id)

    def test_an_error_result_exports_a_failed_tool_span(self):
        sid = self._glob_transcript(content="Path does not exist: /nope", is_error=True)
        for convert, name in ((session_to_otlp_genai, "execute_tool Glob"),
                              (session_to_otlp, "tool/Glob")):
            with self.subTest(convert=convert.__name__):
                root, *_ = self._spans(sid, convert)
                [span] = self._tool_spans(sid, convert)
                self.assertEqual(span["name"], name)
                self.assertEqual(span["status"],
                                 {"code": 2, "message": "Path does not exist: /nope"})
                self.assertIn("exception", [event["name"] for event in span["events"]])
                attrs = _span_attrs(span)
                self.assertEqual(attrs["gen_ai.tool.call.id"], "toolu_01Glob")
                self.assertNotIn("gen_ai.tool.call.result", attrs)
                self.assertNotIn("tool.output", attrs)
                # The failure did not recover, as for a failed hook call.
                self.assertEqual(root["status"]["code"], 2)
                if convert is session_to_otlp_genai:
                    self.assertEqual(attrs["error.type"], "_OTHER")
                    self.assertEqual(_span_attrs(root)["error.type"], "_OTHER")

    def test_an_unpaired_error_result_stays_a_failed_tool_span(self):
        # The log starts after the call was made. The result is still a tool
        # call, not the INTERNAL span of an error with no call (#573).
        sid = self._import([
            _results_line("u2", "2026-01-01T10:00:01.000Z",
                          {"tool_use_id": "toolu_gone", "content": "Permission denied",
                           "is_error": True}),
        ])
        for convert, name, op in ((session_to_otlp_genai, "execute_tool tool", "execute_tool"),
                                  (session_to_otlp, "tool/tool", "tool.call")):
            with self.subTest(convert=convert.__name__):
                [span] = self._tool_spans(sid, convert)
                self.assertEqual(span["name"], name)
                self.assertEqual(span["status"], {"code": 2, "message": "Permission denied"})
                attrs = _span_attrs(span)
                self.assertEqual(
                    (attrs["gen_ai.tool.call.id"], attrs["gen_ai.tool.name"],
                     attrs["gen_ai.operation.name"]),
                    ("toolu_gone", "tool", op),
                )
                if convert is session_to_otlp:
                    self.assertEqual(span["kind"], 3)
                else:
                    self.assertEqual(attrs["error.type"], "_OTHER")

    def test_two_calls_in_one_message_pair_by_id(self):
        sid = self._import([
            _prompt_line(),
            _assistant_line("a1", "2026-01-01T10:00:01.000Z", "msg_1",
                            [_tool_use("toolu_01Glob", "Glob", pattern="*.py")], _USAGE),
            _assistant_line("a2", "2026-01-01T10:00:01.100Z", "msg_1",
                            [_tool_use("toolu_01Read", "Read", file_path="a.py")], _USAGE,
                            stop_reason="tool_use"),
            _results_line("u2", "2026-01-01T10:00:02.000Z",
                          {"tool_use_id": "toolu_01Read", "content": "print(1)"},
                          {"tool_use_id": "toolu_01Glob", "content": "a.py"}),
        ])
        events = self.store.load_events(sid)
        calls = {e.event_id: e.data["tool_use_id"] for e in events
                 if e.event_type == EventType.TOOL_CALL}
        results = [e for e in events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual([calls[r.parent_id] for r in results], ["toolu_01Read", "toolu_01Glob"])
        self.assertEqual([r.data["tool_name"] for r in results], ["Read", "Glob"])
        self.assertEqual(
            sorted((span["name"], _span_attrs(span)["gen_ai.tool.call.id"],
                    _span_attrs(span)["gen_ai.tool.call.result"])
                   for span in self._tool_spans(sid, session_to_otlp_genai)),
            [("execute_tool Glob", "toolu_01Glob", "a.py"),
             ("execute_tool Read", "toolu_01Read", "print(1)")],
        )

    def test_a_result_pairs_only_within_its_context_stream(self):
        sidechain = {"isSidechain": True, "agentId": "explore"}
        sid = self._import([
            _prompt_line(),
            _assistant_line("a1", "2026-01-01T10:00:01.000Z", "msg_1",
                            [_tool_use("toolu_main", "Glob", pattern="*.py")], _USAGE),
            _assistant_line("a2", "2026-01-01T10:00:01.000Z", "msg_1",
                            [_tool_use("toolu_both", "Grep", pattern="x")], _USAGE,
                            stop_reason="tool_use"),
            {**_assistant_line("s1", "2026-01-01T10:00:02.000Z", "msg_s1",
                               [_tool_use("toolu_both", "Read", file_path="a.py")], _USAGE,
                               stop_reason="tool_use"), **sidechain},
            {**_results_line("s2", "2026-01-01T10:00:03.000Z",
                             {"tool_use_id": "toolu_both", "content": "read"},
                             {"tool_use_id": "toolu_main", "content": "stray"}), **sidechain},
            _results_line("u2", "2026-01-01T10:00:04.000Z",
                          {"tool_use_id": "toolu_both", "content": "grep"},
                          {"tool_use_id": "toolu_main", "content": "glob"}),
        ])
        events = self.store.load_events(sid)
        calls = {e.event_id: e.data["tool_name"] for e in events
                 if e.event_type == EventType.TOOL_CALL}
        paired = {(r.data["context_stream"], r.data["tool_use_id"]): calls.get(r.parent_id)
                  for r in events if r.event_type == EventType.TOOL_RESULT}
        self.assertEqual(paired, {
            ("sidechain:explore", "toolu_both"): "Read",
            ("sidechain:explore", "toolu_main"): None,
            ("main", "toolu_both"): "Grep",
            ("main", "toolu_main"): "Glob",
        })

    def test_a_result_with_no_pending_call_stays_unpaired(self):
        sid = self._import([
            _prompt_line(),
            _results_line("u2", "2026-01-01T10:00:01.000Z",
                          {"tool_use_id": "toolu_gone", "content": "early"}),
            _assistant_line("a1", "2026-01-01T10:00:02.000Z", "msg_1",
                            [_tool_use("toolu_01Glob", "Glob", pattern="*.py")], _USAGE,
                            stop_reason="tool_use"),
            _results_line("u3", "2026-01-01T10:00:03.000Z",
                          {"tool_use_id": "toolu_01Glob", "content": "a.py"},
                          {"tool_use_id": "toolu_01Glob", "content": "again"}),
        ])
        events = self.store.load_events(sid)
        [call] = [e for e in events if e.event_type == EventType.TOOL_CALL]
        results = [e for e in events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual([r.parent_id or None for r in results], [None, call.event_id, None])
        for unpaired in (results[0], results[2]):
            self.assertIsNone(unpaired.duration_ms)
            self.assertNotIn("tool_name", unpaired.data)
        spans = self._tool_spans(sid, session_to_otlp_genai)
        self.assertEqual(
            sorted((span["name"], _span_attrs(span)["gen_ai.tool.call.id"]) for span in spans),
            [("execute_tool Glob", "toolu_01Glob"), ("execute_tool tool", "toolu_01Glob"),
             ("execute_tool tool", "toolu_gone")],
        )

    def test_stats_and_behavior_counts_see_the_paired_call(self):
        sid = self._glob_transcript()
        args = argparse.Namespace(trace_dir=str(self.tmp / "trace"), session_id=sid,
                                  include_subagents=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cmd_stats(args), 0)
        self.assertRegex(out.getvalue(), r"Glob\s+1x  avg: 250ms")
        summary = behavior_analysis(self.store.load_events(sid)).summary
        self.assertEqual((summary.orphan_outcome_count, summary.failed_operation_count), (0, 0))

    def test_behavior_counts_an_error_result_as_a_failed_call(self):
        sid = self._glob_transcript(content="Path does not exist: /nope", is_error=True)
        summary = behavior_analysis(self.store.load_events(sid)).summary
        self.assertEqual(
            (summary.orphan_outcome_count, summary.failed_operation_count,
             summary.unresolved_failed_operation_count),
            (0, 1, 1),
        )


_VITEST_PASSED = " Test Files  2 passed (2)\n      Tests  5 passed (5)\n   Duration  512ms\n"
_COVERAGE_GATE = "ERROR: Coverage for lines (50%) does not meet global threshold (90%)\n"
# vitest prints its coverage gate after the coverage table. This table is long
# enough that the import's 2,000-character cut drops the gate.
_VITEST_GATE_FAILED = (_VITEST_PASSED + "src/module.ts | 50 | 100 | 50 | 50\n" * 60
                       + _COVERAGE_GATE)


class TestImportedRunnerSummaries(_ImportedSessionTest):
    """review reads no runner summary from a result the import cut short."""

    def _validation(self, command, content):
        sid = self._import([
            _prompt_line("Run the tests"),
            _assistant_line("a1", "2026-01-01T10:00:01.000Z", "msg_1",
                            [_tool_use("toolu_01Bash", "Bash", command=command)],
                            _USAGE, stop_reason="tool_use"),
            _results_line("u2", "2026-01-01T10:00:05.000Z",
                          {"tool_use_id": "toolu_01Bash", "content": content}),
        ])
        [result] = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        report = build_report(self.store, [LinkedSession(sid, "explicit")], Threshold())
        validation = next(f for f in report.findings if f.name == "validation")
        return result, validation, validation.facts["latest"][0]

    def test_a_result_cut_by_the_import_gives_no_outcome(self):
        result, validation, run = self._validation("npx vitest run --coverage 2>&1 | tail -80",
                                                   _VITEST_GATE_FAILED)
        self.assertNotIn(_COVERAGE_GATE.strip(), result.data["result"])
        self.assertEqual((run["outcome"], run["outcome_source"]), ("unknown", None))
        self.assertEqual(validation.status, "partial")
        self.assertNotIn("runner summary", validation.detail)

    def test_a_whole_passing_result_still_reads_passed(self):
        _, validation, run = self._validation("npx vitest run 2>&1 | tail -80", _VITEST_PASSED)
        self.assertEqual((run["outcome"], run["outcome_source"]), ("passed", "runner_summary"))
        self.assertEqual(validation.status, "present")


class TestImportCommandLine(unittest.TestCase):
    """What `agent-strace import` prints and exits with, parsed as the CLI parses it."""

    SID = "0a1b2c3d-1111-2222-3333-444455556666"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGENT_STRACE_WORKSPACE", "AGENT_STRACE_TENANT_ID", "COPILOT_HOME", "CODEX_HOME"):
            os.environ.pop(name, None)
        self.trace = self.tmp / "trace"
        self.dirs = ["--claude-dir", str(self.tmp / "claude"), "--copilot-dir", str(self.tmp / "copilot"),
                     "--codex-dir", str(self.tmp / "codex")]

    def run_import(self, *argv):
        from agent_trace.cli import build_parser

        args = build_parser().parse_args(["--trace-dir", str(self.trace), "import", *argv])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cmd_import(args)
        return code, out.getvalue(), err.getvalue()

    def claude_log(self):
        # Claude Code turns each "/" of /tmp/my-demo into "-", so the folder
        # name cannot tell it from /tmp/my/demo.
        path = self.tmp / "claude" / "projects" / "-tmp-my-demo" / f"{self.SID}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(_entry(self.SID)) + "\n", encoding="utf-8")
        return path

    def test_discover_prints_the_path_of_a_claude_log(self):
        path = self.claude_log()

        code, out, err = self.run_import("--discover", *self.dirs)

        self.assertEqual(code, 0, err)
        # The first 12 characters of the ID, as the Copilot and Codex lines print.
        self.assertIn(f"\n  {self.SID[:12]}       0 KB  {path}\n", out)
        self.assertNotIn("/tmp/my/demo", out)

    @unittest.skipIf(os.name == "nt", "control characters in file names")
    def test_discover_escapes_and_pads_a_claude_line(self):
        path = self.tmp / "claude" / "projects" / "-tmp-\x1b[2J" / "a\x1bb.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(_entry(self.SID)) + "\n", encoding="utf-8")
        stem, shown = "a\\x1bb", str(path).replace("\x1b", "\\x1b")

        code, out, err = self.run_import("--discover", *self.dirs)

        self.assertEqual(code, 0, err)
        self.assertNotIn("\x1b", out)
        self.assertIn(f"\n  {stem:<12}       0 KB  {shown}\n", out)

    def test_discover_refuses_what_it_would_ignore(self):
        self.claude_log()
        for extra, named in (
            (["x.jsonl"], "a path"),
            (["--enrich"], "--enrich"),
            (["--with-text"], "--with-text"),
            (["x.jsonl", "--enrich", "--with-text"], "a path, --enrich, --with-text"),
        ):
            with self.subTest(extra=extra):
                code, out, err = self.run_import("--discover", *self.dirs, *extra)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err, f"import: --discover cannot be combined with {named}\n")
        self.assertFalse(self.trace.exists())

    def test_flags_that_cannot_work_together_exit_2_with_one_line(self):
        log = str(self.claude_log())
        for argv, line in (
            ([log, "--with-text"], "import: --with-text needs --enrich"),
            (["--with-text"], "import: --with-text needs --enrich"),
            (["--commits", "HEAD~1..HEAD"], "import: --commits needs --entire"),
            ([log, "--format", "json"],
             "Usage: agent-strace import --grade-firewall <aw_session.jsonl|-> [--format text|json]"),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_import(*argv), (2, "", f"{line}\n"))
        self.assertFalse(self.trace.exists())

    def test_usage_lists_the_forms_in_the_docs(self):
        docs = (Path(__file__).resolve().parent.parent / "docs" / "commands.md").read_text(encoding="utf-8")
        forms = docs.split("### `import`\n```\n", 1)[1].split("```", 1)[0].splitlines()

        code, out, err = self.run_import()

        self.assertEqual((code, out), (1, ""))
        self.assertIn("agent-strace import --grade-firewall <aw_session.jsonl|-> [--format text|json]", forms)
        self.assertEqual(err, f"Usage: {forms[0]}\n" + "".join(f"       {form}\n" for form in forms[1:]))


if __name__ == "__main__":
    unittest.main()
