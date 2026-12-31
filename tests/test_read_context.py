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
    handle_post_tool,
    handle_session_start,
    hook_main,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.pairing import KeyedPairer
from agent_trace.proxy import MCPProxy, _classify_message, _trace_message
from agent_trace.read_context import format_read_summary, pop_content_digests, restore_content_digests
from agent_trace.redact import redact_data
from agent_trace.replay import format_event
from agent_trace.review_surface import build_session_review
from agent_trace.reviewability import _Session, assess_scope, format_text, render_markdown
from agent_trace.reviewability import ReviewReport, Threshold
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
        # Raw result head and tail are preserved within the 1000-char budget.
        self.assertTrue(data["result"].endswith("... (truncated)"))
        self.assertIn("characters cut", data["result"])
        self.assertEqual(len(data["result"]), 1000)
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
        for secret_path in (
            ".env",
            "/repo/.env.local",
            "/home/user/.ssh/id_rsa",
            "/etc/ssl/cert.pem",
            "/home/user/.aws/credentials",
            "/home/user/.ssh/config",
        ):
            handle_post_tool(
                {
                    "session_id": "sess-secret-path",
                    "tool_name": "Read",
                    "tool_input": {"file_path": secret_path, "offset": 1, "limit": 5},
                    "tool_output": "PLAIN_VALUE=hello\n",
                }
            )

        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 6)
        for ev in events:
            read = ev.data["read"]
            self.assertNotIn("sha256", read)
            self.assertEqual(read["bytes"], len(b"PLAIN_VALUE=hello\n"))
            self.assertEqual(read["start_line"], 1)
            self.assertEqual(read["end_line"], 5)

    def test_credential_and_environment_files_omit_sha256(self) -> None:
        sid = self._start_session("sess-credential-path")
        paths = (
            "/proc/self/environ", "/proc/4242/environ", "/proc/thread-self/environ",
            "/repo/.envrc", "/home/user/.aws/sso/cache/0a1b2c.json",
            "/home/user/.azure/msal_token_cache.json", "/home/user/.terraform.d/credentials.tfrc.json",
            # Not sensitive: the digest stays.
            "/proc/4242/environment-x",
        )
        for path in paths:
            handle_post_tool({
                "session_id": "sess-credential-path", "tool_name": "Read",
                "tool_input": {"file_path": path}, "tool_output": "PLAIN_VALUE=hello\n",
            })
        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual([ev.data["read"]["path"] for ev in events], list(paths))
        self.assertEqual(
            ["sha256" in ev.data["read"] for ev in events], [False] * (len(paths) - 1) + [True],
        )
        for ev in events:
            self.assertEqual(ev.data["read"]["bytes"], len(b"PLAIN_VALUE=hello\n"))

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
            "tool_output": "PLAIN_VALUE=hello\n",
        }
        with patch("sys.stdin", io.StringIO(json.dumps(secret_payload))):
            hook_main(["--metadata-only", "post-tool"])

        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].data["result"], OMITTED)
        self.assertEqual(events[0].data["read"]["path"], OMITTED)
        self.assertEqual(events[0].data["read"]["start_line"], 10)
        self.assertEqual(events[0].data["read"]["end_line"], 12)
        self.assertEqual(events[0].data["read"]["sha256"], hashlib.sha256(content.encode("utf-8")).hexdigest())
        self.assertEqual(events[1].data["result"], OMITTED)
        self.assertEqual(events[1].data["read"]["path"], OMITTED)
        self.assertNotIn("sha256", events[1].data["read"])

    def test_metadata_only_omits_webfetch_url_with_query_token(self) -> None:
        sid = self._start_session("sess-meta-web")
        summary_text = "Public summary text."
        payload = {
            "session_id": "sess-meta-web",
            "tool_name": "WebFetch",
            "tool_input": {"url": "https://example.com/doc?token=secret-query"},
            "tool_output": summary_text,
        }
        with patch("sys.stdin", io.StringIO(json.dumps(payload))):
            hook_main(["--metadata-only", "post-tool"])

        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 1)
        read = events[0].data["read"]
        self.assertEqual(read["url"], OMITTED)
        self.assertTrue(read["summary"])
        self.assertEqual(read["bytes"], len(summary_text.encode("utf-8")))
        self.assertEqual(read["sha256"], hashlib.sha256(summary_text.encode("utf-8")).hexdigest())

    def test_secret_past_1000_chars_omits_sha256_on_large_read(self) -> None:
        sid = self._start_session("sess-late-secret")
        prefix = "x" * 1200 + "\n"
        secret_tail = "TOKEN = 'ghp_1234567890abcdefghijklmnopqrstuvwxyz'\n"
        full_content = prefix + secret_tail
        with redirect_stderr(io.StringIO()):
            handle_post_tool(
                {
                    "session_id": "sess-late-secret",
                    "tool_name": "Read",
                    "tool_input": {"file_path": "src/big.py"},
                    "tool_output": full_content,
                }
            )
        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 1)
        read = events[0].data["read"]
        self.assertEqual(read["bytes"], len(full_content.encode("utf-8")))
        self.assertNotIn("sha256", read)

    def test_redact_data_still_redacts_tool_input_read_sha256(self) -> None:
        redacted = redact_data({"tool_input": {"read": {"sha256": "deadbeef" * 8}}})
        self.assertNotEqual(redacted["tool_input"]["read"]["sha256"], "deadbeef" * 8)
        self.assertIn("REDACTED", redacted["tool_input"]["read"]["sha256"])

    def test_image_read_omits_bytes_and_sha256(self) -> None:
        sid = self._start_session("sess-image")
        handle_post_tool(
            {
                "session_id": "sess-image",
                "tool_name": "Read",
                "tool_input": {"file_path": "diagram.png"},
                "tool_response": {"type": "image", "file": {"base64": "AAAA"}},
            }
        )
        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 1)
        read = events[0].data["read"]
        self.assertEqual(read["path"], "diagram.png")
        self.assertNotIn("bytes", read)
        self.assertNotIn("sha256", read)

    def test_store_redaction_keeps_non_object_event_data(self) -> None:
        store = TraceStore(self.trace_dir, redact=True)
        store.create_session(SessionMeta(session_id="s-raw"))
        for data in ("not an object", ["a", "b"]):
            store.append_event("s-raw", TraceEvent(event_type=EventType.TOOL_RESULT, data=data))
        self.assertEqual(
            [e.data for e in store.load_events("s-raw")],
            ["not an object", ["a", "b"]],
        )

    def test_github_get_file_contents_is_not_a_local_read(self) -> None:
        sid = self._start_session("sess-gh")
        handle_post_tool(
            {
                "session_id": "sess-gh",
                "tool_name": "mcp__github__get_file_contents",
                "tool_input": {"owner": "o", "repo": "r", "path": "README.md"},
                "tool_output": "# Title\n",
            }
        )
        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 1)
        self.assertNotIn("read", events[0].data)

    def test_contents_of_heading_keeps_its_hash(self) -> None:
        sid = self._start_session("sess-toc")
        body = "Contents of this guide\n1. Setup\n"
        handle_post_tool(
            {
                "session_id": "sess-toc",
                "tool_name": "view",
                "tool_input": {"path": "GUIDE.md"},
                "tool_output": body,
            }
        )
        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(events[0].data["read"]["sha256"], hashlib.sha256(body.encode()).hexdigest())

    def test_mcp_prefixed_read_and_view_directory_handling(self) -> None:
        sid = self._start_session("sess-mcp-dir")
        handle_post_tool(
            {
                "session_id": "sess-mcp-dir",
                "tool_name": "mcp__filesystem__read_file",
                "tool_input": {"path": "README.md"},
                "tool_output": "# Title\n",
            }
        )
        handle_post_tool(
            {
                "session_id": "sess-mcp-dir",
                "tool_name": "view",
                "tool_input": {"path": "src/agent_trace"},
                "tool_output": "Directory contents: hooks.py proxy.py\n",
            }
        )
        events = [e for e in self.store.load_events(sid) if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].data["read"]["path"], "README.md")
        self.assertEqual(events[0].data["read"]["sha256"], hashlib.sha256(b"# Title\n").hexdigest())
        self.assertEqual(events[1].data["read"]["path"], "src/agent_trace")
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
    def test_resources_read_response_omits_content_preview_and_links_call(self) -> None:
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
        self.assertNotIn("content_preview", emitted[1].data)
        read = emitted[1].data["read"]
        self.assertEqual(read["url"], "file:///repo/README.md")
        self.assertEqual(read["bytes"], len(b"# Hello\nWorld\n"))
        self.assertEqual(read["sha256"], hashlib.sha256(b"# Hello\nWorld\n").hexdigest())

    def test_resources_read_sensitive_uri_omits_sha256_and_preview(self) -> None:
        resp = {
            "jsonrpc": "2.0",
            "id": 9,
            "result": {
                "contents": [{"uri": "file:///repo/.env", "text": "DB_HOST=localhost\n"}]
            },
        }
        ev = _classify_message(resp, "server_to_agent")
        self.assertIsNotNone(ev)
        self.assertNotIn("content_preview", ev.data)
        self.assertEqual(ev.data["read"]["url"], "file:///repo/.env")
        self.assertNotIn("sha256", ev.data["read"])

    def test_resources_read_binary_blob_omits_bytes_and_sha256(self) -> None:
        resp = {
            "jsonrpc": "2.0",
            "id": 10,
            "result": {
                "contents": [{"uri": "file:///repo/logo.png", "mimeType": "image/png", "blob": "AAAA"}]
            },
        }
        ev = _classify_message(resp, "server_to_agent")
        self.assertIsNotNone(ev)
        self.assertEqual(ev.data["read"]["url"], "file:///repo/logo.png")
        self.assertNotIn("bytes", ev.data["read"])
        self.assertNotIn("sha256", ev.data["read"])
        self.assertNotIn("content_preview", ev.data)

    def test_proxy_redact_flag_controls_sha256_independently_of_env(self) -> None:
        secret_text = "TOKEN = 'ghp_1234567890abcdefghijklmnopqrstuvwxyz'\n"
        resp = {
            "jsonrpc": "2.0",
            "id": 11,
            "result": {
                "contents": [{"uri": "file:///repo/cfg.py", "text": secret_text}]
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "1"}, clear=False):
                store = TraceStore(tmp, redact=True)
                meta_red = SessionMeta(session_id="proxy-red")
                store.create_session(meta_red)
                proxy = MCPProxy(["cat"], store, meta_red, redact=True)
                proxy._trace_copy(json.dumps(resp).encode("utf-8"), "server_to_agent")
                ev = store.load_events("proxy-red")[-1]
                self.assertNotIn("sha256", ev.data["read"])
            with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "0"}, clear=False):
                store2 = TraceStore(tmp, redact=False)
                meta_raw = SessionMeta(session_id="proxy-raw")
                store2.create_session(meta_raw)
                proxy2 = MCPProxy(["cat"], store2, meta_raw, redact=False)
                proxy2._trace_copy(json.dumps(resp).encode("utf-8"), "server_to_agent")
                ev2 = store2.load_events("proxy-raw")[-1]
                self.assertEqual(
                    ev2.data["read"]["sha256"],
                    hashlib.sha256(secret_text.encode("utf-8")).hexdigest(),
                )

    def test_resources_read_multi_item_sensitive_uri_omits_sha256(self) -> None:
        resp = {
            "jsonrpc": "2.0",
            "id": 99,
            "result": {
                "contents": [
                    {"uri": "file:///app/readme.md", "text": "hello"},
                    {"uri": "file:///app/.env", "text": "DB_HOST=db"},
                ]
            },
        }
        ev = _classify_message(resp, "server_to_agent")
        self.assertIsNotNone(ev)
        read = ev.data["read"]
        self.assertEqual(read["url"], "file:///app/readme.md")
        expected_bytes = len(b"hello\nDB_HOST=db")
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

    def test_replay_why_and_review_display_read_summary(self) -> None:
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

        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(tmp)
            meta = SessionMeta(session_id="rev-1", agent_name="claude-code")
            store.create_session(meta)
            events = [
                TraceEvent(event_type=EventType.SESSION_START, session_id="rev-1", data={"cwd": "/repo"}),
                TraceEvent(event_type=EventType.TOOL_CALL, session_id="rev-1", data={"tool_name": "Read", "tool_input": {"file_path": "/repo/src/app.py"}}),
                TraceEvent(
                    event_type=EventType.TOOL_RESULT,
                    session_id="rev-1",
                    parent_id="",
                    data={
                        "tool_name": "Read",
                        "result": "file text",
                        "read": {
                            "path": "/repo/src/app.py",
                            "start_line": 120,
                            "end_line": 180,
                            "bytes": 512,
                            "sha256": "ab12cd34" + "0" * 56,
                        },
                    },
                ),
            ]
            events[2].parent_id = events[1].event_id
            for item in events:
                store.append_event("rev-1", item)
            review = build_session_review(store, "rev-1")
            tool_item = next(it for it in review["items"] if it["event_type"] == "tool_result")
            self.assertEqual(tool_item["summary"], "read /repo/src/app.py L120-180 sha256:ab12cd34")

            sess = _Session("rev-1", "branch", meta, events, "claude", None)
            finding = assess_scope([sess])
            self.assertEqual(
                finding.facts["reads"],
                ["read src/app.py L120-180 sha256:ab12cd34"],
            )
            report = ReviewReport(
                branch="feat",
                sessions=[],
                refused=[],
                findings=(finding,),
                threshold=Threshold(),
            )
            buf = io.StringIO()
            format_text(report, buf)
            self.assertIn("Read context: read src/app.py L120-180 sha256:ab12cd34", buf.getvalue())
            self.assertIn(
                "Read context: `read src/app.py L120-180 sha256:ab12cd34`",
                render_markdown(report),
            )



class TestContentDigests(unittest.TestCase):
    """The hex-token redactor never sees the digests a hook computed."""

    READ = "a" * 64
    OUTPUT = "b" * 64

    def test_read_and_output_digests_survive_redaction(self):
        data = {"tool_name": "Read", "result": "x", "read": {"path": "a.py", "sha256": self.READ},
                "output_chars": 4000, "output_sha256": self.OUTPUT}
        clean, saved = pop_content_digests(EventType.TOOL_RESULT, data)
        self.assertNotIn("sha256", clean["read"])
        self.assertNotIn("output_sha256", clean)
        self.assertEqual(data["read"]["sha256"], self.READ)  # the input is not changed
        restored = restore_content_digests(redact_data(clean), saved)
        self.assertEqual(restored["read"]["sha256"], self.READ)
        self.assertEqual(restored["output_sha256"], self.OUTPUT)
        self.assertEqual(restored["output_chars"], 4000)

    def test_an_error_keeps_its_output_digest(self):
        data = {"tool_name": "Bash", "error": "x", "output_sha256": self.OUTPUT}
        clean, saved = pop_content_digests(EventType.ERROR, data)
        self.assertEqual(restore_content_digests(redact_data(clean), saved)["output_sha256"], self.OUTPUT)
        # An error has no read metadata to keep.
        data = {"error": "x", "read": {"sha256": self.READ}}
        self.assertEqual(pop_content_digests(EventType.ERROR, data), (data, None))

    def test_other_values_and_events_are_redacted_as_usual(self):
        for event_type, data in (
            (EventType.TOOL_CALL, {"output_sha256": self.OUTPUT}),
            (EventType.TOOL_RESULT, {"output_sha256": "B" * 64}),
            (EventType.TOOL_RESULT, {"output_sha256": "b" * 63}),
            (EventType.TOOL_RESULT, {"output_sha256": ["b" * 64]}),
            (EventType.TOOL_RESULT, {"nested": {"output_sha256": self.OUTPUT}}),
        ):
            with self.subTest(event_type=event_type, data=str(data)[:40]):
                self.assertEqual(pop_content_digests(event_type, data), (data, None))
        self.assertEqual(restore_content_digests(["x"], (None, self.OUTPUT, None)), ["x"])

    def test_code_state_ids_survive_and_other_values_do_not(self):
        sha1, sha256 = "a" * 40, "b" * 64
        for event_type in (EventType.TOOL_CALL, EventType.TOOL_RESULT, EventType.ERROR):
            with self.subTest(event_type=event_type):
                state = {
                    "version": 1, "base": sha1, "tree": sha256, "other": sha1,
                    "files": [{"path": "a.py", "deleted": True}, {"path": f"x/{sha1}", "mode": "100644", "blob": sha1}],
                }
                data = {"tool_name": "Bash", "code_state": state}
                original = json.dumps(data)
                clean, saved = pop_content_digests(event_type, data)
                self.assertEqual(json.dumps(data), original)  # the input is not changed
                kept = restore_content_digests(redact_data(clean), saved)["code_state"]
                self.assertEqual((kept["base"], kept["tree"], kept["files"][1]["blob"]), (sha1, sha256, sha1))
                self.assertEqual(kept["files"][0], {"path": "a.py", "deleted": True})
                self.assertNotIn(sha1, kept["other"] + kept["files"][1]["path"])

    def test_only_full_length_ids_under_code_state_are_kept(self):
        for event_type, data in (
            (EventType.TOOL_CALL, {"code_state": {"base": "A" * 40, "tree": "a" * 41}}),
            (EventType.TOOL_CALL, {"code_state": {"files": [{"blob": "a" * 63}, "a" * 40, {"blob": ["a" * 40]}]}}),
            (EventType.TOOL_CALL, {"arguments": {"code_state": {"tree": "a" * 40}}}),
            (EventType.TOOL_CALL, {"code_state": "a" * 40}),
            (EventType.USER_PROMPT, {"code_state": {"tree": "a" * 40}}),
        ):
            with self.subTest(event_type=event_type, data=str(data)[:60]):
                self.assertEqual(pop_content_digests(event_type, data), (data, None))


if __name__ == "__main__":
    unittest.main()
