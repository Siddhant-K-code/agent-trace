"""One local export's mapping from matched text to numbered tags."""

from __future__ import annotations

import json
import re
import warnings
from pathlib import Path

from .redact import SECRET_PATTERNS

# Run patterns only on the text between existing redaction and identity markers.
_KINDS = "|".join(sorted({re.escape(pattern.kind) for pattern in SECRET_PATTERNS}))
_MARKER = re.compile(
    r"~(?![\w-])|<(?:user|hostname|email)>|\[(?:OMITTED|MASKED|REDACTED(?::(?:"
    + _KINDS + r"))?)\]"
)
_TAG = re.compile(r"[A-Z][A-Z0-9_]{0,31}")
_NUMBERED = re.compile(r"<([A-Z][A-Z0-9_]{0,31})_[1-9][0-9]*>")


class TagError(ValueError):
    """A refusal safe to print without exposing the file or the matched text."""


def _unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise TagError("duplicate field in --relative-tags")
    return fields


class RelativeTags:
    """Keep exact matches in memory for one export. Never serialize the map."""

    def __init__(self, path: str | Path):
        try:
            path = Path(path)
            if not path.is_file():
                raise TagError("--relative-tags requires a readable file")
            config = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
        except TagError:
            raise
        except (OSError, RecursionError, ValueError):
            raise TagError("cannot read --relative-tags as a UTF-8 JSON file") from None

        if not isinstance(config, list) or not config:
            raise TagError("--relative-tags requires a nonempty list of rules")
        self._patterns: dict[str, re.Pattern[str]] = {}
        self._values: dict[str, dict[str, str]] = {}
        self.matches = 0
        for i, rule in enumerate(config, 1):
            if not isinstance(rule, dict) or rule.keys() != {"tag", "pattern"}:
                raise TagError(f"--relative-tags rule {i} must have only tag and pattern")
            tag, pattern = rule["tag"], rule["pattern"]
            if not isinstance(tag, str) or not _TAG.fullmatch(tag) or tag in self._patterns:
                raise TagError(f"invalid or repeated tag in --relative-tags rule {i}")
            if not isinstance(pattern, str) or not pattern.strip():
                raise TagError(f"expected a nonempty pattern in --relative-tags rule {i}")
            try:
                # Regex warnings may include the rule's text.
                with warnings.catch_warnings():
                    warnings.simplefilter("error")
                    compiled = re.compile(pattern)
            except (re.error, Warning, RecursionError, OverflowError, ValueError):
                raise TagError(f"invalid pattern in --relative-tags rule {i}") from None
            if compiled.search(""):
                raise TagError(f"empty match in --relative-tags rule {i}")
            self._patterns[tag] = compiled
            self._values[tag] = {}

    @property
    def distinct(self) -> int:
        return sum(len(values) for values in self._values.values())

    def replace(self, text: str) -> str:
        if any(m[1] in self._patterns for m in _NUMBERED.finditer(text)):
            raise TagError("input already contains a numbered tag used by --relative-tags")
        parts = []
        pos = 0
        for marker in _MARKER.finditer(text):
            parts.append(self._replace_plain(text[pos:marker.start()]))
            parts.append(marker[0])
            pos = marker.end()
        parts.append(self._replace_plain(text[pos:]))
        return "".join(parts)

    def _replace_plain(self, text: str) -> str:
        # Match the input only, never a marker inserted by another rule.
        matches = sorted(
            (m.start(), m.end(), tag)
            for tag, pattern in self._patterns.items()
            for m in pattern.finditer(text)
        )
        parts = []
        pos = 0
        for start, end, tag in matches:
            if start == end or start < pos:
                raise TagError("empty or overlapping matches in --relative-tags")
            values = self._values[tag]
            value = text[start:end]
            if value not in values:
                values[value] = f"<{tag}_{len(values) + 1}>"
            parts.extend((text[pos:start], values[value]))
            self.matches += 1
            pos = end
        parts.append(text[pos:])
        return "".join(parts)
