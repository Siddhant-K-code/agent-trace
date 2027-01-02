"""Boundaries for opt-in verification on metadata uploads."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from agent_trace import hooks, push
from agent_trace.models import EventType, TraceEvent
from agent_trace.verification import verification_for

try:
    from test_push import PushCase, forward, no_network
except ImportError:
    from tests.test_push import PushCase, forward, no_network


def pair(index=0, command="pytest private.py", result="private output", *, call_extra=None,
         failure=False, **extra):
    call_id = f"{index * 2 + 1:012}"
    reply = {"error": result} if failure else {"result": result}
    return [
        TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1700000001 + index * 2,
                   session_id="example-0001", event_id=call_id,
                   data={"tool_name": "Bash", "command": command, **(call_extra or {})}),
        TraceEvent(event_type=EventType.ERROR if failure else EventType.TOOL_RESULT,
                   timestamp=1700000002 + index * 2,
                   session_id="example-0001", event_id=f"{index * 2 + 2:012}", parent_id=call_id,
                   data={"tool_name": "Bash", **reply, **extra}),
    ]


def reports(events):
    return verification_for(events, range(1, len(events) + 1))


class VerificationTests(unittest.TestCase):
    def test_status_sources(self):
        examples = [
            (pair(exit_code=1), "failed", "exit_code"),
            (pair(command="ruff check .", exit_code=0), "passed", "exit_code"),
            (pair(result="1 passed in 0.01s"), "passed", "runner_summary"),
            (pair(command="pytest | tail", result="1 failed in 0.01s", exit_code=0), "failed", "runner_summary"),
            (pair(result="1 failed in 0.01s", exit_code=0), "unknown", "conflict"),
            (pair(exit_code=0, success=False), "unknown", "conflict"),
            (pair(result="2 skipped in 0.01s", exit_code=0), "unknown", "none"),
            (pair(result="no tests ran in 0.01s", exit_code=5), "unknown", "none"),
            (pair(command="pytest || true", exit_code=0), "unknown", "none"),
            (pair(command="cd src && pytest", exit_code=1), "unknown", "none"),
            (pair(success=True), "unknown", "none"),
            (pair(), "unknown", "none"),
        ]
        for events, outcome, source in examples:
            with self.subTest(outcome=outcome, source=source, data=events[1].data):
                fact = reports(events)[1]
                self.assertEqual((fact["outcome"], fact["source"]), (outcome, source))

    def test_cannot_recover_missing_output_or_assign_a_background_exit(self):
        for events, state in [
            (pair(result="", exit_code=0), "absent"),
            # Only an error event keeps its reply in error.
            (pair(result="", error="Exit code 0", exit_code=0), "absent"),
            (pair(result="[OMITTED]", exit_code=0), "omitted"),
            (pair(result="private... (truncated)", exit_code=0), "truncated"),
            (pair(truncated=True, exit_code=0), "truncated"),
            (pair(capture="metadata-only", exit_code=0), "omitted"),
            (pair(background_shell=True, exit_code=0), "recorded"),
        ]:
            fact = reports(events)[1]
            self.assertEqual((fact["reply"], fact["outcome"], fact["source"]), (state, "unknown", "none"))
        events = pair(exit_code=0)
        events[1].redacted = True
        self.assertEqual(reports(events)[1]["outcome"], "unknown")

    def test_no_weak_ambiguous_or_unrelated_links(self):
        call, result = pair(exit_code=0)
        self.assertFalse(reports([call, result, result]))
        self.assertFalse(reports([call, call, result]))
        self.assertFalse(reports([result, call]))
        call.data["tool_use_id"] = result.data["tool_use_id"] = "shared"
        result.parent_id = ""
        self.assertFalse(reports([call, result]))
        for invalid in (" ", "[OMITTED]", "a" * 129):
            result.parent_id = call.event_id = invalid
            self.assertFalse(reports([call, result]))
        for command in ("echo pytest", "pytest && go test ./...", "pytest || pytest", "ls"):
            self.assertFalse(reports(pair(command=command, exit_code=0)))
        for data in ({"input_truncated": True}, {"tool_name": "Edit"}, {"capture": "metadata-only"}):
            events = pair(exit_code=0)
            events[0].data.update(data)
            self.assertFalse(reports(events))

    def test_only_a_unique_test_summary_can_disambiguate_a_linter_and_test(self):
        events = pair(command="pytest | tail; ruff check .", result="1 failed in 0.01s", exit_code=0)
        fact = reports(events)[1]
        self.assertEqual((fact["kind"], fact["source"], fact["outcome"]), ("test", "runner_summary", "failed"))
        self.assertFalse(reports(pair(command="pytest && ruff check .", exit_code=0)))
        self.assertFalse(reports(pair(command="pytest; pytest", result="1 passed in 0.01s")))
        self.assertFalse(reports(pair(command="echo ';' pytest", result="1 passed in 0.01s")))
        self.assertFalse(reports(pair(command=["pytest", "a b"], exit_code=0)))

    def test_inspection_and_discovery_do_not_report_success(self):
        for command in (
            "pytest --help", "pytest --version", "pytest --co", "pytest --collect-only",
            "pytest --fixtures", "go test -list=.", "go test -c", "python -m unittest --help",
            "pytest --collectonly", "pytest --markers", "tsc -v", "tox list", "nox -l",
            "nox --list-sessions", "swift test list", "golangci-lint version", "jest --clearCache",
            "mvn test -DskipTests", "mvn verify -Dmaven.test.skip=true", "tsc --listFilesOnly",
            "cargo test --no-run", "vitest list", "ruff check --help", "ruff version", "make -n test",
            "ruff check --exit-zero .", "flake8 --exit-zero", "pylint --exit-zero a", "gradle test -m",
            "eslint --print-config a.js", "eslint --init", "eslint --env-info", "jest --init", "tox -a",
            "tox --listenvs-all", "mvn test -Dmaven.test.skip.exec=true", "mvn test -v", "pytest -V",
        ):
            with self.subTest(command=command):
                self.assertFalse(reports(pair(command=command, exit_code=0)))
        self.assertEqual(reports(pair(command="pytest -n 4", exit_code=0))[1]["outcome"], "passed")

    def test_similarly_named_flags_and_positive_controls_still_run_checks(self):
        for command in ("pytest -v", "pytest -l", "tsc --noEmit", "mvn test -DskipTests=false",
                        "golangci-lint run", "tox run", "nox -s tests", "pytest -m slow", "gradle test",
                        "eslint .", "ruff check .", "go test -C sub ./...", "mvn test -B -V"):
            with self.subTest(command=command):
                self.assertEqual(reports(pair(command=command, exit_code=0))[1]["outcome"], "passed")

    def test_successful_exit_with_no_tests_is_unknown(self):
        go_skip = '{"Action":"skip","Package":"pkg"}'
        go_empty = '{"Action":"output","Package":"pkg","Output":"ok pkg [no tests to run]\\n"}'
        go_empty += '\n{"Action":"pass","Package":"pkg"}'
        go_pass = '{"Action":"pass","Package":"pkg2","Test":"TestOne"}'
        go_skipped = '{"Action":"skip","Package":"pkg","Test":"TestOne"}\n{"Action":"pass","Package":"pkg"}'
        empty = "test result: ok. 0 passed; 0 failed; 0 ignored"
        for command, output, status in (
            ("jest --passWithNoTests", "No tests found, exiting with code 0", "unknown"),
            ("jest -o", "No tests found related to files changed since last commit.", "unknown"),
            ("go test -json ./...", go_skipped, "unknown"),
            ("go test -json ./...", go_skipped + "\n" + go_pass, "passed"),
            ("vitest run --passWithNoTests", "No test files found, exiting with code 0", "unknown"),
            ("npm test", "No tests found, exiting with code 0", "unknown"),
            ("pnpm test", "No test files found, exiting with code 0", "unknown"),
            ("yarn test", "Tests: 2 passed, 2 total", "passed"),
            ("go test -json ./...", go_empty, "unknown"),
            ("go test -json ./...", go_empty + "\n" + go_pass, "passed"),
            ("cargo test", empty, "unknown"),
            ("cargo test", empty + "\ntest result: ok. 1 passed; 0 failed", "passed"),
            ("go test -json ./...", go_skip, "unknown"),
            ("go test -json ./...", go_skip + "\n" + go_pass, "passed"),
            ("mocha", "\n  0 passing (1ms)\n", "unknown"),
            ("mocha", "\n  10 passing (1ms)\n", "passed"),
            ("rspec", "0 examples, 0 failures", "unknown"),
            ("rspec", "2 examples, 0 failures, 2 pending", "unknown"),
            ("rspec", "3 examples, 0 failures, 1 pending", "passed"),
            ("deno test", "ok | 0 passed | 0 failed | 3 filtered out (2ms)", "unknown"),
            ("deno test", "ok | 10 passed | 0 failed (2ms)", "passed"),
            ("bun test", " 0 pass\n 3 skip\n 0 fail\nRan 3 tests across 1 file.", "unknown"),
            ("bun test", " 10 pass\n 0 fail\nRan 10 tests across 1 file.", "passed"),
        ):
            with self.subTest(command=command, output=output):
                self.assertEqual(reports(pair(command=command, result=output, exit_code=0))[1]["outcome"], status)

    def test_go_package_without_tests_does_not_establish_a_pass(self):
        empty = "?  one  [no test files]\nok\ttwo\t0.01s [no tests to run]"
        for output, status in ((empty, "unknown"), (empty + "\nok\tthree\t0.02s", "passed")):
            fact = reports(pair(command="go test ./...", result=output, exit_code=0))[1]
            self.assertEqual(fact["outcome"], status)

    def test_selection_is_independent_of_the_runner_arguments(self):
        events = pair() + pair(1, "pytest -q private.py") + pair(2, "pytest -q private.py")
        events[4].data["cwd"] = "/other"
        changed_flags, changed_cwd = (reports(events)[i] for i in (3, 5))
        self.assertEqual((changed_flags["invocation"], changed_flags["selection"]), ("different", "same"))
        # The same arguments in another directory are not the same run.
        self.assertEqual((changed_cwd["invocation"], changed_cwd["selection"]), ("unknown", "different"))
        events = pair(command="go test ./...") + pair(1, "go test ./...")
        self.assertEqual(reports(events)[3]["selection"], "unknown")

    def test_redirections_are_not_runner_arguments(self):
        examples = [
            ("pytest one.py 2>&1 | tail", "pytest one.py >out.log", "same", "same"),
            ("pytest one.py 2 | tail", "pytest one.py 2>&1 | tail", "different", "different"),
            ("pytest one.py | head", "pytest -q one.py | tail", "different", "same"),
            # A variable can decide which tests run.
            ("A=1 pytest one.py | tail", "A=2 pytest one.py | tail", "different", "unknown"),
        ]
        for first, second, invocation, selection in examples:
            with self.subTest(first=first, second=second):
                fact = reports(pair(command=first) + pair(1, second, exit_code=0))[3]
                self.assertEqual((fact["invocation"], fact["selection"]), (invocation, selection))
                self.assertEqual((fact["outcome"], fact["source"]), ("unknown", "none"))

    def test_a_multiline_invocation_does_not_inherit_the_scripts_exit_code(self):
        first = "cd /work && python -m unittest tests.test_cart 2>&1 | tail"
        second = first.replace("tail", "head") + "\necho done"
        events = pair(command=first, result="Ran 1 test in 0.01s\nFAILED (failures=1)")
        fact = reports(events + pair(1, second, exit_code=0))[3]
        self.assertEqual((fact["prior_seq"], fact["invocation"], fact["selection"]), (1, "same", "same"))
        self.assertEqual((fact["outcome"], fact["source"]), ("unknown", "none"))
        fact = reports(events + pair(1, second, result="Ran 1 test in 0.01s\nOK", exit_code=0))[3]
        self.assertEqual((fact["outcome"], fact["source"]), ("passed", "runner_summary"))

    def test_compound_or_expanded_commands_are_not_comparable(self):
        for command in (
            "pytest $SUITE", "pytest tests/*.py", "pytest $(find tests)", "pytest one.py\necho $(pwd)",
            "pytest one.py || python3.12 -m pytest two.py",
            "python3.12 -m unittest a && python -m unittest b",
        ):
            with self.subTest(command=command):
                fact = reports(pair(command=command) + pair(1, command))[3]
                self.assertEqual((fact["invocation"], fact["selection"]), ("unknown", "unknown"))

    def test_hidden_launch_or_redirected_arguments_do_not_match_a_single_run(self):
        for first, second in (
            ("pytest a.py >|out b.py", "pytest a.py"),
            ("pytest a.py", "pytest a.py || python -I -m pytest b.py"),
            ("python -m unittest a", "python -m unittest a && ./python -munittest b"),
        ):
            with self.subTest(second=second):
                fact = reports(pair(command=first) + pair(1, second))[3]
                self.assertEqual((fact["invocation"], fact["selection"]), ("unknown", "unknown"))
        # A runner behind env is a second run of the same runner, so the
        # call has no outcome of its own to compare.
        for first, second in (
            ("pytest a.py", "pytest a.py && env pytest other.py"),
            ("python -m unittest a", "env python -m unittest b && python -m unittest a"),
        ):
            with self.subTest(second=second):
                self.assertNotIn(3, reports(pair(command=first) + pair(1, second)))

    def test_a_runner_behind_a_wrapper_or_in_bash_c_gets_a_fact(self):
        for command, compared in (
            ("timeout 600 pytest a.py", ("same", "same")),
            ("nohup pytest a.py", ("same", "same")),
            ("./node_modules/.bin/jest", ("same", "unknown")),
            # The script is one quoted word, so its arguments are not read.
            ("bash -c 'pytest a.py'", ("unknown", "unknown")),
        ):
            with self.subTest(command=command):
                facts = reports(pair(command=command, exit_code=1) + pair(1, command, exit_code=0))
                self.assertEqual((facts[1]["outcome"], facts[1]["source"], facts[1]["prior_seq"]),
                                 ("failed", "exit_code", 0))
                self.assertEqual((facts[3]["outcome"], facts[3]["prior_seq"]), ("passed", 1))
                self.assertEqual((facts[3]["invocation"], facts[3]["selection"]), compared)

    def test_repeated_pytest_filters_cannot_be_compared_as_an_unordered_set(self):
        for flag in ("-k", "-m"):
            first, second = f"pytest {flag} a {flag} b", f"pytest {flag} b {flag} a"
            fact = reports(pair(command=first) + pair(1, second))[3]
            self.assertEqual((fact["invocation"], fact["selection"]), ("different", "unknown"))

    def test_prefixed_directory_changes_do_not_reuse_the_previous_directory(self):
        run = "python -m unittest discover -s tests -p test_cart.py"
        for change in ("command cd", "builtin cd", "CDPATH= cd"):
            with self.subTest(change=change):
                events = pair(command="cd /work && " + run)
                events += pair(1, f"cd /work && {change} /other && {run}")
                fact = reports(events)[3]
                self.assertEqual((fact["invocation"], fact["selection"]), ("unknown", "unknown"))

    def test_literal_unittest_discovery_comparison(self):
        first = "cd /work && python -m unittest discover -s tests -p test_cart.py"
        for second, invocation, selection in (
            (first + " 2>&1 | tail\necho end", "same", "same"),
            (first + " -v", "different", "same"),
            (first.replace("-s tests -p test_cart.py", "-p test_cart.py -s tests"), "different", "same"),
            (first.replace("/work", "/elsewhere"), "unknown", "different"),
            (first.replace("-s tests", "-s other"), "different", "different"),
            (first.replace("test_cart.py", "test_order.py"), "different", "different"),
            (first + " -t root", "different", "different"),
        ):
            with self.subTest(second=second):
                fact = reports(pair(command=first) + pair(1, second))[3]
                self.assertEqual((fact["invocation"], fact["selection"]), (invocation, selection))
                self.assertEqual(set(fact), {
                    "kind", "outcome", "reply", "source", "prior_seq", "invocation", "selection",
                })
                self.assertNotIn("test_cart", json.dumps(fact))

    def test_discovery_requires_known_directory_and_literal_unambiguous_options(self):
        run = "python -m unittest discover -s tests -p test_cart.py"
        for command in (
            "true || cd /work && " + run, "echo | cd /work && " + run,
            run, "cd /work; " + run, "cd /work && prepare; " + run, "cd $ROOT && " + run,
            "cd /work && " + run.replace("tests", "$DIR"),
            "cd /work && " + run.replace("test_cart.py", "test*.py"),
            "cd /work && " + run.replace("-p test_cart.py", ""),
            "cd /work && " + run + " -p other.py",
            "cd /work && " + run + " -k extra",
            "cd /work && " + run + " -t",
        ):
            with self.subTest(command=command):
                self.assertEqual(reports(pair(command=command) + pair(1, command))[3]["selection"], "unknown")
        events = pair(command=run) + pair(1, run)
        for call in events[::2]:
            call.data["cwd"] = "/work"
        self.assertEqual(reports(events)[3]["selection"], "same")

    def test_a_failure_recorded_as_an_error_event(self):
        for events, expected in [
            (pair(result="Exit code 1\n1 failed in 0.01s", failure=True), ("recorded", "failed", "exit_code")),
            (pair(result="tool call failed", failure=True), ("absent", "unknown", "none")),
            (pair(result="[OMITTED]", failure=True), ("omitted", "unknown", "none")),
            (pair(result="", failure=True, content_omitted=True), ("omitted", "unknown", "none")),
            (pair(result="Exit code 1", failure=True, capture="metadata-only"), ("omitted", "unknown", "none")),
            (pair(result="Exit code 1\nFF... (truncated)", failure=True), ("truncated", "failed", "exit_code")),
            (pair(result="Exit code 1", failure=True, truncated=True), ("truncated", "failed", "exit_code")),
            (pair(result="Exit code 1", failure=True, output_truncated=True), ("truncated", "failed", "exit_code")),
            (pair(result="FF... (truncated)", failure=True), ("truncated", "unknown", "none")),
            (pair(result="FF... (truncated)", exit_code=1), ("truncated", "failed", "exit_code")),
            (pair(result="1 failed in 0.01s", stderr="warning... (truncated)", is_error=True),
             ("truncated", "unknown", "none")),
            # Only the command itself says so here, and its summary is cut.
            (pair(result="Exit code 1\nFF... (truncated)"), ("truncated", "unknown", "none")),
            (pair(result="Exit code 5\n... (truncated)", failure=True), ("truncated", "unknown", "none")),
            (pair(command="cd src && pytest", result="Exit code 1\nFF... (truncated)", failure=True),
             ("truncated", "unknown", "none")),
            (pair(result="Exit code 1", failure=True, content_preview="[OMITTED]"), ("omitted", "unknown", "none")),
            (pair(result="Exit code 5\nno tests ran", failure=True), ("recorded", "unknown", "none")),
            (pair(command="cd src && pytest", result="Exit code 1", failure=True), ("recorded", "unknown", "none")),
        ]:
            with self.subTest(data=events[1].data):
                fact = reports(events)[1]
                self.assertEqual((fact["reply"], fact["outcome"], fact["source"]), expected)
        events = pair(result="Exit code 1", failure=True) + pair(1, exit_code=0)
        fact = reports(events)[3]
        self.assertEqual((fact["prior_seq"], fact["invocation"], fact["selection"]), (1, "same", "same"))

    def test_counts_label_a_cut_result(self):
        def saved(*counts, **flags):
            return {"found": len(counts), "summaries": [{"runner": "pytest", "counts": c, **flags} for c in counts]}

        passed, failed = saved({"passed": 212}), saved({"passed": 211, "failed": 1})
        for command, counts, extra, expected in [
            ("pytest", passed, {}, ("passed", "runner_summary")),
            ("pytest", passed, {"exit_code": 0}, ("passed", "runner_summary")),
            ("pytest", failed, {}, ("failed", "runner_summary")),
            ("pytest", failed, {"exit_code": 0}, ("unknown", "conflict")),
            ("pytest", passed, {"exit_code": 1}, ("unknown", "conflict")),
            ("pytest", failed, {"exit_code": 1}, ("failed", "exit_code")),
            ("pytest", passed, {"is_error": True}, ("unknown", "conflict")),
            ("pytest", failed, {"is_error": True}, ("failed", "runner_summary")),
            # The status is not the status of the test.
            ("pytest | tail", failed, {"exit_code": 0}, ("failed", "runner_summary")),
            ("cd src && pytest", passed, {"exit_code": 1}, ("passed", "runner_summary")),
            ("cd src && pytest", failed, {"exit_code": 0}, ("unknown", "conflict")),
            ("pytest; ruff check .", passed, {"exit_code": 1}, ("passed", "runner_summary")),
            # No tests, a stop, a missed coverage limit, two runs and a changed field read as without counts.
            *((("pytest", counts, extra, expected)) for counts in (
                saved({"skipped": 2}), saved({}), saved({"passed": 2}, stopped_early=True),
                saved({"passed": 2}, coverage_missed=True), saved({"passed": 2}, no_tests=True),
                saved({"passed": 2}, {"passed": 2}),
                {**passed, "found": 9}, {"found": 0, "summaries": []}, None, "passed",
            ) for extra, expected in (({"exit_code": 0}, ("unknown", "none")), ({"exit_code": 1}, ("failed", "exit_code")))),
            ("pytest", passed, {"exit_code": 0, "success": False}, ("unknown", "none")),
            ("pytest", passed, {"background_shell": True}, ("unknown", "none")),
            ("go test ./...", passed, {"exit_code": 0}, ("unknown", "none")),
            ("npm test", passed, {"exit_code": 0}, ("unknown", "none")),
        ]:
            for redacted in (False, True):
                with self.subTest(command=command, counts=counts, extra=extra, redacted=redacted):
                    events = pair(command=command, result="private... (truncated)", output_counts=counts, **extra)
                    events[1].redacted = redacted
                    fact = reports(events)[1]
                    want = ("unknown", "none") if redacted and counts not in (passed, failed) else expected
                    self.assertEqual((fact["reply"], fact["outcome"], fact["source"]), ("truncated", *want))

    def test_a_printed_exit_line_is_not_the_report_of_the_tool(self):
        counts = {"found": 1, "summaries": [{"runner": "pytest", "counts": {"failed": 1}}]}
        fact = reports(pair(result="Exit code 1\nFF... (truncated)", output_counts=counts))[1]
        self.assertEqual((fact["outcome"], fact["source"]), ("failed", "runner_summary"))
        counts["summaries"][0]["counts"] = {"passed": 1}
        fact = reports(pair(result="Exit code 1\nFF... (truncated)", output_counts=counts))[1]
        self.assertEqual((fact["outcome"], fact["source"]), ("unknown", "conflict"))

    def test_counts_on_an_error_are_ignored(self):
        counts = {"found": 1, "summaries": [{"runner": "pytest", "counts": {"passed": 1}}]}
        events = pair(command="pytest | tail -5", result="FF... (truncated)", output_counts=counts)
        self.assertEqual(reports(events)[1]["outcome"], "passed")
        events[1].event_type = EventType.ERROR
        self.assertEqual(reports(events)[1]["outcome"], "unknown")

    def test_counts_on_a_reply_that_is_not_cut_are_ignored(self):
        counts = {"found": 1, "summaries": [{"runner": "pytest", "counts": {"passed": 1}}]}
        events = pair(output_counts=counts)
        self.assertEqual(reports(events)[1]["outcome"], "unknown")
        events = pair(result="1 passed in 0.01s", output_counts=counts)
        events[1].redacted = True
        self.assertEqual(reports(events)[1]["outcome"], "unknown")

    def comparison(self, first, second, *between):
        events, index = pair(command=first[0], call_extra=first[1]), 1
        for command in between:
            events += pair(index, command)
            index += 1
        events += pair(index, second[0], call_extra=second[1])
        fact = reports(events)[len(events) - 1]
        return fact["invocation"], fact["selection"]

    def test_the_same_arguments_elsewhere_or_under_other_settings_are_not_the_same_run(self):
        plain = {}
        for first, second, between in [
            (("cd a && go test ./...", plain), ("cd b && go test ./...", plain), ()),
            (("go test ./...", {"workdir": "/a"}), ("go test ./...", {"workdir": "/b"}), ()),
            (("go test ./...", plain), ("go test ./...", plain), ("cd sub",)),
            (("go test ./...", plain), ("export GOFLAGS=-run=TestX && go test ./...", plain), ()),
            (("pytest private.py", plain), ("cd sub && pytest private.py", plain), ()),
            (("export X=1; pytest private.py", plain), ("export X=2; pytest private.py", plain), ()),
            (("cd /work && pytest private.py", plain), ("cd /work; pytest private.py", plain), ()),
            # A fresh shell in a given directory: only the expanded setup is unknown.
            (('eval "$SETUP"; pytest private.py', {"workdir": "/work"}),
             ('eval "$SETUP"; pytest private.py', {"workdir": "/work"}), ()),
        ]:
            with self.subTest(first=first, second=second, between=between):
                self.assertEqual(self.comparison(first, second, *between)[0], "unknown")
        # A shell that keeps its directory keeps a cd that these ran.
        for between in ("eval 'cd sub'", "source ./env.sh", ". ./env.sh", "builtin source ./env.sh",
                        "A=1 command . ./env.sh"):
            with self.subTest(between=between):
                self.assertEqual(self.comparison(("pytest private.py", plain), ("pytest private.py", plain), between),
                                 ("unknown", "unknown"))
        repeated = ('eval "$SETUP"; pytest private.py', {"workdir": "/work"})
        self.assertEqual(self.comparison(repeated, repeated), ("unknown", "unknown"))
        repeated = ("export X=1; pytest private.py", {"workdir": "/work"})
        self.assertEqual(self.comparison(repeated, repeated), ("same", "unknown"))
        # Where the runner ran is unknown after a cd call, so even other arguments read unknown.
        self.assertEqual(self.comparison(("pytest a.py", plain), ("pytest -q a.py", plain), "cd sub"),
                         ("unknown", "unknown"))
        for first, second, expected in [
            ("cd /work && pytest private.py", "cd /work && pytest private.py", ("same", "same")),
            ("pytest private.py", "pytest private.py | tail", ("same", "same")),
            ("pytest private.py", "pytest private.py || true", ("same", "same")),
            ("cd /work && source .venv/bin/activate && pytest private.py",
             "cd /work && source .venv/bin/activate && pytest private.py", ("same", "unknown")),
            # The first source could have moved the shell the second starts in.
            ("source .venv/bin/activate && pytest private.py", "source .venv/bin/activate && pytest private.py",
             ("unknown", "unknown")),
            ("set -e; pytest private.py", "set -e; pytest private.py", ("same", "same")),
            ("python -m pytest private.py", "python -m pytest private.py", ("same", "same")),
        ]:
            with self.subTest(first=first, second=second):
                self.assertEqual(self.comparison((first, plain), (second, plain)), expected)
        same = ("go test ./...", {"workdir": "/a"})
        self.assertEqual(self.comparison(same, same), ("same", "unknown"))

    def test_another_environment_leaves_the_selection_unknown(self):
        plain = {}
        for first, second in [
            ("pytest private.py", "SKIP_SLOW=1 pytest private.py"),
            ("SKIP_SLOW=1 pytest private.py", "SKIP_SLOW=0 pytest private.py"),
            ("pytest private.py", "export SKIP_SLOW=1; pytest private.py"),
            ("pytest private.py", "SKIP_SLOW=1; pytest private.py"),
            ("pytest private.py", "source .venv/bin/activate && pytest private.py"),
            ("pytest private.py", "uv run pytest private.py"),
            ("uv run pytest private.py", "poetry run pytest private.py"),
            ("pytest private.py", ".venv/bin/pytest private.py"),
            ("pytest private.py", "python -m pytest private.py"),
            ("python -m pytest private.py", "python3 -m pytest private.py"),
            ("pytest private.py", "unset SKIP_SLOW; pytest private.py"),
            ("pytest private.py", "readonly SKIP_SLOW=1; pytest private.py"),
            ("pytest private.py", "builtin source env.sh; pytest private.py"),
            ("pytest private.py", "command export SKIP_SLOW=1; pytest private.py"),
            ("pytest private.py", "A=1 export SKIP_SLOW=1; pytest private.py"),
            ("pytest private.py", "printf -v SKIP_SLOW 1; pytest private.py"),
            ("pytest private.py", "shopt -s expand_aliases\nalias pytest='pytest -k slow'\npytest private.py"),
            ("pytest private.py", "alias pytest='pytest -k slow'\npytest private.py"),
        ]:
            with self.subTest(first=first, second=second):
                self.assertEqual(self.comparison((first, plain), (second, plain))[1], "unknown")
        for repeated in ("SKIP_SLOW=1 pytest private.py", "uv run pytest private.py"):
            self.assertEqual(self.comparison((repeated, plain), (repeated, plain)), ("same", "same"))

    def test_a_test_edited_before_its_retry_is_not_the_same_selection(self):
        def edit(path, **args):
            return {"tool_name": "Edit", "arguments": {"file_path": path, **args}}

        def shell(command):
            return {"tool_name": "Bash", "command": command}

        cwd = "/home/me/tests/app"
        for call, expected in [
            (edit("/home/me/tests/app/tests/test_pay.py", new_string="assert True"), "unknown"),
            (edit("tests/conftest.py"), "unknown"),
            (edit("tests/expected.json"), "unknown"),
            (shell("sed -i 's/100/90/' tests/test_pay.py"), "unknown"),
            (shell("sed -i 's/100/90/' tests/fixtures/expected.json"), "unknown"),
            (shell("echo 90 > tests/expected.txt"), "unknown"),
            (shell("cp /tmp/golden.json tests/fixtures/"), "unknown"),
            (shell("rm tests/test_pay.py"), "unknown"),
            (shell("rm -rf tests"), "unknown"),
            (shell("cp /tmp/test_pay.py tests"), "unknown"),
            (edit("/home/me/tests/app/src/pay.py"), "same"),
            (shell("sed -i 's/100/90/' src/pay.py"), "same"),
            (shell("ls > tests/files.log"), "same"),
            ({"tool_name": "Read", "arguments": {"file_path": "tests/test_pay.py"}}, "same"),
        ]:
            with self.subTest(call=call):
                between = pair(1)
                between[0].data = call
                between[1].data = {"tool_name": call["tool_name"], "result": "ok"}
                start = TraceEvent(event_type=EventType.SESSION_START, timestamp=1700000000,
                                   session_id="example-0001", event_id="start", data={"cwd": cwd})
                run = "pytest tests/test_pay.py"
                fact = reports([start, *pair(command=run, exit_code=1), *between, *pair(2, run, exit_code=0)])[6]
                self.assertEqual((fact["outcome"], fact["invocation"], fact["selection"]), ("passed", "same", expected))
        # The run's own call can change the test after it ran.
        first = pair(command="pytest a.py; rm tests/test_b.py", result="1 failed in 0.01s")
        self.assertEqual(reports(first + pair(1, "pytest a.py"))[3]["selection"], "unknown")

    def test_other_commands_before_the_runner_must_match(self):
        plain = {}
        # A shell function such as conda activate can change the environment.
        for first, second in [
            ("conda activate a && pytest private.py", "conda activate b && pytest private.py"),
            ("pytest private.py", "conda activate a && pytest private.py"),
            ("pyenv shell 3.11 && pytest private.py", "pyenv shell 3.12 && pytest private.py"),
            ("deactivate; pytest private.py", "pytest private.py"),
            ("use_env a; pytest private.py", "use_env b; pytest private.py"),
            ('conda activate "$ENV" && pytest private.py', 'conda activate "$ENV" && pytest private.py'),
            ("pytest private.py", "printf -vSKIP_SLOW 1; pytest private.py"),
            ("pytest private.py", "time source env.sh; pytest private.py"),
        ]:
            with self.subTest(first=first, second=second):
                self.assertEqual(self.comparison((first, plain), (second, plain)), ("unknown", "unknown"))
        for first, second in [
            ("conda activate a && pytest private.py", "conda activate a && pytest private.py"),
            ("ls && pytest private.py", "ls && pytest private.py"),
            ("pytest private.py && git status", "pytest private.py"),
        ]:
            with self.subTest(first=first, second=second):
                self.assertEqual(self.comparison((first, plain), (second, plain)), ("same", "same"))
        # The place covers a cd, so the same cd is not compared again.
        with self.subTest(after="cd"):
            self.assertEqual(self.comparison(("cd /work && pytest private.py", plain),
                                             ("cd /work && ls && pytest private.py", plain)), ("unknown", "unknown"))
            self.assertEqual(self.comparison(("cd /work/ && pytest private.py", plain),
                                             ("cd /work && pytest private.py", plain)), ("same", "same"))
        # These set shell state, like export, so even repeated they leave the selection unknown.
        for setup in ("time source env.sh", "printf -vSKIP_SLOW 1", "time export SKIP_SLOW=1", "readonly SKIP_SLOW=1",
                      "builtin source env.sh", "command export SKIP_SLOW=1"):
            repeated = (setup + "; pytest private.py", {"workdir": "/work"})
            with self.subTest(setup=setup):
                self.assertEqual(self.comparison(repeated, repeated), ("same", "unknown"))

    def test_a_call_between_that_a_kept_shell_remembers_leaves_the_retry_unknown(self):
        plain = ("pytest private.py", {})
        for between in ("export SKIP_SLOW=1", "SKIP_SLOW=1", "alias pytest='pytest -k slow'", "unset SKIP_SLOW",
                        "printf -vSKIP_SLOW 1", "if [ -f env.sh ]; then export SKIP_SLOW=1; fi",
                        "if true; then SKIP_SLOW=1; fi", "if true; then printf -v SKIP_SLOW 1; fi",
                        "case $a in b) export SKIP_SLOW=1;; esac", 'run() { command "$@" -k slow; }',
                        'function run { command "$@" -k slow; }'):
            with self.subTest(between=between):
                self.assertEqual(self.comparison(plain, plain, between), ("unknown", "unknown"))
                # A failed call can still have changed the shell.
                events = pair(command=plain[0]) + pair(1, between, failure=True) + pair(2, plain[0])
                fact = reports(events)[5]
                self.assertEqual((fact["prior_seq"], fact["invocation"], fact["selection"]), (1, "unknown", "unknown"))
        for between in ("ls", "git diff", "echo export", "if [ -f x ]; then echo ok; fi", "set -e"):
            with self.subTest(between=between):
                self.assertEqual(self.comparison(plain, plain, between), ("same", "same"))
        # A tool that names each call's directory starts it in a fresh shell.
        fresh = {"workdir": "/work"}
        for between in ("export SKIP_SLOW=1", "source env.sh", "{ source env.sh; }"):
            with self.subTest(fresh=between):
                events = (pair(command=plain[0], call_extra=fresh) + pair(1, between, call_extra=fresh)
                          + pair(2, plain[0], call_extra=fresh))
                fact = reports(events)[5]
                self.assertEqual((fact["prior_seq"], fact["invocation"], fact["selection"]), (1, "same", "same"))
        # But a fresh call cannot vouch for a kept shell that follows it.
        events = (pair(command=plain[0], call_extra=fresh) + pair(1, "export SKIP_SLOW=1")
                  + pair(2, "cd /work && pytest private.py"))
        self.assertEqual(reports(events)[5]["invocation"], "unknown")

    def test_a_session_start_or_background_shell_breaks_the_chain(self):
        start = TraceEvent(event_type=EventType.SESSION_START, timestamp=1700000003, session_id="example-0001",
                           event_id="00000000000s", data={"cwd": "/other"})
        events = pair(exit_code=1) + [start] + pair(2, exit_code=0)
        self.assertEqual(reports(events)[4]["prior_seq"], 0)
        events = pair(command="pytest", exit_code=0) + pair(1, command="pytest", exit_code=0)
        events[0].data.update(tool_name="shell")
        events[1].data.update(tool_name="shell", provider="opencode", background_shell=True,
                              opencode_shell_ref="a" * 24)
        facts = reports(events)
        self.assertNotIn(1, facts)
        self.assertEqual(facts[3]["prior_seq"], 0)

    def test_no_jump_over_missing_or_overlapping_run(self):
        a, b, c = pair(), pair(1), pair(2)
        self.assertEqual(reports(a + b[:1] + c)[4]["prior_seq"], 0)
        self.assertEqual(reports([a[0], b[0], a[1], b[1]])[3]["prior_seq"], 0)
        facts = verification_for(a + c, (4, 7, 9, 22))
        self.assertEqual(facts[3]["prior_seq"], 4)


class VerificationPushTests(PushCase):
    def test_fixture_preview_and_upload_agree_with_no_backfill(self):
        sid = "example-0001"
        self.make_session(sid)
        counts = {"found": 1, "summaries": [{"runner": "pytest", "counts": {"passed": 212}}]}
        self.store.append_events(sid, pair(exit_code=1) + pair(1, exit_code=0) + pair(2, "pytest other.py", exit_code=0)
                                 + pair(3, "pytest other.py", "private output... (truncated)", output_counts=counts))
        proxy, _port, _storage = self.proxied(forward)
        fixture = Path(__file__).parent / "fixtures" / "verification.ndjson"
        expected = fixture.read_text(encoding="utf-8").splitlines()
        before = self.local_files()
        with no_network(), mock.patch.dict(os.environ, AGENT_STRACE_METADATA_FACTS=""):
            self.assertNotIn('"verification"', self.run_push("--dry-run", "--show")[1])
            code, out, err = self.run_push("--verification", "--dry-run", "--show")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.local_files(), before)
        self.assertNotIn("private.py", out)
        self.assertNotIn("private output", out)
        self.assertEqual([line for line in out.splitlines() if '"seq":' in line], expected)
        with mock.patch.dict(os.environ, AGENT_STRACE_METADATA_FACTS=""):
            self.assertEqual(self.run_push("--verification")[0], 0)
        self.assertEqual(proxy.events_posts()[0].body.decode().splitlines(), expected)
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(len(proxy.events_posts()), 1)

    def test_never_trust_stored_facts_or_resend_confirmed_lines(self):
        sid = "example-0001"
        meta = self.make_session(sid)
        events = pair(exit_code=1, verification={"leaked-key": "private", "outcome": "passed"})
        self.store.append_events(sid, events)
        proxy, _port, _storage = self.proxied(forward)
        line = push.plan_session(self.store, meta, "", verification=True).lines[1]
        self.assertNotIn("leaked-key", line.text)
        self.assertEqual(json.loads(line.text)["data"]["verification"]["outcome"], "failed")
        self.assertEqual(self.run_push()[0], 0)
        self.assertNotIn(b"verification", proxy.events_posts()[0].body)
        self.assertEqual(self.run_push("--verification")[0], 0)
        self.assertEqual(len(proxy.events_posts()), 1)

    def hook(self, args, payload):
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            hooks.hook_main(args)

    def test_a_hooked_failure_and_its_retry(self):
        # Claude Code reports a failed command through PostToolUseFailure.
        sid = "hooked-0001"
        # The first failure is longer than the hook keeps.
        replies = [("post-tool-failure", {"error": f"Exit code 1\n{'F' * 5000}\n1 failed in 0.01s"}),
                   ("post-tool", {"tool_response": {"stdout": "1 passed in 0.01s", "stderr": ""}})]
        with mock.patch.dict(os.environ, AGENT_TRACE_DIR=str(self.traces)):
            self.hook(["session-start"], {"session_id": sid, "cwd": self.project, "source": "startup"})
            for number, (name, reply) in enumerate(replies):
                call = {"session_id": sid, "cwd": self.project, "tool_name": "Bash",
                        "tool_use_id": f"toolu_{number}", "tool_input": {"command": "pytest private.py"}}
                self.hook(["pre-tool"], call)
                self.hook([name], {**call, **reply})
        plan = push.plan_session(self.store, self.store.load_meta(sid), "", verification=True)
        self.assertFalse(any("private.py" in line.text for line in plan.lines))
        sent = [json.loads(line.text) for line in plan.lines]
        facts = [(line["event_type"], line["data"]["verification"]) for line in sent if "verification" in line["data"]]
        self.assertEqual([(kind, fact["outcome"], fact["source"]) for kind, fact in facts],
                         [("error", "failed", "exit_code"), ("tool_result", "passed", "runner_summary")])
        calls = [line["seq"] for line in sent if line["event_type"] == "tool_call"]
        self.assertEqual((facts[1][1]["prior_seq"], facts[1][1]["invocation"], facts[1][1]["selection"]),
                         (calls[0], "same", "same"))

    def test_a_hooked_pass_that_is_cut(self):
        sid = "hooked-0002"
        output = "private output\n" * 300 + "212 passed in 4.10s\n" + "private output\n" * 300
        with mock.patch.dict(os.environ, AGENT_TRACE_DIR=str(self.traces)):
            self.hook(["session-start"], {"session_id": sid, "cwd": self.project, "source": "startup"})
            call = {"session_id": sid, "cwd": self.project, "tool_name": "Bash", "tool_use_id": "toolu_1",
                    "tool_input": {"command": "pytest private.py"}}
            self.hook(["pre-tool"], call)
            self.hook(["post-tool"], {**call, "tool_response": {"stdout": output, "stderr": ""}})
        for verification in (False, True):
            plan = push.plan_session(self.store, self.store.load_meta(sid), "", verification=verification)
            sent = json.loads(plan.lines[-1].text)["data"]
            self.assertNotIn("output_counts", sent)
            self.assertNotIn("212", json.dumps({key: value for key, value in sent.items() if key != "output_chars"}))
            fact = sent.get("verification")
            self.assertEqual(fact and (fact["reply"], fact["outcome"], fact["source"]),
                             ("truncated", "passed", "runner_summary") if verification else None)

    def test_bounded_and_never_persisted_by_controls(self):
        meta = self.make_session("example-0001", 2)
        with mock.patch.object(push, "_VERIFICATION_MAX_BYTES", 1):
            with self.assertRaises(push._Unreadable):
                push.plan_session(self.store, meta, "", verification=True)
            self.assertEqual(push.plan_session(self.store, meta, "").count, 2)
        with mock.patch.object(push, "_VERIFICATION_MAX_EVENTS", 1):
            with self.assertRaises(push._Unreadable):
                push.plan_session(self.store, meta, "", verification=True)
        self.assertEqual(self.run_push("--verification", "--discover", ".")[0], push.EXIT_USAGE)
        self.assertEqual(self.run_push("--verification", "on")[0], push.EXIT_USAGE)
