"""Tests for reading git-ai notes and Agent Trace records (line_attribution.py)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

try:
    import _escapes
except ImportError:  # pragma: no cover - run as a package module
    from tests import _escapes

from agent_trace import line_attribution
from agent_trace.cli import build_parser
from agent_trace.cognitive_debt import (
    CognitiveDebtInputError,
    build_cognitive_debt_report,
    cmd_cognitive_debt,
    format_cognitive_debt_json,
    format_cognitive_debt_text,
)
from agent_trace.external_evidence import collect_external_evidence
from agent_trace.line_attribution import (
    MAX_LINE,
    NOTES_FETCH,
    Attribution,
    AttributionSet,
    attribution_facts,
    attribution_signal,
    count_lines,
    merge_ranges,
    parse_agent_trace_record,
    parse_git_ai_note,
    read_agent_trace_records,
    read_attributions,
    read_git_ai_notes,
    subtract_ranges,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.reviewability import (
    LinkedSession,
    Threshold,
    build_report,
    format_text,
    read_cognitive_debt,
    render_markdown,
)
from agent_trace.store import TraceStore

SESSION = "s_" + "a" * 14
TURN = "t_" + "b" * 14
HUMAN = "h_" + "c" * 14
LEGACY = "d" * 16
CONVERSATION = "conv-abc-123"
# 1,000,000 levels make json.loads raise RecursionError on every CI Python.
TOO_DEEP = 1_000_000


def _metadata(**changes) -> dict:
    metadata = {
        "schema_version": "authorship/3.0.0",
        "base_commit_sha": "0" * 40,
        "prompts": {
            LEGACY: {"agent_id": {"tool": "cursor", "id": "prompt-1", "model": "gpt-4"}},
        },
        "sessions": {
            SESSION: {"agent_id": {"tool": "claude", "id": CONVERSATION,
                                   "model": "claude-sonnet-4-5"}},
        },
        "humans": {HUMAN: {"author": "Dev <dev@example.com>"}},
    }
    metadata.update(changes)
    return metadata


def _note(attestation: str, metadata: dict | None = None) -> str:
    return f"{attestation}---\n{json.dumps(_metadata() if metadata is None else metadata)}\n"


NOTE = _note(
    "f.py\n"
    f"  {SESSION}::{TURN} 1-3,5\n"
    f"  {HUMAN} 4\n"
    '"dir with space/g.py"\n'
    f"  {LEGACY} 1-2\n"
)


def _record(**changes) -> dict:
    record = {
        "version": "0.1.0",
        "id": "rec-1",
        "timestamp": "2026-01-01T00:00:00Z",
        "vcs": {"type": "git", "revision": "a" * 40},
        "tool": {"name": "cursor", "version": "2.4"},
        "files": [{
            "path": "src/app.py",
            "conversations": [{
                "url": f"https://cursor.example/c/{CONVERSATION}",
                "contributor": {"type": "ai", "model_id": "anthropic/claude-opus-4"},
                "ranges": [
                    {"start_line": 1, "end_line": 4, "content_hash": "murmur3:1"},
                    {"start_line": 5, "end_line": 6,
                     "contributor": {"type": "human"}},
                ],
                "related": [{"type": "session", "url": "https://example.test/s/1"}],
            }],
        }],
        "metadata": {},
    }
    record.update(changes)
    return record


def _git(cwd: str, *args: str, data: str | None = None) -> str:
    return subprocess.run(
        ["git", "-C", cwd, *args], check=True, capture_output=True, text=True, input=data,
    ).stdout.strip()


class _Repo(unittest.TestCase):
    """A git repository with three commits, and a store in another directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = os.path.join(tmp.name, "repo")
        os.mkdir(self.repo)
        self.trace_dir = os.path.join(tmp.name, "traces")
        self.store = TraceStore(self.trace_dir)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "dev@example.com")
        _git(self.repo, "config", "user.name", "Dev")
        _git(self.repo, "config", "commit.gpgsign", "false")
        self.commits = []
        for index in range(3):
            Path(self.repo, "f.py").write_text("".join(f"{index}{n}\n" for n in range(10)))
            _git(self.repo, "add", "f.py")
            _git(self.repo, "commit", "-q", "-m", f"commit {index}")
            self.commits.append(_git(self.repo, "rev-parse", "HEAD"))
        self.range = f"{self.commits[0]}..{self.commits[2]}"

    def note(self, commit: str, text: str) -> None:
        _git(self.repo, "notes", "--ref=ai", "add", "-f", "-F", "-", commit, data=text)


class TestRanges(unittest.TestCase):
    def test_merge_joins_overlapping_and_touching(self):
        self.assertEqual(
            merge_ranges([(5, 6), (1, 2), (3, 4), (10, 12), (11, 20), (22, 22)]),
            [(1, 6), (10, 20), (22, 22)],
        )

    def test_subtract(self):
        self.assertEqual(subtract_ranges([(1, 10)], [(3, 4), (6, 6)]), [(1, 2), (5, 5), (7, 10)])
        self.assertEqual(subtract_ranges([(1, 3), (5, 9)], [(2, 6)]), [(1, 1), (7, 9)])
        self.assertEqual(subtract_ranges([(1, 5), (8, 9)], [(1, 100)]), [])
        self.assertEqual(subtract_ranges([(1, 5)], []), [(1, 5)])
        self.assertEqual(count_lines([(1, 1), (7, 9)]), 4)


class TestParseGitAiNote(unittest.TestCase):
    def test_reads_session_human_and_legacy_keys(self):
        items = parse_git_ai_note(NOTE, "abc", 100.0)
        got = [(i.path, i.contributor, i.tool, i.conversation, i.model, i.ranges) for i in items]
        self.assertEqual(got, [
            ("f.py", "ai", "claude", CONVERSATION, "claude-sonnet-4-5", ((1, 3), (5, 5))),
            ("f.py", "human", "", "", "", ((4, 4),)),
            ("dir with space/g.py", "ai", "cursor", "prompt-1", "gpt-4", ((1, 2),)),
        ])
        self.assertTrue(all(i.revision == "abc" and i.written_at == 100.0 for i in items))

    def test_quoted_path_can_span_lines(self):
        items = parse_git_ai_note(_note(f'"one\ntwo.py"\n  {SESSION} 1\n'))
        self.assertEqual(items[0].path, "one\ntwo.py")

    def test_session_missing_from_metadata_is_ai_without_a_tool(self):
        items = parse_git_ai_note(_note(f"f.py\n  {SESSION} 1\n", _metadata(sessions={})))
        self.assertEqual((items[0].contributor, items[0].tool), ("ai", ""))

    def test_malformed_note_raises(self):
        entry = f"  {SESSION} 1\n"
        cases = {
            "no divider": f"f.py\n{entry}",
            "old schema": _note(f"f.py\n{entry}", _metadata(schema_version="authorship/2.0.0")),
            "no prompts": _note(f"f.py\n{entry}", {"schema_version": "authorship/3.0.0"}),
            "prompts list": _note(f"f.py\n{entry}", _metadata(prompts=[])),
            "sessions list": _note(f"f.py\n{entry}", _metadata(sessions=[])),
            "tool not text": _note(
                f"f.py\n{entry}", _metadata(sessions={SESSION: {"agent_id": {"tool": 5}}})
            ),
            "entry before path": _note(entry),
            "tab indent": _note(f"f.py\n\t{SESSION} 1\n"),
            "three spaces": _note(f"f.py\n   {SESSION} 1\n"),
            "unknown key": _note("f.py\n  x_123 1\n"),
            "line zero": _note(f"f.py\n  {SESSION} 0\n"),
            "reversed": _note(f"f.py\n  {SESSION} 5-3\n"),
            "past ceiling": _note(f"f.py\n  {SESSION} 1-{MAX_LINE + 1}\n"),
            "empty part": _note(f"f.py\n  {SESSION} 1,,2\n"),
            "parent dir": _note(f"../x.py\n{entry}"),
            "absolute": _note(f"/etc/passwd\n{entry}"),
            "drive": _note(f"C:/x.py\n{entry}"),
            "unterminated": _note(f'"open.py\n{entry}'),
            "NaN": f"f.py\n{entry}---\n" + json.dumps(_metadata())[:-1] + ', "x": NaN}\n',
            "huge float": f"f.py\n{entry}---\n" + json.dumps(_metadata())[:-1] + ', "x": 1e999}\n',
            "too deep": (
                f"f.py\n{entry}---\n" + json.dumps(_metadata())[:-1]
                + ', "x": ' + "[" * TOO_DEEP + "]" * TOO_DEEP + "}\n"
            ),
        }
        for name, text in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    parse_git_ai_note(text)


class TestReadGitAiNotes(_Repo):
    def test_no_notes_ref_gives_nothing(self):
        self.assertIsNone(read_git_ai_notes(self.range, self.repo))
        self.assertEqual(read_attributions(self.range, cwd=self.repo), [])
        evidence = collect_external_evidence(self.range, cwd=self.repo)
        self.assertNotIn("git_ai_notes", [signal.source for signal in evidence.signals])

    def test_lines_are_summed_per_commit(self):
        for commit in self.commits[1:]:
            self.note(commit, _note(f"f.py\n  {SESSION} 1-3\n"))
        attr = read_git_ai_notes(self.range, self.repo)
        self.assertEqual((attr.units_read, attr.units_with_data, attr.malformed), (2, 2, 0))
        self.assertEqual(attr.totals()["ai_lines"], 6)
        stamps = {item.written_at for item in attr.items}
        self.assertTrue(all(isinstance(stamp, float) for stamp in stamps))

    def test_signal_names_commits_lines_and_tools_only(self):
        self.note(self.commits[2], NOTE)
        signal = attribution_signal(read_git_ai_notes(self.range, self.repo))
        self.assertEqual((signal.status, signal.confidence), ("present", "medium"))
        self.assertIn("Lines: 6 AI, 0 mixed, 1 human, 0 unknown.", signal.detail)
        self.assertIn("1 of 2 commits has a note", signal.detail)
        self.assertIn("Tools: claude, cursor.", signal.detail)
        for hidden in (CONVERSATION, "gpt-4", "dev@example.com"):
            self.assertNotIn(hidden, signal.detail)

    def test_human_only_note_is_missing(self):
        self.note(self.commits[2], _note(f"f.py\n  {HUMAN} 1-9\n"))
        signal = attribution_signal(read_git_ai_notes(self.range, self.repo))
        self.assertEqual((signal.status, signal.confidence), ("missing", "high"))

    def test_malformed_note_is_skipped_whole(self):
        self.note(self.commits[1], NOTE)
        self.note(self.commits[2], _note(f"f.py\n  {SESSION} 1-3\n  {SESSION} 0\n"))
        attr = read_git_ai_notes(self.range, self.repo)
        self.assertEqual(attr.malformed, 1)
        self.assertEqual(attr.totals()["ai_lines"], 6)
        self.assertIn("1 malformed git-ai note skipped.", attribution_signal(attr).detail)

    def test_every_note_malformed_is_inconclusive(self):
        self.note(self.commits[2], "not a note")
        signal = attribution_signal(read_git_ai_notes(self.range, self.repo))
        self.assertEqual((signal.status, signal.confidence), ("inconclusive", "low"))
        self.assertTrue(signal.facts["read_error"])

    def test_oversize_note_is_malformed(self):
        self.note(self.commits[2], NOTE)
        with patch.object(line_attribution, "MAX_NOTE_BYTES", len(NOTE) - 1):
            attr = read_git_ai_notes(self.range, self.repo)
        self.assertEqual((attr.malformed, attr.items), (1, ()))

    def test_total_size_cap_truncates(self):
        for commit in self.commits[1:]:
            self.note(commit, NOTE)
        with patch.object(line_attribution, "MAX_NOTES_BYTES", len(NOTE) + 1):
            attr = read_git_ai_notes(self.range, self.repo)
        self.assertTrue(attr.truncated)
        self.assertEqual({item.revision for item in attr.items}, {self.commits[2]})
        self.assertIn("capped", attribution_signal(attr).detail)

    def test_unreadable_range_gives_no_signal(self):
        self.note(self.commits[2], NOTE)
        attr = read_git_ai_notes("no-such-ref..HEAD", self.repo)
        self.assertEqual(attr.read_error, line_attribution.RANGE_UNREADABLE)
        self.assertIsNone(attribution_signal(attr))


class TestAgentTraceRecords(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def write(self, text: str, name: str = "records.json") -> str:
        path = os.path.join(self.dir, name)
        Path(path).write_text(text, encoding="utf-8")
        return path

    def test_object_array_and_json_lines_read_alike(self):
        one, two = _record(), _record(id="rec-2")
        for name, text, count in (
            ("object", json.dumps(one), 1),
            ("array", json.dumps([one, two]), 2),
            ("lines", f"{json.dumps(one)}\n\n{json.dumps(two)}\n", 2),
        ):
            with self.subTest(name):
                attr = read_agent_trace_records(self.write(text))
                self.assertEqual((attr.units_read, attr.malformed), (count, 0))
                self.assertEqual(attr.totals()["ai_lines"], 4)
                self.assertEqual(attr.totals()["human_lines"], 2)

    def test_range_contributor_overrides_the_conversation(self):
        items = parse_agent_trace_record(_record())
        self.assertEqual(
            [(i.contributor, i.model, i.ranges) for i in items],
            [("ai", "anthropic/claude-opus-4", ((1, 4),)), ("human", "", ((5, 6),))],
        )
        self.assertEqual(items[0].tool, "cursor")
        self.assertEqual(items[0].written_at, 1767225600.0)

    def test_missing_or_unknown_contributor_is_unknown(self):
        for contributor in (None, {"type": "robot"}):
            record = _record()
            conversation = record["files"][0]["conversations"][0]
            conversation["ranges"] = [{"start_line": 1, "end_line": 2}]
            if contributor is None:
                del conversation["contributor"]
            else:
                conversation["contributor"] = contributor
            with self.subTest(contributor):
                self.assertEqual(parse_agent_trace_record(record)[0].contributor, "unknown")

    def test_same_lines_at_the_same_revision_count_once(self):
        attr = read_agent_trace_records(self.write(json.dumps([_record(), _record(id="rec-2")])))
        self.assertEqual(attr.totals()["ai_lines"], 4)

    def test_without_vcs_the_record_is_its_own_revision(self):
        record = _record()
        del record["vcs"]
        self.assertEqual(parse_agent_trace_record(record)[0].revision, "record:rec-1")

    def test_timestamp_offsets(self):
        stamps = [
            parse_agent_trace_record(_record(timestamp=value))[0].written_at
            for value in ("2026-01-01T01:00:00+01:00", "2026-01-01T00:00:00Z",
                          "2026-01-01 00:00:00.000z")
        ]
        self.assertEqual(len(set(stamps)), 1)

    def test_malformed_record_raises(self):
        def ranges(**span):
            record = _record()
            record["files"][0]["conversations"][0]["ranges"] = [span]
            return record

        def conversation(**changes):
            record = _record()
            record["files"][0]["conversations"][0].update(changes)
            return record

        cases = {
            "not an object": [],
            "version": _record(version="2.0"),
            "no id": _record(id=""),
            "timestamp": _record(timestamp="yesterday"),
            "no such day": _record(timestamp="2026-02-30T00:00:00Z"),
            "files": _record(files={}),
            "parent dir": _record(files=[{"path": "../x.py", "conversations": []}]),
            "absolute": _record(files=[{"path": "/etc/passwd", "conversations": []}]),
            "backslash parent": _record(files=[{"path": "a\\..\\..\\x", "conversations": []}]),
            "conversations": _record(files=[{"path": "a.py", "conversations": {}}]),
            "line zero": ranges(start_line=0, end_line=1),
            "reversed": ranges(start_line=5, end_line=3),
            "past ceiling": ranges(start_line=1, end_line=MAX_LINE + 1),
            "bool line": ranges(start_line=True, end_line=2),
            "float line": ranges(start_line=1.0, end_line=2),
            "hash not text": ranges(start_line=1, end_line=2, content_hash=5),
            "contributor text": conversation(contributor="ai"),
            "related text": conversation(related="x"),
            "url not text": conversation(url=5),
            "tool not object": _record(tool="cursor"),
            "revision not text": _record(vcs={"type": "git", "revision": 5}),
        }
        for name, record in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    parse_agent_trace_record(record)

    def test_untrusted_json_is_malformed_not_fatal(self):
        body = json.dumps(_record())[:-1]
        for name, text in (
            ("NaN", body + ', "x": NaN}'),
            ("Infinity", body + ', "x": -Infinity}'),
            ("huge float", body + ', "x": 1e999}'),
            ("too deep", body + ', "x": ' + "[" * TOO_DEEP + "]" * TOO_DEEP + "}"),
            ("not JSON", "{oops"),
        ):
            with self.subTest(name):
                attr = read_agent_trace_records(self.write(text))
                self.assertEqual((attr.malformed, attr.items), (1, ()))
                self.assertTrue(attr.unreadable)
                self.assertEqual(attribution_signal(attr).status, "inconclusive")

    def test_bad_json_line_is_skipped(self):
        good = json.dumps(_record())
        other = json.dumps(_record(id="rec-2", vcs={"type": "git", "revision": "b" * 40}))
        attr = read_agent_trace_records(self.write(f"{good}\n{{oops\n{other}\n"))
        self.assertEqual((attr.units_read, attr.malformed), (3, 1))
        self.assertEqual(attr.totals()["ai_lines"], 8)
        self.assertIn("1 malformed Agent Trace record skipped.", attribution_signal(attr).detail)

    def test_size_cap(self):
        path = self.write(json.dumps(_record()))
        with patch.object(line_attribution, "MAX_RECORDS_BYTES", 100):
            attr = read_agent_trace_records(path)
        self.assertIn("larger than", attr.read_error)
        self.assertEqual(attribution_signal(attr).status, "inconclusive")

    def test_missing_file_and_empty_file(self):
        missing = read_agent_trace_records(os.path.join(self.dir, "absent.json"))
        self.assertEqual(missing.read_error, "Could not read the records file.")
        empty = attribution_signal(read_agent_trace_records(self.write("")))
        self.assertEqual((empty.status, empty.detail),
                         ("missing", "No Agent Trace records in the file."))

    def test_subject_is_the_file_name(self):
        attr = read_agent_trace_records(self.write("[]", "trace.json"))
        self.assertEqual(attr.subject, "trace.json")


def _set(*items: Attribution, source: str = "agent_trace_records") -> AttributionSet:
    return AttributionSet(source, "x.json", items, 1, 1)


def _item(contributor: str, *ranges, conversation: str = "", tool: str = "cursor",
          path: str = "a.py") -> Attribution:
    return Attribution("r1", path, contributor, conversation, tool, "", tuple(ranges), 1.0)


class TestCounting(unittest.TestCase):
    def test_each_line_counts_once(self):
        attr = _set(
            _item("ai", (1, 2), conversation=f"https://x.test/c/{CONVERSATION}"),
            _item("mixed", (1, 4)),
            _item("human", (1, 10)),
            _item("unknown", (9, 12)),
        )
        totals = attr.totals([CONVERSATION])
        self.assertEqual(
            [totals[key] for key in ("already_captured_lines", "mixed_lines", "human_lines",
                                     "unknown_lines", "ai_lines")],
            [2, 2, 6, 2, 0],
        )

    def test_ai_wins_over_human_on_the_same_line(self):
        totals = _set(_item("ai", (1, 5)), _item("human", (3, 8))).totals()
        self.assertEqual((totals["ai_lines"], totals["human_lines"]), (5, 3))

    def test_captured_ids_match_whole_segments(self):
        cases = {
            CONVERSATION: True,
            f"https://x.test/c/{CONVERSATION}": True,
            f"https://x.test/s?id={CONVERSATION}&x=1": True,
            f"https://x.test/c/{CONVERSATION}-2": False,
            "https://x.test/c/abc": False,
        }
        for url, captured in cases.items():
            with self.subTest(url):
                totals = _set(_item("ai", (1, 3), conversation=url)).totals([CONVERSATION, "abc"])
                self.assertEqual(totals["already_captured_lines"], 3 if captured else 0)

    def test_mixed_is_reported_apart_from_ai(self):
        attr = _set(_item("ai", (1, 6)), _item("mixed", (10, 11)))
        facts = attribution_facts(attr)
        self.assertEqual((facts["ai_lines"], facts["mixed_lines"]), (6, 2))
        self.assertNotIn("already_captured_lines", facts)
        self.assertIn("already_captured_lines", attribution_facts(attr, []))
        self.assertEqual(attr.files()[0].agent_lines, 8)
        self.assertIn("Lines: 6 AI, 2 mixed,", attribution_signal(attr).detail)

    def test_only_safe_tool_names_are_shown(self):
        attr = _set(_item("ai", (1, 1), tool="claude"), _item("ai", (2, 2), tool="evil.example"),
                    _item("ai", (3, 3), tool="@team"), _item("human", (4, 4), tool="vim"))
        self.assertEqual(attr.tools(), ["claude"])
        self.assertIn("Tools: claude.", attribution_signal(attr).detail)


CWD = "/work/repo"


def _session(store: TraceStore, session_id: str, path: str, conversation: str = "") -> None:
    store.create_session(SessionMeta(
        session_id=session_id, started_at=1000.0, ended_at=1500.0, agent_name="claude-code",
        attribution={"git_branch": "feature"}, conversation_id=conversation,
    ))
    call = TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1002.0, session_id=session_id,
                      data={"tool_name": "Edit", "arguments": {"file_path": f"{CWD}/{path}"}})
    for event in (
        TraceEvent(event_type=EventType.SESSION_START, timestamp=1001.0, session_id=session_id,
                   data={"cwd": CWD, "mode": "claude-code-hooks"}),
        call,
        TraceEvent(event_type=EventType.TOOL_RESULT, timestamp=1003.0, session_id=session_id,
                   parent_id=call.event_id, data={"tool_name": "Edit", "result": "ok"}),
    ):
        store.append_event(session_id, event)


class TestReviewScope(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.store = TraceStore(os.path.join(tmp.name, "traces"))
        _session(self.store, "sess00000001", "src/app.py")

    def report(self, *paths: str):
        record = _record()
        conversation = record["files"][0]["conversations"][0]
        record["files"] = [{"path": path, "conversations": [conversation]} for path in paths]
        records = os.path.join(self.dir, "records.json")
        Path(records).write_text(json.dumps(record))
        external = collect_external_evidence(agent_trace_records=records)
        linked = [LinkedSession("sess00000001", "branch")]
        return build_report(self.store, linked, Threshold(), branch="feature", external=external)

    def scope(self, report):
        return next(f for f in report.findings if f.name == "scope")

    def test_paths_no_session_wrote_are_reported_not_graded(self):
        report = self.report("src/app.py", "lib/other.py")
        scope = self.scope(report)
        plain = self.scope(build_report(
            self.store, [LinkedSession("sess00000001", "branch")], Threshold(), branch="feature",
        ))
        self.assertEqual((scope.status, scope.confidence), (plain.status, plain.confidence))
        facts = scope.facts["external_attribution"]
        self.assertEqual(facts["not_captured"], ["lib/other.py"])
        self.assertEqual(facts["sources"][0]["ai_lines"], 8)
        self.assertEqual(facts["sources"][0]["mixed_lines"], 0)
        out = io.StringIO()
        format_text(report, out)
        self.assertIn(
            "Agent lines from external attribution, not written in a linked session "
            "(not graded): lib/other.py", out.getvalue(),
        )
        self.assertIn("Agent Trace records records.json: present (medium).", out.getvalue())

    def test_captured_conversation_is_not_reported(self):
        _session(self.store, "sess00000002", "src/x.py", conversation=CONVERSATION)
        record = _record()
        record["files"][0]["path"] = "lib/other.py"
        records = os.path.join(self.dir, "records.json")
        Path(records).write_text(json.dumps(record))
        linked = [LinkedSession("sess00000001", "branch"), LinkedSession("sess00000002", "branch")]
        report = build_report(
            self.store, linked, Threshold(), branch="feature",
            external=collect_external_evidence(agent_trace_records=records),
        )
        facts = self.scope(report).facts["external_attribution"]
        self.assertEqual(facts["not_captured"], [])
        self.assertEqual(facts["sources"][0]["already_captured_lines"], 4)

    def test_paths_show_escapes_as_text(self):
        def text(report):
            out = io.StringIO()
            format_text(report, out)
            return out.getvalue()

        for render, expected in ((text, _escapes.PAYLOAD_TEXT),
                                 (render_markdown, _escapes.PAYLOAD_FREE)):
            with self.subTest(render.__name__):
                _escapes.assert_shows_as_text(
                    self, render(self.report(_escapes.PAYLOAD)), expected,
                    render(self.report("plain")),
                )

    def test_mcp_review_tool_takes_records(self):
        from agent_trace.mcp_server import _tool_review

        record = _record()
        record["files"][0]["path"] = "lib/other.py"
        records = os.path.join(self.dir, "records.json")
        Path(records).write_text(json.dumps(record))
        payload = json.loads(_tool_review(self.store, {
            "agent_trace_records": records, "session_ids": ["sess00000001"], "branch": "feature",
        }))
        self.assertEqual(payload["external"]["agent_trace_records"], "records.json")
        self.assertIn("agent_trace_records",
                      [signal["source"] for signal in payload["external"]["signals"]])

    def test_markdown_path_stays_in_its_cell(self):
        markdown = render_markdown(self.report("a|b`c.py"))
        # The path reads as recorded; its pipe cannot end the table cell.
        self.assertIn("(not graded): ``a\\|b`c.py`` |\n", markdown)


class _Cwd(_Repo):
    def setUp(self):
        super().setUp()
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

    def build(self, **kwargs):
        now = time.time()
        return build_cognitive_debt_report(self.store, now - 86400, now + 60, **kwargs)


class TestCognitiveDebt(_Cwd):
    def test_noted_lines_join_the_report_with_mixed_apart(self):
        self.note(self.commits[2], _note(f"f.py\n  {SESSION} 1-3\n  {LEGACY} 4-5\n"))
        record = _record(files=[{"path": "f.py", "conversations": [{
            "contributor": {"type": "mixed"}, "ranges": [{"start_line": 7, "end_line": 8}],
        }]}])
        records = os.path.join(self.repo, "..", "records.json")
        Path(records).write_text(json.dumps(record))
        report = self.build(commits=self.range, agent_trace_records=records)
        self.assertEqual(
            [(s.source, s.agent_written_lines) for s in report.sessions],
            [("git_ai_notes", 5), ("agent_trace_records", 2)],
        )
        self.assertEqual(report.total_agent_written_lines, 7)
        git_ai, agent_trace = report.external_attribution
        self.assertEqual((git_ai["ai_lines"], git_ai["mixed_lines"]), (5, 0))
        self.assertEqual((agent_trace["ai_lines"], agent_trace["mixed_lines"]), (0, 2))
        self.assertEqual(git_ai["workflow_id"], f"git-ai:{self.range}")

        out = io.StringIO()
        format_cognitive_debt_text(report, out=out)
        text = out.getvalue()
        self.assertIn(f"  git-ai notes ({self.range}), 1 of 2 commits has a note:\n", text)
        self.assertIn("    AI lines:                5  (counted as agent-written)\n", text)
        self.assertIn(
            "    Mixed lines:             2  (AI and human; counted as agent-written)\n", text
        )
        self.assertIn("git-ai notes    main", text)

        payload = json.loads(format_cognitive_debt_json(report))
        self.assertEqual(payload["external_attribution"], report.external_attribution)
        self.assertEqual(
            sorted(w["source"] for w in payload["workflows"]),
            ["agent_trace_records", "git_ai_notes"],
        )

    def test_captured_conversation_counts_once(self):
        self.note(self.commits[2], _note(f"f.py\n  {SESSION} 1-3\n  {LEGACY} 4-5\n"))
        meta = SessionMeta(agent_name="claude-code", conversation_id=CONVERSATION,
                           attribution={"working_dir": self.repo, "git_branch": "main"})
        meta.started_at = time.time() - 10
        self.store.create_session(meta)
        report = self.build(commits=self.range)
        entry = report.external_attribution[0]
        self.assertEqual((entry["ai_lines"], entry["already_captured_lines"]), (2, 3))
        self.assertEqual(report.sessions[-1].agent_written_lines, 2)

    def test_no_notes_ref_says_how_to_fetch(self):
        report = self.build(commits=self.range)
        self.assertEqual(report.sessions, [])
        self.assertEqual(report.external_attribution[0]["fetch"], NOTES_FETCH)
        out = io.StringIO()
        format_cognitive_debt_text(report, out=out)
        self.assertIn(f"no refs/notes/ai in this clone; fetch it with {NOTES_FETCH}", out.getvalue())

    def test_unreadable_input_is_an_error(self):
        self.note(self.commits[2], "not a note")
        with self.assertRaisesRegex(CognitiveDebtInputError, "every one was malformed"):
            self.build(commits=self.range)
        with self.assertRaises(CognitiveDebtInputError):
            self.build(commits="--output=x")
        with self.assertRaisesRegex(CognitiveDebtInputError, "Could not read the records file"):
            self.build(agent_trace_records=os.path.join(self.repo, "absent.json"))

    def test_cli_flags(self):
        self.note(self.commits[2], _note(f"f.py\n  {SESSION} 1-3\n"))
        args = build_parser().parse_args([
            "--trace-dir", self.trace_dir, "cognitive-debt", "--commits", self.range,
            "--format", "json",
        ])
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cmd_cognitive_debt(args), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["external_attribution"][0]["ai_lines"], 3)
        args = build_parser().parse_args(["review", "--agent-trace-records", "r.json"])
        self.assertEqual(args.agent_trace_records, "r.json")


class TestReviewReadsCognitiveDebt(unittest.TestCase):
    def test_review_shows_ai_and_mixed_counted(self):
        payload = {
            "schema_version": 1, "metric": "cognitive_debt", "status": "above_threshold",
            "external_attribution": [
                {"source": "git_ai_notes", "ai_lines": 6, "mixed_lines": 2, "workflow_id": "g"},
                {"source": "agent_trace_records", "ai_lines": 3, "mixed_lines": 0},
                {"source": "other", "ai_lines": 1, "mixed_lines": 1, "workflow_id": "o"},
                {"source": "git_ai_notes", "ai_lines": True, "mixed_lines": 0, "workflow_id": "b"},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "debt.json")
            path.write_text(json.dumps(payload))
            evidence = read_cognitive_debt(path)
        self.assertEqual(evidence.result, "fail")
        self.assertEqual(evidence.external_text(),
                         "Counts agent lines from git-ai notes: 6 AI and 2 mixed.")
        self.assertEqual(evidence.to_dict()["external_attribution"],
                         [{"source": "git_ai_notes", "ai_lines": 6, "mixed_lines": 2}])


if __name__ == "__main__":
    unittest.main()
