"""Tests for the code state recorded around a test or check."""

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
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import cli, code_state, opencode_setup
from agent_trace.anonymize import anonymize_session
from agent_trace.compliance import _human_oversight_points, _summarise
from agent_trace.cost import _event_tokens
from agent_trace.event_data import without_code_state
from agent_trace.evidence_packet import build_evidence_packet
from agent_trace.hooks import hook_main
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.otlp import session_to_otlp, session_to_otlp_genai
from agent_trace.postmortem import _event_text
from agent_trace.replay import replay_to_html, replay_to_html_diff
from agent_trace.setup_verify import _command_and_mode
from agent_trace.share import render_html
from agent_trace.store import TraceStore

POSIX = os.name == "posix"
SRC = str(Path(__file__).resolve().parent.parent / "src")


def running(pid):
    """Return whether process *pid* has not exited. A zombie has."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # an orphan stays a zombie where nothing reaps it, as in some containers
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return True


class RepoCase(unittest.TestCase):
    """A repository with one commit, away from the user's git config."""

    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("GIT_", "AGENT_TRACE", "AGENT_STRACE_ENDPOINT", "AGENT_STRACE_NO_REDACT"))}
        env.update(
            HOME=str(self.tmp), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
        )
        for patcher in (
            patch.dict(os.environ, env, clear=True),
            # A busy test machine must not turn a result into "timeout".
            patch.object(code_state, "TIME_LIMIT", 60.0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.traces = self.repo / ".agent-traces"
        self.git("init", "-q")
        self.write("price.py", "PRICE = 1\n")
        self.write("old.py", "old\n")
        self.write("lib/a.py", "a\n")
        self.commit()

    def git(self, *args, cwd=None, **kwargs):
        done = subprocess.run(["git", *args], cwd=cwd or self.repo, capture_output=True, check=True, **kwargs)
        return done.stdout.decode("utf-8").strip()

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    def user_config(self, name, value):
        os.environ["GIT_CONFIG_GLOBAL"] = str(self.tmp / "gitconfig")
        self.git("config", "--global", name, value)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "x")

    def capture(self, directory=None, traces=None):
        return code_state.capture(directory or self.repo, traces or self.traces)

    def commit_all_tree(self):
        """The tree git itself makes of the working files."""
        self.git("add", "-A")
        return self.git("write-tree")

    def assertUnavailable(self, reason, state):
        self.assertEqual(state, {"version": 1, "unavailable": reason, "duration_ms": state["duration_ms"]})
        self.assertIn(reason, code_state.REASONS)
        self.assertIsInstance(state["duration_ms"], int)


# ---------------------------------------------------------------------------
# One capture
# ---------------------------------------------------------------------------

class TestCapture(RepoCase):
    def test_a_clean_tree_is_the_tree_of_head(self):
        state = self.capture()
        self.assertEqual(state, {
            "version": 1, "base": self.git("rev-parse", "HEAD"), "tree": self.git("rev-parse", "HEAD^{tree}"),
            "files": [], "duration_ms": state["duration_ms"],
        })

    def test_every_kind_of_change_matches_what_git_would_commit(self):
        self.write("price.py", "PRICE = 4\n")
        (self.repo / "old.py").unlink()
        self.write("staged.py", "one\n")
        self.git("add", "staged.py")
        self.write("staged.py", "two\n")
        self.write("new/é ü.py", "new\n")
        self.write(".gitignore", "*.log\n")
        self.write("run.log", "ignored\n")
        shutil.rmtree(self.repo / "lib")
        self.write("lib", "now a file\n")
        state = self.capture()
        self.assertEqual(state["tree"], self.commit_all_tree())
        files = {entry.pop("path"): entry for entry in state["files"]}
        self.assertEqual(files["old.py"], {"deleted": True})
        self.assertEqual(files["lib/a.py"], {"deleted": True})
        for name in ("price.py", "staged.py", "new/é ü.py", ".gitignore", "lib"):
            self.assertEqual(files[name], {"mode": "100644", "blob": self.git("rev-parse", f":{name}")})
        self.assertEqual(len(files), 7)

    @unittest.skipUnless(POSIX, "needs POSIX modes and symlinks")
    def test_modes_and_symlinks(self):
        (self.repo / "price.py").chmod(0o755)
        (self.repo / "link").symlink_to("price.py")
        (self.repo / "tab\tname").write_text("x")
        state = self.capture()
        self.assertEqual(state["tree"], self.commit_all_tree())
        self.assertEqual({entry["path"]: entry["mode"] for entry in state["files"]},
                         {"price.py": "100755", "link": "120000", "tab\tname": "100644"})

    def test_an_edit_in_the_same_second_as_the_index_is_seen(self):
        # Same size and same time as the entry in the index, so git has only
        # the index's own time to tell that the entry may be stale.
        path = self.repo / "price.py"
        moment = int(time.time()) - 5
        os.utime(path, (moment, moment))
        self.git("add", "price.py")
        os.utime(self.repo / ".git" / "index", (moment, moment))
        self.git("config", "core.trustctime", "false")
        path.write_bytes(b"PRICE = 4\n")
        os.utime(path, (moment, moment))
        self.assertEqual([entry["path"] for entry in self.capture()["files"]], ["price.py"])

    def test_a_merge_conflict(self):
        self.git("checkout", "-qb", "other")
        self.write("price.py", "PRICE = 2\n")
        self.commit()
        self.git("checkout", "-q", "-")
        self.write("price.py", "PRICE = 3\n")
        self.commit()
        merge = subprocess.run(["git", "merge", "other"], cwd=self.repo, capture_output=True)
        self.assertNotEqual(merge.returncode, 0)
        state = self.capture()
        self.assertEqual(state["tree"], self.commit_all_tree())
        self.assertEqual([entry["path"] for entry in state["files"]], ["price.py"])

    @unittest.skipUnless(POSIX, "needs symlinks")
    def test_a_directory_replaced_by_a_symlink(self):
        self.write("packages/a/x.py", "a\n")
        self.write("packages/b/x.py", "b\n")
        self.commit()
        shutil.rmtree(self.repo / "packages" / "a")
        (self.repo / "packages" / "a").symlink_to("b")
        state = self.capture()
        self.assertEqual(state["tree"], self.commit_all_tree())
        self.assertEqual({entry["path"]: entry.get("mode") for entry in state["files"]},
                         {"packages/a": "120000", "packages/a/x.py": None})

    def test_only_a_deletion(self):
        (self.repo / "old.py").unlink()
        state = self.capture()
        self.assertEqual(state["files"], [{"path": "old.py", "deleted": True}])
        self.assertEqual(state["tree"], self.commit_all_tree())

    def test_line_endings_and_filters_apply_as_in_a_commit(self):
        self.write(".gitattributes", "*.txt text eol=crlf\n*.up filter=upper\n")
        self.user_config("filter.upper.clean", "tr a-z A-Z")
        self.write("a.txt", "one\r\ntwo\r\n")
        self.write("b.up", "shout\n")
        state = self.capture()
        self.assertEqual(state["tree"], self.commit_all_tree())
        self.assertEqual(self.git("cat-file", "blob", ":b.up"), "SHOUT")

    def test_the_config_is_copied_with_the_same_meaning(self):
        self.git("config", "a.plain", "x")
        self.git("config", "a.B c\"d\\e.f.key", ' lead "q" \\ # ; \t end\r\nline ')
        self.git("config", "--add", "a.plain", "é")
        with (self.repo / ".git" / "config").open("a", encoding="utf-8") as file:
            file.write("[a]\n\tnovalue\n\tempty =\n[a \"\"]\n\tkey = 1\n")
        listed = ["git", *code_state._LIST_SETTINGS]
        settings = code_state._settings(subprocess.run(listed, cwd=self.repo, capture_output=True, check=True).stdout)
        copy = self.tmp / "copy"
        copy.write_bytes(code_state._config_file(settings))
        copied = code_state._settings(
            subprocess.run([*listed, "--file", str(copy)], cwd=self.tmp, capture_output=True, check=True).stdout
        )
        self.assertEqual([setting[1:] for setting in copied],
                         [setting[1:] for setting in settings if setting[1] != b"core.bare"])
        self.assertIn((b"a.novalue", None), [setting[1:] for setting in copied])

    def test_settings_for_the_path_of_the_repository_apply(self):
        # The user's config, on a condition that a copy elsewhere does not meet.
        included = self.tmp / "work.gitconfig"
        self.git("config", "--file", str(included), "filter.upper.clean", "tr a-z A-Z")
        self.user_config(f"includeIf.gitdir:{self.repo.as_posix()}/.path", str(included))
        self.write(".git/info/attributes", "*.up filter=upper\n")
        self.write(".git/info/exclude", "*.log\n")
        self.write("b.up", "shout\n")
        self.write("run.log", "ignored\n")
        state = self.capture()
        self.assertEqual([entry["path"] for entry in state["files"]], ["b.up"])
        self.assertEqual(state["tree"], self.commit_all_tree())
        self.assertEqual(self.git("cat-file", "blob", ":b.up"), "SHOUT")

    def test_a_split_index_and_sha256(self):
        self.git("update-index", "--split-index")
        self.assertTrue(list((self.repo / ".git").glob("sharedindex.*")))
        self.write("price.py", "PRICE = 4\n")
        self.git("add", "price.py")
        self.write("new.py", "n\n")
        state = self.capture()
        self.assertEqual(len(state["files"]), 2)
        self.assertEqual(state["tree"], self.commit_all_tree())
        other = self.tmp / "sha256"
        self.git("init", "-q", "--object-format=sha256", str(other))
        self.git("commit", "-q", "--allow-empty", "-m", "x", cwd=other)
        (other / "a.py").write_text("a\n")
        state = self.capture(other)
        self.git("add", "-A", cwd=other)
        self.assertEqual(state["tree"], self.git("write-tree", cwd=other))

    def test_a_sensitive_file_has_no_blob(self):
        self.write(".env.local", "KEY=1\n")
        self.write("deploy/prod.key", "k\n")
        self.assertEqual(self.capture()["files"], [
            {"path": ".env.local", "omitted": "sensitive"}, {"path": "deploy/prod.key", "omitted": "sensitive"},
        ])

    def test_a_direnv_file_has_no_blob_as_a_dotenv_file_has_none(self):
        self.write(".envrc", "export A=1\n")
        self.write("svc/.envrc", "dotenv\n")
        self.write("docs/envrc.md", "notes\n")
        self.commit()
        self.write(".envrc", "export A=2\n")
        self.write("svc/.envrc", "dotenv .env.local\n")
        self.write("docs/envrc.md", "more notes\n")
        state = self.capture()
        files = {entry.pop("path"): entry for entry in state["files"]}
        self.assertEqual(files, {
            ".envrc": {"omitted": "sensitive"}, "svc/.envrc": {"omitted": "sensitive"},
            "docs/envrc.md": {"mode": "100644", "blob": self.git("hash-object", "docs/envrc.md")},
        })
        # Only the list leaves the blob out. The tree still holds the file.
        self.assertEqual(state["tree"], self.commit_all_tree())

    def test_the_trace_directory_is_left_out(self):
        clean = self.capture()["tree"]
        self.write(".agent-traces/s1/events.ndjson", "{}\n")
        self.assertEqual((self.capture()["tree"], self.capture()["files"]), (clean, []))
        self.git("add", "-A")  # staged, not committed
        self.assertEqual((self.capture()["tree"], self.capture()["files"]), (clean, []))
        self.write("price.py", "PRICE = 4\n")
        self.assertEqual([entry["path"] for entry in self.capture()["files"]], ["price.py"])
        # Committed sessions change after every capture too.
        self.commit()
        committed = self.capture()["tree"]
        self.write(".agent-traces/s1/events.ndjson", "{}\n{}\n")
        self.write(".agent-traces-notes", "not a trace\n")
        state = self.capture()
        self.assertEqual([entry["path"] for entry in state["files"]], [".agent-traces-notes"])
        (self.repo / ".agent-traces-notes").unlink()
        self.assertEqual(self.capture()["tree"], committed)
        self.git("add", "-A")
        self.assertEqual(self.capture()["tree"], committed)
        self.git("rm", "-rqf", "--cached", ".agent-traces")
        self.assertEqual(self.capture()["tree"], committed)
        self.git("reset", "-q")
        self.assertEqual(len(self.capture(traces=self.tmp / "elsewhere")["files"]), 1)

    def test_a_conflict_in_the_trace_directory(self):
        for branch in ("one", "two"):
            self.git("checkout", "-qb", branch, "HEAD" if branch == "one" else "HEAD~1")
            self.write(".agent-traces/s1/events.ndjson", branch)
            self.commit()
        expected = self.capture()["tree"]
        merge = subprocess.run(["git", "merge", "one"], cwd=self.repo, capture_output=True)
        self.assertNotEqual(merge.returncode, 0)
        state = self.capture()
        self.assertEqual((state["tree"], state["files"]), (expected, []))

    def test_another_repository_inside_is_left_out(self):
        clean = self.capture()["tree"]
        nested = self.repo / "vendor"
        nested.mkdir()
        self.git("init", "-q", cwd=nested)
        (nested / "x.py").write_text("x\n")
        state = self.capture()
        self.assertEqual((state["tree"], state["files"]), (clean, []))

    def test_a_subdirectory_and_a_linked_worktree(self):
        self.write("price.py", "PRICE = 4\n")
        self.assertEqual(self.capture(self.repo / "lib")["files"], self.capture()["files"])
        linked = self.tmp / "linked"
        self.git("worktree", "add", "-q", str(linked))
        (linked / "old.py").unlink()
        self.assertEqual(self.capture(linked)["files"], [{"path": "old.py", "deleted": True}])

    @unittest.skipUnless(POSIX, "needs symlinks")
    def test_a_link_to_another_repository_records_that_one(self):
        other = self.tmp / "other"
        (other / "lib").mkdir(parents=True)
        self.git("init", "-q", cwd=other)
        (other / "lib" / "b.py").write_text("b\n")
        self.git("add", "-A", cwd=other)
        self.git("commit", "-qm", "x", cwd=other)
        (self.repo / "shared").symlink_to(other / "lib")
        self.assertEqual(self.capture(self.repo / "shared")["base"], self.git("rev-parse", "HEAD", cwd=other))

    def test_the_repository_is_not_written(self):
        hook = self.repo / ".git" / "hooks" / "post-index-change"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\ntouch ran\n")
        hook.chmod(0o755)
        self.git("config", "core.splitIndex", "true")
        self.write("price.py", "PRICE = 4\n")
        self.write("new.py", "n\n")

        def snapshot():
            return {
                str(path): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else b"")
                for path in sorted(self.repo.rglob("*"))
            }

        before = snapshot()
        self.assertEqual(len(self.capture()["files"]), 2)
        self.assertEqual(snapshot(), before)

    def test_git_variables_of_the_agent_do_not_redirect_it(self):
        other = self.tmp / "other"
        other.mkdir()
        self.git("init", "-q", cwd=other)
        expected = self.capture()["tree"]
        with patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_INDEX_FILE": str(other / "i")}):
            self.assertEqual(self.capture()["tree"], expected)


class TestUnavailable(RepoCase):
    def test_no_repository_or_no_commit(self):
        self.assertUnavailable("not_a_repository", self.capture(self.tmp))
        empty = self.tmp / "empty"
        empty.mkdir()
        self.git("init", "-q", cwd=empty)
        self.assertUnavailable("unsupported", self.capture(empty))

    def test_a_directory_that_is_gone(self):
        # Its parent is in this repository, but the files that ran may not be.
        self.assertUnavailable("unsupported", self.capture(self.repo / "gone"))

    def test_an_interrupt_does_not_lose_the_event(self):
        with patch.object(code_state, "_capture", side_effect=KeyboardInterrupt):
            self.assertUnavailable("git_error", self.capture())

    def test_entries_that_hide_changes_from_git(self):
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag):
                self.git("update-index", f"--{flag}", "price.py")
                self.assertUnavailable("unsupported", self.capture())
                self.git("update-index", f"--no-{flag}", "price.py")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.git('rev-parse', 'HEAD')},sub")
        self.assertUnavailable("unsupported", self.capture())

    def test_a_command_in_the_config_of_the_repository_is_not_run(self):
        ran = self.tmp / "ran"
        command = f"touch '{ran.as_posix()}'; cat"
        included = self.tmp / "included"
        included.write_text(f'[filter "a"]\n\tclean = "{command}"\n')
        self.write("price.py", "PRICE = 4\n")
        self.git("config", "extensions.worktreeConfig", "true")
        for attributes in (".gitattributes", ".git/info/attributes"):
            self.write(attributes, "* filter=a\n")
            for setting in (
                ("filter.a.clean", command), ("filter.a.process", command), ("include.path", str(included)),
                ("--worktree", "filter.a.clean", command), ("filter.A b.c.clean", command),
            ):
                with self.subTest(attributes=attributes, setting=setting):
                    self.git("config", *setting)
                    self.assertUnavailable("unsupported", self.capture())
                    with patch.dict(os.environ, {"GIT_CONFIG": os.devnull}):
                        self.assertUnavailable("unsupported", self.capture())
                    self.assertFalse(ran.exists())
                    self.git("config", *setting[:-2], "--unset", setting[-2])
            (self.repo / attributes).unlink()
        self.assertIn("tree", self.capture())

    def test_commands_that_other_settings_of_the_repository_add(self):
        # Git LFS runs an extension inside its own, globally installed filter.
        self.git("config", "lfs.extension.a.clean", "cat")
        self.assertUnavailable("unsupported", self.capture())
        self.git("config", "--unset", "lfs.extension.a.clean")
        # Git 2.54 runs hooks from the config. Updating an index causes one event.
        self.git("config", "hook.a.command", "cat")
        self.git("config", "hook.a.event", "pre-commit")
        self.assertIn("tree", self.capture())
        self.git("config", "--add", "hook.a.event", "post-index-change")
        self.assertUnavailable("unsupported", self.capture())
        self.git("config", "--unset-all", "hook.a.event")
        self.user_config("hook.a.event", "post-index-change")
        self.assertUnavailable("unsupported", self.capture())
        self.git("config", "--unset", "hook.a.command")
        self.user_config("hook.a.command", "cat")
        self.assertIn("tree", self.capture())
        # A hook command from the user's config, turned on by the repository's.
        self.user_config("hook.a.enabled", "false")
        self.git("config", "hook.a.enabled", "true")
        self.assertUnavailable("unsupported", self.capture())
        self.git("config", "--unset", "hook.a.enabled")
        self.assertIn("tree", self.capture())
        self.git("config", "--global", "--unset", "hook.a.event")
        self.git("config", "hook.a.event", "post-index-change")
        self.assertUnavailable("unsupported", self.capture())

    @unittest.skipUnless(POSIX, "needs a POSIX shell script")
    def test_a_file_system_monitor_in_the_config_of_the_repository_is_not_run(self):
        ran = self.tmp / "ran"
        monitor = self.tmp / "monitor"
        monitor.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(ran))}\n")
        monitor.chmod(0o755)
        self.git("config", "core.fsmonitor", str(monitor))
        self.write("price.py", "PRICE = 4\n")
        state = self.capture()
        self.assertFalse(ran.exists())
        self.assertEqual([entry["path"] for entry in state["files"]], ["price.py"])
        self.git("status")  # git itself runs it
        self.assertTrue(ran.exists())

    def change_config_after_it_is_read(self, change):
        """Return the state of a capture during which *change* runs, after the config is read."""
        original = code_state._settings

        def read(listed):
            change()
            return original(listed)

        with patch.object(code_state, "_settings", side_effect=read) as settings:
            state = self.capture()
        settings.assert_called_once()
        return state

    def test_a_command_added_after_the_config_is_read_is_not_run(self):
        ran = self.tmp / "ran"
        command = f"touch '{ran.as_posix()}'; cat"
        included = self.tmp / "included"
        included.write_text("")
        self.write(".gitattributes", "* filter=a\n")
        self.write("price.py", "PRICE = 4\n")
        expected = self.commit_all_tree()
        self.git("config", "include.path", str(included))
        self.git("config", "includeIf.gitdir:**.path", str(included))
        for name, change in {
            "config": lambda: self.git("config", "filter.a.clean", command),
            "include": lambda: self.git("config", "--file", str(included), "filter.a.clean", command),
        }.items():
            with self.subTest(name):
                state = self.change_config_after_it_is_read(change)
                self.assertEqual(state["tree"], expected)
                self.assertFalse(ran.exists())
                self.assertUnavailable("unsupported", self.capture())
                included.write_text("")
                if name == "config":
                    self.git("config", "--remove-section", "filter.a")

    @unittest.skipUnless(POSIX, "needs symlinks, FIFOs and /dev/zero")
    def test_only_regular_files_are_copied_from_the_repository(self):
        git_dir = self.repo / ".git"
        index = (git_dir / "index").read_bytes()
        for name in ("info/exclude", "info/attributes", "sharedindex.0", "index"):
            path = git_dir / name
            for kind, make in (("endless", lambda: path.symlink_to("/dev/zero")), ("fifo", lambda: os.mkfifo(path))):
                with self.subTest(name=name, kind=kind):
                    path.unlink(missing_ok=True)
                    make()
                    self.assertUnavailable("unsupported", self.capture())
            path.unlink()
        (git_dir / "index").write_bytes(index)
        (self.tmp / "ignore").write_text("*.log\n")
        (git_dir / "info" / "exclude").symlink_to(self.tmp / "ignore")
        self.write("run.log", "ignored\n")
        self.assertEqual(self.capture()["files"], [])

    def test_a_large_file_is_not_copied(self):
        size = (self.repo / ".git" / "index").stat().st_size
        (self.repo / ".git" / "info" / "exclude").unlink(missing_ok=True)
        with patch.object(code_state, "MAX_COPY", size):
            self.assertIn("tree", self.capture())
            # The limit is for all the copies together.
            self.write(".git/info/exclude", "#")
            self.assertUnavailable("unsupported", self.capture())

    def test_git_that_cannot_tell_whose_setting_it_is(self):
        old = tuple(arg.replace("--show-scope", "--no-such-option") for arg in code_state._LIST_SETTINGS)
        with patch.object(code_state, "_LIST_SETTINGS", old):
            self.assertUnavailable("unsupported", self.capture())

    def test_a_partial_clone_does_not_fetch(self):
        ran = self.tmp / "ran"
        self.git("config", "uploadpack.allowFilter", "true")
        clone = self.tmp / "clone"
        self.git("clone", "-q", "--filter=tree:0", "--no-checkout", self.repo.as_uri(), str(clone))
        self.git("config", "remote.origin.url", f"ext::touch {ran.as_posix()}", cwd=clone)
        self.git("config", "protocol.ext.allow", "always", cwd=clone)
        self.assertUnavailable("git_error", self.capture(clone))
        self.assertFalse(ran.exists())

    def test_a_repository_with_its_files_elsewhere(self):
        (self.tmp / "files").mkdir()
        self.git("config", "core.worktree", str(self.tmp / "files"))
        self.assertUnavailable("unsupported", self.capture())

    def test_the_trace_directory_is_the_repository(self):
        self.assertUnavailable("unsupported", self.capture(traces=self.repo))

    def test_too_many_files_are_counted_before_they_are_hashed(self):
        for index in range(4):
            self.write(f"new/{index}.py", "x\n")
        with patch.object(code_state, "MAX_FILES", 4):
            self.assertEqual(len(self.capture()["files"]), 4)
        with patch.object(code_state, "MAX_FILES", 3), \
                patch.object(code_state._Git, "run", autospec=True, side_effect=code_state._Git.run) as run:
            self.assertUnavailable("too_many_files", self.capture())
        self.assertNotIn("update-index", [call.args[1] for call in run.call_args_list])

    def test_git_errors(self):
        (self.repo / ".git" / "index").write_bytes(b"not an index")
        self.assertUnavailable("git_error", self.capture())
        with patch.object(code_state.subprocess, "Popen", side_effect=FileNotFoundError):
            self.assertUnavailable("git_error", self.capture())

    @unittest.skipUnless(POSIX, "needs a POSIX shell filter")
    def test_a_slow_filter_is_killed_at_the_deadline(self):
        pid_file = self.tmp / "pid"
        self.write(".gitattributes", "*.slow filter=slow\n")
        self.user_config("filter.slow.clean", f"echo $$ > '{pid_file}'; sleep 30; cat")
        self.write("a.slow", "x\n")
        started = time.monotonic()
        with patch.object(code_state, "TIME_LIMIT", 1.0):
            state = self.capture()
        self.assertLess(time.monotonic() - started, 10)
        self.assertUnavailable("timeout", state)
        self.assertGreaterEqual(state["duration_ms"], 1000)
        if pid_file.exists() and pid_file.read_text().strip():
            with self.assertRaises(ProcessLookupError):
                for _ in range(100):  # until init reaps it
                    os.kill(int(pid_file.read_text()), 0)
                    time.sleep(0.05)


# A hook process whose capture is still running git when it is stopped.
_STOPPED_HOOK = """\
import json, signal, sys
sys.path.insert(0, sys.argv[1])
from agent_trace import code_state
for signum in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, signal.SIG_DFL)
signal.signal(signal.SIGINT, signal.default_int_handler)
code_state.TIME_LIMIT = 600.0
print(json.dumps(code_state.capture(sys.argv[2], sys.argv[3])), flush=True)
"""
# A hook process killed with SIGKILL while a process of its group runs.
_KILLED_HOOK = """\
import os, signal, subprocess, sys
sys.path.insert(0, sys.argv[1])
from agent_trace import code_state
with code_state._workspace() as (temporary, group):
    member = subprocess.Popen(
        ["/bin/sh", "-c", sys.argv[2], "sh", str(temporary), sys.argv[3]],
        stdout=subprocess.PIPE, **code_state._in_group(group),
    )
    member.stdout.readline()
    print(member.pid, temporary, flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
"""
# Takes a moment to exit after SIGTERM, as git can, and then says whether
# the temporary directory is still there. The shell waits with "wait", which
# a trapped signal interrupts at once: during a command in the foreground,
# the trap could wait until the command ends.
_SLOW_TO_EXIT = (
    'trap \'sleep 0.1; test -d "$1" && echo there > "$2"; exit 0\' TERM; '
    "sleep 30 & echo ready; wait"
)
# Never exits on SIGTERM, so only SIGKILL ends it.
_IGNORES_SIGTERM = 'trap "" TERM; echo ready; while :; do sleep 0.1; done'


@unittest.skipUnless(POSIX, "needs POSIX signals, process groups and FIFOs")
class TestStoppedHook(RepoCase):
    """Git and the temporary directory do not outlive a hook that the agent stops."""

    WAIT = 10.0  # seconds, for what takes about one

    def setUp(self):
        super().setUp()
        # Records the PID and the arguments of every git command, which keeps the PID.
        self.log = self.tmp / "git.log"
        commands = self.tmp / "bin"
        commands.mkdir()
        (commands / "git").write_text(
            f'#!/bin/sh\necho "$$ $*" >> {shlex.quote(str(self.log))}\n'
            f'exec {shlex.quote(shutil.which("git"))} "$@"\n'
        )
        (commands / "git").chmod(0o755)
        self.env = dict(os.environ, PATH=f"{commands}{os.pathsep}{os.environ['PATH']}")
        # "git status" waits to open it until something opens it to write.
        self.fifo = self.tmp / "excludes"
        os.mkfifo(self.fifo)
        self.git("config", "core.excludesFile", str(self.fifo))
        self.addCleanup(self.kill_left)

    def kill_left(self, pids=None, needle=None):
        """Kill a process of this test that outlived its hook: by default, a git command."""
        killed = []
        for pid in filter(running, self.logged() if pids is None else pids):
            command = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
            if (needle or str(self.repo)) in command.stdout:  # not a process that got the PID since
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
                killed.append(pid)
        self.wait_until(lambda: not any(map(running, killed)))

    def end(self, hook):
        if hook.poll() is None:
            hook.kill()
        hook.communicate()

    def logged(self, after=0, command=None):
        """Return the PIDs of the git commands after the first *after*, of *command* only if given."""
        lines = self.log.read_text().splitlines()[after:] if self.log.exists() else []
        return [int(line.split()[0]) for line in lines if command is None or f" {command} " in line]

    def wait_until(self, condition):
        deadline = time.monotonic() + self.WAIT
        while not condition():
            if time.monotonic() > deadline:
                return False
            time.sleep(0.02)
        return True

    def stop_capture(self, signum, name=None, env=None):
        """Send *signum* to a hook while its git waits.

        The hook's temporary directory is *name* in the test's, and *env*
        adds to its environment. Returns the hook's exit status, its output,
        git's PID and that directory.
        """
        after = len(self.logged())
        temporary = self.tmp / (name or f"tmp-{signum.name}")
        temporary.mkdir()
        hook = subprocess.Popen(
            [sys.executable, "-I", "-c", _STOPPED_HOOK, SRC, str(self.repo), str(self.traces)],
            env={**self.env, "TMPDIR": str(temporary), **(env or {})},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(self.end, hook)
        self.assertTrue(
            self.wait_until(lambda: any(map(running, self.logged(after, "status")))), "git status did not start",
        )
        git = self.logged(after, "status")[0]
        hook.send_signal(signum)
        output, _ = hook.communicate(timeout=self.WAIT)
        return hook.returncode, output, git, temporary

    def test_a_stop_signal_ends_the_capture_and_then_the_hook(self):
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signum.name):
                returncode, output, git, temporary = self.stop_capture(signum)
                if signum == signal.SIGINT:  # Python's KeyboardInterrupt, as before
                    self.assertEqual((returncode, json.loads(output)["unavailable"]), (0, "git_error"))
                else:
                    self.assertEqual(returncode, -signum)
                # Done before the hook exits.
                self.assertEqual(os.listdir(temporary), [])
                self.assertTrue(self.wait_until(lambda: not running(git)), "git outlived the hook")

    def test_after_sigkill_the_group_does_the_same(self):
        returncode, _, git, temporary = self.stop_capture(signal.SIGKILL)
        self.assertEqual(returncode, -signal.SIGKILL)
        self.assertTrue(self.wait_until(lambda: not running(git)), "git outlived the hook")
        self.assertTrue(self.wait_until(lambda: not os.listdir(temporary)), os.listdir(temporary))

    def test_after_sigkill_only_the_directory_goes_whatever_its_name(self):
        decoy = self.tmp / "tmp"  # what the path would split into at its space
        decoy.mkdir()
        returncode, _, git, temporary = self.stop_capture(signal.SIGKILL, "tmp 'x\"$HOME")
        self.assertEqual(returncode, -signal.SIGKILL)
        self.assertTrue(self.wait_until(lambda: not os.listdir(temporary)), os.listdir(temporary))
        self.assertTrue(decoy.is_dir())

    def test_after_sigkill_the_environment_does_not_change_the_watchdog(self):
        # Where /bin/sh is bash, as on macOS, it reads SHELLOPTS and exported
        # functions from the environment. Dash does not.
        returncode, _, git, temporary = self.stop_capture(signal.SIGKILL, env={
            "SHELLOPTS": "errexit", "BASH_FUNC_kill%%": "() { :; }", "BASH_FUNC_rm%%": "() { :; }",
        })
        self.assertEqual(returncode, -signal.SIGKILL)
        self.assertTrue(self.wait_until(lambda: not running(git)), "git outlived the hook")
        self.assertTrue(self.wait_until(lambda: not os.listdir(temporary)), os.listdir(temporary))

    def test_after_sigkill_a_process_that_ignores_sigterm_is_killed(self):
        needle = str(self.tmp / "ignores")
        hook = subprocess.Popen(
            [sys.executable, "-I", "-c", _KILLED_HOOK, SRC, _IGNORES_SIGTERM, needle],
            env={**self.env, "TMPDIR": str(self.tmp)}, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,  # the member must not hold a pipe of this test
        )
        self.addCleanup(self.end, hook)
        output, _ = hook.communicate(timeout=self.WAIT)
        self.assertEqual(hook.returncode, -signal.SIGKILL)
        member, temporary = output.decode().split(maxsplit=1)
        self.addCleanup(self.kill_left, [int(member)], needle)
        self.assertTrue(self.wait_until(lambda: not running(int(member))), "it outlived the watchdog")
        self.assertTrue(self.wait_until(lambda: not os.path.exists(temporary.strip())))

    def test_after_sigkill_git_has_a_moment_to_exit_before_the_directory_goes(self):
        marker = self.tmp / "marker"
        hook = subprocess.Popen(
            [sys.executable, "-I", "-c", _KILLED_HOOK, SRC, _SLOW_TO_EXIT, str(marker)],
            env={**self.env, "TMPDIR": str(self.tmp)}, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,  # the member must not hold a pipe of this test
        )
        self.addCleanup(self.end, hook)
        output, _ = hook.communicate(timeout=self.WAIT)
        self.assertEqual(hook.returncode, -signal.SIGKILL)
        member, temporary = output.decode().split(maxsplit=1)
        self.addCleanup(self.kill_left, [int(member)], str(marker))
        # It got SIGTERM, and the directory was still there after it exited.
        self.assertTrue(self.wait_until(lambda: not running(int(member))))
        self.assertEqual(marker.read_text() if marker.exists() else "", "there\n")
        self.assertTrue(self.wait_until(lambda: not os.path.exists(temporary.strip())))

    def test_a_capture_outside_the_main_thread(self):
        # Handlers can only be installed in the main thread. The group still works.
        os.unlink(self.fifo)
        states = []
        thread = threading.Thread(target=lambda: states.append(self.capture()))
        thread.start()
        thread.join(self.WAIT)
        self.assertIn("tree", states[0])

    def test_a_signal_during_the_cleanup_waits_for_it(self):
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        kill_group = code_state._kill_group

        def signalled(process, group=None):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # as if it came now
            kill_group(process, group)

        os.unlink(self.fifo)
        with patch.object(code_state, "_kill_group", side_effect=signalled) as killed, \
                patch.object(code_state.os, "kill") as kill:
            state = self.capture()
        self.assertIn("tree", state)
        self.assertEqual(killed.call_args.args[0].returncode, -signal.SIGKILL)  # the watchdog
        kill.assert_called_once_with(os.getpid(), signal.SIGTERM)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def test_a_capture_kills_and_waits_for_its_group(self):
        spawn, started, environments = subprocess.Popen, [], []

        def record(*args, **kwargs):
            started.append(spawn(*args, **kwargs))
            environments.append(kwargs.get("env"))
            return started[-1]

        os.unlink(self.fifo)
        os.environ["PATH"] = os.pathsep.join(("relative", os.environ["PATH"]))
        with patch.object(code_state.subprocess, "Popen", side_effect=record):
            self.assertIn("tree", self.capture())
        watchdog, *gits = started
        self.assertEqual(watchdog.args[:2], ["/bin/sh", "-c"])
        self.assertEqual(watchdog.returncode, -signal.SIGKILL)
        self.assertFalse(os.path.exists(watchdog.args[-1]))
        self.assertEqual([git.returncode for git in gits], [0] * len(gits))
        self.assertGreater(len(gits), 3)
        # The shell gets a PATH only, and git the environment it had.
        absolute = [entry for entry in os.environ["PATH"].split(os.pathsep) if os.path.isabs(entry)]
        self.assertEqual(environments[0], {"PATH": os.pathsep.join([os.defpath, *absolute])})
        for env in environments[1:]:
            self.assertEqual({key: env[key] for key in ("PATH", "HOME")},
                             {key: os.environ[key] for key in ("PATH", "HOME")})

    def test_handlers_replace_only_default_actions_and_only_during_a_capture(self):
        names = ("SIGTERM", "SIGHUP", "SIGINT")
        for name in names:
            self.addCleanup(signal.signal, getattr(signal, name), signal.getsignal(getattr(signal, name)))
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)  # as under nohup
        signal.signal(signal.SIGINT, signal.default_int_handler)
        during = {}
        open_git = code_state._Git.open

        def look(git):
            during.update({name: signal.getsignal(getattr(signal, name)) for name in names})
            return open_git(git)

        os.unlink(self.fifo)
        with patch.object(code_state._Git, "open", autospec=True, side_effect=look):
            self.assertIn("tree", self.capture())
        self.assertNotIn(during["SIGTERM"], (signal.SIG_DFL, signal.SIG_IGN, None))
        self.assertEqual((during["SIGHUP"], during["SIGINT"]), (signal.SIG_IGN, signal.default_int_handler))
        self.assertEqual([signal.getsignal(getattr(signal, name)) for name in names],
                         [signal.SIG_DFL, signal.SIG_IGN, signal.default_int_handler])

    def test_a_signal_waits_while_the_workspace_is_made_or_removed(self):
        with patch.object(code_state.os, "kill") as kill:
            # One while the workspace is made stops the capture as soon as it is.
            made = code_state._StopSignals()
            made._on_signal(signal.SIGTERM, None)
            with self.assertRaises(code_state._Stopped):
                made.interrupt()
            made._on_signal(signal.SIGHUP, None)  # only the first one raises
            made.restore()
            # One while git runs stops it.
            running_git = code_state._StopSignals()
            running_git.interrupt()
            with self.assertRaises(code_state._Stopped):
                running_git._on_signal(signal.SIGHUP, None)
            # One while the workspace is removed waits for that.
            removed = code_state._StopSignals()
            removed.interrupt()
            removed.defer()
            removed._on_signal(signal.SIGTERM, None)
            removed.restore()
            quiet = code_state._StopSignals()
            quiet.interrupt()
            quiet.restore()
        self.assertEqual(kill.call_args_list, [call(os.getpid(), signal.SIGTERM)] * 2)


@unittest.skipUnless(POSIX, "needs POSIX process groups")
class TestKillGroup(unittest.TestCase):
    def test_never_the_group_of_this_process_or_of_init(self):
        for group in (0, 1, os.getpgrp()):
            with self.subTest(group=group):
                process = subprocess.Popen(["sleep", "30"], stdin=subprocess.DEVNULL)
                self.addCleanup(self.end, process)
                # Mocked, so nothing is signalled if the check is gone.
                with patch.object(code_state.os, "killpg") as killpg:
                    code_state._kill_group(process, group)
                killpg.assert_not_called()
                self.assertEqual(process.returncode, -signal.SIGKILL)

    def end(self, process):
        if process.poll() is None:
            process.kill()
        process.wait()


# ---------------------------------------------------------------------------
# Which tool calls, and where
# ---------------------------------------------------------------------------

class TestCheckDirectories(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        for name in ("api/x", "web"):
            os.makedirs(os.path.join(self.root, name))

    def directories(self, command, **arguments):
        event = TraceEvent(EventType.TOOL_CALL, data={
            "tool_name": "Bash", "arguments": {"command": command, **arguments},
        })
        return [None if found is None else os.path.relpath(found, self.root).replace(os.sep, "/")
                for found in code_state._check_directories(event, self.root)]

    def test_the_directory_of_the_check(self):
        cases = {
            "ls -la": [],
            "echo pytest": [],
            "pytest": ["."],
            "ruff check src": ["."],
            "pytest 2>&1 | tail -3": ["."],
            "cd api && pytest": ["api"],
            "cd api && cd ../web && npm test": ["web"],
            "cd api\npytest": ["api"],
            "pytest && cd api": ["."],
            "pytest && ruff check": ["."],
            "pytest && cd api && pytest": [".", "api"],
            "cd $DIR && pytest": [None],
            "cd api || pytest": [None],
            "pushd api && pytest": [None],
            "(cd api && pytest)": [None],
            "if true; then\npytest\nfi": ["."],
            "if cd api; then\npytest\nfi": [None],
            # A "cd" that may not run, or that fails.
            "[ -d api ] && cd api; pytest": [None],
            "[ -d api ] && cd api && pytest | tail": ["api"],
            "[ -d api ] && cd api && make || pytest": [None],
            "test -d x || cd api; pytest": [None],
            "cd missing; pytest": [None],
            "cd api && make; pytest": ["api"],
            # Other code during the check than before and after it.
            "git stash && pytest && git stash pop": [None],
            "git checkout -q main; pytest; /usr/bin/git -C . switch -": [None],
            "(git stash; pytest; git stash pop)": [None],
            "git checkout -b fix && pytest": ["."],
            "git status && git diff && pytest": ["."],
            # A check that is still running when the call returns.
            "pytest &": [None],
            "ruff check && pytest &": [None],
            "(pytest > log 2>&1 &)": [None],
            "pytest > log 2>&1 & echo $(date)": [None],
            "cd api && npm start & pytest": [None],
            "npm start & pytest": ["."],
            "pytest &> log; echo $(date)": ["."],
            "pytest 2>&1 | tee log; echo $(date)": ["."],
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(self.directories(command), expected)

    def test_a_check_behind_a_wrapper_or_in_bash_c(self):
        # The checks that review reads there get a state too.
        cases = {
            "timeout 600 pytest": ["."],
            "sudo -u ci env CI=1 pytest": ["."],
            "cd api && nohup pytest": ["api"],
            "./node_modules/.bin/jest": ["."],
            "bash -c 'pytest -q'": ["."],
            "timeout 60 bash -lc 'cd api && pytest'": ["api"],
            "bash -c 'cd $DIR && pytest'": [None],
            "bash -c 'pytest &'": [None],
            # Not a check, as in review.
            "./scripts/test.sh": [],
            "bash scripts/test.sh": [],
            "bash -c 'pytest' && cd api": [],
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(self.directories(command), expected)

    def test_a_path_in_another_repository(self):
        for name in ("one", "one/worktrees/two", "three"):
            os.makedirs(os.path.join(self.root, name, ".git"))
        other = Path(self.root, "three").as_posix()
        for command, expected in {
            "go test -C ../three ./...": [None],
            f"pytest {other}/tests/test_a.py::test_b": [None],
            "cargo test --manifest-path=../three/Cargo.toml": [None],
            "pytest worktrees/two/tests": [None],
            "echo $(date); pytest ../three": [None],
            "pytest tests/test_a.py --basetemp=/tmp/x --junitxml=../report.xml": ["one"],
            f"{other}/.venv/bin/python -m pytest": ["one"],
            # A wrapper that runs the check there.
            "env -C ../three pytest": [None],
            "uv run --directory=../three pytest": [None],
            "bash -c 'sudo -D ../three pytest'": [None],
            "echo $(date); env --chdir=../three pytest": [None],
            "uv run --with ./plugin pytest": ["one"],
            "PYTHONPATH=../three pytest": ["one"],
        }.items():
            with self.subTest(command=command):
                self.assertEqual(self.directories(command, cwd="one"), expected)

    @unittest.skipUnless(os.name == "nt", "backslashes separate Windows paths")
    def test_a_windows_path_in_another_repository(self):
        for name in ("one", "three"):
            os.makedirs(os.path.join(self.root, name, ".git"))
        other = os.path.join(self.root, "three")
        for command, expected in {
            f"pytest {other}\\tests": [None],
            f'pytest "{other}\\tests"': [None],
            "pytest ..\\three\\tests\\test_a.py::test_b": [None],
            "go test -C ..\\three ./...": [None],
            "cargo test --manifest-path=..\\three\\Cargo.toml": [None],
            "pytest tests\\test_a.py": ["one"],
        }.items():
            with self.subTest(command=command):
                self.assertEqual(self.directories(command, cwd="one"), expected)

    def test_arguments(self):
        self.assertEqual(self.directories("pytest", workdir="api"), ["api"])
        self.assertEqual(self.directories("cd x && pytest", cwd="api"), ["api/x"])
        self.assertEqual(self.directories("pytest", dir_path="api"), ["api"])  # Gemini CLI
        self.assertEqual(self.directories("pytest", run_in_background=True), [None])
        self.assertEqual(self.directories("ls", run_in_background=True), [])


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

class TestHooks(RepoCase):
    def hook(self, *args, **data):
        payload = {"session_id": "s1", "cwd": str(self.repo), "tool_name": "Bash", "tool_use_id": "t1", **data}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stderr(io.StringIO()):
            hook_main(list(args))

    def run_check(self, *flags, command="python -m unittest", post="post-tool", between=None, **response):
        tool_input = {"command": command}
        self.hook(*flags, "pre-tool", tool_input=tool_input)
        if between:
            between()
        self.hook(post, tool_input=tool_input, **(response or {"tool_response": "OK"}))
        events = TraceStore(self.traces, redact=False).load_events("s1")
        self.assertEqual(events[-1].parent_id, events[-2].event_id)
        return events[-2], events[-1]

    def test_the_call_and_the_result(self):
        self.write("price.py", "PRICE = 4\n")
        call, result = self.run_check("--code-state")
        before, after = call.data["code_state"], result.data["code_state"]
        self.assertEqual([entry["path"] for entry in before["files"]], ["price.py"])
        # The IDs are 40 hex digits, which redaction would replace.
        self.assertEqual(before["tree"], self.commit_all_tree())
        self.assertEqual((after["base"], after["tree"]), (before["base"], before["tree"]))
        self.assertNotIn("files", after)
        self.assertFalse(call.redacted or result.redacted)

    def test_a_file_that_changes_during_the_check(self):
        call, result = self.run_check("--code-state", between=lambda: self.write("coverage.xml", "<x/>\n"))
        self.assertEqual(call.data["code_state"]["files"], [])
        self.assertEqual([entry["path"] for entry in result.data["code_state"]["files"]], ["coverage.xml"])

    def test_a_failing_check_is_an_error_event(self):
        _, result = self.run_check("--code-state", post="post-tool-failure", error="Exit code 1")
        self.assertEqual(result.event_type, EventType.ERROR)
        self.assertIn("tree", result.data["code_state"])

    def test_the_result_uses_the_directory_of_the_call(self):
        # Claude Code sends the directory the command left the shell in.
        tool_input = {"command": "cd lib && pytest"}
        self.hook("--code-state", "pre-tool", tool_input=tool_input)
        self.hook("post-tool", tool_input=tool_input, tool_response="OK", cwd=str(self.repo / "lib"),
                  session_id="s1")
        pending = [json.loads(path.read_text()) for path in self.repo.rglob(".pending-calls*.json")]
        call = TraceStore(self.traces, redact=False).load_events("s1")[0]
        self.assertIn("tree", call.data["code_state"])
        self.assertTrue(all("code_state" in entry for calls in pending for entry in calls.values()))

    def test_only_checks_and_only_with_the_flag(self):
        for flags, command in (((), "pytest"), (("--code-state",), "ls"), (("--code-state",), "git status")):
            with self.subTest(flags=flags, command=command):
                for event in self.run_check(*flags, command=command):
                    self.assertNotIn("code_state", event.data)

    def test_no_capture_for_metadata_only_or_a_collector(self):
        with patch.object(code_state, "capture") as capture:
            for event in self.run_check("--metadata-only", "--code-state"):
                self.assertNotIn("code_state", event.data)
            with patch.dict(os.environ, {"AGENT_STRACE_ENDPOINT": "https://collector.invalid"}), \
                    patch("agent_trace.server.send_session_meta_to_endpoint", return_value=True), \
                    patch("agent_trace.server.send_event_to_endpoint", return_value=True) as send:
                self.hook("--code-state", "pre-tool", tool_input={"command": "pytest"})
            self.assertNotIn("code_state", send.call_args.args[0].data)
        capture.assert_not_called()

    def test_opencode_is_unsupported(self):
        tool_input = {"command": "pytest"}
        self.hook("--provider", "opencode", "--code-state", "pre-tool", tool_input=tool_input)
        self.hook("--provider", "opencode", "--code-state", "post-tool", tool_input=tool_input, tool_response="OK")
        call, result = TraceStore(self.traces, redact=False).load_events("s1")
        self.assertUnavailable("unsupported", call.data["code_state"])
        self.assertNotIn("code_state", result.data)

    def test_an_unavailable_call_has_no_result_side_and_keeps_the_events(self):
        with patch.object(code_state, "_capture", side_effect=RuntimeError("boom")):
            call, result = self.run_check("--code-state")
        self.assertUnavailable("git_error", call.data["code_state"])
        self.assertNotIn("code_state", result.data)

    @unittest.skipIf(os.name == "nt", "Windows cannot remove the current directory")
    def test_the_call_is_kept_when_the_directory_is_gone(self):
        with patch.dict(os.environ, {"AGENT_TRACE_DIR": str(self.traces)}), \
                patch.object(os, "getcwd", side_effect=FileNotFoundError):
            self.hook("--code-state", "pre-tool", tool_input={"command": "pytest"}, cwd="")
        call = json.loads((self.traces / "s1" / "events.ndjson").read_text())
        self.assertUnavailable("unsupported", call["data"]["code_state"])

    def test_redaction_covers_everything_but_the_ids(self):
        secret = "sk-" + "a1B2" * 12
        self.write(f"{secret}.py", "x\n")
        for env in ({}, {"AGENT_TRACE_REDACT": "1"}):
            with self.subTest(env=env), patch.dict(os.environ, env):
                call, _ = self.run_check("--code-state")
                state = call.data["code_state"]
                self.assertNotIn(secret, json.dumps(state))
                self.assertRegex(state["tree"], r"\A[0-9a-f]{40}\Z")
                self.assertRegex(state["files"][0]["blob"], r"\A[0-9a-f]{40}\Z")


# ---------------------------------------------------------------------------
# Copies that leave the machine, and scans of the event text
# ---------------------------------------------------------------------------

class TestLocalOnly(unittest.TestCase):
    BLOB = "ab" * 20
    PATH = "src/roomtimeout.py"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        state = {"version": 1, "base": self.BLOB, "tree": self.BLOB, "duration_ms": 5,
                 "files": [{"path": self.PATH, "mode": "100644", "blob": self.BLOB}]}
        self.store = TraceStore(self.tmp)
        self.meta = SessionMeta(session_id="s1", started_at=1.0)
        self.store.create_session(self.meta)
        self.events = [
            TraceEvent(EventType.TOOL_CALL, timestamp=1.0, event_id="c1", session_id="s1",
                       data={"tool_name": "Bash", "arguments": {"command": "pytest"}, "code_state": state}),
            TraceEvent(EventType.TOOL_RESULT, timestamp=2.0, event_id="r1", session_id="s1", parent_id="c1",
                       data={"tool_name": "Bash", "result": "1 passed", "code_state": state}),
        ]
        for event in self.events:
            self.store.append_event("s1", event)

    def assertLeftOut(self, text):
        self.assertNotIn(self.BLOB, text)
        self.assertNotIn(self.PATH, text)
        self.assertNotIn('"code_state":', text)  # a minimized packet names the fields it left out

    def test_the_store_keeps_it(self):
        text = (Path(self.tmp) / "s1" / "events.ndjson").read_text()
        self.assertEqual(text.count(self.BLOB), 6)

    def test_share_packets(self):
        for include_content in (False, True):
            with self.subTest(include_content=include_content):
                packet = build_evidence_packet(self.store, "s1", include_content=include_content)
                self.assertLeftOut("".join(event.to_json() for event in packet.events))
                self.assertLeftOut(render_html(self.store, "s1", include_content=include_content))
        self.assertEqual(packet.events[0].data["arguments"], {"command": "pytest"})

    def test_otlp(self):
        for export in (session_to_otlp, session_to_otlp_genai):
            with self.subTest(export.__name__):
                self.assertLeftOut(json.dumps(export(self.meta, self.events)))

    def test_html_replays_and_anonymized_exports(self):
        self.assertLeftOut(replay_to_html(self.store, "s1"))
        self.assertLeftOut(replay_to_html_diff(self.store, "s1", "s1"))
        self.assertLeftOut("".join(event.to_json() for event in anonymize_session(self.store, "s1")[0]))

    def test_text_scans_and_token_estimates(self):
        self.assertLeftOut(_event_text(self.events))
        self.assertLeftOut(_summarise(self.events[0].data))
        error = TraceEvent(EventType.ERROR, data={"error": "Exit code 1", "code_state": self.events[0].data["code_state"]})
        self.assertIn("Exit code 1", _human_oversight_points(self.store, "s1", [error])[0]["detail"])
        plain = TraceEvent(EventType.TOOL_CALL, data=without_code_state(self.events[0].data))
        self.assertEqual(_event_tokens(self.events[0]), _event_tokens(plain))
        self.assertIn("code_state", self.events[0].data)


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

class TestSetup(unittest.TestCase):
    CONFIGS = (cli._claude_hooks_config, cli._codex_hooks_config, cli._gemini_hooks_config,
               cli._cursor_hooks_config, cli._copilot_hooks_config)

    def args(self, *argv):
        return cli.build_parser().parse_args(["setup", *argv])

    def commands(self, node):
        if isinstance(node, dict):
            return [text for key, value in node.items() for text in (
                [value] if key == "command" and isinstance(value, str) else self.commands(value))]
        return [text for item in node for text in self.commands(item)] if isinstance(node, list) else []

    def test_only_the_hook_before_a_tool_changes(self):
        for config in self.CONFIGS:
            for scope in ((), ("--global",)):
                with self.subTest(config=config.__name__, scope=scope):
                    plain = self.commands(config(self.args(*scope)))
                    flagged = self.commands(config(self.args("--code-state", *scope)))
                    changed = [(old, new) for old, new in zip(plain, flagged) if old != new]
                    self.assertEqual(len(plain), len(flagged))
                    self.assertEqual(len(changed), 1)
                    old, new = changed[0]
                    self.assertRegex(new, r" --code-state (?:pre-tool|before-shell-execution)\Z")
                    self.assertEqual(new.replace(" --code-state", ""), old)
                    # setup --verify accepts both.
                    self.assertEqual(_command_and_mode(new), _command_and_mode(old))

    def test_opencode_plugin(self):
        with patch.object(opencode_setup, "install_plugin", side_effect=OSError("stop")) as install, \
                contextlib.redirect_stderr(io.StringIO()):
            cli._install_opencode(self.args("--code-state"), ("--scope", "user"))
        self.assertEqual(install.call_args.kwargs["hook_args"], ("--scope", "user", "--code-state"))

    def test_refused_where_it_cannot_be_kept(self):
        for argv in (("--managed", "--cli", "claude"), ("--cli", "copilot-cloud")):
            err = io.StringIO()
            with self.subTest(argv=argv), contextlib.redirect_stderr(err):
                self.assertEqual(cli.cmd_setup(self.args(*argv, "--code-state")), 2)
                self.assertIn("--code-state", err.getvalue())

    def test_a_plugin_report_says_the_flag_was_not_applied(self):
        args = argparse.Namespace(redact=False, no_redact=True, code_state=True)
        note, rerun = cli._skipped_plugin_flags(args, "codex", "Codex")
        self.assertIn("Did not apply --code-state to Codex.", note)
        self.assertEqual(rerun, "agent-strace setup --cli codex --no-redact --code-state")


if __name__ == "__main__":
    unittest.main()
