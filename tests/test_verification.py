"""Boundaries for opt-in verification on metadata uploads."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from agent_trace import push
from agent_trace.models import EventType, TraceEvent
from agent_trace.verification import verification_for

try:
    from test_push import PushCase, forward, no_network
except ImportError:
    from tests.test_push import PushCase, forward, no_network


def pair(index=0, command="pytest private.py", result="private output", **extra):
    call_id = f"{index * 2 + 1:012}"
    return [
        TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1700000001 + index * 2,
                   session_id="example-0001", event_id=call_id,
                   data={"tool_name": "Bash", "command": command}),
        TraceEvent(event_type=EventType.TOOL_RESULT, timestamp=1700000002 + index * 2,
                   session_id="example-0001", event_id=f"{index * 2 + 2:012}", parent_id=call_id,
                   data={"tool_name": "Bash", "result": result, **extra}),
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
        ):
            with self.subTest(command=command):
                self.assertFalse(reports(pair(command=command, exit_code=0)))
        self.assertEqual(reports(pair(command="pytest -n 4", exit_code=0))[1]["outcome"], "passed")

    def test_similarly_named_flags_and_positive_controls_still_run_checks(self):
        for command in ("pytest -v", "pytest -l", "tsc --noEmit", "mvn test -DskipTests=false",
                        "golangci-lint run", "tox run", "nox -s tests"):
            with self.subTest(command=command):
                self.assertEqual(reports(pair(command=command, exit_code=0))[1]["outcome"], "passed")

    def test_successful_exit_with_no_tests_is_unknown(self):
        go_skip = '{"Action":"skip","Package":"pkg"}'
        go_empty = '{"Action":"output","Package":"pkg","Output":"ok pkg [no tests to run]\\n"}'
        go_empty += '\n{"Action":"pass","Package":"pkg"}'
        go_pass = '{"Action":"pass","Package":"pkg2","Test":"TestOne"}'
        empty = "test result: ok. 0 passed; 0 failed; 0 ignored"
        for command, output, status in (
            ("jest --passWithNoTests", "No tests found, exiting with code 0", "unknown"),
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
        ):
            with self.subTest(command=command):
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
        self.assertEqual((changed_cwd["invocation"], changed_cwd["selection"]), ("same", "different"))
        events = pair(command="go test ./...") + pair(1, "go test ./...")
        self.assertEqual(reports(events)[3]["selection"], "unknown")

    def test_redirections_are_not_runner_arguments(self):
        examples = [
            ("pytest one.py 2>&1 | tail", "pytest one.py >out.log", "same", "same"),
            ("pytest one.py 2 | tail", "pytest one.py 2>&1 | tail", "different", "different"),
            ("pytest one.py | head", "pytest -q one.py | tail", "different", "same"),
            ("A=1 pytest one.py | tail", "A=2 pytest one.py | tail", "different", "same"),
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
            ("pytest a.py", "pytest a.py && env pytest other.py"),
            ("pytest a.py", "pytest a.py || python -I -m pytest b.py"),
            ("python -m unittest a", "env python -m unittest b && python -m unittest a"),
            ("python -m unittest a", "python -m unittest a && ./python -munittest b"),
        ):
            with self.subTest(second=second):
                fact = reports(pair(command=first) + pair(1, second))[3]
                self.assertEqual((fact["invocation"], fact["selection"]), ("unknown", "unknown"))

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
                self.assertEqual((fact["invocation"], fact["selection"]), ("same", "unknown"))

    def test_literal_unittest_discovery_comparison(self):
        first = "cd /work && python -m unittest discover -s tests -p test_cart.py"
        for second, invocation, selection in (
            (first + " 2>&1 | tail\necho end", "same", "same"),
            (first + " -v", "different", "same"),
            (first.replace("-s tests -p test_cart.py", "-p test_cart.py -s tests"), "different", "same"),
            (first.replace("/work", "/elsewhere"), "same", "different"),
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
        self.store.append_events(sid, pair(exit_code=1) + pair(1, exit_code=0) + pair(2, "pytest other.py", exit_code=0))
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
