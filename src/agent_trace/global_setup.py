"""File writing and reports for ``setup --global``, ``--disable-here`` and ``--enable-here``.

``cli.py`` owns the agent config paths and the hook configs, and passes them
in, so this module does not import the CLI.
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from .global_scope import (
    GIT_CONFIG_KEY,
    SCOPE_ENV,
    ScopeError,
    _read_json,
    _strings,
    decide,
    git_root,
    is_agent_strace_hook_command,
    is_project_hook_command,
    is_user_scope_command,
    load_settings,
    project_copy,
    run_git,
    settings_path,
)

BACKUP_SUFFIX = ".agent-strace.bak"
_OPENCODE_USER_ARGS = '"--scope", "user"'
_CLOUD_SCRIPT = "agent-strace-cloud.sh"


class SetupError(Exception):
    """A user config file cannot be merged, so setup writes nothing."""


# ---------------------------------------------------------------------------
# Merging hooks into a user config file
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class HookFilePlan:
    path: Path  # the file to write, with symlinks resolved
    text: str
    replaced: int  # agent-strace handlers taken out
    existed: bool
    unchanged: bool


def _drop_agent_strace(hooks: dict, grouped: bool) -> int:
    """Remove agent-strace handlers in place and return how many went.

    A group or event list is removed only when this emptied it.
    """
    removed = 0
    for event in list(hooks):
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        kept = []
        dropped_here = 0
        for entry in entries:
            if grouped:
                handlers = entry.get("hooks") if isinstance(entry, dict) else None
                if isinstance(handlers, list):
                    others = [
                        handler for handler in handlers
                        if not (isinstance(handler, dict) and is_agent_strace_hook_command(handler.get("command")))
                    ]
                    gone = len(handlers) - len(others)
                    if gone:
                        dropped_here += gone
                        if not others:
                            continue
                        entry["hooks"] = others
                kept.append(entry)
            elif isinstance(entry, dict) and is_agent_strace_hook_command(entry.get("command")):
                dropped_here += 1
            else:
                kept.append(entry)
        if dropped_here:
            removed += dropped_here
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    return removed


def plan_hook_merge(path: Path, config: dict, grouped: bool) -> HookFilePlan:
    """Plan a merge of *config*'s hooks into the JSON file at *path*.

    Keeps every other key and every hook that does not run agent-strace, and
    replaces the agent-strace hooks already there. *grouped* is True for the
    Claude Code layout (event -> groups -> hooks) and False for Cursor's
    (event -> hooks). Raises SetupError when the file cannot be merged.
    Writes nothing.
    """
    target = Path(os.path.realpath(path))
    try:
        original = target.read_text(encoding="utf-8")
        existed = True
    except FileNotFoundError:
        original, existed = "", False
    except (OSError, ValueError) as exc:
        raise SetupError(f"Cannot read {path}: {exc}.") from exc
    if original.strip():
        try:
            data = json.loads(original)
        except (ValueError, RecursionError) as exc:
            raise SetupError(f"{path} is not valid JSON ({exc}). Fix it, then run setup again.") from exc
        if not isinstance(data, dict):
            raise SetupError(f"{path} must hold a JSON object.")
    else:
        data = {}
    before = copy.deepcopy(data)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SetupError(f'{path}: "hooks" must be an object.')
    for event in config["hooks"]:
        if event in hooks and not isinstance(hooks[event], list):
            raise SetupError(f'{path}: hooks "{event}" must be a list.')
    replaced = _drop_agent_strace(hooks, grouped)
    for event, entries in config["hooks"].items():
        hooks.setdefault(event, []).extend(copy.deepcopy(entries))
    for key, value in config.items():
        if key != "hooks":
            data.setdefault(key, value)
    return HookFilePlan(
        path=target,
        text=json.dumps(data, indent=2) + "\n",
        replaced=replaced,
        existed=existed,
        unchanged=existed and data == before,
    )


def write_hook_file(plan: HookFilePlan) -> tuple[Path | None, bool]:
    """Write a planned file. Returns (backup path, whether this run created it).

    The first run that changes an existing file copies it to
    ``<name>.agent-strace.bak``; later runs keep that copy.
    """
    from .fileutil import write_atomic

    if plan.unchanged:
        return None, False
    plan.path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    created = False
    if plan.existed:
        backup = plan.path.with_name(plan.path.name + BACKUP_SUFFIX)
        original = plan.path.read_bytes()
        mode = plan.path.stat().st_mode & 0o777
        try:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        except FileExistsError:
            pass
        else:
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(original)
            except BaseException:
                backup.unlink(missing_ok=True)
                raise
            created = True
    write_atomic(plan.path, plan.text)
    return backup, created


# ---------------------------------------------------------------------------
# setup --disable-here / --enable-here
# ---------------------------------------------------------------------------

def _folder_rule_example(folder: Path) -> str:
    return json.dumps({"folders": {str(folder): {"enabled": False}}}, indent=2)


def _git_error(proc, action: str) -> str:
    if proc is None:
        return f"cannot {action}: git is not installed"
    detail = (proc.stderr.strip().splitlines() or [f"exit {proc.returncode}"])[0]
    return f"cannot {action}: {detail}"


def disable_here(cwd: Path, err: TextIO) -> int:
    """Turn off ``setup --global`` hooks for the git repository holding *cwd*."""
    cwd = cwd.resolve()
    root = git_root(cwd)
    if root is None:
        err.write(
            f"{cwd} is not in a git repository. Global hooks already skip it unless "
            f"{SCOPE_ENV}=all is set. To turn them off for a folder anyway, add a folders "
            f"rule to {settings_path()}:\n\n{_folder_rule_example(cwd)}\n"
        )
        return 1
    try:
        proc = run_git(cwd, "config", "--local", GIT_CONFIG_KEY, "false")
        if proc is None or proc.returncode != 0:
            err.write(f"Setup failed: {_git_error(proc, f'set {GIT_CONFIG_KEY}')}\n")
            return 1
        decision = decide(cwd, root)
    except ScopeError as exc:
        err.write(f"Setup failed: {exc}\n")
        return 1
    if decision.enabled:
        err.write(
            f"Set {GIT_CONFIG_KEY}=false in the local git config of {root}, but {decision.rule} "
            "takes precedence, so global hooks still record here.\n"
        )
        return 1
    err.write(
        f"Global agent-strace hooks are off in {root} and every worktree of this clone "
        f"(git config --local {GIT_CONFIG_KEY} false).\n"
        "Project hooks, plugins and managed hooks still record.\n"
        "Turn them back on with: agent-strace setup --enable-here\n"
    )
    return 0


def enable_here(cwd: Path, err: TextIO) -> int:
    """Turn ``setup --global`` hooks back on for the git repository holding *cwd*."""
    cwd = cwd.resolve()
    root = git_root(cwd)
    try:
        if root is None:
            decision = decide(cwd, None)
            if not decision.enabled:
                err.write(
                    f"{cwd} is not in a git repository, and {decision.rule} turns global hooks "
                    "off here. Remove or change that rule.\n"
                )
            else:
                err.write(
                    f"{cwd} is not in a git repository. Global hooks record only inside one, "
                    f"unless {SCOPE_ENV}=all is set.\n"
                )
            return 1
        proc = run_git(cwd, "config", "--local", "--unset-all", GIT_CONFIG_KEY)
        # Exit 5: the key was not set.
        if proc is None or proc.returncode not in (0, 5):
            err.write(f"Setup failed: {_git_error(proc, f'unset {GIT_CONFIG_KEY}')}\n")
            return 1
        decision = decide(cwd, root)
        override = ""
        if not decision.enabled:
            override = decision.rule
            proc = run_git(cwd, "config", "--local", GIT_CONFIG_KEY, "true")
            if proc is None or proc.returncode != 0:
                err.write(f"Setup failed: {_git_error(proc, f'set {GIT_CONFIG_KEY}')}\n")
                return 1
            decision = decide(cwd, root)
    except ScopeError as exc:
        err.write(f"Setup failed: {exc}\n")
        return 1
    if not decision.enabled:
        err.write(
            f"Global hooks are still off in {root}: {decision.rule} takes precedence over "
            "the local git config. Remove or change it.\n"
        )
        return 1
    err.write(f"Global agent-strace hooks are on in {root}.\n")
    if override:
        err.write(f"Set {GIT_CONFIG_KEY}=true in the local git config to override {override}.\n")
    return 0


# ---------------------------------------------------------------------------
# setup --verify --global
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AgentSources:
    """Where one agent's agent-strace hooks can come from, outside the project."""

    provider: str
    name: str
    user_files: tuple[Path, ...] = ()
    plugins: tuple[str, ...] = ()
    managed_files: tuple[Path, ...] = ()


def _hook_commands(path: Path) -> list[str]:
    """Return the agent-strace hook commands in a config file, or an OpenCode plugin marker."""
    if path.suffix == ".js":
        from .opencode_setup import GENERATED_MARKER

        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        if GENERATED_MARKER not in text:
            return []
        return ["agent-strace hook --scope user" if _OPENCODE_USER_ARGS in text else "agent-strace hook "]
    data = _read_json(path)
    hooks = data.get("hooks") if isinstance(data, dict) else None
    return [text for text in _strings(hooks) if is_agent_strace_hook_command(text)]


def has_user_scope_hooks(path: Path) -> bool:
    """Return True when the file holds hooks written by ``setup --global``."""
    return any(is_user_scope_command(command) for command in _hook_commands(path))


def _cloud_hooks_file(root: Path | None) -> Path | None:
    if root is None:
        return None
    try:
        paths = sorted((root / ".github" / "hooks").glob("*.json"))
    except OSError:
        return None
    for path in paths:
        data = _read_json(path)
        hooks = data.get("hooks") if isinstance(data, dict) else None
        if any(_CLOUD_SCRIPT in text for text in _strings(hooks)):
            return path
    return None


def _join(paths) -> str:
    return ", ".join(str(path) for path in paths)


def scope_report(cwd: Path, agents: list[AgentSources], out: TextIO, err: TextIO) -> int:
    """Print which agent-strace hooks record in *cwd*, per agent.

    Returns 1 when the opt-out rules cannot be read (global hooks then record
    nothing), else 0.
    """
    cwd = cwd.resolve()
    root = git_root(cwd)
    status = 0
    rule_reason = None
    error = None
    settings_line = ""
    decision = None
    try:
        settings = load_settings()
        if settings.repos or settings.folders:
            settings_line = (
                f"{settings.path} ({len(settings.repos)} repos rules, {len(settings.folders)} folders rules)"
            )
        elif settings.path.exists():
            settings_line = f"{settings.path} (no rules)"
        else:
            settings_line = f"{settings.path} (not found)"
        decision = decide(cwd, root, settings)
    except ScopeError as exc:
        status = 1
        error = str(exc)
        settings_line = settings_line or str(settings_path())
        rule_reason = f"not recording: {exc}"
    if decision is not None and not decision.enabled:
        rule_reason = f"disabled by {decision.rule}"

    def off_reason(scope_env: str) -> str | None:
        if rule_reason:
            return rule_reason
        if root is None and os.environ.get(scope_env) != "all":
            return "outside a git repository"
        return None

    # The OpenCode plugin applies the git rule itself.
    reasons = {"opencode": off_reason("AGENT_STRACE_OPENCODE_SCOPE")}
    here_reason = off_reason(SCOPE_ENV)
    if here_reason is None:
        here = "on" + (f" ({decision.rule})" if decision is not None and decision.rule else "")
    else:
        here = f"off, {here_reason}"

    from .git_trailer import format_git_trailer_status, verify_git_trailer_hook

    trailer_summary = format_git_trailer_status(verify_git_trailer_hook(cwd))
    lines = [
        f"Global hook scope for {cwd}",
        f"repository: {root if root is not None else 'not a git repository'}",
        f"settings:   {settings_line}",
        f"global:     {here}",
        f"git trailer: {trailer_summary}",
        "",
    ]
    warnings: list[str] = []
    width = max(len(agent.name) for agent in agents) + 2
    user_copilot = False
    for agent in agents:
        global_files = []
        user_files = []
        commands_by_file = {}
        for path in agent.user_files:
            commands = _hook_commands(path)
            if not commands:
                continue
            commands_by_file[path] = commands
            if any(is_user_scope_command(command) for command in commands):
                global_files.append(path)
            if any(is_project_hook_command(command) for command in commands):
                user_files.append(path)
        managed = [path for path in agent.managed_files if _hook_commands(path)]
        project = project_copy(agent.provider, cwd, root)
        states = []
        global_records = False
        if global_files:
            reason = reasons.get(agent.provider, here_reason)
            if project is not None:
                states.append(f"project ({project}), shadowing global")
            elif reason:
                states.append(f"global ({_join(global_files)}), {reason}")
            else:
                states.append(f"global ({_join(global_files)})")
                global_records = True
        elif project is not None:
            states.append(f"project ({project})")
        states += [f"user-level, not global ({path})" for path in user_files]
        states += [f"plugin {plugin}" for plugin in agent.plugins]
        states += [f"managed ({path})" for path in managed]
        lines.append(f"{agent.name:<{width}}{'; '.join(states) or 'not installed'}")

        others = (
            [f"the user-level hooks in {path}" for path in user_files]
            + [f"the plugin {plugin}" for plugin in agent.plugins]
            + [f"the managed hooks in {path}" for path in managed]
        )
        if global_records and others:
            warnings.append(
                f"{agent.name}: the global hooks and {' and '.join(others)} both run here. The global "
                "copy drops an event the other copy recorded moments before, but the first events in "
                "a new trace store can be recorded twice. Keep one."
            )
        elif project is not None and others and not (
            agent.provider == "claude"
            and not agent.plugins
            and not managed
            and all(
                set(commands_by_file[path]) == set(_hook_commands(project))
                for path in user_files
            )
        ):
            warnings.append(
                f"{agent.name} runs the project hooks in {project} and {' and '.join(others)}, "
                "so it can record each event twice."
            )
        if agent.provider == "copilot" and (global_files or user_files):
            user_copilot = True

    cloud = _cloud_hooks_file(root)
    if cloud is not None and user_copilot:
        warnings.append(
            f"This repository commits the Copilot cloud agent hooks ({cloud}). Copilot CLI runs them "
            "in local sessions too, and they record to /tmp/agent-strace-traces (or $AGENT_TRACE_DIR), "
            "not to this repository's .agent-traces/. Global Copilot hooks step aside here; "
            "user-level ones that are not global also run, so each event is recorded twice."
        )

    out.write("\n".join(lines) + "\n")
    if error:
        err.write(f"Global hooks record nothing until this is fixed: {error}\n")
    for warning in warnings:
        err.write(f"Warning: {warning}\n")
    return status
