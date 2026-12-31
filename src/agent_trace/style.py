"""Colour for agent-strace's human output on a terminal.

Colour goes to a stream only when it is a terminal. ``NO_COLOR`` set to any
non-empty value turns it off, and so does ``TERM=dumb``; both win over
everything else. ``FORCE_COLOR`` set to a non-empty value other than ``0``
or ``false`` turns it on even when the stream is not a terminal.

On Windows a terminal gets colour only once virtual terminal processing is
on for its console. :func:`style_for` turns it on through kernel32 and gives
no colour when that fails.

With colour off every helper returns its text unchanged, so output to a
pipe or a file is byte for byte what it was without this module. Nothing
here raises.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Iterable

_RESET = "\033[0m"
_CODES = {
    "bold": "1",
    "dim": "2",
    "underline": "4",
    "red": "31",
    "green": "32",
    "yellow": "33",
    "blue": "34",
    "magenta": "35",
    "cyan": "36",
    "gray": "90",
}

# 256-colour codes for the banner, from teal through blue and violet to pink.
GRADIENT = (43, 44, 45, 39, 33, 63, 99, 135, 171, 207, 206, 205)

_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
# Console handles already switched to virtual terminal processing.
_windows_vt: dict[int, bool] = {}


def _forced() -> bool:
    value = os.environ.get("FORCE_COLOR", "").strip().lower()
    return bool(value) and value not in {"0", "false"}


def _is_tty(stream: Any) -> bool:
    try:
        return stream is not None and stream.isatty() is True
    except Exception:
        return False


def _enable_windows_vt(stream: Any) -> bool:
    """Turn on virtual terminal processing for *stream*'s console.

    Returns whether escape sequences will show as colour. Never raises.
    """
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        handle = msvcrt.get_osfhandle(stream.fileno())
        if handle in _windows_vt:
            return _windows_vt[handle]
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        mode = wintypes.DWORD()
        enabled = False
        if kernel32.GetConsoleMode(wintypes.HANDLE(handle), ctypes.byref(mode)):
            if mode.value & _ENABLE_VIRTUAL_TERMINAL_PROCESSING:
                enabled = True
            else:
                enabled = bool(kernel32.SetConsoleMode(
                    wintypes.HANDLE(handle),
                    mode.value | _ENABLE_VIRTUAL_TERMINAL_PROCESSING,
                ))
        _windows_vt[handle] = enabled
        return enabled
    except Exception:
        return False


def colour_enabled(stream: Any) -> bool:
    """Return whether text written to *stream* may carry colour."""
    try:
        if os.environ.get("NO_COLOR", ""):
            return False
        if os.environ.get("TERM", "") == "dumb":
            return False
        if _forced():
            return True
        if not _is_tty(stream):
            return False
        if os.name == "nt":
            return _enable_windows_vt(stream)
        return True
    except Exception:
        return False


class Style:
    """Colour helpers for one stream. Disabled, each returns its text as given."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    def paint(self, text: str, *names: str) -> str:
        """Return *text* in the named styles, such as ``paint(t, "bold", "red")``."""
        if not self.enabled or not text or not names:
            return text
        codes = ";".join(_CODES[name] for name in names)
        return f"\033[{codes}m{text}{_RESET}"

    def bold(self, text: str) -> str:
        return self.paint(text, "bold")

    def dim(self, text: str) -> str:
        return self.paint(text, "dim")

    def underline(self, text: str) -> str:
        return self.paint(text, "underline")

    def red(self, text: str) -> str:
        return self.paint(text, "red")

    def green(self, text: str) -> str:
        return self.paint(text, "green")

    def yellow(self, text: str) -> str:
        return self.paint(text, "yellow")

    def blue(self, text: str) -> str:
        return self.paint(text, "blue")

    def magenta(self, text: str) -> str:
        return self.paint(text, "magenta")

    def cyan(self, text: str) -> str:
        return self.paint(text, "cyan")

    def gray(self, text: str) -> str:
        return self.paint(text, "gray")

    def gradient(self, lines: Iterable[str], colours: tuple[int, ...] = GRADIENT) -> list[str]:
        """Colour *lines* with a diagonal gradient of 256-colour *colours*.

        Returns the lines unchanged when colour is off. Spaces get no code
        of their own, so trailing spaces stay plain.
        """
        lines = list(lines)
        if not self.enabled or not lines or not colours:
            return lines
        width = max((len(line) for line in lines), default=0)
        span = max(1, width + 2 * (len(lines) - 1))
        coloured = []
        for row, line in enumerate(lines):
            parts: list[str] = []
            current = None
            for column, char in enumerate(line):
                if char != " ":
                    code = colours[min(len(colours) - 1, (column + 2 * row) * len(colours) // span)]
                    if code != current:
                        parts.append(f"\033[1;38;5;{code}m")
                        current = code
                parts.append(char)
            if current is not None:
                parts.append(_RESET)
            coloured.append("".join(parts))
        return coloured


PLAIN = Style(False)


def style_for(stream: Any = None) -> Style:
    """Return the :class:`Style` for *stream*, stdout when None."""
    return Style(colour_enabled(sys.stdout if stream is None else stream))


def pad(text: str, width: int, styled: str) -> str:
    """Return *styled*, the styled form of *text*, padded to *width* columns.

    ``f"{styled:<13}"`` would count the escape codes as columns.
    """
    return styled + " " * max(0, width - len(text))
