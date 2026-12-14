"""Tests for eval extensions: LLM judge scorer, dataset auto-sampling, eval --ci baseline."""

import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent_trace.eval.config import EvalConfig
from agent_trace.eval.dataset import DatasetEntry, add_entry, auto_populate, list_entries
from agent_trace.eval.runner import (
    EvalReport,
    _load_baseline,
    _save_baseline,
    _write_github_summary,
)
from agent_trace.eval.scorers import ScoreResult, run_scorer, score_llm_judge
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

_OPENER = "agent_trace.eval.scorers.no_redirect_opener"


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
        total_tokens=total_tokens,
        total_duration_ms=total_duration_ms,
    )
    store.create_session(meta)
    for ev in (events or []):
        store.append_event(session_id, ev)
    return meta


def _tool(name: str, ts: float = 0.0) -> TraceEvent:
    return TraceEvent(event_type=EventType.TOOL_CALL, timestamp=ts, data={"tool_name": name})


def _error(ts: float = 0.0) -> TraceEvent:
    return TraceEvent(event_type=EventType.ERROR, timestamp=ts, data={"message": "fail"})


def _write(path: str, ts: float = 0.0) -> TraceEvent:
    return TraceEvent(event_type=EventType.FILE_WRITE, timestamp=ts, data={"path": path})


def _make_report(scores: list[tuple[str, float, float, bool]]) -> EvalReport:
    """Build an EvalReport from (scorer, score, threshold, passed) tuples."""
    results = [
        ScoreResult(scorer=s, score=sc, threshold=th, passed=p, reason="")
        for s, sc, th, p in scores
    ]
    return EvalReport(
        session_id="test",
        results=results,
        config=EvalConfig.default(),
    )


# ---------------------------------------------------------------------------
# LLM judge scorer
# ---------------------------------------------------------------------------

class TestScoreLlmJudge(unittest.TestCase):
    def _events(self) -> list[TraceEvent]:
        return [_tool("Bash"), _tool("Read")]

    def _mock_urlopen(self, score: float = 0.9, reason: str = "looks good"):
        resp_body = json.dumps({
            "choices": [{"message": {"content": json.dumps({"score": score, "reason": reason})}}]
        }).encode()
        mock_resp = MagicMock()
        mock_resp.read.return_value = resp_body
        mock_resp.status = 200
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    def test_returns_score_from_llm(self):
        with post_opener(_OPENER, return_value=self._mock_urlopen(0.85)):
            result = score_llm_judge(
                self._events(),
                prompt="Did the agent complete the task?",
                base_url="http://localhost:11434/v1",
                api_key="test",
                model="llama3",
                threshold=0.80,
            )
        self.assertAlmostEqual(result.score, 0.85)
        self.assertTrue(result.passed)
        self.assertEqual(result.scorer, "llm_judge")

    def test_fails_below_threshold(self):
        with post_opener(_OPENER, return_value=self._mock_urlopen(0.5)):
            result = score_llm_judge(
                self._events(),
                prompt="Did the agent complete the task?",
                base_url="http://localhost:11434/v1",
                api_key="test",
                threshold=0.80,
            )
        self.assertFalse(result.passed)

    def test_missing_credentials_returns_failure(self):
        result = score_llm_judge(
            self._events(),
            prompt="test",
            base_url="",
            api_key="",
        )
        self.assertEqual(result.score, 0.0)
        self.assertFalse(result.passed)
        self.assertIn("required", result.reason)

    def test_http_error_returns_failure(self):
        import urllib.error
        with post_opener(_OPENER, side_effect=urllib.error.URLError("refused")):
            result = score_llm_judge(
                self._events(),
                prompt="test",
                base_url="http://localhost:11434/v1",
                api_key="key",
            )
        self.assertEqual(result.score, 0.0)
        self.assertFalse(result.passed)

    def test_malformed_json_response_returns_failure(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"choices": [{"message": {"content": "not json"}}]}'
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        with post_opener(_OPENER, return_value=mock_resp):
            result = score_llm_judge(
                self._events(),
                prompt="test",
                base_url="http://localhost:11434/v1",
                api_key="key",
            )
        self.assertEqual(result.score, 0.0)

    def test_score_clamped_to_0_1(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "choices": [{"message": {"content": json.dumps({"score": 1.5, "reason": "great"})}}]
        }).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        with post_opener(_OPENER, return_value=mock_resp):
            result = score_llm_judge(
                self._events(), prompt="test",
                base_url="http://localhost:11434/v1", api_key="key",
            )
        self.assertLessEqual(result.score, 1.0)

    def test_markdown_fences_stripped(self):
        content = "```json\n" + json.dumps({"score": 0.7, "reason": "ok"}) + "\n```"
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "choices": [{"message": {"content": content}}]
        }).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        with post_opener(_OPENER, return_value=mock_resp):
            result = score_llm_judge(
                self._events(), prompt="test",
                base_url="http://localhost:11434/v1", api_key="key",
            )
        self.assertAlmostEqual(result.score, 0.7)

    def test_dispatched_via_run_scorer(self):
        """llm_judge is reachable through the standard run_scorer dispatch."""
        import os
        events = self._events()
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "choices": [{"message": {"content": json.dumps({"score": 0.9, "reason": "ok"})}}]
        }).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        with post_opener(_OPENER, return_value=mock_resp):
            result = run_scorer(
                "llm_judge",
                {
                    "prompt": "Did the agent succeed?",
                    "base_url": "http://localhost:11434/v1",
                    "api_key": "key",
                    "model": "llama3",
                    "threshold": 0.8,
                },
                events,
            )
        self.assertEqual(result.scorer, "llm_judge")
        self.assertAlmostEqual(result.score, 0.9)

    def _model_sent(self, config: dict, env: dict) -> object:
        """Run llm_judge through run_scorer. Return the model in the POST body."""
        config = {"base_url": "http://localhost:11434/v1", "api_key": "key", **config}
        with patch.dict(os.environ, env), post_opener(_OPENER, return_value=self._mock_urlopen()) as opened:
            if "AGENT_STRACE_LLM_MODEL" not in env:
                os.environ.pop("AGENT_STRACE_LLM_MODEL", None)
            result = run_scorer("llm_judge", config, self._events())
        self.assertAlmostEqual(result.score, 0.9)
        return json.loads(opened.call_args[0][0].data)["model"]

    def test_run_scorer_model_comes_from_config_then_environment(self):
        """run_scorer took the model from the config only. It never read
        AGENT_STRACE_LLM_MODEL, and sent an empty or null model as it was."""
        llama = {"AGENT_STRACE_LLM_MODEL": "llama3"}
        cases = [
            ("config", {"model": "qwen2"}, llama, "qwen2"),
            ("environment", {}, llama, "llama3"),
            ("empty config model", {"model": ""}, llama, "llama3"),
            ("null config model", {"model": None}, llama, "llama3"),
            ("neither", {}, {}, "gpt-4o-mini"),
            ("empty environment", {}, {"AGENT_STRACE_LLM_MODEL": ""}, "gpt-4o-mini"),
            ("empty config model, no environment", {"model": ""}, {}, "gpt-4o-mini"),
        ]
        for label, config, env, expected in cases:
            with self.subTest(label):
                self.assertEqual(self._model_sent(config, env), expected)

    def test_redirect_is_a_failed_request(self):
        # urlopen re-sent the POST as a GET with no body and the key, and the
        # Location host's reply became the score.
        content = json.dumps({"score": 1.0, "reason": "from B"})
        servers = RedirectServers(self, reply={"choices": [{"message": {"content": content}}]})
        judged = score_llm_judge(self._events(), prompt="test", base_url=servers.b.url,
                                 api_key="judge-key")
        self.assertEqual((judged.score, judged.reason), (1.0, "from B"))
        for status in ALL_REDIRECTS:
            with self.subTest(status=status):
                servers.redirect(status)
                result = score_llm_judge(self._events(), prompt="test",
                                         base_url=servers.url, api_key="judge-key")
                detail = f"HTTP Error {status}: {HTTPStatus(status).phrase}{REDIRECT_NOTE}"
                self.assertEqual(result.reason, f"LLM request failed: {detail}")
                self.assertEqual(result.score, 0.0)
                self.assertFalse(result.passed)
                self.assertEqual(servers.a.methods(), ["POST"])
                self.assertEqual(servers.b.received(), [])


# ---------------------------------------------------------------------------
# Dataset auto-sampling
# ---------------------------------------------------------------------------

class TestDatasetAutoPopulate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = _make_store(self.tmp)
        self.ds_path = Path(self.tmp) / "test.jsonl"

    def test_has_errors_filter(self):
        now = time.time()
        _add_session(self.store, "s_err", [_error()], started_at=now - 100)
        _add_session(self.store, "s_ok", [_tool("Bash")], started_at=now - 100)
        added = auto_populate(self.store, self.ds_path, "has-errors", since_days=1)
        self.assertEqual(added, 1)
        entries = list_entries(self.ds_path)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].session_id, "s_err")

    def test_high_retry_filter(self):
        now = time.time()
        # 3 consecutive same-tool calls = 2 retries / 3 calls = 67% > 30%
        events = [_tool("Bash"), _tool("Bash"), _tool("Bash")]
        _add_session(self.store, "s_retry", events, started_at=now - 100)
        _add_session(self.store, "s_ok", [_tool("Bash"), _tool("Read")], started_at=now - 100)
        added = auto_populate(self.store, self.ds_path, "high-retry", since_days=1)
        self.assertEqual(added, 1)
        self.assertEqual(list_entries(self.ds_path)[0].session_id, "s_retry")

    def test_cost_above_filter(self):
        now = time.time()
        # The filter prices recorded usage, as `agent-strace cost` does. It
        # used to price meta.total_tokens at a flat $3 per million.
        _add_session(self.store, "s_expensive", _codex_events("s_expensive"),
                     total_tokens=100, started_at=now - 100)
        _add_session(self.store, "s_cheap", total_tokens=1_000_000, started_at=now - 100)
        cost = estimate_cost(self.store, "s_expensive").total_cost
        self.assertGreater(cost, 0)
        added = auto_populate(
            self.store, self.ds_path, f"cost-above:{cost * 0.999}", since_days=1
        )
        self.assertEqual(added, 1)
        self.assertEqual(list_entries(self.ds_path)[0].session_id, "s_expensive")
        self.assertEqual(
            auto_populate(self.store, self.ds_path, f"cost-above:{cost * 1.001}",
                          since_days=1),
            0,
        )

    def test_cost_above_skips_unpriceable_session(self):
        now = time.time()
        events = _codex_events("s_unpriced")
        events[0].data = ["list the files"]  # `agent-strace cost` refuses this
        _add_session(self.store, "s_unpriced", events, total_tokens=1_000_000,
                     started_at=now - 100)
        added = auto_populate(self.store, self.ds_path, "cost-above:0", since_days=1)
        self.assertEqual(added, 0)
        # The other filters still read the session.
        added = auto_populate(self.store, self.ds_path, "long-duration:30s", since_days=1)
        self.assertEqual(added, 1)

    def test_wide_blast_filter(self):
        now = time.time()
        events = [_write(f"src/file{i}.py") for i in range(11)]
        _add_session(self.store, "s_wide", events, started_at=now - 100)
        _add_session(self.store, "s_narrow", [_write("src/a.py")], started_at=now - 100)
        added = auto_populate(self.store, self.ds_path, "wide-blast", since_days=1)
        self.assertEqual(added, 1)
        self.assertEqual(list_entries(self.ds_path)[0].session_id, "s_wide")

    def test_long_duration_filter(self):
        now = time.time()
        _add_session(self.store, "s_long", total_duration_ms=600_000, started_at=now - 100)
        _add_session(self.store, "s_short", total_duration_ms=10_000, started_at=now - 100)
        added = auto_populate(self.store, self.ds_path, "long-duration:300s", since_days=1)
        self.assertEqual(added, 1)
        self.assertEqual(list_entries(self.ds_path)[0].session_id, "s_long")

    def test_low_eval_score_filter(self):
        now = time.time()
        _add_session(self.store, "s_bad", started_at=now - 100)
        _add_session(self.store, "s_good", started_at=now - 100)
        # Write eval.json for both
        (self.store.base_dir / "s_bad" / "eval.json").write_text(
            json.dumps({"results": [{"scorer": "x", "score": 0.3, "threshold": 1.0, "passed": False}]})
        )
        (self.store.base_dir / "s_good" / "eval.json").write_text(
            json.dumps({"results": [{"scorer": "x", "score": 0.95, "threshold": 1.0, "passed": True}]})
        )
        added = auto_populate(self.store, self.ds_path, "low-eval-score:0.5", since_days=1)
        self.assertEqual(added, 1)
        self.assertEqual(list_entries(self.ds_path)[0].session_id, "s_bad")

    def test_since_filter_excludes_old_sessions(self):
        now = time.time()
        _add_session(self.store, "s_old", [_error()], started_at=now - 86400 * 10)
        _add_session(self.store, "s_new", [_error()], started_at=now - 100)
        added = auto_populate(self.store, self.ds_path, "has-errors", since_days=1)
        self.assertEqual(added, 1)
        self.assertEqual(list_entries(self.ds_path)[0].session_id, "s_new")

    def test_no_duplicates_added(self):
        now = time.time()
        _add_session(self.store, "s_err", [_error()], started_at=now - 100)
        auto_populate(self.store, self.ds_path, "has-errors", since_days=1)
        added_second = auto_populate(self.store, self.ds_path, "has-errors", since_days=1)
        self.assertEqual(added_second, 0)
        self.assertEqual(len(list_entries(self.ds_path)), 1)

    def test_label_applied(self):
        now = time.time()
        _add_session(self.store, "s_err", [_error()], started_at=now - 100)
        auto_populate(self.store, self.ds_path, "has-errors", since_days=1, label="my-label")
        entries = list_entries(self.ds_path)
        self.assertEqual(entries[0].label, "my-label")

    def test_unknown_filter_returns_zero(self):
        now = time.time()
        _add_session(self.store, "s1", [_error()], started_at=now - 100)
        added = auto_populate(self.store, self.ds_path, "nonexistent-filter", since_days=1)
        self.assertEqual(added, 0)

    def test_cli_name_writes_to_trace_dir_datasets(self):
        import contextlib
        import io

        from agent_trace.cli import build_parser
        from agent_trace.eval import cmd_eval

        now = time.time()
        _add_session(self.store, "s_err", [_error()], started_at=now - 100)
        args = build_parser().parse_args([
            "--trace-dir", self.tmp,
            "eval", "dataset", "auto", "--name", "nightly", "--since", "1d",
        ])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cmd_eval(args), 0)
        entries = list_entries(Path(self.tmp) / "datasets" / "nightly.jsonl")
        self.assertEqual([e.session_id for e in entries], ["s_err"])


# ---------------------------------------------------------------------------
# eval --ci baseline
# ---------------------------------------------------------------------------

class TestEvalCiBaseline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_save_and_load_baseline(self):
        report = _make_report([
            ("no_errors", 1.0, 1.0, True),
            ("cost_under", 0.8, 0.9, False),
        ])
        path = str(Path(self.tmp) / "baseline.json")
        _save_baseline(path, report)
        loaded = _load_baseline(path)
        self.assertAlmostEqual(loaded["no_errors"], 1.0)
        self.assertAlmostEqual(loaded["cost_under"], 0.8)

    def _baseline_file(self, content: str | bytes) -> str:
        path = Path(self.tmp) / "baseline.json"
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return str(path)

    def test_load_missing_baseline_is_refused(self):
        path = str(Path(self.tmp) / "missing.json")
        with self.assertRaisesRegex(ValueError, "baseline not found"):
            _load_baseline(path)

    def test_load_malformed_baseline_is_refused(self):
        path = self._baseline_file("not json")
        with self.assertRaisesRegex(ValueError, "could not read baseline"):
            _load_baseline(path)

    def test_load_refuses_a_file_it_cannot_read(self):
        cases = {
            "empty": b"",
            "nested too deeply": b"[" * 1_000_000 + b"]" * 1_000_000,
            "not UTF-8": b'{"no_errors": 1.0, "note": "\xff"}',
            "UTF-8 BOM": b'\xef\xbb\xbf{"no_errors": 1.0}',
        }
        for label, content in cases.items():
            with self.subTest(label):
                path = self._baseline_file(content)
                with self.assertRaisesRegex(ValueError, "could not read baseline"):
                    _load_baseline(path)
        with self.subTest("directory"):
            with self.assertRaisesRegex(ValueError, "could not read baseline"):
                _load_baseline(self.tmp)

    def test_load_refuses_a_file_that_is_not_a_json_object(self):
        for text in ("[]", "[1]", '"text"', "null", "1"):
            with self.subTest(text=text):
                path = self._baseline_file(text)
                with self.assertRaisesRegex(ValueError, "must be a JSON object"):
                    _load_baseline(path)

    def test_load_refuses_a_score_that_is_not_a_finite_number(self):
        values = (
            "NaN", "Infinity", "-Infinity", "1e400", "1" + "0" * 400,
            "true", "false", "null", '"1.0"', '{"score": 1.0}', "[1.0]",
        )
        for value in values:
            with self.subTest(value=value[:12]):
                path = self._baseline_file('{"no_errors": %s}' % value)
                with self.assertRaisesRegex(
                    ValueError, "baseline score for 'no_errors' must be a finite number"
                ):
                    _load_baseline(path)

    def test_load_reads_ints_as_floats_and_keeps_other_scorers(self):
        path = self._baseline_file('{"no_errors": 1, "retired": 0.5}')
        loaded = _load_baseline(path)
        self.assertEqual(loaded, {"no_errors": 1.0, "retired": 0.5})
        self.assertIs(type(loaded["no_errors"]), float)
        self.assertEqual(_load_baseline(self._baseline_file("{}")), {})

    def test_github_summary_written(self):
        report = _make_report([
            ("no_errors", 0.9, 0.8, True),
            ("cost_under", 0.6, 0.8, False),
        ])
        baseline = {"no_errors": 0.7, "cost_under": 0.8}
        import os
        orig = os.getcwd()
        os.chdir(self.tmp)
        try:
            with patch.dict(os.environ, {}, clear=False) as env:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
                _write_github_summary(report, baseline, tolerance=0.0)
            summary = Path(".agent-traces/eval-summary.md").read_text()
        finally:
            os.chdir(orig)
        self.assertIn("agent-strace eval", summary)
        self.assertIn("no_errors", summary)
        self.assertIn("cost_under", summary)
        self.assertIn("FAIL", summary)

    def test_github_summary_pass(self):
        report = _make_report([("no_errors", 1.0, 1.0, True)])
        import os
        orig = os.getcwd()
        os.chdir(self.tmp)
        try:
            with patch.dict(os.environ, {}, clear=False) as env:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
                _write_github_summary(report, {}, tolerance=0.0)
            summary = Path(".agent-traces/eval-summary.md").read_text()
        finally:
            os.chdir(orig)
        self.assertIn("PASS", summary)

    def test_github_summary_shows_delta(self):
        report = _make_report([("no_errors", 0.9, 0.8, True)])
        baseline = {"no_errors": 0.7}
        import os
        orig = os.getcwd()
        os.chdir(self.tmp)
        try:
            with patch.dict(os.environ, {}, clear=False) as env:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
                _write_github_summary(report, baseline, tolerance=0.0)
            summary = Path(".agent-traces/eval-summary.md").read_text()
        finally:
            os.chdir(orig)
        # Delta should be +20%
        self.assertIn("+20%", summary)

    def test_github_summary_no_baseline_shows_dashes(self):
        report = _make_report([("no_errors", 1.0, 1.0, True)])
        import os
        orig = os.getcwd()
        os.chdir(self.tmp)
        try:
            with patch.dict(os.environ, {}, clear=False) as env:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
                _write_github_summary(report, {}, tolerance=0.0)
            summary = Path(".agent-traces/eval-summary.md").read_text()
        finally:
            os.chdir(orig)
        self.assertIn("—", summary)

    def test_github_step_summary_env_var_used_when_set(self):
        """When GITHUB_STEP_SUMMARY is set, write there instead of the local file."""
        import os, tempfile
        report = _make_report([("no_errors", 1.0, 1.0, True)])
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            gha_path = f.name
        try:
            orig_env = os.environ.get("GITHUB_STEP_SUMMARY")
            os.environ["GITHUB_STEP_SUMMARY"] = gha_path
            orig = os.getcwd()
            os.chdir(self.tmp)
            try:
                _write_github_summary(report, {}, tolerance=0.0)
            finally:
                os.chdir(orig)
                if orig_env is None:
                    os.environ.pop("GITHUB_STEP_SUMMARY", None)
                else:
                    os.environ["GITHUB_STEP_SUMMARY"] = orig_env

            content = Path(gha_path).read_text()
            self.assertIn("agent-strace eval", content)
            # Local fallback file must NOT have been written
            self.assertFalse((Path(self.tmp) / ".agent-traces" / "eval-summary.md").exists())
        finally:
            os.unlink(gha_path)


class TestEvalCiBaselineCommand(unittest.TestCase):
    """`eval ci --baseline` fails when it cannot use the baseline file."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.trace_dir = str(self.tmp / "traces")
        self.store = TraceStore(self.trace_dir)
        # 100 seconds against a 60 second limit scores 0.6, which passes 0.5.
        _add_session(self.store, "ci-session", [_tool("Bash", 1_000.0), _tool("Read", 1_100.0)])
        self.config = self.tmp / "evals.yaml"
        self.config.write_text(
            "scorers:\n  - type: duration_under\n    max_seconds: 60\n    threshold: 0.5\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _baseline(self, text: str) -> str:
        path = self.tmp / "baseline.json"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def _ci(self, *extra: str) -> tuple[int, str]:
        from agent_trace.cli import build_parser
        from agent_trace.eval import cmd_eval

        args = build_parser().parse_args([
            "--trace-dir", self.trace_dir, "eval", "ci", "ci-session",
            "--config", str(self.config), "--tolerance", "0.05", *extra,
        ])
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            code = cmd_eval(args)
        return code, stderr.getvalue()

    def test_missing_baseline_fails_after_the_table_and_eval_json(self):
        missing = str(self.tmp / "missing.json")
        code, stderr = self._ci("--baseline", missing)
        self.assertEqual(code, 1)
        self.assertIn(f"Baseline error: baseline not found: {missing}\n", stderr)
        self.assertIn("duration_under", stderr)
        self.assertNotIn("CI: PASS", stderr)
        self.assertTrue(self.store.eval_results_path("ci-session").exists())

    def test_baseline_score_that_is_not_a_finite_number_fails(self):
        for value in ("NaN", "-Infinity", "false", "null"):
            with self.subTest(value=value):
                code, stderr = self._ci("--baseline", self._baseline('{"duration_under": %s}' % value))
                self.assertEqual(code, 1)
                self.assertIn(
                    "Baseline error: baseline score for 'duration_under' must be a finite number",
                    stderr,
                )
                self.assertNotIn("CI: PASS", stderr)

    def test_refused_baseline_writes_no_github_summary(self):
        summary = self.tmp / "summary.md"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            code, stderr = self._ci(
                "--baseline", self._baseline('{"duration_under": NaN}'), "--github-summary"
            )
        self.assertEqual(code, 1)
        self.assertIn("Baseline error: ", stderr)
        self.assertFalse(summary.exists())

    def test_save_baseline_does_not_read_baseline(self):
        saved = self.tmp / "saved.json"
        code, stderr = self._ci(
            "--baseline", str(self.tmp / "missing.json"), "--save-baseline", str(saved)
        )
        self.assertEqual(code, 0)
        self.assertNotIn("Baseline error", stderr)
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), {"duration_under": 0.6})

    def test_repeated_scorers_keep_separate_baselines(self):
        with self.config.open("a", encoding="utf-8") as f:
            f.write("  - type: duration_under\n    max_seconds: 5\n    threshold: 0.01\n")
        saved = self.tmp / "saved.json"
        code, stderr = self._ci("--save-baseline", str(saved))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), {
            "duration_under [1]": 0.6, "duration_under [2]": 0.05,
        })
        self.assertEqual(self._ci("--baseline", str(saved))[0], 0)

        summary = self.tmp / "summary.md"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            baseline = self._baseline('{"duration_under [1]": 1, "duration_under [2]": 0.05}')
            code, stderr = self._ci("--baseline", baseline, "--github-summary")
        self.assertEqual(code, 1, stderr)
        self.assertIn("duration_under [1] regressed", stderr)
        self.assertIn("CI: FAIL — 1 scorer(s) failed", stderr)
        self.assertNotIn("duration_under [2] regressed", stderr)
        text = summary.read_text(encoding="utf-8")
        self.assertIn("`duration_under [1]` | 60% | 100% | -40%", text)
        self.assertIn("`duration_under [2]` | 5% | 5% | +0%", text)
        self.assertIn("**Result: FAIL**", text)

    def test_ambiguous_legacy_baseline_requires_resaving(self):
        with self.config.open("a", encoding="utf-8") as f:
            f.write("  - type: duration_under\n    max_seconds: 5\n    threshold: 0.01\n")
        summary = self.tmp / "summary.md"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            code, stderr = self._ci(
                "--baseline", self._baseline('{"duration_under": 0.05}'), "--github-summary"
            )
        self.assertEqual(code, 1)
        self.assertIn("Baseline error:", stderr)
        self.assertIn("--save-baseline", stderr)
        self.assertFalse(summary.exists())

    def test_numbered_baseline_cannot_choose_a_single_remaining_scorer(self):
        single = self.config.read_text(encoding="utf-8")
        with self.config.open("a", encoding="utf-8") as f:
            f.write("  - type: duration_under\n    max_seconds: 5\n    threshold: 0.01\n")
        saved = self.tmp / "repeated.json"
        self.assertEqual(self._ci("--save-baseline", str(saved))[0], 0)
        self.config.write_text(single, encoding="utf-8")
        summary = self.tmp / "summary.md"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            code, stderr = self._ci("--baseline", str(saved), "--github-summary")
        self.assertEqual(code, 1, stderr)
        self.assertIn("Baseline error:", stderr)
        self.assertIn("--save-baseline", stderr)
        self.assertFalse(summary.exists())

    def test_repeated_baseline_requires_the_exact_set_of_labels(self):
        with self.config.open("a", encoding="utf-8") as f:
            f.write("  - type: duration_under\n    max_seconds: 200\n    threshold: 0.5\n")
        summary = self.tmp / "summary.md"
        for suffixes in ((" [1]",), (" [1]", " [2]", " [3]"), (" [1]", " [3]"), ("", " [2]")):
            with self.subTest(suffixes=suffixes), patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
                saved = {"duration_under" + suffix: 0.1 for suffix in suffixes}
                code, stderr = self._ci("--baseline", self._baseline(json.dumps(saved)), "--github-summary")
                self.assertEqual(code, 1, stderr)
                self.assertIn("Baseline error:", stderr)
                self.assertIn("--save-baseline", stderr)
                self.assertFalse(summary.exists())

    def test_threshold_failure_does_not_hide_regressions_or_count_twice(self):
        with self.config.open("a", encoding="utf-8") as f:
            f.write("  - type: duration_under\n    max_seconds: 5\n    threshold: 0.5\n")
        summary = self.tmp / "summary.md"
        baseline = self._baseline('{"duration_under [1]": 1, "duration_under [2]": 0.6}')
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            code, stderr = self._ci("--baseline", baseline, "--github-summary")
        self.assertEqual(code, 1)
        self.assertIn("duration_under [1] regressed", stderr)
        self.assertIn("duration_under [2] regressed", stderr)
        self.assertIn("CI: FAIL — 2 scorer(s) failed", stderr)
        text = summary.read_text(encoding="utf-8")
        self.assertEqual(text.count("❌"), 2)
        self.assertIn("**Result: FAIL** — 2 scorer(s) failed", text)

    def test_valid_baseline_still_gates_on_regression(self):
        cases = (
            ('{"duration_under": 1}', 1),
            ('{"duration_under": 0.62, "retired": 1.0}', 0),
            ('{"retired [1]": 1.0, "retired [2]": 0.8}', 0),
            ("{}", 0),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                code, stderr = self._ci("--baseline", self._baseline(text))
                self.assertEqual(code, expected, stderr)
                self.assertNotIn("Baseline error", stderr)


if __name__ == "__main__":
    unittest.main()
