"""Manual backfill across reviewed trace stores, starting with an empty login."""

import contextlib
import io
import json
import os
import sys
from unittest import mock

try:
    import _no_telemetry  # noqa: F401
    from test_push import MACHINE_KEY, NOW, PushCase, no_network, stored_meta_or_none
except ImportError:
    from tests import _no_telemetry  # noqa: F401
    from tests.test_push import MACHINE_KEY, NOW, PushCase, no_network, stored_meta_or_none

from agent_trace import cli, push
from agent_trace.store import TraceStore


class TestPushDiscovery(PushCase):
    def setUp(self):
        super().setUp()
        os.chdir(self.home)
        self.a = self.home / "code" / "nested" / "a"
        self.b = self.home / "other" / "b"
        self.roots = ("--discover", str(self.home / "code"), "--discover", str(self.home / "other"))
        self.save_login("http://127.0.0.1:9", projects={})

    def record(self, repo, session, *, project=None, started_at=NOW):
        self.store = TraceStore(repo / ".agent-traces", redact=False)
        self.make_session(session, 2, project=str(project or repo), started_at=started_at)
        return repo / ".agent-traces" / push.LEDGER_FILE

    def command(self, *argv, answer="\n", cancel=False):
        args = cli.build_parser().parse_args(["push", *argv])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(answer)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = push.run_push(args, clock=self.fake.clock())
        self.assertNotIn(MACHINE_KEY, out.getvalue() + err.getvalue())
        if cancel:
            self.assertNotEqual(code, 0)
        else:
            self.assertEqual(code, 0, err.getvalue())
        return out.getvalue()

    def test_select_from_home_preview_elsewhere_upload_once_per_store(self):
        port, _ = self.collector()
        endpoint = f"http://127.0.0.1:{port}"
        self.save_login(endpoint, projects={})
        old = self.record(self.a, "archived", started_at=1_000_000_000)
        recent = self.record(self.b, "current")
        self.record(self.b.parent / "z", "private")
        with no_network():
            listed = self.command(*self.roots, answer="3\n")
            self.assertIn(str(self.a), listed)
            self.assertIn(str(self.b), listed)
            saved = json.loads(self.push_json.read_text(encoding="utf-8"))
            self.assertEqual((saved["endpoint"], saved["key"]), (endpoint, MACHINE_KEY))
            os.chdir(self.work)
            shown = self.command("--all", "--dry-run", "--show")
            for session in ("archived", "current"):
                self.assertIn(f"--- {session}: POST /sessions", shown)
            self.assertNotIn("--- private: POST", shown)
            self.assertNotIn("echo 0", shown)
            self.assertFalse(old.exists())
            self.assertFalse(recent.exists())

        self.command("--all")
        self.assertIsNone(stored_meta_or_none(port, "private"))
        for session, ledger in (("archived", old), ("current", recent)):
            self.assert_stored_once(port, session, 2)
            entries = json.loads(ledger.read_text(encoding="utf-8"))["endpoints"][endpoint]["sessions"]
            self.assertEqual(set(entries), {session})
            self.assertEqual(entries[session]["status"], push.UPLOADED)
        with no_network():
            self.command("--all")

    def test_discovery_preview_and_cancel_leave_the_previous_selection_intact(self):
        self.record(self.a, "selected")
        self.record(self.b, "another")
        with no_network():
            self.command("--discover", str(self.a))
            before = self.push_json.read_bytes()
            listed = self.command("--discover", str(self.b), "--dry-run", answer="")
            self.assertIn(str(self.b), listed)
            self.assertEqual(self.push_json.read_bytes(), before)
            self.command("--discover", str(self.b), answer="", cancel=True)
            self.assertEqual(self.push_json.read_bytes(), before)
            shown = self.command("--all", "--dry-run", "--show")
            self.assertIn("--- selected: POST /sessions", shown)
            self.assertNotIn("--- another: POST", shown)
            self.command("--discover", str(self.b))
            shown = self.command("--all", "--dry-run", "--show")
            self.assertNotIn("--- selected: POST", shown)
            self.assertIn("--- another: POST /sessions", shown)

    def test_numbered_exclusions_survive_another_discovery(self):
        self.record(self.a, "included")
        self.record(self.b, "excluded")
        with no_network():
            self.command(*self.roots, answer="2\n")
            self.command(*self.roots)
            shown = self.command("--all", "--dry-run", "--show")
            self.assertIn("--- included: POST /sessions", shown)
            self.assertNotIn("--- excluded: POST", shown)

    def test_only_reviewed_store_project_pairs_receive_future_sessions(self):
        self.record(self.a, "original-a")
        self.record(self.b, "original-b")
        with no_network():
            self.command(*self.roots)
            self.record(self.a, "later")
            self.record(self.a, "other-store-project", project=self.b)
            self.record(self.a, "new-working-dir", project=self.a / "subdir")
            self.record(self.b.parent / "new", "new-store", project=self.b)
            shown = self.command("--all", "--dry-run", "--show")
            self.assertIn("--- later: POST /sessions", shown)
            for session in ("other-store-project", "new-working-dir", "new-store"):
                self.assertNotIn(f"--- {session}: POST", shown)
