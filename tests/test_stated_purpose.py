"""Tests for reading what the agent says a command or a session is for."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_trace.models import EventType, TraceEvent
from agent_trace.stated_purpose import (
    MAX_INTENT_CHARS,
    command_intent,
    describes_test,
    display_text,
    intent_from_argv,
    intent_from_command,
    is_intent_marker,
    raw_description,
    session_goal,
    stated_purpose,
)


def _call(tool: str = "Bash", **arguments) -> TraceEvent:
    return TraceEvent(EventType.TOOL_CALL, 1.0, session_id="s",
                      data={"tool_name": tool, "arguments": arguments})


class TestIntentMarker(unittest.TestCase):
    def test_standalone_echo_states_the_goal(self):
        for command, intent in (
            ('echo "Entire-Session-Intent: Fix the login bug"', "Fix the login bug"),
            ("echo 'Entire-Session-Intent: Fix the   login bug'", "Fix the login bug"),
            ("  echo Entire-Session-Intent: plain words  ", "plain words"),
            ("echo \"Entire-Session-Intent:\tTabs\tand\x07bells\"", "Tabs and bells"),
        ):
            with self.subTest(command=command):
                self.assertEqual(intent_from_command(command), intent)

    def test_anything_more_than_one_plain_echo_is_not_a_marker(self):
        for command in (
            'echo "Entire-Session-Intent: x" && rm -rf build',
            'echo "Entire-Session-Intent: x"; make',
            'echo "Entire-Session-Intent: x" > notes.txt',
            'echo "Entire-Session-Intent: $HOME"',
            'echo "Entire-Session-Intent: `id`"',
            'echo "Entire-Session-Intent: a\\b"',
            "echo Entire-Session-Intent: a\\ b",
            'echo x"Entire-Session-Intent: y"',
            'echo "Entire-Session-Intent: y"z',
            'echo "Entire-Session-Intent: unterminated',
            "echo 'Entire-Session-Intent: unterminated",
            'echo "Entire-Session-Intent:"',
            'echo "Entire-Session-Intent:   "',
            'echo "Session intent: x"',
            'printf "Entire-Session-Intent: x"',
            "echo",
            "",
        ):
            with self.subTest(command=command):
                self.assertEqual(intent_from_command(command), "")

    def test_goal_is_cut_to_entire_cap(self):
        intent = intent_from_command(f'echo "Entire-Session-Intent: {"word " * 100}"')
        self.assertEqual(len(intent), MAX_INTENT_CHARS - 1)
        self.assertFalse(intent.endswith(" "))

    def test_argv_forms(self):
        self.assertEqual(
            intent_from_argv(["/bin/bash", "-lc", 'echo "Entire-Session-Intent: Ship it"']),
            "Ship it",
        )
        self.assertEqual(intent_from_argv(["zsh", "-c", "echo 'Entire-Session-Intent: Z'"]), "Z")
        self.assertEqual(intent_from_argv(["echo", "Entire-Session-Intent:", "two words"]),
                         "two words")
        self.assertEqual(intent_from_argv(["python", "-c", 'echo "Entire-Session-Intent: x"']), "")
        self.assertEqual(intent_from_argv(["bash", "-c", 'echo "Entire-Session-Intent: x"; ls']), "")
        self.assertEqual(intent_from_argv([]), "")

    def test_marker_on_events(self):
        marker = _call(command='echo "Entire-Session-Intent: Fix the bug"')
        self.assertTrue(is_intent_marker(marker))
        self.assertEqual(command_intent(marker), "Fix the bug")
        codex = _call("exec_command", cmd=["bash", "-lc", 'echo "Entire-Session-Intent: Codex"'])
        self.assertEqual(command_intent(codex), "Codex")
        gemini = TraceEvent(EventType.TOOL_CALL, 1.0, session_id="s", data={
            "tool_name": "run_shell_command",
            "tool_input": {"command": 'echo "Entire-Session-Intent: Gemini"'},
        })
        self.assertEqual(command_intent(gemini), "Gemini")
        self.assertFalse(is_intent_marker(_call(command="echo hello")))
        self.assertFalse(is_intent_marker(_call("Read", file_path="echo.txt")))
        result = TraceEvent(EventType.TOOL_RESULT, 1.0, session_id="s",
                            data={"command": 'echo "Entire-Session-Intent: x"'})
        self.assertFalse(is_intent_marker(result))
        self.assertFalse(is_intent_marker(TraceEvent(EventType.TOOL_CALL, 1.0, data=["x"])))


class TestDescription(unittest.TestCase):
    def test_description_of_a_shell_call(self):
        event = _call(command="just test", description="  Run the\n unit  tests ")
        self.assertEqual(raw_description(event), "Run the unit tests")
        self.assertEqual(stated_purpose(event), "Run the unit tests")
        self.assertTrue(describes_test(event))

    def test_only_whole_words_test_tests_spec_or_specs(self):
        for description, expected in (
            ("Run the unit tests", True),
            ("Test the parser", True),
            ("Run SPEC suite", True),
            ("Run the specs", True),
            ("Run test:unit", True),
            ("Build the project", False),
            ("Run the testing harness", False),
            ("Update the specification", False),
            ("Check contest results", False),
        ):
            with self.subTest(description=description):
                self.assertIs(describes_test(_call(command="x", description=description)), expected)

    def test_not_shown_unless_plain_text(self):
        # Matched, so it can soften a finding, but never shown.
        event = _call(command="just test", description="Run the agent's tests")
        self.assertTrue(describes_test(event))
        self.assertEqual(stated_purpose(event), "")
        for description in ("Run tests; rm -rf /", "\x1b[31mRun tests", "#1 tests", ""):
            with self.subTest(description=description):
                self.assertEqual(stated_purpose(_call(command="x", description=description)), "")

    def test_long_text_is_cut(self):
        shown = display_text("Run " + "x" * 200)
        self.assertEqual(len(shown), 100)
        self.assertTrue(shown.endswith("..."))
        self.assertEqual(display_text("a" * 100), "a" * 100)

    def test_only_shell_calls_have_a_purpose(self):
        self.assertEqual(raw_description(_call("Read", file_path="a.py", description="tests")), "")
        self.assertEqual(raw_description(_call(command="ls", description=["tests"])), "")
        self.assertFalse(describes_test(_call("Agent", prompt="x", description="Run tests")))


class TestSessionGoal(unittest.TestCase):
    def test_entire_import_goal_wins_over_marker(self):
        events = [
            TraceEvent(EventType.SESSION_START, 0.0, data={"session_intent": "Imported goal"}),
            _call(command='echo "Entire-Session-Intent: Marker goal"'),
        ]
        self.assertEqual(session_goal(events), "Imported goal")

    def test_latest_marker_is_the_goal(self):
        events = [
            TraceEvent(EventType.SESSION_START, 0.0, data={}),
            _call(command='echo "Entire-Session-Intent: First goal"'),
            _call(command="ls"),
            _call(command='echo "Entire-Session-Intent: Second goal"'),
        ]
        self.assertEqual(session_goal(events), "Second goal")

    def test_no_goal(self):
        self.assertEqual(session_goal([]), "")
        self.assertEqual(session_goal([TraceEvent(EventType.SESSION_START, 0.0, data=[])]), "")
        self.assertEqual(session_goal([TraceEvent(
            EventType.SESSION_START, 0.0, data={"session_intent": "Fix it; then ship"},
        )]), "")


if __name__ == "__main__":
    unittest.main()
