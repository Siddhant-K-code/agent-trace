"""Turn one fuzz input into a trace directory for the trace harnesses.

An input is the bytes of ``meta.json``, a NUL byte, then the bytes of
``events.ndjson``. The directory is named after the session ID that
``meta.json`` names, when that is a valid ID, so the store and the validator
get past the directory-name check and read the files.
"""

from __future__ import annotations

import re
from pathlib import Path

from agent_trace.store import validate_session_id

SEPARATOR = b"\0"
DEFAULT_SESSION_ID = "fuzz-session"
_SESSION_ID = re.compile(rb'"session_id"\s*:\s*"([A-Za-z0-9._-]{1,128})"')


def session_id_for(meta: bytes) -> str:
    """Return the session ID ``meta`` names, or a default one."""
    match = _SESSION_ID.search(meta)
    if match:
        try:
            return validate_session_id(match.group(1).decode("ascii"))
        except ValueError:
            pass
    return DEFAULT_SESSION_ID


def write_trace(base: Path, data: bytes) -> tuple[str, Path]:
    """Write ``data`` as a session under ``base``. Returns its ID and directory."""
    meta, _, events = data.partition(SEPARATOR)
    session_id = session_id_for(meta)
    directory = base / session_id
    directory.mkdir()
    (directory / "meta.json").write_bytes(meta)
    (directory / "events.ndjson").write_bytes(events)
    return session_id, directory
