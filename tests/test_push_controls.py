"""Settings and consent for automatic uploads. No collector required."""

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_trace import cli, login, push, push_controls

try:
    from _no_telemetry import without_telemetry
except ImportError:
    from tests._no_telemetry import without_telemetry


ENDPOINT = "https://collector.example.com"
KEY = "synthetic-test-collector-key"


class Terminal(io.StringIO):
    def isatty(self):
        return True


class TestPushControls(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.path = self.home / ".agent-strace" / "push.json"
        self.project = str(self.home / "project")
        self.other = str(self.home / "other")
        self.out, self.err = Terminal(), io.StringIO()
        for patcher in (
            mock.patch.dict(os.environ, without_telemetry({"HOME": str(self.home), "USERPROFILE": str(self.home)})),
            mock.patch.object(sys, "stdout", self.out),
            mock.patch.object(sys, "stderr", self.err),
            mock.patch("socket.create_connection", side_effect=AssertionError("unexpected network call")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.assertNotIn(KEY, self.out.getvalue() + self.err.getvalue())

    def seed(self, **fields):
        data = {
            "version": 1, "endpoint": ENDPOINT, "key": KEY,
            "projects": {self.other: {"upload": False}}, "saved_at": 10, "key_id": "example",
        }
        data.update(fields)
        login._write_push_file(self.path, data)
        return data

    def saved(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def change(self, action, *, all_stores=False, answer="", tty=True, **options):
        args = SimpleNamespace(push_action=action, all_stores=all_stores, **options)
        stream = Terminal(answer) if tty else io.StringIO(answer)
        with mock.patch.object(sys, "stdin", stream), mock.patch("os.getcwd", return_value=self.project):
            return push_controls.change(args, self.out, self.err)

    def sign_in(self, answers, *, tty=True, **options):
        args = SimpleNamespace(endpoint=ENDPOINT, trace_dir=str(self.home / ".agent-traces"), **options)
        stream = Terminal(answers) if tty else io.StringIO(answers)
        with (
            mock.patch.object(sys, "stdin", stream),
            mock.patch.object(login, "start_sign_in", return_value=404),
            mock.patch.object(login, "check_key"),
        ):
            self.assertEqual(login.run_login(args, read_secret=lambda _: KEY), 0, self.err.getvalue())

    def test_home_login_offers_future_sessions_without_discovering_old_ones(self):
        self.sign_in("y\n")
        saved = self.saved()
        self.assertEqual(saved["projects"], {})
        self.assertRegex(saved["auto_push"]["id"], r"^[0-9a-f]{32}$")
        self.assertGreater(saved["auto_push"]["since"], 0)
        self.assertEqual(push_controls.auto_config(saved), saved["auto_push"])
        for text in ("metadata", ENDPOINT, "5 minutes", "session end", "Older sessions",
                     "push off --all", "push --discover DIR", "automatic uploads? [y/N]"):
            self.assertIn(text, self.out.getvalue())

    def test_only_separate_interactive_confirmation_enables_uploads(self):
        for answer, options in (
            ("", {}), ("\n", {}), ("n\n", {}), ("invalid\n", {}), ("y\n", {"yes": True}),
            ("yes\n", {"tty": False}), (KEY + "\ny\n", {"tty": False, "key_stdin": True}),
        ):
            with self.subTest(options=options):
                self.sign_in(answer, **options)
                self.assertNotIn("auto_push", self.saved())
                self.path.unlink()
        self.assertIn("push on --all", self.out.getvalue())
        with mock.patch.object(sys, "stdout", io.StringIO()):
            self.sign_in("yes\n")
        self.assertNotIn("auto_push", self.saved())

    def test_cli_enables_older_login_and_turns_off_without_interaction(self):
        login._write_push_file(self.path, {"version": 1, "key": KEY, "endpoint": ENDPOINT})
        parser = cli.build_parser()
        with mock.patch.object(sys, "stdin", Terminal("yes\n")):
            self.assertEqual(push.run_push(parser.parse_args(["push", "on", "--all"])), 0)
        self.assertEqual(self.saved()["projects"], {})
        self.assertIsNotNone(push_controls.auto_config(self.saved()))
        with mock.patch.object(sys, "stdin", io.StringIO()):
            self.assertEqual(push.run_push(parser.parse_args(["push", "off", "--all"])), 0)
        self.assertNotIn("auto_push", self.saved())
        self.assertEqual(self.saved()["key"], KEY)

    def test_manual_selection_is_independent_and_exclusions_survive(self):
        with mock.patch.object(login, "find_projects", return_value=[login.Project(self.other, 2)]):
            self.sign_in("1\nyes\n")
        self.assertEqual(self.saved()["projects"], {self.other: {"upload": False}})
        self.assertIsNotNone(push_controls.auto_config(self.saved()))
        self.sign_in("y\n\n")
        self.assertNotIn("auto_push", self.saved())
        self.assertEqual(self.saved()["projects"], {self.other: {"upload": False}})

    def test_login_keeps_aliases_off_if_either_row_is_excluded(self):
        alias = self.project.upper()
        rows = [login.Project(alias, 1), login.Project(self.project, 1), login.Project(self.other, 1)]
        with mock.patch.object(login, "find_projects", return_value=rows), \
                mock.patch("os.path.samefile", side_effect=lambda a, b: a.lower() == b.lower()):
            self.sign_in("1\ny\n")
        choices = self.saved()["projects"]
        self.assertFalse(choices[alias]["upload"])
        self.assertFalse(choices[self.project]["upload"])
        self.assertTrue(choices[self.other]["upload"])
        self.assertIn("1 on, 2 off.", self.out.getvalue())

    def test_enable_is_local_idempotent_and_status_is_read_only(self):
        original = self.seed()
        self.assertEqual(self.change("on", all_stores=True, answer="y\n"), 0)
        enabled = self.saved()
        self.assertEqual(enabled, {**original, "auto_push": enabled["auto_push"]})
        self.assertEqual(self.change("on", all_stores=True), 0)
        self.out.seek(0)
        self.out.truncate()
        self.assertEqual(login.run_login_status(SimpleNamespace()), 0)
        self.assertIn("Automatic uploads are on", self.out.getvalue())
        self.assertEqual(self.saved(), enabled)
        self.assertEqual(self.change("off", all_stores=True), 0)
        self.assertEqual(self.saved(), original)
        self.assertEqual(self.change("on", all_stores=True, answer="YES\n"), 0)
        self.assertNotEqual(self.saved()["auto_push"]["id"], enabled["auto_push"]["id"])
        self.assertEqual(login.run_logout(SimpleNamespace()), 0)
        self.assertEqual(self.saved(), {"version": 1, "projects": original["projects"]})

    def test_project_switches_are_exact_and_do_not_enable_automatic_uploads(self):
        self.assertEqual(self.change("off"), 0)
        self.assertEqual(self.saved()["projects"], {self.project: {"upload": False}})
        self.assertNotEqual(self.change("on", answer="yes\n"), 0)
        self.sign_in("\n")
        self.assertNotEqual(self.change("on", answer="\n"), 0)
        self.assertFalse(self.saved()["projects"][self.project]["upload"])
        self.assertIn("older sessions", self.out.getvalue())
        self.assertEqual(self.change("on", answer="y\n"), 0)
        self.assertTrue(self.saved()["projects"][self.project]["upload"])
        self.assertNotIn("auto_push", self.saved())

    def test_excluding_a_project_preserves_other_choices_and_generation(self):
        original = self.seed()
        self.assertEqual(self.change("on", all_stores=True, answer="yes\n"), 0)
        enabled = self.saved()
        self.assertEqual(self.change("off"), 0)
        self.assertEqual(self.saved(), {
            **enabled, "projects": {**original["projects"], self.project: {"upload": False}},
        })
        self.assertEqual(self.change("on", answer="y\n"), 0)
        for message in ("Future manual pushes", "including retained sessions?", "while uploads were off",
                        "Automatic uploads will resume"):
            self.assertIn(message, self.out.getvalue())
        self.assertEqual(self.saved()["auto_push"], enabled["auto_push"])
        self.assertFalse(self.saved()["projects"][self.other]["upload"])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    def test_refused_or_piped_confirmation_changes_nothing(self):
        original = self.seed()
        for all_stores in (False, True):
            for answer, tty in (("n\n", True), ("", True), ("yes\n", False)):
                self.assertNotEqual(self.change("on", all_stores=all_stores, answer=answer, tty=tty), 0)
                self.assertEqual(self.saved(), original)

    def test_malformed_consent_stays_off(self):
        self.assertIsNone(push_controls.auto_config(None))
        for bad in (None, True, {}, "enabled", {"id": True, "since": 10}, {"id": "z" * 32, "since": 10}):
            self.assertIsNone(push_controls.auto_config({"auto_push": bad}))
        for since in (0, -1, "now", True, None, float("nan"), float("inf"), 10**400):
            self.assertIsNone(push_controls.auto_config({"auto_push": {"id": "a" * 32, "since": since}}))

    def test_malformed_login_cannot_enable_uploads_or_leak_key(self):
        for fields in ({"key": "short"}, {"endpoint": "broken"}, {"projects": []}, {"version": 2}):
            before = self.seed(**fields)
            self.assertNotEqual(self.change("on", all_stores=True, answer="yes\n"), 0)
            self.assertEqual(self.saved(), before)
        self.seed(endpoint=ENDPOINT + "/" + KEY)
        self.assertNotEqual(self.change("on", all_stores=True, answer="no\n"), 0)

    def test_bad_flags_or_busy_lock_do_not_change_settings(self):
        before = self.seed()
        for flags in ({"dry_run": True}, {"show": True}, {"discover": ["dir"]}, {"endpoint": ENDPOINT}):
            self.assertEqual(self.change("off", **flags), login.EXIT_USAGE)
        with mock.patch.object(login, "file_lock", side_effect=TimeoutError):
            self.assertNotEqual(self.change("off"), 0)
        self.assertEqual(self.saved(), before)
        self.path.write_text("{", encoding="utf-8")
        self.assertNotEqual(self.change("off"), 0)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{")

    @unittest.skipIf(os.name == "nt", "symlinks require extra privileges on Windows")
    def test_refuses_a_symlinked_login(self):
        self.seed()
        other = self.home / "elsewhere.json"
        self.path.rename(other)
        before = other.read_bytes()
        self.path.symlink_to(other)
        self.assertNotEqual(self.change("on", all_stores=True, answer="y\n"), 0)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(other.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
