"""Saved Codex approvals are advisory. Never run a hook or a provider here."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover
    from tests import _no_telemetry  # noqa: F401

from agent_trace import __version__, setup_verify
from agent_trace.cli import _codex_hooks_config, cmd_setup
from agent_trace.codex_hook_trust import saved_hook_status


# Codex 0.179.0 hooks/list currentHash for the repository's default hooks.json
# in an empty CODEX_HOME. These fixtures are independent of the Python code.
_HASHES = {
    "session_start": "68fe3dd8c6ada7c28dc75e8b8436af3d374173e348b442ae3deab99bf7ebb0bd",
    "user_prompt_submit": "afdbc70b6f6da89f2718943d219ab5e4177f20e5b2204a9885e97369ba35c722",
    "pre_tool_use": "c49745052f4dada0d13814371417b8363a5f6d0150790a3c9cdeaecc0129433d",
    "post_tool_use": "f15edb141bf1a5e43e74ba0ffb1a39cd43de3a21b4762c9a3f61c52beced5834",
    "stop": "8e68374ccd1c91aba908d626a560904a10eca85cba32c797d33fb53b189c8f3b",
    "subagent_start": "be538c1662f8d00f33cd051fa5b8aee1111d36c3647fd52d282f92373d7d11bc",
    "subagent_stop": "c9d62a2346a312ec1deaf057c540628401fd8c4f97f3eb591d7643c8cc1666cd",
    "session_end": "328ba16a0c0d42060a2ea6904a70686e819b376de8552724e33815aa0f98aac0",
    "post_model_request": "64a077218c87886ef9ee742720f04599368ebca59b5d3f77c48a39717391ab90",
}


class TestCodexHookTrust(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.path = self.home / "hooks.json"
        self.args = argparse.Namespace(cli="codex", verify=True, redact=False, no_redact=False)
        self.hooks = _codex_hooks_config(self.args)["hooks"]

    def _verify(self, toml, *, expected_status=0, invalid_file=False, **extra):
        config = self.home / "config.toml"
        config.write_text(toml, encoding="utf-8")
        self.path.write_text(json.dumps({"hooks": self.hooks, **extra}), encoding="utf-8")
        before = {p: p.read_bytes() for p in self.home.iterdir()}
        output = io.StringIO()
        probe = subprocess.CompletedProcess([], 0, f"agent-strace {__version__}\n", "")
        with (
            patch.dict(os.environ, {"CODEX_HOME": str(self.home), "CODEX_CONFIG_DIR": ""}),
            patch("agent_trace.setup_verify.shutil.which", return_value="/bin/agent-strace"),
            patch("agent_trace.setup_verify.subprocess", wraps=subprocess) as process,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            run = process.run
            run.return_value = probe
            self.assertEqual(cmd_setup(self.args), expected_status)
        if invalid_file:
            run.assert_not_called()
            self.assertNotIn("Trusted:", output.getvalue())
            self.assertNotIn("Configured:", output.getvalue())
        else:
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["/bin/agent-strace", "--version"])
        self.assertEqual({p: p.read_bytes() for p in self.home.iterdir()}, before)
        self.assertNotIn("sha256:", output.getvalue())
        return output.getvalue()

    def _approvals(self, count=9):
        return "".join(
            f'[hooks.state.{json.dumps(f"{self.path}:{name}:0:0")}]\n'
            f'trusted_hash = "sha256:{value}"\n'
            for name, value in list(_HASHES.items())[:count]
        )

    def test_bad_sibling_prevents_a_false_all_trusted_result(self):
        for field, entry in (
            ("command", {"type": "command", "command": 123}),
            ("timeout", {"type": "command", "command": "unrelated-private-command", "timeout": "5"}),
            ("async", {"type": "command", "command": "unrelated-private-command", "async": None}),
            ("type", {"command": "unrelated-private-command"}),
            ("input", {"type": "mcp_tool", "server": "s", "tool": "t", "input": None}),
            ("input", {"type": "mcp_tool", "server": "s", "tool": "t", "input": {"x": [None]}}),
        ):
            with self.subTest(field=field):
                self.hooks["PreToolUse"][0]["hooks"][1:] = [entry]
                text = self._verify(self._approvals(), expected_status=1, invalid_file=True)
                self.assertIn(f"PreToolUse[0].hooks[1].{field}", text)
                self.assertNotIn("unrelated-private-command", text)

    def test_malformed_user_file_is_diagnosed_before_reporting_trust(self):
        for extra in ({"note": "ignored?"}, {"description": 1}):
            text = self._verify(self._approvals(), expected_status=1, invalid_file=True, **extra)
            self.assertIn("Invalid Codex hooks structure", text)
        self.hooks["PreToolUse"][0]["hooks"][0]["timeout"] = "5"
        text = self._verify(self._approvals(), expected_status=1, invalid_file=True)
        self.assertIn("PreToolUse[0].hooks[0].timeout", text)
        self.hooks["PreCompact"] = [{"matcher": 123}]
        self.hooks["PreToolUse"][0]["hooks"][0].pop("timeout")
        text = self._verify(self._approvals(), expected_status=1, invalid_file=True)
        self.assertIn("PreCompact[0].matcher", text)

    def test_valid_siblings_and_ignored_matcher_preserve_approvals(self):
        self.hooks["PostModelRequest"][0]["matcher"] = "ignored"
        self.hooks["PreToolUse"][0]["hooks"][0]["timeout"] = None
        self.hooks["PreCompact"] = [{"matcher": None, "hooks": [
            {"type": "command", "command": "unrelated-private-command", "timeout": 5},
            {"type": "mcp_tool", "server": "s", "tool": "t", "input": {"foo": True}},
        ]}]
        self.hooks["FutureEvent"] = {"different": "format"}
        text = self._verify(self._approvals(), description="user hooks")
        self.assertNotIn("unrelated-private-command", text)
        if setup_verify._tomllib is not None:
            self.assertIn("Trusted: 9/9", text)

    @unittest.skipIf(setup_verify._tomllib is None, "saved approvals require tomllib")
    def test_summary_displays_only_counts_and_known_event_names(self):
        config = (
            'model = "private-model-value"\n'
            '[hooks.state."unrelated-private-hook"]\n'
            'trusted_hash = "private-approval-value"\n'
        ) + self._approvals(5)
        text = self._verify(config)
        self.assertIn("Trusted: 5/9", text)
        self.assertIn("Needs review: SubagentStart", text)
        for private_value in ("private-model-value", "unrelated-private-hook", "private-approval-value"):
            self.assertNotIn(private_value, text)

    @unittest.skipIf(setup_verify._tomllib is None, "saved approvals require tomllib")
    def test_missing_events_still_fail_even_when_every_installed_hook_is_trusted(self):
        for event in ("SessionEnd", "SubagentStart", "SubagentStop", "PostModelRequest"):
            del self.hooks[event]
        text = self._verify(self._approvals(), expected_status=1)
        self.assertIn("Configured: 5/9", text)
        self.assertIn("Trusted: 5/5", text)
        self.assertIn("PostModelRequest: missing", text)
        self.assertNotIn("Needs review:", text)
        self.assertEqual(text.count("Settings > Hooks"), 1)

    @unittest.skipIf(setup_verify._tomllib is None, "saved approvals require tomllib")
    def test_upgrade_with_only_the_original_five_trusted(self):
        text = self._verify(self._approvals(5))
        self.assertIn("Configured: 9/9", text)
        self.assertIn("Trusted: 5/9", text)
        self.assertIn("Needs review: SubagentStart, SubagentStop, SessionEnd, PostModelRequest\n", text)
        self.assertIn("Settings > Hooks", text)
        self.assertIn("/hooks", text)
        self.assertIn("Live capture: not checked", text)

    @unittest.skipIf(setup_verify._tomllib is None, "saved approvals require tomllib")
    def test_saved_approvals_are_separate_from_runtime_capture(self):
        text = self._verify(self._approvals())
        self.assertIn("Trusted: 9/9", text)
        self.assertNotIn("Needs review", text)
        self.assertNotIn("Capture evidence: observed", text)
        self.assertIn("--verify --live", text)

    @unittest.skipIf(setup_verify._tomllib is None, "saved approvals require tomllib")
    def test_changed_disabled_and_unsupported_are_distinct(self):
        self.hooks["SessionEnd"][0]["hooks"][0]["timeout"] = 1
        self.hooks["PreToolUse"][0]["matcher"] = "*"
        self.hooks["Stop"][0]["hooks"][0]["statusMessage"] = "Working"
        text = self._verify(self._approvals() + "enabled = false\n")
        self.assertIn("Trusted: 5/9", text)
        self.assertIn("Changed since approval: PreToolUse, SessionEnd\n", text)
        self.assertIn("Disabled: PostModelRequest\n", text)
        self.assertIn("Unknown trust: Stop\n", text)

    @unittest.skipIf(setup_verify._tomllib is None, "saved approvals require tomllib")
    def test_preserve_indices_and_source_when_other_commands_are_present(self):
        other = {"type": "command", "command": "some-other-tool"}
        groups = self.hooks["Stop"]
        groups.insert(0, {"hooks": [other]})
        groups[1]["hooks"].insert(0, other)
        config = self._approvals()
        self.assertIn("Needs review: Stop\n", self._verify(config))
        moved = config.replace(":stop:0:0", ":stop:1:1")
        self.assertIn("Trusted: 9/9", self._verify(moved))
        self.assertIn("Trusted: 0/9", self._verify(moved.replace("hooks.json", "other.json")))

    def test_fallback_reader_never_infers_approval(self):
        with patch.object(setup_verify, "_tomllib", None):
            self.assertIn("Trusted: unknown", self._verify(self._approvals()))

    def test_malformed_state_is_not_an_approval(self):
        for content in ("[hooks]\nstate = false\n", "hooks = 42\n"):
            with self.subTest(content=content):
                self.assertIn("Trusted: unknown", self._verify(content))

    def test_normalized_command_and_unknown_fields(self):
        group = self.hooks["PreToolUse"][0]
        handler = group["hooks"][0]
        key = f"{self.path}:pre_tool_use:0:0"
        entry = {"trusted_hash": "sha256:" + _HASHES["pre_tool_use"]}

        def status(command, saved=entry):
            return saved_hook_status({key: saved}, self.path, "PreToolUse", 0, 0, group, command)

        self.assertEqual(status({**handler, "timeout": 600, "async": False}), "trusted")
        self.assertEqual(status(handler, {**entry, "trusted_content_hash": 123}), "unknown")
        conflict = {key: entry, key + " ": {"enabled": False}}
        self.assertEqual(
            saved_hook_status(conflict, self.path, "PreToolUse", 0, 0, group, handler), "unknown"
        )
        for command in (
            "agent-strace hook --scope user --provider codex pre-tool",
            "AGENT_TRACE_REDACT=1 " + handler["command"],
        ):
            self.assertEqual(status({**handler, "command": command}), "modified")
        for field in ({"timeout": True}, {"timeout": -1}, {"async": 1}, {"onFailure": "block"}):
            self.assertEqual(status({**handler, **field}), "unknown")
        for bad in (False, {"trusted_hash": 3}, {"enabled": 1}, {"trusted_hash": "invalid"}):
            self.assertEqual(status(handler, bad), "unknown")
