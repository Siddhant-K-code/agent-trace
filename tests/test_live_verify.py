"""Synthetic live setup verification tests. No provider process is started."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace import __version__
from agent_trace.cli import _codex_hooks_config, build_parser, cmd_setup
from agent_trace.health import load_capture_matrix
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

try:
    from test_store import make_run1_not_a_session
except ImportError:
    from tests.test_store import make_run1_not_a_session

_AGENTS = {
    "claude": "claude-code",
    "codex": "openai-codex",
}
_MODES = {
    "claude": "claude-code-hooks",
    "codex": "openai-codex-hooks",
}


def _args(**updates):
    values = {
        "cli": "codex",
        "verify": True,
        "live": True,
        "session": None,
        "trace_dir": "",
        "redact": False,
        "no_redact": False,
        "global_config": False,
    }
    values.update(updates)
    return argparse.Namespace(**values)


class LiveSetupVerifyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.codex_home = self.root / "codex"
        self.trace_dir = self.root / "traces"
        self.codex_home.mkdir()
        self.trace_dir.mkdir()
        self.hooks_path = self.codex_home / "hooks.json"
        self.hooks_path.write_text(
            json.dumps(_codex_hooks_config(_args(live=False))),
            encoding="utf-8",
        )
        env = patch.dict(
            os.environ,
            {
                "CODEX_HOME": str(self.codex_home),
                "DO_NOT_TRACK": "1",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CODEX_CONFIG_DIR", None)
        os.environ.pop("AGENT_STRACE_WORKSPACE", None)

    @contextlib.contextmanager
    def _installed_cli(self):
        completed = subprocess.CompletedProcess(
            args=["/bin/agent-strace", "--version"],
            returncode=0,
            stdout=f"agent-strace {__version__}\n",
            stderr="",
        )
        with patch(
            "agent_trace.setup_verify.shutil.which",
            return_value="/bin/agent-strace",
        ), patch(
            "agent_trace.setup_verify.subprocess.run",
            return_value=completed,
        ):
            yield

    def _run(self, **updates):
        out, err = io.StringIO(), io.StringIO()
        args = _args(trace_dir=str(self.trace_dir), **updates)
        with self._installed_cli(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = cmd_setup(args)
        return status, out.getvalue(), err.getvalue()

    def _write_session(
        self,
        session_id,
        provider,
        started_at,
        *,
        duplicate_start=False,
        empty=False,
        before_end=(),
    ):
        agent = _AGENTS[provider]
        store = TraceStore(self.trace_dir)
        store.create_session(
            SessionMeta(
                session_id=session_id,
                started_at=started_at,
                ended_at=started_at + 10,
                agent_name=agent,
                command=f"{agent} (startup)",
            )
        )
        if empty:
            return store
        start = {
            "mode": _MODES[provider],
            "provider": provider,
            "source": "startup",
            "redaction": "on",
        }
        events = [
            TraceEvent(EventType.SESSION_START, timestamp=started_at, data=start),
            TraceEvent(
                EventType.USER_PROMPT,
                timestamp=started_at + 1,
                data={"prompt": "synthetic verification prompt", "provider": provider},
            ),
            TraceEvent(
                EventType.ASSISTANT_RESPONSE,
                timestamp=started_at + 2,
                data={"text": "synthetic response", "hook_event": "stop", "provider": provider},
            ),
            *before_end,
            TraceEvent(EventType.SESSION_END, timestamp=started_at + 3, data={"reason": "other"}),
        ]
        if duplicate_start:
            events.insert(
                1,
                TraceEvent(
                    EventType.SESSION_START,
                    timestamp=started_at + 0.5,
                    data=start,
                ),
            )
        for event in events:
            store.append_event(session_id, event)
        return store

    def test_live_verify_selects_newest_matching_provider_and_reports_acceptance_evidence(self):
        self._write_session("codex-old-session", "codex", 100)
        self._write_session("codex-new-session", "codex", 200)
        self._write_session("claude-newest-session", "claude", 300)

        status, out, err = self._run()

        self.assertEqual((status, err), (0, ""))
        for expected in (
            "Codex static hook setup verified.",
            "Configured: 9/9",
            "Trusted: 0/9",
            f"hooks:      {self.hooks_path}",
            "executable: /bin/agent-strace",
            "Capture evidence: observed",
            "Selection: newest matching recorded session",
            "Session: codex-new-session",
            "Provider: codex",
            "Capture method: cli_hooks",
            "Evidence health: partial",
            "Observed event types: session_start 1, session_end 1, user_prompt 1, "
            "assistant_response 1",
            "Start marker: observed",
            "End marker: observed",
            "Redaction: on",
            "Capture matrix gaps (",
        ):
            self.assertIn(expected, out)
        gaps = load_capture_matrix().entry("codex")["known_gaps"]
        self.assertTrue(gaps)
        for gap in gaps:
            self.assertIn(f"  - {gap}", out)
        self.assertNotIn("claude-newest-session", out)
        self.assertNotIn("Live capture: not checked", out)

    def test_codex_session_without_model_requests_gets_a_trust_note(self):
        self._write_session("codex-no-usage-session", "codex", 100)
        status, out, _ = self._run(session="codex-no-usage")
        self.assertEqual(status, 0)
        self.assertIn(
            "Model requests: none recorded. PostModelRequest requires Codex 0.164.0 "
            "or later and must be trusted",
            out,
        )
        self.assertEqual(out.count("Settings > Hooks in the Codex app or /hooks in the CLI"), 1)

        self._write_session(
            "codex-usage-session",
            "codex",
            200,
            before_end=[
                TraceEvent(
                    EventType.LLM_RESPONSE,
                    timestamp=202.5,
                    data={"hook_event": "post_model_request", "provider": "codex"},
                ),
            ],
        )
        status, out, _ = self._run(session="codex-usage")
        self.assertEqual(status, 0)
        self.assertNotIn("Model requests: none recorded", out)
        self.assertIn("llm_response 1", out)
        self.assertNotIn("orphan_llm_response", out)

    def test_claude_session_gets_no_model_request_note(self):
        self._write_session("claude-session", "claude", 100)
        _, out, _ = self._run(cli="claude", session="claude-session")
        self.assertNotIn("Model requests:", out)

    def test_explicit_session_prefix_is_used(self):
        self._write_session("codex-selected-session", "codex", 100)
        self._write_session("codex-newer-session", "codex", 200)

        status, out, err = self._run(session="codex-selected")

        self.assertEqual((status, err), (0, ""))
        self.assertIn("Selection: requested session codex-selected", out)
        self.assertIn("Session: codex-selected-session", out)
        self.assertNotIn("Session: codex-newer-session", out)

    def test_no_matching_session_distinguishes_installed_config_from_observed_events(self):
        status, out, err = self._run()

        self.assertEqual(status, 1)
        self.assertIn("Codex static hook setup verified.", out)
        self.assertIn("Live capture verification failed:", err)
        self.assertIn("No recorded OpenAI Codex session", err)
        self.assertIn("configuration is installed", err)
        self.assertIn("Settings > Hooks in the Codex app or /hooks in the CLI", err)
        self.assertIn("Review the agent-strace commands", err)
        self.assertIn("agent-strace setup --cli codex --verify --live", err)
        self.assertIn("--session SESSION_ID", err)

    def test_stale_setup_fails_before_recorded_evidence_is_accepted(self):
        config = json.loads(self.hooks_path.read_text(encoding="utf-8"))
        config["hooks"]["Stop"][0]["hooks"][0]["command"] = (
            "agent-strace hook --provider codex stale-stop"
        )
        self.hooks_path.write_text(json.dumps(config), encoding="utf-8")
        self._write_session("codex-valid-session", "codex", 100)

        status, out, err = self._run()

        self.assertEqual(status, 1)
        self.assertEqual(out, "")
        self.assertIn("Setup verification failed:", err)
        self.assertIn("stale or unexpected agent-trace hook command", err)
        self.assertNotIn("Capture evidence: observed", err)

    def test_empty_evidence_is_an_actionable_failure(self):
        self._write_session("codex-empty-session", "codex", 100, empty=True)

        status, out, err = self._run(session="codex-empty-session")

        self.assertEqual(status, 1)
        self.assertIn("Codex static hook setup verified.", out)
        self.assertIn("contains no captured events", err)
        self.assertIn("configuration is installed", err)
        self.assertIn("no OpenAI Codex events were observed", err)

    def test_invalid_evidence_prints_health_details_and_fails(self):
        self._write_session(
            "codex-invalid-session",
            "codex",
            100,
            duplicate_start=True,
        )

        status, out, err = self._run(session="codex-invalid-session")

        self.assertEqual(status, 1)
        self.assertIn("Evidence health: invalid", out)
        self.assertIn("duplicate_session_start", out)
        self.assertIn("has invalid evidence", err)
        self.assertIn("--session SESSION_ID", err)

    def test_unreadable_evidence_fails_instead_of_falling_back(self):
        self._write_session("codex-corrupt-session", "codex", 200)
        self._write_session("codex-older-session", "codex", 100)
        events = self.trace_dir / "codex-corrupt-session" / "events.ndjson"
        events.write_text("{not-json}\n", encoding="utf-8")

        status, out, err = self._run()

        self.assertEqual(status, 1)
        self.assertIn("Codex static hook setup verified.", out)
        self.assertEqual(
            err,
            "Live capture verification failed: Newest OpenAI Codex capture candidate "
            "codex-corrupt-session could not be read: line 1 of events.ndjson is not valid "
            "JSON. Recapture the session, or select another with --session SESSION_ID.\n",
        )
        self.assertNotIn("Session: codex-older-session", out)

    def test_unreadable_requested_session_is_named_once(self):
        self._write_session("codex-corrupt-session", "codex", 100)
        events = self.trace_dir / "codex-corrupt-session" / "events.ndjson"
        with events.open("a", encoding="utf-8") as handle:
            handle.write("[]\n{\n")

        status, out, err = self._run(session="codex-corrupt-session")

        self.assertEqual(status, 1)
        self.assertIn("Codex static hook setup verified.", out)
        self.assertEqual(
            err,
            "Live capture verification failed: Session codex-corrupt-session could not be "
            "read as recorded evidence: line 5 of events.ndjson is an array, not an object; "
            "1 more line is unreadable. Recapture the session, or select another with "
            "--session SESSION_ID.\n",
        )

    def test_requested_session_with_corrupt_metadata_is_named_once(self):
        self._write_session("codex-corrupt-meta", "codex", 100)
        (self.trace_dir / "codex-corrupt-meta" / "meta.json").write_text("[]", encoding="utf-8")

        for requested in ("codex-corrupt-meta", "codex-corrupt"):
            with self.subTest(requested=requested):
                status, out, err = self._run(session=requested)

                self.assertEqual(status, 1)
                self.assertIn("Codex static hook setup verified.", out)
                self.assertEqual(
                    err,
                    "Live capture verification failed: Session codex-corrupt-meta could not be "
                    "read as recorded evidence: corrupt meta.json: metadata is not a JSON "
                    "object. Recapture the session, or select another with --session "
                    "SESSION_ID.\n",
                )

    def test_requested_prefix_of_two_sessions_names_both(self):
        self._write_session("codex-s1", "codex", 100)
        self._write_session("codex-s2", "codex", 200)

        status, out, err = self._run(session="codex-s")

        self.assertEqual(status, 1)
        self.assertIn("Codex static hook setup verified.", out)
        self.assertEqual(
            err,
            "Live capture verification failed: session ID prefix codex-s matches 2 sessions: "
            "codex-s1, codex-s2. Pass the full ID with --session SESSION_ID.\n",
        )

    def test_invalid_requested_session_is_shown_with_repr(self):
        for requested in ("..", "a/b", "a\\b", "x\x01y"):
            with self.subTest(requested=requested):
                status, out, err = self._run(session=requested)

                self.assertEqual(status, 1)
                self.assertIn("Codex static hook setup verified.", out)
                self.assertEqual(
                    err,
                    "Live capture verification failed: invalid session ID or prefix: "
                    f"{requested!r}\n",
                )

    def test_requested_session_the_store_refuses_is_not_found(self):
        for number, state in enumerate(("run1 a symlinked directory", "meta.json a symlink")):
            with self.subTest(state=state):
                self.trace_dir = self.root / f"store{number}" / "traces"
                self.trace_dir.mkdir(parents=True)
                self._write_session("run1", "codex", 100)
                make_run1_not_a_session(self.trace_dir, self.trace_dir.parent, state)

                status, out, err = self._run(session="run1")

                self.assertEqual(status, 1)
                self.assertIn("Codex static hook setup verified.", out)
                self.assertEqual(
                    err,
                    "Live capture verification failed: Session not found: run1. "
                    "Run agent-strace list, then pass --session SESSION_ID.\n",
                )

    def test_explicit_session_from_another_provider_fails(self):
        self._write_session("claude-session", "claude", 100)

        status, _, err = self._run(session="claude-session")

        self.assertEqual(status, 1)
        self.assertIn("does not match requested provider 'codex'", err)
        self.assertIn("contains 'claude' hook evidence", err)

    def test_live_verify_rejects_unsupported_provider_without_writes(self):
        gemini_home = self.root / "gemini"
        with patch.dict(os.environ, {"GEMINI_CLI_HOME": str(gemini_home)}):
            status, out, err = self._run(cli="gemini")

        self.assertEqual((status, out), (2, ""))
        self.assertIn("supports only --cli codex or --cli claude", err)
        self.assertFalse(gemini_home.exists())

    def test_live_flags_require_the_full_verify_flow(self):
        status, out, err = self._run(verify=False)
        self.assertEqual((status, out), (2, ""))
        self.assertEqual(err, "setup --live requires --verify.\n")

        status, out, err = self._run(live=False, session="codex")
        self.assertEqual((status, out), (2, ""))
        self.assertEqual(err, "setup --session requires --verify --live.\n")

    def test_parser_accepts_live_verification_options(self):
        parsed = build_parser().parse_args(
            [
                "--trace-dir",
                "synthetic-traces",
                "setup",
                "--cli",
                "codex",
                "--verify",
                "--live",
                "--session",
                "abc123",
            ]
        )
        self.assertTrue(parsed.verify)
        self.assertTrue(parsed.live)
        self.assertEqual(parsed.session, "abc123")
        self.assertEqual(parsed.trace_dir, "synthetic-traces")


if __name__ == "__main__":
    unittest.main()
