"""How much of a tool result a hook keeps, from the project config file.

The ``capture`` section of ``.agent-strace.yaml`` (or ``.agent-strace.yml``
or ``.agent-strace.json``) in the agent's working directory sets the limits::

    capture:
      tool_output_chars: 1000   # a tool result
      tool_error_chars: 500     # a failed tool call

Hooks read the file for each tool result, so the reader is small and never
raises. A missing, unreadable or unparsable file, or a value that is not a
whole number, leaves the default. A whole number outside ``MIN_CHARS`` to
``MAX_CHARS`` is moved to the nearest bound, so an edit to the file cannot
leave too little of the output for a reviewer to read. Each problem is
returned as a line for the hook to print.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_FILES = (".agent-strace.yaml", ".agent-strace.yml", ".agent-strace.json")
TOOL_OUTPUT_CHARS = 1000
TOOL_ERROR_CHARS = 500
MIN_CHARS = 200
MAX_CHARS = 100_000
_MAX_CONFIG_BYTES = 1 << 20

# A section name at the top level, plain or quoted, with an optional comment.
_SECTION = re.compile(r"""(?P<quote>["']?)(?P<name>\w+)(?P=quote)[ \t]*:(?:[ \t]+#.*)?""")
# The key of a "key: value" line in the section, plain or quoted.
_KEY = re.compile(r"""(?P<quote>["']?)(?P<key>[A-Za-z_][A-Za-z0-9_-]*)(?P=quote)[ \t]*:""")
# The space or tab just before the "#" of a comment.
_COMMENT = re.compile(r"[ \t]#")
_YAML_NULLS = ("", "~", "null", "Null", "NULL")
# Where YAML ends a line: CRLF, CR or LF.
_LINE_END = re.compile(r"\r\n|\r|\n")
# The other characters str.splitlines() ends a line at. YAML does not allow
# the C0 controls (U+000B, U+000C, U+001C to U+001E) anywhere in a file. YAML
# 1.1 readers, such as PyYAML, end a line at NEL, U+2028 and U+2029, and YAML
# 1.2 readers read them as text.
_OTHER_LINE_BREAKS = re.compile(
    "[" + "".join(map(chr, (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029))) + "]"
)


@dataclass(frozen=True)
class ToolOutputLimits:
    """The most characters a hook stores of a tool result and of a failure."""

    result: int = TOOL_OUTPUT_CHARS
    error: int = TOOL_ERROR_CHARS
    problems: tuple[str, ...] = field(default=(), compare=False)


def load_tool_output_limits(root: str | Path) -> ToolOutputLimits:
    """Return the limits set in the first config file found in *root*."""
    config = read_config(root)
    if config is None:
        return ToolOutputLimits()
    name, text, is_json = config
    section = json_section(text, "capture") if is_json else _yaml_section(text)
    return _limits(section, name)


def read_config(root: str | Path) -> tuple[str, str, bool] | None:
    """Return the first config file found in *root*: name, text, whether it is JSON.

    None when there is no file, or it is unreadable, too large or not UTF-8.
    """
    for name in CONFIG_FILES:
        path = Path(root) / name
        try:
            if not path.is_file():
                continue
            with path.open("rb") as handle:
                raw = handle.read(_MAX_CONFIG_BYTES + 1)
        except (OSError, ValueError):
            return None
        if len(raw) > _MAX_CONFIG_BYTES:
            return None
        try:
            text = raw.decode("utf-8").removeprefix("\ufeff")
        except UnicodeDecodeError:
            return None
        return name, text, name.endswith(".json") or text.lstrip()[:1] == "{"
    return None


def json_section(text: str, name: str) -> dict[str, Any]:
    """Return the object under the top-level key *name*, or {}."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    section = data.get(name) if isinstance(data, dict) else None
    return section if isinstance(section, dict) else {}


# Turns on identifier masking, like the ``masking`` section. See identifiers.py,
# which hooks load only when one of the two asks for it.
MASK_ENV = "AGENT_STRACE_MASK_PII"


class MaskingError(Exception):
    """Identifiers could not be masked. ``code`` is one of the ``ERROR_`` words."""

    def __init__(self, code: str, problem: str) -> None:
        super().__init__(problem)
        self.code = code


def masking_env() -> bool:
    """Whether the environment turns on identifier masking. A value it does not know does."""
    return os.environ.get(MASK_ENV, "").strip().lower() not in ("", "0", "false", "no", "off")


def masking_root(root: str | Path) -> Path | None:
    """Return the nearest folder whose config file may turn on identifier masking, or None.

    It is *root* or, in a git repository, a folder above it up to the top of the
    repository, as an agent can work in a folder below the config file.
    """
    try:
        start = Path(root).absolute()
    except OSError:
        # The folder that the hook runs in is gone.
        return None
    found = None
    for folder in (start, *start.parents):
        if found is None and _names_masking(folder):
            found = folder
        if os.path.exists(folder / ".git"):
            return found
    return start if found == start else None


def _names_masking(folder: Path) -> bool:
    """Whether a config file in *folder* has the word masking or cannot be read."""
    for name in CONFIG_FILES:
        path = folder / name
        if not os.path.isfile(path):
            continue
        try:
            # UTF-16 has a NUL byte beside each of these letters.
            if b"masking" in path.read_bytes().replace(b"\0", b""):
                return True
        except OSError:
            return True
    return False


class LineBreakError(ValueError):
    """A config line holds a character that YAML readers refuse or read as a line end."""

    def __init__(self, number: int, char: str) -> None:
        self.number = number
        code = f"U+{ord(char):04X}"
        if ord(char) < 0x20:
            self.reason = f"remove the {code} character; YAML does not allow it"
        else:
            self.reason = (
                f"remove the {code} character; YAML 1.1 ends a line at it and YAML 1.2 does not"
            )
        super().__init__(f"line {number}: {self.reason}")


def config_lines(text: str) -> list[str]:
    """Split *text* into lines where YAML ends one: at CRLF, CR or LF only.

    A byte order mark at the start of *text*, which editors such as Notepad
    write, is dropped, as YAML readers drop it, so the first key reads as
    itself. One anywhere else stays as text. Unlike str.splitlines(), the
    other characters that it ends a line at stay in the line as text, and a
    file that ends with a line end gives a last empty line.
    """
    return _LINE_END.split(text.removeprefix("\ufeff"))


def strict_config_lines(text: str) -> list[str]:
    """Split *text* like config_lines, refusing the other line-breaking characters.

    Raises LineBreakError for the first line that holds U+000B, U+000C,
    U+001C to U+001E, NEL, U+2028 or U+2029. The message names the line and
    the character, never the text.
    """
    lines = config_lines(text)
    for number, line in enumerate(lines, 1):
        found = _OTHER_LINE_BREAKS.search(line)
        if found:
            raise LineBreakError(number, found[0])
    return lines


def yaml_section_lines(text: str, name: str) -> Iterator[tuple[str, str]]:
    """Yield the indent and the rest of each line in the top-level block *name*.

    Blank lines and lines that are only a comment are left out.
    """
    inside = False
    for raw_line in config_lines(text):
        line = raw_line.rstrip(" \t")
        body = line.lstrip(" \t")
        if not body or body.startswith("#"):
            continue
        indent = line[: len(line) - len(body)]
        if not indent:
            match = _SECTION.fullmatch(body)
            inside = match is not None and match.group("name") == name
        elif inside:
            yield indent, body


def _yaml_section(text: str) -> dict[str, Any]:
    """Return the ``key: value`` lines of the top-level ``capture`` block.

    Values stay text. Lines indented deeper than the first one in the block
    belong to a nested value and are skipped.
    """
    section: dict[str, Any] = {}
    lead: str | None = None
    for indent, body in yaml_section_lines(text, "capture"):
        if lead is None:
            lead = indent
        if indent != lead:
            continue
        pair = yaml_pair(body)
        if pair is not None:
            section[pair[0]] = _without_comment(pair[1])
    return section


def yaml_pair(body: str) -> tuple[str, str] | None:
    """Return the key of a ``key: value`` line and the text after it, or None.

    The text can end with a " #" comment.
    """
    key = _KEY.match(body)
    if key is None:
        return None
    rest = body[key.end():]
    value = rest.lstrip(" \t")
    if rest and len(value) == len(rest):
        return None
    return key.group("key"), value


def _without_comment(value: str) -> str:
    """Return *value* up to a " #" comment.

    It is cut with string steps, not a lazy regex, so a long line takes time in
    proportion to its length.
    """
    comment = _COMMENT.search(value)
    return value if comment is None else value[: comment.start()].rstrip(" \t")


def _limits(section: dict[str, Any], name: str) -> ToolOutputLimits:
    problems: list[str] = []
    result = _chars(section, "tool_output_chars", TOOL_OUTPUT_CHARS, name, problems)
    error = _chars(section, "tool_error_chars", TOOL_ERROR_CHARS, name, problems)
    return ToolOutputLimits(result, error, tuple(problems))


def _chars(
    section: dict[str, Any], key: str, default: int, name: str, problems: list[str],
) -> int:
    value = section.get(key)
    if value is None or value in _YAML_NULLS:
        return default
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value, re.ASCII):
        # A number this long is far above the limit; int() refuses very long ones.
        number = int(value) if len(value) <= 9 else MAX_CHARS + 1
    elif isinstance(value, int) and not isinstance(value, bool):
        number = value
    else:
        problems.append(
            f"capture.{key} in {name} is not a whole number; using {default}"
        )
        return default
    kept = min(max(number, MIN_CHARS), MAX_CHARS)
    if kept != number:
        problems.append(
            f"capture.{key} in {name} must be from {MIN_CHARS} to {MAX_CHARS}; using {kept}"
        )
    return kept
