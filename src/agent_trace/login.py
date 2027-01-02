"""``agent-strace login`` and ``logout``: one collector key for this machine.

``login --endpoint URL`` gets a key for this machine from a collector and
saves it in ``~/.agent-strace/push.json``. ``logout`` removes it.

- Sign-in is the device flow in the collector contract
  (docs/collector-contract.md, "Sign-in"): ``POST /auth/device``, then
  ``POST /auth/token`` every ``interval`` seconds until the user approves the
  code on the collector's page.
- A collector without sign-in answers ``POST /auth/device`` with 401, 404, 405
  or 501, as ``agent-strace server`` does. login then asks for a key, read
  without echo. ``--key-stdin`` reads it from standard input instead and
  skips sign-in.
- Before it saves anything, login checks the key once with ``GET /sessions``.
  Those are the only requests it makes.
- After the check, login lists the projects of the trace store with sessions
  from the last 30 days, all on, and asks which to turn off. The key and the
  choices are written together, so a ``push.json`` with a key always has them.

``agent-strace push`` (push.py) uploads sessions manually. Automatic uploads
for future hook sessions require a separate opt-in, saved with this key.
The AGENT_STRACE_ENDPOINT event stream is configured separately.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import http.client
import json
import os
import re
import socket
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .collector_client import _NETLOC, validate_collector_endpoint
from .fileutil import file_lock, write_atomic
from .http_post import no_redirect_opener
from .inert import inert
from .models import usable_number
from .push_settings import (
    PUSH_FILE_NAME as PUSH_FILE_NAME,
    LoginError,
    _UnreadablePushFile,
    push_file,
    read_push_file,
)
from .server import CONTRACT_HEADER, CONTRACT_VERSION, REQUEST_ID_HEADER, request_id_from
from .store import TraceStore, default_trace_dir

# The notice login shows before the projects step. It is one constant, so
# the text changes in one place. push.json stores no copy, digest or version
# of it: a saved login is not asked again when the text changes. The data
# fields it lists are every key the metadata tier keeps as recorded
# (hooks._METADATA_KEYS and hooks._METADATA_SHAPED_KEYS, less hook_config,
# which goes by the rule, and capture, the marker); tests/test_push.py
# compares the two.
CONSENT_NOTICE = (
    "Run agent-strace push to upload saved sessions of the projects left on to this collector. "
    "Automatic uploads require a separate opt-in. Both send each session's IDs "
    "(the conversation ID too), tenant, "
    "times, counts, depth, trace flags, redaction flag, agent name, agent provider and version, "
    "upload tier and whether its hash chain verifies, and each event's type, time, IDs, line "
    "number, duration, redaction flag and the session's tenant, a capture: metadata-only "
    "marker, and these data "
    "fields as recorded: mode, provider, source, model, "
    "permission_mode, redaction, tool_name, tool_use_id, turn_id, hook_event, hook_event_name, "
    "stop_reason, reason, status, duration_ms, agent_id, agent_type, agent_name, "
    "child_session_id, child_link, token_usage, input_tokens, output_tokens, total_tokens and "
    "opencode_shell_ref. "
    "Of those, opencode_shell_ref goes only as an OpenCode shell ID of 24 hex digits, and "
    "source, reason, stop_reason and status only as a short label such as "
    "end_turn, other text as [OMITTED], and a decision's reason as [OMITTED]; one that holds "
    "an object sends its key names, with "
    "each value by the rule below, and one that holds a list sends it empty. Anywhere else, a "
    "number, true, false or null goes as recorded, text as [OMITTED], an object as its key "
    "names and a list empty. The session's command, tickets, team and workspace stay here. "
    "agent-strace push --dry-run --show prints what would be sent."
)

PUSH_FILE_VERSION = 1
PROJECT_WINDOW_DAYS = 30
LOCK_TIMEOUT = 2.0
REQUEST_TIMEOUT = 15.0
MAX_ANSWER_BYTES = 64 * 1024
SLOW_DOWN_SECONDS = 5

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

# POST /auth/device answers from a collector that does not offer sign-in.
NO_SIGN_IN_STATUSES = frozenset({401, 404, 405, 501})
# Statuses the contract says to retry with backoff.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

MACHINE_NAME_RULE = "1 to 64 letters, digits, dots, underscores or hyphens (A-Z a-z 0-9 . _ -)"
_MACHINE_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SIGN_IN_KEY = re.compile(r"ast_[A-Za-z0-9._~+/-]{1,256}")
_KEY_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_ERROR_CODE = re.compile(r"[a-z_]{1,64}")
# What the user types: printable ASCII, so it cannot move the cursor or hide
# text. The contract puts no rule on its characters, so a space is allowed,
# but not a code of spaces only.
_USER_CODE = re.compile(r"[ -~]*[!-~][ -~]*")
USER_CODE_LIMIT = 64
# The longest --endpoint login takes, and the longest saved one it shows,
# each without its trailing "/", as login saves it.
ENDPOINT_LIMIT = 2048
# What the user opens: printable ASCII without spaces.
_URI = re.compile(r"[!-~]{1,2048}")
_DEVICE_CODE = re.compile(r"[!-~]{1,4096}")
# The shortest key login saves and push sends. The keys the device flow gives
# (ast_...) are longer; a shorter one is too easy to guess.
KEY_MIN_LENGTH = 16
# A pasted key goes into the Authorization header, so it must be one header
# token: printable ASCII without spaces, at least KEY_MIN_LENGTH long, so it
# and the short-key message use one minimum.
_PASTED_KEY = re.compile(rf"[!-~]{{{KEY_MIN_LENGTH},4096}}")
_PRINTABLE_TOKEN = re.compile(r"[!-~]+")
# Text in the shape of a key the contract makes, which login never prints.
_KEY_SHAPE = re.compile(r"ast_[A-Za-z0-9._~+/-]+")
REDACTED = "[redacted]"
RECEIVER_TEXT_LIMIT = 200

EXIT_USAGE = 2
EXIT_INTERRUPTED = 130


class _KeyRefused(LoginError):
    """The collector answered the key check with 401 or 403."""


class _AnswerTooLarge(LoginError):
    """The collector's answer is over MAX_ANSWER_BYTES. ``status`` is its HTTP status."""

    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status


class _Unreachable(Exception):
    """The request got no HTTP answer.

    ``retry`` tells whether to back off and try again. ``sent`` tells whether
    the collector may have got the request: urllib wraps in URLError only
    the errors from connecting and sending, so any other error came after
    the request was sent.
    """

    def __init__(self, detail: str, *, retry: bool, sent: bool) -> None:
        super().__init__(detail)
        self.retry = retry
        self.sent = sent


# ---------------------------------------------------------------------------
# push.json
# ---------------------------------------------------------------------------


def _private_directory(directory: Path) -> None:
    """Create *directory* with mode 0700, or set it to 0700 when others can read it."""
    if directory.is_symlink():
        raise LoginError(f"refusing to write the key into a symlinked directory: {inert(directory)}")
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt" and stat.S_IMODE(directory.stat().st_mode) & 0o077:
            os.chmod(directory, 0o700)
    except OSError as exc:
        raise LoginError(f"could not use {inert(directory)}: {inert(exc)}") from None


def _locked(path: Path, command: str) -> contextlib.ExitStack:
    """Return a context that holds the push.json lock.

    Raises LoginError when another process holds it for LOCK_TIMEOUT
    seconds. The lock is taken here, so a TimeoutError from a request made
    while it is held is not read as a busy lock.
    """
    _private_directory(path.parent)
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(file_lock(path, timeout=LOCK_TIMEOUT))
    except TimeoutError:
        raise LoginError(
            f"another agent-strace login or logout is using {inert(path)}; "
            f"run {command} again when it ends"
        ) from None
    except OSError as exc:
        raise LoginError(f"could not lock {inert(path)}: {inert(exc)}") from None
    return stack


def _has_key(data: dict | None) -> bool:
    """Tell whether push.json holds a key: a string that is not empty."""
    key = (data or {}).get("key")
    return isinstance(key, str) and key != ""


def _has_key_field(data: dict | None) -> bool:
    """Tell whether push.json has a key field, usable or not."""
    return data is not None and "key" in data


_NOT_LOGGED_IN = "Not logged in: this machine has no saved key.\n"


def _usable_endpoint(value: object) -> str:
    """Return a saved endpoint that login would take with --endpoint, in the
    form login saves it, without a trailing "/", or ""."""
    if not isinstance(value, str):
        return ""
    try:
        endpoint = validate_collector_endpoint(value, allow_insecure_http=True)
    except ValueError:
        return ""
    return endpoint if len(endpoint) <= ENDPOINT_LIMIT else ""


def _saved_key_names(data: dict) -> tuple[str, str]:
    """Return the saved endpoint and key_id, each "" when missing or unusable.

    The collector chooses the key_id, so one that holds the key or text in
    a key's shape is not shown.
    """
    endpoint = _usable_endpoint(data.get("endpoint"))
    key_id, key = data.get("key_id"), data.get("key")
    if (
        not isinstance(key_id, str)
        or not _KEY_ID.fullmatch(key_id)
        or _KEY_SHAPE.search(key_id)
        or (isinstance(key, str) and key and key in key_id)
    ):
        key_id = ""
    return endpoint, key_id


def _saved_projects(data: dict | None) -> dict[str, dict]:
    projects = (data or {}).get("projects")
    if not isinstance(projects, dict):
        return {}
    return {
        directory: dict(choice)
        for directory, choice in projects.items()
        if isinstance(directory, str) and isinstance(choice, dict)
    }


def _write_push_file(path: Path, data: dict) -> None:
    _private_directory(path.parent)
    try:
        write_atomic(path, json.dumps(data, indent=2) + "\n", mode=0o600)
    except (OSError, ValueError) as exc:
        # The text of an OSError names the file, never its content.
        raise LoginError(f"could not write {inert(path)}: {inert(exc)}") from None


# ---------------------------------------------------------------------------
# Machine name
# ---------------------------------------------------------------------------


def default_machine_name() -> str:
    """Return the host name, cleaned to the contract's ``machine_name`` rule."""
    try:
        host = socket.gethostname()
    except OSError:
        host = ""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", host).strip("-.")[:64].strip("-.")
    return name or "machine"


def valid_machine_name(name: str) -> bool:
    return isinstance(name, str) and _MACHINE_NAME.fullmatch(name) is not None


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """Return *text* with each of *secrets*, and any text in a key's shape, as [redacted]."""
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return _KEY_SHAPE.sub(REDACTED, text)


def receiver_text(text: object, secrets: Iterable[str] = ()) -> str:
    """Return text from a collector as one line that is safe to print.

    Characters that ``str.isprintable()`` rejects are dropped, so no control
    or bidi character reaches the terminal, and each run of white space
    becomes one space. The secrets login sent, and any text in a key's
    shape, become [redacted] before the line is cut to 200 characters, so
    the cut cannot leave part of a key.
    """
    text = "".join(ch for ch in str(text) if ch.isprintable() or ch.isspace())
    text = redact(" ".join(text.split()), secrets)
    if len(text) > RECEIVER_TEXT_LIMIT:
        text = text[:RECEIVER_TEXT_LIMIT - 3] + "..."
    return text


@dataclass
class _Answer:
    status: int
    document: object = None
    request_id: str = ""
    # What login sent that it never prints: the key and the device_code.
    secrets: frozenset = frozenset()

    def error(self) -> dict:
        """Return the error envelope's object, or {} for the older body or none."""
        if isinstance(self.document, dict) and isinstance(self.document.get("error"), dict):
            return self.document["error"]
        return {}

    def code(self) -> str:
        code = self.error().get("code")
        return code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else ""

    def describe(self) -> str:
        """Return "HTTP 400 invalid_request: message (request ID x)" for a message."""
        text = f"HTTP {self.status}"
        if self.code():
            text += f" {self.code()}"
        message = self.error().get("message")
        if not message and isinstance(self.document, dict) and isinstance(self.document.get("error"), str):
            message = self.document["error"]
        if isinstance(message, str) and receiver_text(message):
            text += f": {receiver_text(message, self.secrets)}"
        if 300 <= self.status < 400:
            text += " (redirects are not followed; give the final URL with --endpoint)"
        if self.request_id:
            text += f" (request ID {self.request_id})"
        # The code and the request ID passed their own rules, but either can
        # still be a copy of the key.
        return redact(text, self.secrets)


class _Collector:
    """The few contract requests login makes, without following redirects."""

    def __init__(self, endpoint: str, opener=None, timeout: float = REQUEST_TIMEOUT) -> None:
        self.endpoint = endpoint
        if opener is None:
            # Through a proxy, a plain HTTP request shows the key to the
            # proxy, and http_proxy sends even a loopback request off this
            # machine. Over https the proxy only relays the encrypted
            # connection, as for the hooks.
            plain = urllib.parse.urlsplit(endpoint).scheme == "http"
            opener = no_redirect_opener(proxies={} if plain else None)
        self.opener = opener
        self.timeout = timeout
        # Every key and device_code sent so far: a collector may copy any of
        # them into a later answer.
        self.secrets: set[str] = set()

    def request(
        self, method: str, path: str, *, body: dict | None = None, key: str = "",
        read_success: bool = True,
    ) -> _Answer:
        headers = {"Accept": "application/json", CONTRACT_HEADER: str(CONTRACT_VERSION)}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if key:
            headers["Authorization"] = f"Bearer {key}"
            self.secrets.add(key)
        if body is not None and isinstance(body.get("device_code"), str):
            self.secrets.add(body["device_code"])
        secrets = frozenset(self.secrets)
        request = urllib.request.Request(
            self.endpoint + path, data=data, headers=headers, method=method,
        )
        try:
            try:
                response = self.opener.open(request, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                status = response.status
                answer = _Answer(
                    status=status,
                    request_id=request_id_from(response.headers.get_all(REQUEST_ID_HEADER) or []),
                    secrets=secrets,
                )
                if status != 200 or read_success:
                    raw = response.read(MAX_ANSWER_BYTES + 1)
                    if len(raw) > MAX_ANSWER_BYTES:
                        raise _AnswerTooLarge(
                            f"the collector's answer to {method} {path} is over "
                            f"{MAX_ANSWER_BYTES // 1024} KiB",
                            status=status,
                        )
                    try:
                        answer.document = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        answer.document = None
                return answer
        except LoginError:
            raise
        except TimeoutError:
            raise _Unreachable("timed out", retry=True, sent=True) from None
        except urllib.error.URLError as exc:
            # The reason can hold text the collector sent, such as a bad
            # status line.
            reason = exc.reason
            retry = isinstance(reason, (TimeoutError, ConnectionError))
            raise _Unreachable(receiver_text(reason, secrets), retry=retry, sent=False) from None
        except ConnectionError as exc:
            raise _Unreachable(receiver_text(exc, secrets) or type(exc).__name__, retry=True, sent=True) from None
        except (http.client.HTTPException, OSError) as exc:
            raise _Unreachable(receiver_text(exc, secrets) or type(exc).__name__, retry=False, sent=True) from None


# ---------------------------------------------------------------------------
# Sign-in
# ---------------------------------------------------------------------------


@dataclass
class DeviceAnswer:
    device_code: str = field(repr=False)
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    expires_in: int
    interval: int


def _whole_seconds(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


# The loopback hosts the contract allows for an http approval page.
_LOOPBACK_PAGE_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _approval_page(value: object, name: str) -> str:
    """Return *value* when it is an https URL, or http on loopback, safe to print.

    Loopback is ``localhost``, ``127.0.0.1`` or ``[::1]``, as the contract
    says. The netloc is host[:port], so user info, a backslash or text after
    a bracketed address is refused on every Python. The URL is printable
    ASCII without spaces, so it cannot move the cursor or hide text on the
    terminal.
    """
    if not isinstance(value, str) or not _URI.fullmatch(value):
        raise LoginError(f"the collector's sign-in answer has no usable {name}")
    try:
        parts = urllib.parse.urlsplit(value)
        parts.port
    except ValueError:
        raise LoginError(f"the collector's sign-in answer has no usable {name}") from None
    host = parts.hostname or ""
    if (
        not host
        or not _NETLOC.fullmatch(parts.netloc)
        or not (parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK_PAGE_HOSTS))
    ):
        raise LoginError(f"the collector's sign-in answer has no usable {name}")
    return value


def _device_answer(document: object) -> DeviceAnswer:
    if not isinstance(document, dict):
        raise LoginError("the collector's sign-in answer is not a JSON object")
    device_code = document.get("device_code")
    if not isinstance(device_code, str) or not _DEVICE_CODE.fullmatch(device_code):
        raise LoginError("the collector's sign-in answer has no usable device_code")
    user_code = document.get("user_code")
    if (
        not isinstance(user_code, str)
        or len(user_code) > USER_CODE_LIMIT
        or not _USER_CODE.fullmatch(user_code)
    ):
        raise LoginError("the collector's sign-in answer has no usable user_code")
    for name in ("expires_in", "interval"):
        if not _whole_seconds(document.get(name)):
            raise LoginError(f"the collector's sign-in answer has no usable {name}")
    complete = document.get("verification_uri_complete")
    return DeviceAnswer(
        device_code=device_code,
        user_code=user_code,
        verification_uri=_approval_page(document.get("verification_uri"), "verification_uri"),
        verification_uri_complete=(
            "" if complete is None
            else _approval_page(complete, "verification_uri_complete")
        ),
        expires_in=document["expires_in"],
        interval=document["interval"],
    )


_INVITE_HINT = "If GitHub sign-in is invite-only, use the invited GitHub account"


def _sign_in_refusal(answer: _Answer) -> LoginError:
    message = f"the collector refused the sign-in: {answer.describe()}"
    if answer.status == 403:
        message += f".\n{_INVITE_HINT}"
    return LoginError(message)


def start_sign_in(collector: _Collector, machine_name: str) -> DeviceAnswer | int:
    """Send POST /auth/device. Return the status when the collector does not offer sign-in."""
    try:
        answer = collector.request("POST", "/auth/device", body={"machine_name": machine_name})
    except _Unreachable as exc:
        raise LoginError(f"could not reach the collector: {exc}") from None
    if answer.status in NO_SIGN_IN_STATUSES:
        return answer.status
    if answer.status != 200:
        raise _sign_in_refusal(answer)
    return _device_answer(answer.document)


def _key_answer(answer: _Answer) -> tuple[str, str]:
    document = answer.document
    if not isinstance(document, dict):
        raise LoginError("the collector's key answer is not a JSON object")
    key = document.get("access_token")
    if not isinstance(key, str) or not _SIGN_IN_KEY.fullmatch(key):
        raise LoginError("the collector's key answer has no usable access_token")
    if len(key) < KEY_MIN_LENGTH:
        raise LoginError(
            f"the collector's key is shorter than {KEY_MIN_LENGTH} characters, which push does not send"
        )
    token_type = document.get("token_type")
    if not isinstance(token_type, str) or token_type.lower() != "bearer":
        raise LoginError("the collector's key answer is not a Bearer key")
    key_id = document.get("key_id")
    if not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id):
        raise LoginError("the collector's key answer has no usable key_id")
    return key, key_id


def _duration(seconds: int) -> str:
    if seconds < 120:
        return f"{seconds} seconds"
    return f"{-(-seconds // 60)} minutes"


@dataclass
class Clock:
    """What polling waits with; tests give their own."""

    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic


# http.client resolves the name, connects, does the TLS handshake and sets up
# a proxy tunnel in connect, before it sends any of the request.
_CONNECTING = frozenset(
    cls.connect.__code__
    for cls in (http.client.HTTPConnection, getattr(http.client, "HTTPSConnection", None))
    if cls is not None
)


def _while_connecting(tb) -> bool:
    """Whether the traceback *tb* passes through http.client's connect."""
    while tb is not None:
        if tb.tb_frame.f_code in _CONNECTING:
            return True
        tb = tb.tb_next
    return False


@dataclass
class _Polling:
    """What wait_for_key knows of lost answers, which run_login reads when login stops."""

    # A poll since the last authorization_pending or slow_down may have spent
    # the code: it timed out or lost its connection after it was sent, or got
    # a 500, 502, 503 or 504. So the approval may have gone through, and the
    # error says so.
    lost: bool = False
    # A poll the collector may have served got no answer login could read,
    # and no access_denied came: the collector may have made a key, so login
    # says to revoke one it lists. That includes a 200, 500, 502, 503 or 504
    # over 64 KiB, and Ctrl-C while a poll is in flight, after its connection
    # opened. A pending answer does not clear this: a poll that timed out can
    # still be served after it.
    key_may_exist: bool = False


def wait_for_key(
    collector: _Collector, device: DeviceAnswer, clock: Clock, err, polling: _Polling | None = None,
) -> _Answer:
    """Poll POST /auth/token until the user acts; return the 200 answer.

    The client waits its interval before the first poll and between polls,
    and adds 5 seconds for each ``slow_down``. After a timeout, a connection
    error or a status the contract retries, it doubles the wait, or waits
    ``retry_after`` when that is longer, and says how long it waits. The next
    ``authorization_pending`` or ``slow_down`` brings back the interval. It
    stops before a wait that would end after the code expires, since no poll
    can follow that wait.

    Whether a poll may have spent the code:

    - May have spent it: a poll that timed out or lost its connection after
      it was sent, or got a 500, 502, 503 or 504. The collector can give the
      key for an approval and its answer still be lost.
    - Cannot have spent it: a poll that never reached the collector, or that
      got a 429.
    - What login says: *polling* keeps note of the first kind for run_login,
      whatever stops the wait (see _Polling), and _code_ran_out picks the
      message when the code runs out.
    """
    interval = device.interval
    deadline = clock.monotonic() + device.expires_in
    body = {"grant_type": DEVICE_GRANT, "device_code": device.device_code}
    retry = ""
    polling = polling if polling is not None else _Polling()
    wait = interval
    while True:
        if clock.monotonic() + wait > deadline:
            # A poll after the wait would come after the code expires.
            if retry:
                err.write(f"{retry}; the code expires before the next try.\n")
                err.flush()
            raise _code_ran_out(polling, _EXPIRED)
        if retry:
            err.write(f"{retry}; trying again in {round(wait)} s.\n")
            err.flush()
            retry = ""
        clock.sleep(wait)
        if clock.monotonic() > deadline:
            raise _code_ran_out(polling, _EXPIRED)
        try:
            answer = collector.request("POST", "/auth/token", body=body)
        except KeyboardInterrupt as exc:
            # Ctrl-C while a poll is in flight, after its connection opened: the
            # collector may still serve it. One that came while connecting is a
            # poll that never reached the collector, so it changes neither note.
            polling.key_may_exist = polling.key_may_exist or not _while_connecting(exc.__traceback__)
            raise
        except _AnswerTooLarge as exc:
            if exc.status == 200 or (exc.status in RETRY_STATUSES and exc.status != 429):
                # A 200 holds the key, even one too large to read, and a 500,
                # 502, 503 or 504 can come after the collector served the poll.
                polling.key_may_exist = True
            raise
        except _Unreachable as exc:
            # A poll the collector got may have been served, and its answer
            # held the key. One that never reached it changes neither note.
            polling.key_may_exist = polling.key_may_exist or exc.sent
            if not exc.retry:
                raise LoginError(f"could not reach the collector: {exc}") from None
            wait *= 2
            retry = f"Could not reach the collector ({exc})"
            polling.lost = polling.lost or exc.sent
            continue
        if answer.status == 200:
            return answer
        if answer.status in RETRY_STATUSES:
            retry_after = answer.error().get("retry_after")
            wait = max(wait * 2, retry_after if _whole_seconds(retry_after) else 0)
            retry = f"The collector answered {answer.describe()}"
            # A 429 refused the poll, so it changes neither note. The others
            # can come after the collector served it.
            polling.lost = polling.lost or answer.status != 429
            polling.key_may_exist = polling.key_may_exist or answer.status != 429
            continue
        code = answer.code()
        # Both answers are for a code still pending, so it was not spent then.
        if code == "authorization_pending":
            wait = interval
            polling.lost = False
            continue
        if code == "slow_down":
            interval += SLOW_DOWN_SECONDS
            wait = interval
            polling.lost = False
            continue
        if code == "expired_token":
            raise _code_ran_out(polling, _EXPIRED_OR_USED)
        if code == "access_denied":
            # A denied code was never approved, so no key was made for it.
            polling.key_may_exist = False
            raise LoginError("the sign-in was denied on the collector's page")
        raise _sign_in_refusal(answer)


_EXPIRED = "the code expired before it was approved; run agent-strace login again"
# The contract's expired_token is for a code that expired and for one already used.
_EXPIRED_OR_USED = "the code expired or was already used; run agent-strace login again"
_ANSWER_LOST = (
    "the sign-in may have been approved, but the collector's answer was lost, and the code "
    "cannot be used again; run agent-strace login again"
)


def _code_ran_out(polling: _Polling, message: str) -> LoginError:
    """Return the error for a code that ran out: *message*, unless an answer was lost.

    An answer lost since the last pending one may have been the approval's.
    One lost before it may still have been served since, using the code.
    """
    if polling.lost:
        return LoginError(_ANSWER_LOST)
    if polling.key_may_exist:
        return LoginError(_EXPIRED_OR_USED)
    return LoginError(message)


def check_key(collector: _Collector, key: str) -> None:
    """Send GET /sessions once with the key; raise LoginError unless it is 200."""
    try:
        answer = collector.request("GET", "/sessions", key=key, read_success=False)
    except _Unreachable as exc:
        raise LoginError(f"could not check the key: could not reach the collector: {exc}") from None
    if answer.status == 200:
        return
    if answer.status in (401, 403):
        raise _KeyRefused(f"the collector refused the key: {answer.describe()}")
    raise LoginError(f"could not check the key: {answer.describe()}")


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------


@dataclass
class Project:
    directory: str
    sessions: int
    upload: bool = True
    # The contract's upload_tier for the project's sessions, "metadata" or
    # "content". push sends only the metadata tier, so it is always None and
    # login shows none.
    upload_tier: str | None = None


def project_fallback(store: TraceStore) -> str:
    """Return the project of a session that recorded no working directory.

    That is the directory that holds the trace store.
    """
    return os.path.dirname(os.path.abspath(str(store.storage_root)))


def session_project(meta, fallback: str) -> str:
    """Return the project of a session: the working directory it recorded.

    A session that recorded none, or a relative one, belongs to *fallback*.
    login lists projects by this rule and push looks up their choices by it.
    """
    attribution = meta.attribution if isinstance(meta.attribution, dict) else {}
    directory = attribution.get("working_dir")
    if not isinstance(directory, str) or not os.path.isabs(directory):
        directory = fallback
    return os.path.normpath(directory)


def find_projects(trace_dir: str, now: float) -> list[Project]:
    """Return the projects of *trace_dir* with a session started in the last 30 days.

    A project is the directory a session recorded as its working directory.
    A session that recorded none belongs to the directory that holds the
    trace store.
    """
    try:
        store = TraceStore(trace_dir, read_only=True)
        sessions = store.list_sessions()
    except (OSError, ValueError) as exc:
        raise LoginError(f"could not read the trace store {inert(trace_dir)}: {inert(exc)}") from None
    cutoff = now - PROJECT_WINDOW_DAYS * 86400
    fallback = project_fallback(store)
    counts: dict[str, int] = {}
    for meta in sessions:
        # A session without a usable start time is listed: leaving it out
        # could hide a project from this step.
        started = usable_number(meta.started_at)
        if started is not None and started < cutoff:
            continue
        directory = session_project(meta, fallback)
        counts[directory] = counts.get(directory, 0) + 1
    return [Project(directory, count) for directory, count in sorted(counts.items())]


def _project_lines(projects: list[Project]) -> list[str]:
    width = len(str(len(projects)))
    lines = []
    for number, project in enumerate(projects, start=1):
        state = "on " if project.upload else "off"
        tier = f" [{inert(project.upload_tier)}]" if project.upload_tier else ""
        sessions = "1 session" if project.sessions == 1 else f"{project.sessions} sessions"
        lines.append(
            f"  {number:>{width}}. {state}  {inert(project.directory)}{tier} ({sessions})"
        )
    return lines


def _ask(prompt: str, out) -> str | None:
    """Read one answer from standard input; None at end of input."""
    out.write(prompt)
    out.flush()
    line = sys.stdin.readline()
    if not line or not sys.stdin.isatty():
        # A terminal echoes the user's Enter; piped input does not.
        out.write("\n")
    return line.strip() if line else None


def choose_projects(
    projects: list[Project], trace_dir: str, *, accept: bool, out, all_history: bool = False,
) -> None:
    """Show the projects and let the user turn some off, in place."""
    out.write(f"\n{CONSENT_NOTICE}\n\n")
    scope = "saved sessions" if all_history else f"sessions from the last {PROJECT_WINDOW_DAYS} days"
    if not projects:
        out.write(f"No project in {inert(trace_dir)} has {scope}.\n")
        return
    out.write(f"Projects with {scope} in {inert(trace_dir)}:\n")
    out.write("\n".join(_project_lines(projects)) + "\n")
    if accept:
        out.write("Kept the list as shown (--yes).\n")
        return
    while True:
        answer = _ask(
            "Numbers of the projects to turn off (or back on), separated by spaces; "
            "press Enter to keep the list as shown: ",
            out,
        )
        if answer is None:
            if all_history:
                raise LoginError("no answer to the projects question")
            raise LoginError("no answer to the projects question; use --yes to keep the list as shown")
        tokens = [token for token in re.split(r"[\s,]+", answer) if token]
        numbers = []
        for token in tokens:
            if not token.isdigit() or not 1 <= int(token) <= len(projects):
                numbers = None
                break
            numbers.append(int(token))
        if numbers is None:
            out.write(f"Give numbers from 1 to {len(projects)}.\n")
            continue
        for number in set(numbers):
            projects[number - 1].upload = not projects[number - 1].upload
        break
    # A store can contain several spellings of one directory. Resolve
    # conflicts before displaying the result or saving any row, so a later
    # spelling cannot silently turn an excluded project back on.
    from .push_controls import excluded

    denied = {p.directory: {"upload": False} for p in projects if not p.upload}
    for project in projects:
        if project.upload and excluded(denied, project.directory):
            project.upload = False
            out.write(f"Keeping {inert(project.directory)} off because another name for it is off.\n")
    off = [project for project in projects if not project.upload]
    if numbers:
        out.write("\n".join(_project_lines(projects)) + "\n")
    out.write(f"{len(projects) - len(off)} on, {len(off)} off.\n")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _read_key_from_stdin() -> str:
    if sys.stdin.isatty():
        raise LoginError(
            "--key-stdin reads a key piped to standard input; leave it out to type the key",
            EXIT_USAGE,
        )
    key = sys.stdin.readline().strip()
    if not key:
        raise LoginError("no key on standard input", EXIT_USAGE)
    if not _PASTED_KEY.fullmatch(key):
        raise LoginError(_pasted_key_problem(key), EXIT_USAGE)
    return key


def _pasted_key_problem(key: str) -> str:
    """Say why login does not take *key*, which _PASTED_KEY refuses."""
    if len(key) < KEY_MIN_LENGTH and _PRINTABLE_TOKEN.fullmatch(key):
        return (
            f"the key is shorter than {KEY_MIN_LENGTH} characters, which push does not send; "
            "get a longer key from the collector"
        )
    return "the key must be printable ASCII without spaces"


def _confirm_replace(existing: dict | None, path: Path, out) -> bool:
    if existing is None:
        question = f"{inert(path)} cannot be read. Replace it?"
    else:
        endpoint = _saved_key_names(existing)[0]
        where = f" for {inert(endpoint)}" if endpoint else ""
        question = f"This machine already has a key{where} in {inert(path)}. Replace it?"
    answer = _ask(f"{question} [y/N] ", out)
    return answer is not None and answer.lower() in ("y", "yes")


def _read_pasted_key(read_secret: Callable[[str], str]) -> str:
    key = read_secret("Key (not shown): ").strip()
    if not key:
        raise LoginError("no key given")
    if not _PASTED_KEY.fullmatch(key):
        raise LoginError(_pasted_key_problem(key))
    return key


def run_login(
    args: argparse.Namespace, *, clock: Clock | None = None,
    read_secret: Callable[[str], str] = getpass.getpass,
) -> int:
    """Run ``agent-strace login``. Tests pass their own *clock* and *read_secret*."""
    if getattr(args, "status", False):
        return run_login_status(args)
    from . import push_controls

    out, err = sys.stdout, sys.stderr
    yes = bool(getattr(args, "yes", False))
    # What to say about a key the collector made for this sign-in, when
    # login stops without saving it.
    unsaved = ""
    # What login writes to push.json, once it starts the write.
    written: dict | None = None
    try:
        endpoint = getattr(args, "endpoint", None) or ""
        if not endpoint.strip():
            raise LoginError(
                "--endpoint URL is required. No sign-in was attempted.\n"
                "Copy the sign-in command from your dashboard or ask your collector administrator.\n"
                "  agent-strace login --endpoint COLLECTOR_URL\n"
                f"{_INVITE_HINT}",
                EXIT_USAGE,
            )
        try:
            endpoint = validate_collector_endpoint(
                endpoint, allow_insecure_http=getattr(args, "allow_insecure_http", False),
            )
        except ValueError as exc:
            raise LoginError(f"--endpoint: {exc}", EXIT_USAGE) from None
        # The limit is on the URL as login saves it, without a trailing "/".
        if len(endpoint) > ENDPOINT_LIMIT:
            raise LoginError(f"--endpoint must be at most {ENDPOINT_LIMIT} characters", EXIT_USAGE)
        machine_name = getattr(args, "machine_name", None)
        if machine_name is None:
            machine_name = default_machine_name()
        elif not valid_machine_name(machine_name):
            raise LoginError(f"--machine-name must be {MACHINE_NAME_RULE}", EXIT_USAGE)
        key = _read_key_from_stdin() if getattr(args, "key_stdin", False) else ""
        trace_dir = str(getattr(args, "trace_dir", None) or default_trace_dir())
        projects = find_projects(trace_dir, time.time())

        path = push_file()
        with _locked(path, "agent-strace login"):
            try:
                existing = read_push_file(path)
                replace = _has_key(existing)
            except _UnreadablePushFile:
                existing, replace = None, True
            if replace and not yes and not _confirm_replace(existing, path, out):
                out.write("Kept the saved key. Nothing changed.\n")
                return 1

            collector = _Collector(endpoint)
            key_id = ""
            if not key:
                # The name goes to the collector, so show it before it is sent.
                out.write(f"This machine signs in as {machine_name}; --machine-name sets another name.\n")
                out.flush()
                device = start_sign_in(collector, machine_name)
                if isinstance(device, int):
                    out.write(_no_sign_in(endpoint, device))
                    out.flush()
                    key = _read_pasted_key(read_secret)
                else:
                    _show_sign_in(device, endpoint, machine_name, out)
                    polling = _Polling()
                    try:
                        answer = wait_for_key(collector, device, clock or Clock(), err, polling)
                    finally:
                        # Whatever stops login now, a lost answer may have held a key.
                        if polling.key_may_exist:
                            unsaved = _MAYBE_KEY
                    unsaved = _MAYBE_KEY
                    key, key_id = _key_answer(answer)
                    unsaved = _UNSAVED_KEY
                    out.write("Approved.\n")
            try:
                check_key(collector, key)
            except _KeyRefused:
                if unsaved:
                    unsaved = _REFUSED_KEY
                raise
            out.write("The collector accepted the key.\n")

            saved = _saved_projects(existing)
            for project in projects:
                if push_controls.excluded(saved, project.directory):
                    project.upload = False
            choose_projects(projects, trace_dir, accept=yes, out=out)
            for project in projects:
                push_controls.set_project(saved, project.directory, project.upload)

            data = {
                "version": PUSH_FILE_VERSION,
                "endpoint": endpoint,
                "key": key,
                **({"key_id": key_id} if key_id else {}),
                "machine_name": machine_name,
                "saved_at": int(time.time()),
                "projects": saved,
            }
            if not yes and not getattr(args, "key_stdin", False):
                push_controls.offer(data, out)
            written = data
            _write_push_file(path, data)
        out.write(f"Saved this machine's key for {inert(endpoint)} in {inert(path)}.\n")
        if "auto_push" in data:
            out.write(push_controls.AUTO_ON + "\n")
        else:
            out.write(
                "Automatic uploads are off. Run agent-strace push on --all "
                "to enable them without signing in again.\n"
            )
        if not projects:
            out.write("To review older recordings or other projects, run agent-strace push --discover DIR.\n")
        return 0
    except KeyboardInterrupt:
        out.write("\n")
        if written is not None and _file_holds(path, written):
            # Ctrl-C came after the rename: the key and the choices are saved.
            err.write(f"Stopped after the key was saved in {inert(path)}.\n")
            return 0
        err.write("Stopped. Nothing was saved.\n")
        err.write(unsaved)
        return EXIT_INTERRUPTED
    except (EOFError, LoginError) as exc:
        if isinstance(exc, EOFError):
            # End of input at the key prompt, which has no line break yet.
            err.write("\n")
            exc = LoginError("no key given")
        err.write(f"Error: {exc}.\n")
        if exc.code != EXIT_USAGE:
            err.write("Nothing was saved.\n")
        err.write(unsaved)
        return exc.code


# The collector answered the sign-in with 200, but not with a key login can use.
_MAYBE_KEY = "The collector may have made a key for this sign-in; if it lists one, revoke it there.\n"
# The key check got 401 or 403.
_REFUSED_KEY = "The collector refused the key it made for this sign-in; if it still lists it, revoke it there.\n"
_UNSAVED_KEY = "The collector made a key for this sign-in; it works there until it is revoked.\n"


def _file_holds(path: Path, data: dict) -> bool:
    """Tell whether push.json holds *data*, so a stopped write got to the rename."""
    try:
        return read_push_file(path) == data
    except (LoginError, _UnreadablePushFile):
        return False


def _no_sign_in(endpoint: str, status: int) -> str:
    """Say that the collector has no sign-in, and ask for a key.

    401 means the collector needs a key. A 404, 405 or 501 does not say:
    ``agent-strace server`` without a key answers 404 and accepts any key.
    """
    if status == 401:
        return (
            f"{inert(endpoint)} does not offer sign-in. Give a key it accepts, "
            "such as one from agent-strace server keygen.\n"
        )
    return (
        f"{inert(endpoint)} does not offer sign-in (HTTP {status}). If it needs a key, "
        "give one it accepts, such as one from agent-strace server keygen.\n"
    )


def _show_sign_in(device: DeviceAnswer, endpoint: str, machine_name: str, out) -> None:
    out.write(f"Sign in to {inert(endpoint)} for the machine {machine_name}:\n\n")
    out.write(f"  1. Open {device.verification_uri}\n")
    out.write(f"  2. Enter the code {device.user_code}\n")
    if device.verification_uri_complete:
        out.write(f"\n  Or open {device.verification_uri_complete}\n")
    out.write(
        f"\nWaiting for approval. The code expires in {_duration(device.expires_in)}. "
        "Press Ctrl-C to stop.\n"
    )
    out.flush()


def run_logout(args: argparse.Namespace) -> int:
    """Run ``agent-strace logout``."""
    out, err = sys.stdout, sys.stderr
    path = push_file()
    not_logged_in = _NOT_LOGGED_IN
    try:
        # Path.exists raises PermissionError on Python 3.10 and returns False
        # on later ones; lstat tells "no file" from "cannot look" on each.
        try:
            os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            out.write(not_logged_in)
            return 0
        except OSError as exc:
            raise LoginError(f"could not read {inert(path)}: {inert(exc)}") from None
        with _locked(path, "agent-strace logout"):
            try:
                data = read_push_file(path)
                # A key login cannot use goes too, so it does not stay in
                # the file. login never saves one, so nothing issued it.
                holds_key = _has_key_field(data)
                unusable = holds_key and not _has_key(data)
            except _UnreadablePushFile:
                # It may hold a key, and nothing can read the rest.
                data, holds_key, unusable = {}, True, False
            if not holds_key:
                out.write(not_logged_in)
                return 0
            endpoint, key_id = _saved_key_names(data)
            projects = _saved_projects(data)
            if projects:
                _write_push_file(path, {"version": PUSH_FILE_VERSION, "projects": projects})
            else:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise LoginError(f"could not remove {inert(path)}: {inert(exc)}") from None
    except LoginError as exc:
        err.write(f"Error: {exc}.\n")
        return exc.code
    if unusable:
        out.write(f"Logged out: removed an unusable key from {inert(path)}.\n")
    else:
        where = f" for {inert(endpoint)}" if endpoint else ""
        out.write(f"Logged out: removed this machine's key{where} from {inert(path)}.\n")
    if projects:
        out.write("The project choices are kept.\n")
    if unusable:
        out.write("It was not a usable key, so there is nothing to revoke.\n")
        return 0
    # The key_id finds the key in the collector's list of keys.
    named = f"the key {key_id}" if key_id else "the key"
    out.write(f"The collector accepts {named} until it is revoked there.\n")
    return 0


def run_login_status(args: argparse.Namespace) -> int:
    """Run ``agent-strace login --status``.

    Says whether push.json holds a key, and for which collector and key_id,
    without the key. It only reads: no lock, no request, nothing created.
    """
    out, err = sys.stdout, sys.stderr
    path = push_file()
    try:
        given = [
            flag for flag, used in (
                ("--endpoint", getattr(args, "endpoint", None) is not None),
                ("--machine-name", getattr(args, "machine_name", None) is not None),
                ("--key-stdin", bool(getattr(args, "key_stdin", False))),
                ("--yes", bool(getattr(args, "yes", False))),
                ("--allow-insecure-http", bool(getattr(args, "allow_insecure_http", False))),
            )
            if used
        ]
        if given:
            raise LoginError(f"--status cannot be used with {', '.join(given)}", EXIT_USAGE)
        try:
            # lstat, as in logout, tells "no file" from "cannot look".
            if stat.S_ISLNK(os.lstat(path.parent).st_mode):
                raise LoginError(f"refusing to read a symlinked {inert(path.parent)}")
            os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            out.write(_NOT_LOGGED_IN)
            return 0
        except OSError as exc:
            raise LoginError(f"could not read {inert(path)}: {inert(exc)}") from None
        try:
            data = read_push_file(path)
        except _UnreadablePushFile:
            raise LoginError(f"{inert(path)} cannot be read") from None
    except LoginError as exc:
        err.write(f"Error: {exc}.\n")
        return exc.code
    if not _has_key(data):
        if _has_key_field(data):
            out.write(
                f"Not logged in: the key in {inert(path)} is not usable.\n"
                "Run agent-strace logout to remove it.\n"
            )
        else:
            out.write(_NOT_LOGGED_IN)
        return 0
    endpoint, key_id = _saved_key_names(data)
    named = f"the key {key_id}" if key_id else "a key"
    where = f" for {inert(endpoint)}" if endpoint else ""
    out.write(f"Logged in: this machine has {named}{where} in {inert(path)}.\n")
    if "auto_push" in data:
        from . import push_controls

        if push_controls.auto_config(data):
            out.write(push_controls.AUTO_ON + "\n")
    if len(data["key"]) < KEY_MIN_LENGTH:
        # An older login saved any key; push does not send this one.
        out.write(
            f"The key is shorter than {KEY_MIN_LENGTH} characters, which push does not send; "
            "get a longer key from the collector, then run agent-strace login again.\n"
        )
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    return run_login(args)


def cmd_logout(args: argparse.Namespace) -> int:
    return run_logout(args)
