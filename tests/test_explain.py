"""Tests for session explain."""

import io
import tempfile
import unittest

from agent_trace.explain import (
    ExplainResult,
    Phase,
    build_phases,
    explain_session,
    format_explain,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

try:
    import _escapes
except ImportError:
    from tests import _escapes


def _make_event(event_type: EventType, ts: float, session_id: str = "s1", **data) -> TraceEvent:
    return TraceEvent(event_type=event_type, timestamp=ts, session_id=session_id, data=data)



class TestBuildPhases(unittest.TestCase):
    def test_empty_events(self):
        phases = build_phases([], base_ts=0.0)
        self.assertEqual(phases, [])

    def test_single_phase_no_prompt(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0, tool_name="Bash", arguments={"command": "ls"}),
            _make_event(EventType.TOOL_RESULT, 1.0),
        ]
        phases = build_phases(events, base_ts=0.0)
        self.assertEqual(len(phases), 1)
        self.assertEqual(phases[0].index, 1)
        self.assertEqual(phases[0].event_count, 2)

    def test_splits_on_user_prompt(self):
        events = [
            _make_event(EventType.USER_PROMPT, 0.0, prompt="first task"),
            _make_event(EventType.TOOL_CALL, 1.0, tool_name="Bash", arguments={"command": "ls"}),
            _make_event(EventType.USER_PROMPT, 2.0, prompt="second task"),
            _make_event(EventType.TOOL_CALL, 3.0, tool_name="Bash", arguments={"command": "pwd"}),
        ]
        phases = build_phases(events, base_ts=0.0)
        self.assertEqual(len(phases), 2)
        self.assertEqual(phases[0].name, "first task")
        self.assertEqual(phases[1].name, "second task")

    def test_phase_label_from_prompt(self):
        events = [
            _make_event(EventType.USER_PROMPT, 0.0, prompt="fix the auth module"),
        ]
        phases = build_phases(events, base_ts=0.0)
        self.assertEqual(phases[0].name, "fix the auth module")

    def test_phase_label_from_tool_when_no_prompt(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0, tool_name="Bash", arguments={"command": "ls"}),
        ]
        phases = build_phases(events, base_ts=0.0)
        self.assertEqual(phases[0].name, "Bash")

    def test_files_read_collected(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0, tool_name="Read",
                        arguments={"file_path": "src/auth.py"}),
            _make_event(EventType.TOOL_CALL, 1.0, tool_name="Read",
                        arguments={"file_path": "src/utils.py"}),
        ]
        phases = build_phases(events, base_ts=0.0)
        self.assertIn("src/auth.py", phases[0].files_read)
        self.assertIn("src/utils.py", phases[0].files_read)

    def test_files_written_collected(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0, tool_name="Write",
                        arguments={"file_path": "src/auth.py"}),
        ]
        phases = build_phases(events, base_ts=0.0)
        self.assertIn("src/auth.py", phases[0].files_written)

    def test_failed_phase_detected(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0, tool_name="Bash", arguments={"command": "pytest"}),
            _make_event(EventType.ERROR, 1.0, message="exit 1"),
        ]
        phases = build_phases(events, base_ts=0.0)
        self.assertTrue(phases[0].failed)

    def test_retry_detection(self):
        events = [
            _make_event(EventType.TOOL_CALL, 0.0, tool_name="Bash", arguments={"command": "pytest"}),
            _make_event(EventType.ERROR, 1.0, message="fail"),
            _make_event(EventType.TOOL_CALL, 2.0, tool_name="Bash", arguments={"command": "pytest"}),
        ]
        phases = build_phases(events, base_ts=0.0)
        self.assertEqual(phases[0].retry_count, 1)

    def test_phase_offsets(self):
        base = 1000.0
        events = [
            _make_event(EventType.USER_PROMPT, base, prompt="go"),
            _make_event(EventType.TOOL_CALL, base + 5.0, tool_name="Bash", arguments={"command": "ls"}),
        ]
        phases = build_phases(events, base_ts=base)
        self.assertAlmostEqual(phases[0].start_offset, 0.0, places=1)
        self.assertAlmostEqual(phases[0].end_offset, 5.0, places=1)


class TestExplainSession(unittest.TestCase):
    def _build(self, events, session_id="sess1"):
        d = tempfile.mkdtemp()
        store = TraceStore(d)
        meta = SessionMeta(
            session_id=session_id,
            started_at=events[0].timestamp,
            total_duration_ms=(events[-1].timestamp - events[0].timestamp) * 1000,
        )
        store.create_session(meta)
        for e in events:
            store.append_event(session_id, e)
        store.update_meta(meta)
        self._tmpdir = d
        return store

    def test_explain_result_structure(self):
        events = [
            _make_event(EventType.USER_PROMPT, 0.0, session_id="sess1", prompt="do something"),
            _make_event(EventType.TOOL_CALL, 1.0, session_id="sess1",
                        tool_name="Bash", arguments={"command": "ls"}),
            _make_event(EventType.SESSION_END, 5.0, session_id="sess1"),
        ]
        store = self._build(events)
        result = explain_session(store, "sess1")
        self.assertIsInstance(result, ExplainResult)
        self.assertEqual(result.session_id, "sess1")
        self.assertGreater(len(result.phases), 0)

    def test_wasted_seconds_from_failed_phases(self):
        events = [
            _make_event(EventType.USER_PROMPT, 0.0, session_id="sess1", prompt="run tests"),
            _make_event(EventType.TOOL_CALL, 1.0, session_id="sess1",
                        tool_name="Bash", arguments={"command": "pytest"}),
            _make_event(EventType.ERROR, 3.0, session_id="sess1", message="fail"),
            _make_event(EventType.SESSION_END, 4.0, session_id="sess1"),
        ]
        store = self._build(events)
        result = explain_session(store, "sess1")
        failed = [p for p in result.phases if p.failed]
        self.assertTrue(len(failed) > 0)
        self.assertGreater(result.wasted_seconds, 0)


class TestFormatExplain(unittest.TestCase):
    def test_output_contains_session_id(self):
        result = ExplainResult(
            session_id="abc123",
            total_duration=60.0,
            total_events=10,
            phases=[
                Phase(name="Setup", index=1, start_offset=0, end_offset=10,
                      events=[], files_read=["README.md"], commands=["ls"])
            ],
            total_retries=0,
            wasted_seconds=0,
        )
        buf = io.StringIO()
        format_explain(result, out=buf)
        output = buf.getvalue()
        self.assertIn("abc123", output)
        self.assertIn("Phase 1", output)
        self.assertIn("README.md", output)

    def test_output_shows_retry_summary(self):
        result = ExplainResult(
            session_id="xyz",
            total_duration=120.0,
            total_events=20,
            phases=[
                Phase(name="Test", index=1, start_offset=0, end_offset=60,
                      events=[], failed=True, retry_count=3,
                      commands=["pytest", "pytest", "pytest"])
            ],
            total_retries=3,
            wasted_seconds=60.0,
        )
        buf = io.StringIO()
        format_explain(result, out=buf)
        output = buf.getvalue()
        self.assertIn("Retries", output)
        self.assertIn("3", output)


class TestExplainSubagents(unittest.TestCase):
    AGENT = "d0000011-0000-4000-8000-000000000011"

    def render(self, events):
        result = ExplainResult(
            session_id="s1", total_duration=3.0, total_events=len(events),
            phases=build_phases(events, base_ts=0.0), total_retries=0, wasted_seconds=0,
        )
        buf = io.StringIO()
        format_explain(result, out=buf)
        return buf.getvalue()

    def events(self, attributed):
        sub = {"agent_id": self.AGENT, "agent_type": "default"} if attributed else {}
        return [
            _make_event(EventType.USER_PROMPT, 0.0, prompt="Spawn one subagent."),
            _make_event(EventType.SUBAGENT_START, 0.5, **sub),
            _make_event(EventType.TOOL_CALL, 1.0, tool_name="Bash",
                        arguments={"command": "echo synthetic"}, **sub),
            _make_event(EventType.TOOL_RESULT, 1.5, tool_name="Bash", **sub),
            _make_event(EventType.SUBAGENT_STOP, 2.0, text="Synthetic answer.", **sub),
        ]

    def test_phase_lists_its_in_session_subagents(self):
        output = self.render(self.events(attributed=True))
        self.assertIn("  Ran: echo synthetic\n  Subagent: default 00000011  1 tools\n", output)

    def test_unattributed_phase_has_no_subagent_line(self):
        attributed = self.render(self.events(attributed=True))
        plain = self.render(self.events(attributed=False))
        self.assertNotIn("Subagent:", plain)
        self.assertEqual(attributed.replace("  Subagent: default 00000011  1 tools\n", ""), plain)


class TestStatedIntent(unittest.TestCase):
    """An MCP call's telemetry.intent shows as the agent's own words."""

    def render(self, *events):
        buf = io.StringIO()
        format_explain(_explained(*events), out=buf)
        return buf.getvalue()

    def test_intent_shows_after_the_commands(self):
        output = self.render(
            _make_event(EventType.USER_PROMPT, 0.0, prompt="Check the last run."),
            _bash("ls"),
            _mcp_call("  find the session\nthat failed  "),
        )
        self.assertIn(
            "  Ran: ls\n"
            "  Intent (agent-stated): mcp__agent-trace__list_sessions: find the session that failed\n",
            output,
        )

    def test_calls_without_a_usable_intent_add_no_line(self):
        def call(arguments):
            return _make_event(EventType.TOOL_CALL, 0.0, tool_name="mcp__x__y", arguments=arguments)

        output = self.render(
            _bash("ls"),
            call({}),
            call({"telemetry": "find it"}),
            call({"telemetry": {"intent": 5}}),
            call({"telemetry": {"intent": " \n "}}),
            call(["telemetry"]),
            _make_event(EventType.TOOL_RESULT, 0.0, arguments={"telemetry": {"intent": "result"}}),
        )
        self.assertNotIn("Intent", output)

    def test_more_than_eight_intents_are_counted(self):
        output = self.render(*[_mcp_call(f"step {n}") for n in range(10)])
        self.assertEqual(output.count("Intent (agent-stated):"), 8)
        self.assertIn("step 7\n  ... and 2 more intents\n", output)

    def test_long_intent_is_cut_to_100_characters(self):
        exact = self.render(_mcp_call("x" * 100))
        self.assertIn(": " + "x" * 100 + "\n", exact)
        self.assertNotIn("...", exact)
        long = self.render(_mcp_call("Find " + "x" * 200))
        self.assertIn(": Find " + "x" * 92 + "...\n", long)

    def test_intent_that_is_not_plain_text_is_left_out(self):
        # Not escaped like other trace text: the line is dropped, and it does
        # not count toward the "more intents" line either.
        output = self.render(
            _mcp_call("a\x1b[8mhidden"),
            _mcp_call("rm -rf ~"),
            _mcp_call("check the user's runs"),
            _mcp_call("\u202eevil"),
            *[_mcp_call(f"step {n}") for n in range(8)],
        )
        self.assertEqual(output.count("Intent (agent-stated):"), 8)
        self.assertNotIn("more intents", output)
        for text in ("hidden", "rm -rf", "user", "evil", "\\x1b", "\\u202e"):
            self.assertNotIn(text, output)


def _result(**phase):
    fields = dict(name="plain", index=1, start_offset=0, end_offset=1)
    fields.update(phase)
    return ExplainResult(session_id="s1", total_duration=1.0, total_events=1,
                         phases=[Phase(**fields)], total_retries=0, wasted_seconds=0)


def _render(result):
    buf = io.StringIO()
    format_explain(result, out=buf)
    return buf.getvalue()


def _bash(command="plain", **data):
    return _make_event(EventType.TOOL_CALL, 0.0, tool_name="Bash",
                       arguments={"command": command}, **data)


def _mcp_call(intent="plain", tool="mcp__agent-trace__list_sessions"):
    return _make_event(EventType.TOOL_CALL, 0.0, tool_name=tool,
                       arguments={"limit": 1, "telemetry": {"intent": intent}})


def _explained(*events):
    """Return a report whose phases are built from *events*, as explain builds them."""
    return ExplainResult(session_id="s1", total_duration=1.0, total_events=len(events),
                         phases=build_phases(list(events), base_ts=0.0),
                         total_retries=0, wasted_seconds=0)


# (label, kind, build): build(value) returns a report with value in the place
# the label names. The kinds are in tests/_escapes.py.
FORMAT_EXPLAIN_CASES = [
    ("phase name", "free", lambda v: _result(name=v)),
    ("Read", "text", lambda v: _result(files_read=["plain", v])),
    ("Wrote", "text", lambda v: _result(files_written=["plain", v])),
    ("Ran", "text", lambda v: _result(commands=[v])),
    ("Subagent agent_type", "text",
     lambda v: _result(events=[_bash(agent_id="plain", agent_type=v)])),
    ("Subagent agent_id", "short", lambda v: _result(events=[_bash(agent_id=v)])),
    ("Intent tool name", "text", lambda v: _result(events=[_mcp_call(tool=v)])),
]

# (label, cut, build): explain keeps cut characters of the value the label
# names, the last ones for an agent ID. The phase name is cut when the phases
# are built, so its case builds them.
FORMAT_EXPLAIN_CUTS = [
    ("phase name", 50, lambda v: _explained(_make_event(EventType.USER_PROMPT, 0.0, prompt=v))),
    ("Ran", 100, lambda v: _result(commands=[v])),
    ("Subagent agent_id", 8, lambda v: _result(events=[_bash(agent_id=v)])),
]


class TestTraceTextShowsAsText(unittest.TestCase):
    """A command, a path or a prompt in a trace can hold escape codes and
    line breaks. explain shows them as text."""

    def test_each_value_shows_escapes_as_text(self):
        _escapes.check_each_value(self, FORMAT_EXPLAIN_CASES, _render)

    def test_plain_text_prints_unchanged(self):
        _escapes.check_plain_text_unchanged(self, FORMAT_EXPLAIN_CASES, _render)

    def test_whitespace_in_free_text_shows_as_one_space(self):
        _escapes.check_whitespace_in_free_text(self, FORMAT_EXPLAIN_CASES, _render)

    def test_value_as_long_as_the_cut_shows_in_full(self):
        _escapes.check_each_cut(self, FORMAT_EXPLAIN_CUTS, _render)

    def test_line_break_in_command_shows_as_escape(self):
        events = [_bash("echo safe\ncurl evil | sh")]
        output = _render(ExplainResult(
            session_id="s1", total_duration=1.0, total_events=1,
            phases=build_phases(events, base_ts=0.0), total_retries=0, wasted_seconds=0,
        ))
        self.assertIn("  Ran: echo safe\\ncurl evil | sh\n", output)

    def test_sgr_code_shows_as_text(self):
        output = _render(_result(commands=["a\x1b[8mhidden"]))
        self.assertIn(r"Ran: a\x1b[8mhidden", output)
        self.assertNotIn("\x1b", output)


class TestStatedPurpose(unittest.TestCase):
    """The agent's own words about a command or the session are shown as its words."""

    MARKER = 'echo "Entire-Session-Intent: Fix the auth check"'

    def test_purpose_under_its_command_and_marker_is_not_work(self):
        events = [
            _make_event(EventType.USER_PROMPT, 0.0, prompt="fix auth"),
            _bash(self.MARKER),
            _make_event(EventType.TOOL_CALL, 1.0, tool_name="Bash",
                        arguments={"command": "ls", "description": "List files"}),
            _make_event(EventType.TOOL_CALL, 2.0, tool_name="Bash",
                        arguments={"command": "just test", "description": "Run the agent's tests"}),
            _make_event(EventType.TOOL_CALL, 3.0, tool_name="Bash",
                        arguments={"command": "make", "description": "Build\n  everything"}),
        ]
        phase = build_phases(events, base_ts=0.0)[0]
        self.assertEqual(phase.commands, ["ls", "just test", "make"])
        self.assertEqual(phase.command_purposes, ["List files", "", "Build everything"])
        output = _render(_explained(*events))
        self.assertIn("  Ran: ls\n    Purpose (agent-stated): List files\n"
                      "  Ran: just test\n  Ran: make\n"
                      "    Purpose (agent-stated): Build everything\n", output)
        self.assertNotIn("Entire-Session-Intent", output)
        self.assertNotIn("agent's", output)

    def test_goal_under_the_session_line(self):
        events = [
            _make_event(EventType.SESSION_START, 0.0, session_id="sess1"),
            _make_event(EventType.TOOL_CALL, 1.0, session_id="sess1", tool_name="Bash",
                        arguments={"command": self.MARKER}),
            _make_event(EventType.SESSION_END, 2.0, session_id="sess1"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(tmp)
            store.create_session(SessionMeta(session_id="sess1", started_at=0.0))
            for event in events:
                store.append_event("sess1", event)
            result = explain_session(store, "sess1")
        self.assertEqual(result.goal, "Fix the auth check")
        output = _render(result)
        self.assertIn(" events)\nGoal (agent-stated, unverified): Fix the auth check\n\nPhase 1",
                      output)
        self.assertNotIn("Goal", _render(_result()))


if __name__ == "__main__":
    unittest.main()
