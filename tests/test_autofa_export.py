"""Tests for exporting a session as an AutoFA trajectory JSONL row (experimental)."""

import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.autofa_export import (
    BENCHMARK,
    CHECKS_FILENAME,
    SCHEMA_VERSION,
    checks_path_for,
    integrity_facts,
    read_checks,
    review_checks,
    session_to_autofa,
    summary_lines,
    write_checks,
)
from agent_trace.cli import _run_handler, build_parser, cmd_export
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.reviewability import review_session_findings
from agent_trace.store import TraceStore

T0 = 1797393700.0  # 2026-12-16T04:01:40Z


def _session():
    return [
        TraceEvent(EventType.SESSION_START, T0, data={
            "provider": "claude-code", "model": "claude-sonnet-4-6", "agent_version": "2.1.0",
        }),
        TraceEvent(EventType.USER_PROMPT, T0 + 1, data={"prompt": "run the tests"}),
        TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 2, data={"text": "Running them now."}),
        TraceEvent(EventType.TOOL_CALL, T0 + 3, event_id="c1", data={
            "tool_name": "Bash", "arguments": {"command": "pytest -q"}, "tool_use_id": "toolu_1",
        }),
        TraceEvent(EventType.TOOL_RESULT, T0 + 4, event_id="r1", parent_id="c1", data={
            "tool_name": "Bash", "result": "1 failed, 2 passed", "exit_code": 1,
            "tool_use_id": "toolu_1",
        }),
        TraceEvent(EventType.TOOL_CALL, T0 + 5, event_id="c2", data={
            "tool_name": "Read", "arguments": {"file_path": "missing.py"},
        }),
        TraceEvent(EventType.ERROR, T0 + 6, event_id="e1", parent_id="c2", data={
            "tool_name": "Read", "error": "No such file",
        }),
        TraceEvent(EventType.TOOL_CALL, T0 + 7, event_id="c3", data={
            "tool_name": "bash", "command": "ls",
        }),
        TraceEvent(EventType.TOOL_RESULT, T0 + 8, event_id="r3", parent_id="c3", data={
            "result": "a.py\nb.py",
        }),
        TraceEvent(EventType.LLM_RESPONSE, T0 + 9, data={"input_tokens": 10, "output_tokens": 5}),
        TraceEvent(EventType.ERROR, T0 + 10, data={"error": "model overloaded",
                                                   "error_type": "overloaded"}),
        TraceEvent(EventType.SESSION_END, T0 + 11, data={"status": "completed"}),
    ]


def _base_events():
    return [
        TraceEvent(EventType.SESSION_START, T0, data={"provider": "claude-code", "model": "m"}),
        TraceEvent(EventType.USER_PROMPT, T0 + 1, data={"prompt": "fix it"}),
    ]


def _passing_session(exit_code=0, result="2 passed in 0.1s"):
    data = {"tool_name": "Bash", "result": result, "tool_use_id": "t1"}
    if exit_code is not None:
        data["exit_code"] = exit_code
    return [
        *_base_events(),
        TraceEvent(EventType.TOOL_CALL, T0 + 2, event_id="c1", data={
            "tool_name": "Bash", "arguments": {"command": "pytest -q"}, "tool_use_id": "t1",
        }),
        TraceEvent(EventType.TOOL_RESULT, T0 + 3, event_id="r1", parent_id="c1", data=data),
        TraceEvent(EventType.SESSION_END, T0 + 4, data={"status": "completed"}),
    ]


def _no_tools_session():
    return [
        *_base_events(),
        TraceEvent(EventType.SESSION_END, T0 + 2, data={"status": "completed"}),
    ]


def _read_only_session():
    return [
        *_base_events(),
        TraceEvent(EventType.TOOL_CALL, T0 + 2, event_id="c1", data={
            "tool_name": "Read", "arguments": {"file_path": "a.py"},
        }),
        TraceEvent(EventType.TOOL_RESULT, T0 + 3, event_id="r1", parent_id="c1", data={
            "tool_name": "Read", "result": "x",
        }),
        TraceEvent(EventType.SESSION_END, T0 + 4, data={"status": "completed"}),
    ]


def _row(events=None, **kwargs):
    raw, summary = session_to_autofa(
        _session() if events is None else events,
        SessionMeta(agent_name="claude-code", session_id="sess-1"),
        session_id="sess-1", **kwargs,
    )
    return raw, json.loads(raw), summary


class TestRow(unittest.TestCase):
    def test_one_line_of_utf8_json(self):
        raw, _, _ = _row()
        self.assertTrue(raw.endswith(b"\n"))
        self.assertEqual(raw.count(b"\n"), 1)
        json.loads(raw.decode("utf-8"))

    def test_identity_columns(self):
        _, row, _ = _row()
        self.assertEqual(
            {key: row[key] for key in ("model_id", "benchmark", "problem_id", "run_idx")},
            {"model_id": "claude-sonnet-4-6", "benchmark": BENCHMARK,
             "problem_id": "sess-1", "run_idx": 0},
        )
        self.assertEqual(row["schema_version"], SCHEMA_VERSION)
        self.assertEqual(row["agent"], {"name": "claude-code", "version": "2.1.0"})
        self.assertEqual(row["question"], "run the tests")

    def test_no_label_leaves_the_outcome_unknown(self):
        _, row, summary = _row()
        self.assertNotIn("is_correct", row)
        self.assertNotIn("reward", row)
        self.assertIn("label: none", summary_lines(summary))

    def test_labels(self):
        for label, correct, reward in (("pass", True, 1.0), ("fail", False, 0.0)):
            with self.subTest(label=label):
                _, row, summary = _row(label=label)
                self.assertIs(row["is_correct"], correct)
                self.assertEqual(row["reward"], reward)
                self.assertIn(f"label: {label}", summary_lines(summary))

    def test_label_from_review_summary_names_the_source(self):
        _, _, summary = _row(label="pass")
        summary.label_from = "review"
        self.assertIn("label: pass (from review)", summary_lines(summary))
        self.assertNotIn("Pass --label", summary_lines(summary))

    def test_label_from_review_without_a_label_shows_the_reason(self):
        _, _, summary = _row()
        summary.label_from = "review"
        summary.label_reason = "No tool calls captured."
        summary.checks_file = "rows.checks.json"
        lines = summary_lines(summary)
        self.assertIn("label: none (from review: No tool calls captured.)", lines)
        self.assertNotIn("Pass --label", lines)
        self.assertIn("Checks: rows.checks.json (keyed by problem_id)", lines)

    def test_unknown_label_is_refused(self):
        with self.assertRaises(ValueError):
            _row(label="maybe")

    def test_steps(self):
        _, row, _ = _row()
        steps = row["steps"]
        self.assertTrue(all(isinstance(step["source"], str) for step in steps))
        self.assertEqual(steps[0], {"source": "user", "message": "run the tests"})
        self.assertEqual(steps[1], {"source": "agent", "message": "Running them now."})
        # A call and its result are one step, with the result as its observation.
        self.assertEqual(steps[2], {
            "source": "agent",
            "tool_calls": [{"name": "Bash", "arguments": {"command": "pytest -q"}, "id": "toolu_1"}],
            "observation": "1 failed, 2 passed", "exit_code": 1,
        })
        self.assertEqual(steps[3], {
            "source": "agent",
            "tool_calls": [{"name": "Read", "arguments": {"file_path": "missing.py"}}],
            "observation": "No such file", "is_error": True,
        })
        # A call with only a command keeps it as its arguments.
        self.assertEqual(steps[4]["tool_calls"], [{"name": "bash", "arguments": {"command": "ls"}}])
        self.assertEqual(steps[4]["observation"], "a.py\nb.py")
        # An error that is not a tool's is the environment's.
        self.assertEqual(steps[5], {
            "source": "environment", "is_error": True, "observation": "model overloaded",
            "error_type": "overloaded",
        })
        self.assertEqual(len(steps), 6)

    def test_outcomes_are_not_invented(self):
        _, row, _ = _row()
        for step in row["steps"]:
            self.assertNotIn("success", step)
        # No exit code was recorded for ls, so none is written.
        self.assertNotIn("exit_code", row["steps"][4])
        self.assertNotIn("is_error", row["steps"][4])

    def test_skipped_events_are_counted(self):
        _, _, summary = _row()
        self.assertEqual(summary.skipped["session_start"], 1)
        self.assertEqual(summary.skipped["session_end"], 1)
        self.assertEqual(summary.skipped["llm_response"], 1)
        lines = summary_lines(summary)
        self.assertIn("Not exported:", lines)
        self.assertIn("tool call 3 (3 with their result or error)", lines)

    def test_a_result_with_no_call_is_a_tool_step(self):
        events = [TraceEvent(EventType.TOOL_RESULT, T0, data={"tool_name": "Bash", "result": "ok"})]
        _, row, _ = _row(events)
        self.assertEqual(row["steps"], [{"source": "tool", "tool_name": "Bash", "observation": "ok"}])
        self.assertEqual(row["question"], "")
        self.assertEqual(row["model_id"], "unknown")

    def test_a_second_outcome_for_one_call_keeps_both(self):
        events = [
            TraceEvent(EventType.TOOL_CALL, T0, event_id="c1",
                       data={"tool_name": "Bash", "tool_use_id": "t1"}),
            TraceEvent(EventType.TOOL_RESULT, T0 + 1, parent_id="c1",
                       data={"tool_use_id": "t1", "result": "first"}),
            TraceEvent(EventType.TOOL_RESULT, T0 + 2, parent_id="c1",
                       data={"tool_use_id": "t1", "result": "second"}),
        ]
        _, row, _ = _row(events)
        texts = [step.get("observation") for step in row["steps"]]
        self.assertIn("first", texts)
        self.assertIn("second", texts)

    def test_ambiguous_outcomes_stay_off_the_call(self):
        # Two results for one call are ambiguous, so neither is the call's.
        events = [
            TraceEvent(EventType.TOOL_CALL, T0, event_id="c1",
                       data={"tool_name": "Bash", "tool_use_id": "t1"}),
            TraceEvent(EventType.TOOL_RESULT, T0 + 1, parent_id="c1", data={"tool_use_id": "t1"}),
            TraceEvent(EventType.TOOL_RESULT, T0 + 2, parent_id="c1", data={"tool_use_id": "t1"}),
        ]
        _, row, summary = _row(events)
        self.assertNotIn("observation", row["steps"][0])
        self.assertEqual(summary.results_on_calls, 0)
        self.assertEqual(summary.steps["tool result (no call)"], 2)
        self.assertIn("tool call 1 (0 with their result or error)", summary_lines(summary))

    def test_an_error_naming_a_call_is_a_tool_outcome(self):
        # As aw-session reads it: a tool_use_id makes an error a tool's, even
        # when no recorded call pairs with it.
        events = [TraceEvent(EventType.ERROR, T0, data={"tool_use_id": "t9", "error": "denied"})]
        _, row, _ = _row(events)
        self.assertEqual(row["steps"], [{"source": "tool", "is_error": True, "observation": "denied"}])

    def test_a_structured_prompt_is_kept_as_json_text(self):
        blocks = [{"type": "text", "text": "fix it"}]
        events = [TraceEvent(EventType.USER_PROMPT, T0, data={"prompt": blocks})]
        _, row, _ = _row(events)
        self.assertEqual(json.loads(row["question"]), blocks)
        self.assertEqual(json.loads(row["steps"][0]["message"]), blocks)

    def test_deeply_nested_data_is_replaced_not_raised(self):
        deep = current = {}
        for _ in range(300):
            current["x"] = {}
            current = current["x"]
        events = [TraceEvent(EventType.TOOL_CALL, T0, data={"tool_name": "t", "arguments": deep})]
        raw, _, summary = _row(events)
        json.loads(raw)
        self.assertEqual(summary.replaced["value nested too deeply"], 1)

    def test_sidechain_steps_name_their_agent(self):
        events = [TraceEvent(EventType.ASSISTANT_RESPONSE, T0,
                             data={"text": "sub", "is_sidechain": True, "agent_id": "a1"})]
        _, row, _ = _row(events)
        self.assertEqual(row["steps"][0]["agent_id"], "a1")

    def test_text_utf8_cannot_encode_is_replaced_and_counted(self):
        events = [
            TraceEvent(EventType.USER_PROMPT, T0, data={"prompt": "bad \ud800 text"}),
            TraceEvent(EventType.TOOL_CALL, T0 + 1, data={
                "tool_name": "calc", "arguments": {"x": float("nan")},
            }),
        ]
        raw, row, summary = _row(events)
        raw.decode("utf-8")
        self.assertEqual(row["question"], "bad � text")
        self.assertIsNone(row["steps"][1]["tool_calls"][0]["arguments"]["x"])
        self.assertEqual(summary.replaced, {"lone surrogate": 2, "non-finite number": 1})
        self.assertIn("Replaced:", summary_lines(summary))

    def test_events_without_a_data_object_are_counted(self):
        event = TraceEvent(EventType.USER_PROMPT, T0)
        event.data = ["not", "an", "object"]
        _, row, summary = _row([event])
        self.assertEqual(row["steps"], [])
        self.assertEqual(summary.skipped["user_prompt (no data object)"], 1)


class TestReviewChecks(unittest.TestCase):
    def _findings(self, status, confidence, detail="detail"):
        return [
            SimpleNamespace(name="rationale", status="present", confidence="high", detail=""),
            SimpleNamespace(name="scope", status="present", confidence="medium", detail=""),
            SimpleNamespace(name="validation", status=status, confidence=confidence, detail=detail),
            SimpleNamespace(name="stewardship", status="present", confidence="medium", detail=""),
            SimpleNamespace(name="evidence", status="present", confidence="high", detail=""),
        ]

    def test_present_medium_or_high_is_pass(self):
        for confidence in ("medium", "high"):
            with self.subTest(confidence=confidence):
                label, checks = review_checks(self._findings("present", confidence), {})
                self.assertEqual(label, "pass")
                self.assertEqual(checks["label"], "pass")
                self.assertNotIn("reason", checks)
                self.assertEqual(checks["integrity"], {})
                self.assertEqual(
                    [item["name"] for item in checks["findings"]],
                    ["rationale", "scope", "validation", "stewardship", "evidence"],
                )
                validation = [
                    item for item in checks["findings"] if item["name"] == "validation"
                ][0]
                self.assertEqual(
                    validation,
                    {"name": "validation", "status": "present", "confidence": confidence},
                )

    def test_missing_and_partial_are_fail(self):
        for status in ("missing", "partial"):
            with self.subTest(status=status):
                label, checks = review_checks(self._findings(status, "medium"), {})
                self.assertEqual(label, "fail")
                self.assertNotIn("reason", checks)

    def test_inconclusive_has_no_label_and_records_the_reason(self):
        label, checks = review_checks(
            self._findings("inconclusive", "low", "No tool calls captured."), {},
        )
        self.assertIsNone(label)
        self.assertIsNone(checks["label"])
        self.assertEqual(checks["reason"], "No tool calls captured.")

    def test_present_at_low_confidence_has_no_label(self):
        label, checks = review_checks(self._findings("present", "low"), {})
        self.assertIsNone(label)
        self.assertIn("low confidence", checks["reason"])

    def test_integrity_facts_withhold_pass(self):
        label, checks = review_checks(
            self._findings("present", "high"),
            {"weakened_retry": {"from": 20, "to": 3}},
        )
        self.assertIsNone(label)
        self.assertEqual(checks["integrity"], {"weakened_retry": {"from": 20, "to": 3}})
        self.assertIn("weakened_retry", checks["reason"])

    def test_integrity_check_is_empty_for_now(self):
        self.assertEqual(integrity_facts(_session()), {})


class TestChecksFile(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(checks_path_for("rollouts.jsonl"), "rollouts.checks.json")
        self.assertEqual(checks_path_for(""), CHECKS_FILENAME)

    def test_merges_by_problem_id(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "rollouts.checks.json"
        write_checks(path, "s1", {"label": "pass"})
        write_checks(path, "s2", {"label": "fail"})
        write_checks(path, "s1", {"label": "fail"})
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(sorted(data), ["s1", "s2"])
        self.assertEqual(data["s1"], {"label": "fail"})
        self.assertEqual(data["s2"], {"label": "fail"})

    def test_refuses_a_file_that_is_not_a_json_object(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "rollouts.checks.json"
        path.write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(ValueError):
            write_checks(path, "s1", {"label": "pass"})
        path.write_text("not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            write_checks(path, "s1", {"label": "pass"})

    def test_read_checks_returns_an_empty_mapping_for_a_missing_file(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "rollouts.checks.json"
        self.assertEqual(read_checks(path), {})
        self.assertFalse(path.exists())
        write_checks(path, "s1", {"label": "pass"})
        self.assertEqual(read_checks(path), {"s1": {"label": "pass"}})

    def test_a_failed_write_keeps_the_earlier_entries(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "rollouts.checks.json"
        write_checks(path, "s1", {"label": "pass"})
        before = path.read_text(encoding="utf-8")
        for checks in ({"label": float("nan")}, {"label": "\ud800"}):
            with self.subTest(checks=checks):
                with self.assertRaises(ValueError):
                    write_checks(path, "s2", checks)
                self.assertEqual(path.read_text(encoding="utf-8"), before)
        # The temporary file a failed write staged is removed too.
        self.assertEqual(sorted(p.name for p in tmp.iterdir()), [path.name])

    def test_refuses_a_symlinked_side_file(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        target = tmp / "real.json"
        target.write_text("{}", encoding="utf-8")
        link = tmp / "rollouts.checks.json"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError) as exc:  # pragma: no cover - Windows
            self.skipTest(f"symlinks unavailable: {exc}")
        with self.assertRaises(ValueError):
            write_checks(link, "s1", {"label": "pass"})
        self.assertEqual(target.read_text(encoding="utf-8"), "{}")


class TestAutoFALoaderShape(unittest.TestCase):
    """The keys AutoFA's generic JSONL loader reads (gym_adapter._from_parsed)."""

    def test_loader_keys(self):
        _, row, _ = _row(label="fail")
        self.assertIsInstance(row["problem_id"], str)
        self.assertIsInstance(row["run_idx"], int)
        self.assertGreaterEqual(row["run_idx"], 0)
        self.assertIsInstance(row["is_correct"], bool)
        self.assertIsInstance(row["question"], str)
        self.assertIsInstance(row["steps"], list)
        for step in row["steps"]:
            self.assertIsInstance(step, dict)
            for call in step.get("tool_calls", []):
                self.assertTrue(call["name"])
                self.assertIn("arguments", call)
        # "ATIF" in the schema version would switch AutoFA to another dialect.
        self.assertNotIn("ATIF", row["schema_version"].upper())


class TestCli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.trace = self.tmp / "traces"
        store = TraceStore(str(self.trace), use_workspace_env=False)
        meta = SessionMeta(agent_name="claude-code")
        store.create_session(meta)
        events = _session()
        for event in events:
            event.session_id = meta.session_id
        store.append_events(meta.session_id, events)
        self.sid = meta.session_id

    def _args(self, *flags):
        return self._args_for(self.sid, *flags)

    def _args_for(self, session_id, *flags):
        return build_parser().parse_args(
            ["--trace-dir", str(self.trace), "export", session_id, "--format", "autofa", *flags]
        )

    def _add_session(self, events):
        store = TraceStore(str(self.trace), use_workspace_env=False)
        meta = SessionMeta(agent_name="claude-code")
        store.create_session(meta)
        for event in events:
            event.session_id = meta.session_id
        store.append_events(meta.session_id, events)
        return meta.session_id

    def _export(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cmd_export(args)
        return code, out.getvalue(), err.getvalue()

    def test_stdout(self):
        code, out, err = self._export(self._args("--label", "fail"))
        self.assertEqual(code, 0)
        row = json.loads(out)
        self.assertEqual(row["problem_id"], self.sid)
        self.assertIs(row["is_correct"], False)
        self.assertTrue(err.startswith("AutoFA row written to stdout (experimental)\n"), err)

    def test_output_file(self):
        path = self.tmp / "rows.jsonl"
        code, out, err = self._export(self._args("--label", "pass", "--output", str(path)))
        self.assertEqual((code, out), (0, ""))
        self.assertTrue(err.startswith(f"AutoFA row written to {path} (experimental)\n"), err)
        self.assertIs(json.loads(path.read_bytes())["is_correct"], True)

    def test_rows_append_into_one_dataset(self):
        lines = []
        for label in ("pass", "fail"):
            code, out, _ = self._export(self._args("--label", label))
            self.assertEqual(code, 0)
            lines.append(out)
        rows = [json.loads(line) for line in "".join(lines).splitlines()]
        self.assertEqual([row["is_correct"] for row in rows], [True, False])

    def test_label_needs_the_autofa_format(self):
        args = build_parser().parse_args(
            ["--trace-dir", str(self.trace), "export", self.sid, "--label", "fail"]
        )
        self.assertEqual(self._export(args), (1, "", "--label is used only with --format autofa\n"))

    def test_label_choices(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self._args("--label", "maybe")

    def test_anonymize_is_refused(self):
        path = self.tmp / "out.jsonl"
        code, out, err = self._export(self._args("--anonymize", "--output", str(path)))
        self.assertEqual(
            (code, out, err),
            (1, "", "--anonymize is not used with --format autofa; "
                    "use --format json, ocsf or atif\n"),
        )
        self.assertFalse(path.exists())

    def test_non_object_event_data_is_refused_in_one_line(self):
        events = self.trace / self.sid / "events.ndjson"
        line = json.dumps({"event_type": "tool_call", "timestamp": T0, "event_id": "x",
                           "session_id": self.sid, "data": ["not", "an", "object"]})
        with open(events, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = _run_handler(self._args(), cmd_export)
        self.assertEqual(code, 1)
        self.assertTrue(err.getvalue().startswith("Error: "), err.getvalue())

    def test_label_from_review_fail_writes_checks_next_to_output(self):
        path = self.tmp / "rows.jsonl"
        code, out, err = self._export(self._args("--label-from", "review", "--output", str(path)))
        self.assertEqual((code, out), (0, ""))
        self.assertTrue(err.startswith(f"AutoFA row written to {path} (experimental)\n"), err)
        row = json.loads(path.read_bytes())
        self.assertIs(row["is_correct"], False)
        self.assertEqual(row["reward"], 0.0)
        checks_file = self.tmp / "rows.checks.json"
        checks = json.loads(checks_file.read_text(encoding="utf-8"))[self.sid]
        self.assertEqual(checks["label"], "fail")
        self.assertEqual(checks["integrity"], {})
        self.assertNotIn("reason", checks)
        # The same deterministic findings as `review SESSION`.
        findings = review_session_findings(
            TraceStore(str(self.trace), use_workspace_env=False), self.sid,
        )
        self.assertEqual(
            checks["findings"],
            [{"name": f.name, "status": f.status, "confidence": f.confidence} for f in findings],
        )
        self.assertIn("label: fail (from review)", err)
        self.assertIn(f"Checks: {checks_file} (keyed by problem_id)", err)
        self.assertNotIn("Pass --label pass", err)

    def test_label_from_review_pass(self):
        sid = self._add_session(_passing_session(exit_code=0))
        path = self.tmp / "rows.jsonl"
        code, out, err = self._export(
            self._args_for(sid, "--label-from", "review", "--output", str(path)),
        )
        self.assertEqual((code, out), (0, ""))
        row = json.loads(path.read_bytes())
        self.assertIs(row["is_correct"], True)
        self.assertEqual(row["reward"], 1.0)
        checks = json.loads((self.tmp / "rows.checks.json").read_text(encoding="utf-8"))[sid]
        self.assertEqual(checks["label"], "pass")
        validation = [item for item in checks["findings"] if item["name"] == "validation"][0]
        self.assertEqual((validation["status"], validation["confidence"]), ("present", "high"))
        self.assertIn("label: pass (from review)", err)

    def test_label_from_review_passes_on_a_runner_summary_at_medium(self):
        sid = self._add_session(_passing_session(exit_code=None))
        previous = os.getcwd()
        os.chdir(self.tmp)
        try:
            code, out, err = self._export(self._args_for(sid, "--label-from", "review"))
        finally:
            os.chdir(previous)
        self.assertEqual(code, 0)
        self.assertIs(json.loads(out)["is_correct"], True)
        checks_file = self.tmp / CHECKS_FILENAME
        checks = json.loads(checks_file.read_text(encoding="utf-8"))[sid]
        validation = [item for item in checks["findings"] if item["name"] == "validation"][0]
        self.assertEqual(
            (validation["status"], validation["confidence"]), ("present", "medium"),
        )
        self.assertIn(f"Checks: {CHECKS_FILENAME} (keyed by problem_id)", err)

    def test_label_from_review_missing_is_fail(self):
        sid = self._add_session(_read_only_session())
        path = self.tmp / "rows.jsonl"
        code, out, _ = self._export(
            self._args_for(sid, "--label-from", "review", "--output", str(path)),
        )
        self.assertEqual((code, out), (0, ""))
        row = json.loads(path.read_bytes())
        self.assertIs(row["is_correct"], False)
        checks = json.loads((self.tmp / "rows.checks.json").read_text(encoding="utf-8"))[sid]
        validation = [item for item in checks["findings"] if item["name"] == "validation"][0]
        self.assertEqual((validation["status"], validation["confidence"]), ("missing", "medium"))

    def test_label_from_review_inconclusive_leaves_outcome_unknown(self):
        sid = self._add_session(_no_tools_session())
        previous = os.getcwd()
        os.chdir(self.tmp)
        try:
            code, out, err = self._export(self._args_for(sid, "--label-from", "review"))
        finally:
            os.chdir(previous)
        self.assertEqual(code, 0)
        row = json.loads(out)
        self.assertNotIn("is_correct", row)
        self.assertNotIn("reward", row)
        checks = json.loads((self.tmp / CHECKS_FILENAME).read_text(encoding="utf-8"))[sid]
        self.assertIsNone(checks["label"])
        self.assertEqual(
            checks["reason"], "No tool calls captured, so test runs cannot be assessed.",
        )
        self.assertIn(
            "label: none (from review: No tool calls captured, so test runs cannot be assessed.)",
            err,
        )
        self.assertNotIn("Pass --label pass", err)

    def test_checks_file_merges_sessions_by_problem_id(self):
        sid2 = self._add_session(_passing_session())
        path = self.tmp / "rows.jsonl"
        first = self._export(self._args("--label-from", "review", "--output", str(path)))
        second = self._export(
            self._args_for(sid2, "--label-from", "review", "--output", str(path)),
        )
        self.assertEqual((first[0], second[0]), (0, 0))
        checks = json.loads((self.tmp / "rows.checks.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(checks), sorted([self.sid, sid2]))
        self.assertEqual(checks[self.sid]["label"], "fail")
        self.assertEqual(checks[sid2]["label"], "pass")

    def test_a_corrupt_checks_file_is_an_error(self):
        path = self.tmp / "rows.jsonl"
        bad = self.tmp / "rows.checks.json"
        for content in ("not json", "[1, 2]"):
            with self.subTest(checks_file=content):
                bad.write_text(content, encoding="utf-8")
                code, out, err = self._export(
                    self._args("--label-from", "review", "--output", str(path)),
                )
                self.assertEqual((code, out), (1, ""))
                self.assertIn(f"Error: checks file {bad}: ", err)
                # No row is written, so a rerun after fixing the file appends once.
                self.assertFalse(path.exists())
                self.assertEqual(bad.read_text(encoding="utf-8"), content)

    def test_a_corrupt_checks_file_leaves_an_earlier_dataset_alone(self):
        path = self.tmp / "rows.jsonl"
        earlier = '{"problem_id": "earlier"}\n'
        path.write_text(earlier, encoding="utf-8")
        bad = self.tmp / "rows.checks.json"
        bad.write_text("not json", encoding="utf-8")
        code, out, err = self._export(
            self._args("--label-from", "review", "--output", str(path)),
        )
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"Error: checks file {bad}: ", err)
        self.assertEqual(path.read_text(encoding="utf-8"), earlier)

    def test_a_checks_file_that_cannot_be_read_writes_no_row(self):
        path = self.tmp / "rows.jsonl"
        bad = self.tmp / "rows.checks.json"
        bad.mkdir()
        code, out, err = self._export(
            self._args("--label-from", "review", "--output", str(path)),
        )
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"Error: checks file {bad}: ", err)
        self.assertFalse(path.exists())

    def test_a_corrupt_checks_file_writes_no_row_to_stdout(self):
        bad = self.tmp / CHECKS_FILENAME
        bad.write_text("[1, 2]", encoding="utf-8")
        previous = os.getcwd()
        os.chdir(self.tmp)
        try:
            code, out, err = self._export(self._args("--label-from", "review"))
        finally:
            os.chdir(previous)
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"Error: checks file {CHECKS_FILENAME}: ", err)
        self.assertNotIn("AutoFA row written", err)
        self.assertEqual(bad.read_text(encoding="utf-8"), "[1, 2]")

    def test_no_checks_file_without_label_from(self):
        path = self.tmp / "rows.jsonl"
        code, _, _ = self._export(self._args("--label", "fail", "--output", str(path)))
        self.assertEqual(code, 0)
        self.assertFalse((self.tmp / "rows.checks.json").exists())

    def test_label_and_label_from_conflict(self):
        self.assertEqual(
            self._export(self._args("--label", "fail", "--label-from", "review")),
            (1, "", "--label and --label-from cannot be used together\n"),
        )

    def test_label_from_needs_the_autofa_format(self):
        args = build_parser().parse_args(
            ["--trace-dir", str(self.trace), "export", self.sid, "--label-from", "review"]
        )
        self.assertEqual(
            self._export(args), (1, "", "--label-from is used only with --format autofa\n"),
        )

    def test_label_from_choices(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self._args("--label-from", "maybe")

    def test_namespace_without_label_still_works(self):
        # Callers that build the Namespace by hand, as older tests do, have no label.
        args = argparse.Namespace(
            trace_dir=str(self.trace), session_id=self.sid, format="autofa", output="",
            endpoint=None, header=[], protocol=None, agent_id=None, scores=False,
            metrics=False, backend=None, anonymize=False, include_subagents=False,
            service_name="agent-strace", since=None, until=None, all=False,
        )
        code, out, _ = self._export(args)
        self.assertEqual(code, 0)
        self.assertNotIn("is_correct", json.loads(out))


if __name__ == "__main__":
    unittest.main()
