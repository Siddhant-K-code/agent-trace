"""Tests for listing the changes merged in a period."""

import contextlib
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.changes_export import _cell, _message_number, _Records, _Row, draw_sample
from agent_trace.cli import _run_handler, build_parser, cmd_export
from agent_trace.evidence_packet import canonical_digest
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.outcomes import _git_bytes
from agent_trace.review_note import NOTES_REF, encode_note
from agent_trace.store import TraceStore

DAY = 86400
SINCE = 1_790_812_800  # 2026-10-01T00:00:00Z
NOW = SINCE + 100 * DAY
PERIOD = ("--since", "2026-10-01", "--until", "2026-12-31")
CODE = "def total(items):\n    amount = 0\n    for item in items:\n        amount += item\n    return amount\n"


def utc(when):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


class ChangesCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.traces = self.root / "traces"
        self.store = TraceStore(self.traces)
        self.count = 0
        for name in ("GITHUB_TOKEN", "GH_TOKEN"):
            self.env(name, None)
        clock = patch("agent_trace.changes_export.time.time", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", "https://user:secret@github.com/Acme/app.git")
        self.commit("chore: start", SINCE - 10 * DAY)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)

    def env(self, name, value):
        patched = patch.dict(os.environ, {name: value or ""})
        patched.start()
        self.addCleanup(patched.stop)
        if value is None:
            del os.environ[name]

    def git(self, *args, when=SINCE, author="Dev", cwd=None):
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": "dev@example.com",
            "GIT_COMMITTER_NAME": "Merger", "GIT_COMMITTER_EMAIL": "merger@example.com",
            "GIT_AUTHOR_DATE": f"@{when} +0000", "GIT_COMMITTER_DATE": f"@{when} +0000",
        }
        return subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args], check=True, capture_output=True, env=env,
        ).stdout.decode().strip()

    def commit(self, message, when, files=None, author="Dev"):
        self.count += 1
        for name, text in (files or {f"file{self.count}.txt": f"text {self.count}\n"}).items():
            (self.repo / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, when=when, author=author)
        return self.git("rev-parse", "HEAD")

    def merge(self, number, when, *messages, title="Add a thing", author="Dev", files=None):
        """Merge a branch of one commit per message, as GitHub's merge button does."""
        self.git("switch", "-q", "-c", f"feature-{number}")
        commits = [self.commit(text, when - 60, files, author) for text in messages or ("feat: work",)]
        self.git("switch", "-q", "main")
        self.git(
            "merge", "-q", "--no-ff", f"feature-{number}", "-m",
            f"Merge pull request #{number} from acme/feature-{number}\n\n{title}", when=when,
        )
        return self.git("rev-parse", "HEAD"), commits

    def session(self, session_id, text=CODE, name="app.py", when=SINCE + DAY, **meta):
        found = SessionMeta(session_id=session_id, agent_name="codex", attribution={
            "working_dir": str(self.repo), "git_repo": "https://github.com/acme/app.git",
        }, **meta)
        found.started_at = when
        self.store.create_session(found)
        self.store.append_event(session_id, TraceEvent(EventType.TOOL_CALL, when + 1, session_id=session_id, data={
            "tool_name": "Write", "arguments": {"file_path": str(self.repo / name), "content": text},
        }))

    def note(self, commit, session_id, patch_id=None, when=SINCE):
        finding = {"confidence": "high", "source": "tests", "detail": "ok"}
        note = {
            "schema": "agent-strace.review-note", "schema_version": 1,
            "tool": {"name": "agent-strace", "version": "1.0.0"}, "published_at": when,
            "head": commit, "head_patch_id": patch_id, "branch": "feature", "commits": [commit],
            "sessions": [{
                "session_id": session_id, "link": "explicit", "event_count": 1,
                "events_sha256": "0" * 64, "chain": "unanchored",
            }],
            "findings": [
                {"name": name, "status": status, **finding} for name, status in (
                    ("rationale", "present"), ("validation", "missing"), ("scope", "present"),
                    ("stewardship", "present"), ("evidence", "partial"),
                )
            ],
        }
        path = self.root / "note.json"
        path.write_bytes(encode_note(note))
        blob = self.git("hash-object", "-w", str(path))
        self.git("notes", f"--ref={NOTES_REF}", "add", "-f", "-C", blob, commit)

    def record(self, name, number, head="", repository="acme/APP", result="pass", independent="yes", **extra):
        data = {
            "schema": "agent-strace-change-record/v1",
            "change": {"forge": "github", "repository": repository, "id": str(number), "head_sha": head or None},
            "agent_involvement": {"sessions": [{"session_id": "recorded1"}]},
            "evidence": {"request": {"facts": {"tickets": [{"id": "PAY-9", "source": "prompt"}]}}},
            "approval": {"recorded": independent is not None, "independent": independent},
            "gate": {"result": result},
            "integrity": {"algorithm": "sha256"},
            **extra,
        }
        data["integrity"]["record_sha256"] = canonical_digest(data)
        path = self.root / "records" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return path

    def pull_merge(self, subject, files=None, shared_files=None):
        """Merge a shared branch with a pull request into a local one with two commits."""
        base = self.git("rev-parse", "HEAD")
        local = [self.commit(f"hotfix {part}", SINCE + part * DAY, files if part == 1 else None) for part in (1, 2)]
        self.git("switch", "-q", "-c", "shared", base)
        pull = self.commit("feat: shared (#3)", SINCE + 3 * DAY, shared_files)
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "shared", "-m", subject, when=SINCE + 4 * DAY)
        return local, pull, self.git("rev-parse", "HEAD")

    def export(self, *flags, period=PERIOD, form="changes"):
        argv = ["--trace-dir", str(self.traces), "export", "--format", form, *period, *flags]
        out, err = io.StringIO(newline=""), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = _run_handler(build_parser().parse_args(argv), cmd_export)
        return code, out.getvalue(), err.getvalue()

    def changes(self, *flags, **kwargs):
        """Return the header, the pull requests and the direct changes."""
        code, out, err = self.export(*flags, **kwargs)
        self.assertEqual(code, 0, err)
        header, *rows = map(json.loads, out.splitlines())
        self.assertEqual(header["row_count"], len(rows))
        split = header["changes"]
        self.assertEqual({row["record"] for row in rows[:split]} - {"change"}, set())
        self.assertEqual({row["record"] for row in rows[split:]} - {"direct_change"}, set())
        return header, rows[:split], rows[split:]

    def refused(self, reason, *flags, **kwargs):
        code, out, err = self.export(*flags, **kwargs)
        self.assertEqual((code, out), (1, ""))
        self.assertIn(reason, err)
        self.assertEqual(err.count("\n"), 1)


class TestPopulation(ChangesCase):
    def test_merges_squashes_and_direct_changes(self):
        merge, commits = self.merge(7, SINCE + DAY, "feat: one", "feat: two", author="Ann")
        squash = self.commit("feat: three (#8)", SINCE + 2 * DAY, author="Bob")
        direct = self.commit("hotfix: now", SINCE + 3 * DAY, author="Cat")
        header, pulls, others = self.changes()
        self.assertEqual(
            [(row["number"], row["merge_commit"], row["merged_at"], row["authors"]) for row in pulls],
            [(7, merge, utc(SINCE + DAY), ["Ann"]), (8, squash, utc(SINCE + 2 * DAY), ["Bob"])],
        )
        self.assertEqual(
            [(row["number"], row["merge_commit"], row["authors"]) for row in others], [(None, direct, ["Cat"])]
        )
        self.assertEqual(pulls[0]["agent_sessions"], [])
        self.assertIsNone(pulls[0]["review"])
        self.assertEqual(
            {key: header[key] for key in (
                "record", "schema", "repository", "branch", "tip", "since", "until", "timezone",
                "generated_at", "tip_committed_at", "pull_requests_from", "changes", "direct_changes", "sample",
            )},
            {
                "record": "header", "schema": "agent-strace-changes/v1", "repository": "Acme/app",
                "branch": "main", "tip": direct, "since": "2026-10-01T00:00:00Z",
                "until": "2026-12-31T23:59:59Z", "timezone": "UTC", "generated_at": utc(NOW), "tip_committed_at": utc(SINCE + 3 * DAY),
                "pull_requests_from": "commit_messages", "changes": 2, "direct_changes": 1, "sample": None,
            },
        )
        self.assertEqual(header["queries"], [f"git log --first-parent {direct}"])
        self.assertIn("no GITHUB_TOKEN or GH_TOKEN is set", header["limits"][0])

    def test_only_the_period_is_listed(self):
        end = SINCE + 92 * DAY
        self.commit("feat: before (#1)", SINCE - 1)
        self.commit("feat: first second (#2)", SINCE)
        self.commit("feat: last second (#3)", end - 1)
        self.commit("feat: after (#4)", end)
        _, pulls, others = self.changes()
        self.assertEqual([row["number"] for row in pulls], [2, 3])
        self.assertEqual(others, [])

    def test_a_number_named_again_later_stays_in_its_period(self):
        first = self.commit("feat: one (#5)", SINCE + DAY)
        self.commit("feat: one again (#5)", SINCE + 95 * DAY)
        _, pulls, _ = self.changes()
        self.assertEqual([(row["number"], row["commits"]) for row in pulls], [(5, [first])])

    def test_every_commit_of_a_pull_request_is_listed(self):
        first = self.commit("feat: one (#5)", SINCE + DAY)
        last = self.commit("feat: two (#5)", SINCE + DAY + 1)
        _, pulls, _ = self.changes()
        self.assertEqual([(row["merge_commit"], row["commits"]) for row in pulls], [(last, [first, last])])

    def test_a_wrong_date_hides_no_commit(self):
        self.commit("feat: one (#1)", SINCE + DAY)
        old = self.commit("chore: dated in 2020", 1_577_836_800)
        future = self.commit("chore: dated in 2099", 4_070_908_800)
        self.commit("feat: two (#2)", SINCE + 2 * DAY)
        header, pulls, others = self.changes()
        self.assertEqual(
            [(row["merge_commit"], row["merged_at"], row["time_from"]) for row in others],
            [(old, utc(SINCE + DAY), "estimate"), (future, utc(SINCE + 2 * DAY), "estimate")],
        )
        self.assertEqual([row["time_from"] for row in pulls], ["commit", "commit"])
        self.assertTrue(any(limit.startswith("2 row(s) have a commit whose date") for limit in header["limits"]))

    def test_a_wrong_date_at_the_edge_of_the_period(self):
        self.commit("chore: last quarter", SINCE - 5 * DAY)
        for wrong in (1_577_836_800, 4_070_908_800):
            self.commit("chore: wrong", wrong)
        self.commit("feat: one (#1)", SINCE + DAY)
        _, _, others = self.changes()
        self.assertEqual([row["merged_at"] for row in others], [utc(SINCE), utc(SINCE + DAY)])

    def test_a_wrong_date_moves_no_other_commit_into_the_period(self):
        self.commit("chore: a clock that is ahead", SINCE + 30 * DAY)
        for day in range(9, 1, -1):
            self.commit(f"feat: x (#{day})", SINCE - day * DAY)
        inside = self.commit("feat: y (#20)", SINCE + DAY)
        _, pulls, others = self.changes()
        self.assertEqual(([row["merge_commit"] for row in pulls], others), ([inside], []))

    def test_dates_that_contradict_each_other_are_both_listed(self):
        last = self.commit("chore: x", SINCE - 5 * DAY)
        old = self.commit("hotfix: a clock that is behind", SINCE - 8 * DAY)
        self.commit("feat: one (#1)", SINCE + 6 * DAY)
        _, _, others = self.changes()
        self.assertEqual([row["merge_commit"] for row in others], [last, old])
        self.assertEqual({row["time_from"] for row in others}, {"estimate"})

    def test_a_wrong_date_on_the_other_side_of_a_pull_merge(self):
        base = self.git("rev-parse", "HEAD")
        self.commit("hotfix", SINCE + DAY)
        self.git("switch", "-q", "-c", "shared", base)
        old = self.commit("feat: shared", 1_577_836_800)
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "shared", "-m", "Merge branch 'main' of host:app", when=SINCE + 2 * DAY)
        _, _, others = self.changes()
        self.assertIn((old, "estimate"), [(row["merge_commit"], row["time_from"]) for row in others])

    def test_sessions_are_linked_to_the_commit_and_not_to_the_pull_merge(self):
        for subject in ("Merge branch 'main' of host:app", "Merge branch 'main' of host:app (#50)"):
            with self.subTest(subject):
                self.setUp()
                self.session("writer000001", when=SINCE)
                _, _, merge = self.pull_merge(subject, {"app.py": CODE})
                _, pulls, others = self.changes()
                linked = [row["merge_commit"] for row in (*pulls, *others) if row["agent_sessions"]]
                self.assertEqual(linked, [others[0]["merge_commit"]])
                self.assertNotEqual(linked, [merge])

    def test_a_pull_merge_with_a_branch_that_was_merged_before(self):
        shared = self.commit("feat: shared", SINCE - 8 * DAY)
        self.git("switch", "-q", "-c", "x")
        self.commit("feat: x", SINCE - 7 * DAY)
        self.git("switch", "-q", "main")
        self.git("reset", "-q", "--hard", "main~1")
        self.git("merge", "-q", "--no-ff", "x", "-m", "Merge branch 'x'", when=SINCE - 6 * DAY)
        self.session("writer000001", when=SINCE)
        hotfix = self.commit("hotfix", SINCE + DAY, {"app.py": CODE})
        self.git("switch", "-q", "-c", "shared", shared)
        second = self.commit("feat: shared again", SINCE + DAY)
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "shared", "-m", "Merge branch 'main' of host:app", when=SINCE + 2 * DAY)
        _, _, others = self.changes()
        linked = {row["merge_commit"]: bool(row["agent_sessions"]) for row in others}
        self.assertEqual(linked, {hotfix: True, second: False, self.git("rev-parse", "HEAD"): False})

    def test_both_sides_of_a_pull_merge_are_listed(self):
        local, pull, merge = self.pull_merge("Merge branch 'main' of github.com:acme/app")
        header, pulls, others = self.changes()
        self.assertEqual([row["merge_commit"] for row in pulls], [pull])
        self.assertEqual([row["merge_commit"] for row in others], [*local, merge])
        self.assertEqual(header["queries"][1:], ["git log --first-parent MERGE^2, for 1 merge(s) of main into a local branch"])

    def test_main_merged_into_a_branch_that_became_main(self):
        for subject in (None, "Merge branch 'main' of github.com:acme/app into dev"):
            with self.subTest(subject):
                self.setUp()
                self.git("switch", "-q", "-c", "dev")
                local = [self.commit(f"dev {day}", SINCE + day * DAY) for day in (1, 2)]
                self.git("switch", "-q", "main")
                merges = [self.merge(number, SINCE + (2 + number) * DAY)[0] for number in (1, 2)]
                self.git("switch", "-q", "dev")
                self.git(
                    "merge", "-q", "--no-ff", "main", *(("-m", subject) if subject else ("--no-edit",)),
                    when=SINCE + 5 * DAY,
                )
                merge = self.git("rev-parse", "HEAD")
                if subject is None:
                    self.assertEqual(self.git("log", "-1", "--format=%s"), "Merge branch 'main' into dev")
                self.git("switch", "-q", "main")
                self.git("merge", "-q", "--ff-only", "dev")
                self.git("update-ref", "refs/remotes/origin/main", merge)
                header, pulls, others = self.changes()
                self.assertEqual([(row["number"], row["merge_commit"]) for row in pulls], [*zip((1, 2), merges)])
                self.assertEqual([row["merge_commit"] for row in others], [*local, merge])
                self.assertFalse(any("brought in commits" in limit for limit in header["limits"]))

    def test_a_gitlab_merge_request_from_a_branch_named_main(self):
        _, _, merge = self.pull_merge("Merge branch 'main' into 'main'\n\nTitle\n\nSee merge request acme/app!12")
        _, pulls, others = self.changes()
        self.assertEqual([(row["number"], row["merge_commit"]) for row in pulls], [(12, merge)])
        self.assertEqual(len(others), 2)

    def test_a_merge_that_can_hide_pull_requests_is_named(self):
        self.pull_merge("sync with the shared branch")
        header, pulls, _ = self.changes()
        self.assertEqual(pulls, [])
        self.assertTrue(any(
            limit.startswith("1 merge(s) brought in commits whose messages name 1 other number(s), such as #3,")
            for limit in header["limits"]
        ))

    def test_a_title_that_looks_like_a_pull_merge_hides_nothing(self):
        local, _, merge = self.pull_merge("Merge branch 'main' of github.com:fork/app (#50)")
        _, pulls, others = self.changes()
        self.assertEqual([(row["number"], row["merge_commit"]) for row in pulls], [(50, merge)])
        self.assertEqual([row["merge_commit"] for row in others], local)

    def test_a_later_commit_does_not_join_an_old_pull_request(self):
        first = self.commit("feat: one (#5)", SINCE + DAY)
        later = self.commit("hotfix for (#5)", SINCE + 60 * DAY)
        _, pulls, others = self.changes()
        self.assertEqual((pulls[0]["commits"], pulls[0]["merged_at"]), ([first], utc(SINCE + DAY)))
        self.assertEqual([row["merge_commit"] for row in others], [later])

    def test_a_merge_that_brings_in_an_older_branch(self):
        self.git("switch", "-q", "-c", "old")
        old = self.commit("feat: old work\n\nAgent-Strace-Session: abc", SINCE - 9 * DAY, author="Ann")
        self.git("switch", "-q", "main")
        self.commit("chore: before", SINCE - DAY)
        self.git("merge", "-q", "--no-ff", "old", "-m", "Merge pull request #9 from a/old", when=SINCE + DAY)
        _, pulls, _ = self.changes()
        self.assertEqual((pulls[0]["authors"], len(pulls[0]["agent_sessions"])), (["Ann"], 1))
        self.assertNotIn(old, pulls[0]["commits"])

    def test_a_commit_that_was_not_pushed_is_no_change(self):
        pushed = self.commit("feat: one (#1)", SINCE + DAY)
        self.git("update-ref", "refs/remotes/origin/main", pushed)
        self.commit("wip: local", SINCE + 2 * DAY)
        header, pulls, others = self.changes()
        self.assertEqual((header["tip"], header["branch"]), (pushed, "main"))
        self.assertEqual((len(pulls), others), (1, []))

    def test_the_numbers_in_merge_messages(self):
        for message, number in (
            ("Merge pull request #12 from a/b\n\nTitle (#3)", 12),
            ("feat: x (#12)\n\nbody", 12),
            ('Revert "feat: x (#12)" (#13)', 13),
            ("Merge branch 'x' into 'main'\n\nTitle\n\nSee merge request group/app!12", 12),
            ("Merged in feature/x (pull request #12)\n\nTitle", 12),
            ("Merge pull request 'Title' (#12) from x into main", 12),
            ("Merged PR 12: Title", 12),
            ("Merge pull request #12 in PRJ/app from x to main", 12),
            ("Pull request #12: Title", 12),
            ("Merge pull request 'Title' (!12) from x into main", 12),
            ("fix: see #12", None),
            ("Merge branch 'x'", None),
        ):
            with self.subTest(message):
                self.assertEqual(_message_number(message), number)

    def test_a_shallow_clone_that_misses_changes_is_refused(self):
        self.commit("feat: one (#1)", SINCE + DAY)
        self.commit("feat: two (#2)", SINCE + 2 * DAY)
        clone = self.root / "clone"
        self.git("clone", "-q", "--depth", "1", f"file://{self.repo}", str(clone))
        os.chdir(clone)
        self.refused("the clone is shallow and starts inside the period")

    def test_an_empty_period(self):
        header, pulls, others = self.changes()
        self.assertEqual((pulls, others), ([], []))
        self.assertEqual(header["rows_sha256"], hashlib.sha256(b"").hexdigest())


class TestGitHub(ChangesCase):
    def setUp(self):
        super().setUp()
        self.env("GH_TOKEN", "token-value")
        self.pulls = []
        self.of_commit = {}
        self.urls = []

    def pull(self, number, commit, when, base="main", head="f" * 40, title="Title", login="ann", **extra):
        return {
            "number": number, "merged_at": when and utc(when), "merge_commit_sha": commit,
            "updated_at": utc(when or NOW), "base": {"ref": base}, "head": {"sha": head, "ref": "topic"},
            "title": title, "user": {"login": login, "type": "User"}, **extra,
        }

    def answer(self, url, token):
        self.urls.append(url)
        self.assertEqual(token, "token-value")
        found = re.search(r"/commits/([0-9a-f]{40})/pulls$", url)
        if found:
            return self.of_commit.get(found[1], [])
        page = int(re.search(r"&page=(\d+)$", url)[1])
        return self.pulls[(page - 1) * 100:page * 100]

    def changes(self, *flags, **kwargs):
        with patch("agent_trace.changes_export._github_get", self.answer):
            return super().changes(*flags, **kwargs)

    def test_the_api_decides_what_a_pull_request_is(self):
        rebased = [self.commit(f"feat: part {part}", SINCE + DAY + part) for part in range(2)]
        squash = self.commit("feat: no number", SINCE + 2 * DAY)
        direct = self.commit("fix: an issue (#99)", SINCE + 3 * DAY)
        first = self.pull(4, rebased[1], SINCE + DAY + 1)
        self.pulls = [self.pull(5, squash, SINCE + 2 * DAY, login="bob"), first]
        self.of_commit = {rebased[0]: [first]}
        header, pulls, others = self.changes()
        self.assertEqual(
            [(row["number"], row["commits"], row["authors"], row["time_from"]) for row in pulls],
            [(4, rebased, ["ann"], "github"), (5, [squash], ["bob"], "github")],
        )
        self.assertEqual([row["merge_commit"] for row in others], [direct])
        root = "https://api.github.com/repos/Acme/app"
        self.assertEqual(header["pull_requests_from"], "github")
        self.assertEqual(header["queries"][1:], [
            f"GET {root}/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100",
            f"GET {root}/commits/COMMIT/pulls, for 2 commit(s)",
        ])
        self.assertNotIn("token-value", json.dumps(header))

    def test_a_commit_made_just_before_the_period(self):
        commit = self.commit("feat: queued", SINCE - 600)
        self.pulls = [self.pull(1, commit, SINCE + 300)]
        header, pulls, others = self.changes()
        self.assertEqual(([row["commits"] for row in pulls], others), ([[commit]], []))
        self.assertFalse(any("in this clone" in limit for limit in header["limits"]))

    def test_a_direct_commit_is_not_taken_for_a_part_of_a_merge(self):
        early = self.commit("feat: pushed early", SINCE + DAY)
        direct = self.commit("hotfix", SINCE + DAY + 10)
        merge, _ = self.merge(9, SINCE + DAY + 50)
        pull = self.pull(9, merge, SINCE + DAY + 50)
        self.pulls, self.of_commit = [pull], {early: [pull]}
        _, pulls, others = self.changes()
        self.assertEqual([row["commits"] for row in pulls], [[early, merge]])
        self.assertEqual([row["merge_commit"] for row in others], [direct])

    def test_a_commit_long_before_the_merge_is_not_a_part_of_it(self):
        early = self.commit("feat: pushed early", SINCE + DAY)
        direct = self.commit("hotfix", SINCE + DAY + 10)
        squash = self.commit("feat: the rest", SINCE + DAY + 600)
        pull = self.pull(9, squash, SINCE + DAY + 600)
        self.pulls, self.of_commit = [pull], {early: [pull]}
        _, pulls, others = self.changes()
        self.assertEqual([row["commits"] for row in pulls], [[early, squash]])
        self.assertEqual([row["merge_commit"] for row in others], [direct])

    def test_answers_that_name_different_merge_commits(self):
        first = self.commit("feat: one", SINCE + DAY)
        second = self.commit("feat: two", SINCE + DAY + 5)
        self.pulls = [self.pull(5, "a" * 40, SINCE + DAY)]
        self.of_commit = {first: [self.pull(5, second, SINCE + DAY)]}
        header, pulls, others = self.changes()
        self.assertEqual([(row["number"], row["commits"]) for row in pulls], [(5, [])])
        self.assertEqual([row["merge_commit"] for row in others], [first, second])
        self.assertTrue(any("1 pull request(s) have no commit on the branch" in limit for limit in header["limits"]))

    def test_a_rebase_merge_takes_one_request(self):
        parts = [self.commit(f"feat: part {part}", SINCE + DAY) for part in range(6)]
        pull = self.pull(4, parts[-1], SINCE + DAY)
        self.pulls, self.of_commit = [pull], {part: [pull] for part in parts}
        _, pulls, others = self.changes()
        self.assertEqual(([row["commits"] for row in pulls], others), ([parts], []))
        self.assertEqual(sum("/commits/" in url for url in self.urls), 1)

    def test_a_branch_that_had_another_name(self):
        commit = self.commit("feat: one", SINCE + DAY)
        other = self.commit("feat: two", SINCE + 2 * DAY)
        self.of_commit = {
            commit: [self.pull(1, commit, SINCE + DAY, base="master")],
            other: [self.pull(2, "a" * 40, SINCE + 2 * DAY, base="release")],
        }
        _, pulls, others = self.changes()
        self.assertEqual([row["number"] for row in pulls], [1])
        self.assertEqual([row["merge_commit"] for row in others], [other])

    def test_pull_requests_with_one_merge_commit(self):
        commit = self.commit("feat: both", SINCE + DAY)
        self.pulls = [self.pull(1, commit, SINCE + DAY), self.pull(2, commit, SINCE + DAY)]
        header, pulls, _ = self.changes()
        self.assertEqual([row["commits"] for row in pulls], [[commit], [commit]])
        self.assertFalse(any("git fetch and" in limit for limit in header["limits"]))

    def test_pull_requests_that_are_not_changes_of_the_period(self):
        inside = self.commit("feat: one", SINCE + DAY)
        other = self.commit("feat: two", SINCE + 2 * DAY)
        self.pulls = [
            self.pull(1, inside, SINCE + DAY), self.pull(2, other, None),
            self.pull(3, other, SINCE + DAY, base="release"), self.pull(4, "a" * 40, SINCE - 1),
        ]
        _, pulls, others = self.changes()
        self.assertEqual([row["number"] for row in pulls], [1])
        self.assertEqual([row["merge_commit"] for row in others], [other])

    def test_a_pull_request_that_the_clone_does_not_have_is_listed(self):
        self.pulls = [self.pull(6, "a" * 40, SINCE + DAY)]
        header, pulls, _ = self.changes()
        self.assertEqual([(row["number"], row["commits"]) for row in pulls], [(6, [])])
        self.assertTrue(any("Run git fetch" in limit for limit in header["limits"]))

    def test_pages_are_read_until_the_updates_are_older_than_the_period(self):
        self.pulls = [self.pull(n, None, SINCE + DAY) for n in range(1, 151)]
        self.pulls += [self.pull(n, None, SINCE - 50 * DAY) for n in range(151, 351)]
        _, pulls, _ = self.changes()
        self.assertEqual(len(pulls), 150)
        self.assertEqual(len(self.urls), 2)

    def http_error(self, code):
        error = urllib.error.HTTPError("https://api.github.com/x", code, "rate limit", {}, io.BytesIO(b""))
        # Unclosed, it warns when it is collected, into the stderr of a later
        # test that compares its stderr whole.
        self.addCleanup(error.close)
        return error

    def test_a_list_that_cannot_be_read_writes_nothing(self):
        for error, reason in (
            (self.http_error(403), "HTTP Error 403: rate limit"), (TimeoutError("token-value"), "TimeoutError"),
            (ValueError("Invalid header value b'Bearer token-value'"), "ValueError"),
        ):
            with self.subTest(reason), patch("agent_trace.changes_export._github_get", side_effect=error):
                self.refused(f"could not be read from GitHub: {reason}")
                self.assertNotIn("token-value", self.export()[2])

    def test_commits_are_not_looked_up_after_a_failure(self):
        first = self.commit("feat: one", SINCE + DAY)
        rest = [self.commit(f"feat: {day}", SINCE + day * DAY) for day in range(2, 5)]
        asked = self.answer

        def answer(url, token):
            if url.endswith(f"/commits/{rest[0]}/pulls"):
                self.urls.append(url)
                raise self.http_error(429)
            return asked(url, token)

        self.of_commit = {first: [self.pull(1, first, SINCE + DAY)]}
        self.answer = answer
        header, pulls, others = self.changes()
        self.assertEqual(([row["number"] for row in pulls], [row["merge_commit"] for row in others]), ([1], rest))
        self.assertEqual(sum("/commits/" in url for url in self.urls), 2)
        self.assertTrue(any(
            limit.startswith("3 commit(s) could not be looked up on GitHub (HTTP Error 429: rate limit)")
            for limit in header["limits"]
        ))

    def test_answers_of_the_wrong_shape_write_nothing(self):
        for answer, reason in (
            ({"message": "no"}, "did not answer with a list"), ([{"title": "x"}], "without a number"),
            ([{**self.pull(1, None, SINCE), "merged_at": "soon"}], "no readable merge time"),
        ):
            with self.subTest(reason), patch(
                "agent_trace.changes_export._github_get", return_value=answer
            ):
                self.refused(reason)

    def test_another_host_is_not_asked(self):
        self.git("remote", "set-url", "origin", "git@gitlab.com:group/sub/app.git")
        self.commit("feat: one (#1)", SINCE + DAY)
        header, _, _ = self.changes()
        self.assertEqual(self.urls, [])
        self.assertEqual(header["repository"], "group/sub/app")
        self.assertIn("origin is not on github.com", header["limits"][0])


class TestEvidence(ChangesCase):
    def links(self, row):
        return [(item["session_id"], item["link"]) for item in row["agent_sessions"]]

    def test_trailers_link_sessions(self):
        thread = "T-01234567-89ab-cdef-0123-456789abcdef"
        self.merge(1, SINCE + DAY, "feat: one\n\nAgent-Strace-Session: abc123")
        self.commit(
            f"feat: two (#2)\n\n* part\n\nAmp-Thread-ID: https://ampcode.com/threads/{thread}\n\n* more",
            SINCE + 2 * DAY,
        )
        self.commit("fix: three\n\nClaude-Session: https://claude.ai/code/session_01", SINCE + 3 * DAY)
        _, pulls, others = self.changes()
        self.assertEqual(self.links(pulls[0]), [("abc123", "commit_trailer")])
        self.assertEqual(self.links(pulls[1]), [(thread, "commit_trailer")])
        self.assertEqual(self.links(others[0]), [("https://claude.ai/code/session_01", "commit_trailer")])

    def test_the_trace_store_links_the_session_that_wrote_the_lines(self):
        self.session("writer000001")
        self.session("other0000001", text="def nothing():\n    x = 1\n    y = 2\n    return x\n", name="other.py")
        self.commit("feat: total (#1)", SINCE + 2 * DAY, {"app.py": CODE})
        self.commit("feat: unrelated (#2)", SINCE + 3 * DAY)
        header, pulls, _ = self.changes()
        self.assertEqual([self.links(row) for row in pulls], [[("writer000001", "merged_lines")], []])
        self.assertFalse(any("holds no session" in limit for limit in header["limits"]))

    def test_lines_on_the_shared_side_of_a_pull_merge_link_their_pull_request(self):
        self.session("writer000001", when=SINCE)
        self.pull_merge("Merge branch 'main' of host:app", shared_files={"app.py": CODE})
        _, pulls, others = self.changes()
        self.assertEqual([self.links(row) for row in pulls], [[("writer000001", "merged_lines")]])
        self.assertEqual([self.links(row) for row in others], [[], [], []])

    def test_only_the_messages_near_the_period_are_read(self):
        old = self.commit("feat: long ago (#1)", SINCE - 5 * DAY)
        self.session("writer000001", when=SINCE - 9 * DAY)
        inside = self.commit("feat: total (#2)", SINCE + DAY, {"app.py": CODE})
        late = self.commit("feat: later (#3)", SINCE + 95 * DAY)
        asked = []

        def read(cwd, *args, **kwargs):
            if any("%B" in arg for arg in args):
                asked.append(args)
            return _git_bytes(cwd, *args, **kwargs)

        with patch("agent_trace.changes_export._git_bytes", read), patch("agent_trace.outcomes._git_bytes", read):
            _, pulls, _ = self.changes()
        self.assertEqual([self.links(row) for row in pulls], [[("writer000001", "merged_lines")]])
        self.assertEqual(len(asked), 1)
        self.assertIn("--no-walk", asked[0])
        self.assertIn(inside, asked[0])
        self.assertFalse({old, late} & set(asked[0]))

    def test_a_link_stays_when_the_session_rewrites_its_lines_later(self):
        self.session("writer000001")
        self.commit("feat: total (#1)", SINCE + 2 * DAY, {"app.py": CODE})
        new = CODE.replace("amount", "price").replace("item", "thing")
        self.store.append_event("writer000001", TraceEvent(
            EventType.TOOL_CALL, SINCE + 3 * DAY, session_id="writer000001",
            data={"tool_name": "Write", "arguments": {"file_path": str(self.repo / "app.py"), "content": new}},
        ))
        self.commit("feat: again (#2)", SINCE + 4 * DAY, {"app.py": new})
        _, pulls, _ = self.changes()
        self.assertEqual([len(row["agent_sessions"]) for row in pulls], [1, 1])

    def test_a_session_keeps_its_link_after_a_rename(self):
        self.session("writer000001")
        self.commit("feat: total (#1)", SINCE + 2 * DAY, {"app.py": CODE})
        self.git("mv", "app.py", "sum.py")
        self.commit("chore: rename (#2)", SINCE + 3 * DAY)
        more = CODE + "\n\ndef mean(items):\n    size = len(items)\n    return total(items) / size\n"
        self.store.append_event("writer000001", TraceEvent(
            EventType.TOOL_CALL, SINCE + 4 * DAY, session_id="writer000001",
            data={"tool_name": "Write", "arguments": {"file_path": str(self.repo / "app.py"), "content": more}},
        ))
        self.commit("feat: mean (#3)", SINCE + 5 * DAY, {"sum.py": more})
        _, pulls, _ = self.changes()
        self.assertEqual([len(row["agent_sessions"]) for row in pulls], [1, 0, 1])

    def test_a_clone_without_notes_says_how_to_get_them(self):
        header, _, _ = self.changes()
        self.assertTrue(any(f"git fetch origin {NOTES_REF}:{NOTES_REF}" in limit for limit in header["limits"]))
        self.note(self.commit("feat: one (#1)", SINCE + DAY), "noted0000001")
        header, _, _ = self.changes()
        self.assertFalse(any("review notes" in limit for limit in header["limits"]))

    def test_sessions_of_another_repository_are_not_compared(self):
        other = self.root / "other"
        other.mkdir()
        self.git("init", "-q", cwd=other)
        meta = SessionMeta(session_id="foreign00001", attribution={"working_dir": str(other)})
        meta.started_at = SINCE
        self.store.create_session(meta)
        self.store.append_event("foreign00001", TraceEvent(EventType.TOOL_CALL, SINCE, data={
            "tool_name": "Write", "arguments": {"file_path": "app.py", "content": CODE}}))
        self.commit("feat: total (#1)", SINCE + DAY, {"app.py": CODE})
        header, pulls, _ = self.changes()
        self.assertEqual(pulls[0]["agent_sessions"], [])
        self.assertIn("The trace store holds no session that wrote to this repository.", header["limits"])

    def test_a_note_on_a_merged_commit(self):
        _, commits = self.merge(1, SINCE + DAY)
        self.note(commits[-1], "noted0000001")
        _, pulls, _ = self.changes()
        self.assertEqual(self.links(pulls[0]), [("noted0000001", "review_note")])
        self.assertEqual(pulls[0]["review"]["source"], "review_note")
        self.assertIsNone(pulls[0]["review"]["result"])
        self.assertEqual(pulls[0]["review"]["findings"]["validation"], "missing")

    def test_a_note_is_found_by_patch_id_after_a_squash(self):
        self.git("switch", "-q", "-c", "topic")
        head = self.commit("feat: work", SINCE, {"app.py": CODE})
        patch_id = subprocess.run(
            ["git", "patch-id", "--stable"], input=self.git("show", head).encode(), capture_output=True, check=True,
        ).stdout.split()[0].decode()
        self.git("switch", "-q", "main")
        self.commit("chore: between (#1)", SINCE + DAY)
        self.commit("feat: work (#2)", SINCE + 2 * DAY, {"app.py": CODE})
        self.note(head, "noted0000001", patch_id)
        _, pulls, _ = self.changes()
        self.assertEqual([self.links(row) for row in pulls], [[], [("noted0000001", "review_note")]])

    def test_a_change_record(self):
        _, commits = self.merge(1, SINCE + DAY)
        path = self.record("run-1/change-record.json", 1, commits[-1], independent="no", result="fail")
        header, pulls, _ = self.changes("--change-records", str(self.root / "records"))
        row = pulls[0]
        self.assertEqual(row["review"], {"source": "change_record", "result": "fail"})
        self.assertEqual(row["approval_independent"], "no")
        self.assertEqual(row["change_record"], {
            "path": "run-1/change-record.json", "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "intact": True, "covers_merged_head": True,
        })
        self.assertEqual(self.links(row), [("recorded1", "change_record")])
        self.assertEqual(row["tickets"], ["PAY-9"])
        self.assertFalse(any("change record" in limit for limit in header["limits"]))

    def test_the_record_of_the_merged_head_wins_then_the_latest_run(self):
        _, commits = self.merge(1, SINCE + DAY)
        self.record("run-30/r.json", 1, "b" * 40, result="fail")
        self.record("run-9/r.json", 1, commits[-1], result="fail")
        self.record("run-10/r.json", 1, commits[-1], result="pass")
        _, pulls, _ = self.changes("--change-records", str(self.root / "records"))
        self.assertEqual(pulls[0]["change_record"]["path"], "run-10/r.json")
        (self.root / "records/run-9/r.json").unlink()
        (self.root / "records/run-10/r.json").unlink()
        _, pulls, _ = self.changes("--change-records", str(self.root / "records"))
        row = pulls[0]
        self.assertEqual(row["change_record"]["path"], "run-30/r.json")
        self.assertIs(row["change_record"]["covers_merged_head"], False)
        # Its verdict is on other code than the code that was merged.
        self.assertEqual((row["review"], row["approval_independent"]), (None, None))
        self.assertEqual(self.links(row), [("recorded1", "change_record")])

    def test_a_note_gives_the_findings_when_the_record_is_of_an_earlier_head(self):
        _, commits = self.merge(1, SINCE + DAY)
        self.note(commits[-1], "noted0000001")
        self.record("r.json", 1, "b" * 40)
        _, pulls, _ = self.changes("--change-records", str(self.root / "records"))
        self.assertEqual((pulls[0]["review"]["source"], pulls[0]["review"]["result"]), ("review_note", None))

    def test_only_the_best_record_of_a_listed_pull_request_is_kept(self):
        self.merge(1, SINCE + DAY)
        for run in (2, 10, 9):
            self.record(f"run-{run}/r.json", 1)
        self.record("other.json", 2)
        edited = self.record("edited.json", 3)
        edited.write_text(edited.read_text().replace("pass", "fail"))
        rows = [_Row(1, SINCE, "commit"), _Row(None, SINCE, "commit")]
        records = _Records(str(self.root / "records"), "acme/app", rows)
        self.assertEqual({number: record.path for number, record in records._best.items()}, {"1": "run-10/r.json"})
        self.assertIsNone(records.find(rows[1]))
        # The counts cover every file.
        self.assertEqual((records.changed, records.unreadable, records.other_repository), (1, 0, 0))

    def test_a_record_over_4_mib_is_counted_and_not_used(self):
        self.merge(1, SINCE + DAY)
        cap = 4 * 1024 * 1024
        empty = self.record("r.json", 1, padding="").stat().st_size
        for size, used in ((cap, True), (cap + 1, False)):
            with self.subTest(size):
                path = self.record("r.json", 1, padding="x" * (size - empty))
                self.assertEqual(path.stat().st_size, size)
                header, pulls, _ = self.changes("--change-records", str(self.root / "records"))
                record = pulls[0]["change_record"]
                self.assertEqual(record and record["intact"], used or None)
                self.assertEqual(
                    any(limit.startswith("1 JSON file(s)") for limit in header["limits"]), not used,
                )

    def test_an_edited_record_is_named_but_not_believed(self):
        _, commits = self.merge(1, SINCE + DAY)
        path = self.record("r.json", 1, commits[-1], result="fail")
        path.write_text(path.read_text().replace('"result": "fail"', '"result": "pass"'))
        header, pulls, _ = self.changes("--change-records", str(self.root / "records"))
        row = pulls[0]
        self.assertIs(row["change_record"]["intact"], False)
        self.assertIsNone(row["change_record"]["covers_merged_head"])
        self.assertEqual((row["review"], row["approval_independent"], row["agent_sessions"]), (None, None, []))
        self.assertTrue(any("do not match their own digest" in limit for limit in header["limits"]))

    def test_files_that_are_no_record_of_this_repository(self):
        self.merge(1, SINCE + DAY)
        self.record("other.json", 1, repository="acme/other")
        (self.root / "records/bad.json").write_text("{")
        (self.root / "records/package.json").write_text("{}")
        (self.root / "records/large.json").write_text(" " * (4 * 1024 * 1024 + 1))
        target = self.record("run/record.txt", 1)
        try:
            (self.root / "records/link.json").symlink_to(target)
            os.mkfifo(self.root / "records/pipe.json")
        except (AttributeError, NotImplementedError, OSError):
            self.skipTest("no links or pipes here")
        header, pulls, _ = self.changes("--change-records", str(self.root / "records"))
        self.assertIsNone(pulls[0]["change_record"])
        self.assertEqual(
            [limit for limit in header["limits"] if re.match("[0-9]", limit)],
            ["4 JSON file(s) in the change records directory could not be read, or are links or over 4 MiB.",
             "1 change record(s) name another repository or no pull request."],
        )

    def test_approval_is_unknown_when_the_record_did_not_read_it(self):
        self.merge(1, SINCE + DAY)
        for approval in ({"recorded": False, "independent": "yes"}, {"independent": "yes"}, None):
            with self.subTest(approval):
                self.record("r.json", 1, approval=approval)
                _, pulls, _ = self.changes("--change-records", str(self.root / "records"))
                self.assertEqual(pulls[0]["review"]["result"], "pass")
                self.assertIsNone(pulls[0]["approval_independent"])

    def test_tickets_come_from_subjects_and_sessions(self):
        (self.repo / ".agent-strace.yaml").write_text("tickets:\n  patterns:\n    - 'PAY-\\d+'\n")
        self.session("writer000001", tickets=[{"id": "pay-12", "source": "env"}, {"id": "OPS-1", "source": "env"}])
        self.commit("feat: PAY-12 total (#1)", SINCE + 2 * DAY, {"app.py": CODE})
        self.commit("feat: PAY-120 and PAY-3 (#2)", SINCE + 3 * DAY)
        self.commit(f"feat: PAY-{'1' * 120} is no usable ID (#3)", SINCE + 4 * DAY)
        _, pulls, _ = self.changes()
        self.assertEqual([row["tickets"] for row in pulls], [["PAY-12", "OPS-1"], ["PAY-120", "PAY-3"], []])


class TestOutput(ChangesCase):
    def test_the_digest_is_of_the_rows_as_written(self):
        self.commit("feat: one (#1)", SINCE + DAY)
        self.commit("direct", SINCE + 2 * DAY)
        for form in ("changes", "changes-csv"):
            with self.subTest(form):
                path = self.root / "out"
                code, out, err = self.export("--output", str(path), form=form)
                self.assertEqual((code, out), (0, ""))
                self.assertIn("1 pull request(s) and 1 direct change(s) from 2026-10-01T00:00:00Z", err)
                lines = path.read_bytes().splitlines(keepends=True)
                lead = [line for line in lines if line.startswith((b'"# ', b'{"record": "header"'))]
                digest = hashlib.sha256(b"".join(lines[len(lead):])).hexdigest()
                self.assertIn(digest.encode(), b"".join(lead))
                self.assertEqual(self.export(form=form)[1].encode(), path.read_bytes())

    def test_csv_has_the_same_rows(self):
        _, commits = self.merge(1, SINCE + DAY, author="=cmd()")
        self.note(commits[-1], "noted0000001")
        self.commit("direct", SINCE + 2 * DAY)
        code, out, err = self.export("--sample", "1", "--seed", "x", form="changes-csv")
        self.assertEqual(code, 0, err)
        rows = list(csv.reader(io.StringIO(out, newline="")))
        lead = [row for row in rows if row[0].startswith("# ")]
        self.assertIn(["# branch", "main"], lead)
        self.assertIn(["# sample.seed", "x"], lead)
        names, pull, direct = rows[len(lead):]
        pull, direct = dict(zip(names, pull)), dict(zip(names, direct))
        self.assertEqual(
            {name: pull[name] for name in ("record", "number", "authors", "agent_sessions", "session_links", "sampled")},
            {"record": "change", "number": "1", "authors": "'=cmd()", "agent_sessions": "noted0000001",
             "session_links": "review_note", "sampled": "true"},
        )
        self.assertIn("validation=missing", pull["review_findings"])
        self.assertEqual((direct["record"], direct["number"], direct["sampled"]), ("direct_change", "", "false"))

    def test_csv_quotes_every_field(self):
        self.commit("feat: one (#1)", SINCE + DAY, author='A "B", C')
        out = self.export(form="changes-csv")[1]
        self.assertIn('"A ""B"", C"', out)
        for line in out.split("\r\n")[:-1]:
            self.assertRegex(line, r'^"(?:[^"]|"")*"(?:,"(?:[^"]|"")*")*$')
        for text in ("=1", "+1", "-1", "@x", "\tx", "\rx"):
            self.assertTrue(_cell(text).startswith("'"), text)

    def test_the_sample_repeats_and_is_spread_over_the_period(self):
        for number in range(1, 13):
            self.commit(f"feat: x (#{number})", SINCE + number * DAY)
        self.commit("direct", SINCE + 20 * DAY)
        header, pulls, others = self.changes("--sample", "4", "--seed", "2026-Q4")
        drawn = [row["number"] for row in pulls if row["sampled"]]
        self.assertEqual([(number - 1) // 3 for number in drawn], [0, 1, 2, 3])
        self.assertEqual(
            {key: header["sample"][key] for key in ("requested", "size", "population", "seed")},
            {"requested": 4, "size": 4, "population": 12, "seed": "2026-Q4"},
        )
        self.assertIs(others[0]["sampled"], False)
        again = self.changes("--sample", "4", "--seed", "2026-Q4")
        self.assertEqual(again, (header, pulls, others))
        # Fixed numbers, so a Python version that draws others fails here.
        self.assertEqual(drawn, [3, 5, 9, 10])

    def test_a_seed_is_made_up_and_written_down(self):
        self.commit("feat: x (#1)", SINCE + DAY)
        header, pulls, _ = self.changes("--sample", "5")
        self.assertRegex(header["sample"]["seed"], r"^[0-9a-f]{16}$")
        self.assertEqual((header["sample"]["requested"], header["sample"]["size"]), (5, 1))
        self.assertNotIn("sampled", self.changes()[1][0])

    def test_group_sizes_differ_by_one_at_most(self):
        for count in range(0, 20):
            for size in range(1, 22):
                self.assertEqual(len(draw_sample(range(count), size, "s")), min(count, size))

    def test_a_period_that_has_not_ended_says_so(self):
        header, _, _ = self.changes(period=("--since", "2026-10-01", "--until", "2027-12-31"))
        self.assertIn("The period had not ended when this was written.", header["limits"])
        header, _, _ = self.changes(period=("--since", "2026-10-01"))
        self.assertEqual(header["until"], utc(NOW))


class TestRefusals(ChangesCase):
    def test_flags(self):
        for flags, reason in (
            (("--all",), "--all is not used with --format changes"),
            (("--scores",), "--scores is not used with --format changes"),
            (("--metrics",), "--metrics is not used with --format changes"),
            (("--backend", "otlp"), "--backend is not used with --format changes"),
            (("--backend", "langfuse", "--all"), "--backend is not used with --format changes"),
            (("abc",), "a session ID is not used"),
            (("--dry-run",), "--dry-run is not used with"),
            (("--anonymize",), "--anonymize is not used with"),
            (("--sample", "0"), "invalid --sample value"),
            (("--seed", "x"), "--seed needs --sample N"),
            (("--sample", "1", "--seed", ""), "invalid --seed value"),
            (("--sample", "1", "--seed", "a\nb"), "invalid --seed value"),
            (("--change-records", str(self.root / "none")), "--change-records is not a directory"),
            (("--output", str(self.root / "none" / "x")), "cannot write"),
        ):
            for form in ("changes", "changes-csv"):
                with self.subTest(flags, form=form):
                    self.refused(reason.replace("--format changes", f"--format {form}"), *flags, form=form)

    def test_dry_run_and_anonymize_lines(self):
        # main told --dry-run to add --anonymize, which these formats refuse.
        for form in ("changes", "changes-csv"):
            with self.subTest(form=form):
                self.assertEqual(self.export("--dry-run", form=form), (
                    1, "", f"--dry-run is not used with --format {form}, which does not take "
                    "--anonymize; drop it\n",
                ))
                for flags in (("--anonymize",), ("--anonymize", "--dry-run")):
                    self.assertEqual(self.export(*flags, form=form), (
                        1, "", f"--anonymize is not used with --format {form}; "
                        "use --format json, ocsf or atif\n",
                    ))

    def test_a_metrics_export_is_refused_before_anything_is_sent(self):
        self.session("writer000001", when=NOW - DAY)
        with patch("agent_trace.cli.cmd_export_scores") as send:
            for flags in (("--scores",), ("--metrics",), ("--backend", "otlp", "--otlp-endpoint", "http://127.0.0.1:9")):
                with self.subTest(flags):
                    self.refused(f"{flags[0]} is not used with", *flags, period=("--since", "7d"))
        send.assert_not_called()

    def test_periods(self):
        for period, reason in (
            ((), "--format changes needs --since"),
            (("--until", "2026-12-31"), "--format changes needs --since"),
            (("--since", "soon"), "invalid --since value: with --format changes"),
            (("--since", "2026-10-01", "--until", ""), "invalid --until value"),
            (("--since", "2026-10-02", "--until", "2026-10-01"), "--since is after --until"),
            (("--since", "90d", "--until", "1e300"), "invalid --until value"),
            (("--since", "9999999999"), "invalid --since value"),
            (("--since", "\uff17d"), "invalid --since value"),
            (("--since", ""), "invalid --since value"),
            (("--since=-5d",), "invalid --since value"),
            (("--since", "2030-01-01"), "--since is in the future"),
        ):
            with self.subTest(period):
                self.refused(reason, period=period)

    def test_durations_and_zones(self):
        for since, start in (
            ("7", NOW - 7 * DAY), ("7d", NOW - 7 * DAY), ("12H", NOW - DAY // 2),
            ("2026-10-01T02:00:00+02:00", SINCE), ("2026-10-01T00:00:00Z", SINCE), ("2026-10-01T00:00", SINCE),
        ):
            with self.subTest(since):
                self.assertEqual(self.changes(period=("--since", since))[0]["since"], utc(start))

    def test_flags_of_this_format_need_it(self):
        for flag in (("--sample", "1"), ("--seed", "x"), ("--change-records", ".")):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = _run_handler(build_parser().parse_args(["export", *flag]), cmd_export)
            self.assertEqual((code, err.getvalue()), (1, f"{flag[0]} is used only with --format changes or changes-csv\n"))

    def test_outside_a_repository(self):
        os.chdir(self.root)
        self.refused("the current directory is not in a git working tree")

    def test_no_default_branch(self):
        self.git("branch", "-m", "main", "trunk")
        self.refused("no default branch")

    def test_a_store_that_cannot_be_read(self):
        self.session("writer000001")
        (self.traces / "writer000001" / "meta.json").write_text("{")
        self.refused("the trace store could not be read")


if __name__ == "__main__":
    unittest.main()
