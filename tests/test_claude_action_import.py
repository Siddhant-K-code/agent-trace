"""Tests for importing Claude Code GitHub Action execution files."""

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import cli
from agent_trace.claude_action_import import (
    ClaudeActionFormatError,
    import_claude_action,
    looks_like_execution_file,
    sniff_execution_file,
)
from agent_trace.health import assess_session, load_capture_matrix
from agent_trace.jsonl_import import NotClaudeTranscript, cmd_import, import_jsonl
from agent_trace.models import EventType
from agent_trace.reviewability import (
    LinkedSession,
    Threshold,
    build_report,
    link_by_changed_files,
)
from agent_trace.store import TraceStore

SID = "9f3c2b1a-0d4e-4f5a-8b6c-7d8e9f0a1b2c"
CWD = "/home/runner/work/app/app"
MODEL = "claude-sonnet-4-5"
_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def _init(**extra):
    message = {
        "type": "system", "subtype": "init", "session_id": SID, "cwd": CWD,
        "model": MODEL, "claude_code_version": "2.0.30", "permissionMode": "acceptEdits",
        "apiKeySource": "ANTHROPIC_API_KEY", "tools": ["Bash", "Edit", "Read"],
        "mcp_servers": [{"name": "github", "status": "connected"}], "uuid": "u-init",
    }
    message.update(extra)
    return message


def _usage(input_tokens=100, output_tokens=20):
    return {"input_tokens": input_tokens, "output_tokens": output_tokens,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}


def _assistant(content, *, msg_id="msg_1", usage=None, timestamp=None, parent=None,
               error=None, model=MODEL):
    body = {"id": msg_id, "type": "message", "role": "assistant", "content": content,
            "stop_reason": None, "usage": usage if usage is not None else _usage()}
    if model:
        body["model"] = model
    message = {"type": "assistant", "message": body, "parent_tool_use_id": parent,
               "session_id": SID}
    if timestamp is not None:
        message["timestamp"] = timestamp
    if error is not None:
        message["error"] = error
    return message


def _tool_use(tool_id, name, tool_input):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}


def _user(content, *, parent=None, **extra):
    message = {"type": "user", "message": {"role": "user", "content": content},
               "parent_tool_use_id": parent, "session_id": SID}
    message.update(extra)
    return message


def _tool_result(tool_id, text, is_error=False):
    return {"type": "tool_result", "tool_use_id": tool_id, "content": text, "is_error": is_error}


def _result(subtype="success", is_error=False, **extra):
    message = {
        "type": "result", "subtype": subtype, "is_error": is_error, "duration_ms": 12000,
        "duration_api_ms": 9000, "num_turns": 3, "result": "Done", "session_id": SID,
        "total_cost_usd": 0.0123, "usage": {**_usage(300, 60), "server_tool_use": {}},
        "permission_denials": [{"tool_name": "WebFetch", "tool_use_id": "t9", "tool_input": {}}],
    }
    message.update(extra)
    return message


def _run():
    """A run that edits a file, runs the tests and ends with a success result."""
    return [
        _init(),
        _assistant([{"type": "text", "text": "I'll fix it."},
                    _tool_use("t1", "Edit", {"file_path": f"{CWD}/src/app.py",
                                             "old_string": "a", "new_string": "b"})],
                   msg_id="msg_1", timestamp="2026-01-15T10:00:00.000Z"),
        _user([_tool_result("t1", "The file was updated.")]),
        _assistant([_tool_use("t2", "Bash", {"command": "python -m unittest",
                                             "description": "Run the tests"})],
                   msg_id="msg_2", timestamp="2026-01-15T10:00:05.000Z"),
        _user([_tool_result("t2", "Ran 3 tests in 0.01s\n\nOK")]),
        _assistant([{"type": "text", "text": "The tests pass."}],
                   msg_id="msg_3", timestamp="2026-01-15T10:00:09.000Z"),
        _result(),
    ]


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.trace = self.tmp / "trace"
        self.store = TraceStore(str(self.trace), use_workspace_env=False)

    def write(self, messages, name="claude-execution-output.json"):
        path = self.tmp / name
        text = messages if isinstance(messages, str) else json.dumps(messages, indent=2)
        path.write_text(text, encoding="utf-8")
        return path

    def imported(self, messages):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            sid, written = import_claude_action(self.write(messages), self.store)
        self.assertTrue(written)
        self.stderr = err.getvalue()
        return sid, self.store.load_meta(sid), self.store.load_events(sid)

    def cli(self, *argv):
        args = cli.build_parser().parse_args(["--trace-dir", str(self.trace), "import", *argv])
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cmd_import(args)
        return code, err.getvalue()

    def sessions(self):
        if not self.trace.is_dir():
            return []
        return sorted(p.name for p in self.trace.iterdir() if p.is_dir() and not p.name.startswith("."))

    @staticmethod
    def of(events, event_type):
        return [event for event in events if event.event_type == event_type]


class TestDetection(_Case):
    def test_shape(self):
        hook = {"type": "system", "subtype": "hook_response", "hook_name": "SessionStart"}
        self.assertTrue(looks_like_execution_file([_init()]))
        self.assertTrue(looks_like_execution_file([hook, _init(), _result()]))
        for value in (
            [], {}, [_assistant([])], [hook], [hook, _assistant([]), _init()],
            [hook, "text", _init()], [{"type": "system", "subtype": "hook_response"}, _result()],
        ):
            with self.subTest(value=value):
                self.assertFalse(looks_like_execution_file(value))

    def test_sniff_reads_only_json_arrays_of_the_right_shape(self):
        self.assertIsNotNone(sniff_execution_file(self.write(_run())))
        jsonl = self.write('{"type": "user"}\n', name="session.jsonl")
        self.assertIsNone(sniff_execution_file(jsonl))
        other = self.write([{"type": "user"}], name="other.json")
        self.assertIsNone(sniff_execution_file(other))
        bom = self.write("\ufeff" + json.dumps(_run()), name="bom.json")
        self.assertIsNotNone(sniff_execution_file(bom))


class TestImport(_Case):
    def test_session_identity_and_start(self):
        sid, meta, events = self.imported(_run())
        self.assertEqual(sid, SID)
        self.assertEqual(meta.agent_name, "claude-code")
        self.assertEqual(meta.conversation_id, SID)
        self.assertEqual(meta.attribution, {"working_dir": CWD})
        start = events[0]
        self.assertEqual(start.event_type, EventType.SESSION_START)
        self.assertEqual(start.data["mode"], "claude-action-import")
        self.assertEqual(start.data["source"], "claude-code-action")
        self.assertEqual(start.data["cwd"], CWD)
        self.assertEqual(start.data["model"], MODEL)
        self.assertEqual(start.data["claude_code_version"], "2.0.30")
        self.assertEqual(start.data["permission_mode"], "acceptEdits")
        self.assertEqual(start.data["tools"], ["Bash", "Edit", "Read"])
        self.assertEqual(start.data["mcp_servers"], [{"name": "github", "status": "connected"}])
        self.assertEqual(start.data["redaction"], "on")
        # "provider" on session_start names the hook surface; no hook ran.
        self.assertNotIn("provider", start.data)
        self.assertTrue(all(event.session_id == SID for event in events))

    def test_tool_calls_pair_with_their_results(self):
        _, meta, events = self.imported(_run())
        calls = self.of(events, EventType.TOOL_CALL)
        results = self.of(events, EventType.TOOL_RESULT)
        self.assertEqual([call.data["tool_name"] for call in calls], ["Edit", "Bash"])
        self.assertEqual(calls[1].data["arguments"]["command"], "python -m unittest")
        self.assertEqual([result.parent_id for result in results], [c.event_id for c in calls])
        self.assertEqual(results[1].data["tool_name"], "Bash")
        self.assertIn("Ran 3 tests", results[1].data["result"])
        # A result's time is inferred, so it has no duration.
        self.assertEqual([result.duration_ms for result in results], [None, None])
        self.assertEqual(meta.tool_calls, 2)

    def test_result_ends_the_session(self):
        _, meta, events = self.imported(_run())
        end = events[-1]
        self.assertEqual(end.event_type, EventType.SESSION_END)
        self.assertEqual(end.data["status"], "completed")
        self.assertEqual(end.data["result_subtype"], "success")
        self.assertEqual(end.data["num_turns"], 3)
        self.assertEqual(end.data["reported_cost_usd"], 0.0123)
        self.assertEqual(end.data["permission_denials"], 1)
        self.assertEqual(end.data["denied_tools"], ["WebFetch"])
        self.assertNotIn("server_tool_use", end.data["result_usage"])
        self.assertEqual(meta.total_duration_ms, 12000)

    def test_a_failed_result_is_an_error(self):
        for subtype, is_error in (("error_max_turns", True), ("success", True)):
            with self.subTest(subtype=subtype, is_error=is_error):
                run = _run()
                run[-1] = _result(subtype, is_error, errors=[f"token {_TOKEN} expired"])
                _, _, events = self.imported(run)
                self.assertEqual(events[-1].data["status"], "error")
                self.store = TraceStore(str(self.tmp / subtype / str(is_error)),
                                        use_workspace_env=False)
        self.assertNotIn(_TOKEN, json.dumps(events[-1].data))
        self.assertTrue(events[-1].data["redacted_errors"])

    def test_missing_result_ends_in_error(self):
        _, _, events = self.imported(_run()[:-1])
        self.assertEqual(events[-1].data["status"], "error")
        self.assertEqual(events[-1].data["result"], "missing")

    def test_usage_of_a_split_response_counts_once(self):
        run = [
            _init(),
            _assistant([{"type": "text", "text": "Reading."}], msg_id="msg_1"),
            _assistant([_tool_use("t1", "Read", {"file_path": "a.py"})], msg_id="msg_1"),
            _user([_tool_result("t1", "x = 1")]),
            _assistant([{"type": "text", "text": "Done."}], msg_id="msg_2",
                       usage=_usage(50, 5)),
            _result(),
        ]
        _, meta, events = self.imported(run)
        responses = self.of(events, EventType.ASSISTANT_RESPONSE)
        self.assertEqual([("usage" in r.data) for r in responses], [False, True, True])
        self.assertEqual(meta.llm_requests, 2)
        self.assertEqual(meta.total_tokens, 175)

    def test_assistant_error_is_an_error_event(self):
        run = [_init(), _assistant([{"type": "text", "text": "API Error: 429"}],
                                   error="rate_limit"), _result("error_during_execution", True)]
        _, meta, events = self.imported(run)
        (error,) = self.of(events, EventType.ERROR)
        self.assertEqual(error.data["error_type"], "rate_limit")
        self.assertEqual(error.data["error"], "API Error: 429")
        self.assertEqual(meta.errors, 1)

    def test_secrets_are_redacted(self):
        run = _run()
        run[4] = _user([_tool_result("t2", f"export GITHUB_TOKEN={_TOKEN}")])
        _, _, events = self.imported(run)
        self.assertNotIn(_TOKEN, json.dumps([event.data for event in events]))
        (result,) = [e for e in self.of(events, EventType.TOOL_RESULT) if e.redacted]
        self.assertEqual(result.data["tool_name"], "Bash")
        self.assertIn("redacted secrets", self.stderr)

    def test_long_text_is_cut(self):
        run = _run()
        run[4] = _user([_tool_result("t2", "x" * 5000)])
        _, _, events = self.imported(run)
        self.assertLessEqual(len(self.of(events, EventType.TOOL_RESULT)[1].data["result"]), 2100)

    def test_subagent_messages_form_their_own_stream(self):
        run = [
            _init(),
            _assistant([_tool_use("task1", "Task", {"subagent_type": "Explore",
                                                    "prompt": "Find the bug"})]),
            _user([{"type": "text", "text": "Find the bug"}], parent="task1"),
            _assistant([_tool_use("t1", "Grep", {"pattern": "bug"})], parent="task1",
                       msg_id="msg_sub"),
            _user([_tool_result("t1", "app.py:3")], parent="task1"),
            _user([_tool_result("task1", "It is in app.py")]),
            _result(),
        ]
        _, _, events = self.imported(run)
        task, grep = self.of(events, EventType.TOOL_CALL)
        self.assertEqual(task.data["subagent_type"], "Explore")
        self.assertEqual(task.data["context_stream"], "main")
        self.assertEqual(grep.data["context_stream"], "sidechain:task1")
        self.assertTrue(grep.data["is_sidechain"])
        grep_result, task_result = self.of(events, EventType.TOOL_RESULT)
        self.assertEqual(grep_result.parent_id, grep.event_id)
        self.assertEqual(task_result.parent_id, task.event_id)
        self.assertEqual(self.of(events, EventType.USER_PROMPT), [])
        self.assertEqual(events[-1].data["skipped_records"], {"user text (subagent)": 1})

    def test_only_the_users_own_text_is_a_prompt(self):
        run = _run()
        run[1:1] = [
            _user("Fix the failing test"),
            _user("Continue", isSynthetic=True),
            _user("Earlier turn", isReplay=True),
        ]
        _, _, events = self.imported(run)
        (prompt,) = self.of(events, EventType.USER_PROMPT)
        self.assertEqual(prompt.data["prompt"], "Fix the failing test")
        self.assertEqual(events[-1].data["skipped_records"],
                         {"user text (synthetic or replay)": 2})

    def test_hook_messages_before_init_are_counted(self):
        hook = {"type": "system", "subtype": "hook_response", "hook_name": "SessionStart",
                "stdout": "", "exit_code": 0}
        _, _, events = self.imported([hook, *_run(), {"type": "stream_event"}])
        self.assertEqual(events[0].event_type, EventType.SESSION_START)
        self.assertEqual(events[-1].data["skipped_records"],
                         {"stream_event": 1, "system/hook_response": 1})

    def test_without_a_session_id_the_file_hash_names_the_session(self):
        run = _run()
        run[0] = _init(session_id="../../etc")
        path = self.write(run)
        with contextlib.redirect_stderr(io.StringIO()):
            sid, _ = import_claude_action(path, self.store)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        self.assertEqual(sid, f"claude-action-{digest}")
        self.assertEqual(self.store.load_meta(sid).conversation_id, "")

    def test_init_model_fills_in_a_missing_model(self):
        run = [_init(), _assistant([{"type": "text", "text": "Hi"}], model=""), _result()]
        _, _, events = self.imported(run)
        self.assertEqual(self.of(events, EventType.ASSISTANT_RESPONSE)[0].data["model"], MODEL)

    def test_times(self):
        _, meta, events = self.imported(_run())
        start = 1768471200.0  # 2026-01-15T10:00:00Z
        self.assertEqual((meta.started_at, meta.ended_at), (start, start + 9))
        calls = self.of(events, EventType.TOOL_CALL)
        self.assertNotIn("timing", calls[0].data)
        result = self.of(events, EventType.TOOL_RESULT)[0]
        self.assertEqual((result.timestamp, result.data["timing"]), (start, "inferred"))
        self.assertEqual(events[-1].data["inferred_times"], 2)

    def test_a_time_that_goes_back_is_clamped(self):
        run = _run()
        run[3]["timestamp"] = "2026-01-15T09:00:00.000Z"
        _, _, events = self.imported(run)
        bash = self.of(events, EventType.TOOL_CALL)[1]
        self.assertEqual((bash.timestamp, bash.data["timing"]), (1768471200.0, "inferred"))

    def test_a_file_with_no_times_is_untimed(self):
        run = _run()
        for message in run:
            message.pop("timestamp", None)
        _, _, events = self.imported(run)
        self.assertEqual({(e.timestamp, e.data["timing"]) for e in events[1:-1]}, {(0.0, "untimed")})
        self.assertEqual(events[-1].data["untimed_events"], len(events) - 2)
        self.assertNotIn("inferred_times", events[-1].data)

    def test_unreadable_messages_after_init_are_counted(self):
        _, _, events = self.imported([_init(), "text", 7, _result()])
        self.assertEqual(events[-1].data["skipped_records"], {"(unreadable message)": 2})

    def test_format_errors(self):
        for text, message in (
            ("[1, 2", "not a JSON execution file (JSONDecodeError)"),
            (json.dumps([_assistant([])]), "not a Claude Code Action execution file"),
        ):
            with self.subTest(text=text), self.assertRaises(ClaudeActionFormatError) as caught:
                import_claude_action(self.write(text), self.store)
            self.assertIn(message, str(caught.exception))
        self.assertEqual(self.sessions(), [])


class TestCommand(_Case):
    def test_claude_action_flag(self):
        code, err = self.cli("--claude-action", str(self.write(_run())))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.sessions(), [SID])
        self.assertIn(f"Imported session {SID}\n  2 tool calls, 3 LLM requests, 360 tokens\n", err)
        self.assertNotIn("No result message", err)

    def test_summary_names_a_missing_result(self):
        code, err = self.cli("--claude-action", str(self.write(_run()[:-1])))
        self.assertEqual(code, 0, err)
        self.assertIn("  No result message: the run stopped before Claude Code finished\n", err)

    def test_a_plain_path_is_detected(self):
        code, err = self.cli(str(self.write(_run(), name="run.json")))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.sessions(), [SID])
        sid = import_jsonl(str(self.write(_run())), store=self.store)
        self.assertEqual(sid, SID)

    def test_another_json_array_is_not_read_as_one(self):
        path = self.write([{"type": "user", "message": {}}], name="other.json")
        with self.assertRaises(NotClaudeTranscript):
            import_jsonl(str(path), store=self.store)
        code, err = self.cli("--claude-action", str(path))
        self.assertEqual(code, 1)
        self.assertEqual(
            err,
            f"Cannot import {path}: not a Claude Code Action execution file, which is a JSON "
            "array that starts with system messages, one of them system/init\n",
        )
        self.assertEqual(self.sessions(), [])

    def test_a_jsonl_log_given_as_claude_action_is_refused(self):
        path = self.write('{"type": "user"}\n{"type": "assistant"}\n', name="s1.jsonl")
        code, err = self.cli("--claude-action", str(path))
        self.assertEqual(code, 1)
        self.assertEqual(err, f"Cannot import {path}: not a JSON execution file (JSONDecodeError)\n")

    def test_missing_file(self):
        path = self.tmp / "claude-execution-output.json"
        code, err = self.cli("--claude-action", str(path))
        self.assertEqual(code, 1)
        self.assertEqual(err, f"Session log not found: {path.resolve()}\n")

    def test_conflicting_flags(self):
        path = str(self.write(_run()))
        for extra, named in (
            ([path], "a path"),
            (["--discover"], "--discover"),
            (["--entire"], "--entire"),
            (["--commits", "main..HEAD"], "--commits"),
            (["--enrich", "--with-text"], "--enrich, --with-text"),
        ):
            with self.subTest(extra=extra):
                code, err = self.cli("--claude-action", path, *extra)
                self.assertEqual(code, 2)
                self.assertEqual(err, f"import: --claude-action cannot be combined with {named}\n")
        self.assertEqual(self.sessions(), [])

    def test_reimport_writes_nothing(self):
        path = str(self.write(_run()))
        self.assertEqual(self.cli("--claude-action", path)[0], 0)
        before = (self.trace / SID / "events.ndjson").read_bytes()
        code, err = self.cli(path)
        self.assertEqual(code, 0)
        self.assertTrue(err.startswith(f"Session {SID} is already imported; nothing written.\n"))
        self.assertEqual((self.trace / SID / "events.ndjson").read_bytes(), before)


class TestHealthAndReview(_Case):
    def test_health_is_partial_through_the_matrix_entry(self):
        sid, meta, events = self.imported(_run())
        report = assess_session(self.store, sid, meta, events, load_capture_matrix())
        self.assertEqual((report.provider.provider, report.provider.source),
                         ("claude-code-action", "action_output_import"))
        payload = report.to_dict()
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(payload["capture_method"], "action_output_import")
        self.assertEqual({reason["code"] for reason in payload["reasons"]}, {"provider_blind_spot"})

    def test_review_has_no_rationale(self):
        sid, _, _ = self.imported(_run())
        report = build_report(self.store, [LinkedSession(sid, "explicit")], Threshold())
        findings = {finding.name: finding for finding in report.findings}
        self.assertEqual(findings["rationale"].status, "inconclusive")
        self.assertEqual(findings["evidence"].status, "partial")
        self.assertEqual(findings["validation"].status, "present")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_review_links_the_run_by_the_files_it_changed(self):
        repo = self.tmp / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "app.py").write_text("b\n")
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        for args in (["init", "-q"], ["add", "."], ["-c", "commit.gpgsign=false", "commit", "-qm", "x"]):
            subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
        run = json.loads(json.dumps(_run()).replace(CWD, str(repo)))
        sid, _, _ = self.imported(run)
        linked = link_by_changed_files(
            self.store, [LinkedSession(sid, "latest")], ["src/app.py"], branch="main", cwd=repo,
        )
        self.assertEqual(linked, [LinkedSession(sid, "file_overlap")])


if __name__ == "__main__":
    unittest.main()
