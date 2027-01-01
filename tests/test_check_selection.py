"""Which earlier test failures a later pass of the same runner covers."""

from __future__ import annotations

import json
import unittest

from agent_trace.check_selection import SelectionReader
from agent_trace.models import EventType, TraceEvent

try:
    from test_reviewability import CWD, _Builder, _StoreCase
except ImportError:
    from tests.test_reviewability import CWD, _Builder, _StoreCase

NOTICE = "failure was not rerun by a later passing run."


class TestUncoveredFailures(_StoreCase):
    count = 0

    def review(self, *steps):
        """Steps are ``(command, exit code)``, with optional shell arguments."""
        type(self).count += 1
        b = _Builder(self.store, f"selection{self.count:04d}")
        b.prompt("fix it")
        for command, code, *extra in steps:
            b.tool("Bash", result=f"exit_code: {code}", command=command, **(extra[0] if extra else {}))
        return self.finding(self.report(b.save()), "validation")

    def check(self, status, *steps):
        finding = self.review(*steps)
        self.assertEqual(finding.status, status, finding.detail)
        hidden = status == "partial"
        self.assertEqual(NOTICE in finding.detail, hidden)
        self.assertEqual("unresolved_failures" in finding.facts, hidden)
        return finding

    def test_a_pass_of_the_same_or_broader_tests_covers_the_failure(self):
        cases = [
            ("python -m unittest test_billing", "python -m unittest test_billing"),
            ("python -m unittest test_billing", "python -m unittest discover"),
            ("python -m unittest test_billing", "python3 -m unittest discover -v"),
            ("python -m unittest tests.test_a.T.test_x", "python -m unittest tests/test_a.py"),
            ("pytest tests/test_a.py", "python -m pytest -q tests/"),
            ("pytest tests/test_a.py -vv --tb short", ".venv/bin/python -m pytest ./tests/test_a.py -q --tb=no"),
            ("pytest tests/test_a.py::T::test_x[1]", "pytest tests/test_a.py::T"),
            ("pytest tests/test_a.py::test_x[1]", "pytest tests/test_a.py::test_x"),
            ("pytest tests/test_a.py", "pytest ."),
            ("pytest -k fast tests/test_a.py", "pytest tests/test_a.py"),
            ("pytest -k fast tests/test_a.py", "pytest tests -k fast"),
            (f"cd {CWD} && pytest tests/test_a.py", f"pytest {CWD}/tests"),
        ]
        for failed, passed in cases:
            with self.subTest(failed=failed, passed=passed):
                self.check("present", (failed, 1), (passed, 0))

    def test_a_pass_that_leaves_out_failed_tests_keeps_the_failure_open(self):
        cases = [
            ("python -m unittest test_billing", "python -m unittest test_search"),
            ("python -m unittest", "python -m unittest test_search"),
            ("python -m unittest discover", "python -m unittest test_search"),
            ("python -m unittest test_bill", "python -m unittest test_billing"),
            ("pytest tests/test_a.py", "pytest tests/test_b.py"),
            ("pytest tests/test_a.py tests/test_b.py", "pytest tests/test_a.py"),
            ("pytest tests/test_a.py", "pytest tests/test_a.py::test_x"),
            ("pytest tests/a", "pytest tests/ab"),
            ("pytest", "pytest tests/test_a.py"),
            ("pytest tests/test_a.py -k fast", "pytest tests/test_b.py -k fast"),
            # A pass without the filter is compared by its targets.
            ("pytest tests/test_a.py -k fast", "pytest tests/test_b.py"),
        ]
        for failed, passed in cases:
            with self.subTest(failed=failed, passed=passed):
                self.check("partial", (failed, 1), (passed, 0))

    def test_runs_that_cannot_be_compared_keep_the_last_run_rule(self):
        cases = [
            ("pytest", "pytest --lf"),
            ("pytest tests/test_a.py", "pytest --ff tests/test_b.py"),
            ("pytest tests/test_a.py", "PYTEST_ADDOPTS=--lf pytest tests/test_b.py"),
            ("pytest tests/test_a.py", "export PYTEST_ADDOPTS=--lf && pytest tests/test_b.py"),
            ("pytest tests/test_a.py", "pytest tests/test_a.py -k fast"),
            ("pytest -m slow tests/test_a.py", "pytest -m fast tests/test_b.py"),
            ("pytest tests/test_a.py", "cd api && pytest tests/test_b.py"),
            ("pytest tests/test_a.py", "cd $DIR && pytest tests/test_b.py"),
            ("pytest tests/test_a.py", "pytest tests/*_b.py"),
            ("pytest tests/test_a.py", "pytest --deselect tests/test_a.py::test_x"),
            ("pytest tests/test_a.py", "pytest tests/test_b.py && pytest tests/test_c.py"),
            # pytest can be set to collect only ``tests`` by default.
            ("pytest", "pytest tests"),
            ("python -m unittest test_a", "python -m unittest discover -s tests"),
            # Other runners are not compared.
            ("go test ./a", "go test ./b"),
        ]
        for failed, passed in cases:
            with self.subTest(failed=failed, passed=passed):
                self.check("present", (failed, 1), (passed, 0))

    def test_redirects_pipes_and_chains_are_read(self):
        # The exit code is not the runner's here, so its summary line gives the outcome.
        def run(command, failed):
            count = "1 failed, 2 passed" if failed else "3 passed"
            return command, f"=== {count} in 0.10s ==="

        cases = [
            ("partial", "pytest tests/test_a.py 2>&1 | tail -3", "uv run pytest tests/test_b.py 2>&1 | tail -3"),
            ("present", "pytest tests/test_a.py 2>&1 | tail -3", "uv run pytest tests/ 2>&1 | tail -3"),
            ("partial", f"cd {CWD}/api && pytest test_a.py", f"cd {CWD}/api; pytest test_b.py"),
            ("present", f"cd {CWD}/api && pytest test_a.py", f"cd {CWD}/web; pytest test_b.py"),
            # A group or a substitution can change the directory or the tests.
            ("present", "pytest tests/test_a.py | tail -3", "(cd api && pytest tests/test_b.py)"),
            ("present", "pytest tests/test_a.py | tail -3", "pytest $(git diff --name-only)"),
        ]
        for number, (status, failed, passed) in enumerate(cases):
            with self.subTest(failed=failed, passed=passed):
                b = _Builder(self.store, f"summary{number:05d}")
                b.prompt("fix it")
                for command, result in (run(failed, True), run(passed, False)):
                    b.tool("Bash", result=result, command=command)
                finding = self.finding(self.report(b.save()), "validation")
                self.assertEqual(finding.facts["latest"][0]["outcome"], "passed", finding.detail)
                self.assertEqual(finding.status, status, finding.detail)

    def test_directory_changes_between_calls_are_followed(self):
        other = ("pytest test_b.py", 0)
        # The shell may still be in api, where test_b.py could be anything.
        self.check("present", ("pytest api/test_b.py", 1), ("cd api", 0), other)
        self.check("present", ("pytest api/test_b.py", 1), ("cd api; ls $(pwd)", 0), other)
        # A call that names its directory is certain again.
        self.check("partial", ("pytest test_a.py", 1), ("cd api", 0), (f"cd {CWD} && pytest test_b.py", 0))
        self.check("partial", ("pytest test_a.py", 1), (f"cd {CWD} && ls", 0), other)
        self.check("present", ("pytest test_a.py", 1), ("pytest test_b.py", 0, {"workdir": "/work/other"}))
        self.check("partial", ("pytest test_a.py", 1, {"workdir": "/work/other"}),
                   ("pytest test_b.py", 0, {"workdir": "/work/other"}))

    def test_a_runner_behind_a_wrapper_or_in_bash_c_is_compared(self):
        # The wrapper and the shell exit with the runner's status, so a pass
        # that left out failed tests keeps the failure open.
        for passed in (
            "timeout 600 pytest tests/test_a.py",
            "env CI=1 pytest tests/test_a.py",
            "bash -c 'pytest tests/test_a.py'",
            "timeout 60 bash -lc 'pytest tests/test_a.py -q'",
        ):
            with self.subTest(passed=passed):
                self.check("partial", ("pytest tests/test_a.py tests/test_b.py", 1), (passed, 0))
        self.check("present", ("pytest tests/test_a.py", 1), ("bash -c 'pytest tests/'", 0))
        # A script that takes arguments selects tests that are not known.
        self.check("present", ("pytest tests/test_a.py tests/test_b.py", 1),
                   ("bash -c 'pytest \"$1\"' _ tests/test_a.py", 0))
        # A cd in the script moves only the shell that runs it.
        self.check("partial", ("pytest test_a.py", 1), ("bash -c 'cd api'", 0), ("pytest test_b.py", 0))

    def test_later_passes_add_up(self):
        both = ("pytest a.py b.py", 1)
        self.check("present", both, ("pytest a.py", 0), ("pytest b.py", 0))
        self.check("partial", both, ("pytest a.py", 0), ("pytest c.py", 0))
        self.check("present", ("pytest a.py", 1), ("pytest a.py", 0), ("pytest b.py", 0))
        # A pass before the failure proves nothing about it.
        self.check("partial", ("pytest a.py", 0), ("pytest a.py", 1), ("pytest b.py", 0))

    def test_a_run_that_started_no_tests_is_not_a_hidden_failure(self):
        for code in (4, 5, 127):
            with self.subTest(code=code):
                self.check("present", ("pytest tests/typo.py", code), ("pytest tests/test_a.py", 0))
        b = _Builder(self.store, "norunner0001")
        b.prompt("fix it")
        b.tool("Bash", result="{'stdout': '', 'stderr': '/bin/python: No module named pytest', 'exit_code': 1}",
               command="python -m pytest tests/test_a.py")
        b.tool("Bash", result="exit_code: 0", command=".venv/bin/python -m pytest tests/test_b.py")
        self.assertEqual(self.finding(self.report(b.save()), "validation").status, "present")

    def test_last_run_failures_are_reported_as_before(self):
        finding = self.review(("pytest a.py", 0), ("pytest b.py", 1))
        self.assertEqual(finding.status, "partial")
        self.assertNotIn("unresolved_failures", finding.facts)
        self.assertEqual(finding.detail, "Last run: pytest failed, exit 1.")

    def test_a_redacted_command_is_not_compared(self):
        b = _Builder(self.store, "redacted0001")
        b.prompt("fix it")
        b.tool("Bash", result="exit_code: 1", command="pytest a.py").redacted = True
        b.tool("Bash", result="exit_code: 0", command="pytest b.py")
        self.assertEqual(self.finding(self.report(b.save()), "validation").status, "present")

    def test_failures_and_passes_in_different_sessions(self):
        for name, code in (("across000001", 1), ("across000002", 0)):
            b = _Builder(self.store, name, start=1000.0 + 1000 * (code == 0))
            b.prompt("fix it")
            b.tool("Bash", result=f"exit_code: {code}", command=f"pytest test_{code}.py")
            b.save()
        finding = self.finding(self.report("across000001", "across000002"), "validation")
        self.assertEqual(finding.status, "partial")
        self.assertEqual(finding.facts["unresolved_failures"],
                         [{"label": "pytest", "session_id": "across000001"}])

    def test_report_names_the_runner_and_never_the_tests(self):
        b = _Builder(self.store, "private00001")
        b.prompt("fix it")
        for path, code in (("zebra/test_quartz.py", 1), ("zebra/test_onyx.py", 1), ("zebra/test_opal.py", 0)):
            b.tool("Bash", result=f"exit_code: {code}", command=f"pytest {path} -k topaz")
        report = self.report(b.save())
        finding = self.finding(report, "validation")
        self.assertEqual(
            finding.detail,
            "Last run: pytest passed, exit 0. An earlier pytest failure was not rerun by a later passing run.",
        )
        self.assertEqual(finding.facts["unresolved_failures"],
                         [{"label": "pytest", "session_id": "private00001"}])
        self.assertEqual([run["outcome"] for run in finding.facts["latest"]], ["passed"])
        text = json.dumps(report.to_dict())
        for word in ("zebra", "quartz", "onyx", "opal", "topaz", "selection"):
            self.assertNotIn(word, text)


class TestRunnerDirectories(unittest.TestCase):
    """The directory push --verification compares a retry in."""

    def read(self, reader, command):
        call = TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1700000001, session_id="dirs-0001",
                          event_id="000000000001", data={"tool_name": "Bash", "command": command})
        reader.read(call, command, for_verification=True)
        return reader.ran_in

    def test_each_runner_records_the_directory_it_ran_in(self):
        for command, ran_in in (
            ("pytest a.py", {"pytest": "/work"}),
            ("cd app && pytest a.py", {"pytest": "/work/app"}),
            ("cd app; pytest a.py", {"pytest": None}),
            ("pytest a.py && cd app && pytest b.py", {"pytest": None}),
            ("go test ./... && cd app && pytest a.py", {"go test": "/work", "pytest": "/work/app"}),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.read(SelectionReader("dirs-0001", "/work"), command), ran_in)
        reader = SelectionReader("dirs-0001", "/work")
        self.read(reader, "pytest a.py")
        self.assertEqual(self.read(reader, "pytest $(cat list)"), {})
        # A sourced file can cd, and a shell can keep that for the next call.
        for setup in ("source env.sh", ". env.sh", "eval 'cd app'", "builtin source env.sh"):
            with self.subTest(setup=setup):
                reader = SelectionReader("dirs-0001", "/work")
                self.assertEqual(self.read(reader, setup + " && pytest a.py"), {"pytest": "/work"})
                self.assertEqual(self.read(reader, "pytest a.py"), {"pytest": None})
        # Also inside a form the parser does not split, and after time.
        for setup in ("if [ -f env.sh ]; then source env.sh; fi", "{ source env.sh; }", "if true; then . ./env.sh; fi",
                      "case $a in b) source env.sh;; esac", "time source env.sh", "! eval 'cd app'"):
            with self.subTest(setup=setup):
                reader = SelectionReader("dirs-0001", "/work")
                self.read(reader, setup)
                self.assertEqual(self.read(reader, "pytest a.py"), {"pytest": None})
        for other in ("if [ -f x ]; then echo ok; fi", "for f in a b; do wc -l $f; done", "echo source", "ls ."):
            with self.subTest(other=other):
                reader = SelectionReader("dirs-0001", "/work")
                self.read(reader, other)
                self.assertEqual(self.read(reader, "pytest a.py"), {"pytest": "/work"})
        # Review reads the same call as before.
        reader = SelectionReader("dirs-0001", "/work")
        call = TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1700000001, session_id="dirs-0001",
                          event_id="000000000001", data={"tool_name": "Bash", "command": "source env.sh"})
        reader.read(call, "source env.sh")
        self.assertEqual(set(reader.read(call, "pytest a.py")), {"pytest"})
        reader.read(call, "{ source env.sh; }")
        self.assertEqual(set(reader.read(call, "pytest a.py")), {"pytest"})


if __name__ == "__main__":
    unittest.main()
