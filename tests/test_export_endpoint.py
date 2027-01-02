"""Tests for export --endpoint and --header.

Export checks both flags before it reads or writes anything, POSTs to the
OTLP traces URL that watch --stream-otlp uses, never follows a redirect,
counts any 2xx as success, and names only the collector's
scheme://host[:port] in its lines. The E numbers are the cases the fix was
reported with.
"""

from __future__ import annotations

import http
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import agent_trace
from agent_trace import http_post, otlp, watch
from agent_trace.otlp_proto import PROTOCOL_ENV_VARS, encode_trace_request
from agent_trace.anonymize import cmd_anonymize_export
from agent_trace.cli import build_parser, cmd_export
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

FORMATS = ("otlp", "otlp-genai", "temporal")
SECRET = "SECRET-SENTINEL"
TRACE_ID = "a" * 32
PARENT_SPAN_ID = "b" * 16
REDIRECT_NOTE = " (redirects are not followed; give the final URL)"
# Shown raw, this reason phrase sets the window title and clears the screen.
REASON = "Oops \x1b]0;PWNED-TITLE\x07\x1b[2J\x1b[31mRED\x1b[0m \x9b31m end"
REASON_SHOWN = "Oops \\x1b]0;PWNED-TITLE\\x07\\x1b[2J\\x1b[31mRED\\x1b[0m \\x9b31m end"
FORMATS_HINT = "use --format otlp, otlp-genai or temporal"
AGENT_ID = "foundry-agent-7"
NAME_RULE = "its name may only contain ASCII letters, digits and !#$%&'*+-.^_`|~"
VALUE_RULE = "its value must contain only printable ASCII"
# Variables that would send export --scores, --metrics or --backend somewhere.
_ROUTE_ENV = (
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_HOST",
)
DAY = 86400
SINCE_DAYS = "use a number of days as N or Nd, such as 7d"
TIME_BOUND = (
    "use a duration such as 7d or 12h, a date such as 2026-03-31, "
    "a time such as 2026-03-31T12:00:00Z, or Unix seconds"
)
# The flags that send export to --scores, --metrics or --backend, and the
# flag a refusal names for them.
SCORES_PATHS = (
    (("--metrics", "--backend", "otlp"), "--metrics"),
    (("--scores", "--backend", "langfuse"), "--scores"),
    (("--backend", "otlp"), "--backend"),
    (("--backend", "langfuse"), "--backend"),
    (("--scores",), "--scores"),
    (("--metrics",), "--metrics"),
    (("--metrics", "--scores"), "--scores"),
)


class _Request:
    def __init__(self, method: str, path: str, headers: list[tuple[str, str]], body: bytes):
        self.method = method
        self.path = path
        self.headers = headers
        self.body = body

    def header(self, name: str) -> list[str]:
        return [value for key, value in self.headers if key.lower() == name.lower()]


class _Collector(ThreadingHTTPServer):
    """Record every request and answer each POST with the next scripted reply.

    A reply is (status, body, hold). It waits up to *hold* seconds, or until
    ``release`` is set, before it is sent. A 3xx reply points Location at
    another host name for this server, so a followed redirect shows up as a
    GET. Each reply has the standard reason phrase, or ``reason`` when it is
    set.
    """

    daemon_threads = True
    block_on_close = False

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _CollectorHandler)
        self.lock = threading.Lock()
        self.requests: list[_Request] = []
        self.replies: list[tuple[int, bytes, float]] = []
        self.release = threading.Event()
        self.reason: str | None = None

    def handle_error(self, request, client_address) -> None:
        pass  # the client timed out and closed the connection

    def script(self, *replies: tuple[int, bytes, float]) -> None:
        with self.lock:
            self.requests.clear()
            self.replies[:] = replies
        self.release.clear()

    def received(self) -> list[_Request]:
        with self.lock:
            return list(self.requests)


class _CollectorHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        server = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        with server.lock:
            server.requests.append(_Request("POST", self.path, list(self.headers.items()), body))
            status, reply, hold = server.replies.pop(0) if server.replies else (200, b"", 0.0)
        if hold:
            server.release.wait(hold)
        self.send_response(status, server.reason)
        if 300 <= status < 400:
            self.send_header("Location", f"http://localhost:{server.server_address[1]}/landing")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def do_GET(self) -> None:  # noqa: N802
        with self.server.lock:
            self.server.requests.append(_Request("GET", self.path, list(self.headers.items()), b""))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


class _RefusingProxy(ThreadingHTTPServer):
    """An HTTPS proxy that answers every CONNECT with 403 and *reason*."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, reason: str) -> None:
        super().__init__(("127.0.0.1", 0), _RefusingProxyHandler)
        self.reason = reason

    def handle_error(self, request, client_address) -> None:
        pass  # the client closed the connection first


class _RefusingProxyHandler(BaseHTTPRequestHandler):
    def do_CONNECT(self) -> None:  # noqa: N802
        self.send_response(403, self.server.reason)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


def _tree(root: str) -> list[tuple[str, int]]:
    """Return every path under *root* with its size, to show nothing was written."""
    return sorted(
        (path.relative_to(root).as_posix(), path.stat().st_size if path.is_file() else -1)
        for path in Path(root).rglob("*")
    )


def _response(status: int) -> MagicMock:
    response = MagicMock()
    response.status = status
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    return response


def _spans(payload: dict) -> list[dict]:
    return [
        span
        for resource_spans in payload["resourceSpans"]
        for scope_spans in resource_spans["scopeSpans"]
        for span in scope_spans["spans"]
    ]


def _attribute(span: dict, key: str):
    """Return the string value of *span*'s attribute *key*, or None."""
    values = [a["value"]["stringValue"] for a in span.get("attributes", []) if a["key"] == key]
    if len(values) > 1:
        raise AssertionError(f"{key} is on {span['name']} {len(values)} times")
    return values[0] if values else None


def _agent_ids(payload: dict) -> list:
    """Return each span's gen_ai.agent.id, None where it has none."""
    return [_attribute(span, "gen_ai.agent.id") for span in _spans(payload)]


class _ExportCase(unittest.TestCase):
    """Run export in-process on a session with two events and a Temporal context."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = temp.name
        self.trace_dir = os.path.join(self.root, "traces")
        self.cwd = os.path.join(self.root, "cwd")
        os.makedirs(self.cwd)
        environ = patch.dict(os.environ, {"no_proxy": "*"})
        environ.start()
        self.addCleanup(environ.stop)
        for name in (*_ROUTE_ENV, *PROTOCOL_ENV_VARS, otlp.AGENT_ID_ENV):
            os.environ.pop(name, None)
        store = TraceStore(self.trace_dir)
        meta = SessionMeta(
            agent_name="probe", trace_id=TRACE_ID, parent_span_id=PARENT_SPAN_ID, trace_flags="01",
        )
        store.create_session(meta)
        for timestamp, event_type, data in (
            (1.0, EventType.SESSION_START, {}),
            (2.0, EventType.TOOL_CALL, {"tool_name": "Bash", "arguments": {"command": "ls"}}),
        ):
            store.append_event(meta.session_id, TraceEvent(
                event_type=event_type, session_id=meta.session_id, timestamp=timestamp, data=data,
            ))
        self.session_id = meta.session_id

    def export(self, *flags: str, session_id: str | None = None) -> tuple[int, str, str]:
        """Run ``agent-strace export`` in self.cwd and return (code, stdout, stderr).

        *session_id* defaults to the session setUp made. An empty one runs
        export without a session ID.
        """
        if session_id is None:
            session_id = self.session_id
        args = build_parser().parse_args([
            "--trace-dir", self.trace_dir, "export", *([session_id] if session_id else []), *flags,
        ])
        out, err = io.StringIO(), io.StringIO()
        previous = os.getcwd()
        os.chdir(self.cwd)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cmd_export(args)
        finally:
            os.chdir(previous)
        return code, out.getvalue(), err.getvalue()


class _CollectorCase(_ExportCase):
    """Export to a local collector."""

    def setUp(self) -> None:
        super().setUp()
        self.collector = _Collector()
        self.base = f"http://127.0.0.1:{self.collector.server_address[1]}"
        threading.Thread(
            target=self.collector.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        ).start()
        self.addCleanup(self.collector.server_close)
        self.addCleanup(self.collector.shutdown)
        self.addCleanup(self.collector.release.set)

    def send(
        self,
        fmt: str,
        *replies: tuple[int, bytes, float],
        endpoint: str | None = None,
        headers: tuple[str, ...] = ("X-Probe-Key: k",),
    ) -> tuple[int, str, str]:
        """Export *fmt* to the collector, which answers with *replies*."""
        self.collector.script(*replies)
        flags = ["--format", fmt, "--endpoint", self.base if endpoint is None else endpoint]
        for header in headers:
            flags += ["--header", header]
        return self.export(*flags)

    def failure(self, detail: str, endpoint: str | None = None) -> str:
        return f"OTLP export to {self.base if endpoint is None else endpoint} failed: {detail}\n"

    def assertRefused(self, flags: list[str], line: str, *, session_id: str | None = None) -> None:
        before = _tree(self.root)
        result = self.export(*flags, session_id=session_id)
        self.assertEqual(result, (1, "", line + "\n"))
        self.assertEqual(_tree(self.root), before)
        self.assertEqual(self.collector.received(), [])


class TestOtlpTracesUrl(unittest.TestCase):
    def test_rule(self):
        cases = {
            "http://h:4318": "http://h:4318/v1/traces",
            "http://h:4318/": "http://h:4318/v1/traces",
            "http://h:4318/v1/traces": "http://h:4318/v1/traces",
            "http://h:4318/v1/traces//": "http://h:4318/v1/traces",
            "https://h/api/public/otel": "https://h/api/public/otel/v1/traces",
            "https://h/ingest?team=a": "https://h/ingest/v1/traces?team=a",
            "https://h?team=a": "https://h/v1/traces?team=a",
            "https://h/base#frag": "https://h/base/v1/traces#frag",
            "https://h/?k=v#f": "https://h/v1/traces?k=v#f",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(http_post.otlp_traces_url(url), expected)

    def test_export_and_watch_use_the_same_rule(self):
        self.assertIs(otlp.otlp_traces_url, http_post.otlp_traces_url)
        self.assertIs(watch._otlp_traces_url, http_post.otlp_traces_url)


class TestParseHeader(unittest.TestCase):
    def test_name_and_value(self):
        cases = {
            "X-Probe-Key: k": ("X-Probe-Key", "k"),
            "  x-honeycomb-team :  two words  ": ("x-honeycomb-team", "two words"),
            "X-Url: http://a:b/c": ("X-Url", "http://a:b/c"),
            "X:v": ("X", "v"),
            "!#$%&'*+-.^_`|~09azAZ: ~": ("!#$%&'*+-.^_`|~09azAZ", "~"),
        }
        for header, expected in cases.items():
            with self.subTest(header=header):
                self.assertEqual(http_post.parse_header(header), expected)

    def test_reason_never_repeats_the_header(self):
        cases = (
            (f"Authorization {SECRET}", "it has no colon; give it as NAME: VALUE"),
            (f": {SECRET}", "its name is empty"),
            ("   : v", "its name is empty"),
            (f"X {SECRET}: v", NAME_RULE),
            (f"X\t{SECRET}: v", NAME_RULE),
            (f"X-Pr\u00f8be: {SECRET}", NAME_RULE),
            (f"X\x00{SECRET}: v", NAME_RULE),
            (f"{SECRET}:", "its value is empty"),
            (f"{SECRET}: \t ", "its value is empty"),
            (f"X-Probe-Key: a\n{SECRET}", VALUE_RULE),
            (f"X-Probe-Key: a\t{SECRET}", VALUE_RULE),
            (f"X-Probe-Key: {SECRET}\x7f", VALUE_RULE),
            (f"X-Probe-Key: {SECRET}\u2603", VALUE_RULE),
        )
        for header, reason in cases:
            with self.subTest(header=header):
                with self.assertRaises(ValueError) as caught:
                    http_post.parse_header(header)
                self.assertEqual(str(caught.exception), reason)


class TestRedirectHint(unittest.TestCase):
    def test_only_a_3xx_gets_the_note(self):
        cases = {
            300: REDIRECT_NOTE,
            301: REDIRECT_NOTE,
            308: REDIRECT_NOTE,
            399: REDIRECT_NOTE,
            400: "",
            404: "",
            500: "",
        }
        for code, note in cases.items():
            with self.subTest(code=code):
                error = urllib.error.HTTPError("http://h/x", code, "Reason", {}, None)
                self.addCleanup(error.close)
                self.assertEqual(http_post.redirect_hint(error), note)


class TestNoRedirectOpener(unittest.TestCase):
    def test_uses_a_proxy_from_the_environment(self):
        # urlopen sends through http_proxy and https_proxy, so the POSTs
        # moved off it must too. ProxyHandler reads the environment when
        # the opener is built.
        proxy = _Collector()
        threading.Thread(
            target=proxy.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        ).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
        url = "http://collector.invalid/v1/x"
        environ = {
            "http_proxy": proxy_url, "HTTP_PROXY": proxy_url, "no_proxy": "", "NO_PROXY": "",
        }
        with patch.dict(os.environ, environ):
            request = urllib.request.Request(url, data=b"{}", method="POST")
            with http_post.no_redirect_opener().open(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
        self.assertEqual(
            [(r.method, r.path, r.body) for r in proxy.received()], [("POST", url, b"{}")],
        )


class TestPostErrorDetail(unittest.TestCase):
    """The reason comes from a server or a proxy, so it is shown inert."""

    def _http_error(self, code, reason):
        exc = urllib.error.HTTPError("http://h/", code, reason, {}, None)
        self.addCleanup(exc.close)
        return exc

    def test_http_error_reason(self):
        for code, note in ((500, ""), (302, REDIRECT_NOTE)):
            with self.subTest(code=code):
                exc = self._http_error(code, f"{REASON}\nforged")
                self.assertEqual(
                    http_post.post_error_detail(exc),
                    f"HTTP Error {code}: {REASON_SHOWN}\\nforged{note}",
                )

    def test_url_error_reason(self):
        cases = (
            ("bad \x1b[2K\nforged", "bad \\x1b[2K\\nforged"),
            (OSError(f"Tunnel connection failed: 403 {REASON}"),
             f"Tunnel connection failed: 403 {REASON_SHOWN}"),
        )
        for reason, shown in cases:
            with self.subTest(reason=reason):
                exc = urllib.error.URLError(reason)
                self.assertEqual(http_post.post_error_detail(exc), shown)

    def test_printable_reason_is_unchanged(self):
        cases = (
            (self._http_error(404, "Not Found"), "HTTP Error 404: Not Found"),
            (self._http_error(503, "Busy: café → 日本"), "HTTP Error 503: Busy: café → 日本"),
            (urllib.error.URLError(ConnectionRefusedError(61, "Connection refused")),
             "[Errno 61] Connection refused"),
            (urllib.error.URLError("café → 日本"), "café → 日本"),
        )
        for exc, detail in cases:
            with self.subTest(detail=detail):
                self.assertEqual(http_post.post_error_detail(exc), detail)


class TestExportSends(_CollectorCase):
    def test_any_2xx_is_success(self):
        # E01 to E04. main exited 1 on 201 and 204, and otlp-genai printed
        # "Exported" before it did.
        for fmt in FORMATS:
            for status in (200, 201, 202, 204):
                with self.subTest(format=fmt, status=status):
                    result = self.send(fmt, (status, b"", 0.0))
                    self.assertEqual(
                        result, (0, "", f"Exported 2 events to {self.base} (HTTP {status})\n"),
                    )
                    [post] = self.collector.received()
                    self.assertEqual((post.method, post.path), ("POST", "/v1/traces"))
                    self.assertEqual(post.header("X-Probe-Key"), ["k"])
                    self.assertEqual(post.header("Content-Type"), ["application/json"])
                    spans = json.loads(post.body)["resourceSpans"][0]["scopeSpans"][0]["spans"]
                    self.assertTrue(spans)
                    if fmt == "temporal":
                        self.assertEqual(
                            (spans[0]["traceId"], spans[0]["parentSpanId"]),
                            (TRACE_ID, PARENT_SPAN_ID),
                        )
                    self.assertEqual(os.listdir(self.cwd), [])

    def test_traces_url(self):
        # E15 to E17. main appended /v1/traces to the whole URL, so it
        # POSTed /?api_key=k/v1/traces, /v1/traces/v1/traces and /base.
        cases = (
            ("", "/v1/traces"),
            ("/", "/v1/traces"),
            ("/v1/traces", "/v1/traces"),
            ("/v1/traces/", "/v1/traces"),
            ("/otlp", "/otlp/v1/traces"),
            ("/api/public/otel//", "/api/public/otel/v1/traces"),
            ("/?api_key=k", "/v1/traces?api_key=k"),
            ("/ingest?team=a&x=1", "/ingest/v1/traces?team=a&x=1"),
            ("?team=a", "/v1/traces?team=a"),
            ("/base#frag", "/base/v1/traces"),
        )
        for fmt in FORMATS:
            for suffix, path in cases:
                with self.subTest(format=fmt, endpoint=suffix):
                    code, _, err = self.send(fmt, (200, b"", 0.0), endpoint=self.base + suffix)
                    self.assertEqual((code, err), (0, f"Exported 2 events to {self.base} (HTTP 200)\n"))
                    self.assertEqual(
                        [(r.method, r.path) for r in self.collector.received()], [("POST", path)],
                    )

    def test_line_names_only_the_endpoint(self):
        # E15. main printed the whole URL, with the token in its query.
        endpoint = f"{self.base}/{SECRET}/x?api_key={SECRET}#{SECRET}"
        for fmt in FORMATS:
            with self.subTest(format=fmt):
                result = self.send(
                    fmt, (200, b"", 0.0), endpoint=endpoint, headers=(f"X-Probe-Key: {SECRET}",),
                )
                self.assertEqual(result, (0, "", f"Exported 2 events to {self.base} (HTTP 200)\n"))
                [post] = self.collector.received()
                self.assertEqual(post.path, f"/{SECRET}/x/v1/traces?api_key={SECRET}")
                self.assertEqual(post.header("X-Probe-Key"), [SECRET])

    def test_headers(self):
        # Spaces around the name and the value are dropped, and the value
        # keeps every colon after the first.
        headers = ("X-Api-Key :  key one  ", "x-honeycomb-team: abc", "X-Url: http://a:b/c")
        for fmt in FORMATS:
            with self.subTest(format=fmt):
                code, _, err = self.send(fmt, (202, b"", 0.0), headers=headers)
                self.assertEqual((code, err), (0, f"Exported 2 events to {self.base} (HTTP 202)\n"))
                [post] = self.collector.received()
                self.assertEqual(post.header("X-Api-Key"), ["key one"])
                self.assertEqual(post.header("X-Honeycomb-Team"), ["abc"])
                self.assertEqual(post.header("X-Url"), ["http://a:b/c"])


class TestExportProtocol(_CollectorCase):
    """--protocol, then the OTEL protocol variables, choose JSON or protobuf."""

    PROTOBUF = "application/x-protobuf"
    JSON = "application/json"

    def post(self, fmt: str, *flags: str, env: dict[str, str] | None = None):
        """Export *fmt* with *flags* and *env*; return the result and the one POST."""
        self.collector.script((200, b"", 0.0))
        with patch.dict(os.environ, env or {}):
            result = self.export("--format", fmt, "--endpoint", self.base, *flags)
        self.assertEqual(result, (0, "", f"Exported 2 events to {self.base} (HTTP 200)\n"))
        [post] = self.collector.received()
        self.assertEqual((post.method, post.path), ("POST", "/v1/traces"))
        return post

    def test_protobuf_is_the_json_payload_encoded(self):
        for fmt in FORMATS:
            with self.subTest(format=fmt):
                sent = self.post(fmt)
                self.assertEqual(sent.header("Content-Type"), [self.JSON])
                payload = json.loads(sent.body)
                self.assertEqual(self.post(fmt).body, sent.body)  # the same each time
                post = self.post(fmt, "--protocol", "http/protobuf", "--header", "X-Probe-Key: k")
                self.assertEqual(post.header("Content-Type"), [self.PROTOBUF])
                self.assertEqual(post.header("X-Probe-Key"), ["k"])
                self.assertEqual(post.body, encode_trace_request(payload))
                self.assertEqual(os.listdir(self.cwd), [])

    def test_flag_then_traces_variable_then_generic_variable(self):
        traces, generic = PROTOCOL_ENV_VARS
        cases = (
            ((), {}, self.JSON),
            ((), {generic: "http/protobuf"}, self.PROTOBUF),
            ((), {traces: "http/protobuf"}, self.PROTOBUF),
            ((), {traces: "http/json", generic: "http/protobuf"}, self.JSON),
            ((), {traces: "", generic: "http/protobuf"}, self.PROTOBUF),
            (("--protocol", "http/json"), {traces: "http/protobuf"}, self.JSON),
            (("--protocol", "HTTP/Protobuf"), {traces: "grpc", generic: SECRET}, self.PROTOBUF),
        )
        for fmt in FORMATS:
            for flags, env, content_type in cases:
                with self.subTest(format=fmt, flags=flags, env=env):
                    post = self.post(fmt, *flags, env=env)
                    self.assertEqual(post.header("Content-Type"), [content_type])

    def test_415_names_the_other_protocol(self):
        json_hint = "This collector does not accept OTLP JSON; send protobuf with --protocol http/protobuf"
        protobuf_hint = "This collector does not accept OTLP protobuf; send JSON with --protocol http/json"
        for fmt in FORMATS:
            for flags, hint in (((), json_hint), (("--protocol", "http/protobuf"), protobuf_hint)):
                with self.subTest(format=fmt, flags=flags):
                    self.collector.script((415, b"Unsupported content type: application/json", 0.0))
                    result = self.export("--format", fmt, "--endpoint", self.base, *flags)
                    line = self.failure("HTTP Error 415: Unsupported Media Type")
                    self.assertEqual(
                        result,
                        (1, "", f"{line}  Unsupported content type: application/json\n  {hint}\n"),
                    )


class TestExportFailures(_CollectorCase):
    def test_redirects_are_not_followed(self):
        # E05, E06. main followed a 302 with a GET to another host that
        # carried the --header value, lost the spans and exited 0.
        for fmt in FORMATS:
            for status in (301, 302, 303, 307, 308):
                with self.subTest(format=fmt, status=status):
                    result = self.send(fmt, (status, b"", 0.0), headers=(f"X-Probe-Key: {SECRET}",))
                    detail = f"HTTP Error {status}: {http.HTTPStatus(status).phrase}{REDIRECT_NOTE}"
                    self.assertEqual(result, (1, "", self.failure(detail)))
                    self.assertEqual([r.method for r in self.collector.received()], ["POST"])

    def test_error_reply_body(self):
        # E07, E08. otlp-genai printed no body, and otlp let escape codes
        # and line breaks through.
        cases = (
            (b"collector says no", "collector says no"),
            (b"bad \x1b[31mred \x1b[0m\nline2", "bad  [31mred  [0m line2"),
            ("a\u2028b\x85c\u200bd\re".encode(), "a b c d e"),
            (b"\r\n\t padded \x1b\r\n", "padded"),
            (b"x" * 500, "x" * 200),
            ("\U0001F600".encode() * 300, "\U0001F600" * 200),
        )
        for fmt in FORMATS:
            for body, excerpt in cases:
                with self.subTest(format=fmt, body=body[:20]):
                    result = self.send(fmt, (500, body, 0.0))
                    line = self.failure("HTTP Error 500: Internal Server Error")
                    self.assertEqual(result, (1, "", f"{line}  {excerpt}\n"))

    def test_error_without_a_body_is_one_line(self):
        for fmt in FORMATS:
            for body in (b"", b" \x1b\r\n"):
                with self.subTest(format=fmt, body=body):
                    result = self.send(fmt, (404, body, 0.0))
                    self.assertEqual(result, (1, "", self.failure("HTTP Error 404: Not Found")))

    def test_reason_phrase_is_inert(self):
        # e500, e302. main printed the reason raw, so it set the window
        # title and cleared the screen.
        self.collector.reason = REASON
        for fmt in FORMATS:
            for status, note in ((500, ""), (302, REDIRECT_NOTE)):
                with self.subTest(format=fmt, status=status):
                    result = self.send(fmt, (status, b"", 0.0))
                    detail = f"HTTP Error {status}: {REASON_SHOWN}{note}"
                    self.assertEqual(result, (1, "", self.failure(detail)))

    def test_proxy_reason_phrase_is_inert(self):
        # http.client puts the reason of a refused CONNECT in an OSError and
        # urllib wraps that in a URLError. main printed it raw.
        proxy = _RefusingProxy(REASON)
        threading.Thread(
            target=proxy.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        ).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        endpoint = "https://collector.test"
        env = {"https_proxy": f"http://127.0.0.1:{proxy.server_address[1]}", "no_proxy": ""}
        with patch.dict(os.environ, env):
            for fmt in FORMATS:
                with self.subTest(format=fmt):
                    result = self.send(fmt, endpoint=endpoint)
                    detail = f"Tunnel connection failed: 403 {REASON_SHOWN}"
                    self.assertEqual(result, (1, "", self.failure(detail, endpoint)))
        self.assertEqual(self.collector.received(), [])

    def test_timeout_is_one_line(self):
        # E09. main printed a TimeoutError traceback for otlp and temporal.
        self.assertEqual(otlp._EXPORT_TIMEOUT, 30)
        with patch.object(otlp, "_EXPORT_TIMEOUT", 0.3):
            for fmt in FORMATS:
                with self.subTest(format=fmt):
                    code, out, err = self.send(fmt, (200, b"", 10.0))
                    self.collector.release.set()
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn(err, (self.failure("TimeoutError"), self.failure("timed out")))

    def test_connection_refused_is_one_line(self):
        # E10. The message names only the endpoint. Port 9 is the closed port
        # the rest of the suite uses; a bound socket that is not listening
        # times out on macOS instead of refusing.
        endpoint = "http://127.0.0.1:9"
        for fmt in FORMATS:
            with self.subTest(format=fmt):
                code, out, err = self.send(fmt, endpoint=f"{endpoint}/{SECRET}?k={SECRET}")
                self.assertEqual((code, out), (1, ""))
                prefix = self.failure("", endpoint)[:-1]
                self.assertTrue(err.startswith(prefix), err)
                self.assertIn("refused", err.lower())
                self.assertEqual(err.count("\n"), 1)
                self.assertTrue(err.endswith("\n"))
                self.assertNotIn(SECRET, err)

    def test_any_error_is_one_line_with_its_class_name(self):
        # Every exception from building and sending the request is caught,
        # and its text, which can repeat the URL, is not printed.
        errors = (
            ValueError(SECRET),
            http.client.InvalidURL(SECRET),
            UnicodeEncodeError("latin-1", SECRET, 0, 1, SECRET),
            OSError(SECRET),
            RuntimeError(SECRET),
        )
        for fmt in FORMATS:
            for error in errors:
                with self.subTest(format=fmt, error=type(error).__name__):
                    opener = MagicMock()
                    opener.open.side_effect = error
                    with patch.object(otlp, "no_redirect_opener", return_value=opener):
                        result = self.send(fmt)
                    self.assertEqual(result, (1, "", self.failure(type(error).__name__)))


class TestExportOtlpPayload(unittest.TestCase):
    ENDPOINT = "http://collector.test:4318/x?k=1"

    def post(self, payload: dict, opener: MagicMock, protocol: str = "http/json") -> tuple[bool, str]:
        err = io.StringIO()
        with patch.object(otlp, "no_redirect_opener", return_value=opener), redirect_stderr(err):
            ok = otlp.export_otlp_payload(
                payload, self.ENDPOINT, headers={"X-A": "1"}, event_count=3, protocol=protocol,
            )
        return ok, err.getvalue()

    def test_request(self):
        opener = MagicMock()
        opener.open.return_value = _response(202)
        result = self.post({"resourceSpans": []}, opener)
        self.assertEqual(result, (True, "Exported 3 events to http://collector.test:4318 (HTTP 202)\n"))
        [call] = opener.open.call_args_list
        request = call.args[0]
        self.assertEqual(call.kwargs, {"timeout": 30})
        self.assertEqual(request.full_url, "http://collector.test:4318/x/v1/traces?k=1")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("X-a"), "1")
        self.assertEqual(json.loads(request.data), {"resourceSpans": []})

    def test_payload_that_cannot_be_encoded(self):
        opener = MagicMock()
        result = self.post({"bad": object()}, opener)
        self.assertEqual(result, (False, "OTLP export to http://collector.test:4318 failed: TypeError\n"))
        opener.open.assert_not_called()

    def test_protobuf_request(self):
        opener = MagicMock()
        opener.open.return_value = _response(200)
        payload = {"resourceSpans": [{"scopeSpans": [{"spans": [{"name": "s", "traceId": TRACE_ID}]}]}]}
        result = self.post(payload, opener, protocol="http/protobuf")
        self.assertEqual(result, (True, "Exported 3 events to http://collector.test:4318 (HTTP 200)\n"))
        [call] = opener.open.call_args_list
        request = call.args[0]
        self.assertEqual(request.full_url, "http://collector.test:4318/x/v1/traces?k=1")
        self.assertEqual(request.get_header("Content-type"), "application/x-protobuf")
        self.assertEqual(request.get_header("X-a"), "1")
        self.assertEqual(request.data, encode_trace_request(payload))

    def test_payload_that_cannot_be_encoded_as_protobuf(self):
        # The line names the field, never its value.
        opener = MagicMock()
        span = {"name": "s", "traceId": SECRET}
        result = self.post(
            {"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}, opener, protocol="http/protobuf",
        )
        self.assertEqual(result, (False, (
            "OTLP export to http://collector.test:4318 failed: "
            "resourceSpans[0].scopeSpans[0].spans[0].traceId: expected an even number of hex digits\n"
        )))
        opener.open.assert_not_called()

    def test_status_outside_2xx_is_never_exported(self):
        # The opener raises HTTPError for these; a response that carries one
        # anyway is still a failure.
        for status in (100, 199, 300, 304, 400, 500):
            with self.subTest(status=status):
                opener = MagicMock()
                opener.open.return_value = _response(status)
                result = self.post({}, opener)
                self.assertEqual(
                    result, (False, f"OTLP export to http://collector.test:4318 failed: HTTP {status}\n"),
                )


class TestExportRefusals(_CollectorCase):
    """Refusals: one line on stderr, exit 1, nothing read, written or sent."""

    def test_endpoint_value(self):
        # E11 to E14, E18, E19. main tried to send, with a traceback for
        # E19, or wrote a file and exited 0 for E18.
        port = self.collector.server_address[1]
        scheme = "it must start with http:// or https://"
        spaces = "it must not contain spaces or control characters"
        cases = (
            ("", "it is empty"),
            ("   ", "it is empty"),
            ("\t", "it is empty"),
            (f"127.0.0.1:{port}/{SECRET}", scheme),
            (f"ftp://127.0.0.1/{SECRET}", scheme),
            (f"http://127.0.0.1:99999/{SECRET}", "its port must be a number from 0 to 65535"),
            (f"http://user:{SECRET}@127.0.0.1:{port}", "it must not contain a user name or password"),
            (f"http:///{SECRET}", "it has no host"),
            (f"http://[{SECRET}", "it is not a valid URL"),
            (f"http://127.0.0.1:{port}/a {SECRET}", spaces),
            (f"http://127.0.0.1:{port}/a\n{SECRET}", spaces),
        )
        for fmt in FORMATS:
            for endpoint, reason in cases:
                with self.subTest(format=fmt, endpoint=endpoint):
                    self.assertRefused(
                        ["--format", fmt, "--endpoint", endpoint, "--header", "X-Probe-Key: k"],
                        f"invalid --endpoint value: {reason}",
                    )

    def test_endpoint_where_it_is_not_used(self):
        # E20 to E23. main printed or wrote the export, sent nothing and
        # exited 0, or sent to another URL.
        anonymize = "--endpoint is not used with --anonymize, which only writes a file; use --output"
        backend_otlp = "--endpoint is not used with --backend otlp; use --otlp-endpoint"
        langfuse = "use --langfuse-host, or --otlp-endpoint with --backend otlp"
        cases = (
            ((), f"--endpoint is not used with --format json; {FORMATS_HINT}"),
            (("--format", "csv"), f"--endpoint is not used with --format csv; {FORMATS_HINT}"),
            (("--format", "ndjson"), f"--endpoint is not used with --format ndjson; {FORMATS_HINT}"),
            (("--format", "eu-ai-act"), f"--endpoint is not used with --format eu-ai-act; {FORMATS_HINT}"),
            (("--anonymize",), anonymize),
            (("--anonymize", "--format", "otlp"), f"{anonymize} with --format json, ocsf or atif"),
            (("--backend", "otlp"), backend_otlp),
            (("--backend", "otlp", "--metrics", "--format", "otlp"), backend_otlp),
            (("--backend", "langfuse"), "--endpoint is not used with --backend langfuse; use --langfuse-host"),
            (("--scores",), f"--endpoint is not used with --scores; {langfuse}"),
            (("--scores", "--metrics"), f"--endpoint is not used with --scores; {langfuse}"),
            (("--metrics", "--format", "otlp"), f"--endpoint is not used with --metrics; {langfuse}"),
        )
        endpoint = f"{self.base}/?api_key={SECRET}"
        for flags, line in cases:
            with self.subTest(flags=flags):
                self.assertRefused([*flags, "--endpoint", endpoint, "--header", "X-Probe-Key: k"], line)
        # E23 with OTEL_EXPORTER_OTLP_ENDPOINT set: main sent metrics there.
        with patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_ENDPOINT": self.base}):
            self.assertRefused(["--backend", "otlp", "--endpoint", endpoint], backend_otlp)

    def test_header(self):
        # E24 to E30. main dropped E24, sent E25 and E27 as given, sent only
        # the last of E28, and printed a traceback for E26, E29 and E30, with
        # the secret for E29.
        no_colon = "it has no colon; give it as NAME: VALUE"
        same = "it has the same name as --header 1 (names ignore case)"
        cases = (
            ((f"Authorization {SECRET}",), f"invalid --header 1: {no_colon}"),
            ((f"X {SECRET}: v",), f"invalid --header 1: {NAME_RULE}"),
            ((f": {SECRET}",), "invalid --header 1: its name is empty"),
            ((f"{SECRET}:",), "invalid --header 1: its value is empty"),
            (("X-Probe-Key: a", f"x-probe-key: {SECRET}"), f"invalid --header 2: {same}"),
            ((f"X-Probe-Key: a\n{SECRET}",), f"invalid --header 1: {VALUE_RULE}"),
            ((f"X-Probe-Key: {SECRET}\u2603",), f"invalid --header 1: {VALUE_RULE}"),
            (("A: 1", "B: 2", f"a: {SECRET}"), f"invalid --header 3: {same}"),
            (("A: 1", "B: 2", f"C {SECRET}"), f"invalid --header 3: {no_colon}"),
        )
        for fmt in FORMATS:
            for headers, line in cases:
                with self.subTest(format=fmt, headers=headers):
                    flags = ["--format", fmt, "--endpoint", self.base]
                    for header in headers:
                        flags += ["--header", header]
                    self.assertRefused(flags, line)

    def test_first_problem_wins(self):
        self.assertRefused(
            ["--endpoint", "", "--header", "bad"],
            f"--endpoint is not used with --format json; {FORMATS_HINT}",
        )
        self.assertRefused(
            ["--format", "otlp", "--endpoint", "", "--header", "bad"],
            "invalid --endpoint value: it is empty",
        )
        self.assertRefused(
            ["--format", "otlp", "--endpoint", self.base, "--header", "A: 1",
             "--header", "bad", "--header", ": x"],
            "invalid --header 2: it has no colon; give it as NAME: VALUE",
        )
        self.assertRefused(
            ["--format", "otlp", "--endpoint", self.base, "--header", "bad", "--protocol", "grpc"],
            "invalid --header 1: it has no colon; give it as NAME: VALUE",
        )

    def test_protocol(self):
        # The line never repeats the value, and gRPC is named as unsupported.
        traces, generic = PROTOCOL_ENV_VARS
        grpc = "grpc is not supported: agent-strace sends OTLP over HTTP only; use http/protobuf or http/json"
        override = "; or pass --protocol to override it"
        invalid = "value: use http/json or http/protobuf"
        cases = (
            (("--protocol", "grpc"), {}, f"--protocol {grpc}"),
            (("--protocol", f"http/{SECRET}"), {}, f"invalid --protocol {invalid}"),
            ((), {traces: "grpc"}, f"{traces} {grpc}{override}"),
            ((), {generic: SECRET}, f"invalid {generic} {invalid}{override}"),
        )
        for fmt in FORMATS:
            for flags, env, line in cases:
                with self.subTest(format=fmt, flags=flags, env=env), patch.dict(os.environ, env):
                    self.assertRefused(["--format", fmt, "--endpoint", self.base, *flags], line)

    def test_refusal_comes_before_the_session_lookup(self):
        # main reported the missing session instead.
        self.assertRefused(
            ["--format", "otlp", "--endpoint", ""], "invalid --endpoint value: it is empty",
            session_id="no-such-session",
        )


# A copy of ZONES and use_time_zone in test_models.py. POSIX TZ strings, so no
# tz database is needed. Each maps to its UTC offset in seconds on 1970-01-01.
ZONES = {
    "UTC0": 0,
    "<-12>12": -12 * 3600,
    "<+14>-14": 14 * 3600,
    "<+0530>-5:30": 5 * 3600 + 30 * 60,
    "PST8PDT,M3.2.0,M11.1.0": -8 * 3600,
}


def use_time_zone(test: unittest.TestCase, zone: str) -> None:
    """Set this process's time zone to *zone*, a key of ZONES, until *test* ends."""
    if not hasattr(time, "tzset"):
        test.skipTest("time.tzset is not available on this platform")
    old = os.environ.get("TZ")

    def restore():
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()

    test.addCleanup(restore)
    os.environ["TZ"] = zone
    time.tzset()
    test.assertEqual(time.localtime(0).tm_gmtoff, ZONES[zone], f"TZ={zone!r} did not apply")


JAN1 = 1767225600.0  # 2026-01-01T00:00:00Z
MAR31 = JAN1 + 89 * DAY
APR1 = MAR31 + DAY
# Sessions that start at these UTC times, oldest first.
WINDOW_SESSIONS = {
    "dec31-2300Z": JAN1 - 3600,
    "jan01-0300Z": JAN1 + 3 * 3600,
    "jan01-1200Z": JAN1 + 12 * 3600,
    "mar31-0030Z": MAR31 + 1800,
    "mar31-1200Z": MAR31 + 12 * 3600,
    "mar31-2330Z": MAR31 + 23 * 3600 + 1800,
    "mar31-2359Z": APR1 - 0.5,
    "apr01-0000Z": APR1,
    "apr01-0300Z": APR1 + 3 * 3600,
    "apr01-1200Z": APR1 + 12 * 3600,
}


class TestExportWindowFlags(_CollectorCase):
    """--all, --since and --until are refused where export would ignore them.

    The store holds A, started 2.5 days ago, B, 40 days ago, and C, the
    session setUp made, started now. --scores, --metrics and --backend read
    only --since, as days. --format eu-ai-act reads --since and --until only
    with --all. On main every other path exported one session with exit 0,
    and some values gave a traceback.
    """

    def setUp(self) -> None:
        super().setUp()
        store = TraceStore(self.trace_dir)
        self.now = time.time()
        self.letters = {self.session_id: "C"}
        for letter, days in (("A", 2.5), ("B", 40)):
            start = self.now - days * DAY
            meta = SessionMeta(agent_name="probe", started_at=start, ended_at=start + 60)
            store.create_session(meta)
            store.append_event(meta.session_id, TraceEvent(
                event_type=EventType.TOOL_CALL, session_id=meta.session_id, timestamp=start + 1,
                data={"tool_name": "Bash", "arguments": {"command": "ls"}},
            ))
            self.letters[meta.session_id] = letter
        # Send OTLP metrics and Langfuse requests to the collector.
        self.route = (
            "--otlp-endpoint", self.base, "--langfuse-host", self.base,
            "--langfuse-public-key", "pk", "--langfuse-secret-key", "sk",
        )

    def utc(self, days_ago: float, *, z: bool = False) -> str:
        """Return the ISO time *days_ago* days before setUp, in UTC."""
        moment = datetime.fromtimestamp(self.now - days_ago * DAY, timezone.utc)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ") if z else moment.isoformat()

    def sent(self, *flags: str) -> str:
        """Export on a scores path without a session ID.

        Return the letters of the sessions the collector received.
        """
        self.collector.script()
        code, _, err = self.export(*flags, *self.route, session_id="")
        self.assertEqual(code, 0, err)
        prefixes = {sid[:12]: letter for sid, letter in self.letters.items()}
        letters = set()
        for request in self.collector.received():
            body = json.loads(request.body)
            if request.path == "/v1/metrics":
                for metric in body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]:
                    for point in metric["gauge"]["dataPoints"]:
                        letters.update(
                            prefixes[attribute["value"]["stringValue"]]
                            for attribute in point["attributes"] if attribute["key"] == "session_id"
                        )
            else:
                self.assertEqual(request.path, "/api/public/ingestion")
                letters.update(
                    self.letters[item["body"]["id"]]
                    for item in body["batch"] if item["type"] == "trace-create"
                )
        self.collector.script()
        return "".join(sorted(letters))

    def reported(self, *flags: str) -> str:
        """Export --format eu-ai-act --all and return the letters of its sessions."""
        code, out, err = self.export("--format", "eu-ai-act", "--all", *flags, session_id="")
        self.assertEqual((code, err), (0, ""))
        return "".join(sorted(self.letters[s["session_id"]] for s in json.loads(out)["sessions"]))

    def add_window_sessions(self) -> None:
        """Add a session for each start time in WINDOW_SESSIONS."""
        store = TraceStore(self.trace_dir)
        self.names = {}
        for name, start in WINDOW_SESSIONS.items():
            meta = SessionMeta(agent_name=name, started_at=start, ended_at=start + 12)
            store.create_session(meta)
            store.append_event(meta.session_id, TraceEvent(
                event_type=EventType.SESSION_START, session_id=meta.session_id, timestamp=start,
                data={},
            ))
            self.names[meta.session_id] = name

    def window(self, *flags: str) -> str:
        """Export --format eu-ai-act --all and return the window sessions it has.

        The names come from WINDOW_SESSIONS, oldest first.
        """
        code, out, err = self.export("--format", "eu-ai-act", "--all", *flags, session_id="")
        self.assertEqual((code, err), (0, ""))
        names = {self.names.get(s["session_id"]) for s in json.loads(out)["sessions"]}
        return " ".join(name for name in WINDOW_SESSIONS if name in names)

    def test_single_session_paths_refuse_window_flags(self):
        # main exported one session with exit 0 and ignored the flags.
        eu = "use --format eu-ai-act --all"
        one = "which exports one session"
        output = ("--output", os.path.join(self.root, "out.json"))
        paths = [((), f"--format json, {one}; {eu}")]
        for fmt in ("json", "csv", "ndjson", "otlp", "otlp-genai", "temporal"):
            paths.append((("--format", fmt), f"--format {fmt}, {one}; {eu}"))
            paths.append((("--format", fmt, *output), f"--format {fmt}, {one}; {eu}"))
        for fmt in FORMATS:
            paths.append((
                ("--format", fmt, "--endpoint", self.base, "--header", "X-Probe-Key: k"),
                f"--format {fmt}, {one}; {eu}",
            ))
        for fmt in ("otlp", "otlp-genai"):
            tree = f"--format {fmt}, {one} and its subagents; {eu}"
            paths.append((("--format", fmt, "--include-subagents"), tree))
            paths.append((("--format", fmt, "--include-subagents", "--endpoint", self.base), tree))
        anonymize = f"--anonymize, {one}; {eu} without --anonymize"
        for flags in ((), ("--format", "otlp"), ("--format", "eu-ai-act"), output):
            paths.append((("--anonymize", *flags), anonymize))
        windows = (
            (("--all",), "--all"),
            (("--since", "7d"), "--since"),
            (("--since", ""), "--since"),
            (("--until", "2026-01-01"), "--until"),
            (("--until", ""), "--until"),
            (("--until", "1d", "--since", "7d"), "--since"),
            (("--until", "1d", "--since", "7d", "--all"), "--all"),
        )
        for path, rest in paths:
            for window, flag in windows:
                for session_id in (None, ""):
                    with self.subTest(path=path, window=window, session_id=session_id):
                        self.assertRefused(
                            [*path, *window], f"{flag} is not used with {rest}", session_id=session_id,
                        )

    def test_scores_path_refuses_all_until_and_an_id_with_since(self):
        # main ignored these flags. It exported the latest session, the
        # --since window, or the one session.
        days = "use --since Nd for the last N days"
        for path, name in SCORES_PATHS:
            every = f"--all is not used with {name}; {days}"
            with_id = (
                f"--since is not used with {name} and a session ID; "
                "drop the session ID for the last N days"
            )
            until = f"--until is not used with {name}; {days}"
            cases = (
                (("--all",), None, every),
                (("--all",), "", every),
                (("--all", "--since", "7d", "--until", "1d"), "", every),
                (("--since", "7d"), None, with_id),
                (("--since", "nan"), None, with_id),
                (("--since", "7d", "--until", "1d"), None, with_id),
                (("--until", "1d"), None, until),
                (("--until", "1d"), "", until),
                (("--until", ""), "", until),
                (("--since", "7d", "--until", "1d"), "", until),
            )
            for window, session_id, line in cases:
                with self.subTest(path=path, window=window, session_id=session_id):
                    self.assertRefused([*path, *window, *self.route], line, session_id=session_id)
        self.assertEqual(self.sent("--metrics", "--backend", "otlp", "--since", "7d"), "AC")

    def test_scores_since_takes_n_or_nd_days(self):
        # main read float(value.rstrip("d")). It took 7dd as 7 and an empty
        # value as no flag, exported every session or none for inf and nan,
        # and gave a traceback for 12h or a date.
        refused = (
            "12h", "2026-01-01", "7dd", "nan", "inf", "1e400", "-1", "\u00b2", "", " 7", "7 ",
            "7_0", ".5", "5.", "1.2.3", "+7", "7D", "\uff17", "0x10", "d", "9" * 400, "9" * 400 + "d",
        )
        for path, name in SCORES_PATHS:
            for value in refused:
                with self.subTest(path=path, value=value):
                    self.assertRefused(
                        [*path, f"--since={value}", *self.route],
                        f"invalid --since value: with {name}, {SINCE_DAYS}",
                        session_id="",
                    )
        kept = (
            ("7", "AC"), ("7d", "AC"), ("3", "AC"), ("2d", "C"), ("0.5d", "C"), ("30d", "AC"),
            ("45d", "ABC"),
        )
        for path in (("--metrics", "--backend", "otlp"), ("--scores", "--backend", "langfuse")):
            for value, letters in kept:
                with self.subTest(path=path, value=value):
                    self.assertEqual(self.sent(*path, "--since", value), letters)
            with self.subTest(path=path, value="0d"):
                result = self.export(*path, "--since", "0d", *self.route, session_id="")
                self.assertEqual(result, (1, "", "No sessions found.\n"))
                self.assertEqual(self.collector.received(), [])

    def test_eu_ai_act_window_needs_all(self):
        # main ignored --since and --until without --all, and the session ID
        # with --all.
        not_used = "is not used with --format eu-ai-act without --all"
        window = "add --all to export the sessions in the window"
        drop_id = "add --all and drop the session ID to export the sessions in the window"
        both = (
            "a session ID is not used with --format eu-ai-act --all; drop it to export "
            "the sessions in the window, or drop --all to export that session"
        )
        output = ("--output", os.path.join(self.root, "report.json"))
        cases = (
            (("--since", "7d"), "", f"--since {not_used}; {window}"),
            (("--since", "7d"), None, f"--since {not_used}; {drop_id}"),
            (("--until", "1d"), "", f"--until {not_used}; {window}"),
            (("--until", "1d"), None, f"--until {not_used}; {drop_id}"),
            (("--until", "1d", "--since", "7d"), "", f"--since {not_used}; {window}"),
            (("--since", "garbage"), "", f"--since {not_used}; {window}"),
            (("--until", ""), None, f"--until {not_used}; {drop_id}"),
            (("--since", "7d", *output), "", f"--since {not_used}; {window}"),
            (("--all",), None, both),
            (("--all", "--since", "7d"), None, both),
            (("--all", "--since", "garbage"), None, both),
            (("--all", "--until", "1d", *output), None, both),
        )
        for flags, session_id, line in cases:
            with self.subTest(flags=flags, session_id=session_id):
                self.assertRefused(["--format", "eu-ai-act", *flags], line, session_id=session_id)
        code, out, err = self.export("--format", "eu-ai-act")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([s["session_id"] for s in json.loads(out)["sessions"]], [self.session_id])
        self.assertEqual(self.reported(), "ABC")

    def test_eu_ai_act_all_reads_only_usable_bounds(self):
        # main dropped a bound it could not read and exported every session,
        # exported no session for 1e400, and gave a traceback for ²d.
        refused = (
            "garbage", "", " ", "nan", "inf", "-inf", "1e400", "-1e400", "\u00b2d", "\u00b2h",
            "9" * 400 + "d", "9" * 400 + "h", "9" * 400,
        )
        for flag in ("--since", "--until"):
            line = f"invalid {flag} value: with --format eu-ai-act --all, {TIME_BOUND}"
            for value in refused:
                with self.subTest(flag=flag, value=value):
                    self.assertRefused(
                        ["--format", "eu-ai-act", "--all", f"{flag}={value}"], line, session_id="",
                    )
            with self.subTest(flag=flag, value="nan", other="1d"):
                other = "--until" if flag == "--since" else "--since"
                self.assertRefused(
                    ["--format", "eu-ai-act", "--all", f"{flag}=nan", other, "1d"], line,
                    session_id="",
                )
        utc_date = datetime.fromtimestamp(self.now - 3 * DAY, timezone.utc).date().isoformat()
        kept = (
            (("--since", "7d"), "AC"),
            (("--since", "12h"), "C"),
            (("--since", "0.5d"), "C"),
            (("--since", utc_date), "AC"),
            (("--since", self.utc(3)), "AC"),
            (("--since", self.utc(3, z=True)), "AC"),
            (("--since", str(int(self.now - 3 * DAY))), "AC"),
            (("--since=-1",), "ABC"),
            (("--until", self.utc(1)), "AB"),
            (("--until", "1d"), "AB"),
            (("--since", "7d", "--until", "1d"), "A"),
            ((), "ABC"),
        )
        for flags, letters in kept:
            with self.subTest(flags=flags):
                self.assertEqual(self.reported(*flags), letters)

    def test_eu_ai_act_all_reads_dates_and_times_in_utc(self):
        # main read a date, or a time with no offset, in the host's time zone,
        # and ended a date-only --until at 00:00 that day. So the window moved
        # with the host, the Q1 window left out March 31, and --since D
        # --until D exported nothing. It refused 0001-01-01.
        self.add_window_sessions()
        q1 = "jan01-0300Z jan01-1200Z mar31-0030Z mar31-1200Z mar31-2330Z mar31-2359Z"
        q1_times = "jan01-0300Z jan01-1200Z mar31-0030Z mar31-1200Z mar31-2330Z"
        every = " ".join(WINDOW_SESSIONS)
        cases = (
            (("--since", "2026-01-01", "--until", "2026-03-31"), q1),
            (("--until", "2026-03-31"), "dec31-2300Z " + q1),
            (("--since", "2026-01-01", "--until", "2026-01-01"), "jan01-0300Z jan01-1200Z"),
            (("--since", "2026-01-01T00:00:00", "--until", "2026-03-31T23:59:59"), q1_times),
            (("--since", "2026-01-01T00:00:00Z", "--until", "2026-03-31T23:59:59Z"), q1_times),
            (("--since", "2026-01-01 00:00", "--until", "2026-03-31t23:59:59z"), q1_times),
            (("--until", "9999-12-31"), every),
            (("--since", "0001-01-01"), every),
        )
        for zone in ZONES:
            use_time_zone(self, zone)
            for flags, names in cases:
                with self.subTest(zone=zone, flags=flags):
                    self.assertEqual(self.window(*flags), names)

    def test_eu_ai_act_all_reads_one_grammar_on_every_python(self):
        # main read a value with datetime.fromisoformat, which reads more
        # forms on Python 3.11 and later. It read 20260101 as a date there,
        # read a date with Z or an offset as a time of day, and took any
        # character after the date as the separator.
        self.add_window_sessions()
        every = " ".join(WINDOW_SESSIONS)
        from_jan01 = " ".join(list(WINDOW_SESSIONS)[1:])
        cases = (
            (
                ("--since", "1767225600", "--until", "1775001599"),
                "jan01-0300Z jan01-1200Z mar31-0030Z mar31-1200Z mar31-2330Z",
            ),
            (("--since", "1767225600.5"), from_jan01),
            (("--since", "20260101", "--until", "20260331"), ""),
            (("--since", "2026-01-01T00Z"), from_jan01),
            (("--since", "2026-01-01T00:00z"), from_jan01),
            (("--since", "2026-01-01T00:00+14:00"), every),
            (("--since", "2026-01-01T00:00-05:30"), " ".join(list(WINDOW_SESSIONS)[2:])),
            (("--since", "2026-01-01T00:00:00.5Z"), from_jan01),
            (("--until", "2026-03-31T23:59:59.9999999Z"), " ".join(list(WINDOW_SESSIONS)[:7])),
            (("--since", "0001-01-01T00:00+14:00"), every),
            (("--since", "2026-01-01", "--until", "2025-12-31"), ""),
        )
        for flags, names in cases:
            with self.subTest(flags=flags):
                self.assertEqual(self.window(*flags), names)
        refused = (
            ("--since", "2026-W01-1"),
            ("--since", "2026-01-01Z"),
            ("--since", "2026-01-01+00:00"),
            ("--since", "2026-01-01x00:00"),
            ("--since", "2026-01-01T00:00+0000"),
            ("--since", "2026-01-01T00:00+00"),
            ("--since", "2026-01-01T00:00+05:30:15"),
            ("--since", "2026-01-01T00:00+24:00"),
            ("--since", "2026-01-01T00:00+05:60"),
            ("--since", "2026-01-01T00:00:00,5Z"),
            ("--since", "2026-01-01T00:00:00.Z"),
            ("--until", "2026-03-31T24:00Z"),
            ("--until", "2026-03-31T23:59:60Z"),
            ("--until", "2026-02-30"),
            ("--since", "\uff12\uff10\uff12\uff16-01-01"),
        )
        for flag, value in refused:
            with self.subTest(flag=flag, value=value):
                self.assertRefused(
                    ["--format", "eu-ai-act", "--all", flag, value],
                    f"invalid {flag} value: with --format eu-ai-act --all, {TIME_BOUND}",
                    session_id="",
                )

    def test_window_refusal_comes_before_the_session_lookup(self):
        # main reported the missing session instead.
        self.assertRefused(
            ["--format", "json", "--all"],
            "--all is not used with --format json, which exports one session; "
            "use --format eu-ai-act --all",
            session_id="no-such-session",
        )
        self.assertRefused(
            ["--metrics", "--backend", "otlp", "--since", "7d", *self.route],
            "--since is not used with --metrics and a session ID; drop the session ID for the last N days",
            session_id="no-such-session",
        )

    def test_other_export_checks_come_first(self):
        # The --endpoint, --header, --include-subagents, --protocol and
        # --agent-id lines are unchanged. A valid --endpoint no longer sends
        # the session with --all: main sent it and exited 0.
        cases = (
            (
                ("--endpoint", self.base, "--all"),
                f"--endpoint is not used with --format json; {FORMATS_HINT}",
            ),
            (
                ("--metrics", "--endpoint", self.base, "--all"),
                "--endpoint is not used with --metrics; "
                "use --langfuse-host, or --otlp-endpoint with --backend otlp",
            ),
            (("--format", "otlp", "--endpoint", "", "--since", "7d"), "invalid --endpoint value: it is empty"),
            (
                ("--format", "otlp", "--endpoint", self.base, "--header", "bad", "--all"),
                "invalid --header 1: it has no colon; give it as NAME: VALUE",
            ),
            (
                ("--anonymize", "--include-subagents", "--all"),
                "--include-subagents is not used with --anonymize; "
                "it exports one OTLP trace with --format otlp or otlp-genai",
            ),
            (
                ("--format", "csv", "--include-subagents", "--since", "7d"),
                "--include-subagents is not used with --format csv; use --format otlp or otlp-genai",
            ),
            (
                ("--format", "otlp", "--protocol", "http/json", "--all"),
                "--protocol is used only with --endpoint; OTLP files are always JSON",
            ),
            (
                ("--metrics", "--agent-id", "a1", "--all"),
                "--agent-id is not used with --metrics; use --format otlp, otlp-genai or temporal",
            ),
            (
                ("--format", "otlp", "--endpoint", self.base, "--header", "X-Probe-Key: k", "--all"),
                "--all is not used with --format otlp, which exports one session; "
                "use --format eu-ai-act --all",
            ),
        )
        for flags, line in cases:
            with self.subTest(flags=flags):
                self.assertRefused(list(flags), line)


class TestExportAnonymizeRefusal(_CollectorCase):
    """--anonymize is refused with --scores, --metrics and --backend.

    Those paths send the session as recorded. On main they dropped
    --anonymize without a word and sent prompts, arguments and results.
    """

    def setUp(self) -> None:
        super().setUp()
        # Send OTLP metrics and Langfuse requests to the collector.
        self.route = (
            "--otlp-endpoint", self.base, "--langfuse-host", self.base,
            "--langfuse-public-key", "pk", "--langfuse-secret-key", "sk",
        )

    def test_refused_before_anything_is_sent(self):
        # main said "it writes anonymized JSON only", which #1105 changed
        # for --format, and named no way to get an anonymized export.
        not_used = "which sends the session as recorded; use --format json, ocsf or atif to write it anonymized"
        cases = (
            (("--scores",), f"--anonymize is not used with --scores, {not_used}"),
            (("--metrics",), f"--anonymize is not used with --metrics, {not_used}"),
            (("--backend", "otlp"), f"--anonymize is not used with --backend, {not_used}"),
            (("--backend", "langfuse"), f"--anonymize is not used with --backend, {not_used}"),
            (("--metrics", "--backend", "otlp"), f"--anonymize is not used with --metrics, {not_used}"),
            (("--scores", "--backend", "langfuse"), f"--anonymize is not used with --scores, {not_used}"),
        )
        for flags, line in cases:
            with self.subTest(flags=flags):
                self.assertRefused([*flags, "--anonymize", *self.route], line)

    def test_endpoint_advice_works(self):
        # main said "use --output" for every format, and --output is refused
        # with --anonymize for all but json, ocsf and atif. The last part
        # checks that those three write an anonymized file, as the --scores,
        # --metrics and --backend refusals say too.
        summary = io.StringIO()
        # The anonymizer's default output stream is bound at import time.
        anonymizer = patch(
            "agent_trace.cli.cmd_anonymize_export", lambda args: cmd_anonymize_export(args, summary),
        )
        endpoint = f"{self.base}/?api_key={SECRET}"
        line = "--endpoint is not used with --anonymize, which only writes a file; use --output"
        needs = {"task": ("--commits", "HEAD~1..HEAD")}
        for fmt in ("otlp", "otlp-genai", "temporal", "csv", "ndjson", "eu-ai-act", "aw-session", "autofa", "task"):
            with self.subTest(format=fmt):
                flags = ["--format", fmt, *needs.get(fmt, ()), "--anonymize"]
                self.assertRefused([*flags, "--endpoint", endpoint], f"{line} with --format json, ocsf or atif")
                # Without --endpoint, --output is refused as the first line said.
                self.assertRefused(
                    [*flags, "--output", "anon.out"],
                    f"--anonymize is not used with --format {fmt}; use --format json, ocsf or atif",
                )
        for fmt in ("json", "ocsf", "atif"):
            with self.subTest(format=fmt):
                self.assertRefused(["--format", fmt, "--anonymize", "--endpoint", endpoint], line)
                out = os.path.join(self.cwd, f"anon.{fmt}")
                with anonymizer:
                    code, _, err = self.export("--format", fmt, "--anonymize", "--output", out)
                self.assertEqual(code, 0, err)
                self.assertTrue(os.path.getsize(out))
                os.remove(out)
        self.assertEqual(self.collector.received(), [])

    def test_other_export_checks_come_first(self):
        self.assertRefused(
            ["--backend", "otlp", "--anonymize", "--endpoint", self.base, *self.route],
            "--endpoint is not used with --backend otlp; use --otlp-endpoint",
        )
        self.assertRefused(
            ["--metrics", "--anonymize", "--include-subagents", *self.route],
            "--include-subagents is not used with --metrics; "
            "it exports one OTLP trace with --format otlp or otlp-genai",
        )

    def test_anonymize_alone_still_writes_its_file(self):
        out = os.path.join(self.cwd, "anon.json")
        code, _, err = self.export("--anonymize", "--output", out)
        self.assertEqual(code, 0, err)
        with open(out, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["meta"]["session_id"], self.session_id)
        self.assertEqual(self.collector.received(), [])

    def test_formats_it_cannot_write_refuse_it_before_anything_is_written(self):
        # main wrote the anonymized JSON document for csv, ndjson, otlp,
        # otlp-genai, temporal and eu-ai-act, to --output or to
        # session-<id>-anon.json, whatever --format asked for.
        out = os.path.join(self.cwd, "anon.out")
        needs = {"task": ("--commits", "HEAD~1..HEAD")}
        for fmt in (
            "csv", "ndjson", "otlp", "otlp-genai", "temporal", "eu-ai-act",
            "aw-session", "autofa", "task", "changes", "changes-csv",
        ):
            line = f"--anonymize is not used with --format {fmt}; use --format json, ocsf or atif"
            with self.subTest(format=fmt):
                for flags in ((), ("--dry-run",), ("--output", out), ("--dry-run", "--output", out)):
                    with self.subTest(flags=flags):
                        self.assertRefused(["--format", fmt, *needs.get(fmt, ()), "--anonymize", *flags], line)
                        self.assertEqual(os.listdir(self.cwd), [])

    def test_formats_it_writes_still_take_it(self):
        summary = io.StringIO()
        # The anonymizer's default output stream is bound at import time.
        anonymizer = patch(
            "agent_trace.cli.cmd_anonymize_export", lambda args: cmd_anonymize_export(args, summary),
        )
        for fmt, written in (("json", "anon.json"), ("ocsf", "anon.ocsf"), ("atif", "anon.atif.jsonl")):
            with self.subTest(format=fmt), anonymizer:
                out = os.path.join(self.cwd, written)
                code, _, err = self.export("--format", fmt, "--anonymize", "--output", out)
                self.assertEqual(code, 0, err)
                self.assertTrue(os.path.getsize(out))
                summary.seek(0)
                summary.truncate()
                code, _, err = self.export("--format", fmt, "--anonymize", "--dry-run")
                self.assertEqual((code, err), (0, ""))
                self.assertTrue(summary.getvalue().startswith("Anonymizing session "))
        self.assertEqual(sorted(os.listdir(self.cwd)), ["anon.atif.jsonl", "anon.json", "anon.ocsf"])
        self.assertEqual(self.collector.received(), [])


class TestExportDryRunRefusal(_CollectorCase):
    """--dry-run previews --anonymize only, and is refused without it.

    On main every format but changes and changes-csv ignored it: export
    printed or wrote the export, or sent it, and exited 0.
    """

    def setUp(self) -> None:
        super().setUp()
        # Send OTLP metrics and Langfuse requests to the collector.
        self.route = (
            "--otlp-endpoint", self.base, "--langfuse-host", self.base,
            "--langfuse-public-key", "pk", "--langfuse-secret-key", "sk",
        )

    def assertDryRunRefused(self, flags: list[str], line: str, *, session_id: str | None = None) -> None:
        before = _tree(self.root)
        result = self.export(*flags, session_id=session_id)
        self.assertEqual(result, (1, "", f"{line}\n"))
        self.assertEqual(_tree(self.root), before)
        self.assertEqual(self.collector.received(), [])

    def test_every_format_refuses_it_before_anything_is_written_or_sent(self):
        out = os.path.join(self.cwd, "export.out")
        needs = {"task": ("--commits", "HEAD~1..HEAD")}
        for fmt in (
            "json", "csv", "ndjson", "otlp", "otlp-genai", "temporal", "eu-ai-act",
            "ocsf", "aw-session", "autofa", "atif", "task",
        ):
            if fmt in ("json", "ocsf", "atif"):
                line = f"--dry-run is not used with --format {fmt} without --anonymize; add --anonymize or drop --dry-run"
            else:
                line = f"--dry-run is not used with --format {fmt}, which does not take --anonymize; drop it"
            given = [(), ("--output", out)]
            if fmt in FORMATS:
                given.append(("--endpoint", self.base, "--header", "X-Probe-Key: k"))
            for flags in given:
                with self.subTest(format=fmt, flags=flags):
                    self.assertDryRunRefused(["--format", fmt, *needs.get(fmt, ()), *flags, "--dry-run"], line)
        self.assertDryRunRefused(
            ["--format", "eu-ai-act", "--all", "--dry-run"],
            "--dry-run is not used with --format eu-ai-act, which does not take --anonymize; drop it",
            session_id="",
        )
        self.assertDryRunRefused(
            ["--format", "otlp-genai", "--include-subagents", "--dry-run"],
            "--dry-run is not used with --format otlp-genai, which does not take --anonymize; drop it",
        )

    def test_scores_metrics_and_backend_refuse_it_before_anything_is_sent(self):
        for flags, named in SCORES_PATHS:
            with self.subTest(flags=flags):
                self.assertDryRunRefused(
                    [*flags, *self.route, "--dry-run"],
                    f"--dry-run is not used with {named}, which does not take --anonymize; drop it",
                )

    def test_other_export_checks_come_first(self):
        # Each keeps its line.
        cases = (
            (("--format", "csv", "--include-subagents"),
             "--include-subagents is not used with --format csv; use --format otlp or otlp-genai"),
            (("--label", "pass"), "--label is used only with --format autofa"),
            (("--format", "task"), "--format task needs --commits RANGE"),
            (("--format", "otlp", "--protocol", "http/json"),
             "--protocol is used only with --endpoint; OTLP files are always JSON"),
            (("--format", "otlp", "--endpoint", ""), "invalid --endpoint value: it is empty"),
            (("--anonymize-config", "rules.yaml"), "--anonymize-config requires --anonymize"),
            (("--backend", "otlp", "--all"), "--all is not used with --backend; use --since Nd for the last N days"),
        )
        for flags, line in cases:
            with self.subTest(flags=flags):
                before = _tree(self.root)
                code, out, err = self.export(*flags, "--dry-run")
                self.assertEqual((code, out), (1, ""), err)
                self.assertTrue(err.startswith(line), err)
                self.assertEqual(_tree(self.root), before)
        for fmt in ("changes", "changes-csv"):
            with self.subTest(format=fmt):
                self.assertRefused(
                    ["--format", fmt, "--since", "1d", "--dry-run"],
                    f"--dry-run is not used with --format {fmt}, which does not take --anonymize; drop it",
                    session_id="",
                )
        self.assertEqual(self.collector.received(), [])


class TestExportRefusalThroughTheCli(_ExportCase):
    def cli(self, *argv: str) -> subprocess.CompletedProcess:
        """Run ``agent-strace --trace-dir <dir> export *argv`` in a child."""
        src = os.path.dirname(os.path.dirname(os.path.abspath(agent_trace.__file__)))
        home = os.path.join(self.root, "home")
        os.makedirs(home, exist_ok=True)
        env = {
            **os.environ,
            "PYTHONPATH": src,
            "HOME": home,
            "DO_NOT_TRACK": "1",
            "AGENT_STRACE_TELEMETRY": "0",
        }
        return subprocess.run(
            [sys.executable, "-m", "agent_trace.entry", "--trace-dir", self.trace_dir,
             "export", *argv],
            cwd=self.cwd, env=env, capture_output=True, text=True, timeout=60,
        )

    def test_one_line_and_no_traceback(self):
        # E19 and E29 printed a traceback on main, E29 with the secret.
        cases = (
            (["--endpoint", "  "], "invalid --endpoint value: it is empty\n"),
            (
                ["--endpoint", "http://127.0.0.1:9", "--header", f"X-Probe-Key: a\n{SECRET}"],
                f"invalid --header 1: {VALUE_RULE}\n",
            ),
        )
        for flags, line in cases:
            with self.subTest(flags=flags):
                run = self.cli(self.session_id, "--format", "otlp", *flags)
                self.assertEqual((run.returncode, run.stdout, run.stderr), (1, "", line))
                self.assertEqual(os.listdir(self.cwd), [])

    def test_dry_run_without_anonymize_is_refused(self):
        # main printed the events and exited 0. Exit 1, as every other
        # export flag refusal, --format changes --dry-run included.
        run = self.cli(self.session_id, "--format", "csv", "--dry-run")
        self.assertEqual((run.returncode, run.stdout, run.stderr), (
            1, "", "--dry-run is not used with --format csv, which does not take --anonymize; drop it\n",
        ))
        self.assertEqual(os.listdir(self.cwd), [])

    def test_window_values_are_one_line_and_no_traceback(self):
        # main printed a traceback for each of these.
        cases = (
            (
                ["--metrics", "--backend", "otlp", "--otlp-endpoint", "http://127.0.0.1:9",
                 "--since", "12h"],
                f"invalid --since value: with --metrics, {SINCE_DAYS}\n",
            ),
            (
                ["--scores", "--backend", "langfuse", "--since", "2026-01-01"],
                f"invalid --since value: with --scores, {SINCE_DAYS}\n",
            ),
            (
                ["--format", "eu-ai-act", "--all", "--since", "\u00b2d"],
                f"invalid --since value: with --format eu-ai-act --all, {TIME_BOUND}\n",
            ),
        )
        for flags, line in cases:
            with self.subTest(flags=flags):
                run = self.cli(*flags)
                self.assertEqual((run.returncode, run.stdout, run.stderr), (1, "", line))
                self.assertEqual(os.listdir(self.cwd), [])


class TestExportIncludeSubagents(_CollectorCase):
    """export --include-subagents sends a session and its subagents as one
    OTLP trace, each subagent's root under the span that spawned it (#552)."""

    SPAWN_SPAN = {"otlp": "tool/Bash", "otlp-genai": "execute_tool Bash"}

    def setUp(self) -> None:
        super().setUp()
        self.store = TraceStore(self.trace_dir)
        call = next(e for e in self.store.load_events(self.session_id)
                    if e.event_type == EventType.TOOL_CALL)
        child = SessionMeta(
            agent_name="probe", parent_session_id=self.session_id,
            parent_event_id=call.event_id, depth=1,
        )
        self.store.create_session(child)
        self.store.append_event(child.session_id, TraceEvent(
            event_type=EventType.TOOL_CALL, session_id=child.session_id, timestamp=3.0,
            data={"tool_name": "Read", "arguments": {"file_path": "a.py"}},
        ))
        self.child_id = child.session_id
        self.call_id = call.event_id

    def assertOneTrace(self, payload: dict, fmt: str) -> None:
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len({span["traceId"] for span in spans}), 1)
        roots = [s for s in spans if s["name"].startswith(("agent-session", "invoke_agent"))]
        self.assertEqual(len(roots), 2)
        self.assertNotIn("parentSpanId", roots[0])
        (spawn,) = [s for s in spans if s["name"] == self.SPAWN_SPAN[fmt]]
        self.assertEqual(roots[1]["parentSpanId"], spawn["spanId"])
        self.assertEqual(spawn["parentSpanId"], roots[0]["spanId"])
        self.assertIn("tool/Read" if fmt == "otlp" else "execute_tool Read",
                      [s["name"] for s in spans])

    def test_writes_one_trace_to_a_file(self):
        for fmt in ("otlp", "otlp-genai"):
            with self.subTest(format=fmt):
                name = f"trace-{self.session_id[:12]}-{fmt}.json"
                code, out, err = self.export("--format", fmt, "--include-subagents")
                self.assertEqual((code, out), (0, ""))
                self.assertEqual(err, (
                    f"OTLP payload for 2 sessions written to {name}\n"
                    f"Send to a collector: agent-strace export --format {fmt}"
                    " --include-subagents --endpoint <url>\n"
                ))
                with open(os.path.join(self.cwd, name), encoding="utf-8") as f:
                    self.assertOneTrace(json.load(f), fmt)
                os.remove(os.path.join(self.cwd, name))

    def test_output(self):
        path = os.path.join(self.root, "tree.json")
        code, out, err = self.export("--format", "otlp", "--include-subagents", "--output", path)
        self.assertEqual((code, out), (0, ""))
        self.assertTrue(err.startswith(f"OTLP payload for 2 sessions written to {path}\n"))
        with open(path, encoding="utf-8") as f:
            self.assertOneTrace(json.load(f), "otlp")
        self.assertEqual(os.listdir(self.cwd), [])

    def test_without_the_flag_only_the_session_is_exported(self):
        code, _, err = self.export("--format", "otlp")
        self.assertEqual((code, err.splitlines()[0]),
                         (0, f"OTLP payload written to trace-{self.session_id[:12]}-otlp.json"))
        with open(os.path.join(self.cwd, f"trace-{self.session_id[:12]}-otlp.json"),
                  encoding="utf-8") as f:
            spans = json.load(f)["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual([s["name"] for s in spans].count("agent-session (probe)"), 1)
        self.assertNotIn("tool/Read", [s["name"] for s in spans])

    def test_sends_one_request(self):
        for fmt in ("otlp", "otlp-genai"):
            with self.subTest(format=fmt):
                self.collector.script((200, b"", 0.0))
                result = self.export(
                    "--format", fmt, "--include-subagents", "--endpoint", self.base,
                    "--header", "X-Probe-Key: k",
                )
                self.assertEqual(result, (0, "", f"Exported 3 events to {self.base} (HTTP 200)\n"))
                [post] = self.collector.received()
                self.assertEqual((post.method, post.path), ("POST", "/v1/traces"))
                self.assertEqual(post.header("X-Probe-Key"), ["k"])
                self.assertOneTrace(json.loads(post.body), fmt)
                self.assertEqual(os.listdir(self.cwd), [])

    def test_sends_protobuf(self):
        for fmt in ("otlp", "otlp-genai"):
            with self.subTest(format=fmt):
                self.collector.script((200, b"", 0.0), (200, b"", 0.0))
                args = ("--format", fmt, "--include-subagents", "--endpoint", self.base)
                self.assertEqual(self.export(*args)[0], 0)
                result = self.export(*args, "--protocol", "http/protobuf")
                self.assertEqual(result, (0, "", f"Exported 3 events to {self.base} (HTTP 200)\n"))
                sent_json, sent_protobuf = self.collector.received()
                self.assertEqual(sent_protobuf.header("Content-Type"), ["application/x-protobuf"])
                self.assertEqual(sent_protobuf.body, encode_trace_request(json.loads(sent_json.body)))

    def test_agent_id_is_on_every_subagent_span(self):
        # Foundry finds an agent's spans by gen_ai.agent.id, so the subagents
        # carry the root's ID; their gen_ai.agent.name stays their own.
        for fmt in ("otlp", "otlp-genai"):
            with self.subTest(format=fmt):
                path = os.path.join(self.root, f"{fmt}.json")
                code, _, _ = self.export(
                    "--format", fmt, "--include-subagents", "--agent-id", AGENT_ID,
                    "--output", path,
                )
                self.assertEqual(code, 0)
                with open(path, encoding="utf-8") as f:
                    payload = json.load(f)
                self.assertOneTrace(payload, fmt)
                self.assertEqual(_agent_ids(payload), [AGENT_ID] * 4)
                if fmt == "otlp-genai":
                    roots = [s for s in _spans(payload) if s["name"].startswith("invoke_agent")]
                    self.assertEqual(
                        [_attribute(s, "gen_ai.agent.name") for s in roots], ["probe", "probe"],
                    )
        self.collector.script((200, b"", 0.0))
        result = self.export(
            "--format", "otlp-genai", "--include-subagents", "--endpoint", self.base,
            "--agent-id", AGENT_ID,
        )
        self.assertEqual(result[0], 0)
        [post] = self.collector.received()
        self.assertEqual(_agent_ids(json.loads(post.body)), [AGENT_ID] * 4)

    def test_refusals(self):
        not_used = "it exports one OTLP trace with --format otlp or otlp-genai"
        cases = (
            ((), "--include-subagents is not used with --format json; use --format otlp or otlp-genai"),
            (("--format", "csv"), "--include-subagents is not used with --format csv; use --format otlp or otlp-genai"),
            (("--format", "ndjson"), "--include-subagents is not used with --format ndjson; use --format otlp or otlp-genai"),
            (("--format", "temporal"), "--include-subagents is not used with --format temporal; use --format otlp or otlp-genai"),
            (("--format", "otlp", "--anonymize"), f"--include-subagents is not used with --anonymize; {not_used}"),
            (("--format", "otlp", "--scores"), f"--include-subagents is not used with --scores; {not_used}"),
            (("--format", "otlp", "--metrics"), f"--include-subagents is not used with --metrics; {not_used}"),
            (("--format", "otlp", "--backend", "otlp"), f"--include-subagents is not used with --backend; {not_used}"),
            (("--format", "otlp", "--endpoint", ""), "invalid --endpoint value: it is empty"),
            (("--format", "otlp", "--protocol", "http/protobuf"),
             "--protocol is used only with --endpoint; OTLP files are always JSON"),
        )
        for flags, line in cases:
            with self.subTest(flags=flags):
                before = _tree(self.root)
                self.assertEqual(self.export(*flags, "--include-subagents"), (1, "", line + "\n"))
                self.assertEqual(_tree(self.root), before)
                self.assertEqual(self.collector.received(), [])

    def test_unknown_session(self):
        code, out, err = self.export("--format", "otlp", "--include-subagents", session_id="nosuch")
        self.assertEqual((code, out, err), (1, "", "Session not found: nosuch\n"))
        self.assertEqual(os.listdir(self.cwd), [])

    def test_subagent_with_unusable_times_is_named(self):
        from agent_trace.event_data import UnusableTimestampError

        # A second subagent, so the tree sorts children by start time.
        self.store.create_session(SessionMeta(
            agent_name="probe", parent_session_id=self.session_id, depth=1,
        ))
        path = os.path.join(self.trace_dir, self.child_id, "meta.json")
        with open(path, encoding="utf-8") as f:
            meta = json.load(f)
        meta["started_at"] = "soon"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        for fmt in ("otlp", "otlp-genai"):
            with self.subTest(format=fmt):
                with self.assertRaises(UnusableTimestampError) as caught:
                    self.export("--format", fmt, "--include-subagents")
                self.assertIn(f"session {self.child_id} started_at", str(caught.exception))
                self.assertEqual(os.listdir(self.cwd), [])

    def test_non_string_parent_event_id_parents_to_the_session_root(self):
        path = os.path.join(self.trace_dir, self.child_id, "meta.json")
        with open(path, encoding="utf-8") as f:
            meta = json.load(f)
        for value in ([self.call_id], {"id": self.call_id}, 5, True):
            meta["parent_event_id"] = value
            with open(path, "w", encoding="utf-8") as f:
                json.dump(meta, f)
            with self.subTest(value=value):
                out_path = os.path.join(self.root, "tree.json")
                code, _, _ = self.export("--format", "otlp", "--include-subagents", "--output", out_path)
                self.assertEqual(code, 0)
                with open(out_path, encoding="utf-8") as f:
                    spans = json.load(f)["resourceSpans"][0]["scopeSpans"][0]["spans"]
                roots = [s for s in spans if s["name"].startswith("agent-session")]
                self.assertEqual(roots[1]["parentSpanId"], roots[0]["spanId"])

    def test_conversion_error_is_one_line(self):
        # The GenAI conversion is patched to raise ValueError for the subagent
        # only. The root converts.
        convert = otlp.session_to_otlp_genai

        def fail_for_the_subagent(meta, *args, **kwargs):
            if meta.session_id == self.child_id:
                raise ValueError("no spans")
            return convert(meta, *args, **kwargs)

        path = os.path.join(self.root, "tree.json")
        with patch("agent_trace.otlp.session_to_otlp_genai", side_effect=fail_for_the_subagent):
            self.assertEqual(
                self.export("--format", "otlp-genai", "--include-subagents", "--output", path),
                (1, "", "OTLP export failed: no spans\n"),
            )
            self.assertEqual(
                self.export("--format", "otlp-genai", "--include-subagents", "--endpoint", self.base),
                (1, "", "OTLP export failed: no spans\n"),
            )
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.collector.received(), [])
        self.assertEqual(os.listdir(self.cwd), [])


class TestExportWithoutEndpoint(_ExportCase):
    """Without --endpoint, export works as before."""

    def test_header_is_not_read(self):
        code, out, err = self.export("--format", "otlp", "--header", "not a header")
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(os.listdir(self.cwd), [f"trace-{self.session_id[:12]}-otlp.json"])

    def test_ndjson(self):
        code, out, err = self.export("--format", "ndjson")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(out.splitlines()), 2)

    def test_protocol_is_refused(self):
        for flags in (("--format", "otlp"), ("--format", "otlp-genai", "--output", "x.json"), ()):
            with self.subTest(flags=flags):
                result = self.export(*flags, "--protocol", "http/protobuf")
                self.assertEqual(result, (
                    1, "", "--protocol is used only with --endpoint; OTLP files are always JSON\n",
                ))
                self.assertEqual(os.listdir(self.cwd), [])

    def test_files_are_json_whatever_the_variables_say(self):
        # The variables are read only with --endpoint, so even a value
        # --endpoint would refuse is ignored here.
        traces, generic = PROTOCOL_ENV_VARS
        for env in ({traces: "http/protobuf"}, {generic: "grpc"}):
            with self.subTest(env=env), patch.dict(os.environ, env):
                code, out, err = self.export("--format", "otlp-genai", "--output", "out.json")
                self.assertEqual((code, out), (0, ""))
                with open(os.path.join(self.cwd, "out.json"), encoding="utf-8") as f:
                    self.assertIn("resourceSpans", json.load(f))
                os.remove(os.path.join(self.cwd, "out.json"))


class TestExportAgentId(_CollectorCase):
    """--agent-id, else AGENT_STRACE_AGENT_ID, puts gen_ai.agent.id on every
    span, so a Foundry external agent with that ID finds them (#586)."""

    def payload(self, *flags: str) -> dict:
        """Export to out.json with *flags*, return the payload and remove it."""
        code, out, err = self.export(*flags, "--output", "out.json")
        self.assertEqual((code, out), (0, ""), err)
        path = os.path.join(self.cwd, "out.json")
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
        os.remove(path)
        return payload

    def test_every_span_in_a_file(self):
        for fmt in FORMATS:
            with self.subTest(format=fmt):
                ids = _agent_ids(self.payload("--format", fmt, "--agent-id", AGENT_ID))
                self.assertEqual(ids, [AGENT_ID] * 2)

    def test_every_span_sent(self):
        for fmt in FORMATS:
            with self.subTest(format=fmt):
                self.collector.script((200, b"", 0.0), (200, b"", 0.0))
                args = ("--format", fmt, "--endpoint", self.base, "--agent-id", AGENT_ID)
                self.assertEqual(self.export(*args)[0], 0)
                self.assertEqual(self.export(*args, "--protocol", "http/protobuf")[0], 0)
                sent_json, sent_protobuf = self.collector.received()
                payload = json.loads(sent_json.body)
                self.assertEqual(_agent_ids(payload), [AGENT_ID] * 2)
                self.assertEqual(sent_protobuf.body, encode_trace_request(payload))

    def test_variable(self):
        with patch.dict(os.environ, {otlp.AGENT_ID_ENV: "from-env"}):
            for fmt in FORMATS:
                with self.subTest(format=fmt):
                    self.assertEqual(
                        _agent_ids(self.payload("--format", fmt)), ["from-env"] * 2,
                    )
            self.collector.script((200, b"", 0.0))
            self.assertEqual(self.export("--format", "otlp-genai", "--endpoint", self.base)[0], 0)
            [post] = self.collector.received()
            self.assertEqual(_agent_ids(json.loads(post.body)), ["from-env"] * 2)
            # The flag wins.
            ids = _agent_ids(self.payload("--format", "otlp-genai", "--agent-id", AGENT_ID))
            self.assertEqual(ids, [AGENT_ID] * 2)

    def test_absent_or_empty_variable_sends_none(self):
        for env in ({}, {otlp.AGENT_ID_ENV: ""}, {otlp.AGENT_ID_ENV: " \t"}):
            with patch.dict(os.environ, env):
                for fmt in FORMATS:
                    with self.subTest(env=env, format=fmt):
                        self.assertEqual(_agent_ids(self.payload("--format", fmt)), [None] * 2)

    def test_value_is_sent_as_given(self):
        value = " agent v1/é "
        self.assertEqual(
            _agent_ids(self.payload("--format", "otlp-genai", "--agent-id", value)), [value] * 2,
        )

    def test_empty_flag_is_refused(self):
        line = "invalid --agent-id value: it is empty\n"
        with patch.dict(os.environ, {otlp.AGENT_ID_ENV: "from-env"}):
            for value in ("", " ", "\t"):
                for flags in (
                    ("--format", "otlp-genai"),
                    ("--format", "otlp", "--endpoint", self.base),
                    ("--format", "temporal", "--endpoint", self.base),
                    ("--format", "otlp-genai", "--include-subagents"),
                ):
                    with self.subTest(value=value, flags=flags):
                        self.assertEqual(
                            self.export(*flags, f"--agent-id={value}"), (1, "", line),
                        )
        self.assertEqual(self.collector.received(), [])
        self.assertEqual(os.listdir(self.cwd), [])

    def test_flag_where_it_is_not_used_is_refused(self):
        for flags, used_with in (
            ((), "--format json"),
            (("--format", "csv"), "--format csv"),
            (("--format", "ndjson"), "--format ndjson"),
            (("--format", "eu-ai-act"), "--format eu-ai-act"),
            (("--format", "otlp", "--anonymize"), "--anonymize"),
            (("--format", "otlp", "--scores"), "--scores"),
            (("--format", "otlp", "--metrics"), "--metrics"),
            (("--format", "otlp", "--backend", "otlp"), "--backend"),
        ):
            with self.subTest(flags=flags):
                self.assertEqual(self.export(*flags, "--agent-id", AGENT_ID), (
                    1, "", f"--agent-id is not used with {used_with}; {FORMATS_HINT}\n",
                ))
        self.assertEqual(os.listdir(self.cwd), [])

    def test_variable_is_ignored_where_it_is_not_used(self):
        with patch.dict(os.environ, {otlp.AGENT_ID_ENV: "from-env"}):
            code, out, err = self.export("--format", "ndjson")
        self.assertEqual((code, err, len(out.splitlines())), (0, "", 2))
        self.assertNotIn("from-env", out)


if __name__ == "__main__":
    unittest.main()
