"""Record which setup a session started with, as names and digests.

Each ``session_start`` event of Claude Code, Codex and Copilot CLI lists the
agent's version, its instruction files, skills, plugins, hook settings and MCP
servers. ``meta.json`` holds the digest of the whole list, so sessions with the
same setup are found without reading their events.

* The list says what was present, not what the agent loaded. It holds every
  file the agent can read at a session start by its documentation.
* No content is recorded. A file outside the repository, or the user's own when
  the repository holds the home folder, has a scope and no path. An MCP server has its program, package and version, and never its
  arguments, URL or environment, which can hold a token.
* The same setup gives the same digest on every machine: no absolute paths,
  and CRLF counts as LF in text files.
* What could not be read has a ``reason`` and makes ``complete`` false.

The agent waits for this hook, so nothing here starts a process, and what is
read is bounded by size and count, never by time.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Collection, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from .global_scope import git_root
from .hook_config import (
    _DIGEST_LENGTH,
    claude_config_dir,
    claude_managed_settings_dir,
    codex_config_dir,
)

# Additive ``session_start`` data field. Traces written before it lack it.
CONFIG_INVENTORY_KEY = "config_inventory"
SCHEMA_VERSION = 1
UNKNOWN = "unknown"

_AGENTS = {"claude": "claude-code", "codex": "codex", "copilot": "copilot"}

_MAX_FILE_BYTES = 1024 * 1024
# ~/.claude.json also holds Claude Code's state for every project.
_MAX_CONFIG_BYTES = 8 * 1024 * 1024
_MAX_FOLDER_BYTES = 16 * 1024 * 1024
# Entries count files, folders and links, each time one is reached: links can
# give a few folders any number of paths.
_MAX_FOLDER_ENTRIES = 2000
_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_MAX_TOTAL_ENTRIES = 20_000
# How deep Claude Code follows ``@path`` imports.
_MAX_IMPORT_HOPS = 4
_CODEX_SKILL_DEPTH = 6

# Written by tools rather than the author, so they differ between machines.
_GENERATED = frozenset({".git", "node_modules", "__pycache__", ".DS_Store"})
# Claude Code's own markers in an installed plugin's folder.
_PLUGIN_MARKERS = frozenset({".orphaned_at", ".in_use"})

_VERSION = re.compile(r"\d[\w.+-]{0,63}", re.ASCII)
_PLUGIN_VERSION = re.compile(r"[\w.+-]{1,64}", re.ASCII)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


class _Unread(Exception):
    """Why a file or folder has no digest."""


def _text_bytes(data: bytes) -> bytes:
    # Git's own test for a binary file: a NUL in the first 8000 bytes.
    return data if b"\0" in data[:8000] else data.replace(b"\r\n", b"\n")


def _short(digest: str) -> str:
    return digest[:_DIGEST_LENGTH]


def _short_hex(version: str) -> str:
    """Shorten a commit SHA in a version, which the secret redactor would mask."""
    return re.sub(r"[0-9a-f]{40,}", lambda match: _short(match.group()), version)


class _Reader:
    """Reads regular files, within limits for the whole inventory."""

    def __init__(self) -> None:
        self.entries_left = _MAX_TOTAL_ENTRIES
        self.bytes_left = _MAX_TOTAL_BYTES

    def count(self) -> None:
        if not self.entries_left:
            raise _Unread("too_large")
        self.entries_left -= 1

    def read(self, path: Path, limit: int = _MAX_FILE_BYTES, *, counted: bool = False) -> bytes | None:
        """Return a file's bytes, or None when there is no such file.

        *counted* is for a file that a folder's listing has counted.
        """
        try:
            info = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except (OSError, ValueError):
            raise _Unread("unreadable") from None
        # Reading a FIFO or a link to /dev/zero would not end.
        if not stat.S_ISREG(info.st_mode):
            raise _Unread("not_a_file")
        if info.st_size > min(limit, self.bytes_left):
            raise _Unread("too_large")
        if not counted:
            self.count()
        try:
            with open(path, "rb") as handle:
                data = handle.read(info.st_size + 1)
        except OSError:
            raise _Unread("unreadable") from None
        self.bytes_left -= len(data)
        return data

    def folder_digest(self, folder: Path, skip: Collection[str] = ()) -> str:
        """Digest the names and contents of every file below *folder*."""
        total = hashlib.sha256()
        size = 0
        for name, path in _walk(_Listing(self), folder, skip):
            data = self.read(path, _MAX_FOLDER_BYTES - size, counted=True)
            if data is None:  # a link to nothing
                raise _Unread("unreadable")
            size += len(data)
            total.update(name.encode("utf-8", "surrogatepass") + b"\0")
            total.update(hashlib.sha256(_text_bytes(data)).digest())
        return _short(total.hexdigest())


class _Listing:
    """Lists the folders of one search, and counts all it lists against both limits."""

    def __init__(self, reader: _Reader) -> None:
        self.reader = reader
        self.left = _MAX_FOLDER_ENTRIES

    def names(self, folder: Path, skip: Collection[str] = ()) -> list[str]:
        """Return the names in *folder* in order, none when there is no such folder."""
        names = []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name in _GENERATED or entry.name in skip:
                        continue
                    if not self.left:
                        raise _Unread("too_large")
                    self.left -= 1
                    self.reader.count()
                    names.append(entry.name)
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError:
            raise _Unread("unreadable") from None
        return sorted(names)


def _walk(listing: _Listing, folder: Path, skip: Collection[str] = ()) -> Iterator[tuple[str, Path]]:
    """Yield (relative name, path) of each file below *folder*, in name order.

    Links are followed, as the agents do, but never back into a folder that
    holds the link.
    """
    stack = [("", folder, (os.path.realpath(folder),))]
    while stack:
        prefix, current, parents = stack.pop()
        for name in listing.names(current, () if prefix else skip):
            path = current / name
            if os.path.isdir(path):
                real = os.path.realpath(path)
                if real not in parents:
                    stack.append((f"{prefix}{name}/", path, (*parents, real)))
            else:
                yield prefix + name, path


# ---------------------------------------------------------------------------
# MCP servers
# ---------------------------------------------------------------------------

_PROGRAM = re.compile(r"[A-Za-z0-9._+-]{1,64}")
_NPM_NAME = re.compile(r"(?:@[a-z0-9~-][\w.~-]*/)?[a-z0-9~-][\w.~-]*", re.IGNORECASE | re.ASCII)
_PYPI_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_IMAGE_NAME = re.compile(r"[a-z0-9][a-z0-9._/:-]*")
_VERSION_TEXT = re.compile(r"[\w.^~<>=*+!-]{1,64}", re.ASCII)
_EXACT_SEMVER = re.compile(r"v?\d+\.\d+\.\d+(?:[-+][\w.+-]+)?", re.ASCII)
_EXACT_PYPI = re.compile(r"\d+(?:[.!]\w+)*(?:\+[\w.]+)?", re.ASCII)
_IMAGE_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")

# Options before the package name, by whether a value follows. After an option
# in neither set, the next word may be that option's value, such as a token,
# so the package is then unknown.
_NPX_FLAGS = frozenset({
    "-y", "--yes", "--no", "--no-install", "-q", "--quiet", "--silent", "--offline",
    "--prefer-offline", "--prefer-online", "--ignore-existing", "--bun", "--",
})
_UVX_FLAGS = frozenset({
    "-q", "--quiet", "-v", "--verbose", "--isolated", "--no-cache", "-n", "--offline",
    "--refresh", "-U", "--upgrade", "--no-config", "--native-tls", "--no-progress", "--",
})
_UVX_VALUES = frozenset({
    "-p", "--python", "--with", "--with-requirements", "--index", "--index-url", "-i",
    "--default-index", "--extra-index-url", "--find-links", "-f", "--cache-dir", "--directory",
})
_PIPX_FLAGS = frozenset({"-q", "--quiet", "-v", "--verbose", "--no-cache", "--"})
_PIPX_VALUES = frozenset({"--python", "--pip-args", "--index-url", "-i", "--with"})
_DOCKER_FLAGS = frozenset({
    "-i", "--interactive", "-t", "--tty", "-it", "-ti", "--rm", "--init", "-d", "--detach",
    "--privileged", "--read-only", "-P", "--publish-all",
})
_DOCKER_VALUES = frozenset({
    "-e", "--env", "--env-file", "-v", "--volume", "--mount", "--name", "--network", "--net",
    "-p", "--publish", "-u", "--user", "-w", "--workdir", "--entrypoint", "--platform", "--pull",
    "--add-host", "-l", "--label", "-m", "--memory", "--cpus", "--security-opt", "--cap-add",
    "--cap-drop", "--tmpfs", "-h", "--hostname", "--gpus",
})

# How a program names the package it fetches and runs:
# (sub-commands, flags, options with a value, options that name the package, kind)
_Runner = tuple[tuple[str, ...], frozenset[str], frozenset[str], frozenset[str], str]
_NONE: frozenset[str] = frozenset()
_NPM_PACKAGE = frozenset({"-p", "--package"})
_RUNNERS: dict[str, tuple[_Runner, ...]] = {
    "npx": (((), _NPX_FLAGS, _NONE, _NPM_PACKAGE, "npm"),),
    "bunx": (((), _NPX_FLAGS, _NONE, _NPM_PACKAGE, "npm"),),
    "pnpx": (((), _NPX_FLAGS, _NONE, _NPM_PACKAGE, "npm"),),
    "npm": (
        (("exec",), _NPX_FLAGS, _NONE, _NPM_PACKAGE, "npm"),
        (("x",), _NPX_FLAGS, _NONE, _NPM_PACKAGE, "npm"),
    ),
    "pnpm": ((("dlx",), _NPX_FLAGS, _NONE, _NPM_PACKAGE, "npm"),),
    "yarn": ((("dlx",), _NPX_FLAGS, _NONE, _NPM_PACKAGE, "npm"),),
    "bun": ((("x",), _NPX_FLAGS, _NONE, _NPM_PACKAGE, "npm"),),
    "uvx": (((), _UVX_FLAGS, _UVX_VALUES, frozenset({"--from"}), "pypi"),),
    "uv": ((("tool", "run"), _UVX_FLAGS, _UVX_VALUES, frozenset({"--from"}), "pypi"),),
    "pipx": ((("run",), _PIPX_FLAGS, _PIPX_VALUES, frozenset({"--spec"}), "pypi"),),
    "docker": ((("run",), _DOCKER_FLAGS, _DOCKER_VALUES, _NONE, "image"),),
    "podman": ((("run",), _DOCKER_FLAGS, _DOCKER_VALUES, _NONE, "image"),),
}


def _program(command: str) -> str:
    """Return the program's name, or UNKNOWN when the text could hold more than a name."""
    name = re.split(r"[\\/]", command.strip())[-1]
    base = re.sub(r"\.(?:cmd|exe|bat|ps1)$", "", name, flags=re.IGNORECASE)
    if base in _RUNNERS:
        return base
    # A command with spaces can be a whole command line, arguments included.
    if re.search(r"\s", command.strip()):
        return UNKNOWN
    return base if _PROGRAM.fullmatch(base) else UNKNOWN


def _package_word(args: list[str], runner: _Runner) -> str | None:
    """Return the word that names the package, or None when it is not certain."""
    _, flags, valued, names_package, _ = runner
    index = 0
    while index < len(args):
        word = args[index]
        option, equals, value = word.partition("=")
        if option in names_package:
            if equals:
                return value
            return args[index + 1] if index + 1 < len(args) else None
        if not word.startswith("-"):
            return word
        if word in valued:
            index += 2
        elif word in flags or (equals and option.startswith("--")):
            index += 1
        else:
            return None
    return None


def _version_text(version: str) -> str:
    return _short_hex(version) if _VERSION_TEXT.fullmatch(version) else UNKNOWN


def _split_package(word: str, kind: str) -> tuple[str, str, bool | None]:
    """Return (package, version, pinned) of a package word."""
    if word.startswith((".", "/", "~", "\\")) or re.match(r"[A-Za-z]:[\\/]", word):
        return UNKNOWN, UNKNOWN, None  # a local folder, whose content is not recorded
    if kind == "image":
        name, _, pin = word.partition("@")
        digest = _IMAGE_DIGEST.fullmatch(pin)
        tag = ""
        if ":" in name.rsplit("/", 1)[-1]:
            name, _, tag = name.rpartition(":")
        if not _IMAGE_NAME.fullmatch(name):
            return UNKNOWN, UNKNOWN, False
        if digest:
            return name, "sha256:" + _short(digest.group(1)), True
        return name, _version_text(tag), False
    if kind == "npm":
        at = word.find("@", 1)
        name, version = (word, "") if at < 0 else (word[:at], word[at + 1:])
        known, exact = _NPM_NAME.fullmatch(name), _EXACT_SEMVER.fullmatch(version)
    else:
        match = re.fullmatch(r"([^\[\]@=<>!~\s]+)(?:\[[\w.,\s-]*\])?(?:(===?|@)(.*)|([<>!~].*))?", word)
        if match is None:
            return UNKNOWN, UNKNOWN, False
        name, version = match.group(1), match.group(3) or match.group(4) or ""
        known, exact = _PYPI_NAME.fullmatch(name), _EXACT_PYPI.fullmatch(version)
    if not known:
        return UNKNOWN, UNKNOWN, False
    return name, _version_text(version), bool(exact)


def mcp_server(name: str, scope: str, config: Mapping[str, Any]) -> dict[str, Any]:
    """Describe an MCP server without its arguments, URL or environment.

    ``pinned`` is false when the server can run other code tomorrow with the
    same settings, and null when the settings do not tell: a local program or
    a remote server.
    """
    entry: dict[str, Any] = {"name": name, "scope": scope}
    command, args = config.get("command"), config.get("args")
    words = [arg for arg in args if isinstance(arg, str)] if isinstance(args, list) else []
    if isinstance(command, list):  # some configs hold the command line as a list
        parts = [part for part in command if isinstance(part, str)]
        command, words = (parts[0] if parts else None), parts[1:] + words
    if not isinstance(command, str) or not command.strip():
        remote = any(isinstance(config.get(key), str) for key in ("url", "httpUrl", "serverUrl"))
        return {**entry, "transport": "remote" if remote else UNKNOWN, "pinned": None}
    program = _program(command)
    if program == "cmd" and len(words) > 1 and words[0].lower() == "/c":
        program, words = _program(words[1]), words[2:]
    entry.update(transport="stdio", program=program, pinned=None)
    for runner in _RUNNERS.get(program, ()):
        prefix = runner[0]
        if tuple(words[:len(prefix)]) != prefix:
            continue
        word = _package_word(words[len(prefix):], runner)
        package, version, pinned = (
            (UNKNOWN, UNKNOWN, None) if word is None else _split_package(word, runner[4])
        )
        entry.update(package=package, version=version, pinned=pinned)
        break
    return entry


# ---------------------------------------------------------------------------
# Agent version
# ---------------------------------------------------------------------------

_CLAUDE_AI_AGENT = re.compile(r"claude-code[_/](\d+)[-.](\d+)[-.](\d+)(?:[_/].*)?", re.ASCII)
_CODEX_VERSION = re.compile(rb'"cli_version":\s*"([\w.+-]{1,64})"')


def agent_version(provider: str, payload: Mapping[str, Any]) -> tuple[str, str]:
    """Return (version, ""), or (UNKNOWN, reason).

    Claude Code names itself in AI_AGENT, such as claude-code_2-1-358_harness,
    and Copilot CLI sets COPILOT_CLI_BINARY_VERSION for its hooks. Codex gives
    hooks no version, but has written its transcript's first line by then.
    """
    if provider == "claude":
        match = _CLAUDE_AI_AGENT.fullmatch(os.environ.get("AI_AGENT", ""))
        version = ".".join(match.groups()) if match else os.environ.get("CLAUDE_CODE_VERSION", "")
    elif provider == "copilot":
        version = os.environ.get("COPILOT_CLI_BINARY_VERSION", "")
    elif payload.get("source") in ("resume", "compact"):
        # The first line is from the session's first start, maybe of an older Codex.
        return UNKNOWN, "not_reported_on_resume"
    else:
        version = _codex_transcript_version(payload.get("transcript_path"))
    if _VERSION.fullmatch(version):
        return version, ""
    return UNKNOWN, "not_reported"


def _codex_transcript_version(path: object) -> str:
    if not isinstance(path, str) or not path:
        return ""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return ""
        with open(path, "rb") as handle:
            # The version comes before the long base instructions.
            head = handle.read(8192).split(b"\n", 1)[0]
    except (OSError, ValueError):
        return ""
    match = _CODEX_VERSION.search(head) if b'"session_meta"' in head else None
    return match.group(1).decode("ascii", "replace") if match else ""


# ---------------------------------------------------------------------------
# Collecting
# ---------------------------------------------------------------------------

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_IMPORT = re.compile(r"(?:^|\s)@((?:\\ |[^\s\\])+)")


def _without_code(text: str) -> str:
    """Return Markdown without fenced blocks, comments and code spans, in one pass each."""
    lines, fence = [], ""
    for line in text.split("\n"):
        match = _FENCE.match(line)
        if fence:
            if match and match.group(1).startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif match:
            fence = match.group(1)
            lines.append("")
        else:
            lines.append(line)
    text, kept, position = "\n".join(lines), [], 0
    while (start := text.find("<!--", position)) >= 0 and (end := text.find("-->", start)) >= 0:
        kept.append(text[position:start])
        position = end + 3
    text = " ".join((*kept, text[position:]))
    # A code span never crosses a blank line.
    return "\n\n".join(_without_spans(block) for block in re.split(r"\n[ \t]*\n", text))


def _without_spans(block: str) -> str:
    runs = [match.span() for match in re.finditer("`+", block)]
    last = {end - start: index for index, (start, end) in enumerate(runs)}
    kept, position, index = [], 0, 0
    while index < len(runs):
        start, end = runs[index]
        close = index + 1
        if last[end - start] > index:
            while runs[close][1] - runs[close][0] != end - start:
                close += 1
            kept.append(block[position:start])
            position, index = runs[close][1], close
        index += 1
    return " ".join((*kept, block[position:]))


def import_paths(text: str) -> list[str]:
    """Return the ``@path`` imports of an instruction file, outside code and comments."""
    found = _IMPORT.findall(_without_code(text))
    return list(dict.fromkeys(path.replace("\\ ", " ") for path in found))


class _Collector:
    def __init__(self, cwd: Path, config_dir: Path) -> None:
        self.cwd = cwd
        self.config_dir = config_dir
        self.root = git_root(cwd) or cwd
        home = Path.home()
        # The home folder, by each of its names, when the repository holds it.
        self.home = [path for path in dict.fromkeys((home, home.resolve()))
                     if path.is_relative_to(self.root)]
        # From the working directory up to the repository root.
        self.folders = [cwd]
        while self.folders[-1] != self.root:
            self.folders.append(self.folders[-1].parent)
        self.reader = _Reader()
        self.files: list[dict[str, Any]] = []
        self.skills: list[dict[str, Any]] = []
        self.plugins: list[dict[str, Any]] = []
        self.servers: list[dict[str, Any]] = []
        self.unread: list[dict[str, Any]] = []
        self._seen: set[str] = set()
        self._imports: list[tuple[Path, str, str, Path | None, int]] = []

    def _new(self, path: Path) -> bool:
        """False when *path* is already listed, as the home folder's files can be twice.

        Two links to one file are two names the agent can read, so both count.
        """
        key = os.path.join(os.path.realpath(path.parent), path.name)
        if key in self._seen:
            return False
        self._seen.add(key)
        return True

    def _place(self, path: Path, scope: str) -> dict[str, str]:
        """Return the scope, with the path only for a file in the repository.

        In a repository that holds the home folder, the files below it are the
        user's own, and a path from above it would name the user.
        """
        if scope != "project":
            return {"scope": scope}
        if not path.is_relative_to(self.root) or any(path.is_relative_to(home) for home in self.home):
            return {"scope": "user"}
        return {"scope": scope, "path": path.relative_to(self.root).as_posix()}

    # -- files --------------------------------------------------------------

    def file(self, kind: str, path: Path, scope: str, *, imports: bool = False,
             within: Path | None = None, hops: int = 0, counted: bool = False) -> None:
        """List one file if it exists, and queue what it imports."""
        place = self._place(path, scope)
        try:
            data = self.reader.read(path, counted=counted)
        except _Unread as exc:
            if self._new(path):
                self.files.append({"kind": kind, **place, "digest": None, "reason": str(exc)})
            return
        if data is None or not self._new(path):
            return
        data = _text_bytes(data)
        self.files.append({"kind": kind, **place, "digest": _short(hashlib.sha256(data).hexdigest())})
        if imports and hops < _MAX_IMPORT_HOPS:
            text = data.decode("utf-8", "replace")
            self._imports.extend((path, place["scope"], name, within, hops + 1)
                                 for name in import_paths(text))

    def rules(self, folder: Path, suffix: str, scope: str, *, imports: bool = False) -> None:
        """List each file below *folder* whose name ends in *suffix*."""
        try:
            for name, path in _walk(_Listing(self.reader), folder):
                if name.endswith(suffix):
                    self.file("rules", path, scope, imports=imports, counted=True)
        except _Unread as exc:
            self.unread.append({"kind": "rules", **self._place(folder, scope), "reason": str(exc)})

    def follow_imports(self) -> None:
        """List the imported files, after the files that are read by name.

        *within* is the folder an agent refuses to import from outside of, and
        None when it has no such rule. An import has the scope of the file that
        names it. A project's file can name any file of the user's, such as
        ~/.netrc, and a digest can confirm a guess of a short one. So what it
        names outside the repository and the agent's own folder is not read.
        """
        outside: dict[Path, str] = {}
        while self._imports:
            source, scope, name, within, hops = self._imports.pop(0)
            try:
                if within is None:
                    target = Path(os.path.abspath(source.parent / Path(name).expanduser()))
                elif name.startswith(("/", "~")):
                    continue
                else:
                    target = Path(os.path.abspath(source.parent / name))
                    Path(os.path.realpath(target)).relative_to(os.path.realpath(within))
                # "@name" in running text is a mention, not an import.
                if not os.path.isfile(target):
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            if scope == "project" and not self._project_can_import(target):
                outside[target] = scope
            else:
                self.file("import", target, scope, imports=True, within=within, hops=hops)
        # Last, since a file of the user's own can import the same file.
        for target, scope in outside.items():
            if self._new(target):
                self.files.append({"kind": "import", **self._place(target, scope), "digest": None,
                                   "reason": "outside_repository"})

    def _project_can_import(self, target: Path) -> bool:
        real = Path(os.path.realpath(target))  # a link in the repository can lead out of it
        return any(real.is_relative_to(os.path.realpath(folder)) for folder in (self.root, self.config_dir))

    # -- skills and plugins -------------------------------------------------

    def skill_folder(self, folder: Path, scope: str, depth: int = 1) -> None:
        """List each skill in a folder of skills."""
        try:
            self._skills(_Listing(self.reader), folder, scope, depth)
        except _Unread as exc:
            self.unread.append({"kind": "skills", **self._place(folder, scope), "reason": str(exc)})

    def _skills(self, listing: _Listing, folder: Path, scope: str, depth: int) -> None:
        for name in listing.names(folder):
            path = folder / name
            if name.startswith(".") or not os.path.isdir(path):
                continue
            if os.path.isfile(path / "SKILL.md"):
                if self._new(path):
                    self.skills.append({"name": name, "scope": scope, **self._folder(path)})
            elif depth > 1:
                self._skills(listing, path, scope, depth - 1)

    def _folder(self, path: Path, skip: Collection[str] = ()) -> dict[str, Any]:
        try:
            return {"digest": self.reader.folder_digest(path, skip)}
        except _Unread as exc:
            return {"digest": None, "reason": str(exc)}

    def plugin(self, name: str, scope: str, folder: Path | None, version: object = None) -> None:
        """List an enabled plugin and the MCP servers it declares."""
        manifest: dict = {}
        found: dict[str, Any] = {"digest": None, "reason": "not_installed"}
        if folder is not None and os.path.isdir(folder):
            found = self._folder(folder, _PLUGIN_MARKERS)
            for relative in ("plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json",
                             ".plugin/plugin.json"):
                data = self.config(folder / relative, "plugin", "plugin")
                if data:
                    manifest = data
                    break
            for relative in (".mcp.json", "mcp.json"):
                self.mcp_servers(self.config(folder / relative, "mcp", "plugin"), "plugin")
            declared = manifest.get("mcpServers")
            if isinstance(declared, str) and Path(declared).name not in (".mcp.json", "mcp.json"):
                self.mcp_servers(self.config(folder / declared, "mcp", "plugin"), "plugin")
            self.mcp_servers(manifest, "plugin")
        if not isinstance(version, str) or version == UNKNOWN:
            version = manifest.get("version")
        text = version if isinstance(version, str) and _PLUGIN_VERSION.fullmatch(version) else UNKNOWN
        self.plugins.append({"name": name, "scope": scope, "version": _short_hex(text), **found})

    # -- settings -----------------------------------------------------------

    def config(self, path: Path, kind: str, scope: str) -> dict:
        """Return a JSON or TOML settings file's content, {} when there is none."""
        try:
            data = self.reader.read(path, _MAX_CONFIG_BYTES)
            if data is None:
                return {}
            value = _parse(path, data)
        except _Unread as exc:
            place = {"scope": scope} if scope == "plugin" else self._place(path, scope)
            self.unread.append({"kind": kind, **place, "reason": str(exc)})
            return {}
        return value

    def mcp_servers(self, config: Mapping[str, Any], scope: str, key: str = "mcpServers") -> None:
        servers = config.get(key)
        if not isinstance(servers, dict):
            return
        for name, server in servers.items():
            if isinstance(server, dict) and server.get("enabled") is not False:
                self.servers.append(mcp_server(str(name), scope, server))


def _glob(folder: Path, pattern: str) -> list[Path]:
    try:
        return sorted(path for path in folder.glob(pattern) if not path.is_dir())
    except (OSError, ValueError):
        return []


def _parse(path: Path, data: bytes) -> dict:
    try:
        text = data.decode("utf-8-sig")
        if path.suffix == ".toml":
            try:
                import tomllib
            except ModuleNotFoundError:
                raise _Unread("needs_python_3.11") from None
            value: object = tomllib.loads(text)
        else:
            try:
                value = json.loads(text)
            except ValueError:
                # Copilot CLI allows whole-line // comments.
                lines = [line for line in text.splitlines() if not line.lstrip().startswith("//")]
                value = json.loads("\n".join(lines))
    except (ValueError, RecursionError):
        raise _Unread("invalid") from None
    if not isinstance(value, dict):
        raise _Unread("invalid")
    return value


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _claude(found: _Collector) -> None:
    user, managed = found.config_dir, claude_managed_settings_dir()
    found.file("instructions", managed / "CLAUDE.md", "managed", imports=True)
    found.file("instructions", user / "CLAUDE.md", "user", imports=True)
    found.rules(user / "rules", ".md", "user", imports=True)
    # Claude Code also reads the folders above the repository, up to the root.
    for folder in (found.cwd, *found.cwd.parents):
        if folder == Path(folder.anchor) and folder != found.cwd:
            break
        for name in ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude/AGENTS.md"):
            found.file("instructions", folder / name, "project", imports=True)
        found.rules(folder / ".claude" / "rules", ".md", "project", imports=True)
    found.follow_imports()

    found.skill_folder(managed / ".claude" / "skills", "managed")
    found.skill_folder(user / "skills", "user")
    for folder in found.folders:
        found.skill_folder(folder / ".claude" / "skills", "project")

    enabled: dict[str, tuple[object, str]] = {}
    sources = [(user / "settings.json", "user")]
    for folder in reversed(found.folders):
        sources += [(folder / ".claude" / name, "project")
                    for name in ("settings.json", "settings.local.json")]
    sources.append((managed / "managed-settings.json", "managed"))
    sources += [(path, "managed") for path in _glob(managed / "managed-settings.d", "*.json")]
    for path, scope in sources:
        for name, value in _dict(found.config(path, "settings", scope).get("enabledPlugins")).items():
            enabled[str(name)] = (value, scope)
    active = {name: scope for name, (value, scope) in enabled.items() if value is not False}
    if active:
        cache = os.environ.get("CLAUDE_CODE_PLUGIN_CACHE_DIR")
        plugins = Path(cache).expanduser() if cache else user / "plugins"
        installed = _dict(found.config(plugins / "installed_plugins.json", "plugins", "user").get("plugins"))
        for name, scope in active.items():
            install = _claude_install(installed.get(name), found.folders)
            path = install.get("installPath")
            found.plugin(name, scope, Path(path) if isinstance(path, str) else None, install.get("version"))

    found.mcp_servers(found.config(managed / "managed-mcp.json", "mcp", "managed"), "managed")
    home = Path.home() if os.environ.get("CLAUDE_CONFIG_DIR") is None else user
    state = found.config(home / ".claude.json", "mcp", "user")
    found.mcp_servers(state, "user")
    projects = _dict(state.get("projects"))
    for folder in found.folders:
        for key in dict.fromkeys((str(folder), folder.as_posix())):
            found.mcp_servers(_dict(projects.get(key)), "user")
        found.mcp_servers(found.config(folder / ".mcp.json", "mcp", "project"), "project")


def _claude_install(installs: object, folders: Iterable[Path]) -> dict:
    """Return the install that counts here: this project's, else the user's."""
    items = [item for item in installs if isinstance(item, dict)] if isinstance(installs, list) else []
    paths = {os.path.realpath(folder) for folder in folders}
    for item in items:
        project = item.get("projectPath")
        if isinstance(project, str) and os.path.realpath(project) in paths:
            return item
    return next((item for item in items if not item.get("projectPath")), {})


def _codex(found: _Collector) -> None:
    user, managed = found.config_dir, Path("/etc/codex")
    configs = [(found.config(managed / "config.toml", "config", "managed"), "managed"),
               (found.config(user / "config.toml", "config", "user"), "user")]
    for folder in reversed(found.folders):
        if folder / ".codex" != user:
            configs.append((found.config(folder / ".codex" / "config.toml", "config", "project"), "project"))

    names = ["AGENTS.override.md", "AGENTS.md"]
    plugins: dict[str, tuple[object, str]] = {}
    for config, scope in configs:
        fallback = config.get("project_doc_fallback_filenames")
        if isinstance(fallback, list):
            names[2:] = [name for name in fallback if isinstance(name, str) and name]
        for name, value in _dict(config.get("plugins")).items():
            if isinstance(value, dict):
                plugins[name] = (value.get("enabled", True), scope)
        found.mcp_servers(config, scope, "mcp_servers")

    for name in names[:2]:
        found.file("instructions", user / name, "user")
    for folder in found.folders:
        for name in names:
            found.file("instructions", folder / name, "project")

    # $CODEX_HOME/skills/.system is part of the Codex version.
    found.skill_folder(managed / "skills", "managed", _CODEX_SKILL_DEPTH)
    found.skill_folder(user / "skills", "user", _CODEX_SKILL_DEPTH)
    found.skill_folder(Path.home() / ".agents" / "skills", "user", _CODEX_SKILL_DEPTH)
    for folder in found.folders:
        found.skill_folder(folder / ".agents" / "skills", "project", _CODEX_SKILL_DEPTH)

    if any(value is not False for value, _ in plugins.values()):
        from .setup_verify import _codex_active_plugin_dir

        for name, (value, scope) in plugins.items():
            if value is not False:
                plugin, _, marketplace = name.rpartition("@")
                usable = all(re.fullmatch(r"[\w.-]+", part) and part.strip(".") for part in (plugin, marketplace))
                path = _codex_active_plugin_dir(user / "plugins" / "cache" / marketplace / plugin) if usable else None
                version = path.name if path is not None and path.name != "local" else None
                found.plugin(name, scope, path, version)


def _copilot(found: _Collector) -> None:
    user = found.config_dir
    found.file("instructions", user / "copilot-instructions.md", "user", imports=True, within=user)
    found.rules(user / "instructions", ".instructions.md", "user")
    for value in os.environ.get("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", "").split(","):
        if value.strip():
            extra = Path(os.path.abspath(Path(value.strip()).expanduser()))
            found.file("instructions", extra / "AGENTS.md", "project", imports=True, within=extra)
            found.rules(extra / ".github" / "instructions", ".instructions.md", "project")
            for path in _glob(extra, "*.instructions.md"):
                found.file("rules", path, "project")
    for folder in found.folders:
        for name in (".github/copilot-instructions.md", "AGENTS.md", "CLAUDE.md", ".claude/CLAUDE.md"):
            found.file("instructions", folder / name, "project", imports=True, within=found.root)
        found.file("instructions", folder / "GEMINI.md", "project")
    for folder in dict.fromkeys((found.cwd, found.root)):
        found.rules(folder / ".github" / "instructions", ".instructions.md", "project")
    found.follow_imports()

    for path in (user / "skills", Path.home() / ".agents" / "skills"):
        found.skill_folder(path, "user")
    for folder in found.folders:
        for name in (".github/skills", ".claude/skills", ".agents/skills"):
            found.skill_folder(folder / name, "project")

    installed = [path for path in _folders(user / "installed-plugins") for path in _folders(path)]
    if installed:
        from .setup_verify import copilot_disabled_plugins

        disabled, disabled_paths = copilot_disabled_plugins(
            found.config(user / "settings.json", "settings", "user"),
            found.config(user / "config.json", "config", "user"),
        )
        for path in installed:
            name = f"{path.name}@{path.parent.name}"
            if name not in disabled and os.path.normpath(path) not in disabled_paths:
                found.plugin(name, "user", path)

    found.mcp_servers(found.config(user / "mcp-config.json", "mcp", "user"), "user")
    for folder in found.folders:
        for name in (".mcp.json", ".github/mcp.json"):
            found.mcp_servers(found.config(folder / name, "mcp", "project"), "project")


def _folders(path: Path) -> list[Path]:
    try:
        return sorted(child for child in path.iterdir() if child.is_dir())
    except OSError:
        return []


def _copilot_config_dir() -> Path:
    from .transcript_import import default_copilot_dir

    return Path(default_copilot_dir()).expanduser()


# Each agent's own folder, and what lists its setup.
_COLLECT = {
    "claude": (claude_config_dir, _claude),
    "codex": (codex_config_dir, _codex),
    "copilot": (_copilot_config_dir, _copilot),
}


def _sorted(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # An order of its own, so that the digest does not depend on folder order.
    return sorted(entries, key=lambda entry: (
        entry.get("name") or entry.get("path") or "", json.dumps(entry, sort_keys=True)))


def config_inventory(
    provider: str,
    payload: Mapping[str, Any],
    cwd: str | None,
    hook_files: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any] | None:
    """Return the ``config_inventory`` value of a ``session_start`` event.

    *hook_files* is the event's ``hook_config``, whose digests are listed here
    too, so that a changed hook changes the digest of the whole. None for an
    agent whose setup is not recorded.
    """
    if provider not in _COLLECT:
        return None
    config_dir, collect = _COLLECT[provider]
    found = _Collector(Path(cwd or os.getcwd()).resolve(), config_dir())
    collect(found)
    for item in hook_files:
        path = str(item["path"])
        # hook_config names the user's own files "~/..." or "user config: ...".
        user = path.startswith(("~/", "user config: "))
        place = {"scope": "user"} if user else found._place(found.root / path, "project")
        found.files.append({"kind": "hooks", **place, "digest": item["digest"]})

    version, reason = agent_version(provider, payload)
    inventory: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "agent": _AGENTS[provider],
        "agent_version": version,
        **({"agent_version_reason": reason} if reason else {}),
        "files": _sorted(found.files),
        "skills": _sorted(found.skills),
        "plugins": _sorted(found.plugins),
        "mcp_servers": _sorted(found.servers),
    }
    if found.unread:
        inventory["unread"] = _sorted(found.unread)
    inventory["complete"] = not found.unread and all(
        entry["digest"] for entry in (*found.files, *found.skills, *found.plugins)
    )
    text = json.dumps(inventory, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    return {**inventory, "digest": _short(digest)}
