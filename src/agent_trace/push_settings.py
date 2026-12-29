"""Private local push settings, safe to read on hooks without loading the HTTP client."""

from __future__ import annotations

import errno
import json
import os
import stat
from pathlib import Path

from .inert import inert

PUSH_FILE_NAME = "push.json"


class LoginError(Exception):
    """A problem that stops login or logout. Its text never holds the key."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def push_file() -> Path:
    """Return ``~/.agent-strace/push.json``, read from HOME on every call."""
    return Path.home() / ".agent-strace" / PUSH_FILE_NAME


class _UnreadablePushFile(Exception):
    """push.json exists but is not a readable JSON object."""


def read_push_file(path: Path) -> dict | None:
    """Return the saved settings, or None when there is no push.json.

    Raises LoginError when push.json is a symlink or not a regular file,
    such as a FIFO or a directory, and _UnreadablePushFile when it is not a
    JSON object, including JSON nested too deep to parse.
    """
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    except OSError:
        raise _UnreadablePushFile() from None
    if stat.S_ISLNK(mode):
        raise LoginError(f"refusing to read a symlinked {inert(path)}")
    if not stat.S_ISREG(mode):
        raise LoginError(f"refusing to read {inert(path)}: not a regular file")
    # O_NONBLOCK, so a FIFO put there since the lstat does not block the
    # open; the fstat below then refuses it.
    flags = (
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LoginError(f"refusing to read a symlinked {inert(path)}") from None
        raise _UnreadablePushFile() from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LoginError(f"refusing to read {inert(path)}: not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read()
    except OSError:
        raise _UnreadablePushFile() from None
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _UnreadablePushFile() from None
    if not isinstance(data, dict):
        raise _UnreadablePushFile()
    return data
