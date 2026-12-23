"""Compare Codex user hook declarations with saved approvals, without starting Codex.

This covers the command hooks written by setup. A plugin's trust can depend
on the entire plugin. Never substitute a user hook approval for plugin trust.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path


# HookEventsToml in openai/codex rust-v0.179.0, codex-rs/protocol/src/hooks.rs.
# Unknown event names are ignored. A malformed known event invalidates the file.
_EVENTS = frozenset({
    "PreModelRequest", "PostModelRequest", "PreToolUse", "PermissionRequest",
    "PostToolUse", "PreCompact", "PostCompact", "SessionStart", "SessionEnd",
    "UserPromptSubmit", "SubagentStart", "SubagentStop", "Stop", "Interrupt",
})


def _valid_mcp_input(value: object) -> bool:
    # Codex converts this JSON to TOML, which cannot represent null or u64-only integers.
    if isinstance(value, dict):
        return all(_valid_mcp_input(item) for item in value.values())
    if isinstance(value, list):
        return all(_valid_mcp_input(item) for item in value)
    return value is not None and not (isinstance(value, int) and value >= 2**63)


def _invalid_handler_field(handler: object) -> str | None:
    if not isinstance(handler, dict):
        return "handler"
    kind = handler.get("type")
    if kind in ("agent", "prompt"):
        return None
    if kind == "command":
        if not isinstance(handler.get("command"), str):
            return "command"
        if not isinstance(handler.get("async", False), bool):
            return "async"
        if "commandWindows" in handler and "command_windows" in handler:
            return "commandWindows"
        for field in ("commandWindows", "command_windows"):
            if handler.get(field) is not None and not isinstance(handler[field], str):
                return field
    elif kind == "mcp_tool":
        for field in ("server", "tool"):
            if not isinstance(handler.get(field), str):
                return field
        inputs = handler.get("input", {})
        if not isinstance(inputs, dict) or not _valid_mcp_input(inputs):
            return "input"
    else:
        return "type"
    for field in ("timeout", "additionalContextLimit"):
        value = handler.get(field)
        if value is not None and (type(value) is not int or not 0 <= value < 2**64):
            return field
    if not isinstance(handler.get("includeWorkspaceRoots", False), bool):
        return "includeWorkspaceRoots"
    if handler.get("statusMessage") is not None and not isinstance(handler["statusMessage"], str):
        return "statusMessage"
    if handler.get("onFailure") not in (None, "block", "continue"):
        return "onFailure"
    return None


def invalid_hook_field(hooks: dict) -> str | None:
    """Find a bad field without echoing unrelated user commands or arguments."""
    for event, groups in hooks.items():
        if event not in _EVENTS:
            continue
        if not isinstance(groups, list):
            return event
        for i, group in enumerate(groups):
            if not isinstance(group, dict):
                return f"{event}[{i}]"
            if group.get("matcher") is not None and not isinstance(group["matcher"], str):
                return f"{event}[{i}].matcher"
            entries = group.get("hooks", [])
            if not isinstance(entries, list):
                return f"{event}[{i}].hooks"
            for j, handler in enumerate(entries):
                field = _invalid_handler_field(handler)
                if field:
                    return f"{event}[{i}].hooks[{j}].{field}"
    return None


def _command_hash(event_key: str, group: dict, handler: dict) -> str | None:
    """Follow Codex's normalized identity for the subset setup generates.

    See openai/codex at rust-v0.179.0, codex-rs/hooks/src/engine/discovery.rs
    (normalize_command_hook, hook_hash) and config/src/fingerprint.rs
    (version_for_toml). Unknown fields may change the identity.
    """
    if group.keys() - {"matcher", "hooks"} or handler.keys() - {"type", "command", "timeout", "async"}:
        return None
    matcher = group.get("matcher")
    if matcher is not None and not isinstance(matcher, str):
        return None
    timeout = handler.get("timeout")
    if timeout is None:
        timeout = 1 if event_key == "session_end" else 600
    if type(timeout) is not int or not 0 <= timeout < 2**64:
        return None
    if not isinstance(handler.get("async", False), bool):
        return None
    timeout = max(1, timeout)
    if event_key == "session_end":
        timeout = min(timeout, 3)
    command = {"async": False, **handler, "timeout": timeout}
    identity = {"event_name": event_key, "hooks": [command]}
    if matcher is not None and event_key not in ("stop", "user_prompt_submit", "post_model_request"):
        identity["matcher"] = matcher
    try:
        encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    except UnicodeEncodeError:
        return None
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def saved_hook_status(
    state: dict,
    path: Path,
    event: str,
    group_index: int,
    handler_index: int,
    group: dict,
    handler: dict,
) -> str:
    """Check one statically verified command at its original position in hooks.json."""
    # Codex hook_key includes unrelated groups and handlers in both indices.
    event_key = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
    key = f"{path}:{event_key}:{group_index}:{handler_index}"
    # Codex trims state keys and merges overlapping fields. Don't guess
    # which approval wins if hand-edited keys collide after trimming.
    matches = [value for name, value in state.items() if name.strip() == key]
    if len(matches) > 1:
        return "unknown"
    entry = matches[0] if matches else {}
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("enabled", True), bool)
        or not isinstance(entry.get("trusted_content_hash", ""), str)
        or not isinstance(entry.get("trusted_hash", ""), str)
    ):
        return "unknown"
    if entry.get("enabled") is False:
        return "disabled"
    current = _command_hash(event_key, group, handler)
    if current is None:
        return "unknown"
    saved = entry.get("trusted_hash")
    if saved is None:
        return "untrusted"
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", saved):
        return "unknown"
    return "trusted" if saved == current else "modified"
