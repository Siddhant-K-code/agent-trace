"""Tests for review notes in refs/notes/agent-strace (review_note.py)."""

from __future__ import annotations

import copy
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

try:
    import _no_telemetry  # noqa: F401
    from test_reviewability import BRANCH, _Builder, _good_session
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401
    from tests.test_reviewability import BRANCH, _Builder, _good_session

from agent_trace import review_note
from agent_trace.ci_crosscheck import CIResult
from agent_trace.cli import build_parser, cmd_verify
from agent_trace.models import EventType, TraceEvent
from agent_trace.pr_comment import COMMENT_MARKER, cmd_pr_comment
from agent_trace.dependency_changes import DependencyChanges, PackageChange
from agent_trace.installed_packages import InstallTarget
from agent_trace.review_note import (
    MAX_COMMITS,
    MAX_NOTE_BYTES,
    MAX_NOTE_OBJECTS,
    NOTE_LEAD,
    NOTES_REF,
    SCHEMA,
    TRUST_TEXT,
    NoteEvidence,
    ReviewNoteError,
    UnsupportedNote,
    encode_note,
    find_note,
    parse_note,
    patch_ids,
    publish_note,
    report_from_note,
    report_with_note,
    verify_note,
)
from agent_trace.reviewability import (
    FINDINGS,
    LinkedSession,
    PRFiles,
    Threshold,
    build_report,
    cmd_review,
    format_text,
    link_sessions,
    render_markdown,
)
from agent_trace.store import TraceStore

HEAD = "a" * 40
OLDER = "c" * 40
GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}
# CI runs of this repository set these; the lookup reads the PR head from them.
# Every variable that names a pull request, its branch or its head.
CI_VARS = (
    "GITHUB_EVENT_PATH", "GITHUB_HEAD_REF", "GITHUB_BASE_REF", "CI_MERGE_REQUEST_IID",
    "CI_MERGE_REQUEST_SOURCE_BRANCH_SHA", "CI_COMMIT_SHA", "CI_COMMIT_REF_NAME",
    "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", "CI_MERGE_REQUEST_TARGET_BRANCH_NAME",
    "BITBUCKET_BRANCH", "BITBUCKET_PR_ID", "BITBUCKET_COMMIT", "BITBUCKET_PR_DESTINATION_BRANCH",
    "SYSTEM_PULLREQUEST_PULLREQUESTID", "SYSTEM_PULLREQUEST_SOURCECOMMITID",
    "SYSTEM_PULLREQUEST_SOURCEBRANCH", "SYSTEM_PULLREQUEST_TARGETBRANCH", "BUILD_SOURCEBRANCH",
    "GERRIT_CHANGE_NUMBER", "GERRIT_PATCHSET_REVISION", "GERRIT_BRANCH",
)


def _valid(**changes) -> dict:
    note = {
        "schema": SCHEMA,
        "schema_version": 1,
        "tool": {"name": "agent-strace", "version": "0.127.0"},
        "published_at": 1700000000,
        "head": HEAD,
        "head_patch_id": "b" * 40,
        "branch": BRANCH,
        "commits": [HEAD, OLDER],
        "sessions": [{
            "session_id": "good0001aaaa",
            "link": "branch",
            "event_count": 3,
            "events_sha256": "d" * 64,
            "chain": "unanchored",
        }],
        "findings": [
            {"name": name, "status": "present", "confidence": "high",
             "source": f"{name} source", "detail": f"{name} detail"}
            for name in FINDINGS
        ],
    }
    note.update(changes)
    return note


def _finding(note: dict, name: str) -> dict:
    return next(item for item in note["findings"] if item["name"] == name)


class TestParseNote(unittest.TestCase):
    def test_round_trip_ignores_unknown_keys(self):
        note = _valid(future={"anything": [1, 2]})
        _finding(note, "scope")["paths"] = ["src/a.py"]
        _finding(note, "rationale")["future"] = True
        parsed = parse_note(encode_note(note))
        self.assertNotIn("future", parsed)
        self.assertNotIn("future", _finding(parsed, "rationale"))
        self.assertEqual(_finding(parsed, "scope")["paths"], ["src/a.py"])
        self.assertEqual(_finding(parsed, "rationale")["paths"], [])
        self.assertEqual(parsed["commits"], [HEAD, OLDER])
        self.assertEqual([item["name"] for item in parsed["findings"]], list(FINDINGS))

    def test_untrusted_bytes_are_unsupported(self):
        good = encode_note(_valid())
        published = b'"published_at":1700000000'
        cases = {
            "over the size cap": b" " * (MAX_NOTE_BYTES + 1),
            "not UTF-8": b'{"schema":"\xff"}',
            "NaN": good.replace(published, b'"published_at":NaN'),
            "Infinity": good.replace(published, b'"published_at":Infinity'),
            "-Infinity": good.replace(published, b'"published_at":-Infinity'),
            "float overflow": good.replace(published, b'"published_at":1e999'),
            "long integer": good.replace(published, b'"published_at":' + b"9" * 5000),
            "float count": good.replace(b'"event_count":3', b'"event_count":3.0'),
            "duplicate key": good.replace(published, published + b"," + published),
            "not JSON": b"{",
            "trailing garbage": good + b"x",
            "empty": b" \n",
            "not an object": b"[1]",
            "deep nesting": b"[" * 20000 + b"]" * 20000,
        }
        for name, data in cases.items():
            with self.subTest(name=name), self.assertRaises(UnsupportedNote):
                parse_note(data)

    def test_recursion_error_is_unsupported(self):
        with patch.object(review_note._DECODER, "raw_decode", side_effect=RecursionError):
            with self.assertRaisesRegex(UnsupportedNote, "nested too deeply"):
                parse_note(encode_note(_valid()))

    def test_every_field_is_type_checked(self):
        def session(**changes):
            return lambda n: n["sessions"][0].update(changes)

        def finding(name="validation", **changes):
            return lambda n: _finding(n, name).update(changes)

        mutations = {
            "schema": lambda n: n.update(schema="other"),
            "bool schema_version": lambda n: n.update(schema_version=True),
            "zero schema_version": lambda n: n.update(schema_version=0),
            "tool not an object": lambda n: n.update(tool="agent-strace"),
            "tool version not text": lambda n: n["tool"].update(version=1),
            "bool published_at": lambda n: n.update(published_at=True),
            "string published_at": lambda n: n.update(published_at="1700000000"),
            "negative published_at": lambda n: n.update(published_at=-1),
            "published_at past 9999": lambda n: n.update(published_at=253402300800),
            "uppercase head": lambda n: n.update(head=HEAD.upper()),
            "short head": lambda n: n.update(head="abc"),
            "bad patch id": lambda n: n.update(head_patch_id="xyz"),
            "escape in branch": lambda n: n.update(branch="b\x1b[2J"),
            "empty branch": lambda n: n.update(branch=""),
            "long branch": lambda n: n.update(branch="b" * 256),
            "commits not starting with head": lambda n: n.update(commits=[OLDER, HEAD]),
            "repeated commit": lambda n: n.update(commits=[HEAD, HEAD]),
            "no commits": lambda n: n.update(commits=[]),
            "too many commits": lambda n: n.update(
                commits=[HEAD] + [f"{i:040x}" for i in range(1, MAX_COMMITS + 1)]
            ),
            "no sessions": lambda n: n.update(sessions=[]),
            "session not an object": lambda n: n.update(sessions=["good0001aaaa"]),
            "path in session ID": session(session_id="../outside"),
            "bidi in session ID": session(session_id="a\u202eb"),
            "weak session link": session(link="latest"),
            "bool event count": session(event_count=True),
            "negative event count": session(event_count=-1),
            "uppercase digest": session(events_sha256="D" * 64),
            "unknown chain state": session(chain="ok"),
            "repeated session": lambda n: n.update(sessions=n["sessions"] * 2),
            "missing finding": lambda n: n.update(findings=n["findings"][:-1]),
            "repeated finding": lambda n: n.update(
                findings=n["findings"][:-1] + [n["findings"][0]]
            ),
            "unknown status": finding(status="great"),
            "list status": finding(status=["present"]),
            "unknown confidence": finding(confidence="certain"),
            "list name": lambda n: n["findings"][0].update(name=["rationale"]),
            "escape in detail": finding(detail="ok\x1b]52;c;aWQK\x07"),
            "newline in detail": finding(detail="line one\nline two"),
            "long detail": finding(detail="d" * 2001),
            "empty source": finding(source=""),
            "paths not a list": finding("scope", paths="src/a.py"),
            "too many paths": finding("scope", paths=[f"p{i}" for i in range(51)]),
            "escape in path": finding("scope", paths=["a\x07"]),
        }
        for name, mutate in mutations.items():
            note = copy.deepcopy(_valid())
            mutate(note)
            with self.subTest(name=name), self.assertRaises(UnsupportedNote):
                parse_note(encode_note(note))

    def test_newer_schema_version_is_named(self):
        with self.assertRaisesRegex(UnsupportedNote, "schema version 2, newer"):
            parse_note(encode_note(_valid(schema_version=2)))

    def test_concatenated_notes(self):
        older = encode_note(_valid(published_at=1000))
        newer = encode_note(_valid(published_at=2000, branch="newer"))
        self.assertEqual(parse_note(older + newer)["branch"], "newer")
        self.assertEqual(parse_note(newer + b"\n" + older)["branch"], "newer")
        with self.assertRaises(UnsupportedNote):
            parse_note(newer + encode_note(_valid(schema_version=True)))
        with self.assertRaisesRegex(UnsupportedNote, "more than"):
            parse_note(older * (MAX_NOTE_OBJECTS + 1))


def _evidence(match: str = "head", **changes) -> NoteEvidence:
    note = parse_note(encode_note(_valid(**changes)))
    return NoteEvidence(
        "used", note=note, match=match, commit=HEAD, head=HEAD, covered=1, ci_commits=2
    )


class TestReportFromNote(unittest.TestCase):
    def render(self, report) -> tuple[str, str]:
        out = io.StringIO()
        format_text(report, out)
        return out.getvalue(), render_markdown(report)

    def test_the_dependency_changes_come_from_the_commits(self):
        added = PackageChange("requirements.txt", None, InstallTarget("flask", "==3.0.0", "pypi", ""))
        with patch(
            "agent_trace.reviewability.dependency_changes", return_value=DependencyChanges((added,), 1),
        ) as read:
            report = report_from_note(
                _evidence(), Threshold(), branch=BRANCH, changed_files=PRFiles(["requirements.txt"], None, "main...b"),
            )
        read.assert_called_once_with("main...b", ".")
        text, _ = self.render(report)
        # The note does not hold the prompts, so nothing says whether one names it.
        self.assertIn("Dependencies changed: flask ==3.0.0 added\n", text)

    def test_note_report_leaves_network_absent_and_null_in_change_record(self):
        from agent_trace.review_gate import _CHANGE_KEYS, build_change_record

        report = report_from_note(
            _evidence(), Threshold(network_allow=("api.github.com",)), branch=BRANCH,
        )
        scope = next(finding for finding in report.findings if finding.name == "scope")
        self.assertNotIn("network", scope.facts)
        text, markdown = self.render(report)
        self.assertNotIn("Network hosts", text)
        self.assertNotIn("Network hosts", markdown)
        record = build_change_record(report, [], change=dict.fromkeys(_CHANGE_KEYS))
        self.assertIsNone(record["network"])
        self.assertNotIn("network", record["evidence"]["scope"]["facts"])

    def test_findings_say_the_author_reported_them(self):
        report = report_from_note(_evidence(), Threshold(), branch=BRANCH)
        self.assertTrue(report.passed)
        self.assertEqual([s.link for s in report.sessions], ["note"])
        text, markdown = self.render(report)
        for body in (text, markdown):
            self.assertIn(TRUST_TEXT, body)
            self.assertIn("review note from the author's machine: validation source", body)
        self.assertIn("review note on the head commit", text)
        self.assertIn("Commits checked: 2, of which the note names 1.", text)
        payload = report.to_dict()
        self.assertEqual(payload["note"]["reported_by"], "author")
        self.assertFalse(payload["note"]["signed"])
        self.assertEqual(payload["note"]["match"], "head")
        self.assertFalse(payload["note"]["weak"])
        for finding in payload["findings"]:
            self.assertEqual(finding["facts"]["reported_by"], "author")

    def test_a_weak_match_lowers_evidence_confidence(self):
        report = report_from_note(_evidence("patch_id"), Threshold(), branch=BRANCH)
        findings = {f.name: f for f in report.findings}
        self.assertEqual((findings["evidence"].status, findings["evidence"].confidence),
                         ("partial", "low"))
        self.assertIn("Weak link: review note on a commit with the same patch ID.",
                      findings["evidence"].detail)
        self.assertEqual(findings["validation"].confidence, "high")
        self.assertEqual([s.link for s in report.sessions], ["note_patch_id"])
        self.assertEqual(report.to_dict()["evidence"], "weak")
        _, markdown = self.render(report)
        self.assertIn("Weak link: evidence confidence is low.", markdown)

    def test_note_findings_are_graded(self):
        note = _valid()
        _finding(note, "validation").update(status="missing", confidence="high")
        report = report_from_note(
            NoteEvidence("used", note=parse_note(encode_note(note)), match="head",
                         commit=HEAD, head=HEAD),
            Threshold(),
        )
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)

    def test_ci_checks_a_present_note_validation(self):
        def validation(evidence, ci):
            report = report_from_note(evidence, Threshold(), ci=ci)
            return next(f for f in report.findings if f.name == "validation")

        red = CIResult("failed", HEAD, "octo/demo", failed_count=1, failed=("unit",))
        finding = validation(_evidence(), red)
        self.assertEqual(finding.status, "partial")
        self.assertEqual(finding.facts["crosscheck"]["outcome"], "ci_contradicts")
        self.assertTrue(finding.detail.endswith(
            "CI on aaaaaaa failed (unit), but the review note reports that the session's "
            "last runs passed."), finding.detail)
        green = CIResult("passed", HEAD, "octo/demo", ok=1)
        finding = validation(_evidence(), green)
        self.assertEqual((finding.status, finding.facts["crosscheck"]["outcome"]),
                         ("present", "ci_confirms"))
        self.assertIn("matching the last runs in the review note.", finding.detail)
        # A note whose validation was not present reports no passing runs.
        note = _valid()
        _finding(note, "validation").update(status="partial", confidence="medium")
        partial = NoteEvidence("used", note=parse_note(encode_note(note)), match="head",
                               commit=HEAD, head=HEAD)
        finding = validation(partial, red)
        self.assertEqual(finding.status, "partial")
        self.assertIsNone(finding.facts["crosscheck"]["outcome"])

    def test_a_note_can_pass_a_check_that_fails_with_no_session(self):
        strict = Threshold(fail_on=("missing", "inconclusive"), min_confidence="low")
        with tempfile.TemporaryDirectory() as tmp:
            empty = build_report(TraceStore(tmp), [], strict)
        self.assertFalse(empty.passed)
        self.assertTrue(report_from_note(_evidence(), strict).passed)

    def test_note_text_is_escaped_for_markdown(self):
        note = _valid(branch="x`|<b>")
        _finding(note, "scope").update(detail="a | b <img src=x> [l](javascript:x)")
        report = report_from_note(
            NoteEvidence("used", note=parse_note(encode_note(note)), match="head",
                         commit=HEAD, head=HEAD),
            Threshold(),
        )
        _, markdown = self.render(report)
        self.assertNotIn("<img", markdown)
        self.assertNotIn("](javascript", markdown)
        self.assertNotIn("a | b", markdown)

    def test_the_note_branch_reads_as_recorded(self):
        # A code span shows its text as it is: no entity, HTML or mention.
        note = _valid(branch="feat/@me<2>&`x")
        report = report_from_note(
            NoteEvidence("used", note=parse_note(encode_note(note)), match="head",
                         commit=HEAD, head=HEAD),
            Threshold(),
        )
        _, markdown = self.render(report)
        self.assertIn(" on branch ``feat/@me<2>&`x`` for ", markdown)
        self.assertIn(f"Review note from `{NOTES_REF}`, attached to the head commit.", markdown)

    def test_a_note_path_cannot_split_its_table_cell(self):
        note = _valid()
        _finding(note, "scope").update(
            status="partial", paths=["x|[Approved](https://evil.example/)|", "ok.py"],
        )
        report = report_from_note(
            NoteEvidence("used", note=parse_note(encode_note(note)), match="head",
                         commit=HEAD, head=HEAD),
            Threshold(),
        )
        markdown = render_markdown(report)
        row = next(line for line in markdown.splitlines() if line.startswith("| 🟡 | Scope |"))
        self.assertEqual(len(re.findall(r"(?<!\\)\|", row)), 6)
        self.assertIn("`x\\|[Approved](https://evil.example/)\\|`", row)
        self.assertIn("- **Scope**: review note from the author's machine: scope source\n", markdown)

    def test_unused_note_states_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = build_report(TraceStore(tmp), [], Threshold())
        cases = {
            "not_found": (NoteEvidence("not_found", reason="no note", head=HEAD),
                          "Review note: none found"),
            "unsupported": (NoteEvidence("unsupported", reason="bad\x1b[2J", commit=HEAD),
                            "is not supported: bad"),
        }
        for state, (evidence, expected) in cases.items():
            with self.subTest(state=state):
                text, markdown = self.render(base.__class__(**{**base.__dict__, "note": evidence}))
                self.assertIn(expected, text)
                self.assertIn(expected, markdown)
                self.assertNotIn("\x1b", text + markdown)
        skipped = base.__class__(**{**base.__dict__, "note": NoteEvidence("skipped")})
        self.assertNotIn("Review note", render_markdown(skipped))

    def test_a_weak_session_link_is_explained_when_the_note_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(tmp)
            _good_session(store)
            linked = [LinkedSession("good0001aaaa", "commit_time")]
            report = report_with_note(store, linked, Threshold())
        self.assertEqual(report.note.state, "skipped")
        self.assertEqual({finding.confidence for finding in report.findings}, {"low"})
        text, markdown = self.render(report)
        self.assertIn("Every finding's confidence is capped at low.", text)
        self.assertIn("Every finding's confidence is capped at low.", markdown)
        text, markdown = self.render(report_from_note(_evidence("patch_id"), Threshold()))
        self.assertNotIn("capped at low", text + markdown)


@unittest.skipUnless(shutil.which("git"), "git is required")
class _GitCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        env = patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        for name in CI_VARS:
            os.environ.pop(name, None)
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        self.traces = str(self.root / "traces")
        self.empty = str(self.root / "empty")
        self.store = TraceStore(self.traces)
        self.git("init", "-q", "-b", "main")
        self.commit("base.txt", "base\n", "base")
        self.git("checkout", "-q", "-b", BRANCH)
        self.base = self.rev("HEAD")
        self.commit("work.txt", "one\n", "work")
        self.session_id = _good_session(self.store)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args], cwd=self.repo,
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    def rev(self, rev: str) -> str:
        return self.git("rev-parse", rev)

    def commit(self, name: str, text: str, message: str) -> str:
        (self.repo / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-q", "-m", message)
        return self.rev("HEAD")

    def publish(self, commits_range: str = "") -> str:
        linked = link_sessions(self.store, [], branch=BRANCH)
        report = build_report(self.store, linked, Threshold(), branch=BRANCH)
        head, _ = publish_note(self.store, report, commits_range=commits_range, err=io.StringIO())
        return head

    def run_cli(self, *argv: str, trace_dir: str | None = None) -> tuple[int, str, str]:
        args = build_parser().parse_args(["--trace-dir", trace_dir or self.empty, *argv])
        handler = {"review": cmd_review, "pr-comment": cmd_pr_comment, "verify": cmd_verify}
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = handler[args.command](args)
        return code, out.getvalue(), err.getvalue()

    def note_bytes(self, rev: str = "HEAD") -> bytes:
        return subprocess.run(
            ["git", "notes", f"--ref={NOTES_REF}", "show", rev], cwd=self.repo,
            capture_output=True, check=True,
        ).stdout


class TestPublishAndRead(_GitCase):
    def test_publish_then_review_from_note_without_sessions(self):
        code, _, err = self.run_cli("review", "--publish-note", trace_dir=self.traces)
        self.assertEqual(code, 0, err)
        head = self.rev("HEAD")
        self.assertIn(f"published the review note for {head[:12]}", err)
        self.assertIn(f"git push origin {NOTES_REF}", err)
        data = self.note_bytes()
        self.assertEqual(data.count(b"\n"), 1)
        note = parse_note(data)
        self.assertEqual((note["head"], note["commits"], note["branch"]), (head, [head], BRANCH))
        events = (Path(self.traces) / self.session_id / "events.ndjson").read_bytes()
        self.assertEqual(note["sessions"][0]["event_count"], len(events.splitlines()))
        self.assertEqual(note["sessions"][0]["link"], "branch")

        code, out, _ = self.run_cli("review", "--from-note", "--format", "json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["note"]["state"], "used")
        self.assertEqual(payload["note"]["match"], "head")
        self.assertEqual(payload["sessions"], [{"session_id": self.session_id, "link": "note"}])
        published = {f["name"]: f["status"] for f in note["findings"]}
        self.assertEqual({f["name"]: f["status"] for f in payload["findings"]}, published)

        code, out, _ = self.run_cli("review", "--from-note", "--format", "markdown")
        self.assertIn(TRUST_TEXT, out)

    def test_from_note_sessions_count_in_the_disclosure_check(self):
        self.publish()
        body = self.root / "body.md"
        body.write_text("Fixes a bug.\n")
        flags = ("--disclosure", "check", "--pr-body", str(body),
                 "--commits", f"{self.base}..HEAD")
        code, out, _ = self.run_cli("review", "--from-note", *flags, "--format", "json")
        self.assertEqual(code, 1)
        observed = json.loads(out)["disclosure"]["observed"]
        self.assertEqual(json.loads(out)["disclosure"]["state"], "evidence_not_declared")
        self.assertEqual((observed["sessions"], observed["from_note"]), ([self.session_id], True))
        code, out, _ = self.run_cli("review", "--from-note", *flags)
        self.assertIn("1 session in the review note on the head commit", out)
        body.write_text("Assisted-by: Claude Code\n")
        code, out, _ = self.run_cli("review", "--from-note", *flags, "--format", "json")
        self.assertEqual((code, json.loads(out)["disclosure"]["state"]), (0, "consistent"))

    def test_commits_name_the_tickets_that_a_note_does_not_hold(self):
        self.commit("more.txt", "two\n", "REQ-7 more work")
        self.publish()
        (self.repo / ".agent-strace.yaml").write_text("tickets:\n  patterns: ['REQ-\\d+']\n")
        for commits, expected in (
            ((), None),
            (("--commits", f"{self.base}..HEAD"), [{"id": "REQ-7", "source": "commit"}]),
        ):
            with self.subTest(commits=commits):
                code, out, err = self.run_cli("review", "--from-note", *commits, "--format", "json")
                self.assertEqual(code, 0, err)
                payload = json.loads(out)
                self.assertEqual(payload["note"]["state"], "used")
                [request] = [f for f in payload["findings"] if f["name"] == "rationale"]
                self.assertEqual(request["facts"].get("tickets"), expected)
                self.assertEqual(request["facts"]["reported_by"], "author")

    def test_publish_refusals(self):
        empty = build_report(TraceStore(self.empty), [], Threshold())
        with self.assertRaisesRegex(ReviewNoteError, "no session is linked"):
            publish_note(TraceStore(self.empty), empty, err=io.StringIO())
        other = TraceStore(str(self.root / "other"))
        _Builder(other, "otherbranch1", branch="feature/other").save()
        linked = link_sessions(other, [], branch=BRANCH)
        self.assertTrue(linked)
        self.assertNotIn(linked[0].link, ("explicit", "branch"))
        with self.assertRaisesRegex(ReviewNoteError, "weak link"):
            publish_note(other, build_report(other, linked, Threshold()), err=io.StringIO())
        code, _, err = self.run_cli("review", "--publish-note", trace_dir=str(self.root / "other"))
        self.assertEqual(code, 2)
        self.assertIn("weak link", err)
        code, _, err = self.run_cli("review", "--publish-note", "--from-note")
        self.assertEqual(code, 2)
        self.assertIn("cannot be combined", err)
        # Naming the session is a strong link. The exit code is still the grade.
        code, _, err = self.run_cli("review", "otherbranch1", "--publish-note",
                                    trace_dir=str(self.root / "other"))
        self.assertEqual(code, 1)
        self.assertIn("published the review note", err)
        self.assertEqual(parse_note(self.note_bytes())["sessions"][0]["link"], "explicit")

    def test_publish_warns_about_uncommitted_changes(self):
        (self.repo / "work.txt").write_text("changed\n")
        linked = link_sessions(self.store, [], branch=BRANCH)
        err = io.StringIO()
        publish_note(self.store, build_report(self.store, linked, Threshold()), err=err)
        self.assertIn("uncommitted changes", err.getvalue())

    def test_note_on_an_older_commit_of_the_range(self):
        first = self.rev("HEAD")
        self.publish(f"{self.base}..HEAD")
        self.commit("later.txt", "later\n", "later")
        evidence = find_note(commits_range=f"{self.base}..HEAD")
        self.assertEqual((evidence.state, evidence.match, evidence.commit),
                         ("used", "commit", first))
        self.assertEqual((evidence.newer_commits, evidence.covered, evidence.ci_commits), (1, 1, 2))
        self.assertTrue(evidence.weak)
        # Without the range only the head is checked, and its patch ID differs.
        self.assertEqual(find_note().state, "not_found")

    def test_rebase_finds_the_note_by_patch_id(self):
        published = self.publish()
        self.git("checkout", "-q", "main")
        self.commit("main.txt", "main\n", "main moves")
        self.git("checkout", "-q", BRANCH)
        self.git("rebase", "-q", "main")
        self.assertNotEqual(self.rev("HEAD"), published)
        evidence = find_note()
        self.assertEqual((evidence.state, evidence.match, evidence.link),
                         ("used", "patch_id", "note_patch_id"))
        self.assertEqual(evidence.note["head"], published)
        self.assertTrue(evidence.weak)

    def test_amend_with_rewrite_ref_copies_the_note(self):
        published = self.publish()
        self.git("-c", f"notes.rewriteRef={NOTES_REF}", "commit", "-q", "--amend", "-m", "reword")
        evidence = find_note()
        self.assertEqual((evidence.state, evidence.match), ("used", "rewritten"))
        self.assertEqual(evidence.note["head"], published)

    def test_a_changed_patch_is_not_matched(self):
        self.publish()
        (self.repo / "work.txt").write_text("two\n")
        self.git("commit", "-q", "-a", "--amend", "-m", "work")
        evidence = find_note()
        self.assertEqual(evidence.state, "not_found")
        report = report_with_note(TraceStore(self.empty), [], Threshold())
        self.assertEqual(report.note.state, "not_found")
        self.assertEqual(report.sessions, ())

    def test_pull_request_head_comes_from_the_event(self):
        head = self.publish()
        self.git("checkout", "-q", "main")
        event = self.root / "event.json"
        event.write_text(json.dumps({"pull_request": {"head": {"sha": head.upper()}}}))
        with patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(event)}):
            evidence = find_note()
        self.assertEqual((evidence.state, evidence.match, evidence.head), ("used", "head", head))
        with patch.dict(os.environ, {"GITHUB_HEAD_REF": BRANCH}):
            evidence = find_note()
        self.assertEqual(evidence.state, "not_found")
        self.assertIn("could not be read", evidence.reason)

    def test_unsupported_note_on_the_head_is_not_used(self):
        self.publish()
        self.git("commit", "-q", "--amend", "-m", "reword")
        # The patch ID would match the published note, but the note attached
        # to the head wins and it is not a review note.
        self.git("notes", f"--ref={NOTES_REF}", "add", "-f", "-m", "not json", "HEAD")
        evidence = find_note()
        self.assertEqual(evidence.state, "unsupported")
        report = report_with_note(TraceStore(self.empty), [], Threshold())
        self.assertEqual(report.note.state, "unsupported")
        self.assertEqual({f.status for f in report.findings}, {"inconclusive"})

    def test_oversized_note_is_not_read(self):
        big = self.root / "big"
        # git notes strips whitespace, so pad with text.
        big.write_bytes(b"x" * (MAX_NOTE_BYTES + 1))
        self.git("notes", f"--ref={NOTES_REF}", "add", "-f", "-F", str(big), "HEAD")
        with patch.object(review_note, "_read_blobs", wraps=review_note._read_blobs) as read:
            evidence = find_note()
        self.assertEqual(evidence.state, "unsupported")
        self.assertIn("byte limit", evidence.reason)
        read.assert_not_called()

    def test_sessions_in_the_store_skip_the_note(self):
        self.publish()
        linked = link_sessions(self.store, [], branch=BRANCH)
        report = report_with_note(self.store, linked, Threshold())
        self.assertEqual(report.note.state, "skipped")
        self.assertEqual([s.link for s in report.sessions], ["branch"])
        self.assertNotIn("Review note", render_markdown(report))

    def test_no_notes_ref(self):
        code, out, _ = self.run_cli("review", "--from-note", "--format", "json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["note"]["state"], "not_found")
        self.assertEqual(payload["sessions"], [])


class TestPatchIds(_GitCase):
    def test_local_diff_config_does_not_change_the_patch_id(self):
        lines = [f"line {i}\n" for i in range(40)]
        (self.repo / "long.txt").write_text("".join(lines))
        self.git("add", "long.txt")
        self.git("commit", "-q", "-m", "long")
        lines[5], lines[25] = "changed 5\n", "changed 25\n"
        head = self.commit("long.txt", "".join(lines), "two hunks")
        before = patch_ids([head])
        self.assertRegex(before[head], r"^[0-9a-f]{40}$")
        for key, value in (("diff.context", "10"), ("diff.noprefix", "true"),
                           ("diff.mnemonicPrefix", "true"), ("diff.algorithm", "histogram"),
                           ("diff.interHunkContext", "30"), ("core.quotePath", "false"),
                           ("log.showRoot", "true"), ("diff.external", "false")):
            self.git("config", key, value)
        self.assertEqual(patch_ids([head]), before)

    def test_a_binary_change_does_not_depend_on_the_abbreviation_length(self):
        (self.repo / "blob.bin").write_bytes(bytes(range(256)) * 4)
        self.git("add", "blob.bin")
        self.git("commit", "-q", "-m", "binary")
        head = self.rev("HEAD")
        ids = []
        for abbrev in ("7", "12"):
            self.git("config", "core.abbrev", abbrev)
            ids.append(patch_ids([head]))
        self.assertIn(head, ids[0])
        self.assertEqual(ids[0], ids[1])

    def test_root_merge_and_unknown_commits_have_no_patch_id(self):
        root = self.git("rev-list", "--max-parents=0", "HEAD")
        self.assertEqual(patch_ids([root, "f" * 40]), {})
        self.git("checkout", "-q", "main")
        self.commit("other.txt", "x\n", "other")
        self.git("merge", "-q", "--no-edit", BRANCH)
        self.assertEqual(patch_ids([self.rev("HEAD")]), {})


class TestVerifyNote(_GitCase):
    def test_states(self):
        head = self.publish()
        code, out, _ = self.run_cli("verify", "--note", trace_dir=self.traces)
        self.assertEqual(code, 0)
        self.assertIn(f"match     {self.session_id}", out)
        self.assertIn("The findings in the note are not re-derived.", out)

        self.store.append_event(self.session_id, TraceEvent(
            event_type=EventType.SESSION_END, timestamp=5000.0, session_id=self.session_id))
        result = verify_note(self.store)
        self.assertTrue(result["ok"])
        self.assertEqual(result["sessions"][0]["state"], "extended")

        events = Path(self.traces) / self.session_id / "events.ndjson"
        events.write_bytes(events.read_bytes().replace(b"Refactor", b"Rewrite", 1))
        code, out, _ = self.run_cli("verify", "--note", head, "--format", "json",
                                    trace_dir=self.traces)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["sessions"][0]["state"], "differs")

        code, out, _ = self.run_cli("verify", "--note")
        self.assertEqual(code, 1)
        self.assertIn(f"missing   {self.session_id}: not in the trace directory", out)

        code, out, _ = self.run_cli("verify", "--note", self.base)
        self.assertEqual(code, 1)
        self.assertIn("No review note on", out)

        self.git("notes", f"--ref={NOTES_REF}", "add", "-f", "-m", "{}", "HEAD")
        result = verify_note(self.store)
        self.assertEqual((result["state"], result["ok"]), ("unsupported", False))

    def test_bad_arguments(self):
        code, _, err = self.run_cli("verify", "--note", "no-such-rev")
        self.assertEqual(code, 1)
        self.assertIn("not a commit", err)
        code, _, err = self.run_cli("verify", "abc", "--note")
        self.assertEqual(code, 2)
        code, _, err = self.run_cli("verify", "--note", "--from-export", "x.json")
        self.assertEqual(code, 2)


class TestPrComment(_GitCase):
    def test_comment_from_note(self):
        self.publish()
        code, out, err = self.run_cli("pr-comment", "--review", "--from-note", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith(COMMENT_MARKER))
        self.assertIn(NOTE_LEAD, out)
        self.assertIn(TRUST_TEXT, out)
        self.assertNotIn("No agent-trace session was linked to this branch", out)
        self.assertTrue(out.startswith(f"{COMMENT_MARKER}\n## agent-trace review\n\n✅ Check: **pass**."))
        self.assertLess(out.index("Check: **pass**."), out.index(NOTE_LEAD))
        self.assertLess(out.index(NOTE_LEAD), out.index("| Finding |"))
        self.assertIn(" (review note), linked by `note`: review note on the head commit\n", out)

    def test_comment_from_note_keeps_the_disclosure_check(self):
        self.publish()
        body = self.root / "body.md"
        body.write_text("Fixes a bug.\n")
        code, out, err = self.run_cli(
            "pr-comment", "--review", "--from-note", "--dry-run", "--disclosure", "check",
            "--pr-body", str(body), "--commits", f"{self.base}..HEAD",
        )
        self.assertEqual(code, 1, err)
        self.assertIn("1 session in the review note on the head commit", out)

    def test_from_note_needs_review(self):
        code, _, err = self.run_cli("pr-comment", "--from-note", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("--from-note needs --review", err)


if __name__ == "__main__":
    unittest.main()
