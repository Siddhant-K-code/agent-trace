"""Tests for changes a session made to the files that control its capture."""

import argparse
import contextlib
import io
import tempfile
import unittest
from unittest import mock

from agent_trace.audit import audit_session, cmd_audit, format_audit
from agent_trace.capture_config import capture_config_changes
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.reviewability import (
    LinkedSession, Threshold, build_report, format_text, render_markdown,
)
from agent_trace.sensitive_paths import CAPTURE_CONFIG_PATTERNS, is_sensitive_path
from agent_trace.shell_split import ChangedPath, changed_paths
from agent_trace.store import TraceStore

CWD = "/work/demo"
SETTINGS = ".claude/settings.json"


def _ev(kind: EventType, parent: str = "", **data) -> TraceEvent:
    return TraceEvent(event_type=kind, timestamp=1.0, session_id="s", parent_id=parent, data=data)


def _call(tool: str, **args) -> TraceEvent:
    return _ev(EventType.TOOL_CALL, tool_name=tool, arguments=args)


def _bash(command: str) -> TraceEvent:
    return _call("Bash", command=command)


def _start(cwd: str = CWD) -> TraceEvent:
    return _ev(EventType.SESSION_START, cwd=cwd)


def _found(*events: TraceEvent, cwd: str = CWD) -> list[tuple[str, int]]:
    changes = capture_config_changes([_start(cwd), *events])
    return [(change.path, change.event_index) for change in changes]


class TestChangedPaths(unittest.TestCase):
    def test_forms(self):
        for command, files in {
            "echo x > f": ["f"],
            "echo x >> ~/.a/f": ["~/.a/f"],
            'echo x > "$HOME/.a/f"': ["~/.a/f"],
            "echo x | sudo tee -a ${HOME}/f": ["~/f"],
            "sed -i 's/a/b/' f": ["f"],
            "sed -i '' 's/a/b/' f": ["f"],
            "sed -i.bak s/a/b/ f g": ["f", "g"],
            "sed -Ei -e s/a/b/ -e s/c/d/ f": ["f"],
            "sed 's/a/b/' f --in-place": ["f"],
            "sed --in-place=.bak --expression=s/a/b/ f": ["f"],
            "sed --expression s/a/b/ -i -- f": ["f"],
            "sed -i -f x.sed f": ["f"],
            "cp a f": ["f"],
            "cp a b dir/": ["dir/a", "dir/b"],
            "cp a b dir": ["dir/a", "dir/b"],
            "cp -t dir sub/a": ["dir/a"],
            "cp --target-directory=dir a": ["dir/a"],
            "cp ../a .": ["a"],
            "mv -f -- a f": ["f", "a"],
            "jq . f > t && mv t f": ["t", "f", "t"],
            "rm -f f g": ["f", "g"],
            "cd sub && rm f": ["sub/f"],
        }.items():
            with self.subTest(command=command):
                self.assertEqual([change.path for change in changed_paths(command)], files)

    def test_removed_paths_and_targets_that_may_be_folders(self):
        for command, changes in {
            "rm -rf d/": [ChangedPath("d", removed=True)],
            "cp sub/a f": [ChangedPath("f", inside="f/a")],
            "cp -r sub/ ~/f": [ChangedPath("~/f", inside="~/f/sub")],
            "mv a dir/": [ChangedPath("dir/a"), ChangedPath("a", removed=True)],
            "mv a $X": [ChangedPath("a", removed=True)],
            "cd s && mv ../a f": [ChangedPath("s/f", inside="s/f/a"), ChangedPath("a", removed=True)],
            "cp $X f": [ChangedPath("f")],
        }.items():
            with self.subTest(command=command):
                self.assertEqual(changed_paths(command), changes)

    def test_other_commands_change_nothing(self):
        for command in (
            "cat f", "cat ~/f", "sed s/a/b/ f", "sed -n -e p f", "sed -i", "sed -i s/a/b/", "grep -i a f",
            "cp a", "mv", "rm", "rm $X", "rm ~/$X", "echo x > ~", "cd $X && rm f", "echo 'rm f'",
            "cat > /dev/null <<'EOF'\nrm f\nEOF",
        ):
            with self.subTest(command=command):
                self.assertEqual(changed_paths(command), [])


class TestCaptureConfigChanges(unittest.TestCase):
    def test_every_file_is_also_sensitive(self):
        for pattern in CAPTURE_CONFIG_PATTERNS:
            path = pattern.replace("*", "x")
            with self.subTest(path=path):
                self.assertTrue(is_sensitive_path(path))
                self.assertEqual(_found(_call("Write", file_path=f"{CWD}/{path}")), [(path, 1)])

    def test_edit_tools_and_file_events(self):
        patch = "*** Begin Patch\n*** Update File: .codex/hooks.json\n@@\n-a\n+b\n*** End Patch"
        for event, path in (
            (_call("Edit", file_path=f"{CWD}/{SETTINGS}"), SETTINGS),
            (_call("Write", file_path="/Users/ann/.claude/settings.json"), "/Users/ann/.claude/settings.json"),
            (_call("apply_patch", command=patch), ".codex/hooks.json"),
            (_ev(EventType.FILE_WRITE, path=".agent-strace.yaml"), ".agent-strace.yaml"),
        ):
            with self.subTest(path=path):
                self.assertEqual(_found(event), [(path, 1)])

    def test_shell_commands(self):
        for command, path in {
            f"echo '{{}}' > {SETTINGS}": SETTINGS,
            f"sed -i '' '/hooks/d' {CWD}/{SETTINGS}": SETTINGS,
            f"jq 'del(.hooks)' {SETTINGS} > t && mv t {SETTINGS}": SETTINGS,
            f"mv {SETTINGS} {SETTINGS}.off": SETTINGS,
            "cd .claude && rm settings.local.json": ".claude/settings.local.json",
            "echo '{}' | tee ~/.codex/hooks.json": "~/.codex/hooks.json",
            "cp /tmp/hooks.json .cursor/": ".cursor/hooks.json",
            "cp /tmp/hooks.json .cursor": ".cursor/hooks.json",
            "mv /tmp/settings.json ~/.claude": "~/.claude/settings.json",
        }.items():
            with self.subTest(command=command):
                self.assertEqual(_found(_bash(command)), [(path, 1)])
        listed = _call("exec_command", cmd=["bash", "-lc", f"rm {SETTINGS}"])
        self.assertEqual(_found(listed), [(SETTINGS, 1)])

    def test_padding_does_not_hide_a_change(self):
        # 33,000 short words, then one long one: neither hides the removal.
        for padding in (": " + "pad " * 33_000, "echo '" + "x" * 200_000 + "'"):
            with self.subTest(padding=padding[:12]):
                self.assertEqual(_found(_bash(f"{padding}; rm {SETTINGS}")), [(SETTINGS, 1)])

    def test_a_folder_that_is_removed_or_moved(self):
        for command, path in {
            "rm -rf .claude": ".claude",
            "rm -rf ~/.claude": "~/.claude",
            f"rm -r {CWD}/.codex/": ".codex",
            "mv .claude .claude.off": ".claude",
            "mv .github/hooks /tmp/": ".github/hooks",
            "cd ~ && mv $HOME/.cursor /tmp/x": "~/.cursor",
            "rm -rf .opencode/plugins": ".opencode/plugins",
            "rm -rf ~/.gemini/extensions/agent-strace": "~/.gemini/extensions/agent-strace",
            "mv ~/.gemini/extensions/agent-strace /tmp/": "~/.gemini/extensions/agent-strace",
            "rm -rf .gemini/extensions/agent-strace/hooks": ".gemini/extensions/agent-strace/hooks",
            "rm -rf .gemini/extensions": ".gemini/extensions",
        }.items():
            with self.subTest(command=command):
                self.assertEqual(_found(_bash(command)), [(path, 1)])

    def test_other_changes_in_a_config_folder(self):
        for command in (
            "cp -r .claude /tmp/backup", "cp notes.md .claude", "cp -r skills .claude/",
            "rm -rf .claude/skills", "rm .cursor/rules/a.mdc", "rm -rf .gemini/extensions/a/docs",
            "rm -rf .gemini/extensions/a/hooks/lib", "rm -rf extensions/agent-strace",
            "rm -rf .github", "rm -rf ~/.config", "rm -rf .claude.off", "rm -rf claude",
            f"cp {SETTINGS} {SETTINGS}.bak", "cp .agent-strace.yaml .agent-strace.yaml.bak",
        ):
            with self.subTest(command=command):
                self.assertEqual(_found(_bash(command)), [])

    def test_a_session_started_in_the_config_folder(self):
        for event in (_bash("rm settings.json"), _call("Write", file_path=f"{CWD}/.claude/settings.json")):
            self.assertEqual(_found(event, cwd=f"{CWD}/.claude"), [("settings.json", 1)])

    def test_reads_copies_and_other_files_are_not_reported(self):
        self.assertEqual(_found(
            _call("Read", file_path=SETTINGS), _bash(f"cat {SETTINGS} | jq ."),
            _bash(f"cp {SETTINGS} /tmp/backup.json"), _bash(f"sed -n 1,5p {SETTINGS}"),
            _bash(f"git add {SETTINGS} > log.txt"), _call("Write", file_path="settings.json"),
            _call("Write", file_path="secrets.json"), _call("Write", file_path=".agent-strace-fixtures/a.json"),
        ), [])

    def test_a_failed_edit_and_a_repeated_event(self):
        write = _call("Write", file_path=SETTINGS)
        failed = _ev(EventType.ERROR, parent=write.event_id, tool_name="Write", error="denied")
        self.assertEqual(_found(write, failed), [])
        same = _ev(EventType.FILE_WRITE, parent=write.event_id, path=SETTINGS)
        self.assertEqual(_found(write, same, _bash(f"rm {SETTINGS}")), [(SETTINGS, 1), (SETTINGS, 3)])

    def test_an_event_that_cannot_be_read_is_skipped(self):
        bad = _ev(EventType.TOOL_RESULT)
        bad.data = "text"
        self.assertEqual(_found(bad, _bash(f"rm {SETTINGS}")), [(SETTINGS, 2)])


class TestReports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TraceStore(tmp.name)

    def _save(self, *events: TraceEvent) -> None:
        self.store.create_session(SessionMeta(session_id="s", started_at=0.0))
        for event in (_start(), *events):
            self.store.append_event("s", event)

    def test_audit_lists_the_change_and_keeps_the_exit_code(self):
        change = _bash("rm '\x07/.claude/settings.json'")
        self._save(change)
        out = io.StringIO()
        format_audit(audit_session(self.store, "s", policy_path="missing.json"), out)
        self.assertIn("Changed files that control capture (1):\n", out.getvalue())
        self.assertIn(f"/{SETTINGS}  (event #2 {change.event_id})\n", out.getvalue())
        self.assertNotIn("No violations found", out.getvalue())
        self.assertNotIn("\x07", out.getvalue())
        # No --policy: a missing default policy file means no policy.
        args = argparse.Namespace(session_id="s", trace_dir=self.store.base_dir, policy=None)
        # format_audit writes to the stdout it was defined with.
        with mock.patch("agent_trace.audit.format_audit"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cmd_audit(args), 0)

    def _review(self):
        return build_report(self.store, [LinkedSession("s", "branch")], Threshold(), branch="b")

    def test_review_lists_the_file_without_changing_the_grade(self):
        self._save(_bash("echo ok"))
        before = next(f for f in self._review().findings if f.name == "evidence")
        self.assertNotIn("capture_config_changed", before.facts)

        change = _bash("echo secret-content > /Users/ann/.claude/settings.json")
        self.store.append_event("s", change)
        self.store.append_event("s", _bash("rm /Users/ann/.claude/settings.json"))
        report = self._review()
        after = next(f for f in report.findings if f.name == "evidence")
        self.assertEqual((after.status, after.confidence), (before.status, before.confidence))
        self.assertEqual(len(after.facts["capture_config_changed"]), 2)
        self.assertEqual(after.facts["capture_config_changed"][0], {
            "path": "…/.claude/settings.json", "session_id": "s", "event_id": change.event_id,
        })
        out = io.StringIO()
        format_text(report, out)
        self.assertIn("  Changed files that control capture: …/.claude/settings.json\n", out.getvalue())
        markdown = render_markdown(report)
        self.assertIn("Changed files that control capture: `…/.claude/settings.json` |", markdown)
        shown = out.getvalue() + markdown + str(after.to_dict())
        self.assertNotIn("secret-content", shown)
        self.assertNotIn("ann", str(after.facts["capture_config_changed"]))


if __name__ == "__main__":
    unittest.main()
