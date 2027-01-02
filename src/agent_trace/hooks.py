"""Agent CLI hooks integration.

Captures hook-visible tool calls from supported agent CLIs, not just MCP
calls. Uses provider hook systems such as Claude Code, OpenAI Codex, Gemini,
Cursor, and GitHub Copilot, and the agent-strace OpenCode plugin.

Usage:
    # In .claude/settings.json or ~/.claude/settings.json:
    {
      "hooks": {
        "PreToolUse": [{
          "matcher": "",
          "hooks": [{"type": "command", "command": "agent-strace hook pre-tool"}]
        }],
        "PostToolUse": [{
          "matcher": "",
          "hooks": [{"type": "command", "command": "agent-strace hook post-tool"}]
        }],
        "PostToolUseFailure": [{
          "matcher": "",
          "hooks": [{"type": "command", "command": "agent-strace hook post-tool-failure"}]
        }],
        "SessionStart": [{
          "hooks": [{"type": "command", "command": "agent-strace hook session-start"}]
        }],
        "SessionEnd": [{
          "hooks": [{"type": "command", "command": "agent-strace hook session-end"}]
        }]
      }
    }

The hook script reads JSON from stdin (provided by Claude Code), converts
it to a TraceEvent, and appends it to the active session's trace store.

Session state is tracked via an .active-session file in the flat trace store
or active workspace store so hooks running as separate processes can find the
current session without colliding with another workspace.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .capture_settings import (
    TOOL_ERROR_CHARS,
    TOOL_OUTPUT_CHARS,
    MaskingError,
    ToolOutputLimits,
    load_tool_output_limits,
    masking_env,
    masking_root,
)
from .event_data import (
    CODE_STATE_KEY,
    MASKING_ERROR,
    MASKING_ERROR_KEY,
    MASKING_KEY,
    MASKING_ON,
    MASKING_PACKS_KEY,
    MASKING_PATTERNS_KEY,
    WORKING_TREE_KEY,
    app_generated_prompt,
)
from .failures import is_failed_response
from .fileutil import split_lf_lines
from .global_scope import (
    DEDUPE_FILE,
    USER_SCOPE,
    claim_duplicate,
    note_project_event,
    user_scope_skip_reason,
)
from .models import (
    MAX_EVENT_DEPTH,
    EventType,
    SessionMeta,
    TraceEvent,
    usable_count,
    usable_number,
    usable_object,
    usable_text,
    usable_time,
)
from .pairing import hook_call_timestamp, link_response, match_hook_tool_call
from .read_context import (
    OUTPUT_CHARS_KEY,
    OUTPUT_COUNTS_KEY,
    OUTPUT_SHA256_KEY,
    extract_read_metadata,
    reads_file,
    pop_content_digests,
    restore_content_digests,
)
from .redact import redact_data, redact_data_with_status, redaction_enabled
from .store import (
    DEFAULT_TRACE_DIR,
    TRACE_DIR_ENV,
    TraceStore,
    _write_atomic,
    validate_session_id,
)
from . import telemetry as _product_telemetry

if TYPE_CHECKING:
    from .identifiers import Masker

# Pending tool calls are tracked in a file so separate hook processes
# can link PostToolUse back to PreToolUse for latency measurement.
# The file is keyed by event_id (not tool name) so concurrent calls to
# the same tool don't overwrite each other. It only exists while calls are
# in flight and is removed when its session ends.
_PENDING_FILE = ".pending-calls.json"

# Each Claude Code session gets its own state files, derived from the
# session ID passed in the SessionStart payload.  This prevents concurrent
# agents sharing the same AGENT_TRACE_DIR from corrupting each other.
_CLAUDE_SESSION_ID_ENV = "AGENT_TRACE_CLAUDE_SESSION_ID"
_CODEX_SESSION_ID_ENV = "AGENT_TRACE_CODEX_SESSION_ID"
_GEMINI_SESSION_ID_ENV = "AGENT_TRACE_GEMINI_SESSION_ID"
_CURSOR_SESSION_ID_ENV = "AGENT_TRACE_CURSOR_SESSION_ID"
_COPILOT_SESSION_ID_ENV = "AGENT_TRACE_COPILOT_SESSION_ID"
_OPENCODE_SESSION_ID_ENV = "AGENT_TRACE_OPENCODE_SESSION_ID"
_AMP_SESSION_ID_ENV = "AGENT_TRACE_AMP_SESSION_ID"
_HOOK_STORE_DIR: ContextVar[str | None] = ContextVar(
    "agent_trace_hook_store_dir",
    default=None,
)
_HOOK_METADATA_ONLY: ContextVar[bool] = ContextVar(
    "agent_trace_hook_metadata_only",
    default=False,
)

# What masks identifiers in this process, or None when masking is off. See
# identifiers.py. hook_main sets it from the config file of the payload's cwd.
_HOOK_MASKER: ContextVar[Masker | None] = ContextVar("agent_trace_hook_masker", default=None)
# Set instead when masking is on and its settings cannot be used.
_HOOK_MASKING_ERROR: ContextVar[MaskingError | None] = ContextVar(
    "agent_trace_hook_masking_error",
    default=None,
)

_HOOK_CODE_STATE: ContextVar[bool] = ContextVar(
    "agent_trace_hook_code_state",
    default=False,
)
# ``agent-strace hook --code-state pre-tool``: record the state of the code
# around each test or check. See code_state.py. The result hook needs no flag:
# it records its side when the pending call has one.
CODE_STATE_FLAG = "--code-state"

# ``agent-strace hook --metadata-only``: keep event types, timing, IDs and the
# keys below; replace every other value (prompts, responses, tool arguments
# and results, errors, paths, diffs) before the event is written. Secret
# redaction is always on in this mode, whatever the environment says.
METADATA_ONLY_FLAG = "--metadata-only"
CAPTURE_MODE_KEY = "capture"
CAPTURE_METADATA_ONLY = "metadata-only"
OMITTED = "[OMITTED]"
# The keys below, and those in _METADATA_SHAPED_KEYS, are what push sends as
# recorded. login.CONSENT_NOTICE names each of them: a key added here must be
# added there too (tests/test_push.py compares the two).
_METADATA_KEYS = frozenset({
    "mode",
    "provider",
    "source",
    "model",
    "permission_mode",
    "redaction",
    "hook_config",
    CAPTURE_MODE_KEY,
    "tool_name",
    "tool_use_id",
    "turn_id",
    "hook_event",
    "hook_event_name",
    "stop_reason",
    "reason",
    "status",
    "duration_ms",
    "agent_id",
    "agent_type",
    "agent_name",
    "child_session_id",
    "child_link",
    "token_usage",
    "input_tokens",
    "output_tokens",
    "total_tokens",
})
# Keys kept whole only when the value is a string of this shape. An OpenCode
# background shell's ID links the shell to its completion.
_METADATA_SHAPED_KEYS = {
    "opencode_shell_ref": re.compile(r"[0-9a-f]{24}"),
}

_READ_METADATA_SAFE_KEYS = frozenset({
    "start_line",
    "end_line",
    "total_lines",
    "bytes",
    "summary",
    "sha256",
})


def _metadata_only_read(read: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    result: dict[str, Any] = {}
    changed = False
    for key, value in read.items():
        if key in _READ_METADATA_SAFE_KEYS or value is None or isinstance(value, (bool, int, float)):
            result[key] = value
        elif isinstance(value, str):
            result[key] = OMITTED if value else value
            changed = changed or bool(value)
        elif isinstance(value, dict):
            result[key] = {str(name): OMITTED for name in value}
            changed = changed or bool(value)
        elif isinstance(value, list):
            result[key] = []
            changed = changed or bool(value)
        else:
            result[key] = OMITTED
            changed = True
    return result, changed


# The texts ``config_inventory`` keeps: enough to match a digest with a known
# file, and to say why one is missing. All but the digests are fixed words.
_INVENTORY_SAFE_KEYS = frozenset({"kind", "scope", "digest", "reason"})


def _metadata_only_inventory(inventory: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``config_inventory`` with every other text omitted."""
    def kept(entry: Mapping[str, Any]) -> dict[str, Any]:
        return {
            key: value if key in _INVENTORY_SAFE_KEYS or value is None or isinstance(value, (bool, int))
            else OMITTED
            for key, value in entry.items()
        }

    lists = {key: [kept(entry) for entry in value if isinstance(entry, Mapping)]
             for key, value in inventory.items() if isinstance(value, list)}
    return {**kept(inventory), **lists}


def metadata_only_data(data: dict, *, event_type: str = "") -> tuple[dict, bool]:
    """Return (data without content values, whether anything was omitted).

    Keys in ``_METADATA_KEYS`` keep their values. A string value becomes
    ``OMITTED``, an object keeps only its key names, and a list becomes
    empty. Numbers, Booleans and nulls are kept. Within ``read``, paths and
    URLs become ``OMITTED`` while line ranges, byte counts, summaries and
    content hashes are preserved. ``config_inventory`` keeps its lists, with
    the kind, scope, digest and reason of each entry. Callers supplying an event type
    can also opt in to fixed Boolean annotations via AGENT_STRACE_METADATA_FACTS.
    """
    result: dict = {}
    changed = False
    for key, value in data.items():
        if key == "read" and isinstance(value, Mapping):
            sanitized_read, read_changed = _metadata_only_read(value)
            result[key] = sanitized_read
            changed = changed or read_changed
        elif key == "config_inventory" and isinstance(value, Mapping):
            result[key] = _metadata_only_inventory(value)
            changed = changed or result[key] != value
        elif (key in _METADATA_SHAPED_KEYS and isinstance(value, str)
              and _METADATA_SHAPED_KEYS[key].fullmatch(value)):
            result[key] = value
        elif key in _METADATA_KEYS or value is None or isinstance(value, (bool, int, float)):
            result[key] = value
        elif isinstance(value, str):
            result[key] = OMITTED if value else value
            changed = changed or bool(value)
        elif isinstance(value, dict):
            result[key] = {str(name): OMITTED for name in value}
            changed = changed or bool(value)
        elif isinstance(value, list):
            result[key] = []
            changed = changed or bool(value)
        else:
            result[key] = OMITTED
            changed = True
    result[CAPTURE_MODE_KEY] = CAPTURE_METADATA_ONLY
    if event_type and (facts := os.environ.get("AGENT_STRACE_METADATA_FACTS")):
        from .metadata_facts import annotate_metadata

        annotate_metadata(facts, event_type, data, result)
    return result, changed

_PROVIDER_ENV = {
    "claude": _CLAUDE_SESSION_ID_ENV,
    "codex": _CODEX_SESSION_ID_ENV,
    "gemini": _GEMINI_SESSION_ID_ENV,
    "cursor": _CURSOR_SESSION_ID_ENV,
    "copilot": _COPILOT_SESSION_ID_ENV,
    "opencode": _OPENCODE_SESSION_ID_ENV,
    "amp": _AMP_SESSION_ID_ENV,
}

_PROVIDER_AGENT = {
    "claude": "claude-code",
    "codex": "openai-codex",
    "gemini": "gemini-cli",
    "cursor": "cursor-agent",
    "copilot": "github-copilot",
    "opencode": "opencode",
    "amp": "amp",
}


def _get_store_dir() -> str:
    env_dir = os.environ.get(TRACE_DIR_ENV)
    if env_dir:
        return env_dir
    return _HOOK_STORE_DIR.get() or DEFAULT_TRACE_DIR


def _payload_cwd(input_data: dict | None) -> str | None:
    """Return the agent's working directory from a hook payload, if usable.

    Agents may run hooks from another directory (GitHub Copilot CLI runs
    plugin hooks from the plugin directory), so the payload ``cwd`` is the
    workspace, not the hook process working directory.
    """
    cwd = (input_data or {}).get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return None

    try:
        workspace = Path(cwd)
        if not workspace.is_absolute() or not workspace.is_dir():
            return None
    except (OSError, ValueError):
        return None

    return cwd


def _payload_store_dir(input_data: dict) -> str | None:
    """Resolve a safe workspace-local trace directory from a hook payload."""
    cwd = _payload_cwd(input_data)
    if cwd is None:
        return None
    return str(Path(cwd) / ".agent-traces")


# Cursor app hooks, checked against Cursor 3.15.6. Every payload carries
# cursor_version and the open folders in workspace_roots. The top-level cwd of
# a shell or tool hook is the command's directory, not the workspace.
_CURSOR_HOOK_STEPS = frozenset({
    "beforeShellExecution", "beforeMCPExecution", "afterShellExecution",
    "afterMCPExecution", "beforeReadFile", "afterFileEdit",
    "beforeTabFileRead", "afterTabFileEdit", "stop", "beforeSubmitPrompt",
    "afterAgentResponse", "afterAgentThought", "sessionStart", "sessionEnd",
    "preCompact", "subagentStart", "subagentStop", "preToolUse",
    "postToolUse", "postToolUseFailure", "workspaceOpen",
})
# Python and JavaScript regexes differ, so only matchers made of these
# characters are compared; anything else leaves the hooks file unknown.
_CURSOR_PLAIN_MATCHER = re.compile(r"[A-Za-z0-9_|.*^$:/ -]*")
_AGENT_STRACE_HOOK = "agent-strace hook "


def _is_cursor_app_payload(data: Mapping[str, Any]) -> bool:
    return (
        "cursor_version" in data
        and isinstance(data.get("hook_event_name"), str)
        and isinstance(data.get("workspace_roots"), list)
    )


def _cursor_root_path(value: str) -> str:
    """Turn a workspace_roots entry, a URI path such as /c:/repo, into a path."""
    if re.match(r"/[A-Za-z]:(?:/|$)", value):
        return value[1:]
    return value


def _resolved(path: Path) -> Path | None:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _resolved_cwd() -> Path | None:
    try:
        return Path.cwd().resolve()
    except (OSError, RuntimeError):
        return None


def _cursor_workspace_root(data: Mapping[str, Any]) -> Path | None:
    """Return the open folder a Cursor hook belongs to.

    That is the folder holding the hook process, since Cursor runs project
    hooks from the project root, else the first folder, as CURSOR_PROJECT_DIR.
    """
    roots = []
    for value in data.get("workspace_roots") or ():
        if not isinstance(value, str) or not value:
            continue
        try:
            root = Path(_cursor_root_path(value))
            if root.is_absolute() and root.is_dir():
                roots.append(root)
        except (OSError, ValueError):
            continue
    if not roots:
        return None
    here = _resolved_cwd()
    if here is not None:
        for root in roots:
            resolved = _resolved(root)
            if resolved is not None and (here == resolved or resolved in here.parents):
                return root
    return roots[0]


def _cursor_hook_script_valid(script: Any) -> bool:
    if not isinstance(script, dict):
        return False
    kind = script.get("type", "command")
    if kind == "command":
        if not isinstance(script.get("command"), str):
            return False
    elif kind == "prompt":
        prompt = script.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return False
        model = script.get("model", "unset")
        if not isinstance(model, str) or not model.strip():
            return False
    else:
        return False
    if "matcher" in script:
        matcher = script["matcher"]
        if not isinstance(matcher, str) or not _CURSOR_PLAIN_MATCHER.fullmatch(matcher):
            return False
        if matcher not in ("", "*"):
            try:
                re.compile(matcher)
            except re.error:
                return False
    if "timeout" in script:
        timeout = script["timeout"]
        if not isinstance(timeout, float) or not timeout > 0:
            return False
    if "loop_limit" in script:
        limit = script["loop_limit"]
        if limit is not None and not (isinstance(limit, float) and limit.is_integer() and limit > 0):
            return False
    return "failClosed" not in script or isinstance(script["failClosed"], bool)


def _cursor_hooks_valid(config: Any) -> bool:
    """Mirror Cursor's hooks.json checks; one error makes it skip the file."""
    if not isinstance(config, dict):
        return False
    version = config.get("version")
    if not (isinstance(version, float) and version.is_integer() and version >= 1):
        return False
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return False
    return all(
        step in _CURSOR_HOOK_STEPS
        and isinstance(scripts, list)
        and all(_cursor_hook_script_valid(script) for script in scripts)
        for step, scripts in hooks.items()
    )


def _reject_json_constant(name: str) -> None:
    raise ValueError(f"not JSON: {name}")


def _cursor_hook_entries(path: Path) -> dict[str, list[dict]] | None:
    """Return the agent-strace command entries in a Cursor hooks file, by step.

    {} when the file does not exist. None when Cursor might read it
    differently: unreadable, not plain JSON (Cursor allows comments), or
    failing a check that makes Cursor skip the whole file.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    try:
        # JavaScript numbers are floats: parse them the same way.
        config = json.loads(text, parse_int=float, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return None
    if not _cursor_hooks_valid(config):
        return None
    entries: dict[str, list[dict]] = {}
    for step, scripts in config["hooks"].items():
        ours = [
            script for script in scripts
            if script.get("type", "command") == "command"
            and _AGENT_STRACE_HOOK in script["command"]
        ]
        if ours:
            entries[step] = ours
    return entries


def _cursor_hook_copy(data: Mapping[str, Any], provider: str) -> str | None:
    """Tell which copy of a doubly installed Cursor hook this process is.

    Cursor runs ~/.cursor/hooks.json from ~/.cursor, and a trusted project's
    .cursor/hooks.json from the project root, side by side, and does not
    merge identical entries. Returns "skip" for the project copy when the user
    file has every agent-strace entry the project file has, "legacy" for the
    user copy when the project copy will also record, and None otherwise.
    """
    if provider != "cursor" or not _is_cursor_app_payload(data):
        return None
    root = _cursor_workspace_root(data)
    here = _resolved_cwd()
    if root is None or here is None:
        return None
    try:
        user_dir = (Path.home() / ".cursor").resolve()
    except (OSError, RuntimeError):
        return None
    if here == user_dir:
        copy = "user"
    elif here == _resolved(root):
        copy = "project"
    else:
        return None
    project = _cursor_hook_entries(root / ".cursor" / "hooks.json")
    if project == {}:
        return None
    user = _cursor_hook_entries(user_dir / "hooks.json")
    covered = (
        user is not None
        and project is not None
        and all(
            entry in user.get(step, ())
            for step, entries in project.items()
            for entry in entries
        )
    )
    if copy == "project":
        return "skip" if covered else None
    return None if covered else "legacy"


def _get_store() -> TraceStore:
    return TraceStore(_get_store_dir(), redact=True if _HOOK_METADATA_ONLY.get() else None)


def _get_state_dir() -> Path:
    """Keep hook coordination state inside the active workspace scope."""
    return _get_store().base_dir


def _get_remote_endpoint() -> str:
    """Return AGENT_STRACE_ENDPOINT if set, else empty string."""
    return os.environ.get("AGENT_STRACE_ENDPOINT", "").rstrip("/")


def _write_event(
    store: TraceStore, session_id: str, event: TraceEvent, *, masked_keys: frozenset[str] = frozenset(),
) -> None:
    """Write an event to local store or remote collector, depending on env.

    Identifiers in the values of *masked_keys* are masked already.
    """
    if event.nests_too_deep():
        # Its data object is level 2. Only what the store would refuse is cut.
        _cut_deep_values(event.data, depth=2, limit=MAX_EVENT_DEPTH)
    metadata_only = _HOOK_METADATA_ONLY.get()
    if not metadata_only:
        _mask_event(store, event, masked_keys)
    if metadata_only:
        event.data, omitted = metadata_only_data(event.data, event_type=event.event_type.value)
        if omitted:
            event.redacted = True
    endpoint = _get_remote_endpoint()
    if endpoint:
        if redaction_enabled() or metadata_only:
            clean_data, saved_digests = pop_content_digests(event.event_type, event.data)
            redacted_data, changed = redact_data_with_status(clean_data)
            if changed:
                event.data = restore_content_digests(redacted_data, saved_digests)
                if not event.redacted:
                    sys.stderr.write("agent-strace: redacted secrets from trace event\n")
                event.redacted = True
        if metadata_only:
            _stream_metadata_line(store, session_id, event, endpoint)
            return
        from .server import send_event_to_endpoint
        send_event_to_endpoint(event, endpoint)
    else:
        store.append_event(session_id, event)
        _queue_local_upload(store, session_id, event)


# Event data that identifiers are not looked for in: IDs, digests, counts and
# fixed words, the setup, and the folders that the session metadata has too.
_UNMASKED_KEYS = (_METADATA_KEYS - {"reason", "stop_reason", "status", "agent_name", "agent_type"}) | {
    "config_inventory", OUTPUT_CHARS_KEY, OUTPUT_SHA256_KEY,
    "cwd", "transcript_path", "agent_transcript_path", "opencode_shell_ref",
    MASKING_KEY, MASKING_PACKS_KEY, MASKING_PATTERNS_KEY, MASKING_ERROR_KEY,
}
# What the hooks write about the code: of these, only the names of files are masked.
_CODE_KEYS = (CODE_STATE_KEY, WORKING_TREE_KEY)


def _change_names(value: Any, change: Callable[[str], str]) -> Any:
    """Return *value* with *change* applied to each ``path`` and each of its ``links``, at any depth."""
    if isinstance(value, list):
        return [_change_names(item, change) for item in value]
    if not isinstance(value, dict):
        return value
    changed = {}
    for key, item in value.items():
        if key == "path" and isinstance(item, str):
            changed[key] = change(item)
        elif key == "links" and isinstance(item, list):
            changed[key] = [change(name) if isinstance(name, str) else name for name in item]
        else:
            changed[key] = _change_names(item, change)
    return changed


def _mask_event(store: TraceStore, event: TraceEvent, masked_keys: frozenset[str]) -> None:
    """Mask the identifiers in *event*, or drop its content when that is not possible.

    Secrets are redacted first: a tag inside a secret would hide its shape
    from the redaction that the store does when it writes the event.
    """
    masker, error = _HOOK_MASKER.get(), _HOOK_MASKING_ERROR.get()
    if masker is None and error is None:
        return
    data = event.data
    if masker is not None and error is None:
        if _redaction_mode(store) == REDACTION_ON:
            clean, digests = pop_content_digests(event.event_type, data)
            data, changed = redact_data_with_status(clean)
            data = restore_content_digests(data, digests)
            event.redacted = event.redacted or changed
        skipped = _UNMASKED_KEYS | masked_keys | set(_CODE_KEYS)
        content = {key: value for key, value in data.items() if key not in skipped}
        read = content.get("read")
        if isinstance(read, dict):
            # Its line numbers and sizes are counts.
            content["read"] = {key: read[key] for key in ("path", "url") if key in read}
        code = {key: data[key] for key in _CODE_KEYS if key in data}
        names: list[str] = []
        _change_names(code, lambda name: names.append(name) or name)
        try:
            # In one call, as the patterns of a project start a process for each.
            (values, names), _ = masker.mask([list(content.values()), names])
            content = dict(zip(content, values))
            if isinstance(read, dict):
                content["read"] = {**read, **content["read"]}
            masked_names = iter(names)
            code = _change_names(code, lambda _: next(masked_names))
            event.data = {**data, **content, **code}
            return
        except MaskingError as exc:
            error = exc
    sys.stderr.write(f"agent-strace: content not recorded: {error}\n")
    event.data = _without_content(data, error)


def _without_content(data: dict, error: MaskingError) -> dict:
    """Return *data* as metadata-only capture keeps it, with why in ``masking_error``."""
    kept, _ = metadata_only_data(data)
    if CAPTURE_MODE_KEY not in data:
        del kept[CAPTURE_MODE_KEY]
    for key in _UNMASKED_KEYS & data.keys():
        kept[key] = data[key]
    for key in ("reason", "stop_reason", "status", "agent_name", "agent_type"):
        if kept.get(key):
            kept[key] = OMITTED
    # A digest of content that could not be masked can confirm a guess at it.
    kept.pop(OUTPUT_SHA256_KEY, None)
    kept.pop(OUTPUT_COUNTS_KEY, None)
    if isinstance(kept.get("read"), dict):
        kept["read"].pop("sha256", None)
    kept[MASKING_ERROR_KEY] = error.code
    return kept


def _load_masker(root: str) -> Masker | None:
    """Return what masks identifiers for the directory *root*, or None when masking is off."""
    if not masking_env() and masking_root(root) is None:
        return None
    # Imported here: most projects do not mask, and every hook process would load it.
    from .identifiers import load_masker

    return load_masker(root)


def _masking_fields() -> dict[str, Any]:
    """Return the ``session_start`` fields that say what was masked: none when masking is off."""
    if _HOOK_METADATA_ONLY.get():
        # No content is recorded, so there is nothing to mask.
        return {}
    if _HOOK_MASKING_ERROR.get() is not None:
        return {MASKING_KEY: MASKING_ERROR}
    masker = _HOOK_MASKER.get()
    if masker is None:
        return {}
    return {
        MASKING_KEY: MASKING_ON,
        MASKING_PACKS_KEY: list(masker.settings.packs),
        MASKING_PATTERNS_KEY: len(masker.settings.patterns),
    }


def _queue_local_upload(store: TraceStore, session_id: str, event: TraceEvent) -> None:
    """Keep the HTTP client off the normal, local-only hook path."""
    try:
        if store.workspace_id or os.environ.get(TRACE_DIR_ENV) or os.environ.get("AGENT_STRACE_PUSH") == "0":
            return
        from .push_settings import push_file, read_push_file

        path = push_file()
        if path.parent.is_symlink() or not path.is_file():
            return
        from .push_controls import auto_config

        if auto_config(read_push_file(path)):
            from . import auto_push

            final = event.event_type in (EventType.SESSION_END, EventType.ASSISTANT_RESPONSE)
            auto_push.note(store, session_id, event, final=final)
    except Exception:
        # A queue or worker failure must never turn local recording into a failed hook.
        pass


def _stream_metadata_line(store: TraceStore, session_id: str, event: TraceEvent, endpoint: str) -> None:
    """Send *event* as ``push`` sends the line the hook would have written for it.

    The event is the one the local store would get. Its line goes through
    push's metadata tier, so the collector gets what ``push`` sends of it,
    without ``seq``. One that push would not send is not sent.
    """
    # Imported here: push imports this module.
    from .push import NotSent, stream_line
    from .server import send_event_line_to_endpoint

    try:
        line = stream_line(store, session_id, event)
    except NotSent as exc:
        sys.stderr.write(f"agent-strace: event not sent to the collector: {exc}\n")
        return
    send_event_line_to_endpoint(line, endpoint)


# Additive ``session_start`` data field: the secret-redaction mode this hook
# process applied to its writes. Traces written before it existed lack it.
REDACTION_MODE_KEY = "redaction"
REDACTION_ON = "on"
REDACTION_OFF = "off"


def _redaction_mode(store: TraceStore) -> str:
    """Return whether :func:`_write_event` redacts in this process.

    Default hook commands redact in the store, not through ``_should_redact``,
    so the store setting (or, for a remote endpoint, the environment) decides.
    """
    if _get_remote_endpoint():
        enabled = redaction_enabled() or _HOOK_METADATA_ONLY.get()
    else:
        enabled = store.redact
    return REDACTION_ON if enabled else REDACTION_OFF


def _start_setup(input_data: dict, provider: str) -> dict:
    """Return the ``session_start`` fields that say which setup the session starts with."""
    # Imported here: only a session start needs them. The session start matters
    # more than either field.
    fields: dict = {}
    cwd = _payload_cwd(input_data)
    try:
        # hook_config does not read Amp's plugin files, and health would call them unchanged.
        if provider != "amp":
            from .hook_config import HOOK_CONFIG_KEY, hook_config

            fields[HOOK_CONFIG_KEY] = hook_config(provider, cwd)
    except Exception as exc:
        sys.stderr.write(f"agent-strace: hook config not recorded: {exc}\n")
    try:
        from .config_inventory import CONFIG_INVENTORY_KEY, config_inventory

        inventory = config_inventory(provider, input_data, cwd, fields.get("hook_config", ()))
        if inventory is not None:
            fields[CONFIG_INVENTORY_KEY] = inventory
    except Exception as exc:
        sys.stderr.write(f"agent-strace: config inventory not recorded: {exc}\n")
    return fields


def _write_session_meta(store: TraceStore, meta: SessionMeta) -> None:
    """Best-effort metadata propagation to a configured remote collector.

    Under ``--metadata-only`` the body is the one ``push`` sends for the
    session's meta.json in *store*.
    """
    endpoint = _get_remote_endpoint()
    if not endpoint:
        return
    if _HOOK_METADATA_ONLY.get():
        # Imported here: push imports this module.
        from .push import NotSent, stream_session
        from .server import send_session_body_to_endpoint

        try:
            body, _tenant_id = stream_session(store, meta.session_id)
        except NotSent as exc:
            sys.stderr.write(f"agent-strace: session metadata not sent to the collector: {exc}\n")
            return
        send_session_body_to_endpoint(body, endpoint)
        return
    from .server import send_session_meta_to_endpoint
    send_session_meta_to_endpoint(meta, endpoint)


IMPLICIT_SESSION_SOURCE = "no session-start"


_MAX_CONVERSATION_ID_LEN = 256


def _local_session_id(raw: str, provider: str) -> str:
    """Return the session ID for the agent's own ID: its first 16 characters.

    Amp's is kept whole. Its first 16 characters are only the time the thread
    was created, which two threads can share.
    """
    return raw if provider == "amp" else raw[:16]


def _native_conversation_id(input_data: dict | None, session_id: str) -> str:
    """Return the agent's own session ID from a hook payload, or "".

    The value is only trusted when it is the ID the local session ID was
    derived from (see :func:`_local_session_id`), so a payload can never attach
    another session's ID. agent-trace never invents a fallback: the GenAI
    semantic conventions say ``gen_ai.conversation.id`` SHOULD NOT be a
    generated UUID or similar.
    """
    raw = (input_data or {}).get("session_id")
    if not isinstance(raw, str) or not raw or not session_id:
        return ""
    if len(raw) > _MAX_CONVERSATION_ID_LEN:
        return ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return ""
    if session_id not in (raw, raw[:16]):
        return ""
    return raw


def _ensure_session_meta(
    store: TraceStore,
    session_id: str,
    provider: str,
    input_data: dict | None = None,
) -> None:
    """Create metadata for a session whose first hook was not SessionStart.

    GitHub Copilot CLI subagents (the ``task`` tool) fire prompt, tool and stop
    hooks under their own session ID but never fire ``sessionStart``.  Without
    ``meta.json`` those sessions are skipped by ``list``, ``skills`` and every
    other reader.  No ``session_start`` event and no active-session marker are
    written; a later SessionStart that begins a session replaces this metadata
    (keeping any parent link recorded by the parent's subagent hooks), while a
    resume or compact start keeps it.
    """
    if not session_id:
        return
    try:
        # _meta_exists raises for a session the store refuses, so this
        # returns before it runs git or writes meta.json.
        if store._meta_exists(session_id):
            return
        from .attribution import collect_attribution
        from .tickets import start_tickets

        agent_name = _PROVIDER_AGENT.get(provider, "agent-cli")
        attr = collect_attribution(cwd=_payload_cwd(input_data), hook_provider=provider)
        meta = SessionMeta(
            session_id=session_id,
            agent_name=agent_name,
            command=f"{agent_name} ({IMPLICIT_SESSION_SOURCE})",
            attribution=attr.to_dict(),
            conversation_id=_native_conversation_id(input_data, session_id),
            tickets=start_tickets(attr.working_dir, attr.git_branch),
        )
        if store.create_session(meta, if_missing=True) is not None:
            _write_session_meta(store, meta)
    except (OSError, ValueError):
        # Invalid or erased sessions keep the previous behaviour: the event
        # write below decides whether the hook can record anything.
        return


def _load_meta_or_none(store: TraceStore, session_id: str) -> SessionMeta | None:
    try:
        return store.load_meta(session_id)
    except FileNotFoundError:
        return None


def _mutate_meta_or_none(
    store: TraceStore, session_id: str, mutate
) -> SessionMeta | None:
    """Apply ``mutate`` to the session's metadata under the store write lock.

    Parallel tool calls and subagents fire hooks as separate processes, so a
    load followed by a separate ``update_meta`` loses concurrent increments.
    """
    try:
        return store.mutate_meta(session_id, mutate, preserve_parent_link=True)
    except FileNotFoundError:
        return None


def _provider_env(provider: str = "claude") -> str:
    return _PROVIDER_ENV.get(provider, _CLAUDE_SESSION_ID_ENV)


def _state_suffix(provider: str = "claude") -> str:
    """Return a filename suffix scoped to the current hook provider session.

    Providers pass session_id on every hook payload. handle_session_start also
    sets a provider-specific env var for same-process tests and manual use.
    """
    sid = os.environ.get(_provider_env(provider), "")
    if not sid:
        return ""
    provider_key = provider if provider in _PROVIDER_ENV else "claude"
    local_session_hex = _local_session_id(sid, provider).encode("utf-8").hex()
    digest = hashlib.sha256(f"{provider_key}\0{sid}".encode()).hexdigest()
    return f".v2.{provider_key}.{local_session_hex}.{digest}"


def _active_session_path(provider: str = "claude") -> Path:
    return _get_state_dir() / f".active-session{_state_suffix(provider)}"


def _canonical_active_session_path() -> Path:
    """Return the active-session marker consumed by editor integrations."""
    return _get_state_dir() / ".active-session"


def _pending_calls_path(provider: str = "claude", state_dir: Path | None = None) -> Path:
    suffix = _state_suffix(provider)
    name = _PENDING_FILE.replace(".json", f"{suffix}.json")
    return (_get_state_dir() if state_dir is None else state_dir) / name


def _read_marker(path: Path) -> str | None:
    """Return the session ID in a marker, or None when there is no marker.

    Another hook process can remove the file at any moment.
    """
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return None


def _read_active_session(provider: str = "claude") -> str | None:
    return _read_marker(_active_session_path(provider)) or None


def _run_start_path(session_id: str) -> Path:
    """Return where the latest start of *session_id*'s current run is kept."""
    return _get_state_dir() / f".run-start.{session_id.encode('utf-8').hex()}.json"


def _write_run_start(session_id: str, started_at: float) -> None:
    """Remember when this run began, for the product telemetry duration only.

    A resumed session keeps its original ``started_at`` in meta.json, so a
    duration from there spans every earlier run and the idle time between them.
    """
    try:
        _run_start_path(session_id).write_text(
            json.dumps({"started_at": started_at}), encoding="utf-8", newline="\n"
        )
    except (OSError, ValueError):
        pass


def _read_run_start(session_id: str) -> float | None:
    try:
        data = json.loads(_run_start_path(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return usable_time(data.get("started_at")) if isinstance(data, dict) else None


def _clear_run_start(session_id: str) -> None:
    try:
        _run_start_path(session_id).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


_WORKING_TREE_OFF = {"0", "false", "no", "off", "disabled"}


def _working_tree_path(session_id: str) -> Path:
    """Return where the state of the working tree at *session_id*'s start is kept until its end."""
    return _get_state_dir() / f".working-tree.{session_id.encode('utf-8').hex()}.json"


def _add_working_tree(event_data: dict, store: TraceStore, session_id: str, input_data: dict, *, end: bool) -> None:
    """Add the state of the working tree to a session's start or end. See working_tree.py.

    A compact start is in the middle of a run, so the run keeps its first
    state. So does a resume after a run that never ended: an end removes the
    state file.
    """
    if not _keeps_code_state() or os.environ.get("AGENT_STRACE_WORKING_TREE", "").strip().lower() in _WORKING_TREE_OFF:
        return
    try:
        from .working_tree import record_end, record_start

        path = _working_tree_path(session_id)
        kept = path.exists()
        if end and not kept:
            return  # nothing to compare the end with
        keep = not end and kept and input_data.get("source") in ("compact", "resume")
        cwd = _payload_cwd(input_data)
        if cwd is None and input_data.get("cwd") and not end:
            return  # the session's directory is gone, and this process can be in another repository
        state = (record_end if end else record_start)(cwd, store.storage_root, None if keep else path)
        if state is not None:
            event_data[WORKING_TREE_KEY] = state
    except Exception as exc:  # the start or end of the session matters more
        sys.stderr.write(f"agent-strace: working tree not recorded: {exc}\n")


def _clear_working_tree(session_id: str) -> None:
    try:
        _working_tree_path(session_id).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def _resolve_session_id(input_data: dict, provider: str = "claude") -> str | None:
    """Return the agent-trace session ID for this hook invocation.

    Claude Code passes session_id in every hook payload. We derive our
    session ID from it the same way handle_session_start does (first 16
    chars). This is the reliable path — it works even when the env var
    AGENT_TRACE_CLAUDE_SESSION_ID is not set (i.e. in all hook processes
    other than the SessionStart process that wrote it).

    A payload without a session_id falls back to the active session, see
    :func:`_active_session_for`.
    """
    raw = input_data.get("session_id", "")
    if raw:
        raw = str(raw)
        # Hook events run in separate processes, so restore the provider-scoped
        # state suffix from every payload rather than relying on SessionStart's
        # process-local environment mutation.
        os.environ[_provider_env(provider)] = raw
        return _local_session_id(raw, provider)
    if provider in ("opencode", "amp"):
        # These plugins send session_id with every hook, and several of their
        # sessions can run at once, so a payload without one must not land in
        # whichever session is active.
        return None
    return _active_session_for(input_data, provider)


def _hook_working_dir(input_data: dict) -> str:
    """Return the directory a hook records for, as ``collect_attribution`` picks it."""
    cwd = _payload_cwd(input_data)
    if cwd is not None:
        return cwd
    try:
        return os.getcwd()
    except OSError:
        return ""


def _same_directory(recorded: str, current: str) -> bool:
    if not recorded or not current:
        return False
    if recorded == current:
        return True
    try:
        return os.path.samefile(recorded, current)
    except (OSError, ValueError):
        return False


def _active_session_for(input_data: dict, provider: str) -> str | None:
    """Return the active session for a payload that names none, or None.

    Every hook payload in the capture-matrix recordings of Claude Code, Codex
    and Copilot CLI names its session, so this serves a hook run by hand or
    from code, such as a SessionEnd without an ID. The active-session marker
    holds only a
    session ID, and without a provider session ID every provider reads the
    same canonical ``.active-session``, so the marker can name another
    agent's session, or this agent's session in another directory. The
    session is used only when its ``meta.json`` names this provider's agent
    as ``agent_name`` and this hook's directory as the recorded
    ``working_dir``. Otherwise nothing is recorded.
    """
    session_id = _read_active_session(provider)
    if not session_id:
        return None
    try:
        meta = _get_store().load_meta(session_id)
    except (OSError, ValueError):
        return None
    if usable_text(meta.agent_name) != _PROVIDER_AGENT.get(provider, "agent-cli"):
        return None
    recorded = usable_text(usable_object(meta.attribution).get("working_dir"))
    if not _same_directory(recorded, _hook_working_dir(input_data)):
        return None
    return session_id


def _write_active_session(session_id: str, provider: str = "claude") -> None:
    path = _active_session_path(provider)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(session_id, encoding="utf-8", newline="\n")

    # Provider-scoped markers preserve concurrent hook state. The canonical
    # marker is a compatibility pointer for the VS Code/OpenVSX extension and
    # other consumers defined by ADR-0002.
    canonical = _canonical_active_session_path()
    if path != canonical:
        canonical.write_text(session_id, encoding="utf-8", newline="\n")


def _clear_active_session(provider: str = "claude") -> None:
    path = _active_session_path(provider)
    session_id = _read_marker(path)
    # A marker that was missing can be there by now, from a new session.
    if session_id is not None:
        path.unlink(missing_ok=True)

    canonical = _canonical_active_session_path()
    if path == canonical:
        # Some providers omit the conversation ID from SessionEnd. Remove any
        # scoped marker that points at the same local session as the canonical
        # fallback so stale state cannot survive the completed session.
        if session_id:
            for scoped in canonical.parent.glob(".active-session.*"):
                if _read_marker(scoped) == session_id:
                    scoped.unlink(missing_ok=True)
        return

    if not session_id:
        raw = os.environ.get(_provider_env(provider), "")
        session_id = _local_session_id(raw, provider)
    if canonical.exists() and _read_marker(canonical) == session_id:
        canonical.unlink(missing_ok=True)


def _read_pending_calls(provider: str = "claude", path: Path | None = None) -> dict:
    if path is None:
        path = _pending_calls_path(provider)
    if path.exists():
        try:
            calls = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return {}
        return calls if isinstance(calls, dict) else {}
    return {}


def _write_pending_calls(calls: dict, provider: str = "claude", path: Path | None = None) -> None:
    if path is None:
        path = _pending_calls_path(provider)
    if not calls:
        # A missing file reads as no pending calls; do not leave "{}" behind.
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(calls), encoding="utf-8", newline="\n")


# Code holding the store write lock must not construct a TraceStore (startup
# journal recovery takes the same lock) or append events/metadata: flock is
# not re-entrant across file descriptors, so either would deadlock. Pending
# paths are therefore resolved from the caller's store before locking.
@contextlib.contextmanager
def _update_pending_calls(store: TraceStore, provider: str = "claude"):
    """Yield this session's pending calls and save changes under the store lock.

    Parallel tool hooks of one session read-modify-write the same file; the
    lock keeps them from losing each other's entries or racing an unlink.
    """
    path = _pending_calls_path(provider, store.base_dir)
    with store.write_lock():
        pending = _read_pending_calls(provider, path=path)
        original = dict(pending)
        yield pending
        if pending != original or not pending:
            _write_pending_calls(pending, provider, path=path)


def _clear_pending_calls(store: TraceStore, session_id: str, provider: str = "claude") -> None:
    """Remove the ending session's pending calls.

    Calls still pending are dropped: each entry only indexes a ``tool_call``
    event already in ``events.ndjson``, where unpaired calls stay visible, and
    the next SessionStart for this session would reset the map anyway.

    The session's provider-scoped file is deleted. A SessionEnd payload
    without a provider session ID was resolved through the canonical marker,
    so this provider's scoped files for the same local session are deleted
    instead. The unscoped legacy file can be shared, so only entries recorded
    for this session are removed from it. Other sessions' and other
    providers' files are never touched.
    """
    state_dir = store.base_dir
    shared = state_dir / _PENDING_FILE
    own: list[Path] = []
    scoped = None
    if _state_suffix(provider):
        own.append(_pending_calls_path(provider, state_dir))
    elif session_id:
        provider_key = provider if provider in _PROVIDER_ENV else "claude"
        local_hex = session_id.encode("utf-8").hex()
        stem = _PENDING_FILE[: -len(".json")]
        scoped = (
            f"{stem}.v2.{provider_key}.{local_hex}.*.json",
            re.compile(
                rf"{re.escape(stem)}\.v2\.{re.escape(provider_key)}\.{local_hex}"
                r"\.[0-9a-f]{64}\.json"
            ),
        )
    with store.write_lock():
        if scoped is not None:
            pattern, name = scoped
            own.extend(path for path in state_dir.glob(pattern) if name.fullmatch(path.name))
        for path in own:
            path.unlink(missing_ok=True)
        if session_id and shared.exists():
            pending = _read_pending_calls(provider, path=shared)
            kept = {
                event_id: info
                for event_id, info in pending.items()
                if not (isinstance(info, dict) and info.get("session_id") == session_id)
            }
            if kept != pending or not kept:
                _write_pending_calls(kept, provider, path=shared)


# The deepest a hook payload may nest, the payload object being level 1. The
# redactor, repr and json.dumps recurse, and on 3.12 and later json.loads
# parses text far deeper than they can, so deeper values are cut as soon as
# the payload is read. _write_event then cuts an event that still nests more
# than MAX_EVENT_DEPTH levels, the most the store writes, to that depth.
_MAX_PAYLOAD_DEPTH = 2 * MAX_EVENT_DEPTH
# Stands in for each object or array that is cut.
NESTED_TOO_DEEPLY = "[NESTED TOO DEEPLY]"


def _cut_deep_values(node: dict | list, depth: int = 1, limit: int = _MAX_PAYLOAD_DEPTH) -> None:
    """Replace each object or array nested too deeply with NESTED_TOO_DEEPLY.

    That is each one deeper than ``limit`` levels, ``node`` being level
    ``depth``. ``node`` is changed in place. The walk uses a stack, not
    recursion.
    """
    stack: list[tuple[Any, int]] = [(node, depth)]
    while stack:
        node, depth = stack.pop()
        for slot, child in node.items() if isinstance(node, dict) else enumerate(node):
            if isinstance(child, (dict, list)):
                if depth < limit:
                    stack.append((child, depth + 1))
                else:
                    node[slot] = NESTED_TOO_DEEPLY


def _read_stdin() -> dict | None:
    """Read the hook payload, a JSON object, from stdin.

    The payload is read as bytes and decoded as UTF-8, as every agent sends
    it, whatever the locale. Text stdin decodes with the locale's encoding:
    on Windows without PYTHONUTF8 that is a code page such as cp1252, which
    read a non-ASCII file name or prompt as other characters or failed on
    it, so the event was wrong or not recorded. A stdin with no ``buffer``,
    such as a test's StringIO, is read as the text it holds.

    Returns None when stdin holds no JSON object: a closed stdin or one
    that cannot be read, input that is empty, that is not UTF-8 or that is
    not JSON, JSON that json.loads cannot parse (too deep, or an integer
    with more digits than int() reads), and JSON that is not an object.
    Each object or array nested more than _MAX_PAYLOAD_DEPTH levels becomes
    NESTED_TOO_DEEPLY, and _write_event cuts an event that still nests too
    deeply to store, so the event records the rest of the payload.
    """
    stdin = sys.stdin
    if stdin is None:
        # Python sets it to None when the hook runs with stdin closed.
        return None
    try:
        buffer = getattr(stdin, "buffer", None)
        if buffer is None:
            data = stdin.read()
        else:
            # None, not bytes, from a nonblocking stdin with nothing to read.
            data = (buffer.read() or b"").decode("utf-8")
        if not data.strip():
            return None
        payload = json.loads(data)
    except (ValueError, RecursionError, OSError):
        return None
    if not isinstance(payload, dict):
        # _normalise_payload copies the payload with dict(), which raises
        # for most other values and turns a list of pairs into an object.
        return None
    _cut_deep_values(payload)
    return payload


def _should_redact() -> bool:
    return (
        redaction_enabled()
        and os.environ.get("AGENT_TRACE_REDACT", "").lower() in ("1", "true", "yes")
    )


def _failure_text(error: object) -> object:
    """Return a failure hook's error: its message if it is an object with one."""
    return error.get("message", error) if isinstance(error, dict) else error


def _normalise_payload(input_data: dict, provider: str, event: str) -> dict:
    """Map provider-specific hook payloads to the Claude-shaped fields."""
    data = dict(input_data)
    if provider == "opencode" and event == "post-model-request":
        return _opencode_model_request(data)
    if provider not in ("codex", "gemini", "cursor", "copilot"):
        # Claude Code's PostToolUseFailure sends its text in error, with no
        # tool_response. The OpenCode plugin sends the same shape.
        if (
            provider in ("claude", "opencode")
            and event == "post-tool-failure"
            and data.get("error")
            and "tool_output" not in data
            and "tool_response" not in data
        ):
            data["tool_output"] = _failure_text(data["error"])
        return data

    if provider == "cursor" and _is_cursor_app_payload(data):
        root = _cursor_workspace_root(data)
        if root is not None:
            data["cwd"] = str(root)

    data.setdefault(
        "session_id",
        data.get("sessionId") or data.get("conversation_id") or "",
    )
    data.setdefault("turn_id", data.get("turnId") or "")
    # GitHub Copilot CLI sends toolCallId on tool hooks from 1.0.107.
    data.setdefault(
        "tool_use_id",
        data.get("toolUseId") or data.get("toolCallId") or "",
    )
    data.setdefault("stop_reason", data.get("stopReason") or "")
    data.setdefault("transcript_path", data.get("transcriptPath") or "")

    if event in {"pre-tool", "post-tool", "post-tool-failure"}:
        tool = data.get("tool")
        if isinstance(tool, dict):
            data.setdefault("tool_name", tool.get("name") or tool.get("tool_name") or "")
            data.setdefault("tool_input", tool.get("input") or tool.get("arguments") or {})
            data.setdefault("tool_output", tool.get("output") or tool.get("response") or "")
        if data.get("toolName") and not data.get("tool_name"):
            data["tool_name"] = data.get("toolName")
        if data.get("toolArgs") is not None and "tool_input" not in data:
            data["tool_input"] = data.get("toolArgs")
        result = data.get("toolResult", data.get("tool_result"))
        if isinstance(result, dict) and "tool_output" not in data:
            for key in ("textResultForLlm", "text_result_for_llm", "output"):
                if key in result:
                    data["tool_output"] = result[key]
                    break
            else:
                data["tool_output"] = result
        elif result is not None and "tool_output" not in data:
            data["tool_output"] = result
        if data.get("textResultForLlm") is not None and "tool_output" not in data:
            data["tool_output"] = data.get("textResultForLlm")
        if event == "post-tool-failure" and data.get("error") and "tool_output" not in data:
            data["tool_output"] = _failure_text(data["error"])
        command = data.get("command")
        if command and not data.get("tool_name"):
            data.setdefault("tool_name", "shell")
            data.setdefault("tool_input", {"command": command})
        if data.get("file_path") or data.get("path"):
            data.setdefault("tool_name", data.get("tool_name") or "file_edit")
            data.setdefault("tool_input", {
                "file_path": data.get("file_path") or data.get("path"),
            })
        data.setdefault("tool_input", data.get("input") or data.get("arguments") or {})
        data.setdefault("tool_output", data.get("tool_response", data.get("output", "")))

    if provider in ("gemini", "cursor", "copilot"):
        if event == "session-start":
            data.setdefault("source", data.get("hook_event_name", "startup"))
        if event == "user-prompt":
            input_value = data.get("input", {})
            prompt = input_value.get("prompt", "") if isinstance(input_value, dict) else input_value
            data.setdefault("prompt", data.get("user_prompt") or data.get("prompt") or data.get("initialPrompt") or data.get("initial_prompt") or prompt or "")
        if event == "stop":
            data.setdefault("last_assistant_message", data.get("prompt_response", ""))

    if event in {"subagent-start", "subagent-stop"}:
        data.setdefault("agent_id", data.get("agentId") or "")
        data.setdefault("agent_type", data.get("agentType") or "")
        data.setdefault("agent_name", data.get("agentName") or "")

    if event == "stop" and data.get("last_assistant_message") is None:
        data["last_assistant_message"] = (
            data.get("assistant_message")
            or data.get("message")
            or data.get("response")
            or data.get("text")
            or ""
        )

    return data


def handle_session_start(input_data: dict, provider: str = "claude") -> None:
    """Handle SessionStart hook event."""
    # Imported here: every hook process loads this module, few start sessions.
    from .attribution import collect_attribution
    from .evidence_health import is_continuation_source
    from .tickets import merge_tickets, start_tickets

    store = _get_store()
    redact = _should_redact()

    session_id = input_data.get("session_id", "")
    agent_name = _PROVIDER_AGENT.get(provider, "agent-cli")
    attr = collect_attribution(cwd=_payload_cwd(input_data), hook_provider=provider)
    setup = _start_setup(input_data, provider)
    inventory = setup.get("config_inventory", {})
    if inventory.get("agent_version", "unknown") != "unknown":
        attr.agent_version = inventory["agent_version"]
    meta = SessionMeta(
        agent_name=agent_name,
        command=f"{agent_name} ({input_data.get('source', 'startup')})",
        attribution=attr.to_dict(),
        tickets=start_tickets(attr.working_dir, attr.git_branch),
        inventory_digest=inventory.get("digest", ""),
    )
    # Use Claude Code's session ID as part of our session ID for correlation
    if session_id:
        meta.session_id = _local_session_id(session_id, provider)
    conversation_id = _native_conversation_id(input_data, meta.session_id)
    meta.conversation_id = conversation_id

    source = input_data.get("source", "startup")
    # resume and compact continue the session already recorded under this ID:
    # keep its metadata (started_at, counters) instead of overwriting it.
    if is_continuation_source(source) and session_id:
        # The store redacts what it writes, so a redacted ID it already has
        # only matches the new one after the same redaction.
        started_tickets = redact_data(meta.tickets) if store.redact else meta.tickets
        inventory_digest = meta.inventory_digest

        def _resume(existing_meta: SessionMeta) -> None:
            existing_meta.ended_at = None
            if conversation_id and not existing_meta.conversation_id:
                existing_meta.conversation_id = conversation_id
            if started_tickets:
                existing_meta.tickets = merge_tickets(existing_meta.tickets, started_tickets)
            # The setup of the latest start. Each session_start keeps its own.
            existing_meta.inventory_digest = inventory_digest

        try:
            meta = store.mutate_meta(
                meta.session_id, _resume, preserve_parent_link=True
            )
        except FileNotFoundError:
            store.create_session(meta)
    else:
        # A subagent's metadata may already carry the link recorded by its
        # parent's subagent hooks; a real SessionStart must not drop it.
        store.create_session(meta, preserve_parent_link=True)
    _write_session_meta(store, meta)

    if session_id:
        os.environ[_provider_env(provider)] = session_id

    _write_active_session(meta.session_id, provider=provider)
    # A resume starts a new run of a session whose started_at stays at its
    # first start; telemetry measures the run from here. compact continues
    # the current run. A fresh start's run begins at started_at.
    if source == "resume":
        _write_run_start(meta.session_id, time.time())
    elif source != "compact":
        _clear_run_start(meta.session_id)
    pending_path = _pending_calls_path(provider, store.base_dir)
    with store.write_lock():
        _write_pending_calls({}, provider, path=pending_path)

    event_data = {
        "mode": f"{agent_name}-hooks",
        "provider": provider,
        "source": source,
        "model": input_data.get("model", ""),
    }
    for key in ("cwd", "transcript_path", "permission_mode"):
        if input_data.get(key) not in (None, ""):
            event_data[key] = input_data.get(key)
    event_data[REDACTION_MODE_KEY] = _redaction_mode(store)
    event_data.update(_masking_fields())
    event_data.update(setup)
    _add_working_tree(event_data, store, meta.session_id, input_data, end=False)
    if redact:
        event_data = redact_data(event_data)

    _write_event(store, 
        meta.session_id,
        TraceEvent(
            event_type=EventType.SESSION_START,
            session_id=meta.session_id,
            data=event_data,
        ),
    )


def handle_session_end(input_data: dict, provider: str = "claude") -> None:
    """Handle SessionEnd hook event."""
    store = _get_store()
    session_id = _resolve_session_id(input_data, provider=provider)
    if not session_id:
        return
    # The OpenCode plugin ends a run with one hook call that carries the run's
    # reply: OpenCode may exit as soon as the run ends, so a second process
    # could be killed. The reply is written first, as a Stop hook would.
    if provider == "opencode" and input_data.get("last_assistant_message"):
        handle_stop(input_data, provider=provider)

    claimed = False
    duration_ms: float | None = None
    run_duration_ms: float | None = None
    run_started = _read_run_start(session_id)
    meta = _load_meta_or_none(store, session_id)
    working_tree: dict = {}
    if meta:
        ended_at = time.time()
        if meta.ended_at is None:
            # Before the claim: when the agent stops this hook during the
            # capture, the session is still open and a retry can end it.
            _add_working_tree(working_tree, store, session_id, input_data, end=True)

        # Claim the end under the store lock. A session that already ended,
        # and was not resumed since, keeps its first end: a retried or second
        # SessionEnd adds no session_end event and does not move ended_at.
        # Reloading under the lock also keeps counters written by concurrent
        # hooks since the load above.
        def _end(current: SessionMeta) -> None:
            nonlocal claimed, duration_ms, run_duration_ms
            if current.ended_at is not None:
                return
            claimed = True
            current.ended_at = ended_at
            # meta.json can hold any value as started_at. A start that is not
            # a usable time, or that is later than the end, gives no duration.
            started = usable_time(current.started_at)
            if started is not None:
                duration_ms = usable_number((ended_at - started) * 1000)
            current.total_duration_ms = 0 if duration_ms is None else duration_ms
            # Telemetry reports this run only: from the latest start or
            # resume, not from the session's first start.
            run_duration_ms = duration_ms
            if run_started is not None and run_started <= ended_at and (
                started is None or started <= run_started
            ):
                run_duration_ms = usable_number((ended_at - run_started) * 1000)

        meta = _mutate_meta_or_none(store, session_id, _end)

    if meta is not None and claimed and provider == "copilot":
        # Before session_end, so what the transcript adds belongs to the
        # session it ends. Off unless AGENT_STRACE_ENRICH is set; bounded.
        from .agent_transcript_import import enrich_on_session_end

        enrich_on_session_end(store, session_id, input_data)
        meta = _load_meta_or_none(store, session_id) or meta

    if meta is not None and claimed:
        event_data = {} if duration_ms is None else {"duration_ms": duration_ms}
        for key in ("reason", "stop_reason", "cwd", "transcript_path", "hook_event_name"):
            if input_data.get(key) not in (None, ""):
                event_data[key] = input_data.get(key)

        if provider == "codex" and not _HOOK_METADATA_ONLY.get() and not _get_remote_endpoint():
            from .codex_patch_lines import codex_patch_lines

            if locations := codex_patch_lines(store, session_id, input_data):
                event_data["codex_patch_lines"] = locations
        event_data.update(working_tree)

        _write_event(
            store,
            session_id,
            TraceEvent(
                event_type=EventType.SESSION_END,
                session_id=session_id,
                data=event_data,
            ),
        )
        _write_session_meta(store, meta)
        properties = {
            "provider": provider,
            "capture_method": "hooks",
            "success": usable_count(meta.errors) == 0,
        }
        if run_duration_ms is not None:
            properties["duration_ms"] = int(run_duration_ms)
        _product_telemetry.capture(_product_telemetry.SESSION_COMPLETED, properties)

    _clear_active_session(provider=provider)
    _clear_pending_calls(store, session_id, provider=provider)
    _clear_run_start(session_id)
    _clear_working_tree(session_id)


def _codex_review_only(provider: str, input_data: dict) -> bool:
    """A Codex action preview has no execution or PostToolUse result."""
    return provider == "codex" and input_data.get("review_only") is True


def _keeps_code_state() -> bool:
    """Code state stays in the local trace, so other modes do not capture it."""
    return not _HOOK_METADATA_ONLY.get() and not _get_remote_endpoint()


def handle_pre_tool(input_data: dict, provider: str = "claude") -> None:
    """Handle PreToolUse hook event. Logs tool_call and tracks pending calls."""
    if _codex_review_only(provider, input_data):
        return

    store = _get_store()
    session_id = _resolve_session_id(input_data, provider=provider)
    if not session_id:
        return

    redact = _should_redact()
    tool_name = input_data.get("tool_name", "unknown")
    tool_input = input_data.get("tool_input", {})

    event_data = {
        "tool_name": tool_name,
        "arguments": tool_input,
    }
    if provider == "opencode" and tool_name == "shell":
        from .opencode_shell import shell_time

        if (launched := shell_time(input_data.get("shell_launch_ms"))) is not None:
            event_data["shell_launched_at"] = launched
    for key in ("tool_use_id", "turn_id", "permission_mode"):
        if input_data.get(key) not in (None, ""):
            event_data[key] = input_data.get(key)
    attribution = _subagent_attribution(input_data, provider)
    event_data.update(attribution)
    # Taken before the event gets its time, so the check's duration does not
    # include it.
    check = None
    if _HOOK_CODE_STATE.get() and _keeps_code_state():
        from .code_state import before_check

        check = before_check(
            tool_name, tool_input, cwd=_payload_cwd(input_data),
            trace_dir=store.storage_root, provider=provider,
        )
        if check is not None:
            event_data[CODE_STATE_KEY] = check[0]
    if redact:
        clean_data, saved_digests = pop_content_digests(EventType.TOOL_CALL, event_data)
        event_data = restore_content_digests(redact_data(clean_data), saved_digests)

    event = TraceEvent(
        event_type=EventType.TOOL_CALL,
        session_id=session_id,
        data=event_data,
    )
    _ensure_session_meta(store, session_id, provider, input_data)
    _write_event(store, session_id, event)

    # Update meta. A stored count that is not a usable count restarts at 0.
    def _count_tool_call(meta: SessionMeta) -> None:
        meta.tool_calls = usable_count(meta.tool_calls) + 1

    _mutate_meta_or_none(store, session_id, _count_tool_call)

    # Track pending call for latency measurement.
    # Keyed by event_id (not tool_name) so concurrent calls to the same
    # tool don't overwrite each other.
    with _update_pending_calls(store, provider=provider) as pending:
        pending[event.event_id] = {
            "session_id": session_id,
            "tool_name": tool_name,
            "tool_use_id": input_data.get("tool_use_id", ""),
            "timestamp": event.timestamp,
        }
        if attribution.get("agent_id"):
            pending[event.event_id]["agent_id"] = attribution["agent_id"]
        if check is not None and check[1] is not None:
            pending[event.event_id][CODE_STATE_KEY] = check[1]


def handle_user_prompt(input_data: dict, provider: str = "claude") -> None:
    """Handle UserPromptSubmit hook event. Logs the user's prompt."""
    store = _get_store()
    session_id = _resolve_session_id(input_data, provider=provider)
    if not session_id:
        return

    redact = _should_redact()
    prompt = input_data.get("prompt", "")

    event_data = {"prompt": prompt}
    for key in ("turn_id", "permission_mode"):
        if input_data.get(key) not in (None, ""):
            event_data[key] = input_data.get(key)
    if redact:
        event_data = redact_data(event_data)

    _ensure_session_meta(store, session_id, provider, input_data)
    event = TraceEvent(
        event_type=EventType.USER_PROMPT,
        session_id=session_id,
        data=event_data,
    )
    _write_event(store, session_id, event)
    _add_prompt_tickets(store, session_id, event, _payload_cwd(input_data) or ".")


def _add_prompt_tickets(
    store: TraceStore, session_id: str, event: TraceEvent, root: str
) -> None:
    """Add the tickets that the first prompt of a session names to its metadata.

    *event* is the prompt as it was stored, so an ID is never part of a secret
    that was redacted. Metadata-only capture keeps nothing of a prompt, and
    with a remote collector the events that show which prompt is the first are
    not here.
    """
    from .tickets import find_tickets, load_patterns, merge_tickets

    prompt = event.data.get("prompt")
    if _HOOK_METADATA_ONLY.get() or _get_remote_endpoint() or not isinstance(prompt, str):
        return
    patterns = load_patterns(root)
    if not patterns or not _is_first_prompt(store, session_id, event):
        return
    tickets = find_tickets(patterns, prompt, "prompt")
    if store.redact:
        tickets = redact_data(tickets)
    if not tickets:
        return

    def _add(meta: SessionMeta) -> None:
        meta.tickets = merge_tickets(meta.tickets, tickets)

    _mutate_meta_or_none(store, session_id, _add)


def _is_first_prompt(store: TraceStore, session_id: str, event: TraceEvent) -> bool:
    """Whether the stored prompt *event* is the first that a person sent."""
    path = store._session_file(session_id, "events.ndjson", "event stream")
    with path.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if f'"{EventType.USER_PROMPT.value}"' not in line:
                continue
            try:
                stored = TraceEvent.from_json(line)
            except ValueError:
                return False
            if stored.event_type == EventType.USER_PROMPT and not app_generated_prompt(stored):
                return stored.event_id == event.event_id
    return False


def handle_stop(input_data: dict, provider: str = "claude") -> None:
    """Handle Stop hook event. Logs the assistant's final response."""
    store = _get_store()
    session_id = _resolve_session_id(input_data, provider=provider)
    if not session_id:
        return

    # Skip if this is a recursive stop hook call
    if input_data.get("stop_hook_active"):
        return

    redact = _should_redact()
    text = input_data.get("last_assistant_message", "")

    event_data = {
        "text": text,
        "hook_event": "stop",
        "provider": provider,
    }
    # Claude Code can identify the response model only after SessionStart.
    # Its context_window_size is capacity, not recorded token usage.
    model = input_data.get("model")
    if provider == "claude" and isinstance(model, str) and model.strip():
        event_data["model"] = model.strip()
    for key in (
        "turn_id",
        "permission_mode",
        "stop_reason",
        "reason",
        "transcript_path",
        "cwd",
        "hook_event_name",
    ):
        if input_data.get(key) not in (None, ""):
            event_data[key] = input_data.get(key)
    if redact:
        event_data = redact_data(event_data)

    _ensure_session_meta(store, session_id, provider, input_data)
    _write_event(store, 
        session_id,
        TraceEvent(
            event_type=EventType.ASSISTANT_RESPONSE,
            session_id=session_id,
            data=event_data,
        ),
    )


# Counters copied from a model request's ``token_usage`` to the event's top
# level, where replay, share and the evidence packet read them.
_TOKEN_USAGE_MIRRORS = ("input_tokens", "output_tokens", "total_tokens")


def _token_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _opencode_count(value: object) -> int | None:
    """Return an OpenCode token count, a JSON number, as an int, or None."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return _token_count(value)


def _opencode_token_usage(tokens: object) -> dict | None:
    """Return the ``token_usage`` of one OpenCode model step, or None.

    OpenCode (``session.step.ended``) counts ``input`` without cache reads and
    writes, which it reports beside it as ``cache.read`` and ``cache.write``,
    and ``output`` without ``reasoning``, which it bills at the output rate.
    ``token_usage`` counts cached input inside ``input_tokens`` and reasoning
    inside ``output_tokens``, as Codex does, so the cost report prices it.
    """
    if not isinstance(tokens, dict):
        return None
    uncached = _opencode_count(tokens.get("input"))
    visible = _opencode_count(tokens.get("output"))
    if uncached is None and visible is None:
        return None
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    read = _opencode_count(cache.get("read")) or 0
    write = _opencode_count(cache.get("write")) or 0
    reasoning = _opencode_count(tokens.get("reasoning")) or 0
    input_tokens = (uncached or 0) + read + write
    output_tokens = (visible or 0) + reasoning
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": read,
        "cache_write_input_tokens": write,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": reasoning,
        "total_tokens": input_tokens + output_tokens,
    }


def _opencode_model_request(data: dict) -> dict:
    """Map one OpenCode model step, as the plugin sends it, to the Codex shape.

    The plugin sends the step's ``model`` (``id`` and ``providerID``),
    ``tokens``, ``cost`` and ``finish`` from ``session.step.started`` and
    ``session.step.ended``, or ``error`` from ``session.step.failed``. OpenCode
    reports a step the user interrupted as an ``aborted`` error, which is a
    cancelled request, not a failed one. Of an error only its type, message
    and HTTP status are kept, never the provider's response body.
    """
    model = data.get("model")
    if isinstance(model, dict):
        data["model"] = model.get("id") if isinstance(model.get("id"), str) else ""
        if isinstance(model.get("providerID"), str):
            data["model_provider"] = model["providerID"]
    usage = _opencode_token_usage(data.get("tokens"))
    if usage is not None:
        data["token_usage"] = usage
    cost = data.get("cost")
    # usable_number, not math.isfinite: an int too large for a float raises
    # OverflowError there, before the hook's handlers catch errors.
    if usable_number(cost) is not None:
        data["cost_usd"] = cost
    error = data.get("error")
    if isinstance(error, dict):
        kept = {key: error[key] for key in ("type", "message", "status") if key in error}
        if kept.get("type") == "aborted":
            data["status"] = "cancelled"
            data.pop("error")
        else:
            data["status"] = "failed"
            data["error"] = kept
    elif error not in (None, ""):
        data["status"] = "failed"
    elif data.get("finish") == "error":
        data["status"] = "failed"
    return data


def handle_post_model_request(input_data: dict, provider: str = "claude") -> None:
    """Handle one model request: an ``llm_response`` per request.

    Codex sends PostModelRequest, and the OpenCode plugin sends each model
    step (see :func:`_opencode_model_request`). The payload names no request
    event to pair with, so the response has no ``parent_id``. ``token_usage``
    is kept as the provider sent it; Codex counts cached input inside
    ``input_tokens`` and reasoning inside ``output_tokens``, and
    ``total_tokens`` is their sum. It is null when the request failed or was
    cancelled. A failed request adds one to the session's ``errors``; a
    cancelled one does not. ``cost_usd``, when the provider recorded one, is
    what it says the request cost; the cost report still prices the tokens.
    """
    store = _get_store()
    session_id = _resolve_session_id(input_data, provider=provider)
    if not session_id:
        return

    redact = _should_redact()
    event_data: dict = {"hook_event": "post_model_request", "provider": provider}
    for key in ("model", "model_provider", "status", "turn_id", "message_id", "finish", "cost_usd"):
        if input_data.get(key) not in (None, ""):
            event_data[key] = input_data.get(key)
    if input_data.get("error") not in (None, ""):
        event_data["error"] = input_data.get("error")
    usage = input_data.get("token_usage")
    total = None
    if isinstance(usage, dict):
        event_data["token_usage"] = dict(usage)
        for key in _TOKEN_USAGE_MIRRORS:
            count = _token_count(usage.get(key))
            if count is not None:
                event_data[key] = count
        total = _token_count(usage.get("total_tokens"))
    elif "token_usage" in input_data and usage is None:
        event_data["token_usage"] = None
    event_data.update(_subagent_attribution(input_data, provider))
    if redact:
        event_data = redact_data(event_data)

    event = TraceEvent(
        event_type=EventType.LLM_RESPONSE,
        session_id=session_id,
        data=event_data,
    )
    _ensure_session_meta(store, session_id, provider, input_data)
    _write_event(store, session_id, event)

    # ``llm_requests`` counts ``llm_request`` events (validate and backfill
    # rely on that), and this hook records none. A failed request is a
    # session error; a cancelled one is not (see failures.py).
    failed = is_failed_response(event)
    if total or failed:
        def _count(meta: SessionMeta) -> None:
            if total:
                meta.total_tokens = usable_count(meta.total_tokens) + total
            if failed:
                meta.errors = usable_count(meta.errors) + 1

        _mutate_meta_or_none(store, session_id, _count)


# Providers whose subagent hooks name the child by the child's own hook
# session ID. Verified for GitHub Copilot CLI (``subagentStop.agentId`` and,
# since 1.0.103-0, ``subagentStart.agentId``). The OpenCode plugin sends the
# child session's ID, read from the child's ``parentID``.
_SUBAGENT_SESSION_PROVIDERS = frozenset({"copilot", "opencode"})
# Copilot's subagent tool is ``task``; OpenCode's is ``task`` or ``subagent``.
_SUBAGENT_TOOL_NAMES = frozenset({"task", "subagent"})
_MAX_LINK_ANCESTRY = 64
_SUBAGENT_PHASES = {
    "start": EventType.SUBAGENT_START,
    "stop": EventType.SUBAGENT_STOP,
}


def _subagent_attribution(input_data: dict, provider: str) -> dict:
    """Return the ``agent_id``/``agent_type`` of an in-session subagent.

    Codex fires a subagent's tool hooks under the parent's ``session_id`` and
    names the subagent with ``agent_id`` and ``agent_type``. Nothing is
    returned without an ``agent_id``. Providers in
    ``_SUBAGENT_SESSION_PROVIDERS`` record subagents as child sessions
    instead, so their events are left unchanged.
    """
    if provider in _SUBAGENT_SESSION_PROVIDERS:
        return {}
    agent_id = input_data.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        return {}
    attribution = {"agent_id": agent_id}
    agent_type = input_data.get("agent_type")
    if isinstance(agent_type, str) and agent_type:
        attribution["agent_type"] = agent_type
    return attribution


def _subagent_child_session_id(input_data: dict, session_id: str, provider: str) -> str:
    """Return the child's local session ID when the payload names one."""
    if provider not in _SUBAGENT_SESSION_PROVIDERS:
        return ""
    raw = input_data.get("agent_id")
    if not isinstance(raw, str) or not raw:
        return ""
    child_id = raw[:16]
    try:
        validate_session_id(child_id)
    except ValueError:
        return ""
    return "" if child_id == session_id else child_id


def _events_containing(store: TraceStore, session_id: str, marker: str):
    """Yield the session's events whose JSON line contains marker, newest first.

    Filtering on the raw line keeps the scan cheap on long sessions; nothing
    is written.
    """
    try:
        path = store._session_file(session_id, "events.ndjson", "event stream")
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return
    for line in reversed(split_lf_lines(text)):
        if marker not in line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            yield record


def _pending_subagent_call(
    store: TraceStore, session_id: str, input_data: dict, provider: str
) -> str:
    """Return the task tool_call that started this subagent, if unambiguous.

    Subagent hooks carry no tool call ID, so the call is identified only when
    exactly one task call is pending (called, no result yet), it is recorded as a
    ``tool_call`` in this session's trace, and its ``agent_type`` argument
    does not contradict the payload.
    """
    pending_path = _pending_calls_path(provider, store.base_dir)
    with store.write_lock():
        pending = _read_pending_calls(provider=provider, path=pending_path)
    calls = [
        event_id
        for event_id, info in pending.items()
        if isinstance(info, dict)
        and str(info.get("tool_name", "")).lower() in _SUBAGENT_TOOL_NAMES
    ]
    if len(calls) != 1:
        return ""
    call_id = calls[0]
    agent_type = input_data.get("agent_type")
    for record in _events_containing(store, session_id, f'"event_id":"{call_id}"'):
        if record.get("event_id") != call_id:
            continue
        if record.get("event_type") != EventType.TOOL_CALL.value:
            return ""
        data = record.get("data")
        arguments = data.get("arguments") if isinstance(data, dict) else None
        expected = arguments.get("agent_type") if isinstance(arguments, dict) else None
        if agent_type and expected and expected != agent_type:
            return ""
        return call_id
    return ""


def _subagent_start_call(store: TraceStore, session_id: str, child_id: str) -> str:
    """Return the task call recorded by this child's subagent_start event."""
    for record in _events_containing(
        store, session_id, f'"{EventType.SUBAGENT_START.value}"'
    ):
        data = record.get("data")
        if (
            record.get("event_type") == EventType.SUBAGENT_START.value
            and isinstance(data, dict)
            and data.get("child_session_id") == child_id
        ):
            parent_id = record.get("parent_id")
            return parent_id if isinstance(parent_id, str) else ""
    return ""


def _is_ancestor(store: TraceStore, candidate: str, meta: SessionMeta) -> bool:
    current = meta
    for _ in range(_MAX_LINK_ANCESTRY):
        if not current.parent_session_id:
            return False
        if current.parent_session_id == candidate:
            return True
        try:
            current = store.load_meta(current.parent_session_id)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return False
    return True


def _link_subagent_session(
    store: TraceStore, parent_id: str, child_id: str, parent_event_id: str
) -> str:
    """Record ``parent_id`` as the parent of ``child_id`` in the child's meta.

    Only ``meta.json`` is changed, atomically and under the store write lock;
    the child's hash-chained ``events.ndjson`` is never touched, and a missing
    child is never created. Erased, pending-deletion, pending-tag and
    cross-tenant sessions are refused with the same checks as
    ``backfill-meta``, and an existing link to a different parent is kept.
    Returns ``"linked"``, ``"already_linked"`` or the reason nothing changed.
    """
    # backfill imports hooks at module level; import lazily to avoid a cycle.
    from .backfill import _Skip, _check_erasure_audit, _pending_journal_sessions

    linked: SessionMeta | None = None
    try:
        with store.write_lock():
            try:
                child_path = store._session_file(child_id, "meta.json", "session metadata")
            except ValueError:
                return "invalid_child"
            if not child_path.exists():
                return "missing_child"
            _check_erasure_audit(store)
            deleting, tagging = _pending_journal_sessions(store)
            for session_id in (child_id, parent_id):
                if store._session_was_erased(session_id):
                    return "erased"
                if session_id in deleting:
                    return "pending_erasure"
                if session_id in tagging:
                    return "pending_tag"
            try:
                child = store.load_meta(child_id)
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                return "unreadable_child"
            try:
                parent = store.load_meta(parent_id)
            except FileNotFoundError:
                return "missing_parent"
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                return "unreadable_parent"
            if child.tenant_id != parent.tenant_id:
                return "tenant_mismatch"
            if child.parent_session_id and child.parent_session_id != parent_id:
                return "different_parent"
            if _is_ancestor(store, child_id, parent):
                return "cycle"

            depth = usable_count(parent.depth) + 1
            already = child.parent_session_id == parent_id
            changed = not already or child.depth != depth
            child.parent_session_id = parent_id
            child.depth = depth
            if parent_event_id and not child.parent_event_id:
                child.parent_event_id = parent_event_id
                changed = True
            if not changed:
                return "already_linked"
            _write_atomic(child_path, child.to_json())
            linked = child
    except _Skip as exc:
        return exc.reason
    except (OSError, ValueError):
        return "link_failed"
    if linked is not None:
        _write_session_meta(store, linked)
    return "already_linked" if already else "linked"


def handle_subagent(input_data: dict, phase: str, provider: str = "claude") -> None:
    """Handle subagentStart / subagentStop hooks fired in the parent session.

    Records a ``subagent_start`` or ``subagent_stop`` event in the parent's
    trace. When the payload names the child session, the event carries
    ``child_session_id`` and the child's metadata is linked to the parent.

    Other providers' subagents are not separate sessions: Codex fires a
    subagent's hooks under the parent's ``session_id``. Their ``agent_id`` is
    recorded as-is, and no child session is looked up, linked or created.

    *phase* must be ``"start"`` or ``"stop"``. Any other value is reported on
    stderr and nothing is written.
    """
    event_type = _SUBAGENT_PHASES.get(phase)
    if event_type is None:
        sys.stderr.write(f"agent-strace: unknown subagent phase: {phase!r}\n")
        return
    store = _get_store()
    session_id = _resolve_session_id(input_data, provider=provider)
    if not session_id:
        return

    redact = _should_redact()
    child_id = _subagent_child_session_id(input_data, session_id, provider)
    _ensure_session_meta(store, session_id, provider, input_data)

    parent_event_id = ""
    if provider in _SUBAGENT_SESSION_PROVIDERS:
        if phase == "stop" and child_id:
            parent_event_id = _subagent_start_call(store, session_id, child_id)
        if not parent_event_id:
            parent_event_id = _pending_subagent_call(store, session_id, input_data, provider)

    event_data = {"hook_event": f"subagent_{phase}", "provider": provider}
    if child_id:
        event_data["child_session_id"] = child_id
    keys = ["agent_type", "agent_name", "turn_id"]
    if provider not in _SUBAGENT_SESSION_PROVIDERS:
        keys.insert(0, "agent_id")
    if phase == "stop":
        keys.append("stop_reason")
    for key in keys:
        if input_data.get(key) not in (None, ""):
            event_data[key] = input_data.get(key)
    if phase == "stop" and provider not in _SUBAGENT_SESSION_PROVIDERS:
        # What the subagent returned, recorded like the Stop hook's response.
        # Unlike Stop, ``stop_hook_active`` does not suppress the event.
        if input_data.get("last_assistant_message") not in (None, ""):
            event_data["text"] = input_data.get("last_assistant_message")
        if input_data.get("agent_transcript_path") not in (None, ""):
            event_data["agent_transcript_path"] = input_data.get("agent_transcript_path")
    if child_id:
        event_data["child_link"] = _link_subagent_session(
            store, session_id, child_id, parent_event_id
        )
    if redact:
        event_data = redact_data(event_data)

    _write_event(
        store,
        session_id,
        TraceEvent(
            event_type=event_type,
            session_id=session_id,
            parent_id=parent_event_id,
            data=event_data,
        ),
    )


def handle_file_write(input_data: dict, provider: str = "claude") -> None:
    """Handle provider file-edit hooks as file_write events."""
    store = _get_store()
    session_id = _resolve_session_id(input_data, provider=provider)
    if not session_id:
        return

    redact = _should_redact()
    data = {
        "path": input_data.get("file_path") or input_data.get("path") or input_data.get("uri") or "",
    }
    for key in ("diff", "patch", "change_summary", "turn_id", "permission_mode"):
        if input_data.get(key) not in (None, ""):
            data[key] = input_data.get(key)
    # Cursor's afterFileEdit sends the change as a list of old/new string pairs.
    if isinstance(input_data.get("edits"), list):
        data["edits"] = input_data["edits"]
    if redact:
        data = redact_data(data)

    _ensure_session_meta(store, session_id, provider, input_data)
    _write_event(
        store,
        session_id,
        TraceEvent(
            event_type=EventType.FILE_WRITE,
            session_id=session_id,
            data=data,
        ),
    )


def _tool_output_text(tool_output: object) -> str:
    """Return tool output as text: a string as sent, anything else as JSON.

    Most providers send an object. Claude Code's Bash sends ``stdout``,
    ``stderr``, ``interrupted`` and ``isImage``; Codex sends ``output`` and
    ``exit_code``. Compact JSON in the provider's key order keeps every field
    and parses back. A value JSON cannot hold, such as a dict with tuple keys,
    is never in a hook payload; it falls back to ``str()``.
    """
    if isinstance(tool_output, str):
        return tool_output
    try:
        return json.dumps(
            tool_output, ensure_ascii=False, separators=(",", ":"), default=str,
        )
    except (TypeError, ValueError, RecursionError):
        return str(tool_output)


def _cut_tool_output(tool_output: object, failed: bool, limit: int | None = None) -> str:
    """Return tool output as a result event stores it.

    The output is text from :func:`_tool_output_text`, cut by
    :func:`_cut_text`. Without a *limit*, a failure keeps at most 500
    characters of it, a result at most 1000.
    """
    if failed and not tool_output:
        return "tool call failed"
    if limit is None:
        limit = TOOL_ERROR_CHARS if failed else TOOL_OUTPUT_CHARS
    return _cut_text(_tool_output_text(tool_output), limit)


def _cut_text(output_str: str, limit: int) -> str:
    """Return *output_str* cut to at most *limit* characters.

    Text within the limit is returned unchanged. Longer text keeps its head
    and its tail (60/40 split), joined by a cut-count marker and closed with
    the usual ``... (truncated)`` suffix, so the final summary line a test
    runner prints survives the cut while readers that distrust truncated
    output still recognise it as truncated.
    """
    if len(output_str) > limit:
        suffix = "... (truncated)"
        budget = limit - len(suffix)
        cut = len(output_str) - budget
        for _ in range(3):
            marker = f"... ({cut} characters cut) ..."
            keep = max(0, budget - len(marker))
            new_cut = len(output_str) - keep
            if new_cut == cut:
                break
            cut = new_cut
        marker = f"... ({cut} characters cut) ..."
        keep = max(0, budget - len(marker))
        head_len = keep * 3 // 5
        tail_len = keep - head_len
        tail = output_str[-tail_len:] if tail_len else ""
        output_str = f"{output_str[:head_len]}{marker}{tail}{suffix}"
    return output_str


def _tool_output_limits(input_data: dict) -> ToolOutputLimits:
    """Return the cut limits that the agent's working directory sets.

    The config is read from the payload ``cwd``, where the store is, or
    from the hook's own directory. A problem with it is printed, and the
    default limit is used.
    """
    try:
        limits = load_tool_output_limits(_payload_cwd(input_data) or ".")
    except Exception:
        return ToolOutputLimits()
    for problem in limits.problems:
        sys.stderr.write(f"agent-strace: {problem}\n")
    return limits


def _redact_tool_output_with_status(tool_output: object) -> tuple[object, bool]:
    """Redact raw tool output, returning (redacted_value, whether_changed)."""
    try:
        return redact_data_with_status(tool_output)
    except RecursionError:
        return redact_data_with_status(_tool_output_text(tool_output))


def _output_counts(tool_name: str, tool_input: object, tool_output: object) -> dict | None:
    """Count the test results in a whole output that the cut is about to shorten.

    None when the call runs no test that a label can name, when the agent cut
    the output itself, or when the output reports a failing exit code: the cut
    can drop that code, and the counts alone could then read as a pass. See
    ADR-0019.
    """
    # Most cut results are file reads. They must not pay for the imports below.
    if not isinstance(tool_input, dict) or not (tool_input.get("command") or tool_input.get("cmd")):
        return None
    try:
        from .runner_summary import count_summaries, received_text
        from .session_outcome import tool_result_status
        from .session_paths import command_text, is_shell_call
        from .validation_commands import run_shape, segment_label

        call = TraceEvent(EventType.TOOL_CALL, data={"tool_name": tool_name, "arguments": tool_input})
        labels = map(segment_label, run_shape(command_text(call)).segments) if is_shell_call(call) else ()
        if not any(label and label[1] == "test" for label in labels):
            return None
        whole = TraceEvent(EventType.TOOL_RESULT, data={"result": _tool_output_text(tool_output)})
        status, _, reason = tool_result_status(whole)
        if status != "passed" and reason != "no exit status":
            return None
        text = received_text(tool_output)
        return None if text is None else count_summaries(text)
    except Exception:
        # A count is extra. Recording the result matters more.
        return None


def _mask_tool_output(masker: Masker, tool_output: object, *, fixture: bool) -> tuple[object, bool]:
    """Mask raw tool output, returning (masked_value, whether_changed)."""
    try:
        return masker.mask(tool_output, fixture=fixture)
    except RecursionError:
        return masker.mask(_tool_output_text(tool_output), fixture=fixture)


def _reads_fixture(masker: Masker, tool_name: object, tool_input: object) -> bool:
    """Whether the tool call reads one file, and it is under ``masking.fixture_paths``."""
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return False
    return reads_file(tool_name) and masker.is_fixture(tool_input.get("file_path") or tool_input.get("path"))


def handle_shell_completion(input_data: dict, provider: str) -> None:
    """Record OpenCode's terminal metadata separately from its launch acknowledgement."""
    if provider != "opencode":
        return
    from .opencode_shell import completion_data

    data = completion_data(input_data)
    session_id = _resolve_session_id(input_data, provider=provider)
    if not data or not session_id:
        return
    store = _get_store()
    parent = ""
    # Plugin hooks for a session are serialized. Consult the original stream
    # rather than pending calls, which are cleared when the first run ends.
    # Streaming stores have no local events. The reader joins by reference.
    if not _get_remote_endpoint():
        ref = data["opencode_shell_ref"]
        matches = []
        for row in _events_containing(store, session_id, ref):
            payload = row.get("data")
            if not isinstance(payload, dict) or payload.get("opencode_shell_ref") != ref:
                continue
            if row.get("event_type") == EventType.SHELL_COMPLETION and payload == data:
                return
            if row.get("event_type") == EventType.TOOL_RESULT and payload.get("background_shell") is True:
                matches.append(row.get("parent_id"))
        if len(matches) != 1 or not isinstance(matches[0], str) or not matches[0]:
            return
        parent = matches[0]
    _write_event(store, session_id, TraceEvent(
        event_type=EventType.SHELL_COMPLETION, session_id=session_id, parent_id=parent, data=data,
    ))


def handle_post_tool(input_data: dict, failed: bool = False, provider: str = "claude") -> None:
    """Handle PostToolUse / PostToolUseFailure hook event."""
    store = _get_store()
    session_id = _resolve_session_id(input_data, provider=provider)
    if not session_id:
        return

    redact = _should_redact()
    tool_name = input_data.get("tool_name", "unknown")
    tool_output = input_data.get("tool_output", input_data.get("tool_response", ""))

    if provider in ("codex", "gemini", "cursor", "copilot") and not failed:
        if isinstance(tool_output, dict):
            exit_code = tool_output.get("exit_code")
            failed = (
                bool(tool_output.get("error"))
                or tool_output.get("success") is False
                or (isinstance(exit_code, int) and exit_code != 0)
            )

    limits = _tool_output_limits(input_data)
    limit = limits.error if failed else limits.result
    # The whole output as text: the cut keeps part of it, and a cut event
    # records its length and digest. None for a failure with no output.
    full_text = None if failed and not tool_output else _tool_output_text(tool_output)
    output_text = "tool call failed" if full_text is None else _cut_text(full_text, limit)
    # Redact the whole output before the cut: a key cut in half loses its END
    # line, and once an object is text its key names no longer mark the values
    # to redact. Metadata-only mode drops the content anyway.
    redacted_before_cut = False
    store_redacts = _redaction_mode(store) == REDACTION_ON
    metadata_only = _HOOK_METADATA_ONLY.get()
    output_was_redacted: bool | None = None
    if store_redacts and not metadata_only:
        redacted_obj, output_was_redacted = _redact_tool_output_with_status(tool_output)
        if full_text is not None:
            full_text = _tool_output_text(redacted_obj)
            redacted_text = _cut_text(full_text, limit)
            if redacted_text != output_text:
                output_text = redacted_text
                redacted_before_cut = True
    # Identifiers are masked before the cut for the same reason, and before the
    # digests below, so that none of them can confirm a guessed identifier.
    masked = False
    if (masker := _HOOK_MASKER.get()) is not None and full_text is not None:
        try:
            masked_output, masked = _mask_tool_output(
                masker, redacted_obj if store_redacts and not metadata_only else tool_output,
                fixture=_reads_fixture(masker, tool_name, input_data.get("tool_input")),
            )
            if masked and not metadata_only:
                full_text = _tool_output_text(masked_output)
                output_text = _cut_text(full_text, limit)
        except MaskingError as exc:
            # _write_event drops the content of the event.
            _HOOK_MASKING_ERROR.set(exc)

    # Claude's plain pytest banner can consume the entire error preview.
    # Use only an intact diagnostic after checking the full output for secrets.
    if (failed and provider == "claude" and tool_name == "Bash" and store_redacts
            and not metadata_only and not _get_remote_endpoint() and output_was_redacted is False
            and not masked and _HOOK_MASKING_ERROR.get() is None
            and input_data.get("is_interrupt") is False and isinstance(tool_output, str)
            and limit < len(tool_output) <= 64 * 1024 and "[REDACTED" not in tool_output):
        args = input_data.get("tool_input")
        command = args.get("command") if isinstance(args, dict) else None
        if isinstance(command, str) and re.fullmatch(r"(?:python3? -m )?pytest(?: [\w./:-]+)*", command):
            from .runner_summary import pytest_failure_preview

            preview = pytest_failure_preview(tool_output)
            if preview and len(preview) <= limit:
                output_text = preview

    # A cut keeps the length and SHA-256 of the whole output, so a reader can
    # tell how much is missing and match a copy kept elsewhere. The digest is
    # of the text this event redacted, so it is left out when content is
    # dropped (metadata-only) or only the cut text is redacted later.
    cut_fields: dict[str, Any] = {}
    if full_text is not None and len(full_text) > limit:
        cut_fields[OUTPUT_CHARS_KEY] = len(full_text)
        if not metadata_only and (store_redacts or not redact):
            cut_fields[OUTPUT_SHA256_KEY] = hashlib.sha256(
                full_text.encode("utf-8", "surrogatepass"),
            ).hexdigest()
        # Counted before redaction: only numbers and fixed words are kept.
        if not failed and not metadata_only:
            counts = _output_counts(tool_name, input_data.get("tool_input"), tool_output)
            if counts is not None:
                cut_fields[OUTPUT_COUNTS_KEY] = counts

    check_redaction = store_redacts or metadata_only
    # Pass output_was_redacted so secrets anywhere in large outputs (even past
    # the 1000-char cut) omit sha256 without scanning the content a second time.
    read_meta = (
        None
        if failed
        else extract_read_metadata(
            tool_name,
            input_data.get("tool_input"),
            tool_output,
            check_redaction=check_redaction,
            content_redacted=True if masked or _HOOK_MASKING_ERROR.get() is not None else output_was_redacted,
        )
    )

    if failed:
        event_type = EventType.ERROR
        event_data = {
            "tool_name": tool_name,
            "error": output_text,
            **cut_fields,
        }
    else:
        event_type = EventType.TOOL_RESULT
        event_data = {
            "tool_name": tool_name,
            "result": output_text,
            **cut_fields,
        }
        if read_meta is not None:
            event_data["read"] = read_meta
        if provider == "opencode" and tool_name == "shell" and input_data.get("background_shell") is True:
            from .opencode_shell import shell_ref

            event_data.update(provider=provider, background_shell=True)
            if ref := shell_ref(input_data):
                event_data["opencode_shell_ref"] = ref
    # The Amp plugin sends a command's exit code beside its output, so it
    # survives the output cut and metadata-only capture. A command that went on
    # in the background has none, and what it printed must not stand in for one.
    if provider == "amp" and type(input_data.get("exit_code")) is int:
        event_data["exit_code"] = input_data["exit_code"]
    elif provider == "amp" and not failed and tool_name in ("shell_command", "mac_shell"):
        event_data["background_shell"] = True
    for key in ("tool_use_id", "turn_id", "permission_mode"):
        if input_data.get(key) not in (None, ""):
            event_data[key] = input_data.get(key)
    attribution = _subagent_attribution(input_data, provider)
    event_data.update(attribution)

    if redact:
        clean_data, saved_digests = pop_content_digests(event_type, event_data)
        event_data = restore_content_digests(redact_data(clean_data), saved_digests)

    event = TraceEvent(
        event_type=event_type,
        session_id=session_id,
        data=event_data,
    )

    # Link to the pending call this result answers, then remove it. The
    # matching rule lives in pairing.match_hook_tool_call; the pending file
    # is read and written here under the store write lock.
    before = None
    with _update_pending_calls(store, provider=provider) as pending:
        match_id = match_hook_tool_call(
            pending,
            tool_name,
            tool_use_id=input_data.get("tool_use_id", ""),
            agent_id=attribution.get("agent_id", ""),
        )
        if match_id:
            call_info = pending.pop(match_id)
            link_response(event, match_id, hook_call_timestamp(call_info))
            before = call_info.get(CODE_STATE_KEY)

    # Outside the lock: a capture can take up to its time limit.
    # A launch acknowledgement cannot establish the tree after the check.
    if before is not None and not event_data.get("background_shell") and _keeps_code_state():
        from .code_state import after_check

        after = after_check(before, store.storage_root)
        if after is not None:
            event.data[CODE_STATE_KEY] = after

    _ensure_session_meta(store, session_id, provider, input_data)
    # Flag the event here. A cut inside a marker leaves no full marker for the
    # store to find.
    if redacted_before_cut:
        event.redacted = True
        sys.stderr.write("agent-strace: redacted secrets from trace event\n")
    if masker is not None and full_text is not None:
        # Masked above, and the marker of a cut is not output.
        _write_event(store, session_id, event, masked_keys=frozenset({"result", "error"}))
    else:
        _write_event(store, session_id, event)

    # Update meta on errors
    if failed:
        def _count_error(meta: SessionMeta) -> None:
            meta.errors = usable_count(meta.errors) + 1

        _mutate_meta_or_none(store, session_id, _count_error)


# The one-time telemetry notice goes out as a SessionStart ``systemMessage``,
# which these agents show to the user and keep out of the model's context.
# Each check confirms that this hook runs where the agent displays it; any
# doubt shows nothing, so ``notice_shown`` is never set for an unseen notice.
# Cursor and GitHub Copilot CLI have no such output.  See docs/telemetry.md.
_ROLLOUT_HEAD_LIMIT = 1 << 20


def _claude_displays_message(data: dict) -> bool:
    # Only the interactive CLI shows it, not `claude -p` or the SDK.  The
    # session check ignores CLAUDE_CODE_* inherited from a parent session,
    # for example when another agent runs Claude-format hooks.
    session_id = data.get("session_id")
    return (
        os.environ.get("CLAUDE_CODE_ENTRYPOINT") == "cli"
        and bool(session_id)
        and os.environ.get("CLAUDE_CODE_SESSION_ID") == session_id
    )


def _codex_displays_message(data: dict) -> bool:
    # The TUI shows it; `codex exec` prints only the hook status.  The first
    # rollout line records which one started the session.  Resumes are
    # skipped because that line describes the original start.
    session_id = data.get("session_id")
    path = data.get("transcript_path")
    if data.get("source") != "startup" or not session_id or not path:
        return False
    try:
        with open(path, "rb") as fh:
            meta = json.loads(fh.readline(_ROLLOUT_HEAD_LIMIT))
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict) or meta.get("type") != "session_meta":
        return False
    payload = meta.get("payload")
    return (
        isinstance(payload, dict)
        and payload.get("source") == "cli"
        and session_id in (payload.get("id"), payload.get("session_id"))
    )


def _gemini_displays_message(data: dict) -> bool:
    # Shown in the UI and on stderr with -p.  Gemini CLI sets
    # GEMINI_SESSION_ID for its own hooks.
    session_id = data.get("session_id")
    return bool(session_id) and os.environ.get("GEMINI_SESSION_ID") == session_id


_MESSAGE_DISPLAYED = {
    "claude": _claude_displays_message,
    "codex": _codex_displays_message,
    "gemini": _gemini_displays_message,
}


def _show_telemetry_notice(provider: str, data: dict) -> None:
    """Show the one-time telemetry notice if this agent displays it."""
    try:
        displayed = _MESSAGE_DISPLAYED.get(provider)
        if displayed is None or not _product_telemetry.notice_due():
            return
        if not displayed(data):
            return

        def write(text: str) -> None:
            sys.stdout.write(json.dumps({"systemMessage": text}) + "\n")
            sys.stdout.flush()

        _product_telemetry.show_hook_notice(write)
    except Exception:
        pass


def _hook_event_is_duplicate(provider: str, event: str, input_data: dict, user_scope: bool) -> bool:
    """Run the backstop for agents that run a global and a project copy.

    A project hook notes each event once a global hook has used this store.
    A global hook drops an event a project hook noted moments ago.
    """
    try:
        if not user_scope:
            # Only a stat until a global hook has used this store.
            base_dir = TraceStore(_get_store_dir(), read_only=True).base_dir
            if not (base_dir / DEDUPE_FILE).is_file():
                return False
        store = _get_store()
    except Exception:
        return False
    if user_scope:
        return claim_duplicate(store.base_dir, store.write_lock, provider, event, input_data)
    note_project_event(store.base_dir, store.write_lock, provider, event, input_data)
    return False


# Printed on stderr when stdin holds no JSON object, which is not recorded.
# It starts as every hook error does: plugins such as the Amp example look for
# "hook error" to tell that an event was not recorded.
UNUSABLE_PAYLOAD_NOTICE = "agent-strace hook error: payload not recorded: it is not a JSON object"

# Each event `agent-strace hook` takes and its handler, which gets the
# normalised payload and the provider. The usage lines and `hook --help` list
# HOOK_EVENTS, so they name every event this table handles.
_HOOK_HANDLERS = {
    "session-start": lambda d, provider: handle_session_start(d, provider=provider),
    "session-end": lambda d, provider: handle_session_end(d, provider=provider),
    "pre-tool": lambda d, provider: handle_pre_tool(d, provider=provider),
    "post-tool": lambda d, provider: handle_post_tool(d, failed=False, provider=provider),
    "post-tool-failure": lambda d, provider: handle_post_tool(d, failed=True, provider=provider),
    "shell-completion": lambda d, provider: handle_shell_completion(d, provider=provider),
    "user-prompt": lambda d, provider: handle_user_prompt(d, provider=provider),
    "file-write": lambda d, provider: handle_file_write(d, provider=provider),
    "stop": lambda d, provider: handle_stop(d, provider=provider),
    "subagent-start": lambda d, provider: handle_subagent(d, "start", provider=provider),
    "subagent-stop": lambda d, provider: handle_subagent(d, "stop", provider=provider),
    "post-model-request": lambda d, provider: handle_post_model_request(d, provider=provider),
}
HOOK_EVENTS = tuple(_HOOK_HANDLERS)


def hook_main(args: list[str]) -> None:
    """Entry point for `agent-strace hook <event>` CLI command."""
    provider = "claude"
    metadata_only = False
    code_state = False
    provider_given = False
    scope = ""
    rest = list(args)
    while rest:
        if rest[0] == "--provider" and len(rest) >= 2:
            provider = rest[1]
            provider_given = True
            rest = rest[2:]
        elif rest[0] == METADATA_ONLY_FLAG:
            metadata_only = True
            rest = rest[1:]
        elif rest[0] == CODE_STATE_FLAG:
            code_state = True
            rest = rest[1:]
        elif rest[0] == "--scope" and len(rest) >= 2:
            scope = rest[1]
            rest = rest[2:]
        elif rest[0].startswith("--scope="):
            scope = rest[0].partition("=")[2]
            rest = rest[1:]
        else:
            break
    if not provider_given and rest and rest[0] in _PROVIDER_AGENT and len(rest) >= 2:
        provider = rest[0]
        rest = rest[1:]

    if not args:
        sys.stderr.write("Usage: agent-strace hook <event>\n")
        sys.stderr.write(f"Events: {', '.join(HOOK_EVENTS)}\n")
        sys.exit(1)

    if provider not in _PROVIDER_AGENT:
        sys.stderr.write(f"Unknown hook provider: {provider}\n")
        sys.exit(1)

    if scope and scope != USER_SCOPE:
        sys.stderr.write(f"Unknown hook scope: {scope}\n")
        sys.exit(1)

    if not rest:
        sys.stderr.write("Usage: agent-strace hook [--provider claude|codex|gemini|cursor|copilot|opencode|amp] [--metadata-only] [--code-state] [--scope user] <event>\n")
        sys.stderr.write(f"Events: {', '.join(HOOK_EVENTS)}\n")
        sys.exit(1)

    aliases = {
        "before-tool": "pre-tool",
        "before-tool-call": "pre-tool",
        "after-tool": "post-tool",
        "after-tool-call": "post-tool",
        "before-agent": "user-prompt",
        "before-prompt": "user-prompt",
        "after-agent": "stop",
        "before-submit-prompt": "user-prompt",
        "before-shell-execution": "pre-tool",
        "after-shell-execution": "post-tool",
        "after-file-edit": "file-write",
        "after-agent-response": "stop",
        "afterAgentResponse": "stop",
        "sessionStart": "session-start",
        "sessionEnd": "session-end",
        "SessionStart": "session-start",
        "SessionEnd": "session-end",
        "userPromptSubmitted": "user-prompt",
        "UserPromptSubmit": "user-prompt",
        "preToolUse": "pre-tool",
        "PreToolUse": "pre-tool",
        "postToolUse": "post-tool",
        "PostToolUse": "post-tool",
        "postToolUseFailure": "post-tool-failure",
        "PostToolUseFailure": "post-tool-failure",
        "agentStop": "stop",
        "AgentStop": "stop",
        "Stop": "stop",
        "agent-stop": "stop",
        "subagentStart": "subagent-start",
        "SubagentStart": "subagent-start",
        "subagentStop": "subagent-stop",
        "SubagentStop": "subagent-stop",
        "PostModelRequest": "post-model-request",
    }
    event = aliases.get(rest[0], rest[0])
    payload = _read_stdin()
    input_data = {} if payload is None else _normalise_payload(payload, provider, event)
    # Discard a preview before the duplicate backstop can claim the real
    # call's tool_use_id or create state for a user-scope hook.
    if event == "pre-tool" and _codex_review_only(provider, input_data):
        return

    handler = _HOOK_HANDLERS.get(event)
    if not handler:
        sys.stderr.write(f"Unknown hook event: {event}\n")
        sys.stderr.write(f"Valid events: {', '.join(HOOK_EVENTS)}\n")
        sys.exit(1)

    if payload is None:
        # It names no session, and the active-session marker can belong to
        # another agent or run, so nothing is written anywhere. Exit 0 as for
        # any event the hook cannot record: Copilot CLI denies the tool call
        # when preToolUse exits non-zero.
        sys.stderr.write(f"{UNUSABLE_PAYLOAD_NOTICE}\n")
        return

    user_scope = scope == USER_SCOPE
    store_dir = _payload_store_dir(input_data)
    if user_scope:
        # Installed by `setup --global`: stay quiet outside git, where the
        # user opted out, and where the project has its own copy.
        try:
            if user_scope_skip_reason(provider, _payload_cwd(input_data)) is not None:
                return
        except Exception:
            return
    else:
        cursor_copy = _cursor_hook_copy(input_data, provider)
        if cursor_copy == "skip":
            return
        if cursor_copy == "legacy":
            # Keep the user copy in ~/.cursor/.agent-traces, as before, so the
            # two copies never write one session into the same store.
            store_dir = None
    store_dir_token = _HOOK_STORE_DIR.set(store_dir)
    metadata_token = _HOOK_METADATA_ONLY.set(metadata_only)
    code_state_token = _HOOK_CODE_STATE.set(code_state)
    masker_token = _HOOK_MASKER.set(None)
    masking_error_token = _HOOK_MASKING_ERROR.set(None)
    try:
        if _hook_event_is_duplicate(provider, event, input_data, user_scope):
            return
        try:
            _HOOK_MASKER.set(_load_masker(_payload_cwd(input_data) or "."))
        except MaskingError as exc:
            _HOOK_MASKING_ERROR.set(exc)
        handler(input_data, provider)
    except Exception as e:
        # Hooks must not crash Claude Code. Log and exit cleanly.
        sys.stderr.write(f"agent-strace hook error: {e}\n")
        sys.exit(0)
    finally:
        _HOOK_MASKING_ERROR.reset(masking_error_token)
        _HOOK_MASKER.reset(masker_token)
        _HOOK_CODE_STATE.reset(code_state_token)
        _HOOK_METADATA_ONLY.reset(metadata_token)
        _HOOK_STORE_DIR.reset(store_dir_token)

    if event == "session-start":
        _show_telemetry_notice(provider, input_data)
