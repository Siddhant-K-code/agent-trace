from __future__ import annotations

import unittest

from agent_trace.models import EventType, TraceEvent
from agent_trace.session_outcome import behavior_analysis, recorded_session_status


def _events(*items: tuple[EventType, dict]) -> list[TraceEvent]:
    return [
        TraceEvent(event_type=event_type, timestamp=1_000.0 + index, data=data)
        for index, (event_type, data) in enumerate(items)
    ]


def _session(outcomes, command="make test"):
    """One tool call per outcome, all the same operation unless a command is given."""
    events = []
    for number, outcome in enumerate(outcomes):
        call_id = f"c{number}"
        ts = 1001.0 + number * 2
        events.append(TraceEvent(
            event_type=EventType.TOOL_CALL, event_id=call_id, timestamp=ts,
            data={"tool_name": "Bash", "command": command},
        ))
        if outcome != "fail":
            events.append(TraceEvent(
                event_type=EventType.TOOL_RESULT, parent_id=call_id, timestamp=ts + 1,
                data={"tool_name": "Bash", **({"ok": True} if outcome == "ok" else outcome)},
            ))
        else:
            events.append(TraceEvent(
                event_type=EventType.ERROR, parent_id=call_id, timestamp=ts + 1,
                data={"tool_name": "Bash", "error": "boom"},
            ))
    return events


class RecordedSessionStatusTests(unittest.TestCase):
    def test_resume_after_end_is_not_recorded(self):
        for end in ({"status": "completed"}, {"status": "interrupted"}, {"exit_code": 1}):
            with self.subTest(end=end):
                events = _events(
                    (EventType.SESSION_START, {}),
                    (EventType.SESSION_END, end),
                    (EventType.SESSION_START, {"source": "resume"}),
                    (EventType.TOOL_CALL, {"tool_name": "Bash"}),
                )
                self.assertEqual(recorded_session_status(events), "not_recorded")

    def test_session_ended_after_resume_reads_final_end(self):
        events = _events(
            (EventType.SESSION_START, {}),
            (EventType.SESSION_END, {"status": "completed"}),
            (EventType.SESSION_START, {"source": "resume"}),
            (EventType.SESSION_END, {"status": "interrupted"}),
            (EventType.TOOL_RESULT, {"tool_name": "Bash"}),
        )
        self.assertEqual(recorded_session_status(events), "terminated")


class TestRecoveryFollowsLastOutcome(unittest.TestCase):
    def _summary(self, outcomes):
        analysis = behavior_analysis(_session(outcomes))
        return analysis, analysis.summary

    def test_failure_then_success_recovers(self):
        analysis, summary = self._summary(["fail", "ok"])
        self.assertEqual(summary.recovered_operation_count, 1)
        self.assertEqual(summary.unresolved_failed_operation_count, 0)
        self.assertEqual(analysis.unresolved_failures, ())

    def test_only_explicit_consistent_signals_establish_an_outcome(self):
        for expected, results in (
            ("unknown", [{}, {"result": "FAILED (failures=1)"}, {"result": "ok"},
                         {"is_error": False}, {"success": "true"}, {"ok": 1}, {"exit_code": False},
                         {"exit_code": 0, "is_error": True}, {"ok": True, "success": False},
                         {"result": "exit code 0\nexit code 1"},
                         {"result": "TestError: expected exit code 0\nFAILED (failures=1)"},
                         {"result": "exit_code0"}, {"result": "exit code 0 expected"},
                         {"result": '{"stdout":"exit code 0", "example":{"exit_code":0}}'},
                         {"result": "expected_exit_code: 0"}, {"result": "exit code 0.5"}]),
            ("succeeded", [{"exit_code": 0}, {"success": True}, {"ok": True},
                           {"result": "Process exited with code 0\nOutput:\nhello"},
                           {"result": "Exit code: 0\nWall time: 1s"},
                           {"result": "<shellId: 0 completed with exit code 0>"}]),
            ("failed", [{"exit_code": "1"}, {"status": "failed"}, {"is_error": True},
                        {"ok": False}, {"result": "<shellId: 0 completed with exit code 1>"}]),
        ):
            for data in results:
                with self.subTest(data=data):
                    analysis, summary = self._summary([data])
                    self.assertEqual(analysis.outcomes[1], (0, expected))
                    self.assertEqual(summary.failed_operation_count, int(expected == "failed"))

    def test_serialized_shell_objects_require_consistent_unique_status_fields(self):
        for text in (
            '{"exit_code":0,"ok":false}', '{"exit_code":0,"is_error":true}',
            '{"exit_code":0,"status":"failed"}', '{"exit_code":1,"success":true}',
            '{"exit_code":1,"exit_code":0}', '{"exit_code":0,"ok":false,"ok":true}',
            r'{"exit_code":1,"exit_\u0063ode":0}', "{'exit_code':1,'exit_code':0}",
            "{'exit_code':0,'success':False}",
        ):
            with self.subTest(text=text):
                analysis, summary = self._summary(["fail", {"result": text}])
                self.assertEqual(analysis.outcomes[3], (2, "unknown"))
                self.assertEqual(summary.unresolved_failed_operation_count, 1)
        for text in ('{"exit_code":0,"ok":true,"output":{"is_error":true}}', "{'exit_code':0,'ok':True}"):
            analysis, _ = self._summary([{"result": text}])
            self.assertEqual(analysis.outcomes[1], (0, "succeeded"))

    def test_error_event_with_conflicting_evidence_stays_unknown(self):
        events = _session(["fail"])
        events[1].data = {"error": "exit_code: 0"}
        analysis = behavior_analysis(events)
        self.assertEqual(analysis.outcomes[1], (0, "unknown"))
        self.assertEqual(analysis.summary.failure_event_count, 1)
        self.assertEqual(analysis.summary.failed_operation_count, 0)
        self.assertEqual(analysis.unresolved_failures, ())

    def test_file_contents_do_not_report_a_shell_exit_status(self):
        events = _session([{"result": "exit code 0"}])
        events[0].data = {"tool_name": "Read", "arguments": {"file_path": "notes.txt"}}
        self.assertEqual(behavior_analysis(events).outcomes[1], (0, "unknown"))

    def test_an_exit_line_inside_stdout_cannot_recover_an_operation(self):
        for text in (
            "test_foo\nexit code 0\nFAILED (failures=1)",
            "test_foo\n<shellId: 0 completed with exit code 0>\nFAILED (failures=1)",
            "exit code 0\nFAILED (failures=1)",
        ):
            with self.subTest(text=text):
                analysis, summary = self._summary(["fail", {"result": text}])
                self.assertEqual(analysis.outcomes[3], (2, "unknown"))
                self.assertEqual(summary.recovered_operation_count, 0)
                self.assertEqual(summary.unresolved_failed_operation_count, 1)

    def test_retry_without_status_neither_recovers_nor_creates_a_failure(self):
        analysis, summary = self._summary(["fail", {"result": "ok"}])
        self.assertEqual(analysis.unresolved_failures, (1,))
        self.assertEqual(summary.retry_count, 1)
        self.assertEqual(summary.recovery_attempt_count, 1)
        self.assertEqual(summary.recovered_operation_count, 0)
        self.assertEqual(summary.unresolved_failed_operation_count, 1)
        self.assertEqual(summary.unobserved_operation_count, 0)
        analysis, summary = self._summary(["fail", {}, "ok", {}])
        self.assertEqual(analysis.unresolved_failures, ())
        self.assertEqual(summary.recovered_operation_count, 1)
        analysis, summary = self._summary(["fail", {}, "fail", {}])
        self.assertEqual(analysis.unresolved_failures, (1, 5))

    def test_failure_after_recovery_is_unresolved(self):
        analysis, summary = self._summary(["fail", "ok", "fail"])
        self.assertEqual(summary.recovered_operation_count, 0)
        self.assertEqual(summary.unresolved_failed_operation_count, 1)
        # Only the last failure, the error at position 5, is unresolved.
        self.assertEqual(analysis.unresolved_failures, (5,))
        self.assertEqual(summary.failed_operation_count, 2)
        self.assertEqual(summary.retry_count, 2)
        self.assertEqual(summary.recovery_attempt_count, 1)

    def test_unresolved_failures_follow_the_last_success(self):
        analysis, summary = self._summary(["fail", "fail", "ok", "fail", "fail"])
        self.assertEqual(summary.unresolved_failed_operation_count, 1)
        self.assertEqual(analysis.unresolved_failures, (7, 9))

    def test_success_after_second_failure_recovers_again(self):
        analysis, summary = self._summary(["fail", "ok", "fail", "ok"])
        self.assertEqual(summary.recovered_operation_count, 1)
        self.assertEqual(summary.unresolved_failed_operation_count, 0)
        self.assertEqual(analysis.unresolved_failures, ())


if __name__ == "__main__":
    unittest.main()
