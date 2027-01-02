"""Tests for exporting a session as a task that can be run again."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.cli import _run_handler, build_parser, cmd_export
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.review_note import _run_git
from agent_trace.store import TraceStore
from agent_trace.task_export import GRADING_FIELDS

DAY = 86400
START = int(time.time()) - 40 * DAY
SESSION = "task00000001"
CODE = "def total(items):\n    amount = 0\n    for item in items:\n        amount += item\n    return amount\n"
FIXED = CODE.replace("amount = 0", "amount = 1")
TESTS = "from app import total\n\n\ndef test_total():\n    assert total([]) == 1\n"
FAILING = "FAILED tests/test_app.py::test_total - assert\nPASSED tests/test_app.py::test_other\n"
PASSING = "PASSED tests/test_app.py::test_total\nPASSED tests/test_app.py::test_other\n"


class TaskCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.traces = self.root / "traces"
        self.store = TraceStore(self.traces)
        self.git("init", "-q", "-b", "main")
        self.base = self.commit("feat: total", {"app.py": CODE, "README.md": "hello\n"})
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)

    def git(self, *args, when=START):
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "dev@example.com",
            "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": "dev@example.com",
            "GIT_AUTHOR_DATE": f"@{when} +0000", "GIT_COMMITTER_DATE": f"@{when} +0000",
        }
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True, capture_output=True, env=env,
        ).stdout.decode().strip()

    def commit(self, message, files, when=START):
        for name, data in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data if isinstance(data, bytes) else data.encode())
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, when=when)
        return self.git("rev-parse", "HEAD")

    def fix(self, when=START + 600):
        return self.commit("fix: start at one", {"app.py": FIXED, "tests/test_app.py": TESTS}, when)

    def session(self, before=FAILING, after=PASSING, prompt="Fix the total", runner="pytest -rA", **attribution):
        meta = SessionMeta(session_id=SESSION, agent_name="codex", attribution={
            "working_dir": str(self.repo), "git_repo": "https://user:secret@github.com/acme/app.git",
            "git_commit": self.base[:7], **attribution,
        })
        meta.started_at = START + 60
        self.store.create_session(meta)
        events = [(EventType.SESSION_START, {"provider": "codex", "model": "model-a", "config_inventory": {
            "agent": "codex", "agent_version": "1.2.3", "files": [
                {"kind": "instructions", "scope": "project", "path": "AGENTS.md", "digest": "0123456789abcdef"},
                {"kind": "hooks", "scope": "user", "digest": "fedcba9876543210"},
            ],
        }})]
        if prompt:
            events.append((EventType.USER_PROMPT, {"prompt": prompt}))
        steps = [
            ("Bash", {"command": f"{runner} --private-path=/home/dev"}, before),
            ("Edit", {"file_path": str(self.repo / "app.py"), "old_string": "    amount = 0",
                      "new_string": "    amount = 1"}, "ok"),
            ("Bash", {"command": runner}, after),
        ]
        for index, (tool, arguments, result) in enumerate(steps):
            if result is None:
                continue
            events.append((EventType.TOOL_CALL, {
                "tool_name": tool, "arguments": arguments, "tool_use_id": f"t{index}"}))
            events.append((EventType.TOOL_RESULT, {"tool_name": tool, "result": result, "tool_use_id": f"t{index}"}))
        for index, (kind, data) in enumerate(events):
            self.store.append_event(SESSION, TraceEvent(kind, START + 61 + index, session_id=SESSION, data=data))

    def export(self, *flags, commits="main~1..main"):
        argv = ["--trace-dir", str(self.traces), "export", SESSION, "--format", "task", *flags]
        if commits:
            argv += ["--commits", commits]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            args = build_parser().parse_args(argv)
            code = _run_handler(args, cmd_export)
        return code, out.getvalue(), err.getvalue()

    def row(self, *flags, **kwargs):
        code, out, err = self.export(*flags, **kwargs)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.count("\n"), 1)
        return json.loads(out)

    def refused(self, reason, *flags, **kwargs):
        code, out, err = self.export(*flags, **kwargs)
        self.assertEqual((code, out), (1, ""))
        self.assertIn(reason, err)


class TestRow(TaskCase):
    def test_the_fields_of_a_task(self):
        self.fix()
        self.session()
        row = self.row("--include-prompt")
        self.assertEqual(
            {key: row[key] for key in row if key not in ("patch", "test_patch")},
            {
                "schema_version": "agent-strace-task/0",
                "instance_id": SESSION,
                "repo": "acme/app",
                "base_commit": self.base,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(START + 60)),
                "problem_statement": "Fix the total",
                "environment": {
                    "runners": ["pytest"], "agent": "codex", "agent_version": "1.2.3", "models": ["model-a"],
                    "instructions": [{"kind": "instructions", "scope": "project", "path": "AGENTS.md",
                                      "digest": "0123456789abcdef"}],
                },
                "FAIL_TO_PASS": ["tests/test_app.py::test_total"],
                "PASS_TO_PASS": ["tests/test_app.py::test_other"],
                "outcome": {"state": "untouched", "days": 14},
            },
        )

    def test_the_patches_rebuild_the_range_on_the_base_commit(self):
        latin = "# caf\u00e9\n"
        end = self.commit("fix: start at one", {
            "app.py": FIXED, "tests/test_app.py": TESTS, "logo.bin": b"\0\1\2diff --git a b\n",
            "notes.md": latin + "diff --git a/x b/x\n",
        }, START + 600)
        self.session()
        row = self.row()
        self.assertNotIn("tests/", row["patch"])
        self.assertNotIn("app.py b/app.py", row["test_patch"])
        self.git("checkout", "-q", self.base)
        for part in ("patch", "test_patch"):
            (self.root / part).write_bytes(row[part].encode())
            self.git("apply", "--index", str(self.root / part))
        self.assertEqual(self.git("write-tree"), self.git("rev-parse", f"{end}^{{tree}}"))

    def test_a_file_that_became_a_link_stays_in_its_patch(self):
        (self.repo / "README.md").unlink()
        try:
            (self.repo / "README.md").symlink_to("app.py")
        except OSError:  # pragma: no cover - Windows without the right to make links
            self.skipTest("needs symlinks")
        self.fix()
        self.session()
        row = self.row()
        self.assertEqual(row["patch"].count("diff --git a/README.md"), 2)
        self.assertEqual(row["test_patch"].count("diff --git"), 1)

    def test_the_settings_of_the_user_do_not_change_the_patch(self):
        self.base = self.commit("docs: notes", {"caf\u00e9.md": "one\n\ntwo\n"}, START + 30)
        self.commit("fix: start at one", {
            "app.py": FIXED, "tests/test_app.py": TESTS, "caf\u00e9.md": "one\n\nthree\n",
        }, START + 600)
        self.session()
        expected = self.row()["patch"]
        self.assertIn('"a/caf\\303\\251.md"', expected)
        self.assertIn("\n one\n \n-two\n", expected)
        for name, value in (
            ("diff.noprefix", "true"), ("diff.mnemonicPrefix", "true"), ("diff.context", "0"),
            ("color.ui", "always"), ("diff.external", "false"),
            ("core.quotePath", "false"), ("diff.suppressBlankEmpty", "true"),
        ):
            self.git("config", name, value)
        self.assertEqual(self.row()["patch"], expected)

    @unittest.skipIf(os.name == "nt", "the monitor is a shell script")
    def test_the_monitor_of_the_clone_does_not_run(self):
        self.fix()
        self.session()
        ran = self.root / "ran"
        monitor = self.root / "monitor.sh"
        monitor.write_text(f"#!/bin/sh\necho ran >> '{ran}'\nexit 1\n")
        monitor.chmod(0o755)
        self.git("config", "core.fsmonitor", str(monitor))
        self.git("status")
        self.assertTrue(ran.exists())  # git does run it here
        ran.unlink()
        self.assertEqual(self.row()["outcome"], {"state": "untouched", "days": 14})
        self.assertFalse(ran.exists())

    def test_later_work_on_the_other_side_is_not_in_the_patch(self):
        self.git("checkout", "-q", "-b", "work")
        self.fix()
        self.git("checkout", "-q", "main")
        self.commit("docs: more", {"other.md": "x\n"}, START + 700)
        self.session()
        self.assertNotIn("other.md", self.row(commits="main..work")["patch"])

    def test_a_range_that_starts_after_the_start_commit(self):
        # The fix is in neither base_commit nor the patch, though the patch applies to base_commit.
        self.commit("fix: start at one", {"app.py": FIXED}, START + 300)
        end = self.commit("test: total", {"tests/test_app.py": TESTS, "README.md": "hello\nworld\n"}, START + 600)
        self.session()
        works = f"{self.base[:12]}..{end[:12]}"
        self.refused(f"use --commits {works}")
        self.assertIn("amount = 1", self.row(commits=works)["patch"])

    def test_a_range_that_is_not_based_on_the_start_commit(self):
        self.git("checkout", "-q", "-b", "work")
        self.fix()
        self.git("checkout", "-q", "main")
        self.base = self.commit("docs: more", {"other.md": "x\n"}, START + 30)
        self.session()
        self.refused("its last commit is not based on that one", commits="main..work")

    def test_a_range_that_shares_no_history_with_the_start_commit(self):
        self.git("checkout", "-q", "--orphan", "other")
        self.commit("feat: other", {"other.md": "x\n"}, START + 300)
        self.commit("docs: other", {"other.md": "y\n"}, START + 600)
        self.session()
        self.refused("its last commit is not based on that one", commits="other~1..other")

    def test_a_range_in_a_shallow_clone(self):
        # The start commit is there, but not the commits that link the range to it.
        self.git("tag", "start")
        for number in range(3):
            self.commit("docs: more", {"other.md": f"{number}\n"}, START + 300 + number)
        source, end = self.repo.as_uri(), self.git("rev-parse", "main")
        self.repo = self.root / "clone"
        self.repo.mkdir()
        self.git("clone", "-q", "--depth", "2", source, ".")
        self.git("fetch", "-q", "--depth", "1", "origin", "tag", "start")
        os.chdir(self.repo)
        self.session()
        self.refused(
            f"the clone is shallow, so git cannot tell whether {end[:12]} is based on {self.base[:12]}, "
            "the commit the session started on; run git fetch --unshallow first"
        )
        self.git("fetch", "-q", "--unshallow")
        self.refused(f"use --commits {self.base[:12]}..{end[:12]}")

    def test_a_range_that_git_cannot_compare_with_the_start_commit(self):
        self.commit("fix: start at one", {"app.py": FIXED}, START + 300)
        self.commit("docs: more", {"other.md": "x\n"}, START + 600)
        self.session()

        def broken(args, **kwargs):
            if "--is-ancestor" in args:
                return subprocess.CompletedProcess(args, 128, b"", b"fatal")
            return _run_git(args, **kwargs)

        with mock.patch("agent_trace.task_export._run_git", broken):
            self.refused("git could not read the --commits range")

    def test_changed_files_that_can_hold_secrets_are_listed(self):
        self.commit("fix: start at one", {
            "app.py": FIXED, "tests/test_app.py": TESTS, ".env": "API_KEY=abc123\n", "tests/.env": "A=b\n",
        }, START + 600)
        self.session()
        code, _, err = self.export()
        self.assertEqual(code, 0, err)
        self.assertIn('Files that can hold secrets, not redacted: ".env", "tests/.env"\n', err)
        self.assertNotIn("abc123", err)

    def test_no_list_without_such_files(self):
        self.fix()
        self.session()
        self.assertNotIn("secrets", self.export()[2])

    def test_the_prompt_is_left_out_with_a_reason(self):
        self.fix()
        self.session()
        code, out, err = self.export()
        row = json.loads(out)
        self.assertEqual((code, row["problem_statement"]), (0, ""))
        self.assertIn("private", row["problem_statement_reason"])
        self.assertIn("--include-prompt", err)
        self.assertNotIn("Fix the total", out + err)

    def test_a_session_without_a_prompt(self):
        self.fix()
        self.session(prompt="")
        self.assertEqual(self.row("--include-prompt")["problem_statement_reason"], "no prompt was recorded")

    def test_no_command_and_no_credentials(self):
        self.fix()
        self.session()
        text = json.dumps(self.row("--include-prompt"))
        for secret in ("private-path", "secret", str(self.root)):
            self.assertNotIn(secret, text)

    def test_an_outcome_that_is_not_known_yet(self):
        self.git("checkout", "-q", "-b", "work")
        self.fix()
        self.session()
        self.assertIsNone(self.row(commits="main..work")["outcome"])


class TestSplit(TaskCase):
    def test_the_task_file_does_not_hold_the_answer(self):
        self.fix()
        self.session()
        whole = self.row("--include-prompt")
        output = self.root / "task.jsonl"
        code, out, err = self.export("--include-prompt", "--split", "--output", str(output))
        self.assertEqual((code, out), (0, ""), err)
        task = json.loads(output.read_text())
        grading = json.loads((self.root / "task.grading.jsonl").read_text())
        self.assertFalse(set(GRADING_FIELDS) & set(task))
        for answer in ("amount = 1", "test_total", "untouched"):
            self.assertNotIn(answer, output.read_text())
        self.assertEqual({**task, **grading}, whole)
        self.assertEqual(set(task) & set(grading), {"schema_version", "instance_id"})

    def test_split_needs_an_output_file(self):
        self.refused("--split needs --output", "--split")


class TestRefused(TaskCase):
    def test_no_baseline(self):
        self.fix()
        self.session(before=None)
        self.refused("before the first edit")

    def test_no_later_run(self):
        self.fix()
        self.session(after=None)
        self.refused("no_rerun")

    def test_no_test_run(self):
        self.fix()
        self.session(before=None, after=None)
        self.refused("recorded no pytest")

    def test_no_test_that_the_change_fixed(self):
        self.fix()
        self.session(before=PASSING)
        self.refused("no recorded test went from failing to passing")

    def test_a_start_commit_that_is_missing(self):
        self.fix()
        self.session(git_commit="0123456")
        self.refused("0123456, is not in this clone")

    def test_a_start_commit_that_is_not_an_id(self):
        self.fix()
        self.session(git_commit="main")
        self.refused("did not record the commit")

    def test_ranges(self):
        self.fix()
        self.session()
        for commits, reason in (
            ("", "needs --commits RANGE"),
            ("main", "needs both ends"),
            ("--all..main", "plain git revision range"),
            ("main..missing", "not a commit in this clone"),
            (f"{self.base}..{self.base}", "changes no file"),
        ):
            with self.subTest(commits=commits):
                self.refused(reason, *([f"--commits={commits}"] if commits.startswith("-") else ()),
                             commits="" if commits.startswith("-") else commits)

    def test_a_file_that_is_not_utf_8(self):
        self.commit("fix: names", {"app.py": FIXED, "names.txt": b"caf\xe9\n"}, START + 600)
        self.session()
        self.refused("not UTF-8")

    def test_flags_of_another_format(self):
        self.session()
        for flags in (("--commits", "a..b"), ("--split",), ("--include-prompt",)):
            with self.subTest(flags=flags):
                self.refused(f"{flags[0]} is used only with --format task", "--format", "json", *flags, commits="")
        self.refused("--anonymize is not used with --format task", "--anonymize")


if __name__ == "__main__":
    unittest.main()
