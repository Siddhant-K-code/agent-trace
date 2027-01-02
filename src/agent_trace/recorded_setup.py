"""Read the setup that hooks record at each session start.

``config_inventory`` (config_inventory.py) writes it. This module answers what
the change record, ``list --loaded``, ``audit`` and the exports ask about it.

Event data can come from another machine or a pull request, so every value is
checked: a digest must look like one, and a name must be short printable text.
A metadata-only copy of a trace holds ``[OMITTED]`` in their place, which
counts as not recorded.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .config_inventory import CONFIG_INVENTORY_KEY, UNKNOWN
from .fileutil import open_regular_file
from .hook_config import _DIGEST_LENGTH
from .hooks import OMITTED
from .models import EventType, SessionMeta, TraceEvent
from .pairing import _MODEL_KEYS

_DIGEST = re.compile(r"[0-9a-f]{%d}" % _DIGEST_LENGTH)
_SHA256 = re.compile(r"(?:sha256:)?([0-9a-f]{%d}|[0-9a-f]{64})" % _DIGEST_LENGTH, re.IGNORECASE)
_MAX_NAME = 200
# Claude Code writes its own messages for API errors under this model name.
_NO_MODEL = frozenset({"<synthetic>", UNKNOWN, OMITTED})
_DIGEST_LISTS = ("files", "skills", "plugins")
# An export keeps the lists of a setup up to this size. A session with 200
# skills takes about 16 KB.
MAX_EXPORT_BYTES = 1024 * 1024


def _name(value: object) -> str:
    """Return *value* if it is short printable text, else ""."""
    text = value.strip() if isinstance(value, str) else ""
    return text if len(text) <= _MAX_NAME and text.isprintable() and text != OMITTED else ""


def recorded_setups(events: Iterable[TraceEvent]) -> list[Mapping[str, Any]]:
    """Return the setup of each start that recorded one, in trace order."""
    found = (
        event.data.get(CONFIG_INVENTORY_KEY) for event in events
        if event.event_type == EventType.SESSION_START and isinstance(event.data, Mapping)
    )
    return [setup for setup in found if isinstance(setup, Mapping)]


def setup_digest(setup: Mapping[str, Any]) -> str:
    """Return the digest of the whole setup, or "" when it holds none."""
    digest = setup.get("digest")
    return digest if isinstance(digest, str) and _DIGEST.fullmatch(digest) else ""


def setup_changed(setups: Iterable[Mapping[str, Any]]) -> bool:
    """Whether two starts of one session recorded different setups."""
    return len({digest for setup in setups if (digest := setup_digest(setup))}) > 1


def session_models(events: Iterable[TraceEvent]) -> list[str]:
    """Return the distinct models the events name, as written, in trace order."""
    models: dict[str, None] = {}
    for event in events:
        if not isinstance(event.data, Mapping):
            continue
        # The first key that holds something, as event_model() reads it.
        value = next(filter(None, map(event.data.get, _MODEL_KEYS)), None)
        model = _name(value)
        if model and model not in _NO_MODEL:
            models[model] = None
    return list(models)


def session_agent_version(events: Sequence[TraceEvent], meta: SessionMeta | None) -> str:
    """Return the agent version that the latest start to report one has, or "".

    A start can hold it in its setup, or in ``agent_version``, as some imports
    write it. ``meta.json`` has the version of the first start.
    """
    for event in reversed(events):
        if event.event_type != EventType.SESSION_START or not isinstance(event.data, Mapping):
            continue
        setup = event.data.get(CONFIG_INVENTORY_KEY)
        for holder in (setup, event.data):
            version = _name(holder.get("agent_version")) if isinstance(holder, Mapping) else ""
            if version and version != UNKNOWN:
                return version
    attribution = getattr(meta, "attribution", None)
    version = _name(attribution.get("agent_version")) if isinstance(attribution, Mapping) else ""
    return version if version != UNKNOWN else ""


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------

def export_setup(events: Iterable[TraceEvent]) -> dict[str, Any]:
    """Return the fields an export adds for the session's setup.

    ``config_inventory`` is the setup of the latest start that recorded one,
    and ``config_inventory_changed`` is there, and true, when an earlier start
    recorded another. A setup over MAX_EXPORT_BYTES keeps its digest and the
    other single values, with ``lists_omitted``.
    """
    setups = recorded_setups(events)
    if not setups:
        return {}
    setup = dict(setups[-1])
    if _too_large(setup):
        setup = {
            key: value for key, value in setup.items()
            if value is None or isinstance(value, (bool, int, float))
            or (isinstance(value, str) and len(value) <= _MAX_NAME)
        }
        setup["lists_omitted"] = True
        if _too_large(setup):
            return {}
    fields: dict[str, Any] = {CONFIG_INVENTORY_KEY: setup}
    if setup_changed(setups):
        fields["config_inventory_changed"] = True
    return fields


def _too_large(value: Any) -> bool:
    try:
        return len(json.dumps(value)) > MAX_EXPORT_BYTES
    except (TypeError, ValueError, RecursionError):
        return True


# ---------------------------------------------------------------------------
# MCP servers
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class UnpinnedServer:
    """An MCP server that can run other code at the next start."""

    name: str
    scope: str
    program: str
    package: str
    version: str


def unpinned_mcp_servers(events: Iterable[TraceEvent]) -> list[UnpinnedServer]:
    """Return each server that a start of the session recorded as not pinned.

    A server that several starts recorded counts once. Servers that look the
    same within one start, as in a metadata-only trace, count one by one.
    """
    most: Counter[UnpinnedServer] = Counter()
    for setup in recorded_setups(events):
        servers = setup.get("mcp_servers")
        most |= Counter(
            UnpinnedServer(**{
                key: value if isinstance(value := entry.get(key), str) else ""
                for key in ("name", "scope", "program", "package", "version")
            })
            for entry in (servers if isinstance(servers, list) else ())
            if isinstance(entry, Mapping) and entry.get("pinned") is False
        )
    return list(most.elements())


# ---------------------------------------------------------------------------
# list --loaded
# ---------------------------------------------------------------------------

@dataclass
class LoadedSearch:
    """The sessions that had a file, and the ones that cannot tell."""

    sessions: list[SessionMeta] = field(default_factory=list)
    # No start recorded a setup, or its digests were left out.
    not_recorded: int = 0
    # No match, but the setup lists something without a digest.
    incomplete: int = 0
    unreadable: int = 0


def parse_digest(text: str) -> str:
    """Return the recorded form of a SHA-256: its first 32 hex digits, lower case.

    Takes the 64 digits that ``sha256sum`` prints or the 32 that a trace holds,
    with or without ``sha256:``. Raises ValueError for any other text.
    """
    match = _SHA256.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"not a SHA-256 of 64 hex digits, or its first {_DIGEST_LENGTH}")
    return match.group(1)[:_DIGEST_LENGTH].lower()


def find_loaded(store: Any, sessions: Iterable[SessionMeta], digest: str) -> LoadedSearch:
    """Find the sessions that had what *digest*, from parse_digest(), names.

    That is a file, skill or plugin at any start, or the setup as a whole.
    """
    found = LoadedSearch()
    for meta in sessions:
        try:
            setups = list(_read_setups(store, meta.session_id))
        except (OSError, ValueError, RecursionError):
            found.unreadable += 1
            continue
        if any(digest in _digests(setup) for setup in setups):
            found.sessions.append(meta)
        elif not any(map(setup_digest, setups)):
            found.not_recorded += 1
        elif not all(setup_digest(setup) and setup.get("complete") is True for setup in setups):
            found.incomplete += 1
    return found


def _digests(setup: Mapping[str, Any]) -> Iterator[object]:
    yield setup_digest(setup)
    for key in _DIGEST_LISTS:
        entries = setup.get(key)
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, Mapping):
                yield entry.get("digest")


def _read_setups(store: Any, session_id: str) -> Iterator[Mapping[str, Any]]:
    """Yield each setup in the session's events.ndjson.

    Only the lines that name the field are decoded, so a search of a large
    store does not decode every event. Text inside an event has its quotes
    escaped, so it does not match.
    """
    path = store._session_file(session_id, "events.ndjson", "event stream")
    if not path.exists():
        return
    needle = f'"{CONFIG_INVENTORY_KEY}"'.encode()
    with open(open_regular_file(path), "rb") as handle:
        for line in handle:
            if needle not in line:
                continue
            event = json.loads(line)
            data = event.get("data") if isinstance(event, dict) else None
            if not isinstance(data, dict) or event.get("event_type") != EventType.SESSION_START.value:
                continue
            setup = data.get(CONFIG_INVENTORY_KEY)
            if isinstance(setup, dict):
                yield setup
