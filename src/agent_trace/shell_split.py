"""Split recorded shell command text into words and separators.

Agents often run multi-line scripts: several commands on separate lines,
heredocs that write files, and comments. A shell treats a newline as a
command separator and never runs a heredoc body as a command, so neither does
this tokenizer:

- ``\\`` followed by a newline joins the two lines, except inside single
  quotes, ``$'...'``, and comments;
- ``$'...'`` (ANSI-C quoting) is decoded into one word;
- heredoc bodies (``<<EOF``, ``<<'EOF'``, ``<<"EOF"``, ``<<-EOF``) are dropped,
  up to and including the terminator line; ``<<-`` ignores leading tabs only;
- ``# ...`` comments are dropped up to the newline, which is kept; a
  trailing ``\\`` inside a comment does not join the next line;
- a newline is returned as a separator token, like ``;``.

This is a best-effort reading for classification, not a shell parser.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections import deque
from typing import NamedTuple

PUNCTUATION = ";&|()<>\n"

_WORD_BOUNDARY = frozenset(" \t\r\n;&|()<>")

# Marks a word that is only an fd number written directly before ``<`` or ``>``
# (``2>``), so it is not read as a file operand. Removed before tokens leave
# this module.
_FD_MARK = "\ue000"

_ANSI_C_ESCAPES = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
    "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}


def _quoted_step(text: str, i: int, quote: str, end: int) -> tuple[int, str]:
    """Advance past one character inside ``'...'``, ``"..."`` or ``$'...'``."""
    if text[i] == "\\" and quote != "'" and i + 1 < end:
        return i + 2, quote
    if text[i] == quote[-1]:
        return i + 1, ""
    return i + 1, quote


def _ansi_c_end(text: str, start: int) -> int | None:
    """Return the index after the quote closing ``$'...'`` opened at ``start``."""
    i = start + 2
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text[i] == "'":
            return i + 1
        else:
            i += 1
    return None


_OCTAL_DIGITS = re.compile(r"[0-7]{1,3}")
_HEX_DIGITS = {
    "x": re.compile(r"[0-9A-Fa-f]{1,2}"),
    "u": re.compile(r"[0-9A-Fa-f]{1,4}"),
    "U": re.compile(r"[0-9A-Fa-f]{1,8}"),
}


def _ansi_c_decode(body: str) -> str:
    """Decode the backslash escapes of a ``$'...'`` body as bash does."""
    out: list[str] = []
    i = 0
    while i < len(body):
        char = body[i]
        if char != "\\" or i + 1 >= len(body):
            out.append(char)
            i += 1
            continue
        escape = body[i + 1]
        if escape in _ANSI_C_ESCAPES:
            out.append(_ANSI_C_ESCAPES[escape])
            i += 2
            continue
        if escape in "01234567":
            digits = _OCTAL_DIGITS.match(body, i + 1)
            if digits:
                out.append(chr(int(digits.group(), 8) & 0xFF))
                i += 1 + len(digits.group())
                continue
        if escape in "xuU":
            digits = _HEX_DIGITS[escape].match(body, i + 2)
            if digits and int(digits.group(), 16) <= 0x10FFFF:
                out.append(chr(int(digits.group(), 16)))
                i += 2 + len(digits.group())
                continue
        if escape == "c" and i + 2 < len(body):
            out.append(chr(ord(body[i + 2]) & 0x1F))
            i += 3
            continue
        out.append(char + escape)
        i += 2
    return "".join(out)


def _heredoc_word(
    line: str, start: int, dead: set[tuple[int, str]] | None = None
) -> tuple[str, bool, int] | None:
    """Return a quote-removed heredoc word, whether it was quoted, and its end.

    Once the first character is consumed, whether the word fails depends only
    on the position and quote state. ``dead`` collects the states of failed
    scans, so a later scan that reaches one stops instead of rescanning the
    rest of the line.
    """
    word: list[str] = []
    quote = ""
    quoted = False
    consumed = False
    visited: list[tuple[int, str]] = []
    i = start
    while i < len(line):
        if consumed and dead is not None:
            state = (i, quote)
            if state in dead:
                dead.update(visited)
                return None
            visited.append(state)
        char = line[i]
        if quote == "'":
            consumed = True
            if char == "'":
                quote = ""
            else:
                word.append(char)
            i += 1
            continue
        if quote == '"':
            consumed = True
            if char == '"':
                quote = ""
                i += 1
                continue
            if char == "\\" and i + 1 < len(line):
                following = line[i + 1]
                if following in '$`"\\':
                    word.append(following)
                else:
                    word.extend((char, following))
                i += 2
                continue
            word.append(char)
            i += 1
            continue
        if char in " \t\r" or char in PUNCTUATION:
            break
        consumed = True
        if char in "'\"":
            quote = char
            quoted = True
            i += 1
            continue
        if char == "\\":
            if i + 1 >= len(line):
                break
            quoted = True
            word.append(line[i + 1])
            i += 2
            continue
        word.append(char)
        i += 1
    if quote or not consumed or i < len(line) and line[i] == "\\":
        if dead is not None:
            dead.update(visited)
        return None
    return "".join(word), quoted, i


def _heredoc_openers(
    line: str, quote: str, arithmetic_depth: int
) -> tuple[list[tuple[str, bool, bool]], str, int]:
    """Find heredocs in one command line and return the ending quote state."""
    openers: list[tuple[str, bool, bool]] = []
    dead: set[tuple[int, str]] = set()
    i = 0
    while i < len(line):
        char = line[i]
        if arithmetic_depth:
            if char == "(":
                arithmetic_depth += 1
            elif char == ")":
                arithmetic_depth -= 1
            i += 1
            continue
        if quote:
            i, quote = _quoted_step(line, i, quote, len(line))
            continue
        if char == "\\" and i + 1 < len(line):
            i += 2
            continue
        if line.startswith("$'", i):
            quote = "$'"
            i += 2
            continue
        if char in "'\"":
            quote = char
            i += 1
            continue
        if char == "#" and (i == 0 or line[i - 1] in _WORD_BOUNDARY):
            break
        if line.startswith("$((", i):
            arithmetic_depth = 2
            i += 3
            continue
        if line.startswith("((", i):
            arithmetic_depth = 2
            i += 2
            continue
        if (
            char == "<"
            and i + 1 < len(line)
            and line[i + 1] == "<"
            and (i == 0 or line[i - 1] != "<")
            and (i + 2 == len(line) or line[i + 2] != "<")
        ):
            word_start = i + 2
            strip_tabs = word_start < len(line) and line[word_start] == "-"
            if strip_tabs:
                word_start += 1
            while word_start < len(line) and line[word_start] in " \t\r":
                word_start += 1
            parsed = _heredoc_word(line, word_start, dead)
            if parsed is not None:
                delimiter, quoted, end = parsed
                openers.append((delimiter, strip_tabs, quoted))
                i = end
                continue
        i += 1
    return openers, quote, arithmetic_depth


def _continues_line(line: str) -> bool:
    trailing = len(line) - len(line.rstrip("\\"))
    return trailing % 2 == 1


def _scan_command_line(
    text: str, i: int, quote: str, end: int
) -> tuple[str, int, str] | None:
    """Read ``text[i:end]`` of a command line, starting in ``quote``.

    Returns the quote state at ``end`` with the start and entry quote of the
    last step taken, or None when an unquoted ``#`` starts a comment. Index 0
    of ``text`` must be the start of the logical line or the character just
    before ``i``, since ``#`` only starts a comment after a word boundary.
    """
    last, last_quote = i, quote
    while i < end:
        last, last_quote = i, quote
        char = text[i]
        if quote:
            i, quote = _quoted_step(text, i, quote, end)
        elif char == "\\" and i + 1 < end:
            i += 2
        elif text.startswith("$'", i):
            quote = "$'"
            i += 2
        elif char in "'\"":
            quote = char
            i += 1
        elif char == "#" and (i == 0 or text[i - 1] in _WORD_BOUNDARY):
            return None
        else:
            i += 1
    return quote, last, last_quote


def strip_heredocs(command: str) -> str:
    """Drop heredoc bodies and their terminator lines."""
    return _split_heredocs(command)[0]


def heredoc_bodies(command: str) -> list[str]:
    """Return the body of each heredoc, in the order the command opens them."""
    return _split_heredocs(command)[1]


def _split_heredocs(command: str) -> tuple[str, list[str]]:
    """Return the command without its heredoc bodies, and the bodies."""
    kept: list[str] = []
    bodies: list[str] = []
    body: list[str] = []
    pending: deque[tuple[str, bool, bool]] = deque()
    continued = False
    quote = ""
    arithmetic_depth = 0
    pieces: list[str] = []
    logical_quote = ""
    logical_arithmetic_depth = 0
    continuing_command = False
    # While a command line continues, the text so far ends in an even run of
    # ``logical_run`` backslashes. The continuation scan stopped where that
    # run starts, in ``scan_quote``. Its last step, which looked one character
    # ahead, started in ``tail_quote`` at index ``tail_start`` of the text in
    # ``tail``; ``tail`` begins one character before that step (for the ``#``
    # check) unless the step was at the start of the logical line. The next
    # physical line resumes the scan from that step, so each character is
    # read a bounded number of times.
    tail: list[str] = []
    tail_start = 0
    tail_quote = ""
    scan_quote = ""
    logical_run = 0
    for line in command.split("\n"):
        if pending:
            delimiter, strip_tabs, quoted = pending[0]
            candidate = line.lstrip("\t") if strip_tabs else line
            if not continued and candidate == delimiter:
                pending.popleft()
                continued = False
                bodies.append("\n".join(body))
                body = []
            else:
                continued = not quoted and _continues_line(candidate)
                body.append(candidate)
            continue
        kept.append(line)
        if not continuing_command:
            pieces = []
            logical_quote = quote
            logical_arithmetic_depth = arithmetic_depth
            tail = []
            tail_start = 0
            tail_quote = scan_quote = logical_quote
            logical_run = 0
        run = len(line) - len(line.rstrip("\\"))
        continuing_command = False
        if run == len(line):
            if (logical_run + run) % 2:
                continuing_command = scan_quote not in ("'", "$'")
                if continuing_command:
                    tail.append(line[:-1])
                    logical_run += run - 1
        elif run % 2:
            text = "".join(tail) + line
            scanned = _scan_command_line(
                text, tail_start, tail_quote, len(text) - run
            )
            if scanned is not None:
                scan_quote, last, tail_quote = scanned
                continuing_command = scan_quote not in ("'", "$'")
                if continuing_command:
                    keep_from = last - 1 if last else 0
                    tail = [text[keep_from:-1]]
                    tail_start = last - keep_from
                    logical_run = run - 1
        if continuing_command:
            pieces.append(line[:-1])
            continue
        pieces.append(line)
        openers, quote, arithmetic_depth = _heredoc_openers(
            "".join(pieces), logical_quote, logical_arithmetic_depth
        )
        pending.extend(openers)
    if pending:
        # The command ends before the terminator. A shell still runs it.
        bodies.append("\n".join(body))
    return "\n".join(kept), bodies


def strip_comments(command: str) -> str:
    """Drop ``# ...`` comments the way a shell does, keeping the newline.

    ``#`` starts a comment only at the start of a word and outside quotes;
    shlex's own comment handling also swallows the newline and fires mid-word.
    """
    return _rewrite(command, fold=False)


def _rewrite(command: str, fold: bool) -> str:
    """Drop comments; with ``fold``, also prepare the text for shlex.

    Folding joins ``\\``-newline outside single quotes, rewrites ``$'...'``
    as an equivalent single-quoted word, and marks fd numbers written
    directly before ``<`` or ``>`` with :data:`_FD_MARK`.
    """
    out: list[str] = []
    quote = ""
    word_start = True
    i = 0
    length = len(command)
    while i < length:
        char = command[i]
        if quote:
            start = i
            i, quote = _quoted_step(command, i, quote, length)
            if not (fold and quote == '"' and command[start:i] == "\\\n"):
                out.append(command[start:i])
            continue
        if char == "\\" and i + 1 < length:
            if not (fold and command[i + 1] == "\n"):
                out.append(command[i:i + 2])
                word_start = False
            i += 2
            continue
        if command.startswith("$'", i):
            word_start = False
            if not fold:
                quote = "$'"
                out.append("$'")
                i += 2
                continue
            end = _ansi_c_end(command, i)
            if end is None:
                out.append(command[i:])
                break
            body = _ansi_c_decode(command[i + 2:end - 1])
            out.append("'" + body.replace("'", "'\\''") + "'")
            i = end
            continue
        if char == "#" and word_start:
            end = command.find("\n", i)
            if end == -1:
                break
            i = end
            continue
        if fold and word_start and char in "0123456789":
            end = i
            while end < length and command[end] in "0123456789":
                end += 1
            if end < length and command[end] in "<>":
                out.append(_FD_MARK + command[i:end])
                word_start = False
                i = end
                continue
        if char in "'\"":
            quote = char
        out.append(char)
        word_start = char in _WORD_BOUNDARY
        i += 1
    return "".join(out)


# shlex takes time quadratic in the length of one word. So a word longer than
# this is read by :func:`_shorten` in one pass, and shlex sees a short stand-in
# for it, and puts the word's value back in the tokens.
_LONG_WORD = 4096
# A stand-in is a number between two copies of a private-use character that
# the text does not hold, from U+E001 to U+F8FF (U+E000 is _FD_MARK). Only
# text that holds all 6,399 of them is not shortened.
_MARKS = range(0xE001, 0xF900)
_MARK_RUN = re.compile("[\ue001-\uf8ff]+")
# Words as shlex reads them here: split at whitespace " \t\r" and
# PUNCTUATION, with posix quotes and escapes. Each pattern repeats a single
# character class, for which ``re`` keeps no state per character; a repeated
# group would keep some for every character or part. So :func:`_word_end` and
# :func:`_word_value` step over quotes and escapes themselves.
_SEPARATOR = frozenset(" \t\r;&|()<>\n")
_SEPARATORS = re.compile(r"[ \t\r;&|()<>\n]+")
# A run outside quotes, up to a separator, a quote or an escape.
_PLAIN = re.compile(r"""[^ \t\r;&|()<>\n'"\\]+""")
# A run inside "...", up to its end or an escape.
_QUOTED = re.compile(r'[^"\\]*')
# A long word's value is joined from this many parts at a time, so a word of
# many short parts holds few objects at once.
_JOIN_EVERY = 1024


class _Unclosed(Exception):
    """A quote or an escape never ends, where shlex raises ValueError."""


class _Lexed(NamedTuple):
    command: str
    tokens: tuple[str, ...]
    parsed: bool


# The last command :func:`_lex` read and its result. A shell call's writes
# and its git steps read the same command one after the other.
_last_lexed: _Lexed | None = None


def _word_end(text: str, pos: int) -> int:
    """Return where the word that starts at *pos* in *text* ends.

    Raises :class:`_Unclosed` when a quote or an escape in it never ends.
    """
    size = len(text)
    while pos < size:
        char = text[pos]
        if char == "'":
            end = text.find("'", pos + 1)
            if end < 0:
                raise _Unclosed
            pos = end + 1
        elif char == '"':
            pos = _QUOTED.match(text, pos + 1).end()
            while pos < size and text[pos] == "\\":
                if pos + 1 == size:
                    raise _Unclosed
                pos = _QUOTED.match(text, pos + 2).end()
            if pos == size:
                raise _Unclosed
            pos += 1
        elif char == "\\":
            if pos + 1 == size:
                raise _Unclosed
            pos += 2
        elif char in _SEPARATOR:
            break
        else:
            pos = _PLAIN.match(text, pos).end()
    return pos


def _word_value(text: str, pos: int, end: int) -> str:
    """Return the token shlex gives for the word ``text[pos:end]``, from :func:`_word_end`."""
    chunks: list[str] = []
    parts: list[str] = []
    quoted = False
    while pos < end:
        char = text[pos]
        if quoted:
            stop = _QUOTED.match(text, pos).end()
            parts.append(text[pos:stop])
            if text[stop] == '"':
                quoted = False
                pos = stop + 1
            else:
                # In "...", shlex drops the backslash only before " and \.
                escaped = text[stop + 1]
                parts.append(escaped if escaped in '"\\' else text[stop:stop + 2])
                pos = stop + 2
        elif char == "'":
            close = text.find("'", pos + 1)
            parts.append(text[pos + 1:close])
            pos = close + 1
        elif char == '"':
            quoted = True
            pos += 1
        elif char == "\\":
            parts.append(text[pos + 1])
            pos += 2
        else:
            stop = _PLAIN.match(text, pos).end()
            parts.append(text[pos:stop])
            pos = stop
        if len(parts) >= _JOIN_EVERY:
            chunks.append("".join(parts))
            parts.clear()
    chunks.append("".join(parts))
    return "".join(chunks)


def _free_mark(text: str) -> str | None:
    """Return a character of :data:`_MARKS` that *text* does not hold, or
    None when it holds every one. One pass over *text*, none for ASCII."""
    used: set[str] = set()
    if not text.isascii():
        for run in _MARK_RUN.finditer(text):
            used.update(run.group())
            if len(used) == len(_MARKS):
                return None
    return next(mark for mark in map(chr, _MARKS) if mark not in used)


def _shorten(text: str, mark: str) -> tuple[str, dict[str, str]] | None:
    """Return *text* with each word over :data:`_LONG_WORD` replaced by a
    stand-in made with *mark*, which *text* does not hold, and the token each
    stand-in is for.

    None when a quote or an escape in *text* never ends, so shlex would raise.
    One pass, in time and memory linear in *text*.
    """
    pieces: list[str] = []
    values: dict[str, str] = {}
    last = pos = 0
    size = len(text)
    while pos < size:
        if text[pos] in _SEPARATOR:
            pos = _SEPARATORS.match(text, pos).end()
            continue
        try:
            end = _word_end(text, pos)
        except _Unclosed:
            return None
        if end - pos > _LONG_WORD:
            stand_in = f"{mark}{len(values)}{mark}"
            values[stand_in] = _word_value(text, pos, end)
            pieces.extend((text[last:pos], stand_in))
            last = end
        pos = end
    if not values:
        return text, values
    pieces.append(text[last:])
    return "".join(pieces), values


def _plain_split(text: str) -> list[str]:
    return re.findall(r"[^\s;&|()<>]+|[;&|()<>\n]+", text)


def _lex(command: str) -> tuple[list[str], bool]:
    """Tokenize like :func:`split_tokens`, keeping :data:`_FD_MARK` on fd words."""
    lexed = _lexed(command)
    return list(lexed.tokens), lexed.parsed


def _lexed(command: str) -> _Lexed:
    global _last_lexed
    last = _last_lexed
    if last is None or last.command != command:
        last = _last_lexed = _lex_text(command)
    return last


def _lex_text(command: str) -> _Lexed:
    """Tokenize *command* for :func:`_lex`, which keeps the last result."""
    text = _rewrite(strip_heredocs(command.replace("\r\n", "\n")), fold=True)
    values: dict[str, str] = {}
    shortened = text
    mark = _free_mark(text) if len(text) > _LONG_WORD else None
    if mark is not None:
        found = _shorten(text, mark)
        if found is None:
            return _Lexed(command, tuple(_plain_split(text)), False)
        shortened, values = found
    lexer = shlex.shlex(shortened, posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return _Lexed(command, tuple(_plain_split(text)), False)
    if values:
        tokens = [values.get(token, token) for token in tokens]
    return _Lexed(command, tuple(tokens), True)


def split_tokens(command: str) -> tuple[list[str], bool]:
    """Return ``(tokens, parsed)`` for a shell command.

    Punctuation tokens group adjacent characters (``&&``, ``2>&1`` gives
    ``2``, ``>&``, ``1``; ``;\\n``). ``parsed`` is False when the text did not
    tokenize as shell (for example an unbalanced quote) and a plain split
    on whitespace and punctuation was used instead.
    """
    tokens, parsed = _lex(command)
    return [token.replace(_FD_MARK, "") for token in tokens], parsed


def is_operator(token: str) -> bool:
    """Return True for a punctuation-only token (separator or redirect)."""
    return bool(token) and set(token) <= set(PUNCTUATION)


def has_quoted_operator(command: str) -> bool:
    """Check whether quote removal could turn an argument into an operator.

    After shlex, a quoted semicolon in ``echo ';' pytest`` is indistinguishable
    from a real separator. Check the original words before classifying them.
    """
    if not any(char in command for char in "'\"\\"):
        return False
    text = _rewrite(strip_heredocs(command.replace("\r\n", "\n")), fold=True)
    pos = 0
    while pos < len(text):
        if text[pos] in _SEPARATOR:
            pos = _SEPARATORS.match(text, pos).end()
            continue
        try:
            end = _word_end(text, pos)
        except _Unclosed:
            return True
        if is_operator(_word_value(text, pos, end)):
            return True
        pos = end
    return False


def is_break(token: str) -> bool:
    """Return True for a token that separates two simple commands.

    shlex groups adjacent punctuation (``&&\\n``, ``;\\n``, ``\\n\\n``, ``);``),
    so any punctuation-only token that contains a separator counts.
    """
    if not is_operator(token):
        return False
    return token in ("&", "&&") or any(char in token for char in ";|()\n")


def command_segments(command: str) -> list[list[str]]:
    """Split a command into simple-command word lists at separators."""
    segments: list[list[str]] = []
    current: list[str] = []
    for token in split_tokens(command)[0]:
        if is_break(token):
            if current:
                segments.append(current)
            current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


_WRITE_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>"})
_UNRESOLVED = re.compile(r"[$`*?\[\]{}]|^~")
_ABSOLUTE = re.compile(r"^(?:/|[A-Za-z]:/)")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


_COMPOUND_WORDS = frozenset(
    {"!", "{", "}", "if", "then", "elif", "else", "fi", "for", "select", "while", "until", "do", "done", "case", "esac"}
)


def is_literal_word(word: str) -> bool:
    """Return True for a word the shell does not expand (no ``$``, glob or ``~``)."""
    return bool(word) and not word.startswith(("~", "-")) and not any(char in word for char in "$`*?[]{}")


def simple_commands(command: str) -> list[tuple[list[str], str]] | None:
    """Return ``(words, separator after)`` for a list of plain commands.

    Redirects and their fd numbers and targets are left out. Returns None for
    text that does not tokenize, or that holds a group, a compound command or
    a command substitution, where the order and directory are not certain.
    """
    tokens, parsed = _lex(command.strip())
    if not parsed or "$(" in command or "`" in command:
        return None
    commands: list[tuple[list[str], str]] = []
    words: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if is_break(token):
            if any(char in token for char in "()"):
                return None
            if words:
                commands.append((words, token.strip("\n") or "\n"))
                words = []
        elif is_operator(token):
            if index < len(tokens) and not is_operator(tokens[index]):
                index += 1
        elif not token.startswith(_FD_MARK):
            if not words and token in _COMPOUND_WORDS:
                return None
            words.append(token)
    if words:
        commands.append((words, ""))
    return commands


def _literal_path(word: str) -> str | None:
    if not word or word == "-" or _UNRESOLVED.search(word):
        return None
    return word


def _resolve(target: str, base: str | None) -> str | None:
    if target.startswith("/dev/"):
        return None
    if _ABSOLUTE.match(target):
        return posixpath.normpath(target)
    if base is None:
        return None
    return posixpath.normpath(posixpath.join(base, target))


def segment_words(command: str) -> list[list[str]]:
    """Return the words of each simple command, also inside a group or a compound command.

    Redirects are left out as in :func:`simple_commands`. Which branch ran is
    not known. Text that does not tokenize gives nothing.
    """
    tokens, parsed = _lex(command.strip())
    if not parsed:
        return []
    segments: list[list[str]] = [[]]
    after_redirect = False
    for token in tokens:
        if is_break(token):
            segments.append([])
        elif not is_operator(token) and not after_redirect and not token.startswith(_FD_MARK):
            if segments[-1] or token not in _PREFIX_WORDS:
                segments[-1].append(token)
        after_redirect = is_operator(token) and not is_break(token)
    return [words for words in segments if words]


def _command_words(words: list[str]) -> list[str]:
    start = 0
    while start < len(words) and _ENV_ASSIGN.match(words[start]):
        start += 1
    if start < len(words) and words[start] == "sudo":
        start += 1
    return words[start:]


# Words that can come before a command name; ``{`` and ``if``/``while``/
# ``until`` also open a compound command.
_PREFIX_WORDS = frozenset(
    {"!", "{", "if", "then", "elif", "else", "do", "while", "until", "time"}
)
_CLOSERS = {"}": "{", "fi": "if", "done": "loop", "esac": "case"}
_OPERATORS = (";;&", "&&", "||", ";;", ";&", "|&", "&", "|", ";", "(", ")")


def _operators(token: str) -> list[str]:
    """Split a punctuation token into operators, skipping newlines and redirects."""
    found: list[str] = []
    i = 0
    while i < len(token):
        for operator in _OPERATORS:
            if token.startswith(operator, i):
                found.append(operator)
                i += len(operator)
                break
        else:
            i += 1
    return found


def _tee_files(words: list[str]) -> list[str]:
    files: list[str] = []
    options = True
    for word in words[1:]:
        if options and word == "--":
            options = False
        elif options and word.startswith("-") and word != "-":
            continue
        else:
            files.append(word)
    return files


def _sed_files(words: list[str]) -> list[str]:
    """Return the files ``sed -i`` edits, or [] without ``-i``."""
    operands: list[str] = []
    in_place = script = skip = False
    options = True
    for word in words[1:]:
        if skip:
            skip = False
        elif options and word == "--":
            options = False
        elif options and word.startswith("--"):
            name, joined, _ = word.partition("=")
            in_place = in_place or name == "--in-place"
            if name in ("--expression", "--file"):
                script, skip = True, not joined
        elif options and word.startswith("-") and word != "-":
            # The rest of a cluster after i, e or f is its value.
            for index, letter in enumerate(word):
                if letter in "iI":
                    in_place = True
                elif letter in "ef":
                    script, skip = True, index == len(word) - 1
                else:
                    continue
                break
        elif word:
            # BSD sed takes the backup suffix as a word: ``sed -i '' ...``.
            operands.append(word)
    if not in_place:
        return []
    return operands if script else operands[1:]


class ChangedPath(NamedTuple):
    """A path that a command changes, for :func:`changed_paths`."""

    path: str
    # Removed or moved away, so a folder goes with everything in it.
    removed: bool = False
    # The file that ``cp`` or ``mv`` writes if *path* is a folder, else "".
    inside: str = ""


def _copied_files(words: list[str], moved: bool) -> list[ChangedPath]:
    """Return the files ``cp`` writes, or ``mv`` writes and moves away."""
    operands: list[str] = []
    folder: str | None = None
    options = True
    args = iter(words[1:])
    for word in args:
        if options and word == "--":
            options = False
        elif options and word in ("-t", "--target-directory"):
            folder = next(args, "")
        elif options and word.startswith("--target-directory="):
            folder = word.partition("=")[2]
        elif options and word.startswith("-") and word != "-":
            continue
        else:
            operands.append(word)
    target = ""
    if folder is None:
        if len(operands) < 2:
            return []
        target = operands.pop()
        if len(operands) > 1 or target.endswith("/") or target in (".", ".."):
            folder = target
    into = f"{(target if folder is None else folder).rstrip('/')}/"
    copies = [into + posixpath.basename(source.rstrip("/")) for source in operands]
    if folder is None:
        written = [ChangedPath(target, inside=copies[0])]
    else:
        written = [ChangedPath(copy) for copy in copies]
    if moved:
        written.extend(ChangedPath(source, removed=True) for source in operands)
    return written


def _changed_in_place(name: str, words: list[str]) -> list[ChangedPath]:
    if name == "sed":
        return [ChangedPath(word) for word in _sed_files(words)]
    if name in ("cp", "mv"):
        return _copied_files(words, name == "mv")
    if name == "rm":
        return [ChangedPath(word, removed=True) for word in _tee_files(words)]
    return []


_HOME = re.compile(r"^(?:~|\$HOME|\$\{HOME\})/")


def _changed_path(word: str, base: str | None) -> str | None:
    """Resolve like :func:`_resolve`, keeping a home path as ``~/...``."""
    home = _HOME.match(word)
    if home:
        rest = word[home.end():]
        return None if _UNRESOLVED.search(rest) else "~/" + posixpath.normpath(rest)
    literal = _literal_path(word)
    return _resolve(literal, base) if literal else None


def _cd_base(words: list[str], base: str | None) -> str | None:
    args = [word for word in words[1:] if word not in ("-P", "-L", "-e", "--")]
    if len(args) != 1:
        return None
    target = _literal_path(args[0])
    if target is None:
        return None
    if _ABSOLUTE.match(target):
        return posixpath.normpath(target)
    if base is None:
        return None
    return posixpath.normpath(posixpath.join(base, target))


_READ_COMMANDS = frozenset({"cat", "head", "tail", "less", "more", "nl", "wc"})
# Short options that take the next word as their value.
_READ_VALUE_FLAGS = {
    "head": frozenset({"-n", "-c"}),
    "tail": frozenset({"-n", "-c", "-s", "--pid", "--sleep-interval", "--max-unchanged-stats"}),
    "nl": frozenset({"-b", "-d", "-f", "-h", "-i", "-l", "-n", "-s", "-v", "-w"}),
}


def _read_files(name: str, words: list[str]) -> list[str]:
    files: list[str] = []
    value_flags = _READ_VALUE_FLAGS.get(name, frozenset())
    options = True
    skip = False
    for word in words[1:]:
        if skip:
            skip = False
        elif options and word == "--":
            options = False
        elif options and word in value_flags:
            skip = True
        elif options and len(word) > 1 and word[0] in "-+":
            continue
        else:
            files.append(word)
    return files


_SHELLS = frozenset({"sh", "bash", "zsh"})
_PYTHON = re.compile(r"python[0-9.]*")
# Options whose value is the next word.
_SHELL_VALUES = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_PYTHON_VALUES = frozenset({"-W", "-X"})
_NODE_VALUES = frozenset({
    "-r", "--require", "--import", "--loader", "--experimental-loader", "-C", "--conditions",
    "--env-file", "--env-file-if-exists",
})
# Options that run no script file: they only check it, or take the code from
# the command line, a module name or stdin.
_NODE_NO_SCRIPT = frozenset({
    "-c", "--check", "-e", "--eval", "-p", "--print", "-pe", "-", "-v", "--version", "-h", "--help",
})
_NO_SCRIPT = frozenset({"-", "--version", "--help"})


def _run_files(words: list[str]) -> list[str]:
    """Return the script file one simple command runs, if it names one."""
    if not words:
        return []
    name = words[0].rsplit("/", 1)[-1]
    if name in ("source", "."):
        return words[1:2]
    if name in _SHELLS:
        takes_value, no_script, letters = _SHELL_VALUES, _NO_SCRIPT, "cns"
    elif _PYTHON.fullmatch(name):
        takes_value, no_script, letters = _PYTHON_VALUES, _NO_SCRIPT, "cmhV"
    elif name == "node":
        takes_value, no_script, letters = _NODE_VALUES, _NODE_NO_SCRIPT, ""
    else:
        # Without a slash the shell looks the name up in PATH.
        return words[:1] if "/" in words[0] else []
    index = 1
    while index < len(words):
        word = words[index]
        if word == "--":
            return words[index + 1:index + 2]
        # ``-euo pipefail``: a cluster of shell options that ends in ``o``.
        cluster = name in _SHELLS and re.fullmatch(r"[-+][A-Za-z]*[oO]", word)
        if word in no_script:
            return []
        if not word.startswith(("-", "+")):
            return [word]
        joined_value = word[:2] in takes_value and not cluster
        if word[0] == "-" and word[1] != "-" and not joined_value and set(letters) & set(word):
            return []
        index += 2 if cluster or word in takes_value else 1
    return []


def _file_targets(
    command: str,
) -> tuple[list[str], list[str], list[tuple[str, str]], list[ChangedPath]]:
    """Return ``(written, read, steps, changed)`` for :func:`write_targets`,
    :func:`read_targets`, :func:`file_steps` and :func:`changed_paths`."""
    tokens, parsed = _lex(command)
    if not parsed:
        return [], [], [], []
    found_changes: dict[ChangedPath, None] = {}
    written: list[str] = []
    read: list[str] = []
    steps: list[tuple[str, str]] = []
    base: str | None = ""
    # Open ``(``, ``{``, ``if``, loops and ``case``: [kind, base when opened,
    # whether the compound command was piped into, whether a finished branch
    # changed the directory].
    frames: list[list] = []
    # Indexes of the ``(`` frames in ``frames``, innermost last.
    parens: list[int] = []
    words: list[str] = []
    redirects: list[str] = []
    inputs: list[str] = []
    arithmetic = False
    piped = False
    seen = {"written": set(), "read": set()}

    def add(kind: str, targets: list[str], at: str | None) -> None:
        found = written if kind == "written" else read
        for word in targets:
            literal = _literal_path(word)
            path = _resolve(literal, at) if literal else None
            if path and kind != "read":
                steps.append(("write" if kind == "written" else "run", path))
            if path and kind != "run" and path not in seen[kind]:
                seen[kind].add(path)
                found.append(path)

    def next_branch(kind: str) -> None:
        """Start an ``elif``/``else``/case branch from the directory before it."""
        nonlocal base
        if frames and frames[-1][0] == kind:
            frames[-1][3] = frames[-1][3] or base != frames[-1][1]
            base = frames[-1][1]

    def finish(separator: str) -> None:
        nonlocal base
        operators = _operators(separator)
        first = operators[0] if operators else ""
        detached = first in ("|", "|&", "&")
        in_pipe = piped
        start = 0
        while start < len(words) and words[start] in _PREFIX_WORDS:
            word = words[start]
            start += 1
            if word in ("{", "if", "while", "until"):
                kind = "loop" if word in ("while", "until") else word
                frames.append([kind, base, in_pipe, False])
                in_pipe = False
            elif word in ("elif", "else"):
                next_branch("if")
        at = base
        if start < len(words) and words[start] in _CLOSERS:
            kind = _CLOSERS[words[start]]
            start += 1
            if frames and frames[-1][0] == kind:
                _, saved, frame_piped, changed = frames.pop()
                # Redirects on a compound command open before its body runs.
                at = saved
                if frame_piped or detached:
                    base = saved
                elif kind != "{" and (changed or base != saved):
                    base = None
        command_words = _command_words(words[start:])
        name = command_words[0].rsplit("/", 1)[-1] if command_words else ""
        if name in ("for", "select", "case"):
            frames.append(["case" if name == "case" else "loop", base, in_pipe, False])
        elif not arithmetic and name != "[[":
            targets = list(redirects)
            if name == "tee":
                targets.extend(_tee_files(command_words))
            add("written", targets, at)
            changes = [ChangedPath(word) for word in targets]
            for word, removed, inside in changes + _changed_in_place(name, command_words):
                path = _changed_path(word, at)
                if path:
                    inside = _changed_path(inside, at) or ""
                    found_changes[ChangedPath(path, removed, inside)] = None
            sources = list(inputs)
            if name in _READ_COMMANDS:
                sources.extend(_read_files(name, command_words))
            add("read", sources, at)
            add("run", _run_files(command_words), at)
            if name == "cd" and not (in_pipe or detached):
                base = _cd_base(command_words, base)
        if first in (";;", ";&", ";;&"):
            next_branch("case")

    def close_paren() -> None:
        nonlocal base
        if frames and frames[-1][0] == "case":
            return
        if parens:
            position = parens.pop()
            base = frames[position][1]
            del frames[position:]

    index = 0
    while index < len(tokens):
        token = tokens[index]
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        operand = bool(following) and not is_operator(following)
        if token in _WRITE_REDIRECTS and operand:
            redirects.append(following)
            index += 2
            continue
        if token == "<" and operand:
            inputs.append(following)
            index += 2
            continue
        if is_break(token):
            finish(token)
            words, redirects, inputs = [], [], []
            arithmetic = token.endswith("((")
            operators = _operators(token)
            for operator in operators:
                if operator == "(":
                    parens.append(len(frames))
                    frames.append(["(", base, False, False])
                elif operator == ")":
                    close_paren()
            piped = bool(operators) and operators[-1] in ("|", "|&")
        elif is_operator(token):
            if operand:
                index += 1
        elif not token.startswith(_FD_MARK):
            words.append(token)
        index += 1
    finish("")
    return written, read, steps, list(found_changes)


def write_targets(command: str) -> list[str]:
    """Return file paths a command writes through redirection or ``tee``.

    Covers ``>``, ``>>``, ``>|``, ``&>``, ``&>>`` (with or without a leading
    fd number) and ``tee [-a] FILE...``. A path is relative to the directory
    the command started in, unless an earlier ``cd DIR`` in the same command
    moved it: an absolute ``DIR`` is applied, a relative literal one is joined,
    and any other ``cd`` makes later relative targets unknown, so they are
    dropped. A ``cd`` inside ``(...)`` or ``$(...)`` ends there, and one in a
    pipeline or run with ``&`` is ignored. A ``cd`` inside ``{ ...; }``
    carries on after the group (unless the group is piped or run with ``&``).
    A ``cd`` inside ``if``, ``while``, ``until``, ``for`` or ``case`` applies
    to the rest of that branch or body; the next ``elif``, ``else`` or case
    pattern starts from the directory before the compound command, and after
    it ends later relative targets are dropped, since the directory then
    depends on which branch ran or how often the loop did. Targets under ``/dev/``, fd
    duplications such as ``2>&1``, and
    words with ``$``, backticks, globs, braces, or a leading ``~`` are skipped.
    Other ways to write files (``sed -i``, ``cp``, interpreters) are not read.
    """
    return _file_targets(command)[0]


def changed_paths(command: str) -> list[ChangedPath]:
    """Return the paths a command writes, edits in place, moves or removes.

    Covers the :func:`write_targets` forms, ``sed -i``, ``cp``, ``mv`` (both
    the new and the old path) and ``rm``. A path under the home directory
    (``~/``, ``$HOME/`` or ``${HOME}/``) is kept as ``~/...``. Otherwise paths
    follow the same ``cd`` and literal-word rules as :func:`write_targets`. A
    copy or move into a folder is read when the folder ends in ``/``, is given
    with ``-t`` or gets more than one file. Otherwise the command alone does not
    say whether the target is a file or a folder, so ``inside`` holds the path
    for a folder. A folder that is moved or removed as a whole is one path.
    """
    return _file_targets(command)[3]


def read_targets(command: str) -> list[str]:
    """Return file paths a command reads with a plain file viewer.

    Covers file operands of ``cat``, ``head``, ``tail``, ``less``, ``more``,
    ``nl``, and ``wc`` (option words, the values of options such as
    ``-n 20``, and fd numbers such as the ``2`` in ``2>/dev/null`` are
    skipped) and ``<`` input redirect targets. Paths follow the
    same ``cd`` and literal-word rules as :func:`write_targets`. Operands of
    ``grep``, ``sed``, ``awk`` and other tools are not read.
    """
    return _file_targets(command)[1]


def file_steps(command: str) -> list[tuple[str, str]]:
    """Return the files a command writes and runs, in order.

    Each step is ``("write", path)`` for a :func:`write_targets` path or
    ``("run", path)`` for a script file the command runs: ``sh``, ``bash``,
    ``zsh``, ``python`` or ``node`` with a script operand, ``source FILE``,
    ``. FILE``, and a command word with a slash such as ``./x``. A file can
    appear more than once. Paths follow the same ``cd`` and literal-word rules
    as :func:`write_targets`. ``bash -n`` and ``node --check`` only check a
    script, so they are not runs. A script run through another command, such
    as ``uv run x.py`` or ``xargs``, or read from stdin is not detected.
    """
    return _file_targets(command)[2]
