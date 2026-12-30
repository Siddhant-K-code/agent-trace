"""Tests for fail-closed tool outcome correlation."""

import unittest
from dataclasses import replace

from agent_trace.correlation import correlate_tool_events
from agent_trace.models import EventType, TraceEvent


def _event(
    event_type: EventType,
    timestamp: float,
    *,
    event_id: str,
    parent_id: str = "",
    **data,
) -> TraceEvent:
    return TraceEvent(
        event_type=event_type,
        timestamp=timestamp,
        event_id=event_id,
        parent_id=parent_id,
        data=data,
    )


class TestToolCorrelation(unittest.TestCase):
    def test_orphan_result_stays_unresolved(self):
        events = [
            _event(EventType.TOOL_CALL, 1.0, event_id="call-1", tool_name="Read"),
            _event(EventType.TOOL_RESULT, 2.0, event_id="result-1", result="ok"),
        ]
        result = correlate_tool_events(events)
        self.assertEqual(result.call_outcomes, {0: "result_unobserved"})
        self.assertEqual(result.outcome_calls, {})
        self.assertEqual(result.quality["orphan_results"], 1)
        self.assertEqual(result.quality["missing_results"], 1)

    def test_duplicate_call_id_makes_result_ambiguous(self):
        events = [
            _event(EventType.TOOL_CALL, 1.0, event_id="duplicate", tool_name="Read"),
            _event(EventType.TOOL_CALL, 2.0, event_id="duplicate", tool_name="Write"),
            _event(
                EventType.TOOL_RESULT,
                3.0,
                event_id="result",
                parent_id="duplicate",
                result="ok",
            ),
        ]
        result = correlate_tool_events(events)
        self.assertEqual(
            result.call_outcomes,
            {0: "result_unobserved", 1: "result_unobserved"},
        )
        self.assertEqual(result.outcome_calls, {})
        self.assertEqual(result.quality["ambiguous_results"], 1)
        self.assertEqual(result.quality["duplicate_call_ids"], 2)
        self.assertEqual(result.quality["missing_results"], 2)

    def test_multiple_outcomes_remove_the_first_tentative_match(self):
        events = [
            _event(EventType.TOOL_CALL, 1.0, event_id="call", tool_name="Bash"),
            _event(
                EventType.ERROR,
                2.0,
                event_id="error",
                parent_id="call",
                message="failed",
            ),
            _event(
                EventType.TOOL_RESULT,
                3.0,
                event_id="result",
                parent_id="call",
                result="ok",
            ),
        ]
        result = correlate_tool_events(events)
        self.assertEqual(result.call_outcomes, {0: "ambiguous_result"})
        self.assertEqual(result.outcome_calls, {})
        self.assertEqual(result.quality["multiple_results"], 1)

    def test_result_before_call_stays_unresolved(self):
        events = [
            _event(
                EventType.TOOL_RESULT,
                1.0,
                event_id="result",
                parent_id="call",
                result="ok",
            ),
            _event(EventType.TOOL_CALL, 2.0, event_id="call", tool_name="Read"),
        ]
        result = correlate_tool_events(events)
        self.assertEqual(result.call_outcomes, {1: "result_unobserved"})
        self.assertEqual(result.outcome_calls, {})
        self.assertEqual(result.quality["before_call_results"], 1)
        self.assertEqual(result.quality["missing_results"], 1)

    def test_unique_tool_use_id_is_an_explicit_correlation_key(self):
        events = [
            _event(
                EventType.TOOL_CALL,
                1.0,
                event_id="call",
                tool_name="Read",
                tool_use_id="use-1",
            ),
            _event(
                EventType.TOOL_RESULT,
                2.0,
                event_id="result",
                tool_use_id="use-1",
                result="ok",
            ),
        ]
        result = correlate_tool_events(events)
        self.assertEqual(result.call_outcomes, {0: "recorded_result"})
        self.assertEqual(result.outcome_calls, {1: 0})
        self.assertTrue(all(count == 0 for count in result.quality.values()))

    def test_conflicting_parent_and_tool_use_ids_are_ambiguous(self):
        events = [
            _event(
                EventType.TOOL_CALL,
                1.0,
                event_id="call-1",
                tool_name="Read",
                tool_use_id="use-1",
            ),
            _event(
                EventType.TOOL_CALL,
                2.0,
                event_id="call-2",
                tool_name="Write",
                tool_use_id="use-2",
            ),
            _event(
                EventType.TOOL_RESULT,
                3.0,
                event_id="result",
                parent_id="call-1",
                tool_use_id="use-2",
                result="ok",
            ),
        ]
        result = correlate_tool_events(events)
        self.assertEqual(result.outcome_calls, {})
        self.assertEqual(result.quality["ambiguous_results"], 1)
        self.assertEqual(correlate_tool_events(events, strict=True).call_outcomes, {
            0: "ambiguous_result", 1: "ambiguous_result",
        })

    def test_duplicate_tool_use_ids_do_not_implicate_an_unrelated_call(self):
        events = [
            _event(EventType.TOOL_CALL, 1, event_id="a", tool_use_id="use"),
            _event(EventType.TOOL_CALL, 2, event_id="b"),
            _event(EventType.TOOL_CALL, 3, event_id="c", tool_use_id="use"),
            _event(EventType.TOOL_RESULT, 4, event_id="r", tool_use_id="use"),
        ]
        result = correlate_tool_events(events, strict=True)
        self.assertEqual(result.outcome_calls, {})
        self.assertEqual(result.call_outcomes, {
            0: "ambiguous_result", 1: "result_unobserved", 2: "ambiguous_result",
        })

    def test_strict_links_do_not_change_default_correlation(self):
        call = _event(EventType.TOOL_CALL, 1, event_id="a", tool_use_id="use")
        outcome = _event(EventType.TOOL_RESULT, 2, event_id="r", parent_id="a")
        for events in (
            [call, _event(EventType.TOOL_RESULT, 2, event_id="r", parent_id="unknown", tool_use_id="use")],
            [call, outcome, _event(EventType.TOOL_CALL, 3, event_id="b", tool_use_id="use")],
            [call, outcome, _event(EventType.DECISION, 3, event_id="a")],
            [call, outcome, _event(EventType.DECISION, 3, event_id="r")],
        ):
            with self.subTest(events=events):
                self.assertEqual(correlate_tool_events(events).outcome_calls, {1: 0})
                strict = correlate_tool_events(events, strict=True)
                self.assertEqual(strict.outcome_calls, {})
                self.assertEqual(strict.call_outcomes[0], "ambiguous_result")

    def test_invalid_or_regressing_times_never_confirm_a_link(self):
        for timestamp in (None, [], 10**400, "3", 1):
            with self.subTest(timestamp=timestamp):
                events = [
                    _event(EventType.TOOL_CALL, 2, event_id="call"),
                    _event(EventType.TOOL_RESULT, timestamp, event_id="r", parent_id="call"),
                ]
                self.assertEqual(correlate_tool_events(events, strict=True).outcome_calls, {})

    def test_strict_rejects_conflicting_context_on_parent_and_tool_use_links(self):
        call = _event(EventType.TOOL_CALL, 1, event_id="a", tool_use_id="use", tool_name="Read")
        call = replace(call, session_id="one", tenant_id="team")
        reply = _event(EventType.TOOL_RESULT, 2, event_id="r", parent_id="a", tool_name="Read")
        for bad in (
            replace(reply, session_id="two"),
            replace(reply, tenant_id="other"),
            replace(reply, data={"tool_name": "Write"}),
            replace(reply, parent_id="", data={"tool_use_id": "use", "tool_name": "Write"}),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(correlate_tool_events([call, bad]).outcome_calls, {1: 0})
                strict = correlate_tool_events([call, bad], strict=True)
                self.assertEqual(strict.call_outcomes, {0: "ambiguous_result"})
                self.assertEqual(strict.outcome_calls, {})
        self.assertEqual(correlate_tool_events([call, reply], strict=True).outcome_calls, {1: 0})

    def test_strict_requires_consistent_sequence_numbers_when_recorded(self):
        def numbered(kind, event_id, seq, parent=""):
            return TraceEvent.from_record({
                "event_type": kind, "event_id": event_id, "timestamp": 1, "seq": seq, "parent_id": parent,
            })

        call = numbered("tool_call", "call", 3)
        reply = numbered("tool_result", "r", 4, "call")
        for events in (
            [call, numbered("tool_result", "r", 2, "call")],
            [call, numbered("tool_result", "r", 3, "call")],
            [call, reply, numbered("decision", "d", 3)],
            [call, reply, numbered("decision", "d", 4)],
        ):
            with self.subTest(events=events):
                self.assertEqual(correlate_tool_events(events).outcome_calls, {1: 0})
                strict = correlate_tool_events(events, strict=True)
                self.assertEqual(strict.call_outcomes, {0: "ambiguous_result"})
                self.assertEqual(strict.outcome_calls, {})
        for seq in (4, None, False, 0, "1", [], 1.5):
            events = [call, numbered("tool_result", "r", seq, "call")]
            self.assertEqual(correlate_tool_events(events, strict=True).outcome_calls, {1: 0})

    def test_strict_unusable_reply_still_conflicts_with_another_reply(self):
        call = _event(EventType.TOOL_CALL, 1, event_id="a", tool_use_id="use")
        reply = _event(EventType.TOOL_RESULT, 2, event_id="r", parent_id="a")
        early = _event(EventType.ERROR, 0, event_id="e", tool_use_id="use")
        for events in ([early, call, reply], [call, early, reply], [call, reply, replace(early, timestamp=None)]):
            strict = correlate_tool_events(events, strict=True)
            self.assertEqual(strict.outcome_calls, {})
            self.assertEqual(list(strict.call_outcomes.values()), ["ambiguous_result"])


if __name__ == "__main__":
    unittest.main()
