"""Import an Amp thread (``amp threads export <thread-id>``) as a session.

The export is one JSON object with every message of the thread. What is kept:

- Text a person sent becomes ``user_prompt`` events. Messages sent by another
  thread, a schedule or an event are not human turns; they are counted, not
  stored, as is text Amp injects.
- Assistant text and token usage become ``assistant_response`` events.
- Each ``tool_use`` and the ``tool_result`` that answers it become a call and
  its outcome, under Amp's own tool name and argument keys, as the Amp hooks
  record them.
- A command's exit code is the recorded one. ``mac_shell`` puts it on the first
  lines of its output. A command that went on in the background, or timed out
  on the Mac, has none, and its outcome stays unknown. So does that of a call
  still running, or waiting for approval, when the thread was exported.

The export is Amp's own record, read after the run. It does not say which
tools ran on Amp's servers. It holds a ``Task`` subagent's final message and
token usage but none of its steps, and names the calls made inside
``code_exec`` without their results. Reasoning is never stored.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .agent_transcript_import import (
    TranscriptImportError,
    _Builder,
    _finish,
    _first_time,
    _parts_text,
)
from .agent_transcript_import import import_summary as transcript_summary
from .aw_session_import import _native_usage, normalize_usage
from .jsonl_import import _log_lines, _resolve, _too_deep, _usable_session_id
from .models import EventType, TraceEvent
from .store import TraceStore
from .transcript_import import _mapping, _text

IMPORT_MODE = "amp-thread-import"
PROVIDER = "amp-export"
AGENT = "amp"

# The line above it, if any, says how many files were copied to the Mac.
_MAC_EXIT = re.compile(r"\A(?:Mirrored [^\n]*\n)?Exit code (-?\d{1,10})$", re.MULTILINE)
_FAILED_STATUSES = frozenset({"error", "cancelled", "rejected-by-user"})
_NOT_HUMAN = {
    "fromAutomation": "message (automation)",
    "fromExecutorThreadID": "message (another thread)",
    "spaceProjectEvent": "message (space event)",
}


def sniff_amp_export(path: str | Path) -> dict[str, Any] | None:
    """Return the thread in ``path`` if it is an Amp export, else ``None``.

    Only a file whose first line opens an object without closing it, or is a
    whole thread, is parsed, so a JSON Lines log costs one line. More lines
    after a whole thread, and an export that is cut short, raise
    :class:`TranscriptImportError`.
    """
    path = _resolve(path)
    lines = (line.strip() for line in _log_lines(path) if line.strip())
    first = next(lines, "").lstrip("\ufeff")
    if first != "{" and not ('"messages"' in first and first.startswith("{")):
        return None
    text = first if first != "{" else path.read_text(encoding="utf-8-sig", errors="replace")
    try:
        thread = json.loads(text)
    except (ValueError, RecursionError) as exc:
        if re.search(r'"id":\s*"T-', text) and '"messages"' in text:
            raise TranscriptImportError(f"not one whole Amp thread export: {exc}") from None
        return None
    if (
        not isinstance(thread, dict) or not _text(thread.get("id")).startswith("T-")
        or not isinstance(thread.get("messages"), list)
    ):
        return None
    if first != "{" and next(lines, None) is not None:
        raise TranscriptImportError("the file holds more than one Amp thread; export each to its own file")
    return thread


def _local_path(uri: str) -> str:
    """Return the path a ``file:`` URI names on this machine, or "" for any other URI."""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return ""
    if parts.scheme != "file" or parts.netloc not in ("", "localhost"):
        return ""
    try:
        path = unquote(parts.path, errors="strict")
    except UnicodeDecodeError:
        return ""
    return path[1:] if re.match(r"/[A-Za-z]:(?:/|$)", path) else path


def _output(run: Mapping[str, Any]) -> object:
    """Return what a tool call gave back, or why it did not."""
    result = run.get("result")
    if result is None:
        error = run.get("error")
        message = error.get("message") if isinstance(error, Mapping) else error
        return message or run.get("reason") or ""
    if isinstance(result, Mapping):
        return next((result[key] for key in ("output", "diff") if isinstance(result.get(key), str)), result)
    if isinstance(result, list):
        return _parts_text(result, ("text",)) or result
    return result


def _tool_result(builder: _Builder, part: Mapping[str, Any], when: object, scope: Mapping[str, Any]) -> None:
    call_id = _text(part.get("toolUseID"))
    run = _mapping(part.get("run"))
    output = _output(run)
    call = builder.calls.get(call_id)
    tool = _text(call.data.get("tool_name")) if call else ""
    code = _mapping(run.get("result")).get("exitCode")
    if tool == "mac_shell" and isinstance(output, str) and (header := _MAC_EXIT.search(output)):
        code = int(header[1])
    if isinstance(code, bool) or not isinstance(code, int):
        code = None
    status = _text(run.get("status"))
    shell = tool in ("shell_command", "mac_shell")
    failed: bool | None = False
    if status in _FAILED_STATUSES:
        failed = True
    elif status != "done":
        failed = code = None  # still running, waiting for approval, or no run
    elif code is not None:
        failed = code != 0
    elif shell:
        failed = None
    event = builder.tool_outcome(
        call_id, failed, output, when, "tool_result", scope,
        error_type=status if status not in ("", "done") else "", exit_code=code,
    )
    if shell and failed is None and event is not None:
        # Without this, review would take an exit code from what the command printed.
        event.data["background_shell"] = True


def _usage(
    builder: _Builder, value: object, message_id: object, when: object, scope: Mapping[str, Any],
) -> None:
    usage = _mapping(value)
    # Amp reports uncached input apart from cache reads and writes, as Anthropic does.
    shaped = normalize_usage({
        "input_tokens": usage.get("inputTokens"),
        "output_tokens": usage.get("outputTokens"),
        "cache_read_input_tokens": usage.get("cacheReadInputTokens"),
        "cache_creation_input_tokens": usage.get("cacheCreationInputTokens"),
    }, "anthropic")
    if shaped is None:
        return
    counts, known_input = shaped
    builder.usage(
        _text(message_id), _text(usage.get("model")), "", counts,
        known_input + counts.get("output_tokens", 0), _native_usage(usage),
        usage.get("timestamp") or when, "usage", scope,
    )


def _map(builder: _Builder, messages: list[Any]) -> None:
    scope = {"context_stream": "main"}
    for message in messages:
        if not isinstance(message, Mapping) or not isinstance(message.get("content"), list):
            builder.skipped["(unexpected message)"] += 1
            continue
        if _too_deep(message):
            builder.skipped["message (nests too deeply)"] += 1
            continue
        role, when = message.get("role"), message.get("createdAt")
        meta = _mapping(message.get("meta"))
        sender = next((name for key, name in _NOT_HUMAN.items() if meta.get(key)), "")
        said = [
            part for part in message["content"]
            if isinstance(part, Mapping) and part.get("type") in ("text", "image") and not part.get("hidden")
        ]
        if role == "user" and said and sender:
            builder.skipped[sender] += 1
        elif role == "user" and (prompt := _parts_text(said, ("text",))):
            builder.text(EventType.USER_PROMPT, "prompt", prompt, when, "text", scope)
        for part in message["content"]:
            part = _mapping(part)
            kind = _text(part.get("type")) or "(untyped)"
            if kind == "text" and part.get("hidden"):
                builder.skipped["text (injected)"] += 1
            elif role == "user" and kind in ("text", "image"):
                pass  # one prompt, above
            elif kind == "text" and role == "assistant":
                builder.text(EventType.ASSISTANT_RESPONSE, "text", part.get("text"), when, kind, scope)
            elif kind == "tool_use":
                name = _text(part.get("name"))
                builder.tool_call(_text(part.get("id")), name, part.get("input"), when, kind, scope)
                nested = part.get("nestedToolCalls")
                if isinstance(nested, list):
                    builder.skipped["call inside code_exec (no result in the export)"] += len(nested)
                if name == "Task":
                    builder.skipped["subagent (its steps are not in the export)"] += 1
            elif kind == "tool_result":
                _tool_result(builder, part, when, scope)
            else:
                builder.skipped[kind] += 1
        _usage(builder, message.get("usage"), message.get("protocolMessageID"), when, scope)
        runs = message.get("subagentRuns")
        for run in runs if isinstance(runs, list) else []:
            run = _mapping(run)
            agent_id = _text(run.get("toolUseID"))
            responses = run.get("responses")
            for response in responses if isinstance(responses, list) else []:
                response = _mapping(response)
                _usage(builder, response.get("usage"), response.get("messageID"), when, {
                    "agent_id": agent_id, "source_agent_id": agent_id, "is_sidechain": True,
                    "context_stream": f"sidechain:{agent_id}",
                })


def import_amp_thread(
    path: str | Path, store: TraceStore, *, merge: bool = False,
    thread: Mapping[str, Any] | None = None,
) -> tuple[str, bool]:
    """Import an Amp thread export into ``store``; return ``(session_id, written)``.

    ``thread`` is what :func:`sniff_amp_export` returned, if it was called.
    """
    path = _resolve(path)
    thread = thread or sniff_amp_export(path)
    if thread is None:
        raise TranscriptImportError("not an Amp thread export")
    thread_id = _text(thread["id"])
    # Not cut to 16 characters: those hold only the time the thread was created.
    session_id = _usable_session_id(thread_id)
    if not session_id:
        raise TranscriptImportError("no usable thread ID in the export")
    messages = thread["messages"]
    records = [{"timestamp": thread.get("created")}] + [
        {"timestamp": message.get("createdAt")} for message in messages if isinstance(message, Mapping)
    ]
    start = _first_time(records, path)
    builder = _Builder(store.redact, start)
    _map(builder, messages)

    initial = _mapping(_mapping(thread.get("env")).get("initial"))
    model = _text(_mapping(_mapping(thread.get("meta")).get("threadModel")).get("model"))
    start_data: dict[str, Any] = {"mode": IMPORT_MODE, "transcript_path": str(path)}
    for key, value in (
        ("cwd", _local_path(_text(initial.get("workingDirectory")))),
        ("cli_version", _text(_mapping(initial.get("platform")).get("clientVersion"))),
        ("model", model.rpartition("/")[2] or next((e.data["model"] for e in builder.events if "model" in e.data), "")),
    ):
        if value:
            start_data[key] = value
    return _finish(
        store, builder, path, records,
        session_id=session_id, conversation_id=session_id, agent_name=AGENT,
        command=f"imported from {path.name} (Amp thread)",
        start=start, start_data=start_data, merge=merge,
    )


def import_summary(events: list[TraceEvent]) -> str:
    """Return the extra lines ``agent-strace import`` prints for an Amp thread."""
    return transcript_summary(events, (IMPORT_MODE,))


__all__ = ["IMPORT_MODE", "PROVIDER", "import_amp_thread", "import_summary", "sniff_amp_export"]
