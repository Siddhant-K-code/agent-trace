"""Import Claude Code native JSONL session logs.

Claude Code stores session logs as JSONL files in:
    ~/.claude/projects/<encoded-project-path>/<session-id>.jsonl

Each line is a JSON object with fields like:
    type, message, uuid, parentUuid, sessionId, timestamp, etc.

This module parses those logs and converts them into agent-trace's
TraceEvent/SessionMeta format, so they can be replayed, exported,
and analyzed with all existing agent-trace commands. It also routes the
other logs ``agent-strace import`` reads: gh-aw ``aw_session.jsonl`` files,
GitHub Copilot ``events.jsonl`` files, Codex rollouts and Amp thread exports.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import stat
import sys
from pathlib import Path
from typing import Any, Iterator

from .inert import inert
from .models import EventType, SessionMeta, TraceEvent, usable_number, usable_time
from .pairing import KeyedPairer, link_response
from .redact import redact_data
from .store import TraceStore, resolve_trace_dir, validate_session_id
from .transcript_import import transcript_format

# Record types that only a Claude Code transcript writes. A log without one
# is not a Claude transcript, whatever the file is called.
_CLAUDE_RECORD_TYPES = ("user", "assistant", "system", "summary")

# The forms of `agent-strace import`, printed when no path is given. The
# synopsis in docs/commands.md lists the same lines.
IMPORT_USAGE = (
    "agent-strace import <path>",
    "agent-strace import --grade-firewall <aw_session.jsonl|-> [--format text|json]",
    "agent-strace import --discover [--claude-dir DIR] [--copilot-dir DIR] [--codex-dir DIR]",
    "agent-strace import --enrich [--with-text] <events.jsonl>",
    "agent-strace import --entire [CHECKPOINT_ID ...] [--commits RANGE]",
    "agent-strace import --claude-action <claude-execution-output.json>",
)

_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def _token_count(value: object) -> int:
    """Return ``value`` if it is an int >= 0 and not a bool, else 0.

    This is the hook's rule (``hooks._token_count``).
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


# A line nested more than this many levels deep is skipped, the limit
# collector_client.py uses. The store's redactor needs 2 frames per level on
# Python 3.12 and later and 3 on 3.10 and 3.11, so on 3.10 and 3.11 data about
# 328 levels deep fails, after the session is created.
MAX_LINE_DEPTH = 64


def _too_deep(entry: dict[str, Any]) -> bool:
    """Return True if ``entry`` nests objects and arrays more than MAX_LINE_DEPTH levels deep.

    ``entry`` is level 1. The walk uses a stack, not recursion: on 3.12 and
    later, json.loads parses lines far deeper than Python can recurse.
    """
    stack = [(entry, 1)]
    while stack:
        node, depth = stack.pop()
        for child in node.values() if isinstance(node, dict) else node:
            if isinstance(child, (dict, list)):
                if depth == MAX_LINE_DEPTH:
                    return True
                stack.append((child, depth + 1))
    return False


def _redact_text(text: str, redact: bool) -> tuple[str, bool]:
    """Return ``text`` with its secrets redacted when ``redact`` is set, and whether any were.

    Call this on the whole text before cutting it, as the hooks do: a secret
    cut in half no longer matches its pattern, so the store cannot find it.
    """
    if not redact or not text:
        return text, False
    redacted = redact_data(text)
    return redacted, redacted != text


def _usable_session_id(value: object) -> str:
    """Return ``value`` if it is a string the store accepts as a session ID, else ""."""
    if not isinstance(value, str):
        return ""
    try:
        return validate_session_id(value)
    except ValueError:
        return ""


def _resolve(path: str | Path) -> Path:
    try:
        return Path(path).expanduser().resolve()
    except RuntimeError:
        # Python 3.12 and older raise this on a symlink loop.
        return Path(os.path.abspath(Path(path).expanduser()))


class _UnreadableLog(OSError):
    """The session log exists but cannot be opened or read."""


_IMPORT_FORMATS = (
    "Claude Code transcripts, gh-aw aw_session.jsonl files, GitHub Copilot "
    "events.jsonl files, Codex rollouts, Claude Code Action execution files and Amp thread exports"
)


class NotClaudeTranscript(ValueError):
    """No line of the log is a Claude Code transcript record.

    ``format`` is always ``""``: a Codex rollout or a Copilot ``events.jsonl``
    is imported by :mod:`agent_trace.agent_transcript_import` instead.
    """

    def __init__(self, fmt: str = "") -> None:
        self.format = fmt
        super().__init__(
            f"no Claude Code transcript records; import reads {_IMPORT_FORMATS} only"
        )


def _log_lines(path: Path) -> Iterator[str]:
    """Yield the lines of the log. Only errors from opening and reading it are converted."""
    try:
        # A byte that is not UTF-8 becomes a lone surrogate, so one bad line
        # does not stop the read. The caller skips that line.
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            yield from f
    except FileNotFoundError:
        raise FileNotFoundError(f"Session log not found: {path}") from None
    except OSError as e:
        raise _UnreadableLog(e.errno, e.strerror or str(e), e.filename) from e


def _aw_session_record(raw: dict[str, Any]) -> bool:
    """Return whether a log's first record shows a gh-aw aw_session.jsonl file.

    That file starts with a ``session.format`` header. A first record shaped
    like one of its events also counts, so a file that lost its header is
    refused by the aw_session reader, not read as a Claude transcript.
    """
    from .aw_session_import import HEADER_TYPE, looks_like_aw_record

    return raw.get("type") == HEADER_TYPE or looks_like_aw_record(raw)


def _discover(args: argparse.Namespace) -> int:
    from .agent_transcript_import import discover_transcripts

    sessions = discover_claude_sessions(args.claude_dir)
    others = discover_transcripts(
        getattr(args, "copilot_dir", None), getattr(args, "codex_dir", None),
    )
    if not sessions and not others:
        sys.stderr.write("No Claude Code, GitHub Copilot or Codex sessions found.\n")
        return 1

    if sessions:
        sys.stdout.write(f"\nFound {len(sessions)} Claude Code sessions:\n\n")
        for s in sessions:
            sys.stdout.write(
                f"  {inert(s['session_id'][:12]):<12}  {s['size_kb']:>6} KB  {inert(str(s['path']))}\n"
            )
    for fmt, title in (("copilot", "GitHub Copilot sessions"), ("codex", "Codex rollouts")):
        found = [entry for entry in others if entry["format"] == fmt]
        if not found:
            continue
        sys.stdout.write(f"\nFound {len(found)} {title}:\n\n")
        for entry in found:
            where = inert(entry["cwd"]) if entry["cwd"] else inert(str(entry["path"]))
            sys.stdout.write(
                f"  {inert(entry['session_id'][:12]):<12}  {entry['size_kb']:>6} KB  {where}\n"
            )
            if entry["cwd"]:
                sys.stdout.write(f"  {'':12}  {'':>9}  {inert(str(entry['path']))}\n")
    sys.stdout.write("\nImport with: agent-strace import <path-to-session.jsonl>\n")
    return 0


def _enrich(args: argparse.Namespace, store: TraceStore) -> int:
    from .agent_transcript_import import TranscriptImportError, enrich_session

    try:
        session_id, added, notes = enrich_session(
            store, args.path, with_text=bool(getattr(args, "with_text", False)),
        )
    except FileNotFoundError as e:
        sys.stderr.write(f"{e}\n")
        return 1
    except _UnreadableLog as e:
        sys.stderr.write(f"Cannot read session log {args.path}: {e.strerror}\n")
        return 1
    except (TranscriptImportError, ValueError) as e:
        sys.stderr.write(f"Cannot enrich from {args.path}: {e}\n")
        return 1
    noun = "event" if added == 1 else "events"
    sys.stderr.write(f"Enriched session {session_id}: added {added} {noun}\n")
    for note in notes:
        sys.stderr.write(f"  Note: {note}\n")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    """Import a session log (CLI handler): see :data:`_IMPORT_FORMATS`."""
    if getattr(args, "grade_firewall", False) or getattr(args, "format", None) is not None:
        from .aw_session_firewall import cmd_grade_firewall

        return cmd_grade_firewall(args)

    from .agent_transcript_import import import_summary as transcript_summary
    from .amp_import import import_summary as amp_summary
    from .aw_session_import import import_summary
    from .claude_action_import import import_summary as claude_action_summary

    claude_action = getattr(args, "claude_action", None)
    if claude_action is not None:
        other = [flag for flag, value in (
            ("a path", args.path),
            ("--discover", args.discover),
            ("--enrich", getattr(args, "enrich", False)),
            ("--with-text", getattr(args, "with_text", False)),
            ("--entire", getattr(args, "entire", None) is not None),
            ("--commits", getattr(args, "commits", None) is not None),
        ) if value]
        if other:
            sys.stderr.write(
                f"import: --claude-action cannot be combined with {', '.join(other)}\n"
            )
            return 2

    if getattr(args, "entire", None) is not None or getattr(args, "commits", None) is not None:
        from .entire_checkpoint import cmd_import_entire

        return cmd_import_entire(args)

    # Flags that cannot work together are usage errors: exit 2, before the
    # trace store is touched.
    enrich = getattr(args, "enrich", False)
    with_text = getattr(args, "with_text", False)
    if args.discover:
        ignored = [flag for flag, value in (
            ("a path", args.path),
            ("--enrich", enrich),
            ("--with-text", with_text),
        ) if value]
        if ignored:
            sys.stderr.write(f"import: --discover cannot be combined with {', '.join(ignored)}\n")
            return 2
    elif with_text and not enrich:
        sys.stderr.write("import: --with-text needs --enrich\n")
        return 2

    store = TraceStore(args.trace_dir)

    if args.discover:
        return _discover(args)

    if claude_action is not None:
        args.path = claude_action
    elif not args.path:
        sys.stderr.write(f"Usage: {IMPORT_USAGE[0]}\n")
        for line in IMPORT_USAGE[1:]:
            sys.stderr.write(f"       {line}\n")
        return 1

    if enrich:
        return _enrich(args, store)

    try:
        if claude_action is not None:
            from .claude_action_import import import_claude_action

            session_id, written = import_claude_action(claude_action, store)
        else:
            session_id, written = _import_jsonl(args.path, store)
    except FileNotFoundError as e:
        sys.stderr.write(f"{e}\n")
        return 1
    except _UnreadableLog as e:
        sys.stderr.write(f"Cannot read session log {args.path}: {e.strerror}\n")
        return 1
    except ValueError as e:
        sys.stderr.write(f"Cannot import {args.path}: {e}\n")
        return 1

    if not written:
        hint = ""
        try:
            fmt = _first_line_format(args.path)
        except OSError:
            fmt = ""
        if fmt == "copilot":
            hint = (
                "  The Copilot hooks may have captured it. To add the transcript's token usage "
                "and missing tool outcomes:\n"
                f"  agent-strace import --enrich {shlex.quote(str(args.path))}\n"
            )
        elif fmt == "codex":
            hint = "  The Codex hooks may have captured it.\n"
        elif store.load_meta(session_id).agent_name == "amp":
            hint = "  The Amp plugin may have captured it.\n"
        sys.stderr.write(
            f"Session {session_id} is already imported; nothing written.\n"
            f"{hint}"
            f"  To import it again, delete {store.base_dir / session_id} first.\n"
        )
        return 0

    meta = store.load_meta(session_id)
    events = store.load_events(session_id)
    extra = transcript_summary(events) or amp_summary(events)
    if extra:
        counts = f"  {meta.tool_calls} tool calls, {meta.total_tokens} tokens\n"
    else:
        counts = (
            f"  {meta.tool_calls} tool calls, "
            f"{meta.llm_requests} LLM requests, "
            f"{meta.total_tokens} tokens\n"
        )

    sys.stderr.write(
        f"Imported session {session_id}\n"
        f"{counts}"
        f"  {len(events)} events\n"
        f"{extra or import_summary(events) or claude_action_summary(events)}"
        f"  Replay with: agent-strace replay {session_id}\n"
    )
    return 0


def _first_line_format(path: str | Path) -> str:
    from .agent_transcript_import import _first_record

    return transcript_format(_first_record(_resolve(path)))


def _parse_iso_timestamp(ts: object) -> float:
    """Convert an ISO 8601 timestamp to Unix epoch seconds.

    Returns 0.0 for a value that is not a non-empty string, for text that does
    not parse, and for a time that is not a Unix time in seconds, such as a
    time before 1970.
    """
    from datetime import datetime

    if not isinstance(ts, str) or not ts:
        return 0.0
    try:
        # Handle Z suffix
        ts = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ts)
        return usable_time(dt.timestamp()) or 0.0
    except (ValueError, OSError):
        return 0.0


def _extract_tool_calls(content: list[dict]) -> list[dict[str, Any]]:
    """Extract tool_use blocks from message content."""
    calls = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            calls.append(
                {
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "input": block.get("input", {}),
                    "caller": block.get("caller", {}),
                }
            )
    return calls


def _extract_tool_results(content: list[dict]) -> list[dict[str, Any]]:
    """Extract tool_result blocks from message content."""
    results = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_result":
            text_parts = []
            bc = block.get("content", "")
            if isinstance(bc, str):
                text_parts.append(bc)
            elif isinstance(bc, list):
                for sub in bc:
                    if isinstance(sub, dict) and sub.get("type") == "text":
                        text = sub.get("text", "")
                        text_parts.append(text if isinstance(text, str) else "")
            results.append(
                {
                    "tool_use_id": block.get("tool_use_id", ""),
                    "content": "\n".join(text_parts),
                    "is_error": block.get("is_error") is True,
                }
            )
    return results


def _tool_use_key(context_stream: str, tool_use_id: object) -> tuple[str, str] | None:
    """Return the key that pairs a tool_result with its tool_use, if it has one.

    A result pairs only with a call of the same ID in the same context stream,
    so a sidechain's result never takes a call of the main conversation or of
    another sidechain.
    """
    if isinstance(tool_use_id, str) and tool_use_id:
        return (context_stream, tool_use_id)
    return None


def _link_tool_result(result: TraceEvent, call: TraceEvent) -> None:
    """Record on ``result`` that it answers ``call``, as the hooks do."""
    link_response(result, call.event_id, call.timestamp)
    # A line whose timestamp did not parse is stored at 0, and a result
    # stamped before its call has no real duration.
    if not (result.timestamp and call.timestamp) or (result.duration_ms or 0) < 0:
        result.duration_ms = None
    tool_name = call.data.get("tool_name")
    if isinstance(tool_name, str) and tool_name:
        result.data["tool_name"] = tool_name


def _extract_text(content: Any) -> str:
    """Extract text from message content (string or content blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                parts.append(text if isinstance(text, str) else "")
        return "\n".join(parts)
    return ""


def _explicit_sidechain_id(raw: dict[str, Any]) -> str:
    """Return a provider-supplied sidechain identity when one is available."""
    for key in ("agentId", "agent_id", "sidechainId", "sidechain_id"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _is_compaction_summary(raw: dict[str, Any], text: str, pending: bool) -> bool:
    """Recognise Claude Code's synthetic post-compaction user message."""
    if raw.get("isCompactSummary") is True or raw.get("isCompactionSummary") is True:
        return True
    lowered = text.lstrip().lower()
    if lowered.startswith(
        "this session is being continued from a previous conversation that ran out of context"
    ):
        return True
    return pending and bool(text)


def import_jsonl(
    path: str | Path,
    store: TraceStore | None = None,
    trace_dir: str | None = None,
    *,
    merge: bool = False,
    agent_transcripts: bool = True,
) -> str:
    """Import a Claude Code JSONL session log into agent-trace format.

    A gh-aw ``aw_session.jsonl`` file, whose first record is a
    ``session.format`` header, is read by
    :func:`agent_trace.aw_session_import.import_aw_session` instead, a
    GitHub Copilot ``events.jsonl`` or a Codex rollout by
    :func:`agent_trace.agent_transcript_import.import_transcript`, and a
    Claude Code Action execution file, one JSON array, by
    :func:`agent_trace.claude_action_import.import_claude_action`.

    If the store already holds a session with the log's ID, nothing is
    written and that ID is returned, so importing a file again does not
    duplicate its events. With ``merge=True`` the existing session's
    metadata is replaced and this log's events are appended to it instead;
    ``skills --from-claude`` uses this to merge transcripts that share a
    session ID. With ``agent_transcripts=False`` a Copilot ``events.jsonl``,
    a Codex rollout or an Amp thread export raises :class:`NotClaudeTranscript` instead of being
    imported, so ``skills --from-claude`` reads only Claude Code sessions.

    Parameters
    ----------
    path : str or Path
        Path to the .jsonl session file.
    store : TraceStore, optional
        Existing store to import into. Creates one if not provided.
    trace_dir : str, optional
        Directory for trace storage (used if store is None). Defaults to
        ``$AGENT_TRACE_DIR`` when set and non-empty, else ``.agent-traces``.

    Returns
    -------
    str
        The session ID of the imported session.

    Raises
    ------
    FileNotFoundError
        The log does not exist.
    OSError
        The log cannot be opened or read.
    NotClaudeTranscript
        A ``ValueError``: no line is a Claude Code transcript record, and
        the log is no other format import reads. Nothing is written.
    TranscriptImportError
        A ``ValueError``: the log is a Copilot ``events.jsonl`` or a Codex
        rollout that cannot be imported, such as a Codex Guardian review
        thread. Nothing is written.
    AwSessionFormatError
        A ``ValueError``: the log is an aw_session file whose
        ``session.format`` header is missing, malformed, or names a version
        this agent-strace cannot read. Nothing is written.
    ValueError
        Neither the log nor its file name holds a usable session ID, or the
        store refuses the session.
    """
    if store is None:
        store = TraceStore(resolve_trace_dir(trace_dir))
    return _import_jsonl(path, store, merge=merge, agent_transcripts=agent_transcripts)[0]


def _import_jsonl(
    path: str | Path, store: TraceStore, *, merge: bool = False,
    agent_transcripts: bool = True,
) -> tuple[str, bool]:
    """Import ``path`` into ``store``; returns ``(session_id, written)``.

    Events are built in memory and written only after the whole log has been
    converted, so a log that fails to parse leaves no partial session behind.
    """
    from .claude_action_import import import_claude_action, sniff_execution_file

    path = _resolve(path)
    parsed = sniff_execution_file(path)
    if parsed is not None:
        return import_claude_action(path, store, merge=merge, parsed=parsed)

    if agent_transcripts:
        from .amp_import import import_amp_thread, sniff_amp_export

        thread = sniff_amp_export(path)
        if thread is not None:
            return import_amp_thread(path, store, merge=merge, thread=thread)

    # First pass: extract metadata from first entry
    session_id = ""
    cwd = ""
    extra_meta: dict[str, str] = {}
    first_ts = 0.0
    last_ts = 0.0
    entries: list[dict[str, Any]] = []
    first_record = True
    other_format = ""
    aw_session = False
    claude_records = False

    for line in _log_lines(path):
        line = line.strip()
        if not line:
            continue
        try:
            line.encode("utf-8")
        except UnicodeEncodeError:
            continue  # Not UTF-8, such as a last line cut mid-character.
        try:
            raw = json.loads(line)
        except (ValueError, RecursionError):
            continue  # Not JSON, nested too deep, or a number too long to convert.
        if not isinstance(raw, dict) or _too_deep(raw):
            continue

        if first_record:
            first_record = False
            aw_session = _aw_session_record(raw)
            if aw_session:
                break
            other_format = transcript_format(raw)
            if other_format:
                break
        if raw.get("type") in _CLAUDE_RECORD_TYPES:
            claude_records = True

        # Skip queue operations
        if raw.get("type") in ("queue-operation",):
            continue

        entries.append(raw)

        ts = _parse_iso_timestamp(raw.get("timestamp", ""))
        if first_ts == 0.0 and ts > 0:
            first_ts = ts
        if ts > 0:
            last_ts = ts

        if not cwd and isinstance(raw.get("cwd"), str):
            cwd = raw["cwd"]

        if not session_id:
            session_id = _usable_session_id(raw.get("sessionId"))
            extra_meta["git_branch"] = raw.get("gitBranch", "")
            extra_meta["version"] = raw.get("version", "")

    if aw_session:
        from .aw_session_import import import_aw_session

        return import_aw_session(path, store, merge=merge)

    if other_format and not agent_transcripts:
        raise NotClaudeTranscript()
    if other_format:
        from .agent_transcript_import import import_transcript

        return import_transcript(path, store, other_format, merge=merge)

    # Refused before the file-name fallback, so a log that is not a Claude
    # transcript never becomes a session named after its file, like "events".
    if not claude_records:
        raise NotClaudeTranscript()

    # Only Claude's own sessionId becomes gen_ai.conversation.id; the file-name
    # fallback below is not a native conversation ID.
    conversation_id = session_id
    if not session_id:
        session_id = _usable_session_id(path.stem)
    if not session_id:
        raise ValueError("no usable session ID in the log or the file name")

    # Create session
    meta = SessionMeta(
        session_id=session_id,
        started_at=first_ts,
        agent_name="claude-code",
        command=f"imported from {path.name} (branch: {extra_meta.get('git_branch', '')}, v{extra_meta.get('version', '')})",
        conversation_id=conversation_id,
    )
    events: list[TraceEvent] = []

    # Always open the session, since a session_end is always written below.
    start_data: dict[str, Any] = {"mode": "claude-jsonl-import", "provider": "claude"}
    if cwd:
        start_data["cwd"] = cwd
    events.append(
        TraceEvent(
            event_type=EventType.SESSION_START,
            timestamp=first_ts,
            session_id=meta.session_id,
            data=start_data,
        ),
    )

    # UUID ancestry keeps separate Claude sidechains separate even when the
    # source version does not include an explicit agentId on every entry.
    stream_by_uuid: dict[str, str] = {}
    # Events whose text was redacted before it was cut. The store cannot flag
    # them itself when the cut lands inside a redaction marker.
    redacted_events: list[TraceEvent] = []
    pending_compaction: set[str] = set()
    pending_context: dict[str, str] = {}
    # tool_use calls that no tool_result has answered yet, by _tool_use_key.
    pending_calls: KeyedPairer[TraceEvent] = KeyedPairer()

    # Claude Code writes one line per content block of a response, and each
    # line repeats the response's usage. Count it once, on the last line.
    usage_line: dict[str, int] = {}
    for index, raw in enumerate(entries):
        msg = raw.get("message")
        if raw.get("type") != "assistant" or not isinstance(msg, dict):
            continue
        message_id = msg.get("id")
        usage = msg.get("usage")
        if (
            isinstance(message_id, str) and message_id
            and isinstance(usage, dict) and usage
        ):
            usage_line[message_id] = index

    # Second pass: convert entries to TraceEvents
    for index, raw in enumerate(entries):
        entry_type = raw.get("type", "")
        ts = _parse_iso_timestamp(raw.get("timestamp", ""))
        msg = raw.get("message", {})
        if not isinstance(msg, dict):
            msg = {}

        content = msg.get("content", "")
        usage = msg.get("usage", {})
        if not isinstance(usage, dict):
            usage = {}
        message_id = msg.get("id")
        usage_deferred = (
            isinstance(message_id, str) and usage_line.get(message_id, index) != index
        )
        if usage_deferred:
            usage = {}
        model = msg.get("model", "")
        is_sidechain = raw.get("isSidechain") is True
        raw_uuid = raw.get("uuid", "")
        if not isinstance(raw_uuid, str):
            raw_uuid = ""
        # Claude Code writes "parentUuid": null on the first entry of a conversation.
        parent_uuid = raw.get("parentUuid", "")
        if not isinstance(parent_uuid, str):
            parent_uuid = ""
        if is_sidechain:
            explicit_id = _explicit_sidechain_id(raw)
            inherited = stream_by_uuid.get(parent_uuid, "")
            if explicit_id:
                context_stream = f"sidechain:{explicit_id}"
            elif inherited and inherited != "main":
                context_stream = inherited
            else:
                context_stream = f"sidechain:{raw_uuid or parent_uuid or 'unknown'}"
        else:
            context_stream = "main"
        if raw_uuid:
            stream_by_uuid[raw_uuid] = context_stream

        provenance: dict[str, Any] = {"context_stream": context_stream}
        if is_sidechain:
            provenance["is_sidechain"] = True
        if raw_uuid:
            provenance["source_uuid"] = raw_uuid
        if parent_uuid:
            provenance["source_parent_uuid"] = parent_uuid
        explicit_id = _explicit_sidechain_id(raw)
        if explicit_id:
            provenance["source_agent_id"] = explicit_id

        # User entry
        if entry_type == "user":
            text = _extract_text(content)

            # Check for tool results in user messages
            if isinstance(content, list):
                tool_results = _extract_tool_results(content)
                for tr in tool_results:
                    _c, hit = _redact_text(tr["content"], store.redact)
                    preview = (_c[:2000] + "..." if len(_c) > 2000 else _c) if _c else ""
                    event = TraceEvent(
                        event_type=EventType.TOOL_RESULT,
                        timestamp=ts,
                        session_id=meta.session_id,
                        data={
                            "tool_use_id": tr["tool_use_id"],
                            # The text under the key the hooks and the
                            # exporters use, and under the key earlier
                            # imports wrote.
                            "result": preview,
                            "content_preview": preview,
                            **({"is_error": True} if tr["is_error"] else {}),
                            **provenance,
                        },
                    )
                    call = pending_calls.match(
                        _tool_use_key(context_stream, tr["tool_use_id"]),
                    )
                    if call is not None:
                        _link_tool_result(event, call)
                    if hit:
                        redacted_events.append(event)
                    events.append(event)

                # Also check toolUseResult — only if no content-block tool_results
                # were already emitted to avoid duplicate TOOL_RESULT events.
                tr_data = raw.get("toolUseResult")
                if tr_data and isinstance(tr_data, dict) and not tool_results:
                    stdout = tr_data.get("stdout", "")
                    if not isinstance(stdout, str):
                        stdout = ""
                    stderr = tr_data.get("stderr", "")
                    if not isinstance(stderr, str):
                        stderr = ""
                    if stdout or stderr:
                        stdout, out_hit = _redact_text(stdout, store.redact)
                        stderr, err_hit = _redact_text(stderr, store.redact)
                        result_text = stdout[:500]
                        if stderr:
                            result_text += f" [stderr: {stderr[:200]}]"
                        event = TraceEvent(
                            event_type=EventType.TOOL_RESULT,
                            timestamp=ts,
                            session_id=meta.session_id,
                            data={
                                "result": result_text,
                                "content_types": ["text"],
                                **provenance,
                            },
                        )
                        if out_hit or err_hit:
                            redacted_events.append(event)
                        events.append(event)

            if text and not text.startswith("{"):
                is_summary = _is_compaction_summary(
                    raw, text, context_stream in pending_compaction,
                )
                prompt, hit = _redact_text(text, store.redact)
                prompt_data: dict[str, Any] = {
                    "prompt": prompt[:2000],
                    **provenance,
                }
                if is_summary:
                    prompt_data.update({
                        "is_compaction_summary": True,
                        "context_summary": text,
                    })
                    pending_context[context_stream] = text
                    pending_compaction.discard(context_stream)
                event = TraceEvent(
                    event_type=EventType.USER_PROMPT,
                    timestamp=ts,
                    session_id=meta.session_id,
                    data=prompt_data,
                )
                if hit:
                    redacted_events.append(event)
                events.append(event)

        # Assistant entry
        elif entry_type == "assistant":
            text = _extract_text(content)

            # Extract tool calls
            if isinstance(content, list):
                tool_calls = _extract_tool_calls(content)
                for tc in tool_calls:
                    tool_data: dict[str, Any] = {
                        "tool_name": tc["name"],
                        "arguments": tc["input"],
                        "request_id": tc["id"],
                        **provenance,
                    }
                    # The model's ID for the call, under the hooks' key.
                    if isinstance(tc["id"], str) and tc["id"]:
                        tool_data["tool_use_id"] = tc["id"]
                    caller = tc.get("caller", {})
                    if isinstance(caller, dict) and caller.get("type"):
                        tool_data["caller_type"] = caller["type"]
                    # Extract subagent info from Agent tool
                    if tc["name"] == "Agent":
                        inp = tc["input"]
                        if isinstance(inp, dict) and inp.get("subagent_type"):
                            tool_data["subagent_type"] = inp["subagent_type"]

                    event = TraceEvent(
                        event_type=EventType.TOOL_CALL,
                        timestamp=ts,
                        session_id=meta.session_id,
                        data=tool_data,
                    )
                    events.append(event)
                    pending_calls.add(_tool_use_key(context_stream, tc["id"]), event)
                    meta.tool_calls += 1

            # Log assistant text whenever present, including messages that also
            # contain tool calls (Claude Code often emits reasoning text alongside
            # a tool_use block in the same message).
            if text or usage:
                hit = False
                response_data: dict[str, Any] = {
                    "model": model,
                    **provenance,
                }
                if isinstance(message_id, str) and message_id:
                    response_data["message_id"] = message_id
                stop_reason = msg.get("stop_reason")
                if isinstance(stop_reason, str) and stop_reason:
                    response_data["stop_reason"] = stop_reason
                if text:
                    response_text, hit = _redact_text(text, store.redact)
                    response_data["text"] = response_text[:2000]
                if isinstance(usage, dict) and usage:
                    response_data["usage"] = dict(usage)
                # A post-compaction summary belongs with the response's usage.
                summary = (
                    "" if usage_deferred else pending_context.pop(context_stream, "")
                )
                if summary:
                    response_data["context_summary"] = summary
                event = TraceEvent(
                    event_type=EventType.ASSISTANT_RESPONSE,
                    timestamp=ts,
                    session_id=meta.session_id,
                    data=response_data,
                )
                if hit:
                    redacted_events.append(event)
                events.append(event)

            # Track token usage
            if usage:
                meta.total_tokens += sum(_token_count(usage.get(key)) for key in _TOKEN_KEYS)
                meta.llm_requests += 1

        # System entry (e.g., turn duration)
        elif entry_type == "system":
            subtype = raw.get("subtype", "")
            if not isinstance(subtype, str):
                subtype = ""
            if subtype == "turn_duration":
                duration_ms = raw.get("durationMs", 0)
                if usable_number(duration_ms):
                    total = meta.total_duration_ms + duration_ms
                    # Skip a duration that would make the total too large to store.
                    if usable_number(total) is not None:
                        meta.total_duration_ms = total
            elif subtype in {"compact_boundary", "compaction_boundary"}:
                summary = _extract_text(raw.get("content", ""))
                if not summary:
                    summary = _extract_text(msg.get("content", ""))
                if summary:
                    pending_context[context_stream] = summary
                    pending_compaction.discard(context_stream)
                else:
                    pending_compaction.add(context_stream)

    # Finalize session
    meta.ended_at = last_ts if last_ts > 0 else meta.started_at
    if meta.total_duration_ms == 0 and meta.ended_at > meta.started_at:
        meta.total_duration_ms = (meta.ended_at - meta.started_at) * 1000

    # Add session end event
    events.append(
        TraceEvent(
            event_type=EventType.SESSION_END,
            timestamp=meta.ended_at,
            session_id=meta.session_id,
            data={
                "duration_ms": meta.total_duration_ms,
                "tool_calls": meta.tool_calls,
                "llm_requests": meta.llm_requests,
                "total_tokens": meta.total_tokens,
                "source": str(path),
            },
        ),
    )
    if merge:
        store.create_session(meta)
    elif store.create_session(meta, if_missing=True) is None:
        return meta.session_id, False
    for event in redacted_events:
        event.redacted = True
        sys.stderr.write("agent-strace: redacted secrets from trace event\n")
    store.append_events(meta.session_id, events)
    return meta.session_id, True


def discover_claude_sessions(
    claude_dir: str | Path = "~/.claude",
) -> list[dict[str, Any]]:
    """Discover all Claude Code session JSONL files.

    Parameters
    ----------
    claude_dir : str or Path
        Claude config directory (default: ~/.claude).

    Returns
    -------
    list[dict]
        List of session info dicts with 'path', 'session_id' and 'size_kb'.
        No project folder is given: Claude Code turns every '/' in it into
        '-' in the directory name, so a folder with a '-' cannot be read back.
    """
    projects_dir = _resolve(claude_dir) / "projects"
    try:
        project_dirs = sorted(projects_dir.iterdir())
    except OSError:
        return []

    sessions = []
    for project_dir in project_dirs:
        try:
            if not project_dir.is_dir():
                continue
            jsonl_files = sorted(project_dir.glob("*.jsonl"))
        except OSError:
            continue

        for jsonl_file in jsonl_files:
            try:
                st = jsonl_file.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            # Claude Code names files <session-uuid>.jsonl, so the stem is the ID.
            sessions.append(
                {
                    "path": jsonl_file,
                    "session_id": jsonl_file.stem,
                    "size_kb": st.st_size // 1024,
                }
            )

    return sessions
