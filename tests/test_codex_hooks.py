"""Tests for OpenAI Codex hooks integration."""

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace import __version__
from agent_trace.cli import _codex_config_dir, _codex_hooks_config, cmd_setup
from agent_trace.compaction import build_checkpoint_markdown
from agent_trace.health import assess_session, load_capture_matrix
from agent_trace.hooks import (
    _PROVIDER_ENV,
    _read_active_session,
    _read_pending_calls,
    handle_post_tool,
    handle_pre_tool,
    handle_session_start,
    handle_stop,
    handle_user_prompt,
    hook_main,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.otlp import session_to_otlp, session_to_otlp_genai
from agent_trace.store import TraceStore
from agent_trace.timeline import build_timeline, format_timeline
from agent_trace.validation import validate_trace_directory


def _otlp_spans(payload):
    return payload["resourceSpans"][0]["scopeSpans"][0]["spans"]


def _otlp_attrs(span):
    return {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}


class TestCodexHooks(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_CODEX_SESSION_ID", None)
        os.environ.pop("AGENT_TRACE_REDACT", None)

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)
        os.environ.pop("AGENT_TRACE_CODEX_SESSION_ID", None)

    def test_session_start_creates_codex_session(self):
        handle_session_start({
            "session_id": "codexsession123456789",
            "source": "startup",
            "model": "gpt-5-codex",
            "cwd": "/work/repo",
            "permission_mode": "default",
        }, provider="codex")

        session_id = _read_active_session(provider="codex")
        store = TraceStore(self.tmpdir)
        meta = store.load_meta(session_id)
        events = store.load_events(session_id)

        self.assertEqual(meta.agent_name, "openai-codex")
        self.assertIn("openai-codex", meta.command)
        self.assertEqual(events[0].event_type, EventType.SESSION_START)
        self.assertEqual(events[0].data["mode"], "openai-codex-hooks")
        self.assertEqual(events[0].data["provider"], "codex")
        self.assertEqual(events[0].data["cwd"], "/work/repo")

    def test_codex_tool_call_and_result_are_linked_by_tool_use_id(self):
        handle_session_start({"session_id": "codextool1234567", "source": "startup"}, provider="codex")
        session_id = _read_active_session(provider="codex")

        handle_pre_tool({
            "session_id": "codextool1234567",
            "tool_name": "Bash",
            "tool_use_id": "call_1",
            "tool_input": {"command": "pytest tests/"},
            "turn_id": "turn_1",
        }, provider="codex")
        handle_post_tool({
            "session_id": "codextool1234567",
            "tool_name": "Bash",
            "tool_use_id": "call_1",
            "tool_response": {"exit_code": 0, "output": "ok"},
        }, provider="codex")

        store = TraceStore(self.tmpdir)
        events = store.load_events(session_id)
        calls = [e for e in events if e.event_type == EventType.TOOL_CALL]
        results = [e for e in events if e.event_type == EventType.TOOL_RESULT]

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].data["tool_use_id"], "call_1")
        self.assertEqual(calls[0].data["turn_id"], "turn_1")
        self.assertEqual(results[0].parent_id, calls[0].event_id)
        self.assertIn("exit_code", results[0].data["result"])

    def test_codex_user_prompt_and_stop_payloads(self):
        handle_session_start({"session_id": "codexprompt12345", "source": "startup"}, provider="codex")
        session_id = _read_active_session(provider="codex")

        handle_user_prompt({
            "session_id": "codexprompt12345",
            "prompt": "Fix the flaky test",
            "turn_id": "turn_2",
        }, provider="codex")
        handle_stop({
            "session_id": "codexprompt12345",
            "last_assistant_message": "Fixed the flaky test.",
            "turn_id": "turn_2",
        }, provider="codex")

        store = TraceStore(self.tmpdir)
        events = store.load_events(session_id)

        prompts = [e for e in events if e.event_type == EventType.USER_PROMPT]
        responses = [e for e in events if e.event_type == EventType.ASSISTANT_RESPONSE]
        self.assertEqual(prompts[0].data["prompt"], "Fix the flaky test")
        self.assertEqual(prompts[0].data["turn_id"], "turn_2")
        self.assertIn("Fixed", responses[0].data["text"])

    def test_codex_nonzero_tool_response_records_error(self):
        handle_session_start({"session_id": "codexfail1234567", "source": "startup"}, provider="codex")
        session_id = _read_active_session(provider="codex")

        handle_pre_tool({
            "session_id": "codexfail1234567",
            "tool_name": "Bash",
            "tool_use_id": "call_fail",
            "tool_input": {"command": "false"},
        }, provider="codex")
        handle_post_tool({
            "session_id": "codexfail1234567",
            "tool_name": "Bash",
            "tool_use_id": "call_fail",
            "tool_response": {"exit_code": 1, "output": "failed"},
        }, provider="codex")

        store = TraceStore(self.tmpdir)
        events = store.load_events(session_id)
        errors = [e for e in events if e.event_type == EventType.ERROR]
        meta = store.load_meta(session_id)

        self.assertEqual(len(errors), 1)
        self.assertIn("failed", errors[0].data["error"])
        self.assertEqual(meta.errors, 1)

    def test_hook_main_accepts_codex_provider(self):
        payload = json.dumps({
            "session_id": "codexmain1234567",
            "source": "startup",
            "model": "gpt-5-codex",
        })
        with patch.object(sys, "stdin", io.StringIO(payload)):
            hook_main(["--provider", "codex", "session-start"])

        store = TraceStore(self.tmpdir)
        meta = store.load_meta("codexmain1234567")
        self.assertEqual(meta.agent_name, "openai-codex")

    def test_hook_main_requires_event_after_provider(self):
        err = io.StringIO()
        with patch.object(sys, "stderr", err):
            with self.assertRaises(SystemExit) as raised:
                hook_main(["--provider", "codex"])

        self.assertEqual(raised.exception.code, 1)
        self.assertIn("Usage:", err.getvalue())


class TestCodexSetup(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.gemini_dir = tempfile.mkdtemp()
        self.cursor_dir = tempfile.mkdtemp()
        self.copilot_home = tempfile.mkdtemp()
        env = patch.dict(os.environ, {
            "CODEX_HOME": self.tmpdir,
            "GEMINI_CLI_HOME": self.gemini_dir,
            "CURSOR_CONFIG_DIR": self.cursor_dir,
            "COPILOT_HOME": self.copilot_home,
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CODEX_CONFIG_DIR", None)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        os.environ.pop("GEMINI_CONFIG_DIR", None)

    def test_setup_cli_codex_outputs_hooks_json(self):
        args = argparse.Namespace(
            redact=False,
            no_redact=False,
            global_config=False,
            cli="codex",
        )

        out = io.StringIO()
        err = io.StringIO()
        with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            cmd_setup(args)

        config = json.loads(out.getvalue())
        written_config = json.loads((Path(self.tmpdir) / "hooks.json").read_text())
        err_text = err.getvalue()
        self.assertEqual(written_config, config)
        self.assertFalse((Path(self.tmpdir) / "hooks.json.agent-strace.bak").exists())
        self.assertIn("No existing OpenAI Codex hooks config to back up", err_text)
        self.assertIn("Wrote OpenAI Codex hooks config", err_text)
        self.assertIn(str(Path(self.tmpdir) / "hooks.json"), err_text)
        self.assertIn("Codex hook checklist", err_text)
        self.assertIn("Settings > Hooks in the Codex app or /hooks in the CLI", err_text)
        self.assertIn("Review the agent-strace commands and enable only the hooks you trust", err_text)
        self.assertIn("codex exec skips untrusted hooks without a warning", err_text)
        self.assertIn("Run a harmless prompt in a new session", err_text)
        self.assertIn("agent-strace setup --cli codex --verify --live", err_text)
        self.assertIn("the reported session is the one you just finished", err_text)
        self.assertIn(str(Path(self.tmpdir) / "hooks" / "hooks.json"), err_text)
        self.assertIn("[features].hooks = false", err_text)
        self.assertIn("SessionStart", config["hooks"])
        self.assertEqual(
            config["hooks"]["PreToolUse"][0]["hooks"][0]["command"],
            "agent-strace hook --provider codex pre-tool",
        )
        self.assertEqual(
            config["hooks"]["PostToolUse"][0]["hooks"][0]["command"],
            "agent-strace hook --provider codex post-tool",
        )

    def test_setup_cli_codex_checklist_respects_codex_home(self):
        with tempfile.TemporaryDirectory() as home:
            args = argparse.Namespace(
                redact=False, no_redact=False, global_config=False, cli="codex"
            )
            out = io.StringIO()
            err = io.StringIO()
            with patch.dict(os.environ, {"CODEX_CONFIG_DIR": "", "CODEX_HOME": home}):
                with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
                    cmd_setup(args)
            text = err.getvalue()
            hooks_path = Path(home) / "hooks.json"
            self.assertTrue(hooks_path.exists())
            self.assertIn(f"Codex reads {hooks_path}", text)
            self.assertIn(str(Path(home) / "hooks" / "hooks.json"), text)
            self.assertIn(str(Path(home) / "config.toml"), text)
            self.assertNotIn("~/.codex", text)

    def test_setup_cli_codex_backs_up_existing_file_bytes(self):
        hooks_path = Path(self.tmpdir) / "hooks.json"
        backup_path = Path(self.tmpdir) / "hooks.json.agent-strace.bak"
        original_bytes = b'{"custom": "hooks"}\r\n\xff'
        hooks_path.write_bytes(original_bytes)
        args = argparse.Namespace(
            redact=False,
            no_redact=False,
            global_config=False,
            cli="codex",
        )

        err = io.StringIO()
        with patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", err):
            cmd_setup(args)

        self.assertEqual(backup_path.read_bytes(), original_bytes)
        self.assertIn(
            f"Backed up existing OpenAI Codex hooks config: {backup_path}",
            err.getvalue(),
        )
        self.assertIn(f"cp {backup_path} {hooks_path}", err.getvalue())

    def test_setup_cli_codex_without_existing_file_does_not_create_backup(self):
        hooks_path = Path(self.tmpdir) / "hooks.json"
        backup_path = Path(self.tmpdir) / "hooks.json.agent-strace.bak"
        args = argparse.Namespace(
            redact=False,
            no_redact=False,
            global_config=False,
            cli="codex",
        )

        err = io.StringIO()
        with patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", err):
            cmd_setup(args)

        self.assertTrue(hooks_path.exists())
        self.assertFalse(backup_path.exists())
        self.assertNotIn("run cp ", err.getvalue())
        self.assertNotIn(str(backup_path), err.getvalue())
        self.assertIn(
            f"No existing OpenAI Codex hooks config to back up at {hooks_path}",
            err.getvalue(),
        )

    def test_repeated_setup_preserves_original_codex_backup(self):
        hooks_path = Path(self.tmpdir) / "hooks.json"
        backup_path = Path(self.tmpdir) / "hooks.json.agent-strace.bak"
        original_bytes = b'{"original": true}\n'
        hooks_path.write_bytes(original_bytes)
        args = argparse.Namespace(
            redact=False,
            no_redact=False,
            global_config=False,
            cli="codex",
        )

        with patch.object(sys, "stdout", io.StringIO()), patch.object(
            sys, "stderr", io.StringIO()
        ):
            cmd_setup(args)
        hooks_path.write_bytes(b'{"changed_after_first_setup": true}\n')

        err = io.StringIO()
        with patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", err):
            cmd_setup(args)

        self.assertEqual(backup_path.read_bytes(), original_bytes)
        self.assertIn(f"cp {backup_path} {hooks_path}", err.getvalue())
        self.assertIn(
            f"Preserved existing OpenAI Codex hooks backup (not overwritten): {backup_path}",
            err.getvalue(),
        )

    def _setup_stderr(self):
        args = argparse.Namespace(
            redact=False, no_redact=False, global_config=False, cli="codex"
        )
        err = io.StringIO()
        with patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", err):
            cmd_setup(args)
        return err.getvalue()

    def test_setup_names_hooks_that_need_trusting_after_an_upgrade(self):
        hooks_path = Path(self.tmpdir) / "hooks.json"
        previous = _codex_hooks_config(
            argparse.Namespace(redact=False, no_redact=False, global_config=False)
        )
        del previous["hooks"]["PostModelRequest"]
        hooks_path.write_text(json.dumps(previous))

        text = self._setup_stderr()
        self.assertIn("New or changed hooks to review: PostModelRequest.", text)
        self.assertIn("Settings > Hooks in the Codex app or /hooks in the CLI", text)
        self.assertIn("codex exec skips untrusted hooks without a warning", text)

        text = self._setup_stderr()
        self.assertNotIn("New or changed hooks to review", text)
        self.assertIn("agent-trace hooks are unchanged since the previous hooks.json", text)
        self.assertIn("Hooks you already trusted stay trusted", text)
        self.assertIn("Settings > Hooks in the Codex app or /hooks in the CLI", text)

    def test_setup_names_every_hook_whose_command_changed(self):
        hooks_path = Path(self.tmpdir) / "hooks.json"
        hooks_path.write_text(json.dumps(_codex_hooks_config(
            argparse.Namespace(redact=True, no_redact=False, global_config=False)
        )))
        text = self._setup_stderr()
        self.assertIn(
            "New or changed hooks to review: SessionStart, UserPromptSubmit, PreToolUse, "
            "PostToolUse, Stop, SubagentStart, SubagentStop, SessionEnd, PostModelRequest.",
            text,
        )

    def test_setup_without_a_previous_config_lists_no_changed_hooks(self):
        text = self._setup_stderr()
        self.assertNotIn("New or changed hooks to review", text)
        self.assertNotIn("unchanged since the previous hooks.json", text)
        self.assertIn("codex exec skips untrusted hooks", text)

    def test_setup_over_an_unreadable_config_names_every_hook(self):
        (Path(self.tmpdir) / "hooks.json").write_text("{garbage")
        text = self._setup_stderr()
        self.assertIn("New or changed hooks to review: SessionStart,", text)
        self.assertIn("PostModelRequest.", text)

    def test_setup_cli_all_outputs_claude_and_codex_sections(self):
        args = argparse.Namespace(
            redact=False,
            no_redact=False,
            global_config=False,
            cli="all",
        )

        out = io.StringIO()
        err = io.StringIO()
        with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            cmd_setup(args)

        text = out.getvalue()
        self.assertIn("agent-strace hook user-prompt", text)
        self.assertIn("agent-strace hook --provider codex user-prompt", text)
        self.assertTrue((Path(self.tmpdir) / "hooks.json").exists())
        self.assertTrue((Path(self.copilot_home) / "hooks" / "agent-strace.json").exists())
        self.assertIn("~/.claude/settings.json", err.getvalue())
        self.assertIn(str(Path(self.tmpdir) / "hooks.json"), err.getvalue())
        self.assertIn("GitHub Copilot hooks config", err.getvalue())
        self.assertIn("Codex hook checklist", err.getvalue())


class TestCodexHomeResolution(unittest.TestCase):
    """Setup and --verify use the directory Codex reads: CODEX_HOME, else ~/.codex."""

    _ARGS = {"redact": False, "no_redact": False, "global_config": False}
    _BAD_HOME = (
        "CODEX_HOME is set to {}, which is not an existing directory. Codex rejects "
        "that value. Point CODEX_HOME at an existing directory or unset it.\n"
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.default_dir = self.home / ".codex"
        self.codex_home = self.root / "codex-home"
        self.legacy_dir = self.root / "legacy"
        self.other_dirs = [self.root / name for name in ("gemini", "cursor", "copilot")]
        for path in (self.home, self.codex_home, self.legacy_dir, *self.other_dirs):
            path.mkdir()
        env = patch.dict(os.environ, {
            "HOME": str(self.home),
            "GEMINI_CLI_HOME": str(self.other_dirs[0]),
            "CURSOR_CONFIG_DIR": str(self.other_dirs[1]),
            "COPILOT_HOME": str(self.other_dirs[2]),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CODEX_HOME", None)
        os.environ.pop("CODEX_CONFIG_DIR", None)
        os.environ.pop("GEMINI_CONFIG_DIR", None)

    def _run(self, env, cli="codex", verify=False):
        args = argparse.Namespace(cli=cli, verify=verify, **self._ARGS)
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env), patch.object(sys, "stdout", out), patch.object(
            sys, "stderr", err
        ):
            status = cmd_setup(args)
        return status, out.getvalue(), err.getvalue()

    def _verify(self, env):
        probe = subprocess.CompletedProcess(
            args=["/bin/agent-strace", "--version"],
            returncode=0,
            stdout=f"agent-strace {__version__}\n",
            stderr="",
        )
        with patch(
            "agent_trace.setup_verify.shutil.which", return_value="/bin/agent-strace"
        ), patch("agent_trace.setup_verify.subprocess.run", return_value=probe):
            return self._run(env, verify=True)

    def _hooks_json(self):
        return json.dumps(_codex_hooks_config(argparse.Namespace(**self._ARGS)))

    def test_resolution_matches_codex(self):
        legacy, codex_home = str(self.legacy_dir), str(self.codex_home)
        cases = [
            ({}, self.default_dir),
            ({"CODEX_HOME": ""}, self.default_dir),
            ({"CODEX_HOME": codex_home}, self.codex_home),
            ({"CODEX_CONFIG_DIR": legacy}, self.default_dir),
            ({"CODEX_CONFIG_DIR": legacy, "CODEX_HOME": ""}, self.default_dir),
            ({"CODEX_CONFIG_DIR": legacy, "CODEX_HOME": codex_home}, self.codex_home),
            ({"CODEX_HOME": "~/codex"}, Path("~/codex")),  # Codex does not expand "~".
        ]
        for env, expected in cases:
            with self.subTest(env=env), patch.dict(os.environ, env):
                self.assertEqual(_codex_config_dir(), expected)

    def test_setup_ignores_codex_config_dir_set_alone(self):
        status, out, err = self._run({"CODEX_CONFIG_DIR": str(self.legacy_dir)})

        self.assertIsNone(status)
        written = json.loads((self.default_dir / "hooks.json").read_text())
        self.assertEqual(written, json.loads(out))
        self.assertEqual(list(self.legacy_dir.iterdir()), [])
        self.assertEqual(err.count("CODEX_CONFIG_DIR"), 1)
        self.assertIn(
            f"Note: ignoring CODEX_CONFIG_DIR={self.legacy_dir}. Codex does not read it",
            err,
        )
        self.assertIn(
            f"may have written {self.legacy_dir / 'hooks.json'}, which Codex does not load",
            err,
        )
        self.assertIn(f"Codex reads {self.default_dir / 'hooks.json'}", err)

    def test_setup_prefers_codex_home_when_both_are_set(self):
        status, _, err = self._run({
            "CODEX_CONFIG_DIR": str(self.legacy_dir),
            "CODEX_HOME": str(self.codex_home),
        })

        self.assertIsNone(status)
        self.assertTrue((self.codex_home / "hooks.json").is_file())
        self.assertEqual(list(self.legacy_dir.iterdir()), [])
        self.assertFalse(self.default_dir.exists())
        self.assertEqual(err.count("Note: ignoring CODEX_CONFIG_DIR"), 1)
        self.assertIn(
            f"Wrote OpenAI Codex hooks config: {self.codex_home / 'hooks.json'}", err
        )
        self.assertIn(f"In {self.codex_home / 'config.toml'}", err)

    def test_empty_codex_home_uses_and_creates_default_dir(self):
        self.assertFalse(self.default_dir.exists())

        status, _, err = self._run({"CODEX_HOME": ""})

        self.assertIsNone(status)
        self.assertTrue((self.default_dir / "hooks.json").is_file())
        self.assertIn(
            f"Wrote OpenAI Codex hooks config: {self.default_dir / 'hooks.json'}", err
        )
        self.assertNotIn("CODEX_CONFIG_DIR", err)

    def test_no_note_when_codex_config_dir_is_the_codex_dir(self):
        for env in (
            {"CODEX_CONFIG_DIR": f"{self.codex_home}/", "CODEX_HOME": str(self.codex_home)},
            {"CODEX_CONFIG_DIR": "~/.codex"},
        ):
            with self.subTest(env=env):
                status, _, err = self._run(env)
                self.assertIsNone(status)
                self.assertNotIn("CODEX_CONFIG_DIR", err)

    def test_setup_rejects_codex_home_that_is_not_a_directory_without_writing(self):
        missing = self.root / "missing"
        not_a_dir = self.root / "file"
        not_a_dir.write_text("x")
        for value in (missing, not_a_dir):
            for cli in ("codex", "all"):
                with self.subTest(value=value.name, cli=cli):
                    status, out, err = self._run({"CODEX_HOME": str(value)}, cli=cli)

                    self.assertEqual(status, 1)
                    self.assertEqual(out, "")
                    self.assertEqual(err, "Setup failed: " + self._BAD_HOME.format(value))
                    self.assertFalse(missing.exists())
                    self.assertEqual(not_a_dir.read_text(), "x")
                    self.assertFalse(self.default_dir.exists())
                    for path in self.other_dirs:
                        self.assertEqual(list(path.iterdir()), [])

    def test_verify_checks_codex_home_not_codex_config_dir(self):
        # Older versions verified this file although Codex never loads it.
        (self.legacy_dir / "hooks.json").write_text(self._hooks_json())

        status, out, err = self._verify({"CODEX_CONFIG_DIR": str(self.legacy_dir)})

        self.assertEqual(status, 1)
        self.assertEqual(out, "")
        self.assertIn(f"Missing Codex hooks config: {self.default_dir / 'hooks.json'}", err)
        self.assertEqual(err.count("Note: ignoring CODEX_CONFIG_DIR"), 1)
        self.assertFalse(self.default_dir.exists())

        (self.codex_home / "hooks.json").write_text(self._hooks_json())
        status, out, err = self._verify({
            "CODEX_CONFIG_DIR": str(self.legacy_dir),
            "CODEX_HOME": str(self.codex_home),
        })

        self.assertEqual(status, 0)
        self.assertIn(f"hooks:      {self.codex_home / 'hooks.json'}\n", out)
        self.assertIn("Configured: 9/9 events", out)
        self.assertIn(f"config:     {self.codex_home / 'config.toml'} (", out)
        self.assertEqual(err.count("Note: ignoring CODEX_CONFIG_DIR"), 1)

    def test_verify_rejects_codex_home_that_is_not_a_directory(self):
        missing = self.root / "missing"

        status, out, err = self._verify({"CODEX_HOME": str(missing)})

        self.assertEqual(status, 1)
        self.assertEqual(out, "")
        self.assertEqual(err, "Setup verification failed: " + self._BAD_HOME.format(missing))
        self.assertFalse(missing.exists())


class TestCodexSessionEndAndSubagentHooks(unittest.TestCase):
    """SessionEnd, SubagentStart and SubagentStop as Codex 0.163.0-alpha.11 sends them."""

    PARENT = "d0000101-0000-4000-8000-000000000101"
    AGENT = "d0000102-0000-4000-8000-000000000102"
    CHILD_TURN = "d0000103-0000-4000-8000-000000000103"
    CWD = "/workspace/project"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / ".agent-traces"
        env = patch.dict(
            os.environ, {"AGENT_TRACE_DIR": str(self.root), "DO_NOT_TRACK": "1"}, clear=False
        )
        env.start()
        self.addCleanup(env.stop)
        for name in (*_PROVIDER_ENV.values(), "AGENT_TRACE_REDACT"):
            os.environ.pop(name, None)

    def dispatch(self, event, *, expect_stderr="", user_scope=False, **payload):
        payload = {
            "session_id": self.PARENT,
            "cwd": self.CWD,
            "hook_event_name": event,
            **payload,
        }
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), patch.object(
            sys, "stderr", err
        ):
            scope = ["--scope", "user"] if user_scope else []
            hook_main(["--provider", "codex", *scope, event])
        self.assertEqual(err.getvalue(), expect_stderr, event)

    def start(self, source="startup"):
        self.dispatch("SessionStart", source=source, model="synthetic-model")

    def subagent(self, event, **extra):
        self.dispatch(
            event,
            agent_id=self.AGENT,
            agent_type="default",
            turn_id=self.CHILD_TURN,
            model="synthetic-model",
            permission_mode="bypassPermissions",
            transcript_path="/codex-home/sessions/rollout-child.jsonl",
            **extra,
        )

    def end(self):
        self.dispatch(
            "SessionEnd",
            reason="other",
            transcript_path="/codex-home/sessions/rollout-parent.jsonl",
        )

    def store(self):
        return TraceStore(str(self.root))

    def events(self, event_type=None):
        events = self.store().load_events(self.PARENT[:16])
        if event_type is None:
            return events
        return [e for e in events if e.event_type == event_type]

    def health(self):
        store = self.store()
        session_id = self.PARENT[:16]
        return assess_session(
            store,
            session_id,
            store.load_meta(session_id),
            store.load_events(session_id),
            load_capture_matrix(),
        )

    def test_setup_registers_session_end_and_subagent_hooks(self):
        hooks = _codex_hooks_config(
            argparse.Namespace(redact=False, no_redact=False, global_config=False)
        )["hooks"]
        self.assertEqual(
            list(hooks),
            [
                "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop",
                "SubagentStart", "SubagentStop", "SessionEnd", "PostModelRequest",
            ],
        )
        for event, subcommand in (
            ("SubagentStart", "subagent-start"),
            ("SubagentStop", "subagent-stop"),
            ("SessionEnd", "session-end"),
            ("PostModelRequest", "post-model-request"),
        ):
            with self.subTest(event=event):
                (group,) = hooks[event]
                self.assertNotIn("matcher", group)
                (handler,) = group["hooks"]
                self.assertEqual(handler["type"], "command")
                self.assertEqual(
                    handler["command"], f"agent-strace hook --provider codex {subcommand}"
                )
        self.assertEqual(hooks["SessionEnd"][0]["hooks"][0]["timeout"], 3)
        self.assertNotIn("timeout", hooks["SubagentStart"][0]["hooks"][0])
        # Observation-only: registered synchronously so the last request of a
        # codex exec run is not lost when async hooks are aborted at shutdown.
        self.assertNotIn("async", hooks["PostModelRequest"][0]["hooks"][0])
        self.assertNotIn("PreModelRequest", hooks)

    def test_subagent_hooks_are_recorded_in_the_parent_trace(self):
        self.start()
        self.subagent("SubagentStart")
        self.subagent(
            "SubagentStop",
            agent_transcript_path="/codex-home/sessions/rollout-child.jsonl",
            last_assistant_message="Synthetic subagent answer.",
            stop_hook_active=False,
        )

        (start,) = self.events(EventType.SUBAGENT_START)
        (stop,) = self.events(EventType.SUBAGENT_STOP)
        for event in (start, stop):
            self.assertEqual(event.data["agent_id"], self.AGENT)
            self.assertEqual(event.data["agent_type"], "default")
            self.assertEqual(event.data["turn_id"], self.CHILD_TURN)
            self.assertEqual(event.data["provider"], "codex")
            self.assertNotIn("child_session_id", event.data)
            self.assertNotIn("child_link", event.data)
            self.assertEqual(event.parent_id, "")
        self.assertNotIn("text", start.data)
        self.assertNotIn("agent_transcript_path", start.data)
        self.assertEqual(stop.data["text"], "Synthetic subagent answer.")
        self.assertEqual(
            stop.data["agent_transcript_path"], "/codex-home/sessions/rollout-child.jsonl"
        )
        self.assertNotIn("last_assistant_message", stop.data)
        self.assertEqual(
            [m.session_id for m in self.store().list_sessions()], [self.PARENT[:16]]
        )
        self.assertEqual(self.store().load_meta(self.PARENT[:16]).parent_session_id, "")

    def tool(self, phase, tool_use_id="", subagent=True, **extra):
        payload = {"tool_name": "Bash", "tool_input": {"command": "echo synthetic"}, **extra}
        if tool_use_id:
            payload["tool_use_id"] = tool_use_id
        if subagent:
            payload.update(agent_id=self.AGENT, agent_type="default", turn_id=self.CHILD_TURN)
        self.dispatch(phase, **payload)

    def test_subagent_stop_is_recorded_while_stop_hook_active(self):
        self.start()
        self.subagent(
            "SubagentStop",
            last_assistant_message="Synthetic answer.",
            stop_hook_active=True,
        )

        (stop,) = self.events(EventType.SUBAGENT_STOP)
        self.assertEqual(stop.data["text"], "Synthetic answer.")
        self.assertNotIn("stop_hook_active", stop.data)

    def test_subagent_stop_without_message_records_no_text(self):
        self.start()
        self.subagent("SubagentStop", last_assistant_message="", agent_transcript_path="")

        (stop,) = self.events(EventType.SUBAGENT_STOP)
        self.assertNotIn("text", stop.data)
        self.assertNotIn("agent_transcript_path", stop.data)

    def test_subagent_stop_fields_are_redacted(self):
        secret = "ghp_" + "A" * 36
        path_secret = "token-" + "b" * 20
        self.start()
        self.subagent(
            "SubagentStop",
            expect_stderr="agent-strace: redacted secrets from trace event\n",
            last_assistant_message=f"Synthetic answer with {secret}.",
            agent_transcript_path=f"/codex-home/sessions/{path_secret}.jsonl",
        )

        (stop,) = self.events(EventType.SUBAGENT_STOP)
        self.assertTrue(stop.redacted)
        self.assertNotIn(secret, stop.data["text"])
        self.assertIn("Synthetic answer with", stop.data["text"])
        self.assertNotIn(path_secret, stop.data["agent_transcript_path"])

    def test_subagent_stop_fields_are_redacted_by_the_hook_when_requested(self):
        secret = "ghp_" + "C" * 36
        self.start()
        with patch.dict(os.environ, {"AGENT_TRACE_REDACT": "1"}):
            self.subagent(
                "SubagentStop",
                expect_stderr="agent-strace: redacted secrets from trace event\n",
                last_assistant_message=f"Synthetic answer with {secret}.",
                agent_transcript_path=f"/codex-home/sessions/{secret}.jsonl",
            )

        (stop,) = self.events(EventType.SUBAGENT_STOP)
        self.assertEqual(stop.data["text"], "Synthetic answer with [REDACTED:github-token].")
        self.assertEqual(
            stop.data["agent_transcript_path"],
            "/codex-home/sessions/[REDACTED:github-token].jsonl",
        )

    def test_subagent_tool_events_carry_agent_id_and_type(self):
        self.start()
        self.tool("PreToolUse", tool_use_id="call-parent", subagent=False)
        self.tool("PostToolUse", tool_use_id="call-parent", subagent=False,
                  tool_response={"output": "parent", "exit_code": 0})
        self.tool("PreToolUse", tool_use_id="call-child")
        self.tool("PostToolUse", tool_use_id="call-child",
                  tool_response={"output": "child", "exit_code": 0})

        parent_call, child_call = self.events(EventType.TOOL_CALL)
        parent_result, child_result = self.events(EventType.TOOL_RESULT)
        for event in (parent_call, parent_result):
            self.assertNotIn("agent_id", event.data)
            self.assertNotIn("agent_type", event.data)
        for event in (child_call, child_result):
            self.assertEqual(event.data["agent_id"], self.AGENT)
            self.assertEqual(event.data["agent_type"], "default")
            self.assertEqual(event.data["turn_id"], self.CHILD_TURN)
        self.assertEqual(parent_result.parent_id, parent_call.event_id)
        self.assertEqual(child_result.parent_id, child_call.event_id)

    def test_failed_subagent_tool_records_agent_id_on_the_error(self):
        self.start()
        self.tool("PreToolUse", tool_use_id="call-child")
        self.tool("PostToolUse", tool_use_id="call-child",
                  tool_response={"output": "synthetic failure", "exit_code": 1})

        (call,) = self.events(EventType.TOOL_CALL)
        (error,) = self.events(EventType.ERROR)
        self.assertEqual(error.data["agent_id"], self.AGENT)
        self.assertEqual(error.data["agent_type"], "default")
        self.assertEqual(error.parent_id, call.event_id)

    def test_agent_type_without_agent_id_is_not_recorded(self):
        self.start()
        self.dispatch("PreToolUse", tool_name="Bash", tool_input={"command": "true"},
                      agent_type="default")
        self.dispatch("PreToolUse", tool_name="Bash", tool_input={"command": "true"},
                      agent_id="", agent_type="default")

        for call in self.events(EventType.TOOL_CALL):
            self.assertNotIn("agent_id", call.data)
            self.assertNotIn("agent_type", call.data)

    def test_review_only_pre_tool_does_not_create_an_implicit_session(self):
        self.tool("PreToolUse", tool_use_id="review", review_only=True, subagent=False)
        self.assertFalse(self.root.exists())

    def test_user_scope_preview_leaves_no_deduplication_state(self):
        with patch("agent_trace.hooks.user_scope_skip_reason", return_value=None):
            self.tool("PreToolUse", tool_use_id="review", review_only=True, user_scope=True)
        self.assertFalse(self.root.exists())

    def test_project_preview_cannot_suppress_a_real_user_scope_call(self):
        with patch("agent_trace.hooks.user_scope_skip_reason", return_value=None):
            self.dispatch("SessionStart", source="startup", user_scope=True)
            self.tool("PreToolUse", tool_use_id="call", review_only=True)
            self.tool("PreToolUse", tool_use_id="call", review_only=False, user_scope=True)
            self.tool("PostToolUse", tool_use_id="call", tool_response="ok", user_scope=True)
        (call,) = self.events(EventType.TOOL_CALL)
        (result,) = self.events(EventType.TOOL_RESULT)
        self.assertEqual(result.parent_id, call.event_id)

    def test_only_a_codex_boolean_review_marker_skips_capture(self):
        handle_pre_tool({"session_id": "codex", "review_only": True}, provider="codex")
        self.assertFalse(self.root.exists())
        for provider, marker in (("codex", "true"), ("claude", True)):
            with self.subTest(provider=provider):
                handle_pre_tool({
                    "session_id": provider,
                    "tool_name": "Bash",
                    "review_only": marker,
                }, provider=provider)
                (call,) = self.store().load_events(provider)
                self.assertEqual(call.event_type, EventType.TOOL_CALL)

    def test_review_only_pre_tool_leaves_no_call_or_pending_result(self):
        self.start()
        self.tool("PreToolUse", tool_use_id="call", review_only=True)
        self.assertEqual(self.events(EventType.TOOL_CALL), [])
        self.assertEqual(self.store().load_meta(self.PARENT[:16]).tool_calls, 0)
        self.assertEqual(_read_pending_calls("codex"), {})

        self.tool("PreToolUse", tool_use_id="call", review_only=False)
        self.tool("PostToolUse", tool_use_id="call", tool_response="synthetic")
        (call,) = self.events(EventType.TOOL_CALL)
        (result,) = self.events(EventType.TOOL_RESULT)
        self.assertEqual(result.parent_id, call.event_id)
        self.assertEqual(self.store().load_meta(self.PARENT[:16]).tool_calls, 1)
        self.assertEqual(_read_pending_calls("codex"), {})

    def test_interleaved_calls_pair_by_tool_use_id(self):
        self.start()
        self.tool("PreToolUse", tool_use_id="call-parent", subagent=False)
        self.tool("PreToolUse", tool_use_id="call-child")
        self.tool("PostToolUse", tool_use_id="call-child", tool_response="child")
        self.tool("PostToolUse", tool_use_id="call-parent", subagent=False,
                  tool_response="parent")

        parent_call, child_call = self.events(EventType.TOOL_CALL)
        child_result, parent_result = self.events(EventType.TOOL_RESULT)
        self.assertEqual(child_result.parent_id, child_call.event_id)
        self.assertEqual(parent_result.parent_id, parent_call.event_id)

    def test_interleaved_calls_without_tool_use_id_pair_with_the_same_agent(self):
        self.start()
        self.tool("PreToolUse", subagent=False)
        self.tool("PreToolUse")
        self.tool("PostToolUse", tool_response="child")
        self.tool("PostToolUse", subagent=False, tool_response="parent")

        parent_call, child_call = self.events(EventType.TOOL_CALL)
        child_result, parent_result = self.events(EventType.TOOL_RESULT)
        self.assertEqual(child_result.parent_id, child_call.event_id)
        self.assertEqual(parent_result.parent_id, parent_call.event_id)

    def test_result_without_a_same_agent_call_pairs_with_the_oldest_call(self):
        self.start()
        self.tool("PreToolUse", subagent=False)
        self.tool("PostToolUse", tool_response="child")

        (call,) = self.events(EventType.TOOL_CALL)
        (result,) = self.events(EventType.TOOL_RESULT)
        self.assertEqual(result.parent_id, call.event_id)

    def test_final_answer_is_unchanged_by_a_later_subagent_stop(self):
        self.start()
        self.dispatch("UserPromptSubmit", prompt="Synthetic task.")
        self.dispatch("Stop", last_assistant_message="Synthetic final answer.")
        self.subagent("SubagentStop", last_assistant_message="Synthetic subagent answer.")

        session_id = self.PARENT[:16]
        events = self.store().load_events(session_id)
        meta = self.store().load_meta(session_id)
        self.assertEqual(events[-1].event_type, EventType.SUBAGENT_STOP)
        self.assertEqual(events[-1].data["text"], "Synthetic subagent answer.")

        checkpoint = build_checkpoint_markdown(events, session_id)
        self.assertIn("Latest agent state: Synthetic final answer.", checkpoint)
        self.assertNotIn("Synthetic subagent answer.", checkpoint)

        for payload in (session_to_otlp(meta, events), session_to_otlp_genai(meta, events)):
            attributes = [
                attr["value"].get("stringValue", "")
                for span in payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
                for span_event in span.get("events", [])
                for attr in span_event.get("attributes", [])
            ]
            self.assertIn("Synthetic final answer.", attributes)
            self.assertNotIn("Synthetic subagent answer.", attributes)

        out = io.StringIO()
        format_timeline(build_timeline(self.store(), session_id), out=out)
        self.assertIn("Synthetic final answer.", out.getvalue())
        self.assertNotIn("Synthetic subagent answer.", out.getvalue())

    def test_subagent_hooks_never_link_a_session_named_by_agent_id(self):
        child = self.AGENT[:16]
        self.dispatch("SessionStart", session_id=self.AGENT, source="startup")
        self.end()
        meta_path = self.root / child / "meta.json"
        events_path = self.root / child / "events.ndjson"
        before = (meta_path.read_bytes(), events_path.read_bytes())

        self.start()
        self.subagent("SubagentStart")
        self.subagent("SubagentStop")

        self.assertEqual((meta_path.read_bytes(), events_path.read_bytes()), before)
        (stop,) = self.events(EventType.SUBAGENT_STOP)
        self.assertNotIn("child_link", stop.data)

    def test_subagent_hooks_without_session_start_do_not_fail(self):
        self.subagent("SubagentStart")
        self.subagent("SubagentStop")
        self.assertEqual(len(self.events(EventType.SUBAGENT_START)), 1)
        self.assertEqual(len(self.events(EventType.SUBAGENT_STOP)), 1)

    def test_session_end_finishes_the_session(self):
        self.start()
        report = self.health()
        self.assertIs(report.session_finalized, False)
        self.assertIn("session_active", [r.code for r in report.result.reasons])

        self.end()

        (end,) = self.events(EventType.SESSION_END)
        self.assertEqual(end.data["reason"], "other")
        self.assertEqual(end.data["hook_event_name"], "SessionEnd")
        self.assertIsNotNone(self.store().load_meta(self.PARENT[:16]).ended_at)
        self.assertIsNone(_read_active_session(provider="codex"))
        report = self.health()
        self.assertIs(report.session_finalized, True)
        self.assertEqual([r.code for r in report.result.reasons if r.kind.value == "observed"], [])

    def test_hooks_after_session_end_are_recorded_and_reported(self):
        self.start()
        self.end()
        self.dispatch("Stop", last_assistant_message="Late synthetic response.")

        kinds = [e.event_type for e in self.events()]
        self.assertEqual(kinds[-2:], [EventType.SESSION_END, EventType.ASSISTANT_RESPONSE])
        self.assertEqual(len(self.store().list_sessions()), 1)
        report = self.health()
        self.assertIn(
            "events_after_session_end",
            [r.code for r in report.result.reasons if r.kind.value == "observed"],
        )

    def test_resume_after_session_end_continues_the_session(self):
        self.start()
        self.end()
        self.start(source="resume")
        self.dispatch("UserPromptSubmit", prompt="Synthetic follow-up prompt.")
        self.end()

        kinds = [e.event_type for e in self.events()]
        self.assertEqual(
            kinds,
            [
                EventType.SESSION_START,
                EventType.SESSION_END,
                EventType.SESSION_START,
                EventType.USER_PROMPT,
                EventType.SESSION_END,
            ],
        )
        self.assertEqual(len(self.store().list_sessions()), 1)
        self.assertIsNotNone(self.store().load_meta(self.PARENT[:16]).ended_at)
        report = self.health()
        self.assertEqual([r.code for r in report.result.reasons if r.kind.value == "observed"], [])


class TestCodexPostModelRequest(unittest.TestCase):
    """PostModelRequest as Codex 0.167.0-alpha.3.2 sends it."""

    SESSION = "d0000201-0000-4000-8000-000000000201"
    TURN = "d0000202-0000-4000-8000-000000000202"
    AGENT = "d0000203-0000-4000-8000-000000000203"
    USAGE = {
        "input_tokens": 1200,
        "cached_input_tokens": 1024,
        "cache_write_input_tokens": 0,
        "output_tokens": 48,
        "reasoning_output_tokens": 16,
        "total_tokens": 1248,
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / ".agent-traces"
        env = patch.dict(
            os.environ, {"AGENT_TRACE_DIR": str(self.root), "DO_NOT_TRACK": "1"}, clear=False
        )
        env.start()
        self.addCleanup(env.stop)
        for name in (*_PROVIDER_ENV.values(), "AGENT_TRACE_REDACT"):
            os.environ.pop(name, None)

    def dispatch(self, event, *, expect_stderr="", **payload):
        payload = {
            "session_id": self.SESSION,
            "cwd": "/workspace/project",
            "transcript_path": "/codex-home/sessions/rollout.jsonl",
            "hook_event_name": event,
            **payload,
        }
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), patch.object(
            sys, "stderr", err
        ):
            hook_main(["--provider", "codex", event])
        self.assertEqual(err.getvalue(), expect_stderr, event)

    def model_request(self, *, expect_stderr="", **overrides):
        payload = {
            "turn_id": self.TURN,
            "model": "synthetic-model",
            "status": "completed",
            "error": None,
            "token_usage": dict(self.USAGE),
        }
        payload.update(overrides)
        self.dispatch("PostModelRequest", expect_stderr=expect_stderr, **payload)

    def store(self):
        return TraceStore(str(self.root))

    def responses(self):
        events = self.store().load_events(self.SESSION[:16])
        return [e for e in events if e.event_type == EventType.LLM_RESPONSE]

    def test_records_one_llm_response_with_usage(self):
        self.dispatch("SessionStart", source="startup", model="synthetic-model")
        self.model_request()

        (event,) = self.responses()
        self.assertEqual(event.parent_id, "")
        self.assertEqual(event.data["hook_event"], "post_model_request")
        self.assertEqual(event.data["provider"], "codex")
        self.assertEqual(event.data["model"], "synthetic-model")
        self.assertEqual(event.data["status"], "completed")
        self.assertEqual(event.data["turn_id"], self.TURN)
        self.assertNotIn("error", event.data)
        self.assertEqual(event.data["token_usage"], self.USAGE)
        self.assertEqual(event.data["input_tokens"], 1200)
        self.assertEqual(event.data["output_tokens"], 48)
        self.assertEqual(event.data["total_tokens"], 1248)
        self.assertNotIn("cached_input_tokens", event.data)
        self.assertNotIn("agent_id", event.data)
        self.assertNotIn("cwd", event.data)
        self.assertNotIn("transcript_path", event.data)

    def test_each_request_adds_tokens_but_not_llm_requests(self):
        self.dispatch("SessionStart", source="startup", model="synthetic-model")
        self.model_request()
        self.model_request(token_usage={**self.USAGE, "total_tokens": 2000})
        self.model_request(status="failed", error="synthetic failure", token_usage=None)

        meta = self.store().load_meta(self.SESSION[:16])
        self.assertEqual(meta.llm_requests, 0)
        self.assertEqual(meta.total_tokens, 3248)
        self.assertEqual(len(self.responses()), 3)

    def test_failed_and_cancelled_requests_have_no_usage(self):
        self.model_request(status="failed", error="synthetic failure", token_usage=None)
        self.model_request(status="cancelled", token_usage=None)

        failed, cancelled = self.responses()
        self.assertEqual(failed.data["status"], "failed")
        self.assertEqual(failed.data["error"], "synthetic failure")
        self.assertIsNone(failed.data["token_usage"])
        self.assertNotIn("total_tokens", failed.data)
        self.assertEqual(cancelled.data["status"], "cancelled")
        self.assertNotIn("error", cancelled.data)
        self.assertEqual(self.store().load_meta(self.SESSION[:16]).total_tokens, 0)

    def test_subagent_request_carries_agent_id_and_type(self):
        self.model_request(agent_id=self.AGENT, agent_type="explorer")
        self.model_request(agent_type="explorer")

        subagent, unattributed = self.responses()
        self.assertEqual(subagent.data["agent_id"], self.AGENT)
        self.assertEqual(subagent.data["agent_type"], "explorer")
        self.assertNotIn("agent_id", unattributed.data)
        self.assertNotIn("agent_type", unattributed.data)
        self.assertEqual(len(self.store().list_sessions()), 1)

    def test_malformed_counts_are_kept_nested_but_not_mirrored(self):
        self.model_request(
            token_usage={
                "input_tokens": "1200",
                "output_tokens": True,
                "total_tokens": -1,
            }
        )
        self.model_request(token_usage="not an object")

        nested, scalar = self.responses()
        self.assertEqual(nested.data["token_usage"]["input_tokens"], "1200")
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            self.assertNotIn(key, nested.data)
            self.assertNotIn(key, scalar.data)
        self.assertNotIn("token_usage", scalar.data)
        self.assertEqual(self.store().load_meta(self.SESSION[:16]).total_tokens, 0)

    def test_otlp_genai_provider_comes_from_the_model(self):
        self.dispatch("SessionStart", source="startup", model="gpt-5.3-codex")
        self.model_request(model="gpt-5.3-codex")
        self.model_request()

        session_id = self.SESSION[:16]
        meta = self.store().load_meta(session_id)
        self.assertEqual(meta.attribution["agent_provider"], "codex")
        root, known, synthetic = _otlp_spans(
            session_to_otlp_genai(meta, self.store().load_events(session_id))
        )
        self.assertEqual(known["name"], "chat gpt-5.3-codex")
        for span, expected in ((root, "unknown"), (known, "openai"), (synthetic, "unknown")):
            with self.subTest(span=span["name"]):
                attrs = _otlp_attrs(span)
                self.assertEqual(attrs["gen_ai.provider.name"], expected)
                self.assertEqual(attrs["gen_ai.system"], expected)
        self.assertEqual(_otlp_attrs(known)["llm.provider"], "openai")
        self.assertEqual(_otlp_attrs(known)["agent.strace.provider"], "codex")

    def test_error_text_is_redacted(self):
        secret = "sk-" + "a" * 48
        with patch.dict(os.environ, {"AGENT_TRACE_REDACT": "1"}):
            self.model_request(
                status="failed",
                error=f"bad key {secret}",
                token_usage=None,
                expect_stderr="agent-strace: redacted secrets from trace event\n",
            )

        (event,) = self.responses()
        self.assertNotIn(secret, event.data["error"])
        self.assertTrue(event.redacted or "REDACTED" in event.data["error"])

    def test_health_reports_one_declared_limitation_not_orphans(self):
        self.dispatch("SessionStart", source="startup", model="synthetic-model")
        for _ in range(3):
            self.model_request()
        self.model_request(agent_id=self.AGENT, agent_type="explorer")
        self.dispatch("SessionEnd", reason="other")

        store = self.store()
        session_id = self.SESSION[:16]
        report = assess_session(
            store,
            session_id,
            store.load_meta(session_id),
            store.load_events(session_id),
            load_capture_matrix(),
        )
        codes = [r.code for r in report.result.reasons]
        self.assertNotIn("orphan_llm_response", codes)
        self.assertEqual(codes.count("declared_results_without_requests"), 1)
        (declared,) = [
            r for r in report.result.reasons if r.code == "declared_results_without_requests"
        ]
        self.assertEqual(declared.kind.value, "provider_limitation")
        self.assertIn("4 llm_response events", declared.message)
        self.assertEqual(
            [r.code for r in report.result.reasons if r.kind.value == "observed"], []
        )

    def validate(self):
        # Resolve the temp dir: validate refuses symlinked components such as
        # macOS's /var.
        return validate_trace_directory(self.root.resolve() / self.SESSION[:16])

    def test_validate_accepts_declared_responses_without_requests(self):
        self.dispatch("SessionStart", source="startup", model="synthetic-model")
        for _ in range(3):
            self.model_request()
        self.model_request(agent_id=self.AGENT, agent_type="explorer")
        self.dispatch("SessionEnd", reason="other")

        report = self.validate()
        self.assertEqual(report.status, "valid")
        self.assertEqual(report.exit_code, 0)
        self.assertIn("declared_results_without_requests", report.labels)
        self.assertNotIn("orphan_parent", report.labels)
        self.assertEqual(
            [(f.code, f.severity) for f in report.findings],
            [("declared_results_without_requests", "info")],
        )
        self.assertIn("4 llm_response events", report.findings[0].message)
        self.assertNotEqual(report.summary["state"], "contradictory")

    def test_validate_keeps_a_response_naming_a_missing_parent_an_orphan(self):
        self.dispatch("SessionStart", source="startup", model="synthetic-model")
        self.model_request()
        session_id = self.SESSION[:16]
        self.store().append_event(
            session_id,
            TraceEvent(
                event_type=EventType.LLM_RESPONSE,
                session_id=session_id,
                parent_id="000000000000",
                data={"total_tokens": 1},
            ),
        )
        self.dispatch("SessionEnd", reason="other")

        report = self.validate()
        self.assertEqual(report.status, "partial")
        self.assertIn("orphan_parent", report.labels)
        self.assertIn("declared_results_without_requests", report.labels)
        findings = [(f.code, f.severity) for f in report.findings]
        self.assertEqual(
            sorted(findings),
            [
                ("declared_results_without_requests", "info"),
                ("orphan_llm_response", "warning"),
            ],
        )

    def test_validate_without_hook_provider_reports_each_orphan(self):
        store = self.store()
        session_id = "sdk-session-0001"
        store.create_session(SessionMeta(session_id=session_id, agent_name="sdk"))
        store.append_event(
            session_id,
            TraceEvent(event_type=EventType.SESSION_START, session_id=session_id),
        )
        for _ in range(2):
            store.append_event(
                session_id,
                TraceEvent(
                    event_type=EventType.LLM_RESPONSE,
                    session_id=session_id,
                    data={"total_tokens": 1},
                ),
            )
        store.append_event(
            session_id,
            TraceEvent(event_type=EventType.SESSION_END, session_id=session_id),
        )

        report = validate_trace_directory(self.root.resolve() / session_id)
        self.assertEqual(report.status, "partial")
        self.assertIn("orphan_parent", report.labels)
        self.assertNotIn("declared_results_without_requests", report.labels)
        self.assertEqual(
            [(f.code, f.severity) for f in report.findings],
            [("orphan_llm_response", "warning")] * 2,
        )

    def test_subagent_requests_do_not_look_like_a_parent_compaction(self):
        from agent_trace.compaction import detect_compactions

        self.model_request(token_usage={**self.USAGE, "input_tokens": 90_000, "total_tokens": 90_048})
        self.model_request(
            agent_id=self.AGENT,
            agent_type="explorer",
            token_usage={**self.USAGE, "input_tokens": 3_000, "total_tokens": 3_048},
        )
        self.model_request(token_usage={**self.USAGE, "input_tokens": 92_000, "total_tokens": 92_048})

        events = self.store().load_events(self.SESSION[:16])
        self.assertEqual(detect_compactions(events), [])

    def test_post_model_request_subcommand_aliases(self):
        self.dispatch("post-model-request", token_usage=dict(self.USAGE))
        self.assertEqual(len(self.responses()), 1)


if __name__ == "__main__":
    unittest.main()
