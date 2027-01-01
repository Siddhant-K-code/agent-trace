"""Rules for hooks installed by ``agent-strace setup --global``.

``setup --global`` writes user-level hooks whose command carries a hidden
``--scope user`` argument. Before such a hook records anything,
``hook_main`` calls ``user_scope_skip_reason``. The hook stays quiet outside a
git repository, in a repository or folder the user opted out of, and where
the repository has its own agent-strace hooks for the same agent. Hooks
without the argument (project hooks, plugins, managed hooks and anything
written by hand) never consult these rules and behave as before.

Opt-outs, from most to least specific:

1. ``agent-trace.enabled`` in the repository's git config (local or worktree
   scope), set by ``setup --disable-here`` and ``--enable-here``.
2. ``repos`` rules in ``~/.config/agent-trace/settings.json``, keyed by the
   normalized origin URL, so one rule covers every clone and worktree.
3. ``folders`` rules in the same file.
4. ``agent-trace.enabled`` in global or system git config.

The module also holds the duplicate backstop for agents that run a user and
a project copy of the hooks side by side.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, ContextManager

USER_SCOPE = "user"
SCOPE_ENV = "AGENT_STRACE_SCOPE"
GIT_CONFIG_KEY = "agent-trace.enabled"
DEDUPE_FILE = ".recent-hook-events.json"

_GIT_TIMEOUT = 5.0
_SSH_TIMEOUT = 2.0
# A user-scope event matching a project-copy event this recent is the same event.
_DEDUPE_WINDOW = 5.0
# How long a provider counts as having a project copy in a store after its
# last project event, and how long a user-scope event waits for that copy.
_PROJECT_ACTIVE = 3600.0
_DEDUPE_WAIT = 0.5
_DEDUPE_POLL = 0.025
_MAX_EVENTS = 1000

_HOOK_TEXT = "agent-strace hook "
_USER_SCOPE_RE = re.compile(r"(?:^|\s)--scope(?:\s+|=)user(?=\s|$)")
_CLOUD_SCRIPT = "agent-strace-cloud.sh"
_OPENCODE_USER_ARGS = '"--scope", "user"'
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$", re.DOTALL)
_SCP_RE = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>.*)$", re.DOTALL)
_SSH_SCHEMES = frozenset({"ssh", "git+ssh", "ssh+git"})
# Hosts that serve SSH on port 443 under another name.
_SSH_HOST_ALIASES = {
    "ssh.github.com": "github.com",
    "altssh.gitlab.com": "gitlab.com",
    "altssh.bitbucket.org": "bitbucket.org",
}
# Git variables that would point ``git -C <cwd>`` at another repository.
_GIT_REPO_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")


class ScopeError(Exception):
    """An opt-out source could not be read, so user-level hooks must not record."""


def is_agent_strace_hook_command(command: object) -> bool:
    """Return True for any agent-strace hook command, with or without ``--scope user``."""
    return isinstance(command, str) and _HOOK_TEXT in command


def is_user_scope_command(command: object) -> bool:
    """Return True for an agent-strace hook command installed by ``setup --global``."""
    return isinstance(command, str) and _HOOK_TEXT in command and bool(_USER_SCOPE_RE.search(command))


def is_project_hook_command(command: object) -> bool:
    """Return True for an agent-strace hook command without ``--scope user``."""
    return isinstance(command, str) and _HOOK_TEXT in command and not _USER_SCOPE_RE.search(command)


# ---------------------------------------------------------------------------
# Settings file
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Settings:
    path: Path
    repos: dict[str, bool] = field(default_factory=dict)
    folders: tuple[tuple[Path, bool, str], ...] = ()


def settings_path() -> Path:
    """Return ``$XDG_CONFIG_HOME/agent-trace/settings.json``, else ``~/.config/...``."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".config"
    return base / "agent-trace" / "settings.json"


def normalize_repo_key(key: str) -> str | None:
    """Normalize a ``repos`` key: an origin URL or a bare ``host/owner/repo``."""
    key = key.strip()
    if not key or key[0] in "/~.\\":
        return None
    if _SCHEME_RE.match(key) or ":" in key:
        return normalize_origin(key, resolve_host=None)
    return _join_host_path(*key.partition("/")[::2])


def load_settings(path: Path | None = None) -> Settings:
    """Read the opt-out rules. A missing file has none; any other problem raises ScopeError."""
    path = settings_path() if path is None else path
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Settings(path)
    except (OSError, ValueError) as exc:
        raise ScopeError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ScopeError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ScopeError(f"{path} must hold a JSON object")
    repos: dict[str, bool] = {}
    for key, enabled in _rules(path, data, "repos"):
        normalized = normalize_repo_key(key)
        if normalized is None:
            raise ScopeError(
                f'{path}: repos key "{key}" is not a repository URL or host/owner/repo; '
                "put folders under \"folders\""
            )
        # Two keys for one repository that disagree: the opt-out wins.
        repos[normalized] = repos.get(normalized, True) and enabled
    folders = []
    for key, enabled in _rules(path, data, "folders"):
        folder = Path(os.path.expanduser(key))
        if not folder.is_absolute():
            raise ScopeError(f'{path}: folders key "{key}" must be an absolute path or start with ~')
        try:
            folder = folder.resolve()
        except (OSError, RuntimeError) as exc:
            raise ScopeError(f'{path}: cannot resolve folders key "{key}": {exc}') from exc
        folders.append((folder, enabled, key))
    return Settings(path, repos, tuple(folders))


def _rules(path: Path, data: dict, section: str) -> list[tuple[str, bool]]:
    value = data.get(section, {})
    if not isinstance(value, dict):
        raise ScopeError(f'{path}: "{section}" must be an object')
    rules = []
    for key, rule in value.items():
        if not isinstance(rule, dict) or not isinstance(rule.get("enabled"), bool):
            raise ScopeError(f'{path}: {section} "{key}" needs "enabled": true or false')
        rules.append((key, rule["enabled"]))
    return rules


# ---------------------------------------------------------------------------
# Git
# ---------------------------------------------------------------------------

def git_root(start: Path) -> Path | None:
    """Return the nearest directory at or above *start* that holds ``.git``."""
    for directory in (start, *start.parents):
        try:
            if os.path.lexists(directory / ".git"):
                return directory
        except (OSError, ValueError):
            return None
    return None


def _git_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in _GIT_REPO_ENV}


def run_git(cwd: Path, *args: str):
    """Run git in *cwd* and return the CompletedProcess.

    Returns None when git is not installed and raises ScopeError when it
    cannot run or times out.
    """
    import subprocess  # only global hooks and setup pay for this import

    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT,
            stdin=subprocess.DEVNULL,
            env=_git_env(),
        )
    except FileNotFoundError:
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        raise ScopeError(f"git {' '.join(args[:2])} failed: {exc}") from exc


@dataclass(frozen=True)
class GitSetting:
    enabled: bool
    scope: str  # local, worktree, global, system, command, or "" when git is too old to say


def git_enabled(cwd: Path) -> GitSetting | None:
    """Return ``agent-trace.enabled`` from git config, or None when unset.

    Raises ScopeError when git fails, so the hook does not record. A missing
    git binary reads as unset: there is no repository config to honour.
    """
    proc = run_git(cwd, "config", "--show-scope", "--bool", "--get", GIT_CONFIG_KEY)
    if proc is not None and proc.returncode == 129:
        # git older than 2.26 has no --show-scope.
        proc = run_git(cwd, "config", "--bool", "--get", GIT_CONFIG_KEY)
    if proc is None or proc.returncode == 1:
        return None
    if proc.returncode != 0:
        detail = (proc.stderr.strip().splitlines() or [f"exit {proc.returncode}"])[0]
        raise ScopeError(f"git config {GIT_CONFIG_KEY} failed: {detail}")
    scope, _, value = proc.stdout.strip().rpartition("\t")
    return GitSetting(value.strip() == "true", scope.strip())


def origin_url(cwd: Path) -> str | None:
    """Return the origin URL (after insteadOf rewriting), or None without one."""
    proc = run_git(cwd, "remote", "get-url", "origin")
    if proc is None:
        return None
    if proc.returncode == 0:
        return proc.stdout.strip() or None
    if proc.returncode == 2 or "No such remote" in proc.stderr:
        return None
    detail = (proc.stderr.strip().splitlines() or [f"exit {proc.returncode}"])[0]
    raise ScopeError(f"git remote get-url origin failed: {detail}")


def ssh_hostname(alias: str) -> str:
    """Return the host ssh connects to for *alias*, from ``ssh -G``, else *alias*."""
    if not alias or alias.startswith("-") or any(ch.isspace() for ch in alias):
        return alias
    import subprocess

    try:
        proc = subprocess.run(
            ["ssh", "-G", alias],
            capture_output=True,
            text=True,
            timeout=_SSH_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return alias
    if proc.returncode != 0:
        return alias
    for line in proc.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key.lower() == "hostname" and value.strip():
            return value.strip()
    return alias


def normalize_origin(url: str, resolve_host: Callable[[str], str] | None = ssh_hostname) -> str | None:
    """Return ``host/owner/repo`` for a remote URL, or None for a local one.

    Drops the scheme, user, port and ``.git`` suffix and lowercases the
    result. For SSH remotes *resolve_host* maps a ``~/.ssh/config`` alias to
    the real host name, so ``git@work:org/repo`` matches ``github.com/org/repo``.
    """
    url = url.strip()
    match = _SCHEME_RE.match(url)
    if match:
        scheme = match.group(1).lower()
        if scheme == "file":
            return None
        authority, _, path = match.group(2).partition("/")
        authority = authority.rpartition("@")[2]
        if authority.startswith("["):
            host = authority[1:].partition("]")[0]
        else:
            host = authority.partition(":")[0]
        ssh = scheme in _SSH_SCHEMES
    else:
        match = _SCP_RE.match(url)
        # A one-letter host is a Windows drive (C:/repo), not scp syntax.
        if not match or len(match.group("host")) == 1:
            return None
        host, path = match.group("host"), match.group("path")
        ssh = True
    if ssh and resolve_host is not None and host:
        host = resolve_host(host) or host
    return _join_host_path(host, path)


def _join_host_path(host: str, path: str) -> str | None:
    host = host.strip().lower().rstrip(".")
    host = _SSH_HOST_ALIASES.get(host, host)
    path = path.strip().strip("/").lower()
    if path.endswith(".git"):
        path = path[:-4].rstrip("/")
    if not host or not path:
        return None
    return f"{host}/{path}"


# ---------------------------------------------------------------------------
# Opt-out decision
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ScopeDecision:
    enabled: bool
    rule: str = ""  # the rule that decided, empty for the default


def _match_repo(origin: str, repos: dict[str, bool]) -> tuple[str, bool] | None:
    best = None
    for key, enabled in repos.items():
        if origin == key or origin.startswith(key + "/"):
            if best is None or len(key) > len(best[0]):
                best = (key, enabled)
    return best


def _match_folder(path: Path, folders: tuple[tuple[Path, bool, str], ...]) -> tuple[Path, bool, str] | None:
    best = None
    for rule in folders:
        folder = rule[0]
        if path == folder or folder in path.parents:
            if best is None or len(folder.parts) > len(best[0].parts):
                best = rule
    return best


def decide(
    cwd: Path,
    root: Path | None = None,
    settings: Settings | None = None,
    resolve_host: Callable[[str], str] | None = ssh_hostname,
) -> ScopeDecision:
    """Return whether user-level hooks may record in *cwd*. Raises ScopeError."""
    git = git_enabled(cwd) if root is not None else None
    if git is not None and git.scope not in ("global", "system"):
        where = f" ({git.scope} git config)" if git.scope else ""
        return ScopeDecision(git.enabled, f"git config {GIT_CONFIG_KEY}={str(git.enabled).lower()}{where}")
    settings = load_settings() if settings is None else settings
    if settings.repos and root is not None:
        url = origin_url(cwd)
        origin = normalize_origin(url, resolve_host) if url else None
        found = _match_repo(origin, settings.repos) if origin else None
        if found is not None:
            return ScopeDecision(found[1], f'repos "{found[0]}" in {settings.path}')
    found_folder = _match_folder(cwd, settings.folders)
    if found_folder is not None:
        return ScopeDecision(found_folder[1], f'folders "{found_folder[2]}" in {settings.path}')
    if git is not None:
        return ScopeDecision(
            git.enabled, f"git config {GIT_CONFIG_KEY}={str(git.enabled).lower()} ({git.scope} git config)"
        )
    return ScopeDecision(True)


# ---------------------------------------------------------------------------
# Project copies
# ---------------------------------------------------------------------------

def _read_json(path: Path) -> object:
    """Read JSON that may hold whole-line // comments. None when unreadable."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("//")]
    try:
        return json.loads("\n".join(lines))
    except (ValueError, RecursionError):
        return None


def _strings(node: object):
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _has_project_hooks(config: object) -> bool:
    hooks = config.get("hooks") if isinstance(config, dict) else None
    return any(is_project_hook_command(text) for text in _strings(hooks))


def claude_plugin_keys(config: object) -> list[str]:
    """Return the enabled ``agent-strace@<marketplace>`` keys in Claude Code settings."""
    plugins = config.get("enabledPlugins") if isinstance(config, dict) else None
    if not isinstance(plugins, dict):
        return []
    return [
        key for key, value in plugins.items()
        if isinstance(key, str) and key.startswith("agent-strace@") and value is True
    ]


def _claude_project_copy(directory: Path) -> Path | None:
    for name in ("settings.json", "settings.local.json"):
        path = directory / ".claude" / name
        config = _read_json(path)
        if not isinstance(config, dict):
            continue
        if _has_project_hooks(config) or claude_plugin_keys(config):
            return path
    return None


def _codex_project_copy(directory: Path) -> Path | None:
    path = directory / ".codex" / "hooks.json"
    return path if _has_project_hooks(_read_json(path)) else None


def _gemini_project_copy(directory: Path) -> Path | None:
    path = directory / ".gemini" / "settings.json"
    return path if _has_project_hooks(_read_json(path)) else None


def _cursor_project_copy(directory: Path) -> Path | None:
    from .hooks import _cursor_hook_entries

    path = directory / ".cursor" / "hooks.json"
    # None: Cursor skips the file, so it has no copy to defer to.
    entries = _cursor_hook_entries(path)
    if not entries:
        return None
    if any(
        is_project_hook_command(entry.get("command"))
        for scripts in entries.values()
        for entry in scripts
    ):
        return path
    return None


def _copilot_project_copy(directory: Path) -> Path | None:
    hooks_dir = directory / ".github" / "hooks"
    try:
        paths = sorted(hooks_dir.glob("*.json"))
    except OSError:
        return None
    for path in paths:
        config = _read_json(path)
        hooks = config.get("hooks") if isinstance(config, dict) else None
        if any(is_project_hook_command(text) or _CLOUD_SCRIPT in text for text in _strings(hooks)):
            return path
    return None


def _opencode_project_copy(directory: Path) -> Path | None:
    from .opencode_setup import GENERATED_MARKER

    for folder in ("plugins", "plugin"):
        try:
            paths = sorted((directory / ".opencode" / folder).glob("*.js"))
        except OSError:
            continue
        for path in paths:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if GENERATED_MARKER in text and _OPENCODE_USER_ARGS not in text:
                return path
    return None


_PROJECT_COPY = {
    "claude": _claude_project_copy,
    "codex": _codex_project_copy,
    "gemini": _gemini_project_copy,
    "cursor": _cursor_project_copy,
    "copilot": _copilot_project_copy,
    "opencode": _opencode_project_copy,
}


def project_copy(provider: str, cwd: Path, root: Path | None) -> Path | None:
    """Return the project file with agent-strace hooks for *provider*, if any.

    Looks in *cwd* and each parent up to the repository root.
    """
    finder = _PROJECT_COPY.get(provider)
    if finder is None:
        return None
    directories = [cwd]
    if root is not None and root != cwd and root in cwd.parents:
        directories += [parent for parent in cwd.parents if parent == root or root in parent.parents]
    for directory in directories:
        found = finder(directory)
        if found is not None:
            return found
    return None


def user_scope_skip_reason(provider: str, cwd: str | os.PathLike | None) -> str | None:
    """Return why a ``--scope user`` hook must not record here, or None to record."""
    try:
        path = Path(cwd if cwd else os.getcwd()).resolve()
    except (OSError, RuntimeError, ValueError):
        return "cannot resolve the working directory"
    root = git_root(path)
    # The OpenCode plugin applies the git rule itself (AGENT_STRACE_OPENCODE_SCOPE).
    if root is None and provider != "opencode" and os.environ.get(SCOPE_ENV) != "all":
        return "outside a git repository"
    try:
        decision = decide(path, root)
    except ScopeError as exc:
        return str(exc)
    if not decision.enabled:
        return f"disabled by {decision.rule}"
    found = project_copy(provider, path, root)
    if found is not None:
        return f"the project hooks in {found} record instead"
    return None


# ---------------------------------------------------------------------------
# Duplicate backstop
# ---------------------------------------------------------------------------

def event_key(provider: str, event: str, data: dict) -> str | None:
    """Return a hash naming one hook event, or None when it has no session ID.

    Holds no prompt or tool text: the state file stores only these hashes.
    """
    session = data.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    parts = [provider, session, event]
    native = data.get("tool_use_id")
    if isinstance(native, str) and native:
        parts += ["tool", native]
    else:
        turn = data.get("turn_id")
        tool = data.get("tool_name")
        content = {key: data[key] for key in ("tool_input", "prompt", "message", "source") if key in data}
        try:
            body = json.dumps(content, sort_keys=True, default=str)
        except (TypeError, ValueError, RecursionError):
            return None
        parts += [
            "turn",
            turn if isinstance(turn, str) else "",
            tool if isinstance(tool, str) else "",
            hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest(),
        ]
    return hashlib.sha256("\0".join(parts).encode("utf-8", "surrogatepass")).hexdigest()


def _empty_state() -> dict:
    return {"version": 1, "events": [], "projects": {}}


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _load_state(path: Path) -> dict | None:
    """Return the backstop state, or None when the file does not exist."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return _empty_state()
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return _empty_state()
    state = _empty_state()
    if not isinstance(data, dict):
        return state
    events = data.get("events")
    if isinstance(events, list):
        state["events"] = [
            item for item in events
            if isinstance(item, dict) and isinstance(item.get("key"), str) and _number(item.get("at"))
        ]
    projects = data.get("projects")
    if isinstance(projects, dict):
        state["projects"] = {key: value for key, value in projects.items() if _number(value)}
    return state


def _prune(state: dict, now: float) -> None:
    state["events"] = [item for item in state["events"] if abs(now - item["at"]) <= _DEDUPE_WINDOW][-_MAX_EVENTS:]
    state["projects"] = {
        key: value for key, value in state["projects"].items() if abs(now - value) <= _PROJECT_ACTIVE
    }


def _save_state(path: Path, state: dict) -> None:
    from .fileutil import write_atomic

    write_atomic(path, json.dumps(state, separators=(",", ":")) + "\n")


def note_project_event(
    state_dir: Path, lock: Callable[[], ContextManager], provider: str, event: str, data: dict
) -> None:
    """Record that a hook without ``--scope user`` saw this event.

    Writes only when a user-scope hook has created the state file in this
    store, so stores without global hooks are never touched. Never raises.
    """
    try:
        path = state_dir / DEDUPE_FILE
        if not path.is_file():
            return
        key = event_key(provider, event, data)
        if key is None:
            return
        with lock():
            state = _load_state(path)
            if state is None:
                return
            now = time.time()
            _prune(state, now)
            state["events"].append({"key": key, "at": now})
            state["projects"][provider] = now
            _save_state(path, state)
    except Exception:
        pass


def claim_duplicate(
    state_dir: Path, lock: Callable[[], ContextManager], provider: str, event: str, data: dict
) -> bool:
    """Return True when a ``--scope user`` hook should drop this event.

    It drops only an event a hook without ``--scope user`` recorded in the
    last few seconds, and consumes that record so two identical calls are
    each matched once. When this provider has had a project copy in the
    store within the hour, it waits briefly for that copy, since agents run
    the two in parallel. A lone global hook never drops an event. Never raises.
    """
    try:
        path = state_dir / DEDUPE_FILE
        key = event_key(provider, event, data)
        if key is None:
            return False
        if not path.is_file():
            with lock():
                if not path.exists():
                    _save_state(path, _empty_state())
            return False
        deadline = None
        while True:
            state = _load_state(path) or _empty_state()
            now = time.time()
            if any(item["key"] == key and abs(now - item["at"]) <= _DEDUPE_WINDOW for item in state["events"]):
                with lock():
                    current = _load_state(path)
                    if current is not None:
                        _prune(current, time.time())
                        for index, item in enumerate(current["events"]):
                            if item["key"] == key:
                                del current["events"][index]
                                _save_state(path, current)
                                return True
            seen = state["projects"].get(provider)
            if seen is None or abs(now - seen) > _PROJECT_ACTIVE:
                return False
            if deadline is None:
                deadline = time.monotonic() + _DEDUPE_WAIT
            elif time.monotonic() >= deadline:
                return False
            time.sleep(_DEDUPE_POLL)
    except Exception:
        return False
