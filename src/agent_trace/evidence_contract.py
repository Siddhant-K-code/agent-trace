"""Closed vocabulary for a standalone, client-reported check summary."""

from __future__ import annotations

import json
import re

MAX_BYTES = 4096
TIER = "evidence-only"
_ID = re.compile(r"ev1_[0-9a-f]{32}")
_COUNTERS = frozenset({
    "gaps", "errors", "unclassified", "passed", "failed", "unknown",
    "matched_retries", "later_edits", "clean_retries", "clean_passes", "stale_passes",
})
_FIELDS = _COUNTERS | {"version", "chain_ok", "ended"}


def valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def reserved_fields(fields: dict) -> bool:
    """Keep an unrelated legacy extension named evidence valid on ordinary uploads."""
    ev = fields.get("evidence")
    return fields.get("upload_tier") == TIER or (
        isinstance(ev, dict) and {"version", "chain_ok", "matched_retries", "clean_passes"} <= ev.keys()
    )


def valid_envelope(body: object) -> bool:
    """Check every field before sending, accepting or serving a summary."""
    if not isinstance(body, dict) or body.keys() != {"session_id", "upload_tier", "evidence"}:
        return False
    if not valid_id(body["session_id"]) or body["upload_tier"] != TIER:
        return False
    ev = body["evidence"]
    if not isinstance(ev, dict) or ev.keys() != _FIELDS:
        return False
    if type(ev["version"]) is not int or ev["version"] != 1:
        return False
    if type(ev["chain_ok"]) is not bool or type(ev["ended"]) is not bool:
        return False
    if any(type(ev[k]) is not int or not 0 <= ev[k] <= 50_000 for k in _COUNTERS):
        return False
    # Non-retry passes must account for the remaining clean and stale counts.
    non_retries = ev["passed"] - ev["matched_retries"]
    return (
        ev["passed"] + ev["failed"] + ev["unknown"] <= 50_000
        and ev["matched_retries"] <= min(ev["passed"], ev["failed"])
        and ev["later_edits"] <= min(ev["matched_retries"], ev["stale_passes"])
        and ev["clean_retries"] <= min(ev["matched_retries"], ev["clean_passes"])
        and ev["clean_passes"] - ev["clean_retries"] <= non_retries
        and ev["stale_passes"] - ev["later_edits"] <= non_retries
        and (ev["chain_ok"] or ev["clean_passes"] == 0)
    )


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate evidence field")
    return result


def _count(literal: str) -> int:
    if literal.startswith("-") or len(literal) > 5:
        raise ValueError("invalid evidence number")
    return int(literal)


def decode(raw: bytes) -> dict:
    """Parse UTF-8 strictly, including a second validation on disk reads."""
    if len(raw) > MAX_BYTES:
        raise ValueError("evidence is too large")
    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_int=_count)
    if not valid_envelope(body):
        raise ValueError("invalid evidence")
    return body
