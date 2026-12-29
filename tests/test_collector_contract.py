"""Run the collector contract fixtures against ``agent-strace server``.

The fixtures in examples/collector-contract/v1/ are the language-neutral
contract (docs/collector-contract.md). Each one runs against a fresh server
started through the CLI with an auth key. A fixture marked ``pending``
describes behavior the server does not have yet; it is skipped with its
reason until the server implements it.

agent-strace server does not offer sign-in, so the fixtures that require
``device-sign-in`` also run against ``_FakeSignInReceiver``, a small
receiver in this file whose clock moves only when a fixture waits. The
fixtures with ``may_refuse``, which the manifest lists in
``may_refuse_fixtures``, also run against ``_FakeStoreReceiver``, once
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
import string
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
import warnings
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

from agent_trace.cli import build_parser
from agent_trace.models import SessionMeta, TraceEvent, finite_json_dumps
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
# A session read: GET /sessions or GET /sessions/<id>, with at most one
# trailing slash. Its 200 answer must name each member once in every object.
_SESSION_READ = re.compile(r"/sessions(?:/[^/?]+)?/?")


class ContractWarning(UserWarning):
    """A response that breaks a SHOULD of the contract, which a step does not fail on."""


def contract_warnings_raise() -> bool:
    """Whether the warning filters make a ContractWarning from this file an error."""
    with warnings.catch_warnings(record=True):
        try:
            warnings.warn("is this an error?", ContractWarning)
        except ContractWarning:
            return True
    return False


def fixture_paths() -> list[str]:
    """Return the manifest's fixture files: fixtures, then may_refuse_fixtures."""
    return MANIFEST["fixtures"] + MANIFEST["may_refuse_fixtures"]


def load_fixtures() -> list[dict]:
    """Return the fixtures in manifest order."""
    return [
        json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))
        for name in fixture_paths()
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
        self.check_response(
            request, step["response"], response, body, headers, capabilities, state,
            where=f"{name} step {number}",
        )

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
            request, outcome["response"], response, body, headers, capabilities, state,
            where=f"{name} step {number}",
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
        *, where: str,
    ) -> None:
        """Check *response* to *request* against the fixture's *expected* response.

        *where* names the fixture and step, such as "health step 1", for a
        warning's text.
        """
        label = f"{request['method']} {request['path']}"
        self.assertEqual(response.status, expected["status"], f"{label}: {body[:500]!r}")
        if expected.get("status_only"):
            # An HTTP stack may refuse the framing before the receiver sees
            # the request, so the status is all a client can rely on.
            return
        if media_type(response) == "application/json":
            # A session read must name each member once in every object.
            # Every other JSON answer, error envelopes included, should
            # (RFC 8259, section 4), so a repeat there is only a warning.
            session_read = (
                request["method"] == "GET"
                and response.status == 200
                and _SESSION_READ.fullmatch(request["path"]) is not None
            )
            problems = []
            try:
                repeats = repeated_names(body.decode("utf-8"))
            except ValueError:
                problems.append(f"an application/json answer that is not JSON: {body[:200]!r}")
            else:
                if repeats:
                    problems.append(f"a JSON answer repeats a name: {repeats!r} in {body[:200]!r}")
            for problem in problems:
                if session_read:
                    self.fail(f"{label}: {problem}")
                warnings.warn(f"{where}: {label}: {problem}", ContractWarning, stacklevel=2)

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
            texts = [line for line in body.decode("utf-8").split("\n") if line.strip()]
            lines = [json.loads(text) for text in texts]
            # Every stored line reads back whole: the three event fields,
            # and one value for each name in every object.
            for text, line in zip(texts, lines):
                self.assertEqual(repeated_names(text), [], f"{label}: {text[:200]!r}")
                self.assertTrue(
                    isinstance(line, dict) and all(name in line for name in _EVENT_FIELDS),
                    f"{label}: a line without {', '.join(_EVENT_FIELDS)}: {text[:200]!r}",
                )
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

    def run_server_fixture(self, fixture: dict) -> None:
        """Run *fixture* against agent-strace server, which must give no ContractWarning.

        agent-strace server names each member once in every JSON answer, so
        the run records each ContractWarning, even where warnings are
        ignored, and fails on any. Where the filters make one an error, the
        step fails where it is raised instead.

        start_server swaps sys.stderr for a buffer until the test's cleanups
        run, so a warning shown during the run would be lost. The run records
        every other warning too, and shows it once stderr is back.
        """
        with warnings.catch_warnings(record=True) as caught:
            # Cleanups run last first, so this one runs after start_server's.
            self.addCleanup(_show_other_warnings, caught)
            if not contract_warnings_raise():
                warnings.simplefilter("always", ContractWarning)
            self.run_fixture(fixture)
        found = [str(w.message) for w in caught if issubclass(w.category, ContractWarning)]
        if found:
            self.fail("agent-strace server gave a ContractWarning:\n" + "\n".join(found))


def _show_other_warnings(caught: list) -> None:
    """Show each recorded warning in *caught* that is not a ContractWarning."""
    for warning in caught:
        if not issubclass(warning.category, ContractWarning):
            warnings.warn_explicit(
                warning.message, warning.category, warning.filename, warning.lineno,
                source=warning.source,
            )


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
            self.run_server_fixture(fixture)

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

# The contract fields: the top-level names in the manifest's contract_fields,
# one list for a session body and an event line.
_CONTRACT_FIELDS = frozenset(MANIFEST["contract_fields"])
# A case variant compares ASCII letters only: A-Z read as a-z, nothing else.
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
# The code points with the Unicode White_Space property.
_WHITE_SPACE = frozenset(
    [chr(code) for code in range(0x09, 0x0E)]
    + [" ", "\x85", "\xa0", "\u1680"]
    + [chr(code) for code in range(0x2000, 0x200B)]
    + ["\u2028", "\u2029", "\u202f", "\u205f", "\u3000"]
)
_SESSION_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_EVENT_FIELDS = ("event_type", "event_id", "timestamp")
_STEP_KINDS = frozenset({"create", "update", "line"})


class _Members(list):
    """The (name, value) pairs of one JSON object in order, a repeated name kept."""


def repeated_names(text: str) -> list[tuple[tuple, list]]:
    """Return each name that an object in the JSON *text* repeats, at any depth.

    Each item is the name's path from the top, such as ("data", "tool_name"),
    and its values in order.
    """
    found = []
    stack = [((), json.loads(text, object_pairs_hook=_Members))]
    while stack:
        path, value = stack.pop()
        if isinstance(value, _Members):
            values: dict[str, list] = {}
            for name, item in value:
                values.setdefault(name, []).append(item)
                stack.append(((*path, name), item))
            found.extend(
                ((*path, name), items) for name, items in values.items() if len(items) > 1
            )
        elif isinstance(value, list):
            stack.extend(((*path, index), item) for index, item in enumerate(value))
    return found


def is_case_variant(name: str) -> bool:
    """Whether *name* is not a contract field but is one once A-Z are read as a-z."""
    return name not in _CONTRACT_FIELDS and name.translate(_ASCII_LOWER) in _CONTRACT_FIELDS


def is_refusable_tenant_id(value: object) -> bool:
    """Whether *value* is a tenant_id that a receiver may refuse.

    That is a string of more than 256 Unicode code points, one with a
    character of general category Cc, or one of only Unicode White_Space
    characters. An empty tenant_id is no tenant.
    """
    return isinstance(value, str) and value != "" and (
        len(value) > 256
        or any(unicodedata.category(char) == "Cc" for char in value)
        or all(char in _WHITE_SPACE for char in value)
    )


def refusals_for(text: str, *, line: bool) -> set[str]:
    """Return the names from the manifest's optional_refusals that apply to *text*.

    *text* is one JSON object: a POST /sessions body, or with *line* one
    POST /events line.
    """
    found = set()
    if repeated_names(text):
        found.add("repeated-name")
    document = json.loads(text)
    if any(name.startswith("_") for name in document):
        found.add("reserved-name")
    if any(is_case_variant(name) for name in document):
        found.add("case-variant-name")
    if is_refusable_tenant_id(document.get("tenant_id")):
        found.add("invalid-tenant-id")
    if line and not all(name in document for name in ("event_id", "timestamp")):
        found.add("missing-event-field")
    return found


def _read_back_matcher(value):
    """Return the matcher for a stored JSON *value*: a repeated name as one of its values."""
    if isinstance(value, _Members):
        grouped: dict[str, list] = {}
        for name, item in value:
            grouped.setdefault(name, []).append(item)
        return {
            name: (
                {"$type": "string", "$pattern": f"^({'|'.join(items)})$"}
                if len(items) > 1 else _read_back_matcher(items[0])
            )
            for name, items in grouped.items()
        }
    if isinstance(value, list):
        return [_read_back_matcher(item) for item in value]
    return value


def read_back(text: str, *, line: bool, base: dict | None = None) -> dict:
    """Return the matcher for what a receiver that stores *text* reads back.

    *text* is a POST /sessions body, or with *line* one POST /events line.
    Each contract field reads back as sent, and a repeated name as exactly
    one of its values. A name a receiver may keep or drop is left out, but
    the field a case variant differs from stays absent unless it was sent.
    A line's missing event_id or timestamp reads back filled in. *base* is
    the matcher for the session that *text* updates.
    """
    top = _read_back_matcher(json.loads(text, object_pairs_hook=_Members))
    expected = dict(base or {})
    expected.update({name: value for name, value in top.items() if name in _CONTRACT_FIELDS})
    for name in top:
        if is_case_variant(name):
            expected.setdefault(name.translate(_ASCII_LOWER), _ABSENT)
    if line:
        expected.setdefault("event_id", {"$type": "string"})
        expected.setdefault("timestamp", {"$type": "number"})
    return expected


def _json_as_sent(value) -> str:
    """Return JSON for a value parsed with _Members, each repeated name kept."""
    if isinstance(value, _Members):
        return "{" + ",".join(f"{json.dumps(name)}:{_json_as_sent(item)}" for name, item in value) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_json_as_sent(item) for item in value) + "]"
    return json.dumps(value)


def _fold_case(document: dict) -> dict:
    """Return *document* with each case variant read as its contract field, the last kept."""
    return {
        (name.translate(_ASCII_LOWER) if is_case_variant(name) else name): value
        for name, value in document.items()
    }


class _FakeStoreReceiver(ReceiverUnderTest):
    """A receiver that keeps sessions and events in memory, for the may_refuse fixtures.

    With *refuses* it refuses every body or line that refusals_for names.
    Without it stores them, so that each line reads back whole: one value
    for each name, and an event_id or timestamp filled in when the line had
    none. Either way it refuses a line without event_type, which it has
    nothing to fill in for. *quirk* names one way it breaks the contract,
    which a fixture must catch (see TestOptionalRefusals.MISTAKES).
    """

    def __init__(self, port: int, refuses: bool, quirk: str | None) -> None:
        super().__init__(port)
        self.refuses = refuses
        self.quirk = quirk
        self.lock = threading.Lock()
        self.sessions: dict[str, dict] = {}
        self.events: dict[str, list[str]] = {}
        # Each body stored for a session, as it was sent.
        self.bodies: dict[str, list[str]] = {}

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

    def has_session(self, session_id: str) -> bool:
        with self.lock:
            return session_id in self.sessions

    def store_session(self, document: dict, text: str) -> None:
        with self.lock:
            self.sessions.setdefault(document["session_id"], {}).update(document)
            self.events.setdefault(document["session_id"], [])
            self.bodies.setdefault(document["session_id"], []).append(text)

    def session_as_sent(self, session_id: str) -> str:
        """Return every member of each body stored for *session_id*, in order, as one object."""
        with self.lock:
            texts = list(self.bodies.get(session_id, []))
            meta = dict(self.sessions[session_id])
        if not texts:
            return json.dumps(meta)
        members = [pair for text in texts for pair in json.loads(text, object_pairs_hook=_Members)]
        return _json_as_sent(_Members(members))

    def store_line(self, session_id: str, text: str) -> None:
        """Keep *text* as the line GET /sessions/<id>/events answers."""
        with self.lock:
            self.sessions.setdefault(session_id, {"session_id": session_id})
            self.events.setdefault(session_id, []).append(text)

    def clear_lines(self, session_id: str) -> None:
        with self.lock:
            self.events[session_id] = []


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
        receiver, quirk = self.receiver, self.receiver.quirk
        if segments == ["sessions"]:
            with receiver.lock:
                ids = list(receiver.sessions)
                metas = [dict(receiver.sessions[session_id]) for session_id in ids]
            if quirk in ("stores-raw-bodies", "lists-raw-bodies"):
                listed = ",".join(receiver.session_as_sent(session_id) for session_id in ids)
                self.answer(200, f"[{listed}]".encode("utf-8"))
            else:
                self.answer_json(200, metas)
            return
        found = segments[0] == "sessions" and (
            len(segments) == 2 or (len(segments) == 3 and segments[2] == "events")
        )
        with self.receiver.lock:
            meta = self.receiver.sessions.get(segments[1]) if found else None
            lines = list(self.receiver.events.get(segments[1], [])) if found else []
        if meta is None:
            self.fail(404, "not_found", "not found")
        elif len(segments) == 2 and quirk in ("stores-raw-bodies", "reads-raw-bodies"):
            self.answer(200, receiver.session_as_sent(segments[1]).encode("utf-8"))
        elif len(segments) == 2:
            self.answer_json(200, meta)
        else:
            body = "".join(line + "\n" for line in lines)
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
        receiver, quirk = self.receiver, self.receiver.quirk
        if receiver.refuses and refusals_for(text, line=False):
            if quirk == "refused-body-stored" or (
                quirk == "refused-update-applied" and receiver.has_session(document["session_id"])
            ):
                receiver.store_session(document, text)
            code = SESSION_UNREADABLE if quirk == "refused-body-wrong-code" else "invalid_request"
            self.fail(400, code, "this receiver refuses the body")
            return
        if quirk == "folds-case":
            document = _fold_case(document)
        if quirk != "stored-body-lost":
            receiver.store_session(document, text)
        self.answer_json(200, {"session_id": document["session_id"], "status": "ok"})

    def post_events(self, text: str) -> None:
        receiver, quirk = self.receiver, self.receiver.quirk
        checked = []
        for number, line in enumerate(text.split("\n"), start=1):
            line = line.strip(" \t\r")
            if line:
                checked.append((number, *self.check_line(line)))
        if quirk == "refuses-whole-batch" and any(code for _, code, _, _ in checked):
            checked = [(number, "invalid_event", None, None) for number, *_ in checked]
        accepted, refused = 0, []
        for number, code, session_id, stored in checked:
            if stored is not None:
                receiver.store_line(session_id, stored)
            if not code:
                accepted += 1
                continue
            refused.append({"line": number, "code": code})
            if quirk == "refusal-clears-session" and session_id is not None:
                receiver.clear_lines(session_id)
        answer = {"accepted": accepted, "errors": len(refused)}
        if refused:
            answer["refused"] = refused
        self.answer_json(202 if refused else 200, answer)

    def check_line(self, line: str) -> tuple[str, str | None, str | None]:
        """Return a line's refusal code or "", its session, and the text to store, if any."""
        try:
            event = json.loads(line)
        except ValueError:
            return "invalid_json", None, None
        if not isinstance(event, dict):
            return "not_an_object", None, None
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
            return "invalid_session_id", None, None
        quirk = self.receiver.quirk
        if quirk == "stores-raw-lines":
            # Stores and serves each line as it was sent.
            return "", session_id, line
        if "event_type" not in event:
            return "invalid_event", session_id, None
        if self.receiver.refuses and refusals_for(line, line=True):
            code = "invalid_json" if quirk == "refused-line-wrong-code" else "invalid_event"
            return code, session_id, line if quirk == "refused-line-stored" else None
        if quirk == "stored-line-lost":
            return "", session_id, None
        if quirk == "folds-case":
            event = _fold_case(event)
        event.setdefault("event_id", secrets.token_hex(6))
        event.setdefault("timestamp", time.time())
        return "", session_id, json.dumps(event)


def _optional_fixtures() -> list[dict]:
    return [fixture for fixture in load_fixtures() if "may_refuse" in fixture]


def _outcome_steps(fixture: dict) -> list[tuple[int, dict]]:
    """Return each step with outcomes and its number from 1."""
    return [
        (number, step)
        for number, step in enumerate(fixture["steps"], start=1)
        if "outcomes" in step
    ]


def _only_step(fixture: dict, number: int) -> dict:
    """Return *fixture* with step *number* as its only step with outcomes."""
    steps = [
        step for index, step in enumerate(fixture["steps"], start=1)
        if "outcomes" not in step or index == number
    ]
    return dict(fixture, steps=steps)


def _sent(request: dict) -> list[str]:
    """Return the JSON texts a request sends: its body, or each of its NDJSON lines."""
    body = request_body(request).decode("utf-8")
    if request["path"] == "/sessions":
        return [body]
    return [line for line in body.split("\n") if line]


def _written(request: dict) -> tuple[str, str]:
    """Return the session a step's request writes, and the path that reads it back."""
    if request["path"] == "/sessions":
        session_id = json.loads(_sent(request)[0])["session_id"]
        return session_id, f"/sessions/{session_id}"
    (session_id,) = {json.loads(line)["session_id"] for line in _sent(request)}
    return session_id, f"/sessions/{session_id}/events"


def _created(fixture: dict, number: int) -> str | None:
    """Return the body that created the session step *number* updates, or None for a create."""
    request = fixture["steps"][number - 1]["request"]
    session_id, _ = _written(request)
    for step in fixture["steps"][:number - 1]:
        earlier = step.get("request", {})
        if (
            "response" in step
            and earlier.get("method") == "POST"
            and earlier.get("path") == "/sessions"
            and _written(earlier)[0] == session_id
        ):
            return _sent(earlier)[0]
    return None


def _step_kind(fixture: dict, number: int) -> str:
    """Return what step *number* of *fixture* sends: "create", "update" or "line"."""
    if fixture["steps"][number - 1]["request"]["path"] == "/events":
        return "line"
    return "update" if _created(fixture, number) is not None else "create"


class TestOptionalRefusals(unittest.TestCase):
    """A may_refuse fixture passes whether the receiver refuses or stores, and catches mistakes."""

    # What agent-strace server does at each step with outcomes. It keeps
    # refusing a bad tenant_id, and storing what it stores today.
    SERVER_OUTCOMES = {
        "post-sessions-repeated-name": ["stored", "stored", "stored"],
        "post-events-repeated-name": ["stored", "stored"],
        "post-sessions-reserved-name": ["stored", "stored"],
        "post-events-reserved-name": ["stored"],
        "post-sessions-case-variant-name": ["stored", "stored", "stored"],
        "post-events-case-variant-name": ["stored", "stored"],
        "post-sessions-invalid-tenant-id": ["refused", "refused", "refused", "refused"],
        "post-events-invalid-tenant-id": ["refused", "refused", "refused"],
        # It fills in an event_id it makes, or the time it stores the line.
        "post-events-missing-event-field": ["stored", "stored"],
    }

    # A broken receiver: whether it refuses, and the steps that must catch
    # it. Each (kinds, fixtures) pair selects the steps of those kinds in
    # those fixtures, or in every fixture for None.
    MISTAKES = {
        # A refused body that is stored anyway, or refused with another code.
        "refused-body-stored": (True, [({"create", "update"}, None)]),
        "refused-body-wrong-code": (True, [({"create", "update"}, None)]),
        # A refused update that is applied anyway.
        "refused-update-applied": (True, [({"update"}, None)]),
        # A body answered as stored that is not.
        "stored-body-lost": (False, [({"create", "update"}, None)]),
        "refused-line-stored": (True, [({"line"}, None)]),
        "refused-line-wrong-code": (True, [({"line"}, None)]),
        "stored-line-lost": (False, [({"line"}, None)]),
        # A batch refused whole for one line, and a refusal that drops the
        # session's other lines.
        "refuses-whole-batch": (True, [({"line"}, None)]),
        "refusal-clears-session": (True, [({"line"}, None)]),
        # A store that binds a case variant to its contract field.
        "folds-case": (False, [(_STEP_KINDS, {"post-sessions-case-variant-name",
                                              "post-events-case-variant-name"})]),
        # Lines read back with a name twice, or without event_id or
        # timestamp.
        "stores-raw-lines": (False, [({"line"}, {"post-events-repeated-name",
                                                 "post-events-missing-event-field"})]),
        # A session stored as its bodies were sent: it reads back and lists
        # every member of every body, so a body's repeated name, and each
        # name an update sends again, appear twice. Then the same mistake
        # in only GET /sessions/<id>, and in only GET /sessions.
        "stores-raw-bodies": (False, [({"create", "update"}, {"post-sessions-repeated-name"}),
                                      ({"update"}, None)]),
        "reads-raw-bodies": (False, [({"create", "update"}, {"post-sessions-repeated-name"}),
                                     ({"update"}, None)]),
        "lists-raw-bodies": (False, [({"create", "update"}, {"post-sessions-repeated-name"}),
                                     ({"update"}, None)]),
    }

    def run_quietly(self, fixture: dict, start=None) -> list[str]:
        """Run *fixture* and return its outcomes; the first failing step raises."""
        # A case that is not running does not catch failures in subTest.
        case = CollectorContractTest("run_fixture")
        self.addCleanup(case.doCleanups)
        return case.run_fixture(fixture, start=start)

    def fixture(self, name: str) -> dict:
        return json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))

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
        # In a create, an update and a line for each rule, except the event
        # fields, which only a line has.
        kinds: dict[str, set[str]] = {}
        for fixture in _optional_fixtures():
            for number, _ in _outcome_steps(fixture):
                kinds.setdefault(fixture["may_refuse"], set()).add(_step_kind(fixture, number))
        self.assertEqual(kinds, {
            "repeated-name": _STEP_KINDS,
            "reserved-name": _STEP_KINDS,
            "case-variant-name": _STEP_KINDS,
            "invalid-tenant-id": _STEP_KINDS,
            "missing-event-field": {"line"},
        })
        self.assertEqual(set(kinds), set(MANIFEST["optional_refusals"]))

    def test_each_step_sends_only_what_its_fixture_names(self):
        for fixture in _optional_fixtures():
            for number, step in _outcome_steps(fixture):
                with self.subTest(fixture=fixture["name"], step=number):
                    request = step["request"]
                    sent = _sent(request)
                    if request["path"] == "/sessions":
                        self.assertEqual(
                            [refusals_for(text, line=False) for text in sent],
                            [{fixture["may_refuse"]}],
                        )
                        continue
                    # Exactly one line has the shape, after a valid line, so
                    # a receiver that refuses the batch fails.
                    shapes = [
                        index for index, text in enumerate(sent, start=1)
                        if refusals_for(text, line=True)
                    ]
                    self.assertEqual(len(shapes), 1)
                    self.assertGreater(shapes[0], 1)
                    self.assertEqual(
                        refusals_for(sent[shapes[0] - 1], line=True), {fixture["may_refuse"]}
                    )
                    for text in sent:
                        self.assertIn("event_type", json.loads(text))

    def test_each_then_step_reads_what_its_step_wrote(self):
        # Each step with outcomes writes its own session, and both of its
        # outcomes read that session back, so a refusal that stored anyway
        # or a store that lost the line shows in that step.
        for fixture in _optional_fixtures():
            written = []
            for number, step in _outcome_steps(fixture):
                session_id, path = _written(step["request"])
                written.append(session_id)
                for name in _OUTCOMES:
                    then = step["outcomes"][name]["then"]
                    # A stored body is also read in the GET /sessions list.
                    listed = name == "stored" and step["request"]["path"] == "/sessions"
                    with self.subTest(fixture=fixture["name"], step=number, outcome=name):
                        self.assertEqual({then_step["request"]["method"] for then_step in then},
                                         {"GET"})
                        self.assertEqual([then_step["request"]["path"] for then_step in then],
                                         [path, "/sessions"] if listed else [path])
            self.assertEqual(len(written), len(set(written)), fixture["name"])

    def test_each_then_step_reads_back_what_its_step_sent(self):
        # A store reads back each contract field as sent. A refusal leaves
        # the session as it was: none after a create, the created one after
        # an update, and only the batch's other lines after a line.
        not_found = {"status": 404, "json": {"error": {"code": "not_found",
                                                       "message": {"$type": "string"}}}}
        for fixture in _optional_fixtures():
            for number, step in _outcome_steps(fixture):
                with self.subTest(fixture=fixture["name"], step=number):
                    request = step["request"]
                    sent = _sent(request)
                    get = {"method": "GET", "path": _written(request)[1]}
                    if request["path"] == "/events":
                        stored = {"status": 200, "ndjson": [
                            read_back(text, line=True) for text in sent
                        ]}
                        refused = {"status": 200, "ndjson": [
                            read_back(text, line=True) for text in sent
                            if not refusals_for(text, line=True)
                        ]}
                    else:
                        created = _created(fixture, number)
                        before = None if created is None else read_back(created, line=False)
                        stored = {"status": 200,
                                  "json": read_back(sent[0], line=False, base=before)}
                        refused = not_found if before is None else {"status": 200, "json": before}
                    # A stored body is also listed, by name only once: the
                    # runner checks every JSON answer for repeated names.
                    listed = [] if request["path"] == "/events" else [{
                        "request": {"method": "GET", "path": "/sessions"},
                        "response": {"status": 200, "json": {"$type": "array"}},
                    }]
                    self.assertEqual(
                        step["outcomes"]["stored"]["then"],
                        [{"request": get, "response": stored}, *listed],
                    )
                    self.assertEqual(
                        step["outcomes"]["refused"]["then"], [{"request": get, "response": refused}]
                    )

    def test_a_repeated_name_is_tested_at_the_top_and_nested(self):
        # Each repeat is of distinct plain strings, so the pattern that
        # matches either one needs no escapes.
        depths: dict[str, set[bool]] = {}
        for fixture in _optional_fixtures():
            if fixture["may_refuse"] != "repeated-name":
                continue
            for number, step in _outcome_steps(fixture):
                with self.subTest(fixture=fixture["name"], step=number):
                    ((path, values),) = [
                        repeat for text in _sent(step["request"]) for repeat in repeated_names(text)
                    ]
                    self.assertEqual(len(set(values)), len(values))
                    for value in values:
                        self.assertRegex(value, r"^[a-z0-9-]+$")
                    depths.setdefault(step["request"]["path"], set()).add(len(path) > 1)
        self.assertEqual(depths, {"/sessions": {False, True}, "/events": {False, True}})

    def test_a_refusal_looks_as_the_contract_says(self):
        # A refused body: 400 invalid_request. A refused line: 202, counted
        # in errors and listed by its line as invalid_event, with the
        # batch's other lines accepted. A stored body or batch: 200.
        for fixture in _optional_fixtures():
            for number, step in _outcome_steps(fixture):
                with self.subTest(fixture=fixture["name"], step=number):
                    request = step["request"]
                    stored, refused = (step["outcomes"][name]["response"] for name in _OUTCOMES)
                    self.assertEqual(request["method"], "POST")
                    sent = _sent(request)
                    if request["path"] == "/sessions":
                        session_id = json.loads(sent[0])["session_id"]
                        self.assertEqual(
                            stored, {"status": 200, "json": {"session_id": session_id,
                                                             "status": "ok"}}
                        )
                        self.assertEqual(refused, {"status": 400, "json": {"error": {
                            "code": "invalid_request", "message": {"$type": "string"}}}})
                        continue
                    self.assertEqual(request["path"], "/events")
                    (shape,) = [
                        index for index, text in enumerate(sent, start=1)
                        if refusals_for(text, line=True)
                    ]
                    self.assertEqual(
                        stored, {"status": 200, "json": {"accepted": len(sent), "errors": 0}}
                    )
                    self.assertEqual(refused, {"status": 202, "json": {
                        "accepted": len(sent) - 1, "errors": 1,
                        "refused": [{"line": shape, "code": "invalid_event"}]}})

    def test_a_line_without_event_type_is_always_refused(self):
        fixture = self.fixture("post-events-no-event-type")
        self.assertNotIn("may_refuse", fixture)
        self.assertNotIn("requires", fixture)
        self.assertIn("post-events-no-event-type.json", MANIFEST["fixtures"])
        self.assertEqual(_outcome_steps(fixture), [])
        create, sent, read = fixture["steps"]
        lines = sent["request"]["ndjson"]
        self.assertEqual(["event_type" in line for line in lines], [True, False])
        self.assertEqual(refusals_for(json.dumps(lines[0]), line=True), set())
        self.assertEqual(sent["response"], {"status": 202, "json": {
            "accepted": 1, "errors": 1, "refused": [{"line": 2, "code": "invalid_event"}]}})
        self.assertEqual(read["request"], {"method": "GET", "path": _written(sent["request"])[1]})
        self.assertEqual(read["response"], {
            "status": 200, "ndjson": [read_back(json.dumps(lines[0]), line=True)]
        })
        self.assertIn(
            "Lines are refused when they are not a JSON object or have no `event_type`,",
            self.section("POST /events", "###"),
        )

    def test_agent_strace_server_takes_the_pinned_outcomes(self):
        fixtures = _optional_fixtures()
        self.assertEqual(set(self.SERVER_OUTCOMES), {fixture["name"] for fixture in fixtures})
        for fixture in fixtures:
            with self.subTest(fixture=fixture["name"]):
                self.assertEqual(self.run_quietly(fixture), self.SERVER_OUTCOMES[fixture["name"]])

    def test_every_fixture_passes_on_a_receiver_that_refuses_and_one_that_stores(self):
        required = self.fixture("post-events-no-event-type")
        for refuses, outcome in ((True, "refused"), (False, "stored")):
            def start(test, refuses=refuses):
                return _FakeStoreReceiver.start(test, refuses)

            for fixture in _optional_fixtures():
                with self.subTest(fixture=fixture["name"], outcome=outcome):
                    taken = self.run_quietly(fixture, start=start)
                    self.assertEqual(taken, [outcome] * len(_outcome_steps(fixture)))
            with self.subTest(fixture=required["name"], outcome=outcome):
                self.assertEqual(self.run_quietly(required, start=start), [])

    def test_each_outcome_step_fails_on_each_mistake_it_must_catch(self):
        # Each step runs alone, so one step's failure cannot hide another's.
        caught = set()
        for quirk, (refuses, selection) in self.MISTAKES.items():
            def start(test, refuses=refuses, quirk=quirk):
                return _FakeStoreReceiver.start(test, refuses, quirk)

            selected = [
                (fixture, number)
                for fixture in _optional_fixtures()
                for number, _ in _outcome_steps(fixture)
                if any(
                    _step_kind(fixture, number) in kinds
                    and (names is None or fixture["name"] in names)
                    for kinds, names in selection
                )
            ]
            self.assertTrue(selected, quirk)
            for fixture, number in selected:
                with self.subTest(quirk=quirk, fixture=fixture["name"], step=number):
                    with self.assertRaises(AssertionError):
                        self.run_quietly(_only_step(fixture, number), start=start)
                    caught.add((fixture["name"], number))
        self.assertEqual(caught, {
            (fixture["name"], number)
            for fixture in _optional_fixtures()
            for number, _ in _outcome_steps(fixture)
        })

    def test_a_receiver_that_stores_lines_as_sent_fails_only_where_they_do_not_read_back(self):
        def start(test):
            return _FakeStoreReceiver.start(test, False, "stores-raw-lines")

        _, [(_, must_fail)] = self.MISTAKES["stores-raw-lines"]
        for fixture in _optional_fixtures():
            if fixture["name"] in must_fail:
                continue
            with self.subTest(fixture=fixture["name"]):
                self.assertEqual(
                    self.run_quietly(fixture, start=start),
                    ["stored"] * len(_outcome_steps(fixture)),
                )
        with self.assertRaises(AssertionError):
            self.run_quietly(self.fixture("post-events-no-event-type"), start=start)

    def test_a_receiver_that_stores_bodies_as_sent_fails_only_where_they_repeat_a_name(self):
        # Each step that MISTAKES does not select for the quirk stores, as on
        # a receiver that keeps one value for each name.
        for quirk in ("stores-raw-bodies", "reads-raw-bodies", "lists-raw-bodies"):
            def start(test, quirk=quirk):
                return _FakeStoreReceiver.start(test, False, quirk)

            _, selection = self.MISTAKES[quirk]
            for fixture in _optional_fixtures():
                for number, _ in _outcome_steps(fixture):
                    if any(
                        _step_kind(fixture, number) in kinds
                        and (names is None or fixture["name"] in names)
                        for kinds, names in selection
                    ):
                        continue
                    with self.subTest(quirk=quirk, fixture=fixture["name"], step=number):
                        self.assertEqual(
                            self.run_quietly(_only_step(fixture, number), start=start), ["stored"]
                        )

    # Fields that TraceEvent, SessionMeta, trace schema v1 or the Session
    # fields table gained after contract_fields was fixed for v1. They are
    # not contract fields, so their case variants stay unknown names.
    FIELDS_AFTER_V1 = frozenset({"inventory_digest"})

    def test_contract_fields_are_fixed_for_v1(self):
        listed = MANIFEST["contract_fields"]
        self.assertEqual(listed, sorted(set(listed)))
        self.assertEqual(len(listed), 36)
        for field in listed:
            self.assertRegex(field, r"^[a-z_]+$")
        text = CONTRACT_DOC.read_text(encoding="utf-8")
        session_fields = text.split("\n## Session fields\n", 1)[1].split("\n## ", 1)[0]
        contract = set(re.findall(r"^\| `([a-z_]+)` \| (?:string|boolean) \|", session_fields, re.M))
        self.assertTrue(contract)
        models = {
            field.name for model in (TraceEvent, SessionMeta) for field in dataclasses.fields(model)
        }
        schemas = ROOT / "src" / "agent_trace" / "schemas" / "trace" / "v1"
        named = set()
        for name in ("meta.schema.json", "event.schema.json"):
            named |= set(json.loads((schemas / name).read_text(encoding="utf-8"))["properties"])
        # Every listed name is still a field, in the dataclasses and in the
        # schemas.
        for fields in (models | contract | {"seq"}, named | contract | {"seq"}):
            self.assertLessEqual(set(listed), fields)
        # A field added since then, to either, goes in FIELDS_AFTER_V1, not
        # in contract_fields, which stays as it is for v1.
        self.assertEqual(
            (models | named | contract | {"seq"}) - set(listed), set(self.FIELDS_AFTER_V1),
            "a field added after v1 is not a contract field: add it to FIELDS_AFTER_V1",
        )
        # Not the counts that GET /sessions/<id> computes, nor a name of
        # another request or of an answer.
        for name in ("event_count", "max_seq", "status", "code", "line", "accepted",
                     "device_code", "user_code"):
            self.assertNotIn(name, listed)

    def test_a_case_variant_compares_ascii_letters_only(self):
        line = {"event_type": "tool_call", "timestamp": 1767225601, "event_id": "e1",
                "session_id": "s", "data": {}}
        for document, is_line, found in (
            ({"session_id": "s", "TOTAL_TOKENS": 1}, False, {"case-variant-name"}),
            ({"session_id": "s", "TENANT_ID": "t"}, False, {"case-variant-name"}),
            ({"session_id": "s", "Event_Type": "tool_call"}, False, {"case-variant-name"}),
            ({**line, "Agent_Name": "a"}, True, {"case-variant-name"}),
            ({**line, "SEQ": 1}, True, {"case-variant-name"}),
            # Names that are not contract fields in any case.
            ({"session_id": "s", "EVENT_COUNT": 1, "Max_Seq": 1}, False, set()),
            ({"session_id": "s", "STATUS": "ok", "Device_Code": "d"}, False, set()),
            # U+212A KELVIN SIGN and U+017F LATIN SMALL LETTER LONG S are not
            # ASCII letters, though Unicode case mapping links them to k and s.
            ({"session_id": "s", "total_to\u212aens": 1}, False, set()),
            ({"session_id": "s", "\u017fession_id": "x"}, False, set()),
            ({"session_id": "s", "tenant_id": "t", "agent_name": "a"}, False, set()),
            ({**line, "tool_name": "Bash"}, True, set()),
        ):
            with self.subTest(names=sorted(document)):
                self.assertEqual(refusals_for(json.dumps(document), line=is_line), found)

    def test_repeated_names_count_at_any_depth(self):
        self.assertEqual(repeated_names('{"a":1,"b":{"c":[{"d":1,"d":2}]}}'),
                         [(("b", "c", 0, "d"), [1, 2])])
        self.assertEqual(repeated_names('{"a":1,"a":1}'), [(("a",), [1, 1])])
        self.assertEqual(repeated_names('{"a":{"b":1},"c":{"b":1}}'), [])

    def test_read_back_is_what_a_store_keeps(self):
        either = {"$type": "string", "$pattern": "^(a-1|a-2)$"}
        self.assertEqual(
            read_back('{"session_id":"s","agent_name":"a-1","agent_name":"a-2","_x":1,'
                      '"Event_Type":"t","attribution":{"user":"a-1","user":"a-2"}}', line=False),
            {"session_id": "s", "agent_name": either, "attribution": {"user": either},
             "event_type": _ABSENT},
        )
        self.assertEqual(
            read_back('{"session_id":"s","tenant_id":"t-1","TENANT_ID":"t-2"}', line=False),
            {"session_id": "s", "tenant_id": "t-1"},
        )
        self.assertEqual(
            read_back('{"session_id":"s","agent_name":"b","TENANT_ID":"t-2"}', line=False,
                      base={"session_id": "s", "agent_name": "a", "tenant_id": "t-1"}),
            {"session_id": "s", "agent_name": "b", "tenant_id": "t-1"},
        )
        self.assertEqual(
            read_back('{"event_type":"x","session_id":"s","data":{}}', line=True),
            {"event_type": "x", "session_id": "s", "data": {},
             "event_id": {"$type": "string"}, "timestamp": {"$type": "number"}},
        )

    def test_tenant_ids_a_receiver_may_refuse(self):
        for value, refusable in (
            ("x" * 256, False), ("x" * 257, True), ("x" * 256 + " ", True),
            # Code points, not UTF-16 code units: U+1F600 is one.
            ("\U0001f600" * 256, False), ("\U0001f600" * 257, True),
            ("", False), (" team ", False), ("t\xe9am", False),
            ("te\x1bam", True), ("te\nam", True), ("\x7f", True), ("\x9f", True),
            ("   ", True), ("\u3000", True), ("\x85", True), ("\u00a0\u00a0", True),
            ("\u2028", True),
            # A bidirectional control is category Cf, not Cc.
            ("te\u202eam", False),
            (None, False), (7, False),
        ):
            with self.subTest(value=value):
                self.assertIs(is_refusable_tenant_id(value), refusable)

    def test_white_space_is_the_unicode_white_space_property(self):
        # Python's str.isspace() also matches U+001C-U+001F, which have no
        # White_Space property but are control characters.
        everything = (chr(code) for code in range(0x110000))
        spaces = {char for char in everything if char.isspace()}
        self.assertEqual(_WHITE_SPACE, spaces - {chr(code) for code in range(0x1C, 0x20)})

    def test_agent_strace_server_does_what_the_docs_say(self):
        # The tenant_id, _unknown_fields and fill-in rules that the
        # "What agent-strace server implements" section and server.md state.
        port = start_server(self)
        headers = [(CONTRACT_HEADER, "1"), ("Authorization", f"Bearer {CREDENTIAL}")]

        def post(path: str, data, content_type: str = "application/json"):
            text = data if isinstance(data, str) else json.dumps(data)
            response, body = send(
                port, "POST", path, headers + [("Content-Type", content_type)], text.encode()
            )
            return response.status, json.loads(body)

        def get(path: str):
            response, body = send(port, "GET", path, headers, None)
            return response.status, body.decode("utf-8")

        def line(session_id: str, **fields) -> str:
            event = {"event_type": "tool_call", "timestamp": 1767225601, "event_id": "e1",
                     "session_id": session_id, "data": {}, **fields}
            return json.dumps(event) + "\n"

        for number, (tenant, kept) in enumerate((
            ("x" * 256 + " ", "x" * 256), (" " + "x" * 256, "x" * 256),
            ("\tteam\t", "team"), ("te\u202eam", "te\u202eam"),
            ("x" * 257, None), ("\u3000", None), ("\x85", None), ("\x1c", None),
            ("te\x1bam", None),
        ), start=1):
            with self.subTest(tenant=tenant[:20]):
                status, _ = post("/sessions", {"session_id": f"s{number}",
                                               "started_at": 1767225600, "tenant_id": tenant})
                self.assertEqual(status, 200 if kept is not None else 400)
                if kept is not None:
                    self.assertEqual(json.loads(get(f"/sessions/s{number}")[1])["tenant_id"], kept)
                post("/sessions", {"session_id": f"e{number}", "started_at": 1767225600})
                status, answer = post("/events", line(f"e{number}", tenant_id=tenant),
                                      "application/x-ndjson")
                self.assertEqual(answer["errors"], 0 if kept is not None else 1)
                stored = [json.loads(text) for text in get(f"/sessions/e{number}/events")[1].split("\n") if text]
                self.assertEqual([event.get("tenant_id") for event in stored],
                                 [kept] if kept is not None else [])

        status, answer = post("/sessions", {"session_id": "u1", "started_at": 1767225600,
                                            "_unknown_fields": {"a": 1}})
        self.assertEqual((status, answer["error"]["message"]),
                         (400, "_unknown_fields is a reserved key"))
        self.assertEqual(get("/sessions/u1")[0], 404)
        self.assertEqual(post("/sessions", {"session_id": "u2", "started_at": 1767225600})[0], 200)
        self.assertEqual(post("/sessions", {"session_id": "u2", "_unknown_fields": {"a": 1}})[0], 200)
        self.assertNotIn("_unknown_fields", json.loads(get("/sessions/u2")[1]))
        self.assertEqual(post("/events", line("u2", _unknown_fields={"a": 1}),
                              "application/x-ndjson")[1]["errors"], 0)
        self.assertEqual(json.loads(get("/sessions/u2/events")[1])["_unknown_fields"], {"a": 1})

        post("/sessions", {"session_id": "f1", "started_at": 1767225600})
        sent = line("f1")
        partial = json.loads(sent)
        del partial["event_id"], partial["timestamp"]
        self.assertEqual(post("/events", json.dumps(partial) + "\n",
                              "application/x-ndjson")[1]["errors"], 0)
        (stored,) = [
            json.loads(text) for text in get("/sessions/f1/events")[1].split("\n") if text
        ]
        self.assertRegex(stored["event_id"], r"^[0-9a-f]{12}$")
        self.assertIsInstance(stored["timestamp"], float)

    def contract_text(self) -> str:
        return " ".join(CONTRACT_DOC.read_text(encoding="utf-8").split())

    def section(self, heading: str, level: str = "##") -> str:
        """Return the text under *heading*, up to the next heading at *level*, on one line."""
        return self.contract_text().split(f" {level} {heading} ", 1)[1].split(f" {level} ", 1)[0]

    def test_docs_say_what_a_receiver_may_refuse(self):
        section = self.section("Bodies and lines a receiver may refuse")
        for words in (
            "This section is about a `POST /sessions` body, for a create or an update, and a"
            " `POST /events` line.",
            "A receiver may refuse a body or line that repeats a member name in any object, has"
            " a top-level name starting with `_` (reserved for receivers), or has a top-level"
            " name that differs from a contract field only in ASCII letter case: 400"
            " `invalid_request` for a body, or a refused line counted in `errors`.",
            "- a `tenant_id` of more than 256 Unicode code points, with a character of general"
            " category Cc, or of only Unicode White_Space characters;",
            "- a line without `event_id` or `timestamp`.",
            "A line without `event_type` is always refused",
            "A client does not send them. One that gets such a refusal does not resend the body"
            " or line, as for any other `invalid_request` or `invalid_event`.",
            "- **Repeats a member name in any object:** the body or line, or an object at any"
            " depth inside it, names one member twice.",
            "- **Contract field:** a name in the manifest's `contract_fields`, the same list for"
            " a body and a line: the event and session metadata fields of [trace schema"
            " v1](trace-schema.md), the [contract session fields](#session-fields), and `seq`."
            " These are the fields a receiver stores from a body or line. The list leaves out"
            " `event_count` and `max_seq`, which `GET /sessions/<id>` computes and a body cannot"
            " set, and the names of other requests and of answers, such as `device_code` or"
            " `accepted`, which are not fields of a session or event. The list is fixed for"
            " version 1: a field that version 1 gains later is not on it, so a name that differs"
            " from that field only in case stays a name the receiver does not know.",
            "- **Differs only in ASCII letter case:** the name is not a contract field, but is"
            " one once each ASCII letter `A` to `Z` in it is read as `a` to `z`. No other"
            " code point counts as another case of a letter.",
            "- **Unicode code points:** the length counts code points, not UTF-16 code units or"
            " UTF-8 bytes,",
            "- **General category Cc:** U+0000 to U+001F and U+007F to U+009F.",
            "- **Unicode White_Space characters:** U+0009 to U+000D, U+0020, U+0085, U+00A0,"
            " U+1680, U+2000 to U+200A, U+2028, U+2029, U+202F, U+205F and U+3000.",
            "A refused body changes nothing: a refused create leaves no session, and a refused"
            " update leaves the session as it was. A refused line is not stored, and `refused`"
            " lists it with the code `invalid_event`; the other lines of its batch are stored"
            " or refused on their own.",
            "A receiver may instead store any of these, but what it stores reads back with one"
            " value for each name, as [GET /sessions/<id>](#get-sessions_1) and [GET"
            " /sessions/<id>/events](#get-sessionsevents) say, and each line it stores also with"
            " `event_type`, `event_id` and `timestamp`. So it keeps one value of a repeated name,"
            " and fills in a missing `event_id` or `timestamp`.",
            "A name that differs from a contract field only in case is kept apart from that"
            " field, or dropped.",
            "Every other field a receiver does not know is still accepted",
            "[RFC 8259, section 4](https://www.rfc-editor.org/rfc/rfc8259#section-4)",
            "a receiver may keep fields of its own under `_`",
            "some stores bind column names without regard to case",
            "where a control character can change what is shown.",
        ):
            with self.subTest(words=words[:50]):
                self.assertIn(words, section)
        self.assertNotIn("does not rely on either", section)

    def test_docs_give_each_refusal_a_reason(self):
        section = self.section("Bodies and lines a receiver may refuse")
        reasons = section.split(" Why a receiver may refuse each one: ", 1)[1]
        for name in (
            "**Repeated name:**", "**Name starting with `_`:**", "**Case variant:**",
            "**Long `tenant_id`:**", "**Control character in `tenant_id`:**",
            "**`tenant_id` of only white space:**", "**Line without `event_id` or `timestamp`:**",
        ):
            with self.subTest(reason=name):
                self.assertIn(f"- {name} ", reasons)

    def test_docs_say_v1_lets_a_receiver_refuse_these_with_existing_codes(self):
        link = "[Bodies and lines a receiver may refuse](#bodies-and-lines-a-receiver-may-refuse)"
        self.assertIn(
            f"- Version 1 may also let a receiver refuse the bodies and lines in {link}, with an"
            " existing code: `invalid_request` for a body and `invalid_event` for a line.",
            self.section("Version"),
        )
        self.assertIn(
            "- Version 1 may also require a receiver that stores a body or line that repeats a"
            " name to read it back with one of its values, as [GET /sessions/<id>](#get-sessions_1)"
            " and [GET /sessions/<id>/events](#get-sessionsevents) say. RFC 8259 asks this of the"
            " names in a JSON object, and I-JSON (RFC 7493) requires it of its messages.",
            self.section("Version"),
        )
        text = CONTRACT_DOC.read_text(encoding="utf-8")
        (invalid_request,) = re.findall(r"^\| `invalid_request` \| 400 \|.*$", text, re.M)
        (invalid_event,) = re.findall(r"^\| `invalid_event` \| .*$", text, re.M)
        for row in (invalid_request, invalid_event):
            with self.subTest(row=row[:30]):
                self.assertIn(link, row)

    def test_docs_say_v1_may_require_refusing_or_filling_in_a_line(self):
        # The required post-events-no-event-type fixture and the read-back
        # check on every stored line are v1 rules, not optional refusals.
        version = self.section("Version")
        self.assertIn(
            "- Version 1 may also require a receiver to refuse, or fill in, a line that [trace"
            " schema v1](trace-schema.md) already makes invalid, such as one without"
            " `event_type`, which every receiver refuses. [GET /sessions/<id>/events]"
            "(#get-sessionsevents) says what each stored line has, and [POST /events]"
            "(#post-events) which lines are refused.",
            version,
        )
        self.assertIn(
            "A client sends `event_type`, `event_id` and `timestamp` on every line.", version
        )
        self.assertIn("post-events-no-event-type.json", MANIFEST["fixtures"])
        self.assertNotIn("post-events-no-event-type.json", MANIFEST["may_refuse_fixtures"])
        schema = ROOT / "src" / "agent_trace" / "schemas" / "trace" / "v1" / "event.schema.json"
        required = json.loads(schema.read_text(encoding="utf-8"))["required"]
        for field in _EVENT_FIELDS:
            with self.subTest(field=field):
                self.assertIn(field, required)

    def test_docs_say_a_stored_line_reads_back_whole(self):
        self.assertIn(
            "Each line has `event_type`, `event_id` and `timestamp`, and one value for each"
            " name in every object. A receiver never adds content a client did not send, so a"
            " session uploaded with only metadata comes back with only metadata. The one"
            " exception: a receiver that stores a line without `event_id` or `timestamp`"
            " fills in the missing field",
            self.section("GET /sessions/<id>/events", "###"),
        )

    def test_docs_say_a_session_read_names_each_member_once(self):
        # MUST for a session read, SHOULD for every other JSON answer.
        self.assertIn(
            "- A session read names each member once in every object: the answers of `GET"
            " /sessions` and `GET /sessions/<id>`, and every line of `GET /sessions/<id>/events`."
            " Every other JSON answer, error envelopes included, should too ([RFC 8259, section"
            " 4](https://www.rfc-editor.org/rfc/rfc8259#section-4)).",
            self.section("Transport"),
        )
        self.assertIn(
            "Like every JSON answer, the envelope should name each member once in every object"
            " (see [Transport](#transport)).",
            self.section("Errors"),
        )

    def test_docs_say_how_a_contract_warning_shows_up(self):
        text = " ".join(CONTRACT_DOC.read_text(encoding="utf-8").split())
        for words in (
            "In this runner, a warning from step 3 above is a Python warning of class"
            " `ContractWarning`, a `UserWarning` defined in that file. Its text names the fixture,"
            " the step and the request, such as `get-session-not-found step 1: GET"
            " /sessions/contract-missing: a JSON answer repeats a name: ...`. By default a warning"
            " never fails a step, though the step's other checks still apply. The `agent-strace"
            " server` run records them, even where warnings are ignored, and fails if it gets one,"
            " since that server names each member once in every JSON answer. A run that does not"
            " record them shows them as Python shows any warning: unittest prints each one on"
            " stderr.",
            "To make them errors, put both `tests` and `src` on `PYTHONPATH`. Python reads `-W`"
            " before it adds site-packages to its path, so the class, and the `agent_trace` package"
            " it imports, must come from there, even after `pip install -e .`. A step then fails"
            " where its warning is raised, in the `agent-strace server` run too:",
            "PYTHONPATH=tests:src python -W error::test_collector_contract.ContractWarning \\ -m"
            " unittest discover -s tests -p 'test_collector_contract.py' -v",
            "Without both on `PYTHONPATH`, Python prints `Invalid -W option ignored: invalid module"
            " name: 'test_collector_contract'`, and the warnings stay warnings.",
        ):
            with self.subTest(words=words[:50]):
                self.assertIn(words, text)
        readme = " ".join((FIXTURE_DIR.parent / "README.md").read_text(encoding="utf-8").split())
        self.assertIn(
            "A JSON answer other than a session read that repeats a name, or is not JSON, gives a"
            " `ContractWarning` there, not a failure, though the step's other checks still apply;",
            readme,
        )
        self.assertTrue(issubclass(ContractWarning, UserWarning))

    def test_docs_say_a_stored_session_names_each_member_once(self):
        self.assertIn(
            "Each session names each member once in every object, as in [GET"
            " /sessions/<id>](#get-sessions_1).",
            self.section("GET /sessions", "###"),
        )
        self.assertIn(
            "The answer names each member once in every object. A receiver that stores a body"
            " that repeats a name keeps one of its values",
            self.section("GET /sessions/<id>", "###"),
        )

    def test_the_manifest_and_readme_say_what_the_section_says(self):
        readme = " ".join((FIXTURE_DIR.parent / "README.md").read_text(encoding="utf-8").split())
        rows = dict(re.findall(r"\| `([a-z0-9-]+)` \| (.*?) \|", readme))
        meanings = MANIFEST["optional_refusals"]
        for name, words in (
            ("repeated-name", "in any object"),
            ("case-variant-name", "only in ASCII letter case"),
            ("invalid-tenant-id", "more than 256 Unicode code points"),
            ("invalid-tenant-id", "general category Cc"),
            ("invalid-tenant-id", "only Unicode White_Space characters"),
            ("missing-event-field", "without event_id or timestamp"),
        ):
            with self.subTest(refusal=name, words=words):
                self.assertIn(words, meanings[name])
                self.assertIn(words.replace("event_id", "`event_id`").replace(
                    "timestamp", "`timestamp`"), rows[name])
        self.assertIn(
            "A `POST /events` step sends a valid line before the one with the shape, so a"
            " receiver must refuse that line, not the batch.",
            readme,
        )

    def test_docs_still_accept_every_other_unknown_field(self):
        self.assertIn(
            "A field the receiver does not know is accepted; a receiver may keep or drop it."
            " The only names a receiver may refuse instead are those in [Bodies and lines a"
            " receiver may refuse](#bodies-and-lines-a-receiver-may-refuse).",
            self.section("POST /sessions", "###"),
        )

    def test_docs_say_what_agent_strace_server_refuses(self):
        section = self.contract_text().split(" ## What agent-strace server implements ", 1)[1]
        server = " ".join((ROOT / "docs" / "server.md").read_text(encoding="utf-8").split())
        for doc, words in (
            (section, "it refuses three: a create that names `_unknown_fields`, a line without"
                      " `event_type`, and a bad `tenant_id`."),
            (section, "It measures a `tenant_id` after trimming white space from both ends, and"
                      " stores the trimmed value."),
            (server, "Of those, this collector refuses a bad `tenant_id`, a line without"
                     " `event_type`, and on a create the name `_unknown_fields`. That create"
                     " gets 400 `_unknown_fields is a reserved key`."),
            (server, "It measures a `tenant_id` after trimming white space from both ends, as"
                     " Python's `str.strip()` does, and stores the trimmed value."),
            (server, "It refuses one that is then empty, has more than 256 Unicode code points or"
                     " holds a character of Unicode category Cc, so `\"x\" * 256 + \" \"` is"
                     " stored as 256 Unicode code points and `\"\\tteam\\t\"` as `team`."),
            (server, "has more than 256 Unicode code points or holds a character of Unicode"
                     " category Cc | `invalid_event` |"),
            (section, "and refuses U+3000 or U+0085 alone."),
        ):
            with self.subTest(words=words[:50]):
                self.assertIn(words, doc)

    def test_docs_describe_may_refuse_and_outcomes(self):
        section = self.section("Conformance fixtures")
        for words in (
            "| `optional_refusals` |",
            "| `contract_fields` |",
            "| `fixtures` | The fixture files that steps 1 to 5 below run |",
            "| `may_refuse_fixtures` | The fixture files with `may_refuse`, which need step 6"
            " too. A runner without step 6 reads only `fixtures` |",
            "The fixtures with `may_refuse` are in `v1/may-refuse/`.",
            "A fixture may also have `may_refuse`: a name from `optional_refusals`. Such a"
            " fixture is listed in `may_refuse_fixtures`, not `fixtures`.",
            "have `outcomes` in place of `response`: `stored` and `refused`",
            "6. For a step with `outcomes`, steps 3 to 5 use the `response` of the outcome"
            " whose `status` is the response's; a status that neither has fails the step.",
            "Only the fixtures in `may_refuse_fixtures` have such steps, so a runner without"
            " this step reads only `fixtures` and never meets one.",
            "such as `2.1`",
            "Each line must also have `event_type`, `event_id` and `timestamp`, and name no"
            " member twice in any object.",
            "- A `200` answer to `GET /sessions` or `GET /sessions/<id>`, with or without one"
            " trailing `/`, is JSON that names no member twice in any object, whether or not the"
            " step gives `json`. Any other `application/json` answer that repeats a name, or is not"
            " JSON, gets a warning, not a failure, though the step's other checks still apply. So"
            " does a JSON answer to `GET /sessions/<id>/events`, which answers NDJSON whose lines"
            " the check above covers.",
            "| `contract_fields` | The [contract fields](#bodies-and-lines-a-receiver-may-refuse),"
            " sorted and fixed for version 1:",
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
        may_refuse = sorted(
            path.relative_to(FIXTURE_DIR).as_posix()
            for path in (FIXTURE_DIR / "may-refuse").glob("*.json")
        )
        self.assertEqual(sorted(MANIFEST["may_refuse_fixtures"]), may_refuse)
        everything = sorted(
            path.relative_to(FIXTURE_DIR).as_posix()
            for path in FIXTURE_DIR.rglob("*") if path.is_file()
        )
        self.assertEqual(everything, sorted(["manifest.json", *fixture_paths()]))
        self.assertEqual(len(set(fixture_paths())), len(fixture_paths()))

    def test_this_file_holds_only_ascii(self):
        # So no invisible character, such as U+202E or U+2028, hides in a
        # string: each non-ASCII character is written as an escape.
        text = Path(__file__).read_text(encoding="utf-8")
        self.assertEqual([char for char in text if ord(char) > 127], [])

    def test_a_runner_without_outcomes_can_run_every_fixture_in_fixtures(self):
        # A v1 runner written before outcomes reads only fixtures, so none of
        # them may have a step it cannot run.
        for name in MANIFEST["fixtures"]:
            fixture = json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))
            with self.subTest(fixture=name):
                self.assertNotIn("may_refuse", fixture)
                for step in fixture["steps"]:
                    self.assertLessEqual(set(step), _STEP_KEYS | {"user", "wait"})
        for name in MANIFEST["may_refuse_fixtures"]:
            fixture = json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))
            with self.subTest(fixture=name):
                self.assertIn("may_refuse", fixture)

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
        for path_name, fixture in zip(fixture_paths(), load_fixtures(), strict=True):
            with self.subTest(fixture=path_name):
                self.assertLessEqual(set(fixture), _FIXTURE_KEYS)
                folder = "may-refuse/" if "may_refuse" in fixture else ""
                self.assertEqual(f"{folder}{fixture['name']}.json", path_name)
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
        # One tenant rule, one rule for a line without seq and one for a line
        # without event_type: no receiver may opt out of any of them.
        for name in (
            "post-sessions-tenant-conflict", "post-events-without-seq",
            "post-events-no-event-type",
        ):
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


class _NdjsonStub(BaseHTTPRequestHandler):
    """Answers GET /<name> with the NDJSON line LINES names, and the contract headers."""

    LINES = {
        "whole": '{"event_type":"tool_call","event_id":"e1","timestamp":1,"data":{"a":1}}',
        "repeated": '{"event_type":"tool_call","event_id":"e1","timestamp":1,"data":{"a":1,"a":2}}',
        "no-timestamp": '{"event_type":"tool_call","event_id":"e1","data":{"a":1}}',
        "no-event-id": '{"event_type":"tool_call","timestamp":1,"data":{"a":1}}',
        "no-event-type": '{"event_id":"e1","timestamp":1,"data":{"a":1}}',
    }

    def log_message(self, fmt, *args):  # noqa: ANN001
        pass

    def do_GET(self):
        body = (self.LINES[self.path.strip("/")] + "\n").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Content-Length", str(len(body)))
        self.send_header(REQUEST_ID_HEADER, "receiver-made-0001")
        self.send_header(CONTRACT_HEADER, str(CONTRACT_VERSION))
        self.end_headers()
        self.wfile.write(body)


class _JsonStub(BaseHTTPRequestHandler):
    """Answers each (method, path) in BODIES with its status and JSON body, and the contract headers."""

    _ENVELOPE = '{"error":{"code":"not_found","message":"m",%s"request_id":"receiver-made-0001"}}'
    BODIES = {
        # Session reads.
        ("GET", "/sessions/whole"): (200, '{"session_id":"s","attribution":{"user":"u"}}'),
        ("GET", "/sessions/whole-list"): (200, '[{"session_id":"s"},{"session_id":"t"}]'),
        ("GET", "/sessions/repeated"): (200, '{"session_id":"s","agent_name":"a","agent_name":"b"}'),
        ("GET", "/sessions/nested"): (200, '{"session_id":"s","attribution":{"user":"u","user":"v"}}'),
        ("GET", "/sessions"): (200, '[{"session_id":"s"},{"session_id":"t","session_id":"t"}]'),
        ("GET", "/sessions/not-json"): (200, "{"),
        # A receiver treats one trailing / as absent (see Transport).
        ("GET", "/sessions/repeated/"): (200, '{"session_id":"s","agent_name":"a","agent_name":"b"}'),
        # Answers that are not session reads: an error envelope, even from a
        # session's path, another GET and a POST answer.
        ("GET", "/sessions/whole-error"): (404, _ENVELOPE % ""),
        ("GET", "/sessions/in-an-error"): (404, _ENVELOPE % '"message":"n",'),
        ("GET", "/health"): (200, '{"status":"ok","status":"ok"}'),
        ("GET", "/not-json"): (200, "{"),
        # A session's events are NDJSON lines, which the NDJSON check covers,
        # so a JSON answer there is not a session read.
        ("GET", "/sessions/s/events"): (200, '{"session_id":"s","session_id":"s"}'),
        # Nor is any status but 200.
        ("GET", "/sessions/partial"): (206, '{"session_id":"s","session_id":"s"}'),
        ("POST", "/sessions"): (200, '{"session_id":"s","status":"ok","status":"ok"}'),
    }

    def log_message(self, fmt, *args):  # noqa: ANN001
        pass

    def answer(self, method: str) -> None:
        status, text = self.BODIES[(method, self.path)]
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header(REQUEST_ID_HEADER, "receiver-made-0001")
        self.send_header(CONTRACT_HEADER, str(CONTRACT_VERSION))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer("GET")

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.answer("POST")


class TestReadBackRule(unittest.TestCase):
    """The runner checks that every NDJSON line reads back whole, and that a session read
    names each member once. Any other JSON answer gets a warning, not a failure, though the
    step's other checks still apply."""

    def test_only_a_session_read_fails_on_a_repeated_name(self):
        server = HTTPServer(("127.0.0.1", 0), _JsonStub)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        case = CollectorContractTest("test_health")
        # What the runner does with each answer, and the words it must use.
        # Listed here, not in the stub, so a dropped body fails.
        def repeats(found):
            return f"a JSON answer repeats a name: {found!r} in "

        not_json = "an application/json answer that is not JSON: "
        expected = {
            ("GET", "/sessions/whole"): ("passes", None),
            ("GET", "/sessions/whole-list"): ("passes", None),
            ("GET", "/sessions/repeated"): ("fails", repeats([(("agent_name",), ["a", "b"])])),
            ("GET", "/sessions/nested"): ("fails", repeats([(("attribution", "user"), ["u", "v"])])),
            ("GET", "/sessions"): ("fails", repeats([((1, "session_id"), ["t", "t"])])),
            ("GET", "/sessions/not-json"): ("fails", not_json),
            ("GET", "/sessions/repeated/"): ("fails", repeats([(("agent_name",), ["a", "b"])])),
            ("GET", "/sessions/whole-error"): ("passes", None),
            # Every other JSON answer should name each member once, so a
            # repeat there warns and the step passes.
            ("GET", "/sessions/in-an-error"): ("warns", repeats([(("error", "message"), ["m", "n"])])),
            ("GET", "/health"): ("warns", repeats([(("status",), ["ok", "ok"])])),
            ("GET", "/not-json"): ("warns", not_json),
            ("GET", "/sessions/s/events"): ("warns", repeats([(("session_id",), ["s", "s"])])),
            ("GET", "/sessions/partial"): ("warns", repeats([(("session_id",), ["s", "s"])])),
            ("POST", "/sessions"): ("warns", repeats([(("status",), ["ok", "ok"])])),
        }
        self.assertEqual(set(_JsonStub.BODIES), set(expected))
        for (method, path), (outcome, words) in expected.items():
            status, _ = _JsonStub.BODIES[(method, path)]
            request = {"method": method, "path": path}
            if method == "POST":
                request["json"] = {"session_id": "s", "started_at": 1767225600}
            # The step names no json matcher, so only the runner's own rules
            # can fail it.
            step = {"request": request, "response": {"status": status}}
            with self.subTest(method=method, path=path):
                run = lambda step=step: case.run_step(  # noqa: E731
                    "f", 1, step, server.server_address[1], capabilities=frozenset()
                )
                if outcome == "fails":
                    # Fails on that rule itself, not on any other.
                    with self.assertRaisesRegex(AssertionError, re.escape(words)):
                        run()
                elif outcome == "warns":
                    # Named by the fixture and step, then the request.
                    with self.assertWarnsRegex(
                        ContractWarning, "^" + re.escape(f"f step 1: {method} {path}: {words}")
                    ):
                        run()
                else:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        run()
                    self.assertEqual(
                        [w for w in caught if issubclass(w.category, ContractWarning)], []
                    )

    def test_each_warning_names_its_fixture_and_step(self):
        server = HTTPServer(("127.0.0.1", 0), _JsonStub)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        # The stub names status twice in its answers to GET /health and
        # POST /sessions, and answers GET /sessions/whole whole.
        health = {"request": {"method": "GET", "path": "/health"}, "response": {"status": 200}}
        fixture = {"name": "two-warnings", "steps": [
            {"request": {"method": "GET", "path": "/sessions/whole"}, "response": {"status": 200}},
            health,
            {"request": {"method": "POST", "path": "/sessions",
                         "json": {"session_id": "s", "started_at": 1767225600}},
             "outcomes": {"stored": {"response": {"status": 200}, "then": [health]},
                          "refused": {"response": {"status": 400}, "then": []}}},
        ]}
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            taken = CollectorContractTest("test_health").run_fixture(
                fixture, capabilities=frozenset(),
                start=lambda test: ReceiverUnderTest(server.server_address[1]),
            )
        self.assertEqual(taken, ["stored"])
        self.assertEqual(
            [str(w.message).split(": a JSON answer")[0] for w in caught
             if issubclass(w.category, ContractWarning)],
            ["two-warnings step 2: GET /health", "two-warnings step 3: POST /sessions",
             "two-warnings step 3.1: GET /health"],
        )

    def test_the_server_run_fails_on_a_contract_warning(self):
        # A 404 envelope that names message twice only warns in step 3, so
        # get-session-not-found passes the runner. The agent-strace server
        # run fails on the warning under every filter. Where the filters make
        # it an error, the step fails where it is raised.
        def repeat_message(data, *args, **kwargs):
            text = finite_json_dumps(data, *args, **kwargs)
            if isinstance(data, dict) and isinstance(data.get("error"), dict):
                text = text.replace('"message": ', '"message": "first", "message": ', 1)
            return text

        warning = (
            "get-session-not-found step 1: GET /sessions/contract-missing: a JSON answer repeats"
            " a name: [(('error', 'message'), ['first',"
        )
        for action in ("default", "always", "once", "module", "ignore", "error"):
            with self.subTest(action=action):
                case = CollectorContractTest("test_get_session_not_found")
                result = unittest.TestResult()
                with mock.patch("agent_trace.server.finite_json_dumps", repeat_message), \
                        warnings.catch_warnings():
                    warnings.simplefilter(action)
                    case.run(result)
                if action == "error":
                    self.assertEqual(result.failures, [])
                    ((_, trace),) = result.errors
                    self.assertIn(f"ContractWarning: {warning}", trace)
                else:
                    self.assertEqual(result.errors, [])
                    ((_, trace),) = result.failures
                    self.assertIn("agent-strace server gave a ContractWarning:", trace)
                    self.assertIn(warning, trace)

    def test_the_documented_w_error_command_makes_a_contract_warning_an_error(self):
        # Start Python with the documented PYTHONPATH and -W, from the
        # repository root and with nothing else on PYTHONPATH. Python reads
        # -W before site-packages are on its path, so the option must work
        # from PYTHONPATH alone.
        found = re.search(
            r"```bash\nPYTHONPATH=(\S+) python -W (\S+) \\\n"
            r"  -m unittest discover -s tests -p 'test_collector_contract\.py' -v\n```\n",
            CONTRACT_DOC.read_text(encoding="utf-8"),
        )
        self.assertIsNotNone(found, "the documented -W error command")
        pythonpath, option = found.groups()
        env = _no_telemetry.without_telemetry(
            {**os.environ, "PYTHONPATH": pythonpath.replace(":", os.pathsep)}
        )
        code = (
            "import warnings\n"
            "import test_collector_contract as t\n"
            "try:\n"
            "    warnings.warn('x', t.ContractWarning)\n"
            "except t.ContractWarning:\n"
            "    print('an error')\n"
        )
        result = subprocess.run(
            [sys.executable, "-W", option, "-c", code], cwd=ROOT, env=env,
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual((result.stdout, result.stderr), ("an error\n", ""))

    def test_the_server_run_shows_other_warnings_on_stderr(self):
        # A real run: start_server swaps sys.stderr for a buffer until the
        # test's cleanups, so a warning shown during the run would be lost.
        real_send = send

        def warn_then_send(*args, **kwargs):
            warnings.warn("not a contract warning", RuntimeWarning)
            return real_send(*args, **kwargs)

        case = CollectorContractTest("test_health")
        result = unittest.TestResult()
        stderr = io.StringIO()
        with mock.patch(f"{__name__}.send", warn_then_send), mock.patch("sys.stderr", stderr), \
                warnings.catch_warnings():
            warnings.simplefilter("default")
            case.run(result)
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
        self.assertIn("RuntimeWarning: not a contract warning", stderr.getvalue())

    def test_only_a_whole_line_passes(self):
        server = HTTPServer(("127.0.0.1", 0), _NdjsonStub)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        case = CollectorContractTest("test_health")
        for name in _NdjsonStub.LINES:
            # The matcher names none of the checked fields, so only the
            # runner's own rule can fail the step.
            step = {"request": {"method": "GET", "path": f"/{name}"},
                    "response": {"status": 200, "ndjson": [{"data": {"a": {"$type": "integer"}}}]}}
            with self.subTest(line=name):
                run = lambda step=step: case.run_step(  # noqa: E731
                    "f", 1, step, server.server_address[1], capabilities=frozenset()
                )
                if name == "whole":
                    run()
                else:
                    with self.assertRaises(AssertionError):
                        run()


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
