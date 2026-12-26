"""Run the collector contract fixtures against ``agent-strace server``.

The fixtures in examples/collector-contract/v1/ are the language-neutral
contract (docs/collector-contract.md). Each one runs against a fresh server
started through the CLI with an auth key. A fixture marked ``pending``
describes behavior the server does not have yet; it is skipped with its
reason until the server implements it.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from agent_trace.cli import build_parser
from agent_trace.server import (
    CONTRACT_HEADER,
    CONTRACT_VERSION,
    ERROR_CODES,
    REFUSAL_CODES,
    REFUSED_LIMIT,
    REQUEST_ID_HEADER,
    SESSION_UNREADABLE,
    cmd_server,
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

_FIXTURE_KEYS = {"name", "summary", "requires", "pending", "steps"}
_STEP_KEYS = {"request", "response"}
_REQUEST_KEYS = {"method", "path", "headers", "json", "ndjson", "text"}
_RESPONSE_KEYS = {"status", "status_only", "headers", "json", "ndjson"}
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
    string), and a key whose value is {"$absent": true}, which the actual
    object must not have. An array must have the same length, matched item
    by item. Other values must be equal; numbers compare by value.
    """
    if isinstance(expected, dict) and "$type" in expected:
        problems = []
        if not _TYPES[expected["$type"]](actual):
            return [f"{where}: expected a {expected['$type']}, got {actual!r}"]
        pattern = expected.get("$pattern")
        if pattern is not None and not re.search(pattern, actual):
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


def request_headers(fixture: str, step: int, overrides: dict) -> list[tuple[str, str]]:
    """Return the header lines one step sends: the manifest's, then the step's.

    A step value of null leaves that header out, and a list sends one line
    for each item. {credential}, {fixture} and {step} in a value are
    replaced.
    """
    merged = {name.lower(): (name, value) for name, value in MANIFEST["request_headers"].items()}
    for name, value in overrides.items():
        merged[name.lower()] = (name, value)
    lines = []
    for name, value in merged.values():
        for item in value if isinstance(value, list) else [value]:
            if item is not None:
                lines.append(
                    (name, item.format(credential=CREDENTIAL, fixture=fixture, step=step))
                )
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


def request_body(request: dict) -> bytes | None:
    if "json" in request:
        return json.dumps(request["json"], separators=(",", ":")).encode("utf-8")
    if "ndjson" in request:
        return "".join(
            json.dumps(line, separators=(",", ":")) + "\n" for line in request["ndjson"]
        ).encode("utf-8")
    if "text" in request:
        return request["text"].encode("utf-8")
    return None


def media_type(response: http.client.HTTPResponse) -> str:
    return (response.getheader("Content-Type") or "").split(";")[0].strip().lower()


def start_server(test: unittest.TestCase) -> int:
    """Start ``agent-strace server`` with an auth key and return its port."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    args = build_parser().parse_args([
        "server", "--port", "0", "--host", "127.0.0.1",
        "--storage", tmp.name, "--auth-key", CREDENTIAL,
    ])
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


class CollectorContractTest(unittest.TestCase):
    """One test per fixture, added below."""

    maxDiff = None

    def run_fixture(self, fixture: dict, capabilities=SERVER_CAPABILITIES) -> None:
        missing = sorted(set(fixture.get("requires", [])) - set(capabilities))
        if missing:
            self.skipTest(f"needs {', '.join(missing)}, which this receiver does not have")
        if fixture.get("pending"):
            self.skipTest(f"pending: {fixture['pending']}")
        port = start_server(self)
        for number, step in enumerate(fixture["steps"], start=1):
            with self.subTest(step=number):
                self.run_step(fixture["name"], number, step, port, capabilities)

    def run_step(
        self, name: str, number: int, step: dict, port: int,
        capabilities=SERVER_CAPABILITIES,
    ) -> None:
        request, expected = step["request"], step["response"]
        headers = request_headers(name, number, request.get("headers", {}))
        response, body = send(
            port, request["method"], request["path"], headers, request_body(request)
        )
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
        self.assertRegex(ids[0], MANIFEST["request_id_pattern"])
        sent_ids = [v for k, v in headers if k.lower() == REQUEST_ID_HEADER.lower()]
        if (
            "echo-request-id" in capabilities
            and len(sent_ids) == 1
            and re.search(MANIFEST["request_id_pattern"], sent_ids[0])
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
            self.check_error(label, response, body)
        if "json" in expected:
            self.assertEqual(media_type(response), "application/json", label)
            self.assertEqual(match(expected["json"], json.loads(body)), [], label)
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

    def check_error(self, label: str, response, body: bytes) -> None:
        """Every error is the envelope, with a listed code for its status."""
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


def _add_fixture_tests() -> None:
    for fixture in load_fixtures():
        def test(self, fixture=fixture):
            self.run_fixture(fixture)

        test.__doc__ = fixture["summary"]
        setattr(
            CollectorContractTest,
            "test_" + fixture["name"].replace("-", "_"),
            test,
        )


_add_fixture_tests()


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
                self.assertTrue(fixture["steps"])
                for step in fixture["steps"]:
                    self.assertEqual(set(step), _STEP_KEYS)
                    request, response = step["request"], step["response"]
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
            if isinstance(step["response"].get("json"), dict)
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


if __name__ == "__main__":
    unittest.main()
