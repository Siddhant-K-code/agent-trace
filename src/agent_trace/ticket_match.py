"""Find ticket IDs in texts with the patterns of the project config file.

:mod:`agent_trace.tickets` runs this file in a process of its own. A regular
expression can take longer than anyone waits for, and only the end of the
process stops it. It reads ``{"patterns": [...], "texts": [...]}`` on stdin and
writes ``{"ids": [...], "errors": [[number of the pattern, problem], ...]}``,
with the IDs of each text in ``"texts"``.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence


def find_ids(patterns: Sequence[str], text: str) -> tuple[list[str], list[tuple[int, str]]]:
    """Return the IDs *patterns* find in *text*, in order, and what is wrong.

    A match that starts or ends inside a word or a number is not an ID:
    ``PAY-[0-9]{4}`` finds nothing in ``PAY-14320``.
    """
    found: list[tuple[int, int, str]] = []
    errors: list[tuple[int, str]] = []
    for number, pattern in enumerate(patterns, start=1):
        try:
            matches = re.compile(pattern).finditer(text)
        except (re.error, OverflowError, RecursionError) as exc:
            errors.append((number, str(exc)))
            continue
        for match in matches:
            start, end = match.span()
            if start < end and not (_inside_word(text, start) or _inside_word(text, end)):
                found.append((start, end, match.group()))
    return list(dict.fromkeys(ticket for _, _, ticket in sorted(found))), errors


def _inside_word(text: str, position: int) -> bool:
    """Whether a letter or digit is on both sides of *position*."""
    return text[position - 1 : position].isalnum() and text[position : position + 1].isalnum()


if __name__ == "__main__":
    request = json.load(sys.stdin)
    # Each text is searched alone, so ^ and $ are its own start and end.
    results = [find_ids(request["patterns"], text) for text in request["texts"]]
    ids = list(dict.fromkeys(ticket for found, _ in results for ticket in found))
    json.dump({
        "ids": ids, "errors": results[0][1] if results else [], "texts": [found for found, _ in results],
    }, sys.stdout)
