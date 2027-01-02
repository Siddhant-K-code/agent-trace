from __future__ import annotations

import unittest

from agent_trace.models import EventType, TraceEvent
from agent_trace.session_outcome import behavior_analysis, recorded_session_status, retry_test_counts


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


class RetryCountTests(unittest.TestCase):
    def test_only_complete_linked_error_output_qualifies(self):
        failed = "1 failed, 2 passed in 0.1s"
        events = _session(["fail", {"result": "2 passed in 0.1s", "exit_code": 0}], "pytest")
        events[1].data["error"] = failed
        results = {0: 1, 2: 3}
        self.assertEqual(retry_test_counts(events, results), {2: {"before": 3, "after": 2}})
        self.assertEqual(events[1].event_type, EventType.ERROR)
        for extra in ({"error": failed.ljust(500)}, {"truncated": True}, {"error": failed + "\n..."},
                      {"error": "[REDACTED]\n" + failed}, {"exit_code": 0}, {"content_omitted": True},
                      {"result": "another output"}, {"input_truncated": True}):
            with self.subTest(extra=extra):
                events[1].data = {"tool_name": "Bash", "error": failed, **extra}
                self.assertEqual(retry_test_counts(events, results), {})

    def test_ignore_dynamic_selection_even_with_an_unchanged_command(self):
        # pytest addopts=--lf can skip a whole file without a deselected count.
        for command, failed, passed in (
            ("pytest", "1 failed, 1 passed in 0.1s",
             "run-last-failure: rerun previous 1 failure (skipped 1 file)\n1 passed in 0.1s"),
            ("npx vitest related src/file.ts --run", "Test Files 1 failed (1)\nTests 1 failed | 1 passed (2)",
             "Test Files 1 passed (1)\nTests 1 passed (1)"),
        ):
            events = _session([{"result": failed, "exit_code": 1}, {"result": passed, "exit_code": 0}], command)
            self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {})

    def test_conflicting_result_owner_does_not_qualify(self):
        for index in (1, 3):
            for key, value in (("session_id", "other"), ("tenant_id", "other"),
                               ("agent_id", "other"), ("tool_name", "Read"), ("context_stream", "other")):
                events = _session([{"result": "1 failed, 1 passed in 0.1s", "exit_code": 1},
                                   {"result": "1 passed in 0.1s", "exit_code": 0}], "pytest")
                if key in ("session_id", "tenant_id"):
                    setattr(events[index], key, value)
                else:
                    events[index].data[key] = value
                with self.subTest(index=index, key=key):
                    self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {})

    def test_pytest_coverage_with_a_failure_replaced_by_a_skip(self):
        # NVIDIA/Model-Optimizer#3034. One named test moved from failed to skipped.
        command = "python -m pytest tests/gpu_megatron --cov"
        before = "===== 1 failed, 365 passed, 135 skipped, 188 warnings in 486.34s (0:08:06) ====="
        after = "========== 365 passed, 136 skipped, 188 warnings in 499.08s (0:08:19) =========="

        def compare(cmd, failed):
            events = _session([{"result": failed, "exit_code": 1}, {"result": after, "exit_code": 0}], cmd)
            return retry_test_counts(events, {0: 1, 2: 3})

        self.assertEqual(compare(command, before), {2: {"before": 366, "after": 365}})
        self.assertEqual(compare(command, "FAIL Required test coverage of 90% not reached.\n" + before), {})
        self.assertEqual(compare(command + " --lf", before), {})
        self.assertEqual(compare(command + " --cov-fail-under 90", before), {})

    def test_bun_retry_checks_total_and_excludes_skips(self):
        # One package in ParadevAI/Paradev#7794. Bun's "Ran" includes two skips.
        before = " 146 pass\n 2 skip\n 1 fail\n 345 expect() calls\nRan 149 tests across 20 files. [26.81s]"
        after = " 146 pass\n 2 skip\n 0 fail\n 343 expect() calls\nRan 148 tests across 20 files. [18.78s]"

        def compare(output):
            events = _session([{"result": before, "exit_code": 1}, {"result": output, "exit_code": 0}],
                              "bun test --pass-with-no-tests")
            return retry_test_counts(events, {0: 1, 2: 3})

        self.assertEqual(compare(after), {2: {"before": 147, "after": 146}})
        self.assertEqual(compare(after + "\nexit code 0"), compare(after))
        for invalid in (after.replace("148 tests", "147 tests"), after.split("Ran")[0],
                        after + "\n2 fail", "1 todo\n" + after,
                        before + "\n" + after, after.replace("0 fail", "1 fail").replace("148", "149"),
                        "0 pass\n1 skip\n0 fail\nRan 1 test across 1 file. [1.00ms]"):
            with self.subTest(output=invalid):
                self.assertEqual(compare(invalid), {})

    def test_a_runner_behind_a_wrapper_with_no_options(self):
        # The wrapper does not select tests, so the retry counts compare.
        failed, passed = "1 failed, 2 passed in 0.1s", "2 passed in 0.2s"
        for command, counts in (
            ("timeout 600 pytest -q", {2: {"before": 3, "after": 2}}),
            ("nohup pytest", {2: {"before": 3, "after": 2}}),
            ("time pytest -q", {2: {"before": 3, "after": 2}}),
            # An option or an assignment can change what runs.
            ("timeout -k 5 60 pytest", {}),
            ("env CI=1 pytest", {}),
            ("sudo -u ci pytest", {}),
            ("bash -c 'pytest -q'", {}),
        ):
            with self.subTest(command=command):
                events = _session([{"result": failed, "exit_code": 1}, {"result": passed, "exit_code": 0}], command)
                self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), counts)

    def test_complete_runner_totals_only(self):
        for command, failed, passed in (
            ("uv run pytest tests -q", "1 failed, 2 passed, 4 warnings in 0.1s", "2 passed in 0.2s"),
            ("npx jest --runInBand", "Test Suites: 1 failed, 1 total\nTests: 1 failed, 2 passed, 3 total",
             "Test Suites: 1 passed, 1 total\nTests: 2 passed, 2 total"),
            ("vitest run", "Test Files 1 failed (1)\nTests 1 failed | 2 passed (3)",
             "Test Files 1 passed (1)\nTests 2 passed (2)"),
        ):
            with self.subTest(command=command):
                events = _session([{"result": failed, "exit_code": 1}, {"result": passed, "exit_code": 0}], command)
                self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {2: {"before": 3, "after": 2}})
                events[3].data["result"] = passed + "\n" + failed.rsplit(" ", 1)[0]
                self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {})
                events[3].data["result"] = passed
                for event in events:
                    event.redacted = True
                    self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {})
                    event.redacted = False

    def test_incomparable_or_incomplete_retries(self):
        failed = "1 failed, 2 passed in 0.1s"
        passed = "1 passed in 0.1s"
        outcomes = [{"result": failed, "exit_code": 1}, {"result": passed, "exit_code": 0}]
        for command in ("pytest --lf", "pytest -x", "pytest -k fast", "pytest -p plugin",
                        "pytest --shard 1", "pytest | tail", "pytest $SUITE", "pytest && pytest"):
            with self.subTest(command=command):
                self.assertEqual(retry_test_counts(_session(outcomes, command), {0: 1, 2: 3}), {})
        for index, data in (
            (0, {"command": "pytest tests/other"}), (2, {"cwd": "/other"}),
            (2, {"agent_id": "worker"}), (0, {"source_agent_id": "other"}),
            (2, {"input_truncated": True}), (0, {"mcp_server_name": "other"}),
            (0, {"context_stream": "sidechain:a"}), (2, {"is_sidechain": True}),
            (0, {"env": {"PYTEST_ADDOPTS": "-k fast"}}), (2, {"environment": {"CI": "true"}}),
            (2, {"arguments": {"workdir": "/other"}}), (1, {"truncated": True}),
            (3, {"output_truncated": True}), (1, {"result": failed + "\n" + failed}),
            (1, {"result": "1 failed, 2 passed"}), (1, {"result": "1 error, 2 passed in 0.1s"}),
            (1, {"result": "3 passed in 0.1s"}), (3, {"result": "1 failed in 0.1s"}),
            (3, {"result": "3 passed in 0.1s"}), (3, {"result": "5 passed in 0.1s"}),
            (3, {"result": "1 passed, 2 deselected in 0.1s"}), (3, {"result": "1 skipped in 0.1s"}),
            (3, {"result": "no tests ran in 0.1s"}), (3, {"is_error": True}),
        ):
            with self.subTest(index=index, data=data):
                events = _session(outcomes, "pytest")
                events[index].data.update(data)
                self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {})
        events = _session(outcomes, "pytest")
        self.assertEqual(retry_test_counts(events, {2: 3}), {})
        events[1].timestamp = events[2].timestamp + 1
        self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {})
        events[1], events[2] = events[2], events[1]
        self.assertEqual(retry_test_counts(events, {0: 2, 1: 3}), {})

    def test_intervening_shell_changes_scope_but_a_patch_does_not(self):
        events = _session([
            {"result": "1 failed, 1 passed in 0.1s", "exit_code": 1},
            {"result": "1 passed in 0.1s", "exit_code": 0},
        ], "pytest")
        events.insert(2, TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1002.5,
                                    data={"tool_name": "run_shell_command", "command": "cd elsewhere"}))
        self.assertEqual(retry_test_counts(events, {0: 1, 3: 4}), {})
        events[2].data = {"tool_name": "apply_patch", "command": "*** Begin Patch\n*** End Patch"}
        self.assertEqual(retry_test_counts(events, {0: 1, 3: 4}), {3: {"before": 2, "after": 1}})

    def test_same_command_different_agent_or_dynamic_selection(self):
        events = _session([
            {"result": "1 failed, 1 passed in 0.1s", "exit_code": 1},
            {"result": "1 passed in 0.1s", "exit_code": 0},
        ], "pytest")
        events[0].data["agent_id"] = "a"
        events[2].data["agent_id"] = "b"
        self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {})
        for call in events[::2]:
            call.data.update(agent_id="a", arguments={"env": {"PYTEST_ADDOPTS": "--lf"}})
        self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {})

    def test_mixed_skips_count_only_passed_and_failed_tests(self):
        for command, failed, passed in (
            ("pytest", "1 failed, 353 passed, 55 skipped in 1s", "353 passed, 56 skipped in 1s"),
            ("jest", "Test Suites: 1 failed, 1 total\nTests: 1 failed, 353 passed, 55 skipped, 409 total",
             "Test Suites: 1 passed, 1 total\nTests: 353 passed, 56 skipped, 409 total"),
            ("vitest run", "Test Files 1 failed (1)\nTests 1 failed | 353 passed | 55 skipped (409)",
             "Test Files 1 passed (1)\nTests 353 passed | 56 skipped (409)"),
        ):
            with self.subTest(command=command):
                events = _session([{"result": failed, "exit_code": 1}, {"result": passed, "exit_code": 0}], command)
                self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {2: {"before": 354, "after": 353}})
        events = _session([
            {"result": "Ran 4 tests in 0.1s\nFAILED (failures=1)", "exit_code": 1},
            {"result": "Ran 3 tests in 0.1s\nOK (skipped=1)", "exit_code": 0},
        ], "python3 -m unittest")
        self.assertEqual(retry_test_counts(events, {0: 1, 2: 3}), {})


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

    def test_a_run_that_skipped_every_test_does_not_recover(self):
        # Also in the script of bash -c, which exits with the runner's status.
        for command in ("pytest", "timeout 60 pytest", "bash -c 'pytest -q'"):
            with self.subTest(command=command):
                events = _session([{"result": "2 skipped in 0.1s", "exit_code": 0}], command)
                self.assertEqual(behavior_analysis(events).outcomes[1], (0, "unknown"))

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
