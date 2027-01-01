"""Tests for ``agent-strace push`` (src/agent_trace/push.py).

Uploads go to a real ``agent-strace server`` handler in this process. A TCP
proxy between push and the collector cuts connections and answers for the
collector, so each test shows what reached the collector and what it stored.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from dataclasses import dataclass
from email.message import Message
from email.utils import formatdate
from http.server import HTTPServer
from pathlib import Path
from unittest import mock

import agent_trace
from agent_trace import cli, hooks, login, push
from agent_trace import server as server_module
from agent_trace.audit import verify_chain
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

try:
    from _no_telemetry import without_telemetry  # noqa: F401  (turns telemetry off)
except ImportError:
    from tests._no_telemetry import without_telemetry  # noqa: F401


REPO = Path(agent_trace.__file__).resolve().parent.parent.parent
COMMANDS_DOC = REPO / "docs" / "commands.md"
FILES_DOC = REPO / "docs" / "push-files.md"
FIXTURES = REPO / "examples" / "push-files" / "v1"
# The key login saved for the test collector, which agent-strace server checks.
MACHINE_KEY = "ast_" + "5e" * 16
# Text in a session's content that must never leave the machine.
MARKER = "CONTENT-MARKER-7f3a"
# Keys without the ast_ shape, which redact() would hide by its shape alone.
# The second is also a valid error code: [a-z_]{1,64}.
PLAIN_KEY = "plainSecretKey0123456789"
LOWER_KEY = "lowercasekeyonlyabcdef"
NOW = 1_800_000_000.0


# ---------------------------------------------------------------------------
# A collector, a proxy and a clock
# ---------------------------------------------------------------------------


def start_collector(test: unittest.TestCase, *, auth_key: str = MACHINE_KEY,
                    max_body_bytes: int | None = None) -> tuple[int, Path]:
    """Start agent-strace server's handler on a free port; return the port and its storage."""
    storage = Path(tempfile.mkdtemp(prefix="push-collector-")).resolve()
    test.addCleanup(shutil.rmtree, storage, ignore_errors=True)
    kwargs = {"max_body_bytes": max_body_bytes} if max_body_bytes else {}
    handler = server_module._make_handler(TraceStore(storage), threading.Lock(), auth_key=auth_key, **kwargs)

    class Quiet(handler):
        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Quiet)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    test.addCleanup(httpd.server_close)
    test.addCleanup(httpd.shutdown)
    return httpd.server_address[1], storage


def collector_request(port: int, method: str, path: str, body: bytes | None = None,
                      content_type: str = "application/json"):
    headers = {"Authorization": f"Bearer {MACHINE_KEY}", "Agent-Strace-Contract": "1"}
    if body is not None:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=10) as response:
        return response.status, response.read()


def stored_events(port: int, session_id: str) -> list[dict]:
    _status, body = collector_request(port, "GET", f"/sessions/{session_id}/events")
    return [json.loads(line) for line in body.decode().splitlines() if line.strip()]


def stored_meta(port: int, session_id: str) -> dict:
    _status, body = collector_request(port, "GET", f"/sessions/{session_id}")
    return json.loads(body)


def stream_lines(port: int, session_id: str, count: int, *, tier: str | None = "metadata") -> None:
    """Store *count* lines without seq for the session, as hooks stream them, after its body with *tier*."""
    body = {"session_id": session_id, "started_at": NOW}
    if tier is not None:
        body["upload_tier"] = tier
    collector_request(port, "POST", "/sessions", json.dumps(body).encode())
    for number in range(count):
        collector_request(port, "POST", "/events", json.dumps(
            {"event_type": "tool_call", "timestamp": NOW + number, "event_id": f"streamed-{number}",
             "session_id": session_id, "data": {"capture": "metadata-only"}}).encode() + b"\n",
            "application/x-ndjson")


@dataclass
class Seen:
    number: int
    method: str
    path: str
    body: bytes

    def seqs(self) -> list[int]:
        return [json.loads(line)["seq"] for line in self.body.decode().splitlines() if line.strip()]


def http_answer(status: int, document: object, headers: dict | None = None,
                request_id: str = "proxy-answer") -> bytes:
    body = json.dumps(document).encode()
    reason = {202: "Accepted", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
              413: "Payload Too Large", 429: "Too Many Requests", 500: "Internal Server Error",
              501: "Not Implemented", 502: "Bad Gateway", 503: "Service Unavailable",
              504: "Gateway Timeout"}.get(status, "OK")
    lines = [f"HTTP/1.1 {status} {reason}", "Content-Type: application/json",
             f"Content-Length: {len(body)}", f"X-Request-Id: {request_id}",
             "Agent-Strace-Contract: 1", "Connection: close"]
    lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def rewrite_json(response: bytes, change) -> bytes:
    head, _, body = response.partition(b"\r\n\r\n")
    document = change(json.loads(body))
    new = json.dumps(document).encode()
    head_lines = [line for line in head.split(b"\r\n") if not line.lower().startswith(b"content-length:")]
    head_lines.append(f"Content-Length: {len(new)}".encode())
    return b"\r\n".join(head_lines) + b"\r\n\r\n" + new


def _reset(conn: socket.socket) -> None:
    """Close *conn* with a TCP reset, as a collector or a proxy that drops a request does."""
    # struct linger is two ints on POSIX and two unsigned shorts on Windows.
    linger = struct.pack("HH", 1, 0) if os.name == "nt" else struct.pack("ii", 1, 0)
    with contextlib.suppress(OSError):
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
    conn.close()


class FaultProxy:
    """A proxy in front of the collector that does what *decide* says to each request.

    ``decide(seen, length)`` gets the request (its body still empty) and the
    body length, and returns one of:

    - ``"forward"``
    - ``"reset_early"``: reset the connection after the headers, before the body
    - ``"reset"``: read the body, then reset without forwarding
    - ``"cut_mid_body"``: forward the headers and half the body, then cut both sides
    - ``"forward_then_cut"``: forward the request, read the collector's answer,
      then reset instead of passing it on
    - ``("answer", bytes)``: answer for the collector
    - ``("rewrite", function)``: forward, then pass on ``function(answer bytes)``
    """

    def __init__(self, test: unittest.TestCase, upstream: int, decide) -> None:
        self.upstream = upstream
        self.decide = decide
        self.seen: list[Seen] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        test.addCleanup(self.listener.close)
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def events_posts(self) -> list[Seen]:
        return [seen for seen in self.seen if (seen.method, seen.path) == ("POST", "/events")]

    def session_posts(self) -> list[Seen]:
        return [seen for seen in self.seen if (seen.method, seen.path) == ("POST", "/sessions")]

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            try:
                self._one(conn)
            except OSError:
                with contextlib.suppress(OSError):
                    conn.close()

    def _one(self, conn: socket.socket) -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                conn.close()
                return
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        method, path, _version = lines[0].split(" ", 2)
        length = 0
        for line in lines[1:]:
            name, _, value = line.partition(":")
            if name.strip().lower() == "content-length":
                length = int(value.strip())
        seen = Seen(len(self.seen) + 1, method, path, b"")
        self.seen.append(seen)
        action = self.decide(seen, length)
        if action == "reset_early":
            _reset(conn)
            return
        while len(body) < length:
            chunk = conn.recv(65536)
            if not chunk:
                break
            body += chunk
        seen.body = body
        request = head + b"\r\n\r\n" + body
        if action == "reset":
            _reset(conn)
            return
        if action == "cut_mid_body":
            with socket.create_connection(("127.0.0.1", self.upstream)) as up:
                up.sendall(head + b"\r\n\r\n" + body[: len(body) // 2])
                up.shutdown(socket.SHUT_WR)
                self._read_all(up)
            _reset(conn)
            return
        if isinstance(action, tuple) and action[0] == "answer":
            conn.sendall(action[1])
            conn.close()
            return
        response = self._exchange(request)
        if action == "forward_then_cut":
            _reset(conn)
            return
        if isinstance(action, tuple) and action[0] == "rewrite":
            response = action[1](response)
        conn.sendall(response)
        conn.close()

    def _exchange(self, request: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.upstream)) as up:
            up.sendall(request)
            return self._read_all(up)

    @staticmethod
    def _read_all(sock: socket.socket) -> bytes:
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)


def forward(_seen, _length):
    return "forward"


class FakeClock:
    """A clock whose sleeps take no time; random() is 1.0, so a backoff is its full length."""

    def __init__(self):
        self.sleeps: list[float] = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if len(self.sleeps) > 200:
            raise AssertionError("push slept more than 200 times")

    def clock(self) -> push.Clock:
        return push.Clock(sleep=self.sleep, random=lambda: 1.0, time=lambda: NOW)


@contextlib.contextmanager
def no_network():
    """Fail the test on any attempt to open a connection."""
    def refuse(*args, **kwargs):
        raise AssertionError("push opened a network connection")

    with mock.patch.object(socket, "create_connection", refuse), \
            mock.patch.object(socket.socket, "connect", refuse), \
            mock.patch.object(socket.socket, "connect_ex", refuse):
        yield


# ---------------------------------------------------------------------------
# The test case
# ---------------------------------------------------------------------------


class PushCase(unittest.TestCase):
    """A fresh HOME, a work directory, and a trace store with one project."""

    maxDiff = None

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="push-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGENT_TRACE_DIR", "AGENT_STRACE_WORKSPACE", "AGENT_STRACE_TENANT_ID",
                     "AGENT_STRACE_PUSH_ENDPOINT", "AGENT_STRACE_ENDPOINT", "AGENT_STRACE_AUTH_KEY",
                     "http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            os.environ.pop(name, None)
        self.work = self.root / "work"
        self.work.mkdir()
        old = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, old)
        self.project = str(self.root / "src" / "app")
        self.traces = self.root / "traces"
        self.store = TraceStore(self.traces, redact=False)
        self.push_json = self.home / ".agent-strace" / "push.json"
        self.ledger_file = self.traces / push.LEDGER_FILE
        self.fake = FakeClock()

    # -- local sessions ------------------------------------------------------

    def make_session(self, session_id, events=0, *, project=None, size=0, started_at=NOW,
                     **fields) -> SessionMeta:
        meta = SessionMeta(
            session_id=session_id, started_at=started_at, agent_name="claude-code",
            attribution={"working_dir": project or self.project},
            tenant_id="", **fields,
        )
        self.store.create_session(meta)
        self.add_events(session_id, events, size=size)
        return meta

    def add_events(self, session_id, count, *, start=0, size=0):
        if not count:
            return
        self.store.append_events(session_id, [
            TraceEvent(
                event_type=EventType.TOOL_CALL, timestamp=NOW + start + i, session_id=session_id,
                tenant_id="", data={"tool_name": "Bash", "command": f"echo {start + i} " + "x" * size},
            )
            for i in range(count)
        ])

    def events_path(self, session_id) -> Path:
        return self.traces / session_id / "events.ndjson"

    def local_files(self) -> dict[str, str]:
        return {
            str(path.relative_to(self.traces)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(self.traces.rglob("*"))
            if path.is_file() and not path.name.startswith(push.LEDGER_FILE)
        }

    # -- login and push ------------------------------------------------------

    def save_login(self, endpoint, *, projects=None, key=MACHINE_KEY):
        self.push_json.parent.mkdir(mode=0o700, exist_ok=True)
        data = {
            "version": 1, "endpoint": endpoint, "key": key, "machine_name": "test-machine",
            "saved_at": int(NOW),
            "projects": projects if projects is not None else {self.project: {"upload": True}},
        }
        self.push_json.write_text(json.dumps(data), encoding="utf-8")

    def run_push(self, *argv, clock=None):
        args = cli.build_parser().parse_args(["--trace-dir", str(self.traces), "push", *argv])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = push.run_push(args, clock=clock or self.fake.clock())
        return code, out.getvalue(), err.getvalue()

    def ledger(self) -> dict:
        return json.loads(self.ledger_file.read_text(encoding="utf-8"))

    def entry(self, endpoint, session_id) -> dict:
        return self.ledger()["endpoints"][endpoint]["sessions"][session_id]

    def assert_stored_once(self, port, session_id, count):
        """The collector holds each seq from 1 to *count* once, and agent-strace verify passes."""
        seqs = [event["seq"] for event in stored_events(port, session_id)]
        self.assertEqual(sorted(seqs), list(range(1, count + 1)))
        meta = stored_meta(port, session_id)
        self.assertEqual((meta["event_count"], meta["max_seq"]), (count, count))

    def collector(self, **kwargs) -> tuple[int, Path]:
        return start_collector(self, **kwargs)

    def proxied(self, decide, *, key=MACHINE_KEY, **kwargs) -> tuple[FaultProxy, int, Path]:
        port, storage = self.collector(auth_key=key, **kwargs)
        proxy = FaultProxy(self, port, decide)
        self.save_login(proxy.url, key=key)
        return proxy, port, storage

    def fresh_store(self):
        """Point the test at a new, empty trace store."""
        self.traces = Path(tempfile.mkdtemp(prefix="push-traces-", dir=self.root))
        self.store = TraceStore(self.traces, redact=False)
        self.ledger_file = self.traces / push.LEDGER_FILE


# ---------------------------------------------------------------------------
# Upload and confirmation
# ---------------------------------------------------------------------------


class TestUpload(PushCase):
    def test_uploads_in_batches_and_confirms_by_count(self):
        self.make_session("sess-big-0001", 1200)
        proxy, port, storage = self.proxied(forward)
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIn("sess-big-0001  uploaded: 1200 events confirmed (1200 sent in this run)", out)
        self.assertEqual([len(seen.seqs()) for seen in proxy.events_posts()], [500, 500, 200])
        # A new session starts with GET /sessions/<id>: the hooks may have
        # streamed lines for it. Here the collector has no such session.
        self.assertEqual(
            [(seen.method, seen.path) for seen in proxy.seen],
            [("GET", "/sessions/sess-big-0001"), ("POST", "/sessions"), ("GET", "/sessions/sess-big-0001")]
            + [("POST", "/events")] * 3
            + [("POST", "/sessions"), ("GET", "/sessions/sess-big-0001")],
        )
        self.assert_stored_once(port, "sess-big-0001", 1200)
        # prev_hash was left out, and the collector chained what it stored.
        self.assertTrue(all("prev_hash" not in json.loads(line) for seen in proxy.events_posts()
                            for line in seen.body.decode().splitlines()))
        self.assertTrue(verify_chain(TraceStore(storage), "sess-big-0001").ok)
        entry = self.entry(proxy.url, "sess-big-0001")
        self.assertEqual(entry["status"], "uploaded")
        self.assertEqual((entry["confirmed_seq"], entry["confirmed_count"]), (1200, 1200))
        self.assertEqual(entry["confirmed_bytes"], self.events_path("sess-big-0001").stat().st_size)
        self.assertEqual((entry["tier"], entry["sanitizer_version"]), ("metadata", "1"))
        self.assertEqual(self.sleeps(), [])

    def sleeps(self):
        return self.fake.sleeps

    def test_a_second_run_sends_nothing(self):
        self.make_session("sess-0001", 3)
        proxy, _port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        before = len(proxy.seen)
        code, out, _err = self.run_push()
        self.assertEqual(code, 0)
        self.assertEqual(len(proxy.seen), before)
        self.assertIn("Done: 0 uploaded, 1 up to date, 0 not uploaded.", out)

    def test_resumes_after_the_last_confirmed_seq(self):
        self.make_session("sess-0001", 10)
        proxy, port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        self.add_events("sess-0001", 5, start=100)
        proxy.seen.clear()
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual([seen.seqs() for seen in proxy.events_posts()], [[11, 12, 13, 14, 15]])
        self.assertIn("15 events confirmed (5 sent in this run)", out)
        self.assert_stored_once(port, "sess-0001", 15)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["confirmed_seq"], 15)

    def test_new_metadata_alone_sends_only_metadata(self):
        meta = self.make_session("sess-0001", 4)
        proxy, port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        meta.ended_at = NOW + 60
        self.store.update_meta(meta)
        proxy.seen.clear()
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual([(s.method, s.path) for s in proxy.seen],
                         [("POST", "/sessions"), ("GET", "/sessions/sess-0001")])
        self.assertEqual(stored_meta(port, "sess-0001")["ended_at"], NOW + 60)

    def test_a_session_without_events_is_confirmed_at_zero(self):
        self.make_session("sess-empty-01")
        proxy, _port, _storage = self.proxied(forward)
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual(proxy.events_posts(), [])
        entry = self.entry(proxy.url, "sess-empty-01")
        self.assertEqual((entry["status"], entry["confirmed_seq"], entry["confirmed_count"]),
                         ("uploaded", 0, 0))

    def test_local_files_are_not_changed(self):
        self.make_session("sess-0001", 30)
        self.make_session("sess-0002", 2)
        before = self.local_files()
        self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(self.local_files(), before)

    def test_an_unchanged_uploaded_session_is_not_read_again(self):
        self.make_session("sess-0001", 3)
        proxy, _port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        # Same size, same metadata: push trusts the ledger and does not read
        # the file, so it does not see that the bytes are not events any more.
        path = self.events_path("sess-0001")
        path.write_bytes(b"x" * (path.stat().st_size - 1) + b"\n")
        proxy.seen.clear()
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual(proxy.seen, [])
        self.assertIn("Done: 0 uploaded, 1 up to date, 0 not uploaded.", out)

    def test_sessions_are_read_one_at_a_time(self):
        self.make_session("sess-old-001", 3, started_at=NOW - 60)
        self.make_session("sess-new-001", 3)
        self.proxied(forward)
        order = []
        plan, request = push.plan_session, push.Client.request

        def planning(store, meta, project, **options):
            order.append(("plan", meta.session_id))
            return plan(store, meta, project, **options)

        def requesting(client, method, path, **kwargs):
            order.append((method, path))
            return request(client, method, path, **kwargs)

        with mock.patch.object(push, "plan_session", planning), \
                mock.patch.object(push.Client, "request", requesting):
            self.assertEqual(self.run_push()[0], 0)
        # The second session is read only after the first one's last request.
        self.assertEqual(order[0], ("plan", "sess-old-001"))
        last_old = max(i for i, item in enumerate(order) if item == ("GET", "/sessions/sess-old-001"))
        self.assertEqual(order.index(("plan", "sess-new-001")), last_old + 1)

    def test_ctrl_c_keeps_what_was_confirmed_and_the_next_run_stores_each_line_once(self):
        self.make_session("sess-done-01", 3, started_at=NOW - 60)
        self.make_session("sess-cut-001", 1200)
        proxy, port, _storage = self.proxied(forward)
        request = push.Client.request
        posts = []

        def interrupted(client, method, path, **kwargs):
            answer = request(client, method, path, **kwargs)
            if (method, path) == ("POST", "/events"):
                posts.append(path)
                if len(posts) == 3:
                    # The collector stored the batch; the answer never arrives.
                    raise KeyboardInterrupt
            return answer

        with mock.patch.object(push.Client, "request", interrupted):
            code, _out, err = self.run_push()
        self.assertEqual(code, push.EXIT_INTERRUPTED)
        self.assertIn("Stopped. Sessions confirmed before the stop are in the upload ledger.", err)
        sessions = self.ledger()["endpoints"][proxy.url]["sessions"]
        self.assertEqual(sessions["sess-done-01"]["status"], "uploaded")
        # Written before the session's first post: nothing confirmed, no error.
        self.assertEqual({name: sessions["sess-cut-001"].get(name) for name in (
            "status", "confirmed_seq", "confirmed_count", "error", "streamed_count")},
            {"status": "sending", "confirmed_seq": 0, "confirmed_count": 0, "error": None, "streamed_count": None})
        self.assertEqual(sorted(e["seq"] for e in stored_events(port, "sess-cut-001")), list(range(1, 1001)))
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIn("Done: 1 uploaded, 1 up to date, 0 not uploaded.", out)
        self.assert_stored_once(port, "sess-cut-001", 1200)

    def test_through_the_cli_entry_point(self):
        self.make_session("sess-0001", 2)
        port, _storage = self.collector()
        self.save_login(f"http://127.0.0.1:{port}")
        out, err = io.StringIO(), io.StringIO()
        argv = ["agent-strace", "--trace-dir", str(self.traces), "push"]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as stop:
            cli.main()
        self.assertEqual(stop.exception.code, 0, err.getvalue())
        self.assert_stored_once(port, "sess-0001", 2)


# ---------------------------------------------------------------------------
# A connection cut in the middle of a batch
# ---------------------------------------------------------------------------


class TestConnectionCut(PushCase):
    """The Done-when: a cut loses nothing, stores nothing twice, and confirms only by count."""

    def cut_post(self, number, action):
        """Return a decide that does *action* to the *number*th POST /events only."""
        posts = []

        def decide(seen, _length):
            if (seen.method, seen.path) == ("POST", "/events"):
                posts.append(seen)
                if len(posts) == number:
                    return action
            return "forward"
        return decide

    def test_a_cut_after_the_collector_stored_the_batch_stores_nothing_twice(self):
        self.make_session("sess-cut-0001", 1200)
        proxy, port, _storage = self.proxied(self.cut_post(2, "forward_then_cut"))
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        posts = proxy.events_posts()
        # The cut batch went twice, the second time in halves.
        self.assertEqual([len(seen.seqs()) for seen in posts], [500, 500, 250, 250, 200])
        self.assertEqual(posts[1].seqs(), posts[2].seqs() + posts[3].seqs())
        self.assert_stored_once(port, "sess-cut-0001", 1200)
        self.assertEqual(self.entry(proxy.url, "sess-cut-0001")["status"], "uploaded")
        self.assertIn("uploaded: 1200 events confirmed", out)

    def test_a_cut_in_the_middle_of_a_body_loses_nothing(self):
        self.make_session("sess-cut-0001", 1200)
        proxy, port, _storage = self.proxied(self.cut_post(2, "cut_mid_body"))
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual([len(seen.seqs()) for seen in proxy.events_posts()], [500, 500, 250, 250, 200])
        self.assert_stored_once(port, "sess-cut-0001", 1200)

    def test_cuts_that_outlast_a_run_lose_nothing_and_the_next_run_finishes(self):
        self.make_session("sess-cut-0001", 1200)
        self.make_session("sess-next-001", 3)
        state = {"cut": True}

        def decide(seen, _length):
            # Requests 1 to 3 are GET /sessions/<id>, POST /sessions and the
            # counts check; the first batch goes through.
            if state["cut"] and (seen.method, seen.path) == ("POST", "/events") and seen.number > 4:
                return "cut_mid_body"
            return "forward"

        proxy, port, _storage = self.proxied(decide)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-cut-0001  not uploaded: the collector closed the connection", out)
        # One session that cannot be sent does not stop the others.
        self.assertIn("sess-next-001  not uploaded", out)
        entry = self.entry(proxy.url, "sess-cut-0001")
        self.assertEqual((entry["status"], entry["confirmed_seq"], entry["error"]),
                         ("sending", 0, "connection_reset"))
        stored = [event["seq"] for event in stored_events(port, "sess-cut-0001")]
        self.assertEqual(stored, list(range(1, 501)))
        state["cut"] = False
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assert_stored_once(port, "sess-cut-0001", 1200)
        self.assert_stored_once(port, "sess-next-001", 3)
        self.assertEqual(self.entry(proxy.url, "sess-cut-0001")["status"], "uploaded")

    def test_a_cut_on_the_count_check_is_tried_again(self):
        self.make_session("sess-0001", 3)
        gets = []

        def decide(seen, _length):
            if seen.method == "GET":
                gets.append(seen)
                # After the GET a new session starts with, and the counts
                # check: the GET that confirms the upload.
                if len(gets) == 3:
                    return "reset"
            return "forward"

        proxy, port, _storage = self.proxied(decide)
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(gets), 4)
        self.assertEqual(self.fake.sleeps, [1.0])
        self.assertIn("Could not reach the collector", err)
        self.assert_stored_once(port, "sess-0001", 3)


# ---------------------------------------------------------------------------
# Splitting a batch
# ---------------------------------------------------------------------------


class TestSplit(PushCase):
    def test_a_reset_on_a_large_post_splits_the_batch_without_waiting(self):
        self.make_session("sess-0001", 500, size=200)

        def decide(seen, length):
            return "reset_early" if seen.path == "/events" and length > 30_000 else "forward"

        proxy, port, _storage = self.proxied(decide)
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        delivered = [seen for seen in proxy.events_posts() if len(seen.body) <= 30_000 and seen.body]
        self.assertEqual(sum(len(seen.seqs()) for seen in delivered), 500)
        self.assertEqual(self.fake.sleeps, [])
        self.assertNotIn("Could not reach", err)
        self.assert_stored_once(port, "sess-0001", 500)

    def test_the_collectors_own_body_limit_is_split_under(self):
        # agent-strace server answers 413 and closes the connection before it
        # reads a body over its limit; urllib may see the 413 or a reset.
        self.make_session("sess-0001", 500, size=300)
        port, _storage = self.collector(max_body_bytes=40_000)
        self.save_login(f"http://127.0.0.1:{port}")
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assert_stored_once(port, "sess-0001", 500)

    def test_a_413_splits_the_batch(self):
        self.make_session("sess-0001", 40)
        too_large = http_answer(413, {"error": {"code": "payload_too_large", "message": "too large",
                                                "request_id": "r"}})

        def decide(seen, length):
            return ("answer", too_large) if seen.path == "/events" and length > 2_000 else "forward"

        proxy, port, _storage = self.proxied(decide)
        self.assertEqual(self.run_push()[0], 0)
        self.assert_stored_once(port, "sess-0001", 40)
        self.assertEqual(self.fake.sleeps, [])

    def test_one_line_over_the_limit_fails_its_session_only(self):
        # The metadata tier keeps key names, so this line stays large.
        self.make_session("sess-huge-001")
        self.store.append_event("sess-huge-001", TraceEvent(
            event_type=EventType.TOOL_CALL, timestamp=NOW, session_id="sess-huge-001", tenant_id="",
            data={"tool_name": "Write", "input": {f"key_{i:05d}": "v" for i in range(5000)}},
        ))
        self.make_session("sess-small-01", 2)
        port, _storage = self.collector(max_body_bytes=40_000)
        self.save_login(f"http://127.0.0.1:{port}")
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertRegex(out, r"sess-huge-001  not uploaded: the (line with seq 1 \(\d+ bytes\) is over|"
                              r"collector closed the connection on the line with seq 1)")
        self.assertIn("sess-small-01  uploaded", out)
        self.assertNotEqual(self.entry(f"http://127.0.0.1:{port}", "sess-huge-001")["status"], "uploaded")


    def test_a_line_that_is_reset_alone_is_sent_once_more_only(self):
        self.make_session("sess-0001")
        self.add_events("sess-0001", 1)
        # The metadata tier keeps key names, so this line stays large.
        self.store.append_event("sess-0001", TraceEvent(
            event_type=EventType.TOOL_CALL, timestamp=NOW + 1, session_id="sess-0001", tenant_id="",
            data={"tool_name": "Write", "input": {f"key_{i:05d}": "v" for i in range(3000)}},
        ))
        self.add_events("sess-0001", 1, start=2)

        def decide(seen, length):
            return "reset" if seen.path == "/events" and length > 30_000 else "forward"

        proxy, _port, _storage = self.proxied(decide)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("not uploaded: the collector closed the connection on the line with seq 2", out)
        alone = [seen for seen in proxy.events_posts() if seen.seqs() == [2]]
        self.assertEqual(len(alone), push.ONE_LINE_RESET_ATTEMPTS)
        self.assertEqual(self.fake.sleeps, [1.0])


# ---------------------------------------------------------------------------
# Waiting and retrying
# ---------------------------------------------------------------------------


def unavailable(retry_after=None, *, envelope=None, header=True):
    error = {"code": "unavailable", "message": "down for maintenance", "request_id": "r-503"}
    if envelope is not None:
        error["retry_after"] = envelope
    headers = {"Retry-After": str(retry_after)} if retry_after is not None and header else {}
    return ("answer", http_answer(503, {"error": error}, headers))


class TestWait(PushCase):
    def answer_first(self, count, answer, path="/events"):
        answered = []

        def decide(seen, _length):
            if seen.path == path and len(answered) < count:
                answered.append(seen)
                return answer
            return "forward"
        return decide

    def test_a_503_waits_as_asked_and_never_counts_as_a_failure(self):
        self.make_session("sess-0001", 3)
        # More 503s than MAX_ATTEMPTS: a 503 only makes the run wait.
        count = push.MAX_ATTEMPTS + 2
        proxy, port, _storage = self.proxied(self.answer_first(count, unavailable(7)))
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.sleeps, [7] * count)
        self.assertIn("The collector answered HTTP 503 unavailable: down for maintenance "
                      "(request ID proxy-answer); trying again in 7 s.", err)
        self.assert_stored_once(port, "sess-0001", 3)

    def test_a_503_without_retry_after_backs_off(self):
        self.make_session("sess-0001", 3)
        self.proxied(self.answer_first(3, unavailable()))
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(self.fake.sleeps, [1, 2, 4])

    def test_retry_after_in_the_envelope_counts(self):
        self.make_session("sess-0001", 3)
        self.proxied(self.answer_first(1, unavailable(envelope=11)))
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(self.fake.sleeps, [11])

    def test_a_429_waits_too(self):
        self.make_session("sess-0001", 3)
        limited = http_answer(429, {"error": {"code": "rate_limited", "message": "slow down",
                                              "request_id": "r", "retry_after": 5}}, {"Retry-After": "5"})
        self.proxied(self.answer_first(2, ("answer", limited), path="/sessions"))
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(self.fake.sleeps, [5, 5])

    def test_a_long_wait_stops_the_run_and_loses_nothing(self):
        self.make_session("sess-0001", 3)
        proxy, port, _storage = self.proxied(self.answer_first(1, unavailable(3600)))
        code, out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertEqual(self.fake.sleeps, [])
        self.assertIn("asks to wait 3600 s. Nothing was lost", err)
        self.assertNotIn("uploaded", out.replace("not uploaded", ""))
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assert_stored_once(port, "sess-0001", 3)

    def test_one_wait_over_the_limit_stops_the_run(self):
        self.make_session("sess-0001", 3)
        self.proxied(self.answer_first(1, unavailable(push.MAX_WAIT + 1)))
        code, _out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertEqual(self.fake.sleeps, [])
        self.assertIn(f"asks to wait {push.MAX_WAIT + 1} s. Nothing was lost", err)

    def test_waits_stop_at_the_run_limit(self):
        self.make_session("sess-0001", 3)
        self.proxied(self.answer_first(1000, unavailable(push.MAX_WAIT)))
        code, _out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertEqual(sum(self.fake.sleeps), push.RUN_WAIT)
        self.assertIn("Nothing was lost", err)

    def test_a_500_is_tried_with_backoff_then_fails_the_session(self):
        self.make_session("sess-0001", 3)
        self.make_session("sess-0002", 2)
        failing = http_answer(500, {"error": {"code": "internal_error", "message": "failed",
                                              "request_id": "r"}})
        events = []

        def decide(seen, _length):
            if seen.path == "/events":
                events.append(seen)
                if len(events) <= push.MAX_ATTEMPTS:
                    return ("answer", failing)
            return "forward"

        proxy, port, _storage = self.proxied(decide)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertEqual(self.fake.sleeps, [1, 2, 4, 8])
        self.assertIn("sess-0001  not uploaded: the collector refused a batch: HTTP 500 internal_error", out)
        self.assertIn("sess-0002  uploaded", out)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["error"], "internal_error")

    def test_an_unreachable_collector_stops_the_run(self):
        self.make_session("sess-0001", 3)
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        self.save_login(f"http://127.0.0.1:{port}")
        code, _out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertEqual(self.fake.sleeps, [1, 2, 4, 8])
        self.assertIn("Error: could not reach the collector", err)
        entry = self.ledger()["endpoints"].get(f"http://127.0.0.1:{port}") if self.ledger_file.exists() else None
        self.assertIsNone(entry)

    def test_a_refused_key_stops_the_run(self):
        self.make_session("sess-0001", 3)
        self.make_session("sess-0002", 3)
        port, _storage = self.collector()
        self.save_login(f"http://127.0.0.1:{port}", key="ast_wrong_key_0123456789")
        code, out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("the collector refused this machine's key: HTTP 401 unauthorized", err)
        self.assertIn("Run agent-strace login again", err)
        self.assertNotIn("ast_wrong_key_0123456789", out + err)

    def test_a_401_stops_the_run(self):
        self.make_session("sess-0001", 3, started_at=NOW - 60)
        self.make_session("sess-0002", 3)
        unauthorized = http_answer(401, {"error": {"code": "unauthorized", "message": "unknown key",
                                                   "request_id": "r"}})
        proxy, _port, _storage = self.proxied(lambda seen, _n: ("answer", unauthorized))
        code, out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("the collector refused this machine's key: HTTP 401 unauthorized", err)
        self.assertIn("Run agent-strace login again", err)
        # Nothing after the 401 is sent: no other session would get past it.
        self.assertEqual(len(proxy.seen), 1)
        self.assertNotIn("sess-0002", out)

    # A 403 is the contract's forbidden, "the key cannot do this": here, a
    # collector that limits this key to sessions it can take refuses one.
    FORBIDDEN = http_answer(403, {"error": {"code": "forbidden", "message": "not for this key's tier",
                                            "request_id": "r"}}, request_id="req-403")

    def assert_only_that_session_fails(self, proxy, port, refused):
        """Over two runs, sess-0001 is refused once in each and named, and sess-0002 is sent."""
        for run, sess_0002 in ((1, "sess-0002  uploaded: 3 events confirmed (3 sent in this run)"),
                               (2, None)):
            code, out, err = self.run_push()
            self.assertEqual(code, 1, out + err)
            self.assertIn("sess-0001  not uploaded: the collector refused this session for this key: "
                          "HTTP 403 forbidden: not for this key's tier (request ID req-403)", out)
            self.assertNotIn("login again", out + err)
            if sess_0002:
                self.assertIn(sess_0002, out)
                self.assertIn("Done: 1 uploaded, 0 up to date, 1 not uploaded.", out)
            else:
                self.assertIn("Done: 0 uploaded, 1 up to date, 1 not uploaded.", out)
            # Not sent again in the run: one refused request in each.
            self.assertEqual(len([seen for seen in proxy.seen if refused(seen)]), run)
            # Another session was uploaded, or is up to date, so the key can send.
            self.assertNotIn("to every session", out)
        self.assert_stored_once(port, "sess-0002", 3)
        entry = self.entry(proxy.url, "sess-0001")
        self.assertEqual((entry["status"], entry["error"]), ("sending", "forbidden"))

    def test_a_403_to_a_session_body_fails_only_that_session(self):
        self.make_session("sess-0001", 3, started_at=NOW - 60)
        self.make_session("sess-0002", 3)
        # The agent_name goes as written, so this body is over 1000 bytes.
        meta_path = self.traces / "sess-0001" / "meta.json"
        meta_path.write_text(json.dumps({**json.loads(meta_path.read_text()), "agent_name": "a" * 1100}))

        def refused(seen, length=None):
            return (seen.method, seen.path) == ("POST", "/sessions") and len(seen.body) > 1000

        proxy, port, _storage = self.proxied(
            lambda seen, length: ("answer", self.FORBIDDEN)
            if (seen.method, seen.path) == ("POST", "/sessions") and length > 1000 else "forward")
        self.assert_only_that_session_fails(proxy, port, refused)
        # The collector got nothing of it.
        self.assertFalse(any(b"sess-0001" in seen.body for seen in proxy.seen if not refused(seen)))

    def test_a_403_to_a_session_batch_fails_only_that_session(self):
        self.make_session("sess-0002", 3)
        self.make_session("sess-0001", 3, started_at=NOW - 60)
        # More lines, so sess-0001's one batch is the larger.
        self.add_events("sess-0001", 37, start=3)
        large = 4 * len(self.events_path("sess-0002").read_bytes())
        proxy, port, _storage = self.proxied(
            lambda seen, length: ("answer", self.FORBIDDEN)
            if (seen.method, seen.path) == ("POST", "/events") and length > large else "forward")
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-0001  not uploaded: the collector refused this session for this key: "
                      "HTTP 403 forbidden: not for this key's tier (request ID req-403)", out)
        self.assertIn("sess-0002  uploaded: 3 events confirmed (3 sent in this run)", out)
        self.assertNotIn("login again", out)
        self.assertNotIn("to every session", out)
        # One batch went, and it was not sent again in the run.
        self.assertEqual(len([seen for seen in proxy.events_posts() if b"sess-0001" in seen.body]), 1)
        self.assert_stored_once(port, "sess-0002", 3)
        self.assertEqual(stored_events(port, "sess-0001"), [])
        self.assertEqual(self.entry(proxy.url, "sess-0001")["error"], "forbidden")

    def test_a_403_to_every_session_says_the_key_may_not_send(self):
        # A key that may not send at all, such as a read-only one.
        self.make_session("sess-0001", 3, started_at=NOW - 60)
        self.make_session("sess-0002", 3)
        proxy, _port, _storage = self.proxied(lambda seen, _length: ("answer", self.FORBIDDEN))
        code, out, err = self.run_push()
        self.assertEqual(code, 1)
        for session_id in ("sess-0001", "sess-0002"):
            self.assertIn(f"{session_id}  not uploaded: the collector refused this session for this key", out)
        self.assertTrue(out.endswith(
            "Done: 0 uploaded, 0 up to date, 2 not uploaded.\n"
            "The collector answered HTTP 403 to every session in this run, so this machine's key may not be allowed to send to it.\n"), out)
        self.assertEqual(len(proxy.seen), 2)

    def test_a_run_that_sends_nothing_does_not_blame_the_key(self):
        # No session to send: its project is turned off, so no 403 came either.
        self.make_session("sess-0001", 3)
        proxy, _port, _storage = self.proxied(lambda seen, _length: ("answer", self.FORBIDDEN))
        self.save_login(proxy.url, projects={self.project: {"upload": False}})
        code, out, _err = self.run_push()
        self.assertEqual(code, 0, out)
        self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded.", out)
        self.assertNotIn("to every session", out)
        self.assertEqual(proxy.seen, [])

    def test_a_run_with_no_sessions_does_not_blame_the_key(self):
        # A trace store with no session at all: nothing was tried, so no 403 came.
        self.traces.mkdir(parents=True, exist_ok=True)
        proxy, _port, _storage = self.proxied(lambda seen, _length: ("answer", self.FORBIDDEN))
        code, out, _err = self.run_push()
        self.assertEqual(code, 0, out)
        self.assertTrue(out.endswith("Done: 0 uploaded, 0 up to date, 0 not uploaded.\n"), out)
        self.assertNotIn("to every session", out)
        self.assertEqual(proxy.seen, [])

    def test_a_403_beside_a_session_left_out_by_project_does_not_blame_the_key(self):
        # Every session push tried to send got a 403, but another one was not
        # tried: its project is not turned on in push.json.
        elsewhere = str(self.root / "other-project")
        for name, choice in (("turned off", {elsewhere: {"upload": False}}),
                             ("not listed", {}),
                             ("neither true nor false", {elsewhere: {"upload": "yes"}})):
            with self.subTest(name):
                self.fresh_store()
                self.make_session("sess-0001", 3)
                self.make_session("sess-0002", 3, project=elsewhere)
                proxy, _port, _storage = self.proxied(lambda seen, _length: ("answer", self.FORBIDDEN))
                self.save_login(proxy.url, projects={self.project: {"upload": True}, **choice})
                code, out, _err = self.run_push()
                self.assertEqual(code, 1)
                self.assertIn("sess-0001  not uploaded: the collector refused this session for this key", out)
                self.assertIn("Not sent: 1 session in projects", out)
                self.assertNotIn("to every session", out)
                self.assertNotIn(b"sess-0002", b"".join(seen.body for seen in proxy.seen))

    def test_a_403_beside_another_outcome_does_not_blame_the_key(self):
        refused_metadata = http_answer(400, {"error": {"code": "invalid_request", "request_id": "r"}})
        for name, prepare, other in (
            # One session refused another way: only the 403 is the key's.
            ("another refusal", lambda: None, refused_metadata),
            # A session not sent for a reason on this machine.
            ("a session left out", lambda: self.events_path("sess-0002").write_text("{not json\n"), None),
        ):
            with self.subTest(name):
                self.fresh_store()
                self.make_session("sess-0001", 3, started_at=NOW - 60)
                self.make_session("sess-0002", 3)
                meta_path = self.traces / "sess-0001" / "meta.json"
                meta_path.write_text(json.dumps({**json.loads(meta_path.read_text()), "agent_name": "a" * 1100}))
                prepare()

                def decide(seen, length, other=other):
                    if (seen.method, seen.path) != ("POST", "/sessions"):
                        return "forward"
                    if length > 1000:
                        return ("answer", self.FORBIDDEN)
                    return ("answer", other) if other else "forward"

                _proxy, _port, _storage = self.proxied(decide)
                code, out, _err = self.run_push()
                self.assertEqual(code, 1)
                self.assertIn("sess-0001  not uploaded: the collector refused this session for this key", out)
                self.assertIn("sess-0002  not", out)
                self.assertNotIn("to every session", out)

    def test_a_403_keeps_the_collectors_code(self):
        for code_sent, kept in (("quota_exceeded", "quota_exceeded"), ("forbidden", "forbidden"),
                                ("tier_limit", "http_403"), (None, "http_403")):
            with self.subTest(code=code_sent):
                self.fresh_store()
                self.make_session("sess-0001", 3)
                error = {"request_id": "r"} if code_sent is None else {"code": code_sent, "request_id": "r"}
                answer = http_answer(403, {"error": error}, request_id="req-403")
                proxy, _port, _storage = self.proxied(lambda seen, _length, answer=answer: ("answer", answer))
                code, out, _err = self.run_push()
                self.assertEqual(code, 1)
                self.assertIn("sess-0001  not uploaded: the collector refused this session for this key: HTTP 403", out)
                self.assertEqual(self.entry(proxy.url, "sess-0001")["error"], kept)

    def test_a_403_to_a_session_count_fails_only_that_session(self):
        self.make_session("sess-0001", 3, started_at=NOW - 60)
        self.make_session("sess-0002", 3)

        def refused(seen):
            return (seen.method, seen.path) == ("GET", "/sessions/sess-0001")

        proxy, port, _storage = self.proxied(
            lambda seen, _length: ("answer", self.FORBIDDEN) if refused(seen) else "forward")
        self.assert_only_that_session_fails(proxy, port, refused)

    def test_a_route_the_collector_does_not_serve_stops_the_run(self):
        for status, method, path, what in (
            (404, "POST", "/events", "POST /events"),
            (405, "POST", "/events", "POST /events"),
            (501, "POST", "/sessions", "POST /sessions"),
            (405, "GET", None, "GET /sessions/<id>"),
        ):
            with self.subTest(status=status, what=what):
                self.ledger_file.unlink(missing_ok=True)
                self.make_session("sess-0001", 3, started_at=NOW - 60)
                self.make_session("sess-0002", 3)
                answer = http_answer(status, {"error": {"code": "not_found", "message": "no",
                                                        "request_id": "r"}})

                def decide(seen, _n, method=method, path=path, answer=answer):
                    if seen.method == method and (path is None or seen.path == path):
                        return ("answer", answer)
                    return "forward"

                proxy, _port, _storage = self.proxied(decide)
                code, _out, err = self.run_push()
                self.assertEqual(code, 1)
                self.assertIn(f"Error: the collector does not serve {what}: HTTP {status}", err)
                self.assertFalse(any("sess-0002" in seen.path or b"sess-0002" in seen.body
                                     for seen in proxy.seen))

    def test_502_and_504_are_tried_again(self):
        for status in (502, 504):
            with self.subTest(status=status):
                self.fake.sleeps.clear()
                self.make_session(f"sess-{status}", 3)
                gateway = http_answer(status, {"error": {"code": "unavailable", "message": "gateway",
                                                         "request_id": "r"}})
                _proxy, port, _storage = self.proxied(self.answer_first(1, ("answer", gateway)))
                code, _out, err = self.run_push()
                self.assertEqual(code, 0, err)
                self.assertEqual(self.fake.sleeps, [1])
                self.assert_stored_once(port, f"sess-{status}", 3)

    def test_backoff_counts_toward_the_run_limit(self):
        for number in range(3):
            self.make_session(f"sess-000{number}", 2, started_at=NOW - 60 + number)
        failing = http_answer(500, {"error": {"code": "internal_error", "message": "failed",
                                              "request_id": "r"}})
        self.proxied(lambda seen, _n: ("answer", failing) if seen.path == "/events" else "forward")
        with mock.patch.object(push, "RUN_WAIT", 20):
            code, out, err = self.run_push()
        self.assertEqual(code, 1)
        # 1 + 2 + 4 + 8 for the first session, then 1 + 2; 4 more would pass 20.
        self.assertEqual(self.fake.sleeps, [1, 2, 4, 8, 1, 2])
        self.assertIn("this run has waited 18 s, so it stops here", err)
        self.assertIn("Stopped before the other sessions.", out)

    def test_a_503_backoff_starts_again_after_another_answer(self):
        self.make_session("sess-0001", 2, started_at=NOW - 60)
        self.make_session("sess-0002", 2)
        posts = []

        def decide(seen, _length):
            if seen.path == "/events":
                posts.append(seen)
                if len(posts) in (1, 2, 3, 5):
                    return unavailable()
            return "forward"

        self.proxied(decide)
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(self.fake.sleeps, [1, 2, 4, 1])

    def test_a_cut_tls_connection_is_a_reset(self):
        for exc in (urllib.error.URLError(ssl.SSLEOFError(8, "EOF occurred in violation of protocol")),
                    ssl.SSLZeroReturnError(6, "TLS/SSL connection has been closed")):
            with self.subTest(exc=type(exc).__name__):
                network = push._classify(exc, frozenset())
                self.assertEqual((network.reset, network.retry), (True, True))
        refused = push._classify(urllib.error.URLError(ssl.SSLCertVerificationError(1, "bad cert")),
                                 frozenset())
        self.assertEqual((refused.reset, refused.retry), (False, False))

    def test_retry_after_reads_seconds_dates_and_the_envelope(self):
        headers = Message()
        headers["Retry-After"] = "12"
        self.assertEqual(push.retry_after(headers, None, NOW), 12)
        headers = Message()
        headers["Retry-After"] = formatdate(NOW + 30, usegmt=True)
        self.assertEqual(push.retry_after(headers, None, NOW), 30)
        self.assertEqual(push.retry_after(Message(), {"error": {"retry_after": 9}}, NOW), 9)
        self.assertIsNone(push.retry_after(Message(), {"error": {"retry_after": "9"}}, NOW))
        headers = Message()
        headers["Retry-After"] = "soon"
        self.assertIsNone(push.retry_after(headers, None, NOW))


# ---------------------------------------------------------------------------
# What the collector answers
# ---------------------------------------------------------------------------


class TestConfirmation(PushCase):
    def test_a_count_mismatch_never_marks_the_session_uploaded(self):
        self.make_session("sess-0001", 10)
        proxy, port, _storage = self.proxied(forward)
        # A line without seq for the same session, as live streaming sends.
        collector_request(port, "POST", "/sessions", json.dumps(
            {"session_id": "sess-0001", "started_at": NOW}).encode())
        collector_request(port, "POST", "/events", json.dumps(
            {"event_type": "tool_call", "timestamp": NOW, "event_id": "streamed",
             "session_id": "sess-0001", "data": {}}).encode() + b"\n", "application/x-ndjson")
        for _run in range(2):
            code, out, _err = self.run_push()
            self.assertEqual(code, 1)
            self.assertIn("sess-0001  not uploaded: the collector has 11 events up to seq 10, "
                          "and this machine has 10 up to seq 10", out)
            entry = self.entry(proxy.url, "sess-0001")
            self.assertEqual((entry["status"], entry["error"], entry["confirmed_seq"]),
                             ("sending", "count_mismatch", 0))

    def test_lines_streamed_before_the_first_push_settle_by_exact_count(self):
        self.make_session("sess-0001", 3)
        proxy, port, _storage = self.proxied(forward)
        stream_lines(port, "sess-0001", 2)
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        # The requests a new session costs, with no GET before the batch:
        # the counts read first showed the collector reports them.
        self.assertEqual([(seen.method, seen.path) for seen in proxy.seen], [
            ("GET", "/sessions/sess-0001"), ("POST", "/sessions"), ("POST", "/events"),
            ("POST", "/sessions"), ("GET", "/sessions/sess-0001")])
        self.assertIn("sess-0001  settled by exact count: 3 events confirmed (3 sent in this run), "
                      "next to the 2 events without seq the hooks streamed\n", out)
        self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded, 1 settled by exact count.\n", out)
        self.assertEqual([seen for seen in proxy.session_posts() if b"local_chain_ok" in seen.body], [])
        entry = self.entry(proxy.url, "sess-0001")
        # The fields of any uploaded entry, and the three that say how.
        self.assertEqual({name: value for name, value in entry.items() if name not in ("meta_sha256", "updated_at")}, {
            "confirmed_seq": 3, "confirmed_count": 3, "confirmed_bytes": self.events_path("sess-0001").stat().st_size,
            "status": "uploaded", "tier": "metadata", "sanitizer_version": "1",
            "streamed_count": 2, "streamed_exact": 2, "settled": "exact_count"})
        self.assertRegex(entry["meta_sha256"], "^[0-9a-f]{64}$")
        # Unchanged, it is up to date, in a run and in a dry run.
        proxy.seen.clear()
        code, out, _err = self.run_push()
        self.assertEqual((code, proxy.seen), (0, []))
        self.assertIn("Done: 0 uploaded, 1 up to date, 0 not uploaded.\n", out)
        code, out, _err = self.run_push("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("Up to date: 1 session.\n", out)
        # New lines here settle it again, with the requests any confirmed
        # session's new lines cost.
        self.add_events("sess-0001", 2, start=100)
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual([(seen.method, seen.path) for seen in proxy.seen], [
            ("POST", "/sessions"), ("GET", "/sessions/sess-0001"), ("POST", "/events"),
            ("POST", "/sessions"), ("GET", "/sessions/sess-0001")])
        self.assertEqual([seen.seqs() for seen in proxy.events_posts()], [[4, 5]])
        self.assertIn("sess-0001  settled by exact count: 5 events confirmed (2 sent in this run), "
                      "next to the 2 events without seq the hooks streamed\n", out)
        self.assertEqual([seen for seen in proxy.session_posts() if b"local_chain_ok" in seen.body], [])

    def test_lines_without_seq_at_another_tier_settle_nothing(self):
        for tier in ("content", None):
            with self.subTest(tier=tier):
                self.fresh_store()
                self.make_session("sess-0001", 3)
                proxy, port, _storage = self.proxied(forward)
                stream_lines(port, "sess-0001", 2, tier=tier)
                for _run in range(2):
                    code, out, _err = self.run_push()
                    self.assertEqual(code, 1)
                    self.assertIn("sess-0001  not uploaded: the collector has 5 events up to seq 3, "
                                  "and this machine has 3 up to seq 3\n", out)
                    entry = self.entry(proxy.url, "sess-0001")
                    self.assertEqual((entry["status"], entry["streamed_count"]), ("sending", 2))
                    self.assertNotIn("streamed_exact", entry)

    def test_counts_read_first_with_lines_with_a_seq_settle_nothing(self):
        # With the ledger gone, push reads the counts first. Lines with a seq
        # are there, and a streamed line can hide next to them, so the events
        # beyond max_seq are no exact count.
        self.make_session("sess-0001", 2)
        proxy, port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        stream_lines(port, "sess-0001", 1)
        self.ledger_file.unlink()
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-0001  not uploaded: the collector has 3 events up to seq 2, "
                      "and this machine has 2 up to seq 2\n", out)
        self.assertNotIn("streamed_exact", self.entry(proxy.url, "sess-0001"))

    def test_the_tier_a_failed_run_posted_counts_nothing_exactly(self):
        # The failed run posted the session with upload_tier "metadata": that
        # tier is push's, not the hooks', so lines streamed since, with no
        # tier of their own, are not counted exactly.
        self.make_session("sess-0001", 2)
        refused = http_answer(400, {"error": {"code": "invalid_request", "message": "no", "request_id": "r"}})
        failing = [True]
        _proxy, port, _storage = self.proxied(
            lambda seen, _n: ("answer", refused) if failing[0] and seen.path == "/events" else "forward")
        self.assertEqual(self.run_push()[0], 1)
        self.assertEqual(stored_meta(port, "sess-0001")["upload_tier"], "metadata")
        failing[0] = False
        stream_lines(port, "sess-0001", 1, tier=None)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-0001  not uploaded: the collector has 3 events up to seq 2, "
                      "and this machine has 2 up to seq 2\n", out)

    def test_lines_streamed_after_push_posted_a_session_are_not_counted_exactly(self):
        # The counts read first find the session with no event, so push posts
        # its metadata: a line streamed after that is in a session push posted.
        self.make_session("sess-0001", 0)
        proxy, port, _storage = self.proxied(forward)
        stream_lines(port, "sess-0001", 0)
        real = push.Uploader.post_session

        def post_session(uploader, body):
            real(uploader, body)
            stream_lines(port, "sess-0001", 1, tier=None)

        with mock.patch.object(push.Uploader, "post_session", post_session):
            code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIn("sess-0001  streamed, not confirmable: the collector has 1 event without seq", out)
        self.assertNotIn("streamed_exact", self.entry(proxy.url, "sess-0001"))

    def stop_after_the_first_post(self):
        """Return a decide that resets every request after the first POST /sessions, and its switch."""
        state = {"failing": True, "posted": False}

        def decide(seen, _length):
            if state["failing"] and state["posted"]:
                return "reset_early"
            if state["failing"] and (seen.method, seen.path) == ("POST", "/sessions"):
                state["posted"] = True
            return "forward"
        return decide, state

    def test_a_run_that_stops_after_it_posted_leaves_an_entry_so_nothing_settles(self):
        # The run posts the session with upload_tier "metadata", then stops:
        # the collector is gone, or Ctrl-C. Lines a hook without
        # --metadata-only streams since land in that session, so none is
        # counted exactly.
        for stop, lines in (("network", 1), ("network", 0), ("ctrl_c", 1)):
            with self.subTest(stop=stop, lines=lines):
                self.fresh_store()
                self.make_session("sess-0001", lines)
                decide, state = self.stop_after_the_first_post()
                state["failing"] = stop == "network"
                proxy, port, _storage = self.proxied(decide)
                if stop == "ctrl_c":
                    with mock.patch.object(push.Uploader, "post_events", side_effect=KeyboardInterrupt):
                        self.assertEqual(self.run_push()[0], push.EXIT_INTERRUPTED)
                else:
                    self.assertEqual(self.run_push()[0], 1)
                    self.assertTrue(state["posted"])
                state["failing"] = False
                self.assertEqual(stored_meta(port, "sess-0001")["upload_tier"], "metadata")
                entry = self.entry(proxy.url, "sess-0001")
                self.assertEqual((entry["status"], entry["confirmed_count"], entry.get("error")),
                                 ("sending", 0, None))
                stream_lines(port, "sess-0001", 1, tier=None)
                if not lines:
                    self.add_events("sess-0001", 1)
                for _run in range(2):
                    code, out, _err = self.run_push()
                    self.assertEqual(code, 1)
                    self.assertIn("sess-0001  not uploaded: the collector has 2 events up to seq 1, "
                                  "and this machine has 1 up to seq 1\n", out)

    @unittest.skipUnless(hasattr(signal, "SIGKILL"), "needs SIGKILL")
    def test_a_push_killed_after_it_posted_leaves_the_entry_it_wrote_before(self):
        # Nothing of the killed process runs after the post, so only what it
        # wrote before shows: a sending entry, and nothing settles. The
        # second session of a run gets it with the first one's write.
        for first in (False, True):
            with self.subTest(after_another_session=first):
                self.fresh_store()
                if first:
                    self.make_session("sess-0000", 1, started_at=NOW - 60)
                self.make_session("sess-0001", 1)
                child: list = []
                # Oldest first, one batch each: sess-0001's is the last.
                batches = [2 if first else 1]

                def decide(seen, _length):
                    if (seen.method, seen.path) == ("POST", "/events"):
                        batches[0] -= 1
                    if (seen.method, seen.path) == ("POST", "/events") and not batches[0] \
                            and child[0].poll() is None:
                        os.kill(child[0].pid, signal.SIGKILL)
                        child[0].wait(timeout=30)
                        return "reset_early"
                    return "forward"

                proxy, port, _storage = self.proxied(decide)
                src = str(Path(push.__file__).resolve().parent.parent)
                code = (f"import sys; sys.path.insert(0, {src!r}); sys.argv = ['agent-strace'] + sys.argv[1:]; "
                        "from agent_trace.entry import main; main()")
                child.append(subprocess.Popen(
                    [sys.executable, "-I", "-c", code, "--trace-dir", str(self.traces), "push"],
                    env=without_telemetry({"PATH": os.environ.get("PATH", ""), "HOME": str(self.home),
                                           "TMPDIR": str(self.root)}),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                self.assertEqual(child[0].wait(timeout=120), -signal.SIGKILL)
                # Before the first batch of a run, a GET checks the counts.
                before = [("GET", "/sessions/sess-0000"), ("POST", "/sessions"), ("GET", "/sessions/sess-0000"),
                          ("POST", "/events"), ("POST", "/sessions"), ("GET", "/sessions/sess-0000")]
                check = [] if first else [("GET", "/sessions/sess-0001")]
                self.assertEqual([(seen.method, seen.path) for seen in proxy.seen], [
                    *(before if first else []),
                    ("GET", "/sessions/sess-0001"), ("POST", "/sessions"), *check, ("POST", "/events")])
                entry = self.entry(proxy.url, "sess-0001")
                self.assertEqual({name: entry.get(name) for name in (
                    "status", "confirmed_seq", "confirmed_count", "error", "streamed_count")},
                    {"status": "sending", "confirmed_seq": 0, "confirmed_count": 0, "error": None,
                     "streamed_count": None})
                if first:
                    self.assertEqual(self.entry(proxy.url, "sess-0000")["status"], "uploaded")
                stream_lines(port, "sess-0001", 1, tier=None)
                code, out, _err = self.run_push()
                self.assertEqual(code, 1)
                self.assertIn("sess-0001  not uploaded: the collector has 2 events up to seq 1, "
                              "and this machine has 1 up to seq 1\n", out)

    def test_a_run_that_stops_before_it_posts_writes_no_ledger(self):
        self.make_session("sess-0001", 1)
        self.proxied(lambda _seen, _length: "reset_early")
        self.assertEqual(self.run_push()[0], 1)
        self.assertFalse(self.ledger_file.exists())

    def test_a_first_push_has_each_entry_on_disk_before_its_post_and_writes_once_a_session(self):
        for number in range(3):
            self.make_session(f"sess-000{number}", 2, started_at=NOW - 30 + number)
        on_disk = []
        proxy, _port, _storage = self.proxied(forward)
        request = push.Client.request

        def reading(client, method, path, **kwargs):
            if (method, path) == ("POST", "/sessions"):
                session_id = json.loads(kwargs["body"])["session_id"]
                ledger = json.loads(self.ledger_file.read_text(encoding="utf-8"))
                entry = ledger["endpoints"][proxy.url]["sessions"][session_id]
                on_disk.append((session_id, entry["status"], entry["confirmed_count"]))
            return request(client, method, path, **kwargs)

        with mock.patch.object(push.Client, "request", reading), \
                mock.patch.object(push, "write_ledger", wraps=push.write_ledger) as writes:
            code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        # Each session's two bodies, before and after its batch.
        self.assertEqual(on_disk, [(f"sess-000{number}", "sending", 0) for number in range(3) for _ in range(2)])
        # The first session's entry before its post, then one write after
        # each session, which holds the next one's entry.
        self.assertEqual(writes.call_count, 4)

    def test_an_entry_given_ahead_to_a_session_found_unreadable_is_taken_back(self):
        # Nothing of an unreadable session is sent, so the ledger keeps what
        # it held for it: no entry, or one that counts as none.
        for held in (None, {"status": "bogus"}):
            for last in (False, True):
                with self.subTest(held=held, unreadable_last=last):
                    self.fresh_store()
                    self.make_session("sess-0001", 2, started_at=NOW - 30)
                    self.make_session("sess-0002", 2, started_at=NOW - 20)
                    if not last:
                        self.make_session("sess-0003", 2, started_at=NOW - 10)
                    with self.events_path("sess-0002").open("a") as handle:
                        handle.write("{not json\n")
                    proxy, _port, _storage = self.proxied(forward)
                    if held is not None:
                        self.ledger_file.write_text(json.dumps({"version": 1, "endpoints": {
                            proxy.url: {"sessions": {"sess-0002": held}}}}), encoding="utf-8")
                    code, out, _err = self.run_push()
                    self.assertEqual(code, 1)
                    self.assertIn("sess-0002  not sent: line 3 of events.ndjson is not valid JSON", out)
                    sessions = self.ledger()["endpoints"][proxy.url]["sessions"]
                    self.assertEqual(sessions.get("sess-0002"), held)
                    self.assertEqual({sid: entry["status"] for sid, entry in sessions.items() if sid != "sess-0002"},
                                     {sid: "uploaded" for sid in ("sess-0001", "sess-0003")[:1 if last else 2]})

    def test_a_session_with_an_entry_keeps_it_when_it_comes_after_a_new_one(self):
        # Only a session the ledger has no entry for gets one with the write
        # before it. One with an entry keeps it on disk until its own post, and
        # is sent from where it stood: no read first, only its new line.
        self.make_session("sess-0002", 2, started_at=NOW - 20)
        proxy, _port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        before = self.entry(proxy.url, "sess-0002")
        self.add_events("sess-0002", 1, start=2)
        self.make_session("sess-0001", 1, started_at=NOW - 30)
        proxy.seen.clear()
        on_disk = []
        request = push.Client.request

        def reading(client, method, path, **kwargs):
            if not on_disk and ("sess-0002" in path or b"sess-0002" in (kwargs.get("body") or b"")):
                on_disk.append(self.entry(proxy.url, "sess-0002"))
            return request(client, method, path, **kwargs)

        with mock.patch.object(push.Client, "request", reading):
            code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual(on_disk, [before])
        self.assertEqual([(seen.method, seen.path) for seen in proxy.seen
                          if "sess-0002" in seen.path or b"sess-0002" in seen.body], [
            ("POST", "/sessions"), ("POST", "/events"), ("POST", "/sessions"), ("GET", "/sessions/sess-0002")])
        self.assertIn("sess-0002  uploaded: 3 events confirmed (1 sent in this run)\n", out)

    def test_a_stop_before_the_next_session_posts_leaves_its_entry_and_changes_no_request(self):
        # The entry goes with the write after the session before, so a stop
        # in this session's read first leaves it, with nothing posted. The
        # next run sends what it would send with no entry.
        self.make_session("sess-0001", 1, started_at=NOW - 30)
        self.make_session("sess-0002", 2, started_at=NOW - 20)
        stopping = [True]

        def decide(seen, _length):
            if stopping[0] and (seen.method, seen.path) == ("GET", "/sessions/sess-0002"):
                return "reset_early"
            return "forward"

        proxy, _port, _storage = self.proxied(decide)
        self.assertEqual(self.run_push()[0], 1)
        self.assertNotIn("sess-0002", [json.loads(seen.body)["session_id"] for seen in proxy.seen
                                       if (seen.method, seen.path) == ("POST", "/sessions")])
        entry = self.entry(proxy.url, "sess-0002")
        self.assertEqual({name: entry.get(name) for name in (
            "status", "confirmed_seq", "confirmed_count", "error", "streamed_count")},
            {"status": "sending", "confirmed_seq": 0, "confirmed_count": 0, "error": None, "streamed_count": None})
        stopping[0] = False
        proxy.seen.clear()
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual([(seen.method, seen.path) for seen in proxy.seen], [
            ("GET", "/sessions/sess-0002"), ("POST", "/sessions"), ("GET", "/sessions/sess-0002"),
            ("POST", "/events"), ("POST", "/sessions"), ("GET", "/sessions/sess-0002")])
        self.assertEqual([json.loads(seen.body).get("local_chain_ok") for seen in proxy.seen
                          if (seen.method, seen.path) == ("POST", "/sessions")], [True, True])
        self.assertIn("sess-0002  uploaded: 2 events confirmed (2 sent in this run)\n", out)

    def test_two_sessions_streamed_then_recorded_settle_in_one_run(self):
        # The second gets its entry with the first one's write, and settles
        # from the ledger as it was: no entry.
        self.make_session("sess-0001", 1, started_at=NOW - 30)
        self.make_session("sess-0002", 1, started_at=NOW - 20)
        proxy, port, _storage = self.proxied(forward)
        stream_lines(port, "sess-0001", 2)
        stream_lines(port, "sess-0002", 2)
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        for session_id in ("sess-0001", "sess-0002"):
            self.assertIn(f"{session_id}  settled by exact count: 1 event confirmed (1 sent in this run), "
                          "next to the 2 events without seq the hooks streamed\n", out)
            self.assertEqual([(seen.method, seen.path) for seen in proxy.seen
                              if session_id in seen.path or session_id.encode() in seen.body], [
                ("GET", f"/sessions/{session_id}"), ("POST", "/sessions"), ("POST", "/events"),
                ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
        self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded, 2 settled by exact count.\n", out)

    def test_after_a_stop_the_next_run_reads_and_claims_as_with_no_entry(self):
        # The entry written before the post holds no streamed_count of its
        # own: the next run reads the counts first, as after no entry, and
        # claims a passed chain exactly when they show nothing of the session.
        for case in ("nothing streamed", "streamed, then lost", "streamed"):
            with self.subTest(case=case):
                self.fresh_store()
                self.make_session("sess-0001", 2)
                proxy, port, storage = self.proxied(forward)
                if case != "nothing streamed":
                    stream_lines(port, "sess-0001", 1)
                # Ctrl-C once the session is posted, before its batch.
                with mock.patch.object(push.Uploader, "post_events", side_effect=KeyboardInterrupt):
                    self.assertEqual(self.run_push()[0], push.EXIT_INTERRUPTED)
                self.assertNotIn("streamed_count", self.entry(proxy.url, "sess-0001"))
                if case == "streamed, then lost":
                    shutil.rmtree(storage / "sess-0001")
                proxy.seen.clear()
                code, out, _err = self.run_push()
                # A first read that finds no such session leaves the check
                # before the first batch to the batch.
                check = [("GET", "/sessions/sess-0001")] if case == "streamed, then lost" else []
                self.assertEqual([(seen.method, seen.path) for seen in proxy.seen], [
                    ("GET", "/sessions/sess-0001"), ("POST", "/sessions"), *check, ("POST", "/events"),
                    ("POST", "/sessions"), ("GET", "/sessions/sess-0001")])
                chains = [json.loads(seen.body).get("local_chain_ok") for seen in proxy.seen
                          if (seen.method, seen.path) == ("POST", "/sessions")]
                if case == "streamed":
                    self.assertEqual((code, chains), (1, [None, None]))
                    self.assertIn("sess-0001  not uploaded: the collector has 3 events up to seq 2", out)
                else:
                    self.assertEqual((code, chains), (0, [True, True]))
                    self.assertIn("sess-0001  uploaded: 2 events confirmed (2 sent in this run)\n", out)

    def test_a_stopped_post_of_a_session_found_streamed_counts_nothing_exactly_after(self):
        # The entry says no push posted the session, so push writes the
        # sending entry before it posts here too.
        self.make_session("sess-0001", 0)
        decide, state = self.stop_after_the_first_post()
        state["failing"] = False
        proxy, port, storage = self.proxied(decide)
        stream_lines(port, "sess-0001", 2)
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["streamed_exact"], 2)
        # The collector lost the session, and the metadata here changed, so
        # push posts its own, with upload_tier "metadata", and stops.
        shutil.rmtree(storage / "sess-0001")
        meta_path = self.traces / "sess-0001" / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["ended_at"] = NOW + 500
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        state["failing"] = True
        self.assertEqual(self.run_push()[0], 1)
        state["failing"] = False
        self.assertTrue(state["posted"])
        entry = self.entry(proxy.url, "sess-0001")
        self.assertEqual((entry["status"], entry.get("streamed_exact"), entry["streamed_count"]), ("sending", None, 2))
        # A hook without --metadata-only streams into the session push created.
        stream_lines(port, "sess-0001", 3, tier=None)
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIn("sess-0001  streamed, not confirmable: the collector has 3 events without seq", out)
        self.assertNotIn("streamed_exact", self.entry(proxy.url, "sess-0001"))
        self.add_events("sess-0001", 1)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-0001  not uploaded: the collector has 4 events up to seq 1, "
                      "and this machine has 1 up to seq 1\n", out)

    def test_a_settle_with_new_rules_says_which_rules_the_earlier_lines_went_with(self):
        self.make_session("sess-0001", 1)
        proxy, port, _storage = self.proxied(forward)
        stream_lines(port, "sess-0001", 2)
        self.assertEqual(self.run_push()[0], 0)
        self.add_events("sess-0001", 1, start=10)
        with mock.patch.object(push, "METADATA_RULES_VERSION", "2"):
            code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIn("sess-0001  settled by exact count: 2 events confirmed (1 sent in this run), "
                      "next to the 2 events without seq the hooks streamed\n", out)
        entry = self.entry(proxy.url, "sess-0001")
        self.assertEqual((entry["settled"], entry["sanitizer_version"], entry["earlier_rules"]),
                         ("exact_count", "2", [{"sanitizer_version": "1", "up_to_seq": 1}]))

    def test_a_lower_max_seq_next_to_an_exact_count_settles_nothing(self):
        self.make_session("sess-0001", 3)
        reads = []

        def decide(seen, _length):
            if seen.method == "GET":
                reads.append(seen)
                if len(reads) == 2:
                    return ("rewrite", lambda r: rewrite_json(r, lambda d: {**d, "max_seq": 2}))
            return "forward"

        _proxy, port, _storage = self.proxied(decide)
        stream_lines(port, "sess-0001", 2)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-0001  not uploaded: the collector has 5 events up to seq 2, and this machine has 3 "
                      "up to seq 3; the next run sends the whole session again\n", out)

    def test_a_settled_session_with_no_lines_left_here_counts_nothing_exactly(self):
        # push posted the session when it settled it, so from then on a
        # receiver that sets the fields an update sends has push's upload_tier.
        self.make_session("sess-0001", 2)
        proxy, port, storage = self.proxied(forward)
        stream_lines(port, "sess-0001", 1)
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["settled"], "exact_count")
        # The collector lost the session and the hooks streamed it again, and
        # the local file lost its lines.
        shutil.rmtree(storage / "sess-0001")
        stream_lines(port, "sess-0001", 2)
        self.events_path("sess-0001").write_bytes(b"")
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIn("sess-0001  streamed, not confirmable: the collector has 2 events without seq", out)
        entry = self.entry(proxy.url, "sess-0001")
        self.assertEqual(entry["streamed_count"], 2)
        self.assertNotIn("streamed_exact", entry)

    def test_a_settled_session_is_not_a_403_to_every_session(self):
        self.make_session("sess-0001", 2, started_at=NOW - 60)
        self.make_session("sess-0002", 2)
        refused = http_answer(403, {"error": {"code": "forbidden", "message": "no", "request_id": "r"}})
        _proxy, port, _storage = self.proxied(
            lambda seen, _n: ("answer", refused) if seen.path == "/sessions/sess-0002" else "forward")
        stream_lines(port, "sess-0001", 1)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-0001  settled by exact count: 2 events confirmed", out)
        self.assertIn("sess-0002  not uploaded: the collector refused this session for this key", out)
        self.assertIn("Done: 0 uploaded, 0 up to date, 1 not uploaded, 1 settled by exact count.\n", out)
        self.assertNotIn(push._REFUSED_EVERY_SESSION, out)

    def test_a_wrong_max_seq_is_a_mismatch(self):
        self.make_session("sess-0001", 4)

        def decide(seen, _length):
            if seen.method == "GET" and seen.number > 2:
                return ("rewrite", lambda r: rewrite_json(r, lambda d: {**d, "max_seq": 3}))
            return "forward"

        proxy, _port, _storage = self.proxied(decide)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("has 4 events up to seq 3", out)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["status"], "sending")

    def test_a_collector_without_counts_gets_no_events(self):
        self.make_session("sess-0001", 4)

        def strip(document):
            return {k: v for k, v in document.items() if k not in ("event_count", "max_seq")}

        def decide(seen, _length):
            return ("rewrite", lambda r: rewrite_json(r, strip)) if seen.method == "GET" else "forward"

        proxy, port, _storage = self.proxied(decide)
        code, _out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("does not report event_count and max_seq", err)
        self.assertEqual(proxy.events_posts(), [])
        self.assertEqual(stored_meta(port, "sess-0001")["event_count"], 0)

    def test_a_refused_line_stops_its_session(self):
        self.make_session("sess-0001", 4)
        refused = http_answer(202, {"accepted": 3, "errors": 1,
                                    "refused": [{"line": 2, "seq": 2, "code": "invalid_timestamp"}]})
        proxy, _port, _storage = self.proxied(
            lambda seen, _n: ("answer", refused) if seen.path == "/events" else "forward")
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("not uploaded: the collector refused seq 2 (invalid_timestamp)", out)
        self.assertEqual(len(proxy.events_posts()), 1)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["error"], "refused")

    def test_internal_error_lines_are_sent_again_alone(self):
        self.make_session("sess-0001", 6)

        def claim_two_failed(response):
            return rewrite_json(response, lambda d: {
                "accepted": 4, "errors": 2,
                "refused": [{"line": 2, "seq": 2, "code": "internal_error"},
                            {"line": 5, "seq": 5, "code": "internal_error"}],
            })

        posts = []

        def decide(seen, _length):
            if seen.path == "/events":
                posts.append(seen)
                if len(posts) == 1:
                    return ("rewrite", claim_two_failed)
            return "forward"

        proxy, port, _storage = self.proxied(decide)
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual([seen.seqs() for seen in proxy.events_posts()], [[1, 2, 3, 4, 5, 6], [2, 5]])
        self.assertEqual(self.fake.sleeps, [1])
        self.assert_stored_once(port, "sess-0001", 6)

    def test_lines_that_keep_failing_with_internal_error_fail_their_session(self):
        self.make_session("sess-0001", 1, started_at=NOW - 60)
        self.make_session("sess-0002", 2)

        def failing(response):
            return rewrite_json(response, lambda d: {
                "accepted": 0, "errors": 1, "refused": [{"line": 1, "seq": 1, "code": "internal_error"}]})

        posts = []

        def decide(seen, _length):
            # sess-0001 is older, so it goes first: its tries are the first posts.
            # Without the limit, the try after them would be stored and confirmed.
            if seen.path == "/events" and len(posts) < push.MAX_ATTEMPTS:
                posts.append(seen)
                return ("rewrite", failing)
            return "forward"

        proxy, _port, _storage = self.proxied(decide)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertEqual(len(posts), push.MAX_ATTEMPTS)
        self.assertEqual(self.fake.sleeps, [1, 2, 4, 8])
        self.assertIn("sess-0001  not uploaded: the collector failed to store 1 line 5 times", out)
        self.assertIn("sess-0002  uploaded", out)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["error"], "internal_error")

    def test_a_refusal_without_a_list_stops_its_session(self):
        self.make_session("sess-0001", 4)
        older = http_answer(202, {"accepted": 3, "errors": 1})
        self.proxied(lambda seen, _n: ("answer", older) if seen.path == "/events" else "forward")
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("refused 1 of 4 lines without saying which", out)

    def test_an_answer_that_does_not_count_the_batch_stops_its_session(self):
        self.make_session("sess-0001", 4)
        short = http_answer(200, {"accepted": 3, "errors": 0})
        self.proxied(lambda seen, _n: ("answer", short) if seen.path == "/events" else "forward")
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("does not count them", out)

    def test_a_redirect_is_not_followed(self):
        self.make_session("sess-0001", 2)
        elsewhere = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(elsewhere.close)
        moved = (f"HTTP/1.1 307 Temporary Redirect\r\n"
                 f"Location: http://127.0.0.1:{elsewhere.getsockname()[1]}/sessions\r\n"
                 "Content-Length: 0\r\nConnection: close\r\n\r\n").encode()
        proxy, _port, _storage = self.proxied(lambda seen, _n: ("answer", moved))
        code, _out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("redirects are not followed", err)
        self.assertEqual(len(proxy.seen), 1)
        # Nothing connected to the redirect target, so the key never went there.
        elsewhere.setblocking(False)
        with self.assertRaises(BlockingIOError):
            elsewhere.accept()

    def test_a_collector_that_lost_lines_gets_the_whole_session_again(self):
        self.make_session("sess-0001", 10)
        proxy, _port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        ledger = self.ledger()
        ledger["endpoints"][proxy.url]["sessions"]["sess-0001"]["earlier_rules"] = [
            {"sanitizer_version": "0", "up_to_seq": 4}]
        self.ledger_file.write_text(json.dumps(ledger))
        # The same endpoint now has a collector without the session.
        proxy.upstream, _storage = self.collector()
        self.add_events("sess-0001", 2, start=100)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("not uploaded: the collector has 2 events up to seq 12, and this machine has 12 "
                      "up to seq 12; the next run sends the whole session again", out)
        entry = self.entry(proxy.url, "sess-0001")
        self.assertEqual((entry["status"], entry["confirmed_seq"], entry["confirmed_bytes"]),
                         ("sending", 0, 0))
        # All of it goes again with these rules, so no earlier rules are left.
        self.assertNotIn("earlier_rules", entry)
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIn("12 events confirmed (12 sent in this run)", out)
        self.assert_stored_once(proxy.upstream, "sess-0001", 12)

    def test_a_lower_max_seq_with_the_same_count_resets_the_entry(self):
        self.make_session("sess-0001", 4)
        lowered = []

        def decide(seen, _length):
            # The final read of the second run: as many events, but up to a lower seq.
            if seen.method == "GET" and lowered:
                return ("rewrite", lambda r: rewrite_json(
                    r, lambda d: {**d, "max_seq": d["max_seq"] - 1} if "max_seq" in d else d))
            return "forward"

        proxy, _port, _storage = self.proxied(decide)
        self.assertEqual(self.run_push()[0], 0)
        self.add_events("sess-0001", 2, start=100)
        lowered.append(True)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("not uploaded: the collector has 6 events up to seq 5, and this machine has 6 "
                      "up to seq 6; the next run sends the whole session again", out)
        entry = self.entry(proxy.url, "sess-0001")
        self.assertEqual((entry["status"], entry["confirmed_seq"], entry["confirmed_bytes"]), ("sending", 0, 0))

    def test_a_shortened_local_file_is_never_marked_uploaded(self):
        self.make_session("sess-0001", 10)
        proxy, _port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        path = self.events_path("sess-0001")
        path.write_text("".join(line + "\n" for line in path.read_text().splitlines()[:5]))
        for _run in range(2):
            code, out, _err = self.run_push()
            self.assertEqual(code, 1)
            self.assertIn("not uploaded: the collector has 10 events up to seq 10, and this machine "
                          "has 5 up to seq 5\n", out)
            entry = self.entry(proxy.url, "sess-0001")
            self.assertEqual((entry["status"], entry["confirmed_seq"]), ("sending", 10))

    def test_the_counts_check_runs_once_a_run(self):
        self.make_session("sess-0001", 2, started_at=NOW - 60)
        self.make_session("sess-0002", 2)
        proxy, _port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        # Each new session starts with a GET, and the first one sent also has
        # the counts check before its first batch; the second has none.
        self.assertEqual([seen.path for seen in proxy.seen if seen.method == "GET"],
                         ["/sessions/sess-0001", "/sessions/sess-0001", "/sessions/sess-0001",
                          "/sessions/sess-0002", "/sessions/sess-0002"])

    def test_a_batch_answer_that_is_not_json_stops_its_session(self):
        self.make_session("sess-0001", 2)
        not_json = (b"HTTP/1.1 202 Accepted\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n"
                    b"Connection: close\r\n\r\nok")
        proxy, _port, _storage = self.proxied(
            lambda seen, _n: ("answer", not_json) if seen.path == "/events" else "forward")
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("the collector's answer to a batch is not a JSON object", out)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["error"], "unexpected_answer")


# ---------------------------------------------------------------------------
# The metadata tier
# ---------------------------------------------------------------------------


class TestMetadataTier(PushCase):
    def content_session(self):
        meta = SessionMeta(
            session_id="sess-content-1", started_at=NOW, agent_name="claude-code",
            command=f"claude --prompt {MARKER}", team=f"team-{MARKER}", workspace_id="ws-secret-1",
            tickets=[{"id": f"T-{MARKER}", "source": "jira"}], tenant_id="",
            attribution={"working_dir": self.project, "os_user": f"user-{MARKER}",
                         "git_author_email": f"{MARKER}@example.com", "agent_provider": "claude-code",
                         "agent_version": "2.1.0", "pid": 42, "process_ancestry": [f"{MARKER}-shell"]},
        )
        meta._unknown_fields = {"future_field": f"note {MARKER}"}
        self.store.create_session(meta)
        lines = [
            {"event_type": "user_prompt", "timestamp": NOW, "event_id": "e1",
             "session_id": meta.session_id, "data": {"prompt": f"fix {MARKER}"}},
            {"event_type": "tool_call", "timestamp": NOW + 1, "event_id": "e2", "parent_id": "e1",
             "session_id": meta.session_id, "duration_ms": 12.5,
             "data": {"tool_name": "Read", "tool_use_id": "tu-1", "file_path": f"/home/{MARKER}/a.py",
                      "input": {"path": MARKER}, "args": [MARKER]},
             "prev_hash": "0" * 64, "extra_field": MARKER},
            {"event_type": "tool_result", "timestamp": NOW + 2, "event_id": "e3", "parent_id": "e2",
             "session_id": meta.session_id,
             "data": {"tool_name": "Read", "output": MARKER, "output_sha256": "a" * 64,
                      "read": {"path": f"/home/{MARKER}/a.py", "sha256": "b" * 64, "bytes": 120,
                               "start_line": 1, "end_line": 9}}},
            {"event_type": "session_start", "timestamp": NOW + 3, "event_id": "e4",
             "session_id": meta.session_id,
             "data": {"hook_config": [{"path": f"packages/{MARKER}/.claude/settings.json",
                                       "digest": "c" * 32, "agent_strace": True}]}},
        ]
        self.events_path(meta.session_id).write_text(
            "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        return meta

    def test_no_content_or_identity_leaves(self):
        self.content_session()
        proxy, port, storage = self.proxied(forward)
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        wire = b"".join(seen.body for seen in proxy.seen)
        self.assertNotIn(MARKER.encode(), wire)
        self.assertNotIn(b"b" * 64, wire)
        self.assertNotIn(b"a" * 64, wire)
        self.assertNotIn(b"c" * 32, wire)
        self.assertNotIn(b"ws-secret-1", wire)
        for path in storage.rglob("*"):
            if path.is_file():
                self.assertNotIn(MARKER.encode(), path.read_bytes(), path)
        meta = stored_meta(port, "sess-content-1")
        for name in ("command", "team", "workspace_id", "tickets", "future_field"):
            self.assertNotIn(name, meta)
        self.assertEqual(meta["upload_tier"], "metadata")
        self.assertEqual(meta["attribution"]["agent_provider"], "claude-code")
        self.assertEqual(meta["attribution"]["agent_version"], "2.1.0")
        self.assertEqual(meta["attribution"]["os_user"], "[OMITTED]")
        self.assertEqual(meta["attribution"]["working_dir"], "[OMITTED]")
        self.assertEqual(meta["attribution"]["process_ancestry"], [])

    def test_each_line_keeps_structure_and_timing(self):
        self.content_session()
        proxy, port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        sent = [json.loads(line) for line in proxy.events_posts()[0].body.decode().splitlines()]
        self.assertEqual([line["seq"] for line in sent], [1, 2, 3, 4])
        self.assertEqual(sent[3]["data"]["hook_config"],
                         [{"path": "[OMITTED]", "digest": "[OMITTED]", "agent_strace": True}])
        call = sent[1]
        self.assertEqual(call["event_type"], "tool_call")
        self.assertEqual((call["timestamp"], call["event_id"], call["parent_id"], call["duration_ms"]),
                         (NOW + 1, "e2", "e1", 12.5))
        self.assertEqual(call["data"]["tool_name"], "Read")
        self.assertEqual(call["data"]["tool_use_id"], "tu-1")
        self.assertEqual(call["data"]["file_path"], "[OMITTED]")
        self.assertEqual(call["data"]["input"], {"path": "[OMITTED]"})
        self.assertEqual(call["data"]["args"], [])
        self.assertEqual(call["data"]["capture"], "metadata-only")
        self.assertNotIn("prev_hash", call)
        self.assertNotIn("extra_field", call)
        read = sent[2]["data"]["read"]
        self.assertNotIn("sha256", read)
        self.assertEqual((read["bytes"], read["start_line"], read["end_line"], read["path"]),
                         (120, 1, 9, "[OMITTED]"))
        self.assertEqual(sent[2]["data"]["output_sha256"], "[OMITTED]")

    def test_a_hook_config_that_is_not_a_list_is_omitted_too(self):
        for value, sent in (({"path": MARKER}, {"path": "[OMITTED]"}), (MARKER, "[OMITTED]"), ([MARKER], ["[OMITTED]"])):
            with self.subTest(value=value):
                line = push.metadata_tier_event(
                    {"event_type": "session_start", "timestamp": NOW, "data": {"hook_config": value}},
                    1, "sess-0001", "", push.Counter())
                self.assertEqual(json.loads(line)["data"]["hook_config"], sent)

    def test_kept_keys_send_a_label_and_omit_what_is_below_them(self):
        # import records the imported file's path in source; log_decision the agent's reason.
        data = {"source": f"/Users/{MARKER}/.claude/projects/x.jsonl", "reason": f"because {MARKER} said so",
                "stop_reason": "end_turn", "status": "failed", "tool_name": {"k": MARKER},
                "token_usage": {"input_tokens": 3, "note": MARKER}, "model": [MARKER]}
        line = push.metadata_tier_event({"event_type": "session_end", "timestamp": NOW, "data": data},
                                        1, "sess-0001", "", push.Counter())
        sent = json.loads(line)["data"]
        self.assertNotIn(MARKER, line)
        self.assertEqual((sent["source"], sent["reason"]), ("[OMITTED]", "[OMITTED]"))
        self.assertEqual((sent["stop_reason"], sent["status"]), ("end_turn", "failed"))
        self.assertEqual(sent["token_usage"], {"input_tokens": 3, "note": "[OMITTED]"})
        self.assertEqual((sent["tool_name"], sent["model"]), ({"k": "[OMITTED]"}, []))

    def test_a_label_is_short_and_plain(self):
        for value, sent in (("startup", "startup"), ("resume", "resume"), ("no session-start", "no session-start"),
                            ("tool:Bash.v2-x_1", "tool:Bash.v2-x_1"), ("a" * 64, "a" * 64),
                            ("a" * 65, "[OMITTED]"), ("two words", "[OMITTED]"), ("/tmp/x", "[OMITTED]"),
                            ("ok\n", "[OMITTED]"), ("", ""), (7, 7), (None, None), (True, True)):
            for name in sorted(push.LABEL_KEYS):
                with self.subTest(name=name, value=value):
                    line = push.metadata_tier_event(
                        {"event_type": "session_end", "timestamp": NOW, "data": {name: value}},
                        1, "sess-0001", "", push.Counter())
                    self.assertEqual(json.loads(line)["data"][name], sent)
        # A key that is not a label key keeps its string as recorded.
        line = push.metadata_tier_event(
            {"event_type": "tool_call", "timestamp": NOW, "data": {"tool_name": "mcp__github two words"}},
            1, "sess-0001", "", push.Counter())
        self.assertEqual(json.loads(line)["data"]["tool_name"], "mcp__github two words")

    def test_each_label_key_omits_free_text(self):
        # Named here, not read from LABEL_KEYS, so dropping one from the set fails.
        for name in ("source", "reason", "stop_reason", "status"):
            with self.subTest(name=name):
                line = push.metadata_tier_event(
                    {"event_type": "session_end", "timestamp": NOW, "data": {name: f"{MARKER} said so"}},
                    1, "sess-0001", "", push.Counter())
                self.assertEqual(json.loads(line)["data"][name], "[OMITTED]")
        self.assertEqual(push.LABEL_KEYS, {"source", "reason", "stop_reason", "status"})

    def test_a_decision_reason_is_never_sent(self):
        for event_type, sent in (("decision", "[OMITTED]"), ("session_end", "clear")):
            with self.subTest(event_type=event_type):
                line = push.metadata_tier_event(
                    {"event_type": event_type, "timestamp": NOW, "data": {"choice": "x", "reason": "clear"}},
                    1, "sess-0001", "", push.Counter())
                self.assertEqual(json.loads(line)["data"]["reason"], sent)
        # An empty or missing reason has nothing to leave out.
        for data in ({"choice": "x", "reason": ""}, {"choice": "x"}):
            with self.subTest(data=data):
                line = push.metadata_tier_event(
                    {"event_type": "decision", "timestamp": NOW, "data": data}, 1, "sess-0001", "", push.Counter())
                self.assertEqual(json.loads(line)["data"].get("reason"), data.get("reason"))

    def test_what_the_contract_says_a_client_does_not_send_is_not_sent(self):
        for name, meta_extra, line_extra, problem in (
            ("no event_id", {}, {"event_id": None}, "line 1 of events.ndjson has no event_id"),
            ("empty event_id", {}, {"event_id": ""}, "line 1 of events.ndjson has no event_id"),
            ("object event_id", {}, {"event_id": {"x": 1}}, "line 1 of events.ndjson has no event_id"),
            ("control tenant", {"tenant_id": "team\x01a"}, {"event_id": "e1"}, "its tenant_id is not one"),
            ("blank tenant", {"tenant_id": "\u00a0 "}, {"event_id": "e1"}, "its tenant_id is not one"),
            ("long tenant", {"tenant_id": "t" * 257}, {"event_id": "e1"}, "its tenant_id is not one"),
            # As written: the store would strip these, but push sends them as they are.
            ("padded tenant", {"tenant_id": "t" * 256 + " "}, {"event_id": "e1"}, "its tenant_id is not one"),
            ("line break tenant", {"tenant_id": "team\n"}, {"event_id": "e1"}, "its tenant_id is not one"),
        ):
            with self.subTest(name=name):
                sid = "sess-" + name.replace(" ", "-")
                directory = self.traces / sid
                directory.mkdir(parents=True)
                (directory / "meta.json").write_text(json.dumps(
                    {"session_id": sid, "started_at": NOW, **meta_extra}), encoding="utf-8")
                record = {"event_type": "session_start", "timestamp": NOW, "data": {}, **line_extra}
                if record["event_id"] is None:
                    del record["event_id"]
                (directory / "events.ndjson").write_text(json.dumps(record) + "\n", encoding="utf-8")
                with self.assertRaises(push._Unreadable) as caught:
                    push.plan_session(self.store, self.store.load_meta(sid), self.project)
                self.assertIn(problem, str(caught.exception))

    def test_tenant_ids_a_receiver_may_refuse(self):
        # The table of test_collector_contract's test of the same name.
        for value, refusable in (
            ("x" * 256, False), ("x" * 257, True), ("x" * 256 + " ", True),
            ("\U0001f600" * 256, False), ("\U0001f600" * 257, True),
            ("", False), (" team ", False), ("téam", False),
            ("te\x1bam", True), ("te\nam", True), ("\x7f", True), ("\x9f", True),
            ("   ", True), ("\u3000", True), ("\x85", True), ("\u00a0\u00a0", True),
            ("\u2028", True), ("te\u202eam", False),
        ):
            with self.subTest(value=value):
                self.assertIs(push.refusable_tenant_id(value), refusable)
        # Python's str.isspace() also matches U+001C-U+001F, control characters
        # without the White_Space property.
        spaces = {chr(code) for code in range(0x110000) if chr(code).isspace()}
        self.assertEqual(push._WHITE_SPACE, spaces - {chr(code) for code in range(0x1C, 0x20)})

    def test_no_imported_path_or_decision_reason_leaves(self):
        from agent_trace import decorator
        from agent_trace.agent_transcript_import import import_transcript
        from agent_trace.aw_session_import import import_aw_session
        from agent_trace.claude_action_import import import_claude_action
        from agent_trace.jsonl_import import import_jsonl

        # Each importer records the file's path as data.source.
        folder = self.root / "Users" / MARKER / "projects"
        folder.mkdir(parents=True)

        def lines(name, records):
            path = folder / name
            path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            return path

        def at(seconds):
            return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(NOW + seconds)) + ".000Z"

        import_jsonl(lines("claude.jsonl", [
            {"type": "user", "sessionId": "claude-0001", "timestamp": at(0), "uuid": "u1",
             "message": {"role": "user", "content": "hi"}},
            {"type": "assistant", "sessionId": "claude-0001", "timestamp": at(1), "uuid": "u2",
             "message": {"role": "assistant", "model": "claude-x", "content": [{"type": "text", "text": "ok"}],
                         "usage": {"input_tokens": 3, "output_tokens": 1}}},
        ]), store=self.store)
        aw = folder / "aw_session.jsonl"
        shutil.copy(REPO / "tests" / "fixtures" / "aw_session" / "claude_engine.jsonl", aw)
        import_aw_session(aw, self.store)
        action = folder / "execution.json"
        action.write_text(json.dumps([
            {"type": "system", "subtype": "init", "session_id": "action-0001", "cwd": self.project,
             "model": "claude-x", "tools": [], "uuid": "u-init"},
            {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1000, "num_turns": 1,
             "result": "Done", "session_id": "action-0001", "usage": {"input_tokens": 3, "output_tokens": 1}},
        ]), encoding="utf-8")
        import_claude_action(action, self.store)
        import_transcript(lines("events.jsonl", [
            {"type": "session.start", "timestamp": at(0), "data": {
                "sessionId": "c0ffee00-0000-4000-8000-000000000001", "producer": "copilot-agent",
                "copilotVersion": "1.0.107", "selectedModel": "m", "context": {"cwd": self.project}}},
            {"type": "session.usage_record", "timestamp": at(1), "data": {"usage": {
                "inputTokens": 3, "outputTokens": 1, "apiCallId": "a1", "duration": 9, "model": "m"}}},
        ]), self.store, "copilot")
        import_transcript(lines("rollout-2027-01-15T08-00-00-x.jsonl", [
            {"type": "session_meta", "timestamp": at(0), "payload": {
                "id": "019a0000-0000-7000-8000-000000000001", "cwd": self.project, "cli_version": "0.167.0",
                "model_provider": "openai"}},
            {"type": "event_msg", "timestamp": at(1), "payload": {"type": "token_count", "info": {
                "total_token_usage": {"total_tokens": 4},
                "last_token_usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4}}}},
        ]), self.store, "codex")
        # log_decision records the agent's own reason as data.reason.
        decorator.start_session(name="agent", trace_dir=str(self.traces), redact=False)
        decorator.log_decision("use_cache", reason=f"because {MARKER} said so")
        decorator.end_session()

        metas = self.store.list_sessions()
        planted = {meta.session_id: [name for event in self.store.load_events(meta.session_id)
                                     for name, value in event.data.items()
                                     if name in ("source", "reason") and MARKER in json.dumps(value)]
                   for meta in metas}
        self.assertEqual(sorted(planted.values()), [["reason"]] + [["source"]] * 5)
        fallback = login.project_fallback(self.store)
        proxy, port, storage = self.proxied(forward)
        self.save_login(proxy.url, projects={
            login.session_project(meta, fallback): {"upload": True} for meta in metas})
        code, out, err = self.run_push()
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"Done: {len(metas)} uploaded", out)
        wire = b"".join(seen.body for seen in proxy.seen)
        self.assertIn(b'"source":"[OMITTED]"', wire)
        self.assertNotIn(MARKER.encode(), wire)
        self.assertNotIn(str(self.root).encode(), wire)
        for path in storage.rglob("*"):
            if path.is_file():
                self.assertNotIn(MARKER.encode(), path.read_bytes(), path)

    def test_a_session_is_read_one_line_at_a_time(self):
        self.make_session("sess-0001", 3)
        path = self.events_path("sess-0001")
        full = path.stat().st_size
        with path.open("ab") as handle:
            handle.write(b'{"event_type": "tool_call", "timest')  # a line a hook is still writing
        meta = self.store.load_meta("sess-0001")
        calls = []
        real_open = Path.open

        class OneLineAtATime:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()

            def fileno(self):
                return self.handle.fileno()

            def readline(self, limit=-1):
                calls.append(limit)
                return self.handle.readline(limit)

            def read(self, *args):
                raise AssertionError("push read events.ndjson whole")

        def opener(self, *args, **kwargs):
            handle = real_open(self, *args, **kwargs)
            return OneLineAtATime(handle) if self.name == "events.ndjson" else handle

        with mock.patch.object(Path, "open", opener), \
                mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read_bytes")):
            plan = push.plan_session(self.store, meta, self.project)
        self.assertEqual((plan.count, plan.max_seq, plan.size, plan.chain_ok), (3, 3, full, True))
        # Three full lines, then the line still being written, which ends the read.
        self.assertEqual(len(calls), 4)

    def test_a_line_finished_while_push_reads_waits_for_the_next_run(self):
        self.make_session("sess-0001", 4)
        path = self.events_path("sess-0001")
        raw = path.read_bytes()
        cut = raw.rfind(b"\n", 0, len(raw) - 1) + 1
        full, rest = raw[:cut + 20], raw[cut + 20:]
        path.write_bytes(full)  # three lines, then a hook still writing the fourth
        meta = self.store.load_meta("sess-0001")
        real_open = Path.open

        class HookFinishesMidRead:
            def __init__(self, handle):
                self.handle, self.wrote = handle, False

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()

            def fileno(self):
                return self.handle.fileno()

            def readline(self, limit=-1):
                if not self.wrote:
                    # The hook finishes its line after push opened the file.
                    self.wrote = True
                    with real_open(path, "ab") as hook:
                        hook.write(rest)
                return self.handle.readline(limit)

        def opener(self, *args, **kwargs):
            handle = real_open(self, *args, **kwargs)
            return HookFinishesMidRead(handle) if self.name == "events.ndjson" else handle

        with mock.patch.object(Path, "open", opener):
            plan = push.plan_session(self.store, meta, self.project)
        self.assertEqual(path.read_bytes(), raw)
        # Only what was there when push opened the file: the fourth line goes next run.
        self.assertEqual((plan.count, plan.max_seq, plan.size, plan.chain_ok), (3, 3, cut, True))
        later = push.plan_session(self.store, meta, self.project)
        self.assertEqual((later.count, later.max_seq, later.size), (4, 4, len(raw)))

    def test_the_chain_check_sees_the_lines_verify_sees(self):
        from agent_trace.audit import verify_chain_lines

        self.make_session("sess-0001", 3)
        path = self.events_path("sess-0001")
        good = path.read_bytes()
        first, second, third = good.splitlines(keepends=True)
        for name, raw in (("as written", good), ("a blank line", first + b"\n" + second + b" \t\n" + third),
                          ("CRLF", good.replace(b"\n", b"\r\n")), ("a CR inside a line", first + b"{\r}\n" + third),
                          ("a partial last line", good + b'{"event_type"'), ("no LF", first.rstrip(b"\n"))):
            with self.subTest(name=name):
                path.write_bytes(raw)
                full = raw[:raw.rfind(b"\n") + 1]
                # What push did before it read one line at a time.
                expected = verify_chain_lines([line.decode("utf-8", "surrogateescape")
                                               for line in full.splitlines() if line.strip()])
                try:
                    plan = push.plan_session(self.store, self.store.load_meta("sess-0001"), self.project)
                except push._Unreadable:
                    continue
                self.assertEqual(plan.chain_ok, expected.ok)
                self.assertEqual(plan.size, len(full))

    def test_no_nan_leaves_in_a_session_body(self):
        meta = SessionMeta(session_id="sess-0001", started_at=float("nan"), ended_at=float("inf"),
                           total_duration_ms=-1.0, tenant_id="",
                           attribution={"pid": float("nan"), "ppid": 7, "agent_version": "2.1.0"})
        omitted = push.Counter()
        body = push.metadata_tier_meta(meta, omitted)
        json.dumps(body, allow_nan=False)
        self.assertEqual(body, {"session_id": "sess-0001",
                                "attribution": {"pid": None, "ppid": 7, "agent_version": "2.1.0"}})
        self.assertEqual(omitted, push.Counter({"started_at": 1, "ended_at": 1, "total_duration_ms": 1,
                                                "attribution.pid": 1}))

    def test_kept_session_fields_of_another_type_are_left_out(self):
        meta = SessionMeta(session_id="sess-0001", started_at=NOW, tenant_id="", agent_name={"k": MARKER},
                           tool_calls=MARKER, trace_id=[MARKER], ended_at=MARKER, redacted=MARKER)
        body = push.metadata_tier_meta(meta, push.Counter())
        self.assertNotIn(MARKER, json.dumps(body))
        self.assertEqual(body["started_at"], NOW)

    def test_a_text_field_goes_only_as_the_string_meta_json_holds(self):
        # The store loads parent_session_id through str(), so an object there
        # came back as its repr. Each field is checked against meta.json as written.
        number = 7357001
        odd = (("dict", {"k": MARKER}), ("list", [MARKER]), ("number", number), ("bool", True))
        sessions = {}
        for name in sorted(push._TEXT_META):
            for kind, value in odd:
                session_id = f"sess-odd-{len(sessions):02d}"
                self.make_session(session_id, 2)
                path = self.traces / session_id / "meta.json"
                document = json.loads(path.read_text(encoding="utf-8"))
                document[name] = value
                path.write_text(json.dumps(document), encoding="utf-8")
                sessions[session_id] = name
        # The other kept fields, through the same store reads.
        for name in sorted(set(push.KEPT_META_FIELDS) - push._TEXT_META):
            session_id = f"sess-odd-{len(sessions):02d}"
            self.make_session(session_id, 2)
            path = self.traces / session_id / "meta.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            document[name] = {"k": MARKER}
            path.write_text(json.dumps(document), encoding="utf-8")
            sessions[session_id] = name
        proxy, port, storage = self.proxied(forward)
        with no_network():
            code, out, err = self.run_push("--dry-run")
        self.assertEqual(code, 0, err)
        counts = dict(re.findall(r"^  ([a-z_]+) +(\d+)$", out, re.M))
        for name in push._TEXT_META - {"session_id"}:
            self.assertEqual(counts.get(name), "4", name)
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        wire = b"".join(seen.body for seen in proxy.seen)
        self.assertNotIn(MARKER.encode(), wire)
        self.assertNotIn(str(number).encode(), wire)
        for path in storage.rglob("*"):
            if path.is_file():
                self.assertNotIn(MARKER.encode(), path.read_bytes(), path)
        bodies = {}
        for seen in proxy.seen:
            if seen.method == "POST" and seen.path.endswith("/sessions"):
                body = json.loads(seen.body)
                bodies.setdefault(body["session_id"], []).append(body)
        for session_id, name in sessions.items():
            with self.subTest(session=session_id, field=name):
                if name == "session_id":
                    # A session_id that is not this session's ID is no session the store lists.
                    self.assertNotIn(session_id, bodies)
                    continue
                # Each session still goes, without the field.
                self.assertTrue(bodies.get(session_id))
                for body in bodies[session_id]:
                    self.assertNotIn(name, body)
                if name in push._TEXT_META:
                    # The collector fills in started_at of its own; it has no text field of its own.
                    self.assertNotIn(name, stored_meta(port, session_id))
                self.assertEqual(self.entry(proxy.url, session_id)["status"], push.UPLOADED)
        # Each is up to date on the next run, without reading events.ndjson
        # again: the digest in the ledger is of what was sent.
        planned, real_plan = [], push.plan_session
        with no_network(), mock.patch.object(
                push, "plan_session", lambda store, meta, project: planned.append(meta.session_id)
                or real_plan(store, meta, project)):
            code, out, err = self.run_push("--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("Would send 0 sessions, 0 event lines, 0 bytes in all.", out)
        self.assertEqual(planned, [])
        # A line names no tenant the session body would leave out.
        meta = self.store.load_meta("sess-odd-00")
        meta.tenant_id = f"t-{MARKER}"
        plan = push.plan_session(self.store, meta, self.project)
        self.assertNotIn("tenant_id", plan.body)
        self.assertNotIn(MARKER, "".join(line.text for line in plan.lines))

    def test_kept_session_fields_keep_their_own_types(self):
        meta = SessionMeta(session_id="sess-0001", started_at=NOW, ended_at=NOW + 5, tenant_id="t1",
                           agent_name="claude-code", tool_calls=3, llm_requests=2, errors=1, total_tokens=90,
                           total_duration_ms=5000.5, depth=1, trace_id="ab" * 16, redacted=True,
                           conversation_id="conv-1")
        body = push.metadata_tier_meta(meta, push.Counter())
        self.assertEqual({name: body[name] for name in body if name != "session_id"}, {
            "started_at": NOW, "ended_at": NOW + 5, "tenant_id": "t1", "agent_name": "claude-code",
            "tool_calls": 3, "llm_requests": 2, "errors": 1, "total_tokens": 90, "total_duration_ms": 5000.5,
            "depth": 1, "trace_id": "ab" * 16, "redacted": True, "conversation_id": "conv-1"})
        for name, value in (("tool_calls", 2.0), ("depth", True), ("errors", -1), ("redacted", 1),
                            ("tenant_id", 5), ("started_at", "1800000000")):
            with self.subTest(name=name, value=value):
                odd = SessionMeta(**{"session_id": "sess-0001", "tenant_id": "", "started_at": NOW, name: value})
                self.assertNotIn(name, push.metadata_tier_meta(odd, push.Counter()))

    def test_read_keeps_numbers_and_flags_and_omits_the_rest(self):
        line = push.metadata_tier_event(
            {"event_type": "tool_result", "timestamp": NOW, "data": {"read": {
                "summary": [MARKER], "bytes": 5, "start_line": "12", "total_lines": {"x": MARKER},
                "sha256": "d" * 64, "end_line": None}}},
            1, "sess-0001", "", push.Counter())
        self.assertEqual(json.loads(line)["data"]["read"], {
            "summary": [], "bytes": 5, "start_line": "[OMITTED]", "total_lines": {"x": "[OMITTED]"},
            "end_line": None})
        line = push.metadata_tier_event(
            {"event_type": "tool_result", "timestamp": NOW, "data": {"read": {"summary": True}}},
            1, "sess-0001", "", push.Counter())
        self.assertIs(json.loads(line)["data"]["read"]["summary"], True)

    def test_the_notice_and_the_docs_name_every_field_sent_as_recorded(self):
        # What the metadata tier sends as recorded, read from the tier itself:
        # a key added to hooks is in this set, so the notice must name it.
        samples = {"opencode_shell_ref": "0123456789abcdef01234567"}
        self.assertEqual(set(samples), set(hooks._METADATA_SHAPED_KEYS))
        as_recorded = set()
        for name in sorted(hooks._METADATA_KEYS | set(hooks._METADATA_SHAPED_KEYS)):
            value = samples.get(name, "end_turn")
            line = push.metadata_tier_event(
                {"event_type": "tool_call", "timestamp": NOW, "data": {name: value}},
                1, "sess-0001", "", push.Counter())
            if json.loads(line)["data"].get(name) == value:
                as_recorded.add(name)
        # Each of these goes by its own rule: capture is the marker, and each
        # hook_config file keeps only its values that are not text.
        self.assertEqual((hooks._METADATA_KEYS | set(hooks._METADATA_SHAPED_KEYS)) - as_recorded,
                         {hooks.CAPTURE_MODE_KEY, "hook_config"})
        self.assertIn("opencode_shell_ref", as_recorded)
        section = COMMANDS_DOC.read_text(encoding="utf-8").split("### `push`", 1)[1].split("\n### ", 1)[0]
        notice = " ".join(login.CONSENT_NOTICE.split())
        # The list itself, not the words anywhere: "agent provider" is not provider.
        listed = notice.split("these data fields as recorded: ", 1)[1].split(". ", 1)[0]
        head, last = listed.rsplit(" and ", 1)
        self.assertEqual(set(head.split(", ")) | {last}, as_recorded)
        for name in sorted(as_recorded):
            with self.subTest(name=name):
                self.assertIn(f"`{name}`", section)
        for name in push.KEPT_META_FIELDS:
            self.assertIn(f"`{name}`", section)

    def test_kept_attribution_keys_keep_only_strings(self):
        meta = SessionMeta(session_id="sess-0001", started_at=NOW, tenant_id="",
                           attribution={"agent_provider": {"name": MARKER}, "agent_version": [MARKER]})
        body = push.metadata_tier_meta(meta, push.Counter())
        self.assertEqual(body["attribution"], {"agent_provider": {"name": "[OMITTED]"}, "agent_version": []})

    def test_the_session_body_carries_the_contract_fields(self):
        self.make_session("sess-0001", 3)
        proxy, port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        body = json.loads(proxy.session_posts()[0].body)
        self.assertEqual((body["upload_tier"], body["local_chain_ok"]), ("metadata", True))
        self.assertNotIn("research_opt_in", body)
        self.assertTrue(stored_meta(port, "sess-0001")["local_chain_ok"])

    def test_a_broken_local_chain_is_sent_as_local_chain_ok_false(self):
        self.make_session("sess-0001", 3)
        path = self.events_path("sess-0001")
        lines = path.read_text().splitlines()
        tampered = json.loads(lines[1])
        tampered["data"]["command"] = "edited"
        lines[1] = json.dumps(tampered, separators=(",", ":"))
        path.write_text("\n".join(lines) + "\n")
        proxy, port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        self.assertIs(json.loads(proxy.session_posts()[0].body)["local_chain_ok"], False)
        self.assertIs(stored_meta(port, "sess-0001")["local_chain_ok"], False)

    def test_seq_is_the_line_number_and_a_blank_line_keeps_its_number(self):
        self.make_session("sess-0001", 3)
        path = self.events_path("sess-0001")
        lines = path.read_text().splitlines()
        path.write_text(lines[0] + "\n\n" + "\n".join(lines[1:]) + "\n")
        proxy, port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(proxy.events_posts()[0].seqs(), [1, 3, 4])
        meta = stored_meta(port, "sess-0001")
        self.assertEqual((meta["event_count"], meta["max_seq"]), (3, 4))
        self.assertEqual(self.entry(proxy.url, "sess-0001")["status"], "uploaded")

    def test_a_line_still_being_written_waits_for_the_next_run(self):
        self.make_session("sess-0001", 2)
        path = self.events_path("sess-0001")
        full = path.read_bytes()
        last = full.rstrip(b"\n").rsplit(b"\n", 1)[-1]
        path.write_bytes(full[: -len(last) - 1] + last[:20])
        proxy, port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(proxy.events_posts()[0].seqs(), [1])
        # verify ran on the full lines only, so the chain is intact.
        self.assertIs(json.loads(proxy.session_posts()[0].body)["local_chain_ok"], True)
        path.write_bytes(full)
        self.assertEqual(self.run_push()[0], 0)
        self.assert_stored_once(port, "sess-0001", 2)

    def test_an_unreadable_line_keeps_the_session_home(self):
        self.make_session("sess-0001", 2)
        self.make_session("sess-0002", 2)
        with self.events_path("sess-0001").open("a") as handle:
            handle.write("{not json\n")
        proxy, port, _storage = self.proxied(forward)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-0001  not sent: line 3 of events.ndjson is not valid JSON", out)
        self.assertNotIn("sess-0001", [seen.path for seen in proxy.seen])
        self.assertTrue(all(b"sess-0001" not in seen.body and "sess-0001" not in seen.path
                            for seen in proxy.seen))
        self.assert_stored_once(port, "sess-0002", 2)

    def test_lines_the_collector_would_refuse_keep_the_session_home(self):
        meta = SessionMeta(session_id="sess-0001", started_at=NOW, tenant_id="")
        self.store.create_session(meta)
        for problem, line in (
            ("names another session", {"event_type": "tool_call", "timestamp": NOW, "session_id": "other"}),
            ("has no usable timestamp", {"event_type": "tool_call", "timestamp": "today"}),
            ("has an unknown event_type", {"event_type": "nope", "timestamp": NOW}),
        ):
            with self.subTest(problem=problem):
                self.events_path("sess-0001").write_text(json.dumps(line) + "\n")
                with self.assertRaisesRegex(push._Unreadable, f"line 1 of events.ndjson {problem}"):
                    push.plan_session(self.store, meta, self.project)

    def test_a_tenant_id_a_receiver_may_refuse_keeps_the_session_home(self):
        self.make_session("sess-0001", 2)
        self.make_session("sess-0002", 2)
        # As a hand-edited meta.json could have it; the store would not write it.
        meta_path = self.traces / "sess-0001" / "meta.json"
        written = json.loads(meta_path.read_text(encoding="utf-8"))
        meta_path.write_text(json.dumps({**written, "tenant_id": "team\x01a"}), encoding="utf-8")
        proxy, port, _storage = self.proxied(forward)
        for _run in range(2):
            code, out, _err = self.run_push()
            # Named on every run, and never sent.
            self.assertEqual(code, 1)
            self.assertIn("sess-0001  not sent: its tenant_id is not one the collector contract accepts", out)
        self.assertTrue(all(b"sess-0001" not in seen.body and "sess-0001" not in seen.path
                            for seen in proxy.seen))
        self.assert_stored_once(port, "sess-0002", 2)

    def test_a_session_id_outside_the_contract_is_not_sent(self):
        meta = SessionMeta(session_id="sess 0001", started_at=NOW, tenant_id="")
        with self.assertRaisesRegex(push._Unreadable, "not one the collector contract accepts"):
            push.plan_session(self.store, meta, self.project)

    def test_the_tenant_comes_from_the_session(self):
        meta = SessionMeta(session_id="sess-0001", started_at=NOW, tenant_id="acme")
        self.store.create_session(meta)
        self.events_path("sess-0001").write_text(json.dumps(
            {"event_type": "tool_call", "timestamp": NOW, "event_id": "e1"}) + "\n")
        plan = push.plan_session(self.store, meta, self.project)
        self.assertEqual(json.loads(plan.lines[0].text)["tenant_id"], "acme")
        self.assertEqual(plan.body["tenant_id"], "acme")


# ---------------------------------------------------------------------------
# --dry-run
# ---------------------------------------------------------------------------


class TestDryRun(PushCase):
    def test_sends_nothing_and_writes_nothing(self):
        self.content_like()
        self.save_login("http://127.0.0.1:9")
        before = self.local_files()
        with no_network():
            code, out, err = self.run_push("--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run: nothing was sent.", out)
        self.assertIn("Endpoint: http://127.0.0.1:9 (from push.json)", out)
        self.assertIn("Would send 1 session, 3 event lines", out)
        self.assertRegex(out, r"  data\.command\s+3\n")
        self.assertRegex(out, r"  command\s+1\n")
        self.assertRegex(out, r"  attribution\.working_dir\s+1\n")
        self.assertEqual([p.name for p in self.traces.iterdir() if p.name.startswith("push-ledger")], [])
        self.assertEqual(self.local_files(), before)

    def test_a_corrupt_ledger_is_left_as_it_is(self):
        self.content_like()
        self.save_login("http://127.0.0.1:9")
        self.ledger_file.write_text("{not json")
        with no_network():
            code, _out, err = self.run_push("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("cannot be read; a push would start a new one.", err)
        self.assertEqual(self.ledger_file.read_text(), "{not json")

    def content_like(self):
        self.make_session("sess-0001", 3, command="claude --secret")

    def test_selected_metadata_facts_in_exact_preview(self):
        sid = "sess-0001"
        self.make_session(sid)
        self.save_login("http://127.0.0.1:9")
        self.store.append_events(sid, [
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp=NOW, session_id=sid, tenant_id="",
                       data={"tool_name": "shell", "arguments": {"cmd": "go test ./private_case"}}),
            TraceEvent(event_type=EventType.TOOL_RESULT, timestamp=NOW + 1, session_id=sid, tenant_id="",
                       data={"result": "private_output... (truncated)", "output_chars": 12000}),
        ])
        before = self.local_files()
        for selection, tests, truncated in (
            ("", False, False), ("tests", True, False), ("truncation", False, True),
            ("tests, truncation", True, True), ("tests,unknown", False, False),
        ):
            with self.subTest(selection=selection), no_network(), mock.patch.dict(
                os.environ, {"AGENT_STRACE_METADATA_FACTS": selection},
            ):
                code, out, err = self.run_push("--dry-run", "--show")
                self.assertEqual(code, 0, err)
                call, reply = [json.loads(line)["data"] for line in out.splitlines()
                               if line.startswith("{") and '"event_type"' in line]
                self.assertIs(call.get("is_test"), True if tests else None)
                self.assertIs(reply.get("output_truncated"), True if truncated else None)
                self.assertIn("[OMITTED]", out)
                self.assertNotIn("private_", out + err)
                self.assertNotIn("go test", out + err)
                self.assertEqual(before, self.local_files())

    def test_show_prints_what_would_leave(self):
        self.content_like()
        self.save_login("http://127.0.0.1:9")
        with no_network():
            code, out, _err = self.run_push("--dry-run", "--show")
        self.assertEqual(code, 0)
        self.assertIn("--- sess-0001: POST /sessions\n", out)
        self.assertIn('"upload_tier": "metadata"', out)
        self.assertIn("--- sess-0001: POST /events, 3 lines\n", out)
        self.assertEqual(out.count('"seq":'), 3)
        self.assertNotIn("echo 0", out)
        self.assertNotIn("claude --secret", out)

    def test_without_a_key_it_says_why_a_push_would_stop(self):
        self.content_like()
        with no_network():
            code, out, _err = self.run_push("--dry-run")
            # The plan is printed before login, with exit 0; the push exits 1.
            self.assertEqual(code, 0)
            self.assertIn("Endpoint: none\n", out)
            self.assertIn("A push would stop: not logged in", out)
            self.assertIn("Not sent: 1 session in projects login has not listed", out)
            self.assertEqual(self.run_push()[0], 1)

    def assert_stops_as_a_push(self, message):
        """The dry run and the push stop with the same line and exit code, and send and write nothing."""
        before = self.local_files()
        with no_network():
            push_code, push_out, push_err = self.run_push()
            code, out, err = self.run_push("--dry-run")
        self.assertEqual((code, out, err), (push_code, push_out, push_err))
        self.assertEqual((code, err), (1, f"Error: {message}.\n"))
        self.assertEqual(self.local_files(), before)
        self.assertFalse(self.ledger_file.exists())

    def test_stops_as_a_push_with_agent_strace_push_0(self):
        self.content_like()
        self.save_login("http://127.0.0.1:9")
        with mock.patch.dict(os.environ, {"AGENT_STRACE_PUSH": "0"}):
            self.assert_stops_as_a_push("uploads disabled by AGENT_STRACE_PUSH")
            # Without a login, the push stops on that first; the dry run names the switch.
            self.push_json.unlink()
            with no_network():
                self.assertEqual(self.run_push(), (1, "", "Error: not logged in: this machine has no saved "
                                                          "key. Run agent-strace login --endpoint URL first.\n"))
                self.assertEqual(self.run_push("--dry-run"),
                                 (1, "", "Error: uploads disabled by AGENT_STRACE_PUSH.\n"))

    def test_stops_as_a_push_with_push_enabled_false(self):
        self.content_like()
        self.save_login("http://127.0.0.1:9")
        for name, text in ((".agent-strace.yaml", "push:\n  enabled: false\n"),
                           (".agent-strace.json", '{"push": {"enabled": false}}')):
            with self.subTest(name=name):
                config = self.work / name
                config.write_text(text, encoding="utf-8")
                self.addCleanup(config.unlink, missing_ok=True)
                self.assert_stops_as_a_push("uploads are disabled by project configuration")
                config.unlink()

    def test_says_a_push_would_exit_1_for_a_session_it_would_not_send(self):
        self.content_like()
        self.make_session("sess-0002", 2)
        self.save_login("http://127.0.0.1:9")
        self.events_path("sess-0002").write_text("{not json\n", encoding="utf-8")
        with no_network():
            code, out, err = self.run_push("--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("Would send 1 session", out)
        self.assertIn("  sess-0002  not sent: ", out)
        self.assertIn("\nA push would leave out 1 session and exit 1.\n", out)
        # With a key it does not send, the push stops first, so it would leave nothing out.
        self.save_login("http://127.0.0.1:9", key="dev")
        with no_network():
            code, out, err = self.run_push("--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("A push would stop: the key in ", out)
        self.assertIn("  sess-0002  not sent: ", out)
        self.assertNotIn("A push would leave out", out)

    def test_a_missing_store_gets_the_line_a_push_prints(self):
        self.save_login("http://127.0.0.1:9")
        self.traces = self.root / "no-store"
        with no_network():
            push_code, push_out, _ = self.run_push()
            code, out, err = self.run_push("--dry-run")
        self.assertEqual((push_code, code), (0, 0), err)
        self.assertIn(push_out, out)
        self.assertTrue(push_out.startswith(f"No sessions in {self.traces}; nothing to push."), push_out)

    def test_counts_only_lines_after_the_ledger(self):
        self.make_session("sess-0001", 10)
        proxy, _port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        self.add_events("sess-0001", 2, start=50)
        with no_network():
            code, out, _err = self.run_push("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("2 lines, seq 11-12", out)

    def test_show_needs_dry_run(self):
        self.save_login("http://127.0.0.1:9")
        with no_network():
            code, _out, err = self.run_push("--show")
        self.assertEqual(code, 2)
        self.assertIn("--show needs --dry-run", err)


# ---------------------------------------------------------------------------
# The endpoint
# ---------------------------------------------------------------------------


class TestEndpointOrder(PushCase):
    def setUp(self):
        super().setUp()
        self.make_session("sess-0001", 2)
        self.port, _storage = self.collector()
        self.url = f"http://127.0.0.1:{self.port}"
        self.other = "https://collector.other.example"

    def write_config(self, text, name=".agent-strace.yaml"):
        (self.work / name).write_text(text, encoding="utf-8")

    def assert_stops_naming(self, source, *argv):
        with no_network():
            code, _out, err = self.run_push(*argv)
        self.assertEqual(code, 1)
        self.assertIn(f"Error: {source} names {self.other}, but this machine's key is for {self.url}", err)
        self.assertIn(f"Run agent-strace login --endpoint {self.other} to push there", err)

    def assert_pushes(self, *argv, source):
        code, out, err = self.run_push(*argv)
        self.assertEqual(code, 0, err)
        self.assertIn(f"Pushing to {self.url}", out)
        with no_network():
            code, out, _err = self.run_push("--dry-run", *argv)
        self.assertIn(f"Endpoint: {self.url} (from {source})", out)

    def test_push_json_is_used_when_nothing_else_names_one(self):
        self.save_login(self.url)
        self.assert_pushes(source="push.json")
        self.assertEqual(self.entry(self.url, "sess-0001")["status"], "uploaded")

    def test_the_flag_comes_first(self):
        self.save_login(self.url)
        os.environ[push.PUSH_ENDPOINT_ENV] = self.other
        self.write_config(f"push:\n  endpoint: {self.other}\n")
        self.assert_pushes("--endpoint", self.url, source="--endpoint")
        self.assert_stops_naming("--endpoint", "--endpoint", self.other)

    def test_the_environment_comes_before_the_config_file(self):
        self.save_login(self.url)
        self.write_config(f"push:\n  endpoint: {self.other}\n")
        os.environ[push.PUSH_ENDPOINT_ENV] = self.url
        self.assert_pushes(source=push.PUSH_ENDPOINT_ENV)
        os.environ[push.PUSH_ENDPOINT_ENV] = self.other
        self.assert_stops_naming(push.PUSH_ENDPOINT_ENV)

    def test_the_config_file_comes_before_push_json(self):
        self.save_login(self.url)
        self.write_config(f"capture: metadata-only\npush:\n  endpoint: \"{self.other}\"  # team collector\n")
        self.assert_stops_naming("push.endpoint in .agent-strace.yaml")
        self.write_config(f"push:\n  endpoint: '{self.url}/'\n")
        self.assert_pushes(source="push.endpoint in .agent-strace.yaml")

    def test_a_json_config_file_works_too(self):
        self.save_login(self.url)
        self.write_config(json.dumps({"push": {"endpoint": self.other}}), name=".agent-strace.json")
        self.assert_stops_naming("push.endpoint in .agent-strace.json")

    def test_another_port_or_path_on_the_same_host_is_another_endpoint(self):
        self.save_login(self.url)
        for other in (f"http://127.0.0.1:{self.port + 1}", f"{self.url}/team"):
            with self.subTest(other=other):
                self.other = other
                self.assert_stops_naming("--endpoint", "--endpoint", other)

    def test_a_session_with_a_blank_line_is_up_to_date_on_the_next_run(self):
        path = self.events_path("sess-0001")
        first, rest = path.read_text(encoding="utf-8").split("\n", 1)
        path.write_text(first + "\n\n" + rest, encoding="utf-8")
        self.save_login(self.url)
        self.assertEqual(self.run_push()[0], 0)
        entry = self.entry(self.url, "sess-0001")
        self.assertEqual((entry["confirmed_seq"], entry["confirmed_count"]), (3, 2))
        with no_network():
            code, out, _err = self.run_push("--dry-run")
        self.assertIn("Up to date: 1 session.", out)

    def test_a_key_outside_ascii_stops_the_run_without_a_traceback(self):
        self.save_login(self.url, key="k\u00e9y-" + "x" * 20)
        with no_network():
            code, out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("is not printable ASCII; run agent-strace login again", err)
        self.assertNotIn("Traceback", out + err)
        self.assertNotIn("x" * 20, out + err)

    def test_a_config_file_push_cannot_read_stops_it(self):
        self.save_login(self.url)
        cases = (
            (".agent-strace.json", '{"push": {"endpoint": "https://team.example"},}', "is not valid JSON"),
            (".agent-strace.json", '["push"]', "is not a JSON object"),
            (".agent-strace.json", '{"push": "https://team.example"}', 'has a "push" that is not an object'),
            (".agent-strace.yaml", "push: {endpoint: https://team.example}\n",
             "has a value on its push: line"),
            (".agent-strace.yaml", "push: https://team.example  # pinned\n", "has a value on its push: line"),
            (".agent-strace.yaml", "push:\n  endpoint:\n    https://team.example\n",
             "has the value of push.endpoint below its endpoint: line"),
            (".agent-strace.yaml", "push:\n  {endpoint: https://team.example}\n",
             "has a line in its push: block that is not key: value"),
            (".agent-strace.yaml", "push:\n  - https://team.example\n",
             "has a line in its push: block that is not key: value"),
            (".agent-strace.yaml", "# team settings\n{push: {endpoint: https://team.example}}\n",
             "is a YAML flow collection"),
            (".agent-strace.yaml", "? push\n: endpoint: https://team.example\n", "has an explicit ? key"),
            (".agent-strace.yml", b"push:\n  endpoint: https://team.example/\xff\n", "is not UTF-8"),
            (".agent-strace.yaml", None, "cannot be read (it is not a regular file)"),
        )
        for name, text, problem in cases:
            with self.subTest(name=name, problem=problem, text=text):
                path = self.work / name
                if text is None:
                    path.mkdir()
                elif isinstance(text, bytes):
                    path.write_bytes(text)
                else:
                    path.write_text(text, encoding="utf-8")
                with no_network():
                    code, _out, err = self.run_push()
                    dry = self.run_push("--dry-run")
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink()
                self.assertEqual(code, 2)
                self.assertEqual(dry[0], 2)
                self.assertIn(f"Error: {name} {problem}, so push cannot tell whether it names a collector", err)

    def test_a_config_file_without_a_push_endpoint_leaves_push_json(self):
        self.save_login(self.url)
        for name, text in ((".agent-strace.json", '{"capture": {"tool_output_chars": 500}}'),
                           (".agent-strace.yaml", "push:   # nothing pinned yet\n  other: 1\n"),
                           (".agent-strace.yaml", "push: null\n"),
                           (".agent-strace.yaml", "push: ~  # later\n"),
                           (".agent-strace.yaml", "push: {}\n"),
                           (".agent-strace.yaml", "push:\n  endpoint:\nother: 1\n"),
                           (".agent-strace.yaml", "capture:\n  push: https://elsewhere.example\n")):
            with self.subTest(name=name, text=text):
                self.write_config(text, name=name)
                code, out, err = self.run_push()
                (self.work / name).unlink()
                self.assertEqual(code, 0, err)
                self.assertIn(f"Pushing to {self.url}", out)

    def test_there_is_no_built_in_default(self):
        self.assertEqual(push.DEFAULT_ENDPOINT, "")
        with no_network():
            code, _out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("Error: not logged in: this machine has no saved key. "
                      "Run agent-strace login --endpoint URL first.", err)

    def test_a_symlinked_push_json_folder_stops_it(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        (elsewhere / "push.json").write_text(json.dumps({"version": 1, "endpoint": self.url, "key": MACHINE_KEY}))
        if self.push_json.parent.exists():
            shutil.rmtree(self.push_json.parent)
        self.push_json.parent.symlink_to(elsewhere)
        with no_network():
            code, out, err = self.run_push()
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"refusing to read a symlinked {self.push_json.parent}", err)
        # --dry-run reads it the same way.
        with no_network():
            code, out, err = self.run_push("--dry-run")
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"refusing to read a symlinked {self.push_json.parent}", err)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs os.mkfifo")
    def test_a_push_json_that_is_not_a_regular_file_stops_it_at_once(self):
        self.push_json.parent.mkdir(mode=0o700, exist_ok=True)
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps({"version": 1, "endpoint": self.url, "key": MACHINE_KEY}))
        for name, make, problem in (
            ("FIFO", lambda: os.mkfifo(self.push_json), "not a regular file"),
            ("directory", lambda: self.push_json.mkdir(), "not a regular file"),
            ("symlink", lambda: self.push_json.symlink_to(target), "refusing to read a symlinked"),
        ):
            with self.subTest(name=name):
                make()
                result = []
                # A FIFO with no writer would block an open that waits for one.
                runner = threading.Thread(target=lambda: result.append(self.run_push()), daemon=True)
                with no_network():
                    runner.start()
                    runner.join(20)
                self.assertFalse(runner.is_alive(), "push blocked on push.json")
                code, out, err = result[0]
                if self.push_json.is_dir() and not self.push_json.is_symlink():
                    self.push_json.rmdir()
                else:
                    self.push_json.unlink()
                self.assertEqual(code, 1)
                self.assertIn(problem, err)
                self.assertIn(str(self.push_json), err)
                self.assertEqual(out, "")

    def test_a_saved_endpoint_login_would_not_take_stops_it(self):
        for endpoint in ("ftp://collector.example", "not a url", f"https://collector.example/{'p' * 2048}"):
            with self.subTest(endpoint=endpoint[:40]):
                self.save_login(endpoint)
                with no_network():
                    code, _out, err = self.run_push()
                self.assertEqual(code, 1)
                self.assertIn(f"the endpoint in {self.push_json} cannot be used; "
                              "run agent-strace login --endpoint URL again", err)
        # The longest endpoint login takes is one push takes too.
        longest = "http://127.0.0.1:9/" + "p" * (2048 - len("http://127.0.0.1:9/"))
        self.save_login(longest)
        with no_network():
            code, out, err = self.run_push("--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn(f"Endpoint: {longest} (from push.json)", out)

    def test_a_key_that_is_not_a_string_is_no_key(self):
        for key in (123, ["ast_x"], None, ""):
            with self.subTest(key=key):
                self.save_login(self.url, key=key)
                with no_network():
                    code, _out, err = self.run_push()
                self.assertEqual(code, 1)
                self.assertIn("not logged in: this machine has no saved key", err)

    def test_without_a_key_no_endpoint_gets_a_request(self):
        os.environ[push.PUSH_ENDPOINT_ENV] = self.url
        with no_network():
            code, _out, err = self.run_push("--endpoint", self.url)
        self.assertEqual(code, 1)
        self.assertIn("not logged in", err)
        self.assertEqual(stored_meta_or_none(self.port, "sess-0001"), None)

    def test_it_never_reads_agent_strace_endpoint(self):
        self.save_login(self.url)
        stream_port, _storage = self.collector()
        os.environ["AGENT_STRACE_ENDPOINT"] = f"http://127.0.0.1:{stream_port}"
        os.environ["AGENT_STRACE_AUTH_KEY"] = "ast_stream_key"
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(stored_meta_or_none(stream_port, "sess-0001"), None)
        self.assert_stored_once(self.port, "sess-0001", 2)
        # Without push.json, AGENT_STRACE_ENDPOINT does not stand in for it.
        self.push_json.unlink()
        with no_network():
            self.assertEqual(self.run_push()[0], 1)

    def test_another_spelling_of_the_saved_endpoint_matches(self):
        self.save_login(self.url)
        code, _out, err = self.run_push("--endpoint", f"HTTP://127.0.0.1:{self.port}/")
        self.assertEqual(code, 0, err)
        self.assertIn(self.url, self.ledger()["endpoints"])

    def test_an_endpoint_that_is_not_a_url_is_a_usage_error(self):
        self.save_login(self.url)
        for argv, env, source in (
            (("--endpoint", "ftp://collector"), "", "--endpoint"),
            (("--endpoint", ""), "", "--endpoint"),
            ((), "https://user:pw@collector.example", push.PUSH_ENDPOINT_ENV),
        ):
            with self.subTest(source=source, argv=argv):
                if env:
                    os.environ[push.PUSH_ENDPOINT_ENV] = env
                with no_network():
                    code, _out, err = self.run_push(*argv)
                os.environ.pop(push.PUSH_ENDPOINT_ENV, None)
                self.assertEqual(code, 2)
                self.assertIn(f"Error: {source}: collector endpoint", err)
                self.assertNotIn("pw@", err)

    def test_an_http_endpoint_goes_direct_so_no_proxy_sees_the_key(self):
        self.save_login(self.url)
        for name in ("http_proxy", "HTTP_PROXY"):
            os.environ[name] = "http://127.0.0.1:9"
        os.environ["no_proxy"] = os.environ["NO_PROXY"] = ""
        self.addCleanup(lambda: [os.environ.pop(n, None) for n in ("no_proxy", "NO_PROXY")])
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assert_stored_once(self.port, "sess-0001", 2)

    def test_the_key_is_never_printed_or_written_outside_push_json(self):
        self.save_login(self.url)
        code, out, err = self.run_push()
        self.assertEqual(code, 0)
        with no_network():
            dry = self.run_push("--dry-run", "--show")
        for text in (out, err, *dry[1:]):
            self.assertNotIn(MACHINE_KEY, text)
        self.assertNotIn(MACHINE_KEY, self.ledger_file.read_text())


class TestKeyNeverShown(PushCase):
    """A collector that echoes the key in every field push prints or stores."""

    def scenarios(self, key):
        def error(status, code=None, **extra):
            body = {"error": {"code": code or key, "message": f"refused {key}", "request_id": key, **extra}}
            return ("answer", http_answer(status, body, request_id=key))

        refused = ("answer", http_answer(202, {"accepted": 0, "errors": 1, "refused": [
            {"line": 1, "seq": 1, "code": key}]}, request_id=key))
        internal = ("answer", http_answer(202, {"accepted": 0, "errors": 1, "refused": [
            {"line": 1, "seq": 1, "code": "internal_error"}]}, request_id=key))
        as_string = ("answer", http_answer(400, {"error": f"refused {key}"}, request_id=key))
        return {
            # name: (path that gets the answer, the answer, how many times, the ledger's error)
            "refused code": ("/events", refused, None, "refused"),
            "internal_error request ID": ("/events", internal, None, "internal_error"),
            "error code on POST /events": ("/events", error(400), None, "http_400"),
            "error code on a 500": ("/events", error(500), None, "http_500"),
            "error code on POST /sessions": ("/sessions", error(409), None, "http_409"),
            "error code on GET": ("GET", error(400), None, "http_400"),
            "error as a string": ("/sessions", as_string, None, "http_400"),
            "message on a 503": ("/events", error(503, "unavailable", retry_after=1), 2, None),
            "message on a 413": ("/events", error(413, "payload_too_large"), None, "payload_too_large"),
            "message on a 401": ("/sessions", error(401, "unauthorized"), None, "stop"),
        }

    def run_scenario(self, key, name, path, answer, times):
        self.fresh_store()
        self.make_session("sess-0001", 1)
        answered = []

        def decide(seen, _length):
            if (seen.method == "GET" if path == "GET" else seen.method == "POST" and seen.path == path):
                if times is None or len(answered) < times:
                    answered.append(seen)
                    return answer
            return "forward"

        proxy, _port, _storage = self.proxied(decide, key=key)
        code, out, err = self.run_push()
        self.assertTrue(answered, name)
        ledger = self.ledger_file.read_text() if self.ledger_file.exists() else ""
        return proxy, code, out, err, ledger

    def check(self, key, filtered):
        for name, (path, answer, times, kept) in self.scenarios(key).items():
            with self.subTest(key=key, scenario=name, output_filter=filtered):
                proxy, code, out, err, ledger = self.run_scenario(key, name, path, answer, times)
                for where, text in (("stdout", out), ("stderr", err), ("ledger", ledger)):
                    self.assertNotIn(key, text, where)
                self.assertIn("[redacted]", out + err)
                if kept == "stop":
                    self.assertEqual(code, 1)
                    self.assertIn("refused this machine's key", err)
                elif kept is not None:
                    self.assertEqual(self.entry(proxy.url, "sess-0001")["error"], kept)
                else:
                    self.assertEqual(code, 0, err)

    def test_no_answer_field_shows_the_key(self):
        for key in (PLAIN_KEY, LOWER_KEY):
            self.check(key, filtered=True)

    def test_each_message_redacts_the_key_where_it_is_made(self):
        # The output filter is the last guard; without it, no message may hold the key either.
        with mock.patch.object(push, "_redact_output", lambda text, secrets: text):
            for key in (PLAIN_KEY, LOWER_KEY):
                self.check(key, filtered=False)

    def test_a_network_error_is_cleaned_where_it_is_made(self):
        self.make_session("sess-0001", 1)
        self.save_login("http://127.0.0.1:9", key=PLAIN_KEY)

        class Opener:
            def open(self, request, timeout=None):
                raise urllib.error.URLError(OSError(f"refused for {PLAIN_KEY} \x1b[2J\x07by the proxy"))

        args = cli.build_parser().parse_args(["--trace-dir", str(self.traces), "push"])
        out, err = io.StringIO(), io.StringIO()
        # Without the output filter, so the message itself must not hold the key.
        with mock.patch.object(push, "_redact_output", lambda text, secrets: text), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = push.run_push(args, clock=self.fake.clock(), opener=Opener())
        text = out.getvalue() + err.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("could not reach the collector: refused for [redacted]", text)
        self.assertNotIn(PLAIN_KEY, text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x07", text)

    def test_show_and_the_dry_run_never_show_the_key(self):
        for key in (PLAIN_KEY, LOWER_KEY):
            self.make_session("sess-0001", 1)
            self.save_login("http://127.0.0.1:9", key=key)
            with no_network():
                code, out, err = self.run_push("--dry-run", "--show")
            self.assertEqual(code, 0)
            self.assertNotIn(key, out + err)

    def test_a_short_key_is_refused_and_not_redacted_from_the_output(self):
        self.make_session("sess-dev-1", 1)
        self.save_login("http://127.0.0.1:9", key="dev")
        with no_network():
            code, _out, err = self.run_push()
            self.assertEqual(code, 1)
            self.assertIn("is shorter than 16 characters, which push does not send; get a longer key "
                          "from the collector, then run agent-strace login again", err)
            code, out, err = self.run_push("--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("A push would stop: the key in ", out)
        self.assertIn("sess-dev-1", out)
        self.assertNotIn("[redacted]", out + err)
        # The shortest key push sends.
        self.save_login("http://127.0.0.1:9", key="k" * login.KEY_MIN_LENGTH)
        with no_network():
            code, out, _err = self.run_push("--dry-run")
        self.assertNotIn("A push would stop", out)

    def test_the_output_filter_replaces_only_the_key(self):
        text = f"x {PLAIN_KEY} /home/dev/fast_api ast_like_text {PLAIN_KEY}"
        self.assertEqual(push._redact_output(text, frozenset({PLAIN_KEY, ""})),
                         "x [redacted] /home/dev/fast_api ast_like_text [redacted]")
        stream = io.StringIO()
        filtered = push._Redacting(stream)
        filtered.secrets = frozenset({LOWER_KEY})
        filtered.write(f"key {LOWER_KEY}\n")
        self.assertEqual(stream.getvalue(), "key [redacted]\n")

    def test_push_writes_through_the_filter(self):
        self.make_session("sess-0001", 1)
        port, _storage = self.collector(auth_key=PLAIN_KEY)
        self.save_login(f"http://127.0.0.1:{port}", key=PLAIN_KEY)
        with mock.patch.object(push, "_push_one", lambda *a: (False, f"not uploaded: {PLAIN_KEY}")):
            code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-0001  not uploaded: [redacted]", out)


def stored_meta_or_none(port, session_id):
    try:
        return stored_meta(port, session_id)
    except urllib.error.HTTPError as exc:
        exc.close()
        return None


# ---------------------------------------------------------------------------
# Which sessions go
# ---------------------------------------------------------------------------


class TestProjects(PushCase):
    def test_only_projects_turned_on_at_login_send(self):
        off = str(self.root / "src" / "client-work")
        unlisted = str(self.root / "src" / "new")
        self.make_session("sess-on-0001", 2)
        self.make_session("sess-off-001", 2, project=off)
        self.make_session("sess-new-001", 2, project=unlisted)
        port, _storage = self.collector()
        self.save_login(f"http://127.0.0.1:{port}",
                        projects={self.project: {"upload": True}, off: {"upload": False}})
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIn("sess-on-0001  uploaded", out)
        self.assertIn("Not sent: 1 session in projects turned off (run agent-strace push on in a project "
                      "to turn it on); 1 session in projects login has not listed (run agent-strace "
                      "login to choose).", out)
        self.assertIsNone(stored_meta_or_none(port, "sess-off-001"))
        self.assertIsNone(stored_meta_or_none(port, "sess-new-001"))

    def test_the_line_for_projects_turned_off_fits_push_off(self):
        # Turned off after login, with push off: the line names no cause.
        off = str(self.root / "src" / "client-work")
        self.make_session("sess-off-001", 2, project=off)
        self.save_login("http://127.0.0.1:9", projects={self.project: {"upload": True}, off: {"upload": True}})
        Path(off).mkdir(parents=True)
        os.chdir(off)
        code, out, err = self.run_push("off")
        self.assertEqual(code, 0, err)
        self.assertIs(json.loads(self.push_json.read_text())["projects"][off]["upload"], False)
        os.chdir(self.work)
        with no_network():
            code, out, err = self.run_push("--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("Not sent: 1 session in projects turned off (run agent-strace push on in a project "
                      "to turn it on).\n", out)
        self.assertNotIn("at login", out)

    def test_a_session_without_a_working_directory_belongs_to_the_stores_directory(self):
        meta = SessionMeta(session_id="sess-0001", started_at=NOW, tenant_id="")
        self.store.create_session(meta)
        port, _storage = self.collector()
        self.save_login(f"http://127.0.0.1:{port}", projects={str(self.root): {"upload": True}})
        self.assertEqual(self.run_push()[0], 0)
        self.assertIsNotNone(stored_meta_or_none(port, "sess-0001"))

    def test_a_relative_working_directory_belongs_to_the_stores_directory(self):
        self.make_session("sess-0001", 1, project="src/app")
        port, _storage = self.collector()
        self.save_login(f"http://127.0.0.1:{port}",
                        projects={str(self.root): {"upload": True}, "src/app": {"upload": False}})
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIsNotNone(stored_meta_or_none(port, "sess-0001"))

    def test_a_choice_that_is_not_true_or_false_is_not_called_unlisted(self):
        self.make_session("sess-yes-001", 1)
        self.make_session("sess-bare-01", 1, project=str(self.root / "src" / "bare"))
        port, _storage = self.collector()
        self.save_login(f"http://127.0.0.1:{port}", projects={
            self.project: {"upload": "yes"}, str(self.root / "src" / "bare"): True})
        code, out, _err = self.run_push()
        self.assertEqual(code, 0)
        self.assertIn("Not sent: 2 sessions in projects whose choice is not true or false "
                      "(run agent-strace login to choose).", out)
        self.assertNotIn("has not listed", out)
        self.assertIsNone(stored_meta_or_none(port, "sess-yes-001"))


# ---------------------------------------------------------------------------
# The ledger and its files
# ---------------------------------------------------------------------------


class TestLedger(PushCase):
    def test_a_ledger_that_is_not_json_is_replaced_and_nothing_is_stored_twice(self):
        self.make_session("sess-0001", 5)
        proxy, port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        self.ledger_file.write_text("{not json")
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIn("cannot be read; starting a new one", err)
        self.assert_stored_once(port, "sess-0001", 5)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["status"], "uploaded")

    def test_a_ledger_of_another_version_stops_the_run(self):
        self.make_session("sess-0001", 5)
        self.save_login("http://127.0.0.1:9")
        self.ledger_file.write_text(json.dumps({"version": 2, "endpoints": {}}))
        with no_network():
            code, _out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("has version 2, which this agent-strace does not write", err)
        self.assertEqual(json.loads(self.ledger_file.read_text())["version"], 2)

    def test_a_ledger_of_another_version_is_never_written_over(self):
        self.make_session("sess-0001", 1)
        self.save_login("http://127.0.0.1:9")
        for text in ('{"version": 2, "collectors": {}}', '{"version": true, "endpoints": {}}',
                     '{"version": "1", "endpoints": {}}', '{"version": null}'):
            with self.subTest(text=text):
                self.ledger_file.write_text(text)
                with no_network():
                    code, _out, err = self.run_push()
                self.assertEqual(code, 1)
                self.assertIn("which this agent-strace does not write; nothing was sent", err)
                self.assertEqual(self.ledger_file.read_text(), text)

    def test_a_ledger_without_a_version_is_replaced(self):
        self.make_session("sess-0001", 2)
        port, _storage = self.collector()
        url = f"http://127.0.0.1:{port}"
        self.save_login(url)
        self.ledger_file.write_text(json.dumps({"endpoints": {}}))
        code, _out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertIn("cannot be read; starting a new one", err)
        self.assertEqual(self.ledger()["version"], 1)
        self.assertEqual(self.entry(url, "sess-0001")["status"], "uploaded")

    @unittest.skipIf(os.name == "nt", "Windows has no POSIX file modes")
    def test_the_ledger_is_private(self):
        self.make_session("sess-0001", 1)
        port, _storage = self.collector()
        self.save_login(f"http://127.0.0.1:{port}")
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(stat.S_IMODE(self.ledger_file.stat().st_mode), 0o600)

    @unittest.skipIf(os.name == "nt", "Windows has no POSIX file modes")
    def test_an_existing_ledger_others_can_read_becomes_private(self):
        self.make_session("sess-0001", 1)
        port, _storage = self.collector()
        self.save_login(f"http://127.0.0.1:{port}")
        self.ledger_file.write_text(json.dumps(push.new_ledger()), encoding="utf-8")
        os.chmod(self.ledger_file, 0o644)
        self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(stat.S_IMODE(self.ledger_file.stat().st_mode), 0o600)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_symlinked_ledger_is_refused(self):
        self.make_session("sess-0001", 1)
        self.save_login("http://127.0.0.1:9")
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps(push.new_ledger()))
        self.ledger_file.symlink_to(target)
        with no_network():
            code, _out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("refusing symlinked upload ledger", err)

    def test_one_run_at_a_time(self):
        self.make_session("sess-0001", 1)
        self.save_login("http://127.0.0.1:9")
        from agent_trace.fileutil import file_lock
        with file_lock(self.ledger_file), no_network(), \
                mock.patch.object(push, "LEDGER_LOCK_TIMEOUT", 0.05):
            code, _out, err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("another agent-strace push is using", err)

    def test_a_session_sent_with_other_rules_is_not_sent_with_these(self):
        self.make_session("sess-0001", 3)
        port, _storage = self.collector()
        url = f"http://127.0.0.1:{port}"
        self.save_login(url)
        ledger = push.new_ledger()
        ledger["endpoints"][url] = {"sessions": {"sess-0001": {
            "confirmed_seq": 0, "confirmed_count": 0, "confirmed_bytes": 0, "meta_sha256": "",
            "status": "sending", "tier": "content", "sanitizer_version": "tag-1", "updated_at": 1,
        }}}
        self.ledger_file.write_text(json.dumps(ledger))
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-0001  not sent: the ledger says it was sent with another tier", out)
        self.assertIsNone(stored_meta_or_none(port, "sess-0001"))

    def test_an_unchanged_session_from_another_tier_is_up_to_date(self):
        self.make_session("sess-0001", 3)
        proxy, _port, _storage = self.proxied(forward)
        size = (self.traces / "sess-0001" / "events.ndjson").stat().st_size
        ledger = push.new_ledger()
        ledger["endpoints"][proxy.url] = {"sessions": {"sess-0001": {
            "confirmed_seq": 3, "confirmed_count": 3, "confirmed_bytes": size,
            # The same rules version, so only the tier tells the digest apart.
            "meta_sha256": "f" * 64, "status": "uploaded", "tier": "content",
            "sanitizer_version": push.METADATA_RULES_VERSION, "updated_at": 1,
        }}}
        self.ledger_file.write_text(json.dumps(ledger))
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual(proxy.seen, [])
        self.assertIn("Done: 0 uploaded, 1 up to date, 0 not uploaded.", out)
        # New lines would mix two tiers in one session, so they stay here.
        self.add_events("sess-0001", 1, start=100)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertEqual(proxy.seen, [])
        self.assertIn("sess-0001  not sent: the ledger says it was sent with another tier", out)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["tier"], "content")

    def test_an_unchanged_session_from_earlier_rules_is_up_to_date(self):
        self.make_session("sess-0001", 3)
        proxy, _port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        # Earlier rules made another digest of the same metadata.
        ledger = self.ledger()
        ledger["endpoints"][proxy.url]["sessions"]["sess-0001"]["meta_sha256"] = "f" * 64
        self.ledger_file.write_text(json.dumps(ledger))
        proxy.seen.clear()
        with mock.patch.object(push, "METADATA_RULES_VERSION", "2"):
            code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assertEqual(proxy.seen, [])
        self.assertIn("Done: 0 uploaded, 1 up to date, 0 not uploaded.", out)
        self.assertEqual(self.entry(proxy.url, "sess-0001")["sanitizer_version"], "1")

    def test_new_lines_after_earlier_rules_go_with_these_and_the_ledger_says_so(self):
        self.make_session("sess-0001", 10)
        proxy, port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        self.add_events("sess-0001", 2, start=100)
        proxy.seen.clear()
        with mock.patch.object(push, "METADATA_RULES_VERSION", "2"):
            code, out, err = self.run_push()
            self.add_events("sess-0001", 1, start=200)
            self.assertEqual(self.run_push()[0], 0)
        self.assertEqual(code, 0, err)
        self.assertEqual([seen.seqs() for seen in proxy.events_posts()], [[11, 12], [13]])
        entry = self.entry(proxy.url, "sess-0001")
        self.assertEqual((entry["status"], entry["sanitizer_version"], entry["confirmed_seq"]),
                         ("uploaded", "2", 13))
        self.assertEqual(entry["earlier_rules"], [{"sanitizer_version": "1", "up_to_seq": 10}])
        self.assert_stored_once(port, "sess-0001", 13)

    def test_only_an_uploaded_entry_with_the_same_count_holds_an_exact_count(self):
        base = {"status": "uploaded", "confirmed_count": 0, "streamed_count": 2, "streamed_exact": 2}
        for change, exact in (({}, 2), ({"status": "sending"}, 0), ({"streamed_exact": 3}, 0),
                              ({"streamed_count": 3}, 0), ({"streamed_exact": True}, 0),
                              ({"streamed_exact": "2"}, 0), ({"streamed_exact": 0, "streamed_count": 0}, 0),
                              ({"streamed_count": None}, 0)):
            with self.subTest(change=change):
                entry = {**base, **change}
                self.assertEqual(push._streamed_exact(entry), exact)
                self.assertIs(push._only_hooks_posted(entry), bool(exact))
        self.assertEqual(push._streamed_exact(None), 0)
        self.assertIs(push._only_hooks_posted(None), True)
        # An entry that confirmed lines here is one push posted.
        self.assertIs(push._only_hooks_posted({**base, "confirmed_count": 1}), False)
        # Unchanged, a settled session is up to date; one whose count does
        # not hold, or with another "settled", is streamed, as before.
        for change, counts in (({"settled": "exact_count", "confirmed_count": 3}, (1, 0)),
                               ({"settled": "exact_count", "streamed_exact": 3}, (0, 1)),
                               ({"settled": "by_hand"}, (0, 1)), ({}, (0, 1))):
            with self.subTest(change=change):
                selection = push._Selection()
                push._count_unchanged(selection, {**base, **change})
                self.assertEqual((selection.up_to_date, selection.streamed), counts)

    def test_a_ledger_from_before_the_exact_count_reads_as_before(self):
        # 0.152.0 to 0.155.0 write streamed_count alone. Such a streamed
        # entry is skipped as streamed, and with a line here it fails as it did.
        self.make_session("sess-0001", 0)
        proxy, port, _storage = self.proxied(forward)
        stream_lines(port, "sess-0001", 2)
        self.assertEqual(self.run_push()[0], 0)
        ledger = self.ledger()
        ledger["endpoints"][proxy.url]["sessions"]["sess-0001"].pop("streamed_exact", None)
        self.ledger_file.write_text(json.dumps(ledger))
        proxy.seen.clear()
        code, out, _err = self.run_push()
        self.assertEqual((code, proxy.seen), (0, []))
        self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded, 1 streamed.\n", out)
        self.add_events("sess-0001", 1)
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertIn("sess-0001  not uploaded: the collector has 3 events up to seq 1, "
                      "and this machine has 1 up to seq 1\n", out)
        self.assertNotIn("streamed_exact", self.entry(proxy.url, "sess-0001"))

    def test_only_usable_earlier_rules_are_read(self):
        entry = {"earlier_rules": [{"sanitizer_version": "1", "up_to_seq": 3, "note": "x"}, "junk",
                                   {"sanitizer_version": 2, "up_to_seq": 1},
                                   {"sanitizer_version": "2", "up_to_seq": -1}]}
        self.assertEqual(push.earlier_rules(entry), [{"sanitizer_version": "1", "up_to_seq": 3}])
        self.assertEqual(push.earlier_rules({"earlier_rules": "1"}), [])
        self.assertEqual(push.earlier_rules(None), [])

    def test_only_a_lower_version_number_is_earlier(self):
        with mock.patch.object(push, "METADATA_RULES_VERSION", "3"):
            for version, order in (("2", -1), ("0", -1), ("3", 0), ("10", 1), ("999999999", 1),
                                   ("02", None), ("03", None), ("x", None), ("tag-1", None),
                                   ("", None), ("\u00b2", None), ("1" * 5000, None),
                                   ("1" * 10, None), ("1\n", None), ("-1", None)):
                with self.subTest(version=version[:12]):
                    self.assertEqual(push._rules_order(version), order)
                    self.assertIs(push._older_rules(version), order == -1)

    def test_rules_push_does_not_know_are_not_called_newer(self):
        for version in ("x", "01"):
            with self.subTest(version=version):
                self.fresh_store()
                self.make_session("sess-0001", 3)
                proxy, _port, _storage = self.proxied(forward)
                ledger = push.new_ledger()
                ledger["endpoints"][proxy.url] = {"sessions": {"sess-0001": {
                    "confirmed_seq": 1, "confirmed_count": 1, "confirmed_bytes": 10,
                    "meta_sha256": "", "status": "sending", "tier": "metadata",
                    "sanitizer_version": version, "updated_at": 1,
                }}}
                self.ledger_file.write_text(json.dumps(ledger))
                code, out, _err = self.run_push()
                self.assertEqual(code, 1)
                self.assertEqual(proxy.seen, [])
                self.assertIn(f"sess-0001  not sent: the ledger names metadata rules {version}, "
                              "which push does not know", out)
                self.assertNotIn("newer", out)

    def test_a_session_from_newer_rules_gets_nothing_more(self):
        self.make_session("sess-0001", 3)
        self.make_session("sess-0002", 3)
        proxy, _port, _storage = self.proxied(forward)
        with mock.patch.object(push, "METADATA_RULES_VERSION", "2"):
            self.assertEqual(self.run_push()[0], 0)
        # Unchanged, it is up to date; with new lines, they are not sent.
        self.add_events("sess-0002", 1, start=100)
        proxy.seen.clear()
        code, out, _err = self.run_push()
        self.assertEqual(code, 1)
        self.assertEqual(proxy.seen, [])
        self.assertIn("Done: 0 uploaded, 1 up to date, 1 not uploaded.", out)
        self.assertIn("sess-0002  not sent: it was sent with metadata rules 2, newer than these; "
                      "upgrade agent-strace", out)

    def test_a_collector_that_lost_an_unchanged_session_gets_it_once_the_ledger_is_gone(self):
        self.make_session("sess-0001", 4)
        proxy, _port, _storage = self.proxied(forward)
        self.assertEqual(self.run_push()[0], 0)
        proxy.upstream, _storage = self.collector()
        # Unchanged: push does not ask the collector again.
        code, out, _err = self.run_push()
        self.assertEqual(code, 0)
        self.assertIn("1 up to date", out)
        self.assertIsNone(stored_meta_or_none(proxy.upstream, "sess-0001"))
        self.ledger_file.unlink()
        code, out, err = self.run_push()
        self.assertEqual(code, 0, err)
        self.assert_stored_once(proxy.upstream, "sess-0001", 4)

    def test_the_ledger_keeps_only_public_error_codes(self):
        manifest = json.loads((REPO / "examples" / "collector-contract" / "v1" / "manifest.json").read_text())
        self.assertEqual(push.PUBLIC_ERROR_CODES, frozenset(manifest["error_codes"]))
        for code, kept in (("invalid_request", "invalid_request"), ("made_up_code", "http_400")):
            with self.subTest(code=code):
                self.fresh_store()
                self.make_session("sess-0001", 1)
                answer = http_answer(400, {"error": {"code": code, "message": "no", "request_id": "r"}})
                proxy, _port, _storage = self.proxied(
                    lambda seen, _n, answer=answer: ("answer", answer) if seen.path == "/events" else "forward")
                self.assertEqual(self.run_push()[0], 1)
                self.assertEqual(self.entry(proxy.url, "sess-0001")["error"], kept)

    def test_progress_is_kept_per_endpoint(self):
        self.make_session("sess-0001", 3)
        first, _storage = self.collector()
        second, _storage = self.collector()
        self.save_login(f"http://127.0.0.1:{first}")
        self.assertEqual(self.run_push()[0], 0)
        self.save_login(f"http://127.0.0.1:{second}")
        code, out, _err = self.run_push()
        self.assertEqual(code, 0)
        self.assertIn("3 sent in this run", out)
        self.assertEqual(sorted(self.ledger()["endpoints"]),
                         sorted([f"http://127.0.0.1:{first}", f"http://127.0.0.1:{second}"]))

    def test_the_documented_fixtures_are_what_push_reads_and_writes(self):
        ledger = json.loads((FIXTURES / "push-ledger.json").read_text())
        (endpoint,) = ledger["endpoints"]
        for session_id in ledger["endpoints"][endpoint]["sessions"]:
            self.assertIsNotNone(push.ledger_entry(ledger, endpoint, session_id), session_id)
        # A ledger push writes has the fixture's keys at every level.
        self.make_session("sess-0001", 2)
        port, _storage = self.collector()
        self.save_login(f"http://127.0.0.1:{port}")
        self.assertEqual(self.run_push()[0], 0)
        written = self.ledger()
        self.assertEqual(set(written), set(ledger))
        written_entry = next(iter(next(iter(written["endpoints"].values()))["sessions"].values()))
        fixture_entry = next(iter(ledger["endpoints"][endpoint]["sessions"].values()))
        self.assertEqual(set(written_entry), set(fixture_entry))
        saved = json.loads((FIXTURES / "push.json").read_text())
        self.push_json.write_text(json.dumps(saved))
        with no_network():
            code, out, _err = self.run_push("--dry-run")
        self.assertIn(f"Endpoint: {saved['endpoint']} (from push.json)", out)

    def test_the_docs_show_the_fixtures(self):
        text = FILES_DOC.read_text(encoding="utf-8")
        blocks = [json.loads(block.split("\n", 1)[1]) for block in text.split("```json")[1:]
                  for block in [block.split("```", 1)[0]]]
        for name in ("push.json", "push-ledger.json"):
            self.assertIn(json.loads((FIXTURES / name).read_text()), blocks, name)
        documented = {line.split("`")[1] for line in text.splitlines() if line.startswith("| `")}
        entry = next(iter(next(iter(json.loads(
            (FIXTURES / "push-ledger.json").read_text())["endpoints"].values()))["sessions"].values()))
        self.assertLessEqual(set(entry), documented)


# ---------------------------------------------------------------------------
# Pieces
# ---------------------------------------------------------------------------


class TestBatches(unittest.TestCase):
    def test_line_and_byte_limits(self):
        lines = [push.Line(i, "x" * 9) for i in range(1, 1201)]
        self.assertEqual([len(b) for b in push.batches(lines)], [500, 500, 200])
        self.assertEqual([len(b) for b in push.batches(lines, max_bytes=100)], [10] * 120)
        big = [push.Line(1, "y" * 50), push.Line(2, "z" * 200), push.Line(3, "w")]
        self.assertEqual([[line.seq for line in b] for b in push.batches(big, max_bytes=100)],
                         [[1], [2], [3]])

    def test_the_limits_are_well_under_the_collectors(self):
        self.assertEqual((push.BATCH_LINES, push.BATCH_BYTES), (500, 1_000_000))
        self.assertLess(push.BATCH_BYTES, 4 * 1024 * 1024)


class TestCli(unittest.TestCase):
    def test_push_is_a_capture_sessions_command(self):
        groups = dict(cli.HELP_GROUPS)
        self.assertIn("push", groups["Capture sessions"])
        labs = {name for _, members in cli.LABS_GROUPS for name in members}
        self.assertNotIn("push", labs)

    def test_commands_md_lists_every_flag(self):
        text = COMMANDS_DOC.read_text(encoding="utf-8")
        section = text[text.index("### `push`"):]
        section = section[:section.index("\n### ", 1)]
        parser = cli.build_parser()
        sub = next(a for a in parser._actions if a.dest == "command")
        flags = {opt for action in sub.choices["push"]._actions for opt in action.option_strings
                 if opt.startswith("--") and opt != "--help"}
        documented = {line.split("`")[1].split(" ")[0] for line in section.splitlines()
                      if line.startswith("| `--")}
        self.assertEqual(documented, flags)


if __name__ == "__main__":
    unittest.main()
