"""Tests for comparing a coverage report with the changed source files."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace import coverage_report
from agent_trace.coverage_report import (
    CoverageFormatError,
    CoverageReport,
    FileCoverage,
    apply_coverage,
    compare_coverage,
    coverage_cell,
    coverage_lines,
    is_source_path,
    parse_coverage,
    read_coverage,
)
from agent_trace.reviewability import Finding


def _coverage_py(files: dict[str, tuple[list[int], list[int]]]) -> bytes:
    return json.dumps({
        "meta": {"version": "7.6.1"},
        "files": {
            path: {"executed_lines": ran, "missing_lines": missed}
            for path, (ran, missed) in files.items()
        },
        "totals": {},
    }).encode()


def _report(files: dict[str, FileCoverage], fmt: str = "lcov") -> CoverageReport:
    return CoverageReport("lcov.info", "read", "", fmt, 100.0, files)


def _validation(status: str = "present") -> Finding:
    return Finding("validation", status, "high", "shell tool calls", "Last run: pytest passed.",
                   {"runs": []})


class TestParseCoverage(unittest.TestCase):
    def test_coverage_py_json(self):
        raw = _coverage_py({"src/a.py": ([], [1, 2]), "src/b.py": ([1, 3], [2])})
        self.assertEqual(parse_coverage(raw), ("coverage.py", {
            "src/a.py": FileCoverage(2, 0), "src/b.py": FileCoverage(3, 2),
        }))
        summary_only = json.dumps({"meta": {}, "files": {"a.py": {
            "summary": {"num_statements": 4, "covered_lines": 0}}}}).encode()
        self.assertEqual(parse_coverage(summary_only)[1], {"a.py": FileCoverage(4, 0)})

    def test_istanbul_json(self):
        raw = json.dumps({
            "/repo/src/x.ts": {"path": "/repo/src/x.ts", "s": {"0": 0, "1": 0}},
            "/repo/src/y.ts": {"path": "/repo/src/y.ts", "s": {"0": 3, "1": 0}},
        }).encode()
        self.assertEqual(parse_coverage(raw), ("istanbul", {
            "/repo/src/x.ts": FileCoverage(2, 0), "/repo/src/y.ts": FileCoverage(2, 1),
        }))

    def test_lcov_merges_repeated_records(self):
        raw = (b"TN:\nSF:src/a.py\nDA:1,0\nDA:2,0\nend_of_record\n"
               b"SF:src\\a.py\nDA:1,4\nend_of_record\n"
               b"SF:./src/b.py\nLF:3\nLH:0\nend_of_record\n")
        self.assertEqual(parse_coverage(raw), ("lcov", {
            "src/a.py": FileCoverage(2, 1), "src/b.py": FileCoverage(3, 0),
        }))

    def test_cobertura_reads_class_lines_only(self):
        raw = b"""<?xml version="1.0"?>
<coverage line-rate="0"><packages><package><classes>
  <class filename="src/a.py"><methods><method><lines><line number="9" hits="7"/></lines>
  </method></methods><lines><line number="1" hits="0"/><line number="2" hits="0"/></lines></class>
  <class filename="src/a.py"><lines><line number="2" hits="0"/></lines></class>
  <class filename="src/b.py"><lines><line number="1" hits="2"/></lines></class>
</classes></package></packages></coverage>"""
        self.assertEqual(parse_coverage(raw), ("cobertura", {
            "src/a.py": FileCoverage(2, 0), "src/b.py": FileCoverage(1, 1),
        }))

    def test_go_profile_dedupes_merged_blocks(self):
        raw = (b"mode: set\n"
               b"example.com/m/pkg/a.go:1.1,2.2 3 0\n"
               b"example.com/m/pkg/a.go:1.1,2.2 3 1\n"
               b"example.com/m/pkg/a.go:4.1,5.2 1 0\n"
               b"example.com/m/pkg/b.go:1.1,2.2 2 0\n")
        self.assertEqual(parse_coverage(raw), ("go", {
            "example.com/m/pkg/a.go": FileCoverage(4, 3),
            "example.com/m/pkg/b.go": FileCoverage(2, 0),
        }))

    def test_refuses_what_it_cannot_read(self):
        cases = {
            "not UTF-8": b"\xff\xfe\x00SF:",
            "not valid JSON": b"{nope",
            "not a coverage.py or Istanbul JSON report": b'{"total": {"lines": {}}}',
            "not well-formed XML": b"<coverage><class>",
            "not a Cobertura XML report": b"<html></html>",
            "entity declarations": b'<!DOCTYPE c [<!ENTITY a "aaaa">]><coverage>&a;</coverage>',
            "malformed DA record at line 2": b"SF:a.py\nDA:x,1\nend_of_record\n",
            "malformed cover profile line 2": b"mode: set\na.go:1.1 1\n",
            "a coverage.py file entry has no line counts": b'{"meta": {}, "files": {"a.py": {}}}',
            "LCOV, Cobertura XML or Go": b"hello",
        }
        for reason, raw in cases.items():
            with self.subTest(reason=reason):
                with self.assertRaises(CoverageFormatError) as caught:
                    parse_coverage(raw)
                self.assertIn(reason, str(caught.exception))


class TestReadCoverage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_states(self):
        good = self.dir / "coverage.json"
        good.write_bytes(_coverage_py({"a.py": ([1], [])}))
        report = read_coverage(str(good))
        self.assertEqual((report.name, report.state, report.format), ("coverage.json", "read", "coverage.py"))
        self.assertEqual(report.mtime, os.stat(good).st_mtime)

        missing = read_coverage(str(self.dir / "nope" / "lcov.info"))
        self.assertEqual((missing.name, missing.state, missing.reason),
                         ("lcov.info", "missing", "file not found"))
        self.assertEqual(read_coverage(str(self.dir)).reason, "not a regular file")
        self.assertEqual(read_coverage("bad\x00name").state, "unreadable")
        bad = self.dir / "cov.xml"
        bad.write_text("<coverage>")
        self.assertEqual((read_coverage(str(bad)).state, read_coverage(str(bad)).reason),
                         ("unreadable", "not well-formed XML"))
        with patch.object(coverage_report, "MAX_BYTES", 4):
            self.assertEqual(read_coverage(str(good)).state, "unreadable")


class TestSourcePaths(unittest.TestCase):
    def test_source_and_test_files(self):
        for path in ("src/a.py", "pkg/server.go", "lib/x.ts", "app/Main.java"):
            self.assertTrue(is_source_path(path), path)
        for path in ("tests/test_a.py", "src/a_test.go", "web/x.test.ts", "web/__tests__/x.js",
                     "src/FooTest.java", "README.md", "types/x.d.ts", "conftest.py",
                     "Makefile", "pkg/testdata/a.go"):
            self.assertFalse(is_source_path(path), path)


class TestCompareCoverage(unittest.TestCase):
    def test_classifies_each_changed_source_file(self):
        report = _report({
            "src/zero.py": FileCoverage(3, 0),
            "src/ran.py": FileCoverage(3, 1),
            "src/empty.py": FileCoverage(0, 0),
            "/ci/build/src/abs.py": FileCoverage(2, 0),
        })
        changed = ["src/zero.py", "src/ran.py", "src/empty.py", "src/abs.py", "src/gone.py",
                   "tests/test_zero.py", "README.md"]
        facts = compare_coverage(report, changed, changed_from="pr")
        self.assertEqual(facts["state"], "compared")
        self.assertEqual(facts["changed_from"], "pr")
        self.assertEqual(facts["source_files"], 5)
        self.assertEqual(facts["zero"], ["src/abs.py", "src/zero.py"])
        self.assertEqual((facts["zero_count"], facts["covered"], facts["no_statements"]), (2, 1, 1))
        self.assertEqual(facts["unknown"], [{"path": "src/gone.py", "reason": "not_in_report"}])

    def test_absolute_paths_inside_the_checkout(self):
        report = _report({"/repo/src/a.py": FileCoverage(2, 0), "/repo/b/a.py": FileCoverage(2, 2)})
        relative = {"/repo/src/a.py": "src/a.py", "/repo/b/a.py": "b/a.py"}.get
        facts = compare_coverage(report, ["src/a.py", "b/a.py"], changed_from="pr",
                                 relative=lambda path: relative(path, ""))
        self.assertEqual((facts["zero"], facts["covered"]), (["src/a.py"], 1))

    def test_go_import_paths_match_by_suffix(self):
        report = _report({"example.com/m/pkg/a.go": FileCoverage(2, 0)}, "go")
        facts = compare_coverage(report, ["pkg/a.go"], changed_from="pr")
        self.assertEqual(facts["zero"], ["pkg/a.go"])

    def test_ambiguous_matches_are_unknown(self):
        # Two report entries end with the changed path.
        report = _report({"a/pkg/x.go": FileCoverage(1, 0), "b/pkg/x.go": FileCoverage(1, 0)})
        facts = compare_coverage(report, ["pkg/x.go"], changed_from="pr")
        self.assertEqual(facts["unknown"], [{"path": "pkg/x.go", "reason": "ambiguous"}])
        # Two changed paths end with one report entry.
        report = _report({"util.py": FileCoverage(1, 0)})
        facts = compare_coverage(report, ["a/util.py", "b/util.py"], changed_from="pr")
        self.assertEqual(facts["zero_count"], 0)
        self.assertEqual([item["reason"] for item in facts["unknown"]], ["ambiguous", "ambiguous"])
        # An exact entry wins over a suffix one.
        facts = compare_coverage(report, ["util.py", "b/util.py"], changed_from="pr")
        self.assertEqual(facts["zero"], ["util.py"])
        self.assertEqual(facts["unknown"], [{"path": "b/util.py", "reason": "ambiguous"}])

    def test_unknown_states(self):
        report = _report({"src/a.py": FileCoverage(1, 0)})
        stale = compare_coverage(report, ["src/a.py"], changed_from="sessions", newer=["src/a.py"])
        self.assertEqual((stale["state"], stale["zero_count"], stale["newer"]),
                         ("stale", 0, ["src/a.py"]))
        self.assertEqual(stale["unknown"], [{"path": "src/a.py", "reason": "stale"}])
        unknown = compare_coverage(report, None, changed_from=None)
        self.assertEqual((unknown["state"], unknown["changed_from"], unknown["source_files"]),
                         ("changed_files_unknown", None, 0))
        missing = compare_coverage(CoverageReport("c.json", "missing", "file not found"),
                                   ["src/a.py"], changed_from="pr")
        self.assertEqual((missing["state"], missing["reason"], missing["unknown_count"]),
                         ("missing", "file not found", 1))

    def test_lists_are_capped(self):
        files = {f"src/m{i}.py": FileCoverage(1, 0) for i in range(60)}
        facts = compare_coverage(_report(files), list(files), changed_from="pr")
        self.assertEqual((len(facts["zero"]), facts["zero_count"]), (50, 60))


class TestApplyCoverage(unittest.TestCase):
    def test_zero_coverage_makes_present_partial(self):
        facts = compare_coverage(_report({"src/a.py": FileCoverage(2, 0)}), ["src/a.py"],
                                 changed_from="pr")
        finding = apply_coverage(_validation(), facts)
        self.assertEqual(finding.status, "partial")
        self.assertEqual(finding.source, "shell tool calls; coverage report")
        self.assertEqual(finding.detail, "Last run: pytest passed. The coverage report lcov.info "
                                         "shows zero executed lines in 1 of 1 changed source file.")
        self.assertEqual(finding.facts["coverage"], facts)
        self.assertEqual(finding.facts["runs"], [])
        self.assertEqual(apply_coverage(_validation("missing"), facts).status, "missing")

    def test_unknown_coverage_keeps_the_status(self):
        report = _report({"src/a.py": FileCoverage(2, 2)})
        cases = {
            "The coverage report lcov.info shows no changed source file with zero executed lines.":
                compare_coverage(report, ["src/a.py"], changed_from="pr"),
            "Coverage of 1 of 1 changed source file is unknown.":
                compare_coverage(report, ["src/b.py"], changed_from="pr"),
            "The coverage report lcov.info is older than a change to 1 changed file, so coverage is unknown.":
                compare_coverage(report, ["src/a.py"], changed_from="pr", newer=["src/a.py"]),
            "The changed files are not known, so the coverage report was not compared.":
                compare_coverage(report, None, changed_from=None),
            "No changed file is a source file, so the coverage report was not compared.":
                compare_coverage(report, ["README.md"], changed_from="pr"),
            "The coverage report c.xml could not be read (not well-formed XML), so coverage is unknown.":
                compare_coverage(CoverageReport("c.xml", "unreadable", "not well-formed XML"),
                                 ["src/a.py"], changed_from="pr"),
        }
        for sentence, facts in cases.items():
            with self.subTest(sentence=sentence):
                finding = apply_coverage(_validation(), facts)
                self.assertEqual(finding.status, "present")
                self.assertEqual(finding.detail, f"Last run: pytest passed. {sentence}")


class TestRendering(unittest.TestCase):
    def test_lines_and_cell(self):
        files = {f"src/m{i}.py": FileCoverage(1, 0) for i in range(7)}
        files["src/\x1b[2Jbad.py"] = FileCoverage(1, 0)
        changed = [*files, "src/gone.py"]
        facts = {"coverage": compare_coverage(_report(files), changed, changed_from="pr")}
        lines = coverage_lines(facts, preview=2)
        self.assertEqual(lines[0], "Coverage: lcov report, 9 changed source files: 8 zero, "
                                   "0 covered, 0 no statements, 1 unknown")
        self.assertEqual(lines[1], "Zero executed lines: src/\\x1b[2Jbad.py, src/m0.py (+6 more)")
        self.assertEqual(lines[2], "Coverage unknown: src/gone.py (not in report)")
        self.assertNotIn("\x1b", "".join(lines))
        cell = coverage_cell(facts, lambda path: f"<{path}>", preview=2)
        self.assertEqual(cell, " Zero executed lines (8 of 9): <src/\x1b[2Jbad.py>, <src/m0.py> +6 more"
                               " Coverage unknown (1 of 9): <src/gone.py> (not in report)")

    def test_other_states_show_one_line(self):
        facts = {"coverage": compare_coverage(CoverageReport("c.json", "missing", "file not found"),
                                              ["src/a.py"], changed_from="pr")}
        self.assertEqual(coverage_lines(facts), ["Coverage: missing (file not found)"])
        self.assertEqual(coverage_cell(facts, str), "")
        self.assertEqual(coverage_lines({}), [])


if __name__ == "__main__":
    unittest.main()
