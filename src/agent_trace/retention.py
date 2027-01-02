"""Session data retention management.

Enforces configurable retention policies on the local session store:
  - min_age_days: protect younger sessions from all three limits
  - max_age_days: delete sessions older than N days
  - max_sessions: keep only the most recent N sessions
  - max_size_mb: delete oldest sessions when total storage exceeds limit

Config is read from .agent-strace.yaml (optional). All limits are applied
in order: age first, then count, then size. Deletions are logged to
.agent-traces/retention.log when on_delete=log.

Open sessions are never deleted and do not count toward any limit. A session
is open when its metadata has no end time or a hook ``.active-session*``
marker names it. A stored end time that is not a usable time counts as no
end time. An open session with no writes for OPEN_SESSION_IDLE_DAYS is
treated as abandoned (for example, its agent crashed) and is handled like a
closed session.

Retention ages a session by its stored start time. When that is not a usable
time, it uses the newest write to the session directory instead. A session
with no usable start and no readable file time is kept.

Usage:
    agent-strace retention status
    agent-strace retention clean --dry-run
    agent-strace retention clean
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from .capture_settings import LineBreakError, strict_config_lines
from .hook_config import claude_retention_warning
from .inert import inert
from .retention_holds import active_holds, cmd_hold, held_session_ids
from .models import SessionMeta, usable_time
from .reviewability import _strip_yaml_comment
from .store import TraceStore


# An open session with no writes for this long is treated as abandoned.
OPEN_SESSION_IDLE_DAYS = 7


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class RetentionConfig:
    max_age_days: int | float | None = None  # delete sessions older than N days
    max_sessions: int | None = None       # keep only the most recent N sessions
    max_size_mb: float | None = None      # delete oldest when storage > N MB
    on_delete: str = "log"                # "log" | "silent"
    log_path: str = ""                    # defaults to <trace_dir>/retention.log
    min_age_days: int = 0

    def validate(self) -> None:
        if type(self.min_age_days) is not int or self.min_age_days < 0:
            raise ValueError("min_age_days must be a nonnegative integer")
        age = self.max_age_days
        if age is not None and (
            type(age) not in (int, float) or (isinstance(age, float) and not math.isfinite(age))
            or age < self.min_age_days
        ):
            raise ValueError("max_age_days must be a finite number at least min_age_days")

    def validate_limits(self) -> None:
        """Check the limits that only ``retention status`` and ``clean`` apply.

        ``health`` and ``audit-readiness`` read only the floor, so load()
        leaves these to the commands that apply them. A limit that is not a
        number used to stop cleanup with a TypeError traceback, and a
        negative one selected every closed session. An age that validate()
        accepts can still be an integer too large for a float.
        """
        age = self.max_age_days
        if age is not None and not _finite_number(age):
            raise ValueError("max_age_days must be a finite number at least min_age_days")
        count = self.max_sessions
        if count is not None and (type(count) is not int or count < 0):
            raise ValueError("max_sessions must be a nonnegative integer")
        size = self.max_size_mb
        if size is not None and (not _finite_number(size) or size < 0):
            raise ValueError("max_size_mb must be a finite nonnegative number")

    @classmethod
    def from_dict(cls, d: dict) -> "RetentionConfig":
        r = d.get("retention", d)  # accept both top-level and nested
        if not isinstance(r, dict):
            raise ValueError("expected a retention policy mapping")
        policy = cls(
            min_age_days=r.get("min_age_days", 0),
            max_age_days=r.get("max_age_days"),
            max_sessions=r.get("max_sessions"),
            max_size_mb=r.get("max_size_mb"),
            on_delete=str(r.get("on_delete", "log")),
            log_path=str(r.get("log_path", "")),
        )
        policy.validate()
        return policy

    @classmethod
    def load(cls, config_path: str | Path | None = None) -> "RetentionConfig":
        """Load from .agent-strace.yaml, falling back to defaults.

        *config_path* is the file ``retention clean --config`` names. When it
        is given, it must be readable: a file that is missing, cannot be read
        or is not UTF-8 raises ValueError naming it, so cleanup never runs by
        the project policy instead.
        """
        project = cls()
        for path in (Path(".agent-strace.yaml"), Path(".agent-strace.yml")):
            if path.exists():
                project = cls.from_dict(_read_policy(path))
                break
        if config_path is None:
            return project
        override = cls.from_dict(_read_policy(Path(config_path), "--config file "))
        # An alternate cleanup policy can only strengthen the project's floor.
        override.min_age_days = max(project.min_age_days, override.min_age_days)
        override.validate()
        return override


def _finite_number(value: object) -> bool:
    """True for an int or float, not a bool, that a float holds as a finite number.

    An integer too large for a float, such as one of 400 digits, raised
    OverflowError where the age limit is compared with the time.
    """
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _read_policy(path: Path, label: str = "") -> dict:
    """Parse the retention config file at *path*, naming it in a refusal.

    *label* goes before the path in the message for a file that cannot be
    read, such as ``"--config file "``.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read {label}{path}: {exc.strerror or exc}") from None
    except UnicodeDecodeError:
        raise ValueError(f"cannot read {label}{path}: it is not UTF-8 text") from None
    try:
        return _parse_simple_yaml(text)
    except LineBreakError as exc:
        raise ValueError(f"{path}: {exc}") from None


def _parse_simple_yaml(text: str) -> dict:
    """Parse a minimal YAML subset sufficient for retention config.

    Handles: top-level keys with scalar values, one level of nesting and
    comments. Lines end only at CRLF, CR or LF, as in YAML. Text that holds
    another character str.splitlines() ends a line at, such as U+000C or
    U+2028, raises LineBreakError, so a limit cannot hide in a comment.
    """
    result: dict = {}
    current_section: str | None = None

    for raw_line in strict_config_lines(text):
        line = _strip_yaml_comment(raw_line).rstrip()
        stripped = line.lstrip()

        if not stripped:
            continue

        indent = len(line) - len(stripped)

        if indent == 0:
            if stripped.endswith(":"):
                current_section = stripped[:-1].strip()
                result[current_section] = {}
            elif ":" in stripped:
                k, _, v = stripped.partition(":")
                result[k.strip()] = _coerce(v.strip())
                current_section = None
        elif indent > 0 and current_section and ":" in stripped:
            k, _, v = stripped.partition(":")
            if isinstance(result.get(current_section), dict):
                result[current_section][k.strip()] = _coerce(v.strip())

    return result


def _coerce(value: str) -> int | float | str | None:
    """Coerce a YAML scalar string to a Python type."""
    if value in ("null", "~", ""):
        return None
    if value.lower() in ("true", "yes"):
        return True
    if value.lower() in ("false", "no"):
        return False
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value.strip('"').strip("'")


# ---------------------------------------------------------------------------
# Storage size helpers
# ---------------------------------------------------------------------------

def _session_size_bytes(session_dir: Path) -> int:
    """Return total bytes used by a session directory."""
    total = 0
    try:
        for f in session_dir.iterdir():
            if f.is_file():
                total += f.stat().st_size
    except OSError:
        pass
    return total


def _store_size_bytes(
    store: TraceStore, sessions: list[SessionMeta] | None = None,
) -> int:
    """Return bytes used by listed sessions plus their checkpoints.

    Other store content (datasets, approvals, logs, unlisted directories) is
    not counted: retention cannot free it, so it must not drive the size limit.
    """
    if sessions is None:
        sessions = store.list_sessions()
    return sum(
        _retained_session_size_bytes(store, meta.session_id) for meta in sessions
    )


def _retained_session_size_bytes(store: TraceStore, session_id: str) -> int:
    """Return session storage plus its compaction checkpoint sidecar."""
    total = _session_size_bytes(store._session_dir(session_id))
    checkpoint = store.checkpoint_path(session_id)
    try:
        total += checkpoint.stat().st_size
    except OSError:
        pass
    return total


# ---------------------------------------------------------------------------
# Retention logic
# ---------------------------------------------------------------------------

def _active_marker_session_ids(store: TraceStore) -> set[str]:
    """Return session IDs named by hook ``.active-session*`` markers."""
    roots = [store.base_dir]
    if store.storage_root != store.base_dir:
        roots.append(store.storage_root)
    session_ids: set[str] = set()
    for root in roots:
        try:
            markers = list(root.glob(".active-session*"))
        except OSError:
            continue
        for marker in markers:
            try:
                if marker.is_symlink() or not marker.is_file():
                    continue
                session_id = marker.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError):
                continue
            if session_id:
                session_ids.add(session_id)
    return session_ids


def _newest_write_time(store: TraceStore, session_id: str) -> float | None:
    """Return the newest file modification time in the session directory.

    Returns None when no file time could be read.
    """
    latest: float | None = None
    try:
        for f in store._session_dir(session_id).iterdir():
            if f.is_symlink() or not f.is_file():
                continue
            mtime = f.stat().st_mtime
            if latest is None or mtime > latest:
                latest = mtime
    except (OSError, ValueError):
        pass
    return latest


def _last_write_time(store: TraceStore, meta: SessionMeta) -> float | None:
    """Return the newest of the stored start and the session's file writes.

    A stored start that is not a usable time is ignored. Returns None when
    no time is usable.
    """
    times = [
        t
        for t in (
            usable_time(meta.started_at),
            _newest_write_time(store, meta.session_id),
        )
        if t is not None
    ]
    return max(times) if times else None


def _age_time(store: TraceStore, meta: SessionMeta) -> float | None:
    """Return the time retention ages the session by.

    This is the stored start when it is a usable time. Otherwise it is the
    newest write to the session directory, the latest time the session can
    have started. Returns None when neither is usable.
    """
    started = usable_time(meta.started_at)
    if started is not None:
        return started
    return _newest_write_time(store, meta.session_id)


def _dated_sessions(
    store: TraceStore, sessions: list[SessionMeta],
) -> list[tuple[float, SessionMeta]]:
    """Return (age time, meta) for each session that has an age time, in order."""
    dated: list[tuple[float, SessionMeta]] = []
    for meta in sessions:
        age_time = _age_time(store, meta)
        if age_time is not None:
            dated.append((age_time, meta))
    return dated


def _is_open(
    store: TraceStore,
    meta: SessionMeta,
    marker_ids: set[str],
    now: float,
) -> bool:
    """Return True when retention must keep the session because it may be running.

    A stored end time that is not a usable time counts as no end time. When
    no time is usable, the session is kept.
    """
    if usable_time(meta.ended_at) is not None and meta.session_id not in marker_ids:
        return False
    last_write = _last_write_time(store, meta)
    if last_write is None:
        return True
    idle_seconds = now - last_write
    return idle_seconds < OPEN_SESSION_IDLE_DAYS * 86400


def _split_open_sessions(
    store: TraceStore, sessions: list[SessionMeta], now: float,
) -> tuple[list[SessionMeta], list[SessionMeta]]:
    """Return (eligible, open) sessions, preserving order."""
    marker_ids = _active_marker_session_ids(store)
    eligible: list[SessionMeta] = []
    open_sessions: list[SessionMeta] = []
    for meta in sessions:
        if _is_open(store, meta, marker_ids, now):
            open_sessions.append(meta)
        else:
            eligible.append(meta)
    return eligible, open_sessions


@dataclass
class RetentionStatus:
    session_count: int
    oldest_session_id: str
    oldest_session_age_days: float
    total_size_bytes: int
    sessions_to_delete: list[str] = field(default_factory=list)
    bytes_to_free: int = 0
    open_session_count: int = 0

    @property
    def total_size_mb(self) -> float:
        return self.total_size_bytes / (1024 * 1024)

    @property
    def bytes_to_free_mb(self) -> float:
        return self.bytes_to_free / (1024 * 1024)


@dataclass
class _Plan:
    delete: list[str] = field(default_factory=list)
    held: set[str] = field(default_factory=set)
    young: set[str] = field(default_factory=set)
    open_ids: set[str] = field(default_factory=set)


def _below_floor(age_time: float | None, now: float, days: int) -> bool:
    return days > 0 and (age_time is None or now - age_time < days * 86400)


def compute_sessions_to_delete(
    store: TraceStore,
    config: RetentionConfig,
) -> list[str]:
    """Return session IDs that should be deleted under the given policy.

    Sessions are sorted oldest first by their age time (see _age_time), then
    by session ID. Policies are applied in order: age, count, size. A session
    marked for deletion by any policy is included once in the result. Open
    sessions are never selected and do not count toward the count or size
    limits. Neither does a session with no usable age time.
    """
    return _plan(store, config).delete


def _plan(store: TraceStore, config: RetentionConfig) -> _Plan:
    config.validate()
    config.validate_limits()
    sessions = store.list_sessions()
    held = held_session_ids(store)
    plan = _Plan(held=held.intersection(m.session_id for m in sessions))
    now = time.time()
    eligible, running = _split_open_sessions(
        store, [m for m in sessions if m.session_id not in held], now,
    )
    plan.open_ids = {m.session_id for m in running}
    dated = sorted(
        _dated_sessions(store, eligible),
        key=lambda pair: (pair[0], pair[1].session_id),
    )
    # Younger sessions still consume the count and size budgets. They sort
    # last, so protect them after calculating the oldest-first candidates.
    plan.young = {
        meta.session_id for stamp, meta in dated
        if _below_floor(stamp, now, config.min_age_days)
    }
    sessions_oldest_first = [meta for _, meta in dated]
    to_delete: set[str] = set()

    # --- Age policy ---
    if config.max_age_days is not None:
        cutoff = now - config.max_age_days * 86400
        for age_time, meta in dated:
            if age_time < cutoff:
                to_delete.add(meta.session_id)

    # --- Count policy ---
    if config.max_sessions is not None:
        surviving = [m for m in sessions_oldest_first if m.session_id not in to_delete]
        # sessions_oldest_first[0] is oldest; keep the most recent max_sessions
        excess = len(surviving) - config.max_sessions
        if excess > 0:
            for meta in surviving[:excess]:
                to_delete.add(meta.session_id)

    # --- Size policy ---
    if config.max_size_mb is not None:
        max_bytes = config.max_size_mb * 1024 * 1024
        # Measure only what this policy can free: the same per-session
        # measure the loop below subtracts.
        sizes = {
            meta.session_id: _retained_session_size_bytes(store, meta.session_id)
            for meta in sessions_oldest_first
        }
        total = sum(
            size for sid, size in sizes.items() if sid not in to_delete
        )
        if total > max_bytes:
            surviving = [m for m in sessions_oldest_first if m.session_id not in to_delete]
            for meta in surviving:
                if total <= max_bytes:
                    break
                to_delete.add(meta.session_id)
                total -= sizes[meta.session_id]

    plan.young.intersection_update(to_delete)
    # Return in oldest-first order for deterministic output
    plan.delete = [
        m.session_id for m in sessions_oldest_first
        if m.session_id in to_delete and m.session_id not in plan.young
    ]
    return plan


def get_retention_status(store: TraceStore, config: RetentionConfig) -> RetentionStatus:
    sessions = store.list_sessions()
    if not sessions:
        return RetentionStatus(
            session_count=0,
            oldest_session_id="",
            oldest_session_age_days=0.0,
            total_size_bytes=0,
        )

    now = time.time()
    dated = _dated_sessions(store, sessions)
    if dated:
        oldest_time, oldest = min(dated, key=lambda pair: pair[0])
        oldest_id = oldest.session_id
        age_days = (now - oldest_time) / 86400
    else:
        oldest_id = ""
        age_days = 0.0
    total_bytes = _store_size_bytes(store, sessions)
    _, open_sessions = _split_open_sessions(store, sessions, now)
    to_delete = compute_sessions_to_delete(store, config)
    bytes_to_free = sum(
        _retained_session_size_bytes(store, sid) for sid in to_delete
    )

    return RetentionStatus(
        session_count=len(sessions),
        oldest_session_id=oldest_id,
        oldest_session_age_days=age_days,
        total_size_bytes=total_bytes,
        sessions_to_delete=to_delete,
        bytes_to_free=bytes_to_free,
        open_session_count=len(open_sessions),
    )


@dataclass
class _DeletionResult:
    deleted: list[str] = field(default_factory=list)
    kept_open: list[str] = field(default_factory=list)
    kept_held: set[str] = field(default_factory=set)
    kept_young: set[str] = field(default_factory=set)
    bytes_freed: int = 0


def _delete_sessions(
    store: TraceStore,
    session_ids: list[str],
    config: RetentionConfig,
    log_path: str = "",
) -> _DeletionResult:
    """Delete sessions under the store write lock, rechecking each is closed."""
    result = _DeletionResult()
    effective_log = log_path or config.log_path or str(store.base_dir / "retention.log")

    config.validate()
    with store.write_lock():
        # Holds can be added after selection. The hold writer takes this same lock.
        result.kept_held = held_session_ids(store).intersection(session_ids)
        try:
            # Validate shared record files before deleting any trace data.
            store.external_session_records(set(session_ids))
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"[retention] refusing to delete sessions: {exc}\n")
            return result

        # A session selected earlier may have been resumed since; recheck
        # under the lock that hooks also take before they write.
        now = time.time()
        marker_ids = _active_marker_session_ids(store)
        for sid in session_ids:
            if sid in result.kept_held:
                continue
            try:
                session_dir = store._session_dir(sid)
                checkpoint_path = store.checkpoint_path(sid)
                meta = None
                if session_dir.exists():
                    store._session_file(sid, "events.ndjson", "event stream")
                    meta_path = store._session_file(sid, "meta.json", "session metadata")
                    if meta_path.exists():
                        meta = store.load_meta(sid)
                        if _is_open(store, meta, marker_ids, now):
                            result.kept_open.append(sid)
                            continue
                if config.min_age_days and _below_floor(
                    _age_time(store, meta) if meta else None, now, config.min_age_days,
                ):
                    result.kept_young.add(sid)
                    continue
                size = _retained_session_size_bytes(store, sid)
                checkpoint_path.unlink(missing_ok=True)
                if not session_dir.exists():
                    continue
                shutil.rmtree(session_dir)
                result.deleted.append(sid)
                result.bytes_freed += size
            except (OSError, ValueError) as exc:
                sys.stderr.write(f"[retention] failed to delete {sid}: {exc}\n")

        if not result.deleted:
            return result
        deleted_ids = set(result.deleted)
        try:
            store._delete_external_session_records_locked(deleted_ids)
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"[retention] failed to remove session records: {exc}\n")
        store._cleanup_deleted_hook_state(deleted_ids)
        if config.on_delete == "log":
            for sid in result.deleted:
                _log_deletion(sid, effective_log)

    return result


def delete_sessions(
    store: TraceStore,
    session_ids: list[str],
    config: RetentionConfig,
    log_path: str = "",
) -> int:
    """Delete the given closed sessions. Returns count of sessions deleted.

    Open sessions are skipped. Each deleted session's checkpoint, approval
    records, dataset entries and hook state are removed with it.
    """
    return len(_delete_sessions(store, session_ids, config, log_path).deleted)


def _log_deletion(session_id: str, log_path: str) -> None:
    """Append a deletion record to the retention log."""
    p = Path(log_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"deleted_at": ts, "session_id": session_id}) + "\n")


# ---------------------------------------------------------------------------
# CLI handlers
# ---------------------------------------------------------------------------

def retention_protections(store: TraceStore, config: RetentionConfig, days: float) -> dict:
    return {
        "min_age_days": config.min_age_days,
        "active_holds": len(active_holds(store)),
        "floor_meets_requirement": config.min_age_days >= days,
    }


def format_protections(info: dict, days: float | None) -> str:
    result = "meets" if info["floor_meets_requirement"] else "below"
    comparison = f" ({result} {days:g} days required)" if days is not None else ""
    return (
        f"Retention floor: {info['min_age_days']} days{comparison}\n"
        f"Active holds: {info['active_holds']}\n"
    )


def cmd_retention_status(args: argparse.Namespace, out: TextIO = sys.stdout) -> int:
    store = TraceStore(args.trace_dir)
    config = RetentionConfig.load(getattr(args, "config", None))
    # Also with no sessions, when get_retention_status applies no limit.
    config.validate_limits()
    status = get_retention_status(store, config)
    _write_status(status, out)
    days = getattr(args, "retention_days", None)
    out.write(format_protections(retention_protections(store, config, days or 0), days))
    warning = claude_retention_warning(config.min_age_days)
    if warning:
        out.write(f"WARNING: {warning}\n")
    return 0


def _write_status(status: RetentionStatus, out: TextIO) -> None:
    if status.session_count == 0:
        out.write("No sessions found.\n")
        return

    out.write(f"Sessions:    {status.session_count}\n")
    if status.oldest_session_id:
        out.write(f"Oldest:      {status.oldest_session_id[:16]} "
                  f"({status.oldest_session_age_days:.1f} days ago)\n")
    out.write(f"Size:        {status.total_size_mb:.1f} MB\n")
    if status.open_session_count:
        out.write(f"Open:        {status.open_session_count} session(s), "
                  "kept and not counted by limits\n")

    if status.sessions_to_delete:
        out.write(f"\nPolicy would delete: {len(status.sessions_to_delete)} session(s) "
                  f"({status.bytes_to_free_mb:.1f} MB)\n")
        out.write("Run `agent-strace retention clean` to apply.\n")
    else:
        out.write("\nNo sessions exceed retention limits.\n")


def cmd_retention_clean(args: argparse.Namespace, out: TextIO = sys.stdout) -> int:
    store = TraceStore(args.trace_dir)
    config = RetentionConfig.load(getattr(args, "config", None))

    # Allow CLI overrides
    if getattr(args, "max_age_days", None) is not None:
        config.max_age_days = args.max_age_days
    if getattr(args, "max_sessions", None) is not None:
        config.max_sessions = args.max_sessions
    if getattr(args, "max_size_mb", None) is not None:
        config.max_size_mb = args.max_size_mb

    plan = _plan(store, config)
    to_delete = plan.delete
    if not to_delete:
        out.write("Nothing to delete — all sessions are within retention limits.\n")
    elif getattr(args, "dry_run", False):
        bytes_to_free = sum(
            _retained_session_size_bytes(store, sid) for sid in to_delete
        )
        mb_to_free = bytes_to_free / (1024 * 1024)
        out.write(f"Would delete: {len(to_delete)} session(s) ({mb_to_free:.1f} MB)\n")
        for sid in to_delete:
            out.write(f"  {sid}\n")
    else:
        result = _delete_sessions(store, to_delete, config)
        mb_freed = result.bytes_freed / (1024 * 1024)
        out.write(f"Deleted: {len(result.deleted)} session(s) ({mb_freed:.1f} MB freed)\n")
        plan.open_ids.update(result.kept_open)
        plan.held.update(result.kept_held)
        plan.young.update(result.kept_young)
    if plan.open_ids:
        out.write(f"Kept: {len(plan.open_ids)} open session(s)\n")
    if plan.held or config.min_age_days:
        out.write(f"Kept: {len(plan.held)} held, {len(plan.young)} below the retention floor\n")
    return 0


def cmd_retention(args: argparse.Namespace, out: TextIO = sys.stdout) -> int:
    sub = getattr(args, "retention_command", None)
    try:
        if sub == "status":
            return cmd_retention_status(args, out)
        if sub == "clean":
            return cmd_retention_clean(args, out)
        if sub == "hold":
            return cmd_hold(TraceStore(args.trace_dir), args, out)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"[retention] {inert(exc)}\n")
        return 2
    sys.stderr.write(
        "Usage: agent-strace retention <status|clean|hold>\n"
        "Run agent-strace retention --help for details.\n"
    )
    return 1
