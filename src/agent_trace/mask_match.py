"""Find what the ``masking.patterns`` of the project config file match in texts.

:mod:`agent_trace.identifiers` runs this file in a process of its own. A regular
expression can take longer than a hook may wait, and only the end of the process
stops it. It reads ``{"patterns": [...], "texts": [...]}`` on stdin and writes,
for each text, its length and the ``[start, end, number of the pattern]`` of each
match.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence


def find_spans(patterns: Sequence[re.Pattern[str]], text: str) -> list[tuple[int, int, int]]:
    """Return where *patterns* match in *text*. An empty match is left out."""
    return [
        (match.start(), match.end(), number)
        for number, pattern in enumerate(patterns)
        for match in pattern.finditer(text)
        if match.end() > match.start()
    ]


if __name__ == "__main__":
    request = json.load(sys.stdin)
    compiled = [re.compile(pattern) for pattern in request["patterns"]]
    json.dump([[len(text), find_spans(compiled, text)] for text in request["texts"]], sys.stdout)
