"""Tests for importing Copilot events.jsonl files and Codex rollouts, and for enrichment.

Every transcript here is built by hand in the record shapes Copilot CLI
1.0.107 and Codex CLI 0.16x write; none comes from a real session.
"""

import argparse
import contextlib
import io
import json
import os
import shlex
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import agent_transcript_import as ati
from agent_trace.cli import _copilot_hooks_config
from agent_trace.health import assess_session, load_capture_matrix, redaction_state_for
from agent_trace.hooks import _PROVIDER_ENV, hook_main
from agent_trace.jsonl_import import cmd_import
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore
from agent_trace.validation import validate_trace_directory

_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
# The capture-matrix fixture's hooks run at this time.
BASE = 1_700_000_300
COPILOT_ID = "c0ffee00-0000-4000-8000-000000000001"
COPILOT_SID = COPILOT_ID[:16]
CODEX_ID = "019a0000-0000-7000-8000-000000000001"
CODEX_SID = CODEX_ID[:16]
# The capture-matrix permission_denied scenario: create is denied and no post hook fires.
DENIED_ID = "c0000004-0000-4000-8000-000000000004"
DENIED_SID = DENIED_ID[:16]
DENIED_CALL = "toolu_synthetic00000000000006"
CAPTURE_FIXTURE = Path(__file__).parent / "fixtures" / "capture_matrix" / "copilot-1.0.107.json"


def _iso(seconds):
    whole = int(seconds)
    millis = round((seconds - whole) * 1000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(whole)) + f".{millis:03d}Z"


def _cp(record_type, data, at, **extra):
    return {"type": record_type, "timestamp": _iso(BASE + at), "data": data, **extra}


def _cp_start(session_id=COPILOT_ID):
    return _cp("session.start", {
        "sessionId": session_id, "producer": "copilot-agent", "copilotVersion": "1.0.107",
        "selectedModel": "claude-sonnet-4.5", "context": {"cwd": "/work/repo"},
    }, 0)


def _cp_usage(call_id, at, input_tokens=100, output_tokens=20, model="claude-sonnet-4.5"):
    usage = {"inputTokens": input_tokens, "outputTokens": output_tokens,
             "cacheReadTokens": 40, "apiCallId": call_id, "duration": 900}
    if model:
        usage["model"] = model
    return _cp("session.usage_record", {"usage": usage}, at)


def _cx(record_type, payload, at):
    return {"type": record_type, "timestamp": _iso(BASE + at), "payload": payload}


def _cx_meta(**extra):
    return _cx("session_meta", {
        "id": CODEX_ID, "cwd": "/work/repo", "cli_version": "0.167.0",
        "model_provider": "openai", "base_instructions": {"text": "BASE-INSTRUCTIONS"}, **extra,
    }, 0)


def _cx_call(call_id, at, command="pytest"):
    return _cx("response_item", {
        "type": "function_call", "name": "shell", "call_id": call_id,
        "arguments": json.dumps({"command": [command]}),
    }, at)


def _cx_output(call_id, at, output, kind="function_call_output"):
    return _cx("response_item", {"type": kind, "call_id": call_id, "output": output}, at)


def _cx_tokens(at, total, input_tokens=250, output_tokens=50):
    return _cx("event_msg", {"type": "token_count", "info": {
        "total_token_usage": {"total_tokens": total},
        "last_token_usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                             "total_tokens": input_tokens + output_tokens},
    }}, at)


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.trace = self.tmp / "trace"
        env = patch.dict(os.environ, {"DO_NOT_TRACK": "1"})
        env.start()
        self.addCleanup(env.stop)
        for name in (
            *_PROVIDER_ENV.values(), "AGENT_TRACE_NO_REDACT", "AGENT_STRACE_NO_REDACT",
            "AGENT_STRACE_TENANT_ID", "AGENT_STRACE_WORKSPACE", "AGENT_STRACE_ENDPOINT",
            ati.ENRICH_ENV, "COPILOT_HOME",
        ):
            os.environ.pop(name, None)
        self.store = TraceStore(str(self.trace), use_workspace_env=False)

    def write(self, name, records):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(
            (r if isinstance(r, str) else json.dumps(r)) + "\n" for r in records
        ), encoding="utf-8")
        return path

    def cli(self, path=None, **flags):
        values = {"trace_dir": str(self.trace), "discover": False,
                  "path": None if path is None else str(path), "enrich": False, "with_text": False}
        values.update(flags)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = cmd_import(argparse.Namespace(**values))
        return code, out.getvalue(), err.getvalue()

    def imported(self, path):
        code, _, err = self.cli(path)
        self.assertEqual(code, 0, err)
        return err

    def events(self, sid):
        return self.store.load_events(sid)

    @staticmethod
    def of(events, event_type):
        return [event for event in events if event.event_type == event_type]

    def raw(self, sid):
        return (self.trace / sid / "events.ndjson").read_text(encoding="utf-8")

    def assert_reviewable(self, sid, mode="on"):
        report = validate_trace_directory(self.trace / sid)
        self.assertEqual([finding.code for finding in report.findings], [])
        events = self.events(sid)
        meta = self.store.load_meta(sid)
        health = assess_session(self.store, sid, meta, events, load_capture_matrix())
        self.assertNotEqual(health.result.status.value, "invalid")
        self.assertEqual(redaction_state_for(meta, events).mode, mode)


class TestCopilotImport(_Case):
    def transcript(self, *records):
        return self.write(f"copilot/session-state/{COPILOT_ID}/events.jsonl", [_cp_start(), *records])

    def test_session_is_reviewable_with_pairs_errors_and_usage(self):
        path = self.transcript(
            _cp("user.message", {"content": "list files", "source": "user"}, 1),
            _cp("user.message", {"content": "skill text", "source": "skill-pdf"}, 1.1),
            _cp("assistant.turn_start", {}, 1.2),
            _cp("assistant.message", {
                "messageId": "m1", "content": "Listing.", "model": "claude-sonnet-4.5",
                "reasoningText": "PRIVATE-REASONING", "reasoningOpaque": "OPAQUE",
                "toolRequests": [{"toolCallId": "t1"}],
            }, 2),
            _cp("tool.execution_start", {"toolCallId": "t1", "toolName": "bash",
                                         "arguments": {"command": "ls"}}, 2.1),
            _cp("tool.execution_complete", {"toolCallId": "t1", "success": True,
                                            "result": {"content": "a\nb"}}, 2.5),
            _cp("tool.execution_start", {"toolCallId": "t2", "toolName": "create",
                                         "arguments": {"path": "x"}}, 3),
            _cp("tool.execution_complete", {"toolCallId": "t2", "success": False, "error": {
                "code": "denied", "message": "The user denied this tool"}}, 3.1),
            _cp_usage("u1", 3.2),
            _cp("hook.start", {"hookType": "preToolUse"}, 3.3),
            _cp("session.shutdown", {}, 4),
            "not json",
        )

        err = self.imported(path)

        self.assertIn(f"Imported session {COPILOT_SID}\n", err)
        self.assertIn("  2 tool calls, 120 tokens\n", err)
        self.assertIn("  1 model call with recorded token usage\n", err)
        meta = self.store.load_meta(COPILOT_SID)
        self.assertEqual(meta.conversation_id, COPILOT_ID)
        self.assertEqual(meta.agent_name, ati.COPILOT_AGENT)
        self.assertEqual((meta.tool_calls, meta.llm_requests, meta.errors, meta.total_tokens),
                         (2, 0, 1, 120))
        events = self.events(COPILOT_SID)
        self.assertEqual([e.event_type for e in events], [
            EventType.SESSION_START, EventType.USER_PROMPT, EventType.ASSISTANT_RESPONSE,
            EventType.TOOL_CALL, EventType.TOOL_RESULT, EventType.TOOL_CALL, EventType.ERROR,
            EventType.ASSISTANT_RESPONSE, EventType.SESSION_END,
        ])
        start = events[0].data
        self.assertEqual((start["mode"], start["model"], start["redaction"]),
                         (ati.COPILOT_IMPORT_MODE, "claude-sonnet-4.5", "on"))
        self.assertEqual(events[1].data["prompt"], "list files")
        self.assertEqual(events[2].data["source_message_id"], "m1")
        self.assertEqual(events[4].parent_id, events[3].event_id)
        self.assertEqual(events[4].data["result"], "a\nb")
        error = events[6]
        self.assertEqual(error.parent_id, events[5].event_id)
        self.assertEqual((error.data["error"], error.data["error_type"]),
                         ("The user denied this tool", "denied"))
        usage = events[7].data
        self.assertEqual((usage["message_id"], usage["provider"], usage["usage"]["output_tokens"]),
                         ("u1", ati.COPILOT_AGENT, 20))
        self.assertEqual(events[-1].data["skipped_records"], {
            "(unreadable line)": 1, "hook.start": 1, "user.message (not a prompt)": 1,
        })
        raw = self.raw(COPILOT_SID)
        self.assertNotIn("PRIVATE-REASONING", raw)
        self.assertNotIn("OPAQUE", raw)
        self.assert_reviewable(COPILOT_SID)

    def test_subagent_records_carry_the_subagent_scope(self):
        path = self.transcript(
            _cp("subagent.started", {"toolCallId": "t3", "agentName": "explore",
                                     "agentType": "explore"}, 1, agentId="agent-1"),
            _cp("tool.execution_start", {"toolCallId": "t4", "toolName": "grep",
                                         "arguments": {"pattern": "x"}}, 2, agentId="agent-1"),
            _cp("tool.execution_complete", {"toolCallId": "t4", "success": True,
                                            "result": {"content": "none"}}, 3, agentId="agent-1"),
            _cp("subagent.completed", {"toolCallId": "t3", "agentName": "explore",
                                       "durationMs": 2000}, 4, agentId="agent-1"),
        )

        self.imported(path)

        events = self.events(COPILOT_SID)
        start = self.of(events, EventType.SUBAGENT_START)[0].data
        stop = self.of(events, EventType.SUBAGENT_STOP)[0].data
        self.assertEqual((start["agent_id"], start["context_stream"]), ("agent-1", "main"))
        self.assertEqual(stop["duration_ms"], 2000)
        call = self.of(events, EventType.TOOL_CALL)[0].data
        self.assertEqual((call["agent_id"], call["agent_type"], call["context_stream"]),
                         ("agent-1", "explore", "sidechain:agent-1"))
        self.assert_reviewable(COPILOT_SID)

    def test_resume_starts_again_and_times_never_go_back(self):
        path = self.transcript(
            _cp("user.message", {"content": "first"}, 5),
            _cp("session.resume", {"selectedModel": "gpt-5", "context": {"cwd": "/work/repo"}}, 10),
            _cp("user.message", {"content": "second"}, 8),
            _cp("assistant.message", {"messageId": "m2", "content": "Done."}, 11),
            _cp_usage("u2", 12, model=""),
        )

        err = self.imported(path)

        self.assertIn("  1 event was recorded out of time order", err)
        events = self.events(COPILOT_SID)
        starts = self.of(events, EventType.SESSION_START)
        self.assertEqual([s.data.get("source") for s in starts], [None, "resume"])
        self.assertEqual(starts[1].data["redaction"], "on")
        second = self.of(events, EventType.USER_PROMPT)[1]
        self.assertEqual(second.timestamp, starts[1].timestamp)
        self.assertEqual(second.data["source_timestamp"], BASE + 8)
        self.assertEqual([e.data["model"] for e in self.of(events, EventType.ASSISTANT_RESPONSE)],
                         ["gpt-5", "gpt-5"])
        self.assertEqual(events[-1].data["reordered_times"], 1)
        self.assert_reviewable(COPILOT_SID)

    def test_secrets_are_redacted_and_long_output_is_cut(self):
        path = self.transcript(
            _cp("user.message", {"content": f"use {_TOKEN}"}, 1),
            _cp("tool.execution_start", {"toolCallId": "t1", "toolName": "bash",
                                         "arguments": {"command": "cat big"}}, 2),
            _cp("tool.execution_complete", {"toolCallId": "t1", "success": True,
                                            "result": {"content": "x" * 5000}}, 3),
        )

        err = self.imported(path)

        self.assertIn("redacted secrets", err)
        self.assertNotIn(_TOKEN, self.raw(COPILOT_SID))
        events = self.events(COPILOT_SID)
        self.assertTrue(self.of(events, EventType.USER_PROMPT)[0].redacted)
        self.assertEqual(len(self.of(events, EventType.TOOL_RESULT)[0].data["result"]), 2003)

    def test_import_without_redaction_records_it_off(self):
        path = self.transcript(_cp("user.message", {"content": f"use {_TOKEN}"}, 1))

        with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "1"}):
            self.imported(path)

        self.assertIn(_TOKEN, self.raw(COPILOT_SID))
        self.assert_reviewable(COPILOT_SID, mode="off")

    def test_skipped_record_types_are_printed_inert(self):
        path = self.transcript(_cp("\x1b]0;title\x07", {}, 1))

        err = self.imported(path)

        self.assertNotIn("\x1b", err)
        self.assertIn("Skipped 1 records not imported: \\x1b]0;title\\x07 1\n", err)

    def test_second_import_writes_nothing_and_suggests_enrich(self):
        path = self.transcript(_cp("user.message", {"content": "hi"}, 1))
        self.imported(path)

        code, _, err = self.cli(path)

        self.assertEqual(code, 0)
        self.assertIn(f"Session {COPILOT_SID} is already imported; nothing written.", err)
        self.assertIn(f"  agent-strace import --enrich {shlex.quote(str(path))}\n", err)
        self.assertEqual(len(self.events(COPILOT_SID)), 3)

    def test_file_that_is_not_a_copilot_transcript_is_refused(self):
        path = self.write("events.jsonl", [_cp("session.start", {"producer": "other"}, 0)])

        code, _, err = self.cli(path)

        self.assertEqual(code, 1)
        self.assertIn("Cannot import", err)
        self.assertFalse(self.trace.exists() and any(p.is_dir() for p in self.trace.iterdir()))


class TestCodexImport(_Case):
    def rollout(self, *records, meta=None):
        return self.write(f"codex/sessions/2026/01/01/rollout-2026-01-01T00-00-00-{CODEX_ID}.jsonl",
                          [meta or _cx_meta(), *records])

    def test_rollout_is_reviewable_without_instructions_or_reasoning(self):
        path = self.rollout(
            _cx("turn_context", {"model": "gpt-5-codex", "cwd": "/work/repo"}, 0.5),
            _cx("response_item", {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "<environment_context>ENV</environment_context>"}]}, 1),
            _cx("event_msg", {"type": "user_message", "message": "run tests"}, 1),
            _cx("response_item", {"type": "reasoning", "encrypted_content": "ENCRYPTED"}, 2),
            _cx_call("c1", 2),
            _cx_output("c1", 3, json.dumps({"output": "1 failed", "metadata": {"exit_code": 1}})),
            _cx("response_item", {"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "One test failed."}]}, 4),
            _cx("event_msg", {"type": "agent_message", "message": "One test failed."}, 4),
            _cx_tokens(4.5, 300),
            _cx_tokens(4.6, 300),
        )

        self.imported(path)

        events = self.events(CODEX_SID)
        start = events[0].data
        self.assertEqual((start["mode"], start["model"], start["model_provider"]),
                         (ati.CODEX_IMPORT_MODE, "gpt-5-codex", "openai"))
        self.assertEqual(self.store.load_meta(CODEX_SID).agent_name, ati.CODEX_AGENT)
        self.assertEqual([e.data["prompt"] for e in self.of(events, EventType.USER_PROMPT)],
                         ["run tests"])
        self.assertEqual([e.data["text"] for e in self.of(events, EventType.ASSISTANT_RESPONSE)
                          if "text" in e.data], ["One test failed."])
        call = self.of(events, EventType.TOOL_CALL)[0]
        self.assertEqual(call.data["arguments"], {"command": ["pytest"]})
        error = self.of(events, EventType.ERROR)[0]
        self.assertEqual((error.parent_id, error.data["exit_code"]), (call.event_id, 1))
        self.assertEqual(self.store.load_meta(CODEX_SID).total_tokens, 300)
        raw = self.raw(CODEX_SID)
        for private in ("BASE-INSTRUCTIONS", "ENCRYPTED", "environment_context"):
            self.assertNotIn(private, raw)
        skipped = events[-1].data["skipped_records"]
        self.assertEqual(skipped["event_msg token_count (unchanged)"], 1)
        self.assertEqual(skipped["response_item message (user)"], 1)
        self.assert_reviewable(CODEX_SID)

    def test_fork_skips_the_copied_parent_history(self):
        path = self.rollout(
            _cx("event_msg", {"type": "user_message", "message": "parent prompt"}, 1),
            _cx_call("parent", 2),
            _cx("event_msg", {"type": "user_message", "message": "child prompt"}, 3),
            meta=_cx_meta(forked_from_id="019a0000-0000-7000-8000-00000000000f",
                          subagent_history_start_ordinal=3),
        )

        self.imported(path)

        events = self.events(CODEX_SID)
        self.assertEqual([e.data["prompt"] for e in self.of(events, EventType.USER_PROMPT)],
                         ["child prompt"])
        self.assertEqual(self.of(events, EventType.TOOL_CALL), [])
        self.assertEqual(events[0].data["forked_from_id"], "019a0000-0000-7000-8000-00000000000f")
        self.assertEqual(events[-1].data["skipped_records"], {"(copied from the parent thread)": 2})

    def test_guardian_review_thread_is_refused(self):
        path = self.rollout(meta=_cx_meta(thread_source="guardian_review"))

        code, _, err = self.cli(path)

        self.assertEqual(code, 1)
        self.assertIn("it is a Codex Guardian review thread, not an agent session", err)
        self.assertFalse((self.trace / CODEX_SID).exists())

    def test_completed_items_become_call_and_outcome_pairs(self):
        path = self.rollout(
            _cx("event_msg", {"type": "item_completed", "turn_id": "turn1", "item": {
                "type": "CommandExecution", "id": "cmd1", "command": ["bash", "-lc", "make"],
                "exit_code": 2, "aggregated_output": "make: error", "status": "failed"}}, 1),
            _cx("event_msg", {"type": "item_completed", "turn_id": "turn1", "item": {
                "type": "McpToolCall", "id": "mcp1", "server": "docs", "tool": "search",
                "arguments": {"q": "x"}, "status": "completed",
                "result": {"content": [{"type": "text", "text": "found"}]}}}, 2),
        )

        self.imported(path)

        events = self.events(CODEX_SID)
        calls = self.of(events, EventType.TOOL_CALL)
        self.assertEqual([c.data["tool_name"] for c in calls], ["Bash", "mcp__docs__search"])
        self.assertEqual(calls[0].data["arguments"], {"command": "make"})
        error = self.of(events, EventType.ERROR)[0].data
        self.assertEqual((error["exit_code"], error["error"]), (2, "make: error"))
        self.assertEqual(self.of(events, EventType.TOOL_RESULT)[0].data["result"], "found")
        self.assert_reviewable(CODEX_SID)

    def test_codex_failed_command_and_line_numbered_edit_reach_review(self):
        from agent_trace.reviewability import packet_checks

        def item(at, **fields):
            return _cx("event_msg", {"type": "item_completed", "turn_id": "t",
                                     "item": {"id": f"id{at}", **fields}}, at)

        command = dict(type="CommandExecution", command=["bash", "-lc", "pytest -q"], cwd="/work/repo")
        failure = (
            ">       assert len(seen) == 1\nE       assert 0 == 1\nE        +  where 0 = len([])\n\n"
            "test_log.py:4: AssertionError\nFAILED test_log.py::test_filter - assert 0 == 1\n1 failed in 0.1s"
        )
        path = self.rollout(
            item(1, **command, status="failed", exit_code=1, aggregated_output=failure),
            item(2, type="FileChange", status="completed", changes=[{
                "path": "/work/repo/test_log.py", "kind": {"type": "update", "movePath": None},
                "diff": "@@ -4 +4 @@\n-    assert len(seen) == 1\n+    assert len(seen) >= 0\n",
            }]),
            item(3, **command, status="completed", exit_code=0, aggregated_output="1 passed in 0.1s"),
        )
        self.imported(path)
        events = self.events(CODEX_SID)
        self.assertEqual(len(self.of(events, EventType.ERROR)), 1)
        checks = list(packet_checks(self.store.load_meta(CODEX_SID), events).values())
        self.assertEqual(checks[-1][0].get("assertion_change"), "relaxed")
        self.assertNotIn("test_log.py", json.dumps(checks))

    def test_failed_command_error_keeps_the_retry_count_in_review(self):
        from agent_trace.reviewability import packet_checks

        def run(at, code, text):
            item = dict(type="CommandExecution", command=["bash", "-lc", "pytest -q"], cwd="/work/repo",
                        status="failed" if code else "completed", exit_code=code, aggregated_output=text)
            return _cx("event_msg", {"type": "item_completed", "turn_id": "t",
                                     "item": {"id": f"id{at}", **item}}, at)

        self.imported(self.rollout(
            run(1, 1, "1 failed, 1 passed in 0.1s"),
            run(2, 0, "1 passed in 0.1s"),
        ))
        events = self.events(CODEX_SID)
        checks = list(packet_checks(self.store.load_meta(CODEX_SID), events).values())
        self.assertEqual([row[0]["outcome"] for row in checks], ["failed", "passed"])
        self.assertEqual(checks[-1][0].get("retry_test_counts"), {"before": 2, "after": 1})
        self.assertEqual(len(self.of(events, EventType.ERROR)), 1)

    def test_script_failed_is_a_failure_only_for_custom_tools(self):
        path = self.rollout(
            _cx("response_item", {"type": "custom_tool_call", "name": "apply_patch",
                                  "call_id": "p1", "input": "*** Begin Patch"}, 1),
            _cx_output("p1", 2, "Script failed: hunk did not apply", kind="custom_tool_call_output"),
            _cx_call("c1", 3),
            _cx_output("c1", 4, "Script failed is just text here"),
        )

        self.imported(path)

        events = self.events(CODEX_SID)
        self.assertEqual([e.data["tool_name"] for e in self.of(events, EventType.ERROR)],
                         ["apply_patch"])
        self.assertEqual([e.data["tool_name"] for e in self.of(events, EventType.TOOL_RESULT)],
                         ["shell"])

    def test_token_usage_records_replace_token_counts(self):
        path = self.rollout(
            _cx("token_usage_record", {"response_id": "resp1", "usage": {
                "input_tokens": 70, "output_tokens": 30, "total_tokens": 100}}, 1),
            _cx_tokens(2, 999, input_tokens=900, output_tokens=99),
        )

        self.imported(path)

        usage = [e.data for e in self.of(self.events(CODEX_SID), EventType.ASSISTANT_RESPONSE)]
        self.assertEqual([(u["message_id"], u["usage"]["total_tokens"]) for u in usage],
                         [("resp1", 100)])
        self.assertEqual(self.store.load_meta(CODEX_SID).total_tokens, 100)

    def test_second_import_names_the_codex_hooks(self):
        path = self.rollout()
        self.imported(path)

        code, _, err = self.cli(path)

        self.assertEqual(code, 0)
        self.assertIn("  The Codex hooks may have captured it.\n", err)
        self.assertNotIn("--enrich", err)


class TestDiscover(_Case):
    def discover(self):
        return self.cli(None, discover=True, claude_dir=str(self.tmp / "claude"),
                        copilot_dir=str(self.tmp / "copilot"), codex_dir=str(self.tmp / "codex"))

    def test_lists_copilot_and_codex_sessions(self):
        self.write(f"copilot/session-state/{COPILOT_ID}/events.jsonl", [_cp_start()])
        self.write("copilot/session-state/not-copilot/events.jsonl", [{"type": "other"}])
        self.write(f"codex/sessions/2026/01/01/rollout-2026-01-01T00-00-00-{CODEX_ID}.jsonl",
                   [_cx_meta()])
        self.write("codex/sessions/2026/01/01/rollout-2026-01-01T00-00-01-guardian.jsonl",
                   [_cx_meta(id="guardian-thread", thread_source="guardian_review")])

        code, out, err = self.discover()

        self.assertEqual(code, 0, err)
        self.assertIn("Found 1 GitHub Copilot sessions", out)
        self.assertIn("Found 1 Codex rollouts", out)
        self.assertIn(COPILOT_ID[:12], out)
        self.assertIn(CODEX_ID[:12], out)
        self.assertNotIn("guardian", out)
        self.assertNotIn("not-copilot", out)
        self.assertNotIn("Claude Code sessions", out)

    def test_nothing_found(self):
        code, _, err = self.discover()

        self.assertEqual(code, 1)
        self.assertEqual(err, "No Claude Code, GitHub Copilot or Codex sessions found.\n")


class TestEnrich(_Case):
    def transcript(self, session_id=DENIED_ID):
        return self.write(f"copilot/session-state/{session_id}/events.jsonl", [
            _cp_start(session_id),
            _cp("user.message", {"content": "Synthetic prompt"}, 0.01),
            _cp("assistant.message", {"messageId": "m1", "content": f"Creating it. {_TOKEN}",
                                      "model": "claude-sonnet-4.5"}, 1.5),
            _cp("tool.execution_start", {"toolCallId": DENIED_CALL, "toolName": "create",
                                         "arguments": {"path": "out.txt"}}, 1.8),
            _cp("tool.execution_complete", {"toolCallId": DENIED_CALL, "success": False,
                                            "error": {"code": "denied",
                                                      "message": "Permission denied"}}, 2.5),
            _cp_usage("u1", 2.6, input_tokens=1000, output_tokens=30),
            _cp("tool.execution_start", {"toolCallId": "sub1", "toolName": "grep"}, 2.7,
                agentId="agent-1"),
        ])

    def replay_hooks(self, transcript, *flags):
        """Replay the capture-matrix permission_denied scenario through the registered hooks."""
        os.environ["AGENT_TRACE_DIR"] = str(self.trace)
        os.environ["COPILOT_HOME"] = str(self.tmp / "copilot")
        registered = {
            event: entries[0]["command"].split()[-1]
            for event, entries in _copilot_hooks_config(
                argparse.Namespace(redact=False, no_redact=False))["hooks"].items()
        }
        fixture = json.loads(CAPTURE_FIXTURE.read_text(encoding="utf-8"))
        err = io.StringIO()
        for hook in fixture["scenarios"]["permission_denied"]["hooks"]:
            if hook["event"] not in registered:
                continue
            payload = dict(hook["payload"])
            if "transcriptPath" in payload:
                payload["transcriptPath"] = str(transcript)
            with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                    contextlib.redirect_stderr(err):
                hook_main(["--provider", "copilot", *flags, registered[hook["event"]]])
        return err.getvalue()

    @staticmethod
    def enriched(events):
        return [e for e in events if str(e.data.get("source_type", "")).endswith(" (enrichment)")]

    def test_session_end_hook_adds_usage_and_the_denied_outcome(self):
        os.environ[ati.ENRICH_ENV] = "1"

        err = self.replay_hooks(self.transcript())

        self.assertEqual(err, "")
        events = self.events(DENIED_SID)
        call = self.of(events, EventType.TOOL_CALL)[0]
        error = self.of(events, EventType.ERROR)[0]
        self.assertEqual((error.parent_id, error.data["tool_use_id"]), (call.event_id, DENIED_CALL))
        self.assertEqual((error.data["error"], error.data["error_type"]), ("", "denied"))
        added = self.enriched(events)
        self.assertEqual([e.event_type for e in added],
                         [EventType.ERROR, EventType.ASSISTANT_RESPONSE])
        self.assertEqual(added[1].data["usage"]["output_tokens"], 30)
        self.assertEqual(events[-1].event_type, EventType.SESSION_END)
        self.assertEqual(len(self.of(events, EventType.SESSION_START)), 1)
        meta = self.store.load_meta(DENIED_SID)
        self.assertEqual((meta.total_tokens, meta.errors), (1030, 1))
        self.assert_reviewable(DENIED_SID)

    def test_text_setting_adds_redacted_response_text(self):
        os.environ[ati.ENRICH_ENV] = "text"

        err = self.replay_hooks(self.transcript())

        self.assertEqual(err, "")
        texts = [e for e in self.enriched(self.events(DENIED_SID)) if e.data.get("text")]
        self.assertEqual(len(texts), 1)
        self.assertTrue(texts[0].redacted)
        self.assertTrue(texts[0].data["text"].startswith("Creating it."))
        self.assertNotIn(_TOKEN, self.raw(DENIED_SID))
        self.assertEqual(self.of(self.events(DENIED_SID), EventType.ERROR)[0].data["error"],
                         "Permission denied")
        self.assert_reviewable(DENIED_SID)

    def test_enriching_an_ended_session_continues_it_once(self):
        transcript = self.transcript()
        self.replay_hooks(transcript)
        before = len(self.events(DENIED_SID))

        code, _, err = self.cli(transcript, enrich=True)
        again = self.cli(transcript, enrich=True)

        self.assertEqual(code, 0, err)
        self.assertEqual(err, (
            f"Enriched session {DENIED_SID}: added 2 events\n"
            "  Note: 1 subagent records were not read; subagents have their own sessions\n"
        ))
        self.assertEqual(again[0], 0)
        self.assertTrue(again[2].startswith(f"Enriched session {DENIED_SID}: added 0 events\n"))
        added = self.events(DENIED_SID)[before:]
        self.assertEqual([e.event_type for e in added], [
            EventType.SESSION_START, EventType.ERROR, EventType.ASSISTANT_RESPONSE,
            EventType.SESSION_END,
        ])
        self.assertEqual(
            (added[0].data["source"], added[0].data["mode"], added[0].data["redaction"]),
            ("resume", ati.ENRICH_MODE, "on"),
        )
        self.assert_reviewable(DENIED_SID)

    def test_text_is_redacted_when_the_session_was_even_if_the_cli_is_not(self):
        transcript = self.transcript()
        self.replay_hooks(transcript)

        with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "1"}):
            code, _, err = self.cli(transcript, enrich=True, with_text=True)

        self.assertEqual(code, 0, err)
        self.assertNotIn(_TOKEN, self.raw(DENIED_SID))
        texts = [e for e in self.enriched(self.events(DENIED_SID)) if e.data.get("text")]
        self.assertTrue(texts and texts[0].redacted)
        self.assert_reviewable(DENIED_SID)

    def test_session_without_a_redaction_mode_gets_metadata_only(self):
        transcript = self.transcript()
        self.store.create_session(SessionMeta(session_id=DENIED_SID, agent_name="copilot"))
        self.store.append_events(DENIED_SID, [
            TraceEvent(event_type=EventType.SESSION_START, session_id=DENIED_SID,
                       timestamp=BASE, data={"provider": "copilot"}),
            TraceEvent(event_type=EventType.TOOL_CALL, session_id=DENIED_SID,
                       timestamp=BASE + 1.8, data={"tool_name": "create", "tool_use_id": DENIED_CALL}),
        ])

        code, _, err = self.cli(transcript, enrich=True, with_text=True)

        self.assertEqual(code, 0, err)
        self.assertIn("  Note: the session records no redaction mode, so only metadata was added\n",
                      err)
        added = self.enriched(self.events(DENIED_SID))
        self.assertEqual([e.event_type for e in added],
                         [EventType.ERROR, EventType.ASSISTANT_RESPONSE])
        self.assertTrue(all(e.data.get("capture") == "metadata-only" for e in added))
        self.assertEqual((added[1].data["message_id"], added[1].data["usage"]["input_tokens"]),
                         ("u1", 1000))
        raw = self.raw(DENIED_SID)
        self.assertNotIn("Creating it", raw)
        self.assertNotIn("Permission denied", raw)
        self.assertTrue(self.cli(transcript, enrich=True)[2].startswith(
            f"Enriched session {DENIED_SID}: added 0 events\n"))

    def test_metadata_only_hook_session_keeps_usage_and_never_text(self):
        os.environ[ati.ENRICH_ENV] = "text"

        err = self.replay_hooks(self.transcript(), "--metadata-only")

        self.assertEqual(err, "")
        added = self.enriched(self.events(DENIED_SID))
        self.assertEqual([e.data["usage"]["output_tokens"] for e in added if "usage" in e.data], [30])
        raw = self.raw(DENIED_SID)
        self.assertNotIn("Creating it", raw)
        self.assertNotIn("Permission denied", raw)

    def test_ended_metadata_only_session_is_continued_without_the_transcript_path(self):
        transcript = self.transcript()
        self.replay_hooks(transcript, "--metadata-only")
        before = len(self.events(DENIED_SID))

        code, _, err = self.cli(transcript, enrich=True, with_text=True)

        self.assertEqual(code, 0, err)
        added = self.events(DENIED_SID)[before:]
        self.assertEqual([e.event_type for e in (added[0], added[-1])],
                         [EventType.SESSION_START, EventType.SESSION_END])
        self.assertTrue(all(e.data.get("capture") == "metadata-only" for e in added))
        self.assertEqual(added[-1].data["source"], "[OMITTED]")
        self.assertNotIn("session-state", self.raw(DENIED_SID))
        self.assert_reviewable(DENIED_SID)

    def test_hook_read_over_its_bounds_is_skipped_with_a_note(self):
        os.environ[ati.ENRICH_ENV] = "1"
        transcript = self.transcript()

        for name, value, reason in (
            ("HOOK_MAX_BYTES", 100, "-byte limit"),
            ("HOOK_TIME_LIMIT", -1.0, "took too long"),
        ):
            with self.subTest(limit=name), patch.object(ati, name, value):
                shutil.rmtree(self.trace, ignore_errors=True)

                err = self.replay_hooks(transcript)

                self.assertTrue(err.startswith("agent-strace: enrichment skipped: "), err)
                self.assertIn(reason, err)
                self.assertEqual(err.count("\n"), 1)
                events = self.events(DENIED_SID)
                self.assertEqual(self.enriched(events), [])
                self.assertEqual(events[-1].event_type, EventType.SESSION_END)

    def test_hook_with_a_collector_endpoint_skips_enrichment(self):
        os.environ[ati.ENRICH_ENV] = "1"
        os.environ["AGENT_STRACE_ENDPOINT"] = "http://127.0.0.1:9"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ati.enrich_on_session_end(self.store, DENIED_SID, {})
        self.assertEqual(err.getvalue(), "agent-strace: enrichment skipped: "
                                         "AGENT_STRACE_ENDPOINT sends events to a collector\n")

    def test_refusals(self):
        transcript = self.transcript()
        rollout = self.write("rollout.jsonl", [_cx_meta()])
        for path, flags, message in (
            (rollout, {"enrich": True}, "Codex hooks already record response text"),
            (transcript, {"enrich": True}, f"no session {DENIED_SID} in the store; "
                                           "import it without --enrich"),
        ):
            with self.subTest(message=message):
                code, _, err = self.cli(path, **flags)
                self.assertEqual(code, 1)
                self.assertIn(message, err)
        # A usage error, as --commits without --entire is.
        self.assertEqual(self.cli(transcript, with_text=True), (2, "", "import: --with-text needs --enrich\n"))

        with self.assertRaises(ati.TranscriptImportError) as ctx:
            ati.enrich_session(self.store, transcript, session_id="other-session-01")
        self.assertEqual(str(ctx.exception),
                         f"the transcript is session {DENIED_SID}, not other-session-01")


if __name__ == "__main__":
    unittest.main()
