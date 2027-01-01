"""Tests for the session insights in the review's Markdown."""

from __future__ import annotations

import unittest

from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.pr_comment import _outside_code_spans
from agent_trace.review_insights import insight_lines
from agent_trace.reviewability import (
    Finding,
    LinkedSession,
    ReviewReport,
    Threshold,
    render_markdown,
)

SECRETS = ("SECRET-PROMPT", "SECRET-CMD", "SECRET-PATH", "SECRET-ERROR", "SECRET-REPLY")


def _event(event_type, ts, event_id, parent_id="", duration_ms=None, **data):
    return TraceEvent(
        event_type=event_type, timestamp=1_800_000_000.0 + ts, event_id=event_id,
        parent_id=parent_id, duration_ms=duration_ms, data=data,
    )


def _events(fail_last=True):
    """Two prompts; a failing test run, then a fix, then a run that passes or fails."""
    return [
        _event(EventType.SESSION_START, 0, "start"),
        _event(EventType.USER_PROMPT, 1, "p1", prompt="SECRET-PROMPT fix it"),
        _event(EventType.TOOL_CALL, 2, "c1", tool_name="Bash", arguments={"command": "SECRET-CMD"}),
        _event(EventType.TOOL_RESULT, 9, "r1", parent_id="c1", duration_ms=7000,
               result="Traceback\nSECRET-ERROR", exit_code=1),
        _event(EventType.TOOL_CALL, 10, "c2", tool_name="Edit",
               arguments={"file_path": "SECRET-PATH/a.py"}),
        _event(EventType.TOOL_RESULT, 11, "r2", parent_id="c2", duration_ms=400, result="ok"),
        _event(EventType.USER_PROMPT, 20, "p2", prompt="SECRET-PROMPT again"),
        _event(EventType.TOOL_CALL, 21, "c3", tool_name="Bash", arguments={"command": "SECRET-CMD"}),
        _event(EventType.TOOL_RESULT, 30, "r3", parent_id="c3", duration_ms=9000,
               result="SECRET-ERROR" if fail_last else "passed", exit_code=2 if fail_last else 0),
        _event(EventType.ASSISTANT_RESPONSE, 31, "a1", text="SECRET-REPLY"),
    ]


def _health(status="partial", **extra):
    return {"session_id": "s1", "status": status, "provider": "claude",
            "reason_codes": ["provider_blind_spot", "session_active"],
            "limitations": ["Subagent transcripts are not read."], **extra}


def _report(events, health=None, sessions=("s1",)):
    evidence = Finding("evidence", "partial", "high", "health", "Health: 1 partial.",
                       {"sessions": [health or _health()]})
    return ReviewReport(
        "b", tuple(LinkedSession(sid, "branch") for sid in sessions), (evidence,), Threshold(),
        assessed={sid: (SessionMeta(session_id=sid), events) for sid in sessions},
    )


class TestInsights(unittest.TestCase):
    def test_model_error_cannot_be_cleared_by_an_exit_code(self):
        events = [
            _event(EventType.LLM_REQUEST, 1, "m"),
            _event(EventType.ERROR, 2, "e", parent_id="m", exit_code=0, error="SECRET-ERROR"),
        ]
        markdown = render_markdown(_report(events))
        self.assertIn("1 error recorded", markdown)
        self.assertNotIn("No failures recorded", markdown)
        self.assertNotIn("SECRET-ERROR", markdown)

    def test_copilot_footer_supplies_only_the_exit_code(self):
        events = _events()
        events[8].data = {"result": "SECRET-ERROR\n<shellId: 0 completed with exit code 7>"}
        markdown = render_markdown(_report(events))
        self.assertIn("| 7 | **Still failing** |", markdown)
        self.assertNotIn("SECRET-ERROR", markdown)
        self.assertNotIn("shellId", markdown)

    def test_no_trace_content_reaches_the_markdown(self):
        markdown = render_markdown(_report(_events()))
        for secret in SECRETS:
            self.assertNotIn(secret, markdown)
        # It still says what failed, where, and with which exit code.
        self.assertIn("| `Bash` | 2 | ", markdown)
        self.assertIn("| 2 | **Still failing** |", markdown)

    def test_lead_sentence_names_the_agent_length_and_outcome(self):
        lead, _ = insight_lines({"s1": (SessionMeta(), _events())}, ["s1"], [_health()])
        self.assertEqual(lead, [
            "**At a glance.** Claude Code session, 31 s. 2 turns. 3 tool calls. "
            "1 step still failing at the end. Outcome not recorded for 1 step.", "",
        ])

    def test_a_failure_a_later_try_fixed_shows_as_recovered(self):
        _, blocks = insight_lines({"s1": (SessionMeta(), _events(fail_last=False))}, ["s1"], [])
        text = "\n".join(blocks)
        self.assertIn("<summary>⚠️ What failed, then recovered: 1 step</summary>", text)
        self.assertIn("| `Bash` | 1 | ", text)
        self.assertIn("| 1 | Recovered on a later try |", text)

    def test_gaps_list_the_capture_matrix_text_and_known_codes(self):
        _, blocks = insight_lines({"s1": (SessionMeta(), _events())}, ["s1"], [_health()])
        text = "\n".join(blocks)
        self.assertIn("<summary>⚠️ The recording has gaps</summary>", text)
        self.assertIn("- Subagent transcripts are not read.", text)
        self.assertIn("- The session is still running, so no end marker is expected yet.", text)
        self.assertNotIn("Provider blind spot", text)
        _, healthy = insight_lines({"s1": (SessionMeta(), _events())}, ["s1"],
                                   [_health("healthy", reason_codes=[], limitations=[])])
        self.assertNotIn("recording", "\n".join(healthy).lower())

    def test_glance_and_time_blocks(self):
        _, blocks = insight_lines({"s1": (SessionMeta(), _events())}, ["s1"], [])
        text = "\n".join(blocks)
        self.assertIn("<summary>The session, at a glance: 2 turns, 3 tool calls</summary>", text)
        self.assertIn("| 1 | ", text)
        self.assertIn("| `Bash` 1, `Edit` 1 | 1 |", text)
        self.assertIn("<summary>Where the time went: tools ran for 16 s of 31 s</summary>", text)
        self.assertIn("| `Bash` | 2 | 9.0 s |", text)
        self.assertIn("Tools used: `Bash` 2, `Edit` 1.", text)

    def test_template_only_session_counts_zero_turns(self):
        # A session whose only prompt is a Codex app template should report 0 turns.
        for index, text in enumerate([
            "This is an app-generated request for a suggested next user message. extra",
            "# Overview\n\nGenerate 0 to 3 hyperpersonalized suggestions for src/x.py",
        ]):
            with self.subTest(template=index):
                events = [
                    _event(EventType.SESSION_START, 0, "start"),
                    _event(EventType.USER_PROMPT, 1, "tp1", prompt=text),
                    _event(EventType.SESSION_END, 12, "end"),
                ]
                lead, blocks = insight_lines({"s1": (SessionMeta(), events)}, ["s1"],
                                             [_health(provider="claude")])
                lead_text = "\n".join(lead)
                # Lead sentence should say no prompts were recorded (0 turns).
                self.assertIn("No prompts recorded.", lead_text)
                self.assertNotIn("1 turn", lead_text)
                # At-a-glance summary says 0 turns.
                self.assertIn("at a glance: 0 turns", "\n".join(blocks))

    def test_tool_calls_after_a_template_are_kept(self):
        # Only the template prompt is left out; the tool calls after it still count.
        events = [
            _event(EventType.SESSION_START, 0, "start"),
            _event(EventType.USER_PROMPT, 1, "tp1",
                   prompt="This is an app-generated request for a suggested next user message. x"),
            _event(EventType.TOOL_CALL, 2, "c1", tool_name="Bash", arguments={"command": "ls"}),
            _event(EventType.TOOL_RESULT, 3, "r1", parent_id="c1", duration_ms=100, result="ok", exit_code=0),
            _event(EventType.SESSION_END, 12, "end"),
        ]
        lead, blocks = insight_lines({"s1": (SessionMeta(), events)}, ["s1"],
                                     [_health(provider="claude")])
        self.assertIn("No prompts recorded. 1 tool call.", "\n".join(lead))
        self.assertIn("at a glance: 0 turns, 1 tool call", "\n".join(blocks))

    def test_one_real_and_one_template_prompt_counts_one_turn(self):
        # One real prompt plus one app-generated template should count as 1 turn.
        events = [
            _event(EventType.SESSION_START, 0, "start"),
            _event(EventType.USER_PROMPT, 1, "p1", prompt="Fix the bug"),
            _event(EventType.USER_PROMPT, 5, "tp1",
                   prompt="This is an app-generated request for a suggested next user message. x"),
            _event(EventType.SESSION_END, 12, "end"),
        ]
        lead, blocks = insight_lines({"s1": (SessionMeta(), events)}, ["s1"],
                                     [_health(provider="claude")])
        self.assertIn("1 turn", "\n".join(lead))
        self.assertIn("at a glance: 1 turn", "\n".join(blocks))

    def test_prompt_quoting_template_still_counts_as_a_turn(self):
        # A real prompt that quotes a template partway through still counts as a turn.
        events = [
            _event(EventType.SESSION_START, 0, "start"),
            _event(EventType.USER_PROMPT, 1, "p1",
                   prompt="Explain: This is an app-generated request for a suggested next user message."),
            _event(EventType.SESSION_END, 12, "end"),
        ]
        lead, blocks = insight_lines({"s1": (SessionMeta(), events)}, ["s1"],
                                     [_health(provider="claude")])
        self.assertIn("1 turn", "\n".join(lead))
        self.assertIn("at a glance: 1 turn", "\n".join(blocks))

    def test_html_view_build_view_keeps_template_turns(self):
        # html_view.build_view on the same events still has the template turn,
        # so the HTML view is unchanged.
        from agent_trace.html_view import build_view
        template_prompt = "This is an app-generated request for a suggested next user message. x"
        events = [
            _event(EventType.SESSION_START, 0, "start"),
            _event(EventType.USER_PROMPT, 1, "p1", prompt="Fix the bug"),
            _event(EventType.USER_PROMPT, 5, "tp1", prompt=template_prompt),
            _event(EventType.SESSION_END, 12, "end"),
        ]
        lead, _ = insight_lines({"s1": (SessionMeta(), events)}, ["s1"], [])
        self.assertIn("1 turn.", "\n".join(lead))
        view = build_view(events, content=True)
        prompted = sum(1 for t in view.turns if t.prompted)
        self.assertEqual(prompted, 2)

    def test_more_than_one_session_adds_a_session_column(self):
        report = _report(_events(), sessions=("s1", "s2"))
        markdown = render_markdown(report)
        self.assertIn("**At a glance.**\n\n- `s1`: ", markdown)
        self.assertIn("| Step | Session | Turn |", markdown)
        self.assertIn("**Session `s2`**", markdown)

    def test_tool_names_cannot_break_the_markdown(self):
        events = _events()
        events[2].data["tool_name"] = "x|`@team <b>"
        lines = render_markdown(_report(events)).splitlines()
        # A code span shows the name as recorded, with no HTML or mention.
        # In a table cell its pipe is escaped, so the row keeps its cells.
        self.assertIn("| ``x\\|`@team <b>`` | 1 | 08:00:02 | 1 | **Still failing** |", lines)
        self.assertIn("| 1 | 08:00 | 10 s | 2 | ``x\\|`@team <b>`` 1, `Edit` 1 | 1 |", lines)
        self.assertIn("| ``x\\|`@team <b>`` | 1 | 7.0 s |", lines)
        self.assertIn("Tools used: ``x|`@team <b>`` 1, `Edit` 1, `Bash` 1.", lines)
        for line in lines:
            # The name is only ever inside a code span.
            plain: list[str] = []
            _outside_code_spans(line, lambda part: plain.append(part) or part)
            self.assertNotIn("@team", "".join(plain), line)
            self.assertNotIn("<b>", "".join(plain), line)

    def test_a_session_id_reads_as_recorded(self):
        report = _report(_events(), sessions=("run|a`b", "s2"))
        lines = render_markdown(report).splitlines()
        self.assertTrue(any(line.startswith("- ``run|a`b``: ") for line in lines))
        self.assertIn("**Session ``run|a`b``**", lines)
        self.assertTrue(any(line.startswith("| `Bash` | ``run\\|a`b`` | ") for line in lines))

    def test_a_session_that_is_not_a_readable_trace_is_left_out(self):
        events = _events()
        events[3] = _event(EventType.TOOL_RESULT, 9, "r1", parent_id="c1")
        events[3].data = ["not", "an", "object"]
        lead, blocks = insight_lines({"s1": (SessionMeta(), events)}, ["s1"], [])
        self.assertEqual((lead, blocks), ([], []))

    def test_model_steps_are_named_by_a_fixed_label(self):
        events = _events() + [
            _event(EventType.LLM_REQUEST, 40, "q1", model="SECRET-MODEL", message_count=2),
            _event(EventType.LLM_RESPONSE, 400, "q2", parent_id="q1", total_tokens=10),
        ]
        markdown = render_markdown(_report(events))
        self.assertNotIn("SECRET-MODEL", markdown)
        self.assertIn("| Model call | 2 | 6 min 00 s |", markdown)

    def test_a_checkpoint_with_no_transcript_gets_its_lead_only(self):
        events = [
            _event(EventType.SESSION_START, 0, "start", mode="entire-checkpoint",
                   transcript=False, timestamps="import_time"),
            _event(EventType.USER_PROMPT, 0, "p1", prompt="SECRET-PROMPT"),
            _event(EventType.SESSION_END, 0, "end"),
        ]
        lead, blocks = insight_lines({"s1": (SessionMeta(), events)}, ["s1"],
                                     [_health(provider="entire")])
        self.assertEqual(lead, [
            "**At a glance.** Entire session. Read from a checkpoint with no transcript, "
            "so its steps and times are not recorded.", "",
        ])
        text = "\n".join(blocks)
        self.assertIn("The recording has gaps", text)
        self.assertNotIn("at a glance", text)
        self.assertNotIn("Where the time went", text)

    def test_shared_gaps_are_listed_once(self):
        report = _report(_events(), sessions=("s1", "s2"))
        evidence = report.findings[0]
        evidence.facts["sessions"] = [_health(), {**_health(), "session_id": "s2"}]
        markdown = render_markdown(report)
        self.assertEqual(markdown.count("Subagent transcripts are not read."), 1)
        self.assertIn("- Subagent transcripts are not read. (2 of 2 sessions)", markdown)

    def test_an_error_on_its_own_is_listed_as_an_error(self):
        events = _events(fail_last=False) + [_event(EventType.ERROR, 32, "x1", message="SECRET-ERROR")]
        markdown = render_markdown(_report(events))
        self.assertIn("<summary>❌ What failed: 1 error recorded, 1 recovered</summary>", markdown)
        self.assertIn("| `Error` | 2 | ", markdown)
        self.assertIn("| Error recorded |", markdown)
        self.assertNotIn("SECRET-ERROR", markdown)

    def test_errors_alone_are_what_failed(self):
        events = _events()[:3] + [_event(EventType.ERROR, 4, "x1", message="SECRET-ERROR")]
        markdown = render_markdown(_report(events))
        self.assertIn("<summary>❌ What failed: 1 error recorded</summary>", markdown)
        self.assertIn("| Error recorded |", markdown)

    def test_source_events_cannot_claim_a_minimized_operation_or_outcome(self):
        events = _events()[:4]
        events[2].data.update(content_omitted=True, operation_ref="same", tool_use_id="A")
        events[3].data.update(content_omitted=True, operation_ref="same", tool_use_id="B",
                              outcome="succeeded")
        markdown = render_markdown(_report(events))
        self.assertIn("1 error recorded. Outcome not recorded for 1 step.", markdown)
        self.assertIn("| Error recorded |", markdown)

    def test_findings_table_marks_status_and_folds_sources(self):
        markdown = render_markdown(_report(_events()))
        self.assertIn("| | Finding | Status | Confidence | Evidence |", markdown)
        self.assertIn("| 🟡 | Evidence health | partial | high | Health: 1 partial. |", markdown)
        self.assertIn("<summary>Where each finding comes from</summary>\n\n- **Evidence health**: health",
                      markdown)


if __name__ == "__main__":
    unittest.main()
