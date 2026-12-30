"""Tests for the shared HTML look: steps, turns and escaping."""

from __future__ import annotations

import re
import unittest
from html import escape as html_escape

from agent_trace.html_view import (
    Health,
    agent_title,
    build_view,
    esc,
    event_summary,
    failure_reason,
    fmt_duration,
    page,
    render_checks,
    render_failures,
    render_glance,
    render_health_pill,
    render_panel,
    render_skyline,
    render_status,
    render_trace,
    session_tagline,
    status_pill,
)
from agent_trace.models import EventType, TraceEvent

PAYLOAD = "</pre><script>alert(1)</script><img src=x onerror=alert(1)>"


def _event(event_type, ts, event_id="", parent_id="", duration_ms=None, **data):
    return TraceEvent(
        event_type=event_type, timestamp=1000.0 + ts, event_id=event_id or f"e{ts}",
        parent_id=parent_id, duration_ms=duration_ms, data=data,
    )


def _session(result=None):
    """A session start, one prompt, a Bash call with *result*, and a reply."""
    return [
        _event(EventType.SESSION_START, 0, "start"),
        _event(EventType.USER_PROMPT, 1, "p1", prompt="fix the parser\nplease"),
        _event(EventType.TOOL_CALL, 2, "c1", tool_name="Bash",
               arguments={"command": "pytest -q", "description": "Run the tests"}),
        _event(EventType.TOOL_RESULT, 5, "r1", parent_id="c1", duration_ms=2500,
               **(result or {"result": "3 passed", "exit_code": 0})),
        _event(EventType.ASSISTANT_RESPONSE, 6, "a1", text="All tests pass."),
    ]


class TestBuildView(unittest.TestCase):
    def test_a_call_and_its_result_are_one_step(self):
        view = build_view(_session(), content=True)
        tools = [step for step in view.steps if step.kind == "tool"]
        self.assertEqual(len(tools), 1)
        step = tools[0]
        self.assertEqual((step.name, step.brief, step.code), ("Bash", "pytest -q", True))
        self.assertEqual((step.outcome, step.duration, step.events), ("succeeded", 2.5, (2, 3)))
        self.assertEqual(view.step_of_event["r1"], step.key)
        self.assertEqual(status_pill(view), ("No failures", "green"))

    def test_malformed_and_unknown_check_labels_are_ignored(self):
        for checks in ({"label": "fake"}, [None], [{"label": [], "kind": "test"}],
                       [{"label": PAYLOAD, "kind": "test", "outcome": "passed"}],
                       [{"label": "pytest", "kind": "test", "outcome": PAYLOAD}]):
            events = _session()
            events[2].data.update(content_omitted=True, checks=checks)
            view = build_view(events, content=False)
            self.assertFalse(any(step.check_number for step in view.steps))

    def test_unknown_result_is_neutral_in_replay_and_packet(self):
        for data, content in (({"result": "FAILED (failures=1)"}, True),
                              ({"content_omitted": True, "outcome": "unknown", "exit_code": 0}, False)):
            with self.subTest(content=content):
                view = build_view(_session(data), content=content)
                step = next(s for s in view.steps if s.call)
                self.assertEqual(step.outcome, "unknown")
                self.assertIn("Exit status not recorded", render_panel(view, step))
                self.assertIn("Exit status not recorded", render_trace(view, lazy=True))
                self.assertIn("No failures recorded. Outcome not recorded for 1 step.", session_tagline(view))
                self.assertEqual(status_pill(view), ("No failures recorded", "line"))

    def test_missing_result_and_unpaired_unknown_result_count_as_separate_steps(self):
        events = _session()
        events[3].parent_id = "missing"
        events[3].data = {"result": "ok"}
        view = build_view(events, content=True)
        self.assertEqual([s.outcome for s in view.steps if s.outcome], ["no result", "unknown"])
        self.assertIn("Outcome not recorded for 2 steps.", session_tagline(view))
        self.assertEqual(status_pill(view), ("No failures recorded", "line"))

    def test_uncertain_retry_leaves_the_previous_failure_visible(self):
        events = _session({"exit_code": 1}) + [
            _event(EventType.TOOL_CALL, 7, "c2", tool_name="Bash",
                   arguments={"command": "pytest -q", "description": "Run the tests"}),
            _event(EventType.TOOL_RESULT, 8, "r2", parent_id="c2", result="ok"),
        ]
        view = build_view(events, content=True)
        first, retry = [step for step in view.steps if step.call]
        self.assertFalse(first.recovered)
        self.assertTrue(retry.recovery)
        self.assertEqual(retry.outcome, "unknown")
        self.assertEqual(status_pill(view)[1], "brick")
        self.assertNotIn("then succeeded", render_failures(view))

    def test_a_failed_result_fails_the_step(self):
        view = build_view(_session({"result": "1 failed", "exit_code": 1}), content=True)
        step = next(step for step in view.steps if step.kind == "tool")
        self.assertEqual(step.outcome, "failed")
        self.assertEqual(view.behavior.failed_operation_count, 1)
        self.assertIn("still failing", session_tagline(view))

    def test_the_title_names_the_agent(self):
        self.assertEqual([agent_title(name) for name in ("amp", "opencode-x", "")],
                         ["Amp session", "opencode-x session", "Agent session"])

    def test_the_cover_says_what_failed_and_why(self):
        view = build_view(_session({"result": "E   assert 1 == 2", "exit_code": 1}), content=True)
        block = render_failures(view)
        self.assertIn("What failed, and why.", block)
        self.assertIn("<b>Bash</b> failed in turn 1 at 00:16 UTC.", block)
        self.assertIn("Exit code 1. E   assert 1 == 2", block)
        self.assertIn('data-goto="s2"', block)
        self.assertEqual(render_failures(build_view(_session(), content=True)), "")

    def test_the_status_pill_folds_the_failures_away(self):
        view = build_view(_session({"result": "boom", "exit_code": 1}), content=True)
        pill = render_status(view, "Failed", "brick")
        self.assertIn('<details class="more-pill">', pill)
        self.assertNotIn("<details class=\"more-pill\" open", pill)
        # The panel says it all, so no tooltip covers it.
        self.assertNotIn("title=", pill)
        self.assertIn('<span class="pill-why">Why', pill)
        self.assertIn('<div class="pop">', pill)
        self.assertIn('<button type="button" class="pop-close">Close</button>', pill)
        self.assertIn("What failed, and why.", pill)
        self.assertIn("Exit code 1. boom", pill)
        self.assertEqual(render_status(build_view(_session(), content=True), "No failures", "green"),
                         '<li class="pill pill-green">No failures</li>')

    def test_a_failure_a_later_try_fixed_is_recovered(self):
        events = _session({"result": "boom", "exit_code": 1}) + [
            _event(EventType.TOOL_CALL, 7, "c2", tool_name="Bash",
                   arguments={"command": "pytest -q", "description": "Run the tests"}),
            _event(EventType.TOOL_RESULT, 8, "r2", parent_id="c2", result="ok", exit_code=0),
        ]
        view = build_view(events, content=True)
        failed = next(step for step in view.steps if step.outcome == "failed")
        self.assertTrue(failed.recovered)
        block = render_failures(view)
        self.assertIn("What failed, then recovered.", block)
        self.assertIn("then succeeded on a later try.", block)

    def test_failure_reason_reads_the_error_line(self):
        traceback = "Traceback (most recent call last):\n  File \"x.py\"\nValueError: bad input\n"
        self.assertEqual(failure_reason({"error": traceback}), "ValueError: bad input")
        self.assertEqual(failure_reason({"exit_code": 2}), "Exit code 2.")
        self.assertEqual(failure_reason({"content_omitted": True, "exit_code": 0}), "")

    def test_a_minimized_failure_says_its_text_is_left_out(self):
        events = [
            _event(EventType.USER_PROMPT, 0, "p1", content_omitted=True),
            _event(EventType.TOOL_CALL, 1, "c1", tool_name="shell", effect="command",
                   content_omitted=True),
            _event(EventType.TOOL_RESULT, 2, "r1", parent_id="c1", outcome="failed",
                   content_omitted=True),
        ]
        block = render_failures(build_view(events, content=False))
        self.assertIn("The error text is left out of this packet.", block)

    def test_minimized_outcomes_pair_by_operation_ref(self):
        # A minimized packet drops tool_use_id, the only link some imports have.
        events = [
            _event(EventType.USER_PROMPT, 0, "p1", content_omitted=True),
            _event(EventType.TOOL_CALL, 1, "c1", tool_name="Bash", effect="command",
                   operation_ref="operation-001", content_omitted=True),
            _event(EventType.TOOL_RESULT, 3, "r1", outcome="failed",
                   operation_ref="operation-001", content_omitted=True),
        ]
        view = build_view(events, content=False)
        (call,) = [step for step in view.steps if step.kind == "tool"]
        self.assertEqual((call.events, call.outcome, call.duration), ((1, 2), "failed", 2.0))
        self.assertTrue(session_tagline(view).startswith("1 turn. 1 tool call."))

    def test_an_error_on_its_own_is_an_error_not_a_failing_call(self):
        events = _session({"result": "boom", "exit_code": 1}) + [
            _event(EventType.TOOL_CALL, 7, "c2", tool_name="Bash",
                   arguments={"command": "pytest -q", "description": "Run the tests"}),
            _event(EventType.TOOL_RESULT, 8, "r2", parent_id="c2", result="ok", exit_code=0),
            _event(EventType.ERROR, 9, "x1", message="hook crashed"),
        ]
        view = build_view(events, content=True)
        block = render_failures(view)
        self.assertIn("What failed, and why.", block)
        self.assertIn("1 error recorded.", session_tagline(view))
        self.assertIn("1 error recorded.", render_checks(view))
        self.assertEqual(status_pill(view), ("Failed", "brick"))
        self.assertIn("<b>Error</b> recorded an error in turn 1", block)
        self.assertIn("then succeeded on a later try.", block)

    def test_recovery_and_an_unknown_step_do_not_claim_a_known_session_outcome(self):
        events = _session({"exit_code": 1}) + [
            _event(EventType.TOOL_CALL, 7, "c2", **_session()[2].data),
            _event(EventType.TOOL_RESULT, 8, "r2", parent_id="c2", exit_code=0),
            _event(EventType.TOOL_CALL, 9, "c3", **_session()[2].data),
            _event(EventType.TOOL_RESULT, 10, "r3", parent_id="c3", result="ok"),
        ]
        view = build_view(events, content=True)
        self.assertEqual(status_pill(view), ("Outcome unknown", "line"))
        self.assertIn("1 step failed, then recovered. Outcome not recorded for 1 step.", session_tagline(view))

    def test_a_result_with_no_call_is_not_a_tool_call(self):
        events = [
            _event(EventType.USER_PROMPT, 0, "p1", prompt="go"),
            _event(EventType.TOOL_RESULT, 1, "r1", result="orphan"),
        ]
        view = build_view(events, content=True)
        self.assertEqual([step.call for step in view.steps], [False, False])
        self.assertTrue(session_tagline(view).startswith("1 turn. 0 tool calls."))

    def test_a_session_with_no_prompts_says_so(self):
        view = build_view(_session()[2:4], content=True)
        self.assertTrue(session_tagline(view).startswith("No prompts recorded. 1 tool call."))

    def test_a_call_without_a_result_says_so(self):
        view = build_view(_session()[:3], content=True)
        step = next(step for step in view.steps if step.kind == "tool")
        self.assertEqual((step.outcome, step.duration), ("no result", None))

    def test_turns_count_prompts_and_number_the_start_zero(self):
        events = _session() + [_event(EventType.USER_PROMPT, 7, "p2", prompt="thanks")]
        view = build_view(events, content=True)
        self.assertEqual([turn.number for turn in view.turns], [0, 1, 2])
        self.assertEqual([turn.title for turn in view.turns],
                         ["Before the first prompt", "fix the parser", "thanks"])
        self.assertTrue(session_tagline(view).startswith("2 turns. 1 tool call."))
        # A turn that only starts the session is left out of the glance.
        self.assertNotIn("Before the first prompt", render_glance(view))

    def test_model_requests_pair_with_their_responses(self):
        events = [
            _event(EventType.LLM_REQUEST, 0, "q1", model="claude-sonnet-4-5", message_count=3),
            _event(EventType.LLM_RESPONSE, 2, "q2", parent_id="q1", total_tokens=1200),
        ]
        (step,) = build_view(events, content=True).steps
        self.assertEqual((step.kind, step.name, step.tokens, step.duration),
                         ("model", "claude-sonnet-4-5", 1200, 2.0))

    def test_subagent_start_and_stop_are_one_step(self):
        events = [
            _event(EventType.SUBAGENT_START, 0, "s1", agent_type="explore", agent_id="a1"),
            _event(EventType.SUBAGENT_STOP, 4, "s2", agent_type="explore", agent_id="a1"),
        ]
        (step,) = build_view(events, content=True).steps
        self.assertEqual((step.kind, step.name, step.events, step.duration),
                         ("subagent", "explore", (0, 1), 4.0))

    def test_minimized_steps_name_what_was_done_not_the_value(self):
        events = [
            _event(EventType.USER_PROMPT, 0, "p1", content_fields=["prompt"], content_omitted=True),
            _event(EventType.TOOL_CALL, 1, "c1", tool_name="shell", effect="command",
                   input_fields=["command"], content_omitted=True, retry=True),
            _event(EventType.TOOL_RESULT, 2, "r1", parent_id="c1", outcome="failed",
                   result_fields=["result"], content_omitted=True),
        ]
        view = build_view(events, content=False)
        self.assertEqual(view.turns[0].title, "Turn 1")
        step = view.steps[1]
        self.assertEqual((step.brief, step.outcome, step.retry), ("Ran a command", "failed", True))
        panel = render_panel(view, step)
        self.assertIn("Left out of this packet: command.", panel)
        self.assertIn("Left out of this packet: result.", panel)


class TestHealthPill(unittest.TestCase):
    def test_partial_says_the_recording_has_gaps_and_lists_them(self):
        pill = render_health_pill(Health(
            status="partial",
            reasons=[("session_active", ""), ("provider_blind_spot", "subagents link only to a recorded parent")],
            provider="opencode", capture="plugin", source="agent-trace session",
        ))
        self.assertIn('<summary class="pill pill-line">Recording has gaps', pill)
        self.assertIn("What the recording may miss.", pill)
        self.assertIn("None of them means the agent&#x27;s work failed.", pill)
        # A minimized packet keeps the code without the message.
        self.assertIn("<li>The session is still running, so no end marker is expected yet.</li>", pill)
        self.assertIn("<li>Subagents link only to a recorded parent.</li>", pill)
        self.assertIn("Source: agent-trace session. Recorded by opencode through plugin capture.", pill)

    def test_a_healthy_recording_is_a_plain_pill(self):
        pill = render_health_pill(Health(status="healthy", reasons=[], provider="claude", capture="hooks"))
        self.assertEqual(pill, '<li class="pill pill-line">Recording complete</li>')

    def test_reason_text_is_escaped(self):
        pill = render_health_pill(Health(status="invalid", reasons=[("x", PAYLOAD)],
                                         provider=PAYLOAD, capture="hooks"))
        self.assertNotIn(PAYLOAD, pill)
        self.assertIn("Recording not valid", pill)


class TestEscaping(unittest.TestCase):
    def test_esc_escapes_markup_and_line_separators(self):
        self.assertEqual(esc('<a href="x">\u2028'), "&lt;a href=&quot;x&quot;&gt;&#8232;")
        self.assertEqual(esc("a" + chr(0x2029) + "b"), "a&#8233;b")

    def test_trace_values_are_text_everywhere(self):
        events = [
            _event(EventType.USER_PROMPT, 0, "p1", prompt=PAYLOAD),
            _event(EventType.TOOL_CALL, 1, "c1", tool_name=PAYLOAD, arguments={"command": PAYLOAD}),
            _event(EventType.TOOL_RESULT, 2, "r1", parent_id="c1", result=PAYLOAD, extra=PAYLOAD),
        ]
        view = build_view(events, content=True)
        html = (
            render_glance(view) + render_skyline(view) + render_trace(view)
            + render_trace(view, lazy=True)
            + "".join(render_panel(view, step) for step in view.steps)
        )
        self.assertNotIn(PAYLOAD, html)
        self.assertIn(html_escape(PAYLOAD), html)

    def test_page_has_no_external_resources(self):
        document = page("agent-trace: s1", "<main></main>", "initExplorer();")
        self.assertIn("<title>agent-trace: s1</title>", document)
        self.assertNotRegex(document, r'(src|href)="https?:|url\(https?:|@import|@font-face')
        self.assertEqual(len(re.findall("<script", document)), 1)


class TestRendering(unittest.TestCase):
    def test_lazy_rows_carry_their_events_and_facts(self):
        view = build_view(_session(), content=True)
        self.assertNotIn("data-ev=", render_trace(view))
        lazy = render_trace(view, lazy=True)
        self.assertIn('data-ev="2,3"', lazy)
        self.assertIn("Succeeded", lazy)

    def test_panel_shows_input_output_and_attributes(self):
        view = build_view(_session(), content=True)
        step = next(step for step in view.steps if step.kind == "tool")
        panel = render_panel(view, step)
        for text in ("<h4>Input</h4>", "pytest -q", "<h4>Output</h4>", "3 passed",
                     "<h4>Attributes</h4>", "<h5>Call</h5>", "<h5>Result</h5>", "exit_code"):
            self.assertIn(text, panel)

    def test_skyline_merges_bars_past_its_limit(self):
        events = [_event(EventType.USER_PROMPT, 0, "p1", prompt="go")]
        for n in range(700):
            events.append(_event(EventType.TOOL_CALL, 1 + n, f"c{n}", tool_name="Read",
                                 arguments={"file_path": f"f{n}.py"}))
        svg = render_skyline(build_view(events, content=True))
        self.assertLessEqual(svg.count('<rect class="sk"'), 320)
        self.assertIn("3 steps; longest", svg)

    def test_event_summary_reads_any_command_tool(self):
        call = _event(EventType.TOOL_CALL, 0, tool_name="shell", arguments={"command": "ls -la"})
        self.assertEqual(event_summary(call), "shell: $ ls -la")

    def test_durations_read_like_people_write_them(self):
        cases = {None: "", 0: "0 s", 0.42: "420 ms", 3.44: "3.4 s", 45: "45 s", 245: "4 min 05 s",
                 1800: "30 min", 3725: "1 h 02 min"}
        for seconds, text in cases.items():
            with self.subTest(seconds=seconds):
                self.assertEqual(fmt_duration(seconds), text)


if __name__ == "__main__":
    unittest.main()
