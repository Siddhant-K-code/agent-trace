"""Review evidence for named test runs, independent of the pass/fail gate."""

import io
import json

try:
    import _no_telemetry  # noqa: F401
    from test_reviewability import _Builder, _StoreCase
except ImportError:
    from tests import _no_telemetry  # noqa: F401
    from tests.test_reviewability import _Builder, _StoreCase

from agent_trace.reviewability import format_text, render_markdown
from agent_trace.review_gate import build_change_record


class TestTransitions(_StoreCase):
    def test_counts_and_private_output(self):
        b = _Builder(self.store, "named0000001")
        b.tool("Edit", file_path="tests/test_x.py")
        b.tool("Bash", command="pytest -v", result=(
            "test_x.py::test_repaired FAILED [ 10%]\n"
            "test_x.py::test_regressed PASSED\ntest_x.py::test_same PASSED\n"
            "FAILED test_x.py::test_absent - private diagnostic\nexit_code: 1"))
        b.tool("Edit", file_path="src/x.py")
        b.tool("Bash", command="pytest -rA", result=(
            "PASSED test_x.py::test_repaired\nFAILED test_x.py::test_regressed - private diagnostic\n"
            "PASSED test_x.py::test_same\nPASSED test_x.py::test_added\nexit_code: 1"))
        report = self.report(b.save())
        finding = self.finding(report, "validation")
        fact, = finding.facts["transitions"]
        self.assertEqual(finding.status, "partial")
        for group, suffix in (("fixed", "repaired"), ("broken", "regressed"),
                              ("still_passing", "same"), ("new", "added"), ("not_rerun", "absent")):
            self.assertEqual(fact[group], ["test_x.py::test_" + suffix])
        record = build_change_record(report, [], change=None)
        self.assertEqual(record["evidence"]["testing"]["facts"]["transitions"], [fact])
        self.assertNotIn("private diagnostic", json.dumps(record))
        out = io.StringIO()
        format_text(report, out)
        for text in (out.getvalue(), render_markdown(report)):
            self.assertIn("1 fixed", text)
            self.assertNotIn("test_repaired", text)

    def test_partial_rerun_does_not_count_as_final_proof_or_missing(self):
        b = _Builder(self.store, "named0000004")
        b.tool("Bash", command="pytest", result="FAILED test_x.py::test_one")
        b.tool("Bash", command="pytest", result="PASSED test_x.py::test_one")
        b.tool("Bash", command="pytest", result="PASSED test_x.py::test_two")
        fact, = self.finding(self.report(b.save()), "validation").facts["transitions"]
        self.assertEqual(fact["fixed"], [])
        self.assertEqual(fact["not_rerun"], [])
        self.assertEqual(fact["new"], ["test_x.py::test_two"])

    def test_no_baseline_after_edit(self):
        b = _Builder(self.store, "named0000002")
        b.tool("Edit", file_path="main.go")
        b.tool("Bash", command="go test -v", result="--- PASS: TestA (0.01s)")
        fact, = self.finding(self.report(b.save()), "validation").facts["transitions"]
        self.assertEqual(fact["state"], "no_baseline")
        self.assertNotIn("new", fact)

    def test_runners_and_sessions_do_not_mix(self):
        ids = []
        for num, command, fail, ok in (
            (1, "go test -v", "--- FAIL: TestA (0.01s)", "--- PASS: TestA (0.02s)"),
            (2, "jest", "✕ checks input (21 ms)", "✓ checks input (2 ms)"),
            (3, "vitest", "× checks input 12ms", "✓ checks input 1ms"),
            (4, "pytest", '<testsuite><testcase name="a"><failure/></testcase></testsuite>',
             '<testsuite><testcase name="a"/></testsuite>'),
        ):
            b = _Builder(self.store, f"runner{num:06d}")
            b.tool("Bash", command=command, result=fail)
            b.tool("Edit", file_path="main.go")
            b.tool("Bash", command=command, result=ok)
            ids.append(b.save())
        facts = self.finding(self.report(*ids), "validation").facts["transitions"]
        self.assertEqual([f["fixed"] for f in facts],
                         [["TestA"], ["checks input"], ["checks input"], ["a"]])

    def test_vitest_nested_suites_do_not_inflate_still_passing(self):
        output = (
            " ✓ orbit.test.mjs (2 tests) 908ms\n"
            "   ✓ orbit (2)\n"
            "     ✓ arc (2)\n"
            "       ✓ west (2) 454ms\n"
            "       ✓ east 452ms\n"
        )
        b = _Builder(self.store, "vitest000001")
        b.tool("Bash", command="vitest run", result=output)
        b.tool("Edit", file_path="orbit.mjs")
        b.tool("Bash", command="vitest run", result=output)
        fact, = self.finding(self.report(b.save()), "validation").facts["transitions"]
        self.assertEqual(fact["still_passing"], ["east", "west (2)"])

    def test_vitest_keeps_numeric_suffixes_on_sibling_and_final_tests(self):
        from agent_trace.test_transitions import outcomes
        output = "   \x1b[32m✓\x1b[0m west (2)\n   × east (3)"
        self.assertEqual(outcomes("vitest", output), {"west (2)": True, "east (3)": False})

    def test_vitest_keeps_a_count_name_before_a_failed_suite(self):
        from agent_trace.test_transitions import outcomes
        for duration in ("", " 1200ms"):
            tree = (
                " ❯ a.test.mjs (3 tests | 1 failed) 12ms\n"
                "   ✓ west (2) 1ms\n"
                f"   ❯ arc (2){duration}\n"
                "     × east 2ms\n"
                "     ✓ north 1ms\n"
            )
            self.assertEqual(outcomes("vitest", tree),
                             {"west (2)": True, "east": False, "north": True}, tree)
        for marker in ("↓", "□"):
            tree = f"   ✓ west (2) 1ms\n   ✓ arc (1)\n     {marker} east\n"
            self.assertEqual(outcomes("vitest", tree), {"west (2)": True}, tree)

    def test_vitest_verbose_annotations_do_not_hide_tests(self):
        from agent_trace.test_transitions import compare, outcomes
        output = (
            " × a.test.mjs:9 > breaks (3) 2ms\n"
            "   → expected 1 to be 2\n"
            "\n"
            "   ❯ a.test.mjs:10:5 notice\n"
            "     ↳ saved a screenshot\n"
            "\n"
            " ✓ a.test.mjs:12 > plain 1ms\n"
            " ✓ a.test.mjs:14 > handles (2) 1ms\n"
            "   ❯ a.test.mjs:15:5 notice\n"
            "     ↳ saved a screenshot\n"
        )
        final = outcomes("vitest", output)
        self.assertEqual(final, {"a.test.mjs:9 > breaks (3)": False,
                                 "a.test.mjs:12 > plain": True,
                                 "a.test.mjs:14 > handles (2)": True})
        baseline = {"a.test.mjs:9 > breaks (3)": True}
        fact = compare("session", "vitest", baseline, final, set())
        self.assertEqual(fact["broken"], ["a.test.mjs:9 > breaks (3)"])

    def test_vitest_suite_counts_durations_and_detail_lines(self):
        from agent_trace.test_transitions import outcomes
        output = (
            "   ✓ big (12) 1200ms\n"
            "     × west (2) 3ms\n"
            "       → expected 1 to be 2\n"
            "     ✓ east 1ms\n"
        )
        self.assertEqual(outcomes("vitest", output), {"west (2)": False, "east": True})
        jest = "  ✓ west (2) (5 ms)\n  nested\n    ✓ east (3 ms)\n"
        self.assertEqual(outcomes("jest", jest), {"west (2)": True, "east": True})

    def test_missing_output_does_not_fall_back_to_an_intermediate_run(self):
        b = _Builder(self.store, "named0000003")
        b.tool("Bash", command="pytest", result="FAILED test_x.py::test_one")
        b.tool("Bash", command="pytest", result="PASSED test_x.py::test_one")
        b.tool("Bash", command="pytest", result="PASSED test_x.py::test_one\n...")
        fact, = self.finding(self.report(b.save()), "validation").facts["transitions"]
        self.assertEqual(fact["state"], "no_rerun")

    def test_no_guess_from_duplicate_or_incomplete_results(self):
        from agent_trace.test_transitions import outcomes
        for runner, text in (
            ("jest", "✓ name\n× name"),
            ("go test", "--- PASS: TestOne (0.1s)\n--- FAIL: TestOne (0.2s)"),
            ("pytest", "PASSED test_x.py::test_one\nFAILED test_x.py::test_one"),
            ("vitest", "✓ example.test.ts (5 tests) 10ms"),
            ("pytest", "<testsuite><testcase name='x'>"),
            ("pytest", "15 passed in 0.06s"),
        ):
            self.assertEqual(outcomes(runner, text), {})

    def test_recorded_report_only_when_uniquely_attributable(self):
        for suffix, paths in (("unique", ("before.xml", "after.xml")),
                              ("reused", ("both.xml", "both.xml"))):
            b = _Builder(self.store, "report" + suffix)
            for i, path in enumerate(paths):
                b.tool("Bash", command="pytest --junitxml=" + path, result="exit_code: 0")
                child = "" if i else "<failure>do not publish</failure>"
                b.tool("Read", file_path=path, result=(
                    f'<testsuite><testcase name="test_xml">{child}</testcase></testsuite>'))
                b.tool("Edit", file_path="src/change.py")
            fact, = self.finding(self.report(b.save()), "validation").facts["transitions"]
            if suffix == "unique":
                self.assertEqual(fact["fixed"], ["test_xml"])
            else:
                self.assertEqual(fact["state"], "no_baseline")

    def test_pytest_setup_and_teardown_errors_override_pass(self):
        for n, result in enumerate((
            "test_x.py::test_a ERROR [100%]",
            "test_x.py::test_a PASSED\ntest_x.py::test_a ERROR",
            "ERROR test_x.py::test_a - private error",
            "test_x.py::test_a PASSED\nERROR test_x.py::test_a - private error\nPASSED test_x.py::test_a",
        )):
            with self.subTest(n=n):
                b = _Builder(self.store, f"error{n:07d}")
                b.tool("Bash", command="pytest -v", result="test_x.py::test_a PASSED")
                b.tool("Edit", file_path="x.py")
                b.tool("Bash", command="pytest -rA", result=result + "\nexit_code: 1")
                fact, = self.finding(self.report(b.save()), "validation").facts["transitions"]
                self.assertEqual(fact["broken"], ["test_x.py::test_a"])

    def test_other_report_writers_invalidate_earlier_report(self):
        for n, command in enumerate((
            "pytest --junitxml=r.xml; echo done",
            "pytest --junitxml=r.xml --junit-xml=other.xml",
            "pytest --junitxml=other.xml; pytest --junitxml=r.xml",
        )):
            with self.subTest(n=n):
                b = _Builder(self.store, f"reuse{n:07d}")
                b.tool("Bash", command="pytest --junitxml=r.xml", result="exit_code: 1")
                b.tool("Edit", file_path="x.py")
                b.tool("Bash", command=command, result="exit_code: 0")
                b.tool("Read", file_path="r.xml", result='<testsuite><testcase name="a"/></testsuite>')
                fact, = self.finding(self.report(b.save()), "validation").facts["transitions"]
                self.assertEqual(fact["state"], "no_baseline")

    def test_incompatible_id_sources_do_not_invent_new_tests(self):
        xml = '<testsuite><testcase classname="test_x" name="test_a"/></testsuite>'
        verbose = "test_x.py::test_a PASSED"
        for n, pair in enumerate(((xml, verbose), (verbose, xml))):
            b = _Builder(self.store, f"mixed{n:07d}")
            for output in pair:
                b.tool("Bash", command="pytest -v", result=output)
            fact, = self.finding(self.report(b.save()), "validation").facts["transitions"]
            self.assertEqual(fact["state"], "no_rerun")

    def test_javascript_long_padding_and_time_suffix(self):
        from agent_trace.test_transitions import outcomes
        output = "✓ name" + " " * 1900 + "end (15 ms)"
        self.assertEqual(outcomes("jest", output), {})
        self.assertEqual(outcomes("vitest", "✓ checks 2 items 10ms"), {"checks 2 items": True})
