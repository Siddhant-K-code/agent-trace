"""Tests for opt-in git prepare-commit-msg trailer hook and review trailer linking."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
    from _no_telemetry import without_telemetry
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401
    from tests._no_telemetry import without_telemetry

from agent_trace.blame import blame, blame_line
from agent_trace.cli import (
    _claude_hooks_config,
    _codex_hooks_config,
    build_parser,
    cmd_setup,
    main,
)
from agent_trace.git_trailer import (
    CHAINED_SUFFIX,
    HOOK_MARKER,
    HOOK_NAME,
    TRAILER_KEY,
    TRAILER_LINK,
    GitTrailerError,
    UnknownTrailerSession,
    append_session_trailers,
    extract_session_trailers,
    format_git_trailer_status,
    install_git_trailer_hook,
    resolve_commit_trailers,
    verify_git_trailer_hook,
)
from agent_trace.global_setup import AgentSources, scope_report
from agent_trace.mcp_server import _tool_review
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.pr_comment import cmd_pr_comment
from agent_trace.reviewability import (
    cmd_review,
    link_sessions,
    pr_changed_files,
)
from agent_trace.store import TraceStore

GIT = shutil.which("git")
SRC_DIR = Path(__file__).resolve().parent.parent / "src"


def _clean_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = without_telemetry(os.environ)
    env.pop("AGENT_TRACE_DIR", None)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX"):
        env.pop(key, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if extra:
        env.update(extra)
    return env


def _git(
    repo: Path,
    *args: str,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=_clean_git_env(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}):\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return proc


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    return path


def _make_shim(directory: Path) -> str:
    """Create a POSIX sh shim invoking agent_trace.entry via the current Python."""
    directory.mkdir(parents=True, exist_ok=True)
    shim = directory / "agent-strace-shim.sh"
    py = sys.executable.replace("\\", "/")
    src = str(SRC_DIR).replace("\\", "/")
    script = (
        "#!/bin/sh\n"
        f'export PYTHONPATH="{src}"\n'
        'export PYTHONDONTWRITEBYTECODE="1"\n'
        'export DO_NOT_TRACK="1"\n'
        'export AGENT_STRACE_TELEMETRY="0"\n'
        'export AGENT_STRACE_NO_UPDATE_CHECK="1"\n'
        'export AGENT_STRACE_WORKING_TREE="0"\n'
        f'exec "{py}" -B -m agent_trace.entry "$@"\n'
    )
    shim.write_bytes(script.encode("utf-8"))
    if os.name != "nt":
        os.chmod(shim, 0o755)
    return str(shim).replace("\\", "/")


def _create_session(
    store: TraceStore,
    session_id: str,
    *,
    cwd: Path | str,
    written_files: list[str],
    started_at: float | None = None,
    ended_at: float | None = None,
    end_event: bool = False,
    branch: str = "main",
    parent_session_id: str = "",
    write_marker: bool = False,
    marker_suffix: str = "",
    prompt: str = "Implement the requested change",
    run_test: bool = True,
) -> SessionMeta:
    now = started_at if started_at is not None else time.time()
    cwd_str = str(cwd)
    meta = SessionMeta(
        session_id=session_id,
        started_at=now,
        ended_at=ended_at,
        agent_name="claude",
        command="claude",
        parent_session_id=parent_session_id or None,
        attribution={
            "working_dir": cwd_str,
            "git_branch": branch,
        },
    )
    store.create_session(meta)
    events: list[TraceEvent] = [
        TraceEvent(
            event_type=EventType.SESSION_START,
            timestamp=now,
            session_id=session_id,
            data={"cwd": cwd_str, "redaction": "default"},
        )
    ]
    if prompt:
        events.append(
            TraceEvent(
                event_type=EventType.USER_PROMPT,
                timestamp=now + 0.1,
                session_id=session_id,
                data={"prompt": prompt},
            )
        )
    for idx, fpath in enumerate(written_files):
        call_id = f"call-w-{idx}"
        events.append(
            TraceEvent(
                event_type=EventType.TOOL_CALL,
                event_id=call_id,
                timestamp=now + 1.0 + idx,
                session_id=session_id,
                data={
                    "tool_name": "Write",
                    "tool_use_id": f"w-{idx}",
                    "arguments": {"file_path": fpath, "content": f"edited {fpath}\n"},
                },
            )
        )
        events.append(
            TraceEvent(
                event_type=EventType.TOOL_RESULT,
                parent_id=call_id,
                timestamp=now + 1.5 + idx,
                session_id=session_id,
                data={
                    "tool_name": "Write",
                    "tool_use_id": f"w-{idx}",
                    "result": "ok",
                },
            )
        )
    if run_test:
        events.append(
            TraceEvent(
                event_type=EventType.TOOL_CALL,
                event_id="call-test-1",
                timestamp=now + 10.0,
                session_id=session_id,
                data={
                    "tool_name": "Bash",
                    "tool_use_id": "t-1",
                    "arguments": {"command": "pytest"},
                },
            )
        )
        events.append(
            TraceEvent(
                event_type=EventType.TOOL_RESULT,
                parent_id="call-test-1",
                timestamp=now + 11.0,
                session_id=session_id,
                data={
                    "tool_name": "Bash",
                    "tool_use_id": "t-1",
                    "result": "1 passed in 0.10s",
                    "exit_code": 0,
                },
            )
        )
    if end_event:
        events.append(
            TraceEvent(
                event_type=EventType.SESSION_END,
                timestamp=ended_at if ended_at is not None else now + 12.0,
                session_id=session_id,
                data={},
            )
        )
    for ev in events:
        store.append_event(session_id, ev)
    if write_marker:
        marker_name = f".active-session{marker_suffix}"
        (store.base_dir / marker_name).write_text(session_id + "\n", encoding="utf-8")
    return meta


@contextlib.contextmanager
def _chdir(path: Path):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


@unittest.skipUnless(GIT, "git is not installed")
class HookInstallAndVerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_install_default_hooks_dir_and_idempotency(self):
        repo = _init_repo(self.root / "repo")
        res1 = install_git_trailer_hook(repo)
        self.assertTrue(res1.created)
        self.assertFalse(res1.updated)
        self.assertFalse(res1.unchanged)
        self.assertIsNone(res1.chained_path)
        self.assertTrue(res1.hook_path.is_file())
        content = res1.hook_path.read_bytes()
        self.assertNotIn(b"\r\n", content)
        self.assertIn(HOOK_MARKER.encode("utf-8"), content)

        mtime_before = res1.hook_path.stat().st_mtime_ns
        res2 = install_git_trailer_hook(repo)
        self.assertTrue(res2.unchanged)
        self.assertFalse(res2.created)
        self.assertFalse(res2.updated)
        self.assertEqual(res2.hook_path.read_bytes(), content)
        self.assertEqual(res2.hook_path.stat().st_mtime_ns, mtime_before)

        status = verify_git_trailer_hook(repo)
        self.assertTrue(status.in_repo)
        self.assertTrue(status.installed)
        self.assertIn("installed (", format_git_trailer_status(status))

    def test_install_respects_relative_and_absolute_hooks_path_with_spaces(self):
        repo = _init_repo(self.root / "repo_rel")
        _git(repo, "config", "core.hooksPath", ".git/my hooks/dir")
        res = install_git_trailer_hook(repo)
        self.assertEqual(res.hook_path.resolve(), (repo / ".git" / "my hooks" / "dir" / HOOK_NAME).resolve())
        self.assertEqual(res.hooks_path_configured, ".git/my hooks/dir")
        self.assertTrue(verify_git_trailer_hook(repo).installed)

        repo_abs = _init_repo(self.root / "repo_abs")
        abs_hooks = repo_abs / ".git" / "custom hooks dir"
        _git(repo_abs, "config", "core.hooksPath", str(abs_hooks))
        res_abs = install_git_trailer_hook(repo_abs)
        self.assertEqual(res_abs.hook_path.resolve(), (abs_hooks / HOOK_NAME).resolve())
        self.assertTrue(verify_git_trailer_hook(repo_abs).installed)

    def test_install_in_linked_worktree_default_and_relative_hooks_path(self):
        repo = _init_repo(self.root / "main_wt")
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "initial")

        wt = self.root / "linked_wt"
        _git(repo, "worktree", "add", "-b", "feature/wt", str(wt))

        res = install_git_trailer_hook(wt)
        self.assertEqual(res.hook_path.resolve(), (repo / ".git" / "hooks" / HOOK_NAME).resolve())
        self.assertTrue(verify_git_trailer_hook(wt).installed)
        self.assertTrue(verify_git_trailer_hook(repo).installed)

        _git(wt, "config", "core.hooksPath", ".githooks")
        with self.assertRaisesRegex(GitTrailerError, "working tree"):
            install_git_trailer_hook(wt)
        self.assertFalse((wt / ".githooks").exists())

    def test_refuses_shared_and_external_hooks_paths(self):
        repo = _init_repo(self.root / "first")
        other = _init_repo(self.root / "second")
        shared = self.root / "shared hooks"
        config = self.root / "config"
        parser = build_parser()
        for scope in ("global", "system", "local"):
            with self.subTest(scope=scope), _chdir(repo), patch.dict(os.environ, {
                "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull,
            }):
                if scope == "local":
                    _git(repo, "config", "core.hooksPath", str(shared))
                else:
                    os.environ.pop("GIT_CONFIG_NOSYSTEM", None)
                    os.environ[f"GIT_CONFIG_{scope.upper()}"] = str(config)
                    # The scope alone must block installation even for an in-repo path.
                    path = ".git/hooks" if scope == "system" else shared.as_posix()
                    config.write_text(f"[core]\n hooksPath = {path}\n", encoding="utf-8")
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    rc = cmd_setup(parser.parse_args(["setup", "--git-trailer"]))
                self.assertEqual(rc, 1)
                self.assertIn(scope if scope != "local" else "outside the repository", err.getvalue())
                self.assertIn('agent-strace hook prepare-commit-msg "$@"', err.getvalue())
                self.assertFalse(shared.exists())
                self.assertFalse((repo / ".git/hooks" / HOOK_NAME).exists())
                self.assertFalse(verify_git_trailer_hook(other).installed)

    def test_husky_user_hook_and_stub_are_untouched(self):
        repo = _init_repo(self.root / "husky")
        husky = repo / ".husky"
        husky.mkdir()
        (husky / "pre-commit").write_bytes(b"#!/bin/sh\nexit 0\n")
        _git(repo, "add", ".husky")
        _git(repo, "config", "core.hooksPath", ".husky")
        with self.assertRaisesRegex(GitTrailerError, "working tree"):
            install_git_trailer_hook(repo)
        self.assertFalse((husky / HOOK_NAME).exists())

        _git(repo, "config", "core.hooksPath", ".husky/_")
        stub = husky / "_" / HOOK_NAME
        stub.parent.mkdir()
        script = b'#!/bin/sh\nf=".husky/$(basename "$0")"\n[ ! -f "$f" ] || sh "$f" "$@"\n'
        stub.write_bytes(script)
        stub.chmod(0o755)
        (husky / HOOK_NAME).write_bytes(b'#!/bin/sh\necho custom >> "$1"\n')
        with self.assertRaisesRegex(GitTrailerError, "working tree") as ctx:
            install_git_trailer_hook(repo)
        self.assertIn('agent-strace hook prepare-commit-msg "$@"', str(ctx.exception))
        self.assertEqual(stub.read_bytes(), script)
        _git(repo, "hook", "run", HOOK_NAME, "--", "msg", "message")
        self.assertEqual((repo / "msg").read_text().strip(), "custom")

    def test_shell_skips_replays_after_chaining_without_starting_python(self):
        repo = _init_repo(self.root / "skip")
        hook = repo / ".git/hooks" / HOOK_NAME
        hook.write_bytes(b'#!/bin/sh\necho chained >> log\nexit "$CHAIN_STATUS"\n')
        hook.chmod(0o755)
        install_git_trailer_hook(repo)
        probe = repo / "probe"
        probe.write_bytes(b"#!/bin/sh\necho python >> log\n")
        probe.chmod(0o755)
        env = {"AGENT_STRACE_BIN": probe.as_posix(), "CHAIN_STATUS": "0"}

        def run(source):
            return _git(repo, "hook", "run", HOOK_NAME, "--", "msg", source, env=env, check=False)

        for source in ("commit", "merge", "squash"):
            self.assertEqual(run(source).returncode, 0)
        for name in ("rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
            state = repo / ".git" / name
            if name.startswith("rebase"):
                state.mkdir()
            else:
                state.touch()
            self.assertEqual(run("message").returncode, 0)
            if state.is_dir():
                state.rmdir()
            else:
                state.unlink()
        self.assertEqual((repo / "log").read_text().splitlines(), ["chained"] * 7)
        self.assertEqual(run("message").returncode, 0)
        self.assertEqual((repo / "log").read_text().splitlines()[-2:], ["chained", "python"])
        env["CHAIN_STATUS"] = "7"
        self.assertNotEqual(run("commit").returncode, 0)
        self.assertEqual((repo / "log").read_text().splitlines()[-1], "chained")

    def test_chain_existing_hook_passes_args_and_propagates_nonzero_exit(self):
        repo = _init_repo(self.root / "chained_repo")
        shim = _make_shim(self.root / "bin")
        (repo / "a.txt").write_text("init\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-m", "initial")

        # Write a pre-existing prepare-commit-msg hook that logs its 3 args and edits the message.
        args_log = self.root / "chained_args.txt"
        existing_hook = repo / ".git" / "hooks" / HOOK_NAME
        existing_hook.parent.mkdir(parents=True, exist_ok=True)
        existing_hook.write_bytes(
            (
                "#!/bin/sh\n"
                f'printf "%s|%s|%s\\n" "$1" "$2" "$3" > "{str(args_log).replace(os.sep, "/")}"\n'
                'printf "\\nChained-By: custom-hook\\n" >> "$1"\n'
            ).encode("utf-8")
        )
        if os.name != "nt":
            os.chmod(existing_hook, 0o755)

        res = install_git_trailer_hook(repo)
        self.assertTrue(res.updated)
        self.assertEqual(res.chained_path.name, f"{HOOK_NAME}{CHAINED_SUFFIX}")
        self.assertTrue(res.chained_path.is_file())
        self.assertIn("chaining", format_git_trailer_status(verify_git_trailer_hook(repo)))

        store = TraceStore(repo / ".agent-traces")
        _create_session(
            store,
            "sess-chain-1",
            cwd=repo,
            written_files=["a.txt"],
            write_marker=True,
        )

        (repo / "a.txt").write_text("v2\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-m", "add feature", env={"AGENT_STRACE_BIN": shim})

        msg = _git(repo, "log", "-1", "--format=%B").stdout
        self.assertIn("Chained-By: custom-hook", msg)
        self.assertIn(f"{TRAILER_KEY}: sess-chain-1", msg)
        logged = args_log.read_text(encoding="utf-8").strip()
        self.assertIn("|message|", logged)

        # Chained hook returning exit 7 must fail git commit and prevent trailer write.
        res.chained_path.write_bytes(b"#!/bin/sh\nexit 7\n")
        if os.name != "nt":
            os.chmod(res.chained_path, 0o755)
        (repo / "a.txt").write_text("v3\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        failed = _git(repo, "commit", "-m", "should fail", env={"AGENT_STRACE_BIN": shim}, check=False)
        self.assertNotEqual(failed.returncode, 0)
        head_msg = _git(repo, "log", "-1", "--format=%B").stdout
        self.assertNotIn("should fail", head_msg)

    @unittest.skipIf(os.name == "nt", "POSIX executable bit check")
    def test_non_executable_chained_hook_is_skipped(self):
        repo = _init_repo(self.root / "nonexec_repo")
        shim = _make_shim(self.root / "bin")
        hook = repo / ".git" / "hooks" / HOOK_NAME
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_bytes(b"#!/bin/sh\nexit 9\n")
        os.chmod(hook, 0o644)

        res = install_git_trailer_hook(repo)
        self.assertFalse(bool(res.chained_path.stat().st_mode & 0o111))

        (repo / "f.txt").write_text("ok\n", encoding="utf-8")
        _git(repo, "add", "f.txt")
        _git(repo, "commit", "-m", "passes despite non-exec chained", env={"AGENT_STRACE_BIN": shim})

    def test_refuses_git_tracked_existing_hook_without_dirtying_worktree(self):
        repo = _init_repo(self.root / "tracked_repo")
        hooks_dir = repo / ".githooks"
        hooks_dir.mkdir()
        tracked_hook = hooks_dir / HOOK_NAME
        tracked_hook.write_bytes(b"#!/bin/sh\nexit 0\n")
        _git(repo, "add", ".githooks/prepare-commit-msg")
        _git(repo, "commit", "-m", "track hooks")
        _git(repo, "config", "core.hooksPath", ".githooks")

        with self.assertRaises(GitTrailerError) as ctx:
            install_git_trailer_hook(repo)
        self.assertIn("working tree", str(ctx.exception))
        self.assertEqual(_git(repo, "status", "--short").stdout.strip(), "")

    def test_refuses_when_chained_path_already_exists(self):
        repo = _init_repo(self.root / "existing_chained")
        hooks_dir = repo / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / HOOK_NAME).write_bytes(b"#!/bin/sh\nexit 0\n")
        (hooks_dir / f"{HOOK_NAME}{CHAINED_SUFFIX}").write_bytes(b"#!/bin/sh\nexit 0\n")

        with self.assertRaises(GitTrailerError) as ctx:
            install_git_trailer_hook(repo)
        self.assertIn("already exists", str(ctx.exception))

    def test_refuses_symlinked_hook_path(self):
        repo = _init_repo(self.root / "symlink_repo")
        target = self.root / "outside.sh"
        target.write_bytes(b"#!/bin/sh\nexit 0\n")
        hook_path = repo / ".git" / "hooks" / HOOK_NAME
        hook_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(target, hook_path)
        except OSError:
            self.skipTest("symlinks require elevated privileges on this platform")

        with self.assertRaises(GitTrailerError) as ctx:
            install_git_trailer_hook(repo)
        self.assertIn("symlink", str(ctx.exception).lower())
        status = verify_git_trailer_hook(repo)
        self.assertFalse(status.installed)
        self.assertIn("symlink", status.reason)

    def test_cli_setup_git_trailer_outside_repo_and_flag_conflicts(self):
        non_repo = self.root / "plain_dir"
        non_repo.mkdir()
        parser = build_parser()

        with _chdir(non_repo):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cmd_setup(parser.parse_args(["setup", "--git-trailer"]))
            self.assertEqual(rc, 1)
            self.assertIn("Not inside a git repository", err.getvalue())

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cmd_setup(parser.parse_args(["setup", "--git-trailer", "--verify"]))
            self.assertEqual(rc, 1)
            self.assertIn("outside a git repository", out.getvalue())

        repo = _init_repo(self.root / "conflict_repo")
        with _chdir(repo):
            for argv in (
                ["setup", "--git-trailer", "--global"],
                ["setup", "--git-trailer", "--managed"],
                ["setup", "--git-trailer", "--disable-here"],
                ["setup", "--git-trailer", "--enable-here"],
                ["setup", "--git-trailer", "--verify", "--live"],
                ["setup", "--git-trailer", "--cli", "codex"],
                ["setup", "--git-trailer", "--cli", "claude"],
                ["setup", "--git-trailer", "--redact"],
                ["setup", "--git-trailer", "--no-redact"],
                ["setup", "--git-trailer", "--code-state"],
            ):
                with self.subTest(argv=argv):
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        rc = cmd_setup(parser.parse_args(argv))
                    self.assertEqual(rc, 2)
                    self.assertIn("cannot be combined", err.getvalue())

            # Standalone `setup --git-trailer` must not treat default cli=None as conflict.
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cmd_setup(parser.parse_args(["setup", "--git-trailer"]))
            self.assertEqual((rc, err.getvalue()), (0, ""))
            self.assertIn("Installed git trailer hook", out.getvalue())

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cmd_setup(parser.parse_args(["setup", "--git-trailer", "--verify"]))
            self.assertEqual((rc, err.getvalue()), (0, ""))
            self.assertIn("git trailer: installed", out.getvalue())

    def test_verify_paths_report_git_trailer(self):
        repo = _init_repo(self.root / "verify_repo")
        claude_dir = self.root / "claude_cfg"
        codex_dir = self.root / "codex_cfg"
        claude_dir.mkdir()
        codex_dir.mkdir()

        # Construct a manual Namespace missing `git_trailer` to ensure getattr guard works.
        manual_ns = argparse.Namespace(
            cli="codex",
            verify=True,
            redact=False,
            no_redact=False,
            global_config=False,
        )
        (codex_dir / "hooks.json").write_text(
            json.dumps(_codex_hooks_config(manual_ns)), encoding="utf-8"
        )
        (claude_dir / "settings.json").write_text(
            json.dumps(_claude_hooks_config(argparse.Namespace(
                cli="claude", verify=True, redact=False, no_redact=False, global_config=False
            ))),
            encoding="utf-8",
        )

        def snapshot(directory: Path):
            return {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}

        with (
            patch.dict(
                os.environ,
                {"CLAUDE_CONFIG_DIR": str(claude_dir), "CODEX_HOME": str(codex_dir)},
            ),
            patch("agent_trace.setup_verify._check_executable", return_value=([], "/bin/agent-strace")),
            _chdir(repo),
        ):
            before_repo = snapshot(repo)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cmd_setup(manual_ns)
            self.assertEqual((rc, err.getvalue()), (0, ""))
            self.assertIn("git trailer: not installed\n", out.getvalue())
            self.assertEqual(snapshot(repo), before_repo)

            claude_ns = argparse.Namespace(
                cli="claude", verify=True, redact=False, no_redact=False, global_config=False
            )
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cmd_setup(claude_ns)
            self.assertEqual((rc, err.getvalue()), (0, ""))
            self.assertIn("git trailer: not installed\n", out.getvalue())
            self.assertEqual(snapshot(repo), before_repo)

            # Install hook and re-verify all three paths with real git calls.
            install_git_trailer_hook(repo)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cmd_setup(manual_ns)
            self.assertEqual((rc, err.getvalue()), (0, ""))
            self.assertIn("git trailer: installed (", out.getvalue())

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cmd_setup(claude_ns)
            self.assertEqual((rc, err.getvalue()), (0, ""))
            self.assertIn("git trailer: installed (", out.getvalue())

            g_out, g_err = io.StringIO(), io.StringIO()
            status = scope_report(
                repo,
                [AgentSources("claude", "Claude Code", (claude_dir / "settings.json",))],
                g_out,
                g_err,
            )
            self.assertEqual(status, 0)
            self.assertIn("git trailer: installed (", g_out.getvalue())


@unittest.skipUnless(GIT, "git is not installed")
class PrepareCommitMsgTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.shim = _make_shim(self.root / "bin")

    def test_e2e_single_and_multiple_active_sessions_and_subagent_rollup(self):
        repo = _init_repo(self.root / "repo")
        install_git_trailer_hook(repo)
        store = TraceStore(repo / ".agent-traces")

        # Two active sessions with separate provider markers.
        _create_session(
            store, "sess-b-late", cwd=repo, written_files=["b.py"],
            started_at=2000.0, write_marker=True, marker_suffix="-claude",
        )
        _create_session(
            store, "sess-a-early", cwd=repo, written_files=["a.py"],
            started_at=1000.0, write_marker=True, marker_suffix="-codex",
        )
        # Ended session via meta.ended_at with stale marker must be ignored.
        _create_session(
            store, "sess-ended-meta", cwd=repo, written_files=["a.py"],
            started_at=500.0, ended_at=600.0, write_marker=True, marker_suffix="-stale",
        )
        # Ended session via SESSION_END event only must be ignored.
        _create_session(
            store, "sess-ended-event", cwd=repo, written_files=["a.py"],
            started_at=700.0, ended_at=None, end_event=True, write_marker=True, marker_suffix="-end",
        )
        # Unrelated active session touching another file must be ignored.
        _create_session(
            store, "sess-unrelated", cwd=repo, written_files=["other.py"],
            started_at=800.0, write_marker=True, marker_suffix="-other",
        )
        # Parent session + subagent writing c.py -> only parent ID should appear.
        _create_session(
            store, "sess-parent", cwd=repo, written_files=[],
            started_at=1500.0, write_marker=True,
        )
        _create_session(
            store, "sess-child", cwd=repo, written_files=["c.py"],
            started_at=1600.0, parent_session_id="sess-parent",
        )
        # Corrupt session directory must not break the hook.
        corrupt_dir = store.base_dir / "sess-corrupt"
        corrupt_dir.mkdir(parents=True, exist_ok=True)
        (corrupt_dir / "meta.json").write_text("{not json", encoding="utf-8")

        for name in ("a.py", "b.py", "c.py"):
            (repo / name).write_text(f"{name}\n", encoding="utf-8")
        _git(repo, "add", "a.py", "b.py", "c.py")
        _git(repo, "commit", "-m", "feat: multi session", env={"AGENT_STRACE_BIN": self.shim})

        msg = _git(repo, "log", "-1", "--format=%B").stdout
        lines = [line.strip() for line in msg.splitlines() if line.startswith(f"{TRAILER_KEY}:")]
        self.assertEqual(
            lines,
            [
                f"{TRAILER_KEY}: sess-a-early",
                f"{TRAILER_KEY}: sess-parent",
                f"{TRAILER_KEY}: sess-b-late",
            ],
        )

        known, unknown = resolve_commit_trailers(store, cwd=repo)
        self.assertEqual(known["sess-parent"], {"c.py"})
        self.assertEqual(unknown, ())

    def test_never_ended_session_without_marker_does_not_claim_human_edit(self):
        repo = _init_repo(self.root / "stale")
        install_git_trailer_hook(repo)
        _create_session(TraceStore(repo / ".agent-traces"), "sess-stale0001", cwd=repo,
                        written_files=["c.py"], started_at=time.time() - 40 * 86400)
        (repo / "c.py").write_text("manual\n")
        _git(repo, "add", "c.py")
        _git(repo, "commit", "-m", "human edit", env={"AGENT_STRACE_BIN": self.shim})
        self.assertNotIn(TRAILER_KEY, _git(repo, "log", "-1", "--format=%B").stdout)

    def test_subdirectory_store_and_commit_all_temporary_index(self):
        repo = _init_repo(self.root / "subdir")
        sub = repo / "pkg"
        path = sub / "src" / "app.py"
        path.parent.mkdir(parents=True)
        path.write_text("base\n")
        _git(repo, "add", "pkg")
        _git(repo, "commit", "-m", "base")
        install_git_trailer_hook(repo)
        _create_session(TraceStore(sub / ".agent-traces"), "sess-sub", cwd=sub,
                        written_files=["src/app.py"], write_marker=True)
        path.write_text("changed\n")
        _git(repo, "commit", "-am", "change", env={"AGENT_STRACE_BIN": self.shim})
        self.assertIn(f"{TRAILER_KEY}: sess-sub", _git(repo, "log", "-1", "--format=%B").stdout)

    def test_worktree_isolation_and_subdir_cwd_matching(self):
        repo = _init_repo(self.root / "wt_main")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("v1\n", encoding="utf-8")
        _git(repo, "add", "src/app.py")
        _git(repo, "commit", "-m", "base")

        wt2 = self.root / "wt_other"
        _git(repo, "worktree", "add", "-b", "other", str(wt2))
        install_git_trailer_hook(repo)

        # Shared trace dir via AGENT_TRACE_DIR to verify worktree isolation.
        shared_traces = self.root / "shared_traces"
        store = TraceStore(shared_traces)

        # Session active in wt2 writing relative `src/app.py` must NOT match commit in wt_main.
        _create_session(store, "sess-other-wt", cwd=wt2, written_files=["src/app.py"],
                        started_at=1000.0, write_marker=True, marker_suffix="-other")
        # Session active in wt_main/src writing relative `app.py` MUST match `src/app.py`.
        _create_session(store, "sess-subdir", cwd=repo / "src", written_files=["app.py"],
                        started_at=1100.0, write_marker=True)

        (repo / "src" / "app.py").write_text("v2\n", encoding="utf-8")
        _git(repo, "add", "src/app.py")
        _git(
            repo,
            "commit",
            "-m",
            "update app",
            env={"AGENT_STRACE_BIN": self.shim, "AGENT_TRACE_DIR": str(shared_traces)},
        )

        msg = _git(repo, "log", "-1", "--format=%B").stdout
        self.assertIn(f"{TRAILER_KEY}: sess-subdir", msg)
        self.assertNotIn("sess-other-wt", msg)

    def test_skips_amend_merge_cherry_pick_rebase_and_clean_revert(self):
        repo = _init_repo(self.root / "history_repo")
        install_git_trailer_hook(repo)
        (repo / "base.txt").write_text("base\n", encoding="utf-8")
        _git(repo, "add", "base.txt")
        _git(repo, "commit", "-m", "base")

        # Create a side branch commit with no trailer.
        _git(repo, "checkout", "-b", "side")
        (repo / "side.txt").write_text("side v1\n", encoding="utf-8")
        _git(repo, "add", "side.txt")
        _git(repo, "commit", "-m", "side commit")
        side_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

        _git(repo, "checkout", "main")
        (repo / "main.txt").write_text("main v1\n", encoding="utf-8")
        _git(repo, "add", "main.txt")
        _git(repo, "commit", "-m", "main commit")

        # Now start an active session that wrote every file in the repo.
        store = TraceStore(repo / ".agent-traces")
        _create_session(
            store,
            "sess-active",
            cwd=repo,
            written_files=["base.txt", "side.txt", "main.txt"],
            started_at=1000.0,
            write_marker=True,
        )
        env = {"AGENT_STRACE_BIN": self.shim}

        # 1. --amend must not add trailer.
        (repo / "main.txt").write_text("main v1 amended\n", encoding="utf-8")
        _git(repo, "add", "main.txt")
        _git(repo, "commit", "--amend", "--no-edit", env=env)
        self.assertNotIn(TRAILER_KEY, _git(repo, "log", "-1", "--format=%B").stdout)

        # 2. cherry-pick must not add trailer.
        _git(repo, "cherry-pick", side_sha, env=env)
        self.assertNotIn(TRAILER_KEY, _git(repo, "log", "-1", "--format=%B").stdout)

        # 3. Clean `git revert --no-edit` (no REVERT_HEAD) must not add trailer.
        picked_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "revert", "--no-edit", picked_sha, env=env)
        revert_msg = _git(repo, "log", "-1", "--format=%B").stdout
        self.assertIn("Revert ", revert_msg)
        self.assertNotIn(TRAILER_KEY, revert_msg)

        # 4. merge commit must not add trailer.
        _git(repo, "merge", "--no-ff", "-m", "merge side", "side", env=env)
        self.assertNotIn(TRAILER_KEY, _git(repo, "log", "-1", "--format=%B").stdout)

        # 5. rebase must not add trailer.
        _git(repo, "checkout", "side")
        _git(repo, "rebase", "main", env=env)
        self.assertNotIn(TRAILER_KEY, _git(repo, "log", "-1", "--format=%B").stdout)

    def test_append_trailers_comments_custom_comment_char_scissors_crlf_and_idempotency(self):
        # Interactive template with # comments and no subject yet.
        msg_file = self.root / "COMMIT_EDITMSG_empty"
        msg_file.write_bytes(b"\n# Please enter the commit message.\n# On branch main\n")
        added = append_session_trailers(msg_file, ["sess-1"])
        self.assertEqual(added, ["sess-1"])
        text = msg_file.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(f"{TRAILER_KEY}: sess-1\n\n# Please enter"))

        # Re-running on trailer-only body must deduplicate and not rewrite.
        mtime = msg_file.stat().st_mtime_ns
        self.assertEqual(append_session_trailers(msg_file, ["sess-1"]), [])
        self.assertEqual(msg_file.stat().st_mtime_ns, mtime)

        # Adding a second trailer to a trailer-only body keeps them contiguous.
        self.assertEqual(append_session_trailers(msg_file, ["sess-1", "sess-2"]), ["sess-2"])
        self.assertTrue(
            msg_file.read_text(encoding="utf-8").startswith(
                f"{TRAILER_KEY}: sess-1\n{TRAILER_KEY}: sess-2\n\n# Please enter"
            )
        )

        # Conventional commit subject `feat: ...` must be separated by a blank line.
        cc_file = self.root / "COMMIT_EDITMSG_conventional"
        cc_file.write_bytes(b"feat: add mul\n")
        self.assertEqual(append_session_trailers(cc_file, ["sess-cc"]), ["sess-cc"])
        self.assertEqual(
            cc_file.read_text(encoding="utf-8"),
            f"feat: add mul\n\n{TRAILER_KEY}: sess-cc\n",
        )

        # Custom commentChar `;` + scissors (`git commit -v`).
        v_file = self.root / "COMMIT_EDITMSG_verbose"
        v_file.write_bytes(
            (
                "feat: verbose commit\r\n"
                "\r\n"
                "; Please enter the commit message\r\n"
                "; ------------------------ >8 ------------------------\r\n"
                "; Do not modify below\r\n"
                "diff --git a/a.py b/a.py\r\n"
            ).encode("utf-8")
        )
        added = append_session_trailers(v_file, ["sess-v"], comment_char=";")
        self.assertEqual(added, ["sess-v"])
        raw = v_file.read_bytes()
        # Preserves CRLF line endings.
        self.assertIn(b"\r\n", raw)
        self.assertEqual(raw.replace(b"\r\n", b"").count(b"\n"), 0)
        decoded = raw.decode("utf-8")
        trailer_pos = decoded.index(f"{TRAILER_KEY}: sess-v")
        comment_pos = decoded.index("; Please enter")
        scissors_pos = decoded.index(">8")
        self.assertLess(trailer_pos, comment_pos)
        self.assertLess(comment_pos, scissors_pos)

    def test_cli_hook_prepare_commit_msg_arg_validation_and_never_blocks(self):
        # 0 args -> exit 2
        with patch.object(sys, "argv", ["agent-strace", "hook", "prepare-commit-msg"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                main()
            self.assertEqual(ctx.exception.code, 2)

        # 4 args -> exit 2
        with patch.object(
            sys, "argv", ["agent-strace", "hook", "prepare-commit-msg", "a", "b", "c", "d"]
        ):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                main()
            self.assertEqual(ctx.exception.code, 2)

        # Extra positional args on standard agent event -> exit 2
        with patch.object(sys, "argv", ["agent-strace", "hook", "session-start", "unexpected"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                main()
            self.assertEqual(ctx.exception.code, 2)

        # Internal failure in prepare_commit_msg still exits 0 and does not read stdin.
        with (
            patch.object(sys, "argv", ["agent-strace", "hook", "prepare-commit-msg", "COMMIT_EDITMSG"]),
            patch("agent_trace.git_trailer.prepare_commit_msg", side_effect=RuntimeError("boom")),
        ):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                main()
            self.assertEqual(ctx.exception.code, 0)
            self.assertIn("boom", err.getvalue())


@unittest.skipUnless(GIT, "git is not installed")
class ReviewAndBlameIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.shim = _make_shim(self.root / "bin")

    def test_cross_branch_cherry_pick_strong_link_and_no_false_pr_files_not_written(self):
        repo = _init_repo(self.root / "cherry_repo")
        (repo / "init.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", "init.py")
        _git(repo, "commit", "-m", "initial")

        # Create session 10 days ago on branch `origin-work` (well outside 24h PR window).
        store = TraceStore(repo / ".agent-traces")
        old_ts = time.time() - 10 * 86400
        _create_session(
            store,
            "sess-cross-branch",
            cwd=repo,
            written_files=["feature.py"],
            started_at=old_ts,
            ended_at=old_ts + 30.0,
            branch="origin-work",
            prompt="Implement feature.py",
        )

        # Commit on `origin-work` with trailer, then cherry-pick to `release`.
        _git(repo, "checkout", "-b", "origin-work")
        (repo / "feature.py").write_text("def feat():\n    return 42\n", encoding="utf-8")
        _git(repo, "add", "feature.py")
        _git(
            repo,
            "commit",
            "-m",
            f"feat: cross branch\n\n{TRAILER_KEY}: sess-cross-branch",
        )
        orig_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

        _git(repo, "checkout", "-b", "release", "main")
        _git(repo, "cherry-pick", orig_sha)

        with _chdir(repo):
            changed = pr_changed_files("main..HEAD")
            unknowns: list[UnknownTrailerSession] = []
            linked = link_sessions(
                store,
                branch="release",
                changed_files=changed,
                commits="main..HEAD",
                cwd=repo,
                unknown_trailers=unknowns,
            )
            self.assertEqual(unknowns, [])
            self.assertEqual([(item.session_id, item.link) for item in linked], [
                ("sess-cross-branch", TRAILER_LINK),
            ])
            self.assertIn("feature.py", linked[0].written or frozenset())

            # Full CLI review with --strict-links keeps commit_trailer as strong link.
            parser = build_parser()
            args = parser.parse_args([
                "--trace-dir", str(repo / ".agent-traces"),
                "review", "--commits", "main..HEAD", "--strict-links", "--format", "json",
            ])
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cmd_review(args)
            self.assertEqual((rc, err.getvalue()), (0, ""))
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["evidence"], "linked")
            self.assertEqual(
                payload["sessions"],
                [{"session_id": "sess-cross-branch", "link": TRAILER_LINK}],
            )
            self.assertEqual(payload["refused_sessions"], [])
            self.assertNotIn("unknown_trailer_sessions", payload)

            scope_finding = next(f for f in payload["findings"] if f["name"] == "scope")
            self.assertEqual(scope_finding["facts"]["pr_files_not_written"], [])
            self.assertEqual(scope_finding["facts"]["pr_files_not_written_count"], 0)

    def test_fully_trailered_range_preserves_branch_and_file_overlap(self):
        repo = _init_repo(self.root / "covered")
        _git(repo, "commit", "--allow-empty", "-m", "base")
        _git(repo, "checkout", "-b", "feature")
        (repo / "feature.py").write_text("change\n")
        _git(repo, "add", "feature.py")
        _git(repo, "commit", "-m", f"change\n\n{TRAILER_KEY}: sess-trailer")
        now = time.time()
        with _chdir(repo):
            changed = pr_changed_files("main..HEAD")
            for branch, expected in (("feature", "branch"), ("", "file_overlap")):
                with self.subTest(expected=expected):
                    store = TraceStore(self.root / expected)
                    _create_session(store, "sess-trailer", cwd=repo, written_files=["feature.py"],
                                    branch="other", started_at=now - 300, ended_at=now - 200)
                    _create_session(store, "sess-independent", cwd=repo, written_files=["feature.py"],
                                    branch=branch, started_at=now - 100, ended_at=now - 30)
                    linked = link_sessions(store, branch="feature", changed_files=changed, commits="main..HEAD")
                    self.assertEqual([(s.session_id, s.link) for s in linked],
                                     [("sess-trailer", TRAILER_LINK), ("sess-independent", expected)])

    def test_wrong_commit_and_unknown_ids_keep_branch_and_downgrade_evidence(self):
        repo = _init_repo(self.root / "forged")
        _git(repo, "commit", "--allow-empty", "-m", "base")
        _git(repo, "checkout", "-b", "feature")
        store = TraceStore(repo / ".agent-traces")
        now = time.time()
        for sid, paths, branch in (("sess-A", ["feature.py", "other.py"], "feature"),
                                   ("sess-B", ["other.py"], "other")):
            _create_session(store, sid, cwd=repo, written_files=paths, branch=branch,
                            prompt="Edit feature.py and other.py", end_event=True,
                            started_at=now - 100, ended_at=now - 30)
        # B wrote a file in the range, but not in the commit that names it.
        (repo / "other.py").write_text("other\n")
        _git(repo, "add", "other.py")
        _git(repo, "commit", "-m", "other")
        (repo / "feature.py").write_text("feature\n")
        _git(repo, "add", "feature.py")
        ids = ["sess-B", *(f"missing-{i}" for i in range(6))]
        trailers = "\n".join(f"{TRAILER_KEY}: {sid}" for sid in ids)
        _git(repo, "commit", "-m", f"feature\n\n{trailers}")
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        with _chdir(repo):
            parser = build_parser()

            def render(fmt):
                args = parser.parse_args([
                    "--trace-dir", str(store.base_dir), "review", "--commits", "main..HEAD",
                    "--strict-links", "--format", fmt,
                ])
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cmd_review(args), 0, out.getvalue())
                return out.getvalue()

            payload = json.loads(render("json"))
            self.assertEqual(payload["sessions"], [{"session_id": "sess-A", "link": "branch"}])
            self.assertEqual(payload["unknown_trailer_sessions"],
                             [{"session_id": sid, "commits": [head]} for sid in ids])
            evidence = next(f for f in payload["findings"] if f["name"] == "evidence")
            self.assertEqual(evidence["facts"]["sessions"][0]["status"], "healthy", evidence)
            self.assertEqual(evidence["status"], "partial")
            text = render("text")
            self.assertEqual(text.count("Unknown:"), 5)
            self.assertIn("+2 more", text.split("Evidence:")[0])
            section = render("markdown").split("**Unknown trailer sessions**", 1)[1].split("\n\n", 2)[1]
            self.assertIn("- `sess-B`: ", section)
            self.assertIn("+2 more", section)
            for preview in (text, section):
                self.assertNotIn("missing-4", preview)
                self.assertNotIn("missing-5", preview)

    def test_multi_commit_merge_with_strong_links_only_never_weak(self):
        repo = _init_repo(self.root / "multi_repo")
        (repo / "base.py").write_text("b = 0\n", encoding="utf-8")
        _git(repo, "add", "base.py")
        _git(repo, "commit", "-m", "base")

        _git(repo, "checkout", "-b", "feat/multi")
        store = TraceStore(repo / ".agent-traces")
        now = time.time()
        _create_session(
            store, "sess-trailer", cwd=repo, written_files=["one.py"],
            started_at=now - 120, ended_at=now - 100, branch="other-branch",
        )
        _create_session(
            store, "sess-branch-strong", cwd=repo, written_files=["two.py"],
            started_at=now - 60, ended_at=now - 30, branch="feat/multi",
        )

        # Commit 1 has known trailer; Commit 2 has no trailer.
        (repo / "one.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", "one.py")
        _git(repo, "commit", "-m", f"part 1\n\n{TRAILER_KEY}: sess-trailer")

        (repo / "two.py").write_text("y = 2\n", encoding="utf-8")
        _git(repo, "add", "two.py")
        _git(repo, "commit", "-m", "part 2 without trailer")

        with _chdir(repo):
            changed = pr_changed_files("main..HEAD")
            linked = link_sessions(
                store, branch="feat/multi", changed_files=changed, commits="main..HEAD", cwd=repo
            )
            self.assertEqual(
                [(item.session_id, item.link) for item in linked],
                [("sess-trailer", TRAILER_LINK), ("sess-branch-strong", "branch")],
            )

            # When branch has only a weak candidate, it must NOT be merged in to downgrade evidence.
            store_weak = TraceStore(self.root / "weak_traces")
            _create_session(
                store_weak, "sess-trailer", cwd=repo, written_files=["one.py"],
                started_at=now - 120, ended_at=now - 100, branch="other-branch",
            )
            _create_session(
                store_weak, "sess-weak-other", cwd=repo, written_files=["two.py"],
                started_at=now - 50, ended_at=now - 40, branch="unrelated-branch",
            )
            linked_weak = link_sessions(
                store_weak, branch="feat/multi", changed_files=changed, commits="main..HEAD", cwd=repo
            )
            self.assertEqual(
                [(item.session_id, item.link) for item in linked_weak],
                [("sess-trailer", TRAILER_LINK)],
            )

    def test_unknown_and_malformed_trailers_reported_not_trusted_and_do_not_fail_default_or_disclosure(self):
        repo = _init_repo(self.root / "unknown_repo")
        (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
        _git(repo, "add", "a.py")
        _git(repo, "commit", "-m", "base")

        # Store has a session `abcdef123456`; commit trailer has prefix `abcdef` (must NOT prefix-match),
        # plus traversal `../escape`, path `a/b`, empty value, and ANSI escape sequence.
        store = TraceStore(repo / ".agent-traces")
        _create_session(
            store, "abcdef123456", cwd=repo, written_files=["unrelated.py"],
            started_at=time.time() - 3600, ended_at=time.time() - 3500, branch="other",
        )

        # Also test prose line outside trailer block is ignored.
        valid_prose, bad_prose = extract_session_trailers(
            f"subject\n\n{TRAILER_KEY}: should-ignore-prose\n\nbody paragraph\n"
        )
        self.assertEqual((valid_prose, bad_prose), ([], []))

        _git(repo, "checkout", "-b", "feat/unknown")
        (repo / "a.py").write_text("a = 2\n", encoding="utf-8")
        _git(repo, "add", "a.py")
        commit_msg = (
            "feat: forged trailers\n\n"
            f"{TRAILER_KEY}: abcdef\n"
            f"{TRAILER_KEY}: ../escape\n"
            f"{TRAILER_KEY}: a/b\n"
            f"{TRAILER_KEY}: \n"
            f"{TRAILER_KEY}: bad\x1b[31mred\n"
        )
        _git(repo, "commit", "-m", commit_msg)

        # Test against an empty store (no local sessions at all) and strict-links + disclosure check.
        empty_store_dir = self.root / "empty_traces"
        empty_store_dir.mkdir()
        parser = build_parser()
        with _chdir(repo):
            for fmt in ("text", "markdown", "json"):
                args = parser.parse_args([
                    "--trace-dir", str(empty_store_dir),
                    "review", "--commits", "main..HEAD", "--strict-links",
                    "--disclosure", "check", "--format", fmt,
                ])
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cmd_review(args)
                self.assertEqual((rc, err.getvalue()), (0, ""), f"format={fmt}")
                rendered = out.getvalue()
                if fmt == "text":
                    self.assertIn("Unknown:", rendered)
                    self.assertIn("abcdef", rendered)
                    self.assertNotIn("\x1b[31m", rendered)
                elif fmt == "markdown":
                    self.assertIn("**Unknown trailer sessions**", rendered)
                    self.assertNotIn("**Linked sessions**", rendered)
                    self.assertIn("`abcdef`", rendered)
                    self.assertNotIn("\x1b[31m", rendered)
                else:
                    payload = json.loads(rendered)
                    self.assertEqual(payload["sessions"], [])
                    self.assertEqual(payload["refused_sessions"], [])
                    self.assertEqual(payload["result"], "pass")
                    self.assertEqual(payload["disclosure"]["state"], "not_compared")
                    unknown_ids = [u["session_id"] for u in payload["unknown_trailer_sessions"]]
                    self.assertIn("abcdef", unknown_ids)
                    self.assertIn("../escape", unknown_ids)
                    self.assertIn("a/b", unknown_ids)
                    self.assertIn("<empty>", unknown_ids)
                    ev = next(f for f in payload["findings"] if f["name"] == "evidence")
                    self.assertIn("unknown_trailer_sessions", ev["facts"])

            # Verify prefix `abcdef` is also treated as unknown against the store holding `abcdef123456`.
            known, unknowns = resolve_commit_trailers(
                store, commits="main..HEAD", cwd=repo
            )
            self.assertEqual(known, {})
            self.assertIn("abcdef", [u.session_id for u in unknowns])

            # Verify pr-comment --review --dry-run and MCP _tool_review carry unknown trailers.
            pr_args = parser.parse_args([
                "--trace-dir", str(empty_store_dir),
                "pr-comment", "--review", "--commits", "main..HEAD", "--strict-links", "--dry-run",
            ])
            pr_out, pr_err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(pr_out), contextlib.redirect_stderr(pr_err):
                pr_rc = cmd_pr_comment(pr_args)
            self.assertEqual(pr_rc, 0)
            self.assertIn("**Unknown trailer sessions**", pr_out.getvalue())

            empty_store = TraceStore(empty_store_dir)
            mcp_json = json.loads(_tool_review(empty_store, {"commits": "main..HEAD", "format": "json"}))
            self.assertEqual(mcp_json["sessions"], [])
            self.assertTrue(mcp_json["unknown_trailer_sessions"])

            mcp_md = _tool_review(empty_store, {"commits": "main..HEAD", "format": "markdown"})
            self.assertIn("**Unknown trailer sessions**", mcp_md)

    def test_link_sessions_backwards_compat_plain_list_and_default_commits_none(self):
        repo = _init_repo(self.root / "compat_repo")
        (repo / "x.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", "x.py")
        _git(repo, "commit", "-m", f"commit with trailer\n\n{TRAILER_KEY}: unknown-id")

        store = TraceStore(repo / ".agent-traces")
        with _chdir(repo):
            # Default commits=None does not scan commit trailers.
            unknowns: list[UnknownTrailerSession] = []
            linked = link_sessions(store, branch="main", changed_files=["x.py"], unknown_trailers=unknowns)
            self.assertEqual(linked, [])
            self.assertEqual(unknowns, [])

            # Explicit commits="" with plain list changed_files scans HEAD without AttributeError.
            linked2 = link_sessions(
                store, branch="main", changed_files=["x.py"], commits="", cwd=repo, unknown_trailers=unknowns
            )
            self.assertEqual(linked2, [])
            self.assertEqual([u.session_id for u in unknowns], ["unknown-id"])

    def test_blame_reads_hook_generated_multiple_trailers(self):
        repo = _init_repo(self.root / "blame_repo")
        install_git_trailer_hook(repo)
        store = TraceStore(repo / ".agent-traces")

        _create_session(
            store, "sess-blame-1", cwd=repo, written_files=["calc.py"],
            started_at=1000.0, write_marker=True, marker_suffix="-1",
            prompt="Add multiply helper",
        )
        _create_session(
            store, "sess-blame-2", cwd=repo, written_files=["calc.py"],
            started_at=2000.0, write_marker=True, marker_suffix="-2",
            prompt="Refine multiply helper",
        )

        (repo / "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
        _git(repo, "add", "calc.py")
        _git(repo, "commit", "-m", "feat: add mul", env={"AGENT_STRACE_BIN": self.shim})

        blamed_line = blame_line(str(repo / "calc.py"), 2)
        self.assertEqual(blamed_line.trailers, ("sess-blame-1", "sess-blame-2"))
        result = blame(store, str(repo / "calc.py"), 2)
        self.assertEqual(result.link, TRAILER_LINK)
        self.assertIn(result.session_id, {"sess-blame-1", "sess-blame-2"})


if __name__ == "__main__":
    unittest.main()
