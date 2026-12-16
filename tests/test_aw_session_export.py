"""Tests for exporting a session as a gh-aw Unified Agent Session file."""

import argparse
import contextlib
import io
import json
import math
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.aw_session_checkpoint import VALID, checkpoint_line, verify
from agent_trace.aw_session_export import (
    SOURCE_PATH,
    canonical_json,
    session_to_aw_session,
    summary_lines,
)
from agent_trace.cli import cmd_export
from agent_trace.jsonl_import import import_jsonl
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

T0 = 1797393700.0  # 2026-12-16T04:01:40Z


def _records(raw):
    return [json.loads(line) for line in raw.decode("utf-8").splitlines()]


def _session():
    call = TraceEvent(EventType.TOOL_CALL, T0 + 2, event_id="c1", data={
        "tool_name": "Bash", "arguments": {"command": "pytest -q"}, "tool_use_id": "toolu_1",
    })
    result = TraceEvent(EventType.TOOL_RESULT, T0 + 3, event_id="r1", parent_id="c1",
                        duration_ms=1000, data={
                            "tool_name": "Bash", "result": "3 passed", "tool_use_id": "toolu_1",
                        })
    failed_call = TraceEvent(EventType.TOOL_CALL, T0 + 4, event_id="c2", data={
        "tool_name": "Read", "arguments": {"file_path": "missing.py"},
    })
    failure = TraceEvent(EventType.ERROR, T0 + 5, event_id="e1", parent_id="c2", data={
        "tool_name": "Read", "error": "No such file",
    })
    return [
        TraceEvent(EventType.SESSION_START, T0, data={
            "provider": "claude-code", "model": "claude-sonnet-4-6", "cwd": "/home/me/project",
        }),
        TraceEvent(EventType.USER_PROMPT, T0 + 1, data={"prompt": "run the tests"}),
        call, result, failed_call, failure,
        TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 6, data={
            "text": "Done.", "model": "claude-sonnet-4-6", "message_id": "msg_1",
            "usage": {"input_tokens": 100, "output_tokens": 20,
                      "cache_read_input_tokens": 900, "cache_creation_input_tokens": 50},
        }),
        # The same message recorded again: one request, as cost counts it.
        TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 6, data={
            "text": "", "message_id": "msg_1",
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }),
        TraceEvent(EventType.LLM_RESPONSE, T0 + 7, duration_ms=1500, data={
            "model": "gpt-5", "usage": {"input_tokens": 400, "output_tokens": 10},
        }),
        TraceEvent(EventType.FILE_READ, T0 + 8, data={"path": "a.py"}),
        TraceEvent(EventType.SESSION_END, T0 + 9, data={"duration_ms": 9000}),
    ]


class TestCanonicalJson(unittest.TestCase):
    def test_rfc8785_example(self):
        backslash = "\\"
        value = {
            "numbers": [333333333.33333329, 1e30, 4.50, 2e-3, 1e-27],
            "string": "€$\u000f\nA'B\"" + backslash + backslash + '"/',
            "literals": [None, True, False],
        }
        self.assertEqual(
            canonical_json(value),
            '{"literals":[null,true,false],"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
            '"string":"€$\\u000f\\nA\'B\\"\\\\\\\\\\"/"}',
        )

    def test_numbers_use_the_ecmascript_form(self):
        cases = {
            0.0: "0", -0.0: "0", 100.0: "100", 1e20: "100000000000000000000", 1e21: "1e+21",
            1e-6: "0.000001", 1e-7: "1e-7", 1.5e-7: "1.5e-7", 5e-324: "5e-324",
            -1.7976931348623157e308: "-1.7976931348623157e+308",
            9007199254740992: "9007199254740992", 2**60: "1152921504606847000",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(canonical_json(value), expected)

    def test_keys_sort_by_utf16_code_units(self):
        self.assertEqual(
            canonical_json({"ﬁ": 2, "\U0001f600": 1, "a": 3}),
            '{"a":3,"\U0001f600":1,"ﬁ":2}',
        )

    def test_unrepresentable_values_are_refused(self):
        for value in (math.nan, math.inf, "\ud800", {"k": [math.inf]}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                canonical_json(value)


class TestExport(unittest.TestCase):
    def setUp(self):
        self.raw, self.summary = session_to_aw_session(_session())
        self.records = _records(self.raw)
        self.by_type = {}
        for record in self.records:
            self.by_type.setdefault(record["type"], []).append(record)

    def test_file_shape_and_checkpoint(self):
        self.assertEqual(self.records[0], {
            "type": "session.format", "data": {"version": 1},
            "provenance": {"component": "collector", "phase": "conclusion",
                           "path": "usage/aw_session.jsonl", "index": 0},
        })
        self.assertEqual(self.records[-1]["type"], "session.checkpoint")
        result = verify(self.raw)
        self.assertEqual(result.state, VALID, result.reason)
        self.assertEqual(result.event_count, len(self.records) - 1)
        for line in self.raw.decode("utf-8").splitlines():
            self.assertEqual(line, canonical_json(json.loads(line)))

    def test_agent_records_have_dense_agent_provenance(self):
        agent = self.records[1:-1]
        self.assertEqual(
            [record["provenance"] for record in agent],
            [{"component": "agent", "phase": "agent", "path": SOURCE_PATH, "index": i}
             for i in range(len(agent))],
        )

    def test_mapping(self):
        self.assertEqual([r["type"] for r in self.records[1:-1]], [
            "session.init", "user.message", "tool.execution_start",
            "tool.execution_complete", "tool.execution_start", "tool.execution_complete",
            "assistant.message", "usage.report", "usage.report", "session.result",
        ])
        init = self.by_type["session.init"][0]
        self.assertEqual(init["data"], {"sourceEngine": "claude-code", "model": "claude-sonnet-4-6"})
        self.assertEqual(init["timestamp"], "2026-12-16T04:01:40.000Z")
        self.assertEqual(self.by_type["user.message"][0]["data"], {"content": "run the tests"})

    def test_tool_calls_pair_and_outcomes_are_not_invented(self):
        starts = self.by_type["tool.execution_start"]
        completes = self.by_type["tool.execution_complete"]
        self.assertEqual(starts[0]["data"], {
            "toolCallId": "toolu_1", "toolName": "Bash", "input": {"command": "pytest -q"},
        })
        self.assertEqual(completes[0]["data"], {
            "toolCallId": "toolu_1", "toolName": "Bash", "output": "3 passed",
            "durationMs": 1000,
        })
        # A call with no tool_use_id is paired through its event ID.
        self.assertEqual(starts[1]["data"]["toolCallId"], "c2")
        self.assertEqual(completes[1]["data"], {
            "toolCallId": "c2", "toolName": "Read", "success": False, "error": "No such file",
        })

    def test_only_recorded_usage_is_written(self):
        reports = self.by_type["usage.report"]
        self.assertEqual(reports[0]["data"], {
            "model": "claude-sonnet-4-6", "requestId": "msg_1",
            "usage": {"inputTokens": 1050, "inputTokensIncludeCache": True,
                      "cacheReadInputTokens": 900, "cacheCreationInputTokens": 50,
                      "outputTokens": 20, "totalTokens": 1070},
        })
        self.assertEqual(reports[1]["data"]["durationMs"], 1500)
        self.assertEqual(self.summary.usage_records, 2)
        self.assertEqual(self.summary.usage_without_duration, 1)

    def test_session_result_and_skipped_events(self):
        self.assertEqual(self.by_type["session.result"][0]["data"], {"durationMs": 9000})
        self.assertEqual(dict(self.summary.skipped), {"file_read": 1})
        lines = summary_lines(self.summary)
        self.assertIn("  11 records and a session.checkpoint\n", lines)
        self.assertIn("  2 model requests with recorded token usage\n", lines)
        self.assertIn("  1 of them recorded no duration: execution-duration will be unavailable\n",
                      lines)
        self.assertIn("  Not exported: file_read 1\n", lines)

    def test_inferred_times_are_not_written(self):
        event = TraceEvent(EventType.USER_PROMPT, T0, data={"prompt": "hi", "timing": "inferred"})
        raw, _ = session_to_aw_session([event])
        self.assertNotIn("timestamp", _records(raw)[1])

    def test_sidechain_events_carry_their_agent(self):
        call = TraceEvent(EventType.TOOL_CALL, T0, event_id="c1", data={
            "tool_name": "Grep", "tool_use_id": "t1", "is_sidechain": True, "agent_id": "sub-1",
        })
        raw, _ = session_to_aw_session([call])
        self.assertEqual(_records(raw)[1]["data"]["agentId"], "sub-1")

    def test_an_unrepresentable_record_is_skipped_and_counted(self):
        bad = TraceEvent(EventType.TOOL_CALL, T0, data={
            "tool_name": "Bash", "arguments": {"limit": math.inf},
        })
        raw, summary = session_to_aw_session([bad])
        self.assertEqual(len(_records(raw)), 2)
        self.assertEqual(
            dict(summary.skipped),
            {"tool.execution_start (not representable as canonical JSON)": 1},
        )
        self.assertEqual(verify(raw).state, VALID)

    def test_no_recorded_usage_warns(self):
        raw, summary = session_to_aw_session(
            [TraceEvent(EventType.USER_PROMPT, T0, data={"prompt": "hi"})]
        )
        self.assertIn("No model request recorded its token usage", summary_lines(summary))


class TestRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_gh_aw_file_survives_import_and_export(self):
        header = {"type": "session.format", "data": {"version": 1}, "provenance": {
            "component": "collector", "phase": "conclusion",
            "path": "usage/aw_session.jsonl", "index": 0,
        }}

        def agent(record_type, data, index, phase="agent"):
            return {"type": record_type, "data": data, "timestamp": f"2026-12-16T04:04:0{index}Z",
                    "provenance": {"component": "agent", "phase": phase,
                                   "path": "agent-session.jsonl", "index": index}}

        records = [
            header,
            agent("session.init", {"sessionId": "run-9", "sourceEngine": "claude"}, 0),
            agent("tool.execution_start", {"toolCallId": "t1", "toolName": "Bash",
                                           "input": {"command": "ls"}}, 1),
            agent("tool.execution_complete", {"toolCallId": "t1", "toolName": "Bash",
                                              "output": "a.py", "success": True,
                                              "durationMs": 12}, 2),
            agent("usage.report", {"requestId": "req-1", "durationMs": 900, "usage": {
                "inputTokens": 10, "outputTokens": 5, "inputTokensIncludeCache": False,
            }}, 3),
            agent("usage.report", {"requestId": "req-2", "durationMs": 300, "usage": {
                "inputTokens": 7, "outputTokens": 1, "inputTokensIncludeCache": False,
            }}, 4, phase="detection"),
        ]
        prefix = b"".join(canonical_json(r).encode() + b"\n" for r in records)
        source = self.tmp / "aw_session.jsonl"
        source.write_bytes(prefix + checkpoint_line(prefix, len(records)))
        store = TraceStore(str(self.tmp / "traces"), use_workspace_env=False)
        with contextlib.redirect_stderr(io.StringIO()):
            sid = import_jsonl(str(source), store=store)
        raw, _ = session_to_aw_session(store.load_events(sid), store.load_meta(sid))
        self.assertEqual(verify(raw).state, VALID)
        out = _records(raw)
        complete = next(r for r in out if r["type"] == "tool.execution_complete")
        self.assertEqual(complete["data"], {
            "toolCallId": "t1", "toolName": "Bash", "output": "a.py", "success": True,
            "durationMs": 12,
        })
        usage = [r for r in out if r["type"] == "usage.report"]
        self.assertEqual([r["provenance"]["phase"] for r in usage], ["agent", "detection"])
        self.assertEqual(usage[0]["data"]["usage"]["inputTokens"], 10)
        self.assertEqual(usage[0]["data"]["durationMs"], 900)


class TestCli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.trace = self.tmp / "traces"
        store = TraceStore(str(self.trace), use_workspace_env=False)
        meta = SessionMeta(agent_name="claude-code")
        store.create_session(meta)
        events = _session()
        for event in events:
            event.session_id = meta.session_id
        store.append_events(meta.session_id, events)
        self.sid = meta.session_id

    def _export(self, **extra):
        args = argparse.Namespace(
            trace_dir=str(self.trace), session_id=self.sid, format="aw-session", output="",
            endpoint=None, header=[], protocol=None, agent_id=None, scores=False,
            metrics=False, backend=None, anonymize=False, include_subagents=False,
            service_name="agent-strace", since=None, until=None, all=False,
        )
        for key, value in extra.items():
            setattr(args, key, value)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cmd_export(args)
        return code, out.getvalue(), err.getvalue()

    def test_output_file_is_written_as_bytes(self):
        path = self.tmp / "out.jsonl"
        code, out, err = self._export(output=str(path))
        self.assertEqual((code, out), (0, ""))
        self.assertTrue(err.startswith(f"aw_session export written to {path}\n"))
        self.assertEqual(verify(path.read_bytes()).state, VALID)

    def test_stdout(self):
        code, out, err = self._export()
        self.assertEqual(code, 0)
        self.assertEqual(verify(out.encode("utf-8")).state, VALID)
        self.assertIn("records and a session.checkpoint", err)


if __name__ == "__main__":
    unittest.main()
