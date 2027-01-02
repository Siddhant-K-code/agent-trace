"""Tests for setup --global: user-scope hooks, opt-outs and the duplicate backstop."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import __version__, cli
from agent_trace.global_scope import (
    DEDUPE_FILE,
    ScopeError,
    claim_duplicate,
    decide,
    is_project_hook_command,
    is_user_scope_command,
    load_settings,
    normalize_origin,
    normalize_repo_key,
    note_project_event,
    user_scope_skip_reason,
)
from agent_trace.hooks import hook_main
from agent_trace.models import EventType
from agent_trace.store import TraceStore

GIT = shutil.which("git")

_CLEARED_ENV = (
    "AGENT_TRACE_DIR", "AGENT_STRACE_SCOPE", "AGENT_STRACE_OPENCODE_SCOPE", "CLAUDE_CONFIG_DIR",
    "CODEX_HOME", "CODEX_CONFIG_DIR", "GEMINI_CLI_HOME", "GEMINI_CONFIG_DIR", "COPILOT_HOME",
    "OPENCODE_CONFIG_DIR", "GIT_DIR", "GIT_WORK_TREE", "AGENT_TRACE_REDACT", "AGENT_TRACE_NO_REDACT",
)


class _Isolated(unittest.TestCase):
    """Run with a temporary HOME, empty git config and no agent config overrides."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        gitconfig = self.root / "gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        env = patch.dict(os.environ, {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        for name in _CLEARED_ENV:
            os.environ.pop(name, None)
        self.addCleanup(os.chdir, os.getcwd())

    def git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
        return proc.stdout.strip()

    def make_repo(self, name: str = "repo", origin: str | None = None) -> Path:
        repo = self.root / name
        repo.mkdir()
        self.git(repo, "init", "-q")
        if origin:
            self.git(repo, "remote", "add", "origin", origin)
        return repo

    def make_folder(self, name: str = "plain") -> Path:
        folder = self.root / name
        folder.mkdir()
        return folder

    def write_settings(self, data: dict) -> Path:
        path = self.home / ".config" / "agent-trace" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path


class TestCommands(unittest.TestCase):
    def test_user_scope_marker(self):
        self.assertTrue(is_user_scope_command("agent-strace hook --scope user pre-tool"))
        self.assertTrue(is_user_scope_command("AGENT_TRACE_REDACT=1 agent-strace hook --scope=user stop"))
        self.assertFalse(is_user_scope_command("agent-strace hook pre-tool"))
        self.assertFalse(is_user_scope_command("agent-strace hook --scope username pre-tool"))
        self.assertTrue(is_project_hook_command("agent-strace hook --provider codex Stop"))
        self.assertFalse(is_project_hook_command("agent-strace hook --scope user pre-tool"))
        self.assertFalse(is_project_hook_command("echo agent-strace"))


class TestNormalizeOrigin(unittest.TestCase):
    def test_remote_forms_match_one_key(self):
        for url in (
            "https://github.com/Org/Repo.git",
            "https://user@github.com:443/org/repo/",
            "git@github.com:org/repo.git",
            "ssh://git@github.com:22/org/repo",
            "ssh://git@ssh.github.com:443/org/repo.git",
        ):
            with self.subTest(url=url):
                self.assertEqual(normalize_origin(url, resolve_host=None), "github.com/org/repo")

    def test_ssh_alias_resolves_through_ssh_config(self):
        hosts = {"work": "github.com"}
        resolve = lambda alias: hosts.get(alias, alias)  # noqa: E731
        self.assertEqual(normalize_origin("git@work:org/repo.git", resolve), "github.com/org/repo")
        self.assertEqual(normalize_origin("https://work/org/repo", resolve), "work/org/repo")

    def test_local_remotes_have_no_key(self):
        for url in ("file:///srv/repo.git", "C:/repos/app", "/srv/repo.git", "../repo"):
            with self.subTest(url=url):
                self.assertIsNone(normalize_origin(url, resolve_host=None))

    def test_repo_keys(self):
        self.assertEqual(normalize_repo_key("github.com/Org/Repo"), "github.com/org/repo")
        self.assertEqual(normalize_repo_key("git@github.com:org/repo.git"), "github.com/org/repo")
        self.assertEqual(normalize_repo_key("github.com/org"), "github.com/org")
        self.assertIsNone(normalize_repo_key("~/work/repo"))


class TestSettings(_Isolated):
    def test_missing_file_has_no_rules(self):
        settings = load_settings()
        self.assertEqual((settings.repos, settings.folders), ({}, ()))

    def test_bad_settings_raise(self):
        for data in (
            "{",
            "[]",
            json.dumps({"repos": []}),
            json.dumps({"repos": {"github.com/org/repo": {"enabled": "no"}}}),
            json.dumps({"repos": {"~/work": {"enabled": False}}}),
            json.dumps({"folders": {"work": {"enabled": False}}}),
        ):
            with self.subTest(data=data):
                path = self.write_settings({})
                path.write_text(data, encoding="utf-8")
                with self.assertRaises(ScopeError):
                    load_settings()

    def test_conflicting_repo_keys_keep_the_opt_out(self):
        self.write_settings({"repos": {
            "github.com/org/repo": {"enabled": True},
            "https://github.com/org/repo.git": {"enabled": False},
        }})
        self.assertEqual(load_settings().repos, {"github.com/org/repo": False})


@unittest.skipUnless(GIT, "git is not installed")
class TestDecide(_Isolated):
    def test_default_is_on(self):
        repo = self.make_repo()
        self.assertEqual(decide(repo, repo).enabled, True)

    def test_local_git_config_wins_over_settings(self):
        repo = self.make_repo(origin="https://github.com/org/repo")
        self.write_settings({"repos": {"github.com/org/repo": {"enabled": True}}})
        self.git(repo, "config", "--local", "agent-trace.enabled", "false")
        decision = decide(repo, repo)
        self.assertFalse(decision.enabled)
        self.assertIn("agent-trace.enabled=false (local git config)", decision.rule)

    def test_repos_rule_matches_origin_and_owner(self):
        repo = self.make_repo(origin="https://github.com/org/repo.git")
        self.write_settings({"repos": {"github.com/org": {"enabled": False}}})
        decision = decide(repo, repo)
        self.assertFalse(decision.enabled)
        self.assertIn('repos "github.com/org"', decision.rule)
        self.write_settings({"repos": {
            "github.com/org": {"enabled": False},
            "github.com/org/repo": {"enabled": True},
        }})
        self.assertTrue(decide(repo, repo).enabled)

    def test_repos_rule_matches_an_ssh_alias(self):
        repo = self.make_repo(origin="git@work:org/repo.git")
        self.write_settings({"repos": {"github.com/org/repo": {"enabled": False}}})
        decision = decide(repo, repo, resolve_host=lambda alias: "github.com" if alias == "work" else alias)
        self.assertFalse(decision.enabled)

    def test_deepest_folders_rule_wins(self):
        repo = self.make_repo()
        (repo / "sub").mkdir()
        self.write_settings({"folders": {
            str(self.root): {"enabled": False},
            str(repo / "sub"): {"enabled": True},
        }})
        self.assertFalse(decide(repo, repo).enabled)
        self.assertTrue(decide(repo / "sub", repo).enabled)

    def test_global_git_config_comes_after_settings(self):
        repo = self.make_repo()
        self.git(repo, "config", "--global", "agent-trace.enabled", "false")
        self.assertFalse(decide(repo, repo).enabled)
        self.write_settings({"folders": {str(repo): {"enabled": True}}})
        self.assertTrue(decide(repo, repo).enabled)


@unittest.skipUnless(GIT, "git is not installed")
class TestSkipReason(_Isolated):
    def test_outside_git(self):
        folder = self.make_folder()
        self.assertEqual(user_scope_skip_reason("claude", folder), "outside a git repository")
        with patch.dict(os.environ, {"AGENT_STRACE_SCOPE": "all"}):
            self.assertIsNone(user_scope_skip_reason("claude", folder))
        # The OpenCode plugin applies the git rule before it runs the hook.
        self.assertIsNone(user_scope_skip_reason("opencode", folder))

    def test_bad_settings_fail_closed(self):
        repo = self.make_repo()
        self.write_settings({}).write_text("{", encoding="utf-8")
        self.assertIn("not valid JSON", user_scope_skip_reason("claude", repo))

    def test_project_copy_steps_aside_from_a_subdirectory(self):
        repo = self.make_repo()
        sub = repo / "src"
        sub.mkdir()
        settings = repo / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "agent-strace hook stop"}]},
        ]}}), encoding="utf-8")
        self.assertEqual(
            user_scope_skip_reason("claude", sub), f"the project hooks in {settings} record instead"
        )
        self.assertIsNone(user_scope_skip_reason("codex", sub))

    def test_global_hooks_in_a_project_file_do_not_count(self):
        repo = self.make_repo()
        settings = repo / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "agent-strace hook --scope user stop"}]},
        ]}}), encoding="utf-8")
        self.assertIsNone(user_scope_skip_reason("claude", repo))


def _tool_calls(store_dir: Path) -> list:
    if not store_dir.is_dir():
        return []
    store = TraceStore(str(store_dir))
    return [
        event
        for meta in store.list_sessions()
        for event in store.load_events(meta.session_id)
        if event.event_type == EventType.TOOL_CALL
    ]


@unittest.skipUnless(GIT, "git is not installed")
class TestUserScopeHook(_Isolated):
    def run_hook(self, cwd: Path, *args: str, **payload) -> None:
        data = {"session_id": "s1", "cwd": str(cwd), "tool_name": "Bash", "tool_input": {"command": "ls"}}
        data.update(payload)
        with patch.object(sys, "stdin", io.StringIO(json.dumps(data))), \
                contextlib.redirect_stderr(io.StringIO()):
            hook_main(list(args))

    def test_records_in_a_repository_only(self):
        repo = self.make_repo()
        folder = self.make_folder()
        self.run_hook(repo, "--scope", "user", "pre-tool")
        self.run_hook(folder, "--scope", "user", "pre-tool")
        self.assertEqual(len(_tool_calls(repo / ".agent-traces")), 1)
        self.assertFalse((folder / ".agent-traces").exists())

    def test_opt_out_silences_only_the_global_hook(self):
        repo = self.make_repo()
        self.git(repo, "config", "--local", "agent-trace.enabled", "false")
        self.run_hook(repo, "--scope", "user", "pre-tool")
        self.assertFalse((repo / ".agent-traces").exists())
        self.run_hook(repo, "pre-tool")
        self.assertEqual(len(_tool_calls(repo / ".agent-traces")), 1)

    def test_unknown_scope_exits(self):
        repo = self.make_repo()
        with self.assertRaises(SystemExit) as caught:
            self.run_hook(repo, "--scope", "project", "pre-tool")
        self.assertEqual(caught.exception.code, 1)

    def test_lone_global_hook_keeps_repeated_calls(self):
        repo = self.make_repo()
        self.run_hook(repo, "--scope", "user", "pre-tool")
        self.run_hook(repo, "--scope", "user", "pre-tool")
        self.assertEqual(len(_tool_calls(repo / ".agent-traces")), 2)
        self.assertTrue((repo / ".agent-traces" / DEDUPE_FILE).is_file())

    def test_global_hook_drops_what_an_unmarked_hook_recorded(self):
        repo = self.make_repo()
        # The first global event creates the backstop file in this store.
        self.run_hook(repo, "--scope", "user", "pre-tool", tool_input={"command": "pwd"})
        self.run_hook(repo, "pre-tool")
        self.run_hook(repo, "--scope", "user", "pre-tool")
        self.run_hook(repo, "pre-tool", tool_use_id="toolu_1")
        self.run_hook(repo, "--scope", "user", "pre-tool", tool_use_id="toolu_1")
        commands = [event.data["arguments"]["command"] for event in _tool_calls(repo / ".agent-traces")]
        self.assertEqual(sorted(commands), ["ls", "ls", "pwd"])

    def test_unmarked_hooks_never_drop(self):
        repo = self.make_repo()
        self.run_hook(repo, "--scope", "user", "pre-tool", tool_input={"command": "pwd"})
        self.run_hook(repo, "pre-tool")
        self.run_hook(repo, "pre-tool")
        self.assertEqual(len(_tool_calls(repo / ".agent-traces")), 3)

    def test_unmarked_hooks_leave_stores_without_global_hooks_alone(self):
        repo = self.make_repo()
        self.run_hook(repo, "pre-tool")
        self.assertFalse((repo / ".agent-traces" / DEDUPE_FILE).exists())


class TestClaimDuplicate(unittest.TestCase):
    def test_each_noted_event_is_matched_once(self):
        with tempfile.TemporaryDirectory() as temp:
            state_dir = Path(temp)
            lock = contextlib.nullcontext
            data = {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "ls"}}
            self.assertFalse(claim_duplicate(state_dir, lock, "claude", "pre-tool", data))
            note_project_event(state_dir, lock, "claude", "pre-tool", data)
            note_project_event(state_dir, lock, "claude", "pre-tool", data)
            self.assertTrue(claim_duplicate(state_dir, lock, "claude", "pre-tool", data))
            self.assertTrue(claim_duplicate(state_dir, lock, "claude", "pre-tool", data))
            with patch("agent_trace.global_scope._DEDUPE_WAIT", 0.0):
                self.assertFalse(claim_duplicate(state_dir, lock, "claude", "pre-tool", data))
            self.assertFalse(claim_duplicate(state_dir, lock, "codex", "pre-tool", data))
            self.assertFalse(claim_duplicate(state_dir, lock, "claude", "pre-tool", {"tool_name": "Bash"}))
            state = json.loads((state_dir / DEDUPE_FILE).read_text(encoding="utf-8"))
            self.assertNotIn("ls", json.dumps(state))


class _SetupTest(_Isolated):
    def setUp(self):
        super().setUp()
        self.claude_settings = self.home / ".claude" / "settings.json"
        which = patch("shutil.which", side_effect=lambda name, *a, **k: GIT if name == "git" else None)
        which.start()
        self.addCleanup(which.stop)
        managed = patch.object(cli, "_claude_managed_settings_dir", return_value=self.root / "managed")
        managed.start()
        self.addCleanup(managed.stop)
        policy = patch.object(cli, "_copilot_policy_dir", return_value=self.root / "policy")
        policy.start()
        self.addCleanup(policy.stop)

    def setup_cmd(self, *argv: str, cwd: Path | None = None) -> tuple[int, str, str]:
        os.chdir(cwd or self.make_folder_once())
        args = cli.build_parser().parse_args(["setup", *argv])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.cmd_setup(args)
        return code or 0, out.getvalue(), err.getvalue()

    def make_folder_once(self) -> Path:
        folder = self.root / "cwd"
        folder.mkdir(exist_ok=True)
        return folder

    def write_json(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data) if not isinstance(data, str) else data, encoding="utf-8")

    def read_json(self, path: Path):
        return json.loads(path.read_text(encoding="utf-8"))


def _commands(node) -> list[str]:
    if isinstance(node, dict):
        return [command for value in node.values() for command in _commands(value)]
    if isinstance(node, list):
        return [command for value in node for command in _commands(value)]
    return [node] if isinstance(node, str) and "agent-strace hook" in node else []


@unittest.skipUnless(GIT, "git is not installed")
class TestSetupGlobal(_SetupTest):
    def test_codex_setup_reports_trust_and_capture_steps_on_stderr(self):
        args = ("--cli", "codex", "--global")
        code, out, err = self.setup_cmd(*args)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "")
        self.assertIn("Settings > Hooks in the Codex app or /hooks in the CLI", err)
        self.assertIn("codex exec skips untrusted hooks without a warning", err)
        self.assertIn("agent-strace setup --cli codex --verify --live", err)

        hooks = self.home / ".codex" / "hooks.json"
        config = self.read_json(hooks)
        del config["hooks"]["PostModelRequest"]
        self.write_json(hooks, config)
        code, _, err = self.setup_cmd(*args)
        self.assertEqual(code, 0, err)
        self.assertIn("New or changed hooks to review: PostModelRequest.", err)

        code, _, err = self.setup_cmd(*args)
        self.assertEqual(code, 0, err)
        self.assertIn("Hooks you already trusted stay trusted", err)

    def test_writes_marked_hooks_for_every_agent(self):
        self.write_json(self.claude_settings, {
            "model": "opus",
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "echo done"}]}],
                "PreToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": "agent-strace hook pre-tool"}]}],
            },
        })
        # Cursor reads user hooks from ~/.cursor whatever CURSOR_CONFIG_DIR says.
        with patch.dict(os.environ, {"CURSOR_CONFIG_DIR": str(self.root / "cursor-elsewhere")}):
            code, _, err = self.setup_cmd("--global")
        self.assertEqual(code, 0, err)

        claude = self.read_json(self.claude_settings)
        self.assertEqual(claude["model"], "opus")
        self.assertIn("echo done", json.dumps(claude["hooks"]["Stop"]))
        self.assertIn("Replaced 1 agent-strace hook already in", err)
        self.assertTrue(self.claude_settings.with_name("settings.json.agent-strace.bak").is_file())
        files = {
            "claude": self.claude_settings,
            "codex": self.home / ".codex" / "hooks.json",
            "gemini": self.home / ".gemini" / "extensions" / "agent-strace" / "hooks" / "hooks.json",
            "cursor": self.home / ".cursor" / "hooks.json",
            "copilot": self.home / ".copilot" / "hooks" / "agent-strace.json",
        }
        for name, path in files.items():
            with self.subTest(agent=name):
                commands = _commands(self.read_json(path).get("hooks"))
                self.assertTrue(commands)
                self.assertTrue(all("--scope user" in command for command in commands), commands)
        self.assertFalse((self.root / "cursor-elsewhere").exists())
        plugin = self.home / ".config" / "opencode" / "plugins" / "agent-trace.js"
        self.assertIn('const SETUP_HOOK_ARGS = /* agent-strace:hook-args */ ["--scope", "user"]', plugin.read_text())
        self.assertIn("agent-strace setup --disable-here", err)

        code, _, err = self.setup_cmd("--global", "--cli", "claude")
        self.assertEqual(code, 0, err)
        self.assertIn("Claude Code hooks are up to date", err)

    def test_project_setup_is_unmarked(self):
        code, out, err = self.setup_cmd("--cli", "claude")
        self.assertEqual(code, 0, err)
        self.assertNotIn("--scope", out)
        self.assertFalse(self.claude_settings.exists())

    def test_claude_plugin_is_left_alone(self):
        self.write_json(self.claude_settings, {"enabledPlugins": {"agent-strace@agent-strace": True}})
        before = self.claude_settings.read_text()
        code, _, err = self.setup_cmd("--global", "--cli", "claude")
        self.assertEqual(code, 0, err)
        self.assertIn("Did not write Claude Code hooks", err)
        self.assertNotIn("Global hooks record only", err)
        self.assertEqual(self.claude_settings.read_text(), before)

    def test_bad_hook_file_writes_nothing(self):
        self.write_json(self.home / ".cursor" / "hooks.json", "{not json")
        code, _, err = self.setup_cmd("--global")
        self.assertEqual(code, 1)
        self.assertIn("is not valid JSON", err)
        self.assertIn("Nothing was written.", err)
        self.assertFalse(self.claude_settings.exists())
        self.assertFalse((self.home / ".codex").exists())

    def test_refused_combinations(self):
        for argv in (
            ("--global", "--managed"),
            ("--global", "--cli", "copilot-cloud"),
            ("--global", "--verify", "--live"),
            ("--disable-here", "--global"),
            ("--enable-here", "--cli", "claude"),
            ("--disable-here", "--verify"),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.setup_cmd(*argv)[0], 2)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.build_parser().parse_args(["setup", "--disable-here", "--enable-here"])

    def test_message_names_the_store_the_hooks_write(self):
        code, _, err = self.setup_cmd("--global", "--cli", "codex")
        self.assertEqual(code, 0, err)
        self.assertIn("in the agent's working directory: an agent started in a subdirectory "
                      "records there, not at the repository root.", err)
        self.assertNotIn("each repository's", err)

        # An agent started in a subdirectory records there, not at the root.
        repo = self.make_repo()
        sub = repo / "sub"
        sub.mkdir()
        payload = {"session_id": "aaaa0000-glob", "source": "startup", "cwd": str(sub)}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stderr(io.StringIO()):
            hook_main(["--provider", "codex", "--scope", "user", "session-start"])
        self.assertTrue((sub / ".agent-traces" / "aaaa0000-glob").is_dir())
        self.assertFalse((repo / ".agent-traces").exists())


@unittest.skipUnless(GIT, "git is not installed")
class TestHereFlags(_SetupTest):
    def test_refuses_the_hook_options_it_would_ignore(self):
        repo = self.make_repo()
        for flag in ("--disable-here", "--enable-here"):
            for other in ("--redact", "--no-redact", "--code-state"):
                with self.subTest(flag=flag, other=other):
                    self.assertEqual(self.setup_cmd(flag, other, cwd=repo),
                                     (2, "", f"setup {flag} cannot be combined with {other}.\n"))
        with self.assertRaises(subprocess.CalledProcessError):
            self.git(repo, "config", "--local", "--get", "agent-trace.enabled")

    def test_disable_and_enable_here(self):
        repo = self.make_repo()
        code, _, err = self.setup_cmd("--disable-here", cwd=repo)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.git(repo, "config", "--local", "--get", "agent-trace.enabled"), "false")
        self.assertIsNotNone(user_scope_skip_reason("claude", repo))

        code, _, err = self.setup_cmd("--enable-here", cwd=repo)
        self.assertEqual(code, 0, err)
        self.assertIn(f"Global agent-strace hooks are on in {repo}", err)
        self.assertIsNone(user_scope_skip_reason("claude", repo))
        with self.assertRaises(subprocess.CalledProcessError):
            self.git(repo, "config", "--local", "--get", "agent-trace.enabled")

    def test_enable_here_overrides_a_settings_rule(self):
        repo = self.make_repo()
        self.write_settings({"folders": {str(self.root): {"enabled": False}}})
        code, _, err = self.setup_cmd("--enable-here", cwd=repo)
        self.assertEqual(code, 0, err)
        self.assertIn("to override folders", err)
        self.assertIsNone(user_scope_skip_reason("claude", repo))

    def test_disable_here_outside_git_explains_the_folders_rule(self):
        folder = self.make_folder()
        code, _, err = self.setup_cmd("--disable-here", cwd=folder)
        self.assertEqual(code, 1)
        self.assertIn("is not in a git repository", err)
        self.assertIn('"folders"', err)


@unittest.skipUnless(GIT, "git is not installed")
class TestVerifyGlobal(_SetupTest):
    def test_reports_per_agent(self):
        self.assertEqual(self.setup_cmd("--global")[0], 0)
        repo = self.make_repo()
        settings = repo / ".claude" / "settings.json"
        self.write_json(settings, {"hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "agent-strace hook stop"}]},
        ]}})
        code, out, err = self.setup_cmd("--verify", "--global", cwd=repo)
        self.assertEqual(code, 0, err)
        self.assertIn("global:     on", out)
        self.assertIn(f"Claude Code         project ({settings}), shadowing global", out)
        self.assertIn(f"OpenAI Codex        global ({self.home / '.codex' / 'hooks.json'})", out)

        code, out, _ = self.setup_cmd("--verify", "--global", "--cli", "codex", cwd=self.make_folder())
        self.assertEqual(code, 0)
        self.assertIn("global:     off, outside a git repository", out)
        self.assertIn("global (", out)
        self.assertIn("outside a git repository", out.splitlines()[-1])

    def test_unreadable_settings_exit_1(self):
        self.write_settings({}).write_text("{", encoding="utf-8")
        code, _, err = self.setup_cmd("--verify", "--global", "--cli", "claude", cwd=self.make_repo())
        self.assertEqual(code, 1)
        self.assertIn("Global hooks record nothing until this is fixed", err)


@unittest.skipUnless(GIT, "git is not installed")
class TestPlainVerify(_SetupTest):
    def setUp(self):
        super().setUp()
        probe = subprocess.CompletedProcess(["agent-strace", "--version"], 0, f"agent-strace {__version__}\n", "")
        for target, value in (
            ("agent_trace.setup_verify.shutil.which", {"return_value": "/bin/agent-strace"}),
            ("agent_trace.setup_verify.subprocess.run", {"return_value": probe}),
        ):
            patcher = patch(target, **value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_global_claude_hooks_pass_and_step_aside(self):
        self.assertEqual(self.setup_cmd("--global", "--cli", "claude")[0], 0)
        repo = self.make_repo()
        code, _, err = self.setup_cmd("--verify", "--cli", "claude", cwd=repo)
        self.assertEqual(code, 0, err)

        _, project_hooks, _ = self.setup_cmd("--cli", "claude", cwd=repo)
        self.write_json(repo / ".claude" / "settings.json", json.loads(project_hooks))
        code, out, err = self.setup_cmd("--verify", "--cli", "claude", cwd=repo)
        self.assertEqual(code, 0, err)
        self.assertIn("the global user hooks step aside in this repository", out)


if __name__ == "__main__":
    unittest.main()
