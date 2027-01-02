"""Tests for issue #43: on-call readiness report."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_trace.cli import build_parser
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.oncall import OncallReport, UnreadFile, analyse_oncall, cmd_oncall, format_oncall
from agent_trace.store import TraceStore

try:
    import _escapes
    from _write_calls import listed_write_calls, patch_text
except ImportError:
    from tests import _escapes
    from tests._write_calls import listed_write_calls, patch_text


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

    def test_scope_preserves_full_path_globs_for_absolute_root_session_paths(self):
        repo = self._git_repo()
        top = os.path.join(repo, "a.py")
        nested = os.path.join(repo, "src", "auth.py")
        outside = os.path.join(os.path.dirname(repo), "other", "src", "auth.py")
        store = _make_store(self._tmp)
        _make_session_with_writes(store, [top, nested, outside], working_dir=repo)
        self.assertEqual(self._scoped_paths(store, "**/src/**", repo), [nested])
        self.assertEqual(self._scoped_paths(store, "**/*.py", repo), sorted([top, nested]))
        self.assertEqual(self._scoped_paths(store, "src/**", repo), [nested])

    @unittest.skipIf(os.name == "nt", "Windows forbids newlines in paths")
    def test_worktree_names_with_line_breaks_are_not_truncated(self):
        repo = self._git_repo()
        prefix = os.path.join(os.path.realpath(self._tmp), "linked")
        worktree = self._worktree(repo, prefix + "\nsecond")
        os.makedirs(prefix)
        inside = os.path.join(worktree, "src", "auth.py")
        unrelated = os.path.join(prefix, "src", "other.py")
        store = _make_store(self._tmp)
        _make_session_with_writes(store, [inside], working_dir=worktree)
        _make_session_with_writes(store, [unrelated, "src/rel.py"], working_dir=prefix)
        self.assertEqual(self._scoped_paths(store, "src/**", repo), [inside])
        # Without -z the path is split. The worktree is left out, and the part
        # before the newline does not become a root.
        with self._older_git():
            self.assertEqual(self._scoped_paths(store, "src/**", repo), [])

    def test_scope_falls_back_to_older_git_without_nul_worktree_output(self):
        repo = self._git_repo()
        worktree = self._worktree(repo, os.path.join(self._tmp, "linked"))
        path = os.path.join(worktree, "src", "auth.py")
        store = _make_store(self._tmp)
        _make_session_with_writes(store, [path], working_dir=worktree)
        with self._older_git():
            self.assertEqual(self._scoped_paths(store, "src/**", repo), [path])

    def test_deepest_root_is_found_in_any_order(self):
        from agent_trace.oncall import _deepest_root
        roots = {"/private/var/r": "R", "/var/r": "R", "/var/r/t/one": "ONE", "c:/w": "W"}
        expected = {
            "/var/r": "R", "/var/r/a.py": "R", "/private/var/r/s/a.py": "R",
            "/var/r/t/one": "ONE", "/var/r/t/two.py": "R", "/var/r/t/one/s/a.py": "ONE",
            "/var/r2/a.py": None, "/var/a.py": None, "C:/W/src/a.py": "W", "D:/w/a.py": None,
        }
        for paths in (list(expected), list(reversed(expected))):
            cache: dict[str, str | None] = {}
            self.assertEqual(
                {path: _deepest_root(path, roots, cache) for path in paths}, expected
            )
        if os.name != "nt":
            self.assertEqual(_deepest_root("//var/r/a.py", roots, {}), "R")
        # A worktree can be the root of a file system.
        self.assertEqual(_deepest_root("/src/a.py", {"": "/"}, {}), "/")

    def test_scope_matches_relative_paths_of_a_session_below_the_root(self):
        repo = self._git_repo()
        store = _make_store(self._tmp)
        _make_session_with_writes(
            store, ["src/auth.py", "../docs/auth.md"], working_dir=os.path.join(repo, "pkg")
        )
        self.assertEqual(self._scoped_paths(store, "pkg/src/**", repo), ["src/auth.py"])
        self.assertEqual(self._scoped_paths(store, "docs/**", repo), ["../docs/auth.md"])

    def _older_git(self):
        run = subprocess.run

        def older_git(args, **kwargs):
            if args[-3:] == ["list", "--porcelain", "-z"]:
                return subprocess.CompletedProcess(args, 129, b"", b"unknown option")
            return run(args, **kwargs)

        return patch("agent_trace.oncall.subprocess.run", side_effect=older_git)

    def _worktree(self, repo: str, path: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        for args in (
            [*identity, "commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "x"],
            ["worktree", "add", "-q", "--detach", path],
        ):
            subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)
        return path

    def test_scope_matches_paths_in_another_worktree(self):
        repo = self._git_repo()
        base = os.path.realpath(self._tmp)
        # The second one is inside the repository, so the deepest root counts.
        for path in (os.path.join(base, "worktree"), os.path.join(repo, "trees", "one")):
            worktree = self._worktree(repo, path)
            inside = os.path.join(worktree, "src", "auth.py")
            outside = os.path.join(worktree, "tests", "test_auth.py")
            for working_dir in (worktree, os.path.join(worktree, "pkg"), repo):
                with self.subTest(worktree=worktree, working_dir=working_dir):
                    store = TraceStore(tempfile.mkdtemp(dir=self._tmp))
                    _make_session_with_writes(
                        store, [inside, outside], working_dir=working_dir
                    )
                    self.assertEqual(self._scoped_paths(store, "src/**", repo), [inside])

    def test_scope_leaves_out_sessions_in_other_directories(self):
        repo = self._git_repo()
        base = os.path.realpath(self._tmp)
        other = os.path.join(base, "other")
        subprocess.run(["git", "init", "-q", other], check=True, capture_output=True)
        # Another repository, a plain directory, a subdirectory and a root.
        for working_dir in (
            other, os.path.join(base, "plain"), os.path.join(repo, "pkg"),
            os.path.abspath(os.sep),
        ):
            written = os.path.join(working_dir, "src", "auth.py")
            for path in (written, "src/auth.py"):
                with self.subTest(working_dir=working_dir, path=path):
                    store = TraceStore(tempfile.mkdtemp(dir=self._tmp))
                    _make_session_with_writes(store, [path], working_dir=working_dir)
                    self.assertEqual(self._scoped_paths(store, "src/**", repo), [])

    def test_scope_matches_the_resolved_path(self):
        repo = self._git_repo()
        store = _make_store(self._tmp)
        _make_session_with_writes(
            store,
            ["src/../../x/src/q.py", repo + "/src/../../x/q.py", "docs/../src/auth.py"],
            working_dir=repo,
        )
        self.assertEqual(self._scoped_paths(store, "src/**", repo), ["docs/../src/auth.py"])
        self.assertEqual(self._scoped_paths(store, repo + "/src/**", repo), ["docs/../src/auth.py"])

    def test_scope_matches_a_checkout_reached_through_a_symlink(self):
        repo = self._git_repo()
        link = os.path.join(os.path.realpath(self._tmp), "link")
        try:
            os.symlink(repo, link, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks are not available")
        inside = os.path.join(link, "src", "auth.py")
        store = _make_store(self._tmp)
        _make_session_with_writes(
            store, [inside, os.path.join(link, "docs", "a.md")], working_dir=link
        )
        for target in (repo, link):
            self.assertEqual(self._scoped_paths(store, "src/**", target), [inside])

    def test_scope_leaves_out_absolute_paths_outside_both_directories(self):
        repo = self._git_repo()
        other = os.path.join(os.path.realpath(self._tmp), "other", "src", "auth.py")
        store = _make_store(self._tmp)
        _make_session_with_writes(store, [other], working_dir=repo)
        for scope in ("src/**", "*.py", "**/src/**"):
            self.assertEqual(self._scoped_paths(store, scope, repo), [])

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


def _add_calls(store: TraceStore, calls: list[tuple[str, dict]], timestamp: float | None = None) -> str:
    """A session that started a minute ago with these (tool name, arguments)
    calls, each at *timestamp* when given."""
    meta = SessionMeta(agent_name="test-agent", started_at=time.time() - 60)
    store.create_session(meta)
    for name, arguments in calls:
        event = TraceEvent(event_type=EventType.TOOL_CALL, session_id=meta.session_id,
                           data={"tool_name": name, "arguments": arguments})
        if timestamp is not None:
            event.timestamp = timestamp
        store.append_event(meta.session_id, event)
    return meta.session_id


class TestOncallFiles(unittest.TestCase):
    """Which files oncall lists, and what it refuses."""

    def setUp(self):
        self._tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self._tmp, True)
        self.store = TraceStore(os.path.join(self._tmp, "traces"))
        # Not a git repository, so git names no user and no commit.
        self.plain = os.path.join(self._tmp, "plain")
        os.makedirs(self.plain)

    def _listed(self, repo: str, **kwargs) -> list[str]:
        report = analyse_oncall(self.store, rotation_start="2099-01-01", repo=repo, **kwargs)
        return sorted(f.path for f in report.unread_files)

    def _run(self, *argv: str) -> tuple[int, str, str]:
        args = build_parser().parse_args(
            ["--trace-dir", os.path.join(self._tmp, "traces"), "oncall", *argv]
        )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cmd_oncall(args)
        return code, out.getvalue(), err.getvalue()

    def test_every_write_tool_names_a_file(self):
        for name, arguments in listed_write_calls("src/a.py"):
            with self.subTest(name=name):
                self.store = TraceStore(tempfile.mkdtemp(dir=self._tmp))
                _add_calls(self.store, [("Read", {"file_path": "src/read.py"}), (name, arguments)])
                self.assertEqual(self._listed(self.plain), ["src/a.py"])

    def test_a_patch_names_each_file_unless_it_failed_and_a_dry_run_none(self):
        _add_calls(self.store, [
            ("edit_file", {"path": "dry.py", "edits": [], "dryRun": True}),
            ("Bash", {"command": "echo x > shell.py"}),
            ("Write", {"file_path": "real.py", "content": "x"}),
        ])
        sid = _add_calls(self.store, [])
        for call_id, sections, result in (
            ("p1", (("Add", "new.py"), ("Update", "old.py")), {"success": True}),
            ("p2", (("Add", "refused.py"),), None),
        ):
            self.store.append_event(sid, TraceEvent(
                event_type=EventType.TOOL_CALL, session_id=sid, event_id=call_id,
                data={"tool_name": "apply_patch", "arguments": {"command": patch_text(*sections)}},
            ))
            self.store.append_event(sid, TraceEvent(
                event_type=EventType.TOOL_RESULT if result else EventType.ERROR,
                session_id=sid, parent_id=call_id, data=result or {"error": "declined"},
            ))
        self.assertEqual(self._listed(self.plain), ["new.py", "old.py", "real.py"])

    def _commit(self, repo: str, path: str, email: str, when: float) -> None:
        with open(os.path.join(repo, path), "a", encoding="utf-8") as f:
            f.write(f"{email} {when}\n")
        stamp = f"{int(when)} +0000"
        env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
        for args in (["add", "--", path],
                     ["-c", "user.name=u", "-c", f"user.email={email}",
                      "commit", "-q", "--no-gpg-sign", "-m", path]):
            subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, env=env)

    def test_a_file_you_committed_after_the_agent_wrote_it_is_still_listed(self):
        # The commit that lands the agent's change is usually made as you, so
        # it does not show that you read the file.
        repo = os.path.join(self._tmp, "repo")
        subprocess.run(["git", "init", "-q", repo], check=True, capture_output=True)
        subprocess.run(["git", "-C", repo, "config", "user.email", "me@example.com"], check=True)
        written = time.time() - 7200
        for name, email, when in (
            ("mine_before.py", "me@example.com", written - 3600),
            ("mine_after.py", "me@example.com", written + 3600),
            ("theirs_after.py", "other@example.com", written + 3600),
        ):
            self._commit(repo, name, email, when)
        paths = [os.path.join(repo, name) for name in
                 ("mine_before.py", "mine_after.py", "theirs_after.py")] + ["never.py"]
        _add_calls(self.store, [("Write", {"file_path": p, "content": "x"}) for p in paths],
                   timestamp=written)
        self.assertEqual(self._listed(repo), sorted(paths))

    def test_a_rotation_start_in_another_form_is_refused(self):
        for value in ("bogus", "2026-13-01", "25/04/2026", "2026-04-25T00:00"):
            with self.subTest(value=value):
                code, out, err = self._run("--rotation-start", value, "--since-days", "3650",
                                           "--repo", self.plain)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertEqual(err.count("\n"), 1, err)
                self.assertTrue(err.startswith("Error: cannot read --rotation-start "), err)
                self.assertIn(repr(value), err)
                with self.assertRaises(ValueError):
                    analyse_oncall(self.store, rotation_start=value)
        code, out, _ = self._run("--rotation-start", "2026-04-25", "--repo", self.plain)
        self.assertEqual(code, 0)
        self.assertIn("Rotation starts: 2026-04-25", out)

    def test_an_unreadable_session_is_counted_on_stderr(self):
        _add_calls(self.store, [("Write", {"file_path": "ok.py", "content": "x"})])
        for _ in range(2):
            broken = _add_calls(self.store, [("Write", {"file_path": "lost.py", "content": "x"})])
            with open(os.path.join(self._tmp, "traces", broken, "events.ndjson"), "a") as f:
                f.write("not json\n")
        report = analyse_oncall(self.store, rotation_start="2099-01-01", repo=self.plain)
        self.assertEqual(report.sessions_unreadable, 2)
        self.assertEqual(report.agent_sessions_scanned, 3)
        self.assertEqual([f.path for f in report.unread_files], ["ok.py"])
        code, out, err = self._run("--rotation-start", "2099-01-01", "--repo", self.plain)
        self.assertEqual(code, 0)
        self.assertEqual(err, "Skipped 2 unreadable session(s).\n")
        self.assertIn("ok.py", out)

    def test_since_days_0_reads_no_session(self):
        _add_calls(self.store, [("Write", {"file_path": "a.py", "content": "x"})])
        code, out, _ = self._run("--rotation-start", "2099-01-01", "--since-days", "0",
                                 "--repo", self.plain)
        self.assertEqual(code, 0)
        self.assertIn("Sessions scanned: 0\n", out)
        self.assertNotIn("a.py", out)
        code, out, _ = self._run("--rotation-start", "2099-01-01", "--repo", self.plain)
        self.assertIn("Sessions scanned: 1\n", out)
        self.assertIn("a.py", out)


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
