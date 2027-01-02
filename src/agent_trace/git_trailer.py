"""Opt-in git ``prepare-commit-msg`` hook and ``Agent-Strace-Session`` trailers.

``agent-strace setup --git-trailer`` installs an opt-in ``prepare-commit-msg``
hook in the current git repository. When an active recorded session in the
current worktree wrote at least one staged file, the hook appends one
``Agent-Strace-Session: <session-id>`` trailer per matching session to the
commit message before the comment/scissors section.

The hook never rewrites existing commits (amends, merges, squashes, rebases,
cherry-picks, and reverts are skipped) and never blocks a commit when reading
trace data or writing trailers fails.

``agent-strace review`` resolves known ``Agent-Strace-Session`` trailers as
strong ``commit_trailer`` links and reports unknown or malformed trailers
without trusting or linking them.

No third-party dependencies; stdlib only.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .external_evidence import MAX_COMMITS, final_trailer_block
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
_GIT_TIMEOUT = 10.0

# Git environment variables that redirect repository/index discovery.
_GIT_REPO_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX")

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
    'if [ -n "${AGENT_STRACE_BIN:-}" ]; then\n'
    '    "${AGENT_STRACE_BIN}" hook prepare-commit-msg "$@" || true\n'
    "elif command -v agent-strace >/dev/null 2>&1; then\n"
    '    agent-strace hook prepare-commit-msg "$@" || true\n'
    "fi\n"
)


class GitTrailerError(Exception):
    """Installing or resolving the git trailer hook failed."""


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
    """An ``Agent-Strace-Session`` trailer that did not match any local session."""

    session_id: str
    commits: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "commits": list(self.commits),
        }


# ---------------------------------------------------------------------------
# Git subprocess helper (Popen only — immune to subprocess.run test patches)
# ---------------------------------------------------------------------------

def _git_env(*, clean_env: bool) -> dict[str, str] | None:
    if not clean_env:
        return None
    env = dict(os.environ)
    for key in _GIT_REPO_ENV:
        env.pop(key, None)
    return env


def _run_git(
    args: Sequence[str],
    *,
    cwd: str | Path | None = None,
    clean_env: bool = True,
    timeout: float = _GIT_TIMEOUT,
) -> tuple[int, str]:
    """Run ``git`` via ``subprocess.Popen`` and return ``(returncode, stdout)``."""
    cmd = ["git", *args]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_git_env(clean_env=clean_env),
            encoding="utf-8",
            errors="surrogateescape",
        )
    except OSError:
        return 127, ""
    try:
        stdout, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return 124, ""
    except OSError:
        return 127, ""
    return proc.returncode if proc.returncode is not None else 1, stdout or ""


# ---------------------------------------------------------------------------
# Hook installation and read-only verification
# ---------------------------------------------------------------------------

def resolve_hooks_dir(cwd: str | Path = ".") -> tuple[Path, Path, str | None]:
    """Return ``(toplevel, hooks_dir, core_hooks_path)`` for *cwd*.

    Raises :class:`GitTrailerError` when *cwd* is not inside a git repository
    or git cannot resolve the hooks directory.
    """
    rc, top_out = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd, clean_env=True)
    top_text = top_out.strip()
    if rc != 0 or not top_text:
        raise GitTrailerError("Not inside a git repository.")
    toplevel = Path(top_text)

    rc_cfg, cfg_out = _run_git(
        ["config", "--path", "--get", "core.hooksPath"],
        cwd=toplevel,
        clean_env=True,
    )
    configured = cfg_out.strip() if rc_cfg == 0 and cfg_out.strip() else None
    if configured is not None:
        raw_path = Path(configured)
        hooks_dir = raw_path if raw_path.is_absolute() else toplevel / raw_path
        return toplevel, hooks_dir, configured

    rc_hooks, hooks_out = _run_git(
        ["rev-parse", "--git-path", "hooks"],
        cwd=toplevel,
        clean_env=True,
    )
    hooks_text = hooks_out.strip()
    if rc_hooks != 0 or not hooks_text:
        raise GitTrailerError("Could not resolve git hooks directory.")
    raw_hooks = Path(hooks_text)
    hooks_dir = raw_hooks if raw_hooks.is_absolute() else toplevel / raw_hooks
    return toplevel, hooks_dir, None


def _is_executable(path: Path) -> bool:
    if os.name == "nt":
        return True
    try:
        return bool(path.stat().st_mode & 0o111)
    except OSError:
        return False


def _is_tracked_in_repo(path: Path, toplevel: Path) -> str | None:
    """Return the repo-relative POSIX path when *path* is tracked by git, else None."""
    real_top = real_path(str(toplevel))
    real_target = real_path(str(path))
    if not real_top or not real_target:
        return None
    try:
        common = os.path.commonpath([real_target, real_top])
    except ValueError:
        return None
    if os.path.normcase(common) != os.path.normcase(real_top):
        return None
    rel = os.path.relpath(real_target, real_top).replace(os.sep, "/")
    if rel == "." or rel.startswith("../"):
        return None
    rc, out = _run_git(["ls-files", "--cached", "--", rel], cwd=toplevel, clean_env=True)
    if rc == 0 and out.strip():
        return rel
    return None


def install_git_trailer_hook(cwd: str | Path = ".") -> HookInstallResult:
    """Install or update the opt-in ``prepare-commit-msg`` git hook in *cwd*."""
    toplevel, hooks_dir, configured = resolve_hooks_dir(cwd)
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

        tracked_rel = _is_tracked_in_repo(hook_path, toplevel)
        if tracked_rel is not None:
            raise GitTrailerError(
                f"Existing {HOOK_NAME} hook is tracked by git ({tracked_rel}); refusing to rename it. "
                'Add `agent-strace hook prepare-commit-msg "$@"` to your tracked hook manually, '
                "or untrack the hook before re-running `agent-strace setup --git-trailer`."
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
    except GitTrailerError:
        return GitTrailerStatus(
            in_repo=False,
            installed=False,
            hook_path=None,
            chained_path=None,
            hooks_path_configured=None,
            executable=False,
            reason="outside a git repository",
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

    rc_top, top_out = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd, clean_env=False)
    top_text = top_out.strip()
    if rc_top != 0 or not top_text:
        return []
    worktree_root = Path(top_text)

    rc_gd, gd_out = _run_git(["rev-parse", "--absolute-git-dir"], cwd=cwd, clean_env=False)
    gd_text = gd_out.strip()
    if rc_gd != 0 or not gd_text:
        return []
    git_dir = Path(gd_text)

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

    rc_diff, diff_out = _run_git(
        ["diff", "--cached", "--name-only", "--no-renames", "--no-ext-diff", "-z", "--"],
        cwd=worktree_root,
        clean_env=False,
    )
    if rc_diff != 0 or not diff_out:
        return []
    staged = {entry for entry in diff_out.split("\x00") if entry}
    if not staged:
        return []

    raw_store = (
        trace_dir
        if trace_dir is not None
        else (os.environ.get(TRACE_DIR_ENV) or DEFAULT_TRACE_DIR)
    )
    store_path = Path(raw_store)
    if not store_path.is_absolute():
        store_path = worktree_root / store_path
    if not store_path.is_dir():
        return []

    try:
        store = TraceStore(store_path, read_only=True)
    except Exception:
        return []

    try:
        listed_metas = store.list_sessions()
    except Exception:
        listed_metas = []

    parent_map: dict[str, list[SessionMeta]] = {}
    for meta in listed_metas:
        parent_id = usable_text(meta.parent_session_id)
        if parent_id:
            parent_map.setdefault(parent_id, []).append(meta)

    candidate_ids: list[str] = []
    seen_candidates: set[str] = set()
    for sid in _marker_candidates(store):
        if sid not in seen_candidates:
            seen_candidates.add(sid)
            candidate_ids.append(sid)
    for meta in listed_metas[:_MAX_LINK_SCAN]:
        if meta.ended_at is None and meta.session_id not in seen_candidates:
            seen_candidates.add(meta.session_id)
            candidate_ids.append(meta.session_id)
        if len(candidate_ids) >= _MAX_LINK_SCAN:
            break
    candidate_ids = candidate_ids[:_MAX_LINK_SCAN]
    if not candidate_ids:
        return []

    worktree_real = real_path(str(worktree_root))
    if not worktree_real:
        return []

    matched: dict[str, float] = {}
    for sid in candidate_ids:
        try:
            meta = store.load_meta(sid)
        except Exception:
            continue
        if meta.ended_at is not None:
            continue

        attribution = usable_object(meta.attribution)
        working_dir = attribution.get("working_dir")
        if not isinstance(working_dir, str):
            working_dir = ""
        if working_dir and not _path_inside_worktree(working_dir, worktree_real):
            continue

        try:
            events = store.load_events(sid)
        except Exception:
            continue

        if _session_ended_in_events(events):
            continue

        ev_cwd = session_cwd(events)
        if ev_cwd and not _path_inside_worktree(ev_cwd, worktree_real):
            continue
        eff_cwd = ev_cwd or working_dir
        if not eff_cwd:
            continue

        try:
            written = _session_repo_writes(events, eff_cwd, worktree_real)
        except Exception:
            written = set()

        # Fold in writes from subagent sessions belonging to this worktree.
        queue = list(parent_map.get(sid, ()))
        visited_children = {sid}
        while queue:
            child_meta = queue.pop(0)
            cid = child_meta.session_id
            if cid in visited_children:
                continue
            visited_children.add(cid)
            queue.extend(parent_map.get(cid, ()))
            try:
                child_attr = usable_object(child_meta.attribution)
                child_wd = child_attr.get("working_dir")
                if not isinstance(child_wd, str):
                    child_wd = ""
                if child_wd and not _path_inside_worktree(child_wd, worktree_real):
                    continue
                child_events = store.load_events(cid)
                child_ev_cwd = session_cwd(child_events)
                if child_ev_cwd and not _path_inside_worktree(child_ev_cwd, worktree_real):
                    continue
                child_cwd = child_ev_cwd or child_wd or eff_cwd
                written.update(_session_repo_writes(child_events, child_cwd, worktree_real))
            except Exception:
                continue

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

    if not matched:
        return []

    ordered_ids = [sid for sid, _ in sorted(matched.items(), key=lambda item: (item[1], item[0]))]

    rc_cc, cc_out = _run_git(
        ["config", "--get", "core.commentChar"],
        cwd=worktree_root,
        clean_env=False,
    )
    comment_char = cc_out.strip() if rc_cc == 0 and cc_out.strip() else "#"
    return append_session_trailers(msg_path, ordered_ids, comment_char=comment_char)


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

    rc, out = _run_git(
        ["log", "--reverse", f"--max-count={max_count}", "--format=%x1e%H%x00%B", spec, "--"],
        cwd=cwd,
        clean_env=True,
    )
    if rc != 0 or not out:
        return []

    records: list[tuple[str, str]] = []
    for chunk in out.split("\x1e"):
        if not chunk:
            continue
        sha, sep, body = chunk.partition("\x00")
        sha = sha.strip()
        if not sep or not sha:
            continue
        records.append((sha, body))
    return records


def resolve_commit_trailers(
    store: TraceStore,
    *,
    commits: str = "",
    changed_files: Sequence[str] | None = None,
    cwd: str | Path = ".",
) -> tuple[list[str], tuple[UnknownTrailerSession, ...], bool]:
    """Resolve ``Agent-Strace-Session`` trailers in the reviewed commits.

    Returns ``(known_ids, unknown_trailers, all_commits_covered)``.

    *known_ids* contains exact matches in *store* (no prefix matching).
    *unknown_trailers* contains missing or malformed trailer values grouped by
    value with the commit SHAs where they appeared. *all_commits_covered* is
    True when at least one commit was read and every commit had at least one
    known trailer session.
    """
    records = _read_commit_messages(commits=commits, changed_files=changed_files, cwd=cwd)
    if not records:
        return [], (), False

    known_ids: list[str] = []
    seen_known: set[str] = set()
    unknown_commits: dict[str, list[str]] = {}
    all_covered = True

    for sha, message in records:
        valid_ids, malformed = extract_session_trailers(message)
        commit_has_known = False
        for sid in valid_ids:
            try:
                exists = store.session_exists(sid)
            except (ValueError, OSError):
                exists = False
            if exists:
                commit_has_known = True
                if sid not in seen_known:
                    seen_known.add(sid)
                    known_ids.append(sid)
            else:
                shas = unknown_commits.setdefault(sid, [])
                if sha not in shas:
                    shas.append(sha)
        for bad in malformed:
            shas = unknown_commits.setdefault(bad, [])
            if sha not in shas:
                shas.append(sha)
        if not commit_has_known:
            all_covered = False

    unknown_trailers = tuple(
        UnknownTrailerSession(session_id=sid, commits=tuple(shas))
        for sid, shas in unknown_commits.items()
    )
    return known_ids, unknown_trailers, all_covered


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
