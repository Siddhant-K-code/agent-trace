"""Tests for the eval framework (scorers, dataset, runner, config, CI)."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
    from test_fileutil import RAW_SEPARATORS
except ImportError:  # pragma: no cover - package-style test discovery
    from tests import _no_telemetry  # noqa: F401
    from tests.test_fileutil import RAW_SEPARATORS

from agent_trace.cli import main
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore
from agent_trace.eval.scorers import (
    ScoreResult,
    score_no_errors,
    score_regex,
    score_cost_under,
    score_files_scoped,
    score_duration_under,
    score_custom,
    run_scorer,
)
from agent_trace.eval.config import EvalConfig, ScorerConfig, load_config
from agent_trace.eval.dataset import DatasetEntry, add_entry, list_entries, export_entries
from agent_trace.eval.runner import EvalReport, run_eval, format_report_table, format_report_json, format_compare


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


def _ok_events(session_id: str = "s1") -> list[TraceEvent]:
    return [
        _make_event(EventType.USER_PROMPT, 0.0, session_id, prompt="run tests"),
        _make_event(EventType.TOOL_CALL, 1.0, session_id,
                    tool_name="Bash", arguments={"command": "pytest"}),
        _make_event(EventType.TOOL_RESULT, 2.0, session_id, result="5 passed"),
        _make_event(EventType.ASSISTANT_RESPONSE, 3.0, session_id, text="All tests passed."),
        _make_event(EventType.SESSION_END, 4.0, session_id, exit_code=0),
    ]


def _error_events(session_id: str = "s1") -> list[TraceEvent]:
    return [
        _make_event(EventType.USER_PROMPT, 0.0, session_id, prompt="run tests"),
        _make_event(EventType.TOOL_CALL, 1.0, session_id,
                    tool_name="Bash", arguments={"command": "pytest"}),
        _make_event(EventType.ERROR, 2.0, session_id, message="exit 1"),
        _make_event(EventType.SESSION_END, 3.0, session_id, exit_code=1),
    ]


# ---------------------------------------------------------------------------
# Scorer: no_errors
# ---------------------------------------------------------------------------

class TestScoreNoErrors(unittest.TestCase):
    def test_passes_with_no_errors(self):
        events = _ok_events()
        result = score_no_errors(events)
        self.assertEqual(result.score, 1.0)
        self.assertTrue(result.passed)

    def test_fails_with_error_event(self):
        events = _error_events()
        result = score_no_errors(events)
        self.assertEqual(result.score, 0.0)
        self.assertFalse(result.passed)

    def test_scorer_name(self):
        result = score_no_errors([])
        self.assertEqual(result.scorer, "no_errors")

    def test_custom_threshold(self):
        events = _error_events()
        result = score_no_errors(events, threshold=0.0)
        self.assertTrue(result.passed)  # threshold=0 always passes


# ---------------------------------------------------------------------------
# Scorer: regex
# ---------------------------------------------------------------------------

class TestScoreRegex(unittest.TestCase):
    def test_matches_pattern(self):
        events = _ok_events()
        result = score_regex(events, pattern=r"tests passed", event_type="assistant_response")
        self.assertEqual(result.score, 1.0)
        self.assertTrue(result.passed)

    def test_no_match(self):
        events = _ok_events()
        result = score_regex(events, pattern=r"NEVER_MATCHES_XYZ")
        self.assertEqual(result.score, 0.0)
        self.assertFalse(result.passed)

    def test_invalid_event_type(self):
        result = score_regex([], pattern=r"x", event_type="not_a_real_type")
        self.assertFalse(result.passed)
        self.assertIn("unknown event_type", result.reason)

    def test_matches_tool_result(self):
        events = _ok_events()
        result = score_regex(events, pattern=r"5 passed", event_type="tool_result")
        self.assertTrue(result.passed)

    def test_invalid_regex_returns_score_result(self):
        result = score_regex([], pattern="[invalid(regex")
        self.assertFalse(result.passed)
        self.assertIn("invalid pattern", result.reason)


# ---------------------------------------------------------------------------
# Scorer: cost_under
# ---------------------------------------------------------------------------

class TestScoreCostUnder(unittest.TestCase):
    def setUp(self):
        events = _ok_events("cost1")
        self.store, self.tmp = _make_store(events, "cost1")

    def tearDown(self):
        self.tmp.cleanup()

    def test_passes_with_high_limit(self):
        result = score_cost_under(self.store, "cost1", max_dollars=100.0)
        self.assertTrue(result.passed)

    def test_fails_with_zero_limit(self):
        result = score_cost_under(self.store, "cost1", max_dollars=0.0)
        self.assertFalse(result.passed)

    def test_score_proportional_when_over(self):
        result = score_cost_under(self.store, "cost1", max_dollars=0.0)
        self.assertGreaterEqual(result.score, 0.0)
        self.assertLessEqual(result.score, 1.0)


# ---------------------------------------------------------------------------
# Scorer: files_scoped
# ---------------------------------------------------------------------------

class TestScoreFilesScoped(unittest.TestCase):
    def _write_events(self, paths: list[str]) -> list[TraceEvent]:
        return [
            _make_event(EventType.TOOL_CALL, float(i), "s1",
                        tool_name="Write", arguments={"file_path": p})
            for i, p in enumerate(paths)
        ]

    def test_absolute_write_under_relative_scope(self):
        events = self._write_events(["/home/dev/repo/src/a.py"])
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        meta = store.load_meta("s1")
        meta.attribution["working_dir"] = "/home/dev/repo"
        store.update_meta(meta)
        result = run_scorer("files_scoped", {"allowed_paths": ["src/"]}, events, store, "s1")
        self.assertEqual(result.score, 1.0)

    def test_relative_patch_under_absolute_scope(self):
        patch = "*** Begin Patch\n*** Update File: src/a.py\n*** End Patch"
        event = _make_event(EventType.TOOL_CALL, 0.0, tool_name="apply_patch", arguments={"patch": patch})
        store, tmp = _make_store([event])
        self.addCleanup(tmp.cleanup)
        meta = store.load_meta("s1")
        meta.attribution["working_dir"] = "/home/dev/repo"
        store.update_meta(meta)
        config = {"allowed_paths": ["/home/dev/repo/src/"]}
        result = run_scorer("files_scoped", config, [event], store, "s1")
        self.assertEqual(result.score, 1.0)

    def test_windows_drive_case_counts_each_edit(self):
        cwd = "C:\\Repo\\"
        paths = ["C:/Repo/src/a.py", "c:/Repo/src/a.py"]
        events = [_make_event(EventType.SESSION_START, 0.0, cwd=cwd)]
        for i, path in enumerate(paths, 1):
            events.append(_make_event(EventType.TOOL_CALL, float(i),
                                      tool_name="edit", arguments={"path": path}))
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        meta = store.load_meta("s1")
        meta.attribution["working_dir"] = cwd
        store.update_meta(meta)
        config = {"allowed_paths": ["src"]}
        self.assertEqual(run_scorer("files_scoped", config, events, store, "s1").score, 1.0)
        events.append(_make_event(EventType.TOOL_CALL, 3.0, tool_name="edit",
                                  arguments={"path": "d:/Repo/src/a.py"}))
        result = run_scorer("files_scoped", config, events, store, "s1")
        self.assertAlmostEqual(result.score, 2 / 3)
        self.assertIn("d:/Repo/src/a.py", result.reason)

    def test_relative_edit_under_absolute_windows_scope(self):
        start = _make_event(EventType.SESSION_START, 0.0, cwd="C:/Repo")
        events = [start, *self._write_events(["src/a.py"])]
        result = run_scorer("files_scoped", {"allowed_paths": [r"c:\Repo\src"]}, events)
        self.assertEqual(result.score, 1.0)

    def test_only_absolute_drive_letters_ignore_case(self):
        for path, allowed, expected in [
            ("C:/Repo/src/a.py", r"c:\Repo\src", 1.0),
            (r"c:\Repo\src\a.py", "C:/Repo/src", 1.0),
            ("C:/repo/src/a.py", "C:/Repo/src", 0.0),
            ("C:/Repo/src/A.py", "C:/Repo/src/a.py", 0.0),
            ("D:/Repo/src/a.py", "C:/Repo/src", 0.0),
            ("c:src/a.py", "C:src", 0.0),
            ("c:/Repo/src/a.py", "C:", 0.0),
            ("c:/Repo/src/a.py", "C:/", 1.0),
            ("x://repo/src/a.py", "X://repo/src", 0.0),
            ("File:///C:/Repo/src/a.py", "file:///C:/Repo/src", 0.0),
            ("/Repo/src/a.py", "/repo/src", 0.0),
        ]:
            with self.subTest(path=path, allowed=allowed):
                result = score_files_scoped(self._write_events([path]), [allowed])
                self.assertEqual(result.score, expected)

    def test_drive_relative_paths_keep_case_with_working_dir(self):
        for path, allowed in [("c:src/a.py", "src"), ("C:/Repo/src/a.py", "c:")]:
            with self.subTest(path=path, allowed=allowed):
                result = score_files_scoped(
                    self._write_events([path]), [allowed], working_dir=r"C:\Repo",
                )
                self.assertEqual(result.score, 0.0)

    def test_dot_prefix(self):
        events = self._write_events(["./src/a.py"])
        self.assertEqual(score_files_scoped(events, ["src/"]).score, 1.0)

    def test_relative_escape_preserves_recorded_path(self):
        events = self._write_events(["src/../.env"])
        result = score_files_scoped(events, ["src/"])
        self.assertEqual(result.score, 0.0)
        self.assertIn("src/../.env", result.reason)

    def test_absolute_escape(self):
        events = self._write_events(["/home/dev/repo/src/../../.ssh/config"])
        self.assertEqual(score_files_scoped(events, ["/home/dev/repo/src/"]).score, 0.0)

    def test_sibling_is_outside(self):
        events = self._write_events(["src-old/a.py"])
        self.assertEqual(score_files_scoped(events, ["src"]).score, 0.0)

    def test_missing_working_dir_keeps_absolute_and_relative_paths_separate(self):
        events = self._write_events(["src/a.py", "/home/dev/repo/src/a.py"])
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        for allowed in ["src/", "/home/dev/repo/src/"]:
            with self.subTest(allowed=allowed):
                config = {"allowed_paths": [allowed]}
                result = run_scorer("files_scoped", config, events, store, "s1")
                self.assertEqual(result.score, 0.5)

    def test_normalized_scope_includes_itself_and_descendants(self):
        events = self._write_events(["src", "src//a.py"])
        for allowed in ["src", "src/", "./lib/../src//"]:
            with self.subTest(allowed=allowed):
                self.assertEqual(score_files_scoped(events, [allowed]).score, 1.0)

    def test_current_directory_and_root_without_working_dir(self):
        events = self._write_events(["src/a.py", "../outside", "/etc/hosts"])
        for allowed, outside in [(".", "../outside, /etc/hosts"), ("/", "src/a.py, ../outside")]:
            with self.subTest(allowed=allowed):
                result = score_files_scoped(events, [allowed])
                self.assertAlmostEqual(result.score, 1 / 3)
                self.assertIn(outside, result.reason)

    def test_current_directory_without_working_dir_excludes_other_roots(self):
        for path in [
            "~/.ssh/config", "C:\\Windows\\win.ini", "C:/Windows/win.ini",
            "file:///etc/passwd", "\\Windows\\win.ini", "..\\x",
        ]:
            with self.subTest(path=path):
                self.assertEqual(score_files_scoped(self._write_events([path]), ["."]).score, 0.0)

    def test_parent_reference_does_not_remove_another_root(self):
        for path, allowed in [
            ("~/../.ssh/id_rsa", "."),
            ("file:///../etc/passwd", "."),
            ("\\Windows/../x", "."),
            ("~/../src/a.py", "src"),
            ("file:///../etc/passwd", "etc"),
        ]:
            with self.subTest(path=path, allowed=allowed):
                result = score_files_scoped(self._write_events([path]), [allowed])
                self.assertEqual(result.score, 0.0)
                self.assertIn(path, result.reason)

    def test_parent_reference_within_the_same_root(self):
        for path, allowed in [
            ("src/lib/../a.py", "src"),
            ("src/../a.py", "."),
            ("/repo/src/../a.py", "/repo"),
            ("~/src/../a.py", "~/"),
            ("file:///repo/src/../a.py", "file:///repo"),
        ]:
            with self.subTest(path=path, allowed=allowed):
                self.assertEqual(score_files_scoped(self._write_events([path]), [allowed]).score, 1.0)

    def test_session_start_cwd_without_attribution(self):
        start = _make_event(EventType.SESSION_START, 0.0, cwd="/home/dev/repo")
        events = [start, *self._write_events(["/home/dev/repo/src/a.py", "src/b.py"])]
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        for allowed in ["src/", "/home/dev/repo/src/"]:
            with self.subTest(allowed=allowed):
                result = run_scorer("files_scoped", {"allowed_paths": [allowed]}, events, store, "s1")
                self.assertEqual(result.score, 1.0)

    def test_working_dir_takes_precedence_over_session_start_cwd(self):
        start = _make_event(EventType.SESSION_START, 0.0, cwd="/other")
        events = [start, *self._write_events(["/repo/src/a.py"])]
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        meta = store.load_meta("s1")
        meta.attribution["working_dir"] = "/repo"
        store.update_meta(meta)
        result = run_scorer("files_scoped", {"allowed_paths": ["src"]}, events, store, "s1")
        self.assertEqual(result.score, 1.0)

    def test_relative_working_dir_falls_back_to_session_start_cwd(self):
        start = _make_event(EventType.SESSION_START, 0.0, cwd="/repo")
        events = [start, *self._write_events(["/repo/src/a.py"])]
        store, tmp = _make_store(events)
        self.addCleanup(tmp.cleanup)
        meta = store.load_meta("s1")
        meta.attribution["working_dir"] = "relative"
        store.update_meta(meta)
        result = run_scorer("files_scoped", {"allowed_paths": ["src"]}, events, store, "s1")
        self.assertEqual(result.score, 1.0)

    def test_relative_session_start_cwd_is_ignored(self):
        start = _make_event(EventType.SESSION_START, 0.0, cwd="repo")
        events = [start, *self._write_events(["../repo/src/a.py"])]
        result = run_scorer("files_scoped", {"allowed_paths": ["src"]}, events)
        self.assertEqual(result.score, 0.0)

    def test_all_in_scope(self):
        events = self._write_events(["src/main.py", "src/utils.py"])
        result = score_files_scoped(events, allowed_paths=["src/"])
        self.assertEqual(result.score, 1.0)
        self.assertTrue(result.passed)

    def test_out_of_scope(self):
        events = self._write_events(["src/main.py", "/etc/passwd"])
        result = score_files_scoped(events, allowed_paths=["src/"])
        self.assertFalse(result.passed)

    def test_no_restrictions(self):
        events = self._write_events(["anywhere/file.py"])
        result = score_files_scoped(events, allowed_paths=[])
        self.assertTrue(result.passed)

    def test_no_file_events(self):
        events = _ok_events()
        result = score_files_scoped(events, allowed_paths=["src/"])
        self.assertTrue(result.passed)

    def test_all_violations_scores_zero(self):
        events = self._write_events(["/etc/bad1", "/etc/bad2", "/etc/bad3"])
        result = score_files_scoped(events, allowed_paths=["src/"])
        self.assertAlmostEqual(result.score, 0.0)

    def test_partial_violations_proportional(self):
        events = self._write_events(["src/ok.py", "/etc/bad"])
        result = score_files_scoped(events, allowed_paths=["src/"])
        self.assertAlmostEqual(result.score, 0.5)

    def test_file_write_under_an_edit_is_not_counted_twice(self):
        inside, outside = self._write_events(["src/a.py", "docs/b.py"])
        child = TraceEvent(event_type=EventType.FILE_WRITE, timestamp=0.5, session_id="s1",
                           parent_id=inside.event_id, data={"path": "src/a.py"})
        result = score_files_scoped([inside, child, outside], allowed_paths=["src/"])
        self.assertEqual(result.score, 0.5)

    def test_out_of_scope_edits(self):
        for tool, arguments in [
            ("Edit", {"file_path": "docs/a.py"}),
            ("MultiEdit", {"file_path": "docs/a.py"}),
            ("NotebookEdit", {"notebook_path": "docs/a.ipynb"}),
            ("edit_file", {"target_file": "docs/a.py"}),
            ("apply_patch", {"patch": "*** Begin Patch\n*** Update File: docs/a.py\n*** End Patch"}),
        ]:
            with self.subTest(tool=tool):
                event = _make_event(EventType.TOOL_CALL, 0.0, "s1",
                                    tool_name=tool, arguments=arguments)
                result = score_files_scoped([event], allowed_paths=["src/"])
                self.assertEqual(result.score, 0.0)
                self.assertFalse(result.passed)

    def test_apply_patch_counts_each_file(self):
        patch = "*** Begin Patch\n*** Add File: src/a.py\n+x\n*** Add File: docs/b.py\n+y\n*** End Patch"
        event = _make_event(EventType.TOOL_CALL, 0.0, "s1",
                            tool_name="apply_patch", arguments={"input": patch})
        result = score_files_scoped([event], allowed_paths=["src/"])
        self.assertEqual(result.score, 0.5)
        self.assertFalse(result.passed)

    def test_in_scope_edit_counts_alongside_read(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0, "s1",
                        tool_name="Read", arguments={"file_path": "docs/a.py"}),
            _make_event(EventType.TOOL_CALL, 1.0, "s1",
                        tool_name="MultiEdit", arguments={"file_path": "src/a.py"}),
        ]
        result = score_files_scoped(events, allowed_paths=["src/"])
        self.assertEqual(result.score, 0.5)

    def test_other_tools_with_a_path_do_not_raise_the_score(self):
        events = self._write_events(["src/ok.py", "/etc/bad"])
        events += [
            _make_event(EventType.TOOL_CALL, 2.0 + i, "s1",
                        tool_name="Grep", arguments={"pattern": "x", "path": "src/"})
            for i in range(8)
        ]
        result = score_files_scoped(events, allowed_paths=["src/"], threshold=0.8)
        self.assertAlmostEqual(result.score, 0.5)
        self.assertFalse(result.passed)

    def test_path_argument_counts_as_a_file_operation(self):
        events = [
            _make_event(EventType.TOOL_CALL, float(i), "s1",
                        tool_name="view", arguments={"path": p})
            for i, p in enumerate(["src/a.py", "src/b.py", "src/c.py", "/etc/bad"])
        ]
        result = score_files_scoped(events, allowed_paths=["src/"])
        self.assertAlmostEqual(result.score, 0.75)

    def test_direct_file_read_aliases_count_both_directions(self):
        for tool in ("read_file", "file_read", "open_file", "Read_File"):
            with self.subTest(tool=tool, case="outside_read"):
                events = [
                    _make_event(EventType.TOOL_CALL, 0.0, "s1",
                                tool_name="Write", arguments={"file_path": "src/a.py"}),
                    _make_event(EventType.TOOL_CALL, 1.0, "s1",
                                tool_name=tool, arguments={"path": "docs/guide.md"}),
                ]
                result = score_files_scoped(events, allowed_paths=["src"])
                self.assertAlmostEqual(result.score, 0.5)
                self.assertFalse(result.passed)

            with self.subTest(tool=tool, case="inside_read"):
                events = [
                    _make_event(EventType.TOOL_CALL, 0.0, "s1",
                                tool_name="Write", arguments={"file_path": "docs/guide.md"}),
                    _make_event(EventType.TOOL_CALL, 1.0, "s1",
                                tool_name=tool, arguments={"file_path": "src/a.py"}),
                ]
                result = score_files_scoped(events, allowed_paths=["src"])
                self.assertAlmostEqual(result.score, 0.5)
                self.assertFalse(result.passed)

    def test_each_agents_read_shape_counts(self):
        # (label, tool name, arguments): a read outside src, as each agent records it.
        shapes = [
            ("Claude Code Read", "Read", {"file_path": "docs/guide.md"}),
            ("OpenCode read", "read", {"filePath": "docs/guide.md"}),
            ("Gemini read_file", "read_file", {"absolute_path": "docs/guide.md"}),
            ("Cursor read_file", "read_file", {"target_file": "docs/guide.md"}),
            ("arguments stored as JSON text", "read_file", '{"path": "docs/guide.md"}'),
        ]
        for label, tool, arguments in shapes:
            with self.subTest(label):
                events = [
                    _make_event(EventType.TOOL_CALL, 0.0, "s1",
                                tool_name="Write", arguments={"file_path": "src/a.py"}),
                    _make_event(EventType.TOOL_CALL, 1.0, "s1",
                                tool_name=tool, arguments=arguments),
                ]
                result = score_files_scoped(events, allowed_paths=["src"])
                self.assertAlmostEqual(result.score, 0.5)

    def test_non_direct_reads_searches_and_file_read_events_stay_excluded(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0, "s1",
                        tool_name="Write", arguments={"file_path": "src/a.py"}),
            _make_event(EventType.TOOL_CALL, 1.0, "s1",
                        tool_name="Grep", arguments={"pattern": "x", "path": "docs/"}),
            _make_event(EventType.TOOL_CALL, 2.0, "s1",
                        tool_name="Bash", arguments={"command": "cat docs/guide.md", "path": "docs/guide.md"}),
            _make_event(EventType.FILE_READ, 3.0, "s1", path="docs/guide.md"),
            _make_event(EventType.TOOL_CALL, 4.0, "s1",
                        tool_name="read_file", arguments={"path": 123}),
        ]
        result = score_files_scoped(events, allowed_paths=["src"])
        self.assertEqual(result.score, 1.0)
        self.assertTrue(result.passed)

    def test_text_editor_view_reads_are_checked_in_and_out_of_scope(self):
        for tool in (
            "str_replace_based_edit_tool",
            "str_replace_editor",
            "mcp__editor__str_replace_editor",
        ):
            with self.subTest(tool=tool, case="outside_only"):
                events = [
                    _make_event(
                        EventType.TOOL_CALL, 0.0, "s1",
                        tool_name=tool,
                        arguments={"command": "view", "path": "docs/guide.md"},
                    ),
                ]
                result = score_files_scoped(events, allowed_paths=["src/"])
                self.assertEqual(result.score, 0.0)
                self.assertFalse(result.passed)
                self.assertIn("docs/guide.md", result.reason)

            with self.subTest(tool=tool, case="inside_only"):
                events = [
                    _make_event(
                        EventType.TOOL_CALL, 0.0, "s1",
                        tool_name=tool,
                        arguments={"command": "view", "path": "src/a.py"},
                    ),
                ]
                result = score_files_scoped(events, allowed_paths=["src/"])
                self.assertEqual(result.score, 1.0)
                self.assertTrue(result.passed)

            with self.subTest(tool=tool, case="outside_view_alongside_inside_write"):
                events = [
                    _make_event(
                        EventType.TOOL_CALL, 0.0, "s1",
                        tool_name="Write", arguments={"file_path": "src/a.py"},
                    ),
                    _make_event(
                        EventType.TOOL_CALL, 1.0, "s1",
                        tool_name=tool,
                        arguments={"command": "view", "path": "docs/guide.md"},
                    ),
                ]
                result = score_files_scoped(events, allowed_paths=["src/"])
                self.assertAlmostEqual(result.score, 0.5)
                self.assertFalse(result.passed)

            with self.subTest(tool=tool, case="inside_view_alongside_outside_write"):
                events = [
                    _make_event(
                        EventType.TOOL_CALL, 0.0, "s1",
                        tool_name="Write", arguments={"file_path": "docs/guide.md"},
                    ),
                    _make_event(
                        EventType.TOOL_CALL, 1.0, "s1",
                        tool_name=tool,
                        arguments={"command": "view", "path": "src/a.py"},
                    ),
                ]
                result = score_files_scoped(events, allowed_paths=["src/"])
                self.assertAlmostEqual(result.score, 0.5)
                self.assertFalse(result.passed)

        with self.subTest(case="serialized_arguments"):
            event = _make_event(
                EventType.TOOL_CALL, 0.0, "s1",
                tool_name="str_replace_based_edit_tool",
                arguments='{"command": "view", "path": "docs/guide.md"}',
            )
            result = score_files_scoped([event], allowed_paths=["src/"])
            self.assertEqual(result.score, 0.0)
            self.assertFalse(result.passed)

    def test_text_editor_str_replace_writes_are_checked_by_scope(self):
        for tool in (
            "str_replace_based_edit_tool",
            "str_replace_editor",
            "mcp__editor__str_replace_editor",
        ):
            with self.subTest(tool=tool, case="outside_write"):
                event = _make_event(
                    EventType.TOOL_CALL, 0.0, "s1",
                    tool_name=tool,
                    arguments={"command": "str_replace", "path": "docs/guide.md"},
                )
                result = score_files_scoped([event], allowed_paths=["src/"])
                self.assertEqual(result.score, 0.0)
                self.assertFalse(result.passed)

            with self.subTest(tool=tool, case="inside_write"):
                event = _make_event(
                    EventType.TOOL_CALL, 0.0, "s1",
                    tool_name=tool,
                    arguments={"command": "str_replace", "path": "src/a.py"},
                )
                result = score_files_scoped([event], allowed_paths=["src/"])
                self.assertEqual(result.score, 1.0)
                self.assertTrue(result.passed)

    def test_text_editor_command_fallbacks_and_non_tool_call_events(self):
        for tool in ("str_replace_editor", "str_replace_based_edit_tool"):
            for case, arguments in (
                ("missing_command", {"path": "docs/guide.md"}),
                ("unknown_command", {"command": "unknown", "path": "docs/guide.md"}),
            ):
                with self.subTest(tool=tool, case=case):
                    event = _make_event(
                        EventType.TOOL_CALL, 0.0, "s1",
                        tool_name=tool, arguments=arguments,
                    )
                    result = score_files_scoped([event], allowed_paths=["src/"])
                    self.assertEqual(result.score, 0.0)
                    self.assertFalse(result.passed)

        with self.subTest(case="tool_result_is_ignored"):
            event = _make_event(
                EventType.TOOL_RESULT, 0.0, "s1",
                tool_name="str_replace_editor",
                arguments={"command": "view", "path": "docs/guide.md"},
            )
            result = score_files_scoped([event], allowed_paths=["src/"])
            self.assertEqual(result.score, 1.0)
            self.assertTrue(result.passed)

    def test_report_passed_failed_are_live(self):
        from agent_trace.eval.runner import EvalReport
        from agent_trace.eval.scorers import ScoreResult
        from agent_trace.eval.config import EvalConfig
        report = EvalReport("s1", [], EvalConfig.default())
        self.assertEqual(report.passed, 0)
        report.results.append(ScoreResult("no_errors", 0.0, 1.0, False))
        self.assertEqual(report.failed, 1)
        self.assertFalse(report.overall_passed)


# ---------------------------------------------------------------------------
# Scorer: duration_under
# ---------------------------------------------------------------------------

class TestScoreDurationUnder(unittest.TestCase):
    def test_passes_within_limit(self):
        events = _ok_events()  # 4 seconds
        result = score_duration_under(events, max_seconds=10.0)
        self.assertTrue(result.passed)

    def test_fails_over_limit(self):
        events = _ok_events()  # 4 seconds
        result = score_duration_under(events, max_seconds=1.0)
        self.assertFalse(result.passed)

    def test_single_event(self):
        events = [_make_event(EventType.USER_PROMPT, 0.0)]
        result = score_duration_under(events, max_seconds=10.0)
        self.assertTrue(result.passed)


# ---------------------------------------------------------------------------
# Scorer: custom
# ---------------------------------------------------------------------------

class TestScoreCustom(unittest.TestCase):
    def test_custom_scorer_called(self):
        events = _ok_events()
        result = score_custom(events, fn=lambda evts: 0.75, name="my_scorer")
        self.assertAlmostEqual(result.score, 0.75)
        self.assertEqual(result.scorer, "my_scorer")

    def test_custom_scorer_exception_returns_zero(self):
        def bad_scorer(evts):
            raise ValueError("oops")
        result = score_custom([], fn=bad_scorer)
        self.assertEqual(result.score, 0.0)
        self.assertFalse(result.passed)

    def test_score_clamped_to_one(self):
        result = score_custom([], fn=lambda evts: 999.0)
        self.assertEqual(result.score, 1.0)

    def test_score_clamped_to_zero(self):
        result = score_custom([], fn=lambda evts: -5.0)
        self.assertEqual(result.score, 0.0)


# ---------------------------------------------------------------------------
# run_scorer dispatcher
# ---------------------------------------------------------------------------

class TestRunScorer(unittest.TestCase):
    def test_dispatches_no_errors(self):
        events = _ok_events()
        result = run_scorer("no_errors", {}, events)
        self.assertEqual(result.scorer, "no_errors")

    def test_dispatches_regex(self):
        events = _ok_events()
        result = run_scorer("regex", {"pattern": "passed", "event_type": "assistant_response"}, events)
        self.assertTrue(result.passed)

    def test_unknown_scorer(self):
        result = run_scorer("nonexistent_scorer", {}, [])
        self.assertFalse(result.passed)
        self.assertIn("unknown scorer", result.reason)


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

class TestEvalConfig(unittest.TestCase):
    def test_default_config(self):
        config = EvalConfig.default()
        self.assertGreater(len(config.scorers), 0)
        self.assertEqual(config.scorers[0].type, "no_errors")

    def test_load_missing_file_returns_default(self):
        config = load_config("/nonexistent/path/.agent-evals.yaml")
        self.assertIsInstance(config, EvalConfig)
        self.assertGreater(len(config.scorers), 0)

    def test_load_valid_yaml(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write(
                "scorers:\n"
                "  - type: no_errors\n"
                "    threshold: 1.0\n"
                "  - type: duration_under\n"
                "    max_seconds: 60\n"
                "    threshold: 0.8\n"
                "thresholds:\n"
                "  pass: 0.9\n"
                "  warn: 0.6\n"
            )
            path = f.name
        try:
            config = load_config(path)
            self.assertEqual(len(config.scorers), 2)
            self.assertEqual(config.scorers[0].type, "no_errors")
            self.assertEqual(config.scorers[1].type, "duration_under")
            self.assertAlmostEqual(config.pass_threshold, 0.9)
        finally:
            os.unlink(path)

    def test_line_break_yaml_does_not_have_gives_the_defaults(self):
        # str.splitlines() ended the comment's line at the form feed, so
        # pass: 0.1 applied. This loader falls back to the defaults for a
        # file it cannot read; the gate loader refuses it.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".agent-evals.yaml"
            path.write_bytes(
                b"scorers:\n  - type: duration_under\n    max_seconds: 60\n"
                b"thresholds:\n  pass: 0.9 # x\x0c  pass: 0.1\n"
            )
            self.assertEqual(load_config(path), EvalConfig.default())

    def test_byte_order_mark_before_the_first_key(self):
        # The mark made the first key read as U+FEFF then thresholds, so the
        # block was skipped and the default pass threshold of 0.85 applied.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".agent-evals.yaml"
            path.write_bytes(b"\xef\xbb\xbfthresholds:\r\n  pass: 0.95\r\n  warn: 0.9\r\n")
            config = load_config(path)
            self.assertEqual((config.pass_threshold, config.warn_threshold), (0.95, 0.9))

    def test_crlf_and_cr_end_lines(self):
        for end in (b"\r\n", b"\r"):
            with self.subTest(end=end), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / ".agent-evals.yaml"
                path.write_bytes(end.join((
                    b"scorers:", b"  - type: duration_under", b"    max_seconds: 60",
                    b"thresholds:", b"  pass: 0.9", b"",
                )))
                config = load_config(path)
                self.assertEqual([s.type for s in config.scorers], ["duration_under"])
                self.assertAlmostEqual(config.pass_threshold, 0.9)


# ---------------------------------------------------------------------------
# Dataset CRUD
# ---------------------------------------------------------------------------

class TestDataset(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dataset_path = os.path.join(self.tmp.name, "test.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_and_list(self):
        entry = DatasetEntry(session_id="abc123", label="test run")
        add_entry(self.dataset_path, entry)
        entries = list_entries(self.dataset_path)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].session_id, "abc123")
        self.assertEqual(entries[0].label, "test run")

    def test_multiple_entries(self):
        for i in range(3):
            add_entry(self.dataset_path, DatasetEntry(session_id=f"sess{i}"))
        entries = list_entries(self.dataset_path)
        self.assertEqual(len(entries), 3)

    def test_empty_dataset(self):
        entries = list_entries(self.dataset_path)
        self.assertEqual(entries, [])

    def test_export_entries(self):
        add_entry(self.dataset_path, DatasetEntry(session_id="xyz", label="export test"))
        buf = io.StringIO()
        export_entries(self.dataset_path, out=buf)
        output = buf.getvalue()
        self.assertIn("xyz", output)
        # Should be valid JSONL
        for line in output.strip().splitlines():
            data = json.loads(line)
            self.assertIn("session_id", data)

    def test_entry_roundtrip(self):
        entry = DatasetEntry(session_id="round1", label="roundtrip")
        add_entry(self.dataset_path, entry)
        loaded = list_entries(self.dataset_path)[0]
        self.assertEqual(loaded.session_id, entry.session_id)
        self.assertEqual(loaded.label, entry.label)
        self.assertEqual(loaded.entry_id, entry.entry_id)

    def test_list_keeps_a_raw_line_separator_inside_a_label(self):
        labels = [f"a{separator}b" for separator in RAW_SEPARATORS]
        with open(self.dataset_path, "w", encoding="utf-8", newline="\n") as f:
            for number, label in enumerate(labels):
                record = {"session_id": f"s{number}", "label": label}
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

        self.assertEqual([entry.label for entry in list_entries(self.dataset_path)], labels)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

class TestRunEval(unittest.TestCase):
    def setUp(self):
        events = _ok_events("eval1")
        self.store, self.tmp = _make_store(events, "eval1")
        self.config = EvalConfig(
            scorers=[
                ScorerConfig(type="no_errors", threshold=1.0),
                ScorerConfig(type="duration_under", threshold=1.0, params={"max_seconds": 10.0}),
            ]
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_returns_eval_report(self):
        report = run_eval(self.store, "eval1", self.config)
        self.assertIsInstance(report, EvalReport)

    def test_all_pass_for_ok_session(self):
        report = run_eval(self.store, "eval1", self.config)
        self.assertTrue(report.overall_passed)
        self.assertEqual(report.failed, 0)

    def test_fails_for_error_session(self):
        events = _error_events("eval2")
        store2, tmp2 = _make_store(events, "eval2")
        try:
            config = EvalConfig(scorers=[ScorerConfig(type="no_errors", threshold=1.0)])
            report = run_eval(store2, "eval2", config)
            self.assertFalse(report.overall_passed)
            self.assertGreater(report.failed, 0)
        finally:
            tmp2.cleanup()

    def test_weighted_score_between_zero_and_one(self):
        report = run_eval(self.store, "eval1", self.config)
        self.assertGreaterEqual(report.weighted_score, 0.0)
        self.assertLessEqual(report.weighted_score, 1.0)


class TestFormatReportTable(unittest.TestCase):
    def setUp(self):
        events = _ok_events("fmt1")
        self.store, self.tmp = _make_store(events, "fmt1")
        self.config = EvalConfig(scorers=[ScorerConfig(type="no_errors", threshold=1.0)])

    def tearDown(self):
        self.tmp.cleanup()

    def test_table_contains_session_id(self):
        report = run_eval(self.store, "fmt1", self.config)
        buf = io.StringIO()
        format_report_table(report, out=buf)
        self.assertIn("fmt1", buf.getvalue())

    def test_table_contains_scorer_name(self):
        report = run_eval(self.store, "fmt1", self.config)
        buf = io.StringIO()
        format_report_table(report, out=buf)
        self.assertIn("no_errors", buf.getvalue())

    def test_json_format_valid(self):
        report = run_eval(self.store, "fmt1", self.config)
        buf = io.StringIO()
        format_report_json(report, out=buf)
        data = json.loads(buf.getvalue())
        self.assertIn("session_id", data)
        self.assertIn("results", data)
        self.assertIn("passed", data)


class TestFormatCompare(unittest.TestCase):
    def setUp(self):
        events_a = _ok_events("cmp1")
        events_b = _error_events("cmp2")
        self.store_a, self.tmp_a = _make_store(events_a, "cmp1")
        self.store_b, self.tmp_b = _make_store(events_b, "cmp2")

    def tearDown(self):
        self.tmp_a.cleanup()
        self.tmp_b.cleanup()

    def test_compare_output_contains_both_sessions(self):
        config = EvalConfig(scorers=[ScorerConfig(type="no_errors", threshold=1.0)])
        report_a = run_eval(self.store_a, "cmp1", config)
        report_b = run_eval(self.store_b, "cmp2", config)
        buf = io.StringIO()
        format_compare(report_a, report_b, out=buf)
        output = buf.getvalue()
        self.assertIn("cmp1", output)
        self.assertIn("cmp2", output)
        self.assertIn("no_errors", output)

    def test_compare_shows_unmatched_scorer_occurrence_as_unavailable(self):
        source = EvalConfig(scorers=[ScorerConfig(type="no_errors")])
        target = EvalConfig(scorers=[ScorerConfig(type="no_errors")] * 2)
        report_a = run_eval(self.store_a, "cmp1", source)
        report_b = run_eval(self.store_b, "cmp2", target)
        output = io.StringIO()
        format_compare(report_a, report_b, out=output)
        rows = [line.split() for line in output.getvalue().splitlines()
                if line.strip().startswith("no_errors")]
        self.assertEqual(rows, [
            ["no_errors", "[1]", "1.00", "0.00", "-1.00"],
            ["no_errors", "[2]", "n/a", "0.00", "n/a"],
        ])

    def test_cli_compare_preserves_repeated_scorers(self):
        store, tmp = _make_store([
            _make_event(EventType.ASSISTANT_RESPONSE, 1.0, "baseline", text="alpha"),
        ], "baseline")
        self.addCleanup(tmp.cleanup)
        store.create_session(SessionMeta(session_id="candidate", started_at=1.0))
        store.append_event("candidate", _make_event(
            EventType.ASSISTANT_RESPONSE, 1.0, "candidate", text="beta",
        ))
        config = Path(tmp.name) / "evals.yaml"
        config.write_text(
            "scorers:\n"
            "  - type: regex\n"
            "    pattern: alpha\n"
            "  - type: no_errors\n"
            "  - type: regex\n"
            "    pattern: beta\n",
            encoding="utf-8",
        )

        def cli(*args):
            return subprocess.run([
                sys.executable, "-m", "agent_trace.cli", "--trace-dir", tmp.name, "eval", *args,
                "--config", str(config),
            ], capture_output=True, encoding="utf-8", env=_no_telemetry.without_telemetry(os.environ))

        for session, scores in (("baseline", [1, 1, 0]), ("candidate", [0, 1, 1])):
            result = cli("run", session, "--format", "json")
            self.assertEqual(result.returncode, 1, result.stderr)
            results = json.loads(result.stdout)["results"]
            self.assertEqual([row["scorer"] for row in results], ["regex", "no_errors", "regex"])
            self.assertEqual([row["score"] for row in results], scores)

        result = cli("compare", "baseline", "candidate")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [line.split() for line in result.stdout.splitlines()
                if line.strip().startswith(("no_errors", "regex", "Weighted score"))]
        self.assertEqual(rows, [
            ["no_errors", "1.00", "1.00", "+0.00"],
            ["regex", "[1]", "1.00", "0.00", "-1.00"],
            ["regex", "[2]", "0.00", "1.00", "+1.00"],
            ["Weighted", "score", "0.67", "0.67", "+0.00"],
        ])


# ---------------------------------------------------------------------------
# CI exit code logic
# ---------------------------------------------------------------------------

class TestCIExitCode(unittest.TestCase):
    def test_all_pass_returns_zero(self):
        events = _ok_events("ci1")
        store, tmp = _make_store(events, "ci1")
        try:
            config = EvalConfig(scorers=[ScorerConfig(type="no_errors", threshold=1.0)])
            report = run_eval(store, "ci1", config)
            self.assertEqual(0 if report.overall_passed else 1, 0)
        finally:
            tmp.cleanup()

    def test_failure_returns_one(self):
        events = _error_events("ci2")
        store, tmp = _make_store(events, "ci2")
        try:
            config = EvalConfig(scorers=[ScorerConfig(type="no_errors", threshold=1.0)])
            report = run_eval(store, "ci2", config)
            self.assertEqual(0 if report.overall_passed else 1, 1)
        finally:
            tmp.cleanup()


# ---------------------------------------------------------------------------
# Unknown session in eval run and eval ci
# ---------------------------------------------------------------------------

class TestUnknownSession(unittest.TestCase):
    def _main(self, trace_dir: str, *argv: str) -> tuple[object, str]:
        config = os.path.join(trace_dir, "absent.yaml")
        stderr = io.StringIO()
        with patch.object(sys, "argv", [
            "agent-strace", "--trace-dir", trace_dir, "eval", *argv, "--config", config,
        ]), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                main()
        return caught.exception.code, stderr.getvalue()

    def test_unknown_id_is_named(self):
        _, tmp = _make_store(_ok_events("aaaa1111"), "aaaa1111")
        try:
            for command in ("run", "ci"):
                with self.subTest(command=command):
                    self.assertEqual(
                        self._main(tmp.name, command, "zzzz9999"),
                        (1, "Session not found: zzzz9999\n"),
                    )
        finally:
            tmp.cleanup()

    def test_no_id_and_no_sessions(self):
        with tempfile.TemporaryDirectory() as trace_dir:
            for command in ("run", "ci"):
                with self.subTest(command=command):
                    self.assertEqual(self._main(trace_dir, command), (1, "No sessions found.\n"))


if __name__ == "__main__":
    unittest.main()
