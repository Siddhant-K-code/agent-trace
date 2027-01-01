"""``agent-strace push``: upload this machine's sessions to its collector.

``push --evidence-only SESSION_ID`` has a separate path. It posts just
one local check summary to /evidence and never updates the event ledger.

Ordinary ``push`` sends the sessions of the trace store to the collector that
``agent-strace login`` saved a key for in ``~/.agent-strace/push.json``, over
the collector contract (docs/collector-contract.md):

1. ``POST /sessions`` with the session's metadata, when it has lines to send.
2. ``POST /events`` with the lines after the last confirmed ``seq``, in
   batches of at most 500 lines and 1 MB. Each line carries ``seq``, its line
   number in the local ``events.ndjson``, so a receiver stores it once
   however often it is sent. ``prev_hash`` is left out: the receiver chains
   the lines it stores.
3. A last ``POST /sessions`` with the metadata.
4. ``GET /sessions/<id>``. Only when its ``event_count`` and ``max_seq`` equal
   the local file's does the upload ledger mark the session ``uploaded``.

A session with no event lines here starts with ``GET /sessions/<id>``, and so
does one the upload ledger has confirmed no line of and found no streamed
lines for. A line with a ``seq`` is stored once, so when a collector has
more events than its ``max_seq``, at least the difference have no ``seq``, as
hooks stream them. For a session with lines here, its bodies then leave
``local_chain_ok`` out, and the ledger records the difference. For one with
no lines here whose collector events all lack a ``seq``, hooks streamed them
with the session's metadata, so push posts nothing and records the session
as streamed. A body claims a passed ``local_chain_ok`` only in a run whose
counts read first found no event of the session, or no such session.

Counts read first with a ``max_seq`` of 0, of a session the collector stores
as the metadata tier and no push posted, count the streamed lines exactly.
When the collector then has the local file's ``max_seq`` and the local lines
plus exactly that many events, the session is settled by exact count: its
local lines are confirmed, and the ledger keeps the streamed count. Before
push posts a session no push posted, the ledger gets a sending entry for it,
so a run that stops or is killed after the post leaves that entry.

The upload ledger, ``push-ledger.json`` in the trace store, records for each
endpoint and session the confirmed ``seq`` and count, the tier and the
version of the rules that prepared the lines. The next run resumes from it.
docs/push-files.md documents its format and the format of push.json.

Only the metadata tier exists: each event's ``data`` goes through
``hooks.metadata_only_data``. Below a key it keeps, only key names, numbers,
booleans and null go as recorded: an object keeps its key names, a list goes
empty, and ``source``, ``reason``, ``stop_reason`` and ``status`` go only as a
short label, so a transcript's path or an agent's own reason stays here.
``read.sha256`` and each ``hook_config`` file's path and digest are dropped.
The session's kept fields go only with their own types, and its
``command``, ``tickets``, ``team`` and ``workspace_id`` are left out. Local
files are never changed.

Without a key in push.json, push never contacts a collector. Only an
explicit --github-run contacts GitHub, including on preview. Push sends the key
only to the endpoint push.json saved it for. It never reads
AGENT_STRACE_ENDPOINT, which switches the hooks to live streaming. Under
``hook --metadata-only`` the hooks stream with these rules: stream_session
gives the session body they send and stream_line each event line, which goes
without ``seq``.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import json
import math
import os
import random
import re
import secrets
import socket
import stat
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field, replace
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable

try:
    import ssl
except ImportError:  # a Python built without OpenSSL
    ssl = None  # type: ignore[assignment]

from .capture_settings import (
    _MAX_CONFIG_BYTES,
    _YAML_NULLS,
    CONFIG_FILES,
    _without_comment,
    yaml_pair,
    yaml_section_lines,
)
from .collector_client import validate_collector_endpoint
from .fileutil import file_lock, write_atomic
from .hooks import IMPLICIT_SESSION_SOURCE, metadata_only_data
from .http_post import no_redirect_opener
from .inert import inert
from .models import (
    EventType,
    SessionMeta,
    TraceEvent,
    extra_fields,
    usable_count,
    usable_number,
    usable_time,
)
from .server import CONTRACT_HEADER, CONTRACT_VERSION, REQUEST_ID_HEADER, request_id_from
from .store import TraceStore, _read_event_record, default_trace_dir

if TYPE_CHECKING:
    from .revision_evidence import GitHubRun

# audit and login are imported in the functions that use them: a hook run
# with --metadata-only imports this module for each event it streams
# (stream_line), and those two take most of the time that import takes.

PUSH_ENDPOINT_ENV = "AGENT_STRACE_PUSH_ENDPOINT"
# The endpoint push uses when nothing names one. There is none: push sends
# only to the endpoint login saved a key for.
DEFAULT_ENDPOINT = ""

LEDGER_FILE = "push-ledger.json"
LEDGER_VERSION = 1
LEDGER_LOCK_TIMEOUT = 2.0

TIER_METADATA = "metadata"
# The version of the metadata tier's rules below. A change to what they keep
# gets a new version, so the ledger tells which rules prepared a session.
METADATA_RULES_VERSION = "1"

# A batch is at most this many lines and this many bytes of body. A line
# longer than BATCH_BYTES goes in a batch of its own.
BATCH_LINES = 500
BATCH_BYTES = 1_000_000

REQUEST_TIMEOUT = 30.0
MAX_ANSWER_BYTES = 64 * 1024

# Tries of one request after a dropped connection or a 500, 502 or 504.
MAX_ATTEMPTS = 5
# Tries of a one-line POST /events that the collector resets: a line over its
# body limit is reset every time, so it is sent once more, not MAX_ATTEMPTS times.
ONE_LINE_RESET_ATTEMPTS = 2
BACKOFF_BASE = 1.0
BACKOFF_MAX = 60.0
# A 429 or 503 makes the run wait, as long as the collector asks. One wait
# is at most MAX_WAIT seconds and a run waits at most RUN_WAIT in all; past
# either, the run stops and the next one goes on.
MAX_WAIT = 300
RUN_WAIT = 900

WAIT_STATUSES = frozenset({429, 503})
RETRY_STATUSES = frozenset({500, 502, 504})
NOT_SERVED_STATUSES = frozenset({404, 405, 501})

# A session ID the contract accepts.
_CONTRACT_SESSION_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_ERROR_CODE = re.compile(r"[a-z_]{1,64}")
# The contract's public error codes (collector-contract.md#codes). The ledger
# keeps a collector's code only when it is one of these, so no other text the
# collector sends lands in the file.
PUBLIC_ERROR_CODES = frozenset({
    "invalid_request", "session_unreadable", "authorization_pending", "slow_down",
    "expired_token", "access_denied", "unauthorized", "forbidden", "not_found",
    "method_not_allowed", "conflict", "length_required", "payload_too_large",
    "rate_limited", "quota_exceeded", "internal_error", "not_implemented", "unavailable",
})
_PRINTABLE_KEY = re.compile(r"[!-~]{1,4096}")
# The JSON white space other than LF: a line of only these is blank.
_BLANK = " \t\r"

# Session fields the metadata tier sends as they are.
KEPT_META_FIELDS = (
    "session_id", "started_at", "ended_at", "agent_name", "tool_calls",
    "llm_requests", "errors", "total_tokens", "total_duration_ms",
    "parent_session_id", "parent_event_id", "depth", "trace_id",
    "parent_span_id", "trace_flags", "redacted", "tenant_id", "conversation_id",
)
# Of the kept session fields, the strings and the counts. "redacted" is a
# bool, and the rest (started_at, ended_at, total_duration_ms) are numbers.
_TEXT_META = frozenset({
    "session_id", "agent_name", "parent_session_id", "parent_event_id", "trace_id",
    "parent_span_id", "trace_flags", "tenant_id", "conversation_id",
})
_COUNT_META = frozenset({"tool_calls", "llm_requests", "errors", "total_tokens", "depth"})
# Data keys metadata_only_data keeps whose value can be free text: an imported
# session's source is the transcript's path, and log_decision's reason is the
# agent's own words. They go only as a short label.
LABEL_KEYS = frozenset({"source", "reason", "stop_reason", "status"})
# The code points with the Unicode White_Space property, as collector-contract.md
# lists them for a tenant_id a receiver may refuse.
_WHITE_SPACE = frozenset(
    [chr(code) for code in range(0x09, 0x0E)]
    + [" ", "\x85", "\xa0", "\u1680"]
    + [chr(code) for code in range(0x2000, 0x200B)]
    + ["\u2028", "\u2029", "\u202f", "\u205f", "\u3000"]
)
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_OWN_LABELS = frozenset({IMPLICIT_SESSION_SOURCE})  # "no session-start"
# Session fields the metadata tier leaves out: they can carry content or
# identity.
CLEARED_META_FIELDS = ("command", "inventory_digest", "tickets", "team", "workspace_id")
# Attribution keys the metadata tier keeps; every other string becomes
# [OMITTED], as in an event's data.
KEPT_ATTRIBUTION_KEYS = frozenset({"agent_provider", "agent_version"})

EXIT_USAGE = 2
EXIT_INTERRUPTED = 130


class PushError(Exception):
    """A problem that stops the run. Its text never holds the key."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


class _SessionFailed(Exception):
    """A problem that stops one session; the run goes on with the next."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Unreadable(Exception):
    """The local session cannot be sent as it is."""


class _Network(Exception):
    """A request that got no HTTP answer.

    ``reset`` is a connection closed while the request or its answer was on
    the way. ``retry`` tells whether trying again can help.
    """

    def __init__(self, detail: str, *, reset: bool, retry: bool) -> None:
        super().__init__(detail)
        self.reset = reset
        self.retry = retry


class _Split(Exception):
    """A POST /events batch to send again in two halves."""


# ---------------------------------------------------------------------------
# Settings: push.json and the endpoint
# ---------------------------------------------------------------------------


@dataclass
class Settings:
    """What push.json and the endpoint order give for one run."""

    endpoint: str = ""
    # Where the endpoint came from, for messages: "--endpoint",
    # AGENT_STRACE_PUSH_ENDPOINT, "push.endpoint in <file>" or "push.json".
    source: str = ""
    key: str = field(default="", repr=False)
    # push.json's key whenever it has one, sent or not: the output never shows it.
    secrets: frozenset = field(default=frozenset(), repr=False)
    # Why the run cannot send, or "" when it can.
    problem: str = ""
    # Set once a dry run has printed the problem: a stop after that is its own.
    problem_shown: bool = False
    projects: dict = field(default_factory=dict)
    project_stores: dict | None = None
    auto_push: dict | None = None


def _canonical(endpoint: str) -> tuple:
    """Return what two spellings of one endpoint share: scheme, host, port, path."""
    parts = urllib.parse.urlsplit(endpoint)
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme.lower(), (parts.hostname or "").lower(), port, parts.path.rstrip("/")


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _config_problem(name: str, problem: str, fix: str = "Fix it first") -> PushError:
    return PushError(f"{name} {problem}, so push cannot tell whether it names a collector. {fix}", EXIT_USAGE)


def _config_file(root: str | Path) -> tuple[str, str, bool] | None:
    """Return the first config file in *root*: its name, its text, whether it is JSON.

    The files and the JSON rule are capture_settings.read_config's. Unlike it,
    a file that is there but cannot be read raises PushError: it may name the
    project's collector, and push does not guess that it does not.
    """
    for name in CONFIG_FILES:
        path = Path(root) / name
        if not os.path.lexists(path):
            continue
        try:
            if not path.is_file():
                raise OSError("it is not a regular file")
            with path.open("rb") as handle:
                raw = handle.read(_MAX_CONFIG_BYTES + 1)
        except (OSError, ValueError) as exc:
            raise _config_problem(name, f"cannot be read ({inert(exc)})") from None
        if len(raw) > _MAX_CONFIG_BYTES:
            raise _config_problem(name, "is over 1 MiB")
        try:
            text = raw.decode("utf-8").removeprefix("\ufeff")
        except UnicodeDecodeError:
            raise _config_problem(name, "is not UTF-8") from None
        return name, text, name.endswith(".json") or text.lstrip()[:1] == "{"
    return None


def _yaml_mapping(name: str, text: str) -> str:
    """Put top-level keys in column zero, ignoring comments and document markers."""
    lines = []
    indent = None
    ended = False
    for line in re.split(r"\r\n|\r|\n", text):
        body = line.lstrip(" \t")
        if not body or body.startswith("#"):
            continue
        marker = _yaml_value(body)
        if not lines and marker == "---":
            continue
        if marker == "...":
            ended = True
            continue
        if ended or body.startswith(("---", "%")):
            raise _config_problem(name, "needs a single YAML mapping")
        if indent is None:
            indent = len(line) - len(body)
        if len(line) - len(body) < indent:
            raise _config_problem(name, "has inconsistent top-level indentation")
        lines.append(line[indent:])
    return "\n".join(lines)


def _unique_config_keys(pairs: list[tuple[str, object]]) -> dict:
    # A second push block or enabled flag must not erase an exclusion.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate config key")
    return result


def _push_config(root: str | Path) -> tuple[str, str | None, bool] | None:
    """Read the project's endpoint and upload permission from one config snapshot.

    The file is the first of ``.agent-strace.yaml``, ``.agent-strace.yml`` and
    ``.agent-strace.json``. In YAML the value is an ``endpoint:`` line in the
    top-level ``push:`` block. The endpoint defaults to None. A file that
    cannot be read, is not valid JSON, or has a ``push`` that is not a block
    or an object raises PushError with exit code 2.
    """
    config = _config_file(root)
    if config is None:
        return None
    name, text, is_json = config
    if is_json:
        try:
            data = json.loads(text, object_pairs_hook=_unique_config_keys)
        except (ValueError, RecursionError):
            raise _config_problem(name, "is not valid JSON") from None
        if not isinstance(data, dict):
            raise _config_problem(name, "is not a JSON object")
        section = data.get("push")
        if section is None:
            return None
        if not isinstance(section, dict):
            raise _config_problem(name, 'has a "push" that is not an object')
        value = section.get("endpoint")
        if value is not None and not isinstance(value, str):
            raise PushError(f"push.endpoint in {name} must be a URL string", EXIT_USAGE)
        enabled = section.get("enabled", True)
        if not isinstance(enabled, bool):
            raise _config_problem(name, "needs true or false for push.enabled")
        return name, value, enabled
    # push reads block YAML only. Each shape below is valid YAML that could
    # name an endpoint push would not see, so the sessions would go elsewhere.
    block_hint = "Write push: alone, then endpoint: and the URL on one line indented below it"
    text = _yaml_mapping(name, text)
    seen_push = False
    for line in text.split("\n"):
        if line[:1] in ("", " ", "\t", "#"):
            continue
        if line[:1] in ("{", "["):
            raise _config_problem(name, "is a YAML flow collection", block_hint)
        if line[:1] == "?" and line[1:2] in ("", " ", "\t"):
            raise _config_problem(name, "has an explicit ? key", block_hint)
        if line.startswith(("<<", "&", "!", "*")) or (line.startswith('"') and "\\" in line.partition(":")[0]):
            raise _config_problem(name, "has an unsupported YAML key", block_hint)
        pair = yaml_pair(line.rstrip(" \t"))
        if pair is None or pair[0] != "push":
            continue
        if seen_push:
            raise _config_problem(name, "has more than one push block")
        seen_push = True
        rest = _yaml_value(pair[1])
        if rest not in _YAML_NULLS and rest != "{}":
            raise _config_problem(name, "has a value on its push: line", block_hint)
    value = None
    enabled = True
    lead = None
    value_below = False
    for indent, body in yaml_section_lines(text, "push"):
        if lead is None:
            lead = indent
        if indent != lead:
            if value_below and len(indent) > len(lead):
                raise _config_problem(name, "has the value of push.endpoint below its endpoint: line", block_hint)
            continue
        pair = yaml_pair(body)
        if pair is None:
            raise _config_problem(name, "has a line in its push: block that is not key: value", block_hint)
        value_below = False
        if pair[0] == "endpoint":
            if value is not None:
                raise _config_problem(name, "has more than one push.endpoint")
            value = _unquote(_yaml_value(pair[1]))
            value_below = value in _YAML_NULLS
        elif pair[0] == "enabled":
            flag = _yaml_value(pair[1]).lower()
            if flag not in ("true", "false"):
                raise _config_problem(name, "needs true or false for push.enabled")
            enabled = enabled and flag == "true"
    return name, None if value in _YAML_NULLS else value, enabled


def config_endpoint(root: str | Path) -> tuple[str, str] | None:
    """Return the file name and endpoint if a project pins a collector."""
    config = _push_config(root)
    if config is None or config[1] is None:
        return None
    return config[0], config[1]


def _yaml_value(text: str) -> str:
    """Return the value of a ``key: value`` line, without a comment."""
    return "" if text.startswith("#") else _without_comment(text).strip(" \t")


def project_allows_upload(root: Path, endpoint: str, *, what: str = "") -> bool:
    """Check the actual project, even when push was run from somewhere else.

    An error names *what* was checked, such as ``store /x/.agent-traces``;
    by default that is ``project`` and *root*.
    """
    if any((root / name).is_symlink() for name in CONFIG_FILES):
        raise PushError("refusing a symlinked project configuration")
    config = _push_config(root)
    if config is None:
        return True
    name, configured, enabled = config
    if endpoint and configured is not None:
        subject = what or f"project {inert(root)}"
        try:
            value = validate_collector_endpoint(configured, allow_insecure_http=True)
        except ValueError:
            raise PushError(f"invalid collector in {name} of {subject}", EXIT_USAGE) from None
        if _canonical(value) != _canonical(endpoint):
            raise PushError(
                f"{subject} is configured for another collector: push.endpoint in {name} "
                f"names {inert(value)}, and this machine's key is for {inert(endpoint)}",
                EXIT_USAGE,
            )
    return enabled


def _named_endpoint(args: argparse.Namespace, root: Path) -> tuple[str, str] | None:
    """Return the endpoint the order names before push.json, and its source."""
    flag = getattr(args, "endpoint", None)
    if flag is not None:
        return flag, "--endpoint"
    env = os.environ.get(PUSH_ENDPOINT_ENV, "").strip()
    if env:
        return env, PUSH_ENDPOINT_ENV
    found = config_endpoint(root)
    if found is not None:
        name, value = found
        return value, f"push.endpoint in {name}"
    return None


def load_settings(args: argparse.Namespace, root: Path) -> Settings:
    """Read push.json and resolve the endpoint.

    The order, first match wins: ``--endpoint``, AGENT_STRACE_PUSH_ENDPOINT,
    ``push.endpoint`` in the config file in *root*, push.json's ``endpoint``,
    then DEFAULT_ENDPOINT, which is empty. An endpoint that is not a usable
    URL raises PushError with exit code 2. Any other reason the run cannot
    send is in ``problem``, so ``--dry-run`` can show it and go on.
    """
    # MIN_KEY_LENGTH is the shortest key push sends, login's minimum.
    # push.json from an older login, or written by hand, can hold a shorter
    # one, such as a collector's own --auth-key; as a secret to redact it
    # would also turn common text such as "dev" into [redacted].
    from .login import KEY_MIN_LENGTH as MIN_KEY_LENGTH
    from .login import (
        PUSH_FILE_VERSION,
        LoginError,
        _has_key,
        _UnreadablePushFile,
        _usable_endpoint,
        push_file,
        read_push_file,
    )

    settings = Settings()
    path = push_file()
    try:
        # As login --status: the folder, not only push.json, must be this user's own.
        folder_is_link = stat.S_ISLNK(os.lstat(path.parent).st_mode)
    except OSError:
        folder_is_link = False
    if folder_is_link:
        raise PushError(f"refusing to read a symlinked {inert(path.parent)}")
    try:
        data = read_push_file(path)
    except LoginError as exc:
        raise PushError(str(exc)) from None
    except _UnreadablePushFile:
        raise PushError(f"{inert(path)} cannot be read; run agent-strace login again") from None
    data = data or {}
    version = data.get("version", PUSH_FILE_VERSION)
    if version != PUSH_FILE_VERSION:
        raise PushError(f"{inert(path)} has version {inert(version)}, which this agent-strace does not read")
    projects = data.get("projects")
    settings.projects = projects if isinstance(projects, dict) else {}
    settings.project_stores = data.get("project_stores")
    if isinstance(projects, dict):
        from .push_controls import auto_config
        settings.auto_push = auto_config(data)

    saved = data.get("endpoint") if isinstance(data.get("endpoint"), str) else ""
    if saved:
        # login checked the scheme with the user's --allow-insecure-http, and
        # push sends only to this endpoint: the one login would take, at most
        # ENDPOINT_LIMIT characters.
        saved = _usable_endpoint(saved)
        if not saved:
            raise PushError(
                f"the endpoint in {inert(path)} cannot be used; run agent-strace login --endpoint URL again"
            )
    key = data.get("key") if _has_key(data) else ""
    settings.secrets = frozenset({key}) if len(key) >= MIN_KEY_LENGTH else frozenset()

    named = _named_endpoint(args, root)
    if named is not None:
        value, source = named
        try:
            settings.endpoint = validate_collector_endpoint(value, allow_insecure_http=True)
        except ValueError as exc:
            raise PushError(f"{source}: {exc}", EXIT_USAGE) from None
        settings.source = source
    elif saved:
        settings.endpoint, settings.source = saved, "push.json"
    elif DEFAULT_ENDPOINT:
        settings.endpoint, settings.source = DEFAULT_ENDPOINT, "the built-in default"

    if not _has_key(data) or not saved:
        settings.problem = (
            "not logged in: this machine has no saved key. "
            "Run agent-strace login --endpoint URL first"
        )
    elif not _PRINTABLE_KEY.fullmatch(key):
        settings.problem = f"the key in {inert(path)} is not printable ASCII; run agent-strace login again"
    elif len(key) < MIN_KEY_LENGTH:
        settings.problem = (
            f"the key in {inert(path)} is shorter than {MIN_KEY_LENGTH} characters, which "
            "push does not send; get a longer key from the collector, then run agent-strace "
            "login again"
        )
    elif not settings.endpoint:
        settings.problem = "no endpoint; run agent-strace login --endpoint URL"
    elif _canonical(settings.endpoint) != _canonical(saved):
        settings.problem = (
            f"{settings.source} names {inert(settings.endpoint)}, but this machine's key is for "
            f"{inert(saved)}, and push sends it nowhere else. Run agent-strace login "
            f"--endpoint {inert(settings.endpoint)} to push there"
        )
    else:
        # The ledger and the requests use the endpoint as login saved it.
        settings.endpoint = saved
        settings.key = key
    return settings


# ---------------------------------------------------------------------------
# The metadata tier
# ---------------------------------------------------------------------------


def _omit_value(value: object) -> object:
    """Return *value* as the metadata tier sends it, by metadata_only_data's rule."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return "[OMITTED]" if value else value
    if isinstance(value, dict):
        return {str(name): "[OMITTED]" for name in value}
    if isinstance(value, list):
        return []
    return "[OMITTED]"


def refusable_tenant_id(value: str) -> bool:
    """Whether a receiver may refuse *value* as a tenant_id (collector-contract.md).

    That is more than 256 code points, a character of general category Cc,
    or only White_Space characters, all in the value as sent: unlike
    store.validate_tenant_id, nothing is stripped first. "" is no tenant.
    """
    return value != "" and (
        len(value) > 256
        or any(unicodedata.category(char) == "Cc" for char in value)
        or all(char in _WHITE_SPACE for char in value)
    )


def meta_as_written(store: TraceStore, session_id: str) -> dict:
    """Return the object in the session's meta.json as written, or raise _Unreadable.

    The store loads ``parent_session_id`` through ``str()``, so an object, a
    list, a number or a bool there comes back as its repr. metadata_tier_meta
    checks each text field against this, so only a string meta.json holds goes.
    """
    try:
        path = store._session_file(session_id, "meta.json", "session metadata")
        # Read as the store reads it, so the same string compares equal.
        written = json.loads(path.read_text())
    except (OSError, ValueError, RecursionError) as exc:
        raise _Unreadable(f"meta.json cannot be read: {inert(exc)}") from None
    if not isinstance(written, dict):
        raise _Unreadable("meta.json is not a JSON object")
    return written


def metadata_tier_meta(meta: SessionMeta, omitted: Counter, written: dict | None = None) -> dict:
    """Return the session metadata the metadata tier sends, without contract fields.

    The fields in KEPT_META_FIELDS go as they are, without the empty ones
    ``SessionMeta.to_json`` leaves out too, when they have their type: a
    string, a count, a bool for ``redacted``, and a finite number >= 0 for
    the times and the duration. One of another type, or NaN, is left out.
    With *written*, meta.json as written (meta_as_written), a text field goes
    only when meta.json holds that same string; push always passes it.
    ``command``, ``tickets``, ``team``, ``workspace_id`` and fields this
    version does not know are left out. In ``attribution``, every string but
    ``agent_provider`` and ``agent_version`` becomes ``[OMITTED]``, and NaN
    or an infinity becomes null, as in an event line. *omitted* counts each
    value left out or replaced, by field.
    """
    body: dict = {}
    for name in KEPT_META_FIELDS:
        value = getattr(meta, name, None)
        if value is None or value == "" or value == 0:
            continue
        if name in _TEXT_META:
            usable = isinstance(value, str) and (written is None or written.get(name) == value)
        elif name in _COUNT_META:
            usable = not isinstance(value, bool) and usable_count(value) == value
        elif name == "redacted":
            usable = isinstance(value, bool)
        else:
            usable = usable_number(value) is not None
        if not usable:
            omitted[name] += 1
            continue
        body[name] = value
    for name in CLEARED_META_FIELDS:
        if getattr(meta, name, None):
            omitted[name] += 1
    attribution = meta.attribution if isinstance(meta.attribution, dict) else {}
    kept = {}
    for name, value in attribution.items():
        name = str(name)
        keep = name in KEPT_ATTRIBUTION_KEYS and isinstance(value, str)
        new = value if keep else _omit_value(value)
        if isinstance(new, float) and not math.isfinite(new):
            # Not JSON: the POST body would not parse.
            new = None
        if new != value:
            omitted[f"attribution.{name}"] += 1
        kept[name] = new
    if kept:
        body["attribution"] = kept
    for name in extra_fields(meta):
        omitted[str(name)] += 1
    return body


def metadata_tier_event(record: dict, seq: int | None, session_id: str, tenant_id: str,
                        omitted: Counter, *, _verification: dict | None = None,
                        _revision: dict | None = None) -> str:
    """Return one local event line as the metadata tier sends it, with ``seq``.

    *record* is the decoded line. Its ``data`` goes through
    metadata_only_data. Below a key it keeps, every value goes by the omit
    rule: an object keeps its key names, a list goes empty, and ``source``,
    ``reason``, ``stop_reason`` and ``status`` go only as a short label.
    ``read.sha256`` is dropped and each ``hook_config`` file keeps only its
    non-string values. ``prev_hash`` and fields this version does not know
    are left out. *omitted* counts what is left out or replaced, by field.
    A *seq* of None leaves ``seq`` out: a line a hook streams has no line
    number in a local file.
    """
    data = record.get("data")
    data = data if isinstance(data, dict) else {}
    sent, _changed = metadata_only_data(data, event_type=record.get("event_type", ""))
    # Only paired analysis can populate these reserved objects.
    sent.pop("verification", None)
    sent.pop("verification_revision", None)
    # log_decision's reason is the agent's own words even when it is one word.
    if record.get("event_type") == EventType.DECISION.value and isinstance(sent.get("reason"), str) and sent["reason"]:
        sent["reason"] = "[OMITTED]"
    for name, value in list(sent.items()):
        if name in ("read", "hook_config"):
            continue
        # metadata_only_data keeps its keys' values whole; below them, every
        # value goes by the omit rule, and a free-form string only as a label.
        if isinstance(value, dict):
            sent[name] = {str(k): _omit_value(v) for k, v in value.items()}
        elif isinstance(value, list):
            sent[name] = []
        elif (name in LABEL_KEYS and isinstance(value, str) and value
              and value not in _OWN_LABELS and not _LABEL.fullmatch(value)):
            sent[name] = "[OMITTED]"
    read = sent.get("read")
    if isinstance(read, dict):
        # agent-strace writes numbers here and a summary flag of true. Any
        # other value, even under a key metadata_only_data keeps, could hold
        # content, so it goes by the omit rule. A hash could confirm a guessed file.
        sent["read"] = {k: _omit_value(v) for k, v in read.items() if k != "sha256"}
    hook_files = sent.get("hook_config")
    if isinstance(hook_files, list):
        # Each hook settings file keeps whether an agent-strace hook is in it.
        # Its digest could confirm a guessed file, and its path names folders.
        sent["hook_config"] = [
            {str(k): _omit_value(v) for k, v in item.items()} if isinstance(item, dict) else _omit_value(item)
            for item in hook_files
        ]
    elif "hook_config" in sent:
        sent["hook_config"] = _omit_value(hook_files)
    for name, value in data.items():
        if name == "read" and isinstance(value, dict) and isinstance(sent.get("read"), dict):
            for inner, inner_value in value.items():
                if sent["read"].get(inner, _MISSING) != inner_value:
                    omitted[f"data.read.{inner}"] += 1
        elif sent.get(name, _MISSING) != value:
            omitted[f"data.{name}"] += 1
    known = {"event_type", "timestamp", "event_id", "session_id", "parent_id",
             "duration_ms", "data", "prev_hash", "redacted", "tenant_id", "seq"}
    for name in record:
        if name not in known:
            omitted[str(name)] += 1
    if _verification is not None:
        sent["verification"] = _verification
        if _revision is not None:
            sent["verification_revision"] = _revision
    duration = usable_number(record.get("duration_ms"))
    event_id = record.get("event_id")
    parent_id = record.get("parent_id")
    event = TraceEvent(
        event_type=EventType(record["event_type"]),
        timestamp=record["timestamp"],
        event_id=event_id if isinstance(event_id, str) else "",
        session_id=session_id,
        parent_id=parent_id if isinstance(parent_id, str) else "",
        duration_ms=duration,
        data=sent,
        prev_hash="",
        redacted=record.get("redacted") is True,
        tenant_id=tenant_id,
    )
    if seq is not None:
        setattr(event, "_unknown_fields", {"seq": seq})
    return event.to_json()


_MISSING = object()


# ---------------------------------------------------------------------------
# Reading one session
# ---------------------------------------------------------------------------


@dataclass
class Line:
    seq: int
    text: str


@dataclass
class SessionPlan:
    """One session as this run would send it. Planning itself never contacts the network."""

    session_id: str
    project: str
    body: dict
    meta_sha256: str
    lines: list[Line]
    # The local file's event lines and the highest seq among them: what the
    # collector's event_count and max_seq must equal.
    count: int
    max_seq: int
    # Bytes of events.ndjson read, up to the end of its last full line.
    size: int
    chain_ok: bool
    omitted: Counter
    root_hash: str = ""


def _meta_digest(body: dict) -> str:
    """SHA-256 of json.dumps(body, sort_keys=True): ", " and ": " separators, ASCII only."""
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def _validated_line(text: str, number: int | None, session_id: str) -> dict:
    """Validate one line before projection. Hooks supply no line number."""
    where = "the event" if number is None else f"line {number} of events.ndjson"
    record, problem = _read_event_record(text.rstrip("\r"))
    if problem:
        raise _Unreadable(f"{where} {problem}")
    named = record.get("session_id")
    if named not in (None, "", session_id):
        raise _Unreadable(f"{where} names another session")
    if usable_time(record.get("timestamp")) is None:
        raise _Unreadable(f"{where} has no usable timestamp")
    event_id = record.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        # The contract: a client does not send a line without event_id.
        raise _Unreadable(f"{where} has no event_id")
    return record


def _project_line(record: dict, number: int | None, session_id: str, tenant_id: str,
                  omitted: Counter, fact: dict | None = None, revision: dict | None = None) -> str:
    try:
        return metadata_tier_event(record, number, session_id, tenant_id, omitted,
                                   _verification=fact, _revision=revision)
    except (TypeError, ValueError) as exc:
        where = "the event" if number is None else f"line {number} of events.ndjson"
        raise _Unreadable(f"{where} cannot be sent: {inert(exc)}") from None


def _session_body(store: TraceStore, meta: SessionMeta, omitted: Counter) -> tuple[dict, str]:
    """Return the session metadata the metadata tier sends, and the tenant each line names.

    The metadata is without the contract fields. Raises _Unreadable when
    the session cannot go: its ID or its tenant_id is not one the contract
    accepts, or its meta.json cannot be read.
    """
    if not _CONTRACT_SESSION_ID.fullmatch(meta.session_id):
        raise _Unreadable("its ID is not one the collector contract accepts")
    body = metadata_tier_meta(meta, omitted, meta_as_written(store, meta.session_id))
    if body.get("tenant_id") and refusable_tenant_id(body["tenant_id"]):
        # The contract: a client does not send a tenant_id a receiver may refuse.
        raise _Unreadable("its tenant_id is not one the collector contract accepts")
    # Each line names the session's tenant as the body sends it, or none.
    return body, body.get("tenant_id", "")


_VERIFICATION_MAX_BYTES = 64 * 1024 * 1024
_VERIFICATION_MAX_EVENTS = 50_000


def _verified_lines(records: list[tuple[int, dict]], meta: SessionMeta, tenant_id: str,
                    omitted: Counter, *, chain_ok: bool, revision: bool,
                    github_run: GitHubRun | None) -> list[Line]:
    """Derive evidence from the same input before omitting event content."""
    from .verification import verification_for

    session_id = meta.session_id
    revisions = {}
    try:
        events = [
            TraceEvent.from_record({
                **record, "session_id": session_id,
                "data": record["data"] if isinstance(record.get("data"), dict) else {},
            })
            for _, record in records
        ]
        facts = verification_for(events, [seq for seq, _ in records])
        if facts and (revision or github_run is not None):
            from .revision_evidence import revisions_for

            revisions = revisions_for(
                events, facts, chain_ok=chain_ok, github_run=github_run,
                attribution=meta.attribution if isinstance(meta.attribution, dict) else {},
            )
    except (ValueError, TypeError, RecursionError, OverflowError):
        # Parser diagnostics may contain input. Never display them in push.
        raise _Unreadable("could not derive verification evidence") from None
    return [
        Line(seq, _project_line(record, seq, session_id, tenant_id, omitted, facts.get(i), revisions.get(i)))
        for i, (seq, record) in enumerate(records)
    ]


def _read_prefix(store: TraceStore, session_id: str, tenant_id: str, omitted: Counter, *,
                 verification: bool, require_complete_lines: bool = False):
    """Use the same bounded read and chain check for both upload formats."""
    from .audit import ChainVerifier

    lines: list[Line] = []
    originals: list[tuple[int, dict]] = []
    chain = ChainVerifier()
    size = 0
    try:
        path = store._session_file(session_id, "events.ndjson", "event stream")
        with contextlib.ExitStack() as stack:
            handle = stack.enter_context(path.open("rb")) if path.exists() else None
            end = os.fstat(handle.fileno()).st_size if handle is not None else 0
            if verification and end > _VERIFICATION_MAX_BYTES:
                raise _Unreadable("session exceeds the verification size limit")
            number = 0
            while size < end:
                chunk = handle.readline(end - size)
                if not chunk.endswith(b"\n"):
                    if require_complete_lines:
                        raise _Unreadable("incomplete last event")
                    break
                size += len(chunk)
                number += 1
                # agent-strace verify on the same bytes, split the way it
                # splits the whole file: splitlines also ends a line at CR.
                for piece in chunk.splitlines():
                    if piece.strip():
                        chain.add(piece.decode("utf-8", "surrogateescape"))
                text = chunk[:-1].decode("utf-8", "surrogateescape")
                if not text.strip(_BLANK):
                    continue
                record = _validated_line(text, number, session_id)
                if verification:
                    if len(originals) >= _VERIFICATION_MAX_EVENTS:
                        raise _Unreadable("session exceeds the verification event limit")
                    originals.append((number, record))
                else:
                    lines.append(Line(number, _project_line(record, number, session_id, tenant_id, omitted)))
    except (OSError, ValueError) as exc:
        raise _Unreadable(f"events.ndjson cannot be read: {inert(exc)}") from None
    return lines, originals, size, chain.result()


def plan_session(store: TraceStore, meta: SessionMeta, project: str, *,
                 verification: bool = False, revision: bool = False,
                 github_run: GitHubRun | None = None) -> SessionPlan:
    """Read one session and prepare what the metadata tier sends of it.

    Only full lines count: the bytes after the last LF can be a line a hook
    is still writing. The file is read one line at a time, up to its size
    when it was opened. Only --verification retains the original events
    during planning, bounded to one session of at most 64 MiB / 50k events.
    A blank line keeps its number, so ``seq`` stays the line number. Raises
    _Unreadable when a line is not an event this version can read, names
    another session, or has no usable timestamp or ``event_id``, or when the
    session's tenant_id is one a receiver may refuse: the collector contract
    says a client does not send those, and the counts could never match.
    """
    session_id = meta.session_id
    omitted: Counter = Counter()
    body, tenant_id = _session_body(store, meta, omitted)
    lines, originals, size, chain = _read_prefix(store, session_id, tenant_id, omitted, verification=verification)
    if verification:
        lines = _verified_lines(originals, meta, tenant_id, omitted, chain_ok=chain.ok,
                                revision=revision, github_run=github_run)
    meta_sha256 = _meta_digest(body)
    body = {**body, "upload_tier": TIER_METADATA}
    if lines:
        # With no event lines there is no copy to verify, such as a session a
        # --metadata-only hook streamed, so no chain result is claimed.
        body["local_chain_ok"] = chain.ok
    return SessionPlan(
        session_id=session_id,
        project=project,
        body=body,
        meta_sha256=meta_sha256,
        lines=lines,
        count=len(lines),
        max_seq=lines[-1].seq if lines else 0,
        size=size,
        chain_ok=chain.ok,
        omitted=omitted,
        root_hash=chain.root_hash,
    )


def batches(lines: list[Line], max_lines: int = BATCH_LINES, max_bytes: int = BATCH_BYTES) -> list[list[Line]]:
    """Split *lines* into batches of at most *max_lines* lines and *max_bytes* bytes.

    A body is each line's UTF-8 bytes plus its LF. A line longer than
    *max_bytes* is a batch of its own.
    """
    out: list[list[Line]] = []
    batch: list[Line] = []
    size = 0
    for line in lines:
        length = len(line.text.encode("utf-8")) + 1
        if batch and (len(batch) >= max_lines or size + length > max_bytes):
            out.append(batch)
            batch, size = [], 0
        batch.append(line)
        size += length
    if batch:
        out.append(batch)
    return out


def _body(lines: list[Line]) -> bytes:
    return "".join(line.text + "\n" for line in lines).encode("utf-8")


# ---------------------------------------------------------------------------
# What hook --metadata-only streams to AGENT_STRACE_ENDPOINT
# ---------------------------------------------------------------------------


class NotSent(Exception):
    """The metadata tier does not send this session or line. The text says why."""


def stream_session(store: TraceStore, session_id: str) -> tuple[dict, str]:
    """Return the POST /sessions body a ``--metadata-only`` hook streams, and the tenant its lines name.

    The body is the one push sends for the session's meta.json in *store*,
    with ``upload_tier: "metadata"`` and without ``local_chain_ok``: a hook
    that streams writes no event lines, so there is no local copy to verify.
    Raises NotSent when push would not send the session.
    """
    try:
        meta = store.load_meta(session_id)
    except FileNotFoundError:
        raise NotSent("it has no meta.json") from None
    except (OSError, TypeError, ValueError) as exc:
        raise NotSent(f"meta.json cannot be read: {inert(exc)}") from None
    try:
        body, tenant_id = _session_body(store, meta, Counter())
    except _Unreadable as exc:
        raise NotSent(str(exc)) from None
    return {**body, "upload_tier": TIER_METADATA}, tenant_id


def stream_line(store: TraceStore, session_id: str, event: TraceEvent) -> str:
    """Return a ``--metadata-only`` hook's event as push sends its line, without ``seq``.

    *event* is the one the hook would append to events.ndjson. The result is
    push's line for it, naming the tenant push names, and without ``seq``,
    since the line has no number in a local file. Raises NotSent when push
    would not send the session or the line, and for an event that names a
    tenant other than the session's, which the store would not write.
    """
    _body, tenant_id = stream_session(store, session_id)
    if event.tenant_id and tenant_id and event.tenant_id != tenant_id:
        raise NotSent("the event names a tenant other than the session's")
    try:
        record = _validated_line(event.to_json(), None, session_id)
        return _project_line(record, None, session_id, tenant_id, Counter())
    except _Unreadable as exc:
        raise NotSent(str(exc)) from None


# ---------------------------------------------------------------------------
# The upload ledger
# ---------------------------------------------------------------------------

UPLOADED = "uploaded"
SENDING = "sending"
# An uploaded entry with this field is a session a --metadata-only hook
# streamed: push had none of its lines to send and the collector took its
# metadata, but had this many events without seq. The status stays
# "uploaded", the one an earlier push reads as nothing left to send, so it
# skips the session too while the local copy is unchanged.
STREAMED_COUNT = "streamed_count"
# The same count, counted exactly: push read it from counts with max_seq 0,
# of a session the collector stores as the metadata tier, as a
# --metadata-only hook sends it, before any push posted the session there.
# It holds only on an uploaded entry whose streamed_count is the same. A push
# that does not know it writes a failed run's entry as sending, and an
# uploaded one anew without it, so what such a push leaves counts for nothing.
STREAMED_EXACT = "streamed_exact"
# How an uploaded entry with local lines and streamed ones was confirmed:
# SETTLED_BY_EXACT_COUNT, when the collector had every local line, the
# streamed_exact lines and no more. streamed_count stays on the entry, so a
# push that does not know these fields still leaves local_chain_ok out and
# checks for lost streamed lines.
SETTLED = "settled"
SETTLED_BY_EXACT_COUNT = "exact_count"


def ledger_path(store: TraceStore) -> Path:
    try:
        return store._store_file(LEDGER_FILE, "upload ledger")
    except ValueError as exc:
        raise PushError(f"cannot use {LEDGER_FILE}: {inert(exc)}") from None


def new_ledger() -> dict:
    return {"version": LEDGER_VERSION, "endpoints": {}}


def _is_ledger_version(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == LEDGER_VERSION


def read_ledger(path: Path, err, *, dry_run: bool = False) -> dict:
    """Return the ledger at *path*, or a new one when there is none.

    A JSON object with a ``version`` other than this one stops the run,
    whatever else it holds, since this version would write over it. Any
    other ledger that is not an object with ``version`` and ``endpoints`` is
    replaced, after a warning: the sessions are sent again, and the
    collector stores each line once.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return new_ledger()
    except (OSError, UnicodeDecodeError) as exc:
        raise PushError(f"cannot read {inert(path)}: {inert(exc)}") from None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict) and "version" in data and not _is_ledger_version(data["version"]):
        raise PushError(
            f"{inert(path)} has version {inert(data['version'])}, which this agent-strace "
            "does not write; nothing was sent"
        )
    if not isinstance(data, dict) or "version" not in data or not isinstance(data.get("endpoints"), dict):
        if dry_run:
            err.write(f"Warning: {inert(path)} cannot be read; a push would start a new one.\n")
        else:
            err.write(
                f"Warning: {inert(path)} cannot be read; starting a new one "
                "(the collector stores each line once).\n"
            )
        return new_ledger()
    return data


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def ledger_entry(ledger: dict, endpoint: str, session_id: str) -> dict | None:
    """Return the session's entry for *endpoint*, or None when it has no usable one."""
    sessions = ledger.get("endpoints", {}).get(endpoint, {})
    sessions = sessions.get("sessions") if isinstance(sessions, dict) else None
    entry = sessions.get(session_id) if isinstance(sessions, dict) else None
    if not isinstance(entry, dict):
        return None
    for name in ("confirmed_seq", "confirmed_count", "confirmed_bytes"):
        if _count(entry.get(name)) is None:
            return None
    if entry.get("status") not in (UPLOADED, SENDING):
        return None
    for name in ("tier", "sanitizer_version", "meta_sha256"):
        if not isinstance(entry.get(name), str):
            return None
    return entry


def _found_streamed(entry: dict) -> bool:
    """Tell whether an uploaded entry is a session push found streamed, with nothing to confirm.

    One settled by exact count had its own lines confirmed: it is up to date.
    """
    return bool(_count(entry.get(STREAMED_COUNT))) and not _settled(entry)


def _streamed_before(entry: dict | None) -> int:
    """Return the streamed_count of *entry*, whatever its status, or 0."""
    return (_count(entry.get(STREAMED_COUNT)) or 0) if entry else 0


def _streamed_exact(entry: dict | None) -> int:
    """Return the streamed lines an uploaded entry counted exactly, or 0."""
    if not entry or entry.get("status") != UPLOADED:
        return 0
    exact = _count(entry.get(STREAMED_EXACT))
    return exact if exact and exact == _count(entry.get(STREAMED_COUNT)) else 0


def _settled(entry: dict) -> bool:
    """Tell whether an uploaded entry is a session push settled by exact count."""
    return entry.get(SETTLED) == SETTLED_BY_EXACT_COUNT and _streamed_exact(entry) > 0


def _only_hooks_posted(entry: dict | None) -> bool:
    """Tell whether no push posted the session at this collector, as far as the ledger shows.

    So when it has no entry for the session, or one that a run wrote after
    counts with max_seq 0 showed it streamed, with nothing posted, and that
    no run has sent since. Only then is the collector's upload_tier the
    hooks' own: a receiver that sets the fields an update sends keeps push's.
    Before push posts such a session, the ledger gets the entry _posting
    makes, so a run that stops or is killed after the post shows it too.
    """
    return entry is None or (_streamed_exact(entry) > 0 and not entry["confirmed_count"])


def _posting(entry: dict | None, record: dict) -> dict:
    """Return the entry the ledger holds while push posts a session no push posted, as far as it shows.

    It is *record* as sending, and holds only the streamed_count *entry* had,
    not one this run's counts read first found. So a run after a stop or a
    kill reads the session as it would read *entry*: it reads the counts
    first just the same, and claims a chain result just the same. Only
    _only_hooks_posted tells it apart, as a push may have posted the session.
    """
    ahead = {**record, "status": SENDING, "updated_at": int(time.time())}
    ahead.pop(STREAMED_COUNT, None)
    if entry is not None and STREAMED_COUNT in entry:
        ahead[STREAMED_COUNT] = entry[STREAMED_COUNT]
    return ahead


def _fresh_record() -> dict:
    """Return the entry push starts from for a session the ledger has none for."""
    return {"confirmed_seq": 0, "confirmed_count": 0, "confirmed_bytes": 0, "meta_sha256": "", "status": SENDING}


_NO_ENTRY = object()


def _place_ahead(ledger: dict, endpoint: str, candidates: list, number: int) -> tuple[str, object] | None:
    """Give candidate *number* the entry _posting makes, when the ledger has none for it.

    The run writes it with the ledger after the session before, so a first
    push writes the ledger once a session, not twice. Return the session ID
    and what the ledger held for it, for _restore, or None.
    """
    if number >= len(candidates) or candidates[number].entry is not None:
        return None
    session_id = candidates[number].meta.session_id
    # The session before it set its own entry, so the endpoint's sessions exist.
    sessions = ledger["endpoints"][endpoint]["sessions"]
    held = sessions.get(session_id, _NO_ENTRY)
    sessions[session_id] = _posting(None, {**_fresh_record(), "tier": TIER_METADATA,
                                           "sanitizer_version": METADATA_RULES_VERSION})
    return session_id, held


def _restore(ledger: dict, endpoint: str, placed: tuple[str, object]) -> None:
    """Put back what the ledger held for a session _place_ahead gave an entry, which went unsent."""
    session_id, held = placed
    sessions = ledger["endpoints"][endpoint]["sessions"]
    if held is _NO_ENTRY:
        sessions.pop(session_id, None)
    else:
        sessions[session_id] = held


def _as_sent(plan: SessionPlan, claims: bool) -> SessionPlan:
    """Return *plan* with the body push posts: with local_chain_ok only when it *claims* a chain result.

    While the collector may hold lines a hook streamed, which this machine
    never had, the body claims no chain result for the collector's copy.
    """
    if claims:
        return plan
    return replace(plan, body={name: value for name, value in plan.body.items() if name != "local_chain_ok"})


def _reads_counts_first(plan: SessionPlan, entry: dict | None) -> bool:
    """Tell whether push reads the collector's counts before it posts anything.

    It does for a session with no event lines here, and for one the ledger
    has confirmed no line of and found no streamed lines for: a new session,
    or one whose runs all failed. The hooks may have streamed lines for it,
    and a body posted first would claim a chain result for them.
    """
    if not plan.lines:
        return True
    return not _streamed_before(entry) and not (entry and entry["confirmed_count"])


def earlier_rules(entry: dict | None) -> list[dict]:
    """Return the entry's ``earlier_rules``: each {sanitizer_version, up_to_seq} that is usable."""
    found = entry.get("earlier_rules") if entry is not None else None
    if not isinstance(found, list):
        return []
    return [
        {"sanitizer_version": item["sanitizer_version"], "up_to_seq": item["up_to_seq"]}
        for item in found
        if isinstance(item, dict) and isinstance(item.get("sanitizer_version"), str)
        and _count(item.get("up_to_seq")) is not None
    ]


def _set_entry(ledger: dict, endpoint: str, session_id: str, entry: dict) -> None:
    endpoints = ledger.setdefault("endpoints", {})
    record = endpoints.get(endpoint)
    if not isinstance(record, dict) or not isinstance(record.get("sessions"), dict):
        record = {"sessions": {}}
        endpoints[endpoint] = record
    record["sessions"][session_id] = entry


def write_ledger(path: Path, ledger: dict) -> None:
    try:
        write_atomic(path, json.dumps(ledger, indent=2, sort_keys=True) + "\n", mode=0o600)
    except (OSError, ValueError) as exc:
        raise PushError(f"could not write {inert(path)}: {inert(exc)}") from None


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


@dataclass
class Clock:
    """What retries wait with; tests give their own."""

    sleep: Callable[[float], None] = time.sleep
    random: Callable[[], float] = random.random
    time: Callable[[], float] = time.time


@dataclass
class _Answer:
    status: int
    document: object = None
    request_id: str = ""
    retry_after: int | None = None
    secrets: frozenset = frozenset()

    def error(self) -> dict:
        if isinstance(self.document, dict) and isinstance(self.document.get("error"), dict):
            return self.document["error"]
        return {}

    def code(self) -> str:
        code = self.error().get("code")
        return code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else ""

    def public_code(self) -> str:
        """Return the code for the ledger: a public contract code, or http_<status>."""
        code = self.code()
        return code if code in PUBLIC_ERROR_CODES else f"http_{self.status}"

    def request_label(self) -> str:
        """Return the request ID to show, with the key and anything in its shape redacted."""
        from .login import redact

        return redact(self.request_id, self.secrets)

    def describe(self) -> str:
        """Return "HTTP 503 unavailable: message (request ID x)"."""
        from .login import receiver_text, redact

        text = f"HTTP {self.status}"
        if self.code():
            text += f" {self.code()}"
        message = self.error().get("message")
        if not message and isinstance(self.document, dict) and isinstance(self.document.get("error"), str):
            message = self.document["error"]
        if isinstance(message, str) and receiver_text(message):
            text += f": {receiver_text(message, self.secrets)}"
        if 300 <= self.status < 400:
            text += " (redirects are not followed; give the final URL)"
        if self.request_id:
            text += f" (request ID {self.request_id})"
        return redact(text, self.secrets)


def _seconds(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def retry_after(headers, document: object, now: float) -> int | None:
    """Return the seconds a 429 or 503 asks to wait, or None when it does not say.

    The ``Retry-After`` header wins: whole seconds, or an HTTP date. Then
    the envelope's ``retry_after``.
    """
    values = headers.get_all("Retry-After") if headers is not None else None
    if values and len(values) == 1:
        value = values[0].strip()
        if value.isdigit() and value.isascii():
            return int(value) if len(value) <= 9 else MAX_WAIT + 1
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            when = None
        if when is not None and when.tzinfo is not None:
            return max(0, int(when.timestamp() - now + 0.999))
    if isinstance(document, dict) and isinstance(document.get("error"), dict):
        return _seconds(document["error"].get("retry_after"))
    return None


# A TLS connection the other side cut: over https, what a reset is over http.
_TLS_CUTS: tuple = (ssl.SSLEOFError, ssl.SSLZeroReturnError) if ssl is not None else ()


def _classify(exc: BaseException, secrets_sent) -> _Network:
    """Return the _Network for an exception a request raised."""
    from .login import receiver_text

    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    detail = receiver_text(reason, secrets_sent) or type(reason).__name__
    if isinstance(reason, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError,
                           http.client.IncompleteRead, *_TLS_CUTS)):
        return _Network(detail, reset=True, retry=True)
    if isinstance(reason, (TimeoutError, ConnectionError, socket.gaierror)):
        return _Network(detail, reset=False, retry=True)
    return _Network(detail, reset=False, retry=False)


class Client:
    """The contract requests push makes, without following redirects."""

    def __init__(self, endpoint: str, key: str, opener=None, clock: Clock | None = None,
                 timeout: float = REQUEST_TIMEOUT) -> None:
        self.endpoint = endpoint
        self.key = key
        if opener is None:
            # Over plain HTTP a proxy would see the key, so http goes direct.
            plain = urllib.parse.urlsplit(endpoint).scheme == "http"
            opener = no_redirect_opener(proxies={} if plain else None)
        self.opener = opener
        self.clock = clock or Clock()
        self.timeout = timeout
        self.secrets = frozenset({key})

    def request(self, method: str, path: str, *, body: bytes | None = None,
                content_type: str = "") -> _Answer:
        headers = {
            "Accept": "application/json",
            CONTRACT_HEADER: str(CONTRACT_VERSION),
            REQUEST_ID_HEADER: secrets.token_hex(16),
            "Authorization": f"Bearer {self.key}",
        }
        if body is not None:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(self.endpoint + path, data=body, headers=headers, method=method)
        try:
            try:
                response = self.opener.open(request, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                raw = response.read(MAX_ANSWER_BYTES + 1)
                answer = _Answer(
                    status=response.status,
                    request_id=request_id_from(response.headers.get_all(REQUEST_ID_HEADER) or []),
                    secrets=self.secrets,
                )
                if len(raw) <= MAX_ANSWER_BYTES:
                    try:
                        answer.document = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        answer.document = None
                if answer.status in WAIT_STATUSES:
                    answer.retry_after = retry_after(response.headers, answer.document, self.clock.time())
                return answer
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            raise _classify(exc, self.secrets) from None


class _Waiter:
    """Sleeps between tries, and keeps a run from waiting too long in all."""

    def __init__(self, clock: Clock, err) -> None:
        self.clock = clock
        self.err = err
        self.waited = 0.0
        self.unavailable = 0

    def _sleep(self, seconds: float, why: str) -> None:
        self.err.write(f"{why}; trying again in {max(1, round(seconds))} s.\n")
        self.err.flush()
        self.clock.sleep(seconds)
        self.waited += seconds

    def backoff(self, failures: int, why: str) -> None:
        delay = min(BACKOFF_MAX, BACKOFF_BASE * 2 ** (failures - 1))
        delay *= 0.5 + self.clock.random() / 2
        if self.waited + delay > RUN_WAIT:
            raise PushError(f"{why}; this run has waited {round(self.waited)} s, so it stops here")
        self._sleep(delay, why)

    def collector_wait(self, answer: _Answer) -> None:
        """Wait as a 429 or 503 asks, or stop the run when that is too long."""
        self.unavailable += 1
        seconds = answer.retry_after
        if seconds is None:
            seconds = min(BACKOFF_MAX, BACKOFF_BASE * 2 ** (self.unavailable - 1))
        seconds = max(1, seconds)
        if seconds > MAX_WAIT or self.waited + seconds > RUN_WAIT:
            raise PushError(
                f"the collector answered {answer.describe()} and asks to wait {seconds} s. "
                "Nothing was lost: the next push goes on from here"
            )
        self._sleep(seconds, f"The collector answered {answer.describe()}")


# ---------------------------------------------------------------------------
# One run
# ---------------------------------------------------------------------------


def _redact_output(text: str, secrets: frozenset) -> str:
    """Return *text* with each of *secrets* as [redacted].

    Only the secrets themselves: text that only looks like a key, such as a
    path with "ast_" in it, is a session's or the user's own and stays.
    """
    from .login import REDACTED

    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text


class _Redacting:
    """A text stream that never writes the key: the last guard before the terminal.

    Every message that holds collector text redacts it where it is made;
    this catches one that a later change forgets to.
    """

    def __init__(self, stream) -> None:
        self.stream = stream
        self.secrets: frozenset = frozenset()

    def write(self, text: str) -> int:
        return self.stream.write(_redact_output(text, self.secrets))

    def flush(self) -> None:
        self.stream.flush()


_REFUSED_EVERY_SESSION = (
    "The collector answered HTTP 403 to every session in this run, "
    "so this machine's key may not be allowed to send to it.\n"
)


def _key_refused(answer: _Answer) -> PushError:
    return PushError(
        f"the collector refused this machine's key: {answer.describe()}. "
        "Run agent-strace login again"
    )


class Uploader:
    """Sends sessions to one collector and confirms them by count."""

    def __init__(self, client: Client, clock: Clock, err) -> None:
        self.client = client
        self.waiter = _Waiter(clock, err)
        self.counts_checked = False
        # Sessions a 403 failed in this run; each 403 ends its session.
        self.refused_for_key = 0
        # The upload_tier of the session in the last counts read.
        self.stored_tier: object = None

    # -- requests ------------------------------------------------------------

    def call(self, method: str, path: str, *, body: bytes | None = None,
             content_type: str = "", may_split: bool = False, one_line: bool = False) -> _Answer:
        """Send one request, and retry it as the contract says.

        A 429 or 503 waits as long as the collector asks and does not count
        as a failure. A dropped connection or a 500, 502 or 504 is tried
        MAX_ATTEMPTS times in all, with backoff. With *may_split*, a reset
        raises _Split at once instead: the body may be over the collector's
        limit, which Python's HTTP client shows as a reset, not a 413. With
        *one_line*, a reset is tried ONE_LINE_RESET_ATTEMPTS times in all.
        """
        failures = 0
        while True:
            try:
                answer = self.client.request(method, path, body=body, content_type=content_type)
            except _Network as exc:
                if exc.reset and may_split:
                    raise _Split() from None
                if not exc.retry:
                    raise PushError(f"could not reach the collector: {exc}") from None
                failures += 1
                if failures >= (ONE_LINE_RESET_ATTEMPTS if exc.reset and one_line else MAX_ATTEMPTS):
                    raise
                self.waiter.backoff(failures, f"Could not reach the collector ({exc})")
                continue
            if answer.status in WAIT_STATUSES:
                self.waiter.collector_wait(answer)
                continue
            # The next 429 or 503 without Retry-After backs off from the start.
            self.waiter.unavailable = 0
            if answer.status in RETRY_STATUSES:
                failures += 1
                if failures >= MAX_ATTEMPTS:
                    return answer
                self.waiter.backoff(failures, f"The collector answered {answer.describe()}")
                continue
            return answer

    def _check_answer(self, answer: _Answer, what: str) -> None:
        """Stop the run for answers that no other session would get past.

        That is a 401, a redirect, and a 404, 405 or 501. A 404 to
        GET /sessions/<id> names a missing session, so only the other routes
        take it as a route the collector does not serve. A 403 is the
        contract's ``forbidden``, "the key cannot do this": a collector can
        refuse one session for this key, such as one over what the key's tier
        takes, and take the next. Every request push makes is for one session,
        so a 403 fails only that session, and logging in again would not help.
        """
        if answer.status == 401:
            raise _key_refused(answer)
        if answer.status == 403:
            self.refused_for_key += 1
            raise _SessionFailed(answer.public_code(),
                                 f"the collector refused this session for this key: {answer.describe()}")
        if 300 <= answer.status < 400:
            raise PushError(f"{what}: {answer.describe()}")
        if answer.status in NOT_SERVED_STATUSES and not (
            answer.status == 404 and what == "GET /sessions/<id>"
        ):
            raise PushError(f"the collector does not serve {what}: {answer.describe()}")

    def post_session(self, body: dict) -> None:
        data = json.dumps(body).encode("utf-8")
        try:
            answer = self.call("POST", "/sessions", body=data, content_type="application/json")
        except _Network as exc:
            raise PushError(f"could not reach the collector: {exc}") from None
        self._check_answer(answer, "POST /sessions")
        if answer.status != 200:
            raise _SessionFailed(answer.public_code(),
                                 f"the collector refused its metadata: {answer.describe()}")

    def counts(self, session_id: str, *, missing_ok: bool = False) -> tuple[int, int] | None:
        """Return the collector's event_count and max_seq for the session.

        With *missing_ok*, a session the collector does not have is None.
        """
        path = "/sessions/" + urllib.parse.quote(session_id, safe="")
        try:
            answer = self.call("GET", path)
        except _Network as exc:
            raise PushError(f"could not reach the collector: {exc}") from None
        self._check_answer(answer, "GET /sessions/<id>")
        if answer.status == 404:
            if missing_ok:
                return None
            raise _SessionFailed("not_found", f"the collector has no such session: {answer.describe()}")
        if answer.status != 200:
            raise _SessionFailed(answer.public_code(),
                                 f"could not read the collector's counts: {answer.describe()}")
        if not isinstance(answer.document, dict):
            raise _SessionFailed("unexpected_answer",
                                 f"the collector's counts are not a JSON object: {answer.describe()}")
        count = _count(answer.document.get("event_count"))
        max_seq = _count(answer.document.get("max_seq"))
        if count is None or max_seq is None:
            raise PushError(
                "the collector does not report event_count and max_seq, so push cannot "
                "confirm uploads; nothing more was sent"
            )
        self.stored_tier = answer.document.get("upload_tier")
        return count, max_seq

    def post_events(self, session_id: str, lines: list[Line], attempt: int = 1) -> None:
        """Send *lines* in one POST /events, splitting it after a reset or a 413."""
        body = _body(lines)
        try:
            answer = self.call("POST", "/events", body=body, content_type="application/x-ndjson",
                               may_split=len(lines) > 1, one_line=len(lines) == 1)
        except _Split:
            self._split(session_id, lines)
            return
        except _Network as exc:
            if exc.reset:
                raise _SessionFailed(
                    "connection_reset",
                    f"the collector closed the connection on the line with seq {lines[0].seq} "
                    f"({len(body)} bytes), maybe over its body limit: {exc}",
                ) from None
            raise PushError(f"could not reach the collector: {exc}") from None
        self._check_answer(answer, "POST /events")
        if answer.status == 413:
            if len(lines) > 1:
                self._split(session_id, lines)
                return
            raise _SessionFailed(
                "payload_too_large",
                f"the line with seq {lines[0].seq} ({len(body)} bytes) is over the collector's "
                f"body limit: {answer.describe()}",
            )
        if answer.status not in (200, 202):
            raise _SessionFailed(answer.public_code(),
                                 f"the collector refused a batch: {answer.describe()}")
        if not isinstance(answer.document, dict):
            raise _SessionFailed("unexpected_answer",
                                 f"the collector's answer to a batch is not a JSON object: {answer.describe()}")
        accepted = _count(answer.document.get("accepted"))
        errors = _count(answer.document.get("errors"))
        if accepted is None or errors is None or accepted + errors != len(lines):
            raise _SessionFailed(
                "unexpected_answer",
                f"the collector's answer to a batch of {_plural(len(lines), 'line')} does not count them: "
                f"{answer.describe()}",
            )
        if errors == 0:
            return
        self._refused(session_id, lines, answer, errors, attempt)

    def _split(self, session_id: str, lines: list[Line]) -> None:
        middle = len(lines) // 2
        self.post_events(session_id, lines[:middle])
        self.post_events(session_id, lines[middle:])

    def _refused(self, session_id: str, lines: list[Line], answer: _Answer, errors: int,
                 attempt: int) -> None:
        """Handle a batch with refused lines.

        Only ``internal_error`` lines are sent again, with backoff. Any other
        code, or a refusal the answer does not list, stops the session: the
        line is not stored, so the counts could not match.
        """
        from .login import receiver_text

        refused = answer.document.get("refused")
        entries = []
        if isinstance(refused, list):
            for entry in refused:
                number = _count(entry.get("line")) if isinstance(entry, dict) else None
                code = entry.get("code") if isinstance(entry, dict) else None
                if number is None or not 1 <= number <= len(lines) or not isinstance(code, str):
                    entries = None
                    break
                entries.append((lines[number - 1], code))
        if not entries or len(entries) != errors:
            raise _SessionFailed(
                "refused",
                f"the collector refused {errors} of {_plural(len(lines), 'line')} without saying which: "
                f"{answer.describe()}",
            )
        final = [(line, code) for line, code in entries if code != "internal_error"]
        if final:
            named = ", ".join(
                f"seq {line.seq} ({receiver_text(code, answer.secrets)})" for line, code in final[:5]
            )
            more = f" and {len(final) - 5} more" if len(final) > 5 else ""
            raise _SessionFailed("refused", f"the collector refused {named}{more}")
        again = [line for line, _code in entries]
        if attempt >= MAX_ATTEMPTS:
            raise _SessionFailed(
                "internal_error",
                f"the collector failed to store {_plural(len(again), 'line')} {MAX_ATTEMPTS} times "
                f"(request ID {answer.request_label() or 'none'})",
            )
        self.waiter.backoff(attempt, f"The collector failed to store {_plural(len(again), 'line')}")
        self.post_events(session_id, again, attempt + 1)

    # -- one session -----------------------------------------------------------

    def streamed_counts(self, session_id: str) -> tuple[int, int, bool] | None:
        """Read the counts before anything is sent; return them, or None for no such session.

        A line with a seq is stored once, so when a collector has more events
        than its max_seq, at least the difference have none, as hooks stream
        them. The third value tells whether the collector stores the session
        with ``upload_tier: "metadata"``.
        """
        found = self.counts(session_id, missing_ok=True)
        if found is None:
            return None
        # It reports the counts, so this run's check before a batch is done.
        self.counts_checked = True
        return found[0], found[1], self.stored_tier == TIER_METADATA

    def upload(self, plan: SessionPlan, start_seq: int) -> tuple[int, int]:
        """Send the lines after *start_seq* and the metadata; return the collector's counts."""
        pending = [line for line in plan.lines if line.seq > start_seq]
        if pending:
            self.post_session(plan.body)
            if not self.counts_checked:
                # Before the first batch of the run: a collector that cannot
                # count would also store a resent line twice.
                self.counts(plan.session_id)
                self.counts_checked = True
            for batch in batches(pending):
                self.post_events(plan.session_id, batch)
        self.post_session(plan.body)
        return self.counts(plan.session_id)


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


@dataclass
class _Candidate:
    """A session that may have something to send, before its events are read."""

    meta: SessionMeta
    project: str
    entry: dict | None


@dataclass
class _Selection:
    candidates: list[_Candidate] = field(default_factory=list)
    unreadable: list[tuple[str, str]] = field(default_factory=list)
    off: int = 0
    unlisted: int = 0
    unclear: int = 0
    up_to_date: int = 0
    # Unchanged sessions an earlier run found streamed: skipped like the up to date.
    streamed: int = 0
    other_tier: list[str] = field(default_factory=list)
    # (session ID, version) of sessions sent with rules this version does not use.
    newer_rules: list[tuple[str, str]] = field(default_factory=list)
    unknown_rules: list[tuple[str, str]] = field(default_factory=list)


_UNLISTED = object()
_UNCLEAR = object()


def _choice(projects: dict, project: str) -> object:
    """Return the project's upload choice: True, False, _UNLISTED, or what else push.json holds.

    login writes {"upload": true} or {"upload": false}; any other shape is
    no choice push can act on.
    """
    from .push_controls import excluded

    if project not in projects:
        return _UNLISTED
    choice = projects[project]
    if isinstance(choice, dict) and choice.get("upload") is True and excluded(projects, project):
        return False
    return choice.get("upload", _UNCLEAR) if isinstance(choice, dict) else _UNCLEAR


def select_sessions(store: TraceStore, settings: Settings, ledger: dict, *,
                    allowed: dict[str, str] | None = None, started: float | None = None) -> _Selection:
    """Pick the sessions this run may send, oldest first, from their metadata alone.

    A session goes when its project has ``"upload": true`` in push.json. A
    project turned off, or one login has not listed, sends nothing. A
    session whose ledger entry says ``uploaded`` with its file and metadata
    unchanged is up to date and is not read again. No events.ndjson is read
    here: plans() reads one session at a time.
    """
    from .login import project_fallback, session_project

    selection = _Selection()
    try:
        if started is not None and allowed is not None:
            sessions = [store.load_meta(sid) for sid in allowed]
        else:
            sessions = store.list_sessions()
    except (OSError, ValueError) as exc:
        raise PushError(f"could not read the trace store {inert(store.base_dir)}: {inert(exc)}") from None
    fallback = project_fallback(store)
    choices = {}
    for meta in reversed(sessions):
        project = session_project(meta, fallback)
        if allowed is not None and allowed.get(meta.session_id) != project:
            continue
        if started is not None and meta.started_at != started:
            continue
        if project not in choices:
            choices[project] = _choice(settings.projects, project)
        choice = choices[project]
        if choice is False:
            selection.off += 1
            continue
        if choice is _UNLISTED:
            selection.unlisted += 1
            continue
        if choice is not True:
            selection.unclear += 1
            continue
        entry = ledger_entry(ledger, settings.endpoint, meta.session_id) if settings.endpoint else None
        if entry is not None and entry["status"] == UPLOADED and _unchanged(store, meta, entry):
            _count_unchanged(selection, entry)
            continue
        if entry is not None and entry["tier"] != TIER_METADATA:
            selection.other_tier.append(meta.session_id)
            continue
        version = entry["sanitizer_version"] if entry is not None else METADATA_RULES_VERSION
        order = _rules_order(version)
        if order == 1:
            # Its new lines would go with older rules than the lines before them.
            selection.newer_rules.append((meta.session_id, version))
            continue
        if order is None:
            selection.unknown_rules.append((meta.session_id, version))
            continue
        selection.candidates.append(_Candidate(meta, project, entry))
    return selection


def plans(store: TraceStore, selection: _Selection, *, verification: bool = False,
          revision: bool = False, github_run: GitHubRun | None = None):
    """Yield the plan of each candidate with something to send, reading one session at a time.

    A session that cannot be sent goes to ``selection.unreadable``. One whose
    lines and metadata are what the ledger confirmed is up to date.
    """
    for candidate in selection.candidates:
        try:
            plan = plan_session(store, candidate.meta, candidate.project, verification=verification,
                                revision=revision, github_run=github_run)
        except _Unreadable as exc:
            selection.unreadable.append((candidate.meta.session_id, str(exc)))
            continue
        entry = candidate.entry
        if entry is not None and entry["status"] == UPLOADED and (
            entry["confirmed_seq"], entry["confirmed_count"], entry["meta_sha256"]
        ) == (plan.max_seq, plan.count, plan.meta_sha256):
            _count_unchanged(selection, entry)
            continue
        yield plan


def _count_unchanged(selection: _Selection, entry: dict) -> None:
    """Count an uploaded session left as the ledger has it: up to date, or streamed."""
    if _found_streamed(entry):
        selection.streamed += 1
    else:
        selection.up_to_date += 1


# A version of the metadata rules: a number as push writes it, without
# leading zeros, short enough for int().
_RULES_VERSION = re.compile(r"0|[1-9][0-9]{0,8}")


def _rules_order(version: str) -> int | None:
    """Return -1, 0 or 1 as *version* is older than, the same as or newer than
    these rules, or None for a version that is not a number push writes."""
    if not _RULES_VERSION.fullmatch(version):
        return None
    number, current = int(version), int(METADATA_RULES_VERSION)
    return (number > current) - (number < current)


def _older_rules(version: str) -> bool:
    """Tell whether *version* is an earlier version of the metadata rules than this one."""
    return _rules_order(version) == -1


def _unchanged(store: TraceStore, meta: SessionMeta, entry: dict) -> bool:
    """Tell, without reading events.ndjson, that nothing new is in it or in meta.json.

    An entry from another tier or other rules has a digest of those rules,
    which cannot be compared: the file's size alone tells, and new metadata
    goes with the next new lines.
    """
    try:
        path = store._session_file(meta.session_id, "events.ndjson", "event stream")
        size = path.stat().st_size if path.exists() else 0
    except (OSError, ValueError):
        return False
    if size != entry["confirmed_bytes"]:
        return False
    if entry["tier"] != TIER_METADATA or entry["sanitizer_version"] != METADATA_RULES_VERSION:
        return True
    try:
        written = meta_as_written(store, meta.session_id)
    except _Unreadable:
        return False
    return _meta_digest(metadata_tier_meta(meta, Counter(), written)) == entry["meta_sha256"]


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _skipped_lines(selection: _Selection) -> list[str]:
    lines = []
    if selection.off:
        # Turned off at login, with push off or in a discovery review.
        lines.append(
            f"{_plural(selection.off, 'session')} in projects turned off "
            "(run agent-strace push on in a project to turn it on)"
        )
    if selection.unlisted:
        lines.append(
            f"{_plural(selection.unlisted, 'session')} in projects login has not listed "
            "(run agent-strace login to choose)"
        )
    if selection.unclear:
        lines.append(
            f"{_plural(selection.unclear, 'session')} in projects whose choice is not true or false "
            "(run agent-strace login to choose)"
        )
    return lines


def _summary_tail(selection: _Selection, out) -> None:
    skipped = _skipped_lines(selection)
    if skipped:
        out.write("Not sent: " + "; ".join(skipped) + ".\n")
    for session_id in selection.other_tier:
        out.write(f"  {inert(session_id)}  not sent: the ledger says it was sent with another tier\n")
    for session_id, version in selection.newer_rules:
        out.write(
            f"  {inert(session_id)}  not sent: it was sent with metadata rules {inert(version)}, "
            "newer than these; upgrade agent-strace\n"
        )
    for session_id, version in selection.unknown_rules:
        out.write(
            f"  {inert(session_id)}  not sent: the ledger names metadata rules "
            f"{inert(version[:32])}, which push does not know\n"
        )
    for session_id, reason in selection.unreadable:
        out.write(f"  {inert(session_id)}  not sent: {reason}\n")


def run_dry(settings: Settings, store: TraceStore, selection: _Selection, ledger: dict, show: bool,
            out, *, verification: bool = False, revision: bool = False,
            github_run: GitHubRun | None = None) -> int:
    """Print what a run would upload. Nothing is uploaded or written.

    Only with *show* are the lines kept until the end, since they are printed.
    Returns 1 when a run would leave a session out and exit 1 for it, as
    push_store does, else 0. The caller turns ``settings.problem`` into 1.
    """
    if github_run is not None:
        out.write("Dry run: queried GitHub. Nothing was uploaded to the collector.\n")
    else:
        out.write("Dry run: nothing was sent.\n")
    if settings.endpoint:
        out.write(f"Endpoint: {inert(settings.endpoint)} (from {settings.source})\n")
    else:
        out.write("Endpoint: none\n")
    if settings.problem:
        out.write(f"A push would stop: {settings.problem}.\n")
        settings.problem_shown = True
    if not store.base_dir.is_dir():
        out.write(_no_store_line(store))
        return 0
    out.write("Tier: metadata. --show prints each body and line as it would be sent.\n")
    total_lines = 0
    total_bytes = 0
    omitted: Counter = Counter()
    rows = []
    for plan in plans(store, selection, verification=verification, revision=revision, github_run=github_run):
        entry = ledger_entry(ledger, settings.endpoint, plan.session_id) if settings.endpoint else None
        # As a run whose counts read first find nothing of the session: one
        # that reads none first claims no passed chain.
        plan = _as_sent(plan, not _streamed_before(entry) and (_reads_counts_first(plan, entry) or not plan.chain_ok))
        start = entry["confirmed_seq"] if entry else 0
        pending = [line for line in plan.lines if line.seq > start]
        posts = 2 if pending else 1
        size = len(_body(pending)) + posts * len(json.dumps(plan.body).encode("utf-8"))
        total_lines += len(pending)
        total_bytes += size
        omitted.update(plan.omitted)
        span = f", seq {pending[0].seq}-{pending[-1].seq}" if pending else ""
        text = (f"  {inert(plan.session_id)}  {inert(plan.project)}  "
                f"{_plural(len(pending), 'line')}{span}, {size} bytes")
        rows.append((plan.session_id, plan.body if show else None, pending if show else [], text))
    out.write(
        f"Would send {_plural(len(rows), 'session')}, "
        f"{_plural(total_lines, 'event line')}, {total_bytes} bytes in all"
        + (":\n" if rows else ".\n")
    )
    for _session_id, _body_sent, _pending, text in rows:
        out.write(text + "\n")
    if selection.up_to_date:
        out.write(f"Up to date: {_plural(selection.up_to_date, 'session')}.\n")
    if selection.streamed:
        out.write(f"Streamed, not confirmable: {_plural(selection.streamed, 'session')}.\n")
    if omitted:
        out.write("Values left out or replaced, by field (count of values):\n")
        width = max(len(name) for name in omitted)
        for name, count in sorted(omitted.items(), key=lambda item: (-item[1], item[0])):
            out.write(f"  {inert(name):<{width}}  {count}\n")
    out.write("Every line leaves out prev_hash; the collector chains the lines it stores.\n")
    _summary_tail(selection, out)
    if show:
        for session_id, body, pending, _text in rows:
            out.write(f"\n--- {inert(session_id)}: POST /sessions\n")
            out.write(json.dumps(body, indent=2, sort_keys=True) + "\n")
            if pending:
                out.write(f"--- {inert(session_id)}: POST /events, {_plural(len(pending), 'line')}\n")
                for line in pending:
                    out.write(line.text + "\n")
    return 1 if _not_sent(selection) else 0


def _not_sent(selection: _Selection) -> int:
    """Count the sessions a run leaves out and exits 1 for: unreadable, or held back by the ledger."""
    return (len(selection.unreadable) + len(selection.other_tier)
            + len(selection.newer_rules) + len(selection.unknown_rules))


def _no_store_line(store: TraceStore) -> str:
    return (f"No sessions in {inert(store.base_dir)}; nothing to push. "
            "Review other projects with agent-strace push --discover DIR.\n")


def _push_one(uploader: Uploader, plan: SessionPlan, ledger: dict,
              endpoint: str, save=None, placed: bool = False) -> tuple[bool | str | None, str]:
    """Upload one session and record the result in *ledger*. Return (uploaded, message).

    *save* writes the ledger. It is called before the first post of a
    session that, as far as the ledger shows, no push posted (see _posting),
    unless *placed*: the ledger had no entry for the session, and the one
    _place_ahead gave it is written already.

    *uploaded* is None for a session a ``--metadata-only`` hook streamed:
    neither uploaded nor a failure. Its entry records that, with the
    collector's count, so later runs skip it until the local copy changes.
    A collector that has fewer events than that count, plus the lines this
    run sent, lost lines the hooks streamed: a failure. While the entry has
    the count, the session's body has no local_chain_ok, and a failure keeps
    the count unless it shows those lines gone. A session the ledger has
    confirmed no line of gets the count before its first body when the
    counts read first show more events than max_seq: at least the difference.

    *uploaded* is SETTLED_BY_EXACT_COUNT for a session with lines here whose
    streamed lines push counted exactly (see STREAMED_EXACT), when the
    collector has the local file's max_seq and as many events as the local
    lines and those streamed lines: the local lines are confirmed by count,
    as for any session.
    """
    entry = None if placed else ledger_entry(ledger, endpoint, plan.session_id)
    start = entry["confirmed_seq"] if entry else 0
    streamed_before = _streamed_before(entry)
    # The streamed lines counted exactly, 0 when they are not: from the
    # entry, or from this run's counts read first.
    exact = _streamed_exact(entry)
    hooks_only = _only_hooks_posted(entry)
    # A failure keeps streamed_count: the collector still has those lines,
    # so the next run claims no chain result and checks for lost ones.
    record = dict(entry) if entry else _fresh_record()
    # This run posts, or counts again: what the entry counted exactly, or
    # settled by it, holds only where this run writes it anew.
    record.pop(STREAMED_EXACT, None)
    record.pop(SETTLED, None)
    # Lines after the confirmed seq go with these rules; the entry says up to
    # which seq the earlier ones were used.
    earlier = earlier_rules(entry)
    if entry is not None and entry["sanitizer_version"] != METADATA_RULES_VERSION:
        earlier.append({"sanitizer_version": entry["sanitizer_version"], "up_to_seq": start})
    record.pop("earlier_rules", None)
    if earlier:
        record["earlier_rules"] = earlier
    record.update(tier=TIER_METADATA, sanitizer_version=METADATA_RULES_VERSION)
    try:
        first = _reads_counts_first(plan, entry)
        found = uploader.streamed_counts(plan.session_id) if first else None
        # Only a first read that found no event of the session, or no such
        # session, shows that the collector holds no line this machine never
        # had: streamed lines can hide in the counts next to lines with a seq,
        # in seq gaps or behind lost lines, and a run that reads nothing first
        # cannot see lines streamed since.
        empty = first and (found is None or found[0] == 0)
        # When no event there has a seq, each is a streamed line, so the
        # count is exact. Those lines are the hooks' at the metadata tier
        # when the collector stores the session so and no push posted it.
        counted = found is not None and found[1] == 0 and found[2] and hooks_only
        posted = False
        if found is not None and found[0] <= found[1]:
            found = None
        if found is not None and not plan.lines and found[1] == 0:
            # No event there has a seq: the hooks sent the session's metadata
            # with its lines, with or without --metadata-only, so push posts
            # none of its own over it.
            count, max_seq = found[0], found[1]
        else:
            if found is not None and plan.lines:
                # Lines the hooks streamed before the ledger confirmed any: at
                # least the events beyond max_seq, as a line with a seq is
                # stored once.
                streamed_before = record[STREAMED_COUNT] = found[0] - found[1]
                if counted:
                    exact = streamed_before
            # A failed chain claims nothing, so it goes whenever no streamed
            # line is known; a passed one only after such a first read.
            plan = _as_sent(plan, not streamed_before and (empty or not plan.chain_ok))
            if hooks_only and not placed:
                # Written before the post, so a run that stops or is killed
                # after it leaves an entry: with none, a later run would take
                # the upload_tier push posts for the hooks' own.
                _set_entry(ledger, endpoint, plan.session_id, _posting(entry, record))
                if save is not None:
                    save()
            posted = True
            count, max_seq = uploader.upload(plan, start)
    except _SessionFailed as exc:
        record.update(status=SENDING, error=exc.code, updated_at=int(time.time()))
        _set_entry(ledger, endpoint, plan.session_id, record)
        return False, f"not uploaded: {exc}"
    sent = sum(1 for line in plan.lines if line.seq > start)
    if streamed_before and count < streamed_before + sent:
        # A receiver stores each line it accepts, a line without seq each
        # time it is sent, and deletes only a whole session. So the collector
        # lost lines the hooks streamed, or the session was deleted, and this
        # machine has no copy of them. This run fails, as for confirmed lines
        # a collector lost; the next run goes by what the collector has then,
        # and sends the whole session, all with these rules.
        record = {
            "confirmed_seq": 0,
            "confirmed_count": 0,
            "confirmed_bytes": 0,
            "meta_sha256": "",
            "status": SENDING,
            "tier": TIER_METADATA,
            "sanitizer_version": METADATA_RULES_VERSION,
            "error": "streamed_lost",
            "updated_at": int(time.time()),
        }
        if count > sent:
            # The streamed lines the collector still has: while there are
            # any, the next run claims no chain result and checks for more lost.
            record[STREAMED_COUNT] = count - sent
        _set_entry(ledger, endpoint, plan.session_id, record)
        had = f"the {_plural(streamed_before, 'streamed event')} it had"
        if sent:
            had += f" plus the {_plural(sent, 'line')} sent in this run"
        return False, (
            f"not uploaded: the collector now has {_plural(count, 'event')}, fewer than {had}; "
            "this machine has no copy of the streamed lines to send again"
        )
    if plan.count == 0 and max_seq == 0 and count > 0:
        # Lines a --metadata-only hook streamed: they have no seq, and a hook
        # that streams writes no event lines here. Nothing is left to send,
        # and nothing here can confirm them. The entry says so, so the next
        # run sends no request for the session while it is unchanged.
        record = {
            "confirmed_seq": 0,
            "confirmed_count": 0,
            "confirmed_bytes": plan.size,
            "meta_sha256": plan.meta_sha256,
            "status": UPLOADED,
            "tier": TIER_METADATA,
            "sanitizer_version": METADATA_RULES_VERSION,
            STREAMED_COUNT: count,
            "updated_at": int(time.time()),
        }
        if counted and not posted:
            # Read before anything was posted, of a session only the hooks
            # sent: lines here later can be confirmed next to this count.
            record[STREAMED_EXACT] = count
        if earlier:
            record["earlier_rules"] = earlier
        _set_entry(ledger, endpoint, plan.session_id, record)
        return None, (
            f"streamed, not confirmable: the collector has {_plural(count, 'event')} without seq, "
            "and this machine has none"
        )
    if exact and (count, max_seq) == (plan.count + exact, plan.max_seq):
        # Every line here, as far as counts tell, the streamed lines counted
        # exactly, and nothing else: a line with a seq is stored once, so the
        # counts confirm the lines here as they do for any session. A lost
        # line could hide only behind a line streamed after that count. The
        # streamed lines stay unconfirmable, so the entry keeps their count,
        # and later runs leave local_chain_ok out and expect them.
        record = {
            "confirmed_seq": plan.max_seq,
            "confirmed_count": plan.count,
            "confirmed_bytes": plan.size,
            "meta_sha256": plan.meta_sha256,
            "status": UPLOADED,
            "tier": TIER_METADATA,
            "sanitizer_version": METADATA_RULES_VERSION,
            STREAMED_COUNT: exact,
            STREAMED_EXACT: exact,
            SETTLED: SETTLED_BY_EXACT_COUNT,
            "updated_at": int(time.time()),
        }
        if earlier:
            record["earlier_rules"] = earlier
        _set_entry(ledger, endpoint, plan.session_id, record)
        return SETTLED_BY_EXACT_COUNT, (
            f"settled by exact count: {_plural(plan.count, 'event')} confirmed ({sent} sent in this run), "
            f"next to the {_plural(exact, 'event')} without seq the hooks streamed"
        )
    if (count, max_seq) != (plan.count, plan.max_seq):
        record.update(status=SENDING, error="count_mismatch", updated_at=int(time.time()))
        if max_seq == plan.max_seq and count >= streamed_before + plan.count:
            # Every line of the file, as far as counts tell, and more: lines
            # this machine never had, as the hooks stream them. This condition
            # makes the events beyond the file's at least the count found
            # earlier, so recording them raises it to every streamed line the
            # counts show, as those hidden in seq gaps or streamed since. Later
            # runs claim no chain result, and check for lost lines against it.
            record[STREAMED_COUNT] = count - plan.count
        else:
            # Counts the streamed lines do not explain: what an earlier run
            # found streamed no longer holds.
            record.pop(STREAMED_COUNT, None)
        # Fewer than this machine has: the collector lost lines it confirmed
        # before, so what the ledger says it confirmed no longer holds.
        lost = count < plan.count or max_seq < plan.max_seq
        if lost:
            # The whole session goes again, all with these rules.
            record.update(confirmed_seq=0, confirmed_count=0, confirmed_bytes=0, meta_sha256="")
            record.pop("earlier_rules", None)
        _set_entry(ledger, endpoint, plan.session_id, record)
        return False, (
            f"not uploaded: the collector has {_plural(count, 'event')} up to seq {max_seq}, "
            f"and this machine has {plan.count} up to seq {plan.max_seq}"
            + ("; the next run sends the whole session again" if lost else "")
        )
    record = {
        "confirmed_seq": plan.max_seq,
        "confirmed_count": plan.count,
        "confirmed_bytes": plan.size,
        "meta_sha256": plan.meta_sha256,
        "status": UPLOADED,
        "tier": TIER_METADATA,
        "sanitizer_version": METADATA_RULES_VERSION,
        "updated_at": int(time.time()),
    }
    if earlier:
        record["earlier_rules"] = earlier
    _set_entry(ledger, endpoint, plan.session_id, record)
    return True, f"uploaded: {_plural(plan.count, 'event')} confirmed ({sent} sent in this run)"


def push_store(store: TraceStore, settings: Settings, out, err, done: list[str], *,
               dry_run=False, show=False, verification=False, revision=False,
               github_run: GitHubRun | None = None, clock=None, opener=None,
               allowed: dict[str, str] | None = None, started: float | None = None,
               authorized_tip: str = "") -> int:
    """Send one store through the same locked ledger for hooks and manual uploads."""
    if started is not None and (verification or revision or github_run is not None):
        raise PushError("--verification is for manual batches only", EXIT_USAGE)
    path = ledger_path(store)
    if dry_run:
        ledger = read_ledger(path, err, dry_run=True)
        selection = select_sessions(store, settings, ledger, allowed=allowed, started=started)
        return run_dry(settings, store, selection, ledger, show, out, verification=verification,
                       revision=revision, github_run=github_run)
    if not store.base_dir.is_dir():
        out.write(_no_store_line(store))
        return 0
    try:
        lock = file_lock(path, timeout=LEDGER_LOCK_TIMEOUT)
        stack = contextlib.ExitStack()
        stack.enter_context(lock)
    except TimeoutError:
        raise PushError(f"another agent-strace push is using {inert(path)}; try again when it ends") from None
    except OSError as exc:
        raise PushError(f"could not lock {inert(path)}: {inert(exc)}") from None
    with stack:
        ledger = read_ledger(path, err)
        selection = select_sessions(store, settings, ledger, allowed=allowed, started=started)
        out.write(f"Pushing to {inert(settings.endpoint)} (metadata tier).\n")
        clock = clock or Clock()
        uploader = Uploader(Client(settings.endpoint, settings.key, opener, clock), clock, err)
        uploaded = failed = streamed = settled = 0
        order = {candidate.meta.session_id: number for number, candidate in enumerate(selection.candidates)}
        # The next candidate's entry, written with this session's (see _place_ahead).
        placed = None
        for plan in plans(store, selection, verification=verification, revision=revision, github_run=github_run):
            if started is not None:
                # Automatic consent covers a contiguous chain of approved
                # local hook writes. A later append, disabled hook or reused
                # ID must never expand the snapshot just before transmission.
                if not plan.chain_ok or not authorized_tip or plan.root_hash != authorized_tip:
                    continue
            if placed is not None and placed[0] != plan.session_id:
                # It was unreadable after all, so nothing of it was sent.
                _restore(ledger, settings.endpoint, placed)
            ok, message = _push_one(uploader, plan, ledger, settings.endpoint,
                                    lambda: write_ledger(path, ledger),
                                    placed is not None and placed[0] == plan.session_id)
            placed = _place_ahead(ledger, settings.endpoint, selection.candidates, order[plan.session_id] + 1)
            write_ledger(path, ledger)
            uploaded += ok is True
            failed += ok is False
            streamed += ok is None
            settled += ok == SETTLED_BY_EXACT_COUNT
            done.append(f"  {inert(plan.session_id)}  {message}\n")
            out.write(done[-1])
            out.flush()
        if placed is not None:
            # No plan came after it: it was unreadable.
            _restore(ledger, settings.endpoint, placed)
            write_ledger(path, ledger)
        not_sent = _not_sent(selection)
        # Found streamed in this run, and skipped as found in an earlier one.
        streamed += selection.streamed
        out.write(
            f"Done: {uploaded} uploaded, {selection.up_to_date} up to date, "
            f"{failed + not_sent} not uploaded"
            + (f", {streamed} streamed" if streamed else "")
            + (f", {settled} settled by exact count" if settled else "") + ".\n"
        )
        _summary_tail(selection, out)
        # Sessions in projects not turned on in push.json.
        by_choice = selection.off + selection.unlisted + selection.unclear
        if (uploader.refused_for_key and uploader.refused_for_key == failed
                and not (uploaded or streamed or settled or selection.up_to_date or not_sent or by_choice)):
            # Every session in the run got a 403, as with a key that may not send at all.
            out.write(_REFUSED_EVERY_SESSION)
        return 0 if failed + not_sent == 0 else 1


def evidence_body(store: TraceStore, meta: SessionMeta, *, review: dict[str, list[int]] | None = None) -> dict:
    """Build a report directly from a frozen prefix. Skip the session metadata projection."""
    from .evidence_only import envelope, project
    from .evidence_contract import valid_envelope
    from .store import validate_optional_tenant_id

    session_id = meta.session_id
    try:
        tenant = validate_optional_tenant_id(meta.tenant_id)
        _, records, _, chain = _read_prefix(store, session_id, "", Counter(), verification=True,
                                            require_complete_lines=True)
        events = [
            TraceEvent.from_record({
                **record, "session_id": session_id,
                "data": record["data"] if isinstance(record.get("data"), dict) else {},
            })
            for _, record in records
        ]
        if any(validate_optional_tenant_id(event.tenant_id) not in ("", tenant) for event in events):
            raise _Unreadable("inconsistent tenant")
        body = envelope(project(events, [seq for seq, _ in records], chain_ok=chain.ok, review=review))
        if valid_envelope(body) and body["session_id"] != session_id:
            return body
    except (_Unreadable, OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        # Neither the parser's input nor the path belongs in the diagnostic.
        pass
    raise PushError("cannot summarize this recording, check the local event file and size limits")


def _send_evidence(store, sid, settings, out, err, *, dry_run, show, explain, clock, opener):
    from .login import project_fallback, session_project

    try:
        meta = store.load_meta(sid)
        root = session_project(meta, project_fallback(store))
    except (OSError, ValueError, TypeError, RecursionError):
        raise PushError("cannot read the requested local session") from None
    # What stops a real upload, in its order. A dry run prints it and exits as the upload would.
    stop = ""
    if settings.problem:
        # Only a dry run gets here with one: run_push stops an upload on it.
        stop = _EXPLAINED_SETTINGS_STOP if explain else settings.problem
    elif settings.auto_push:
        stop = "automatic metadata uploads are enabled separately, stop them with agent-strace push off --all"
    elif not settings.key or not settings.endpoint:
        stop = "sign in to a compatible collector before uploading"
    elif _choice(settings.projects, root) is not True:
        stop = "the recorded project is not enabled for this collector"
    else:
        try:
            allowed = project_allows_upload(Path(root), settings.endpoint)
        except PushError as exc:
            if not (dry_run and explain):
                raise
            # --explain prints fixed text only, never a path or a collector from a config file.
            raise PushError("the recorded project's configuration does not allow this upload", exc.code) from None
        if not allowed:
            stop = "the recorded project is not enabled for this collector"
    if stop and not dry_run:
        raise PushError(stop)
    if stop:
        out.write(f"An upload would stop: {stop}.\n")
        settings.problem_shown = True
    review = {} if dry_run and explain else None
    body = evidence_body(store, meta, review=review)
    raw = json.dumps(body, allow_nan=False)
    if dry_run:
        out.write("Dry run: one evidence summary, zero events. A real upload generates a new case code.\n")
        if show:
            out.write(raw + "\n")
        if review is not None:
            from .evidence_only import review_notes

            err.write(review_notes(body["evidence"], review))
        return 1 if stop else 0
    client = Client(settings.endpoint, settings.key, opener, clock)
    uploader = Uploader(client, clock or Clock(), err)
    case = body["session_id"]
    try:
        answer = uploader.call("POST", "/evidence", body=raw.encode(), content_type="application/json")
    except _Network:
        raise PushError(f"collector did not confirm evidence case {case}") from None
    if (answer.status != 200 or not isinstance(answer.document, dict)
            or answer.document.get("session_id") != case or answer.document.get("status") != "ok"):
        raise PushError(f"evidence case {case} was not confirmed, check receiver support for POST /evidence")
    out.write(f"Evidence case {case} uploaded. Zero trace events sent by this command.\n")
    return 0


# What --explain says for a settings problem: its text can name a path or an endpoint.
_EXPLAINED_SETTINGS_STOP = "sign in to a compatible collector before uploading"


@contextlib.contextmanager
def _as_a_push(settings: Settings, *, dry_run: bool, explain: bool):
    """Make a dry run with a settings problem stop as a push would.

    A push stops on the problem before it reads anything else. A dry run goes
    on to show its plan; where something else stops it before the plan shows
    the problem, it reports the problem with exit 1, as the push. A stop once
    the plan has shown it, such as a recording that cannot be summarized, is
    reported as itself: that is what the preview is for.
    """
    try:
        yield
    except PushError:
        if not (dry_run and settings.problem) or settings.problem_shown:
            raise
        raise PushError(_EXPLAINED_SETTINGS_STOP if explain else settings.problem) from None


def _run_stores(args, settings: Settings, out, err, done: list[str], *, dry_run, show, explain,
                verification, revision, run_url, evidence_id, clock, opener) -> int:
    """Check what stops every upload, then push or preview each store. A dry run exits as a push would."""
    if os.environ.get("AGENT_STRACE_PUSH") == "0":
        raise PushError("uploads disabled by AGENT_STRACE_PUSH")
    if getattr(args, "all_stores", False):
        from .push_discovery import reviewed_stores
        stores = reviewed_stores(settings, out)
        if not stores:
            out.write("No sessions in reviewed projects to push.\n")
            if settings.problem:
                # Only a dry run gets here with one.
                out.write(f"A push would stop: {settings.problem}.\n")
                return 1
            return 0
    else:
        trace_dir = str(getattr(args, "trace_dir", None) or default_trace_dir())
        try:
            store = TraceStore(trace_dir, read_only=True)
        except (OSError, ValueError) as exc:
            if explain:
                raise PushError("cannot read the local trace store, check the workspace and trace directory") from None
            raise PushError(f"could not read the trace store {inert(trace_dir)}: {inert(exc)}") from None
        try:
            allowed = project_allows_upload(Path.cwd(), "")
        except PushError as exc:
            if explain:
                raise PushError("cannot read the project configuration, check the local files", exc.code) from None
            raise
        if not allowed:
            raise PushError("uploads are disabled by project configuration")
        if evidence_id is not None:
            return _send_evidence(store, evidence_id, settings, out, err, dry_run=dry_run, show=show,
                                  explain=explain, clock=clock, opener=opener)
        stores = [(store, None)]

    github_run = None
    if run_url is not None:
        from .revision_evidence import read_github_run

        try:
            github_run = read_github_run(run_url)
        except ValueError:
            raise PushError("could not read --github-run, check the Actions run URL and access") from None
    for store, allowed in stores:
        code = push_store(store, settings, out, err, done, dry_run=dry_run, show=show,
                          verification=verification, revision=revision, github_run=github_run,
                          clock=clock, opener=opener, allowed=allowed)
        if code:
            return code
    # The plan is printed; a push would have stopped on the problem.
    return 1 if settings.problem else 0


def run_push(args: argparse.Namespace, *, clock: Clock | None = None, opener=None) -> int:
    """Run ``agent-strace push``. Tests pass their own *clock* and *opener*."""
    out, err = _Redacting(sys.stdout), _Redacting(sys.stderr)
    dry_run = bool(getattr(args, "dry_run", False))
    show = bool(getattr(args, "show", False))
    explain = bool(getattr(args, "explain", False))
    verification = bool(getattr(args, "verification", False))
    run_url = getattr(args, "github_run", None)
    revision = bool(getattr(args, "revision", False)) or run_url is not None
    done: list[str] = []
    try:
        evidence_id = getattr(args, "evidence_only", None)
        if explain and (evidence_id is None or not dry_run):
            raise PushError("--explain requires --evidence-only SESSION_ID and --dry-run", EXIT_USAGE)
        if evidence_id is not None and (verification or revision or getattr(args, "push_action", None)
                                        or getattr(args, "all_stores", False) or getattr(args, "discover", None)):
            raise PushError("--evidence-only takes one session and cannot be combined with other modes", EXIT_USAGE)
        if revision and not verification:
            raise PushError("--revision and --github-run require --verification", EXIT_USAGE)
        if run_url is not None:
            from .revision_evidence import parse_run_url

            try:
                parse_run_url(run_url)
            except ValueError as exc:
                # The shape is fixed, so a usage error says what to pass.
                raise PushError(f"--github-run: {exc}", EXIT_USAGE) from None
        if verification and (getattr(args, "push_action", None) or getattr(args, "discover", None)):
            raise PushError("--verification is for batch uploads and previews only", EXIT_USAGE)
        if getattr(args, "push_action", None):
            from .push_controls import change
            return change(args, out, err)
        if show and getattr(args, "discover", None):
            raise PushError("use --show with --all --dry-run after discovery", EXIT_USAGE)
        if show and not dry_run:
            raise PushError("--show needs --dry-run", EXIT_USAGE)
        try:
            settings = load_settings(args, Path.cwd())
        except PushError as exc:
            if explain:
                # Ordinary diagnostics can include a local path or a value from push.json.
                raise PushError("cannot read push settings, check the local configuration", exc.code) from None
            raise
        out.secrets = err.secrets = settings.secrets
        # A real push stops on a settings problem here. A dry run shows it in
        # its plan and exits 1. Every other stop below stops a dry run the same
        # way as a push, and _as_a_push makes one that stops it before the plan
        # report the settings problem, which a push would have stopped on.
        if settings.problem and not dry_run:
            raise PushError(settings.problem)
        if getattr(args, "discover", None):
            from .push_discovery import discover
            return discover(args, settings, out, err)
        with _as_a_push(settings, dry_run=dry_run, explain=explain):
            return _run_stores(args, settings, out, err, done, dry_run=dry_run, show=show, explain=explain,
                               verification=verification, revision=revision, run_url=run_url,
                               evidence_id=evidence_id, clock=clock, opener=opener)
    except KeyboardInterrupt:
        out.write("\n")
        if getattr(args, "evidence_only", None) is not None:
            if dry_run:
                err.write("Stopped the local preview. No report sent.\n")
            else:
                err.write("Stopped. Check the collector before submitting again. A new run uses a new case code.\n")
            return EXIT_INTERRUPTED
        err.write("Stopped. Sessions confirmed before the stop are in the upload ledger.\n")
        return EXIT_INTERRUPTED
    except PushError as exc:
        if done:
            out.write("Stopped before the other sessions.\n")
        err.write(f"Error: {exc}.\n")
        return exc.code


def cmd_push(args: argparse.Namespace) -> int:
    return run_push(args)
