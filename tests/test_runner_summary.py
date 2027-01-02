"""Tests for reading a test run's outcome from the runner's own summary."""

from __future__ import annotations

import json
import time
import tracemalloc
import unittest

from agent_trace.models import EventType, TraceEvent
from agent_trace.runner_summary import (
    MAX_SUMMARIES, count_summaries, counted_outcome, output_text, parse_summary, received_text, skipped_tests,
    summary_outcome,
)

RULE = "-" * 70
UNITTEST_OK = f"..\n{RULE}\nRan 2 tests in 0.000s\n\nOK\n"
UNITTEST_FAILED = (
    f"F.\n{'=' * 70}\nFAIL: test_x (test_mod.T.test_x)\n{RULE}\nTraceback (most recent call last):\n"
    f"AssertionError: 1 != 2\n\n{RULE}\nRan 2 tests in 0.001s\n\nFAILED (failures=1)\n"
)


def _result(text: object = None, *, event_type: EventType = EventType.TOOL_RESULT,
            redacted: bool = False, **data) -> TraceEvent:
    if text is not None:
        data["result"] = text
    return TraceEvent(event_type=event_type, timestamp=1.0, data=data, redacted=redacted)


class TestSkippedTests(unittest.TestCase):
    def test_only_complete_empty_or_all_skipped_summaries(self):
        for runner, text, count in (
            ("unittest", "Ran 2 tests in 0.01s\nOK (skipped=2)", 2),
            ("unittest", "Ran 0 tests in 0.01s\nNO TESTS RAN", 0),
            ("unittest", "Ran 0 tests in 0.01s\nOK", 0),
            ("unittest", "Ran 0 tests in 0.01s\nOK (skipped=1)", 1),
            ("unittest", "Ran 1 test in 0.01s\nOK (skipped=2)", 2),
            ("pytest", "== 2 skipped, 1 warning in 0.01s ==", 2),
            ("pytest", "no tests ran in 0.01s", 0),
            ("jest", "Test Suites: 1 skipped, 0 of 1 total\nTests: 2 skipped, 2 total", 2),
            ("vitest", "Test Files 1 skipped (1)\nTests 3 skipped (3)", 3),
        ):
            with self.subTest(runner=runner, text=text):
                self.assertEqual(skipped_tests(runner, _result(text)), count)
                self.assertIsNone(summary_outcome(runner, _result(text)))
                self.assertIsNone(skipped_tests(runner, _result(text + "\n" + text)))
                self.assertIsNone(skipped_tests(runner, _result(text, truncated=True)))
                self.assertIsNone(skipped_tests(runner, _result(text, redacted=True)))

    def test_truncated_stream_does_not_qualify_a_different_stream(self):
        result = _result(stdout="cut...", stderr="1 skipped in 0.01s")
        self.assertIsNone(skipped_tests("pytest", result))

    def test_other_results_are_not_all_skipped(self):
        for runner, text in (
            ("unittest", "Ran 2 tests in 0s\nOK (skipped=1)"),
            ("unittest", "Ran 2 tests in 0s\nOK (skipped=1, expected failures=1)"),
            ("unittest", f"s.\n{RULE}\nRan 1 test in 0s\nOK (skipped=1)"),
            ("unittest", f"test_a (M.A.test_a) ... ok\n\n{RULE}\nRan 1 test in 0s\nOK (skipped=1)"),
            ("pytest", "1 passed, 1 skipped in 0.03s"),
            ("pytest", "1 skipped, 1 xfailed in 0.03s"),
            ("pytest", "1 deselected in 0.03s"),
            ("pytest", "9" * 5000 + " skipped in 0.03s"),
            ("pytest", '{"stdout":"1 skipped in 0.1s","truncated":true}'),
            ("jest", "Test Suites: 1 failed, 1 total\nTests: 2 skipped, 2 total"),
            ("jest", "Test Suites: 1 passed, 1 total\nTests: 2 skipped, 4 total"),
            ("vitest", "Test Files 1 skipped (1)\nTests 1 skipped | 1 todo (2)"),
            ("vitest", "Test Files 1 skipped (1)\nTests 1 skipped (1)\nErrors 1 error"),
        ):
            with self.subTest(runner=runner, text=text):
                self.assertIsNone(skipped_tests(runner, _result(text)))


class TestUnittestSummary(unittest.TestCase):
    def test_ok_and_failed(self):
        self.assertEqual(parse_summary("unittest", UNITTEST_OK), "passed")
        self.assertEqual(parse_summary("unittest", UNITTEST_FAILED), "failed")
        self.assertEqual(
            parse_summary("unittest", f"Ran 3 tests in 0.1s\n\nFAILED (errors=1, skipped=1)"),
            "failed",
        )
        self.assertEqual(parse_summary("unittest", "Ran 1 test in 0.002s\n\nOK (skipped=0)"), "passed")

    def test_newlines_collapsed(self):
        # The container quickstart quoted the result on one line.
        text = f".. {RULE} Ran 2 tests in 0.000s OK"
        self.assertEqual(parse_summary("unittest", text), "passed")

    def test_summary_followed_by_more_output(self):
        text = UNITTEST_OK + "<shellId: 2 completed with exit code 0>\nmore lines\n"
        self.assertEqual(parse_summary("unittest", text), "passed")

    def test_no_tests_or_all_skipped_is_not_a_pass(self):
        for text in (
            "Ran 0 tests in 0.000s\n\nNO TESTS RAN",
            "Ran 0 tests in 0.000s\n\nOK",
            "Ran 2 tests in 0.000s\n\nOK (skipped=2)",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_summary("unittest", text))

    def test_missing_truncated_repeated_or_contradictory(self):
        for text in (
            "",
            "..\n" + RULE,
            "Ran 2 tests in 0.000s\n",
            "Ran 2 tests in 0.000s\n\nFAILED (failures=1",
            UNITTEST_OK + UNITTEST_OK,
            UNITTEST_OK + UNITTEST_FAILED,
            "Ran 2 tests in 0.000s\n\nFAILED (skipped=1)",
            "Ran 2 tests in 0.000s\n\nOK (failures=1)",
            "Ran 2 tests in 0.000s\n\nOK (failures=1, failures=1)",
            "Ran 2 tests in 0.000s\n\nmaybe",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_summary("unittest", text))


class TestPytestSummary(unittest.TestCase):
    def test_pass_and_fail(self):
        cases = {
            "tests/test_a.py ...\n\n===== 3 passed in 0.12s =====\n": "passed",
            "!!! Important diagnostic\n1 passed in 0.01s": "passed",
            "...\n3 passed, 1 warning in 0.05s\n": "passed",
            "= 2 passed, 1 skipped, 1 deselected in 1.20s (0:00:01) =": "passed",
            "FAILED tests/test_a.py::test_x - assert 1 == 2\n== 1 failed, 2 passed in 0.31s ==": "failed",
            "== 1 error in 0.10s ==": "failed",
            "!!! Interrupted: 1 error during collection !!!\n1 error in 0.10s": "failed",
            "== 2 passed, 3 errors in 0.10s ==": "failed",
            "\x1b[32m==== \x1b[1m4 passed\x1b[0m\x1b[32m in 0.02s ====\x1b[0m": "passed",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_summary("pytest", text), expected)

    def test_no_pass_or_unreadable(self):
        for text in (
            "== no tests ran in 0.01s ==",
            "== 2 skipped in 0.01s ==",
            "== 3 passed ==",
            "collected 3 items\n\ntests/test_a.py ..",
            "3 passed in 0.1s\n3 passed in 0.1s",
            "== 3 passed, 1 passed in 0.1s ==",
            "== 3 passed, 1 exploded in 0.1s ==",
            ".\n!!!!!!!! KeyboardInterrupt !!!!!!!!\n1 passed in 0.01s",
            "!!!!!!!! Interrupted: stopping here\n1 passed in 0.01s",
            "INTERNALERROR> RuntimeError: bad\n1 passed in 0.01s",
            "== 3 passed in 0.1s ==\nFAIL Required test coverage of 90% not reached. Total coverage: 80.00%",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_summary("pytest", text))

    def test_runner_must_match(self):
        self.assertIsNone(parse_summary("unittest", "== 3 passed in 0.1s =="))
        self.assertIsNone(parse_summary("pytest", UNITTEST_OK))
        self.assertIsNone(parse_summary("go test", "ok  \texample.com/pkg\t0.01s"))


class TestJestAndVitestSummary(unittest.TestCase):
    def test_jest(self):
        passed = "Test Suites: 2 passed, 2 total\nTests:       5 passed, 5 total\nTime: 1.2 s"
        failed = "Test Suites: 1 failed, 1 passed, 2 total\nTests:       1 failed, 4 passed, 5 total"
        suite_only = "Test Suites: 1 failed, 1 total\nTests:       0 total"
        filtered = "Test Suites: 1 skipped, 1 passed, 1 of 2 total\nTests:       1 skipped, 3 passed, 4 total"
        self.assertEqual(parse_summary("jest", passed), "passed")
        self.assertEqual(parse_summary("jest", failed), "failed")
        self.assertEqual(parse_summary("jest", suite_only), "failed")
        self.assertEqual(parse_summary("jest", filtered), "passed")
        for text in (
            "Tests:       5 passed, 5 total",
            "Test Suites: 2 passed, 2 total\nTests:       5 passed, 6 total",
            passed + "\n" + passed,
            passed + '\nJest: "global" coverage threshold for lines (90%) not met: 80%',
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_summary("jest", text))

    def test_vitest(self):
        passed = " Test Files  1 passed (1)\n      Tests  3 passed (3)\n   Duration  0.5s"
        failed = " Test Files  1 failed | 1 passed (2)\n      Tests  1 failed | 4 passed (5)"
        errors = passed + "\n     Errors  1 error"
        self.assertEqual(parse_summary("vitest", passed), "passed")
        self.assertEqual(parse_summary("vitest", failed), "failed")
        self.assertEqual(parse_summary("vitest", errors), "failed")
        for text in (
            " Test Files  1 passed (1)\n      Tests  no tests",
            " Test Files  1 passed (1)\n      Tests  3 passed (4)",
            "      Tests  3 passed (3)",
            passed + "\nERROR: Coverage for lines (80%) does not meet global threshold (90%)",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_summary("vitest", text))


class TestOutputText(unittest.TestCase):
    def test_reads_result_output_and_streams(self):
        self.assertEqual(output_text(_result("Ran 1 test")), "Ran 1 test")
        self.assertEqual(output_text(_result(output="a\r\nb")), "a\nb")
        self.assertEqual(output_text(_result(stdout="out", stderr="err")), "out\nerr")
        self.assertEqual(output_text(_result(content_preview="preview")), "preview")

    def test_dict_repr_is_unwrapped(self):
        text = repr({"stdout": "", "stderr": UNITTEST_OK, "interrupted": False, "isImage": False})
        self.assertEqual(summary_outcome("unittest", _result(text)), "passed")
        self.assertIsNone(summary_outcome("unittest", _result("{'stdout': 'Ran 2 tests in 0.0s\\n\\nOK'")))

    def test_unreadable_results_give_nothing(self):
        cases = {
            "missing": None,
            "error event": _result(error=UNITTEST_FAILED, event_type=EventType.ERROR),
            "redacted flag": _result(UNITTEST_OK, redacted=True),
            "redaction marker": _result(UNITTEST_OK + "token [REDACTED:api-key]"),
            "content omitted": TraceEvent(event_type=EventType.TOOL_RESULT, timestamp=1.0,
                                          data={"content_omitted": True, "outcome_recorded": True}),
            "truncated by hook": _result(UNITTEST_OK + "x" * 50 + "... (truncated)"),
            "truncated flag": _result(UNITTEST_OK, truncated=True),
            "cut by an import": _result(UNITTEST_OK + "x" * 50 + "..."),
            "output_truncated flag": _result(UNITTEST_OK, output_truncated=True),
            "non-text": _result(123),
        }
        for name, event in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(summary_outcome("unittest", event))

    def test_dots_before_the_end_or_untruncated_output_still_read(self):
        verbose = f"test_a (m.T) ... ok\n\n{RULE}\nRan 1 test in 0.000s\n\nOK\n"
        self.assertEqual(summary_outcome("unittest", _result(verbose)), "passed")
        self.assertEqual(summary_outcome("unittest", _result(UNITTEST_OK, output_truncated=False)),
                         "passed")

    def test_a_hook_payload_reads_like_its_stored_result(self):
        for payload in (
            UNITTEST_OK, "a\r\nb", "", "cut...", "cut... (truncated)", '{"output": "a\\nb", "exit_code": 0}',
            {"stdout": UNITTEST_OK, "stderr": "warn"}, {"output": "a\nb", "metadata": {"exit_code": 0}},
            {"stdout": "a", "truncated": True}, {"stdout": "a", "output_truncated": True},
            {"stdout": "a", "content_omitted": True}, {"stdout": "a...", "stderr": "b"}, {"exit_code": 0},
        ):
            with self.subTest(payload=payload):
                stored = payload if isinstance(payload, str) else json.dumps(payload)
                # An empty result is stored as no text at all.
                self.assertEqual(received_text(payload) or None, output_text(_result(stored)) or None)
        for payload in (None, 3, ["a"]):
            self.assertIsNone(received_text(payload))

    def test_unsupported_runner(self):
        self.assertIsNone(summary_outcome("npm test", _result("Tests: 1 passed, 1 total")))


class TestCounts(unittest.TestCase):
    JEST = "Test Suites: 1 passed, 1 total\nTests:       2 passed, 2 total\n"
    VITEST = " Test Files  1 passed (1)\n      Tests  2 passed (2)\n"

    def test_what_is_saved(self):
        for text, summaries in [
            ("=== 212 passed, 3 skipped, 2 warnings in 4.10s ===",
             [{"runner": "pytest", "counts": {"passed": 212, "skipped": 3, "warning": 2}}]),
            ("no tests ran in 0.01s", [{"runner": "pytest", "counts": {}}]),
            ("\x1b[32m2 passed\x1b[0m in 0.01s", [{"runner": "pytest", "counts": {"passed": 2}}]),
            (UNITTEST_FAILED, [{"runner": "unittest", "result": "FAILED", "counts": {"failures": 1, "ran": 2}}]),
            ("Ran 3 tests in 0.1s\n\nOK (skipped=1, expected failures=1)",
             [{"runner": "unittest", "result": "OK", "counts": {"skipped": 1, "expected failures": 1, "ran": 3}}]),
            ("Ran 0 tests in 0.000s\n\nNO TESTS RAN",
             [{"runner": "unittest", "result": "NO TESTS RAN", "counts": {"ran": 0}}]),
            ("Test Suites: 1 skipped, 1 passed, 1 of 2 total\nTests: 2 passed, 2 total", [
                {"runner": "jest", "line": "Test Suites", "counts": {"skipped": 1, "passed": 1, "ran": 1, "total": 2}},
                {"runner": "jest", "line": "Tests", "counts": {"passed": 2, "total": 2}}]),
            (self.VITEST + "     Errors  2 errors", [
                {"runner": "vitest", "line": "Test Files", "counts": {"passed": 1, "total": 1}},
                {"runner": "vitest", "line": "Tests", "counts": {"passed": 2, "total": 2}},
                {"runner": "vitest", "line": "Errors", "counts": {"error": 2}}]),
            ("private words only", []),
        ]:
            with self.subTest(text=text):
                self.assertEqual(count_summaries(text), {"found": len(summaries), "summaries": summaries})

    def test_a_line_that_only_looks_like_a_summary_is_kept_without_its_text(self):
        for line, entry in [
            ("3 passed, 1 private in 0.1s", {"runner": "pytest"}),
            ("3 passed, 1 fai", {"runner": "pytest"}),
            ("9999999999999999 passed in 0.1s", {"runner": "pytest"}),
            ("Ran 3 tests in 0.1s", {"runner": "unittest"}),
            ("Ran 3 tests in 0.1s\n\nOK (private=1)", {"runner": "unittest"}),
            ("Tests: private", {"runner": "jest", "line": "Tests"}),
            ("Test Files  1 private", {"runner": "vitest", "line": "Test Files"}),
        ]:
            with self.subTest(line=line):
                saved = count_summaries(line)
                self.assertEqual(saved, {"found": 1, "summaries": [{**entry, "unparsed": True}]})
                self.assertIsNone(counted_outcome(entry["runner"], saved))

    def test_a_stop_or_a_missed_coverage_limit_is_on_every_summary_of_that_runner(self):
        text = f"!!! Interrupted: stopping !!!\n1 passed in 0.1s\n2 passed in 0.1s\n{self.JEST}"
        saved = count_summaries(text + 'Jest: "global" coverage threshold for lines (80%) not met: 10%')
        self.assertEqual([entry.get("stopped_early") for entry in saved["summaries"]], [True, True, None, None])
        self.assertEqual([entry.get("coverage_missed") for entry in saved["summaries"]], [None, None, True, True])

    def test_only_the_first_summaries_are_kept_and_all_are_counted(self):
        saved = count_summaries(f"{UNITTEST_OK}" + "1 passed in 0.1s\n" * 20)
        self.assertEqual((saved["found"], len(saved["summaries"])), (21, MAX_SUMMARIES))
        self.assertEqual(saved["summaries"][0]["runner"], "unittest")
        self.assertIsNone(counted_outcome("unittest", saved))
        saved = count_summaries("1 passed in 0.1s\n" * 3 + UNITTEST_OK * 20)
        self.assertEqual(saved["found"], 23)
        self.assertEqual([entry["runner"] for entry in saved["summaries"]], ["pytest"] * 3 + ["unittest"] * 5)

    def test_the_memory_does_not_grow_with_the_number_of_summaries(self):
        def peak(line):
            text = line * (200_000 // len(line))
            tracemalloc.start()
            try:
                count_summaries(text)
                return tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()

        self.assertLess(peak("1 passed\n"), 1.5 * peak("1 parsed\n"))

    def test_a_line_that_starts_with_any_digit_is_counted(self):
        # \d in the pytest pattern matches these too.
        for digit in ("\u0663", "\uff13"):
            text = f"= 212 passed in 4.10s =\n{digit} failed in 1.00s\n"
            self.assertIsNone(parse_summary("pytest", text))
            self.assertEqual(count_summaries(text)["found"], 2)
            self.assertIsNone(counted_outcome("pytest", count_summaries(text)))

    def test_a_line_that_says_no_tests_ran_is_on_every_summary_of_that_runner(self):
        no_module = "ModuleNotFoundError: No module named 'pytest'\n"
        for runner, text, flagged in [
            ("pytest", no_module + "= 5 passed in 1.00s =", True),
            ("pytest", "No module named 'pytest_cov'\n= 5 passed in 1.00s =", False),
            ("pytest", "No tests found\n= 5 passed in 1.00s =", False),
            ("jest", "No tests found, exiting with code 0\n" + self.JEST, True),
            ("jest", no_module + self.JEST, False),
            ("vitest", "No test files found, exiting with code 0\n" + self.VITEST, True),
        ]:
            with self.subTest(runner=runner, text=text):
                saved = count_summaries(text)
                self.assertEqual({entry.get("no_tests") for entry in saved["summaries"]}, {True if flagged else None})
                self.assertEqual(counted_outcome(runner, saved), None if flagged else "passed")
        # A counted failure is still a failure.
        self.assertEqual(counted_outcome("pytest", count_summaries(no_module + "1 failed in 1.00s")), "failed")

    def test_counts_give_the_outcome_that_the_whole_output_gives(self):
        gate = "ERROR: Required test coverage of 90% not reached. Total coverage: 10%\n"
        jest_gate = 'Jest: "global" coverage threshold for lines (80%) not met: 10%\n'
        vitest_gate = "ERROR: Coverage for lines (10%) does not meet global threshold (80%)\n"
        vitest_failed = "Test Files  1 failed (1)\nTests  1 failed | 1 passed (2)\n"
        for runner, text, outcome in [
            ("unittest", UNITTEST_OK, "passed"),
            ("unittest", UNITTEST_FAILED, "failed"),
            ("unittest", "Ran 2 tests in 0.1s\n\nOK (skipped=2)", None),
            ("unittest", "Ran 2 tests in 0.1s\n\nOK (failures=1)", None),
            ("unittest", "Ran 2 tests in 0.1s\n\nFAILED (unexpected successes=1)", "failed"),
            ("unittest", "Ran 0 tests in 0.1s\n\nNO TESTS RAN", None),
            ("unittest", UNITTEST_OK * 2, None),
            ("pytest", "5 passed, 1 xfailed in 0.1s", "passed"),
            ("pytest", "5 passed, 1 error in 0.1s", "failed"),
            ("pytest", "3 skipped in 0.1s", None),
            ("pytest", "no tests ran in 0.1s", None),
            ("pytest", gate + "5 passed in 0.1s", None),
            ("pytest", gate + "1 failed, 5 passed in 0.1s", "failed"),
            ("pytest", "INTERNALERROR> boom\n5 passed in 0.1s", None),
            ("pytest", "!!! KeyboardInterrupt\n1 failed in 0.1s", "failed"),
            ("pytest", "1 passed in 0.1s\n1 passed in 0.1s", None),
            ("pytest", self.JEST, None),
            ("pytest", "", None),
            ("jest", self.JEST, "passed"),
            ("jest", "Test Suites: 1 skipped, 1 passed, 1 of 2 total\nTests: 2 passed, 2 total", "passed"),
            ("jest", "Test Suites: 1 failed, 1 total\nTests: 1 failed, 1 passed, 2 total", "failed"),
            ("jest", "Test Suites: 1 passed, 1 total\nTests: 2 passed, 3 total", None),
            ("jest", "Test Suites: 1 passed, 1 total\nTests: 2 passed, 2 of 3 total", None),
            ("jest", "Test Suites: 1 skipped, 0 of 1 total\nTests: 2 skipped, 2 total", None),
            ("jest", self.JEST + jest_gate, None),
            ("jest", self.JEST * 2, None),
            ("jest", "Tests: 2 passed, 2 total", None),
            ("vitest", self.VITEST, "passed"),
            ("vitest", vitest_failed, "failed"),
            ("vitest", self.VITEST + "Errors  1 error", "failed"),
            ("vitest", self.VITEST + vitest_gate, None),
            ("vitest", "Test Files  1 passed (2)\nTests  2 passed (2)", None),
        ]:
            with self.subTest(runner=runner, text=text):
                self.assertEqual(parse_summary(runner, text), outcome)
                # The saved field goes through the trace file before push reads it.
                saved = json.loads(json.dumps(count_summaries(text)))
                self.assertEqual(counted_outcome(runner, saved), outcome)

    def test_a_long_line_that_repeats_a_phrase_is_read_in_one_pass(self):
        phrase = "coverage threshold for "
        started = time.monotonic()
        self.assertEqual(count_summaries(phrase * 40_000)["found"], 0)
        self.assertLess(time.monotonic() - started, 5)
        saved = count_summaries(f"{self.JEST}{phrase * 3}lines (80%) not met: 10%")
        self.assertTrue(saved["summaries"][0]["coverage_missed"])

    def test_a_malformed_field_gives_nothing(self):
        good = {"runner": "pytest", "counts": {"passed": 1}}
        self.assertEqual(counted_outcome("pytest", {"found": 1, "summaries": [good]}), "passed")
        # A later version can save a runner or a key that this one does not know.
        newer = {"found": 2, "summaries": [{"runner": "new", "counts": "?"}, {**good, "new": 1}], "new": 1}
        self.assertEqual(counted_outcome("pytest", newer), "passed")
        # An unread line of this runner can be a failure. A line of another runner says nothing about it.
        unread = {"found": 2, "summaries": [good, {"runner": "pytest", "unparsed": True}]}
        self.assertIsNone(counted_outcome("pytest", unread))
        self.assertIsNone(counted_outcome("pytest", count_summaries("Tests:       40 passed, 40 total")))
        for saved in (
            None, [], {}, "text", {"summaries": [good]}, {"found": True, "summaries": [good]},
            {"found": 2, "summaries": [good]}, {"found": 1, "summaries": good}, {"found": 1, "summaries": ["x"]},
            *({"found": 1, "summaries": [entry]} for entry in (
                {"runner": "pytest"}, {**good, "unparsed": True}, {**good, "counts": {"passed": "1"}},
                {**good, "counts": {"passed": True}}, {**good, "counts": {"passed": -1}}, {**good, "counts": []},
                {**good, "counts": {"passed": 10**15}},
            )),
        ):
            with self.subTest(saved=saved):
                self.assertIsNone(counted_outcome("pytest", saved))
        for runner, entry in [
            ("unittest", {"result": "OK", "counts": {}}), ("unittest", {"result": ["OK"], "counts": {"ran": 1}}),
            ("unittest", {"counts": {"ran": 1}}), ("jest", {"line": "Tests", "counts": {"passed": 1}}),
        ]:
            with self.subTest(runner=runner, entry=entry):
                self.assertIsNone(counted_outcome(runner, {"found": 1, "summaries": [{"runner": runner, **entry}]}))
        lines = [{"runner": "jest", "line": name, "counts": {"passed": 1}} for name in ("Test Suites", "Tests")]
        self.assertIsNone(counted_outcome("jest", {"found": 2, "summaries": lines}))


if __name__ == "__main__":
    unittest.main()
