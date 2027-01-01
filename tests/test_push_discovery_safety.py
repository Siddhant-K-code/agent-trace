"""Discovery reads explicit stores only and rechecks them before a manual upload."""

import argparse
import io
import json
import os
import shutil
import sys
import unittest
from unittest import mock

try:
    import _no_telemetry  # noqa: F401
    from test_push import MACHINE_KEY, PushCase, no_network
except ImportError:
    from tests import _no_telemetry  # noqa: F401
    from tests.test_push import MACHINE_KEY, PushCase, no_network

from agent_trace import login, push, push_discovery
from agent_trace.store import TraceStore

ENDPOINT = "https://collector.example.com"


class DiscoverySafety(PushCase):
    def setUp(self):
        super().setUp()
        self.a = self.work / "a"
        self.b = self.work / "b"
        self.save_login(ENDPOINT, projects={})
        self.out = io.StringIO()
        no_io = no_network()
        no_io.__enter__()
        self.addCleanup(no_io.__exit__, None, None, None)

    def record(self, repo, session_id, *, project=None):
        self.store = TraceStore(repo / ".agent-traces", redact=False)
        self.make_session(session_id, 1, project=str(project or repo))
        return self.store.base_dir

    def discover(self, *roots, dry=False, answer="\n"):
        args = argparse.Namespace(discover=list(map(str, roots or [self.work])), dry_run=dry)
        settings = push.load_settings(args, self.work)
        with mock.patch.object(sys, "stdin", io.StringIO(answer)):
            code = push_discovery.discover(args, settings, self.out, io.StringIO())
        self.assertEqual(code, 0)
        self.assertNotIn(MACHINE_KEY, self.out.getvalue())

    def reviewed(self):
        settings = push.load_settings(argparse.Namespace(endpoint=ENDPOINT), self.work)
        return {s.base_dir: pairs for s, pairs in push_discovery.reviewed_stores(settings, self.out)}

    def test_dry_run_without_a_key_creates_nothing(self):
        self.push_json.unlink()
        self.push_json.parent.rmdir()
        store = self.record(self.a, "ready")
        self.discover(dry=True)
        self.assertIn(str(self.a), self.out.getvalue())
        self.assertFalse(self.push_json.parent.exists())
        self.assertFalse((store / push.LEDGER_FILE).exists())
        with self.assertRaises(push.PushError):
            self.discover()

    def test_outside_hidden_dependencies_and_nested_stores_are_excluded(self):
        a = self.record(self.a, "ok")
        self.record(self.a, "outside", project=self.home)
        for i, hidden in enumerate(["node_modules", "vendor", ".hidden", "dist", "__pycache__"]):
            other = self.work / hidden / "repo"
            self.record(other, f"hidden{i}")
            self.record(self.a, f"elsewhere{i}", project=other)
        self.record(a / "nested", "nested")
        self.discover(self.work, self.a, a)
        self.assertEqual(self.reviewed(), {a: {"ok": str(self.a)}})
        self.assertNotIn("duplicate", self.out.getvalue())
        self.assertNotIn(str(self.home), self.out.getvalue())

    @unittest.skipUnless(os.name == "posix", "symlinks")
    def test_symlinked_projects_stores_and_ancestors_are_never_traversed(self):
        a = self.record(self.a, "safe")
        other = self.record(self.home, "unrelated")
        self.b.mkdir()
        (self.b / ".agent-traces").symlink_to(other, target_is_directory=True)
        link = self.work / "link"
        link.symlink_to(self.home, target_is_directory=True)
        self.record(self.a, "outside", project=link)
        self.discover()
        self.assertEqual(self.reviewed(), {a: {"safe": str(self.a)}})
        with self.assertRaises(push.PushError):
            self.discover(link)
        self.a.rename(self.root / "original")
        self.a.symlink_to(self.root / "original", target_is_directory=True)
        with self.assertRaises(push.PushError):
            self.reviewed()

    def test_duplicate_session_ids_skip_all_copies_even_if_added_after_review(self):
        first = self.record(self.a, "first")
        second = self.record(self.b, "second")
        for directory in [self.a, self.b]:
            self.record(directory, "both")
        self.discover()
        self.assertIn("duplicate", self.out.getvalue())
        self.assertEqual(self.reviewed(), {first: {"first": str(self.a)}, second: {"second": str(self.b)}})
        self.record(self.b, "first")
        self.assertEqual(self.reviewed(), {second: {"second": str(self.b)}})

    def test_store_with_only_duplicates_stays_in_the_collision_check(self):
        first = self.record(self.a, "unique")
        self.record(self.a, "both")
        self.record(self.b, "both")
        self.discover()
        self.assertEqual(self.reviewed(), {first: {"unique": str(self.a)}})

    def test_disabled_store_does_not_replace_selection(self):
        first = self.record(self.a, "ready")
        self.discover(self.a)
        prior = self.push_json.read_bytes()
        self.record(self.b, "private")
        (self.b / ".agent-strace.json").write_text('{"push":{"enabled":false}}', encoding="utf-8")
        self.discover(self.b)
        self.assertEqual(self.push_json.read_bytes(), prior)
        self.assertEqual(self.reviewed(), {first: {"ready": str(self.a)}})

    def test_workspace_refuses_discovery_and_readback(self):
        self.record(self.a, "ordinary")
        self.discover()
        os.environ["AGENT_STRACE_WORKSPACE"] = "team"
        with self.assertRaises(push.PushError):
            self.discover(dry=True)
        with self.assertRaises(push.PushError):
            self.reviewed()

    def test_preserve_unrelated_choices_extra_fields_and_off(self):
        self.record(self.a, "off")
        data = login.read_push_file(self.push_json)
        data["projects"] = {str(self.b): {"upload": False}, str(self.a): {"upload": False, "other": 42}}
        data["auto_push"] = {"id": "a" * 32, "since": 123}
        self.push_json.write_text(json.dumps(data), encoding="utf-8")
        self.discover()
        saved = login.read_push_file(self.push_json)
        self.assertEqual(saved.pop("project_stores"), {str(self.a / ".agent-traces"): [str(self.a)]})
        self.assertEqual(saved, data)

    def test_two_rows_for_one_directory_cannot_override_an_exclusion(self):
        alias = self.work / "A"
        self.record(self.a, "upper", project=alias)
        self.record(self.a, "lower")
        # Also exercise this path on case-sensitive CI hosts.
        alias.mkdir(exist_ok=True)
        with mock.patch("os.path.samefile", side_effect=lambda a, b: str(a).lower() == str(b).lower()):
            self.discover(answer="1\n")
            self.assertIn("0 on, 2 off.", self.out.getvalue())
            choices = login.read_push_file(self.push_json)["projects"]
            self.assertEqual(choices, {str(p): {"upload": False} for p in (alias, self.a)})
            code, shown, err = self.run_push("--all", "--dry-run", "--show")
            self.assertEqual(code, 0, err)
            self.assertNotIn("POST /sessions", shown)

    def test_indented_yaml_excludes_projects_and_checks_their_collectors(self):
        self.record(self.a, "first")
        self.discover()
        config = self.a / ".agent-strace.yaml"
        header = "# Settings\n---\n  capture:\n    mode: metadata-only\n  push:\n"
        config.write_text(header + "    enabled: false\n", encoding="utf-8")
        self.assertEqual(self.reviewed(), {})
        config.write_text(header + "    endpoint: https://other.example.com\n", encoding="utf-8")
        with self.assertRaises(push.PushError):
            self.reviewed()
        config.write_text(header + "    enabled: true\n", encoding="utf-8")
        self.assertEqual(self.reviewed(), {self.a / ".agent-traces": {"first": str(self.a)}})

    def test_ambiguous_config_cannot_silently_override_an_exclusion(self):
        self.record(self.a, "first")
        self.discover()
        config = self.a / ".agent-strace.yaml"
        for text in (
            '{"push": {"enabled": false, "enabled": true}}',
            '{"push": {"enabled": false}, "push": {}}',
            "  push:\n    enabled: false\n  push:\n    enabled: true\n",
            "  push: {enabled: false}\n",
            '"pu\\x73h":\n  enabled: false\n',
            "capture: {}\n---\n  push:\n    enabled: false\n",
            "defaults: &defaults\n  push:\n    enabled: false\n<<: *defaults\n",
        ):
            with self.subTest(config=text), self.assertRaises(push.PushError):
                config.write_text(text, encoding="utf-8")
                self.reviewed()

    def test_concurrent_login_change_is_not_overwritten(self):
        self.record(self.a, "on")
        original = login.choose_projects

        def during_review(*args, **kwargs):
            original(*args, **kwargs)
            self.save_login("https://new.example.com", projects={})

        with mock.patch.object(login, "choose_projects", during_review), self.assertRaises(push.PushError):
            self.discover()
        self.assertEqual(login.read_push_file(self.push_json)["endpoint"], "https://new.example.com")

    def test_bad_saved_sets_do_not_degrade_to_wildcards(self):
        store = str(self.record(self.a, "on"))
        for bad in [None, {}, [store], {store: []}, {store: "all"}, {store: [str(self.a), 1]},
                    {store: ["../a"]}, {str(self.work): [str(self.a)]}]:
            with self.subTest(bad=bad), self.assertRaises(push.PushError):
                settings = push.Settings(endpoint=ENDPOINT)
                settings.project_stores = bad
                push_discovery.reviewed_stores(settings, self.out)

    def test_the_other_collector_error_names_the_store_or_the_project(self):
        self.record(self.a, "first")
        nested = self.b / "nested"
        nested.mkdir(parents=True)
        self.record(self.b, "second", project=nested)
        self.discover()
        other = '{"push":{"endpoint":"https://other.example.com"}}'
        for directory, subject in ((self.b, f"store {self.b / '.agent-traces'}"), (nested, f"project {nested}")):
            config = directory / ".agent-strace.json"
            with self.subTest(directory=directory):
                config.write_text(other, encoding="utf-8")
                with self.assertRaises(push.PushError) as raised:
                    self.reviewed()
                self.assertEqual(raised.exception.code, push.EXIT_USAGE)
                self.assertEqual(str(raised.exception), (
                    f"{subject} is configured for another collector: push.endpoint in "
                    f".agent-strace.json names https://other.example.com, and this machine's key is for {ENDPOINT}"))
                config.write_text('{"push":{"endpoint":"not a url"}}', encoding="utf-8")
                with self.assertRaises(push.PushError) as raised:
                    self.reviewed()
                self.assertEqual(str(raised.exception), f"invalid collector in .agent-strace.json of {subject}")
                config.unlink()

    def test_a_project_turned_off_is_not_checked(self):
        first = self.record(self.a, "first")
        second = self.record(self.b, "second")
        self.discover()
        (self.b / ".agent-strace.json").write_text(
            '{"push":{"endpoint":"https://other.example.com"}}', encoding="utf-8")
        with self.assertRaises(push.PushError):
            self.reviewed()
        data = login.read_push_file(self.push_json)
        data["projects"][str(self.b)] = {"upload": False}
        self.push_json.write_text(json.dumps(data), encoding="utf-8")
        # Nothing of it is sent, so what its configuration names does not stop the others.
        self.assertEqual(self.reviewed(), {first: {"first": str(self.a)}, second: {"second": str(self.b)}})
        self.discover(dry=True)
        self.assertIn(f"  2. off  {self.b} (1 session)\n", self.out.getvalue())
        code, out, err = self.run_push("--all", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("Not sent: 1 session in projects turned off (run agent-strace push on in a project "
                      "to turn it on).", out)
        self.assertIn("Would send 1 session", out)

    def test_all_with_nothing_to_send_and_a_key_problem(self):
        store = self.record(self.a, "first")
        self.discover()
        shutil.rmtree(store / "first")
        data = login.read_push_file(self.push_json)
        data["key"] = "dev"
        self.push_json.write_text(json.dumps(data), encoding="utf-8")
        code, out, err = self.run_push("--all")
        self.assertEqual(code, 1)
        self.assertIn("is shorter than 16 characters", err)
        # The dry run says why a push would stop, and exits 0.
        code, out, err = self.run_push("--all", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("No sessions in reviewed projects to push.\nA push would stop: the key in ", out)

    def test_a_store_turned_off_in_its_config_is_skipped_with_a_project_gone(self):
        first = self.record(self.a, "first")
        nested = self.b / "nested"
        nested.mkdir(parents=True)
        self.record(self.b, "second", project=nested)
        self.discover()
        (self.b / ".agent-strace.json").write_text('{"push":{"enabled":false}}', encoding="utf-8")
        nested.rmdir()
        # The store's own config turns it off, so the missing project does not stop the rest,
        # with the project on or turned off.
        for upload in (True, False):
            with self.subTest(upload=upload):
                data = login.read_push_file(self.push_json)
                data["projects"][str(nested)] = {"upload": upload}
                self.push_json.write_text(json.dumps(data), encoding="utf-8")
                self.assertEqual(self.reviewed(), {first: {"first": str(self.a)}})
        (self.b / ".agent-strace.json").unlink()
        with self.assertRaisesRegex(push.PushError, "missing or unsafe project directory"):
            self.reviewed()

    def test_check_both_store_and_project_config_even_with_explicit_endpoint(self):
        a = self.record(self.a, "first")
        nested = self.b / "nested"
        nested.mkdir(parents=True)
        self.record(self.b, "second", project=nested)
        self.discover()
        for directory in (self.b, nested):
            config = directory / ".agent-strace.json"
            with self.subTest(directory=directory):
                config.write_text('{"push":{"enabled":false}}', encoding="utf-8")
                self.assertEqual(self.reviewed(), {a: {"first": str(self.a)}})
                for invalid in ('{"push":{"endpoint":"https://other.example.com"}}', '{'):
                    config.write_text(invalid, encoding="utf-8")
                    with self.assertRaises(push.PushError):
                        self.reviewed()
                config.unlink()
