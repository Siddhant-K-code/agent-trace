"""Tests for the server-side event collector (issue #101)."""

import io
import hashlib
import http.client
import json
import math
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from urllib.parse import quote
from pathlib import Path

from agent_trace.audit import verify_chain
from agent_trace.cli import build_parser, cmd_export
from agent_trace.collector_client import CollectorClient, CollectorClientError
from agent_trace.hooks import handle_session_end, handle_session_start
from agent_trace.integrations._base import emit
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.server import (
    DEFAULT_MAX_BODY_BYTES,
    REFUSAL_CODES,
    REFUSED_LIMIT,
    CollectorHandler,
    _make_handler,
    cmd_server,
    resolve_server_host,
    send_event_to_endpoint,
    send_session_meta_to_endpoint,
)
from agent_trace.store import TraceStore
from agent_trace.watch import EventStreamer, StreamConfig
from http import HTTPStatus
from http.server import HTTPServer

try:
    from _redirect_servers import ALL_REDIRECTS, REDIRECT_NOTE, RedirectServers
    from test_fileutil import RAW_SEPARATORS
    from test_store import (
        OTHER_SESSION, OTHER_TENANT, event_line, make_run1_not_a_session,
        name_other_session_in_meta, write_session_lines,
    )
except ImportError:
    from tests._redirect_servers import ALL_REDIRECTS, REDIRECT_NOTE, RedirectServers
    from tests.test_fileutil import RAW_SEPARATORS
    from tests.test_store import (
        OTHER_SESSION, OTHER_TENANT, event_line, make_run1_not_a_session,
        name_other_session_in_meta, write_session_lines,
    )

try:
    import _no_telemetry  # noqa: F401
except ImportError:
    from tests import _no_telemetry  # noqa: F401


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_store() -> tuple[TraceStore, str]:
    tmpdir = tempfile.mkdtemp()
    return TraceStore(tmpdir), tmpdir


def _start_test_server(store: TraceStore) -> tuple[HTTPServer, int, threading.Thread]:
    """Start a test server on a random port. Returns (server, port, thread)."""
    lock = threading.Lock()
    handler = _make_handler(store, lock)
    server = HTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


def _get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read()


def _post(
    url: str, body: bytes, content_type: str = "application/json",
    headers: dict | None = None,
) -> tuple[int, bytes]:
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": content_type, **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class TestDashboardBinding(unittest.TestCase):
    def test_dashboard_defaults_to_loopback(self):
        self.assertEqual(
            resolve_server_host(None, dashboard=True, auth_key=""),
            "127.0.0.1",
        )

    def test_collector_without_dashboard_keeps_remote_default(self):
        self.assertEqual(
            resolve_server_host(None, dashboard=False, auth_key=""),
            "0.0.0.0",
        )

    def test_unauthenticated_remote_dashboard_is_rejected(self):
        for host in ("0.0.0.0", "::", "192.0.2.10", "dashboard.example"):
            with self.subTest(host=host):
                with self.assertRaisesRegex(
                    ValueError,
                    "unauthenticated dashboard access is limited to loopback",
                ):
                    resolve_server_host(host, dashboard=True, auth_key="")

    def test_authenticated_remote_dashboard_is_allowed(self):
        self.assertEqual(
            resolve_server_host("0.0.0.0", dashboard=True, auth_key="ast_test"),
            "0.0.0.0",
        )

    def test_loopback_dashboard_does_not_require_auth(self):
        for host in ("127.0.0.1", "127.0.0.2", "::1", "localhost"):
            with self.subTest(host=host):
                self.assertEqual(
                    resolve_server_host(host, dashboard=True, auth_key=""),
                    host,
                )


# ---------------------------------------------------------------------------
# Health endpoint
# ---------------------------------------------------------------------------

class TestHealthEndpoint(unittest.TestCase):
    def setUp(self):
        self.store, _ = _make_store()
        self.server, self.port, _ = _start_test_server(self.store)
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()

    def test_health_returns_200(self):
        status, body = _get(f"{self.base}/health")
        self.assertEqual(status, 200)

    def test_health_returns_ok(self):
        status, body = _get(f"{self.base}/health")
        data = json.loads(body)
        self.assertEqual(data["status"], "ok")

    def test_health_includes_session_count(self):
        status, body = _get(f"{self.base}/health")
        data = json.loads(body)
        self.assertIn("sessions", data)


# ---------------------------------------------------------------------------
# POST /events
# ---------------------------------------------------------------------------

class TestPostEvents(unittest.TestCase):
    def setUp(self):
        self.store, _ = _make_store()
        self.server, self.port, _ = _start_test_server(self.store)
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()

    def _make_event_ndjson(self, session_id: str, n: int = 1) -> bytes:
        lines = []
        for i in range(n):
            ev = TraceEvent(
                event_type=EventType.TOOL_CALL,
                session_id=session_id,
                data={"tool_name": "Bash", "arguments": {"command": f"echo {i}"}},
            )
            lines.append(ev.to_json())
        return "\n".join(lines).encode("utf-8")

    def test_post_events_returns_200(self):
        sid = "test-session-001"
        body = self._make_event_ndjson(sid, 2)
        status, resp = _post(f"{self.base}/events", body, "application/x-ndjson")
        self.assertIn(status, (200, 202))

    def test_post_events_accepted_count(self):
        sid = "test-session-002"
        body = self._make_event_ndjson(sid, 3)
        status, resp = _post(f"{self.base}/events", body, "application/x-ndjson")
        data = json.loads(resp)
        self.assertEqual(data["accepted"], 3)

    def test_post_events_stored_on_disk(self):
        sid = "test-session-003"
        body = self._make_event_ndjson(sid, 2)
        _post(f"{self.base}/events", body, "application/x-ndjson")
        time.sleep(0.05)
        events = self.store.load_events(sid)
        self.assertEqual(len(events), 2)

    def test_post_events_auto_creates_session(self):
        sid = "auto-created-session"
        body = self._make_event_ndjson(sid, 1)
        _post(f"{self.base}/events", body, "application/x-ndjson")
        time.sleep(0.05)
        self.assertTrue(self.store.session_exists(sid))

    def test_post_events_empty_body_returns_200(self):
        status, resp = _post(f"{self.base}/events", b"", "application/x-ndjson")
        self.assertIn(status, (200, 202))

    def test_post_events_invalid_json_counted_as_error(self):
        body = b"not valid json\n"
        status, resp = _post(f"{self.base}/events", body, "application/x-ndjson")
        data = json.loads(resp)
        self.assertGreater(data["errors"], 0)

    def test_post_events_keeps_a_raw_line_separator_inside_a_value(self):
        # JS JSON.stringify and serde_json leave these characters raw.
        for separator in RAW_SEPARATORS:
            with self.subTest(separator=hex(ord(separator))):
                sid = f"raw-separator-{ord(separator):04x}"
                records = [
                    {"event_type": "tool_call", "session_id": sid, "timestamp": 1.0,
                     "data": {"tool_name": "Bash",
                              "arguments": {"command": f"echo a{separator}b"}}},
                    {"event_type": "tool_result", "session_id": sid, "timestamp": 2.0,
                     "data": {"tool_name": "Bash", "result": "ok"}},
                ]
                body = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
                status, resp = _post(
                    f"{self.base}/events", body.encode("utf-8"), "application/x-ndjson"
                )
                self.assertEqual((status, json.loads(resp)), (200, {"accepted": 2, "errors": 0}))
                events = self.store.load_events(sid)
                self.assertEqual(
                    [event.event_type for event in events],
                    [EventType.TOOL_CALL, EventType.TOOL_RESULT],
                )
                self.assertEqual(events[0].data["arguments"]["command"], f"echo a{separator}b")


_SECRET = "SECRET-DATA-VALUE"
_NO_DATA = object()


def _event_record(session_id: str, event_id: str, data: object = _NO_DATA) -> dict:
    record = {
        "event_type": "tool_call",
        "timestamp": 1760000000.0,
        "event_id": event_id,
        "session_id": session_id,
    }
    if data is not _NO_DATA:
        record["data"] = data
    return record


_GOOD_TIMESTAMP = 1767225600.5
_BIG_INT = int("1" + "0" * 400)
# Not a Unix time in seconds. Each is valid JSON that json.dumps can write.
_BAD_TIMESTAMPS = (
    ("iso-text", "2026-01-01T00:00:00Z"),
    ("null", None),
    ("true", True),
    ("object", {"key": _SECRET}),
    ("nan", float("nan")),
    ("infinity", float("inf")),
    ("negative", -5),
    ("1e300", 1e300),
    ("milliseconds", 1767225600000),
    ("400-digit-int", _BIG_INT),
)
_TIMESTAMP_REFUSAL = (
    "[server] Refused one tool_call event because its timestamp is not a Unix "
    "time in seconds."
)


def _timed_record(session_id: str, event_id: str, timestamp: object) -> dict:
    record = _event_record(session_id, event_id, {"tool_name": event_id})
    record["timestamp"] = timestamp
    return record


def _without_access_log(stderr: str) -> list[str]:
    return [line for line in stderr.splitlines() if not line.startswith('[server] "')]


class TestPostEventsNonObjectData(unittest.TestCase):
    """POST /events refuses an event whose data is present but not an object.

    It also refuses an event whose timestamp is not a Unix time in seconds.
    """

    def setUp(self):
        self.store, _ = _make_store()
        self.server, self.port, _ = _start_test_server(self.store)
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _post_records(self, *records: dict) -> tuple[int, dict, str]:
        """POST one NDJSON line per record. Returns status, body, and server stderr."""
        body = "".join(json.dumps(record) + "\n" for record in records)
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            status, resp = _post(
                f"{self.base}/events", body.encode("utf-8"), "application/x-ndjson"
            )
        return status, json.loads(resp), stderr.getvalue()

    def _stored(self, session_id: str) -> list[dict]:
        path = self.store.base_dir / session_id / "events.ndjson"
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_each_non_object_data_type_is_refused(self):
        for name, data, phrase in (
            ("array", [_SECRET], "an array"),
            ("string", _SECRET, "a string"),
            ("empty-string", "", "a string"),
            ("number", 42, "a number"),
            ("zero", 0, "a number"),
            ("float", 4.5, "a number"),
            ("true", True, "a boolean"),
            ("false", False, "a boolean"),
            ("null", None, "null"),
        ):
            with self.subTest(data=name):
                session_id = f"refused-{name}"
                status, resp, stderr = self._post_records(
                    _event_record(session_id, "evt-1", data)
                )
                self.assertEqual(status, 202)
                self.assertEqual(resp, {
                    "accepted": 0, "errors": 1,
                    "refused": [{"line": 1, "code": "invalid_data"}],
                })
                self.assertFalse(self.store.session_exists(session_id))
                self.assertIn(
                    "[server] Refused one tool_call event because its data is "
                    f"{phrase}, not an object.\n",
                    stderr,
                )

    def test_each_unusable_timestamp_is_refused(self):
        for name, timestamp in _BAD_TIMESTAMPS:
            with self.subTest(timestamp=name):
                session_id = f"bad-time-{name}"
                status, resp, stderr = self._post_records(
                    _timed_record(session_id, "evt-1", timestamp)
                )
                self.assertEqual(status, 202)
                self.assertEqual(resp, {
                    "accepted": 0, "errors": 1,
                    "refused": [{"line": 1, "code": "invalid_timestamp"}],
                })
                self.assertFalse((self.store.base_dir / session_id).exists())
                lines = _without_access_log(stderr)
                self.assertEqual(lines, [_TIMESTAMP_REFUSAL])
                self.assertNotRegex(lines[0], r"\d")
                for shown in (json.dumps(timestamp), str(timestamp), _SECRET):
                    self.assertNotIn(shown.lower(), lines[0].lower())

    def test_good_or_absent_timestamp_is_stored(self):
        absent = _timed_record("absent-time", "evt-1", None)
        del absent["timestamp"]
        before = time.time()
        for record in (_timed_record("good-time", "evt-1", _GOOD_TIMESTAMP), absent):
            with self.subTest(session=record["session_id"]):
                status, resp, stderr = self._post_records(record)
                self.assertEqual(status, 200)
                self.assertEqual(resp, {"accepted": 1, "errors": 0})
                self.assertEqual(_without_access_log(stderr), [])
        self.assertEqual(
            [event["timestamp"] for event in self._stored("good-time")], [_GOOD_TIMESTAMP]
        )
        [stored] = self._stored("absent-time")
        self.assertGreaterEqual(stored["timestamp"], before)
        self.assertLessEqual(stored["timestamp"], time.time())

    def test_object_events_around_a_refused_event_are_stored_in_order(self):
        session_id = "mixed-batch"
        status, resp, _ = self._post_records(
            _event_record(session_id, "evt-1", {"tool_name": "first"}),
            _event_record(session_id, "evt-2", [_SECRET]),
            _event_record(session_id, "evt-3", {"tool_name": "third"}),
        )
        self.assertEqual(status, 202)
        self.assertEqual(resp, {
            "accepted": 2, "errors": 1, "refused": [{"line": 2, "code": "invalid_data"}],
        })
        stored = self._stored(session_id)
        self.assertEqual([event["event_id"] for event in stored], ["evt-1", "evt-3"])
        self.assertEqual(
            [event["data"] for event in stored],
            [{"tool_name": "first"}, {"tool_name": "third"}],
        )
        # The server computes prev_hash from what it stored, so the chain holds.
        self.assertTrue(verify_chain(self.store, session_id).ok)

    def test_events_around_a_refused_timestamp_are_stored_in_order(self):
        session_id = "mixed-times"
        status, resp, _ = self._post_records(
            _timed_record(session_id, "evt-1", _GOOD_TIMESTAMP),
            _timed_record(session_id, "evt-2", 1767225600000),
            _timed_record(session_id, "evt-3", _GOOD_TIMESTAMP + 1),
        )
        self.assertEqual(status, 202)
        self.assertEqual(resp, {
            "accepted": 2, "errors": 1, "refused": [{"line": 2, "code": "invalid_timestamp"}],
        })
        stored = self._stored(session_id)
        self.assertEqual([event["event_id"] for event in stored], ["evt-1", "evt-3"])
        self.assertEqual(
            [event["timestamp"] for event in stored], [_GOOD_TIMESTAMP, _GOOD_TIMESTAMP + 1]
        )
        self.assertTrue(verify_chain(self.store, session_id).ok)

    def test_event_without_data_is_stored_with_an_empty_object(self):
        session_id = "no-data-key"
        status, resp, stderr = self._post_records(_event_record(session_id, "evt-1"))
        self.assertEqual(status, 200)
        self.assertEqual(resp, {"accepted": 1, "errors": 0})
        self.assertEqual([event["data"] for event in self._stored(session_id)], [{}])
        self.assertNotIn("Refused", stderr)

    def test_object_with_a_wrong_typed_field_is_stored(self):
        session_id = "wrong-typed-field"
        status, resp, _ = self._post_records(
            _event_record(session_id, "evt-1", {"tool_name": 5})
        )
        self.assertEqual(status, 200)
        self.assertEqual(resp, {"accepted": 1, "errors": 0})
        self.assertEqual(
            [event["data"] for event in self._stored(session_id)], [{"tool_name": 5}]
        )

    def test_batch_of_only_refused_events_creates_no_session(self):
        session_id = "only-refused"
        status, resp, _ = self._post_records(
            _event_record(session_id, "evt-1", [_SECRET]),
            _event_record(session_id, "evt-2", _SECRET),
        )
        self.assertEqual(status, 202)
        self.assertEqual(resp, {"accepted": 0, "errors": 2, "refused": [
            {"line": 1, "code": "invalid_data"}, {"line": 2, "code": "invalid_data"},
        ]})
        self.assertFalse((self.store.base_dir / session_id).exists())
        self.assertEqual(self.store.list_sessions(), [])

    def test_batch_of_only_refused_timestamps_creates_no_session(self):
        session_id = "only-bad-times"
        status, resp, _ = self._post_records(
            _timed_record(session_id, "evt-1", -5),
            _timed_record(session_id, "evt-2", None),
        )
        self.assertEqual(status, 202)
        self.assertEqual(resp, {"accepted": 0, "errors": 2, "refused": [
            {"line": 1, "code": "invalid_timestamp"}, {"line": 2, "code": "invalid_timestamp"},
        ]})
        self.assertFalse((self.store.base_dir / session_id).exists())
        self.assertEqual(self.store.list_sessions(), [])

    def test_refusal_lines_have_no_data_values_or_event_ids(self):
        _, _, stderr = self._post_records(
            _event_record("leak-check", "SECRET-EVENT-ID-1", [_SECRET, {"key": _SECRET}]),
            _event_record("leak-check", "SECRET-EVENT-ID-2", _SECRET),
        )
        self.assertNotIn(_SECRET, stderr)
        self.assertNotIn("SECRET-EVENT-ID", stderr)
        self.assertEqual(
            [line for line in stderr.splitlines() if "Refused" in line],
            [
                "[server] Refused one tool_call event because its data is an array, "
                "not an object.",
                "[server] Refused one tool_call event because its data is a string, "
                "not an object.",
            ],
        )


def _line(**fields) -> str:
    """Return one POST /events line: a stored tool_call, with fields set or removed (None)."""
    record = {"event_type": "tool_call", "timestamp": 1767225600, "session_id": "refused-lines",
              "data": {"tool_name": "Bash"}}
    record.update(fields)
    return json.dumps({key: value for key, value in record.items() if value is not None})


# The code this server never sends: the seq check is pending.
_NOT_SENT = {"invalid_seq"}


class TestPostEventsRefusedLines(unittest.TestCase):
    """POST /events lists its refused lines by line number, seq and code."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TraceStore(tmp.name, use_workspace_env=False)
        server = HTTPServer(("127.0.0.1", 0), _make_handler(self.store, threading.Lock()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        self.sent: set[str] = set()

    def post(self, body: str | bytes, headers: dict | None = None) -> tuple[int, dict, str]:
        """POST *body* as is. Returns status, answer and the server's stderr."""
        if isinstance(body, str):
            body = body.encode("utf-8")
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            status, raw = _post(f"{self.base}/events", body, "application/x-ndjson", headers)
        answer = json.loads(raw)
        for entry in answer.get("refused", []):
            self.sent.add(entry["code"])
        return status, answer, stderr.getvalue()

    def refused(self, *lines: str) -> list[dict]:
        """POST *lines*, each refused, and return the refused list."""
        status, answer, _ = self.post("".join(line + "\n" for line in lines))
        self.assertEqual(status, 202, answer)
        self.assertEqual((answer["accepted"], answer["errors"]), (0, len(lines)), answer)
        return answer["refused"]

    def tearDown(self):
        self.assertLessEqual(self.sent, set(REFUSAL_CODES) - _NOT_SENT)

    def test_each_refusal_gets_its_code_and_leaves_no_session(self):
        deep = '{"event_type":"tool_call","timestamp":1.0,"session_id":"deep","data":'
        for code, lines in (
            ("invalid_json", ["not json", "{", '{"event_type": "tool_call"', "{'a': 1}"]),
            ("not_an_object", ["[]", '["tool_call"]', '"text"', "3", "null", "true"]),
            ("invalid_data", [_line(data=[1]), _line(data="text"), _line(data=0)]),
            ("invalid_timestamp", [_line(timestamp="2026-01-01T00:00:00Z"),
                                   _line(timestamp=1767225600000)]),
            ("invalid_session_id", [
                _line(session_id=None), _line(session_id=""), _line(session_id="a/b"),
                _line(session_id=".."), _line(session_id="x" * 129), _line(session_id=12345),
                _line(session_id=0), _line(session_id=True), _line(session_id=False),
                _line(session_id=["refused-lines"]),
                '{"event_type":"tool_call","timestamp":1.0,"session_id":null,"data":{}}',
            ]),
            ("invalid_event", [
                _line(event_type=None), _line(event_type="not_an_event_type"),
                _line(event_type=5), deep + "[" * 200 + "]" * 200 + "}",
                deep + "[" * 100_000 + "]" * 100_000 + "}",
                '{"event_type":"tool_call","timestamp":' + "1" * 5000 + "}",
                _line(tenant_id=5), _line(tenant_id=" "), _line(tenant_id="t" * 257),
                _line(tenant_id="team\x07a"),
            ]),
        ):
            for line in lines:
                with self.subTest(code=code, line=line[:60]):
                    self.assertEqual(self.refused(line), [{"line": 1, "code": code}])
        self.assertEqual(self.store.list_sessions(), [])
        # A number, a boolean or null is not a session ID, so no session is
        # named by its Python text.
        for name in ("12345", "0", "True", "False", "None"):
            self.assertFalse((self.store.base_dir / name).exists(), name)

    def test_a_tenant_other_than_the_sessions_is_tenant_mismatch(self):
        self.store.create_session(SessionMeta(session_id="tagged", tenant_id="team-a"))
        status, answer, stderr = self.post("".join(line + "\n" for line in (
            _line(session_id="tagged", tenant_id="team-b", seq=3),
            _line(session_id="tagged", tenant_id=" team-a ", seq=4),
            _line(session_id="tagged", seq=5),
        )))
        self.assertEqual((status, answer), (202, {
            "accepted": 2, "errors": 1,
            "refused": [{"line": 1, "seq": 3, "code": "tenant_mismatch"}],
        }))
        self.assertEqual(len(self.store.load_events("tagged")), 2)
        self.assertIn("does not match session tenant", stderr)

    def test_a_stored_session_that_cannot_take_the_line_is_session_unreadable(self):
        not_utf8 = write_session_lines(self.store, [event_line(), b'{"event_type": "\xff"}'])
        self.assertEqual(
            self.refused(_line(session_id=not_utf8)),
            [{"line": 1, "code": "session_unreadable"}],
        )
        corrupt = SessionMeta(session_id="corrupt-meta")
        self.store.create_session(corrupt)
        (self.store.base_dir / "corrupt-meta" / "meta.json").write_text("{", encoding="utf-8")
        self.assertEqual(
            self.refused(_line(session_id="corrupt-meta", tenant_id="team-a", seq=2)),
            [{"line": 1, "seq": 2, "code": "session_unreadable"}],
        )

    def test_a_session_that_was_erased_is_invalid_event(self):
        digest = hashlib.sha256(b"erased-session").hexdigest()
        (self.store.base_dir / "tenant-deletions.ndjson").write_text(
            json.dumps({"session_id_sha256": [digest]}) + "\n", encoding="utf-8"
        )
        self.assertEqual(
            self.refused(_line(session_id="erased-session")),
            [{"line": 1, "code": "invalid_event"}],
        )

    def test_a_write_failure_is_internal_error_and_names_the_request(self):
        secret_path = str(self.store.base_dir / "hidden" / "events.ndjson")
        failure = PermissionError(13, "Permission denied", secret_path)
        with mock.patch.object(self.store, "append_event", side_effect=failure):
            status, answer, stderr = self.post(
                _line(seq=7) + "\n", headers={"X-Request-Id": "store-fail-1"}
            )
        self.assertEqual((status, answer), (202, {
            "accepted": 0, "errors": 1,
            "refused": [{"line": 1, "seq": 7, "code": "internal_error"}],
        }))
        self.assertIn("[server] could not store an event (request store-fail-1): ", stderr)
        self.assertNotIn(secret_path, json.dumps(answer))

    def test_line_numbers_count_every_lf_line(self):
        # U+2028, U+2029 and U+0085 are left raw inside a value: only LF ends
        # a line. Lines 1, 3 and 5 are blank and count.
        raw_separators = _line(data={"text": "SEP"}).replace("SEP", "a\u2028b\u2029c\u0085d")
        body = (
            "\n" + _line() + "\n\n" + "not json\r\n" + "   \n"
            + raw_separators + "\n" + "[1]"
        )
        status, answer, _ = self.post(body)
        self.assertEqual((status, answer), (202, {
            "accepted": 2, "errors": 2,
            "refused": [{"line": 4, "code": "invalid_json"}, {"line": 7, "code": "not_an_object"}],
        }))

    def test_only_json_white_space_makes_a_line_blank(self):
        # Space, tab and CR are JSON white space: a line of only those is
        # skipped and keeps its number. Other white space is not JSON, alone
        # or around an event.
        others = ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\xa0", "\u2028", "\u2029")
        body = "".join(
            [" \r\t\r\n", "\r\n", "\n"]
            + [ws + "\n" for ws in others]
            + [others[0] + _line() + "\n", _line() + others[-1] + "\n", " \t" + _line() + "\r\n"]
        )
        status, answer, _ = self.post(body)
        self.assertEqual((status, answer["accepted"], answer["errors"]), (202, 1, 11))
        self.assertEqual(
            answer["refused"],
            [{"line": number, "code": "invalid_json"} for number in range(4, 15)],
        )
        self.assertEqual(len(self.store.load_events("refused-lines")), 1)

    def test_seq_is_listed_only_when_it_is_a_valid_one(self):
        refused = self.refused(
            _line(data=[], seq=1),
            _line(data=[], seq=2**53 - 1),
            *(_line(data=[], seq=value) for value in (0, -1, "1", 2.0, True, 2**53, [1], {})),
            '{"event_type": "tool_call", "data": [], "seq": 1e0}',
            '{"event_type": "not_an_event_type", "seq": 9}',
            '[{"seq": 10}]',
        )
        self.assertEqual(
            [entry.get("seq") for entry in refused],
            [1, 2**53 - 1] + [None] * 9 + [9, None],
        )

    def test_the_list_stops_at_the_limit_and_errors_counts_every_line(self):
        lines = []
        for number in range(1, 151):
            lines.append(_line(seq=number, data=[]))
            if number % 50 == 0:
                lines.append(_line(seq=1000 + number))
        status, answer, _ = self.post("\n".join(lines))
        self.assertEqual(status, 202)
        self.assertEqual((answer["accepted"], answer["errors"]), (3, 150))
        refused = answer["refused"]
        self.assertEqual(len(refused), REFUSED_LIMIT)
        self.assertEqual([entry["seq"] for entry in refused], list(range(1, 101)))
        # Line 51 is the first stored line, so the 100th refused line is line 101.
        self.assertEqual(refused[-1], {"line": 101, "seq": 100, "code": "invalid_data"})

    def test_an_answer_without_refused_lines_has_no_refused(self):
        for body in ("", "\n", _line() + "\n" + _line(seq=1) + "\n"):
            with self.subTest(body=body[:20]):
                status, answer, _ = self.post(body)
                self.assertEqual(status, 200)
                self.assertNotIn("refused", answer)
                self.assertEqual(set(answer), {"accepted", "errors"})

    def test_the_answer_holds_no_text_from_a_line(self):
        self.store.create_session(SessionMeta(session_id="tagged", tenant_id="team-a"))
        secret = "SECRET-LINE-TEXT"
        status, answer, _ = self.post("".join(line + "\n" for line in (
            f"not json {secret}",
            json.dumps([secret]),
            _line(data=[secret], event_id=secret),
            _line(timestamp=secret),
            _line(session_id=f"{secret}/x"),
            _line(event_type=secret),
            _line(session_id="tagged", tenant_id=secret),
            _line(data=[], seq=secret),
        )))
        self.assertEqual((status, answer["errors"]), (202, 8))
        self.assertNotIn(secret, json.dumps(answer))
        for entry in answer["refused"]:
            self.assertLessEqual(set(entry), {"line", "seq", "code"})


class TestShippedClientsReadRefusedAnswers(unittest.TestCase):
    """The hooks, the integrations and watch --stream-to read only the status."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TraceStore(tmp.name, use_workspace_env=False)
        server = HTTPServer(("127.0.0.1", 0), _make_handler(self.store, threading.Lock()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    @staticmethod
    def event(event_id: str, data: object) -> TraceEvent:
        return TraceEvent(
            event_type=EventType.TOOL_CALL, timestamp=1767225600.0,
            event_id=event_id, session_id="shipped", data=data, tenant_id="",
        )

    def test_send_event_to_endpoint_still_counts_a_202_as_sent(self):
        # A 202 now carries refused; the sender reads only the status, as before.
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            stored = send_event_to_endpoint(self.event("good", {"tool_name": "Bash"}), self.base)
            refused = send_event_to_endpoint(self.event("bad", ["not", "an", "object"]), self.base)
        self.assertEqual((stored, refused), (True, True))
        self.assertNotIn("remote send failed", stderr.getvalue())
        self.assertEqual([e.event_id for e in self.store.load_events("shipped")], ["good"])

    def test_watch_stream_to_reports_no_failure_for_a_202(self):
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            streamer = EventStreamer(StreamConfig(
                url=f"{self.base}/events", batch_size=3, flush_interval=60.0
            ))
            streamer.enqueue(self.event("first", {"tool_name": "Bash"}))
            streamer.enqueue(self.event("refused", ["not", "an", "object"]))
            streamer.enqueue(self.event("third", {"tool_name": "Bash"}))
            streamer.stop()
        self.assertNotIn("[stream]", stderr.getvalue())
        self.assertEqual(
            [e.event_id for e in self.store.load_events("shipped")], ["first", "third"]
        )


# ---------------------------------------------------------------------------
# POST /sessions
# ---------------------------------------------------------------------------

class TestPostSessions(unittest.TestCase):
    def setUp(self):
        self.store, _ = _make_store()
        self.server, self.port, _ = _start_test_server(self.store)
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()

    def test_post_session_creates_session(self):
        meta = SessionMeta(agent_name="test-agent")
        body = meta.to_json().encode("utf-8")
        status, resp = _post(f"{self.base}/sessions", body)
        self.assertEqual(status, 200)
        time.sleep(0.05)
        self.assertTrue(self.store.session_exists(meta.session_id))

    def test_post_session_missing_session_id_returns_400(self):
        body = json.dumps({"agent_name": "test"}).encode("utf-8")
        status, resp = _post(f"{self.base}/sessions", body)
        self.assertEqual(status, 400)

    def test_post_session_from_newer_client_with_unknown_field(self):
        # A client one release ahead may send fields this collector does not
        # know. The session is still created and the field is kept.
        meta = json.loads(SessionMeta(session_id="newer-client-001").to_json())
        meta["field_from_a_future_release"] = "kept"
        status, _ = _post(f"{self.base}/sessions", json.dumps(meta).encode("utf-8"))
        self.assertEqual(status, 200)
        stored = self.store.base_dir / "newer-client-001" / "meta.json"
        self.assertEqual(json.loads(stored.read_text())["field_from_a_future_release"], "kept")

    def test_existing_tenant_cannot_be_cleared_or_changed(self):
        meta = SessionMeta(session_id="tenant-session", tenant_id="tenant-a")
        self.store.create_session(meta)
        for tenant_id in ("", "tenant-b"):
            body = json.dumps({
                "session_id": meta.session_id, "tenant_id": tenant_id,
            }).encode("utf-8")
            status, _ = _post(f"{self.base}/sessions", body)
            self.assertEqual(status, 409)
        self.assertEqual(self.store.load_meta(meta.session_id).tenant_id, "tenant-a")

    def test_first_tenant_assignment_retags_existing_events(self):
        meta = SessionMeta(session_id="legacy-tenant-session", tenant_id="")
        self.store.create_session(meta)
        self.store.append_event(meta.session_id, TraceEvent(
            event_type=EventType.USER_PROMPT,
            session_id=meta.session_id,
            data={"prompt": "hello"},
            tenant_id="",
        ))
        body = json.dumps({
            "session_id": meta.session_id, "tenant_id": "tenant-a",
        }).encode("utf-8")

        status, _ = _post(f"{self.base}/sessions", body)

        self.assertEqual(status, 200)
        self.assertEqual(self.store.load_meta(meta.session_id).tenant_id, "tenant-a")
        raw = json.loads(
            (self.store._session_dir(meta.session_id) / "events.ndjson").read_text()
        )
        self.assertEqual(raw["tenant_id"], "tenant-a")

    def test_first_tenant_assignment_rejects_non_string(self):
        meta = SessionMeta(session_id="legacy-invalid-tenant", tenant_id="")
        self.store.create_session(meta)
        body = json.dumps({
            "session_id": meta.session_id,
            "tenant_id": ["tenant-a"],
        }).encode("utf-8")

        status, response = _post(f"{self.base}/sessions", body)

        self.assertEqual(status, 400)
        self.assertIn(b"tenant ID must be a string", response)
        self.assertEqual(self.store.load_meta(meta.session_id).tenant_id, "")

    def test_path_traversal_session_id_is_rejected(self):
        status, _ = _post(
            f"{self.base}/sessions",
            json.dumps({"session_id": "../escape"}).encode("utf-8"),
        )
        self.assertEqual(status, 400)


def _store_files(store: TraceStore) -> dict[str, bytes]:
    """Map each file under the store to its bytes."""
    base = Path(store.base_dir)
    return {
        path.relative_to(base).as_posix(): path.read_bytes()
        for path in base.rglob("*")
        if path.is_file()
    }


def _nested_lists(depth: int) -> str:
    return "[" * depth + "]" * depth


def _nested_objects(depth: int) -> str:
    return '{"a": ' * (depth - 1) + "{}" + "}" * (depth - 1)


def _body(session_id: object, *fields: str) -> bytes:
    """Build a POST /sessions body from the ID and raw '"key": value' texts."""
    return ("{" + ", ".join([f'"session_id": {json.dumps(session_id)}', *fields]) + "}").encode()


# Each case is (label, raw '"key": value' JSON text, the 400 error). The text
# stays raw so NaN, 1e400 and 400-digit numbers reach the server as written.
_REFUSED_FIELDS = [
    ("tool_calls text", '"tool_calls": "lots"', "tool_calls must be a non-negative integer"),
    ("tool_calls negative", '"tool_calls": -1', "tool_calls must be a non-negative integer"),
    ("depth bool", '"depth": true', "depth must be a non-negative integer"),
    ("ended_at text", '"ended_at": "soon"', "ended_at must be a number"),
    ("attribution text", '"attribution": "me"', "attribution must be an object"),
    (
        "tickets text", '"tickets": "PAY-1"',
        "tickets must be a list of objects with a string id",
    ),
    (
        "tickets numbers", '"tickets": [1, 2]',
        "tickets must be a list of objects with a string id",
    ),
    (
        "tickets without an id", '"tickets": [{"source": "env"}]',
        "tickets must be a list of objects with a string id",
    ),
    ("started_at text", '"started_at": "x"', "started_at must be a number"),
    ("started_at bool", '"started_at": true', "started_at must be a number"),
    ("started_at NaN", '"started_at": NaN', "non-finite JSON number 'NaN' is not allowed"),
    ("started_at 1e400", '"started_at": 1e400', "non-finite JSON number 'Infinity' is not allowed"),
    (
        "started_at 400 digits", '"started_at": ' + "9" * 400,
        "started_at must be a finite non-negative number",
    ),
    (
        "total_duration_ms 400 digits", '"total_duration_ms": ' + "9" * 400,
        "total_duration_ms must be a finite non-negative number",
    ),
    ("started_at negative", '"started_at": -5', "started_at must be a finite non-negative number"),
    ("started_at zero", '"started_at": 0', "started_at is required"),
]

# A create keeps unknown keys, so these are refused there. An update ignores them.
_REFUSED_UNKNOWN_KEYS = [
    ("unknown key NaN", '"zzz": NaN', "non-finite JSON number 'NaN' is not allowed"),
    (
        "unknown key 64 nested lists", '"zzz": ' + _nested_lists(64),
        "collector JSON nesting exceeds the limit",
    ),
    (
        "unknown key 64 nested objects", '"zzz": ' + _nested_objects(64),
        "collector JSON nesting exceeds the limit",
    ),
]

# A time sent in milliseconds. CollectorClient reads it, since it is a finite
# number, but datetime.fromtimestamp refuses it, so the store's own commands
# cannot use it.
_MILLISECONDS = "1780000000000"


class TestPostSessionsStoresReadableMeta(unittest.TestCase):
    """POST /sessions stores only metadata that CollectorClient can read, with
    times that list, stats and the tenant commands can use."""

    SESSION = "exist00000000001"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TraceStore(tmp.name, use_workspace_env=False)
        server, port, _ = _start_test_server(self.store)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{port}/sessions"
        status, _ = self.post(_body(self.SESSION, '"started_at": 1780000000.0', '"zzz": 1'))
        self.assertEqual(status, 200)
        # An event, so a tenant tag would show as a rewritten events file.
        self.store.append_event(self.SESSION, TraceEvent(
            event_type=EventType.USER_PROMPT,
            session_id=self.SESSION,
            data={"prompt": "hi"},
        ))

    def post(self, body: bytes) -> tuple[int, dict]:
        status, raw = _post(self.url, body)
        return status, json.loads(raw)

    def test_update_ignores_keys_that_are_not_meta_fields(self):
        before = _store_files(self.store)
        cases = [
            ("method name", '"to_json": "x"'),
            ("unknown-field store", '"_unknown_fields": {"zzz": 1, "tenant_id": "t2"}'),
        ] + [(label, field) for label, field, _ in _REFUSED_UNKNOWN_KEYS]
        for label, field in cases:
            with self.subTest(label):
                status, reply = self.post(_body(self.SESSION, field))
                self.assertEqual(
                    (status, reply), (200, {"session_id": self.SESSION, "status": "ok"})
                )
                self.assertEqual(_store_files(self.store), before)
        self.assertEqual(self.store.list_sessions(tenant_id="t2"), [])

    def test_create_refuses_the_reserved_unknown_fields_key(self):
        before = _store_files(self.store)
        status, reply = self.post(_body("new0000000000001", '"_unknown_fields": {"zzz": 1}'))
        self.assertEqual((status, reply), (400, {"error": "_unknown_fields is a reserved key"}))
        self.assertEqual(_store_files(self.store), before)

    def test_create_refuses_meta_the_client_cannot_read(self):
        before = _store_files(self.store)
        for label, field, error in _REFUSED_FIELDS + _REFUSED_UNKNOWN_KEYS:
            with self.subTest(label):
                status, reply = self.post(_body("new0000000000001", field))
                self.assertEqual((status, reply), (400, {"error": error}))
                self.assertEqual(_store_files(self.store), before)

    def test_update_refuses_meta_the_client_cannot_read(self):
        before = _store_files(self.store)
        for label, field, error in _REFUSED_FIELDS:
            with self.subTest(label):
                status, reply = self.post(_body(self.SESSION, field))
                self.assertEqual((status, reply), (400, {"error": error}))
                self.assertEqual(_store_files(self.store), before)

    def test_nesting_one_level_under_the_limit_is_stored(self):
        for session_id, value in (
            ("deep-lists000000", _nested_lists(63)),
            ("deep-objects0000", _nested_objects(63)),
        ):
            with self.subTest(session_id):
                status, _ = self.post(_body(session_id, f'"zzz": {value}'))
                self.assertEqual(status, 200)
                meta_file = self.store._session_dir(session_id) / "meta.json"
                self.assertEqual(json.loads(meta_file.read_text())["zzz"], json.loads(value))

    def test_refused_update_does_not_tag_the_session(self):
        before = _store_files(self.store)
        status, reply = self.post(
            _body(self.SESSION, '"tenant_id": "t2"', '"tool_calls": "lots"')
        )
        self.assertEqual(
            (status, reply), (400, {"error": "tool_calls must be a non-negative integer"})
        )
        self.assertEqual(_store_files(self.store), before)
        self.assertEqual(self.store.list_sessions(tenant_id="t2"), [])

    def test_create_refuses_a_time_out_of_range(self):
        before = _store_files(self.store)
        for field in ("started_at", "ended_at"):
            with self.subTest(field):
                status, reply = self.post(
                    _body("new0000000000001", f'"{field}": {_MILLISECONDS}')
                )
                self.assertEqual(
                    (status, reply), (400, {"error": f"{field} must be a Unix time in seconds"})
                )
                self.assertFalse(self.store._session_dir("new0000000000001").exists())
                self.assertEqual(_store_files(self.store), before)

    def test_update_refuses_a_time_out_of_range(self):
        before = _store_files(self.store)
        for field in ("started_at", "ended_at"):
            for tenant_field in ([], ['"tenant_id": "t2"']):
                with self.subTest(field=field, new_tenant=bool(tenant_field)):
                    status, reply = self.post(
                        _body(self.SESSION, *tenant_field, f'"{field}": {_MILLISECONDS}')
                    )
                    self.assertEqual(
                        (status, reply), (400, {"error": f"{field} must be a Unix time in seconds"})
                    )
                    self.assertEqual(_store_files(self.store), before)
        self.assertEqual(self.store.list_sessions(tenant_id="t2"), [])

    def test_usable_times_and_a_null_ended_at_are_stored(self):
        times = ('"started_at": 1780000000.5', '"ended_at": 1780000060.5')
        cases = [
            ("create", "new0000000000001", *times),
            ("create ended_at null", "new0000000000002", '"ended_at": null'),
            ("update", self.SESSION, *times),
            ("update ended_at null", self.SESSION, '"ended_at": null'),
        ]
        for label, session_id, *fields in cases:
            with self.subTest(label):
                status, reply = self.post(_body(session_id, *fields))
                self.assertEqual(
                    (status, reply), (200, {"session_id": session_id, "status": "ok"})
                )
                meta_file = self.store._session_dir(session_id) / "meta.json"
                stored = json.loads(meta_file.read_text())
                # A null ended_at is stored as no ended_at.
                for key, value in json.loads("{" + ", ".join(fields) + "}").items():
                    self.assertEqual(stored.get(key), value)

    def test_numeric_session_id_is_stored_as_text(self):
        status, reply = self.post(b'{"session_id": 12345}')
        self.assertEqual((status, reply), (200, {"session_id": "12345", "status": "ok"}))
        meta_file = self.store._session_dir("12345") / "meta.json"
        self.assertEqual(json.loads(meta_file.read_text())["session_id"], "12345")


class TestPostSessionsKeepsTheCollectorReadable(unittest.TestCase):
    """After each POST /sessions, CollectorClient.list_sessions reads every session."""

    KEY = "ast_deadbeef1234567890abcdef123456"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TraceStore(tmp.name, use_workspace_env=False)
        server = HTTPServer(
            ("127.0.0.1", 0), _make_handler(store, threading.Lock(), auth_key=self.KEY)
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def test_client_reads_every_session_the_server_accepted(self):
        client = CollectorClient(self.base, self.KEY)
        plain = "plain00000000001"
        refused = _REFUSED_FIELDS + _REFUSED_UNKNOWN_KEYS
        cases = [("plain create", _body(plain, '"started_at": 1780000000.0'))]
        cases += [
            (f"create {label}", _body(f"new{index:013d}", field))
            for index, (label, field, _) in enumerate(refused)
        ]
        cases += [(f"update {label}", _body(plain, field)) for label, field, _ in refused]
        cases += [
            ("update method name", _body(plain, '"to_json": "x"')),
            ("update unknown-field store", _body(plain, '"_unknown_fields": {"zzz": 1}')),
            ("create 63 nested lists", _body("deep-lists000000", f'"zzz": {_nested_lists(63)}')),
            ("create 63 nested objects", _body("deep-objects0000", f'"zzz": {_nested_objects(63)}')),
            ("create _unknown_fields", _body("reserved00000001", '"_unknown_fields": {"zzz": 1}')),
            ("create numeric ID", b'{"session_id": 12345}'),
        ]
        accepted = set()
        for label, body in cases:
            with self.subTest(label):
                status, raw = _post(
                    f"{self.base}/sessions", body,
                    headers={"Authorization": f"Bearer {self.KEY}"},
                )
                if status == 200:
                    accepted.add(json.loads(raw)["session_id"])
                self.assertEqual({meta.session_id for meta in client.list_sessions()}, accepted)
        self.assertEqual(
            accepted, {plain, "deep-lists000000", "deep-objects0000", "12345"}
        )


class TestHookSessionMetaRoundTrip(unittest.TestCase):
    """The metas the session hooks send pass the check and are stored as sent."""

    def test_start_and_end_metas_are_stored_as_sent(self):
        server_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(server_tmp.cleanup)
        local_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(local_tmp.cleanup)
        server_store = TraceStore(server_tmp.name, redact=False, use_workspace_env=False)
        server, port, _ = _start_test_server(server_store)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        sent = []

        def send_and_record(meta, endpoint):
            body = meta.to_json()
            sent.append((body, send_session_meta_to_endpoint(meta, endpoint)))
            return sent[-1][1]

        hook_session = "a1b2c3d4e5f60718293a"
        meta_file = server_store._session_dir(hook_session[:16]) / "meta.json"
        env = {
            "AGENT_TRACE_DIR": local_tmp.name,
            "AGENT_STRACE_ENDPOINT": f"http://127.0.0.1:{port}",
        }
        with mock.patch.dict(os.environ, env), mock.patch(
            "agent_trace.server.send_session_meta_to_endpoint", side_effect=send_and_record
        ):
            for name in (
                "AGENT_STRACE_AUTH_KEY", "AGENT_STRACE_TENANT_ID", "AGENT_STRACE_WORKSPACE",
                "AGENT_TRACE_REDACT", "AGENT_TRACE_NO_REDACT", "AGENT_STRACE_NO_REDACT",
            ):
                os.environ.pop(name, None)
            handle_session_start({"session_id": hook_session, "source": "startup"})
            self.assertEqual(len(sent), 1)
            self.assertTrue(sent[0][1])
            self.assertEqual(json.loads(meta_file.read_text()), json.loads(sent[0][0]))

            handle_session_end({"session_id": hook_session})
            self.assertEqual(len(sent), 2)
            self.assertTrue(sent[1][1])
            stored = json.loads(meta_file.read_text())
            self.assertEqual(stored, json.loads(sent[1][0]))
            self.assertIn("ended_at", stored)


# ---------------------------------------------------------------------------
# GET /sessions
# ---------------------------------------------------------------------------

class TestGetSessions(unittest.TestCase):
    def setUp(self):
        self.store, _ = _make_store()
        self.server, self.port, _ = _start_test_server(self.store)
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()

    def test_get_sessions_empty(self):
        status, body = _get(f"{self.base}/sessions")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data, [])

    def test_get_sessions_returns_created_sessions(self):
        meta = SessionMeta(agent_name="agent-a")
        self.store.create_session(meta)
        status, body = _get(f"{self.base}/sessions")
        data = json.loads(body)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["session_id"], meta.session_id)


# ---------------------------------------------------------------------------
# GET /sessions/<id>/events
# ---------------------------------------------------------------------------

class TestGetSessionEvents(unittest.TestCase):
    def setUp(self):
        self.store, _ = _make_store()
        self.server, self.port, _ = _start_test_server(self.store)
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()

    def test_get_events_returns_ndjson(self):
        meta = SessionMeta()
        self.store.create_session(meta)
        ev = TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id=meta.session_id,
            data={"tool_name": "Bash"},
        )
        self.store.append_event(meta.session_id, ev)
        status, body = _get(f"{self.base}/sessions/{meta.session_id}/events")
        self.assertEqual(status, 200)
        lines = body.decode("utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        parsed = json.loads(lines[0])
        self.assertEqual(parsed["event_type"], "tool_call")

    def test_get_reads_url_decoded_safe_legacy_id_but_post_rejects_it(self):
        legacy_id = "Legacy café session " + "x" * 130
        session_dir = self.store.base_dir / legacy_id
        session_dir.mkdir()
        meta = SessionMeta(session_id=legacy_id)
        event = TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id=legacy_id,
            data={"tool_name": "Read"},
        )
        (session_dir / "meta.json").write_text(meta.to_json())
        (session_dir / "events.ndjson").write_text(event.to_json() + "\n")
        encoded = quote(legacy_id, safe="")

        status, body = _get(f"{self.base}/sessions/{encoded}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["session_id"], legacy_id)
        status, body = _get(f"{self.base}/sessions/{encoded}/events")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["session_id"], legacy_id)

        status, _ = _post(
            f"{self.base}/sessions", meta.to_json().encode("utf-8")
        )
        self.assertEqual(status, 400)

    def test_get_rejects_url_encoded_path_separator(self):
        encoded = quote("../escape", safe="")
        status, _ = _get(f"{self.base}/sessions/{encoded}/events")
        self.assertEqual(status, 400)

    def test_get_events_unknown_session_returns_404(self):
        status, body = _get(f"{self.base}/sessions/nonexistent/events")
        self.assertEqual(status, 404)


class TestGetRefusedSession(unittest.TestCase):
    """GET answers 400 with the refusal for a session the store refuses to read."""

    def setUp(self):
        self.store, _ = _make_store()
        self.server, self.port, _ = _start_test_server(self.store)
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_meta_and_events_answer_400_with_one_message(self):
        good = event_line()
        meta_names_other = write_session_lines(self.store, [good])
        name_other_session_in_meta(self.store, meta_names_other)
        event_session = write_session_lines(
            self.store, [good, event_line(session_id=OTHER_SESSION)]
        )
        event_tenant = write_session_lines(
            self.store, [event_line(tenant_id=OTHER_TENANT)], tenant_id="team-a"
        )
        unreadable = write_session_lines(self.store, [good, "{"])

        def refused(session_id, reason):
            return f"cannot read session {session_id}: {reason}"

        corrupt_meta = (
            f"session {meta_names_other} has a corrupt meta.json: "
            "metadata session ID does not match its directory"
        )
        cases = [
            (f"/sessions/{meta_names_other}", corrupt_meta),
            (f"/sessions/{meta_names_other}/events", corrupt_meta),
            (f"/sessions/{event_session}/events",
             refused(event_session, "event session ID does not match its directory")),
            (f"/sessions/{event_tenant}/events",
             refused(event_tenant, "event tenant does not match session metadata")),
            (f"/sessions/{unreadable}/events",
             refused(unreadable, "line 2 of events.ndjson is not valid JSON")),
        ]
        for path, message in cases:
            with self.subTest(path=path):
                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    status, body = _get(self.base + path)
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(body), {"error": message})
                self.assertNotIn(OTHER_SESSION, body.decode("utf-8"))
                self.assertNotIn(OTHER_TENANT, body.decode("utf-8"))
                self.assertEqual(_without_access_log(stderr.getvalue()), [])


class TestGetSymlinkedSession(unittest.TestCase):
    """GET answers 404 for a session whose directory or meta.json is a
    symlink, as for a missing session. The link is not followed."""

    MARKER = "outside-the-store-5e2b"

    def serve(self, state: str) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TraceStore(os.path.join(tmp.name, "traces"), use_workspace_env=False)
        store.create_session(SessionMeta(session_id="run1", agent_name=self.MARKER, started_at=1.0))
        store.append_event("run1", TraceEvent(
            EventType.USER_PROMPT, timestamp=1.0, data={"prompt": self.MARKER}
        ))
        store.create_session(SessionMeta(session_id="run10", started_at=2.0))
        make_run1_not_a_session(store.base_dir, Path(tmp.name), state)
        server, port, thread = _start_test_server(store)
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{port}"

    def test_meta_and_events_answer_404(self):
        for state in ("run1 a symlinked directory", "meta.json a symlink"):
            with self.subTest(state=state):
                base = self.serve(state)
                for path in ("/sessions/run1", "/sessions/run1/events"):
                    with self.subTest(path=path):
                        stderr = io.StringIO()
                        with mock.patch("sys.stderr", stderr):
                            status, body = _get(base + path)
                        self.assertEqual(
                            (status, json.loads(body)),
                            (404, {"error": "session not found: run1"}),
                        )
                        self.assertEqual(_without_access_log(stderr.getvalue()), [])
                with mock.patch("sys.stderr", io.StringIO()):
                    status, body = _get(base + "/sessions")
                self.assertEqual(status, 200)
                self.assertEqual([meta["session_id"] for meta in json.loads(body)], ["run10"])
                self.assertNotIn(self.MARKER, body.decode("utf-8"))


# ---------------------------------------------------------------------------
# GET routes on a session whose meta.json nests too deep
# ---------------------------------------------------------------------------

class TestGetCorruptSessionMeta(unittest.TestCase):
    """A meta.json too deep to read answers 400. Session lists skip it."""

    ERROR = {
        "error": "session bbbb2222 has a corrupt meta.json: metadata nests more than 128 levels"
    }
    REFUSED = [
        "/sessions/bbbb2222",
        "/sessions/bbbb2222/events",
        "/api/sessions/bbbb2222/events",
        "/api/sessions/bbbb2222/review",
        "/api/sessions/bbbb2222/compare?other=aaaa1111",
        "/api/sessions/aaaa1111/compare?other=bbbb2222",
        "/api/sessions/bbbb2222/share?mode=minimized",
        "/api/sessions/bbbb2222/otlp",
    ]

    def serve(self, levels: int) -> str:
        """Serve the dashboard for good session aaaa1111 and bbbb2222 nested ``levels`` deep."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TraceStore(tmp.name, use_workspace_env=False)
        store.create_session(SessionMeta(session_id="aaaa1111", started_at=1.0))
        store.create_session(SessionMeta(session_id="bbbb2222", started_at=2.0))
        (store.base_dir / "bbbb2222" / "meta.json").write_text(
            '{"session_id": "bbbb2222", "agent_name": ' + _nested_objects(levels) + "}"
        )
        server = HTTPServer(
            ("127.0.0.1", 0), _make_handler(store, threading.Lock(), dashboard=True)
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_session_routes_answer_400_and_lists_skip_it(self):
        # json.loads raises RecursionError at 1,000,000 levels on every
        # Python. 3,000 levels parses on 3.12 and later, but copying it for
        # the response ran out of stack and dropped the connection.
        for levels in (1_000_000, 3_000):
            base = self.serve(levels)
            for path in self.REFUSED:
                with self.subTest(levels=levels, path=path):
                    status, body = _get(base + path)
                    self.assertEqual((status, json.loads(body)), (400, self.ERROR))
            for path in ("/sessions", "/api/sessions"):
                with self.subTest(levels=levels, path=path):
                    status, body = _get(base + path)
                    self.assertEqual(status, 200)
                    self.assertEqual(
                        [session["session_id"] for session in json.loads(body)], ["aaaa1111"]
                    )

    def test_a_prefix_of_the_session_answers_400_like_its_full_id(self):
        for levels in (1_000_000, 3_000):
            base = self.serve(levels)
            for path in [path.replace("bbbb2222", "bbbb") for path in self.REFUSED]:
                with self.subTest(levels=levels, path=path):
                    stderr = io.StringIO()
                    with mock.patch("sys.stderr", stderr):
                        status, body = _get(base + path)
                    self.assertEqual((status, json.loads(body)), (400, self.ERROR))
                    self.assertEqual(_without_access_log(stderr.getvalue()), [])
            for path, expected in (
                ("/sessions/aaaa", 200),
                ("/sessions/cccc", 404),
                ("/sessions/cccc/events", 404),
            ):
                with self.subTest(levels=levels, path=path):
                    self.assertEqual(_get(base + path)[0], expected)


class TestGetAmbiguousSessionPrefix(unittest.TestCase):
    """A prefix that matches two sessions answers 400 and names both."""

    ERROR = {
        "error": "session ID prefix aaaa matches 2 sessions: aaaa111100000001, aaaa222200000002"
    }
    REFUSED = [
        "/sessions/aaaa",
        "/sessions/aaaa/events",
        "/api/sessions/aaaa/events",
        "/api/sessions/aaaa/review",
        "/api/sessions/aaaa/compare?other=bbbb",
        "/api/sessions/bbbb/compare?other=aaaa",
        "/api/sessions/aaaa/share?mode=minimized",
        "/api/sessions/aaaa/otlp",
    ]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TraceStore(tmp.name, use_workspace_env=False)
        for started, session_id in enumerate(
            ("aaaa111100000001", "aaaa222200000002", "bbbb333300000003"), 1
        ):
            store.create_session(SessionMeta(session_id=session_id, started_at=float(started)))
        server = HTTPServer(
            ("127.0.0.1", 0), _make_handler(store, threading.Lock(), dashboard=True)
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def test_session_routes_answer_400_and_name_the_matches(self):
        for path in self.REFUSED:
            with self.subTest(path=path):
                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    status, body = _get(self.base + path)
                self.assertEqual((status, json.loads(body)), (400, self.ERROR))
                self.assertEqual(_without_access_log(stderr.getvalue()), [])
        for path in ("/sessions/aaaa1", "/sessions/aaaa1/events"):
            with self.subTest(path=path):
                self.assertEqual(_get(self.base + path)[0], 200)


# ---------------------------------------------------------------------------
# send_event_to_endpoint helper
# ---------------------------------------------------------------------------

class TestSendEventToEndpoint(unittest.TestCase):
    def setUp(self):
        self.store, _ = _make_store()
        self.server, self.port, _ = _start_test_server(self.store)
        self.endpoint = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()

    def test_send_event_returns_true_on_success(self):
        ev = TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id="remote-session-1",
            data={"tool_name": "Bash"},
        )
        result = send_event_to_endpoint(ev, self.endpoint)
        self.assertTrue(result)

    def test_send_event_to_bad_endpoint_returns_false(self):
        ev = TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id="x",
            data={},
        )
        result = send_event_to_endpoint(ev, "http://127.0.0.1:1")
        self.assertFalse(result)


class TestSendersRefuseRedirects(unittest.TestCase):
    """A followed redirect re-sent the POST as a GET with no body and the key."""

    def setUp(self):
        self.servers = RedirectServers(self)
        environ = mock.patch.dict(os.environ, {"AGENT_STRACE_AUTH_KEY": "collector-key"})
        environ.start()
        self.addCleanup(environ.stop)

    def _check(self, send, message):
        self.assertTrue(send(self.servers.b.url))
        for status in ALL_REDIRECTS:
            with self.subTest(status=status):
                self.servers.redirect(status)
                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    self.assertFalse(send(self.servers.url))
                detail = f"HTTP Error {status}: {HTTPStatus(status).phrase}{REDIRECT_NOTE}"
                self.assertEqual(stderr.getvalue(), f"[agent-strace] {message}: {detail}\n")
                self.assertEqual(self.servers.a.methods(), ["POST"])
                self.assertEqual(self.servers.b.received(), [])

    def test_event(self):
        ev = TraceEvent(event_type=EventType.TOOL_CALL, session_id="s1", data={"tool_name": "Bash"})
        self._check(lambda url: send_event_to_endpoint(ev, url), "remote send failed")

    def test_session_meta(self):
        meta = SessionMeta(session_id="s1", agent_name="probe")
        self._check(
            lambda url: send_session_meta_to_endpoint(meta, url),
            "remote session meta send failed",
        )


# ---------------------------------------------------------------------------
# CLI registration
# ---------------------------------------------------------------------------

class TestServerCLIRegistered(unittest.TestCase):
    def test_server_in_help(self):
        from agent_trace.cli import main
        old_argv = sys.argv
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        try:
            sys.argv = ["agent-strace", "--help-all"]
            sys.stdout = io.StringIO()
            sys.stderr = io.StringIO()
            try:
                main()
            except SystemExit:
                pass
            output = sys.stdout.getvalue() + sys.stderr.getvalue()
        finally:
            sys.argv = old_argv
            sys.stdout = old_stdout
            sys.stderr = old_stderr
        self.assertIn("server", output)


# ---------------------------------------------------------------------------
# Requests from web pages: the Host and Origin rules
# ---------------------------------------------------------------------------

_HOST_REFUSED = json.dumps({
    "error": (
        "Host not allowed: use localhost or an IP address, "
        "or start the server with --allow-host NAME or --auth-key"
    )
}).encode()
_ORIGIN_REFUSED = json.dumps({
    "error": "POST with an Origin header refused: browser requests are not accepted"
}).encode()
_RULE_KEY = "ast_" + "5" * 32
_SEED = "seedsession001"
_MARKER = "marker-7f3a"
_READ_PATHS = (
    "/",
    "/api/sessions",
    "/sessions",
    "/health",
    f"/session/{_SEED}",
    f"/sessions/{_SEED}/events",
    f"/api/sessions/{_SEED}/share?mode=minimized",
    f"/api/sessions/{_SEED}/otlp",
)


def _forged(port, method, path, *, hosts=(), origin=None, key=None, body=None):
    """Send one request with exactly these Host headers, none by default."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for host in hosts:
            conn.putheader("Host", host)
        if origin is not None:
            conn.putheader("Origin", origin)
        if key is not None:
            conn.putheader("Authorization", f"Bearer {key}")
        if body is not None:
            # What a no-cors fetch from a web page can send without a preflight.
            conn.putheader("Content-Type", "text/plain")
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _session_body(session_id):
    return json.dumps({"session_id": session_id, "agent_name": "probe"}).encode()


def _event_body(session_id):
    event = TraceEvent(
        event_type=EventType.TOOL_CALL,
        session_id=session_id,
        data={"tool_name": "Bash"},
    )
    return event.to_json().encode() + b"\n"


def _seed(store):
    store.create_session(SessionMeta(session_id=_SEED, started_at=1, ended_at=2))
    for event_id, event_type, timestamp in (
        ("start", EventType.SESSION_START, 1),
        ("end", EventType.SESSION_END, 2),
    ):
        store.append_event(_SEED, TraceEvent(
            event_type=event_type,
            timestamp=timestamp,
            session_id=_SEED,
            event_id=event_id,
        ))


class _RuleServerCase(unittest.TestCase):
    """A dashboard server on 127.0.0.1 with one stored session."""

    auth_key = ""
    # Set to make the handler see another bound address without binding it.
    fake_bound_address = ""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TraceStore(tmp.name)
        _seed(self.store)
        handler = _make_handler(
            self.store, threading.Lock(), auth_key=self.auth_key, dashboard=True
        )
        server = HTTPServer(("127.0.0.1", 0), handler)
        self.port = server.server_address[1]
        if self.fake_bound_address:
            server.server_address = (self.fake_bound_address, self.port)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def request(self, method, path, **kwargs):
        return _forged(self.port, method, path, **kwargs)

    def stored(self):
        return sorted(meta.session_id for meta in self.store.list_sessions())


class TestHostRuleOnLoopbackWithoutKey(_RuleServerCase):
    def allowed(self):
        port = self.port
        return (
            ["localhost"],
            [f"LOCALHOST:{port}"],
            [f"127.0.0.1:{port}"],
            ["127.0.0.2"],
            [f"[::1]:{port}"],
            [f"192.0.2.10:{port}"],
            [f"localhost:{port + 1}"],
            # Whitespace around a field value is not part of it.
            [f"localhost:{port} \t"],
            [],
        )

    def refused(self):
        port = self.port
        return (
            ["attacker.test"],
            [f"attacker.test:{port}"],
            ["localhost."],
            [f"localhost.:{port}"],
            [f"foo.localhost:{port}"],
            [""],
            ["localhost:abc"],
            ["localhost:"],
            ["[::1"],
            [f"127.0.0.1:{port}", "attacker.test"],
        )

    def test_allowed_hosts_read_every_route(self):
        for hosts in self.allowed():
            for path in _READ_PATHS:
                with self.subTest(hosts=hosts, path=path):
                    status, _ = self.request("GET", path, hosts=hosts)
                    self.assertEqual(status, 200)

    def test_refused_hosts_get_403_on_every_route(self):
        for hosts in self.refused():
            for path in (*_READ_PATHS, "/no-such-route"):
                with self.subTest(hosts=hosts, path=path):
                    reply = self.request("GET", path, hosts=hosts)
                    self.assertEqual(reply, (403, _HOST_REFUSED))

    def test_post_without_origin_is_stored_whatever_the_host(self):
        # Hook senders in a container reach a loopback collector by another
        # name, such as host.docker.internal.
        hosts = (f"host.docker.internal:{self.port}", f"attacker.test:{self.port}")
        for index, host in enumerate(hosts):
            with self.subTest(host=host):
                meta_session = f"meta{index}"
                status, _ = self.request(
                    "POST", "/sessions", hosts=[host], body=_session_body(meta_session)
                )
                self.assertEqual(status, 200)
                events_session = f"events{index}"
                status, _ = self.request(
                    "POST", "/events", hosts=[host], body=_event_body(events_session)
                )
                self.assertEqual(status, 200)
                self.assertTrue(self.store.session_exists(meta_session))
                self.assertTrue(self.store.session_exists(events_session))


class TestHostRuleOffOnNonLoopbackBind(_RuleServerCase):
    fake_bound_address = "0.0.0.0"

    def test_any_host_reads(self):
        for path in _READ_PATHS:
            with self.subTest(path=path):
                status, _ = self.request("GET", path, hosts=["attacker.test"])
                self.assertEqual(status, 200)


class TestHostRuleOffWithKey(_RuleServerCase):
    auth_key = _RULE_KEY

    def test_any_host_reads_with_the_bearer(self):
        for path in _READ_PATHS:
            with self.subTest(path=path):
                status, _ = self.request(
                    "GET", path, hosts=["attacker.test"], key=_RULE_KEY
                )
                self.assertEqual(status, 200)

    def test_any_host_without_the_bearer_gets_401(self):
        status, _ = self.request("GET", "/sessions", hosts=["attacker.test"])
        self.assertEqual(status, 401)


class _OriginRuleTests:
    """Every POST that carries Origin is refused before anything is stored."""

    def bearer(self):
        return self.auth_key or None

    def test_post_with_origin_is_refused_and_stores_nothing(self):
        port = self.port
        cases = (
            ([f"127.0.0.1:{port}"], "https://attacker.test"),
            ([f"127.0.0.1:{port}"], f"http://127.0.0.1:{port}"),
            ([f"attacker.test:{port}"], f"http://attacker.test:{port}"),
            ([f"127.0.0.1:{port}"], "null"),
            ([f"127.0.0.1:{port}"], ""),
        )
        for hosts, origin in cases:
            for path, body in (
                ("/sessions", _session_body("fromweb")),
                ("/events", _event_body("fromweb")),
            ):
                with self.subTest(hosts=hosts, origin=origin, path=path):
                    reply = self.request(
                        "POST", path, hosts=hosts, origin=origin,
                        key=self.bearer(), body=body,
                    )
                    self.assertEqual(reply, (403, _ORIGIN_REFUSED))
                    self.assertEqual(self.stored(), [_SEED])

    def test_post_with_origin_to_an_unknown_path_is_refused(self):
        reply = self.request(
            "POST", "/no-such-route", hosts=[f"127.0.0.1:{self.port}"],
            origin="https://attacker.test", key=self.bearer(), body=b"{}",
        )
        self.assertEqual(reply, (403, _ORIGIN_REFUSED))

    def test_origin_is_refused_before_the_body_is_read(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("POST", "/sessions", skip_host=True)
            conn.putheader("Host", f"127.0.0.1:{self.port}")
            conn.putheader("Origin", "https://attacker.test")
            if self.bearer():
                conn.putheader("Authorization", f"Bearer {self.bearer()}")
            conn.putheader("Content-Length", "100000")
            conn.endheaders()
            response = conn.getresponse()
            self.assertEqual((response.status, response.read()), (403, _ORIGIN_REFUSED))
        finally:
            conn.close()

    def test_post_without_origin_is_stored(self):
        for path, body in (
            ("/sessions", _session_body("fromclient")),
            ("/events", _event_body("fromclient")),
        ):
            with self.subTest(path=path):
                status, _ = self.request(
                    "POST", path, hosts=[f"127.0.0.1:{self.port}"],
                    key=self.bearer(), body=body,
                )
                self.assertEqual(status, 200)
        self.assertEqual(self.stored(), ["fromclient", _SEED])


class TestOriginRuleOnLoopbackWithoutKey(_OriginRuleTests, _RuleServerCase):
    pass


class TestOriginRuleOnNonLoopbackBind(_OriginRuleTests, _RuleServerCase):
    fake_bound_address = "0.0.0.0"


class TestOriginRuleWithKey(_OriginRuleTests, _RuleServerCase):
    auth_key = _RULE_KEY

    def test_origin_without_the_bearer_gets_403_not_401(self):
        reply = self.request(
            "POST", "/sessions", hosts=[f"127.0.0.1:{self.port}"],
            origin="https://attacker.test", body=_session_body("fromweb"),
        )
        self.assertEqual(reply, (403, _ORIGIN_REFUSED))
        self.assertEqual(self.stored(), [_SEED])


class TestRefusalsDoNotEchoHeaders(_RuleServerCase):
    def test_marker_is_in_neither_the_reply_nor_stderr(self):
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            host_reply = self.request(
                "GET", "/", hosts=[f"{_MARKER}.attacker.test:{self.port}"]
            )
            origin_reply = self.request(
                "POST", "/sessions", hosts=[f"127.0.0.1:{self.port}"],
                origin=f"https://{_MARKER}.attacker.test",
                body=_session_body("fromweb"),
            )
        self.assertEqual(host_reply, (403, _HOST_REFUSED))
        self.assertEqual(origin_reply, (403, _ORIGIN_REFUSED))
        # The access log still records both requests.
        self.assertIn('"GET / HTTP/1.1" 403', stderr.getvalue())
        self.assertIn('"POST /sessions HTTP/1.1" 403', stderr.getvalue())
        self.assertNotIn(_MARKER, stderr.getvalue())


class TestShippedSendersStillDeliver(_RuleServerCase):
    def test_hook_senders_and_emit(self):
        endpoint = f"http://127.0.0.1:{self.port}"
        self.assertTrue(send_session_meta_to_endpoint(
            SessionMeta(session_id="hookmeta", agent_name="probe"), endpoint
        ))
        self.assertTrue(send_event_to_endpoint(TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id="hookevent",
            data={"tool_name": "Bash"},
        ), endpoint))
        with tempfile.TemporaryDirectory() as local, \
                mock.patch.dict(os.environ, {"AGENT_STRACE_ENDPOINT": endpoint}):
            emit(EventType.TOOL_CALL, "emitted", TraceStore(local), tool_name="Bash")
        self.assertEqual(self.stored(), ["emitted", "hookevent", "hookmeta", _SEED])


class TestAllowHostFlag(unittest.TestCase):
    """--allow-host through the parser, cmd_server and run_server."""

    def _start(self, *argv):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        args = build_parser().parse_args(
            ["server", "--port", "0", "--storage", tmp.name, *argv]
        )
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
            self.addCleanup(patcher.stop)
        os.environ.pop("AGENT_STRACE_AUTH_KEY", None)
        thread = threading.Thread(target=cmd_server, args=(args,), daemon=True)
        thread.start()
        self.assertTrue(started.wait(5))
        server = servers[0]
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        _seed(TraceStore(tmp.name))
        return server.server_address[1]

    def _get(self, port, host, path="/api/sessions"):
        return _forged(port, "GET", path, hosts=[host])

    def test_allowed_names_match_whole_and_ignore_case_and_port(self):
        port = self._start(
            "--dashboard",
            "--allow-host", "dash.example.test",
            "--allow-host", "Second.Example.TEST",
        )
        for host in (
            f"dash.example.test:{port}",
            "DASH.example.test",
            f"second.example.test:{port + 1}",
            f"localhost:{port}",
            f"127.0.0.1:{port}",
        ):
            with self.subTest(host=host):
                self.assertEqual(self._get(port, host)[0], 200)
        for host in (
            "evildash.example.test",
            f"www.dash.example.test:{port}",
            f"dash.example.test.attacker.test:{port}",
            f"attacker.test:{port}",
        ):
            with self.subTest(host=host):
                self.assertEqual(self._get(port, host), (403, _HOST_REFUSED))

    def test_loopback_comes_from_the_bound_socket(self):
        # --host localhost is a name, but the socket is bound to 127.0.0.1.
        port = self._start("--host", "localhost", "--dashboard")
        self.assertEqual(self._get(port, f"localhost:{port}")[0], 200)
        self.assertEqual(
            self._get(port, f"attacker.test:{port}"), (403, _HOST_REFUSED)
        )

    def test_collector_without_dashboard_on_loopback(self):
        port = self._start("--host", "127.0.0.1")
        self.assertEqual(self._get(port, f"localhost:{port}", "/sessions")[0], 200)
        self.assertEqual(
            self._get(port, f"attacker.test:{port}", "/sessions"),
            (403, _HOST_REFUSED),
        )

    def test_values_that_are_not_bare_names_exit_2(self):
        for value in (
            "https://dash.example.test/",
            "dash.example.test:80",
            "",
            "dash.example.test/path",
            "*.example.test",
            "dash..example.test",
            "dash.example.test.",
        ):
            with self.subTest(value=value):
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    build_parser().parse_args(["server", "--allow-host", value])
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("argument --allow-host: invalid host name", err.getvalue())


def _refuse_constant(token):
    raise ValueError(f"not JSON: {token}")


def _strict_loads(text):
    """Parse text as JSON that has no bare NaN, Infinity or -Infinity."""
    return json.loads(text, parse_constant=_refuse_constant)


class TestEventsAreStrictJson(unittest.TestCase):
    """The collector stores and serves NaN and infinity as null, as JSON.stringify writes them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.trace_dir = tmp.name
        self.store = TraceStore(tmp.name, redact=False, use_workspace_env=False)
        server = HTTPServer(
            ("127.0.0.1", 0), _make_handler(self.store, threading.Lock(), dashboard=True)
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def served_events(self, session_id):
        """Return the events from both GET routes, parsed strictly."""
        status, body = _get(f"{self.base}/sessions/{session_id}/events")
        self.assertEqual(status, 200)
        ndjson = [_strict_loads(line) for line in body.decode("utf-8").splitlines()]
        status, body = _get(f"{self.base}/api/sessions/{session_id}/events")
        self.assertEqual(status, 200)
        self.assertEqual(_strict_loads(body.decode("utf-8")), ndjson)
        return ndjson

    def stored_lines(self, session_id):
        return (self.store.base_dir / session_id / "events.ndjson").read_text(
            encoding="utf-8"
        ).splitlines()

    def export(self, session_id, fmt):
        args = build_parser().parse_args(
            ["--trace-dir", self.trace_dir, "export", session_id, "--format", fmt]
        )
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(cmd_export(args), 0)
        return out.getvalue()

    def test_posted_nan_and_infinity_are_stored_and_served_as_null(self):
        line = (
            '{"event_type":"tool_call","timestamp":1700000000.0,"event_id":"p1",'
            '"session_id":"srvnan01","duration_ms":Infinity,'
            '"data":{"tool_name":"Bash","arguments":{"v":NaN,"w":[1,-Infinity]}}}'
        )
        status, body = _post(f"{self.base}/events", line.encode(), "application/x-ndjson")
        self.assertEqual((status, json.loads(body)), (200, {"accepted": 1, "errors": 0}))

        (stored,) = [_strict_loads(text) for text in self.stored_lines("srvnan01")]
        self.assertNotIn("duration_ms", stored)
        self.assertEqual(stored["data"]["arguments"], {"v": None, "w": [1, None]})
        self.assertEqual(self.served_events("srvnan01"), [stored])

    def test_an_old_session_with_bare_tokens_loads_verifies_and_is_served_strict(self):
        session_id = "oldnan01"
        self.store.create_session(SessionMeta(session_id=session_id, started_at=1.0))
        records = [
            {"event_type": "session_start", "timestamp": 1.0, "event_id": "e1",
             "session_id": session_id, "data": {"cwd": "/w"}},
            {"event_type": "tool_call", "timestamp": 2.0, "event_id": "e2",
             "session_id": session_id, "duration_ms": float("inf"),
             "data": {"tool_name": "Bash", "arguments": {"x": float("nan"), "y": float("-inf")}}},
            {"event_type": "tool_result", "timestamp": 3.0, "event_id": "e3",
             "session_id": session_id, "parent_id": "e2",
             "data": {"tool_name": "Bash", "result": "ok", "score": float("nan")}},
        ]
        lines = []
        for record in records:
            if lines:
                record = {**record, "prev_hash": hashlib.sha256(lines[-1].encode()).hexdigest()}
            # Written as releases before strict JSON wrote it.
            lines.append(json.dumps(record, separators=(",", ":")))
        old_text = "\n".join(lines) + "\n"
        for token in ("NaN", "Infinity", "-Infinity"):
            self.assertIn(token, old_text)
        events_path = self.store.base_dir / session_id / "events.ndjson"
        events_path.write_text(old_text, encoding="utf-8")

        loaded = self.store.load_events(session_id)
        self.assertTrue(math.isnan(loaded[1].data["arguments"]["x"]))
        self.assertTrue(verify_chain(self.store, session_id).ok)

        exported = _strict_loads(self.export(session_id, "json"))
        self.assertEqual(
            [_strict_loads(text) for text in self.export(session_id, "ndjson").splitlines()],
            exported,
        )
        self.assertEqual(exported[1]["data"]["arguments"], {"x": None, "y": None})
        self.assertNotIn("duration_ms", exported[1])
        self.assertEqual(self.served_events(session_id), exported)

        self.store.append_event(session_id, TraceEvent(
            event_type=EventType.SESSION_END, timestamp=4.0, data={"v": float("nan")},
        ))
        self.assertTrue(verify_chain(self.store, session_id).ok)
        text = events_path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(old_text))
        self.assertEqual(_strict_loads(text[len(old_text):])["data"], {"v": None})


class TestSessionMetaIsStrictJson(unittest.TestCase):
    """GET /sessions and GET /sessions/<id> serve NaN and infinity in meta.json as null."""

    KEY = "ast_deadbeef1234567890abcdef123456"

    # Each case is (session ID, a raw '"key": value' meta.json field, the key,
    # the value served). POST /sessions refuses these numbers, but an older
    # collector or a hand edit can leave them in the store.
    READABLE = [
        ("endinf0000000001", '"ended_at": Infinity', "ended_at", None),
        ("unknown000000001", '"zzz": -Infinity', "zzz", None),
        ("attribution00001", '"attribution": {"user": "a", "score": NaN}',
         "attribution", {"user": "a", "score": None}),
        ("nested0000000001", '"zzz": {"a": [1, Infinity]}', "zzz", {"a": [1, None]}),
    ]
    # org-report --endpoint needs these fields, so it refuses null in them.
    REQUIRED = [
        ("startnan00000001", '"started_at": NaN', "started_at", None),
        ("duration00000001", '"total_duration_ms": NaN', "total_duration_ms", None),
        ("tokens0000000001", '"total_tokens": Infinity', "total_tokens", None),
    ]

    def serve(self):
        """Start an authenticated collector on an empty store. Returns the store and URL."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TraceStore(tmp.name, use_workspace_env=False)
        server = HTTPServer(
            ("127.0.0.1", 0), _make_handler(store, threading.Lock(), auth_key=self.KEY)
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return store, f"http://127.0.0.1:{server.server_address[1]}"

    def write_meta(self, store, session_id, field):
        """Create the session, then write its meta.json with ``field`` as raw text."""
        store.create_session(SessionMeta(session_id=session_id, started_at=1780000000.0))
        fields = [f'"session_id": "{session_id}"', field]
        if not field.startswith('"started_at"'):
            fields.insert(1, '"started_at": 1780000000.0')
        (store.base_dir / session_id / "meta.json").write_text(
            "{" + ", ".join(fields) + "}", encoding="utf-8"
        )

    def served(self, url):
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.KEY}"})
        with urllib.request.urlopen(request, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return _strict_loads(resp.read().decode("utf-8"))

    def test_get_routes_serve_nan_and_infinity_as_null(self):
        store, base = self.serve()
        cases = self.READABLE + self.REQUIRED
        for session_id, field, _, _ in cases:
            self.write_meta(store, session_id, field)
        listed = {item["session_id"]: item for item in self.served(f"{base}/sessions")}
        self.assertEqual(set(listed), {case[0] for case in cases})
        for session_id, field, key, value in cases:
            with self.subTest(field):
                self.assertEqual(listed[session_id][key], value)
                # GET /sessions/<id> adds the counts, which the list leaves out.
                self.assertEqual(
                    self.served(f"{base}/sessions/{session_id}"),
                    {**listed[session_id], "event_count": 0, "max_seq": 0},
                )

    def test_org_report_reads_nan_and_infinity_in_a_field_it_does_not_need(self):
        store, base = self.serve()
        for session_id, field, _, _ in self.READABLE:
            self.write_meta(store, session_id, field)
        sessions = {
            meta.session_id: meta for meta in CollectorClient(base, self.KEY).list_sessions()
        }
        self.assertEqual(set(sessions), {case[0] for case in self.READABLE})
        self.assertIsNone(sessions["endinf0000000001"].ended_at)
        self.assertEqual(sessions["attribution00001"].attribution, {"user": "a", "score": None})

    def test_org_report_refuses_nan_and_infinity_in_a_field_it_needs(self):
        for session_id, field, _, _ in self.REQUIRED:
            with self.subTest(field):
                store, base = self.serve()
                self.write_meta(store, session_id, field)
                with self.assertRaisesRegex(
                    CollectorClientError, "^collector returned invalid session metadata$"
                ):
                    CollectorClient(base, self.KEY).list_sessions()


# ---------------------------------------------------------------------------
# The request body limit
# ---------------------------------------------------------------------------

_LIMIT = 4096
_BAD_LENGTH = {
    "error": "invalid Content-Length: send one header with the body length in decimal digits"
}
_NO_LENGTH = {
    "error": "Content-Length required: send the body with a Content-Length header"
}
_TRANSFER_ENCODING = {
    "error": "Transfer-Encoding is not supported: send the body with a Content-Length header"
}
_SHORT_BODY = {"error": "request body ended before Content-Length bytes arrived"}


def _too_large(limit):
    return {
        "error": (
            f"request body too large: this collector accepts at most {limit} bytes "
            "(set with --max-body-bytes)"
        )
    }


def _raw_post(port, path, headers, body=b"", *, end_body=False):
    """POST with exactly these header lines and return (status, reply JSON).

    The reply is read to the end of the connection, so a server that leaves
    the connection open, or waits for a body that is never sent, fails the
    test with a timeout. *body* is sent as is, whatever the headers say. With
    *end_body*, the write side is shut after it, so the server sees the body
    end while it can still reply.
    """
    head = f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
    head += "".join(f"{name}: {value}\r\n" for name, value in headers)
    raw = b""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(head.encode("latin-1") + b"\r\n" + body)
        if end_body:
            sock.shutdown(socket.SHUT_WR)
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            raw += chunk
    status_line, _, rest = raw.partition(b"\r\n")
    _, _, payload = rest.partition(b"\r\n\r\n")
    return int(status_line.split()[1]), json.loads(payload)


def _padded_events_body(session_id, size):
    """Return one event line for *session_id* padded with blank lines to *size* bytes."""
    line = _event_body(session_id)
    return line + b"\n" * (size - len(line))


class _BodyLimitCase(unittest.TestCase):
    """A collector on 127.0.0.1 that reads POST bodies up to _LIMIT bytes."""

    protocol_version = "HTTP/1.0"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TraceStore(tmp.name)
        handler = _make_handler(self.store, threading.Lock(), max_body_bytes=_LIMIT)
        handler.protocol_version = self.protocol_version
        server = HTTPServer(("127.0.0.1", 0), handler)
        self.port = server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def stored(self):
        return sorted(meta.session_id for meta in self.store.list_sessions())


class TestRequestBodyLimit(_BodyLimitCase):
    def test_a_body_at_the_limit_is_stored(self):
        body = _padded_events_body("atlimit", _LIMIT)
        self.assertEqual(len(body), _LIMIT)
        status, reply = _post(f"{self.base}/events", body, "application/x-ndjson")
        self.assertEqual((status, json.loads(reply)), (200, {"accepted": 1, "errors": 0}))
        self.assertEqual(self.stored(), ["atlimit"])

    def test_session_meta_at_the_limit_is_stored(self):
        meta = _session_body("metalimit")
        body = meta + b" " * (_LIMIT - len(meta))
        status, _ = _post(f"{self.base}/sessions", body)
        self.assertEqual(status, 200)
        self.assertEqual(self.stored(), ["metalimit"])

    def test_expect_100_continue_gets_the_refusal_and_no_100(self):
        # http.server answers Expect: 100-continue itself only on an HTTP/1.1
        # handler, inside parse_request, before the Origin, --auth-key and
        # body checks in do_POST. setUp runs every collector in this class as
        # HTTP/1.0, so check that the real handler is HTTP/1.0 too.
        self.assertEqual(CollectorHandler.protocol_version, "HTTP/1.0")
        # _raw_post reads the first status line, so a 100 Continue before
        # the 413 fails here.
        headers = [("Content-Length", str(_LIMIT + 1)), ("Expect", "100-continue")]
        reply = _raw_post(self.port, "/events", headers)
        self.assertEqual(reply, (413, _too_large(_LIMIT)))
        self.assertEqual(self.stored(), [])

    def test_one_byte_over_the_limit_gets_413_before_the_body_is_sent(self):
        # Nothing after the headers is sent, so a server that tried to read
        # the body would wait for it and _raw_post would time out.
        for path in ("/events", "/sessions", "/no-such-route"):
            with self.subTest(path=path):
                reply = _raw_post(self.port, path, [("Content-Length", str(_LIMIT + 1))])
                self.assertEqual(reply, (413, _too_large(_LIMIT)))
        self.assertEqual(self.stored(), [])

    def test_a_huge_length_gets_413(self):
        # int() refuses a string of more than 4300 digits, so these must be
        # judged by their digit count.
        for value in (str(2 ** 64), "9" * 5000, "0" * 5000 + str(_LIMIT + 1)):
            with self.subTest(digits=len(value)):
                reply = _raw_post(self.port, "/events", [("Content-Length", value)])
                self.assertEqual(reply, (413, _too_large(_LIMIT)))

    def test_leading_zeros_and_blanks_around_the_length_are_accepted(self):
        body = _event_body("zeros")
        for value in ("0" * 5000 + str(len(body)), f" {len(body)} \t"):
            with self.subTest(value=value[-8:]):
                reply = _raw_post(self.port, "/events", [("Content-Length", value)], body)
                self.assertEqual(reply, (200, {"accepted": 1, "errors": 0}))
        self.assertEqual(self.stored(), ["zeros"])

    def test_a_length_that_is_not_digits_gets_400(self):
        # int() reads "+5", "5_0" and " 5" as numbers. The old reader then
        # waited for a body that is never sent here.
        for value in ("abc", "-1", "+5", "5_0", "0x10", "1.5", "1e3", "", "5, 5", "\xb2"):
            with self.subTest(value=value):
                reply = _raw_post(self.port, "/events", [("Content-Length", value)])
                self.assertEqual(reply, (400, _BAD_LENGTH))
        self.assertEqual(self.stored(), [])

    def test_two_lengths_get_400_even_when_they_agree(self):
        body = _event_body("twolengths")
        headers = [("Content-Length", str(len(body)))] * 2
        self.assertEqual(_raw_post(self.port, "/events", headers), (400, _BAD_LENGTH))
        self.assertEqual(self.stored(), [])

    def test_a_post_without_a_length_gets_411(self):
        for path in ("/events", "/sessions"):
            with self.subTest(path=path):
                self.assertEqual(_raw_post(self.port, path, []), (411, _NO_LENGTH))

    def test_transfer_encoding_gets_411_with_or_without_a_length(self):
        for headers in (
            [("Transfer-Encoding", "chunked")],
            [("Transfer-Encoding", "chunked"), ("Content-Length", "5")],
            [("Content-Length", "5"), ("Transfer-Encoding", "gzip, chunked")],
            [("transfer-encoding", "identity")],
        ):
            with self.subTest(headers=headers):
                reply = _raw_post(self.port, "/events", headers)
                self.assertEqual(reply, (411, _TRANSFER_ENCODING))

    def test_a_chunked_event_is_not_stored(self):
        line = _event_body("chunked")
        body = b"%x\r\n%s\r\n0\r\n\r\n" % (len(line), line)
        reply = _raw_post(self.port, "/events", [("Transfer-Encoding", "chunked")], body)
        self.assertEqual(reply, (411, _TRANSFER_ENCODING))
        self.assertEqual(self.stored(), [])

    def test_a_body_that_ends_early_gets_400_and_stores_nothing(self):
        # The complete event line in front is not stored either.
        body = _event_body("early") + b'{"session_id": "early'
        reply = _raw_post(
            self.port, "/events", [("Content-Length", str(len(body) + 50))],
            body, end_body=True,
        )
        self.assertEqual(reply, (400, _SHORT_BODY))
        self.assertEqual(self.stored(), [])

    def test_auth_and_origin_are_still_checked_first(self):
        handler = _make_handler(
            self.store, threading.Lock(), auth_key=_RULE_KEY, max_body_bytes=_LIMIT
        )
        server = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        over = ("Content-Length", str(_LIMIT + 1))
        self.assertEqual(_raw_post(port, "/events", [over])[0], 401)
        self.assertEqual(
            _raw_post(port, "/events", [over, ("Origin", "https://attacker.test")]),
            (403, json.loads(_ORIGIN_REFUSED)),
        )
        self.assertEqual(
            _raw_post(port, "/events", [over, ("Authorization", f"Bearer {_RULE_KEY}")]),
            (413, _too_large(_LIMIT)),
        )

    def test_the_hook_sender_reports_a_refused_event(self):
        event = TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id="toobig",
            data={"tool_name": "Write", "arguments": {"content": "x" * (2 * _LIMIT)}},
        )
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertFalse(send_event_to_endpoint(event, self.base))
        self.assertIn("[agent-strace] remote send failed", err.getvalue())
        self.assertEqual(self.stored(), [])


class TestBodyRefusalsCloseKeepAliveConnections(_BodyLimitCase):
    """An HTTP/1.1 handler keeps a connection open, so only the refusal closes it."""

    protocol_version = "HTTP/1.1"

    def test_an_accepted_body_leaves_the_connection_open(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        sockets = []
        for session_id in ("keptone", "kepttwo"):
            conn.request("POST", "/events", _event_body(session_id))
            response = conn.getresponse()
            self.assertEqual((response.status, response.will_close), (200, False))
            response.read()
            sockets.append(conn.sock)
        self.assertIs(sockets[0], sockets[1])
        self.assertEqual(self.stored(), ["keptone", "kepttwo"])

    def test_each_refusal_closes_the_connection(self):
        # _raw_post reads to the end of the connection and times out on one
        # left open, as this handler would leave it without the refusal.
        keep_alive = ("Connection", "keep-alive")
        for headers, status in (
            ([("Content-Length", str(_LIMIT + 1))], 413),
            ([("Content-Length", "abc")], 400),
            ([], 411),
            ([("Transfer-Encoding", "chunked")], 411),
        ):
            with self.subTest(headers=headers):
                reply = _raw_post(self.port, "/events", [*headers, keep_alive])
                self.assertEqual(reply[0], status)


class TestMaxBodyBytesFlag(unittest.TestCase):
    """--max-body-bytes and AGENT_STRACE_MAX_BODY_BYTES through the parser and cmd_server."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.storage = tmp.name

    def _run(self, argv, env=None):
        """Run cmd_server with run_server mocked; return (rc, stderr, run)."""
        args = build_parser().parse_args(["server", "--storage", self.storage, *argv])
        err = io.StringIO()
        with mock.patch.dict(os.environ), \
                mock.patch("agent_trace.server.run_server") as run, \
                redirect_stderr(err):
            os.environ.pop("AGENT_STRACE_AUTH_KEY", None)
            os.environ.pop("AGENT_STRACE_MAX_BODY_BYTES", None)
            os.environ.update(env or {})
            rc = cmd_server(args)
        return rc, err.getvalue(), run

    def test_the_default_is_16_mib(self):
        self.assertEqual(DEFAULT_MAX_BODY_BYTES, 16 * 1024 * 1024)
        self.assertEqual(CollectorHandler._max_body_bytes, DEFAULT_MAX_BODY_BYTES)
        store, _ = _make_store()
        self.assertEqual(
            _make_handler(store, threading.Lock())._max_body_bytes, DEFAULT_MAX_BODY_BYTES
        )
        rc, err, run = self._run([])
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(run.call_args.kwargs["max_body_bytes"], DEFAULT_MAX_BODY_BYTES)

    def test_the_default_holds_a_default_watch_batch_of_the_largest_tool_results(self):
        from agent_trace.capture_settings import MAX_CHARS
        from agent_trace.watch import StreamConfig

        # JSON writes a character outside the BMP as two 6-byte \u escapes,
        # the most bytes any character takes.
        output = "\U0001F600" * MAX_CHARS
        events = [
            TraceEvent(
                event_type=EventType.TOOL_RESULT,
                session_id="batch",
                data={"tool_name": "Bash", "output": output},
            )
            for _ in range(StreamConfig().batch_size)
        ]
        body = "\n".join(event.to_json() for event in events).encode("utf-8")
        self.assertGreater(len(body), 12 * MAX_CHARS * len(events))
        self.assertLess(len(body), DEFAULT_MAX_BODY_BYTES)

    def test_the_flag_and_the_env_var_set_the_limit(self):
        env = "AGENT_STRACE_MAX_BODY_BYTES"
        for argv, environ, expected in (
            (["--max-body-bytes", "100"], {}, 100),
            (["--max-body-bytes", "007"], {}, 7),
            ([], {env: "200"}, 200),
            ([], {env: " 300 "}, 300),
            ([], {env: ""}, DEFAULT_MAX_BODY_BYTES),
            # The flag wins, as --auth-key does over AGENT_STRACE_AUTH_KEY.
            (["--max-body-bytes", "100"], {env: "200"}, 100),
            (["--max-body-bytes", "100"], {env: "not-a-number"}, 100),
        ):
            with self.subTest(argv=argv, environ=environ):
                rc, err, run = self._run(argv, environ)
                self.assertEqual((rc, err), (0, ""))
                self.assertEqual(run.call_args.kwargs["max_body_bytes"], expected)

    def test_values_that_are_not_a_positive_whole_number_exit_2(self):
        for value in (
            "0", "000", "-1", "abc", "1.5", "1e6", "16M", "+5", "5_000", "", " ", "9" * 19,
        ):
            with self.subTest(value=value):
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    build_parser().parse_args(["server", "--max-body-bytes", value])
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("argument --max-body-bytes: invalid byte count", err.getvalue())

    def test_a_bad_env_value_stops_the_start(self):
        for value in ("0", "abc", "16M", "-5"):
            with self.subTest(value=value):
                rc, err, run = self._run([], {"AGENT_STRACE_MAX_BODY_BYTES": value})
                self.assertEqual(rc, 1)
                self.assertEqual(
                    err,
                    f"Error: AGENT_STRACE_MAX_BODY_BYTES: invalid byte count {value!r}: "
                    "give a whole number of bytes above 0, such as 33554432 for 32 MiB\n",
                )
                run.assert_not_called()

    def test_the_flag_changes_the_limit_of_a_running_server(self):
        args = build_parser().parse_args([
            "server", "--port", "0", "--host", "127.0.0.1",
            "--storage", self.storage, "--max-body-bytes", "300",
        ])
        servers = []
        started = threading.Event()

        class RecordingServer(HTTPServer):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                servers.append(self)
                started.set()

        stderr = io.StringIO()
        for patcher in (
            mock.patch("agent_trace.server.HTTPServer", RecordingServer),
            mock.patch.dict(os.environ),
            mock.patch("sys.stderr", stderr),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("AGENT_STRACE_AUTH_KEY", None)
        os.environ["AGENT_STRACE_MAX_BODY_BYTES"] = "100000"
        thread = threading.Thread(target=cmd_server, args=(args,), daemon=True)
        thread.start()
        self.assertTrue(started.wait(5))
        server = servers[0]
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        self.assertEqual(
            _raw_post(port, "/events", [("Content-Length", "301")]), (413, _too_large(300))
        )
        body = _padded_events_body("flagged", 300)
        status, reply = _post(f"http://127.0.0.1:{port}/events", body, "application/x-ndjson")
        self.assertEqual((status, json.loads(reply)), (200, {"accepted": 1, "errors": 0}))
        self.assertTrue(TraceStore(self.storage).session_exists("flagged"))
        self.assertIn("[agent-strace server] max body: 300 bytes per POST\n", stderr.getvalue())


_EVIDENCE_NOTE = (
    "(for /evidence: the evidence contract caps a report at 4096 bytes, "
    "and --max-body-bytes can only lower that)"
)


class TestEvidenceBodyLimit(unittest.TestCase):
    """POST /evidence reads at most 4096 bytes, whatever --max-body-bytes
    says, and its 413 says where that cap comes from."""

    def serve(self, max_body_bytes):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        handler = _make_handler(
            TraceStore(tmp.name), threading.Lock(), max_body_bytes=max_body_bytes
        )
        server = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_a_larger_max_body_bytes_does_not_raise_the_cap(self):
        port = self.serve(100_000_000)
        self.assertEqual(
            _raw_post(port, "/evidence", [("Content-Length", "5000")]),
            (413, {"error": (
                f"request body too large: this collector accepts at most 4096 bytes "
                f"{_EVIDENCE_NOTE}"
            )}),
        )
        # The other routes keep the limit of the flag, and its message.
        self.assertEqual(
            _raw_post(port, "/events", [("Content-Length", "100000001")]),
            (413, _too_large(100_000_000)),
        )

    def test_a_smaller_max_body_bytes_lowers_it(self):
        port = self.serve(100)
        self.assertEqual(
            _raw_post(port, "/evidence", [("Content-Length", "101")]),
            (413, {"error": (
                f"request body too large: this collector accepts at most 100 bytes "
                f"{_EVIDENCE_NOTE}"
            )}),
        )

    def test_the_error_envelope_has_the_same_message(self):
        port = self.serve(100_000_000)
        status, reply = _raw_post(
            port, "/evidence", [("Content-Length", "5000"), ("Agent-Strace-Contract", "1")]
        )
        self.assertEqual(status, 413)
        self.assertEqual(reply["error"]["code"], "payload_too_large")
        self.assertEqual(
            reply["error"]["message"],
            f"request body too large: this collector accepts at most 4096 bytes {_EVIDENCE_NOTE}",
        )


class _NoServe:
    """An HTTPServer stand-in that stops as soon as it is asked to serve."""

    def __init__(self, address, handler):
        self.server_address = address

    def serve_forever(self):
        raise KeyboardInterrupt

    def server_close(self):
        pass


_ROUTE_ARGUMENTS = {"<case code>": "ev1_" + "0" * 32, "<id>": "nosuch"}


class TestBannerRoutes(unittest.TestCase):
    """The banner's api line lists each route the collector serves, in the
    order the router checks them, and a ui line lists the dashboard's when
    --dashboard is on."""

    API = (
        "[agent-strace server] api     : POST /evidence  POST /events  POST /sessions  "
        "GET /evidence/<case code>  GET /health  GET /sessions  GET /sessions/<id>/events  "
        "GET /sessions/<id>\n"
    )
    UI = (
        "[agent-strace server] ui      : GET /  GET /cost  GET /violations  "
        "GET /health (Accept: text/html)  GET /session/<id>  GET /api/sessions  "
        "GET /api/sessions/<id>/events  GET /api/sessions/<id>/review  "
        "GET /api/sessions/<id>/compare  GET /api/sessions/<id>/share  "
        "GET /api/sessions/<id>/otlp\n"
    )

    def banner(self, **kwargs):
        from agent_trace.server import run_server

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        err = io.StringIO()
        with mock.patch("agent_trace.server.HTTPServer", _NoServe), redirect_stderr(err):
            run_server(4317, tmp.name, host="127.0.0.1", **kwargs)
        return err.getvalue()

    def test_the_api_line_lists_every_route(self):
        banner = self.banner()
        self.assertIn(self.API, banner)
        self.assertNotIn("] ui ", banner)

    def test_the_dashboard_adds_a_ui_line(self):
        banner = self.banner(dashboard=True)
        self.assertIn(self.API + self.UI, banner)

    def test_each_listed_route_is_served(self):
        from agent_trace.server import API_ROUTES, DASHBOARD_ROUTES

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        handler = _make_handler(TraceStore(tmp.name), threading.Lock(), dashboard=True)
        server = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(route):
            method, _, path = route.partition(" ")
            headers = {}
            if path.endswith(" (Accept: text/html)"):
                path = path.removesuffix(" (Accept: text/html)")
                headers["Accept"] = "text/html"
            for placeholder, value in _ROUTE_ARGUMENTS.items():
                path = path.replace(placeholder, value)
            conn = http.client.HTTPConnection(*server.server_address, timeout=5)
            try:
                conn.request(method, path, b"{}" if method == "POST" else None, headers)
                response = conn.getresponse()
                return response.status, response.read()
            finally:
                conn.close()

        unrouted = request("GET /no-such-route")
        self.assertEqual(unrouted, (404, b'{"error": "not found"}'))
        for route in API_ROUTES + DASHBOARD_ROUTES:
            with self.subTest(route):
                self.assertNotEqual(request(route), unrouted)


# ---------------------------------------------------------------------------
# Wire contract: request IDs, contract version and the error envelope
# ---------------------------------------------------------------------------

def _contract_request(port, method, path, headers=None, body=None):
    """Send one request; return (status, headers, parsed JSON body or bytes)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        raw = response.read()
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw
        return response.status, response.headers, parsed
    finally:
        conn.close()


class TestRequestIdHelpers(unittest.TestCase):
    def test_request_id_from_echoes_one_usable_value(self):
        from agent_trace.server import request_id_from

        for value in ("a", "req-1", "4bf92f35-77b3-4da6-a3ce-929d0e0e4736",
                      "abc.DEF_123:x/y+z=", "r" * 128, " padded\t"):
            with self.subTest(value=value):
                self.assertEqual(request_id_from([value]), value.strip(" \t"))
        for values in ([], [""], ["r" * 129], ["has space"], ["quote\""],
                       ["café"], ["a", "b"], ["semi;colon"],
                       ["abc\n"], ["abc\r"], ["abc\r\nSet-Cookie: x=1"], ["abc\x85"],
                       ["abc\x00"], ["abc\u2028"]):
            with self.subTest(values=values):
                self.assertEqual(request_id_from(values), "")

    def test_no_line_breaks_refuses_cr_and_lf(self):
        from agent_trace.server import _no_line_breaks

        for value in ("abc", "", "4bf92f35-77b3-4da6-a3ce-929d0e0e4736", "a b\x85"):
            with self.subTest(value=value):
                self.assertEqual(_no_line_breaks(value), value)
        for value in ("a\rb", "a\nb", "abc\r\nSet-Cookie: x=1", "\n", "\r"):
            with self.subTest(value=value):
                self.assertEqual(_no_line_breaks(value), "")

    def test_new_request_id_is_32_hex_and_unique(self):
        from agent_trace.server import new_request_id, request_id_from

        first, second = new_request_id(), new_request_id()
        self.assertRegex(first, r"^[0-9a-f]{32}$")
        self.assertNotEqual(first, second)
        self.assertEqual(request_id_from([first]), first)

    def test_contract_version_from(self):
        from agent_trace.server import CONTRACT_VERSION, contract_version_from

        self.assertEqual(contract_version_from(["1"]), 1)
        self.assertEqual(contract_version_from([" 1 "]), 1)
        self.assertEqual(contract_version_from(["2"]), CONTRACT_VERSION)
        for values in ([], ["0"], [""], ["v1"], ["1.0"], ["-1"], ["٣"],
                       ["1", "1"], ["1234567"]):
            with self.subTest(values=values):
                self.assertEqual(contract_version_from(values), 0)


class _ContractServerCase(unittest.TestCase):
    """A collector with a key and the dashboard, and helpers for its replies."""

    KEY = "ast_" + "ab" * 16

    def setUp(self):
        self.store, self.tmpdir = _make_store()
        server = HTTPServer(
            ("127.0.0.1", 0),
            _make_handler(self.store, threading.Lock(), auth_key=self.KEY, dashboard=True),
        )
        self.port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.auth = {"Authorization": f"Bearer {self.KEY}"}
        self.contract = {**self.auth, "Agent-Strace-Contract": "1"}

    def request(self, method, path, headers=None, body=None):
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            return _contract_request(self.port, method, path, headers, body)

    def assert_envelope(self, reply, status, code, message=None):
        got_status, headers, body = reply
        self.assertEqual(got_status, status)
        self.assertEqual(set(body), {"error"})
        self.assertEqual(set(body["error"]), {"code", "message", "request_id"})
        self.assertEqual(body["error"]["code"], code)
        self.assertEqual(body["error"]["request_id"], headers["X-Request-Id"])
        if message is not None:
            self.assertEqual(body["error"]["message"], message)


class TestContractHeadersAndErrors(_ContractServerCase):
    """Every response carries a request ID; errors use the envelope on request."""

    def test_every_route_echoes_the_request_id_and_names_the_contract(self):
        session = SessionMeta(session_id="contractseed", agent_name="probe")
        self.store.create_session(session)
        for method, path in (
            ("GET", "/health"), ("GET", "/sessions"), ("GET", "/sessions/contractseed"),
            ("GET", "/sessions/contractseed/events"), ("GET", "/"),
            ("GET", "/api/sessions"), ("GET", "/no-such-route"),
        ):
            with self.subTest(path=path):
                status, headers, _ = self.request(
                    method, path, {**self.auth, "X-Request-Id": "probe-42"}
                )
                self.assertIn(status, (200, 404))
                self.assertEqual(headers.get_all("X-Request-Id"), ["probe-42"])
                self.assertEqual(headers["Agent-Strace-Contract"], "1")

    def test_a_missing_or_unusable_request_id_is_replaced(self):
        seen = set()
        for headers in ({}, {"X-Request-Id": "has space"}, {"X-Request-Id": "r" * 129}):
            with self.subTest(headers=headers):
                _, reply_headers, _ = self.request("GET", "/health", {**self.auth, **headers})
                value = reply_headers["X-Request-Id"]
                self.assertRegex(value, r"^[0-9a-f]{32}$")
                seen.add(value)
        self.assertEqual(len(seen), 3)

    def test_http_server_errors_carry_a_request_id(self):
        # http.server answers a method without a handler itself.
        status, headers, _ = self.request("PUT", "/sessions", {"X-Request-Id": "put-1"})
        self.assertEqual(status, 501)
        self.assertEqual(headers["X-Request-Id"], "put-1")

    def test_errors_keep_the_old_body_without_the_contract_header(self):
        reply = self.request("GET", "/sessions/nosuch", self.auth)
        self.assertEqual(reply[0], 404)
        self.assertEqual(reply[2], {"error": "session not found: nosuch"})
        self.assertEqual(self.request("GET", "/sessions")[2], {"error": "Unauthorized"})

    def test_errors_use_the_envelope_with_the_contract_header(self):
        self.assert_envelope(
            self.request("GET", "/sessions/nosuch", {**self.contract, "X-Request-Id": "e-1"}),
            404, "not_found", "session not found: nosuch",
        )
        self.assert_envelope(
            self.request("GET", "/sessions", {"Agent-Strace-Contract": "1"}),
            401, "unauthorized", "Unauthorized",
        )
        self.assert_envelope(
            self.request(
                "POST", "/sessions",
                {**self.contract, "Origin": "https://example.test"}, b"{}",
            ),
            403, "forbidden",
            "POST with an Origin header refused: browser requests are not accepted",
        )
        self.assert_envelope(
            self.request("POST", "/sessions", self.contract, b"{}"),
            400, "invalid_request", "session_id required",
        )

    def test_tenant_change_is_a_conflict(self):
        body = json.dumps({"session_id": "tenanted", "tenant_id": "team-a"}).encode()
        self.assertEqual(self.request("POST", "/sessions", self.contract, body)[0], 200)
        other = json.dumps({"session_id": "tenanted", "tenant_id": "team-b"}).encode()
        self.assert_envelope(
            self.request("POST", "/sessions", self.contract, other), 409, "conflict"
        )

    def test_a_stored_session_the_server_cannot_read_is_session_unreadable(self):
        unreadable = write_session_lines(self.store, [event_line(), "{"])
        self.assert_envelope(
            self.request("GET", f"/sessions/{unreadable}/events", self.contract),
            400, "session_unreadable",
        )

    def test_an_ambiguous_prefix_is_invalid_request(self):
        for session_id in ("aaaa111100000001", "aaaa222200000002"):
            self.store.create_session(SessionMeta(session_id=session_id))
        for path in ("/sessions/aaaa", "/sessions/aaaa/events"):
            with self.subTest(path=path):
                self.assert_envelope(
                    self.request("GET", path, self.contract), 400, "invalid_request"
                )

    def test_success_bodies_do_not_change(self):
        status, _, body = self.request("GET", "/health", self.contract)
        self.assertEqual((status, body), (200, {"status": "ok", "sessions": 0}))
        line = TraceEvent(event_type=EventType.TOOL_CALL, session_id="okay").to_json()
        # The refused list is a new field, so it comes with or without the
        # contract header.
        for headers in (self.contract, self.auth):
            with self.subTest(contract=headers is self.contract):
                status, _, body = self.request(
                    "POST", "/events", headers, (line + "\nnot json\n").encode()
                )
                self.assertEqual((status, body), (202, {
                    "accepted": 1, "errors": 1,
                    "refused": [{"line": 2, "code": "invalid_json"}],
                }))

    def test_session_metadata_that_is_not_an_object_is_refused_plainly(self):
        for body in (b"[]", b'"text"', b"3", b"null"):
            with self.subTest(body=body):
                reply = self.request("POST", "/sessions", self.auth, body)
                self.assertEqual(
                    reply[:3:2], (400, {"error": "session metadata must be a JSON object"})
                )

    def test_a_storage_failure_is_a_500_that_names_no_path(self):
        secret_path = os.path.join(self.tmpdir, "hidden", "meta.json")
        failure = PermissionError(13, "Permission denied", secret_path)
        stderr = io.StringIO()
        body = json.dumps({"session_id": "diskfull", "agent_name": "probe"}).encode()
        with mock.patch.object(self.store, "create_session", side_effect=failure), \
                mock.patch("sys.stderr", stderr):
            reply = _contract_request(
                self.port, "POST", "/sessions", {**self.contract, "X-Request-Id": "disk-1"}, body
            )
        self.assert_envelope(
            reply, 500, "internal_error", "the collector could not store the session"
        )
        self.assertNotIn(secret_path, json.dumps(reply[2]))
        self.assertIn("request disk-1", stderr.getvalue())
        self.assertIn(secret_path, stderr.getvalue())
        with mock.patch.object(self.store, "create_session", side_effect=failure), \
                mock.patch("sys.stderr", io.StringIO()):
            legacy = _contract_request(self.port, "POST", "/sessions", self.auth, body)
        self.assertEqual(
            legacy[:3:2], (500, {"error": "the collector could not store the session"})
        )



def _raw_exchange(port, request: bytes, *, end: bool = False) -> bytes:
    """Send *request* bytes as they are and return every byte of the reply.

    With *end*, the write side is shut after the request, so a server that
    reads headers after an HTTP/0.9 request line, as Python before 3.14
    does, sees them end.
    """
    raw = b""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        if end:
            sock.shutdown(socket.SHUT_WR)
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            raw += chunk
    return raw


class TestContractErrorsFromHttpServerAndBodies(_ContractServerCase):
    """http.server's own errors and the body checks follow the contract too."""

    def test_unsupported_methods_get_the_envelope_with_the_contract_header(self):
        for method in ("PUT", "PATCH", "OPTIONS", "DELETE"):
            with self.subTest(method=method):
                reply = self.request(method, "/sessions", {**self.contract, "X-Request-Id": "m-1"})
                self.assert_envelope(
                    reply, 501, "not_implemented", f"Unsupported method ({method!r})"
                )
                self.assertEqual(reply[1]["Content-Type"], "application/json")
                self.assertEqual(reply[1]["X-Request-Id"], "m-1")
                self.assertEqual(reply[1]["Connection"], "close")

    def test_head_gets_the_status_without_a_body(self):
        status, headers, body = self.request("HEAD", "/sessions", self.contract)
        self.assertEqual((status, body), (501, b""))
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_unsupported_methods_keep_the_html_page_without_the_header(self):
        for headers in (self.auth, {**self.auth, "Agent-Strace-Contract": "0"}):
            with self.subTest(headers=headers):
                status, reply_headers, body = self.request("PUT", "/sessions", headers)
                self.assertEqual(status, 501)
                self.assertTrue(reply_headers["Content-Type"].startswith("text/html"))
                self.assertIn(b"Unsupported method ('PUT')", body)

    def test_errors_before_the_headers_keep_the_html_page(self):
        # The request names the contract, but http.server refuses its
        # headers (more than 100) before it has parsed any of them.
        filler = b"".join(b"X-Filler-%d: x\r\n" % n for n in range(100))
        with mock.patch("sys.stderr", io.StringIO()):
            reply = _raw_exchange(
                self.port,
                b"GET /health HTTP/1.0\r\nAgent-Strace-Contract: 1\r\n" + filler + b"\r\n",
            )
        self.assertTrue(reply.startswith(b"HTTP/1.0 431 "), reply[:60])
        self.assertIn(b"\r\nContent-Type: text/html", reply)
        self.assertIn(b"Too many headers", reply)
        self.assertRegex(reply.decode("latin-1"), r"\r\nX-Request-Id: [0-9a-f]{32}\r\n")

        # 505 comes before the headers too. 3.13.15+ and 3.14.7+ send it with a
        # status line; 3.12 and older, and earlier 3.13 and 3.14 releases, send
        # the page alone.
        with mock.patch("sys.stderr", io.StringIO()):
            reply = _raw_exchange(
                self.port, b"GET /health HTTP/9.9\r\nAgent-Strace-Contract: 1\r\n\r\n"
            )
        self.assertIn(b"<!DOCTYPE HTML", reply)
        self.assertIn(b"Invalid HTTP version (9.9)", reply)
        self.assertNotIn(b"application/json", reply)

    def test_http_0_9_gets_the_old_body(self):
        with mock.patch("sys.stderr", io.StringIO()):
            reply = _raw_exchange(self.port, b"GET /health\r\n", end=True)
        self.assertEqual(reply, b'{"error": "Unauthorized"}')

    def test_body_refusals_use_the_envelope_with_the_contract_header(self):
        cases = (
            ({"Transfer-Encoding": "chunked"}, 411, "length_required"),
            ({"Transfer-Encoding": "chunked", "Content-Length": "0"}, 411, "length_required"),
            ({"Content-Length": "1099511627776"}, 413, "payload_too_large"),
            ({"Content-Length": "12x"}, 400, "invalid_request"),
            ({"Content-Length": "-1"}, 400, "invalid_request"),
        )
        for path in ("/events", "/sessions"):
            for extra, status, code in cases:
                with self.subTest(path=path, headers=extra):
                    reply = self.request("POST", path, {**self.contract, **extra})
                    self.assert_envelope(reply, status, code)
                    legacy = self.request("POST", path, {**self.auth, **extra})
                    self.assertEqual(legacy[0], status)
                    self.assertEqual(
                        legacy[2], {"error": reply[2]["error"]["message"]}
                    )
        self.assertEqual(self.store.list_sessions(), [])

    def test_an_update_to_a_corrupt_session_is_session_unreadable(self):
        self.store.create_session(SessionMeta(session_id="corruptmeta", agent_name="probe"))
        (Path(self.tmpdir) / "corruptmeta" / "meta.json").write_text("{", encoding="utf-8")
        body = json.dumps({"session_id": "corruptmeta", "tool_calls": 1}).encode()
        reply = self.request("POST", "/sessions", self.contract, body)
        self.assert_envelope(reply, 400, "session_unreadable")
        self.assertTrue(
            reply[2]["error"]["message"].startswith("session corruptmeta has a corrupt meta.json")
        )
        legacy = self.request("POST", "/sessions", self.auth, body)
        self.assertEqual(legacy[:3:2], (400, {"error": reply[2]["error"]["message"]}))

    def test_hostile_request_ids_never_split_the_reply(self):
        key = self.KEY.encode()
        cases = (
            b"X-Request-Id: abc\rSet-Cookie: x=1\r\n",
            b"X-Request-Id: abc\r\n Set-Cookie: x=1\r\n",
            b"X-Request-Id: abc\nSet-Cookie: x=1\n",
            b"X-Request-Id: abc\x00def\r\n",
            b"X-Request-Id: abc\x85\r\n",
            b"X-Request-Id: %0d%0aSet-Cookie:%20x=1\r\n",
            # Over the 128-character limit, under http.server's line limit,
            # so the server reads the whole request before it answers.
            b"X-Request-Id: " + b"r" * 5000 + b"\r\n",
        )
        for line in cases:
            for path in (b"/health", b"/sessions/nosuch"):
                with self.subTest(line=line[:40], path=path):
                    request = (
                        b"GET " + path + b" HTTP/1.0\r\nAuthorization: Bearer " + key + b"\r\n"
                        b"Agent-Strace-Contract: 1\r\n" + line + b"\r\n"
                    )
                    with mock.patch("sys.stderr", io.StringIO()):
                        reply = _raw_exchange(self.port, request)
                    head, _, body = reply.partition(b"\r\n\r\n")
                    lines = head.split(b"\r\n")
                    for header in lines:
                        self.assertNotIn(b"\r", header)
                        self.assertNotIn(b"\n", header)
                        self.assertFalse(header.lower().startswith(b"set-cookie"), header)
                    ids = [h for h in lines if h.lower().startswith(b"x-request-id:")]
                    self.assertEqual(len(ids), 1, lines)
                    value = ids[0].split(b":", 1)[1].strip().decode("ascii")
                    self.assertRegex(value, r"^[A-Za-z0-9._:/+=-]{1,128}$")
                    status = int(lines[0].split()[1])
                    self.assertEqual(status, 404 if path == b"/sessions/nosuch" else 200)
                    if path == b"/sessions/nosuch":
                        self.assertEqual(json.loads(body)["error"]["request_id"], value)


# ---------------------------------------------------------------------------
# Duplicate-safe POST /events and the counts on GET /sessions/<id>
# ---------------------------------------------------------------------------

def _seq_record(session_id: str, seq: object, **fields) -> dict:
    record = {
        "event_type": "tool_call", "timestamp": 1767225600, "event_id": f"e{seq}",
        "session_id": session_id, "data": {"tool_name": "Bash"}, "seq": seq,
    }
    record.update(fields)
    return record


def _ndjson(*records: dict) -> bytes:
    return "".join(json.dumps(record) + "\n" for record in records).encode("utf-8")


_SEQ_REFUSED = (
    "[server] Refused one tool_call event because its seq is not an integer "
    "from 1 to 2^53 - 1."
)


class TestDuplicateSafeEvents(_ContractServerCase):
    """Each (session, seq) is stored once, and GET /sessions/<id> counts."""

    def post_events(self, body: bytes, port: int | None = None) -> tuple[int, object]:
        with mock.patch("sys.stderr", io.StringIO()):
            status, _, reply = _contract_request(
                port or self.port, "POST", "/events", self.contract, body
            )
        return status, reply

    def counts(self, session_id: str) -> tuple[int, int]:
        status, _, body = self.request("GET", f"/sessions/{session_id}", self.contract)
        self.assertEqual(status, 200, body)
        return body["event_count"], body["max_seq"]

    def stored_seqs(self, session_id: str) -> list:
        events_file = Path(self.tmpdir) / session_id / "events.ndjson"
        return [json.loads(line).get("seq") for line in events_file.read_text().splitlines()]

    def second_server(self, store: TraceStore | None = None) -> int:
        """Start another collector on the same storage, with its own index."""
        server = HTTPServer(
            ("127.0.0.1", 0),
            _make_handler(store or TraceStore(self.tmpdir), threading.Lock(), auth_key=self.KEY),
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_a_resent_batch_is_accepted_and_stored_once(self):
        batch = _ndjson(*(_seq_record("dup", seq) for seq in range(1, 5)))
        for _ in range(3):
            self.assertEqual(self.post_events(batch), (200, {"accepted": 4, "errors": 0}))
        self.assertEqual(self.stored_seqs("dup"), [1, 2, 3, 4])
        self.assertEqual(self.counts("dup"), (4, 4))

    def test_a_repeat_within_one_batch_is_stored_once(self):
        batch = _ndjson(*(_seq_record("dup", seq) for seq in (1, 2, 2, 1, 3, 3)))
        self.assertEqual(self.post_events(batch), (200, {"accepted": 6, "errors": 0}))
        self.assertEqual(self.stored_seqs("dup"), [1, 2, 3])

    def test_a_batch_that_repeats_half_of_the_previous_one(self):
        first = _ndjson(*(_seq_record("half", seq) for seq in range(1, 11)))
        second = _ndjson(*(_seq_record("half", seq) for seq in range(6, 16)))
        self.assertEqual(self.post_events(first), (200, {"accepted": 10, "errors": 0}))
        self.assertEqual(self.post_events(second), (200, {"accepted": 10, "errors": 0}))
        self.assertEqual(self.stored_seqs("half"), list(range(1, 16)))
        self.assertEqual(self.counts("half"), (15, 15))

    def test_a_lone_cr_between_stored_lines_keeps_each_seq_once(self):
        # load_events, behind GET /sessions/<id>/events, ends a line at a lone CR.
        self.store.create_session(SessionMeta(session_id="cr", started_at=1767225600))
        events_file = Path(self.tmpdir) / "cr" / "events.ndjson"
        events_file.write_bytes(
            (json.dumps(_seq_record("cr", 1)) + "\r" + json.dumps(_seq_record("cr", 2)) + "\n").encode()
        )
        self.assertEqual(self.counts("cr"), (2, 2))
        batch = _ndjson(_seq_record("cr", 1), _seq_record("cr", 2), _seq_record("cr", 3))
        self.assertEqual(self.post_events(batch), (200, {"accepted": 3, "errors": 0}))
        self.assertEqual(self.stored_seqs("cr"), [1, 2, 3])
        self.assertEqual(self.counts("cr"), (3, 3))
        status, _, body = self.request("GET", "/sessions/cr/events", self.contract)
        self.assertEqual((status, len(body.splitlines())), (200, 3))

    def test_seqs_out_of_order_and_with_gaps(self):
        self.post_events(_ndjson(_seq_record("gaps", 5), _seq_record("gaps", 3)))
        self.post_events(_ndjson(*(_seq_record("gaps", seq) for seq in (4, 1, 5, 3))))
        self.assertEqual(self.stored_seqs("gaps"), [5, 3, 4, 1])
        self.assertEqual(self.counts("gaps"), (4, 5))

    def test_each_session_has_its_own_seqs(self):
        batch = _ndjson(_seq_record("one", 1), _seq_record("two", 1), _seq_record("one", 1))
        self.assertEqual(self.post_events(batch), (200, {"accepted": 3, "errors": 0}))
        self.assertEqual((self.stored_seqs("one"), self.stored_seqs("two")), ([1], [1]))

    def test_a_seq_that_is_not_an_integer_from_1_is_refused(self):
        texts = [json.dumps(value) for value in (
            0, -1, 2**53, 10**30, 10**400, 1.5, 2.0, "1", "", True, False, None, [1], {"n": 1},
        )] + ["1e0", "2E0", "-0", "1" * 5000]
        for number, text in enumerate(texts):
            session_id = f"badseq{number}"
            record = json.dumps(_seq_record(session_id, 0))
            line = record.replace('"seq": 0', f'"seq": {text}')
            with self.subTest(seq=text[:20]):
                stderr = io.StringIO()
                with mock.patch("sys.stderr", stderr):
                    status, _, reply = _contract_request(
                        self.port, "POST", "/events", self.contract, (line + "\n").encode()
                    )
                # 5,000 digits are more than json.loads reads, so that line
                # is refused as a line that does not parse, as invalid_event.
                code = "invalid_seq" if len(text) < 5000 else "invalid_event"
                self.assertEqual(
                    (status, reply),
                    (202, {"accepted": 0, "errors": 1, "refused": [{"line": 1, "code": code}]}),
                )
                # Refused lines never create the session.
                self.assertFalse(self.store.session_exists(session_id))
                if len(text) < 5000:
                    self.assertEqual(_without_access_log(stderr.getvalue()), [_SEQ_REFUSED])
        self.assertEqual(self.store.list_sessions(), [])

    def test_a_refused_seq_does_not_stop_the_rest_of_the_batch(self):
        batch = _ndjson(
            _seq_record("mixed", 1), _seq_record("mixed", "2"), _seq_record("mixed", 2),
            _seq_record("mixed", 1.0),
        )
        refused = [{"line": 2, "code": "invalid_seq"}, {"line": 4, "code": "invalid_seq"}]
        self.assertEqual(
            self.post_events(batch), (202, {"accepted": 2, "errors": 2, "refused": refused})
        )
        self.assertEqual(self.stored_seqs("mixed"), [1, 2])

    def test_the_largest_seq_is_stored_once(self):
        line = _ndjson(_seq_record("largest", 2**53 - 1))
        for _ in range(2):
            self.assertEqual(self.post_events(line), (200, {"accepted": 1, "errors": 0}))
        self.assertEqual(self.counts("largest"), (1, 2**53 - 1))

    def test_lines_without_seq_are_stored_each_time(self):
        record = _seq_record("plain", 1)
        del record["seq"]
        for _ in range(2):
            self.assertEqual(
                self.post_events(_ndjson(record, _seq_record("plain", 1))),
                (200, {"accepted": 2, "errors": 0}),
            )
        self.assertEqual(self.stored_seqs("plain"), [None, 1, None])
        self.assertEqual(self.counts("plain"), (3, 1))

    def test_counts_of_a_session_without_events_are_zero(self):
        self.store.create_session(SessionMeta(session_id="empty", started_at=1767225600))
        self.assertEqual(self.counts("empty"), (0, 0))
        (Path(self.tmpdir) / "empty" / "events.ndjson").unlink()
        self.assertEqual(self.counts("empty"), (0, 0))

    def test_counts_cannot_be_set_and_are_not_stored(self):
        body = json.dumps({
            "session_id": "counted", "started_at": 1767225600, "event_count": 99, "max_seq": 99,
        }).encode()
        self.assertEqual(self.request("POST", "/sessions", self.contract, body)[0], 200)
        stored = json.loads((Path(self.tmpdir) / "counted" / "meta.json").read_text())
        self.assertNotIn("event_count", stored)
        self.assertNotIn("max_seq", stored)
        self.assertEqual(self.request("POST", "/sessions", self.contract, body)[0], 200)
        self.assertEqual(self.counts("counted"), (0, 0))
        listed = self.request("GET", "/sessions", self.contract)[2]
        self.assertNotIn("event_count", listed[0])

    def test_counts_an_older_collector_stored_are_not_listed(self):
        # Before this change POST /sessions stored every field of its body, so
        # an older collector's meta.json can hold event_count and max_seq.
        self.store.create_session(SessionMeta(session_id="old", started_at=1767225600))
        meta_file = Path(self.tmpdir) / "old" / "meta.json"
        record = json.loads(meta_file.read_text(encoding="utf-8"))
        record.update(event_count=99, max_seq=99)
        meta_file.write_text(json.dumps(record), encoding="utf-8")
        status, _, listed = self.request("GET", "/sessions", self.contract)
        self.assertEqual(status, 200)
        (entry,) = [item for item in listed if item["session_id"] == "old"]
        self.assertEqual(entry["started_at"], 1767225600)
        self.assertNotIn("event_count", entry)
        self.assertNotIn("max_seq", entry)
        self.assertEqual(self.counts("old"), (0, 0))
        # The stored file keeps them as sent.
        self.assertEqual(json.loads(meta_file.read_text(encoding="utf-8"))["event_count"], 99)

    def test_counts_by_id_prefix(self):
        self.post_events(_ndjson(_seq_record("prefixed-session", 7)))
        status, _, body = self.request("GET", "/sessions/prefixed", self.contract)
        self.assertEqual((status, body["session_id"]), (200, "prefixed-session"))
        self.assertEqual((body["event_count"], body["max_seq"]), (1, 7))

    def test_a_new_collector_on_the_same_storage_keeps_each_seq_once(self):
        batch = _ndjson(*(_seq_record("restart", seq) for seq in range(1, 4)))
        self.post_events(batch)
        # A restart: another collector with an empty index on the storage.
        port = self.second_server()
        resend = _ndjson(*(_seq_record("restart", seq) for seq in range(1, 5)))
        self.assertEqual(self.post_events(resend, port), (200, {"accepted": 4, "errors": 0}))
        self.assertEqual(self.stored_seqs("restart"), [1, 2, 3, 4])
        # The first collector sees what the other one stored.
        self.assertEqual(self.post_events(resend), (200, {"accepted": 4, "errors": 0}))
        self.assertEqual(self.stored_seqs("restart"), [1, 2, 3, 4])
        self.assertEqual(self.counts("restart"), (4, 4))

    def test_lines_another_writer_appends_are_counted_and_not_stored_again(self):
        self.post_events(_ndjson(_seq_record("shared", 1)))
        self.assertEqual(self.counts("shared"), (1, 1))
        # Another program writes the store, as a hook does.
        self.store.append_event("shared", TraceEvent.from_json(json.dumps(_seq_record("shared", 2))))
        self.store.append_event("shared", TraceEvent(event_type=EventType.TOOL_CALL))
        self.assertEqual(self.counts("shared"), (3, 2))
        self.post_events(_ndjson(_seq_record("shared", 2), _seq_record("shared", 3)))
        self.assertEqual(self.stored_seqs("shared"), [1, 2, None, 3])

    def test_a_tenant_tag_rewrite_between_requests_keeps_each_seq_once(self):
        batch = _ndjson(*(_seq_record("tagged", seq) for seq in range(1, 4)))
        self.post_events(batch)
        self.store.tag_session("tagged", "team-a")
        self.assertEqual(self.post_events(batch), (200, {"accepted": 3, "errors": 0}))
        self.assertEqual(self.stored_seqs("tagged"), [1, 2, 3])
        self.assertTrue(verify_chain(self.store, "tagged").ok)

    def test_a_repeat_from_another_tenant_is_refused(self):
        self.post_events(_ndjson(_seq_record("tenanted", 1, tenant_id="team-a")))
        reply = self.post_events(_ndjson(_seq_record("tenanted", 1, tenant_id="team-b")))
        refused = [{"line": 1, "seq": 1, "code": "tenant_mismatch"}]
        self.assertEqual(reply, (202, {"accepted": 0, "errors": 1, "refused": refused}))

    def test_concurrent_posts_of_one_batch_store_each_seq_once(self):
        ports = [self.port, self.second_server()]
        batch = _ndjson(*(_seq_record("race", seq) for seq in range(1, 41)))
        replies = []

        def post(port):
            replies.append(_contract_request(port, "POST", "/events", self.contract, batch))

        with mock.patch("sys.stderr", io.StringIO()):
            threads = [threading.Thread(target=post, args=(ports[n % 2],)) for n in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        self.assertEqual(
            [(status, body) for status, _, body in replies],
            [(200, {"accepted": 40, "errors": 0})] * 8,
        )
        self.assertEqual(sorted(self.stored_seqs("race")), list(range(1, 41)))
        result = verify_chain(self.store, "race")
        self.assertEqual((result.ok, result.state), (True, "unanchored"))

    def test_a_post_reads_only_the_new_lines_of_a_long_session(self):
        lines = [json.dumps(_seq_record("long", seq)) for seq in range(1, 5001)]
        self.store.create_session(SessionMeta(session_id="long", started_at=1767225600))
        (Path(self.tmpdir) / "long" / "events.ndjson").write_text("\n".join(lines) + "\n")
        self.assertEqual(self.counts("long"), (5000, 5000))
        import agent_trace.store as store_module

        batch = _ndjson(*(_seq_record("long", seq) for seq in (5001, 5002, 5003, 1, 2)))
        with mock.patch.object(
            store_module, "_line_facts", wraps=store_module._line_facts
        ) as parsed, mock.patch.object(
            store_module, "refuse_lines_not_utf8"
        ) as whole_read:
            self.assertEqual(self.post_events(batch), (200, {"accepted": 5, "errors": 0}))
            self.assertEqual(self.counts("long"), (5003, 5003))
        # Each new line is parsed once, by the read after its write.
        self.assertEqual(parsed.call_count, 3)
        whole_read.assert_not_called()

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_counts_of_a_symlinked_event_stream_are_session_unreadable(self):
        self.store.create_session(SessionMeta(session_id="linked", started_at=1767225600))
        events_file = Path(self.tmpdir) / "linked" / "events.ndjson"
        outside = Path(self.tmpdir) / "outside.ndjson"
        outside.write_text(json.dumps(_seq_record("linked", 1)) + "\n")
        events_file.unlink()
        os.symlink(outside, events_file)
        self.assert_envelope(
            self.request("GET", "/sessions/linked", self.contract), 400, "session_unreadable",
            "refusing symlinked event stream",
        )
        self.assertEqual(
            self.request("GET", "/sessions/linked", self.auth)[::2],
            (400, {"error": "refusing symlinked event stream"}),
        )

    def test_counts_that_cannot_be_read_are_a_500_that_names_no_path(self):
        self.store.create_session(SessionMeta(session_id="unread", started_at=1767225600))
        secret_path = os.path.join(self.tmpdir, "unread", "events.ndjson")
        failure = PermissionError(13, "Permission denied", secret_path)
        stderr = io.StringIO()
        with mock.patch.object(self.store, "stream_counts", side_effect=failure), \
                mock.patch("sys.stderr", stderr):
            reply = _contract_request(
                self.port, "GET", "/sessions/unread", {**self.contract, "X-Request-Id": "read-1"}
            )
        self.assert_envelope(reply, 500, "internal_error", "the collector could not read the session")
        self.assertNotIn(secret_path, json.dumps(reply[2]))
        self.assertIn("request read-1", stderr.getvalue())
        # The cause as the server prints it. The error quotes the path with
        # repr, which doubles each backslash in a Windows path.
        self.assertIn(str(failure), stderr.getvalue())


class TestEveryErrorStatusHasACode(unittest.TestCase):
    def test_literal_error_statuses_in_server_py_are_in_error_codes(self):
        import ast
        import agent_trace.server as server_module

        tree = ast.parse(Path(server_module.__file__).read_text(encoding="utf-8"))
        statuses = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"_send_json", "_refuse_body"}
                    # read_request_body raises BodyRefused, and _read_body
                    # answers it with _refuse_body(refusal.status, ...).
                    or isinstance(node.func, ast.Name)
                    and node.func.id == "BodyRefused"
                )
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, int)
                and node.args[0].value >= 400
            ):
                statuses.add(node.args[0].value)
        self.assertTrue({400, 401, 403, 404, 409, 411, 413, 500} <= statuses, statuses)
        self.assertEqual(statuses - set(server_module.ERROR_CODES), set())
        # http.server sends 501 itself, after the headers, for a method
        # without a handler.
        self.assertIn(int(HTTPStatus.NOT_IMPLEMENTED), server_module.ERROR_CODES)


if __name__ == "__main__":
    unittest.main()
