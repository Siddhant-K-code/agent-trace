"""Tests for ``agent-strace login`` and ``logout`` (src/agent_trace/login.py).

Sign-in runs against ``_FakeSignInReceiver`` from test_collector_contract,
the receiver the contract's sign-in fixtures run against. Its clock moves
only when login sleeps, so a 900-second code takes no time. The fallback to
a key runs against ``agent-strace server``, which has no sign-in.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import agent_trace
from agent_trace import cli, fileutil, login
from agent_trace.fileutil import file_lock
from agent_trace.models import SessionMeta
from agent_trace.store import TraceStore

try:
    from _no_telemetry import without_telemetry
    from test_collector_contract import CREDENTIAL, _FakeSignInReceiver, start_server
except ImportError:
    from tests._no_telemetry import without_telemetry
    from tests.test_collector_contract import CREDENTIAL, _FakeSignInReceiver, start_server


SRC_ROOT = Path(agent_trace.__file__).resolve().parent.parent
DOCS = SRC_ROOT.parent / "docs" / "commands.md"
DAY = 86400
POSIX = os.name != "nt"


# What login says when the code runs out after a poll whose answer was lost.
LOST = "Error: the sign-in may have been approved, but the collector's answer was lost, and the code cannot be used again; run agent-strace login again.\n"
MAYBE = "The collector may have made a key for this sign-in; if it lists one, revoke it there.\n"


class FakeTime:
    """A clock for login's polling that moves the fake receiver's clock too.

    *on_sleep* is called with the number of each sleep, counting from 1, and
    the seconds asked for, before the clock moves. It may act as the user,
    raise, or return how many seconds to move instead. A sleep after
    *max_sleeps* fails the test, so a login that never stops polling fails
    instead of running forever.
    """

    def __init__(self, receiver=None, on_sleep=None, max_sleeps=1000):
        self.now = 0
        self.sleeps: list[int] = []
        self.receiver = receiver
        self.on_sleep = on_sleep
        self.max_sleeps = max_sleeps

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if len(self.sleeps) > self.max_sleeps:
            raise AssertionError(f"login slept more than {self.max_sleeps} times")
        moved = seconds
        if self.on_sleep is not None:
            asked = self.on_sleep(len(self.sleeps), seconds)
            if asked is not None:
                moved = asked
        self.now += moved
        if self.receiver is not None:
            self.receiver.wait(moved)

    def clock(self) -> login.Clock:
        return login.Clock(sleep=self.sleep, monotonic=lambda: self.now)


class FakeStdin(io.StringIO):
    """Standard input that may claim to be a terminal, or raise Ctrl-C when read."""

    def __init__(self, text="", *, tty=False, interrupt_after=None):
        super().__init__(text)
        self.tty = tty
        self.interrupt_after = interrupt_after
        self.reads = 0

    def isatty(self):
        return self.tty

    def readline(self, *args):
        self.reads += 1
        if self.interrupt_after is not None and self.reads > self.interrupt_after:
            raise KeyboardInterrupt
        return super().readline(*args)


def user_code(receiver) -> str:
    (record,) = receiver.codes.values()
    return record["user_code"]


class LoginCase(unittest.TestCase):
    """A fresh HOME and a trace store with recent sessions in two projects."""

    maxDiff = None

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="login-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGENT_TRACE_DIR", "AGENT_STRACE_WORKSPACE", "AGENT_STRACE_TENANT_ID"):
            os.environ.pop(name, None)
        self.push = self.home / ".agent-strace" / "push.json"
        self.app = str(self.root / "src" / "app")
        self.tool = str(self.root / "src" / "tool")
        self.traces = self.root / "src" / "app" / ".agent-traces"
        store = TraceStore(self.traces)
        now = time.time()
        for session_id, directory, age in (
            ("app000000001", self.app, 1 * DAY),
            ("app000000002", self.app, 3 * DAY),
            ("tool00000001", self.tool, 10 * DAY),
            ("old000000001", str(self.root / "src" / "old"), 40 * DAY),
        ):
            store.create_session(SessionMeta(
                session_id=session_id, started_at=now - age, agent_name="claude-code",
                attribution={"working_dir": directory},
            ))
        self.requests: list[tuple[str, str, bool]] = []
        self.timeouts: list[float | None] = []
        original = urllib.request.OpenerDirector.open
        requests, timeouts = self.requests, self.timeouts

        def recording_open(opener, request, *args, **kwargs):
            requests.append((
                request.get_method(),
                urllib.parse.urlsplit(request.full_url).path,
                request.get_header("Authorization") is not None,
            ))
            timeouts.append(kwargs.get("timeout"))
            return original(opener, request, *args, **kwargs)

        patcher = mock.patch.object(urllib.request.OpenerDirector, "open", recording_open)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- running the commands ------------------------------------------------

    def run_command(self, argv, *, stdin="", clock=None, secret=None, tty=False,
                    interrupt_after=None):
        args = cli.build_parser().parse_args(["--trace-dir", str(self.traces), *argv])
        out, err = io.StringIO(), io.StringIO()
        fake_stdin = FakeStdin(stdin, tty=tty, interrupt_after=interrupt_after)
        with mock.patch("sys.stdin", fake_stdin), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            if args.command == "login":
                kwargs = {"clock": clock or FakeTime().clock()}
                if secret is not None:
                    kwargs["read_secret"] = secret
                code = login.run_login(args, **kwargs)
            else:
                code = login.run_logout(args)
        return code, out.getvalue(), err.getvalue()

    def login(self, endpoint, *extra, **kwargs):
        return self.run_command(["login", "--endpoint", endpoint, *extra], **kwargs)

    def logout(self):
        return self.run_command(["logout"])

    def saved(self) -> dict:
        return json.loads(self.push.read_text(encoding="utf-8"))

    def fake_receiver(self, mistake=None):
        receiver = _FakeSignInReceiver.start(self, mistake)
        return receiver, f"http://127.0.0.1:{receiver.port}"

    def assert_key_kept_private(self, key, *outputs):
        """The key is in push.json and nowhere else: not in output, traces or other files."""
        for text in outputs:
            self.assertNotIn(key, text)
        for path in self.root.rglob("*"):
            if path.is_file() and path != self.push:
                self.assertNotIn(key.encode(), path.read_bytes(), path)

    def sign_in(self, receiver, url, *extra, approve_at=2, **kwargs):
        """Log in through the device flow; the user approves before poll *approve_at*."""
        def on_sleep(number, seconds):
            if number == approve_at:
                receiver.user("approve", user_code(receiver))

        fake = FakeTime(receiver, on_sleep)
        result = self.login(url, *extra, clock=fake.clock(), **kwargs)
        return (*result, fake)


@contextlib.contextmanager
def no_network():
    """Fail and record every DNS lookup and connection attempt."""
    attempts: list[str] = []

    def refuse(name):
        def refused(*args, **kwargs):
            attempts.append(name)
            raise OSError(f"test: {name} is not allowed")
        return refused

    with mock.patch.object(socket.socket, "connect", refuse("connect")), \
            mock.patch.object(socket.socket, "connect_ex", refuse("connect_ex")), \
            mock.patch("socket.create_connection", refuse("create_connection")), \
            mock.patch("socket.getaddrinfo", refuse("getaddrinfo")):
        yield attempts


class _StubHandler(BaseHTTPRequestHandler):
    """POST /auth/device answers ``device``; GET /sessions answers 200 to any key."""

    device: tuple[int, dict | None, dict] = (404, None, {})

    def log_message(self, fmt, *args):  # noqa: ANN001
        pass

    def answer(self, status, document, headers=None):
        body = b"" if document is None else json.dumps(document).encode()
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/auth/device":
            self.answer(*self.device)
        else:
            self.answer(404, {"error": {"code": "not_found", "request_id": "r"}})

    def do_GET(self):
        self.answer(200, [])


def start_stub(test, status, document=None, headers=None) -> str:
    handler = type("Stub", (_StubHandler,), {"device": (status, document, headers or {})})
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_address[1]}"


class _EchoHandler(BaseHTTPRequestHandler):
    """A collector that copies the key it gets into its error message and request ID.

    POST /auth/device answers 404, or with ``sign_in`` a code that
    POST /auth/token turns into ``ECHO_KEY`` at once. GET /sessions answers
    ``status`` with the request's Authorization header in the message,
    between escape codes, and its key as the request ID.
    """

    sign_in = False
    status = 401
    token: dict = {}

    def log_message(self, fmt, *args):  # noqa: ANN001
        pass

    def answer(self, status, document, headers=None):
        _StubHandler.answer(self, status, document, headers)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/auth/device" and self.sign_in:
            self.answer(200, {
                "device_code": "d" * 43, "user_code": "WDJB-MJHT",
                "verification_uri": "http://127.0.0.1/device", "expires_in": 900, "interval": 5,
            })
        elif self.path == "/auth/token" and self.sign_in:
            self.answer(200, {"access_token": ECHO_KEY, "token_type": "Bearer", "key_id": "key-1", **self.token})
        else:
            self.answer(404, {"error": {"code": "not_found", "request_id": "r"}})

    def do_GET(self):
        authorization = self.headers.get("Authorization", "")
        key = authorization.removeprefix("Bearer ")
        message = f"\x1b[31mgot {authorization}\x1b[0m\nsent by {key}; " + "x" * 1000
        code = "unauthorized" if self.status == 401 else "internal_error"
        self.answer(self.status, {"error": {"code": code, "message": message, "request_id": key}},
                    {"X-Request-Id": key})


ECHO_KEY = "ast_Echo.Key-0123456789"


def start_echo(test, *, sign_in=False, status=401, token=None) -> str:
    handler = type("Echo", (_EchoHandler,), {"sign_in": sign_in, "status": status, "token": token or {}})
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_address[1]}"


SIGN_IN_REQUESTS = [("POST", "/auth/device", False)]


class TestDeviceSignIn(LoginCase):
    def test_signs_in_and_saves_the_key(self):
        receiver, url = self.fake_receiver()
        code, out, err, fake = self.sign_in(
            receiver, url, "--machine-name", "work-laptop", "--yes",
        )
        self.assertEqual(code, 0, err)
        data = self.saved()
        key = data["key"]
        self.assertIn(key, receiver.keys - {CREDENTIAL})
        self.assertRegex(key, r"^ast_")
        self.assertEqual(data["endpoint"], url)
        self.assertEqual(data["machine_name"], "work-laptop")
        self.assertRegex(data["key_id"], r"^key-")
        self.assertEqual(data["version"], 1)
        self.assertAlmostEqual(data["saved_at"], time.time(), delta=60)
        self.assertEqual(data["projects"], {self.app: {"upload": True}, self.tool: {"upload": True}})
        # The receiver got the machine name, and login showed its page and code.
        (record,) = receiver.codes.values()
        (device_code,) = receiver.codes
        self.assertEqual(record["machine_name"], "work-laptop")
        self.assertNotIn(device_code, out + err)
        self.assertIn("Open https://receiver.example/device\n", out)
        self.assertIn(f"Enter the code {record['user_code']}\n", out)
        self.assertIn(f"Or open https://receiver.example/device?user_code={record['user_code']}", out)
        self.assertIn("The code expires in 15 minutes.", out)
        # It waited the interval before the first poll and between polls.
        self.assertEqual(fake.sleeps, [5, 5])
        # Two sign-in calls and one key check, and nothing else.
        self.assertEqual(self.requests, [
            *SIGN_IN_REQUESTS,
            ("POST", "/auth/token", False),
            ("POST", "/auth/token", False),
            ("GET", "/sessions", True),
        ])
        self.assertEqual(self.timeouts, [login.REQUEST_TIMEOUT] * len(self.requests))
        self.assert_key_kept_private(key, out, err)

    def test_pending_then_slow_down_then_approved(self):
        receiver, url = self.fake_receiver()

        def on_sleep(number, seconds):
            if number == 2:
                return seconds - 1  # the poll comes a second early
            if number == 4:
                receiver.user("approve", user_code(receiver))
            return None

        fake = FakeTime(receiver, on_sleep)
        answers = []
        poll = receiver.poll

        def recording_poll(device_code):
            answers.append(poll(device_code))
            return answers[-1]

        receiver.poll = recording_poll
        code, out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 0, err)
        self.assertEqual(answers, ["authorization_pending", "slow_down", "authorization_pending", "key"])
        # 5 seconds more after the slow_down, kept for later polls.
        self.assertEqual(fake.sleeps, [5, 5, 10, 10])
        self.assert_key_kept_private(self.saved()["key"], out, err)

    def test_expired_code(self):
        receiver, url = self.fake_receiver()
        fake = FakeTime(receiver)
        code, out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 1)
        # expired_token is for a code that expired and for one already used.
        self.assertTrue(err.endswith(
            "Error: the code expired or was already used; run agent-strace login again.\n"
            "Nothing was saved.\n"), err)
        # The receiver answered expired_token to the poll at 900 seconds.
        self.assertEqual(len(fake.sleeps), 900 // 5)
        self.assertFalse(self.push.exists())

    def test_stops_at_expires_in_when_the_receiver_never_expires_the_code(self):
        receiver, url = self.fake_receiver("no-expiry")
        # 180 polls, and no wait that would end after the code expires.
        fake = FakeTime(receiver, max_sleeps=900 // 5)
        code, out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 1)
        self.assertIn("the code expired before it was approved", err)
        self.assertEqual(fake.now, 900)
        self.assertEqual(self.requests.count(("POST", "/auth/token", False)), 900 // 5)
        self.assertFalse(self.push.exists())

    def test_denied(self):
        receiver, url = self.fake_receiver()

        def on_sleep(number, seconds):
            if number == 2:
                receiver.user("deny", user_code(receiver))

        code, out, err = self.login(url, "--yes", clock=FakeTime(receiver, on_sleep).clock())
        self.assertEqual(code, 1)
        self.assertIn("Error: the sign-in was denied on the collector's page.", err)
        self.assertNotIn("invited GitHub account", err)
        self.assertFalse(self.push.exists())
        self.assertNotIn(("GET", "/sessions", True), self.requests)

    def test_forbidden_sign_in_keeps_the_reason_and_offers_conditional_guidance(self):
        url = start_stub(self, 403, {"error": {"code": "forbidden", "message": "Check access"}})
        device = self.login(url, "--yes")
        receiver, url = self.fake_receiver()
        with self.scripted_polls((403, "forbidden")):
            token = self.login(url, "--yes", clock=FakeTime(receiver).clock())
        self.assertIn("Check access", device[2])
        for code, _, err in (device, token):
            self.assertEqual(code, 1)
            self.assertIn("the collector refused the sign-in: HTTP 403 forbidden", err)
            self.assertIn("If GitHub sign-in is invite-only", err)
            self.assertIn("use the invited GitHub account", err)
            self.assertNotIn("--endpoint URL is required", err)
        self.assertFalse(self.push.exists())
        self.assertNotIn(("GET", "/sessions", True), self.requests)

    def test_backs_off_after_a_timeout_and_a_503(self):
        receiver, url = self.fake_receiver()
        original = urllib.request.OpenerDirector.open
        polls = []

        def flaky_open(opener, request, *args, **kwargs):
            if request.full_url.endswith("/auth/token"):
                polls.append(1)
                if len(polls) == 2:
                    raise urllib.error.URLError(TimeoutError("timed out"))
                if len(polls) == 3:
                    headers = Message()
                    headers["X-Request-Id"] = "req-503"
                    body = b'{"error": {"code": "unavailable", "request_id": "req-503", "retry_after": 30}}'
                    raise urllib.error.HTTPError(
                        request.full_url, 503, "Service Unavailable", headers, io.BytesIO(body),
                    )
            return original(opener, request, *args, **kwargs)

        with mock.patch.object(urllib.request.OpenerDirector, "open", flaky_open):
            code, out, err, fake = self.sign_in(receiver, url, "--yes", approve_at=4)
        self.assertEqual(code, 0, err)
        # Doubled after the timeout, then the receiver's retry_after.
        self.assertEqual(fake.sleeps, [5, 5, 10, 30])
        self.assertIn("Could not reach the collector (timed out", err)
        self.assertIn("trying again in 10 s.", err)
        self.assertIn("HTTP 503 unavailable (request ID req-503); trying again in 30 s.", err)
        self.assertNotIn("may have been approved", err)
        self.assertNotIn("may have made a key", err)

    def test_a_lost_key_answer_says_the_sign_in_may_have_been_approved(self):
        # The collector spends the code on the key, then its answer fails with
        # a 503; the retry then gets expired_token for the spent code.
        receiver, url = self.fake_receiver()
        original = urllib.request.OpenerDirector.open
        answers = []

        def losing_open(opener, request, *args, **kwargs):
            try:
                response = original(opener, request, *args, **kwargs)
            except urllib.error.HTTPError as exc:
                data = exc.read()
                exc.close()
                answers.append(json.loads(data)["error"]["code"])
                raise urllib.error.HTTPError(exc.url, exc.code, exc.msg, exc.headers, io.BytesIO(data)) from None
            if request.full_url.endswith("/auth/token") and "key" not in answers:
                response.read()
                response.close()
                answers.append("key")
                headers = Message()
                headers["X-Request-Id"] = "req-lost"
                body = b'{"error": {"code": "unavailable", "request_id": "req-lost"}}'
                raise urllib.error.HTTPError(request.full_url, 503, "Service Unavailable", headers, io.BytesIO(body))
            return response

        with mock.patch.object(urllib.request.OpenerDirector, "open", losing_open):
            code, out, err, fake = self.sign_in(receiver, url, "--yes", approve_at=2)
        self.assertEqual(code, 1)
        self.assertEqual(answers, ["authorization_pending", "key", "expired_token"])
        self.assertEqual(fake.sleeps, [5, 5, 10])
        self.assertTrue(err.endswith(
            "The collector answered HTTP 503 unavailable (request ID req-lost); trying again in 10 s.\n"
            + LOST + "Nothing was saved.\n" + MAYBE), err)
        self.assertNotIn("Approved.", out)
        self.assertNotIn("ast_", out + err)
        self.assertFalse(self.push.exists())

    def scripted_polls(self, *answers):
        """Answer the first POST /auth/token polls with *answers*, then let the receiver answer.

        Each answer is an exception to raise, a status (with the code
        unavailable), an error code (with 400), or a (status, code) pair,
        which can have a third item: more members for the answer.
        """
        original = urllib.request.OpenerDirector.open
        left = list(answers)

        def scripted_open(opener, request, *args, **kwargs):
            if request.full_url.endswith("/auth/token") and left:
                answer = left.pop(0)
                if isinstance(answer, BaseException):
                    raise answer
                more = {}
                if isinstance(answer, tuple):
                    status, code, *rest = answer
                    more = rest[0] if rest else {}
                else:
                    status, code = (answer, "unavailable") if isinstance(answer, int) else (400, answer)
                body = json.dumps({"error": {"code": code, "request_id": "req-1"}, **more}).encode()
                raise urllib.error.HTTPError(request.full_url, status, "Scripted", Message(), io.BytesIO(body))
            return original(opener, request, *args, **kwargs)

        return mock.patch.object(urllib.request.OpenerDirector, "open", scripted_open)

    def test_a_pending_answer_after_a_lost_one_keeps_only_the_revoke_line(self):
        # The code was still pending after the lost answer, so the approval did
        # not go through then. But a poll that timed out can still be served
        # after that and make a key, so login still says to revoke one.
        lost_answers = {"503": 503, "504": 504, "read timeout": TimeoutError("timed out")}
        for lost, answer in lost_answers.items():
            for between in ("authorization_pending", "slow_down"):
                with self.subTest(lost=lost, between=between):
                    receiver, url = self.fake_receiver()
                    with self.scripted_polls(answer, between, "expired_token"):
                        code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
                    self.assertEqual(code, 1)
                    self.assertTrue(err.endswith(
                        "Error: the code expired or was already used; run agent-strace login again.\n"
                        "Nothing was saved.\n" + MAYBE), err)
        # Without the pending answer, the 503 may have lost the key.
        receiver, url = self.fake_receiver()
        with self.scripted_polls(503, "expired_token"):
            code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
        self.assertEqual(code, 1)
        self.assertTrue(err.endswith(LOST + "Nothing was saved.\n" + MAYBE), err)

    def test_the_end_of_the_code_after_a_lost_answer_says_it_may_have_been_used(self):
        # Pending answers came after the timeout, so the code ran out, but the
        # timed-out poll may have been served since and used it.
        receiver, url = self.fake_receiver("no-expiry")
        fake = FakeTime(receiver, max_sleeps=900 // 5)
        with self.scripted_polls(TimeoutError("timed out"), "authorization_pending"):
            code, _out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 1)
        self.assertTrue(err.endswith(
            "Error: the code expired or was already used; run agent-strace login again.\n"
            "Nothing was saved.\n" + MAYBE), err)

    def test_expired_token_as_the_first_answer_says_the_code_expired(self):
        receiver, url = self.fake_receiver()
        with self.scripted_polls("expired_token"):
            code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
        self.assertEqual(code, 1)
        self.assertTrue(err.endswith(
            "Error: the code expired or was already used; run agent-strace login again.\n"
            "Nothing was saved.\n"), err)

    def test_a_reset_on_every_poll_says_an_answer_may_be_lost(self):
        receiver, url = self.fake_receiver()
        resets = [ConnectionResetError("Connection reset by peer")] * 10
        fake = FakeTime(receiver)
        with self.scripted_polls(*resets):
            code, _out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 1)
        # Doubled after each reset; the wait of 640 s would end after the code expires.
        self.assertEqual(fake.sleeps, [5, 10, 20, 40, 80, 160, 320])
        self.assertIn("Could not reach the collector (Connection reset by peer); trying again in 10 s.", err)
        self.assertTrue(err.endswith(LOST + "Nothing was saved.\n" + MAYBE), err)

    def test_a_read_timeout_on_every_poll_says_an_answer_may_be_lost(self):
        # A raw TimeoutError comes from reading the answer, after the poll was sent.
        receiver, url = self.fake_receiver()
        fake = FakeTime(receiver)
        with self.scripted_polls(*[TimeoutError("timed out")] * 10):
            code, _out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 1)
        self.assertEqual(fake.sleeps, [5, 10, 20, 40, 80, 160, 320])
        self.assertIn("Could not reach the collector (timed out); trying again in 10 s.", err)
        self.assertTrue(err.endswith(LOST + "Nothing was saved.\n" + MAYBE), err)

    def test_a_refused_connection_on_every_poll_means_the_code_expired(self):
        # urllib wraps a refused connection in URLError: the collector never got the poll.
        receiver, url = self.fake_receiver()
        fake = FakeTime(receiver)
        with self.scripted_polls(*[urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))] * 10):
            code, _out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 1)
        self.assertEqual(fake.sleeps, [5, 10, 20, 40, 80, 160, 320])
        self.assertTrue(err.endswith(
            "Error: the code expired before it was approved; run agent-strace login again.\n"
            "Nothing was saved.\n"), err)
        # Nor does a refused retry clear an earlier lost answer.
        receiver, url = self.fake_receiver()
        refused = urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
        with self.scripted_polls(503, refused, "expired_token"):
            code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
        self.assertTrue(err.endswith(LOST + "Nothing was saved.\n" + MAYBE), err)

    def test_a_429_changes_neither_note(self):
        # A 429 refused the poll, so the code was not spent then.
        expired = "Error: the code expired or was already used; run agent-strace login again.\nNothing was saved.\n"
        rate_limited = (429, "rate_limited")
        for polls, ending in (
            ((rate_limited, "expired_token"), expired),
            (("authorization_pending", rate_limited, "expired_token"), expired),
            # Nor does it clear a lost answer before it.
            ((503, rate_limited, "expired_token"), LOST + "Nothing was saved.\n" + MAYBE),
        ):
            with self.subTest(polls=polls):
                receiver, url = self.fake_receiver()
                with self.scripted_polls(*polls):
                    code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
                self.assertEqual(code, 1)
                self.assertIn("The collector answered HTTP 429 rate_limited; trying again in", err)
                self.assertTrue(err.endswith(ending), err)

    def test_ctrl_c_after_a_lost_answer_says_a_key_may_exist(self):
        receiver, url = self.fake_receiver()

        def on_sleep(number, seconds):
            if seconds == 10:
                raise KeyboardInterrupt  # during the wait after the 503

        # Pending, then the collector spends the code and its answer is a 503.
        with self.scripted_polls("authorization_pending", 503):
            code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver, on_sleep).clock())
        self.assertEqual(code, 130)
        self.assertIn("The collector answered HTTP 503 unavailable; trying again in 10 s.\n", err)
        self.assertTrue(err.endswith("Stopped. Nothing was saved.\n" + MAYBE), err)
        self.assertFalse(self.push.exists())

    def test_ctrl_c_while_a_poll_is_in_flight_says_a_key_may_exist(self):
        # The collector may still serve the poll that Ctrl-C cut off.
        receiver, url = self.fake_receiver()
        with self.scripted_polls("authorization_pending", KeyboardInterrupt()):
            code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
        self.assertEqual(code, 130)
        self.assertTrue(err.endswith("Stopped. Nothing was saved.\n" + MAYBE), err)
        self.assertFalse(self.push.exists())
        # Ctrl-C in the first wait comes before any poll, so no key can exist.
        receiver, url = self.fake_receiver()

        def on_sleep(number, seconds):
            if number == 1:
                raise KeyboardInterrupt

        with self.scripted_polls():
            code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver, on_sleep).clock())
        self.assertEqual(code, 130)
        self.assertTrue(err.endswith("Stopped. Nothing was saved.\n"), err)

    def interrupt_poll(self, target, name, poll=2):
        """Patch *target*.*name* to raise KeyboardInterrupt in this thread during poll *poll*.

        That is where a Ctrl-C would land. Return the patch, and the on_sleep
        for FakeTime that arms it in the wait before that poll.
        """
        original = getattr(target, name)
        armed = threading.Event()
        caller = threading.get_ident()

        def interrupted(*args, **kwargs):
            if armed.is_set() and threading.get_ident() == caller:
                armed.clear()
                raise KeyboardInterrupt
            return original(*args, **kwargs)

        def on_sleep(number, seconds):
            if number == poll:
                armed.set()

        return mock.patch.object(target, name, interrupted), on_sleep

    def test_ctrl_c_while_connecting_says_no_key_was_made(self):
        # As when a network that drops packets holds the connect: the poll
        # never reached the collector, so it changes neither note.
        for name, first, ending in (
            ("after a pending answer", (), ""),
            ("after a 429", ((429, "rate_limited"),), ""),
            # The 503's poll may have been served, so a key may exist anyway.
            ("after a 503", (503,), MAYBE),
        ):
            with self.subTest(name):
                receiver, url = self.fake_receiver()
                patch, on_sleep = self.interrupt_poll(socket, "create_connection")
                with self.scripted_polls(*first), patch:
                    code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver, on_sleep).clock())
                self.assertEqual(code, 130)
                self.assertTrue(err.endswith("Stopped. Nothing was saved.\n" + ending), err)
                self.assertFalse(self.push.exists())

    def test_ctrl_c_after_the_connection_opened_says_a_key_may_exist(self):
        # The poll may have reached the collector, which can still serve it.
        for name, target, attribute, first in (
            ("while sending", socket.socket, "sendall", ()),
            ("while sending, after a 429", socket.socket, "sendall", ((429, "rate_limited"),)),
            ("while waiting for the answer", socket.socket, "recv_into", ()),
            ("while reading the answer", http.client.HTTPResponse, "read", ()),
        ):
            with self.subTest(name):
                receiver, url = self.fake_receiver()
                patch, on_sleep = self.interrupt_poll(target, attribute)
                with self.scripted_polls(*first), patch:
                    code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver, on_sleep).clock())
                self.assertEqual(code, 130)
                self.assertTrue(err.endswith("Stopped. Nothing was saved.\n" + MAYBE), err)

    @unittest.skipUnless(hasattr(http.client, "HTTPSConnection"), "this Python has no ssl module")
    def test_ctrl_c_in_the_tls_handshake_or_a_proxy_tunnel_is_while_connecting(self):
        # HTTPSConnection.connect sets up a proxy tunnel and does the TLS
        # handshake before it sends any of the poll. After the handshake, the
        # poll is in flight. The fake receiver takes the TCP connection.
        import ssl

        receiver, _url = self.fake_receiver()
        endpoint = f"https://127.0.0.1:{receiver.port}"
        device = login.DeviceAnswer(
            device_code="d" * 43, user_code="WDJB-MJHT", verification_uri=endpoint + "/device",
            verification_uri_complete="", expires_in=900, interval=5,
        )
        direct = {"no_proxy": "*"}
        tunnel = {"https_proxy": f"http://127.0.0.1:{receiver.port}"}
        handshake_done = (ssl.SSLSocket, "do_handshake", lambda sock, *args: None)
        for name, proxies, target, attribute, more, key_may_exist in (
            ("in the TLS handshake", direct, ssl.SSLSocket, "do_handshake", (), False),
            ("in a proxy tunnel", tunnel, http.client.HTTPConnection, "_tunnel", (), False),
            ("while sending, after the handshake", direct, ssl.SSLSocket, "sendall", (handshake_done,), True),
        ):
            with self.subTest(name):
                # The proxy settings as login reads them, and nothing else.
                env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
                patch, on_sleep = self.interrupt_poll(target, attribute, poll=1)
                polling = login._Polling()
                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch.dict(os.environ, {**env, **proxies}, clear=True))
                    collector = login._Collector(endpoint)
                    for patched in more:
                        stack.enter_context(mock.patch.object(*patched))
                    stack.enter_context(patch)
                    with self.assertRaises(KeyboardInterrupt):
                        login.wait_for_key(collector, device, FakeTime(receiver, on_sleep).clock(),
                                           io.StringIO(), polling)
                self.assertIs(polling.key_may_exist, key_may_exist)

    def test_a_refusal_after_a_lost_answer_says_a_key_may_exist(self):
        for refusal, said in (("invalid_grant", "HTTP 400 invalid_grant"), ("invalid_request", "HTTP 400 invalid_request"),
                              ((401, "unauthorized"), "HTTP 401 unauthorized")):
            with self.subTest(refusal=refusal):
                receiver, url = self.fake_receiver()
                with self.scripted_polls(503, refusal):
                    code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
                self.assertEqual(code, 1)
                self.assertTrue(err.endswith(
                    f"Error: the collector refused the sign-in: {said}.\n"
                    "Nothing was saved.\n" + MAYBE), err)

    def test_an_unreachable_collector_after_a_lost_answer_says_a_key_may_exist(self):
        receiver, url = self.fake_receiver()
        with self.scripted_polls(503, http.client.BadStatusLine("HTTP/1.1 9x")):
            code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
        self.assertEqual(code, 1)
        self.assertIn("Error: could not reach the collector: ", err)
        self.assertTrue(err.endswith("Nothing was saved.\n" + MAYBE), err)

    def test_a_first_poll_without_an_answer_says_a_key_may_exist(self):
        # A bad status line can come after the collector served the poll.
        receiver, url = self.fake_receiver()
        with self.scripted_polls(http.client.BadStatusLine("HTTP/1.1 9x")):
            code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
        self.assertEqual(code, 1)
        self.assertIn("Error: could not reach the collector: ", err)
        self.assertNotIn("trying again", err)
        self.assertTrue(err.endswith("Nothing was saved.\n" + MAYBE), err)
        # A name that does not resolve is a URLError: the poll never left.
        receiver, url = self.fake_receiver()
        with self.scripted_polls(urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided"))):
            code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
        self.assertEqual(code, 1)
        self.assertTrue(err.endswith(
            "Error: could not reach the collector: [Errno 8] nodename nor servname provided.\n"
            "Nothing was saved.\n"), err)

    def test_a_key_answer_too_large_to_read_says_a_key_may_exist(self):
        # A 200 from POST /auth/token holds the key, even one login cannot read.
        code, out, err = self.login(start_echo(self, sign_in=True, status=200, token={"pad": "x" * 65536}), "--yes")
        self.assertEqual(code, 1)
        self.assertIn("Error: the collector's answer to POST /auth/token is over 64 KiB.", err)
        self.assertTrue(err.endswith("Nothing was saved.\n" + MAYBE), err)
        self.assertNotIn(("GET", "/sessions", True), self.requests)
        self.assertFalse(self.push.exists())
        # A 500, 502, 503 or 504 can come after the collector served the poll,
        # such as a proxy's error page. A refusal holds no key, however large.
        for status, code_sent, ending in (
            (500, "internal_error", MAYBE), (502, "unavailable", MAYBE), (503, "unavailable", MAYBE),
            (504, "unavailable", MAYBE), (429, "rate_limited", ""), (400, "invalid_grant", ""),
        ):
            with self.subTest(status=status):
                receiver, url = self.fake_receiver()
                with self.scripted_polls((status, code_sent, {"pad": "x" * 65536})):
                    code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
                self.assertEqual(code, 1)
                self.assertTrue(err.endswith(
                    "Error: the collector's answer to POST /auth/token is over 64 KiB.\nNothing was saved.\n"
                    + ending), err)

    def test_a_denial_after_a_lost_answer_says_no_key_was_made(self):
        # A denied code was never approved, so the lost answer held no key.
        receiver, url = self.fake_receiver()
        with self.scripted_polls(TimeoutError("timed out"), "access_denied"):
            code, _out, err = self.login(url, "--yes", clock=FakeTime(receiver).clock())
        self.assertEqual(code, 1)
        self.assertTrue(err.endswith(
            "Error: the sign-in was denied on the collector's page.\nNothing was saved.\n"), err)

    def test_a_sleep_past_the_expiry_after_a_503_says_an_answer_may_be_lost(self):
        receiver, url = self.fake_receiver("no-expiry")

        def on_sleep(number, seconds):
            return 1000 if number == 2 else None  # the machine slept through the retry wait

        fake = FakeTime(receiver, on_sleep)
        with self.scripted_polls(503):
            code, _out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 1)
        self.assertEqual(fake.sleeps, [5, 10])
        self.assertTrue(err.endswith(LOST + "Nothing was saved.\n" + MAYBE), err)

    def test_a_long_backoff_stops_at_expires_in(self):
        receiver, url = self.fake_receiver()
        original = urllib.request.OpenerDirector.open

        def timing_out_open(opener, request, *args, **kwargs):
            if request.full_url.endswith("/auth/token"):
                raise urllib.error.URLError(TimeoutError("timed out"))
            return original(opener, request, *args, **kwargs)

        fake = FakeTime(receiver)
        with mock.patch.object(urllib.request.OpenerDirector, "open", timing_out_open):
            code, out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 1)
        self.assertIn("Error: the code expired before it was approved; run agent-strace login again.", err)
        # A connect timeout is a URLError: the collector never got the poll.
        self.assertNotIn("may have made a key", err)
        # Doubled after each timeout. The next wait, 640 s, would end after
        # the code expires at 900 s, so login stops at 635 s.
        self.assertEqual(fake.sleeps, [5, 10, 20, 40, 80, 160, 320])
        self.assertEqual(fake.now, 635)
        # Each line names the wait login then sleeps.
        self.assertEqual(
            [line.rpartition("; ")[2] for line in err.splitlines() if line.startswith("Could not reach")],
            [f"trying again in {seconds} s." for seconds in (10, 20, 40, 80, 160, 320)]
            + ["the code expires before the next try."],
        )
        self.assertFalse(self.push.exists())

    def rate_limited_first_poll(self, retry_after):
        """Answer the first POST /auth/token with a 429 that asks for *retry_after* seconds."""
        original = urllib.request.OpenerDirector.open
        polls = []

        def rate_limited_open(opener, request, *args, **kwargs):
            if request.full_url.endswith("/auth/token"):
                polls.append(1)
                if len(polls) == 1:
                    headers = Message()
                    headers["X-Request-Id"] = "req-429"
                    body = json.dumps({"error": {
                        "code": "rate_limited", "request_id": "req-429", "retry_after": retry_after,
                    }}).encode()
                    raise urllib.error.HTTPError(
                        request.full_url, 429, "Too Many Requests", headers, io.BytesIO(body),
                    )
            return original(opener, request, *args, **kwargs)

        return mock.patch.object(urllib.request.OpenerDirector, "open", rate_limited_open)

    def test_a_retry_after_past_the_expiry_stops_before_the_wait(self):
        receiver, url = self.fake_receiver()
        fake = FakeTime(receiver)
        with self.rate_limited_first_poll(3600):
            code, out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 1)
        # The 3600 s wait would end after the code expires at 900 s, so login
        # stops at 5 s instead of sleeping it.
        self.assertEqual(fake.sleeps, [5])
        self.assertIn(
            "The collector answered HTTP 429 rate_limited (request ID req-429); the code expires before the next try.\n"
            "Error: the code expired before it was approved; run agent-strace login again.\n",
            err,
        )
        # A 429 refused the poll, so it cannot have spent the code.
        self.assertNotIn("may have made a key", err)
        self.assertFalse(self.push.exists())

    def test_the_interval_comes_back_after_a_long_retry_after(self):
        receiver, url = self.fake_receiver()
        with self.rate_limited_first_poll(600):
            # The poll at 605 s is pending; the user approves just after it.
            code, out, err, fake = self.sign_in(receiver, url, "--yes", approve_at=3)
        self.assertEqual(code, 0, err)
        # 600 s after the 429, then the interval again, not a wait that
        # ends after the code expires.
        self.assertEqual(fake.sleeps, [5, 600, 5])
        self.assertIn("HTTP 429 rate_limited (request ID req-429); trying again in 600 s.", err)
        self.assert_key_kept_private(self.saved()["key"], out, err)

    def test_a_sleep_that_overruns_the_expiry_stops_without_a_poll(self):
        receiver, url = self.fake_receiver("no-expiry")

        def on_sleep(number, seconds):
            if number == 2:
                return 1000  # the machine slept, and the wait ended at 1005 s
            return None

        fake = FakeTime(receiver, on_sleep)
        code, out, err = self.login(url, "--yes", clock=fake.clock())
        self.assertEqual(code, 1)
        self.assertIn("Error: the code expired before it was approved; run agent-strace login again.", err)
        # The poll at 5 s, and none after the code expired.
        self.assertEqual(fake.sleeps, [5, 5])
        self.assertEqual(self.requests.count(("POST", "/auth/token", False)), 1)
        self.assertFalse(self.push.exists())

    def test_ctrl_c_while_waiting(self):
        receiver, url = self.fake_receiver()

        def on_sleep(number, seconds):
            if number == 2:
                raise KeyboardInterrupt

        code, out, err = self.login(url, "--yes", clock=FakeTime(receiver, on_sleep).clock())
        self.assertEqual(code, 130)
        self.assertIn("Stopped. Nothing was saved.", err)
        # No answer was lost, so no key can have been made.
        self.assertNotIn("may have made a key", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(self.push.exists())
        # The lock is free again.
        with file_lock(self.push, timeout=0):
            pass

    def test_ctrl_c_during_the_write(self):
        url = f"http://127.0.0.1:{start_server(self)}"
        write = login._write_push_file

        def write_then_interrupt(path, data):
            write(path, data)
            raise KeyboardInterrupt

        def interrupt_before_the_rename(source, target):
            raise KeyboardInterrupt

        with mock.patch.object(login, "_write_push_file", write_then_interrupt):
            code, out, err = self.login(url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0)
        self.assertIn(f"Stopped after the key was saved in {self.push}.\n", err)
        self.assertNotIn("Nothing was saved", err)
        self.assertEqual(self.saved()["key"], CREDENTIAL)
        before = self.push.read_bytes()
        with mock.patch.object(fileutil, "_replace", interrupt_before_the_rename):
            code, out, err = self.login(url, "--machine-name", "other", "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 130)
        self.assertIn("Stopped. Nothing was saved.\n", err)
        self.assertEqual(self.push.read_bytes(), before)

    def test_ctrl_c_after_approval_names_the_unsaved_key(self):
        receiver, url = self.fake_receiver()
        code, out, err, _ = self.sign_in(receiver, url, interrupt_after=0)
        self.assertEqual(code, 130)
        self.assertIn("Stopped. Nothing was saved.", err)
        self.assertIn("The collector made a key for this sign-in; it works there until it is revoked.", err)
        self.assertFalse(self.push.exists())

    def test_refuses_a_key_that_is_not_the_collectors_own(self):
        receiver, url = self.fake_receiver("provider-token")
        code, out, err, _ = self.sign_in(receiver, url, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("Error: the collector's key answer has no usable access_token.", err)
        self.assertIn("The collector may have made a key for this sign-in; if it lists one, revoke it there.", err)
        self.assertNotIn("it works there", err)
        self.assertFalse(self.push.exists())
        self.assertNotIn(("GET", "/sessions", True), self.requests)
        for key in receiver.keys - {CREDENTIAL}:
            self.assert_key_kept_private(key, out, err)

    def test_refuses_a_key_answer_without_a_usable_key_id_or_bearer_type(self):
        for name, token, message in (
            ("no key_id", {"key_id": None}, "has no usable key_id"),
            ("long key_id", {"key_id": "k" * 129}, "has no usable key_id"),
            ("spaced key_id", {"key_id": "key 1"}, "has no usable key_id"),
            ("bidi key_id", {"key_id": "key\u202e1"}, "has no usable key_id"),
            ("other type", {"token_type": "mac"}, "is not a Bearer key"),
        ):
            with self.subTest(case=name):
                self.requests.clear()
                code, out, err = self.login(start_echo(self, sign_in=True, token=token), "--yes")
                self.assertEqual(code, 1)
                self.assertIn(f"Error: the collector's key answer {message}.", err)
                self.assertNotIn(("GET", "/sessions", True), self.requests)
                self.assertNotIn(ECHO_KEY, out + err)
                self.assertFalse(self.push.exists())
        receiver, url = self.fake_receiver("key-id-line-break")
        code, out, err, _ = self.sign_in(receiver, url, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("Error: the collector's key answer has no usable key_id.", err)
        # The longest key_id the contract allows is saved.
        code, out, err = self.login(start_echo(self, sign_in=True, status=200, token={"key_id": "k" * 128}), "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved()["key_id"], "k" * 128)

    def test_refuses_a_key_from_sign_in_that_push_would_not_send(self):
        code, out, err = self.login(
            start_echo(self, sign_in=True, status=200, token={"access_token": "ast_short1"}), "--yes")
        self.assertEqual(code, 1)
        self.assertIn("Error: the collector's key is shorter than 16 characters, which push does not send.", err)
        self.assertIn("The collector may have made a key for this sign-in; if it lists one, revoke it there.", err)
        self.assertNotIn(("GET", "/sessions", True), self.requests)
        self.assertFalse(self.push.exists())
        # A key of 16 characters is long enough.
        key = "ast_" + "k" * 12
        code, out, err = self.login(start_echo(self, sign_in=True, status=200, token={"access_token": key}), "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved()["key"], key)

    def test_says_what_happened_to_the_key_sign_in_made(self):
        for status, message in (
            (401, "The collector refused the key it made for this sign-in; if it still lists it, revoke it there."),
            (500, "The collector made a key for this sign-in; it works there until it is revoked."),
        ):
            with self.subTest(status=status):
                code, out, err = self.login(start_echo(self, sign_in=True, status=status), "--yes")
                self.assertEqual(code, 1)
                self.assertEqual(err.splitlines()[-2:], ["Nothing was saved.", message])
                self.assertFalse(self.push.exists())
        # A pasted key was not made for this sign-in, so nothing is said of it.
        code, out, err = self.login(start_echo(self, status=401), "--yes", secret=lambda p: "pasted.Key-42-0000")
        self.assertEqual(code, 1)
        self.assertEqual(err.splitlines()[-1], "Nothing was saved.")

    def test_refuses_a_sign_in_answer_it_cannot_show_safely(self):
        good = {
            "device_code": "d" * 43, "user_code": "WDJB-MJHT",
            "verification_uri": "https://collector.example/device",
            "expires_in": 900, "interval": 5,
        }
        cases = {
            "javascript": {"verification_uri": "javascript:alert(1)"},
            "plain http": {"verification_uri": "http://collector.example/device"},
            "escape code": {"verification_uri": "https://collector.example/\x1b[2J"},
            "user info": {"verification_uri": "https://collector.example@evil.example/"},
            "bidi user code": {"user_code": "WDJB\u202eMJHT"},
            "tab in user code": {"user_code": "WDJB\tMJHT"},
            "blank user code": {"user_code": "   "},
            "long user code": {"user_code": "W" * 65},
            "bad complete": {"verification_uri_complete": "https://x/\nForged line"},
            "no interval": {"interval": None},
            "boolean expiry": {"expires_in": True},
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                self.requests.clear()
                url = start_stub(self, 200, {**good, **change})
                code, out, err = self.login(url, "--yes")
                self.assertEqual(code, 1)
                self.assertIn("the collector's sign-in answer has no usable", err)
                for value in change.values():
                    if isinstance(value, str) and value.strip():
                        self.assertNotIn(value, out + err)
                self.assertEqual(self.requests, SIGN_IN_REQUESTS)
                self.assertFalse(self.push.exists())

    def test_a_user_code_may_hold_a_space(self):
        page = {"device_code": "d" * 43, "verification_uri": "https://receiver.example/device",
                "expires_in": 900, "interval": 5}
        for code in ("WDJB MJHT", "W" * 64, "A"):
            with self.subTest(code=code):
                self.assertEqual(login._device_answer({**page, "user_code": code}).user_code, code)

    def test_a_loopback_page_may_be_plain_http(self):
        page = {
            "device_code": "d" * 43, "user_code": "WDJB-MJHT",
            "verification_uri": "http://127.0.0.1:8080/device", "expires_in": 900, "interval": 5,
        }
        for host in ("127.0.0.1:8080", "localhost", "LOCALHOST", "[::1]:9"):
            with self.subTest(host=host):
                uri = f"http://{host}/device"
                self.assertEqual(login._device_answer({**page, "verification_uri": uri}).verification_uri, uri)
        for host in (
            "127.evil.example", "localhost.evil.example", "localhost:8080@evil.example",
            "127.0.0.2", "[::ffff:127.0.0.1]", "0.0.0.0",
        ):
            with self.subTest(host=host), self.assertRaises(login.LoginError):
                login._device_answer({**page, "verification_uri": f"http://{host}/device"})

    def test_no_hostile_page_is_shown(self):
        page = {"device_code": "d" * 43, "user_code": "WDJB-MJHT",
                "verification_uri": "https://receiver.example/device", "expires_in": 900, "interval": 5}
        with mock.patch.object(urllib.parse, "_check_bracketed_netloc", lambda netloc: None, create=True):
            for uri in ("http://[::1]evil.example/", "http://[::1].evil.example:8080/"):
                for name in ("verification_uri", "verification_uri_complete"):
                    with self.subTest(uri=uri, field=name), self.assertRaises(login.LoginError):
                        login._device_answer({**page, name: uri})

    def test_does_not_follow_a_redirect(self):
        url = start_stub(self, 302, None, {"Location": "https://elsewhere.example/auth/device"})
        code, out, err = self.login(url, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("HTTP 302 (redirects are not followed; give the final URL with --endpoint)", err)
        self.assertEqual(self.requests, SIGN_IN_REQUESTS)

    def test_an_answer_over_64_kib_is_refused(self):
        code, out, err = self.login(start_stub(self, 200, {"pad": "x" * 65536}), "--yes")
        self.assertIn("the collector's answer to POST /auth/device is over 64 KiB", err)


class TestKeyFallback(LoginCase):
    def test_401_from_agent_strace_server_asks_for_a_key(self):
        url = f"http://127.0.0.1:{start_server(self)}"
        prompts = []
        code, out, err = self.login(
            url, "--yes", secret=lambda prompt: prompts.append(prompt) or CREDENTIAL,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(prompts, ["Key (not shown): "])
        self.assertIn(
            f"{url} does not offer sign-in. Give a key it accepts, such as one from "
            "agent-strace server keygen.\n", out,
        )
        data = self.saved()
        self.assertEqual(data["key"], CREDENTIAL)
        self.assertNotIn("key_id", data)
        self.assertEqual(self.requests, [*SIGN_IN_REQUESTS, ("GET", "/sessions", True)])
        self.assert_key_kept_private(CREDENTIAL, out, err)

    def test_404_405_and_501_ask_for_a_key(self):
        cases = {
            404: f"http://127.0.0.1:{start_server(self, auth_key=None)}",
            405: start_stub(self, 405, {"error": {"code": "method_not_allowed", "request_id": "r"}}),
            501: start_stub(self, 501, {"error": "Unsupported method"}),
        }
        for status, url in cases.items():
            with self.subTest(status=status):
                self.requests.clear()
                self.push.unlink(missing_ok=True)
                code, out, err = self.login(url, "--yes", secret=lambda prompt: "pasted-key-0000001")
                self.assertEqual(code, 0, err)
                self.assertIn(
                    f"{url} does not offer sign-in (HTTP {status}). If it needs a key, give one it "
                    "accepts, such as one from agent-strace server keygen.\n", out,
                )
                self.assertEqual(self.saved()["key"], "pasted-key-0000001")
                self.assertEqual(self.requests, [*SIGN_IN_REQUESTS, ("GET", "/sessions", True)])

    def test_key_stdin_skips_sign_in(self):
        receiver, url = self.fake_receiver()
        server = f"http://127.0.0.1:{start_server(self)}"
        for name, endpoint in (("offers sign-in", url), ("agent-strace server", server)):
            with self.subTest(receiver=name):
                self.requests.clear()
                self.push.unlink(missing_ok=True)
                code, out, err = self.login(
                    endpoint, "--key-stdin", "--yes", stdin=CREDENTIAL + "\n",
                    secret=lambda prompt: self.fail("asked for a key"),
                )
                self.assertEqual(code, 0, err)
                self.assertEqual(self.saved()["key"], CREDENTIAL)
                self.assertEqual(self.requests, [("GET", "/sessions", True)])
                self.assert_key_kept_private(CREDENTIAL, out, err)
        self.assertEqual(receiver.codes, {})

    def test_key_stdin_refuses_a_terminal_and_a_bad_key(self):
        url = f"http://127.0.0.1:{start_server(self)}"
        for name, stdin, tty, message in (
            ("terminal", "", True, "--key-stdin reads a key piped to standard input"),
            ("empty", "\n", False, "no key on standard input"),
            ("space", "ast_a b\n", False, "the key must be printable ASCII without spaces"),
            ("control", "ast_a\x1bb\n", False, "the key must be printable ASCII without spaces"),
            ("short", "devkey12345\n", False, "the key is shorter than 16 characters, which push does not send; get a longer key from the collector"),
            ("15 characters", "k" * 15 + "\n", False, "the key is shorter than 16 characters, which push does not send; get a longer key from the collector"),
        ):
            with self.subTest(case=name):
                self.requests.clear()
                code, out, err = self.login(url, "--key-stdin", "--yes", stdin=stdin, tty=tty)
                self.assertEqual(code, 2)
                self.assertIn(message, err)
                self.assertEqual(self.requests, [])
                self.assertNotIn("a b", err)

    def test_the_key_rule_and_its_short_key_message_agree(self):
        for length in range(1, login.KEY_MIN_LENGTH + 3):
            key = "k" * length
            with self.subTest(length=length):
                self.assertEqual(bool(login._PASTED_KEY.fullmatch(key)), length >= login.KEY_MIN_LENGTH)
                if length < login.KEY_MIN_LENGTH:
                    self.assertIn(f"shorter than {login.KEY_MIN_LENGTH} characters", login._pasted_key_problem(key))

    def test_a_key_of_16_characters_is_saved(self):
        self.assertEqual(login.KEY_MIN_LENGTH, 16)
        url = f"http://127.0.0.1:{start_server(self, auth_key='k' * 16)}"
        code, _out, err = self.login(url, "--key-stdin", "--yes", stdin="k" * 16 + "\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved()["key"], "k" * 16)

    def test_a_refused_key_is_not_saved(self):
        url = f"http://127.0.0.1:{start_server(self)}"
        code, out, err = self.login(url, "--yes", secret=lambda prompt: "ast_wrong_key_0001")
        self.assertEqual(code, 1)
        self.assertRegex(err, r"Error: the collector refused the key: HTTP 401 unauthorized: .*\(request ID [0-9a-f]{32}\)\.")
        self.assertIn("Nothing was saved.", err)
        self.assertFalse(self.push.exists())
        self.assert_key_kept_private("ast_wrong_key_0001", out, err)

    def test_refuses_a_pasted_key_it_cannot_send(self):
        url = f"http://127.0.0.1:{start_server(self)}"
        for pasted, message in (
            ("", "no key given"),
            ("   ", "no key given"),
            ("ast_a b", "the key must be printable ASCII without spaces"),
            ("ast_a\x1bb", "the key must be printable ASCII without spaces"),
            ("ast_caf\u00e9", "the key must be printable ASCII without spaces"),
            ("a" * 4097, "the key must be printable ASCII without spaces"),
            ("devkey12345", "the key is shorter than 16 characters, which push does not send; get a longer key from the collector"),
            ("ast_" + "k" * 11, "the key is shorter than 16 characters, which push does not send; get a longer key from the collector"),
            # A short key with a space is a key login cannot send at all.
            ("short key", "the key must be printable ASCII without spaces"),
        ):
            with self.subTest(key=pasted[:12]):
                self.requests.clear()
                code, out, err = self.login(url, "--yes", secret=lambda prompt: pasted)
                self.assertEqual(code, 1)
                self.assertIn(f"Error: {message}.", err)
                self.assertEqual(self.requests, SIGN_IN_REQUESTS)
                if pasted.strip():
                    self.assertNotIn(pasted, out + err)
                self.assertFalse(self.push.exists())

    def test_end_of_input_at_the_key_prompt(self):
        url = start_stub(self, 404, {"error": {"code": "not_found", "request_id": "r"}})

        def end_of_input(prompt):
            raise EOFError

        code, out, err = self.login(url, "--yes", secret=end_of_input)
        self.assertEqual(code, 1)
        # The error starts on a line of its own, after the prompt.
        self.assertEqual(err, "\nError: no key given.\nNothing was saved.\n")
        self.assertFalse(self.push.exists())

    def test_ctrl_c_at_the_key_prompt(self):
        url = f"http://127.0.0.1:{start_server(self)}"

        def interrupted(prompt):
            raise KeyboardInterrupt

        code, out, err = self.login(url, "--yes", secret=interrupted)
        self.assertEqual(code, 130)
        self.assertIn("Stopped. Nothing was saved.", err)
        self.assertNotIn("made a key", err)
        self.assertFalse(self.push.exists())


class TestReceiverText(LoginCase):
    def test_a_key_the_collector_copies_back_is_never_printed(self):
        # A pasted key need not have the ast_ shape, so it is removed as given.
        for name, key, options in (
            ("pasted", "pasted.Key-42-0000", {"secret": lambda prompt: "pasted.Key-42-0000"}),
            ("--key-stdin", "pasted.Key-43-0000", {"stdin": "pasted.Key-43-0000\n"}),
            ("sign-in", ECHO_KEY, {}),
        ):
            for status in (401, 500):
                with self.subTest(path=name, status=status):
                    self.requests.clear()
                    url = start_echo(self, sign_in=name == "sign-in", status=status)
                    extra = ("--key-stdin",) if name == "--key-stdin" else ()
                    code, out, err = self.login(url, "--yes", *extra, **options)
                    self.assertEqual(code, 1)
                    self.assertEqual(self.requests[-1], ("GET", "/sessions", True))
                    self.assertNotIn(key, out + err)
                    self.assertNotIn(key.removeprefix("ast_"), out + err)
                    (line,) = [line for line in err.splitlines() if line.startswith("Error:")]
                    self.assertIn(f"HTTP {status} ", line)
                    # The escape characters are dropped; the rest of the text stays.
                    self.assertIn(": [31mgot Bearer [redacted][0m sent by [redacted]; xxx", line)
                    self.assertTrue(line.endswith("... (request ID [redacted])."), line)
                    self.assertLess(len(line), 300)
                    self.assertNotIn("\x1b", err)
                    self.assertNotIn("\\x1b", err)
                    self.assertFalse(self.push.exists())

    def test_receiver_text(self):
        self.assertEqual(login.receiver_text("a\x1b[2J\u202eb\n\tc  d"), "a[2Jb c d")
        self.assertEqual(login.receiver_text("ast_x1.y~z/+ and k1", {"k1"}), "[redacted] and [redacted]")
        # The cut comes after the key is removed, so no part of it is left.
        cut = login.receiver_text("x" * 195 + "secret-key", {"secret-key"})
        self.assertEqual(cut, "x" * 195 + "[r...")
        self.assertEqual(len(login.receiver_text("y" * 1000)), 200)


class TestExistingKey(LoginCase):
    def setUp(self):
        super().setUp()
        self.push.parent.mkdir(mode=0o700)
        self.old = {
            "version": 1, "endpoint": "https://old.example", "key": "ast_old_key",
            "machine_name": "laptop", "saved_at": 1, "projects": {},
        }
        self.push.write_text(json.dumps(self.old), encoding="utf-8")
        self.url = f"http://127.0.0.1:{start_server(self)}"

    def test_asks_before_replacing_and_keeps_it_on_no(self):
        before = self.push.read_bytes()
        for answer in ("n\n", "\n", ""):
            with self.subTest(answer=answer), no_network() as attempts:
                code, out, err = self.login(self.url, stdin=answer, secret=lambda p: CREDENTIAL)
                self.assertEqual(code, 1)
                self.assertIn(
                    f"This machine already has a key for https://old.example in {self.push}. "
                    "Replace it? [y/N] ", out,
                )
                self.assertIn("Kept the saved key. Nothing changed.", out)
                self.assertEqual(self.push.read_bytes(), before)
                self.assertEqual(attempts, [])
        self.assertEqual(self.requests, [])

    def test_replaces_on_yes_answer(self):
        code, out, err = self.login(self.url, stdin="y\n\n", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved()["key"], CREDENTIAL)
        self.assertNotIn("ast_old_key", out + err)

    def test_replaces_at_once_with_yes(self):
        code, out, err = self.login(self.url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        self.assertNotIn("Replace it?", out)
        self.assertEqual(self.saved()["key"], CREDENTIAL)

    def test_an_unreadable_file_is_replaced_only_after_asking(self):
        self.push.write_text("{not json", encoding="utf-8")
        code, out, err = self.login(self.url, stdin="n\n", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 1)
        self.assertIn(f"{self.push} cannot be read. Replace it? [y/N] ", out)
        self.assertEqual(self.push.read_text(encoding="utf-8"), "{not json")


@unittest.skipUnless(POSIX, "file modes are POSIX")
class TestPushFile(LoginCase):
    def setUp(self):
        super().setUp()
        self.url = f"http://127.0.0.1:{start_server(self)}"

    def test_file_is_0600_in_a_0700_directory(self):
        code, out, err = self.login(self.url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        self.assertEqual(stat.S_IMODE(self.push.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.push.parent.stat().st_mode), 0o700)

    def test_an_open_directory_is_set_to_0700(self):
        self.push.parent.mkdir()
        os.chmod(self.push.parent, 0o755)
        code, out, err = self.login(self.url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        self.assertEqual(stat.S_IMODE(self.push.parent.stat().st_mode), 0o700)

    def test_written_through_a_private_temporary_file_and_a_rename(self):
        self.push.parent.mkdir(mode=0o700)
        self.push.write_text('{"key": "ast_old_key", "endpoint": "https://old.example"}')
        before = self.push.read_bytes()
        staged = []

        def failing_replace(source, target):
            staged.append((Path(source).name, stat.S_IMODE(os.stat(source).st_mode),
                           json.loads(Path(source).read_text())["key"]))
            raise OSError("disk full")

        with mock.patch.object(fileutil, "_replace", failing_replace):
            code, out, err = self.login(self.url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 1)
        self.assertIn(f"Error: could not write {self.push}: disk full.", err)
        # The whole new file was in a 0600 sibling, never in push.json itself.
        (name, mode, key) = staged[0]
        self.assertTrue(name.startswith(".push.json."))
        self.assertEqual((mode, key), (0o600, CREDENTIAL))
        self.assertEqual(self.push.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.push.parent.iterdir()), ["push.json", "push.json.lock"])

    def test_refuses_a_symlinked_push_json(self):
        self.push.parent.mkdir(mode=0o700)
        target = self.root / "elsewhere.json"
        target.write_text("{}")
        self.push.symlink_to(target)
        code, out, err = self.login(self.url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 1)
        self.assertIn("refusing to read a symlinked", err)
        self.assertEqual(target.read_text(), "{}")
        self.assertEqual(self.requests, [])

    def test_refuses_a_symlinked_directory(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir(mode=0o755)
        self.push.parent.symlink_to(elsewhere)
        with no_network() as attempts:
            code, out, err = self.login("http://127.0.0.1:9", "--yes")
        self.assertEqual((code, attempts, list(elsewhere.iterdir())), (1, [], []))
        self.assertIn("refusing to write the key into a symlinked directory", err)

    def test_a_file_in_place_of_the_directory_stops_login(self):
        self.push.parent.write_text("not a directory")
        with no_network() as attempts:
            code, out, err = self.login(self.url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual((code, attempts, self.requests), (1, [], []))
        self.assertRegex(
            err, rf"^Error: could not use {re.escape(str(self.push.parent))}: .+\.\nNothing was saved\.\n$",
        )
        self.assertEqual(self.push.parent.read_text(), "not a directory")

    def test_a_symlinked_lock_stops_login_and_logout(self):
        self.push.parent.mkdir(mode=0o700)
        target = self.root / "elsewhere.lock"
        target.write_text("")
        (self.push.parent / "push.json.lock").symlink_to(target)
        could_not_lock = rf"^Error: could not lock {re.escape(str(self.push))}: .+\.\n"
        with no_network() as attempts:
            code, out, err = self.login(self.url, "--yes", secret=lambda p: CREDENTIAL)
            self.assertEqual(code, 1)
            self.assertRegex(err, could_not_lock + r"Nothing was saved\.\n$")
            self.assertFalse(self.push.exists())
            self.push.write_text('{"key": "ast_old_key"}')
            code, out, err = self.logout()
            self.assertEqual(code, 1)
            self.assertRegex(err, could_not_lock + "$")
        self.assertEqual((attempts, self.requests), ([], []))
        self.assertEqual(self.push.read_text(), '{"key": "ast_old_key"}')
        self.assertEqual(target.read_text(), "")


class TestLock(LoginCase):
    def hold_lock(self):
        self.push.parent.mkdir(mode=0o700, exist_ok=True)
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import sys\nfrom agent_trace.fileutil import file_lock\n"
             "with file_lock(sys.argv[1]):\n    print('locked', flush=True)\n    sys.stdin.read()\n",
             str(self.push)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env=without_telemetry({**os.environ, "PYTHONPATH": str(SRC_ROOT)}),
        )
        self.addCleanup(holder.wait, 30)
        self.addCleanup(holder.stdin.close)
        self.assertEqual(holder.stdout.readline(), "locked\n")

    def test_login_and_logout_stop_while_another_process_holds_the_lock(self):
        url = f"http://127.0.0.1:{start_server(self)}"
        self.hold_lock()
        busy = f"another agent-strace login or logout is using {self.push}"
        with mock.patch.object(login, "LOCK_TIMEOUT", 0.2):
            code, out, err = self.login(url, "--yes", secret=lambda p: CREDENTIAL)
            self.assertEqual(code, 1)
            self.assertIn(f"Error: {busy}; run agent-strace login again when it ends.", err)
            self.assertFalse(self.push.exists())
            self.push.write_text('{"key": "ast_old_key"}')
            code, out, err = self.logout()
            self.assertEqual(code, 1)
            self.assertIn(f"Error: {busy}; run agent-strace logout again when it ends.", err)
            self.assertEqual(self.push.read_text(), '{"key": "ast_old_key"}')
        self.assertEqual(self.requests, [])


class TestLogout(LoginCase):
    def setUp(self):
        super().setUp()
        self.url = f"http://127.0.0.1:{start_server(self)}"

    def test_removes_the_key_and_keeps_the_project_choices(self):
        code, out, err = self.login(self.url, stdin="1\n", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        with no_network() as attempts:
            code, out, err = self.logout()
        self.assertEqual(attempts, [])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, (
            f"Logged out: removed this machine's key for {self.url} from {self.push}.\n"
            "The project choices are kept.\n"
            "The collector accepts the key until it is revoked there.\n"
        ))
        self.assertEqual(self.saved(), {
            "version": 1,
            "projects": {self.app: {"upload": False}, self.tool: {"upload": True}},
        })
        if POSIX:
            self.assertEqual(stat.S_IMODE(self.push.stat().st_mode), 0o600)
        self.assert_key_kept_private(CREDENTIAL, out, err)
        # Logged out now.
        code, out, err = self.logout()
        self.assertEqual((code, out), (0, "Not logged in: this machine has no saved key.\n"))

    def test_names_the_key_id(self):
        receiver, url = self.fake_receiver()
        code, out, err, _ = self.sign_in(receiver, url, "--yes")
        self.assertEqual(code, 0, err)
        key_id = self.saved()["key_id"]
        code, out, err = self.logout()
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines()[-1], f"The collector accepts the key {key_id} until it is revoked there.")
        # A key_id outside the contract's rule is not shown.
        self.push.write_text(json.dumps({"version": 1, "key": "ast_old_key", "key_id": "key-1\x1b[2J"}))
        code, out, err = self.logout()
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines()[-1], "The collector accepts the key until it is revoked there.")

    def test_removes_the_file_when_nothing_else_is_kept(self):
        self.push.parent.mkdir(mode=0o700)
        self.push.write_text(json.dumps({"version": 1, "endpoint": self.url, "key": "ast_old_key"}))
        code, out, err = self.logout()
        self.assertEqual(code, 0, err)
        self.assertFalse(self.push.exists())
        self.assertNotIn("project choices", out)

    def test_removes_an_unreadable_file(self):
        self.push.parent.mkdir(mode=0o700)
        self.push.write_text("{not json")
        code, out, err = self.logout()
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines()[0], f"Logged out: removed this machine's key from {self.push}.")
        self.assertFalse(self.push.exists())

    @unittest.skipUnless(POSIX and os.geteuid() != 0, "needs POSIX modes and a user they apply to")
    def test_a_directory_it_cannot_read_is_an_error(self):
        self.push.parent.mkdir(mode=0o700)
        self.push.write_text(json.dumps({"version": 1, "endpoint": self.url, "key": "ast_old_key"}))
        os.chmod(self.push.parent, 0)
        self.addCleanup(os.chmod, self.push.parent, 0o700)
        with no_network() as attempts:
            logout = self.logout()
            login_result = self.login(self.url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual((attempts, self.requests), ([], []))
        code, out, err = logout
        self.assertEqual((code, out), (1, ""))
        self.assertRegex(err, rf"^Error: could not read {re.escape(str(self.push))}: .*Permission denied.*\.\n$")
        code, out, err = login_result
        self.assertEqual(code, 1)
        self.assertRegex(err, rf"^Error: could not lock {re.escape(str(self.push))}: .*Permission denied")
        os.chmod(self.push.parent, 0o700)
        self.assertEqual(json.loads(self.push.read_text())["key"], "ast_old_key")

    def test_not_logged_in_creates_nothing(self):
        code, out, err = self.logout()
        self.assertEqual((code, out, err), (0, "Not logged in: this machine has no saved key.\n", ""))
        self.assertFalse(self.push.parent.exists())


class TestStatus(LoginCase):
    """login --status says what push.json holds, without the key, and changes nothing."""

    def status(self, *extra):
        return self.run_command(["login", "--status", *extra])

    def home_files(self) -> dict:
        """Map each path under HOME to its mode and bytes, or "link" or "dir"."""
        files = {}
        for path in sorted(self.home.rglob("*")):
            name = path.relative_to(self.home).as_posix()
            if path.is_symlink():
                files[name] = "link"
            elif path.is_dir():
                files[name] = ("dir", stat.S_IMODE(path.stat().st_mode))
            else:
                files[name] = (stat.S_IMODE(path.stat().st_mode), path.read_bytes())
        return files

    def write_push(self, data) -> None:
        self.push.parent.mkdir(mode=0o700, exist_ok=True)
        text = data if isinstance(data, str) else json.dumps(data)
        self.push.write_text(text, encoding="utf-8")

    def test_not_logged_in_creates_nothing(self):
        with no_network() as attempts:
            code, out, err = self.status()
        self.assertEqual((code, out, err), (0, "Not logged in: this machine has no saved key.\n", ""))
        self.assertEqual(attempts, [])
        self.assertFalse(self.push.parent.exists())

    def test_names_the_collector_and_key_id_but_not_the_key(self):
        receiver, url = self.fake_receiver()
        code, out, err, _ = self.sign_in(receiver, url, "--yes")
        self.assertEqual(code, 0, err)
        saved = self.saved()
        before = self.home_files()
        with no_network() as attempts:
            code, out, err = self.status()
        self.assertEqual((code, err, attempts), (0, "", []))
        self.assertEqual(
            out, f"Logged in: this machine has the key {saved['key_id']} for {url} in {self.push}.\n",
        )
        self.assert_key_kept_private(saved["key"], out, err)
        self.assertEqual(self.home_files(), before)

    def test_a_key_push_does_not_send_is_named_as_one(self):
        # An older login saved a key of any length; push sends none under 16.
        logged_in = f"Logged in: this machine has a key for https://collector.example in {self.push}.\n"
        short = ("The key is shorter than 16 characters, which push does not send; "
                 "get a longer key from the collector, then run agent-strace login again.\n")
        for key, said in (("devkey12345", short), ("k" * 15, short), ("k" * 16, ""), ("ast_" + "c0" * 16, "")):
            with self.subTest(length=len(key)):
                self.write_push({"version": 1, "endpoint": "https://collector.example", "key": key})
                with no_network() as attempts:
                    code, out, err = self.status()
                self.assertEqual((code, out, err, attempts), (0, logged_in + said, "", []))
                self.assertNotIn(key, out)

    def test_takes_no_lock_and_writes_nothing(self):
        self.write_push({"version": 1, "endpoint": "https://collector.example", "key": "ast_old_key_000001"})
        before = self.home_files()
        code, out, err = self.status()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            out, f"Logged in: this machine has a key for https://collector.example in {self.push}.\n",
        )
        # No push.json.lock beside it, and push.json as it was.
        self.assertEqual(self.home_files(), before)

    def test_a_key_id_or_endpoint_login_would_not_take_is_not_shown(self):
        base = "https://collector.example/"
        for endpoint in (
            base + "\x1b[2J",
            base + "a" * (login.ENDPOINT_LIMIT - len(base) + 1),
            base + "a" * (login.ENDPOINT_LIMIT - len(base) + 1) + "/",
            "https://" + "a" * 5_000_000 + ".example",
            "javascript:alert(1)",
            "ftp://collector.example",
            "https://user@collector.example",
            42,
        ):
            with self.subTest(endpoint=repr(endpoint)[:40]):
                self.write_push({
                    "version": 1, "endpoint": endpoint, "key": "ast_old_key_000001", "key_id": "key-1\x1b[2J",
                })
                code, out, err = self.status()
                self.assertEqual(
                    (code, out, err), (0, f"Logged in: this machine has a key in {self.push}.\n", ""),
                )

    def test_a_key_id_that_holds_the_key_or_key_shaped_text_is_not_shown(self):
        revoke = "The collector accepts the key until it is revoked there.\n"
        # CREDENTIAL's value, written out: CodeQL takes the CREDENTIAL name
        # for a password, and this test stores it in push.json.
        signed_in = "ast_" + "c0" * 16
        for key, key_id in (
            (signed_in, signed_in),
            ("ast_old_key", "ast_0000other0000"),
            ("ast_old_key", "key-ast_x"),
            ("plainkey", "plainkey"),
            # The key inside a longer key_id.
            ("plainkey", "id-plainkey-2"),
        ):
            with self.subTest(key_id=key_id):
                self.write_push({
                    "version": 1, "endpoint": "https://collector.example", "key": key, "key_id": key_id,
                })
                with no_network() as attempts:
                    status = self.status()
                    logout = self.logout()
                self.assertEqual(attempts, [])
                code, out, err = status
                self.assertEqual((code, err), (0, ""))
                self.assertIn("has a key for https://collector.example", out)
                code, out, err = logout
                self.assertEqual((code, err), (0, ""))
                self.assertTrue(out.endswith(revoke), out)
                for text in (status[1], logout[1]):
                    self.assertNotIn(key_id, text)
                    self.assertNotIn(key, text)
                    self.assertIsNone(login._KEY_SHAPE.search(text), text)
        # An empty key is in every string, so it hides no key_id.
        self.assertEqual(login._saved_key_names({"key": "", "key_id": "key-1"}), ("", "key-1"))

    def test_a_sign_in_answer_whose_key_id_is_the_key_is_never_shown(self):
        url = start_echo(self, sign_in=True, status=200, token={"key_id": ECHO_KEY})
        code, out, err = self.login(url, "--yes")
        self.assertEqual(code, 0, err)
        # It is saved as the collector sent it: push.json holds the key anyway.
        self.assertEqual((self.saved()["key"], self.saved()["key_id"]), (ECHO_KEY, ECHO_KEY))
        status = self.status()
        logout = self.logout()
        self.assertEqual(status, (0, f"Logged in: this machine has a key for {url} in {self.push}.\n", ""))
        self.assertEqual(logout[0], 0, logout[2])
        self.assertTrue(logout[1].endswith("The collector accepts the key until it is revoked there.\n"))
        for text in (out, err, *status[1:], *logout[1:]):
            self.assertNotIn(ECHO_KEY, text)
            self.assertIsNone(login._KEY_SHAPE.search(text), text)

    def test_a_usable_endpoint_is_shown_whole_and_inert(self):
        base = "https://collector.example/"
        at_limit = base + "a" * (login.ENDPOINT_LIMIT - len(base))
        # validate_collector_endpoint refuses characters below 32, not DEL.
        # An endpoint is shown as login saves it, without a trailing "/", so
        # the limit is on that form.
        for endpoint, shown in (
            (at_limit, at_limit), (at_limit + "/", at_limit), (at_limit + "/" * 5000, at_limit),
            (base, base.rstrip("/")), (base + "a\x7fb", base + "a\\x7fb"),
        ):
            with self.subTest(endpoint=repr(endpoint)[:40]):
                self.write_push({"version": 1, "endpoint": endpoint, "key": "ast_old_key_000001"})
                code, out, err = self.status()
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(out, f"Logged in: this machine has a key for {shown} in {self.push}.\n")

    def test_logout_and_the_replace_question_use_the_same_endpoint_rule(self):
        self.write_push({"version": 1, "endpoint": "https://" + "a" * 5_000_000 + ".example",
                         "key": "ast_old_key"})
        with no_network() as attempts:
            code, out, err = self.login("http://127.0.0.1:9", stdin="n\n")
            self.assertEqual(code, 1, err)
            self.assertIn(f"This machine already has a key in {self.push}. Replace it? [y/N] ", out)
            code, out, err = self.logout()
        self.assertEqual(attempts, [])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines()[0], f"Logged out: removed this machine's key from {self.push}.")

    def test_login_refuses_an_endpoint_over_the_limit(self):
        endpoint = "https://collector.example/" + "a" * login.ENDPOINT_LIMIT
        with no_network() as attempts:
            code, out, err = self.login(endpoint)
        self.assertEqual(attempts, [])
        self.assertEqual(
            (code, out, err), (2, "", f"Error: --endpoint must be at most {login.ENDPOINT_LIMIT} characters.\n"),
        )

    def test_the_limit_is_on_the_endpoint_without_its_trailing_slash(self):
        base = "https://collector.example/"
        at_limit = base + "a" * (login.ENDPOINT_LIMIT - len(base))
        with no_network() as attempts:
            refused = self.login(at_limit + "a/")
        self.assertEqual(attempts, [])
        self.assertEqual(
            refused, (2, "", f"Error: --endpoint must be at most {login.ENDPOINT_LIMIT} characters.\n"),
        )
        # 2049 characters with the "/", and 2048 as login saves it: login goes
        # on to the collector, which no_network refuses.
        with no_network() as attempts:
            code, out, err = self.login(at_limit + "/")
        self.assertEqual(code, 1, err)
        self.assertNotIn("must be at most", err)
        self.assertNotEqual(attempts, [])

    def test_a_key_that_is_not_a_non_empty_string_is_no_key(self):
        url = f"http://127.0.0.1:{start_server(self)}"
        status = (
            f"Not logged in: the key in {self.push} is not usable.\n"
            "Run agent-strace logout to remove it.\n"
        )
        logged_out = (
            f"Logged out: removed an unusable key from {self.push}.\n"
            "The project choices are kept.\n"
            "It was not a usable key, so there is nothing to revoke.\n"
        )
        projects = {self.app: {"upload": False}}
        for key in ("", 0, 123, True, False, None, ["ast_old_key"], {"key": "ast_old_key"}):
            with self.subTest(key=key):
                saved = {"version": 1, "endpoint": url, "key": key, "key_id": "key-1", "projects": projects}
                self.write_push(saved)
                with no_network() as attempts:
                    self.assertEqual(self.status(), (0, status, ""))
                    # logout removes the key, as it removes a usable one,
                    # and keeps the project choices.
                    self.assertEqual(self.logout(), (0, logged_out, ""))
                self.assertEqual(attempts, [])
                self.assertEqual(self.saved(), {"version": 1, "projects": projects})
                # login replaces such a key without asking. Enter keeps the
                # project list as shown.
                self.write_push(saved)
                code, out, err = self.login(url, stdin="\n", secret=lambda prompt: CREDENTIAL)
                self.assertEqual(code, 0, err)
                self.assertNotIn("Replace it?", out)
                self.assertEqual(self.saved()["key"], CREDENTIAL)
                self.assertEqual(self.saved()["projects"][self.app], {"upload": False})
                self.push.unlink()

    def test_logout_removes_a_file_with_an_unusable_key_and_nothing_to_keep(self):
        self.write_push({"version": 1, "endpoint": "https://collector.example", "key": 123})
        self.assertEqual(self.logout(), (0, (
            f"Logged out: removed an unusable key from {self.push}.\n"
            "It was not a usable key, so there is nothing to revoke.\n"
        ), ""))
        self.assertFalse(self.push.exists())

    @unittest.skipUnless(POSIX, "a file name with a control character needs POSIX")
    def test_the_path_is_shown_inert(self):
        home = self.root / "home\x1b[2J"
        push = home / ".agent-strace" / "push.json"
        push.parent.mkdir(parents=True, mode=0o700)
        push.write_text(json.dumps({"version": 1, "key": "ast_old_key_000001"}), encoding="utf-8")
        shown = str(push).replace(chr(27), chr(92) + "x1b")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            code, out, err = self.status()
            self.assertEqual((code, out, err), (0, f"Logged in: this machine has a key in {shown}.\n", ""))
            # The lines for a key that is not usable show it inert too.
            push.write_text(json.dumps({"version": 1, "key": 123}), encoding="utf-8")
            self.assertEqual(self.status(), (0, (
                f"Not logged in: the key in {shown} is not usable.\n"
                "Run agent-strace logout to remove it.\n"
            ), ""))
            self.assertEqual(self.logout(), (0, (
                f"Logged out: removed an unusable key from {shown}.\n"
                "It was not a usable key, so there is nothing to revoke.\n"
            ), ""))
        self.assertFalse(push.exists())

    def test_a_file_gone_before_the_read_is_not_logged_in(self):
        """push.json is removed between the lstat and the read."""
        self.write_push({"version": 1, "key": "ast_old_key"})
        not_logged_in = (0, "Not logged in: this machine has no saved key.\n", "")
        with mock.patch.object(login, "read_push_file", return_value=None):
            self.assertEqual(self.status(), not_logged_in)
            self.assertEqual(self.logout(), not_logged_in)

    def test_project_choices_without_a_key_are_not_logged_in(self):
        self.write_push({"version": 1, "projects": {self.app: {"upload": True}}})
        before = self.push.read_bytes()
        not_logged_in = (0, "Not logged in: this machine has no saved key.\n", "")
        self.assertEqual(self.status(), not_logged_in)
        # Without a key field, logout leaves the file as it is.
        self.assertEqual(self.logout(), not_logged_in)
        self.assertEqual(self.push.read_bytes(), before)

    def test_an_unreadable_file_is_an_error(self):
        self.write_push("{not json")
        before = self.home_files()
        code, out, err = self.status()
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, f"Error: {self.push} cannot be read.\n")
        self.assertEqual(self.home_files(), before)

    @unittest.skipUnless(POSIX, "symlinks need privileges on Windows")
    def test_a_symlinked_file_or_directory_is_refused(self):
        target = self.root / "elsewhere" / "push.json"
        target.parent.mkdir()
        target.write_text(json.dumps({"version": 1, "key": "ast_old_key"}), encoding="utf-8")
        self.push.parent.mkdir(mode=0o700)
        self.push.symlink_to(target)
        code, out, err = self.status()
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, f"Error: refusing to read a symlinked {self.push}.\n")
        self.push.unlink()
        self.push.parent.rmdir()
        self.push.parent.symlink_to(target.parent)
        code, out, err = self.status()
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, f"Error: refusing to read a symlinked {self.push.parent}.\n")
        self.assertEqual(sorted(path.name for path in target.parent.iterdir()), ["push.json"])

    @unittest.skipUnless(POSIX and os.geteuid() != 0, "needs POSIX modes and a user they apply to")
    def test_a_directory_it_cannot_read_is_an_error(self):
        self.write_push({"version": 1, "key": "ast_old_key"})
        os.chmod(self.push.parent, 0)
        self.addCleanup(os.chmod, self.push.parent, 0o700)
        code, out, err = self.status()
        self.assertEqual((code, out), (1, ""))
        self.assertRegex(err, rf"^Error: could not read {re.escape(str(self.push))}: .*Permission denied.*\.\n$")

    def test_refuses_the_other_options(self):
        url = "http://127.0.0.1:9"
        for extra in (
            ("--endpoint", url), ("--endpoint", ""), ("--machine-name", "work-laptop"),
            ("--key-stdin",), ("--yes",), ("--allow-insecure-http",),
        ):
            with self.subTest(option=extra), no_network() as attempts:
                code, out, err = self.status(*extra)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err, f"Error: --status cannot be used with {extra[0]}.\n")
                self.assertEqual(attempts, [])
        self.assertFalse(self.push.parent.exists())


class TestNotARegularFile(LoginCase):
    """A push.json that is a FIFO or a directory, or JSON nested too deep,
    ends login, logout and login --status without a hang or a traceback,
    and leaves the lock free."""

    URL = "http://127.0.0.1:9"

    def refused(self) -> str:
        return f"Error: refusing to read {self.push}: not a regular file.\n"

    def lock_file(self) -> Path:
        return fileutil.lock_path_for(self.push)

    def assert_lock_free(self):
        with file_lock(self.push, timeout=1):
            pass

    # Calls read_push_file on each path while lstat says it is a regular
    # file, as if each was put there between the lstat and the open.
    CHANGED_AFTER_LSTAT = (
        "import json, os, stat, sys\n"
        "from pathlib import Path\n"
        "from unittest import mock\n"
        "from agent_trace import login\n"
        "paths, real = set(sys.argv[1:]), os.lstat\n"
        "def lstat(path, *args, **kwargs):\n"
        "    if os.fspath(path) in paths:\n"
        "        return os.stat_result((stat.S_IFREG | 0o600,) + (0,) * 9)\n"
        "    return real(path, *args, **kwargs)\n"
        "results = []\n"
        "with mock.patch.object(os, 'lstat', lstat):\n"
        "    for path in sys.argv[1:]:\n"
        "        try:\n"
        "            results.append(['returned', login.read_push_file(Path(path))])\n"
        "        except login.LoginError as exc:\n"
        "            results.append(['LoginError', str(exc)])\n"
        "        except login._UnreadablePushFile:\n"
        "            results.append(['unreadable', ''])\n"
        "print(json.dumps(results))\n"
    )

    def child_env(self) -> dict:
        env = without_telemetry({
            key: value for key, value in os.environ.items()
            if not key.startswith("AGENT_STRACE_") and key != "AGENT_TRACE_DIR"
        })
        env.update({"PYTHONPATH": str(SRC_ROOT), "PYTHONIOENCODING": "utf-8"})
        return env

    def cli(self, *argv, stdin=""):
        """Run agent-strace in a child process, so a hang fails the test, not the suite."""
        return subprocess.run(
            [sys.executable, "-m", "agent_trace.entry", "--trace-dir", str(self.traces), *argv],
            input=stdin, capture_output=True, text=True, env=self.child_env(), timeout=30,
        )

    def test_each_is_refused_before_it_is_opened(self):
        """The lstat refuses each first, so the refusal holds where the open
        cannot tell: Windows has no O_NOFOLLOW and cannot open a directory."""
        self.push.parent.mkdir(mode=0o700)
        directory = self.push.parent / "directory"
        directory.mkdir()
        cases = {directory: f"refusing to read {directory}: not a regular file"}
        if POSIX:
            target = self.root / "target.json"
            target.write_text(json.dumps({"version": 1, "key": "ast_old_key"}), encoding="utf-8")
            fifo, link = self.push.parent / "fifo", self.push.parent / "link"
            os.mkfifo(fifo, 0o600)
            link.symlink_to(target)
            cases[fifo] = f"refusing to read {fifo}: not a regular file"
            cases[link] = f"refusing to read a symlinked {link}"
        def guarded(real):
            # Any open of a case fails the test, so an open that would block
            # on the FIFO cannot hang the suite.
            def guarded_open(path, *args, **kwargs):
                if isinstance(path, (str, os.PathLike)) and Path(path) in cases:
                    raise AssertionError(f"opened {path}")
                return real(path, *args, **kwargs)
            return guarded_open

        # Python 3.10's pathlib opens through its own reference to io.open,
        # so Path.open, which read_text calls, is guarded too.
        with mock.patch.object(login.os, "open", guarded(os.open)), \
                mock.patch("io.open", guarded(io.open)), mock.patch("builtins.open", guarded(io.open)), \
                mock.patch.object(Path, "open", guarded(Path.open)):
            for path, message in cases.items():
                with self.subTest(path=path.name):
                    with self.assertRaises(login.LoginError) as raised:
                        login.read_push_file(path)
                    self.assertEqual(str(raised.exception), message)

    @unittest.skipUnless(POSIX and hasattr(os, "mkfifo"), "FIFOs, O_NOFOLLOW and opening a directory are POSIX")
    def test_each_put_there_after_the_lstat_is_refused_by_the_open(self):
        """Runs in a child process, so an open that blocks on the FIFO fails
        the test instead of hanging the suite."""
        place = self.root / "place"
        place.mkdir(mode=0o700)
        target = self.root / "target.json"
        target.write_text(json.dumps({"version": 1, "key": "ast_old_key"}), encoding="utf-8")
        fifo, directory, link, missing = (place / name for name in ("fifo", "directory", "link", "missing"))
        os.mkfifo(fifo, 0o600)
        directory.mkdir()
        link.symlink_to(target)
        result = subprocess.run(
            [sys.executable, "-c", self.CHANGED_AFTER_LSTAT, *map(str, (fifo, directory, link, missing))],
            capture_output=True, text=True, env=self.child_env(), cwd=self.root, timeout=30,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), [
            ["LoginError", f"refusing to read {fifo}: not a regular file"],
            ["LoginError", f"refusing to read {directory}: not a regular file"],
            ["LoginError", f"refusing to read a symlinked {link}"],
            ["returned", None],
        ])

    @unittest.skipUnless(POSIX and hasattr(os, "mkfifo"), "FIFOs are POSIX")
    def test_a_fifo_stops_each_command_at_once(self):
        self.push.parent.mkdir(mode=0o700)
        os.mkfifo(self.push, 0o600)
        for argv, stdin, stderr in (
            (("login", "--status"), "", self.refused()),
            (("logout",), "", self.refused()),
            (("login", "--endpoint", self.URL, "--key-stdin", "--yes"), "ast_old_key_000001\n",
             self.refused() + "Nothing was saved.\n"),
        ):
            with self.subTest(command=" ".join(argv[:2])):
                result = self.cli(*argv, stdin=stdin)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", stderr))
                self.assertTrue(stat.S_ISFIFO(os.lstat(self.push).st_mode))
                if argv == ("login", "--status"):
                    self.assertFalse(self.lock_file().exists())
                self.assert_lock_free()

    def test_a_directory_stops_each_command(self):
        self.push.parent.mkdir(mode=0o700)
        self.push.mkdir()
        with no_network() as attempts:
            status = self.run_command(["login", "--status"])
            lock_made = self.lock_file().exists()
            logout = self.logout()
            self.assert_lock_free()
            login_result = self.login(self.URL, "--key-stdin", "--yes", stdin="ast_old_key_000001\n")
            self.assert_lock_free()
        self.assertEqual(attempts, [])
        self.assertEqual(status, (1, "", self.refused()))
        self.assertFalse(lock_made)
        self.assertEqual(logout, (1, "", self.refused()))
        self.assertEqual(login_result, (1, "", self.refused() + "Nothing was saved.\n"))
        self.assertTrue(self.push.is_dir())

    def test_json_nested_too_deep_is_an_unreadable_file(self):
        self.push.parent.mkdir(mode=0o700)
        self.push.write_text("[" * 200000, encoding="utf-8")
        with no_network() as attempts:
            status = self.run_command(["login", "--status"])
            asked = self.login(self.URL, stdin="n\n")
            self.assert_lock_free()
            logout = self.logout()
            self.assert_lock_free()
        self.assertEqual(attempts, [])
        self.assertEqual(status, (1, "", f"Error: {self.push} cannot be read.\n"))
        code, out, err = asked
        self.assertEqual(code, 1, err)
        self.assertIn(f"{self.push} cannot be read. Replace it? [y/N] ", out)
        self.assertIn("Kept the saved key. Nothing changed.\n", out)
        self.assertNotIn("Traceback", err)
        self.assertEqual(logout, (0, (
            f"Logged out: removed this machine's key from {self.push}.\n"
            "The collector accepts the key until it is revoked there.\n"
        ), ""))
        self.assertFalse(self.push.exists())


class TestNoNetwork(LoginCase):
    def test_no_command_here_connects_without_push_json(self):
        with no_network() as attempts:
            results = {
                "logout": self.logout(),
                "login without --endpoint": self.run_command(["login", "--yes"]),
                "bad machine name": self.login("http://127.0.0.1:9", "--machine-name", "a b"),
                "ftp endpoint": self.login("ftp://collector.example"),
                "plain http off loopback": self.login("http://collector.example"),
                "key on a terminal": self.login("http://127.0.0.1:9", "--key-stdin", tty=True),
            }
        self.assertEqual(attempts, [])
        self.assertEqual(self.requests, [])
        self.assertEqual(
            {name: code for name, (code, _, _) in results.items()},
            {"logout": 0, "login without --endpoint": 2, "bad machine name": 2,
             "ftp endpoint": 2, "plain http off loopback": 2, "key on a terminal": 2},
        )
        self.assertIn("Error: --endpoint URL is required.", results["login without --endpoint"][2])
        self.assertIn("--allow-insecure-http", results["plain http off loopback"][2])
        self.assertFalse(self.push.exists())

    def test_no_hostile_endpoint_is_reached(self):
        old_urlsplit = mock.patch.object(urllib.parse, "_check_bracketed_netloc", lambda netloc: None, create=True)
        with old_urlsplit, no_network() as attempts:
            for endpoint in ("http://[::1]evil.example", "http://[::1].evil.example:4317",
                             "http://localhost:8080@receiver.example", "http://localhost%2f@evil"):
                for flag in ((), ("--allow-insecure-http",)):
                    with self.subTest(endpoint=endpoint, flag=flag):
                        self.assertEqual(self.login(endpoint, "--yes", *flag)[0], 2)
        self.assertEqual(attempts, [])

    def test_an_http_endpoint_is_reached_without_a_proxy(self):
        proxy_requests = []

        class Proxy(_StubHandler):
            device = (200, {"device_code": "d" * 43, "user_code": "WDJB-MJHT",
                            "verification_uri": "http://127.0.0.1/device", "expires_in": 900,
                            "interval": 5}, {})

            def parse_request(self):
                ok = super().parse_request()
                proxy_requests.append((self.command, self.path, self.headers.get("Authorization")))
                return ok

        proxy = HTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            endpoint = f"http://127.0.0.1:{closed.getsockname()[1]}"
        address = f"http://127.0.0.1:{proxy.server_address[1]}"
        for name in ("no_proxy", "NO_PROXY", "all_proxy", "ALL_PROXY"):
            os.environ.pop(name, None)
        with mock.patch.dict(os.environ, {"http_proxy": address, "HTTP_PROXY": address}):
            for name, extra, options in (
                ("--key-stdin", ("--key-stdin",), {"stdin": CREDENTIAL + "\n"}),
                ("sign-in", (), {"secret": lambda prompt: CREDENTIAL}),
            ):
                with self.subTest(path=name):
                    code, out, err = self.login(endpoint, "--yes", *extra, **options)
                    self.assertEqual(code, 1)
                    self.assertIn("could not reach the collector", err)
                    self.assertFalse(self.push.exists())
            self.assertEqual(proxy_requests, [])
            # An https endpoint keeps the proxy environment, as the hooks do.
            (handler,) = [h for h in login._Collector("https://collector.example").opener.handlers
                          if isinstance(h, urllib.request.ProxyHandler)]
            self.assertEqual(handler.proxies.get("http"), address)

    def test_a_non_ascii_endpoint_is_refused(self):
        with no_network() as attempts:
            for endpoint in ("http://evil\u202e.example:4317", "https://b\u00fccher.example",
                             "http://127.0.0.1:9/\u00fc"):
                with self.subTest(endpoint=endpoint):
                    code, out, err = self.login(endpoint, "--yes", "--allow-insecure-http")
                    self.assertEqual(code, 2)
                    self.assertEqual(err, (
                        "Error: --endpoint: collector endpoint must be ASCII, with an international "
                        "host name in its xn-- form and a percent-encoded path.\n"
                    ))
        self.assertEqual((attempts, self.requests), ([], []))

    def test_login_connects_only_to_its_endpoint(self):
        receiver, url = self.fake_receiver()
        connections = []
        original = socket.create_connection

        def recording(address, *args, **kwargs):
            connections.append(address)
            return original(address, *args, **kwargs)

        with mock.patch("socket.create_connection", recording):
            code, out, err, _ = self.sign_in(receiver, url, "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(set(connections), {("127.0.0.1", receiver.port)})
        self.assertEqual(len(connections), len(self.requests))

    def test_the_hooks_send_nothing_with_a_saved_key(self):
        from agent_trace.hooks import hook_main

        url = f"http://127.0.0.1:{start_server(self)}"
        code, out, err = self.login(url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        for name in ("AGENT_STRACE_ENDPOINT", "AGENT_STRACE_AUTH_KEY"):
            os.environ.pop(name, None)
        base = {"session_id": "5a1f0c3e-7b2d-4e8f-9a6b-1c2d3e4f5a6b", "cwd": self.app}
        events = (
            ("session-start", {"source": "startup"}),
            ("user-prompt", {"prompt": "list the files"}),
            ("pre-tool", {"tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_use_id": "t1"}),
            ("post-tool", {"tool_name": "Bash", "tool_response": {"stdout": "a"}, "tool_use_id": "t1"}),
            ("session-end", {"reason": "exit"}),
        )
        with no_network() as attempts, contextlib.redirect_stderr(io.StringIO()):
            for event, payload in events:
                with mock.patch("sys.stdin", io.StringIO(json.dumps({**base, **payload}))):
                    hook_main(["--provider", "claude", event])
        self.assertEqual(attempts, [])
        store = TraceStore(self.traces)
        session = store.find_session("5a1f0c3e-7b2d-4e")
        self.assertIsNotNone(session)
        self.assertGreaterEqual(len(store.load_events(session)), 4)


class TestMachineName(LoginCase):
    def test_refused_before_any_request(self):
        for name in ("", "lap\x1b[2Jtop", "lap\u202etop", "lap\u200ftop", "lap\ntop",
                     "lap\ttop", "lap top", "a/b", "café", "a" * 65):
            with self.subTest(name=name), no_network() as attempts:
                code, out, err = self.login("http://127.0.0.1:9", "--machine-name", name)
                self.assertEqual(code, 2)
                self.assertIn(
                    "Error: --machine-name must be 1 to 64 letters, digits, dots, underscores "
                    "or hyphens (A-Z a-z 0-9 . _ -).", err,
                )
                self.assertEqual(attempts, [])
                if name:
                    self.assertNotIn(name, out + err)
        self.assertEqual(self.requests, [])

    def test_64_characters_are_sent(self):
        receiver, url = self.fake_receiver()
        code, out, err, _ = self.sign_in(receiver, url, "--machine-name", "a" * 64, "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved()["machine_name"], "a" * 64)

    def test_default_is_the_cleaned_host_name(self):
        for host, name in (
            ("work-laptop", "work-laptop"),
            ("Lab’s Build Box.local", "Lab-s-Build-Box.local"),
            ("\u202e\x1bevil", "evil"),
            ("x" * 80, "x" * 64),
            ("☃", "machine"),
            ("", "machine"),
        ):
            with self.subTest(host=host), mock.patch("socket.gethostname", return_value=host):
                self.assertEqual(login.default_machine_name(), name)
                self.assertTrue(login.valid_machine_name(name))

    def test_default_is_used_when_none_is_given(self):
        receiver, url = self.fake_receiver()
        with mock.patch("socket.gethostname", return_value="build box 7"):
            code, out, err, _ = self.sign_in(receiver, url, "--yes")
        self.assertEqual(code, 0, err)
        (record,) = receiver.codes.values()
        self.assertEqual(record["machine_name"], "build-box-7")
        self.assertIn("for the machine build-box-7:", out)
        self.assertTrue(out.startswith("This machine signs in as build-box-7; --machine-name sets another name.\n"))

    def test_the_name_is_shown_before_it_is_sent(self):
        shown = []
        original = urllib.request.OpenerDirector.open

        def open_after_reading_out(opener, request, *args, **kwargs):
            shown.append(sys.stdout.getvalue())
            return original(opener, request, *args, **kwargs)

        url = start_stub(self, 503, {"error": {"code": "unavailable", "request_id": "r"}})
        with mock.patch.object(urllib.request.OpenerDirector, "open", open_after_reading_out):
            code, out, err = self.login(url, "--machine-name", "lab-7", "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(shown, ["This machine signs in as lab-7; --machine-name sets another name.\n"])
        # --key-stdin sends no name, so it shows none.
        code, out, err = self.login(url, "--key-stdin", "--yes", stdin="k1-key-0000000001\n")
        self.assertNotIn("signs in as", out)


class TestProjects(LoginCase):
    def setUp(self):
        super().setUp()
        self.url = f"http://127.0.0.1:{start_server(self)}"
        # A session with no working directory belongs to the store's parent.
        TraceStore(self.traces).create_session(SessionMeta(session_id="sdk000000001"))

    def test_lists_recent_projects_all_on_and_turns_off_the_chosen_ones(self):
        code, out, err = self.login(self.url, stdin="9\n1\n", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        self.assertIn(login.CONSENT_NOTICE, out)
        self.assertIn(
            f"Projects with sessions from the last 30 days in {self.traces}:\n"
            f"  1. on   {self.app} (3 sessions)\n"
            f"  2. on   {self.tool} (1 session)\n", out,
        )
        self.assertNotIn(str(self.root / "src" / "old"), out)
        self.assertIn("Give numbers from 1 to 2.", out)
        self.assertEqual(self.saved()["projects"], {
            self.app: {"upload": False}, self.tool: {"upload": True},
        })
        self.assertIn("1 on, 1 off.", out)

    def test_enter_keeps_every_project_on(self):
        code, out, err = self.login(self.url, stdin="\n", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved()["projects"], {
            self.app: {"upload": True}, self.tool: {"upload": True},
        })
        self.assertIn("2 on, 0 off.", out)

    def test_no_answer_saves_nothing(self):
        code, out, err = self.login(self.url, stdin="", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 1)
        self.assertIn("no answer to the projects question; use --yes to keep the list as shown", err)
        self.assertFalse(self.push.exists())

    def test_a_project_turned_off_before_starts_off(self):
        self.push.parent.mkdir(mode=0o700)
        elsewhere = str(self.root / "elsewhere")
        self.push.write_text(json.dumps({"version": 1, "projects": {
            self.tool: {"upload": False}, elsewhere: {"upload": False},
        }}))
        code, out, err = self.login(self.url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        self.assertNotIn("Replace it?", out)
        self.assertIn(f"  2. off  {self.tool} (1 session)\n", out)
        self.assertIn("Kept the list as shown (--yes).", out)
        self.assertEqual(self.saved()["projects"], {
            self.app: {"upload": True}, self.tool: {"upload": False}, elsewhere: {"upload": False},
        })
        # And a number turns it back on.
        code, out, err = self.login(self.url, stdin="y\n2\n", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.saved()["projects"][self.tool], {"upload": True})

    def test_a_store_without_recent_sessions(self):
        empty = self.root / "empty" / ".agent-traces"
        args = ["--trace-dir", str(empty), "login", "--endpoint", self.url, "--yes"]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = login.run_login(cli.build_parser().parse_args(args), read_secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn(f"No project in {empty} has sessions from the last 30 days.", out.getvalue())
        self.assertEqual(self.saved()["projects"], {})
        self.assertFalse(empty.exists())

    def test_upload_tier_has_a_place_and_no_value(self):
        projects = login.find_projects(str(self.traces), time.time())
        self.assertTrue(all(project.upload_tier is None for project in projects))
        line = login._project_lines([login.Project("/x", 2, upload_tier="metadata")])[0]
        self.assertEqual(line, "  1. on   /x [metadata] (2 sessions)")

    def test_a_directory_name_with_escape_codes_is_shown_inert(self):
        odd = str(self.root / "a\x1b[2Jb")
        TraceStore(self.traces).create_session(SessionMeta(
            session_id="odd000000001", attribution={"working_dir": odd},
        ))
        code, out, err = self.login(self.url, "--yes", secret=lambda p: CREDENTIAL)
        self.assertEqual(code, 0, err)
        self.assertNotIn("\x1b", out)
        self.assertIn("a\\x1b[2Jb", out)


class TestCli(LoginCase):
    def offline_login(self, *flags):
        out, err, stdin = io.StringIO(), io.StringIO(), FakeStdin(CREDENTIAL + "\n")
        with no_network() as attempts, mock.patch("sys.stdin", stdin), \
                mock.patch("sys.argv", ["agent-strace", "login", *flags]), \
                mock.patch.object(cli, "_start_update_notice") as update, \
                mock.patch.object(cli, "_product_telemetry") as telemetry, \
                mock.patch.object(login, "_Collector") as collector, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as stopped:
            cli.main()
        self.assertEqual(stdin.reads, 0)
        self.assertEqual(attempts, [])
        self.assertEqual(telemetry.mock_calls, [])
        update.assert_not_called()
        collector.assert_not_called()
        return stopped.exception.code, out.getvalue(), err.getvalue()

    def test_login_status_stays_local(self):
        self.assertEqual(self.offline_login("--status"), (
            0, "Not logged in: this machine has no saved key.\n", "",
        ))
        self.assertFalse(self.push.parent.exists())

    def test_login_needs_an_explicit_destination_before_any_network_or_key_input(self):
        saved = {"endpoint": "https://saved.example", "key": CREDENTIAL}
        env = {"AGENT_STRACE_ENDPOINT": "https://stream.example", "AGENT_STRACE_AUTH_KEY": CREDENTIAL}
        for flags in ([], ["--endpoint", ""], ["--endpoint", "  "], ["--yes", "--key-stdin"]):
            with self.subTest(flags=flags), mock.patch.dict(os.environ, env), \
                    mock.patch.object(login, "read_push_file", return_value=saved) as read:
                code, out, err = self.offline_login(*flags)
                read.assert_not_called()
                self.assertFalse(self.push.parent.exists())
                self.assertEqual((code, out), (2, ""))
                self.assertIn("No sign-in was attempted", err)
                self.assertIn("sign-in command from your dashboard", err)
                self.assertIn("collector administrator", err)
                self.assertIn("agent-strace login --endpoint COLLECTOR_URL\n", err)
                self.assertIn("invited GitHub account", err)
                self.assertNotIn("://", err)
                self.assertNotIn(CREDENTIAL, err)

    def test_commands_are_in_capture_sessions(self):
        groups = dict(cli.HELP_GROUPS)
        self.assertEqual(groups["Capture sessions"][-3:], ("login", "logout", "push"))
        labs = {name for _, members in cli.LABS_GROUPS for name in members}
        self.assertFalse({"login", "logout"} & labs)

    def test_through_the_cli(self):
        url = f"http://127.0.0.1:{start_server(self)}"
        env = without_telemetry({
            key: value for key, value in os.environ.items()
            if not key.startswith("AGENT_STRACE_") and key != "AGENT_TRACE_DIR"
        })
        env.update({"PYTHONPATH": str(SRC_ROOT), "PYTHONIOENCODING": "utf-8"})
        base = [sys.executable, "-m", "agent_trace.entry", "--trace-dir", str(self.traces)]
        result = subprocess.run(
            [*base, "login", "--endpoint", url, "--key-stdin", "--yes"],
            input=CREDENTIAL + "\n", capture_output=True, text=True, env=env, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Saved this machine's key for {url} in {self.push}.", result.stdout)
        self.assertEqual(self.saved()["key"], CREDENTIAL)
        self.assert_key_kept_private(CREDENTIAL, result.stdout, result.stderr)
        result = subprocess.run(
            [*base, "login", "--status"], capture_output=True, text=True, env=env, timeout=120,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, f"Logged in: this machine has a key for {url} in {self.push}.\n")
        result = subprocess.run(
            [*base, "logout"], capture_output=True, text=True, env=env, timeout=120,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Logged out", result.stdout)
        self.assertNotIn(CREDENTIAL, self.push.read_text())


class TestDocs(LoginCase):
    def test_commands_md_lists_the_fields_login_writes(self):
        receiver, url = self.fake_receiver()
        code, out, err, _ = self.sign_in(receiver, url, "--yes")
        self.assertEqual(code, 0, err)
        text = DOCS.read_text(encoding="utf-8")
        section = text[text.index("#### `push.json`"):]
        section = section[:section.index("\n### ")]
        documented = [
            line.split("`")[1] for line in section.splitlines()
            if line.startswith("| `")
        ]
        self.assertEqual(documented, list(self.saved()))


if __name__ == "__main__":
    unittest.main()
