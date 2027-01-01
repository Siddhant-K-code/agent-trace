"""Tests for agent-strace lint (Issue #116)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace.lint import (
    DEFAULT_CONFIG,
    LintLevel,
    LintReport,
    LintResult,
    RuleError,
    _rule_budget_proximity,
    _rule_context_saturation,
    _rule_error_retry_loop,
    _rule_no_output,
    _rule_reasoning_spiral,
    _rule_redundant_read,
    _rule_tool_loop,
    _load_config,
    lint_session,
    format_report,
    format_report_json,
    cmd_lint,
)
from agent_trace.cli import _run_handler
from agent_trace.cost import estimate_cost
from agent_trace.event_data import NonObjectEventDataError
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

try:
    from test_cost import _codex_events
    from _write_calls import listed_write_calls, patch_text
    from test_store import OTHER_SESSION, event_line, write_session_lines
except ImportError:  # pragma: no cover - package-style test discovery
    from tests.test_cost import _codex_events
    from tests._write_calls import listed_write_calls, patch_text
    from tests.test_store import OTHER_SESSION, event_line, write_session_lines


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ev(event_type: EventType, **data) -> TraceEvent:
    return TraceEvent(event_type=event_type, timestamp=1.0, session_id="s1", data=data)


def _tool_call(tool: str, **kwargs) -> TraceEvent:
    return _ev(EventType.TOOL_CALL, tool_name=tool, arguments=kwargs)


def _llm_response() -> TraceEvent:
    return _ev(EventType.LLM_RESPONSE, content="thinking...")


def _llm_request() -> TraceEvent:
    return _ev(EventType.LLM_REQUEST, prompt="do something")


def _error(msg: str = "fail") -> TraceEvent:
    return _ev(EventType.ERROR, message=msg)


def _tool_result(is_error: bool = False) -> TraceEvent:
    return _ev(EventType.TOOL_RESULT, is_error=is_error)


def _session_end() -> TraceEvent:
    return _ev(EventType.SESSION_END)


def _make_store_with_events(events: list[TraceEvent]) -> tuple[TraceStore, str]:
    tmp = tempfile.mkdtemp()
    store = TraceStore(Path(tmp))
    meta = SessionMeta(agent_name="test", command="test")
    session_path = store.create_session(meta)
    session_id = session_path.name
    for e in events:
        e.session_id = session_id
        store.append_event(session_id, e)
    return store, session_id


# ---------------------------------------------------------------------------
# Rule: tool-loop
# ---------------------------------------------------------------------------

class TestRuleToolLoop(unittest.TestCase):
    def _cfg(self, threshold=5):
        return {"enabled": True, "level": LintLevel.WARN, "threshold": threshold}

    def test_triggers_on_consecutive_calls(self):
        events = [_tool_call("Bash")] * 6
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].rule, "tool-loop")
        self.assertEqual(results[0].level, LintLevel.WARN)
        self.assertIn("Bash", results[0].message)
        self.assertIn("6", results[0].message)

    def test_no_trigger_below_threshold(self):
        events = [_tool_call("Bash")] * 4
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(results, [])

    def test_resets_on_different_tool(self):
        events = [_tool_call("Bash")] * 4 + [_tool_call("Read")] + [_tool_call("Bash")] * 4
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(results, [])

    def test_triggers_exactly_at_threshold(self):
        events = [_tool_call("Write")] * 5
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(len(results), 1)

    def test_non_tool_call_breaks_run(self):
        events = [_tool_call("Bash")] * 3 + [_llm_response()] + [_tool_call("Bash")] * 3
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(results, [])

    def test_results_between_calls_do_not_break_the_run(self):
        events = [_llm_request()] + [_tool_call("Bash"), _tool_result()] * 5
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(len(results), 1)
        self.assertIn("'Bash' called 5 times", results[0].message)
        self.assertEqual((results[0].line_start, results[0].line_end), (2, 10))

    def test_errors_between_calls_do_not_break_the_run(self):
        events = [_tool_call("Bash"), _error()] * 5
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(len(results), 1)

    def test_parallel_subagents_have_their_own_runs(self):
        def step(agent):
            return [
                _ev(kind, tool_name="Grep", agent_id=agent)
                for kind in (EventType.TOOL_CALL, EventType.TOOL_RESULT)
            ]

        events = (step("a") + step("b")) * 3
        self.assertEqual(_rule_tool_loop(events, self._cfg(threshold=5)), [])

        # Both loop, and the other agent's calls and responses do not hide it.
        events = (step("a") + [_ev(EventType.LLM_RESPONSE)] + step("b")) * 5
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(
            [(r.line_start, r.line_end) for r in results], [(1, 21), (4, 24)]
        )
        self.assertTrue(all("'Grep' called 5 times" in r.message for r in results))

    def test_response_of_the_same_subagent_breaks_the_run(self):
        events = [
            _ev(EventType.TOOL_CALL, tool_name="Grep", agent_id="a"),
            _ev(EventType.LLM_RESPONSE, agent_id="a"),
        ] * 5
        self.assertEqual(_rule_tool_loop(events, self._cfg(threshold=5)), [])

    def test_different_tool_after_results_breaks_the_run(self):
        events = (
            [_tool_call("Bash"), _tool_result()] * 4
            + [_tool_call("Read"), _tool_result()]
            + [_tool_call("Bash"), _tool_result()] * 4
        )
        self.assertEqual(_rule_tool_loop(events, self._cfg(threshold=5)), [])

    def test_different_arguments_break_the_run(self):
        events = []
        for i in range(6):
            events += [_tool_call("Read", file_path=f"{i}.py"), _tool_result()]
        self.assertEqual(_rule_tool_loop(events, self._cfg(threshold=5)), [])

        # The old rule is still there for those who want it.
        results = _rule_tool_loop(events, {**self._cfg(threshold=5), "match": "name"})
        self.assertEqual(len(results), 1)
        self.assertIn("'Read' called 6 times consecutively (events 1", results[0].message)

    def test_same_arguments_in_another_order_continue_the_run(self):
        events = [_tool_call("Grep", pattern="a", path="b"), _tool_result()] * 3
        events += [_tool_call("Grep", path="b", pattern="a"), _tool_result()] * 3
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(len(results), 1)
        self.assertIn("'Grep' called 6 times", results[0].message)
        self.assertIn("with the same arguments", results[0].message)

    def test_line_numbers_set(self):
        events = [_tool_call("Bash")] * 6
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(results[0].line_start, 1)
        self.assertEqual(results[0].line_end, 6)

    def test_multiple_runs_reported(self):
        events = [_tool_call("Bash")] * 6 + [_llm_response()] + [_tool_call("Read")] * 6
        results = _rule_tool_loop(events, self._cfg(threshold=5))
        self.assertEqual(len(results), 2)


# ---------------------------------------------------------------------------
# Rule: reasoning-spiral
# ---------------------------------------------------------------------------

class TestRuleReasoningSpiral(unittest.TestCase):
    def _cfg(self, threshold=3):
        return {"enabled": True, "level": LintLevel.WARN, "threshold": threshold}

    def test_triggers_on_consecutive_llm_calls(self):
        events = [_llm_request(), _llm_response(), _llm_request(), _llm_response()]
        results = _rule_reasoning_spiral(events, self._cfg(threshold=3))
        self.assertEqual(len(results), 1)
        self.assertIn("4", results[0].message)

    def test_no_trigger_below_threshold(self):
        events = [_llm_request(), _llm_response()]
        results = _rule_reasoning_spiral(events, self._cfg(threshold=3))
        self.assertEqual(results, [])

    def test_tool_call_resets_run(self):
        # 2 LLM calls, then a tool call, then 2 more — neither run reaches threshold=3
        events = [_llm_request(), _llm_response(),
                  _tool_call("Bash"),
                  _llm_request(), _llm_response()]
        results = _rule_reasoning_spiral(events, self._cfg(threshold=3))
        self.assertEqual(results, [])

    def test_triggers_at_end_of_stream(self):
        events = [_llm_request()] * 4
        results = _rule_reasoning_spiral(events, self._cfg(threshold=3))
        self.assertEqual(len(results), 1)

    def test_range_ends_at_last_llm_call_when_not_adjacent(self):
        events = [_ev(EventType.SESSION_START), _llm_request(),
                  _ev(EventType.TOOL_RESULT), _llm_response(),
                  _ev(EventType.USER_PROMPT), _ev(EventType.FILE_READ),
                  _llm_request()]
        for tail in ([_tool_call("Bash")], []):
            results = _rule_reasoning_spiral(events + tail, self._cfg(threshold=3))
            self.assertEqual(len(results), 1)
            self.assertEqual((results[0].line_start, results[0].line_end), (2, 7))
            self.assertIn("events 2–7", results[0].message)

    def test_adjacent_run_range_is_unchanged(self):
        events = [_ev(EventType.SESSION_START), _llm_request(), _llm_response(),
                  _llm_request(), _tool_call("Bash")]
        results = _rule_reasoning_spiral(events, self._cfg(threshold=3))
        self.assertEqual((results[0].line_start, results[0].line_end), (2, 4))
        self.assertIn("events 2–4", results[0].message)


# ---------------------------------------------------------------------------
# Rule: budget-proximity
# ---------------------------------------------------------------------------

class TestRuleBudgetProximity(unittest.TestCase):
    def _cfg(self, threshold=0.90):
        return {"enabled": True, "level": LintLevel.ERROR, "threshold": threshold}

    def test_no_trigger_without_budget(self):
        events = [_llm_request()] * 10
        results = _rule_budget_proximity(events, self._cfg())
        self.assertEqual(results, [])

    def test_triggers_when_near_budget(self):
        # SESSION_START with a tiny budget so estimated cost exceeds 90%
        start = TraceEvent(
            event_type=EventType.SESSION_START,
            timestamp=1.0,
            session_id="s1",
            data={"budget_dollars": 0.000001},  # tiny budget
        )
        # Add many LLM events to push estimated cost over threshold
        events = [start] + [_llm_request()] * 100
        results = _rule_budget_proximity(events, self._cfg())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].level, LintLevel.ERROR)

    def test_no_trigger_well_below_budget(self):
        start = TraceEvent(
            event_type=EventType.SESSION_START,
            timestamp=1.0,
            session_id="s1",
            data={"budget_dollars": 1000.0},  # huge budget
        )
        events = [start, _llm_request()]
        results = _rule_budget_proximity(events, self._cfg())
        self.assertEqual(results, [])

    def _budgeted(self, budget: float, prompt_data=None) -> tuple[TraceStore, str]:
        events = _codex_events()
        if prompt_data is not None:
            events[0].data = prompt_data
        start = _ev(EventType.SESSION_START, budget_dollars=budget)
        start.timestamp = 0.0
        return _make_store_with_events([start, *events])

    def test_cost_matches_cost_command(self):
        store, sid = self._budgeted(1.0)
        cost = estimate_cost(store, sid).total_cost
        self.assertGreater(estimate_cost(store, sid).cache_read_tokens, 0)
        events = store.load_events(sid)
        events[0].data["budget_dollars"] = cost / 0.95
        [result] = _rule_budget_proximity(events, self._cfg())
        self.assertIn(f"(estimated ${cost:.4f} spent)", result.message)
        self.assertIn("reached 95% of", result.message)
        events[0].data["budget_dollars"] = cost / 0.85
        self.assertEqual(_rule_budget_proximity(events, self._cfg()), [])

    def test_unpriceable_session_is_refused(self):
        store, sid = self._budgeted(0.000001, prompt_data=["list the files"])
        with self.assertRaises(NonObjectEventDataError) as caught:
            lint_session(store, sid)
        self.assertEqual(
            str(caught.exception),
            f"session {sid} event data must be an object: "
            "event 2 of 11 (user_prompt) has array data",
        )

    def test_not_priced_without_budget(self):
        with patch("agent_trace.lint.session_cost") as priced:
            self.assertEqual(_rule_budget_proximity(_codex_events(), self._cfg()), [])
        priced.assert_not_called()


# ---------------------------------------------------------------------------
# Rule: context-saturation
# ---------------------------------------------------------------------------

class TestRuleContextSaturation(unittest.TestCase):
    def _cfg(self, threshold=0.80):
        return {"enabled": True, "level": LintLevel.INFO, "threshold": threshold}

    def test_no_trigger_on_small_session(self):
        events = [_llm_request()] * 5
        results = _rule_context_saturation(events, self._cfg())
        self.assertEqual(results, [])

    def test_triggers_on_large_input(self):
        # Create a very large LLM request to exceed 80% of 200k context
        big_data = "x" * (200_000 * 4 * 4)  # way over threshold
        ev = TraceEvent(
            event_type=EventType.LLM_REQUEST,
            timestamp=1.0,
            session_id="s1",
            data={"prompt": big_data},
        )
        results = _rule_context_saturation([ev], self._cfg())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].level, LintLevel.INFO)

    def test_reports_only_once(self):
        big_data = "x" * (200_000 * 4 * 4)
        events = [
            TraceEvent(event_type=EventType.LLM_REQUEST, timestamp=1.0,
                       session_id="s1", data={"prompt": big_data}),
            TraceEvent(event_type=EventType.LLM_REQUEST, timestamp=2.0,
                       session_id="s1", data={"prompt": big_data}),
        ]
        results = _rule_context_saturation(events, self._cfg())
        self.assertEqual(len(results), 1)


SONNET = "claude-sonnet-4-5"
OPUS = "claude-opus-4-7"
MODEL_EVENT_TYPES = (
    EventType.LLM_REQUEST, EventType.LLM_RESPONSE, EventType.ASSISTANT_RESPONSE,
)
WINDOW_KEYS = ("context_window", "context_window_tokens", "max_context_tokens")


def _prompt(chars: int) -> TraceEvent:
    # The JSON of {"prompt": ""} is 14 characters, so the estimate of this
    # event is (chars + 14) // 4 tokens.
    return _ev(EventType.USER_PROMPT, prompt="x" * chars)


def _usage(event_type: EventType = EventType.LLM_RESPONSE, **data) -> TraceEvent:
    return _ev(event_type, **data)


def _saturation(event: int, tokens: str, share: str, threshold: str = "80%") -> str:
    return (
        f"Input tokens exceeded {threshold} of model context window at event "
        f"{event} ({tokens} tokens, {share})."
    )


class TestContextSaturationWindow(unittest.TestCase):
    def _run(self, events, threshold=0.80):
        cfg = {"enabled": True, "level": LintLevel.INFO, "threshold": threshold}
        return [(f.line_start, f.message) for f in _rule_context_saturation(events, cfg)]

    def _lines(self, events, threshold=0.80):
        return [line for line, _ in self._run(events, threshold)]

    def test_recorded_count_is_measured_against_the_model_window(self):
        events = [
            _ev(EventType.LLM_REQUEST, model=SONNET, message_count=3),
            _usage(model=SONNET, input_tokens=190_000),
        ]
        self.assertEqual(
            self._run(events), [(2, _saturation(2, "190,000", "95% of 200,000"))],
        )

    def test_reads_counts_only_from_model_events(self):
        for event_type in MODEL_EVENT_TYPES:
            with self.subTest(event_type=event_type.value):
                events = [_usage(event_type, model=SONNET, input_tokens=190_000)]
                self.assertEqual(self._lines(events), [1])
        # A count on session_end leaves the estimate of the prompt in charge.
        events = [_prompt(800_000), _ev(EventType.SESSION_END, input_tokens=5_000)]
        self.assertEqual(
            self._run(events), [(1, _saturation(1, "~200,003", "100% of 200,000"))],
        )

    def test_threshold_is_inclusive(self):
        for tokens, lines in ((150_000, []), (159_999, []), (160_000, [1])):
            with self.subTest(tokens=tokens):
                events = [_usage(model=SONNET, input_tokens=tokens)]
                self.assertEqual(self._lines(events), lines)

    def test_uses_the_window_of_each_model(self):
        cache = {
            "input_tokens": 2,
            "cache_read_input_tokens": 849_998,
            "cache_creation_input_tokens": 0,
        }
        cases = (
            ("gpt-4o", {"prompt_tokens": 110_000}, "110,000", "86% of 128,000"),
            (OPUS, {"usage": cache}, "850,000", "85% of 1,000,000"),
            ("my-model", {"input_tokens": 170_000}, "170,000", "85% of 200,000"),
        )
        for model, usage, tokens, share in cases:
            with self.subTest(model=model):
                events = [_usage(EventType.ASSISTANT_RESPONSE, model=model, **usage)]
                self.assertEqual(self._run(events), [(1, _saturation(1, tokens, share))])
        self.assertEqual(self._run([_usage(model=OPUS, input_tokens=790_000)]), [])

    def test_recorded_window_wins(self):
        for key in WINDOW_KEYS:
            with self.subTest(key=key):
                window = {key: 1_000_000}
                self.assertEqual(
                    self._run([_usage(model=SONNET, input_tokens=190_000, **window)]),
                    [],
                )
                self.assertEqual(
                    self._run([_usage(model=SONNET, input_tokens=850_000, **window)]),
                    [(1, _saturation(1, "850,000", "85% of 1,000,000"))],
                )

    def test_recorded_counts_replace_the_estimate(self):
        # The estimate of the prompt alone would reach 100% of 200,000.
        events = [
            _prompt(800_000),
            _ev(EventType.LLM_REQUEST, model=SONNET),
            _usage(model=SONNET, input_tokens=100_000),
        ]
        self.assertEqual(self._run(events), [])

    def test_reports_the_first_count_to_reach_the_threshold(self):
        events = [
            _usage(model=SONNET, input_tokens=tokens)
            for tokens in (100_000, 170_000, 175_000)
        ]
        self.assertEqual(
            self._run(events), [(2, _saturation(2, "170,000", "85% of 200,000"))],
        )

    def test_measures_each_count_against_its_own_model_window(self):
        events = [
            _usage(model=SONNET, input_tokens=100_000),
            _usage(model=OPUS, input_tokens=190_000),
        ]
        self.assertEqual(self._run(events), [])
        events = [
            _usage(model=SONNET, input_tokens=170_000),
            _usage(model=OPUS, input_tokens=100_000),
        ]
        self.assertEqual(
            self._run(events), [(1, _saturation(1, "170,000", "85% of 200,000"))],
        )

    def test_estimate_uses_the_window_of_the_first_model_event_naming_a_model(self):
        opus = _ev(EventType.LLM_REQUEST, model=OPUS)
        prompts = [_prompt(700_000) for _ in range(5)]
        # Each prompt is about 175,003 tokens and the request about 7.
        with self.subTest("model first"):
            self.assertEqual(
                self._run([opus] + prompts),
                [(6, _saturation(6, "~875,022", "88% of 1,000,000"))],
            )
        with self.subTest("model last"):
            self.assertEqual(
                self._run(prompts + [opus]),
                [(5, _saturation(5, "~875,015", "88% of 1,000,000"))],
            )

    def test_estimate_skips_a_model_event_with_no_model_or_window(self):
        opus = _ev(EventType.LLM_REQUEST, model=OPUS)
        for data in ({"model": ""}, {"context_window": "large"}, {"context_window": -1}):
            with self.subTest(data=data):
                events = [_ev(EventType.LLM_REQUEST, **data), opus, _prompt(800_000)]
                self.assertEqual(self._run(events), [])

    def test_estimate_uses_the_first_of_two_model_windows(self):
        events = [
            _ev(EventType.LLM_REQUEST, model=SONNET),
            _ev(EventType.LLM_REQUEST, model=OPUS),
            _prompt(800_000),
        ]
        self.assertEqual(
            self._run(events), [(3, _saturation(3, "~200,017", "100% of 200,000"))],
        )

    def test_estimate_reads_each_model_key_and_recorded_window(self):
        cases = [{key: OPUS} for key in ("model", "model_id", "modelId")]
        cases += [{key: 1_000_000} for key in WINDOW_KEYS]
        for data in cases:
            with self.subTest(data=data):
                events = [_ev(EventType.LLM_REQUEST, **data), _prompt(800_000)]
                self.assertEqual(self._run(events), [])

    def test_estimate_ignores_a_model_outside_model_events(self):
        events = [_ev(EventType.SESSION_START, model=OPUS), _prompt(800_000)]
        self.assertEqual(
            self._run(events), [(2, _saturation(2, "~200,003", "100% of 200,000"))],
        )

    def test_threshold_compares_the_share(self):
        # 200,000 * 0.55 is 110000.00000000001 as a float, so 110,000 tokens
        # missed a threshold of 0.55 when the window was multiplied.
        self.assertEqual(
            self._run([_prompt(439_986)], threshold=0.55),
            [(1, _saturation(1, "~110,000", "55% of 200,000", threshold="55%"))],
        )
        self.assertEqual(self._lines([_prompt(439_982)], threshold=0.55), [])
        self.assertEqual(
            self._lines([_usage(model=SONNET, input_tokens=110_000)], threshold=0.55),
            [1],
        )

    def test_count_too_large_for_a_float_reads_as_missing(self):
        # float() takes ints up to 2**1024 - 2**970 - 1 and rounds them down.
        largest = 2**1024 - 2**970 - 1
        nines = int("9" * 4300)
        usages = {
            "10**309": {"input_tokens": 10**309},
            "one past the largest": {"input_tokens": largest + 1},
            "sum past the largest": {
                "input_tokens": 10**308, "cache_read_input_tokens": 10**308,
            },
            "4,301 digits": {"input_tokens": nines, "cache_read_input_tokens": nines},
        }
        for name, usage in usages.items():
            with self.subTest(name):
                huge = _usage(model=SONNET, **usage)
                self.assertEqual(self._run([huge]), [])
                self.assertEqual(
                    self._run([huge, _usage(model=SONNET, input_tokens=190_000)]),
                    [(2, _saturation(2, "190,000", "95% of 200,000"))],
                )
                # With no other count, the rule estimates the prompt.
                self.assertEqual(
                    self._run([huge, _prompt(800_000)]),
                    [(2, _saturation(2, "~200,003", "100% of 200,000"))],
                )
        self.assertEqual(self._lines([_usage(model=SONNET, input_tokens=largest)]), [1])

    def test_window_too_large_for_a_float_gives_no_finding(self):
        events = [_usage(model=SONNET, input_tokens=190_000, context_window=10**400)]
        self.assertEqual(self._run(events), [])
        events = [_ev(EventType.LLM_REQUEST, context_window=10**400), _prompt(800_000)]
        self.assertEqual(self._run(events), [])

    def test_check_covers_model_event_data_while_the_rule_is_enabled(self):
        config = {k: dict(v) for k, v in DEFAULT_CONFIG.items()}
        config["post-compaction-regression"]["enabled"] = False
        without_rule = {k: dict(v) for k, v in config.items()}
        without_rule["context-saturation"]["enabled"] = False
        # unread-pass-claim reads assistant_response data too.
        without_rule["unread-pass-claim"]["enabled"] = False
        for event_type in MODEL_EVENT_TYPES:
            with self.subTest(event_type=event_type.value):
                bad = TraceEvent(
                    event_type=event_type, timestamp=1.0, session_id="s1", data=[1, 2],
                )
                store, sid = _make_store_with_events(
                    [_tool_call("Write", file_path="a.py"), bad, _session_end()],
                )
                with self.assertRaises(NonObjectEventDataError):
                    lint_session(store, sid, config=config)
                report = lint_session(store, sid, config=without_rule)
                self.assertEqual((report.findings, report.rule_errors), ([], []))
        # No enabled rule reads decision data, so array data there is fine.
        decision = TraceEvent(
            event_type=EventType.DECISION, timestamp=1.0, session_id="s1", data=[1, 2],
        )
        store, sid = _make_store_with_events(
            [_tool_call("Write", file_path="a.py"), decision, _session_end()],
        )
        report = lint_session(store, sid, config=config)
        self.assertEqual((report.findings, report.rule_errors), ([], []))


# ---------------------------------------------------------------------------
# Rule: redundant-read
# ---------------------------------------------------------------------------

class TestRuleRedundantRead(unittest.TestCase):
    def _cfg(self, threshold=3):
        return {"enabled": True, "level": LintLevel.INFO, "threshold": threshold}

    def test_triggers_on_repeated_reads(self):
        events = [
            _tool_call("Read", file_path="README.md"),
            _tool_call("Read", file_path="README.md"),
            _tool_call("Read", file_path="README.md"),
        ]
        results = _rule_redundant_read(events, self._cfg())
        self.assertEqual(len(results), 1)
        self.assertIn("README.md", results[0].message)
        self.assertIn("3", results[0].message)

    def test_no_trigger_below_threshold(self):
        events = [
            _tool_call("Read", file_path="README.md"),
            _tool_call("Read", file_path="README.md"),
        ]
        results = _rule_redundant_read(events, self._cfg())
        self.assertEqual(results, [])

    def test_different_files_not_counted_together(self):
        events = [
            _tool_call("Read", file_path="a.py"),
            _tool_call("Read", file_path="b.py"),
            _tool_call("Read", file_path="c.py"),
        ]
        results = _rule_redundant_read(events, self._cfg())
        self.assertEqual(results, [])

    def test_multiple_files_each_reported(self):
        events = (
            [_tool_call("Read", file_path="a.py")] * 3
            + [_tool_call("Read", file_path="b.py")] * 3
        )
        results = _rule_redundant_read(events, self._cfg())
        self.assertEqual(len(results), 2)


# ---------------------------------------------------------------------------
# Rule: error-retry-loop
# ---------------------------------------------------------------------------

class TestRuleErrorRetryLoop(unittest.TestCase):
    def _cfg(self, threshold=3):
        return {"enabled": True, "level": LintLevel.WARN, "threshold": threshold}

    def test_triggers_on_repeated_errors(self):
        events = [
            _tool_call("Bash"),
            _error("exit 1"),
            _tool_call("Bash"),
            _error("exit 1"),
            _tool_call("Bash"),
            _error("exit 1"),
        ]
        results = _rule_error_retry_loop(events, self._cfg())
        self.assertEqual(len(results), 1)
        self.assertIn("Bash", results[0].message)

    def test_no_trigger_below_threshold(self):
        events = [
            _tool_call("Bash"),
            _error("exit 1"),
            _tool_call("Bash"),
            _error("exit 1"),
        ]
        results = _rule_error_retry_loop(events, self._cfg())
        self.assertEqual(results, [])

    def test_tool_result_is_error_counts(self):
        events = [
            _tool_call("Write"),
            _tool_result(is_error=True),
            _tool_call("Write"),
            _tool_result(is_error=True),
            _tool_call("Write"),
            _tool_result(is_error=True),
        ]
        results = _rule_error_retry_loop(events, self._cfg())
        self.assertEqual(len(results), 1)

    def test_different_tools_counted_separately(self):
        events = [
            _tool_call("Bash"), _error(),
            _tool_call("Read"), _error(),
            _tool_call("Write"), _error(),
        ]
        results = _rule_error_retry_loop(events, self._cfg())
        self.assertEqual(results, [])


# ---------------------------------------------------------------------------
# Rule: no-output
# ---------------------------------------------------------------------------

class TestRuleNoOutput(unittest.TestCase):
    def _cfg(self):
        return {"enabled": True, "level": LintLevel.WARN}

    def test_triggers_when_no_writes(self):
        events = [_tool_call("Read", file_path="a.py"), _session_end()]
        results = _rule_no_output(events, self._cfg())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].level, LintLevel.WARN)

    def test_no_trigger_with_write_tool(self):
        events = [_tool_call("Write", file_path="out.py"), _session_end()]
        results = _rule_no_output(events, self._cfg())
        self.assertEqual(results, [])

    def test_no_trigger_with_edit_tool(self):
        events = [_tool_call("edit", file_path="a.py"), _session_end()]
        results = _rule_no_output(events, self._cfg())
        self.assertEqual(results, [])

    def test_a_text_editor_view_is_no_output(self):
        for name in ("str_replace_based_edit_tool", "Str_Replace_Based_Edit_Tool"):
            with self.subTest(name=name):
                view = _tool_call(name, command="view", path="a.py")
                self.assertEqual(len(_rule_no_output([view, _session_end()], self._cfg())), 1)
                for command in ("create", "str_replace", "insert", "undo_edit", "rename"):
                    write = _tool_call(name, command=command, path="a.py")
                    self.assertEqual(_rule_no_output([view, write, _session_end()], self._cfg()), [])

    def test_every_write_tool_is_output(self):
        for name, arguments in listed_write_calls("src/a.py"):
            with self.subTest(name=name):
                call = _ev(EventType.TOOL_CALL, tool_name=name, arguments=arguments)
                self.assertEqual(_rule_no_output([call, _session_end()], self._cfg()), [])

    def test_a_patch_is_output_unless_its_result_says_it_failed(self):
        arguments = {"command": patch_text(("Update", "a.py"))}
        patch_call = TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1.0, event_id="c1",
                                data={"tool_name": "apply_patch", "arguments": arguments})

        def result(event_type=EventType.TOOL_RESULT, **data):
            return TraceEvent(event_type=event_type, timestamp=2.0, parent_id="c1", data=data)

        for outcome in ([], [result(exit_code=0)], [result(output="Success")]):
            with self.subTest(result=[event.data for event in outcome]):
                self.assertEqual(_rule_no_output([patch_call, *outcome, _session_end()], self._cfg()), [])
        for outcome in ([result(is_error=True)], [result(EventType.ERROR, error="no match")]):
            with self.subTest(result=[(event.event_type.value, event.data) for event in outcome]):
                self.assertEqual(len(_rule_no_output([patch_call, *outcome, _session_end()], self._cfg())), 1)

    def test_a_patch_result_whose_data_is_not_an_object_refuses_the_session(self):
        arguments = {"command": patch_text(("Update", "a.py"))}
        only_no_output = {name: {"enabled": name == "no-output"} for name in DEFAULT_CONFIG}
        for event_type in (EventType.TOOL_RESULT, EventType.ERROR):
            with self.subTest(event_type=event_type.value):
                events = [
                    TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1.0, event_id="c1",
                               data={"tool_name": "apply_patch", "arguments": arguments}),
                    TraceEvent(event_type=event_type, timestamp=2.0, parent_id="c1", data=["ok"]),
                    _session_end(),
                ]
                store, session_id = _make_store_with_events(events)
                with self.assertRaises(NonObjectEventDataError):
                    lint_session(store, session_id, only_no_output)

    def test_no_trigger_without_session_end(self):
        # Session still in progress — don't flag
        events = [_tool_call("Read", file_path="a.py")]
        results = _rule_no_output(events, self._cfg())
        self.assertEqual(results, [])

    def test_file_write_event_counts(self):
        events = [
            _ev(EventType.FILE_WRITE, path="out.txt"),
            _session_end(),
        ]
        results = _rule_no_output(events, self._cfg())
        self.assertEqual(results, [])

    def test_no_trigger_when_resumed_after_end(self):
        events = [
            _ev(EventType.SESSION_START),
            _tool_call("Read", file_path="a.py"),
            _session_end(),
            _ev(EventType.SESSION_START, source="resume"),
            _tool_call("Read", file_path="b.py"),
        ]
        results = _rule_no_output(events, self._cfg())
        self.assertEqual(results, [])

    def test_triggers_when_ended_again_after_resume(self):
        events = [
            _ev(EventType.SESSION_START),
            _session_end(),
            _ev(EventType.SESSION_START, source="resume"),
            _tool_call("Read", file_path="a.py"),
            _session_end(),
        ]
        results = _rule_no_output(events, self._cfg())
        self.assertEqual(len(results), 1)


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

class TestCompactionRuleRegistration(unittest.TestCase):
    def test_post_compaction_regression_is_enabled_and_registered(self):
        from agent_trace import lint as lint_module

        config = DEFAULT_CONFIG["post-compaction-regression"]
        self.assertTrue(config["enabled"])
        self.assertEqual(config["level"], LintLevel.WARN)
        self.assertIn("post-compaction-regression", lint_module._RULES)


class TestLoadConfig(unittest.TestCase):
    def test_defaults_returned_when_no_file(self):
        config = _load_config(None)
        self.assertIn("tool-loop", config)
        self.assertTrue(config["tool-loop"]["enabled"])

    def test_override_from_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump({"tool-loop": {"threshold": 99}}, f)
            path = f.name
        config = _load_config(path)
        self.assertEqual(config["tool-loop"]["threshold"], 99)
        # Other defaults preserved
        self.assertTrue(config["tool-loop"]["enabled"])

    def test_disable_rule_via_config(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump({"tool-loop": {"enabled": False}}, f)
            path = f.name
        config = _load_config(path)
        self.assertFalse(config["tool-loop"]["enabled"])

    def test_bad_config_file_falls_back_to_defaults(self):
        config = _load_config("/nonexistent/path.json")
        self.assertIn("tool-loop", config)


# ---------------------------------------------------------------------------
# lint_session integration
# ---------------------------------------------------------------------------

class TestLintSession(unittest.TestCase):
    def test_clean_session_no_findings(self):
        events = [
            _tool_call("Read", file_path="a.py"),
            _tool_call("Write", file_path="b.py"),
            _session_end(),
        ]
        store, sid = _make_store_with_events(events)
        report = lint_session(store, sid)
        self.assertIsInstance(report, LintReport)
        self.assertEqual(report.session_id, sid)
        # no-output should not fire (Write present), no loops
        self.assertEqual(report.errors, 0)
        self.assertEqual(report.warnings, 0)

    def test_tool_loop_detected(self):
        events = [_tool_call("Bash")] * 7 + [_session_end()]
        store, sid = _make_store_with_events(events)
        report = lint_session(store, sid)
        rules_fired = {f.rule for f in report.findings}
        self.assertIn("tool-loop", rules_fired)

    def test_no_output_detected(self):
        events = [_tool_call("Read", file_path="a.py"), _session_end()]
        store, sid = _make_store_with_events(events)
        report = lint_session(store, sid)
        rules_fired = {f.rule for f in report.findings}
        self.assertIn("no-output", rules_fired)

    def test_disabled_rule_not_run(self):
        events = [_tool_call("Bash")] * 7 + [_session_end()]
        store, sid = _make_store_with_events(events)
        config = {k: dict(v) for k, v in DEFAULT_CONFIG.items()}
        config["tool-loop"]["enabled"] = False
        report = lint_session(store, sid, config=config)
        rules_fired = {f.rule for f in report.findings}
        self.assertNotIn("tool-loop", rules_fired)

    def test_rule_failure_does_not_prevent_others(self):
        """A rule that raises must not stop other rules from running."""
        from agent_trace import lint as lint_mod
        original = lint_mod._RULES.get("tool-loop")
        try:
            lint_mod._RULES["tool-loop"] = lambda events, cfg: (_ for _ in ()).throw(RuntimeError("boom"))
            events = [_tool_call("Read", file_path="a.py"), _session_end()]
            store, sid = _make_store_with_events(events)
            report = lint_session(store, sid)
            # no-output should still fire
            rules_fired = {f.rule for f in report.findings}
            self.assertIn("no-output", rules_fired)
            self.assertEqual(report.rule_errors, [RuleError("tool-loop", "RuntimeError", "boom")])
        finally:
            if original:
                lint_mod._RULES["tool-loop"] = original

    def test_wrong_field_types_read_as_absent(self):
        # As in the event_data readers, a non-string path or a non-bool
        # is_error is ignored rather than counted.
        reads = [_ev(EventType.FILE_READ, path=["a.py"]) for _ in range(5)]
        reads += [_tool_call("Read", file_path={"nested": "a.py"}) for _ in range(5)]
        self.assertEqual(
            _rule_redundant_read(reads, dict(DEFAULT_CONFIG["redundant-read"])), [],
        )
        retries = []
        for _ in range(5):
            retries += [_tool_call("Bash"), _ev(EventType.TOOL_RESULT, is_error="false")]
        self.assertEqual(
            _rule_error_retry_loop(retries, dict(DEFAULT_CONFIG["error-retry-loop"])), [],
        )

    def test_check_covers_only_event_types_the_enabled_rules_read(self):
        decision = TraceEvent(
            event_type=EventType.DECISION, timestamp=1.0, session_id="s1", data="text",
        )
        store, sid = _make_store_with_events(
            [_tool_call("Write", file_path="a.py"), decision, _session_end()],
        )
        with self.assertRaises(NonObjectEventDataError):
            lint_session(store, sid)
        # post-compaction-regression reads every event; without it no rule
        # reads decision data.
        config = {k: dict(v) for k, v in DEFAULT_CONFIG.items()}
        config["post-compaction-regression"]["enabled"] = False
        report = lint_session(store, sid, config=config)
        self.assertEqual((report.findings, report.rule_errors), ([], []))


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

class TestFormatReport(unittest.TestCase):
    def test_clean_report_message(self):
        import io
        report = LintReport(session_id="abc123", findings=[])
        out = io.StringIO()
        format_report(report, out)
        self.assertIn("No issues found", out.getvalue())

    def test_findings_printed(self):
        import io
        report = LintReport(session_id="abc123", findings=[
            LintResult(rule="tool-loop", level=LintLevel.WARN, message="Bash looped"),
            LintResult(rule="no-output", level=LintLevel.WARN, message="No writes"),
        ])
        out = io.StringIO()
        format_report(report, out)
        text = out.getvalue()
        self.assertIn("tool-loop", text)
        self.assertIn("no-output", text)
        self.assertIn("WARN", text)

    def test_json_format(self):
        report = LintReport(session_id="abc123", findings=[
            LintResult(rule="tool-loop", level=LintLevel.ERROR, message="loop"),
        ])
        data = json.loads(format_report_json(report))
        self.assertEqual(data["session_id"], "abc123")
        self.assertEqual(data["errors"], 1)
        self.assertEqual(len(data["findings"]), 1)
        self.assertEqual(data["findings"][0]["rule"], "tool-loop")


# ---------------------------------------------------------------------------
# CLI: cmd_lint
# ---------------------------------------------------------------------------

class TestCmdLint(unittest.TestCase):
    def _make_args(self, store_dir, session_id=None, strict=False,
                   fmt="text", lint_all=False, since=None, config=None):
        import argparse
        args = argparse.Namespace()
        args.trace_dir = store_dir
        args.session_id = session_id
        args.strict = strict
        args.format = fmt
        args.all = lint_all
        args.since = since
        args.config = config
        return args

    def test_returns_0_on_clean_session(self):
        events = [_tool_call("Write", file_path="a.py"), _session_end()]
        store, sid = _make_store_with_events(events)
        args = self._make_args(store.base_dir, session_id=sid)
        result = cmd_lint(args)
        self.assertEqual(result, 0)

    def test_returns_1_on_error_finding(self):
        # Budget proximity triggers ERROR when budget is tiny
        start = TraceEvent(
            event_type=EventType.SESSION_START,
            timestamp=1.0,
            session_id="s1",
            data={"budget_dollars": 0.000001},
        )
        events = [start] + [_llm_request()] * 100 + [_session_end()]
        store, sid = _make_store_with_events(events)
        args = self._make_args(store.base_dir, session_id=sid)
        result = cmd_lint(args)
        self.assertEqual(result, 1)

    def test_strict_returns_1_on_warning(self):
        events = [_tool_call("Bash")] * 7 + [_session_end()]
        store, sid = _make_store_with_events(events)
        args = self._make_args(store.base_dir, session_id=sid, strict=True)
        result = cmd_lint(args)
        self.assertEqual(result, 1)

    def test_non_strict_returns_0_on_warning_only(self):
        # Only warnings (tool-loop), no errors
        events = [_tool_call("Bash")] * 7 + [_tool_call("Write", file_path="a.py"), _session_end()]
        store, sid = _make_store_with_events(events)
        args = self._make_args(store.base_dir, session_id=sid, strict=False)
        result = cmd_lint(args)
        self.assertEqual(result, 0)

    def test_json_format_output(self):
        import io
        from unittest.mock import patch
        events = [_tool_call("Bash")] * 7 + [_session_end()]
        store, sid = _make_store_with_events(events)
        args = self._make_args(store.base_dir, session_id=sid, fmt="json")
        captured = io.StringIO()
        with patch("sys.stdout", captured):
            cmd_lint(args)
        data = json.loads(captured.getvalue())
        self.assertIn("findings", data)
        self.assertIn("session_id", data)

    def test_all_flag_lints_multiple_sessions(self):
        tmp = tempfile.mkdtemp()
        store = TraceStore(Path(tmp))
        for _ in range(3):
            meta = SessionMeta(agent_name="test", command="test")
            sp = store.create_session(meta)
            sid = sp.name
            e = TraceEvent(event_type=EventType.SESSION_END, timestamp=1.0,
                           session_id=sid, data={})
            store.append_event(sid, e)
        args = self._make_args(store.base_dir, lint_all=True)
        result = cmd_lint(args)
        self.assertIn(result, (0, 1))  # just verify it runs without crash

    def test_missing_session_returns_1(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        store = TraceStore(Path(tmp))
        args = self._make_args(store.base_dir, session_id="nonexistent")
        result = cmd_lint(args)
        self.assertEqual(result, 1)

    @staticmethod
    def _non_object_session(store: TraceStore | None = None) -> tuple[TraceStore, str]:
        events = [
            TraceEvent(event_type=event_type, timestamp=1.0, session_id="s1", data=data)
            for event_type, data in (
                (EventType.SESSION_START, {}),
                (EventType.TOOL_CALL, "just a string"),
                (EventType.TOOL_RESULT, ["a", "b"]),
                (EventType.ERROR, None),
                (EventType.SESSION_END, {}),
            )
        ]
        if store is None:
            store, sid = _make_store_with_events(events)
        else:
            sid = store.create_session(SessionMeta(agent_name="test", command="test")).name
            for event in events:
                event.session_id = sid
                store.append_event(sid, event)
        # append_event stores None data as an empty object; store null as
        # older collectors did.
        path = Path(store.base_dir) / sid / "events.ndjson"
        lines = path.read_text(encoding="utf-8").splitlines()
        error = json.loads(lines[3])
        error["data"] = None
        lines[3] = json.dumps(error, separators=(",", ":"))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return store, sid

    def _run(self, args) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = _run_handler(args, cmd_lint)
        return code, out.getvalue(), err.getvalue()

    def test_non_object_data_is_refused_like_other_commands(self):
        store, sid = self._non_object_session()
        for options in ({}, {"strict": True}, {"fmt": "json"}):
            with self.subTest(**options):
                result = self._run(self._make_args(store.base_dir, session_id=sid, **options))
                self.assertEqual(result, (
                    1,
                    "",
                    "Error: session event data must be an object: event 2 of 5 "
                    "(tool_call) has string data; 2 more events have non-object data\n",
                ))

    def test_all_reports_other_sessions_and_names_the_refused_one(self):
        store, good = _make_store_with_events(
            [_tool_call("Write", file_path="a.py"), _session_end()],
        )
        _, bad = self._non_object_session(store)
        error = (
            f"Error: session {bad} event data must be an object: event 2 of 5 "
            "(tool_call) has string data; 2 more events have non-object data\n"
        )
        code, out, err = self._run(self._make_args(store.base_dir, lint_all=True))
        self.assertEqual((code, err), (1, error))
        self.assertIn(f"Session {good[:12]}", out)
        self.assertIn(f"No issues found in session {good[:12]}", out)
        self.assertNotIn(bad[:12], out)

        code, out, err = self._run(self._make_args(store.base_dir, lint_all=True, fmt="json"))
        self.assertEqual((code, err), (1, error))
        self.assertEqual([report["session_id"] for report in json.loads(out)], [good])

    def test_all_reports_other_sessions_and_names_a_session_the_store_refuses(self):
        for name, lines, reason in (
            ("mismatch", [event_line(), event_line(session_id=OTHER_SESSION)],
             "event session ID does not match its directory"),
            ("unreadable", [event_line(), '{"timestamp": 1.0}'],
             "line 2 of events.ndjson has no event_type"),
        ):
            with self.subTest(name):
                store, good = _make_store_with_events(
                    [_tool_call("Write", file_path="a.py"), _session_end()],
                )
                bad = write_session_lines(store, lines)
                code, out, err = self._run(self._make_args(store.base_dir, lint_all=True))
                self.assertEqual(
                    (code, err), (1, f"Error: cannot read session {bad}: {reason}\n")
                )
                self.assertIn(f"No issues found in session {good[:12]}", out)
                self.assertNotIn(bad[:12], out)
                self.assertNotIn(OTHER_SESSION, out + err)

    def test_rule_that_raises_is_not_reported_as_clean(self):
        def broken(events, cfg):
            raise RuntimeError("boom")

        store, sid = _make_store_with_events(
            [_tool_call("Write", file_path="a.py"), _session_end()],
        )
        with patch.dict("agent_trace.lint._RULES", {"no-output": broken}):
            code, out, err = self._run(self._make_args(store.base_dir, session_id=sid))
            self.assertEqual((code, err), (1, ""))
            self.assertNotIn("No issues found", out)
            self.assertIn(f"Could not run 1 rule(s) in session {sid[:12]}", out)
            self.assertIn("FAILED no-output", out)
            self.assertIn("RuntimeError: boom", out)

            code, out, err = self._run(
                self._make_args(store.base_dir, session_id=sid, fmt="json"),
            )
        self.assertEqual((code, err), (1, ""))
        data = json.loads(out)
        self.assertEqual(data["findings"], [])
        self.assertEqual(
            data["rule_errors"],
            [{"rule": "no-output", "error_type": "RuntimeError", "message": "boom"}],
        )


class TestParseSince(unittest.TestCase):
    def test_durations_and_utc_iso_dates(self):
        from datetime import datetime, timezone
        from agent_trace.lint import _parse_since

        now = 1_765_000_000.0
        with patch("time.time", return_value=now):
            for value, expected_delta in (
                ("7d", 7 * 86400),
                ("7D", 7 * 86400),
                (" 24H ", 24 * 3600),
                ("0.5d", 0.5 * 86400),
                ("15m", 15 * 60),
                ("30s", 30),
            ):
                with self.subTest(value=value):
                    self.assertEqual(_parse_since(value), now - expected_delta)

        expected_iso = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc).timestamp()
        for value in (
            "2026-12-05T12:00:00Z",
            "2026-12-05t12:00:00z",
            "2026-12-05T12:00:00",
            "2026-12-05T12:00:00+00:00",
        ):
            with self.subTest(value=value):
                self.assertEqual(_parse_since(value), expected_iso)

        self.assertEqual(
            _parse_since("2026-12-05"),
            datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc).timestamp(),
        )

    def test_naive_iso_is_utc_away_from_utc(self):
        from datetime import datetime, timezone
        from agent_trace.lint import _parse_since

        try:
            from test_models import use_time_zone
        except ImportError:
            from tests.test_models import use_time_zone

        use_time_zone(self, "<-12>12")
        self.assertEqual(
            _parse_since("2026-12-05T12:00:00"),
            datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc).timestamp(),
        )
        self.assertEqual(
            _parse_since("2026-12-05"),
            datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc).timestamp(),
        )

    def test_invalid_values_raise_value_error(self):
        from agent_trace.lint import _parse_since

        for bad in (
            "", "   ", "d", "xd", "bogus", "infd", "nand", "-5d",
            "1e2d", "3M", "7\u017f", "\u0661d", "1" + "0" * 400 + "d", "2026-13-01",
        ):
            with self.subTest(bad=bad[:16]):
                with self.assertRaises(ValueError):
                    _parse_since(bad)

    def test_cli_commands_report_invalid_since_without_traceback(self):
        import argparse
        import io
        from contextlib import redirect_stderr
        from agent_trace.config_watch import cmd_config_watch
        from agent_trace.lint import cmd_lint

        with tempfile.TemporaryDirectory() as tmp:
            lint_args = argparse.Namespace(
                trace_dir=tmp, config=None, strict=False, format="text",
                all=True, since="infd", session_id=None,
            )
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cmd_lint(lint_args)
            self.assertEqual(rc, 1)
            self.assertEqual(err.getvalue(), "Error: Cannot parse --since value: 'infd'\n")

            watch_args = argparse.Namespace(
                trace_dir=tmp, config_watch_command="affected", since="bogus",
                format="text",
            )
            err2 = io.StringIO()
            with redirect_stderr(err2):
                rc2 = cmd_config_watch(watch_args)
            self.assertEqual(rc2, 1)
            self.assertEqual(err2.getvalue(), "Error: Cannot parse --since value: 'bogus'\n")


if __name__ == "__main__":
    unittest.main()
