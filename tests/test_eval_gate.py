"""Tests for named raw-score eval gates (GitHub issue #210)."""

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace.eval.config import EvalConfig, EvalCriterionConfig, load_gate_config
from agent_trace.eval.runner import (
    cmd_eval_gate,
    format_gate_json,
    format_gate_table,
    load_gate_baseline,
    run_eval_gate,
    save_gate_baseline,
    write_gate_github_summary,
)
from agent_trace.eval.scorers import (
    MetricError,
    measure_context_fill_ratio,
    measure_cost_usd,
    measure_duration_seconds,
    measure_error_count,
    measure_lint_violations,
    measure_metric,
    measure_redundant_read_ratio,
    measure_session_status,
    measure_tool_call_count,
)
from agent_trace.cli import _normalise_eval_argv, build_parser
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace import session_outcome
from agent_trace.store import TraceStore


def custom_event_count(events):
    return len(events)


def _event(kind, timestamp, **data):
    return TraceEvent(event_type=kind, timestamp=timestamp, session_id="gate-session", data=data)


class GateTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TraceStore(self.tmp.name, redact=False)
        self.meta = SessionMeta(
            session_id="gate-session",
            started_at=1_000.0,
            ended_at=1_042.0,
            total_duration_ms=42_000,
        )
        self.store.create_session(self.meta)
        self.events = [
            _event(EventType.SESSION_START, 1_000.0),
            _event(EventType.LLM_REQUEST, 1_001.0, messages=[{"role": "user", "content": "go"}]),
            _event(EventType.TOOL_CALL, 1_002.0, tool_name="Read", arguments={"file_path": "src/a.py"}),
            _event(EventType.TOOL_CALL, 1_003.0, tool_name="read_file", arguments={"path": "src/a.py"}),
            _event(EventType.FILE_READ, 1_004.0, path="src/b.py"),
            _event(EventType.TOOL_CALL, 1_005.0, tool_name="Write", arguments={"file_path": "out.txt"}),
            _event(EventType.ERROR, 1_006.0, message="one error"),
            _event(
                EventType.LLM_RESPONSE,
                1_041.0,
                usage={"input_tokens": 180_000, "output_tokens": 500},
                context_window=200_000,
            ),
            _event(EventType.SESSION_END, 1_042.0, exit_code=0),
        ]
        for event in self.events:
            self.store.append_event(self.meta.session_id, event)

    def tearDown(self):
        self.tmp.cleanup()


class TestGateConfig(unittest.TestCase):
    def test_loads_issue_example_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".agent-evals.yaml"
            path.write_text(
                "evals:\n"
                "  - name: cost-ceiling\n"
                "    scorer: cost_usd\n"
                "    threshold: 0.50\n"
                "    fail_on: above\n"
                "  - name: task-completed\n"
                "    scorer: session_status\n"
                "    expected: completed\n"
                "    fail_on: not_equal\n"
            )
            config = load_gate_config(path)
        self.assertEqual([item.name for item in config.evals], ["cost-ceiling", "task-completed"])
        self.assertEqual(config.evals[0].threshold, 0.5)
        self.assertEqual(config.evals[1].expected, "completed")

    def test_missing_eval_list_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "empty.yaml"
            path.write_text("scorers:\n  - type: no_errors\n")
            with self.assertRaisesRegex(ValueError, "evals"):
                load_gate_config(path)

    def test_line_break_yaml_does_not_have_is_rejected(self):
        # str.splitlines() also ends a line at each of these, so the second
        # threshold, in what YAML reads as a comment, raised the ceiling to 500.
        for code in (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029):
            why = ("YAML does not allow it" if code < 0x20
                   else "YAML 1.1 ends a line at it and YAML 1.2 does not")
            with self.subTest(character=f"U+{code:04X}"), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / ".agent-evals.yaml"
                path.write_text(
                    "evals:\n"
                    "  - name: cost-ceiling\n"
                    "    scorer: cost_usd\n"
                    f"    threshold: 0.50 # x{chr(code)}    threshold: 500\n"
                    "    fail_on: above\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError) as caught:
                    load_gate_config(path)
                self.assertEqual(
                    str(caught.exception),
                    f"could not parse eval config {path}: line 4: "
                    f"remove the U+{code:04X} character; {why}",
                )

    def test_byte_order_mark_before_evals(self):
        # The mark made the key read as U+FEFF then evals, so the gate
        # refused the file as having no evals list.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".agent-evals.yaml"
            path.write_bytes(
                b"\xef\xbb\xbfevals:\n  - name: errors\n    scorer: error_count\n"
                b"    threshold: 0\n    fail_on: above\n"
            )
            config = load_gate_config(path)
            self.assertEqual(
                [(item.name, item.threshold, item.fail_on) for item in config.evals],
                [("errors", 0, "above")],
            )

    def test_crlf_and_cr_end_lines(self):
        for end in (b"\r\n", b"\r"):
            with self.subTest(end=end), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / ".agent-evals.yaml"
                path.write_bytes(end.join((
                    b"evals:", b"  - name: errors", b"    scorer: error_count",
                    b"    threshold: 0", b"    fail_on: above", b"",
                )))
                config = load_gate_config(path)
                self.assertEqual(
                    [(item.name, item.threshold, item.fail_on) for item in config.evals],
                    [("errors", 0, "above")],
                )

    def test_duplicate_names_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "duplicate.yaml"
            path.write_text(
                "evals:\n"
                "  - name: same\n    scorer: error_count\n    threshold: 0\n    fail_on: above\n"
                "  - name: same\n    scorer: tool_call_count\n    threshold: 2\n    fail_on: above\n"
            )
            with self.assertRaisesRegex(ValueError, "duplicate"):
                load_gate_config(path)


class TestBuiltInMetrics(GateTestCase):
    def test_cost_usd(self):
        self.assertGreater(measure_cost_usd(self.store, self.meta.session_id), 0)

    def test_error_count(self):
        self.assertEqual(measure_error_count(self.events), 1)

    def test_session_status(self):
        self.assertEqual(measure_session_status(self.events, self.meta), "completed")
        timeout = [_event(EventType.SESSION_END, 1, exit_code=124)]
        self.assertEqual(measure_session_status(timeout), "timeout")
        self.assertEqual(measure_session_status([]), "killed")

    def test_redundant_read_ratio(self):
        self.assertAlmostEqual(measure_redundant_read_ratio(self.events), 1 / 3)

    def test_redundant_read_ratio_counts_text_editor_view_reads(self):
        for tool in (
            "str_replace_based_edit_tool",
            "str_replace_editor",
            "mcp__editor__str_replace_editor",
        ):
            with self.subTest(tool=tool, case="repeated_views"):
                events = [
                    _event(
                        EventType.TOOL_CALL, 1.0,
                        tool_name=tool,
                        arguments={"command": "view", "path": "src/a.py"},
                    ),
                    _event(
                        EventType.TOOL_CALL, 2.0,
                        tool_name=tool,
                        arguments={"command": "view", "path": "src/a.py"},
                    ),
                ]
                self.assertAlmostEqual(measure_redundant_read_ratio(events), 0.5)

            with self.subTest(tool=tool, case="distinct_views"):
                events = [
                    _event(
                        EventType.TOOL_CALL, 1.0,
                        tool_name=tool,
                        arguments={"command": "view", "path": "src/a.py"},
                    ),
                    _event(
                        EventType.TOOL_CALL, 2.0,
                        tool_name=tool,
                        arguments={"command": "view", "path": "src/b.py"},
                    ),
                ]
                self.assertAlmostEqual(measure_redundant_read_ratio(events), 0.0)

            with self.subTest(tool=tool, case="str_replace_is_not_a_read"):
                events = [
                    _event(
                        EventType.TOOL_CALL, 1.0,
                        tool_name=tool,
                        arguments={"command": "view", "path": "src/a.py"},
                    ),
                    _event(
                        EventType.TOOL_CALL, 2.0,
                        tool_name=tool,
                        arguments={"command": "str_replace", "path": "src/a.py"},
                    ),
                    _event(
                        EventType.TOOL_CALL, 3.0,
                        tool_name=tool,
                        arguments={"command": "str_replace", "path": "src/a.py"},
                    ),
                ]
                self.assertAlmostEqual(measure_redundant_read_ratio(events), 0.0)

        with self.subTest(case="serialized_and_tool_input_arguments"):
            events = [
                _event(
                    EventType.TOOL_CALL, 1.0,
                    tool_name="str_replace_based_edit_tool",
                    arguments='{"command": "view", "path": "src/a.py"}',
                ),
                _event(
                    EventType.TOOL_CALL, 2.0,
                    tool_name="str_replace_editor",
                    tool_input={"command": "view", "path": "src/a.py"},
                ),
            ]
            self.assertAlmostEqual(measure_redundant_read_ratio(events), 0.5)

        with self.subTest(case="view_repeats_earlier_read_tool"):
            events = [
                _event(EventType.TOOL_CALL, 1.0, tool_name="Read", arguments={"file_path": "src/a.py"}),
                _event(
                    EventType.TOOL_CALL, 2.0,
                    tool_name="str_replace_based_edit_tool",
                    arguments={"command": "view", "path": "src/a.py"},
                ),
            ]
            self.assertAlmostEqual(measure_redundant_read_ratio(events), 0.5)

        with self.subTest(case="missing_or_unknown_command_is_not_a_read"):
            events = [
                _event(EventType.TOOL_CALL, 1.0, tool_name="str_replace_editor", arguments={"path": "src/a.py"}),
                _event(
                    EventType.TOOL_CALL, 2.0,
                    tool_name="str_replace_editor",
                    arguments={"command": "unknown", "path": "src/a.py"},
                ),
            ]
            self.assertAlmostEqual(measure_redundant_read_ratio(events), 0.0)

        for label, bad_args in (
            ("int_path", {"command": "view", "path": 123}),
            ("list_path", {"command": "view", "path": ["src/a.py"]}),
            ("bool_path", {"command": "view", "path": True}),
            ("none_path", {"command": "view", "path": None}),
            ("empty_path", {"command": "view", "path": ""}),
            ("whitespace_path", {"command": "view", "path": "   "}),
            ("non_dict_arguments", 123),
        ):
            with self.subTest(case=f"ignored_{label}"):
                events = [
                    _event(EventType.TOOL_CALL, 1.0, tool_name="str_replace_editor", arguments=bad_args),
                    _event(EventType.TOOL_CALL, 2.0, tool_name="str_replace_editor", arguments=bad_args),
                ]
                self.assertAlmostEqual(measure_redundant_read_ratio(events), 0.0)

        with self.subTest(case="wrong_typed_file_path_falls_back_to_path"):
            events = [
                _event(
                    EventType.TOOL_CALL, 1.0,
                    tool_name="str_replace_editor",
                    arguments={"command": "view", "file_path": 123, "path": "src/a.py"},
                ),
                _event(
                    EventType.TOOL_CALL, 2.0,
                    tool_name="str_replace_editor",
                    arguments={"command": "view", "path": "src/a.py"},
                ),
            ]
            self.assertAlmostEqual(measure_redundant_read_ratio(events), 0.5)

        with self.subTest(case="file_read_wrong_typed_and_whitespace_paths"):
            events = [
                _event(EventType.FILE_READ, 1.0, path=123, file_path="src/a.py"),
                _event(EventType.FILE_READ, 2.0, path="  src/a.py  "),
            ]
            self.assertAlmostEqual(measure_redundant_read_ratio(events), 0.5)

        with self.subTest(case="tool_result_with_view_command_is_ignored"):
            events = [
                _event(
                    EventType.TOOL_RESULT, 1.0,
                    tool_name="str_replace_editor",
                    arguments={"command": "view", "path": "src/a.py"},
                ),
                _event(
                    EventType.TOOL_RESULT, 2.0,
                    tool_name="str_replace_editor",
                    arguments={"command": "view", "path": "src/a.py"},
                ),
            ]
            self.assertAlmostEqual(measure_redundant_read_ratio(events), 0.0)

    def test_tool_call_count(self):
        self.assertEqual(measure_tool_call_count(self.events), 3)

    def test_context_fill_ratio(self):
        self.assertAlmostEqual(measure_context_fill_ratio(self.events), 0.9)

    def test_duration_seconds(self):
        self.assertEqual(measure_duration_seconds(self.events, self.meta), 42.0)

    def test_lint_violations(self):
        self.assertIsInstance(measure_lint_violations(self.store, self.meta.session_id), int)

    def test_lint_violations_is_not_a_count_when_a_rule_could_not_run(self):
        def broken(events, cfg):
            raise RuntimeError("boom")

        with patch.dict("agent_trace.lint._RULES", {"no-output": broken}):
            with self.assertRaisesRegex(MetricError, "^lint could not run rule\\(s\\): no-output$"):
                measure_lint_violations(self.store, self.meta.session_id)

    def test_custom_python_callable(self):
        value = measure_metric(
            "tests.test_eval_gate:custom_event_count",
            self.events,
            self.store,
            self.meta.session_id,
        )
        self.assertEqual(value, len(self.events))


def _ended(**data):
    return [_event(EventType.SESSION_END, 1.0, **data)]


class TestSessionStatus(unittest.TestCase):
    def test_copilot_error_and_abort_reasons_are_killed(self):
        for data in (
            {"reason": "error"},
            {"reason": "abort"},
            {"reason": "aborted"},
            {"reason": "Error"},
            {"stop_reason": "error_max_turns"},
            # The reason decides before the exit code.
            {"reason": "error", "exit_code": 124},
        ):
            with self.subTest(**data):
                self.assertEqual(measure_session_status(_ended(**data)), "killed")

    def test_complete_and_user_exit_reasons_are_completed(self):
        for reason in ("complete", "user_exit"):
            with self.subTest(reason=reason):
                self.assertEqual(measure_session_status(_ended(reason=reason)), "completed")

    def test_exit_code_too_large_for_a_float_is_killed(self):
        self.assertEqual(measure_session_status(_ended(exit_code=10**400)), "killed")

    def test_reads_more_than_the_recorded_status(self):
        meta = SessionMeta(session_id="gate-session", started_at=1.0, ended_at=2.0)
        self.assertEqual(measure_session_status([], meta), "completed")
        self.assertEqual(measure_session_status(_ended(exit_code="1")), "killed")
        self.assertEqual(measure_session_status(_ended(reason=["kill"])), "killed")
        self.assertEqual(measure_session_status(_ended(exit_code=True)), "completed")

    def test_a_resumed_session_has_not_ended(self):
        def resumed(**end):
            return [
                _event(EventType.SESSION_START, 1.0),
                _event(EventType.SESSION_END, 2.0, **end),
                _event(EventType.SESSION_START, 3.0, source="resume"),
            ]

        meta = SessionMeta(session_id="gate-session", started_at=1.0, ended_at=4.0)
        # The session_end before the resume does not decide.
        self.assertEqual(measure_session_status(resumed(reason="complete")), "killed")
        self.assertEqual(measure_session_status(resumed(reason="error"), meta), "completed")
        # A session_end after the resume decides.
        self.assertEqual(
            measure_session_status(
                resumed(reason="error") + [_event(EventType.SESSION_END, 4.0, reason="complete")]
            ),
            "completed",
        )
        self.assertEqual(
            measure_session_status(
                resumed(reason="complete") + [_event(EventType.SESSION_END, 4.0, reason="error")]
            ),
            "killed",
        )

    def test_matches_recorded_session_status(self):
        statuses = sorted(
            session_outcome._COMPLETED_STATUSES
            | session_outcome._TIMEOUT_STATUSES
            | session_outcome._TERMINATED_STATUSES
        )
        words = (
            *session_outcome._TIMEOUT_REASON_WORDS,
            *session_outcome._TERMINATED_REASON_WORDS,
            "complete",
            "user_exit",
        )
        rows = [{}]
        rows += [{"status": status} for status in statuses]
        rows += [{"session_status": f" {status.upper().replace('_', '-')} "} for status in statuses]
        rows += [
            {key: f"user {word}"}
            for key in session_outcome.SESSION_END_REASON_KEYS
            for word in words
        ]
        rows += [{"exit_code": code} for code in (0, 1, 124, 10**400, True, float("nan"))]
        rows += [{"status": 1}]
        rows += [
            {"status": "completed", "reason": "error", "exit_code": 1},
            {"status": "unknown", "reason": "abort", "exit_code": 0},
            {"reason": "timed out after an error"},
            {"reason": "complete", "exit_code": 124},
        ]
        for data in rows:
            events = _ended(**data)
            recorded = session_outcome.recorded_session_status(events)
            with self.subTest(data=data, recorded=recorded):
                self.assertEqual(
                    measure_session_status(events),
                    "killed" if recorded == "terminated" else recorded,
                )


class TestRunEvalGate(GateTestCase):
    def _config(self):
        return EvalConfig(evals=[
            EvalCriterionConfig("no-errors", "error_count", "above", threshold=0),
            EvalCriterionConfig("completed", "session_status", "not_equal", expected="completed"),
            EvalCriterionConfig("context", "context_fill_ratio", "above", threshold=0.95),
        ])

    def test_named_criteria_fail_and_pass(self):
        report = run_eval_gate(self.store, self.meta.session_id, self._config())
        self.assertFalse(report.overall_passed)
        self.assertEqual(report.failed, 1)
        self.assertFalse(report.results[0].passed)
        self.assertTrue(report.results[1].passed)

    def test_direction_aware_baseline_regression(self):
        config = EvalConfig(evals=[
            EvalCriterionConfig("calls", "tool_call_count", "above", threshold=100),
        ])
        report = run_eval_gate(
            self.store,
            self.meta.session_id,
            config,
            baseline={"calls": 2},
            tolerance=0.10,
        )
        self.assertTrue(report.results[0].criterion_passed)
        self.assertTrue(report.results[0].regressed)
        self.assertFalse(report.overall_passed)

    def test_tolerance_allows_small_regression(self):
        config = EvalConfig(evals=[
            EvalCriterionConfig("context", "context_fill_ratio", "above", threshold=1.0),
        ])
        report = run_eval_gate(
            self.store,
            self.meta.session_id,
            config,
            baseline={"context": 0.85},
            tolerance=0.10,
        )
        self.assertFalse(report.results[0].regressed)
        self.assertTrue(report.overall_passed)

    def test_unknown_scorer_is_a_failed_eval(self):
        config = EvalConfig(evals=[
            EvalCriterionConfig("unknown", "does_not_exist", "above", threshold=1),
        ])
        report = run_eval_gate(self.store, self.meta.session_id, config)
        self.assertFalse(report.overall_passed)
        self.assertIn("unknown scorer", report.results[0].reason)

    def test_table_and_json_output(self):
        report = run_eval_gate(self.store, self.meta.session_id, self._config())
        table = io.StringIO()
        format_gate_table(report, table)
        self.assertIn("Eval results — session gate-session", table.getvalue())
        self.assertIn("Overall: FAIL", table.getvalue())
        machine = io.StringIO()
        format_gate_json(report, machine)
        data = json.loads(machine.getvalue())
        self.assertEqual(data["session_id"], "gate-session")
        self.assertEqual(data["fail_count"], 1)

    def test_baseline_round_trip(self):
        report = run_eval_gate(self.store, self.meta.session_id, self._config())
        path = Path(self.tmp.name) / "baseline.json"
        save_gate_baseline(path, report)
        loaded = load_gate_baseline(path)
        self.assertEqual(loaded["no-errors"], 1)
        self.assertEqual(loaded["completed"], "completed")

    def test_baseline_file_it_cannot_read_is_refused(self):
        path = Path(self.tmp.name) / "baseline.json"
        cases = {
            "nested too deeply": b"[" * 1_000_000 + b"]" * 1_000_000,
            "not UTF-8": b'{"no-errors": "\xff"}',
            "an int too long to read": b'{"no-errors": ' + b"1" * 5000 + b"}",
        }
        for label, content in cases.items():
            with self.subTest(label):
                path.write_bytes(content)
                with self.assertRaisesRegex(ValueError, "could not read baseline"):
                    load_gate_baseline(path)

    def test_baseline_score_that_is_not_finite_is_refused(self):
        path = Path(self.tmp.name) / "baseline.json"
        for text in (
            '{"no-errors": NaN}',
            '{"no-errors": Infinity}',
            '{"no-errors": -Infinity}',
            '{"no-errors": 1e400}',
            '{"no-errors": {"score": NaN}}',
            '{"version": 1, "scores": {"no-errors": NaN}}',
        ):
            with self.subTest(text):
                path.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(
                    ValueError, "^baseline score for 'no-errors' must be finite$"
                ):
                    load_gate_baseline(path)

    def test_int_too_large_for_a_float_is_named(self):
        config = EvalConfig(evals=[
            EvalCriterionConfig("no-errors", "error_count", "above", threshold=10**400),
            EvalCriterionConfig("calls", "tool_call_count", "above", threshold=100),
        ])
        report = run_eval_gate(
            self.store, self.meta.session_id, config, baseline={"calls": 10**400}
        )
        self.assertEqual(
            [result.reason for result in report.results],
            ["threshold for 'no-errors' is too large", "baseline score is too large"],
        )

    def test_github_summary_markdown(self):
        report = run_eval_gate(self.store, self.meta.session_id, self._config())
        path = Path(self.tmp.name) / "summary.md"
        write_gate_github_summary(report, path)
        summary = path.read_text()
        self.assertIn("| Eval | Scorer | Score | Threshold | Baseline | Result |", summary)
        self.assertIn("**Overall: FAIL**", summary)


class TestGateCommand(GateTestCase):
    def test_direct_cli_form_routes_to_gate(self):
        argv = _normalise_eval_argv(["eval", "gate-session", "--format", "json"])
        args = build_parser().parse_args(argv)
        self.assertEqual(args.eval_command, "gate")
        self.assertEqual(args.session_id, "gate-session")
        self.assertEqual(args.format, "json")

    def test_legacy_eval_subcommand_is_preserved(self):
        self.assertEqual(
            _normalise_eval_argv(["eval", "ci"]),
            ["eval", "ci"],
        )

    def test_trace_directory_named_eval_is_not_a_command(self):
        self.assertEqual(
            _normalise_eval_argv(["--trace-dir", "eval", "cost"]),
            ["--trace-dir", "eval", "cost"],
        )

    def test_exit_one_on_failed_eval_and_json_output(self):
        config_path = Path(self.tmp.name) / ".agent-evals.yaml"
        config_path.write_text(
            "evals:\n"
            "  - name: no-errors\n"
            "    scorer: error_count\n"
            "    threshold: 0\n"
            "    fail_on: above\n"
        )
        args = argparse.Namespace(
            trace_dir=self.tmp.name,
            session_id=self.meta.session_id,
            config=str(config_path),
            format="json",
            baseline=None,
            save_baseline=None,
            tolerance=0.0,
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = cmd_eval_gate(args)
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(stdout.getvalue())["passed"])

    def test_exit_code_too_large_for_a_float_passes_expected_killed(self):
        meta = SessionMeta(session_id="huge-exit", started_at=1_000.0, ended_at=1_001.0)
        self.store.create_session(meta)
        self.store.append_event(
            meta.session_id,
            TraceEvent(
                event_type=EventType.SESSION_END,
                timestamp=1_001.0,
                session_id=meta.session_id,
                data={"exit_code": 10**400},
            ),
        )
        config_path = Path(self.tmp.name) / ".agent-evals.yaml"
        config_path.write_text(
            "evals:\n"
            "  - name: was-killed\n"
            "    scorer: session_status\n"
            "    expected: killed\n"
            "    fail_on: not_equal\n"
        )
        args = argparse.Namespace(
            trace_dir=self.tmp.name,
            session_id=meta.session_id,
            config=str(config_path),
            format="json",
            baseline=None,
            save_baseline=None,
            tolerance=0.0,
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cmd_eval_gate(args)
        results = json.loads(stdout.getvalue())["results"]
        self.assertEqual(code, 0)
        self.assertEqual([(item["score"], item["passed"]) for item in results], [("killed", True)])
        self.assertNotIn("int too large", stdout.getvalue() + stderr.getvalue())

    def _gate_with_baseline(self, baseline_text, calls_fail_on="above", fmt="table", save=False):
        root = Path(self.tmp.name)
        threshold = 0 if calls_fail_on in ("below", "at_or_below") else 100
        config_path = root / ".agent-evals.yaml"
        config_path.write_text(
            "evals:\n"
            "  - name: calls\n"
            "    scorer: tool_call_count\n"
            f"    threshold: {threshold}\n"
            f"    fail_on: {calls_fail_on}\n"
            "  - name: done\n"
            "    scorer: session_status\n"
            "    expected: completed\n"
            "    fail_on: not_equal\n"
        )
        baseline_path = root / "baseline.json"
        baseline_path.write_text(baseline_text, encoding="utf-8")
        save_path = root / "saved.json"
        summary_path = root / "summary.md"
        for path in (save_path, summary_path):
            path.unlink(missing_ok=True)
        args = argparse.Namespace(
            trace_dir=self.tmp.name,
            session_id=self.meta.session_id,
            config=str(config_path),
            format=fmt,
            baseline=str(baseline_path),
            save_baseline=str(save_path) if save else None,
            tolerance=0.0,
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(summary_path)}):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cmd_eval_gate(args)
        return code, stdout.getvalue(), stderr.getvalue(), save_path.exists(), summary_path.exists()

    def test_baseline_score_it_cannot_compare_is_refused(self):
        huge = "1" + "0" * 400
        cases = [
            ('{"calls": true}', "'calls' must be numeric"),
            ('{"calls": false}', "'calls' must be numeric"),
            ('{"calls": "abc"}', "'calls' must be numeric"),
            ('{"calls": "NaN"}', "'calls' must be finite"),
            ('{"calls": "1e400"}', "'calls' must be finite"),
            ('{"calls": %s}' % huge, "'calls' is too large"),
            ('{"calls": -%s}' % huge, "'calls' is too large"),
            ('{"calls": NaN}', "'calls' must be finite"),
            ('{"calls": 3, "done": Infinity}', "'done' must be finite"),
            ('{"calls": 3, "other": NaN}', "'other' must be finite"),
        ]
        for text, why in cases:
            for save in (False, True):
                with self.subTest(text=text[:40], save=save):
                    self.assertEqual(
                        self._gate_with_baseline(text, save=save),
                        (1, "", f"Baseline error: baseline score for {why}\n", False, False),
                    )
        for fail_on in ("above", "at_or_above", "below", "at_or_below"):
            with self.subTest(fail_on=fail_on):
                self.assertEqual(
                    self._gate_with_baseline('{"calls": "abc"}', calls_fail_on=fail_on)[:3],
                    (1, "", "Baseline error: baseline score for 'calls' must be numeric\n"),
                )

    def test_baseline_score_it_can_compare_is_read(self):
        code, out, err, _, summary = self._gate_with_baseline(
            '{"calls": "3", "done": "completed"}', fmt="json"
        )
        self.assertEqual((code, err, summary), (0, "", True))
        rows = json.loads(out)["results"]
        self.assertEqual(
            [(row["score"], row["baseline"], row["regressed"]) for row in rows],
            [(3, "3", False), ("completed", "completed", False)],
        )
        # equal and not_equal compare any finite score as it is.
        for value, baseline in (("true", True), ('"NaN"', "NaN"), ("1" + "0" * 400, 10**400)):
            with self.subTest(value=value[:10]):
                code, out, err, _, _ = self._gate_with_baseline(
                    '{"done": %s}' % value, fmt="json"
                )
                self.assertEqual((code, err), (1, ""))
                rows = json.loads(out)["results"]
                self.assertEqual(
                    (rows[1]["score"], rows[1]["baseline"], rows[1]["regressed"]),
                    ("completed", baseline, True),
                )


if __name__ == "__main__":
    unittest.main()
