"""Tests for team cost attribution reports."""

from __future__ import annotations

import argparse
import csv
import io
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace.cli import build_parser
from agent_trace.cost import estimate_cost
from agent_trace.event_data import NonObjectEventDataError
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore
from agent_trace.team_report import (
    SessionAttribution,
    TeamReport,
    build_team_report,
    cmd_team_report,
    format_team_report_csv,
    format_team_report_json,
    format_team_report_text,
)

try:
    import _escapes
except ImportError:
    from tests import _escapes


try:
    from test_cost import _codex_events
    from _write_calls import listed_write_calls, patch_text
except ImportError:  # pragma: no cover - package-style test discovery
    from tests.test_cost import _codex_events
    from tests._write_calls import listed_write_calls, patch_text


def _make_store() -> tuple[TraceStore, str]:
    tmp = tempfile.mkdtemp()
    return TraceStore(Path(tmp)), tmp


def _add_session(
    store: TraceStore,
    started_at: float,
    branch: str = "main",
    files: list[str] | None = None,
    prompt_size: int = 2000,
    fallback_user: str = "local-user",
    calls: list[tuple[str, dict]] | None = None,
    extra: list[TraceEvent] | None = None,
) -> str:
    meta = SessionMeta(agent_name="agent", command="agent")
    meta.started_at = started_at
    meta.attribution = {
        "git_branch": branch,
        "working_dir": str(store.base_dir),
        "os_user": fallback_user,
    }
    store.create_session(meta)
    store.update_meta(meta)
    sid = meta.session_id

    events = [
        TraceEvent(
            event_type=EventType.SESSION_START,
            timestamp=started_at,
            session_id=sid,
            data={},
        ),
        TraceEvent(
            event_type=EventType.USER_PROMPT,
            timestamp=started_at + 1,
            session_id=sid,
            data={"prompt": "x" * prompt_size},
        ),
    ]
    steps = [("Write", {"file_path": path}) for path in files or []] + list(calls or [])
    for i, (tool_name, arguments) in enumerate(steps):
        events.append(TraceEvent(
            event_type=EventType.TOOL_CALL,
            timestamp=started_at + 2 + i,
            session_id=sid,
            data={"tool_name": tool_name, "arguments": arguments},
        ))
    for i, event in enumerate(extra or [], start=len(steps)):
        event.session_id = sid
        event.timestamp = started_at + 2 + i
        events.append(event)
    events.append(TraceEvent(
        event_type=EventType.ASSISTANT_RESPONSE,
        timestamp=started_at + 20,
        session_id=sid,
        data={"text": "y" * prompt_size},
    ))
    events.append(TraceEvent(
        event_type=EventType.SESSION_END,
        timestamp=started_at + 30,
        session_id=sid,
        data={},
    ))
    for ev in events:
        store.append_event(sid, ev)
    return sid


def _fake_git(author_by_file: dict[str, str], fallback_email: str = "fallback@example.com"):
    def fake(cwd, *args):
        if args == ("config", "user.email"):
            return fallback_email
        if len(args) >= 5 and args[:3] == ("log", "-1", "--format=%ae"):
            return author_by_file.get(args[-1], "")
        return ""
    return fake


class TestBuildTeamReport(unittest.TestCase):
    def test_groups_cost_by_git_author_with_file_shares(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, files=["a.py", "b.py", "c.py"])

        with patch("agent_trace.team_report._git", _fake_git({
            "a.py": "alice@example.com",
            "b.py": "bob@example.com",
            "c.py": "alice@example.com",
        })):
            report = build_team_report(store, now - 86400, now)

        self.assertIn("alice@example.com", report.rows)
        self.assertIn("bob@example.com", report.rows)
        self.assertAlmostEqual(report.rows["alice@example.com"]["sessions"], 2 / 3)
        self.assertAlmostEqual(report.rows["bob@example.com"]["sessions"], 1 / 3)
        self.assertGreater(report.rows["alice@example.com"]["cost"], report.rows["bob@example.com"]["cost"])

    def test_groups_by_branch(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, branch="feat/payments", files=["a.py"])

        with patch("agent_trace.team_report._git", _fake_git({"a.py": "alice@example.com"})):
            report = build_team_report(store, now - 86400, now, group_by="branch")

        self.assertIn("feat/payments", report.rows)

    def test_groups_by_pr_from_branch_name(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, branch="feature/pr-412-payments", files=["a.py"])

        with patch("agent_trace.team_report._git", _fake_git({"a.py": "alice@example.com"})):
            report = build_team_report(store, now - 86400, now, group_by="pr")

        self.assertIn("#412", report.rows)

    def test_date_filter_excludes_old_sessions(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, files=["new.py"])
        _add_session(store, now - 10 * 86400, files=["old.py"])

        with patch("agent_trace.team_report._git", _fake_git({
            "new.py": "new@example.com",
            "old.py": "old@example.com",
        })):
            report = build_team_report(store, now - 86400, now)

        self.assertIn("new@example.com", report.rows)
        self.assertNotIn("old@example.com", report.rows)

    def test_a_text_editor_view_is_not_a_modified_file(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, calls=[
            ("str_replace_editor", {"command": "view", "path": "viewed.py"}),
            ("Str_Replace_Based_Edit_Tool", {"command": "view", "path": "src"}),
            ("mcp__editor__str_replace_editor", {"command": "view", "path": "viewed.py"}),
            ("str_replace_editor", {"command": "str_replace", "path": "edited.py"}),
            ("str_replace_based_edit_tool", {"command": "undo_edit", "path": "undone.py"}),
            ("str_replace_editor", {"path": "no_command.py"}),
        ])

        with patch("agent_trace.team_report._git", _fake_git({
            "viewed.py": "viewer@example.com",
            "src": "viewer@example.com",
            "edited.py": "editor@example.com",
            "undone.py": "editor@example.com",
            "no_command.py": "editor@example.com",
        })):
            report = build_team_report(store, now - 86400, now)

        self.assertEqual(list(report.rows), ["editor@example.com"])
        self.assertEqual(report.sessions[0].files, ["edited.py", "undone.py", "no_command.py"])

    def test_a_call_that_writes_nothing_is_not_a_modified_file(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, calls=[
            ("Read", {"file_path": "read.py"}),
            ("Grep", {"pattern": "x", "path": "searched.py"}),
            ("str_replace_editor", {"command": "rename", "path": "renamed.py"}),
        ])
        with patch("agent_trace.team_report._git", _fake_git({"renamed.py": "editor@example.com"})):
            report = build_team_report(store, now - 86400, now)
        self.assertEqual(report.sessions[0].files, ["renamed.py"])

    def test_every_write_tool_names_a_modified_file(self):
        now = time.time()
        for name, arguments in listed_write_calls("src/a.py"):
            with self.subTest(name=name):
                store, _ = _make_store()
                _add_session(store, now - 3600, calls=[("Read", {"file_path": "src/read.py"}), (name, arguments)])
                with patch("agent_trace.team_report._git", _fake_git({
                    "src/a.py": "writer@example.com",
                    "src/read.py": "reader@example.com",
                })):
                    report = build_team_report(store, now - 86400, now)
                self.assertEqual(report.sessions[0].files, ["src/a.py"])
                self.assertEqual(list(report.rows), ["writer@example.com"])

    @staticmethod
    def _patch_call(event_id: str, *sections: tuple[str, str]) -> TraceEvent:
        return TraceEvent(event_type=EventType.TOOL_CALL, event_id=event_id,
                          data={"tool_name": "apply_patch", "arguments": {"command": patch_text(*sections)}})

    @staticmethod
    def _result(parent_id: str, event_type=EventType.TOOL_RESULT, data=None) -> TraceEvent:
        return TraceEvent(event_type=event_type, parent_id=parent_id, data=data if data is not None else {})

    def test_a_patch_names_each_file_it_changed_unless_it_failed(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, extra=[
            self._patch_call("ok", ("Add", "new.py"), ("Update", "old.py")),
            self._result("ok", data={"exit_code": 0}),
            self._patch_call("error", ("Update", "errored.py")),
            self._result("error", EventType.ERROR, {"error": "no match"}),
            self._patch_call("declined", ("Update", "declined.py")),
            self._result("declined", data={"is_error": True}),
        ])
        with patch("agent_trace.team_report._git", _fake_git({}, fallback_email="")):
            report = build_team_report(store, now - 86400, now)
        self.assertEqual(report.sessions[0].files, ["new.py", "old.py"])

    def test_a_result_that_is_not_an_object_refuses_only_a_session_with_a_patch(self):
        now = time.time()
        store, _ = _make_store()
        _add_session(store, now - 3600, files=["a.py"], extra=[self._result("x", data=["ok"])])
        with patch("agent_trace.team_report._git", _fake_git({}, fallback_email="")):
            report = build_team_report(store, now - 86400, now)
        self.assertEqual(report.sessions[0].files, ["a.py"])

        for event_type in (EventType.TOOL_RESULT, EventType.ERROR):
            with self.subTest(event_type=event_type.value):
                store, _ = _make_store()
                _add_session(store, now - 3600, extra=[
                    self._patch_call("p", ("Update", "a.py")),
                    self._result("p", event_type, data=["ok"]),
                ])
                with patch("agent_trace.team_report._git", _fake_git({}, fallback_email="")):
                    with self.assertRaises(NonObjectEventDataError):
                        build_team_report(store, now - 86400, now)

    def test_a_call_named_for_writing_still_names_its_files(self):
        # A call the shared rule does not count keeps the report's old rule:
        # a name with write or edit in it writes the files it names, unless
        # it is a text editor view.
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, calls=[
            ("notebook_edit", {"file_path": "notebook.ipynb"}),
            ("mcp__srv__edit_block", {"file_path": "block.py", "filePath": "other_block.py"}),
            ("rewrite_notes", {"uri": "notes.md"}),
            ("mcp__srv__edit", {"path": "srv.py"}),
            ("TodoWrite", {"todos": [{"content": "plan"}]}),
            ("Read", {"file_path": "read.py"}),
        ])
        with patch("agent_trace.team_report._git", _fake_git({}, fallback_email="")):
            report = build_team_report(store, now - 86400, now)
        self.assertEqual(report.sessions[0].files,
                         ["notebook.ipynb", "block.py", "other_block.py", "notes.md", "srv.py"])

    def test_falls_back_when_git_has_no_author(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, files=["a.py"], fallback_user="local-user")

        with patch("agent_trace.team_report._git", _fake_git({}, fallback_email="")):
            report = build_team_report(store, now - 86400, now)

        self.assertIn("local-user", report.rows)

    def test_outliers_use_threshold(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, files=["small.py"], prompt_size=200)
        _add_session(store, now - 1800, files=["large.py"], prompt_size=20000)

        with patch("agent_trace.team_report._git", _fake_git({
            "small.py": "alice@example.com",
            "large.py": "alice@example.com",
        })):
            report = build_team_report(store, now - 86400, now, outlier_threshold=1.2)

        self.assertEqual(len(report.outliers), 1)


class TestFormatTeamReport(unittest.TestCase):
    def _report(self):
        store, _ = _make_store()
        now = time.time()
        _add_session(store, now - 3600, branch="feat/pr-99", files=["a.py"], prompt_size=20000)
        _add_session(store, now - 1800, branch="main", files=["b.py"], prompt_size=200)
        with patch("agent_trace.team_report._git", _fake_git({
            "a.py": "alice@example.com",
            "b.py": "bob@example.com",
        })):
            return build_team_report(store, now - 86400, now, outlier_threshold=1.2)

    def test_text_contains_table_and_outlier_hint(self):
        report = self._report()
        out = io.StringIO()
        format_team_report_text(report, out)
        text = out.getvalue()
        self.assertIn("Team Agent Cost Report", text)
        self.assertIn("alice@example.com", text)
        self.assertIn("agent-strace lint", text)

    def test_csv_output_has_rows(self):
        report = self._report()
        rows = list(csv.DictReader(io.StringIO(format_team_report_csv(report))))
        self.assertEqual(rows[0]["group_by"], "author")
        self.assertIn(rows[0]["group"], {"alice@example.com", "bob@example.com"})

    def test_json_output_is_valid(self):
        report = self._report()
        data = json.loads(format_team_report_json(report))
        self.assertEqual(data["group_by"], "author")
        self.assertIn("rows", data)


class TestTeamReportCLI(unittest.TestCase):
    def _args(self, trace_dir, by="author", export="text", since=None, until=None):
        return argparse.Namespace(
            trace_dir=str(trace_dir),
            by=by,
            export=export,
            since=since,
            until=until,
            outlier_threshold=2.0,
        )

    def test_cmd_team_report_csv(self):
        store, tmp = _make_store()
        now = time.time()
        _add_session(store, now - 3600, files=["a.py"])
        args = self._args(tmp, export="csv")

        captured = io.StringIO()
        with patch("agent_trace.team_report._git", _fake_git({"a.py": "alice@example.com"})):
            with patch("sys.stdout", captured):
                result = cmd_team_report(args)

        self.assertEqual(result, 0)
        self.assertIn("group_by,group,sessions", captured.getvalue())

    def test_json_writes_counts_as_integers_and_costs_as_floats(self):
        store, tmp = _make_store()
        self.addCleanup(shutil.rmtree, tmp, True)
        now = time.time()
        _add_session(store, now - 3600, branch="main", files=["a.py"])
        _add_session(store, now - 1800, branch="main", files=["b.py", "c.py", "d.py"])
        authors = {"a.py": "alice@example.com", "b.py": "alice@example.com",
                   "c.py": "bob@example.com", "d.py": "bob@example.com"}
        for by in ("branch", "author"):
            with self.subTest(by=by):
                captured = io.StringIO()
                with patch("agent_trace.team_report._git", _fake_git(authors)):
                    with patch("sys.stdout", captured):
                        self.assertEqual(cmd_team_report(self._args(tmp, by=by, export="json")), 0)
                data = json.loads(captured.getvalue())
                for key in ("total_sessions", "total_tool_calls", "unpriced_sessions"):
                    self.assertIs(type(data[key]), int, key)
                self.assertEqual(data["total_sessions"], 2)
                self.assertIs(type(data["total_cost"]), float)
                rows = {row["group"]: row for row in data["rows"]}
                for row in rows.values():
                    self.assertIs(type(row["cost"]), float)
                    self.assertIs(type(row["avg_session"]), float)
                    self.assertIs(type(row["unpriced_sessions"]), int)
                if by == "branch":
                    self.assertEqual((rows["main"]["sessions"], rows["main"]["tool_calls"]), (2, 4))
                    self.assertIs(type(rows["main"]["sessions"]), int)
                    self.assertIs(type(rows["main"]["tool_calls"]), int)
                else:
                    # alice wrote a.py and one of the other session's three files.
                    alice, bob = rows["alice@example.com"], rows["bob@example.com"]
                    self.assertAlmostEqual(alice["sessions"], 1 + 1 / 3)
                    self.assertAlmostEqual(bob["sessions"], 2 / 3)
                    self.assertIs(type(alice["tool_calls"]), int)
                    self.assertEqual(alice["tool_calls"] + bob["tool_calls"], 4)

    def test_an_outlier_threshold_that_is_not_above_0_is_refused(self):
        store, tmp = _make_store()
        self.addCleanup(shutil.rmtree, tmp, True)
        _add_session(store, time.time() - 3600, files=["a.py"])
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value):
                args = build_parser().parse_args(
                    ["--trace-dir", tmp, "team-report", "--outlier-threshold", value]
                )
                out, err = io.StringIO(), io.StringIO()
                with patch("sys.stdout", out), patch("sys.stderr", err):
                    self.assertEqual(cmd_team_report(args), 1)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(
                    err.getvalue(),
                    f"Error: --outlier-threshold must be a finite number above 0, not {float(value):g}\n",
                )
        args = build_parser().parse_args(["--trace-dir", tmp, "team-report", "--outlier-threshold", "0.5"])
        with patch("agent_trace.team_report._git", _fake_git({"a.py": "alice@example.com"})):
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(cmd_team_report(args), 0)

    def test_parser_registers_team_report(self):
        parser = build_parser()
        args = parser.parse_args(["team-report", "--by", "branch", "--export", "csv"])
        self.assertEqual(args.command, "team-report")
        self.assertEqual(args.by, "branch")
        self.assertEqual(args.export, "csv")


def _add_codex_session(
    store: TraceStore, started_at: float, branch: str, prompt_data=None
) -> str:
    """A session with recorded token usage; list prompt data makes `cost` refuse it."""
    meta = SessionMeta(agent_name="codex", command="codex")
    meta.started_at = started_at
    meta.attribution = {"git_branch": branch, "working_dir": str(store.base_dir)}
    store.create_session(meta)
    events = _codex_events(meta.session_id)
    if prompt_data is not None:
        events[0].data = prompt_data
    for event in events:
        store.append_event(meta.session_id, event)
    return meta.session_id


class TestTeamReportUnpricedSessions(unittest.TestCase):
    """Costs are the `agent-strace cost` totals; refused sessions are not $0."""

    def setUp(self):
        self.store, tmp = _make_store()
        self.now = time.time()

    def _report(self):
        with patch("agent_trace.team_report._git", _fake_git({})):
            return build_team_report(
                self.store, self.now - 86400, self.now, group_by="branch"
            )

    def test_unpriceable_sessions_are_left_out_of_totals(self):
        priced = _add_codex_session(self.store, self.now - 300, "main")
        _add_codex_session(self.store, self.now - 200, "feat/x", prompt_data=[])
        broken = _add_codex_session(self.store, self.now - 100, "feat/x")
        with open(self.store.base_dir / broken / "events.ndjson", "a") as f:
            f.write("not json\n")
        want = estimate_cost(self.store, priced).total_cost

        report = self._report()
        costs = {s.session_id: s.cost for s in report.sessions}
        self.assertEqual(costs.pop(priced), want)
        self.assertEqual(list(costs.values()), [None, None])
        self.assertEqual(report.unpriced_sessions, 2)
        self.assertEqual(report.total_cost, want)
        self.assertEqual(report.avg_cost, want)
        self.assertEqual(report.rows["main"]["cost"], want)
        self.assertEqual(report.rows["main"]["avg_session"], want)
        self.assertIsNone(report.rows["feat/x"]["cost"])
        self.assertIsNone(report.rows["feat/x"]["avg_session"])
        self.assertEqual(report.rows["feat/x"]["unpriced_sessions"], 2.0)
        self.assertEqual(list(report.rows), ["main", "feat/x"])

        out = io.StringIO()
        format_team_report_text(report, out)
        lines = out.getvalue().splitlines()
        row = next(line for line in lines if line.startswith("feat/x"))
        self.assertEqual(row.split()[-2:], ["n/a", "n/a"])
        total = next(line for line in lines if line.startswith("Total"))
        self.assertTrue(total.endswith(f"${want:.2f} (2 not priced)"), total)

        csv_rows = {
            r["group"]: r
            for r in csv.DictReader(io.StringIO(format_team_report_csv(report)))
        }
        csv_row = csv_rows["feat/x"]
        self.assertEqual((csv_row["cost"], csv_row["avg_session"]), ("", ""))
        self.assertEqual(csv_row["unpriced_sessions"], "2.000")

        data = json.loads(format_team_report_json(report))
        self.assertEqual(data["unpriced_sessions"], 2)
        self.assertEqual(data["total_cost"], want)
        by_group = {r["group"]: r for r in data["rows"]}
        self.assertIsNone(by_group["feat/x"]["cost"])
        self.assertIsNone(by_group["feat/x"]["avg_session"])

    def test_no_priced_session_has_unknown_total_and_average(self):
        _add_codex_session(self.store, self.now - 100, "main", prompt_data=[])
        report = self._report()
        self.assertIsNone(report.total_cost)
        self.assertIsNone(report.avg_cost)
        self.assertEqual(report.outliers, [])
        out = io.StringIO()
        format_team_report_text(report, out)
        total = next(line for line in out.getvalue().splitlines() if line.startswith("Total"))
        self.assertEqual(total.split()[-5:], ["n/a", "n/a", "(1", "not", "priced)"])
        self.assertNotIn("$", total)
        self.assertIsNone(json.loads(format_team_report_json(report))["total_cost"])

    def test_pricing_bugs_are_not_hidden(self):
        _add_codex_session(self.store, self.now - 100, "main")
        with patch("agent_trace.team_report.session_cost", side_effect=TypeError("bug")):
            with self.assertRaises(TypeError):
                self._report()


def _team_report(group="alice@example.com", branch="main", author="alice@example.com",
                 cost=1.0, group_by="author", threshold=10.0):
    session = SessionAttribution("s1", 0.0, branch, author, cost, 1)
    row = {
        "group": group,
        "sessions": 1.0,
        "tool_calls": 1.0,
        "cost": cost,
        "unpriced_sessions": 1.0 if cost is None else 0.0,
        "avg_session": cost,
        "authors": [author],
        "branches": [branch],
    }
    return TeamReport(group_by, 0.0, 86400.0, {group: row}, [session],
                      outlier_threshold=threshold)


def _render_team(report):
    out = io.StringIO()
    format_team_report_text(report, out)
    return out.getvalue()


# (label, kind, build): build(value) returns a report with value in the place
# the label names. The kinds are in tests/_escapes.py. A threshold of 0.5 makes
# the only session an outlier.
TEAM_TEXT_CASES = [
    ("group", "text", lambda v: _team_report(group=v)),
    ("top branch", "text", lambda v: _team_report(branch=v)),
    ("top branch, not priced", "text", lambda v: _team_report(branch=v, cost=None)),
    ("outlier author", "text", lambda v: _team_report(author=v, threshold=0.5)),
    ("outlier branch", "text",
     lambda v: _team_report(branch=v, group="main", group_by="branch", threshold=0.5)),
]


class TestTraceTextShowsAsText(unittest.TestCase):
    """An author or a branch in the session meta or in git can hold escape
    codes and line breaks. team-report shows them as text. The JSON and the CSV
    keep the raw text, except that the CSV writes a lone surrogate as its
    escape."""

    def test_each_value_shows_escapes_as_text(self):
        _escapes.check_each_value(self, TEAM_TEXT_CASES, _render_team)

    def test_plain_text_prints_unchanged(self):
        _escapes.check_plain_text_unchanged(self, TEAM_TEXT_CASES, _render_team)

    def test_sgr_code_shows_as_text(self):
        output = _render_team(_team_report(group="a\x1b[8mhidden"))
        self.assertIn(r"a\x1b[8mhidden", output)
        self.assertNotIn("\x1b", output)

    def _run(self, export, by="author", branch=_escapes.PAYLOAD, author=_escapes.PAYLOAD):
        store, tmp = _make_store()
        self.addCleanup(shutil.rmtree, tmp, True)
        _add_session(store, time.time() - 3600, branch=branch, files=["a.py"])
        args = argparse.Namespace(trace_dir=tmp, by=by, export=export, since=None,
                                  until=None, outlier_threshold=0.5)
        captured = _escapes.strict_utf8_stream()
        with patch("agent_trace.team_report._git", _fake_git({"a.py": author})):
            with patch("sys.stdout", captured):
                self.assertEqual(cmd_team_report(args), 0)
        return _escapes.written_text(captured)

    def test_meta_and_git_text_shows_as_text(self):
        for by in ("author", "branch", "pr"):
            with self.subTest(by=by):
                output = self._run("text", by)
                self.assertIn(_escapes.PAYLOAD_TEXT, output)
                self.assertNotIn("\x1b", output)
                for line in output.split("\n"):
                    self.assertTrue(line.isprintable(), ascii(line))

    def test_json_keeps_the_raw_text(self):
        data = json.loads(self._run("json"))
        row = data["rows"][0]
        self.assertEqual(row["group"], _escapes.PAYLOAD)
        self.assertEqual(row["authors"], [_escapes.PAYLOAD])
        self.assertEqual(row["branches"], [_escapes.PAYLOAD])
        self.assertEqual(data["outliers"][0]["author"], _escapes.PAYLOAD)
        self.assertEqual(data["outliers"][0]["branch"], _escapes.PAYLOAD)

    def test_csv_keeps_the_raw_text(self):
        rows = list(csv.DictReader(io.StringIO(self._run("csv"), newline="")))
        self.assertEqual(rows[0]["group"], _escapes.PAYLOAD)
        self.assertEqual(rows[0]["authors"], _escapes.PAYLOAD)
        self.assertEqual(rows[0]["branches"], _escapes.PAYLOAD)

    def test_csv_writes_a_lone_surrogate_as_its_escape(self):
        # The branch comes from the meta attribution, the author from git.
        branch = "feat/" + _escapes.LONE_SURROGATE
        shown = "feat/" + _escapes.LONE_SURROGATE_SHOWN
        for by, group in (("author", _escapes.PLAIN), ("branch", shown), ("pr", shown)):
            with self.subTest(by=by):
                output = self._run("csv", by, branch=branch, author=_escapes.PLAIN)
                row, = csv.DictReader(io.StringIO(output, newline=""))
                self.assertEqual(
                    (row["group"], row["authors"], row["branches"]),
                    (group, _escapes.PLAIN, shown),
                )


if __name__ == "__main__":
    unittest.main()
