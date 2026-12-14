"""What an agent says a command is for, and the goal it states for a session.

Claude Code (``Bash``), Copilot CLI (``bash``) and Gemini CLI
(``run_shell_command``) give a shell call a ``description``. Entire records a
session goal when the agent runs ``echo "Entire-Session-Intent: <goal>"``.
Both are the agent's own words. They can make a finding more careful, but a
command never counts as a test run because the agent called it one.

The text is untrusted. It is shown only in local output, and only when it is
short plain text (see :func:`display_text`).
"""

from __future__ import annotations

import posixpath
import re
from typing import Any, Sequence

from .external_evidence import printable_value
from .models import EventType, TraceEvent
from .session_paths import is_shell_call

INTENT_PREFIX = "Entire-Session-Intent:"
# Entire's own cap on a session intent.
MAX_INTENT_CHARS = 200
DISPLAY_CHARS = 100

_TEST_WORD_RE = re.compile(r"\b(?:test|tests|spec|specs)\b", re.IGNORECASE)
_SPACE_OR_CONTROL_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]+")
# Outside quotes, any of these makes the command more than one plain echo.
_SHELL_SPECIAL = frozenset(";&|<>()\n$`*?[{}~#^=\\")
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})


def _arguments(event: TraceEvent) -> dict[str, Any]:
    data = event.data if isinstance(event.data, dict) else {}
    args = data.get("arguments")
    if not isinstance(args, dict):
        args = data.get("tool_input")
    return args if isinstance(args, dict) else {}


def _raw_command(event: TraceEvent) -> object:
    data = event.data if isinstance(event.data, dict) else {}
    args = _arguments(event)
    return args.get("command") or args.get("cmd") or data.get("command") or ""


def _shell_call(event: TraceEvent) -> bool:
    return isinstance(event.data, dict) and is_shell_call(event)


# ---------------------------------------------------------------------------
# Command descriptions
# ---------------------------------------------------------------------------

def raw_description(event: TraceEvent) -> str:
    """Return a shell call's ``description`` with whitespace collapsed, or "".

    Never show this value: it is matched against, not displayed.
    """
    if not _shell_call(event):
        return ""
    value = _arguments(event).get("description")
    return " ".join(value.split()) if isinstance(value, str) else ""


def display_text(text: str) -> str:
    """Return agent-stated *text* as it may be shown, or "".

    Whitespace is collapsed and text over 100 characters is cut with "...".
    Then text that is not short plain text (see ``printable_value``) is not
    shown at all.
    """
    text = " ".join(text.split())
    if len(text) > DISPLAY_CHARS:
        text = text[:DISPLAY_CHARS - 3].rstrip() + "..."
    return printable_value(text) if text else ""


def stated_purpose(event: TraceEvent) -> str:
    """Return the description of a shell call as it may be shown, or ""."""
    return display_text(raw_description(event))


def describes_test(event: TraceEvent) -> bool:
    """True when a shell call's description has the word test, tests, spec or specs."""
    return bool(_TEST_WORD_RE.search(raw_description(event)))


# ---------------------------------------------------------------------------
# Entire session intent
# ---------------------------------------------------------------------------

def normalise_intent(text: str) -> str:
    """Collapse whitespace and control characters, then cut to 200 characters."""
    words = [word for word in _SPACE_OR_CONTROL_RE.split(text) if word]
    return " ".join(words)[:MAX_INTENT_CHARS].strip()


def _plain_words(command: str) -> list[str] | None:
    """Split *command* into words, or None when it uses any shell feature.

    A port of Entire's ``splitPlainShellWords``: only plain words, or whole
    words in single or double quotes, with no expansion inside them.
    """
    text = command.strip()
    words: list[str] = []
    word: list[str] = []
    started = quoted = False
    index = 0
    while index < len(text):
        char = text[index]
        if char in " \t":
            if started:
                words.append("".join(word))
                word, started, quoted = [], False, False
            index += 1
            continue
        if quoted:
            # A word is one piece: nothing may follow a closing quote.
            return None
        if char == "'":
            end = text.find("'", index + 1)
            if started or end < 0:
                return None
            word.append(text[index + 1:end])
            started = quoted = True
            index = end + 1
            continue
        if char == '"':
            if started:
                return None
            end = index + 1
            while end < len(text) and text[end] != '"':
                if text[end] in "$`\\":
                    return None
                end += 1
            if end >= len(text):
                return None
            word.append(text[index + 1:end])
            started = quoted = True
            index = end + 1
            continue
        if char in _SHELL_SPECIAL:
            return None
        word.append(char)
        started = True
        index += 1
    if started:
        words.append("".join(word))
    return words


def _intent_from_words(words: Sequence[str]) -> str:
    if len(words) < 2 or words[0] != "echo":
        return ""
    text = " ".join(words[1:])
    if not text.startswith(INTENT_PREFIX) or "\\" in text:
        return ""
    return normalise_intent(text[len(INTENT_PREFIX):])


def intent_from_command(command: str) -> str:
    """Return the goal in a standalone ``echo "Entire-Session-Intent: ..."``, or ""."""
    words = _plain_words(command)
    return _intent_from_words(words) if words else ""


def intent_from_argv(argv: Sequence[str]) -> str:
    """Return the goal in an argv list: ``bash -c '<echo>'`` or ``echo ...``."""
    if not argv:
        return ""
    if len(argv) == 3 and posixpath.basename(argv[0]) in _SHELLS and argv[1] in ("-c", "-lc"):
        return intent_from_command(argv[2])
    return _intent_from_words(argv)


def command_intent(event: TraceEvent) -> str:
    """Return the goal a shell call states with the Entire marker echo, or ""."""
    if not _shell_call(event):
        return ""
    command = _raw_command(event)
    if isinstance(command, str):
        return intent_from_command(command)
    if isinstance(command, list) and all(isinstance(part, str) for part in command):
        return intent_from_argv(command)
    return ""


def is_intent_marker(event: TraceEvent) -> bool:
    """True when a tool call only states the session goal for Entire."""
    return bool(command_intent(event))


def session_goal(events: Sequence[TraceEvent]) -> str:
    """Return the latest goal the agent stated for the session, as it may be shown, or "".

    An Entire import keeps the goal on its session_start event. A session
    captured by hooks has only the marker echo.
    """
    marked = ""
    for event in events:
        if event.event_type == EventType.SESSION_START and isinstance(event.data, dict):
            intent = event.data.get("session_intent")
            if isinstance(intent, str) and intent.strip():
                return display_text(intent)
        elif event.event_type == EventType.TOOL_CALL:
            marked = command_intent(event) or marked
    return display_text(marked)
