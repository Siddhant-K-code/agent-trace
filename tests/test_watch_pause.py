"""Tests for who owns an agent pause in watch (editor, rule, approval)."""

import argparse
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace.approval import approve_request, deny_request, list_requests, load_request
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore
from agent_trace.watch import (
    PAUSE_APPROVAL,
    PAUSE_EDITOR,
    PAUSE_RULE,
    NannyRule,
    WatcherConfig,
    WatchState,
    _IDLE_SENTINEL,
    _alert_terminal,
    _check_pause_file,
    _dispatch_alert,
    _dispatch_nanny_rule,
    _kill_process,
    cmd_watch,
    validate_agent_pid,
    watch_session,
)

SESSION = "pause-session"
PID = 424242


class PauseTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = TraceStore(self._tmp.name, redact=False)
        self.store.create_session(SessionMeta(session_id=SESSION, started_at=1.0))
        self.state = WatchState(agent_pid=PID, session_id=SESSION)
        self.config = WatcherConfig(on_violation="terminal", alert_log=str(Path(self._tmp.name) / "alerts.log"))
        self.out = io.StringIO()

        patches = {
            "pause": patch("agent_trace.watch._pause_process", return_value=None),
            "resume": patch("agent_trace.watch._resume_process", return_value=None),
            "kill": patch("agent_trace.watch._kill_process"),
            "os_kill": patch("os.kill"),
            "terminal": patch("agent_trace.watch._alert_terminal"),
        }
        self.mocks = {}
        for name, p in patches.items():
            self.mocks[name] = p.start()
            self.addCleanup(p.stop)

    @property
    def marker(self) -> Path:
        return Path(self._tmp.name) / ".pause-request"

    def tick(self, n: int = 1) -> None:
        for _ in range(n):
            _check_pause_file(self.store, self.state, self.out)

    def rule_pause(self) -> None:
        _dispatch_alert("rule fired", self.config, self.state, action="pause",
                        store=self.store, session_id=SESSION)

    def require_approval(self) -> str:
        _dispatch_alert("needs approval", self.config, self.state,
                        action="require_approval", notify="big-change",
                        store=self.store, session_id=SESSION)
        return self.state.approval_request_id


class TestRulePause(PauseTestCase):
    def test_rule_pause_survives_idle_ticks_without_marker(self):
        self.rule_pause()
        self.mocks["pause"].assert_called_once_with(PID)
        self.assertEqual(self.state.pause_owner, PAUSE_RULE)

        self.tick(5)

        self.mocks["resume"].assert_not_called()
        self.assertTrue(self.state.paused)

    def test_editor_pause_then_resume_releases_rule_pause(self):
        self.rule_pause()
        self.marker.write_text(SESSION)
        self.tick()
        self.assertEqual(self.state.pause_owner, PAUSE_EDITOR)
        self.assertEqual(self.mocks["pause"].call_count, 1)

        self.marker.unlink()
        self.tick()
        self.mocks["resume"].assert_called_once_with(PID)
        self.assertFalse(self.state.paused)

    def test_rule_pause_during_editor_pause_keeps_editor_owner(self):
        self.marker.write_text(SESSION)
        self.tick()
        self.rule_pause()
        self.assertEqual(self.state.pause_owner, PAUSE_EDITOR)
        self.assertEqual(self.mocks["pause"].call_count, 1)


class TestEditorPause(PauseTestCase):
    def test_marker_pauses_and_removal_resumes(self):
        self.marker.write_text(SESSION)
        self.tick(3)
        self.mocks["pause"].assert_called_once_with(PID)
        self.assertEqual(self.state.pause_owner, PAUSE_EDITOR)

        self.marker.unlink()
        self.tick(3)
        self.mocks["resume"].assert_called_once_with(PID)
        self.assertIsNone(self.state.pause_owner)

    def test_empty_marker_applies_to_any_session(self):
        self.marker.write_text("")
        self.tick()
        self.assertEqual(self.state.pause_owner, PAUSE_EDITOR)

    def test_marker_for_other_session_is_ignored(self):
        self.marker.write_text("some-other-session")
        self.tick()
        self.mocks["pause"].assert_not_called()
        self.assertFalse(self.state.paused)

    def test_no_pid_means_no_signal(self):
        self.state.agent_pid = None
        self.marker.write_text(SESSION)
        self.tick()
        self.mocks["pause"].assert_not_called()
        self.assertFalse(self.state.paused)

    def test_a_marker_that_is_not_utf8_or_too_long_is_not_read(self):
        from agent_trace.watch import _PAUSE_MARKER_LIMIT, _editor_wants_pause

        name = SESSION.encode()
        for content, wanted in (
            (b"\xff", None),
            (name + b" " * (_PAUSE_MARKER_LIMIT - len(name) + 1), None),
            (name + b" " * (_PAUSE_MARKER_LIMIT - len(name)), True),
            (name + b"\r\n", True),
            (b"other", False),
        ):
            with self.subTest(size=len(content)):
                self.marker.write_bytes(content)
                self.assertIs(_editor_wants_pause(self.store, SESSION), wanted)

    def test_a_long_marker_is_read_no_further_than_the_limit(self):
        import agent_trace.watch as watch_module
        from agent_trace.watch import _PAUSE_MARKER_LIMIT, _editor_wants_pause

        read = []

        class Counting:
            def __init__(self, f):
                self._f = f

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._f.__exit__(*exc)

            def read(self, *args):
                data = self._f.read(*args)
                read.append(len(data))
                return data

        self.marker.write_bytes(b"x" * (_PAUSE_MARKER_LIMIT * 8))
        with patch.object(watch_module, "open", lambda *a, **k: Counting(open(*a, **k)), create=True):
            self.assertIsNone(_editor_wants_pause(self.store, SESSION))
        self.assertTrue(read)
        self.assertLessEqual(sum(read), _PAUSE_MARKER_LIMIT + 1)

    def test_a_marker_it_cannot_read_keeps_the_pause(self):
        from agent_trace.watch import _PAUSE_MARKER_LIMIT

        self.marker.write_text(SESSION)
        self.tick()
        self.assertEqual(self.state.pause_owner, PAUSE_EDITOR)
        # Each would name another session if it were read.
        for content in (b"other\xff", b"other" + b" " * _PAUSE_MARKER_LIMIT):
            with self.subTest(size=len(content)):
                self.marker.write_bytes(content)
                self.tick(2)
                self.mocks["resume"].assert_not_called()
                self.assertEqual(self.state.pause_owner, PAUSE_EDITOR)


class TestNoAgentPid(PauseTestCase):
    def setUp(self):
        super().setUp()
        self.state.agent_pid = None

    def warnings(self) -> list[str]:
        return [c.args[0] for c in self.mocks["terminal"].call_args_list
                if "--agent-pid" in c.args[0]]

    def test_rule_pause_warns_once(self):
        self.rule_pause()
        self.rule_pause()
        self.mocks["pause"].assert_not_called()
        self.assertFalse(self.state.paused)
        self.assertEqual(len(self.warnings()), 1)
        self.assertIn("Cannot pause the agent", self.warnings()[0])

    def test_kill_warns(self):
        _dispatch_alert("too costly", self.config, self.state, action="kill")
        self.mocks["kill"].assert_not_called()
        self.assertEqual(len(self.warnings()), 1)

    def test_approval_warns_and_does_not_own_pause(self):
        request_id = self.require_approval()
        self.mocks["pause"].assert_not_called()
        self.assertIsNone(self.state.pause_owner)
        self.assertIsNone(request_id)
        self.assertEqual(len(self.warnings()), 1)
        self.assertIn("approval rule 'big-change'", self.warnings()[0])

    def test_editor_marker_warns_once(self):
        self.marker.write_text(SESSION)
        self.tick(3)
        self.mocks["pause"].assert_not_called()
        self.assertEqual(self.out.getvalue().count("--agent-pid"), 1)

    def test_no_warning_without_a_pause_request(self):
        self.tick(3)
        _dispatch_alert("just an alert", self.config, self.state)
        self.assertEqual(self.warnings(), [])
        self.assertNotIn("--agent-pid", self.out.getvalue())

    def test_dry_run_does_not_warn(self):
        _dispatch_alert("rule fired", self.config, self.state, action="pause", dry_run=True)
        self.assertEqual(self.warnings(), [])

    def test_one_warning_across_rule_and_editor(self):
        self.rule_pause()
        self.marker.write_text(SESSION)
        self.tick()
        self.assertEqual(len(self.warnings()), 1)
        self.assertNotIn("--agent-pid", self.out.getvalue())


class TestValidateAgentPid(unittest.TestCase):
    def test_live_process_is_accepted(self):
        with patch("os.kill") as kill:
            self.assertIsNone(validate_agent_pid(PID))
        kill.assert_called_once_with(PID, 0)

    def test_missing_process_is_rejected(self):
        with patch("os.kill", side_effect=ProcessLookupError):
            self.assertIn("no process", validate_agent_pid(PID))

    def test_process_of_another_user_is_rejected(self):
        with patch("os.kill", side_effect=PermissionError):
            self.assertIn("not allowed", validate_agent_pid(PID))

    def test_reserved_and_own_pids_are_rejected_without_signalling(self):
        with patch("os.kill") as kill:
            for pid in (-5, 0, 1, os.getpid()):
                self.assertIsNotNone(validate_agent_pid(pid), pid)
        kill.assert_not_called()

    def test_real_process_is_accepted(self):
        # Not os.getppid(): the parent can be PID 1 or another user's process,
        # such as su, and then signal 0 is refused.
        with subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
        ) as child:
            self.assertIsNone(validate_agent_pid(child.pid))


class TestCmdWatchAgentPid(PauseTestCase):
    def args(self, **kw):
        base = dict(trace_dir=self._tmp.name, session_id=SESSION, agent_pid=None)
        base.update(kw)
        return argparse.Namespace(**base)

    def test_invalid_pid_exits_before_watching(self):
        self.mocks["os_kill"].side_effect = ProcessLookupError
        with patch("agent_trace.watch.watch_session") as ws, \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(cmd_watch(self.args(agent_pid=PID)), 1)
        ws.assert_not_called()
        self.assertIn(f"no process with PID {PID}", err.getvalue())

    def test_valid_pid_is_passed_to_watch_session(self):
        with patch("agent_trace.watch.watch_session") as ws:
            self.assertEqual(cmd_watch(self.args(agent_pid=PID)), 0)
        self.assertEqual(ws.call_args.kwargs["agent_pid"], PID)

    def test_cli_parses_agent_pid(self):
        from agent_trace.cli import build_parser
        ns = build_parser().parse_args(["watch", "--agent-pid", str(PID)])
        self.assertEqual(ns.agent_pid, PID)


class TestApprovalPause(PauseTestCase):
    def test_approval_pause_creates_request_and_owns_pause(self):
        request_id = self.require_approval()
        self.assertIsNotNone(request_id)
        self.assertEqual(self.state.pause_owner, PAUSE_APPROVAL)
        self.mocks["pause"].assert_called_once_with(PID)
        req = load_request(self.store, request_id)
        self.assertEqual(req.state, "pending")
        self.assertEqual(req.session_id, SESSION)
        self.assertEqual(req.agent_pid, PID)

    def test_idle_ticks_and_editor_marker_do_not_release_approval(self):
        self.require_approval()
        self.tick(3)
        self.marker.write_text(SESSION)
        self.tick()
        self.marker.unlink()
        self.tick()
        self.mocks["resume"].assert_not_called()
        self.assertEqual(self.state.pause_owner, PAUSE_APPROVAL)

    def test_approval_decision_releases_pause_and_later_rules_fire(self):
        request_id = self.require_approval()
        ok, _ = approve_request(self.store, request_id, resume_agent=False)
        self.assertTrue(ok)

        self.tick()
        self.assertIsNone(self.state.pause_owner)
        self.assertIsNone(self.state.approval_request_id)
        # approve_request owns the SIGCONT; watch must not send a second one.
        self.mocks["resume"].assert_not_called()

        self.rule_pause()
        self.assertEqual(self.mocks["pause"].call_count, 2)
        self.assertEqual(self.state.pause_owner, PAUSE_RULE)

    def test_denial_keeps_agent_stopped_but_releasable(self):
        request_id = self.require_approval()
        deny_request(self.store, request_id, kill_agent=False)
        self.tick()
        self.assertEqual(self.state.pause_owner, PAUSE_RULE)
        self.assertIsNone(self.state.approval_request_id)
        self.mocks["resume"].assert_not_called()

        # A later approval rule still gates the agent with a new request.
        second = self.require_approval()
        self.assertNotEqual(second, request_id)
        self.assertEqual(self.state.pause_owner, PAUSE_APPROVAL)

    def test_editor_can_release_after_denial(self):
        request_id = self.require_approval()
        deny_request(self.store, request_id, kill_agent=False)
        self.tick()
        self.marker.write_text(SESSION)
        self.tick()
        self.marker.unlink()
        self.tick()
        self.mocks["resume"].assert_called_once_with(PID)
        self.assertFalse(self.state.paused)

    def test_exited_agent_clears_pause(self):
        request_id = self.require_approval()
        deny_request(self.store, request_id, kill_agent=False)

        def fake_kill(pid, sig):
            if sig == 0:
                raise ProcessLookupError
        self.mocks["os_kill"].side_effect = fake_kill
        self.tick()
        self.assertIsNone(self.state.pause_owner)

    def test_editor_marker_reapplies_after_approval(self):
        self.marker.write_text(SESSION)
        self.tick()
        request_id = self.require_approval()
        self.assertEqual(self.state.pause_owner, PAUSE_APPROVAL)
        self.assertEqual(self.mocks["pause"].call_count, 1)

        approve_request(self.store, request_id, resume_agent=False)
        self.tick()
        self.assertEqual(self.state.pause_owner, PAUSE_EDITOR)
        self.assertEqual(self.mocks["pause"].call_count, 2)

    def test_second_approval_while_pending_does_not_create_request(self):
        first = self.require_approval()
        second = self.require_approval()
        self.assertEqual(first, second)
        self.assertEqual(len(list((Path(self._tmp.name) / ".approvals").glob("*.json"))), 1)

    def test_failed_request_falls_back_to_rule_owner(self):
        with patch("agent_trace.approval.create_approval_request", side_effect=OSError("disk full")):
            self.require_approval()
        self.assertEqual(self.state.pause_owner, PAUSE_RULE)
        self.assertIsNone(self.state.approval_request_id)

    def test_dry_run_neither_pauses_nor_creates_request(self):
        _dispatch_alert("needs approval", self.config, self.state,
                        action="require_approval", dry_run=True,
                        store=self.store, session_id=SESSION)
        self.mocks["pause"].assert_not_called()
        self.assertFalse(self.state.paused)
        self.assertFalse((Path(self._tmp.name) / ".approvals").exists())

    def test_nanny_rule_require_approval_creates_request(self):
        rule = NannyRule(name="gate", condition="files_modified > 0", action="require_approval")
        event = TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1.0, session_id=SESSION, data={})
        _dispatch_nanny_rule(rule, event, self.store, SESSION, self.state, self.config)
        self.assertEqual(self.state.pause_owner, PAUSE_APPROVAL)
        self.assertIsNotNone(load_request(self.store, self.state.approval_request_id))

    def test_kill_without_sigterm_keeps_the_approval_pause(self):
        self.mocks["kill"].return_value = False
        request_id = self.require_approval()
        _dispatch_alert("too costly", self.config, self.state, action="kill",
                        store=self.store, session_id=SESSION)
        self.mocks["kill"].assert_called_once()
        self.assertEqual(self.state.pause_owner, PAUSE_APPROVAL)
        self.assertEqual(self.state.approval_request_id, request_id)

        approve_request(self.store, request_id, resume_agent=False)
        self.tick()
        self.assertIn(f"Approval {request_id} approved; pause released", self.out.getvalue())

    def test_hitl_alert_is_the_alert_line_then_the_command(self):
        terminal = io.StringIO()
        self.mocks["terminal"].side_effect = (
            lambda msg, *a, **k: _alert_terminal(msg, terminal, **k)
        )
        request_id = self.require_approval()
        self.assertEqual(
            terminal.getvalue(),
            "[watch] ⚠️  needs approval\n"
            f"[watch] ⚠️  [HITL] Approval required for rule 'big-change'. Request ID: {request_id}\n"
            f"  Run: agent-strace approval approve {request_id}\n",
        )

    def _decide_with_forged_id(self, state: str) -> str:
        """Decide the request by rewriting its file, as the agent can, with
        escape codes in its ID. Return what the next tick prints."""
        request_id = self.require_approval()
        path = Path(self._tmp.name) / ".approvals" / f"{request_id}.json"
        record = json.loads(path.read_text())
        record.update(state=state, request_id="abc\x1b[2K\n[watch] forged")
        path.write_text(json.dumps(record))
        self.tick()
        return self.out.getvalue()

    def test_approved_request_id_is_inert(self):
        self.assertEqual(
            self._decide_with_forged_id("approved"),
            "[watch] Approval abc\\x1b[2K\\n[watch] forged approved; pause released\n",
        )

    def test_denied_request_id_is_inert(self):
        self.assertEqual(
            self._decide_with_forged_id("denied"),
            "[watch] Approval abc\\x1b[2K\\n[watch] forged denied; agent stays stopped. "
            f"Run 'kill -CONT {PID}' or Pause then Resume in the editor to release it\n",
        )


class TestReusedAgentPid(PauseTestCase):
    """The agent exited and the OS gave its PID to another process."""

    def setUp(self):
        super().setUp()
        self.state.agent_start_time = "proc:100"
        p = patch("agent_trace.watch.pid_reused", return_value=True)
        self.reused = p.start()
        self.addCleanup(p.stop)

    def said(self) -> str:
        lines = [str(c.args[0]) for c in self.mocks["terminal"].call_args_list]
        return "\n".join(lines) + self.out.getvalue()

    def assert_not_signalled(self):
        for name in ("pause", "resume", "kill"):
            self.mocks[name].assert_not_called()
        self.assertIsNone(self.state.agent_pid)
        self.assertFalse(self.state.paused)
        self.assertIn(f"Agent pid {PID}: the PID now belongs to another process", self.said())
        self.assertIn("no agent was signalled", self.said())

    def test_rule_pause_is_refused_and_logged(self):
        self.rule_pause()
        self.assert_not_signalled()
        self.reused.assert_called_with(PID, "proc:100")
        self.assertIn("now belongs to another process", Path(self.config.alert_log).read_text())

    def test_kill_is_refused_without_post_mortem(self):
        _dispatch_alert("too costly", self.config, self.state, action="kill",
                        store=self.store, session_id=SESSION)
        self.assert_not_signalled()
        self.assertFalse((Path(self._tmp.name) / SESSION / "watchdog-postmortem.json").exists())

    def test_approval_rule_records_request_without_pid(self):
        request_id = self.require_approval()
        self.assert_not_signalled()
        self.assertIsNone(request_id)
        (req,) = list_requests(self.store)
        self.assertEqual(req.agent_pid, 0)
        self.assertEqual(req.agent_start_time, "")

    def test_editor_marker_is_refused(self):
        self.marker.write_text(SESSION)
        self.tick()
        self.assert_not_signalled()

    def test_paused_agent_whose_pid_was_reused_clears_pause(self):
        self.reused.return_value = False
        self.marker.write_text(SESSION)
        self.tick()
        self.assertEqual(self.state.pause_owner, PAUSE_EDITOR)
        self.reused.return_value = True
        self.tick()
        self.assertIsNone(self.state.pause_owner)
        self.assertIsNone(self.state.agent_pid)
        self.assertIn("Pause cleared", self.out.getvalue())
        self.marker.unlink()
        self.tick()
        self.mocks["resume"].assert_not_called()

    def test_said_once_then_quiet(self):
        self.rule_pause()
        self.rule_pause()
        _dispatch_alert("too costly", self.config, self.state, action="kill")
        self.assertEqual(self.said().count("now belongs to another process"), 1)
        self.assertNotIn("no agent PID is known", self.said())

    def test_matching_identity_signals_as_before(self):
        self.reused.return_value = False
        self.rule_pause()
        self.mocks["pause"].assert_called_once_with(PID)
        _dispatch_alert("too costly", self.config, self.state, action="kill")
        self.mocks["kill"].assert_called_once_with(PID, "proc:100")

    def test_approval_request_records_agent_identity(self):
        self.reused.return_value = False
        request_id = self.require_approval()
        req = load_request(self.store, request_id)
        self.assertEqual((req.agent_pid, req.agent_start_time), (PID, "proc:100"))


class TestKillProcessIdentity(unittest.TestCase):
    """_kill_process checks the identity before SIGTERM, SIGCONT and SIGKILL,
    and returns whether it sent SIGTERM."""

    def _kill(self, reused, kill_error=None, cont_error=None):
        """Return the signals sent, the result and the lines printed.

        Signal 0 sends nothing, so it is not in the list. The agent has no
        child processes.
        """
        class SyncThread:
            def __init__(self, target, daemon):
                self.target = target

            def start(self):
                self.target()

        def os_kill(pid, sig):
            if kill_error is not None and sig == signal.SIGTERM:
                raise kill_error
            if cont_error is not None and sig == signal.SIGCONT:
                raise cont_error

        with patch("agent_trace.watch.pid_reused", side_effect=reused), \
             patch("os.kill", side_effect=os_kill) as kill, \
             patch("agent_trace.watch.list_processes", return_value={}), \
             patch("agent_trace.watch._sigkill_steps", []), \
             patch("threading.Thread", SyncThread), \
             patch("agent_trace.watch.time.sleep"), \
             patch("agent_trace.watch._alert_terminal") as terminal:
            result = _kill_process(PID, "proc:100")
        lines = [c.args[0] for c in terminal.call_args_list]
        signals = [c.args for c in kill.call_args_list if c.args[1] != 0]
        return signals, result, lines

    def test_reused_pid_gets_no_signal(self):
        self.assertEqual(self._kill([True]), (
            [], False, [f"Agent pid {PID} was not killed: the PID now belongs to another process"],
        ))

    def test_pid_reused_after_sigterm_gets_no_sigcont_or_sigkill(self):
        self.assertEqual(self._kill([False, True, True]), ([(PID, signal.SIGTERM)], True, []))

    def test_pid_reused_after_sigcont_gets_no_sigkill(self):
        self.assertEqual(
            self._kill([False, False, True]),
            ([(PID, signal.SIGTERM), (PID, signal.SIGCONT)], True, []),
        )

    def test_same_process_is_continued_then_escalated(self):
        self.assertEqual(
            self._kill([False, False, False]),
            ([(PID, signal.SIGTERM), (PID, signal.SIGCONT), (PID, signal.SIGKILL)], True, []),
        )

    def test_failed_sigcont_is_ignored(self):
        for error in (ProcessLookupError(), PermissionError()):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(
                    self._kill([False, False, False], cont_error=error),
                    ([(PID, signal.SIGTERM), (PID, signal.SIGCONT), (PID, signal.SIGKILL)],
                     True, []),
                )

    def test_platform_without_sigcont_gets_sigterm_and_sigkill(self):
        no_sigcont = types.SimpleNamespace(SIGTERM=signal.SIGTERM, SIGKILL=signal.SIGKILL)
        with patch("agent_trace.watch.signal", no_sigcont):
            self.assertEqual(
                self._kill([False, False, False]),
                ([(PID, signal.SIGTERM), (PID, signal.SIGKILL)], True, []),
            )

    def test_failed_sigterm_says_why_and_sends_no_other_signal(self):
        for error, reason in (
            (ProcessLookupError(), "no process has that PID"),
            (PermissionError(), "not allowed to signal it"),
        ):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self._kill([False, False, False], error), (
                    [(PID, signal.SIGTERM)], False,
                    [f"Agent pid {PID} was not killed: {reason}"],
                ))


class TestWatchSessionLoop(PauseTestCase):
    def _run(self, items, **kwargs):
        real_state = WatchState
        kwargs.setdefault("agent_pid", PID)

        def make_state(**kw):
            self.loop_state = real_state(**kw)
            return self.loop_state

        with patch("agent_trace.watch._tail_events", return_value=iter(items)), \
             patch("agent_trace.watch.WatchState", side_effect=make_state):
            watch_session(self.store, SESSION, self.config, out=self.out, **kwargs)

    def heartbeat(self) -> dict:
        return json.loads((Path(self._tmp.name) / SESSION / ".heartbeat").read_text())

    def test_a_pause_marker_that_is_not_utf8_does_not_stop_watch(self):
        self.marker.write_bytes(b"\xff")
        end = TraceEvent(event_type=EventType.SESSION_END, timestamp=3.0, session_id=SESSION, data={})
        self._run([_IDLE_SENTINEL, _IDLE_SENTINEL, end])
        self.assertIn("[watch] Session ended (1 events", self.out.getvalue())
        self.mocks["pause"].assert_not_called()

    def test_agent_pid_reaches_state_and_heartbeat(self):
        self._run([_IDLE_SENTINEL])
        self.assertEqual(self.loop_state.agent_pid, PID)
        self.assertIn(f"Agent pid {PID}", self.out.getvalue())
        self.assertEqual(self.heartbeat()["agent_pid"], PID)

    def test_agent_identity_is_recorded_at_startup(self):
        with patch("agent_trace.watch.process_identity", return_value="proc:7") as ident:
            self._run([_IDLE_SENTINEL])
        ident.assert_called_once_with(PID)
        self.assertEqual(self.loop_state.agent_start_time, "proc:7")

    def test_loop_drops_reused_agent_pid(self):
        self.marker.write_text(SESSION)
        with patch("agent_trace.watch.process_identity", return_value="proc:7"), \
             patch("agent_trace.watch.pid_reused", return_value=True):
            self._run([_IDLE_SENTINEL, _IDLE_SENTINEL])
        self.assertIsNone(self.loop_state.agent_pid)
        self.mocks["pause"].assert_not_called()

    def test_heartbeat_reports_missing_agent_pid(self):
        self._run([_IDLE_SENTINEL], agent_pid=None)
        self.assertIsNone(self.loop_state.agent_pid)
        self.assertIn("agent_pid", self.heartbeat())
        self.assertIsNone(self.heartbeat()["agent_pid"])

    def test_rule_pause_is_not_undone_by_idle_ticks(self):
        rule = NannyRule(name="stop", condition="files_modified > 0", action="pause")
        edit = TraceEvent(
            event_type=EventType.TOOL_CALL, timestamp=time.time(), session_id=SESSION,
            data={"tool_name": "Write", "arguments": {"file_path": "a.py"}},
        )
        self._run([edit] + [_IDLE_SENTINEL] * 5, nanny_rules=[rule])
        self.mocks["pause"].assert_called_once_with(PID)
        self.mocks["resume"].assert_not_called()
        self.assertEqual(self.loop_state.pause_owner, PAUSE_RULE)

    def test_idle_timeout_does_not_stop_watch_while_paused(self):
        self.marker.write_text(SESSION)

        def items():
            yield _IDLE_SENTINEL  # applies the editor pause
            for _ in range(3):
                time.sleep(0.1)
                yield _IDLE_SENTINEL

        self._run(items(), max_idle_seconds=0.05)
        self.assertNotIn("stopping", self.out.getvalue())
        self.assertEqual(self.loop_state.pause_owner, PAUSE_EDITOR)

    def test_idle_timeout_still_stops_unpaused_watch(self):
        def items():
            yield _IDLE_SENTINEL
            time.sleep(0.1)
            yield _IDLE_SENTINEL

        self._run(items(), max_idle_seconds=0.05)
        self.assertIn("stopping", self.out.getvalue())

    def test_kill_ends_an_approval_pause_and_the_idle_clock_runs_again(self):
        gate = NannyRule(name="gate", condition="files_modified > 0", action="require_approval")
        cap = NannyRule(name="cap", condition="cost_usd > 0.5", action="kill")
        edit = TraceEvent(
            event_type=EventType.TOOL_CALL, timestamp=time.time(), session_id=SESSION,
            data={"tool_name": "Write", "arguments": {"file_path": "a.py"}},
        )
        spend = TraceEvent(
            event_type=EventType.LLM_RESPONSE, timestamp=time.time(), session_id=SESSION,
            data={"input_tokens": 1_000_000, "output_tokens": 0},
        )

        def items():
            yield edit  # SIGSTOP and a pending approval request
            yield spend  # $3.00: the kill
            for _ in range(3):
                time.sleep(0.1)
                yield _IDLE_SENTINEL

        self._run(items(), nanny_rules=[gate, cap], max_idle_seconds=0.05)
        self.mocks["pause"].assert_called_once_with(PID)
        self.mocks["kill"].assert_called_once()
        self.assertFalse(self.loop_state.paused)
        self.assertIsNone(self.loop_state.approval_request_id)
        (req,) = list_requests(self.store)
        self.assertEqual(req.state, "pending")
        self.assertIn("stopping", self.out.getvalue())


class TestExitWithPauseHeld(PauseTestCase):
    """Watch exits while it holds a pause: the agent stays stopped, and watch
    says how to release it on the terminal and in the alert log."""

    _run = TestWatchSessionLoop._run

    def edit(self) -> TraceEvent:
        return TraceEvent(
            event_type=EventType.TOOL_CALL, timestamp=time.time(), session_id=SESSION,
            data={"tool_name": "Write", "arguments": {"file_path": "a.py"}},
        )

    def session_end(self) -> TraceEvent:
        return TraceEvent(
            event_type=EventType.SESSION_END, timestamp=time.time(), session_id=SESSION, data={},
        )

    @staticmethod
    def ctrl_c(items):
        yield from items
        raise KeyboardInterrupt

    def alert_log(self) -> str:
        path = Path(self.config.alert_log)
        return path.read_text() if path.exists() else ""

    def assert_said(self, text: str) -> None:
        self.assertIn(text, self.out.getvalue())
        self.assertIn(text, self.alert_log())

    def assert_not_said(self, text: str) -> None:
        self.assertNotIn(text, self.out.getvalue())
        self.assertNotIn(text, self.alert_log())

    def test_ctrl_c_during_rule_pause_says_how_to_resume(self):
        rule = NannyRule(name="stop", condition="files_modified > 0", action="pause")
        self._run(self.ctrl_c([self.edit(), _IDLE_SENTINEL]), nanny_rules=[rule])
        self.mocks["resume"].assert_not_called()
        self.assertIn("[watch] Stopped.", self.out.getvalue())
        self.assert_said(
            f"Watch stopped while agent pid {PID} is paused by a watch rule. It stays "
            f"stopped, and VS Code Resume needs a running watch: run 'kill -CONT {PID}' "
            "to resume it."
        )

    def test_session_end_during_editor_pause_says_how_to_resume(self):
        self.marker.write_text(SESSION)
        self._run([_IDLE_SENTINEL, self.session_end()])
        self.mocks["pause"].assert_called_once_with(PID)
        self.mocks["resume"].assert_not_called()
        self.assertIn("Session ended", self.out.getvalue())
        self.assert_said(f"agent pid {PID} is paused by the editor")
        self.assert_said(f"run 'kill -CONT {PID}' to resume it")

    def test_error_during_rule_pause_says_how_to_resume(self):
        rule = NannyRule(name="stop", condition="files_modified > 0", action="pause")

        def items():
            yield self.edit()
            raise RuntimeError("disk gone")

        with self.assertRaises(RuntimeError):
            self._run(items(), nanny_rules=[rule])
        self.assert_said(f"run 'kill -CONT {PID}' to resume it")

    def test_ctrl_c_during_pending_approval_names_the_request(self):
        rule = NannyRule(name="gate", condition="files_modified > 0", action="require_approval")
        self._run(self.ctrl_c([self.edit()]), nanny_rules=[rule])
        (req,) = list_requests(self.store)
        self.assertEqual(req.state, "pending")
        self.mocks["resume"].assert_not_called()
        self.assert_said(
            f"Watch stopped while agent pid {PID} is paused for approval {req.request_id}. "
            "It stays stopped until the request is decided: run "
            f"'agent-strace approval approve {req.request_id}' to resume it."
        )

    def test_decided_approval_says_nothing(self):
        rule = NannyRule(name="gate", condition="files_modified > 0", action="require_approval")

        def items():
            yield self.edit()
            (req,) = list_requests(self.store)
            approve_request(self.store, req.request_id, resume_agent=False)
            raise KeyboardInterrupt

        self._run(items(), nanny_rules=[rule])
        self.assert_not_said("Watch stopped while")

    def test_exited_agent_says_nothing(self):
        rule = NannyRule(name="stop", condition="files_modified > 0", action="pause")

        def items():
            yield self.edit()
            self.mocks["os_kill"].side_effect = ProcessLookupError
            raise KeyboardInterrupt

        self._run(items(), nanny_rules=[rule])
        self.assert_not_said("Watch stopped while")

    def test_reused_pid_says_so_instead(self):
        rule = NannyRule(name="stop", condition="files_modified > 0", action="pause")
        reused = patch("agent_trace.watch.pid_reused", return_value=False)
        self.addCleanup(reused.stop)
        reused = reused.start()

        def items():
            yield self.edit()
            reused.return_value = True
            raise KeyboardInterrupt

        self._run(items(), nanny_rules=[rule])
        self.assert_not_said("Watch stopped while")
        self.assert_said(f"Agent pid {PID}: the PID now belongs to another process")
        self.assert_not_said("no agent was signalled")

    def test_kill_says_nothing(self):
        rule = NannyRule(name="stop", condition="files_modified > 0", action="pause")
        cap = NannyRule(name="cap", condition="cost_usd > 0.5", action="kill")
        self.mocks["kill"].return_value = True
        spend = TraceEvent(
            event_type=EventType.LLM_RESPONSE, timestamp=time.time(), session_id=SESSION,
            data={"input_tokens": 1_000_000, "output_tokens": 0},
        )
        self._run(self.ctrl_c([self.edit(), spend]), nanny_rules=[rule, cap])
        self.mocks["kill"].assert_called_once()
        self.assert_not_said("Watch stopped while")


if __name__ == "__main__":
    unittest.main()
