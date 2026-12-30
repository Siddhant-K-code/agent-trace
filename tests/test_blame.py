"""Tests for ``agent-strace blame``: from a line to the session and event that wrote it."""

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_trace.blame import (
    BlameError,
    BlameResult,
    blame,
    blame_line,
    cmd_blame,
    format_blame,
    parse_target,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover, run as a package module
    from tests import _no_telemetry  # noqa: F401

COMMIT_TIME = 1_700_000_000
REMOTE = "https://github.com/owner/repo"
SOURCE = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"


class TestParseTarget(unittest.TestCase):
    def test_the_last_colon_splits(self):
        self.assertEqual(parse_target("src/a.py:12"), ("src/a.py", 12))
        self.assertEqual(parse_target("C:\\a.py:3"), ("C:\\a.py", 3))

    def test_refused(self):
        for value in ("a.py", "a.py:", ":3", "a.py:0", "a.py:-1", "a.py:x", "a.py:1-3", "a.py:\u0663"):
            with self.subTest(value=value), self.assertRaises(BlameError):
                parse_target(value)


@unittest.skipUnless(shutil.which("git"), "git is required")
class BlameCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = mock.patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        })
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = TraceStore(self.root / "traces")
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", REMOTE)

    def git(self, *args, when=COMMIT_TIME):
        dates = {"GIT_AUTHOR_DATE": f"@{when} +0000", "GIT_COMMITTER_DATE": f"@{when} +0000"}
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args], cwd=self.repo, check=True,
            capture_output=True, text=True, env={**os.environ, **dates},
        ).stdout.strip()

    def commit(self, text, *, path="calc.py", when=COMMIT_TIME, message="change"):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", newline="")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, when=when)
        return self.git("rev-parse", "HEAD")

    def session(self, session_id, *steps, start=COMMIT_TIME - 600, repo=REMOTE, parent=""):
        """Store a session. A step is a prompt, or (tool, arguments[, result data])."""
        attribution = {"git_repo": repo, "working_dir": str(self.repo)} if repo else {}
        self.store.create_session(SessionMeta(
            session_id=session_id, started_at=start, attribution=attribution,
            parent_session_id=parent, parent_event_id=f"{parent}-2" if parent else "",
        ))
        events = [(EventType.SESSION_START, {"cwd": str(self.repo)}, "")]
        for step in steps:
            if isinstance(step, str):
                events.append((EventType.USER_PROMPT, {"prompt": step}, ""))
                continue
            tool, arguments, *result = step
            if tool == "file_write":
                events.append((EventType.FILE_WRITE, arguments, ""))
                continue
            call = f"{session_id}-{len(events)}"
            events.append((EventType.TOOL_CALL, {"tool_name": tool, "arguments": arguments}, ""))
            events.append((EventType.TOOL_RESULT, result[0] if result else {"result": "ok"}, call))
        for index, (kind, data, parent_id) in enumerate(events):
            self.store.append_event(session_id, TraceEvent(
                event_type=kind, timestamp=start + index, session_id=session_id,
                event_id=f"{session_id}-{index}", parent_id=parent_id, data=data,
            ))

    def raw_session(self, session_id, cwd, *steps, start=COMMIT_TIME - 600, repo="", branch=""):
        """Store a session that ran in *cwd*, its events written as they are, with no redaction."""
        attribution = {"working_dir": str(cwd), **({"git_repo": repo} if repo else {}),
                       **({"git_branch": branch} if branch else {})}
        self.store.create_session(SessionMeta(
            session_id=session_id, started_at=start, attribution=attribution))
        events = [(EventType.SESSION_START, {"cwd": str(cwd)})]
        events += [(EventType.USER_PROMPT, step) if "prompt" in step else
                   (EventType.TOOL_CALL, {"tool_name": "Write", "arguments": step}) for step in steps]
        rows = [TraceEvent(event_type=kind, timestamp=start + index, session_id=session_id,
                           event_id=f"{session_id}-{index}", data=data).to_json()
                for index, (kind, data) in enumerate(events)]
        (self.root / "traces" / session_id / "events.ndjson").write_text("\n".join(rows) + "\n")

    def blame(self, line, path="calc.py"):
        return blame(self.store, str(self.repo / path), line)

    def assert_event(self, line, session_id, number, path="calc.py"):
        result = self.blame(line, path)
        self.assertEqual((result.confidence, result.session_id, result.number),
                         ("exact", session_id, number))
        return result


class TestBlame(BlameCase):
    def test_a_written_file(self):
        sha = self.commit(SOURCE)
        self.session("s1", "add a calculator", ("Write", {"file_path": f"{self.repo}/calc.py", "content": SOURCE}))
        result = self.assert_event(2, "s1", 3)
        self.assertEqual(result.to_dict(), {
            "schema_version": 1,
            "file": str(self.repo / "calc.py"),
            "line": 2,
            "confidence": "exact",
            "reason": None,
            "commit": {"id": sha, "file": "calc.py", "line": 2},
            "session_id": "s1",
            "link": "file_overlap",
            "event": {"number": 3, "event_id": "s1-2", "type": "tool_call", "tool": "Write",
                      "timestamp": COMMIT_TIME - 598},
            "prompt": "add a calculator",
            "equal_lines": 1,
            "other_sessions": [],
        })

    def test_every_write_shape_names_the_edit_that_added_the_line(self):
        target = "    return a * b"
        body = f"def mul(a, b):\n{target}\n"
        patch = f"*** Begin Patch\n*** Update File: calc.py\n@@\n     return a - b\n+\n+\n+def mul(a, b):\n+{target}\n*** End Patch"
        diff = f"--- a/calc.py\n+++ b/calc.py\n@@ -6,1 +6,5 @@\n     return a - b\n+\n+\n+def mul(a, b):\n+{target}\n"
        pair = {"old_string": "    return a - b\n", "new_string": f"    return a - b\n\n\n{body}"}
        shapes = {
            "edit": ("Edit", {"file_path": "calc.py", **pair}),
            "multiedit": ("MultiEdit", {"file_path": "calc.py", "edits": [
                {"old_string": "x", "new_string": "y"}, pair]}),
            "str_replace": ("str_replace_editor", {"command": "str_replace", "path": "calc.py",
                                                   "old_str": pair["old_string"], "new_str": pair["new_string"]}),
            "patch_command": ("apply_patch", {"command": patch}),
            "patch_text": ("apply_patch", patch),
            "opencode": ("patch", {"patchText": patch}),
            "codex_map": ("apply_patch", {"changes": {"calc.py": {"update": {"unified_diff": diff}}}}),
            "codex_list": ("apply_patch", {"changes": [
                {"path": "calc.py", "kind": {"type": "update"}, "diff": diff}]}),
            "event_edits": ("file_write", {"path": "calc.py", "edits": [pair]}),
            "event_diff": ("file_write", {"path": "calc.py", "diff": diff}),
            "mcp": ("mcp__filesystem__write_file", {"path": "calc.py", "content": f"{SOURCE}\n\n{body}"}),
        }
        self.commit(SOURCE, when=COMMIT_TIME - 90_000)
        for number, (name, step) in enumerate(shapes.items()):
            with self.subTest(shape=name):
                when = COMMIT_TIME + number * 100_000
                path = f"{name}.py"
                self.commit(SOURCE, path=path, when=when - 90_000)
                self.commit(f"{SOURCE}\n\n{body}", path=path, when=when)
                step = json.loads(json.dumps(step).replace("calc.py", path))
                self.session(name, "multiply", step, start=when - 600)
                self.assert_event(10, name, 3, path)

    def test_added_and_moved_patch_sections(self):
        self.commit("x = 1\n", path="old.py", when=COMMIT_TIME - 90_000)
        (self.repo / "old.py").unlink()
        self.commit("x = 1\ny = 2\n", path="new.py", when=COMMIT_TIME)
        self.session("s1", "move it", ("apply_patch", {"command": (
            "*** Begin Patch\n*** Add File: other.py\n+y = 2\n"
            "*** Update File: old.py\n*** Move to: new.py\n@@\n x = 1\n+y = 2\n*** End Patch")}))
        self.assert_event(2, "s1", 3, "new.py")

    def test_an_edit_that_only_quotes_the_line_did_not_write_it(self):
        self.commit("a = 1\nb = 2\nc = 3\n")
        self.session(
            "s1", "start",
            ("Write", {"file_path": "calc.py", "content": "a = 1\nb = 2\n"}),
            ("Edit", {"file_path": "calc.py", "old_string": "b = 2\n", "new_string": "b = 2\nc = 3\n"}),
            ("Write", {"file_path": "calc.py", "content": "a = 1\nb = 2\nc = 3\n"}),
        )
        self.assert_event(2, "s1", 3)
        self.assert_event(3, "s1", 5)

    def test_a_line_taken_out_and_put_back_belongs_to_the_later_write(self):
        self.commit("a = 1\nb = 2\n")
        self.session(
            "s1", "start",
            ("Write", {"file_path": "calc.py", "content": "a = 1\nb = 2\n"}),
            ("Edit", {"file_path": "calc.py", "old_string": "b = 2", "new_string": "b = 3"}),
            ("Edit", {"file_path": "calc.py", "old_string": "b = 3", "new_string": "b = 2"}),
        )
        self.assert_event(2, "s1", 7)

    def test_surrounding_lines_tell_equal_lines_apart(self):
        first, second = "def f():\n    return None\n", "def g():\n    return None\n"
        self.commit(first + second)
        self.session(
            "s1", "start",
            ("Write", {"file_path": "calc.py", "content": first}),
            ("Edit", {"file_path": "calc.py", "old_string": first, "new_string": first + second}),
        )
        for line, number in ((1, 3), (2, 3), (3, 5), (4, 5)):
            self.assert_event(line, "s1", number)

    def test_a_rewrite_of_the_file_keeps_who_added_each_line(self):
        first, second = "def f():\n    return None\n", "def g():\n    return None\n"
        self.commit("import os\n" + first + second)
        self.session(
            "s1", "start",
            ("Write", {"file_path": "calc.py", "content": first}),
            ("Write", {"file_path": "calc.py", "content": "import os\n" + first + second}),
        )
        for line, number in ((1, 5), (2, 3), (3, 3), (4, 5), (5, 5)):
            self.assert_event(line, "s1", number)

    def test_a_rewrite_by_another_session_does_not_take_the_line(self):
        self.commit("a = 1\nadded = 1\nb = 2\n")
        self.session("author", "add it", ("Edit", {
            "file_path": "calc.py", "old_string": "a = 1\n", "new_string": "a = 1\nadded = 1\n"}))
        self.session("later", "format", ("Write", {
            "file_path": "calc.py", "content": "a = 1\nadded = 1\nb = 2\n"}), start=COMMIT_TIME - 300)
        result = self.assert_event(2, "author", 3)
        self.assertEqual((result.prompt, result.also), ("add it", ("later",)))
        self.assert_event(3, "later", 3)

    def test_a_write_after_the_commit_did_not_write_the_line(self):
        self.commit("value = 2\n")
        self.session("shell", "start", ("Bash", {"command": "echo 'value = 2' > calc.py"}))
        self.session("later", "start", ("Write", {"file_path": "calc.py", "content": "value = 2\n"}),
                     start=COMMIT_TIME + 600)
        result = self.blame(1)
        self.assertEqual((result.confidence, result.session_id), ("commit_linked", "shell"))

    def test_a_write_that_was_undone_did_not_write_the_line(self):
        self.commit("a = 1\nold = 1\n")
        self.session(
            "s1", "start",
            ("Edit", {"file_path": "calc.py", "old_string": "a = 1\n", "new_string": "a = 1\nold = 1\n"}),
            ("Edit", {"file_path": "calc.py", "old_string": "old = 1\n", "new_string": ""}),
        )
        self.assertEqual(self.blame(2).confidence, "commit_linked")

    def test_removing_an_equal_line_elsewhere_keeps_the_write(self):
        self.commit("def f():\n    return None\n")
        self.session(
            "s1", "start",
            ("Edit", {"file_path": "calc.py", "old_string": "", "new_string": "def f():\n    return None\n"}),
            ("Edit", {"file_path": "calc.py", "old_string": "def h():\n    return None\nx = 1\n",
                      "new_string": "x = 1\n"}),
        )
        self.assert_event(2, "s1", 3)

    def test_a_snippet_is_not_the_whole_file(self):
        self.commit("a = 1\nb = 2\nc = 3\n")
        self.session(
            "s1", "start",
            ("Write", {"file_path": "calc.py", "content": "a = 1\nb = 2\n"}),
            ("edit_file", {"target_file": "calc.py", "code_edit": "# ... existing code ...\nc = 3\n"}),
            ("edit_file", {"target_file": "calc.py", "code_edit": "a = 1\nb = 2\n# ... existing code ...\n"}),
        )
        self.assert_event(2, "s1", 3)
        self.assert_event(3, "s1", 5)

    def test_a_file_with_the_same_name_is_another_file(self):
        (self.repo / "utils.py").write_text("import os\n")
        self.commit("import os\n", path="pkg/utils.py")
        self.session("s1", "start", ("Write", {"file_path": "utils.py", "content": "import os\n"}))
        # The same repository in a directory that is gone: only the path's end can match.
        self.store.create_session(SessionMeta(
            session_id="gone", started_at=COMMIT_TIME - 60, attribution={"git_repo": REMOTE}))
        self.store.append_event("gone", TraceEvent(
            event_type=EventType.TOOL_CALL, timestamp=COMMIT_TIME - 50, session_id="gone",
            data={"tool_name": "Write", "arguments": {"file_path": "utils.py", "content": "import os\n"}}))
        self.assertEqual(self.blame(1, "pkg/utils.py").confidence, "unknown")

    def test_a_codex_change_that_adds_the_file(self):
        self.commit("- a = 1\n")
        for name, changes in (
            ("map", {"calc.py": {"add": {"content": "- a = 1\n"}}}),
            ("typed", {"calc.py": {"type": "add", "content": "- a = 1\n"}}),
            ("list", [{"path": "calc.py", "kind": {"type": "add"}, "diff": "- a = 1\n"}]),
        ):
            with self.subTest(shape=name):
                self.session(name, "start", ("apply_patch", {"changes": changes}))
                self.assert_event(1, name, 3)
                shutil.rmtree(self.root / "traces" / name)

    def test_a_copy_with_other_neighbours_is_not_exact(self):
        self.commit("a = 1\nvalue = load()\nb = 2\nc = 3\nd = 4\nvalue = load()\ne = 5\n")
        self.session("s1", "write it", ("Write", {
            "file_path": "calc.py", "content": "a = 1\nb = 2\nc = 3\nd = 4\nvalue = load()\ne = 5\n"}))
        result = self.blame(2)
        self.assertEqual((result.confidence, result.session_id), ("commit_linked", "s1"))
        self.assertIn("on 2 lines", result.reason)
        self.assert_event(6, "s1", 3)

    def test_neighbours_that_repeat_do_not_make_a_copy_exact(self):
        block = "try:\n    {}()\nexcept Exception:\n    pass\n"
        self.commit(block.format("a") + block.format("b"))
        self.session("s1", "p", ("Write", {"file_path": "calc.py", "content": block.format("a")}))
        # A person typed the second block.
        result = self.blame(8)
        self.assertEqual((result.confidence, result.session_id), ("commit_linked", "s1"))
        self.assertIn("match another of them as well", result.reason)
        self.assert_event(4, "s1", 3)

    def test_a_session_in_another_directory_is_not_linked(self):
        self.commit(SOURCE)
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        for path in (str(elsewhere / "calc.py"), "calc.py"):
            with self.subTest(path=path):
                self.raw_session("other", elsewhere, {"file_path": path, "content": SOURCE})
                self.assertEqual(self.blame(2).confidence, "unknown")
                shutil.rmtree(self.root / "traces" / "other")

    def test_an_unverified_session_in_a_parent_directory_wrote_here(self):
        self.commit(SOURCE)
        self.raw_session("parent", self.root,
                         {"file_path": str(self.repo / "calc.py"), "content": SOURCE})
        self.assert_event(2, "parent", 2)

    def test_a_rewrite_by_a_session_with_no_directory_does_not_take_the_line(self):
        final = "a = 1\nadded = 1\nb = 2\n"
        self.commit(final)
        self.session("author", "add it", ("Edit", {
            "file_path": "calc.py", "old_string": "a = 1\n", "new_string": "a = 1\nadded = 1\n"}))
        # Known to be this repository by its remote, with no directory recorded.
        self.store.create_session(SessionMeta(
            session_id="later", started_at=COMMIT_TIME - 300, attribution={"git_repo": REMOTE}))
        self.store.append_event("later", TraceEvent(
            event_type=EventType.TOOL_CALL, timestamp=COMMIT_TIME - 299, session_id="later",
            event_id="later-0", data={"tool_name": "Write", "arguments": {
                "file_path": "calc.py", "content": final}}))
        self.assert_event(2, "author", 3)

    def test_an_earlier_write_in_another_clone_is_not_the_line(self):
        self.commit(SOURCE)
        clone = self.root / "clone"
        clone.mkdir()
        write = {"file_path": "calc.py", "content": SOURCE}
        self.raw_session("clone", clone, write, start=COMMIT_TIME - 3000, repo=REMOTE)
        self.raw_session("here", self.repo, write, repo=REMOTE)
        result = self.blame(2)
        self.assertEqual((result.confidence, result.session_id, result.also),
                         ("commit_linked", "here", ("clone",)))

    def test_a_session_whose_directory_is_gone_is_a_weak_link(self):
        self.commit(SOURCE)
        self.raw_session("gone", self.root / "gone", {"file_path": "calc.py", "content": SOURCE})
        self.assertEqual(self.assert_event(2, "gone", 2).link, "file_overlap_unverified")
        # Nothing says which of two such sessions wrote the line.
        self.raw_session("gone2", self.root / "gone2", {"file_path": "calc.py", "content": SOURCE})
        result = self.blame(2)
        self.assertEqual((result.confidence, result.session_id), ("unknown", ""))
        self.assertIn("equally well", result.reason)

    def test_a_first_line_after_a_byte_order_mark_counts_as_equal(self):
        self.commit("\ufeffimport os\nx = 1\ny = 2\nimport os\n")
        self.session("s1", "p", ("Write", {
            "file_path": "calc.py", "content": "\ufeffx = 1\ny = 2\nimport os\n"}))
        # A person typed line 1.
        result = self.blame(1)
        self.assertEqual((result.confidence, result.equal), ("commit_linked", 2))
        self.assert_event(4, "s1", 3)

    def test_a_later_line_equal_to_one_after_a_byte_order_mark(self):
        self.commit("\ufeffimport os\nx = 1\ny = 2\nimport os\n")
        self.session("s1", "p", ("Write", {
            "file_path": "calc.py", "content": "\ufeffimport os\nx = 1\ny = 2\n"}))
        # A person typed line 4.
        result = self.blame(4)
        self.assertEqual((result.confidence, result.equal), ("commit_linked", 2))
        self.assert_event(1, "s1", 3)

    def test_an_earlier_write_in_another_worktree_is_not_the_line(self):
        self.commit("base = 0\n", when=COMMIT_TIME - 200_000)
        other = self.root / "wt-b"
        self.git("worktree", "add", "-q", "-b", "feature-b", str(other))
        final = "base = 0\nimport json\nmain_only = 1\n"
        self.raw_session("other-branch", other, {
            "file_path": str(other / "calc.py"), "content": "base = 0\nimport json\nb_only = 2\n",
        }, start=COMMIT_TIME - 3000, repo=REMOTE, branch="feature-b")
        self.raw_session("this-branch", self.repo, {
            "file_path": str(self.repo / "calc.py"), "content": final,
        }, start=COMMIT_TIME - 1000, repo=REMOTE, branch="main")
        self.commit(final)
        self.assert_event(2, "this-branch", 2)

    def test_a_commit_merged_from_a_worktree(self):
        self.commit("base = 0\n", when=COMMIT_TIME - 200_000)
        other = self.root / "wt-b"
        self.git("worktree", "add", "-q", "-b", "feature-b", str(other))
        final = "base = 0\nadded = 1\n"
        write = {"file_path": str(other / "calc.py"), "content": final}
        self.raw_session("there", other, write, start=COMMIT_TIME - 3000, repo=REMOTE)
        (other / "calc.py").write_text(final)
        self.git("-C", str(other), "commit", "-qam", "there")
        self.git("merge", "-q", "--ff-only", "feature-b")
        self.assert_event(2, "there", 2)
        # The same text written in both trees could be from either.
        self.raw_session("here", self.repo, {"file_path": "calc.py", "content": final}, repo=REMOTE)
        result = self.blame(2)
        self.assertEqual((result.confidence, result.session_id, result.also),
                         ("commit_linked", "here", ("there",)))
        self.assertIn("equally well", result.reason)

    def test_two_writes_of_one_session_in_two_worktrees_still_tie(self):
        self.commit("a = 1\n", when=COMMIT_TIME - 200_000)
        other = self.root / "wt-b"
        self.git("worktree", "add", "-q", "-b", "feature-b", str(other))
        self.commit("a = 1\nb = 2\n")
        self.session("s1", "start",
                     ("Write", {"file_path": str(self.repo / "calc.py"), "content": "a = 1\nb = 2\n"}),
                     ("Write", {"file_path": str(other / "calc.py"), "content": "a = 1\nb = 2\n"}))
        self.assertEqual(self.blame(2).confidence, "commit_linked")

    def test_one_patch_that_changes_the_file_in_two_worktrees(self):
        self.commit("a = 1\n", when=COMMIT_TIME - 200_000)
        other = self.root / "wt-b"
        self.git("worktree", "add", "-q", "-b", "feature-b", str(other))
        self.commit("a = 1\nb = 2\n")
        self.session("s1", "start", ("apply_patch", {"command": (
            f"*** Begin Patch\n*** Update File: {self.repo}/calc.py\n@@\n a = 1\n+b = 2\n"
            f"*** Update File: {other}/calc.py\n@@\n a = 1\n-b = 2\n+c = 3\n*** End Patch")}))
        self.assert_event(2, "s1", 3)

    def test_one_patch_that_writes_the_same_lines_in_two_worktrees(self):
        self.commit("a = 1\n", when=COMMIT_TIME - 200_000)
        other = self.root / "wt-b"
        self.git("worktree", "add", "-q", "-b", "feature-b", str(other))
        self.commit("a = 1\nb = 2\n")
        self.session("s1", "start", ("apply_patch", {"command": (
            f"*** Begin Patch\n*** Update File: {self.repo}/calc.py\n@@\n a = 1\n+b = 2\n"
            f"*** Update File: {other}/calc.py\n@@\n a = 1\n+b = 2\n*** End Patch")}))
        self.assert_event(2, "s1", 3)

    def test_a_rewrite_takes_a_line_typed_before_it(self):
        # Documented: a trace does not hold the file as it was before the write.
        self.commit("a = 1\n", when=COMMIT_TIME - 200_000)
        final = "a = 1\nperson = typed()\nagent = wrote()\n"
        self.commit(final)
        self.session("s1", "rewrite", ("Write", {"file_path": "calc.py", "content": final}))
        self.assert_event(2, "s1", 3)

    def test_a_dry_run_did_not_write_the_line(self):
        self.commit(SOURCE)
        step = {"path": "calc.py", "edits": [{"oldText": "", "newText": SOURCE}]}
        self.session("s1", "start", ("mcp__filesystem__edit_file", {**step, "dryRun": True}),
                     ("mcp__filesystem__edit_file", step))
        self.assert_event(2, "s1", 5)

    def test_a_file_write_event_under_an_edit_call_is_that_edit(self):
        self.commit("a = 1\n")
        self.session("s1", "start",
                     ("Write", {"file_path": "calc.py", "content": "a = 1\n"}),
                     ("Edit", {"file_path": "calc.py", "old_string": "a = 1\n", "new_string": ""}))
        self.assertEqual(self.blame(1).confidence, "commit_linked")
        self.store.append_event("s1", TraceEvent(
            event_type=EventType.FILE_WRITE, timestamp=COMMIT_TIME - 500, session_id="s1",
            event_id="s1-again", parent_id="s1-2", data={"path": "calc.py", "content": "a = 1\n"}))
        self.assertEqual(self.blame(1).confidence, "commit_linked")

    def test_large_writes_take_linear_time(self):
        self.commit("}\n" * 50_000 + "x = 1\n")
        flips = [{"old_string": old, "new_string": new}
                 for old, new in (("x = 2\n", "x = 1\n"), ("x = 1\n", "x = 2\n")) * 10_000]
        flips.append({"old_string": "x = 2\n", "new_string": "x = 1\n"})
        self.session(
            "s1", "start",
            ("Write", {"file_path": "calc.py", "content": "}\n" * 50_000 + "x = 2\n"}),
            ("MultiEdit", {"file_path": "calc.py", "edits": flips}),
        )
        began = time.process_time()
        self.assert_event(50_001, "s1", 5)
        self.blame(100)
        self.assertLess(time.process_time() - began, 20)

    def test_a_line_without_a_word_needs_a_neighbour(self):
        self.commit("function f() {\n  go()\n}\n", path="a.js")
        self.session("s1", "start", ("Edit", {"file_path": "a.js", "old_string": "", "new_string": "}\n"}))
        result = self.blame(3, "a.js")
        self.assertEqual((result.confidence, result.event, result.prompt), ("commit_linked", None, ""))
        self.session("s2", "start", ("Write", {"file_path": "a.js", "content": "function f() {\n  go()\n}\n"}))
        self.assert_event(3, "s2", 3, "a.js")

    def test_a_failed_edit_did_not_write_the_line(self):
        self.commit(SOURCE)
        edit = ("Edit", {"file_path": "calc.py", "old_string": "x", "new_string": SOURCE})
        self.session("s1", "start", (*edit, {"is_error": True, "error": "no match"}), edit)
        self.assert_event(2, "s1", 5)

    def test_a_text_editor_view_did_not_write_the_file(self):
        self.commit(SOURCE)
        for number, name in enumerate(("str_replace_editor", "Str_Replace_Based_Edit_Tool",
                                       "mcp__editor__str_replace_editor")):
            self.session(f"viewer{number}", "look", (name, {"command": "view", "path": "calc.py"}),
                         start=COMMIT_TIME - 300 + number)
        result = self.blame(2)
        self.assertEqual((result.confidence, result.session_id, result.also), ("unknown", "", ()))
        self.session("author", "add", ("str_replace_editor", {
            "command": "create", "path": "calc.py", "file_text": SOURCE}))
        self.assertEqual(self.assert_event(2, "author", 3).also, ())

    def test_shell_and_partial_writes_are_commit_linked(self):
        self.commit("value = 2\n")
        for session_id, step in (
            ("shell", ("Bash", {"command": "echo 'value = 2' > calc.py"})),
            ("part", ("Edit", {"file_path": "calc.py", "old_string": "1", "new_string": "2"})),
        ):
            with self.subTest(step=session_id):
                self.session(session_id, "start", step)
                result = self.blame(1)
                self.assertEqual((result.confidence, result.number), ("commit_linked", 0))
                self.assertIn("no recorded write", result.reason)
                shutil.rmtree(self.root / "traces" / session_id)

    def test_the_commit_names_the_file_before_a_rename(self):
        first = self.commit(SOURCE)
        self.git("mv", "calc.py", "math.py")
        self.commit("# title\n" + SOURCE, path="math.py", when=COMMIT_TIME + 200_000)
        self.session("s1", "start", ("Write", {"file_path": "calc.py", "content": SOURCE}))
        result = self.assert_event(3, "s1", 3, "math.py")
        self.assertEqual((result.blamed.commit, result.blamed.path, result.blamed.number),
                         (first, "calc.py", 2))

    def test_crlf_and_non_ascii(self):
        self.commit("caf\u00e9 = 1\r\nb = 2\r\n", path="caf\u00e9 \"q\".py")
        self.session("s1", "start", ("Write", {"file_path": "caf\u00e9 \"q\".py", "content": "caf\u00e9 = 1\nb = 2\n"}))
        self.assert_event(1, "s1", 3, "caf\u00e9 \"q\".py")

    def test_only_sessions_near_the_commit_count(self):
        self.commit(SOURCE)
        write = ("Write", {"file_path": "calc.py", "content": SOURCE})
        self.session("early", "start", write, start=COMMIT_TIME - 200_000)
        self.session("late", "start", write, start=COMMIT_TIME + 90_000)
        result = self.blame(2)
        self.assertEqual((result.confidence, result.session_id), ("unknown", ""))
        self.assertIn("no recorded session wrote the file", result.reason)

    def test_newer_sessions_do_not_hide_an_old_one(self):
        self.commit(SOURCE)
        self.session("old", "start", ("Write", {"file_path": "calc.py", "content": SOURCE}))
        for number in range(3):
            self.session(f"new{number}", "start", start=COMMIT_TIME + 90_000)
        with mock.patch("agent_trace.blame._MAX_LINK_SCAN", 1):
            self.assert_event(2, "old", 3)

    def test_repository_links(self):
        self.commit(SOURCE)
        step = {"file_path": "calc.py", "content": SOURCE}
        self.session("other", "start", ("Write", step), repo="https://github.com/owner/elsewhere")
        self.assertEqual(self.blame(2).confidence, "unknown")
        self.session("weak", "start", ("Write", {**step, "content": "else\n"}), repo="")
        result = self.blame(2)
        self.assertEqual((result.confidence, result.session_id), ("unknown", ""))
        self.assertIn("not known to be from this repository", result.reason)
        self.session("weak2", "start", ("Write", step), repo="")
        self.assertEqual(self.assert_event(2, "weak2", 3).link, "file_overlap_unverified")
        self.session("strong", "start", ("Write", step))
        result = self.assert_event(2, "strong", 3)
        self.assertEqual((result.link, result.also), ("file_overlap", ()))

    def test_trailer(self):
        write = ("Write", {"file_path": "calc.py", "content": SOURCE})
        self.session("near", "start", write)
        self.session("named", "start", write, start=COMMIT_TIME - 900_000)
        self.commit(SOURCE, message="change\n\nAgent-Strace-Session: named\nAgent-Strace-Session: ../x")
        result = self.assert_event(2, "named", 3)
        self.assertEqual((result.link, result.also), ("commit_trailer", ()))

    def test_amp_trailer(self):
        thread = "T-01a2bd14-2a4c-743b-ba12-3a71603c262a"
        write = ("Write", {"file_path": "calc.py", "content": SOURCE})
        self.session("near", "start", write)
        self.session(thread, "start", write, start=COMMIT_TIME - 900_000)
        self.commit(SOURCE, message=f"change\n\nAmp-Thread-ID: https://ampcode.com/threads/{thread}")
        result = self.assert_event(2, thread, 3)
        self.assertEqual((result.link, result.also), ("commit_trailer", ()))
        # A thread that was never recorded or imported leaves the line unknown:
        # the trailer says that the session near the commit is not the one.
        shutil.rmtree(self.root / "traces" / thread)
        result = self.blame(2)
        self.assertEqual((result.confidence, result.session_id), ("unknown", ""))
        self.assertIn("not in the trace store", result.reason)

    def test_both_trailers_in_one_commit(self):
        self.session("named", "start", ("Write", {"file_path": "calc.py", "content": SOURCE}))
        self.commit(SOURCE, message="change\n\nAmp-Thread-ID: https://ampcode.com/threads/T-1\n"
                                    "Agent-Strace-Session: named")
        result = self.assert_event(2, "named", 3)
        self.assertEqual(result.blamed.trailers, ("T-1", "named"))

    def test_only_the_first_trailers_are_read(self):
        self.session("named", "start", ("Write", {"file_path": "calc.py", "content": SOURCE}))
        rows = [f"Agent-Strace-Session: none-{number}" for number in range(50)]
        self.commit(SOURCE, message="\n".join(["change", "", *rows, "Agent-Strace-Session: named"]))
        result = self.blame(2)
        self.assertEqual((result.confidence, len(result.blamed.trailers)), ("unknown", 50))
        self.git("commit", "-q", "--amend", "-m",
                 "\n".join(["change", "", *rows[1:], "Agent-Strace-Session: named"]))
        self.assert_event(2, "named", 3)

    def test_trailer_ignores_a_write_after_the_commit(self):
        self.session("named", "start", ("Write", {"file_path": "calc.py", "content": SOURCE}),
                     start=COMMIT_TIME + 400_000)
        self.commit(SOURCE, message="change\n\nAgent-Strace-Session: named")
        self.assertEqual(self.blame(2).confidence, "commit_linked")

    def test_trailer_includes_the_subagents(self):
        self.session("top", "from a person", ("Task", {"prompt": "sub task"}))
        self.session("child", "from the agent", ("Write", {"file_path": "calc.py", "content": SOURCE}),
                     parent="top", start=COMMIT_TIME - 500)
        self.commit(SOURCE, message="change\n\nAgent-Strace-Session: top")
        self.assertEqual(self.assert_event(2, "child", 3).prompt, "from a person")

    @unittest.skipIf(os.name == "nt", "the fake gpg is a shell script")
    def test_a_shown_signature_is_not_a_trailer(self):
        gpg = self.root / "gpg"
        gpg.write_text("#!/bin/sh\ncat >/dev/null\n"
                       "echo '[GNUPG:] SIG_CREATED ' >&2\necho '-----BEGIN PGP SIGNATURE-----'\n"
                       "echo x\necho '-----END PGP SIGNATURE-----'\n")
        gpg.chmod(0o755)
        self.git("config", "gpg.program", str(gpg))
        self.git("config", "log.showSignature", "true")
        (self.repo / "calc.py").write_text(SOURCE)
        self.git("add", "-A")
        self.git("commit", "-q", "-S", "-m", "signed")
        self.session("s1", "start", ("Write", {"file_path": "calc.py", "content": SOURCE}))
        self.assert_event(2, "s1", 3)

    def test_trailer_without_a_match_or_a_session(self):
        self.session("near", "start", ("Write", {"file_path": "calc.py", "content": SOURCE}))
        self.session("named", "start", ("Bash", {"command": "make"}))
        self.commit(SOURCE, message="change\n\nAgent-Strace-Session: named")
        result = self.blame(2)
        self.assertEqual((result.confidence, result.session_id, result.link),
                         ("commit_linked", "named", "commit_trailer"))
        shutil.rmtree(self.root / "traces" / "named")
        result = self.blame(2)
        self.assertEqual((result.confidence, result.session_id), ("unknown", ""))
        self.assertIn("not in the trace store", result.reason)

    def test_uncommitted_line(self):
        self.commit("a = 1\n", when=int(time.time()) - 200_000)
        (self.repo / "calc.py").write_text("a = 1\nb = 2\n")
        self.assertEqual(self.blame(2).confidence, "unknown")
        self.session("now", "start", ("Edit", {
            "file_path": "calc.py", "old_string": "a = 1\n", "new_string": "a = 1\nb = 2\n",
        }), start=time.time() - 60)
        self.assertIsNone(self.assert_event(2, "now", 3).to_dict()["commit"])
        self.assertEqual(self.blame(1).confidence, "unknown")
        # No commit links the session, so a line it did not write stays unknown.
        (self.repo / "calc.py").write_text("a = 1\nb = 2\nc = 3\n")
        result = self.blame(3)
        self.assertEqual((result.confidence, result.session_id), ("unknown", ""))
        self.assertIn("no recorded write added", result.reason)

    def test_a_file_git_does_not_track(self):
        self.commit("a = 1\n", path="new1.py")
        # As a pattern, the last name would match the tracked file.
        for path in ("pkg/new.py", "-x.py", "new[1].py"):
            with self.subTest(path=path):
                (self.repo / path).parent.mkdir(exist_ok=True)
                (self.repo / path).write_text(SOURCE)
                self.session("now", "start", ("Write", {"file_path": path, "content": SOURCE}),
                             start=time.time() - 60)
                result = self.assert_event(2, "now", 3, path)
                self.assertEqual((result.blamed.commit, result.blamed.path), ("", path))
                with self.assertRaisesRegex(BlameError, "has only 6 lines"):
                    self.blame(7, path)
                shutil.rmtree(self.root / "traces" / "now")

    def test_a_file_name_that_looks_like_an_option(self):
        self.commit(SOURCE, path="-x.py")
        self.session("s1", "start", ("Write", {"file_path": "-x.py", "content": SOURCE}))
        self.assertTrue(self.assert_event(2, "s1", 3, "-x.py").blamed.commit)

    def test_shallow_clone(self):
        self.commit(SOURCE, when=COMMIT_TIME - 200_000)
        self.commit("x = 1\n", path="other.py")
        self.session("s1", "start", ("Write", {"file_path": "calc.py", "content": SOURCE}))
        clone = self.root / "clone"
        self.git("clone", "-q", "--depth", "1", self.repo.as_uri(), str(clone))
        result = blame(self.store, str(clone / "calc.py"), 2)
        self.assertEqual(result.confidence, "unknown")
        self.assertIn("shallow", result.reason)

    def test_unreadable_session_is_skipped(self):
        self.commit(SOURCE)
        write = ("Write", {"file_path": "calc.py", "content": SOURCE})
        self.session("bad", "start", write)
        self.session("good", "start", write)
        with (self.root / "traces" / "bad" / "events.ndjson").open("a") as events:
            events.write("{\n")
        self.assertEqual(self.assert_event(2, "good", 3).also, ())


class TestPrompt(BlameCase):
    WRITE = ("Write", {"file_path": "calc.py", "content": SOURCE})

    def setUp(self):
        super().setUp()
        self.commit(SOURCE)

    def test_the_last_prompt_before_the_event(self):
        self.session("s1", "first", "second", self.WRITE, "third")
        self.assertEqual(self.blame(2).prompt, "second")

    def test_a_prompt_the_app_wrote_is_skipped(self):
        self.raw_session("s1", self.repo, {"prompt": "from a person"},
                         {"prompt": "This is an app-generated request for a suggested next user message."},
                         {"file_path": "calc.py", "content": SOURCE}, repo=REMOTE)
        self.assertEqual(self.assert_event(2, "s1", 4).prompt, "from a person")

    def test_a_stored_prompt_with_a_secret_is_redacted(self):
        token = "ghp_" + "a1B2c3D4e5" * 4
        self.raw_session("raw", self.repo, {"prompt": f"use {token} now"},
                         {"file_path": "calc.py", "content": SOURCE}, repo=REMOTE)
        self.assertIn(token, (self.root / "traces" / "raw" / "events.ndjson").read_text())
        self.assertEqual(self.blame(2).prompt, "use [REDACTED:github-token] now")

    def test_redacted_before_it_is_cut(self):
        token = "ghp_" + "a1B2c3D4e5" * 4
        self.session("s1", "x" * 95 + f"\n  use {token} here", self.WRITE)
        prompt = self.blame(2).prompt
        self.assertNotIn("ghp_", prompt)
        self.assertLessEqual(len(prompt), 120)
        self.assertTrue(prompt.endswith("..."))

    def test_a_subagent_shows_the_prompt_of_its_parent(self):
        self.session("top", "from a person", ("Task", {"prompt": "sub task"}), "later",
                     start=COMMIT_TIME - 700)
        self.session("child", "from the parent agent", self.WRITE, parent="top")
        result = self.assert_event(2, "child", 3)
        self.assertEqual(result.prompt, "from a person")

    def test_a_subagent_whose_parent_is_missing_has_no_prompt(self):
        self.session("gone", "from a person")
        self.session("child", "from the parent agent", self.WRITE, parent="gone")
        shutil.rmtree(self.root / "traces" / "gone")
        self.assertEqual(self.blame(2).prompt, "")


class TestCommand(BlameCase):
    def run_blame(self, target, as_json=False):
        out, err = io.StringIO(), io.StringIO()
        args = argparse.Namespace(target=target, json=as_json, trace_dir=str(self.root / "traces"))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cmd_blame(args)
        return code, out.getvalue(), err.getvalue()

    def test_text(self):
        sha = self.commit(SOURCE)
        self.session("s1", "add \x1b[31mred", ("Write", {"file_path": "calc.py", "content": SOURCE}))
        target = f"{self.repo}/calc.py"
        code, out, err = self.run_blame(f"{target}:2")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, (
            f"\n{target}:2\n\n"
            f"  Commit:      {sha[:12]} (calc.py:2)\n"
            "  Confidence:  exact\n"
            "  Session:     s1 (session wrote the file)\n"
            "  Event:       #3 Write, 2023-11-14 22:03:22 UTC\n"
            "  Prompt:      add \\x1b[31mred\n"
            "\nWhat led to it: agent-strace why s1 3\n\n"
        ))
        self.assertNotIn("return a + b", out)

    @unittest.skipIf(os.name == "nt", "Windows has no such file names")
    def test_control_characters_are_escaped(self):
        name = "e\x1b[2Jf.py"
        write = ("\x1b]0;title\x07write_file", {"path": name, "content": SOURCE})
        self.commit(SOURCE, path=name)
        self.session("s1", "go", write)
        self.session("s2", "go", write, start=COMMIT_TIME - 300)
        out = self.run_blame(f"{self.repo}/{name}:2")[1]
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)
        self.assertIn("(e\\x1b[2Jf.py:2)", out)
        self.assertIn("#3 \\x1b]0;title\\x07write_file,", out)
        err = self.run_blame(f"{self.repo}/no\x1b[2J.py:1")[2]
        self.assertIn("no such file", err)
        self.assertNotIn("\x1b", err)

    def test_session_ids_are_escaped(self):
        self.commit(SOURCE)
        result = BlameResult("calc.py", 2, blame_line(str(self.repo / "calc.py"), 2), "exact", "",
                             "s\x1b[1m", "file_overlap", 1,
                             TraceEvent(event_type=EventType.FILE_WRITE, timestamp=1.0),
                             "", ("other\x1b[2m",))
        out = io.StringIO()
        format_blame(result, out)
        self.assertNotIn("\x1b", out.getvalue())
        self.assertIn("Session:     s\\x1b[1m (", out.getvalue())
        self.assertIn("Also linked: other\\x1b[2m\n", out.getvalue())
        self.assertIn("agent-strace why s\\x1b[1m 1\n", out.getvalue())

    def test_text_says_when_the_file_repeats_the_line(self):
        text = "def f():\n    pass\ndef g():\n    pass\n"
        self.commit(text)
        self.session("s1", "start", ("Write", {"file_path": "calc.py", "content": text}))
        self.assertIn("  Equal lines: 2 in the file", self.run_blame(f"{self.repo}/calc.py:2")[1])
        self.assertNotIn("Equal lines", self.run_blame(f"{self.repo}/calc.py:1")[1])

    def test_unknown_is_not_an_error(self):
        self.commit(SOURCE)
        code, out, err = self.run_blame(f"{self.repo}/calc.py:2", as_json=True)
        self.assertEqual((code, err), (0, ""))
        data = json.loads(out)
        self.assertEqual((data["confidence"], data["session_id"], data["event"], data["prompt"]),
                         ("unknown", None, None, None))
        # Nothing is written, so a store that does not exist is not created.
        self.assertFalse((self.root / "traces" / "s1").exists())

    def test_errors(self):
        self.commit(SOURCE)
        outside = self.root / "plain.txt"
        outside.write_text("x\n")
        for target, message in (
            ("calc.py", "expected FILE:LINE"),
            (f"{self.repo}/none.py:1", "no such file"),
            (f"{self.repo}/calc.py:99", "git blame failed"),
            (f"{outside}:1", "git blame failed"),
        ):
            with self.subTest(target=target):
                code, out, err = self.run_blame(target)
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(err.startswith("blame: "), err)
                self.assertIn(message, err)
                self.assertEqual(err.count("\n"), 1)


if __name__ == "__main__":
    unittest.main()
