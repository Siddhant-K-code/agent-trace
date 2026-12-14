"""Tests for the local MCP feedback log (agent-strace mcp --feedback, mcp feedback)."""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from agent_trace import cli
from agent_trace.mcp_feedback import (
    FEEDBACK_FILE,
    ISSUE_URL_MAX,
    FeedbackLog,
    build_entry,
    format_entries,
    read_entries,
)

try:
    import _escapes
    import _no_telemetry  # noqa: F401
except ImportError:
    from tests import _escapes
    from tests import _no_telemetry  # noqa: F401

TOKEN = "ghp_" + "b" * 36


def _temp_dir(case: unittest.TestCase) -> Path:
    root = Path(tempfile.mkdtemp(prefix="mcp-feedback-"))
    case.addCleanup(shutil.rmtree, root, True)
    return root


def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "argv", ["agent-strace", *argv]), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli.main()
            code = 0
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


class TestFeedbackLog(unittest.TestCase):
    def setUp(self):
        self.root = _temp_dir(self)
        self.trace_dir = self.root / "traces"

    def test_first_write_creates_the_directory_and_gitignore(self):
        log = FeedbackLog(self.trace_dir)
        self.assertFalse(self.trace_dir.exists())
        self.assertTrue(log.append({"tool": "a"}))
        self.assertTrue(log.append({"tool": "b"}))
        self.assertEqual(sorted(p.name for p in self.trace_dir.iterdir()), [".gitignore", FEEDBACK_FILE])
        self.assertEqual((self.trace_dir / FEEDBACK_FILE).read_bytes(), b'{"tool": "a"}\n{"tool": "b"}\n')

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_file_is_private(self):
        FeedbackLog(self.trace_dir).append({"tool": "a"})
        self.assertEqual((self.trace_dir / FEEDBACK_FILE).stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "needs O_NOFOLLOW")
    def test_symlinked_file_is_refused(self):
        target = self.root / "elsewhere"
        target.write_text("kept\n")
        self.trace_dir.mkdir()
        (self.trace_dir / FEEDBACK_FILE).symlink_to(target)
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            self.assertFalse(FeedbackLog(self.trace_dir).append({"tool": "a"}))
        self.assertEqual(target.read_text(), "kept\n")
        self.assertIn("cannot write", stderr.getvalue())

    def test_write_failure_stops_the_log_and_says_so_once(self):
        (self.trace_dir / FEEDBACK_FILE).mkdir(parents=True)
        log = FeedbackLog(self.trace_dir)
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            self.assertFalse(log.append({"tool": "a"}))
            self.assertFalse(log.append({"tool": "b"}))
        self.assertEqual(stderr.getvalue().count("\n"), 1)
        self.assertTrue(stderr.getvalue().startswith("agent-strace mcp: cannot write "))
        self.assertTrue(log.stopped)

    def test_full_file_keeps_its_existing_lines(self):
        log = FeedbackLog(self.trace_dir, max_bytes=40)
        with patch("sys.stderr", io.StringIO()):
            self.assertTrue(log.append({"tool": "a"}))
            self.assertFalse(log.append({"tool": "b" * 30}))
            self.assertFalse(log.append({"tool": "c"}))
        self.assertEqual(read_entries(self.trace_dir / FEEDBACK_FILE), ([{"tool": "a"}], 0))


class TestBuildEntry(unittest.TestCase):
    def test_only_fields_that_were_given(self):
        entry = build_entry("health", is_error=False)
        self.assertEqual(set(entry), {"time", "tool", "is_error"})
        self.assertRegex(entry["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_redaction_runs_before_the_cap(self):
        entry = build_entry("x", is_error=False, intent="word " * 99 + TOKEN)
        self.assertNotIn("ghp_", entry["intent"])
        self.assertEqual(entry["truncated"], ["intent"])

    def test_arguments_too_deep_to_redact_are_dropped(self):
        deep: dict = {}
        for _ in range(sys.getrecursionlimit() * 2):
            deep = {"a": deep}
        entry = build_entry("send_feedback", is_error=False, feedback="x",
                            context={"tool": "search_events", "arguments": deep})
        self.assertEqual(entry["context"], {"tool": "search_events", "arguments": None})
        self.assertEqual(entry["truncated"], ["context.arguments"])


class TestMcpFeedbackCommand(unittest.TestCase):
    def setUp(self):
        self.trace_dir = _temp_dir(self)
        self.path = self.trace_dir / FEEDBACK_FILE

    def _write(self, *entries):
        with self.path.open("a", encoding="utf-8") as handle:
            for entry in entries:
                handle.write((entry if isinstance(entry, str) else json.dumps(entry)) + "\n")

    def _feedback(self, *args):
        return _run("--trace-dir", str(self.trace_dir), "mcp", "feedback", *args)

    def test_telemetry_reports_reading_the_log_apart_from_a_server_run(self):
        parser = cli.build_parser()
        for argv, subcommand in (
            (["mcp", "feedback"], "feedback"),
            (["mcp", "feedback", "--issue-url", "1"], "feedback"),
            (["mcp"], None),
            (["mcp", "--feedback"], None),
        ):
            with self.subTest(argv=argv):
                properties = cli._telemetry_command_properties(parser.parse_args(argv))
                self.assertEqual(properties["command"], "mcp")
                self.assertEqual(properties.get("subcommand"), subcommand)

    def test_no_file_says_how_to_start(self):
        code, out, err = self._feedback()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("No MCP feedback in", out)
        self.assertIn("agent-strace mcp --feedback", out)
        self.assertFalse(self.path.exists())

    def test_text_lists_newest_first(self):
        self._write(
            {"time": "2026-01-01T00:00:00Z", "tool": "list_sessions", "is_error": False, "intent": "find it"},
            "not json",
            "[1, 2]",
            {"time": "2026-01-02T00:00:00Z", "tool": "send_feedback", "is_error": False,
             "feedback": "search_events  needs\na text filter",
             "context": {"tool": "search_events", "arguments": {"query": "x"}}},
            {"time": "2026-01-03T00:00:00Z", "tool": "health", "is_error": True},
        )
        code, out, err = self._feedback()
        self.assertEqual(code, 0)
        self.assertIn("skipped 2 unreadable line(s)", err)
        self.assertIn(
            "  1  2026-01-03T00:00:00Z  health  error\n"
            "  2  2026-01-02T00:00:00Z  send_feedback\n"
            "     Feedback: search_events needs a text filter\n"
            '     About: search_events {"query": "x"}\n'
            "  3  2026-01-01T00:00:00Z  list_sessions\n"
            "     Intent: find it\n",
            out,
        )
        self.assertIn("--issue-url N", out)

    def test_recorded_text_shows_as_text(self):
        def render(value):
            out = io.StringIO()
            format_entries([{"time": "t", "tool": "send_feedback", "is_error": False,
                             "feedback": value, "intent": value,
                             "context": {"tool": value, "arguments": {"q": value}}}], self.path, out=out)
            return out.getvalue()

        plain = render("plain")
        output = render(_escapes.PAYLOAD)
        for line in output.split("\n"):
            self.assertTrue(line.isprintable(), ascii(line))
        self.assertEqual(output.count("\n"), plain.count("\n"))
        self.assertIn(f"Feedback: {_escapes.PAYLOAD_FREE}\n", output)
        self.assertIn(f"Intent: {_escapes.PAYLOAD_FREE}\n", output)
        self.assertIn(_escapes.SPACES_SHOWN, render(_escapes.SPACES))

    def test_json_numbers_entries_newest_first(self):
        first = {"time": "a", "tool": "health", "is_error": False}
        second = {"time": "b", "tool": "skills", "is_error": True, "number": 99}
        self._write(first, second)
        code, out, _ = self._feedback("--format", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [
            {"number": 1, "time": "b", "tool": "skills", "is_error": True},
            {"number": 2, **first},
        ])

    def test_issue_url_prefills_the_feature_request_form(self):
        self._write({
            "time": "2026-01-02T00:00:00Z", "tool": "send_feedback", "is_error": False,
            "feedback": f"search_events needs a text filter {TOKEN}",
            "context": {"tool": "search_events", "arguments": {"query": TOKEN}},
            "intent": "report a gap",
        })
        code, out, err = self._feedback("--issue-url", "1")
        self.assertEqual((code, err), (0, ""))
        url = out.strip()
        self.assertEqual(out.count("\n"), 1)
        parts = urlsplit(url)
        self.assertEqual(f"{parts.scheme}://{parts.netloc}{parts.path}",
                         "https://github.com/Siddhant-K-code/agent-trace/issues/new")
        self.assertNotIn(" ", url)
        self.assertNotIn("\n", url)
        query = parse_qs(parts.query)
        self.assertEqual(set(query), {"template", "title", "problem"})
        self.assertEqual(query["template"], ["feature_request.yml"])
        self.assertTrue(query["title"][0].startswith("[Feature]: MCP feedback: search_events needs"))
        body = query["problem"][0]
        self.assertIn("**Feedback**\n\nsearch_events needs a text filter", body)
        self.assertIn("Tool: `search_events`", body)
        self.assertIn("```json\n{\n  \"query\":", body)
        self.assertIn("**Intent:** report a gap", body)
        self.assertNotIn("ghp_", url)
        self.assertNotIn("ghp_", body)

    def test_issue_url_redacts_an_edited_file_again(self):
        deep: dict = {}
        for _ in range(sys.getrecursionlimit() * 2):
            deep = {"a": deep}
        self._write(
            {"time": "t", "tool": "send_feedback", "is_error": False, "feedback": "f",
             "context": {"arguments": {"password": "hunter2-plain"}}},
        )
        code, out, _ = self._feedback("--issue-url", "1")
        self.assertEqual(code, 0)
        self.assertNotIn("hunter2", parse_qs(urlsplit(out.strip()).query)["problem"][0])
        out = io.StringIO()
        format_entries([{"tool": "send_feedback", "context": {"arguments": deep}}], self.path, out=out)
        self.assertIn("About: (not shown: nested too deeply)", out.getvalue())

    def test_issue_url_fits_a_long_entry(self):
        self._write({
            "time": "t", "tool": "send_feedback", "is_error": False, "feedback": "short",
            "context": {"tool": "search_events", "arguments": "word " * 2000},
        })
        code, out, _ = self._feedback("--issue-url", "1")
        self.assertEqual(code, 0)
        url = out.strip()
        self.assertLessEqual(len(url), ISSUE_URL_MAX)
        self.assertGreater(len(url), ISSUE_URL_MAX - 100)
        body = parse_qs(urlsplit(url).query)["problem"][0]
        self.assertTrue(body.endswith("shows the whole entry.)"))
        self.assertEqual(body.count("```") % 2, 0)

    def test_issue_url_out_of_range_exits_1(self):
        self._write({"time": "t", "tool": "health", "is_error": False})
        for number in ("0", "2", "-1"):
            with self.subTest(number=number):
                code, out, err = self._feedback("--issue-url", number)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(f"no entry {number}", err)


if __name__ == "__main__":
    unittest.main()
