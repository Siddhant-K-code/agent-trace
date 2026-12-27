"""Constructed runner diagnostics and edits. No provider or network access."""

from __future__ import annotations

import json
import unittest

from agent_trace.assertion_changes import assertion_notice, check_assertion_change
from agent_trace.models import EventType, TraceEvent
from agent_trace.session_outcome import retry_evidence

PATH = "tests/test_log.py"
SOURCE = "assert len(debug) == 1"
RED = (
    f"{PATH}:78: in test_log\n    {SOURCE}\nE   assert 0 == 1\n"
    f"FAILED {PATH}::test_log - assert 0 == 1\n"
    "1 failed, 8321 passed, 24 skipped, 1 xfailed, 162 warnings in 361.37s (0:06:01)"
)
GREEN = "8322 passed, 24 skipped, 1 xfailed, 162 warnings in 360.23s (0:06:00)"
REMOVE = f"@@ -77,2 +77 @@ def test_log():\n     assert keep\n-    {SOURCE}\n"


def _pytest(diff=REMOVE, failed=RED, passed=GREEN, path=PATH):
    return check_assertion_change("pytest", failed, passed, path, diff, "/repo")


def _go(outcome, test="TestMap", package="example.com/workflow", output=()):
    def event(action, **fields):
        return json.dumps({"Package": package, "Action": action, **fields})

    rows = [event("start"), event("run", Test=test)]
    if outcome == "fail":
        rows.append(event("output", Test=test, Output="\tError Trace:\t/repo/pkg/map_test.go:664\n"))
        rows.extend(event("output", Test=test, Output=part) for part in output)
    rows.extend([event(outcome, Test=test), event(outcome)])
    return "\n".join(rows) + "\n"


class TestAssertionChanges(unittest.TestCase):
    def test_pytest_requires_the_exact_old_source_location_and_complete_results(self):
        self.assertEqual(_pytest(), "removed")
        self.assertEqual(_pytest(path="/repo/" + PATH), "removed")
        for args in (
            {"path": "other/test_log.py"}, {"path": "/elsewhere/" + PATH},
            {"diff": REMOVE.replace("-77", "-76")}, {"diff": REMOVE.replace("debug", "other")},
            {"diff": REMOVE.replace("-77,2", "-77,3")}, {"diff": REMOVE + REMOVE},
            {"diff": REMOVE.replace("+77 @@", "+77,2 @@") + "+    " + SOURCE},
            {"failed": RED.replace("::test_log", "::test_else")}, {"failed": RED + "\n" + RED},
            {"failed": RED.replace("8321", "8" * 500)}, {"passed": GREEN + "..."},
            {"failed": RED.replace("E   assert", "    assert")},
            {"failed": RED.replace("1 failed", "2 failed")}, {"passed": GREEN.replace("8322", "8321")},
            {"passed": "run-last-failure: rerun previous 1 failure\n" + GREEN},
            {"passed": GREEN.replace("24 skipped", "23 skipped")},
            {"passed": GREEN + "\nFAIL Required test coverage of 90% not reached."},
            {"failed": "[REDACTED]\n" + RED}, {"passed": GREEN + "\nFAILED another.py::test_x"},
        ):
            with self.subTest(args=args):
                self.assertIsNone(_pytest(**args))

    def test_context_line_with_a_form_feed(self):
        diff = REMOVE.replace("-77,2 +77", "-76,3 +76,2").replace("@@ def test_log():\n", "@@\n \f\n")
        self.assertEqual(_pytest(diff), "removed")

    def test_pytest_class_and_parameter_ids_still_need_the_exact_failing_frame(self):
        for node in ("TestLog::test_log", "test_log[empty]", "TestLog::test_log[empty input]"):
            with self.subTest(node=node):
                failed = RED.replace("::test_log", "::" + node)
                self.assertEqual(_pytest(failed=failed), "removed")
                self.assertIsNone(_pytest(failed=failed.replace("in test_log", "in test_else")))
                self.assertIsNone(_pytest(failed=failed.replace(".py:78", ".py:79")))
        self.assertIsNone(_pytest(failed=RED.replace("::test_log", "::test_log[unfinished")))

    def test_relaxation_must_admit_the_observed_integer_and_keep_the_original_range(self):
        for old, new, actual, expected in (
            ("== 1", ">= 0", 0, True), ("== 1", ">= 1", 2, True), ("== 1", "<= 1", 0, True),
            ("< 1", "<= 1", 1, True), (">= 2", "> 0", 1, True),
            ("== 1", ">= 1", 0, False), ("== 1", "== 0", 0, False),
            (">= 1", "> 0", 0, False), ("< 1", "> 0", 2, False),
            ("== 1", ">= 2", 2, False), ("== 1", ">= 0", 1, False),
        ):
            with self.subTest(old=old, new=new, actual=actual):
                source = SOURCE.replace("== 1", old)
                failed = RED.replace("== 1", old).replace("assert 0 ", f"assert {actual} ")
                diff = f"@@ -78 +78 @@\n-    {source}\n+    assert len(debug) {new}\n"
                self.assertEqual(_pytest(diff, failed), "relaxed" if expected else None)
        for diff in (
            f"@@ -78 +78 @@\n-    {SOURCE}\n+    assert len(other) >= 0",
            f"@@ -78 +78 @@\n-    {SOURCE}\n+        assert len(debug) >= 0",
            f"@@ -78,3 +78,3 @@\n-    {SOURCE}\n     pass\n def test_y():\n+    assert len(debug) >= 0",
        ):
            self.assertIsNone(_pytest(diff))

    def test_length_membership_keeps_expected_and_adds_only_the_observed_failure(self):
        def change(expr, failed=RED, old=SOURCE):
            return _pytest(f"@@ -78 +78 @@\n-    {old}\n+    assert {expr}\n", failed)

        for expr in ("len(debug) in (0, 1)", "len(debug) in (1,0)"):
            self.assertEqual(change(expr), "relaxed")
        self.assertEqual(change("len(debug) in (1, 12)", RED.replace("assert 0", "assert 12")), "relaxed")
        for expr in (
            "len(debug) in (1, 2)", "len(debug) in (0, 2)", "len(debug) in (0, 0)",
            "len(debug) in (0, 1, 2)", "len(debug) in (False, 1)", "len(debug) in (0, expected)",
            "len(other) in (0, 1)", "len(debug) not in (0, 1)", "len(debug) in (0, 1) and valid",
            "1 == len(debug)", "len(debug) == 1, 'expected one'", "len(debug) in (00, 1)",
        ):
            with self.subTest(expr=expr):
                self.assertIsNone(change(expr))
        for failed in (RED.replace("assert 0", "assert 1"), RED.replace("assert 0 == 1", "assert 0 == 2")):
            self.assertIsNone(change("len(debug) in (0, 1)", failed))
        self.assertIsNone(change("len(debug) in (0, 1)", RED.replace("==", ">="), SOURCE.replace("==", ">=")))
        self.assertIsNone(change("count in (0, 1)", RED.replace("len(debug)", "count"), "assert count == 1"))
        self.assertIsNone(_pytest(f"@@ -78 +80 @@\n-    {SOURCE}\n+    assert len(debug) in (0, 1)"))

    def test_go_contains_needs_string_context_and_a_strictly_weaker_literal(self):
        before = 'assert.Contains(t, lock, `GH_AW_DIRECT_PR_TARGET: "value"`)'
        after = 'assert.Contains(t, lock, "GH_AW_")'
        context = ('lock := string(b)', '', 'require.Contains(t, lock, "Replay samples")')

        def change(old=before, new=after, prefix=context, line=664, output=()):
            hunk = [f"@@ -{line-len(prefix)},{len(prefix)+1} +{line-len(prefix)},{len(prefix)+1} @@"]
            hunk.extend(" \t" + row if row else " " for row in prefix)
            hunk.extend(("-\t" + old, "+\t" + new))
            return check_assertion_change("go test", _go("fail", output=output), _go("pass"), "pkg/map_test.go",
                                          "\n".join(hunk), "/repo")

        self.assertEqual(change(), "relaxed")
        missing = json.dumps('GH_AW_DIRECT_PR_TARGET: "value"')
        self.assertEqual(change(output=('\tError: "GH_AW_X" does not ', f'contain {missing}\n')), "relaxed")
        for error in (f'[]string{{"GH_AW_"}} does not contain {missing}', '"value" does not contain "other"',
                      '"GH_AW_X" does not contain'):
            self.assertIsNone(change(output=(f"\tError: {error}\n",)))
        self.assertEqual(change('require.Contains(t, lock, "outside")',
                                'require.Contains(t, lock, `side`)', ('lock := string(b)',)), "relaxed")
        for prefix in ((), ('lock := []string{"GH_AW_"}',), ('lock := read(b)',),
                       ('string := strings.Fields', 'lock := string(b)'),
                       ('lock := string(b)', 'if ready {', 'lock := []string{"GH_AW_"}'),
                       ('lock := string(b)', 'lock = other'), ('    lock := string(b)',)):
            with self.subTest(prefix=prefix):
                self.assertIsNone(change(prefix=prefix))
        for new in (
            after.replace("lock", "other"), after.replace("assert", "require"),
            after.replace("GH_AW_", "GH_NO"), after.replace("GH_AW_", ""),
            after.replace("Contains", "NotContains"), after.replace('"GH_AW_"', 'key'),
            after.replace('"GH_AW_"', '"GH_" + "AW_"'), 'assert.Contains(t, lock, "GH_AW_", msg)',
            before.replace("assert", "require"), before[:-1] + ', "missing target")',
            before, "\t" + after, after + " // changed",
        ):
            with self.subTest(new=new):
                self.assertIsNone(change(new=new))
        self.assertIsNone(change('assert.Contains(t, lock, "prefix-GH_AW_")',
                                 'assert.Contains(t, lock, `prefix-GH_AW_`)'))
        self.assertIsNone(change(r'assert.Contains(t, lock, "\x41BC")', 'assert.Contains(t, lock, "41")'))
        self.assertIsNone(change(line=665))

    def test_go_testify_failure_requires_the_same_uncached_test_and_package(self):
        red, green = _go("fail"), _go("pass")
        diff = '@@ -664 +663,0 @@\n-\tassert.Contains(t, lock, "expected")\n'

        def change(before=red, after=green, patch=diff):
            return check_assertion_change("go test", before, after, "pkg/map_test.go", patch, "/repo")

        self.assertEqual(change(), "removed")
        for before, after in (
            (red, _go("pass", test="TestOther")), (red, _go("pass", package="example.com/other")),
            (red, green + green), (red, green.rsplit("\n", 2)[0]), (red, "ok example.com/workflow"),
            (red.replace("/pkg/", "/else/"), green), (red.replace(":664", ":665"), green),
            (red.replace("Error Trace:", "debug:"), green), ("{" + red, green),
            (red, green.replace('"Action": "pass"', '"Action": "skip"', 1)),
            (red, green.replace(
                "\n", '\n{"Package":"example.com/workflow","Action":"output","Output":"ok (cached)"}\n', 1)),
        ):
            self.assertIsNone(change(before, after))
        self.assertIsNone(change(patch=diff.replace("assert.Contains", "log.Println")))
        self.assertIsNone(change(patch=diff.replace("664", "665")))
        self.assertIsNone(change(patch=diff.replace("+663,0", "+664") + '+\tcheck(t)\n'))

    def test_go_with_linked_error_and_update(self):
        def event(kind, **data):
            return TraceEvent(event_type=EventType(kind), timestamp=1.0, data=data)

        command = "go test -json ./pkg"
        change = {"update": {"unified_diff": "@@ -664 +663,0 @@\n-\tassert.Contains(t, output, key)\n"}}
        events = [
            event("session_start", cwd="/repo"),
            event("tool_call", tool_name="Bash", command=command),
            event("error", error=_go("fail")),
            event("tool_call", tool_name="apply_patch", arguments={"changes": {"pkg/map_test.go": change}}),
            event("tool_result", success=True),
            event("tool_call", tool_name="Bash", command=command),
            event("tool_result", result=_go("pass"), exit_code=0),
        ]
        links = {1: 2, 3: 4, 5: 6}
        self.assertEqual(retry_evidence(events, links), {5: {"assertion_change": "removed"}})
        for status in ("declined", "pending", "rejected", "canceled", False, ["completed"]):
            events[4].data["status"] = status
            self.assertFalse(retry_evidence(events, links))
        events[4].data["status"] = "completed"
        for header in (
            "Exit code: {}\nWall time: 0.1 seconds\nOutput:\n",
            "Process exited with code {}\nOutput:\n",
            "Chunk ID: 5a3cf9\nWall time: 0.5 seconds\nProcess exited with code {}\nOriginal token count: 80\nOutput:\n",
        ):
            events[2].data["error"] = header.format(1) + _go("fail")
            events[6].data["result"] = header.format(0) + _go("pass")
            self.assertEqual(retry_evidence(events, links), {5: {"assertion_change": "removed"}})
            events[6].data["result"] = header.format(1) + _go("pass")
            self.assertFalse(retry_evidence(events, links))
            events[6].data["result"] = header.format(0) + "omitted output\n" + _go("pass")
            self.assertFalse(retry_evidence(events, links))
        events[2].data["error"] = _go("fail")
        events[6].data["result"] = _go("pass")
        for other in ("go test ./...", "go test -json -run", "go test -json ./pkg | tail"):
            events[1].data["command"] = events[5].data["command"] = other
            self.assertFalse(retry_evidence(events, links))
        events[1].data["command"] = events[5].data["command"] = command
        events[4].data.clear()
        self.assertFalse(retry_evidence(events, links))
        events[4].data["success"] = True
        events[3].data["arguments"]["changes"]["other.go"] = change
        self.assertFalse(retry_evidence(events, links))

    def test_confirmed_edit_in_sequence_only(self):
        def event(kind, **data):
            return TraceEvent(event_type=EventType(kind), timestamp=1.0, data=data)

        response = {"filePath": PATH, "oldString": SOURCE, "newString": "", "structuredPatch": [{
            "oldStart": 78, "oldLines": 1, "newStart": 77, "newLines": 0, "lines": ["-" + SOURCE],
        }]}
        events = [
            event("tool_call", tool_name="Bash", command="pytest --tb=short"),
            event("error", error=RED),
            event("tool_call", tool_name="Edit", arguments={"file_path": PATH, "old_string": SOURCE, "new_string": ""}),
            event("tool_result", result=json.dumps(response)),
            event("tool_call", tool_name="Bash", command="pytest --tb=short"),
            event("tool_result", result=GREEN, exit_code=0),
        ]
        links = {0: 1, 2: 3, 4: 5}
        self.assertEqual(retry_evidence(events, links), {4: {"assertion_change": "removed"}})
        self.assertFalse(retry_evidence(events, {0: 1, 4: 5}))
        for fields in ({"status": "failed"}, {"is_error": True}, {"exit_code": 1}, {"declined": True},
                       {"dryRun": True}, {"truncated": True}, {"replaceAll": True}, {"filePath": "other.py"}):
            events[3].data["result"] = json.dumps({**response, **fields})
            self.assertFalse(retry_evidence(events, links))
        events[3].data["result"] = json.dumps(response)
        for index, fields in (
            (0, {"command": "pytest --lf"}), (1, {"truncated": True}), (1, {"error": RED.ljust(500)}),
            (2, {"agent_id": "second"}), (2, {"content_omitted": True}), (2, {"cwd": "/elsewhere"}),
            (3, {"declined": True}), (3, {"status": "pending"}), (3, {"success": False}), (3, {"tool_name": "Read"}),
            (5, {"output_truncated": True}), (5, {"exit_code": 1}),
        ):
            saved = events[index].data
            events[index].data = {**saved, **fields}
            self.assertFalse(retry_evidence(events, links))
            events[index].data = saved
        events[3].timestamp = 2
        self.assertFalse(retry_evidence(events, links))

    def test_packet_never_echoes_an_unrecognized_value(self):
        for unsafe in ("<script>", ["removed"], None, True, {"removed": "private"}):
            self.assertEqual(assertion_notice(unsafe), "")
