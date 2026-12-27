"""Tests for exporting a session as an ATIF v2.0 trajectories document."""

import contextlib
import dataclasses
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import atif_export
from agent_trace.atif_export import (
    DOCUMENT_TYPE,
    EXTENSION_NAMESPACE,
    MAX_INLINE_BYTES,
    MAX_RECORD_BYTES,
    SCHEMA_VERSION,
    RecordTooLarge,
    final_metrics,
    session_to_atif,
    summary_lines,
)
from agent_trace.cli import _run_handler, build_parser, cmd_export
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

T0 = 1797393700.0  # 2026-12-16T04:01:40Z
# The extension namespace forms ATIF v2.0 accepts: reverse-DNS or a URI.
NAMESPACE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)+$")
TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
SOURCES = {"system", "user", "agent"}
STOP_REASONS = {"completed", "tools", "max_tokens", "context_limit", "refused", "cancelled",
                "errored", "timed_out"}
STATUSES = {"running", "completed", "failed", "cancelled", "max_steps", "context_limit"}
INT64_MAX = 2**63 - 1
# SPEC.md: readers must take NDJSON lines of at least 16 MiB.
LINE_FLOOR = 16 * 1024 * 1024


def _session():
    return [
        TraceEvent(EventType.SESSION_START, T0, data={
            "provider": "claude-code", "model": "claude-sonnet-4-6", "agent_version": "2.1.0",
        }),
        TraceEvent(EventType.USER_PROMPT, T0 + 1, event_id="p1", data={"prompt": "run the tests"}),
        TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 2, event_id="a1",
                   data={"text": "Running them now."}),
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
        TraceEvent(EventType.LLM_RESPONSE, T0 + 9, event_id="l1",
                   data={"input_tokens": 10, "output_tokens": 5}),
        TraceEvent(EventType.ERROR, T0 + 10, event_id="e2", data={
            "error": "model overloaded", "error_type": "overloaded",
        }),
        TraceEvent(EventType.SESSION_END, T0 + 11, data={"status": "completed"}),
    ]


def _start(**data):
    return TraceEvent(EventType.SESSION_START, T0, data={"provider": "claude-code", **data})


def _export(events, meta=None, **kwargs):
    meta = meta or SessionMeta(session_id="sess-1", agent_name="claude-code")
    raw, summary = session_to_atif(events, meta, session_id=meta.session_id, **kwargs)
    return raw, summary


# Free-form JSON, where null is a value like any other.
FREE_FORM = {"data", "arguments"}


def _nulls(value, path="$"):
    """Return the paths of the explicit nulls in ``value`` outside free-form JSON."""
    if value is None:
        return [path]
    if isinstance(value, dict):
        return [found for key, item in value.items() if key not in FREE_FORM
                for found in _nulls(item, f"{path}.{key}")]
    if isinstance(value, list):
        return [found for index, item in enumerate(value)
                for found in _nulls(item, f"{path}[{index}]")]
    return []


def _extension_keys(value):
    """Yield every key used under an ``extensions`` object in ``value``."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "extensions" and isinstance(item, dict):
                yield from item
            yield from _extension_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _extension_keys(item)


def _times(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("start_time", "end_time") and isinstance(item, str):
                yield item
            else:
                yield from _times(item)
    elif isinstance(value, list):
        for item in value:
            yield from _times(item)


class _Document:
    """A parsed export, after the structural checks every document must pass."""

    def __init__(self, test, raw):
        test.assertIsInstance(raw, bytes)
        text = raw.decode("utf-8")
        test.assertTrue(text.endswith("\n"))
        lines = text.split("\n")[:-1]
        self.records = [json.loads(line, parse_constant=test.fail) for line in lines]
        header = self.records[0]
        test.assertEqual(header["type"], "meta")
        test.assertEqual(header["meta"]["schema_version"], SCHEMA_VERSION)
        test.assertEqual(header["meta"]["document_type"], DOCUMENT_TYPE)
        self.meta = header["meta"]
        self.trajectories = {}
        self.steps = {}
        order = []
        for record in self.records[1:]:
            test.assertIn(record["type"], ("trajectory", "step"))
            test.assertEqual(set(record) - {"type", "session_id", "trajectory_id", record["type"]},
                             set())
            trajectory_id = record["trajectory_id"]
            if record["type"] == "trajectory":
                test.assertNotIn(trajectory_id, self.trajectories)
                self.trajectories[trajectory_id] = record["trajectory"]
                self.steps[trajectory_id] = []
                order.append(trajectory_id)
            else:
                # A trajectory's steps follow its trajectory record.
                test.assertEqual(trajectory_id, order[-1])
                self.steps[trajectory_id].append(record["step"])
        for record in self.records:
            test.assertEqual(_nulls(record), [], record)
            for key in _extension_keys(record):
                test.assertRegex(key, NAMESPACE)
            for moment in _times(record):
                test.assertRegex(moment, TIMESTAMP)
        manifest = self.meta["manifest"]["trajectories"]
        test.assertEqual([entry["trajectory_id"] for entry in manifest], order)
        for trajectory_id in order:
            self._check_trajectory(test, trajectory_id)

    def _check_trajectory(self, test, trajectory_id):
        trajectory = self.trajectories[trajectory_id]
        steps = self.steps[trajectory_id]
        test.assertIn("name", trajectory["agent"])
        test.assertEqual(trajectory["step_count"], len(steps))
        if steps:
            test.assertEqual(trajectory["first_step_id"], 1)
        else:
            test.assertNotIn("first_step_id", trajectory)
        if "status" in trajectory:
            test.assertIn(trajectory["status"], STATUSES)
        test.assertEqual([step["step_id"] for step in steps], list(range(1, len(steps) + 1)))
        action_ids = []
        event_ids = []
        for step in steps:
            test.assertIn(step["source"], SOURCES)
            event_ids.extend(step.get("event_ids", []))
            if "stop_reason" in step:
                test.assertIn(step["stop_reason"], STOP_REASONS)
            if step.get("start_time") and step.get("end_time"):
                test.assertLessEqual(step["start_time"], step["end_time"])
            actions = step.get("actions", [])
            ids = [action["action_id"] for action in actions]
            action_ids.extend(ids)
            markers = [part["action_id"] for part in step.get("content", [])
                       if part["type"] == "action"]
            test.assertEqual(markers, ids)
            for part in step.get("content", []):
                test.assertIn(part["type"], ("text", "reasoning", "data", "action"))
                payload = "action_id" if part["type"] == "action" else part["type"]
                test.assertEqual(set(part) - {"type", "modified_fields"}, {payload})
            if actions:
                test.assertEqual(step["source"], "agent")
            for action in actions:
                test.assertEqual(action["type"], "tool")
                test.assertTrue(action["name"])
                if "arguments" in action:
                    test.assertIsInstance(action["arguments"], dict)
                if action.get("start_time") and action.get("end_time"):
                    test.assertLessEqual(action["start_time"], action["end_time"])
            metrics = step.get("metrics", {})
            for key, needs in (("cache_read_tokens", "input_tokens"),
                               ("cache_write_tokens", "input_tokens"),
                               ("reasoning_tokens", "output_tokens")):
                if key in metrics:
                    test.assertIn(needs, metrics)
            for value in metrics.values():
                if isinstance(value, int):
                    test.assertTrue(0 <= value <= INT64_MAX)
        test.assertEqual(len(action_ids), len(set(action_ids)), "action IDs are unique")
        test.assertEqual(len(event_ids), len(set(event_ids)), "event IDs are unique")
        # The rollup is the one ATIF derives from the steps.
        derived = final_metrics(steps, trajectory.get("start_time"), trajectory.get("end_time"))
        if "final_metrics" in trajectory and derived is not None:
            mine = dict(trajectory["final_metrics"])
            if mine.get("cost_source") == "reported":
                mine.pop("total_cost_usd", None)
                mine.pop("cost_source", None)
                derived.pop("total_cost_usd", None)
                derived.pop("cost_source", None)
            test.assertEqual(mine, derived)

    @property
    def root(self):
        return next(iter(self.trajectories.values()))

    @property
    def root_steps(self):
        return next(iter(self.steps.values()))


class _Case(unittest.TestCase):
    def doc(self, events, meta=None, **kwargs):
        raw, summary = _export(events, meta, **kwargs)
        self.summary = summary
        return _Document(self, raw)

    def actions(self, document):
        return [action for step in document.root_steps for action in step.get("actions", [])]


class TestDocument(_Case):
    def test_header_and_manifest(self):
        document = self.doc(_session())
        self.assertEqual(
            document.meta["extensions"],
            {EXTENSION_NAMESPACE: {"exporter_version": atif_export.__version__}},
        )
        entry = document.meta["manifest"]["trajectories"][0]
        self.assertEqual(entry["type"], "trajectory")
        self.assertEqual(entry["trajectory_id"], "sess-1")
        preview = entry["trajectory"]
        self.assertEqual(preview["agent"], {"name": "claude-code",
                                            "model": {"name": "claude-sonnet-4-6"}})
        for key in ("status", "step_count", "first_step_id", "start_time", "end_time",
                    "final_metrics"):
            self.assertEqual(preview[key], document.root[key])
        self.assertNotIn("environments", preview)

    def test_output_is_deterministic(self):
        self.assertEqual(_export(_session())[0], _export(_session())[0])

    def test_trajectory(self):
        root = self.doc(_session()).root
        self.assertEqual(root["agent"], {
            "name": "claude-code", "version": "2.1.0", "model": {"name": "claude-sonnet-4-6"},
        })
        self.assertEqual(root["status"], "completed")
        self.assertEqual(root["start_time"], "2026-12-16T04:01:41.000Z")
        self.assertEqual(root["end_time"], "2026-12-16T04:01:50.000Z")
        self.assertNotIn("parent_trajectory_id", root)

    def test_steps(self):
        steps = self.doc(_session()).root_steps
        self.assertEqual([step["source"] for step in steps],
                         ["user", "agent", "agent", "agent", "agent", "system"])
        self.assertEqual(steps[0]["content"], [{"type": "text", "text": "run the tests"}])
        self.assertEqual(steps[0]["event_ids"], ["p1"])
        first = steps[1]
        self.assertEqual(first["content"], [
            {"type": "text", "text": "Running them now."},
            {"type": "action", "action_id": "toolu_1"},
        ])
        # A result's event ID is on its action, as in the specification's example.
        self.assertEqual(first["event_ids"], ["a1", "c1"])
        self.assertEqual(steps[5]["error"], {"code": "overloaded", "message": "model overloaded"})

    def test_a_tool_result_is_its_calls_output(self):
        bash, read, ls = self.actions(self.doc(_session()))
        self.assertEqual(bash["action_id"], "toolu_1")
        self.assertEqual(bash["event_ids"], ["c1", "r1"])
        self.assertEqual(bash["arguments"], {"command": "pytest -q"})
        self.assertEqual(bash["output"], [{"type": "text", "text": "1 failed, 2 passed"}])
        self.assertIs(bash["errored"], True)
        self.assertNotIn("error", bash)
        self.assertEqual(bash["canonical"], {
            "type": "shell_command", "shell_command": {"command": "pytest -q", "exit_code": 1},
        })
        self.assertEqual(bash["start_time"], "2026-12-16T04:01:43.000Z")
        self.assertEqual(bash["end_time"], "2026-12-16T04:01:44.000Z")
        self.assertEqual(read["action_id"], "c2")
        self.assertIs(read["errored"], True)
        self.assertEqual(read["error"], {"message": "No such file"})
        self.assertNotIn("output", read)
        self.assertEqual(ls["arguments"], {"command": "ls"})
        self.assertNotIn("errored", ls)
        self.assertEqual(ls["canonical"]["shell_command"], {"command": "ls"})

    def test_a_call_after_a_result_is_a_new_step(self):
        steps = self.doc(_session()).root_steps
        self.assertEqual([[action["name"] for action in step.get("actions", [])]
                          for step in steps], [[], ["Bash"], ["Read"], ["bash"], [], []])

    def test_outcomes_are_not_invented(self):
        events = [
            _start(),
            TraceEvent(EventType.TOOL_CALL, T0 + 1, event_id="c1", data={"tool_name": "Bash",
                                                                         "arguments": {}}),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 2, data={"text": "done"}),
        ]
        document = self.doc(events)
        action = self.actions(document)[0]
        self.assertEqual(set(action), {"action_id", "event_ids", "type", "name", "arguments",
                                       "start_time"})
        self.assertNotIn("status", document.root)
        self.assertNotIn("final_metrics", document.root)
        self.assertIn(
            "  Status: not recorded (no final session_end), so ATIF derives it from the last step\n",
            summary_lines(self.summary),
        )

    def test_skipped_events_are_counted(self):
        events = _session() + [
            TraceEvent(EventType.FILE_READ, T0 + 12, data={"path": "a.py"}),
            TraceEvent(EventType.DECISION, T0 + 12, data={"choice": "x"}),
            TraceEvent(EventType.LLM_REQUEST, T0 + 12, data={"model": "m"}),
        ]
        self.doc(events)
        self.assertEqual(self.summary.skipped["file_read"], 1)
        self.assertEqual(self.summary.skipped["decision"], 1)
        self.assertEqual(self.summary.skipped["llm_request (no linked response)"], 1)
        text = summary_lines(self.summary)
        self.assertIn("6 steps (agent 4, system 1, user 1), 3 actions (3 with their result or "
                      "error)\n", text)
        self.assertIn("Not exported: ", text)


class TestFolding(_Case):
    def test_one_message_id_is_one_step(self):
        events = [
            _start(),
            TraceEvent(EventType.TOOL_CALL, T0 + 1, data={
                "tool_name": "Read", "arguments": {"file_path": "a"}, "message_id": "msg_1",
            }),
            TraceEvent(EventType.TOOL_CALL, T0 + 1, data={
                "tool_name": "Read", "arguments": {"file_path": "b"}, "message_id": "msg_1",
            }),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 2, data={
                "text": "Reading both.", "message_id": "msg_1", "stop_reason": "tool_use",
                "usage": {"input_tokens": 5, "output_tokens": 3},
            }),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 3, data={
                "text": "Done.", "message_id": "msg_2", "stop_reason": "end_turn",
            }),
        ]
        steps = self.doc(events).root_steps
        self.assertEqual(len(steps), 2)
        self.assertEqual([part["type"] for part in steps[0]["content"]],
                         ["action", "action", "text"])
        self.assertEqual(steps[0]["stop_reason"], "tools")
        self.assertEqual(steps[0]["metrics"], {"input_tokens": 5, "output_tokens": 3,
                                               "response_id": "msg_1"})
        self.assertEqual(steps[1]["stop_reason"], "completed")

    def test_responses_whose_ids_are_one_once_cleaned_keep_their_own_response_id(self):
        def response(offset, message_id, text):
            return TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + offset, data={
                "text": text, "message_id": message_id, "stop_reason": "tool_use",
                "usage": {"input_tokens": 5, "output_tokens": 3},
            })

        def call(offset, message_id, path):
            return TraceEvent(EventType.TOOL_CALL, T0 + offset, data={
                "tool_name": "Read", "arguments": {"file_path": path}, "message_id": message_id,
            })

        events = [
            _start(),
            # One response, msg_1, over a call and two texts: one step, one response_id.
            call(1, "msg_1", "a"), response(2, "msg_1", "Reading a."),
            response(3, "msg_1", "Still reading."),
            # msg\ud801 is seen first, in a call, so it keeps the plain ID.
            call(4, "msg\ud801", "b"), response(5, "msg\ud800", "Reading c."),
            response(6, "msg\ud801", "Reading b."), response(7, "msg\ufffd", "Reading d."),
        ]
        steps = self.doc(events).root_steps
        self.assertEqual(
            [(step["metrics"]["response_id"], [part.get("text") for part in step["content"]])
             for step in steps],
            [("msg_1", [None, "Reading a.", "Still reading."]),
             ("msg\ufffd", [None, "Reading b."]),
             ("msg\ufffd#2", ["Reading c."]),
             ("msg\ufffd#3", ["Reading d."])],
        )

    def test_two_texts_without_ids_are_two_steps(self):
        events = [
            _start(),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 1, data={"text": "one"}),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 2, data={"text": "two"}),
        ]
        self.assertEqual(len(self.doc(events).root_steps), 2)

    def test_usage_after_text_joins_the_step(self):
        events = [
            _start(),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 1, data={"text": "one"}),
            TraceEvent(EventType.LLM_RESPONSE, T0 + 2,
                       data={"input_tokens": 4, "output_tokens": 2}),
        ]
        steps = self.doc(events).root_steps
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["metrics"], {"input_tokens": 4, "output_tokens": 2})

    def test_a_finished_step_is_not_reopened(self):
        events = [
            _start(),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 1, data={"text": "done",
                                                                   "stop_reason": "end_turn"}),
            TraceEvent(EventType.TOOL_CALL, T0 + 2, data={"tool_name": "Bash",
                                                          "arguments": {"command": "ls"}}),
        ]
        steps = self.doc(events).root_steps
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0]["stop_reason"], "completed")

    def test_empty_events_are_skipped(self):
        events = [
            _start(),
            TraceEvent(EventType.USER_PROMPT, T0 + 1, data={"prompt": ""}),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 2, data={}),
        ]
        document = self.doc(events)
        self.assertEqual(document.root["step_count"], 0)
        self.assertNotIn("first_step_id", document.root)
        self.assertEqual(self.summary.skipped["user_prompt (no prompt text)"], 1)
        self.assertEqual(self.summary.skipped["assistant_response (no text or usage)"], 1)

    def test_compaction_summary_is_a_system_step(self):
        events = [
            _start(),
            TraceEvent(EventType.USER_PROMPT, T0 + 1, data={
                "prompt": "Summary: tests fixed.", "is_compaction_summary": True,
            }),
        ]
        step = self.doc(events).root_steps[0]
        self.assertEqual(step["source"], "system")
        self.assertEqual(step["compaction"], {"summary": "Summary: tests fixed."})
        self.assertNotIn("content", step)

    def test_prompt_blocks(self):
        events = [
            _start(),
            TraceEvent(EventType.USER_PROMPT, T0 + 1, data={"prompt": [
                {"type": "text", "text": "look"}, {"type": "text", "text": "here"},
            ]}),
            TraceEvent(EventType.USER_PROMPT, T0 + 2, data={"prompt": {"form": {"a": 1}}}),
            TraceEvent(EventType.USER_PROMPT, T0 + 3, data={"prompt": [1, "x"]}),
        ]
        steps = self.doc(events).root_steps
        self.assertEqual(steps[0]["content"], [{"type": "text", "text": "look"},
                                               {"type": "text", "text": "here"}])
        self.assertEqual(steps[1]["content"], [{"type": "data", "data": {"form": {"a": 1}}}])
        self.assertEqual(steps[2]["content"], [{"type": "text", "text": '[1, "x"]'}])

    def test_reasoning_is_a_reasoning_part(self):
        events = [_start(), TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 1, data={
            "reasoning": "think", "text": "answer",
        })]
        self.assertEqual(self.doc(events).root_steps[0]["content"], [
            {"type": "reasoning", "reasoning": {"text": "think"}},
            {"type": "text", "text": "answer"},
        ])


class TestActions(_Case):
    def test_a_result_with_no_call_is_its_own_action(self):
        events = [_start(), TraceEvent(EventType.TOOL_RESULT, T0 + 1, event_id="r9", data={
            "tool_name": "Grep", "result": "x",
        })]
        document = self.doc(events)
        action = self.actions(document)[0]
        self.assertEqual((action["action_id"], action["name"]), ("r9", "Grep"))
        self.assertNotIn("arguments", action)
        self.assertEqual(self.summary.unpaired_outcomes, 1)
        self.assertIn("1 tool results or errors had no call to pair with",
                      summary_lines(self.summary))

    def test_ambiguous_outcomes_stay_off_the_call(self):
        events = [
            _start(),
            TraceEvent(EventType.TOOL_CALL, T0 + 1, event_id="c1", data={"tool_name": "Bash",
                                                                         "tool_use_id": "t1"}),
            TraceEvent(EventType.TOOL_RESULT, T0 + 2, event_id="r1", parent_id="c1",
                       data={"result": "first", "tool_use_id": "t1"}),
            TraceEvent(EventType.TOOL_RESULT, T0 + 3, event_id="r2", parent_id="c1",
                       data={"result": "second", "tool_use_id": "t1"}),
        ]
        # Two results claim one call, so the pairing gives it neither.
        actions = self.actions(self.doc(events))
        self.assertEqual([action["action_id"] for action in actions], ["t1", "r1", "r2"])
        self.assertNotIn("output", actions[0])
        self.assertEqual([action["output"][0]["text"] for action in actions[1:]],
                         ["first", "second"])
        self.assertEqual(self.summary.unpaired_outcomes, 2)

    def test_a_repeated_tool_use_id_keeps_action_ids_unique(self):
        events = [_start()] + [
            TraceEvent(EventType.TOOL_CALL, T0 + n, event_id=f"c{n}", data={
                "tool_name": "Bash", "tool_use_id": "same",
            })
            for n in (1, 2)
        ]
        self.assertEqual([action["action_id"] for action in self.actions(self.doc(events))],
                         ["same", "c2"])

    def test_many_calls_sharing_one_event_id_cost_linear_time(self):
        checks = []

        class CountingSet(set):
            def __contains__(self, item):
                checks.append(item)
                return super().__contains__(item)

        @dataclasses.dataclass
        class CountingTrajectory(atif_export._Trajectory):
            action_ids: set = dataclasses.field(default_factory=CountingSet)

        calls = 3000
        events = [_start()] + [
            TraceEvent(EventType.TOOL_CALL, T0 + 1, event_id="same", data={"tool_name": "Bash"})
            for _ in range(calls)
        ]
        # A tool_use_id that looks like a suffixed ID is skipped, not reused.
        events.append(TraceEvent(EventType.TOOL_CALL, T0 + 2, event_id="other", data={
            "tool_name": "Bash", "tool_use_id": f"same#{calls + 1}",
        }))
        events.append(TraceEvent(EventType.TOOL_CALL, T0 + 3, event_id="same",
                                 data={"tool_name": "Bash"}))
        with patch.object(atif_export, "_Trajectory", CountingTrajectory):
            ids = [action["action_id"] for action in self.actions(self.doc(events))]
        self.assertEqual(ids[:3], ["same", "same#2", "same#3"])
        self.assertEqual(ids[calls - 1:], [f"same#{calls}", f"same#{calls + 1}",
                                           f"same#{calls + 2}"])
        self.assertEqual(len(set(ids)), calls + 2)
        # A constant number of lookups per call, where scanning from #2 took ~calls^2 / 2.
        self.assertLess(len(checks), 4 * (calls + 2))

    def test_raw_string_input_is_kept_under_input(self):
        events = [_start(), TraceEvent(EventType.TOOL_CALL, T0 + 1, data={
            "tool_name": "apply_patch", "arguments": "*** Begin Patch\n*** End Patch\n",
        })]
        self.assertEqual(self.actions(self.doc(events))[0]["arguments"],
                         {"input": "*** Begin Patch\n*** End Patch\n"})

    def test_mcp_tool(self):
        events = [_start(), TraceEvent(EventType.TOOL_CALL, T0 + 1, data={
            "tool_name": "search", "mcp_server_name": "docs", "arguments": {"q": "x"},
        })]
        action = self.actions(self.doc(events))[0]
        self.assertEqual(action["executor"], "external")
        self.assertEqual(action["canonical"], {
            "type": "mcp_tool", "mcp": {"server_name": "docs", "tool_name": "search"},
        })

    def test_result_blocks_and_objects(self):
        events = [
            _start(),
            TraceEvent(EventType.TOOL_CALL, T0 + 1, event_id="c1", data={"tool_name": "a"}),
            TraceEvent(EventType.TOOL_RESULT, T0 + 2, parent_id="c1", data={
                "result": [{"type": "text", "text": "x"}, {"type": "text", "text": "y"}],
            }),
            TraceEvent(EventType.TOOL_CALL, T0 + 3, event_id="c2", data={"tool_name": "b"}),
            TraceEvent(EventType.TOOL_RESULT, T0 + 4, parent_id="c2", data={"result": {"k": 1}}),
        ]
        first, second = self.actions(self.doc(events))
        self.assertEqual(first["output"], [{"type": "text", "text": "x"},
                                           {"type": "text", "text": "y"}])
        self.assertEqual(second["output"], [{"type": "data", "data": {"k": 1}}])

    def test_truncation_recorded_at_capture(self):
        events = [
            _start(),
            TraceEvent(EventType.TOOL_CALL, T0 + 1, event_id="c1", data={
                "tool_name": "Write", "arguments": {"content": "abc"}, "input_truncated": True,
            }),
            TraceEvent(EventType.TOOL_RESULT, T0 + 2, parent_id="c1", data={
                "result": "abc", "output_truncated": True,
            }),
        ]
        action = self.actions(self.doc(events))[0]
        self.assertEqual(action["modified_fields"], {"arguments": {"truncation": {}},
                                                     "output": {"truncation": {}}})


def _is_head(preview, original):
    """Whether ``preview`` is a head of ``original``, as _json_head cuts it."""
    if isinstance(original, str):
        return isinstance(preview, str) and original.startswith(preview)
    if isinstance(original, dict):
        keys = list(original)[:len(preview)]
        if not isinstance(preview, dict) or list(preview) != keys:
            return False
        return all(preview[key] == original[key] for key in keys[:-1]) and (
            not keys or _is_head(preview[keys[-1]], original[keys[-1]]))
    if isinstance(original, list):
        if not isinstance(preview, list) or len(preview) > len(original):
            return False
        if not preview:
            return True
        last = len(preview) - 1
        return preview[:last] == original[:last] and _is_head(preview[last], original[last])
    return preview == original


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


class TestSizeLimits(_Case):
    """Long values keep a preview of their own type (SPEC.md Field Modifications rule 3)."""

    def lines(self, events, meta=None):
        raw, summary = _export(events, meta)
        self.summary = summary
        lines = raw.split(b"\n")[:-1]
        for line in lines:
            self.assertLessEqual(len(line), MAX_RECORD_BYTES)
            self.assertLess(len(line) + 1, LINE_FLOOR)
        return _Document(self, raw), lines

    @staticmethod
    def unmatched(count, size):
        return [_start(), TraceEvent(EventType.USER_PROMPT, T0, data={"prompt": "go"})] + [
            TraceEvent(EventType.TOOL_RESULT, T0 + 1, data={"tool_name": "Read", "result": "r" * size})
            for _ in range(count)
        ]

    def test_long_text_is_cut_to_a_head(self):
        prompt = "é" * MAX_INLINE_BYTES
        document, _ = self.lines([_start(), TraceEvent(EventType.USER_PROMPT, T0 + 1,
                                                       data={"prompt": prompt})])
        part = document.root_steps[0]["content"][0]
        self.assertTrue(prompt.startswith(part["text"]))
        self.assertEqual(_size(part["text"]), MAX_INLINE_BYTES)
        self.assertEqual(part["modified_fields"], {"text": {"truncation": {
            "original_bytes": 2 * MAX_INLINE_BYTES, "strategy": "head",
        }}})
        self.assertEqual(self.summary.cut, 1)
        self.assertIn("  Cut to a preview: 1 value over 1 MiB, or in a step over 15 MiB\n",
                      summary_lines(self.summary))

    def test_a_large_object_result_keeps_an_object_head(self):
        result = {"rows": [{"id": index, "name": "x" * 100} for index in range(50_000)],
                  "total": 50_000}
        events = [
            _start(),
            TraceEvent(EventType.TOOL_CALL, T0 + 1, event_id="c1", data={"tool_name": "query"}),
            TraceEvent(EventType.TOOL_RESULT, T0 + 2, parent_id="c1", data={"result": result}),
        ]
        document, _ = self.lines(events)
        part = self.actions(document)[0]["output"][0]
        self.assertEqual(part["type"], "data")
        self.assertLessEqual(_size(part["data"]), MAX_INLINE_BYTES)
        self.assertTrue(_is_head(part["data"], result))
        self.assertGreater(len(part["data"]["rows"]), 1000)
        self.assertNotIn("total", part["data"])
        self.assertEqual(part["modified_fields"], {"data": {"truncation": {
            "original_bytes": _size(result), "strategy": "head",
        }}})

    def test_large_arguments_keep_an_object_head(self):
        arguments = {"file_path": "a.py", "content": "line\n" * MAX_INLINE_BYTES}
        events = [_start(), TraceEvent(EventType.TOOL_CALL, T0 + 1, data={
            "tool_name": "Write", "arguments": arguments,
        })]
        action = self.actions(self.lines(events)[0])[0]
        self.assertEqual(action["arguments"]["file_path"], "a.py")
        self.assertTrue(_is_head(action["arguments"], arguments))
        self.assertLessEqual(_size(action["arguments"]), MAX_INLINE_BYTES)
        self.assertEqual(action["modified_fields"], {"arguments": {"truncation": {
            "original_bytes": _size(arguments), "strategy": "head",
        }}})

    def test_many_large_results_in_one_step_stay_under_the_line_floor(self):
        calls = 20
        result = "r" * 1_000_000  # each under MAX_INLINE_BYTES, 20 MB together
        events = [_start(), TraceEvent(EventType.USER_PROMPT, T0, data={"prompt": "go"})]
        for index in range(calls):
            events.append(TraceEvent(EventType.TOOL_CALL, T0 + 1, event_id=f"c{index}", data={
                "tool_name": "Read", "message_id": "msg_1",
                "arguments": {"file_path": f"f{index}.txt"},
            }))
        for index in range(calls):
            events.append(TraceEvent(EventType.TOOL_RESULT, T0 + 2, parent_id=f"c{index}",
                                     data={"result": result}))
        document, lines = self.lines(events)
        self.assertEqual(len(document.root_steps), 2)
        self.assertEqual(document.root_steps[0]["content"], [{"type": "text", "text": "go"}])
        actions = self.actions(document)
        self.assertEqual(len(actions), calls)
        for index, action in enumerate(actions):
            self.assertEqual(action["arguments"], {"file_path": f"f{index}.txt"})
            part = action["output"][0]
            self.assertTrue(result.startswith(part["text"]))
            self.assertGreater(len(part["text"]), 300_000)
            self.assertEqual(part["modified_fields"]["text"]["truncation"]["original_bytes"],
                             1_000_000)
        self.assertEqual(self.summary.cut, calls)

    def test_escapes_count_toward_the_limit(self):
        text = "\x00" * 400_000  # 2.4 MB as JSON
        document, _ = self.lines([_start(), TraceEvent(EventType.USER_PROMPT, T0 + 1,
                                                       data={"prompt": text})])
        part = document.root_steps[0]["content"][0]
        self.assertLessEqual(_size(part["text"]), MAX_INLINE_BYTES)
        self.assertEqual(part["modified_fields"]["text"]["truncation"]["original_bytes"], 400_000)

    def test_a_value_capture_cut_has_no_original_size(self):
        events = [_start(), TraceEvent(EventType.TOOL_CALL, T0 + 1, data={
            "tool_name": "Write", "input_truncated": True,
            "arguments": {"content": "x" * (2 * MAX_INLINE_BYTES)},
        })]
        action = self.actions(self.lines(events)[0])[0]
        self.assertEqual(action["modified_fields"], {"arguments": {"truncation": {
            "strategy": "head",
        }}})

    def test_error_messages_and_summaries_are_cut(self):
        long = "e" * (2 * MAX_INLINE_BYTES)
        events = [
            _start(),
            TraceEvent(EventType.USER_PROMPT, T0 + 1, data={
                "prompt": long, "is_compaction_summary": True,
            }),
            TraceEvent(EventType.ERROR, T0 + 2, data={"error": long}),
            TraceEvent(EventType.SESSION_END, T0 + 3, data={"status": "timeout", "reason": long}),
        ]
        document, _ = self.lines(events)
        compaction, error = document.root_steps
        self.assertIn("compaction.summary", compaction["modified_fields"])
        self.assertIn("error.message", error["modified_fields"])
        self.assertIn("error.message", document.root["modified_fields"])
        self.assertLessEqual(_size(document.root["error"]["message"]), MAX_INLINE_BYTES)

    def test_json_head(self):
        value = {"a": [1, 2, {"b": "x" * 50}], "c": "y" * 50}
        for budget in range(2, _size(value) + 1):
            head = atif_export._json_head(value, budget)
            self.assertLessEqual(_size(head), budget)
            self.assertTrue(_is_head(head, value), (budget, head))
        self.assertIs(atif_export._json_head(value, 1), atif_export._NOTHING)
        self.assertIs(atif_export._json_head(12345, 3), atif_export._NOTHING)

    def test_unmatched_results_that_pile_up_fit_the_limit(self):
        # Results with no call all join the open agent step. Uncut, this step
        # would be over 18 MiB.
        document, _ = self.lines(self.unmatched(40_000, 300))
        actions = self.actions(document)
        self.assertEqual(len(actions), 40_000)
        for action in actions:
            part = action["output"][0]
            self.assertTrue(("r" * 300).startswith(part["text"]))
            self.assertEqual(part["modified_fields"]["text"]["truncation"],
                             {"original_bytes": 300, "strategy": "head"})
        self.assertEqual(self.summary.cut, 40_000)

    def test_a_step_that_cannot_fit_is_refused(self):
        events = [_start()]
        for index in range(40_000):
            events.append(TraceEvent(EventType.TOOL_CALL, T0 + 1, event_id=f"c{index}", data={
                "tool_name": "Bash", "message_id": "msg_1", "tool_use_id": f"toolu_{index:06d}",
                "arguments": {"command": f"echo {index}"},
            }))
        for index in range(40_000):
            events.append(TraceEvent(EventType.TOOL_RESULT, T0 + 2, parent_id=f"c{index}", data={
                "tool_use_id": f"toolu_{index:06d}", "result": "x" * 300,
            }))
        with self.assertRaises(RecordTooLarge) as caught:
            _export(events)
        self.assertRegex(
            str(caught.exception),
            r"^session cannot be written as ATIF: step 1 of the session's trajectory, with "
            r"40000 actions, would be \d+\.\d MiB even with every value cut, over the 15 MiB "
            r"limit for one line$",
        )

    def test_the_refusal_names_the_record_and_why(self):
        long = 1_100_000
        why = (r"would be 1\.\d MiB, over the 1 MiB limit for one line, because of IDs, "
               r"names, codes, paths and times in it, which the export does not cut$")
        cut = r"would be 1\.\d MiB even with every value cut, over the 1 MiB limit for one line$"
        cases = {
            "meta": (SessionMeta(session_id="s", agent_name="n" * long), [_start()],
                     r"the meta record " + why),
            "trajectory": (
                SessionMeta(session_id="s", agent_name="x",
                            tickets=[{"id": "T" * long, "source": "jira"}]),
                [_start()], r"the trajectory record of the session's trajectory " + why),
            "one action": (None, [_start(), TraceEvent(EventType.TOOL_CALL, T0 + 1, data={
                "tool_name": "t" * long})], r"step 1 of the session's trajectory, with 1 action, " + why),
            # A step with no action names no count, and its text is a value to cut.
            # The session's model is set, so the step alone holds the long one.
            "no action": (None, [
                TraceEvent(EventType.SESSION_START, T0, data={"model": "m"}),
                TraceEvent(EventType.LLM_RESPONSE, T0 + 1, data={"model": "m" * long, "text": "hi"}),
            ], r"step 1 of the session's trajectory " + cut),
            # An error with a code and no message has nothing to cut.
            "error code": (None, [_start(), TraceEvent(EventType.ERROR, T0 + 1, data={
                "error_type": "E" * long})], r"step 1 of the session's trajectory " + why),
            # The label is found by the cleaned trajectory ID.
            "surrogate subagent": (None, [_start(), TraceEvent(EventType.TOOL_CALL, T0 + 1, data={
                "tool_name": "t" * long, "agent_id": "sub\ud800x"})],
                r"step 1 of subagent trajectory 1, with 1 action, " + why),
        }
        for name, (meta, events, message) in cases.items():
            with self.subTest(name), patch.object(atif_export, "MAX_RECORD_BYTES", 1024 * 1024):
                with self.assertRaises(RecordTooLarge) as caught:
                    _export(events, meta)
                self.assertRegex(str(caught.exception),
                                 r"^session cannot be written as ATIF: " + message)

    def test_a_size_over_the_limit_never_reads_as_the_limit(self):
        self.assertEqual(atif_export._mib_up(MAX_RECORD_BYTES), "15.0 MiB")
        self.assertEqual(atif_export._mib_up(MAX_RECORD_BYTES + 1), "15.1 MiB")
        self.assertEqual(atif_export._mib_up(MAX_RECORD_BYTES + 40_000), "15.1 MiB")
        self.assertEqual(atif_export._mib_up(22 * 1024 * 1024 + 1), "22.1 MiB")

    def test_a_cut_is_skipped_when_it_would_not_save_bytes(self):
        # Each 40-byte text is smaller than the truncation entry its cut would add.
        record = {"type": "step", "step": {"content": [
            {"type": "text", "text": "t" * 40} for _ in range(100)
        ]}}
        size = _size(record)
        slots = atif_export._step_slots(record["step"])
        with self.assertRaises(atif_export._DoesNotFit):
            atif_export._fit(record, slots, size - 1)
        self.assertEqual(_size(record), size)
        self.assertEqual(atif_export._fit(record, slots, size), 0)

    def test_a_cut_to_the_floor_leaves_an_empty_value_of_the_type(self):
        def record():
            return {"type": "step", "step": {"content": [
                {"type": "text", "text": "t" * 300}, {"type": "data", "data": {"k": "v" * 300}},
            ]}}

        with self.assertRaises(atif_export._DoesNotFit) as caught:
            probe = record()
            atif_export._fit(probe, atif_export._step_slots(probe["step"]), 0)
        self.assertEqual(probe, record())
        # The smallest record: both values cut to an empty value with their
        # entries. The entry sizes are counted high by a byte or two.
        floor = caught.exception.size
        step = record()
        cut = atif_export._fit(step, atif_export._step_slots(step["step"]), floor)
        self.assertEqual(cut, 2)
        self.assertLessEqual(floor - _size(step), 2)
        text, data = step["step"]["content"]
        self.assertEqual((text["text"], data["data"]), ("", {}))
        self.assertEqual(text["modified_fields"],
                         {"text": {"truncation": {"original_bytes": 300, "strategy": "head"}}})
        self.assertEqual(data["modified_fields"]["data"]["truncation"]["original_bytes"],
                         _size({"k": "v" * 300}))
        # With room, each keeps a head of the same size.
        step = record()
        atif_export._fit(step, atif_export._step_slots(step["step"]), floor + 200)
        self.assertLessEqual(_size(step), floor + 200)
        text, data = step["step"]["content"]
        self.assertTrue(("t" * 300).startswith(text["text"]) and text["text"])
        self.assertTrue(_is_head(data["data"], {"k": "v" * 300}) and data["data"])

    def test_a_record_with_nothing_to_cut_is_checked(self):
        with self.assertRaises(atif_export._DoesNotFit):
            atif_export._fit({"type": "meta", "meta": {"x": "y" * 100}}, [], 50)
        self.assertEqual(atif_export._fit({"type": "meta"}, [], 50), 0)

    def test_a_result_capture_cut_has_no_original_size(self):
        events = [
            _start(),
            TraceEvent(EventType.TOOL_CALL, T0 + 1, event_id="c1", data={"tool_name": "Read"}),
            TraceEvent(EventType.TOOL_RESULT, T0 + 2, parent_id="c1", data={
                "result": "x" * (2 * MAX_INLINE_BYTES), "output_truncated": True,
            }),
        ]
        action = self.actions(self.lines(events)[0])[0]
        self.assertEqual(action["modified_fields"], {"output": {"truncation": {}}})
        self.assertEqual(action["output"][0]["modified_fields"],
                         {"text": {"truncation": {"strategy": "head"}}})


class TestErrors(_Case):
    def test_failed_and_cancelled_responses(self):
        events = [
            _start(),
            TraceEvent(EventType.LLM_RESPONSE, T0 + 1, data={
                "status": "error", "error": "rate limited", "error_type": "rate_limit",
            }),
            TraceEvent(EventType.LLM_RESPONSE, T0 + 2, data={"status": "cancelled"}),
        ]
        failed, cancelled = self.doc(events).root_steps
        self.assertEqual(failed["stop_reason"], "errored")
        self.assertEqual(failed["error"], {"code": "rate_limit", "message": "rate limited"})
        self.assertEqual(cancelled["stop_reason"], "cancelled")
        self.assertNotIn("error", cancelled)

    def test_an_error_linked_to_a_request_is_an_errored_agent_step(self):
        request = TraceEvent(EventType.LLM_REQUEST, T0 + 1, event_id="q1", data={"model": "gpt-x"})
        events = [
            _start(model="gpt-x"),
            request,
            TraceEvent(EventType.ERROR, T0 + 2, parent_id="q1", data={"error": "reset"}),
        ]
        document = self.doc(events)
        step = document.root_steps[0]
        self.assertEqual((step["source"], step["stop_reason"]), ("agent", "errored"))
        self.assertEqual(step["error"]["message"], "reset")
        self.assertNotIn("model", step)
        self.assertNotIn("llm_request (no linked response)", self.summary.skipped)


class TestMetrics(_Case):
    def test_a_request_and_its_response(self):
        request = TraceEvent(EventType.LLM_REQUEST, T0 + 1, event_id="q1", data={
            "model": "gpt-x", "input_tokens": 100,
        })
        events = [
            _start(),
            request,
            TraceEvent(EventType.LLM_RESPONSE, T0 + 2, parent_id="q1", duration_ms=1500.0, data={
                "output_tokens": 40, "response_id": "resp_1", "stop_reason": "stop",
                "cost_usd": 0.25, "output_tokens_details": {"reasoning_tokens": 60},
            }),
        ]
        document = self.doc(events)
        step = document.root_steps[0]
        # The request names the model, which is the trajectory's.
        self.assertEqual(document.root["agent"]["model"], {"name": "gpt-x"})
        self.assertNotIn("model", step)
        self.assertEqual(step["metrics"], {
            "input_tokens": 100, "output_tokens": 40, "reasoning_tokens": 40,
            "cost_usd": 0.25, "cost_source": "reported", "duration_ms": 1500,
            "response_id": "resp_1",
        })

    def test_cache_counts_only_when_recorded(self):
        events = [
            _start(),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 1, data={"text": "a", "usage": {
                "input_tokens": 10, "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 20, "output_tokens": 5,
            }}),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 2, data={"text": "b", "usage": {
                "input_tokens": 10, "output_tokens": 5,
            }}),
        ]
        first, second = self.doc(events).root_steps
        self.assertEqual(first["metrics"], {"input_tokens": 130, "cache_read_tokens": 100,
                                            "cache_write_tokens": 20, "output_tokens": 5})
        self.assertEqual(second["metrics"], {"input_tokens": 10, "output_tokens": 5})

    def test_final_metrics(self):
        events = [
            _start(),
            TraceEvent(EventType.LLM_RESPONSE, T0 + 1, data={
                "input_tokens": 10, "output_tokens": 5, "cost_usd": 0.5, "stop_reason": "stop",
            }),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 3, data={"text": "x"}),
        ]
        root = self.doc(events).root
        # One LLM call recorded no cost, so there is no total cost.
        self.assertEqual(root["final_metrics"], {
            "total_steps": 2, "total_llm_calls": 2, "total_input_tokens": 10,
            "total_output_tokens": 5, "total_duration_ms": 2000,
        })

    def test_total_cost_when_every_call_has_one(self):
        events = [
            _start(),
            TraceEvent(EventType.LLM_RESPONSE, T0 + 1, data={"output_tokens": 5, "cost_usd": 0.5}),
            TraceEvent(EventType.LLM_RESPONSE, T0 + 2, data={"output_tokens": 5,
                                                             "estimated_cost_usd": 0.25}),
        ]
        metrics = self.doc(events).root["final_metrics"]
        self.assertEqual(metrics["total_cost_usd"], 0.75)
        self.assertNotIn("cost_source", metrics)

    def test_a_cost_the_session_reported_is_the_total(self):
        events = [
            _start(),
            TraceEvent(EventType.LLM_RESPONSE, T0 + 1, data={"output_tokens": 5}),
            TraceEvent(EventType.SESSION_END, T0 + 2, data={"reported_cost_usd": 1.5,
                                                            "estimated_cost_usd": 9.0}),
        ]
        metrics = self.doc(events).root["final_metrics"]
        self.assertEqual((metrics["total_cost_usd"], metrics["cost_source"]), (1.5, "reported"))

    def test_counts_out_of_range_are_left_out(self):
        events = [_start(), TraceEvent(EventType.LLM_RESPONSE, T0 + 1, data={
            "input_tokens": 2**64, "output_tokens": 5,
        })]
        self.assertNotIn("input_tokens", self.doc(events).root_steps[0]["metrics"])


class TestStatusAndTime(_Case):
    def _status(self, **data):
        events = [_start(), TraceEvent(EventType.SESSION_END, T0 + 1, data=data)]
        root = self.doc(events).root
        return root.get("status"), root.get("error")

    def test_status(self):
        self.assertEqual(self._status(status="completed"), ("completed", None))
        self.assertEqual(self._status(status="timeout", reason="ran out"),
                         ("failed", {"code": "timeout", "message": "ran out"}))
        self.assertEqual(self._status(status="cancelled"), ("cancelled", None))
        self.assertEqual(self._status(status="terminated"), ("failed", {"code": "terminated"}))

    def test_resumed_session_has_no_status(self):
        events = [_start(), TraceEvent(EventType.SESSION_END, T0 + 1, data={}), _start()]
        self.assertNotIn("status", self.doc(events).root)

    def test_inferred_times_are_not_written(self):
        events = [
            _start(),
            TraceEvent(EventType.USER_PROMPT, T0 + 1, data={"prompt": "a", "timing": "inferred"}),
            TraceEvent(EventType.USER_PROMPT, 0, data={"prompt": "b"}),
        ]
        steps = self.doc(events).root_steps
        for step in steps:
            self.assertNotIn("start_time", step)
            self.assertNotIn("end_time", step)

    def test_a_session_without_steps_keeps_its_times(self):
        events = [_start(), TraceEvent(EventType.SESSION_END, T0 + 4, data={})]
        root = self.doc(events).root
        self.assertEqual((root["start_time"], root["end_time"]),
                         ("2026-12-16T04:01:40.000Z", "2026-12-16T04:01:44.000Z"))


class TestLineage(_Case):
    def test_sidechain_events_are_a_child_trajectory(self):
        events = [
            _start(),
            TraceEvent(EventType.USER_PROMPT, T0 + 1, data={"prompt": "go"}),
            TraceEvent(EventType.TOOL_CALL, T0 + 2, data={
                "tool_name": "Grep", "agent_id": "a1", "agent_type": "Explore",
            }),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 3, data={
                "text": "found", "is_sidechain": True, "context_stream": "sidechain:a1",
            }),
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 4, data={"text": "done"}),
        ]
        document = self.doc(events)
        self.assertEqual(list(document.trajectories), ["sess-1", "sess-1#subagent-a1"])
        child = document.trajectories["sess-1#subagent-a1"]
        self.assertEqual((child["parent_trajectory_id"], child["parent_reason"]),
                         ("sess-1", "subagent"))
        self.assertEqual(child["agent"]["role"], "Explore")
        self.assertNotIn("status", child)
        self.assertEqual(len(document.steps["sess-1#subagent-a1"]), 1)
        self.assertEqual(len(document.root_steps), 2)
        self.assertEqual(self.summary.subagents, 1)

    def test_a_recorded_child_session_names_its_parent(self):
        meta = SessionMeta(session_id="child", agent_name="claude-code",
                           parent_session_id="parent", parent_event_id="ev-9")
        root = self.doc([_start()], meta).root
        self.assertEqual(
            (root["parent_trajectory_id"], root["parent_reason"], root["parent_event_id"]),
            ("parent", "subagent", "ev-9"),
        )

    def test_conversation_id(self):
        meta = SessionMeta(session_id="s", agent_name="x", conversation_id="conv-1")
        document = self.doc([_start()], meta)
        self.assertTrue(all(record["session_id"] == "conv-1" for record in document.records[1:]))
        meta = SessionMeta(session_id="s", agent_name="x", conversation_id="[REDACTED]")
        document = self.doc([_start()], meta)
        self.assertFalse(any("session_id" in record for record in document.records))

    def test_environment(self):
        meta = SessionMeta(session_id="s", agent_name="x", attribution={
            "working_dir": "/work", "git_repo": "https://example.invalid/r.git",
            "git_branch": "main", "git_commit": "abc", "hostname": "host-1", "os_user": "me",
        })
        raw, _ = _export([_start()], meta)
        root = _Document(self, raw).root
        self.assertEqual(root["environments"], [{"cwd": "/work", "vcs": {
            "system": "git", "repo_uri": "https://example.invalid/r.git", "branch": "main",
            "commit": "abc",
        }}])
        self.assertNotIn(b"host-1", raw)
        self.assertNotIn(b'"me"', raw)


class TestCleaning(_Case):
    def test_redaction_markers_are_listed(self):
        meta = SessionMeta(session_id="s", agent_name="x", redacted=True)
        events = [
            _start(),
            TraceEvent(EventType.USER_PROMPT, T0 + 1, data={
                "prompt": "key [REDACTED:github-token] and [REDACTED:github-token] and [REDACTED]",
            }),
            TraceEvent(EventType.TOOL_CALL, T0 + 2, data={
                "tool_name": "Bash", "arguments": {"env": "[REDACTED:sensitive]"},
            }),
        ]
        document = self.doc(events, meta)
        part = document.root_steps[0]["content"][0]
        self.assertEqual(part["modified_fields"], {"text": {"redactions": [
            {"strategy": "masked", "reason": "secret", "count": 1},
            {"strategy": "masked", "reason": "secret", "code": "github-token", "count": 2},
        ]}})
        action = self.actions(document)[0]
        self.assertEqual(action["modified_fields"]["arguments"]["redactions"][0]["code"],
                         "sensitive")
        self.assertEqual(document.root["extensions"], {EXTENSION_NAMESPACE: {"redacted": True}})

    def test_text_utf8_cannot_encode_and_non_finite_numbers_are_replaced(self):
        events = [
            _start(),
            TraceEvent(EventType.USER_PROMPT, T0 + 1, data={"prompt": "bad \ud800 text"}),
            TraceEvent(EventType.TOOL_CALL, T0 + 2, data={
                "tool_name": "t", "arguments": {"x": float("nan"), "\udfff": 1},
            }),
        ]
        document = self.doc(events)
        self.assertEqual(document.root_steps[0]["content"][0]["text"], "bad � text")
        self.assertEqual(self.actions(document)[0]["arguments"], {"x": None, "�": 1})
        self.assertEqual(self.summary.replaced["non-finite number"], 1)
        self.assertGreaterEqual(self.summary.replaced["lone surrogate"], 2)

    def test_subagent_ids_that_differ_only_in_a_lone_surrogate_stay_apart(self):
        # Cleaned, a\ud800 and a\ud801 are both a\ufffd, which a third agent
        # already is, and a fourth agent's ID looks like the suffixed one.
        agents = ["a\ud800", "a\ud801", "a\ufffd", "a\ufffd#2", "b"]
        events = [_start()] + [
            TraceEvent(EventType.TOOL_CALL, T0 + 1 + index, event_id=f"c{index}",
                       data={"tool_name": "Read", "agent_id": agent})
            for index, agent in enumerate(agents)
        ]
        document = self.doc(events, SessionMeta(session_id="sess", agent_name="x"))
        base = "sess#subagent-a\ufffd"
        self.assertEqual(list(document.trajectories), [
            "sess", base, f"{base}#2", f"{base}#3", f"{base}#2#2", "sess#subagent-b",
        ])
        for index, trajectory_id in enumerate(list(document.trajectories)[1:]):
            self.assertEqual(document.trajectories[trajectory_id]["parent_trajectory_id"], "sess")
            self.assertEqual(document.steps[trajectory_id][0]["actions"][0]["action_id"],
                             f"c{index}")
        self.assertEqual(self.summary.subagents, 5)
        # Each ID replaced is counted once, however many records hold it.
        self.assertEqual(self.summary.replaced["lone surrogate"], 2)

    def test_action_and_event_ids_that_differ_only_in_a_lone_surrogate_stay_apart(self):
        marks = ["\ud800", "\ud801", "\ufffd"]
        events = [_start()]
        events += [
            TraceEvent(EventType.USER_PROMPT, T0 + 1, event_id=f"p{mark}", data={"prompt": "go"})
            for mark in marks[:2]
        ]
        events += [
            TraceEvent(EventType.TOOL_CALL, T0 + 2, event_id=f"e{mark}",
                       data={"tool_name": "Read", "tool_use_id": f"toolu_{mark}"})
            for mark in marks
        ]
        events += [
            TraceEvent(EventType.TOOL_RESULT, T0 + 3, event_id=f"r{mark}",
                       data={"tool_use_id": f"toolu_{mark}", "result": f"result {index}"})
            for index, mark in enumerate(marks)
        ]
        document = self.doc(events)
        actions = self.actions(document)
        # The tool_use_id, else the event ID, else the event ID with "#N".
        self.assertEqual([action["action_id"] for action in actions],
                         ["toolu_\ufffd", "e\ufffd", "e\ufffd#2"])
        # Results still pair by the IDs the trace recorded.
        self.assertEqual([action["output"][0]["text"] for action in actions],
                         ["result 0", "result 1", "result 2"])
        # An event ID is listed once in the trajectory and once in an action,
        # as when the trace repeats one.
        listed = [event_id for step in document.root_steps for event_id in step.get("event_ids", [])]
        self.assertEqual(listed, ["p\ufffd", "e\ufffd"])
        self.assertEqual([action["event_ids"] for action in actions],
                         [["e\ufffd", "r\ufffd"]] * 3)

    def test_deeply_nested_data_is_replaced_not_raised(self):
        value = "leaf"
        for _ in range(300):
            value = [value]
        events = [_start(),
                  TraceEvent(EventType.USER_PROMPT, T0 + 1, data={"prompt": {"v": value}})]
        self.doc(events)
        self.assertEqual(self.summary.replaced["value nested too deeply"], 1)

    def test_events_without_a_data_object_are_counted(self):
        event = TraceEvent(EventType.TOOL_CALL, T0 + 1)
        event.data = ["not", "an", "object"]
        self.doc([_start(), event])
        self.assertEqual(self.summary.skipped["tool_call (no data object)"], 1)


class TestCli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.trace = self.tmp / "traces"
        store = TraceStore(str(self.trace), use_workspace_env=False)
        meta = SessionMeta(agent_name="claude-code", attribution={"hostname": "build-7"})
        store.create_session(meta)
        events = _session() + [
            TraceEvent(EventType.USER_PROMPT, T0 + 12, data={"prompt": "mail dev@example.com"}),
        ]
        for event in events:
            event.session_id = meta.session_id
        store.append_events(meta.session_id, events)
        self.sid = meta.session_id

    def _args(self, *flags):
        return build_parser().parse_args(
            ["--trace-dir", str(self.trace), "export", self.sid, "--format", "atif", *flags]
        )

    def _export(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cmd_export(args)
        return code, out.getvalue(), err.getvalue()

    def test_stdout(self):
        code, out, err = self._export(self._args())
        self.assertEqual(code, 0)
        document = _Document(self, out.encode("utf-8"))
        self.assertEqual(list(document.trajectories), [self.sid])
        self.assertTrue(err.startswith("ATIF (ATIF-v2.0) trajectories written to stdout\n"), err)
        self.assertIn("  1 trajectory, 7 steps", err)

    def test_output_file(self):
        path = self.tmp / "session.atif.jsonl"
        code, out, err = self._export(self._args("--output", str(path)))
        self.assertEqual((code, out), (0, ""))
        self.assertTrue(err.startswith(f"ATIF (ATIF-v2.0) trajectories written to {path}\n"), err)
        _Document(self, path.read_bytes())

    def test_a_session_that_cannot_fit_is_refused_in_one_line(self):
        store = TraceStore(str(self.trace), use_workspace_env=False)
        meta = SessionMeta(agent_name="claude-code")
        store.create_session(meta)
        # Names are never cut, so 400 of 40,000 characters cannot fit one line.
        # They are in a subagent whose ID has a lone surrogate, which _clean
        # replaces before the refusal names the trajectory.
        store.append_events(meta.session_id, [_start()] + [
            TraceEvent(EventType.TOOL_CALL, T0 + 1, session_id=meta.session_id,
                       data={"tool_name": "t" * 40_000, "agent_id": "sub\ud800x"})
            for _ in range(400)
        ])
        path = self.tmp / "big.atif.jsonl"
        modes = {
            "stdout": [], "--output": ["--output", str(path)], "--anonymize": ["--anonymize"],
            "--anonymize --output": ["--anonymize", "--output", str(path)],
        }
        for mode, flags in modes.items():
            with self.subTest(mode):
                args = build_parser().parse_args([
                    "--trace-dir", str(self.trace), "export", meta.session_id, "--format", "atif",
                    *flags,
                ])
                code, out, err = self._export(args)
                self.assertEqual((code, out), (1, ""))
                self.assertRegex(err, r"^Error: session cannot be written as ATIF: step 1 of "
                                      r"subagent trajectory 1, with 400 actions, would be 15\.\d "
                                      r"MiB, over the 15 MiB limit for one line, because of IDs, "
                                      r"names, codes, paths and times in it, which the export "
                                      r"does not cut\n$")
                self.assertFalse(path.exists())

    def test_an_unwritable_output_is_one_line(self):
        path = self.tmp / "missing" / "out.jsonl"
        code, out, err = self._export(self._args("--output", str(path)))
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith(f"Error: cannot write {path}: "), err)

    def test_anonymize(self):
        code, plain, _ = self._export(self._args())
        self.assertEqual(code, 0)
        self.assertIn("dev@example.com", plain)
        code, out, _ = self._export(self._args("--anonymize"))
        self.assertEqual(code, 0)
        self.assertNotIn("dev@example.com", out)
        document = _Document(self, out.encode("utf-8"))
        self.assertEqual(document.meta["extensions"][EXTENSION_NAMESPACE]["anonymized"], True)

    def test_include_subagents_is_refused(self):
        self.assertEqual(
            self._export(self._args("--include-subagents")),
            (1, "", "--include-subagents is not used with --format atif; "
                    "use --format otlp or otlp-genai\n"),
        )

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
        self.assertEqual(err.getvalue().count("\n"), 1)


if __name__ == "__main__":
    unittest.main()
