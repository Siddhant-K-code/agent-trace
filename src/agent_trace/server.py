"""Server-side event collector.

A lightweight HTTP server that receives events from remote agents and stores
them in the same .agent-traces/ format as local mode. Zero new dependencies —
uses Python stdlib http.server only.

API:
    POST /evidence            Receive a standalone check summary
    GET  /evidence/<id>       Read that summary by its exact opaque ID
    POST /events              Receive a batch of NDJSON events
    POST /sessions            Create or update session metadata
    GET  /sessions            List all sessions (JSON array)
    GET  /sessions/<id>       Read metadata for a session, with event_count and max_seq
    GET  /sessions/<id>/events  Stream events for a session (NDJSON)
    GET  /health              Liveness check

The wire contract, with its error codes and request IDs, is in
docs/collector-contract.md and its fixtures in examples/collector-contract/.

Usage:
    agent-strace server --port 4317 --storage ./traces

    # With API key authentication
    agent-strace server keygen                          # generate a key
    agent-strace server --auth-key ast_<key>            # enforce auth
    AGENT_STRACE_AUTH_KEY=ast_<key> agent-strace server # via env var

Agents point to it via environment variable. Only the ``agent-strace hook``
commands and the Python integrations in ``agent_trace.integrations`` read it:
    export AGENT_STRACE_ENDPOINT=http://collector:4317

    # With auth key on the client side
    export AGENT_STRACE_ENDPOINT=https://collector.example.com
    export AGENT_STRACE_AUTH_KEY=ast_<key>

Without --auth-key / AGENT_STRACE_AUTH_KEY the server runs unauthenticated
(original behaviour, unchanged for local use).

See ADR-0012 for architecture decisions.
"""

from __future__ import annotations

import argparse
import dataclasses
import ipaddress
import json
import os
import re
import secrets
import sys
import threading
from collections.abc import Iterable, Mapping
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qs, unquote, urlparse

from . import evidence_contract
from .collector_client import check_session_meta
from .event_data import (
    NonObjectEventDataError,
    UnusableTenantError,
    UnusableTimestampError,
    refused_event_warning,
    refused_timestamp_warning,
)
from .fileutil import discard_staged, fsync_directory, open_regular_file, split_lf_lines, stage_atomic
from .models import SessionMeta, TraceEvent, extra_fields, finite_json_dumps, usable_time
from .store import (
    AmbiguousSessionPrefixError,
    CorruptSessionMetaError,
    EventIndex,
    TraceStore,
    DEFAULT_TRACE_DIR,
    RefusedSessionError,
    TenantMismatchError,
    stored_seq,
    validate_optional_tenant_id,
    validate_session_id,
    validate_stored_id,
)
from . import web_dashboard as _wd


# POST /sessions on an existing session sets only these keys. tenant_id goes
# through tag_session, and anything else, such as a method name or the
# _unknown_fields attribute, is ignored.
_UPDATABLE_META_FIELDS = frozenset(
    field.name for field in dataclasses.fields(SessionMeta)
) - {"session_id", "tenant_id"}

# GET /sessions/<id> computes these from the stored events, so POST /sessions
# does not store them, and GET /sessions leaves out the ones an older
# collector stored from a POST /sessions body.
_COUNT_FIELDS = ("event_count", "max_seq")


def _check_event_seq(event: TraceEvent) -> None:
    """Raise ValueError when a POST /events line has a seq the store cannot use.

    A usable seq is an integer from 1 to 2^53 - 1. A string, 0, a negative
    number, a float (2.0 included), a boolean and null are not. A line
    without seq is fine.
    """
    fields = extra_fields(event)
    if "seq" in fields and stored_seq(fields["seq"]) is None:
        raise ValueError("seq is not an integer from 1 to 2^53 - 1")


def _refused_seq_warning(event: TraceEvent) -> str:
    """Return the stderr line for a refused seq. It never names the value."""
    return (
        f"[server] Refused one {event.event_type.value} event "
        "because its seq is not an integer from 1 to 2^53 - 1.\n"
    )


def _check_session_times(meta: SessionMeta) -> None:
    """Raise ValueError if started_at, or ended_at when set, is not a usable time.

    check_session_meta lets through a time the client can read but
    usable_time refuses, such as a time after 9999-12-30T00:00:00Z. A time
    sent in milliseconds is one. list and stats show such a time as missing,
    and the tenant commands refuse a whole store that holds such a
    started_at.
    """
    if usable_time(meta.started_at) is None:
        raise ValueError("started_at must be a Unix time in seconds")
    if meta.ended_at is not None and usable_time(meta.ended_at) is None:
        raise ValueError("ended_at must be a Unix time in seconds")


# ---------------------------------------------------------------------------
# Wire contract (docs/collector-contract.md)
# ---------------------------------------------------------------------------

# The contract version this server speaks. A request that names version 1 or
# later in CONTRACT_HEADER gets errors in the JSON envelope. Without it, an
# error keeps the {"error": "<message>"} body older clients read.
CONTRACT_VERSION = 1
CONTRACT_HEADER = "Agent-Strace-Contract"
REQUEST_ID_HEADER = "X-Request-Id"

# A request ID the server echoes: 1 to 128 of these characters. Anything else
# is replaced, so a reply never carries a header value it did not check.
_REQUEST_ID = re.compile(r"[A-Za-z0-9._:/+=-]{1,128}")
_CONTRACT_VALUE = re.compile(r"[0-9]{1,6}")

# The public error code for each status the server answers with.
ERROR_CODES = {
    400: "invalid_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    411: "length_required",
    413: "payload_too_large",
    429: "rate_limited",
    500: "internal_error",
    501: "not_implemented",
    503: "unavailable",
}
# A stored session the server cannot serve, such as a corrupt meta.json. It
# answers 400 like invalid_request, but the request itself was fine.
SESSION_UNREADABLE = "session_unreadable"

# The public code for each reason a POST /events line is refused, in the
# order of the contract's table. The answer lists refused lines in
# "refused", at most REFUSED_LIMIT of them; "errors" counts them all. This
# server sends every code.
INVALID_JSON = "invalid_json"
NOT_AN_OBJECT = "not_an_object"
INVALID_SESSION_ID = "invalid_session_id"
INVALID_DATA = "invalid_data"
INVALID_TIMESTAMP = "invalid_timestamp"
INVALID_SEQ = "invalid_seq"
TENANT_MISMATCH = "tenant_mismatch"
INVALID_EVENT = "invalid_event"
INTERNAL_ERROR = "internal_error"
REFUSAL_CODES = (
    INVALID_JSON,
    NOT_AN_OBJECT,
    INVALID_SESSION_ID,
    INVALID_DATA,
    INVALID_TIMESTAMP,
    INVALID_SEQ,
    TENANT_MISMATCH,
    INVALID_EVENT,
    SESSION_UNREADABLE,
    INTERNAL_ERROR,
)
REFUSED_LIMIT = 100
# The JSON white space other than LF. A POST /events line that is empty or
# holds only these is skipped but keeps its number.
_BLANK_LINE_CHARS = " \t\r"


def _error_code(status: int) -> str:
    """Return the public code for an error status."""
    if status in ERROR_CODES:
        return ERROR_CODES[status]
    return "internal_error" if status >= 500 else "invalid_request"


def _stored_session_code(exc: Exception) -> str:
    """Return the public code for a stored session the server refused to read.

    An ID prefix that matches two or more sessions is the request's fault.
    Every other refusal is about what is stored.
    """
    if isinstance(exc, AmbiguousSessionPrefixError):
        return "invalid_request"
    return SESSION_UNREADABLE


def _listed_seq(value: object) -> int | None:
    """Return *value* when it is a seq to list with a refused line, else None.

    That is a JSON integer from 1 to 2^53 - 1. Any other value is left out,
    so an entry never echoes an invalid seq, which could be text from the
    line.
    """
    return stored_seq(value)


def _unreadable_line(line: str) -> tuple[str, int | None]:
    """Return the refusal code and listed seq of a line TraceEvent.from_json refused."""
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return INVALID_JSON, None
    except (RecursionError, ValueError):
        # Nested too deeply for the parser, or an integer with more digits
        # than int() reads.
        return INVALID_EVENT, None
    if not isinstance(record, dict):
        return NOT_AN_OBJECT, None
    # No event_type or an unknown one, or nested more than MAX_EVENT_DEPTH
    # levels.
    return INVALID_EVENT, _listed_seq(record.get("seq"))


def _store_refusal_code(exc: Exception) -> str:
    """Return the refusal code for a line that the store refused to append."""
    if isinstance(exc, TenantMismatchError):
        return TENANT_MISMATCH
    if isinstance(exc, (CorruptSessionMetaError, RefusedSessionError)):
        return SESSION_UNREADABLE
    # Such as a tenant_id the store refuses, or a session that was erased.
    return INVALID_EVENT


def request_id_from(values: Iterable[str]) -> str:
    """Return the request ID to echo from the X-Request-Id values, or "".

    One value made of 1 to 128 allowed characters is echoed. No value, more
    than one, or one with other characters gives "", and the server makes a
    new ID.
    """
    values = list(values)
    if len(values) != 1:
        return ""
    value = values[0].strip(" \t")
    return value if _REQUEST_ID.fullmatch(value) else ""


def _no_line_breaks(value: str) -> str:
    """Return *value*, or "" when it holds a CR or LF.

    A line break in a header value would end the header and start another.
    request_id_from already refuses both, so this changes nothing. It is the
    last check before a value from the request reaches send_header.
    """
    cleaned = value.replace("\r", "").replace("\n", "")
    return cleaned if cleaned == value else ""


def new_request_id() -> str:
    """Return a new request ID: 32 random hex characters."""
    return secrets.token_hex(16)


def contract_version_from(values: Iterable[str]) -> int:
    """Return the contract version to answer in, from the request's header.

    0 means the request named none: no header, more than one, or a value
    that is not a whole number of at least 1. A version above
    CONTRACT_VERSION is answered in CONTRACT_VERSION.
    """
    values = list(values)
    if len(values) != 1:
        return 0
    value = values[0].strip(" \t")
    if not _CONTRACT_VALUE.fullmatch(value) or int(value) < 1:
        return 0
    return min(int(value), CONTRACT_VERSION)


# ---------------------------------------------------------------------------
# Key generation
# ---------------------------------------------------------------------------

KEY_PREFIX = "ast_"


def _decode_read_session_id(segment: str) -> str:
    """Decode one URL segment and permit containment-safe legacy IDs."""
    return validate_stored_id(
        unquote(segment, encoding="utf-8", errors="strict"), "stored session ID"
    )


def _attachment_stem(session_id: str) -> str:
    """Return a short ASCII filename component for a stored session ID."""
    value = "".join(
        character if character.isascii() and character.isalnum() else "-"
        for character in session_id[:32]
    ).strip("-")
    return value or "session"


def resolve_server_host(
    host: str | None,
    *,
    dashboard: bool,
    auth_key: str,
) -> str:
    """Choose a safe bind host and enforce dashboard authentication."""
    resolved = host or ("127.0.0.1" if dashboard else "0.0.0.0")
    if not dashboard or auth_key or resolved == "localhost":
        return resolved
    try:
        loopback = ipaddress.ip_address(resolved).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ValueError(
            "unauthenticated dashboard access is limited to loopback; "
            "use --auth-key for a non-loopback --host"
        )
    return resolved


def generate_api_key() -> str:
    """Return a new ``ast_``-prefixed API key using secrets.token_hex."""
    return KEY_PREFIX + secrets.token_hex(16)


# ---------------------------------------------------------------------------
# Remote event sender (used by hooks when AGENT_STRACE_ENDPOINT is set)
# ---------------------------------------------------------------------------

def _auth_headers() -> dict[str, str]:
    """Return Authorization header dict if AGENT_STRACE_AUTH_KEY is set."""
    key = os.environ.get("AGENT_STRACE_AUTH_KEY", "").strip()
    if key:
        return {"Authorization": f"Bearer {key}"}
    return {}


def send_event_to_endpoint(event: TraceEvent, endpoint: str) -> bool:
    """POST a single event to a remote collector.

    Returns True on success. Failures are logged to stderr but never raise —
    the hook must not block the agent.

    When AGENT_STRACE_AUTH_KEY is set, injects ``Authorization: Bearer``
    automatically.
    """
    return send_event_line_to_endpoint(event.to_json(), endpoint)


def send_event_line_to_endpoint(line: str, endpoint: str) -> bool:
    """POST one event line, as written, to a remote collector.

    ``hook --metadata-only`` sends the line push's metadata tier makes of
    the event. Otherwise as send_event_to_endpoint.
    """
    import urllib.request
    import urllib.error

    from .http_post import no_redirect_opener, post_error_detail

    url = endpoint.rstrip("/") + "/events"
    body = (line + "\n").encode("utf-8")
    headers = {"Content-Type": "application/x-ndjson", **_auth_headers()}
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with no_redirect_opener().open(req, timeout=5) as resp:
            return resp.status in (200, 202)
    except Exception as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        sys.stderr.write(f"[agent-strace] remote send failed: {post_error_detail(exc)}\n")
        return False


def send_session_meta_to_endpoint(meta: SessionMeta, endpoint: str) -> bool:
    """POST session metadata to a remote collector.

    When AGENT_STRACE_AUTH_KEY is set, injects ``Authorization: Bearer``
    automatically.
    """
    return _send_session_text(meta.to_json(), endpoint)


def send_session_body_to_endpoint(body: dict, endpoint: str) -> bool:
    """POST a session body, such as push's metadata body, to a remote collector.

    ``hook --metadata-only`` sends the body push's metadata tier makes of
    the session. Otherwise as send_session_meta_to_endpoint.
    """
    return _send_session_text(json.dumps(body), endpoint)


def _send_session_text(text: str, endpoint: str) -> bool:
    import urllib.request
    import urllib.error

    from .http_post import no_redirect_opener, post_error_detail

    url = endpoint.rstrip("/") + "/sessions"
    body = text.encode("utf-8")
    headers = {"Content-Type": "application/json", **_auth_headers()}
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with no_redirect_opener().open(req, timeout=5) as resp:
            return resp.status in (200, 202)
    except Exception as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        sys.stderr.write(
            f"[agent-strace] remote session meta send failed: {post_error_detail(exc)}\n"
        )
        return False


# ---------------------------------------------------------------------------
# Requests from web pages
# ---------------------------------------------------------------------------

# Any web page can POST to the collector without a CORS preflight. After DNS
# rebinding, a page can also read a loopback collector under its own name.
# Browsers send Origin on every POST and the page's name as the Host, so the
# handler refuses both. The replies never echo the Host or Origin value.
_HOST_REFUSED = {
    "error": (
        "Host not allowed: use localhost or an IP address, "
        "or start the server with --allow-host NAME or --auth-key"
    )
}
_ORIGIN_REFUSED = {
    "error": "POST with an Origin header refused: browser requests are not accepted"
}

# A Host value: a bracketed IPv6 literal with no brackets inside, or a name
# without brackets or colons, then an optional port of digits.
_HOST_VALUE = re.compile(r"(\[[^\[\]]*\]|[^\[\]:]*)(?::[0-9]+)?")
_HOST_LABEL = re.compile(r"[A-Za-z0-9-]+")


def allowed_host_name(value: str) -> str:
    """Check one ``--allow-host`` value: a bare host name."""
    if not all(_HOST_LABEL.fullmatch(label) for label in value.split(".")):
        raise argparse.ArgumentTypeError(
            f"invalid host name {value!r}: give a bare name such as "
            "dash.example.test, with no scheme, port or path"
        )
    return value


def _host_header_name(value: str) -> str | None:
    """Return the lower-case name in a Host value, or None if it is malformed."""
    match = _HOST_VALUE.fullmatch(value.strip(" \t"))
    return match.group(1).lower() if match else None


def _is_ip_literal(name: str) -> bool:
    """Return True for an IPv4 address or a bracketed IPv6 address."""
    try:
        if name.startswith("[") and name.endswith("]"):
            ipaddress.IPv6Address(name[1:-1])
        else:
            ipaddress.IPv4Address(name)
    except ValueError:
        return False
    return True


def _accept_names_html(values: Iterable[str]) -> bool:
    """Return True when an Accept range is text/html with a q above 0.

    *values* holds every Accept header of the request. The type is compared
    in any case. ``*/*``, ``text/*`` and other types do not count. A q that
    is not a number reads as 0, and NaN does not count. The other ranges do
    not matter, so this is not full content negotiation.
    """
    for media_range in ",".join(values).split(","):
        parts = media_range.split(";")
        if parts[0].strip().lower() != "text/html":
            continue
        q = 1.0
        for param in parts[1:]:
            name, _, value = param.partition("=")
            if name.strip().lower() == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        if q > 0:
            return True
    return False


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------

# The largest POST body the collector reads, in bytes, unless --max-body-bytes
# or AGENT_STRACE_MAX_BODY_BYTES sets another. A hook or a Python integration
# POSTs one event, and watch --stream-to POSTs up to --stream-batch-size
# events (10 by default). A hook cuts a tool result to at most 100,000
# characters, so a default batch of the largest results is at most about 12 MB
# of JSON: a character outside the BMP is written as two \u escapes, 12 bytes.
# 16 MiB holds that, with room on top for tool calls, which keep their whole
# input, such as a file the agent writes.
# The server handles one request at a time, so the limit also bounds the
# memory that request bodies can take.
DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_BODY_BYTES_ENV = "AGENT_STRACE_MAX_BODY_BYTES"
# Where the limit on a POST /evidence body comes from, for its 413 message.
_EVIDENCE_LIMIT_NOTE = (
    f"for /evidence: the evidence contract caps a report at "
    f"{evidence_contract.MAX_BYTES} bytes, and --max-body-bytes can only lower that"
)

_CONTENT_LENGTH = re.compile(r"[0-9]+")
_SEND_A_LENGTH = "send the body with a Content-Length header"


def max_body_bytes(value: str) -> int:
    """Check one ``--max-body-bytes`` value: a whole number of bytes above 0.

    Only ASCII digits count, so ``1e6``, ``+5``, ``5_000`` and ``16M`` are
    refused. More than 18 digits, past an exabyte, is refused too.
    """
    text = value.strip()
    digits = text.lstrip("0")
    if not _CONTENT_LENGTH.fullmatch(text) or not digits or len(digits) > 18:
        raise argparse.ArgumentTypeError(
            f"invalid byte count {value!r}: give a whole number of bytes above 0, "
            "such as 33554432 for 32 MiB"
        )
    return int(digits)


class BodyRefused(Exception):
    """A request body refused from its headers, or one that ended early.

    ``status`` is the HTTP status to answer. ``reason`` names the refusal in
    a few words, such as ``invalid Content-Length``, for a log line.
    ``message`` is the error text for the reply: the reason, then ``": "``
    and *detail* when there is one. None of them holds a header value.
    """

    def __init__(self, status: int, reason: str, detail: str = "") -> None:
        self.status = status
        self.reason = reason
        self.message = f"{reason}: {detail}" if detail else reason
        super().__init__(self.message)


def read_request_body(
    headers: Message,
    rfile: BinaryIO,
    limit: int,
    *,
    reader: str,
    limit_note: str = "set with --max-body-bytes",
) -> bytes:
    """Read a request body of at most *limit* bytes, or raise BodyRefused.

    The length comes from one Content-Length header of ASCII digits, and
    the decision is made before any of the body is read:

    - Transfer-Encoding, such as chunked, gets 411, with or without a
      Content-Length. The server does not decode it, and a request with
      both can be read two ways.
    - No Content-Length gets 411.
    - More than one Content-Length, or one that is not digits, such as
      ``-1``, ``+5``, ``5_0`` or ``0x10``, gets 400.
    - A length over *limit* gets 413. *reader* names the server in its
      message, such as ``collector``, and *limit_note* says in brackets
      where the limit comes from.
    - A body that ends before the length gets 400.

    The caller closes the connection after each refusal, so a body left
    unread is never parsed as the next request. The collector and
    ``record-http`` both read POST bodies with this.
    """
    if "Transfer-Encoding" in headers:
        raise BodyRefused(411, "Transfer-Encoding is not supported", _SEND_A_LENGTH)
    values = headers.get_all("Content-Length") or []
    if not values:
        raise BodyRefused(411, "Content-Length required", _SEND_A_LENGTH)
    value = values[0].strip(" \t")
    if len(values) > 1 or not _CONTENT_LENGTH.fullmatch(value):
        raise BodyRefused(
            400,
            "invalid Content-Length",
            "send one header with the body length in decimal digits",
        )
    digits = value.lstrip("0")
    # A length with more digits than the limit is over it, so int() never
    # sees a long one: it refuses those above 4300 digits.
    if len(digits) > len(str(limit)) or int(digits or "0") > limit:
        raise BodyRefused(
            413,
            "request body too large",
            f"this {reader} accepts at most {limit} bytes ({limit_note})",
        )
    length = int(digits or "0")
    body = rfile.read(length) if length else b""
    if len(body) != length:
        raise BodyRefused(400, "request body ended before Content-Length bytes arrived")
    return body


# ---------------------------------------------------------------------------
# HTTP request handler
# ---------------------------------------------------------------------------

class CollectorHandler(BaseHTTPRequestHandler):
    """HTTP handler for the event collector server."""

    # Injected by the server setup
    store: TraceStore
    _index: EventIndex  # the stored seqs and counts of each session
    _lock: threading.Lock
    _auth_key: str  # empty string = no auth required
    _dashboard: bool = False  # serve web dashboard UI
    _allowed_hosts: frozenset[str] = frozenset()  # --allow-host names, lower case
    _max_body_bytes: int = DEFAULT_MAX_BODY_BYTES  # --max-body-bytes
    _request_id: str = ""  # this request's X-Request-Id, set on first use

    def log_message(self, fmt: str, *args: Any) -> None:
        # Suppress default access log; write to stderr with our prefix
        sys.stderr.write(f"[server] {fmt % args}\n")

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # A request for a single report includes its private lookup handle.
        if "/evidence" in getattr(self, "path", ""):
            self.log_message('"%s /evidence" %s %s', self.command, code, size)
        else:
            super().log_request(code, size)

    def parse_request(self) -> bool:
        # A new request on the connection gets its own ID.
        self._request_id = ""
        return super().parse_request()

    def _header_values(self, name: str) -> list[str]:
        # headers is missing when the request line could not be parsed, and
        # a plain dict for an HTTP/0.9 request on Python 3.14.
        get_all = getattr(getattr(self, "headers", None), "get_all", None)
        return (get_all(name) or []) if get_all is not None else []

    def request_id(self) -> str:
        """Return this request's ID: the client's X-Request-Id, or a new one."""
        if not self._request_id:
            self._request_id = (
                _no_line_breaks(request_id_from(self._header_values(REQUEST_ID_HEADER)))
                or new_request_id()
            )
        return self._request_id

    def end_headers(self) -> None:
        # Every response, http.server's own errors included, carries the
        # request ID and the contract version.
        self.send_header(REQUEST_ID_HEADER, self.request_id())
        self.send_header(CONTRACT_HEADER, str(CONTRACT_VERSION))
        super().end_headers()

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        """Send http.server's own errors, in the envelope when asked for.

        http.server sends 501 for a method without a handler, such as PUT,
        after the headers are parsed, so a request that named the contract
        gets the envelope. Errors it sends before the headers are parsed,
        such as 400 for a bad request line, 414 or 431, cannot see the
        header and keep its HTML page.
        """
        if not contract_version_from(self._header_values(CONTRACT_HEADER)):
            super().send_error(code, message, explain)
            return
        self.log_error("code %d, message %s", code, message)
        short = self.responses.get(code, ("error",))[0]
        data = self._error_body(code, {"error": message or short}, None)
        body = finite_json_dumps(data).encode("utf-8")
        self.send_response(code, message)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _bound_to_loopback(self) -> bool:
        return ipaddress.ip_address(self.server.server_address[0]).is_loopback

    def _host_allowed(self) -> bool:
        """Return False for a GET that a DNS rebinding page could send.

        Only a server on a loopback bind without a key checks the Host. A key
        already stops rebinding, and other binds are reached by any name.
        """
        if self._auth_key or not self._bound_to_loopback():
            return True
        values = self.headers.get_all("Host") or []
        if not values:
            return True
        if len(values) > 1:
            return False
        name = _host_header_name(values[0])
        if not name:
            return False
        return (
            name == "localhost"
            or name in self._allowed_hosts
            or _is_ip_literal(name)
        )

    def _check_auth(self) -> bool:
        """Return True if the request is authorised (or auth is disabled).

        The header is compared with the key in constant time. compare_digest
        refuses a str with non-ASCII characters, and http.server decodes
        header values as latin-1, so both sides are compared as bytes.
        UTF-8 with surrogatepass gives distinct strings distinct bytes, so
        the result matches str equality for every header and key.
        """
        if not self._auth_key:
            return True
        auth = self.headers.get("Authorization", "")
        expected = f"Bearer {self._auth_key}"
        return secrets.compare_digest(
            auth.encode("utf-8", "surrogatepass"),
            expected.encode("utf-8", "surrogatepass"),
        )

    def _error_body(self, status: int, data: Any, code: str | None) -> Any:
        """Return the body for *data*, in the error envelope when asked for.

        An error is sent as {"error": "<message>"}. A request that names
        contract version 1 or later gets
        {"error": {"code", "message", "request_id"}} instead. *code* is the
        public code, by default the one for *status*.
        """
        if (
            status < 400
            or not isinstance(data, dict)
            or not isinstance(data.get("error"), str)
            or not contract_version_from(self._header_values(CONTRACT_HEADER))
        ):
            return data
        return {
            "error": {
                "code": code or _error_code(status),
                "message": data["error"],
                "request_id": self.request_id(),
            }
        }

    def _send_json(
        self,
        status: int,
        data: Any,
        *,
        vary: str | None = None,
        code: str | None = None,
    ) -> None:
        data = self._error_body(status, data, code)
        body = finite_json_dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if vary:
            self.send_header("Vary", vary)
        self.end_headers()
        self.wfile.write(body)

    def _send_ndjson(self, status: int, lines: list[str]) -> None:
        body = "\n".join(lines).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes | None:
        """Return the request body, or None after an error reply.

        :func:`read_request_body` decides from the headers, before it reads
        any of the body, and allows at most ``_max_body_bytes``. Each refusal
        closes the connection, so a body left unread is never parsed as the
        next request.
        """
        limit = self._max_body_bytes
        note = "set with --max-body-bytes"
        if urlparse(self.path).path.rstrip("/") == "/evidence":
            # The contract fixes the cap; --max-body-bytes can only lower it.
            limit = min(limit, evidence_contract.MAX_BYTES)
            note = _EVIDENCE_LIMIT_NOTE
        try:
            return read_request_body(
                self.headers, self.rfile, limit, reader="collector", limit_note=note
            )
        except BodyRefused as refusal:
            return self._refuse_body(refusal.status, {"error": refusal.message})

    def _refuse_body(self, status: int, data: dict) -> None:
        """Answer an error for a body that was not read, and close the connection.

        A client that already closed its end, as one whose body ended early
        may have, gets no reply and leaves no traceback on stderr.
        """
        self.close_connection = True
        try:
            self._send_json(status, data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ------------------------------------------------------------------
    # GET
    # ------------------------------------------------------------------

    def _send_html(self, status: int, html: str, *, vary: str | None = None) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if vary:
            self.send_header("Vary", vary)
        self.end_headers()
        self.wfile.write(body)

    def _send_attachment(
        self,
        status: int,
        content: str,
        *,
        content_type: str,
        filename: str,
    ) -> None:
        body = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if not self._host_allowed():
            self._send_json(403, _HOST_REFUSED)
            return
        if not self._check_auth():
            self._send_json(401, {"error": "Unauthorized"})
            return
        parsed_url = urlparse(self.path)
        path = parsed_url.path.rstrip("/")

        if path.startswith("/evidence/"):
            self._handle_get_evidence(path.removeprefix("/evidence/"))
            return

        # ------------------------------------------------------------------
        # Dashboard UI routes (only when --dashboard is enabled)
        # ------------------------------------------------------------------
        if self._dashboard:
            if path == "" or path == "/":
                self._send_html(200, _wd.render_sessions_page())
                return
            if path == "/cost":
                self._send_html(200, _wd.render_cost_page())
                return
            if path == "/violations":
                self._send_html(200, _wd.render_violations_page())
                return
            # The page's script, curl, scripts and uptime checks read the JSON
            # body that the /health route below sends. Only a request whose
            # Accept names text/html, as a browser navigation's does, gets
            # the page.
            if path == "/health" and _accept_names_html(
                self.headers.get_all("Accept") or []
            ):
                self._send_html(200, _wd.render_health_page(), vary="Accept")
                return
            parts = path.split("/")
            if len(parts) == 3 and parts[1] == "session":
                try:
                    session_id = _decode_read_session_id(parts[2])
                except (UnicodeDecodeError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_html(200, _wd.render_detail_page(session_id))
                return
            # Dashboard API endpoints
            if path == "/api/sessions":
                body = _wd.api_sessions(self.store).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if len(parts) == 5 and parts[1] == "api" and parts[2] == "sessions" and parts[4] == "events":
                try:
                    session_id = _decode_read_session_id(parts[3])
                except (UnicodeDecodeError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                try:
                    result = _wd.api_session_events(self.store, session_id)
                except (
                    CorruptSessionMetaError,
                    AmbiguousSessionPrefixError,
                    RefusedSessionError,
                ) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                if result is None:
                    self._send_json(404, {"error": f"session not found: {parts[3]}"})
                    return
                body = result.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if len(parts) == 5 and parts[1] == "api" and parts[2] == "sessions" and parts[4] == "review":
                try:
                    session_id = _decode_read_session_id(parts[3])
                except (UnicodeDecodeError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                try:
                    result = _wd.api_session_review(self.store, session_id)
                except (
                    NonObjectEventDataError,
                    UnusableTimestampError,
                    CorruptSessionMetaError,
                    AmbiguousSessionPrefixError,
                    RefusedSessionError,
                ) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                if result is None:
                    self._send_json(404, {"error": f"session not found: {parts[3]}"})
                    return
                body = result.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if len(parts) == 5 and parts[1] == "api" and parts[2] == "sessions" and parts[4] == "compare":
                try:
                    session_id = _decode_read_session_id(parts[3])
                    other_values = parse_qs(parsed_url.query).get("other", [])
                    if len(other_values) != 1:
                        raise ValueError("compare requires one other session ID")
                    other_id = validate_stored_id(other_values[0], "stored session ID")
                except (UnicodeDecodeError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                try:
                    result = _wd.api_session_compare(self.store, session_id, other_id)
                except (
                    NonObjectEventDataError,
                    UnusableTimestampError,
                    CorruptSessionMetaError,
                    AmbiguousSessionPrefixError,
                    RefusedSessionError,
                ) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    self._send_json(400, {"error": f"comparison failed: {exc}"})
                    return
                if result is None:
                    self._send_json(404, {"error": "one or both sessions were not found"})
                    return
                body = result.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if len(parts) == 5 and parts[1] == "api" and parts[2] == "sessions" and parts[4] == "share":
                try:
                    session_id = _decode_read_session_id(parts[3])
                except (UnicodeDecodeError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                modes = parse_qs(parsed_url.query).get("mode", [])
                if modes != ["minimized"]:
                    self._send_json(400, {"error": "only mode=minimized is supported"})
                    return
                try:
                    result = _wd.api_minimized_review_share(self.store, session_id)
                except (
                    NonObjectEventDataError,
                    UnusableTimestampError,
                    CorruptSessionMetaError,
                    AmbiguousSessionPrefixError,
                    RefusedSessionError,
                ) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                if result is None:
                    self._send_json(404, {"error": f"session not found: {parts[3]}"})
                    return
                self._send_attachment(
                    200,
                    result,
                    content_type="text/html; charset=utf-8",
                    filename=f"review-{_attachment_stem(session_id)}-minimized.html",
                )
                return
            if len(parts) == 5 and parts[1] == "api" and parts[2] == "sessions" and parts[4] == "otlp":
                try:
                    session_id = _decode_read_session_id(parts[3])
                except (UnicodeDecodeError, ValueError) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                try:
                    result = _wd.api_session_otlp(self.store, session_id)
                except (
                    NonObjectEventDataError,
                    UnusableTimestampError,
                    UnusableTenantError,
                    CorruptSessionMetaError,
                    AmbiguousSessionPrefixError,
                    RefusedSessionError,
                ) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    self._send_json(400, {"error": f"OTLP export failed: {exc}"})
                    return
                if result is None:
                    self._send_json(404, {"error": f"session not found: {parts[3]}"})
                    return
                self._send_attachment(
                    200,
                    result,
                    content_type="application/json",
                    filename=f"trace-{_attachment_stem(session_id)}-otlp.json",
                )
                return

        if path == "/health":
            # With the dashboard on, Accept picks the page or this body, so a
            # browser cache must not reuse one response for the other.
            self._send_json(
                200,
                {"status": "ok", "sessions": len(self.store.list_sessions())},
                vary="Accept" if self._dashboard else None,
            )
            return

        if path == "/sessions":
            sessions = self.store.list_sessions()
            data = [json.loads(m.to_json()) for m in sessions]
            for entry in data:
                for name in _COUNT_FIELDS:
                    entry.pop(name, None)
            self._send_json(200, data)
            return

        # /sessions/<id>/events
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "sessions" and parts[3] == "events":
            try:
                session_id = _decode_read_session_id(parts[2])
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            try:
                if not self.store.session_exists(session_id):
                    found = self.store.find_session(session_id)
                    if not found:
                        self._send_json(404, {"error": f"session not found: {session_id}"})
                        return
                    session_id = found
                events = self.store.load_events(session_id)
            except (
                CorruptSessionMetaError,
                AmbiguousSessionPrefixError,
                RefusedSessionError,
            ) as exc:
                self._send_json(
                    400, {"error": str(exc)}, code=_stored_session_code(exc)
                )
                return
            self._send_ndjson(200, [e.to_json() for e in events])
            return

        # /sessions/<id>
        if len(parts) == 3 and parts[1] == "sessions":
            try:
                session_id = _decode_read_session_id(parts[2])
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            try:
                if not self.store.session_exists(session_id):
                    found = self.store.find_session(session_id)
                    if not found:
                        self._send_json(404, {"error": f"session not found: {session_id}"})
                        return
                    session_id = found
                meta = self.store.load_meta(session_id)
            except (CorruptSessionMetaError, AmbiguousSessionPrefixError) as exc:
                self._send_json(
                    400, {"error": str(exc)}, code=_stored_session_code(exc)
                )
                return
            try:
                event_count, max_seq = self.store.stream_counts(session_id, self._index)
            except ValueError as exc:
                # events.ndjson is a symlink or not a regular file.
                self._send_json(400, {"error": str(exc)}, code=SESSION_UNREADABLE)
                return
            except OSError as exc:
                sys.stderr.write(
                    f"[server] could not read session events "
                    f"(request {self.request_id()}): {exc}\n"
                )
                self._send_json(500, {"error": "the collector could not read the session"})
                return
            data = json.loads(meta.to_json())
            data.update(event_count=event_count, max_seq=max_seq)
            self._send_json(200, data)
            return

        self._send_json(404, {"error": "not found"})

    # ------------------------------------------------------------------
    # POST
    # ------------------------------------------------------------------

    def do_POST(self) -> None:
        # Browsers send Origin on every POST and the clients we ship never do.
        # Checked before the key, so a proxy that adds the bearer to browser
        # requests does not let web pages write.
        if "Origin" in self.headers:
            self._send_json(403, _ORIGIN_REFUSED)
            return
        if not self._check_auth():
            self._send_json(401, {"error": "Unauthorized"})
            return
        path = urlparse(self.path).path.rstrip("/")
        body = self._read_body()
        if body is None:
            return

        if path == "/evidence":
            self._handle_post_evidence(body)
            return

        if path == "/events":
            self._handle_post_events(body)
            return

        if path == "/sessions":
            self._handle_post_sessions(body)
            return

        self._send_json(404, {"error": "not found"})

    def _evidence_file(self, sid: str) -> Path:
        # A sidecar is invisible to session listing and tenant administration.
        return self.store._store_file(f".{sid}.json", "evidence report")

    def _read_evidence(self, sid: str) -> dict | None:
        path = self._evidence_file(sid)
        try:
            fd = open_regular_file(path)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as f:
            summary = evidence_contract.decode(f.read(evidence_contract.MAX_BYTES + 1))
        if summary["session_id"] != sid:
            raise ValueError("wrong evidence ID")
        return summary

    def _handle_get_evidence(self, sid: str) -> None:
        if not evidence_contract.valid_id(sid):
            self._send_json(400, {"error": "invalid evidence ID"})
            return
        try:
            summary = self._read_evidence(sid)
        except (OSError, ValueError, RecursionError):
            self._send_json(500, {"error": "cannot read evidence"})
            return
        if summary is None:
            self._send_json(404, {"error": "evidence not found"})
            return
        self._send_json(200, summary)

    def _create_evidence(self, summary: dict) -> bool:
        """Publish a complete file exactly once, even when file locks are unavailable."""
        sid = summary["session_id"]
        # A legacy session might predate the reserved ID format.
        if self.store._session_dir(sid).exists():
            return False
        path = self._evidence_file(sid)
        staged = stage_atomic(path, finite_json_dumps(summary), mode=0o600)
        try:
            # Unlike replace, link cannot overwrite a concurrent writer.
            try:
                os.link(staged, path)
            except FileExistsError:
                return self._read_evidence(sid) == summary
            fsync_directory(path.parent)
            return True
        finally:
            discard_staged(staged)

    def _handle_post_evidence(self, body: bytes) -> None:
        try:
            summary = evidence_contract.decode(body)
        except (ValueError, RecursionError):
            self._send_json(400, {"error": "invalid evidence report"})
            return
        sid = summary["session_id"]
        try:
            with self._lock, self.store.write_lock():
                accepted = self._create_evidence(summary)
        except (OSError, ValueError, RecursionError):
            self._send_json(500, {"error": "cannot store evidence"})
            return
        if not accepted:
            self._send_json(409, {"error": "evidence ID conflict"})
            return
        self._send_json(200, {"session_id": sid, "status": "ok"})

    def _handle_post_events(self, body: bytes) -> None:
        """Accept a batch of NDJSON events.

        Each line is stored or refused on its own. A line that does not parse,
        has an invalid session ID, has ``data`` that is present but not a
        JSON object, has a ``timestamp`` that is not a Unix time in seconds,
        or has a ``seq`` that is not an integer from 1 to 2^53 - 1 is not
        stored and counts in ``errors``. An event without ``data`` is stored
        with an empty object. An event without ``timestamp`` is stored with
        the current time.

        A line whose seq a stored line of its session already has, from an
        earlier request or earlier in this one, counts as accepted and is not
        stored again. A line without seq is stored each time it is sent.

        When a line is refused, the answer also has ``refused``: the first
        REFUSED_LIMIT refused lines, each with its line number in the body
        from 1, its seq when it has one to list, and its refusal code. It
        holds no text from the line.
        """
        accepted = 0
        errors = 0
        refused: list[dict[str, Any]] = []
        lines = split_lf_lines(body.decode("utf-8", errors="replace"))
        # Blank lines are skipped but still count, so a line's number is its
        # place in the body. Only JSON white space is stripped: a line with
        # other white space outside a string, such as U+2028, is not JSON.
        for number, line in enumerate(lines, start=1):
            line = line.strip(_BLANK_LINE_CHARS)
            if not line:
                continue
            code, seq = self._store_event_line(line)
            if not code:
                accepted += 1
                continue
            errors += 1
            if len(refused) < REFUSED_LIMIT:
                entry: dict[str, Any] = {"line": number}
                if seq is not None:
                    entry["seq"] = seq
                entry["code"] = code
                refused.append(entry)

        status = 200 if errors == 0 else 202
        answer: dict[str, Any] = {"accepted": accepted, "errors": errors}
        if refused:
            answer["refused"] = refused
        self._send_json(status, answer)

    def _store_event_line(self, line: str) -> tuple[str, int | None]:
        """Store one POST /events line, or refuse it.

        Return ``""`` when the line is stored, else its refusal code, with
        its seq when it has one to list.
        """
        try:
            event = TraceEvent.from_json(line)
        except Exception as exc:
            sys.stderr.write(f"[server] event parse error: {exc}\n")
            return _unreadable_line(line)
        seq = _listed_seq(extra_fields(event).get("seq"))
        # Checked before the session is auto-created, so a batch of refused
        # events leaves no session behind.
        if not isinstance(event.data, Mapping):
            sys.stderr.write(refused_event_warning("server", event))
            return INVALID_DATA, seq
        if usable_time(event.timestamp) is None:
            sys.stderr.write(refused_timestamp_warning("server", event))
            return INVALID_TIMESTAMP, seq
        try:
            _check_event_seq(event)
        except ValueError:
            sys.stderr.write(_refused_seq_warning(event))
            return INVALID_SEQ, None
        try:
            # validate_session_id reads the number 12345 as "12345". The
            # store would create that session, then refuse the event because
            # its session_id is not that string.
            if not isinstance(event.session_id, str):
                raise ValueError("session ID must be a string")
            session_id = validate_session_id(event.session_id)
            if evidence_contract.valid_id(session_id.lower()):
                return INVALID_SESSION_ID, seq
            if evidence_contract.reserved_fields(extra_fields(event)):
                return INVALID_EVENT, seq
        except ValueError as exc:
            sys.stderr.write(f"[server] event parse error: {exc}\n")
            return INVALID_SESSION_ID, seq
        try:
            with self._lock:
                # Auto-create session if it doesn't exist. _meta_exists
                # raises for a session the store refuses.
                if not self.store._meta_exists(session_id):
                    meta = SessionMeta(tenant_id=event.tenant_id)
                    meta.session_id = session_id
                    self.store.create_session(meta)
                self.store.append_event(session_id, event, index=self._index)
        except OSError as exc:
            # A failure to write is the server's, so the line names the
            # request for the client to quote.
            sys.stderr.write(
                f"[server] could not store an event (request {self.request_id()}): {exc}\n"
            )
            return INTERNAL_ERROR, seq
        except Exception as exc:
            sys.stderr.write(f"[server] event parse error: {exc}\n")
            return _store_refusal_code(exc), seq
        return "", None

    def _handle_post_sessions(self, body: bytes) -> None:
        """Create or update session metadata."""
        try:
            data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict):
                self._send_json(400, {"error": "session metadata must be a JSON object"})
                return
            session_id = data.get("session_id", "")
            if not session_id:
                self._send_json(400, {"error": "session_id required"})
                return
            session_id = validate_session_id(session_id)
            if evidence_contract.valid_id(session_id.lower()) or evidence_contract.reserved_fields(data):
                self._send_json(400, {"error": "evidence requires a separate upload"})
                return

            with self._lock:
                # _meta_exists raises for a session the store refuses.
                if self.store._meta_exists(session_id):
                    # Update existing meta
                    meta = self.store.load_meta(session_id)
                    meta.tenant_id = validate_optional_tenant_id(meta.tenant_id)
                    new_tenant = ""
                    if "tenant_id" in data:
                        incoming_tenant = validate_optional_tenant_id(
                            data["tenant_id"]
                        )
                        if meta.tenant_id and incoming_tenant != meta.tenant_id:
                            self._send_json(409, {"error": "session tenant cannot be cleared or changed"})
                            return
                        if not meta.tenant_id and incoming_tenant:
                            new_tenant = incoming_tenant
                    for k, v in data.items():
                        if k in _UPDATABLE_META_FIELDS:
                            setattr(meta, k, v)
                    if new_tenant:
                        meta.tenant_id = new_tenant
                    # Check the merged meta before the tag, which rewrites
                    # the events, so a refused update changes nothing.
                    check_session_meta(meta)
                    _check_session_times(meta)
                    if new_tenant:
                        self.store.tag_session(session_id, new_tenant)
                    self.store.update_meta(meta)
                else:
                    if "_unknown_fields" in data:
                        self._send_json(400, {"error": "_unknown_fields is a reserved key"})
                        return
                    meta = SessionMeta.from_json(body.decode("utf-8"))
                    # create_session stores the ID as this validated string.
                    meta.session_id = session_id
                    # The counts come from the stored events. An update
                    # ignores them because they are not metadata fields.
                    for name in _COUNT_FIELDS:
                        extra_fields(meta).pop(name, None)
                    check_session_meta(meta)
                    _check_session_times(meta)
                    self.store.create_session(meta)

            self._send_json(200, {"session_id": session_id, "status": "ok"})
        except (CorruptSessionMetaError, RefusedSessionError) as exc:
            # The stored session cannot be read, so the request was fine.
            self._send_json(400, {"error": str(exc)}, code=SESSION_UNREADABLE)
        except OSError as exc:
            # A failure to write is the server's, and its text can name the
            # storage path, so the reply says only that it failed.
            sys.stderr.write(
                f"[server] could not store session metadata "
                f"(request {self.request_id()}): {exc}\n"
            )
            self._send_json(500, {"error": "the collector could not store the session"})
        except Exception as exc:
            self._send_json(400, {"error": str(exc)})


def _make_handler(
    store: TraceStore,
    lock: threading.Lock,
    auth_key: str = "",
    dashboard: bool = False,
    allowed_hosts: Iterable[str] = (),
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    index: EventIndex | None = None,
) -> type:
    """Return a CollectorHandler subclass with store, lock, auth key, dashboard flag, allowed Host names, body limit and event index injected.

    Without *index* the handler gets a new EventIndex of its own.
    """
    class Handler(CollectorHandler):
        pass
    Handler.store = store
    Handler._index = index if index is not None else EventIndex()
    Handler._lock = lock
    Handler._auth_key = auth_key
    Handler._dashboard = dashboard
    Handler._allowed_hosts = frozenset(name.lower() for name in allowed_hosts)
    Handler._max_body_bytes = max_body_bytes
    return Handler


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------

# The routes that do_POST and do_GET serve, in the order they check them,
# for the banner. do_GET checks the dashboard's, when it is on, after
# GET /evidence/<case code> and before the rest.
API_ROUTES = (
    "POST /evidence",
    "POST /events",
    "POST /sessions",
    "GET /evidence/<case code>",
    "GET /health",
    "GET /sessions",
    "GET /sessions/<id>/events",
    "GET /sessions/<id>",
)
DASHBOARD_ROUTES = (
    "GET /",
    "GET /cost",
    "GET /violations",
    "GET /health (Accept: text/html)",
    "GET /session/<id>",
    "GET /api/sessions",
    "GET /api/sessions/<id>/events",
    "GET /api/sessions/<id>/review",
    "GET /api/sessions/<id>/compare",
    "GET /api/sessions/<id>/share",
    "GET /api/sessions/<id>/otlp",
)


def run_server(
    port: int,
    storage_dir: str,
    host: str | None = None,
    auth_key: str = "",
    dashboard: bool = False,
    allowed_hosts: Iterable[str] = (),
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
) -> None:
    """Start the collector server and block until interrupted.

    When *auth_key* is non-empty, all requests must include
    ``Authorization: Bearer <auth_key>`` or receive 401.
    When *dashboard* is True, the server also serves a browser-based UI at ``/``.
    *allowed_hosts* are the extra Host names a loopback server without a key
    accepts on a GET. A POST body over *max_body_bytes* gets 413 unread.
    """
    host = resolve_server_host(host, dashboard=dashboard, auth_key=auth_key)
    store = TraceStore(storage_dir)
    lock = threading.Lock()
    handler_class = _make_handler(
        store,
        lock,
        auth_key=auth_key,
        dashboard=dashboard,
        allowed_hosts=allowed_hosts,
        max_body_bytes=max_body_bytes,
    )

    server = HTTPServer((host, port), handler_class)
    auth_note = " (auth enabled)" if auth_key else " (no auth)"
    dash_note = f"\n[agent-strace server] dashboard: http://{host}:{port}/" if dashboard else ""
    ui_routes = (
        f"[agent-strace server] ui      : {'  '.join(DASHBOARD_ROUTES)}\n" if dashboard else ""
    )
    sys.stderr.write(
        f"[agent-strace server] listening on {host}:{port}{auth_note}\n"
        f"[agent-strace server] storage: {Path(storage_dir).resolve()}\n"
        f"[agent-strace server] max body: {max_body_bytes} bytes per POST\n"
        f"[agent-strace server] health: http://{host}:{port}/health{dash_note}\n"
        f"\n"
        f"[agent-strace server] purpose : collect traces from remote agents\n"
        f"[agent-strace server] usage   : set AGENT_STRACE_ENDPOINT=http://<this-host>:{port} on each agent machine\n"
        f"[agent-strace server] api     : {'  '.join(API_ROUTES)}\n"
        f"{ui_routes}"
        f"[agent-strace server] inspect : agent-strace list / replay / export  (reads the same storage dir)\n"
        f"[agent-strace server] html    : agent-strace replay --format html    (shareable single-file viewer)\n"
        f"[agent-strace server] otlp    : agent-strace export --format otlp --endpoint <collector-url>\n"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\n[agent-strace server] shutting down\n")
    finally:
        server.server_close()


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------

def cmd_server(args: argparse.Namespace) -> int:
    subcommand = getattr(args, "server_subcommand", None)

    if subcommand == "keygen":
        sys.stdout.write(generate_api_key() + "\n")
        return 0

    # The server has no SSO, so starting with these flags would serve without
    # the authentication they ask for. A flag counts when given, even with an
    # empty value. Name the flags only: --oidc-client-secret holds a secret.
    sso_flags = []
    for dest, flag in (
        ("auth", "--auth"),
        ("oidc_issuer", "--oidc-issuer"),
        ("oidc_client_id", "--oidc-client-id"),
        ("oidc_client_secret", "--oidc-client-secret"),
        ("enforce_sso", "--enforce-sso"),
    ):
        value = getattr(args, dest, None)
        if value is not None and value is not False:
            sso_flags.append(flag)
    if sso_flags:
        sys.stderr.write(
            "Error: agent-strace server has no SSO, so it refuses to start with "
            f"{', '.join(sso_flags)}; to require authentication, "
            "use --auth-key instead\n"
        )
        return 1

    port = getattr(args, "port", 4317)
    storage = getattr(args, "storage", None) or os.environ.get(
        "AGENT_STRACE_STORAGE", DEFAULT_TRACE_DIR
    )
    requested_host = getattr(args, "host", None)
    auth_key = (
        getattr(args, "auth_key", None)
        or os.environ.get("AGENT_STRACE_AUTH_KEY", "")
    ).strip()
    # The flag wins over the env var, as --auth-key does.
    body_limit = getattr(args, "max_body_bytes", None)
    if body_limit is None:
        env_limit = os.environ.get(MAX_BODY_BYTES_ENV, "").strip()
        try:
            body_limit = max_body_bytes(env_limit) if env_limit else DEFAULT_MAX_BODY_BYTES
        except argparse.ArgumentTypeError as exc:
            sys.stderr.write(f"Error: {MAX_BODY_BYTES_ENV}: {exc}\n")
            return 1
    dashboard = getattr(args, "dashboard", False)
    try:
        host = resolve_server_host(
            requested_host,
            dashboard=dashboard,
            auth_key=auth_key,
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    run_server(
        port=port,
        storage_dir=storage,
        host=host,
        auth_key=auth_key,
        dashboard=dashboard,
        allowed_hosts=getattr(args, "allow_host", None) or (),
        max_body_bytes=body_limit,
    )
    return 0
