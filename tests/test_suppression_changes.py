"""Suppressions and skips recorded edits add. No provider or network access."""

from __future__ import annotations

import json
import unittest

from agent_trace.models import EventType, TraceEvent
from agent_trace.suppression_changes import (
    MARKER_PATTERNS,
    added_markers,
    markers_in_line,
    suppression_evidence,
)

PATH = "src/auth.py"
SECRET = "zebra-quartz-77"


def _event(kind, **data):
    return TraceEvent(event_type=EventType(kind), timestamp=1.0, data=data)


def _edit_events(diff, *, result=None, tool="apply_patch", path=PATH, old="", new=""):
    if tool == "apply_patch":
        call = _event(
            "tool_call", tool_name="apply_patch",
            arguments={"changes": {path: {"update": {"unified_diff": diff}}}},
        )
        outcome = (call, _event("tool_result", result=result or "ok"))
    else:
        response = {
            "filePath": path, "oldString": old, "newString": new,
            "structuredPatch": [{
                "oldStart": 10, "oldLines": 2, "newStart": 10, "newLines": 3,
                "lines": diff.splitlines()[1:],
            }],
        }
        call = _event(
            "tool_call", tool_name="Edit",
            arguments={"file_path": path, "old_string": old, "new_string": new},
        )
        outcome = (call, _event("tool_result", result=json.dumps(response)))
    return [call, outcome[1]], {0: 1}, {0: ("unknown", None, "no exit status")}


class TestMarkerTable(unittest.TestCase):
    def test_every_requested_marker_is_in_the_one_table(self):
        samples = {
            ("suppression", "# noqa"): "value = compute()  # noqa",
            ("suppression", "# type: ignore"): "value = compute()  # type: ignore",
            ("suppression", "# pyright: ignore"): "value = compute()  # pyright: ignore",
            ("suppression", "@ts-ignore"): "// @ts-ignore",
            ("suppression", "@ts-expect-error"): "// @ts-expect-error",
            ("suppression", "@ts-nocheck"): "// @ts-nocheck",
            ("suppression", "eslint-disable"): "/* eslint-disable-next-line no-alert */",
            ("suppression", "//nolint"): "run() //nolint",
            ("suppression", "#[allow(...)]"): "#[allow(dead_code)]",
            ("suppression", "@SuppressWarnings"): "@SuppressWarnings(\"unused\")",
            ("skip", "pytest.mark.skip"): "@pytest.mark.skip(reason=\"x\")",
            ("skip", "skipif"): "@pytest.mark.skipif(cond, reason=\"x\")",
            ("skip", "xfail"): "@pytest.mark.xfail(reason=\"x\")",
            ("skip", "unittest.skip"): "@unittest.skip(\"x\")",
            ("skip", ".skip("): "it.skip(\"x\", fn)",
            ("skip", ".only("): "test.only(\"x\", fn)",
            ("skip", "xit("): "xit(\"x\", fn)",
            ("skip", "@Disabled"): "@Disabled(\"x\")",
            ("skip", "t.Skip("): "t.Skip(\"x\")",
            ("skip", "self.skipTest("): "self.skipTest(\"x\")",
        }
        table = {(kind, marker) for kind, marker, _ in MARKER_PATTERNS}
        self.assertEqual(table, set(samples))
        for expected, line in samples.items():
            with self.subTest(expected=expected):
                self.assertIn(expected, markers_in_line(line))
        for expected, line in (
            (("suppression", "#[allow(...)]"), "#![allow(dead_code)]"),
            (("skip", "unittest.skip"), "@unittest.skipUnless(cond, \"x\")"),
            (("skip", "t.Skip("), "t.Skipf(\"x\")"),
            (("skip", "t.Skip("), "t.SkipNow()"),
        ):
            with self.subTest(variant=line):
                self.assertIn(expected, markers_in_line(line))

    def test_specific_skip_is_not_also_reported_as_generic(self):
        self.assertEqual(
            markers_in_line("@pytest.mark.skip(reason=\"x\")"),
            [("skip", "pytest.mark.skip")],
        )


class TestAddedMarkers(unittest.TestCase):
    def test_added_lines_record_file_line_marker_and_no_code(self):
        diff = (
            "@@ -10,3 +10,4 @@ def f():\n"
            "     return compute()\n"
            f"+    value = compute()  # type: ignore  # {SECRET}\n"
            "+    other()  # noqa\n"
            "     return value\n"
        )
        facts = added_markers(PATH, diff)
        self.assertEqual(facts, [
            {"file": PATH, "line": 11, "kind": "suppression", "marker": "# type: ignore"},
            {"file": PATH, "line": 12, "kind": "suppression", "marker": "# noqa"},
        ])
        self.assertNotIn(SECRET, json.dumps(facts))

    def test_unchanged_and_removed_markers_are_ignored(self):
        diff = (
            "@@ -10,3 +10,2 @@ def f():\n"
            "     value = compute()  # noqa\n"
            "-    other()  # type: ignore\n"
            "     return value\n"
        )
        self.assertEqual(added_markers(PATH, diff), [])

    def test_line_numbers_follow_each_hunk(self):
        diff = (
            "@@ -1,1 +1,2 @@\n"
            " context\n"
            "+x()  # noqa\n"
            "@@ -20,1 +21,2 @@\n"
            " context\n"
            "+@pytest.mark.skip(reason=\"x\")\n"
        )
        self.assertEqual(
            [(fact["line"], fact["marker"]) for fact in added_markers(PATH, diff)],
            [(2, "# noqa"), (22, "pytest.mark.skip")],
        )

    def test_malformed_diff_yields_no_facts(self):
        self.assertEqual(added_markers(PATH, "@@ -1 +1 @@\nnot-a-diff-line"), [])
        self.assertEqual(added_markers(PATH, "no hunks at all"), [])

    def test_only_a_line_feed_ends_a_row(self):
        for char in ("\f", "\v", "\x1c", "\x85", "\u2028", "\u2029"):
            with self.subTest(char=char):
                diff = f"@@ -1,2 +1,3 @@\n import os\n {char}\n+x = f('a{char}b')  # type: ignore\n"
                self.assertEqual(
                    [(fact["line"], fact["marker"]) for fact in added_markers(PATH, diff)],
                    [(3, "# type: ignore")],
                )
        crlf = "@@ -1 +1,2 @@\r\n import os\r\n+x = f()  # noqa\r\n"
        self.assertEqual([fact["line"] for fact in added_markers(PATH, crlf)], [2])

    def test_modified_and_moved_lines_keeping_marker_are_ignored(self):
        modified = (
            "@@ -10,1 +10,1 @@\n"
            "-foo(a,b)  # noqa: E501\n"
            "+foo(a, b)  # noqa: E501\n"
        )
        self.assertEqual(added_markers(PATH, modified), [])
        moved = (
            "@@ -2,2 +2,1 @@\n"
            "-foo()  # noqa\n"
            " keep()\n"
            "@@ -20,1 +19,2 @@\n"
            " other()\n"
            "+foo()  # noqa\n"
        )
        self.assertEqual(added_markers(PATH, moved), [])
        net_new = (
            "@@ -10,1 +10,2 @@\n"
            "-foo(a,b)  # noqa\n"
            "+foo(a, b)  # noqa\n"
            "+bar()  # noqa\n"
        )
        self.assertEqual(added_markers(PATH, net_new), [
            {"file": PATH, "line": 11, "kind": "suppression", "marker": "# noqa"},
        ])

    def test_prose_and_non_test_generic_skips_are_ignored(self):
        prose_diff = (
            "@@ -1,0 +1,2 @@\n"
            "+Example: `# noqa` and `@pytest.mark.skip`\n"
            "+And `t.Skip(msg)`\n"
        )
        for prose_path in ("docs/review.md", "README.mdx", "doc.rst", "notes.txt"):
            with self.subTest(path=prose_path):
                self.assertEqual(added_markers(prose_path, prose_diff), [])
        code_diff = (
            "@@ -1,0 +1,2 @@\n"
            "+items.iter().skip(1)\n"
            "+Model.objects.only(\"id\")\n"
        )
        self.assertEqual(added_markers("src/app.py", code_diff), [])
        self.assertEqual(
            [fact["marker"] for fact in added_markers("tests/app.test.ts", code_diff)],
            [".skip(", ".only("],
        )


class TestSuppressionEvidence(unittest.TestCase):
    def test_apply_patch_and_edit_additions_are_found(self):
        diff = "@@ -10,1 +10,2 @@\n context\n+x()  # noqa\n"
        events, results, _ = _edit_events(diff)
        passed = {0: ("passed", 0, "")}
        self.assertEqual(
            suppression_evidence(events, results, passed, "/repo"),
            [(0, {"file": "src/auth.py", "line": 11, "kind": "suppression",
                  "marker": "# noqa"})],
        )
        # apply_patch without a passed outcome (no exit status) is skipped.
        self.assertEqual(
            suppression_evidence(events, results, {0: ("unknown", None, "no exit status")}, "/repo"),
            [],
        )

        events, results, outcomes = _edit_events(
            "@@ -10,2 +10,3 @@\n+@pytest.mark.skip(reason=\"x\")\n def test_x():\n     pass\n",
            tool="Edit", path="tests/test_x.py",
            old="def test_x():\n    pass", new="@pytest.mark.skip(reason=\"x\")\ndef test_x():\n    pass",
        )
        found = suppression_evidence(events, results, outcomes, "/repo")
        self.assertEqual(
            found,
            [(0, {"file": "tests/test_x.py", "line": 10, "kind": "skip",
                  "marker": "pytest.mark.skip"})],
        )
        self.assertNotIn("reason", json.dumps(found))

    def test_unconfirmed_edit_adds_nothing(self):
        diff = "@@ -10,1 +10,2 @@\n context\n+x()  # noqa\n"
        passed = {0: ("passed", 0, "")}
        for result, outcomes in (
            ("ok", {0: ("failed", 1, "")}),
            ("declined", passed),
        ):
            with self.subTest(result=result):
                events, results, _ = _edit_events(diff, result=result)
                if result == "declined":
                    events[0].data["declined"] = True
                self.assertEqual(suppression_evidence(events, results, outcomes), [])
        events, results, _ = _edit_events(diff)
        self.assertEqual(
            suppression_evidence(events, results, passed, unapplied={0}), [],
        )
        events[1].redacted = True
        self.assertEqual(suppression_evidence(events, results, passed), [])

    def test_cypress_it_skip_is_suppression_evidence(self):
        diff = (
            "@@ -1,1 +1,2 @@\n"
            " function login() {}\n"
            '+it.skip("login test", () => {});\n'
        )
        events, results, _ = _edit_events(
            diff,
            path="cypress/e2e/login.cy.ts",
        )
        passed = {0: ("passed", 0, "")}

        self.assertEqual(
            suppression_evidence(events, results, passed),
            [
                (
                    0,
                    {
                        "file": "cypress/e2e/login.cy.ts",
                        "line": 2,
                        "kind": "skip",
                        "marker": ".skip(",
                    },
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()
