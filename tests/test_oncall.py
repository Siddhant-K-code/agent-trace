"""Tests for issue #43: on-call readiness report."""

from __future__ import annotations

import io
import os
import subprocess
import tempfile
import time
import unittest

from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.oncall import OncallReport, UnreadFile, format_oncall
from agent_trace.store import TraceStore

try:
    import _escapes
except ImportError:
    from tests import _escapes


def _make_store(tmp_dir: str) -> TraceStore:
    return TraceStore(os.path.join(tmp_dir, "traces"))


def _make_session_with_writes(
    store: TraceStore, paths: list[str], working_dir: object = ""
) -> str:
    meta = SessionMeta(agent_name="test-agent")
    if working_dir:
        meta.attribution = {"working_dir": working_dir}
    store.create_session(meta)
    sid = meta.session_id
    for path in paths:
        store.append_event(sid, TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id=sid,
            data={"tool_name": "write", "arguments": {"file_path": path}},
        ))
    return sid


class TestOncallAnalysis(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()

    def tearDown(self):
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_analyse_oncall_returns_report(self):
        from agent_trace.oncall import analyse_oncall
        store = _make_store(self._tmp)
        _make_session_with_writes(store, ["src/auth.py", "src/db.py"])
        report = analyse_oncall(store, rotation_start="2099-01-01")
        self.assertIsInstance(report.unread_files, list)
        self.assertIsInstance(report.total_reading_minutes, float)
        self.assertEqual(report.rotation_start, "2099-01-01")

    def test_days_until_rotation_future(self):
        from agent_trace.oncall import analyse_oncall
        store = _make_store(self._tmp)
        report = analyse_oncall(store, rotation_start="2099-12-31")
        self.assertGreater(report.days_until_rotation, 0)

    def test_days_until_rotation_past(self):
        from agent_trace.oncall import analyse_oncall
        store = _make_store(self._tmp)
        report = analyse_oncall(store, rotation_start="2000-01-01")
        self.assertEqual(report.days_until_rotation, 0)

    def test_agent_modified_files_detected(self):
        from agent_trace.oncall import analyse_oncall
        store = _make_store(self._tmp)
        _make_session_with_writes(store, ["src/auth.py", "src/payments.py"])
        report = analyse_oncall(store, rotation_start="2099-01-01")
        paths = [f.path for f in report.unread_files]
        self.assertIn("src/auth.py", paths)
        self.assertIn("src/payments.py", paths)

    def test_scope_filter_applied(self):
        from agent_trace.oncall import analyse_oncall
        store = _make_store(self._tmp)
        _make_session_with_writes(store, ["src/auth.py", "tests/test_auth.py"])
        report = analyse_oncall(store, rotation_start="2099-01-01", scope_glob="src/**")
        paths = [f.path for f in report.unread_files]
        self.assertIn("src/auth.py", paths)
        self.assertNotIn("tests/test_auth.py", paths)

    def _scoped_paths(self, store: TraceStore, scope: str, repo: str) -> list[str]:
        from agent_trace.oncall import analyse_oncall
        report = analyse_oncall(
            store, rotation_start="2099-01-01", scope_glob=scope, repo=repo
        )
        return sorted(f.path for f in report.unread_files)

    def _git_repo(self) -> str:
        repo = os.path.join(os.path.realpath(self._tmp), "repo")
        os.makedirs(os.path.join(repo, "pkg"))
        subprocess.run(["git", "init", "-q", repo], check=True, capture_output=True)
        return repo

    def test_scope_matches_absolute_paths_below_the_repository_root(self):
        # Claude Code records absolute paths, and --scope is relative. The
        # session ran in a subdirectory, so only the root makes the path match.
        repo = self._git_repo()
        inside = os.path.join(repo, "pkg", "src", "auth.py")
        outside = os.path.join(repo, "docs", "auth.py")
        store = _make_store(self._tmp)
        _make_session_with_writes(
            store, [inside, outside], working_dir=os.path.join(repo, "pkg")
        )
        self.assertEqual(self._scoped_paths(store, "pkg/src/**", repo), [inside])
        # --repo can name a directory below the root.
        subdir = os.path.join(repo, "pkg")
        self.assertEqual(self._scoped_paths(store, "pkg/src/**", subdir), [inside])

    def test_scope_matches_relative_paths_of_a_session_below_the_root(self):
        repo = self._git_repo()
        store = _make_store(self._tmp)
        _make_session_with_writes(
            store, ["src/auth.py", "../docs/auth.md"], working_dir=os.path.join(repo, "pkg")
        )
        self.assertEqual(self._scoped_paths(store, "pkg/src/**", repo), ["src/auth.py"])
        self.assertEqual(self._scoped_paths(store, "docs/**", repo), ["../docs/auth.md"])

    def test_scope_matches_absolute_paths_below_the_session_directory(self):
        # The session ran in a worktree, so its files are not in --repo.
        repo = self._git_repo()
        worktree = os.path.join(os.path.realpath(self._tmp), "worktree")
        inside = os.path.join(worktree, "src", "auth.py")
        outside = os.path.join(worktree, "tests", "test_auth.py")
        store = _make_store(self._tmp)
        _make_session_with_writes(store, [inside, outside], working_dir=worktree)
        self.assertEqual(self._scoped_paths(store, "src/**", repo), [inside])

    def test_scope_leaves_out_absolute_paths_outside_both_directories(self):
        repo = self._git_repo()
        other = os.path.join(os.path.realpath(self._tmp), "other", "src", "auth.py")
        store = _make_store(self._tmp)
        _make_session_with_writes(store, [other], working_dir=repo)
        self.assertEqual(self._scoped_paths(store, "src/**", repo), [])

    def test_scope_can_be_an_absolute_glob(self):
        repo = self._git_repo()
        inside = os.path.join(repo, "src", "auth.py")
        outside = os.path.join(repo, "tests", "test_auth.py")
        store = _make_store(self._tmp)
        _make_session_with_writes(store, [inside, outside], working_dir=repo)
        scope = os.path.join(repo, "src", "**")
        self.assertEqual(self._scoped_paths(store, scope, repo), [inside])

    def test_scope_ignores_an_unusable_working_dir(self):
        store = _make_store(self._tmp)
        _make_session_with_writes(store, ["src/auth.py", "docs/auth.md"], working_dir=["x"])
        self.assertEqual(self._scoped_paths(store, "src/**", self._tmp), ["src/auth.py"])

    def test_format_oncall_output(self):
        from agent_trace.oncall import analyse_oncall, format_oncall
        store = _make_store(self._tmp)
        _make_session_with_writes(store, ["src/auth.py"])
        report = analyse_oncall(store, rotation_start="2099-01-01")
        buf = io.StringIO()
        format_oncall(report, out=buf)
        output = buf.getvalue()
        self.assertIn("On-Call Readiness Report", output)
        self.assertIn("2099-01-01", output)

    def test_empty_store_no_files(self):
        from agent_trace.oncall import analyse_oncall
        store = _make_store(self._tmp)
        report = analyse_oncall(store, rotation_start="2099-01-01")
        self.assertEqual(report.unread_files, [])

    def test_cli_has_oncall_command(self):
        from agent_trace.cli import build_parser
        parser = build_parser()
        args = parser.parse_args(["oncall", "--rotation-start", "2099-01-01", "--scope", "src/**"])
        self.assertEqual(args.rotation_start, "2099-01-01")
        self.assertEqual(args.scope, "src/**")


def _report(path="plain"):
    unread = UnreadFile(path=path, last_modified_by_agent=time.time(), session_id="s1",
                        lines_changed=1, reading_minutes=1.0)
    return OncallReport(rotation_start="2099-01-01", days_until_rotation=1,
                        unread_files=[unread], total_reading_minutes=1.0,
                        scope_glob="**", agent_sessions_scanned=1)


def _render(report):
    buf = io.StringIO()
    format_oncall(report, out=buf)
    return buf.getvalue()


# (label, kind, build): build(value) returns a report with value in the place
# the label names. The kinds are in tests/_escapes.py.
FORMAT_ONCALL_CASES = [
    ("file path", "text", lambda v: _report(path=v)),
]


class TestTraceTextShowsAsText(unittest.TestCase):
    """A file path in a trace can hold escape codes and line breaks. oncall
    shows them as text."""

    def test_each_value_shows_escapes_as_text(self):
        _escapes.check_each_value(self, FORMAT_ONCALL_CASES, _render)

    def test_plain_text_prints_unchanged(self):
        _escapes.check_plain_text_unchanged(self, FORMAT_ONCALL_CASES, _render)

    def test_sgr_code_shows_as_text(self):
        output = _render(_report(path="a\x1b[8mhidden"))
        self.assertIn(r"a\x1b[8mhidden", output)
        self.assertNotIn("\x1b", output)
