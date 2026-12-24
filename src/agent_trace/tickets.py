"""Ticket IDs of a session, read when it starts.

``AGENT_STRACE_TICKET`` names the tickets a session works on, separated by
commas. Each is stored in the session metadata with where it came from::

    "tickets": [{"id": "PAY-1432", "source": "env"}]

An ID is a join key for finding a ticket's sessions. Nothing checks that the
ticket exists.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable
from typing import Any

TICKET_ENV = "AGENT_STRACE_TICKET"
MAX_TICKETS = 20
MAX_TICKET_CHARS = 100


def env_tickets() -> list[dict[str, str]]:
    """Return the tickets the environment names, each once, in order.

    Hooks call this, so a value that cannot be used is skipped with a line on
    stderr and never raises.
    """
    ids = [part.strip() for part in os.environ.get(TICKET_ENV, "").split(",")]
    # isprintable is also false for the lone surrogates that stand for bytes
    # that are not UTF-8, which meta.json could not hold.
    usable = [i for i in ids if i and len(i) <= MAX_TICKET_CHARS and i.isprintable()]
    skipped = sum(1 for i in ids if i) - len(usable)
    if skipped:
        sys.stderr.write(
            f"agent-strace: {TICKET_ENV}: skipped {skipped} ID(s) longer than "
            f"{MAX_TICKET_CHARS} characters or with control characters\n"
        )
    return merge_tickets([], [{"id": i, "source": "env"} for i in usable])


def merge_tickets(tickets: Any, new: Iterable[dict[str, str]]) -> list[dict[str, str]]:
    """Return *tickets* followed by the *new* ones it does not name yet.

    *tickets* can come from a ``meta.json``, so entries that are not tickets
    are dropped. The first MAX_TICKETS are kept, with a line on stderr when
    there are more.
    """
    merged = _usable(tickets)
    seen = {ticket["id"].casefold() for ticket in merged}
    for ticket in new:
        if ticket["id"].casefold() not in seen:
            seen.add(ticket["id"].casefold())
            merged.append(ticket)
    if len(merged) > MAX_TICKETS:
        sys.stderr.write(
            f"agent-strace: {TICKET_ENV}: kept the first {MAX_TICKETS} of {len(merged)} IDs\n"
        )
    return merged[:MAX_TICKETS]


def names_ticket(tickets: Any, ticket_id: str) -> bool:
    """Whether *tickets* has the whole ID *ticket_id*, in any letter case."""
    wanted = ticket_id.strip().casefold()
    return any(ticket["id"].casefold() == wanted for ticket in _usable(tickets))


def _usable(tickets: Any) -> list[dict[str, str]]:
    if not isinstance(tickets, list):
        return []
    return [t for t in tickets if isinstance(t, dict) and isinstance(t.get("id"), str)]
