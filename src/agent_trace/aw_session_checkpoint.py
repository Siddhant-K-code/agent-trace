"""Verify and write the ``session.checkpoint`` line of a gh-aw aw_session file.

Since specification draft 2.19.0, gh-aw ends every newly assembled
``aw_session.jsonl`` with one ``session.checkpoint`` record: the SHA-256 of
every byte before that line, and how many records those bytes hold
(T-UAS-095 to T-UAS-097). :func:`verify` reads the file's original bytes and
reports one of three states:

- ``valid``: the checkpoint is well formed, ends the file, and its digest and
  record count match the bytes before it.
- ``invalid``: a checkpoint is present but malformed, unsupported, duplicated,
  followed by more content, or does not match. A reader must refuse such a
  file rather than treat it as unverified.
- ``absent``: there is no checkpoint, as in files from before draft 2.19.0.
  The file is readable but its integrity is not verified.

A checkpoint detects corruption and edits that did not recompute it. It does
not authenticate the producer: anyone who can rewrite the file can write a
new checkpoint.

:func:`checkpoint_line` builds the line a writer appends after the bytes it
wrote.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

CHECKPOINT_TYPE = "session.checkpoint"
CHECKPOINT_VERSION = 1
ALGORITHM = "sha256"
VALID = "valid"
INVALID = "invalid"
ABSENT = "absent"

_PROVENANCE = {
    "component": "collector",
    "phase": "conclusion",
    "path": "usage/aw_session.jsonl",
}
_MAX_COUNT = 2**53 - 1
_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Checkpoint:
    """The integrity state of one aw_session file."""

    state: str
    reason: str = ""
    digest: str = ""
    event_count: int | None = None


class _DuplicateMember(ValueError):
    pass


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # json.loads has already decoded escapes, so "a" and "a" collide here.
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise _DuplicateMember(key)
        seen[key] = value
    return seen


def _parse(line: bytes, *, strict_members: bool = False) -> Any:
    """Decode one physical line; raise ``ValueError`` when it is not JSON."""
    text = line.decode("utf-8")  # UnicodeDecodeError is a ValueError
    if strict_members:
        return json.loads(text, object_pairs_hook=_no_duplicates)
    return json.loads(text)


def _is_checkpoint(line: bytes) -> bool:
    try:
        record = _parse(line)
    except (ValueError, RecursionError):
        return False
    return isinstance(record, dict) and record.get("type") == CHECKPOINT_TYPE


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _envelope_problem(line: bytes) -> tuple[str, str, int | None]:
    """Return ``(problem, digest, event_count)``; ``problem`` is empty when well formed."""
    try:
        record = _parse(line, strict_members=True)
    except _DuplicateMember as e:
        return f"the checkpoint repeats the member {str(e)!r}", "", None
    except (ValueError, RecursionError):
        return "the checkpoint line is not valid UTF-8 JSON", "", None
    if set(record) != {"type", "data", "provenance"}:
        return "the checkpoint must have exactly type, data and provenance", "", None
    data = record["data"]
    if not isinstance(data, dict):
        return "the checkpoint data is not an object", "", None
    version = data.get("version")
    if not _whole(version):
        return "the checkpoint version is not a whole number", "", None
    if version != CHECKPOINT_VERSION:
        return (
            f"unsupported checkpoint version {version}; "
            f"this agent-strace verifies version {CHECKPOINT_VERSION}"
        ), "", None
    if set(data) != {"algorithm", "digest", "eventCount", "version"}:
        return (
            "the checkpoint data must have exactly algorithm, digest, eventCount and version"
        ), "", None
    if data["algorithm"] != ALGORITHM:
        return "the checkpoint algorithm is not sha256", "", None
    digest = data["digest"]
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        return "the checkpoint digest is not 64 lowercase hexadecimal characters", "", None
    count = data["eventCount"]
    if not _whole(count) or not 0 <= count <= _MAX_COUNT:
        return "the checkpoint eventCount is not a whole number in range", "", None
    provenance = record["provenance"]
    if not isinstance(provenance, dict) or set(provenance) != {*_PROVENANCE, "index"}:
        return (
            "the checkpoint provenance must have exactly component, phase, path and index"
        ), "", None
    for key, expected in _PROVENANCE.items():
        if provenance[key] != expected:
            return f"the checkpoint provenance {key} is not {expected!r}", "", None
    index = provenance["index"]
    if not _whole(index) or index != count:
        return "the checkpoint provenance index does not equal its eventCount", "", None
    return "", digest, count


def _lines(raw: bytes) -> list[tuple[int, bytes]]:
    """Return each physical LF-delimited line with its start offset, without the LF.

    A file that ends with LF has no empty last line here.
    """
    lines: list[tuple[int, bytes]] = []
    start = 0
    size = len(raw)
    while start < size:
        end = raw.find(b"\n", start)
        if end < 0:
            lines.append((start, raw[start:]))
            break
        lines.append((start, raw[start:end]))
        start = end + 1
    return lines


def verify(raw: bytes) -> Checkpoint:
    """Return the checkpoint state of an aw_session file's original bytes.

    ``raw`` must be the file exactly as stored: hashing is over bytes, not
    over decoded or re-serialized records.
    """
    lines = _lines(raw)
    marked = [i for i, (_, line) in enumerate(lines) if _is_checkpoint(line)]
    if not marked:
        return Checkpoint(ABSENT)
    if len(marked) > 1:
        return Checkpoint(INVALID, "the file has more than one session.checkpoint")
    position = marked[0]
    start, line = lines[position]
    if position != len(lines) - 1:
        return Checkpoint(INVALID, "content follows the session.checkpoint")
    if not raw.endswith(b"\n"):
        return Checkpoint(INVALID, "the session.checkpoint line does not end with LF")
    problem, digest, count = _envelope_problem(line)
    if problem:
        return Checkpoint(INVALID, problem)
    messages = 0
    for number, (_, before) in enumerate(lines[:position], start=1):
        if not before.strip():
            return Checkpoint(INVALID, f"line {number} is blank in a checkpointed file")
        try:
            record = _parse(before)
        except (ValueError, RecursionError):
            return Checkpoint(INVALID, f"line {number} is not valid UTF-8 JSON")
        if not (
            isinstance(record, dict)
            and isinstance(record.get("type"), str)
            and isinstance(record.get("data"), dict)
        ):
            return Checkpoint(
                INVALID, f"line {number} is not a record with a string type and object data",
            )
        messages += 1
    actual = hashlib.sha256(raw[:start]).hexdigest()
    if actual != digest:
        return Checkpoint(
            INVALID,
            f"digest mismatch: the checkpoint records {digest[:12]}…, "
            f"the bytes before it hash to {actual[:12]}…",
        )
    if messages != count:
        return Checkpoint(
            INVALID,
            f"record count mismatch: the checkpoint records {count}, the file has {messages}",
        )
    return Checkpoint(VALID, digest=digest, event_count=count)


def checkpoint_line(prefix: bytes, event_count: int) -> bytes:
    """Return the checkpoint line, with its LF, for a file whose earlier bytes are ``prefix``.

    ``prefix`` must be exactly the bytes written before the checkpoint, and
    ``event_count`` the number of records they hold. The line is RFC 8785
    canonical JSON: sorted keys, no whitespace.
    """
    record = {
        "data": {
            "algorithm": ALGORITHM,
            "digest": hashlib.sha256(prefix).hexdigest(),
            "eventCount": event_count,
            "version": CHECKPOINT_VERSION,
        },
        "provenance": {**_PROVENANCE, "index": event_count},
        "type": CHECKPOINT_TYPE,
    }
    text = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text.encode("utf-8") + b"\n"


__all__ = [
    "ABSENT",
    "CHECKPOINT_TYPE",
    "Checkpoint",
    "INVALID",
    "VALID",
    "checkpoint_line",
    "verify",
]
