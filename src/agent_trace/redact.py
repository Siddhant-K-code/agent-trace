"""Secret redaction for trace events.

Scans event data for values that look like secrets (API keys, tokens,
passwords, connection strings) and replaces them with typed redaction
markers such as [REDACTED:api-key].

Patterns detected:
  - API keys: sk-*, sk-proj-*, sk-svcacct-*, sk-admin-*, sk-None-*,
    sk-ant-*, ghp_*, gho_*, ghu_*, ghs_*, ghr_*, github_pat_*,
    AKIA*, ASIA*, key-*, token-*, Bearer *
  - Slack tokens: xoxb-*, xoxp-*, xoxa-*, xoxr-*, xoxs-*, xapp-*, xwfp-*,
    xoxe.xapp-*, xoxe-*
  - Provider keys: Stripe sk_live_*, sk_test_*, rk_live_*, rk_test_*,
    sk_org_*, whsec_* (not the public pk_*), Google AIza*, GitLab glpat-*,
    glptt-*, gldt-*, glrt-*, glcbt-* and the other documented gl*- prefixes,
    npm_*, Hugging Face hf_*, HashiCorp Vault hvs.*, hvb.*, hvr.*,
    Docker Hub dckr_pat_*, dckr_oat_*, PyPI pypi-*, SendGrid SG.*.*
  - Values under sensitive key names such as password, api_key or apiKey, at
    any depth below the key
  - Connection strings: postgres://, mysql://, mongodb://, redis://, amqp://
  - Private key blocks: any label that ends in PRIVATE KEY, and PGP.
    A block cut before its END line is redacted up to the end of its body.
    Body lines that end in an END line with no BEGIN line are redacted too.
    Line numbers from cat -n or Claude Code output may start body lines.
  - Basic-auth URLs, JWTs, and hex strings of 40 or more characters
  - URL parameters with a sensitive key name, such as ?api_key=* or
    ;password=* in a JDBC URL
  - Tokens with nothing between them, as when two keys are printed
    together: each gets its own marker
  - Headers with a sensitive name in a command, such as curl -H "x-api-key: *"
  - Values of assignments whose name ends in a sensitive key name, such as
    DATABASE_PASSWORD=* in a .env file, export GITHUB_TOKEN=* or
    API_KEY: * in YAML

Works on nested dicts and lists. Redacts values, not keys.
"""

from __future__ import annotations

import bisect
import functools
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, NamedTuple

REDACTED = "[REDACTED]"

_NO_REDACT_ENV_VARS = ("AGENT_TRACE_NO_REDACT", "AGENT_STRACE_NO_REDACT")

# Keys whose values should always be redacted. Case, "_" and "-" do not count,
# so client_secret also stands for clientSecret and CLIENT-SECRET.
SENSITIVE_KEYS = {
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "api-key",
    "x-api-key",
    "access_token",
    "refresh_token",
    "auth_token",
    "authorization",
    "credential",
    "credentials",
    "private_key",
    "privatekey",
    "passphrase",
    "client_secret",
    "connection_string",
    "database_url",
    "db_url",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_session_token",
    # The names in the AWS SDKs and in the output of aws sts.
    "access_key_id",
    "secret_access_key",
    "session_token",
    # Key names that environment variables end in, as in DJANGO_SECRET_KEY,
    # MINIO_ACCESS_KEY, RAILS_MASTER_KEY or SECRET_KEY_BASE.
    "secret_key",
    "secret_key_base",
    "access_key",
    "session_key",
    "master_key",
    "encryption_key",
    "signing_key",
}


def redaction_marker(kind: str) -> str:
    """Return a typed redaction marker."""
    return f"[REDACTED:{kind}]"


def _spliced(text: str, start: int, end: int, spans, marker: str) -> str:
    """Return text from start to end with each of spans replaced by marker."""
    parts = []
    last = start
    for begin, stop in spans:
        parts += (text[last:begin], marker)
        last = stop
    parts.append(text[last:end])
    return "".join(parts)


def _hide_from_replace(replace, kind: str):
    """Return the hide function of a pattern that gives a replace function.

    The replacement is the match with markers in place of what they hide.
    One that is not hides the whole match.
    """
    marker = redaction_marker(kind)

    def hide(match: re.Match[str]) -> tuple[tuple[int, int], ...]:
        whole = match.group(0)
        replaced = replace(match, marker)
        if replaced == whole:
            return ()
        parts = replaced.split(marker)
        start, end = match.span()
        head, tail = parts[0], parts[-1]
        if len(parts) < 2 or len(head) + len(tail) > len(whole):
            return ((start, end),)
        if not (whole.startswith(head) and whole.endswith(tail)):
            return ((start, end),)
        spans = []
        pos = start + len(head)
        for part in parts[1:-1]:
            found = match.string.find(part, pos + 1, end - len(tail))
            if found < 0:
                return ((start, end),)
            spans.append((pos, found))
            pos = found + len(part)
        spans.append((pos, end - len(tail)))
        return tuple(spans)

    return hide


def _replace_from_hide(hide):
    """Return the replace function of a pattern that gives a hide function."""

    def replace(match: re.Match[str], marker: str) -> str:
        return _spliced(match.string, match.start(), match.end(), hide(match), marker)

    return replace


@dataclass(frozen=True)
class SecretPattern:
    """A secret regex and what it hides in each match.

    ``literal`` skips the regex when the value lacks that text. ``hide``
    returns the spans of one match that the marker replaces, in order, as
    offsets in the whole string: none when the match holds no secret.
    Without it, the marker replaces the whole match. ``starts`` lists the
    texts that every match starts with, for a pattern that matches one
    token: the scan for tokens next to each other finds tokens by them.

    ``replace`` is the form before ``hide``: it builds the replacement for
    one match from the marker. A pattern can give either one, and gets the
    other from it.
    """

    kind: str
    pattern: re.Pattern[str]
    literal: str = ""
    replace: Callable[[re.Match[str], str], str] | None = None
    hide: Callable[[re.Match[str]], tuple[tuple[int, int], ...]] | None = None
    starts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.hide is None and self.replace is not None:
            object.__setattr__(self, "hide", _hide_from_replace(self.replace, self.kind))
        elif self.replace is None and self.hide is not None:
            object.__setattr__(self, "replace", _replace_from_hide(self.hide))

    def found_in(self, value: str) -> bool:
        if self.literal and self.literal not in value:
            return False
        if self.hide is None:
            return self.pattern.search(value) is not None
        return any(self.hide(match) for match in self.pattern.finditer(value))

    def hidden(self, value: str) -> list[tuple[int, int]]:
        """Return the spans of value that redact replaces, in order."""
        if self.literal and self.literal not in value:
            return []
        if self.hide is None:
            return [match.span() for match in self.pattern.finditer(value)]
        return [span for match in self.pattern.finditer(value) for span in self.hide(match)]

    def redact(self, value: str) -> str:
        if self.literal and self.literal not in value:
            return value
        marker = redaction_marker(self.kind)
        hide = self.hide
        if hide is None:
            return self.pattern.sub(marker, value)
        return self.pattern.sub(
            lambda match: _spliced(match.string, match.start(), match.end(), hide(match), marker),
            value,
        )


# A PEM label is words of uppercase letters and digits that end in PRIVATE
# KEY, or the PGP label. A label never holds "-", so a run of BEGIN lines
# stays linear. At most 8 words come before PRIVATE KEY, so a long run of
# words needs no extra memory.
_PEM_LABEL = r"(?:PGP PRIVATE KEY BLOCK|(?:[A-Z0-9]+ ){0,8}PRIVATE KEY)"
# Real line breaks, JSON-escaped ones, and ones escaped twice, as repr()
# prints JSON text.
_PEM_BREAK = r"(?:\r?\n|\\r\\n|\\n|\\\\r\\\\n|\\\\n)"
# A header line runs to the next line break. A backslash that does not start
# an escaped line break is part of the header.
_PEM_HEADER = (
    r"(?:Proc-Type|DEK-Info|Version|Comment):"
    r"[^\r\n]*?(?=[\r\n]|\\(?:n|r\\n|\\n|\\r\\\\n)|\Z)"
)
_PEM_BASE64 = r"[A-Za-z0-9+/=]"
# A line number as cat -n ("2<tab>") or Claude Code ("2→") prints it, with
# the tab or arrow as itself, JSON-escaped, or escaped twice.
_PEM_NUMBER = r"[0-9]+(?:\t|\\t|\\\\t|\u2192|\\u2192|\\\\u2192)"
_PEM_LINE_NUMBER = r"(?:" + _PEM_NUMBER + r"[ \t]*)?"
_PEM_GAP = r"(?:" + _PEM_BREAK + r"[ \t]*" + _PEM_LINE_NUMBER + r")"
# A line number is never the base64 run of a line.
_PEM_LINE = (
    r"(?:" + _PEM_HEADER + r"|(?!" + _PEM_NUMBER + r")" + _PEM_BASE64 + r"+)"
)
_PEM_FIRST_RUN = re.compile(_PEM_BASE64 + r"*")
# Up to 64 steps. A step is up to 64 line breaks and then a header or a
# base64 run, or a space and then a base64 run.
_PEM_STEPS = re.compile(
    r"(?:" + _PEM_GAP + r"{1,64}" + _PEM_LINE + r"| " + _PEM_BASE64 + r"+){0,64}"
)
_PEM_GAPS = re.compile(_PEM_GAP + r"{1,64}")
_PEM_LINE_START = re.compile(_PEM_LINE)
# A BEGIN line, then the text up to the first END line, the next BEGIN line,
# or the end of the string. The scan moves one character at a time, so it
# needs no memory per character.
_PRIVATE_KEY = re.compile(
    r"(?P<head>-----BEGIN " + _PEM_LABEL + r"-----)"
    r"(?s:.)*?(?=-----(?:END " + _PEM_LABEL + r"-----|BEGIN )|\Z)"
    r"(?P<end>-----END " + _PEM_LABEL + r"-----)?"
)


def _pem_body_end(text: str, pos: int, end: int) -> int:
    """Return where the body of a key cut before its END line ends.

    The body is base64 runs split by line breaks or single spaces, header
    lines, blank lines and indentation. Each regex call reads a bounded
    number of lines, so memory stays flat on long input.
    """
    pos = _PEM_FIRST_RUN.match(text, pos, end).end()
    while True:
        step_end = _PEM_STEPS.match(text, pos, end).end()
        if step_end > pos:
            pos = step_end
            continue
        # More than 64 line breaks in a row: skip them, then look for a line.
        gap_end = pos
        gaps = _PEM_GAPS.match(text, gap_end, end)
        while gaps is not None:
            gap_end = gaps.end()
            gaps = _PEM_GAPS.match(text, gap_end, end)
        line = _PEM_LINE_START.match(text, gap_end, end) if gap_end > pos else None
        if line is None:
            return pos
        pos = line.end()


def _private_key_hidden(match: re.Match[str]) -> tuple[tuple[int, int], ...]:
    if match.group("end") is not None:
        return (match.span(),)
    # No END line before the next BEGIN line: redact the key body and keep
    # the rest.
    return ((match.start(), _pem_body_end(match.string, match.end("head"), match.end())),)


_PEM_END_LINE = re.compile(r"-----END " + _PEM_LABEL + r"-----")
_PEM_LINE_PREFIX = re.compile(r"[ \t]*" + _PEM_LINE_NUMBER)
# One whole line of a key body seen from its END line: a base64 run, a
# header line above a base64 run, or a blank line. A run holds no spaces, so
# a line of prose is not a body line.
_PEM_TAIL_LINE = re.compile(
    r"[ \t]*" + _PEM_LINE_NUMBER
    + r"(?:(?P<header>(?:Proc-Type|DEK-Info|Version|Comment):[^\r\n]*)|"
    + r"(?P<body>" + _PEM_BASE64 + r"+))?[ \t]*"
)
# A long base64 run at the end of a line that holds other text first.
_PEM_TAIL_RUN = re.compile(
    r"(?<![A-Za-z0-9+/=])" + _PEM_BASE64 + r"{32,}[ \t]*\Z"
)
# Line breaks as _PEM_BREAK reads them, longest first.
_PEM_BREAK_FORMS = ("\\\\r\\\\n", "\\r\\n", "\\\\n", "\r\n", "\\n", "\n")


class _LineStarts:
    """Find line starts walking up the text from one point, not before low.

    Each search starts below the last one found, so a walk over many lines
    reads each character once.
    """

    def __init__(self, text: str, low: int) -> None:
        self.text = text
        self.low = low
        self.real: int | None = None
        self.escaped: int | None = None

    def start(self, pos: int) -> int:
        """Return where the line that ends at pos starts."""
        text, low = self.text, self.low
        if self.real is None or self.real >= pos:
            self.real = text.rfind("\n", low, pos)
        if self.escaped is None or self.escaped + 2 > pos:
            self.escaped = text.rfind("\\n", low, pos)
        start = low
        if self.real >= 0:
            start = max(start, self.real + 1)
        if self.escaped >= 0:
            start = max(start, self.escaped + 2)
        return start

    def break_before(self, pos: int) -> int:
        """Return the length of the line break that ends at pos, or 0."""
        for form in _PEM_BREAK_FORMS:
            if pos - len(form) >= self.low and self.text.startswith(
                form, pos - len(form), pos
            ):
                return len(form)
        return 0


def _skip_empty_lines(lines: _LineStarts, pos: int) -> int:
    """Return pos moved up over the empty lines between real breaks above it.

    The two characters before pos are real breaks. An empty line is a blank
    body line, so the walk would only step over it. A run of them is skipped
    in one step: 320,000 cost 1 s on CI one at a time.
    """
    text, low = lines.text, lines.low
    end = pos - 1
    step = 64
    while True:
        begin = max(low, end - step)
        kept = text[begin:end].rstrip("\n")
        if kept or begin == low:
            # The first break of the run ends the line above it.
            return begin + len(kept) + 1
        end = begin
        step *= 2


def _pem_tail_start(lines: _LineStarts, line_start: int) -> int | None:
    """Return where the body lines above an END line start, or None.

    Walks up one whole line at a time and stops at a line that is not a body
    line or at the start of the text that is left.
    """
    top = None
    pos = line_start
    text, low = lines.text, lines.low
    while True:
        if pos - 2 >= low and text[pos - 1] == "\n" == text[pos - 2]:
            pos = _skip_empty_lines(lines, pos)
        brk = lines.break_before(pos)
        if not brk:
            return top
        line_end = pos - brk
        start = lines.start(line_end)
        line = _PEM_TAIL_LINE.fullmatch(lines.text, start, line_end)
        if line is None:
            # The first body line may follow other text, as in "out": "MIIE.
            run = _PEM_TAIL_RUN.search(lines.text, start, line_end)
            return run.start() if run else top
        if line.group("body") is not None:
            top = line.start("body")
        elif line.group("header") is not None and top is not None:
            top = line.start("header")
        pos = start


def _pem_tails(text: str):
    """Yield (start, end) for each key body cut before its BEGIN line.

    The span runs from the first body line through an END line that no
    BEGIN line claimed, as in the output of tail on a key file.
    """
    if "-----END " not in text:
        return
    low = 0
    for end in _PEM_END_LINE.finditer(text):
        lines = _LineStarts(text, low)
        line_start = lines.start(end.start())
        if _PEM_LINE_PREFIX.fullmatch(text, line_start, end.start()):
            top = _pem_tail_start(lines, line_start)
            if top is not None:
                yield top, end.end()
        low = end.end()


@dataclass(frozen=True)
class _KeyTailPattern(SecretPattern):
    """Body lines of a key that end in an END line with no BEGIN line."""

    def found_in(self, value: str) -> bool:
        return next(_pem_tails(value), None) is not None

    def hidden(self, value: str) -> list[tuple[int, int]]:
        return list(_pem_tails(value))

    def redact(self, value: str) -> str:
        spans = self.hidden(value)
        if not spans:
            return value
        return _spliced(value, 0, len(value), spans, redaction_marker(self.kind))


# Each match takes the rest of its run, so the scan never starts again
# inside a run. Only the first eyJ of a run can start a JWT.
_JWT = re.compile(
    r"eyJ(?:[a-zA-Z0-9_-]{10,}"
    r"(\.eyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,})?"
    r"|[a-zA-Z0-9_-]*)"
)


def _jwt_hidden(match: re.Match[str]) -> tuple[tuple[int, int], ...]:
    return (match.span(),) if match.group(1) is not None else ()


# The match starts at the start of the scheme run. The hide function
# redacts only when a URL scheme can start inside that run: an ASCII letter
# at a word boundary, or an ASCII letter after "+", "." or "-". The user name
# can be empty, as in the rediss://:password@host URLs of Redis.
_BASIC_AUTH = re.compile(
    r"(?<![a-zA-Z0-9+.-])([a-zA-Z0-9+.-]+)://[^/\s:@]*:[^/\s@]+@"
)
_WORD_CHAR = re.compile(r"\w")
_INNER_SCHEME_START = re.compile(r"[+.-][a-zA-Z]")


def _basic_auth_hidden(match: re.Match[str]) -> tuple[tuple[int, int], ...]:
    run = match.group(1)
    start = match.start()
    at_boundary = start == 0 or not _WORD_CHAR.match(match.string, start - 1)
    if (run[0].isascii() and run[0].isalpha() and at_boundary) or (
        _INNER_SCHEME_START.search(run)
    ):
        # The user name and the password, between "://" and "@". Its own
        # marker there stands for them already, so it hides nothing.
        begin, end = match.end(1) + 3, match.end() - 1
        if match.string[begin:end] != _BASIC_AUTH_MARKER:
            return ((begin, end),)
    return ()


_BASIC_AUTH_MARKER = redaction_marker("basic-auth")


# SQL Server puts a value with ";", a space or a quote in braces, where "}}" is
# a "}". The limits keep the search fast when the last "}" is missing. They
# also put the first "}" of a value at most 1161 characters after its "{".
_BRACED = r"\{[^{}\r\n]{0,128}(?:(?:\}\}|\{)[^{}\r\n]{0,128}){0,8}\}"
# A URL after its scheme, up to a space, a quote or an escape. "\u0026" is the
# "&" in the JSON that Go programs write. The first branch takes the URL
# characters before the first space, quote, escape or "}" in one step: the
# lookahead keeps the regex from backing into them. A braced value would start
# in that run, so with no "}" in the 1161 characters after it, no braced value
# can end and the run is the whole URL. Otherwise the second branch tries a
# braced value at each ";name=".
_URL_REST = re.compile(
    r"://(?:(?=(?P<run>(?:[^\s\"'`<>\\}]+|\\u0026)+))(?P=run)(?![^}]{0,1160}\})"
    r"|(?:;[A-Za-z][A-Za-z0-9_-]{0,40}=" + _BRACED + r"|[^\s\"'`<>\\]|\\u0026)+)"
)
_URL_PARAMETER = re.compile(r"(?:[?&#;]|\\u0026)([A-Za-z][A-Za-z0-9_-]*)=")
# A value runs up to the separator its parameter came after: "&" in a query or
# a fragment, ";" in a JDBC URL.
_QUERY_VALUE = re.compile(r"[^&\\]+")
_SEMICOLON_PLAIN = re.compile(r"[^;&\\]+")
_SEMICOLON_VALUE = re.compile(_BRACED + r"[^;&\\]*|" + _SEMICOLON_PLAIN.pattern)
_MARKER = re.compile(r"\[REDACTED:[a-z-]+\]")


def _url_parameters_hidden(match: re.Match[str]) -> tuple[tuple[int, int], ...]:
    url = match.group(0)
    offset = match.start()
    spans: list[tuple[int, int]] = []
    pos = 0
    close = url.find("}")
    while parameter := _URL_PARAMETER.search(url, pos):
        # Go on right after the "=": the value of a parameter that is not
        # sensitive can hold another one, as in ?next=https://b.example/?token=*.
        pos = parameter.end()
        if not _is_sensitive_key(parameter.group(1)):
            continue
        values = _QUERY_VALUE
        if url[parameter.start()] == ";":
            # close is the first "}" from pos on, or -1. A braced value needs
            # one at most 1161 characters after its "{", so a value farther
            # from it is not tried as one.
            if 0 <= close < pos:
                close = url.find("}", pos)
            braced = 0 <= close - pos <= 1161
            values = _SEMICOLON_VALUE if braced else _SEMICOLON_PLAIN
        value = values.match(url, pos)
        if value is None or _MARKER.fullmatch(value.group(0)):
            continue
        spans.append((offset + pos, offset + value.end()))
        pos = value.end()
    return tuple(spans)


# A header in a command, as in curl -H "Name: value" or wget --header='Name:
# value'. The value runs up to the quote that opened it, which has backslashes
# inside another string, or to the next space or quote when there is none. The
# scan moves one character at a time, so it needs no memory per character.
_HEADER_END = r"(?(quote)(?P=quote)|[\s\"'])"
_HEADER_OPTION = re.compile(
    r"(?P<head>-(?<![\w-]-)(?:[A-Za-z]{0,8}H|-header)(?:=|[ \t]+)?"
    r"(?P<quote>\\{0,3}[\"'])?(?P<name>[A-Za-z][A-Za-z0-9_-]{0,63}):"
    r"(?(quote)[ \t]*))"
    r"(?P<value>(?!\s|" + _HEADER_END + r")[^\r\n]+?)"
    r"(?=[\r\n]|\Z|(?<!\\)" + _HEADER_END + r")"
)
# A shell variable or a marker, after an optional scheme such as "Bearer".
_NO_HEADER_SECRET = re.compile(
    r"(?:[A-Za-z]+[ \t]+)?"
    r"(?:\$(?:env:)?\w+|\$\{\w+\}|" + _MARKER.pattern + r")"
)


def _header_option_hidden(match: re.Match[str]) -> tuple[tuple[int, int], ...]:
    if not _is_sensitive_key(match.group("name")) or _NO_HEADER_SECRET.fullmatch(
        match.group("value")
    ):
        return ()
    return ((match.end("head"), match.end()),)


def _last_word(key: str) -> str:
    return key.replace("-", "_").rsplit("_", 1)[-1]


# A name may also end in pwd or pass as a whole word after another one, as in
# MYSQL_PWD or SMTP_PASS. PWD alone is the shell's working directory.
_SECRET_SEGMENTS = ("pass", "pwd")
# The last word of each sensitive key name, without ones that end in another,
# as apikey ends in key. A sensitive name ends in one of them.
_LAST_WORDS = {_last_word(key) for key in SENSITIVE_KEYS} | set(_SECRET_SEGMENTS)
_TAILS = sorted(
    word
    for word in _LAST_WORDS
    if not any(word != other and word.endswith(other) for other in _LAST_WORDS)
)
# Lookbehinds that check that a tail, then after, came just before. Each one
# starts with one that checks the letter before after, so a run of "=" costs
# one step for each.
_AFTER_TAIL = (
    r"(?<=[A-Za-z]{after})(?i:" + "|".join(f"(?<={tail}{{after}})" for tail in _TAILS) + ")"
)
_AFTER_UPPER_TAIL = (
    r"(?<=[A-Z]{after})(?:" + "|".join(f"(?<={tail.upper()}{{after}})" for tail in _TAILS) + ")"
)
_NAME_LENGTH = 128
_NAME = r"[A-Za-z_][A-Za-z0-9_.-]{0,%d}" % (_NAME_LENGTH - 1)
_NAME_FIRST = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_"
_NAME_CHARS = _NAME_FIRST + "0123456789.-"
_ENV_NAME_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
# A candidate assignment: an "=" after a word that ends in a tail, and not
# before another "="; a ":" and white space after a word in capitals that
# ends in a tail, for NAME: value in YAML, as in docker compose files or
# kubectl describe output; or setx NAME value, as Windows sets a variable.
# Code reads the name back from the "=" or ":", then checks it and what comes
# before it. Each alternative starts with a literal, so text without "=",
# ":" or "s" is skipped fast.
_ASSIGNMENT = re.compile(
    "=" + _AFTER_TAIL.format(after="=") + r"(?!=)"
    r"|:(?P<colon>)" + _AFTER_UPPER_TAIL.format(after=":") + r"[ \t]+"
    r"|setx(?<![\w.-]setx)(?:[ \t]+/[A-Za-z])?[ \t]+"
    r"(?P<setx>" + _NAME + r")(?=[ \t])" + _AFTER_TAIL.format(after="") + r"[ \t]+"
)
# A shell word that sets a variable, with up to four flags, or an option
# that takes NAME=value, or the Environment= line of a systemd unit, just
# before a name. Each alternative starts with its word, so a search skips the
# characters that cannot start one.
_LEAD_WORDS = ("export", "declare", "typeset", "local", "readonly", "set", "env")
_LEAD_OPTIONS = (
    "-e",
    "--env",
    "--build-arg",
    "--set",
    "--set-string",
    "--from-literal",
    "Environment",
)
_ASSIGNMENT_LEAD = re.compile(
    "|".join(
        [
            word + r"(?<![\w.-]" + word + r")(?:[ \t]+-[A-Za-z]+){0,4}[ \t]+[\"']?\Z"
            for word in _LEAD_WORDS
        ]
        + [
            option + r"(?<![\w.-]" + option + r")(?:[ \t]+|=)[\"']?\Z"
            for option in _LEAD_OPTIONS
        ]
    )
)
# How far back the start of a line or a shell word is looked for.
_LINE_WINDOW = 128
_LEAD_WINDOW = 48
# A name of any case can start a line, after a line number as cat -n or
# Claude Code prints it and a diff marker, or follow a ":", as in grep -n
# output, an .npmrc line or $env:NAME=. A name in capitals, as environment
# variables are named, can also follow white space (real or JSON-escaped) or
# one of these: the quote of a JSON string as in docker inspect, a backtick,
# a "#" that comments a line out, or the arrow of a Claude Code line number.
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
_ENV_NAME_AFTER = "\"'`#\u2192"
_ESCAPED_SPACES = ("\\n", "\\r", "\\t")
# A name of any case can also follow one of these option prefixes, as in
# mysql --password=x or java -Dspring.datasource.password=x, when the prefix
# starts the text or follows a JSON escape for a line break or a tab, or one
# of _OPTION_AFTER: a space, a tab, a line break, a quote, a backtick or =. A
# shell splits words only at a space, a tab or a line break, so other white
# space before -- does not start an option.
_OPTION_PREFIXES = ("--", "-D")
_OPTION_AFTER = " \t\r\n\"'`="
_LINE_PREFIX = re.compile(r"(?:[ \t]*" + _PEM_NUMBER + r")?[+-]?")
# The last characters a line number can end in: a tab or an arrow, real or
# JSON-escaped (\t, \u2192). A diff marker after anything else does not
# follow a line number, so it needs no look for the start of its line.
_NUMBER_ENDS = "\t\u2192t2"
# The characters that can end a line prefix or an _ASSIGNMENT_LEAD, besides
# the escapes in _ESCAPED_SPACES and an escaped arrow.
_LEAD_ENDS = " \t\r\n\u2192+-=\"'"
# The name of NAME: value must start its line, after a line number, a diff
# marker, indentation and a "- " list dash.
_MAPPING_PREFIX = re.compile(_LINE_PREFIX.pattern + r"[ \t]*(?:-[ \t]+)?")
# A run of a value without quotes.
_BARE_RUN = re.compile(r"[^\s\"'`\\&]*")
# A value in double quotes (a backslash escapes one), in JSON-escaped double
# quotes, in single quotes (or $'...' as bash's set prints them), or without
# quotes. A quoted value stops at the end of its line, and a missing closing
# quote does not stop it. Each repeat is of one character class, so a long
# value needs no memory per character.
_ASSIGNMENT_VALUE = re.compile(
    r'"(?P<dq>[^\r\n]*?)(?:(?<!\\)"|(?=[\r\n]|\Z))'
    r'|\\"(?P<jq>[^\r\n"]*?)(?:\\"|(?=[\r\n"]|\Z))'
    r"|\$?'(?P<sq>[^'\r\n]*)'?"
    r"|(?P<bare>" + _BARE_RUN.pattern + r")"
)
# A value without quotes runs to white space, a quote or a backtick. It also
# ends at a JSON escape for a line break, a tab or a quote, and at an "&" that
# starts another name=, as in a query string, unless a "://" came before it:
# a URL runs on past its query parameters. Code reads it one run at a time.
_JSON_ESCAPE = re.compile(r"\\[nrt\"']")
_QUERY_SEPARATOR = re.compile(r"&(?=" + _NAME + "=)")
# A value that is not a secret: a shell variable or a marker, after an
# optional scheme such as Bearer, as header-option keeps; a marker with the
# punctuation after it; a Windows variable (%NAME%); a shell parameter that
# must be set, ${NAME:?message}, whose message is never the value (the closing
# brace may be missing, as for a default); a lookup (os.environ, os.getenv,
# process.env) with no white space, quote or backtick after it, as a value
# without quotes is; a placeholder in {}, as in an f-string, #{} in Ruby, or
# %s, %d and %r, with an optional (name), as printf-style formatting fills in;
# a mask; or a boolean or null. _OPENED_VALUE has the forms with closing text.
_NO_ASSIGNMENT_SECRET = re.compile(
    _NO_HEADER_SECRET.pattern
    + r"|\[REDACTED(?::[a-z-]+)?\][.,;:!?)]*"
    + r"|%\w+%"
    + r"|\$\{\w+:?\?[^}]*\}?"
    + r"|(?:os\.(?:environ|getenv)|process\.env)\b[^\s\"'`]*"
    + r"|#?\{[^{}]*\}|%(?:\([\w.]+\))?[sdr]"
    + r"|\*+"
    + r"|(?i:true|false|yes|no|on|off|null|none)|[01]"
)
# A command or template that makes the value, or a placeholder in <>:
# $(...), `...`, ${{ ... }}, {{ ... }} or <...>. Its closing text ends the
# value, with punctuation after it as after a marker. In a value without
# quotes, which a space or a quote cuts off, it may instead come first later
# on the line, before a real line break, as in TOKEN=$(gh auth token): the
# scan then goes on after it. The text inside, from the opening text, or from
# the end of a value without quotes that closes later, to the closing text,
# is scanned as text of its own whose values end at the closing text, so
# TOKEN=$(env API_KEY=x gettoken) redacts x. Redacting a value inside adds
# no closing text, quote or line break, so a second run reads the same.
_OPENED_VALUE = re.compile(r"\$\(|`|\$?\{\{|<")
_CLOSERS = {"$(": ")", "`": "`", "${{": "}}", "{{": "}}", "<": ">"}
_AFTER_CLOSER = re.compile(r"[.,;:!?)]*")
# What follows a quote that closes a string, not a value in quotes: code,
# as in "export TOKEN=" + token, or the next item of a list or object, as in
# "export TOKEN=", "next". It reads only the value, so a second run over
# redacted text finds the same.
_AFTER_STRING = re.compile(r"[ \t]+[+.,;)\]}%|&]|[,;)\]}](?:\s|\Z)")
# A shell parameter with a default, as in ${TOKEN:-...}. It is not a secret
# when its default is not. The default runs to the end of the value, less a
# closing brace there, which may be missing, as when a value without quotes
# ends at a space inside the default: ${TOKEN:-$(gh auth token)}.
_PARAMETER_DEFAULT = re.compile(r"\$\{\w+:?[-=+?](?P<default>.*)")
# How many defaults inside defaults are read.
_DEFAULT_DEPTH = 4
# After a YAML value: the end of the line, or a comment.
_LINE_END = re.compile(r"[ \t]*(?:[\r\n]|\\[nr]|\Z)|[ \t]+#")
# A YAML-shaped line whose value is not there: code, as a property that ends
# in "," or ";" in JavaScript or TypeScript, made of word characters, ".",
# "$", "!", "?", parentheses and brackets (process.env.API_KEY!, or
# z.string(),); a type annotation in Python or TypeScript: str, string,
# String, bytes, int, float, bool, boolean, number, dict, list, Any,
# SecretStr, or Optional, Union, Annotated, Mapped, List, Dict, list or dict
# with [...] (also after typing.); or YAML that puts the value elsewhere, as a
# block scalar header (|, |-, >-, >+2) with the value on the lines below, null
# (~) or an alias to an anchor name (*db_password).
_CODE_VALUE = re.compile(
    r"[\w.$!?()\[\]]*[,;]|str|string|String|bytes|int|float|bool|boolean|number|dict|list|Any"
    r"|SecretStr|(?:typing\.)?(?:Optional|Union|Annotated|Mapped|List|Dict|list|dict)\[.*\]"
    r"|[|>][-+0-9]{0,2}|~|\*[A-Za-z_][\w-]*"
)
_NAME_SEPARATORS = str.maketrans("", "", "_-.")
# Names that end in a sensitive key name but whose value is public: git
# config --list prints user.signingkey, the ID of a public key or the path to
# one.
_PUBLIC_NAMES = frozenset({"user.signingkey"})


def _is_sensitive_name(name: str) -> bool:
    """Check if a variable or property name ends in a sensitive key name.

    Case, "_", "-" and "." do not count, as for key names.
    """
    lower = name.lower()
    if lower in _PUBLIC_NAMES:
        return False
    plain = lower.translate(_NAME_SEPARATORS)
    if plain.endswith(_PLAIN_SENSITIVE_SUFFIXES):
        return True
    if not plain.endswith(_SECRET_SEGMENTS):
        return False
    cut = max(lower.rfind("_"), lower.rfind("-"), lower.rfind("."))
    return (
        cut > 0
        and lower[cut + 1 :] in _SECRET_SEGMENTS
        and lower[:cut].strip("_.-") != ""
    )


def _name_start(text: str, end: int, chars: str) -> int | None:
    """Return where the name that ends at end starts, or None.

    The name is the run of chars before end. It may follow a JSON escape for
    a line break or a tab, as in "\\nNAME", or the JSON-escaped arrow of a
    Claude Code line number, as in "5\\u2192NAME"; an option prefix, -- or
    -D, as in --password=x or -Dspring.datasource.password=x (see
    _OPTION_PREFIXES); or a "-" diff marker at the start of a line, after an
    optional cat -n or Claude Code line number (see _LINE_PREFIX), as in a
    removed diff line. It must start with a letter or "_".
    """
    low = max(0, end - _NAME_LENGTH - 2)
    run = text[low:end]
    start = end - (len(run) - len(run.rstrip(chars)))
    if start > 0 and text.startswith(_ESCAPED_SPACES, start - 1):
        start += 1
    elif start > 0 and text.startswith("\\u2192", start - 1):
        start += 5
    if text.startswith(_OPTION_PREFIXES, start) and (
        start == 0
        or text[start - 1] in _OPTION_AFTER
        or (start > 1 and text.startswith(_ESCAPED_SPACES, start - 2))
    ):
        start += 2
    elif text.startswith("-", start) and (
        start == 0
        or text[start - 1] in "\r\n"
        or (start > 1 and text.startswith(("\\n", "\\r"), start - 2))
        or (text[start - 1] in _NUMBER_ENDS and _starts_line(text, start + 1, _LINE_PREFIX))
    ):
        # A diff marker with only a line number before it on its line, so the
        # name starts its line and _stands_alone takes it. A line number ends
        # in one of _NUMBER_ENDS, so after any other character the start of
        # the line is not looked for.
        start += 1
    if start == end or end - start > _NAME_LENGTH or text[start] not in _NAME_FIRST:
        return None
    return start


def _starts_line(text: str, start: int, prefix: re.Pattern[str]) -> bool:
    """Check that only prefix comes before start on its line.

    A line starts after a real or JSON-escaped line break. One that starts
    more than _LINE_WINDOW characters back does not count.
    """
    low = max(0, start - _LINE_WINDOW)
    line = 0 if low == 0 else -1
    for brk, width in (("\n", 1), ("\r", 1), ("\\n", 2), ("\\r", 2)):
        found = text.rfind(brk, low, start)
        if found >= 0:
            line = max(line, found + width)
    return line >= 0 and prefix.fullmatch(text, line, start) is not None


class _NextText:
    """Find the next place of a text at or after a position, remembering it.

    The scan asks from positions that do not go back, so a search that found
    nothing, or found a place still ahead, answers the next ask too: each
    text is read about once, however long a line is.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.known: dict[str, tuple[int, int]] = {}

    def find(self, needle: str, start: int) -> int:
        """Return where needle next starts at or after start, or -1."""
        known = self.known.get(needle)
        if known is not None and known[0] <= start and (known[1] < 0 or known[1] >= start):
            return known[1]
        found = self.text.find(needle, start)
        self.known[needle] = (start, found)
        return found


def _kept_value_end(
    text: str, begin: int, end: int, bare: bool, endpos: int, finder: _NextText
) -> tuple[int, int, int] | None:
    """Return where the value from begin to end ends if it is not a secret.

    Return None for a secret. Otherwise return where the value ends and the
    span of the text inside it to scan on its own (empty if none). A value
    without quotes (bare) that an _OPENED_VALUE form opens may end at its
    closing text later on the line, before endpos.
    """
    stop = end
    # The value itself, then up to _DEFAULT_DEPTH defaults inside it.
    for _ in range(_DEFAULT_DEPTH + 1):
        if begin == end or _NO_ASSIGNMENT_SECRET.fullmatch(text, begin, end) is not None:
            return stop, stop, stop
        opened = _OPENED_VALUE.match(text, begin, end)
        if opened is not None:
            return _closed_value_end(text, opened, end, stop, bare, endpos, finder)
        default = _PARAMETER_DEFAULT.fullmatch(text, begin, end)
        if default is None:
            return None
        begin = default.start("default")
        if begin < end and text[end - 1] == "}":
            end -= 1
    return None


def _closed_value_end(
    text: str,
    opened: re.Match[str],
    end: int,
    stop: int,
    bare: bool,
    endpos: int,
    finder: _NextText,
) -> tuple[int, int, int] | None:
    """Return where a value that opened ends, and the text inside, or None.

    The closing text ends the value at end, with punctuation after it: the
    text inside runs from the opening text to the last closing text. A value
    without quotes that stops at stop may instead close first later on the
    line, before endpos: the text inside then runs from stop to it.
    """
    closer = _CLOSERS[opened.group()]
    last = text.rfind(closer, opened.end(), end)
    if last >= 0 and _AFTER_CLOSER.fullmatch(text, last + len(closer), end) is not None:
        return stop, opened.end(), last
    if not bare:
        return None
    limit = endpos
    for line_break in ("\n", "\r"):
        found = finder.find(line_break, stop)
        if 0 <= found < limit:
            limit = found
    found = finder.find(closer, stop)
    if found < 0 or found + len(closer) > limit:
        return None
    return found + len(closer), stop, found


def _stands_alone(text: str, start: int, name: str, floor: int) -> bool:
    """Check that what comes before the name at start makes it an assignment.

    A name of any case may start a line, follow a ":", follow an option
    prefix (_OPTION_PREFIXES) or follow _ASSIGNMENT_LEAD. A name in capitals
    may also follow white space or one of _ENV_NAME_AFTER. This keeps keyword
    arguments and code, as in connect(password=password).

    The lead starts at or after floor, where the last value the scan used up
    ends. A lead inside that value, as the end of TOKEN=***--set, is gone once
    the value is redacted, so a second run would read the name differently.
    """
    if (start > 1 and text.startswith(_OPTION_PREFIXES, start - 2)) or (
        start > 0 and text[start - 1] == "-"
    ):
        # _name_start read the name after an option prefix, or after a diff
        # marker that only a line prefix comes before: a "-" is a name
        # character, so the name stops just after one only when it skipped it.
        return True
    before = text[start - 1] if start else "\n"
    escaped = text.endswith(_ESCAPED_SPACES, 0, start)
    if before == ":" or (
        _ENV_NAME.fullmatch(name) is not None
        and (before.isspace() or before in _ENV_NAME_AFTER or escaped)
    ):
        return True
    # A line prefix or a lead ends in one of these, so others, as in a
    # query string or a call, need no further look.
    if before not in _LEAD_ENDS and not escaped and not text.endswith("\\u2192", 0, start):
        return False
    return (
        _starts_line(text, start, _LINE_PREFIX)
        or _ASSIGNMENT_LEAD.search(text, max(floor, start - _LEAD_WINDOW), start) is not None
    )


def _read_assignment(
    text: str, head: re.Match[str], floor: int, endpos: int, finder: _NextText
) -> tuple[int, int, int, bool, int, int] | None:
    """Read the assignment that head ends, after the value that ends at floor.

    Return None when head does not end an assignment to a sensitive name.
    Otherwise return where the value starts and ends, where the assignment
    ends (after a closing quote or closing text), whether the value is a
    secret, and the span of the text inside a kept value to scan on its own.
    The value ends by endpos.
    """
    mapping = head.lastgroup == "colon"
    if head.lastgroup == "setx":
        start, name_end = head.span("setx")
    else:
        name_end = head.start()
        start = _name_start(text, name_end, _ENV_NAME_CHARS if mapping else _NAME_CHARS)
        if start is None:
            return None
    name = text[start:name_end]
    if not _is_sensitive_name(name):
        return None
    if mapping:
        if not _starts_line(text, start, _MAPPING_PREFIX):
            return None
    elif head.lastgroup != "setx" and not _stands_alone(text, start, name, floor):
        return None
    value = _ASSIGNMENT_VALUE.match(text, head.end(), endpos)
    kind = value.lastgroup
    begin, end = value.span(kind)
    after = value.end()
    if kind == "bare":
        end = after = _bare_value_end(text, begin, end, endpos)
    elif text.endswith(text[value.start() : begin].lstrip("$"), 0, start) or (
        _AFTER_STRING.match(text, begin, endpos)
    ):
        # The quote closes a string that opened before the name, as in
        # "TOKEN=" in a JSON list or "export TOKEN=" + token in code: the
        # value is empty.
        return begin, begin, begin, False, begin, begin
    kept = _kept_value_end(text, begin, end, kind == "bare", endpos, finder)
    if kept is not None:
        kept_end, inside, inside_end = kept
        return begin, end, max(after, kept_end), False, inside, inside_end
    # A NAME: value value is the rest of the line, and is not a comment or code.
    secret = not mapping or (
        _LINE_END.match(text, after, endpos) is not None
        and not (
            kind == "bare"
            and (text.startswith("#", begin) or _CODE_VALUE.fullmatch(text, begin, end))
        )
    )
    return begin, end, after, secret, after, after


def _bare_value_end(text: str, begin: int, end: int, endpos: int) -> int:
    """Return where a value without quotes ends, from the end of its first run.

    It ends by endpos.
    """
    url = False
    checked = begin
    while end < endpos and text.startswith(("\\", "&"), end):
        if text[end] == "\\":
            if _JSON_ESCAPE.match(text, end, endpos):
                break
        else:
            if not url:
                url = text.find("://", checked, end) >= 0
                checked = end
            if not url and _QUERY_SEPARATOR.match(text, end, endpos):
                break
        end = _BARE_RUN.match(text, end + 1, endpos).end()
    return end


@dataclass(frozen=True)
class _AssignmentPattern(SecretPattern):
    """Values of NAME=value or NAME: value lines whose name is sensitive.

    The regex finds candidates; code checks each one. A candidate whose name
    is not sensitive does not use up its value, so an assignment inside the
    value is still found. One that is uses up its value, kept or not, so a
    second run over the output reads the same values. The text inside a
    command, template or placeholder that a kept value opens and closes is
    scanned on its own, with values that end at its closing text, up to
    _INSIDE_DEPTH levels deep.
    """

    # How many levels of text inside a kept value are read, as with
    # _DEFAULT_DEPTH. Each level reads its value again, so without a cap
    # TOKEN=$(:TOKEN=$(:...)) reads the text once for each $( and runs out of
    # stack.
    _INSIDE_DEPTH = 4

    def _spans(self, text: str):
        return self._range_spans(text, 0, len(text), 0, _NextText(text), self._INSIDE_DEPTH)

    def _range_spans(
        self, text: str, pos: int, endpos: int, floor: int, finder: _NextText, depth: int
    ):
        while True:
            head = self.pattern.search(text, pos, endpos)
            if head is None:
                return
            pos = head.end()
            found = _read_assignment(text, head, floor, endpos, finder)
            if found is None:
                continue
            begin, end, after, secret, inside, inside_end = found
            if secret:
                yield begin, end
            elif inside < inside_end and depth > 0:
                # A lead in the kept value before the text inside stays, so
                # it may count.
                yield from self._range_spans(text, inside, inside_end, begin, finder, depth - 1)
            pos = floor = max(pos, after)

    def found_in(self, value: str) -> bool:
        return next(self._spans(value), None) is not None

    def hidden(self, value: str) -> list[tuple[int, int]]:
        return list(self._spans(value))

    def redact(self, value: str) -> str:
        spans = self.hidden(value)
        if not spans:
            return value
        return _spliced(value, 0, len(value), spans, redaction_marker(self.kind))


# The scan for tokens next to each other reads hex strings on their own:
# they have no prefix.
_HEX_TOKEN = SecretPattern("hex-token", re.compile(r"[0-9a-f]{40,}"))

# Regex patterns that match secret-looking values. Order matters: each one
# runs on the output of the one before. tests/fixtures/redact/secret-patterns.json
# lists each one with its cases for other implementations: change it with them.
SECRET_PATTERNS = [
    SecretPattern("private-key", _PRIVATE_KEY, hide=_private_key_hidden),
    # Runs after the BEGIN pattern, so every END line left has no BEGIN line.
    _KeyTailPattern("private-key", _PEM_END_LINE),
    # Provider keys with a left boundary. They run before the patterns
    # without one (sk-, key-, token-), which could otherwise match inside
    # their bodies. Each lookbehind sits after the prefix so the regex keeps
    # its literal prefix. Stripe publishable keys (pk_) are public.
    # A letter, digit or "_" before the prefix stops a match. A "-" stops it
    # only before the short prefixes AIza, npm_, hf_, ASIA, hvs., hvb., hvr.,
    # xapp-, xwfp-, xoxe and SG.: the longer ones match after "-", as in
    # x-sk_live_ or a removed diff line. A token right after another token
    # is found by the scan for tokens next to each other (_token_runs).
    SecretPattern(
        "stripe-key",
        re.compile(r"[rs]k_(?<![A-Za-z0-9_][rs]k_)(?:live|test)_[0-9A-Za-z]{24,}"),
        starts=("sk_live_", "sk_test_", "rk_live_", "rk_test_"),
    ),
    # Stripe documents only the sk_org prefix of organization keys, so one
    # short segment such as live_ may come before the body.
    SecretPattern(
        "stripe-key",
        re.compile(
            r"sk_org_(?<![A-Za-z0-9_]sk_org_)(?:[0-9A-Za-z]{1,10}_)?[0-9A-Za-z]{24,}"
        ),
        starts=("sk_org_",),
    ),
    # Some webhook secrets are base64, so "+", "/" and "=" are part of them.
    SecretPattern(
        "stripe-webhook-secret",
        re.compile(r"whsec_(?<![A-Za-z0-9_]whsec_)[0-9A-Za-z+/]{32,}={0,2}"),
        starts=("whsec_",),
    ),
    SecretPattern(
        "google-api-key",
        re.compile(r"AIza(?<![A-Za-z0-9_-]AIza)[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])"),
        starts=("AIza",),
    ),
    # The prefixes in GitLab's token prefix table. "-" may come before them
    # so instance prefixes such as acme-glpat- match. CI/CD job tokens can be
    # JWTs. Routable tokens end in .<9>, versioned ones in .<2>.<9>.
    SecretPattern(
        "gitlab-token",
        re.compile(
            r"gl(?<![A-Za-z0-9_]gl)"
            r"(?:pat|ptt|dt|rtr?|rct|cbt|ft|imt|agent|oas|soat|ffct|wt)-"
            r"(?:eyJ[0-9A-Za-z_-]{10,}\.eyJ[0-9A-Za-z_-]{10,}\.[0-9A-Za-z_-]{20,}"
            r"|[0-9A-Za-z_-]{20,}(?:(?:\.[0-9a-z]{2})?\.[0-9a-z]{9}(?![0-9A-Za-z_]))?)"
        ),
        starts=tuple(
            "gl" + kind + "-"
            for kind in (
                "pat", "ptt", "dt", "rt", "rtr", "rct", "cbt", "ft", "imt", "agent",
                "oas", "soat", "ffct", "wt",
            )
        ),
    ),
    SecretPattern(
        "npm-token",
        re.compile(r"npm_(?<![A-Za-z0-9_-]npm_)[0-9A-Za-z]{36}(?![0-9A-Za-z])"),
        starts=("npm_",),
    ),
    SecretPattern(
        "huggingface-token",
        re.compile(r"hf_(?<![A-Za-z0-9_-]hf_)[0-9A-Za-z]{30,}"),
        starts=("hf_",),
    ),
    SecretPattern(
        "docker-token",
        re.compile(
            r"dckr_(?<![A-Za-z0-9_]dckr_)(?:pat_[A-Za-z0-9_-]{27}|oat_[A-Za-z0-9_-]{32})(?![A-Za-z0-9_-])"
        ),
        starts=("dckr_pat_", "dckr_oat_"),
    ),
    SecretPattern(
        "aws-access-key",
        re.compile(r"ASIA(?<![A-Za-z0-9_-]ASIA)[0-9A-Z]{16}"),
        starts=("ASIA",),
    ),
    SecretPattern(
        "vault-token",
        re.compile(r"hv(?<![A-Za-z0-9_-]hv)[sbr]\.[A-Za-z0-9_-]{24,}"),
        starts=("hvs.", "hvb.", "hvr."),
    ),
    # Slack app-level, workflow, rotating app-level (xoxe.xapp-) and refresh
    # (xoxe-) tokens. All but the workflow ones need a digit after the prefix,
    # as in xapp-1-, which keeps names such as xapp-frame-python.
    # The xoxe pattern runs first, so xapp- does not leave "xoxe." behind.
    SecretPattern(
        "slack-token",
        re.compile(
            r"xoxe(?<![A-Za-z0-9_-]xoxe)(?:\.xapp)?-[0-9]-[A-Za-z0-9-]{20,}"
        ),
        starts=("xoxe-", "xoxe.xapp-"),
    ),
    SecretPattern(
        "slack-token",
        re.compile(r"xapp-(?<![A-Za-z0-9_-]xapp-)[0-9]-[A-Za-z0-9-]{20,}"),
        starts=("xapp-",),
    ),
    SecretPattern(
        "slack-token",
        re.compile(r"xwfp-(?<![A-Za-z0-9_-]xwfp-)[A-Za-z0-9-]{20,}"),
        starts=("xwfp-",),
    ),
    SecretPattern(
        "pypi-token",
        re.compile(r"pypi-(?<![A-Za-z0-9_]pypi-)AgE[0-9A-Za-z_-]{50,}"),
        starts=("pypi-AgE",),
    ),
    SecretPattern(
        "sendgrid-key",
        re.compile(
            r"SG(?<![A-Za-z0-9_-]SG)\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
        ),
        literal="SG.",
        starts=("SG.",),
    ),
    SecretPattern(
        "anthropic-key", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"), starts=("sk-ant-",)
    ),
    # The lookbehind sits after "sk-" so the regex keeps its literal prefix.
    SecretPattern(
        "openai-key",
        re.compile(
            r"sk-(?<![A-Za-z0-9_-]sk-)(?:proj|svcacct|admin|None)-[A-Za-z0-9_-]{20,}"
        ),
        starts=("sk-proj-", "sk-svcacct-", "sk-admin-", "sk-None-"),
    ),
    SecretPattern("openai-key", re.compile(r"sk-[a-zA-Z0-9]{20,}"), starts=("sk-",)),
    SecretPattern(
        "github-token",
        re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"),
        starts=("ghp_", "gho_", "ghu_", "ghs_", "ghr_"),
    ),
    SecretPattern(
        "github-token", re.compile(r"github_pat_[a-zA-Z0-9_]{22,}"), starts=("github_pat_",)
    ),
    SecretPattern(
        "slack-token",
        re.compile(r"xox[bpras]-[a-zA-Z0-9\-]{10,}"),
        starts=("xoxb-", "xoxp-", "xoxr-", "xoxa-", "xoxs-"),
    ),
    SecretPattern("aws-access-key", re.compile(r"AKIA[0-9A-Z]{16}"), starts=("AKIA",)),
    SecretPattern(
        "bearer-token", re.compile(r"Bearer\s+[a-zA-Z0-9\-._~+/]+=*"), starts=("Bearer",)
    ),
    SecretPattern(
        "connection-string",
        re.compile(r"(postgres|mysql|mongodb|redis|amqp)://[^\s]+"),
        starts=("postgres://", "mysql://", "mongodb://", "redis://", "amqp://"),
    ),
    SecretPattern(
        "basic-auth", _BASIC_AUTH, literal="://", hide=_basic_auth_hidden
    ),
    SecretPattern("api-key", re.compile(r"key-[a-zA-Z0-9]{16,}"), starts=("key-",)),
    SecretPattern("token", re.compile(r"token-[a-zA-Z0-9]{16,}"), starts=("token-",)),
    SecretPattern("jwt", _JWT, hide=_jwt_hidden, starts=("eyJ",)),
    _HEX_TOKEN,
    # These run last, so a token with a pattern of its own keeps that marker.
    SecretPattern(
        "sensitive", _URL_REST, literal="://", hide=_url_parameters_hidden
    ),
    SecretPattern("sensitive", _HEADER_OPTION, hide=_header_option_hidden),
    # A value that a pattern above redacted whole keeps its marker. One it
    # redacted in part gets this marker, as in a URL parameter.
    _AssignmentPattern("sensitive", _ASSIGNMENT),
]


# Tokens next to each other.
#
# A token can sit right after another one, as when two values are printed
# with nothing between them. The patterns run one after another and each one
# checks the characters around a match, so the second token, or part of it,
# can stay visible. Its prefix follows a letter or digit of the first token,
# which a left boundary rejects. A token of fixed length, as of npm_, is
# followed by the first character of the second token, which its right
# boundary rejects. Or a long body, as of hf_, runs into the prefix of the
# second token and stops at a character it does not allow.
#
# redact_value hides the union of two things, both read on the input: what
# the patterns hide, and the tokens of each run of tokens next to each other.
# _token_runs finds the runs. The first token of a run starts where its own
# pattern lets it, each next one starts where the one before it ends, and the
# last one ends where its own pattern lets it. _redact_tracked runs the
# patterns as they run without runs, and notes the input text behind each
# marker. _with_runs then builds the output: a stretch of hidden input with no
# run token in it keeps the markers of the patterns, and one with a run token
# gets one marker for each token and each marker of the patterns that reaches
# past those before it. So a run can only hide more, and a scan that misses
# a run hides what the patterns hide. Text shorter than _SHORTEST_RUN, or
# where no prefix follows a character a token can end with and no hex
# character follows a token with a right boundary, holds no run and goes
# through the patterns alone.

# Bearer tokens and connection strings count as tokens too. basic-auth has no
# prefix: it is not read.
_STARTS = frozenset(start for secret in SECRET_PATTERNS for start in secret.starts)
# The prefixes with no shorter prefix at their start: every token with a
# prefix starts with one of them.
_FIRST_STARTS = tuple(
    sorted(
        start
        for start in _STARTS
        if not any(other != start and start.startswith(other) for other in _STARTS)
    )
)
# The texts searched for to find them: one search costs about the same for
# any text, so prefixes with the same first two characters share one, as do
# connection strings, by their "://". Each is (text, the texts before or at
# it that one of its prefixes needs, (prefix, offset of the text in it, index
# in _FIRST_STARTS) for each prefix).
def _anchors() -> tuple[tuple[str, tuple[str, ...], tuple[tuple[str, int, int], ...]], ...]:
    groups: dict[str, list[tuple[str, int]]] = {}
    for kind, first in enumerate(_FIRST_STARTS):
        groups.setdefault("://" if "://" in first else first[:2], []).append((first, kind))
    anchors = []
    for key, members in sorted(groups.items()):
        if key == "://":
            anchor = key
            # The last letter of the scheme.
            needs = tuple(sorted({first[first.index(key) - 1] + key for first, _ in members}))
        else:
            anchor = os.path.commonprefix([first for first, _ in members])
            needs = tuple(first for first, _ in members)
        anchors.append(
            (anchor, needs, tuple((first, first.index(anchor), kind) for first, kind in members))
        )
    return tuple(anchors)


_ANCHORS = _anchors()
# The prefixes that a token with a right boundary starts with. A hex string
# after such a token can keep it from ending.
_RIGHT_STARTS = frozenset(
    first
    for first in _FIRST_STARTS
    for secret in SECRET_PATTERNS
    if "(?![" in secret.pattern.pattern and any(s.startswith(first) for s in secret.starts)
)
# The characters a token can end with. A connection string can end with
# any other one too, but it takes every token after it.
_TOKEN_END = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.+/=~"
)
_HEX_DIGITS = "0123456789abcdef"
_HEX_CHARS = frozenset(_HEX_DIGITS)
# The first part of a JWT, alone or in a GitLab token, runs to its first ".".
_JWT_PART = re.compile(r"[0-9A-Za-z_-]*")


def _without_groups(source: str, opening: str, closing: str) -> str:
    """Return a regex source without each group that starts with opening.

    A group ends at the first closing after its opening: the lookarounds of
    the token patterns hold no parentheses.
    """
    while (start := source.find(opening)) >= 0:
        end = source.index(closing, start + len(opening)) + len(closing)
        source = source[:start] + source[end:]
    return source


def _hex_start(text: str, low: int, end: int) -> int:
    """Return where the run of hex digits that ends at end starts, not before low."""
    chunk = text[low:end]
    return end - (len(chunk) - len(chunk.rstrip(_HEX_DIGITS)))


@dataclass(frozen=True, eq=False)
class _Token:
    """A token pattern as the scan for tokens next to each other reads it.

    ``core`` is the pattern without its left boundary and ``loose`` without
    either boundary. ``before`` matches a character before the start that
    stops a match, or is None. ``bounded`` is set when a match has a fixed
    length or a short range of lengths, and ``fixed`` when each match from
    a place has one length. ``longest`` is the length of its longest
    prefix. ``first_part`` and ``recordable`` say which span of a match
    recorded gives: see there.
    """

    secret: SecretPattern
    order: int
    core: re.Pattern[str]
    loose: re.Pattern[str]
    before: re.Pattern[str] | None
    bounded: bool
    fixed: bool
    longest: int
    first_part: re.Pattern[str] | None
    recordable: bool

    @classmethod
    def of(cls, secret: SecretPattern, order: int) -> _Token:
        source = secret.pattern.pattern
        core = _without_groups(source, "(?<![", ")")
        loose = _without_groups(core, "(?![", "])")
        before = None
        lookbehind = source.find("(?<![")
        if lookbehind >= 0:
            before = re.compile(source[lookbehind + 4 : source.index("]", lookbehind + 5) + 1])
        # A repeat with no upper limit: {n,}, or + or * after a class or a group.
        bounded = re.search(r"\{\d+,\}|[)\]][+*]", loose) is None
        # Every repeat is {n} and there is no choice: the length is fixed.
        fixed = re.search(r"[?*+|]|\{\d+,", loose) is None
        longest = max(map(len, secret.starts), default=0)
        # A JWT, alone or in a GitLab token, has parts that end at a ".": a
        # JWT that starts in a later part can run further. A Bearer value
        # follows white space, which a value never holds: a Bearer token
        # that starts in a value can only start at its end, and can run
        # further. Any other body is one repeated set of characters.
        first_part = _JWT_PART if "\\.eyJ" in loose else None
        recordable = "\\s+" not in loose
        return cls(
            secret,
            order,
            re.compile(core),
            re.compile(loose),
            before,
            bounded,
            fixed,
            longest,
            first_part,
            recordable,
        )

    def holds(self, match: re.Match[str] | None) -> bool:
        """Check that a match of one of the regexes is a token."""
        if match is None:
            return False
        hide = self.secret.hide
        if hide is None:
            return match.end() > match.start()
        return match.end() > match.start() and bool(hide(match))

    def starts_at(self, text: str, pos: int) -> bool:
        """Check that the character before pos lets a token start at pos."""
        return self.before is None or pos == 0 or self.before.match(text, pos - 1) is None

    def recorded(self, text: str, match: re.Match[str]) -> tuple[int, int] | None:
        """Return a span of match where a later match ends no later.

        A match of this pattern from a later place in the span, with its
        own prefix in the span, ends where match ends or sooner, or is no
        token: it reads the same characters, or stops at one of the prefix
        of match that its body does not take. For
        a body of one repeated set of characters the span is the match.
        For a JWT it is the first part. A GitLab token whose body is a JWT
        can start in the first part of one whose body is not and end later.
        The scan then misses it, but finds the JWT in it on its own. None
        means no such span is known. The scan uses the span only to skip
        places, so a wrong span can cost a run but cannot show a secret.
        """
        if not self.recordable:
            return None
        if self.first_part is not None:
            return match.start(), self.first_part.match(text, match.start()).end()
        return match.span()


@dataclass(frozen=True)
class _TokenTables:
    """The token patterns as the scan reads them.

    ``by_start`` holds, for each of _FIRST_STARTS, the tokens that start
    with it, in the order the patterns run: each with its prefixes, or None
    when that start is one of them. ``right`` holds, for each of
    _RIGHT_STARTS, the tokens with a right boundary that start with it.
    """

    tokens: tuple[_Token, ...]
    hex: _Token
    by_start: tuple[tuple[tuple[_Token, tuple[str, ...] | None], ...], ...]
    right: dict[str, tuple[_Token, ...]]


@functools.cache
def _token_tables() -> _TokenTables:
    """Build the tables on first use: most texts never need them."""
    tokens = tuple(
        _Token.of(secret, order)
        for order, secret in enumerate(SECRET_PATTERNS)
        if secret.starts or secret is _HEX_TOKEN
    )
    by_start = tuple(
        tuple(
            (token, None if first in token.secret.starts else token.secret.starts)
            for token in tokens
            if any(start.startswith(first) for start in token.secret.starts)
        )
        for first in _FIRST_STARTS
    )
    right = {
        first: tuple(
            token
            for token in tokens
            if token.core.pattern != token.loose.pattern
            and any(start.startswith(first) for start in token.secret.starts)
        )
        for first in _RIGHT_STARTS
    }
    hex_token = next(token for token in tokens if token.secret is _HEX_TOKEN)
    return _TokenTables(tokens, hex_token, by_start, right)


def _hex_after(text: str, pos: int, tokens: tuple[_Token, ...]) -> bool:
    """Check that a hex character follows one of tokens at pos."""
    for token in tokens:
        if text.startswith(token.secret.starts, pos):
            match = token.loose.match(text, pos)
            if match is not None and match.end() < len(text) and text[match.end()] in _HEX_CHARS:
                return True
    return False


def _token_places(text: str) -> tuple[list[int], list[int]] | None:
    """Return each place in text where a prefix of a token starts, in order.

    With the places comes the index in _FIRST_STARTS of the start at each.
    None means no token in text can touch a token before it: no prefix
    follows a character a token can end with, and no hex character follows
    a token with a right boundary. Such a text holds no run.
    """
    found: list[int] = []
    touching = False
    kinds = len(_FIRST_STARTS)
    for anchor, needs, members in _ANCHORS:
        lead = len(needs[0]) - len(anchor) if anchor == "://" else 0
        at = text.find(anchor)
        while at >= 0:
            if at < lead or not text.startswith(needs, at - lead):
                at = text.find(anchor, at + 1)
                continue
            for first, offset, kind in members:
                pos = at - offset
                if pos < 0 or not text.startswith(first, pos):
                    continue
                found.append(pos * kinds + kind)
                if not touching:
                    if pos and text[pos - 1] in _TOKEN_END:
                        touching = True
                    elif first in _RIGHT_STARTS:
                        touching = _hex_after(text, pos, _token_tables().right[first])
                # The prefixes hold no shorter prefix: no other one starts here.
                break
            at = text.find(anchor, at + 1)
    if not touching:
        return None
    found.sort()
    return [value // kinds for value in found], [value % kinds for value in found]


def _inside(last: tuple[int, int] | None, place: int, token: _Token) -> bool:
    """Check that a match of token at place ends no later than a recorded one.

    last is the span that _Token.recorded gave for that match, or None.
    place must come after its start and leave room for a prefix before its
    end. A pattern of fixed length or a short range of lengths ends later
    from a later place, so it never counts.
    """
    return (
        last is not None
        and not token.bounded
        and last[0] < place
        and place + token.longest <= last[1]
    )


class _Piece(NamedTuple):
    """A token of a run.

    It spans start to end. own is where it ends with a space before it, or
    None when it cannot end on its own.
    """

    start: int
    end: int
    token: _Token
    own: int | None


def _settled(pieces: list[_Piece]) -> list[_Piece]:
    """Cut a run where one of its tokens would reach past its end alone.

    A token that ends where the next one starts, and would reach further on
    its own, keeps its own end instead, and the run ends there. After that
    cut every token before it ends before the new end, so one pass is enough.
    """
    if pieces:
        end = pieces[-1][1]
        for index, (start, _, token, own) in enumerate(pieces):
            if own is not None and own > end:
                return pieces[:index] + [_Piece(start, own, token, own)]
    return pieces


class _RunScan:
    """Find runs of tokens next to each other in one text."""

    # How many places a token can start at are read inside one token, at
    # most. The token ends on its own after that, which can only give a
    # shorter run, and keeps the scan fast.
    LIMIT = 1024

    def __init__(self, text: str, places: list[int], kinds: list[int]) -> None:
        self.text = text
        self.places = places
        self.kinds = kinds
        self.tables = _token_tables()
        # For each pattern, the span that recorded gave for its last match
        # that was no token or that started no run: a match from inside it is
        # none either and starts none.
        self.seen: dict[_Token, tuple[int, int] | None] = {}

    def tokens_at(self, index: int) -> list[_Token]:
        """Return the token patterns with a prefix at a place, in their order.

        index is the index of the place in places.
        """
        text = self.text
        pos = self.places[index]
        return [
            token
            for token, starts in self.tables.by_start[self.kinds[index]]
            if starts is None or text.startswith(starts, pos)
        ]

    def next_start(self, pos: int) -> tuple[int, _Token] | None:
        """Return the next place at or after pos where a token starts.

        The token's own pattern must let it start there. Its end is not
        checked: the token after it may be what keeps it from ending. A hex
        string counts only where a prefix follows it: no other token can
        touch it, as no prefix is made of hex characters alone.
        """
        text = self.text
        places = self.places
        hex_token = self.tables.hex
        first = bisect.bisect_left(places, pos)
        for index in range(first, len(places)):
            start = places[index]
            if start > pos and text[start - 1] in _HEX_CHARS:
                low = pos if index == first else max(pos, places[index - 1] + 1)
                begin = _hex_start(text, low, start)
                if not _inside(self.seen.get(hex_token), begin, hex_token) and hex_token.holds(
                    hex_token.loose.match(text, begin)
                ):
                    return begin, hex_token
            for token in self.tokens_at(index):
                if not token.starts_at(text, start) or _inside(self.seen.get(token), start, token):
                    continue
                match = token.loose.match(text, start)
                if token.holds(match):
                    return start, token
                if match is not None:
                    self.seen[token] = token.recorded(text, match)
        return None

    def run(self, start: int, token: _Token) -> list[_Piece]:
        """Return the tokens of the run that starts at start.

        A run of one token or none is no run.
        """
        text = self.text
        first = start, token
        first_match = None
        pieces: list[_Piece] = []
        alone = token.secret.pattern
        closed = False
        while True:
            own_match = alone.match(text, start)
            own = own_match.end() if token.holds(own_match) else None
            loose_match = token.loose.match(text, start)
            if not token.holds(loose_match):
                break
            if first_match is None:
                first_match = loose_match
            following = self._next(start, token, alone, own, loose_match.end())
            if following is None:
                if own is not None:
                    pieces.append(_Piece(start, own, token, own))
                    closed = True
                break
            pieces.append(_Piece(start, following[0], token, own))
            start, token = following
            alone = token.core
        if not closed:
            # The last token read cannot end. The run ends at the last token
            # before it that can end on its own.
            while pieces:
                begin, _, piece, own = pieces.pop()
                if own is not None:
                    pieces.append(_Piece(begin, own, piece, own))
                    break
        pieces = _settled(pieces)
        if len(pieces) < 2 and first_match is not None:
            # A match of the same pattern from inside this token starts no
            # run either.
            self.seen[first[1]] = first[1].recorded(text, first_match)
        return pieces

    def _next(
        self, start: int, token: _Token, alone: re.Pattern[str], own: int | None, loose: int
    ) -> tuple[int, _Token] | None:
        """Return where the token after the one at start starts, and its pattern.

        The token at start ends there. That place is the first one up to
        loose, where the token would end with neither boundary, where the
        token can end and another token starts that runs past where the
        token ends: its own end, or loose when it has none. alone is the
        token's regex, own its own end or None.
        """
        text = self.text
        if own == len(text):
            return None
        reach = loose if own is None else own
        # For each pattern, the span that recorded gave for its last match
        # here that did not reach past the token's end, or that started where
        # the token could not end.
        ended: dict[_Token, tuple[int, int] | None] = {}
        places = self.places
        index = bisect.bisect_left(places, start + 1)
        stop = min(len(places), index + self.LIMIT)
        while index < stop and (place := places[index]) <= loose:
            index += 1
            if token.fixed and place < loose:
                # A token of fixed length ends only at loose.
                continue
            ends = None
            if token.bounded:
                # Only a place where the token can end counts. That is quick
                # to see for a token of a short range of lengths.
                ends = self._ends_at(start, place, token, alone)
                if not ends:
                    continue
            for following in self.tokens_at(index - 1):
                if _inside(ended.get(following), place, following):
                    continue
                match = following.loose.match(text, place)
                if match is None:
                    continue
                if match.end() > reach and following.holds(match):
                    if ends is None:
                        ends = self._ends_at(start, place, token, alone)
                    if ends:
                        return place, following
                ended[following] = following.recorded(text, match)
        # A hex string has no prefix. It can follow a token of fixed length
        # whose end it keeps from matching.
        if own is None or own < loose:
            hex_token = self.tables.hex
            if hex_token.loose.match(text, loose) is not None and self._ends_at(
                start, loose, token, alone
            ):
                return loose, hex_token
        return None

    def _ends_at(self, start: int, end: int, token: _Token, alone: re.Pattern[str]) -> bool:
        """Check that the token at start can end at end."""
        cut = alone.match(self.text, start, end)
        return cut is not None and cut.end() == end and token.holds(cut)


# No run is shorter: the shortest tokens, of Bearer tokens and connection
# strings, are 8 characters. Most strings that hooks redact are shorter than
# that or hold no prefix, so they cost one length check or the prefix search.
_SHORTEST_RUN = 16


def _token_runs(text: str, first: bool = False) -> list[list[tuple[int, int, str]]]:
    """Return the runs of tokens next to each other in text, in order.

    A run is two or more tokens, each (start, end, marker kind), where each
    token starts where the one before it ends. first stops at the first run.
    """
    if len(text) < _SHORTEST_RUN:
        return []
    places = _token_places(text)
    if places is None:
        return []
    scan = _RunScan(text, *places)
    runs = []
    pos = 0
    while (found := scan.next_start(pos)) is not None:
        start, token = found
        pieces = scan.run(start, token)
        if len(pieces) < 2:
            # No run starts here, but one can start inside the token.
            pos = start + 1
            continue
        runs.append([(begin, end, piece.secret.kind) for begin, end, piece, _ in pieces])
        if first:
            break
        pos = pieces[-1][1]
    return runs


def _hide_spans(
    output: str, pieces: list[list[int]], spans: list[tuple[int, int]], marker: str
) -> tuple[str, list[list[int]]]:
    """Replace each of spans in output with marker, and move the pieces.

    pieces are as _redact_tracked returns them. A span that starts or ends
    inside a piece leaves the rest of that piece, which then stands for no
    input text.
    """
    size = len(marker)
    pieces = list(pieces)
    parts = []
    moved = []
    count = len(pieces)
    index = 0
    last = 0
    # Where output text at last moves to, less last.
    shift = 0

    def input_at(pos: int) -> int:
        # pos is in no piece: the input moves with the piece before it.
        if index == 0:
            return pos
        _, stop, _, high = pieces[index - 1]
        return pos - stop + high

    for start, end in spans:
        while index < count and pieces[index][1] <= start:
            begin, stop, low, high = pieces[index]
            moved.append([begin + shift, stop + shift, low, high])
            index += 1
        if index < count and pieces[index][0] < start:
            begin, _, low, _ = pieces[index]
            moved.append([begin + shift, start + shift, low, low])
            low_input = low
        else:
            low_input = input_at(start)
        while index < count and pieces[index][1] <= end:
            index += 1
        if index < count and pieces[index][0] < end:
            _, stop, _, high = pieces[index]
            pieces[index] = [end, stop, high, high]
            high_input = high
        else:
            high_input = input_at(end)
        parts += (output[last:start], marker)
        moved.append([start + shift, start + shift + size, low_input, high_input])
        shift += size - (end - start)
        last = end
    while index < count:
        begin, stop, low, high = pieces[index]
        moved.append([begin + shift, stop + shift, low, high])
        index += 1
    parts.append(output[last:])
    return "".join(parts), moved


def _redact_tracked(text: str) -> tuple[str, list[list[int]]]:
    """Redact text with the text patterns alone, and note what they hide.

    Returns the output, which is what redact_value gives for a text with no
    run, and its pieces of inserted text in order, each [start, end, input
    start, input end]: where the piece is in the output, and the input it
    hides. The output between two pieces is input text. A piece that hides
    no input is what is left of a marker that a later pattern hid in part.
    """
    output = text
    pieces: list[list[int]] = []
    for secret in SECRET_PATTERNS:
        spans = secret.hidden(output)
        if spans:
            output, pieces = _hide_spans(output, pieces, spans, redaction_marker(secret.kind))
    return output, pieces


def _with_runs(
    text: str, output: str, pieces: list[list[int]], runs: list[list[tuple[int, int, str]]]
) -> str:
    """Return the output of the patterns with the tokens of runs hidden too.

    A stretch of input that the patterns or a run token hide, up to the next
    character that neither hides, becomes markers. With no run token in it,
    those are the markers of the patterns, as they are. With one, each run
    token and each marker of the patterns in it is read in order of where its
    input starts, the longer one first and a marker of the patterns before a
    run token of the same input: it gets its marker when it reaches past all
    read before it.
    """
    tokens = [token for run in runs for token in run]
    hidden = sorted(
        [(low, high, False) for _, _, low, high in pieces if low < high]
        + [(start, end, True) for start, end, _ in tokens]
    )
    stretches: list[list] = []
    for start, end, is_token in hidden:
        if stretches and start <= stretches[-1][1]:
            stretch = stretches[-1]
            stretch[1] = max(stretch[1], end)
            stretch[2] = stretch[2] or is_token
        else:
            stretches.append([start, end, is_token])
    parts = []
    pos = 0
    index = 0
    count = len(pieces)
    next_token = 0
    for low_stretch, high_stretch, has_token in stretches:
        # A piece that hides no input before the stretch stays where it is.
        while index < count and pieces[index][2] < low_stretch:
            begin, stop, low, _ = pieces[index]
            parts += (text[pos:low], output[begin:stop])
            pos = low
            index += 1
        parts.append(text[pos:low_stretch])
        first = index
        while index < count and pieces[index][3] <= high_stretch:
            index += 1
        if not has_token:
            parts.append(output[pieces[first][0] : pieces[index - 1][1]])
        else:
            read = [
                (low, high, 0, output[begin:stop])
                for begin, stop, low, high in pieces[first:index]
                if low < high
            ]
            while next_token < len(tokens) and tokens[next_token][0] < high_stretch:
                start, end, kind = tokens[next_token]
                read.append((start, end, 1, redaction_marker(kind)))
                next_token += 1
            read.sort(key=lambda item: (item[0], -item[1], item[2]))
            reach = low_stretch
            for _, end, _, marker in read:
                if end > reach:
                    parts.append(marker)
                    reach = end
        pos = high_stretch
    while index < count:
        begin, stop, low, _ = pieces[index]
        parts += (text[pos:low], output[begin:stop])
        pos = low
        index += 1
    parts.append(text[pos:])
    return "".join(parts)


def _plain_key(key: str) -> str:
    """Return a key name without case, "_" and "-"."""
    return key.lower().strip().replace("-", "").replace("_", "")


_PLAIN_SENSITIVE_KEYS = frozenset(map(_plain_key, SENSITIVE_KEYS))
_PLAIN_SENSITIVE_SUFFIXES = tuple(sorted(_PLAIN_SENSITIVE_KEYS))


def _is_sensitive_key(key: str) -> bool:
    """Check if a key name suggests its value is a secret."""
    return _plain_key(key) in _PLAIN_SENSITIVE_KEYS


def _contains_secret(value: str) -> bool:
    """Check if a string value matches any secret pattern.

    It agrees with redact_value: True exactly when that changes the value.
    """
    return any(secret.found_in(value) for secret in SECRET_PATTERNS) or bool(
        _token_runs(value, first=True)
    )


def redact_value(value: str) -> str:
    """Redact secrets from a string value.

    Replaces matched patterns with typed redaction markers inline. The
    tokens of a run of tokens next to each other are hidden too: see
    "Tokens next to each other" above. Without such a run, the output is
    that of the patterns alone.
    """
    runs = _token_runs(value)
    if not runs:
        redacted = value
        for secret in SECRET_PATTERNS:
            redacted = secret.redact(redacted)
        return redacted
    output, pieces = _redact_tracked(value)
    return _with_runs(value, output, pieces, runs)


def redact_data(data: Any, parent_key: str = "") -> Any:
    """Recursively redact secrets from event data.

    Handles dicts, lists, and string values. Every string under a sensitive
    key is redacted, however deep it sits.
    """
    return _redact_data(data, parent_key, _is_sensitive_key(parent_key))


def _redact_data(data: Any, parent_key: str, sensitive: bool) -> Any:
    if isinstance(data, dict):
        result = {}
        for k, v in data.items():
            # The compliance-report authorization evidence contract includes
            # a policy content digest. Preserve only that exact namespaced,
            # schema-validated digest shape; arbitrary 64-character values
            # remain covered by the ordinary hex-token redactor.
            is_authorization_policy_digest = (
                parent_key == "agent_trace_authorization"
                and data.get("schema") == "agent-strace-authorization/v1"
                and k == "policy_sha256"
                and isinstance(v, str)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", v) is not None
            )
            if is_authorization_policy_digest:
                result[k] = v
            else:
                result[k] = _redact_data(v, k, sensitive or _is_sensitive_key(k))
        return result

    if isinstance(data, list):
        return [_redact_data(item, parent_key, sensitive) for item in data]

    if isinstance(data, str):
        if sensitive:
            return redaction_marker("sensitive")
        if _contains_secret(data):
            return redact_value(data)
        return data

    return data


def contains_redaction_marker(data: Any) -> bool:
    """Return True when data contains an existing redaction marker."""
    if isinstance(data, dict):
        return any(contains_redaction_marker(v) for v in data.values())
    if isinstance(data, list):
        return any(contains_redaction_marker(item) for item in data)
    if isinstance(data, str):
        return "[REDACTED" in data
    return False


def redact_data_with_status(data: Any) -> tuple[Any, bool]:
    """Return redacted data and whether redaction is present."""
    redacted = redact_data(data)
    return redacted, redacted != data or contains_redaction_marker(redacted)


def redaction_enabled(default: bool = True) -> bool:
    """Return whether automatic secret redaction should run."""
    for name in _NO_REDACT_ENV_VARS:
        if os.environ.get(name, "").lower() in ("1", "true", "yes"):
            return False
    return default
