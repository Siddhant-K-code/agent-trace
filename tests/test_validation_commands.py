"""Tests for the commands Validation reads as test runs and checks (validation_commands.py).

Validation reads a runner behind the same wrappers and command paths that
lint reads (masked_exit._command_words), and the script of ``bash -c``.
"""

from __future__ import annotations

import tempfile
import unittest

from agent_trace.check_selection import SelectionReader
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.reviewability import (
    LinkedSession,
    Threshold,
    build_report,
    classify_validation,
    render_markdown,
    runner_summaries,
)
from agent_trace.store import TraceStore
from agent_trace.validation_commands import run_script, run_shape, segment_label, strip_prefixes

PYTEST = [("pytest", "test")]


class TestWrappers(unittest.TestCase):
    def test_a_runner_behind_a_wrapper_counts(self):
        for command in (
            "timeout 600 pytest",
            "timeout -k 5 10m pytest -q",
            "timeout --signal KILL 1.5h pytest",
            "sudo pytest",
            "sudo -u ci -E pytest",
            "nohup pytest",
            "stdbuf -oL pytest",
            "stdbuf -o L pytest",
            "xvfb-run -a pytest",
            "nice -n 5 pytest",
            "exec pytest",
            "time pytest",
            "command pytest",
            "env pytest",
            "env -u HOME pytest",
            "uv run --with pytest-cov pytest",
            "pdm run pytest",
            "sudo timeout 60 nohup env CI=1 pytest",
        ):
            with self.subTest(command=command):
                self.assertEqual(classify_validation(command), PYTEST)

    def test_each_kind_of_runner_behind_a_wrapper_keeps_its_label(self):
        for command, expected in (
            ("xvfb-run -a npm test", [("npm test", "test")]),
            ("npx --yes jest", [("jest", "test")]),
            ("timeout 60 cargo test", [("cargo test", "test")]),
            ("sudo make check", [("make check", "check")]),
            ("nohup python3 -m unittest", [("unittest", "test")]),
            ("timeout 60 ruff check . && nice pytest", [("ruff", "check"), ("pytest", "test")]),
        ):
            with self.subTest(command=command):
                self.assertEqual(classify_validation(command), expected)

    def test_a_reserved_word_or_a_wrapper_with_nothing_to_run_does_not_count(self):
        # ``time`` is a wrapper, but ``!`` turns the exit status around.
        self.assertEqual(classify_validation("time pytest"), PYTEST)
        for command in (
            "! pytest",
            "time ! pytest",
            "timeout pytest",
            "command -v pytest",
            "env -S 'pytest -q'",
            # They run the command more than once, or until stopped.
            "xargs pytest",
            "watch pytest",
            # Their exit status is not the runner's: they list, edit or look
            # it up, print help, or do not wait for it.
            "sudo -l pytest",
            "sudo -nl pytest",
            "sudo -u ci -e pytest",
            "sudo --validate pytest",
            "sudo -b pytest",
            "timeout 60 sudo -l pytest",
            "env --help pytest",
            "nohup --version pytest",
            "command -pv pytest",
        ):
            with self.subTest(command=command):
                self.assertEqual(classify_validation(command), [])
        # A letter in the value of an option is not an option.
        self.assertEqual(classify_validation("sudo -ulev pytest"), PYTEST)
        self.assertEqual(classify_validation("command -p pytest"), PYTEST)


class TestCommandPaths(unittest.TestCase):
    def test_a_command_path_counts_by_its_last_part(self):
        for command, expected in (
            (".venv/bin/pytest", PYTEST),
            ("/usr/local/bin/pytest -q", PYTEST),
            ("./node_modules/.bin/jest", [("jest", "test")]),
            ("./node_modules/.bin/vitest run", [("vitest", "test")]),
            ("./.venv/bin/python -m pytest", PYTEST),
            ("./gradlew test", [("gradle test", "test")]),
            ("android/gradlew test", [("gradle test", "test")]),
            ("timeout 60 ./node_modules/.bin/jest", [("jest", "test")]),
        ):
            with self.subTest(command=command):
                self.assertEqual(classify_validation(command), expected)

    def test_a_script_of_the_project_is_not_a_test_run(self):
        self.assertEqual(classify_validation("./node_modules/.bin/jest"), [("jest", "test")])
        for command in (
            "./scripts/test.sh",
            "bash ./scripts/test.sh",
            "sh scripts/test.sh",
            "timeout 60 ./scripts/test.sh",
            "./test",
        ):
            with self.subTest(command=command):
                self.assertEqual(classify_validation(command), [])


class TestShellScripts(unittest.TestCase):
    def test_the_script_of_one_shell_command_is_read(self):
        for command, script in (
            ("bash -c 'pytest -q'", "pytest -q"),
            ("sh -ec 'cd sub && pytest'", "cd sub && pytest"),
            ("timeout 60 bash -lc 'pytest'", "pytest"),
            ("sudo -u ci /bin/zsh -c 'pytest'", "pytest"),
            ("bash -c \"bash -c 'pytest'\"", "pytest"),
        ):
            with self.subTest(command=command):
                self.assertEqual(run_script(command), script)
                self.assertEqual(run_shape(command).segments, run_shape(script).segments)
                self.assertEqual(classify_validation(command), PYTEST)
        result = TraceEvent(event_type=EventType.TOOL_RESULT, session_id="s",
                            data={"tool_name": "Bash", "result": "3 passed in 0.1s"})
        self.assertEqual(runner_summaries("bash -c 'pytest -q'", result), {"pytest": "passed"})

    def test_a_call_with_more_in_it_keeps_its_own_text(self):
        for command in (
            "bash -c 'pytest' && echo done",
            "bash -c 'pytest' | tail",
            "bash -c 'pytest' &",
            'bash -c "pytest $(cat tests.txt)"',
            "bash scripts/test.sh",
            "bash -x scripts/test.sh",
            "! bash -c 'pytest'",
        ):
            with self.subTest(command=command):
                self.assertEqual(run_script(command), command)

    def test_scripts_inside_scripts_are_read_three_deep(self):
        self.assertEqual(run_script("bash -c 'bash -c \"bash -c pytest\"'"), "pytest")
        self.assertEqual(run_script("bash -c 'bash -c \"bash -c \\\"sh -c pytest\\\"\"'"), "sh -c pytest")
        self.assertEqual(classify_validation("bash -c 'bash -c \"bash -c \\\"sh -c pytest\\\"\"'"), [])


class TestEnvironment(unittest.TestCase):
    def test_env_assignments_are_not_the_runner_s_words(self):
        self.assertEqual(strip_prefixes(["env", "FOO=1", "pytest", "-q"]), ["pytest", "-q"])
        self.assertEqual(strip_prefixes(["FOO=1", "env", "-u", "BAR", "BAZ=2", "pytest"]), ["pytest"])
        self.assertEqual(segment_label(("env", "FOO=1", "pytest", "tests/a.py")), ("pytest", "test"))
        # The words that come back are the end of the segment, so what ran
        # the runner can be compared: see verification._setup.
        words = ("sudo", "-u", "ci", "env", "FOO=1", "pytest", "-q")
        self.assertEqual(strip_prefixes(words), list(words[5:]))

    def test_env_pytest_selects_the_tests_it_names(self):
        def read(command):
            event = TraceEvent(
                event_type=EventType.TOOL_CALL, session_id="s",
                data={"tool_name": "Bash", "arguments": {"command": command}},
            )
            return SelectionReader("s", "/work").read(event, command)

        selected = read("env FOO=1 pytest tests/a.py")
        self.assertEqual(selected, read("FOO=1 pytest tests/a.py"))
        self.assertEqual(set(selected), {"pytest"})


class TestValidationFinding(unittest.TestCase):
    """A session whose tests ran behind a wrapper has a validation finding."""

    def review(self, *calls):
        """Review one session of *calls*, ``(command, exit code)`` pairs, in a new store."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = TraceStore(directory.name)
        store.create_session(SessionMeta(session_id="s", started_at=1.0))
        store.append_event("s", TraceEvent(
            event_type=EventType.USER_PROMPT, timestamp=1.0, session_id="s", data={"prompt": "Fix it"},
        ))
        for index, (command, code) in enumerate(calls):
            data = {"tool_name": "Bash", "tool_use_id": str(index)}
            call = TraceEvent(
                event_type=EventType.TOOL_CALL, timestamp=10.0 + index * 10, session_id="s",
                data={**data, "arguments": {"command": command}},
            )
            store.append_event("s", call)
            store.append_event("s", TraceEvent(
                event_type=EventType.TOOL_RESULT, timestamp=11.0 + index * 10, session_id="s",
                data={**data, "exit_code": code}, parent_id=call.event_id,
            ))
        report = build_report(store, [LinkedSession("s", "branch")], Threshold(), branch="feature")
        return report, next(finding for finding in report.findings if finding.name == "validation")

    def test_a_passing_run_behind_timeout_is_present(self):
        report, finding = self.review(("timeout 600 pytest", 0))
        self.assertEqual((finding.status, finding.confidence), ("present", "high"))
        self.assertEqual(finding.detail, "Last run: pytest passed, exit 0.")
        self.assertNotIn(finding, report.failing)
        self.assertIn("| ✅ | Validation | present | high | Last run: pytest passed, exit 0. |",
                      render_markdown(report))

    def test_a_failing_run_behind_sudo_is_partial(self):
        _, finding = self.review(("sudo -u ci env CI=1 pytest", 1))
        self.assertEqual(finding.status, "partial")
        self.assertEqual(finding.detail, "Last run: pytest failed, exit 1.")

    def test_a_bash_c_script_owns_the_exit_status(self):
        for command, code, detail in (
            ("bash -c 'pytest -q'", 0, "Last run: pytest passed, exit 0."),
            ("timeout 60 bash -lc 'cd sub && pytest'", 0, "Last run: pytest passed, exit 0."),
            # In a failed && chain the failing part is not known.
            ("bash -lc 'cd sub && pytest'", 1,
             "Last run: pytest outcome unknown (chained command failed; failing part not known)."),
            ("sh -c 'pytest; echo done'", 0,
             "Last run: pytest outcome unknown (compound shell command)."),
        ):
            with self.subTest(command=command, code=code):
                _, finding = self.review((command, code))
                self.assertEqual(finding.detail, detail)

    def test_a_project_script_is_still_missing(self):
        report, finding = self.review(("./scripts/test.sh", 0), ("./node_modules/.bin/jest", 0))
        self.assertEqual(finding.detail, "Last run: jest passed, exit 0.")
        report, finding = self.review(("./scripts/test.sh", 0))
        self.assertEqual(finding.status, "missing")
        self.assertIn(finding, report.failing)


if __name__ == "__main__":
    unittest.main()
