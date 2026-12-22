"""Constructed pytest events in the shapes emitted by Codex and Claude Code hooks."""

from __future__ import annotations

import json
import unittest

from agent_trace.models import EventType, TraceEvent
from agent_trace.session_outcome import retry_evidence, tool_result_status

RED = (
    "test_a.py:7: in test_n\n    assert len(rows) == 1\nE   assert 0 == 1\n"
    "FAILED test_a.py::test_n - assert 0 == 1\n1 failed in 0.02s\n"
)
GREEN = ".    [100%]\n1 passed in 0.01s\n"
COMMAND = "pytest -q --tb=short"
LINKS = {0: 1, 2: 3, 4: 5}


def _response(**changes):
    return json.dumps({"stdout": GREEN, "stderr": "", "interrupted": False,
                       "isImage": False, "noOutputExpected": False, **changes})


def _events(claude=False):
    # Use a confirmed numbered edit to test retry eligibility independently
    # of how either provider records the patch location.
    edit = {"test_a.py": {"update": {"unified_diff": "@@ -7 +6,0 @@\n-    assert len(rows) == 1\n"}}}
    rows = [
        ("tool_call", "Bash", {"arguments": {"command": COMMAND}}),
        ("tool_result", "Bash", {"result": RED}),
        ("tool_call", "apply_patch", {"arguments": {"changes": edit}}),
        ("tool_result", "apply_patch", {"success": True}),
        ("tool_call", "Bash", {"arguments": {"command": COMMAND}}),
        ("tool_result", "Bash", {"result": GREEN}),
    ]
    if claude:
        rows[0][2]["arguments"]["description"] = "Run tests"
        rows[1] = ("error", "Bash", {"error": "Exit code 1\n" + RED})
        rows[4][2]["arguments"]["description"] = "Retry tests"
        rows[5] = ("tool_result", "Bash", {"result": _response()})
    return [
        TraceEvent(event_type=EventType(kind), timestamp=float(i), data={"tool_name": name, **data})
        for i, (kind, name, data) in enumerate(rows)
    ]


class TestPytestRetryStatus(unittest.TestCase):
    def test_statusless_bash_hooks_can_link_an_assertion_without_inventing_a_shell_exit(self):
        for claude in (False, True):
            with self.subTest(claude=claude):
                events = _events(claude)
                self.assertEqual(retry_evidence(events, LINKS), {4: {"assertion_change": "removed"}})
                self.assertEqual(tool_result_status(events[5]), ("unknown", None, "no exit status"))
                self.assertNotIn("exit_code", events[5].data)

    def test_resume_uses_only_the_current_working_directory(self):
        boundaries = [
            TraceEvent(event_type=EventType.SESSION_START, data={"cwd": "/first"}),
            TraceEvent(event_type=EventType.SESSION_END, data={}),
            TraceEvent(event_type=EventType.SESSION_START, data={"cwd": "/second"}),
        ]
        links = {i + len(boundaries): j + len(boundaries) for i, j in LINKS.items()}
        for path, expected in (("/first/test_a.py", {}), ("/second/test_a.py", {7: {"assertion_change": "removed"}})):
            with self.subTest(path=path):
                events = _events()
                changes = events[2].data["arguments"]["changes"]
                changes[path] = changes.pop("test_a.py")
                self.assertEqual(retry_evidence(boundaries + events, links), expected)

    def test_only_bash_description_may_differ(self):
        for extra in ({"timeout": 20}, {"cwd": "/other"}, {"env": {"CI": "true"}},
                      {"command": COMMAND + " -x"}, {"description": {"argv": []}}):
            with self.subTest(extra=extra):
                events = _events(True)
                events[4].data["arguments"].update(extra)
                self.assertFalse(retry_evidence(events, LINKS))
        for data in ({"tool_input": {"description": "other"}}, {"agent_id": "other"}):
            events = _events(True)
            events[4].data.update(data)
            self.assertFalse(retry_evidence(events, LINKS))

    def test_partial_conflicting_and_nonterminal_output_is_silent(self):
        for index, data in (
            (1, {"result": "\x1b[0m\n"}), (5, {"result": "\x1b[32m \x1b[0m"}),
            (1, {"exit_code": 0}), (1, {"status": "pending"}), (1, {"result": "Exit code 0\n" + RED}),
            (1, {"result": "Exit code oops\n" + RED}), (1, {"exit_code": 130}),
            (1, {"result": RED + "interrupted"}), (1, {"input_truncated": True}),
            (5, {"result": GREEN + "still running"}), (5, {"result": GREEN + GREEN}),
            (5, {"result": "!!!!!!!! KeyboardInterrupt !!!!!!!!\n" + GREEN}),
            (5, {"result": "\033[31m!!!!!!!! KeyboardInterrupt !!!!!!!!\033[0m\n" + GREEN}),
            (5, {"result": "INTERNALERROR> RuntimeError: bad\n" + GREEN}),
            (1, {"result": "!!!!!!!! Interrupted: collection !!!!!!!!\n" + RED}),
            (5, {"result": "Exit code 1\n" + GREEN}), (5, {"status": "running"}),
            (5, {"exit_code": "invalid"}), (5, {"success": False}), (5, {"exit_code": 1}),
            (5, {"interrupted": True}), (5, {"output_truncated": True}), (5, {"content_omitted": True}),
        ):
            with self.subTest(index=index, data=data):
                events = _events()
                events[index].data.update(data)
                self.assertFalse(retry_evidence(events, LINKS))
        for fields in (
            {"interrupted": True}, {"interrupted": None}, {"stderr": "error"}, {"isImage": True},
            {"backgroundTaskId": "pending"}, {"noOutputExpected": True}, {"success": False},
            {"exit_code": 1}, {"exit_code": "?"}, {"stdout": GREEN + "..."}, {"truncated": True},
        ):
            with self.subTest(fields=fields):
                events = _events(True)
                events[5].data["result"] = _response(**fields)
                self.assertFalse(retry_evidence(events, LINKS))
        for fields in ({"status": "pending"}, {"exit_code": "invalid"}, {"success": True},
                       {"error": "Exit code 1\n" + RED + "more"}, {"error": RED.ljust(500)}):
            with self.subTest(fields=fields):
                events = _events(True)
                events[1].data.update(fields)
                self.assertFalse(retry_evidence(events, LINKS))

    def test_statusless_retry_still_requires_a_complete_foreground_pair(self):
        for index in range(6):
            events = _events(True)
            events[index].redacted = True
            self.assertFalse(retry_evidence(events, LINKS))
        for options in ({"command": "pytest --lf"}, {"env": {"PYTEST_ADDOPTS": "--lf"}},
                        {"run_in_background": True}):
            with self.subTest(options=options):
                events = _events(True)
                for event in (events[0], events[4]):
                    event.data["arguments"].update(options)
                self.assertFalse(retry_evidence(events, LINKS))
        events = _events()
        for event in (events[0], events[1], events[4], events[5]):
            event.data["tool_name"] = "shell"
        self.assertFalse(retry_evidence(events, LINKS))

    def test_counts_still_require_exact_arguments_and_explicit_outcomes(self):
        events = _events()
        events[1].data["result"] = "1 failed, 1 passed in 0.01s"
        self.assertFalse(retry_evidence(events, LINKS))
        events[1].data["exit_code"] = 1
        events[5].data["exit_code"] = 0
        events[4].data["arguments"]["description"] = "Retry"
        self.assertFalse(retry_evidence(events, LINKS))
        events[0].data["arguments"]["description"] = "Retry"
        self.assertEqual(retry_evidence(events, LINKS), {4: {"retry_test_counts": {"before": 2, "after": 1}}})
