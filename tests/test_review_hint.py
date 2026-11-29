"""The one-line pointer from replay and explain to ``agent-strace review``.

It shows only on a terminal, only for a session that ran on a git branch or
commit, and names the store when it is not the default one.
"""

from __future__ import annotations

import argparse
import io
import os
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_trace import cli, explain, subagent
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.review_hint import (
    REVIEW_HINT,
    maybe_print_review_hint,
    review_command,
    session_has_git_context,
)
from agent_trace.review_surface import build_session_review
from agent_trace.store import TraceStore

GIT = {"git_repo": "git@github.com:o/r.git", "git_branch": "feature/x", "git_commit": "abc123"}


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def without_trace_dir_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key != "AGENT_TRACE_DIR"}


class GitContextTests(unittest.TestCase):
    def test_a_branch_or_a_commit_is_git_context(self):
        for attribution in (
            GIT,
            {"git_branch": "main"},
            {"git_commit": "abc123"},
            {"git_branch": "HEAD", "git_commit": "abc123"},
        ):
            with self.subTest(attribution=attribution):
                self.assertTrue(session_has_git_context(attribution))

    def test_no_branch_or_commit_is_not(self):
        for attribution in (
            {}, None, "main", ["git_branch", "main"], {"git_repo": "r"},
            {"git_branch": "HEAD"}, {"git_branch": "  ", "git_commit": ""},
            {"git_branch": 7, "git_commit": ["abc"]},
        ):
            with self.subTest(attribution=attribution):
                self.assertFalse(session_has_git_context(attribution))


class ReviewCommandTests(unittest.TestCase):
    def test_the_default_store_is_not_named(self):
        with patch.dict(os.environ, without_trace_dir_env(), clear=True):
            self.assertEqual(review_command("s1"), "agent-strace review s1")
            self.assertEqual(review_command("s1", ".agent-traces"), "agent-strace review s1")
        with patch.dict(os.environ, {"AGENT_TRACE_DIR": "/srv/traces"}):
            self.assertEqual(review_command("s1", "/srv/traces"), "agent-strace review s1")

    def test_another_store_is_named_and_arguments_are_quoted(self):
        with patch.dict(os.environ, without_trace_dir_env(), clear=True):
            self.assertEqual(
                review_command("old id", "/tmp/my traces"),
                "agent-strace --trace-dir '/tmp/my traces' review 'old id'",
            )


class HintCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="review-hint-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.store = TraceStore(self.root)
        self.make_session("gitty-session", GIT)
        self.make_session("plain-session", {})
        self.expected = (
            f"{REVIEW_HINT} agent-strace --trace-dir {shlex.quote(self.root)} "
            "review gitty-session\n"
        )

    def make_session(self, session_id: str, attribution: dict) -> None:
        self.store.create_session(SessionMeta(
            session_id=session_id, started_at=1.0, ended_at=3.0, attribution=attribution,
        ))
        for event in (
            TraceEvent(EventType.SESSION_START, 1.0, session_id, data={}),
            TraceEvent(EventType.TOOL_CALL, 2.0, session_id,
                       data={"tool_name": "Bash", "arguments": {"command": "ls"}}),
            TraceEvent(EventType.SESSION_END, 3.0, session_id, data={}),
        ):
            self.store.append_event(session_id, event)


class PrintHintTests(HintCase):
    def hint(self, session_id: str, stdout=None, stderr=None) -> tuple[bool, str]:
        stderr = stderr if stderr is not None else Terminal()
        shown = maybe_print_review_hint(
            self.store, session_id, self.root,
            output_stream=stderr, stdout=stdout if stdout is not None else Terminal(),
        )
        return shown, stderr.getvalue()

    def test_prints_one_line_on_terminals(self):
        self.assertEqual(self.hint("gitty-session"), (True, self.expected))

    def test_silent_when_either_stream_is_not_a_terminal(self):
        self.assertEqual(self.hint("gitty-session", stdout=io.StringIO()), (False, ""))
        self.assertEqual(self.hint("gitty-session", stderr=io.StringIO()), (False, ""))

    def test_silent_without_git_context(self):
        self.assertEqual(self.hint("plain-session"), (False, ""))

    def test_never_raises_for_an_unreadable_session(self):
        self.assertEqual(self.hint("missing-session"), (False, ""))
        Path(self.root, "gitty-session", "meta.json").write_text("[", encoding="utf-8")
        self.assertEqual(self.hint("gitty-session"), (False, ""))


class CommandTests(HintCase):
    """replay and explain end with the hint; --diff names two sessions and does not."""

    def run_command(self, handler, **kwargs) -> str:
        args = argparse.Namespace(
            trace_dir=self.root, filter=None, format="terminal", diff="", output="",
            speed=1.0, live=False, limit=None, expand_subagents=False, tree=False,
        )
        for key, value in kwargs.items():
            setattr(args, key, value)
        # The formatters write to the sys.stdout bound at import.
        with patch.object(cli, "replay_session"), \
             patch.object(explain, "format_explain"), \
             patch.object(subagent, "format_tree"), \
             patch.object(subagent, "format_tree_summary"), \
             patch("agent_trace.replay.replay_to_html_diff"), \
             patch("sys.stdout", new_callable=Terminal), \
             patch("sys.stderr", new_callable=Terminal) as err:
            self.assertEqual(handler(args), 0)
        return err.getvalue()

    def test_replay_and_explain_end_with_the_hint(self):
        html = os.path.join(self.root, "out.html")
        for name, handler, kwargs in (
            ("replay", cli.cmd_replay, {}),
            ("replay --format html", cli.cmd_replay, {"format": "html", "output": html}),
            ("replay --tree", cli.cmd_replay, {"tree": True}),
            ("replay --expand-subagents", cli.cmd_replay, {"expand_subagents": True}),
            ("explain", explain.cmd_explain, {}),
        ):
            with self.subTest(name):
                self.assertEqual(
                    self.run_command(handler, session_id="gitty", **kwargs), self.expected
                )
                self.assertEqual(self.run_command(handler, session_id="plain", **kwargs), "")

    def test_replay_diff_has_no_hint(self):
        self.assertEqual(
            self.run_command(cli.cmd_replay, session_id="gitty", diff="plain",
                             output=os.path.join(self.root, "diff.html")),
            "",
        )


class DashboardPayloadTests(HintCase):
    def test_review_payload_carries_the_hint_without_the_store_path(self):
        self.assertEqual(
            build_session_review(self.store, "gitty-session")["review_hint"],
            {"text": REVIEW_HINT, "command": "agent-strace review gitty-session"},
        )
        self.assertIsNone(build_session_review(self.store, "plain-session")["review_hint"])


if __name__ == "__main__":
    unittest.main()
