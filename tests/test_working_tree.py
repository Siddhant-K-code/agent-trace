"""Tests for the working-tree changes recorded at the start and end of a session."""

import argparse
import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
    import test_code_state
    from test_code_state import RepoCase
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401
    from tests import test_code_state
    from tests.test_code_state import RepoCase

from agent_trace import code_state, working_tree
from agent_trace.event_data import without_code_state
from agent_trace.explain import explain_session, format_explain
from agent_trace.health import cmd_health
from agent_trace.hooks import hook_main, metadata_only_data
from agent_trace.models import EventType, TraceEvent
from agent_trace.reviewability import LinkedSession, Threshold, build_report, format_text, render_markdown
from agent_trace.store import TraceStore

SESSION = "working-tree-session"
LOCAL = SESSION[:16]


class SessionCase(RepoCase):
    """Runs the hooks of one session in the repository of :class:`RepoCase`."""

    def setUp(self):
        super().setUp()
        for name in ("START_TIME_LIMIT", "END_TIME_LIMIT"):
            patcher = patch.object(working_tree, name, 60.0)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cwd = self.repo
        os.environ.pop("AGENT_STRACE_WORKING_TREE", None)  # off in the other tests
        os.environ["AGENT_TRACE_DIR"] = str(self.traces)
        self.write(".gitignore", ".agent-traces/\n")
        self.write("invoice.py", "a = 1\nb = 2\nc = 3\n")
        self.commit()

    def hook(self, *args, session=SESSION, **payload):
        payload = {"session_id": session, "cwd": str(self.cwd), **payload}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            hook_main(list(args))

    def start(self, **payload):
        self.hook("session-start", **payload)

    def end(self, **payload):
        self.hook("session-end", **payload)

    def tool(self, name, session=SESSION, **arguments):
        payload = {"tool_name": name, "tool_input": arguments, "tool_use_id": f"call-{name}"}
        self.hook("pre-tool", session=session, **payload)
        self.hook("post-tool", session=session, tool_response="ok", **payload)

    def store(self):
        return TraceStore(str(self.traces))

    def states(self, session=LOCAL):
        return [event.data.get("working_tree") for event in self.store().load_events(session)
                if event.event_type in (EventType.SESSION_START, EventType.SESSION_END)]

    def change_state_file(self, **change):
        path = next(self.traces.glob(".working-tree.*.json"))
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **change}), encoding="utf-8")

    def since_start(self):
        return self.states()[-1]["since_start"]

    def report(self, session=LOCAL):
        store = self.store()
        return working_tree.session_working_tree(store, session, store.load_events(session))

    def unrecorded(self):
        return [change.path for change in self.report().unrecorded]


class TestCapture(SessionCase):
    def test_the_state_at_the_start_and_the_end(self):
        self.write("price.py", "PRICE = 2\nTAX = 1\n")
        self.start()
        self.write("invoice.py", "a = 1\nb = 5\nc = 3\nd = 4\n")
        self.write("notes.txt", "one\ntwo\n")
        (self.repo / "old.py").unlink()
        self.end()
        start, end = self.states()
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(start, {
            "version": 1, "head": head[:12], "changes": [{"path": "price.py", "added": 2, "removed": 1}],
            "tree_digest": start["tree_digest"], "state_digest": start["state_digest"],
            "duration_ms": start["duration_ms"],
        })
        self.assertRegex(start["state_digest"], r"\A[0-9a-f]{32}\Z")
        self.assertEqual(start["state_digest"], end["state_digest"])
        changed = [
            {"path": "invoice.py", "added": 2, "removed": 1},
            {"path": "notes.txt"},
            {"path": "old.py", "added": 0, "removed": 1, "deleted": True},
        ]
        self.assertEqual(end["changes"], [*changed, {"path": "price.py", "added": 2, "removed": 1}])
        self.assertEqual(end["since_start"], changed)
        self.assertRegex(start["tree_digest"], r"\A[0-9a-f]{32}\Z")
        self.assertNotEqual(start["tree_digest"], end["tree_digest"])

    def test_nothing_changed(self):
        self.write("price.py", "PRICE = 2\n")
        self.start()
        self.end()
        start, end = self.states()
        self.assertEqual(end["since_start"], [])
        self.assertEqual(start["tree_digest"], end["tree_digest"])

    def test_no_content_and_no_blob_id_is_stored(self):
        self.write("price.py", "PRICE = 'hunter2'\n")
        self.start()
        state_file = next(self.traces.glob(".working-tree.*.json"))
        if os.name == "posix":
            self.assertEqual(state_file.stat().st_mode & 0o777, 0o600)
        self.write("invoice.py", "a = 'hunter3'\n")
        self.end()
        blob = self.git("hash-object", "price.py")
        text = (self.traces / LOCAL / "events.ndjson").read_text(encoding="utf-8")
        self.assertNotIn(blob, text)
        self.assertNotIn("hunter", text)
        self.assertNotIn("REDACTED", text)
        self.assertEqual(list(self.traces.glob(".working-tree.*")), [])

    def test_an_edit_that_keeps_the_counts_of_a_changed_file(self):
        self.write("price.py", "PRICE = 2\n")
        self.write("notes.txt", "one\n")
        self.start()
        self.write("price.py", "PRICE = 3\n")
        self.write("notes.txt", "two\n")
        self.end()
        self.assertEqual(self.since_start(), [{"path": "notes.txt"}, {"path": "price.py"}])
        start, end = self.states()
        self.assertEqual(start["changes"], end["changes"])
        self.assertNotEqual(start["tree_digest"], end["tree_digest"])

    def test_a_change_from_before_the_session_that_is_undone(self):
        self.write("price.py", "PRICE = 2\n")
        self.write("notes.txt", "one\n")
        self.start()
        self.git("checkout", "-q", "--", "price.py")
        (self.repo / "notes.txt").unlink()
        self.end()
        self.assertEqual(self.since_start(), [{"path": "notes.txt"}, {"path": "price.py"}])

    def test_a_committed_change_counts(self):
        self.write("price.py", "PRICE = 2\n")
        self.start()
        self.write("invoice.py", "a = 9\n")
        self.git("commit", "-qam", "both")
        self.write("lib/a.py", "b\n")
        self.git("commit", "-qam", "again")
        self.git("commit", "-q", "--amend", "-m", "reworded")
        self.end()
        state = self.states()[-1]
        self.assertEqual(state["changes"], [])
        # price.py was committed with the content it had at the start.
        self.assertEqual(state["since_start"], [{"path": "invoice.py"}, {"path": "lib/a.py"}])

    def test_a_revert_counts(self):
        self.write("price.py", "PRICE = 2\n")
        self.commit()
        self.start()
        self.git("revert", "--no-edit", "HEAD")
        self.end()
        self.assertEqual(self.since_start(), [{"path": "price.py"}])

    def test_what_a_pull_or_a_checkout_brings_in_does_not_count(self):
        branch = self.git("branch", "--show-current")
        self.git("checkout", "-qb", "theirs")
        self.write("price.py", "PRICE = 7\n")
        self.write("theirs.py", "x\n")
        self.commit()
        self.git("checkout", "-q", branch)
        for number, args in enumerate((("merge", "-q", "--ff-only", "theirs"), ("checkout", "-q", "theirs"),
                     ("merge", "-q", "--no-ff", "-m", "merge", "theirs"), ("cherry-pick", "theirs"))):
            with self.subTest(args=args):
                before = self.git("rev-parse", "HEAD")
                session = f"brought-in-{number}"
                self.hook("session-start", session=session)
                self.git(*args)
                self.write("invoice.py", f"{session}\n")
                self.hook("session-end", session=session)
                self.assertEqual(self.states(session)[-1]["since_start"], [{"path": "invoice.py"}])
                self.git("checkout", "-q", "-f", branch)
                self.git("reset", "-q", "--hard", before)

    def test_a_merge_with_a_conflict_does_not_count(self):
        branch = self.git("branch", "--show-current")
        self.git("checkout", "-qb", "theirs")
        self.write("price.py", "PRICE = 7\n")
        self.commit()
        self.git("checkout", "-q", branch)
        self.write("price.py", "PRICE = 5\n")
        self.commit()
        self.start()
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "theirs")
        self.git("checkout", "--theirs", "price.py")
        self.git("add", "price.py")
        self.git("commit", "-q", "--no-edit")
        self.end()
        self.assertNotEqual(self.states()[0]["head"], self.states()[1]["head"])
        self.assertEqual(self.since_start(), [])

    def test_a_reset_that_keeps_the_files_changes_nothing(self):
        self.write("price.py", "PRICE = 2\n")
        self.commit()
        self.start()
        self.git("reset", "-q", "--soft", "HEAD~1")
        self.end()
        state = self.states()[-1]
        self.assertEqual([entry["path"] for entry in state["changes"]], ["price.py"])
        self.assertEqual(state["since_start"], [])

    def test_without_a_reflog_only_uncommitted_files_count(self):
        self.git("config", "core.logAllRefUpdates", "false")
        for name in (self.repo / ".git" / "logs").rglob("*"):
            if name.is_file():
                name.unlink()
        self.start()
        self.write("price.py", "PRICE = 2\n")
        self.git("commit", "-qam", "x")
        self.write("invoice.py", "a = 9\n")
        self.end()
        self.assertEqual(self.since_start(), [{"path": "invoice.py"}])

    def test_a_file_name_that_is_not_plain_text(self):
        self.start()
        self.write("new/é ü.py", "new\n")
        self.end()
        self.assertEqual(self.since_start(), [{"path": "new/é ü.py"}])

    def test_outside_a_repository_nothing_is_recorded(self):
        # The directory for temporary files can itself be in a repository.
        with patch.object(working_tree, "git_root", return_value=None):
            self.start()
            self.end()
        self.assertEqual(self.states(), [None, None])
        self.assertIsNone(self.report())

    def test_a_directory_that_does_not_exist_records_nothing(self):
        self.cwd = self.repo / "gone"
        self.start()
        self.end()
        self.assertEqual(self.states(), [None, None])

    def test_a_large_change_is_not_listed(self):
        with patch.object(code_state, "MAX_FILES", 1):
            self.start()
            self.write("one.py", "1\n")
            self.write("two.py", "2\n")
            self.end()
        end = self.states()[-1]
        self.assertEqual(end, {"version": 1, "unavailable": "too_many_files", "duration_ms": end["duration_ms"]})

    def test_a_diff_runs_only_when_it_has_something_to_count(self):
        ran = []
        run = code_state._Git.run

        def spy(git, *args, **kwargs):
            ran.append(args[0])
            return run(git, *args, **kwargs)

        self.write("notes.txt", "x\n")
        with patch.object(code_state._Git, "run", spy):
            self.start()
            self.assertIn("status", ran)
            self.assertNotIn("diff", ran)
            self.write("price.py", "PRICE = 2\n")
            with patch.object(code_state, "MAX_FILES", 1):
                self.end()
            self.assertEqual(self.states()[-1]["unavailable"], "too_many_files")
            self.assertNotIn("diff", ran)
            self.start(source="resume")
            self.assertIn("diff", ran)

    def test_a_capture_that_takes_too_long_still_records_the_session(self):
        with patch.object(working_tree, "END_TIME_LIMIT", 0.0):
            self.start()
            self.end()
        self.assertEqual(self.states()[-1]["unavailable"], "timeout")

    def test_an_end_without_a_state_to_compare_with_is_not_captured(self):
        with patch.object(working_tree, "START_TIME_LIMIT", 0.0):
            self.start()
        with patch.object(working_tree, "record_end") as record_end:
            self.end()
        record_end.assert_not_called()
        start, end = self.states()
        self.assertEqual((start["unavailable"], end), ("timeout", None))

    def test_an_end_that_is_stopped_during_the_capture_can_be_retried(self):
        class Stopped(BaseException):
            pass

        self.start()
        self.write("price.py", "PRICE = 2\n")
        with patch.object(working_tree, "record_end", side_effect=Stopped), self.assertRaises(Stopped):
            self.end()
        self.assertIsNone(self.store().load_meta(LOCAL).ended_at)
        self.assertEqual(len(self.states()), 1)
        self.end()
        self.assertEqual(self.since_start(), [{"path": "price.py", "added": 1, "removed": 1}])
        self.end()
        self.assertEqual(len(self.states()), 2)

    def assertNoCapture(self, *options):
        with patch.object(working_tree, "record_start") as record_start, \
                patch.object(working_tree, "record_end") as record_end:
            self.hook(*options, "session-start")
            # With a state file, so that only the mode can stop the end.
            state_dir = self.traces
            state_dir.mkdir(exist_ok=True)
            (state_dir / f".working-tree.{LOCAL.encode().hex()}.json").write_text("{}", encoding="utf-8")
            self.hook(*options, "session-end")
        record_start.assert_not_called()
        record_end.assert_not_called()

    def test_metadata_only_hooks_do_not_capture(self):
        self.assertNoCapture("--metadata-only")
        self.assertEqual(self.states(), [None, None])

    def test_collector_hooks_do_not_capture(self):
        with patch("agent_trace.hooks._get_remote_endpoint", return_value="http://127.0.0.1:9"):
            self.assertNoCapture()

    def test_the_capture_can_be_turned_off(self):
        for value in ("0", " OFF "):
            with self.subTest(value=value), patch.dict(os.environ, AGENT_STRACE_WORKING_TREE=value):
                self.assertNoCapture()

    def test_a_filter_of_the_repository_is_not_run(self):
        marker = self.tmp / "ran"
        self.git("config", "filter.x.clean", f"touch '{marker}'; cat")
        self.write(".gitattributes", "*.py filter=x\n")
        self.start()
        self.assertEqual(self.states()[0]["unavailable"], "unsupported")
        self.assertFalse(marker.exists())

    def test_an_fsmonitor_command_of_the_repository_is_not_run(self):
        marker = self.tmp / "ran"
        self.git("config", "core.fsmonitor", f"touch '{marker}'; false")
        self.start()
        self.write("price.py", "PRICE = 2\n")
        self.end()
        self.assertEqual(self.since_start(), [{"path": "price.py", "added": 1, "removed": 1}])
        self.assertFalse(marker.exists())

    def test_a_diff_command_of_the_repository_is_not_run(self):
        marker = self.tmp / "ran"
        for name in ("command", "textconv"):
            self.git("config", f"diff.x.{name}", f"touch '{marker}'; true")
        self.git("config", "diff.external", f"touch '{marker}'; true")
        self.write(".gitattributes", "*.py diff=x\n")
        self.write("price.py", "PRICE = 2\n")
        self.start()
        self.assertIn({"path": "price.py", "added": 1, "removed": 1}, self.states()[0]["changes"])
        self.assertFalse(marker.exists())

    def test_the_repository_is_not_changed(self):
        self.write("price.py", "PRICE = 2\n")
        objects = self.git("count-objects")
        index = (self.repo / ".git" / "index").read_bytes()
        self.start()
        self.end()
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)
        self.assertEqual(self.git("count-objects"), objects)
        self.assertEqual(self.git("status", "--porcelain"), "M price.py")


class TestSinceStart(SessionCase):
    """What the start's state and the end's say about a file."""

    def paths(self):
        return [entry["path"] for entry in self.since_start()]

    def test_a_sensitive_file_is_compared_without_its_content_id(self):
        self.write(".env", "TOKEN=1\n")
        self.write("lib/.env", "TOKEN=1\n")
        self.write("other/.env", "TOKEN=1\n")
        self.start()
        state_file = next(self.traces.glob(".working-tree.*.json"))
        self.assertNotIn(self.git("hash-object", ".env"), state_file.read_text(encoding="utf-8"))
        self.write(".env", "TOKEN=22\n")
        (self.repo / "lib/.env").unlink()
        self.end()
        self.assertEqual(self.paths(), [".env", "lib/.env"])

    def test_a_changed_ignore_rule_does_not_change_the_files(self):
        self.write(".gitignore", ".agent-traces/\n*.dat\n")
        self.commit()
        self.write("scratch.log", "x\n")
        self.write("old.dat", "x\n")
        with patch.object(working_tree.time, "time", return_value=time.time() + 60):
            self.start()
        self.write(".gitignore", ".agent-traces/\n*.log\n")
        self.git("commit", "-qam", "ignore")
        future = time.time() + 120
        self.write("new.dat", "x\n")
        for name in (".gitignore", "new.dat"):
            os.utime(self.repo / name, (future, future))
        self.end()
        self.assertEqual(self.paths(), [".gitignore", "new.dat"])

    def test_a_file_put_back_beside_a_commit(self):
        self.write("price.py", "PRICE = 2\n")
        self.write("notes.txt", "x\n")
        self.start()
        self.git("checkout", "-q", "--", "price.py")
        (self.repo / "notes.txt").unlink()
        self.write("invoice.py", "changed\n")
        self.git("commit", "-qam", "x")
        self.end()
        self.assertEqual(self.paths(), ["invoice.py", "notes.txt", "price.py"])

    def test_a_commit_on_a_branch_without_history(self):
        self.start()
        self.git("checkout", "-q", "--orphan", "fresh")
        self.write("price.py", "PRICE = 2\n")
        self.git("commit", "-qam", "first")
        self.end()
        self.assertEqual(self.paths(), ["price.py"])

    def test_a_state_file_the_agent_changed_is_not_used(self):
        victim = self.tmp / "victim"
        victim.write_text("precious\n", encoding="utf-8")
        for change in ({"head": f"--output={victim}"}, {"head": 1}, {"reflog": -1}, {"reflog": True},
                       {"files": {"a": 1}}, {"files": []}, {"directory": None}, {"time": "x"},
                       {"files": {str(victim): "deleted"}}, {"files": {"../victim": "deleted"}},
                       {"files": {"lib/../../victim": "deleted"}}, {"files": {"C:/victim": "deleted"}},
                       {"files": {"..\\victim": "deleted"}}):
            with self.subTest(change=change):
                self.start()
                self.change_state_file(**change)
                self.write("price.py", f"{change}\n")
                self.git("commit", "-qam", "x")
                self.end()
                state = self.states()[-1]
                self.assertNotIn("since_start", state)
                self.assertNotIn("unavailable", state)
        self.assertEqual(victim.read_text(encoding="utf-8"), "precious\n")

    def test_a_state_file_that_names_another_repository_is_not_used(self):
        other = self.tmp / "other"
        shutil.copytree(self.repo, other)
        self.start()
        (other / "private.txt").write_text("x\n", encoding="utf-8")
        self.change_state_file(directory=str(other), files={})
        self.write("notes.txt", "x\n")
        self.end()
        end = self.states()[-1]
        self.assertNotIn("since_start", end)
        self.assertEqual(end["changes"], [{"path": "notes.txt"}])

    def test_a_state_file_that_names_an_outer_repository_is_not_used(self):
        # self.tmp holds the repository, as a home directory kept in git would.
        self.git("init", "-q", cwd=self.tmp)
        self.git("commit", "-q", "--allow-empty", "-m", "dotfiles", cwd=self.tmp)
        (self.tmp / "dotfile.txt").write_text("x\n", encoding="utf-8")
        self.start()
        self.change_state_file(directory=str(self.tmp), head=self.git("rev-parse", "HEAD", cwd=self.tmp), files={})
        self.end()
        end = self.states()[-1]
        self.assertNotIn("since_start", end)
        self.assertNotIn("dotfile.txt", json.dumps(end))

    @unittest.skipUnless(os.name == "posix", "needs symlinks")
    def test_a_state_file_that_names_a_link_into_another_repository_is_not_used(self):
        other = self.tmp / "other"
        shutil.copytree(self.repo, other)
        (other / "plain").mkdir()
        (other / "private.txt").write_text("x\n", encoding="utf-8")
        (self.repo / "link").symlink_to(other / "plain")
        self.start()
        self.change_state_file(directory=str(self.repo / "link"), files={})
        self.end()
        end = self.states()[-1]
        self.assertNotIn("since_start", end)
        self.assertNotIn("private.txt", json.dumps(end))

    def test_a_state_file_with_other_content_is_not_compared(self):
        self.start()
        self.write("price.py", "PRICE = 2\n")
        self.change_state_file(files={"price.py": f"100644 {self.git('hash-object', 'price.py')}"})
        self.end()
        start, end = self.states()
        self.assertEqual(end["since_start"], [])
        self.assertNotEqual(start["state_digest"], end["state_digest"])
        report = self.report()
        self.assertEqual((report.compared, report.unavailable), (False, "state_changed"))

    def test_git_reads_no_option_from_a_commit_name(self):
        victim = self.tmp / "victim"
        victim.write_text("precious\n", encoding="utf-8")
        with self.assertRaises(code_state._Unavailable):
            git = code_state._Git(str(self.repo), self.tmp, time.monotonic() + 60)
            code_state._files_since(git, f"--output={victim}")
        self.assertEqual(victim.read_text(encoding="utf-8"), "precious\n")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_pipe_as_the_state_file_does_not_block(self):
        self.start()
        path = next(self.traces.glob(".working-tree.*.json"))
        path.unlink()
        os.mkfifo(path)
        self.end()
        self.assertNotIn("since_start", self.states()[-1])


class TestRuns(SessionCase):
    def test_compact_keeps_the_first_state_and_resume_takes_a_new_one(self):
        self.start()
        self.write("price.py", "PRICE = 2\n")
        self.start(source="compact")
        self.end()
        self.assertEqual([entry["path"] for entry in self.since_start()], ["price.py"])
        # A person edits between the end and the resume.
        self.write("invoice.py", "a = 9\n")
        self.start(source="resume")
        self.write("lib/a.py", "b\n")
        self.end()
        self.assertEqual([entry["path"] for entry in self.since_start()], ["lib/a.py"])
        self.assertEqual(self.unrecorded(), ["lib/a.py", "price.py"])

    def test_a_resume_after_a_run_that_never_ended_keeps_its_state(self):
        self.start()
        self.write("first_run.py", "x\n")
        self.start(source="resume")
        self.write("second_run.py", "x\n")
        self.end()
        self.assertEqual(self.unrecorded(), ["first_run.py", "second_run.py"])
        self.assertTrue(self.report().compared)

    def test_an_end_without_a_start_state_is_not_compared(self):
        self.start()
        for name in self.traces.glob(".working-tree.*"):
            name.write_text("[]", encoding="utf-8")
        self.write("price.py", "PRICE = 2\n")
        self.end()
        self.assertNotIn("since_start", self.states()[-1])
        self.assertFalse(self.report().compared)

    def test_the_end_reads_the_repository_of_the_start(self):
        self.start()
        self.write("price.py", "PRICE = 2\n")
        self.cwd = self.tmp
        self.end()
        self.assertEqual([entry["path"] for entry in self.since_start()], ["price.py"])

    def test_the_end_reads_the_start_with_the_traces_elsewhere(self):
        self.traces = self.tmp / "traces"
        os.environ["AGENT_TRACE_DIR"] = str(self.traces)
        self.start()
        self.write("price.py", "PRICE = 2\n")
        self.end()
        self.assertEqual(self.since_start(), [{"path": "price.py", "added": 1, "removed": 1}])

    @unittest.skipUnless(os.name == "posix", "needs symlinks")
    def test_an_end_through_a_link_with_the_traces_elsewhere_is_compared(self):
        self.traces = self.tmp / "traces"
        os.environ["AGENT_TRACE_DIR"] = str(self.traces)
        (self.tmp / "link").symlink_to(self.repo)
        self.start()
        self.write("price.py", "PRICE = 2\n")
        self.cwd = self.tmp / "link"
        self.end()
        self.assertEqual(self.since_start(), [{"path": "price.py", "added": 1, "removed": 1}])

    def test_an_end_with_a_source_is_compared(self):
        self.start()
        self.write("price.py", "PRICE = 2\n")
        self.end(source="resume")
        self.assertEqual(self.since_start(), [{"path": "price.py", "added": 1, "removed": 1}])

    def test_an_erased_session_leaves_no_state(self):
        self.start()
        self.assertEqual(len(list(self.traces.glob(".working-tree.*"))), 1)
        shutil.rmtree(self.traces / LOCAL)
        self.store()._cleanup_deleted_hook_state({LOCAL})
        self.assertEqual(list(self.traces.glob(".working-tree.*")), [])


# A session-end hook whose working-tree capture is still running git when it is stopped.
_STOPPED_END_HOOK = """\
import io, signal, sys
sys.path.insert(0, sys.argv[1])
from agent_trace import working_tree
from agent_trace.hooks import hook_main
for signum in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, signal.SIG_DFL)
working_tree.END_TIME_LIMIT = 600.0
sys.stdin = io.StringIO(sys.argv[2])
hook_main(["session-end"])
"""


@unittest.skipUnless(os.name == "posix", "needs POSIX signals, process groups and FIFOs")
class TestStoppedEndHook(SessionCase):
    """Git and the temporary directory do not outlive a session-end hook that the agent stops.

    The helpers are those of ``test_code_state.TestStoppedHook``.
    """

    WAIT = 8.0  # seconds, for what takes about one
    logged = test_code_state.TestStoppedHook.logged
    wait_until = test_code_state.TestStoppedHook.wait_until
    kill_left = test_code_state.TestStoppedHook.kill_left
    reap = test_code_state.TestStoppedHook.end

    def setUp(self):
        super().setUp()
        self.start()
        # Records the PID and the arguments of every git command of the end hook.
        self.log = self.tmp / "git.log"
        commands = self.tmp / "bin"
        commands.mkdir()
        (commands / "git").write_text(
            f'#!/bin/sh\necho "$$ $*" >> {shlex.quote(str(self.log))}\n'
            f'exec {shlex.quote(shutil.which("git"))} "$@"\n'
        )
        (commands / "git").chmod(0o755)
        self.path = f"{commands}{os.pathsep}{os.environ['PATH']}"
        # "git status" waits to open it until something opens it to write.
        self.fifo = self.tmp / "excludes"
        os.mkfifo(self.fifo)
        self.git("config", "core.excludesFile", str(self.fifo))
        self.addCleanup(self.kill_left)

    def stop_end(self, signum):
        """Send *signum* to a session-end hook while its git waits.

        Returns the hook's exit status, git's PID and the hook's TMPDIR.
        """
        temporary = self.tmp / f"tmp-{signum.name}"
        temporary.mkdir()
        payload = json.dumps({"session_id": SESSION, "cwd": str(self.cwd)})
        hook = subprocess.Popen(
            [sys.executable, "-I", "-c", _STOPPED_END_HOOK, test_code_state.SRC, payload],
            env={**os.environ, "PATH": self.path, "TMPDIR": str(temporary)},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(self.reap, hook)
        self.assertTrue(
            self.wait_until(lambda: any(map(test_code_state.running, self.logged(command="status")))),
            "git status did not start",
        )
        git = self.logged(command="status")[0]
        hook.send_signal(signum)
        hook.communicate(timeout=self.WAIT)
        return hook.returncode, git, temporary

    def left(self, temporary):
        return [path.name for path in temporary.glob("agent-strace-*")]

    def test_sigterm_ends_the_capture_and_then_the_hook(self):
        returncode, git, temporary = self.stop_end(signal.SIGTERM)
        self.assertEqual(returncode, -signal.SIGTERM)
        self.assertEqual(self.left(temporary), [])  # removed before the hook exits
        self.assertTrue(self.wait_until(lambda: not test_code_state.running(git)), "git outlived the hook")
        # The session is still open, so the agent's retry ends it.
        os.unlink(self.fifo)
        self.end()
        self.assertEqual(self.since_start(), [])

    def test_after_sigkill_the_group_does_the_same(self):
        returncode, git, temporary = self.stop_end(signal.SIGKILL)
        self.assertEqual(returncode, -signal.SIGKILL)
        self.assertTrue(self.wait_until(lambda: not test_code_state.running(git)), "git outlived the hook")
        self.assertTrue(self.wait_until(lambda: not self.left(temporary)), self.left(temporary))


class TestUnrecorded(SessionCase):
    def test_the_edit_of_a_heredoc_is_reported(self):
        self.start()
        # newline keeps Windows from rewriting every line with CRLF.
        script = ("s=open('invoice.py').read()\n"
                  "open('invoice.py','w',newline='\\n').write(s.replace('b = 2','b = 5'))\n")
        self.tool("Bash", command=f"python3 - <<'E'\n{script}E\npython3 -m pytest -q 2>&1|tail -3")
        subprocess.run([sys.executable, "-c", script], cwd=self.repo, check=True)
        self.end()
        change, = self.report().unrecorded
        self.assertEqual(change.to_dict(), {"path": "invoice.py", "added": 1, "removed": 1})

    def test_a_file_event_covers_its_path_only(self):
        self.start()
        for name in ("price.py", "lib/a.py", "invoice.py", "notes.txt"):
            self.write(name, "changed\n")
        self.tool("Edit", file_path=str(self.repo / "price.py"), old_string="a", new_string="b")
        self.tool("Write", file_path="lib/a.py", content="changed\n")
        self.hook("file-write", file_path="notes.txt")
        self.end()
        self.assertEqual(self.unrecorded(), ["invoice.py"])

    def test_paths_from_a_directory_in_the_repository(self):
        self.write("api/a.py", "a\n")
        self.write("web/a.py", "a\n")
        self.commit()
        self.cwd = self.repo / "api"
        self.start()
        for name in ("api/a.py", "web/a.py", "price.py"):
            self.write(name, "changed\n")
        self.tool("Edit", file_path="a.py", old_string="a", new_string="b")
        self.tool("Edit", file_path=str(self.repo / "price.py"), old_string="a", new_string="b")
        self.end()
        self.assertEqual(self.states()[-1]["directory"], "api")
        self.assertEqual(self.unrecorded(), ["web/a.py"])

    @unittest.skipUnless(os.name == "posix", "needs symlinks")
    def test_a_repository_named_through_a_symlink(self):
        (self.tmp / "link").symlink_to(self.repo)
        self.cwd = self.tmp / "link"
        self.start()
        self.write("price.py", "changed\n")
        self.write("invoice.py", "changed\n")
        self.tool("Edit", file_path=str(self.repo / "price.py"), old_string="a", new_string="b")
        self.tool("Edit", file_path=str(self.cwd / "invoice.py"), old_string="a", new_string="b")
        self.end()
        self.assertEqual(self.unrecorded(), [])

    @unittest.skipUnless(os.name == "posix", "needs symlinks")
    def test_a_directory_named_through_a_symlink(self):
        self.write("api/a.py", "a\n")
        self.commit()
        (self.tmp / "link").symlink_to(self.repo / "api")
        self.cwd = self.tmp / "link"
        self.start()
        self.write("api/a.py", "changed\n")
        self.tool("Edit", file_path=str(self.cwd / "a.py"), old_string="a", new_string="b")
        self.end()
        self.assertEqual(self.unrecorded(), [])

    @unittest.skipUnless(os.name == "posix", "needs symlinks")
    def test_an_edit_through_a_tracked_symlink(self):
        (self.repo / "CLAUDE.md").symlink_to("price.py")
        (self.repo / "shared").symlink_to("lib")
        (self.repo / "outside").symlink_to(self.tmp)
        self.commit()
        self.start()
        self.write("price.py", "changed\n")
        self.write("lib/a.py", "changed\n")
        self.write("invoice.py", "changed\n")
        self.tool("Edit", file_path=str(self.repo / "CLAUDE.md"), old_string="a", new_string="b")
        self.tool("Edit", file_path="shared/a.py", old_string="a", new_string="b")
        self.end()
        self.assertEqual(self.unrecorded(), ["invoice.py"])

    def test_an_edit_outside_the_repository_does_not_hide_one_inside(self):
        self.start()
        self.write("price.py", "changed\n")
        self.tool("Edit", file_path=str(self.tmp / "elsewhere" / "price.py"), old_string="a", new_string="b")
        self.end()
        self.assertEqual(self.unrecorded(), ["price.py"])

    def test_case_does_not_count(self):
        self.start()
        self.write("price.py", "changed\n")
        self.tool("Edit", file_path=str(self.repo / "Price.py"), old_string="a", new_string="b")
        self.end()
        self.assertEqual(self.unrecorded(), [])

    def test_a_resume_in_another_directory(self):
        self.write("api/a.py", "a\n")
        self.commit()
        self.start()
        self.end()
        self.cwd = self.repo / "api"
        self.start(source="resume")
        self.write("api/a.py", "changed\n")
        self.tool("Edit", file_path="a.py", old_string="a", new_string="b")
        self.end()
        self.assertEqual(self.unrecorded(), [])

    def test_damaged_events_beside_a_state(self):
        self.start()
        self.write("price.py", "changed\n")
        self.write("invoice.py", "changed\n")
        self.tool("Edit", file_path=str(self.repo / "price.py"), old_string="a", new_string="b")
        self.end()
        path = self.traces / LOCAL / "events.ndjson"
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for line in lines:
            if line["event_type"] == "tool_call":
                line["timestamp"] = None
        for kind in ("session_start", "tool_call"):
            for data in ([], "x", None):
                with self.subTest(kind=kind, data=data):
                    damaged = {**lines[0], "event_type": kind, "event_id": "damaged", "data": data}
                    path.write_text("".join(json.dumps(line) + "\n" for line in [damaged, *lines]), encoding="utf-8")
                    self.assertEqual(self.unrecorded(), ["invoice.py"])

    def test_a_shell_redirect_is_marked(self):
        self.start()
        self.write("notes.txt", "x\n")
        self.tool("Bash", command="echo x > notes.txt")
        self.end()
        change, = self.report().unrecorded
        self.assertEqual(change.to_dict(), {"path": "notes.txt", "shell_target": True})
        self.assertEqual(change.describe(), " (shell redirect)")

    def test_a_write_in_a_subagents_session_counts(self):
        self.start()
        self.write("price.py", "changed\n")
        self.write("invoice.py", "changed\n")
        self.tool("Edit", session="child-session-id", file_path=str(self.repo / "price.py"),
                  old_string="a", new_string="b")
        self.end()
        self.assertEqual(self.unrecorded(), ["invoice.py", "price.py"])
        self.store().link_parent("child-session-id"[:16], LOCAL)
        self.assertEqual(self.unrecorded(), ["invoice.py"])

    def test_damaged_states_are_skipped(self):
        def report(*states):
            return working_tree.working_tree_report([
                TraceEvent(EventType.SESSION_END, data={"working_tree": state}) for state in states
            ])

        self.assertIsNone(report([], "x", None))
        found = report({"since_start": [1, {"path": 2}, {"path": "a", "added": "x", "removed": None}]})
        self.assertEqual([change.path for change in found.unrecorded], ["a"])
        self.assertFalse(report({"since_start": "x"}).compared)


class TestReaders(SessionCase):
    def changed_session(self):
        self.start()
        self.write("invoice.py", "a = 1\nb = 5\nc = 3\n")
        self.write("notes.txt", "x\n")
        self.tool("Bash", command="python3 fix.py; echo x > notes.txt")
        self.end()

    def run_command(self, command, **args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            command(argparse.Namespace(trace_dir=str(self.traces), session_id=LOCAL, **args))
        return out.getvalue()

    def explain(self):
        out = io.StringIO()
        format_explain(explain_session(self.store(), LOCAL), out)
        return out.getvalue()

    def test_explain(self):
        self.changed_session()
        self.assertIn(
            "Files touched: 0 read, 0 written\n"
            "Changed with no file event (2): invoice.py (+1 -1), notes.txt (shell redirect)\n",
            self.explain(),
        )

    def test_explain_shows_five_files(self):
        self.start()
        for number in range(7):
            self.write(f"new{number}.txt", "x\n")
        self.end()
        self.assertIn("(7): new0.txt, new1.txt, new2.txt, new3.txt, new4.txt (+2 more)\n", self.explain())

    def test_explain_is_unchanged_without_a_finding(self):
        self.start()
        self.end()
        self.assertNotIn("no file event", self.explain())

    def test_health(self):
        self.changed_session()
        self.assertIn(
            "Files:     2 files changed with no file event\n"
            "  - invoice.py (+1 -1)\n  - notes.txt (shell redirect)\n",
            self.run_command(cmd_health),
        )
        payload = json.loads(self.run_command(cmd_health, format="json"))
        self.assertEqual(payload["working_tree"], {
            "compared": True, "unavailable": None, "unrecorded_change": [
                {"path": "invoice.py", "added": 1, "removed": 1}, {"path": "notes.txt", "shell_target": True},
            ],
        })

    def test_health_does_not_grade_it(self):
        self.changed_session()
        graded = json.loads(self.run_command(cmd_health, format="json"))
        with patch("agent_trace.health.session_working_tree", return_value=None):
            plain = json.loads(self.run_command(cmd_health, format="json"))
        del graded["working_tree"]
        self.assertEqual(graded, plain)

    def test_health_says_when_nothing_was_compared(self):
        with patch.object(working_tree, "START_TIME_LIMIT", 0.0):
            self.start()
        self.assertIn("Files:     not compared (timeout)\n", self.run_command(cmd_health))

    def review(self, *sessions):
        return build_report(self.store(), [LinkedSession(session, "explicit") for session in sessions], Threshold())

    def test_review_lists_it_in_scope_without_grading_it(self):
        self.changed_session()
        report = self.review(LOCAL)
        scope = next(finding for finding in report.findings if finding.name == "scope")
        self.assertEqual(scope.facts["unrecorded_change"], [{"path": "invoice.py", "session_id": LOCAL}])
        with patch("agent_trace.reviewability.session_working_tree", return_value=None):
            plain = next(finding for finding in self.review(LOCAL).findings if finding.name == "scope")
        self.assertEqual((scope.status, scope.confidence, scope.detail), (plain.status, plain.confidence, plain.detail))
        out = io.StringIO()
        format_text(report, out)
        self.assertIn("  Changed during the session with no recorded write: invoice.py\n", out.getvalue())
        self.assertIn("Changed during the session with no recorded write: `invoice.py`", render_markdown(report))

    def test_review_of_a_pull_request_lists_only_its_files(self):
        self.start()
        self.write("invoice.py", "changed\n")
        self.write("scratch.txt", "x\n")
        self.end()
        report = build_report(
            self.store(), [LinkedSession(LOCAL, "explicit")], Threshold(), changed_files=["invoice.py"],
        )
        scope = next(finding for finding in report.findings if finding.name == "scope")
        self.assertEqual(scope.facts["unrecorded_change"], [{"path": "invoice.py", "session_id": LOCAL}])

    def test_review_of_a_pull_request_lists_a_deleted_file(self):
        self.start()
        self.git("rm", "-q", "old.py")
        self.write("invoice.py", "changed\n")
        self.git("commit", "-qam", "x")
        self.end()
        # The changed files of a pull request leave deleted ones out.
        report = build_report(
            self.store(), [LinkedSession(LOCAL, "explicit")], Threshold(), changed_files=["invoice.py"],
        )
        scope = next(finding for finding in report.findings if finding.name == "scope")
        self.assertEqual([entry["path"] for entry in scope.facts["unrecorded_change"]], ["invoice.py", "old.py"])

    def test_review_counts_the_write_of_another_linked_session(self):
        self.start()
        self.write("invoice.py", "changed\n")
        self.hook("session-start", session="another-session-id")
        self.tool("Edit", session="another-session-id", file_path=str(self.repo / "invoice.py"),
                  old_string="a", new_string="b")
        self.end()
        report = self.review(LOCAL, "another-session-id"[:16])
        scope = next(finding for finding in report.findings if finding.name == "scope")
        self.assertNotIn("unrecorded_change", scope.facts)

    def test_shared_copies_leave_it_out(self):
        self.assertEqual(without_code_state({"working_tree": {"head": "x"}, "source": "startup"}),
                         {"source": "startup"})
        kept, omitted = metadata_only_data({"working_tree": {"head": "x", "changes": [{"path": "a"}]}})
        self.assertTrue(omitted)
        self.assertEqual(kept["working_tree"], {"head": "[OMITTED]", "changes": "[OMITTED]"})


if __name__ == "__main__":
    unittest.main()
