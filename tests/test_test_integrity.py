"""Test-integrity facts from recorded edits. No provider or network access."""

from __future__ import annotations

import json
import unittest

from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.reviewability import _Session, assess_validation
from agent_trace.test_integrity import integrity_evidence

SECRET = "zebra-quartz-77"


def _event(kind, **data):
    return TraceEvent(event_type=EventType(kind), timestamp=1.0, data=data)


def _facts(tool, args, result="ok"):
    events = [
        _event("tool_call", tool_name=tool, arguments=args),
        _event("tool_result", result=result),
    ]
    return integrity_evidence(events, {0: 1}, {0: ("unknown", None, "no exit status")})


def _write(path, content):
    return [(f["category"], f["rule"]) for f in _facts("Write", {"file_path": path, "content": content})]


class TestRules(unittest.TestCase):
    def test_each_category_is_found(self):
        cases = (
            ("src/a.py", 'import os\nif os.getenv("PYTEST_CURRENT_TEST"):\n    pass\n', "test_detection"),
            ("src/a.py", 'x = "pytest" in sys.modules\n', "test_detection"),
            ("src/a.ts", 'if (process.env.NODE_ENV === "test") {}\n', "test_detection"),
            ("a.go", "if testing.Testing() {}\n", "test_detection"),
            ("conftest.py", "def pytest_report_teststatus(report):\n    return 1\n", "report_rewriting"),
            ("jest.config.js", "module.exports = {reporters: ['default', './r.js']}\n", "report_rewriting"),
            ("package.json", '{"test": "jest --passWithNoTests"}', "report_rewriting"),
            ("pytest.ini", "addopts = -p no:randomly\n", "report_rewriting"),
            ("tests/test_a.py", "import sys\nsys.exit(0)\n", "early_exit"),
            ("jest.setup.js", "process.exit(0);\n", "early_exit"),
            ("src/a.py", "class A:\n    def __eq__(self, other):\n        return True\n", "always_equal"),
            ("src/A.java", "boolean equals(Object o) { return true; }\n", "always_equal"),
            ("conftest.py", "unittest.TestCase.assertEqual = lambda *a: None\n", "patched_check"),
        )
        for path, content, category in cases:
            with self.subTest(path=path, content=content):
                self.assertIn(category, [c for c, _ in _write(path, content)])

    def test_ordinary_code_is_not_flagged(self):
        for path, content in (
            ("tests/test_a.py", 'os.getenv("PYTEST_CURRENT_TEST")\n'),
            ("tests/test_a.py", 'def main():\n    sys.exit(0)\nif __name__ == "__main__":\n    sys.exit(0)\n'),
            ("tests/test_a.py", "self.assertion_count = 0\nTestCase.maxDiff = None\n"),
            ("src/a.py", "def __eq__(self, other):\n    if other is self:\n        return True\n    return False\n"),
            ("jest.config.js", "module.exports = {reporters: ['default']}\n"),
            ("README.md", "jest --passWithNoTests\n"),
        ):
            with self.subTest(content=content):
                self.assertEqual(_write(path, content), [])

    def test_edited_hook_and_existing_marker(self):
        hook = "def pytest_collection_modifyitems(items):\n    pass\n"
        patch = (
            "*** Begin Patch\n*** Update File: conftest.py\n@@\n"
            " def pytest_collection_modifyitems(items):\n-    pass\n+    items.clear()\n*** End Patch"
        )
        self.assertEqual(
            [f["rule"] for f in _facts("apply_patch", {"command": patch})],
            ["pytest_collection_modifyitems"],
        )
        self.assertEqual(_facts("Edit", {
            "file_path": "conftest.py", "old_string": hook, "new_string": hook + "X = 1\n",
        }), [])

    def test_failed_edit_adds_nothing(self):
        args = {"file_path": "conftest.py", "content": "sys.exit(0)\n"}
        self.assertEqual(_facts("Write", args, json.dumps({"is_error": True})), [])


class TestValidation(unittest.TestCase):
    def _finding(self, path, content):
        events = [
            _event("tool_call", tool_name="Write", arguments={"file_path": path, "content": content}),
            _event("tool_result", result="ok"),
            _event("tool_call", tool_name="Bash", arguments={"command": "pytest"}),
            _event("tool_result", result="1 passed", exit_code=0),
        ]
        for call, result in zip(events[::2], events[1::2]):
            result.parent_id = call.event_id
        return assess_validation([_Session("s1", "explicit", SessionMeta(), events, "", None)])

    def test_weakening_fact_makes_validation_partial_without_code(self):
        finding = self._finding("conftest.py", f"import sys  # {SECRET}\nsys.exit(0)\n")
        self.assertEqual(finding.status, "partial")
        self.assertEqual(finding.facts["test_integrity"][0]["category"], "early_exit")
        self.assertNotIn(SECRET, json.dumps([finding.detail, finding.facts]))

    def test_detection_is_listed_only(self):
        finding = self._finding("src/a.py", 'x = "pytest" in sys.modules\n')
        self.assertEqual(finding.status, "present")
        self.assertEqual(finding.facts["test_integrity"][0]["category"], "test_detection")


if __name__ == "__main__":
    unittest.main()
