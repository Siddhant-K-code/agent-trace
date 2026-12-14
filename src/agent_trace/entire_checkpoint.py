"""Read Entire checkpoints as agent-trace sessions.

Entire (entireio/cli) stores each checkpoint in git: a parentless commit
under ``refs/entire/checkpoints/<shard>/<id>``, or a directory on the legacy
``entire/checkpoints/v1`` branch. A commit links to it with an
``Entire-Checkpoint: <id>`` trailer. This module reads the checkpoint's
metadata, compact transcript (format v1) and prompts with git alone, and maps
them to agent-trace events, so ``review``, ``share`` and ``cognitive-debt``
can use them. It needs no Entire account, no network and no LLM.

It never reads ``full.jsonl``, the agent's native transcript, which can hold
the system prompt and account identifiers. Every string is scrubbed of the
project root and home directories, and secret redaction runs before any text
is trimmed.

A session is named as agent-strace hooks and transcript imports name it: the
first 16 characters of the agent's own session ID. ``health`` grades it with
the ``entire`` capture-matrix entry, so its evidence is partial at best.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import hashlib
import json
import re
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Sequence

from .agent_transcript_import import _conversation_id
from .agent_transcript_import import _json_object as _json_line
from .external_evidence import (
    ENTIRE_FETCH_REFSPEC,
    ENTIRE_V1_BRANCH,
    MAX_COMMITS,
    ExternalEvidenceError,
    _git,
    entire_checkpoints,
    entire_ref_spellings,
    is_checkpoint_id,
    read_commits,
    validate_range,
)
from .failures import count_session_errors
from .fileutil import split_lf_lines
from .inert import inert
from .jsonl_import import _usable_session_id
from .models import EventType, SessionMeta, TraceEvent
from .pairing import link_response
from .redact import redact_data_with_status, redact_value, redaction_enabled
from .stated_purpose import normalise_intent
from .store import TraceStore, refusal_reason
from .transcript_import import _timestamp

COMPACT_VERSION = 1
SESSION_PREFIX = "entire-"
# The session_start mode the reader writes, and the capture-matrix entry that
# health applies to a session that carries it.
ENTIRE_MODE = "entire-checkpoint"
ENTIRE_PROVIDER = "entire"
# The source of a file_write event made from a checkpoint's files_touched list:
# a file the checkpoint names, not a write seen by a tool call.
FILES_TOUCHED_SOURCE = "entire files_touched"
# Where the session_start "timestamps" field says event times came from.
TIMESTAMP_SOURCES = ("transcript", "checkpoint_created_at", "import_time")
PROMPT_SEPARATOR = "\n\n---\n\n"
SHORT_SHA = 12

MAX_BLOB_BYTES = 64 * 1024 * 1024
# What one read may take from git in total, so many session directories that
# name one large blob cannot multiply the work.
MAX_READ_BYTES = 512 * 1024 * 1024
MAX_SESSIONS_PER_CHECKPOINT = 64
MAX_PROMPT_CHARS = 16_000
MAX_TEXT_CHARS = 2_000
RESULT_HEAD_CHARS = 2_000
RESULT_TAIL_CHARS = 6_000
MAX_ANCHORS = 1_000

_ROOT_MATCHES_PER_PATH = 8
_SESSION_ID_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_ANCHOR_PART = re.compile(r"[A-Za-z0-9._-]{1,128}")
# Older Entire versions prefix the agent's session ID with the date.
_DATED_SESSION_ID = re.compile(r"^\d{4}-\d{2}-\d{2}-(.+)$")
# Wrappers Entire's compact converter strips from user text. Stripped again in
# case a transcript was written by an older converter.
_STRIPPED_NAMES = (
    r"(ide_[a-z_]+|system-reminder|command-name|command-message|command-args|"
    r"local-command-stdout|local-command-caveat)"
)
_STRIPPED_OPEN = re.compile(_STRIPPED_NAMES + r"\b")
_STRIPPED_CLOSE = re.compile("</" + _STRIPPED_NAMES + ">")
_UNWRAPPED_TAGS = re.compile(r"</?user_query>")
# Text an agent CLI injects as a user turn: environment, instructions, skills.
_INJECTED_PREFIXES = (
    "<environment_context>",
    "<permissions",
    "<collaboration_mode>",
    "<skills_instructions>",
    "<apps_instructions>",
    "<plugins_instructions>",
    "<recommended_plugins>",
    "<user_action>",
    "<subagent_notification>",
    "<turn_aborted>",
    "# AGENTS.md",
)
_HOME_PATTERNS = (
    re.compile(r"/Users/[^/\s\"'`<>]+"),
    re.compile(r"/home/[^/\s\"'`<>]+"),
    # Windows paths are case-insensitive: C:\users\alice is a home directory too.
    re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s\"'`<>]+", re.IGNORECASE),
)
_ENTIRE_MARKER = re.compile(r"\bREDACTED\b|\[REDACTED_[A-Z_]+\]")
_PATH_INPUT_KEYS = ("file_path", "path", "filePath", "notebook_path")


class EntireCheckpointError(ValueError):
    """A checkpoint or range cannot be read."""


# ---------------------------------------------------------------------------
# Git reading
# ---------------------------------------------------------------------------

class _Budget:
    """The bytes one read may still take from git."""

    def __init__(self) -> None:
        self.left = MAX_READ_BYTES

    def charge(self, size: int) -> None:
        if size > self.left:
            raise EntireCheckpointError(
                f"the checkpoints read are over {MAX_READ_BYTES} bytes in total"
            )
        self.left -= size


def _blob(rev: str, path: str, cwd: str | None, budget: _Budget | None = None) -> str | None:
    """Return a blob's text, or None when it is missing.

    A blob over the size cap, or over what the budget has left, is an error.
    """
    size = _git(["cat-file", "-s", f"{rev}:{path}"], cwd)
    if size is None:
        return None
    try:
        size_bytes = int(size.strip())
    except ValueError:
        return None
    if size_bytes > MAX_BLOB_BYTES:
        raise EntireCheckpointError(f"{path} in checkpoint is over {MAX_BLOB_BYTES} bytes")
    if budget is not None:
        budget.charge(size_bytes)
    return _git(["cat-file", "blob", f"{rev}:{path}"], cwd)


def _json_object(text: str | None) -> dict[str, Any] | None:
    """Parse a JSON object, as transcript imports do: None when too deep."""
    return None if text is None else _json_line(text)


def _v1_heads(cwd: str | None) -> list[str]:
    out = _git(["for-each-ref", "--format=%(refname)", "refs/heads/", "refs/remotes/"], cwd)
    if out is None:
        return []
    suffix = "/" + ENTIRE_V1_BRANCH
    local = f"refs/heads/{ENTIRE_V1_BRANCH}"
    names = [line for line in out.split("\n") if line == local or (
        line.startswith("refs/remotes/") and line.endswith(suffix)
    )]
    return sorted(names, key=lambda name: name != local)


def locate_checkpoint(checkpoint_id: str, cwd: str | None = None) -> tuple[str, str, str] | None:
    """Return ``(backend, commit, path prefix)`` for a checkpoint in this clone, or None.

    The git-refs backend is tried first, with the shard in any case, then the
    legacy v1 branch, local before remote-tracking.
    """
    if not is_checkpoint_id(checkpoint_id):
        raise EntireCheckpointError(f"not an Entire checkpoint ID: {checkpoint_id!r}")
    for ref in entire_ref_spellings(checkpoint_id):
        sha = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd)
        if sha and _git(["cat-file", "-e", f"{sha.strip()}:metadata.json"], cwd) is not None:
            return "git-refs", sha.strip(), ""
    prefix = f"{checkpoint_id[:2]}/{checkpoint_id[2:]}/"
    for head in _v1_heads(cwd):
        sha = _git(["rev-parse", "--verify", "--quiet", f"{head}^{{commit}}"], cwd)
        if sha and _git(["cat-file", "-e", f"{sha.strip()}:{prefix}metadata.json"], cwd) is not None:
            return "git-branch", sha.strip(), prefix
    return None


@dataclass
class CheckpointSession:
    """One agent session's part of one checkpoint."""

    index: int
    metadata: dict[str, Any]
    lines: list[dict[str, Any] | None]
    start: int | None
    prompts: list[str]
    unsupported_lines: int = 0

    @property
    def session_id(self) -> str:
        value = self.metadata.get("session_id")
        return value if isinstance(value, str) else ""

    def own_lines(self) -> list[dict[str, Any] | None]:
        return self.lines[self.start or 0:]


@dataclass
class Checkpoint:
    checkpoint_id: str
    backend: str
    summary: dict[str, Any]
    sessions: list[CheckpointSession]
    skipped_sessions: int = 0


def _session_dirs(rev: str, prefix: str, cwd: str | None) -> list[int]:
    tree = f"{rev}:{prefix}" if prefix else f"{rev}:"
    out = _git(["ls-tree", "--name-only", tree], cwd)
    if out is None:
        return []
    return sorted(int(name) for name in out.split("\n") if name.isascii() and name.isdigit())


def _compact_lines(text: str | None) -> tuple[list[dict[str, Any] | None], int]:
    """Parse a compact transcript. Keep one slot per line so slice offsets hold."""
    if text is None:
        return [], 0
    lines: list[dict[str, Any] | None] = []
    unsupported = 0
    raw = split_lf_lines(text)
    if raw and raw[-1] == "":
        raw.pop()
    for line in raw:
        value = _json_object(line) if line.strip() else None
        if value is not None and value.get("v") != COMPACT_VERSION:
            unsupported += 1
            value = None
        lines.append(value)
    return lines, unsupported


def read_checkpoint(
    checkpoint_id: str, cwd: str | None = None, budget: _Budget | None = None,
) -> Checkpoint | None:
    """Read a checkpoint from this clone. Return None when it is not here."""
    found = locate_checkpoint(checkpoint_id, cwd)
    if found is None:
        return None
    backend, rev, prefix = found
    summary = _json_object(_blob(rev, prefix + "metadata.json", cwd, budget))
    if summary is None:
        raise EntireCheckpointError(f"checkpoint {checkpoint_id}: metadata.json is not a JSON object")
    checkpoint = Checkpoint(checkpoint_id, backend, summary, [])
    indexes = _session_dirs(rev, prefix, cwd)
    if len(indexes) > MAX_SESSIONS_PER_CHECKPOINT:
        # Reading some of them would assess incomplete evidence without a word.
        raise EntireCheckpointError(
            f"checkpoint {checkpoint_id}: {len(indexes)} session directories, "
            f"more than the {MAX_SESSIONS_PER_CHECKPOINT} read"
        )
    for index in indexes:
        base = f"{prefix}{index}/"
        metadata = _json_object(_blob(rev, base + "metadata.json", cwd, budget))
        if metadata is None:
            continue
        kind = metadata.get("kind")
        if isinstance(kind, str) and kind:
            checkpoint.skipped_sessions += 1
            continue
        lines, unsupported = _compact_lines(_blob(rev, base + "transcript.jsonl", cwd, budget))
        prompt_text = _blob(rev, base + "prompt.txt", cwd, budget) or ""
        prompts = [part for part in prompt_text.split(PROMPT_SEPARATOR) if part.strip()]
        start = metadata.get("compact_transcript_start")
        if not (isinstance(start, int) and not isinstance(start, bool) and start >= 0):
            start = None
        checkpoint.sessions.append(CheckpointSession(
            index, metadata, lines, start, prompts, unsupported,
        ))
    return checkpoint


# ---------------------------------------------------------------------------
# Mapping to agent-trace events
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LinkedCheckpoint:
    """A checkpoint named by ``Entire-Checkpoint`` trailers in a commit range."""

    checkpoint_id: str
    commits: tuple[str, ...]
    author_email: str


@dataclass
class ImportedSession:
    meta: SessionMeta
    events: list[TraceEvent]
    checkpoint_ids: list[str]
    entire_session_id: str
    # True when the checkpoint carries no timestamp, so the read time stands in.
    undated: bool = False


@dataclass
class EntireRead:
    """What reading a range or a list of checkpoints produced."""

    sessions: list[ImportedSession] = field(default_factory=list)
    found: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    unreadable: list[tuple[str, str]] = field(default_factory=list)
    skipped_sessions: int = 0
    unsupported_lines: int = 0
    duplicate_sessions: int = 0

    def notes(self) -> list[str]:
        notes: list[str] = []
        if self.missing:
            notes.append(
                f"{len(self.missing)} Entire checkpoint(s) not in this clone: "
                f"{', '.join(self.missing)}. Fetch them with "
                f"git fetch origin '{ENTIRE_FETCH_REFSPEC}'."
            )
        if self.unreadable:
            notes.append(
                f"Skipped {len(self.unreadable)} Entire checkpoint(s) that could not be read: "
                + "; ".join(f"{checkpoint_id} ({reason})" for checkpoint_id, reason in self.unreadable)
                + "."
            )
        if self.skipped_sessions:
            notes.append(
                f"Skipped {self.skipped_sessions} Entire session(s) that are not agent "
                "work sessions, such as entire review runs."
            )
        if self.duplicate_sessions:
            notes.append(
                f"Skipped {self.duplicate_sessions} Entire session(s) whose agent-trace "
                "session ID, the first 16 characters of the agent's session ID, another "
                "session read already has."
            )
        if self.unsupported_lines:
            notes.append(
                f"Skipped {self.unsupported_lines} transcript line(s) that are not "
                f"compact transcript v{COMPACT_VERSION}."
            )
        return notes


def _strip_wrappers(text: str) -> str:
    """Remove each wrapper tag and its content; leave a tag that is never closed.

    The first closing tag after an opening tag ends it, as a lazy regex would.
    Linear in the text, so an opening tag repeated with no close is cheap.
    """
    closes: dict[str, list[int]] = {}
    for match in _STRIPPED_CLOSE.finditer(text):
        closes.setdefault(match.group(1), []).append(match.start())
    if not closes:
        return text
    kept: list[str] = []
    done = search = 0
    tag_end = -1
    while True:
        start = text.find("<", search)
        if start < 0:
            break
        search = start + 1
        name = _STRIPPED_OPEN.match(text, search)
        if name is None or name.group(1) not in closes:
            continue
        if tag_end < name.end():
            tag_end = text.find(">", name.end())
            if tag_end < 0:
                break
        positions = closes[name.group(1)]
        index = bisect.bisect_left(positions, tag_end + 1)
        if index == len(positions):
            continue
        kept.append(text[done:start])
        done = search = positions[index] + len(name.group(1)) + 3
    kept.append(text[done:])
    return "".join(kept)


def clean_prompt(text: str) -> str:
    """Return the user's own words, or "" for text an agent CLI injected."""
    value = _UNWRAPPED_TAGS.sub("", _strip_wrappers(text)).strip()
    if not value:
        return ""
    if value.startswith(_INJECTED_PREFIXES):
        return ""
    if "<INSTRUCTIONS>" in value and "AGENTS.md instructions" in value:
        return ""
    return value


class _Scrubber:
    """Rewrite local paths and redact secrets in event data."""

    def __init__(self, root: str, redact: bool) -> None:
        self.root = root.rstrip("/\\")
        self.redact = redact

    def text(self, value: str) -> str:
        if self.root:
            for root in dict.fromkeys((self.root, self.root.replace("/", "\\"))):
                value = value.replace(root + "/", "").replace(root + "\\", "")
                value = value.replace(root, ".")
        for pattern in _HOME_PATTERNS:
            value = pattern.sub("~", value)
        return value

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            scrubbed: dict[Any, Any] = {}
            # The next suffix to try per scrubbed name, so many keys that scrub
            # to one name (/home/a/x.py, /home/b/x.py) take linear time.
            suffixes: dict[Any, int] = {}
            for key, item in value.items():
                name = self.key(key) if isinstance(key, str) else key
                unique = name
                if unique in scrubbed:
                    suffix = suffixes.get(name, 2)
                    unique = f"{name} ({suffix})"
                    while unique in scrubbed:
                        suffix += 1
                        unique = f"{name} ({suffix})"
                    suffixes[name] = suffix + 1
                scrubbed[unique] = self.value(item)
            return scrubbed
        return value

    def key(self, key: str) -> str:
        """Scrub a dict key; keys can hold paths or secrets (a map of file to diff)."""
        key = self.text(key)
        return redact_value(key) if self.redact else key

    def meta(self, value: str) -> str:
        """Scrub a string that goes to meta.json, which event redaction does not cover."""
        return self.key(value)

    def data(self, data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Return scrubbed data and whether any redaction marker is in it."""
        scrubbed = self.value(data)
        changed = False
        if self.redact:
            scrubbed, changed = redact_data_with_status(scrubbed)
        marked = bool(_ENTIRE_MARKER.search(json.dumps(scrubbed, ensure_ascii=False)))
        return scrubbed, changed or marked


def _absolute_paths(lines: Sequence[dict[str, Any] | None]) -> list[str]:
    paths: list[str] = []
    for line in lines:
        for block in _blocks(line):
            if block.get("type") != "tool_use":
                continue
            inputs = block.get("input")
            if isinstance(inputs, dict):
                for key in _PATH_INPUT_KEYS:
                    if isinstance(inputs.get(key), str):
                        paths.append(inputs[key])
                for change in _list(inputs.get("changes")):
                    if isinstance(change, dict) and isinstance(change.get("path"), str):
                        paths.append(change["path"])
            result = block.get("result")
            if isinstance(result, dict):
                info = result.get("file")
                if isinstance(info, dict) and isinstance(info.get("filePath"), str):
                    paths.append(info["filePath"])
    return [path.replace("\\", "/") for path in paths if path.startswith("/") or re.match(
        r"^[A-Za-z]:[\\/]", path,
    )]


def infer_root(lines: Sequence[dict[str, Any] | None], files_touched: Sequence[str]) -> str:
    """Return the project root, from absolute tool paths that end in a touched file.

    Codex results carry the command's working directory, used when no file
    path matches.
    """
    votes: Counter[str] = Counter()
    # A trie of each touched path's components, last first, so a tool path is
    # matched against every touched path in one walk of its own components.
    # A node that ends a touched path holds (first position, count) in it.
    trie: dict[Any, Any] = {}
    for position, path in enumerate(files_touched):
        rel = path.strip("/") if isinstance(path, str) else ""
        if not rel:
            continue
        node = trie
        for part in reversed(rel.split("/")):
            node = node.setdefault(part, {})
        first, count = node.get(None, (position, 0))
        node[None] = (first, count + 1)
    for path in _absolute_paths(lines):
        parts = path.split("/")
        matches: list[tuple[int, int, int]] = []
        node = trie
        for depth in range(1, len(parts)):
            node = node.get(parts[-depth])
            if node is None:
                break
            if None in node:
                first, count = node[None]
                matches.append((first, depth, count))
        # Vote in files_touched order, so a tie keeps going to the same root.
        # A real path ends in a few touched paths; the cap bounds the roots
        # built from one made-up path that ends in thousands.
        for _, depth, count in sorted(matches)[:_ROOT_MATCHES_PER_PATH]:
            votes["/".join(parts[:-depth])] += count
    if votes:
        return votes.most_common(1)[0][0]
    for line in lines:
        for block in _blocks(line):
            result = block.get("result") if block.get("type") == "tool_use" else None
            if isinstance(result, dict) and isinstance(result.get("cwd"), str):
                cwd = result["cwd"].replace("\\", "/").rstrip("/")
                if cwd.startswith("/") or re.match(r"^[A-Za-z]:/", cwd):
                    return cwd
    return ""


def _list(value: Any) -> list[Any]:
    """A JSON array, or [] for any other value a malformed checkpoint holds."""
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _blocks(line: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return a line's content blocks, normalized as Entire's own decoder does.

    String content is one text block, and a block with text but no type is a
    text block.
    """
    if not isinstance(line, dict):
        return []
    content = line.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    return [
        {**block, "type": "text"} if "type" not in block and "text" in block else block
        for block in content if isinstance(block, dict)
    ]


def _trim(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n[agent-strace: {len(text) - limit} characters omitted]", True


def _trim_result(text: str) -> tuple[str, bool]:
    """Keep the head and the tail, where exit codes and runner summaries are."""
    limit = RESULT_HEAD_CHARS + RESULT_TAIL_CHARS
    if len(text) <= limit:
        return text, False
    omitted = len(text) - limit
    return (
        text[:RESULT_HEAD_CHARS]
        + f"\n[agent-strace: {omitted} characters omitted]\n"
        + text[-RESULT_TAIL_CHARS:]
    ), True


def _merge_lines(parts: Sequence[CheckpointSession]) -> list[dict[str, Any]]:
    """Return one session's transcript lines across its checkpoints, oldest first.

    Each checkpoint's file holds the session so far, so when every part has an
    offset the newest file is read from the earliest offset. Legacy files
    without offsets are deltas and are joined; a head line that repeats the
    previous tail line replaces it.
    """
    if not parts:
        return []
    if all(part.start is not None for part in parts):
        start = min(part.start or 0 for part in parts)
        return [line for line in parts[-1].lines[start:] if line is not None]
    merged: list[dict[str, Any]] = []
    for part in parts:
        own = [line for line in part.own_lines() if line is not None]
        if merged and own and _line_key(merged[-1]) == _line_key(own[0]):
            merged[-1] = own.pop(0)
        merged.extend(own)
    return merged


def _line_key(line: dict[str, Any]) -> tuple[Any, ...]:
    return (line.get("type"), line.get("ts"), line.get("id"))


def _undated(entire_session_id: str) -> str:
    dated = _DATED_SESSION_ID.match(entire_session_id)
    return dated.group(1) if dated else entire_session_id


def session_id_for(
    entire_session_id: str, fallback: str, scrub: Callable[[str], str] | None = None,
) -> tuple[str, str]:
    """Return ``(session_id, conversation_id)`` for an Entire session.

    The session is named by the agent's own session ID, the rule of hooks and
    transcript imports: its first 16 characters, so a session already in the
    store under that name is the same session. Older Entire versions prefix
    that ID with the date, which is dropped. When the checkpoint carries no
    usable ID, the name is ``entire-`` and the ID, or ``fallback``, and the
    conversation ID is empty.

    *scrub* rewrites paths and redacts secrets in the whole ID. Text it
    changes holds a path or a secret, so a name is taken from the ID only
    when the characters it uses are unchanged; otherwise from ``fallback``.
    """
    native = _undated(entire_session_id)
    session_id = _usable_session_id(native[:16])
    safe = ""
    if session_id:
        if scrub is None or scrub(native)[:16] == session_id:
            return session_id, _conversation_id(native, session_id)
    elif scrub is None or scrub(entire_session_id) == entire_session_id:
        safe = _SESSION_ID_UNSAFE.sub("-", entire_session_id).strip(".-")
    safe = safe or _SESSION_ID_UNSAFE.sub("-", fallback).strip(".-")
    return (SESSION_PREFIX + safe)[:128], ""


def _anchor(block: dict[str, Any]) -> dict[str, str] | None:
    """Return a turn anchor's session and turn, or None when either is not valid.

    The session is ``<agent>:<agent session ID>``. Each part and the turn ID
    are 1 to 128 of the characters Entire allows.
    """
    session, turn = block.get("session"), block.get("turn")
    if not isinstance(session, str) or not isinstance(turn, str):
        return None
    agent, colon, agent_session = session.partition(":")
    if not colon or not all(_ANCHOR_PART.fullmatch(part) for part in (agent, agent_session, turn)):
        return None
    return {"session": session, "turn": turn}


def _intent_and_anchors(lines: Sequence[dict[str, Any]]) -> tuple[str, list[dict[str, str]]]:
    """Return the session goal the agent stated last, and the transcript's turn anchors.

    Entire writes a ``session_intent`` block after the tool call that ran
    ``echo "Entire-Session-Intent: <goal>"``, and an ``anchor`` line for each
    turn it can tie to the agent's own log. Anchors are kept in order, once
    each, and are tied to a turn by its ID, never by position.
    """
    intent = ""
    anchors: list[dict[str, str]] = []
    for line in lines:
        for block in _blocks(line):
            block_type = block.get("type")
            if block_type == "session_intent":
                intent = normalise_intent(_text(block.get("text"))) or intent
            elif block_type == "anchor" and line.get("type") == "anchor":
                anchor = _anchor(block)
                if anchor and anchor not in anchors and len(anchors) < MAX_ANCHORS:
                    anchors.append(anchor)
    return intent, anchors


def _tokens(line: dict[str, Any]) -> int:
    # input_tokens excludes the cache counters; the 5m/1h splits are part of
    # cache_write_tokens, so they are not added.
    total = 0
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
        value = line.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            total += value
    return total


def build_session(
    parts: Sequence[tuple[Checkpoint, CheckpointSession, LinkedCheckpoint | None]],
    *,
    redact: bool | None = None,
) -> ImportedSession:
    """Map one Entire session, across its checkpoints in the range, to a session."""
    if not parts:
        raise EntireCheckpointError("no checkpoint parts to import")
    redact = redaction_enabled() if redact is None else redact
    sessions = [part for _, part, _ in parts]
    first_meta = sessions[0].metadata
    last_meta = sessions[-1].metadata
    checkpoint_ids = list(dict.fromkeys(checkpoint.checkpoint_id for checkpoint, _, _ in parts))
    # Short SHAs: a full 40-character SHA reads as a hex token to secret redaction.
    commits = list(dict.fromkeys(
        sha[:SHORT_SHA] for _, _, link in parts if link is not None for sha in link.commits
    ))
    author = next((link.author_email for _, _, link in parts if link and link.author_email), "")
    files_touched: list[str] = []
    seen_touched: set[str] = set()
    for part in sessions:
        for path in _list(part.metadata.get("files_touched")):
            if isinstance(path, str) and path not in seen_touched:
                seen_touched.add(path)
                files_touched.append(path)
    lines = _merge_lines(sessions)
    scrub = _Scrubber(infer_root(lines, files_touched), redact)

    entire_session_id = sessions[0].session_id
    session_id, conversation_id = session_id_for(
        entire_session_id, f"{checkpoint_ids[0]}-{sessions[0].index}", scrub.meta,
    )
    if scrub.meta(conversation_id) != conversation_id:
        # The agent's own ID is kept as it is or not at all: it must hold no path or secret.
        conversation_id = ""
    agent_id = next(
        (line["agent"] for line in lines if isinstance(line.get("agent"), str) and line["agent"]),
        "",
    )
    # Entire's display name, such as "Claude Code". The compact ID, such as
    # "claude-code", can equal an agent-trace hook name and is kept apart.
    agent = scrub.meta(_text(first_meta.get("agent")) or agent_id)
    model = scrub.meta(_text(last_meta.get("model")))
    branch = scrub.meta(_text(last_meta.get("branch")))
    created = _timestamp(first_meta.get("created_at"))
    stamps = [stamp for stamp in (_timestamp(line.get("ts")) for line in lines) if stamp]
    events: list[TraceEvent] = []
    undated = not stamps and not created
    clock = [stamps[0] if stamps else created or time.time()]
    # Event IDs are derived, not random, so every read of the same checkpoint
    # gives the same events and the same source trace digest.
    seed = f"{checkpoint_ids[0]}/{sessions[0].index}"

    def emit(
        event_type: EventType,
        data: dict[str, Any],
        stamp: float | None = None,
        trims: dict[str, int] | None = None,
    ) -> TraceEvent:
        """Scrub and redact, then trim, so no secret is cut in half and kept."""
        if stamp is not None:
            clock[0] = max(clock[0], stamp)
        scrubbed, redacted = scrub.data(data)
        for key, limit in (trims or {}).items():
            value = scrubbed.get(key)
            if not isinstance(value, str):
                continue
            if limit:
                scrubbed[key] = _trim(value, limit)[0]
            else:
                scrubbed[key], truncated = _trim_result(value)
                if truncated:
                    scrubbed["output_truncated"] = True
        event = TraceEvent(
            event_type, clock[0], session_id=session_id, data=scrubbed, redacted=redacted,
            event_id=hashlib.sha256(f"{seed}/{len(events)}".encode()).hexdigest()[:12],
        )
        events.append(event)
        return event

    from .hooks import REDACTION_MODE_KEY, REDACTION_OFF, REDACTION_ON

    start_data: dict[str, Any] = {
        "mode": ENTIRE_MODE,
        "source": "entire",
        "entire_agent": agent_id or agent,
        "entire_session_id": entire_session_id,
        "checkpoint_ids": checkpoint_ids,
        "commits": commits,
        "branch": branch,
        "files_touched": files_touched,
        # Without a compact transcript there are no tool calls or turn times.
        "transcript": bool(lines),
        "timestamps": (
            "transcript" if stamps else "checkpoint_created_at" if created else "import_time"
        ),
        REDACTION_MODE_KEY: REDACTION_ON if redact else REDACTION_OFF,
    }
    if model:
        start_data["model"] = model
    cli_version = parts[-1][0].summary.get("cli_version")
    if isinstance(cli_version, str) and cli_version:
        start_data["entire_cli_version"] = cli_version
    intent, anchors = _intent_and_anchors(lines)
    if intent:
        # The agent's own words, unverified. Shown only in local output.
        start_data["session_intent"] = intent
    if anchors:
        start_data["entire_turn_anchors"] = anchors
    emit(EventType.SESSION_START, start_data)

    tool_calls = tokens = 0
    for line in lines:
        stamp = _timestamp(line.get("ts"))
        tokens += _tokens(line)
        kind = line.get("type")
        for block in _blocks(line):
            block_type = block.get("type")
            if kind == "user" and block_type == "text":
                text = block.get("text")
                prompt = clean_prompt(text) if isinstance(text, str) else ""
                if prompt:
                    emit(EventType.USER_PROMPT, {"prompt": prompt}, stamp, {"prompt": MAX_PROMPT_CHARS})
            elif kind == "assistant" and block_type == "text":
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    data = {"text": text}
                    if isinstance(line.get("model"), str):
                        data["model"] = line["model"]
                    emit(EventType.ASSISTANT_RESPONSE, data, stamp, {"text": MAX_TEXT_CHARS})
            elif block_type == "tool_use":
                tool_calls += 1
                _emit_tool(block, stamp, emit)

    if not lines:
        for part in sessions:
            for prompt in part.prompts:
                cleaned = clean_prompt(prompt)
                if cleaned:
                    emit(EventType.USER_PROMPT, {"prompt": cleaned}, None, {"prompt": MAX_PROMPT_CHARS})
        for path in files_touched:
            emit(EventType.FILE_WRITE, {"path": path, "source": FILES_TOUCHED_SOURCE})

    emit(EventType.SESSION_END, {"mode": ENTIRE_MODE})
    started = events[0].timestamp
    ended = events[-1].timestamp
    meta = SessionMeta(
        session_id=session_id,
        started_at=started,
        ended_at=ended,
        agent_name=agent,
        command=f"imported from Entire checkpoint {', '.join(checkpoint_ids)}",
        tool_calls=tool_calls,
        # The count validate and health check: error events and failed model
        # requests. A failed tool call is a tool result marked as an error.
        errors=count_session_errors(events),
        total_tokens=tokens,
        total_duration_ms=max(0.0, (ended - started) * 1000),
        attribution={key: value for key, value in (
            ("git_branch", branch), ("git_author", scrub.meta(author)),
        ) if value},
        conversation_id=conversation_id,
    )
    return ImportedSession(meta, events, checkpoint_ids, entire_session_id, undated)


def _emit_tool(block: dict[str, Any], stamp: float | None, emit) -> None:
    """Emit a tool call, its file writes and its result."""
    name = block.get("name") if isinstance(block.get("name"), str) else "unknown"
    raw = block.get("input")
    inputs = raw if isinstance(raw, dict) else {}
    tool_use_id = block.get("id") if isinstance(block.get("id"), str) else ""
    # Input may be any JSON value; plain text (such as an apply_patch patch)
    # is stored as is, which the patch readers accept.
    arguments = raw if isinstance(raw, (dict, str)) else {}
    call_data: dict[str, Any] = {"tool_name": name, "arguments": arguments}
    if tool_use_id:
        call_data["tool_use_id"] = tool_use_id
    call = emit(EventType.TOOL_CALL, call_data, stamp)
    result = block.get("result") if isinstance(block.get("result"), dict) else None
    declined = bool(result and result.get("declined") is True)
    # A patch that failed, was declined or has no result wrote nothing known.
    applied = result is not None and result.get("status") == "success" and not declined
    if name == "FileChange" and applied:
        for change in _list(inputs.get("changes")):
            if not isinstance(change, dict):
                continue
            for key in ("path", "move_path"):
                path = change.get(key)
                if isinstance(path, str) and path:
                    write: dict[str, Any] = {"path": path, "tool_use_id": tool_use_id}
                    if isinstance(change.get("kind"), str):
                        write["kind"] = change["kind"]
                    if key == "path" and isinstance(change.get("diff"), str):
                        write["diff"] = change["diff"]
                    emit(EventType.FILE_WRITE, write)
    if result is None:
        return
    output = result.get("output")
    data: dict[str, Any] = {"tool_name": name, "result": output if isinstance(output, str) else ""}
    if tool_use_id:
        data["tool_use_id"] = tool_use_id
    code = result.get("exitCode")
    if isinstance(code, int) and not isinstance(code, bool):
        data["exit_code"] = code
    # A declined call never ran, so it is neither a pass nor a failure.
    failed = result.get("status") == "error" and not declined
    if failed:
        data["is_error"] = True
    if declined:
        data["declined"] = True
    response = emit(EventType.TOOL_RESULT, data, None, {"result": 0})
    link_response(response, call.event_id, call.timestamp)


# ---------------------------------------------------------------------------
# Ranges and import
# ---------------------------------------------------------------------------

def checkpoints_in_range(rev_range: str, cwd: str | None = None) -> list[LinkedCheckpoint]:
    """Return checkpoints the range's commits link to, oldest commit first."""
    rev_range = validate_range(rev_range)
    commits = read_commits(rev_range, cwd)
    if commits is None:
        raise EntireCheckpointError(f"cannot read commits in {rev_range}")
    # read_commits stops one past the cap; a longer range would be read in part.
    if len(commits) > MAX_COMMITS:
        raise EntireCheckpointError(
            f"{rev_range} has more than {MAX_COMMITS} commits; Entire checkpoints are"
            f" read from at most {MAX_COMMITS}. Narrow --commits."
        )
    order: list[str] = []
    linked: dict[str, tuple[list[str], str]] = {}
    for sha, _name, email, message in reversed(commits):
        ids, _unlinked = entire_checkpoints(message)
        for checkpoint_id in ids:
            if checkpoint_id not in linked:
                order.append(checkpoint_id)
                linked[checkpoint_id] = ([], email)
            linked[checkpoint_id][0].append(sha)
    return [
        LinkedCheckpoint(checkpoint_id, tuple(linked[checkpoint_id][0]), linked[checkpoint_id][1])
        for checkpoint_id in order
    ]


def read_entire_sessions(
    rev_range: str | None = None,
    checkpoint_ids: Sequence[str] = (),
    cwd: str | None = None,
    *,
    redact: bool | None = None,
) -> EntireRead:
    """Read the checkpoints a range links to, plus any named ones, as sessions."""
    links: list[LinkedCheckpoint] = checkpoints_in_range(rev_range, cwd) if rev_range else []
    known = {link.checkpoint_id for link in links}
    for checkpoint_id in checkpoint_ids:
        if not is_checkpoint_id(checkpoint_id):
            raise EntireCheckpointError(f"not an Entire checkpoint ID: {checkpoint_id!r}")
        if checkpoint_id not in known:
            links.append(LinkedCheckpoint(checkpoint_id, (), ""))
            known.add(checkpoint_id)
    read = EntireRead()
    budget = _Budget()
    grouped: dict[str, list[tuple[Checkpoint, CheckpointSession, LinkedCheckpoint]]] = {}
    for link in links:
        try:
            checkpoint = read_checkpoint(link.checkpoint_id, cwd, budget)
        except Exception as exc:  # noqa: BLE001 - checkpoint content is untrusted
            # A malformed or oversized checkpoint, possibly from a fork, is
            # reported and skipped so the rest of the range is still read.
            read.unreadable.append((link.checkpoint_id, str(exc) or type(exc).__name__))
            continue
        if checkpoint is None:
            read.missing.append(link.checkpoint_id)
            continue
        read.found.append(link.checkpoint_id)
        read.skipped_sessions += checkpoint.skipped_sessions
        for part in checkpoint.sessions:
            read.unsupported_lines += part.unsupported_lines
            # Older Entire versions date the ID; the dated and undated forms are one session.
            key = _undated(part.session_id) or f"{checkpoint.checkpoint_id}/{part.index}"
            grouped.setdefault(key, []).append((checkpoint, part, link))
    taken: set[str] = set()
    for parts in grouped.values():
        parts.sort(key=lambda item: _timestamp(item[1].metadata.get("created_at")) or 0.0)
        try:
            session = build_session(parts, redact=redact)
        except Exception as exc:  # noqa: BLE001 - checkpoint content is untrusted
            # One malformed session must not stop the rest of the range.
            checkpoint, part, _ = parts[0]
            reason = str(exc) or type(exc).__name__
            read.unreadable.append((checkpoint.checkpoint_id, f"session {part.index}: {reason}"))
            continue
        # Two agent sessions whose IDs share 16 characters get one store ID;
        # the first is kept, as a store keeps a session it already has.
        if session.meta.session_id in taken:
            read.duplicate_sessions += 1
            continue
        taken.add(session.meta.session_id)
        read.sessions.append(session)
    read.sessions.sort(key=lambda item: item.meta.started_at)
    return read


def _stored_names(store: TraceStore) -> set[str]:
    """Return every session ID and agent session ID the store holds."""
    names: set[str] = set()
    for meta in store.list_sessions():
        names.add(meta.session_id)
        # meta.json is loaded as written; a conversation ID that is not text names no session.
        if isinstance(meta.conversation_id, str) and meta.conversation_id:
            names.add(meta.conversation_id)
    return names


def import_session(
    store: TraceStore, session: ImportedSession, stored: set[str] | None = None,
) -> bool:
    """Write a session to a store; return False when it is already there.

    A session already in the store, captured by hooks or imported from a
    transcript or a checkpoint, has the same ID and is left as it is. With
    ``stored`` (from :func:`_stored_names`), a session stored under the
    agent's full session ID, as a Claude Code JSONL import names it, or
    recording that ID as its conversation ID, is left as it is too.
    ``stored`` gains the names of a session that is written.

    The session is written whole or not at all, and a session erased under
    the agent's full ID, as a Claude Code JSONL import names it, raises
    ValueError rather than coming back under the shortened ID. The full ID
    counts for both checks even when it holds a path or a secret and is kept
    out of the metadata; it is never printed.
    """
    native = _undated(session.entire_session_id)
    if stored is not None and native and native in stored:
        return False
    if store.publish_session(session.meta, session.events, aliases=(native,)) is None:
        return False
    if stored is not None:
        stored.add(session.meta.session_id)
        if native:
            stored.add(native)
    return True


def import_sessions(store: TraceStore, sessions: Sequence[ImportedSession]) -> list[tuple[str, bool]]:
    """Write sessions to a store. An existing session is left as it is.

    Return ``(session_id, created)`` for each.
    """
    stored = _stored_names(store)
    return [
        (session.meta.session_id, import_session(store, session, stored)) for session in sessions
    ]


@contextlib.contextmanager
def entire_store(
    rev_range: str, cwd: str | None = None, *, workspace_id: str = "",
) -> Iterator[tuple[TraceStore, EntireRead]]:
    """Yield a temporary store holding the range's Entire sessions, and what was read.

    The store is in *workspace_id*, not the one ``AGENT_STRACE_WORKSPACE``
    names, and stamps it on each session as ``import --entire`` does there, so
    a session's digest equals the digest of the session imported into it.
    """
    redact = redaction_enabled()
    read = read_entire_sessions(rev_range, cwd=cwd, redact=redact)
    with tempfile.TemporaryDirectory(
        prefix="agent-strace-entire-", ignore_cleanup_errors=True,
    ) as tmp:
        store = TraceStore(
            tmp, workspace_id=workspace_id, redact=redact, use_workspace_env=False,
        )
        import_sessions(store, read.sessions)
        yield store, read


def cmd_import_entire(args: argparse.Namespace) -> int:
    """CLI handler for ``agent-strace import --entire``."""
    rev_range = getattr(args, "commits", None)
    entire = getattr(args, "entire", None)
    if entire is None:
        sys.stderr.write("import: --commits needs --entire\n")
        return 2
    other = [flag for flag, value in (
        ("a path", getattr(args, "path", None)),
        ("--discover", getattr(args, "discover", False)),
        ("--enrich", getattr(args, "enrich", False)),
        ("--with-text", getattr(args, "with_text", False)),
    ) if value]
    if other:
        sys.stderr.write(f"import: --entire cannot be combined with {', '.join(other)}\n")
        return 2
    ids = list(entire)
    if rev_range is None and not ids:
        sys.stderr.write("import: --entire needs checkpoint IDs or --commits RANGE\n")
        return 2
    try:
        store = TraceStore(args.trace_dir)
        # An empty --commits value is refused, not taken as no range.
        read = read_entire_sessions(
            None if rev_range is None else validate_range(rev_range), ids, redact=store.redact,
        )
    except (EntireCheckpointError, ExternalEvidenceError, OSError, ValueError) as exc:
        sys.stderr.write(f"import: {inert(exc)}\n")
        return 2
    for note in read.notes():
        sys.stderr.write(f"import: {note}\n")
    if not read.sessions:
        sys.stderr.write("import: no Entire session was read\n")
        return 1
    failed = 0
    try:
        stored = _stored_names(store)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"import: cannot read the trace store: {inert(refusal_reason(exc))}\n")
        return 1
    for session in read.sessions:
        session_id = session.meta.session_id
        source = f"checkpoint {', '.join(session.checkpoint_ids)}"
        try:
            created = import_session(store, session, stored)
        except (OSError, ValueError) as exc:
            failed += 1
            sys.stderr.write(
                f"import: cannot import session {session_id} from {source}: "
                f"{inert(refusal_reason(exc))}\n"
            )
            continue
        if not created:
            sys.stderr.write(
                f"Skipped session {session_id} from {source}: already in the store "
                "(captured by hooks or imported before); nothing written\n"
            )
            continue
        agent = inert(session.meta.agent_name or "unknown agent")
        sys.stderr.write(
            f"Imported session {session_id} ({agent}, {len(session.events)} events) "
            f"from {source}\n"
        )
    return 1 if failed else 0


__all__ = [
    "ENTIRE_MODE",
    "ENTIRE_PROVIDER",
    "Checkpoint",
    "CheckpointSession",
    "EntireCheckpointError",
    "EntireRead",
    "ImportedSession",
    "LinkedCheckpoint",
    "build_session",
    "checkpoints_in_range",
    "clean_prompt",
    "cmd_import_entire",
    "entire_store",
    "import_session",
    "import_sessions",
    "infer_root",
    "locate_checkpoint",
    "read_checkpoint",
    "read_entire_sessions",
    "session_id_for",
]
