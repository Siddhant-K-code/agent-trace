"""Tests for dataset auto-sampler (issue #94)."""

import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace.cost import estimate_cost
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.sample import (
    SessionScore,
    _score_session,
    _sample_worst,
    _sample_diverse,
    _sample_random,
    _sample_recent,
    _session_to_jsonl_record,
    run_sample,
)
from agent_trace.store import TraceStore

try:
    from test_cost import _codex_events
except ImportError:  # pragma: no cover - package-style test discovery
    from tests.test_cost import _codex_events


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_store() -> tuple[TraceStore, str]:
    tmpdir = tempfile.mkdtemp()
    return TraceStore(tmpdir), tmpdir


def _add_session(
    store: TraceStore,
    age_days: float = 0.0,
    errors: int = 0,
    tool_calls: int = 5,
    retries: int = 0,
) -> SessionMeta:
    meta = SessionMeta()
    meta.started_at = time.time() - age_days * 86400
    store.create_session(meta)
    base_ts = meta.started_at

    for i in range(tool_calls):
        ev = TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id=meta.session_id,
            timestamp=base_ts + i,
            data={"tool_name": "Bash", "arguments": {"command": f"echo {i}"}},
        )
        store.append_event(meta.session_id, ev)

    for _ in range(retries):
        ev = TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id=meta.session_id,
            timestamp=base_ts + tool_calls,
            data={"tool_name": "Bash", "arguments": {"command": "echo 0"}},
        )
        store.append_event(meta.session_id, ev)

    for _ in range(errors):
        ev = TraceEvent(
            event_type=EventType.ERROR,
            session_id=meta.session_id,
            timestamp=base_ts + tool_calls + 1,
            data={"message": "something failed"},
        )
        store.append_event(meta.session_id, ev)

    return meta


def _add_unreadable_session(store: TraceStore) -> SessionMeta:
    meta = SessionMeta()
    store.create_session(meta)
    events_path = Path(store.base_dir) / meta.session_id / "events.ndjson"
    events_path.write_text("{not json}\n", encoding="utf-8")
    return meta


def _make_score(
    session_id: str = "abc",
    started_at: float | None = None,
    error_rate: float = 0.0,
    retry_rate: float = 0.0,
    blast_radius: int = 0,
    cost_estimate: float = 0.0,
    worst_score: float = 0.0,
) -> SessionScore:
    return SessionScore(
        session_id=session_id,
        started_at=started_at or time.time(),
        error_rate=error_rate,
        retry_rate=retry_rate,
        blast_radius=blast_radius,
        cost_estimate=cost_estimate,
        duration_s=10.0,
        tool_calls=5,
        worst_score=worst_score,
    )


# ---------------------------------------------------------------------------
# _score_session
# ---------------------------------------------------------------------------

class TestScoreSession(unittest.TestCase):
    def _make_events(self, tool_calls=5, errors=0, retries=0):
        events = []
        base = time.time()
        for i in range(tool_calls):
            events.append(TraceEvent(
                event_type=EventType.TOOL_CALL,
                timestamp=base + i,
                data={"tool_name": "Bash", "arguments": {"command": f"echo {i}"}},
            ))
        for _ in range(retries):
            events.append(TraceEvent(
                event_type=EventType.TOOL_CALL,
                timestamp=base + tool_calls,
                data={"tool_name": "Bash", "arguments": {"command": "echo 0"}},
            ))
        for _ in range(errors):
            events.append(TraceEvent(
                event_type=EventType.ERROR,
                timestamp=base + tool_calls + 1,
                data={"message": "fail"},
            ))
        return events

    def test_no_errors_zero_error_rate(self):
        meta = SessionMeta()
        events = self._make_events(tool_calls=5, errors=0)
        score = _score_session(meta.session_id, meta, events)
        self.assertEqual(score.error_rate, 0.0)

    def test_errors_increase_error_rate(self):
        meta = SessionMeta()
        events = self._make_events(tool_calls=5, errors=2)
        score = _score_session(meta.session_id, meta, events)
        self.assertGreater(score.error_rate, 0.0)

    def test_worst_score_higher_for_bad_session(self):
        meta = SessionMeta()
        good = _score_session(meta.session_id, meta, self._make_events(5, 0, 0))
        bad = _score_session(meta.session_id, meta, self._make_events(5, 3, 2))
        self.assertGreater(bad.worst_score, good.worst_score)

    def test_empty_events_no_crash(self):
        meta = SessionMeta()
        score = _score_session(meta.session_id, meta, [])
        self.assertEqual(score.tool_calls, 0)
        self.assertEqual(score.error_rate, 0.0)


# ---------------------------------------------------------------------------
# Sampling strategies
# ---------------------------------------------------------------------------

class TestSampleWorst(unittest.TestCase):
    def test_returns_n_sessions(self):
        scores = [_make_score(str(i), worst_score=float(i)) for i in range(10)]
        result = _sample_worst(scores, 3)
        self.assertEqual(len(result), 3)

    def test_returns_highest_worst_score(self):
        scores = [_make_score(str(i), worst_score=float(i)) for i in range(10)]
        result = _sample_worst(scores, 3)
        ids = {s.session_id for s in result}
        self.assertIn("9", ids)
        self.assertIn("8", ids)
        self.assertIn("7", ids)

    def test_n_larger_than_pool(self):
        scores = [_make_score(str(i)) for i in range(3)]
        result = _sample_worst(scores, 10)
        self.assertEqual(len(result), 3)


class TestSampleDiverse(unittest.TestCase):
    def test_returns_n_sessions(self):
        scores = [
            _make_score(str(i), error_rate=i * 0.1, retry_rate=(9 - i) * 0.1)
            for i in range(10)
        ]
        result = _sample_diverse(scores, 4)
        self.assertEqual(len(result), 4)

    def test_no_duplicates(self):
        scores = [_make_score(str(i), error_rate=i * 0.1) for i in range(10)]
        result = _sample_diverse(scores, 5)
        ids = [s.session_id for s in result]
        self.assertEqual(len(ids), len(set(ids)))

    def test_empty_input(self):
        result = _sample_diverse([], 5)
        self.assertEqual(result, [])

    def test_n_zero(self):
        scores = [_make_score(str(i)) for i in range(5)]
        result = _sample_diverse(scores, 0)
        self.assertEqual(result, [])


class TestSampleRandom(unittest.TestCase):
    def test_returns_n_sessions(self):
        scores = [_make_score(str(i)) for i in range(20)]
        result = _sample_random(scores, 5, seed=42)
        self.assertEqual(len(result), 5)

    def test_reproducible_with_seed(self):
        scores = [_make_score(str(i)) for i in range(20)]
        r1 = [s.session_id for s in _sample_random(scores, 5, seed=42)]
        r2 = [s.session_id for s in _sample_random(scores, 5, seed=42)]
        self.assertEqual(r1, r2)

    def test_n_larger_than_pool(self):
        scores = [_make_score(str(i)) for i in range(3)]
        result = _sample_random(scores, 10, seed=0)
        self.assertEqual(len(result), 3)


class TestSampleRecent(unittest.TestCase):
    def test_returns_most_recent(self):
        now = time.time()
        scores = [_make_score(str(i), started_at=now - i * 3600) for i in range(10)]
        result = _sample_recent(scores, 3)
        ids = {s.session_id for s in result}
        self.assertIn("0", ids)  # most recent
        self.assertIn("1", ids)
        self.assertIn("2", ids)
        self.assertNotIn("9", ids)  # oldest

    def test_returns_n_sessions(self):
        now = time.time()
        scores = [_make_score(str(i), started_at=now - i) for i in range(10)]
        result = _sample_recent(scores, 4)
        self.assertEqual(len(result), 4)


# ---------------------------------------------------------------------------
# _session_to_jsonl_record
# ---------------------------------------------------------------------------

class TestSessionToJsonlRecord(unittest.TestCase):
    def test_record_has_required_fields(self):
        meta = SessionMeta()
        events = [TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id=meta.session_id,
            data={"tool_name": "Bash"},
        )]
        score = _make_score(meta.session_id)
        record = _session_to_jsonl_record(meta, events, score)
        self.assertIn("session_id", record)
        self.assertIn("events", record)
        self.assertIn("score", record)
        self.assertEqual(len(record["events"]), 1)

    def test_record_is_json_serialisable(self):
        meta = SessionMeta()
        score = _make_score(meta.session_id)
        record = _session_to_jsonl_record(meta, [], score)
        # Should not raise
        json.dumps(record)


# ---------------------------------------------------------------------------
# run_sample (integration)
# ---------------------------------------------------------------------------

class TestRunSample(unittest.TestCase):
    def setUp(self):
        self.store, self.tmpdir = _make_store()
        self.output = os.path.join(self.tmpdir, "out.jsonl")

    def test_worst_strategy_writes_jsonl(self):
        for i in range(5):
            _add_session(self.store, errors=i, tool_calls=5)
        out = io.StringIO()
        rc = run_sample(self.store, "worst", n=3, output_path=self.output, out=out)
        self.assertEqual(rc, 0)
        lines = Path(self.output).read_text().strip().splitlines()
        self.assertEqual(len(lines), 3)
        for line in lines:
            record = json.loads(line)
            self.assertIn("session_id", record)
            self.assertIn("events", record)
        self.assertIn("Scoring 5 session(s)...", out.getvalue())
        self.assertNotIn("unreadable", out.getvalue())

    def test_recent_strategy(self):
        for i in range(5):
            _add_session(self.store, age_days=float(i))
        out = io.StringIO()
        rc = run_sample(self.store, "recent", n=2, output_path=self.output, out=out)
        self.assertEqual(rc, 0)
        lines = Path(self.output).read_text().strip().splitlines()
        self.assertEqual(len(lines), 2)

    def test_random_strategy(self):
        for i in range(10):
            _add_session(self.store)
        out = io.StringIO()
        rc = run_sample(self.store, "random", n=4, output_path=self.output, seed=7, out=out)
        self.assertEqual(rc, 0)
        lines = Path(self.output).read_text().strip().splitlines()
        self.assertEqual(len(lines), 4)

    def test_diverse_strategy(self):
        for i in range(8):
            _add_session(self.store, errors=i % 3, tool_calls=5)
        out = io.StringIO()
        rc = run_sample(self.store, "diverse", n=3, output_path=self.output, out=out)
        self.assertEqual(rc, 0)
        lines = Path(self.output).read_text().strip().splitlines()
        self.assertEqual(len(lines), 3)

    def test_empty_store_returns_error(self):
        out = io.StringIO()
        rc = run_sample(self.store, "worst", n=5, output_path=self.output, out=out)
        self.assertEqual(rc, 1)
        self.assertIn("No sessions", out.getvalue())

    def test_n_larger_than_sessions(self):
        _add_session(self.store)
        _add_session(self.store)
        out = io.StringIO()
        rc = run_sample(self.store, "worst", n=100, output_path=self.output, out=out)
        self.assertEqual(rc, 0)
        lines = Path(self.output).read_text().strip().splitlines()
        self.assertEqual(len(lines), 2)

    def test_readable_sessions_are_loaded_once(self):
        _add_session(self.store)
        _add_session(self.store)

        with patch.object(
            self.store, "load_events", wraps=self.store.load_events
        ) as load_events:
            rc = run_sample(
                self.store,
                "worst",
                n=2,
                output_path=self.output,
                out=io.StringIO(),
            )

        self.assertEqual(rc, 0)
        self.assertEqual(load_events.call_count, 2)

    def test_deduplicate_flag(self):
        # Add two sessions with identical tool call sequences
        for _ in range(3):
            _add_session(self.store, tool_calls=3)
        out = io.StringIO()
        rc = run_sample(
            self.store, "worst", n=10, output_path=self.output,
            deduplicate=True, out=out,
        )
        self.assertEqual(rc, 0)
        lines = Path(self.output).read_text().strip().splitlines()
        # All three have identical sequences — only 1 should survive dedup
        self.assertEqual(len(lines), 1)
        self.assertIn("Scoring 1 session(s)...", out.getvalue())
        self.assertNotIn("unreadable", out.getvalue())

    def test_unreadable_session_is_counted_and_readable_session_is_exported(self):
        good = _add_session(self.store)
        _add_unreadable_session(self.store)
        out = io.StringIO()

        rc = run_sample(
            self.store, "recent", n=10, output_path=self.output, out=out
        )

        self.assertEqual(rc, 0)
        records = [
            json.loads(line) for line in Path(self.output).read_text().splitlines()
        ]
        self.assertEqual([record["session_id"] for record in records], [good.session_id])
        self.assertIn("Skipped 1 unreadable session(s).", out.getvalue())
        self.assertIn("Scoring 1 session(s)...", out.getvalue())

    def test_all_unreadable_sessions_are_counted(self):
        _add_unreadable_session(self.store)
        _add_unreadable_session(self.store)
        out = io.StringIO()

        rc = run_sample(
            self.store, "recent", n=10, output_path=self.output, out=out
        )

        self.assertEqual(rc, 1)
        self.assertFalse(Path(self.output).exists())
        self.assertIn("Skipped 2 unreadable session(s).", out.getvalue())
        self.assertIn("Scoring 0 session(s)...", out.getvalue())
        self.assertIn("No sessions available after filtering.", out.getvalue())

    def test_serialization_failure_does_not_replace_output_with_partial_data(self):
        _add_session(self.store)
        _add_session(self.store)
        Path(self.output).write_text("existing output\n", encoding="utf-8")
        out = io.StringIO()
        calls = 0

        def fail_second_record(meta, events, score):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise TypeError("not serializable")
            return _session_to_jsonl_record(meta, events, score)

        with patch(
            "agent_trace.sample._session_to_jsonl_record",
            side_effect=fail_second_record,
        ):
            rc = run_sample(
                self.store, "recent", n=2, output_path=self.output, out=out
            )

        self.assertEqual(rc, 1)
        self.assertEqual(Path(self.output).read_text(), "existing output\n")
        self.assertIn("Error: could not serialize sampled session ", out.getvalue())
        self.assertNotIn("Exported", out.getvalue())


class TestSampleCost(unittest.TestCase):
    """cost_estimate is the `agent-strace cost` total."""

    def setUp(self):
        self.store, self.tmpdir = _make_store()
        self.output = os.path.join(self.tmpdir, "out.jsonl")

    def _codex(self, prompt_data=None) -> SessionMeta:
        meta = SessionMeta(started_at=time.time())
        self.store.create_session(meta)
        events = _codex_events(meta.session_id)
        if prompt_data is not None:
            events[0].data = prompt_data
        for event in events:
            self.store.append_event(meta.session_id, event)
        return meta

    def _score(self, meta: SessionMeta) -> SessionScore:
        return _score_session(
            meta.session_id, meta, self.store.load_events(meta.session_id)
        )

    def _records(self) -> dict[str, dict]:
        lines = Path(self.output).read_text().splitlines()
        return {r["session_id"]: r["score"] for r in map(json.loads, lines)}

    def test_cost_matches_cost_command(self):
        meta = self._codex()
        score = self._score(meta)
        want = estimate_cost(self.store, meta.session_id).total_cost
        self.assertEqual(score.cost_estimate, want)
        # The old estimate split llm_response total_tokens 80/20 at $3/$15.
        self.assertNotAlmostEqual(score.cost_estimate, 0.032724)

    def test_unpriceable_session_has_no_cost(self):
        priced = self._score(self._codex())
        unpriced = self._score(self._codex(prompt_data=["list the files"]))
        self.assertIsNone(unpriced.cost_estimate)
        self.assertEqual(
            (unpriced.error_rate, unpriced.retry_rate, unpriced.blast_radius,
             unpriced.tool_calls, unpriced.duration_s),
            (priced.error_rate, priced.retry_rate, priced.blast_radius,
             priced.tool_calls, priced.duration_s),
        )
        self.assertAlmostEqual(
            unpriced.worst_score,
            priced.worst_score - min(priced.cost_estimate / 5.0, 1.0) * 0.20,
        )

    def test_unpriceable_session_writes_null_cost(self):
        priced = self._codex()
        unpriced = self._codex(prompt_data=["list the files"])
        for strategy in ("worst", "diverse", "recent", "random"):
            with self.subTest(strategy=strategy):
                rc = run_sample(self.store, strategy, n=5, output_path=self.output,
                                seed=1, out=io.StringIO())
                self.assertEqual(rc, 0)
                records = self._records()
                self.assertIsNone(records[unpriced.session_id]["cost_estimate"])
                self.assertEqual(
                    records[priced.session_id]["cost_estimate"],
                    round(estimate_cost(self.store, priced.session_id).total_cost, 6),
                )

    def test_diverse_compares_unpriced_sessions_on_other_dimensions(self):
        scores = [
            _make_score("a", error_rate=1.0, cost_estimate=None, worst_score=1.0),
            _make_score("b", error_rate=1.0, cost_estimate=4.0, worst_score=0.9),
            _make_score("c", error_rate=0.0, cost_estimate=None, worst_score=0.1),
            _make_score("d", error_rate=1.0, cost_estimate=None, worst_score=0.8),
        ]
        picked = [s.session_id for s in _sample_diverse(scores, 3)]
        self.assertEqual(picked, ["a", "c", "b"])

    def test_sessions_without_model_usage_are_still_scored(self):
        meta = _add_session(self.store, errors=2, tool_calls=4, retries=3)
        score = self._score(meta)
        self.assertEqual(score.cost_estimate,
                         estimate_cost(self.store, meta.session_id).total_cost)
        self.assertEqual((score.tool_calls, score.error_rate), (7, 2 / 7))


# ---------------------------------------------------------------------------
# CLI registration
# ---------------------------------------------------------------------------

class TestSampleCLIRegistered(unittest.TestCase):
    def test_sample_in_help(self):
        import sys
        from agent_trace.cli import main
        old_argv = sys.argv
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        try:
            sys.argv = ["agent-strace", "--help-all"]
            sys.stdout = io.StringIO()
            sys.stderr = io.StringIO()
            try:
                main()
            except SystemExit:
                pass
            output = sys.stdout.getvalue() + sys.stderr.getvalue()
        finally:
            sys.argv = old_argv
            sys.stdout = old_stdout
            sys.stderr = old_stderr
        self.assertIn("sample", output)


if __name__ == "__main__":
    unittest.main()
