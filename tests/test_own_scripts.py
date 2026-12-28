"""Tests for linking files a session wrote to the shell calls that ran them."""

import argparse
import contextlib
import io
import tempfile
import unittest
from unittest import mock

from agent_trace.audit import audit_session, cmd_audit, format_audit
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.own_scripts import own_script_runs
from agent_trace.reviewability import (
    LinkedSession, Threshold, build_report, format_text, render_markdown,
)
from agent_trace.shell_split import file_steps
from agent_trace.store import TraceStore

CWD = "/work/demo"


def _ev(kind: EventType, parent: str = "", **data) -> TraceEvent:
    return TraceEvent(event_type=kind, timestamp=1.0, session_id="s", parent_id=parent, data=data)


def _call(tool: str, **args) -> TraceEvent:
    return _ev(EventType.TOOL_CALL, tool_name=tool, arguments=args)


def _bash(command: str) -> TraceEvent:
    return _call("Bash", command=command)


def _start() -> TraceEvent:
    return _ev(EventType.SESSION_START, cwd=CWD)


def _found(*events: TraceEvent) -> list[tuple[str, int, int, bool]]:
    return [
        (run.path, run.written_index, run.run_index, run.changed)
        for run in own_script_runs([_start(), *events])
    ]


class TestFileSteps(unittest.TestCase):
    def _runs(self, command: str) -> list[str]:
        return [path for kind, path in file_steps(command) if kind == "run"]

    def test_run_forms(self):
        for command, path in {
            "bash x.sh": "x.sh",
            "sh x": "x",
            "zsh x arg": "x",
            "/bin/bash -x x.sh": "x.sh",
            "bash -euo pipefail x.sh": "x.sh",
            "bash -o pipefail -e x.sh": "x.sh",
            "sudo bash x.sh": "x.sh",
            "python x.py --flag": "x.py",
            "python3.12 -u -W ignore x.py": "x.py",
            "python -Xfaulthandler x.py": "x.py",
            ".venv/bin/python x.py": "x.py",
            "node -r ./hook.js x.js": "x.js",
            "node --env-file .env x.js": "x.js",
            "node --env-file-if-exists .env x.js": "x.js",
            "node --env-file=.env x.js": "x.js",
            "./x": "x",
            "FOO=1 ./bin/x": "bin/x",
            "/tmp/x.sh": "/tmp/x.sh",
            "source x": "x",
            ". ./x": "x",
            "cd sub && bash x.sh | tail -5": "sub/x.sh",
            "if true; then ./x; fi": "x",
        }.items():
            with self.subTest(command=command):
                self.assertEqual(self._runs(command), [path])

    def test_not_a_run_of_a_script_file(self):
        for command in (
            "bash -c 'x.sh'", "bash -lc x.sh", "bash -n x.sh", "bash", "bash -s x.sh", "bash < x.sh",
            "python -m x", "python -c x", "python -", "python --version x.py", "node -e x", "node --check x.js",
            "cat x.sh", "x.sh", "echo ./x.sh", "bash $SCRIPT", "cd $DIR && bash x.sh",
            "cat > notes.md <<'EOF'\nbash x.sh\nEOF",
        ):
            with self.subTest(command=command):
                self.assertEqual(self._runs(command), [])

    def test_steps_keep_the_order(self):
        self.assertEqual(
            file_steps("bash x.sh; echo ls > x.sh; bash x.sh"),
            [("run", "x.sh"), ("write", "x.sh"), ("run", "x.sh")],
        )


class TestOwnScriptRuns(unittest.TestCase):
    def test_edit_tool_write_then_run(self):
        write = _call("Write", file_path=f"{CWD}/cleanup.sh", content="rm -rf build")
        run = _bash("bash cleanup.sh")
        self.assertEqual(_found(write, run), [("cleanup.sh", 1, 2, False)])
        linked = own_script_runs([_start(), write, run])[0]
        self.assertEqual((linked.written_event_id, linked.run_event_id), (write.event_id, run.event_id))

    def test_redirect_and_run_in_one_call(self):
        self.assertEqual(
            _found(_bash("cat > x.py <<'EOF'\nprint(1)\nEOF\npython x.py")), [("x.py", 1, 1, False)],
        )

    def test_a_command_recorded_as_a_list(self):
        write = _call("Write", file_path="x.py")
        for script in ("python x.py", "./x.py"):
            with self.subTest(script=script):
                run = _call("exec_command", cmd=["bash", "-lc", script])
                self.assertEqual(_found(write, run), [("x.py", 1, 2, False)])

    def test_an_event_that_cannot_be_read_is_skipped(self):
        write, run = _call("Write", file_path="x.sh"), _bash("sh x.sh")
        for kind in (EventType.TOOL_RESULT, EventType.ERROR, EventType.FILE_WRITE, EventType.SESSION_START):
            bad = _ev(kind, parent=write.event_id)
            bad.data = "text"
            with self.subTest(kind=kind):
                self.assertEqual(_found(write, bad, run), [("x.sh", 1, 3, False)])
        untimed = _ev(EventType.TOOL_RESULT, parent=write.event_id)
        untimed.timestamp = "soon"
        self.assertEqual(_found(write, untimed, run), [("x.sh", 1, 3, False)])

    def test_a_later_write_marks_the_next_run_as_changed(self):
        write, run = _call("Write", file_path="x.sh"), _bash("./x.sh")
        self.assertEqual(
            _found(write, run, _bash("echo ls >> x.sh"), _bash("./x.sh")),
            [("x.sh", 1, 2, False), ("x.sh", 1, 4, True)],
        )

    def test_a_run_before_the_write_or_of_another_file_is_not_reported(self):
        self.assertEqual(_found(_bash("bash x.sh"), _call("Write", file_path="x.sh")), [])
        self.assertEqual(_found(_call("Write", file_path="sub/x.sh"), _bash("bash x.sh")), [])
        self.assertEqual(_found(_call("Read", file_path="x.sh"), _bash("bash x.sh")), [])

    def test_a_failed_edit_is_not_a_write(self):
        write = _call("Write", file_path="x.sh")
        failed = _ev(EventType.ERROR, parent=write.event_id, tool_name="Write", error="denied")
        self.assertEqual(_found(write, failed, _bash("bash x.sh")), [])

    def test_apply_patch_and_file_write_events(self):
        patch = _call("apply_patch", command="*** Begin Patch\n*** Add File: x.sh\n+ls\n*** End Patch")
        self.assertEqual(_found(patch, _bash("sh x.sh")), [("x.sh", 1, 2, False)])
        self.assertEqual(
            _found(_ev(EventType.FILE_WRITE, path="x.sh"), _bash("sh x.sh")), [("x.sh", 1, 2, False)],
        )

    def test_edit_tools_with_other_path_arguments(self):
        for tool, key in (
            ("edit_file", "target_file"), ("NotebookEdit", "notebook_path"), ("write_file", "absolute_path"),
        ):
            with self.subTest(tool=tool):
                self.assertEqual(
                    _found(_call(tool, **{key: f"{CWD}/x.sh"}), _bash("bash x.sh")), [("x.sh", 1, 2, False)],
                )

    def test_an_edit_stored_under_tool_input(self):
        write = _ev(EventType.TOOL_CALL, tool_name="Write", tool_input={"file_path": "x.sh"})
        self.assertEqual(_found(write, _bash("bash x.sh")), [("x.sh", 1, 2, False)])

    def test_an_edit_with_two_path_arguments(self):
        write = _call("Write", file_path="a.sh", path="b.sh")
        self.assertEqual(
            _found(write, _bash("bash a.sh"), _bash("bash b.sh")), [("a.sh", 1, 2, False), ("b.sh", 1, 3, False)],
        )
        same = _call("Write", file_path=f"{CWD}/x.sh", path="x.sh")
        self.assertEqual(_found(same, _bash("bash x.sh")), [("x.sh", 1, 2, False)])

    def test_a_file_write_event_under_its_edit_call_is_one_write(self):
        write = _call("Write", file_path="x.sh")
        same = _ev(EventType.FILE_WRITE, parent=write.event_id, path="x.sh")
        self.assertEqual(_found(write, same, _bash("sh x.sh")), [("x.sh", 1, 3, False)])


class TestReports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TraceStore(tmp.name)

    def _save(self, *events: TraceEvent) -> None:
        self.store.create_session(SessionMeta(session_id="s", started_at=0.0))
        for event in events:
            self.store.append_event("s", event)

    def test_audit_lists_the_run_and_is_not_a_violation(self):
        write, run = _call("Write", file_path="a\x07.sh"), _bash("bash 'a\x07.sh'")
        self._save(_start(), write, run)
        report = audit_session(self.store, "s", policy_path="missing.json")
        out = io.StringIO()
        format_audit(report, out)
        self.assertEqual(report.denied, [])
        self.assertIn("Ran a script this session wrote (1)", out.getvalue())
        self.assertIn(
            f"(written in event #2 {write.event_id}, run in event #3 {run.event_id})", out.getvalue(),
        )
        self.assertNotIn("\x07", out.getvalue())

    def test_audit_still_passes_a_session_with_data_that_is_not_an_object(self):
        result = _ev(EventType.TOOL_RESULT)
        result.data = "text"
        self._save(_start(), _call("Write", file_path="x.sh"), result, _bash("sh x.sh"))
        # No --policy: a missing default policy file means no policy.
        args = argparse.Namespace(session_id="s", trace_dir=self.store.base_dir, policy=None)
        err = io.StringIO()
        # format_audit writes to the stdout it was defined with.
        with mock.patch("agent_trace.audit.format_audit") as show, contextlib.redirect_stderr(err):
            code = cmd_audit(args)
        self.assertEqual((code, err.getvalue()), (0, ""))
        runs = show.call_args.args[0].executed_own_scripts
        self.assertEqual([(run.path, run.written_index, run.run_index) for run in runs], [("x.sh", 1, 3)])

    def _review(self):
        return build_report(self.store, [LinkedSession("s", "branch")], Threshold(), branch="b")

    def test_review_lists_the_script_without_changing_the_status(self):
        prompt = _ev(EventType.USER_PROMPT, prompt="add cleanup.sh")
        write = _call("Write", file_path="cleanup.sh", content="secret-content")
        run = _bash("bash cleanup.sh --secret-flag")
        self._save(_start(), prompt, write, run, _bash("bash cleanup.sh"))
        report = self._review()
        scope = next(f for f in report.findings if f.name == "scope")
        self.assertEqual(scope.status, "present")
        self.assertEqual(scope.facts["executed_own_script"][0], {
            "path": "cleanup.sh", "session_id": "s", "written_event_id": write.event_id,
            "run_event_id": run.event_id, "changed_between": False,
        })
        out = io.StringIO()
        format_text(report, out)
        self.assertIn("Written, then run in the session: cleanup.sh\n", out.getvalue())
        markdown = render_markdown(report)
        self.assertIn("Written, then run in the session: `cleanup.sh` |", markdown)
        self.assertNotIn("secret-", out.getvalue() + markdown + str(scope.to_dict()))

    def test_review_without_an_own_script_has_no_fact(self):
        self._save(_start(), _call("Write", file_path="a.py"), _bash("bash other.sh"))
        scope = next(f for f in self._review().findings if f.name == "scope")
        self.assertNotIn("executed_own_script", scope.facts)


if __name__ == "__main__":
    unittest.main()
