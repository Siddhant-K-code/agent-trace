"""Tests for the hook settings recorded at session start and compared by health (#823)."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace import hooks
from agent_trace.health import cmd_health
from agent_trace.hook_config import HookConfigReport, hook_config, hook_config_report
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.opencode_setup import GENERATED_MARKER
from agent_trace.store import TraceStore

CONFIG_ENV = (
    "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GEMINI_CLI_HOME", "COPILOT_HOME",
    "OPENCODE_CONFIG_DIR", "XDG_CONFIG_HOME",
)


def settings(command: str = "agent-strace hook pre-tool", **extra) -> str:
    entry = {"hooks": [{"type": "command", "command": command}]}
    return json.dumps({"hooks": {"PreToolUse": [entry]}, **extra})


class HookConfigCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.home, self.repo = base / "home", base / "repo"
        self.home.mkdir()
        (self.repo / ".git").mkdir(parents=True)
        self.store_dir = base / "traces"
        env = {key: value for key, value in os.environ.items() if key not in CONFIG_ENV}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home), AGENT_TRACE_DIR=str(self.store_dir))
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def project(self, text: str, name: str = ".claude/settings.json") -> None:
        self.write(self.repo / name, text)

    def entries(self, provider: str = "claude", cwd: Path | None = None) -> dict[str, bool]:
        return {
            item["path"]: item["agent_strace"]
            for item in hook_config(provider, str(cwd or self.repo))
        }


class TestRecordedFiles(HookConfigCase):
    def test_project_and_user_files_of_each_provider(self):
        for provider, project, user in (
            ("claude", ".claude/settings.json", ".claude/settings.json"),
            ("claude", ".claude/settings.local.json", ".claude/settings.json"),
            ("codex", ".codex/hooks.json", ".codex/hooks.json"),
            ("gemini", ".gemini/settings.json", ".gemini/extensions/agent-strace/hooks/hooks.json"),
            ("cursor", ".cursor/hooks.json", ".cursor/hooks.json"),
            ("copilot", ".github/hooks/agent-strace.json", ".copilot/hooks/agent-strace.json"),
        ):
            with self.subTest(provider=provider, project=project):
                self.project(settings(), project)
                self.write(self.home / user, settings("other-tool"))
                self.assertEqual(
                    self.entries(provider), {project: True, f"~/{user}": False},
                )
                (self.repo / project).unlink()
                (self.home / user).unlink()

    def test_opencode_plugin(self):
        self.project(f"// {GENERATED_MARKER}\n", ".opencode/plugins/agent-strace.js")
        self.project("export const Other = {}\n", ".opencode/plugins/other.js")
        self.assertEqual(self.entries("opencode"), {".opencode/plugins/agent-strace.js": True})

    def test_amp_plugin_files_are_not_called_unchanged(self):
        hooks.handle_session_start({"session_id": "T-1", "cwd": str(self.repo), "source": "resume"}, provider="amp")
        (start,) = TraceStore(self.store_dir).load_events("T-1")
        self.assertNotIn("hook_config", start.data)

    def test_claude_plugin_counts_as_an_entry(self):
        self.project(json.dumps({"enabledPlugins": {"agent-strace@market": True, "x@y": True}}))
        self.assertEqual(self.entries(), {".claude/settings.json": True})

    def test_files_without_hook_settings_are_not_listed(self):
        for text in ("{}", '{"permissions": {"allow": ["Bash(ls)"]}}', '{"hooks": {}}', "[]", "{", ""):
            with self.subTest(text=text):
                self.project(text)
                self.assertEqual(self.entries(), {})

    def test_subdirectory_lists_the_files_up_to_the_repository_root(self):
        self.project(settings())
        self.project(settings("other-tool"), "pkg/.claude/settings.json")
        self.write(self.repo.parent / ".claude" / "settings.json", settings())
        self.assertEqual(
            self.entries(cwd=self.repo / "pkg"),
            {".claude/settings.json": True, "pkg/.claude/settings.json": False},
        )

    def test_home_directory_lists_its_file_once(self):
        self.write(self.home / ".claude" / "settings.json", settings())
        self.assertEqual(self.entries(cwd=self.home), {"~/.claude/settings.json": True})

    def test_user_folder_outside_home_is_not_named(self):
        folder = self.repo.parent / "elsewhere"
        self.write(folder / "settings.json", settings())
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(folder)}):
            self.assertEqual(self.entries(), {"user config: settings.json": True})

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_a_fifo_does_not_block_the_start(self):
        for provider, name in (("claude", ".claude/settings.json"), ("opencode", ".opencode/plugins/a.js")):
            with self.subTest(provider=provider):
                path = self.repo / name
                path.parent.mkdir(parents=True)
                os.mkfifo(path)
                found = []
                reader = threading.Thread(
                    target=lambda: found.append(self.entries(provider)), daemon=True,
                )
                reader.start()
                reader.join(timeout=10)
                self.assertEqual(found, [{}])

    def test_a_file_of_an_unusual_size_is_not_read(self):
        self.project(settings(padding="x" * 1024 * 1024))
        self.assertEqual(self.entries(), {})
        self.project(settings(padding="x" * 1024))
        self.assertEqual(self.entries(), {".claude/settings.json": True})

    def test_unknown_provider(self):
        self.project(settings())
        self.assertEqual(hook_config("other", str(self.repo)), [])


class TestDigest(HookConfigCase):
    def digest(self) -> str:
        (item,) = hook_config("claude", str(self.repo))
        return item["digest"]

    def test_only_hook_settings_change_the_digest(self):
        self.project(settings())
        before = self.digest()
        self.project(settings(permissions={"allow": ["Bash(ls)"]}, model="opus"))
        self.assertEqual(self.digest(), before)
        for text in (
            settings("agent-strace hook --metadata-only pre-tool"),
            settings(disableAllHooks=True),
            settings(hooksConfig={"enabled": False}),
            settings(enabledPlugins={"agent-strace@market": True}),
        ):
            with self.subTest(text=text):
                self.project(text)
                self.assertNotEqual(self.digest(), before)


class TestSessionStart(HookConfigCase):
    def start(self, session_id: str, source: str = "startup", provider: str = "claude", **extra) -> TraceEvent:
        payload = {"session_id": session_id, "source": source, "cwd": str(self.repo), **extra}
        with contextlib.redirect_stderr(io.StringIO()):
            hooks.handle_session_start(payload, provider=provider)
        return TraceStore(self.store_dir).load_events(session_id)[-1]

    def health(self, session_id: str, fmt: str = "text") -> str:
        args = argparse.Namespace(trace_dir=str(self.store_dir), session_id=session_id, format=fmt)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cmd_health(args)
        return out.getvalue()

    def report(self, session_id: str) -> dict | None:
        return json.loads(self.health(session_id, "json")).get("hook_config")

    def test_recorded_with_redaction_and_in_metadata_only_mode(self):
        self.project(settings())
        expected = hook_config("claude", str(self.repo))
        self.assertTrue(expected)
        self.assertEqual(self.start("session-a").data["hook_config"], expected)
        token = hooks._HOOK_METADATA_ONLY.set(True)
        try:
            event = self.start("session-b")
        finally:
            hooks._HOOK_METADATA_ONLY.reset(token)
        self.assertEqual(event.data["cwd"], hooks.OMITTED)
        self.assertEqual(event.data["hook_config"], expected)

    def test_a_failure_keeps_the_session_start(self):
        with patch("agent_trace.hook_config.hook_config", side_effect=RecursionError("deep")):
            event = self.start("session-a")
        self.assertEqual(event.event_type, EventType.SESSION_START)
        self.assertNotIn("hook_config", event.data)
        self.assertIsNone(self.report("session-a"))
        self.assertNotIn("Hooks:", self.health("session-a"))

    def test_a_metadata_only_copy_says_it_did_not_compare(self):
        omitted = "[OMITTED]"
        store = TraceStore(self.store_dir)
        for session_id, started in (("session-a", 1.0), ("session-b", 2.0)):
            store.create_session(SessionMeta(
                session_id=session_id, started_at=started, attribution={"working_dir": omitted},
            ))
            store.append_event(session_id, TraceEvent(
                event_type=EventType.SESSION_START, session_id=session_id, timestamp=started,
                data={"hook_config": [{"path": omitted, "digest": omitted, "agent_strace": True}]},
            ))
        self.assertEqual(
            self.report("session-b"), {"compared_with": None, "changes": [], "omitted": True},
        )
        self.assertIn(
            "Hooks:     not compared: this copy omits the hook file paths, digests or directory\n",
            self.health("session-b"),
        )

    def test_first_session_then_unchanged(self):
        self.project(settings())
        self.start("session-a")
        self.assertEqual(self.report("session-a"), {"compared_with": None, "changes": []})
        self.assertIn("Hooks:     no earlier session to compare with\n", self.health("session-a"))
        self.project(settings(permissions={"allow": ["Bash(ls)"]}))
        self.start("session-b")
        self.assertEqual(self.report("session-b"), {"compared_with": "session-a", "changes": []})
        self.assertIn("Hooks:     unchanged since session session-a\n", self.health("session-b"))

    def test_each_kind_of_change(self):
        self.project(settings())
        self.project(settings("other-tool"), ".claude/settings.local.json")
        self.start("session-a")
        self.project(settings(disableAllHooks=True))
        (self.repo / ".claude" / "settings.local.json").unlink()
        self.write(self.home / ".claude" / "settings.json", settings())
        self.start("session-b")
        self.assertEqual(self.report("session-b"), {
            "compared_with": "session-a",
            "changes": [
                {"path": ".claude/settings.json", "change": "changed"},
                {"path": ".claude/settings.local.json", "change": "removed"},
                {"path": "~/.claude/settings.json", "change": "added"},
            ],
        })
        self.assertIn(
            "Hooks:     changed since session session-a\n"
            "  - .claude/settings.json: the hook settings changed\n"
            "  - .claude/settings.local.json: hook settings removed\n"
            "  - ~/.claude/settings.json: hook settings added\n",
            self.health("session-b"),
        )

    def test_entry_gone(self):
        gone = [{"path": ".claude/settings.json", "change": "agent_strace_entry_removed"}]
        for number, text in enumerate((settings("other-tool"), "{}", "{ not json")):
            with self.subTest(text=text):
                self.project(settings())
                self.start(f"before-{number}")
                self.project(text)
                self.start(f"after-{number}")
                self.assertEqual(self.report(f"after-{number}")["changes"], gone)
        self.assertIn(".claude/settings.json: the agent-strace entry is gone\n", self.health("after-0"))

    def test_status_and_exit_code_stay_the_same(self):
        self.project(settings())
        self.start("session-a")
        self.start("session-b")
        before = json.loads(self.health("session-b", "json"))
        self.project("{}")
        self.start("session-c")
        after = json.loads(self.health("session-c", "json"))
        self.assertTrue(after["hook_config"]["changes"])
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(
            [reason["code"] for reason in after["reasons"]],
            [reason["code"] for reason in before["reasons"]],
        )

    def test_resumed_session_compares_its_own_starts(self):
        self.project(settings())
        self.start("session-a")
        self.project(settings(disableAllHooks=True))
        self.start("session-a", source="resume")
        self.assertEqual(self.report("session-a"), {
            "compared_with": None,
            "changes": [{"path": ".claude/settings.json", "change": "changed"}],
        })
        self.assertIn("Hooks:     changed during this session\n", self.health("session-a"))

    def test_other_directory_and_agent_are_not_compared(self):
        self.project(settings())
        self.project(settings(), ".codex/hooks.json")
        other = self.repo / "pkg"
        other.mkdir()
        self.start("session-a", cwd=str(other))
        self.start("session-b", provider="codex")
        self.start("session-c")
        self.assertIsNone(self.report("session-c")["compared_with"])

    def test_another_tenant_is_not_compared(self):
        self.project(settings())
        with patch.dict(os.environ, {"AGENT_STRACE_TENANT_ID": "other"}):
            self.start("session-a")
        with patch.dict(os.environ, {"AGENT_STRACE_TENANT_ID": "acme"}):
            self.start("session-b")
            self.assertIsNone(self.report("session-b")["compared_with"])
            self.start("session-c")
            self.assertEqual(self.report("session-c")["compared_with"], "session-b")

    def test_session_without_the_field_is_passed_over(self):
        self.project(settings())
        self.start("session-a")
        with patch("agent_trace.hook_config.hook_config", side_effect=OSError("denied")):
            self.start("session-b")
        self.start("session-c")
        self.assertEqual(self.report("session-c")["compared_with"], "session-a")


class TestStoredValues(unittest.TestCase):
    def report(self, value):
        meta = SessionMeta(session_id="session-a", attribution={"working_dir": "/w"})
        event = TraceEvent(
            event_type=EventType.SESSION_START, session_id="session-a", data={"hook_config": value},
        )
        with tempfile.TemporaryDirectory() as directory:
            return hook_config_report(TraceStore(directory), meta, [event])

    def test_malformed_values_are_not_recorded_settings(self):
        good = {"path": "a", "digest": "b", "agent_strace": True}
        self.assertIsNotNone(self.report([good]))
        for value in (None, "text", {"path": "a"}, ["a"], [{**good, "path": 1}],
                      [{**good, "digest": None}], [{**good, "agent_strace": "yes"}]):
            with self.subTest(value=value):
                self.assertIsNone(self.report(value))

    def compared_with(self, *timestamps):
        """Store a session for each start time; return what the last one is compared with."""
        files = [{"path": "a", "digest": "b", "agent_strace": True}]
        with tempfile.TemporaryDirectory() as directory:
            store = TraceStore(directory)
            for number, timestamp in enumerate(timestamps, 1):
                meta = SessionMeta(
                    session_id=f"session-{number}", started_at=number, attribution={"working_dir": "/w"},
                )
                store.create_session(meta)
                store.append_event(meta.session_id, TraceEvent(
                    event_type=EventType.SESSION_START, session_id=meta.session_id,
                    timestamp=number, data={"hook_config": files},
                ))
                path = Path(directory) / meta.session_id / "events.ndjson"
                event = json.loads(path.read_text(encoding="utf-8"))
                event["timestamp"] = timestamp
                path.write_text(json.dumps(event) + "\n", encoding="utf-8")
            report = hook_config_report(store, meta, store.load_events(meta.session_id))
        return report.compared_with

    def test_a_start_without_a_usable_time_is_not_compared(self):
        self.assertEqual(self.compared_with(1.0, 2.0, 3.0), "session-2")
        for bad in ("abc", None):
            with self.subTest(timestamp=bad):
                self.assertEqual(self.compared_with(1.0, bad, 3.0), "session-1")
                self.assertIsNone(self.compared_with(1.0, 2.0, bad))

    def test_omitted_values_are_not_compared(self):
        """A metadata-only collector keeps only placeholders: nothing to compare."""
        omitted = "[OMITTED]"

        def start(store, session_id, started, files, working_dir=omitted):
            meta = SessionMeta(
                session_id=session_id, started_at=started,
                attribution={"working_dir": working_dir},
            )
            store.create_session(meta)
            store.append_event(session_id, TraceEvent(
                event_type=EventType.SESSION_START, session_id=session_id,
                timestamp=started, data={"hook_config": files},
            ))
            return meta

        usable = [{"path": "a", "digest": "b", "agent_strace": True}]
        good = usable[0]
        withheld = (
            [{**good, "path": omitted}],
            [{**good, "digest": omitted}],
            [good, {**good, "path": omitted, "digest": omitted}],
        )
        for placeholders in withheld:
            with self.subTest(placeholders=placeholders), tempfile.TemporaryDirectory() as directory:
                store = TraceStore(directory)
                # The directory is usable: only the omitted file values withhold the comparison.
                start(store, "session-a", 1.0, placeholders, "/work")
                meta = start(store, "session-b", 2.0, placeholders, "/work")
                report = hook_config_report(store, meta, store.load_events("session-b"))
                self.assertEqual(report, HookConfigReport(None, (), omitted=True))
                self.assertEqual(
                    report.to_dict(), {"compared_with": None, "changes": [], "omitted": True},
                )
        with tempfile.TemporaryDirectory() as directory:
            store = TraceStore(directory)
            start(store, "session-a", 1.0, usable)
            # A usable start whose directory is omitted has no baseline either.
            meta = start(store, "session-c", 3.0, usable)
            report = hook_config_report(store, meta, store.load_events("session-c"))
            self.assertEqual(report, HookConfigReport(None, (), omitted=True))

    def test_an_omitted_directory_is_not_a_baseline(self):
        """Two usable sessions in a directory that is only a placeholder do not compare."""
        omitted = "[OMITTED]"
        usable = [{"path": "a", "digest": "b", "agent_strace": True}]
        with tempfile.TemporaryDirectory() as directory:
            store = TraceStore(directory)
            metas = []
            for session_id, started in (("session-a", 1.0), ("session-b", 2.0)):
                meta = SessionMeta(
                    session_id=session_id, started_at=started,
                    attribution={"working_dir": omitted},
                )
                store.create_session(meta)
                store.append_event(session_id, TraceEvent(
                    event_type=EventType.SESSION_START, session_id=session_id,
                    timestamp=started, data={"hook_config": usable},
                ))
                metas.append(meta)
            report = hook_config_report(store, metas[1], store.load_events("session-b"))
            self.assertIsNone(report.compared_with)
            self.assertEqual(report.changes, ())


if __name__ == "__main__":
    unittest.main()
