"""Tests for importing gh-aw unified agent session files (aw_session.jsonl)."""

import argparse
import contextlib
import io
import json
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

from agent_trace.aw_session_checkpoint import checkpoint_line
from agent_trace.cost import estimate_cost
from agent_trace.jsonl_import import cmd_import, import_jsonl
from agent_trace.models import EventType
from agent_trace.otlp import session_to_otlp_genai
from agent_trace.reviewability import LinkedSession, Threshold, build_report
from agent_trace.session_outcome import recorded_session_status
from agent_trace.store import TraceStore

FIXTURES = Path(__file__).parent / "fixtures" / "aw_session"
_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def _header(version=1):
    return {
        "type": "session.format", "data": {"version": version},
        "provenance": {"component": "collector", "phase": "conclusion",
                       "path": "usage/aw_session.jsonl", "index": 0},
    }


def _record(record_type, data, index, *, timestamp=None, agent_id=None):
    record = {
        "type": record_type, "data": data,
        "provenance": {"component": "agent", "phase": "agent",
                       "path": "agent-session.jsonl", "index": index},
    }
    if timestamp is not None:
        record["timestamp"] = timestamp
    if agent_id is not None:
        record["agentId"] = agent_id
    return record


class _ImportCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.trace = self.tmp / "trace"
        self.store = TraceStore(str(self.trace), use_workspace_env=False)

    def _write(self, records, name="aw_session.jsonl"):
        path = self.tmp / name
        path.write_text(
            "".join(
                (r if isinstance(r, str) else json.dumps(r)) + "\n" for r in records
            ),
            encoding="utf-8",
        )
        return path

    def _import(self, path, store=None):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            sid = import_jsonl(str(path), store=store or self.store)
        return sid, err.getvalue()

    def _cli(self, path):
        args = argparse.Namespace(trace_dir=str(self.trace), discover=False, path=str(path))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = cmd_import(args)
        return code, out.getvalue(), err.getvalue()

    def _sessions(self):
        if not self.trace.is_dir():
            return []
        return sorted(
            p.name for p in self.trace.iterdir() if p.is_dir() and not p.name.startswith(".")
        )

    def _fixture(self, name):
        sid, _ = self._import(FIXTURES / name)
        return sid, self.store.load_events(sid)

    @staticmethod
    def _of(events, event_type, **match):
        return [
            e for e in events if e.event_type == event_type
            and all(e.data.get(k) == v for k, v in match.items())
        ]


class TestInputAccounting(_ImportCase):
    def test_legacy_provider_defaults_and_explicit_flags(self):
        # gh-aw #89265. Anthropic reports uncached input unless explicitly flagged.
        cases = [
            ("anthropic", 3, None, 26281),
            ("anthropic", 26281, True, 26281),
            ("openai", 25592, None, 26281),
            ("github-copilot", 25592, None, 26281),
            ("azure-openai", 25592, None, 26281),
            ("", 25592, None, 26281),
            ("openai", 3, False, 26281),
        ]
        records = [_header()]
        for i, (provider, count, flag, _) in enumerate(cases):
            usage = {"inputTokens": count, "cacheReadInputTokens": 25589,
                     "cacheCreationInputTokens": 689, "outputTokens": 10}
            if flag is not None:
                usage["inputTokensIncludeCache"] = flag
            records.append(_record("usage.report", {"provider": provider, "usage": usage}, i))
        sid, _ = self._import(self._write(records))
        events = self._of(self.store.load_events(sid), EventType.ASSISTANT_RESPONSE)
        self.assertEqual(len(events), len(cases))
        self.assertEqual(events[0].data["usage"]["input_tokens"], 3)
        cost = estimate_cost(self.store, sid)
        self.assertEqual(cost.input_tokens, sum(case[3] for case in cases))
        self.assertEqual(cost.cache_read_tokens, len(cases) * 25589)
        self.assertEqual(cost.cache_write_tokens, len(cases) * 689)


class TestHeader(_ImportCase):
    def assert_refused(self, records, message):
        path = self._write(records)
        code, _, err = self._cli(path)
        self.assertEqual(code, 1)
        self.assertEqual(err, f"Cannot import {path}: {message}\n")
        self.assertEqual(self._sessions(), [])

    def test_version_2_is_refused(self):
        self.assert_refused(
            [_header(2), _record("user.message", {"content": "hi"}, 0, timestamp=1)],
            "unsupported aw_session format version 2; this agent-strace reads version 1",
        )

    def test_invalid_version_is_refused(self):
        for version in ("1", True, 0, 1.5, None):
            with self.subTest(version=version):
                self.assert_refused(
                    [_header(version)],
                    "invalid session.format header: data.version must be a whole "
                    "number of at least 1",
                )

    def test_missing_header_is_refused(self):
        self.assert_refused(
            [_record("user.message", {"content": "hi"}, 0, timestamp=1)],
            "no session.format header; an aw_session.jsonl file starts with one",
        )

    def test_header_is_never_read_as_a_claude_transcript(self):
        claude_line = {
            "type": "user", "sessionId": "claude-1", "uuid": "u1",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "user", "content": "from a Claude transcript"},
        }
        sid, _ = self._import(self._write([_header(), claude_line]))
        events = self.store.load_events(sid)
        self.assertEqual(events[0].data["mode"], "aw-session-import")
        self.assertEqual(self._of(events, EventType.USER_PROMPT), [])
        self.assertEqual(events[-1].data["skipped_records"], {"user": 1})

    def test_claude_transcript_still_imports(self):
        claude_line = {
            "type": "user", "sessionId": "claude-1", "uuid": "u1",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "user", "content": "hello"},
        }
        sid, _ = self._import(self._write([claude_line]))
        events = self.store.load_events(sid)
        self.assertEqual(events[0].data["mode"], "claude-jsonl-import")


class TestClaudeEngine(_ImportCase):
    def setUp(self):
        super().setUp()
        self.sid, self.events = self._fixture("claude_engine.jsonl")

    def _tool_events(self, call_id):
        return [e for e in self.events if e.data.get("tool_use_id") == call_id]

    def test_session_identity(self):
        self.assertEqual(self.sid, "claude-run-0001")
        meta = self.store.load_meta(self.sid)
        self.assertEqual(meta.agent_name, "claude")
        self.assertEqual(meta.tool_calls, 4)
        self.assertEqual(meta.llm_requests, 2)
        self.assertEqual(meta.errors, 1)
        start = self.events[0].data
        self.assertEqual(start["engine"], "claude")
        self.assertNotIn("provider", start)
        self.assertEqual(start["repository"], "example-org/sample-repo")
        self.assertEqual(start["run_id"], 1001)

    def test_completed_call_pairs_by_tool_call_id(self):
        call, result = self._tool_events("call-read")
        self.assertEqual(call.event_type, EventType.TOOL_CALL)
        self.assertEqual(call.data["arguments"], {"path": "README.md"})
        self.assertEqual(result.event_type, EventType.TOOL_RESULT)
        self.assertEqual(result.parent_id, call.event_id)
        self.assertEqual(result.duration_ms, 900)
        self.assertIs(result.data["success"], True)
        self.assertEqual(
            result.data["provenance"],
            {"component": "agent", "phase": "agent", "path": "agent-session.jsonl",
             "index": 3, "timestampMs": 1791568804000},
        )

    def test_success_false_is_a_failed_tool(self):
        call, error = self._tool_events("call-label")
        self.assertEqual(error.event_type, EventType.ERROR)
        self.assertEqual(error.parent_id, call.event_id)
        self.assertEqual(error.data["tool_name"], "bash")
        self.assertEqual(error.data["exit_code"], 1)
        self.assertIn("HTTP 403", error.data["error"])

    def test_success_absent_records_no_outcome(self):
        call, result = self._tool_events("call-grep")
        self.assertEqual(result.event_type, EventType.TOOL_RESULT)
        self.assertEqual(result.parent_id, call.event_id)
        self.assertNotIn("success", result.data)
        self.assertEqual(result.duration_ms, 1000)

    def test_dangling_call_has_no_result(self):
        (call,) = self._tool_events("call-dangling")
        self.assertEqual(call.event_type, EventType.TOOL_CALL)
        self.assertFalse(any(e.parent_id == call.event_id for e in self.events))

    def test_orphan_completion_stays_unpaired(self):
        (result,) = self._tool_events("call-orphan")
        self.assertEqual(result.event_type, EventType.TOOL_RESULT)
        self.assertFalse(result.parent_id)
        self.assertEqual(result.data["tool_name"], "view")

    def test_untimed_event_gets_an_inferred_anchor(self):
        (message,) = self._of(self.events, EventType.ASSISTANT_RESPONSE, source_type="assistant.message")
        self.assertEqual(message.data["text"], "Labeled the issue as a bug.")
        self.assertEqual(message.data["timing"], "inferred")
        # The latest time its own source had recorded: the orphan completion.
        self.assertEqual(message.timestamp, 1791568810.0)
        timed = [e for e in self.events[1:-1] if e is not message]
        self.assertFalse(any("timing" in e.data for e in timed))
        self.assertEqual(self.events[-1].data["inferred_times"], 1)

    def test_repeated_request_and_unmapped_records_are_counted_not_stored(self):
        usage = self._of(self.events, EventType.ASSISTANT_RESPONSE, source_type="firewall.token_usage")
        self.assertEqual([e.data["message_id"] for e in usage], ["req-1", "req-2"])
        self.assertFalse(any(e.data.get("source_type") == "otel.span" for e in self.events))
        self.assertEqual(
            self.events[-1].data["skipped_records"],
            {"engine.heartbeat": 1, "firewall.token_usage (repeated requestId)": 1, "otel.span": 1},
        )

    def test_firewall_usage_exports_chat_spans_with_recorded_tokens(self):
        meta = self.store.load_meta(self.sid)
        payload = session_to_otlp_genai(meta, self.events)
        spans = [
            span for rs in payload["resourceSpans"] for ss in rs["scopeSpans"]
            for span in ss["spans"]
        ]
        chats = [span for span in spans if span["name"].startswith("chat ")]
        self.assertEqual([span["name"] for span in chats], ["chat claude-sonnet-4.5"] * 2)
        attrs = {
            a["key"]: next(iter(a["value"].values())) for a in chats[0]["attributes"]
        }
        self.assertEqual(attrs["gen_ai.response.id"], "req-1")
        self.assertEqual(int(attrs["gen_ai.usage.input_tokens"]), 2400)
        self.assertEqual(int(attrs["gen_ai.usage.cache_read.input_tokens"]), 1000)
        self.assertEqual(int(attrs["gen_ai.usage.cache_write.input_tokens"]), 200)
        self.assertEqual(int(attrs["gen_ai.usage.output_tokens"]), 80)
        self.assertEqual(attrs["agent.strace.timing"], "inferred")
        tools = sorted(span["name"] for span in spans if span["name"].startswith("execute_tool "))
        self.assertEqual(tools, [
            "execute_tool bash", "execute_tool edit_file", "execute_tool grep",
            "execute_tool read_file", "execute_tool view",
        ])

    def test_cost_uses_recorded_usage(self):
        result = estimate_cost(self.store, self.sid)
        self.assertEqual(result.input_tokens, 2700)
        self.assertEqual(result.cache_read_tokens, 1000)
        self.assertEqual(result.cache_write_tokens, 200)
        self.assertEqual(result.output_tokens, 120)

    def test_one_session_result_snapshot(self):
        end = self.events[-1]
        self.assertEqual(end.event_type, EventType.SESSION_END)
        self.assertEqual(end.data["status"], "success")
        self.assertEqual(end.data["num_turns"], 4)
        self.assertEqual(end.data["reported_cost_usd"], 0.0123)
        self.assertEqual(end.data["exit_code"], 0)
        # The result's usage is a snapshot; it adds nothing to the recorded total.
        self.assertEqual(self.store.load_meta(self.sid).total_tokens, 2820)
        self.assertEqual(self.store.load_meta(self.sid).total_duration_ms, 12000)
        self.assertEqual(recorded_session_status(self.events), "completed")

    def test_reimport_reports_already_imported(self):
        code, _, err = self._cli(FIXTURES / "claude_engine.jsonl")
        self.assertEqual(code, 0)
        self.assertTrue(err.startswith(
            "Session claude-run-0001 is already imported; nothing written.\n"))
        self.assertEqual(len(self.store.load_events(self.sid)), len(self.events))


class TestImportOutput(_ImportCase):
    def test_summary_lines(self):
        code, _, err = self._cli(FIXTURES / "claude_engine.jsonl")
        self.assertEqual(code, 0)
        self.assertIn("  1 event has no recorded time (timing: inferred)\n", err)
        self.assertIn(
            "  Skipped 3 records not imported: engine.heartbeat 1, "
            "firewall.token_usage (repeated requestId) 1, otel.span 1\n",
            err,
        )


class TestCodexEngine(_ImportCase):
    def setUp(self):
        super().setUp()
        self.sid, self.events = self._fixture("codex_engine.jsonl")

    def _response(self, request_id):
        (event,) = self._of(self.events, EventType.ASSISTANT_RESPONSE, message_id=request_id)
        return event

    def test_input_that_includes_cache_is_not_double_counted(self):
        r1 = self._response("r-1")
        self.assertEqual(r1.data["usage"], {
            "input_tokens": 5000, "cached_input_tokens": 4000,
            "output_tokens": 300, "reasoning_output_tokens": 120,
        })
        result = estimate_cost(self.store, self.sid)
        self.assertEqual(result.input_tokens, 11700)
        self.assertEqual(result.cache_read_tokens, 9500)
        self.assertEqual(result.output_tokens, 550)
        self.assertEqual(self.store.load_meta(self.sid).total_tokens, 12250)

    def test_failed_request_and_detection_phase(self):
        r3 = self._response("r-3")
        self.assertEqual(r3.data["status"], "failed")
        self.assertEqual(r3.data["http_status"], 503)
        self.assertNotIn("usage", r3.data)
        d1 = self._response("d-1")
        self.assertEqual(d1.data["context_stream"], "detection")

    def test_results_are_snapshots_not_sums(self):
        end = self.events[-1].data
        self.assertEqual(end["status"], "failed")
        self.assertEqual(end["result_source_type"], "turn.failed")
        # Each result's error entries are kept, structured ones as JSON.
        self.assertEqual(
            end["errors"], ["upstream returned invalid_request_body", '{"message":"[redacted]"}'],
        )
        self.assertEqual(end["exit_code"], 78)
        self.assertEqual(end["error_codes"], ["invalid_request_body"])
        self.assertEqual(recorded_session_status(self.events), "terminated")


class TestSubagents(_ImportCase):
    def test_pi_subagents(self):
        sid, events = self._fixture("pi_interleaved.jsonl")
        starts = self._of(events, EventType.SUBAGENT_START)
        stops = self._of(events, EventType.SUBAGENT_STOP)
        self.assertEqual(
            [(e.data["agent_id"], e.data["agent_type"]) for e in starts],
            [("alpha-invocation", "a-reader"), ("zeta-invocation", "z-reader")],
        )
        self.assertEqual(
            sorted(e.data["agent_id"] for e in stops), ["alpha-invocation", "zeta-invocation"],
        )
        for event in starts + stops:
            self.assertTrue(event.data["is_sidechain"])
            self.assertEqual(event.data["context_stream"], f"sidechain:{event.data['agent_id']}")
        # subagent.request repeats the proxy's accounting, so only the proxy is kept.
        usage = self._of(events, EventType.ASSISTANT_RESPONSE)
        self.assertEqual(len(usage), 5)
        self.assertEqual(events[-1].data["skipped_records"], {"subagent.request": 4})
        self.assertEqual(self.store.load_meta(sid).total_tokens, 220)

    def test_subagent_tool_calls_pair_within_the_subagent(self):
        records = [
            _header(),
            _record("session.init", {"sessionId": "main-1", "sourceEngine": "claude"}, 0),
            _record("subagent.started", {"agentName": "explore", "agentType": "explore"}, 1,
                    timestamp=1000, agent_id="sub-1"),
            _record("tool.execution_start", {"toolCallId": "t1", "toolName": "view"}, 2,
                    timestamp=2000),
            _record("tool.execution_start", {"toolCallId": "t1", "toolName": "grep"}, 3,
                    timestamp=3000, agent_id="sub-1"),
            _record("tool.execution_complete", {"toolCallId": "t1", "success": True}, 4,
                    timestamp=4000, agent_id="sub-1"),
            _record("subagent.completed", {"agentName": "explore"}, 5,
                    timestamp=5000, agent_id="sub-1"),
        ]
        sid, _ = self._import(self._write(records))
        events = self.store.load_events(sid)
        main_call, sub_call = self._of(events, EventType.TOOL_CALL)
        (result,) = self._of(events, EventType.TOOL_RESULT)
        self.assertEqual(result.parent_id, sub_call.event_id)
        self.assertEqual(result.data["tool_name"], "grep")
        self.assertEqual(result.data["agent_type"], "explore")
        self.assertEqual(sub_call.data["context_stream"], "sidechain:sub-1")
        self.assertEqual(main_call.data["context_stream"], "main")


class TestTimesAndRedaction(_ImportCase):
    def test_fully_untimed_file_is_marked_untimed(self):
        records = [
            _header(),
            _record("session.init", {"sessionId": "untimed-1"}, 0),
            _record("user.message", {"content": "hi"}, 1),
        ]
        sid, _ = self._import(self._write(records))
        (prompt,) = self._of(self.store.load_events(sid), EventType.USER_PROMPT)
        self.assertEqual(prompt.data["timing"], "untimed")
        self.assertEqual(prompt.timestamp, 0.0)
        end = self.store.load_events(sid)[-1].data
        self.assertEqual(end["untimed_events"], 1)
        self.assertNotIn("inferred_times", end)

    def test_secrets_are_redacted_before_storing(self):
        records = [
            _header(),
            _record("session.init", {"sessionId": "secret-1"}, 0),
            _record("tool.execution_start",
                    {"toolCallId": "t1", "toolName": "bash", "input": f"echo {_TOKEN}"}, 1,
                    timestamp=1000),
            _record("tool.execution_complete",
                    {"toolCallId": "t1", "success": True, "output": f"token={_TOKEN}"}, 2,
                    timestamp=2000),
            _record("session.result", {"status": "success", "errors": [f"bad {_TOKEN}"]}, 3),
        ]
        store = TraceStore(str(self.trace), redact=True, use_workspace_env=False)
        sid, err = self._import(self._write(records), store=store)
        self.assertIn("redacted secrets", err)
        stored = "".join(
            p.read_text(encoding="utf-8") for p in (self.trace / sid).iterdir() if p.is_file()
        )
        self.assertNotIn("ghp_", stored)
        events = store.load_events(sid)
        (call,) = self._of(events, EventType.TOOL_CALL)
        (result,) = self._of(events, EventType.TOOL_RESULT)
        self.assertTrue(call.redacted)
        self.assertTrue(result.redacted)
        self.assertIn("[REDACTED:github-token]", result.data["result"])
        self.assertTrue(events[-1].data["redacted_errors"])

    def test_structured_values_are_redacted_by_key_before_they_become_text(self):
        records = [
            _header(),
            _record("session.init", {"sessionId": "secret-2"}, 0),
            _record("tool.execution_start",
                    {"toolCallId": "t1", "toolName": "login",
                     "input": [{"password": "hunter2-plain"}]}, 1, timestamp=1000),
            _record("tool.execution_complete",
                    {"toolCallId": "t1", "success": True,
                     "structuredContent": {"token": "tok-plain-123", "user": "octo"}}, 2,
                    timestamp=2000),
            _record("session.error", {"message": {"authorization": "s3cr3t-plain"}}, 3,
                    timestamp=3000),
            _record("session.result",
                    {"status": "failed", "errors": [{"api_key": "key-plain-456"}]}, 4),
        ]
        store = TraceStore(str(self.trace), redact=True, use_workspace_env=False)
        sid, _ = self._import(self._write(records), store=store)
        stored = "".join(
            p.read_text(encoding="utf-8") for p in (self.trace / sid).iterdir() if p.is_file()
        )
        for plain in ("hunter2-plain", "tok-plain-123", "s3cr3t-plain", "key-plain-456"):
            self.assertNotIn(plain, stored)
        events = store.load_events(sid)
        (call,) = self._of(events, EventType.TOOL_CALL)
        (result,) = self._of(events, EventType.TOOL_RESULT)
        (error,) = self._of(events, EventType.ERROR)
        self.assertTrue(call.redacted and result.redacted and error.redacted)
        self.assertEqual(
            json.loads(result.data["result"]),
            {"token": "[REDACTED:sensitive]", "user": "octo"},
        )
        self.assertTrue(events[-1].data["redacted_errors"])


class TestMalformedTimes(_ImportCase):
    def test_bad_nanosecond_timestamps_fall_back_to_the_anchor(self):
        otel = {"component": "otel", "phase": "agent", "path": "otel.jsonl"}
        records = [
            _header(),
            {"type": "session.collection",
             "data": {"sources": [dict(otel, timestampUnit="nanoseconds")]},
             "provenance": {"component": "collector", "phase": "conclusion",
                            "path": "usage/aw_session.jsonl", "index": 1}},
            _record("session.init", {"sessionId": "bad-times"}, 0,
                    timestamp="2026-01-01T00:00:00Z"),
        ]
        for index, stamp in enumerate(("1" * 400, "\u00b2", "1" * 5000)):
            records.append({
                "type": "user.message", "timestamp": stamp, "data": {"content": "hi"},
                "provenance": dict(otel, index=index),
            })
        code, _, err = self._cli(self._write(records))
        self.assertEqual(code, 0, err)
        prompts = self._of(self.store.load_events("bad-times"), EventType.USER_PROMPT)
        self.assertEqual([p.data["timing"] for p in prompts], ["inferred"] * 3)


_VITEST_PASSED = " Test Files  2 passed (2)\n      Tests  5 passed (5)\n   Duration  512ms\n"
_COVERAGE_GATE = "ERROR: Coverage for lines (50%) does not meet global threshold (90%)\n"
# vitest prints its coverage gate after the coverage table. This table is long
# enough that the import's 2,000-character cut drops the gate.
_VITEST_GATE_FAILED = (_VITEST_PASSED + "src/module.ts | 50 | 100 | 50 | 50\n" * 60
                       + _COVERAGE_GATE)


class TestRunnerSummaries(_ImportCase):
    """review reads no runner summary from a tool output that was cut short."""

    def _validation(self, command, **completion):
        records = [
            _header(),
            _record("session.init", {"sessionId": "vitest-1", "sourceEngine": "copilot"}, 0),
            _record("tool.execution_start",
                    {"toolCallId": "t1", "toolName": "bash", "input": {"command": command}}, 1,
                    timestamp=1000),
            _record("tool.execution_complete",
                    {"toolCallId": "t1", "success": True, **completion}, 2, timestamp=5000),
        ]
        sid, _ = self._import(self._write(records))
        (result,) = self._of(self.store.load_events(sid), EventType.TOOL_RESULT)
        report = build_report(self.store, [LinkedSession(sid, "explicit")], Threshold())
        validation = next(f for f in report.findings if f.name == "validation")
        return result, validation, validation.facts["latest"][0]

    def assert_unknown(self, validation, run):
        self.assertEqual((run["outcome"], run["outcome_source"]), ("unknown", None))
        self.assertEqual(validation.status, "partial")
        self.assertNotIn("runner summary", validation.detail)

    def test_output_cut_by_the_import_gives_no_outcome(self):
        result, validation, run = self._validation("npx vitest run --coverage 2>&1 | tail -80",
                                                   output=_VITEST_GATE_FAILED)
        self.assertNotIn(_COVERAGE_GATE.strip(), result.data["result"])
        self.assert_unknown(validation, run)

    def test_output_the_source_cut_short_gives_no_outcome(self):
        result, validation, run = self._validation("npx vitest run --coverage 2>&1 | tail -80",
                                                   output=_VITEST_PASSED, outputTruncated=True)
        self.assertIs(result.data["output_truncated"], True)
        self.assert_unknown(validation, run)

    def test_a_whole_passing_output_still_reads_passed(self):
        _, validation, run = self._validation("npx vitest run 2>&1 | tail -80",
                                              output=_VITEST_PASSED)
        self.assertEqual((run["outcome"], run["outcome_source"]), ("passed", "runner_summary"))
        self.assertEqual(validation.status, "present")


def _canonical(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _checkpointed(records, *, count=None, newline=b"\n"):
    """Return file bytes for ``records`` followed by a checkpoint over those bytes."""
    prefix = b"".join(_canonical(r).encode("utf-8") + newline for r in records)
    return prefix + checkpoint_line(prefix, len(records) if count is None else count)


def _replace_checkpoint(raw, change):
    """Return ``raw`` with its checkpoint record changed by ``change`` (a dict -> None)."""
    body, line = raw[:-1].rsplit(b"\n", 1)
    record = json.loads(line)
    change(record)
    return body + b"\n" + _canonical(record).encode("utf-8") + b"\n"


_RUN = [
    _header(),
    _record("session.init", {"sessionId": "run-1", "sourceEngine": "claude"}, 0,
            timestamp="2026-12-16T04:04:00Z"),
    _record("user.message", {"content": "fix the build"}, 1,
            timestamp="2026-12-16T04:04:01Z"),
]


class TestCheckpoint(_ImportCase):
    def _write_bytes(self, raw, name="aw_session.jsonl"):
        path = self.tmp / name
        path.write_bytes(raw)
        return path

    def assert_refused(self, raw, reason):
        path = self._write_bytes(raw)
        code, _, err = self._cli(path)
        self.assertEqual(code, 1)
        self.assertEqual(err, f"Cannot import {path}: invalid session.checkpoint: {reason}\n")
        self.assertEqual(self._sessions(), [])

    def test_verified_file_imports_and_records_the_check(self):
        code, out, err = self._cli(self._write_bytes(_checkpointed(_RUN)))
        self.assertEqual(code, 0, err)
        self.assertIn("  Checkpoint verified: sha256 ", err + out)
        self.assertIn("…, 3 records\n", err + out)
        events = self.store.load_events("run-1")
        checkpoint = events[0].data["source_checkpoint"]
        self.assertEqual(checkpoint["state"], "valid")
        self.assertEqual(checkpoint["event_count"], 3)
        self.assertEqual(len(checkpoint["digest_prefix"]), 16)
        # The checkpoint is file metadata: neither stored nor counted as skipped.
        self.assertNotIn("skipped_records", events[-1].data)
        self.assertEqual(len(self._of(events, EventType.USER_PROMPT)), 1)

    def test_crlf_file_is_hashed_as_written(self):
        sid, _ = self._import(self._write_bytes(_checkpointed(_RUN, newline=b"\r\n")))
        events = self.store.load_events(sid)
        self.assertEqual(events[0].data["source_checkpoint"]["state"], "valid")
        self.assertEqual(len(self._of(events, EventType.USER_PROMPT)), 1)

    def test_file_without_a_checkpoint_is_unverified(self):
        code, out, err = self._cli(FIXTURES / "claude_engine.jsonl")
        self.assertEqual(code, 0)
        self.assertIn("  No session.checkpoint: the file's integrity is not verified\n", err + out)
        sid = self._sessions()[0]
        events = self.store.load_events(sid)
        self.assertEqual(events[0].data["source_checkpoint"], {"state": "absent"})

    def test_a_changed_byte_is_refused(self):
        raw = _checkpointed(_RUN).replace(b"fix the build", b"fix the bulid")
        path = self._write_bytes(raw)
        code, _, err = self._cli(path)
        self.assertEqual(code, 1)
        self.assertIn("invalid session.checkpoint: digest mismatch:", err)
        self.assertEqual(self._sessions(), [])

    def test_a_wrong_record_count_is_refused(self):
        self.assert_refused(
            _checkpointed(_RUN, count=2),
            "record count mismatch: the checkpoint records 2, the file has 3",
        )

    def test_content_after_the_checkpoint_is_refused(self):
        raw = _checkpointed(_RUN)
        self.assert_refused(raw + b"\n", "content follows the session.checkpoint")
        self.assert_refused(
            raw + _canonical(_RUN[2]).encode() + b"\n", "content follows the session.checkpoint",
        )

    def test_a_second_checkpoint_is_refused(self):
        raw = _checkpointed(_RUN)
        line = raw[:-1].rsplit(b"\n", 1)[1] + b"\n"
        self.assert_refused(raw + line, "the file has more than one session.checkpoint")

    def test_a_checkpoint_without_its_final_lf_is_refused(self):
        self.assert_refused(
            _checkpointed(_RUN)[:-1], "the session.checkpoint line does not end with LF",
        )

    def test_a_blank_line_before_the_checkpoint_is_refused(self):
        prefix = b"".join(_canonical(r).encode() + b"\n" for r in _RUN) + b"\n"
        self.assert_refused(
            prefix + checkpoint_line(prefix, 3), "line 4 is blank in a checkpointed file",
        )

    def test_a_legacy_agy_step_is_not_the_checkpoint(self):
        agy = {"type": "session.checkpoint", "data": {"step_type": "checkpoint"},
               "provenance": {"component": "agent", "phase": "agent",
                              "path": "agent-stdio.log", "index": 3}}
        reply = _record("assistant.message", {"content": "done"}, 4,
                        timestamp="2026-12-16T04:04:02Z")
        # Without a final checkpoint: unverified, and the step is counted.
        sid, _ = self._import(self._write_bytes(
            b"".join(_canonical(r).encode() + b"\n" for r in [*_RUN, agy, reply])
        ))
        events = self.store.load_events(sid)
        self.assertEqual(events[0].data["source_checkpoint"], {"state": "absent"})
        self.assertEqual(
            events[-1].data["skipped_records"], {"session.checkpoint (legacy Agy step)": 1},
        )
        self.assertEqual(len(self._of(events, EventType.ASSISTANT_RESPONSE)), 1)

    def test_a_legacy_agy_step_before_the_checkpoint_verifies(self):
        agy = {"type": "session.checkpoint", "data": {},
               "provenance": {"component": "agent", "phase": "agent",
                              "path": "agent-stdio.log", "index": 3}}
        code, out, err = self._cli(self._write_bytes(_checkpointed([*_RUN, agy])))
        self.assertEqual(code, 0, err)
        self.assertIn("…, 4 records\n", err + out)

    def test_a_cut_checkpoint_line_is_refused(self):
        # A download cut inside the checkpoint's last member. A cut before its
        # "type" leaves nothing that names it, as for gh-aw's own verifier.
        raw = _checkpointed(_RUN)
        self.assert_refused(
            raw[:-2], "line 4 names session.checkpoint but is not valid JSON",
        )

    def test_a_checkpoint_hidden_behind_a_second_type_is_refused(self):
        line = (b'{"type":"session.checkpoint","type":"user.message","data":{},'
                b'"provenance":{"component":"agent","phase":"agent","path":"p","index":9}}\n')
        prefix = b"".join(_canonical(r).encode() + b"\n" for r in _RUN)
        self.assert_refused(prefix + line, "line 4 has more than one type member")

    def test_a_carriage_return_inside_a_record_is_imported_as_verified(self):
        # JSON allows CR as whitespace; only LF ends a record.
        prompt = b'{"type":"user.message",\r"data":{"content":"cr"},"provenance":{"component":"agent","phase":"agent","path":"agent-session.jsonl","index":2}}\n'
        prefix = b"".join(_canonical(r).encode() + b"\n" for r in _RUN) + prompt
        code, out, err = self._cli(self._write_bytes(prefix + checkpoint_line(prefix, 4)))
        self.assertEqual(code, 0, err)
        self.assertNotIn("unreadable", err + out)
        events = self.store.load_events("run-1")
        self.assertEqual(
            [e.data["prompt"] for e in self._of(events, EventType.USER_PROMPT)],
            ["fix the build", "cr"],
        )

    def test_the_session_id_digest_is_unchanged_for_crlf_files(self):
        records = [_header(), _record("user.message", {"content": "hi"}, 0, timestamp=1)]
        lf = "".join(json.dumps(r) + "\n" for r in records).encode()
        first = self.tmp / "lf.jsonl"
        first.write_bytes(lf)
        second = self.tmp / "crlf.jsonl"
        second.write_bytes(lf.replace(b"\n", b"\r\n"))
        sid_lf, _ = self._import(first)
        other = TraceStore(str(self.tmp / "other"), use_workspace_env=False)
        sid_crlf, _ = self._import(second, store=other)
        self.assertEqual(sid_lf, sid_crlf)

    def test_malformed_checkpoints_are_refused(self):
        cases = [
            (lambda r: r["data"].update(version=2),
             "unsupported checkpoint version 2; this agent-strace verifies version 1"),
            (lambda r: r["data"].update(extra=1),
             "the checkpoint data must have exactly algorithm, digest, eventCount and version"),
            (lambda r: r.update(timestamp="2026-12-16T04:04:02Z"),
             "the checkpoint must have exactly type, data and provenance"),
            (lambda r: r["data"].update(algorithm="sha512"),
             "the checkpoint algorithm is not sha256"),
            (lambda r: r["data"].update(digest=r["data"]["digest"].upper()),
             "the checkpoint digest is not 64 lowercase hexadecimal characters"),
            (lambda r: r["data"].update(eventCount=True),
             "the checkpoint eventCount is not a whole number in range"),
            (lambda r: r["provenance"].update(index=0),
             "the checkpoint provenance index does not equal its eventCount"),
            (lambda r: r["provenance"].update(phase="agent"),
             "the checkpoint provenance phase is not 'conclusion'"),
        ]
        for change, reason in cases:
            with self.subTest(reason=reason):
                self.assert_refused(_replace_checkpoint(_checkpointed(_RUN), change), reason)

    def test_a_repeated_member_is_refused(self):
        raw = _checkpointed(_RUN)
        body, line = raw[:-1].rsplit(b"\n", 1)
        line = line.replace(b'"version":1}', b'"version":1,"vers\\u0069on":1}')
        self.assert_refused(
            body + b"\n" + line + b"\n", "the checkpoint repeats the member 'version'",
        )


class TestRunOutcome(_ImportCase):
    @staticmethod
    def _from(record_type, data, component, phase, path, index=0):
        return {
            "type": record_type, "data": data,
            "provenance": {"component": component, "phase": phase, "path": path,
                           "index": index},
        }

    def _end(self, records):
        sid, _ = self._import(self._write([*_RUN, *records]))
        return self.store.load_events(sid)[-1].data

    def test_grader_results_keep_value_status_and_declared_threshold(self):
        manifest = self._from("grader.manifest", {"version": 2, "graders": [
            {"id": "tool-success-rate", "source": "builtin", "threshold": 0.8,
             "direction": "higher_is_better", "min": 0, "max": 1, "enabled": True},
        ]}, "grader", "conclusion", "usage/graders/grader_manifest.json")
        result = self._from("grader.result", {"version": 2, "run": {
            "graderCount": 2, "passed": 1, "failed": 0, "errors": 0,
        }, "results": [
            {"id": "tool-success-rate", "name": "Tool Success Rate", "source": "builtin",
             "status": "pass", "unit": "ratio", "value": 0.875, "passed": True,
             "implementation": {"id": "gh-aw/graders", "version": 2}},
            {"id": "policy-near-miss", "status": "unavailable", "unit": "ratio",
             "value": None, "passed": None,
             "message": "not applicable: no declared objectives in the trace"},
        ]}, "grader", "conclusion", "usage/graders/grader_results.json")
        end = self._end([manifest, result])
        self.assertEqual(end["graders"], [
            {"id": "tool-success-rate", "name": "Tool Success Rate", "source": "builtin",
             "status": "pass", "unit": "ratio", "value": 0.875, "passed": True,
             "implementation": {"id": "gh-aw/graders", "version": 2},
             "direction": "higher_is_better", "threshold": 0.8, "min": 0, "max": 1,
             "enabled": True},
            {"id": "policy-near-miss", "status": "unavailable", "unit": "ratio",
             "value": None, "passed": None,
             "message": "not applicable: no declared objectives in the trace"},
        ])
        self.assertEqual(
            end["grader_run"], {"grader_count": 2, "passed": 1, "failed": 0, "errors": 0},
        )
        self.assertNotIn("skipped_records", end)

    def test_import_output_summarizes_grades_and_safe_outputs(self):
        result = self._from("grader.result", {"results": [
            {"id": "a", "status": "pass", "value": 1},
            {"id": "b", "status": "unavailable", "value": None},
            {"id": "c", "status": "unavailable", "value": None},
        ]}, "grader", "conclusion", "usage/graders/grader_results.json")
        output = self._from("safe_output.execution", {
            "type": "create_pull_request", "status": "success", "staged": False,
            "url": "https://github.com/octo/repo/pull/7",
        }, "safe_output", "safe_outputs", "safe-output-executions.jsonl")
        code, out, err = self._cli(self._write([*_RUN, result, output]))
        self.assertEqual(code, 0)
        self.assertIn("  gh-aw graders: 3 results (2 unavailable, 1 pass)\n", err + out)
        self.assertIn("  Safe outputs: create_pull_request success\n", err + out)

    def test_a_missing_value_is_not_stored_as_null(self):
        digest = "ab" * 32
        result = self._from("grader.result", {"results": [
            {"id": "custom-1", "source": "javascript", "status": "error",
             "implementation": {"id": "custom", "version": 1, "digest": f"sha256:{digest}"}},
        ]}, "grader", "conclusion", "usage/graders/grader_results.json")
        grade = self._end([result])["graders"][0]
        self.assertNotIn("value", grade)
        self.assertNotIn("passed", grade)
        self.assertEqual(grade["implementation"], {
            "id": "custom", "version": 1, "digest_prefix": digest[:16],
        })

    def test_grades_from_another_source_are_not_kept(self):
        spoofed = _record("grader.result", {"results": [
            {"id": "tool-success-rate", "status": "pass", "value": 1},
        ]}, 3)
        end = self._end([spoofed])
        self.assertNotIn("graders", end)
        self.assertEqual(end["skipped_records"], {"grader.result (unexpected source)": 1})

    def test_job_detection_runtime_and_routing_outcomes(self):
        end = self._end([
            self._from("workflow.job_result", {"jobId": "agent", "result": "success",
                                               "durationMs": 144000},
                       "workflow", "conclusion", "usage/aw_session.jsonl"),
            self._from("detection.result", {
                "conclusion": "success", "jobResult": "success", "reason": "",
                "promptInjection": False, "secretLeak": False, "maliciousPatch": False,
            }, "detection", "detection", "usage/detection/detection_result.json"),
            self._from("firewall.agent_runtime_outcome", {
                "outcome": "timed_out", "exitCode": 124, "agentTimeoutMinutes": 10,
            }, "firewall", "agent",
                "sandbox/firewall/logs/api-proxy-logs/agent-runtime/host-outcome.json"),
            self._from("routing.observation", {"outcome": "skip", "reason": "rate_limited"},
                       "collector", "conclusion", "usage/aw_session.jsonl"),
        ])
        self.assertEqual(
            end["job_results"], [{"job": "agent", "result": "success", "duration_ms": 144000}],
        )
        self.assertEqual(end["threat_detection"], {
            "conclusion": "success", "job_result": "success", "reason": "",
            "prompt_injection": False, "secret_leak": False, "malicious_patch": False,
        })
        self.assertEqual(end["runtime_outcome"], {
            "outcome": "timed_out", "exit_code": 124, "agent_timeout_minutes": 10,
        })
        self.assertEqual(end["routing_verdict"], {"outcome": "skip", "reason": "rate_limited"})

    def test_runtime_outcome_from_an_agent_writable_path_is_not_kept(self):
        end = self._end([self._from(
            "firewall.agent_runtime_outcome", {"outcome": "cancelled"}, "firewall", "agent",
            "agent/host-outcome.json",
        )])
        self.assertNotIn("runtime_outcome", end)
        self.assertEqual(
            end["skipped_records"], {"firewall.agent_runtime_outcome (unexpected source)": 1},
        )

    def test_routing_reason_is_kept_only_with_skip(self):
        end = self._end([self._from(
            "routing.observation", {"outcome": "failure", "reason": "rate_limited"},
            "collector", "conclusion", "usage/aw_session.jsonl",
        )])
        self.assertEqual(end["routing_verdict"], {"outcome": "failure"})

    def test_safe_outputs_keep_only_clean_urls_and_are_bounded(self):
        outputs = [
            self._from("safe_output.execution", {
                "type": "add_comment", "status": "success",
                "url": "https://github.com/octo/repo/issues/1#issuecomment-9",
                "repo": "octo/repo", "number": 1,
            }, "safe_output", "safe_outputs", "safe-output-executions.jsonl"),
            self._from("safe_output.execution", {
                "type": "add_comment", "status": "failed",
                "url": "https://github.com/octo/repo/issues/1?token=x",
            }, "safe_output", "safe_outputs", "safe-output-executions.jsonl", 1),
        ] + [
            self._from("safe_output.execution", {"type": "noop", "status": "success"},
                       "safe_output", "safe_outputs", "safe-output-executions.jsonl", i)
            for i in range(2, 60)
        ]
        end = self._end(outputs)
        self.assertEqual(end["safe_outputs"][0], {
            "type": "add_comment", "status": "success",
            "url": "https://github.com/octo/repo/issues/1#issuecomment-9",
            "repository": "octo/repo", "number": 1,
        })
        self.assertEqual(end["safe_outputs"][1], {"type": "add_comment", "status": "failed"})
        self.assertEqual(len(end["safe_outputs"]), 50)
        self.assertEqual(end["safe_outputs_omitted"], 10)

    def test_grader_errors_and_severity_are_kept(self):
        result = self._from("grader.result", {"results": [
            {"id": "x", "status": "error", "value": None, "passed": None,
             "error": "grader x runtime error: boom", "severity": "high", "threshold": 0.5},
        ]}, "grader", "conclusion", "usage/graders/grader_results.json")
        grade = self._end([result])["graders"][0]
        self.assertEqual(grade["error"], "grader x runtime error: boom")
        self.assertEqual(grade["severity"], "high")
        self.assertEqual(grade["threshold"], 0.5)

    def test_a_grader_message_is_redacted_before_it_is_cut(self):
        message = "x" * 480 + " " + _TOKEN
        result = self._from("grader.result", {"results": [
            {"id": "x", "status": "unavailable", "message": message},
        ]}, "grader", "conclusion", "usage/graders/grader_results.json")
        grade = self._end([result])["graders"][0]
        self.assertNotIn("ghp_", grade["message"])
        self.assertLessEqual(len(grade["message"]), 500)

    def test_grades_are_bounded(self):
        result = self._from("grader.result", {"results": [
            {"id": f"g{i}", "status": "pass", "value": i} for i in range(205)
        ]}, "grader", "conclusion", "usage/graders/grader_results.json")
        end = self._end([result])
        self.assertEqual(len(end["graders"]), 200)
        self.assertEqual(end["graders_omitted"], 5)

    def test_a_manifest_or_detection_from_another_component_is_not_kept(self):
        end = self._end([
            self._from("grader.manifest", {"graders": [{"id": "a", "threshold": 1}]},
                       "agent", "conclusion", "x.json"),
            self._from("detection.result", {"conclusion": "success"},
                       "agent", "detection", "x.json"),
        ])
        self.assertNotIn("threat_detection", end)
        self.assertEqual(end["skipped_records"], {
            "detection.result (unexpected source)": 1,
            "grader.manifest (unexpected source)": 1,
        })

    def test_a_routing_reason_outside_the_specification_is_dropped(self):
        end = self._end([self._from(
            "routing.observation", {"outcome": "skip", "reason": "something else"},
            "collector", "conclusion", "usage/aw_session.jsonl",
        )])
        self.assertEqual(end["routing_verdict"], {"outcome": "skip"})

    def test_job_results_are_bounded(self):
        jobs = [self._from("workflow.job_result", {"jobId": f"j{i}", "result": "success"},
                           "workflow", "conclusion", "usage/aw_session.jsonl", i)
                for i in range(55)]
        end = self._end(jobs)
        self.assertEqual(len(end["job_results"]), 50)
        self.assertEqual(end["job_results_omitted"], 5)

    def test_safe_output_error_code_and_unsafe_urls(self):
        end = self._end([
            self._from("safe_output.execution", {
                "type": "create_issue", "status": "failed", "errorCode": "forbidden",
                "url": "https://github.com/octo/repo/issues/2\u202e",
            }, "safe_output", "safe_outputs", "safe-output-executions.jsonl"),
            self._from("safe_output.execution", {
                "type": "create_issue", "status": "success",
                "url": "https://github.com/" + "a" * 3000,
            }, "safe_output", "safe_outputs", "safe-output-executions.jsonl", 1),
        ])
        self.assertEqual(end["safe_outputs"], [
            {"type": "create_issue", "status": "failed", "error_code": "forbidden"},
            {"type": "create_issue", "status": "success"},
        ])

    def test_safe_output_requests_from_the_agent_are_not_outcomes(self):
        end = self._end([self._from(
            "safe_output.execution", {"type": "noop", "status": "success"},
            "safe_output", "agent", "safeoutputs.jsonl",
        )])
        self.assertNotIn("safe_outputs", end)


if __name__ == "__main__":
    unittest.main()
