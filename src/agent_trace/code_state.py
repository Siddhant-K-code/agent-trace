"""Record which code a test or check ran on.

With ``agent-strace setup --code-state``, the pre-tool hook records the state
of the git working tree before a shell call that runs a check, and the
post-tool hook records it again when the call ends. The state is stored as ``code_state`` in
the event's data::

    {"version": 1, "base": <HEAD commit>, "tree": <tree ID of the working tree>,
     "files": [{"path": "src/a.py", "mode": "100644", "blob": <blob ID>},
               {"path": "old.py", "deleted": true},
               {"path": ".env.local", "omitted": "sensitive"}],
     "duration_ms": 63}

``files`` lists what differs from ``base``, untracked files included. The
result leaves ``files`` out when its ``tree`` is the same as the call's. When
there is no state to record, ``unavailable`` holds one of ``REASONS`` instead.

Git computes every ID, so line endings and clean filters apply as they do in a
commit. It works on a copy of the index and writes new tree objects to a
temporary directory, so the index, the objects and the refs of the repository
stay as they are. No file content is copied or stored.

A hook runs outside the agent's sandbox. The repository's own git config can
name commands that git would run here, such as a clean filter, and the agent can
write that file. A repository that does so is ``unsupported``. The config is read
once, and the capture runs on that copy, so a later change to it has no effect.

A capture runs on the agent's critical path. It never raises, and it gives up
after ``TIME_LIMIT`` seconds. On POSIX, git and the temporary directory do not
outlive it, even when the agent stops the hook: see :func:`_workspace`.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from .check_selection import DIRECTORY_KEYS
from .global_scope import git_root
from .models import EventType, TraceEvent
from .sensitive_paths import is_sensitive_path
from .session_paths import command_text, is_shell_call
from .shell_split import is_literal_word, simple_commands
from .validation_commands import run_script, segment_label, shell_shape, strip_prefixes

VERSION = 1
TIME_LIMIT = 1.0  # seconds, for one whole capture
MAX_FILES = 1000
MAX_COPY = 256 * 1024 * 1024  # bytes, for the index and the other files copied from ".git"

TIMEOUT = "timeout"
GIT_ERROR = "git_error"
NOT_A_REPOSITORY = "not_a_repository"
UNSUPPORTED = "unsupported"
TOO_MANY_FILES = "too_many_files"
REASONS = (TIMEOUT, GIT_ERROR, NOT_A_REPOSITORY, UNSUPPORTED, TOO_MANY_FILES)

# OpenCode's plugin queues its hooks without waiting for them, so the state
# could be read after the check started.
_UNORDERED_PROVIDERS = frozenset({"opencode"})
_BACKGROUND_KEYS = ("run_in_background", "is_background")
_CHANGES_DIRECTORY = re.compile(r"\b(?:cd|pushd|popd)\b")
# A lone "&" in an operator such as "&", "&)" or "&\n", not in "&&", ">&", "&>" or "|&".
_BACKGROUND = re.compile(r"(?<![&|<>])&(?![&>])")
# An environment assignment in front of a command, as in CI=1.
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Git commands that can put other code in the working tree.
_GIT_SWAPS = frozenset({
    "am", "apply", "checkout", "cherry-pick", "merge", "pull", "rebase", "reset", "restore", "revert",
    "stash", "switch",
})
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_LIST_ENDS = ("", ";", "\n", "&")

# Variables that point git at another repository, index or object database.
_REPOSITORY_ENV = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX",
    "GIT_NAMESPACE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",  # the only file "git config" reads, while other commands ignore it
})
_LIST_SETTINGS = ("config", "--show-scope", "--includes", "--list", "-z")
# Settings that name a command the capture could run: filters, the extensions
# that Git LFS runs in its own filter, and the hooks Git 2.54 reads from the
# config, which core.hooksPath does not turn off. Git joins the settings of a
# hook by name, so each one can make a command from another file run.
_COMMAND_SETTING = re.compile(
    rb"filter\..*\.(?:clean|process)|lfs\.extension\..*\.clean|hook\..*\.(?:command|event|enabled)", re.DOTALL,
)
# Settings that the snapshot leaves out: files to include, whose settings are
# already in the list, and where the files of the repository are.
_LOCATION_SETTING = re.compile(
    rb"include\.path|includeif\..*\.path|core\.(?:bare|worktree)|extensions\.(?:worktreeconfig|refstorage)", re.DOTALL,
)
_USER_SCOPES = frozenset({b"system", b"global", b"command"})
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# ``ls-files -s -v`` lines that hide a change from git: a submodule, or a file
# marked skip-worktree (as in a sparse checkout) or assume-unchanged.
_HIDDEN_ENTRY = re.compile(rb"^(?:[a-zS] |. 160000 )", re.MULTILINE)
_KILL_WAIT = 0.2
# Signals that end the process unless it handles them.
_STOP_SIGNALS = ("SIGTERM", "SIGINT", "SIGHUP")
# The first process of the process group that every git command of a capture
# joins. Its standard input is a pipe that only the capture holds open, so it
# reads the end of the file when the process exits without killing the group
# first, even by SIGKILL. It then stops the group, removes the temporary
# directory once git has had a second to exit, and kills what is left with
# itself.
_WATCHDOG = 'trap "" HUP INT TERM; read _; kill -TERM 0; sleep 1; rm -rf -- "$1"; kill -KILL 0'


class _Unavailable(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------------------
# Around a check
# ---------------------------------------------------------------------------

def before_check(
    tool_name: str, tool_input: Any, *, cwd: str | None, trace_dir: str | Path, provider: str,
) -> tuple[dict[str, Any], dict[str, str] | None] | None:
    """Return the state before a tool call, or None when it runs no check.

    The second item is what :func:`after_check` needs to record the result
    side. It is None when there is no state to compare that side with.
    """
    event = TraceEvent(EventType.TOOL_CALL, data={"tool_name": tool_name, "arguments": tool_input})
    if not is_shell_call(event):
        return None
    try:
        directories = _check_directories(event, cwd)
    except Exception:
        directories = [None]
    if not directories:
        return None
    directory = directories[0]
    if directory is None or len(directories) > 1 or provider in _UNORDERED_PROVIDERS:
        return _unavailable(UNSUPPORTED, 0), None
    state = capture(directory, trace_dir)
    if "tree" not in state:
        return state, None
    return state, {"directory": directory, "tree": state["tree"]}


def after_check(before: Any, trace_dir: str | Path) -> dict[str, Any] | None:
    """Return the state after the check that :func:`before_check` described."""
    if not isinstance(before, dict) or not isinstance(before.get("directory"), str):
        return None
    state = capture(before["directory"], trace_dir)
    if state.get("tree") == before.get("tree"):
        state.pop("files", None)
    return state


def _check_directories(event: TraceEvent, cwd: str | None) -> list[str | None]:
    """Return each directory the command runs a check in.

    None stands for one that is not certain, or for a check that is still
    running when its result arrives. The list is empty without a check.
    """
    # The script of one bash -c command is what runs the check, as review reads it.
    command = run_script(command_text(event))
    shape = shell_shape(command)
    if not any(map(segment_label, shape.segments)):
        return []
    arguments = event.data["arguments"] if isinstance(event.data["arguments"], dict) else {}
    if any(arguments.get(key) is True for key in _BACKGROUND_KEYS):
        return [None]
    # Two of them, as in "git stash && pytest && git stash pop", can run the
    # check on code that neither state holds.
    if sum(map(_swaps_code, shape.segments)) > 1:
        return [None]
    given = next((
        value for key in DIRECTORY_KEYS
        if isinstance(value := arguments.get(key), str) and value.strip()
    ), "")
    directory: str | None = os.path.join(cwd or os.getcwd(), given.strip())
    # Splitting drops the backslashes of an unquoted Windows path.
    if os.sep == "\\" and _names_other_repository(
        [word.replace('"', "").replace("'", "") for word in command.split() if os.sep in word], directory
    ):
        return [None]
    commands = simple_commands(command)
    if commands is None:
        background = any(map(_BACKGROUND.search, shape.operators))
        elsewhere = any(
            _names_other_repository(_check_words(words), directory)
            for words in shape.segments if segment_label(words)
        )
        return [None if background or elsewhere or _CHANGES_DIRECTORY.search(command) else directory]
    found: list[str | None] = []
    previous = ""
    conditional = False  # the directory holds only while every "&&" before it succeeded
    for index, (words, separator) in enumerate(commands):
        # "&" puts the whole "a && b" list before it in the background.
        background = next((end for _, end in commands[index:] if end in _LIST_ENDS), "") == "&"
        if words[0] == "cd":
            certain = (
                len(words) == 2 and is_literal_word(words[1]) and not background
                and previous in (*_LIST_ENDS, "&&") and separator in ("&&", ";", "\n", "")
                and (directory is not None or os.path.isabs(words[1]))
            )
            directory = os.path.normpath(os.path.join(directory or "", words[1])) if certain else None
            # A "cd" that fails leaves the shell where it was.
            if directory is not None and not os.path.isdir(directory):
                directory = None
            conditional = conditional or previous == "&&"
        elif words[0] in ("pushd", "popd"):
            directory = None
        elif segment_label(words):
            here = None if (
                background or directory is None
                or _names_other_repository(_check_words(words), directory)
            ) else os.path.normpath(directory)
            if here not in found:
                found.append(here)
        if conditional and separator not in ("&&", "|", "|&"):
            directory, conditional = None, False
        previous = separator
    return found


def _swaps_code(segment: Sequence[str]) -> bool:
    words = list(strip_prefixes(segment))
    if not words or words[0].rsplit("/", 1)[-1] != "git":
        return False
    index = 1
    while index < len(words) and words[index].startswith("-"):
        index += 2 if words[index] in _GIT_VALUE_OPTIONS else 1
    return index < len(words) and words[index] in _GIT_SWAPS


def _check_words(segment: Sequence[str]) -> list[str]:
    """Return the words that can move a check: its wrappers' options and its arguments.

    A wrapper can run it elsewhere, as in ``env -C ../other pytest``. The
    assignments and the program are left out.
    """
    rest = strip_prefixes(segment)
    wrappers = [word for word in segment[:len(segment) - len(rest)] if not _ASSIGNMENT.match(word)]
    return [*wrappers, *rest[1:]]


def _names_other_repository(words: Sequence[str], directory: str) -> bool:
    """Return True for a path in another repository, as in ``go test -C ../other``."""
    root = git_root(Path(os.path.realpath(directory)))
    for word in words:
        path = word.rpartition("=")[2]
        if "/" in path or os.sep in path or path == "..":
            other = git_root(Path(os.path.realpath(os.path.join(directory, path))))
            if other is not None and other != root:
                return True
    return False


# ---------------------------------------------------------------------------
# One capture
# ---------------------------------------------------------------------------

def capture(directory: str | Path, trace_dir: str | Path) -> dict[str, Any]:
    """Return the state of the working tree that holds *directory*.

    Changes under *trace_dir* are left out: each capture is itself written
    there.
    """
    started = time.monotonic()
    try:
        state = _capture(Path(directory), Path(trace_dir), started + TIME_LIMIT)
    except _Unavailable as exc:
        return _unavailable(exc.reason, _elapsed_ms(started))
    except (Exception, KeyboardInterrupt):  # an interrupt must not lose the event
        return _unavailable(GIT_ERROR, _elapsed_ms(started))
    return {"version": VERSION, **state, "duration_ms": _elapsed_ms(started)}


def _unavailable(reason: str, duration_ms: int) -> dict[str, Any]:
    return {"version": VERSION, "unavailable": reason, "duration_ms": duration_ms}


def _elapsed_ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def _capture(directory: Path, trace_dir: Path, deadline: float) -> dict[str, Any]:
    if not directory.is_dir():  # a parent could be in another repository
        raise _Unavailable(UNSUPPORTED)
    found = git_root(Path(os.path.realpath(directory)))
    if found is None:
        raise _Unavailable(NOT_A_REPOSITORY)
    with _workspace() as (temporary, group):
        git = _Git(str(found), temporary, deadline, group)
        root, base = git.open()
        changes = _working_changes(git, root, trace_dir)
        _index_working_files(git, changes)
        files = _files_since(git, base) if changes.any() else []
        tree = _object_id(git.run("write-tree", "--missing-ok").strip())
    return {"base": base, "tree": tree, "files": files}


@dataclass(frozen=True)
class _Changes:
    """The paths that differ from HEAD, and the ``--index-info`` lines that put trace files back as they are in it."""

    tracked: list[bytes]
    untracked: list[bytes]
    deleted: list[bytes]
    staged_traces: list[bytes]

    def any(self) -> bool:
        return bool(self.tracked or self.untracked or self.deleted)


def _working_changes(git: _Git, root: str, trace_dir: Path) -> _Changes:
    """Return what differs from HEAD. This does not change the temporary index."""
    traces = _inside(root, trace_dir)
    if _HIDDEN_ENTRY.search(git.run("ls-files", "-s", "-v")):
        raise _Unavailable(UNSUPPORTED)

    changes = _changes(git.run(
        "status", "--porcelain=v2", "-z", "--no-renames", "--untracked-files=all",
    ), traces)
    if len(changes.tracked) + len(changes.untracked) + len(changes.deleted) > MAX_FILES:
        raise _Unavailable(TOO_MANY_FILES)
    return changes


def _index_working_files(git: _Git, changes: _Changes) -> None:
    """Make the temporary index match the working files."""
    if changes.staged_traces:
        git.run("update-index", "-z", "--index-info", stdin=b"".join(changes.staged_traces))
    if changes.deleted:
        # First, and without looking at the disk: a symlink or a file can
        # stand where the directory of a deleted file was.
        git.run("update-index", "--force-remove", "-z", "--stdin", stdin=b"\0".join(changes.deleted) + b"\0")
    if paths := changes.tracked + changes.untracked:
        # --info-only computes the IDs without storing any content.
        git.run(
            "update-index", "--info-only", "--add", "--remove", "--replace", "-z", "--stdin",
            stdin=b"\0".join(paths) + b"\0",
        )


def _files_since(git: _Git, commit: str) -> list[dict[str, Any]]:
    """Return the ``files`` list of what the temporary index holds that *commit* does not."""
    return _file_entries(git.run(
        "diff-index", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev", "--end-of-options", commit,
    ))


def _settings(listed: bytes) -> list[tuple[bytes, bytes, bytes | None]]:
    """Read ``config --show-scope --list -z`` output into scopes, keys and values."""
    fields = listed.split(b"\0")
    settings = []
    for scope, setting in zip(fields[::2], fields[1::2]):
        key, separator, value = setting.partition(b"\n")
        settings.append((scope, key, value if separator else None))  # None: "key" without "=", which means true
    return settings


def _names_a_command(settings: Sequence[tuple[bytes, bytes, bytes | None]]) -> bool:
    """Return True when the repository's own config names a command the capture could run."""
    hooks = index_event = False
    for scope, key, value in settings:
        if _COMMAND_SETTING.fullmatch(key) is None:
            continue
        index_event = index_event or value == b"post-index-change"  # the only event a capture causes
        if scope not in _USER_SCOPES:
            if not key.startswith(b"hook."):
                return True
            hooks = True
    return hooks and index_event


def _config_file(settings: Sequence[tuple[bytes, bytes, bytes | None]]) -> bytes:
    """Return a config file with the same settings, in the same order."""
    lines = []
    for scope, key, value in settings:
        # Git reads the "command" scope from the environment again. It reads
        # the format of a repository only from the repository's own config.
        if scope == b"command" or _LOCATION_SETTING.fullmatch(key) or (
            scope in _USER_SCOPES and key.startswith((b"extensions.", b"core.repositoryformatversion"))
        ):
            continue
        section, _, rest = key.partition(b".")
        subsection, dot, name = rest.rpartition(b".")
        header = section + (b' "' + _escaped(subsection) + b'"' if dot else b"")
        lines.append(b"[" + header + b"]\n\t" + name + (b"" if value is None else b' = "' + _escaped(value) + b'"'))
    return b"\n".join(lines) + b"\n"


def _escaped(value: bytes) -> bytes:
    return value.replace(b"\\", b"\\\\").replace(b'"', b'\\"').replace(b"\n", b"\\n")


def _object_id(value: bytes) -> str:
    text = value.decode("ascii", "replace")
    if _OBJECT_ID.fullmatch(text) is None:
        raise _Unavailable(GIT_ERROR)
    return text


def _inside(root: str, trace_dir: Path) -> bytes:
    """Return the trace directory relative to the root, or b"" when outside."""
    try:
        relative = os.path.relpath(os.path.realpath(trace_dir), os.path.realpath(root))
    except ValueError:  # another Windows drive
        return b""
    relative = relative.replace(os.sep, "/")
    if relative == ".":
        raise _Unavailable(UNSUPPORTED)
    return b"" if relative.split("/")[0] == ".." else os.fsencode(relative)


def _is_under(path: bytes, directory: bytes) -> bool:
    return bool(directory) and (path == directory or path.startswith(directory + b"/"))


def _changes(status: bytes, traces: bytes) -> _Changes:
    """Read ``status --porcelain=v2 -z --no-renames`` output."""
    tracked, untracked, deleted, staged_traces = [], [], [], []
    for record in status.split(b"\0"):
        if record.startswith((b"1 ", b"u ")):
            # In a conflict, stage 2 is the file in HEAD.
            fields = record.split(b" ", 8 if record.startswith(b"1") else 10)
            mode, blob = (fields[3], fields[6]) if len(fields) == 9 else (fields[4], fields[8])
            path = fields[-1]
            if _is_under(path, traces):
                staged_traces.append(mode + b" " + blob + b"\t" + path + b"\0")
            elif len(fields) == 9 and fields[1].endswith(b"D"):
                deleted.append(path)
            else:
                tracked.append(path)
        elif record.startswith(b"? ") and not record.endswith(b"/") and not _is_under(record[2:], traces):
            # A trailing "/" is another repository inside this one. Its files
            # are not part of this one.
            untracked.append(record[2:])
    return _Changes(tracked, untracked, deleted, staged_traces)


def _file_entries(raw: bytes) -> list[dict[str, Any]]:
    """Read ``diff-index --raw -z`` output into the stored ``files`` list."""
    files: list[dict[str, Any]] = []
    fields = raw.split(b"\0")
    for header, name in zip(fields[::2], fields[1::2]):
        _, mode, _, blob, status = header.split(b" ")
        path = name.decode("utf-8", "surrogateescape")
        if is_sensitive_path(path):
            files.append({"path": path, "omitted": "sensitive"})
        elif status == b"D":
            files.append({"path": path, "deleted": True})
        else:
            files.append({"path": path, "mode": mode.decode("ascii"), "blob": _object_id(blob)})
    return files


class _Git:
    """Run git on a temporary index and a snapshot of the config, until the deadline."""

    def __init__(self, directory: str, temporary: Path, deadline: float, group: int | None = None) -> None:
        self._directory = directory
        self._temporary = temporary
        self._deadline = deadline
        # The process group from _workspace. Without one, each command starts
        # a session of its own, so a timeout can still kill its children.
        self._group = group
        self._copied = 0
        hooks = temporary / "hooks"
        hooks.mkdir()
        self._options = (
            "-c", f"core.hooksPath={hooks}",
            "-c", "core.fsmonitor=false",
            # A split index would write its shared part to the repository.
            "-c", "core.splitIndex=false",
        )
        self._env = {key: value for key, value in os.environ.items() if key not in _REPOSITORY_ENV}
        # A partial clone must not download missing objects. Unlike the
        # protocol.allow setting, the repository's config cannot override this.
        self._env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="none")

    def open(self) -> tuple[str, str]:
        """Copy the index and the config, and return the repository's root and HEAD commit."""
        lines = self.run(
            "rev-parse", "--show-toplevel", "--git-path", "index", "--git-path", "objects",
            "--git-path", "info/attributes", "--git-path", "info/exclude",
        ).decode("utf-8", "surrogateescape").splitlines()
        if len(lines) != 5:
            raise _Unavailable(UNSUPPORTED)
        root, index, objects, attributes, exclude = lines
        try:
            base = _object_id(self.run("rev-parse", "--verify", "--quiet", "HEAD^{commit}").strip())
        except _Unavailable as exc:
            # A repository without a commit has nothing to compare with.
            raise _Unavailable(UNSUPPORTED if exc.reason == GIT_ERROR else exc.reason) from None
        if not os.path.samefile(root, self._directory):  # core.worktree
            raise _Unavailable(UNSUPPORTED)
        self._directory = root
        # Git before 2.26 has no --show-scope: exit 129.
        settings = _settings(self.run(*_LIST_SETTINGS, statuses={129: UNSUPPORTED}))
        if _names_a_command(settings):
            raise _Unavailable(UNSUPPORTED)

        # Every later command uses this directory in place of ".git".
        snapshot = self._temporary / "git"
        for name in ("info", "objects/info", "refs"):
            (snapshot / name).mkdir(parents=True)
        (snapshot / "HEAD").write_bytes(base.encode("ascii") + b"\n")
        # The user's settings are in it too: an "includeIf" on the path of the
        # repository would not match this directory.
        (snapshot / "config").write_bytes(_config_file(settings))
        index = os.path.join(root, index)
        copies = {index: "index", attributes: "info/attributes", exclude: "info/exclude"}
        for shared in Path(index).parent.glob("sharedindex.*"):  # the rest of a split index
            copies[str(shared)] = shared.name
        for source, name in copies.items():
            self._copy(os.path.join(root, source), snapshot / name)
        (snapshot / "objects" / "info" / "alternates").write_bytes(
            os.fsencode(os.path.abspath(os.path.join(root, objects))) + b"\n"
        )
        self._env.update(
            GIT_DIR=str(snapshot), GIT_WORK_TREE=root, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
        )
        return root, base

    def _copy(self, source: str, target: Path) -> None:
        """Copy a regular file, if it exists, within the size limit and the deadline.

        The agent can write these files, and could make one endless or huge.
        """
        # O_NONBLOCK: opening a FIFO must not wait for a writer.
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            descriptor = os.open(source, flags)
        except FileNotFoundError:
            return
        with open(descriptor, "rb") as file:
            status = os.fstat(file.fileno())
            self._copied += status.st_size
            if not stat.S_ISREG(status.st_mode) or self._copied > MAX_COPY:  # such as a link to /dev/zero
                raise _Unavailable(UNSUPPORTED)
            left = status.st_size
            with target.open("wb") as copy:
                while left > 0 and (chunk := file.read(min(left, 1024 * 1024))):
                    if time.monotonic() >= self._deadline:
                        raise _Unavailable(TIMEOUT)
                    copy.write(chunk)
                    left -= len(chunk)
        # Git uses the index's time to tell which entries may have changed in
        # the same second as the index was written.
        os.utime(target, ns=(status.st_atime_ns, status.st_mtime_ns))

    def run(self, *args: str, stdin: bytes | None = None, statuses: Mapping[int, str] | None = None) -> bytes:
        """Return git's output.

        *statuses* maps an exit status to the reason to report, or to "" when
        it is not an error.
        """
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise _Unavailable(TIMEOUT)
        process = subprocess.Popen(
            ["git", "-C", self._directory, *self._options, *args],
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=self._env,
            **(_in_group(self._group) if self._group else {"start_new_session": os.name == "posix"}),
        )
        try:
            output, _ = process.communicate(stdin, timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_group(process, self._group)
            raise _Unavailable(TIMEOUT) from None
        except BaseException:
            _kill_group(process, self._group)
            raise
        reason = (statuses or {}).get(process.returncode, GIT_ERROR if process.returncode else "")
        if reason:
            raise _Unavailable(reason)
        return output


def _kill_group(process: subprocess.Popen, group: int | None = None) -> None:
    """Kill git and its children, such as a clean filter that holds the pipe.

    With *group*, kill that process group instead of the one *process* leads.
    """
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=TIME_LIMIT, check=False,
            )
        else:
            target = process.pid if group is None else group
            # Never 0 or the group of this process, which would also reach
            # the agent that started the hook, nor init's.
            if target <= 1 or target == os.getpgrp():
                process.kill()
            else:
                os.killpg(target, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        process.kill()
    try:
        process.communicate(timeout=_KILL_WAIT)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def _in_group(group: int) -> dict[str, Any]:
    """Return the Popen arguments that start a process in *group*, or in a new group for 0."""
    if sys.version_info >= (3, 11):
        return {"process_group": group}
    return {"preexec_fn": lambda: os.setpgid(0, group)}


@contextlib.contextmanager
def _workspace() -> Iterator[tuple[Path, int | None]]:
    """Yield a temporary directory for one capture and, on POSIX, a process group for its git commands.

    The directory holds a copy of the index and of the config, the user's
    settings included. Neither the directory nor a process in the group
    outlives the capture:

    - When the capture ends, the group is killed before the directory is
      removed.
    - A stop signal that would end the process ends the capture first, and
      then the process, as it would have without a capture (_StopSignals).
    - When the process ends in any other way, as by SIGKILL, the first
      process of the group does the same (_WATCHDOG).

    The group is in the session of the process, as setpgid requires. When
    the shell for _WATCHDOG cannot start, git runs as it did before, each
    command in a session of its own.
    """
    stop = _StopSignals()
    try:
        stop.install()
        with tempfile.TemporaryDirectory(prefix="agent-strace-", ignore_cleanup_errors=True) as temporary:
            watchdog = None
            try:
                if os.name == "posix":
                    # Bash, which /bin/sh is on some systems, reads options and
                    # functions from the environment, so the shell gets a PATH
                    # only. The system's directories come first, so sleep and
                    # rm are the system's own, and then the absolute ones of
                    # the hook's PATH, for a system that keeps them elsewhere.
                    path = [os.defpath, *filter(os.path.isabs, os.environ.get("PATH", "").split(os.pathsep))]
                    with contextlib.suppress(OSError, subprocess.SubprocessError):
                        watchdog = subprocess.Popen(
                            ["/bin/sh", "-c", _WATCHDOG, "sh", temporary],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={"PATH": os.pathsep.join(path)}, **_in_group(0),
                        )
                stop.interrupt()
                yield Path(temporary), None if watchdog is None else watchdog.pid
            finally:
                stop.defer()
                if watchdog is not None:
                    _kill_group(watchdog, watchdog.pid)
    finally:
        stop.restore()


class _Stopped(Exception):
    """A stop signal arrived during a capture."""


class _StopSignals:
    """Turn a stop signal during a capture into :class:`_Stopped`, then into the signal again.

    Only a signal that still has its default action is handled, and only in
    the main thread, where Python runs handlers. SIGINT usually has Python's
    own handler, whose KeyboardInterrupt ends the capture as before. While
    the workspace is made or removed, a signal waits until that is done.
    """

    def __init__(self) -> None:
        self._installed: list[int] = []
        self._received: list[int] = []
        self._deferred = True

    def install(self) -> None:
        if os.name != "posix":
            return
        for name in _STOP_SIGNALS:
            signum = getattr(signal, name)
            try:
                if signal.getsignal(signum) is signal.SIG_DFL:
                    # First: the handler can run before signal.signal returns.
                    self._installed.append(signum)
                    signal.signal(signum, self._on_signal)
            except (OSError, ValueError):  # outside the main thread
                pass

    def _on_signal(self, signum: int, frame: Any) -> None:
        self._received.append(signum)
        if len(self._received) == 1 and not self._deferred:
            raise _Stopped(signum)

    def interrupt(self) -> None:
        """Let the next stop signal raise, or raise for one that already arrived."""
        self._deferred = False
        if self._received:
            raise _Stopped(self._received[0])

    def defer(self) -> None:
        self._deferred = True

    def restore(self) -> None:
        """Put the default actions back, and stop the process if a stop signal arrived."""
        self._deferred = True
        for signum in self._installed:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signum, signal.SIG_DFL)
        if self._received:
            os.kill(os.getpid(), self._received[0])


__all__ = ["MAX_FILES", "REASONS", "TIME_LIMIT", "VERSION", "after_check", "before_check", "capture"]
