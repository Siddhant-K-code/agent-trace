"""Mask patient and financial identifiers in what the hooks record.

Off unless the ``masking`` section of the project config file (see
capture_settings.py) or ``AGENT_STRACE_MASK_PII=1`` turns it on::

    masking:
      identifiers: [finance, health, india]
      patterns:
        mrn: 'MRN[- ]?[0-9]{6,8}'
      fixture_paths:
        - tests/fixtures/**

Each match becomes a tag such as ``[ID:iban:3fa9c2d1]``. The suffix is the start
of an HMAC-SHA256 of the kind and the value, with a key that stays on this
machine, so one value always has one tag and the tag does not give it away.

The hooks mask after secret redaction and before they cut a tool result. Masking
fails closed: when the settings, a pattern or the key cannot be used,
:class:`MaskingError` says why, and the hook records no content for the event.
"""

from __future__ import annotations

import bisect
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from .capture_settings import (
    CONFIG_FILES,
    MASK_ENV,
    MaskingError,
    config_lines,
    masking_env,
    masking_root,
    read_config,
    yaml_pair,
    yaml_section_lines,
)
from .tickets import _yaml_value, yaml_string_list

if TYPE_CHECKING:
    # Hooks load this module, and argparse is slow to import.
    import argparse

KEY_FILE_NAME = "mask.key"
MAX_PATTERNS = 20
MAX_PATTERN_CHARS = 200
MAX_FIXTURE_PATHS = 100
# Agents stop a hook after as little as 3 seconds, and then nothing is recorded.
MATCH_TIMEOUT = 2.0
KEY_TIMEOUT = 1.0

# Why identifiers could not be masked. The words are fixed: a pattern or a part
# of the config file can hold the value it was written for.
ERROR_CONFIG = "config_unusable"
ERROR_PACK = "unknown_pack"
ERROR_PATTERN = "invalid_pattern"
ERROR_MATCH = "pattern_failed"
ERROR_KEY = "key_unavailable"

TAG_RE = re.compile(r"\[ID:[a-z][a-z0-9_]{0,31}:[0-9a-f]{8}(?::fixture)?\]")


# ---------------------------------------------------------------------------
# Detectors
# ---------------------------------------------------------------------------

# An identifier is not part of a longer word or number, or of a decimal
# fraction. JSON inside a string has its line ends as the two characters "\n",
# so that "n" is not a letter before it.
# The same goes for the end of a terminal colour code, "\x1b[31m", and for a
# character in a URL, "%20". A number can be printed as a float, "123.0".
_BEFORE = r"(?:(?<![0-9A-Za-z])|(?<=\\[nrt])|(?<=[0-9;\[]m)|(?<=%[0-9A-Fa-f]{2}))(?<![0-9]\.)"
_AFTER = r"(?![0-9A-Za-z]|\.(?!0+(?![0-9]))[0-9])"
# What can stand between groups: a space, also one that does not break, or a dash.
_GAP = "[ \u00a0\u202f-]"


def _digits(text: str) -> list[int]:
    return [int(char) for char in text if char.isdigit()]


def _luhn(digits: Sequence[int]) -> bool:
    doubled = (sum(divmod(2 * digit, 10)) for digit in digits[-2::-2])
    return (sum(digits[-1::-2]) + sum(doubled)) % 10 == 0


def _is_card(value: str) -> bool:
    digits = _digits(value)
    number = "".join(map(str, digits))
    size = len(digits)
    two, three, four = int(number[:2]), int(number[:3]), int(number[:4])
    known = (
        (number[0] == "4" and size in (13, 16, 19))
        or ((51 <= two <= 55 or 2221 <= four <= 2720) and size == 16)
        or (two in (34, 37) and size == 15)
        # Discover, JCB, UnionPay, RuPay and Mir, then Diners Club, then Maestro.
        or ((two in (60, 62, 65, 81, 82) or three == 508 or 644 <= three <= 649 or 3528 <= four <= 3589
             or 2200 <= four <= 2204) and 16 <= size <= 19)
        or ((300 <= three <= 305 or two in (36, 38, 39)) and 14 <= size <= 19)
        or four in (5018, 5020, 5038, 5893, 6304, 6759, 6761, 6762, 6763)
    )
    return known and _luhn(digits)


def _is_aba(value: str) -> bool:
    digits = _digits(value)
    first = digits[0] * 10 + digits[1]
    known = first <= 12 or 21 <= first <= 32 or 61 <= first <= 72 or first == 80
    weights = (3, 7, 1) * 3
    return known and any(digits) and sum(w * d for w, d in zip(weights, digits)) % 10 == 0


def _is_npi(value: str) -> bool:
    return _luhn([8, 0, 8, 4, 0, *_digits(value)])


def _is_nhs(value: str) -> bool:
    digits = _digits(value)
    check = 11 - sum((10 - place) * digit for place, digit in enumerate(digits[:9])) % 11
    return len(set(digits)) > 1 and check % 11 == digits[9]


_VERHOEFF_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9), (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6), (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8), (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2), (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4), (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_VERHOEFF_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9), (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2), (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0), (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5), (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)


def _is_aadhaar(value: str) -> bool:
    check = 0
    for place, digit in enumerate(reversed(_digits(value))):
        check = _VERHOEFF_D[check][_VERHOEFF_P[place % 8][digit]]
    return check == 0


# The length of an IBAN in each country of the SWIFT IBAN registry.
_IBAN_LENGTHS = {
    "AD": 24, "AE": 23, "AL": 28, "AT": 20, "AZ": 28, "BA": 20, "BE": 16, "BG": 22, "BH": 22,
    "BI": 27, "BR": 29, "BY": 28, "CH": 21, "CR": 22, "CY": 28, "CZ": 24, "DE": 22, "DJ": 27,
    "DK": 18, "DO": 28, "EE": 20, "EG": 29, "ES": 24, "FI": 18, "FK": 18, "FO": 18, "FR": 27,
    "GB": 22, "GE": 22, "GI": 23, "GL": 18, "GR": 27, "GT": 28, "HN": 28, "HR": 21, "HU": 28,
    "IE": 22, "IL": 23, "IQ": 23, "IS": 26, "IT": 27, "JO": 30, "KW": 30, "KZ": 20, "LB": 28,
    "LC": 32, "LI": 21, "LT": 20, "LU": 20, "LV": 21, "LY": 25, "MC": 27, "MD": 24, "ME": 22,
    "MK": 19, "MN": 20, "MR": 27, "MT": 31, "MU": 30, "NI": 28, "NL": 18, "NO": 15, "OM": 23,
    "PK": 24, "PL": 28, "PS": 29, "PT": 25, "QA": 29, "RO": 24, "RS": 22, "RU": 33, "SA": 24,
    "SC": 31, "SD": 18, "SE": 24, "SI": 19, "SK": 24, "SM": 27, "SO": 23, "ST": 25, "SV": 28,
    "TL": 23, "TN": 24, "TR": 26, "UA": 29, "VA": 22, "VG": 24, "XK": 20, "YE": 30,
}
# _BEFORE is slow to look for at each place, so it is checked only where the rest matches.
_STARTS = re.compile(_BEFORE)
_IBAN_START = re.compile(r"([A-Za-z]{2})[0-9]{2}")
_IBAN_REST = {
    # The characters after the first four, with at most one gap before each.
    size: re.compile(r"(?:%s?[0-9A-Za-z]){%d}%s" % (_GAP, size - 4, _AFTER))
    for size in set(_IBAN_LENGTHS.values())
}


def _iban_spans(text: str) -> Iterable[tuple[int, int]]:
    for start in _IBAN_START.finditer(text):
        size = _IBAN_LENGTHS.get(start[1].upper())
        if size and not _STARTS.match(text, start.start()):
            continue
        rest = _IBAN_REST[size].match(text, start.end()) if size else None
        if rest is None:
            continue
        value = re.sub(_GAP, "", text[start.start():rest.end()]).upper()
        if int("".join(str(int(char, 36)) for char in value[4:] + value[:4])) % 97 == 1:
            yield start.start(), rest.end()


_IN_PAN = re.compile(r"[A-Z]{3}[ABCFGHJLPT][A-Z][0-9]{4}[A-Z]" + _AFTER)


def _in_pan_spans(text: str) -> Iterable[tuple[int, int]]:
    for match in _IN_PAN.finditer(text):
        if _STARTS.match(text, match.start()):
            yield match.span()


def _spans(valid: Callable[[str], bool], *shapes: str) -> Callable[[str], Iterable[tuple[int, int]]]:
    """Return a finder of the *shapes*, each searched on its own, that pass *valid*.

    ``~`` in a shape is a gap, the same one each time. The search goes on right
    after the start of each match, so "2027" in front of a grouped card number
    does not hide it.
    """
    patterns = []
    for shape in shapes:
        first, gap, rest = shape.partition("~")
        shape = first + (f"(?P<gap>{_GAP})" + rest.replace("~", "(?P=gap)") if gap else "")
        patterns.append(re.compile(f"{_BEFORE}(?=(?P<value>{shape}){_AFTER})"))

    def find(text: str) -> Iterable[tuple[int, int]]:
        for pattern in patterns:
            for match in pattern.finditer(text):
                if valid(match["value"]):
                    yield match.span("value")

    return find


# Where a number of nine or more digits can be, with what is right after it.
_NUMBER_AREA = re.compile(f"[0-9][0-9{_GAP[1:-1]}]{{7,}}[0-9]" + r"(?=(\.[0-9]*|[0-9A-Za-z])?)")
# _BEFORE looks at up to three characters.
_BEFORE_CHARS = 3


def _number_areas(text: str) -> tuple[str, list[int], list[int]]:
    """Return the parts of *text* that can hold a long number, one on each line.

    Most text has few of them, and to search only there is much faster. The
    lists say where each part starts in the lines and in *text*.
    """
    parts, starts, text_starts = [], [], []
    size = 0
    for area in _NUMBER_AREA.finditer(text):
        start = max(area.start() - _BEFORE_CHARS, 0)
        part = text[start:max(area.end(), area.end(1))]
        parts.append(part)
        starts.append(size)
        text_starts.append(start)
        size += len(part) + 1
    return "\n".join(parts), starts, text_starts


class _Detector(NamedTuple):
    kind: str
    find: Callable[[str], Iterable[tuple[int, int]]]
    # Whether it is a number, so that it can only be in a number area.
    number: bool = True


PACKS: dict[str, tuple[_Detector, ...]] = {
    "finance": (
        _Detector("iban", _iban_spans, number=False),
        _Detector("card", _spans(
            _is_card,
            r"[0-9]{13,19}",
            # Cards are printed in groups of four, or as 4-6-5 and 4-6-4.
            r"[0-9]{4}~[0-9]{4}~[0-9]{4}~[0-9]{4}",
            r"[0-9]{4}~[0-9]{4}~[0-9]{4}~[0-9]{4}~[0-9]{1,3}",
            r"[0-9]{4}~[0-9]{6}~[0-9]{4,5}",
        )),
        _Detector("aba", _spans(_is_aba, r"[0-9]{9}")),
        # The fourth letter says who holds it. There is no check digit.
        _Detector("in_pan", _in_pan_spans, number=False),
    ),
    "health": (
        _Detector("npi", _spans(_is_npi, r"[12][0-9]{9}")),
        _Detector("nhs", _spans(_is_nhs, r"[0-9]{10}", r"[0-9]{3}~[0-9]{3}~[0-9]{4}")),
    ),
    "india": (
        _Detector("aadhaar", _spans(_is_aadhaar, r"[2-9][0-9]{11}", r"[2-9][0-9]{3}~[0-9]{4}~[0-9]{4}")),
    ),
}
_PACK_KINDS = frozenset(detector.kind for pack in PACKS.values() for detector in pack)
_PATTERN_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MaskingSettings:
    """What to mask. ``patterns`` has the name and regular expression of each."""

    packs: tuple[str, ...] = ()
    patterns: tuple[tuple[str, str], ...] = ()
    fixture_paths: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.packs or self.patterns)


_SETTING_KEYS = ("identifiers", "patterns", "fixture_paths")


def load_settings(root: str | Path) -> MaskingSettings:
    """Return the settings in the config files of the folder *root*. They are false when masking is off.

    ``AGENT_STRACE_MASK_PII`` turns on every pack. The config file can add
    patterns to that and cannot turn it off. Raises :class:`MaskingError` when
    masking is asked for and its settings cannot be used.
    """
    section = _read_section(root)
    for key in section:
        if key not in _SETTING_KEYS:
            raise MaskingError(ERROR_CONFIG, "masking: unknown key; use identifiers, patterns or fixture_paths")
    packs = _strings(section.get("identifiers"), "identifiers")
    if unknown := [pack for pack in packs if pack not in PACKS]:
        raise MaskingError(ERROR_PACK, f"masking.identifiers: {len(unknown)} unknown; use {', '.join(PACKS)}")
    if masking_env():
        packs = list(PACKS)
    return MaskingSettings(
        packs=tuple(pack for pack in PACKS if pack in packs),
        patterns=_patterns(section.get("patterns")),
        fixture_paths=tuple(_strings(section.get("fixture_paths"), "fixture_paths")[:MAX_FIXTURE_PATHS]),
    )


def _read_section(root: str | Path) -> dict[str, Any]:
    config = read_config(root)
    first = ""
    section: dict[str, Any] = {}
    if config is not None:
        first, text, is_json = config
        section = _json_section(text) if is_json else _yaml_section(text)
    for name in CONFIG_FILES:
        # read_config says nothing about a file that it cannot read, and it
        # reads only the first one.
        path = Path(root) / name
        if name == first or not os.path.isfile(path):
            continue
        try:
            # Without the byte order mark and the NUL bytes of UTF-16.
            raw = re.sub(rb"[^\x01-\x7f]", b"", path.read_bytes())
        except OSError:
            raise MaskingError(ERROR_CONFIG, f"masking: cannot read {name}") from None
        if not section and re.search(rb"""^\s*[{"']*masking["']?\s*:""", raw, re.MULTILINE):
            raise MaskingError(
                ERROR_CONFIG, f"masking: {name} is too large, not UTF-8, or not the config file that is read",
            )
    return section


def _json_section(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        if "masking" in text:
            raise MaskingError(ERROR_CONFIG, "masking: the config file is not valid JSON") from None
        return {}
    section = data.get("masking") if isinstance(data, dict) else None
    if section is not None and not isinstance(section, dict):
        raise MaskingError(ERROR_CONFIG, "masking: must be an object")
    return section or {}


# The key "masking", and whether the line has a value for it.
_YAML_KEY = re.compile(r"""(?P<indent>[ \t]*)["']?masking["']?[ \t]*:[ \t]*(?P<value>(?!#|(?:~|null)[ \t]*(?:#|$))\S)?""")


def _check_yaml_key(text: str) -> None:
    """Raise when the key is there in a form that yaml_section_lines passes over."""
    inside = False
    for line in config_lines(text):
        # Readers disagree on whether these end a line.
        *_, last = re.split("[\x0b\x0c\x1c-\x1e\x85\u2028\u2029]", line)
        match = _YAML_KEY.match(last)
        if match and (last != line or match["value"] and not match["indent"] or match["indent"] and not inside):
            raise MaskingError(ERROR_CONFIG, "masking: write it at the start of a line, with its keys on the lines below")
        # Below another key, it belongs to that one.
        inside = inside or line[:1] not in ("", " ", "\t", "#", "%") and not line.startswith("---")


def _yaml_section(text: str) -> dict[str, Any]:
    _check_yaml_key(text)
    section: dict[str, Any] = {}
    lead: str | None = None
    key = ""
    for indent, body in yaml_section_lines(text, "masking"):
        lead = indent if lead is None else lead
        pair = yaml_pair(body)
        if indent == lead and not body.startswith("- "):
            if pair is None or pair[0] in section:
                raise MaskingError(ERROR_CONFIG, "masking: expected one 'key: value' for each key")
            key = pair[0]
            section[key] = {} if key == "patterns" else yaml_string_list(text, "masking", key)
            if key == "patterns" and _yaml_value(pair[1]) is not None:
                raise MaskingError(ERROR_CONFIG, "masking.patterns: write each 'name: pattern' on a line below it")
        elif key == "patterns":
            if pair is None or pair[0] in section[key]:
                raise MaskingError(ERROR_CONFIG, "masking.patterns: expected 'name: pattern' with each name once")
            section[key][pair[0]] = _yaml_value(pair[1])
    return section


def _strings(value: object, key: str) -> list[str]:
    items = [] if value is None else [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(item, str) and item for item in items):
        raise MaskingError(ERROR_CONFIG, f"masking.{key}: must be a list of names")
    return items


def _patterns(value: object) -> tuple[tuple[str, str], ...]:
    if value is None:
        return ()
    if not isinstance(value, dict):
        raise MaskingError(ERROR_CONFIG, "masking.patterns: must have a name and a pattern on each line")
    if len(value) > MAX_PATTERNS:
        raise MaskingError(ERROR_PATTERN, f"masking.patterns: more than {MAX_PATTERNS}")
    for number, (name, pattern) in enumerate(value.items(), start=1):
        if not _PATTERN_NAME.fullmatch(name) or name in _PACK_KINDS:
            raise MaskingError(
                ERROR_PATTERN,
                f"masking.patterns: name {number} must be lowercase letters, digits and _, and not one of a pack",
            )
        if not isinstance(pattern, str) or not 0 < len(pattern) <= MAX_PATTERN_CHARS:
            raise MaskingError(
                ERROR_PATTERN,
                f"masking.patterns: pattern {number} must be text in single quotes, up to {MAX_PATTERN_CHARS} characters",
            )
        try:
            re.compile(pattern)
        except (re.error, OverflowError, RecursionError):
            raise MaskingError(
                ERROR_PATTERN, f"masking.patterns: pattern {number} is not a valid regular expression",
            ) from None
    return tuple(value.items())


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------

def key_file() -> Path:
    """Return ``~/.agent-strace/mask.key``, read from HOME on every call."""
    return Path.home() / ".agent-strace" / KEY_FILE_NAME


def load_key(*, create: bool = True) -> bytes:
    """Return the key of the tags. The first use on a machine makes it.

    Raises :class:`MaskingError` when it cannot be read or made.
    """
    from .fileutil import file_lock, private_directory, write_atomic

    path = key_file()
    try:
        key = _read_key(path)
        if key is None and create:
            private_directory(path.parent)
            with file_lock(path, timeout=KEY_TIMEOUT):
                # Another hook can have made it since.
                key = _read_key(path)
                if key is None:
                    key = secrets.token_bytes(32)
                    write_atomic(path, key.hex() + "\n", mode=0o600)
    except (OSError, ValueError, RuntimeError) as exc:
        raise MaskingError(ERROR_KEY, f"cannot use the masking key {KEY_FILE_NAME}: {type(exc).__name__}") from None
    if key is None:
        raise MaskingError(ERROR_KEY, f"there is no masking key {KEY_FILE_NAME} yet; the first masked event makes it")
    return key


def _read_key(path: Path) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if path.is_symlink():
        raise ValueError("a symlink")
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        key = bytes.fromhex(handle.read(200).decode("ascii").strip())
    if len(key) != 32:
        raise ValueError("not a key")
    return key


def _tag(key: bytes, kind: str, value: str, fixture: bool) -> str:
    """Return the tag of *value*. Spaces, dashes and letter case do not count in a pack's kinds."""
    plain = re.sub(_GAP, "", value).upper() if kind in _PACK_KINDS else value
    digest = hmac.new(key, f"{kind}\0{plain}".encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()
    return f"[ID:{kind}:{digest[:8]}{':fixture' if fixture else ''}]"


# ---------------------------------------------------------------------------
# Masking
# ---------------------------------------------------------------------------

class Masker:
    """Masks the identifiers that *settings* name."""

    def __init__(self, settings: MaskingSettings, root: str | Path = ".", cwd: str | Path | None = None) -> None:
        self.settings = settings
        self._root = Path(root)
        self._cwd = Path(root if cwd is None else cwd)
        self._time_left = MATCH_TIMEOUT
        self._detectors = [detector for pack in settings.packs for detector in PACKS[pack]]

    def is_fixture(self, path: object) -> bool:
        """Whether *path* is a file under ``fixture_paths``, after links and ``..``.

        The patterns start at the folder of the config file, *path* where the agent is.
        """
        if not self.settings.fixture_paths or not isinstance(path, str) or not path:
            return False
        try:
            real = os.path.realpath(self._cwd / path)
            inside = os.path.relpath(real, os.path.realpath(self._root)).replace(os.sep, "/")
        except (OSError, ValueError):
            return False
        return any(_glob(pattern).fullmatch(inside) for pattern in self.settings.fixture_paths)

    def mask(self, value: Any, *, fixture: bool = False) -> tuple[Any, bool]:
        """Return *value* with each identifier replaced by its tag, and whether there was one.

        Text is masked at any depth, in the keys of objects too. A number with
        an identifier in it becomes text.
        """
        texts: list[str] = []
        _walk(value, lambda text: texts.append(text) or text)
        found = iter(self._find(texts))
        changed = False

        def replace(text: str) -> str:
            nonlocal changed
            spans = next(found)
            if not spans:
                return text
            changed = True
            parts, last = [], 0
            for start, end, kind in spans:
                parts += (text[last:start], _tag(self._key, kind, text[start:end], fixture))
                last = end
            return "".join((*parts, text[last:]))

        masked = _walk(value, replace)
        return (masked, True) if changed else (value, False)

    @functools.cached_property
    def _key(self) -> bytes:
        return load_key()

    def _find(self, texts: list[str]) -> list[list[tuple[int, int, str]]]:
        """Return the spans to replace in each text, in order and without overlaps."""
        results = []
        for text, own in zip(texts, self._pattern_spans(texts)):
            # What the project named comes before a pack where both match.
            spans = own + self._pack_spans(text)
            tags = [match.span() for match in TAG_RE.finditer(text)] if spans else []
            tag_starts = [start for start, _ in tags]
            kept: list[tuple[int, int, str]] = []
            # Overlapping matches become one, so no part of either is left.
            for start, end, kind in sorted(spans, key=lambda span: (span[0], -span[1])):
                before = bisect.bisect_right(tag_starts, start) - 1
                if before >= 0 and end <= tags[before][1]:
                    continue
                if kept and start < kept[-1][1]:
                    if end > kept[-1][1]:
                        kept[-1] = (kept[-1][0], end, kept[-1][2])
                    continue
                kept.append((start, end, kind))
            results.append(kept)
        return results

    def _pack_spans(self, text: str) -> list[tuple[int, int, str]]:
        spans = []
        areas, starts, text_starts = _number_areas(text)
        for detector in self._detectors:
            if not detector.number:
                spans += [(start, end, detector.kind) for start, end in detector.find(text)]
            elif areas:
                for start, end in detector.find(areas):
                    area = bisect.bisect_right(starts, start) - 1
                    moved = text_starts[area] - starts[area]
                    spans.append((start + moved, end + moved, detector.kind))
        return spans

    def _pattern_spans(self, texts: list[str]) -> list[list[tuple[int, int, str]]]:
        if not self.settings.patterns or not any(texts):
            return [[] for _ in texts]
        # Imported here: most projects that mask have no patterns of their own.
        import subprocess

        names = [name for name, _ in self.settings.patterns]
        request = json.dumps({"patterns": [pattern for _, pattern in self.settings.patterns], "texts": texts})
        started = time.monotonic()
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(Path(__file__).with_name("mask_match.py"))],
                input=request.encode("ascii"), capture_output=True, timeout=max(self._time_left, 0.01), check=True,
            )
            found = json.loads(result.stdout)
            # Two lone surrogates become one character in JSON, and every place after them moves.
            if [size for size, _ in found] != [len(text) for text in texts]:
                raise ValueError("the texts arrived changed")
            return [[(start, end, names[number]) for start, end, number in spans] for _, spans in found]
        except subprocess.TimeoutExpired:
            raise MaskingError(
                ERROR_MATCH, f"masking.patterns: stopped looking after {MATCH_TIMEOUT:g} seconds",
            ) from None
        except (OSError, ValueError, TypeError, IndexError, subprocess.SubprocessError):
            raise MaskingError(ERROR_MATCH, "masking.patterns: could not look for them") from None
        finally:
            # One limit for all the texts of a hook.
            self._time_left -= time.monotonic() - started


def _walk(value: Any, change: Callable[[str], str]) -> Any:
    """Return *value* with *change* applied to each text in it, and to each number as text."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {
            change(name) if isinstance(name, str) else name: _walk(item, change) for name, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_walk(item, change) for item in value]
    whole = isinstance(value, float) and value.is_integer() and abs(value) < 1e16
    if whole or isinstance(value, int) and not isinstance(value, bool):
        text = str(int(value))
        masked = change(text)
        return value if masked == text else masked
    return value


@functools.lru_cache(maxsize=MAX_FIXTURE_PATHS)
def _glob(pattern: str) -> re.Pattern[str]:
    """Return *pattern* as a regular expression: ``**`` crosses folders, ``*`` and ``?`` do not."""
    steps = {"**/": r"(?:[^/]+/)*", "**": r".*", "*": r"[^/]*", "?": r"[^/]"}
    parts = re.split(r"(\*\*/|\*\*|\*|\?)", pattern.removeprefix("./"))
    return re.compile("".join(steps.get(part) or re.escape(part) for part in parts), re.DOTALL)


def load_masker(root: str | Path) -> Masker | None:
    """Return the masker for an agent in the directory *root*, or None when masking is off."""
    folder = masking_root(root) or Path(root)
    settings = load_settings(folder)
    return Masker(settings, folder, root) if settings else None


# ---------------------------------------------------------------------------
# agent-strace mask-tag
# ---------------------------------------------------------------------------

def cmd_mask_tag(args: argparse.Namespace) -> int:
    """Print the tag that the hooks record for a value, so that a trace can be searched for it."""
    value = sys.stdin.readline().rstrip("\r\n") if args.value == "-" else args.value
    try:
        masker = load_masker(".")
        if masker is None:
            sys.stderr.write(f"Identifier masking is off here. Set masking.identifiers or {MASK_ENV}=1.\n")
            return 1
        value = value.strip()
        spans = masker._find([value])[0]
        if [(start, end) for start, end, _ in spans] != [(0, len(value))]:
            # The value itself is not printed: it can be a real one.
            sys.stderr.write("The value is not one identifier that the masking settings match.\n")
            return 1
        print(_tag(load_key(create=False), spans[0][2], value, fixture=False))
    except MaskingError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    return 0
