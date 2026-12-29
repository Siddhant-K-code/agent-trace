"""Tests for importing Amp thread exports.

``fixtures/amp_export/thread.json`` is a real export, trimmed and redacted. The
other threads are built by hand in the same shape, for cases it does not have.
"""

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.agent_transcript_import import TranscriptImportError
from agent_trace.event_data import edited_paths, is_edit
from agent_trace.health import assess_session, format_health_text, load_capture_matrix
from agent_trace.jsonl_import import NotClaudeTranscript, cmd_import, import_jsonl
from agent_trace.models import EventType, TraceEvent
from agent_trace.pr_comment import _test_runs, session_file_activity
from agent_trace.reviewability import LinkedSession, Threshold, build_report
from agent_trace.session_outcome import tool_result_status
from agent_trace.store import TraceStore
from agent_trace.team_report import _modified_files
from agent_trace.validation import validate_trace_directory

FIXTURE = Path(__file__).parent / "fixtures" / "amp_export" / "thread.json"
THREAD = "T-01a2ffff-0000-7000-8000-000000000001"
_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def _done(result):
    return {"status": "done", "result": result}


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = TraceStore(self.root / "traces")
        self.messages = []

    def say(self, role, *content, **extra):
        when = f"2026-12-20T10:00:{len(self.messages):02d}.000Z"
        self.messages.append({"role": role, "createdAt": when, "content": list(content), **extra})

    def call(self, name, arguments, run, **extra):
        call_id = f"TU-{len(self.messages)}"
        self.say("assistant", {"type": "tool_use", "id": call_id, "name": name, "input": arguments, **extra})
        self.say("user", {"type": "tool_result", "toolUseID": call_id, "run": run})

    def write(self, indent=2, thread=THREAD, cwd="file:///home/user/repo", encoding="utf-8",
              model="anthropic/claude-x"):
        path = self.root / "thread.json"
        path.write_text(json.dumps({
            "v": 1, "id": thread, "created": 1797760800000, "messages": self.messages,
            "meta": {"threadModel": {"model": model}},
            "env": {"initial": {"workingDirectory": cwd, "platform": {"clientVersion": "0.0.1"}}},
        }, indent=indent), encoding=encoding)
        return path

    def events(self, indent=2, **fields):
        self.assertEqual(import_jsonl(self.write(indent, **fields), self.store), THREAD)
        return self.store.load_events(THREAD)

    def review(self):
        report = build_report(self.store, [LinkedSession(THREAD, "explicit")], Threshold())
        return {finding.name: finding for finding in report.findings}

    def outcomes(self):
        kinds = (EventType.TOOL_RESULT, EventType.ERROR)
        return [event for event in self.events() if event.event_type in kinds]


class TestImport(_Case):
    def test_a_real_export(self):
        session = import_jsonl(FIXTURE, self.store)
        events = self.store.load_events(session)
        calls = {e.event_id: e.data for e in events if e.event_type == EventType.TOOL_CALL}
        (edit,) = [e for e in events if e.event_type == EventType.TOOL_RESULT and e.data["tool_name"] == "edit_file"]
        self.assertTrue(edit.data["result"].startswith("```diff"), edit.data["result"][:20])
        messages = json.loads(FIXTURE.read_text(encoding="utf-8"))["messages"]
        self.assertEqual([(c["tool_name"], c["arguments"]) for c in calls.values()],
                         [(p["name"], p["input"]) for m in messages for p in m["content"] if p["type"] == "tool_use"])
        outcomes = [(calls[e.parent_id]["tool_name"], e.data.get("exit_code"), e.event_type == EventType.ERROR)
                    for e in events if e.event_type in (EventType.TOOL_RESULT, EventType.ERROR)]
        self.assertEqual(outcomes, [
            ("shell_command", 1, True),  # the test fails
            ("edit_file", None, False),
            ("shell_command", 0, False),  # and passes after the edit
            ("shell_command", 0, False),  # git commit
            ("create_file", None, False),
            ("shell_command", 3, True),
            ("web_search", None, False),
            ("Task", None, False),
            ("mac_sidecar", None, False),
            ("mac_shell", 4, True),
            ("mac_sidecar", None, False),
        ])
        # Two model calls of the Task subagent, in a context of their own.
        self.assertEqual([(e.data["message_id"], e.data["usage"]["output_tokens"]) for e in events
                          if "usage" in e.data and e.data.get("is_sidechain")],
                         [("M-035Mk92LLHKaGRk6icrym2", 174), ("M-035Mk98dGL87B0rixmp35H", 74)])
        main = sum(m["usage"]["totalInputTokens"] + m["usage"]["outputTokens"] for m in messages if m.get("usage"))
        self.assertEqual(self.store.load_meta(session).total_tokens, main + 51_864)
        self.assertEqual(validate_trace_directory(self.store.base_dir / session).findings, ())

    def test_a_thread_becomes_a_valid_session(self):
        self.say("user", {"type": "text", "text": "Fix it."})
        self.say("assistant", {"type": "thinking", "thinking": "secret plan"}, {"type": "text", "text": "On it."},
                 protocolMessageID="M-1", usage={
                     "model": "claude-x", "inputTokens": 2, "outputTokens": 30,
                     "cacheReadInputTokens": 400, "cacheCreationInputTokens": 50})
        self.call("edit_file", {"path": "/home/user/repo/a.py", "old_str": "a", "new_str": "b"}, _done({"diff": "-a\n+b"}))
        self.call("create_file", {"path": "/home/user/repo/b.py", "content": "x"}, _done("ok"))
        for indent in (2, None):  # as the CLI writes it, and on one line
            with self.subTest(indent=indent):
                self.store = TraceStore(self.root / f"traces-{indent}")
                events = self.events(indent)
                self.assertEqual(events[0].data["cwd"], "/home/user/repo")
                calls = [e.data for e in events if e.event_type == EventType.TOOL_CALL]
                self.assertEqual(
                    [(c["tool_name"], c["arguments"]) for c in calls],
                    [("edit_file", {"path": "/home/user/repo/a.py", "old_str": "a", "new_str": "b"}),
                     ("create_file", {"path": "/home/user/repo/b.py", "content": "x"})])
                replies = [e.data for e in events if e.event_type == EventType.ASSISTANT_RESPONSE]
                self.assertEqual(replies[0]["text"], "On it.")
                self.assertEqual(replies[1]["usage"], {
                    "input_tokens": 2, "output_tokens": 30, "cache_read_input_tokens": 400,
                    "cache_creation_input_tokens": 50})
                self.assertNotIn("secret plan", " ".join(e.to_json() for e in events))
                meta = self.store.load_meta(THREAD)
                self.assertEqual((meta.conversation_id, meta.tool_calls, meta.total_tokens), (THREAD, 2, 482))
                self.assertEqual(validate_trace_directory(self.store.base_dir / THREAD).findings, ())

    def test_exit_codes(self):
        mac = "Mirrored 1 changed and 0 removed files (9 total) to /Users/runner/workspace/repo.\n"
        cases = [
            ("shell_command", {"output": "ok", "exitCode": 0}, 0, True),
            ("shell_command", {"output": "no", "exitCode": 2}, 2, None),
            ("shell_command", {"output": "", "running": True, "pid": 7}, None, None),
            ("mac_shell", mac + "Exit code 65\n\n** TEST FAILED **", 65, None),
            ("mac_shell", "Exit code 0\n\nExit code 1", 0, True),
            # Only what the command printed looks like an exit code.
            ("mac_shell", mac + "Timed out after 60s; the command may still be running on the Mac.\n\nExit code 0", None, None),
        ]
        for tool, result, _, _ in cases:
            self.call(tool, {"command": "make test"}, _done(result))
        self.call("mac_shell", {"command": "make test"}, _done("Exit code " + "9" * 5000))
        self.call("shell_command_status", {"pid": 7}, _done({"output": "no", "exitCode": 1}))
        self.call("shell_command_status", {"pid": 7}, _done({"output": "", "running": True}))
        self.call("Read", {"path": "a"}, _done("Exit code 5"))
        self.call("Read", {"path": "a"}, _done({"content": "x", "exitCode": True}))
        *outcomes, endless, status, waiting, read, other = self.outcomes()
        self.assertNotIn("exit_code", endless.data)
        self.assertEqual((status.event_type, status.data["exit_code"]), (EventType.ERROR, 1))
        self.assertNotIn("background_shell", waiting.data)
        self.assertEqual([(e.data["success"], e.data.get("exit_code")) for e in (read, other)], [(True, None)] * 2)
        self.assertIn("content", other.data["result"])
        self.assertEqual([(e.data.get("exit_code"), e.data.get("success")) for e in outcomes],
                         [(code, success) for *_, code, success in cases])
        self.assertEqual([e.event_type == EventType.ERROR for e in outcomes], [False, True, False, True, False, False])
        # The fifth is recorded as 0 and prints 1, and review settles no conflict.
        self.assertEqual([run["outcome"] for run in self.review()["validation"].facts["runs"]],
                         ["passed", "failed", "unknown", "failed", "unknown", "unknown", "unknown"])

    def test_a_call_without_a_final_status_is_not_a_failure(self):
        runs = ({"status": "in-progress"}, {"status": "blocked-on-user"}, None,
                {"status": "in-progress", "result": {"output": "Exit code 0", "exitCode": 0}})
        for run in runs:
            self.call("shell_command", {"command": "make test"}, run)
        self.call("edit_file", {"path": "a.py"}, {"status": "in-progress"})
        self.call("shell_command", {"command": "make test"}, {"status": "rejected-by-user"})
        *pending, rejected = self.outcomes()
        self.assertEqual([(e.event_type, e.data.get("success")) for e in pending], [(EventType.TOOL_RESULT, None)] * 5)
        self.assertFalse(any("exit_code" in e.data for e in pending))
        self.assertEqual((rejected.event_type, rejected.data["error_type"]), (EventType.ERROR, "rejected-by-user"))
        self.assertEqual(self.store.load_meta(THREAD).errors, 1)
        validation = self.review()["validation"]
        self.assertEqual([run["outcome"] for run in validation.facts["runs"]], ["unknown"] * 4 + ["failed"])
        self.assertEqual({tool_result_status(e)[2] for e in pending[:4]}, {"no exit code recorded"})
        self.assertNotIn("background_shell", pending[4].data)

    def test_tools_that_ran_on_amps_servers(self):
        self.call("code_exec", {"code": "await f()"}, _done([{"type": "text", "text": "42"}, {"type": "image", "url": "x"}]),
                  nestedToolCalls=[{"target": {"toolName": "f"}}, {"target": {"toolName": "g"}}])
        self.call("Task", {"prompt": "look"}, _done({"id": "TU-x", "status": "completed", "message": "found"}))
        self.call("web_search", {"objective": "x"}, {"status": "error", "error": {"message": "no credits"}})
        self.call("ask_user_choice", {"question": "?"}, {"status": "cancelled", "reason": "dismissed"})
        self.call("mcp__x", {}, _done([{"type": "data", "value": 7}]))
        code, task, search, ask, structured = self.outcomes()
        self.assertIn("7", structured.data["result"])
        self.assertEqual(code.data["result"], "42\n[image]")
        self.assertIn("found", task.data["result"])
        self.assertEqual((search.event_type, search.data["error"]), (EventType.ERROR, "no credits"))
        self.assertEqual((ask.data["error"], ask.data["error_type"]), ("dismissed", "cancelled"))
        self.assertEqual(self.store.load_events(THREAD)[-1].data["skipped_records"], {
            "call inside code_exec (no result in the export)": 2,
            "subagent (its steps are not in the export)": 1})

    def test_only_a_person_is_a_human_turn(self):
        text = {"type": "text", "text": "go"}
        self.say("user", text, meta={"fromUserID": "user_1"})
        self.say("user", text, {**text, "hidden": True})
        self.say("user", text, meta={"fromExecutorThreadID": "T-2", "fromUserID": "user_1"})
        self.say("user", text, meta={"fromAutomation": True})
        self.say("user", text, meta={"spaceProjectEvent": {"type": "x"}})
        self.say("user", text, text, meta={"fromAutomation": True})
        self.say("user", {"type": "image"}, {"type": "text", "text": "this"})
        self.say("user", {"type": "text", "text": ""}, {"type": "text"})
        events = self.events()
        self.assertEqual([e.data["prompt"] for e in events if e.event_type == EventType.USER_PROMPT],
                         ["go", "go", "[image]\nthis"])
        self.assertEqual(events[-1].data["skipped_records"], {
            "message (another thread)": 1, "message (automation)": 2, "message (space event)": 1,
            "text (injected)": 1})

    def test_secrets_are_redacted(self):
        self.store = TraceStore(self.root / "traces", redact=True)
        self.call("shell_command", {"command": f"curl -H 'Authorization: {_TOKEN}'"}, _done({"output": _TOKEN, "exitCode": 0}))
        self.assertNotIn(_TOKEN, " ".join(e.to_json() for e in self.events()))

    def test_other_json_is_refused(self):
        path = self.root / "other.json"
        for text in ('{\n "id": "T-1"\n}', '{\n "messages": []\n}', "{\n", '{"messages": [], "id": 5}'):
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(NotClaudeTranscript):
                    import_jsonl(path, self.store)
        self.assertEqual(self.store.list_sessions(), [])

    def test_a_byte_order_mark_is_skipped(self):
        for indent in (2, None):
            with self.subTest(indent=indent):
                self.store = TraceStore(self.root / f"traces-{indent}")
                self.events(indent, encoding="utf-8-sig")

    def test_only_one_thread_per_file(self):
        self.say("user", {"type": "text", "text": "hi"})
        path = self.write(indent=None)
        line = path.read_text(encoding="utf-8")
        path.write_text(f"{line}\n{line}\n", encoding="utf-8")
        with self.assertRaisesRegex(TranscriptImportError, "more than one Amp thread"):
            import_jsonl(path, self.store)
        path.write_text(f"{line}\n\n", encoding="utf-8")
        self.assertEqual(import_jsonl(path, self.store), THREAD)

    def test_a_damaged_export_is_named_as_one(self):
        self.say("user", {"type": "text", "text": "hi"})
        path = self.write()
        whole = path.read_text(encoding="utf-8")
        for text in (whole[:-10], whole + whole):
            with self.subTest(size=len(text)):
                path.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(TranscriptImportError, "not one whole Amp thread export"):
                    import_jsonl(path, self.store)
        path.write_bytes(whole.encode().replace(b"hi", b"h\xff"))
        self.assertEqual(import_jsonl(path, self.store), THREAD)

    def test_metadata(self):
        self.messages.append("not a message")
        self.say("assistant", usage={"model": "claude-y", "inputTokens": 1, "outputTokens": 1})
        start, *_, end = self.events()
        self.assertEqual((start.data["model"], start.data["cli_version"], start.timestamp), ("claude-x", "0.0.1", 1797760800))
        self.assertEqual(end.data["skipped_records"], {"(unexpected message)": 1})
        self.assertEqual(self.store.load_meta(THREAD).agent_name, "amp")
        self.store = TraceStore(self.root / "traces-2")
        self.assertEqual(self.events(model="")[0].data["model"], "claude-y")

    def test_only_claude_code_sessions_when_asked(self):
        with self.assertRaises(NotClaudeTranscript):
            import_jsonl(self.write(), self.store, agent_transcripts=False)

    def test_the_working_directory_is_a_decoded_local_path(self):
        cases = {
            "file:///Users/me/My%20Project": "/Users/me/My Project",
            "file://localhost/home/user/r%C3%A9po": "/home/user/r\u00e9po",
            "file:///c%3A/work/repo": "c:/work/repo",
            "file:///c:": "c:",
            "file:///a:b/x": "/a:b/x",
            "file:///x/%FF": None,
            "file://host/share/repo": None,
            "ssh://host/home/user/repo": None,
            "untitled:/home/user/repo": None,
            "file://[": None,
        }
        for number, (uri, cwd) in enumerate(cases.items()):
            with self.subTest(uri=uri):
                self.store = TraceStore(self.root / f"traces-{number}")
                self.assertEqual(self.events(cwd=uri)[0].data.get("cwd"), cwd)

    def test_threads_created_in_the_same_millisecond_stay_apart(self):
        other = THREAD[:-1] + "2"
        self.assertEqual([import_jsonl(self.write(thread=t), self.store) for t in (THREAD, other)], [THREAD, other])
        self.assertEqual(len(self.store.list_sessions()), 2)

    def test_an_unsafe_thread_id_is_refused(self):
        for tail in ("\x1b[31m", "x" * 300):
            with self.subTest(tail=tail[:5]), self.assertRaisesRegex(TranscriptImportError, "no usable thread ID"):
                import_jsonl(self.write(thread=THREAD + tail), self.store)
        self.assertEqual(self.store.list_sessions(), [])

    def test_a_message_that_nests_too_deeply_is_skipped(self):
        deep = {}
        for _ in range(70):
            deep = {"a": deep}
        self.say("user", {"type": "text", "text": "hi"})
        self.say("assistant", {"type": "tool_use", "id": "TU-deep", "name": "f", "input": deep})
        events = self.events()
        self.assertEqual([e.event_type for e in events[1:-1]], [EventType.USER_PROMPT])
        self.assertEqual(events[-1].data["skipped_records"], {"message (nests too deeply)": 1})

    def test_cli_says_what_it_skipped_and_writes_once(self):
        self.say("user", {"type": "text", "text": "hi"}, meta={"fromAutomation": True})
        self.say("user", {"type": "\x1b[2Jimage"})
        self.messages[1]["createdAt"] = "2026-12-20T09:00:00.000Z"
        self.say("assistant", {"type": "text", "text": "ok"})
        self.messages[2]["createdAt"] = "2026-12-20T09:00:00.000Z"
        path = str(self.write())
        for expected in (
            "  0 tool calls, 0 tokens\n  3 events\n  0 model calls with recorded token usage\n"
            "  1 event was recorded out of time order and kept in file order (source_timestamp)\n"
            "  Skipped 2 records not imported: \\x1b[2Jimage 1, message (automation) 1\n",
            "already imported; nothing written.\n  The Amp plugin may have captured it.\n",
        ):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(cmd_import(argparse.Namespace(
                    path=path, trace_dir=str(self.store.base_dir), discover=False)), 0)
            self.assertIn(expected, err.getvalue())


class TestHealthAndReview(_Case):
    def test_health_is_partial_and_review_reads_the_checks(self):
        self.store = TraceStore(self.root / "traces", redact=True)
        self.say("user", {"type": "text", "text": "Test it."})
        self.call("shell_command", {"command": "go test ./..."}, _done({"output": "ok", "exitCode": 0}))
        events = self.events()
        report = assess_session(self.store, THREAD, self.store.load_meta(THREAD), events, load_capture_matrix())
        self.assertEqual((report.provider.provider, report.to_dict()["status"]), ("amp-export", "partial"))
        self.assertEqual(report.redaction.mode, "on")
        findings = self.review()
        self.assertEqual(findings["validation"].status, "present")
        self.assertEqual(_test_runs(events), 1)
        self.assertEqual(findings["stewardship"].facts["human_turns"], 1)

    def test_a_file_created_after_the_last_test_run_counts_as_a_write(self):
        session = import_jsonl(FIXTURE, self.store)
        report = build_report(self.store, [LinkedSession(session, "explicit")], Threshold())
        validation = next(f for f in report.findings if f.name == "validation")
        self.assertEqual((validation.status, validation.facts["writes_after_last_run"]), ("partial", 1))
        events = self.store.load_events(session)
        self.assertEqual(session_file_activity(events).written, ["notes.txt", "settings.py"])
        self.assertEqual([p for e in events if is_edit(e) for p in edited_paths(e)], _modified_files(events))
        self.assertEqual(_modified_files(events), [f"/home/user/workspace/{n}" for n in ("settings.py", "notes.txt")])

    def test_hooks_that_continue_an_imported_thread_keep_it_partial(self):
        self.say("user", {"type": "text", "text": "hi"})
        when = self.events()[-1].timestamp
        for name, provider in (("claude-code", "claude"), ("cursor-agent", "cursor")):  # then a second agent
            when += 60
            self.store.append_events(THREAD, [
                TraceEvent(EventType.SESSION_START, when, session_id=THREAD,
                           data={"mode": f"{name}-hooks", "provider": provider, "source": "resume"}),
                TraceEvent(EventType.SESSION_END, when + 1, session_id=THREAD),
            ])
            report = assess_session(
                self.store, THREAD, self.store.load_meta(THREAD), self.store.load_events(THREAD), load_capture_matrix())
            self.assertEqual((report.provider.provider, report.to_dict()["status"]), ("amp-export", "partial"))
            out = io.StringIO()
            format_health_text(report, out)
            self.assertIn("Provider:  amp-export (from Amp thread export import)", out.getvalue())


if __name__ == "__main__":
    unittest.main()
