"""Automatic upload consent, queue isolation, retries and real hook delivery."""

import io
import json
import os
import subprocess
import sys
import time
from unittest import mock

try:
    import _no_telemetry  # noqa: F401
    from test_push import MACHINE_KEY, PushCase, no_network, stored_events, stored_meta_or_none
except ImportError:
    from tests import _no_telemetry  # noqa: F401
    from tests.test_push import MACHINE_KEY, PushCase, no_network, stored_events, stored_meta_or_none

from agent_trace import auto_push, hooks, login, push, push_controls
from agent_trace.fileutil import file_lock
from agent_trace.models import EventType, TraceEvent
from agent_trace.store import TraceStore


class AutomaticUploads(PushCase):
    def setUp(self):
        super().setUp()
        os.environ.pop("AGENT_STRACE_PUSH", None)
        self.save_login("http://127.0.0.1:9", projects={})
        self.repo = self.work / "repo"
        self.repo.mkdir()
        self.store = TraceStore(self.repo / ".agent-traces")
        self.queue = auto_push._state_file()
        self.opt = {"since": time.time() - 10, "id": "a" * 32}
        self.change(auto_push=self.opt)

    def change(self, **values):
        login._write_push_file(self.push_json, {**login.read_push_file(self.push_json), **values})

    def local(self, sid="recent", age=1):
        self.make_session(sid, project=str(self.repo), started_at=time.time() - age)
        self.event = TraceEvent(event_type=EventType.TOOL_CALL, session_id=sid)
        self.store.append_event(sid, self.event)

    def hook(self, directory, sid, name, **kw):
        payload = {"session_id": sid, "cwd": str(directory), **kw}
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            hooks.hook_main([name])

    def test_login_from_home_then_real_detached_worker_and_two_repos(self):
        port, _ = self.collector()
        self.save_login(f"http://127.0.0.1:{port}", projects={})
        self.local("archive", age=100)
        os.chdir(self.home)
        with mock.patch.object(push_controls, "_interactive", return_value=True), \
                mock.patch.object(sys, "stdin", io.StringIO("y\n")), no_network():
            self.assertEqual(self.run_push("on", "--all")[0], 0)
        other = self.work / "other"
        other.mkdir()
        children = []
        original = subprocess.Popen

        def spawn(args, **kwargs):
            proc = original(args, **kwargs)
            if "-I" in args:
                children.append(proc)
            return proc

        with mock.patch.object(subprocess, "Popen", side_effect=spawn):
            self.hook(self.repo, "first", "session-start")
            self.assertEqual(len(children), 1)
            self.assertEqual(children[0].wait(timeout=20), 0)
            self.assert_stored_once(port, "first", 1)
            self.hook(self.repo, "first", "user-prompt", prompt="a private prompt")
            self.hook(other, "second", "session-start")
            self.assertEqual(len(children), 1)
            self.hook(other, "second", "stop", last_assistant_message="a private reply")
            self.assertEqual(len(children), 2)
            self.assertEqual(children[-1].wait(timeout=20), 0)
        for sid in ("first", "second"):
            self.assert_stored_once(port, sid, 2)
            self.assertNotIn("a private", json.dumps(stored_events(port, sid)))
        self.assertIsNone(stored_meta_or_none(port, "archive"))
        self.assertEqual(login.read_push_file(self.push_json)["projects"], {})
        self.assertEqual(self.pending(), {})

    def pending(self):
        return json.loads(self.queue.read_text(encoding="utf-8"))["pending"]

    def queue_one(self):
        self.local()
        with mock.patch.object(auto_push, "_launch") as launch, no_network():
            auto_push.note(self.store, "recent", self.event, final=False)
            launch.assert_called_once()
        self.assertIn("recent", self.pending())

    def test_no_consent_no_background_work_on_upgrade_or_malformed_opt_in(self):
        with mock.patch.object(auto_push, "_launch") as launch, no_network():
            for n, opt in enumerate((None, True, {}, {"since": 1}, {**self.opt, "since": 0})):
                self.change(auto_push=opt)
                self.hook(self.repo, f"local{n}", "session-start")
            launch.assert_not_called()
            self.assertFalse(self.queue.exists())
            self.assertEqual(len(self.store.list_sessions()), 5)

    def test_resume_old_session_and_future_clock_skew_are_excluded(self):
        with mock.patch.object(auto_push, "_launch") as launch, no_network():
            for sid, age in (("old", 300), ("future", -300)):
                self.local(sid, age)
                auto_push.note(self.store, sid, self.event, final=True)
            launch.assert_not_called()
            self.assertFalse(self.queue.exists())

    def test_disabled_at_trigger_or_before_drain(self):
        self.queue_one()
        config = self.repo / ".agent-strace.yaml"
        config.write_text("push:\n  enabled: false\n", encoding="utf-8")
        with mock.patch.object(auto_push, "_launch") as launch, no_network():
            auto_push.drain()
            self.assertEqual(self.pending(), {})
            auto_push.note(self.store, "recent", self.event, final=True)
            config.unlink()
            with mock.patch.dict(os.environ, {"AGENT_STRACE_PUSH": "0"}):
                auto_push.note(self.store, "recent", self.event, final=True)
            for choice in (False, "false", 1, None):
                self.change(projects={str(self.repo): {"upload": choice}})
                auto_push.note(self.store, "recent", self.event, final=True)
            launch.assert_not_called()

    def test_stop_after_queue_and_new_consent_cannot_inherit_work(self):
        self.queue_one()
        with no_network():
            self.assertEqual(self.run_push("off", "--all")[0], 0)
            auto_push.drain()
            self.change(auto_push={**self.opt, "id": "b" * 32})
            auto_push.drain()
            self.push_json.unlink()
            auto_push.drain()

    def test_changed_consent_during_ledger_wait_blocks_next_request(self):
        self.queue_one()
        real = push.push_store

        def after_wait(*args, **kwargs):
            self.change(projects={str(self.repo): {"upload": False}})
            return real(*args, **kwargs)

        with no_network(), mock.patch.object(push, "push_store", side_effect=after_wait) as attempt:
            auto_push.drain()
            attempt.assert_called_once()
            self.assertIn("recent", self.pending())
            auto_push.drain()
            self.assertEqual(self.pending(), {})

    def test_recheck_config_before_sending_from_a_different_directory(self):
        self.queue_one()
        config = self.repo / ".agent-strace.json"
        with no_network():
            for invalid in ('{"push":{"enabled":0}}', '{'):
                config.write_text(invalid, encoding="utf-8")
                auto_push.drain()
                self.assertIn("recent", self.pending())
            config.write_text('{"push":{"endpoint":"https://another.example"}}', encoding="utf-8")
            auto_push.drain()
            self.assertEqual(self.pending(), {})
            config.unlink()
            with mock.patch.object(auto_push, "_launch"):
                auto_push.note(self.store, "recent", self.event, final=True)
            config.write_text('{"push":{"enabled":false}}', encoding="utf-8")
            auto_push.drain()
            self.assertEqual(self.pending(), {})

    def test_indented_yaml_blocks_hooks_and_previously_queued_uploads(self):
        self.queue_one()
        config = self.repo / ".agent-strace.yaml"
        with no_network(), mock.patch.object(auto_push, "_launch") as launch, \
                mock.patch.object(push, "_push_one", return_value=(True, "unexpected")) as attempt:
            config.write_text("  push:\n    enabled: false\n", encoding="utf-8")
            auto_push.drain()
            self.assertEqual(self.pending(), {})
            self.hook(self.repo, "disabled", "session-start")
            config.write_text("  push:\n    endpoint: https://other.example.com\n", encoding="utf-8")
            self.hook(self.repo, "different", "session-start")
            self.assertEqual(self.pending(), {})
            attempt.assert_not_called()
            launch.assert_not_called()

    def test_queue_has_no_credentials_and_only_one_worker_can_send(self):
        self.queue_one()
        self.assertNotIn(MACHINE_KEY, self.queue.read_text(encoding="utf-8"))
        if os.name != "nt":
            self.assertEqual(self.queue.stat().st_mode & 0o777, 0o600)
        with no_network(), mock.patch.object(auto_push, "_send", side_effect=[False, True]) as attempt:
            with file_lock(self.queue.with_name("push-worker")):
                auto_push.drain()
            attempt.assert_not_called()
            auto_push.drain()
            self.assertIn("recent", self.pending())
            auto_push.drain()
            self.assertEqual(attempt.call_count, 2)
            self.assertEqual(self.pending(), {})

    def test_worker_preserves_new_events_and_flushes_an_end_during_upload(self):
        self.queue_one()

        def race(*_):
            if attempt.call_count == 1:
                auto_push.note(self.store, "recent", self.event, final=True)
            return True

        with mock.patch.object(auto_push, "_launch"), mock.patch.object(auto_push, "_send", side_effect=race) as attempt:
            auto_push.drain()
            self.assertEqual(attempt.call_count, 2)
            self.assertEqual(self.pending(), {})

    def test_first_activity_and_end_flush_without_waiting_for_five_minutes(self):
        self.local()
        now = time.time()
        with mock.patch.object(auto_push, "_launch") as launch, no_network():
            for elapsed in (0, 3, 299, 300, 303):
                with mock.patch.object(time, "time", return_value=now + elapsed):
                    auto_push.note(self.store, "recent", self.event, final=False)
            self.assertEqual(launch.call_count, 2)
            hooks._write_event(self.store, "recent", TraceEvent(event_type=EventType.SESSION_END, session_id="recent"))
            self.assertEqual(launch.call_count, 3)

    def test_reused_id_keeps_pre_consent_lines_out_of_automatic_upload(self):
        self.local()
        self.store.append_event("recent", TraceEvent(
            event_type=EventType.TOOL_CALL, timestamp=self.opt["since"] - 1, session_id="recent",
        ))
        with no_network(), mock.patch.object(auto_push, "_launch"):
            auto_push.note(self.store, "recent", self.event, final=True)
            auto_push.drain()
            self.assertEqual(self.pending(), {})
            self.assertFalse((self.store.base_dir / push.LEDGER_FILE).exists())

    def test_case_alias_cannot_undo_a_project_exclusion(self):
        alias = self.work / "REPO"
        if not alias.exists() or not alias.samefile(self.repo):
            self.skipTest("requires case-insensitive directory names")
        self.change(projects={str(self.repo): {"upload": False}})
        with no_network(), mock.patch.object(auto_push, "_launch") as launch:
            self.hook(alias, "skipped", "session-start")
            launch.assert_not_called()
            with mock.patch.object(sys, "stdin", io.StringIO("\n")):
                self.assertEqual(self.run_push("--discover", str(alias))[0], 0)
            choices = login.read_push_file(self.push_json)["projects"]
            self.assertIs(choices[str(alias)]["upload"], False)
            self.assertNotIn("--- skipped:", self.run_push("--all", "--dry-run", "--show")[1])
            self.assertFalse(self.queue.exists())

    def test_shared_directory_never_enables_automatic_uploads(self):
        with mock.patch.dict(os.environ, {"AGENT_TRACE_DIR": str(self.traces)}), no_network(), \
                mock.patch.object(auto_push, "_launch") as launch:
            self.hook(self.repo, "mixed", "session-start")
            self.hook(self.work, "mixed", "stop", last_assistant_message="different project")
            launch.assert_not_called()
            self.assertFalse(self.queue.exists())

    def test_disabled_event_is_not_picked_up_by_a_queued_or_later_upload(self):
        self.queue_one()
        with no_network(), mock.patch.object(auto_push, "_launch"):
            with mock.patch.dict(os.environ, {"AGENT_STRACE_PUSH": "0"}):
                self.hook(self.repo, "recent", "user-prompt", prompt="private prompt")
            self.assertEqual(len(self.store.load_events("recent")), 2)
            auto_push.drain()
            self.hook(self.repo, "recent", "stop", last_assistant_message="continued")
            auto_push.drain()
            self.assertEqual(self.pending(), {})
            self.assertFalse((self.store.base_dir / push.LEDGER_FILE).exists())

    def test_concurrent_hooks_can_finish_in_reverse_order(self):
        self.local()
        newer = TraceEvent(session_id="recent", event_type=EventType.TOOL_CALL)
        self.store.append_event("recent", newer)
        with no_network(), mock.patch.object(auto_push, "_launch"):
            auto_push.note(self.store, "recent", newer, final=False)
            self.assertEqual(self.pending(), {})
            auto_push.note(self.store, "recent", self.event, final=False)
            self.assertEqual(self.pending()["recent"][3], auto_push._digest(newer.to_json()))

    def test_duplicate_id_stays_excluded_after_a_completed_drain(self):
        self.queue_one()
        with mock.patch.object(auto_push, "_send", return_value=True):
            auto_push.drain()
        with mock.patch.object(auto_push, "_launch"), no_network():
            self.hook(self.work, "recent", "session-start")
            self.hook(self.work, "recent", "stop", last_assistant_message="other")
            self.hook(self.repo, "recent", "stop", last_assistant_message="first")
            auto_push.drain()
            self.assertEqual(self.pending(), {})

    def test_full_queue_still_drains_for_a_new_session(self):
        self.queue_one()
        with mock.patch.object(auto_push, "MAX_PENDING", 1), no_network(), \
                mock.patch.object(auto_push, "_launch") as launch:
            self.hook(self.repo, "next", "session-start")
            self.hook(self.repo, "next", "stop", last_assistant_message="answer")
            launch.assert_called_once()
            self.assertEqual(set(self.pending()), {"recent"})

    def test_queue_failure_never_breaks_capture(self):
        with no_network(), mock.patch.object(auto_push, "_launch", side_effect=OSError):
            self.hook(self.repo, "saved", "session-start")
            self.assertEqual(len(self.store.load_events("saved")), 1)
            self.assertIn("saved", self.pending())
