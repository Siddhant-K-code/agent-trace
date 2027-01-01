"""Policy suggestion: auto-generate .agent-scope.json from observed traces.

Analyses one or more sessions and produces a minimal allow-list policy that
covers exactly the files read/written and commands run. The output is a valid
.agent-scope.json that can be used directly with `agent-strace audit`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from .audit import _extract_urls, policy_check
from .event_data import require_object_event_data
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
        if len(variants) == 1 and variants[0] == base:
            patterns.append(base)
        else:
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

    # Without --output, print the policy and write nothing, so a bare
    # `agent-strace policy` never replaces a hand-written .agent-scope.json.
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
        if not output_path:
            sys.stdout.write(
                "No file written. To write this policy, add --output .agent-scope.json\n"
            )
        return 0

    policy_dict = render_policy_json(suggestion)
    out_path = Path(output_path)
    out_path.write_text(json.dumps(policy_dict, indent=2) + "\n", newline="\n")
    sys.stdout.write(f"Policy written to {out_path}\n")
    return 0
