"""Append-only retention holds. A date range snapshots current sessions."""

from __future__ import annotations

import argparse
import json
import os
import uuid
from datetime import date, datetime, timezone
from typing import TextIO

from .inert import inert
from .models import usable_time
from .store import TraceStore, validate_stored_id


def _history(store: TraceStore):
    return store._store_file("retention-holds.ndjson", "retention hold history")


def active_holds(store: TraceStore) -> dict[str, dict]:
    """Replay complete records only. Never infer a release from bad data."""
    active = {}
    seen = set()
    try:
        stream = _history(store).open("rb")
    except FileNotFoundError:
        return active
    with stream:
        for number, line in enumerate(stream, 1):
            try:
                row = json.loads(line.decode("utf-8"))
                key = row["hold_id"]
                if (not line.endswith(b"\n") or not isinstance(key, str)
                        or uuid.UUID(hex=key).hex != key
                        or not isinstance(row["reason"], str) or not row["reason"].strip()
                        or not isinstance(row["timestamp"], str)
                        or datetime.fromisoformat(row["timestamp"]).tzinfo is None):
                    raise ValueError
                if row["action"] == "add" and key not in seen:
                    ids = row["session_ids"]
                    if not isinstance(ids, list) or not ids:
                        raise ValueError
                    for sid in ids:
                        if not isinstance(sid, str):
                            raise ValueError
                        validate_stored_id(sid)
                    active[key] = row
                    seen.add(key)
                elif row["action"] == "release" and key in active:
                    del active[key]
                else:
                    raise ValueError
            except (KeyError, ValueError, TypeError, RecursionError) as exc:
                raise ValueError(f"invalid retention hold history at line {number}") from exc
        if not seen:
            raise ValueError("empty retention hold history")
    return active


def held_session_ids(store: TraceStore) -> set[str]:
    return {sid for row in active_holds(store).values() for sid in row["session_ids"]}


def _select(store: TraceStore, args: argparse.Namespace) -> list[str]:
    if args.sessions:
        if args.since is not None or args.until is not None:
            raise ValueError("choose session IDs or a date range")
        selected = sorted(set(args.sessions))
        for sid in selected:
            if not store._session_file(sid, "meta.json", "session metadata").is_file():
                raise ValueError("unknown session ID")
            store.load_meta(sid)
        return selected

    if not args.since or not args.until:
        raise ValueError("provide session IDs or both --since and --until")
    start, end = date.fromisoformat(args.since), date.fromisoformat(args.until)
    if (start.isoformat(), end.isoformat()) != (args.since, args.until):
        raise ValueError("use YYYY-MM-DD for --since and --until")
    if start > end:
        raise ValueError("--since must be on or before --until")
    selected = []
    for meta in store.list_sessions():
        stamp = usable_time(meta.started_at)
        if stamp is None:
            raise ValueError("cannot select by date with missing start times; supply IDs")
        if start <= datetime.fromtimestamp(stamp, timezone.utc).date() <= end:
            selected.append(meta.session_id)
    if not selected:
        raise ValueError("no sessions in that UTC date range")
    return sorted(selected)


def cmd_hold(store: TraceStore, args: argparse.Namespace, out: TextIO) -> int:
    with store.write_lock():
        active = active_holds(store)
        if args.hold_command == "list":
            out.write(f"Active holds: {len(active)}\n")
            for key, row in active.items():
                ids = ", ".join(inert(sid) for sid in row["session_ids"])
                out.write(f"{key} {inert(row['timestamp'])} {inert(row['reason'])} [{ids}]\n")
            return 0

        if not args.reason.strip():
            raise ValueError("a nonempty --reason is required")
        row = {
            "action": args.hold_command,
            "reason": args.reason,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if args.hold_command == "add":
            key = uuid.uuid4().hex
            row["session_ids"] = _select(store, args)
        else:
            key = args.hold_id
            if key not in active:
                raise ValueError("unknown or already released hold")
        row["hold_id"] = key
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(_history(store), flags, 0o600), "ab") as stream:
            stream.write((json.dumps(row) + "\n").encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
    verb = "Added" if args.hold_command == "add" else "Released"
    out.write(f"{verb} hold {key}\n")
    return 0
