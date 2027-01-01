"""Tests for comparing the code a check ran on with the code under review."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import cli, code_match, code_state, mcp_server
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.review_note import UnsupportedNote, _validate_code_state
from agent_trace.store import TraceStore

SECRET = "sk-" + "a1B2" * 12


@contextlib.contextmanager
def _chdir(path):
    before = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(before)


class ReviewCase(unittest.TestCase):
    """A branch ``feat`` off ``main``, and one session that runs checks on it."""

    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        env = {key: value for key, value in os.environ.items() if not key.startswith((
            "GIT_", "GITHUB_", "GITLAB_", "CI", "AGENT_TRACE", "AGENT_STRACE_ENDPOINT", "AGENT_STRACE_NO_REDACT",
        ))}
        env.update(
            HOME=str(self.tmp), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
        )
        for patcher in (
            patch.dict(os.environ, env, clear=True),
            patch.object(code_state, "TIME_LIMIT", 60.0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        self.git("init", "-q", "-b", "main")
        for name in ("price.py", "other.py", "old.py"):
            self.write(name, "1\n")
        self.write(".git/info/exclude", ".agent-traces/\n")
        self.commit()
        self.git("checkout", "-qb", "feat")
        self.traces = self.repo / ".agent-traces"
        self.count = 0
        self.started = time.time()
        TraceStore(self.traces).create_session(SessionMeta(session_id="s1", attribution={"git_branch": "feat"}))
        self.event(EventType.USER_PROMPT, {"prompt": "Set the price"})
        # A session that wrote no file of the pull request has only a weak link to it.
        self.event(EventType.TOOL_CALL, {
            "tool_name": "Edit", "arguments": {"file_path": str(self.repo / "price.py")}})

    def git(self, *args):
        done = subprocess.run(["git", *args], capture_output=True, check=True)
        return done.stdout.decode("utf-8").strip()

    def write(self, name, text):
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_bytes(text.encode("utf-8"))

    def commit(self, *paths):
        self.git("add", *(paths or ("-A",)))
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def event(self, event_type, data, parent=""):
        self.count += 1
        event = TraceEvent(event_type, timestamp=self.started + self.count / 1000, event_id=f"e{self.count}",
                           session_id="s1", parent_id=parent, data=data)
        TraceStore(self.traces, redact=False).append_event("s1", event)
        return event.event_id

    def check(self, command="pytest", *, during=None, before=None, after=None, exit_code=0):
        """Record one check with the states git reports, or with the given ones."""
        state = code_state.capture(self.repo, self.traces) if before is None else before
        call = self.event(EventType.TOOL_CALL, {
            "tool_name": "Bash", "arguments": {"command": command}, "code_state": state})
        if during:
            during()
        end = code_state.capture(self.repo, self.traces) if after is None else after
        self.event(EventType.TOOL_RESULT, {
            "tool_name": "Bash", "exit_code": exit_code, "result": "", "code_state": end}, call)
        return state

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["agent-strace", *args]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main()
            except SystemExit:
                pass
        return out.getvalue(), err.getvalue()

    def validation(self, *args, commits="main..HEAD"):
        out, err = self.run_cli("review", "--format", "json", *(("--commits", commits) if commits else ()), *args)
        self.assertTrue(out, err)
        return next(item for item in json.loads(out)["findings"] if item["name"] == "validation")

    def assertMatch(self, result, *args, status=None, **kwargs):
        finding = self.validation(*args, **kwargs)
        self.assertEqual(finding["facts"]["code_state"]["result"], result, finding["detail"])
        self.assertEqual(finding["status"], status or ("partial" if result == "changed" else "present"))
        return finding


class TestResults(ReviewCase):
    def test_the_tested_code_is_the_code_under_review(self):
        self.write("price.py", "4\n")
        self.check()
        head = self.commit()
        finding = self.assertMatch("exact")
        self.assertEqual(finding["confidence"], "high")
        self.assertEqual(finding["detail"], f"Last run: pytest passed, exit 0. The last run of pytest tested the code in {head[:7]}.")
        self.assertEqual(finding["facts"]["code_state"], {
            "result": "exact", "commit": head, "runs": [{"label": "pytest", "result": "exact"}]})

    def test_a_file_changed_after_the_check(self):
        self.write("price.py", "4\n")
        self.check()
        self.commit()
        self.write("price.py", "7\n")
        head = self.commit()
        finding = self.assertMatch("changed")
        self.assertEqual(finding["confidence"], "medium")
        self.assertIn(f"price.py in {head[:7]} is not the version the last run of pytest tested.", finding["detail"])
        self.assertEqual((finding["facts"]["code_state"]["changed"], finding["facts"]["code_state"]["changed_count"]),
                         (["price.py"], 1))
        self.assertIn("recorded code state compared with git", finding["source"])

    def test_deleted_added_and_mode_changes(self):
        changes = {
            "deleted": lambda: Path("old.py").unlink(),
            "added": lambda: self.write("new.py", "1\n"),
            "mode": lambda: self.git("update-index", "--chmod=+x", "other.py"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                self.git("reset", "-q", "--hard", "main")
                self.write("price.py", "4\n")
                self.check()
                self.commit()
                change()
                self.git("commit", "-qm", "x") if name == "mode" else self.commit()
                self.assertMatch("changed")

    def test_a_deletion_that_was_tested(self):
        Path("old.py").unlink()
        self.check()
        self.commit()
        self.assertMatch("exact")

    def test_only_other_files_differ(self):
        self.write("price.py", "4\n")
        self.write("private-notes.txt", "mine\n")
        self.check()
        self.commit("price.py")
        finding = self.assertMatch("surroundings_changed")
        self.assertIn("; 1 tested file is not in the commit.", finding["detail"])
        state = finding["facts"]["code_state"]
        self.assertEqual((state["not_in_commit"], state["other_files"]), (1, 0))
        # A local file the pull request does not hold is counted, never named.
        self.assertNotIn("private-notes", json.dumps(finding))

    def test_main_merged_in(self):
        self.write("price.py", "4\n")
        self.check()
        self.commit()
        self.git("checkout", "-q", "main")
        self.write("other.py", "2\n")
        self.commit()
        self.git("checkout", "-q", "feat")
        self.git("merge", "-q", "--no-edit", "main")
        finding = self.assertMatch("surroundings_changed")
        self.assertIn("; 1 other file differs.", finding["detail"])
        self.assertEqual(finding["facts"]["code_state"]["other_files"], 1)
        self.assertNotIn("not_in_commit", finding["facts"]["code_state"])

    def test_tested_files_that_are_not_in_the_commit(self):
        self.write("price.py", "4\n")
        self.write("lib/helper.py", "1\n")
        self.write(".env.local", "A=1\n")
        self.write("other.py", "2\n")  # the commit has another version of this one
        Path("old.py").unlink()  # and still has this one
        self.check()
        self.commit("price.py")
        finding = self.assertMatch("surroundings_changed")
        self.assertIn("; 2 tested files are not in the commit and 2 other files differ.", finding["detail"])
        state = finding["facts"]["code_state"]
        self.assertEqual((state["not_in_commit"], state["other_files"]), (2, 2))
        self.assertNotIn("helper", json.dumps(finding))
        with _chdir(self.repo / "lib"):
            out, err = self.run_cli("--trace-dir", str(self.traces), "review", "--commits", "main..HEAD")
        self.assertIn("2 tested files are not in the commit", " ".join(out.split()), err)

    def test_a_file_that_main_deletes_was_not_forgotten(self):
        self.write("price.py", "4\n")
        self.check()
        self.commit()
        self.git("checkout", "-q", "main")
        Path("old.py").unlink()
        self.commit()
        self.git("checkout", "-q", "feat")
        self.git("merge", "-q", "--no-edit", "main")
        self.assertNotIn("not_in_commit", self.assertMatch("surroundings_changed")["facts"]["code_state"])

    def test_a_replacement_object_does_not_hide_a_change(self):
        self.write("price.py", "4\n")
        self.check()
        tested = self.commit()
        self.write("price.py", "7\n")
        head = self.commit()
        for replaced, replacement in (
            (head, tested), (f"{head}^{{tree}}", f"{tested}^{{tree}}"), (f"{head}:price.py", f"{tested}:price.py"),
        ):
            with self.subTest(replaced=replaced):
                self.git("replace", self.git("rev-parse", replaced), self.git("rev-parse", replacement))
                self.assertEqual(self.assertMatch("changed")["facts"]["code_state"]["changed"], ["price.py"])
                self.git("replace", "-d", self.git("rev-parse", replaced))
        # A tag in place of the commit, which git follows to the tested commit.
        self.git("tag", "-a", "-m", "x", "tested", tested)
        self.git("replace", "-f", head, self.git("rev-parse", "tested"))
        self.git("update-ref", "refs/remotes/origin/HEAD", "main")
        for commits in ("main..HEAD", "main..feat", ""):
            with self.subTest(commits=commits):
                self.assertEqual(self.assertMatch("changed", commits=commits)["facts"]["code_state"]["commit"], head)
        _, err = self.run_cli("review", "--publish-note", "--commits", "main..HEAD")
        self.assertIn("published the review note", err)
        note = json.loads(self.git("notes", "--ref=agent-strace", "show", head))
        self.assertEqual((note["head"], note["code_state"]["result"]), (head, "changed"))
        self.git("replace", "-d", head)
        # The commit the tests started from.
        self.git("replace", "-f", "main", self.git("rev-parse", "tested"))
        self.assertMatch("changed")
        self.git("replace", "-d", "main")
        # History that says the pull request does not change the file.
        self.write("other.py", "2\n")
        self.commit()
        self.git("replace", "--graft", "main", head)
        self.assertIn("price.py", self.assertMatch("changed")["facts"]["code_state"]["changed"])

    def test_a_file_changed_while_the_check_ran(self):
        self.write("price.py", "4\n")
        self.check(during=lambda: self.write("price.py", "5\n"))
        self.commit()
        finding = self.assertMatch("unknown")
        self.assertIn("a pull request file changed while the check ran", finding["detail"])
        # The version under review was there neither before nor after.
        self.write("price.py", "7\n")
        self.commit()
        self.assertMatch("changed")

    def test_a_file_the_check_writes(self):
        self.write("price.py", "4\n")
        self.check(during=lambda: self.write("coverage.xml", "<x/>\n"))
        self.commit("price.py")
        self.assertMatch("exact")

    def test_a_local_file_that_is_removed_after_the_check(self):
        # The tests may have needed it, and the pull request does not have it.
        self.write("price.py", "4\n")
        self.write("conftest.py", "x\n")
        self.check("pytest && rm conftest.py", during=lambda: Path("conftest.py").unlink())
        self.commit()
        self.assertMatch("surroundings_changed")

    def test_a_pull_request_file_that_a_later_commit_puts_back(self):
        self.write("price.py", "4\n")
        self.write("other.py", "2\n")
        self.commit()
        self.check()
        self.assertMatch("exact")
        self.write("other.py", "1\n")
        self.commit()
        self.assertEqual(self.assertMatch("changed")["facts"]["code_state"]["changed"], ["other.py"])
        self.check()
        self.assertMatch("exact")

    def test_committed_traces_do_not_count(self):
        self.write("price.py", "4\n")
        self.check()
        self.git("add", "-f", ".agent-traces/s1")
        self.commit()
        self.assertIn(".agent-traces/s1/events.ndjson", self.git("ls-files"))
        self.assertMatch("exact")

    def test_only_the_last_run_of_each_check_counts(self):
        self.check()
        self.write("price.py", "4\n")
        self.check("ruff check")
        self.write("price.py", "5\n")
        self.check()
        self.commit()
        finding = self.assertMatch("changed")
        self.assertEqual([(run["label"], run["result"]) for run in finding["facts"]["code_state"]["runs"]],
                         [("pytest", "exact"), ("ruff", "changed")])
        self.assertIn("the last run of ruff tested", finding["detail"])

    def test_an_unknown_run_does_not_hide_a_changed_one(self):
        failed = {"version": 1, "unavailable": "timeout", "duration_ms": 1000}
        self.check()
        self.check("ruff check", before=failed, after=failed)
        self.write("price.py", "4\n")
        self.commit()
        finding = self.assertMatch("changed")
        self.assertEqual([(run["label"], run["result"]) for run in finding["facts"]["code_state"]["runs"]],
                         [("pytest", "changed"), ("ruff", "unknown")])

    def test_a_failed_check_stays_partial(self):
        self.write("price.py", "4\n")
        self.check(exit_code=1)
        self.commit()
        self.assertMatch("exact", status="partial")

    def test_sensitive_files_are_counted_not_named(self):
        self.write(".env.local", "A=1\n")
        self.check()
        self.commit()
        self.assertMatch("exact")  # the trees match
        self.write("price.py", "4\n")
        self.commit()
        self.assertMatch("changed")
        self.git("reset", "-q", "--hard", "main")
        self.check()
        self.write(".env.local", "A=2\n")
        self.commit()
        finding = self.assertMatch("changed")
        self.assertIn("1 sensitive file in", finding["detail"])
        self.assertNotIn(".env", json.dumps(finding["facts"]["code_state"]))

    def test_a_sensitive_file_that_was_changed_when_tested(self):
        self.write(".env.local", "A=1\n")
        self.write("scratch.txt", "x\n")
        self.check()
        self.commit(".env.local")
        self.assertIn("a sensitive file changed", self.assertMatch("unknown")["detail"])

    def test_a_sensitive_file_outside_the_pull_request(self):
        self.write(".env.local", "A=1\n")
        self.commit()
        self.git("branch", "-f", "main")
        self.write("price.py", "4\n")
        self.write(".env.local", "A=2\n")
        self.check()
        self.commit("price.py")
        self.assertMatch("surroundings_changed")
        self.git("checkout", "-q", "--", ".env.local")
        self.git("checkout", "-q", "main")
        self.write(".env.local", "A=3\n")
        self.commit()
        self.git("checkout", "-q", "feat")
        self.git("merge", "-q", "--no-edit", "main")
        self.assertMatch("unknown")

    def test_a_direnv_file_is_compared_as_a_dotenv_file_is(self):
        self.write(".envrc", "export A=1\n")
        self.write("scratch.txt", "x\n")
        self.check()
        self.commit(".envrc")
        self.assertIn("a sensitive file changed", self.assertMatch("unknown")["detail"])

    def test_a_direnv_file_recorded_with_its_blob_still_compares(self):
        # A session recorded before .envrc counted as sensitive holds its blob.
        self.write(".envrc", "export A=1\n")
        self.write("scratch.txt", "x\n")
        state = code_state.capture(self.repo, self.traces)
        self.assertIn({"path": ".envrc", "omitted": "sensitive"}, state["files"])
        blob = {"path": ".envrc", "mode": "100644", "blob": self.git("hash-object", ".envrc")}
        recorded = {**state, "files": [blob if item["path"] == ".envrc" else item for item in state["files"]]}
        self.check(before=recorded, after=recorded)
        self.commit(".envrc")
        self.assertMatch("surroundings_changed")
        self.write(".envrc", "export A=2\n")
        self.commit(".envrc")
        # It still compares, but the report counts it and does not name it.
        finding = self.assertMatch("changed")
        self.assertIn("1 sensitive file in", finding["detail"])
        self.assertNotIn(".envrc", json.dumps(finding["facts"]["code_state"]))

    def test_a_deleted_sensitive_file(self):
        self.write(".env.local", "A=1\n")
        self.commit()
        self.git("branch", "-f", "main")
        Path(".env.local").unlink()
        self.write("scratch.txt", "x\n")
        self.check()
        self.commit(".env.local")
        self.assertMatch("unknown")

    def test_the_report_lists_at_most_fifty_paths(self):
        self.check()
        for index in range(60):
            self.write(f"src/{index}.py", "1\n")
        self.commit()
        finding = self.assertMatch("changed")
        state = finding["facts"]["code_state"]
        self.assertEqual((len(state["changed"]), state["changed_count"]), (50, 60))
        self.assertIn("+55 more", finding["detail"])


class TestUnknown(ReviewCase):
    def assertUnknown(self, text, **kwargs):
        self.assertIn(text, self.assertMatch("unknown", **kwargs)["detail"])

    def test_nothing_is_added_without_a_recorded_state(self):
        call = self.event(EventType.TOOL_CALL, {"tool_name": "Bash", "arguments": {"command": "pytest"}})
        self.event(EventType.TOOL_RESULT, {"tool_name": "Bash", "exit_code": 0, "result": ""}, call)
        self.commit()
        with patch.object(code_match, "_run_git") as run:
            finding = self.validation()
        run.assert_not_called()
        self.assertNotIn("code_state", finding["facts"])
        self.assertEqual(finding["detail"], "Last run: pytest passed, exit 0.")

    def test_a_capture_that_failed(self):
        failed = {"version": 1, "unavailable": "timeout", "duration_ms": 1000}
        self.check(before=failed)
        self.commit()
        self.assertUnknown("the capture timed out")
        self.check(after=failed)
        self.assertUnknown("the capture timed out")

    def test_no_state_after_the_check(self):
        state = code_state.capture(self.repo, self.traces)
        call = self.event(EventType.TOOL_CALL, {
            "tool_name": "Bash", "arguments": {"command": "pytest"}, "code_state": state})
        self.event(EventType.TOOL_RESULT, {"tool_name": "Bash", "exit_code": 0, "result": ""}, call)
        self.assertUnknown("no code state was recorded after the check")

    def test_values_that_are_not_a_state(self):
        good = code_state.capture(self.repo, self.traces)
        self.write("price.py", "4\n")
        self.commit()
        for bad in (
            [], "x", {}, {"unavailable": ["x"]}, {"unavailable": "<b>"}, {**good, "tree": "--all"},
            {**good, "base": 5}, {**good, "files": {}}, {**good, "files": ["x"]}, {**good, "files": [{"path": 1}]},
        ):
            with self.subTest(bad=str(bad)[:60]):
                self.check(before=bad)
                self.assertUnknown("no code state was recorded")
        for entry in ({}, {"mode": 5, "blob": "x"}, {"mode": "100644", "blob": "--x"}):
            with self.subTest(entry=entry):
                self.check(before={**good, "tree": "a" * 40, "files": [{"path": "price.py", **entry}]},
                           after={**good, "tree": "a" * 40})
                self.assertMatch("unknown")

    def test_a_redacted_path_is_never_reported_as_a_change(self):
        self.write(f"{SECRET}.py", "1\n")
        self.write("scratch.txt", "x\n")
        state = code_state.capture(self.repo, self.traces)
        for item in state["files"]:
            item["path"] = item["path"].replace(SECRET, "[REDACTED:api-key]")
        self.check(before=state)
        self.commit(f"{SECRET}.py")
        self.assertMatch("unknown")

    def test_a_base_commit_that_is_missing(self):
        self.write("price.py", "4\n")
        state = code_state.capture(self.repo, self.traces)
        self.commit()
        # Without the commit, only the recorded files can be compared.
        self.check(before={**state, "base": "a" * 40, "tree": "b" * 40})
        self.assertUnknown("a commit it was based on is not in this clone")
        self.write("price.py", "7\n")
        self.commit()
        self.assertMatch("changed")

    def test_a_sensitive_file_when_the_base_commit_is_missing(self):
        self.write("price.py", "4\n")
        self.write(".env.local", "A=1\n")
        state = code_state.capture(self.repo, self.traces)
        self.commit()
        state = {**state, "base": "a" * 40, "tree": "b" * 40}
        self.assertIn({"path": ".env.local", "omitted": "sensitive"}, state["files"])
        self.check(before=state, after=state)
        self.assertUnknown("a commit it was based on is not in this clone")

    def test_a_check_in_another_repository(self):
        other = self.tmp / "other"
        other.mkdir()
        with _chdir(other):
            self.git("init", "-q")
            self.write("price.py", "one\n")
            self.commit()
            self.write("price.py", "two\n")
        self.write("price.py", "4\n")
        self.commit()
        state = code_state.capture(other, self.traces)
        self.assertEqual([item["path"] for item in state["files"]], ["price.py"])
        self.check(before=state, after=state)
        self.assertMatch("unknown")

    def test_no_commit_range(self):
        self.write("price.py", "4\n")
        self.check()
        self.commit()
        self.assertMatch("exact", commits="")
        self.write("price.py", "7\n")
        self.commit()
        self.assertUnknown("pass --commits", commits="")
        # The default branch stands in for the target branch.
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.assertMatch("changed", commits="")

    def test_uncommitted_work_is_not_a_change_to_the_pull_request(self):
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.write("other.py", "2\n")
        self.commit()
        self.write("price.py", "4\n")
        self.check()
        self.assertMatch("surroundings_changed", commits="")


class TestPullRequestJob(ReviewCase):
    def job(self, head):
        event = self.tmp / "event.json"
        event.write_text(json.dumps({"pull_request": {"head": {"sha": head}, "base": {"ref": "main"}}}))
        return patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(event), "GITHUB_HEAD_REF": "feat", "CI": "true"})

    def test_the_head_commit_is_compared_not_the_merge_commit(self):
        self.write("price.py", "\n\n\n1\n")
        self.git("checkout", "-q", "main")
        self.commit()
        self.git("checkout", "-qB", "feat")
        self.write("price.py", "\n\n\n4\n")
        self.check()
        head = self.commit()
        # main changes another line of the same file, so the merge commit
        # holds a version nobody tested.
        self.git("checkout", "-q", "main")
        self.write("price.py", "main\n\n\n1\n")
        self.commit()
        self.git("checkout", "-q", "--detach", "main")
        self.git("merge", "-q", "--no-edit", head)
        self.assertNotEqual(self.git("rev-parse", "HEAD:price.py"), self.git("rev-parse", f"{head}:price.py"))
        with self.job(head):
            finding = self.assertMatch("exact", commits="main..HEAD")
        self.assertEqual(finding["facts"]["code_state"]["commit"], head)

    def test_a_missing_commit_is_fetched_only_in_ci(self):
        self.write("other.py", "2\n")
        self.commit()
        self.write("price.py", "4\n")
        self.check()
        self.git("add", "-A")
        self.git("commit", "-q", "--amend", "-m", "squashed")
        self.write("old.py", "2\n")
        head = self.commit()
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        clone = self.tmp / "clone"
        self.git("clone", "-q", "--no-local", "-b", "feat", str(self.repo), str(clone))
        shutil.copytree(self.traces, clone / ".agent-traces")
        os.chdir(clone)
        self.assertMatch("unknown", commits="origin/main..HEAD")
        self.assertFalse(Path(".git/shallow").exists())
        with self.job(head):
            self.assertMatch("changed", commits="origin/main..HEAD")

    def test_a_dry_run_fetches_no_missing_commit(self):
        self.write("other.py", "2\n")
        self.commit()
        self.write("price.py", "4\n")
        self.check()
        self.git("add", "-A")
        self.git("commit", "-q", "--amend", "-m", "squashed")
        self.write("old.py", "2\n")
        head = self.commit()
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        clone = self.tmp / "clone"
        self.git("clone", "-q", "--no-local", "-b", "feat", str(self.repo), str(clone))
        shutil.copytree(self.traces, clone / ".agent-traces")
        os.chdir(clone)
        real = code_match._run_git
        with self.job(head), patch.object(code_match, "_run_git", side_effect=real) as run:
            out, err = self.run_cli("pr-comment", "--dry-run", "--review", "--commits", "origin/main..HEAD")
        self.assertEqual([call.args[0] for call in run.call_args_list if call.args[0][0] == "fetch"], [])
        self.assertFalse(Path(".git/shallow").exists())
        self.assertIn("pr-comment: commits not in this clone are not fetched in a dry run, "
                      "so a check based on one is compared as unknown\n", err)
        self.assertIn("agent-strace", out)

    def test_a_failed_fetch_is_not_repeated(self):
        state = {**code_state.capture(self.repo, self.traces), "tree": "b" * 40}
        for index, command in enumerate(("pytest", "ruff check", "mypy .", "npm test", "go test ./...", "cargo test")):
            missing = {**state, "base": f"{index // 2}" * 40}
            self.check(command, before=missing, after=missing)
        head = self.commit()
        real = code_match._run_git
        with self.job(head), patch.object(code_match, "_run_git", side_effect=real) as run:
            self.assertMatch("unknown")
        self.assertEqual(sum(call.args[0][0] == "fetch" for call in run.call_args_list), 3)

    def test_a_merge_queue(self):
        self.write("price.py", "\n\n\n1\n")
        self.git("checkout", "-q", "main")
        self.commit()
        self.git("checkout", "-qB", "feat")
        self.write("price.py", "\n\n\n4\n")
        self.check()
        head = self.commit()
        self.git("checkout", "-q", "main")
        self.write("price.py", "main\n\n\n1\n")
        base = self.commit()
        self.git("merge", "-q", "--no-ff", "--no-edit", head)
        event = self.tmp / "event.json"
        for squash in (False, True):
            if squash:
                self.git("reset", "-q", "--soft", base)
                self.commit()
            queued = self.git("rev-parse", "HEAD")
            event.write_text(json.dumps({"merge_group": {"base_sha": base, "head_sha": queued}}))
            for commits in ("", f"{base}..HEAD"):
                with self.subTest(squash=squash, commits=commits), \
                        patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(event), "GITHUB_EVENT_NAME": "merge_group"}):
                    finding = self.assertMatch("unknown" if squash else "exact", "s1", commits=commits)
                    self.assertEqual(finding["facts"]["code_state"]["commit"], queued if squash else head)


class TestReviewNote(ReviewCase):
    def publish(self, *args):
        _, err = self.run_cli("review", "--publish-note", "--commits", "main..HEAD", *args)
        self.assertIn("published the review note", err)
        return json.loads(self.git("notes", "--ref=agent-strace", "show"))

    def from_note(self, result, **kwargs):
        shutil.move(str(self.traces), str(self.tmp / "moved"))
        try:
            return self.assertMatch(result, "--from-note", **kwargs)
        finally:
            shutil.rmtree(self.traces, ignore_errors=True)
            shutil.move(str(self.tmp / "moved"), str(self.traces))

    def test_the_note_holds_the_answer_and_not_the_state(self):
        self.write("price.py", "4\n")
        self.write("private-notes.txt", "mine\n")
        state = self.check()
        self.commit("price.py")
        note = self.publish()
        self.assertEqual(note["code_state"], {"result": "surroundings_changed", "not_in_commit": 1})
        text = json.dumps(note)
        for value in (state["tree"], state["base"], *(item["blob"] for item in state["files"]), "private-notes"):
            self.assertNotIn(value, text)
        finding = self.from_note("surroundings_changed")
        self.assertEqual(finding["facts"]["code_state"]["not_in_commit"], 1)
        self.assertIn("1 tested file is not in the commit", finding["detail"])
        self.git("commit", "-q", "--allow-empty", "-m", "same files")
        self.assertEqual(self.from_note("surroundings_changed")["facts"]["code_state"]["not_in_commit"], 1)
        # The forgotten file is added, and the note does not say which version was tested.
        self.commit()
        self.assertNotIn("not_in_commit", self.from_note("changed")["facts"]["code_state"])

    def test_a_change_is_carried(self):
        self.check()
        self.write("price.py", "4\n")
        self.commit()
        self.assertEqual(self.publish()["code_state"],
                         {"result": "changed", "changed": ["price.py"], "changed_count": 1})
        finding = self.from_note("changed")
        self.assertEqual(finding["detail"].count("price.py"), 1)
        self.assertEqual(finding["facts"]["code_state"]["reported_by"], "author")

    def test_a_note_from_an_earlier_commit(self):
        self.write("price.py", "4\n")
        self.check()
        tested = self.commit()
        self.publish()
        self.write("price.py", "7\n")
        head = self.commit()
        finding = self.from_note("changed")
        self.assertIn(f"price.py in {head[:7]} changed after {tested[:7]}, the commit the note describes.", finding["detail"])
        self.git("reset", "-q", "--hard", tested)
        self.git("commit", "-q", "--allow-empty", "-m", "same files")
        self.from_note("exact")
        self.git("checkout", "-q", "main")
        self.write("other.py", "2\n")
        self.commit()
        self.git("checkout", "-q", "feat")
        self.git("merge", "-q", "--no-edit", "main")
        self.from_note("surroundings_changed")

    def test_an_unknown_answer_stays_unknown_for_a_newer_commit(self):
        failed = {"version": 1, "unavailable": "timeout", "duration_ms": 1000}
        self.write("price.py", "4\n")
        self.check(before=failed, after=failed)
        self.commit()
        self.assertEqual(self.publish()["code_state"], {"result": "unknown"})
        self.git("commit", "-q", "--allow-empty", "-m", "same files")
        self.from_note("unknown")
        self.write("price.py", "7\n")
        self.commit()
        self.from_note("unknown")

    def test_the_commit_of_the_note_is_missing(self):
        self.write("price.py", "4\n")
        self.check()
        self.commit()
        note = self.publish()
        note["head"] = note["commits"][0] = "a" * 40
        subprocess.run(["git", "notes", "--ref=agent-strace", "add", "-f", "-F", "-"],
                       input=json.dumps(note).encode(), check=True, capture_output=True)
        self.assertIn("is not in this clone", self.from_note("unknown")["detail"])

    def test_a_note_without_code_state_is_unchanged(self):
        call = self.event(EventType.TOOL_CALL, {"tool_name": "Bash", "arguments": {"command": "pytest"}})
        self.event(EventType.TOOL_RESULT, {"tool_name": "Bash", "exit_code": 0, "result": ""}, call)
        self.commit()
        self.assertNotIn("code_state", self.publish())
        shutil.rmtree(self.traces)
        finding = self.validation("--from-note")
        self.assertEqual((finding["status"], "code_state" in finding["facts"]), ("present", False))

    def test_a_note_is_checked_before_use(self):
        self.assertIsNone(_validate_code_state(None))
        self.assertEqual(_validate_code_state({"result": "exact", "later": 1}),
                         {"result": "exact", "changed": [], "changed_count": 0, "not_in_commit": 0})
        for bad in ([], {}, {"result": "ok"}, {"result": ["exact"]}, {"result": "changed", "changed": ["a\nb"]},
                    {"result": "changed", "changed": ["a"] * 51}, {"result": "changed", "changed": [1]},
                    {"result": "changed", "changed": ["a"], "changed_count": 0},
                    {"result": "changed", "changed_count": True},
                    {"result": "surroundings_changed", "not_in_commit": -1},
                    {"result": "surroundings_changed", "not_in_commit": "1"}):
            with self.subTest(bad=str(bad)[:60]), self.assertRaises(UnsupportedNote):
                _validate_code_state(bad)


class TestOtherReports(ReviewCase):
    def test_the_pr_comment_and_mcp_report_it(self):
        self.write("price.py", "4\n")
        self.check()
        self.write("price.py", "7\n")
        self.commit()
        out, err = self.run_cli("pr-comment", "--review", "--dry-run", "--commits", "main..HEAD")
        self.assertRegex(out, r"Validation \| partial .*price\.py in \w{7} is not the version", err)
        text = mcp_server._tool_review(TraceStore(self.traces), {"commits": "main..HEAD", "session_ids": ["s1"]})
        finding = next(item for item in json.loads(text)["findings"] if item["name"] == "validation")
        self.assertEqual(finding["facts"]["code_state"]["result"], "changed")


if __name__ == "__main__":
    unittest.main()
