"""Run the collector contract fixtures against ``agent-strace server``.

The fixtures in examples/collector-contract/v1/ are the language-neutral
contract (docs/collector-contract.md). Each one runs against a fresh server
started through the CLI with an auth key. A fixture marked ``pending``
describes behavior the server does not have yet; it is skipped with its
reason until the server implements it.

agent-strace server does not offer sign-in, so the fixtures that require
``device-sign-in`` also run against ``_FakeSignInReceiver``, a small
receiver in this file whose clock moves only when a fixture waits. The
fixtures with ``may_refuse`` also run against ``_FakeStoreReceiver``, once
refusing what they send and once storing it, since either passes.
"""

from __future__ import annotations

import dataclasses
import http.client
import io
import json
import os
import re
import secrets
import tempfile
import threading
import time
import unicodedata
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

from agent_trace.cli import build_parser
from agent_trace.models import SessionMeta, TraceEvent
from agent_trace.server import (
    CONTRACT_HEADER,
    CONTRACT_VERSION,
    ERROR_CODES,
    REFUSAL_CODES,
    REFUSED_LIMIT,
    REQUEST_ID_HEADER,
    SESSION_UNREADABLE,
    _no_line_breaks,
    cmd_server,
    contract_version_from,
    new_request_id,
    request_id_from,
)

try:
    import _no_telemetry  # noqa: F401
except ImportError:
    from tests import _no_telemetry  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "examples" / "collector-contract" / "v1"
MANIFEST = json.loads((FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8"))
CONTRACT_DOC = ROOT / "docs" / "collector-contract.md"
CREDENTIAL = "ast_" + "c0" * 16
# The manifest's optional capabilities that agent-strace server has.
SERVER_CAPABILITIES = frozenset({"echo-request-id"})
# The capabilities of _FakeSignInReceiver.
SIGN_IN_CAPABILITIES = frozenset({"echo-request-id", "device-sign-in"})
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

_FIXTURE_KEYS = {"name", "summary", "requires", "pending", "may_refuse", "steps"}
_STEP_KEYS = {"request", "response"}
_OUTCOME_STEP_KEYS = {"request", "outcomes"}
# What a receiver may do with a body or line that a may_refuse fixture sends.
_OUTCOMES = ("stored", "refused")
_OUTCOME_KEYS = {"response", "then"}
_USER_ACTIONS = {"approve", "deny"}
_WAITS = {"interval", "expires_in"}
_REQUEST_KEYS = {"method", "path", "headers", "json", "ndjson", "text"}
_RESPONSE_KEYS = {"status", "status_only", "headers", "json", "ndjson", "save"}
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
_BUILT_IN_NAMES = {"credential", "fixture", "step"}
_BODY_KEYS = ("json", "ndjson", "text")
_METHODS = {"GET", "POST", "DELETE"}
_TYPES = {
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
}
_ENVELOPE_KEYS = {"code", "message", "request_id", "retry_after"}
_REFUSED_KEYS = {"line", "seq", "code"}
_MAX_SEQ = 2**53 - 1
_ABSENT = {"$absent": True}


def load_fixtures() -> list[dict]:
    """Return the fixtures in manifest order."""
    return [
        json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))
        for name in MANIFEST["fixtures"]
    ]


def match(expected, actual, where: str = "$") -> list[str]:
    """Return how *actual* differs from the fixture value *expected*.

    An object in the fixture must be a subset of the actual object, except
    a matcher object with "$type" (and an optional "$pattern" searched in a
    string, with $ read as in ECMAScript and RE2), and a key whose value is
    {"$absent": true}, which the actual object must not have. An array must
    have the same length, matched item by item. Other values must be equal;
    numbers compare by value.
    """
    if isinstance(expected, dict) and "$type" in expected:
        problems = []
        if not _TYPES[expected["$type"]](actual):
            return [f"{where}: expected a {expected['$type']}, got {actual!r}"]
        pattern = expected.get("$pattern")
        if pattern is not None and not re.search(end_only(pattern), actual):
            problems.append(f"{where}: {actual!r} does not match {pattern}")
        return problems
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return [f"{where}: expected an object, got {actual!r}"]
        problems = []
        for key, value in expected.items():
            if value == _ABSENT:
                if key in actual:
                    problems.append(f"{where}.{key}: expected no such key, got {actual[key]!r}")
            elif key not in actual:
                problems.append(f"{where}.{key}: missing")
            else:
                problems.extend(match(value, actual[key], f"{where}.{key}"))
        return problems
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return [f"{where}: expected {len(expected)} items, got {actual!r}"]
        problems = []
        for index, (item, got) in enumerate(zip(expected, actual)):
            problems.extend(match(item, got, f"{where}[{index}]"))
        return problems
    if isinstance(expected, bool) or isinstance(actual, bool):
        same = type(expected) is type(actual) and expected == actual
    elif isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        same = expected == actual
    else:
        same = type(expected) is type(actual) and expected == actual
    return [] if same else [f"{where}: expected {expected!r}, got {actual!r}"]


def end_only(pattern: str) -> str:
    """Return *pattern* with each $ anchor written as \\Z.

    In ECMAScript and RE2, $ matches only at the end of the text. Python's $
    also matches before a final line break, so "^abc$" would match "abc\\n"
    here and nowhere else. An escaped \\$ and a $ in a character class stay
    as they are.
    """
    out = []
    escaped = in_class = False
    for char in pattern:
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
        elif char == "$":
            char = "\\Z"
        out.append(char)
    return "".join(out)


def fill(text: str, names: dict) -> str:
    """Replace each {name} in *text* with its value from *names*.

    A {name} that *names* lacks is an error in the fixture or the manifest,
    so it raises instead of being sent as it is.
    """
    def value(m: re.Match) -> str:
        if m.group(1) not in names:
            raise ValueError(f"no value for {{{m.group(1)}}} in {text!r}")
        return str(names[m.group(1)])

    return _PLACEHOLDER.sub(value, text)


def fill_json(value, names: dict):
    """Return the JSON *value* with fill() applied to every string in it."""
    if isinstance(value, str):
        return fill(value, names)
    if isinstance(value, list):
        return [fill_json(item, names) for item in value]
    if isinstance(value, dict):
        return {key: fill_json(item, names) for key, item in value.items()}
    return value


def request_headers(
    fixture: str, step: int | str, overrides: dict, saved: dict | None = None
) -> list[tuple[str, str]]:
    """Return the header lines one step sends: the manifest's, then the step's.

    A step value of null leaves that header out, and a list sends one line
    for each item. {credential}, {fixture}, {step} and the names of values
    saved by earlier steps are replaced. A step in an outcome's ``then`` is
    numbered like "2.1".
    """
    names = {"credential": CREDENTIAL, "fixture": fixture, "step": step, **(saved or {})}
    merged = {name.lower(): (name, value) for name, value in MANIFEST["request_headers"].items()}
    for name, value in overrides.items():
        merged[name.lower()] = (name, value)
    lines = []
    for name, value in merged.values():
        for item in value if isinstance(value, list) else [value]:
            if item is not None:
                lines.append((name, fill(item, names)))
    return lines


def send(port: int, method: str, path: str, headers: list[tuple[str, str]], body):
    """Send one request with exactly these header lines; return (response, body).

    Content-Length is added for the body, 0 for a POST without one, unless
    the step sets Content-Length or Transfer-Encoding itself.
    """
    names = {name.lower() for name, _ in headers}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.putrequest(
            method, path,
            skip_host="host" in names, skip_accept_encoding="accept-encoding" in names,
        )
        for name, value in headers:
            conn.putheader(name, value)
        if not names & {"content-length", "transfer-encoding"}:
            if body is not None:
                conn.putheader("Content-Length", str(len(body)))
            elif method == "POST":
                conn.putheader("Content-Length", "0")
        conn.endheaders(body)
        response = conn.getresponse()
        return response, response.read()
    finally:
        conn.close()


def request_body(request: dict, saved: dict | None = None) -> bytes | None:
    if "json" in request:
        value = fill_json(request["json"], saved or {})
        return json.dumps(value, separators=(",", ":")).encode("utf-8")
    if "ndjson" in request:
        return "".join(
            json.dumps(line, separators=(",", ":")) + "\n" for line in request["ndjson"]
        ).encode("utf-8")
    if "text" in request:
        return request["text"].encode("utf-8")
    return None


def media_type(response: http.client.HTTPResponse) -> str:
    return (response.getheader("Content-Type") or "").split(";")[0].strip().lower()


def start_server(test: unittest.TestCase, auth_key: str | None = CREDENTIAL) -> int:
    """Start ``agent-strace server`` with *auth_key*, if any, and return its port."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    argv = ["server", "--port", "0", "--host", "127.0.0.1", "--storage", tmp.name]
    if auth_key is not None:
        argv += ["--auth-key", auth_key]
    args = build_parser().parse_args(argv)
    servers = []
    started = threading.Event()

    class RecordingServer(HTTPServer):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            servers.append(self)
            started.set()

    for patcher in (
        mock.patch("agent_trace.server.HTTPServer", RecordingServer),
        mock.patch.dict(os.environ),
        mock.patch("sys.stderr", io.StringIO()),
    ):
        patcher.start()
        test.addCleanup(patcher.stop)
    for name in ("AGENT_STRACE_AUTH_KEY", "AGENT_STRACE_TENANT_ID", "AGENT_STRACE_STORAGE"):
        os.environ.pop(name, None)
    thread = threading.Thread(target=cmd_server, args=(args,), daemon=True)
    thread.start()
    test.assertTrue(started.wait(5), "agent-strace server did not start")
    server = servers[0]
    test.addCleanup(thread.join, 5)
    test.addCleanup(server.shutdown)
    return server.server_address[1]


class FixtureState:
    """What one fixture keeps between steps.

    ``saved`` holds the fields that a response's ``save`` named, and
    ``slow_downs`` counts the slow_down answers, which each add 5 seconds to
    the client's interval.
    """

    def __init__(self) -> None:
        self.saved: dict = {}
        self.slow_downs = 0

    def wait_seconds(self, wait: str) -> int:
        if wait == "interval":
            return self.saved["interval"] + 5 * self.slow_downs
        return self.saved["expires_in"]


class ReceiverUnderTest:
    """A running receiver: its port, and how the user and the clock act on it.

    A real receiver waits by sleeping. It has no hook for the user, so a
    fixture with a ``user`` step needs a receiver that overrides ``user``.
    """

    def __init__(self, port: int) -> None:
        self.port = port

    def user(self, action: str, user_code: str) -> None:
        raise AssertionError(f"this receiver has no hook to {action} a user code")

    def wait(self, seconds: int) -> None:
        time.sleep(seconds)


class _FixtureRunner:
    """Runs fixtures; mixed into a TestCase."""

    maxDiff = None

    def run_fixture(
        self, fixture: dict, capabilities=SERVER_CAPABILITIES, start=None
    ) -> list[str]:
        """Run *fixture* against a receiver from *start*, by default agent-strace server.

        Returns the outcome the receiver took at each step with outcomes, in
        order: "stored" or "refused".
        """
        missing = sorted(set(fixture.get("requires", [])) - set(capabilities))
        if missing:
            self.skipTest(f"needs {', '.join(missing)}, which this receiver does not have")
        if fixture.get("pending"):
            self.skipTest(f"pending: {fixture['pending']}")
        receiver = start(self) if start is not None else ReceiverUnderTest(start_server(self))
        state = FixtureState()
        taken = []
        for number, step in enumerate(fixture["steps"], start=1):
            with self.subTest(step=number):
                if "user" in step:
                    receiver.user(step["user"], state.saved["user_code"])
                elif "wait" in step:
                    receiver.wait(state.wait_seconds(step["wait"]))
                elif "outcomes" in step:
                    taken.append(self.run_outcome_step(
                        fixture["name"], number, step, receiver.port, capabilities, state
                    ))
                else:
                    self.run_step(
                        fixture["name"], number, step, receiver.port, capabilities, state
                    )
        return taken

    def run_step(
        self, name: str, number: int | str, step: dict, port: int,
        capabilities=SERVER_CAPABILITIES, state: FixtureState | None = None,
    ) -> None:
        if state is None:
            state = FixtureState()
        request = step["request"]
        response, body, headers = self.send_request(name, number, request, port, state)
        self.check_response(request, step["response"], response, body, headers, capabilities, state)

    def run_outcome_step(
        self, name: str, number: int, step: dict, port: int,
        capabilities=SERVER_CAPABILITIES, state: FixtureState | None = None,
    ) -> str:
        """Send a step with outcomes, check the outcome its status names, and return that name.

        The receiver may store or refuse what the request sends. The two
        outcomes have different statuses, so the response's status says
        which one it took. That outcome's ``then`` steps check what it left.
        """
        if state is None:
            state = FixtureState()
        request = step["request"]
        response, body, headers = self.send_request(name, number, request, port, state)
        taken = [
            outcome for outcome in _OUTCOMES
            if step["outcomes"][outcome]["response"]["status"] == response.status
        ]
        self.assertTrue(
            taken,
            f"{request['method']} {request['path']}: status {response.status} is neither "
            f"the stored nor the refused answer: {body[:500]!r}",
        )
        outcome = step["outcomes"][taken[0]]
        self.check_response(
            request, outcome["response"], response, body, headers, capabilities, state
        )
        for then_number, then_step in enumerate(outcome["then"], start=1):
            self.run_step(
                name, f"{number}.{then_number}", then_step, port, capabilities, state
            )
        return taken[0]

    def send_request(
        self, name: str, number: int | str, request: dict, port: int, state: FixtureState
    ) -> tuple[http.client.HTTPResponse, bytes, list[tuple[str, str]]]:
        """Send one step's request; return the response, its body and the headers sent."""
        headers = request_headers(name, number, request.get("headers", {}), state.saved)
        response, body = send(
            port, request["method"], request["path"], headers,
            request_body(request, state.saved),
        )
        return response, body, headers

    def check_response(
        self, request: dict, expected: dict, response: http.client.HTTPResponse,
        body: bytes, headers: list[tuple[str, str]], capabilities, state: FixtureState,
    ) -> None:
        """Check *response* to *request* against the fixture's *expected* response."""
        label = f"{request['method']} {request['path']}"
        self.assertEqual(response.status, expected["status"], f"{label}: {body[:500]!r}")
        if expected.get("status_only"):
            # An HTTP stack may refuse the framing before the receiver sees
            # the request, so the status is all a client can rely on.
            return

        # Rules for every response: a request ID, the contract version and,
        # for a receiver that echoes request IDs, the client's usable one.
        ids = response.headers.get_all(REQUEST_ID_HEADER) or []
        self.assertEqual(len(ids), 1, f"{label}: one {REQUEST_ID_HEADER} header")
        self.assertRegex(ids[0], end_only(MANIFEST["request_id_pattern"]))
        sent_ids = [v for k, v in headers if k.lower() == REQUEST_ID_HEADER.lower()]
        if (
            "echo-request-id" in capabilities
            and len(sent_ids) == 1
            and re.search(end_only(MANIFEST["request_id_pattern"]), sent_ids[0])
        ):
            self.assertEqual(ids[0], sent_ids[0], f"{label}: echoes the request ID")
        self.assertEqual(response.getheader(CONTRACT_HEADER), str(MANIFEST["version"]))

        for header, value in expected.get("headers", {}).items():
            values = response.headers.get_all(header) or []
            self.assertEqual(len(values), 1, f"{label}: one {header} header")
            self.assertEqual(match(value, values[0], header), [], label)

        if "ndjson" in expected:
            self.assertEqual(media_type(response), "application/x-ndjson", label)
            lines = [
                json.loads(line)
                for line in body.decode("utf-8").split("\n")
                if line.strip()
            ]
            self.assertEqual(match(expected["ndjson"], lines), [], label)
            return
        if expected["status"] >= 400:
            if self.check_error(label, response, body)["code"] == "slow_down":
                state.slow_downs += 1
        if "json" in expected:
            self.assertEqual(media_type(response), "application/json", label)
            document = json.loads(body)
            self.assertEqual(match(expected["json"], document), [], label)
            for field in expected.get("save", []):
                state.saved[field] = document[field]
        if (
            request["method"] == "POST"
            and request["path"].rstrip("/") == "/events"
            and response.status in (200, 202)
        ):
            self.check_refused(label, json.loads(body))

    def check_refused(self, label: str, answer) -> None:
        """A POST /events answer lists its refused lines as the contract says."""
        self.assertIsInstance(answer, dict, label)
        errors = answer.get("errors")
        self.assertTrue(_TYPES["integer"](errors), f"{label}: errors is {errors!r}")
        if "refused" not in answer:
            self.assertEqual(errors, 0, f"{label}: refused lists the refused lines")
            return
        self.assertGreater(errors, 0, f"{label}: refused is left out when no line was refused")
        refused = answer["refused"]
        self.assertIsInstance(refused, list, label)
        self.assertEqual(len(refused), min(errors, MANIFEST["refused_limit"]), label)
        previous = 0
        for entry in refused:
            self.assertIsInstance(entry, dict, label)
            self.assertLessEqual(set(entry), _REFUSED_KEYS, label)
            line = entry.get("line")
            self.assertTrue(
                _TYPES["integer"](line) and line > previous,
                f"{label}: line {line!r} after line {previous}",
            )
            previous = line
            self.assertIn(entry.get("code"), MANIFEST["refusal_codes"], label)
            if "seq" in entry:
                seq = entry["seq"]
                self.assertTrue(_TYPES["integer"](seq) and 1 <= seq <= _MAX_SEQ, label)

    def check_error(self, label: str, response, body: bytes) -> dict:
        """Check that an error is the envelope, with a listed code for its status.

        Returns the envelope's ``error`` object.
        """
        self.assertEqual(media_type(response), "application/json", label)
        document = json.loads(body)
        self.assertEqual(set(document), {"error"}, label)
        error = document["error"]
        self.assertIsInstance(error, dict, label)
        self.assertLessEqual(set(error), _ENVELOPE_KEYS, label)
        self.assertIn(error.get("code"), MANIFEST["error_codes"], label)
        self.assertEqual(MANIFEST["error_codes"][error["code"]], response.status, label)
        self.assertEqual(error.get("request_id"), response.getheader(REQUEST_ID_HEADER), label)
        if "message" in error:
            self.assertIsInstance(error["message"], str, label)
        if "retry_after" in error:
            self.assertTrue(_TYPES["integer"](error["retry_after"]), label)
            self.assertGreaterEqual(error["retry_after"], 0, label)
        return error


class CollectorContractTest(_FixtureRunner, unittest.TestCase):
    """One test per fixture against agent-strace server, added below."""


class SignInContractTest(_FixtureRunner, unittest.TestCase):
    """One test per device-sign-in fixture against _FakeSignInReceiver, added below."""

    def run_sign_in_fixture(self, fixture: dict, quirk: str | None = None) -> None:
        self.run_fixture(
            fixture,
            capabilities=SIGN_IN_CAPABILITIES,
            start=lambda test: _FakeSignInReceiver.start(test, quirk),
        )


# ---------------------------------------------------------------------------
# A receiver with sign-in
# ---------------------------------------------------------------------------

_MACHINE_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
# RFC 8628, section 6.1: 20 consonants, 8 of them give about 34 bits.
_USER_CODE_LETTERS = "BCDFGHJKLMNPQRSTVWXZ"


class _FakeSignInReceiver(ReceiverUnderTest):
    """A receiver that offers sign-in, for the device-sign-in fixtures.

    It serves POST /auth/device, POST /auth/token and GET /sessions, which
    answers [] to CREDENTIAL and to every key that sign-in gave. Its clock
    moves only when a fixture waits. *quirk* names one way it differs from
    that plain receiver: a broken rule that a fixture must catch, or an
    allowed variation that every fixture must accept.
    """

    INTERVAL = 5
    EXPIRES_IN = 900

    def __init__(self, port: int, quirk: str | None) -> None:
        super().__init__(port)
        self.quirk = quirk
        self.now = 0
        self.lock = threading.Lock()
        self.codes: dict[str, dict] = {}
        self.keys = {CREDENTIAL}

    @classmethod
    def start(cls, test: unittest.TestCase, quirk: str | None = None) -> _FakeSignInReceiver:
        handler = type("Handler", (_FakeSignInHandler,), {})
        server = HTTPServer(("127.0.0.1", 0), handler)
        receiver = cls(server.server_address[1], quirk)
        handler.receiver = receiver
        # A short poll interval keeps shutdown() from adding half a second
        # to each of the many short runs.
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        ).start()
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        return receiver

    def user(self, action: str, user_code: str) -> None:
        with self.lock:
            for record in self.codes.values():
                if (
                    record["user_code"] == user_code
                    and record["state"] == "pending"
                    and self.now < record["expires_at"]
                ):
                    record["state"] = "approved" if action == "approve" else "denied"
                    return
        raise AssertionError(f"no pending user code {user_code!r} to {action}")

    def wait(self, seconds: int) -> None:
        with self.lock:
            self.now += seconds

    def new_device(self, machine_name: str) -> dict:
        letters = "".join(secrets.choice(_USER_CODE_LETTERS) for _ in range(8))
        user_code = f"{letters[:4]}-{letters[4:]}"
        device_code = secrets.token_urlsafe(32)
        with self.lock:
            self.codes[device_code] = {
                "machine_name": machine_name,
                "user_code": user_code,
                "state": "pending",
                "expires_at": self.now + self.EXPIRES_IN,
                "last_poll": self.now,
                "interval": self.INTERVAL,
            }
        uri = _VERIFICATION_URIS.get(self.quirk, "https://receiver.example/device")
        return {
            "device_code": device_code,
            "user_code": user_code,
            "verification_uri": uri,
            "verification_uri_complete": f"{uri}?user_code={user_code}",
            "expires_in": self.EXPIRES_IN,
            "interval": self.INTERVAL,
        }

    def poll(self, device_code: str) -> str:
        """Return the outcome of one poll: "key" or an error code."""
        with self.lock:
            record = self.codes.get(device_code)
            if (
                self.quirk == "approved-never-expires"
                and record is not None
                and record["state"] == "approved"
            ):
                record["state"] = "spent"
                return "key"
            if (
                record is None
                or record["state"] == "spent"
                or (self.now >= record["expires_at"] and self.quirk != "no-expiry")
            ):
                return "expired_token"
            too_soon = self.now - record["last_poll"] < record["interval"]
            if too_soon and self.quirk == "slow-down-first":
                return "slow_down"
            if record["state"] == "denied":
                if self.quirk != "denial-repeats":
                    record["state"] = "spent"
                return "access_denied"
            if record["state"] == "approved":
                if self.quirk != "reusable-code":
                    record["state"] = "spent"
                return "key"
            # Only a pending code is slowed down.
            record["last_poll"] = self.now
            if too_soon and self.quirk != "no-slow-down":
                record["interval"] += 10 if self.quirk == "slow-down-by-10" else 5
                return "slow_down"
            return "authorization_pending"

    def touch(self, body) -> None:
        """Reset the poll clock of the code a bad request names, if any."""
        code = body.get("device_code") if isinstance(body, dict) else None
        with self.lock:
            if isinstance(code, str) and code in self.codes:
                self.codes[code]["last_poll"] = self.now

    def new_key(self) -> dict:
        prefix = "pvd_" if self.quirk == "provider-token" else "ast_"
        key = prefix + secrets.token_hex(16)
        with self.lock:
            self.keys.add(key)
        key_id = "key-" + secrets.token_hex(4)
        if self.quirk == "key-id-line-break":
            # Python's $ matches before this; the fixture's pattern must not.
            key_id += "\n"
        return {"access_token": key, "token_type": "Bearer", "key_id": key_id}


# The verification_uri for a quirk. http is allowed on loopback only.
_VERIFICATION_URIS = {
    "http-public-uri": "http://receiver.example/device",
    "http-loopback-lookalike": "http://localhost.receiver.example/device",
    "http-userinfo-lookalike": "http://localhost:8080@receiver.example/device",
    "http-on-localhost": "http://localhost:8080/device",
    "http-on-127": "http://127.0.0.1/device",
    "http-on-ipv6-loopback": "http://[::1]:8080/device",
}

_POLL_MESSAGES = {
    "authorization_pending": "the user has not approved the code yet",
    "slow_down": "polled too soon; add 5 seconds to the interval",
    "expired_token": "the code expired or was used; sign in again",
    "access_denied": "the user denied the sign-in",
}


class _FakeSignInHandler(BaseHTTPRequestHandler):
    receiver: _FakeSignInReceiver

    def log_message(self, fmt, *args):  # noqa: ANN001
        pass

    def answer(self, status: int, data, headers: tuple = ()) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header(REQUEST_ID_HEADER, self.request_id)
        self.send_header(CONTRACT_HEADER, str(CONTRACT_VERSION))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def fail(self, status: int, code: str, message: str) -> None:
        names_contract = contract_version_from(self.headers.get_all(CONTRACT_HEADER) or [])
        if self.receiver.quirk == "old-error-body" and not names_contract:
            self.answer(status, {"error": message})
            return
        self.answer(
            status,
            {"error": {"code": code, "message": message, "request_id": self.request_id}},
        )

    def start_request(self) -> str:
        self.request_id = (
            _no_line_breaks(request_id_from(self.headers.get_all(REQUEST_ID_HEADER) or []))
            or new_request_id()
        )
        return urlparse(self.path).path.rstrip("/")

    def do_GET(self):
        path = self.start_request()
        if path != "/sessions":
            self.fail(404, "not_found", "not found")
            return
        scheme, _, key = self.headers.get("Authorization", "").partition(" ")
        if scheme != "Bearer" or key not in self.receiver.keys:
            self.fail(401, "unauthorized", "a key is required")
            return
        self.answer(200, [])

    def do_POST(self):
        path = self.start_request()
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if path == "/auth/device":
            self.device(body)
        elif path == "/auth/token":
            if self.receiver.quirk == "accept-form" and body is None:
                body = {name: values[0] for name, values in parse_qs(raw.decode()).items()}
            self.token(body)
        else:
            self.fail(404, "not_found", "not found")

    def device(self, body) -> None:
        name = body.get("machine_name") if isinstance(body, dict) else None
        if self.receiver.quirk == "dollar-machine-name":
            # $ also matches before a final line break, so "laptop\n" passes.
            valid = isinstance(name, str) and re.match(r"^[A-Za-z0-9._-]{1,64}$", name)
        else:
            valid = isinstance(name, str) and (
                self.receiver.quirk == "loose-machine-name" or _MACHINE_NAME.fullmatch(name)
            )
        if not valid:
            self.fail(
                400, "invalid_request",
                "machine_name must be 1 to 64 characters from A-Z a-z 0-9 . _ -",
            )
            return
        headers = (
            () if self.receiver.quirk == "cacheable-device-code"
            else (("Cache-Control", "no-store"),)
        )
        self.answer(200, self.receiver.new_device(name), headers)

    def token(self, body) -> None:
        if (
            not isinstance(body, dict)
            or body.get("grant_type") != DEVICE_GRANT
            or not isinstance(body.get("device_code"), str)
        ):
            if self.receiver.quirk == "bad-request-resets-clock":
                self.receiver.touch(body)
            self.fail(
                400, "invalid_request",
                f"the body must be a JSON object with grant_type {DEVICE_GRANT} and a device_code",
            )
            return
        outcome = self.receiver.poll(body["device_code"])
        if outcome != "key":
            self.fail(400, outcome, _POLL_MESSAGES[outcome])
            return
        headers = () if self.receiver.quirk == "cacheable-key" else (("Cache-Control", "no-store"),)
        self.answer(200, self.receiver.new_key(), headers)


def _add_fixture_tests() -> None:
    for fixture in load_fixtures():
        name = "test_" + fixture["name"].replace("-", "_")

        def test(self, fixture=fixture):
            self.run_fixture(fixture)

        test.__doc__ = fixture["summary"]
        setattr(CollectorContractTest, name, test)
        if "device-sign-in" in fixture.get("requires", []):
            def sign_in_test(self, fixture=fixture):
                self.run_sign_in_fixture(fixture)

            sign_in_test.__doc__ = fixture["summary"]
            setattr(SignInContractTest, name, sign_in_test)


_add_fixture_tests()


class TestAgentStraceServerHasNoSignIn(unittest.TestCase):
    """agent-strace server answers the sign-in paths as the contract page says."""

    def post(self, port: int, path: str, key: str | None = None) -> tuple[int, str]:
        headers = [(CONTRACT_HEADER, "1"), ("Content-Type", "application/json")]
        if key is not None:
            headers.append(("Authorization", f"Bearer {key}"))
        body = json.dumps(
            {"machine_name": "contract-laptop", "grant_type": DEVICE_GRANT, "device_code": "x"}
        ).encode("utf-8")
        response, data = send(port, "POST", path, headers, body)
        return response.status, json.loads(data)["error"]["code"]

    def test_with_a_key_it_answers_401_without_the_key_and_404_with_it(self):
        port = start_server(self)
        for path in ("/auth/device", "/auth/token"):
            with self.subTest(path=path):
                self.assertEqual(self.post(port, path), (401, "unauthorized"))
                self.assertEqual(self.post(port, path, CREDENTIAL), (404, "not_found"))

    def test_without_a_key_it_answers_404(self):
        port = start_server(self, auth_key=None)
        for path in ("/auth/device", "/auth/token"):
            with self.subTest(path=path):
                self.assertEqual(self.post(port, path), (404, "not_found"))

    def test_it_lacks_the_sign_in_capability(self):
        self.assertNotIn("device-sign-in", SERVER_CAPABILITIES)


class TestSignInFixturesAcceptVariations(unittest.TestCase):
    """Every sign-in fixture passes on a receiver that differs only as allowed."""

    VARIATIONS = ("http-on-localhost", "http-on-127", "http-on-ipv6-loopback")

    def test_every_sign_in_fixture_passes(self):
        fixtures = [f for f in load_fixtures() if "device-sign-in" in f.get("requires", [])]
        for quirk in self.VARIATIONS:
            for fixture in fixtures:
                with self.subTest(quirk=quirk, fixture=fixture["name"]):
                    case = SignInContractTest("run_sign_in_fixture")
                    self.addCleanup(case.doCleanups)
                    case.run_sign_in_fixture(fixture, quirk)


class TestSignInFixturesCatchMistakes(unittest.TestCase):
    """Each sign-in fixture fails on a receiver that breaks the rule it pins."""

    MISTAKES = {
        "provider-token": "sign-in-flow",
        "cacheable-key": "sign-in-flow",
        "key-id-line-break": "sign-in-flow",
        "cacheable-device-code": "sign-in-flow",
        "http-public-uri": "sign-in-flow",
        "http-loopback-lookalike": "sign-in-flow",
        "http-userinfo-lookalike": "sign-in-flow",
        "loose-machine-name": "sign-in-invalid-machine-name",
        "dollar-machine-name": "sign-in-invalid-machine-name",
        "no-slow-down": "sign-in-poll-too-fast",
        "slow-down-by-10": "sign-in-slow-down",
        "no-expiry": "sign-in-expired",
        "approved-never-expires": "sign-in-expired-after-approval",
        "denial-repeats": "sign-in-denied",
        "reusable-code": "sign-in-reused-device-code",
        "slow-down-first": "sign-in-reused-device-code",
        "accept-form": "sign-in-invalid-token-request",
        "bad-request-resets-clock": "sign-in-invalid-token-request",
        "old-error-body": "sign-in-invalid-token-request",
    }

    def test_every_sign_in_fixture_has_a_mistake_it_catches(self):
        sign_in = {
            f["name"] for f in load_fixtures() if "device-sign-in" in f.get("requires", [])
        }
        self.assertEqual(set(self.MISTAKES.values()), sign_in)

    def test_the_fixture_fails_on_the_mistake(self):
        for quirk, name in self.MISTAKES.items():
            with self.subTest(quirk=quirk, fixture=name):
                fixture = json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))
                # A case that is not running does not catch failures in
                # subTest, so the first failing step raises here.
                case = SignInContractTest("run_sign_in_fixture")
                self.addCleanup(case.doCleanups)
                with self.assertRaises(AssertionError):
                    case.run_sign_in_fixture(fixture, quirk)


# ---------------------------------------------------------------------------
# A receiver that refuses or stores what a receiver may refuse
# ---------------------------------------------------------------------------

# The fields that the trace schema and the contract name. A top-level name
# that differs from one of them only in letter case is a case-variant name.
_CONTRACT_FIELDS = frozenset(
    {f.name for f in dataclasses.fields(TraceEvent)}
    | {f.name for f in dataclasses.fields(SessionMeta)}
    | {"seq", "upload_tier", "research_opt_in", "local_chain_ok", "sanitizer",
       "sanitizer_version"}
)
_SESSION_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_EVENT_FIELDS = ("event_type", "event_id", "timestamp")


class _RepeatedName(ValueError):
    """A JSON object repeats a member name."""


def _unique_names(pairs: list[tuple[str, object]]) -> dict:
    if len({name for name, _ in pairs}) != len(pairs):
        raise _RepeatedName("a member name is repeated")
    return dict(pairs)


def refusals_for(text: str, *, line: bool) -> set[str]:
    """Return the names from the manifest's optional_refusals that apply to *text*.

    *text* is one JSON object: a POST /sessions body, or with *line* one
    POST /events line.
    """
    found = set()
    try:
        document = json.loads(text, object_pairs_hook=_unique_names)
    except _RepeatedName:
        found.add("repeated-name")
        document = json.loads(text)
    if any(name.startswith("_") for name in document):
        found.add("reserved-name")
    folded = {name.lower() for name in _CONTRACT_FIELDS}
    if any(name not in _CONTRACT_FIELDS and name.lower() in folded for name in document):
        found.add("case-variant-name")
    tenant = document.get("tenant_id")
    if isinstance(tenant, str) and tenant and (
        len(tenant) > 256
        or not tenant.strip()
        or any(unicodedata.category(char) == "Cc" for char in tenant)
    ):
        found.add("invalid-tenant-id")
    if line and not all(name in document for name in _EVENT_FIELDS):
        found.add("missing-event-field")
    return found


class _FakeStoreReceiver(ReceiverUnderTest):
    """A receiver that keeps sessions and events in memory, for the may_refuse fixtures.

    With *refuses* it refuses every body or line that refusals_for names, and
    without it stores them. *quirk* names one way it breaks the contract,
    which a fixture must catch.
    """

    def __init__(self, port: int, refuses: bool, quirk: str | None) -> None:
        super().__init__(port)
        self.refuses = refuses
        self.quirk = quirk
        self.lock = threading.Lock()
        self.sessions: dict[str, dict] = {}
        self.events: dict[str, list[dict]] = {}

    @classmethod
    def start(
        cls, test: unittest.TestCase, refuses: bool, quirk: str | None = None
    ) -> _FakeStoreReceiver:
        handler = type("Handler", (_FakeStoreHandler,), {})
        server = HTTPServer(("127.0.0.1", 0), handler)
        receiver = cls(server.server_address[1], refuses, quirk)
        handler.receiver = receiver
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        ).start()
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        return receiver

    def store_session(self, document: dict) -> None:
        with self.lock:
            self.sessions.setdefault(document["session_id"], {}).update(document)
            self.events.setdefault(document["session_id"], [])

    def store_event(self, event: dict) -> None:
        with self.lock:
            session_id = event["session_id"]
            self.sessions.setdefault(session_id, {"session_id": session_id})
            self.events.setdefault(session_id, []).append(event)


class _FakeStoreHandler(BaseHTTPRequestHandler):
    receiver: _FakeStoreReceiver

    def log_message(self, fmt, *args):  # noqa: ANN001
        pass

    def answer(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header(REQUEST_ID_HEADER, self.request_id)
        self.send_header(CONTRACT_HEADER, str(CONTRACT_VERSION))
        self.end_headers()
        self.wfile.write(body)

    def answer_json(self, status: int, data) -> None:
        self.answer(status, json.dumps(data).encode("utf-8"))

    def fail(self, status: int, code: str, message: str) -> None:
        self.answer_json(
            status, {"error": {"code": code, "message": message, "request_id": self.request_id}}
        )

    def start_request(self) -> list[str] | None:
        """Return the path's segments, or None after answering 401."""
        self.request_id = (
            _no_line_breaks(request_id_from(self.headers.get_all(REQUEST_ID_HEADER) or []))
            or new_request_id()
        )
        if self.headers.get("Authorization") != f"Bearer {CREDENTIAL}":
            self.fail(401, "unauthorized", "a key is required")
            return None
        return urlparse(self.path).path.rstrip("/").split("/")[1:]

    def do_GET(self):
        segments = self.start_request()
        if segments is None:
            return
        found = segments[0] == "sessions" and (
            len(segments) == 2 or (len(segments) == 3 and segments[2] == "events")
        )
        with self.receiver.lock:
            meta = self.receiver.sessions.get(segments[1]) if found else None
            events = list(self.receiver.events.get(segments[1], [])) if found else []
        if meta is None:
            self.fail(404, "not_found", "not found")
        elif len(segments) == 2:
            self.answer_json(200, meta)
        else:
            body = "".join(json.dumps(event) + "\n" for event in events)
            self.answer(200, body.encode("utf-8"), "application/x-ndjson")

    def do_POST(self):
        segments = self.start_request()
        if segments is None:
            return
        text = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
        if segments == ["sessions"]:
            self.post_session(text)
        elif segments == ["events"]:
            self.post_events(text)
        else:
            self.fail(404, "not_found", "not found")

    def post_session(self, text: str) -> None:
        try:
            document = json.loads(text)
        except ValueError:
            document = None
        if not (
            isinstance(document, dict)
            and isinstance(document.get("session_id"), str)
            and _SESSION_ID.fullmatch(document["session_id"])
        ):
            self.fail(400, "invalid_request", "a JSON object with a valid session_id is required")
            return
        quirk = self.receiver.quirk
        if self.receiver.refuses and refusals_for(text, line=False):
            if quirk == "refused-body-stored":
                self.receiver.store_session(document)
            code = SESSION_UNREADABLE if quirk == "refused-body-wrong-code" else "invalid_request"
            self.fail(400, code, "this receiver refuses the body")
            return
        if quirk != "stored-body-lost":
            self.receiver.store_session(document)
        self.answer_json(200, {"session_id": document["session_id"], "status": "ok"})

    def post_events(self, text: str) -> None:
        accepted, refused = 0, []
        for number, line in enumerate(text.split("\n"), start=1):
            line = line.strip(" \t\r")
            if not line:
                continue
            code = self.store_line(line)
            if code:
                refused.append({"line": number, "code": code})
            else:
                accepted += 1
        answer = {"accepted": accepted, "errors": len(refused)}
        if refused:
            answer["refused"] = refused
        self.answer_json(202 if refused else 200, answer)

    def store_line(self, line: str) -> str:
        """Store one line and return "", or return its refusal code."""
        try:
            event = json.loads(line)
        except ValueError:
            return "invalid_json"
        if not isinstance(event, dict):
            return "not_an_object"
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
            return "invalid_session_id"
        quirk = self.receiver.quirk
        if self.receiver.refuses and refusals_for(line, line=True):
            if quirk == "refused-line-stored":
                self.receiver.store_event(event)
            return "invalid_json" if quirk == "refused-line-wrong-code" else "invalid_event"
        if quirk != "stored-line-lost":
            self.receiver.store_event(event)
        return ""


def _optional_fixtures() -> list[dict]:
    return [fixture for fixture in load_fixtures() if "may_refuse" in fixture]


def _outcome_steps(fixture: dict) -> list[dict]:
    return [step for step in fixture["steps"] if "outcomes" in step]


class TestOptionalRefusals(unittest.TestCase):
    """A may_refuse fixture passes whether the receiver refuses or stores, and catches mistakes."""

    # What agent-strace server does at each step with outcomes. It keeps
    # refusing a bad tenant_id, and storing what it stores today.
    SERVER_OUTCOMES = {
        "post-sessions-repeated-name": ["stored"],
        "post-events-repeated-name": ["stored"],
        "post-sessions-reserved-name": ["stored"],
        "post-events-reserved-name": ["stored"],
        "post-sessions-case-variant-name": ["stored"],
        "post-events-case-variant-name": ["stored"],
        "post-sessions-invalid-tenant-id": ["refused", "refused", "refused"],
        "post-events-invalid-tenant-id": ["refused", "refused", "refused"],
        # A line without event_type is refused. One without event_id or
        # timestamp is stored with an ID the server makes or the time it
        # stores the line.
        "post-events-missing-event-field": ["refused", "stored", "stored"],
    }

    # A broken receiver: whether it refuses, and the path whose fixtures must
    # catch it.
    MISTAKES = {
        "refused-body-stored": (True, "/sessions"),
        "refused-body-wrong-code": (True, "/sessions"),
        "stored-body-lost": (False, "/sessions"),
        "refused-line-stored": (True, "/events"),
        "refused-line-wrong-code": (True, "/events"),
        "stored-line-lost": (False, "/events"),
    }

    def run_quietly(self, fixture: dict, start=None) -> list[str]:
        """Run *fixture* and return its outcomes; the first failing step raises."""
        # A case that is not running does not catch failures in subTest.
        case = CollectorContractTest("run_fixture")
        self.addCleanup(case.doCleanups)
        return case.run_fixture(fixture, start=start)

    def test_manifest_describes_each_optional_refusal(self):
        self.assertTrue(MANIFEST["optional_refusals"])
        for name, meaning in MANIFEST["optional_refusals"].items():
            with self.subTest(refusal=name):
                self.assertRegex(name, r"^[a-z0-9-]+$")
                self.assertIsInstance(meaning, str)
                self.assertTrue(meaning)

    def test_the_readme_lists_each_optional_refusal(self):
        readme = (FIXTURE_DIR.parent / "README.md").read_text(encoding="utf-8")
        listed = set(re.findall(r"^\| `([a-z0-9-]+)` \|", readme, re.M))
        self.assertEqual(listed, set(MANIFEST["optional_refusals"]))

    def test_each_optional_refusal_is_tested_where_it_applies(self):
        # A body and a line for each rule, except the event fields, which
        # only a line has.
        paths: dict[str, set[str]] = {}
        for fixture in _optional_fixtures():
            for step in _outcome_steps(fixture):
                paths.setdefault(fixture["may_refuse"], set()).add(step["request"]["path"])
        both = {"/sessions", "/events"}
        self.assertEqual(paths, {
            "repeated-name": both,
            "reserved-name": both,
            "case-variant-name": both,
            "invalid-tenant-id": both,
            "missing-event-field": {"/events"},
        })
        self.assertEqual(set(paths), set(MANIFEST["optional_refusals"]))

    def test_each_step_sends_only_what_its_fixture_names(self):
        for fixture in _optional_fixtures():
            for number, step in enumerate(fixture["steps"], start=1):
                if "outcomes" not in step:
                    continue
                with self.subTest(fixture=fixture["name"], step=number):
                    request = step["request"]
                    body = request_body(request).decode("utf-8")
                    if request["path"] == "/sessions":
                        self.assertEqual(refusals_for(body, line=False), {fixture["may_refuse"]})
                    else:
                        lines = [line for line in body.split("\n") if line]
                        self.assertEqual(len(lines), 1)
                        self.assertEqual(refusals_for(lines[0], line=True), {fixture["may_refuse"]})

    def test_a_refusal_looks_as_the_contract_says(self):
        # A refused body: 400 invalid_request, and the session is not there.
        # A refused line: 202, counted in errors and listed as invalid_event,
        # and not stored. A stored body or line: 200.
        for fixture in _optional_fixtures():
            for number, step in enumerate(fixture["steps"], start=1):
                if "outcomes" not in step:
                    continue
                with self.subTest(fixture=fixture["name"], step=number):
                    request = step["request"]
                    stored, refused = (step["outcomes"][name] for name in _OUTCOMES)
                    self.assertEqual(request["method"], "POST")
                    self.assertEqual(stored["response"]["status"], 200)
                    then = [s["response"] for s in refused["then"]]
                    if request["path"] == "/sessions":
                        self.assertEqual(refused["response"]["status"], 400)
                        self.assertEqual(
                            refused["response"]["json"]["error"]["code"], "invalid_request"
                        )
                        self.assertEqual([r["status"] for r in then], [404])
                    else:
                        self.assertEqual(request["path"], "/events")
                        self.assertEqual(stored["response"]["json"]["errors"], 0)
                        answer = refused["response"]["json"]
                        self.assertEqual(refused["response"]["status"], 202)
                        self.assertEqual(answer["errors"], 1)
                        self.assertEqual(
                            [entry["code"] for entry in answer["refused"]], ["invalid_event"]
                        )
                        self.assertEqual([(r["status"], r["ndjson"]) for r in then], [(200, [])])

    def test_agent_strace_server_takes_the_pinned_outcomes(self):
        fixtures = _optional_fixtures()
        self.assertEqual(set(self.SERVER_OUTCOMES), {fixture["name"] for fixture in fixtures})
        for fixture in fixtures:
            with self.subTest(fixture=fixture["name"]):
                self.assertEqual(self.run_quietly(fixture), self.SERVER_OUTCOMES[fixture["name"]])

    def test_every_fixture_passes_on_a_receiver_that_refuses_and_one_that_stores(self):
        for refuses, outcome in ((True, "refused"), (False, "stored")):
            for fixture in _optional_fixtures():
                with self.subTest(fixture=fixture["name"], outcome=outcome):
                    taken = self.run_quietly(
                        fixture,
                        start=lambda test, refuses=refuses: _FakeStoreReceiver.start(test, refuses),
                    )
                    self.assertEqual(taken, [outcome] * len(_outcome_steps(fixture)))

    def test_every_fixture_fails_on_each_mistake_on_its_path(self):
        caught = set()
        for quirk, (refuses, path) in self.MISTAKES.items():
            for fixture in _optional_fixtures():
                if path not in {step["request"]["path"] for step in _outcome_steps(fixture)}:
                    continue
                with self.subTest(quirk=quirk, fixture=fixture["name"]):
                    with self.assertRaises(AssertionError):
                        self.run_quietly(
                            fixture,
                            start=lambda test, refuses=refuses, quirk=quirk: (
                                _FakeStoreReceiver.start(test, refuses, quirk)
                            ),
                        )
                    caught.add(fixture["name"])
        self.assertEqual(caught, {fixture["name"] for fixture in _optional_fixtures()})

    def contract_text(self) -> str:
        return " ".join(CONTRACT_DOC.read_text(encoding="utf-8").split())

    def test_docs_say_what_a_receiver_may_refuse(self):
        section = self.contract_text().split(
            " ## Bodies and lines a receiver may refuse ", 1
        )[1].split(" ## ", 1)[0]
        for words in (
            "A receiver may refuse a body or line that repeats a member name, has a top-level"
            " name starting with `_` (reserved for receivers), or has a top-level name that"
            " differs from a contract field only in letter case: 400 `invalid_request` for a"
            " body, or a refused line counted in `errors`.",
            "- a `tenant_id` that is longer than 256 characters, has a control character, or"
            " is only white space;",
            "- a line without `event_type`, `event_id` or `timestamp`.",
            "A refused body changes nothing. A refused line is not stored, and `refused` lists"
            " it with the code `invalid_event`. A receiver may instead store any of these",
            "Every other field a receiver does not know is still accepted",
            "[RFC 8259, section 4](https://www.rfc-editor.org/rfc/rfc8259#section-4)",
            "A receiver may keep fields of its own under `_`",
            "Some stores bind column names without regard to case",
        ):
            with self.subTest(words=words[:50]):
                self.assertIn(words, section)

    def test_docs_still_accept_every_other_unknown_field(self):
        section = self.contract_text().split(" ### POST /sessions ", 1)[1].split(" ### ", 1)[0]
        self.assertIn(
            "A field the receiver does not know is accepted; a receiver may keep or drop it."
            " The only names a receiver may refuse instead are those in [Bodies and lines a"
            " receiver may refuse](#bodies-and-lines-a-receiver-may-refuse).",
            section,
        )

    def test_docs_say_which_ones_agent_strace_server_refuses(self):
        section = self.contract_text().split(" ## What agent-strace server implements ", 1)[1]
        self.assertIn(
            "it refuses a `tenant_id` that is longer than 256 characters, has a control"
            " character or is only white space, and a line without `event_type`. It stores"
            " the others:",
            section,
        )

    def test_docs_describe_may_refuse_and_outcomes(self):
        text = self.contract_text()
        section = text.split(" ## Conformance fixtures ", 1)[1].split(" ## ", 1)[0]
        for words in (
            "| `optional_refusals` |",
            "A fixture may also have `may_refuse`: a name from `optional_refusals`.",
            "have `outcomes` in place of `response`: `stored` and `refused`",
            "6. For a step with `outcomes`, steps 3 to 5 use the `response` of the outcome"
            " whose `status` is the response's; a status that neither has fails the step.",
            "such as `2.1`",
        ):
            with self.subTest(words=words[:50]):
                self.assertIn(words, section)


class TestFixtureFiles(unittest.TestCase):
    """The fixtures are well formed, so a typo cannot pass silently."""

    def test_manifest_lists_every_fixture_once(self):
        on_disk = sorted(
            path.name for path in FIXTURE_DIR.glob("*.json") if path.name != "manifest.json"
        )
        self.assertEqual(sorted(MANIFEST["fixtures"]), on_disk)
        self.assertEqual(len(set(MANIFEST["fixtures"])), len(MANIFEST["fixtures"]))

    def test_manifest_matches_the_server(self):
        self.assertEqual(MANIFEST["version"], CONTRACT_VERSION)
        self.assertEqual(MANIFEST["request_headers"][CONTRACT_HEADER], str(CONTRACT_VERSION))
        for status, code in ERROR_CODES.items():
            with self.subTest(code=code):
                self.assertEqual(MANIFEST["error_codes"][code], status)
        self.assertEqual(MANIFEST["error_codes"][SESSION_UNREADABLE], 400)
        self.assertEqual(MANIFEST["refusal_codes"], list(REFUSAL_CODES))
        self.assertEqual(MANIFEST["refused_limit"], REFUSED_LIMIT)

    def test_every_fixture_has_the_documented_shape(self):
        for path_name, fixture in zip(MANIFEST["fixtures"], load_fixtures()):
            with self.subTest(fixture=path_name):
                self.assertLessEqual(set(fixture), _FIXTURE_KEYS)
                self.assertEqual(f"{fixture['name']}.json", path_name)
                self.assertRegex(fixture["name"], r"^[a-z0-9-]+$")
                self.assertIsInstance(fixture["summary"], str)
                if "pending" in fixture:
                    self.assertTrue(fixture["pending"].startswith("agent-strace server"))
                if "requires" in fixture:
                    self.assertIsInstance(fixture["requires"], list)
                    self.assertTrue(fixture["requires"])
                    self.assertLessEqual(set(fixture["requires"]), set(MANIFEST["capabilities"]))
                # A fixture whose receiver may refuse or store names what in
                # may_refuse, and only such a fixture has outcomes.
                has_outcomes = any("outcomes" in step for step in fixture["steps"])
                self.assertEqual("may_refuse" in fixture, has_outcomes)
                if "may_refuse" in fixture:
                    self.assertIn(fixture["may_refuse"], MANIFEST["optional_refusals"])
                self.assertTrue(fixture["steps"])
                for step in fixture["steps"]:
                    if "user" in step:
                        self.assertEqual(set(step), {"user"})
                        self.assertIn(step["user"], _USER_ACTIONS)
                        continue
                    if "wait" in step:
                        self.assertEqual(set(step), {"wait"})
                        self.assertIn(step["wait"], _WAITS)
                        continue
                    if "outcomes" in step:
                        self.check_outcome_step(step)
                        continue
                    self.assertEqual(set(step), _STEP_KEYS)
                    self.check_request(step["request"])
                    self.check_response_shape(step["response"])

    def check_outcome_step(self, step: dict) -> None:
        """A step with outcomes: a request, then a stored and a refused outcome.

        Each outcome is a response and the steps that check what it left.
        The two statuses differ, so a runner can tell which one it got.
        """
        self.assertEqual(set(step), _OUTCOME_STEP_KEYS)
        self.check_request(step["request"])
        outcomes = step["outcomes"]
        self.assertEqual(set(outcomes), set(_OUTCOMES))
        for name in _OUTCOMES:
            with self.subTest(outcome=name):
                outcome = outcomes[name]
                self.assertEqual(set(outcome), _OUTCOME_KEYS)
                self.check_response_shape(outcome["response"])
                # A later step cannot tell which outcome saved a value, and
                # a framing refusal is not one a receiver may choose.
                self.assertNotIn("save", outcome["response"])
                self.assertNotIn("status_only", outcome["response"])
                self.assertIsInstance(outcome["then"], list)
                self.assertTrue(outcome["then"])
                for then_step in outcome["then"]:
                    self.assertEqual(set(then_step), _STEP_KEYS)
                    self.check_request(then_step["request"])
                    self.check_response_shape(then_step["response"])
                    self.assertNotIn("save", then_step["response"])
                    self.assertNotIn("status_only", then_step["response"])
        self.assertNotEqual(
            outcomes["stored"]["response"]["status"], outcomes["refused"]["response"]["status"]
        )

    def check_request(self, request: dict) -> None:
        self.assertLessEqual(set(request), _REQUEST_KEYS)
        self.assertIn(request["method"], _METHODS)
        self.assertTrue(request["path"].startswith("/"))
        self.assertLessEqual(sum(key in request for key in _BODY_KEYS), 1)
        for value in request.get("headers", {}).values():
            if isinstance(value, list):
                self.assertTrue(value)
                self.assertTrue(all(isinstance(item, str) for item in value))
            else:
                self.assertTrue(value is None or isinstance(value, str))

    def check_response_shape(self, response: dict) -> None:
        self.assertLessEqual(set(response), _RESPONSE_KEYS)
        if "status_only" in response:
            self.assertIs(response["status_only"], True)
            self.assertEqual(set(response), {"status", "status_only"})
            self.assertGreaterEqual(response["status"], 400)
        self.assertIsInstance(response["status"], int)
        self.assertLessEqual(sum(key in response for key in ("json", "ndjson")), 1)
        code = (
            response.get("json", {}).get("error", {}).get("code")
            if isinstance(response.get("json"), dict)
            else None
        )
        if isinstance(code, str):
            self.assertEqual(MANIFEST["error_codes"][code], response["status"])
        refused = (
            response["json"].get("refused")
            if isinstance(response.get("json"), dict)
            else None
        )
        if isinstance(refused, list):
            for entry in refused:
                code = entry["code"]
                if isinstance(code, str):
                    self.assertIn(code, MANIFEST["refusal_codes"])
                else:
                    # A matcher, for a line with two problems.
                    self.assertTrue([
                        listed for listed in MANIFEST["refusal_codes"]
                        if not match(code, listed)
                    ])
        if "save" in response:
            # A saved field is one the json matcher requires, so
            # the answer is checked to have it.
            self.assertIsInstance(response["save"], list)
            self.assertTrue(response["save"])
            self.assertIsInstance(response.get("json"), dict)
            self.assertLessEqual(set(response["save"]), set(response["json"]))

    def test_every_placeholder_and_action_has_a_value(self):
        # A {name}, a user step or a wait uses only what an earlier step
        # saved, so a typo cannot send a placeholder as it is. The manifest's
        # headers use only the built-in names.
        manifest_names = {
            name for value in MANIFEST["request_headers"].values()
            for name in _PLACEHOLDER.findall(value)
        }
        self.assertLessEqual(manifest_names, _BUILT_IN_NAMES)
        for fixture in load_fixtures():
            saved: set[str] = set()
            for number, step in enumerate(fixture["steps"], start=1):
                with self.subTest(fixture=fixture["name"], step=number):
                    if "user" in step:
                        self.assertIn("user_code", saved)
                        continue
                    if "wait" in step:
                        self.assertIn(step["wait"], saved)
                        continue
                    requests = [step["request"]] + [
                        then_step["request"]
                        for outcome in step.get("outcomes", {}).values()
                        for then_step in outcome["then"]
                    ]
                    for request in requests:
                        headers = [
                            item
                            for value in request.get("headers", {}).values()
                            for item in (value if isinstance(value, list) else [value])
                            if item is not None
                        ]
                        used = {n for item in headers for n in _PLACEHOLDER.findall(item)}
                        self.assertLessEqual(used, _BUILT_IN_NAMES | saved)
                        strings = json.dumps(request.get("json"))
                        self.assertLessEqual(set(_PLACEHOLDER.findall(strings)), saved)
                    saved.update(step.get("response", {}).get("save", []))

    def test_docs_list_the_same_error_codes(self):
        rows = re.findall(
            r"^\| `([a-z_]+)` \| (\d{3}) \|", CONTRACT_DOC.read_text(encoding="utf-8"), re.M
        )
        self.assertEqual(
            {code: int(status) for code, status in rows}, MANIFEST["error_codes"]
        )

    def test_docs_list_the_same_refusal_codes(self):
        text = CONTRACT_DOC.read_text(encoding="utf-8")
        section = text.split("\n### Refusal codes\n", 1)[1].split("\n## ", 1)[0]
        rows = re.findall(r"^\| `([a-z_]+)` \| ", section, re.M)
        self.assertEqual(rows, MANIFEST["refusal_codes"])

    def test_docs_state_the_refused_limit(self):
        text = CONTRACT_DOC.read_text(encoding="utf-8")
        section = text.split("\n## Refused lines\n", 1)[1].split("\n### ", 1)[0]
        section = " ".join(section.split())
        self.assertIn(f"up to {MANIFEST['refused_limit']} of them", section)
        self.assertIn(f"lists the first {MANIFEST['refused_limit']}", section)

    def test_fixtures_list_a_code_for_each_line_rule(self):
        # Each rule of POST /events that every receiver applies has a fixture
        # that lists a refused line with its code.
        listed = {
            entry["code"]
            for fixture in load_fixtures()
            for step in fixture["steps"]
            if isinstance(step.get("response", {}).get("json"), dict)
            for entry in step["response"]["json"].get("refused", [])
            if isinstance(entry, dict) and isinstance(entry["code"], str)
        }
        self.assertLessEqual(
            {"invalid_json", "not_an_object", "invalid_session_id", "invalid_data",
             "invalid_timestamp", "invalid_seq", "tenant_mismatch"},
            listed,
        )

    def test_docs_list_every_fixture(self):
        text = CONTRACT_DOC.read_text(encoding="utf-8")
        listed = set(re.findall(r"^\| `([a-z0-9-]+)` \|", text, re.M))
        for fixture in load_fixtures():
            with self.subTest(fixture=fixture["name"]):
                self.assertIn(fixture["name"], listed)


class TestCapabilities(unittest.TestCase):
    """A fixture's ``requires`` decides whether a runner runs it."""

    FIXTURE = {
        "name": "needs-echo-request-id",
        "summary": "A fixture for the capability test.",
        "requires": ["echo-request-id"],
        "steps": [{"request": {"method": "GET", "path": "/health"},
                   "response": {"status": 200}}],
    }

    def test_manifest_describes_each_capability(self):
        self.assertTrue(MANIFEST["capabilities"])
        for name, meaning in MANIFEST["capabilities"].items():
            with self.subTest(capability=name):
                self.assertRegex(name, r"^[a-z0-9-]+$")
                self.assertIsInstance(meaning, str)
        self.assertLessEqual(SERVER_CAPABILITIES, set(MANIFEST["capabilities"]))

    def test_a_fixture_needing_a_missing_capability_is_skipped_unrun(self):
        case = CollectorContractTest("test_health")
        with mock.patch(f"{__name__}.start_server") as start:
            with self.assertRaises(unittest.SkipTest) as caught:
                case.run_fixture(self.FIXTURE, capabilities=frozenset())
        start.assert_not_called()
        self.assertEqual(
            str(caught.exception), "needs echo-request-id, which this receiver does not have"
        )

    def test_a_fixture_whose_capabilities_the_receiver_has_runs(self):
        case = CollectorContractTest("test_health")
        with mock.patch(f"{__name__}.start_server", return_value=0) as start, \
                mock.patch.object(CollectorContractTest, "run_step") as run_step:
            case.run_fixture(self.FIXTURE, capabilities=frozenset({"echo-request-id"}))
        start.assert_called_once()
        run_step.assert_called_once()

    def test_the_readme_lists_each_capability(self):
        readme = (FIXTURE_DIR.parent / "README.md").read_text(encoding="utf-8")
        listed = set(re.findall(r"^- `([a-z0-9-]+)`: ", readme, re.M))
        self.assertEqual(listed, set(MANIFEST["capabilities"]))

    def test_sign_in_is_tested_only_by_fixtures_that_require_it(self):
        # A receiver without sign-in answers /auth/ as a path it does not
        # serve, so every fixture that uses sign-in must be skippable.
        for fixture in load_fixtures():
            with self.subTest(fixture=fixture["name"]):
                uses = any(
                    "user" in step
                    or "wait" in step
                    or step["request"]["path"].startswith("/auth/")
                    for step in fixture["steps"]
                )
                requires = "device-sign-in" in fixture.get("requires", [])
                self.assertEqual(uses, requires)
                self.assertEqual(fixture["name"].startswith("sign-in-"), requires)

    def test_the_single_rule_fixtures_run_on_every_receiver(self):
        # One tenant rule and one rule for a line without seq: no receiver
        # may opt out of either.
        for name in ("post-sessions-tenant-conflict", "post-events-without-seq"):
            with self.subTest(fixture=name):
                fixture = json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))
                self.assertNotIn("requires", fixture)


class _StubReceiver(BaseHTTPRequestHandler):
    """Answers like an HTTP stack, or a receiver that makes its own request IDs.

    POST gets a bare 400 page with no contract headers, as a stack that
    refuses the framing itself sends. GET /health gets a contract response
    whose X-Request-Id is always a new one.
    """

    def log_message(self, fmt, *args):  # noqa: ANN001
        pass

    def do_POST(self):
        body = b"Bad Request"
        self.send_response(400)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        body = b'{"status": "ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header(REQUEST_ID_HEADER, "receiver-made-0001")
        self.send_header(CONTRACT_HEADER, str(CONTRACT_VERSION))
        self.end_headers()
        self.wfile.write(body)


class TestRunnerMarkers(unittest.TestCase):
    """The runner honors status_only and the echo-request-id capability."""

    def setUp(self):
        server = HTTPServer(("127.0.0.1", 0), _StubReceiver)
        self.port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.case = CollectorContractTest("test_health")

    def step(self, response):
        return {
            "request": {"method": "POST", "path": "/events",
                        "headers": {"Content-Length": ["5", "7"]}},
            "response": response,
        }

    def test_status_only_accepts_a_reply_without_the_envelope(self):
        self.case.run_step("f", 1, self.step({"status": 400, "status_only": True}), self.port)

    def test_status_only_still_checks_the_status(self):
        with self.assertRaises(AssertionError):
            self.case.run_step(
                "f", 1, self.step({"status": 411, "status_only": True}), self.port
            )

    def test_without_status_only_the_reply_must_follow_the_contract(self):
        with self.assertRaises(AssertionError):
            self.case.run_step("f", 1, self.step({"status": 400}), self.port)

    def test_echo_is_checked_only_for_a_receiver_that_echoes(self):
        step = {"request": {"method": "GET", "path": "/health"},
                "response": {"status": 200, "json": {"status": "ok"}}}
        self.case.run_step("f", 1, step, self.port, capabilities=frozenset())
        with self.assertRaises(AssertionError):
            self.case.run_step("f", 1, step, self.port, capabilities=SERVER_CAPABILITIES)

    def outcome_step(self, stored: dict, refused: dict, then=()) -> dict:
        return {
            "request": {"method": "GET", "path": "/health"},
            "outcomes": {
                "stored": {"response": stored, "then": list(then)},
                "refused": {"response": refused, "then": []},
            },
        }

    def run_outcome(self, step: dict, number: int = 1) -> str:
        return self.case.run_outcome_step("f", number, step, self.port, capabilities=frozenset())

    def test_an_outcome_step_checks_the_outcome_its_status_names(self):
        ok = {"status": 200, "json": {"status": "ok"}}
        self.assertEqual(self.run_outcome(self.outcome_step(ok, {"status": 400})), "stored")
        self.assertEqual(self.run_outcome(self.outcome_step({"status": 400}, ok)), "refused")
        with self.assertRaises(AssertionError):
            self.run_outcome(self.outcome_step(
                {"status": 200, "json": {"status": "down"}}, {"status": 400}
            ))

    def test_an_outcome_step_fails_on_a_status_neither_outcome_has(self):
        with self.assertRaisesRegex(AssertionError, "neither the stored nor the refused"):
            self.run_outcome(self.outcome_step({"status": 201}, {"status": 400}))

    def test_an_outcome_step_runs_its_then_steps_numbered_after_it(self):
        health = {"request": {"method": "GET", "path": "/health"},
                  "response": {"status": 200, "json": {"status": "ok"}}}
        step = self.outcome_step({"status": 200}, {"status": 400}, then=[health, health])
        with mock.patch(f"{__name__}.request_headers", wraps=request_headers) as headers:
            self.run_outcome(step, number=3)
        self.assertEqual([call.args[1] for call in headers.call_args_list], [3, "3.1", "3.2"])
        failing = dict(health, response={"status": 500})
        with self.assertRaises(AssertionError):
            self.run_outcome(self.outcome_step({"status": 200}, {"status": 400}, [health, failing]))

    def test_the_echo_fixture_requires_echo_request_id(self):
        fixture = json.loads((FIXTURE_DIR / "request-id-echo.json").read_text(encoding="utf-8"))
        self.assertEqual(fixture["requires"], ["echo-request-id"])

    def test_framing_fixture_steps_are_status_only(self):
        for name in (
            "post-length-required", "post-invalid-content-length", "post-payload-too-large",
        ):
            fixture = json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))
            for step in fixture["steps"]:
                if step["response"]["status"] >= 400:
                    with self.subTest(fixture=name, step=step["request"]):
                        self.assertIs(step["response"].get("status_only"), True)


class TestRefusedRules(unittest.TestCase):
    """The runner checks every POST /events answer's refused list."""

    def setUp(self):
        self.case = CollectorContractTest("test_health")

    def check(self, answer):
        self.case.check_refused("POST /events", answer)

    def refused(self, *entries, errors=None):
        entries = list(entries)
        return {"accepted": 1, "errors": len(entries) if errors is None else errors,
                "refused": entries}

    def test_a_list_by_line_with_seq_passes(self):
        self.check(self.refused(
            {"line": 2, "code": "invalid_json"},
            {"line": 4, "seq": 3, "code": "invalid_timestamp"},
            {"line": 9, "seq": 2**53 - 1, "code": "internal_error"},
        ))

    def test_an_answer_with_no_refused_line_has_no_refused(self):
        self.check({"accepted": 2, "errors": 0})
        with self.assertRaises(AssertionError):
            self.check({"accepted": 2, "errors": 0, "refused": []})

    def test_an_answer_with_a_refused_line_lists_it(self):
        with self.assertRaises(AssertionError):
            self.check({"accepted": 0, "errors": 1})

    def test_the_list_has_errors_or_refused_limit_entries(self):
        limit = MANIFEST["refused_limit"]
        full = [{"line": number, "code": "invalid_json"} for number in range(1, limit + 1)]
        self.check(self.refused(*full, errors=limit + 1))
        for entries, errors in ((full[:-1], limit + 1), (full[:2], 3), (full[:2], 1)):
            with self.subTest(entries=len(entries), errors=errors):
                with self.assertRaises(AssertionError):
                    self.check(self.refused(*entries, errors=errors))
        with self.assertRaises(AssertionError):
            self.check(self.refused(*full, {"line": limit + 1, "code": "invalid_json"}))

    def test_each_bad_entry_fails(self):
        for name, entries in (
            ("unknown code", [{"line": 1, "code": "too_spicy"}]),
            ("no code", [{"line": 1}]),
            ("no line", [{"code": "invalid_json"}]),
            ("line 0", [{"line": 0, "code": "invalid_json"}]),
            ("line as text", [{"line": "1", "code": "invalid_json"}]),
            ("line true", [{"line": True, "code": "invalid_json"}]),
            ("lines out of order", [{"line": 3, "code": "invalid_json"},
                                    {"line": 2, "code": "invalid_json"}]),
            ("same line twice", [{"line": 2, "code": "invalid_json"},
                                 {"line": 2, "code": "invalid_json"}]),
            ("seq 0", [{"line": 1, "seq": 0, "code": "invalid_data"}]),
            ("seq as text", [{"line": 1, "seq": "1", "code": "invalid_data"}]),
            ("seq 2^53", [{"line": 1, "seq": 2**53, "code": "invalid_data"}]),
            ("a type", [{"line": 1, "code": "invalid_json", "type": "x"}]),
            ("line text", [{"line": 1, "code": "invalid_json", "text": "not json"}]),
            ("entry not an object", ["invalid_json"]),
        ):
            with self.subTest(name):
                with self.assertRaises(AssertionError):
                    self.check(self.refused(*entries))


class TestMatcher(unittest.TestCase):
    def test_object_is_a_subset_and_array_is_exact(self):
        self.assertEqual(match({"a": 1}, {"a": 1, "b": 2}), [])
        self.assertTrue(match({"a": 1, "c": 3}, {"a": 1}))
        self.assertTrue(match([{"a": 1}], [{"a": 1}, {"a": 2}]))
        self.assertEqual(match([], []), [])

    def test_numbers_compare_by_value_but_not_with_booleans(self):
        self.assertEqual(match(1, 1.0), [])
        self.assertTrue(match(0, False))
        self.assertTrue(match(True, 1))
        self.assertTrue(match("1", 1))

    def test_type_and_pattern_matchers(self):
        self.assertEqual(match({"$type": "string", "$pattern": "^a+$"}, "aaa"), [])
        self.assertTrue(match({"$type": "string", "$pattern": "^a+$"}, "aab"))
        self.assertTrue(match({"$type": "integer"}, True))
        self.assertEqual(match({"$type": "null"}, None), [])

    def test_absent_matcher_requires_the_key_to_be_missing(self):
        self.assertEqual(match({"a": 1, "b": {"$absent": True}}, {"a": 1}), [])
        self.assertTrue(match({"b": {"$absent": True}}, {"b": None}))
        self.assertTrue(match({"b": {"$absent": True}}, {"b": {"$absent": True}}))
        self.assertEqual(match([{"seq": {"$absent": True}}], [{"line": 2}]), [])

    def test_null_header_leaves_a_default_out_and_a_list_repeats_one(self):
        headers = request_headers(
            "f", 2, {"authorization": None, "X-Extra": "x", "Content-Length": ["5", "7"]}
        )
        self.assertNotIn("Authorization", [name for name, _ in headers])
        self.assertIn(("X-Request-Id", "f.2"), headers)
        self.assertIn(("X-Extra", "x"), headers)
        self.assertEqual([v for k, v in headers if k == "Content-Length"], ["5", "7"])

    def test_saved_values_fill_headers_and_json_strings_only(self):
        saved = {"device_code": "dc-1", "access_token": "ast_1"}
        headers = request_headers("f", 1, {"Authorization": "Bearer {access_token}"}, saved)
        self.assertIn(("Authorization", "Bearer ast_1"), headers)
        body = request_body(
            {"json": {"device_code": "{device_code}", "n": 7, "list": ["{device_code}"]}},
            saved,
        )
        self.assertEqual(json.loads(body), {"device_code": "dc-1", "n": 7, "list": ["dc-1"]})
        self.assertEqual(request_body({"text": "{device_code}"}, saved), b"{device_code}")
        self.assertEqual(fill('{"device_code": 1}', saved), '{"device_code": 1}')

    def test_a_placeholder_without_a_value_raises(self):
        with self.assertRaises(ValueError):
            request_body({"json": {"device_code": "{not_saved}"}}, {"device_code": "dc-1"})
        with self.assertRaises(ValueError):
            request_body({"json": {"device_code": "{device_code}"}})
        with self.assertRaises(ValueError):
            request_headers("f", 1, {"Authorization": "Bearer {access_token}"})
        headers = dict(MANIFEST["request_headers"], **{"X-Request-Id": "{fixture}.{unknown}"})
        with mock.patch.dict(MANIFEST, {"request_headers": headers}):
            with self.assertRaises(ValueError):
                request_headers("f", 1, {})

    def test_dollar_matches_only_at_the_end(self):
        pattern = {"$type": "string", "$pattern": "^abc$"}
        self.assertEqual(match(pattern, "abc"), [])
        self.assertTrue(match(pattern, "abc\n"))
        self.assertTrue(match({"$type": "string", "$pattern": "^[a-z]{1,8}$"}, "laptop\n"))
        self.assertEqual(end_only(r"^a\$[$]$"), r"^a\$[$]\Z")
        self.assertEqual(match({"$type": "string", "$pattern": r"^a\$[$]$"}, "a$$"), [])

    def test_a_wait_adds_5_seconds_for_each_slow_down(self):
        state = FixtureState()
        state.saved.update(interval=5, expires_in=900)
        self.assertEqual(state.wait_seconds("interval"), 5)
        state.slow_downs = 2
        self.assertEqual(state.wait_seconds("interval"), 15)
        self.assertEqual(state.wait_seconds("expires_in"), 900)


if __name__ == "__main__":
    unittest.main()
