"""Tests for exporting a session as a gh-aw Unified Agent Session file."""

import argparse
import contextlib
import io
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.aw_session_checkpoint import VALID, checkpoint_line, verify
from agent_trace.aw_session_export import (
    SOURCE_PATH,
    canonical_json,
    session_to_aw_session,
    summary_lines,
)
from agent_trace.cli import _run_handler, cmd_export
from agent_trace.jsonl_import import import_jsonl
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

EXTERNAL_PRODUCER = Path(__file__).parent / "fixtures" / "aw_session" / "uas-external-producer.jsonl"
T0 = 1797393700.0  # 2026-12-16T04:01:40Z


def _records(raw):
    return [json.loads(line) for line in raw.decode("utf-8").splitlines()]


def _session():
    call = TraceEvent(EventType.TOOL_CALL, T0 + 2, event_id="c1", data={
        "tool_name": "Bash", "arguments": {"command": "pytest -q"}, "tool_use_id": "toolu_1",
    })
    result = TraceEvent(EventType.TOOL_RESULT, T0 + 3, event_id="r1", parent_id="c1",
                        duration_ms=1000, data={
                            "tool_name": "Bash", "result": "3 passed", "tool_use_id": "toolu_1",
                        })
    failed_call = TraceEvent(EventType.TOOL_CALL, T0 + 4, event_id="c2", data={
        "tool_name": "Read", "arguments": {"file_path": "missing.py"},
    })
    failure = TraceEvent(EventType.ERROR, T0 + 5, event_id="e1", parent_id="c2", data={
        "tool_name": "Read", "error": "No such file",
    })
    return [
        TraceEvent(EventType.SESSION_START, T0, data={
            "provider": "claude-code", "model": "claude-sonnet-4-6", "cwd": "/home/me/project",
        }),
        TraceEvent(EventType.USER_PROMPT, T0 + 1, data={"prompt": "run the tests"}),
        call, result, failed_call, failure,
        TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 6, data={
            "text": "Done.", "model": "claude-sonnet-4-6", "message_id": "msg_1",
            "usage": {"input_tokens": 100, "output_tokens": 20,
                      "cache_read_input_tokens": 900, "cache_creation_input_tokens": 50},
        }),
        # The same message recorded again: one request, as cost counts it.
        TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + 6, data={
            "text": "", "message_id": "msg_1",
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }),
        TraceEvent(EventType.LLM_RESPONSE, T0 + 7, duration_ms=1500, data={
            "model": "gpt-5", "usage": {"input_tokens": 400, "output_tokens": 10},
        }),
        TraceEvent(EventType.FILE_READ, T0 + 8, data={"path": "a.py"}),
        TraceEvent(EventType.SESSION_END, T0 + 9, data={"duration_ms": 9000}),
    ]


class TestCanonicalJson(unittest.TestCase):
    def test_rfc8785_example(self):
        backslash = "\\"
        value = {
            "numbers": [333333333.33333329, 1e30, 4.50, 2e-3, 1e-27],
            "string": "€$\u000f\nA'B\"" + backslash + backslash + '"/',
            "literals": [None, True, False],
        }
        self.assertEqual(
            canonical_json(value),
            '{"literals":[null,true,false],"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
            '"string":"€$\\u000f\\nA\'B\\"\\\\\\\\\\"/"}',
        )

    def test_numbers_use_the_ecmascript_form(self):
        cases = {
            0.0: "0", -0.0: "0", 100.0: "100", 1e20: "100000000000000000000", 1e21: "1e+21",
            1e-6: "0.000001", 1e-7: "1e-7", 1.5e-7: "1.5e-7", 5e-324: "5e-324",
            -1.7976931348623157e308: "-1.7976931348623157e+308",
            9007199254740992: "9007199254740992", 2**60: "1152921504606847000",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(canonical_json(value), expected)

    def test_keys_sort_by_utf16_code_units(self):
        self.assertEqual(
            canonical_json({"ﬁ": 2, "\U0001f600": 1, "a": 3}),
            '{"a":3,"\U0001f600":1,"ﬁ":2}',
        )

    def test_unrepresentable_values_are_refused(self):
        for value in (math.nan, math.inf, "\ud800", {"k": [math.inf]}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                canonical_json(value)


class TestExport(unittest.TestCase):
    def setUp(self):
        self.raw, self.summary = session_to_aw_session(_session())
        self.records = _records(self.raw)
        self.by_type = {}
        for record in self.records:
            self.by_type.setdefault(record["type"], []).append(record)

    def test_file_shape_and_checkpoint(self):
        self.assertEqual(self.records[0], {
            "type": "session.format", "data": {"version": 1},
            "provenance": {"component": "collector", "phase": "conclusion",
                           "path": "usage/aw_session.jsonl", "index": 0},
        })
        self.assertEqual(self.records[-1]["type"], "session.checkpoint")
        result = verify(self.raw)
        self.assertEqual(result.state, VALID, result.reason)
        self.assertEqual(result.event_count, len(self.records) - 1)
        for line in self.raw.decode("utf-8").splitlines():
            self.assertEqual(line, canonical_json(json.loads(line)))

    def test_agent_records_have_dense_agent_provenance(self):
        agent = self.records[1:-1]
        self.assertEqual(
            [record["provenance"] for record in agent],
            [{"component": "agent", "phase": "agent", "path": SOURCE_PATH, "index": i}
             for i in range(len(agent))],
        )

    def test_mapping(self):
        self.assertEqual([r["type"] for r in self.records[1:-1]], [
            "session.init", "user.message", "tool.execution_start",
            "tool.execution_complete", "tool.execution_start", "tool.execution_complete",
            "assistant.message", "usage.report", "usage.report", "session.result",
        ])
        init = self.by_type["session.init"][0]
        self.assertEqual(init["data"], {"sourceEngine": "claude-code", "model": "claude-sonnet-4-6"})
        self.assertEqual(init["timestamp"], "2026-12-16T04:01:40.000Z")
        self.assertEqual(self.by_type["user.message"][0]["data"], {"content": "run the tests"})

    def test_tool_calls_pair_and_outcomes_are_not_invented(self):
        starts = self.by_type["tool.execution_start"]
        completes = self.by_type["tool.execution_complete"]
        self.assertEqual(starts[0]["data"], {
            "toolCallId": "toolu_1", "toolName": "Bash", "input": {"command": "pytest -q"},
        })
        self.assertEqual(completes[0]["data"], {
            "toolCallId": "toolu_1", "toolName": "Bash", "output": "3 passed",
            "durationMs": 1000,
        })
        # A call with no tool_use_id is paired through its event ID.
        self.assertEqual(starts[1]["data"]["toolCallId"], "c2")
        self.assertEqual(completes[1]["data"], {
            "toolCallId": "c2", "toolName": "Read", "success": False, "error": "No such file",
        })

    def test_only_recorded_usage_is_written(self):
        reports = self.by_type["usage.report"]
        self.assertEqual(reports[0]["data"], {
            "model": "claude-sonnet-4-6", "requestId": "msg_1",
            "usage": {"inputTokens": 1050, "inputTokensIncludeCache": True,
                      "cacheReadInputTokens": 900, "cacheCreationInputTokens": 50,
                      "outputTokens": 20, "totalTokens": 1070},
        })
        self.assertEqual(reports[1]["data"]["durationMs"], 1500)
        self.assertEqual(reports[1]["data"]["usage"], {
            "inputTokens": 400, "inputTokensIncludeCache": True, "outputTokens": 10,
            "totalTokens": 410,
        })
        self.assertEqual(self.summary.usage_records, 2)
        self.assertEqual(self.summary.usage_without_duration, 1)

    def test_session_result_and_skipped_events(self):
        self.assertEqual(self.by_type["session.result"][0]["data"], {"durationMs": 9000})
        self.assertEqual(dict(self.summary.skipped), {
            "assistant_response (repeated message_id)": 1, "file_read": 1,
        })
        lines = summary_lines(self.summary)
        self.assertIn("  11 records and a session.checkpoint\n", lines)
        self.assertIn("  2 model requests with recorded token usage\n", lines)
        self.assertIn("  1 of them recorded no duration: execution-duration will be unavailable\n",
                      lines)
        self.assertIn(
            "  Not exported: assistant_response (repeated message_id) 1, file_read 1\n", lines,
        )

    def test_inferred_times_are_not_written(self):
        event = TraceEvent(EventType.USER_PROMPT, T0, data={"prompt": "hi", "timing": "inferred"})
        raw, _ = session_to_aw_session([event])
        self.assertNotIn("timestamp", _records(raw)[1])

    def test_sidechain_events_carry_their_agent(self):
        call = TraceEvent(EventType.TOOL_CALL, T0, event_id="c1", data={
            "tool_name": "Grep", "tool_use_id": "t1", "is_sidechain": True, "agent_id": "sub-1",
        })
        raw, _ = session_to_aw_session([call])
        self.assertEqual(_records(raw)[1]["data"]["agentId"], "sub-1")

    def test_an_unrepresentable_record_is_skipped_and_counted(self):
        bad = TraceEvent(EventType.TOOL_CALL, T0, data={
            "tool_name": "Bash", "arguments": {"limit": math.inf},
        })
        raw, summary = session_to_aw_session([bad])
        self.assertEqual(len(_records(raw)), 2)
        self.assertEqual(
            dict(summary.skipped),
            {"tool.execution_start (not representable as canonical JSON)": 1},
        )
        self.assertEqual(verify(raw).state, VALID)

    def test_no_recorded_usage_warns(self):
        raw, summary = session_to_aw_session(
            [TraceEvent(EventType.USER_PROMPT, T0, data={"prompt": "hi"})]
        )
        self.assertIn("No model request recorded its token usage", summary_lines(summary))


def _export(events, meta=None):
    raw, summary = session_to_aw_session(events, meta)
    return [r for r in _records(raw)[1:-1]], summary


class TestRecordedOutcomes(unittest.TestCase):
    def _call(self, event_id="c1", **data):
        return TraceEvent(EventType.TOOL_CALL, T0, event_id=event_id,
                          data={"tool_name": "Bash", "tool_use_id": event_id, **data})

    def test_an_is_error_result_is_a_failure(self):
        result = TraceEvent(EventType.TOOL_RESULT, T0 + 1, parent_id="c1", data={
            "tool_name": "Bash", "tool_use_id": "c1", "result": "boom", "is_error": True,
        })
        records, _ = _export([self._call(), result])
        self.assertEqual(records[1]["data"], {
            "toolCallId": "c1", "toolName": "Bash", "success": False, "error": "boom",
        })

    def test_a_claude_transcript_failure_is_exported_as_a_failure(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        transcript = tmp / "session.jsonl"
        lines = [
            {"type": "assistant", "sessionId": "cc-1", "uuid": "a1",
             "timestamp": "2026-12-16T04:00:00Z", "message": {
                 "role": "assistant", "id": "msg_1", "model": "claude-sonnet-4-6",
                 "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                              "input": {"command": "false"}}]}},
            {"type": "user", "sessionId": "cc-1", "uuid": "u1",
             "timestamp": "2026-12-16T04:00:01Z", "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "t1", "content": "exit 1",
                  "is_error": True}]}},
        ]
        transcript.write_text("".join(json.dumps(line) + "\n" for line in lines), "utf-8")
        store = TraceStore(str(tmp / "traces"), use_workspace_env=False)
        with contextlib.redirect_stderr(io.StringIO()):
            sid = import_jsonl(str(transcript), store=store)
        records, _ = _export(store.load_events(sid), store.load_meta(sid))
        completes = [r for r in records if r["type"] == "tool.execution_complete"]
        self.assertEqual(len(completes), 1)
        self.assertIs(completes[0]["data"]["success"], False)
        self.assertEqual(completes[0]["data"]["toolCallId"], "t1")
        init = next(r for r in records if r["type"] == "session.init")
        self.assertEqual(init["data"]["sessionId"], "cc-1")

    def test_mcp_proxy_outcomes_keep_their_text(self):
        result = TraceEvent(EventType.TOOL_RESULT, T0 + 1, parent_id="c1", data={
            "tool_name": "Bash", "content_preview": "a.py\nb.py",
        })
        failure = TraceEvent(EventType.ERROR, T0 + 3, parent_id="c2", data={
            "tool_name": "Read", "message": "denied",
        })
        records, _ = _export([self._call(), result, self._call("c2"), failure])
        self.assertEqual(records[1]["data"]["output"], "a.py\nb.py")
        self.assertEqual(records[3]["data"]["error"], "denied")
        self.assertIs(records[3]["data"]["success"], False)

    def test_a_failed_model_request_is_a_session_error(self):
        request = TraceEvent(EventType.LLM_REQUEST, T0, event_id="r1", data={"model": "m"})
        failure = TraceEvent(EventType.ERROR, T0 + 1, parent_id="r1", data={
            "error": "rate limited", "error_type": "429",
        })
        records, summary = _export([request, failure])
        self.assertEqual([r["type"] for r in records], ["session.error"])
        self.assertEqual(records[0]["data"], {"message": "rate limited", "errorType": "429"})
        self.assertEqual(dict(summary.skipped), {"llm_request": 1})


class TestRecordedUsage(unittest.TestCase):
    def test_redacted_message_ids_do_not_merge_requests(self):
        redacted = "resp_[REDACTED:hex-token]"
        events = [
            TraceEvent(EventType.ASSISTANT_RESPONSE, T0 + i, data={
                "message_id": redacted, "usage": {"input_tokens": 10 * (i + 1), "output_tokens": 1},
            })
            for i in range(3)
        ]
        records, summary = _export(events)
        self.assertEqual([r["data"]["usage"]["inputTokens"] for r in records], [10, 20, 30])
        self.assertTrue(all("requestId" not in r["data"] for r in records))
        self.assertEqual(summary.usage_records, 3)

    def test_each_llm_response_is_its_own_request(self):
        events = [
            TraceEvent(EventType.LLM_RESPONSE, T0 + i, data={
                "message_id": "step", "usage": {"input_tokens": 100, "output_tokens": 10},
            })
            for i in range(2)
        ]
        _, summary = _export(events)
        self.assertEqual(summary.usage_records, 2)

    def test_summary_counts_one_request(self):
        _, summary = _export([TraceEvent(EventType.LLM_RESPONSE, T0, data={
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })])
        self.assertIn("  1 model request with recorded token usage\n", summary_lines(summary))

    def test_an_empty_assistant_response_is_counted(self):
        _, summary = _export([TraceEvent(EventType.ASSISTANT_RESPONSE, T0, data={"text": ""})])
        self.assertEqual(dict(summary.skipped), {"assistant_response (no text or usage)": 1})


class TestUnrepresentableValues(unittest.TestCase):
    def test_an_integer_too_large_for_json_is_skipped(self):
        call = TraceEvent(EventType.TOOL_CALL, T0, data={"tool_name": "X", "arguments": {"n": 10**400}})
        records, summary = _export([call])
        self.assertEqual(records, [])
        self.assertEqual(
            dict(summary.skipped),
            {"tool.execution_start (not representable as canonical JSON)": 1},
        )

    def test_a_time_out_of_range_is_not_written(self):
        prompt = TraceEvent(EventType.USER_PROMPT, 1797393700123.0, data={"prompt": "hi"})
        records, _ = _export([prompt])
        self.assertNotIn("timestamp", records[0])

    def test_strings_escape_only_what_json_requires(self):
        self.assertEqual(canonical_json("\x01\x7f\u2028\u2029"), '"\\u0001\x7f\u2028\u2029"')

    def test_keys_that_stringify_alike_are_refused(self):
        with self.assertRaises(ValueError):
            canonical_json({1: "a", "1": "b"})


class TestRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _round_trip(self, source):
        store = TraceStore(str(self.tmp / "traces"), use_workspace_env=False)
        with contextlib.redirect_stderr(io.StringIO()):
            sid = import_jsonl(str(source), store=store)
        raw, _ = session_to_aw_session(store.load_events(sid), store.load_meta(sid))
        self.assertEqual(verify(raw).state, VALID)
        return raw

    def _with_second_request(self, **usage):
        # A second request makes the two token grades sensitive to the input count.
        header, first = _records(EXTERNAL_PRODUCER.read_bytes())[:2]
        second = {
            "type": "usage.report",
            "data": {"provider": "anthropic", "usage": {
                "inputTokens": 3, "outputTokens": 10, **usage,
            }},
            "provenance": {**first["provenance"], "index": 1},
        }
        source = self.tmp / "aw_session.jsonl"
        source.write_bytes(b"".join(canonical_json(r).encode() + b"\n" for r in (header, first, second)))
        return source

    def test_upstream_external_producer(self):
        records = _records(self._round_trip(EXTERNAL_PRODUCER))
        usage = next(r["data"] for r in records if r["type"] == "usage.report")
        self.assertEqual(usage["usage"], {
            "inputTokens": 120, "inputTokensIncludeCache": True,
            "outputTokens": 24, "totalTokens": 144,
        })
        self.assertEqual(usage["durationMs"], 480)
        start, complete = [r["data"] for r in records if r["type"].startswith("tool.execution_")]
        self.assertEqual(start["toolCallId"], complete["toolCallId"])
        self.assertIs(complete["success"], False)
        self.assertEqual(complete["error"], "File not found")

    def test_request_without_usage_is_still_a_request(self):
        raw = self._round_trip(EXTERNAL_PRODUCER.with_name("codex_engine.jsonl"))
        reports = [r["data"] for r in _records(raw) if r["type"] == "usage.report"
                   and r["provenance"]["phase"] == "agent"]
        self.assertEqual([r["requestId"] for r in reports], ["r-1", "r-2", "r-3"])
        self.assertEqual(reports[-1]["usage"], {})
        self.assertNotIn("durationMs", reports[-1])
        source = self._with_second_request()
        rows = _records(source.read_bytes())
        del rows[-1]["data"]["usage"]
        source.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        reports = [r["data"] for r in _records(self._round_trip(source)) if r["type"] == "usage.report"]
        self.assertEqual([r["usage"].get("inputTokens") for r in reports], [120, None])

    def test_legacy_missing_usage_and_invalid_flag(self):
        events = [TraceEvent(EventType.ASSISTANT_RESPONSE, T0, data={
            "source_type": "firewall.token_usage", **extra,
        }) for extra in [
            {"http_status": 503},
            {"native_usage": {"inputTokens": 10, "outputTokens": 1, "inputTokensIncludeCache": 1}},
        ]]
        raw, _ = session_to_aw_session(events)
        reports = [r["data"]["usage"] for r in _records(raw) if r["type"] == "usage.report"]
        self.assertEqual(reports, [{}, {"outputTokens": 1}])

    def test_detection_firewall_does_not_hide_main_agent_reports(self):
        source = self._with_second_request(inputTokensIncludeCache=True)
        detection = {"type": "firewall.token_usage", "data": {"usage": {"outputTokens": 7}},
                     "provenance": {"component": "firewall", "phase": "detection",
                                    "path": "detection/usage.jsonl", "index": 0}}
        source.write_bytes(source.read_bytes() + canonical_json(detection).encode() + b"\n")
        out = _records(self._round_trip(source))
        phases = [r["provenance"]["phase"] for r in out if r["type"] == "usage.report"]
        self.assertEqual(phases, ["agent", "agent", "detection"])

    def test_cache_observations_survive_round_trip(self):
        read = {"cacheReadInputTokens": 25589}
        write = {"cacheCreationInputTokens": 689}
        split = {"inputTokensIncludeCache": False}
        inclusive = {"inputTokensIncludeCache": True}
        zeros = {"cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}
        base = {"inputTokens": 3, "outputTokens": 10}
        cases = [
            ({**split, **read}, {**base, **split, **read}),
            ({**split, **write}, {**base, **split, **write}),
            ({"cacheReadInputTokens": 0}, {**base, "cacheReadInputTokens": 0}),
            ({}, base),
            ({**split, **zeros}, {**base, **inclusive, **zeros, "totalTokens": 13}),
            (inclusive, {**base, **inclusive, "totalTokens": 13}),
            ({**read, **write}, {**base, **inclusive, **read, **write,
                                 "inputTokens": 26281, "totalTokens": 26291}),
            ({**read, **write, "overflowedTokens": ["cacheReadInputTokens"]}, {**base, **write}),
            ({**read, **write, "overflowedTokens": ["cacheCreationInputTokens"]}, {**base, **read}),
            ({**read, **write, "cacheReadTokens": 5, "overflowedTokens": ["cacheReadInputTokens"]},
             {**base, **write}),
            ({**read, **write, "overflowedTokens": "cacheReadInputTokens"}, {"outputTokens": 10}),
            ({"overflowedTokens": ["inputTokens", "outputTokens"]}, {}),
            ({**read, "cacheCreationInputTokens": 2**53}, {**base, **read}),
            ({**read, "cacheCreationInputTokens": 2**53 - 1},
             {**base, **read, "cacheCreationInputTokens": 2**53 - 1}),
            ({**read, **write, "inputTokensIncludeCache": "false"},
             {"outputTokens": 10, **read, **write}),
            ({"cacheReadInputTokens": None, "cacheReadTokens": 9, **write}, {**base, **write}),
            ({"inputTokens": 3.0, "input_tokens": 7, "input_tokens_include_cache": True,
              **read, **write, **split},
             {**base, **inclusive, **read, **write, "inputTokens": 26281, "totalTokens": 26291}),
        ]
        for fields, expected in cases:
            with self.subTest(fields=fields):
                raw = self._round_trip(self._with_second_request(**fields))
                first, second = [r["data"] for r in _records(raw) if r["type"] == "usage.report"]
                self.assertEqual(first["usage"]["totalTokens"], 144)
                self.assertEqual(second["provider"], "anthropic")
                self.assertEqual(second["usage"], expected)

    def test_older_import_uses_original_counts_instead_of_stale_cost(self):
        event = TraceEvent(EventType.ASSISTANT_RESPONSE, T0, data={
            "source_type": "firewall.token_usage", "provider": "anthropic",
            "native_usage": {"inputTokens": 3, "cacheReadInputTokens": 25589,
                             "cacheCreationInputTokens": 689, "extra": 42},
            "usage": {"input_tokens": 0, "cache_read_input_tokens": 25589,
                      "cache_creation_input_tokens": 689},
        })
        raw, _ = session_to_aw_session([event])
        report, = [r["data"] for r in _records(raw) if r["type"] == "usage.report"]
        self.assertEqual(report["usage"], {
            "inputTokens": 26281, "inputTokensIncludeCache": True,
            "cacheReadInputTokens": 25589, "cacheCreationInputTokens": 689,
        })

    @unittest.skipUnless(os.environ.get("GH_AW_BIN"), "set GH_AW_BIN to the gh-aw v1.4.15 binary")
    def test_gh_aw_v1_4_15_grades(self):
        binary = Path(os.environ["GH_AW_BIN"]).resolve()
        version = subprocess.check_output([binary, "version"], cwd=self.tmp, timeout=30)
        self.assertEqual(version.split()[-1], b"v1.4.15")
        (self.tmp / "grade.md").write_text(
            "---\non: workflow_dispatch\ngraders:\n  tool-result-coverage: {}\n---\n# Grade\n",
            encoding="utf-8",
        )

        def grade(name, raw):
            result = json.loads(subprocess.check_output(
                [binary, "graders", "run", "grade.md", name], input=raw, cwd=self.tmp, timeout=30,
            ))
            return result["status"], result["value"]

        exported = self._round_trip(EXTERNAL_PRODUCER)
        for name in ("tool-success-rate", "tool-failure-count", "tool-result-coverage"):
            with self.subTest(grader=name):
                self.assertEqual(grade(name, exported), grade(name, EXTERNAL_PRODUCER.read_bytes()))

        failed = EXTERNAL_PRODUCER.with_name("codex_engine.jsonl")
        exported = self._round_trip(failed)
        for name in ("context-growth", "working-set-rebuild-factor", "execution-step-count", "execution-duration"):
            with self.subTest(grader=name, request="503"):
                self.assertEqual(grade(name, exported), grade(name, failed.read_bytes()))

        for write, status in [(689, "pass"), (0, "pass"), (None, "unavailable")]:
            fields = {"cacheReadInputTokens": 25589}
            if write is not None:
                fields["cacheCreationInputTokens"] = write
            source = self._with_second_request(**fields)
            exported = self._round_trip(source)
            for name in ("context-growth", "working-set-rebuild-factor"):
                with self.subTest(write=write, grader=name):
                    original = grade(name, source.read_bytes())
                    self.assertEqual(original[0], status)
                    self.assertEqual(grade(name, exported), original)

    def test_gh_aw_file_survives_import_and_export(self):
        header = {"type": "session.format", "data": {"version": 1}, "provenance": {
            "component": "collector", "phase": "conclusion",
            "path": "usage/aw_session.jsonl", "index": 0,
        }}

        def agent(record_type, data, index, phase="agent"):
            return {"type": record_type, "data": data, "timestamp": f"2026-12-16T04:04:0{index}Z",
                    "provenance": {"component": "agent", "phase": phase,
                                   "path": "agent-session.jsonl", "index": index}}

        records = [
            header,
            agent("session.init", {"sessionId": "run-9", "sourceEngine": "claude"}, 0),
            agent("tool.execution_start", {"toolCallId": "t1", "toolName": "Bash",
                                           "input": {"command": "ls"}}, 1),
            agent("tool.execution_complete", {"toolCallId": "t1", "toolName": "Bash",
                                              "output": "a.py", "success": True,
                                              "durationMs": 12}, 2),
            agent("usage.report", {"requestId": "req-1", "durationMs": 900, "usage": {
                "inputTokens": 10, "outputTokens": 5, "inputTokensIncludeCache": False,
            }}, 3),
            agent("usage.report", {"requestId": "req-2", "durationMs": 300, "usage": {
                "inputTokens": 7, "outputTokens": 1, "inputTokensIncludeCache": False,
            }}, 4, phase="detection"),
        ]
        prefix = b"".join(canonical_json(r).encode() + b"\n" for r in records)
        source = self.tmp / "aw_session.jsonl"
        source.write_bytes(prefix + checkpoint_line(prefix, len(records)))
        out = _records(self._round_trip(source))
        complete = next(r for r in out if r["type"] == "tool.execution_complete")
        self.assertEqual(complete["data"], {
            "toolCallId": "t1", "toolName": "Bash", "output": "a.py", "success": True,
            "durationMs": 12,
        })
        usage = [r for r in out if r["type"] == "usage.report"]
        self.assertEqual([r["provenance"]["phase"] for r in usage], ["agent", "detection"])
        self.assertEqual([r["data"]["usage"] for r in usage],
                         [r["data"]["usage"] for r in records if r["type"] == "usage.report"])
        self.assertEqual(usage[0]["data"]["durationMs"], 900)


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

    def _args(self, **extra):
        args = argparse.Namespace(
            trace_dir=str(self.trace), session_id=self.sid, format="aw-session", output="",
            endpoint=None, header=[], protocol=None, agent_id=None, scores=False,
            metrics=False, backend=None, anonymize=False, include_subagents=False,
            service_name="agent-strace", since=None, until=None, all=False,
        )
        for key, value in extra.items():
            setattr(args, key, value)
        return args

    def _export(self, **extra):
        args = self._args(**extra)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cmd_export(args)
        return code, out.getvalue(), err.getvalue()

    def test_output_file_is_written_as_bytes(self):
        path = self.tmp / "out.jsonl"
        code, out, err = self._export(output=str(path))
        self.assertEqual((code, out), (0, ""))
        self.assertTrue(err.startswith(f"aw_session export written to {path}\n"))
        self.assertEqual(verify(path.read_bytes()).state, VALID)

    def test_stdout(self):
        code, out, err = self._export()
        self.assertEqual(code, 0)
        self.assertEqual(verify(out.encode("utf-8")).state, VALID)
        self.assertIn("records and a session.checkpoint", err)

    def test_stdout_gets_the_exact_bytes(self):
        raw = io.BytesIO()
        stdout = io.TextIOWrapper(raw, encoding="utf-8", newline="\r\n")
        args = self._args()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cmd_export(args), 0)
        stdout.flush()
        # The text layer would turn LF into CRLF; the bytes bypass it.
        self.assertNotIn(b"\r\n", raw.getvalue())
        self.assertEqual(verify(raw.getvalue()).state, VALID)

    def test_anonymize_is_refused(self):
        path = self.tmp / "out.jsonl"
        code, out, err = self._export(anonymize=True, output=str(path))
        self.assertEqual(
            (code, out, err),
            (1, "", "--anonymize is not used with --format aw-session; "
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


if __name__ == "__main__":
    unittest.main()
