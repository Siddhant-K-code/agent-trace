"""Tests for Cursor hooks integration."""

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

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.cli import _claude_hooks_config, _cursor_hooks_config, cmd_setup
from agent_trace.hooks import (
    _active_session_path,
    _cursor_root_path,
    _read_active_session,
    handle_file_write,
    handle_post_tool,
    handle_pre_tool,
    handle_session_end,
    handle_session_start,
    handle_stop,
    handle_user_prompt,
    hook_main,
)
from agent_trace.models import EventType
from agent_trace.store import TraceStore


class TestCursorHooks(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        os.environ["AGENT_TRACE_DIR"] = self.tmpdir
        os.environ.pop("AGENT_TRACE_CURSOR_SESSION_ID", None)
        os.environ.pop("AGENT_TRACE_REDACT", None)

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_DIR", None)
        os.environ.pop("AGENT_TRACE_CURSOR_SESSION_ID", None)

    def test_cursor_session_start_creates_session(self):
        raw_session_id = "cursorsession123456789"
        handle_session_start({
            "session_id": raw_session_id,
            "source": "startup",
            "model": "cursor-agent",
            "cwd": "/work/repo",
        }, provider="cursor")

        session_id = _read_active_session(provider="cursor")
        store = TraceStore(self.tmpdir)
        meta = store.load_meta(session_id)
        events = store.load_events(session_id)

        self.assertEqual(meta.agent_name, "cursor-agent")
        self.assertIn("cursor-agent", meta.command)
        self.assertEqual(events[0].event_type, EventType.SESSION_START)
        self.assertEqual(events[0].data["provider"], "cursor")
        self.assertEqual(events[0].data["mode"], "cursor-agent-hooks")

        canonical = Path(self.tmpdir) / ".active-session"
        scoped = _active_session_path(provider="cursor")
        self.assertEqual(canonical.read_text(), session_id)
        self.assertEqual(scoped.read_text(), session_id)

        # Cursor invokes each hook in a fresh process, so SessionStart's
        # process-local environment does not survive until SessionEnd.
        os.environ.pop("AGENT_TRACE_CURSOR_SESSION_ID", None)
        with patch("agent_trace.hooks._product_telemetry.capture"):
            handle_session_end(
                {"session_id": raw_session_id, "reason": "completed"},
                provider="cursor",
            )

        self.assertFalse(canonical.exists())
        self.assertFalse(scoped.exists())

    def test_cursor_shell_execution_is_linked(self):
        handle_session_start({"session_id": "cursorshell123456", "source": "startup"}, provider="cursor")
        session_id = _read_active_session(provider="cursor")

        handle_pre_tool({
            "session_id": "cursorshell123456",
            "tool_name": "shell",
            "tool_input": {"command": "pytest tests/"},
        }, provider="cursor")
        handle_post_tool({
            "session_id": "cursorshell123456",
            "tool_name": "shell",
            "tool_response": {"exit_code": 0, "output": "ok"},
        }, provider="cursor")

        events = TraceStore(self.tmpdir).load_events(session_id)
        calls = [event for event in events if event.event_type == EventType.TOOL_CALL]
        results = [event for event in events if event.event_type == EventType.TOOL_RESULT]
        self.assertEqual(calls[0].data["arguments"]["command"], "pytest tests/")
        self.assertEqual(results[0].parent_id, calls[0].event_id)

    def test_cursor_session_end_without_id_clears_matching_scoped_marker(self):
        raw_session_id = "cursorfallback123456789"
        handle_session_start(
            {"session_id": raw_session_id, "source": "startup"},
            provider="cursor",
        )
        scoped = _active_session_path(provider="cursor")
        os.environ.pop("AGENT_TRACE_CURSOR_SESSION_ID", None)

        with patch("agent_trace.hooks._product_telemetry.capture"):
            handle_session_end({}, provider="cursor")

        self.assertFalse((Path(self.tmpdir) / ".active-session").exists())
        self.assertFalse(scoped.exists())

    def test_cursor_prompt_response_and_file_edit(self):
        handle_session_start({"session_id": "cursorprompt12345", "source": "startup"}, provider="cursor")
        session_id = _read_active_session(provider="cursor")

        handle_user_prompt({
            "session_id": "cursorprompt12345",
            "prompt": "Refactor parser",
        }, provider="cursor")
        handle_file_write({
            "session_id": "cursorprompt12345",
            "file_path": "src/parser.py",
            "diff": "+new line",
        }, provider="cursor")
        handle_stop({
            "session_id": "cursorprompt12345",
            "last_assistant_message": "Refactor complete.",
        }, provider="cursor")

        events = TraceStore(self.tmpdir).load_events(session_id)
        prompts = [event for event in events if event.event_type == EventType.USER_PROMPT]
        writes = [event for event in events if event.event_type == EventType.FILE_WRITE]
        responses = [event for event in events if event.event_type == EventType.ASSISTANT_RESPONSE]
        self.assertEqual(prompts[0].data["prompt"], "Refactor parser")
        self.assertEqual(writes[0].data["path"], "src/parser.py")
        self.assertIn("Refactor", responses[0].data["text"])

    def test_cursor_file_edit_keeps_its_edits(self):
        handle_session_start({"session_id": "cursoredits12345", "source": "startup"}, provider="cursor")
        session_id = _read_active_session(provider="cursor")
        edits = [{"old_string": "a", "new_string": "a\nb"}]

        handle_file_write({
            "session_id": "cursoredits12345",
            "file_path": "src/parser.py",
            "edits": edits,
        }, provider="cursor")

        events = TraceStore(self.tmpdir).load_events(session_id)
        writes = [event for event in events if event.event_type == EventType.FILE_WRITE]
        self.assertEqual(writes[0].data["edits"], edits)

    def test_hook_main_accepts_cursor_aliases(self):
        conversation_id = "cursoralias123456789"
        start_payload = json.dumps({
            "conversation_id": conversation_id,
            "hook_event_name": "sessionStart",
        })
        with patch.object(sys, "stdin", io.StringIO(start_payload)):
            hook_main(["--provider", "cursor", "sessionStart"])
        session_id = conversation_id[:16]

        shell_payload = json.dumps({
            "conversation_id": conversation_id,
            "command": "python -m pytest",
        })
        os.environ.pop("AGENT_TRACE_CURSOR_SESSION_ID", None)
        with patch.object(sys, "stdin", io.StringIO(shell_payload)):
            hook_main(["--provider", "cursor", "before-shell-execution"])

        result_payload = json.dumps({
            "conversation_id": conversation_id,
            "command": "python -m pytest",
            "tool_response": {"exit_code": 1, "output": "failed"},
        })
        os.environ.pop("AGENT_TRACE_CURSOR_SESSION_ID", None)
        with patch.object(sys, "stdin", io.StringIO(result_payload)):
            hook_main(["--provider", "cursor", "after-shell-execution"])

        payload = json.dumps({
            "conversation_id": conversation_id,
            "file_path": "src/app.py",
            "diff": "+x",
        })
        os.environ.pop("AGENT_TRACE_CURSOR_SESSION_ID", None)
        with patch.object(sys, "stdin", io.StringIO(payload)):
            hook_main(["--provider", "cursor", "after-file-edit"])

        events = TraceStore(self.tmpdir).load_events(session_id)
        calls = [event for event in events if event.event_type == EventType.TOOL_CALL]
        errors = [event for event in events if event.event_type == EventType.ERROR]
        writes = [event for event in events if event.event_type == EventType.FILE_WRITE]
        self.assertEqual(calls[0].data["tool_name"], "shell")
        self.assertEqual(calls[0].data["arguments"]["command"], "python -m pytest")
        self.assertEqual(errors[0].parent_id, calls[0].event_id)
        self.assertEqual(writes[0].data["path"], "src/app.py")

        os.environ.pop("AGENT_TRACE_CURSOR_SESSION_ID", None)
        end_payload = json.dumps({
            "conversation_id": conversation_id,
            "hook_event_name": "sessionEnd",
        })
        with (
            patch.object(sys, "stdin", io.StringIO(end_payload)),
            patch("agent_trace.hooks._product_telemetry.capture"),
        ):
            hook_main(["--provider", "cursor", "sessionEnd"])

        self.assertFalse((Path(self.tmpdir) / ".active-session").exists())
        self.assertFalse(_active_session_path(provider="cursor").exists())


class TestCursorAppHooks(unittest.TestCase):
    """Cursor 3.15.6 payloads, with a user and a project hooks file."""

    CONVERSATION = "cursorapp0123456789"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.home = base / "home"
        self.user_dir = self.home / ".cursor"
        self.repo = base / "repo"
        self.user_dir.mkdir(parents=True)
        (self.repo / "src").mkdir(parents=True)
        self.addCleanup(os.chdir, os.getcwd())
        env = patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGENT_TRACE_DIR", "AGENT_TRACE_CURSOR_SESSION_ID", "AGENT_TRACE_REDACT"):
            os.environ.pop(name, None)
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def _write_hooks(self, directory, config):
        (directory / "hooks.json").write_text(
            config if isinstance(config, str) else json.dumps(config),
            encoding="utf-8",
        )

    def _setup_config(self, redact=False):
        return _cursor_hooks_config(argparse.Namespace(redact=redact, no_redact=False))

    def _run(self, hook_cwd, step, event, **fields):
        payload = {
            "conversation_id": self.CONVERSATION,
            "session_id": self.CONVERSATION,
            "hook_event_name": step,
            "cursor_version": "3.15.6",
            "workspace_roots": [str(self.repo)],
            "user_email": None,
            "transcript_path": None,
            **fields,
        }
        os.environ.pop("AGENT_TRACE_CURSOR_SESSION_ID", None)
        os.chdir(hook_cwd)
        with (
            patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
            patch("agent_trace.hooks._product_telemetry.capture"),
            patch("sys.stdout", io.StringIO()),
        ):
            hook_main(["--provider", "cursor", event])

    def _session(self, hook_cwd, shell_cwd):
        self._run(hook_cwd, "sessionStart", "session-start")
        self._run(
            hook_cwd, "beforeShellExecution", "before-shell-execution",
            command="pytest", cwd=str(shell_cwd), sandbox=False,
        )
        self._run(
            hook_cwd, "afterShellExecution", "after-shell-execution",
            command="pytest", output="ok", duration=12, sandbox=False,
        )

    def _events(self, store_dir):
        store = TraceStore(str(store_dir))
        sessions = store.list_sessions()
        self.assertEqual(len(sessions), 1, store_dir)
        return store.load_events(sessions[0].session_id)

    def _count(self, events, event_type):
        return sum(1 for event in events if event.event_type == event_type)

    def test_records_in_the_workspace_not_the_hook_or_command_directory(self):
        self._write_hooks(self.user_dir, self._setup_config())

        self._session(self.user_dir, shell_cwd=self.repo / "src")

        events = self._events(self.repo / ".agent-traces")
        self.assertEqual(self._count(events, EventType.SESSION_START), 1)
        self.assertEqual(self._count(events, EventType.TOOL_CALL), 1)
        self.assertEqual(events[0].data["cwd"], str(self.repo))
        self.assertFalse((self.user_dir / ".agent-traces").exists())
        self.assertFalse((self.repo / "src" / ".agent-traces").exists())

    def test_records_once_when_user_and_project_files_match(self):
        self._write_hooks(self.user_dir, self._setup_config())
        (self.repo / ".cursor").mkdir()
        self._write_hooks(self.repo / ".cursor", self._setup_config())

        # Cursor runs both copies of every hook: the project one from the
        # project root, the user one from ~/.cursor.
        for hook_cwd in (self.repo, self.user_dir):
            self._session(hook_cwd, shell_cwd=self.repo)

        events = self._events(self.repo / ".agent-traces")
        self.assertEqual(self._count(events, EventType.SESSION_START), 1)
        self.assertEqual(self._count(events, EventType.TOOL_CALL), 1)
        self.assertFalse((self.user_dir / ".agent-traces").exists())

    def test_keeps_both_copies_apart_when_the_project_file_differs(self):
        self._write_hooks(self.user_dir, self._setup_config())
        (self.repo / ".cursor").mkdir()
        self._write_hooks(self.repo / ".cursor", self._setup_config(redact=True))

        for hook_cwd in (self.repo, self.user_dir):
            self._session(hook_cwd, shell_cwd=self.repo / "src")

        for store_dir in (self.repo / ".agent-traces", self.user_dir / ".agent-traces"):
            events = self._events(store_dir)
            self.assertEqual(self._count(events, EventType.SESSION_START), 1)
            self.assertEqual(self._count(events, EventType.TOOL_CALL), 1)
        self.assertFalse((self.repo / "src" / ".agent-traces").exists())

    def test_project_copy_records_when_cursor_would_skip_the_user_file(self):
        config = self._setup_config()
        hook = config["hooks"]["sessionStart"][0]

        def with_own_hook(**fields):
            own = {"command": "./mine.sh", **fields}
            return {**config, "hooks": {**config["hooks"], "sessionStart": [hook, own]}}

        cases = {
            "no version": {"hooks": config["hooks"]},
            "string version": {**config, "version": "1"},
            "unknown step": {**config, "hooks": {**config["hooks"], "onSave": []}},
            "comment": "// mine\n" + json.dumps(config),
            # Python accepts this regex, JavaScript does not.
            "named group matcher": with_own_hook(matcher="(?P<x>Shell)"),
            "bool timeout": with_own_hook(timeout=True),
            "blank prompt": with_own_hook(type="prompt", prompt=" "),
        }
        (self.repo / ".cursor").mkdir()
        self._write_hooks(self.repo / ".cursor", config)
        store_dir = self.repo / ".agent-traces"
        for name, user_config in cases.items():
            with self.subTest(name):
                self._write_hooks(self.user_dir, user_config)
                self._run(self.repo, "sessionStart", "session-start")
                self.assertEqual(self._count(self._events(store_dir), EventType.SESSION_START), 1)
                shutil.rmtree(store_dir)

    def test_windows_workspace_roots_lose_the_uri_slash(self):
        self.assertEqual(_cursor_root_path("/c:/Users/me/repo"), "c:/Users/me/repo")
        self.assertEqual(_cursor_root_path("/D:"), "D:")
        self.assertEqual(_cursor_root_path("/home/me/repo"), "/home/me/repo")
        self.assertEqual(_cursor_root_path("/c:repo"), "/c:repo")


class TestCursorSetup(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.codex_dir = tempfile.mkdtemp()
        self.gemini_dir = tempfile.mkdtemp()
        self.copilot_home = tempfile.mkdtemp()
        # Setup looks for Claude Code and Cursor hooks in the home and current
        # directories, so keep the developer's own hooks out of these tests.
        home = tempfile.TemporaryDirectory()
        project = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.addCleanup(project.cleanup)
        self.home = Path(home.name)
        env = patch.dict(os.environ, {
            "CURSOR_CONFIG_DIR": self.tmpdir,
            "CODEX_HOME": self.codex_dir,
            "GEMINI_CLI_HOME": self.gemini_dir,
            "COPILOT_HOME": self.copilot_home,
            "HOME": home.name,
            "USERPROFILE": home.name,
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CODEX_CONFIG_DIR", None)
        os.environ.pop("GEMINI_CONFIG_DIR", None)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(project.name)

    def _setup(self, cli, **extra):
        args = argparse.Namespace(redact=False, no_redact=False, global_config=False, cli=cli, **extra)
        err = io.StringIO()
        with patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", err):
            status = cmd_setup(args)
        return status, err.getvalue()

    def _write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def _hooks(self, cli):
        args = argparse.Namespace(redact=False, no_redact=False, global_config=False, cli=cli)
        return _claude_hooks_config(args) if cli == "claude" else _cursor_hooks_config(args)

    def test_setup_cursor_warns_about_claude_hooks_the_grok_build_app_also_runs(self):
        project_settings = Path.cwd() / ".claude" / "settings.json"
        self._write(project_settings, self._hooks("claude"))
        self._write(self.home / ".claude" / "settings.json", {"hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "echo done"}]},
        ]}})

        _, err = self._setup("cursor")

        self.assertIn(
            f"agent-strace Claude Code hooks are already in {project_settings}, so the app "
            "would record each session twice, as cursor-agent and as claude-code.",
            err,
        )
        self.assertIn("Settings > Agents > Third-Party Imports", err)
        self.assertIn("The grok terminal UI records once, through the Claude Code hooks", err)
        self.assertNotIn("[compat.claude]", err)

    def test_setup_claude_warns_about_cursor_hooks(self):
        cursor_hooks = self.home / ".cursor" / "hooks.json"
        self._write(cursor_hooks, self._hooks("cursor"))

        _, err = self._setup("claude")
        self.assertIn(f"agent-strace Cursor hooks are already in {cursor_hooks}, so the app", err)

        status, err = self._setup("claude", verify=True)
        self.assertEqual(status, 1)
        self.assertIn(f"agent-strace Cursor hooks are already in {cursor_hooks}, so the app", err)

    def test_setup_lists_a_hooks_file_once_when_run_from_home(self):
        os.chdir(self.home)
        self._write(self.home / ".claude" / "settings.json", self._hooks("claude"))

        _, err = self._setup("cursor")

        self.assertIn(
            f"hooks are already in {Path.cwd() / '.claude' / 'settings.json'}, so the app", err
        )

    def test_setup_cli_cursor_writes_hooks_json(self):
        args = argparse.Namespace(
            redact=False,
            no_redact=False,
            global_config=False,
            cli="cursor",
        )

        out = io.StringIO()
        err = io.StringIO()
        with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            cmd_setup(args)

        hooks_path = Path(self.tmpdir) / "hooks.json"
        hooks = json.loads(hooks_path.read_text())
        printed_hooks = json.loads(out.getvalue())

        self.assertEqual(hooks["version"], 1)
        self.assertIn("beforeSubmitPrompt", hooks["hooks"])
        self.assertIn("beforeShellExecution", hooks["hooks"])
        self.assertIn("afterFileEdit", hooks["hooks"])
        self.assertIn("stop", hooks["hooks"])
        self.assertEqual(
            hooks["hooks"]["afterFileEdit"][0]["command"],
            "agent-strace hook --provider cursor after-file-edit",
        )
        self.assertEqual(
            hooks["hooks"]["stop"][0]["command"],
            "agent-strace hook --provider cursor stop",
        )
        self.assertEqual(printed_hooks, hooks)
        self.assertIn("Cursor (Grok Build) hooks config", err.getvalue())
        self.assertIn("skips these hooks unless cursor_hook_entries = true", err.getvalue())
        self.assertIn("For grok sessions, add the hooks agent-strace setup --cli claude prints", err.getvalue())

    def test_setup_cli_all_includes_cursor(self):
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

        self.assertTrue((Path(self.tmpdir) / "hooks.json").exists())
        self.assertTrue((Path(self.copilot_home) / "hooks" / "agent-strace.json").exists())
        self.assertIn("agent-strace hook --provider codex user-prompt", out.getvalue())
        self.assertIn("Cursor (Grok Build) hooks config", err.getvalue())
        self.assertIn("For Cursor, MCP proxy tracing", err.getvalue())
        self.assertIn("This sets up both, so the app would record each session twice", err.getvalue())
        self.assertNotIn("For grok sessions", err.getvalue())

    CUSTOM = {
        "version": 1,
        "hooks": {
            "stop": [{"type": "command", "command": "./notify.sh"}],
            "beforeReadFile": [{"type": "command", "command": "./guard.sh"}],
        },
        "team": "kept",
    }

    def _hooks_file(self):
        path = Path(self.tmpdir) / "hooks.json"
        resolved = Path(os.path.realpath(path))
        return path, path.with_name("hooks.json.agent-strace.bak"), resolved

    def _setup_redacted(self, cli):
        args = argparse.Namespace(redact=True, no_redact=False, global_config=False, cli=cli)
        err = io.StringIO()
        with patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", err):
            status = cmd_setup(args)
        return status, err.getvalue()

    def test_setup_merges_into_an_existing_hooks_file_and_backs_it_up(self):
        path, backup, resolved = self._hooks_file()
        original = (json.dumps(self.CUSTOM, indent=4) + "\n").encode()
        for cli in ("cursor", "all"):
            with self.subTest(cli=cli):
                path.write_bytes(original)
                backup.unlink(missing_ok=True)
                status, err = self._setup(cli)
                self.assertIn(status, (None, 0), err)
                self.assertEqual(backup.read_bytes(), original)
                self.assertIn(
                    "Backed up the existing Cursor (Grok Build) hooks file: "
                    f"{resolved.with_name(backup.name)}\n",
                    err,
                )
                self.assertIn(f"Wrote Cursor (Grok Build) hooks config: {resolved}\n", err)
                merged = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(merged["team"], "kept")
                self.assertEqual(merged["version"], 1)
                self.assertEqual(merged["hooks"]["beforeReadFile"], self.CUSTOM["hooks"]["beforeReadFile"])
                self.assertEqual(merged["hooks"]["stop"][0], self.CUSTOM["hooks"]["stop"][0])
                for event, entries in self._hooks("cursor")["hooks"].items():
                    for entry in entries:
                        self.assertEqual(merged["hooks"][event].count(entry), 1, event)

    def test_setup_keeps_the_first_backup_and_replaces_its_own_hooks(self):
        path, backup, resolved = self._hooks_file()
        original = json.dumps(self.CUSTOM).encode()
        path.write_bytes(original)
        self._setup("cursor")
        self.assertEqual(backup.read_bytes(), original)

        status, err = self._setup("cursor")
        self.assertIn(status, (None, 0), err)
        self.assertIn(f"Cursor (Grok Build) hooks are up to date: {resolved}\n", err)
        self.assertNotIn("Backed up", err)

        status, err = self._setup_redacted("cursor")
        self.assertIn(status, (None, 0), err)
        self.assertIn(
            "Preserved existing Cursor (Grok Build) backup (not overwritten): "
            f"{resolved.with_name(backup.name)}\n",
            err,
        )
        self.assertIn("Replaced 8 agent-strace hooks already in", err)
        self.assertEqual(backup.read_bytes(), original)
        merged = json.loads(path.read_text(encoding="utf-8"))
        commands = [entry["command"] for entries in merged["hooks"].values() for entry in entries]
        self.assertEqual(len([c for c in commands if "agent-strace hook " in c]), 8)
        self.assertTrue(
            all(c.startswith("AGENT_TRACE_REDACT=1 ") for c in commands if "agent-strace hook " in c),
            commands,
        )
        self.assertIn("./notify.sh", commands)
        self.assertIn("./guard.sh", commands)

    def test_setup_refuses_a_hooks_file_it_cannot_merge(self):
        path, backup, _ = self._hooks_file()
        for cli in ("cursor", "all"):
            for raw in (b"{not json", b"[]", b'{"hooks": []}', b'{"hooks": {"stop": {}}}'):
                with self.subTest(cli=cli, raw=raw):
                    path.write_bytes(raw)
                    status, err = self._setup(cli)
                    self.assertEqual(status, 1)
                    self.assertIn("Setup failed:", err)
                    self.assertIn("Nothing was written.", err)
                    self.assertEqual(path.read_bytes(), raw)
                    self.assertFalse(backup.exists())
                    self.assertFalse((Path(self.codex_dir) / "hooks.json").exists())
                    self.assertFalse((Path(self.gemini_dir) / ".gemini").exists())
                    self.assertFalse((Path(self.copilot_home) / "hooks").exists())

    def test_setup_prints_only_its_own_provider_notes(self):
        products = {
            "claude": "Claude Code",
            "codex": "Codex",
            "gemini": "Gemini",
            "cursor": "Cursor",
            "copilot": "Copilot",
        }
        for cli in products:
            with self.subTest(cli=cli):
                args = argparse.Namespace(redact=False, no_redact=False, global_config=False, cli=cli)
                err = io.StringIO()
                with patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", err):
                    cmd_setup(args)
                text = err.getvalue()
                self.assertIn(products[cli], text)
                for other, name in products.items():
                    if other != cli:
                        self.assertNotIn(name, text)
                self.assertEqual("For Cursor, MCP proxy tracing" in text, cli == "cursor")


if __name__ == "__main__":
    unittest.main()
