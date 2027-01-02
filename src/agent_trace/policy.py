"""Policy suggestion: auto-generate .agent-scope.json from observed traces.

Analyses one or more sessions and produces a minimal allow-list policy that
covers exactly the files read/written and commands run. The output is a valid
.agent-scope.json that can be used directly with `agent-strace audit`.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from .audit import _extract_urls, policy_check
from .event_data import require_object_event_data
from .fileutil import commit_atomic, discard_staged
from .global_scope import git_root
from .inert import inert
from .models import EventType
from .store import TraceStore
from .sensitive_paths import normalize_path


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class PolicySuggestion:
    session_ids: list[str]
    files_read: list[str]
    files_written: list[str]
    commands: list[str]
    network_hosts: list[str]
    # Collapsed glob patterns (e.g. src/**/*.py instead of individual files)
    file_read_patterns: list[str]
    file_write_patterns: list[str]
    cmd_patterns: list[str]


# ---------------------------------------------------------------------------
# Pattern collapsing helpers
# ---------------------------------------------------------------------------

_COMMON_DIRS = [
    "src", "tests", "lib", "app", "pkg", "internal",
    "components", "pages", "utils", "helpers",
]


# fnmatch reads these characters as wildcards. render_policy_json wraps each
# one in brackets, so a value copied from a trace matches only itself.
_GLOB_CHARS_RE = re.compile(r"([*?[])")


def _literal(value: str) -> str:
    """Return *value* as an fnmatch pattern that matches only *value*."""
    return _GLOB_CHARS_RE.sub(r"[\1]", value)


def _is_anchored(path: str) -> bool:
    r"""Return True if *path* starts at a root, a drive, a URI or a home directory.

    That is ``/x`` and ``\x``, a UNC share (``\\server\share``,
    ``//server/share``), ``~`` and ``~user``, and a first part with a colon,
    such as the drive in ``C:\x``, ``C:/x`` or ``c:x``, or ``file:``. The
    check reads the text, so it gives the same answer on every system,
    whichever system recorded the session.
    """
    if path.startswith(("/", "\\", "~")):
        return True
    return ":" in re.split(r"[/\\]", path, maxsplit=1)[0]


def _first_part(path: str) -> str:
    r"""Return the first part of *path* split at ``/`` or ``\``, after any ``.`` parts.

    It reads the text, as :func:`_is_anchored` does, so ``..\x/y`` has the
    first part ``..`` on every system. On macOS and Linux, Path gives it the
    first part ``..\x``.
    """
    return next((part for part in re.split(r"[/\\]", path) if part not in ("", ".")), "")


def _top_dir(path: str) -> str | None:
    """Return the first part of *path* if a ``dir/**`` may stand for it, else None.

    A ``dir/**`` made from an anchored path would allow the whole root,
    drive or home directory, and one made from a path whose first part is
    ``..`` would reach outside the project. Such paths are kept as written.
    So is a path that starts with ``./``: older audit releases did not
    resolve the ``./``, so they matched no ``dir/**`` against such a path.
    """
    parts = Path(path).parts
    # The first part skips a leading "./", so "./~/x" has the first part "~".
    first = _first_part(path)
    if not parts or first == ".." or _is_anchored(path) or _is_anchored(first):
        return None
    # Path drops a leading "./", so "./src/a.py" has the first part "src".
    # It stays a literal, which every audit release matches.
    if not path.startswith(parts[0]):
        return None
    return parts[0]


def _collapsed_dirs(paths: list[str]) -> list[str]:
    """Return the top-level directories that 3 or more of *paths* are inside.

    Only a relative path that :func:`_top_dir` accepts counts.
    """
    from collections import Counter
    dir_counts: Counter = Counter()
    for p in paths:
        top_dir = _top_dir(p)
        if top_dir is not None and len(Path(p).parts) > 1:
            dir_counts[top_dir] += 1
    return [top_dir for top_dir, count in dir_counts.items() if count >= 3]


def _collapse_paths(paths: list[str]) -> list[str]:
    """Collapse a list of file paths into minimal glob patterns.

    Groups files by top-level directory and emits ``dir/**`` when 3+
    relative files share one. A path that :func:`_top_dir` rejects, such as
    an absolute, drive, UNC, home, ``..`` or ``./`` path, is kept as-is, and
    so is any other file that no ``dir/**`` covers.
    """
    if not paths:
        return []

    top_dirs = set(_collapsed_dirs(paths))
    collapsed = [f"{top_dir}/**" for top_dir in top_dirs]
    collapsed += [p for p in paths if _top_dir(p) not in top_dirs]
    return sorted(set(collapsed))


def _command_base(cmd: str) -> str:
    """Return the first word of *cmd*, which a command pattern keeps."""
    return cmd.strip().split()[0] if cmd.strip() else cmd


def _collapse_commands(cmds: list[str]) -> list[str]:
    """Collapse commands to their base executable (first token).

    e.g. ``pytest tests/foo.py -x`` → ``pytest *``
    Deduplicates by base command and emits ``<cmd> *`` patterns.
    """
    if not cmds:
        return []

    bases: dict[str, list[str]] = {}
    for cmd in cmds:
        bases.setdefault(_command_base(cmd), []).append(cmd)

    patterns: list[str] = []
    for base, variants in bases.items():
        if not base.strip():
            continue
        if any(v.strip() == base for v in variants):
            patterns.append(base)
        if any(v.strip() != base for v in variants):
            patterns.append(f"{base} *")

    return sorted(patterns)


# ---------------------------------------------------------------------------
# Observation pass
# ---------------------------------------------------------------------------

# observe_session reads the data of every event of these types.
POLICY_DATA_EVENT_TYPES = frozenset({EventType.TOOL_CALL})


def observe_session(store: TraceStore, session_id: str) -> dict:
    """Return raw observations from a single session.

    Each tool call counts as the read, write or command that ``audit``
    checks in it (see :func:`~agent_trace.audit.policy_check`), so a policy
    generated from a session allows that session.

    Raises NonObjectEventDataError, naming the session, when a tool_call
    event's data is not an object.
    """
    events = store.load_events(session_id)
    require_object_event_data(
        events, event_types=POLICY_DATA_EVENT_TYPES, session_id=session_id
    )
    files_read: list[str] = []
    files_written: list[str] = []
    commands: list[str] = []
    network_hosts: list[str] = []

    for event in events:
        if event.event_type != EventType.TOOL_CALL:
            continue
        rule, _tool, values = policy_check(event)

        if rule == "read":
            for value in values:
                path = value.strip()
                # audit checks a read with "." and ".." resolved, so skip
                # /proc and /sys as audit reads the path.
                resolved = normalize_path(path)
                if (
                    path
                    and resolved not in ("/proc", "/sys")
                    and not resolved.startswith(("/proc/", "/sys/"))
                ):
                    files_read.append(path)

        elif rule == "write":
            files_written.extend(path.strip() for path in values if path.strip())

        elif rule == "command":
            for cmd in values:
                commands.append(cmd)
                network_hosts.extend(_extract_urls(cmd))

    return {
        "files_read": files_read,
        "files_written": files_written,
        "commands": commands,
        "network_hosts": network_hosts,
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def suggest_policy(
    store: TraceStore,
    session_ids: list[str],
) -> PolicySuggestion:
    """Analyse *session_ids* and return a PolicySuggestion."""
    all_reads: list[str] = []
    all_writes: list[str] = []
    all_cmds: list[str] = []
    all_hosts: list[str] = []

    for sid in session_ids:
        obs = observe_session(store, sid)
        all_reads.extend(obs["files_read"])
        all_writes.extend(obs["files_written"])
        all_cmds.extend(obs["commands"])
        all_hosts.extend(obs["network_hosts"])

    # Deduplicate preserving order
    def _dedup(lst: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for x in lst:
            if x not in seen:
                seen.add(x)
                out.append(x)
        return out

    reads = _dedup(all_reads)
    writes = _dedup(all_writes)
    cmds = _dedup(all_cmds)
    hosts = _dedup(all_hosts)

    return PolicySuggestion(
        session_ids=session_ids,
        files_read=reads,
        files_written=writes,
        commands=cmds,
        network_hosts=hosts,
        file_read_patterns=_collapse_paths(reads),
        file_write_patterns=_collapse_paths(writes),
        cmd_patterns=_collapse_commands(cmds),
    )


def _policy_paths(patterns: list[str], observed: list[str]) -> list[str]:
    """Return file *patterns* as the policy stores them.

    A ``dir/**`` that :func:`_collapse_paths` made keeps its ``**``, and a
    path from a trace becomes a literal. A pattern that is neither is kept.
    """
    dirs = {f"{top_dir}/**": top_dir for top_dir in _collapsed_dirs(observed)}
    seen = set(observed)
    stored = []
    for p in patterns:
        if p in dirs:
            stored.append(f"{_literal(dirs[p])}/**")
        elif p in seen:
            stored.append(_literal(p))
        else:
            stored.append(p)
    return sorted(set(stored))


def _policy_commands(patterns: list[str], observed: list[str]) -> list[str]:
    """Return command *patterns* as the policy stores them.

    The first word of each command from a trace becomes a literal, and the
    `` *`` that :func:`_collapse_commands` adds stays a wildcard.
    """
    bases = {_command_base(cmd) for cmd in observed}
    stored = []
    for p in patterns:
        if p in bases:
            stored.append(_literal(p))
        elif p.endswith(" *") and p[:-2] in bases:
            stored.append(f"{_literal(p[:-2])} *")
        else:
            stored.append(p)
    return sorted(stored)


def render_policy_json(suggestion: PolicySuggestion) -> dict:
    """Convert a PolicySuggestion to the .agent-scope.json dict format.

    ``audit`` and ``policy backtest`` read each entry with fnmatch, so a
    ``*``, ``?`` or ``[`` in a path, command or host from a trace is
    written as ``[*]``, ``[?]`` or ``[[]``. The policy then allows what the
    sessions touched, such as ``pages/[id].tsx``, and nothing more.
    """
    policy: dict = {}

    files: dict = {}
    if suggestion.file_read_patterns:
        files["read"] = {
            "allow": _policy_paths(suggestion.file_read_patterns, suggestion.files_read),
        }
    if suggestion.file_write_patterns:
        files["write"] = {
            "allow": _policy_paths(suggestion.file_write_patterns, suggestion.files_written),
        }
    if files:
        policy["files"] = files

    if suggestion.cmd_patterns:
        policy["commands"] = {
            "allow": _policy_commands(suggestion.cmd_patterns, suggestion.commands),
        }

    if suggestion.network_hosts:
        policy["network"] = {
            "deny_all": True,
            "allow": sorted({_literal(host) for host in suggestion.network_hosts}),
        }

    return policy


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def format_suggestion(
    suggestion: PolicySuggestion,
    out: TextIO = sys.stdout,
    dry_run: bool = False,
) -> None:
    """Write a human-readable policy suggestion to *out*.

    Each pattern and host goes through inert(), so an escape code or a line
    break from a trace shows as text. The dry-run JSON escapes them already.
    """
    w = out.write
    n = len(suggestion.session_ids)
    w(f"\nPolicy suggestion from {n} session{'s' if n != 1 else ''}:\n\n")

    if suggestion.file_read_patterns:
        w("  Files read (allow):\n")
        for p in suggestion.file_read_patterns:
            w(f"    {inert(p)}\n")
        w("\n")

    if suggestion.file_write_patterns:
        w("  Files written (allow):\n")
        for p in suggestion.file_write_patterns:
            w(f"    {inert(p)}\n")
        w("\n")

    if suggestion.cmd_patterns:
        w("  Commands (allow):\n")
        for p in suggestion.cmd_patterns:
            w(f"    {inert(p)}\n")
        w("\n")

    if suggestion.network_hosts:
        w("  Network hosts (allow):\n")
        for h in sorted(set(suggestion.network_hosts)):
            w(f"    {inert(h)}\n")
        w("\n")

    if dry_run:
        w("Generated policy (dry run):\n\n")
        w(json.dumps(render_policy_json(suggestion), indent=2))
        w("\n\n")


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------

def cmd_policy(args: argparse.Namespace) -> int:
    store = TraceStore(args.trace_dir)

    session_ids_raw: list[str] = getattr(args, "session_ids", []) or []
    output_path = getattr(args, "output", None)
    dry_run = getattr(args, "dry_run", False)

    # If no sessions specified, use all sessions
    if not session_ids_raw:
        all_sessions = store.list_sessions()
        if not all_sessions:
            sys.stderr.write("No sessions found.\n")
            return 1
        session_ids_raw = [s.session_id for s in all_sessions]

    # --output defaults to .agent-scope.json, so only an empty --output ""
    # gets here without a file to write; print the policy instead.
    if not output_path and not dry_run:
        dry_run = True

    # Resolve prefixes
    resolved: list[str] = []
    for sid in session_ids_raw:
        full = store.find_session(sid)
        if not full:
            sys.stderr.write(f"Session not found: {sid}\n")
            return 1
        resolved.append(full)

    suggestion = suggest_policy(store, resolved)

    if dry_run or not output_path:
        format_suggestion(suggestion, dry_run=True)
        return 0

    policy_dict = render_policy_json(suggestion)
    out_path = Path(output_path)
    try:
        backup = write_policy_file(out_path, json.dumps(policy_dict, indent=2) + "\n")
    except PolicyPathError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    if backup is not None:
        sys.stderr.write(f"Backed up the previous policy file: {inert(backup)}\n")
    sys.stdout.write(f"Policy written to {out_path}\n")
    return 0


# ---------------------------------------------------------------------------
# Writing the policy file
# ---------------------------------------------------------------------------

def write_policy_file(path: Path, text: str) -> Path | None:
    """Write *text* to *path*, first keeping the content it replaces in ``<name>.agent-strace.bak``.

    Returns the backup path, or None when there was no file to back up. A
    file that already holds *text* is left as it is, with no backup.

    The suffix is setup's, so a ``<name>.bak`` the user made is never
    replaced. setup keeps its copy once, since that copy holds the file from
    before agent-strace changed it. A policy file is generated again and
    again, and a hand-written one may be edited between runs, so this backup
    is replaced on every run: it always holds the version this run replaced.

    Both files are written atomically. The policy keeps the mode of the file
    it replaces, or gets the default mode of a new file, 0666 less the umask,
    and the backup gets the mode of the file it copies. A symlinked *path*
    stays a link: its target is replaced, and the backup goes beside *path*.
    A file the user cannot write, such as a read-only one, raises
    PermissionError with nothing written, as the plain write before did: a
    rename would replace it.

    A *path* that leads out of its project folder (see _project_folder), by
    a link to a file elsewhere or through a linked folder, raises
    PolicyPathError before anything is read or written. Otherwise a link a
    repository ships would have this replace a file of the user's, such as
    a dotfile, and copy that file's content into the backup beside *path*.
    """
    target = _target_inside_project(path)
    data = text.encode("utf-8")
    try:
        previous = target.read_bytes()
    except FileNotFoundError:
        _replace_bytes(target, data, None)
        return None
    if not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
    if previous == data:
        return None
    mode = stat.S_IMODE(os.stat(target).st_mode)
    backup = path.with_name(path.name + ".agent-strace.bak")
    _replace_bytes(backup, previous, mode)
    _replace_bytes(target, data, mode)
    return backup


class PolicyPathError(ValueError):
    """A policy file path that leads out of its project folder. The message is the line to print."""


def _real(path: Path | str) -> Path:
    return Path(os.path.realpath(path))


def _real_home() -> Path | None:
    try:
        return _real(Path.home())
    except (OSError, RuntimeError, KeyError):
        return None


def _project_folder(folder: Path) -> Path:
    """Return the folder that a policy file in *folder*, an absolute path, may lead into.

    That is the git work tree, or outside git the folder itself, as for
    the setup that hooks record (config_inventory): the current
    directory's when *folder* is in it, so the default ``.agent-scope.json``
    may lead anywhere in the current work tree or, outside git, the current
    directory. Any other *folder* gets its own work tree, the nearest one
    above it, or itself. A work tree that is the home folder or above it,
    such as a dotfiles repository in the home folder, holds the user's own
    files, so it does not count: the limit is then the folder itself.
    """
    home = _real_home()

    def limit(start: Path) -> Path:
        root = git_root(start)
        if root is None or (home is not None and home.is_relative_to(_real(root))):
            return start
        return root

    current = limit(Path(os.getcwd()))
    return current if folder.is_relative_to(current) else limit(folder)


def _target_inside_project(path: Path) -> Path:
    """Return the file that writing *path* replaces, resolving every link on the way.

    Raises PolicyPathError, naming *path* and where it leads, when that
    file, or the folder that gets the backup beside *path*, is outside the
    project folder of the folder that holds *path*, or when the links do
    not end, as in a loop.
    """
    target = _real(path)
    if os.path.islink(target):
        raise PolicyPathError(f"Not written: {inert(path)} is a link that does not resolve to a file")
    folder = _real(_project_folder(Path(os.path.abspath(path)).parent))
    if not target.is_relative_to(folder):
        raise PolicyPathError(
            f"Not written: {inert(path)} links to {inert(target)}, outside {inert(folder)}"
        )
    beside = _real(path.parent)
    if not beside.is_relative_to(folder):
        # A linked folder out of the project holding a link back into it.
        raise PolicyPathError(
            f"Not written: the folder of {inert(path)} links to {inert(beside)}, outside {inert(folder)}"
        )
    return target


def _replace_bytes(path: Path, data: bytes, mode: int | None) -> None:
    """Write *data* to a new file beside *path*, then rename it over *path*.

    With *mode* None the new file gets 0666 less the umask, as a plain write
    gives a new file.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    for _ in range(100):
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
        try:
            descriptor = os.open(temporary, flags, 0o666)
        except FileExistsError:
            continue
        break
    else:
        raise FileExistsError(f"no free temporary name beside {inert(path)}")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        commit_atomic(str(temporary), path)
    except BaseException:
        discard_staged(str(temporary))
        raise
