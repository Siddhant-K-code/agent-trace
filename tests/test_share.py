"""Tests for HTML share generation and postmortem analysis."""

import argparse
import contextlib
import dataclasses
import io
import json
import os
import re
import socket
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from html import escape as html_escape
from pathlib import Path
from unittest import mock

from agent_trace.annotate import Annotation, add_annotation
from agent_trace.cli import _telemetry_command_properties, build_parser, main
from agent_trace.disclosure import (
    DisclosurePreview,
    NonObjectEventDataError,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.evidence_packet import build_evidence_packet
from agent_trace.store import TraceStore
from agent_trace.share import (
    _DISCLOSURE_TEXT_ROWS,
    build_share_disclosure_preview,
    cmd_share,
    render_html,
    _esc,
    _render_subagent_tree_html,
)
from agent_trace.html_view import build_view, event_summary as _event_summary
from agent_trace.subagent import AggregatedStats, SessionNode
from agent_trace.postmortem import (
    analyze_session,
    format_postmortem,
    render_postmortem_html,
    _load_agents_md,
    _detect_agents_md_violations,
    _find_root_cause,
    _build_timeline,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_event(event_type: EventType, ts: float, session_id: str = "s1", **data) -> TraceEvent:
    return TraceEvent(event_type=event_type, timestamp=ts, session_id=session_id, data=data)


def _make_store(events: list[TraceEvent], session_id: str = "s1") -> tuple[TraceStore, tempfile.TemporaryDirectory]:
    tmp = tempfile.TemporaryDirectory()
    store = TraceStore(tmp.name)
    meta = SessionMeta(
        session_id=session_id,
        started_at=events[0].timestamp if events else 0.0,
        total_duration_ms=(events[-1].timestamp - events[0].timestamp) * 1000 if len(events) > 1 else 0,
    )
    store.create_session(meta)
    for e in events:
        store.append_event(session_id, e)
    store.update_meta(meta)
    return store, tmp


def _basic_events(session_id: str = "s1") -> list[TraceEvent]:
    return [
        _make_event(EventType.SESSION_START, 0.0, session_id),
        _make_event(EventType.USER_PROMPT, 1.0, session_id, prompt="run the tests"),
        _make_event(EventType.TOOL_CALL, 2.0, session_id,
                    tool_name="Bash", arguments={"command": "pytest"}),
        _make_event(EventType.TOOL_RESULT, 3.0, session_id, result="5 passed"),
        _make_event(EventType.ASSISTANT_RESPONSE, 4.0, session_id, text="All tests passed."),
        _make_event(EventType.SESSION_END, 5.0, session_id, exit_code=0),
    ]


def _failed_events(session_id: str = "s1") -> list[TraceEvent]:
    return [
        _make_event(EventType.SESSION_START, 0.0, session_id),
        _make_event(EventType.USER_PROMPT, 1.0, session_id, prompt="install deps"),
        _make_event(EventType.TOOL_CALL, 2.0, session_id,
                    tool_name="Bash", arguments={"command": "pip install psycopg2"}),
        _make_event(EventType.ERROR, 3.0, session_id, message="missing libpq-dev"),
        _make_event(EventType.TOOL_CALL, 4.0, session_id,
                    tool_name="Bash", arguments={"command": "pip install psycopg2"}),
        _make_event(EventType.ERROR, 5.0, session_id, message="missing libpq-dev"),
        _make_event(EventType.SESSION_END, 6.0, session_id, exit_code=1),
    ]


# Markup that ends the element and runs script if it goes into the page raw.
HTML_PAYLOAD = "</td><script>alert(1)</script><img src=x onerror=alert(1)>"


def _tree(errors=3, depth=1, tool_calls=5, session_count=2, total_tool_calls=7, total_errors=1):
    """A root with one child, and totals set apart from the nodes."""
    root = SessionNode(meta=SessionMeta(session_id="root", tool_calls=2), events=[])
    root.children.append(SessionNode(
        meta=SessionMeta(session_id="child", parent_session_id="root", depth=depth,
                         tool_calls=tool_calls, errors=errors),
        events=[],
    ))
    stats = AggregatedStats(session_count=session_count, tool_calls=total_tool_calls,
                            errors=total_errors)
    return root, stats


# (label, build): build(value) returns a tree and its totals with value in the
# place the label names.
SUBAGENT_TREE_CASES = [
    ("total sessions", lambda v: _tree(session_count=v)),
    ("total tool calls", lambda v: _tree(total_tool_calls=v)),
    ("total errors", lambda v: _tree(total_errors=v)),
]

# (label, build): as above, for a value from a session's meta.json, which
# can hold any JSON value there.
SUBAGENT_TREE_NODE_CASES = [
    ("node errors", lambda v: _tree(errors=v)),
    ("node depth", lambda v: _tree(depth=v)),
    ("node tool calls", lambda v: _tree(tool_calls=v)),
]


# ---------------------------------------------------------------------------
# share.py tests
# ---------------------------------------------------------------------------

class TestEscaping(unittest.TestCase):
    def test_esc_html_entities(self):
        self.assertEqual(_esc("<script>"), "&lt;script&gt;")
        self.assertEqual(_esc('"hello"'), "&quot;hello&quot;")
        self.assertEqual(_esc("a & b"), "a &amp; b")

    def test_each_subagent_tree_value_is_escaped(self):
        for label, build in SUBAGENT_TREE_CASES:
            with self.subTest(label):
                section = _render_subagent_tree_html(*build(HTML_PAYLOAD))
                self.assertNotIn(HTML_PAYLOAD, section)
                self.assertIn(html_escape(HTML_PAYLOAD), section)

    def test_each_subagent_tree_node_value_that_is_not_a_count_shows_as_zero(self):
        for label, build in SUBAGENT_TREE_NODE_CASES:
            with self.subTest(label):
                self.assertEqual(
                    _render_subagent_tree_html(*build(HTML_PAYLOAD)),
                    _render_subagent_tree_html(*build(0)),
                )

    def test_subagent_tree_numbers_render_as_before(self):
        section = _render_subagent_tree_html(*_tree())
        for text in ("depth 1", "/ 5 tools", ">3 errors<", "2 sessions", "7 tool calls in all",
                     ">1 errors<"):
            with self.subTest(text):
                self.assertIn(text, section)


class TestEventSummary(unittest.TestCase):
    def test_tool_call_bash(self):
        e = _make_event(EventType.TOOL_CALL, 0.0,
                        tool_name="Bash", arguments={"command": "ls -la"})
        summary = _event_summary(e)
        self.assertIn("ls -la", summary)

    def test_tool_call_read(self):
        e = _make_event(EventType.TOOL_CALL, 0.0,
                        tool_name="Read", arguments={"file_path": "src/main.py"})
        summary = _event_summary(e)
        self.assertIn("src/main.py", summary)

    def test_user_prompt(self):
        e = _make_event(EventType.USER_PROMPT, 0.0, prompt="fix the bug")
        self.assertIn("fix the bug", _event_summary(e))

    def test_error_event(self):
        e = _make_event(EventType.ERROR, 0.0, message="something went wrong")
        self.assertIn("something went wrong", _event_summary(e))

    def test_session_end(self):
        e = _make_event(EventType.SESSION_END, 0.0, exit_code=0)
        self.assertIn("exit=0", _event_summary(e))


class TestRenderHtml(unittest.TestCase):
    def setUp(self):
        events = _basic_events("html1")
        self.store, self.tmp = _make_store(events, "html1")

    def tearDown(self):
        self.tmp.cleanup()

    def test_returns_string(self):
        html = render_html(self.store, "html1")
        self.assertIsInstance(html, str)

    def test_valid_html_structure(self):
        html = render_html(self.store, "html1")
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("<html", html)
        self.assertIn("</html>", html)
        self.assertIn("<head>", html)
        self.assertIn("</head>", html)
        self.assertIn("<body>", html)
        self.assertIn("</body>", html)

    def test_no_external_urls(self):
        html = render_html(self.store, "html1")
        # Should not reference any CDN or external resource
        self.assertNotIn("cdn.jsdelivr.net", html)
        self.assertNotIn("unpkg.com", html)
        self.assertNotIn("googleapis.com", html)
        self.assertNotIn('src="http', html)
        self.assertNotIn('href="http', html)

    def test_session_id_in_output(self):
        html = render_html(self.store, "html1")
        self.assertIn("html1", html)

    def test_css_inlined(self):
        html = render_html(self.store, "html1")
        self.assertIn("<style>", html)

    def test_js_inlined(self):
        html = render_html(self.store, "html1")
        self.assertIn("<script>", html)

    def test_turns_and_trace_present(self):
        html = render_html(self.store, "html1")
        self.assertIn("The session, at a glance.", html)
        self.assertIn('<ol class="tree" id="tree">', html)
        self.assertIn('<section class="panel" id="p-s', html)

    def test_unknown_tool_outcome_survives_minimization_and_is_not_a_pass(self):
        events = _basic_events()
        events[3].parent_id = events[2].event_id
        events[3].data = {"result": "PRIVATE-OUTPUT TestError: expected exit code 0\nFAILED (failures=1)"}
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        packet = build_evidence_packet(store, "s1")
        self.assertEqual(packet.events[3].data["outcome"], "unknown")
        self.assertFalse(packet.events[3].data["recovered"])
        for content in (False, True):
            html = render_html(store, "s1", include_content=content)
            self.assertIn("Exit status not recorded", html)
            self.assertIn("Outcome not recorded for 1 step.", html)
            self.assertIn('<li class="pill pill-line">No failures recorded</li>', html)
            self.assertIn("<dt>Status</dt><dd>UNKNOWN</dd>", html)
            self.assertNotIn("Succeeded", html)
            self.assertEqual("PRIVATE-OUTPUT" in html, content)

    def test_all_skipped_step_shows_the_command_status_without_a_green_pass(self):
        events = _basic_events()
        events[3].parent_id = events[2].event_id
        events[3].data = {"result": "PRIVATE-OUTPUT\n1 skipped in 0.1s", "exit_code": 0}
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        packet = build_evidence_packet(store, "s1")
        self.assertEqual(packet.events[3].data["skipped_tests"], {"pytest": 1})
        self.assertEqual(packet.events[3].data["outcome"], "unknown")
        for content in (False, True):
            html = render_html(store, "s1", include_content=content)
            self.assertIn("Command exited 0", html)
            self.assertIn("pytest: 1 skip reported, no pass confirmed", html)
            self.assertIn("<dt>Status</dt><dd>UNKNOWN</dd>", html)
            self.assertNotIn('pill-green">No failures', html)
            self.assertNotIn("Succeeded", html)
            self.assertNotIn("Exit status not recorded", html)
            self.assertEqual("PRIVATE-OUTPUT" in html, content)

    def test_skipped_hook_status_survives_minimization(self):
        events = _basic_events()
        events[3].parent_id = events[2].event_id
        events[3].data = {"result": json.dumps({"stdout": "1 skipped in 0.1s", "exit_code": 0})}
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        self.assertIn("Command exited 0", render_html(store, "s1"))

    def test_conflicting_error_has_an_unknown_outcome_in_both_modes(self):
        events = _basic_events()
        events[3].parent_id = events[2].event_id
        events[3].event_type = EventType.ERROR
        events[3].data = {"error": "exit_code: 0"}
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        packet = build_evidence_packet(store, "s1")
        self.assertEqual(packet.events[3].data["outcome"], "unknown")
        self.assertFalse(packet.events[3].data["failure"])
        self.assertEqual(packet.behavior.failure_event_count, 1)
        for content in (False, True):
            html = render_html(store, "s1", include_content=content)
            self.assertIn("Conflicting exit status", html)
            self.assertIn("<dt>Status</dt><dd>UNKNOWN</dd>", html)
            self.assertNotIn("Succeeded", html)
            self.assertNotIn("still failing", html)

    def test_conflicting_tool_ids_stay_unpaired_after_minimization(self):
        for kind in (EventType.TOOL_RESULT, EventType.ERROR):
            events = _basic_events()
            events[2].data.update(tool_use_id="A", operation_ref="same")
            events[3].parent_id = events[2].event_id
            events[3].event_type = kind
            events[3].data = {"tool_use_id": "B", "operation_ref": "same", "exit_code": 1}
            store, tmp = _make_store(events)
            self.addCleanup(tmp.cleanup)
            packet = build_evidence_packet(store, "s1")
            self.assertEqual(packet.events[3].parent_id, "")
            for content in (False, True):
                html = render_html(store, "s1", include_content=content)
                self.assertIn("<dt>Status</dt><dd>FAILED</dd>", html)
                self.assertIn("No result recorded", html)
                self.assertNotIn("No failures", html)

    def test_minimization_retains_non_tool_error_parent(self):
        events = _basic_events()
        events[2].event_type = EventType.LLM_REQUEST
        events[3].parent_id = events[2].event_id
        events[3].event_type = EventType.ERROR
        events[3].data = {"tool_name": "Bash", "exit_code": 0, "error": "model failed"}
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        packet = build_evidence_packet(store, "s1")
        self.assertEqual(packet.events[3].parent_id, packet.events[2].event_id)
        self.assertTrue(packet.events[3].data["failure"])
        self.assertEqual(packet.events[3].data["outcome"], "failed")
        for content in (False, True):
            html = render_html(store, "s1", include_content=content)
            self.assertIn("<dt>Status</dt><dd>FAILED</dd>", html)
            self.assertNotIn("No failures", html)

    def test_overlapping_calls_with_only_tool_ids_keep_their_own_results(self):
        events = _basic_events()
        second = _make_event(EventType.TOOL_CALL, 2.1, **events[2].data, tool_use_id="B")
        events[2].data["tool_use_id"] = "A"
        events[3].data = {"tool_use_id": "A", "exit_code": 1}
        events.insert(3, second)
        events.insert(5, _make_event(EventType.TOOL_RESULT, 3.1, tool_use_id="B", exit_code=0))
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        for content in (False, True):
            packet = build_evidence_packet(store, "s1", include_content=content)
            view = build_view(packet.events, content=content, behavior=packet.behavior)
            self.assertEqual([(s.events, s.outcome, s.recovered) for s in view.steps if s.call],
                             [((2, 4), "failed", True), ((3, 5), "succeeded", False)])

    def test_minimized_packet_uses_the_outcome_before_removing_error_flags(self):
        events = _basic_events()
        events[3].parent_id = events[2].event_id
        events[3].data = {"is_error": True, "exit_code": 0}
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        packet = build_evidence_packet(store, "s1")
        self.assertNotIn("is_error", packet.events[3].data)
        self.assertEqual(packet.events[3].data["outcome"], "unknown")
        html = render_html(store, "s1", packet=packet)
        self.assertIn("Conflicting exit status", html)
        self.assertNotIn("Succeeded", html)

    def test_minimization_drops_free_text_in_status_fields(self):
        events = _basic_events()
        events[3].parent_id = events[2].event_id
        events[3].data = {"success": "PRIVATE-SUCCESS", "ok": "PRIVATE-OK", "exit_code": "PRIVATE-EXIT"}
        events[-1].data = {"success": "PRIVATE-END", "exit_code": "PRIVATE-CODE"}
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        packet = build_evidence_packet(store, "s1")
        self.assertEqual(packet.events[3].data["outcome"], "unknown")
        self.assertNotIn("PRIVATE-", render_html(store, "s1", packet=packet))

    def test_unpaired_error_result_is_never_shown_as_a_success(self):
        events = _basic_events()
        events[3].data = {"is_error": True}
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        for content in (False, True):
            html = render_html(store, "s1", include_content=content)
            self.assertIn("<dt>Status</dt><dd>FAILED</dd>", html)
            self.assertNotIn("No failures", html)
            self.assertNotIn("Succeeded", html)

    def test_recovery_needs_a_recorded_success_in_the_minimized_packet(self):
        for retry_status, expected in (
            ({}, "FAILED"), ({"ok": True}, "RECOVERED"),
            ({"exit_code": 0, "output": "2 skipped in 0.01s"}, "FAILED"),
        ):
            with self.subTest(status=retry_status):
                events = _basic_events()
                events[3].parent_id = events[2].event_id
                events[3].data = {"exit_code": 1}
                retry = _make_event(EventType.TOOL_CALL, 3.1, **events[2].data)
                result = _make_event(EventType.TOOL_RESULT, 3.2, **retry_status)
                result.parent_id = retry.event_id
                events[4:4] = [retry, result]
                store, tmp = _make_store(events)
                self.addCleanup(tmp.cleanup)
                packet = build_evidence_packet(store, "s1")
                self.assertEqual(packet.events[5].data["recovered"], expected == "RECOVERED")
                html = render_html(store, "s1", packet=packet)
                self.assertIn(f"<dt>Status</dt><dd>{expected}</dd>", html)
                self.assertEqual("then succeeded on a later try" in html, expected == "RECOVERED")

    def test_failed_session_shows_failed(self):
        events = _failed_events("html2")
        store2, tmp2 = _make_store(events, "html2")
        try:
            html = render_html(store2, "html2")
            self.assertIn("<dt>Status</dt><dd>FAILED</dd>", html)
            self.assertIn('<summary class="pill pill-brick">Failed', html)
            self.assertIn("What failed, and why.", html)
        finally:
            tmp2.cleanup()

    def test_postmortem_html_included_when_provided(self):
        html = render_html(
            self.store,
            "html1",
            postmortem_html="<div>POSTMORTEM</div>",
            include_content=True,
        )
        self.assertIn("POSTMORTEM", html)

    def test_string_tool_calls_in_meta_show_as_zero_in_subagent_tree(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TraceStore(tmp.name)
        for sid, parent, depth in (("root", "", 0), ("child", "root", 1)):
            store.create_session(SessionMeta(session_id=sid, parent_session_id=parent, depth=depth))
            store.append_event(sid, _make_event(EventType.SESSION_START, 0.0, sid))
            meta_path = store.base_dir / sid / "meta.json"
            meta = json.loads(meta_path.read_text())
            meta["tool_calls"] = HTML_PAYLOAD
            meta_path.write_text(json.dumps(meta))

        html = render_html(store, "root", include_content=True)

        # The section is left out without a message if rendering it raises.
        self.assertIn("<h2>Subagents.</h2>", html)
        self.assertNotIn(HTML_PAYLOAD, html)
        self.assertNotIn(html_escape(HTML_PAYLOAD), html)
        self.assertIn("/ 0 tools", html)


class TestPacketCost(unittest.TestCase):
    def _html(self, events: list[TraceEvent]) -> str:
        store, tmp = _make_store(events, "cost1")
        self.addCleanup(tmp.cleanup)
        return render_html(store, "cost1")

    def test_cost_not_captured_without_model_or_token_usage(self):
        html = self._html(_basic_events("cost1"))
        self.assertIn("<dt>Est. cost</dt><dd>not captured</dd>", html)
        self.assertNotIn("Estimated cost, by turn.", html)
        self.assertNotRegex(html, r"\$\d+\.\d{4}")

    def test_recorded_model_shows_estimated_cost(self):
        events = _basic_events("cost1")
        events.insert(2, _make_event(
            EventType.LLM_REQUEST, 1.5, "cost1", model="claude-sonnet-4-5",
        ))
        html = self._html(events)
        self.assertIn("Estimated cost, by turn.", html)
        self.assertRegex(html, r"<dt>Est\. cost</dt><dd>\$\d+\.\d{4}</dd>")


_SENTINELS = (
    "sentinel-prompt-41f7",
    "sentinel-command-8c2e",
    "/sentinel/dir-5d90/file.py",
    "sentinel-result-b3a1",
    "sentinel-response-06cd",
    "sentinel-label-7e44",
    "sentinel-note-2f58",
)


def _sentinel_events(session_id: str) -> list[TraceEvent]:
    return [
        _make_event(EventType.SESSION_START, 0.0, session_id),
        _make_event(EventType.USER_PROMPT, 1.0, session_id, prompt="sentinel-prompt-41f7"),
        _make_event(EventType.TOOL_CALL, 2.0, session_id,
                    tool_name="Bash", arguments={"command": "sentinel-command-8c2e"}),
        _make_event(EventType.TOOL_RESULT, 3.0, session_id, result="sentinel-result-b3a1"),
        _make_event(EventType.FILE_READ, 4.0, session_id, path="/sentinel/dir-5d90/file.py"),
        _make_event(EventType.ASSISTANT_RESPONSE, 5.0, session_id, text="sentinel-response-06cd"),
        _make_event(EventType.SESSION_END, 6.0, session_id, exit_code=0),
    ]


def _tree_snapshot(root: Path) -> dict[str, tuple[int, bytes] | None]:
    """Map every path under *root* to its file mtime and bytes (None for directories)."""
    return {
        str(path.relative_to(root)): (
            (path.stat().st_mtime_ns, path.read_bytes()) if path.is_file() else None
        )
        for path in root.rglob("*")
    }


@contextlib.contextmanager
def _deny_network():
    def fail(*args, **kwargs):
        raise AssertionError("share --dry-run must not use the network")

    with mock.patch.object(socket.socket, "connect", fail), \
            mock.patch.object(socket.socket, "connect_ex", fail), \
            mock.patch("socket.create_connection", fail), \
            mock.patch("urllib.request.urlopen", fail):
        yield


class TestShareDryRun(unittest.TestCase):
    session_id = "dryrun0123456789"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.trace_dir = str(self.root / "traces")
        self.workdir = self.root / "work"
        self.workdir.mkdir()

        self.store = TraceStore(self.trace_dir)
        meta = SessionMeta(session_id=self.session_id, started_at=0.0, total_duration_ms=6000)
        self.store.create_session(meta)
        for event in _sentinel_events(self.session_id):
            self.store.append_event(self.session_id, event)
        self.store.update_meta(meta)
        add_annotation(self.store, self.session_id,
                       Annotation(
                           label="sentinel-label-7e44",
                           note="sentinel-note-2f58",
                           shareable=True,
                       ))
        add_annotation(self.store, self.session_id, Annotation(label="decision"))

        # Default share output lands in the working directory, which is inside the snapshot root.
        old_cwd = os.getcwd()
        os.chdir(self.workdir)
        self.addCleanup(os.chdir, old_cwd)

    def _run(self, *argv: str) -> tuple[int, str, str]:
        args = build_parser().parse_args(["--trace-dir", self.trace_dir, "share", *argv])
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cmd_share(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_parser_flags(self):
        args = build_parser().parse_args(["share"])
        self.assertFalse(args.dry_run)
        self.assertIsNone(args.format)
        self.assertFalse(args.include_content)
        args = build_parser().parse_args(["share", "abc", "--dry-run", "--format", "json"])
        self.assertTrue(args.dry_run)
        self.assertEqual(args.format, "json")
        args = build_parser().parse_args(["share", "abc", "--include-content"])
        self.assertTrue(args.include_content)

    def test_text_preview_reports_minimized_counts(self):
        code, out, err = self._run(self.session_id[:8], "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("no HTML written or opened", out)
        self.assertIn(f"Session: {self.session_id}\n", out)
        self.assertIn("Mode: minimized", out)
        expected = {
            "events": 7,
            "prompts": 1,
            "responses": 1,
            "tool inputs": 1,
            "tool results": 1,
            "command-bearing events": 1,
            "path-bearing events": 1,
            "included annotations": 1,
            "source annotations": 2,
            "omitted annotations": 1,
            "content-rich events": 5,
            "minimized content-rich events": 5,
            "redacted events": 0,
            "unredacted content-rich events": 5,
            "sensitive-field warnings": 1,
            "anonymization actions": 0,
        }
        for label, count in expected.items():
            self.assertRegex(out, rf"(?m)^  {re.escape(label)}:\s+{count}$")

    def test_json_preview_matches_disclosure_core(self):
        code, out, err = self._run(self.session_id, "--dry-run", "--format", "json")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        expected = build_share_disclosure_preview(
            self.store,
            self.session_id,
        ).to_dict()
        payload = json.loads(out)
        self.assertEqual(payload, {"session_id": self.session_id, **expected})
        self.assertEqual(payload["mode"], "minimized")

    def test_text_rows_cover_every_count_field(self):
        keys = [key for _label, key in _DISCLOSURE_TEXT_ROWS]
        labels = [label for label, _key in _DISCLOSURE_TEXT_ROWS]
        fields = {
            field.name
            for field in dataclasses.fields(DisclosurePreview)
            if field.type in (int, "int")
        }
        self.assertEqual(set(keys), fields - {"schema_version"})
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len(labels), len(set(labels)))

    def test_mcp_proxy_launch_command_is_counted(self):
        session_id = "mcpproxy01234567"
        self.store.create_session(SessionMeta(session_id=session_id, started_at=0.0))
        # Same shape as the MCP stdio proxy's session_start event (proxy.py).
        self.store.append_event(session_id, _make_event(
            EventType.SESSION_START, 0.0, session_id,
            command=["npx", "-y", "server-fs", "/sentinel/mcp-repo-9a1c",
                     "--token=sentinel-token-3d7b"],
        ))
        self.store.append_event(session_id, _make_event(
            EventType.TOOL_CALL, 1.0, session_id, tool_name="list_files", arguments={"limit": 5},
        ))
        secrets = ("sentinel-token-3d7b", "/sentinel/mcp-repo-9a1c")
        html = render_html(self.store, session_id)
        for value in secrets:
            self.assertNotIn(value, html)
        full_html = render_html(self.store, session_id, include_content=True)
        self.assertIn("/sentinel/mcp-repo-9a1c", full_html)
        # Full content still goes through redaction: the option keeps its
        # name and loses its value.
        self.assertIn("--token=[REDACTED:sensitive]", full_html)
        self.assertNotIn("sentinel-token-3d7b", full_html)

        code, out, err = self._run(session_id, "--dry-run", "--format", "json")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["command_count"], 1)
        self.assertEqual(payload["tool_input_count"], 1)
        self.assertEqual(payload["path_count"], 0)
        code, text, err = self._run(session_id, "--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertRegex(text, r"(?m)^  command-bearing events:\s+1$")
        for value in secrets:
            self.assertNotIn(value, out)
            self.assertNotIn(value, text)

    def test_entry_point_tags_dry_run_in_telemetry(self):
        argv = ["agent-strace", "--trace-dir", self.trace_dir, "share", self.session_id, "--dry-run"]
        before = _tree_snapshot(self.root)
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                mock.patch("agent_trace.cli._product_telemetry.capture") as capture, \
                mock.patch("agent_trace.cli._product_telemetry.maybe_show_telemetry_notice") as notice, \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as result:
                main()
        self.assertEqual(result.exception.code, 0)
        capture.assert_called_once()
        props = capture.call_args.args[1]
        self.assertEqual(props["command"], "share")
        self.assertEqual(props["subcommand"], "dry_run")
        self.assertTrue(props["success"])
        self.assertEqual(props["exit_code"], 0)
        self.assertNotIn(self.session_id, json.dumps(props))
        notice.assert_called_once()
        self.assertIn("Mode: minimized", out.getvalue())
        self.assertEqual(_tree_snapshot(self.root), before)

    def test_only_dry_run_is_tagged_in_telemetry(self):
        cases = (
            (("share", "--dry-run"), "dry_run"),
            (("share", "abc", "--dry-run", "--format", "json", "-o", "x.html"), "dry_run"),
            (("share", "abc", "--include-content", "--dry-run"), "dry_run"),
            (("share",), None),
            (("share", "abc", "-o", "x.html", "--open", "--postmortem"), None),
            (("share", "--assignment", "-o", "x.zip"), None),
        )
        for argv, subcommand in cases:
            with self.subTest(argv=argv):
                props = _telemetry_command_properties(build_parser().parse_args(argv))
                self.assertEqual(props["command"], "share")
                self.assertEqual(props.get("subcommand"), subcommand)

    def test_latest_session_is_previewed_by_default(self):
        code, out, _ = self._run("--dry-run", "--format", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["session_id"], self.session_id)

    def test_preview_never_prints_values(self):
        html = render_html(self.store, self.session_id)
        for value in _SENTINELS[:5]:
            self.assertNotIn(value, html)
        for value in _SENTINELS[5:]:
            self.assertIn(value, html)
        full_html = render_html(self.store, self.session_id, include_content=True)
        for value in _SENTINELS:
            self.assertIn(value, full_html)
        for argv in (("--dry-run",), ("--dry-run", "--format", "json")):
            code, out, err = self._run(self.session_id, *argv)
            self.assertEqual(code, 0)
            for value in _SENTINELS:
                self.assertNotIn(value, out)
                self.assertNotIn(value, err)

    def test_dry_run_writes_opens_and_sends_nothing(self):
        target = self.root / "out.html"
        before = _tree_snapshot(self.root)
        with mock.patch("agent_trace.share.subprocess.run") as run, \
                mock.patch("agent_trace.share.os.startfile", create=True) as startfile, \
                mock.patch("agent_trace.share.render_html") as render, \
                _deny_network():
            code, out, err = self._run(
                self.session_id, "--dry-run", "-o", str(target), "--stdout", "--open"
            )
        self.assertEqual(code, 0)
        run.assert_not_called()
        startfile.assert_not_called()
        render.assert_not_called()
        self.assertFalse(target.exists())
        self.assertEqual(_tree_snapshot(self.root), before)
        self.assertNotIn("<html", out)
        self.assertIn("Mode: minimized", out)
        self.assertIn("ignores --output, --stdout, --open; no HTML was written or opened", err)

    def test_dry_run_without_output_flags_writes_nothing(self):
        before = _tree_snapshot(self.root)
        code, _, err = self._run(self.session_id, "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(_tree_snapshot(self.root), before)

    def test_assignment_with_dry_run_is_rejected_without_writing(self):
        before = _tree_snapshot(self.root)
        code, out, err = self._run(self.session_id, "--assignment", "--dry-run", "-o", "bundle.zip")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("cannot be combined with --assignment", err)
        self.assertFalse((self.workdir / "bundle.zip").exists())
        self.assertEqual(_tree_snapshot(self.root), before)

    def test_format_requires_dry_run(self):
        before = _tree_snapshot(self.root)
        for extra in ((), ("--assignment",)):
            code, out, err = self._run(self.session_id, "--format", "json", *extra)
            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.assertIn("--format requires --dry-run", err)
        self.assertEqual(_tree_snapshot(self.root), before)

    def test_postmortem_does_not_change_counts(self):
        _, plain, _ = self._run(
            self.session_id,
            "--include-content",
            "--dry-run",
            "--format",
            "json",
        )
        code, with_postmortem, err = self._run(
            self.session_id,
            "--include-content",
            "--dry-run",
            "--postmortem",
            "--format",
            "json",
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(with_postmortem), json.loads(plain))

    def test_unknown_session_is_an_error(self):
        code, out, err = self._run("nosuchsession", "--dry-run")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("Session not found: nosuchsession", err)

    def test_default_share_writes_minimized_html(self):
        code, out, err = self._run(self.session_id)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("Created privacy-minimized evidence packet:", err)
        self.assertIn("--include-content", err)
        html = (self.workdir / f"session-{self.session_id[:12]}.html").read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE html>", html)
        self.assertNotIn("sentinel-prompt-41f7", html)
        self.assertNotIn("sentinel-command-8c2e", html)
        self.assertNotIn("sentinel-result-b3a1", html)
        self.assertNotIn("sentinel-response-06cd", html)
        self.assertNotIn("/sentinel/dir-5d90/file.py", html)
        self.assertIn("sentinel-note-2f58", html)
        self.assertNotIn("[decision]", html)
        self.assertIn('"mode": "minimized"', html)

    def test_help_names_the_default_file_share_writes(self):
        parser = build_parser()
        [commands] = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        [output] = [a for a in commands.choices["share"]._actions if "--output" in a.option_strings]
        self.assertIn("default: session-<first 12 characters of the ID>.html", output.help)
        self.assertEqual(self._run(self.session_id)[0], 0)
        self.assertEqual(os.listdir(self.workdir), [f"session-{self.session_id[:12]}.html"])

    def test_include_content_restores_full_replay(self):
        code, out, err = self._run(self.session_id, "--include-content")
        self.assertEqual((code, out), (0, ""))
        self.assertIn("Created full-content evidence packet:", err)
        self.assertIn("may contain sensitive values", err)
        html = (self.workdir / f"session-{self.session_id[:12]}.html").read_text(encoding="utf-8")
        for value in _SENTINELS:
            self.assertIn(value, html)
        self.assertIn('"mode": "include_content"', html)

    def test_postmortem_requires_include_content(self):
        code, out, err = self._run(self.session_id, "--postmortem")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("--postmortem", err)
        self.assertIn("--include-content", err)


# ---------------------------------------------------------------------------
# Sessions with non-object event data
# ---------------------------------------------------------------------------

_NON_OBJECT_DATA = (
    ("array", ["sentinel-array-6b1f", {"command": "sentinel-array-command-0c3e"}]),
    ("string", "sentinel-string-93ad"),
    ("null", None),
    ("number", 42),
    ("boolean", True),
)

# Every ordinary share mode, plus --dry-run with the flags it ignores.
_SHARE_MODES = (
    ("--dry-run",),
    ("--dry-run", "--format", "json"),
    ("--dry-run", "--postmortem", "-o", "out.html", "--stdout", "--open"),
    (),
    ("-o", "out.html"),
    ("--stdout",),
    ("--open",),
    ("-o", "out.html", "--open"),
    ("--postmortem",),
    ("--postmortem", "--stdout"),
)


def _append_raw_event(trace_dir: str, session_id: str, event_type: str, ts: float, data) -> None:
    """Append one events.ndjson line directly, as a foreign writer or hand edit would."""
    line = json.dumps(
        {"event_type": event_type, "timestamp": ts, "session_id": session_id, "data": data}
    )
    with open(Path(trace_dir) / session_id / "events.ndjson", "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


class TestShareRejectsNonObjectEventData(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.trace_dir = str(self.root / "traces")
        self.workdir = self.root / "work"
        self.workdir.mkdir()
        # A refused share must leave an existing --output file as it was.
        (self.workdir / "out.html").write_text("keep me\n", encoding="utf-8")
        self.store = TraceStore(self.trace_dir)
        old_cwd = os.getcwd()
        os.chdir(self.workdir)
        self.addCleanup(os.chdir, old_cwd)

    def _make_session(self, session_id: str, data) -> None:
        """Seven valid sentinel events and an annotation, then one tool_call with *data*."""
        meta = SessionMeta(session_id=session_id, started_at=0.0, total_duration_ms=6000)
        self.store.create_session(meta)
        for event in _sentinel_events(session_id):
            self.store.append_event(session_id, event)
        self.store.update_meta(meta)
        add_annotation(self.store, session_id,
                       Annotation(label="sentinel-label-7e44", note="sentinel-note-2f58"))
        _append_raw_event(self.trace_dir, session_id, "tool_call", 7.0, data)

    def _run(self, *argv: str) -> tuple[int, str, str]:
        args = build_parser().parse_args(["--trace-dir", self.trace_dir, "share", *argv])
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cmd_share(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_every_mode_refuses_with_the_same_clean_error(self):
        for json_type, data in _NON_OBJECT_DATA:
            session_id = f"nonobject-{json_type}"
            self._make_session(session_id, data)
            expected = (
                1,
                "",
                "Error: session event data must be an object: "
                f"event 8 of 8 (tool_call) has {json_type} data\n",
            )
            results = {}
            for mode in _SHARE_MODES:
                with self.subTest(json_type=json_type, mode=mode):
                    before = _tree_snapshot(self.root)
                    with mock.patch("agent_trace.share.subprocess.run") as run, \
                            mock.patch("agent_trace.share.os.startfile", create=True) as startfile, \
                            _deny_network():
                        results[mode] = self._run(session_id, *mode)
                    # One stderr line, no traceback, no data values, nothing on stdout.
                    self.assertEqual(results[mode], expected)
                    run.assert_not_called()
                    startfile.assert_not_called()
                    self.assertEqual(_tree_snapshot(self.root), before)
            # The preview refuses exactly what share refuses.
            self.assertEqual(set(results.values()), {expected})
        self.assertEqual([path.name for path in self.workdir.iterdir()], ["out.html"])
        self.assertEqual((self.workdir / "out.html").read_text(encoding="utf-8"), "keep me\n")

    def test_error_names_first_offending_event_and_counts_the_rest(self):
        session_id = "nonobject-middle"
        meta = SessionMeta(session_id=session_id, started_at=0.0, total_duration_ms=6000)
        self.store.create_session(meta)
        events = _sentinel_events(session_id)
        for event in events[:3]:
            self.store.append_event(session_id, event)
        _append_raw_event(self.trace_dir, session_id, "tool_result", 3.5, "sentinel-string-93ad")
        for event in events[3:5]:
            self.store.append_event(session_id, event)
        _append_raw_event(self.trace_dir, session_id, "error", 5.5, ["sentinel-array-6b1f"])
        for event in events[5:]:
            self.store.append_event(session_id, event)
        self.store.update_meta(meta)
        expected = (
            1,
            "",
            "Error: session event data must be an object: event 4 of 9 (tool_result) "
            "has string data; 1 more event has non-object data\n",
        )
        for mode in (("--dry-run",), ("--dry-run", "--format", "json"), ("--stdout",), ()):
            with self.subTest(mode=mode):
                self.assertEqual(self._run(session_id, *mode), expected)
        self.assertEqual([path.name for path in self.workdir.iterdir()], ["out.html"])

    def test_latest_session_default_is_checked(self):
        self._make_session("nonobject-latest", ["sentinel-array-6b1f"])
        expected = (
            1,
            "",
            "Error: session event data must be an object: "
            "event 8 of 8 (tool_call) has array data\n",
        )
        for mode in (("--dry-run",), ()):
            with self.subTest(mode=mode):
                self.assertEqual(self._run(*mode), expected)
        self.assertEqual([path.name for path in self.workdir.iterdir()], ["out.html"])

    def test_assignment_mode_also_refuses(self):
        self._make_session("nonobject-assign", ["sentinel-array-6b1f"])
        before = _tree_snapshot(self.root)
        code, out, err = self._run("nonobject-assign", "--assignment", "-o", "bundle.zip")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, "Error: session event data must be an object\n")
        self.assertEqual(_tree_snapshot(self.root), before)

    def test_entry_point_exits_1_without_an_exception(self):
        self._make_session("nonobject-entry", "sentinel-string-93ad")
        for mode in (("--dry-run",), ("--dry-run", "--format", "json"), (), ("--stdout",)):
            with self.subTest(mode=mode):
                argv = [
                    "agent-strace", "--trace-dir", self.trace_dir,
                    "share", "nonobject-entry", *mode,
                ]
                before = _tree_snapshot(self.root)
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(sys, "argv", argv), \
                        mock.patch("agent_trace.cli._product_telemetry.capture") as capture, \
                        mock.patch("agent_trace.cli._product_telemetry.maybe_show_telemetry_notice"), \
                        redirect_stdout(out), redirect_stderr(err):
                    with self.assertRaises(SystemExit) as result:
                        main()
                self.assertEqual(result.exception.code, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(
                    err.getvalue(),
                    "Error: session event data must be an object: "
                    "event 8 of 8 (tool_call) has string data\n",
                )
                props = capture.call_args.args[1]
                self.assertEqual((props["success"], props["exit_code"]), (False, 1))
                # The wrapper records error_type only when an exception escapes.
                self.assertNotIn("error_type", props)
                self.assertEqual(_tree_snapshot(self.root), before)

    def test_render_and_preview_functions_raise_value_error(self):
        for json_type, data in _NON_OBJECT_DATA:
            with self.subTest(json_type=json_type):
                session_id = f"nonobject-api-{json_type}"
                self._make_session(session_id, data)
                expected = (
                    "session event data must be an object: "
                    f"event 8 of 8 (tool_call) has {json_type} data"
                )
                for build in (render_html, build_share_disclosure_preview):
                    with self.assertRaises(NonObjectEventDataError) as caught:
                        build(self.store, session_id)
                    self.assertIsInstance(caught.exception, ValueError)
                    self.assertEqual(str(caught.exception), expected)


# ---------------------------------------------------------------------------
# postmortem.py tests
# ---------------------------------------------------------------------------

class TestFindRootCause(unittest.TestCase):
    def test_finds_first_error(self):
        events = _failed_events()
        base_ts = events[0].timestamp
        idx, desc, offset = _find_root_cause(events, base_ts)
        self.assertGreater(idx, 0)
        self.assertIn("missing libpq-dev", desc)
        self.assertAlmostEqual(offset, 3.0, places=1)

    def test_no_error_returns_minus_one(self):
        events = _basic_events()
        base_ts = events[0].timestamp
        idx, desc, offset = _find_root_cause(events, base_ts)
        self.assertEqual(idx, -1)


class TestBuildTimeline(unittest.TestCase):
    def test_timeline_has_entries(self):
        events = _basic_events()
        base_ts = events[0].timestamp
        timeline = _build_timeline(events, base_ts, root_cause_idx=-1)
        self.assertGreater(len(timeline), 0)

    def test_root_cause_flagged(self):
        events = _failed_events()
        base_ts = events[0].timestamp
        idx, _, _ = _find_root_cause(events, base_ts)
        timeline = _build_timeline(events, base_ts, root_cause_idx=idx)
        root_entries = [e for e in timeline if e.is_root_cause]
        self.assertEqual(len(root_entries), 1)

    def test_retry_flagged(self):
        events = _failed_events()
        base_ts = events[0].timestamp
        timeline = _build_timeline(events, base_ts, root_cause_idx=-1)
        retries = [e for e in timeline if e.is_retry]
        self.assertGreater(len(retries), 0)


class TestAnalyzeSession(unittest.TestCase):
    def setUp(self):
        events = _failed_events("pm1")
        self.store, self.tmp = _make_store(events, "pm1")

    def tearDown(self):
        self.tmp.cleanup()

    def test_returns_report(self):
        from agent_trace.postmortem import PostmortemReport
        report = analyze_session(self.store, "pm1")
        self.assertIsInstance(report, PostmortemReport)

    def test_failed_session_detected(self):
        report = analyze_session(self.store, "pm1")
        self.assertTrue(report.failed)

    def test_root_cause_populated(self):
        report = analyze_session(self.store, "pm1")
        self.assertIn("libpq-dev", report.root_cause)

    def test_recommendations_non_empty(self):
        report = analyze_session(self.store, "pm1")
        self.assertGreater(len(report.recommendations), 0)

    def test_wasted_seconds_positive(self):
        report = analyze_session(self.store, "pm1")
        self.assertGreater(report.wasted_seconds, 0)


class TestFormatPostmortem(unittest.TestCase):
    def setUp(self):
        events = _failed_events("pm2")
        self.store, self.tmp = _make_store(events, "pm2")

    def tearDown(self):
        self.tmp.cleanup()

    def test_output_contains_session_id(self):
        report = analyze_session(self.store, "pm2")
        buf = io.StringIO()
        format_postmortem(report, out=buf)
        self.assertIn("pm2", buf.getvalue())

    def test_output_contains_root_cause(self):
        report = analyze_session(self.store, "pm2")
        buf = io.StringIO()
        format_postmortem(report, out=buf)
        self.assertIn("Root cause", buf.getvalue())

    def test_output_contains_recommendations(self):
        report = analyze_session(self.store, "pm2")
        buf = io.StringIO()
        format_postmortem(report, out=buf)
        self.assertIn("Recommendations", buf.getvalue())


class TestRenderPostmortemHtml(unittest.TestCase):
    def setUp(self):
        events = _failed_events("pm3")
        self.store, self.tmp = _make_store(events, "pm3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_returns_html_for_failed_session(self):
        report = analyze_session(self.store, "pm3")
        html = render_postmortem_html(report)
        self.assertIn("<div", html)
        self.assertIn("Postmortem", html)

    def test_returns_empty_for_ok_session(self):
        events = _basic_events("pm4")
        store2, tmp2 = _make_store(events, "pm4")
        try:
            report = analyze_session(store2, "pm4")
            html = render_postmortem_html(report)
            self.assertEqual(html, "")
        finally:
            tmp2.cleanup()


class TestAgentsMdViolations(unittest.TestCase):
    def test_detects_pip_when_uv_required(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0,
                        tool_name="Bash", arguments={"command": "pip install requests"}),
        ]
        agents_md_lines = ["use uv, not pip for package installation"]
        violations = _detect_agents_md_violations(events, agents_md_lines)
        self.assertGreater(len(violations), 0)
        self.assertTrue(any("pip" in v for v in violations))

    def test_no_violation_when_correct_tool_used(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0,
                        tool_name="Bash", arguments={"command": "uv install requests"}),
        ]
        agents_md_lines = ["use uv, not pip"]
        violations = _detect_agents_md_violations(events, agents_md_lines)
        self.assertEqual(len(violations), 0)

    def test_empty_agents_md_no_violations(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0,
                        tool_name="Bash", arguments={"command": "pip install x"}),
        ]
        violations = _detect_agents_md_violations(events, [])
        self.assertEqual(len(violations), 0)


if __name__ == "__main__":
    unittest.main()
