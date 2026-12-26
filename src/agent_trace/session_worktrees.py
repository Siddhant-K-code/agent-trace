"""The working trees of a repository that sessions wrote in, and their branches.

A session records its branch once, when it starts, and writes paths relative
to its working directory or absolute. An agent that works in another worktree
or clone of the repository writes absolute paths outside the checkout a review
runs in, often on a branch it created after it started. This module reads
where that happened from what a recording already holds, plus
``git worktree list`` in the review checkout:

- :func:`git_steps` reads the git commands in one shell call that add a
  working tree (``git worktree add``, ``git clone``) or put one on a branch
  (``git checkout -b``, ``git switch``, ``gh pr checkout``);
- :class:`RepoTrees` keeps the working trees of the review's repository and
  the branch each one was on over time, and reads a written path as a
  repository path.

Like :mod:`agent_trace.shell_split`, this is a best-effort reading of shell
text, not a shell. A step whose directory or path depends on something the
text does not say, such as a ``cd`` to an unknown place, a loop variable or a
command substitution, is skipped.
"""

from __future__ import annotations

import bisect
import errno
import os
import posixpath
import re
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterable, NamedTuple, Sequence

from .shell_split import _FD_MARK, _lex, _operators, is_break, is_operator

# A cheap test for the commands read here, before a command is tokenized.
_HINT = re.compile(r"\b(?:worktree|clone|checkout|switch)\b")
_ABSOLUTE = re.compile(r"^(?:/|[A-Za-z]:/)")
_WINDOWS = re.compile(r"^(?:[A-Za-z]:/|//)")
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_UNEXPANDED = re.compile(r"[$`*?\[\]{}]|^~")
# A branch name as git takes it: no space, control character or ``~^:?*[\``,
# and not an option.
_BRANCH = re.compile(r"^(?!-)[^\x00-\x20\x7f~^:?*\[\\]{1,255}$")
_OPENERS = frozenset({"if", "while", "until", "for", "select", "case", "{"})
# A shell command longer than this is not read for git steps, and a value
# that a ``$NAME`` would make longer than this is not known.
_MAX_COMMAND = 1024 * 1024
_MAX_VALUE = 4096
# Commands after which the directory is no longer known: they change it, or
# run text this module does not read. The last three may also set variables.
_MOVERS = frozenset({"pushd", "popd"})
_RUNNERS = frozenset({"eval", "source", "."})
_CLOSERS = frozenset({"fi", "done", "esac", "}"})
_PREFIXES = frozenset({"!", "then", "elif", "else", "do", "time", "sudo", "command",
                       "exec", "nohup", "builtin", "export"})


class GitStep(NamedTuple):
    """One git command that adds a working tree or puts one on a branch.

    ``kind`` is ``"worktree"`` or ``"clone"`` for a new working tree at
    ``root``, or ``"branch"`` when the working tree that holds ``directory``
    moved to ``branch``. ``directory`` is where git ran: an absolute path, or
    ``""`` for the session's own directory when the recording does not name
    it. ``branch`` is the branch name, ``""`` for a detached HEAD, or None
    when the command does not say. ``remote`` is the URL a clone read.
    """

    kind: str
    directory: str
    root: str = ""
    branch: str | None = None
    remote: str = ""


def _branch(value: str | None) -> str | None:
    if value is None:
        return None
    if value.startswith("refs/heads/"):
        value = value[len("refs/heads/"):]
    if not _BRANCH.match(value) or value.endswith((".lock", "/")) or ".." in value:
        return None
    return value


def _join(base: str, path: str) -> str:
    """Return *path* made absolute against *base*, normalized, with ``/`` separators."""
    path = path.replace("\\", "/")
    if not _ABSOLUTE.match(path):
        path = f"{base.rstrip('/')}/{path}"
    if path.startswith("//") and not path.startswith("///"):
        # A Windows UNC path keeps both slashes.
        return "//" + posixpath.normpath(path[2:]).lstrip("/")
    value = posixpath.normpath(path)
    # A drive root keeps its slash: C:/, not C:.
    return f"{value}/" if re.fullmatch(r"[A-Za-z]:", value) else value


def _expand(word: str, variables: dict[str, str]) -> str | None:
    """Return *word* with known ``$NAME`` and ``${NAME}`` filled in, or None.

    None when the result is empty, still holds an expansion, or would be
    longer than :data:`_MAX_VALUE`: no directory or branch is that long, and
    ``X=$X$X`` repeated would otherwise double without limit.
    """
    if len(word) > _MAX_VALUE:
        return None
    parts: list[str] = []
    size = 0
    last = 0
    for match in _VARIABLE.finditer(word):
        value = variables.get(match.group(1) or match.group(2), match.group(0))
        size += match.start() - last + len(value)
        if size > _MAX_VALUE:
            return None
        parts.extend((word[last:match.start()], value))
        last = match.end()
    parts.append(word[last:])
    expanded = "".join(parts)
    if not expanded or len(expanded) > _MAX_VALUE or _UNEXPANDED.search(expanded):
        return None
    return expanded


def _directory(word: str, base: str | None, variables: dict[str, str]) -> str | None:
    """Return the absolute directory *word* names from *base*, or None when unknown."""
    expanded = _expand(word, variables)
    if not expanded:
        return None
    expanded = expanded.replace("\\", "/")
    if _ABSOLUTE.match(expanded):
        return _join("", expanded)
    return _join(base, expanded) if base else None


def _options(words: Sequence[str], values: frozenset[str]) -> tuple[dict[str, str], list[str]]:
    """Split a git command's options from its operands.

    *values* are the options that take a value: ``-b NAME``, ``-bNAME``,
    ``-qb NAME`` and ``--name=VALUE`` all work.
    """
    found: dict[str, str] = {}
    operands: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word == "--":
            operands.extend(words[index:])
            break
        if word.startswith("--"):
            name, joined, value = word.partition("=")
            if joined:
                found[name] = value
            elif name in values and index < len(words):
                found[name] = words[index]
                index += 1
            else:
                found[name] = ""
        elif word.startswith("-") and len(word) > 1:
            for position, letter in enumerate(word[1:], start=2):
                option = f"-{letter}"
                if option not in values:
                    found[option] = ""
                    continue
                if position < len(word):
                    found[option] = word[position:]
                elif index < len(words):
                    found[option] = words[index]
                    index += 1
                break
        else:
            operands.append(word)
    return found, operands


def _first(options: dict[str, str], *names: str) -> str | None:
    for name in names:
        if name in options:
            return options[name]
    return None


def _named(options: dict[str, str], variables: dict[str, str], *names: str) -> tuple[bool, str | None]:
    """Whether one of *names* was given, and the branch it names (None if unreadable)."""
    value = _first(options, *names)
    if value is None:
        return False, None
    expanded = _expand(value, variables)
    return True, _branch(expanded) if expanded else None


_WORKTREE_VALUES = frozenset({"-b", "-B", "--reason"})
_CLONE_VALUES = frozenset({
    "-b", "--branch", "-o", "--origin", "-u", "--upload-pack", "--reference",
    "--reference-if-able", "-c", "--config", "--depth", "--shallow-since",
    "--shallow-exclude", "--template", "--separate-git-dir", "-j", "--jobs", "--filter",
    "--bundle-uri", "--server-option", "--revision",
})
_CHECKOUT_VALUES = frozenset({"-b", "-B", "--orphan", "--conflict", "--pathspec-from-file"})
_SWITCH_VALUES = frozenset({"-c", "-C", "--create", "--force-create", "--orphan", "--conflict"})


def _worktree_add(words: Sequence[str], directory: str, variables: dict[str, str]) -> GitStep | None:
    options, operands = _options(words, _WORKTREE_VALUES)
    if not operands:
        return None
    root = _directory(operands[0], directory, variables)
    if not root:
        return None
    created, branch = _named(options, variables, "-b", "-B")
    if created:
        pass
    elif "--detach" in options or "-d" in options:
        branch = ""
    elif len(operands) == 1:
        # Git names the new branch after the last component of the path.
        branch = _branch(posixpath.basename(root))
    else:
        # The commit may be a branch or any other commit: not known.
        branch = None
    return GitStep("worktree", directory, root, branch)


def _clone(words: Sequence[str], directory: str, variables: dict[str, str]) -> GitStep | None:
    options, operands = _options(words, _CLONE_VALUES)
    if not operands or "--bare" in options or "--mirror" in options:
        return None
    remote = _expand(operands[0], variables)
    if not remote:
        return None
    if len(operands) > 1:
        target = operands[1]
    else:
        name = remote.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        target = name[:-4] if name.endswith(".git") else name
    root = _directory(target, directory, variables) if target else None
    if not root:
        return None
    _, branch = _named(options, variables, "-b", "--branch")
    return GitStep("clone", directory, root, branch, remote)


def _checkout(
    words: Sequence[str], directory: str, variables: dict[str, str], pr_branch: str,
) -> GitStep | None:
    options, operands = _options(words, _CHECKOUT_VALUES)
    created, branch = _named(options, variables, "-b", "-B", "--orphan")
    if created:
        return GitStep("branch", directory, branch=branch)
    if "--detach" in options:
        return GitStep("branch", directory, branch="")
    if operands == ["-"]:
        return GitStep("branch", directory)
    if (len(operands) != 1 or "--" in words
            or any(name in options for name in ("-p", "--patch", "--pathspec-from-file"))):
        return None
    # ``git checkout NAME`` may restore a file or folder named NAME instead.
    # So NAME is the branch only when it is the PR branch, and unknown
    # otherwise; a name no branch can have (``.``, ``./x``, ``/x``, a glob)
    # is a path.
    name = operands[0]
    if name.startswith((".", "/")) or any(char in name for char in "*?[\\"):
        return None
    expanded = _expand(name, variables)
    named = _branch(expanded) if expanded else None
    return GitStep("branch", directory, branch=named if named and named == pr_branch else None)


def _switch(words: Sequence[str], directory: str, variables: dict[str, str]) -> GitStep | None:
    options, operands = _options(words, _SWITCH_VALUES)
    created, branch = _named(options, variables, "-c", "-C", "--create", "--force-create",
                             "--orphan")
    if created:
        return GitStep("branch", directory, branch=branch)
    if "--detach" in options or "-d" in options:
        return GitStep("branch", directory, branch="")
    if not operands:
        return None
    if operands[0] == "-" or "-t" in options or "--track" in options:
        # The previous branch, or one named after a remote branch.
        return GitStep("branch", directory)
    expanded = _expand(operands[0], variables)
    return GitStep("branch", directory, branch=_branch(expanded) if expanded else None)


def _gh_checkout(words: Sequence[str], directory: str, variables: dict[str, str]) -> GitStep:
    options, _ = _options(words, frozenset({"-b", "--branch", "-R", "--repo"}))
    if "--detach" in options:
        return GitStep("branch", directory, branch="")
    # Without --branch, the pull request's branch is not in the command.
    _, branch = _named(options, variables, "-b", "--branch")
    return GitStep("branch", directory, branch=branch)


# Global options of git that take the next word as their value.
_GIT_VALUES = frozenset({"-c", "--namespace", "--config-env", "--super-prefix", "--exec-path"})


def _git_step(
    words: Sequence[str], base: str | None, variables: dict[str, str], pr_branch: str = "",
) -> GitStep | None:
    """Read one ``git ...`` or ``gh pr checkout`` command run in *base*."""
    if base is None:
        return None
    name = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name in ("gh", "gh.exe"):
        if list(words[1:3]) == ["pr", "checkout"]:
            return _gh_checkout(words[3:], base, variables)
        return None
    if name not in ("git", "git.exe"):
        return None
    directory: str | None = base
    index = 1
    while index < len(words) and words[index].startswith("-"):
        word = words[index]
        if word.startswith(("--git-dir", "--work-tree")):
            # The repository is then not the directory git runs in.
            return None
        if word == "-C":
            if index + 1 >= len(words):
                return None
            directory = _directory(words[index + 1], directory, variables)
            if directory is None:
                return None
            index += 2
            continue
        index += 2 if word in _GIT_VALUES else 1
    if index >= len(words):
        return None
    command, rest = words[index], list(words[index + 1:])
    if command == "worktree" and rest[:1] == ["add"]:
        return _worktree_add(rest[1:], directory, variables)
    if command == "clone":
        return _clone(rest, directory, variables)
    if command == "checkout":
        return _checkout(rest, directory, variables, pr_branch)
    if command == "switch":
        return _switch(rest, directory, variables)
    return None


def _command_start(words: list[str]) -> tuple[list[str], list[tuple[str, str]], int]:
    """Split a simple command into its words without prefixes, the
    ``NAME=value`` assignments before them, and how many compound commands
    it opens (or, negative, closes)."""
    depth = 0
    assignments: list[tuple[str, str]] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word in _OPENERS:
            depth += 1
        elif word in _CLOSERS:
            depth -= 1
        elif word == "env":
            index += 1
            while index < len(words) and (words[index].startswith("-") or _ASSIGN.match(words[index])):
                index += 1
            continue
        elif word == "timeout":
            index += 1
            while index < len(words) and words[index].startswith("-"):
                index += 1
            index += 1  # the duration
            continue
        elif word not in _PREFIXES:
            match = _ASSIGN.match(word)
            if not match:
                break
            assignments.append((match.group(1), match.group(2)))
        index += 1
    return words[index:], assignments, depth


def git_steps(command: str, cwd: str = "", *, branch: str = "") -> list[GitStep]:
    """Return the git steps in one shell command run in *cwd*, in order.

    *branch* is the PR branch. ``git checkout NAME`` puts the working tree on
    it when NAME is that branch; any other NAME gives an unknown branch, since
    NAME may be a file it restores.

    ``cd DIR`` moves later steps when DIR is absolute or relative to a known
    directory, after ``$NAME`` and ``${NAME}`` are filled in from plain
    ``NAME=value`` assignments earlier in the same command. A ``cd`` or an
    assignment in a pipeline, or inside ``(...)`` or ``$(...)``, ends there;
    one inside ``if``, a loop, ``case`` or ``{ ...; }`` makes the directory, or
    the name, unknown from there on. ``pushd``, ``popd`` and ``cd -`` make the
    directory unknown, and ``eval``, ``source`` and ``.`` the directory and
    every name. ``git -C DIR`` runs one command in DIR. A git command with
    ``--git-dir`` or ``--work-tree`` is skipped, and so is a command longer
    than 1 MiB.
    """
    if not command or len(command) > _MAX_COMMAND or not _HINT.search(command):
        return []
    tokens, parsed = _lex(command)
    if not parsed:
        return []
    start = cwd.replace("\\", "/")
    base: str | None = _join("", start) if _ABSOLUTE.match(start) else ""
    variables: dict[str, str] = {}
    saved: list[tuple[str | None, dict[str, str]]] = []
    depth = 0
    steps: list[GitStep] = []
    words: list[str] = []
    piped = False

    def finish(operator: str) -> None:
        nonlocal base, depth
        command_words, assignments, change = _command_start(words)
        nested = depth > 0 or change > 0
        depth = max(0, depth + change)
        alone = not piped and operator not in ("|", "|&", "&")
        if not command_words:
            for name, value in assignments:
                expanded = _expand(value, variables)
                if nested or not alone or expanded is None:
                    variables.pop(name, None)
                elif alone:
                    variables[name] = expanded
        elif command_words[0] == "cd":
            args = [word for word in command_words[1:] if word not in ("-P", "-L", "-e", "--")]
            if nested:
                base = None
            elif alone:
                # cd - goes back to the previous directory, which is not tracked.
                known = len(args) == 1 and args[0] != "-"
                base = _directory(args[0], base, variables) if known else None
        elif command_words[0] in _MOVERS or command_words[0] in _RUNNERS:
            if nested or alone:
                base = None
                if command_words[0] in _RUNNERS:
                    variables.clear()
        else:
            step = _git_step(command_words, base, variables, branch)
            if step is not None:
                steps.append(step)

    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if is_break(token):
            operators = _operators(token)
            finish(next((op for op in operators if op not in ("(", ")")), "\n"))
            words = []
            for operator in operators:
                if operator == "(":
                    saved.append((base, dict(variables)))
                elif operator == ")" and saved:
                    base, variables = saved.pop()
            piped = bool(operators) and operators[-1] in ("|", "|&")
        elif is_operator(token):
            # A redirect: skip its target.
            if index < len(tokens) and not is_operator(tokens[index]):
                index += 1
        elif not token.startswith(_FD_MARK):
            words.append(token)
    finish("")
    return steps


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

# A Win32 device prefix: \\?\ or \\.\ (here with / separators), or the NT
# \??\ form, optionally before UNC\.
_DEVICE = re.compile(r"^(?://[?.]/|/\?\?/)(UNC/)?", re.IGNORECASE)
_DRIVE = re.compile(r"^[A-Za-z]:/")
# Directories where a lookup can make the machine mount another host: the
# automounter's host maps on macOS (and often Linux). macOS file systems
# usually ignore case.
_AUTOMOUNT = re.compile(r"^/(?:net|Network)(?:/|$)", re.IGNORECASE)
_ON_WINDOWS = os.name == "nt"
# A path longer than this is compared as written, not resolved.
_MAX_RESOLVED = 4096


def _plain(path: str) -> str:
    r"""Return *path* with ``/`` separators and no Win32 device prefix.

    ``\\?\C:\x`` and ``\??\C:\x`` are ``C:/x``; ``\\?\UNC\host\share`` and
    ``\??\UNC\host\share`` are ``//host/share``. Any other device, such as
    ``\\.\pipe\x``, is left relative, so it is not read as a path.
    """
    value = path.strip().replace("\\", "/")
    match = _DEVICE.match(value)
    if match:
        rest = value[match.end():]
        value = f"//{rest}" if match.group(1) else rest
    return value


def _local(value: str) -> bool:
    """True when looking *value* up cannot reach another host.

    *value* is from :func:`_plain`, normalized. A UNC path never is, nor a
    path under ``/net`` or ``/Network``; on Windows only a drive path is.
    """
    if value.startswith("//"):
        return False
    if _ON_WINDOWS:
        return bool(_DRIVE.match(value))
    return value.startswith("/") and not _AUTOMOUNT.match(value)


def _parent(path: str, root: str) -> str:
    parent = path.rsplit("/", 1)[0]
    return parent if len(parent) > len(root.rstrip("/")) else root


def _absolute_target(target: str) -> bool:
    """True when a link target starts again from a root: ``/`` on POSIX, and on
    Windows a drive or UNC path."""
    if _ON_WINDOWS:
        return bool(_DRIVE.match(target)) or target.startswith("/")
    return target.startswith("/")


def _resolve(value: str) -> str:
    """Resolve symlinks in *value*, an absolute path from :func:`_plain`, one
    component at a time.

    On POSIX this is what ``os.path.realpath`` gives on Python 3.14: ``..``
    climbs out of the path resolved so far, a missing component is kept as
    written while the walk goes on, and a link in a loop is kept as written
    while the rest is resolved. (Python 3.10's ``realpath`` stops resolving
    at such a link.) On Windows, ``..`` is read as text first, in the path
    and in each link target, as ``ntpath.realpath`` does.

    A component that is not local (see :func:`_local`) is never looked up,
    and a link whose target is not local is not followed: the rest of the
    path is then kept as written, so a symlink in a checkout cannot make a
    review reach another host.
    """
    # On POSIX not normalized first: ``link/..`` is the parent of the link's
    # target. Each component is checked on the way, so ``/x/../net`` stops at /net.
    if len(value) > _MAX_RESOLVED or not _local(_join("", value)):
        return _join("", value)
    if _ON_WINDOWS:
        value = _join("", value)
    root = value[:3] if _DRIVE.match(value) else "/"
    pending: deque[str | tuple[str]] = deque(part for part in value[len(root):].split("/") if part)
    resolved = root
    # How many trailing components of *resolved* do not exist: no link is
    # looked up below a missing one, and each ``..`` climbs back one.
    missing = 0
    # Each link's resolved target, or None while it is being resolved.
    seen: dict[str, str | None] = {}
    budget = _MAX_RESOLVED
    while pending:
        part = pending.popleft()
        if isinstance(part, tuple):
            # The target of the link part[0] is now resolved.
            seen[part[0]] = resolved
            continue
        budget -= 1
        if budget < 0:
            return _join("", "/".join([resolved, *(p for p in pending if isinstance(p, str))]))
        if part == ".":
            continue
        if part == "..":
            resolved = _parent(resolved, root)
            missing = max(0, missing - 1)
            continue
        candidate = f"{resolved}{part}" if resolved.endswith("/") else f"{resolved}/{part}"
        if missing:
            resolved, missing = candidate, missing + 1
            continue
        if not _local(candidate):
            return _join("", "/".join([candidate, *(p for p in pending if isinstance(p, str))]))
        if candidate in seen:
            cached = seen[candidate]
            # A loop leaves the link as it is; a resolved link is reused.
            resolved = candidate if cached is None else cached
            continue
        try:
            target = os.readlink(candidate)
        except OSError as error:
            resolved = candidate
            if error.errno in (errno.ENOENT, errno.ENOTDIR):
                missing = 1
            continue
        except ValueError:
            return _join("", "/".join([candidate, *(p for p in pending if isinstance(p, str))]))
        if _ON_WINDOWS:
            target = _plain(target)
        if len(target) > _MAX_RESOLVED:
            return _join("", "/".join([candidate, *(p for p in pending if isinstance(p, str))]))
        if _ON_WINDOWS:
            # Windows joins a relative target to the link's directory and reads .. as text.
            target = _join(resolved, target)
        if _absolute_target(target):
            # Checked as text for safety; walked as written.
            if not _local(_join("", target)):
                return _join("", "/".join([candidate, *(p for p in pending if isinstance(p, str))]))
            new_root = target[:3] if _DRIVE.match(target) else "/"
            resolved, missing = new_root, 0
            parts = target[len(new_root):].split("/")
            root = new_root
        else:
            parts = target.split("/")
        seen[candidate] = None
        pending.appendleft((candidate,))
        pending.extendleft(reversed([part for part in parts if part]))
    return resolved


def real_path(path: str) -> str:
    """Return absolute *path* with ``/`` separators and symlinks resolved, or "".

    Like ``os.path.realpath`` (see :func:`_resolve`), but a UNC or device
    path, a path under ``/net`` or ``/Network``, on Windows any path but a
    drive path, and anything a link points to there, is kept as written
    instead of looked up. "" for a path that is not absolute.
    """
    value = _plain(path)
    if not (value.startswith("/") or _DRIVE.match(value)):
        return ""
    return _resolve(value)


def _forms(path: str) -> tuple[str, str]:
    """Return ``(path, key)`` for an absolute path, or ``("", "")``.

    *path* is from :func:`real_path`. *key* is how two spellings of one
    place compare: macOS ``/private/var`` is ``/var``, and a Windows path is
    compared without case.
    """
    value = real_path(path)
    if not value:
        return "", ""
    if re.match(r"^/private/(?:tmp|var|etc)(?:/|$)", value):
        value = value[len("/private"):]
    if _WINDOWS.match(value) or _WINDOWS.match(_plain(path)):
        return value, value.casefold()
    return value, value


def _inside(forms: tuple[str, str], root: tuple[str, str]) -> str | None:
    """*forms* relative to *root*, both from :func:`_forms`: "" when equal, None outside."""
    (value, key), (_, root_key) = forms, root
    if not key or not root_key:
        return None
    if key == root_key:
        return ""
    parts, root_parts = key.split("/"), root_key.rstrip("/").split("/")
    if parts[:len(root_parts)] != root_parts:
        return None
    # The key folds case, so take the remainder from the path, part by part.
    return "/".join(value.split("/")[len(root_parts):])


def path_key(path: str) -> str:
    """Return the form two spellings of one absolute path share, or "" if not absolute."""
    return _forms(path)[1]


def relative_inside(path: str, root: str) -> str | None:
    """Return *path* relative to *root* when it is inside it, or None.

    Both are absolute, POSIX or Windows; ``""`` means *path* is *root*.
    """
    return _inside(_forms(path), _forms(root))


# ---------------------------------------------------------------------------
# The repository's working trees
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SessionPlace:
    """Where one session ran: its directory, the branch it started on,
    whether it is known to be in the review's repository, and when it
    started (None when no event of the session has a usable time)."""

    session_id: str
    cwd: str
    start_branch: str
    in_repository: bool
    started_at: float | None = None


@dataclass(frozen=True)
class Located:
    """A written path read as a path in the review's repository.

    ``path`` is the repository path, or, with ``suffix``, a path relative to
    the session's directory whose place in the repository is not known.
    ``tree`` is the key of the working tree it is in.
    """

    path: str
    tree: str
    suffix: bool = False


class RepoTrees:
    """The working trees of the repository a review runs in, over time.

    Built from the review checkout (its root, its remotes, ``git worktree
    list`` and the directories :func:`tracked_directories` gives) and the
    git steps that :meth:`record` is given. *tracked* is those directories,
    or a function that returns them, called the first time a git step in a
    directory inside a session's tree needs them, and only then. A worktree
    or a clone that a session added counts from the time of that step, and
    only when it belongs to this repository: a worktree added from a
    directory in one of its working trees, or a clone of one of its remotes.
    """

    def __init__(
        self,
        root: str = "",
        remotes: Iterable[str] = (),
        listed: Sequence[tuple[str, str | None]] = (),
        tracked: Iterable[str] | Callable[[], Iterable[str]] = (),
    ) -> None:
        self._cache: dict[str, tuple[str, str]] = {}
        # Directories that hold a tracked file, from the root; and folded, for
        # Windows. Read when :meth:`_tracked_directories` first needs them.
        self._tracked_source = tracked
        self._tracked: tuple[frozenset[str], frozenset[str]] | None = None
        self.root = self._forms(root)[1] if root else ""
        self.remotes = frozenset(remotes)
        # (forms, branch) of each worktree git lists, and the checkout.
        self.listed: list[tuple[tuple[str, str], str | None]] = []
        for path, branch in listed:
            forms = self._forms(path)
            if forms[1]:
                self.listed.append((forms, branch))
        if self.root and all(forms[1] != self.root for forms, _ in self.listed):
            self.listed.insert(0, (self._forms(root), None))
        self._listed_branch = {forms[1]: branch for forms, branch in self.listed}
        self._listed_keys = frozenset(key.rstrip("/") for key in self._listed_branch)
        # Each tree's key, and since when it counts: always, for a listed one.
        self._since: dict[str, float] = dict.fromkeys(self._listed_branch, float("-inf"))
        # (since, forms) of each working tree a session added.
        self.added: list[tuple[float, tuple[str, str]]] = []
        # (when, tree key, branch) of each recorded branch change, by time.
        self.branches: list[tuple[float, str, str | None]] = []
        # Per tree: the times, branches and sessions of its branch changes.
        self._history: dict[str, tuple[list[float], list[str | None], list[str]]] = {}
        # The numbers :meth:`record` returned for the steps in this repository.
        self.accepted: set[int] = set()
        self._pending: list[tuple[float, int, GitStep, SessionPlace]] = []

    def _tracked_directories(self) -> tuple[frozenset[str], frozenset[str]]:
        """The directories that hold a tracked file, as given and casefolded."""
        if self._tracked is None:
            source = self._tracked_source
            found = frozenset(source() if callable(source) else source)
            self._tracked = (found, frozenset(path.casefold() for path in found))
        return self._tracked

    def _forms(self, path: str) -> tuple[str, str]:
        found = self._cache.get(path)
        if found is None:
            found = self._cache[path] = _forms(path)
        return found

    def is_listed(self, path: str) -> bool:
        """True when *path* is the checkout, a worktree git lists, or inside one.

        As :func:`relative_inside` with each of them, but each path is
        resolved once per review, and *path* is looked up by its parents.
        """
        key = self._forms(path)[1].rstrip("/") if self._listed_keys else ""
        if not key:
            return False
        parts = key.split("/")
        return any("/".join(parts[:size]) in self._listed_keys for size in range(len(parts), 0, -1))

    def record(self, when: float, step: GitStep, place: SessionPlace) -> int:
        """Queue one git step of a session and return its number.

        :meth:`resolve` applies the steps in time order.
        """
        number = len(self._pending)
        self._pending.append((when, number, step, place))
        return number

    def resolve(self) -> None:
        """Apply the recorded steps: a step outside this repository is dropped."""
        from .cognitive_debt import _remote_identity

        for when, number, step, place in sorted(self._pending, key=lambda item: item[:2]):
            owner = place.session_id
            if step.kind == "clone":
                identity = _remote_identity(step.remote)
                if not identity or identity not in self.remotes or not self._add(when, step, owner):
                    continue
            elif step.kind == "worktree":
                if self._tree_of(step.directory, when, place) is None or not self._add(
                    when, step, owner,
                ):
                    continue
            else:
                tree = self._tree_of(step.directory, when, place)
                if tree is None:
                    continue
                self._branch(when, tree, step.branch, owner)
            self.accepted.add(number)
        self._pending.clear()

    def _branch(self, when: float, tree: str, branch: str | None, owner: str) -> None:
        # Steps arrive in time order, so each history stays sorted.
        self.branches.append((when, tree, branch))
        times, names, owners = self._history.setdefault(tree, ([], [], []))
        times.append(when)
        names.append(branch)
        owners.append(owner)

    def _add(self, when: float, step: GitStep, owner: str) -> bool:
        """Add the working tree a step made.

        A file system root, or a path that would hold the directory git ran
        in or another tree git lists, is not a new working tree.
        """
        forms = self._forms(step.root)
        # Not ``//[^/]*/?[^/]*``, which backtracks for a time quadratic in a long first part.
        if not forms[1] or re.fullmatch(r"/|[a-z]:/|//[^/]*(?:/[^/]*)?", forms[1]):
            return False
        if step.directory:
            inside = _inside(self._forms(step.directory), forms)
            if inside or (inside == "" and step.kind == "worktree"):
                return False
        if any(_inside(tree, forms) for tree, _ in self.listed):
            return False
        self.added.append((when, forms))
        self._since[forms[1]] = min(self._since.get(forms[1], when), when)
        self._branch(when, forms[1], step.branch, owner)
        return True

    def _deepest(self, path: str, when: float | None) -> tuple[str, str] | None:
        """``(tree key, path relative to it)`` for the deepest working tree holding *path*.

        A tree a session added counts only from the time it was added.
        """
        value, key = self._forms(path)
        if not key:
            return None
        parts = key.split("/")
        for size in range(len(parts), 0, -1):
            candidate = "/".join(parts[:size])
            since = self._since.get(candidate)
            if since is not None and (when is None or since <= when):
                # The key folds case, so the remainder comes from the path.
                return candidate, "/".join(value.split("/")[size:])
        return None

    def own_tree(self, place: SessionPlace) -> str:
        """The key of the working tree that holds the session's directory."""
        found = self._deepest(place.cwd, None) if place.cwd else None
        if found:
            return found[0]
        return self._forms(place.cwd)[1] or f"\0session:{place.session_id}"

    def _tree_of(self, directory: str, when: float, place: SessionPlace) -> str | None:
        """The key of the working tree of this repository a git step in *directory* is for.

        That is a tree whose root *directory* is, or the session's own tree,
        when the session is known to be in this repository and *directory* is
        the session's own directory or a directory inside its tree that holds
        a tracked file. Any other directory, such as a submodule or a nested
        clone inside a tree, or a directory above one, gives None.
        """
        if not directory:
            return self.own_tree(place) if place.in_repository else None
        key = self._forms(directory)[1]
        if not key:
            return None
        since = self._since.get(key)
        if since is not None and since <= when:
            return key
        if not place.in_repository:
            return None
        if place.cwd and key == self._forms(place.cwd)[1]:
            return self.own_tree(place)
        found = self._deepest(directory, when)
        if found and found[1] and found[0] == self.own_tree(place):
            # Only such a step reads the tracked files. A submodule is one
            # tracked path, never a directory holding one.
            tracked, folded = self._tracked_directories()
            if _WINDOWS.match(found[0]):
                inside = found[1].casefold() in folded
            else:
                inside = found[1] in tracked
            if inside:
                return found[0]
        return None

    def locate(self, path: str, when: float | None, place: SessionPlace) -> Located | None:
        """Read a path a session wrote as a repository path, or None outside the repository.

        An absolute path, or a relative one when the session's directory is
        known, is looked up in the working trees. A relative path outside
        them keeps its components for a suffix match in the session's own
        tree. An absolute path outside them is not in this repository.
        """
        relative = not _ABSOLUTE.match(path)
        absolute = _join(place.cwd, path) if relative and place.cwd else (
            "" if relative else path
        )
        if absolute:
            found = self._deepest(absolute, when)
            if found and found[1]:
                return Located(found[1], found[0])
        if not relative:
            return None
        return Located(path, self.own_tree(place), suffix=True)

    def branch_at(
        self, tree: str, when: float | None, place: SessionPlace,
    ) -> tuple[str | None, bool]:
        """Return ``(branch, recorded)`` for *tree* when the session wrote at *when*.

        ``recorded`` is True when a recorded git step, or ``git worktree
        list`` for a tree other than the review checkout, says the branch,
        and False for the session's start branch. The branch is None when
        nothing says it and ``""`` for a detached HEAD.

        In the session's own tree, a step another session ran before this
        one started says nothing: the branch it started on is newer. Nor does
        any step of another session when this one has no usable time, so its
        start branch is its branch there.
        """
        own = tree == self.own_tree(place)
        history = self._history.get(tree)
        if history is not None:
            times, names, owners = history
            index = len(times) if when is None else bisect.bisect_right(times, when)
            if index:
                latest = index - 1
                stale = own and owners[latest] != place.session_id and (
                    place.started_at is None or times[latest] < place.started_at
                )
                if not stale:
                    return names[latest], True
        if own and place.start_branch not in ("", "HEAD"):
            return place.start_branch, False
        if tree in self._listed_branch and tree != self.root:
            return self._listed_branch[tree], True
        return None, False


def tracked_directories(paths: Iterable[str]) -> frozenset[str]:
    """Return each directory that holds a file in *paths*, as a path from the root.

    *paths* are from ``git ls-files``, ``/``-separated. A submodule is listed
    as one path, so it is never one of these directories.
    """
    found: set[str] = set()
    for path in paths:
        parts = path.split("/")[:-1]
        for size in range(len(parts), 0, -1):
            directory = "/".join(parts[:size])
            if directory in found:
                break
            found.add(directory)
    return frozenset(found)


def listed_worktrees(cwd: str) -> list[tuple[str, str | None]]:
    """Return ``(path, branch)`` for each worktree of the repository at *cwd*.

    The branch is ``""`` for a detached HEAD and None when git does not name
    one. [] when git cannot list them, also before git 2.36, which has no
    ``-z``: without it a newline in a worktree path could forge a record.
    """
    from .external_evidence import _git

    out = _git(["worktree", "list", "--porcelain", "-z"], cwd)
    found: list[tuple[str, str | None]] = []
    path = ""
    branch: str | None = None
    for line in (out or "").split("\0") + [""]:
        if line.startswith("worktree "):
            path, branch = line[len("worktree "):], None
        elif line.startswith("branch "):
            branch = _branch(line[len("branch "):])
        elif line == "detached":
            branch = ""
        elif not line and path:
            found.append((path, branch))
            path, branch = "", None
    return found


__all__ = [
    "GitStep",
    "Located",
    "RepoTrees",
    "SessionPlace",
    "git_steps",
    "listed_worktrees",
    "path_key",
    "real_path",
    "relative_inside",
    "tracked_directories",
]
