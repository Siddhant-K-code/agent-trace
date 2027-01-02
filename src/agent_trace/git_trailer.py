"""Opt-in git ``prepare-commit-msg`` hook and ``Agent-Strace-Session`` trailers.

``agent-strace setup --git-trailer`` installs an opt-in ``prepare-commit-msg``
hook in the current git repository. When an active recorded session in the
current worktree wrote at least one staged file, the hook appends one
``Agent-Strace-Session: <session-id>`` trailer per matching session to the
commit message before the comment/scissors section.

The hook never rewrites existing commits (amends, merges, squashes, rebases,
cherry-picks, and reverts are skipped) and never blocks a commit when reading
trace data or writing trailers fails.

``agent-strace review`` checks local writes before accepting ``Agent-Strace-Session`` trailers as
strong ``commit_trailer`` links and reports unknown or malformed trailers
without trusting or linking them.

No third-party dependencies; stdlib only.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .external_evidence import MAX_COMMITS, _git, final_trailer_block
from .fileutil import has_untrusted_symlink, write_atomic
from .models import EventType, SessionMeta, usable_object, usable_text, usable_time
from .session_paths import session_cwd
from .session_worktrees import real_path
from .store import (
    DEFAULT_TRACE_DIR,
    TRACE_DIR_ENV,
    TraceStore,
    validate_session_id,
    validate_stored_id,
)

TRAILER_KEY = "Agent-Strace-Session"
TRAILER_LINK = "commit_trailer"
HOOK_NAME = "prepare-commit-msg"
HOOK_MARKER = "# agent-strace:git-trailer"
CHAINED_SUFFIX = ".pre-agent-strace"
_MAX_LINK_SCAN = 200

# Commit sources where the commit already exists or is a merge/squash.
_SKIP_SOURCES = frozenset({"commit", "merge", "squash"})
# State files under the per-worktree git dir that indicate history replay.
_REPLAY_STATE_MARKERS = ("rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD")

_TRAILER_LINE_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]*):[ \t]*(.*)$")
_WINDOWS_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/]{2})")

_HOOK_SCRIPT = (
    "#!/bin/sh\n"
    f"{HOOK_MARKER}\n"
    "# Installed by `agent-strace setup --git-trailer`.\n"
    'chained="${0}.pre-agent-strace"\n'
    'if [ -x "$chained" ]; then\n'
    '    "$chained" "$@" || exit $?\n'
    "fi\n"
    'case "$2" in commit|merge|squash) exit 0 ;; esac\n'
    'git_dir=$(git rev-parse --absolute-git-dir) || exit 0\n'
    f"for state in {' '.join(_REPLAY_STATE_MARKERS)}; do\n"
    '    if [ -e "$git_dir/$state" ]; then exit 0; fi\n'
    "done\n"
    'if [ -n "${AGENT_STRACE_BIN:-}" ]; then\n'
    '    "${AGENT_STRACE_BIN}" hook prepare-commit-msg "$@" || true\n'
    "elif command -v agent-strace >/dev/null 2>&1; then\n"
    '    agent-strace hook prepare-commit-msg "$@" || true\n'
    "fi\n"
)


class GitTrailerError(Exception):
    """Installing or resolving the git trailer hook failed."""


class _OutsideRepository(GitTrailerError):
    """Git could not identify the current worktree."""


@dataclass(frozen=True)
class HookInstallResult:
    """Outcome of ``install_git_trailer_hook``."""

    hook_path: Path
    chained_path: Path | None
    created: bool
    updated: bool
    unchanged: bool
    hooks_path_configured: str | None


@dataclass(frozen=True)
class GitTrailerStatus:
    """Read-only status of the git trailer hook for a directory."""

    in_repo: bool
    installed: bool
    hook_path: Path | None
    chained_path: Path | None
    hooks_path_configured: str | None
    executable: bool
    reason: str


@dataclass(frozen=True)
class UnknownTrailerSession:
    """A trailer without a matching local write in the named commit."""

    session_id: str
    commits: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "commits": list(self.commits),
        }


# ---------------------------------------------------------------------------
# Hook installation and read-only verification
# ---------------------------------------------------------------------------

def resolve_hooks_dir(cwd: str | Path = ".") -> tuple[Path, Path, str | None]:
    """Return ``(toplevel, hooks_dir, core_hooks_path)`` for *cwd*.

    Raises :class:`GitTrailerError` when *cwd* is not inside a git repository
    or git cannot resolve the hooks directory.
    """
    top = _git(["rev-parse", "--show-toplevel"], cwd, clean_repo=True)
    if not top:
        raise _OutsideRepository("Not inside a git repository.")
    toplevel = Path(top.rstrip("\n"))
    config = _git(["config", "--show-scope", "--path", "--get", "core.hooksPath"],
                  toplevel, clean_repo=True)
    paths = _git(["rev-parse", "--path-format=absolute", "--git-common-dir", "--git-path", "hooks"],
                 toplevel, clean_repo=True)
    if not paths or len(paths.splitlines()) != 2:
        raise GitTrailerError("Could not resolve git hooks directory.")
    common, hooks_dir = map(Path, paths.splitlines())
    # Linked worktrees share the common Git directory, which can be
    # outside this checkout. Never move a hook manager's working files.
    manual = 'Add this line to your own prepare-commit-msg hook manually: agent-strace hook prepare-commit-msg "$@"'
    scope, _, configured = (config or "").rstrip("\n").partition("\t")
    if not config and hooks_dir != common / "hooks":
        raise GitTrailerError(f"Cannot determine core.hooksPath scope. {manual}")
    if config and scope not in {"local", "worktree"}:
        raise GitTrailerError(f"Refusing {scope} core.hooksPath. {manual}")
    resolved = hooks_dir.resolve()
    if not resolved.is_relative_to(common.resolve()):
        location = "in the working tree" if resolved.is_relative_to(toplevel.resolve()) else "outside the repository"
        raise GitTrailerError(f"Refusing hooks directory {location}: {hooks_dir}. {manual}")
    return toplevel, hooks_dir, configured or None


def _is_executable(path: Path) -> bool:
    if os.name == "nt":
        return True
    try:
        return bool(path.stat().st_mode & 0o111)
    except OSError:
        return False


def install_git_trailer_hook(cwd: str | Path = ".") -> HookInstallResult:
    """Install or update the opt-in ``prepare-commit-msg`` git hook in *cwd*."""
    _, hooks_dir, configured = resolve_hooks_dir(cwd)
    resolved_dir = hooks_dir.resolve()
    if has_untrusted_symlink(resolved_dir):
        raise GitTrailerError(f"Refusing to write into an untrusted symlinked directory: {hooks_dir}")

    raw_hook = hooks_dir / HOOK_NAME
    raw_chained = hooks_dir / f"{HOOK_NAME}{CHAINED_SUFFIX}"
    hook_path = resolved_dir / HOOK_NAME
    chained_path = resolved_dir / f"{HOOK_NAME}{CHAINED_SUFFIX}"

    if raw_hook.is_symlink() or hook_path.is_symlink():
        raise GitTrailerError(f"Refusing to overwrite symlinked hook: {hook_path}")
    if raw_chained.is_symlink() or chained_path.is_symlink():
        raise GitTrailerError(f"Refusing to use symlinked chained hook path: {chained_path}")

    resolved_dir.mkdir(parents=True, exist_ok=True)

    if hook_path.exists():
        if not hook_path.is_file():
            raise GitTrailerError(f"Hook path exists and is not a regular file: {hook_path}")
        try:
            existing = hook_path.read_bytes().decode("utf-8", "surrogateescape")
        except OSError as exc:
            raise GitTrailerError(f"Could not read existing hook {hook_path}: {exc}") from exc

        if HOOK_MARKER in existing:
            chained = chained_path if chained_path.exists() else None
            if existing == _HOOK_SCRIPT and _is_executable(hook_path):
                return HookInstallResult(
                    hook_path=hook_path,
                    chained_path=chained,
                    created=False,
                    updated=False,
                    unchanged=True,
                    hooks_path_configured=configured,
                )
            write_atomic(hook_path, _HOOK_SCRIPT, mode=0o755)
            return HookInstallResult(
                hook_path=hook_path,
                chained_path=chained,
                created=False,
                updated=True,
                unchanged=False,
                hooks_path_configured=configured,
            )

        if chained_path.exists() or chained_path.is_symlink():
            raise GitTrailerError(
                f"Cannot chain existing {HOOK_NAME} hook because {chained_path} already exists. "
                "Remove or merge it manually before running `agent-strace setup --git-trailer`."
            )

        os.replace(hook_path, chained_path)
        try:
            write_atomic(hook_path, _HOOK_SCRIPT, mode=0o755)
        except BaseException:
            try:
                os.replace(chained_path, hook_path)
            except OSError:
                pass
            raise
        return HookInstallResult(
            hook_path=hook_path,
            chained_path=chained_path,
            created=False,
            updated=True,
            unchanged=False,
            hooks_path_configured=configured,
        )

    write_atomic(hook_path, _HOOK_SCRIPT, mode=0o755)
    return HookInstallResult(
        hook_path=hook_path,
        chained_path=chained_path if chained_path.exists() else None,
        created=True,
        updated=False,
        unchanged=False,
        hooks_path_configured=configured,
    )


def verify_git_trailer_hook(cwd: str | Path = ".") -> GitTrailerStatus:
    """Inspect whether the git trailer hook is installed in *cwd* without writing."""
    try:
        _, hooks_dir, configured = resolve_hooks_dir(cwd)
    except GitTrailerError as exc:
        return GitTrailerStatus(
            in_repo=not isinstance(exc, _OutsideRepository),
            installed=False,
            hook_path=None,
            chained_path=None,
            hooks_path_configured=None,
            executable=False,
            reason=str(exc),
        )

    resolved_dir = hooks_dir.resolve()
    raw_hook = hooks_dir / HOOK_NAME
    hook_path = resolved_dir / HOOK_NAME
    chained_candidate = resolved_dir / f"{HOOK_NAME}{CHAINED_SUFFIX}"
    chained_path = chained_candidate if chained_candidate.exists() else None

    if raw_hook.is_symlink() or hook_path.is_symlink():
        return GitTrailerStatus(
            in_repo=True,
            installed=False,
            hook_path=hook_path,
            chained_path=chained_path,
            hooks_path_configured=configured,
            executable=False,
            reason="hook path is a symlink",
        )

    if not hook_path.exists() or not hook_path.is_file():
        return GitTrailerStatus(
            in_repo=True,
            installed=False,
            hook_path=hook_path,
            chained_path=chained_path,
            hooks_path_configured=configured,
            executable=False,
            reason="not installed",
        )

    try:
        content = hook_path.read_bytes().decode("utf-8", "surrogateescape")
    except OSError:
        return GitTrailerStatus(
            in_repo=True,
            installed=False,
            hook_path=hook_path,
            chained_path=chained_path,
            hooks_path_configured=configured,
            executable=False,
            reason="hook file could not be read",
        )

    if HOOK_MARKER not in content:
        return GitTrailerStatus(
            in_repo=True,
            installed=False,
            hook_path=hook_path,
            chained_path=chained_path,
            hooks_path_configured=configured,
            executable=_is_executable(hook_path),
            reason="existing prepare-commit-msg hook is not managed by agent-strace",
        )

    executable = _is_executable(hook_path)
    if not executable:
        return GitTrailerStatus(
            in_repo=True,
            installed=False,
            hook_path=hook_path,
            chained_path=chained_path,
            hooks_path_configured=configured,
            executable=False,
            reason="hook is not executable",
        )

    return GitTrailerStatus(
        in_repo=True,
        installed=True,
        hook_path=hook_path,
        chained_path=chained_path,
        hooks_path_configured=configured,
        executable=True,
        reason="installed",
    )


def format_git_trailer_status(status: GitTrailerStatus) -> str:
    """Return a single-line summary of :class:`GitTrailerStatus`."""
    if not status.in_repo:
        return "not installed (outside a git repository)"
    if status.installed:
        if status.chained_path is not None:
            return f"installed ({status.hook_path}, chaining {status.chained_path.name})"
        return f"installed ({status.hook_path})"
    if status.reason == "not installed":
        return "not installed"
    return f"not installed ({status.reason})"


# ---------------------------------------------------------------------------
# prepare-commit-msg hook execution
# ---------------------------------------------------------------------------

def _is_absolute(path: str) -> bool:
    return path.startswith("/") or bool(_WINDOWS_ABSOLUTE_RE.match(path))


def _path_inside_worktree(path_str: str, worktree_real: str) -> bool:
    resolved = real_path(path_str)
    if not resolved or not worktree_real:
        return False
    try:
        common = os.path.commonpath([resolved, worktree_real])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(worktree_real)


def _session_ended_in_events(events: Sequence[Any]) -> bool:
    """Return True when the event stream ended after its last start."""
    last_start = -1
    last_end = -1
    for idx, event in enumerate(events):
        etype = getattr(event, "event_type", None)
        if etype == EventType.SESSION_START:
            last_start = idx
        elif etype == EventType.SESSION_END:
            last_end = idx
    return last_end >= 0 and last_end > last_start


def _marker_candidates(store: TraceStore) -> list[str]:
    """Read session IDs from active-session markers without following symlinks."""
    found: list[str] = []
    seen: set[str] = set()
    try:
        markers = sorted(store.base_dir.glob(".active-session*"))
    except OSError:
        return found
    for marker in markers:
        try:
            if marker.is_symlink() or not marker.is_file():
                continue
            sid = marker.read_text(encoding="utf-8").strip()
            validate_stored_id(sid, "session ID")
        except (OSError, ValueError):
            continue
        if sid not in seen:
            seen.add(sid)
            found.append(sid)
    return found


def _session_repo_writes(
    events: list[Any],
    session_dir: str,
    worktree_real: str,
) -> set[str]:
    """Return repo-relative POSIX paths written by *events* inside *worktree_real*."""
    from .reviewability import _repo_path, _written_paths

    cwd_abs = os.path.realpath(session_dir) if session_dir else ""
    matched: set[str] = set()
    for raw in _written_paths(events):
        if _is_absolute(raw):
            abs_path = raw
        elif cwd_abs:
            abs_path = os.path.normpath(os.path.join(cwd_abs, raw))
        else:
            continue
        rel = _repo_path(abs_path, worktree_real)
        if rel:
            matched.add(rel)
    return matched


def _resolve_root_session(
    store: TraceStore,
    meta: SessionMeta,
) -> SessionMeta | None:
    """Walk ``parent_session_id`` up to the root session, returning None on cycle/error."""
    current = meta
    visited = {current.session_id}
    for _ in range(16):
        parent_id = usable_text(current.parent_session_id)
        if not parent_id:
            return current
        if parent_id in visited:
            return None
        visited.add(parent_id)
        try:
            current = store.load_meta(parent_id)
        except Exception:
            return None
    return None


def _is_only_session_trailers(lines: Sequence[str]) -> bool:
    if not lines:
        return False
    for line in lines:
        match = _TRAILER_LINE_RE.match(line)
        if not match or match.group(1).lower() != TRAILER_KEY.lower():
            return False
    return True


def _existing_session_trailers(body_lines: Sequence[str]) -> set[str]:
    """Extract existing ``Agent-Strace-Session`` values from the final paragraph."""
    end = len(body_lines)
    while end > 0 and not body_lines[end - 1].strip():
        end -= 1
    start = end
    while start > 0 and body_lines[start - 1].strip():
        start -= 1
    paragraph = body_lines[start:end]
    found: set[str] = set()
    for line in paragraph:
        match = _TRAILER_LINE_RE.match(line)
        if match and match.group(1).lower() == TRAILER_KEY.lower():
            val = match.group(2).strip()
            if val:
                found.add(val)
    return found


def append_session_trailers(
    commit_msg_path: Path,
    session_ids: Sequence[str],
    *,
    comment_char: str = "#",
) -> list[str]:
    """Append missing ``Agent-Strace-Session`` trailers before comments/scissors.

    Returns the list of newly appended session IDs. Does not touch the file
    when no trailer needs to be added.
    """
    deduped: list[str] = []
    seen_req: set[str] = set()
    for sid in session_ids:
        if sid and sid not in seen_req:
            seen_req.add(sid)
            deduped.append(sid)
    if not deduped:
        return []

    raw = commit_msg_path.read_bytes().decode("utf-8", "surrogateescape")
    nl = "\r\n" if "\r\n" in raw else "\n"
    normalised = raw.replace("\r\n", "\n")
    lines = normalised.split("\n")
    if lines and lines[-1] == "":
        lines.pop()

    cchar = "#" if not comment_char or comment_char == "auto" else comment_char
    scissors_re = re.compile(rf"^{re.escape(cchar)}\s*-{{8,}}\s*>8")

    scissors_idx = len(lines)
    for idx, line in enumerate(lines):
        if scissors_re.match(line):
            scissors_idx = idx
            break

    pre = lines[:scissors_idx]
    scissors_tail = lines[scissors_idx:]

    # Peel trailing blank lines and any contiguous comment block before scissors.
    end = len(pre)
    while end > 0 and not pre[end - 1].strip():
        end -= 1
    comment_start = end
    while comment_start > 0 and pre[comment_start - 1].startswith(cchar):
        comment_start -= 1

    if comment_start < end:
        comment_tail = pre[comment_start:end]
        body_end = comment_start
    else:
        comment_tail = []
        body_end = end

    while body_end > 0 and not pre[body_end - 1].strip():
        body_end -= 1
    body_lines = pre[:body_end]
    tail_lines = [*comment_tail, *scissors_tail]

    existing = _existing_session_trailers(body_lines)
    to_add = [sid for sid in deduped if sid not in existing]
    if not to_add:
        return []

    trailer_lines = [f"{TRAILER_KEY}: {sid}" for sid in to_add]

    if not body_lines:
        out_lines = list(trailer_lines)
    else:
        body_text = "\n".join(body_lines)
        # Find last non-empty paragraph of body_lines.
        p_start = len(body_lines)
        while p_start > 0 and body_lines[p_start - 1].strip():
            p_start -= 1
        last_para = body_lines[p_start:]
        ends_with_trailers = bool(final_trailer_block(body_text)) or (
            p_start == 0 and _is_only_session_trailers(last_para)
        )
        if ends_with_trailers:
            out_lines = [*body_lines, *trailer_lines]
        else:
            out_lines = [*body_lines, "", *trailer_lines]

    if tail_lines:
        out_lines.extend(["", *tail_lines])

    new_text = nl.join(out_lines) + nl
    write_atomic(commit_msg_path, new_text)
    return to_add


def prepare_commit_msg(
    commit_msg_file: str,
    commit_source: str = "",
    commit_sha: str = "",
    *,
    cwd: str | Path | None = None,
    trace_dir: str | Path | None = None,
) -> list[str]:
    """Append ``Agent-Strace-Session`` trailers for active sessions touching staged files.

    Returns the list of newly appended session IDs.
    """
    _ = commit_sha  # accepted for git hook signature parity
    if commit_source in _SKIP_SOURCES:
        return []

    msg_path = Path(commit_msg_file)
    if not msg_path.is_file():
        return []

    top = _git(["rev-parse", "--show-toplevel"], cwd)
    git_dir_text = _git(["rev-parse", "--absolute-git-dir"], cwd)
    if not top or not git_dir_text:
        return []
    worktree_root = Path(top.rstrip("\n"))
    git_dir = Path(git_dir_text.rstrip("\n"))

    for marker in _REPLAY_STATE_MARKERS:
        if (git_dir / marker).exists():
            return []

    # Clean `git revert --no-edit` leaves no REVERT_HEAD and passes source="message",
    # but creates MERGE_MSG and starts the message with `Revert "`.
    if (git_dir / "MERGE_MSG").is_file():
        try:
            raw_head = msg_path.read_bytes().decode("utf-8", "surrogateescape")
        except OSError:
            return []
        first_line = raw_head.splitlines()[0].strip() if raw_head.splitlines() else ""
        if first_line.startswith('Revert "'):
            return []

    # Keep Git's temporary GIT_INDEX_FILE, in particular for git commit -a.
    diff_out = _git(
        ["diff", "--cached", "--name-only", "--no-renames", "--no-ext-diff", "-z", "--"],
        worktree_root,
    )
    if not diff_out:
        return []
    staged = {entry for entry in diff_out.split("\x00") if entry}
    if not staged:
        return []

    worktree_real = real_path(str(worktree_root))
    if not worktree_real:
        return []
    explicit = trace_dir if trace_dir is not None else os.environ.get(TRACE_DIR_ENV)
    if explicit:
        stores = {worktree_root / explicit}
    else:
        # Agent hooks record relative to the agent's working directory.
        # Check only ancestors of staged files, never scan the whole tree.
        stores = {
            worktree_root / parent / DEFAULT_TRACE_DIR
            for name in staged for parent in Path(name).parents
        }

    matched: dict[str, float] = {}
    for path in stores:
        if not path.is_dir() or (not explicit and not _path_inside_worktree(str(path), worktree_real)):
            continue
        try:
            store = TraceStore(path, read_only=True)
            _match_active_sessions(store, worktree_real, staged, matched)
        except (OSError, ValueError):
            continue
    if not matched:
        return []
    ordered_ids = sorted(matched, key=lambda sid: (matched[sid], sid))
    comment_char = _git(["config", "--get", "core.commentChar"], worktree_root)
    return append_session_trailers(msg_path, ordered_ids, comment_char=(comment_char or "").strip() or "#")


def _match_active_sessions(
    store: TraceStore, worktree_real: str, staged: set[str], matched: dict[str, float],
) -> None:
    # A missing end event alone cannot distinguish a live session from a crash.
    candidate_ids = _marker_candidates(store)[:_MAX_LINK_SCAN]
    if not candidate_ids:
        return
    parent_map = _children_by_parent(store)
    for sid in candidate_ids:
        try:
            meta = store.load_meta(sid)
            events = store.load_events(sid)
        except (OSError, ValueError, TypeError):
            continue
        if meta.ended_at is not None or _session_ended_in_events(events):
            continue
        written = _tree_writes(store, meta, events, parent_map, worktree_real)
        if not (written & staged):
            continue
        target_meta = _resolve_root_session(store, meta)
        if target_meta is None or target_meta.ended_at is not None:
            continue
        target_id = target_meta.session_id
        try:
            validate_session_id(target_id)
        except ValueError:
            continue
        started = usable_time(target_meta.started_at) or 0.0
        if target_id not in matched or started < matched[target_id]:
            matched[target_id] = started


def _children_by_parent(store: TraceStore) -> dict[str, list[SessionMeta]]:
    parent_map: dict[str, list[SessionMeta]] = {}
    for meta in store.list_sessions():
        parent_id = usable_text(meta.parent_session_id)
        if parent_id:
            parent_map.setdefault(parent_id, []).append(meta)

    return parent_map


def _tree_writes(
    store: TraceStore, meta: SessionMeta, events: list[Any],
    parent_map: dict[str, list[SessionMeta]], root: str,
) -> set[str]:
    """Use the same worktree and subagent rules for writing and checking a trailer."""
    from .reviewability import _session_events

    written: set[str] = set()
    queue = [(meta, events, "")]
    seen: set[str] = set()
    while queue:
        current, stream, inherited = queue.pop()
        if current.session_id in seen:
            continue
        seen.add(current.session_id)
        working_dir = usable_text(usable_object(current.attribution).get("working_dir"))
        ev_cwd = session_cwd(stream)
        if any(path and not _path_inside_worktree(path, root) for path in (working_dir, ev_cwd)):
            continue
        directory = ev_cwd or working_dir or inherited
        if not directory:
            continue
        written.update(_session_repo_writes(stream, directory, root))
        for child in parent_map.get(current.session_id, ()):
            queue.append((child, _session_events(store, child.session_id), directory))
    return written


# ---------------------------------------------------------------------------
# Commit trailer extraction and resolution for `review`
# ---------------------------------------------------------------------------

def _trailer_block_allowing_empty_session(message: str) -> list[str]:
    """Return the final trailer block, also recognising empty ``Agent-Strace-Session:`` lines."""
    block = final_trailer_block(message)
    if block:
        return block
    lines = message.replace("\r\n", "\n").split("\n")
    end = len(lines)
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    start = end
    while start > 0 and lines[start - 1].strip():
        start -= 1
    if start == 0 or start == end:
        return []
    paragraph = lines[start:end]
    saw_empty_session = False
    continuable = False
    for line in paragraph:
        match = _TRAILER_LINE_RE.match(line)
        if match:
            key, val = match.group(1), match.group(2)
            if val.strip():
                continuable = True
            elif key.lower() == TRAILER_KEY.lower():
                saw_empty_session = True
                continuable = True
            else:
                return []
        elif line[:1] in (" ", "\t") and continuable:
            continue
        else:
            return []
    return paragraph if saw_empty_session else []


def extract_session_trailers(message: str) -> tuple[list[str], list[str]]:
    """Return ``(valid_ids, malformed_values)`` from the final trailer block.

    Only ``Agent-Strace-Session`` lines inside the final trailer block are
    inspected. Continuation lines and prose outside the trailer block are
    ignored.
    """
    valid: list[str] = []
    malformed: list[str] = []
    seen_valid: set[str] = set()
    seen_bad: set[str] = set()

    for line in _trailer_block_allowing_empty_session(message):
        match = _TRAILER_LINE_RE.match(line)
        if not match or match.group(1).lower() != TRAILER_KEY.lower():
            continue
        value = match.group(2).strip()
        is_valid = False
        if (
            value
            and not any(ch.isspace() for ch in value)
            and "/" not in value
            and "\\" not in value
            and value not in {".", ".."}
        ):
            try:
                validate_stored_id(value, "session ID")
                is_valid = True
            except ValueError:
                is_valid = False
        if is_valid:
            if value not in seen_valid:
                seen_valid.add(value)
                valid.append(value)
        else:
            label = value if value else "<empty>"
            if label not in seen_bad:
                seen_bad.add(label)
                malformed.append(label)
    return valid, malformed


def _read_commit_messages(
    *,
    commits: str = "",
    changed_files: Sequence[str] | None = None,
    cwd: str | Path = ".",
) -> list[tuple[str, str]]:
    """Read ``(sha, message)`` oldest-first for the review scope."""
    explicit = commits.strip() if commits else ""
    if explicit:
        spec = explicit
        max_count = MAX_COMMITS
    else:
        raw_spec = getattr(changed_files, "spec", "") if changed_files is not None else ""
        if isinstance(raw_spec, str) and raw_spec.strip():
            spec = raw_spec.strip().replace("...", "..", 1)
            max_count = MAX_COMMITS
        else:
            spec = "HEAD"
            max_count = 1

    # NUL separates fields so a record separator in prose cannot invent a commit.
    out = _git(
        ["log", "--reverse", "-z", f"--max-count={max_count}", "--format=%H%x00%B",
         "--end-of-options", spec, "--"],
        cwd, clean_repo=True,
    )
    fields = (out or "").split("\x00")
    return list(zip(fields[::2], fields[1::2]))


def resolve_commit_trailers(
    store: TraceStore,
    *,
    commits: str = "",
    changed_files: Sequence[str] | None = None,
    cwd: str | Path = ".",
) -> tuple[dict[str, frozenset[str]], tuple[UnknownTrailerSession, ...]]:
    """Check each trailer against that commit's paths, never the whole PR diff."""
    from .reviewability import _checkout_for, _session_events

    records = _read_commit_messages(commits=commits, changed_files=changed_files, cwd=cwd)
    writes: dict[str, frozenset[str]] = {}
    linked: dict[str, frozenset[str]] = {}
    unknown: dict[str, list[str]] = {}
    roots: set[str] = set()
    children = None
    for sha, message in records:
        valid_ids, malformed = extract_session_trailers(message)
        paths = None
        for sid in valid_ids:
            if sid not in writes:
                try:
                    meta = store.load_meta(sid)
                except (OSError, ValueError, TypeError):
                    writes[sid] = frozenset()
                else:
                    if children is None:
                        checkout = _checkout_for(changed_files or (), cwd)
                        roots = {checkout.root, *(wt for wt, _ in checkout.worktrees)}
                        children = _children_by_parent(store)
                    events = _session_events(store, sid)
                    writes[sid] = frozenset(
                        path for root in roots if root
                        for path in _tree_writes(store, meta, events, children, root)
                    )
            if writes[sid] and paths is None:
                names = _git(
                    ["show", "--format=", "--name-only", "--no-renames", "--diff-merges=first-parent",
                     "-z", sha, "--"], cwd, clean_repo=True,
                )
                paths = set((names or "").split("\x00"))
            if paths and not writes[sid].isdisjoint(paths):
                linked[sid] = writes[sid]
            else:
                unknown.setdefault(sid, []).append(sha)
        for bad in malformed:
            unknown.setdefault(bad, []).append(sha)

    return linked, tuple(UnknownTrailerSession(sid, tuple(shas)) for sid, shas in unknown.items())


__all__ = [
    "CHAINED_SUFFIX",
    "GitTrailerError",
    "GitTrailerStatus",
    "HOOK_MARKER",
    "HOOK_NAME",
    "HookInstallResult",
    "TRAILER_KEY",
    "TRAILER_LINK",
    "UnknownTrailerSession",
    "append_session_trailers",
    "extract_session_trailers",
    "format_git_trailer_status",
    "install_git_trailer_hook",
    "prepare_commit_msg",
    "resolve_commit_trailers",
    "resolve_hooks_dir",
    "verify_git_trailer_hook",
]
