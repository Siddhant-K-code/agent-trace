"""Tests for Langfuse and OTLP metrics export."""

import base64
import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent_trace.cli import _run_handler, build_parser, cmd_export
from agent_trace.langfuse_export import (
    EvalScore,
    LangfuseConfig,
    OtlpMetricsConfig,
    _events_to_langfuse_observations,
    _iso,
    _lf_post,
    _load_eval_scores,
    _otlp_gauge,
    _scores_to_langfuse,
    _session_metrics,
    _session_to_langfuse_trace,
    export_metrics_to_otlp,
    export_session_to_langfuse,
    langfuse_data_indexes,
)
from agent_trace.cost import estimate_cost
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

try:
    from test_cost import _codex_events
except ImportError:  # pragma: no cover - package-style test discovery
    from tests.test_cost import _codex_events

try:
    from _redirect_servers import ALL_REDIRECTS, REDIRECT_NOTE, RedirectServers, post_opener
except ImportError:
    from tests._redirect_servers import ALL_REDIRECTS, REDIRECT_NOTE, RedirectServers, post_opener

_OPENER = "agent_trace.langfuse_export.no_redirect_opener"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_store(tmp: str) -> TraceStore:
    return TraceStore(tmp)


def _add_session(
    store: TraceStore,
    session_id: str,
    events: list[TraceEvent] | None = None,
    started_at: float | None = None,
    total_tokens: int = 1000,
    total_duration_ms: float = 60_000,
) -> SessionMeta:
    ts = started_at or time.time()
    meta = SessionMeta(
        session_id=session_id,
        started_at=ts,
        ended_at=ts + 60,
        agent_name="test-agent",
        total_tokens=total_tokens,
        total_duration_ms=total_duration_ms,
    )
    store.create_session(meta)
    for ev in (events or []):
        store.append_event(session_id, ev)
    return meta


def _write_eval_json(store: TraceStore, session_id: str, results: list[dict]) -> None:
    path = store.base_dir / session_id / "eval.json"
    path.write_text(json.dumps({"results": results}))


def _tool_call(name: str, ts: float = 0.0, event_id: str = "tc1") -> TraceEvent:
    return TraceEvent(
        event_type=EventType.TOOL_CALL,
        timestamp=ts,
        event_id=event_id,
        data={"tool_name": name, "arguments": {"path": "src/a.py"}},
    )


def _tool_result(name: str, ts: float = 1.0, parent_id: str = "tc1") -> TraceEvent:
    return TraceEvent(
        event_type=EventType.TOOL_RESULT,
        timestamp=ts,
        parent_id=parent_id,
        data={"tool_name": name, "result": "ok"},
    )


def _llm_req(ts: float = 0.0, event_id: str = "lr1") -> TraceEvent:
    return TraceEvent(
        event_type=EventType.LLM_REQUEST,
        timestamp=ts,
        event_id=event_id,
        data={"model": "claude-3", "input_tokens": 100},
    )


def _llm_resp(ts: float = 1.0, parent_id: str = "lr1") -> TraceEvent:
    return TraceEvent(
        event_type=EventType.LLM_RESPONSE,
        timestamp=ts,
        parent_id=parent_id,
        data={"output_tokens": 50, "text": "done"},
    )


def _error_ev(ts: float = 0.0) -> TraceEvent:
    return TraceEvent(
        event_type=EventType.ERROR,
        timestamp=ts,
        data={"message": "exit 1"},
    )


def _write_ev(path: str, ts: float = 0.0) -> TraceEvent:
    return TraceEvent(
        event_type=EventType.FILE_WRITE,
        timestamp=ts,
        data={"path": path},
    )


# ---------------------------------------------------------------------------
# LangfuseConfig
# ---------------------------------------------------------------------------

class TestLangfuseConfig(unittest.TestCase):
    def test_configured_true_when_keys_set(self):
        cfg = LangfuseConfig(public_key="pk", secret_key="sk")
        self.assertTrue(cfg.configured)

    def test_configured_false_when_keys_missing(self):
        cfg = LangfuseConfig()
        self.assertFalse(cfg.configured)

    def test_auth_header_is_basic(self):
        cfg = LangfuseConfig(public_key="pk", secret_key="sk")
        self.assertTrue(cfg.auth_header.startswith("Basic "))
        decoded = base64.b64decode(cfg.auth_header[6:]).decode()
        self.assertEqual(decoded, "pk:sk")


# ---------------------------------------------------------------------------
# Eval score loading
# ---------------------------------------------------------------------------

class TestLoadEvalScores(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = _make_store(self.tmp)

    def test_no_eval_json_returns_empty(self):
        _add_session(self.store, "s1")
        scores = _load_eval_scores(self.store, "s1")
        self.assertEqual(scores, [])

    def test_eval_json_parsed(self):
        _add_session(self.store, "s2")
        _write_eval_json(self.store, "s2", [
            {"scorer": "no_errors", "score": 1.0, "threshold": 1.0, "passed": True},
            {"scorer": "cost_under", "score": 0.8, "threshold": 0.9, "passed": False},
        ])
        scores = _load_eval_scores(self.store, "s2")
        self.assertEqual(len(scores), 2)
        self.assertEqual(scores[0].judge, "no_errors")
        self.assertEqual(scores[0].score, 1.0)
        self.assertTrue(scores[0].passed)
        self.assertFalse(scores[1].passed)

    def test_malformed_eval_json_returns_empty(self):
        _add_session(self.store, "s3")
        (self.store.base_dir / "s3" / "eval.json").write_text("not json")
        scores = _load_eval_scores(self.store, "s3")
        self.assertEqual(scores, [])


# ---------------------------------------------------------------------------
# Langfuse trace / observation building
# ---------------------------------------------------------------------------

class TestSessionToLangfuseTrace(unittest.TestCase):
    def test_trace_has_required_fields(self):
        meta = SessionMeta(
            session_id="abc123",
            started_at=1748000000.0,
            agent_name="claude",
            total_tokens=500,
        )
        body = _session_to_langfuse_trace(meta, [])
        self.assertEqual(body["id"], "abc123")
        self.assertIn("name", body)
        self.assertIn("timestamp", body)
        self.assertIn("metadata", body)

    def test_metadata_contains_token_count(self):
        meta = SessionMeta(session_id="x", started_at=time.time(), total_tokens=1234)
        body = _session_to_langfuse_trace(meta, [])
        self.assertEqual(body["metadata"]["total_tokens"], 1234)


class TestEventsToLangfuseObservations(unittest.TestCase):
    def test_tool_call_result_pair_becomes_span(self):
        events = [_tool_call("Bash", ts=0.0, event_id="tc1"), _tool_result("Bash", ts=1.0, parent_id="tc1")]
        obs = _events_to_langfuse_observations("sess1", events)
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["type"], "SPAN")
        self.assertIn("tool/Bash", obs[0]["name"])

    def test_llm_request_response_pair_becomes_generation(self):
        events = [_llm_req(ts=0.0, event_id="lr1"), _llm_resp(ts=1.0, parent_id="lr1")]
        obs = _events_to_langfuse_observations("sess1", events)
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["type"], "GENERATION")
        self.assertEqual(obs[0]["usage"]["input"], 100)
        self.assertEqual(obs[0]["usage"]["output"], 50)

    def test_parentless_llm_response_pairs_with_newest_open_request(self):
        # Matches the pairing.py LLM fallback, as OTLP and cost do.
        events = [
            _llm_req(ts=0.0, event_id="failed"),
            _llm_req(ts=2.0, event_id="ok"),
            _llm_resp(ts=3.0, parent_id=""),
        ]
        obs = _events_to_langfuse_observations("sess1", events)
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["startTime"], _iso(2.0))
        self.assertEqual(obs[0]["model"], "claude-3")
        self.assertEqual(obs[0]["usage"]["input"], 100)
        self.assertEqual(sorted(langfuse_data_indexes(events)), [1, 2])

    def test_unrequested_llm_response_exports_its_own_model_and_usage(self):
        # Codex records each model request only as an llm_response.
        events = [
            TraceEvent(
                event_type=EventType.LLM_RESPONSE,
                timestamp=1.0,
                data={"model": "gpt-5-codex", "status": "completed",
                      "input_tokens": 1200, "output_tokens": 10, "total_tokens": 1210},
            ),
            TraceEvent(
                event_type=EventType.LLM_RESPONSE,
                timestamp=2.0,
                data={"status": "completed", "input_tokens": 2500, "output_tokens": 30},
            ),
        ]
        obs = _events_to_langfuse_observations("sess1", events)
        self.assertEqual(
            [(o["model"], o["usage"]) for o in obs],
            [
                ("gpt-5-codex", {"input": 1200, "output": 10, "total": 1210}),
                (None, {"input": 2500, "output": 30, "total": 2530}),
            ],
        )

    def test_paired_response_keeps_request_model_and_input(self):
        req = _llm_req(ts=0.0, event_id="lr1")
        resp = TraceEvent(
            event_type=EventType.LLM_RESPONSE,
            timestamp=1.0,
            parent_id="lr1",
            data={"model": "other", "input_tokens": 999, "output_tokens": 50},
        )
        obs = _events_to_langfuse_observations("sess1", [req, resp])
        self.assertEqual(obs[0]["model"], "claude-3")
        self.assertEqual(obs[0]["usage"], {"input": 100, "output": 50, "total": 150})

    def test_parentless_tool_result_stays_unpaired(self):
        events = [_tool_call("Bash", ts=0.0, event_id="tc1"), _tool_result("Bash", ts=1.0, parent_id="")]
        obs = _events_to_langfuse_observations("sess1", events)
        self.assertEqual(obs[0]["startTime"], _iso(1.0))
        self.assertIsNone(obs[0]["input"])

    def test_error_ends_its_tool_call(self):
        error = _error_ev(ts=1.0)
        error.parent_id = "tc1"
        events = [
            _tool_call("Bash", ts=0.0, event_id="tc1"),
            error,
            _tool_result("Bash", ts=2.0, parent_id="tc1"),
        ]
        obs = _events_to_langfuse_observations("sess1", events)
        self.assertEqual(obs[0]["startTime"], _iso(2.0))
        self.assertIsNone(obs[0]["input"])
        self.assertEqual(langfuse_data_indexes(events), [2])

    def test_tool_result_does_not_pair_with_llm_request(self):
        events = [_llm_req(ts=0.0, event_id="lr1"), _tool_result("Bash", ts=1.0, parent_id="lr1")]
        obs = _events_to_langfuse_observations("sess1", events)
        self.assertIsNone(obs[0]["input"])
        self.assertEqual(langfuse_data_indexes(events), [1])

    def test_unmatched_tool_call_produces_no_observation(self):
        events = [_tool_call("Bash", ts=0.0, event_id="tc_orphan")]
        obs = _events_to_langfuse_observations("sess1", events)
        self.assertEqual(obs, [])

    def test_empty_events_returns_empty(self):
        obs = _events_to_langfuse_observations("sess1", [])
        self.assertEqual(obs, [])


class TestFailedModelRequestsInLangfuse(unittest.TestCase):
    """A failed or cancelled model request becomes an ERROR-level generation."""

    @staticmethod
    def _generation(**data) -> dict:
        response = TraceEvent(
            event_type=EventType.LLM_RESPONSE,
            timestamp=1.0,
            data={"model": "gpt-5-codex", **data},
        )
        (obs,) = _events_to_langfuse_observations("sess1", [response])
        return obs

    def test_failed_with_error_text(self):
        obs = self._generation(status="failed", error="synthetic failure", token_usage=None)
        self.assertEqual(obs["level"], "ERROR")
        self.assertEqual(obs["statusMessage"], "synthetic failure")
        self.assertEqual(obs["metadata"], {"error.type": "_OTHER"})
        self.assertEqual(obs["usage"], {"input": 0, "output": 0, "total": 0})

    def test_failed_without_error_text(self):
        obs = self._generation(status="failed", token_usage=None)
        self.assertEqual(obs["level"], "ERROR")
        self.assertEqual(obs["statusMessage"], "failed")
        self.assertEqual(obs["metadata"], {"error.type": "_OTHER"})

    def test_cancelled(self):
        obs = self._generation(status="cancelled", token_usage=None)
        self.assertEqual(obs["level"], "ERROR")
        self.assertEqual(obs["statusMessage"], "cancelled")
        self.assertEqual(obs["metadata"], {"error.type": "cancelled"})

    def test_error_object_supplies_type_and_message(self):
        obs = self._generation(
            status="failed", error={"message": "rate limited", "code": "rate_limit_exceeded"},
        )
        self.assertEqual(obs["statusMessage"], "rate limited")
        self.assertEqual(obs["metadata"], {"error.type": "rate_limit_exceeded"})

    def test_completed_has_no_level_or_status_message(self):
        obs = self._generation(status="completed", input_tokens=10, output_tokens=2)
        self.assertEqual(sorted(obs), [
            "endTime", "id", "input", "model", "name", "output", "startTime",
            "traceId", "type", "usage",
        ])

    def test_error_linked_to_request_is_a_failed_generation(self):
        request = _llm_req(ts=1.0, event_id="lr1")
        request.data["prompt"] = "hello"
        error = TraceEvent(
            event_type=EventType.ERROR,
            event_id="err1",
            parent_id="lr1",
            timestamp=1.5,
            data={"error": "Rate limit reached", "error_type": "RateLimitError"},
        )
        events = [request, error]
        (obs,) = _events_to_langfuse_observations("sess1", events)
        self.assertEqual(obs["id"], "err1")
        self.assertEqual(obs["type"], "GENERATION")
        self.assertEqual(obs["startTime"], _iso(1.0))
        self.assertEqual(obs["endTime"], _iso(1.5))
        self.assertEqual(obs["model"], "claude-3")
        self.assertEqual(obs["input"], "hello")
        self.assertEqual(obs["usage"], {"input": 100, "output": 0, "total": 100})
        self.assertEqual(obs["level"], "ERROR")
        self.assertEqual(obs["statusMessage"], "Rate limit reached")
        self.assertEqual(obs["metadata"], {"error.type": "RateLimitError"})
        self.assertEqual(sorted(langfuse_data_indexes(events)), [0, 1])

    def test_linked_error_ends_its_request(self):
        # A later parentless response must not pair with the failed request.
        events = [
            _llm_req(ts=0.0, event_id="lr1"),
            TraceEvent(event_type=EventType.ERROR, parent_id="lr1", timestamp=1.0,
                       data={"error": "boom"}),
            _llm_resp(ts=2.0, parent_id=""),
        ]
        failed, response = _events_to_langfuse_observations("sess1", events)
        self.assertEqual(failed["level"], "ERROR")
        self.assertEqual(response["startTime"], _iso(2.0))
        self.assertIsNone(response["input"])
        self.assertNotIn("level", response)

    def test_unlinked_error_is_not_exported(self):
        events = [_llm_req(ts=0.0, event_id="lr1"), _error_ev(ts=1.0)]
        self.assertEqual(_events_to_langfuse_observations("sess1", events), [])
        self.assertEqual(langfuse_data_indexes(events), [])


class TestScoresToLangfuse(unittest.TestCase):
    def test_scores_mapped_correctly(self):
        scores = [
            EvalScore(judge="no_errors", score=1.0, passed=True, threshold=1.0),
            EvalScore(judge="cost_under", score=0.7, passed=False, threshold=0.9),
        ]
        bodies = _scores_to_langfuse("sess1", scores)
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0]["name"], "no_errors")
        self.assertEqual(bodies[0]["value"], 1.0)
        self.assertEqual(bodies[0]["traceId"], "sess1")
        self.assertEqual(bodies[1]["name"], "cost_under")

    def test_empty_scores_returns_empty(self):
        self.assertEqual(_scores_to_langfuse("sess1", []), [])


# ---------------------------------------------------------------------------
# OTLP gauge building
# ---------------------------------------------------------------------------

class TestOtlpGauge(unittest.TestCase):
    def test_gauge_structure(self):
        g = _otlp_gauge("agent_strace.session.cost_usd", 0.042, {"session_id": "abc"}, 1748000000000)
        self.assertEqual(g["name"], "agent_strace.session.cost_usd")
        self.assertIn("gauge", g)
        dp = g["gauge"]["dataPoints"][0]
        self.assertAlmostEqual(dp["asDouble"], 0.042)
        self.assertEqual(dp["timeUnixNano"], "1748000000000")

    def test_attributes_encoded(self):
        g = _otlp_gauge("m", 1.0, {"k": "v"}, 0)
        attrs = g["gauge"]["dataPoints"][0]["attributes"]
        self.assertEqual(attrs[0]["key"], "k")
        self.assertEqual(attrs[0]["value"]["stringValue"], "v")


# ---------------------------------------------------------------------------
# Session metrics extraction
# ---------------------------------------------------------------------------

class TestSessionMetrics(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = _make_store(self.tmp)

    def test_cost_matches_cost_command(self):
        # meta.total_tokens alone was priced at a flat $3 per million.
        meta = _add_session(
            self.store, "s1", events=_codex_events("s1"), total_tokens=1_000_000
        )
        m = _session_metrics(self.store, meta)
        want = estimate_cost(self.store, "s1").total_cost
        self.assertEqual(m["agent_strace.session.cost_usd"], want)
        self.assertNotAlmostEqual(want, 3.0)
        self.assertEqual(next(iter(m)), "agent_strace.session.cost_usd")

    def test_unpriceable_session_has_no_cost_metric(self):
        events = _codex_events("s1")
        events[0].data = ["list the files"]  # the cost command refuses this
        meta = _add_session(self.store, "s1", events=events)
        m = _session_metrics(self.store, meta)
        self.assertNotIn("agent_strace.session.cost_usd", m)
        self.assertEqual(m["agent_strace.session.tool_calls"], 1.0)
        self.assertEqual(len(m), 5)

    def test_unreadable_events_have_no_cost_metric(self):
        meta = _add_session(self.store, "s1", events=_codex_events("s1"))
        with open(self.store.base_dir / "s1" / "events.ndjson", "a") as f:
            f.write("not json\n")
        m = _session_metrics(self.store, meta)
        self.assertNotIn("agent_strace.session.cost_usd", m)
        self.assertEqual(m["agent_strace.session.tool_calls"], 0.0)

    def test_error_rate_computed(self):
        events = [_tool_call("Bash"), _error_ev()]
        meta = _add_session(self.store, "s2", events=events)
        m = _session_metrics(self.store, meta)
        self.assertGreater(m["agent_strace.session.error_rate"], 0.0)

    def test_blast_radius_from_writes(self):
        events = [_write_ev("a.py"), _write_ev("b.py"), _write_ev("a.py")]
        meta = _add_session(self.store, "s3", events=events)
        m = _session_metrics(self.store, meta)
        self.assertEqual(m["agent_strace.session.blast_radius"], 2.0)

    def test_all_metric_keys_present(self):
        meta = _add_session(self.store, "s4")
        m = _session_metrics(self.store, meta)
        expected_keys = {
            "agent_strace.session.cost_usd",
            "agent_strace.session.error_rate",
            "agent_strace.session.retry_rate",
            "agent_strace.session.blast_radius",
            "agent_strace.session.duration_s",
            "agent_strace.session.tool_calls",
        }
        self.assertEqual(set(m.keys()), expected_keys)


# ---------------------------------------------------------------------------
# ISO timestamp helper
# ---------------------------------------------------------------------------

class TestIso(unittest.TestCase):
    def test_returns_z_suffix(self):
        s = _iso(1748000000.0)
        self.assertTrue(s.endswith("Z"))

    def test_parseable(self):
        from datetime import datetime
        s = _iso(1748000000.0)
        # Should not raise
        datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------------------------------------------------------------------------
# Integration: export_session_to_langfuse (mocked HTTP)
# ---------------------------------------------------------------------------

class TestExportSessionToLangfuse(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = _make_store(self.tmp)

    def _mock_urlopen(self, status: int = 200):
        mock_resp = MagicMock()
        mock_resp.status = status
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    def test_export_calls_langfuse_endpoint(self):
        events = [_tool_call("Bash", event_id="tc1"), _tool_result("Bash", parent_id="tc1")]
        _add_session(self.store, "sess_lf", events=events)
        cfg = LangfuseConfig(public_key="pk", secret_key="sk")

        with post_opener(_OPENER, return_value=self._mock_urlopen(200)) as mock_open:
            result = export_session_to_langfuse(self.store, "sess_lf", cfg, include_scores=False)

        self.assertTrue(result)
        mock_open.assert_called_once()
        call_args = mock_open.call_args[0][0]
        self.assertIn("/api/public/ingestion", call_args.full_url)

    def test_export_includes_scores_when_present(self):
        _add_session(self.store, "sess_scores")
        _write_eval_json(self.store, "sess_scores", [
            {"scorer": "no_errors", "score": 1.0, "threshold": 1.0, "passed": True}
        ])
        cfg = LangfuseConfig(public_key="pk", secret_key="sk")

        posted_bodies = []

        def _capture_urlopen(req, timeout=30):
            posted_bodies.append(json.loads(req.data))
            return self._mock_urlopen(200)

        with post_opener(_OPENER, side_effect=_capture_urlopen):
            export_session_to_langfuse(self.store, "sess_scores", cfg, include_scores=True)

        batch = posted_bodies[0]["batch"]
        score_items = [b for b in batch if b["type"] == "score-create"]
        self.assertEqual(len(score_items), 1)
        self.assertEqual(score_items[0]["body"]["name"], "no_errors")

    def test_export_returns_false_on_http_error(self):
        _add_session(self.store, "sess_fail")
        cfg = LangfuseConfig(public_key="pk", secret_key="sk")

        import urllib.error
        with post_opener(_OPENER, side_effect=urllib.error.URLError("connection refused")):
            result = export_session_to_langfuse(self.store, "sess_fail", cfg)

        self.assertFalse(result)

    def test_missing_session_returns_false(self):
        cfg = LangfuseConfig(public_key="pk", secret_key="sk")
        result = export_session_to_langfuse(self.store, "nonexistent", cfg)
        self.assertFalse(result)

    def test_unreadable_session_is_named_once_and_nothing_is_sent(self):
        _add_session(self.store, "sess_bad", events=[_tool_call("Bash", event_id="tc1")])
        with (self.store.base_dir / "sess_bad" / "events.ndjson").open("a", encoding="utf-8") as handle:
            handle.write("[]\n{\n")
        cfg = LangfuseConfig(public_key="pk", secret_key="sk")
        err = io.StringIO()

        with post_opener(_OPENER) as mock_open, redirect_stderr(err):
            result = export_session_to_langfuse(self.store, "sess_bad", cfg)

        self.assertFalse(result)
        mock_open.assert_not_called()
        self.assertEqual(
            err.getvalue(),
            "Failed to load session sess_bad: line 2 of events.ndjson is an array, "
            "not an object; 1 more line is unreadable\n",
        )


# ---------------------------------------------------------------------------
# Integration: export_metrics_to_otlp (mocked HTTP)
# ---------------------------------------------------------------------------

class TestExportMetricsToOtlp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = _make_store(self.tmp)

    def _mock_urlopen(self, status: int = 200):
        mock_resp = MagicMock()
        mock_resp.status = status
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    def test_metrics_posted_to_otlp_endpoint(self):
        _add_session(self.store, "m1", total_tokens=500)
        cfg = OtlpMetricsConfig(endpoint="http://localhost:4318")

        with post_opener(_OPENER, return_value=self._mock_urlopen(200)) as mock_open:
            result = export_metrics_to_otlp(self.store, ["m1"], cfg, include_scores=False)

        self.assertTrue(result)
        mock_open.assert_called_once()
        call_args = mock_open.call_args[0][0]
        self.assertIn("/v1/metrics", call_args.full_url)

    def test_payload_contains_cost_metric(self):
        _add_session(self.store, "m2", total_tokens=1_000_000)
        cfg = OtlpMetricsConfig(endpoint="http://localhost:4318")

        posted_bodies = []

        def _capture(req, timeout=30):
            posted_bodies.append(json.loads(req.data))
            return self._mock_urlopen(200)

        with post_opener(_OPENER, side_effect=_capture):
            export_metrics_to_otlp(self.store, ["m2"], cfg, include_scores=False)

        metrics = posted_bodies[0]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        names = [m["name"] for m in metrics]
        self.assertIn("agent_strace.session.cost_usd", names)

    def test_unpriceable_session_has_no_cost_data_point(self):
        _add_session(self.store, "priced", events=_codex_events("priced"))
        events = _codex_events("unpriced")
        events[0].data = ["list the files"]
        _add_session(self.store, "unpriced", events=events)
        cfg = OtlpMetricsConfig(endpoint="http://localhost:4318")
        posted_bodies = []

        def _capture(req, timeout=30):
            posted_bodies.append(json.loads(req.data))
            return self._mock_urlopen(200)

        with post_opener(_OPENER, side_effect=_capture):
            export_metrics_to_otlp(
                self.store, ["priced", "unpriced"], cfg, include_scores=False
            )

        metrics = posted_bodies[0]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]

        def points(name):
            return [
                (
                    m["gauge"]["dataPoints"][0]["attributes"][0]["value"]["stringValue"],
                    m["gauge"]["dataPoints"][0]["asDouble"],
                )
                for m in metrics if m["name"] == name
            ]

        self.assertEqual(
            points("agent_strace.session.cost_usd"),
            [("priced", estimate_cost(self.store, "priced").total_cost)],
        )
        self.assertEqual(
            [sid for sid, _ in points("agent_strace.session.tool_calls")],
            ["priced", "unpriced"],
        )

    def test_eval_scores_included_as_metrics(self):
        _add_session(self.store, "m3")
        _write_eval_json(self.store, "m3", [
            {"scorer": "no_errors", "score": 1.0, "threshold": 1.0, "passed": True}
        ])
        cfg = OtlpMetricsConfig(endpoint="http://localhost:4318")

        posted_bodies = []

        def _capture(req, timeout=30):
            posted_bodies.append(json.loads(req.data))
            return self._mock_urlopen(200)

        with post_opener(_OPENER, side_effect=_capture):
            export_metrics_to_otlp(self.store, ["m3"], cfg, include_scores=True)

        metrics = posted_bodies[0]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        names = [m["name"] for m in metrics]
        self.assertIn("agent_strace.eval.score", names)

    def test_empty_session_list_returns_true(self):
        cfg = OtlpMetricsConfig(endpoint="http://localhost:4318")
        result = export_metrics_to_otlp(self.store, [], cfg)
        self.assertTrue(result)

    def test_http_error_returns_false(self):
        _add_session(self.store, "m4")
        cfg = OtlpMetricsConfig(endpoint="http://localhost:4318")

        import urllib.error
        with post_opener(_OPENER, side_effect=urllib.error.URLError("refused")):
            result = export_metrics_to_otlp(self.store, ["m4"], cfg)

        self.assertFalse(result)

    def test_unsendable_header_is_not_shown(self):
        # http.client refused the header with a ValueError that repeated it,
        # and export crashed with a traceback that showed the key.
        _add_session(self.store, "m5")
        cfg = OtlpMetricsConfig(
            endpoint="http://127.0.0.1:9",
            headers={"Authorization": "Bearer top-secret\nX: y"},
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertFalse(export_metrics_to_otlp(self.store, ["m5"], cfg))
        self.assertEqual(
            stderr.getvalue(), "OTLP metrics export to http://127.0.0.1:9 failed: ValueError\n",
        )

    def test_status_outside_2xx_is_a_failure(self):
        # The opener raises HTTPError for these, so only a mock returns one.
        # main printed nothing for a status it did not count as success.
        _add_session(self.store, "m6")
        cfg = OtlpMetricsConfig(endpoint="http://localhost:4318/SECRET-PATH")
        for status in (100, 304):
            with self.subTest(status=status):
                stderr = io.StringIO()
                with post_opener(_OPENER, return_value=self._mock_urlopen(status)), redirect_stderr(stderr):
                    self.assertFalse(export_metrics_to_otlp(self.store, ["m6"], cfg, include_scores=False))
                self.assertEqual(
                    stderr.getvalue(),
                    f"OTLP metrics export to http://localhost:4318 failed: HTTP {status}\n",
                )


class _MetricsCollector(ThreadingHTTPServer):
    """Answer each POST with ``reply``, (status, body), and record its path.

    Status 0 closes the connection without an answer.
    """

    daemon_threads = True
    block_on_close = False

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _MetricsHandler)
        self.lock = threading.Lock()
        self.paths: list[str] = []
        self.reply: tuple[int, bytes] = (200, b"")

    def handle_error(self, request, client_address) -> None:
        pass  # status 0 closes the connection on purpose

    def answer(self, status: int, body: bytes = b"") -> None:
        with self.lock:
            self.paths.clear()
            self.reply = (status, body)

    def received(self) -> list[str]:
        with self.lock:
            return list(self.paths)


class _MetricsHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        server = self.server
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        with server.lock:
            server.paths.append(self.path)
            status, body = server.reply
        if not status:
            self.close_connection = True
            return
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


class TestOtlpMetricsAnswers(unittest.TestCase):
    """export --metrics --backend otlp against a collector on 127.0.0.1.

    main counted 201 and 204 as failures and exited 1 without a word, gave a
    traceback when the collector closed the connection, and named no
    endpoint and no reply body for a failure. Trace export accepts any 2xx.
    """

    def setUp(self):
        environ = patch.dict(os.environ, {"no_proxy": "*"})
        environ.start()
        self.addCleanup(environ.stop)
        for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS"):
            os.environ.pop(name, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = _make_store(tmp.name)
        _add_session(self.store, "metrics-answer")
        self.server = _MetricsCollector()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def export(self, status: int, body: bytes = b"") -> tuple[int, str, str]:
        """Export the session's metrics to a collector answering *status*."""
        self.server.answer(status, body)
        args = build_parser().parse_args([
            "--trace-dir", str(self.store.base_dir), "export", "metrics-answer",
            "--metrics", "--backend", "otlp", "--otlp-endpoint", f"{self.base}/SECRET-PATH",
        ])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cmd_export(args)
        self.assertEqual(self.server.received(), ["/SECRET-PATH/v1/metrics"])
        self.assertNotIn("SECRET", err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def test_any_2xx_is_success(self):
        for status in (200, 201, 202, 204):
            with self.subTest(status=status):
                self.assertEqual(self.export(status), (
                    0, "", "OTLP metrics: exported 6 data points for 1 session(s)\n",
                ))

    def test_error_answer_names_the_endpoint_and_the_reply(self):
        failed = f"OTLP metrics export to {self.base} failed: HTTP Error 500: Internal Server Error\n"
        self.assertEqual(self.export(500), (1, "", failed))
        # As for trace export: the start of the body on an indented line,
        # with line breaks and ESC shown as spaces.
        self.assertEqual(
            self.export(500, b"collector \x1b[31mdown\nretry later"),
            (1, "", failed + "  collector  [31mdown retry later\n"),
        )

    def test_closed_connection_is_one_line(self):
        self.assertEqual(self.export(0), (
            1, "", f"OTLP metrics export to {self.base} failed: RemoteDisconnected\n",
        ))


class TestLangfuseAnswers(unittest.TestCase):
    """export --backend langfuse against a Langfuse stand-in on 127.0.0.1.

    Langfuse's ingestion endpoint answers every batch with 207 Multi-Status
    and {"successes": [...], "errors": [...]}, even when it took every item.
    main took only 200, 201 and 202, so each real send exited 1 with
    "export failed", and it said nothing of a 410 or of rejected items.
    """

    def setUp(self):
        environ = patch.dict(os.environ, {"no_proxy": "*"})
        environ.start()
        self.addCleanup(environ.stop)
        for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_HOST"):
            os.environ.pop(name, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = _make_store(tmp.name)
        # Two items: the trace and the tool span.
        _add_session(self.store, "lf-answer", events=[_tool_call("Bash"), _tool_result("Bash")])
        self.server = _MetricsCollector()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def export(self, status: int, body: object = b"") -> tuple[int, str, str]:
        """Export the session to a Langfuse that answers *status* and *body*.

        A *body* that is not bytes is sent as JSON.
        """
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.server.answer(status, body)
        args = build_parser().parse_args([
            "--trace-dir", str(self.store.base_dir), "export", "lf-answer", "--backend", "langfuse",
            "--langfuse-host", f"{self.base}/SECRET-PATH",
            "--langfuse-public-key", "pk", "--langfuse-secret-key", "SECRET-KEY",
        ])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cmd_export(args)
        self.assertEqual(self.server.received(), ["/SECRET-PATH/api/public/ingestion"])
        self.assertNotIn("SECRET", err.getvalue())
        return code, out.getvalue(), err.getvalue()

    SENT = (0, "Langfuse: 1/1 sessions exported.\n", "Langfuse: exported session lf-answer (2 events, 2 items)\n")
    FAILED = "Langfuse: export failed for session lf-answer\n"

    def test_207_without_errors_is_sent(self):
        reply = {"successes": [{"id": "t", "status": 201}, {"id": "o", "status": 201}], "errors": []}
        self.assertEqual(self.export(207, reply), self.SENT)

    def test_any_2xx_is_sent(self):
        for status in (200, 201, 202, 204):
            with self.subTest(status=status):
                self.assertEqual(self.export(status), self.SENT)

    def test_207_body_that_is_not_the_result_list_counts_as_sent(self):
        for body in (
            b"", b"not json", b"[]", b"\xff\xfe", {"successes": []}, {"errors": None},
            {"errors": {"id": "o"}}, {"errors": "none"},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.export(207, body), self.SENT)

    def test_207_with_errors_names_the_count_and_the_first(self):
        reply = {
            "successes": [{"id": "t", "status": 201}],
            "errors": [{"id": "o", "status": 400, "message": "Invalid request data", "error": "bad"}],
        }
        self.assertEqual(self.export(207, reply), (
            1, "Langfuse: 0/1 sessions exported.\n",
            "Langfuse: rejected 1 of 2 items for session lf-answer; the first: 400 Invalid request data\n",
        ))

    def test_207_error_detail_is_one_clean_line(self):
        # Line breaks are spaces, other characters that are not printable
        # are dropped, and the message is cut to 300 characters.
        shown = "no [2Jaccess for this key "
        shown += "x" * (300 - len(shown))
        cases = (
            ({"status": 403, "message": "no \x1b[2Jaccess\nfor\N{RIGHT-TO-LEFT OVERRIDE} this\tkey " + "x" * 400},
             f"; the first: 403 {shown}"),
            ({"status": 400}, "; the first: 400"),
            ({"message": "Invalid"}, "; the first: Invalid"),
            # Only an HTTP status is shown: JSON can give an int of any length.
            ({"status": 10 ** 400, "message": "huge"}, "; the first: huge"),
            ({"status": 99, "message": "low"}, "; the first: low"),
            ({"status": True, "message": 5}, ""),
            ("not an object", ""),
        )
        for first, detail in cases:
            with self.subTest(first=first):
                self.assertEqual(self.export(207, {"errors": [first, {"status": 500}]}), (
                    1, "Langfuse: 0/1 sessions exported.\n",
                    f"Langfuse: rejected 2 of 2 items for session lf-answer{detail}\n",
                ))

    def test_410_prints_the_message_and_the_otlp_route(self):
        hint = (
            "  Send it to Langfuse's OpenTelemetry endpoint instead: agent-strace export lf-answer "
            f"--format otlp-genai --endpoint {self.base}/api/public/otel, "
            "with the headers in docs/production.md#langfuse\n"
        )
        message = "Legacy ingestion is not available\r\nfor this project. \x1b]0;T\x07Use OTel " + "y" * 400
        shown = "Legacy ingestion is not available for this project. ]0;TUse OTel "
        shown += "y" * (300 - len(shown))
        cases = (
            ({"message": message}, f": {shown}"),
            ({"message": "Use /api/public/otel"}, ": Use /api/public/otel"),
            ({"error": "gone"}, ""),
            (b"<html>Gone</html>", ""),
        )
        for body, said in cases:
            with self.subTest(body=body):
                self.assertEqual(self.export(410, body), (
                    1, "Langfuse: 0/1 sessions exported.\n",
                    f"{self.FAILED}  Langfuse answered 410 Gone{said}\n{hint}",
                ))

    def test_207_with_a_410_item_prints_the_otlp_route(self):
        # Langfuse Cloud can refuse trace and observation items one by one.
        hint = (
            "  Send it to Langfuse's OpenTelemetry endpoint instead: agent-strace export lf-answer "
            f"--format otlp-genai --endpoint {self.base}/api/public/otel, "
            "with the headers in docs/production.md#langfuse\n"
        )
        for errors, first in (
            ([{"id": "t", "status": 410, "message": "Use OTel"}], "410 Use OTel"),
            ([{"id": "o", "status": 400, "message": "bad"}, {"id": "t", "status": 410}], "400 bad"),
        ):
            with self.subTest(errors=errors):
                self.assertEqual(self.export(207, {"successes": [], "errors": errors}), (
                    1, "Langfuse: 0/1 sessions exported.\n",
                    f"Langfuse: rejected {len(errors)} of 2 items for session lf-answer; the first: {first}\n{hint}",
                ))

    def test_410_body_is_read_up_to_the_limit(self):
        # Past the limit the body is not read, so its message is left out.
        with patch("agent_trace.langfuse_export._REPLY_LIMIT", 64):
            code, _, err = self.export(410, {"message": "Use OTel " + "y" * 100})
        self.assertEqual(code, 1)
        self.assertIn(f"{self.FAILED}  Langfuse answered 410 Gone\n  Send it to", err)

    def test_other_failures_keep_their_line(self):
        for status, body in ((500, b"boom"), (400, {"message": "bad"}), (401, b""), (404, b"")):
            with self.subTest(status=status):
                self.assertEqual(self.export(status, body), (1, "Langfuse: 0/1 sessions exported.\n", self.FAILED))


class TestPostsRefuseRedirects(unittest.TestCase):
    """A followed redirect re-sent the POST as a GET with no body and the key."""

    def setUp(self):
        self.servers = RedirectServers(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = _make_store(tmp.name)
        _add_session(self.store, "sess_r")

    def test_langfuse(self):
        direct = LangfuseConfig(public_key="pk", secret_key="sk", host=self.servers.b.url)
        self.assertTrue(_lf_post(direct, "/api/public/ingestion", {"batch": []}).sent)
        cfg = LangfuseConfig(public_key="pk", secret_key="sk", host=self.servers.url)
        for status in ALL_REDIRECTS:
            with self.subTest(status=status):
                self.servers.redirect(status)
                self.assertFalse(_lf_post(cfg, "/api/public/ingestion", {"batch": []}).sent)
                self.assertFalse(
                    export_session_to_langfuse(self.store, "sess_r", cfg, include_scores=False)
                )
                self.assertEqual(self.servers.a.methods(), ["POST", "POST"])
                self.assertEqual(self.servers.b.received(), [])

    def test_otlp_metrics(self):
        cfg = OtlpMetricsConfig(endpoint=self.servers.url, headers={"X-Api-Key": "metrics-key"})
        for status in ALL_REDIRECTS:
            with self.subTest(status=status):
                self.servers.redirect(status)
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    self.assertFalse(
                        export_metrics_to_otlp(self.store, ["sess_r"], cfg, include_scores=False)
                    )
                detail = f"HTTP Error {status}: {HTTPStatus(status).phrase}{REDIRECT_NOTE}"
                self.assertEqual(
                    stderr.getvalue(), f"OTLP metrics export to {self.servers.url} failed: {detail}\n",
                )
                self.assertEqual(self.servers.a.methods(), ["POST"])
                self.assertEqual(self.servers.b.received(), [])


class TestExportScoresReadsSessionsStrictly(unittest.TestCase):
    """export --scores, --metrics or --backend refuses a session it cannot read.

    With --since the batch lists the store strictly and stops on a session or
    store entry it refuses, before any request. On main it left out a session
    with a corrupt meta.json and gave a traceback for a started_at stored as
    text. Langfuse with a session ID gave that traceback too.
    """

    def setUp(self):
        environ = patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        for name in list(os.environ):
            if name.startswith(("LANGFUSE_", "OTEL_EXPORTER_OTLP_")):
                del os.environ[name]
        self.sink = RedirectServers(self).b
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.store = _make_store(tmp.name)
        now = time.time()
        # A started 2 days ago, B 40 days ago and C 1 hour ago.
        for sid, days in (("sess_a", 2), ("sess_b", 40), ("sess_c", 1 / 24)):
            start = now - days * 86400
            _add_session(self.store, sid, [_tool_call("Bash", start + 1)], started_at=start)
        self.keys = (
            "--langfuse-host", self.sink.url,
            "--langfuse-public-key", "pk", "--langfuse-secret-key", "sk",
        )
        self.routes = {
            "metrics": ("--metrics", "--backend", "otlp", "--otlp-endpoint", self.sink.url),
            "langfuse": ("--scores", "--backend", "langfuse", *self.keys),
            "langfuse without keys": ("--scores", "--backend", "langfuse"),
        }

    def export(self, *flags):
        """Run export as the CLI does and return (code, stdout, stderr)."""
        args = build_parser().parse_args(["--trace-dir", self.dir, "export", *flags])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = _run_handler(args, cmd_export)
        return code, out.getvalue(), err.getvalue()

    def assertStopped(self, flags, line):
        self.assertEqual(self.export(*flags), (1, "", line))
        self.assertEqual(self.sink.received(), [])

    def set_started_at(self, sid, value):
        path = self.store.base_dir / sid / "meta.json"
        data = json.loads(path.read_text())
        data["started_at"] = value
        path.write_text(json.dumps(data))

    def sent(self):
        """Return the metric names the sink received for each session, and clear it."""
        names = {}
        for request in self.sink.received():
            body = json.loads(request.body)
            if request.path == "/v1/metrics":
                for metric in body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]:
                    for point in metric["gauge"]["dataPoints"]:
                        attributes = {a["key"]: a["value"]["stringValue"] for a in point["attributes"]}
                        names.setdefault(attributes["session_id"], set()).add(metric["name"])
            else:
                self.assertEqual(request.path, "/api/public/ingestion")
                for item in body["batch"]:
                    if item["type"] == "trace-create":
                        names.setdefault(item["body"]["id"], set()).add("trace")
        self.sink.clear()
        return names

    def test_a_corrupt_meta_json_stops_the_batch(self):
        # main left the session out and exported the others.
        for sid in ("sess_a", "sess_b"):
            path = self.store.base_dir / sid / "meta.json"
            saved = path.read_text()
            path.write_text("{")
            line = (
                f"Error: session {sid} has a corrupt meta.json: "
                "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)\n"
            )
            for route, flags in self.routes.items():
                with self.subTest(session=sid, route=route):
                    self.assertStopped([*flags, "--since", "7d"], line)
            path.write_text(saved)
        for route in ("metrics", "langfuse"):
            with self.subTest(route=route, store="restored"):
                code, _, err = self.export(*self.routes[route], "--since", "7d")
                self.assertEqual(code, 0, err)
                self.assertEqual(sorted(self.sent()), ["sess_a", "sess_c"])

    def test_an_unusable_started_at_stops_the_batch(self):
        # main gave a TypeError traceback for a text or null started_at, and
        # left the session out for true or NaN.
        cases = (
            ("sess_a", "soon"), ("sess_a", None), ("sess_a", True), ("sess_a", float("nan")),
            ("sess_b", "soon"),
        )
        for sid, value in cases:
            path = self.store.base_dir / sid / "meta.json"
            saved = path.read_text()
            self.set_started_at(sid, value)
            line = f"Error: cannot read session {sid}: started_at is not a usable time\n"
            for route, flags in self.routes.items():
                with self.subTest(session=sid, value=value, route=route):
                    self.assertStopped([*flags, "--since", "7d"], line)
            path.write_text(saved)

    def test_the_batch_reads_only_session_directories(self):
        base = self.store.base_dir
        for name in ("datasets", ".approvals", "checkpoints", ".tenant-journal", "workspaces"):
            (base / name).mkdir()
            (base / name / "notes.json").write_text("{}")
        with open(base / "sess_a" / "events.ndjson", "ab") as f:
            f.write(b"\xff\xfe not UTF-8\n")
        code, out, err = self.export(*self.routes["metrics"], "--since", "7d")
        self.assertEqual((code, out), (0, ""), err)
        names = self.sent()
        self.assertEqual(sorted(names), ["sess_a", "sess_c"])
        # docs/production.md: a session whose events cannot be read has no cost.
        self.assertNotIn("agent_strace.session.cost_usd", names["sess_a"])
        self.assertIn("agent_strace.session.cost_usd", names["sess_c"])
        self.assertIn("agent_strace.session.tool_calls", names["sess_a"])
        # main skipped any other entry and exported A and C.
        (base / "notes").mkdir()
        (base / "notes" / "todo.txt").write_text("x")
        for route, flags in self.routes.items():
            with self.subTest(entry="notes", route=route):
                self.assertStopped(
                    [*flags, "--since", "7d"],
                    "Error: unrecognized or incomplete session directory: notes\n",
                )
        (base / "notes" / "todo.txt").unlink()
        (base / "notes").rmdir()
        try:
            os.symlink(base / "sess_c", base / "lnk\x1b[2J", target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"cannot create a symlink here: {exc}")
        for route, flags in self.routes.items():
            with self.subTest(entry="symlink", route=route):
                self.assertStopped(
                    [*flags, "--since", "7d"],
                    "Error: unsafe symlinked trace store entry: lnk\\x1b[2J\n",
                )

    def test_langfuse_with_a_session_id_refuses_an_unusable_started_at(self):
        # main sent nothing and gave a traceback from _iso, or sent a trace
        # dated 1970 for true.
        paths = (
            ("--scores", "--backend", "langfuse"), ("--scores",), ("--backend", "langfuse"),
            ("--metrics",),
        )
        for value in ("soon", None, True, float("nan")):
            self.set_started_at("sess_a", value)
            for path in paths:
                with self.subTest(value=value, path=path):
                    self.assertStopped(
                        [*path, "sess_a", *self.keys],
                        "Error: session started_at must be a Unix time in seconds\n",
                    )
        # OTLP metrics read no started_at, so --backend otlp still exports it.
        code, out, err = self.export(*self.routes["metrics"], "sess_a")
        self.assertEqual((code, out), (0, ""), err)
        self.assertEqual(sorted(self.sent()), ["sess_a"])


if __name__ == "__main__":
    unittest.main()
