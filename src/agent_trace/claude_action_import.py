"""Import a Claude Code GitHub Action run (``agent-strace import --claude-action``).

anthropics/claude-code-action writes every Agent SDK message of a run to
``$RUNNER_TEMP/claude-execution-output.json`` and names that file in its
``execution_file`` output. The file is one JSON array, not JSON Lines: an
optional run of hook ``system`` messages, a ``system``/``init`` message, the
``assistant`` and ``user`` messages of the conversation, and a final
``result``.

What is kept:

- ``system``/``init`` gives the session ID, working directory, model,
  Claude Code version, permission mode, tools and MCP server status.
- ``tool_use`` blocks of ``assistant`` messages and ``tool_result`` blocks of
  ``user`` messages become ``tool_call`` and ``tool_result`` events, paired
  by tool use ID within one context stream. Messages of a subagent (a
  ``parent_tool_use_id``) form their own sidechain stream.
- Assistant text and token usage become ``assistant_response`` events. The
  SDK repeats a response's usage on each message it splits the response
  into, so usage is counted once, on the last of them. An assistant message
  with an ``error`` becomes an ``error`` event.
- The ``result`` message becomes the ``session_end`` status, turn count,
  reported cost, permission denials and errors.

The file is read after the run, so it is what the Action reported, not what
agent-strace recorded while the agent worked. The Action does not put the
prompt in it. Assistant messages may carry a time; other events take
the latest time before them and ``timing: inferred``, or ``0.0`` and
``timing: untimed`` when the file has no time at all. Message types that are
not mapped are counted, not stored.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .aw_session_import import (
    TIMING_INFERRED,
    TIMING_UNTIMED,
    _cut,
    import_summary_for,
)
from .jsonl_import import (
    _TOKEN_KEYS,
    _extract_text,
    _extract_tool_calls,
    _extract_tool_results,
    _link_tool_result,
    _parse_iso_timestamp,
    _resolve,
    _token_count,
    _too_deep,
    _tool_use_key,
    _UnreadableLog,
    _usable_session_id,
)
from .models import EventType, SessionMeta, TraceEvent, usable_number
from .pairing import KeyedPairer
from .store import TraceStore

IMPORT_MODE = "claude-action-import"
SOURCE = "claude-code-action"
_RESULT_ERROR_LIMIT = 20
_SUBAGENT_TOOLS = frozenset({"Agent", "Task"})
# Only the first bytes are read to tell a JSON array from JSON Lines.
_SNIFF_BYTES = 4096


class ClaudeActionFormatError(ValueError):
    """The file is not a Claude Code Action execution file this reader can import."""


def looks_like_execution_file(value: object) -> bool:
    """Return whether parsed JSON ``value`` has the shape of an execution file.

    That is a list whose first item is a ``system`` message, with a
    ``system``/``init`` message before any ``assistant``, ``user`` or
    ``result`` message. SessionStart hooks can write ``system`` messages
    before the ``init``.
    """
    if not isinstance(value, list) or not value:
        return False
    if not isinstance(value[0], dict) or value[0].get("type") != "system":
        return False
    for message in value:
        if not isinstance(message, dict):
            return False
        kind = message.get("type")
        if kind == "system" and message.get("subtype") == "init":
            return True
        if kind in ("assistant", "user", "result"):
            return False
    return False


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise FileNotFoundError(f"Session log not found: {path}") from None
    except OSError as e:
        raise _UnreadableLog(e.errno, e.strerror or str(e), e.filename) from e


def _parse(raw: bytes) -> object:
    """Return the parsed JSON of ``raw``; raise ClaudeActionFormatError if it is not JSON."""
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise ClaudeActionFormatError(f"not a JSON execution file ({type(e).__name__})") from None


def read_execution_file(path: str | Path) -> tuple[list[Any], bytes]:
    """Return the messages of an execution file and its bytes.

    Raises ``FileNotFoundError``, ``OSError`` when it cannot be read, and
    :class:`ClaudeActionFormatError` when it is not one.
    """
    raw = _read_bytes(_resolve(path))
    messages = _parse(raw)
    if not looks_like_execution_file(messages):
        raise ClaudeActionFormatError(
            "not a Claude Code Action execution file, which is a JSON array "
            "that starts with system messages, one of them system/init"
        )
    assert isinstance(messages, list)
    return messages, raw


def sniff_execution_file(path: str | Path) -> tuple[list[Any], bytes] | None:
    """Return what :func:`read_execution_file` returns if ``path`` is an execution file, else None.

    Only a file whose first character is ``[`` is parsed, so a JSON Lines
    log costs one short read. Raises ``FileNotFoundError`` and ``OSError``
    as reading the log would.
    """
    path = _resolve(path)
    try:
        with open(path, "rb") as handle:
            head = handle.read(_SNIFF_BYTES)
    except FileNotFoundError:
        raise FileNotFoundError(f"Session log not found: {path}") from None
    except OSError as e:
        raise _UnreadableLog(e.errno, e.strerror or str(e), e.filename) from e
    head = head.removeprefix(b"\xef\xbb\xbf").lstrip()
    if not head.startswith(b"["):
        return None
    try:
        return read_execution_file(path)
    except ClaudeActionFormatError:
        return None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _event_times(messages: list[Any]) -> list[tuple[float, str]]:
    """Return each message's time and timing mark ("" when observed).

    Assistant messages may carry a ``timestamp``, which the SDK says not to
    order by, so times never go back: a time before the latest one is
    replaced by it and marked ``inferred``. A message with no usable time
    takes the latest time before it, or the first time in the file when
    none came before, also marked ``inferred``. With no time in the file,
    every message gets 0.0 and ``untimed``.
    """
    observed = [
        (_parse_iso_timestamp(message.get("timestamp")) or None)
        if isinstance(message, dict) else None
        for message in messages
    ]
    first = next((when for when in observed if when is not None), None)
    times: list[tuple[float, str]] = []
    latest: float | None = None
    for when in observed:
        if when is not None and (latest is None or when >= latest):
            latest = when
            times.append((when, ""))
        elif latest is not None:
            times.append((latest, TIMING_INFERRED))
        elif first is not None:
            times.append((first, TIMING_INFERRED))
        else:
            times.append((0.0, TIMING_UNTIMED))
    return times


def _scalar_fields(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    return {
        key: item for key, item in value.items()
        if isinstance(key, str) and (isinstance(item, bool) or usable_number(item) is not None)
    }


class _Builder:
    """Convert the messages of one execution file into agent-strace events."""

    def __init__(self, store: TraceStore, model: str = "") -> None:
        self.redact = store.redact
        self.model = model
        self.events: list[TraceEvent] = []
        self.redacted: list[TraceEvent] = []
        self.skipped: Counter[str] = Counter()
        self.pending: KeyedPairer[TraceEvent] = KeyedPairer()
        self.inferred = 0
        self.untimed = 0
        self.tool_calls = 0
        self.llm_requests = 0
        self.errors = 0
        self.total_tokens = 0
        self.result: dict[str, Any] = {}
        self.has_result = False

    def event(
        self,
        event_type: EventType,
        when: tuple[float, str],
        data: dict[str, Any],
        *,
        hit: bool = False,
    ) -> TraceEvent:
        timestamp, timing = when
        if timing:
            data["timing"] = timing
            if timing == TIMING_UNTIMED:
                self.untimed += 1
            else:
                self.inferred += 1
        event = TraceEvent(event_type=event_type, timestamp=timestamp, data=data)
        if hit:
            self.redacted.append(event)
        self.events.append(event)
        return event

    @staticmethod
    def provenance(message: Mapping[str, Any]) -> dict[str, Any]:
        """Return the context stream of ``message`` and the IDs it came with."""
        parent = _text(message.get("parent_tool_use_id"))
        agent_id = _text(message.get("agent_id"))
        prov: dict[str, Any] = {}
        if parent or agent_id:
            # Every message of a subagent names the tool call that started it;
            # agent_id is missing on older SDK versions.
            prov["context_stream"] = f"sidechain:{parent or agent_id}"
            prov["is_sidechain"] = True
            if parent:
                prov["parent_tool_use_id"] = parent
            if agent_id:
                prov["source_agent_id"] = agent_id
        else:
            prov["context_stream"] = "main"
        uuid = _text(message.get("uuid"))
        if uuid:
            prov["source_uuid"] = uuid
        return prov

    def assistant(
        self,
        message: Mapping[str, Any],
        when: tuple[float, str],
        count_usage: bool,
    ) -> None:
        body = message.get("message")
        if not isinstance(body, Mapping):
            self.skipped["assistant (no message)"] += 1
            return
        prov = self.provenance(message)
        stream = prov["context_stream"]
        content = body.get("content")
        if isinstance(content, list):
            for call in _extract_tool_calls(content):
                data: dict[str, Any] = {
                    "tool_name": _text(call["name"]) or "unknown",
                    "arguments": call["input"],
                    "request_id": call["id"],
                    **prov,
                }
                if isinstance(call["id"], str) and call["id"]:
                    data["tool_use_id"] = call["id"]
                caller = call.get("caller")
                if isinstance(caller, Mapping) and _text(caller.get("type")):
                    data["caller_type"] = caller["type"]
                arguments = call["input"]
                if (
                    call["name"] in _SUBAGENT_TOOLS
                    and isinstance(arguments, Mapping)
                    and _text(arguments.get("subagent_type"))
                ):
                    data["subagent_type"] = arguments["subagent_type"]
                event = self.event(EventType.TOOL_CALL, when, data)
                self.pending.add(_tool_use_key(stream, call["id"]), event)
                self.tool_calls += 1

        text = _extract_text(content)
        error = _text(message.get("error"))
        if error:
            cut, hit = _cut(text or error, self.redact)
            self.event(
                EventType.ERROR, when,
                {"error": cut, "error_type": error, **prov}, hit=hit,
            )
            self.errors += 1
            text = ""

        usage = body.get("usage") if count_usage else None
        if not isinstance(usage, Mapping) or not usage:
            usage = None
        if not text and usage is None:
            return
        data = {"model": _text(body.get("model")) or self.model, **prov}
        message_id = _text(body.get("id"))
        if message_id:
            data["message_id"] = message_id
        stop_reason = _text(body.get("stop_reason"))
        if stop_reason:
            data["stop_reason"] = stop_reason
        hit = False
        if text:
            data["text"], hit = _cut(text, self.redact)
        if usage is not None:
            data["usage"] = dict(usage)
            self.total_tokens += sum(_token_count(usage.get(key)) for key in _TOKEN_KEYS)
            self.llm_requests += 1
        self.event(EventType.ASSISTANT_RESPONSE, when, data, hit=hit)

    def user(self, message: Mapping[str, Any], when: tuple[float, str]) -> None:
        body = message.get("message")
        if not isinstance(body, Mapping):
            self.skipped["user (no message)"] += 1
            return
        prov = self.provenance(message)
        stream = prov["context_stream"]
        content = body.get("content")
        results = _extract_tool_results(content) if isinstance(content, list) else []
        for result in results:
            preview, hit = _cut(result["content"], self.redact)
            data: dict[str, Any] = {
                "tool_use_id": result["tool_use_id"],
                "result": preview,
                "content_preview": preview,
                **({"is_error": True} if result["is_error"] else {}),
                **prov,
            }
            event = self.event(EventType.TOOL_RESULT, when, data, hit=hit)
            call = self.pending.match(_tool_use_key(stream, result["tool_use_id"]))
            if call is not None:
                _link_tool_result(event, call)
                # Results never carry a time in this file, so a duration
                # measured from an inferred time would be made up.
                if event.data.get("timing") or call.data.get("timing"):
                    event.duration_ms = None

        text = _extract_text(content)
        if not text or results:
            return
        # A subagent's task is in its Agent or Task call already, and the SDK
        # adds synthetic and replayed user messages itself. Only the user's
        # own messages to the main agent are prompts.
        if stream != "main":
            self.skipped["user text (subagent)"] += 1
            return
        if message.get("isSynthetic") is True or message.get("isReplay") is True:
            self.skipped["user text (synthetic or replay)"] += 1
            return
        prompt, hit = _cut(text, self.redact)
        self.event(EventType.USER_PROMPT, when, {"prompt": prompt, **prov}, hit=hit)

    def session_result(self, message: Mapping[str, Any]) -> None:
        if self.has_result:
            self.skipped["result (after the first)"] += 1
            return
        self.has_result = True
        subtype = _text(message.get("subtype"))
        is_error = message.get("is_error")
        if subtype:
            self.result["result_subtype"] = subtype
        if isinstance(is_error, bool):
            self.result["is_error"] = is_error
        # The Action fails the step on any result but a success without is_error.
        if subtype == "success" and is_error is not True:
            self.result["status"] = "completed"
        elif subtype or is_error is True:
            self.result["status"] = "error"
        for key, name in (
            ("num_turns", "num_turns"), ("total_cost_usd", "reported_cost_usd"),
            ("duration_ms", "duration_ms"), ("duration_api_ms", "duration_api_ms"),
            ("api_error_status", "api_error_status"),
        ):
            if usable_number(message.get(key)) is not None:
                self.result[name] = message[key]
        for key in ("stop_reason", "terminal_reason"):
            value = _text(message.get(key))
            if value:
                self.result[key] = value
        usage = _scalar_fields(message.get("usage"))
        if usage:
            self.result["result_usage"] = usage
        denials = message.get("permission_denials")
        if isinstance(denials, list):
            self.result["permission_denials"] = len(denials)
            names = [
                denial["tool_name"] for denial in denials
                if isinstance(denial, Mapping) and _text(denial.get("tool_name"))
            ][:_RESULT_ERROR_LIMIT]
            if names:
                self.result["denied_tools"] = names
        errors = message.get("errors")
        if isinstance(errors, list):
            kept: list[str] = []
            for error in errors:
                if len(kept) >= _RESULT_ERROR_LIMIT:
                    self.result["errors_omitted"] = self.result.get("errors_omitted", 0) + 1
                    continue
                text, hit = _cut(error, self.redact)
                if text:
                    kept.append(text)
                if hit:
                    self.result["redacted_errors"] = True
            if kept:
                self.result["errors"] = kept


def import_claude_action(
    path: str | Path,
    store: TraceStore,
    *,
    merge: bool = False,
    parsed: tuple[list[Any], bytes] | None = None,
) -> tuple[str, bool]:
    """Import a Claude Code Action execution file into ``store``; return ``(session_id, written)``.

    Raises ``FileNotFoundError``, ``OSError`` when the file cannot be read,
    and :class:`ClaudeActionFormatError` (a ``ValueError``) when it is not
    an execution file. ``parsed`` is what :func:`sniff_execution_file`
    returned for ``path``, so the file is not read twice. Events are built
    in memory and written together, so a file that fails leaves no partial
    session. ``written`` is False when the session already exists and
    ``merge`` is not set.
    """
    path = _resolve(path)
    messages, raw = parsed if parsed is not None else read_execution_file(path)
    init_index = next(
        index for index, message in enumerate(messages)
        if message.get("type") == "system" and message.get("subtype") == "init"
    )
    init = messages[init_index]

    native_id = _usable_session_id(init.get("session_id"))
    session_id = native_id or f"claude-action-{hashlib.sha256(raw).hexdigest()[:16]}"
    cwd = _text(init.get("cwd"))
    model = _text(init.get("model"))

    usable: list[dict[str, Any] | None] = [
        message if isinstance(message, dict) and not _too_deep(message) else None
        for message in messages
    ]
    # The SDK splits one response into several messages that share its ID and
    # repeat its usage. Count the usage once, on the last of them.
    usage_index: dict[str, int] = {}
    for index, message in enumerate(usable):
        if message is None or message.get("type") != "assistant":
            continue
        body = message.get("message")
        if isinstance(body, dict) and _text(body.get("id")) and body.get("usage"):
            usage_index[body["id"]] = index

    times = _event_times(usable)
    builder = _Builder(store, model)
    for index, (message, when) in enumerate(zip(usable, times)):
        if message is None:
            builder.skipped["(unreadable message)"] += 1
            continue
        kind = _text(message.get("type"))
        if kind == "assistant":
            body = message.get("message")
            message_id = _text(body.get("id")) if isinstance(body, dict) else ""
            builder.assistant(
                message, when, not message_id or usage_index.get(message_id, index) == index,
            )
        elif kind == "user":
            builder.user(message, when)
        elif kind == "result":
            builder.session_result(message)
        elif kind == "system":
            if index == init_index:
                continue
            subtype = _text(message.get("subtype")) or "(no subtype)"
            builder.skipped[f"system/{subtype}"] += 1
        else:
            builder.skipped[kind or "(no type)"] += 1

    observed = [when for when, timing in times if not timing]
    started_at = min(observed) if observed else 0.0
    ended_at = max(observed) if observed else 0.0

    meta = SessionMeta(
        session_id=session_id,
        started_at=started_at,
        ended_at=ended_at,
        agent_name="claude-code",
        command=f"imported from {path.name} (Claude Code GitHub Action)",
        tool_calls=builder.tool_calls,
        llm_requests=builder.llm_requests,
        errors=builder.errors,
        total_tokens=builder.total_tokens,
        conversation_id=native_id,
    )
    if cwd:
        meta.attribution = {"working_dir": cwd}
    duration = usable_number(builder.result.get("duration_ms"))
    if duration is not None:
        meta.total_duration_ms = duration
    elif ended_at > started_at:
        meta.total_duration_ms = (ended_at - started_at) * 1000

    from .hooks import REDACTION_MODE_KEY, REDACTION_OFF, REDACTION_ON

    # Not "provider": readers take that key on session_start as the hook
    # surface that captured the session, and no agent-strace hook ran.
    start_data: dict[str, Any] = {"mode": IMPORT_MODE, "source": SOURCE}
    if cwd:
        start_data["cwd"] = cwd
    if model:
        start_data["model"] = model
    for key, name in (
        ("claude_code_version", "claude_code_version"),
        ("permissionMode", "permission_mode"),
        ("apiKeySource", "api_key_source"),
    ):
        value = _text(init.get(key))
        if value:
            start_data[name] = value
    tools = init.get("tools")
    if isinstance(tools, list):
        names = [tool for tool in tools if isinstance(tool, str) and tool]
        if names:
            start_data["tools"] = names
    servers = init.get("mcp_servers")
    if isinstance(servers, list):
        kept = [
            {"name": server["name"], "status": _text(server.get("status"))}
            for server in servers
            if isinstance(server, Mapping) and _text(server.get("name"))
        ]
        if kept:
            start_data["mcp_servers"] = kept
    start_data[REDACTION_MODE_KEY] = REDACTION_ON if store.redact else REDACTION_OFF

    end_data: dict[str, Any] = {
        "duration_ms": meta.total_duration_ms,
        "tool_calls": meta.tool_calls,
        "llm_requests": meta.llm_requests,
        "total_tokens": meta.total_tokens,
        "source": str(path),
    }
    end_data.update(builder.result)
    if not builder.has_result:
        # The Action writes the file without a result when the SDK throws or
        # ends early, and then fails the step.
        end_data["result"] = "missing"
        end_data["status"] = "error"
    if builder.skipped:
        end_data["skipped_records"] = dict(sorted(builder.skipped.items()))
    if builder.inferred:
        end_data["inferred_times"] = builder.inferred
    if builder.untimed:
        end_data["untimed_events"] = builder.untimed

    events = [
        TraceEvent(event_type=EventType.SESSION_START, timestamp=started_at, data=start_data),
        *builder.events,
        TraceEvent(event_type=EventType.SESSION_END, timestamp=ended_at, data=end_data),
    ]
    for event in events:
        event.session_id = session_id

    if merge:
        store.create_session(meta)
    elif store.create_session(meta, if_missing=True) is None:
        return session_id, False
    for event in builder.redacted:
        event.redacted = True
        sys.stderr.write("agent-strace: redacted secrets from trace event\n")
    store.append_events(session_id, events)
    return session_id, True


def import_summary(events: list[TraceEvent]) -> str:
    """Return the extra lines ``agent-strace import`` prints for a Claude Code Action import.

    Empty for any other session.
    """
    if not events or events[0].event_type != EventType.SESSION_START:
        return ""
    start, end = events[0], events[-1]
    if not isinstance(start.data, dict) or start.data.get("mode") != IMPORT_MODE:
        return ""
    lines = ""
    if (
        end.event_type == EventType.SESSION_END
        and isinstance(end.data, dict)
        and end.data.get("result") == "missing"
    ):
        lines = "  No result message: the run stopped before Claude Code finished\n"
    return lines + import_summary_for(events, IMPORT_MODE)


__all__ = [
    "ClaudeActionFormatError",
    "IMPORT_MODE",
    "SOURCE",
    "import_claude_action",
    "import_summary",
    "looks_like_execution_file",
    "read_execution_file",
    "sniff_execution_file",
]
