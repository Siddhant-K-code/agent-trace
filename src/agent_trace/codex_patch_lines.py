"""Recover just the old line of a hooked Codex assertion edit at SessionEnd.

The hook's patch has no coordinates. A completed FileChange in the active
rollout has them. Never consult a path from an imported trace at review time.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from .assertion_changes import _HUNK, codex_assertion_patch
from .event_data import event_id_of
from .fileutil import split_lf_lines
from .models import EventType
from .session_paths import normalise_path
from .store import TraceStore
from .transcript_import import default_codex_dir

_MAX_BYTES = 8 * 1024 * 1024


def _old_line(diff: object, edits: list[str]) -> int | None:
    """Require one complete hunk matching the hook's edit exactly, in place."""
    rows = split_lf_lines(diff) if isinstance(diff, str) else []
    header = _HUNK.fullmatch(rows[0]) if rows else None
    if not header:
        return None
    start = int(header[1])
    body = rows[1:]
    context = len(body) - len(edits)
    old_size, new_size = context + 1, context + len(edits) - 1
    if not start or old_size != int(header[2] or 1) or new_size != int(header[4] or 1):
        return None
    if [row for row in body if not row.startswith(" ")] != edits:
        return None
    offset = body.index(edits[0])
    if body[offset:offset + len(edits)] != edits:
        return None
    if int(header[3]) != (start if new_size else start - 1):
        return None
    return start + offset


class _Patch(NamedTuple):
    event_id: str
    turn: str
    path: str
    edits: list[str]


def _active_patches(store: TraceStore, session_id: str, cwd: str, filename: str) -> dict[str, _Patch]:
    if store._session_file(session_id, "events.ndjson", "event stream").stat().st_size > _MAX_BYTES:
        return {}
    calls: dict[str, _Patch] = {}
    seen = set()
    active = False
    for event in store.load_events(session_id, strict_event_tenants=True):
        if event.event_type in (EventType.SESSION_START, EventType.SESSION_END):
            calls.clear()
            seen.clear()
            active = (event.event_type == EventType.SESSION_START and event.data.get("provider") == "codex"
                      and event.data.get("transcript_path") == filename and event.data.get("cwd") == cwd)
        if not active or event.event_type != EventType.TOOL_CALL:
            continue
        # Only generated hook IDs may become keys in the session-end event.
        event_id = event_id_of(event)
        if not re.fullmatch(r"[0-9a-f]{12}", event_id) or event_id in seen:
            return {}
        seen.add(event_id)
        if event.data.get("tool_name") != "apply_patch":
            continue
        tool_id, turn = event.data.get("tool_use_id"), event.data.get("turn_id")
        patch = codex_assertion_patch(event)
        if patch and isinstance(tool_id, str) and tool_id and isinstance(turn, str) and turn:
            if tool_id in calls or len(calls) >= 128:
                return {}
            calls[tool_id] = _Patch(event_id, turn, *patch)
    return calls


def _changes(path: Path, native: str, cwd: str, deadline: float) -> Iterator[tuple[str, dict]]:
    """Read a bounded, regular file from the active Codex home only."""
    home = Path(default_codex_dir())
    if (not home.is_absolute() or not path.is_absolute() or not path.is_relative_to(home / "sessions")
            or not re.fullmatch(r"\d{4}/\d{2}/\d{2}/rollout-[^/]+-" + native + r"\.jsonl",
                                path.relative_to(home / "sessions").as_posix())
            or path.resolve(strict=True) != home.resolve(strict=True) / path.relative_to(home)):
        return
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_BYTES:
        return
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            return
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) != before.st_size or len(raw) > _MAX_BYTES:
        return
    lines = iter(raw.splitlines())
    first = json.loads(next(lines, b""))
    meta = first["payload"]
    if first["type"] != "session_meta" or meta.get("id") != native or meta.get("cwd") != cwd:
        return
    for line in lines:
        if time.monotonic() > deadline:
            raise TimeoutError
        if b"FileChange" not in line:
            continue
        record = json.loads(line)
        if record.get("type") != "event_msg":
            continue
        payload = record["payload"]
        if payload.get("type") == "item_completed" and payload["item"].get("type") == "FileChange":
            yield payload.get("turn_id"), payload["item"]


def codex_patch_lines(store: TraceStore, session_id: str, input_data: dict) -> dict[str, int]:
    """Return verified hook event IDs and line numbers, never rollout content."""
    native = input_data.get("session_id")
    cwd = input_data.get("cwd")
    filename = input_data.get("transcript_path")
    if (not isinstance(native, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", native)
            or native[:16] != session_id or not isinstance(cwd, str) or not os.path.isabs(cwd)
            or not isinstance(filename, str) or not filename):
        return {}
    try:
        deadline = time.monotonic() + 1.0
        calls = _active_patches(store, session_id, cwd, filename)
        if not calls or time.monotonic() > deadline:
            return {}
        found: dict[str, int] = {}
        seen = set()
        for turn, item in _changes(Path(filename), native, cwd, deadline):
            key = item.get("id")
            if key not in calls:
                continue
            if key in seen:
                return {}
            seen.add(key)
            patch = calls[key]
            changes = item.get("changes")
            if (item.get("status") != "completed" or item.get("stderr") or turn != patch.turn
                    or not isinstance(changes, dict) or len(changes) != 1):
                continue
            name, change = next(iter(changes.items()))
            if (normalise_path(name, cwd) != normalise_path(patch.path, cwd) or change.get("type") != "update"
                    or change.get("move_path") or change.get("movePath")):
                continue
            number = _old_line(change.get("unified_diff"), patch.edits)
            if number is not None:
                found[patch.event_id] = number
        return found
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        # Missing, changing or malformed files must never break the end hook.
        return {}
