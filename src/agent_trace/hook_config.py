"""Record the hook settings a session started with, and compare them.

Capture runs from config files the agent can write. Each ``session_start``
event lists the hook config files of its provider that hold hook settings, in
the project and for the user, with a digest and whether an agent-strace hook is
in them. ``health`` compares that with the start before it.

The digest covers the hook settings only. Claude Code saves permissions in the
same files, and those must not read as a change to capture. Files an
administrator owns are left to ``setup --managed --verify``.

Every hook process that starts a session loads this module, so its imports stay
small.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .global_scope import (
    _CLOUD_SCRIPT,
    _read_json,
    _strings,
    claude_plugin_keys,
    git_root,
    is_agent_strace_hook_command,
)
from .hooks import OMITTED
from .models import EventType, SessionMeta, TraceEvent, usable_text, usable_time
from .store import TraceStore

# Additive ``session_start`` data field. Traces written before it lack it.
HOOK_CONFIG_KEY = "hook_config"

# What decides which hooks run: Claude Code and Copilot read ``disableAllHooks``,
# Gemini CLI reads ``hooksConfig``.
_HOOK_SETTINGS = ("hooks", "disableAllHooks", "hooksConfig")
# The secret redactor masks 40 or more hex digits in a row.
_DIGEST_LENGTH = 32
# A larger file is not read. The agent waits for this hook.
_MAX_FILE_BYTES = 1024 * 1024
# How many earlier sessions of the project are read to find a recorded start.
_MAX_EARLIER_SESSIONS = 20

CHANGED = "changed"
ADDED = "added"
REMOVED = "removed"
ENTRY_REMOVED = "agent_strace_entry_removed"

_PROJECT_FILES = {
    "claude": (".claude/settings.json", ".claude/settings.local.json"),
    "codex": (".codex/hooks.json",),
    "gemini": (".gemini/settings.json",),
    "cursor": (".cursor/hooks.json",),
    "copilot": (".github/hooks/*.json",),
    "opencode": (".opencode/plugins/*.js", ".opencode/plugin/*.js"),
}


def claude_config_dir() -> Path:
    """Return the directory Claude Code reads user settings from.

    Like Claude Code's path.resolve(CLAUDE_CONFIG_DIR ?? ~/.claude), a set value
    is used as is, even when empty: no "~" expansion, and a relative value
    starts from the current directory.
    """
    value = os.environ.get("CLAUDE_CONFIG_DIR")
    if value is None:
        return Path("~/.claude").expanduser()
    return Path(os.path.abspath(value))


def claude_managed_settings_dir() -> Path:
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    if sys.platform == "win32":
        return Path(r"C:\Program Files\ClaudeCode")
    return Path("/etc/claude-code")


def claude_retention_warning(floor: int) -> str | None:
    """Compare the effective cleanup setting without inspecting transcripts."""
    if floor <= 0:
        return None
    try:
        directory = claude_config_dir()
        managed = claude_managed_settings_dir()
        drop_ins = managed / "managed-settings.d"
        if directory.is_symlink() or managed.is_symlink() or drop_ins.is_symlink():
            return None
        paths = [directory / "settings.json", managed / "managed-settings.json"]
        if drop_ins.is_dir():
            paths.extend(sorted((p for p in drop_ins.iterdir()
                                 if p.suffix == ".json" and not p.name.startswith(".")), key=lambda p: p.name))
        days = 30
        configured = directory.is_dir()
        for path in paths:
            if path.is_symlink():
                return None
            if not path.exists():
                continue
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_FILE_BYTES:
                return None
            settings = _read_json(path)
            if not isinstance(settings, dict):
                return None
            configured = True
            days = settings.get("cleanupPeriodDays", days)
        if not configured:
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    if type(days) is int and 0 <= days < floor:
        return (
            f"Claude Code cleanupPeriodDays ({days} days) is below the "
            f"retention floor ({floor} days). Transcripts may expire before import or backfill."
        )
    return None


def gemini_config_dir() -> Path:
    """Return the .gemini directory that Gemini CLI loads user extensions from.

    Like homedir() in gemini-cli, a non-empty GEMINI_CLI_HOME is used as is:
    no "~" expansion, and a relative value starts from the current directory.
    Otherwise the OS home directory is used. Gemini CLI never reads
    GEMINI_CONFIG_DIR.
    """
    cli_home = os.environ.get("GEMINI_CLI_HOME")
    home = Path(os.path.abspath(cli_home)) if cli_home else Path.home()
    return home / ".gemini"


def codex_config_dir() -> Path:
    """Return the directory Codex reads, as find_codex_home() in openai/codex does.

    Codex uses a non-empty CODEX_HOME verbatim (no "~" expansion), else
    ~/.codex. It never reads CODEX_CONFIG_DIR.
    """
    codex_home = os.environ.get("CODEX_HOME")
    return Path(codex_home) if codex_home else Path.home() / ".codex"


def _user_files(provider: str) -> tuple[Path, str]:
    """Return a provider's user config folder and the pattern of its hook files."""
    if provider == "claude":
        return claude_config_dir(), "settings.json"
    if provider == "codex":
        return codex_config_dir(), "hooks.json"
    if provider == "gemini":
        return gemini_config_dir(), "settings.json"
    if provider == "cursor":
        return Path.home() / ".cursor", "hooks.json"
    if provider == "copilot":
        from .transcript_import import default_copilot_dir

        return Path(default_copilot_dir()).expanduser(), "hooks/*.json"
    from .opencode_setup import opencode_config_dir

    return opencode_config_dir(), "plugins/*.js"


def _matching(folder: Path, pattern: str) -> list[Path]:
    if "*" not in pattern:
        return [folder / pattern]
    try:
        return sorted(folder.glob(pattern))
    except OSError:
        return []


def _user_label(path: Path, folder: Path) -> str:
    """Name a user file without the home directory, which holds the user name."""
    try:
        return "~/" + path.relative_to(Path.home()).as_posix()
    except ValueError:
        return "user config: " + path.relative_to(folder).as_posix()


def _hook_files(provider: str, cwd: Path) -> Iterator[tuple[str, Path]]:
    """Yield (label, path) for each file the provider can read hooks from."""
    folder, pattern = _user_files(provider)
    user = _matching(folder, pattern)
    if provider == "gemini":
        user += _matching(folder, "extensions/*/hooks/hooks.json")
    seen = set()
    for path in user:
        seen.add(os.path.realpath(path))
        yield _user_label(path, folder), path
    root = git_root(cwd) or cwd
    for directory in (cwd, *cwd.parents):
        for pattern in _PROJECT_FILES[provider]:
            for path in _matching(directory, pattern):
                # In the home directory the project file is the user file.
                if os.path.realpath(path) not in seen:
                    yield path.relative_to(root).as_posix(), path
        if directory == root:
            break


def _read_settings(path: Path) -> tuple[object, bool] | None:
    """Return a file's hook settings and whether agent-strace is in them.

    None when it has none: an absent or unreadable file, no hook settings, or
    an OpenCode plugin that agent-strace did not write. Reading a FIFO or a link
    to /dev/zero would not end, so only a regular file of a usual size is read.
    """
    try:
        info = path.stat()
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_FILE_BYTES:
        return None
    if path.suffix == ".js":
        from .opencode_setup import GENERATED_MARKER

        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return (text, True) if GENERATED_MARKER in text else None
    data = _read_json(path)
    if not isinstance(data, dict):
        return None
    settings = {key: data[key] for key in _HOOK_SETTINGS if data.get(key)}
    plugins = claude_plugin_keys(data)
    if plugins:
        settings["plugins"] = sorted(plugins)
    if not settings:
        return None
    return settings, bool(plugins) or any(
        is_agent_strace_hook_command(text) or _CLOUD_SCRIPT in text
        for text in _strings(data.get("hooks"))
    )


def hook_config(provider: str, cwd: str | None) -> list[dict[str, Any]]:
    """Return the ``hook_config`` value of a ``session_start`` event."""
    if provider not in _PROJECT_FILES:
        return []
    found = []
    for label, path in _hook_files(provider, Path(cwd or os.getcwd()).resolve()):
        read = _read_settings(path)
        if read is not None:
            text = json.dumps(read[0], sort_keys=True)
            digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
            found.append(
                {"path": label, "digest": digest[:_DIGEST_LENGTH], "agent_strace": read[1]}
            )
    return found


@dataclass(frozen=True)
class HookConfigChange:
    """One hook config file that differs from the start before."""

    path: str
    change: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "change": self.change}


@dataclass(frozen=True)
class HookConfigReport:
    """What changed in the hook settings up to a session's last start.

    ``compared_with`` is the earlier session, or None when no earlier session
    of the agent in this directory recorded its hook settings. ``omitted`` is
    set on a metadata-only copy that keeps a placeholder for the hook file
    paths, digests or directory: the comparison is unavailable there.
    """

    compared_with: str | None
    changes: tuple[HookConfigChange, ...]
    omitted: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "compared_with": self.compared_with,
            "changes": [change.to_dict() for change in self.changes],
        }
        if self.omitted:
            data["omitted"] = True
        return data


_Files = dict[str, tuple[str, bool]]


def _withheld(event: TraceEvent) -> bool:
    """Whether a session start recorded hook settings that this copy omits."""
    data = event.data if isinstance(event.data, dict) else {}
    value = data.get(HOOK_CONFIG_KEY)
    return (
        event.event_type == EventType.SESSION_START
        and isinstance(value, list)
        and any(
            isinstance(item, dict) and OMITTED in (item.get("path"), item.get("digest"))
            for item in value
        )
    )


def _recorded(event: TraceEvent) -> _Files | None:
    """Return {path: (digest, agent-strace entry)} from a session start, or None."""
    data = event.data if isinstance(event.data, dict) else {}
    value = data.get(HOOK_CONFIG_KEY)
    if event.event_type != EventType.SESSION_START or not isinstance(value, list):
        return None
    files: _Files = {}
    for item in value:
        if not (
            isinstance(item, dict)
            and isinstance(item.get("path"), str)
            and isinstance(item.get("digest"), str)
            and isinstance(item.get("agent_strace"), bool)
            # A metadata-only copy keeps OMITTED for the path and digest: nothing to compare.
            and OMITTED not in (item["path"], item["digest"])
        ):
            return None
        files[item["path"]] = (item["digest"], item["agent_strace"])
    return files


def _compare(before: _Files, after: _Files) -> Iterator[HookConfigChange]:
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        if old is not None and old[1] and not (new is not None and new[1]):
            yield HookConfigChange(path, ENTRY_REMOVED)
        elif new is None:
            yield HookConfigChange(path, REMOVED)
        else:
            yield HookConfigChange(path, ADDED if old is None else CHANGED)


def _raw_working_dir(meta: SessionMeta) -> str:
    attribution = meta.attribution if isinstance(meta.attribution, dict) else {}
    return usable_text(attribution.get("working_dir"))


def _working_dir(meta: SessionMeta) -> str:
    working_dir = _raw_working_dir(meta)
    # A metadata-only copy keeps OMITTED for the directory: it matches no session.
    return "" if working_dir == OMITTED else working_dir


def _earlier_start(
    store: TraceStore, meta: SessionMeta, before: float,
) -> tuple[str, _Files] | None:
    """Return the last recorded start before *before* in another session.

    Only sessions of the same tenant and agent in the same directory count.
    """
    working_dir = _working_dir(meta)
    if not working_dir:
        return None
    earlier = [
        other for other in store.list_sessions()
        if other.session_id != meta.session_id
        and (usable_time(other.started_at) or before) < before
        and other.agent_name == meta.agent_name
        and other.tenant_id == meta.tenant_id
        and _working_dir(other) == working_dir
    ]
    for other in earlier[:_MAX_EARLIER_SESSIONS]:
        try:
            events = store.load_events(other.session_id)
        except (OSError, ValueError, TypeError, KeyError):
            continue
        for event in reversed(events):
            files = _recorded(event)
            if files is not None and (usable_time(event.timestamp) or before) < before:
                return other.session_id, files
    return None


def hook_config_report(
    store: TraceStore, meta: SessionMeta, events: Sequence[TraceEvent],
) -> HookConfigReport | None:
    """Compare each start of a session with the one before it.

    None when the session recorded no hook settings. A copy that omits them
    gets a report marked ``omitted``.
    """
    starts = [(event, files) for event in events if (files := _recorded(event)) is not None]
    if not starts:
        return HookConfigReport(None, (), omitted=True) if any(map(_withheld, events)) else None
    first = usable_time(starts[0][0].timestamp)
    earlier = None if first is None else _earlier_start(store, meta, first)
    states = [files for _, files in starts]
    if earlier is not None:
        states.insert(0, earlier[1])
    changes = [
        change
        for before, after in zip(states, states[1:])
        for change in _compare(before, after)
    ]
    return HookConfigReport(
        compared_with=earlier[0] if earlier is not None else None,
        changes=tuple(dict.fromkeys(changes)),
        omitted=_raw_working_dir(meta) == OMITTED,
    )
