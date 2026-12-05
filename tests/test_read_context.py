"""Tests for structured read context metadata (line range and content hash)."""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.hooks import (
    OMITTED,
    format_read_summary,
    handle_post_tool,
    handle_session_start,
    hook_main,
)
from agent_trace.models import EventType, TraceEvent
from agent_trace.pairing import KeyedPairer
from agent_trace.proxy import _classify_message, _trace_message
from agent_trace.replay import format_event
from agent_trace.store import TraceStore
from agent_trace.why import _event_summary

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "capture_matrix"


class _HookTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.trace_dir = self._tmp.name
        self._env_patch = patch.dict(
            os.environ,
            {
                "AGENT_TRACE_DIR": self.trace_dir,
                "AGENT_TRACE_REDACT": "1",
            },
            clear=False,
        )
        self._env_patch.start()
        self.store = TraceStore(self.trace_dir)

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _start_session(self, session_id: str = "sess-read-1", provider: str = "claude") -> str:
        handle_session_start({"session_id": session_id, "cwd": "/workspace/project"}, provider=provider)
        sessions = self.store.list_sessions()
        self.assertTrue(sessions)
        return sessions[0].session_id


class TestReadContextHooks(_HookTestBase):
    def test_claude_capture_matrix_read_fixture(self) -> None:
        fixture = json.loads((FIXTURES_DIR / "claude-2.1.325.json").read_text(encoding="utf-8"))
        read_payload = None
        for scenario in fixture["scenarios"].values():
            for ev in scenario["hooks"]:
                payload = ev["payload"]
                if ev["event"] == "PostToolUse" and payload.get("tool_name") == "Read":
                    read_payload = payload
                    break
            if read_payload is not None:
                break
        self.assertIsNotNone(read_payload)

        sid = self._start_session(read_payload["session_id"])
        handle_post_tool(read_payload, provider="claude")
        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 1)
        read = events[0].data.get("read")
        self.assertIsInstance(read, dict)
        content = read_payload["tool_response"]["file"]["content"]
        self.assertEqual(read["path"], "/workspace/project/notes.txt")
        self.assertEqual(read["start_line"], 1)
        self.assertEqual(read["end_line"], 4)
        self.assertEqual(read["total_lines"], 4)
        self.assertEqual(read["bytes"], len(content.encode("utf-8")))
        self.assertEqual(read["sha256"], hashlib.sha256(content.encode("utf-8")).hexdigest())

    def test_copilot_capture_matrix_view_fixture(self) -> None:
        fixture = json.loads((FIXTURES_DIR / "copilot-1.0.107.json").read_text(encoding="utf-8"))
        view_payload = None
        for scenario in fixture["scenarios"].values():
            for ev in scenario["hooks"]:
                payload = ev["payload"]
                if (
                    ev["event"] == "postToolUse"
                    and payload.get("toolName") == "view"
                    and isinstance(payload.get("toolArgs"), dict)
                    and "view_range" in payload["toolArgs"]
                ):
                    view_payload = payload
                    break
            if view_payload is not None:
                break
        self.assertIsNotNone(view_payload)

        sid = self._start_session(view_payload["sessionId"], provider="copilot")
        # Run through hook_main to exercise copilot payload normalization too.
        with patch("sys.stdin", io.StringIO(json.dumps(view_payload))):
            hook_main(["--provider", "copilot", "post-tool"])

        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 1)
        read = events[0].data.get("read")
        self.assertIsInstance(read, dict)
        self.assertEqual(read["path"], "/workspace/project/notes.txt")
        self.assertEqual(read["start_line"], 1)
        self.assertEqual(read["end_line"], 1)
        self.assertEqual(read["bytes"], len(b"line-1"))
        self.assertEqual(read["sha256"], hashlib.sha256(b"line-1").hexdigest())

    def test_large_file_extracted_before_1000_char_truncation(self) -> None:
        sid = self._start_session("sess-large")
        long_content = "".join(f"line-{i:04d} payload text\n" for i in range(120, 181))
        self.assertGreater(len(long_content), 1000)

        handle_post_tool(
            {
                "session_id": "sess-large",
                "tool_name": "Read",
                "tool_input": {"file_path": "src/app.py", "offset": 120, "limit": 61},
                "tool_response": {
                    "type": "text",
                    "file": {
                        "filePath": "src/app.py",
                        "content": long_content,
                        "startLine": 120,
                        "numLines": 61,
                        "totalLines": 500,
                    },
                },
            }
        )

        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 1)
        data = events[0].data
        # Raw result prefix still preserved and truncated at 1000 chars.
        self.assertTrue(data["result"].endswith("... (truncated)"))
        self.assertEqual(len(data["result"]), 1000 + len("... (truncated)"))
        # Read metadata reflects the full pre-truncation content and provider range.
        read = data["read"]
        self.assertEqual(read["path"], "src/app.py")
        self.assertEqual(read["start_line"], 120)
        self.assertEqual(read["end_line"], 180)
        self.assertEqual(read["total_lines"], 500)
        self.assertEqual(read["bytes"], len(long_content.encode("utf-8")))
        self.assertEqual(read["sha256"], hashlib.sha256(long_content.encode("utf-8")).hexdigest())

    def test_offset_limit_and_view_range_fallbacks(self) -> None:
        sid = self._start_session("sess-fallback")
        handle_post_tool(
            {
                "session_id": "sess-fallback",
                "tool_name": "read_file",
                "tool_input": {"file_path": "src/util.py", "offset": 50, "limit": 25},
                "tool_output": "hello world",
            }
        )
        handle_post_tool(
            {
                "session_id": "sess-fallback",
                "tool_name": "view",
                "tool_input": {"path": "src/open_end.py", "view_range": [10, -1]},
                "tool_output": "tail content",
            }
        )
        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].data["read"]["start_line"], 50)
        self.assertEqual(events[0].data["read"]["end_line"], 74)
        self.assertEqual(events[1].data["read"]["start_line"], 10)
        self.assertNotIn("end_line", events[1].data["read"])

    def test_secret_file_paths_omit_sha256_but_keep_range_and_bytes(self) -> None:
        sid = self._start_session("sess-secret-path")
        for secret_path in (".env", "/repo/.env.local", "/home/user/.ssh/id_rsa", "/etc/ssl/cert.pem"):
            handle_post_tool(
                {
                    "session_id": "sess-secret-path",
                    "tool_name": "Read",
                    "tool_input": {"file_path": secret_path, "offset": 1, "limit": 5},
                    "tool_output": "PLAIN_VALUE=hello\n",
                }
            )

        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 4)
        for ev in events:
            read = ev.data["read"]
            self.assertNotIn("sha256", read)
            self.assertEqual(read["bytes"], len(b"PLAIN_VALUE=hello\n"))
            self.assertEqual(read["start_line"], 1)
            self.assertEqual(read["end_line"], 5)

    def test_redacted_content_omits_sha256(self) -> None:
        sid = self._start_session("sess-redacted")
        secret_body = "TOKEN = 'ghp_1234567890abcdefghijklmnopqrstuvwxyz'\n"
        with redirect_stderr(io.StringIO()):
            handle_post_tool(
                {
                    "session_id": "sess-redacted",
                    "tool_name": "Read",
                    "tool_input": {"file_path": "src/config.py"},
                    "tool_response": {
                        "type": "text",
                        "file": {
                            "filePath": "src/config.py",
                            "content": secret_body,
                            "startLine": 1,
                            "numLines": 1,
                            "totalLines": 1,
                        },
                    },
                }
            )
        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 1)
        read = events[0].data["read"]
        self.assertEqual(read["path"], "src/config.py")
        self.assertEqual(read["bytes"], len(secret_body.encode("utf-8")))
        self.assertNotIn("sha256", read)

    def test_webfetch_records_url_and_summary_marker(self) -> None:
        sid = self._start_session("sess-web")
        summary_text = "Model-written summary of the documentation page."
        handle_post_tool(
            {
                "session_id": "sess-web",
                "tool_name": "WebFetch",
                "tool_input": {"url": "https://example.com/docs", "prompt": "Summarize"},
                "tool_output": summary_text,
            }
        )
        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 1)
        read = events[0].data["read"]
        self.assertEqual(read["url"], "https://example.com/docs")
        self.assertTrue(read["summary"])
        self.assertNotIn("path", read)
        self.assertEqual(read["bytes"], len(summary_text.encode("utf-8")))
        self.assertEqual(read["sha256"], hashlib.sha256(summary_text.encode("utf-8")).hexdigest())

    def test_metadata_only_keeps_read_metadata_and_drops_result(self) -> None:
        sid = self._start_session("sess-meta")
        content = "alpha\nbeta\ngamma\n"
        payload = {
            "session_id": "sess-meta",
            "tool_name": "Read",
            "tool_input": {"file_path": "src/app.py"},
            "tool_response": {
                "type": "text",
                "file": {
                    "filePath": "src/app.py",
                    "content": content,
                    "startLine": 10,
                    "numLines": 3,
                    "totalLines": 50,
                },
            },
        }
        with patch("sys.stdin", io.StringIO(json.dumps(payload))):
            hook_main(["--metadata-only", "post-tool"])

        # Secret file in metadata-only mode still omits sha256.
        secret_payload = {
            "session_id": "sess-meta",
            "tool_name": "Read",
            "tool_input": {"file_path": ".env"},
            "tool_output": "SECRET=123\n",
        }
        with patch("sys.stdin", io.StringIO(json.dumps(secret_payload))):
            hook_main(["--metadata-only", "post-tool"])

        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].data["result"], OMITTED)
        self.assertEqual(events[0].data["read"]["path"], "src/app.py")
        self.assertEqual(events[0].data["read"]["start_line"], 10)
        self.assertEqual(events[0].data["read"]["end_line"], 12)
        self.assertEqual(events[0].data["read"]["sha256"], hashlib.sha256(content.encode("utf-8")).hexdigest())
        self.assertEqual(events[1].data["result"], OMITTED)
        self.assertNotIn("sha256", events[1].data["read"])

    def test_failed_read_and_non_read_tools_omit_read_metadata(self) -> None:
        sid = self._start_session("sess-other")
        handle_post_tool(
            {
                "session_id": "sess-other",
                "tool_name": "Read",
                "tool_input": {"file_path": "missing.py"},
                "tool_output": "File not found",
            },
            failed=True,
        )
        handle_post_tool(
            {
                "session_id": "sess-other",
                "tool_name": "Bash",
                "tool_input": {"command": "echo hi"},
                "tool_output": "hi\n",
            }
        )
        events = self.store.load_events(sid)
        for ev in events:
            self.assertNotIn("read", ev.data)


class TestMcpResourcesReadProxy(unittest.TestCase):
    def test_resources_read_response_records_url_bytes_sha256_and_links_call(self) -> None:
        emitted: list[TraceEvent] = []
        calls: KeyedPairer[TraceEvent] = KeyedPairer()
        req = {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "file:///repo/README.md"}}
        resp = {
            "jsonrpc": "2.0",
            "id": 7,
            "result": {
                "contents": [
                    {"uri": "file:///repo/README.md", "mimeType": "text/markdown", "text": "# Hello\nWorld\n"}
                ]
            },
        }
        _trace_message(req, "agent_to_server", calls, emitted.append)
        _trace_message(resp, "server_to_agent", calls, emitted.append)

        self.assertEqual(len(emitted), 2)
        self.assertEqual(emitted[0].event_type, EventType.FILE_READ)
        self.assertEqual(emitted[1].event_type, EventType.TOOL_RESULT)
        self.assertEqual(emitted[1].parent_id, emitted[0].event_id)
        read = emitted[1].data["read"]
        self.assertEqual(read["url"], "file:///repo/README.md")
        self.assertEqual(read["bytes"], len(b"# Hello\nWorld\n"))
        self.assertEqual(read["sha256"], hashlib.sha256(b"# Hello\nWorld\n").hexdigest())

    def test_resources_read_sensitive_uri_omits_sha256(self) -> None:
        resp = {
            "jsonrpc": "2.0",
            "id": 9,
            "result": {
                "contents": [{"uri": "file:///repo/.env", "text": "DB_HOST=localhost\n"}]
            },
        }
        ev = _classify_message(resp, "server_to_agent")
        self.assertIsNotNone(ev)
        self.assertEqual(ev.data["read"]["url"], "file:///repo/.env")
        self.assertNotIn("sha256", ev.data["read"])

    def test_resources_read_multi_item_sensitive_uri_omits_sha256(self) -> None:
        resp = {
            "jsonrpc": "2.0",
            "id": 99,
            "result": {
                "contents": [
                    {"uri": "file:///app/readme.md", "text": "hello"},
                    {"uri": "file:///app/.env", "text": "DB_PASSWORD=plain_not_matched_by_regex"},
                ]
            },
        }
        ev = _classify_message(resp, "server_to_agent")
        self.assertIsNotNone(ev)
        read = ev.data["read"]
        self.assertEqual(read["url"], "file:///app/readme.md")
        expected_bytes = len(b"hello\nDB_PASSWORD=plain_not_matched_by_regex")
        self.assertEqual(read["bytes"], expected_bytes)
        self.assertNotIn("sha256", read)


class TestReadSummaryDisplay(unittest.TestCase):
    def test_format_read_summary_variants(self) -> None:
        self.assertEqual(
            format_read_summary(
                {"path": "src/app.py", "start_line": 120, "end_line": 180, "sha256": "ab12cd34deadbeef"}
            ),
            "read src/app.py L120-180 sha256:ab12cd34",
        )
        self.assertEqual(
            format_read_summary({"path": "notes.txt", "start_line": 1, "end_line": 1, "sha256": "0123456789abcdef"}),
            "read notes.txt L1 sha256:01234567",
        )
        self.assertEqual(
            format_read_summary({"path": ".env", "start_line": 1, "end_line": 10}),
            "read .env L1-10",
        )
        self.assertEqual(
            format_read_summary({"url": "https://example.com", "summary": True, "sha256": "fedcba9876543210"}),
            "read https://example.com (summary) sha256:fedcba98",
        )

    def test_replay_and_why_display_read_summary(self) -> None:
        ev = TraceEvent(
            event_type=EventType.TOOL_RESULT,
            session_id="s1",
            data={
                "tool_name": "Read",
                "result": "file text",
                "read": {
                    "path": "src/app.py",
                    "start_line": 120,
                    "end_line": 180,
                    "bytes": 512,
                    "sha256": "ab12cd34" + "0" * 56,
                },
            },
        )
        rendered = format_event(ev, base_ts=ev.timestamp)
        self.assertIn("read src/app.py L120-180 sha256:ab12cd34", rendered)

        why_line = _event_summary(ev, index=1)
        self.assertEqual(why_line, "#  2  tool_result: read src/app.py L120-180 sha256:ab12cd34")


if __name__ == "__main__":
    unittest.main()
