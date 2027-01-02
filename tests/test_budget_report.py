"""Tests for agent-strace budget-report (Issue #115)."""

from __future__ import annotations

import argparse
import io
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace.budget_report import (
    BudgetReport,
    SessionSpend,
    build_report,
    format_report_json,
    format_report_markdown,
    format_report_text,
    team_summary,
    cmd_budget_report,
    _parse_date,
    _read_postmortem,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

try:
    import _escapes
except ImportError:
    from tests import _escapes


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_store() -> tuple[TraceStore, str]:
    tmp = tempfile.mkdtemp()
    return TraceStore(Path(tmp)), tmp


def _add_session(store: TraceStore, started_at: float, agent_name: str = "test",
                 tool_calls: list[str] | None = None,
                 with_postmortem: bool = False,
                 budget: float | None = None) -> str:
    meta = SessionMeta(agent_name=agent_name, command="test")
    meta.started_at = started_at
    sp = store.create_session(meta)
    sid = sp.name
    # Fix the started_at in meta.json (create_session uses default_factory)
    meta2 = store.load_meta(sid)
    meta2.started_at = started_at
    store.update_meta(meta2)

    # Add some events
    events = [
        TraceEvent(event_type=EventType.SESSION_START, timestamp=started_at,
                   session_id=sid, data={}),
    ]
    for tool in (tool_calls or ["Read", "Write"]):
        events.append(TraceEvent(event_type=EventType.TOOL_CALL, timestamp=started_at + 1,
                                 session_id=sid, data={"tool_name": tool}))
    events.append(TraceEvent(event_type=EventType.SESSION_END, timestamp=started_at + 60,
                             session_id=sid, data={}))
    for e in events:
        store.append_event(sid, e)

    if with_postmortem:
        pm = {
            "session_id": sid,
            "reason": "budget_exceeded",
            "elapsed_seconds": 60.0,
            "cost_at_death": 4.50,
            "max_cost_dollars": budget or 5.0,
        }
        (store._session_dir(sid) / "watchdog-postmortem.json").write_text(json.dumps(pm))

    return sid


# ---------------------------------------------------------------------------
# _parse_date
# ---------------------------------------------------------------------------

class TestParseDate(unittest.TestCase):
    def test_iso_date(self):
        ts = _parse_date("2026-01-01")
        self.assertIsInstance(ts, float)
        self.assertGreater(ts, 0)

    def test_days_duration(self):
        before = time.time()
        ts = _parse_date("7d")
        after = time.time()
        self.assertAlmostEqual(ts, before - 7 * 86400, delta=5)

    def test_hours_duration(self):
        ts = _parse_date("24h")
        self.assertAlmostEqual(ts, time.time() - 24 * 3600, delta=5)

    def test_invalid_raises(self):
        with self.assertRaises(ValueError):
            _parse_date("not-a-date")

    def test_durations_and_utc_iso_dates(self):
        from datetime import datetime, timezone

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
                    self.assertEqual(_parse_date(value), now - expected_delta)

        expected_iso = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc).timestamp()
        for value in (
            "2026-12-05T12:00:00Z",
            "2026-12-05t12:00:00z",
            "2026-12-05T12:00:00",
            "2026-12-05T12:00:00+00:00",
        ):
            with self.subTest(value=value):
                self.assertEqual(_parse_date(value), expected_iso)

        self.assertEqual(
            _parse_date("2026-12-05"),
            datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc).timestamp(),
        )

    def test_non_finite_negative_and_empty_durations_raise(self):
        for bad in (
            "", "   ", "d", "xd", "infd", "nand", "-5d",
            "1e2d", "3M", "7\u017f", "\u0661d", "1" + "0" * 400 + "d", "2026-13-01",
        ):
            with self.subTest(bad=bad[:16]):
                with self.assertRaises(ValueError):
                    _parse_date(bad)

    def test_naive_iso_and_fmt_date_are_utc_away_from_utc(self):
        from datetime import datetime, timezone
        from agent_trace.budget_report import _fmt_date as budget_fmt_date
        from agent_trace.cognitive_debt import _fmt_date as debt_fmt_date
        from agent_trace.team_report import _fmt_date as team_fmt_date

        try:
            from test_models import use_time_zone
        except ImportError:
            from tests.test_models import use_time_zone

        use_time_zone(self, "<-12>12")
        ts = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(_parse_date("2026-12-01"), ts)
        self.assertEqual(budget_fmt_date(ts), "2026-12-01")
        self.assertEqual(team_fmt_date(ts), "2026-12-01")
        self.assertEqual(debt_fmt_date(ts), "2026-12-01")

    def test_cli_reports_invalid_window_without_traceback(self):
        import argparse
        import io
        from contextlib import redirect_stderr
        from agent_trace.budget_report import cmd_budget_report
        from agent_trace.team_report import cmd_team_report

        with tempfile.TemporaryDirectory() as tmp:
            b_args = argparse.Namespace(
                trace_dir=tmp, since="infd", until=None, format="text", team=None,
            )
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cmd_budget_report(b_args)
            self.assertEqual(rc, 1)
            self.assertIn("Error:", err.getvalue())

            t_args = argparse.Namespace(
                trace_dir=tmp, since="-5d", until=None, by="author",
                export="text", outlier_threshold=2.0,
            )
            err2 = io.StringIO()
            with redirect_stderr(err2):
                rc2 = cmd_team_report(t_args)
            self.assertEqual(rc2, 1)
            self.assertIn("Error:", err2.getvalue())


# ---------------------------------------------------------------------------
# _read_postmortem
# ---------------------------------------------------------------------------

class TestReadPostmortem(unittest.TestCase):
    def test_returns_none_when_absent(self):
        store, _ = _make_store()
        meta = SessionMeta(agent_name="t", command="t")
        sp = store.create_session(meta)
        sid = sp.name
        self.assertIsNone(_read_postmortem(store, sid))

    def test_returns_dict_when_present(self):
        store, _ = _make_store()
        meta = SessionMeta(agent_name="t", command="t")
        sp = store.create_session(meta)
        sid = sp.name
        pm = {"reason": "budget_exceeded", "cost_at_death": 3.0}
        (store._session_dir(sid) / "watchdog-postmortem.json").write_text(json.dumps(pm))
        result = _read_postmortem(store, sid)
        self.assertIsNotNone(result)
        self.assertEqual(result["reason"], "budget_exceeded")

    def test_returns_none_on_corrupt_json(self):
        store, _ = _make_store()
        meta = SessionMeta(agent_name="t", command="t")
        sp = store.create_session(meta)
        sid = sp.name
        (store._session_dir(sid) / "watchdog-postmortem.json").write_text("not json{{{")
        self.assertIsNone(_read_postmortem(store, sid))


# ---------------------------------------------------------------------------
# build_report
# ---------------------------------------------------------------------------

class TestBuildReport(unittest.TestCase):
    def test_empty_store(self):
        store, _ = _make_store()
        now = time.time()
        report = build_report(store, now - 7 * 86400, now)
        self.assertEqual(report.session_count, 0)
        self.assertEqual(report.total_cost, 0.0)

    def test_sessions_in_window_included(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3 * 86400)  # 3 days ago — in window
        _add_session(store, now - 10 * 86400)  # 10 days ago — outside window
        report = build_report(store, now - 7 * 86400, now)
        self.assertEqual(report.session_count, 1)

    def test_sessions_outside_window_excluded(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 10 * 86400)
        report = build_report(store, now - 7 * 86400, now)
        self.assertEqual(report.session_count, 0)

    def test_prior_window_populated(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3 * 86400)   # current window
        _add_session(store, now - 10 * 86400)  # prior window (7–14 days ago)
        report = build_report(store, now - 7 * 86400, now, include_prior=True)
        self.assertEqual(report.session_count, 1)
        self.assertEqual(report.prior_session_count, 1)

    def test_watchdog_terminated_detected(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 1 * 86400, with_postmortem=True, budget=5.0)
        report = build_report(store, now - 7 * 86400, now)
        self.assertEqual(len(report.watchdog_terminated_sessions), 1)

    def test_watchdog_savings_calculated(self):
        store, _ = _make_store()
        now = time.time()
        # Post-mortem says cost_at_death=4.50, budget=5.0 → savings=0.50
        _add_session(store, now - 1 * 86400, with_postmortem=True, budget=5.0)
        report = build_report(store, now - 7 * 86400, now)
        # Savings = budget - actual_cost (actual cost from estimate_cost, not pm)
        # Just verify it's non-negative
        self.assertGreaterEqual(report.watchdog_savings, 0.0)

    def test_tool_totals_aggregated(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 1 * 86400, tool_calls=["Bash", "Bash", "Read"])
        report = build_report(store, now - 7 * 86400, now)
        # Tool totals should have Bash and Read
        totals = report.tool_totals
        self.assertIn("Bash", totals)
        self.assertIn("Read", totals)

    def test_top_sessions_sorted_by_cost(self):
        store, _ = _make_store()
        now = time.time()
        for i in range(6):
            _add_session(store, now - i * 3600)
        report = build_report(store, now - 7 * 86400, now)
        top = report.top_sessions
        self.assertLessEqual(len(top), 5)
        # Verify descending order
        for i in range(len(top) - 1):
            self.assertGreaterEqual(top[i].cost, top[i + 1].cost)

    def test_multiple_sessions_cost_summed(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 1 * 86400)
        _add_session(store, now - 2 * 86400)
        _add_session(store, now - 3 * 86400)
        report = build_report(store, now - 7 * 86400, now)
        self.assertEqual(report.session_count, 3)
        self.assertAlmostEqual(report.total_cost, sum(s.cost for s in report.sessions))


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def _report_with_tool_cost(total_cost: float, tool_cost: float) -> BudgetReport:
    spend = SessionSpend(
        session_id="session-1",
        agent_name="agent",
        started_at=1.0,
        cost=total_cost,
        tool_breakdown={"Read": tool_cost},
    )
    return BudgetReport(window_start=0.0, window_end=86400.0, sessions=[spend])


class TestFormatReportText(unittest.TestCase):
    def _make_report(self, n_sessions=2, with_watchdog=False):
        store, _ = _make_store()
        now = time.time()
        for i in range(n_sessions):
            # Use (i+1)*3600 so all sessions are strictly before window_end=now
            _add_session(store, now - (i + 1) * 3600,
                         with_postmortem=(with_watchdog and i == 0), budget=5.0)
        return build_report(store, now - 7 * 86400, now)

    def test_empty_report(self):
        import io
        store, _ = _make_store()
        now = time.time()
        report = build_report(store, now - 7 * 86400, now)
        out = io.StringIO()
        format_report_text(report, out)
        self.assertIn("No sessions", out.getvalue())

    def test_contains_total_spend(self):
        import io
        report = self._make_report(2)
        out = io.StringIO()
        format_report_text(report, out)
        self.assertIn("Total spend", out.getvalue())

    def test_contains_session_count(self):
        import io
        report = self._make_report(3)
        out = io.StringIO()
        format_report_text(report, out)
        self.assertIn("Sessions:", out.getvalue())

    def test_watchdog_line_shown(self):
        import io
        report = self._make_report(2, with_watchdog=True)
        out = io.StringIO()
        format_report_text(report, out)
        self.assertIn("watchdog", out.getvalue())

    def test_week_over_week_delta_shown(self):
        import io
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3 * 86400)   # current
        _add_session(store, now - 10 * 86400)  # prior
        report = build_report(store, now - 7 * 86400, now)
        out = io.StringIO()
        format_report_text(report, out)
        text = out.getvalue()
        # Delta indicator should appear
        self.assertTrue("↑" in text or "↓" in text or "≈" in text)

    def test_zero_total_tool_percentage(self):
        out = io.StringIO()
        format_report_text(_report_with_tool_cost(0.0, 0.0), out)
        self.assertIn("Read", out.getvalue())
        self.assertIn("(0%)", out.getvalue())


class TestFormatReportMarkdown(unittest.TestCase):
    def test_markdown_headers(self):
        import io
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 1 * 86400)
        report = build_report(store, now - 7 * 86400, now)
        out = io.StringIO()
        format_report_markdown(report, out)
        text = out.getvalue()
        self.assertIn("## Budget Report", text)
        self.assertIn("### Top", text)

    def test_markdown_table_format(self):
        import io
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 1 * 86400)
        report = build_report(store, now - 7 * 86400, now)
        out = io.StringIO()
        format_report_markdown(report, out)
        text = out.getvalue()
        self.assertIn("|", text)  # table rows

    def test_markdown_empty(self):
        import io
        store, _ = _make_store()
        now = time.time()
        report = build_report(store, now - 7 * 86400, now)
        out = io.StringIO()
        format_report_markdown(report, out)
        self.assertIn("No sessions", out.getvalue())

    def test_zero_total_tool_percentage(self):
        out = io.StringIO()
        format_report_markdown(_report_with_tool_cost(0.0, 0.0), out)
        self.assertIn("| Read | $0.00 | 0% |", out.getvalue())


class TestToolPercentages(unittest.TestCase):
    def test_nonzero_percentages_are_preserved(self):
        report = _report_with_tool_cost(1.0, 0.3)

        text = io.StringIO()
        format_report_text(report, text)
        self.assertIn("$0.30  (30%)", text.getvalue())

        markdown = io.StringIO()
        format_report_markdown(report, markdown)
        self.assertIn("| Read | $0.30 | 30% |", markdown.getvalue())


class TestFormatReportJson(unittest.TestCase):
    def test_json_structure(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 1 * 86400)
        report = build_report(store, now - 7 * 86400, now)
        data = json.loads(format_report_json(report))
        self.assertIn("total_cost", data)
        self.assertIn("session_count", data)
        self.assertIn("top_sessions", data)
        self.assertIn("tool_totals", data)
        self.assertIn("watchdog_savings", data)

    def test_json_empty_report(self):
        store, _ = _make_store()
        now = time.time()
        report = build_report(store, now - 7 * 86400, now)
        data = json.loads(format_report_json(report))
        self.assertEqual(data["session_count"], 0)
        self.assertEqual(data["total_cost"], 0.0)


# ---------------------------------------------------------------------------
# CLI: cmd_budget_report
# ---------------------------------------------------------------------------

class TestCmdBudgetReport(unittest.TestCase):
    def _args(self, store_dir, fmt="text", since=None, until=None):
        import argparse
        args = argparse.Namespace()
        args.trace_dir = store_dir
        args.format = fmt
        args.since = since
        args.until = until
        args.endpoint = None
        return args

    def test_returns_0_on_empty_store(self):
        store, _ = _make_store()
        args = self._args(store.base_dir)
        result = cmd_budget_report(args)
        self.assertEqual(result, 0)

    def test_endpoint_is_accepted_with_one_warning(self):
        store, _ = _make_store()
        _add_session(store, time.time() - 3600)
        runs = {}
        for endpoint in (None, "http://127.0.0.1:9/"):
            args = self._args(store.base_dir, fmt="json")
            args.endpoint = endpoint
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.stdout", out), patch("sys.stderr", err):
                runs[endpoint] = (cmd_budget_report(args), out.getvalue(), err.getvalue())
        self.assertEqual(runs[None][0::2], (0, ""))
        code, out, err = runs["http://127.0.0.1:9/"]
        self.assertEqual(code, 0)
        self.assertEqual(err, "budget-report: --endpoint is not used yet; reading the local store\n")
        # The report is the local one, with or without --endpoint.
        self.assertEqual(json.loads(out)["session_count"], 1)
        self.assertEqual(json.loads(out)["session_count"], json.loads(runs[None][1])["session_count"])
        # A refused date keeps its exit code and its Error line.
        args = self._args(store.base_dir, since="bogus")
        args.endpoint = "http://127.0.0.1:9/"
        err = io.StringIO()
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", err):
            self.assertEqual(cmd_budget_report(args), 1)
        self.assertEqual(err.getvalue().splitlines()[0],
                         "budget-report: --endpoint is not used yet; reading the local store")
        self.assertTrue(err.getvalue().splitlines()[1].startswith("Error: "))

    def test_returns_0_with_sessions(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 1 * 86400)
        args = self._args(store.base_dir)
        result = cmd_budget_report(args)
        self.assertEqual(result, 0)

    def test_json_format(self):
        import io
        from unittest.mock import patch
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 1 * 86400)
        args = self._args(store.base_dir, fmt="json")
        captured = io.StringIO()
        with patch("sys.stdout", captured):
            cmd_budget_report(args)
        data = json.loads(captured.getvalue())
        self.assertIn("total_cost", data)

    def test_markdown_format(self):
        import io
        from unittest.mock import patch
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 1 * 86400)
        args = self._args(store.base_dir, fmt="markdown")
        captured = io.StringIO()
        with patch("sys.stdout", captured):
            cmd_budget_report(args)
        self.assertIn("## Budget Report", captured.getvalue())

    def test_custom_since_until(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3 * 86400)
        args = self._args(store.base_dir, since="7d", until="1d")
        result = cmd_budget_report(args)
        self.assertEqual(result, 0)


class TestTeamSummary(unittest.TestCase):
    def _make_spends(self):
        return [
            SessionSpend("s1", "agent-a", time.time(), 1.0, {}, team="backend"),
            SessionSpend("s2", "agent-b", time.time(), 2.0, {}, team="backend"),
            SessionSpend("s3", "agent-c", time.time(), 0.5, {}, team="frontend"),
            SessionSpend("s4", "agent-d", time.time(), 0.3, {}, team=""),
        ]

    def test_groups_by_team(self):
        spends = self._make_spends()
        summary = team_summary(spends)
        self.assertIn("backend", summary)
        self.assertIn("frontend", summary)
        self.assertIn("(unassigned)", summary)

    def test_cost_aggregated_per_team(self):
        spends = self._make_spends()
        summary = team_summary(spends)
        self.assertAlmostEqual(summary["backend"]["cost"], 3.0)
        self.assertAlmostEqual(summary["frontend"]["cost"], 0.5)

    def test_session_count_per_team(self):
        spends = self._make_spends()
        summary = team_summary(spends)
        self.assertEqual(summary["backend"]["sessions"], 2)
        self.assertEqual(summary["frontend"]["sessions"], 1)

    def test_agent_count_per_team(self):
        spends = self._make_spends()
        summary = team_summary(spends)
        self.assertEqual(summary["backend"]["agents"], 2)

    def test_sorted_by_cost_descending(self):
        spends = self._make_spends()
        summary = team_summary(spends)
        costs = [v["cost"] for v in summary.values()]
        self.assertEqual(costs, sorted(costs, reverse=True))

    def test_empty_sessions(self):
        self.assertEqual(team_summary([]), {})


class TestTeamBudgetFilter(unittest.TestCase):
    def _args(self, trace_dir, team=""):
        import argparse
        args = argparse.Namespace()
        args.trace_dir = str(trace_dir)
        args.format = "text"
        args.since = None
        args.until = None
        args.team = team
        return args

    def test_team_filter_excludes_other_teams(self):
        import io, tempfile
        from unittest.mock import patch
        tmpdir = tempfile.mkdtemp()
        store = TraceStore(tmpdir)
        now = time.time()

        # Add two sessions with different teams
        for team in ("alpha", "beta"):
            meta = SessionMeta(agent_name=f"agent-{team}")
            meta.team = team
            meta.started_at = now - 86400
            meta.ended_at = now
            store.create_session(meta)
            store.update_meta(meta)

        args = self._args(tmpdir, team="alpha")
        captured = io.StringIO()
        with patch("sys.stdout", captured):
            cmd_budget_report(args)
        output = captured.getvalue()
        self.assertIn("agent-alpha", output)
        self.assertNotIn("agent-beta", output)

    def test_team_breakdown_shown_in_text_output(self):
        import io, tempfile
        from unittest.mock import patch
        tmpdir = tempfile.mkdtemp()
        store = TraceStore(tmpdir)
        now = time.time()

        for team in ("alpha", "beta"):
            meta = SessionMeta(agent_name=f"agent-{team}")
            meta.team = team
            meta.started_at = now - 86400
            meta.ended_at = now
            store.create_session(meta)
            store.update_meta(meta)

        args = self._args(tmpdir)
        captured = io.StringIO()
        with patch("sys.stdout", captured):
            cmd_budget_report(args)
        output = captured.getvalue()
        self.assertIn("Cost by team", output)
        self.assertIn("alpha", output)
        self.assertIn("beta", output)


def _spend_report(name="agent", tool="Read", team=""):
    spend = SessionSpend(session_id="s1", agent_name=name, started_at=0.0, cost=1.0,
                         tool_breakdown={tool: 1.0}, team=team)
    return BudgetReport(window_start=0.0, window_end=86400.0, sessions=[spend])


def _render_text(report):
    out = io.StringIO()
    format_report_text(report, out)
    return out.getvalue()


def _render_markdown(report):
    out = io.StringIO()
    format_report_markdown(report, out)
    return out.getvalue()


# (label, kind, build): build(value) returns a report with value in the place
# the label names. The kinds are in tests/_escapes.py.
BUDGET_TEXT_CASES = [
    ("agent name", "text", lambda v: _spend_report(name=v)),
    ("tool name", "text", lambda v: _spend_report(tool=v)),
    ("team name", "text", lambda v: _spend_report(team=v)),
]

BUDGET_MARKDOWN_CASES = [
    ("agent name", "text", lambda v: _spend_report(name=v)),
    ("tool name", "text", lambda v: _spend_report(tool=v)),
]

# (label, cut, build): the report keeps cut characters of the value the label
# names.
BUDGET_CUTS = [
    ("agent name", 30, lambda v: _spend_report(name=v)),
]


class TestTraceTextShowsAsText(unittest.TestCase):
    """An agent name, a tool name or a team name in a trace can hold escape
    codes and line breaks. budget-report shows them as text. The JSON keeps the
    raw text."""

    def test_each_value_shows_escapes_as_text(self):
        for render, cases in ((_render_text, BUDGET_TEXT_CASES),
                              (_render_markdown, BUDGET_MARKDOWN_CASES)):
            with self.subTest(render=render.__name__):
                _escapes.check_each_value(self, cases, render)

    def test_plain_text_prints_unchanged(self):
        for render, cases in ((_render_text, BUDGET_TEXT_CASES),
                              (_render_markdown, BUDGET_MARKDOWN_CASES)):
            with self.subTest(render=render.__name__):
                _escapes.check_plain_text_unchanged(self, cases, render)

    def test_value_as_long_as_the_cut_shows_in_full(self):
        for render in (_render_text, _render_markdown):
            with self.subTest(render=render.__name__):
                _escapes.check_each_cut(self, BUDGET_CUTS, render)

    def test_sgr_code_shows_as_text(self):
        for render in (_render_text, _render_markdown):
            with self.subTest(render=render.__name__):
                output = render(_spend_report(name="a\x1b[8mhidden"))
                self.assertIn(r"a\x1b[8mhidden", output)
                self.assertNotIn("\x1b", output)

    def _run(self, fmt):
        store, tmp = _make_store()
        self.addCleanup(shutil.rmtree, tmp, True)
        _add_session(store, time.time() - 3600, agent_name=_escapes.PAYLOAD,
                     tool_calls=[_escapes.PAYLOAD])
        args = argparse.Namespace(trace_dir=tmp, format=fmt, since=None, until=None,
                                  endpoint=None)
        captured = io.StringIO()
        with patch("sys.stdout", captured):
            self.assertEqual(cmd_budget_report(args), 0)
        return captured.getvalue()

    def test_trace_text_shows_as_text_in_text_and_markdown(self):
        for fmt in ("text", "markdown"):
            with self.subTest(fmt=fmt):
                output = self._run(fmt)
                self.assertGreaterEqual(output.count(_escapes.PAYLOAD_TEXT), 2)
                for line in output.split("\n"):
                    self.assertTrue(line.isprintable(), ascii(line))

    def test_json_keeps_the_raw_text(self):
        data = json.loads(self._run("json"))
        self.assertEqual(data["top_sessions"][0]["agent_name"], _escapes.PAYLOAD)
        self.assertIn(_escapes.PAYLOAD, data["tool_totals"])


if __name__ == "__main__":
    unittest.main()
