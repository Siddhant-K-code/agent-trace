"""Session attribution: record spawning user, process ancestry, and agent provider.

Captures who/what started a session:
  - OS user (login name)
  - Process ancestry (parent process chain up to a recognisable agent)
  - Agent provider detected from environment variables or process name
  - Git context (repo, branch, commit) when available

Attribution is stored in SessionMeta.attribution (a plain dict) and written
to meta.json at session start. It is never updated after that.
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


# The order also defines which explicit identifier takes precedence in reports.
EXPLICIT_IDENTITY_FIELDS = (
    "actor_id", "engineer_id", "user_id", "git_author", "git_author_email",
)
ATTRIBUTION_IDENTITY_FIELDS = (*EXPLICIT_IDENTITY_FIELDS, "os_user", "hostname")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class Attribution:
    """Who/what started this session."""
    # OS-level identity
    os_user: str = ""
    hostname: str = ""
    # Process ancestry
    pid: int = 0
    ppid: int = 0
    process_name: str = ""          # name of the immediate parent process
    process_ancestry: list[str] = field(default_factory=list)  # [grandparent, parent, self]
    # Agent provider detected from env / process name
    agent_provider: str = ""        # "claude-code" | "cursor" | "copilot" | "unknown"
    agent_version: str = ""
    # Git context
    git_repo: str = ""
    git_branch: str = ""
    git_commit: str = ""
    # Working directory at session start
    working_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return {k: v for k, v in d.items() if v or v == 0}

    @classmethod
    def from_dict(cls, d: dict) -> "Attribution":
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


# ---------------------------------------------------------------------------
# Detection helpers
# ---------------------------------------------------------------------------

def _detect_os_user() -> str:
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:
        return os.environ.get("USER", os.environ.get("USERNAME", ""))


def _detect_hostname() -> str:
    try:
        import socket
        return socket.gethostname()
    except Exception:
        return ""


def _detect_process_ancestry() -> list[str]:
    """Walk up the process tree and return names of ancestors."""
    ancestry: list[str] = []
    try:
        pid = os.getpid()
        # Read /proc on Linux; fall back gracefully on macOS/Windows
        for _ in range(8):  # max 8 levels up
            comm_path = Path(f"/proc/{pid}/comm")
            stat_path = Path(f"/proc/{pid}/stat")
            if comm_path.exists():
                name = comm_path.read_text().strip()
                ancestry.append(name)
                # Read parent PID from stat
                stat = stat_path.read_text()
                # Format: pid (name) state ppid ...
                ppid = int(stat.split(")")[1].split()[1])
                if ppid <= 1:
                    break
                pid = ppid
            else:
                break
    except Exception:
        pass
    return list(reversed(ancestry))  # oldest ancestor first


def _detect_agent_provider() -> tuple[str, str]:
    """Return (provider_name, version) by inspecting env vars and process names."""
    # Claude Code
    if os.environ.get("CLAUDE_CODE_SESSION") or os.environ.get("ANTHROPIC_API_KEY"):
        version = os.environ.get("CLAUDE_CODE_VERSION", "")
        return "claude-code", version

    # Cursor
    if os.environ.get("CURSOR_SESSION_ID") or os.environ.get("CURSOR_TRACE_ID"):
        return "cursor", ""

    # GitHub Copilot
    if os.environ.get("GITHUB_COPILOT_TOKEN") or os.environ.get("COPILOT_AGENT"):
        return "copilot", ""

    # Cline / Continue
    if os.environ.get("CLINE_SESSION") or os.environ.get("CONTINUE_SESSION"):
        return "cline", ""

    # Check process ancestry for known agent names
    ancestry = _detect_process_ancestry()
    for name in ancestry:
        name_lower = name.lower()
        if "claude" in name_lower:
            return "claude-code", ""
        if "cursor" in name_lower:
            return "cursor", ""
        if "copilot" in name_lower:
            return "copilot", ""

    return "unknown", ""


def _detect_git_context(cwd: str | None = None) -> tuple[str, str, str]:
    """Return (repo_url, branch, commit_sha) for ``cwd``.

    ``cwd`` defaults to the process working directory.
    """
    try:
        import subprocess
        if cwd is None:
            cwd = os.getcwd()

        def _git(*args: str) -> str:
            result = subprocess.run(
                ["git"] + list(args),
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                cwd=cwd, timeout=2,
            )
            return result.stdout.strip() if result.returncode == 0 else ""

        repo = _git("remote", "get-url", "origin")
        branch = _git("rev-parse", "--abbrev-ref", "HEAD")
        commit = _git("rev-parse", "--short", "HEAD")
        return repo, branch, commit
    except Exception:
        return "", "", ""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def git_branch(cwd: str) -> str:
    """Return the branch checked out in *cwd*: "HEAD" without one, "" without git."""
    return _detect_git_context(cwd)[1]


# Hook ``--provider`` values mapped to ``Attribution.agent_provider``.
HOOK_PROVIDERS = {
    "claude": "claude-code",
    "codex": "codex",
    "gemini": "gemini",
    "cursor": "cursor",
    "copilot": "copilot",
    "opencode": "opencode",
    "amp": "amp",
}


def _usable_dir(path: object) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    try:
        if os.path.isabs(path) and os.path.isdir(path):
            return path
    except (OSError, ValueError):
        pass
    return None


def collect_attribution(
    cwd: str | None = None,
    hook_provider: str | None = None,
) -> Attribution:
    """Collect attribution data for the current process.

    Hooks pass the agent's working directory from the hook payload as ``cwd``
    and their ``--provider`` as ``hook_provider``. An agent may run hooks from
    another directory (GitHub Copilot CLI runs plugin hooks from the plugin
    directory), so the payload ``cwd`` is used for ``working_dir`` and git
    context when it is an existing absolute directory. Otherwise the process
    working directory is used.
    """
    os_user = _detect_os_user()
    hostname = _detect_hostname()
    ancestry = _detect_process_ancestry()
    provider, version = _detect_agent_provider()
    if hook_provider in HOOK_PROVIDERS and provider != HOOK_PROVIDERS[hook_provider]:
        # The hook knows which agent invoked it; environment guesses do not.
        provider, version = HOOK_PROVIDERS[hook_provider], ""
    working_dir = _usable_dir(cwd) or os.getcwd()
    repo, branch, commit = _detect_git_context(working_dir)

    return Attribution(
        os_user=os_user,
        hostname=hostname,
        pid=os.getpid(),
        ppid=os.getppid() if hasattr(os, "getppid") else 0,
        process_name=ancestry[-1] if ancestry else "",
        process_ancestry=ancestry,
        agent_provider=provider,
        agent_version=version,
        git_repo=repo,
        git_branch=branch,
        git_commit=commit,
        working_dir=working_dir,
    )


def format_attribution(attr: Attribution) -> str:
    """Return a compact human-readable summary."""
    parts = []
    if attr.os_user:
        parts.append(f"user={attr.os_user}")
    if attr.hostname:
        parts.append(f"host={attr.hostname}")
    if attr.agent_provider and attr.agent_provider != "unknown":
        v = f"/{attr.agent_version}" if attr.agent_version else ""
        parts.append(f"agent={attr.agent_provider}{v}")
    if attr.git_branch:
        parts.append(f"branch={attr.git_branch}")
    if attr.git_commit:
        parts.append(f"commit={attr.git_commit}")
    return "  ".join(parts) if parts else "(no attribution)"
