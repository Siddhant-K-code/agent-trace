"""Replay recorded provider hook payloads and check them against the capture matrix.

Each fixture in ``tests/fixtures/capture_matrix/`` is a sanitized recording of
a real CLI run with agent-strace hooks installed. Hook names, event
order, payload keys and value types are as the provider emitted them; ids,
paths, prompts, tool output, model names and timestamps are synthetic.

Only the hooks that ``agent-strace setup`` registers are replayed through
``hook_main``. The rest show what the provider exposes that agent-strace does
not record. A verified capture-matrix entry names this file as its
``fixture_test_reference``. Older recordings stay as legacy fixtures so the
hooks keep handling payloads from earlier CLI releases.
"""

import argparse
import copy
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from agent_trace.cli import _claude_hooks_config, _codex_hooks_config, _copilot_hooks_config
from agent_trace.cognitive_debt import modified_file_lines
from agent_trace.failures import count_session_errors
from agent_trace.health import assess_session, load_capture_matrix
from agent_trace.hooks import _PROVIDER_ENV, IMPLICIT_SESSION_SOURCE, hook_main
from agent_trace.models import EventType
from agent_trace.otlp import session_to_otlp_genai
from agent_trace.store import TraceStore
from agent_trace.subagent import build_tree, in_session_subagents
from agent_trace.timeline import build_timeline
from agent_trace.validation import validate_trace_directory

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "capture_matrix"
REFERENCE = "tests/test_capture_matrix_fixtures.py"
FIXTURES = {
    "claude": "claude-2.1.353.json",
    "copilot": "copilot-1.0.129.json",
    "codex": "codex-0.179.0.json",
}
COPILOT_1_0_103_FIXTURE = "copilot-1.0.103-0.json"
LEGACY_COPILOT_FIXTURE = "copilot-1.0.94-3.json"
CODEX_0_167_FIXTURE = "codex-0.167.0-alpha.3.2.json"
LEGACY_CODEX_FIXTURE = "codex-0.163.0-alpha.11.json"
# Codex hooks that fired in the recording but that setup does not register.
UNREGISTERED_CODEX_HOOKS = {"PreModelRequest"}
# Codex hooks that releases before 0.164.0 do not have.
MODEL_REQUEST_CODEX_HOOKS = {"PostModelRequest"}
# Claude Code hooks that fired in both recordings but that setup does not register.
UNREGISTERED_CLAUDE_HOOKS = {
    "PostToolBatch", "MessageDisplay", "PermissionRequest", "SubagentStart", "SubagentStop",
}
TOKEN_USAGE_KEYS = {
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
}
SYNTHETIC_ID = re.compile(r"^[cd]\d{7}-0000-4000-8000-\d{12}$")
# Real Claude Code agent ids are "a" and 16 hex digits. The fixture's synthetic
# ids use decimal digits only, so this pattern rejects any real id containing a-f.
SYNTHETIC_CLAUDE_AGENT_ID = re.compile(r"^a\d{16}$")


def load_fixture(name):
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def registered_hooks(provider):
    """Return ``{provider hook event: (matcher, hook subcommand)}`` from setup."""
    args = argparse.Namespace(redact=False, no_redact=False)
    registered = {}
    if provider == "copilot":
        for event, entries in _copilot_hooks_config(args)["hooks"].items():
            registered[event] = ("", entries[0]["command"].split()[-1])
    elif provider in ("codex", "claude"):
        config = _codex_hooks_config(args) if provider == "codex" else _claude_hooks_config(args)
        for event, groups in config["hooks"].items():
            group = groups[0]
            registered[event] = (group.get("matcher", ""), group["hooks"][0]["command"].split()[-1])
    else:
        raise AssertionError(f"no hook config for {provider}")
    return registered


def matcher_applies(matcher, event, payload):
    if matcher in ("", "*"):
        return True
    value = payload.get("source") if event == "SessionStart" else payload.get("tool_name", "")
    return re.fullmatch(matcher, str(value or "")) is not None


def observed_capabilities(events):
    """Map recorded events to capture-matrix capabilities."""
    observed = set()
    for item in events:
        kind = item.event_type
        if kind == EventType.SESSION_START:
            observed.add("session_start")
        elif kind == EventType.SESSION_END:
            observed.add("session_end")
        elif kind == EventType.USER_PROMPT and item.data.get("prompt"):
            observed.add("prompt")
        elif kind == EventType.ASSISTANT_RESPONSE:
            if item.data.get("hook_event") == "stop":
                observed.add("stop")
            if item.data.get("text"):
                observed.add("response")
        elif kind in (EventType.TOOL_CALL, EventType.TOOL_RESULT):
            observed.add("tool")
        elif kind == EventType.ERROR:
            observed.add("error")
        elif kind == EventType.FILE_WRITE:
            observed.add("file")
    return observed


class _ReplayChecks:
    """Checks shared by every provider fixture; mixed into a TestCase."""

    provider = ""
    fixture_name = ""
    agent_id_pattern = SYNTHETIC_ID

    @classmethod
    def setUpClass(cls):
        cls.fixture_name = cls.fixture_name or FIXTURES[cls.provider]
        cls.fixture = load_fixture(cls.fixture_name)
        cls.matrix = load_capture_matrix()
        cls.entry = cls.matrix.entry(cls.provider)

    def setUp(self):
        env = patch.dict(os.environ, {"DO_NOT_TRACK": "1"}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (
            *_PROVIDER_ENV.values(),
            "AGENT_TRACE_REDACT",
            "AGENT_STRACE_TENANT_ID",
            "AGENT_STRACE_WORKSPACE",
            "AGENT_STRACE_ENDPOINT",
        ):
            os.environ.pop(name, None)

    def replay(self, scenario):
        """Replay one scenario into a fresh store; return (store, skipped events)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        trace_dir = str(Path(tmp.name) / ".agent-traces")
        os.environ["AGENT_TRACE_DIR"] = trace_dir
        registered = registered_hooks(self.provider)
        skipped = []
        for hook in self.fixture["scenarios"][scenario]["hooks"]:
            event, payload = hook["event"], hook["payload"]
            if event not in registered or not matcher_applies(registered[event][0], event, payload):
                skipped.append(event)
                continue
            err = io.StringIO()
            with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), redirect_stderr(err):
                hook_main(["--provider", self.provider, registered[event][1]])
            self.assertEqual(err.getvalue(), "", f"{scenario}: {event}")
        return TraceStore(trace_dir), skipped

    def sessions(self, store):
        return {meta.session_id: meta for meta in store.list_sessions()}

    def written_lines(self, scenario):
        """Return cognitive-debt's agent-written lines per file for *scenario*."""
        store, _ = self.replay(scenario)
        events = [event for session_id in self.sessions(store) for event in store.load_events(session_id)]
        return modified_file_lines(events)

    def health(self, store, session_id):
        return assess_session(
            store,
            session_id,
            store.load_meta(session_id),
            store.load_events(session_id),
            self.matrix,
        )

    @staticmethod
    def validate(store, session_id):
        return validate_trace_directory(Path(store.base_dir).resolve() / session_id)

    @staticmethod
    def codes(report, kind):
        return [r.code for r in report.result.reasons if r.kind.value == kind]

    def test_entry_is_verified_by_this_fixture(self):
        self.assertIsNotNone(self.entry)
        self.assertEqual(self.entry["verification_status"], "verified")
        self.assertEqual(self.entry["tested_version"], self.fixture["tested_version"])
        self.assertEqual(self.entry["last_verified"], self.fixture["recorded"])
        self.assertEqual(self.entry["fixture_test_reference"], REFERENCE)
        self.assertEqual(self.fixture["provider"], self.provider)

    def test_fixture_values_are_synthetic(self):
        raw = (FIXTURE_DIR / self.fixture_name).read_text(encoding="utf-8")
        for marker in ("/Users/", "/home/", "/private/", "/var/folders/", "/tmp/", "\\Users\\"):
            self.assertNotIn(marker, raw)
        for scenario in self.fixture["scenarios"].values():
            for hook in scenario["hooks"]:
                payload = hook["payload"]
                for key in ("sessionId", "session_id"):
                    if key in payload:
                        self.assertRegex(payload[key], SYNTHETIC_ID)
                for key in ("agentId", "agent_id", "parentAgentId", "parent_agent_id"):
                    if key in payload:
                        self.assertRegex(payload[key], self.agent_id_pattern)
                self.assertEqual(payload.get("cwd"), "/workspace/project")

    def test_every_registered_hook_fired_in_the_recording(self):
        fired = {
            hook["event"]
            for scenario in self.fixture["scenarios"].values()
            for hook in scenario["hooks"]
        }
        self.assertLessEqual(set(registered_hooks(self.provider)), fired)

    def test_observed_coverage_matches_the_entry(self):
        observed = set()
        for scenario in self.fixture["scenarios"]:
            store, _ = self.replay(scenario)
            for session_id in self.sessions(store):
                observed |= observed_capabilities(store.load_events(session_id))
        for capability, value in self.entry["coverage"].items():
            with self.subTest(capability=capability, value=value):
                if value == "captured":
                    self.assertIn(capability, observed)
                elif value == "unavailable":
                    self.assertNotIn(capability, observed)

    def test_no_session_is_invalid_or_unmapped(self):
        for scenario in self.fixture["scenarios"]:
            store, _ = self.replay(scenario)
            for session_id in self.sessions(store):
                with self.subTest(scenario=scenario, session=session_id):
                    report = self.health(store, session_id)
                    self.assertEqual(report.result.status.value, "partial")
                    self.assertEqual(report.provider.provider, self.provider)
                    self.assertIs(report.entry, self.entry)
                    self.assertEqual(report.result.capture_matrix_version, self.matrix.version)


class _CopilotChecks(_ReplayChecks):
    provider = "copilot"

    def main_and_child(self, store):
        sessions = self.sessions(store)
        main = [m for m in sessions.values() if IMPLICIT_SESSION_SOURCE not in m.command]
        child = [m for m in sessions.values() if IMPLICIT_SESSION_SOURCE in m.command]
        return main, child

    def assert_main_session_boundaries(self, scenarios):
        for scenario in scenarios:
            store, _ = self.replay(scenario)
            (main,), _ = self.main_and_child(store)
            events = store.load_events(main.session_id)
            with self.subTest(scenario=scenario):
                self.assertEqual(
                    [e.event_type for e in events[:2]],
                    [EventType.SESSION_START, EventType.USER_PROMPT],
                )
                self.assertEqual(events[-1].event_type, EventType.SESSION_END)
                self.assertEqual(main.agent_name, "github-copilot")
                self.assertIsNotNone(main.ended_at)
                report = self.health(store, main.session_id)
                self.assertNotIn("events_before_session_start", self.codes(report, "observed"))
                self.assertNotIn(
                    "declared_events_before_session_start",
                    self.codes(report, "provider_limitation"),
                )
                self.assertIs(report.session_finalized, True)
                validation = self.validate(store, main.session_id)
                self.assertNotEqual(validation.status, "invalid")
                self.assertNotIn("declared_events_before_session_start", validation.labels)


class TestCopilotFixture(_CopilotChecks, unittest.TestCase):
    """Copilot CLI with toolCallId. Explicit denial need not send notification."""

    denied_tool = "bash"
    denial_hooks = ["userPromptTransformed", "permissionRequest"]

    def test_cognitive_debt_counts_the_edit_tool_line(self):
        self.assertEqual(self.written_lines("tool"), {"/workspace/project/notes.txt": 1})

    def hook_payloads(self, scenario, event):
        return [
            h["payload"] for h in self.fixture["scenarios"][scenario]["hooks"]
            if h["event"] == event
        ]

    def test_session_start_precedes_prompt_in_this_recording(self):
        self.assertEqual(self.entry["events_before_start"], ["user_prompt"])
        self.assert_main_session_boundaries(self.fixture["scenarios"])

    def test_prompt_follows_session_start_within_a_tenth_of_a_second(self):
        # Both recordings put sessionStart first, but userPromptSubmitted
        # followed within tens of milliseconds and Copilot did not wait for the
        # sessionStart hook to exit. The two hook processes race, so a live
        # trace can still begin with user_prompt; the entry keeps declaring it.
        for scenario in self.fixture["scenarios"]:
            (start,) = self.hook_payloads(scenario, "sessionStart")
            prompt = self.hook_payloads(scenario, "userPromptSubmitted")[0]
            with self.subTest(scenario=scenario):
                self.assertEqual(prompt["sessionId"], start["sessionId"])
                self.assertGreaterEqual(prompt["timestamp"], start["timestamp"])
                self.assertLess(prompt["timestamp"] - start["timestamp"], 100)

    def test_tool_results_pair_by_call_id(self):
        store, skipped = self.replay("tool")
        self.assertEqual(skipped, ["userPromptTransformed", "permissionRequest", "permissionRequest"])
        (main,), child = self.main_and_child(store)
        self.assertEqual(child, [])
        events = store.load_events(main.session_id)
        calls = [e for e in events if e.event_type == EventType.TOOL_CALL]
        results = [e for e in events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual([c.data["tool_name"] for c in calls], ["view", "bash", "edit"])
        self.assertEqual(len(results), 3)
        by_id = {c.data["tool_use_id"]: c for c in calls}
        self.assertEqual(len(by_id), 3)
        for result in results:
            with self.subTest(tool=result.data["tool_name"]):
                call = by_id[result.data["tool_use_id"]]
                self.assertEqual(result.parent_id, call.event_id)
                self.assertEqual(result.data["tool_name"], call.data["tool_name"])
        self.assertEqual(self.codes(self.health(store, main.session_id), "observed"), [])

    def test_failed_tool_is_an_error_and_a_failed_command_is_a_result(self):
        store, skipped = self.replay("tool_failure")
        self.assertEqual(skipped, ["userPromptTransformed", "permissionRequest"])
        (main,), _ = self.main_and_child(store)
        events = store.load_events(main.session_id)
        calls = {
            e.data["tool_name"]: e for e in events if e.event_type == EventType.TOOL_CALL
        }
        (error,) = [e for e in events if e.event_type == EventType.ERROR]
        (result,) = [e for e in events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(main.errors, 1)
        self.assertEqual(error.data["tool_name"], "view")
        self.assertEqual(error.parent_id, calls["view"].event_id)
        # The shell command exits 1, but postToolUse reports resultType
        # success; the exit code is only in the result text.
        self.assertEqual(result.data["tool_name"], "bash")
        self.assertEqual(result.parent_id, calls["bash"].event_id)
        self.assertIn("exit code 1", result.data["result"])

    def test_stop_has_no_response_text_model_or_tokens(self):
        for scenario in ("plain", "tool"):
            store, _ = self.replay(scenario)
            (main,), _ = self.main_and_child(store)
            events = store.load_events(main.session_id)
            stops = [e for e in events if e.event_type == EventType.ASSISTANT_RESPONSE]
            start = next(e for e in events if e.event_type == EventType.SESSION_START)
            with self.subTest(scenario=scenario):
                self.assertEqual([s.data["text"] for s in stops], [""])
                self.assertEqual(stops[0].data["stop_reason"], "end_turn")
                self.assertEqual(start.data["model"], "")
                self.assertEqual(main.total_tokens, 0)

    def test_plain_prompt_records_no_tool_events(self):
        store, skipped = self.replay("plain")
        self.assertEqual(skipped, ["userPromptTransformed"])
        (main,), child = self.main_and_child(store)
        self.assertEqual(child, [])
        self.assertEqual(
            [e.event_type for e in store.load_events(main.session_id)],
            [
                EventType.SESSION_START,
                EventType.USER_PROMPT,
                EventType.ASSISTANT_RESPONSE,
                EventType.SESSION_END,
            ],
        )

    def test_session_end_reason(self):
        expected = {scenario: "complete" for scenario in self.fixture["scenarios"]}
        expected["interactive"] = "user_exit"
        for scenario, reason in expected.items():
            store, _ = self.replay(scenario)
            (main,), _ = self.main_and_child(store)
            (end,) = [
                e for e in store.load_events(main.session_id)
                if e.event_type == EventType.SESSION_END
            ]
            with self.subTest(scenario=scenario):
                self.assertEqual(end.data["reason"], reason)

    def test_denied_tool_leaves_an_unpaired_call(self):
        store, skipped = self.replay("permission_denied")
        self.assertEqual(skipped, self.denial_hooks)
        (main,), _ = self.main_and_child(store)
        events = store.load_events(main.session_id)
        kinds = [e.event_type for e in events]
        (call,) = [e for e in events if e.event_type == EventType.TOOL_CALL]
        self.assertEqual(call.data["tool_name"], self.denied_tool)
        self.assertTrue(call.data["tool_use_id"])
        self.assertNotIn(EventType.TOOL_RESULT, kinds)
        self.assertNotIn(EventType.ERROR, kinds)
        self.assertIn("unpaired_tool_call", self.codes(self.health(store, main.session_id), "observed"))

    def test_unregistered_hooks(self):
        registered = set(registered_hooks(self.provider))
        fired = {
            hook["event"]
            for scenario in self.fixture["scenarios"].values()
            for hook in scenario["hooks"]
        }
        self.assertEqual(fired - registered, set(self.denial_hooks))
        # userPromptTransformed follows every userPromptSubmitted, parent and
        # child, with the prompt and the text sent to the model.
        for scenario in self.fixture["scenarios"]:
            submitted = self.hook_payloads(scenario, "userPromptSubmitted")
            transformed = self.hook_payloads(scenario, "userPromptTransformed")
            with self.subTest(scenario=scenario):
                self.assertEqual(
                    [(p["sessionId"], p["prompt"]) for p in transformed],
                    [(p["sessionId"], p["prompt"]) for p in submitted],
                )
                for payload in transformed:
                    self.assertTrue(payload["transformedPrompt"].endswith(payload["prompt"]))

    def test_subagent_hooks_link_the_child_to_the_parent(self):
        store, skipped = self.replay("subagent")
        self.assertEqual(skipped, ["userPromptTransformed", "userPromptTransformed"])
        (main,), (child,) = self.main_and_child(store)

        for event in ("subagentStart", "subagentStop"):
            (payload,) = self.hook_payloads("subagent", event)
            self.assertTrue(payload["agentId"].startswith(child.session_id))
            self.assertTrue(payload["sessionId"].startswith(main.session_id))
            self.assertNotIn("toolCallId", payload)

        main_events = store.load_events(main.session_id)
        (task_call,) = [e for e in main_events if e.event_type == EventType.TOOL_CALL]
        (task_result,) = [e for e in main_events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(task_call.data["tool_name"], "task")
        self.assertEqual(task_result.parent_id, task_call.event_id)
        (start,) = [e for e in main_events if e.event_type == EventType.SUBAGENT_START]
        (stop,) = [e for e in main_events if e.event_type == EventType.SUBAGENT_STOP]
        for event in (start, stop):
            self.assertEqual(event.data["child_session_id"], child.session_id)
            self.assertEqual(event.data["agent_type"], "explore")
            self.assertEqual(event.parent_id, task_call.event_id)
            self.assertNotIn("response", event.data)
        self.assertEqual(start.data["child_link"], "missing_child")
        self.assertEqual(stop.data["child_link"], "linked")

        self.assertEqual(child.parent_session_id, main.session_id)
        self.assertEqual(child.parent_event_id, task_call.event_id)
        self.assertEqual(child.depth, 1)
        self.assertIsNone(child.ended_at)
        child_events = store.load_events(child.session_id)
        (child_call,) = [e for e in child_events if e.event_type == EventType.TOOL_CALL]
        (child_result,) = [e for e in child_events if e.event_type == EventType.TOOL_RESULT]
        self.assertEqual(child_result.parent_id, child_call.event_id)
        self.assertEqual(child_result.data["tool_use_id"], child_call.data["tool_use_id"])
        self.assertNotEqual(child_call.data["tool_use_id"], task_call.data["tool_use_id"])

        report = self.health(store, child.session_id)
        self.assertEqual(
            self.codes(report, "observed"),
            ["missing_session_start", "missing_session_end"],
        )


class TestCopilot107Fixture(TestCopilotFixture):
    """A denied file creation at a permission prompt also fired notification."""

    fixture_name = "copilot-1.0.107.json"
    denied_tool = "create"
    denial_hooks = ["userPromptTransformed", "permissionRequest", "notification"]

    def test_entry_is_verified_by_this_fixture(self):
        self.assertEqual(self.fixture["provider"], self.provider)
        self.assertEqual(self.fixture["tested_version"], "1.0.107")
        self.assertNotEqual(self.entry["tested_version"], self.fixture["tested_version"])


class TestCopilot103Fixture(_CopilotChecks, unittest.TestCase):
    """Copilot CLI 1.0.103-0: tool hooks carry no call ID, so results pair by
    tool name. Kept so the hooks keep handling payloads without toolCallId."""

    fixture_name = COPILOT_1_0_103_FIXTURE

    def test_entry_is_verified_by_this_fixture(self):
        self.assertEqual(self.fixture["provider"], self.provider)
        self.assertEqual(self.fixture["tested_version"], "1.0.103-0")
        self.assertNotEqual(self.entry["tested_version"], self.fixture["tested_version"])

    def test_session_start_precedes_prompt_in_this_recording(self):
        # Copilot does not fire the two in a fixed order: 1.0.94-3 always sent
        # userPromptSubmitted first, 1.0.103-0 did so in some runs, so the
        # entry still declares it (see TestCopilotLegacyFixture).
        self.assertEqual(self.entry["events_before_start"], ["user_prompt"])
        self.assert_main_session_boundaries(
            ("tool", "tool_failure", "permission_denied", "subagent")
        )

    def test_tool_result_pairs_by_name_without_a_call_id(self):
        store, skipped = self.replay("tool")
        self.assertEqual(skipped, [])
        (main,), child = self.main_and_child(store)
        self.assertEqual(child, [])
        events = store.load_events(main.session_id)
        call = next(e for e in events if e.event_type == EventType.TOOL_CALL)
        result = next(e for e in events if e.event_type == EventType.TOOL_RESULT)
        self.assertNotIn("tool_use_id", call.data)
        self.assertEqual(result.parent_id, call.event_id)
        self.assertEqual(self.codes(self.health(store, main.session_id), "observed"), [])

    def test_failed_tool_is_an_error_event(self):
        store, _ = self.replay("tool_failure")
        (main,), _ = self.main_and_child(store)
        errors = [e for e in store.load_events(main.session_id) if e.event_type == EventType.ERROR]
        self.assertEqual(len(errors), 1)
        self.assertEqual(main.errors, 1)

    def test_stop_has_no_response_text_model_or_tokens(self):
        store, _ = self.replay("tool")
        (main,), _ = self.main_and_child(store)
        events = store.load_events(main.session_id)
        stops = [e for e in events if e.event_type == EventType.ASSISTANT_RESPONSE]
        self.assertEqual([s.data["text"] for s in stops], [""])
        self.assertEqual(stops[0].data["stop_reason"], "end_turn")
        start = next(e for e in events if e.event_type == EventType.SESSION_START)
        self.assertEqual(start.data["model"], "")
        self.assertEqual(main.total_tokens, 0)

    def test_denied_tool_leaves_an_unpaired_call(self):
        # In this recording the model retried the denied tool once.
        store, skipped = self.replay("permission_denied")
        self.assertEqual(
            skipped,
            ["permissionRequest", "notification", "permissionRequest", "notification"],
        )
        (main,), _ = self.main_and_child(store)
        kinds = [e.event_type for e in store.load_events(main.session_id)]
        self.assertEqual(kinds.count(EventType.TOOL_CALL), 2)
        self.assertNotIn(EventType.TOOL_RESULT, kinds)
        self.assertNotIn(EventType.ERROR, kinds)
        self.assertIn("unpaired_tool_call", self.codes(self.health(store, main.session_id), "observed"))

    def test_subagent_hooks_link_the_child_to_the_parent(self):
        store, skipped = self.replay("subagent")
        self.assertEqual(skipped, [])
        (main,), (child,) = self.main_and_child(store)

        hooks = self.fixture["scenarios"]["subagent"]["hooks"]
        for event in ("subagentStart", "subagentStop"):
            payload = next(h["payload"] for h in hooks if h["event"] == event)
            self.assertTrue(payload["agentId"].startswith(child.session_id))
            self.assertTrue(payload["sessionId"].startswith(main.session_id))

        main_events = store.load_events(main.session_id)
        (task_call,) = [e for e in main_events if e.event_type == EventType.TOOL_CALL]
        self.assertEqual(task_call.data["tool_name"], "task")
        (start,) = [e for e in main_events if e.event_type == EventType.SUBAGENT_START]
        (stop,) = [e for e in main_events if e.event_type == EventType.SUBAGENT_STOP]
        for event in (start, stop):
            self.assertEqual(event.data["child_session_id"], child.session_id)
            self.assertEqual(event.data["agent_type"], "explore")
            self.assertEqual(event.parent_id, task_call.event_id)
            self.assertNotIn("response", event.data)
        # The child has no metadata yet when subagentStart fires.
        self.assertEqual(start.data["child_link"], "missing_child")
        self.assertEqual(stop.data["child_link"], "linked")
        self.assertEqual(stop.data["stop_reason"], "end_turn")

        self.assertEqual(child.command, f"github-copilot ({IMPLICIT_SESSION_SOURCE})")
        self.assertEqual(child.parent_session_id, main.session_id)
        self.assertEqual(child.parent_event_id, task_call.event_id)
        self.assertEqual(child.depth, 1)
        self.assertIsNone(child.ended_at)
        kinds = [e.event_type for e in store.load_events(child.session_id)]
        self.assertNotIn(EventType.SESSION_START, kinds)
        self.assertNotIn(EventType.SESSION_END, kinds)
        self.assertIn(EventType.USER_PROMPT, kinds)
        self.assertIn(EventType.TOOL_CALL, kinds)

        tree = build_tree(store, main.session_id)
        self.assertEqual([c.meta.session_id for c in tree.children], [child.session_id])

        report = self.health(store, child.session_id)
        self.assertEqual(report.provider.source, "hook_events")
        self.assertIsNone(report.session_finalized)
        self.assertEqual(
            self.codes(report, "observed"),
            ["missing_session_start", "missing_session_end"],
        )


class TestCopilotLegacyFixture(TestCopilot103Fixture):
    """Copilot CLI 1.0.94-3: prompt before sessionStart, and a subagentStart
    payload that does not name the child. Some 1.0.103-0 runs still send this
    shape, so the hooks must keep handling it."""

    fixture_name = LEGACY_COPILOT_FIXTURE

    def test_entry_is_verified_by_this_fixture(self):
        self.assertEqual(self.fixture["provider"], self.provider)
        self.assertEqual(self.fixture["tested_version"], "1.0.94-3")
        self.assertNotEqual(self.entry["tested_version"], self.fixture["tested_version"])

    def test_session_start_precedes_prompt_in_this_recording(self):
        self.skipTest("1.0.94-3 fired the prompt first; see the declared-order test")

    def test_prompt_precedes_session_start_and_health_accepts_the_declared_order(self):
        for scenario in ("tool", "tool_failure", "permission_denied", "subagent"):
            store, _ = self.replay(scenario)
            (main,), _ = self.main_and_child(store)
            events = store.load_events(main.session_id)
            with self.subTest(scenario=scenario):
                self.assertEqual(
                    [e.event_type for e in events[:2]],
                    [EventType.USER_PROMPT, EventType.SESSION_START],
                )
                report = self.health(store, main.session_id)
                self.assertNotIn("events_before_session_start", self.codes(report, "observed"))
                self.assertIn(
                    "declared_events_before_session_start",
                    self.codes(report, "provider_limitation"),
                )

    def test_validate_accepts_the_declared_order(self):
        for scenario in ("tool", "tool_failure", "permission_denied", "subagent"):
            store, _ = self.replay(scenario)
            (main,), _ = self.main_and_child(store)
            validation = self.validate(store, main.session_id)
            findings = [(f.code, f.severity) for f in validation.findings]
            with self.subTest(scenario=scenario):
                self.assertNotIn(("events_before_session_start", "error"), findings)
                self.assertEqual(
                    findings.count(("declared_events_before_session_start", "info")), 1
                )
                self.assertIn("declared_events_before_session_start", validation.labels)
                # The denied tool call has no outcome, which is still a warning.
                expected = "partial" if scenario == "permission_denied" else "valid"
                self.assertEqual(validation.status, expected)

    def test_otlp_evidence_accepts_the_declared_order(self):
        for scenario in ("tool", "tool_failure", "permission_denied", "subagent"):
            store, _ = self.replay(scenario)
            (main,), _ = self.main_and_child(store)
            payload = session_to_otlp_genai(
                store.load_meta(main.session_id), store.load_events(main.session_id)
            )
            root = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            attrs = {a["key"]: a["value"] for a in root["attributes"]}
            gaps = json.loads(attrs["agent.strace.evidence.gaps"]["stringValue"])
            with self.subTest(scenario=scenario):
                self.assertNotIn("events_before_session_start", [g["code"] for g in gaps])
                self.assertIn(
                    ("declared_events_before_session_start", "provider_limitation"),
                    [(g["code"], g["kind"]) for g in gaps],
                )

    def test_denied_tool_leaves_an_unpaired_call(self):
        store, skipped = self.replay("permission_denied")
        self.assertEqual(skipped, ["permissionRequest", "notification"])
        (main,), _ = self.main_and_child(store)
        kinds = [e.event_type for e in store.load_events(main.session_id)]
        self.assertEqual(kinds.count(EventType.TOOL_CALL), 1)
        self.assertIn("unpaired_tool_call", self.codes(self.health(store, main.session_id), "observed"))

    def test_subagent_hooks_link_the_child_to_the_parent(self):
        store, skipped = self.replay("subagent")
        self.assertEqual(skipped, [])
        (main,), (child,) = self.main_and_child(store)
        main_events = store.load_events(main.session_id)
        (task_call,) = [e for e in main_events if e.event_type == EventType.TOOL_CALL]
        (start,) = [e for e in main_events if e.event_type == EventType.SUBAGENT_START]
        (stop,) = [e for e in main_events if e.event_type == EventType.SUBAGENT_STOP]
        self.assertNotIn("child_session_id", start.data)
        self.assertNotIn("child_link", start.data)
        self.assertEqual(start.parent_id, task_call.event_id)
        self.assertEqual(stop.data["child_session_id"], child.session_id)
        self.assertEqual(stop.data["child_link"], "linked")
        self.assertEqual(stop.parent_id, task_call.event_id)
        self.assertEqual(child.parent_session_id, main.session_id)
        self.assertEqual(child.parent_event_id, task_call.event_id)
        self.assertEqual(child.depth, 1)


class _CodexChecks(_ReplayChecks):
    provider = "codex"
    subagent_scenarios = ("subagent",)
    start_before_wait_scenario = "subagent"

    def only_session(self, store):
        (meta,) = self.sessions(store).values()
        return meta

    def assert_only_unregistered_skipped(self, skipped):
        self.assertLessEqual(set(skipped), UNREGISTERED_CODEX_HOOKS)

    def test_unregistered_hooks_are_not_set_up(self):
        self.assertFalse(UNREGISTERED_CODEX_HOOKS & set(registered_hooks(self.provider)))

    def test_session_end_finishes_every_session(self):
        for scenario in self.fixture["scenarios"]:
            store, skipped = self.replay(scenario)
            meta = self.only_session(store)
            events = store.load_events(meta.session_id)
            with self.subTest(scenario=scenario):
                self.assert_only_unregistered_skipped(skipped)
                self.assertEqual(events[-1].event_type, EventType.SESSION_END)
                self.assertEqual(events[-1].data["reason"], "other")
                self.assertEqual(
                    [e.event_type for e in events].count(EventType.SESSION_END), 1
                )
                self.assertIsNotNone(meta.ended_at)
                report = self.health(store, meta.session_id)
                self.assertIs(report.session_finalized, True)
                self.assertEqual(self.codes(report, "observed"), [])

    def model_requests(self, scenario):
        return [
            h["payload"] for h in self.fixture["scenarios"][scenario]["hooks"]
            if h["event"] == "PostModelRequest"
        ]

    def test_tool_session_records_each_model_request(self):
        store, skipped = self.replay("tool")
        self.assert_only_unregistered_skipped(skipped)
        meta = self.only_session(store)
        events = store.load_events(meta.session_id)
        self.assertEqual(
            [e.event_type for e in events],
            [
                EventType.SESSION_START,
                EventType.USER_PROMPT,
                EventType.LLM_RESPONSE,
                EventType.TOOL_CALL,
                EventType.TOOL_RESULT,
                EventType.LLM_RESPONSE,
                EventType.ASSISTANT_RESPONSE,
                EventType.SESSION_END,
            ],
        )
        self.assertEqual(events[0].data["model"], "synthetic-model")
        self.assertEqual(events[3].data["tool_name"], "Bash")
        self.assertIn("command", events[3].data["arguments"])
        self.assertTrue(events[-2].data["text"])
        usage = [p["token_usage"] for p in self.model_requests("tool")]
        self.assertEqual(meta.llm_requests, 0)
        self.assertEqual(meta.total_tokens, sum(u["total_tokens"] for u in usage))

    def test_post_model_request_records_token_usage(self):
        for scenario in self.fixture["scenarios"]:
            payloads = self.model_requests(scenario)
            store, skipped = self.replay(scenario)
            meta = self.only_session(store)
            events = store.load_events(meta.session_id)
            responses = [e for e in events if e.event_type == EventType.LLM_RESPONSE]
            with self.subTest(scenario=scenario):
                self.assertTrue(payloads)
                self.assertNotIn("PostModelRequest", skipped)
                self.assertEqual(len(responses), len(payloads))
                for payload, event in zip(payloads, responses):
                    usage = payload["token_usage"]
                    self.assertEqual(payload["status"], "completed")
                    self.assertIsNone(payload["error"])
                    self.assertEqual(set(usage), TOKEN_USAGE_KEYS)
                    self.assertTrue(all(isinstance(v, int) for v in usage.values()))
                    # Codex semantics: cache counts are part of input_tokens,
                    # reasoning is part of output_tokens.
                    self.assertEqual(
                        usage["total_tokens"], usage["input_tokens"] + usage["output_tokens"]
                    )
                    self.assertLessEqual(
                        usage["cached_input_tokens"] + usage["cache_write_input_tokens"],
                        usage["input_tokens"],
                    )
                    self.assertLessEqual(
                        usage["reasoning_output_tokens"], usage["output_tokens"]
                    )

                    self.assertEqual(event.parent_id, "")
                    self.assertEqual(event.data["hook_event"], "post_model_request")
                    self.assertEqual(event.data["token_usage"], usage)
                    for key in ("input_tokens", "output_tokens", "total_tokens"):
                        self.assertEqual(event.data[key], usage[key])
                    self.assertEqual(event.data["model"], payload["model"])
                    self.assertEqual(event.data["turn_id"], payload["turn_id"])
                    for key in ("request_id", "thread_id", "response_id"):
                        self.assertNotIn(key, event.data)
                    self.assertEqual(event.data["status"], "completed")
                    self.assertNotIn("error", event.data)
                    self.assertEqual(event.data.get("agent_id"), payload.get("agent_id"))
                    self.assertEqual(event.data.get("agent_type"), payload.get("agent_type"))
                self.assertEqual(meta.llm_requests, 0)
                self.assertEqual(
                    meta.total_tokens,
                    sum(p["token_usage"]["total_tokens"] for p in payloads),
                )
                self.assertNotIn(EventType.LLM_REQUEST, {e.event_type for e in events})

                validation = validate_trace_directory(
                    Path(store.base_dir).resolve() / meta.session_id
                )
                self.assertEqual(validation.summary["state"], "consistent")
                self.assertEqual(validation.status, "valid")
                self.assertIn("declared_results_without_requests", validation.labels)
                self.assertNotIn("orphan_parent", validation.labels)
                self.assertEqual(
                    [(f.code, f.severity) for f in validation.findings],
                    [("declared_results_without_requests", "info")],
                )

                report = self.health(store, meta.session_id)
                self.assertEqual(self.codes(report, "observed"), [])
                self.assertEqual(
                    self.codes(report, "provider_limitation").count(
                        "declared_results_without_requests"
                    ),
                    1,
                )
        subagent = [
            p for p in self.model_requests("subagent") if "agent_id" in p
        ]
        self.assertTrue(subagent)

    def test_entry_declares_responses_without_requests(self):
        self.assertEqual(self.entry["results_without_requests"], ["llm_response"])

    def test_failed_command_is_a_tool_result_not_an_error(self):
        store, _ = self.replay("tool_failure")
        meta = self.only_session(store)
        kinds = [e.event_type for e in store.load_events(meta.session_id)]
        self.assertNotIn(EventType.ERROR, kinds)
        self.assertEqual(kinds.count(EventType.TOOL_RESULT), 1)
        self.assertEqual(meta.errors, 0)

    def replay_ended(self, scenario, status, error=None, subagent=False):
        """Replay *scenario* with one PostModelRequest ended by *status*.

        Codex reports ``token_usage`` null for a request that did not
        complete. *subagent* picks a request the subagent made.
        """
        fixture = copy.deepcopy(self.fixture)
        payload = next(
            h["payload"] for h in fixture["scenarios"][scenario]["hooks"]
            if h["event"] == "PostModelRequest" and ("agent_id" in h["payload"]) == subagent
        )
        payload.update(status=status, error=error, token_usage=None)
        self.fixture = fixture
        try:
            return self.replay(scenario)
        finally:
            del self.fixture

    @staticmethod
    def root_span_status(meta, events):
        payload = session_to_otlp_genai(meta, events)
        return payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["status"]["code"]

    def model_responses(self, store, session_id):
        return [
            entry
            for phase in build_timeline(store, session_id).phases
            for entry in phase.entries
            if entry.label.startswith("LLM response")
        ]

    def test_successful_sessions_count_no_errors(self):
        for scenario in self.fixture["scenarios"]:
            store, _ = self.replay(scenario)
            meta = self.only_session(store)
            events = store.load_events(meta.session_id)
            with self.subTest(scenario=scenario):
                self.assertEqual(meta.errors, 0)
                self.assertEqual(count_session_errors(events), 0)
                self.assertEqual(
                    self.validate(store, meta.session_id).summary["state"], "consistent"
                )
                self.assertTrue(all(
                    entry.status == "ok"
                    for entry in self.model_responses(store, meta.session_id)
                ))

    def test_failed_model_request_is_a_session_error(self):
        for scenario in self.fixture["scenarios"]:
            with self.subTest(scenario=scenario):
                before, _ = self.replay(scenario)
                before_meta = self.only_session(before)
                store, skipped = self.replay_ended(scenario, "failed", "stream disconnected")
                self.assert_only_unregistered_skipped(skipped)
                meta = self.only_session(store)
                events = store.load_events(meta.session_id)
                self.assertEqual(meta.errors, before_meta.errors + 1)
                self.assertEqual(count_session_errors(events), meta.errors)
                self.assertNotIn(EventType.ERROR, {e.event_type for e in events})
                # A later request completed, so the session's root is not an
                # error; the failed request's own span is.
                self.assertEqual(self.root_span_status(meta, events), 0)

                validation = self.validate(store, meta.session_id)
                self.assertEqual(validation.summary["state"], "consistent")
                self.assertEqual(validation.status, "valid")
                self.assertEqual(
                    [(f.code, f.severity) for f in validation.findings],
                    [("declared_results_without_requests", "info")],
                )

                timeline = build_timeline(store, meta.session_id)
                self.assertEqual(
                    timeline.error_count,
                    build_timeline(before, before_meta.session_id).error_count + 1,
                )
                (failed,) = [
                    entry for entry in self.model_responses(store, meta.session_id)
                    if entry.status != "ok"
                ]
                self.assertEqual(
                    (failed.status, failed.label, failed.detail),
                    ("fail", "LLM response failed", "stream disconnected"),
                )

    def test_cancelled_model_request_is_not_a_session_error(self):
        for scenario in self.fixture["scenarios"]:
            with self.subTest(scenario=scenario):
                before, _ = self.replay(scenario)
                before_meta = self.only_session(before)
                store, _ = self.replay_ended(scenario, "cancelled")
                meta = self.only_session(store)
                events = store.load_events(meta.session_id)
                self.assertEqual(meta.errors, before_meta.errors)
                self.assertEqual(count_session_errors(events), meta.errors)
                self.assertEqual(self.root_span_status(meta, events), 0)
                validation = self.validate(store, meta.session_id)
                self.assertEqual(validation.summary["state"], "consistent")
                self.assertEqual(validation.status, "valid")

                timeline = build_timeline(store, meta.session_id)
                self.assertEqual(
                    timeline.error_count,
                    build_timeline(before, before_meta.session_id).error_count,
                )
                (cancelled,) = [
                    entry for entry in self.model_responses(store, meta.session_id)
                    if entry.status != "ok"
                ]
                self.assertEqual(
                    (cancelled.status, cancelled.label), ("cancelled", "LLM response cancelled")
                )

    def test_failed_subagent_model_request_counts_for_the_subagent(self):
        for scenario in self.subagent_scenarios:
            with self.subTest(scenario=scenario):
                store, _ = self.replay_ended(scenario, "failed", "stream disconnected", subagent=True)
                meta = self.only_session(store)
                (subagent,) = in_session_subagents(store.load_events(meta.session_id))
                self.assertEqual(subagent.errors, 1)
                self.assertEqual(meta.errors, 1)

    def test_subagent_events_are_recorded_in_the_parent_session(self):
        for scenario in self.subagent_scenarios:
            with self.subTest(scenario=scenario):
                store, skipped = self.replay(scenario)
                self.assert_only_unregistered_skipped(skipped)
                meta = self.only_session(store)
                hooks = self.fixture["scenarios"][scenario]["hooks"]
                (agent_id,) = {
                    h["payload"]["agent_id"] for h in hooks if "agent_id" in h["payload"]
                }
                self.assertTrue(
                    all(h["payload"]["session_id"].startswith(meta.session_id) for h in hooks)
                )
                events = store.load_events(meta.session_id)
                tools = [e.data["tool_name"] for e in events if e.event_type == EventType.TOOL_CALL]
                self.assertEqual(len(tools), 3)
                self.assertIn("Bash", tools)

                kinds = [e.event_type for e in events]
                start = kinds.index(EventType.SUBAGENT_START)
                stop = kinds.index(EventType.SUBAGENT_STOP)
                self.assertEqual(kinds.count(EventType.SUBAGENT_START), 1)
                self.assertEqual(kinds.count(EventType.SUBAGENT_STOP), 1)
                bash = next(
                    i for i, e in enumerate(events)
                    if e.event_type == EventType.TOOL_CALL and e.data["tool_name"] == "Bash"
                )
                self.assertLess(start, bash)
                self.assertLess(bash, stop)
                for event in (events[start], events[stop]):
                    self.assertEqual(event.data["agent_id"], agent_id)
                    self.assertEqual(event.data["agent_type"], "default")
                    self.assertEqual(event.data["provider"], "codex")
                    self.assertNotIn("child_session_id", event.data)
                    self.assertNotIn("child_link", event.data)
                    self.assertEqual(event.parent_id, "")
                self.assertNotIn("last_assistant_message", events[stop].data)
                self.assertEqual(events[stop].data["text"], "line-1")
                self.assertEqual(
                    events[stop].data["agent_transcript_path"],
                    f"/codex-home/sessions/rollout-{agent_id}.jsonl",
                )
                self.assertNotIn("text", events[start].data)
                self.assertEqual(meta.parent_session_id, "")

                (bash_result,) = [
                    e for e in events
                    if e.event_type == EventType.TOOL_RESULT and e.data["tool_name"] == "Bash"
                ]
                self.assertEqual(bash_result.parent_id, events[bash].event_id)
                for event in (events[bash], bash_result):
                    self.assertEqual(event.data["agent_id"], agent_id)
                    self.assertEqual(event.data["agent_type"], "default")
                for event in events:
                    if (
                        event.event_type in (EventType.TOOL_CALL, EventType.TOOL_RESULT)
                        and event.data["tool_name"] != "Bash"
                    ):
                        self.assertNotIn("agent_id", event.data)
                        self.assertNotIn("agent_type", event.data)

    def registered_order(self, scenario):
        """Registered tool and lifecycle hooks in order, without model requests."""
        skipped = UNREGISTERED_CODEX_HOOKS | MODEL_REQUEST_CODEX_HOOKS
        return [
            (h["event"], h["payload"].get("tool_name", ""))
            for h in self.fixture["scenarios"][scenario]["hooks"]
            if h["event"] not in skipped
        ]

    def test_subagent_start_precedes_wait_in_this_recording(self):
        order = self.registered_order(self.start_before_wait_scenario)
        spawn = ("PostToolUse", "collaborationspawn_agent")
        start = ("SubagentStart", "")
        wait = ("PreToolUse", "collaborationwait_agent")
        self.assertEqual(order.index(spawn) + 1, order.index(start))
        self.assertEqual(order.index(start) + 1, order.index(wait))

    def test_spawn_agent_does_not_name_the_child(self):
        for scenario in self.subagent_scenarios:
            hooks = self.fixture["scenarios"][scenario]["hooks"]
            (spawn,) = [
                h["payload"] for h in hooks
                if h["event"] == "PostToolUse"
                and h["payload"]["tool_name"] == "collaborationspawn_agent"
            ]
            with self.subTest(scenario=scenario):
                self.assertNotIn("agent_id", spawn)
                self.assertEqual(set(json.loads(spawn["tool_response"])), {"task_name"})

class TestCodexFixture(_CodexChecks, unittest.TestCase):
    def test_recorded_pre_and_post_model_hooks_share_the_request_identity(self):
        for scenario, recording in self.fixture["scenarios"].items():
            with self.subTest(scenario=scenario):
                pending = {}
                for hook in recording["hooks"]:
                    payload = hook["payload"]
                    if hook["event"] == "PreModelRequest":
                        self.assertNotIn(payload["request_id"], pending)
                        pending[payload["request_id"]] = payload
                    elif hook["event"] == "PostModelRequest":
                        request = pending.pop(payload["request_id"])
                        for field in ("thread_id", "turn_id", "kind", "attempt_number"):
                            self.assertEqual(request[field], payload[field])
                        self.assertEqual(payload["thread_id"], payload.get("agent_id", payload["session_id"]))
                        self.assertTrue(payload["response_id"])
                self.assertFalse(pending)

    def test_failed_shell_command_can_finish_before_the_first_model_hook_result(self):
        hooks = self.fixture["scenarios"]["tool_failure"]["hooks"]
        order = [hook["event"] for hook in hooks]
        self.assertLess(order.index("PostToolUse"), order.index("PostModelRequest"))
        result = hooks[order.index("PostToolUse")]["payload"]
        self.assertEqual(result["tool_response"], "")
        self.assertNotIn("exit_code", result)


class TestCodex167Fixture(_CodexChecks, unittest.TestCase):
    fixture_name = CODEX_0_167_FIXTURE

    def test_entry_is_verified_by_this_fixture(self):
        self.assertEqual(self.fixture["provider"], self.provider)
        self.assertEqual(self.fixture["tested_version"], "0.167.0-alpha.3.2")
        self.assertNotEqual(self.entry["tested_version"], self.fixture["tested_version"])


class TestCodexLegacyFixture(_CodexChecks, unittest.TestCase):
    """codex-cli 0.163.0-alpha.11: two subagent runs whose SubagentStart and
    wait_agent PreToolUse arrived in different orders, and no recording of the
    model-request hooks. The hooks must keep handling these payloads."""

    fixture_name = LEGACY_CODEX_FIXTURE
    subagent_scenarios = ("subagent", "subagent_start_before_wait")
    start_before_wait_scenario = "subagent_start_before_wait"

    def test_entry_is_verified_by_this_fixture(self):
        self.assertEqual(self.fixture["provider"], self.provider)
        self.assertEqual(self.fixture["tested_version"], "0.163.0-alpha.11")
        self.assertNotEqual(self.entry["tested_version"], self.fixture["tested_version"])

    def test_every_registered_hook_fired_in_the_recording(self):
        fired = {
            hook["event"]
            for scenario in self.fixture["scenarios"].values()
            for hook in scenario["hooks"]
        }
        registered = set(registered_hooks(self.provider))
        self.assertLessEqual(registered - MODEL_REQUEST_CODEX_HOOKS, fired)
        self.assertFalse(MODEL_REQUEST_CODEX_HOOKS & fired)

    def test_tool_session_records_each_model_request(self):
        self.skipTest("0.163.0-alpha.11 has no model-request hooks")

    def test_post_model_request_records_token_usage(self):
        self.skipTest("0.163.0-alpha.11 has no model-request hooks")

    def test_failed_model_request_is_a_session_error(self):
        self.skipTest("0.163.0-alpha.11 has no model-request hooks")

    def test_cancelled_model_request_is_not_a_session_error(self):
        self.skipTest("0.163.0-alpha.11 has no model-request hooks")

    def test_failed_subagent_model_request_counts_for_the_subagent(self):
        self.skipTest("0.163.0-alpha.11 has no model-request hooks")

    def test_sessions_without_model_requests_record_no_tokens(self):
        for scenario in self.fixture["scenarios"]:
            store, _ = self.replay(scenario)
            meta = self.only_session(store)
            kinds = {e.event_type for e in store.load_events(meta.session_id)}
            with self.subTest(scenario=scenario):
                self.assertNotIn(EventType.LLM_RESPONSE, kinds)
                self.assertEqual(meta.total_tokens, 0)
                self.assertEqual(meta.llm_requests, 0)

    def test_subagent_start_order_differs_between_recordings(self):
        spawn = ("PostToolUse", "collaborationspawn_agent")
        wait = ("PreToolUse", "collaborationwait_agent")
        start = ("SubagentStart", "")
        first = self.registered_order("subagent")
        second = self.registered_order("subagent_start_before_wait")
        self.assertEqual(first.index(spawn) + 1, first.index(wait))
        self.assertEqual(first.index(wait) + 1, first.index(start))
        self.assertEqual(second.index(spawn) + 1, second.index(start))
        self.assertEqual(second.index(start) + 1, second.index(wait))
        self.assertEqual(sorted(first), sorted(second))


class TestClaudeFixture(_ReplayChecks, unittest.TestCase):
    """Claude Code 2.1.353: every claude -p run is one session, a subagent's
    hooks arrive under the parent session_id, and PostToolUseFailure carries
    its text in a top-level error field."""

    provider = "claude"
    agent_id_pattern = SYNTHETIC_CLAUDE_AGENT_ID
    stop_has_model = True

    def test_cognitive_debt_counts_the_edit_tool_line(self):
        self.assertEqual(self.written_lines("tool"), {"/workspace/project/notes.txt": 1})

    def only_session(self, store):
        (meta,) = self.sessions(store).values()
        return meta

    def hook_payloads(self, scenario, event):
        return [
            h["payload"] for h in self.fixture["scenarios"][scenario]["hooks"]
            if h["event"] == event
        ]

    def tool_events(self, events, kind):
        return [e for e in events if e.event_type == kind]

    def test_unregistered_hooks(self):
        registered = set(registered_hooks(self.provider))
        fired = {
            hook["event"]
            for scenario in self.fixture["scenarios"].values()
            for hook in scenario["hooks"]
        }
        self.assertEqual(fired - registered, UNREGISTERED_CLAUDE_HOOKS)

    def test_entry_declares_the_gaps_this_replay_shows(self):
        # Each gap below is demonstrated by a replay test in this class;
        # health reports the entry's known_gaps verbatim.
        gaps = " ".join(self.entry["known_gaps"])
        for name in (
            "PostToolUseFailure",
            "is_interrupt",
            "SessionStart",
            "SubagentStart",
            "SubagentStop",
            "PermissionRequest",
            "file_write",
        ):
            with self.subTest(gap=name):
                self.assertIn(name, gaps)

    def test_session_end_finishes_every_session(self):
        for scenario in self.fixture["scenarios"]:
            store, skipped = self.replay(scenario)
            meta = self.only_session(store)
            events = store.load_events(meta.session_id)
            with self.subTest(scenario=scenario):
                self.assertLessEqual(set(skipped), UNREGISTERED_CLAUDE_HOOKS)
                self.assertEqual(events[0].event_type, EventType.SESSION_START)
                self.assertEqual(events[-1].event_type, EventType.SESSION_END)
                self.assertEqual(events[-1].data["reason"], "other")
                self.assertEqual(meta.agent_name, "claude-code")
                self.assertIsNotNone(meta.ended_at)
                report = self.health(store, meta.session_id)
                self.assertIs(report.session_finalized, True)
                expected = ["unpaired_tool_call"] if scenario == "permission_denied" else []
                self.assertEqual(self.codes(report, "observed"), expected)
                self.assertNotEqual(self.validate(store, meta.session_id).status, "invalid")

    def test_plain_prompt_records_no_tool_events(self):
        store, skipped = self.replay("plain")
        self.assertEqual(skipped, ["MessageDisplay"])
        meta = self.only_session(store)
        self.assertEqual(
            [e.event_type for e in store.load_events(meta.session_id)],
            [
                EventType.SESSION_START,
                EventType.USER_PROMPT,
                EventType.ASSISTANT_RESPONSE,
                EventType.SESSION_END,
            ],
        )

    def test_stop_preserves_response_model_when_present_without_inventing_usage(self):
        for scenario in self.fixture["scenarios"]:
            (stop,) = self.hook_payloads(scenario, "Stop")
            store, _ = self.replay(scenario)
            meta = self.only_session(store)
            events = store.load_events(meta.session_id)
            (response,) = self.tool_events(events, EventType.ASSISTANT_RESPONSE)
            with self.subTest(scenario=scenario):
                self.assertEqual(response.data["hook_event"], "stop")
                self.assertEqual(response.data["text"], stop["last_assistant_message"])
                self.assertEqual(events[0].data["model"], "")
                if self.stop_has_model:
                    self.assertTrue(stop["model"])
                    self.assertGreater(stop["context_window"]["context_window_size"], 0)
                    self.assertEqual(response.data["model"], stop["model"])
                else:
                    self.assertNotIn("model", stop)
                    self.assertNotIn("model", response.data)
                self.assertNotIn("token_usage", response.data)
                self.assertNotIn("total_tokens", response.data)
                self.assertEqual(meta.total_tokens, 0)

    def test_tool_results_pair_by_tool_use_id(self):
        store, skipped = self.replay("tool")
        self.assertEqual(skipped, ["PostToolBatch"] * 3 + ["MessageDisplay"])
        meta = self.only_session(store)
        events = store.load_events(meta.session_id)
        calls = self.tool_events(events, EventType.TOOL_CALL)
        results = self.tool_events(events, EventType.TOOL_RESULT)
        self.assertEqual([c.data["tool_name"] for c in calls], ["Read", "Bash", "Edit"])
        self.assertEqual(len(results), 3)
        by_id = {c.data["tool_use_id"]: c for c in calls}
        self.assertEqual(len(by_id), 3)
        for result in results:
            with self.subTest(tool=result.data["tool_name"]):
                call = by_id[result.data["tool_use_id"]]
                self.assertEqual(result.parent_id, call.event_id)
                self.assertEqual(result.data["tool_name"], call.data["tool_name"])
        # File and command detail is only in the tool arguments.
        self.assertIn("command", calls[1].data["arguments"])
        self.assertIn("file_path", calls[2].data["arguments"])
        self.assertNotIn(EventType.FILE_WRITE, {e.event_type for e in events})
        self.assertEqual(meta.errors, 0)
        self.assertEqual(self.codes(self.health(store, meta.session_id), "observed"), [])

    def test_failed_tool_is_an_error_with_its_text(self):
        payloads = self.hook_payloads("tool_failure", "PostToolUseFailure")
        self.assertEqual([p["tool_name"] for p in payloads], ["Read", "Bash"])
        for payload in payloads:
            self.assertNotIn("tool_response", payload)
            self.assertTrue(payload["error"])
            self.assertIs(payload["is_interrupt"], False)
        self.assertTrue(payloads[1]["error"].startswith("Exit code 1"))

        store, skipped = self.replay("tool_failure")
        self.assertEqual(skipped, ["PostToolBatch"] * 2 + ["MessageDisplay"])
        meta = self.only_session(store)
        events = store.load_events(meta.session_id)
        calls = {c.data["tool_use_id"]: c for c in self.tool_events(events, EventType.TOOL_CALL)}
        errors = self.tool_events(events, EventType.ERROR)
        self.assertEqual(self.tool_events(events, EventType.TOOL_RESULT), [])
        self.assertEqual([e.data["tool_name"] for e in errors], ["Read", "Bash"])
        self.assertEqual(
            [e.data["error"] for e in errors],
            [
                "File does not exist. Note: your current working directory is /workspace/project.",
                "Exit code 1\nls: missing.txt: No such file or directory",
            ],
        )
        for error, payload in zip(errors, payloads):
            with self.subTest(tool=error.data["tool_name"]):
                self.assertEqual(error.data["tool_use_id"], payload["tool_use_id"])
                self.assertEqual(error.parent_id, calls[payload["tool_use_id"]].event_id)
                # The known gap: is_interrupt is not recorded.
                self.assertNotIn("is_interrupt", error.data)
        self.assertEqual(meta.errors, 2)
        self.assertEqual(count_session_errors(events), 2)

    def test_denied_tool_leaves_an_unpaired_call(self):
        store, skipped = self.replay("permission_denied")
        self.assertEqual(skipped, ["PermissionRequest", "PostToolBatch", "MessageDisplay"])
        meta = self.only_session(store)
        events = store.load_events(meta.session_id)
        kinds = [e.event_type for e in events]
        (call,) = self.tool_events(events, EventType.TOOL_CALL)
        self.assertEqual(call.data["tool_name"], "Write")
        self.assertTrue(call.data["tool_use_id"])
        self.assertNotIn(EventType.TOOL_RESULT, kinds)
        self.assertNotIn(EventType.ERROR, kinds)
        self.assertEqual(meta.errors, 0)

    def test_subagent_tool_events_are_recorded_in_the_parent_session(self):
        hooks = self.fixture["scenarios"]["subagent"]["hooks"]
        (agent_id,) = {h["payload"]["agent_id"] for h in hooks if "agent_id" in h["payload"]}
        (session_id,) = {h["payload"]["session_id"] for h in hooks}
        (stop,) = self.hook_payloads("subagent", "SubagentStop")
        self.assertEqual(stop["agent_type"], "general-purpose")
        self.assertTrue(stop["agent_transcript_path"].endswith(f"/agent-{agent_id}.jsonl"))

        store, skipped = self.replay("subagent")
        self.assertEqual(
            skipped,
            ["SubagentStart", "PostToolBatch", "SubagentStop", "PostToolBatch", "MessageDisplay"],
        )
        meta = self.only_session(store)
        self.assertTrue(session_id.startswith(meta.session_id))
        self.assertEqual(meta.parent_session_id, "")
        events = store.load_events(meta.session_id)
        kinds = {e.event_type for e in events}
        self.assertNotIn(EventType.SUBAGENT_START, kinds)
        self.assertNotIn(EventType.SUBAGENT_STOP, kinds)

        tools = [
            (e.event_type, e.data["tool_name"])
            for e in events
            if e.event_type in (EventType.TOOL_CALL, EventType.TOOL_RESULT)
        ]
        self.assertEqual(
            tools,
            [
                (EventType.TOOL_CALL, "Agent"),
                (EventType.TOOL_CALL, "Bash"),
                (EventType.TOOL_RESULT, "Bash"),
                (EventType.TOOL_RESULT, "Agent"),
            ],
        )
        for event in events:
            if event.event_type not in (EventType.TOOL_CALL, EventType.TOOL_RESULT):
                continue
            with self.subTest(event=event.event_type, tool=event.data["tool_name"]):
                if event.data["tool_name"] == "Bash":
                    self.assertEqual(event.data["agent_id"], agent_id)
                    self.assertEqual(event.data["agent_type"], "general-purpose")
                else:
                    self.assertNotIn("agent_id", event.data)
                    self.assertNotIn("agent_type", event.data)
        (subagent,) = in_session_subagents(events)
        self.assertEqual(subagent.agent_id, agent_id)
        self.assertEqual(self.codes(self.health(store, meta.session_id), "observed"), [])


class TestClaude325Fixture(TestClaudeFixture):
    """Earlier Stop payloads did not report a response model."""

    fixture_name = "claude-2.1.325.json"
    stop_has_model = False

    def test_entry_is_verified_by_this_fixture(self):
        self.assertEqual(self.fixture["provider"], self.provider)
        self.assertEqual(self.fixture["tested_version"], "2.1.325")
        self.assertNotEqual(self.entry["tested_version"], self.fixture["tested_version"])


if __name__ == "__main__":
    unittest.main()
