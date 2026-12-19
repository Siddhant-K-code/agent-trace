"""Tests for GitHub Copilot hooks integration."""

import argparse
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.cli import cmd_setup
from agent_trace.hooks import _read_active_session, hook_main
from agent_trace.models import EventType
from agent_trace.setup_verify import _copilot_disabled_plugins
from agent_trace.store import TraceStore


class TestCopilotHooks(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_COPILOT_SESSION_ID", None)
        os.environ.pop("AGENT_TRACE_REDACT", None)

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)
        os.environ.pop("AGENT_TRACE_COPILOT_SESSION_ID", None)

    def test_copilot_hook_main_normalizes_camel_case_payloads(self):
        start_payload = json.dumps({
            "sessionId": "copilotsession123456",
            "source": "startup",
            "model": "copilot",
        })
        with patch.object(sys, "stdin", io.StringIO(start_payload)):
            hook_main(["--provider", "copilot", "session-start"])

        session_id = _read_active_session(provider="copilot")

        prompt_payload = json.dumps({
            "sessionId": "copilotsession123456",
            "turnId": "turn_1",
            "initialPrompt": "Run the checks",
        })
        with patch.object(sys, "stdin", io.StringIO(prompt_payload)):
            hook_main(["--provider", "copilot", "user-prompt"])

        tool_payload = json.dumps({
            "sessionId": "copilotsession123456",
            "turnId": "turn_1",
            "toolUseId": "tool_1",
            "toolName": "terminal",
            "toolArgs": {"command": "pytest"},
        })
        with patch.object(sys, "stdin", io.StringIO(tool_payload)):
            hook_main(["--provider", "copilot", "pre-tool"])

        result_payload = json.dumps({
            "sessionId": "copilotsession123456",
            "toolUseId": "tool_1",
            "toolName": "terminal",
            "toolResult": {"exit_code": 0, "output": "ok"},
        })
        with patch.object(sys, "stdin", io.StringIO(result_payload)):
            hook_main(["--provider", "copilot", "post-tool"])

        stop_payload = json.dumps({
            "sessionId": "copilotsession123456",
            "stopReason": "end_turn",
            "transcriptPath": "/tmp/copilot-transcript.jsonl",
        })
        with patch.object(sys, "stdin", io.StringIO(stop_payload)):
            hook_main(["--provider", "copilot", "agentStop"])

        store = TraceStore(self.tmpdir)
        meta = store.load_meta(session_id)
        events = store.load_events(session_id)
        prompts = [event for event in events if event.event_type == EventType.USER_PROMPT]
        calls = [event for event in events if event.event_type == EventType.TOOL_CALL]
        results = [event for event in events if event.event_type == EventType.TOOL_RESULT]
        stops = [
            event for event in events
            if event.event_type == EventType.ASSISTANT_RESPONSE and event.data.get("hook_event") == "stop"
        ]

        self.assertEqual(meta.agent_name, "github-copilot")
        self.assertEqual(events[0].data["provider"], "copilot")
        self.assertEqual(prompts[0].data["prompt"], "Run the checks")
        self.assertEqual(calls[0].data["tool_name"], "terminal")
        self.assertEqual(calls[0].data["arguments"]["command"], "pytest")
        self.assertEqual(results[0].parent_id, calls[0].event_id)
        self.assertEqual(stops[0].data["stop_reason"], "end_turn")
        self.assertEqual(stops[0].data["transcript_path"], "/tmp/copilot-transcript.jsonl")

    def test_copilot_hook_main_records_official_tool_result_payloads(self):
        with patch.object(sys, "stdin", io.StringIO(json.dumps({
            "sessionId": "copilotofficial123",
            "source": "startup",
        }))):
            hook_main(["--provider", "copilot", "session-start"])

        with patch.object(sys, "stdin", io.StringIO(json.dumps({
            "sessionId": "copilotofficial123",
            "toolName": "bash",
            "toolArgs": {"command": "echo ok"},
        }))):
            hook_main(["--provider", "copilot", "pre-tool"])

        with patch.object(sys, "stdin", io.StringIO(json.dumps({
            "sessionId": "copilotofficial123",
            "toolName": "bash",
            "toolArgs": {"command": "echo ok"},
            "toolResult": {
                "resultType": "success",
                "textResultForLlm": "ok",
            },
        }))):
            hook_main(["--provider", "copilot", "post-tool"])

        session_id = _read_active_session(provider="copilot")
        events = TraceStore(self.tmpdir).load_events(session_id)
        results = [event for event in events if event.event_type == EventType.TOOL_RESULT]

        self.assertEqual(results[0].data["result"], "ok")

    def test_copilot_hook_main_records_official_failure_payload(self):
        with patch.object(sys, "stdin", io.StringIO(json.dumps({
            "sessionId": "copilotfailure123",
            "source": "startup",
        }))):
            hook_main(["--provider", "copilot", "session-start"])

        with patch.object(sys, "stdin", io.StringIO(json.dumps({
            "sessionId": "copilotfailure123",
            "toolName": "bash",
            "toolArgs": {"command": "false"},
        }))):
            hook_main(["--provider", "copilot", "pre-tool"])

        with patch.object(sys, "stdin", io.StringIO(json.dumps({
            "sessionId": "copilotfailure123",
            "toolName": "bash",
            "toolArgs": {"command": "false"},
            "error": "Command exited with status 1",
        }))):
            hook_main(["--provider", "copilot", "post-tool-failure"])

        session_id = _read_active_session(provider="copilot")
        events = TraceStore(self.tmpdir).load_events(session_id)
        errors = [event for event in events if event.event_type == EventType.ERROR]

        self.assertEqual(errors[0].data["error"], "Command exited with status 1")

    def test_copilot_tool_call_id_pairs_results_out_of_order(self):
        # Copilot CLI 1.0.107 sends toolCallId on pre, post and failure hooks.
        def send(event, payload):
            payload = {"sessionId": "copilotcallid1234", **payload}
            with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
                hook_main(["--provider", "copilot", event])

        send("session-start", {"source": "new"})
        for call_id, path in (("toolu_first", "a.txt"), ("toolu_second", "b.txt")):
            send("pre-tool", {
                "toolCallId": call_id,
                "toolName": "view",
                "toolArgs": {"path": path},
            })
        send("post-tool-failure", {
            "toolCallId": "toolu_second",
            "toolName": "view",
            "toolArgs": {"path": "b.txt"},
            "error": "Path does not exist",
        })
        send("post-tool", {
            "toolCallId": "toolu_first",
            "toolName": "view",
            "toolArgs": {"path": "a.txt"},
            "toolResult": {"resultType": "success", "textResultForLlm": "a"},
        })

        session_id = _read_active_session(provider="copilot")
        events = TraceStore(self.tmpdir).load_events(session_id)
        calls = {
            e.data["tool_use_id"]: e for e in events if e.event_type == EventType.TOOL_CALL
        }
        (error,) = [e for e in events if e.event_type == EventType.ERROR]
        (result,) = [e for e in events if e.event_type == EventType.TOOL_RESULT]

        self.assertEqual(set(calls), {"toolu_first", "toolu_second"})
        self.assertEqual(error.data["tool_use_id"], "toolu_second")
        self.assertEqual(error.parent_id, calls["toolu_second"].event_id)
        self.assertEqual(result.data["tool_use_id"], "toolu_first")
        self.assertEqual(result.parent_id, calls["toolu_first"].event_id)

    def test_copilot_resume_preserves_existing_session_metadata(self):
        session_payload = {
            "sessionId": "copilotresume1234",
            "source": "startup",
        }
        with patch.object(sys, "stdin", io.StringIO(json.dumps(session_payload))):
            hook_main(["--provider", "copilot", "session-start"])

        store = TraceStore(self.tmpdir)
        session_id = _read_active_session(provider="copilot")
        meta = store.load_meta(session_id)
        started_at = meta.started_at
        meta.ended_at = started_at + 4
        meta.total_duration_ms = 4000
        meta.tool_calls = 3
        meta.errors = 1
        store.update_meta(meta)

        session_payload["source"] = "resume"
        with patch.object(sys, "stdin", io.StringIO(json.dumps(session_payload))):
            hook_main(["--provider", "copilot", "session-start"])

        resumed = store.load_meta(session_id)
        events = store.load_events(session_id)
        starts = [event for event in events if event.event_type == EventType.SESSION_START]

        self.assertEqual(resumed.started_at, started_at)
        self.assertIsNone(resumed.ended_at)
        self.assertEqual(resumed.total_duration_ms, 4000)
        self.assertEqual(resumed.tool_calls, 3)
        self.assertEqual(resumed.errors, 1)
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[-1].data["source"], "resume")

    def _dispatch(self, event, payload):
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            hook_main(["--provider", "copilot", event])

    def test_subagent_hooks_without_session_start_create_listable_session(self):
        # Copilot CLI subagents fire prompt/tool/stop hooks under their own
        # sessionId but never fire sessionStart.
        sid = "subagent-0000-1111-2222"
        self._dispatch("userPromptSubmitted", {
            "sessionId": sid,
            "prompt": "Draft release notes for the latest tag",
        })
        self._dispatch("preToolUse", {
            "sessionId": sid,
            "toolName": "skill",
            "toolArgs": {"skill": "release-notes"},
        })
        self._dispatch("postToolUse", {
            "sessionId": sid,
            "toolName": "skill",
            "toolArgs": {"skill": "release-notes"},
            "toolResult": {"resultType": "success", "textResultForLlm": "loaded"},
        })
        self._dispatch("postToolUseFailure", {
            "sessionId": sid,
            "toolName": "bash",
            "toolArgs": {"command": "false"},
            "error": "exit 1",
        })
        self._dispatch("agentStop", {"sessionId": sid, "stopReason": "end_turn"})

        store = TraceStore(self.tmpdir)
        local_id = sid[:16]
        listed = {meta.session_id: meta for meta in store.list_sessions()}
        self.assertIn(local_id, listed)
        meta = listed[local_id]
        self.assertEqual(meta.agent_name, "github-copilot")
        self.assertEqual(meta.command, "github-copilot (no session-start)")
        self.assertEqual(meta.tool_calls, 1)
        self.assertEqual(meta.errors, 1)

        events = store.load_events(local_id)
        types = [event.event_type for event in events]
        self.assertNotIn(EventType.SESSION_START, types)
        self.assertEqual(types[0], EventType.USER_PROMPT)
        call = next(e for e in events if e.event_type == EventType.TOOL_CALL)
        result = next(e for e in events if e.event_type == EventType.TOOL_RESULT)
        self.assertEqual(result.parent_id, call.event_id)
        self.assertIsNotNone(result.duration_ms)
        self.assertIn(EventType.ASSISTANT_RESPONSE, types)

        self.assertFalse((Path(self.tmpdir) / ".active-session").exists())
        self.assertIsNone(_read_active_session(provider="copilot"))

    def test_late_session_start_replaces_implicit_metadata(self):
        sid = "latestart-0000-1111"
        self._dispatch("userPromptSubmitted", {"sessionId": sid, "prompt": "hi"})
        self._dispatch("sessionStart", {"sessionId": sid, "source": "new"})

        store = TraceStore(self.tmpdir)
        meta = store.load_meta(sid[:16])
        events = store.load_events(sid[:16])

        self.assertEqual(meta.command, "github-copilot (new)")
        self.assertEqual(
            [event.event_type for event in events],
            [EventType.USER_PROMPT, EventType.SESSION_START],
        )
        self.assertEqual(_read_active_session(provider="copilot"), sid[:16])

    def test_hooks_after_session_start_keep_existing_metadata(self):
        sid = "keepmeta-0000-1111"
        self._dispatch("sessionStart", {"sessionId": sid, "source": "startup"})
        self._dispatch("preToolUse", {
            "sessionId": sid,
            "toolName": "bash",
            "toolArgs": {"command": "true"},
        })

        meta = TraceStore(self.tmpdir).load_meta(sid[:16])
        self.assertEqual(meta.command, "github-copilot (startup)")
        self.assertEqual(meta.tool_calls, 1)


class TestHookPayloadStoreDirectory(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.process_cwd = self.root / "installed-plugin"
        self.payload_cwd = self.root / "repository"
        self.process_cwd.mkdir()
        self.payload_cwd.mkdir()
        self.original_cwd = Path.cwd()
        os.environ.pop("AGENT_TRACE_DIR", None)
        os.environ.pop("AGENT_TRACE_CLAUDE_SESSION_ID", None)
        os.environ.pop("AGENT_TRACE_COPILOT_SESSION_ID", None)
        os.chdir(self.process_cwd)

    def tearDown(self):
        os.chdir(self.original_cwd)
        os.environ.pop("AGENT_TRACE_DIR", None)
        os.environ.pop("AGENT_TRACE_CLAUDE_SESSION_ID", None)
        os.environ.pop("AGENT_TRACE_COPILOT_SESSION_ID", None)
        self.tempdir.cleanup()

    def _dispatch_start(self, provider, payload):
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            hook_main(["--provider", provider, "session-start"])

    def test_hook_main_uses_payload_cwd_for_camel_and_snake_payloads(self):
        copilot_session = "copilot-cwd-session"
        claude_session = "claude-cwd-session"

        self._dispatch_start("copilot", {
            "sessionId": copilot_session,
            "cwd": str(self.payload_cwd),
            "source": "startup",
        })
        self._dispatch_start("claude", {
            "session_id": claude_session,
            "cwd": str(self.payload_cwd),
            "source": "startup",
        })

        store = TraceStore(self.payload_cwd / ".agent-traces")
        self.assertIsNotNone(store.load_meta(copilot_session[:16]))
        self.assertIsNotNone(store.load_meta(claude_session[:16]))
        self.assertFalse((self.process_cwd / ".agent-traces").exists())

    def test_explicit_trace_dir_takes_precedence_over_payload_cwd(self):
        explicit_dir = self.root / "explicit-traces"
        os.environ["AGENT_TRACE_DIR"] = str(explicit_dir)
        session = "explicit-dir-session"

        self._dispatch_start("copilot", {
            "sessionId": session,
            "cwd": str(self.payload_cwd),
            "source": "startup",
        })

        self.assertIsNotNone(TraceStore(explicit_dir).load_meta(session[:16]))
        self.assertFalse((self.payload_cwd / ".agent-traces").exists())
        self.assertFalse((self.process_cwd / ".agent-traces").exists())

    def test_invalid_payload_cwd_falls_back_without_using_invalid_path(self):
        non_directory = self.root / "not-a-directory"
        non_directory.write_text("not a directory")
        relative_directory = self.process_cwd / "relative-directory"
        relative_directory.mkdir()
        invalid_cwds = (
            ("non-string", [str(self.payload_cwd)]),
            ("non-directory", str(non_directory)),
            ("relative", relative_directory.name),
        )

        for index, (case, cwd) in enumerate(invalid_cwds):
            session = f"invalid-cwd-{index}-session"
            with self.subTest(case=case):
                self._dispatch_start("copilot", {
                    "sessionId": session,
                    "cwd": cwd,
                    "source": "startup",
                })
                self.assertIsNotNone(
                    TraceStore(self.process_cwd / ".agent-traces").load_meta(
                        session[:16]
                    )
                )

        self.assertFalse((non_directory / ".agent-traces").exists())
        self.assertFalse((relative_directory / ".agent-traces").exists())


class TestCopilotSetup(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["COPILOT_HOME"] = self.tmpdir

    def tearDown(self):
        os.environ.pop("COPILOT_HOME", None)

    def test_setup_cli_copilot_writes_user_hooks_file(self):
        args = argparse.Namespace(
            redact=False,
            no_redact=False,
            global_config=False,
            cli="copilot",
        )

        out = io.StringIO()
        err = io.StringIO()
        with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            cmd_setup(args)

        hooks_path = Path(self.tmpdir) / "hooks" / "agent-strace.json"
        hooks = json.loads(hooks_path.read_text())
        printed_hooks = json.loads(out.getvalue())

        self.assertEqual(printed_hooks, hooks)
        self.assertEqual(hooks["version"], 1)
        self.assertIn("sessionStart", hooks["hooks"])
        self.assertIn("postToolUseFailure", hooks["hooks"])
        self.assertIn("agentStop", hooks["hooks"])
        self.assertIn("sessionEnd", hooks["hooks"])
        self.assertEqual(
            hooks["hooks"]["userPromptSubmitted"][0]["command"],
            "agent-strace hook --provider copilot user-prompt",
        )
        self.assertEqual(
            hooks["hooks"]["agentStop"][0]["command"],
            "agent-strace hook --provider copilot stop",
        )
        self.assertEqual(
            hooks["hooks"]["subagentStart"][0]["command"],
            "agent-strace hook --provider copilot subagent-start",
        )
        self.assertEqual(
            hooks["hooks"]["subagentStop"][0]["command"],
            "agent-strace hook --provider copilot subagent-stop",
        )
        self.assertIn("GitHub Copilot hooks config", err.getvalue())


REPO_ROOT = Path(__file__).resolve().parents[1]
COPILOT_PLUGIN_HOOK = {"type": "command", "command": "agent-strace hook --provider copilot session-start"}


class TestCopilotSetupWithPlugin(unittest.TestCase):
    """setup --cli copilot must not register hooks that an installed plugin already registers."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "copilot-home"
        self.home.mkdir()
        env = patch.dict(os.environ, {"COPILOT_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.user_hooks = self.home / "hooks" / "agent-strace.json"

    def _install_plugin(self, marketplace="agent-trace", name="agent-strace", source=REPO_ROOT):
        plugin = self.home / "installed-plugins" / marketplace / name
        plugin.mkdir(parents=True)
        for relative in ("plugin.json", "hooks.json"):
            (plugin / relative).write_text((source / relative).read_text(encoding="utf-8"))
        return plugin

    def _setup(self, cli="copilot", redact=False, no_redact=False):
        args = argparse.Namespace(redact=redact, no_redact=no_redact, global_config=False, cli=cli)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            status = cmd_setup(args)
        return status, out.getvalue(), err.getvalue()

    def test_blank_copilot_home_never_overwrites_workspace_hooks(self):
        workspace = self.home / "workspace"
        hooks = workspace / "hooks" / "agent-strace.json"
        hooks.parent.mkdir(parents=True)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(workspace)
        for index, value in enumerate(("", "   ")):
            home = self.home / f"user-{index}"
            env = {"HOME": str(home), "USERPROFILE": str(home), "COPILOT_HOME": value}
            with self.subTest(value=value), patch.dict(os.environ, env):
                hooks.write_bytes(b'{"project":true}\n')
                status, out, _ = self._setup()
                self.assertIn(status, (0, None))
                self.assertEqual(hooks.read_bytes(), b'{"project":true}\n')
                user_hooks = home / ".copilot" / "hooks" / "agent-strace.json"
                self.assertEqual(json.loads(user_hooks.read_text()), json.loads(out))

    def test_nonblank_copilot_home_preserves_spaces_in_the_directory_name(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.home)
        sibling = Path("custom") / "hooks" / "agent-strace.json"
        sibling.parent.mkdir(parents=True)
        sibling.write_bytes(b'{"existing":true}\n')
        with patch.dict(os.environ, {"COPILOT_HOME": " custom"}):
            status, out, _ = self._setup()
        self.assertIn(status, (0, None))
        self.assertEqual(sibling.read_bytes(), b'{"existing":true}\n')
        configured = Path(" custom") / "hooks" / "agent-strace.json"
        self.assertEqual(json.loads(configured.read_text()), json.loads(out))

    def test_installed_plugin_skips_user_hooks(self):
        plugin = self._install_plugin()
        status, out, err = self._setup()
        self.assertIn(status, (0, None))
        self.assertFalse(self.user_hooks.exists())
        self.assertEqual(out, "")
        self.assertIn(f"agent-trace Copilot CLI plugin at {plugin}", err)
        self.assertIn(f"Did not write {self.user_hooks}", err)
        self.assertIn("copilot plugin uninstall agent-strace", err)
        self.assertNotIn("Wrote GitHub Copilot hooks config", err)

    def test_installed_plugin_says_it_skips_a_redaction_flag(self):
        self._install_plugin()
        dirs = {name: Path(tempfile.mkdtemp()) for name in ("codex", "cursor", "gemini")}
        for path in dirs.values():
            self.addCleanup(shutil.rmtree, path, True)
        env = patch.dict(os.environ, {
            "CODEX_HOME": str(dirs["codex"]),
            "CURSOR_CONFIG_DIR": str(dirs["cursor"]),
            "GEMINI_CLI_HOME": str(dirs["gemini"]),
        })
        env.start()
        self.addCleanup(env.stop)
        for cli in ("copilot", "all"):
            for flag in ("--redact", "--no-redact", None):
                with self.subTest(cli=cli, flag=flag):
                    status, _, err = self._setup(
                        cli=cli, redact=flag == "--redact", no_redact=flag == "--no-redact"
                    )
                    note = (
                        f"Did not apply {flag} to Copilot CLI. The plugin hooks use the "
                        "default, which redacts secrets.\n"
                        if flag else ""
                    )
                    rerun = "agent-strace setup --cli copilot" + (f" {flag}" if flag else "")
                    self.assertIn(status, (0, None))
                    self.assertFalse(self.user_hooks.exists())
                    self.assertIn(
                        f"Did not write {self.user_hooks}: Copilot CLI would run both and "
                        f"record every event twice.\n{note}To use user-level hooks instead, "
                        "run `copilot plugin uninstall agent-strace`, "
                        f"then run `{rerun}` again.\n",
                        err,
                    )
                    self.assertEqual(err.count("Did not apply"), 1 if flag else 0)

    def test_installed_plugin_flags_existing_user_hooks(self):
        self._install_plugin()
        self.user_hooks.parent.mkdir()
        self.user_hooks.write_text("{}")
        _, _, err = self._setup()
        self.assertIn(f"{self.user_hooks} already exists and duplicates the plugin hooks", err)
        self.assertTrue(self.user_hooks.exists(), "setup must not delete user files")

    def test_agent_plugins_layout_is_detected(self):
        source = REPO_ROOT / "plugins" / "agent-strace"
        plugin = self.home / "installed-plugins" / "_direct" / "agent-strace"
        (plugin / "com.github.copilot" / "hooks").mkdir(parents=True)
        (plugin / "plugin.json").write_text((source / "plugin.json").read_text(encoding="utf-8"))
        (plugin / "com.github.copilot" / "hooks" / "hooks.json").write_text(
            (source / "com.github.copilot" / "hooks" / "hooks.json").read_text(encoding="utf-8")
        )
        _, _, err = self._setup()
        self.assertFalse(self.user_hooks.exists())
        self.assertIn(str(plugin), err)

    def test_disabled_plugin_still_writes_user_hooks(self):
        for settings, config in (
            ({"enabledPlugins": {"agent-strace@agent-trace": False}}, None),
            (None, "// comment\n" + json.dumps({"installedPlugins": [
                {"name": "agent-strace", "marketplace": "agent-trace", "enabled": False},
            ]})),
        ):
            with self.subTest(settings=settings, config=config):
                plugin = self._install_plugin()
                (self.home / "settings.json").write_text(json.dumps(settings or {}))
                (self.home / "config.json").write_text(config or "{}")
                _, out, err = self._setup()
                self.assertTrue(self.user_hooks.exists())
                self.assertIn("Wrote GitHub Copilot hooks config", err)
                self.assertEqual(json.loads(out)["hooks"]["sessionStart"][0]["command"],
                                 COPILOT_PLUGIN_HOOK["command"])
                self.user_hooks.unlink()
                shutil.rmtree(plugin.parent.parent)

    def test_disabled_plugin_is_found_next_to_a_raw_line_separator(self):
        # JSON.stringify leaves U+2028 raw inside a string.
        disabled = {"name": "agent-strace", "marketplace": "agent-trace", "enabled": False}
        for settings, config in (
            ({"note": "a\u2028b", "enabledPlugins": {"agent-strace@agent-trace": False}}, {}),
            ({}, {"note": "a\u2028b", "installedPlugins": [disabled]}),
        ):
            with self.subTest(settings=settings, config=config):
                for name, data in (("settings.json", settings), ("config.json", config)):
                    (self.home / name).write_text(
                        json.dumps(data, ensure_ascii=False), encoding="utf-8"
                    )
                self.assertEqual(
                    _copilot_disabled_plugins(self.home)[0], {"agent-strace@agent-trace"}
                )

    def test_unrelated_plugin_does_not_block_setup(self):
        plugin = self.home / "installed-plugins" / "other" / "linter"
        plugin.mkdir(parents=True)
        (plugin / "hooks.json").write_text(json.dumps({"version": 1, "hooks": {"preToolUse": [
            {"type": "command", "command": "lint-hook"}
        ]}}))
        self._setup()
        self.assertTrue(self.user_hooks.exists())

    def test_cli_all_skips_only_copilot(self):
        self._install_plugin()
        dirs = {name: Path(tempfile.mkdtemp()) for name in ("codex", "cursor", "gemini")}
        for path in dirs.values():
            self.addCleanup(shutil.rmtree, path, True)
        with patch.dict(os.environ, {
            "CODEX_HOME": str(dirs["codex"]),
            "CURSOR_CONFIG_DIR": str(dirs["cursor"]),
            "GEMINI_CLI_HOME": str(dirs["gemini"]),
        }):
            _, out, err = self._setup(cli="all")
        self.assertTrue((dirs["codex"] / "hooks.json").exists())
        self.assertTrue((dirs["cursor"] / "hooks.json").exists())
        self.assertFalse(self.user_hooks.exists())
        self.assertIn("Did not write", err)
        self.assertIn("agent-strace hook --provider codex", out)


class TestCopilotConversationId(unittest.TestCase):
    """Copilot CLI's sessionId is its gen_ai.conversation.id."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_TRACE_COPILOT_SESSION_ID", None)
        os.environ.pop("AGENT_TRACE_REDACT", None)
        self.store = TraceStore(tmp.name)

    def _dispatch(self, event, payload):
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            hook_main(["--provider", "copilot", event])

    def test_session_start_stores_camel_case_session_id(self):
        sid = "8d6f3a52-41c7-4b0e-a9d2-7e1f0c3b5a64"
        self._dispatch("sessionStart", {"sessionId": sid, "source": "new"})
        meta = self.store.load_meta(sid[:16])
        self.assertEqual(meta.conversation_id, sid)

    def test_subagent_without_session_start_stores_session_id(self):
        sid = "subagent-0000-1111-2222"
        self._dispatch("userPromptSubmitted", {"sessionId": sid, "prompt": "go"})
        meta = self.store.load_meta(sid[:16])
        self.assertEqual(meta.command, "github-copilot (no session-start)")
        self.assertEqual(meta.conversation_id, sid)


if __name__ == "__main__":
    unittest.main()
