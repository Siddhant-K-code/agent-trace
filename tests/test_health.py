"""Tests for agent-strace health."""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
    from test_store import NOT_UTF8_LINE, OTHER_SESSION, event_line, write_session_lines
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401
    from tests.test_store import NOT_UTF8_LINE, OTHER_SESSION, event_line, write_session_lines

from agent_trace import health
from agent_trace.cli import _run_handler, _telemetry_command_properties, build_parser, main
from agent_trace.disclosure import build_disclosure_preview
from agent_trace.evidence_health import EvidenceHealthStatus
from agent_trace.health import (
    CaptureMatrix,
    assess_session,
    blind_spots_for,
    cmd_health,
    DeclaredCapture,
    declared_capture,
    detect_provider,
    format_health_text,
    load_capture_matrix,
    redaction_state_for,
    session_finalized_for,
)
from agent_trace.hooks import (
    _PROVIDER_ENV,
    handle_post_tool,
    handle_pre_tool,
    handle_session_end,
    handle_session_start,
    handle_stop,
    handle_user_prompt,
    hook_main,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore
from agent_trace.telemetry import CLI_COMMAND_COMPLETED, _sanitise_properties

T0 = 1_700_000_000.0
MATRIX_FILE = Path(health.__file__).with_name("capture_matrix.json")
RAW_MATRIX = json.loads(MATRIX_FILE.read_text(encoding="utf-8"))
TOP_LEVEL_KEYS = {
    "session_id",
    "status",
    "reasons",
    "schema_version",
    "provider",
    "capture_method",
    "capture_matrix_version",
    "observed_start",
    "observed_end",
    "event_count",
    "session_finalized",
    "provider_source",
    "event_types",
    "redaction",
    "capture_matrix",
}
REDACTION_KEYS = {"mode", "session_start_modes", "redacted_event_count", "metadata_redacted"}
SECRET = "sk-abc123def456ghi789jkl012mno345pqr678"
HOOK_START = {"mode": "claude-code-hooks", "provider": "claude", "source": "startup"}
NOT_RECORDED_TEXT = "Redaction: not recorded (this trace does not show whether redaction was on)\n"
ENTRY_KEYS = {
    "id",
    "name",
    "capture_method",
    "verification_status",
    "tested_version",
    "last_verified",
    "coverage",
}


def raw_entry(provider):
    return next(entry for entry in RAW_MATRIX["providers"] if entry["id"] == provider)


def unavailable(provider):
    return [cap for cap, value in raw_entry(provider)["coverage"].items() if value == "unavailable"]


def event(event_type, offset, data=None):
    return TraceEvent(event_type, timestamp=T0 + offset, data=data or {}, tenant_id="")


def write_session(trace_dir, session_id, events, *, agent_name="", command="",
                  ended=True, started_at=T0):
    store = TraceStore(trace_dir)
    store.create_session(SessionMeta(
        session_id=session_id,
        started_at=started_at,
        agent_name=agent_name,
        command=command,
    ))
    for item in events:
        item.session_id = session_id
        store.append_event(session_id, item)
    if ended:
        meta = store.load_meta(session_id)
        meta.ended_at = started_at + 60
        store.update_meta(meta)
    return store


def hook_session(session_id, provider, *, end=True, source="startup", tool_use_id="tool-1",
                 prompt="list files"):
    """Drive the real hook handlers through one tool call."""
    handle_session_start({"session_id": session_id, "source": source}, provider=provider)
    handle_user_prompt({"session_id": session_id, "prompt": prompt}, provider=provider)
    handle_pre_tool({
        "session_id": session_id,
        "tool_name": "Bash",
        "tool_use_id": tool_use_id,
        "tool_input": {"command": "ls"},
    }, provider=provider)
    handle_post_tool({
        "session_id": session_id,
        "tool_name": "Bash",
        "tool_use_id": tool_use_id,
        "tool_response": {"output": "ok"},
    }, provider=provider)
    handle_stop({"session_id": session_id, "last_assistant_message": "done"}, provider=provider)
    if end:
        handle_session_end({"session_id": session_id}, provider=provider)


class _HealthBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.trace_dir = str(Path(tmp.name) / ".agent-traces")
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (
            *_PROVIDER_ENV.values(),
            "AGENT_TRACE_REDACT",
            "AGENT_TRACE_NO_REDACT",
            "AGENT_STRACE_NO_REDACT",
            "AGENT_STRACE_TENANT_ID",
            "AGENT_STRACE_WORKSPACE",
            "AGENT_STRACE_ENDPOINT",
        ):
            os.environ.pop(name, None)
        os.environ["AGENT_TRACE_DIR"] = self.trace_dir

    def run_health(self, *argv):
        args = build_parser().parse_args(["--trace-dir", self.trace_dir, "health", *argv])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cmd_health(args)
        return code, out.getvalue(), err.getvalue()

    def health_json(self, *argv):
        code, out, err = self.run_health(*argv, "--format", "json")
        self.assertEqual(err, "")
        return code, json.loads(out)

    def markers_naming(self, session_id):
        base = TraceStore(self.trace_dir).base_dir
        return [
            path for path in base.glob(".active-session*")
            if path.read_text(encoding="utf-8").strip() == session_id
        ]

    @staticmethod
    def messages(payload, kind):
        return [r["message"] for r in payload["reasons"] if r["kind"] == kind]

    @staticmethod
    def codes(payload, kind):
        return [r["code"] for r in payload["reasons"] if r["kind"] == kind]


class TestHookSessions(_HealthBase):
    def test_short_claude_transcript_lifetime_warns_without_changing_health(self):
        hook_session("claudeend0000001", "claude")
        settings_dir = Path(self.trace_dir).parent
        env = patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(settings_dir))
        env.start()
        self.addCleanup(env.stop)
        managed = patch("agent_trace.hook_config.claude_managed_settings_dir", return_value=settings_dir / "managed")
        managed.start()
        self.addCleanup(managed.stop)
        settings = settings_dir / "settings.json"
        settings.write_text('{"cleanupPeriodDays": 7, "unrelated": "private value"}')
        from agent_trace.retention import RetentionConfig
        policy = RetentionConfig(min_age_days=14)
        with patch.object(RetentionConfig, "load", return_value=policy):
            code, payload = self.health_json("claudeend0000001")
            self.assertEqual(code, 0)
            self.assertIn("7 days", payload["retention_warning"])
            self.assertNotIn("private value", json.dumps(payload))
            self.assertIn("cleanupPeriodDays", self.run_health("claudeend0000001")[1])
            settings.write_text('{"cleanupPeriodDays": 14}')
            self.assertNotIn("retention_warning", self.health_json("claudeend0000001")[1])

    def test_ended_claude_session_reports_only_declared_limitations(self):
        hook_session("claudeend0000001", "claude")

        code, payload = self.health_json("claudeend0000001")

        gaps = raw_entry("claude")["known_gaps"]
        self.assertEqual(unavailable("claude"), [])
        self.assertEqual(payload["status"], "partial" if gaps else "healthy")
        self.assertEqual(code, 0)
        self.assertEqual(self.codes(payload, "observed"), [])
        self.assertEqual(self.messages(payload, "provider_limitation"), [g.strip() for g in gaps])
        self.assertEqual(payload["provider"], "claude")
        self.assertEqual(payload["provider_source"], "hook_events")
        self.assertEqual(payload["capture_method"], raw_entry("claude")["capture_method"])
        self.assertEqual(payload["capture_matrix_version"], load_capture_matrix().version)
        self.assertIs(payload["session_finalized"], True)
        self.assertEqual(payload["capture_matrix"]["entry"]["id"], "claude")
        self.assertIsNone(payload["capture_matrix"]["note"])

    def test_ended_codex_session_is_partial_with_known_gaps(self):
        hook_session("codexsession0001", "codex")

        code, payload = self.health_json("codexsession0001")

        gaps = [g.strip() for g in raw_entry("codex")["known_gaps"]]
        self.assertTrue(gaps)
        self.assertEqual(unavailable("codex"), [])
        self.assertEqual(self.messages(payload, "provider_limitation"), gaps)
        self.assertIs(payload["session_finalized"], True)
        self.assertEqual(self.codes(payload, "observed"), [])
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, 0)

    def test_active_codex_session_is_reported_active(self):
        hook_session("codexlive0000001", "codex", end=False)
        self.assertTrue(self.markers_naming("codexlive0000001"))

        code, payload = self.health_json("codexlive0000001")

        self.assertIs(payload["session_finalized"], False)
        self.assertEqual(self.codes(payload, "observed"), ["session_active"])
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, 0)

    def test_provider_without_session_end_coverage_lists_it_and_ignores_markers(self):
        matrix = load_capture_matrix()
        entry = json.loads(json.dumps(matrix.entry("codex")))
        entry["coverage"]["session_end"] = "unavailable"
        patched = replace(matrix, providers=tuple(
            entry if item["id"] == "codex" else item for item in matrix.providers
        ))
        hook_session("codexnoend000001", "codex", end=False)
        self.assertTrue(self.markers_naming("codexnoend000001"))

        with patch.object(health, "load_capture_matrix", return_value=patched):
            code, payload = self.health_json("codexnoend000001")

        gaps = [g.strip() for g in entry["known_gaps"]]
        limitations = self.messages(payload, "provider_limitation")
        self.assertEqual(limitations[: len(gaps)], gaps)
        self.assertEqual(len(limitations), len(gaps) + 1)
        self.assertIn("session_end", limitations[-1])
        spots = payload["capture_matrix"]["blind_spots"]
        self.assertEqual([s["text"] for s in spots], limitations)
        self.assertEqual([s.get("capability") for s in spots if s["source"] == "coverage"], ["session_end"])

        # Without a declared session-end hook, a marker never proves activity.
        self.assertIsNone(payload["session_finalized"])
        self.assertEqual(self.codes(payload, "observed"), ["missing_session_end"])
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, 0)

    def test_active_claude_session_is_reported_active_not_unfinished(self):
        hook_session("claudelive000001", "claude", end=False)
        self.assertTrue(self.markers_naming("claudelive000001"))

        code, payload = self.health_json("claudelive000001")

        self.assertIs(payload["session_finalized"], False)
        self.assertEqual(self.codes(payload, "observed"), ["session_active"])
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, 0)

    def test_claude_session_without_end_or_marker_is_not_assumed_active(self):
        hook_session("claudegone000001", "claude", end=False)
        for marker in self.markers_naming("claudegone000001"):
            marker.unlink()

        _, payload = self.health_json("claudegone000001")

        self.assertIsNone(payload["session_finalized"])
        self.assertIn("missing_session_end", self.codes(payload, "observed"))
        self.assertNotIn("session_active", self.codes(payload, "observed"))

    def test_provider_without_matrix_entry_says_so(self):
        hook_session("geminisession001", "gemini")

        code, payload = self.health_json("geminisession001")

        self.assertEqual(payload["provider"], "gemini")
        self.assertEqual(payload["provider_source"], "hook_events")
        self.assertEqual(payload["capture_method"], "")
        self.assertEqual(payload["capture_matrix_version"], "")
        self.assertEqual(self.messages(payload, "provider_limitation"), [])
        self.assertIsNone(payload["capture_matrix"]["entry"])
        self.assertEqual(payload["capture_matrix"]["blind_spots"], [])
        self.assertIn("no entry for provider 'gemini'", payload["capture_matrix"]["note"])
        self.assertEqual(payload["capture_matrix"]["version"], load_capture_matrix().version)
        self.assertEqual(payload["status"], "healthy")
        self.assertEqual(code, 0)

    def test_hook_metadata_identifies_a_session_without_session_start(self):
        handle_pre_tool({
            "session_id": "codeximplicit001",
            "tool_name": "Bash",
            "tool_use_id": "tool-1",
            "tool_input": {"command": "ls"},
        }, provider="codex")

        _, payload = self.health_json("codeximplicit001")

        self.assertEqual(payload["provider"], "codex")
        self.assertEqual(payload["provider_source"], "hook_metadata")
        self.assertEqual(payload["capture_matrix"]["entry"]["id"], "codex")
        self.assertFalse(payload["observed_start"])


class TestCopilotSessions(_HealthBase):
    """GitHub Copilot CLI hook payloads, in the order Copilot sends them."""

    SID = "c0ffee00-0000-4000-8000-000000000001"
    CHILD = "c0ffee01-0000-4000-8000-000000000002"

    def setUp(self):
        super().setUp()
        os.environ["DO_NOT_TRACK"] = "1"

    def hook(self, subcommand, payload):
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), redirect_stderr(err):
            hook_main(["--provider", "copilot", subcommand])
        self.assertEqual(err.getvalue(), "")

    def main_session(self):
        self.hook("user-prompt", {"sessionId": self.SID, "prompt": "list files"})
        self.hook("session-start", {"sessionId": self.SID, "source": "new", "initialPrompt": "list files"})
        self.hook("pre-tool", {"sessionId": self.SID, "toolName": "view", "toolArgs": {"path": "a"}})
        self.hook("post-tool", {
            "sessionId": self.SID,
            "toolName": "view",
            "toolArgs": {"path": "a"},
            "toolResult": {"resultType": "success", "textResultForLlm": "ok"},
        })
        self.hook("stop", {"sessionId": self.SID, "stopReason": "end_turn", "stop_hook_active": False})
        self.hook("session-end", {"sessionId": self.SID, "reason": "complete"})
        return self.SID[:16]

    def test_main_session_maps_to_the_copilot_entry(self):
        session_id = self.main_session()

        code, payload = self.health_json(session_id)

        gaps = [g.strip() for g in raw_entry("copilot")["known_gaps"]]
        missing = unavailable("copilot")
        self.assertEqual(missing, ["response"])
        self.assertEqual(payload["provider"], "copilot")
        self.assertEqual(payload["provider_source"], "hook_events")
        self.assertEqual(payload["capture_method"], "cli_hooks")
        self.assertEqual(payload["capture_matrix"]["entry"]["id"], "copilot")
        self.assertEqual(payload["capture_matrix"]["entry"]["verification_status"], "verified")
        self.assertIsNone(payload["capture_matrix"]["note"])
        self.assertIs(payload["session_finalized"], True)
        self.assertEqual(self.codes(payload, "observed"), [])
        self.assertEqual(
            self.codes(payload, "provider_limitation"),
            ["declared_events_before_session_start"]
            + ["provider_blind_spot"] * (len(gaps) + len(missing)),
        )
        self.assertEqual(self.messages(payload, "provider_limitation")[1:len(gaps) + 1], gaps)
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, 0)

    def test_subagent_session_without_session_start_maps_from_hook_metadata(self):
        self.hook("user-prompt", {"sessionId": self.CHILD, "prompt": "report a line"})
        self.hook("pre-tool", {"sessionId": self.CHILD, "toolName": "view", "toolArgs": {"path": "a"}})
        self.hook("post-tool", {
            "sessionId": self.CHILD,
            "toolName": "view",
            "toolArgs": {"path": "a"},
            "toolResult": {"resultType": "success", "textResultForLlm": "ok"},
        })
        session_id = self.CHILD[:16]
        meta = TraceStore(self.trace_dir).load_meta(session_id)
        self.assertEqual(meta.command, "github-copilot (no session-start)")

        code, payload = self.health_json(session_id)

        self.assertEqual(payload["provider"], "copilot")
        self.assertEqual(payload["provider_source"], "hook_metadata")
        self.assertEqual(payload["capture_matrix"]["entry"]["id"], "copilot")
        self.assertFalse(payload["observed_start"])
        self.assertIsNone(payload["session_finalized"])
        self.assertEqual(
            self.codes(payload, "observed"),
            ["missing_session_start", "missing_session_end"],
        )
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, 0)

    def test_subagent_session_with_a_stop_maps_from_hook_events(self):
        self.hook("user-prompt", {"sessionId": self.CHILD, "prompt": "report a line"})
        self.hook("stop", {"sessionId": self.CHILD, "stopReason": "end_turn", "stop_hook_active": False})

        code, payload = self.health_json(self.CHILD[:16])

        self.assertEqual(payload["provider"], "copilot")
        self.assertEqual(payload["provider_source"], "hook_events")
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, 0)

    def test_redaction_mode_comes_from_the_start_after_the_first_prompt(self):
        main = self.main_session()
        self.hook("user-prompt", {"sessionId": self.CHILD, "prompt": "report a line"})

        _, payload = self.health_json(main)
        self.assertEqual(payload["redaction"]["mode"], "on")
        self.assertEqual(payload["redaction"]["session_start_modes"], ["on"])
        _, payload = self.health_json(self.CHILD[:16])
        self.assertEqual(payload["redaction"]["mode"], "not_recorded")
        self.assertEqual(payload["redaction"]["session_start_modes"], ["not_recorded"])

    def test_backfilled_subagent_session_maps_from_its_stop_event(self):
        write_session(self.trace_dir, "backfilledchild1", [
            event(EventType.USER_PROMPT, 1, {"prompt": "report a line"}),
            event(EventType.ASSISTANT_RESPONSE, 2,
                  {"text": "", "hook_event": "stop", "provider": "copilot"}),
        ], agent_name="github-copilot", command="github-copilot (backfilled)", ended=False)

        code, payload = self.health_json("backfilledchild1")

        self.assertEqual(payload["provider"], "copilot")
        self.assertEqual(payload["provider_source"], "hook_events")
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, 0)

    def test_prompt_before_start_stays_invalid_for_providers_that_do_not_declare_it(self):
        handle_user_prompt({"session_id": "claudeearly00001", "prompt": "hi"}, provider="claude")
        handle_session_start({"session_id": "claudeearly00001", "source": "startup"}, provider="claude")
        handle_session_end({"session_id": "claudeearly00001"}, provider="claude")
        self.assertNotIn("events_before_start", raw_entry("claude"))

        code, payload = self.health_json("claudeearly00001")

        self.assertEqual(payload["provider"], "claude")
        self.assertIn("events_before_session_start", self.codes(payload, "observed"))
        self.assertEqual(payload["status"], "invalid")
        self.assertEqual(code, 1)


class TestResumedAndCompactedSessions(_HealthBase):
    """Real hook handlers: resume and compact continue one recorded session."""

    def assert_one_session(self, session_id):
        code, payload = self.health_json(session_id)
        gaps = raw_entry("claude")["known_gaps"]
        self.assertEqual(self.codes(payload, "observed"), [])
        self.assertEqual(payload["status"], "partial" if gaps else "healthy")
        self.assertEqual(code, 0)
        return payload

    def start_sources(self, session_id):
        return [
            item.data.get("source")
            for item in TraceStore(self.trace_dir).load_events(session_id)
            if item.event_type == EventType.SESSION_START
        ]

    def test_plain_session(self):
        hook_session("claudeplain00001", "claude")

        payload = self.assert_one_session("claudeplain00001")
        self.assertIs(payload["session_finalized"], True)

    def test_compacted_session(self):
        hook_session("claudecompact001", "claude", end=False)
        started = TraceStore(self.trace_dir).load_meta("claudecompact001")
        hook_session("claudecompact001", "claude", source="compact", tool_use_id="tool-2")

        self.assert_one_session("claudecompact001")
        meta = TraceStore(self.trace_dir).load_meta("claudecompact001")
        self.assertEqual(meta.started_at, started.started_at)
        self.assertEqual(meta.command, "claude-code (startup)")
        self.assertEqual(self.start_sources("claudecompact001"), ["startup", "compact"])

    def test_resumed_session(self):
        hook_session("clauderesume0001", "claude")
        hook_session("clauderesume0001", "claude", source="resume", tool_use_id="tool-2")

        payload = self.assert_one_session("clauderesume0001")
        self.assertIs(payload["session_finalized"], True)
        self.assertEqual(self.start_sources("clauderesume0001"), ["startup", "resume"])

    def test_resumed_then_compacted_session(self):
        hook_session("clauderescomp001", "claude")
        hook_session("clauderescomp001", "claude", source="resume", end=False, tool_use_id="tool-2")
        hook_session("clauderescomp001", "claude", source="compact", tool_use_id="tool-3")

        self.assert_one_session("clauderescomp001")
        self.assertEqual(
            self.start_sources("clauderescomp001"),
            ["startup", "resume", "compact"],
        )

    def test_active_resumed_session_is_reported_active(self):
        hook_session("claudereslive001", "claude")
        hook_session("claudereslive001", "claude", source="resume", end=False, tool_use_id="tool-2")

        code, payload = self.health_json("claudereslive001")

        self.assertIs(payload["session_finalized"], False)
        self.assertEqual(self.codes(payload, "observed"), ["session_active"])
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, 0)

    def test_codex_resume_then_compact_session(self):
        # Codex ends every exec run with SessionEnd, including a resumed one.
        hook_session("codexrescomp0001", "codex")
        hook_session("codexrescomp0001", "codex", source="resume", end=False, tool_use_id="tool-2")
        hook_session("codexrescomp0001", "codex", source="compact", tool_use_id="tool-3")

        code, payload = self.health_json("codexrescomp0001")

        self.assertIs(payload["session_finalized"], True)
        self.assertEqual(
            self.start_sources("codexrescomp0001"),
            ["startup", "resume", "compact"],
        )
        self.assertEqual(self.codes(payload, "observed"), [])
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, 0)

    def test_repeated_startup_start_stays_invalid(self):
        hook_session("claudedupstart01", "claude")
        hook_session("claudedupstart01", "claude", tool_use_id="tool-2")

        code, payload = self.health_json("claudedupstart01")

        self.assertEqual(payload["status"], "invalid")
        self.assertIn("duplicate_session_start", self.codes(payload, "observed"))
        self.assertEqual(code, 1)

    def test_event_name_fallback_source_is_not_a_continuation(self):
        # Cursor sends no source, so the hooks record the hook event name.
        for provider, session_id, event_name in (
            ("cursor", "cursorfallback01", "sessionStart"),
            ("gemini", "geminifallback01", "SessionStart"),
        ):
            with self.subTest(provider=provider):
                payload = json.dumps({"session_id": session_id, "hook_event_name": event_name})
                for _ in range(2):
                    with patch.object(sys, "stdin", io.StringIO(payload)):
                        hook_main(["--provider", provider, "session-start"])

                self.assertEqual(self.start_sources(session_id), [event_name, event_name])
                code, result = self.health_json(session_id)
                self.assertEqual(result["status"], "invalid")
                self.assertIn("duplicate_session_start", self.codes(result, "observed"))
                self.assertEqual(code, 1)


class TestUnknownProvider(_HealthBase):
    def test_sdk_session_named_like_a_hook_agent_gets_no_limitations(self):
        write_session(
            self.trace_dir,
            "a1b2c3d4e5f60718",
            [
                event(EventType.SESSION_START, 0, {"agent_name": "claude-code"}),
                event(EventType.SESSION_END, 10),
            ],
            agent_name="claude-code",
            command="python agent.py",
        )

        code, payload = self.health_json("a1b2c3d4e5f60718")

        self.assertEqual(payload["provider"], "")
        self.assertIsNone(payload["provider_source"])
        self.assertEqual(payload["capture_method"], "")
        self.assertEqual(payload["capture_matrix_version"], "")
        self.assertEqual(payload["reasons"], [])
        self.assertIsNone(payload["capture_matrix"]["entry"])
        self.assertIn("Provider not identified", payload["capture_matrix"]["note"])
        self.assertEqual(payload["status"], "healthy")
        self.assertEqual(code, 0)

        _, out, _ = self.run_health("a1b2c3d4e5f60718")
        self.assertIn("Provider:  unknown\n", out)
        self.assertIn("Provider limitations (0):\n  not assessed\n", out)
        self.assertIn("Capture matrix: no entry applied\nNote: Provider not identified", out)

    def test_conflicting_hook_providers_apply_no_entry(self):
        write_session(
            self.trace_dir,
            "b1b2c3d4e5f60718",
            [
                event(EventType.SESSION_START, 0, {"mode": "claude-code-hooks", "provider": "claude"}),
                event(EventType.ASSISTANT_RESPONSE, 5, {"hook_event": "stop", "provider": "codex"}),
                event(EventType.SESSION_END, 10),
            ],
            agent_name="claude-code",
        )

        _, payload = self.health_json("b1b2c3d4e5f60718")

        self.assertEqual(payload["provider"], "")
        self.assertIsNone(payload["capture_matrix"]["entry"])
        self.assertIn("(claude, codex)", payload["capture_matrix"]["note"])
        self.assertEqual(self.messages(payload, "provider_limitation"), [])


class TestDetectProvider(unittest.TestCase):
    def detect(self, events=(), agent_name="", command=""):
        return detect_provider(SessionMeta(agent_name=agent_name, command=command), list(events))

    def test_legacy_session_start_without_provider_key(self):
        found = self.detect([event(EventType.SESSION_START, 0, {"mode": "claude-code-hooks"})])
        self.assertEqual((found.provider, found.source), ("claude", "hook_events"))

    def test_stop_event_names_the_provider(self):
        found = self.detect([
            event(EventType.ASSISTANT_RESPONSE, 0, {"hook_event": "stop", "provider": "codex"}),
        ])
        self.assertEqual((found.provider, found.source), ("codex", "hook_events"))

    def test_llm_provider_fields_are_not_hook_evidence(self):
        found = self.detect([event(EventType.LLM_REQUEST, 0, {"provider": "codex"})])
        self.assertEqual(found.provider, "")

    def test_conflict_is_reported(self):
        found = self.detect([
            event(EventType.SESSION_START, 0, {"mode": "claude-code-hooks", "provider": "claude"}),
            event(EventType.ASSISTANT_RESPONSE, 1, {"hook_event": "stop", "provider": "codex"}),
        ])
        self.assertEqual(found.provider, "")
        self.assertEqual(found.conflicting, ("claude", "codex"))

    def test_only_implicit_hook_metadata_is_trusted(self):
        found = self.detect(agent_name="openai-codex", command="openai-codex (no session-start)")
        self.assertEqual((found.provider, found.source), ("codex", "hook_metadata"))
        found = self.detect(agent_name="github-copilot", command="github-copilot (no session-start)")
        self.assertEqual((found.provider, found.source), ("copilot", "hook_metadata"))
        for agent_name, command in (
            ("claude-code", "imported from session.jsonl"),
            ("claude-code", "claude-code (backfilled)"),
            ("github-copilot", "github-copilot (backfilled)"),
            ("claude-code", "python agent.py"),
            ("my-agent", "my-agent (no session-start)"),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.detect(agent_name=agent_name, command=command).provider, "")


class TestDeclaredCapture(unittest.TestCase):
    def declared(self, events=(), agent_name=""):
        return declared_capture(SessionMeta(agent_name=agent_name), list(events))

    def test_codex_declares_llm_responses(self):
        start = event(EventType.SESSION_START, 0, {"mode": "openai-codex-hooks"})
        self.assertEqual(
            self.declared([start]),
            DeclaredCapture(events_before_start=(), results_without_requests=("llm_response",)),
        )

    def test_copilot_declares_prompts_before_start(self):
        start = event(EventType.SESSION_START, 0, {"mode": "github-copilot-hooks"})
        self.assertEqual(
            self.declared([start]),
            DeclaredCapture(events_before_start=("user_prompt",), results_without_requests=()),
        )

    def test_sessions_without_hook_evidence_declare_nothing(self):
        self.assertEqual(self.declared(agent_name="openai-codex"), DeclaredCapture())
        self.assertEqual(
            self.declared([event(EventType.LLM_RESPONSE, 0, {"provider": "codex"})]),
            DeclaredCapture(),
        )

    def test_other_hook_providers_declare_nothing(self):
        start = event(EventType.SESSION_START, 0, {"mode": "claude-code-hooks"})
        self.assertEqual(self.declared([start]), DeclaredCapture())

    def test_data_that_is_not_an_object_is_ignored(self):
        start = TraceEvent(event_type=EventType.SESSION_START, timestamp=0, data=["openai-codex-hooks"])
        self.assertEqual(self.declared([start]), DeclaredCapture())

    def test_matrix_load_failure_declares_nothing(self):
        start = event(EventType.SESSION_START, 0, {"mode": "openai-codex-hooks"})
        for error in (OSError("unreadable"), ValueError("malformed")):
            with self.subTest(error=type(error).__name__):
                with patch("agent_trace.health.load_capture_matrix", side_effect=error):
                    self.assertEqual(self.declared([start]), DeclaredCapture())

    def test_provider_without_an_entry_declares_nothing(self):
        matrix = load_capture_matrix()
        without_codex = replace(
            matrix,
            providers=tuple(entry for entry in matrix.providers if entry["id"] != "codex"),
        )
        start = event(EventType.SESSION_START, 0, {"mode": "openai-codex-hooks"})
        with patch("agent_trace.health.load_capture_matrix", return_value=without_codex):
            self.assertEqual(self.declared([start]), DeclaredCapture())


class TestBlindSpots(unittest.TestCase):
    def test_known_gaps_then_unavailable_coverage_in_order(self):
        entry = {
            "id": "x",
            "name": "X Agent",
            "capture_method": "cli_hooks",
            "coverage": {
                "a": "captured",
                "b": "unavailable",
                "c": "provider_defined",
                "d": "unavailable",
            },
            "known_gaps": ["  first gap  ", "", "   ", "second gap"],
        }

        spots = blind_spots_for(entry)

        self.assertEqual([s.text for s in spots], [
            "first gap",
            "second gap",
            "Capture matrix: b is unavailable for X Agent.",
            "Capture matrix: d is unavailable for X Agent.",
        ])
        self.assertEqual([s.source for s in spots], ["known_gaps", "known_gaps", "coverage", "coverage"])
        self.assertEqual([s.capability for s in spots], ["", "", "b", "d"])

    def test_entry_without_gaps_or_unavailable_coverage_declares_nothing(self):
        entry = {"id": "x", "capture_method": "m", "coverage": {"a": "provider_defined"}, "known_gaps": []}
        self.assertEqual(blind_spots_for(entry), ())

    def test_packaged_entries_only_yield_declared_limitations(self):
        for entry in load_capture_matrix().providers:
            gaps = {gap.strip() for gap in entry["known_gaps"]}
            missing = {cap for cap, value in entry["coverage"].items() if value == "unavailable"}
            for spot in blind_spots_for(entry):
                with self.subTest(provider=entry["id"], spot=spot.text):
                    if spot.source == "known_gaps":
                        self.assertIn(spot.text, gaps)
                    else:
                        self.assertIn(spot.capability, missing)


class TestCaptureMatrixLoader(unittest.TestCase):
    class _Resource:
        def __init__(self, raw):
            self.raw = raw

        def joinpath(self, _name):
            return self

        def read_bytes(self):
            return self.raw

    def load(self, raw):
        with patch.object(health.resources, "files", return_value=self._Resource(raw)):
            return load_capture_matrix()

    def test_packaged_matrix_is_versioned_by_content(self):
        matrix = load_capture_matrix()
        digest = hashlib.sha256(MATRIX_FILE.read_bytes()).hexdigest()
        self.assertEqual(matrix.version, f"sha256:{digest}")
        self.assertEqual(matrix.schema_version, RAW_MATRIX["schema_version"])
        self.assertEqual(matrix.entry("codex"), raw_entry("codex"))
        self.assertIsNone(matrix.entry("gemini"))

    def test_malformed_matrices_are_rejected(self):
        for raw in (
            b"not json",
            b"[]",
            b'{"schema_version": 2, "providers": []}',
            b'{"schema_version": 1, "providers": {}}',
            b'{"schema_version": 1, "providers": [{"id": "x"}]}',
            b'{"schema_version": 1, "providers": [{"id": "x", "capture_method": "m",'
            b' "coverage": {}, "known_gaps": [1]}]}',
            b'{"schema_version": 1, "providers": [{"id": "x", "capture_method": "m",'
            b' "coverage": {}, "known_gaps": [], "events_before_start": "user_prompt"}]}',
            b'{"schema_version": 1, "providers": [{"id": "x", "capture_method": "m",'
            b' "coverage": {}, "known_gaps": [], "events_before_start": ["not_an_event"]}]}',
            b'{"schema_version": 1, "providers": [{"id": "x", "capture_method": "m",'
            b' "coverage": {}, "known_gaps": [], "results_without_requests": "llm_response"}]}',
            b'{"schema_version": 1, "providers": [{"id": "x", "capture_method": "m",'
            b' "coverage": {}, "known_gaps": [], "results_without_requests": ["nope"]}]}',
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.load(raw)

    def test_events_before_start_is_optional(self):
        matrix = self.load(
            b'{"schema_version": 1, "providers": [{"id": "x", "capture_method": "m",'
            b' "coverage": {}, "known_gaps": [], "events_before_start": ["user_prompt"]},'
            b' {"id": "y", "capture_method": "m", "coverage": {}, "known_gaps": []}]}'
        )
        self.assertEqual(matrix.entry("x")["events_before_start"], ["user_prompt"])
        self.assertNotIn("events_before_start", matrix.entry("y"))


class TestSessionFinalized(_HealthBase):
    def entry(self, session_end):
        return {"id": "claude", "capture_method": "m", "coverage": {"session_end": session_end},
                "known_gaps": []}

    def test_rules(self):
        store = TraceStore(self.trace_dir)
        store.base_dir.mkdir(parents=True, exist_ok=True)
        (store.base_dir / ".active-session").write_text("c1c2c3d4e5f60718\n", encoding="utf-8")
        open_meta = SessionMeta(session_id="c1c2c3d4e5f60718")
        ended_meta = SessionMeta(session_id="c1c2c3d4e5f60718", ended_at=T0)

        self.assertIs(session_finalized_for(store, "c1c2c3d4e5f60718", ended_meta, None), True)
        self.assertIs(
            session_finalized_for(store, "c1c2c3d4e5f60718", open_meta, self.entry("captured")),
            False,
        )
        self.assertIsNone(
            session_finalized_for(store, "c1c2c3d4e5f60718", open_meta, self.entry("unavailable")))
        self.assertIsNone(session_finalized_for(store, "c1c2c3d4e5f60718", open_meta, None))
        self.assertIsNone(
            session_finalized_for(store, "d1d2d3d4e5f60718", open_meta, self.entry("captured")))

    def test_symlinked_marker_is_ignored(self):
        store = TraceStore(self.trace_dir)
        store.base_dir.mkdir(parents=True, exist_ok=True)
        target = Path(self.trace_dir).parent / "elsewhere"
        target.write_text("c1c2c3d4e5f60718", encoding="utf-8")
        try:
            os.symlink(target, store.base_dir / ".active-session")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        meta = SessionMeta(session_id="c1c2c3d4e5f60718")

        self.assertIsNone(
            session_finalized_for(store, "c1c2c3d4e5f60718", meta, self.entry("captured")))


class TestStatusAndExitCodes(_HealthBase):
    def test_empty_session_is_unknown_and_fails(self):
        write_session(self.trace_dir, "e1e2e3d4e5f60718", [], ended=False)

        code, payload = self.health_json("e1e2e3d4e5f60718")

        self.assertEqual(payload["status"], "unknown")
        self.assertEqual(payload["event_count"], 0)
        self.assertEqual(code, 1)

    def test_structurally_broken_session_is_invalid_and_fails(self):
        write_session(self.trace_dir, "f1f2f3d4e5f60718", [
            event(EventType.SESSION_START, 0, {"mode": "claude-code-hooks", "provider": "claude"}),
            event(EventType.SESSION_START, 1, {"mode": "claude-code-hooks", "provider": "claude"}),
            event(EventType.SESSION_END, 2),
        ])

        code, out, err = self.run_health("f1f2f3d4e5f60718")

        self.assertEqual(err, "")
        self.assertTrue(out.startswith("Evidence health: invalid\n"))
        self.assertIn("duplicate_session_start", out)
        self.assertEqual(code, 1)

    def test_gap_free_entry_prints_none_declared(self):
        hook_session("claudeend0000002", "claude")
        store = TraceStore(self.trace_dir)
        matrix = CaptureMatrix(schema_version=1, version="sha256:test", providers=({
            "id": "claude",
            "name": "Claude Code",
            "capture_method": "cli_hooks",
            "verification_status": "verified",
            "coverage": {"session_end": "captured"},
            "known_gaps": [],
        },))

        report = assess_session(
            store,
            "claudeend0000002",
            store.load_meta("claudeend0000002"),
            store.load_events("claudeend0000002"),
            matrix,
        )
        out = io.StringIO()
        format_health_text(report, out)

        self.assertEqual(report.result.status, EvidenceHealthStatus.HEALTHY)
        self.assertEqual(report.result.capture_matrix_version, "sha256:test")
        self.assertEqual(report.exit_code, 0)
        self.assertIn("Provider limitations (0):\n  none declared\n", out.getvalue())
        self.assertIn("verification_status verified", out.getvalue())


class TestEventTypesAndRedaction(_HealthBase):
    """Real hook handlers: health names the event types and the redaction state."""

    def test_default_hook_session_records_redaction_on(self):
        hook_session("claudered0000001", "claude")

        _, payload = self.health_json("claudered0000001")

        self.assertEqual(list(payload["event_types"].items()), [
            ("session_start", 1),
            ("session_end", 1),
            ("tool_call", 1),
            ("tool_result", 1),
            ("user_prompt", 1),
            ("assistant_response", 1),
        ])
        self.assertEqual(payload["redaction"], {
            "mode": "on",
            "session_start_modes": ["on"],
            "redacted_event_count": 0,
            "metadata_redacted": False,
        })
        _, out, _ = self.run_health("claudered0000001")
        self.assertIn(
            "Events:    6\n"
            "Types:     session_start 1, session_end 1, tool_call 1, tool_result 1, "
            "user_prompt 1, assistant_response 1\n"
            "Redaction: on (recorded at session start)\n"
            "Redacted:  0 of 6 events\n",
            out,
        )

    def test_secret_in_prompt_is_counted_like_share_dry_run(self):
        with redirect_stderr(io.StringIO()):
            hook_session("claudered0000002", "claude", prompt=f"use key {SECRET}")
        events = TraceStore(self.trace_dir, redact=False).load_events("claudered0000002")
        self.assertNotIn(SECRET, json.dumps([item.data for item in events]))

        _, payload = self.health_json("claudered0000002")

        self.assertEqual(payload["redaction"]["mode"], "on")
        self.assertEqual(payload["redaction"]["redacted_event_count"], 1)
        self.assertEqual(
            payload["redaction"]["redacted_event_count"],
            build_disclosure_preview(events).redacted_event_count,
        )
        _, out, _ = self.run_health("claudered0000002")
        self.assertIn("Redacted:  1 of 6 events\n", out)

    def test_no_redact_hook_session_records_redaction_off(self):
        with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "1"}):
            hook_session("claudered0000003", "claude", prompt=f"use key {SECRET}")
        events = TraceStore(self.trace_dir, redact=False).load_events("claudered0000003")
        self.assertIn(SECRET, json.dumps([item.data for item in events]))

        # Read without the opt-out: the mode comes from the trace, not the reader.
        _, payload = self.health_json("claudered0000003")

        self.assertEqual(payload["redaction"], {
            "mode": "off",
            "session_start_modes": ["off"],
            "redacted_event_count": 0,
            "metadata_redacted": False,
        })
        _, out, _ = self.run_health("claudered0000003")
        self.assertIn(
            "Redaction: off (recorded at session start)\nRedacted:  0 of 6 events\n",
            out,
        )

    def test_redaction_facts_do_not_change_status_reasons_or_exit_code(self):
        with redirect_stderr(io.StringIO()):
            hook_session("claudered0000004", "claude", prompt=f"use key {SECRET}")
        with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "1"}):
            hook_session("claudered0000005", "claude", prompt=f"use key {SECRET}")
        hook_session("claudered0000006", "claude")
        call = event(EventType.TOOL_CALL, 2, {"tool_name": "Bash", "tool_use_id": "tool-1"})
        result = event(EventType.TOOL_RESULT, 3, {"tool_name": "Bash", "tool_use_id": "tool-1"})
        result.parent_id = call.event_id
        write_session(self.trace_dir, "claudered0000007", [
            event(EventType.SESSION_START, 0, HOOK_START),
            event(EventType.USER_PROMPT, 1, {"prompt": "list files"}),
            call,
            result,
            event(EventType.ASSISTANT_RESPONSE, 4, {"hook_event": "stop", "provider": "claude"}),
            event(EventType.SESSION_END, 5),
        ], agent_name="claude-code", command="claude-code (startup)")

        outcomes, modes = [], []
        for number in range(4, 8):
            code, payload = self.health_json(f"claudered000000{number}")
            reasons = [(r["code"], r["kind"], r["message"]) for r in payload["reasons"]]
            outcomes.append((code, payload["status"], reasons))
            modes.append((payload["redaction"]["mode"], payload["redaction"]["redacted_event_count"]))

        self.assertEqual(modes, [("on", 1), ("off", 0), ("on", 0), ("not_recorded", 0)])
        self.assertEqual(outcomes, [outcomes[0]] * 4)

    def test_traces_without_a_hook_recorded_mode_read_as_not_recorded(self):
        # A hook session start written before the field existed.
        write_session(self.trace_dir, "a2b2c3d4e5f60718", [
            event(EventType.SESSION_START, 0, HOOK_START),
            event(EventType.SESSION_END, 10),
        ], agent_name="claude-code")
        # A session start that no hook wrote cannot vouch for the mode.
        write_session(self.trace_dir, "a3b2c3d4e5f60718", [
            event(EventType.SESSION_START, 0, {"agent_name": "my-agent", "redaction": "on"}),
            event(EventType.SESSION_END, 10),
        ], agent_name="my-agent", command="python agent.py")
        # The first hook was not SessionStart, so the implicit start recorded no mode.
        handle_pre_tool({
            "session_id": "claudeimplicit01",
            "tool_name": "Bash",
            "tool_use_id": "tool-1",
            "tool_input": {"command": "ls"},
        }, provider="claude")

        for session_id, starts in (
            ("a2b2c3d4e5f60718", ["not_recorded"]),
            ("a3b2c3d4e5f60718", ["not_recorded"]),
            ("claudeimplicit01", ["not_recorded"]),
        ):
            with self.subTest(session_id=session_id):
                _, payload = self.health_json(session_id)
                self.assertEqual(payload["redaction"]["mode"], "not_recorded")
                self.assertEqual(payload["redaction"]["session_start_modes"], starts)
                _, out, _ = self.run_health(session_id)
                self.assertIn(NOT_RECORDED_TEXT, out)

    def test_session_starts_that_disagree_read_as_mixed(self):
        hook_session("claudemixed00001", "claude", end=False)
        with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "1"}):
            hook_session("claudemixed00001", "claude", source="resume", tool_use_id="tool-2")

        _, payload = self.health_json("claudemixed00001")

        self.assertEqual(payload["redaction"]["mode"], "mixed")
        self.assertEqual(payload["redaction"]["session_start_modes"], ["on", "off"])
        _, out, _ = self.run_health("claudemixed00001")
        self.assertIn("Redaction: mixed (session starts: on, off)\n", out)

    def test_resume_after_upgrade_reads_as_mixed(self):
        write_session(self.trace_dir, "claudelegacy0001", [
            event(EventType.SESSION_START, 0, HOOK_START),
        ], agent_name="claude-code", command="claude-code (startup)", ended=False)
        handle_session_start({"session_id": "claudelegacy0001", "source": "resume"}, provider="claude")

        _, payload = self.health_json("claudelegacy0001")

        self.assertEqual(payload["redaction"]["mode"], "mixed")
        self.assertEqual(payload["redaction"]["session_start_modes"], ["not_recorded", "on"])
        _, out, _ = self.run_health("claudelegacy0001")
        self.assertIn("Redaction: mixed (session starts: not recorded, on)\n", out)

    def test_implicit_start_then_compact_reads_as_mixed(self):
        handle_pre_tool({
            "session_id": "claudeimplicit02",
            "tool_name": "Bash",
            "tool_use_id": "tool-1",
            "tool_input": {"command": "ls"},
        }, provider="claude")
        handle_session_start({"session_id": "claudeimplicit02", "source": "compact"}, provider="claude")

        _, payload = self.health_json("claudeimplicit02")

        self.assertEqual(payload["redaction"]["mode"], "mixed")
        self.assertEqual(payload["redaction"]["session_start_modes"], ["not_recorded", "on"])
        self.assertEqual(payload["provider_source"], "hook_events")
        _, out, _ = self.run_health("claudeimplicit02")
        self.assertIn("Redaction: mixed (session starts: not recorded, on)\n", out)

    def test_redacted_session_metadata_is_reported(self):
        with redirect_stderr(io.StringIO()):
            write_session(self.trace_dir, "a4b2c3d4e5f60718", [
                event(EventType.SESSION_START, 0),
                event(EventType.SESSION_END, 10),
            ], command=f"python agent.py --api-key {SECRET}")
        self.assertTrue(TraceStore(self.trace_dir).load_meta("a4b2c3d4e5f60718").redacted)

        _, payload = self.health_json("a4b2c3d4e5f60718")

        self.assertIs(payload["redaction"]["metadata_redacted"], True)
        self.assertEqual(payload["redaction"]["redacted_event_count"], 0)
        _, out, _ = self.run_health("a4b2c3d4e5f60718")
        self.assertIn("Redacted:  0 of 2 events, plus session metadata\n", out)

    def test_event_types_are_counted_in_declaration_order(self):
        write_session(self.trace_dir, "a5b2c3d4e5f60718", [
            event(EventType.SESSION_START, 0),
            event(EventType.USER_PROMPT, 1, {"prompt": "hi"}),
            event(EventType.TOOL_CALL, 2, {"tool_name": "Bash"}),
            event(EventType.ERROR, 3, {"message": "boom"}),
            event(EventType.TOOL_CALL, 4, {"tool_name": "Bash"}),
            event(EventType.SESSION_END, 5),
        ])

        _, payload = self.health_json("a5b2c3d4e5f60718")

        self.assertEqual(list(payload["event_types"].items()), [
            ("session_start", 1),
            ("session_end", 1),
            ("tool_call", 2),
            ("error", 1),
            ("user_prompt", 1),
        ])
        _, out, _ = self.run_health("a5b2c3d4e5f60718")
        self.assertIn(
            "Types:     session_start 1, session_end 1, tool_call 2, error 1, user_prompt 1\n",
            out,
        )

    def test_empty_session_names_no_types(self):
        write_session(self.trace_dir, "e2e2e3d4e5f60718", [], ended=False)

        code, payload = self.health_json("e2e2e3d4e5f60718")

        self.assertEqual(payload["status"], "unknown")
        self.assertEqual(code, 1)
        self.assertEqual(payload["event_types"], {})
        self.assertEqual(payload["redaction"], {
            "mode": "not_recorded",
            "session_start_modes": [],
            "redacted_event_count": 0,
            "metadata_redacted": False,
        })
        _, out, _ = self.run_health("e2e2e3d4e5f60718")
        self.assertIn(
            "Types:     none\n" + NOT_RECORDED_TEXT + "Redacted:  0 of 0 events\n",
            out,
        )


class TestRedactionState(unittest.TestCase):
    def modes(self, *start_data):
        events = [event(EventType.SESSION_START, i, data) for i, data in enumerate(start_data)]
        state = redaction_state_for(SessionMeta(), events)
        return state.mode, state.session_start_modes

    def test_session_start_modes_summarize(self):
        on = {**HOOK_START, "redaction": "on"}
        off = {**HOOK_START, "redaction": "off"}
        codex_off = {"mode": "openai-codex-hooks", "provider": "codex", "redaction": "off"}
        for starts, expected in (
            ((), ("not_recorded", ())),
            ((HOOK_START,), ("not_recorded", ("not_recorded",))),
            ((on,), ("on", ("on",))),
            ((off,), ("off", ("off",))),
            ((codex_off,), ("off", ("off",))),
            ((on, on), ("on", ("on", "on"))),
            ((on, off), ("mixed", ("on", "off"))),
            ((HOOK_START, on), ("mixed", ("not_recorded", "on"))),
            ((off, HOOK_START), ("mixed", ("off", "not_recorded"))),
        ):
            with self.subTest(starts=starts):
                self.assertEqual(self.modes(*starts), expected)

    def test_only_on_or_off_from_a_hook_session_start_counts(self):
        for data in (
            {"agent_name": "my-agent", "redaction": "on"},
            {"mode": "record", "redaction": "off"},
            {**HOOK_START, "redaction": "ON"},
            {**HOOK_START, "redaction": True},
            {**HOOK_START, "redaction": ["on"]},
            {**HOOK_START, "redaction": {"on": True}},
            {**HOOK_START, "redaction": None},
        ):
            with self.subTest(data=data):
                self.assertEqual(self.modes(data), ("not_recorded", ("not_recorded",)))

    def test_malformed_event_data_is_not_recorded(self):
        start = event(EventType.SESSION_START, 0)
        start.data = ["redaction", "on"]
        result = event(EventType.TOOL_RESULT, 1)
        result.data = "output"
        result.redacted = True

        state = redaction_state_for(SessionMeta(), [start, result])

        self.assertEqual(state.mode, "not_recorded")
        self.assertEqual(state.redacted_event_count, 1)

    def test_implicit_hook_metadata_adds_an_unrecorded_start(self):
        on = event(EventType.SESSION_START, 1, {**HOOK_START, "redaction": "on"})
        implicit = SessionMeta(agent_name="claude-code", command="claude-code (no session-start)")
        lookalike = SessionMeta(agent_name="my-agent", command="my-agent (no session-start)")
        for meta, events, expected in (
            (implicit, [], ("not_recorded", ("not_recorded",))),
            (implicit, [on], ("mixed", ("not_recorded", "on"))),
            (lookalike, [on], ("on", ("on",))),
        ):
            with self.subTest(meta=meta.command, events=len(events)):
                state = redaction_state_for(meta, events)
                self.assertEqual((state.mode, state.session_start_modes), expected)

    def test_counts_redacted_events_and_metadata(self):
        redacted = event(EventType.USER_PROMPT, 0, {"prompt": "[REDACTED:openai-key]"})
        redacted.redacted = True
        events = [redacted, event(EventType.TOOL_CALL, 1)]

        state = redaction_state_for(SessionMeta(redacted=True), events)

        self.assertEqual(state.redacted_event_count, 1)
        self.assertIs(state.metadata_redacted, True)
        self.assertIs(redaction_state_for(SessionMeta(), events).metadata_redacted, False)


class TestToolEvidence(_HealthBase):
    def test_opt_in_report_is_value_free_and_preserves_health(self):
        private = "private-text-\x1b[31m"
        first = replace(event(EventType.TOOL_CALL, 2, {
            "tool_name": private, "arguments": {"command": private}, "tool_use_id": private,
        }), event_id=private)
        second = event(EventType.TOOL_CALL, 3)
        write_session(self.trace_dir, "toolevidence0001", [
            event(EventType.SESSION_START, 0),
            event(EventType.USER_PROMPT, 1, {"prompt": private}),
            first, second,
            replace(event(EventType.ERROR, 4, {"error": private}), parent_id=second.event_id),
            replace(event(EventType.TOOL_RESULT, 5, {
                "result": private, "exit_code": 1, "tool_use_id": private,
            }), event_id=private + "-result", parent_id=first.event_id),
            event(EventType.SESSION_END, 6),
        ])

        code, baseline = self.health_json()
        self.assertEqual((code, baseline["status"]), (0, "healthy"))
        self.assertNotIn("tool_evidence", baseline)
        code, report = self.health_json("toolev", "--tool-evidence")
        self.assertEqual(code, 0)
        self.assertNotIn("private-text", json.dumps(report))
        self.assertEqual(report.pop("tool_evidence"), [
            {"call_event": 3, "outcome": "recorded_result", "outcome_event": 6, "reply": "recorded"},
            {"call_event": 4, "outcome": "recorded_error", "outcome_event": 5, "reply": None},
        ])
        self.assertEqual(report, baseline)
        _, original, _ = self.run_health()
        self.assertNotIn("Tool evidence", original)
        self.assertEqual(self.run_health("--tool-evidence"), (0, original + (
            "\nTool evidence (events numbered from 1):\n"
            "  call #3: result #6 (reply recorded)\n"
            "  call #4: error #5\n"
        ), ""))

    def test_explicit_tool_use_link_does_not_change_parent_id_grade(self):
        data = {"tool_use_id": "use"}
        write_session(self.trace_dir, "toolevidence0002", [
            event(EventType.SESSION_START, 0),
            event(EventType.TOOL_CALL, 1, data),
            event(EventType.TOOL_RESULT, 2, {**data, "result": "[OMITTED]"}),
            event(EventType.SESSION_END, 3),
        ])
        code, report = self.health_json("--tool-evidence")
        self.assertEqual((code, report["status"]), (0, "partial"))
        self.assertIn("unpaired_tool_call", self.codes(report, "observed"))
        self.assertEqual(report.pop("tool_evidence"), [
            {"call_event": 2, "outcome": "recorded_result", "outcome_event": 3, "reply": "omitted"},
        ])
        self.assertEqual((code, report), self.health_json())

    def test_no_guess_for_orphans_early_conflicting_or_multiple_results(self):
        a = event(EventType.TOOL_CALL, 2, {"tool_name": "Read"})
        b = event(EventType.TOOL_CALL, 4, {"tool_use_id": "b"})
        c = event(EventType.TOOL_CALL, 5, {"tool_use_id": "c"})
        d = event(EventType.TOOL_CALL, 7)
        write_session(self.trace_dir, "toolevidence0003", [
            event(EventType.SESSION_START, 0),
            replace(event(EventType.TOOL_RESULT, 1), parent_id=a.event_id),
            a, event(EventType.TOOL_RESULT, 3, {"tool_name": "Read"}),
            b, c, replace(event(EventType.TOOL_RESULT, 6, {"tool_use_id": "b"}), parent_id=c.event_id),
            d, replace(event(EventType.TOOL_RESULT, 8), parent_id=d.event_id),
            replace(event(EventType.ERROR, 9), parent_id=d.event_id),
            event(EventType.SESSION_END, 10),
        ])
        _, report = self.health_json("--tool-evidence")
        self.assertEqual(report["tool_evidence"], [
            {"call_event": n, "outcome": "missing" if n == 3 else "ambiguous",
             "outcome_event": None, "reply": None}
            for n in (3, 5, 6, 8)
        ])
        self.assertIn("  call #3: missing\n  call #5: ambiguous\n", self.run_health("--tool-evidence")[1])

    def test_conflict_overrides_an_otherwise_unique_result_for_either_call(self):
        a = event(EventType.TOOL_CALL, 1, {"tool_use_id": "a"})
        b = event(EventType.TOOL_CALL, 2, {"tool_use_id": "b"})
        write_session(self.trace_dir, "toolevidence0006", [
            event(EventType.SESSION_START, 0), a, b,
            replace(event(EventType.TOOL_RESULT, 3, {"result": "ok"}), parent_id=a.event_id),
            replace(event(EventType.ERROR, 4, {"tool_use_id": "b"}), parent_id=a.event_id),
            replace(event(EventType.TOOL_RESULT, 5), parent_id=b.event_id),
            event(EventType.SESSION_END, 6),
        ])
        _, report = self.health_json("--tool-evidence")
        self.assertEqual(report["tool_evidence"], [
            {"call_event": n, "outcome": "ambiguous", "outcome_event": None, "reply": None}
            for n in (2, 3)
        ])

    def test_duplicate_call_ids_are_ambiguous_and_still_invalid(self):
        call = event(EventType.TOOL_CALL, 1)
        write_session(self.trace_dir, "toolevidence0004", [
            event(EventType.SESSION_START, 0), call, replace(call, timestamp=T0 + 2),
            replace(event(EventType.TOOL_RESULT, 3), parent_id=call.event_id),
            event(EventType.SESSION_END, 4),
        ])
        code, report = self.health_json("--tool-evidence")
        self.assertEqual((code, report["status"]), (1, "invalid"))
        self.assertEqual([r["outcome"] for r in report.pop("tool_evidence")], ["ambiguous"] * 2)
        self.assertEqual((code, report), self.health_json())

    def test_empty_session_stays_unknown(self):
        write_session(self.trace_dir, "toolevidence0005", [], ended=False)
        code, report = self.health_json("--tool-evidence")
        self.assertEqual((code, report["status"], report["tool_evidence"]), (1, "unknown", []))
        self.assertIn("no tool calls recorded", self.run_health("--tool-evidence")[1])

    def test_reply_uses_only_explicit_output_markers(self):
        call = event(EventType.TOOL_CALL, 1)
        for data, expected in (
            ({"content_omitted": True, "output_truncated": True}, "omitted"),
            ({"capture": "metadata-only", "result": {"key": "[OMITTED]"}}, "omitted"),
            ({"output_truncated": True}, "truncated"),
            ({"truncated": True, "result": "head"}, "truncated"),
            ({"result": "head... (truncated)\n"}, "truncated"),
            ({"content_preview": "preview..."}, "recorded"),
            ({"input_truncated": True, "output": "ok"}, "recorded"),
            ({"truncated": "true", "content_omitted": 1, "stdout": "ok"}, "recorded"),
            ({"result": False}, "recorded"),
            ({"result": 0}, "recorded"),
            ({"result": None, "stderr": "", "exit_code": 0}, "absent"),
            (["malformed"], "absent"),
        ):
            with self.subTest(data=data):
                result = replace(event(EventType.TOOL_RESULT, 2, data), parent_id=call.event_id)
                self.assertEqual(health.tool_evidence_for([call, result])[0].reply, expected)


class TestOutput(_HealthBase):
    def test_json_shape(self):
        hook_session("codexsession0002", "codex", end=False)

        _, payload = self.health_json("codexsession0002")

        # The hooks record a working tree only when the tests run in a git checkout.
        self.assertEqual(set(payload) - {"working_tree"}, TOP_LEVEL_KEYS | {"hook_config"})
        self.assertEqual(payload["session_id"], "codexsession0002")
        keys = list(payload)
        self.assertEqual(
            keys[keys.index("provider_source") + 1:keys.index("capture_matrix")],
            ["event_types", "redaction"],
        )
        self.assertEqual(set(payload["redaction"]), REDACTION_KEYS)
        self.assertEqual(
            set(payload["capture_matrix"]),
            {"schema_version", "version", "entry", "blind_spots", "note"},
        )
        self.assertEqual(set(payload["capture_matrix"]["entry"]), ENTRY_KEYS)
        for spot in payload["capture_matrix"]["blind_spots"]:
            expected = {"source", "text", "capability"} if spot["source"] == "coverage" else {"source", "text"}
            self.assertEqual(set(spot), expected)
        for reason in payload["reasons"]:
            self.assertEqual(set(reason), {"code", "message", "kind", "event_id"})

    def test_omitted_hook_settings_are_not_compared(self):
        omitted = "[OMITTED]"
        start = event(EventType.SESSION_START, 0, {
            **HOOK_START,
            "hook_config": [{"path": omitted, "digest": omitted, "agent_strace": True}],
        })
        write_session(self.trace_dir, "omittedhooks0001", [start], agent_name="claude-code")

        _, payload = self.health_json("omittedhooks0001")
        code, out, err = self.run_health("omittedhooks0001")

        self.assertEqual(
            payload["hook_config"],
            {"compared_with": None, "changes": [], "omitted": True},
        )
        self.assertEqual(err, "")
        self.assertEqual(code, 0)
        self.assertIn(
            "Hooks:     not compared: this copy omits the hook file paths, digests or directory\n",
            out,
        )

    def test_text_lists_status_reasons_then_matrix(self):
        hook_session("codexsession0003", "codex", end=False)

        code, out, err = self.run_health("codexsession0003")

        self.assertEqual(err, "")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], "Evidence health: partial")
        positions = [
            out.index(marker)
            for marker in ("Events:    ", "Types:     ", "Redaction: ", "Redacted:  ",
                           "Observed (1):", "Provider limitations (", "Capture matrix: OpenAI Codex (codex)",
                           "Matrix version: sha256:")
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("Provider:  codex (from hook events)\n", out)
        self.assertIn("Finalized: no (active-session marker present)\n", out)
        self.assertIn("  - session_active: ", out)
        self.assertIn(f"verification_status {raw_entry('codex')['verification_status']}", out)


class TestSessionResolution(_HealthBase):
    def test_defaults_to_latest_session(self):
        write_session(self.trace_dir, "a0a0a0a0a0a0a0a1", [event(EventType.SESSION_START, 0)])
        write_session(self.trace_dir, "a0a0a0a0a0a0a0a2", [event(EventType.SESSION_START, 0)],
                      started_at=T0 + 100)

        _, payload = self.health_json()

        self.assertEqual(payload["session_id"], "a0a0a0a0a0a0a0a2")

    def test_prefix_resolves(self):
        write_session(self.trace_dir, "a0a0a0a0a0a0a0a1", [event(EventType.SESSION_START, 0)])

        _, payload = self.health_json("a0a0a0")

        self.assertEqual(payload["session_id"], "a0a0a0a0a0a0a0a1")

    def test_missing_and_invalid_sessions_fail_cleanly(self):
        write_session(self.trace_dir, "a0a0a0a0a0a0a0a1", [event(EventType.SESSION_START, 0)])
        for requested, message in (
            ("zzzz", "Session not found: zzzz"),
            ("../x", "Error: invalid session ID or prefix: '../x'"),
        ):
            with self.subTest(requested=requested):
                args = build_parser().parse_args(["--trace-dir", self.trace_dir, "health", requested])
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = _run_handler(args, cmd_health)
                self.assertEqual(
                    (code, out.getvalue(), err.getvalue()), (1, "", message + "\n")
                )

    def test_an_ambiguous_prefix_is_refused_not_reported_missing(self):
        write_session(self.trace_dir, "a0a0a0a0a0a0a0a1", [event(EventType.SESSION_START, 0)])
        write_session(self.trace_dir, "a0a0a0a0a0a0a0a2", [event(EventType.SESSION_START, 0)])
        args = build_parser().parse_args(["--trace-dir", self.trace_dir, "health", "a0a0"])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = _run_handler(args, cmd_health)
        self.assertEqual(
            (code, out.getvalue(), err.getvalue()),
            (1, "", "Error: session ID prefix a0a0 matches 2 sessions: "
                    "a0a0a0a0a0a0a0a1, a0a0a0a0a0a0a0a2\n"),
        )

    def test_empty_store_fails(self):
        code, out, err = self.run_health()
        self.assertEqual((code, out, err), (1, "", "No sessions found.\n"))

    def test_a_refused_session_is_named_once(self):
        store = TraceStore(self.trace_dir)
        for name, lines, reason in (
            ("unknown event_type", [event_line(event_type="made_up")],
             "line 1 of events.ndjson has an unknown event_type"),
            ("event session", [event_line(session_id=OTHER_SESSION)],
             "event session ID does not match its directory"),
            ("not UTF-8", [event_line(), NOT_UTF8_LINE],
             "line 2 of events.ndjson is not valid UTF-8"),
        ):
            with self.subTest(name):
                session_id = write_session_lines(store, lines)
                code, out, err = self.run_health(session_id)
                self.assertEqual(
                    (code, out, err),
                    (1, "", f"Error: cannot read session {session_id}: {reason}\n"),
                )

    def test_matrix_load_failure_fails(self):
        write_session(self.trace_dir, "a0a0a0a0a0a0a0a1", [event(EventType.SESSION_START, 0)])
        with patch.object(health, "load_capture_matrix", side_effect=ValueError("bad matrix")):
            code, out, err = self.run_health("a0a0a0a0a0a0a0a1")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(err, "Could not load the packaged capture matrix: bad matrix\n")


class TestCliRegistration(_HealthBase):
    def test_parser(self):
        parser = build_parser()
        args = parser.parse_args(["health"])
        self.assertEqual((args.command, args.session_id, args.format), ("health", None, "text"))
        args = parser.parse_args(["health", "abc", "--format", "json"])
        self.assertEqual((args.session_id, args.format), ("abc", "json"))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["health", "--format", "yaml"])

    def test_telemetry_reports_only_the_command_name(self):
        args = build_parser().parse_args(["health", "private-session", "--format", "json"])
        properties = _telemetry_command_properties(args)
        self.assertEqual(_sanitise_properties(CLI_COMMAND_COMPLETED, properties), {"command": "health"})

    def test_main_dispatches_and_exits_with_the_health_code(self):
        hook_session("claudeend0000003", "claude")
        argv = ["agent-strace", "--trace-dir", self.trace_dir, "health", "claudeend0000003"]
        out = io.StringIO()
        with patch.object(sys, "argv", argv), \
                patch("agent_trace.cli._product_telemetry.capture") as capture, \
                patch("agent_trace.cli._product_telemetry.maybe_show_telemetry_notice"), \
                redirect_stdout(out), \
                self.assertRaises(SystemExit) as raised:
            main()

        self.assertEqual(raised.exception.code, 0)
        self.assertTrue(out.getvalue().startswith("Evidence health: "))
        properties = capture.call_args.args[1]
        self.assertEqual(properties["command"], "health")
        self.assertNotIn("session_id", properties)


if __name__ == "__main__":
    unittest.main()
