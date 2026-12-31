"""Read-only verification of installed Codex, Claude Code and Copilot CLI hooks (not runtime capture)."""

from __future__ import annotations

import functools
import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

from .codex_hook_trust import invalid_hook_field, saved_hook_status
from .fileutil import split_lf_lines

try:
    import tomllib as _tomllib
except ModuleNotFoundError:  # Python 3.10: _FeatureFlagReader is used instead.
    _tomllib = None

_REDACTION_PREFIXES = {
    "AGENT_TRACE_REDACT=1 ": "redact",
    "AGENT_TRACE_NO_REDACT=1 ": "no-redact",
}
_MATCH_ALL = (None, "", "*", ".*")
# PostModelRequest is Codex-only. Both providers ignore Stop and UserPromptSubmit matchers.
_IGNORED_MATCHER_EVENTS = ("Stop", "UserPromptSubmit", "PostModelRequest")
_AGENTTRACE_COMMAND = "agent-strace hook "
# setup --global marks its hooks with this argument; verification compares them as unmarked.
_USER_SCOPE_COMMAND = "agent-strace hook --scope user "
# setup --code-state adds this argument; verification accepts hooks with and without it.
_CODE_STATE_ARGUMENT = " --code-state "
_CLAUDE_TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")
_CLAUDE_SETUP_HINT = "Run agent-strace setup --cli claude and add the printed hooks to that file."
# Codex applies [features] keys in sorted order, so "hooks" wins over its
# legacy alias "codex_hooks" when both are set.
_HOOKS_FEATURE_KEYS = ("hooks", "codex_hooks")
# [features].plugins (default true) turns every Codex plugin on or off.
_FEATURE_KEYS = _HOOKS_FEATURE_KEYS + ("plugins",)
_NOT_BOOLEAN = object()
_WS = re.compile(r"[ \t]*")
_BLANK = re.compile(r"(?:[ \t\r\n]|#[^\n]*)*")
_END_OF_LINE = re.compile(r"[ \t]*(?:#[^\n]*)?(?:\r?\n|\Z)")
_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_BASIC_STRING = re.compile(r'"((?:[^"\\\n]|\\.)*)"')
_LITERAL_STRING = re.compile(r"'([^'\n]*)'")
_SCALAR = re.compile(r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:[0-9A-Za-z_+.:-]*|[0-9A-Za-z_+.:-]+")


class _FeatureFlagReader:
    """Find top-level [features] flags and [plugins] entries in TOML without tomllib (Python 3.10).

    Other values are skipped rather than validated, so some invalid TOML that
    tomllib rejects is accepted here. Escapes in quoted keys are not decoded.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.flags: dict[str, object] = {}
        # {plugin key: enabled}: None when unset, _NOT_BOOLEAN for a value Codex rejects.
        self.plugins: dict[str, object] = {}
        # True when [plugins] or one of its entries is not a table.
        self.plugins_invalid = False
        self._plugin_enabled_keys: set[str] = set()

    def read(self) -> dict[str, object]:
        table: tuple[str, ...] | None = ()
        while True:
            self._skip(_BLANK)
            if self.pos == len(self.text):
                return self.flags
            if self._accept("[["):
                self._record(self._key(), [], array=True)
                self._expect("]]")
                table = None  # Array-of-tables entries are never the top-level table.
            elif self._accept("["):
                table = self._key()
                self._expect("]")
                self._record(table, [])
            else:
                key = self._key()
                self._expect("=")
                value = self._value()
                if table is not None:
                    self._record(table + key, value)
            self._end_line()

    def _record(self, path: tuple[str, ...], value: object, array: bool = False) -> None:
        if path[:1] == ("plugins",):
            self._record_plugin(path[1:], value, array)
            return
        if path[:1] != ("features",):
            return
        if len(path) == 1:
            if isinstance(value, list):  # [features] or features = { ... }
                for key, item in value:
                    self._record(path + key, item)
            return
        name = path[1]
        if name not in _FEATURE_KEYS:
            return
        if len(path) == 2 and not isinstance(value, list):
            if name in self.flags:
                raise self._error(f"duplicate key features.{name}")
            self.flags[name] = value
        else:
            self.flags[name] = _NOT_BOOLEAN  # A table where Codex expects a boolean.

    def _record_plugin(self, path: tuple[str, ...], value: object, array: bool) -> None:
        """Record [plugins] as Codex reads it: a table of tables with an optional enabled."""
        is_table = isinstance(value, list) and not array
        if len(path) < 2:
            if not is_table:
                self.plugins_invalid = True
                return
            if path:
                self.plugins.setdefault(path[0], None)
            for key, item in value:
                self._record_plugin(path + key, item, False)
            return
        name = path[0]
        self.plugins.setdefault(name, None)
        if path[1] != "enabled":
            return
        if len(path) > 2:
            self.plugins[name] = _NOT_BOOLEAN  # A table where Codex expects a boolean.
            return
        if name in self._plugin_enabled_keys:
            raise self._error(f"duplicate key plugins.{name}.enabled")
        self._plugin_enabled_keys.add(name)
        self.plugins[name] = value if isinstance(value, bool) else _NOT_BOOLEAN

    def _value(self) -> object:
        """Return True, False, inline-table (key, value) pairs, or _NOT_BOOLEAN."""
        self._skip(_WS)
        for quote in ('"', "'"):
            if self._accept(quote * 3):
                self._skip_multiline_string(quote)
                return _NOT_BOOLEAN
        if self.text.startswith(('"', "'"), self.pos):
            self._string()
            return _NOT_BOOLEAN
        if self._accept("["):
            self._items("]", self._value)
            return _NOT_BOOLEAN
        if self._accept("{"):
            return self._items("}", self._pair)
        match = _SCALAR.match(self.text, self.pos)
        if match is None:
            raise self._error("expected a value")
        self.pos = match.end()
        return {"true": True, "false": False}.get(match.group(), _NOT_BOOLEAN)

    def _pair(self) -> tuple[tuple[str, ...], object]:
        key = self._key()
        self._expect("=")
        return key, self._value()

    def _items(self, close: str, item) -> list:
        """Read a comma-separated array or inline table; newlines are allowed."""
        results = []
        while True:
            self._skip(_BLANK)
            if self._accept(close):
                return results
            results.append(item())
            self._skip(_BLANK)
            if not self._accept(","):
                self._expect(close)
                return results

    def _key(self) -> tuple[str, ...]:
        parts = []
        while True:
            self._skip(_WS)
            if self.text.startswith(('"', "'"), self.pos):
                parts.append(self._string())
            else:
                match = _BARE_KEY.match(self.text, self.pos)
                if match is None:
                    raise self._error("expected a key")
                parts.append(match.group())
                self.pos = match.end()
            self._skip(_WS)
            if not self._accept("."):
                return tuple(parts)

    def _string(self) -> str:
        pattern = _BASIC_STRING if self.text[self.pos] == '"' else _LITERAL_STRING
        match = pattern.match(self.text, self.pos)
        if match is None:
            raise self._error("unterminated string")
        self.pos = match.end()
        return match.group(1)

    def _skip_multiline_string(self, quote: str) -> None:
        text, start = self.text, self.pos
        end = start
        while True:
            end = text.find(quote * 3, end)
            if end < 0:
                raise self._error("unterminated multi-line string")
            backslashes = 0
            while quote == '"' and end - backslashes > start and text[end - backslashes - 1] == "\\":
                backslashes += 1
            if backslashes % 2 == 0:
                break
            end += 1
        # A closing run of four or five quotes keeps one or two as content.
        self.pos = end + 3
        for _ in range(2):
            self._accept(quote)

    def _end_line(self) -> None:
        match = _END_OF_LINE.match(self.text, self.pos)
        if match is None:
            raise self._error("expected end of line")
        self.pos = match.end()

    def _accept(self, token: str) -> bool:
        if self.text.startswith(token, self.pos):
            self.pos += len(token)
            return True
        return False

    def _expect(self, token: str) -> None:
        if not self._accept(token):
            raise self._error(f"expected {token!r}")

    def _skip(self, pattern: re.Pattern) -> None:
        self.pos = pattern.match(self.text, self.pos).end()

    def _error(self, message: str) -> ValueError:
        line = self.text.count("\n", 0, self.pos) + 1
        return ValueError(f"{message} (line {line})")


def _read_hooks_config(text: str) -> tuple[dict, dict | None]:
    """Read the feature flags and saved user hook state from the same snapshot."""
    if _tomllib is None:
        return _FeatureFlagReader(text).read(), None
    data = _tomllib.loads(text)
    features = data.get("features")
    hooks = data.get("hooks", {})
    state = hooks.get("state", {}) if isinstance(hooks, dict) else None
    return (features if isinstance(features, dict) else {}, state if isinstance(state, dict) else None)


def _read_codex_plugin_config(text: str) -> tuple[bool, dict[str, bool | None]]:
    """Return (plugins feature on, {plugin key: enabled or None}) from Codex config.toml text.

    Raises ValueError when Codex would load no plugins from this config: the
    TOML is invalid, [features].plugins is not a boolean, or a [plugins]
    entry is not a table with an optional boolean enabled. Like
    check_codex_hooks_feature, only top-level tables are read.
    """
    if _tomllib is None:
        reader = _FeatureFlagReader(text)
        feature = reader.read().get("plugins", True)
        if reader.plugins_invalid:
            raise ValueError("[plugins] must be a table of tables")
        plugins = reader.plugins
    else:
        data = _tomllib.loads(text)
        features = data.get("features")
        feature = features.get("plugins", True) if isinstance(features, dict) else True
        tables = data.get("plugins", {})
        if not isinstance(tables, dict) or not all(isinstance(t, dict) for t in tables.values()):
            raise ValueError("[plugins] must be a table of tables")
        plugins = {key: table.get("enabled") for key, table in tables.items()}
    if not isinstance(feature, bool):
        raise ValueError("[features].plugins must be true or false")
    if not all(enabled is None or isinstance(enabled, bool) for enabled in plugins.values()):
        raise ValueError("[plugins] enabled values must be true or false")
    return feature, plugins


def check_codex_hooks_feature(config_path: Path) -> tuple[list[str], str]:
    """Check that a Codex config.toml does not disable hooks, without writes.

    Returns (problems, summary). Codex enables hooks by default, so a missing
    file or unset key passes. Only the top-level [features] table is read;
    profiles, -c overrides, and project, system, or managed layers are not.
    """
    problems, summary, _ = _check_codex_config(config_path)
    return problems, summary


def _check_codex_config(config_path: Path) -> tuple[list[str], str, dict | None]:
    try:
        text = config_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return [], "not found; hooks enabled by default", {}
    except (OSError, UnicodeError) as exc:
        return [f"Cannot read Codex config {config_path}: {exc}"], "", None
    try:
        flags, state = _read_hooks_config(text)
    except ValueError as exc:  # Includes tomllib.TOMLDecodeError.
        return [
            f"Cannot parse Codex config {config_path} as TOML: {exc}. "
            "Codex rejects invalid config files; fix the syntax and run this check again."
        ], "", None
    problems, summary = _check_hooks_flags(config_path, flags)
    return problems, summary, state


def _check_hooks_flags(config_path: Path, flags: dict) -> tuple[list[str], str]:
    invalid = [key for key in _HOOKS_FEATURE_KEYS if key in flags and not isinstance(flags[key], bool)]
    if invalid:
        return [
            f"Invalid Codex config {config_path}: [features].{key} must be true or false."
            for key in invalid
        ], ""
    if not flags.get("hooks", flags.get("codex_hooks", True)):
        disabled = [key for key in _HOOKS_FEATURE_KEYS if flags.get(key) is False]
        found = " and ".join(f"[features].{key} = false" for key in disabled)
        if "codex_hooks" in disabled:
            found += " (codex_hooks is the legacy name of hooks)"
        settings = "that setting" if len(disabled) == 1 else "both settings"
        return [
            f"Codex hooks are disabled in {config_path}: {found}. "
            f"Remove {settings} or set [features].hooks = true, then restart Codex."
        ], ""
    for key in _HOOKS_FEATURE_KEYS:
        if key in flags:
            return [], f"[features].{key} = true"
    return [], "hooks not set; enabled by default"


def _command_and_mode(command: str) -> tuple[str, str]:
    """Normalize installed setup flags without hiding the event action."""
    mode = "default"
    for prefix, prefix_mode in _REDACTION_PREFIXES.items():
        if command.startswith(prefix):
            command, mode = command[len(prefix):], prefix_mode
            break
    command = command.replace(_USER_SCOPE_COMMAND, _AGENTTRACE_COMMAND, 1)
    return command.replace(_CODE_STATE_ARGUMENT, " ", 1), mode


def _matcher_matches(event: str, actual: object, expected: object) -> bool:
    if event in _IGNORED_MATCHER_EVENTS or actual in _MATCH_ALL:
        return True
    if not isinstance(actual, str) or not isinstance(expected, str):
        return False
    # Codex SessionStart accepts additional sources beyond those we require.
    return set(expected.split("|")) <= set(actual.split("|"))


def _expected_commands(expected: dict) -> dict[str, dict[str, dict]]:
    """Map each expected event to its agent-trace commands, without redaction flags."""
    # Verification flags must not change the expected mode: installation with
    # --redact or --no-redact must verify with default CLI arguments.
    by_event: dict[str, dict[str, dict]] = {}
    for event, groups in expected["hooks"].items():
        commands = {}
        for group in groups:
            for handler in group["hooks"]:
                command, _ = _command_and_mode(handler["command"])
                commands[command] = {"type": handler["type"], "matcher": group.get("matcher")}
        by_event[event] = commands
    return by_event


def _agenttrace_handlers(groups: list) -> Iterator[tuple[int, int, dict, dict]]:
    """Preserve group and handler positions, which Codex uses for hook trust."""
    for group_index, group in enumerate(groups):
        if not isinstance(group, dict):
            continue
        entries = group.get("hooks")
        if not isinstance(entries, list):
            continue
        for handler_index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            command = entry.get("command")
            if not isinstance(command, str):
                continue
            # Other commands are unrelated user hooks: allowed without modification.
            if _AGENTTRACE_COMMAND in _command_and_mode(command)[0]:
                yield group_index, handler_index, group, entry


def _describe_matcher(matcher: object) -> str:
    if matcher in (None, ""):
        return 'a match-all matcher ("", "*" or omitted)'
    return repr(matcher)


def _check_agenttrace_hooks(
    hooks: dict,
    expected: dict,
    provider: str,
    handler_problem: Callable[[str, dict], str | None] | None = None,
) -> tuple[list[str], set[str], set[str]]:
    """Check that each expected agent-trace hook is installed once with the right fields.

    Returns (problems, redaction modes of the valid hooks, events missing a command). handler_problem
    reports provider-specific handler fields that stop a hook from running.
    """
    expected_by_event = _expected_commands(expected)
    all_expected_commands = {
        command for commands in expected_by_event.values() for command in commands
    }
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    modes: set[str] = set()
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            if event in expected_by_event:
                problems.append(f"{event}: hooks must be a list.")
            continue
        for _, _, group, entry in _agenttrace_handlers(groups):
            matcher, command = group.get("matcher"), entry["command"]
            canonical, mode = _command_and_mode(command)
            key = (event, canonical)
            if key in seen:
                problems.append(f"{event}: duplicate agent-trace hook command {command!r}.")
                continue
            seen.add(key)
            required = expected_by_event.get(event, {}).get(canonical)
            if required is None:
                if canonical in all_expected_commands:
                    problems.append(
                        f"{event}: agent-trace hook {command!r} is assigned to the wrong event."
                    )
                else:
                    problems.append(
                        f"{event}: stale or unexpected agent-trace hook command {command!r}."
                    )
                continue

            valid = True
            if entry.get("type") != required["type"]:
                problems.append(
                    f"{event}: {command!r} has handler type {entry.get('type')!r}, "
                    f"expected {required['type']!r}."
                )
                valid = False
            if not _matcher_matches(event, matcher, required["matcher"]):
                problems.append(
                    f"{event}: matcher is {matcher!r}, "
                    f"expected {_describe_matcher(required['matcher'])} for {command!r}."
                )
                valid = False
            problem = handler_problem(event, entry) if handler_problem else None
            if problem:
                problems.append(f"{event}: {command!r} {problem}")
                valid = False
            if valid:
                modes.add(mode)

    missing: set[str] = set()
    for event, commands in expected_by_event.items():
        for command in commands:
            if (event, command) not in seen:
                missing.add(event)
                problems.append(
                    f"{event}: missing {json.dumps({'type': commands[command]['type'], 'command': command})}."
                )

    if len(modes) > 1:
        problems.append(
            f"{provider} agent-trace hooks use inconsistent redaction modes: "
            + ", ".join(sorted(modes))
            + ". Install one mode consistently."
        )
    return problems, modes, missing


def _check_executable(version: str, provider: str) -> tuple[list[str], str | None]:
    """Check that the agent-strace on PATH reports this version."""
    executable = shutil.which("agent-strace")
    if executable is None:
        return [
            "The agent-strace executable is not on PATH. Install this "
            f"agent-trace release into the same environment used by {provider}."
        ], None
    try:
        probe = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"Cannot run {executable} --version: {exc}"], executable
    expected_version = f"agent-strace {version}"
    if probe.returncode != 0 or probe.stdout.strip() != expected_version:
        return [
            f"agent-trace CLI version mismatch: expected {expected_version!r}; "
            f"got {probe.stdout.strip()!r} (exit {probe.returncode})."
        ], executable
    return [], executable


# Codex plugin loading, as implemented by Codex 0.143.0 through 0.171.0.
_CODEX_PLUGIN_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")
_CODEX_VERSION_DIR = re.compile(r"[A-Za-z0-9._+-]+")
_SEMVER_PRE = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    rf"(?:-({_SEMVER_PRE}(?:\.{_SEMVER_PRE})*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
_CODEX_PLUGIN_MANIFESTS = (
    Path(".codex-plugin", "plugin.json"),
    Path(".claude-plugin", "plugin.json"),
)


class CodexPlugin(NamedTuple):
    """An enabled agent-trace Codex plugin and the hooks Codex loads from it."""

    key: str
    root: Path
    hooks: dict
    hooks_files: list[Path]


def _semver_key(version: str) -> tuple | None:
    """Return a sort key that orders versions like the Rust semver crate, or None."""
    match = _SEMVER.fullmatch(version)
    if match is None:
        return None
    core = tuple(int(part) for part in match.group(1, 2, 3))
    if max(core) >= 2**64:
        return None
    pre, build = match.group(4), match.group(5)
    pre_key = (1, ()) if pre is None else (0, tuple(
        (0, len(part), part) if part.isdigit() else (1, part) for part in pre.split(".")
    ))
    build_key = () if build is None else tuple(
        (0, len(part.lstrip("0")), part.lstrip("0"), len(part)) if part.isdigit() else (1, part)
        for part in build.split(".")
    )
    return (*core, pre_key, build_key)


def _compare_plugin_versions(left: str, right: str) -> int:
    keys = (_semver_key(left), _semver_key(right))
    if None in keys:
        keys = (left, right)
    return (keys[0] > keys[1]) - (keys[0] < keys[1])


def _codex_active_plugin_dir(base: Path) -> Path | None:
    """Return the cached plugin version Codex loads: "local", else the newest."""
    try:
        with os.scandir(base) as entries:
            versions = [
                entry.name
                for entry in entries
                if _CODEX_VERSION_DIR.fullmatch(entry.name)
                and entry.is_dir(follow_symlinks=False)
            ]
    except OSError:
        return None
    if not versions:
        return None
    if "local" in versions:
        return base / "local"
    return base / max(versions, key=functools.cmp_to_key(_compare_plugin_versions))


def _codex_plugin_path(root: Path, value: str) -> Path | None:
    """Resolve a plugin.json path as Codex does, or None when Codex ignores it."""
    relative = value[2:] if value.startswith("./") else ""
    if not relative:
        return None
    windows = os.name == "nt"
    parts = re.split(r"[/\\]", relative) if windows else relative.split("/")
    if ".." in parts or relative.startswith("/"):
        return None
    if windows and (relative.startswith("\\") or re.match(r"[A-Za-z]:", relative)):
        return None
    return root / relative


def _load_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None


def _codex_hooks_map(data: object) -> dict | None:
    """Return the hooks of one Codex hooks file, or None when Codex rejects it."""
    if not isinstance(data, dict) or not set(data) <= {"description", "hooks"}:
        return None
    if not isinstance(data.get("description", ""), (str, type(None))):
        return None
    hooks = data.get("hooks", {})
    return hooks if isinstance(hooks, dict) else None


def _codex_plugin_hooks(root: Path) -> tuple[dict, list[Path]]:
    """Return (hooks by event, files they came from) that Codex loads from a plugin."""
    manifest_path = next(
        (root / path for path in _CODEX_PLUGIN_MANIFESTS if (root / path).is_file()), None
    )
    manifest = _load_json(manifest_path) if manifest_path else None
    if not isinstance(manifest, dict):
        return {}, []
    declared = manifest.get("hooks")
    if isinstance(declared, str):
        declared = [declared]
    paths: list[Path] = []
    inline = None
    if isinstance(declared, list) and all(isinstance(item, str) for item in declared):
        paths = [
            path for path in (_codex_plugin_path(root, item) for item in declared) if path
        ]
    else:
        items = [declared] if isinstance(declared, dict) else declared if isinstance(declared, list) else []
        maps = [_codex_hooks_map(item) for item in items]
        if maps and None not in maps:
            inline = maps
    if inline is not None:
        sources = [(manifest_path, hooks) for hooks in inline]
    else:
        default = root / "hooks" / "hooks.json"
        if not paths and default.is_file():
            paths = [default]
        sources = [(path, _codex_hooks_map(_load_json(path))) for path in paths]

    merged: dict = {}
    files: list[Path] = []
    for path, hooks in sources:
        if not hooks:
            continue
        if path not in files:
            files.append(path)
        for event, groups in hooks.items():
            previous = merged.get(event)
            if isinstance(previous, list) and isinstance(groups, list):
                merged[event] = previous + groups
            elif event not in merged or isinstance(previous, list):
                merged[event] = groups
    return merged, files


def _has_agenttrace_hooks(hooks: object) -> bool:
    return isinstance(hooks, dict) and any(
        isinstance(groups, list) and next(_agenttrace_handlers(groups), None) is not None
        for groups in hooks.values()
    )


def _has_agenttrace_cursor_hooks(data: object) -> bool:
    """True when a Cursor-format hooks.json (flat entries per event) runs agent-strace."""
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    return any(
        isinstance(entry, dict)
        and isinstance(entry.get("command"), str)
        and _AGENTTRACE_COMMAND in _command_and_mode(entry["command"])[0]
        for entries in hooks.values()
        if isinstance(entries, list)
        for entry in entries
    )


def _files_matching(paths: list[Path], matches: Callable[[object], bool]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        try:
            key = path.resolve()
        except (OSError, RuntimeError):
            key = path
        # The project and user paths are one file when run from the home directory.
        if key in seen:
            continue
        seen.add(key)
        if matches(_load_json(path)):
            found.append(path)
    return found


def grok_build_claude_hook_files(project: Path, home: Path) -> list[Path]:
    """Claude Code settings files with agent-trace hooks that Grok Build also runs."""
    return _files_matching(
        [
            project / ".claude" / "settings.local.json",
            project / ".claude" / "settings.json",
            home / ".claude" / "settings.json",
        ],
        lambda data: isinstance(data, dict) and _has_agenttrace_hooks(data.get("hooks")),
    )


def grok_build_cursor_hook_files(project: Path, home: Path) -> list[Path]:
    """Cursor hooks files with agent-trace hooks that Grok Build runs."""
    return _files_matching(
        [project / ".cursor" / "hooks.json", home / ".cursor" / "hooks.json"],
        _has_agenttrace_cursor_hooks,
    )


def _only_agenttrace_hooks(data: object) -> bool:
    """True when a hooks file holds agent-trace hooks and nothing else."""
    if not isinstance(data, dict) or set(data) != {"hooks"}:
        return False
    hooks = data["hooks"]
    if not isinstance(hooks, dict) or not _has_agenttrace_hooks(hooks):
        return False
    for groups in hooks.values():
        if not isinstance(groups, list):
            return False
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                return False
            if len(list(_agenttrace_handlers([group]))) != len(group["hooks"]):
                return False
    return True


def codex_has_agenttrace_hooks(path: Path) -> bool:
    """True when the Codex hooks file at path has at least one agent-trace hook."""
    data = _load_json(path)
    return isinstance(data, dict) and _has_agenttrace_hooks(data.get("hooks"))


def codex_hooks_cleanup(hooks_path: Path) -> str:
    """Say how to take the agent-trace hooks out of a Codex hooks.json.

    Returns a phrase to follow "To keep only the plugin, ". It ends with a
    path or command and no period, so the command can be pasted as is.
    """
    if not _only_agenttrace_hooks(_load_json(hooks_path)):
        return f"delete the entries that run `agent-strace hook` from {hooks_path}"
    backup = hooks_path.with_name(f"{hooks_path.name}.agent-strace.bak")
    if backup.is_file() and not codex_has_agenttrace_hooks(backup):
        return (
            "restore the hooks.json you had before agent-strace setup: "
            f"cp {shlex.quote(str(backup))} {shlex.quote(str(hooks_path))}"
        )
    return f"run: rm {shlex.quote(str(hooks_path))}"


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def codex_plugin_remove_commands(plugins: list[CodexPlugin]) -> str:
    return _join([f"`codex plugin remove {plugin.key}`" for plugin in plugins])


def find_codex_plugins(config_dir: Path) -> list[CodexPlugin]:
    """Return the enabled agent-trace Codex plugins that give Codex agent-trace hooks.

    Matches agent-strace@<any marketplace> in config_dir/config.toml, then
    reads the cached version Codex loads. Like check_codex_hooks_feature,
    only top-level tables are read. Nothing is written.
    """
    try:
        text = (config_dir / "config.toml").read_text(encoding="utf-8-sig")
        feature, entries = _read_codex_plugin_config(text)
    except (OSError, UnicodeError, ValueError):
        return []
    if not feature:
        return []
    # Codex 0.171 and later apply [plugins._default] to entries without enabled.
    default_enabled = entries.get("_default") is not False
    plugins = []
    for key in sorted(entries):
        name, _, marketplace = key.rpartition("@")
        enabled = entries[key]
        if enabled is None:
            enabled = default_enabled
        if name != "agent-strace" or not enabled or not _CODEX_PLUGIN_SEGMENT.fullmatch(marketplace):
            continue
        root = _codex_active_plugin_dir(config_dir / "plugins" / "cache" / marketplace / name)
        if root is None:
            continue
        hooks, files = _codex_plugin_hooks(root)
        if _has_agenttrace_hooks(hooks):
            plugins.append(CodexPlugin(key, root, hooks, files))
    return plugins


def _codex_duplicate_warnings(hooks_path: Path, plugins: list[CodexPlugin]) -> list[str]:
    """Explain agent-trace hooks that Codex loads more than once, and how to keep one."""
    manual = codex_has_agenttrace_hooks(hooks_path)
    count = len(plugins) + int(manual)
    times = "twice" if count == 2 else f"{count} times"
    warnings = []
    if len(plugins) > 1:
        both = "both" if len(plugins) == 2 else "all"
        warnings.append(
            f"The agent-trace Codex plugins {_join([plugin.key for plugin in plugins])} are "
            f"{both} enabled, so Codex records every event {times}. To keep only "
            f"{plugins[0].key}, run {codex_plugin_remove_commands(plugins[1:])}."
        )
    if manual:
        plugin = "plugin" if len(plugins) == 1 else "plugins"
        warnings.append(
            f"{hooks_path} also has agent-trace hooks, so Codex records every event {times}. "
            f"To keep only {hooks_path}, run {codex_plugin_remove_commands(plugins)}. "
            f"To keep only the {plugin}, {codex_hooks_cleanup(hooks_path)}"
        )
    return warnings


def verify_codex_setup(
    hooks_path: Path,
    expected: dict,
    version: str,
    *,
    config_path: Path | None = None,
    details: dict | None = None,
    plugins: list[CodexPlugin] | None = None,
    warnings: list[str] | None = None,
) -> tuple[bool, list[str]]:
    """Verify the correct event, command, and type exactly once, without writes.

    Check the file structure before comparing agent-trace commands. A malformed
    sibling hook can prevent Codex from loading the file. When config_path is
    given, its [features] table must not disable Codex hooks. When plugins
    holds enabled agent-trace Codex plugins (see find_codex_plugins), the hooks
    of the first one are checked instead of hooks_path, and warnings gets a
    note for each other copy of the agent-trace hooks that Codex also runs.
    """
    problems: list[str] = []
    feature_summary = state = None
    if config_path is not None:
        problems, feature_summary, state = _check_codex_config(config_path)
    if plugins:
        hooks = plugins[0].hooks
        if warnings is not None:
            warnings += _codex_duplicate_warnings(hooks_path, plugins)
    else:
        if not hooks_path.is_file():
            problems.append(
                f"Missing Codex hooks config: {hooks_path}. "
                "Run agent-strace setup --cli codex to install it."
            )
            return False, problems

        try:
            installed = json.loads(hooks_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            problems.append(f"Cannot read valid Codex hooks JSON at {hooks_path}: {exc}")
            return False, problems

        hooks = _codex_hooks_map(installed)
        if hooks is None or "hooks" not in installed:
            problems.append(
                f"Invalid Codex hooks structure in {hooks_path}. Expected a hooks object "
                "and only an optional description string."
            )
            return False, problems

    invalid = invalid_hook_field(hooks)
    if invalid:
        problems.append(
            f"Invalid Codex hook field at hooks.{invalid}. Codex can skip the whole file. "
            "Correct the field and run verification again."
        )
        return False, problems

    hook_problems, modes, missing = _check_agenttrace_hooks(hooks, expected, "Codex")
    executable_problems, executable = _check_executable(version, "Codex")
    problems += hook_problems + executable_problems

    if details is not None:
        details["missing_events"] = missing
    # Codex setup generates one handler per event. For an older installation
    # with only missing events, report the valid subset without passing setup.
    if details is not None and len(problems) == len(missing):
        details.update(
            event_count=len(expected["hooks"]) - len(missing),
            event_total=len(expected["hooks"]),
            redaction=next(iter(modes), "default"),
            executable=executable,
            version=f"agent-strace {version}",
        )
        if feature_summary is not None:
            details["hooks_feature"] = feature_summary
        if not plugins and state is not None:
            # Codex canonicalizes an explicit CODEX_HOME, but keeps the
            # default ~/.codex path and the hooks.json filename as written.
            path = hooks_path
            if os.environ.get("CODEX_HOME"):
                path = Path(os.path.realpath(path.parent)) / path.name
            details["hook_trust"] = {
                event: saved_hook_status(state, path, event, i, j, group, entry)
                for event in expected["hooks"]
                if event not in missing
                for i, j, group, entry in _agenttrace_handlers(hooks[event])
            }
    return not problems, problems


def _claude_handler_problem(event: str, entry: dict) -> str | None:
    """Report Claude Code handler fields that stop an agent-trace hook from running."""
    if "if" in entry:
        if event in _CLAUDE_TOOL_EVENTS:
            return 'has an "if" condition, so Claude Code runs it only for matching tool calls. Remove "if".'
        return (
            'has an "if" condition, which Claude Code evaluates only on tool events, '
            'so this hook never runs. Remove "if".'
        )
    if "args" in entry:
        return (
            'has "args", so Claude Code starts the whole command as one executable name, '
            'which fails. Remove "args".'
        )
    return None


def _read_claude_settings(path: Path, scope: str) -> tuple[dict | None, str | None]:
    """Return (settings, problem) for one settings file; settings is None if absent.

    A whitespace-only file reads as {}. For a managed file the OS denies,
    PermissionError propagates, since Claude Code then starts without it.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    except (OSError, UnicodeError) as exc:
        if scope == "managed" and isinstance(exc, PermissionError):
            raise
        return None, f"Cannot read Claude Code {scope} settings {path}: {exc}"
    try:
        settings = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        effect = (
            "Claude Code refuses to start until it is fixed."
            if scope == "managed"
            else "Claude Code reports a settings error and does not apply the file until it is fixed."
        )
        return None, f"Cannot read valid Claude Code {scope} settings JSON at {path}: {exc}. {effect}"
    if not isinstance(settings, dict):
        return None, f"Invalid Claude Code {scope} settings {path}: the top level must be a JSON object."
    if "hooks" in settings and not isinstance(settings["hooks"], dict):
        return None, f"Invalid Claude Code {scope} settings {path}: hooks must be an object."
    return settings, None


def _read_claude_managed(managed_dir: Path) -> tuple[list[tuple[Path, dict]], int, list[str]]:
    """Read managed-settings.json, then managed-settings.d/*.json in name order.

    Returns (files read, count of files the OS denied, problems).
    """
    paths = [managed_dir / "managed-settings.json"]
    drop_ins = managed_dir / "managed-settings.d"
    denied = 0
    problems: list[str] = []
    try:
        paths += sorted(
            (p for p in drop_ins.iterdir() if p.suffix == ".json" and not p.name.startswith(".")),
            key=lambda p: p.name,
        )
    except (FileNotFoundError, NotADirectoryError):
        pass
    except PermissionError:
        denied += 1
    except OSError as exc:
        problems.append(f"Cannot read Claude Code managed settings directory {drop_ins}: {exc}")
    read: list[tuple[Path, dict]] = []
    for path in paths:
        try:
            settings, problem = _read_claude_settings(path, "managed")
        except PermissionError:
            denied += 1
            continue
        if problem:
            problems.append(problem)
        elif settings is not None:
            read.append((path, settings))
    return read, denied, problems


def _managed_bool(value: object) -> bool | None:
    """Read a managed Boolean lock as Claude Code does; None when invalid."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value in ("true", "false"):
        return value == "true"
    return None


def _agenttrace_handlers_by_event(hooks: dict) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {}
    for event, groups in hooks.items():
        if isinstance(groups, list):
            handlers = [entry for _, _, _, entry in _agenttrace_handlers(groups)]
            if handlers:
                found[event] = handlers
    return found


def _claude_extra_hooks(
    path: Path, scope: str, settings: dict, user_handlers: dict[str, list[dict]]
) -> tuple[int, str | None, bool]:
    """Return (agent-trace handler count, problem, global steps aside) for a file other than user settings.

    Claude Code runs a handler defined in several settings files once, so
    only exact copies of the user settings handlers are safe. The exception is
    user hooks from setup --global: they step aside in a repository whose
    project or local settings have agent-trace hooks.
    """
    handlers = _agenttrace_handlers_by_event(settings.get("hooks", {}))
    global_events = set()
    if scope != "managed":
        global_events = {
            event
            for event, entries in user_handlers.items()
            if all(_USER_SCOPE_COMMAND in entry["command"] for entry in entries)
        }
    differing = sorted(
        event
        for event, entries in handlers.items()
        if event not in global_events
        and any(entry not in user_handlers.get(event, []) for entry in entries)
    )
    count = sum(len(entries) for entries in handlers.values())
    steps_aside = any(event in global_events for event in handlers)
    if not differing:
        return count, None, steps_aside
    fix = (
        "Ask your administrator to remove them, or make your user settings hooks identical."
        if scope == "managed"
        else "Remove them, or make them identical to the user settings hooks."
    )
    return count, (
        f"Claude Code {scope} settings {path} have agent-trace hooks for "
        f"{', '.join(differing)} that are not exact copies of the user settings hooks. "
        "Claude Code merges hooks from all settings files and runs only identical "
        f"handlers once, so these can record events twice or with another redaction mode. {fix}"
    ), steps_aside


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return False


def verify_claude_setup(
    settings_path: Path,
    expected: dict,
    version: str,
    *,
    project_dir: Path | None = None,
    managed_dir: Path | None = None,
    details: dict | None = None,
) -> tuple[bool, list[str]]:
    """Verify the agent-trace hooks in Claude Code user settings, without writes.

    settings_path is the user settings file that setup targets, and each
    expected hook must appear there once. Project and local settings in
    project_dir and the managed settings files in managed_dir are read too,
    because they can turn hooks off or add agent-trace hooks that also run.
    Unrelated user hooks are allowed.
    """
    problems: list[str] = []
    modes: set[str] = set()
    user_handlers: dict[str, list[dict]] = {}
    user, problem = _read_claude_settings(settings_path, "user")
    if problem:
        problems.append(problem)
    elif user is None:
        problems.append(f"Missing Claude Code user settings: {settings_path}. {_CLAUDE_SETUP_HINT}")
    else:
        user_handlers = _agenttrace_handlers_by_event(user.get("hooks", {}))
        if not user_handlers:
            problems.append(
                f"No agent-trace hooks in Claude Code user settings {settings_path}. {_CLAUDE_SETUP_HINT}"
            )
        else:
            hook_problems, modes, _ = _check_agenttrace_hooks(
                user["hooks"], expected, "Claude Code", _claude_handler_problem
            )
            problems += hook_problems

    # Settings files that can set disableAllHooks, lowest precedence first.
    files: list[tuple[str, Path, dict]] = [("user", settings_path, user)] if user is not None else []
    layers: list[tuple[str, Path, list[str]]] = []
    if project_dir is not None:
        for scope, name in (("project", "settings.json"), ("local", "settings.local.json")):
            path = project_dir / ".claude" / name
            notes: list[str] = []
            layers.append((scope, path, notes))
            if _same_file(path, settings_path):
                notes.append("same file as user settings")
                continue
            settings, problem = _read_claude_settings(path, scope)
            if problem:
                problems.append(problem)
                continue
            if settings is None:
                notes.append("not found")
                continue
            files.append((scope, path, settings))
            notes.append("found")
            count, problem, steps_aside = _claude_extra_hooks(path, scope, settings, user_handlers)
            if problem:
                problems.append(problem)
            elif steps_aside:
                notes.append(
                    f"{count} agent-trace hooks; the global user hooks step aside in this repository"
                )
            elif count:
                notes.append(f"{count} agent-trace hooks identical to user settings")

    managed: dict[str, tuple[object, Path]] = {}
    managed_notes: list[str] = []
    if managed_dir is not None:
        read, denied, managed_problems = _read_claude_managed(managed_dir)
        problems += managed_problems
        layers.append(("managed", managed_dir, managed_notes))
        if read:
            managed_notes.append(f"{len(read)} file{'s' if len(read) != 1 else ''} read")
        if denied:
            managed_notes.append(
                f"{denied} not readable, so Claude Code skips {'it' if denied == 1 else 'them'}"
            )
        if not read and not denied:
            managed_notes.append("no managed settings files")
        copies = 0
        for path, settings in read:
            count, problem, _ = _claude_extra_hooks(path, "managed", settings, user_handlers)
            copies += count
            if problem:
                problems.append(problem)
            # A later file replaces a single value. A null leaves an earlier value in place.
            for key in ("allowManagedHooksOnly", "disableAllHooks"):
                if settings.get(key) is not None:
                    managed[key] = (settings[key], path)
        if copies:
            managed_notes.append(f"{copies} agent-trace hooks identical to user settings")

    if "allowManagedHooksOnly" in managed:
        value, source = managed["allowManagedHooksOnly"]
        flag = _managed_bool(value)
        if flag is False:
            managed_notes.append("allowManagedHooksOnly = false")
        else:
            invalid = "" if flag else ", which Claude Code reads as true because it is invalid"
            problems.append(
                f"Claude Code managed settings {source} set allowManagedHooksOnly to "
                f"{json.dumps(value)}{invalid}. Only managed hooks run, so the agent-trace hooks "
                f"in {settings_path} are blocked. Ask your administrator to remove that setting."
            )

    for scope, path, settings in files:
        if "disableAllHooks" in settings and not isinstance(settings["disableAllHooks"], bool):
            problems.append(
                f"Invalid Claude Code {scope} settings {path}: disableAllHooks must be true or false."
            )
    winner = None
    if "disableAllHooks" in managed:
        value, source = managed["disableAllHooks"]
        if not isinstance(value, bool):
            managed_notes.append(
                f"disableAllHooks = {json.dumps(value)}, ignored because it is not true or false"
            )
        else:
            # Managed settings take precedence over every other settings file.
            winner = "managed"
            if value:
                problems.append(
                    f"Claude Code hooks are disabled by managed settings {source}: "
                    "disableAllHooks = true. Ask your administrator to remove that setting."
                )
            else:
                managed_notes.append("disableAllHooks = false")
    if winner is None:
        setters = [
            (scope, path, settings["disableAllHooks"])
            for scope, path, settings in files
            if isinstance(settings.get("disableAllHooks"), bool)
        ]
        if setters:
            winner, path, value = setters[-1]
            if value:
                fix = "Remove it or set it to false."
                if winner == "project":
                    local = project_dir / ".claude" / "settings.local.json"
                    fix = f"Remove it, or set disableAllHooks to false in {local} for this project only."
                problems.append(
                    f"Claude Code hooks are disabled in {path}: disableAllHooks = true. {fix}"
                )
            elif user is not None and user.get("disableAllHooks") is True:
                problems.append(
                    f"Claude Code hooks are disabled in {settings_path}: disableAllHooks = true. "
                    f"{winner.capitalize()} settings {path} turn them back on only in this project, "
                    "so other projects run no hooks. Remove it or set it to false."
                )
    for scope, path, notes in layers:
        settings = next((s for sc, _, s in files if sc == scope), None)
        if settings is not None and isinstance(settings.get("disableAllHooks"), bool):
            value = settings["disableAllHooks"]
            note = f"disableAllHooks = {json.dumps(value)}"
            if value and winner != scope:
                note += f", overridden by {winner} settings"
            notes.append(note)

    executable_problems, executable = _check_executable(version, "Claude Code")
    problems += executable_problems

    if not problems and details is not None:
        details.update(
            event_count=len(expected["hooks"]),
            event_total=len(expected["hooks"]),
            redaction=next(iter(modes), "default"),
            executable=executable,
            version=f"agent-strace {version}",
            layers=[(scope, path, "; ".join(notes)) for scope, path, notes in layers],
        )
    return not problems, problems


# Machine-wide (managed) installs: `setup --managed --verify`.

_AGENTTRACE_EXECUTABLES = ("agent-strace", "agent-strace.exe")
_MANAGED_COMMAND_KEYS = ("command", "bash", "powershell", "exec")


def posix_owner_problem(path: Path) -> str | None:
    """Return why a non-root user could change ``path``, or None (POSIX only)."""
    if os.name != "posix":
        return None
    try:
        info = path.stat()
    except OSError as exc:
        return f"Cannot stat {path}: {exc}"
    if info.st_uid != 0:
        return f"{path} is not owned by root"
    if info.st_mode & 0o022:
        return f"{path} is group- or world-writable"
    return None


def _executable_name(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return re.split(r"[\\/]", value)[-1].lower()


def _mentions_agenttrace(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    for key in _MANAGED_COMMAND_KEYS:
        value = entry.get(key)
        if isinstance(value, str) and (
            "agent-strace" in value or _executable_name(value) in _AGENTTRACE_EXECUTABLES
        ):
            return True
    return False


def _managed_executable(entry: dict, key: str) -> str | None:
    value = entry.get(key)
    if isinstance(value, str) and _executable_name(value) in _AGENTTRACE_EXECUTABLES:
        return value
    return None


def _run_version(executable: str, version: str) -> tuple[str | None, str]:
    """Return (problem, reported version) for ``executable --version``."""
    try:
        probe = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"Cannot run {executable} --version: {exc}", ""
    reported = probe.stdout.strip()
    expected = f"agent-strace {version}"
    if probe.returncode != 0 or reported != expected:
        return (
            f"agent-trace CLI version mismatch at {executable}: expected {expected!r}; "
            f"got {reported!r} (exit {probe.returncode})."
        ), reported
    return None, reported


def _executable_warnings(executable: str, owner_problem: Callable[[Path], str | None]) -> list[str]:
    problem = owner_problem(Path(executable))
    if problem:
        return [
            f"{problem}, so a user may be able to replace or remove the hook executable. "
            "Install agent-strace in a root-owned location."
        ]
    return []


def _check_managed_events(
    found: dict[str, list],
    expected: dict,
    matches: Callable[[str, object, dict], bool],
    product: str,
) -> list[str]:
    problems: list[str] = []
    for event, expected_entries in expected["hooks"].items():
        want = expected_entries[0]
        entries = found.get(event, [])
        exact = [entry for entry in entries if matches(event, entry, want)]
        if not entries:
            problems.append(f"{product} managed hooks: missing agent-trace hook for {event}.")
        elif not exact:
            problems.append(
                f"{product} managed hooks: the agent-trace hook for {event} is not the "
                "metadata-only handler that setup --managed prints."
            )
        elif len(entries) > 1:
            problems.append(
                f"{product} managed hooks: {len(entries)} agent-trace hooks for {event}; "
                "each event would be recorded more than once. Keep one."
            )
    return problems


def _read_json_object(path: Path) -> tuple[dict | None, str | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeError, ValueError) as exc:
        return None, f"Cannot read valid JSON at {path}: {exc}"
    if not isinstance(data, dict):
        return None, f"Invalid hooks file {path}: the top level must be a JSON object."
    return data, None


def _copilot_hook_entries(config: dict) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {}
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return found
    for event, entries in hooks.items():
        if isinstance(entries, list):
            mine = [entry for entry in entries if _mentions_agenttrace(entry)]
            if mine:
                found[event] = mine
    return found


_COPILOT_PLUGIN_MANIFESTS = (
    Path(".plugin") / "plugin.json",
    Path("plugin.json"),
    Path(".github") / "plugin" / "plugin.json",
    Path(".claude-plugin") / "plugin.json",
)
_COPILOT_PLUGIN_HOOK_FILES = (
    Path("hooks.json"),
    Path("hooks") / "hooks.json",
    Path("com.github.copilot") / "hooks" / "hooks.json",
)


def _read_commented_json(path: Path) -> dict:
    """Read a JSON object that may contain whole-line ``//`` comments, or return {}."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    lines = [line for line in split_lf_lines(text) if not line.lstrip().startswith("//")]
    try:
        data = json.loads("\n".join(lines))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _copilot_disabled_plugins(config_dir: Path) -> tuple[set[str], set[str]]:
    """Return copilot_disabled_plugins() of the settings files in *config_dir*."""
    return copilot_disabled_plugins(
        _read_commented_json(config_dir / "settings.json"), _read_commented_json(config_dir / "config.json")
    )


def copilot_disabled_plugins(settings: dict, config: dict) -> tuple[set[str], set[str]]:
    """Return (disabled ``name@marketplace`` keys, disabled install paths).

    *settings* and *config* are the contents of Copilot CLI's settings.json and
    config.json.
    """
    keys: set[str] = set()
    paths: set[str] = set()
    enabled = settings.get("enabledPlugins")
    if isinstance(enabled, dict):
        keys.update(key for key, value in enabled.items() if value is False)
    installed = config.get("installedPlugins")
    if isinstance(installed, list):
        for item in installed:
            if not isinstance(item, dict) or item.get("enabled") is not False:
                continue
            if isinstance(item.get("cache_path"), str):
                paths.add(os.path.normpath(item["cache_path"]))
            if item.get("name") and item.get("marketplace"):
                keys.add(f"{item['name']}@{item['marketplace']}")
    return keys, paths


def _plugin_hook_configs(plugin_dir: Path) -> Iterator[dict]:
    manifest: dict = {}
    for relative in _COPILOT_PLUGIN_MANIFESTS:
        data, _ = _read_json_object(plugin_dir / relative)
        if data is not None:
            manifest = data
            break
    declared = manifest.get("hooks")
    if isinstance(declared, dict):
        yield declared
    paths = [declared] if isinstance(declared, str) else declared if isinstance(declared, list) else []
    candidates = [Path(p) for p in paths if isinstance(p, str)] + list(_COPILOT_PLUGIN_HOOK_FILES)
    for relative in candidates:
        config, _ = _read_json_object(plugin_dir / relative)
        if config:
            yield config


def find_copilot_plugins(config_dir: Path) -> list[Path]:
    """Return enabled installed Copilot CLI plugins that register agent-trace hooks.

    Plugins live in ``<config_dir>/installed-plugins/<marketplace>/<plugin>``
    (``_direct/<id>`` for direct installs). Reads files only.
    """
    root = config_dir / "installed-plugins"
    try:
        plugin_dirs = sorted(path for path in root.glob("*/*") if path.is_dir())
    except OSError:
        return []
    disabled_keys, disabled_paths = _copilot_disabled_plugins(config_dir)
    found: list[Path] = []
    for plugin_dir in plugin_dirs:
        key = f"{plugin_dir.name}@{plugin_dir.parent.name}"
        if key in disabled_keys or os.path.normpath(str(plugin_dir)) in disabled_paths:
            continue
        if any(_copilot_hook_entries(config) for config in _plugin_hook_configs(plugin_dir)):
            found.append(plugin_dir)
    return found


def verify_copilot_managed(
    policy_dir: Path,
    expected_for: Callable[[str], dict],
    version: str,
    *,
    user_hooks_dir: Path | None = None,
    plugin_dirs: list[Path] | None = None,
    details: dict | None = None,
    owner_problem: Callable[[Path], str | None] | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Check Copilot CLI policy hooks for metadata-only agent-trace capture.

    Returns (ok, problems, warnings). Reads files only; runs the installed
    hook executable with ``--version``.
    """
    owner_problem = owner_problem or posix_owner_problem
    problems: list[str] = []
    warnings: list[str] = []
    if not policy_dir.is_dir():
        return False, [
            f"No Copilot CLI policy directory at {policy_dir}. "
            "Run agent-strace setup --managed --cli copilot and install the printed file."
        ], warnings
    dir_problem = owner_problem(policy_dir)
    if dir_problem:
        problems.append(f"{dir_problem}; a non-root user could remove policy files.")

    found: dict[str, list[dict]] = {}
    files: list[Path] = []
    for path in sorted(policy_dir.glob("*.json"), key=lambda p: p.name):
        config, problem = _read_json_object(path)
        if problem:
            problems.append(problem)
            continue
        entries = _copilot_hook_entries(config or {})
        if not entries:
            continue
        files.append(path)
        file_problem = owner_problem(path)
        if file_problem:
            problems.append(
                f"{file_problem}. Copilot CLI requires policy files to be owned by root "
                "and not group- or world-writable."
            )
        for event, mine in entries.items():
            found.setdefault(event, []).extend(mine)

    executable = next(
        (exe for entries in found.values() for entry in entries
         if (exe := _managed_executable(entry, "exec"))),
        None,
    )
    if executable is None:
        problems.append(
            f"No agent-trace policy hooks with an exec path in {policy_dir}. "
            "Run agent-strace setup --managed --cli copilot and install the printed file."
        )
        return False, problems, warnings

    expected = expected_for(executable)

    def matches(_event: str, entry: dict, want: dict) -> bool:
        return (
            entry.get("type", "command") == "command"
            and entry.get("exec") == want["exec"]
            and entry.get("args") == want["args"]
            and not any(key in entry for key in ("command", "bash", "powershell"))
        )

    problems += _check_managed_events(found, expected, matches, "Copilot CLI")
    version_problem, reported = _run_version(executable, version)
    if version_problem:
        problems.append(version_problem)
    warnings += _executable_warnings(executable, owner_problem)

    if user_hooks_dir is not None and user_hooks_dir.is_dir():
        for path in sorted(user_hooks_dir.glob("*.json")):
            config, _ = _read_json_object(path)
            if config and _copilot_hook_entries(config):
                warnings.append(
                    f"User-level agent-trace hooks in {path} also run, with full content capture "
                    "and their own redaction mode. Remove that file for metadata-only capture."
                )
    for plugin_dir in plugin_dirs or []:
        warnings.append(
            f"The agent-trace Copilot CLI plugin at {plugin_dir} also registers hooks, with full "
            "content capture, so each event is recorded twice. Uninstall it for metadata-only capture."
        )

    if details is not None:
        details.update(
            files=files,
            event_count=sum(1 for event in expected["hooks"] if found.get(event)),
            event_total=len(expected["hooks"]),
            executable=executable,
            version=reported,
        )
    return not problems, problems, warnings


def _claude_handlers(hooks: object) -> dict[str, list[tuple[object, dict]]]:
    """Return {event: [(matcher, handler)]} for handlers that run agent-strace."""
    found: dict[str, list[tuple[object, dict]]] = {}
    if not isinstance(hooks, dict):
        return found
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            for handler in group["hooks"]:
                if _mentions_agenttrace(handler):
                    found.setdefault(event, []).append((group.get("matcher"), handler))
    return found


def verify_claude_managed(
    managed_dir: Path,
    expected_for: Callable[[str], dict],
    version: str,
    *,
    user_settings_path: Path | None = None,
    details: dict | None = None,
    owner_problem: Callable[[Path], str | None] | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Check Claude Code managed settings files for metadata-only agent-trace hooks.

    Returns (ok, problems, warnings). Reads managed-settings.json and
    managed-settings.d/*.json only; runs the hook executable with ``--version``.
    """
    owner_problem = owner_problem or posix_owner_problem
    problems: list[str] = []
    warnings: list[str] = []
    read, denied, read_problems = _read_claude_managed(managed_dir)
    problems += read_problems
    if denied:
        problems.append(
            f"The OS denied reading {denied} Claude Code managed settings path(s) under "
            f"{managed_dir}. Claude Code starts without a managed file it cannot read, so "
            "make the files readable by developers (mode 0644)."
        )

    found: dict[str, list[tuple[object, dict]]] = {}
    files: list[Path] = []
    disable_all: bool | None = None
    allow_managed_only: bool | None = None
    for path, settings in read:
        handlers = _claude_handlers(settings.get("hooks"))
        value = _managed_bool(settings.get("disableAllHooks"))
        if value is not None:
            disable_all = value
        value = _managed_bool(settings.get("allowManagedHooksOnly"))
        if value is not None:
            allow_managed_only = value
        if not handlers:
            continue
        files.append(path)
        file_problem = owner_problem(path)
        if file_problem:
            problems.append(f"{file_problem}; a non-root user could change the managed hooks.")
        for event, entries in handlers.items():
            found.setdefault(event, []).extend(entries)

    drop_ins = managed_dir / "managed-settings.d"
    if any(path.parent == drop_ins for path in files):
        dir_problem = owner_problem(drop_ins)
        if dir_problem:
            problems.append(f"{dir_problem}; a non-root user could remove the drop-in file.")
    if disable_all:
        problems.append(
            f"Claude Code managed settings under {managed_dir} set disableAllHooks = true, "
            "which turns off managed hooks too. Remove it."
        )

    executable = next(
        (exe for entries in found.values() for _, handler in entries
         if isinstance(handler.get("args"), list)
         and (exe := _managed_executable(handler, "command"))),
        None,
    )
    if executable is None:
        problems.append(
            f"No agent-trace exec-form hooks in Claude Code managed settings under {managed_dir}. "
            "Run agent-strace setup --managed --cli claude and install the printed file."
        )
        return False, problems, warnings

    expected = expected_for(executable)
    expected_matchers = {
        event: groups[0].get("matcher") for event, groups in expected["hooks"].items()
    }

    def matches(event: str, entry: tuple[object, dict], want: dict) -> bool:
        matcher, handler = entry
        want_handler = want["hooks"][0]
        return (
            _matcher_matches(event, matcher, expected_matchers[event])
            and handler.get("type") == "command"
            and handler.get("command") == want_handler["command"]
            and handler.get("args") == want_handler["args"]
        )

    problems += _check_managed_events(found, expected, matches, "Claude Code")
    version_problem, reported = _run_version(executable, version)
    if version_problem:
        problems.append(version_problem)
    warnings += _executable_warnings(executable, owner_problem)

    if user_settings_path is not None and not allow_managed_only:
        user, _ = _read_claude_settings(user_settings_path, "user")
        if user and _claude_handlers(user.get("hooks")):
            warnings.append(
                f"User settings {user_settings_path} have agent-trace hooks that also run, with "
                "full content capture. Remove them, or set allowManagedHooksOnly in managed settings."
            )

    if details is not None:
        details.update(
            files=files,
            event_count=sum(1 for event in expected["hooks"] if found.get(event)),
            event_total=len(expected["hooks"]),
            executable=executable,
            version=reported,
            allow_managed_hooks_only=bool(allow_managed_only),
        )
    return not problems, problems, warnings
