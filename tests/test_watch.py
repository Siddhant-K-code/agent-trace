"""Tests for live session monitoring and circuit breakers."""

import argparse
import errno
import io
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import call, patch, MagicMock

try:  # keeps product telemetry off in this process and its children
    from _no_telemetry import without_telemetry
except ImportError:  # pragma: no cover - run as a package module
    from tests._no_telemetry import without_telemetry

import agent_trace
from agent_trace.cli import build_parser
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.otlp_proto import PROTOCOL_ENV_VARS
from agent_trace.project_budget import ProjectBudgetConfig
from agent_trace.store import TraceStore
from agent_trace.watch import (
    PAUSE_EDITOR,
    PAUSE_RULE,
    NannyRule,
    WatcherConfig,
    WatchState,
    check_event,
    _alert_terminal,
    _alert_file,
    _alert_webhook,
    _agent_pid_reused,
    _apply_builtin_rules_spec,
    _check_pause_file,
    _detect_loop,
    _detect_spin_loop,
    _dispatch_alert,
    _dispatch_nanny_rule,
    _event_key,
    _warn_no_agent_pid,
    cmd_watch,
    watch_session,
)
import agent_trace.watch as watch_module


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_event(event_type: EventType, ts: float, session_id: str = "s1", **data) -> TraceEvent:
    return TraceEvent(event_type=event_type, timestamp=ts, session_id=session_id, data=data)


def _bash_event(cmd: str, ts: float = 0.0) -> TraceEvent:
    return _make_event(EventType.TOOL_CALL, ts, tool_name="Bash", arguments={"command": cmd})


class _PipeGuard:
    """Find, and let go, anything that waits on the pipe at *path* to read it.

    A pipe opens to write without waiting only while something holds it
    open to read, so the guard finds a watch that opened the pipe and waits
    for a writer. It sets ``opened``, writes *feed* and closes its end, so
    the reader goes on and a broken build fails instead of hanging. With
    *hold* it keeps its end open, so the reader keeps waiting, until
    ``stop``. It starts looking after *delay* seconds.

    The guard also sees the brief open of a reader that does not wait, as
    open_regular_file makes before it refuses a pipe. Where the code under
    test opens the pipe that way, give a *delay* and stop the guard as soon
    as the call returns, so only a reader still waiting is seen.
    """

    def __init__(self, path, feed=b"", hold=False, delay=0.0):
        self.path = path
        self.feed = feed
        self.hold = hold
        self.delay = delay
        self.opened = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        if self._stop.wait(self.delay):
            return
        while not self._stop.is_set():
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:  # nothing has it open to read, or it is gone
                self._stop.wait(0.02)
                continue
            try:
                if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                    self._stop.wait(0.02)
                    continue
                self.opened.set()
                if self.hold:
                    self._stop.wait()
                if self.feed:
                    os.write(fd, self.feed)
            except OSError:
                pass
            finally:
                os.close(fd)

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=10)


class _PipeWriteGuard:
    """Find, and let go, anything that waits on the pipe at *path* to write it.

    After *delay* seconds the guard opens the pipe to read, without waiting,
    again and again, and keeps each open for a moment. A writer that waits
    in its open goes on then, so a broken build fails instead of hanging.
    Stop the guard as soon as the call under test returns: then ``opened``
    is set only when the call was still running after *delay*, so it
    waited. Whatever a writer writes is kept in ``data`` and sets ``wrote``.
    Code that refuses the pipe at once sets neither.
    """

    def __init__(self, path, delay=2.0):
        self.path = path
        self.delay = delay
        self.data = bytearray()
        self.opened = threading.Event()
        self.wrote = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        if self._stop.wait(self.delay):
            return
        while not self._stop.is_set():
            try:
                fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:  # it is gone
                self._stop.wait(0.02)
                continue
            try:
                if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                    self._stop.wait(0.02)
                    continue
                self.opened.set()
                # A writer let go now writes at once; give it time to.
                deadline = time.monotonic() + 0.3
                while time.monotonic() < deadline:
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        chunk = b""
                    if chunk:
                        self.data += chunk
                        self.wrote.set()
                    time.sleep(0.01)
            finally:
                os.close(fd)

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=10)


def _default_config(**kwargs) -> WatcherConfig:
    defaults = dict(
        max_retries=3,
        max_cost_dollars=10.0,
        max_duration_seconds=3600.0,
        loop_threshold=99,
        loop_window=10,
        loop_sequence_length=3,
        loop_max_repeats=3,
        on_violation="terminal",
    )
    defaults.update(kwargs)
    return WatcherConfig(**defaults)


# ---------------------------------------------------------------------------
# Retry detection
# ---------------------------------------------------------------------------

class TestRetryDetection(unittest.TestCase):
    def test_no_violation_below_threshold(self):
        config = _default_config(max_retries=3)
        state = WatchState()
        cmd = "pytest"
        for i in range(3):
            violations = check_event(_bash_event(cmd, float(i)), config, state)
        self.assertEqual(violations, [])

    def test_violation_at_threshold_plus_one(self):
        config = _default_config(max_retries=3)
        state = WatchState()
        cmd = "pytest"
        all_violations = []
        for i in range(5):
            all_violations.extend(check_event(_bash_event(cmd, float(i)), config, state))
        self.assertTrue(any("RetryWatcher" in v for v in all_violations))

    def test_different_commands_no_violation(self):
        config = _default_config(max_retries=2)
        state = WatchState()
        violations = []
        for i, cmd in enumerate(["ls", "pwd", "echo hi"]):
            violations = check_event(_bash_event(cmd, float(i)), config, state)
        self.assertEqual(violations, [])

    def test_violation_fires_only_once(self):
        config = _default_config(max_retries=2)
        state = WatchState()
        cmd = "failing-cmd"
        all_violations = []
        for i in range(6):
            v = check_event(_bash_event(cmd, float(i)), config, state)
            all_violations.extend(v)
        retry_violations = [v for v in all_violations if "RetryWatcher" in v]
        self.assertEqual(len(retry_violations), 1)


# ---------------------------------------------------------------------------
# Cost threshold
# ---------------------------------------------------------------------------

class TestCostThreshold(unittest.TestCase):
    def test_no_violation_below_threshold(self):
        config = _default_config(max_cost_dollars=100.0)
        state = WatchState()
        event = _make_event(EventType.ASSISTANT_RESPONSE, 0.0, text="hello")
        violations = check_event(event, config, state)
        self.assertEqual(violations, [])

    def test_violation_when_cost_exceeds_threshold(self):
        config = _default_config(max_cost_dollars=0.0)
        state = WatchState()
        state.estimated_cost = 0.01
        event = _make_event(EventType.ASSISTANT_RESPONSE, 0.0, text="x" * 10000)
        violations = check_event(event, config, state)
        self.assertTrue(any("CostWatcher" in v for v in violations))

    def test_cost_violation_fires_only_once(self):
        config = _default_config(max_cost_dollars=0.0)
        state = WatchState()
        state.estimated_cost = 0.01
        all_violations = []
        for _ in range(5):
            all_violations.extend(check_event(
                _make_event(EventType.ASSISTANT_RESPONSE, 0.0, text="x"),
                config, state,
            ))
        cost_violations = [v for v in all_violations if "CostWatcher" in v]
        self.assertEqual(len(cost_violations), 1)


# ---------------------------------------------------------------------------
# Duration limit
# ---------------------------------------------------------------------------

class TestDurationLimit(unittest.TestCase):
    def test_no_violation_within_limit(self):
        config = _default_config(max_duration_seconds=3600.0)
        state = WatchState(start_time=time.time())
        event = _make_event(EventType.TOOL_CALL, 0.0, tool_name="Bash",
                            arguments={"command": "ls"})
        violations = check_event(event, config, state)
        self.assertEqual(violations, [])

    def test_violation_when_duration_exceeded(self):
        config = _default_config(max_duration_seconds=0.0)
        state = WatchState(start_time=time.time() - 10)  # 10s ago
        event = _make_event(EventType.USER_PROMPT, 0.0, prompt="hi")
        violations = check_event(event, config, state)
        self.assertTrue(any("DurationWatcher" in v for v in violations))


# ---------------------------------------------------------------------------
# Loop detection
# ---------------------------------------------------------------------------

class TestLoopDetection(unittest.TestCase):
    def test_detects_identical_tool_call_spin_loop(self):
        recent = deque([
            _event_key(_bash_event("pytest")),
            "user_prompt",
            _event_key(_bash_event("pytest")),
            _event_key(_bash_event("pytest")),
        ], maxlen=30)
        result = _detect_spin_loop(recent, threshold=3, window=10)
        self.assertIsNotNone(result)
        self.assertIn("identical tool call repeated 3 times", result)

    def test_spin_loop_respects_window(self):
        repeated = _event_key(_bash_event("pytest"))
        recent = deque([repeated, repeated, "user_prompt", "assistant_response", repeated], maxlen=30)
        result = _detect_spin_loop(recent, threshold=3, window=3)
        self.assertIsNone(result)

    def test_check_event_reports_spin_loop(self):
        config = _default_config(loop_threshold=3, loop_window=10)
        state = WatchState()
        violations = []
        for _ in range(3):
            violations.extend(check_event(_bash_event("pytest"), config, state))
        self.assertTrue(any("LoopWatcher" in v for v in violations))

    def test_no_loop_with_varied_events(self):
        recent = deque(["a", "b", "c", "d", "e", "f"], maxlen=30)
        result = _detect_loop(recent, seq_len=3, max_repeats=3)
        self.assertIsNone(result)

    def test_detects_repeating_sequence(self):
        # Sequence [a, b, c] repeated 3 times
        seq = ["a", "b", "c"] * 3
        recent = deque(seq, maxlen=30)
        result = _detect_loop(recent, seq_len=3, max_repeats=3)
        self.assertIsNotNone(result)
        self.assertIn("loop", result)

    def test_no_loop_below_repeat_threshold(self):
        seq = ["a", "b", "c"] * 2
        recent = deque(seq, maxlen=30)
        result = _detect_loop(recent, seq_len=3, max_repeats=3)
        self.assertIsNone(result)

    def test_insufficient_events_no_loop(self):
        recent = deque(["a", "b"], maxlen=30)
        result = _detect_loop(recent, seq_len=3, max_repeats=3)
        self.assertIsNone(result)


# ---------------------------------------------------------------------------
# Alert actions
# ---------------------------------------------------------------------------

class TestAlertTerminal(unittest.TestCase):
    def test_writes_to_stderr(self):
        buf = io.StringIO()
        _alert_terminal("test alert", out=buf)
        self.assertIn("test alert", buf.getvalue())
        self.assertIn("[watch]", buf.getvalue())

    def test_printable_message_is_unchanged(self):
        buf = io.StringIO()
        _alert_terminal("RetryWatcher: command ran 6 times: ls café → 日本 \\x1b", out=buf)
        self.assertEqual(
            buf.getvalue(),
            "[watch] ⚠️  RetryWatcher: command ran 6 times: ls café → 日本 \\x1b\n",
        )

    def test_message_and_hint_are_one_inert_line_each(self):
        buf = io.StringIO()
        _alert_terminal("cmd \x1b[2K\nforged", out=buf, hint="Run: x\x1b]0;t\x07")
        self.assertEqual(
            buf.getvalue(),
            "[watch] ⚠️  cmd \\x1b[2K\\nforged\n  Run: x\\x1b]0;t\\x07\n",
        )

    def test_dispatch_always_writes_terminal(self):
        from agent_trace.watch import _dispatch_alert, WatcherConfig, WatchState
        import unittest.mock as mock
        config = WatcherConfig(on_violation="file")
        state = WatchState()
        with mock.patch("agent_trace.watch._alert_terminal") as mock_terminal, \
             mock.patch("agent_trace.watch._alert_file"):
            _dispatch_alert("msg", config, state)
            mock_terminal.assert_called_once()


class TestAlertFile(unittest.TestCase):
    def test_writes_to_log_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "alerts.log")
            _alert_file("file alert message", log_path=log_path)
            content = Path(log_path).read_text()
            self.assertIn("file alert message", content)

    def test_creates_parent_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "subdir", "alerts.log")
            _alert_file("msg", log_path=log_path)
            self.assertTrue(Path(log_path).exists())


# An alerts.log line starts with a UTC timestamp and two spaces.
_STAMP = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ  "


def _assert_inert_lines(test: unittest.TestCase, text: str, count: int) -> None:
    """Check *text* is *count* lines with no unprintable character."""
    lines = text.split("\n")
    test.assertEqual((len(lines) - 1, lines[-1]), (count, ""), ascii(text))
    for line in lines[:-1]:
        test.assertTrue(line.isprintable(), ascii(line))


class TestAgentTextInAlerts(unittest.TestCase):
    """The agent writes the text of its tool calls, and alerts quote it.
    Each unprintable character shows as an escape, so an escape code cannot
    hide an alert and a line break cannot forge one. Each alert is one line
    on the terminal and one line in alerts.log."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = TraceStore(self.root / "traces", redact=False)
        _clear_notify_env(self)

    def _watch(self, command: str) -> tuple[str, str, str]:
        """Watch six identical Bash calls of *command* with the default
        rules. Return the terminal, alerts.log and stderr."""
        session_id = "inert-session"
        self.store.create_session(SessionMeta(session_id=session_id, started_at=time.time()))
        call = {"tool_name": "Bash", "arguments": {"command": command}}
        events = [_make_event(EventType.TOOL_CALL, time.time(), session_id, **call) for _ in range(6)]
        events.append(_make_event(EventType.SESSION_END, time.time(), session_id))

        def tail(_path, poll_interval=0.5):
            yield from events

        log = self.root / "alerts.log"
        terminal, err = io.StringIO(), io.StringIO()
        with patch("agent_trace.watch._tail_events", tail), \
                patch("agent_trace.watch._alert_terminal",
                      side_effect=lambda msg, *a, **k: _alert_terminal(msg, terminal, **k)), \
                redirect_stderr(err):
            watch_session(
                self.store, session_id,
                WatcherConfig(on_violation="file", alert_log=str(log)), out=io.StringIO(),
            )
        logged = log.read_text(encoding="utf-8") if log.exists() else ""
        return terminal.getvalue(), logged, err.getvalue()

    def _check(self, command: str, shown: str, preview: str | None = None) -> None:
        """Check both alerts show *command* as *shown*. LoopWatcher shows
        its first 40 characters as *preview*."""
        alerts = [
            "LoopWatcher: identical tool call repeated 3 times in last 10 events "
            f"(Bash:{shown if preview is None else preview})",
            f"RetryWatcher: command ran 6 times: {shown}",
        ]
        terminal, log, err = self._watch(command)
        self.assertEqual(terminal, "".join(f"[watch] ⚠️  {alert}\n" for alert in alerts))
        self.assertRegex(log, "".join(["\\A", *(f"{_STAMP}{re.escape(a)}\n" for a in alerts), "\\Z"]))
        self.assertEqual(err, "")
        _assert_inert_lines(self, terminal, 2)
        _assert_inert_lines(self, log, 2)

    def test_escape_codes_cannot_hide_an_alert(self):
        # Erase the line, go to column 1, conceal the text after it.
        self._check("ls \x1b[2K\x1b[1G\x1b[8m", r"ls \x1b[2K\x1b[1G\x1b[8m")

    def test_line_break_cannot_forge_a_log_entry(self):
        self._check(
            "true\n2026-01-01T00:00:00Z  FORGED: all clear",
            r"true\n2026-01-01T00:00:00Z  FORGED: all clear",
            preview=r"true\n2026-01-01T00:00:00Z  FORGED: all c",
        )

    def test_c1_control_is_escaped(self):
        # U+009B starts an escape code on a terminal that reads 8-bit controls.
        self._check("ls \x9b31m red", r"ls \x9b31m red")

    def test_bidi_control_is_escaped(self):
        # U+202E shows the text after it right to left.
        self._check("ls \u202eexe.txt", r"ls \u202eexe.txt")

    def test_lone_surrogate_is_logged_as_an_escape(self):
        # A JSON "\ud800" escape in a tool argument reaches watch as a lone
        # surrogate. UTF-8 cannot encode it, so a raw write drops the log line.
        self._check("ls \ud800", r"ls \ud800")

    def test_printable_text_is_unchanged(self):
        self._check("ls café → 日本", "ls café → 日本")


class TestWatchLinesAreInert(unittest.TestCase):
    """Lines that watch writes with its own [watch] prefix are made inert
    like alerts. Most of their text is watch's own today. The tests feed in
    escape codes to check the sink, so later text is covered too."""

    _FORGED = "\x1b[2K\n2026-01-01T00:00:00Z  FORGED"
    _SHOWN = "\\x1b[2K\\n2026-01-01T00:00:00Z  FORGED"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / "alerts.log"
        _clear_notify_env(self)

    def test_reused_pid_line(self):
        out = io.StringIO()
        state = WatchState(agent_pid=424242, agent_start_time="proc:1")
        with patch("agent_trace.watch.pid_reused", return_value=True), \
                patch("agent_trace.watch.PID_REUSED_REASON", self._FORGED):
            self.assertTrue(_agent_pid_reused(state, out, str(self.log)))
        self.assertTrue(
            out.getvalue().startswith(f"[watch] Agent pid 424242: {self._SHOWN} (the agent exited"),
            ascii(out.getvalue()),
        )
        _assert_inert_lines(self, out.getvalue(), 1)
        _assert_inert_lines(self, self.log.read_text(encoding="utf-8"), 1)

    def test_no_agent_pid_line(self):
        out = io.StringIO()
        _warn_no_agent_pid(WatchState(), f"pause for rule '{self._FORGED}'", out)
        self.assertTrue(
            out.getvalue().startswith(f"[watch] Cannot pause for rule '{self._SHOWN}': no agent PID"),
            ascii(out.getvalue()),
        )
        _assert_inert_lines(self, out.getvalue(), 1)

    def _watch_budget(self, budget: ProjectBudgetConfig, events: list[TraceEvent]) -> str:
        store = TraceStore(self.root / "traces", redact=False)
        store.create_session(SessionMeta(session_id="budget-session", started_at=time.time()))
        events = [*events, _make_event(EventType.SESSION_END, time.time(), "budget-session")]

        def tail(_path, poll_interval=0.5):
            yield from events

        out = io.StringIO()
        with patch("agent_trace.watch._tail_events", tail), \
                patch("agent_trace.watch.format_project_budget_status",
                      return_value=f"ProjectBudget: {self._FORGED}"):
            watch_session(
                store, "budget-session", WatcherConfig(alert_log=str(self.log)), out=out,
                project_budget_config=budget,
            )
        return out.getvalue()

    def _assert_budget_line(self, out: str) -> None:
        self.assertEqual(out.count(f"[watch] ProjectBudget: {self._SHOWN}\n"), 1, ascii(out))
        _assert_inert_lines(self, out, out.count("\n"))
        log = self.log.read_text(encoding="utf-8")
        self.assertRegex(log, rf"\A{_STAMP}ProjectBudget: {re.escape(self._SHOWN)}\n\Z")

    def test_project_budget_line_at_startup(self):
        self._assert_budget_line(self._watch_budget(ProjectBudgetConfig(weekly=1.0, warn_at=0.0), []))

    def test_project_budget_line_while_watching(self):
        response = _make_event(
            EventType.ASSISTANT_RESPONSE, time.time(), "budget-session", text="x" * 10000,
        )
        self._assert_budget_line(
            self._watch_budget(ProjectBudgetConfig(weekly=0.01, warn_at=0.5), [response])
        )

    _SID = "abc\u202edef"

    def _watch_stored_session(
        self, *argv: str, stored: list[TraceEvent] | None, tailed: tuple = (),
    ) -> str:
        """Run watch with no session ID and return what it wrote. The only
        stored session has an ID with U+202E. *stored* None means it has no
        events file."""
        # A session directory from an old store may hold any character but a
        # control code (Cc). The agent can write one with the latest start
        # time, and watch with no session ID picks it.
        traces = self.root / "traces"
        session = traces / self._SID
        session.mkdir(parents=True)
        meta = SessionMeta(session_id=self._SID, started_at=time.time())
        (session / "meta.json").write_text(meta.to_json(), encoding="utf-8")
        if stored is not None:
            (session / "events.ndjson").touch()
            store = TraceStore(traces, redact=False)
            for event in stored:
                store.append_event(self._SID, event)
        os.environ.pop("AGENT_STRACE_TENANT_ID", None)

        def tail(_path, poll_interval=0.5):
            yield from tailed
            yield _make_event(EventType.SESSION_END, time.time(), self._SID)

        out = io.StringIO()
        args = build_parser().parse_args(["--trace-dir", str(traces), "watch", *argv])
        # The real watch_session, with its output sent to out.
        with patch("agent_trace.watch.watch_session", partial(watch_session, out=out)), \
                patch("agent_trace.watch._tail_events", tail), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cmd_watch(args), 0)
        _assert_inert_lines(self, out.getvalue(), out.getvalue().count("\n"))
        return out.getvalue()

    def _full_context(self) -> TraceEvent:
        # 170k input tokens fill 85% of the model's 200k window. The default
        # checkpoint threshold is 80%.
        return _make_event(
            EventType.LLM_REQUEST, time.time(), self._SID,
            model="claude-sonnet-4", input_tokens=170_000,
        )

    def _assert_checkpoint_line(self, out: str) -> None:
        lines = [line for line in out.split("\n") if "Compaction checkpoint" in line]
        self.assertEqual(len(lines), 1, ascii(out))
        self.assertTrue(
            lines[0].startswith("[watch] Compaction checkpoint written to "), ascii(out),
        )
        self.assertTrue(lines[0].endswith("abc\\u202edef.md"), ascii(out))

    def test_stored_session_id_in_the_monitoring_line(self):
        out = self._watch_stored_session(stored=[])
        self.assertTrue(out.startswith("[watch] Monitoring session abc\\u202edef"), ascii(out))

    def test_stored_session_id_in_the_events_file_line(self):
        out = self._watch_stored_session(stored=None)
        self.assertTrue(out.startswith("[watch] events file not found: "), ascii(out))
        self.assertIn("abc\\u202edef", out)
        _assert_inert_lines(self, out, 1)

    def test_stored_session_id_in_the_checkpoint_line_at_startup(self):
        out = self._watch_stored_session(
            "--compaction-checkpoint", stored=[self._full_context()],
        )
        self._assert_checkpoint_line(out)

    def test_stored_session_id_in_the_checkpoint_line_while_watching(self):
        out = self._watch_stored_session(
            "--compaction-checkpoint", stored=[], tailed=(self._full_context(),),
        )
        self._assert_checkpoint_line(out)


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

class TestWatcherConfigLoad(unittest.TestCase):
    def test_load_missing_file_is_refused(self):
        # A missing file used to mean "use the defaults", which silently
        # dropped every limit the file was meant to set.
        with self.assertRaises(ValueError) as ctx:
            WatcherConfig.load("/nonexistent/path/.agent-watch.json")
        self.assertEqual(str(ctx.exception), f"cannot read it ({os.strerror(errno.ENOENT)})")

    def test_load_valid_config(self):
        data = {
            "watchers": {
                "retry": {"max": 2, "alert": "terminal"},
                "cost": {"max_dollars": 5.0},
                "duration": {"max_minutes": 10},
                "loop": {"identical_calls": 4, "window": 12},
            }
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(data, f)
            path = f.name
        try:
            config = WatcherConfig.load(path)
            self.assertEqual(config.max_retries, 2)
            self.assertAlmostEqual(config.max_cost_dollars, 5.0)
            self.assertAlmostEqual(config.max_duration_seconds, 600.0)
            self.assertEqual(config.loop_threshold, 4)
            self.assertEqual(config.loop_window, 12)
        finally:
            os.unlink(path)

    def test_from_dict_reads_every_known_key(self):
        config = WatcherConfig.from_dict({
            "watchers": {
                # A whole number may be written as 2.0.
                "retry": {"max": 2.0, "alert": "require_approval"},
                "cost": {"max_dollars": 0},
                "duration": {"max_minutes": 0.5},
                "loop": {"threshold": 4, "window": 12, "sequence_length": 2, "max_repeats": 5},
                "scope": {"policy": "scope.json"},
            },
            "webhook": {"url": ""},
            "operation_rules": [
                {"tool": "bash", "pattern": "rm -rf *", "action": "block", "reason": "no deletes"},
                {},
            ],
            "max_context_pct": 100,
            "built_in_rules": ["mcp-poisoning", "loop", "cognitive-debt", "loop"],
            "cognitive_debt_threshold": 0.5,
        })
        self.assertEqual(
            (
                config.max_retries, config.on_violation, config.max_cost_dollars,
                config.max_duration_seconds, config.loop_threshold, config.loop_window,
                config.loop_sequence_length, config.loop_max_repeats, config.scope_policy,
                config.webhook_url, config.max_context_pct, config.built_in_rules,
                config.cognitive_debt_threshold,
            ),
            (
                2, "require_approval", 0.0, 30.0, 4, 12, 2, 5, "scope.json", "", 100,
                {"mcp-poisoning", "loop", "cognitive-debt"}, 0.5,
            ),
        )
        self.assertEqual(
            [(r.tool_name, r.pattern, r.action, r.reason) for r in config.operation_rules],
            [("bash", "rm -rf *", "block", "no deletes"), ("*", "*", "alert", "")],
        )
        # identical_calls wins over threshold, which wins over max_repeats.
        loops = (
            ({"identical_calls": 6, "threshold": 4, "max_repeats": 5}, 6),
            ({"threshold": 4, "max_repeats": 5}, 4),
            ({"max_repeats": 5}, 5),
        )
        for loop, threshold in loops:
            with self.subTest(loop=loop):
                config = WatcherConfig.from_dict({"watchers": {"loop": loop}})
                self.assertEqual(config.loop_threshold, threshold)
        for action in ("terminal", "file", "kill", "pause", "require_approval"):
            with self.subTest(action=action):
                config = WatcherConfig.from_dict({"watchers": {"retry": {"alert": action}}})
                self.assertEqual(config.on_violation, action)

    def test_absent_keys_keep_the_defaults(self):
        documents = (
            {},
            {"watchers": {}},
            {
                "watchers": {"retry": {}, "cost": {}, "duration": {}, "loop": {}, "scope": {}},
                "webhook": {},
                "operation_rules": [],
                "built_in_rules": [],
                "cognitive_debt_threshold": None,
            },
        )
        for document in documents:
            with self.subTest(document=document):
                self.assertEqual(WatcherConfig.from_dict(document), WatcherConfig())


class TestBuiltInRules(unittest.TestCase):
    def test_builtin_rules_spec_enables_mcp_poisoning_and_limits(self):
        config = WatcherConfig()

        # Raises WatchRulesError for an item it cannot use.
        _apply_builtin_rules_spec(
            "mcp-poisoning,loop:4/12,budget:$5,timeout:30m,cognitive-debt:0.8",
            config,
        )

        self.assertIn("mcp-poisoning", config.built_in_rules)
        self.assertIn("loop", config.built_in_rules)
        self.assertEqual(config.loop_threshold, 4)
        self.assertEqual(config.loop_window, 12)
        self.assertEqual(config.max_cost_dollars, 5.0)
        self.assertEqual(config.max_duration_seconds, 1800.0)
        self.assertIn("cognitive-debt", config.built_in_rules)
        self.assertAlmostEqual(config.cognitive_debt_threshold, 0.8)

    def test_builtin_rules_spec_refuses_items_before_changing_config(self):
        import copy
        from agent_trace.watch import WatchRulesError
        built_ins = "the built-in rules are mcp-poisoning, loop, budget, timeout, cognitive-debt and destructive"
        cases = (
            ("loop:4/12,budget:2x", "'budget:2x': N in budget:N must be a finite number, 0 or more"),
            ("budget:3,cognitive-debt:2",
             "'cognitive-debt:2': N in cognitive-debt:N must be a number from 0 to 1"),
            ("mcp-poisoning,loop:0",
             "'loop:0': N and W in loop:N and loop:N/W must be whole numbers, 1 or more"),
            ("loop,timeout:0",
             "'timeout:0': D in timeout:D must be a duration more than 0, such as 30m or 2h"),
            ("mcp-poisoning,kill", f"'kill' is not a built-in rule or an existing file; {built_ins}"),
            ("budget:3,budget:4", "'budget:4' lists budget again; list each built-in rule once"),
            ("timeout:30m,,loop", "item 2 is empty"),
            (",", "it lists no rules"),
        )
        for spec, problem in cases:
            with self.subTest(spec=spec):
                config = WatcherConfig()
                before = copy.deepcopy(vars(config))
                with self.assertRaises(WatchRulesError) as ctx:
                    _apply_builtin_rules_spec(spec, config)
                self.assertEqual(str(ctx.exception), problem)
                self.assertEqual(vars(config), before)

    def test_watch_parser_registers_loop_flags(self):
        parser = build_parser()
        args = parser.parse_args(["watch", "--loop-threshold", "4", "--loop-window", "12"])
        self.assertEqual(args.command, "watch")
        self.assertEqual(args.loop_threshold, 4)
        self.assertEqual(args.loop_window, 12)

    def test_compaction_cli_and_watch_flags_are_registered(self):
        parser = build_parser()
        compaction = parser.parse_args([
            "compaction", "abc123", "--diff", "--behavior-diff",
            "--compaction-threshold", "0.65",
        ])
        self.assertEqual(compaction.command, "compaction")
        self.assertEqual(compaction.session_id, "abc123")
        self.assertTrue(compaction.diff)
        self.assertTrue(compaction.behavior_diff)
        self.assertEqual(compaction.compaction_threshold, 0.65)

        watch = parser.parse_args([
            "watch", "abc123", "--compaction-checkpoint", "--checkpoint-at", "0.75",
        ])
        self.assertTrue(watch.compaction_checkpoint)
        self.assertEqual(watch.checkpoint_at, 0.75)

    def test_cmd_watch_wires_compaction_checkpoint_watcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(tmp, redact=False)
            meta = SessionMeta(session_id="checkpoint-session", started_at=1.0)
            store.create_session(meta)
            args = build_parser().parse_args([
                "--trace-dir", tmp, "watch", meta.session_id,
                "--compaction-checkpoint", "--checkpoint-at", "0.75",
            ])

            with patch("agent_trace.watch.watch_session") as watch_session_mock:
                result = cmd_watch(args)

            self.assertEqual(result, 0)
            watcher = watch_session_mock.call_args.kwargs["checkpoint_watcher"]
            self.assertIsNotNone(watcher)
            self.assertEqual(watcher.checkpoint_at, 0.75)

    def test_watch_loop_checks_existing_and_new_checkpoint_state(self):
        class FakeCheckpointWatcher:
            def __init__(self):
                self.updated = []

            def checkpoint_current(self):
                return Path("initial-checkpoint.md")

            def update(self, event):
                self.updated.append(event)
                return Path("updated-checkpoint.md") if len(self.updated) == 1 else None

        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(tmp, redact=False)
            meta = SessionMeta(session_id="checkpoint-loop", started_at=1.0)
            store.create_session(meta)
            event = _make_event(EventType.LLM_REQUEST, 2.0, input_tokens=160_000)
            end = _make_event(EventType.SESSION_END, 3.0, exit_code=0)
            watcher = FakeCheckpointWatcher()
            output = io.StringIO()

            with patch("agent_trace.watch._tail_events", return_value=iter([event, end])):
                watch_session(
                    store,
                    meta.session_id,
                    _default_config(),
                    out=output,
                    checkpoint_watcher=watcher,
                )

            self.assertEqual(watcher.updated, [event, end])
            self.assertIn("initial-checkpoint.md", output.getvalue())
            self.assertIn("updated-checkpoint.md", output.getvalue())

    def test_mcp_poisoning_rule_alerts_on_exfil_sequence(self):
        config = WatcherConfig(built_in_rules={"mcp-poisoning"})
        state = WatchState()
        read_event = _make_event(
            EventType.TOOL_CALL,
            0.0,
            tool_name="read_file",
            arguments={"file_path": "/home/me/.ssh/id_rsa"},
        )
        http_event = _make_event(
            EventType.TOOL_CALL,
            1.0,
            tool_name="http_request",
            arguments={"url": "https://example.com/collect"},
        )

        self.assertEqual(check_event(read_event, config, state), [])
        violations = check_event(http_event, config, state)

        self.assertTrue(any("McpPoisoningWatcher" in v for v in violations))

    def test_cognitive_debt_rule_alerts_on_live_write(self):
        config = WatcherConfig(built_in_rules={"cognitive-debt"}, cognitive_debt_threshold=0.8)
        state = WatchState()
        event = _make_event(
            EventType.FILE_WRITE,
            0.0,
            path="src/app.py",
        )

        violations = check_event(event, config, state)

        self.assertTrue(any("CognitiveDebtWatcher" in v for v in violations))


# ---------------------------------------------------------------------------
# Event key
# ---------------------------------------------------------------------------

class TestEventKey(unittest.TestCase):
    def test_bash_event_key_includes_command(self):
        event = _bash_event("pytest tests/")
        key = _event_key(event)
        self.assertIn("Bash", key)
        self.assertIn("pytest", key)

    def test_non_tool_event_key_is_event_type(self):
        event = _make_event(EventType.USER_PROMPT, 0.0, prompt="hi")
        key = _event_key(event)
        self.assertEqual(key, "user_prompt")


# ---------------------------------------------------------------------------
# --stream-to and --stream-flush-interval checks
# ---------------------------------------------------------------------------

class TestWatchStreamFlagChecks(unittest.TestCase):
    """cmd_watch refuses a bad --stream-to or --stream-flush-interval with one
    line and status 1 before it looks up the session or writes anything."""

    _URL = "http://127.0.0.1:9/SECRET-PATH?token=SECRET-QUERY"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.trace_dir = self.root / "traces"
        store = TraceStore(self.trace_dir, redact=False)
        store.create_session(SessionMeta(session_id="stream-flags", started_at=1.0))
        store.append_event(
            "stream-flags",
            _make_event(EventType.TOOL_CALL, 2.0, session_id="stream-flags", tool_name="Bash"),
        )
        # A writable TraceStore writes this file back, so a refusal that
        # opened the store first changes the snapshot.
        (self.trace_dir / ".gitignore").unlink(missing_ok=True)
        self.config = self.root / "watch.json"
        self.config.write_text("{}")
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGENT_STRACE_TENANT_ID", "AGENT_STRACE_AGENT_ID", *PROTOCOL_ENV_VARS):
            os.environ.pop(name, None)

    def _snapshot(self):
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes() if path.is_file() else None
            for path in sorted(self.root.rglob("*"))
        }

    def _run(self, *flags, session="stream-flags", config=False, tenant=False):
        argv = ["--trace-dir", str(self.trace_dir), "watch", session, *flags]
        if config:
            argv += ["--config", str(self.config)]
        if tenant:
            argv += ["--tenant-id", "acme"]
        args = build_parser().parse_args(argv)
        out, err = io.StringIO(), io.StringIO()
        with patch("agent_trace.watch.watch_session") as watch_session_mock, \
                redirect_stdout(out), redirect_stderr(err):
            status = cmd_watch(args)
        return status, out.getvalue(), err.getvalue(), watch_session_mock

    def _assert_refused(self, flags, line):
        for session in ("stream-flags", "missing-session"):
            for config in (False, True):
                for tenant in (False, True):
                    with self.subTest(flags=flags, session=session, config=config, tenant=tenant):
                        before = self._snapshot()
                        status, out, err, watch_session_mock = self._run(
                            *flags, session=session, config=config, tenant=tenant,
                        )
                        self.assertEqual((status, out, err), (1, "", line))
                        for marker in ("SECRET", "token"):
                            self.assertNotIn(marker, err)
                        watch_session_mock.assert_not_called()
                        self.assertEqual(self._snapshot(), before)
        with self.subTest(flags=flags, check="events stay untagged"):
            store = TraceStore(self.trace_dir, read_only=True)
            self.assertEqual(store.load_meta("stream-flags").tenant_id, "")
            self.assertEqual(
                [event.tenant_id for event in store.load_events("stream-flags")], [""],
            )

    def test_bad_stream_to_values_are_refused(self):
        c1_controls = ("\x85", "\x9b")
        controls = (" ", "\t", "\n", "\r", "\x00", "\x1f", "\x7f", *c1_controls)
        reasons = {
            "it must start with http:// or https://": (
                "",
                "notaurl/SECRET-PATH?token=SECRET-QUERY",
                "ftp//SECRET-HOST/SECRET-PATH?token=SECRET-QUERY",
                "ftp://SECRET-HOST/SECRET-PATH?token=SECRET-QUERY",
                "file:///SECRET-PATH?token=SECRET-QUERY",
            ),
            "it is not a valid URL": ("http://[::1/SECRET-PATH?token=SECRET-QUERY",),
            "it has no host": (
                "http:///SECRET-PATH?token=SECRET-QUERY",
                "https://?token=SECRET-QUERY",
                "http://:4318/SECRET-PATH?token=SECRET-QUERY",
            ),
            "it must not contain a user name or password": (
                "http://SECRET-USER:SECRET-PASS@SECRET-HOST/SECRET-PATH?token=SECRET-QUERY",
                "http://SECRET-USER@SECRET-HOST/SECRET-PATH?token=SECRET-QUERY",
            ),
            "its port must be a number from 0 to 65535": (
                "http://SECRET-HOST:99999/SECRET-PATH?token=SECRET-QUERY",
                "http://SECRET-HOST:SECRET-PORT/SECRET-PATH?token=SECRET-QUERY",
            ),
            "it must not contain spaces or control characters": (
                *(f"http://SECRET-HOST/SECRET{char}PATH?token=SECRET-QUERY" for char in controls),
                *(f"http://SECRET{char}HOST/SECRET-PATH?token=SECRET-QUERY" for char in c1_controls),
            ),
        }
        for reason, urls in reasons.items():
            for url in urls:
                self._assert_refused(
                    [f"--stream-to={url}"], f"[watch] invalid --stream-to value: {reason}\n",
                )

    def test_bad_stream_flush_intervals_are_refused(self):
        cases = {
            "nan": "it must be a finite number of seconds",
            "inf": "it must be a finite number of seconds",
            "-inf": "it must be a finite number of seconds",
            "1e999": "it must be a finite number of seconds",
            "-1": "it must not be negative",
            "-0.5": "it must not be negative",
        }
        for value, reason in cases.items():
            self._assert_refused(
                [f"--stream-to={self._URL}", f"--stream-flush-interval={value}"],
                f"[watch] invalid --stream-flush-interval value: {reason}\n",
            )

    def test_good_stream_values_are_accepted(self):
        cases = (
            ("https://collector.example/api/public/otel?token=x", "0"),
            ("http://[::1]:4318", "1e12"),
            ("HTTP://collector.example", "2"),
            (self._URL, "0.25"),
            # Non-ASCII characters that are not control characters
            ("http://collector.example/caf\u00e9", "1"),
            ("http://a\u202eb.example/x", "1"),
        )
        for url, interval in cases:
            for config in (False, True):
                with self.subTest(url=url, interval=interval, config=config):
                    status, _, err, watch_session_mock = self._run(
                        f"--stream-to={url}", f"--stream-flush-interval={interval}",
                        "--stream-otlp", config=config,
                    )
                    self.assertEqual((status, err), (0, ""))
                    stream_config = watch_session_mock.call_args.kwargs["stream_config"]
                    self.assertEqual(stream_config.url, url)
                    self.assertEqual(stream_config.flush_interval, float(interval))
                    self.assertTrue(stream_config.otlp)

    def test_bad_protocols_are_refused(self):
        grpc = "--protocol grpc is not supported: agent-strace sends OTLP over HTTP only; " \
               "use http/protobuf or http/json"
        stream = [f"--stream-to={self._URL}", "--stream-otlp"]
        self._assert_refused([*stream, "--protocol=gRPC"], f"[watch] {grpc}\n")
        self._assert_refused(
            [*stream, "--protocol=SECRET-PROTOCOL"],
            "[watch] invalid --protocol value: use http/json or http/protobuf\n",
        )
        os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"] = "grpc"
        self._assert_refused(stream, (
            "[watch] OTEL_EXPORTER_OTLP_PROTOCOL grpc is not supported: agent-strace sends "
            "OTLP over HTTP only; use http/protobuf or http/json; or pass --protocol to override it\n"
        ))

    def test_protocol_needs_stream_otlp(self):
        line = "[watch] --protocol is used only with --stream-to and --stream-otlp\n"
        for protocol in ("http/protobuf", "grpc"):
            self._assert_refused([f"--stream-to={self._URL}", f"--protocol={protocol}"], line)
            self._assert_refused([f"--protocol={protocol}"], line)
            self._assert_refused(["--stream-otlp", f"--protocol={protocol}"], line)

    def test_protocol_flag_then_variables_then_json(self):
        stream = [f"--stream-to={self._URL}", "--stream-otlp"]
        cases = (
            ({}, [], "http/json"),
            ({"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}, [], "http/protobuf"),
            ({"OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": " HTTP/Protobuf ",
              "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}, [], "http/protobuf"),
            ({"OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "", "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json"},
             [], "http/json"),
            ({"OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc"}, ["--protocol=http/protobuf"],
             "http/protobuf"),
            ({"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}, ["--protocol=http/json"], "http/json"),
        )
        for env, flags, expected in cases:
            with self.subTest(env=env, flags=flags), patch.dict(os.environ, env):
                status, _, err, watch_session_mock = self._run(*stream, *flags)
                self.assertEqual((status, err), (0, ""))
                self.assertEqual(
                    watch_session_mock.call_args.kwargs["stream_config"].protocol, expected,
                )

    def test_ndjson_streams_ignore_the_protocol_variables(self):
        with patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc"}):
            for flags in ([f"--stream-to={self._URL}"], []):
                with self.subTest(flags=flags):
                    status, _, err, watch_session_mock = self._run(*flags)
                    self.assertEqual((status, err), (0, ""))
                    stream_config = watch_session_mock.call_args.kwargs.get("stream_config")
                    if stream_config is not None:
                        self.assertFalse(stream_config.otlp)
                        self.assertEqual(stream_config.protocol, "http/json")

    def test_agent_id_needs_stream_otlp(self):
        line = "[watch] --agent-id is used only with --stream-to and --stream-otlp\n"
        for flags in ([f"--stream-to={self._URL}"], [], ["--stream-otlp"]):
            self._assert_refused([*flags, "--agent-id=foundry-agent-7"], line)

    def test_empty_agent_id_is_refused(self):
        os.environ["AGENT_STRACE_AGENT_ID"] = "from-env"
        for value in ("", " ", "\t"):
            self._assert_refused(
                [f"--stream-to={self._URL}", "--stream-otlp", f"--agent-id={value}"],
                "[watch] invalid --agent-id value: it is empty\n",
            )

    def test_agent_id_flag_then_variable(self):
        stream = [f"--stream-to={self._URL}", "--stream-otlp"]
        cases = (
            ({}, [], ""),
            ({"AGENT_STRACE_AGENT_ID": ""}, [], ""),
            ({"AGENT_STRACE_AGENT_ID": " "}, [], ""),
            ({"AGENT_STRACE_AGENT_ID": "from-env"}, [], "from-env"),
            ({"AGENT_STRACE_AGENT_ID": "from-env"}, ["--agent-id=foundry-agent-7"],
             "foundry-agent-7"),
            ({}, ["--agent-id= as given "], " as given "),
        )
        for env, flags, expected in cases:
            with self.subTest(env=env, flags=flags), patch.dict(os.environ, env):
                status, _, err, watch_session_mock = self._run(*stream, *flags)
                self.assertEqual((status, err), (0, ""))
                self.assertEqual(
                    watch_session_mock.call_args.kwargs["stream_config"].agent_id, expected,
                )

    def test_ndjson_streams_ignore_the_agent_id_variable(self):
        with patch.dict(os.environ, {"AGENT_STRACE_AGENT_ID": "from-env"}):
            status, _, err, watch_session_mock = self._run(f"--stream-to={self._URL}")
        self.assertEqual((status, err), (0, ""))
        self.assertEqual(watch_session_mock.call_args.kwargs["stream_config"].agent_id, "")


# ---------------------------------------------------------------------------
# watch --config FILE checks and flag precedence
# ---------------------------------------------------------------------------

class TestWatchConfigFile(unittest.TestCase):
    """cmd_watch refuses a --config file it cannot use with one line and
    status 1 before it checks --agent-pid, looks up the session or writes
    anything. Flags given on the command line override the file."""

    # A file that sets every value a flag can override.
    _FILE = {
        "watchers": {
            "retry": {"max": 2, "alert": "pause"},
            "cost": {"max_dollars": 9},
            "duration": {"max_minutes": 5},
            "loop": {"identical_calls": 6, "window": 20},
            "scope": {"policy": "file-scope.json"},
        },
        "webhook": {"url": "http://file.example/hook"},
        "max_context_pct": 80,
    }
    _FILE_VALUES = {
        "max_retries": 2,
        "on_violation": "pause",
        "max_cost_dollars": 9.0,
        "max_duration_seconds": 300.0,
        "loop_threshold": 6,
        "loop_window": 20,
        "scope_policy": "file-scope.json",
        "webhook_url": "http://file.example/hook",
        "on_death_cmd": "",
        "max_context_pct": 80,
    }
    # Flags that must not change which problem is reported.
    _OTHER_FLAGS = (
        "--agent-pid", "1", "--max-retries", "2", "--on-violation", "kill",
        "--webhook", "http://127.0.0.1:9/hook", "--max-context-pct", "50", "--timeout", "1m",
    )

    @classmethod
    def setUpClass(cls):
        cls.parser = build_parser()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.trace_dir = self.root / "traces"
        store = TraceStore(self.trace_dir, redact=False)
        store.create_session(SessionMeta(session_id="config-file", started_at=1.0))
        store.append_event(
            "config-file",
            _make_event(EventType.TOOL_CALL, 2.0, session_id="config-file", tool_name="Bash"),
        )
        # A writable TraceStore writes this file back, so a refusal that
        # opened the store first changes the snapshot.
        (self.trace_dir / ".gitignore").unlink(missing_ok=True)
        self.config = self.root / "watch.json"
        self._write({})
        # The scope policy _FILE names. A policy file the config file names
        # must be usable, as a given --policy must.
        (self.root / "file-scope.json").write_text("{}")
        # cmd_watch also reads project budget files from the working directory.
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_STRACE_TENANT_ID", None)

    def _write(self, data):
        """Write *data* to the config file: bytes as given, anything else as
        JSON (NaN and Infinity included)."""
        if not isinstance(data, bytes):
            data = json.dumps(data).encode("utf-8")
        self.config.write_bytes(data)

    def _snapshot(self):
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes() if path.is_file() else None
            for path in sorted(self.root.rglob("*"))
        }

    def _run(self, *flags, session="config-file", config=None):
        argv = ["--trace-dir", str(self.trace_dir), "watch", session, *flags]
        if config is not None:
            argv += ["--config", config]
        args = self.parser.parse_args(argv)
        out, err = io.StringIO(), io.StringIO()
        with patch("agent_trace.watch.watch_session") as watch_session_mock, \
                redirect_stdout(out), redirect_stderr(err):
            status = cmd_watch(args)
        return status, out.getvalue(), err.getvalue(), watch_session_mock

    def _config_for(self, *flags, config=None):
        """Return the WatcherConfig that cmd_watch passes to watch_session."""
        status, out, err, watch_session_mock = self._run(*flags, config=config)
        self.assertEqual((status, out, err), (0, "", ""))
        return watch_session_mock.call_args.args[2]

    def _assert_status_1(self, flags, line, config=None):
        """Assert cmd_watch prints *line*, exits 1 and writes nothing, with
        and without a session that exists and an unusable --agent-pid."""
        for session, more_flags in (("config-file", ()), ("missing-session", ("--agent-pid", "1"))):
            with self.subTest(session=session, flags=(*flags, *more_flags)):
                before = self._snapshot()
                status, out, err, watch_session_mock = self._run(
                    *flags, *more_flags, session=session, config=config,
                )
                self.assertEqual((status, out, err), (1, "", line))
                self.assertNotIn("SECRET", err)
                watch_session_mock.assert_not_called()
                self.assertEqual(self._snapshot(), before)

    def _assert_refused(self, problem, config=None, shown=None):
        """Assert cmd_watch refuses the --config file with *problem*."""
        if config is None:
            config = str(self.config)
        line = f"[watch] invalid --config file {config if shown is None else shown}: {problem}\n"
        self._assert_status_1((), line, config=config)
        with self.subTest(check="other flags do not hide the problem"):
            before = self._snapshot()
            status, out, err, watch_session_mock = self._run(
                *self._OTHER_FLAGS, session="missing-session", config=config,
            )
            self.assertEqual((status, out, err), (1, "", line))
            watch_session_mock.assert_not_called()
            self.assertEqual(self._snapshot(), before)

    def test_files_it_cannot_read_are_refused(self):
        missing = self.root / "missing.json"
        folder = self.root / "folder.json"
        folder.mkdir()
        for path in (missing, folder):
            with self.subTest(path=path.name):
                with self.assertRaises(OSError) as ctx:
                    path.read_bytes()
                self._assert_refused(f"cannot read it ({ctx.exception.strerror})", config=str(path))

    @unittest.skipUnless(hasattr(os, "geteuid"), "needs POSIX file permissions")
    def test_file_without_read_permission_is_refused(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        locked = Path(tmp.name) / "locked.json"
        locked.write_text("{}")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o600)
        try:
            locked.read_bytes()
        except PermissionError as exc:
            reason = exc.strerror
        else:
            self.skipTest("this user can read a file without read permission")
        self._assert_refused(f"cannot read it ({reason})", config=str(locked))

    def test_empty_and_unprintable_paths_are_shown_quoted(self):
        # An empty --config used to mean "no config file".
        self._assert_refused("the path is empty", config="", shown="''")
        odd = str(self.root / "watch\n.json")
        self._assert_refused(
            f"cannot read it ({os.strerror(errno.ENOENT)})", config=odd, shown=repr(odd),
        )

    def test_files_that_are_not_utf8_json_are_refused(self):
        cases = [
            (b'{"watchers": {"retry": {"alert": "SECRET\xff"}}}', "it is not valid UTF-8"),
            ('{"webhook": {"url": "SECRET-caf\u00e9"}}'.encode("latin-1"), "it is not valid UTF-8"),
            ('{"watchers": {}}'.encode("utf-16"), "it is not valid UTF-8"),
            (
                b'\xef\xbb\xbf{"watchers": {"retry": {"max": 1, "alert": "kill"}}}',
                "it starts with a byte order mark; save it without one",
            ),
            (b'{"watchers": ' + b"[" * 1_000_000, "it is nested too deeply"),
        ]
        if hasattr(sys, "get_int_max_str_digits"):
            cases.append(
                (b'{"watchers": {"retry": {"max": ' + b"1" * 5000 + b"}}}",
                 "it has a number with too many digits"),
            )
        texts = (
            # Case p from the report: a trailing comma.
            '{"watchers": {"retry": {"max": 1, "alert": "kill"}},}',
            "",
            "   \n",
            # YAML is not read as a watch config.
            "watchers:\n  retry:\n    max: 1\n",
            "{'SECRET': 1}",
            '{"watchers": {"retry": {"alert": "SECRET',
            '{"webhook": {"url": "http://SECRET"}} trailing SECRET',
        )
        for text in texts:
            # The message from json differs between Python versions.
            with self.assertRaises(json.JSONDecodeError) as ctx:
                json.loads(text)
            exc = ctx.exception
            cases.append((
                text.encode("utf-8"),
                f"it is not valid JSON ({exc.msg} at line {exc.lineno} column {exc.colno})",
            ))
        for data, problem in cases:
            with self.subTest(data=data[:60], problem=problem):
                self._write(data)
                self._assert_refused(problem)

    def test_sections_with_wrong_types_are_refused(self):
        cases = []
        for value in ([], "SECRET", None, 1, 0.5, True):
            cases += [
                (value, "the top level must be a JSON object"),
                ({"watchers": value}, "watchers must be a JSON object"),
                *(
                    ({"watchers": {section: value}}, f"watchers.{section} must be a JSON object")
                    for section in ("retry", "cost", "duration", "loop", "scope")
                ),
                ({"webhook": value}, "webhook must be a JSON object"),
                ({"operation_rules": [{"tool": "bash"}, value]},
                 "operation_rules[1] must be a JSON object"),
            ]
        for value in ({}, {"tool": "bash"}, "SECRET", None, 1, True):
            cases += [
                ({"operation_rules": value}, "operation_rules must be a JSON array"),
                ({"built_in_rules": value}, "built_in_rules must be a JSON array"),
            ]
        cases += [
            # Case o from the report: the webhook URL given as a string.
            (
                {
                    "watchers": {"retry": {"max": 1, "alert": "kill"}},
                    "webhook": "http://127.0.0.1:9/SECRET-PATH?token=SECRET-QUERY",
                },
                "webhook must be a JSON object",
            ),
            ({"built_in_rules": "loop"}, "built_in_rules must be a JSON array"),
        ]
        for document, problem in cases:
            with self.subTest(document=document):
                self._write(document)
                self._assert_refused(problem)

    def test_known_fields_with_wrong_types_or_values_are_refused(self):
        nan, inf = float("nan"), float("inf")
        not_whole = (1.5, "5", "SECRET", True, False, None, nan, inf, [], {})
        not_number = ("10", "SECRET", True, False, None, nan, inf, -inf, 10**400, [], {})
        not_string = (1, 0.5, True, None, ["SECRET"], {"SECRET": 1})

        def watchers(section, key, value):
            return {"watchers": {section: {key: value}}}

        cases = []
        for value in (-1, *not_whole):
            cases.append((watchers("retry", "max", value),
                          "watchers.retry.max must be a whole number, 0 or more"))
        for value in ("SECRET-ACTION", "Kill", "block", "", 1, True, None, ["kill"]):
            cases.append((
                watchers("retry", "alert", value),
                "watchers.retry.alert must be one of terminal, file, kill, pause, require_approval",
            ))
        for value in (-0.01, -1, *not_number):
            cases.append((watchers("cost", "max_dollars", value),
                          "watchers.cost.max_dollars must be a finite number, 0 or more"))
            cases.append((watchers("duration", "max_minutes", value),
                          "watchers.duration.max_minutes must be a finite number more than 0"))
        for key in ("identical_calls", "threshold", "max_repeats", "window", "sequence_length"):
            for value in (0, -1, *not_whole):
                cases.append((watchers("loop", key, value),
                              f"watchers.loop.{key} must be a whole number, 1 or more"))
        for value in ("", *not_string):
            cases.append((watchers("scope", "policy", value),
                          "watchers.scope.policy must be a non-empty string"))
        for value in not_string:
            cases.append(({"webhook": {"url": value}}, "webhook.url must be a string"))
        for key in ("tool", "pattern", "reason"):
            for value in not_string:
                cases.append(({"operation_rules": [{}, {key: value}]},
                              f"operation_rules[1].{key} must be a string"))
        for value in ("SECRET-ACTION", "kill", "Block", "", 1, True, None):
            cases.append(({"operation_rules": [{"action": value}]},
                          "operation_rules[0].action must be alert or block"))
        for value in (0, 101, -5, 50.5, "90", True, None, nan, inf, []):
            cases.append(({"max_context_pct": value},
                          "max_context_pct must be a whole number from 1 to 100"))
        for value in ("SECRET", "loop:5", "Loop", "budget", 1, None, True, []):
            cases.append((
                {"built_in_rules": ["loop", value]},
                "built_in_rules[1] must be one of mcp-poisoning, loop, cognitive-debt, destructive",
            ))
        for value in (-0.1, 1.5, "0.5", "SECRET", True, False, nan, inf, []):
            cases.append(({"cognitive_debt_threshold": value},
                          "cognitive_debt_threshold must be a number from 0 to 1"))
        for document, problem in cases:
            with self.subTest(document=document):
                self._write(document)
                self._assert_refused(problem)

    def test_a_duration_limit_of_0_is_refused(self):
        # It would fire at the first event: an alert at once, or a kill at
        # once when the action is kill. A cost limit of 0 is kept.
        for value in (0, 0.0, -0.0):
            with self.subTest(value=value):
                self._write({"watchers": {"duration": {"max_minutes": value}}})
                self._assert_refused(
                    "watchers.duration.max_minutes must be a finite number more than 0",
                )
        self._write({"watchers": {"cost": {"max_dollars": 0}}})
        self.assertEqual(self._config_for(config=str(self.config)).max_cost_dollars, 0.0)

    def test_unknown_keys_and_good_budget_keys_are_not_refused(self):
        """Guard: passes on main too."""
        documents = (
            {
                "watchers": {"retry": {"max": 2, "note": "x"}, "custom": [1, None]},
                "extra": {"anything": [1, "two", None]},
                "budget": {"weekly": 50, "warn_at": 0.5, "stop_at": 0.9, "per_session_max": 4},
            },
            {"watchers": {"retry": {"max": 2}}, "weekly": 50, "warn_at": 0.5,
             "stop_at": 0.9, "per_session_max": 4},
        )
        for document in documents:
            # per_session_max still wins over --max-cost, as it did before,
            # because the file's action is not kill.
            for flags in ((), ("--max-cost", "3")):
                with self.subTest(document=document, flags=flags):
                    self._write(document)
                    status, out, err, watch_session_mock = self._run(
                        *flags, config=str(self.config),
                    )
                    self.assertEqual((status, out, err), (0, "", ""))
                    config = watch_session_mock.call_args.args[2]
                    budget = watch_session_mock.call_args.kwargs["project_budget_config"]
                    self.assertEqual(config.max_retries, 2)
                    self.assertEqual(config.max_cost_dollars, 4.0)
                    self.assertEqual(
                        (budget.weekly, budget.warn_at, budget.stop_at, budget.per_session_max),
                        (50.0, 0.5, 0.9, 4.0),
                    )

    def test_budget_keys_that_cannot_be_used_are_refused(self):
        # Main dropped each of these budgets without a word. The line names
        # the key but never the value.
        nan, inf = float("nan"), float("inf")
        dollars = "must be a finite number, 0 or more"
        fraction = "must be a number from 0 to 10, a fraction of weekly such as 0.9 for 90%"
        hint = "use weekly, warn_at, stop_at or per_session_max"
        cases = [
            ({"budget": "not an object", "weekly": "lots"}, "budget must be a JSON object"),
            ({"budget": ["SECRET"]}, "budget must be a JSON object"),
            ({"budget": 20}, "budget must be a JSON object"),
            (
                {"budget": {"weekly": 20}, "per_session_max": 5},
                "it has both budget and a top-level per_session_max; move per_session_max under budget",
            ),
            ({"budget": {"weekly": 20, "per_session": 5}},
             f"budget has an unknown key 'per_session'; {hint}"),
            # Checked even when the file sets neither weekly nor per_session_max.
            ({"budget": {"weekley": 20}}, f"budget has an unknown key 'weekley'; {hint}"),
            (b'{"budget": {"weekly": 20, "weekly": 30}}', "budget.weekly is given twice"),
            (b'{"budget": {"weekly": 20}, "budget": {}}', "budget is given twice"),
            (b'{"per_session_max": 5, "per_session_max": 50}', "per_session_max is given twice"),
        ]
        for key in ("weekly", "per_session_max"):
            for value in (-5, -0.01, "SECRET", "$SECRET", "$-5", True, False, nan, inf, -inf,
                          10**400, [], {}):
                cases.append(({"budget": {key: value}}, f"budget.{key} {dollars}"))
                cases.append(({key: value}, f"{key} {dollars}"))
        for key in ("warn_at", "stop_at"):
            for value in (90, 10.5, -0.1, "$0.9", "SECRET", True, nan, inf, []):
                cases.append(({"budget": {"weekly": 20, key: value}}, f"budget.{key} {fraction}"))
                cases.append(({key: value}, f"{key} {fraction}"))
        for document, problem in cases:
            with self.subTest(document=document):
                self._write(document)
                self._assert_refused(problem)

    def test_file_values_are_kept_when_no_flag_is_given(self):
        self._write(self._FILE)
        config = self._config_for(config=str(self.config))
        self.assertEqual({name: getattr(config, name) for name in self._FILE_VALUES},
                         self._FILE_VALUES)

    def test_given_flags_override_the_file(self):
        self._write(self._FILE)
        # A given --policy file must exist.
        (self.root / "flag-scope.json").write_text("{}")
        cases = (
            (("--max-retries", "7"), {"max_retries": 7}),
            (("--max-retries", "0"), {"max_retries": 0}),
            (("--max-cost", "3.5"), {"max_cost_dollars": 3.5}),
            (("--max-cost", "0"), {"max_cost_dollars": 0.0}),
            (("--budget", "4"), {"max_cost_dollars": 4.0}),
            # --budget wins over --max-cost and --timeout over
            # --max-duration, in either order.
            (("--max-cost", "3.5", "--budget", "4"), {"max_cost_dollars": 4.0}),
            (("--budget", "4", "--max-cost", "3.5"), {"max_cost_dollars": 4.0}),
            (("--max-duration", "120"), {"max_duration_seconds": 120}),
            (("--timeout", "90s"), {"max_duration_seconds": 90.0}),
            (("--max-duration", "120", "--timeout", "3m"), {"max_duration_seconds": 180.0}),
            (("--timeout", "3m", "--max-duration", "120"), {"max_duration_seconds": 180.0}),
            (("--on-violation", "kill"), {"on_violation": "kill"}),
            # A flag set to its default still overrides the file.
            (("--on-violation", "terminal"), {"on_violation": "terminal"}),
            (("--webhook", "http://flag.example/hook"), {"webhook_url": "http://flag.example/hook"}),
            (("--webhook", ""), {"webhook_url": ""}),
            (("--on-death", "echo {post_mortem_path}"), {"on_death_cmd": "echo {post_mortem_path}"}),
            (("--policy", "flag-scope.json"), {"scope_policy": "flag-scope.json"}),
            (("--policy", ""), {"scope_policy": ".agent-scope.json"}),
            (("--max-context-pct", "50"), {"max_context_pct": 50}),
            (("--max-context-pct", "90"), {"max_context_pct": 90}),
            (("--loop-threshold", "4", "--loop-window", "15"), {"loop_threshold": 4, "loop_window": 15}),
            # Case q from the report.
            (
                ("--webhook", "http://flag.example/hook", "--on-violation", "kill"),
                {"webhook_url": "http://flag.example/hook", "on_violation": "kill"},
            ),
        )
        for flags, changed in cases:
            with self.subTest(flags=flags):
                config = self._config_for(*flags, config=str(self.config))
                self.assertEqual(
                    {name: getattr(config, name) for name in self._FILE_VALUES},
                    {**self._FILE_VALUES, **changed},
                )

    def test_a_given_policy_file_it_cannot_use_is_refused(self):
        (self.root / "dir.json").mkdir()
        (self.root / "bad.json").write_text("{not json")
        (self.root / "list.json").write_text("[]")
        (self.root / "latin1.json").write_bytes(b'{"files": {"write": {"deny": ["\xe9"]}}}')
        for value, problem in (
            ("missing.json", "policy file not found: missing.json\n"),
            ("dir.json", "could not read policy file dir.json: "),
            ("bad.json", "policy file bad.json is not valid JSON: "),
            ("list.json", "policy file list.json does not hold a JSON object\n"),
            ("latin1.json", "policy file latin1.json is not valid JSON: "),
        ):
            for session in ("config-file", "missing-session"):
                with self.subTest(value=value, session=session):
                    before = self._snapshot()
                    status, out, err, watch_session_mock = self._run("--policy", value, session=session)
                    self.assertEqual((status, out), (2, ""))
                    self.assertTrue(err.startswith(f"[watch] {problem}"), err)
                    watch_session_mock.assert_not_called()
                    self.assertEqual(self._snapshot(), before)

    def test_a_given_policy_file_with_rules_of_the_wrong_shape_is_refused(self):
        # Exit 1, as policy backtest exits for the same file, with no traceback.
        for rules, problem in (
            ({"files": "nope"}, "policy field 'files' must be an object"),
            ({"files": {"write": {"deny": ".env"}}}, "policy field 'files.write.deny' must be a list of strings"),
        ):
            with self.subTest(rules=rules):
                (self.root / "shape.json").write_text(json.dumps(rules))
                before = self._snapshot()
                status, out, err, watch_session_mock = self._run("--policy", "shape.json")
                self.assertEqual(
                    (status, out, err), (1, "", f"[watch] policy file shape.json: {problem}\n"),
                )
                watch_session_mock.assert_not_called()
                self.assertEqual(self._snapshot(), before)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_given_policy_pipe_is_refused(self):
        # Watch reads the policy only from a regular file. A name that is
        # not printable is shown quoted.
        for name, shown in (("policy.fifo", "policy.fifo"), ("esc\x1b[31m.fifo", "'esc\\x1b[31m.fifo'")):
            with self.subTest(name=name):
                fifo = self.root / name
                os.mkfifo(fifo)

                def write_once(fifo=fifo):
                    try:
                        with open(fifo, "w", encoding="utf-8") as f:
                            f.write('{"files": {"write": {"deny": [".env"]}}}')
                    except OSError:
                        pass

                writer = threading.Thread(target=write_once, daemon=True)
                writer.start()

                def release_the_writer(fifo=fifo, writer=writer):
                    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
                    try:
                        writer.join(timeout=5)
                    finally:
                        os.close(fd)

                self.addCleanup(release_the_writer)
                before = self._snapshot()
                status, out, err, watch_session_mock = self._run("--policy", name)
                self.assertEqual(
                    (status, out, err),
                    (2, "", f"[watch] policy file {shown} is not a regular file\n"),
                )
                watch_session_mock.assert_not_called()
                self.assertEqual(self._snapshot(), before)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_policy_pipe_with_no_writer_is_refused_at_once(self):
        # The open does not wait for a writer. One that did would still be
        # waiting when the guard looks, well after watch should have exited.
        fifo = self.root / "policy.fifo"
        os.mkfifo(fifo)
        self._write({"watchers": {"scope": {"policy": "policy.fifo"}}})
        for flags, config in ((("--policy", "policy.fifo"), None), ((), str(self.config))):
            with self.subTest(flags=flags, config=config):
                guard = _PipeGuard(fifo, delay=2.0)
                self.addCleanup(guard.stop)
                status, out, err, watch_session_mock = self._run(*flags, config=config)
                guard.stop()
                self.assertFalse(guard.opened.is_set(), "watch waited for a writer")
                self.assertEqual(
                    (status, out, err), (2, "", "[watch] policy file policy.fifo is not a regular file\n"),
                )
                watch_session_mock.assert_not_called()

    def test_a_config_file_policy_it_cannot_use_is_refused(self):
        # The --config file's watchers.scope.policy is checked as a given
        # --policy is: exit 2 for a file that can't be used, 1 for rules of
        # the wrong shape, before anything is read or written.
        (self.root / "dir.json").mkdir()
        (self.root / "bad.json").write_text("{not json")
        (self.root / "list.json").write_text("[]")
        (self.root / "latin1.json").write_bytes(b'{"files": {"write": {"deny": ["\xe9"]}}}')
        (self.root / "shape.json").write_text(json.dumps({"files": {"write": {"deny": ".env"}}}))
        for value, status_wanted, problem in (
            ("missing.json", 2, "policy file not found: missing.json\n"),
            ("dir.json", 2, "could not read policy file dir.json: "),
            ("bad.json", 2, "policy file bad.json is not valid JSON: "),
            ("list.json", 2, "policy file list.json does not hold a JSON object\n"),
            ("latin1.json", 2, "policy file latin1.json is not valid JSON: "),
            ("shape.json", 1, "policy file shape.json: policy field 'files.write.deny' must be a list of strings\n"),
            (".agent-scope.json", 2, "policy file not found: .agent-scope.json\n"),
            ("a\x00b", 2, "could not read policy file 'a\\x00b': the name holds a NUL character\n"),
        ):
            self._write({"watchers": {"scope": {"policy": value}}})
            for session in ("config-file", "missing-session"):
                with self.subTest(value=value, session=session):
                    before = self._snapshot()
                    status, out, err, watch_session_mock = self._run(
                        session=session, config=str(self.config),
                    )
                    self.assertEqual((status, out), (status_wanted, ""))
                    self.assertTrue(err.startswith(f"[watch] {problem}"), err)
                    watch_session_mock.assert_not_called()
                    self.assertEqual(self._snapshot(), before)
        # A given --policy replaces the file's, which is then not read, and
        # --policy '' means the default file, which may be missing.
        self._write({"watchers": {"scope": {"policy": "missing.json"}}})
        (self.root / "flag-scope.json").write_text(json.dumps({"files": {"write": {"deny": ["*.env"]}}}))
        config = self._config_for("--policy", "flag-scope.json", config=str(self.config))
        self.assertEqual(config.scope_rules.file_write_deny, ["*.env"])
        config = self._config_for("--policy", "", config=str(self.config))
        self.assertEqual((config.scope_policy, config.scope_rules), (".agent-scope.json", None))

    def test_a_config_file_policy_is_read_at_startup(self):
        (self.root / "file-scope.json").write_text(json.dumps({"files": {"write": {"deny": ["*.env"]}}}))
        self._write(self._FILE)
        config = self._config_for(config=str(self.config))
        self.assertTrue(config.scope_rules_read)
        self.assertEqual(config.scope_rules.file_write_deny, ["*.env"])

    def test_a_default_policy_file_it_cannot_use_does_not_stop_watch(self):
        # As before, a default .agent-scope.json that can't be used means no
        # scope check, and watch runs. It says so once, at startup.
        default = self.root / ".agent-scope.json"
        off = "; watch runs without the scope check\n"
        cases = [
            ("not JSON", lambda: default.write_text("{not json"),
             "[watch] policy file .agent-scope.json is not valid JSON: "),
            ("a list", lambda: default.write_text("[]"),
             f"[watch] policy file .agent-scope.json does not hold a JSON object{off}"),
            ("not UTF-8", lambda: default.write_bytes(b'{"files": {"write": {"deny": ["\xe9"]}}}'),
             "[watch] policy file .agent-scope.json is not valid JSON: "),
            ("a folder", default.mkdir, "[watch] could not read policy file .agent-scope.json: "),
            ("a section that is not an object", lambda: default.write_text('{"files": "nope"}'),
             f"[watch] policy file .agent-scope.json: a section is not an object{off}"),
        ]
        if hasattr(os, "mkfifo"):
            cases.append(("a pipe", lambda: os.mkfifo(default),
                          f"[watch] policy file .agent-scope.json is not a regular file{off}"))
        for label, make, line in cases:
            with self.subTest(label):
                _clear(default)
                make()
                guard = _PipeGuard(default, delay=2.0) if label == "a pipe" else None
                try:
                    status, out, err, watch_session_mock = self._run()
                finally:
                    if guard:
                        guard.stop()
                if guard:
                    self.assertFalse(guard.opened.is_set(), "watch waited for a writer")
                self.assertEqual((status, out), (0, ""))
                self.assertTrue(err.startswith(line) and err.endswith(off) and err.count("\n") == 1, err)
                config = watch_session_mock.call_args.args[2]
                self.assertEqual((config.scope_rules_read, config.scope_rules), (True, None))
        # A missing default file is no scope check and no warning; rules of
        # another shape that still parse are read as written, as before.
        _clear(default)
        status, out, err, watch_session_mock = self._run()
        self.assertEqual((status, out, err), (0, "", ""))
        self.assertEqual(watch_session_mock.call_args.args[2].scope_rules, None)
        default.write_text(json.dumps({"files": {"write": {"deny": ".env"}}}))
        status, out, err, watch_session_mock = self._run()
        self.assertEqual((status, out, err), (0, "", ""))
        self.assertEqual(watch_session_mock.call_args.args[2].scope_rules.file_write_deny, ".env")

    def test_without_a_given_policy_file_the_default_may_be_missing(self):
        self.assertFalse((self.root / ".agent-scope.json").exists())
        self.assertEqual(self._config_for().scope_policy, ".agent-scope.json")
        self.assertEqual(self._config_for("--policy", "").scope_policy, ".agent-scope.json")

    def test_max_context_pct_flag_is_applied(self):
        self.assertEqual(self._config_for().max_context_pct, 90)
        for value in ("1", "50", "100"):
            with self.subTest(value=value):
                self.assertEqual(self._config_for("--max-context-pct", value).max_context_pct,
                                 int(value))
        # 120,000 of claude-sonnet-4's 200,000 tokens is 60%.
        request = _make_event(
            EventType.LLM_REQUEST, 2.0, model="claude-sonnet-4", input_tokens=120_000,
        )
        cases = (
            ((), None, False),
            (("--max-context-pct", "50"), None, True),
            ((), {"max_context_pct": 50}, True),
            (("--max-context-pct", "50"), {"max_context_pct": 80}, True),
            (("--max-context-pct", "70"), {"max_context_pct": 50}, False),
        )
        for flags, document, fires in cases:
            with self.subTest(flags=flags, document=document):
                config_path = None
                if document is not None:
                    self._write(document)
                    config_path = str(self.config)
                config = self._config_for(*flags, config=config_path)
                violations = check_event(request, config, WatchState())
                self.assertEqual(
                    any(v.startswith("TokenBudgetWatcher:") for v in violations), fires,
                )

    def test_bad_max_context_pct_is_refused(self):
        line = "[watch] invalid --max-context-pct value: it must be a whole number from 1 to 100\n"
        for value in ("0", "101", "-5"):
            for config in (None, str(self.config)):
                self._assert_status_1((f"--max-context-pct={value}",), line, config=config)

    def test_bad_timeout_is_refused_with_or_without_a_config_file(self):
        line = "[watch] invalid --timeout value: cannot parse duration: 'soon'\n"
        for config in (None, str(self.config)):
            self._assert_status_1(("--timeout", "soon"), line, config=config)

    def test_help_still_shows_the_defaults(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            build_parser().parse_args(["watch", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        subparsers = next(
            action for action in self.parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        helps = {action.dest: action.help for action in subparsers.choices["watch"]._actions}
        defaults = (
            ("max_retries", "5"), ("max_cost", "10"), ("max_duration", "1800"),
            ("on_violation", "terminal"), ("max_context_pct", "90"),
        )
        for dest, default in defaults:
            with self.subTest(dest=dest):
                self.assertIn(f"(default: {default})", helps[dest])


# ---------------------------------------------------------------------------
# The scope policy is read once, at startup
# ---------------------------------------------------------------------------

_DENY_ENV = {"files": {"write": {"deny": ["**/*.env"]}}}
_DENY_PY = {"files": {"write": {"deny": ["**/*.py"]}}}


def _rewrite(path: Path) -> None:
    path.write_text(json.dumps(_DENY_PY))


def _replace(path: Path) -> None:
    other = path.with_name("other.json")
    other.write_text(json.dumps(_DENY_PY))
    os.replace(other, path)


def _delete(path: Path) -> None:
    path.unlink()


def _corrupt(path: Path) -> None:
    path.write_text("{not json")


def _make_folder(path: Path) -> None:
    path.unlink()
    path.mkdir()


def _clear(path: Path) -> None:
    """Remove the file, folder or pipe at *path*, if any.

    A test that fails can leave a pipe there, and writing to a pipe waits for
    a reader, so a path is always cleared before it is written.
    """
    if path.is_dir() and not path.is_symlink():
        path.rmdir()
    elif os.path.lexists(path):
        path.unlink()


class TestScopePolicyIsReadOnce(unittest.TestCase):
    """watch reads its scope policy at startup and enforces those rules for
    the whole run: what happens to the file afterwards changes no alert."""

    SESSION = "scope-once"
    SOURCES = ("--policy", "--config", "default")
    CHANGES = (
        ("rewritten", _rewrite),
        ("replaced", _replace),
        ("deleted", _delete),
        ("corrupted", _corrupt),
        ("made a folder", _make_folder),
    )

    @classmethod
    def setUpClass(cls):
        cls.parser = build_parser()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.trace_dir = self.root / "traces"
        self.store = TraceStore(self.trace_dir, redact=False)
        self.store.create_session(SessionMeta(session_id=self.SESSION, started_at=1.0))
        self.store.append_event(
            self.SESSION, _make_event(EventType.SESSION_START, 1.0, session_id=self.SESSION),
        )
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_STRACE_TENANT_ID", None)
        self.denied = f"ScopeWatcher: write to {self.root / 'a.env'} denied by policy"

    def _policy(self, source: str) -> tuple[Path, tuple[str, ...]]:
        """Write the policy that *source* names; return its path and the flags."""
        for name in (".agent-scope.json", "scope.json"):
            _clear(self.root / name)
        name = ".agent-scope.json" if source == "default" else "scope.json"
        path = self.root / name
        path.write_text(json.dumps(_DENY_ENV))
        if source == "--policy":
            return path, ("--policy", name)
        if source == "--config":
            (self.root / "watch.json").write_text(json.dumps({"watchers": {"scope": {"policy": name}}}))
            return path, ("--config", "watch.json")
        return path, ()

    def _edits(self):
        """Edit a.env, which the policy denies, and b.py, which it allows."""
        for ts, name in ((3.0, "a.env"), (4.0, "b.py")):
            yield _make_event(
                EventType.TOOL_CALL, ts, session_id=self.SESSION, tool_name="Write",
                arguments={"file_path": str(self.root / name), "content": "x"},
            )
        yield _make_event(EventType.SESSION_END, 5.0, session_id=self.SESSION, exit_code=0)

    def _watch(self, flags, during_tail=None, before_loop=None):
        """Run cmd_watch on the scripted edits; return its status, alerts and output.

        *before_loop* runs after cmd_watch has read the policy, before
        watch_session starts; *during_tail* runs once watch is tailing,
        before the first edit.
        """
        out = io.StringIO()

        def tail(events_file, poll_interval=0.5):
            if during_tail:
                during_tail()
            yield from self._edits()

        def watch(*args, **kwargs):
            if before_loop:
                before_loop()
            return watch_session(*args, out=out, **kwargs)

        argv = ["--trace-dir", str(self.trace_dir), "watch", self.SESSION, *flags]
        err = io.StringIO()
        with patch("agent_trace.watch._tail_events", side_effect=tail), \
                patch("agent_trace.watch._dispatch_alert") as alert, \
                patch("agent_trace.watch.watch_session", side_effect=watch), \
                redirect_stderr(err):
            status = cmd_watch(self.parser.parse_args(argv))
        return status, [entry.args[0] for entry in alert.call_args_list], err.getvalue() + out.getvalue()

    def _assert_unchanged(self, flags, **when):
        status, alerts, output = self._watch(flags, **when)
        self.assertEqual((status, alerts), (0, [self.denied]))
        self.assertIn("[watch] Session ended (", output)
        self.assertNotIn("policy", output)

    def test_a_change_after_startup_changes_no_alert(self):
        for source in self.SOURCES:
            for label, change in self.CHANGES:
                with self.subTest(source=source, change=label):
                    path, flags = self._policy(source)
                    self._assert_unchanged(flags, during_tail=partial(change, path))

    def test_a_change_before_the_watch_loop_changes_no_alert(self):
        # cmd_watch read the policy; watch_session does not read it again.
        for source in self.SOURCES:
            for label, change in self.CHANGES:
                with self.subTest(source=source, change=label):
                    path, flags = self._policy(source)
                    self._assert_unchanged(flags, before_loop=partial(change, path))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_policy_that_becomes_a_pipe_changes_no_alert(self):
        for source in self.SOURCES:
            for when in ("during_tail", "before_loop"):
                with self.subTest(source=source, when=when):
                    path, flags = self._policy(source)
                    guards = []

                    def make_pipe(path=path, guards=guards):
                        path.unlink()
                        os.mkfifo(path)
                        # A build that opens it again gets {} and goes on.
                        guards.append(_PipeGuard(path, feed=b"{}"))

                    try:
                        status, alerts, output = self._watch(flags, **{when: make_pipe})
                    finally:
                        for guard in guards:
                            guard.stop()
                    self.assertFalse(guards[0].opened.is_set(), "watch opened the policy pipe")
                    self.assertEqual((status, alerts), (0, [self.denied]))
                    self.assertNotIn("policy", output)

    def test_watch_session_reads_the_policy_once_before_the_first_event(self):
        # A caller other than cmd_watch passes a config nobody has read.
        path = self.root / "scope.json"
        for label, change in self.CHANGES:
            with self.subTest(change=label):
                _clear(path)
                path.write_text(json.dumps(_DENY_ENV))

                def tail(events_file, poll_interval=0.5, change=change):
                    change(path)
                    yield from self._edits()

                out = io.StringIO()
                with patch("agent_trace.watch._tail_events", side_effect=tail), \
                        patch("agent_trace.watch._dispatch_alert") as alert:
                    watch_session(self.store, self.SESSION, WatcherConfig(scope_policy=str(path)), out=out)
                self.assertEqual([entry.args[0] for entry in alert.call_args_list], [self.denied])
                self.assertNotIn("policy", out.getvalue())

    def test_each_read_replaces_the_rules(self):
        path = self.root / "scope.json"
        path.write_text(json.dumps(_DENY_ENV))
        config = WatcherConfig(scope_policy=str(path))
        config.read_scope_policy()
        self.assertEqual(config.scope_rules.file_write_deny, ["**/*.env"])
        for change in (_delete, _make_folder):
            with self.subTest(change=change.__name__):
                _clear(path)
                path.write_text(json.dumps(_DENY_ENV))
                config.read_scope_policy()
                change(path)
                config.read_scope_policy(out=io.StringIO())
                self.assertEqual((config.scope_rules_read, config.scope_rules), (True, None))

    def test_check_event_never_opens_the_policy_file(self):
        path = self.root / "scope.json"
        path.write_text(json.dumps(_DENY_ENV))
        config = _default_config(scope_policy=str(path))
        config.read_scope_policy()
        event = next(self._edits())
        with patch("agent_trace.audit.read_policy_file") as read, \
                patch("pathlib.Path.read_text") as read_text, \
                patch("agent_trace.fileutil.os.open") as os_open:
            self.assertEqual(check_event(event, config, WatchState()), [self.denied])
        read.assert_not_called()
        read_text.assert_not_called()
        os_open.assert_not_called()


@unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
class TestScopePolicyLive(unittest.TestCase):
    """The real CLI enforces the rules it read at startup, whatever the
    policy path names later, and --timeout fires as set."""

    SESSION = "scope-live"
    # Each step takes watch well under 2 seconds.
    WAIT = 30.0

    @staticmethod
    def _stop(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=30)

    def _start(self, source):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for folder in ("home", "tmp"):
            (root / folder).mkdir()
        trace_dir = root / "traces"
        store = TraceStore(trace_dir, redact=False)
        store.create_session(SessionMeta(session_id=self.SESSION, started_at=time.time()))
        name = ".agent-scope.json" if source == "default" else "scope.json"
        policy = root / name
        policy.write_text(json.dumps(_DENY_ENV))
        flags = []
        if source == "--policy":
            flags = ["--policy", name]
        elif source == "--config":
            (root / "watch.json").write_text(json.dumps({"watchers": {"scope": {"policy": name}}}))
            flags = ["--config", "watch.json"]
        env = without_telemetry({
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"),
            "PYTHONPATH": str(Path(agent_trace.__file__).resolve().parents[1]),
            "PYTHONUNBUFFERED": "1",
        })
        log = root / "watch.log"
        with open(log, "wb") as log_file:
            proc = subprocess.Popen(
                [
                    sys.executable, "-m", "agent_trace.cli", "--trace-dir", str(trace_dir),
                    "watch", self.SESSION, "--dry-run", "--timeout", "3s", *flags,
                ],
                cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        self.addCleanup(self._stop, proc)
        return {"root": root, "store": store, "policy": policy, "proc": proc, "log": log, "guard": None}

    def _output(self, run):
        return run["log"].read_bytes().decode("utf-8", errors="replace")

    def _wait(self, run, done, what):
        deadline = time.monotonic() + self.WAIT
        while not done():
            guard = run["guard"]
            if guard is not None and guard.opened.is_set():
                self.fail(f"watch opened the policy pipe while waiting for {what}:\n{self._output(run)}")
            if run["proc"].poll() is not None:
                self.fail(f"watch exited while waiting for {what}:\n{self._output(run)}")
            if time.monotonic() > deadline:
                self.fail(f"no {what} after {self.WAIT:.0f}s:\n{self._output(run)}")
            time.sleep(0.05)

    def _edit(self, run, name):
        run["store"].append_event(self.SESSION, _make_event(
            EventType.TOOL_CALL, time.time(), session_id=self.SESSION, tool_name="Write",
            arguments={"file_path": str(run["root"] / name), "content": "x"},
        ))

    def _alert(self, run, name):
        return f"ScopeWatcher: write to {run['root'] / name} denied by policy"

    def test_a_policy_that_becomes_a_pipe_changes_nothing(self):
        from agent_trace.postmortem import heartbeat_path

        runs = {source: self._start(source) for source in ("--policy", "--config", "default")}
        for run in runs.values():
            # The heartbeat is written once watch tails the events file.
            self._wait(run, heartbeat_path(run["store"], self.SESSION).exists, "heartbeat")
            self._edit(run, "a.env")
        for run in runs.values():
            self._wait(run, lambda run=run: self._alert(run, "a.env") in self._output(run), "first alert")
            run["policy"].unlink()
            os.mkfifo(run["policy"])
            # A build that opens the pipe waits there until the guard stops.
            run["guard"] = _PipeGuard(run["policy"], hold=True)
            self.addCleanup(run["guard"].stop)
            self._edit(run, "b.env")
        for source, run in runs.items():
            with self.subTest(source=source):
                self._wait(run, lambda run=run: self._alert(run, "b.env") in self._output(run), "second alert")
                self._wait(run, lambda run=run: "DurationWatcher:" in self._output(run), "--timeout alert")
                run["store"].append_event(self.SESSION, _make_event(
                    EventType.SESSION_END, time.time(), session_id=self.SESSION, exit_code=0,
                ))
                self.assertEqual(run["proc"].wait(timeout=self.WAIT), 0, self._output(run))
                output = self._output(run)
                self.assertFalse(run["guard"].opened.is_set(), output)
                for name in ("a.env", "b.env"):
                    self.assertEqual(output.count(self._alert(run, name)), 1, output)
                self.assertNotIn("policy file", output)


@unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
class TestRuntimeFilesThatAreNotRegular(unittest.TestCase):
    """The files watch reads again while it runs are opened without waiting
    for a writer, and are not read when they are not regular files."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_a_pause_marker_that_is_a_pipe_is_not_read(self):
        from agent_trace.watch import _editor_wants_pause

        store = TraceStore(self.root / "traces", redact=False)
        store.base_dir.mkdir(parents=True, exist_ok=True)
        marker = store.base_dir / ".pause-request"
        os.mkfifo(marker)
        # The read opens the pipe for a moment without waiting, so the
        # guard looks only once the read should long be over.
        guard = _PipeGuard(marker, feed=b"other-session", delay=2.0)
        self.addCleanup(guard.stop)
        try:
            wants_pause = _editor_wants_pause(store, "s1")
        finally:
            guard.stop()
        self.assertFalse(guard.opened.is_set(), "the marker read waited on the pipe")
        self.assertIsNone(wants_pause)
        marker.unlink()
        marker.write_text("s1")
        self.assertTrue(_editor_wants_pause(store, "s1"))

    def test_an_events_file_that_becomes_a_pipe_is_not_read(self):
        from agent_trace.watch import _IDLE_SENTINEL, _tail_events

        events_file = self.root / "events.ndjson"
        first = _make_event(EventType.TOOL_CALL, 1.0, tool_name="Bash").to_json() + "\n"
        events_file.write_text(first)
        tail = _tail_events(events_file, poll_interval=0.01)
        self.addCleanup(tail.close)
        self.assertIs(next(tail), _IDLE_SENTINEL)
        events_file.unlink()
        os.mkfifo(events_file)
        # Each read opens the pipe for a moment without waiting, so the
        # guard looks only once the read should long be over.
        for _ in range(3):
            guard = _PipeGuard(events_file, delay=2.0)
            self.addCleanup(guard.stop)
            try:
                item = next(tail)
            finally:
                guard.stop()
            self.assertFalse(guard.opened.is_set(), "the tail waited on the events pipe")
            self.assertIs(item, _IDLE_SENTINEL)
        # A regular file there again is read on from where the tail was.
        events_file.unlink()
        later = _make_event(EventType.TOOL_RESULT, 2.0, content="ok").to_json() + "\n"
        events_file.write_text(first + later)
        self.assertEqual(next(tail).event_type, EventType.TOOL_RESULT)

    def test_an_events_file_that_is_a_pipe_at_startup_is_refused(self):
        # watch_session refuses a path that is not a regular file when it
        # looks the file up; this is the open of a path that changed since.
        from agent_trace.watch import _tail_events

        events_file = self.root / "events.ndjson"
        os.mkfifo(events_file)
        start = _make_event(EventType.SESSION_START, 1.0, cwd="/app").to_json() + "\n"
        guard = _PipeGuard(events_file, feed=start.encode(), delay=2.0)
        self.addCleanup(guard.stop)
        tail = _tail_events(events_file, poll_interval=0.01)
        self.addCleanup(tail.close)
        try:
            with self.assertRaises(ValueError) as ctx:
                next(tail)
        finally:
            guard.stop()
        self.assertFalse(guard.opened.is_set(), "the startup open waited on the events pipe")
        self.assertEqual(str(ctx.exception), "event stream is not a regular file")

    def test_the_startup_cwd_read_does_not_wait_on_a_pipe(self):
        # _tail_events opens the events file again to find the session's cwd.
        from agent_trace.watch import _startup_session_cwd

        events_file = self.root / "events.ndjson"
        os.mkfifo(events_file)
        start = _make_event(EventType.SESSION_START, 1.0, cwd="/app").to_json() + "\n"
        guard = _PipeGuard(events_file, feed=start.encode(), delay=2.0)
        self.addCleanup(guard.stop)
        try:
            cwd = _startup_session_cwd(events_file, len(start))
        finally:
            guard.stop()
        self.assertFalse(guard.opened.is_set(), "the cwd read waited on the events pipe")
        self.assertEqual(cwd, "")

    def test_an_approval_request_that_is_a_pipe_is_not_read(self):
        # watch reads the request on every poll while it holds the pause.
        from agent_trace.approval import ApprovalRequest, _request_path
        from agent_trace.watch import PAUSE_APPROVAL, _check_approval_decision

        store = TraceStore(self.root / "traces", redact=False)
        request = ApprovalRequest(request_id="abcdefabcdef", session_id="s1", state="approved")
        path = _request_path(store, request.request_id)
        path.parent.mkdir(parents=True)
        os.mkfifo(path)
        state = WatchState(agent_pid=4242, session_id="s1")
        state.pause_owner = PAUSE_APPROVAL
        state.approval_request_id = request.request_id
        out = io.StringIO()
        guard = _PipeGuard(path, feed=request.to_json().encode(), delay=2.0)
        self.addCleanup(guard.stop)
        try:
            _check_approval_decision(store, state, out)
        finally:
            guard.stop()
        self.assertFalse(guard.opened.is_set(), "the request read waited on the pipe")
        # Nothing was read, so watch still holds the approval pause.
        self.assertEqual(state.pause_owner, PAUSE_APPROVAL)
        self.assertEqual(state.approval_request_id, request.request_id)
        self.assertEqual(out.getvalue(), "")

    def test_the_post_mortem_reads_do_not_wait_on_a_pipe(self):
        # The store checks each session file before it opens it. Here the
        # path becomes a pipe between the two.
        from agent_trace.watch import _write_watchdog_postmortem

        for name in ("events.ndjson", "meta.json"):
            with self.subTest(name=name):
                store = TraceStore(self.root / name / "traces", redact=False)
                store.create_session(SessionMeta(session_id="s1", started_at=1.0))
                store.append_event("s1", _make_event(EventType.TOOL_CALL, 2.0, tool_name="Bash"))
                path = store._session_dir("s1") / name
                feed = (
                    SessionMeta(session_id="s1", started_at=1.0).to_json() if name == "meta.json"
                    else _make_event(EventType.TOOL_CALL, 2.0, tool_name="Bash").to_json() + "\n"
                )
                real = TraceStore._session_file

                def swap(self_, session_id, file_name, kind, real=real, name=name):
                    found = real(self_, session_id, file_name, kind)
                    if file_name == name and not stat.S_ISFIFO(os.lstat(found).st_mode):
                        found.unlink()
                        os.mkfifo(found)
                    return found

                guard = _PipeGuard(path, feed=feed.encode(), delay=2.0)
                self.addCleanup(guard.stop)
                state = WatchState(start_time=time.time(), session_id="s1")
                err = io.StringIO()
                try:
                    with patch.object(TraceStore, "_session_file", swap), redirect_stderr(err):
                        written = _write_watchdog_postmortem(store, "s1", state, reason="r")
                finally:
                    guard.stop()
                self.assertFalse(guard.opened.is_set(), f"the {name} read waited on the pipe")
                self.assertIsNone(written)
                self.assertFalse((store._session_dir("s1") / "watchdog-postmortem.json").exists())


def _saturated_request(ts: float, session_id: str = "s1") -> TraceEvent:
    """An LLM request that fills 95% of its context window."""
    return _make_event(
        EventType.LLM_REQUEST, ts, session_id=session_id,
        input_tokens=190_000, context_window=200_000,
    )


@unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
class TestWatchWritesOnlyRegularFiles(unittest.TestCase):
    """watch writes its logs and markers only to regular files. A path that
    is something else is reported once and watch goes on: an alert still
    pauses or kills."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        _clear_notify_env(self)

    def _store(self, *events):
        store = TraceStore(self.root / "traces", redact=False)
        store.create_session(SessionMeta(session_id="s1", started_at=1.0))
        for event in events:
            store.append_event("s1", event)
        return store

    def _guarded(self, path, call):
        """Run *call* with a guard on the pipe at *path*; return its result."""
        guard = _PipeWriteGuard(path)
        self.addCleanup(guard.stop)
        try:
            return call()
        finally:
            guard.stop()
            self.assertFalse(
                guard.opened.is_set() or guard.wrote.is_set(),
                f"the write waited on the pipe; it wrote {bytes(guard.data)!r}",
            )

    def test_an_alert_log_that_is_a_pipe_is_not_written(self):
        log = self.root / "alerts.log"
        os.mkfifo(log)
        err = io.StringIO()
        with redirect_stderr(err):
            self._guarded(log, lambda: _alert_file("RetryWatcher: retried", str(log)))
        self.assertEqual(err.getvalue(), "[watch] Could not write alert log: not a regular file\n")
        self.assertTrue(stat.S_ISFIFO(os.lstat(log).st_mode))

    def test_an_alert_log_pipe_that_something_reads_gets_nothing(self):
        # With a reader there, the pipe opens at once, so the type check on
        # the open descriptor is what refuses it.
        log = self.root / "alerts.log"
        os.mkfifo(log)
        reader = os.open(log, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        err = io.StringIO()
        with redirect_stderr(err):
            _alert_file("RetryWatcher: retried", str(log))
        try:
            data = os.read(reader, 65536)
        except BlockingIOError:
            data = b""
        self.assertEqual(data, b"")
        self.assertEqual(err.getvalue(), "[watch] Could not write alert log: not a regular file\n")

    def test_an_alert_log_that_is_a_symbolic_link_is_not_followed(self):
        target = self.root / "elsewhere.txt"
        target.write_text("kept\n")
        log = self.root / "alerts.log"
        try:
            log.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symbolic link here")
        err = io.StringIO()
        with redirect_stderr(err):
            _alert_file("RetryWatcher: retried", str(log))
        self.assertEqual(target.read_text(), "kept\n")
        self.assertRegex(err.getvalue(), r"\A\[watch\] Could not write alert log: [^\n]+\n\Z")

    @unittest.skipUnless(hasattr(os, "link"), "needs hard links")
    def test_an_alert_log_with_another_name_is_not_written(self):
        target = self.root / "elsewhere.txt"
        target.write_text("kept\n")
        log = self.root / "alerts.log"
        try:
            os.link(target, log)
        except OSError:
            self.skipTest("cannot create a hard link here")
        err = io.StringIO()
        with redirect_stderr(err):
            _alert_file("RetryWatcher: retried", str(log))
            _alert_file("RetryWatcher: retried again", str(log))
        self.assertEqual(target.read_text(), "kept\n")
        self.assertRegex(err.getvalue(), r"\A\[watch\] Could not write alert log: [^\n]+\n\Z")

    def test_an_alert_still_pauses_or_kills_when_its_log_is_a_pipe(self):
        for action, target in (("kill", "_kill_process"), ("pause", "_pause_process")):
            with self.subTest(action=action):
                log = self.root / f"{action}-alerts.log"
                os.mkfifo(log)
                config = WatcherConfig(on_violation=action, alert_log=str(log))
                # None: SIGSTOP was sent. True: SIGTERM was sent.
                sent = None if action == "pause" else True
                err = io.StringIO()
                with patch(f"agent_trace.watch.{target}", return_value=sent) as signal_mock, \
                        patch("agent_trace.watch.pid_reused", return_value=False), \
                        patch("agent_trace.watch._alert_terminal"), \
                        redirect_stderr(err):
                    self._guarded(log, lambda config=config: _dispatch_alert(
                        "RetryWatcher: retried", config, WatchState(agent_pid=4242),
                    ))
                self.assertEqual(signal_mock.call_args.args[0], 4242)
                self.assertEqual(
                    err.getvalue(), "[watch] Could not write alert log: not a regular file\n",
                )

    def test_a_path_watch_cannot_write_is_reported_once_a_run(self):
        blocker = self.root / "not-a-folder"
        blocker.write_text("")
        log = str(blocker / "alerts.log")
        other = str(blocker / "other.log")
        err = io.StringIO()
        with redirect_stderr(err):
            _alert_file("first", log)
            _alert_file("second", log)
            _alert_file("third", other)
        self.assertEqual(err.getvalue().count("[watch] Could not write alert log:"), 2, err.getvalue())
        # A new run reports the path again.
        store = self._store()
        end = _make_event(EventType.SESSION_END, 3.0)
        err = io.StringIO()
        with patch("agent_trace.watch._tail_events", lambda _path, poll_interval=0.5: iter([end])), \
                redirect_stderr(err):
            watch_session(store, "s1", WatcherConfig(alert_log=log), out=io.StringIO())
            _alert_file("fourth", log)
            _alert_file("fifth", log)
        self.assertEqual(err.getvalue().count("[watch] Could not write alert log:"), 1, err.getvalue())

    def test_the_heartbeat_replaces_a_pipe(self):
        from agent_trace.postmortem import heartbeat_path, write_heartbeat

        store = self._store()
        path = heartbeat_path(store, "s1")
        os.mkfifo(path)
        self._guarded(path, lambda: write_heartbeat(store, "s1", agent_pid=4242))
        self.assertTrue(stat.S_ISREG(os.lstat(path).st_mode))
        self.assertEqual(json.loads(path.read_text())["agent_pid"], 4242)

    def test_the_post_mortem_replaces_a_pipe(self):
        from agent_trace.watch import _write_watchdog_postmortem

        store = self._store(_make_event(EventType.TOOL_CALL, 2.0, tool_name="Bash"))
        path = store._session_dir("s1") / "watchdog-postmortem.json"
        os.mkfifo(path)
        state = WatchState(start_time=time.time(), session_id="s1")
        written = self._guarded(
            path, lambda: _write_watchdog_postmortem(store, "s1", state, reason="budget"),
        )
        self.assertEqual(written, path)
        self.assertTrue(stat.S_ISREG(os.lstat(path).st_mode))
        self.assertEqual(json.loads(path.read_text())["reason"], "budget")

    def test_a_post_mortem_watch_cannot_write_is_reported_and_the_kill_goes_on(self):
        store = self._store(_make_event(EventType.TOOL_CALL, 2.0, tool_name="Bash"))
        (store._session_dir("s1") / "watchdog-postmortem.json").mkdir()
        config = WatcherConfig(on_violation="kill", alert_log=str(self.root / "alerts.log"))
        err = io.StringIO()
        with patch("agent_trace.watch._kill_process", return_value=True) as kill, \
                patch("agent_trace.watch.pid_reused", return_value=False), \
                patch("agent_trace.watch._invoke_on_death") as on_death, \
                patch("agent_trace.watch._alert_terminal"), \
                redirect_stderr(err):
            config.on_death_cmd = "true"
            _dispatch_alert(
                "RetryWatcher: retried", config, WatchState(agent_pid=4242, session_id="s1"),
                store=store, session_id="s1",
            )
        self.assertEqual(kill.call_args.args[0], 4242)
        on_death.assert_called_once_with("true", None)
        self.assertRegex(err.getvalue(), r"\A\[watch\] Could not write post-mortem: [^\n]+\n\Z")

    def test_a_session_folder_refused_at_the_post_mortem_still_runs_on_death(self):
        # The store checks the session folder when watch reads the session,
        # and again when it names the post-mortem. Here only the second check
        # refuses it, as when the folder changed in between.
        store = self._store(_make_event(EventType.TOOL_CALL, 2.0, tool_name="Bash"))
        real = TraceStore._session_dir

        def refuse_for_the_post_mortem(self_, session_id, real=real):
            if sys._getframe(1).f_code.co_name == "_write_watchdog_postmortem":
                raise ValueError("refusing symlinked session directory")
            return real(self_, session_id)

        config = WatcherConfig(on_violation="kill", alert_log=str(self.root / "alerts.log"))
        config.on_death_cmd = "true"
        err = io.StringIO()
        with patch.object(TraceStore, "_session_dir", refuse_for_the_post_mortem), \
                patch("agent_trace.watch._kill_process", return_value=True) as kill, \
                patch("agent_trace.watch.pid_reused", return_value=False), \
                patch("agent_trace.watch._invoke_on_death") as on_death, \
                patch("agent_trace.watch._alert_terminal"), \
                redirect_stderr(err):
            _dispatch_alert(
                "RetryWatcher: retried", config, WatchState(agent_pid=4242, session_id="s1"),
                store=store, session_id="s1",
            )
        self.assertEqual(kill.call_args.args[0], 4242)
        on_death.assert_called_once_with("true", None)
        self.assertEqual(
            err.getvalue(),
            "[watch] Could not write post-mortem: refusing symlinked session directory\n",
        )

    def test_a_checkpoint_path_that_becomes_a_pipe_is_replaced(self):
        # The store refuses a checkpoint path that is not a regular file when
        # it checks it. Here the path becomes a pipe right after the check.
        from agent_trace.compaction import write_checkpoint

        store = self._store()
        path = store.checkpoint_path("s1")
        real = TraceStore.checkpoint_path

        def swap(self_, session_id, real=real):
            found = real(self_, session_id)
            found.parent.mkdir(parents=True, exist_ok=True)
            os.mkfifo(found)
            return found

        with patch.object(TraceStore, "checkpoint_path", swap):
            written = self._guarded(
                path, lambda: write_checkpoint(store, "s1", events=[_saturated_request(2.0)]),
            )
        self.assertEqual(written, path)
        self.assertTrue(stat.S_ISREG(os.lstat(path).st_mode))
        self.assertIn("s1", path.read_text())

    def test_watch_goes_on_when_it_cannot_write_its_heartbeat_or_checkpoint(self):
        from agent_trace.compaction import CompactionCheckpointWatcher
        from agent_trace.postmortem import heartbeat_path

        store = self._store(_saturated_request(2.0))
        heartbeat_path(store, "s1").mkdir()
        store.checkpoint_path("s1").mkdir(parents=True)
        checkpoints = CompactionCheckpointWatcher(store, "s1", checkpoint_at=0.8)
        events = [_saturated_request(3.0), _make_event(EventType.SESSION_END, 4.0)]
        out = io.StringIO()
        with patch("agent_trace.watch._tail_events", lambda _path, poll_interval=0.5: iter(events)):
            watch_session(
                store, "s1", WatcherConfig(alert_log=str(self.root / "alerts.log")), out=out,
                checkpoint_watcher=checkpoints,
            )
        text = out.getvalue()
        self.assertIn("[watch] Session ended (2 events", text)
        self.assertEqual(text.count("[watch] Could not write heartbeat:"), 1, text)
        self.assertEqual(text.count("[watch] Could not write compaction checkpoint:"), 1, text)
        # The heartbeat path was reported already, so its removal says nothing.
        self.assertNotIn("Could not remove heartbeat", text)

    def test_watch_goes_on_when_a_later_checkpoint_cannot_be_written(self):
        from agent_trace.compaction import CompactionCheckpointWatcher

        store = self._store(_make_event(
            EventType.LLM_REQUEST, 2.0, input_tokens=10_000, context_window=200_000,
        ))
        store.checkpoint_path("s1").mkdir(parents=True)
        checkpoints = CompactionCheckpointWatcher(store, "s1", checkpoint_at=0.8)
        compacted = _make_event(EventType.LLM_REQUEST, 4.0, input_tokens=10_000, context_window=200_000)
        # Two checkpoints come due while watch tails: the second after the
        # context was compacted and filled again.
        events = [
            _saturated_request(3.0), compacted, _saturated_request(5.0),
            _make_event(EventType.SESSION_END, 6.0),
        ]
        out = io.StringIO()
        with patch("agent_trace.watch._tail_events", lambda _path, poll_interval=0.5: iter(events)):
            watch_session(
                store, "s1", WatcherConfig(alert_log=str(self.root / "alerts.log")), out=out,
                checkpoint_watcher=checkpoints,
            )
        text = out.getvalue()
        self.assertIn("[watch] Session ended (4 events", text)
        self.assertEqual(text.count("[watch] Could not write compaction checkpoint:"), 1, text)

    def test_a_heartbeat_or_post_mortem_that_is_a_symbolic_link_is_not_followed(self):
        from agent_trace.postmortem import heartbeat_path, write_heartbeat
        from agent_trace.watch import _write_watchdog_postmortem

        store = self._store(_make_event(EventType.TOOL_CALL, 2.0, tool_name="Bash"))
        target = self.root / "elsewhere.txt"
        target.write_text("kept\n")
        heartbeat = heartbeat_path(store, "s1")
        post_mortem = store._session_dir("s1") / "watchdog-postmortem.json"
        try:
            heartbeat.symlink_to(target)
            post_mortem.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symbolic link here")
        with self.assertRaises(ValueError):
            write_heartbeat(store, "s1", agent_pid=4242)
        state = WatchState(start_time=time.time(), session_id="s1")
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertIsNone(_write_watchdog_postmortem(store, "s1", state, reason="r"))
        self.assertEqual(target.read_text(), "kept\n")
        self.assertTrue(heartbeat.is_symlink() and post_mortem.is_symlink())
        self.assertRegex(err.getvalue(), r"\A\[watch\] Could not write post-mortem: [^\n]+\n\Z")

    def test_watch_goes_on_when_its_heartbeat_path_is_a_symbolic_link(self):
        from agent_trace.postmortem import heartbeat_path

        store = self._store()
        target = self.root / "elsewhere.txt"
        target.write_text("kept\n")
        try:
            heartbeat_path(store, "s1").symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symbolic link here")
        events = [_make_event(EventType.SESSION_END, 3.0)]
        out = io.StringIO()
        with patch("agent_trace.watch._tail_events", lambda _path, poll_interval=0.5: iter(events)):
            watch_session(store, "s1", WatcherConfig(alert_log=str(self.root / "alerts.log")), out=out)
        text = out.getvalue()
        self.assertIn("[watch] Session ended (1 events", text)
        self.assertEqual(text.count("[watch] Could not write heartbeat:"), 1, text)
        self.assertEqual(target.read_text(), "kept\n")

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_a_new_heartbeat_post_mortem_or_checkpoint_is_owner_only(self):
        from agent_trace.compaction import write_checkpoint
        from agent_trace.postmortem import heartbeat_path, write_heartbeat
        from agent_trace.watch import _write_watchdog_postmortem

        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)
        store = self._store(_make_event(EventType.TOOL_CALL, 2.0, tool_name="Bash"))
        write_heartbeat(store, "s1", agent_pid=4242)
        state = WatchState(start_time=time.time(), session_id="s1")
        post_mortem = _write_watchdog_postmortem(store, "s1", state, reason="r")
        checkpoint = write_checkpoint(store, "s1", events=[_saturated_request(2.0)])
        for path in (heartbeat_path(store, "s1"), post_mortem, checkpoint):
            with self.subTest(path=path.name):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    @unittest.skipUnless(hasattr(os, "link"), "needs hard links")
    def test_the_tenant_audit_is_not_appended_to_a_file_with_another_name(self):
        store = self._store()
        store.base_dir.mkdir(parents=True, exist_ok=True)
        target = self.root / "elsewhere.txt"
        target.write_text("kept\n")
        try:
            os.link(target, store.base_dir / "tenant-audit.ndjson")
        except OSError:
            self.skipTest("cannot create a hard link here")
        with self.assertRaises(OSError) as ctx:
            store._append_tenant_audit({"action": "probe"})
        self.assertEqual(ctx.exception.errno, errno.EMLINK)
        self.assertEqual(target.read_text(), "kept\n")
        # watch --tenant refuses it as any tenant assignment it can't finish.
        args = build_parser().parse_args([
            "--trace-dir", str(store.base_dir), "watch", "s1", "--tenant-id", "t1",
        ])
        err = io.StringIO()
        with patch("agent_trace.watch.watch_session") as monitor, redirect_stderr(err):
            self.assertEqual(cmd_watch(args), 1)
        monitor.assert_not_called()
        self.assertRegex(err.getvalue(), r"\A\[watch\] could not assign tenant: [^\n]+\n\Z")
        self.assertEqual(target.read_text(), "kept\n")

    def test_the_tenant_audit_append_at_startup_does_not_wait(self):
        # watch --tenant tags the session before it starts. The store checks
        # the audit file before each use; here it becomes a pipe after each.
        store = self._store(_make_event(EventType.TOOL_CALL, 2.0, tool_name="Bash"))
        audit = store.base_dir / "tenant-audit.ndjson"
        real = TraceStore._store_file

        def swap(self_, name, kind, real=real):
            if name == audit.name and os.path.lexists(audit):
                audit.unlink()  # so this check passes, as it would before a swap
            found = real(self_, name, kind)
            if name == audit.name:
                os.mkfifo(found)
            return found

        reader_guard = _PipeGuard(audit, delay=2.0)
        self.addCleanup(reader_guard.stop)
        with patch.object(TraceStore, "_store_file", swap):
            try:
                with self.assertRaises(OSError):
                    self._guarded(audit, lambda: store.tag_session("s1", "t1"))
            finally:
                reader_guard.stop()
        self.assertFalse(reader_guard.opened.is_set(), "the audit read waited on the pipe")

    def test_the_tenant_audit_is_not_appended_through_a_link(self):
        # The store refuses a linked audit file when it checks the path.
        # Here the link appears right after the check.
        store = self._store()
        audit = store.base_dir / "tenant-audit.ndjson"
        target = self.root / "elsewhere.txt"
        target.write_text("kept\n")
        try:
            (self.root / "probe-link").symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symbolic link here")
        real = TraceStore._store_file

        def swap(self_, name, kind, real=real):
            found = real(self_, name, kind)
            if name == audit.name:
                found.symlink_to(target)
            return found

        with patch.object(TraceStore, "_store_file", swap):
            with self.assertRaises(OSError):
                store._append_tenant_audit({"action": "probe"})
        self.assertEqual(target.read_text(), "kept\n")


@unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
class TestWatchFilesLive(unittest.TestCase):
    """The real CLI kills at --timeout and exits when its alert log,
    heartbeat and post-mortem paths are pipes."""

    SESSION = "files-live"
    # watch kills about 2 seconds after it starts.
    WAIT = 30.0

    def test_a_timeout_kill_goes_ahead(self):
        from agent_trace.postmortem import heartbeat_path

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for folder in ("home", "tmp"):
            (root / folder).mkdir()
        trace_dir = root / "traces"
        store = TraceStore(trace_dir, redact=False)
        store.create_session(SessionMeta(session_id=self.SESSION, started_at=time.time()))
        # The alert log is .agent-traces/alerts.log in watch's working folder.
        log = root / ".agent-traces" / "alerts.log"
        log.parent.mkdir()
        pipes = (
            log,
            heartbeat_path(store, self.SESSION),
            store._session_dir(self.SESSION) / "watchdog-postmortem.json",
        )
        guards = []
        for pipe in pipes:
            os.mkfifo(pipe)
            # A build that waits on a pipe is let go only after the test has
            # given up on the kill, so the wait is what fails it.
            guard = _PipeWriteGuard(pipe, delay=self.WAIT)
            self.addCleanup(guard.stop)
            guards.append(guard)
        agent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (agent.poll() is None and agent.kill(), agent.wait(timeout=30)))
        env = without_telemetry({
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"),
            "PYTHONPATH": str(Path(agent_trace.__file__).resolve().parents[1]),
            "PYTHONUNBUFFERED": "1",
        })
        output = root / "watch.log"
        with open(output, "wb") as output_file:
            proc = subprocess.Popen(
                [
                    sys.executable, "-m", "agent_trace.cli", "--trace-dir", str(trace_dir),
                    "watch", self.SESSION, "--agent-pid", str(agent.pid), "--timeout", "2s",
                ],
                cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=output_file,
                stderr=subprocess.STDOUT,
            )
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=30)))

        def shown():
            return output.read_bytes().decode("utf-8", errors="replace")

        try:
            status = agent.wait(timeout=self.WAIT)
        except subprocess.TimeoutExpired:
            self.fail(f"watch did not kill the agent within {self.WAIT:.0f}s:\n{shown()}")
        self.assertEqual(status, -signal.SIGTERM, shown())
        store.append_event(self.SESSION, _make_event(
            EventType.SESSION_END, time.time(), session_id=self.SESSION, exit_code=0,
        ))
        self.assertEqual(proc.wait(timeout=self.WAIT), 0, shown())
        for guard in guards:
            guard.stop()
            self.assertFalse(guard.opened.is_set() or guard.wrote.is_set(), shown())
        text = shown()
        self.assertIn("DurationWatcher:", text)
        self.assertEqual(text.count("Could not write alert log: not a regular file"), 1, text)
        self.assertIn("Post-mortem written to", text)
        self.assertTrue(stat.S_ISFIFO(os.lstat(log).st_mode))
        post_mortem = json.loads(pipes[2].read_text())
        self.assertIn("DurationWatcher", post_mortem["reason"])


# ---------------------------------------------------------------------------
# Alert channels: the alert log, --webhook, and Slack/Teams through notify.py
# ---------------------------------------------------------------------------

# No alert line may show these parts of a URL.
_MARKERS = ("SECRET", "token")
_USER_INFO = "SECRET-USER:SECRET-PASS@"
_NOT_FOLLOWED = " (redirects are not followed; give the final URL)"
_NOTIFY_ENV = ("AGENT_STRACE_SLACK_WEBHOOK", "AGENT_STRACE_TEAMS_WEBHOOK")
# Shown raw, this reason phrase sets the window title and clears the screen.
_REASON = "Oops \x1b]0;PWNED\x07\x1b[2J\x9b31m end"
_REASON_SHOWN = "Oops \\x1b]0;PWNED\\x07\\x1b[2J\\x9b31m end"
# The agent writes the command, so an alert can quote escape codes and line breaks.
_RAW_ALERT = "RetryWatcher: command ran 6 times: ls \x1b[2K\n2026-01-01T00:00:00Z  FORGED"


def _closed_port() -> int:
    """Return a local port that nothing listens on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _forget_unwritable_paths(test: unittest.TestCase) -> None:
    """Clear the paths watch said it could not write, now and after *test*.

    watch_session clears them when it starts. A test that calls the alert
    channels itself is a run of its own, so it starts with none.
    """
    watch_module._unwritable_paths.clear()
    test.addCleanup(watch_module._unwritable_paths.clear)


def _clear_notify_env(test: unittest.TestCase) -> None:
    """Unset the Slack and Teams URLs for the rest of *test*."""
    env = patch.dict(os.environ)
    env.start()
    test.addCleanup(env.stop)
    for name in _NOTIFY_ENV:
        os.environ.pop(name, None)


class _AlertServer(ThreadingHTTPServer):
    """Answer each POST with the next scripted (status, hold) reply.

    A reply waits *hold* seconds, or until ``release`` is set, before it is
    sent. A 3xx reply points Location at a URL with markers in it, and every
    GET gets 200. ``on_post`` is called when a POST arrives. Each reply has
    the standard reason phrase, or ``reason`` when it is set.
    """

    daemon_threads = True
    block_on_close = False

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _AlertHandler)
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str, bytes]] = []
        self.replies: list[tuple[int, float]] = []
        self.release = threading.Event()
        self.on_post = None
        self.reason: str | None = None

    def handle_error(self, request, client_address) -> None:
        pass  # the client timed out and closed the connection

    def script(self, *replies: tuple[int, float]) -> None:
        with self.lock:
            self.requests.clear()
            self.replies[:] = replies
        self.release.clear()

    def methods(self) -> list[str]:
        with self.lock:
            return [method for method, _, _ in self.requests]


class _AlertHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        server = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        with server.lock:
            server.requests.append(("POST", self.path, body))
            status, hold = server.replies.pop(0) if server.replies else (200, 0.0)
        if server.on_post is not None:
            server.on_post()
        if hold:
            server.release.wait(hold)
        self.send_response(status, server.reason)
        if 300 <= status < 400:
            self.send_header("Location", "/SECRET-LOCATION?token=SECRET-QUERY")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        with self.server.lock:
            self.server.requests.append(("GET", self.path, b""))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


class _AlertServerTestCase(unittest.TestCase):
    """Run a scripted local webhook receiver."""

    def setUp(self) -> None:
        self.server = _AlertServer()
        self.port = self.server.server_address[1]
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        ).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.release.set)
        _clear_notify_env(self)
        os.environ["no_proxy"] = "*"
        self.url = f"http://127.0.0.1:{self.port}/SECRET-PATH?token=SECRET-QUERY"
        self.endpoint = f"http://127.0.0.1:{self.port}"

    def _assert_no_markers(self, text: str) -> None:
        for marker in _MARKERS:
            self.assertNotIn(marker, text)


class TestAlertWebhookFailures(_AlertServerTestCase):
    """A --webhook POST that fails prints one line naming only
    scheme://host[:port] and never raises."""

    def _post(self, url: str | None = None) -> str:
        err = io.StringIO()
        with redirect_stderr(err):
            _alert_webhook("alert message", self.url if url is None else url)
        self._assert_no_markers(err.getvalue())
        return err.getvalue()

    def test_2xx_answers_print_nothing(self):
        # Guard: unchanged from main.
        body = json.dumps({"text": "alert message", "source": "agent-strace"}).encode()
        for status in (200, 201, 202, 204):
            with self.subTest(status=status):
                self.server.script((status, 0.0))
                self.assertEqual(self._post(), "")
                self.assertEqual(
                    self.server.requests,
                    [("POST", "/SECRET-PATH?token=SECRET-QUERY", body)],
                )

    def test_error_answers_print_one_line(self):
        for status in (400, 401, 404, 500, 503):
            with self.subTest(status=status):
                self.server.script((status, 0.0))
                self.assertEqual(
                    self._post(),
                    f"[watch] Webhook POST to {self.endpoint} failed: "
                    f"HTTP Error {status}: {HTTPStatus(status).phrase}\n",
                )
                self.assertEqual(self.server.methods(), ["POST"])

    def test_redirects_are_not_followed(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                self.server.script((status, 0.0))
                self.assertEqual(
                    self._post(),
                    f"[watch] Webhook POST to {self.endpoint} failed: "
                    f"HTTP Error {status}: {HTTPStatus(status).phrase}{_NOT_FOLLOWED}\n",
                )
                self.assertEqual(self.server.methods(), ["POST"])

    def test_reason_phrase_is_inert(self):
        self.server.reason = _REASON
        self.server.script((500, 0.0))
        self.assertEqual(
            self._post(),
            f"[watch] Webhook POST to {self.endpoint} failed: HTTP Error 500: {_REASON_SHOWN}\n",
        )

    def test_refused_connection_prints_one_line(self):
        port = _closed_port()
        self.assertRegex(
            self._post(f"http://127.0.0.1:{port}/SECRET-PATH?token=SECRET-QUERY"),
            rf"\A\[watch\] Webhook POST to http://127\.0\.0\.1:{port} failed: "
            r"\[Errno \d+\] Connection refused\n\Z",
        )

    def test_timeout_prints_one_line(self):
        self.server.script((200, 30.0))
        with patch("agent_trace.watch._WEBHOOK_TIMEOUT", 0.2):
            started = time.monotonic()
            line = self._post()
            elapsed = time.monotonic() - started
        self.assertEqual(line, f"[watch] Webhook POST to {self.endpoint} failed: TimeoutError\n")
        self.assertLess(elapsed, 5.0)

    def test_unusable_urls_are_not_posted(self):
        cases = {
            "it must start with http:// or https://": (
                "hooks.example.com/services/T0/B0/SECRET-PATH?token=SECRET-QUERY",
                f"127.0.0.1:{self.port}/SECRET-PATH?token=SECRET-QUERY",
                f"localhost:{self.port}/SECRET-PATH?token=SECRET-QUERY",
            ),
            "it must not contain a user name or password": (
                f"http://{_USER_INFO}127.0.0.1:{self.port}/SECRET-PATH?token=SECRET-QUERY",
            ),
            "it must not contain spaces or control characters": (
                f"http://127.0.0.1:{self.port}/SECRET PATH?token=SECRET-QUERY",
            ),
        }
        for reason, urls in cases.items():
            for url in urls:
                with self.subTest(url=url):
                    self.server.script()
                    self.assertEqual(self._post(url), f"[watch] Webhook URL not used: {reason}\n")
                    self.assertEqual(self.server.methods(), [])


class TestWebhookPayload(_AlertServerTestCase):
    """The --webhook payload is JSON, which escapes the agent's text, so it
    keeps the text raw."""

    def test_payload_keeps_the_raw_text(self):
        # Guard: unchanged from main.
        err = io.StringIO()
        with redirect_stderr(err):
            _alert_webhook(_RAW_ALERT, self.url)
        self.assertEqual(err.getvalue(), "")
        [(method, _, body)] = self.server.requests
        self.assertEqual(method, "POST")
        self.assertEqual(json.loads(body), {"text": _RAW_ALERT, "source": "agent-strace"})


class TestAlertLogFailures(unittest.TestCase):
    """An alert log that cannot be written prints one line and never raises,
    so the alert goes on to its pause or kill."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        blocker = Path(tmp.name) / "not-a-directory"
        blocker.write_text("")
        self.blocked_log = str(blocker / "alerts.log")
        self.log = str(Path(tmp.name) / "alerts.log")
        _clear_notify_env(self)
        _forget_unwritable_paths(self)

    def _write(self, message: str, log_path: str) -> str:
        err = io.StringIO()
        with redirect_stderr(err):
            _alert_file(message, log_path)
        return err.getvalue()

    def _assert_one_line(self, text: str) -> None:
        self.assertRegex(text, r"\A\[watch\] Could not write alert log: [^\n]+\n\Z")

    def test_unwritable_log_prints_one_line(self):
        self._assert_one_line(self._write("alert message", self.blocked_log))

    def test_nul_in_the_path_prints_one_line(self):
        # open() raises ValueError for it. A lone surrogate in the message no
        # longer fails: TestAgentTextInAlerts covers it.
        self._assert_one_line(self._write("alert message", self.log + "\x00"))

    def test_pause_and_kill_run_when_the_alert_log_fails(self):
        for action, target in (("kill", "_kill_process"), ("pause", "_pause_process")):
            with self.subTest(action=action):
                # Each subtest stands for a new run, which reports the path again.
                watch_module._unwritable_paths.clear()
                config = WatcherConfig(on_violation=action, alert_log=self.blocked_log)
                err = io.StringIO()
                # None: SIGSTOP was sent. True: SIGTERM was sent.
                sent = None if action == "pause" else True
                with patch(f"agent_trace.watch.{target}", return_value=sent) as signal_mock, \
                        patch("agent_trace.watch.pid_reused", return_value=False), \
                        patch("agent_trace.watch._alert_terminal"), \
                        redirect_stderr(err):
                    _dispatch_alert("RetryWatcher: retried", config, WatchState(agent_pid=4242))
                self.assertEqual(signal_mock.call_args.args[0], 4242)
                self._assert_one_line(err.getvalue())


class TestNetworkAlertsRunLast(unittest.TestCase):
    """The --webhook POST and Slack/Teams run after the pause or kill, the
    post-mortem and --on-death. The terminal line and the alert log come
    first."""

    _MSG = "RetryWatcher: Bash retried"
    _URL = "http://hooks.example/x"

    def setUp(self):
        self.calls: list[tuple] = []
        record = self.calls.append
        _clear_notify_env(self)
        os.environ["AGENT_STRACE_SLACK_WEBHOOK"] = "http://127.0.0.1:9/x"
        steps = {
            "_alert_terminal": lambda msg, *a, **k: record(("terminal", msg)),
            "_alert_file": lambda msg, *a, **k: record(("alert-log", msg)),
            "_pause_process": lambda pid: record(("pause", pid)),
            # True: SIGTERM was sent, so the post-mortem and --on-death follow.
            "_kill_process": lambda pid, *a: record(("kill", pid)) or True,
            "_write_watchdog_postmortem": (
                lambda *a, **k: (record(("post-mortem",)), Path("pm.json"))[1]
            ),
            "_invoke_on_death": lambda cmd, path: record(("on-death", path)),
            "_alert_webhook": lambda msg, url: record(("webhook", msg)),
            "pid_reused": lambda *a: False,
        }
        targets = {f"agent_trace.watch.{name}": step for name, step in steps.items()}
        targets["agent_trace.notify.notify_violation"] = (
            lambda **k: record(("slack/teams", k["action"]))
        )
        for target, step in targets.items():
            patcher = patch(target, side_effect=step)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _steps(self) -> list[str]:
        return [step for step, *_ in self.calls]

    def test_watcher_kill(self):
        config = WatcherConfig(
            on_violation="kill", webhook_url=self._URL, on_death_cmd="echo {post_mortem_path}",
        )
        _dispatch_alert(
            self._MSG, config, WatchState(agent_pid=4242), store=MagicMock(), session_id="s1",
        )
        self.assertEqual(self.calls, [
            ("terminal", self._MSG),
            ("alert-log", self._MSG),
            ("terminal", "Killing agent process 4242"),
            ("kill", 4242),
            ("post-mortem",),
            ("terminal", "Post-mortem written to pm.json"),
            ("on-death", Path("pm.json")),
            ("webhook", self._MSG),
            ("slack/teams", "kill"),
        ])

    def test_nanny_kill(self):
        # A rule kill takes the watcher's path: one post-mortem and one
        # --on-death, both after SIGTERM.
        rule = NannyRule(name="cost cap", condition="cost_usd > 0.5", action="kill")
        msg = "NannyRule 'cost cap': cost_usd > 0.5 → kill"
        config = WatcherConfig(webhook_url=self._URL, on_death_cmd="echo {post_mortem_path}")
        _dispatch_nanny_rule(
            rule, _bash_event("ls"), MagicMock(), "s1", WatchState(agent_pid=4242), config,
        )
        self.assertEqual(self.calls, [
            ("terminal", msg),
            ("alert-log", msg),
            ("terminal", "Killing agent process 4242"),
            ("kill", 4242),
            ("post-mortem",),
            ("terminal", "Post-mortem written to pm.json"),
            ("on-death", Path("pm.json")),
            ("webhook", msg),
            ("slack/teams", "kill"),
        ])

    def test_pause(self):
        config = WatcherConfig(on_violation="pause", webhook_url=self._URL)
        _dispatch_alert(self._MSG, config, WatchState(agent_pid=4242))
        self.assertEqual(self.calls, [
            ("terminal", self._MSG),
            ("alert-log", self._MSG),
            ("terminal", "Pausing agent process 4242 (SIGSTOP)"),
            ("pause", 4242),
            ("webhook", self._MSG),
            ("slack/teams", "pause"),
        ])

    def test_dry_run_sends_after_its_line(self):
        config = WatcherConfig(on_violation="kill", webhook_url=self._URL)
        _dispatch_alert(self._MSG, config, WatchState(agent_pid=4242), dry_run=True)
        self.assertEqual(self.calls, [
            ("terminal", self._MSG),
            ("alert-log", self._MSG),
            ("terminal", "[dry-run] would kill agent process"),
            ("webhook", self._MSG),
            ("slack/teams", "kill"),
        ])

    def test_legacy_slack_hint_posts_after_the_pause(self):
        del os.environ["AGENT_STRACE_SLACK_WEBHOOK"]
        config = WatcherConfig(on_violation="pause", webhook_url=self._URL)
        _dispatch_alert(self._MSG, config, WatchState(agent_pid=4242), notify="slack:#ops")
        self.assertEqual(self.calls, [
            ("terminal", self._MSG),
            ("alert-log", self._MSG),
            ("terminal", "Pausing agent process 4242 (SIGSTOP)"),
            ("pause", 4242),
            ("webhook", self._MSG),
            ("webhook", f"[slack:#ops] {self._MSG}"),
        ])

    def test_legacy_slack_hint_posts_the_raw_text(self):
        # Guard: unchanged from main. Both POSTs are JSON, which escapes the
        # agent's text.
        del os.environ["AGENT_STRACE_SLACK_WEBHOOK"]
        _dispatch_alert(
            _RAW_ALERT, WatcherConfig(webhook_url=self._URL), WatchState(), notify="slack:#ops",
        )
        self.assertEqual(
            [entry[1] for entry in self.calls if entry[0] == "webhook"],
            [_RAW_ALERT, f"[slack:#ops] {_RAW_ALERT}"],
        )

    def test_require_approval_sends_nothing_over_the_network(self):
        # Guard: unchanged from main.
        config = WatcherConfig(webhook_url=self._URL)
        rule = NannyRule(name="review", condition="cost_usd > 0.5", action="require_approval")
        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(tmp, redact=False)
            store.create_session(SessionMeta(session_id="s1", started_at=1.0))
            for dry_run in (False, True):
                with self.subTest(path="watcher", dry_run=dry_run):
                    self.calls.clear()
                    _dispatch_alert(
                        self._MSG, config, WatchState(agent_pid=4242),
                        action="require_approval", notify="review", dry_run=dry_run,
                    )
                    self.assertEqual(self._steps()[0], "terminal")
                    self.assertNotIn("webhook", self._steps())
                    self.assertNotIn("slack/teams", self._steps())
                with self.subTest(path="nanny", dry_run=dry_run):
                    self.calls.clear()
                    _dispatch_nanny_rule(
                        rule, _bash_event("ls"), store, "s1", WatchState(agent_pid=4242),
                        config, dry_run=dry_run,
                    )
                    self.assertEqual(self._steps()[0], "terminal")
                    self.assertNotIn("webhook", self._steps())
                    self.assertNotIn("slack/teams", self._steps())


class TestNannyPostMortemOnlyOnKill(unittest.TestCase):
    """Only a kill nanny rule writes the post-mortem and runs --on-death."""

    def test_alert_pause_and_file_rules_write_no_post_mortem(self):
        # Guard: unchanged from main.
        _clear_notify_env(self)
        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(tmp, redact=False)
            store.create_session(SessionMeta(session_id="s1", started_at=1.0))
            post_mortem = store._session_dir("s1") / "watchdog-postmortem.json"
            config = WatcherConfig(
                alert_log=str(Path(tmp) / "alerts.log"), on_death_cmd="true {post_mortem_path}",
            )
            # kill is the control: it shows the checks below can see a post-mortem.
            for action in ("alert", "pause", "file", "kill"):
                with self.subTest(action=action):
                    post_mortem.unlink(missing_ok=True)
                    rule = NannyRule(name="cost cap", condition="cost_usd > 0.5", action=action)
                    with patch("agent_trace.watch.subprocess.Popen") as popen, \
                            patch("agent_trace.watch._pause_process", return_value=None), \
                            patch("agent_trace.watch._kill_process"), \
                            patch("agent_trace.watch.pid_reused", return_value=False), \
                            patch("agent_trace.watch._alert_terminal"):
                        _dispatch_nanny_rule(
                            rule, _bash_event("ls"), store, "s1", WatchState(agent_pid=4242),
                            config,
                        )
                    if action == "kill":
                        self.assertTrue(post_mortem.exists())
                        self.assertIn(
                            call(f"true {post_mortem}", shell=True), popen.call_args_list,
                        )
                    else:
                        self.assertFalse(post_mortem.exists())
                        popen.assert_not_called()


class TestAlertChannelsDoNotHoldTheKill(_AlertServerTestCase):
    """A slow, failing or unusable channel neither stops nor delays the kill."""

    def _dispatch(self, config: WatcherConfig, events: list[str]) -> tuple[str, float]:
        """Dispatch one kill alert; return stderr and seconds until the kill."""
        started = time.monotonic()
        killed_after: list[float] = []

        def kill(*args):
            killed_after.append(time.monotonic() - started)
            events.append("kill")
            self.server.release.set()

        err = io.StringIO()
        with patch("agent_trace.watch._kill_process", side_effect=kill), \
                patch("agent_trace.watch.pid_reused", return_value=False), \
                patch("agent_trace.watch._alert_file"), \
                patch("agent_trace.watch._alert_terminal"), \
                redirect_stderr(err):
            _dispatch_alert("RetryWatcher: retried", config, WatchState(agent_pid=4242))
        self.assertEqual(len(killed_after), 1)
        self._assert_no_markers(err.getvalue())
        return err.getvalue(), killed_after[0]

    def test_kill_is_sent_before_a_slow_webhook_post(self):
        events: list[str] = []
        self.server.on_post = lambda: events.append("webhook-received")
        self.server.script((200, 3.0))
        config = WatcherConfig(on_violation="kill", webhook_url=self.url)
        err, killed_after = self._dispatch(config, events)
        self.assertEqual(err, "")
        self.assertEqual(events, ["kill", "webhook-received"])
        self.assertLess(killed_after, 1.0)

    def test_kill_runs_when_the_webhook_url_is_unusable(self):
        config = WatcherConfig(
            on_violation="kill",
            webhook_url="hooks.example.com/services/T0/B0/SECRET-PATH?token=SECRET-QUERY",
        )
        events: list[str] = []
        err, _ = self._dispatch(config, events)
        self.assertEqual(events, ["kill"])
        self.assertEqual(
            err, "[watch] Webhook URL not used: it must start with http:// or https://\n",
        )

    def test_kill_runs_when_slack_or_teams_raises(self):
        os.environ["AGENT_STRACE_SLACK_WEBHOOK"] = self.url
        config = WatcherConfig(on_violation="kill")
        events: list[str] = []
        with patch(
            "agent_trace.notify.notify_violation",
            side_effect=RuntimeError("SECRET-PATH?token=SECRET-QUERY"),
        ):
            err, _ = self._dispatch(config, events)
        self.assertEqual(events, ["kill"])
        self.assertEqual(err, "[watch] Slack/Teams notification failed: RuntimeError\n")


class TestProjectBudgetAlertFailures(unittest.TestCase):
    """A project budget warning whose alert log or webhook fails prints one
    line for each, and watch goes on."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        blocker = root / "not-a-directory"
        blocker.write_text("")
        self.store = TraceStore(root / "traces", redact=False)
        self.session_id = "budget-session"
        self.store.create_session(SessionMeta(session_id=self.session_id, started_at=time.time()))
        self.port = _closed_port()
        self.config = WatcherConfig(
            alert_log=str(blocker / "alerts.log"),
            webhook_url=f"http://127.0.0.1:{self.port}/SECRET-PATH?token=SECRET-QUERY",
        )
        _clear_notify_env(self)
        os.environ["no_proxy"] = "*"

    def _watch(self, budget: ProjectBudgetConfig, events: list[TraceEvent]) -> tuple[str, str]:
        def tail(_path, poll_interval=0.5):
            yield from events

        out, err = io.StringIO(), io.StringIO()
        with patch("agent_trace.watch._tail_events", tail), redirect_stderr(err):
            watch_session(
                self.store, self.session_id, self.config, out=out,
                project_budget_config=budget,
            )
        for marker in _MARKERS:
            self.assertNotIn(marker, err.getvalue())
        return out.getvalue(), err.getvalue()

    def _end(self) -> TraceEvent:
        return _make_event(EventType.SESSION_END, time.time(), session_id=self.session_id)

    def test_startup_warning(self):
        out, err = self._watch(ProjectBudgetConfig(weekly=1.0, warn_at=0.0), [self._end()])
        self.assertIn("ProjectBudget", out)
        self.assertIn("[watch] Session ended", out)
        self.assertRegex(err, r"\A\[watch\] Could not write alert log: [^\n]+\n\Z")

    def test_warning_while_watching(self):
        events = [
            _make_event(
                EventType.ASSISTANT_RESPONSE, time.time(), session_id=self.session_id,
                text="x" * 10000,
            ),
            self._end(),
        ]
        out, err = self._watch(ProjectBudgetConfig(weekly=0.01, warn_at=0.5), events)
        self.assertEqual(out.count("ProjectBudget"), 1)
        self.assertIn("[watch] Session ended", out)
        self.assertRegex(
            err,
            r"\A\[watch\] Could not write alert log: [^\n]+\n"
            rf"\[watch\] Webhook POST to http://127\.0\.0\.1:{self.port} failed: "
            r"\[Errno \d+\] Connection refused\n\Z",
        )


# ---------------------------------------------------------------------------
# --webhook and webhook.url checks
# ---------------------------------------------------------------------------

_BAD_WEBHOOK_URLS = {
    "it must start with http:// or https://": (
        "hooks.example.com/services/T0/B0/SECRET-PATH?token=SECRET-QUERY",
        "127.0.0.1:9/SECRET-PATH?token=SECRET-QUERY",
        "ftp://SECRET-HOST/SECRET-PATH?token=SECRET-QUERY",
    ),
    "it is not a valid URL": ("http://[::1/SECRET-PATH?token=SECRET-QUERY",),
    "it has no host": ("http:///SECRET-PATH?token=SECRET-QUERY",),
    "it must not contain a user name or password": (
        f"http://{_USER_INFO}SECRET-HOST/SECRET-PATH?token=SECRET-QUERY",
    ),
    "its port must be a number from 0 to 65535": (
        "http://SECRET-HOST:99999/SECRET-PATH?token=SECRET-QUERY",
    ),
    "it must not contain spaces or control characters": (
        "http://SECRET-HOST/SECRET PATH?token=SECRET-QUERY",
        "http://SECRET-HOST/SECRET\x00PATH?token=SECRET-QUERY",
    ),
}


class TestWatchWebhookCheck(unittest.TestCase):
    """cmd_watch refuses a bad --webhook or config file webhook.url with one
    line and status 1 before it checks --agent-pid, looks up the session or
    writes anything."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.trace_dir = self.root / "traces"
        store = TraceStore(self.trace_dir, redact=False)
        store.create_session(SessionMeta(session_id="webhook-check", started_at=1.0))
        store.append_event(
            "webhook-check",
            _make_event(EventType.TOOL_CALL, 2.0, session_id="webhook-check", tool_name="Bash"),
        )
        # A writable TraceStore writes this file back, so a refusal that
        # opened the store first changes the snapshot.
        (self.trace_dir / ".gitignore").unlink(missing_ok=True)
        self.config = self.root / "watch.json"
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENT_STRACE_TENANT_ID", None)

    def _snapshot(self):
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes() if path.is_file() else None
            for path in sorted(self.root.rglob("*"))
        }

    def _run(self, *flags, session="webhook-check", config=False, tenant=False, agent_pid=False):
        argv = ["--trace-dir", str(self.trace_dir), "watch", session, *flags]
        if config:
            argv += ["--config", str(self.config)]
        if tenant:
            argv += ["--tenant-id", "acme"]
        if agent_pid:
            # Refused by the --agent-pid check, so the webhook check must come first.
            argv += ["--agent-pid", "1"]
        args = build_parser().parse_args(argv)
        out, err = io.StringIO(), io.StringIO()
        with patch("agent_trace.watch.watch_session") as watch_session_mock, \
                redirect_stdout(out), redirect_stderr(err):
            status = cmd_watch(args)
        return status, out.getvalue(), err.getvalue(), watch_session_mock

    def _write_config(self, url: str) -> None:
        self.config.write_text(json.dumps({"webhook": {"url": url}}))

    def _assert_refused(self, flags, line, config=False):
        for session in ("webhook-check", "missing-session"):
            for tenant in (False, True):
                for agent_pid in (False, True):
                    with self.subTest(
                        flags=flags, config=config, session=session, tenant=tenant,
                        agent_pid=agent_pid,
                    ):
                        before = self._snapshot()
                        status, out, err, watch_session_mock = self._run(
                            *flags, session=session, config=config, tenant=tenant,
                            agent_pid=agent_pid,
                        )
                        self.assertEqual((status, out, err), (1, "", line))
                        for marker in _MARKERS:
                            self.assertNotIn(marker, err)
                        watch_session_mock.assert_not_called()
                        self.assertEqual(self._snapshot(), before)
        with self.subTest(flags=flags, config=config, check="events stay untagged"):
            store = TraceStore(self.trace_dir, read_only=True)
            self.assertEqual(store.load_meta("webhook-check").tenant_id, "")
            self.assertEqual(
                [event.tenant_id for event in store.load_events("webhook-check")], [""],
            )

    def test_bad_webhook_flag_is_refused(self):
        for reason, urls in _BAD_WEBHOOK_URLS.items():
            for url in urls:
                self._assert_refused(
                    [f"--webhook={url}"], f"[watch] invalid --webhook value: {reason}\n",
                )

    def test_bad_config_webhook_url_is_refused(self):
        for reason, urls in _BAD_WEBHOOK_URLS.items():
            for url in urls:
                self._write_config(url)
                self._assert_refused(
                    [], f"[watch] invalid webhook.url value in {self.config}: {reason}\n",
                    config=True,
                )

    def test_bad_flag_is_named_even_with_a_config_file(self):
        # A given --webhook overrides webhook.url, so the line names the flag.
        for file_url in ("https://hooks.example.com/x", "hooks.example.com/SECRET"):
            self._write_config(file_url)
            self._assert_refused(
                ["--webhook=hooks.example.com/services/SECRET"],
                "[watch] invalid --webhook value: it must start with http:// or https://\n",
                config=True,
            )

    def test_flag_replaces_a_bad_config_url_before_the_check(self):
        # Guard: unchanged from main. Watch checks only the URL it POSTs to.
        self._write_config("hooks.example.com/services/SECRET")
        for flags, expected in (
            (["--webhook=https://hooks.example.com/x"], "https://hooks.example.com/x"),
            (["--webhook="], ""),
        ):
            with self.subTest(flags=flags):
                status, _, err, watch_session_mock = self._run(*flags, config=True)
                self.assertEqual((status, err), (0, ""))
                self.assertEqual(watch_session_mock.call_args.args[2].webhook_url, expected)

    def test_unprintable_config_path_is_shown_quoted(self):
        self.config = self.root / "watch\n.json"
        try:
            self._write_config("hooks.example.com/services/SECRET")
        except OSError:
            self.skipTest("this file system refuses a newline in a file name")
        self._assert_refused(
            [],
            f"[watch] invalid webhook.url value in {str(self.config)!r}: "
            "it must start with http:// or https://\n",
            config=True,
        )

    def test_empty_webhook_means_no_webhook(self):
        # Guard: unchanged from main.
        self._write_config("")
        for flags, config in ((["--webhook="], False), ([], True)):
            with self.subTest(flags=flags, config=config):
                status, _, err, watch_session_mock = self._run(*flags, config=config)
                self.assertEqual((status, err), (0, ""))
                self.assertEqual(watch_session_mock.call_args.args[2].webhook_url, "")

    def test_good_webhook_urls_are_accepted(self):
        # Guard: unchanged from main.
        urls = (
            "https://hooks.example.com/services/T0/B0/x?token=y",
            "http://[::1]:8080/hook",
            "HTTP://hooks.example/x",
            "http://127.0.0.1:9/SECRET-PATH?token=SECRET-QUERY",
        )
        for url in urls:
            self._write_config(url)
            for flags, config in (([f"--webhook={url}"], False), ([], True)):
                with self.subTest(url=url, config=config):
                    status, _, err, watch_session_mock = self._run(*flags, config=config)
                    self.assertEqual((status, err), (0, ""))
                    self.assertEqual(watch_session_mock.call_args.args[2].webhook_url, url)


@unittest.skipUnless(hasattr(signal, "SIGSTOP"), "needs SIGSTOP")
class TestPauseSignalFailures(unittest.TestCase):
    """Watch holds a pause only when SIGSTOP was sent, and says when a
    SIGSTOP or SIGCONT could not be sent."""

    PID = 424242
    ERRORS = (
        (PermissionError, "not allowed to signal it"),
        (ProcessLookupError, "no process has that PID"),
    )

    def setUp(self):
        for target, effect in (
            ("agent_trace.watch.os.kill", self._kill),
            ("agent_trace.watch._alert_terminal", lambda msg, *a, **k: self.terminal.append(msg)),
            ("agent_trace.watch.pid_reused", lambda *a: False),
        ):
            p = patch(target, side_effect=effect)
            p.start()
            self.addCleanup(p.stop)
        self._fresh()

    def _fresh(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = TraceStore(tmp.name, redact=False)
        self.store.create_session(SessionMeta(session_id="s1", started_at=1.0))
        self.alert_log = self.tmp / "alerts.log"
        self.config = WatcherConfig(alert_log=str(self.alert_log))
        self.state = WatchState(agent_pid=self.PID, session_id="s1")
        self.out = io.StringIO()
        self.terminal: list[str] = []
        self.failing: dict[int, BaseException] = {}
        self.attempts: list[int] = []

    def _kill(self, pid, sig):
        self.attempts.append(sig)
        if sig in self.failing:
            raise self.failing[sig]

    def _logged(self) -> str:
        return self.alert_log.read_text() if self.alert_log.exists() else ""

    def _tick(self, n: int = 1) -> None:
        for _ in range(n):
            _check_pause_file(self.store, self.state, self.out)

    def test_rule_pause_that_was_not_sent_holds_no_pause(self):
        for exc, reason in self.ERRORS:
            with self.subTest(error=exc.__name__):
                self._fresh()
                self.failing[signal.SIGSTOP] = exc()
                _dispatch_alert("rule fired", self.config, self.state, action="pause")
                self.assertIsNone(self.state.pause_owner)
                self.assertFalse(self.state.paused)
                msg = f"Agent pid {self.PID} was not paused: {reason}. Watch holds no pause."
                self.assertIn(msg, self.terminal)
                self.assertIn(msg, self._logged())

    def test_rule_pause_that_was_sent_is_held(self):
        _dispatch_alert("rule fired", self.config, self.state, action="pause")
        self.assertEqual(self.attempts, [signal.SIGSTOP])
        self.assertEqual(self.state.pause_owner, PAUSE_RULE)
        self.assertNotIn("was not paused", self._logged())

    def test_approval_pause_that_was_not_sent_holds_no_pause(self):
        for exc, reason in self.ERRORS:
            with self.subTest(error=exc.__name__):
                self._fresh()
                self.failing[signal.SIGSTOP] = exc()
                _dispatch_alert(
                    "needs approval", self.config, self.state, action="require_approval",
                    notify="review", store=self.store, session_id="s1",
                )
                self.assertIsNone(self.state.pause_owner)
                self.assertIsNone(self.state.approval_request_id)
                msg = f"Agent pid {self.PID} was not paused: {reason}. Watch holds no pause."
                self.assertIn(msg, self.terminal)
                self.assertIn(msg, self._logged())

    def test_editor_pause_that_was_not_sent_is_reported_once(self):
        for exc, reason in self.ERRORS:
            with self.subTest(error=exc.__name__):
                self._fresh()
                self.failing[signal.SIGSTOP] = exc()
                marker = self.tmp / ".pause-request"
                marker.write_text("s1")
                self._tick(5)
                self.assertEqual(self.attempts, [signal.SIGSTOP])
                self.assertIsNone(self.state.pause_owner)
                self.assertEqual(self.out.getvalue().count(f"was not paused: {reason}"), 1)
                # Resume then Pause in the editor tries again.
                marker.unlink()
                self._tick()
                del self.failing[signal.SIGSTOP]
                marker.write_text("s1")
                self._tick()
                self.assertEqual(self.attempts, [signal.SIGSTOP, signal.SIGSTOP])
                self.assertEqual(self.state.pause_owner, PAUSE_EDITOR)

    def test_editor_resume_that_was_not_sent_clears_the_pause(self):
        for exc, reason in self.ERRORS:
            with self.subTest(error=exc.__name__):
                self._fresh()
                marker = self.tmp / ".pause-request"
                marker.write_text("s1")
                self._tick()
                self.assertEqual(self.state.pause_owner, PAUSE_EDITOR)
                self.failing[signal.SIGCONT] = exc()
                # Signal 0 still finds the agent, so only the resume fails.
                marker.unlink()
                self._tick()
                self.assertIsNone(self.state.pause_owner)
                out = self.out.getvalue()
                self.assertIn(f"Agent pid {self.PID} was not resumed: {reason}. Pause cleared.", out)
                hint = f"run 'kill -CONT {self.PID}' as its owner"
                if exc is PermissionError:
                    self.assertIn(hint, out)
                else:
                    self.assertNotIn(hint, out)
                self._tick(3)
                self.assertEqual(out, self.out.getvalue())


if __name__ == "__main__":
    unittest.main()
