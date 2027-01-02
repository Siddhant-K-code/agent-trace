"""Ticket IDs of a session, read when it starts and from its first prompt.

``AGENT_STRACE_TICKET`` names the tickets a session works on, separated by
commas. The ``tickets`` section of the project config file (see
capture_settings.py) has patterns, which are regular expressions, that find
more in the name of the git branch and in the first prompt::

    tickets:
      patterns:
        - 'PAY-\\d+'

Each ID is stored in the session metadata with where it came from: ``env``,
``branch`` or ``prompt``::

    "tickets": [{"id": "PAY-1432", "source": "env"}]

``review --commits`` also searches the subjects of the commits. Those IDs have
the source ``commit`` and belong to the change, not to one session.

An ID is a join key for finding a ticket's sessions. Nothing checks that the
ticket exists.

Hooks call these functions, so what cannot be used is skipped with a line on
stderr and never raises.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from .capture_settings import json_section, read_config, yaml_pair, yaml_section_lines

TICKET_ENV = "AGENT_STRACE_TICKET"
MAX_TICKETS = 20
MAX_CHANGE_TICKETS = 100
MAX_SUBJECT_CHARS = 1000
MAX_TICKET_CHARS = 100
MAX_PATTERNS = 20
MAX_PATTERN_CHARS = 200
MATCH_TIMEOUT = 5.0

_QUOTED = r"""'(?P<single>(?:[^']|'')*)'|"(?P<double>(?:[^"\\]|\\.)*)\""""
# A value without quotes. In a [list], brackets and commas end it. It is matched
# with the spaces after it, so a long line takes no more than one pass.
_PLAIN = r"[^\s'\"\[\]{},#&*!|>%@`?:-]"
_BLOCK_VALUE = re.compile(rf"(?:{_QUOTED}|(?P<plain>{_PLAIN}(?:(?!\s#).)*))(?:\s+#.*)?")
_LIST_VALUE = re.compile(rf"\s*(?:(?:{_QUOTED})\s*|(?P<plain>{_PLAIN}[^\[\]{{}},]*))(?P<end>[,\]])")


def env_tickets() -> list[dict[str, str]]:
    """Return the tickets the environment names, each once, in order."""
    ids = [part.strip() for part in os.environ.get(TICKET_ENV, "").split(",")]
    return merge_tickets([], _tickets(ids, "env", TICKET_ENV))


def start_tickets(root: str | Path = ".", branch: str | None = None) -> list[dict[str, str]]:
    """Return the tickets of a session that starts in the directory *root*.

    Those the environment names come first, then those in the name of the
    *branch*, which is asked from git when it is None.
    """
    tickets = env_tickets()
    patterns = load_patterns(root)
    if patterns:
        if branch is None:
            from .attribution import git_branch

            branch = git_branch(str(root))
        # git calls a commit that is checked out without a branch HEAD.
        if branch != "HEAD":
            tickets = merge_tickets(tickets, find_tickets(patterns, branch, "branch"))
    return tickets


def load_patterns(root: str | Path) -> list[str]:
    """Return ``tickets.patterns`` of the config file in *root*."""
    config = read_config(root)
    if config is None:
        return []
    name, text, is_json = config
    value = json_section(text, "tickets").get("patterns") if is_json else yaml_string_list(text, "tickets", "patterns")
    if value is None:
        return []
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        _warn(f"tickets.patterns in {name} must be a list of patterns, each in single quotes")
        return []
    patterns = [item for item in items if 0 < len(item) <= MAX_PATTERN_CHARS]
    if len(patterns) < len(items):
        _warn(
            f"tickets.patterns in {name}: skipped {len(items) - len(patterns)} pattern(s) "
            f"that are empty or longer than {MAX_PATTERN_CHARS} characters"
        )
    if len(patterns) > MAX_PATTERNS:
        _warn(f"tickets.patterns in {name}: used the first {MAX_PATTERNS} of {len(patterns)} patterns")
    return patterns[:MAX_PATTERNS]


def yaml_string_list(text: str, section: str, key: str) -> object:
    """Return *key* of the top-level *section* block: None, a string or a list.

    False stands for a value in a form this reader does not know.
    """
    value: object = None
    lead: str | None = None
    inside = False
    for indent, body in yaml_section_lines(text, section):
        if lead is None:
            lead = indent
        # The items of a list may have the same indent as its key.
        if inside and (indent != lead or body.startswith("- ")):
            item = _yaml_value(body[1:].strip()) if body.startswith("- ") else False
            if value is None:
                value = []
            if not isinstance(value, list) or not isinstance(item, str):
                return False
            value.append(item)
            continue
        pair = yaml_pair(body) if indent == lead else None
        inside = pair is not None and pair[0] == key
        if pair is not None and inside:
            value = _yaml_value(pair[1])
    return value


def _yaml_value(text: str) -> object:
    """Return a value of one line: None, a string, a list or False."""
    if text.startswith("#") or text in ("", "~", "null"):
        return None
    if not text.startswith("["):
        match = _BLOCK_VALUE.fullmatch(text)
        return False if match is None else _unquoted(match)
    items: list[object] = []
    position = 1
    while (match := _LIST_VALUE.match(text, position)) is not None:
        items.append(_unquoted(match))
        position = match.end()
        if match.group("end") == "]":
            break
    else:
        # "[]", or a comma before the "]".
        match = re.compile(r"\s*\]").match(text, position)
        if match is None:
            return False
        position = match.end()
    return items if re.fullmatch(r"(?:\s+#.*)?", text[position:]) else False


def _unquoted(match: re.Match[str]) -> object:
    if match.group("single") is not None:
        return match.group("single").replace("''", "'")
    if match.group("double") is not None:
        # YAML has no \d in double quotes. It can only mean the pattern's \d.
        return re.sub(r'\\(["\\])', r"\1", match.group("double"))
    plain = match.group("plain").rstrip()
    return False if re.search(r":(?:\s|$)", plain) else plain


def find_tickets(
    patterns: list[str], text: str | Iterable[str], source: str
) -> list[dict[str, str]]:
    """Return the tickets *patterns* find in *text*, with *source* as their source.

    *text* can also be several texts. Each is searched on its own.
    """
    found = _search(patterns, [item for item in ([text] if isinstance(text, str) else text) if item], source)
    return _tickets(found["ids"], source, f"tickets.patterns: {source}") if found else []


def find_ticket_ids(patterns: list[str], texts: Sequence[str], source: str) -> list[list[str]] | None:
    """Return the ticket IDs *patterns* find in each of *texts*, or None if they could not be searched."""
    found = _search(patterns, texts, source)
    if found is None:
        return None
    usable = {t["id"] for t in _tickets(found["ids"], source, f"tickets.patterns: {source}")}
    return [[ticket_id for ticket_id in ids if ticket_id in usable] for ids in found["texts"]]


def _search(patterns: list[str], texts: Sequence[str], source: str) -> dict[str, Any] | None:
    """Return what ticket_match.py writes for *texts*, or None with a line on stderr."""
    # Imported here: hooks load this module for each prompt, few look for IDs.
    import subprocess

    if not texts:
        return {"ids": [], "texts": []}
    request = json.dumps({"patterns": patterns, "texts": texts}).encode("ascii")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(Path(__file__).with_name("ticket_match.py"))],
            input=request, capture_output=True, timeout=MATCH_TIMEOUT, check=True,
        )
        found = json.loads(result.stdout)
        errors = found["errors"]
        found = {"ids": found["ids"], "texts": found["texts"]}
    except subprocess.TimeoutExpired:
        _warn(f"tickets.patterns: stopped looking in the {source} after {MATCH_TIMEOUT:g} seconds")
        return None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        _warn(f"tickets.patterns: could not look in the {source}")
        return None
    for number, problem in errors:
        _warn(f"tickets.patterns: pattern {number} is not a valid regular expression: {problem}")
    return found


def _tickets(ids: Iterable[str], source: str, where: str) -> list[dict[str, str]]:
    named = [ticket_id for ticket_id in ids if ticket_id]
    # isprintable is also false for the lone surrogates that stand for bytes
    # that are not UTF-8, which meta.json could not hold.
    usable = [i for i in named if len(i) <= MAX_TICKET_CHARS and i.isprintable()]
    if len(usable) < len(named):
        _warn(
            f"{where}: skipped {len(named) - len(usable)} ID(s) longer than "
            f"{MAX_TICKET_CHARS} characters or with control characters"
        )
    return [{"id": ticket_id, "source": source} for ticket_id in usable]


def _warn(problem: str) -> None:
    sys.stderr.write(f"agent-strace: {problem}\n")


def recorded_tickets(tickets: Any) -> list[dict[str, Any]]:
    """Return the usable *tickets* of a ``meta.json``, with only their ID and source."""
    return [
        {"id": t["id"], "source": t["source"] if isinstance(t.get("source"), str) else None}
        for t in _usable(tickets)
    ]


def merge_tickets(
    tickets: Any, new: Iterable[dict[str, str]], limit: int = MAX_TICKETS
) -> list[dict[str, str]]:
    """Return *tickets* followed by the *new* ones it does not name yet.

    *tickets* can come from a ``meta.json``, so entries that are not tickets
    are dropped. The first *limit* are kept, with a line on stderr when there
    are more.
    """
    merged = _usable(tickets)
    seen = {ticket["id"].casefold() for ticket in merged}
    for ticket in new:
        if ticket["id"].casefold() not in seen:
            seen.add(ticket["id"].casefold())
            merged.append(ticket)
    if len(merged) > limit:
        _warn(f"tickets: kept the first {limit} of {len(merged)} IDs")
    return merged[:limit]


def names_ticket(tickets: Any, ticket_id: str) -> bool:
    """Whether *tickets* has the whole ID *ticket_id*, in any letter case."""
    wanted = ticket_id.strip().casefold()
    return any(ticket["id"].casefold() == wanted for ticket in _usable(tickets))


def _usable(tickets: Any) -> list[dict[str, str]]:
    if not isinstance(tickets, list):
        return []
    return [t for t in tickets if isinstance(t, dict) and isinstance(t.get("id"), str)]
