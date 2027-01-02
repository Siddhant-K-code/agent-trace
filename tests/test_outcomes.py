import http.client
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

from agent_trace import outcomes
from agent_trace.cli import build_parser
from agent_trace.cognitive_debt import (
    CognitiveDebtInputError,
    build_cognitive_debt_report,
    cmd_cognitive_debt,
    format_cognitive_debt_json,
    format_cognitive_debt_text,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.outcomes import _Hunk, _move, _parse_hunks
from agent_trace.store import TraceStore

DAY = 86400
NOW = int(time.time())
# Sessions run 40 days ago, so 14 days have passed for all but the late commits.
START = NOW - 40 * DAY

LINES = [
    "def total(items):",
    "    amount = 0",
    "    for item in items:",
    "        amount += item.price",
    "    return amount",
]


def _text(lines):
    return "".join(f"{line}\n" for line in lines)


class OutcomesCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = TraceStore(self.root / "traces")
        self.git("init", "-q", "-b", "main")
        self.commit("chore: start", START - DAY, {"README.md": "hello\n"})

    def git(self, *args, when=None, cwd=None):
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "dev@example.com",
            "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": "dev@example.com",
        }
        if when is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{int(when)} +0000"
        return subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args],
            check=True, capture_output=True, text=True, env=env,
        ).stdout.strip()

    def commit(self, message, when, files):
        """Commit *files*: a path to its text, or to None to delete it."""
        for name, text in files.items():
            path = self.repo / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))
        self.git("add", "-A")
        # From a file: Linux takes no argument over 128 KB, and one test has a longer message.
        message_file = self.root / "message.txt"
        message_file.write_bytes(message.encode("utf-8"))
        self.git("commit", "-q", "-F", str(message_file), when=when)
        return self.git("rev-parse", "HEAD")

    def session(self, *writes, start=START, cwd=None):
        """Record a session. A write is (path, arguments) with an optional delay."""
        cwd = str(cwd or self.repo)
        meta = SessionMeta(agent_name="codex", attribution={"working_dir": cwd})
        meta.started_at = start
        self.store.create_session(meta)
        for index, (path, arguments, *delay) in enumerate(writes):
            self.store.append_event(meta.session_id, TraceEvent(
                event_type=EventType.TOOL_CALL,
                timestamp=start + (delay[0] if delay else index + 1),
                data={
                    "tool_name": "Edit" if "new_string" in arguments else "Write",
                    "arguments": {"file_path": os.path.join(cwd, path), **arguments},
                },
            ))
        return meta.session_id

    def write(self, lines=LINES, path="app.py", **kwargs):
        return self.session((path, {"content": _text(lines)}), **kwargs)

    def report(self, days=14, **kwargs):
        return build_cognitive_debt_report(
            self.store, NOW - 300 * DAY, NOW + 60, outcome_days=days, **kwargs
        )

    def outcome(self, session_id=None, **kwargs):
        found = self.report(**kwargs).outcomes.sessions
        if session_id is None:
            self.assertEqual(len(found), 1)
            return found[0]
        return next(item for item in found if item.session_id == session_id)

    def assertOutcome(self, found, outcome, merged, rewritten=0, fixed=0):
        self.assertEqual(
            (found.outcome, found.merged_lines, found.rewritten_lines, found.fixed_lines),
            (outcome, merged, rewritten, fixed),
        )

    def changed(self, index, text):
        lines = list(LINES)
        lines[index] = text
        return _text(lines)


class TestOutcomeKinds(OutcomesCase):
    def test_untouched_when_later_commits_leave_the_lines(self):
        self.write()
        landed = self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        self.commit("feat: more", START + DAY, {
            "app.py": "import os\n\n" + _text(LINES) + "\nprint(os.name)\n",
        })
        found = self.outcome()
        self.assertOutcome(found, "untouched", 5)
        self.assertEqual(found.changes, [])
        self.assertEqual(found.branch, "main")
        self.assertEqual(found.merges, [{
            "commit": landed, "pull_request": 7, "merged_at": START + 60, "lines": 5, "link": "run",
        }])

    def test_fix_wording_makes_a_change_a_fix(self):
        self.write()
        landed = self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        # The lines moved down before the fix.
        self.commit("feat: header", START + DAY, {"app.py": "import os\n" + _text(LINES)})
        fix = self.commit("fix: count quantity (#9)", START + 60 + 2 * DAY, {
            "app.py": "import os\n" + self.changed(3, "        amount += item.price * item.count"),
        })
        found = self.outcome()
        self.assertOutcome(found, "fixed", 5, 1, 1)
        self.assertEqual(found.changes, [{
            "kind": "fixed", "commit": fix, "pull_request": 9, "changed_commit": landed,
            "days_after_merge": 2.0, "lines": 1, "by_session": False,
        }])

    def test_naming_the_pull_request_makes_a_change_a_fix(self):
        for number, message in enumerate((
            "Count the quantity\n\nFollow-up to #7.",
            "Count the quantity\n\nSee https://github.com/o/r/pull/7",
        )):
            if not number:
                self.git("remote", "add", "origin", "https://github.com/o/r.git")
            with self.subTest(message=message):
                path = f"app{number}.py"
                session_id = self.write(path=path, start=START + number * 100)
                self.commit("feat: total (#7)", START + number * 100 + 60, {path: _text(LINES)})
                self.commit(message, START + DAY, {path: self.changed(3, "        amount += 1")})
                self.assertOutcome(self.outcome(session_id), "fixed", 5, 1, 1)

    def test_other_changes_are_rewrites(self):
        self.write()
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        # "prefix", "#77" and another repository's "#7" are not fixes of #7.
        self.commit(
            "refactor: rename the prefix (#8)\n\nLike #77, other/repo#7 and https://github.com/other/repo/pull/7.",
            START + DAY, {"app.py": self.changed(1, "    amount = Decimal(0)")},
        )
        self.assertOutcome(self.outcome(), "rewritten", 5, 1)

    def test_fix_wording_in_the_body_does_not_count(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("feat: decimals\n\nFixes #3", START + DAY, {
            "app.py": self.changed(1, "    amount = Decimal(0)"),
        })
        self.assertOutcome(self.outcome(), "rewritten", 5, 1)

    def test_each_fix_word_counts(self):
        for number, (subject, expected) in enumerate((
            ("bug: wrong start", "fixed"),
            ("Correct two bugs in total", "fixed"),
            ("Repair a regression in total", "fixed"),
            ("hotfix for total", "fixed"),
            ("bugfix for total", "fixed"),
            ("feat: add a bug report template", "rewritten"),
            ("test: add regression test for totals", "rewritten"),
            ("test: more regression-tests", "rewritten"),
        )):
            with self.subTest(subject=subject):
                path = f"app{number}.py"
                session_id = self.write(path=path, start=START + number * 100)
                self.commit("feat: total", START + number * 100 + 60, {path: _text(LINES)})
                self.commit(subject, START + DAY + number, {path: self.changed(1, "    amount = 1")})
                self.assertEqual(self.outcome(session_id).outcome, expected)

    def test_a_fix_that_only_adds_lines_is_not_a_fix_of_these(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: log", START + DAY, {"app.py": _text(LINES) + "print('done')\n"})
        self.assertOutcome(self.outcome(), "untouched", 5)

    def test_changes_of_spaces_only_leave_a_line_as_written(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: format", START + DAY, {
            "app.py": _text(line.replace("    ", "\t") for line in LINES),
        })
        self.commit("fix: last", START + 2 * DAY, {
            "app.py": _text([line.replace("    ", "\t") for line in LINES[:4]] + ["\treturn 1"]),
        })
        self.assertOutcome(self.outcome(), "fixed", 5, 1, 1)

    def test_a_deleted_file_is_rewritten(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("drop totals", START + DAY, {"app.py": None})
        self.assertOutcome(self.outcome(), "rewritten", 5, 5)

    def test_lines_are_followed_through_a_rename(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("move", START + DAY, {"app.py": None, "lib/sum.py": _text(LINES)})
        self.commit("fix: zero", START + 2 * DAY, {"lib/sum.py": self.changed(1, "    amount = 1")})
        self.assertOutcome(self.outcome(), "fixed", 5, 1, 1)

    def test_a_change_after_the_days_does_not_count(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: zero", START + 20 * DAY, {"app.py": self.changed(1, "    amount = 1")})
        self.assertOutcome(self.outcome(), "untouched", 5)
        self.assertOutcome(self.outcome(days=30), "fixed", 5, 1, 1)

    def test_the_last_moment_of_the_days_counts(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: zero", START + 60 + 14 * DAY, {"app.py": self.changed(1, "    amount = 1")})
        self.assertOutcome(self.outcome(), "fixed", 5, 1, 1)

    def test_too_recent_is_never_untouched(self):
        start = NOW - 3 * DAY
        self.write(start=start)
        self.commit("feat: total", start + 60, {"app.py": _text(LINES)})
        self.assertOutcome(self.outcome(), "too_recent", 5)
        self.assertOutcome(self.outcome(days=2), "untouched", 5)
        self.commit("fix: zero", start + DAY, {"app.py": self.changed(1, "    amount = 1")})
        report = self.report().outcomes
        self.assertOutcome(report.sessions[0], "too_recent", 5, 1, 1)
        self.assertEqual(report.judged, [])
        self.assertEqual(report.lines["merged_lines"], 0)


class TestWhoseChange(OutcomesCase):
    """Changes of a session's lines are its own only when it recorded them."""

    def test_a_fix_that_adds_a_leftover_line_is_still_a_fix(self):
        self.write()
        # One line did not make it into the pull request.
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES[:4])})
        self.commit("fix: wrong total (#9)", START + DAY, {
            "app.py": _text([LINES[0], "    amount = 1", LINES[2], "        amount += 2", LINES[4]]),
        })
        self.assertOutcome(self.outcome(), "fixed", 4, 2, 2)

    def test_a_fix_in_the_same_commit_as_new_work_of_the_session(self):
        more = ["", "def count(items):", "    return len(items)", "", "print(count([]))"]
        self.session(
            ("app.py", {"content": _text(LINES)}, 1),
            ("app.py", {"old_string": LINES[4], "new_string": "\n".join([LINES[4], *more])}, DAY),
        )
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: start at one, add count", START + DAY + 60, {
            "app.py": self.changed(1, "    amount = 1") + _text(more),
        })
        self.assertOutcome(self.outcome(), "fixed", 10, 1, 1)

    def test_lines_the_session_deleted_itself_do_not_count(self):
        self.session(
            ("app.py", {"content": _text([*LINES, "print(1)", "print(2)"])}, 1),
            ("app.py", {"old_string": "print(1)\nprint(2)\n", "new_string": ""}, DAY),
        )
        self.commit("feat: total", START + 60, {"app.py": _text([*LINES, "print(1)", "print(2)"])})
        self.commit("fix: drop prints", START + DAY + 60, {"app.py": _text(LINES)})
        found = self.outcome()
        self.assertOutcome(found, "untouched", 5)
        self.assertEqual(
            [(change["kind"], change["lines"], change["by_session"]) for change in found.changes],
            [("fixed", 2, True)],
        )

    def test_a_session_that_fixes_its_own_merged_line(self):
        self.session(
            ("app.py", {"content": _text(LINES)}, 1),
            ("app.py", {"old_string": LINES[1], "new_string": "    amount = 1"}, DAY),
        )
        landed = self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        fix = self.commit("fix: start at one (#9)", START + DAY + 60, {
            "app.py": self.changed(1, "    amount = 1"),
        })
        found = self.outcome()
        self.assertOutcome(found, "untouched", 5)
        self.assertEqual(found.changes, [{
            "kind": "fixed", "commit": fix, "pull_request": 9, "changed_commit": landed,
            "days_after_merge": 1.0, "lines": 1, "by_session": True,
        }])

    def test_a_fix_of_its_own_line_next_to_a_line_someone_else_adds(self):
        self.session(
            ("app.py", {"content": _text(LINES)}, 1),
            ("app.py", {"old_string": LINES[1], "new_string": "    amount = 1"}, DAY),
        )
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        # Someone else adds the line below in the same commit, so git gives both one hunk.
        self.commit("fix: start at one (#9)", START + DAY + 60, {
            "app.py": _text([LINES[0], "    amount = 1", "    log.debug('start')", *LINES[2:]]),
        })
        found = self.outcome()
        self.assertOutcome(found, "untouched", 5)
        self.assertEqual([(change["lines"], change["by_session"]) for change in found.changes], [(1, True)])

    def test_a_blank_line_in_the_sessions_own_change(self):
        self.session(
            ("app.py", {"content": _text(LINES)}, 1),
            ("app.py", {"old_string": LINES[1], "new_string": "    amount = 1\n"}, DAY),
        )
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: start at one (#9)", START + DAY + 60, {
            "app.py": _text([LINES[0], "    amount = 1", "", *LINES[2:]]),
        })
        self.assertEqual(
            [(change["lines"], change["by_session"]) for change in self.outcome().changes], [(1, True)],
        )

    def test_someone_elses_fix_that_puts_in_a_line_the_session_has_elsewhere(self):
        self.session(
            ("app.py", {"content": _text(LINES)}, 1),
            # On a branch that never merges.
            ("app.py", {"old_string": LINES[1], "new_string": "    amount = 2"}, DAY),
        )
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: return early (#9)", START + 2 * DAY, {"app.py": self.changed(1, LINES[4])})
        found = self.outcome()
        self.assertOutcome(found, "fixed", 5, 1, 1)
        self.assertEqual([(change["lines"], change["by_session"]) for change in found.changes], [(1, False)])

    def test_the_session_and_someone_else_change_lines_in_one_commit(self):
        self.session(
            ("app.py", {"content": _text(LINES)}, 1),
            ("app.py", {"old_string": LINES[1], "new_string": "    amount = 1"}, DAY),
        )
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: total", START + DAY + 60, {
            "app.py": _text([LINES[0], "    amount = 1", *LINES[2:4], "    return round(amount)"]),
        })
        found = self.outcome()
        self.assertOutcome(found, "fixed", 5, 1, 1)
        self.assertEqual(
            [(change["lines"], change["by_session"]) for change in found.changes], [(1, False), (1, True)],
        )

    def test_someone_elses_fix_of_a_line_the_session_edited_again(self):
        self.session(
            ("app.py", {"content": _text(LINES)}, 1),
            # A day after the merge the session tries another start, on a branch that never merges.
            ("app.py", {"old_string": LINES[1], "new_string": "    amount = 2"}, DAY),
        )
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: start at one (#9)", START + 2 * DAY, {"app.py": self.changed(1, "    amount = 1")})
        found = self.outcome()
        self.assertOutcome(found, "fixed", 5, 1, 1)
        self.assertEqual([(change["lines"], change["by_session"]) for change in found.changes], [(1, False)])

    def test_a_session_that_reverts_its_own_work(self):
        self.session(
            ("app.py", {"content": _text([*LINES, "print(1)"])}, 1),
            ("app.py", {"old_string": "print(1)\n", "new_string": ""}, DAY),
        )
        landed = self.commit("feat: total", START + 60, {"app.py": _text([*LINES, "print(1)"])})
        self.commit(f"Take the print out\n\nThis reverts commit {landed}.", START + DAY + 60, {
            "app.py": _text(LINES),
        })
        found = self.outcome()
        self.assertOutcome(found, "reverted", 5)
        self.assertEqual([(change["lines"], change["by_session"]) for change in found.changes], [(1, True)])


class TestReverts(OutcomesCase):
    def assertReverted(self, message, *, landed="feat: total (#7)", expected="reverted", when=DAY):
        self.write()
        self.landed = self.commit(landed, START + 60, {"app.py": _text(LINES)})
        self.commit(message.format(sha=self.landed), START + when, {"app.py": None})
        self.assertEqual(self.outcome().outcome, expected)

    def test_git_revert(self):
        self.assertReverted('Revert "feat: total"\n\nThis reverts commit {sha}.', landed="feat: total")

    def test_an_abbreviated_hash(self):
        self.write()
        landed = self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit(f"Take totals out\n\nThis reverts commit {landed[:7]}.", START + DAY, {"app.py": None})
        self.assertEqual(self.outcome().outcome, "reverted")

    def test_squashed_revert_of_a_pull_request(self):
        self.assertReverted('Revert "feat: total (#7)" (#8)')

    def test_reverts_line_of_a_pull_request(self):
        self.assertReverted("Take totals out (#8)\n\nReverts o/r#7")

    def test_gitlab_merge_request(self):
        self.assertReverted(
            "Take totals out\n\nThis reverts merge request !12",
            landed="Total\n\nSee merge request group/app!12",
        )

    def test_a_revert_counts_after_the_days_too(self):
        self.assertReverted("Take totals out\n\nThis reverts commit {sha}.", when=20 * DAY)
        found = self.outcome()
        self.assertOutcome(found, "reverted", 5)
        self.assertEqual(found.changes[0]["lines"], 5)

    def test_a_revert_of_another_commit_is_not_one_of_the_session(self):
        # The quoted title's "fix" is not this commit's own wording either.
        self.assertReverted(
            'Revert "fix: other (#6)" (#8)\n\nThis reverts commit ' + "a" * 40 + ".",
            expected="rewritten",
        )

    def test_a_revert_of_another_commit_in_the_same_merge(self):
        self.write()
        self.git("checkout", "-q", "-b", "work")
        self.commit("total", START + 60, {"app.py": _text(LINES)})
        other = self.commit("print", START + 120, {"app.py": _text([*LINES, "print(1)"])})
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "work", "-m", "Merge branch 'work'", when=START + 180)
        self.commit(f"Take the print out\n\nThis reverts commit {other}.", START + DAY, {
            "app.py": _text(LINES),
        })
        self.assertOutcome(self.outcome(), "untouched", 5)

    def test_bringing_the_work_back_is_no_second_revert(self):
        self.write()
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        self.commit('Revert "feat: total (#7)" (#8)', START + DAY, {"app.py": None})
        self.commit('Revert "Revert "feat: total (#7)" (#8)" (#9)', START + 2 * DAY, {"app.py": _text(LINES)})
        found = self.outcome()
        self.assertOutcome(found, "reverted", 5, 5)
        self.assertEqual([change["pull_request"] for change in found.changes], [8])

    def test_revert_branch_and_commit_inside_a_merge(self):
        for number, (branch, message) in enumerate((
            ("o/revert-7-total", "Take totals out"),
            ("o/undo", "Take totals out\n\nThis reverts commit {inner}."),
        )):
            with self.subTest(branch=branch):
                path = f"app{number}.py"
                at = START + number * 5 * DAY
                session_id = self.write(path=path, start=at)
                self.git("checkout", "-q", "-b", f"work{number}")
                inner = self.commit("total", at + 60, {path: _text(LINES)})
                self.git("checkout", "-q", "main")
                self.git("merge", "-q", "--no-ff", f"work{number}", when=at + 120, *(
                    "-m", "Merge pull request #7 from o/work\n\nAdd totals"))
                self.git("checkout", "-q", "-b", f"back{number}")
                self.commit(message.format(inner=inner), at + DAY, {path: None})
                self.git("checkout", "-q", "main")
                self.git("merge", "-q", "--no-ff", f"back{number}", when=at + DAY + 60, *(
                    "-m", f"Merge pull request #8 from {branch}\n\nTake totals out"))
                found = self.outcome(session_id)
                self.assertOutcome(found, "reverted", 5, 5)
                self.assertEqual(found.merges[0]["pull_request"], 7)


class TestLinking(OutcomesCase):
    def test_work_on_an_unmerged_branch_is_not_merged(self):
        self.write()
        self.git("checkout", "-q", "-b", "work")
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        found = self.outcome()
        self.assertOutcome(found, "not_merged", 0)
        self.assertEqual(found.branch, "main")

    def test_a_squash_with_other_changes_links_the_session(self):
        self.write()
        self.commit("feat: shop (#7)", START + 5 * DAY, {
            "app.py": "import shop\n\n" + self.changed(4, "    return round(amount)") + "\nshop.run()\n",
        })
        self.assertOutcome(self.outcome(), "untouched", 4)

    def test_changes_inside_a_merged_branch_are_before_the_merge(self):
        self.write()
        self.git("checkout", "-q", "-b", "work")
        self.commit("total", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: zero", START + 120, {"app.py": self.changed(1, "    amount = 1")})
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "work", "-m", "Merge branch 'work'", when=START + DAY)
        self.assertOutcome(self.outcome(), "untouched", 4)

    def test_a_merge_takes_its_wording_from_commits_that_changed_the_file(self):
        for other, expected in (("app.py", "fixed"), ("other.py", "rewritten")):
            with self.subTest(other=other):
                self.setUp()
                self.write()
                self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
                self.git("checkout", "-q", "-b", "work")
                text = self.changed(1, "    amount = 1")
                self.commit("start at one", START + 100, {"app.py": text})
                self.commit("fix: more", START + 200, {
                    other: text + "print(2)\n",
                })
                self.git("checkout", "-q", "main")
                self.git("merge", "-q", "--no-ff", "work", "-m", "Merge branch 'work'", when=START + DAY)
                self.assertEqual(self.outcome().outcome, expected)

    def merge(self, message):
        self.write()
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        self.git("checkout", "-q", "-b", "x")
        self.commit("Improve total", START + DAY, {"app.py": self.changed(1, "    amount = 1")})
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "x", "-m", message, when=START + DAY + 60)
        return self.outcome().outcome

    def test_a_branch_name_is_not_fix_wording(self):
        self.assertEqual(self.merge("Merge pull request #9 from o/bugfix-total\n\nImprove total"), "rewritten")

    def test_the_title_below_a_merge_subject_is_wording(self):
        self.assertEqual(self.merge("Merge pull request #9 from o/x\n\nFix the total"), "fixed")

    def test_a_merge_subject_someone_wrote_is_wording(self):
        self.assertEqual(self.merge("fix: start at one"), "fixed")

    def test_merge_subjects_that_git_and_the_forges_write(self):
        for message, expected in (
            ("Merge branch 'bugfix/zero' into 'main'\n\nImprove total", "rewritten"),
            ("Merge branches 'bugfix/zero' and 'x'\n\nImprove total", "rewritten"),
            ("Merge remote-tracking branch 'origin/bugfix/zero'\n\nImprove total", "rewritten"),
            ("Merge tag 'fix-zero'\n\nImprove total", "rewritten"),
            ("Merge pull request #12 in PROJ/app from bugfix/zero to main\n\nImprove total", "rewritten"),
            ("Merged in bugfix/zero (pull request #12)\n\nImprove total", "rewritten"),
            ("Merge fix for the zero case", "fixed"),
        ):
            with self.subTest(message=message):
                self.setUp()
                self.assertEqual(self.merge(message), expected)

    def test_more_merge_subjects(self):
        for message, expected in (
            ("Merge pull request 'Improve total' (#12) from bugfix/zero into main", "rewritten"),
            ("Merge pull request 'Fix the zero case' (#12) from x into main", "fixed"),
            ("Merge tags 'hotfix-1' and 'hotfix-2'", "rewritten"),
            ("Merge commit 'origin/hotfix~1'", "rewritten"),
            ("Merge tag handling fix", "fixed"),
            ("Merged in the zero fix", "fixed"),
        ):
            with self.subTest(message=message):
                self.setUp()
                self.assertEqual(self.merge(message), expected)

    def test_the_subject_bitbucket_gives_a_squash(self):
        for message, expected in (
            ("Merged in bugfix/zero (pull request #12)\n\nImprove total", "rewritten"),
            ("Merged in x (pull request #12)\n\nFix the zero case", "fixed"),
            ("Merged in the zero fix", "fixed"),
        ):
            with self.subTest(message=message):
                self.setUp()
                self.write()
                self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
                # One parent: Bitbucket writes the same subject for a squash as for a merge.
                self.commit(message, START + DAY, {"app.py": self.changed(1, "    amount = 1")})
                self.assertEqual(self.outcome().outcome, expected)

    def inner_merge(self, message):
        """Return the outcome when a merge inside the pull request changes the file."""
        self.write()
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        self.git("checkout", "-q", "-b", "x")
        self.commit("Add notes", START + 100, {"notes.md": "x\n"})
        self.git("checkout", "-q", "main")
        self.commit("Add a guide", START + 200, {"guide.md": "x\n"})
        self.git("checkout", "-q", "x")
        # The merge itself changes the file, as one that resolves a conflict does.
        self.git("merge", "-q", "--no-ff", "--no-commit", "main")
        self.commit(message, START + 300, {"app.py": self.changed(1, "    amount = 1")})
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "x", "-m", "Merge pull request #9 from o/x", when=START + DAY)
        return self.outcome().outcome

    def test_a_branch_name_in_a_merge_inside_the_pull_request(self):
        for message, expected in (
            ("Merge branch 'main' into bugfix/zero", "rewritten"),
            ("Merge pull request 'Improve total' (#8) from bugfix/zero into x", "rewritten"),
            ("Merge main, fix the total", "fixed"),
        ):
            with self.subTest(message=message):
                self.setUp()
                self.assertEqual(self.inner_merge(message), expected)

    def test_the_title_below_a_merge_inside_the_pull_request(self):
        for message, expected in (
            ("Merge pull request #8 from o/x\n\nFix the zero case", "fixed"),
            ("Merge branch 'x' into 'develop'\n\nFix the zero case\n\nSee merge request g/p!8", "fixed"),
            ("Merge pull request #8 from o/bugfix-zero\n\nImprove total", "rewritten"),
        ):
            with self.subTest(message=message):
                self.setUp()
                self.assertEqual(self.inner_merge(message), expected)

    def test_a_long_subject_inside_the_pull_request_takes_linear_time(self):
        self.write()
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        self.git("checkout", "-q", "-b", "x")
        # Messages are untrusted, and a search for Gitea's subject at every place in this one is quadratic.
        self.commit("Merge pull request 'a' (#1) from " * 16000, START + 100, {
            "app.py": self.changed(1, "    amount = 1"),
        })
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "x", "-m", "Merge pull request #9 from o/x", when=START + DAY)
        started = time.perf_counter()
        self.assertEqual(self.outcome().outcome, "rewritten")
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_a_rebase_merge_in_two_commits(self):
        self.write()
        self.commit("total part 1", START + 60, {"app.py": _text(LINES[:3])})
        self.commit("total part 2", START + 61, {"app.py": _text(LINES)})
        self.commit("fix: return the amount", START + DAY, {"app.py": self.changed(4, "    return amount or 0")})
        self.assertOutcome(self.outcome(), "fixed", 5, 1, 1)

    def test_a_bom_on_one_side(self):
        for written, committed in ((chr(0xFEFF), ""), ("", chr(0xFEFF))):
            with self.subTest(written=bool(written)):
                self.setUp()
                self.session(("app.py", {"content": written + _text(LINES)}))
                self.commit("feat: total (#7)", START + 60, {"app.py": committed + _text(LINES)})
                self.assertOutcome(self.outcome(), "untouched", 5)

    def test_a_bom_that_was_there_before(self):
        self.commit("feat: total", START - 60, {"app.py": chr(0xFEFF) + _text(LINES)})
        text = self.changed(1, "    amount = 1")
        self.session(("app.py", {"content": text}))
        self.commit("start at one", START + 60, {"app.py": text})
        self.assertOutcome(self.outcome(), "untouched", 1)

    def test_the_half_and_three_in_a_row_rules_at_their_edges(self):
        written = [f"value_{n} = compute({n})" for n in range(8)]
        other = [f"other_{n} = 0" for n in range(8)]

        def apart(rows):
            return [row for pair in zip(rows, other) for row in pair]

        for rows, linked, link in (
            (written[:3] + other, 3, "run"),  # three in a row, under half
            (written[:2] + other, 0, ""),  # two in a row, under half
            (apart(written[0:8:2]), 4, "half"),  # half, none next to another
            (apart(written[0:6:2]), 0, ""),  # under half, none next to another
        ):
            with self.subTest(rows=rows[:3]):
                self.setUp()
                self.session(("app.py", {"content": _text(written)}))
                self.commit("feat: some", START + 60, {"app.py": _text(rows)})
                found = self.outcome()
                self.assertEqual(found.merged_lines, linked)
                self.assertEqual([merge["link"] for merge in found.merges], [link] if link else [])

    def test_a_brace_does_not_lengthen_a_run(self):
        written = [f"value_{n} = compute({n})" for n in range(8)]
        self.session(("app.py", {"content": _text([*written[:2], "}", *written[2:]])}))
        self.commit("feat: some", START + 60, {"app.py": _text([*written[:2], "}", "other = 0"])})
        self.assertEqual(self.outcome().merged_lines, 0)

    def test_one_equal_line_does_not_link_another_change(self):
        self.write()
        self.commit("feat: other", START + 60, {"app.py": "import os\n    return amount\n"})
        self.assertOutcome(self.outcome(), "not_merged", 0)

    def test_a_commit_before_the_write_is_not_the_sessions(self):
        self.commit("feat: total", START - 60, {"app.py": _text(LINES)})
        self.write()
        self.assertOutcome(self.outcome(), "not_merged", 0)

    def test_only_the_changed_lines_of_a_whole_file_write_count(self):
        self.commit("feat: total", START - 60, {"app.py": _text(LINES)})
        text = self.changed(1, "    amount = 1")
        self.session(("app.py", {"content": text}))
        self.commit("start at one", START + 60, {"app.py": text})
        self.assertOutcome(self.outcome(), "untouched", 1)

    def test_an_edit_counts_only_its_new_lines(self):
        self.commit("feat: total", START - 60, {"app.py": _text(LINES)})
        self.session(("app.py", {
            "old_string": "    amount = 0\n    for item in items:",
            "new_string": "    amount = 1\n    for item in items:",
        }))
        self.commit("start at one", START + 60, {"app.py": self.changed(1, "    amount = 1")})
        self.assertOutcome(self.outcome(), "untouched", 1)

    def test_lines_the_session_replaced_itself_do_not_count(self):
        self.session(
            ("app.py", {"content": _text(LINES)}, 1),
            ("app.py", {"old_string": "    amount = 0", "new_string": "    amount = 1"}, DAY),
        )
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: start at one", START + DAY + 60, {"app.py": self.changed(1, "    amount = 1")})
        found = self.outcome()
        self.assertOutcome(found, "untouched", 5)
        self.assertEqual([merge["lines"] for merge in found.merges], [4, 1])

    def test_a_line_two_sessions_wrote_belongs_to_the_first(self):
        first = self.write()
        second = self.write([*LINES, "", "print(total([]))"], start=START + 30)
        self.commit("feat: total", START + 60, {"app.py": _text([*LINES, "", "print(total([]))"])})
        self.assertOutcome(self.outcome(first), "untouched", 5)
        self.assertOutcome(self.outcome(second), "untouched", 2)

    def test_a_failed_write_is_left_out(self):
        session_id = self.write()
        call = self.store.load_events(session_id)[0]
        self.store.append_event(session_id, TraceEvent(
            event_type=EventType.TOOL_RESULT, timestamp=START + 2, parent_id=call.event_id,
            data={"tool_name": "Write", "is_error": True},
        ))
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.assertEqual(self.report().outcomes.sessions, [])

    def test_a_failed_write_beside_a_good_one_is_left_out(self):
        other = _text(["alpha = 1", "beta = 2", "gamma = 3"])
        session_id = self.session(("app.py", {"content": _text(LINES)}), ("other.py", {"content": other}))
        call = self.store.load_events(session_id)[1]
        self.store.append_event(session_id, TraceEvent(
            event_type=EventType.TOOL_RESULT, timestamp=START + 3, parent_id=call.event_id,
            data={"tool_name": "Write", "is_error": True},
        ))
        self.commit("feat: total", START + 60, {"app.py": _text(LINES), "other.py": other})
        self.assertEqual(self.outcome().merged_lines, len(LINES))

    def test_crlf_files_match(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES).replace("\n", "\r\n")})
        self.assertOutcome(self.outcome(), "untouched", 5)

    def test_paths_with_special_characters(self):
        path = "a [b]/é \"q\"\tx.py"
        self.write(path=path)
        self.commit("feat: total", START + 60, {path: _text(LINES)})
        self.commit("fix: zero", START + DAY, {path: self.changed(1, "    amount = 1")})
        self.assertOutcome(self.outcome(), "fixed", 5, 1, 1)


    def test_a_very_long_number_in_a_message_is_not_read(self):
        long = "7" * 5000
        self.write()
        self.commit(f"feat: total (#{long})", START + 60, {"app.py": _text(LINES)})
        self.commit(f"more (#8)\n\nSee #{long}", START + DAY, {"app.py": self.changed(1, "    amount = 1")})
        found = self.outcome()
        self.assertOutcome(found, "rewritten", 5, 1)
        self.assertIsNone(found.merges[0]["pull_request"])

    def test_a_renamed_file_takes_the_name_of_a_deleted_one(self):
        self.session(
            ("a.py", {"content": _text(LINES)}), ("b.py", {"content": "x = 1\ny = 2\nz = 3\n"}),
        )
        self.commit("feat: both", START + 60, {"a.py": _text(LINES), "b.py": "x = 1\ny = 2\nz = 3\n"})
        self.commit("drop b", START + DAY, {"b.py": None})
        self.commit("move a", START + 2 * DAY, {"a.py": None, "b.py": _text(LINES)})
        self.commit("fix: one", START + 3 * DAY, {"b.py": self.changed(1, "    amount = 1")})
        self.assertOutcome(self.outcome(), "fixed", 8, 4, 1)

    def test_work_merged_after_the_branch_renamed_the_file(self):
        self.commit("feat: total", START - 60, {"app.py": _text(LINES)})
        self.git("checkout", "-q", "-b", "work")
        added = ["", "print('one')", "print('two')", "print('three')"]
        self.session(("app.py", {"old_string": LINES[4], "new_string": "\n".join([LINES[4], *added])}))
        self.commit("prints", START + 60, {"app.py": _text([*LINES, *added])})
        self.git("checkout", "-q", "main")
        self.commit("move", START + 100, {"app.py": None, "lib/app.py": _text(LINES)})
        self.git("merge", "-q", "--no-ff", "work", "-m", "Merge branch 'work'", when=START + DAY)
        self.assertOutcome(self.outcome(), "untouched", 4)

    def test_a_file_that_becomes_binary_is_rewritten(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("pack", START + DAY, {"app.py": "\0\1\2\n"})
        self.assertOutcome(self.outcome(), "rewritten", 5, 5)


class TestBranch(OutcomesCase):
    def test_a_commit_with_an_old_clock_does_not_hide_the_history(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: one", START + DAY, {"app.py": self.changed(1, "    amount = 1")})
        self.commit("docs: old clock", START - 3000 * DAY, {"README.md": "old\n"})
        self.commit("docs: more", START + 2 * DAY, {"README.md": "more\n"})
        self.assertOutcome(self.outcome(), "fixed", 5, 1, 1)

    def test_a_pull_merge_follows_the_shared_branch(self):
        self.write()
        base = self.git("rev-parse", "HEAD")
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        shared = self.commit("fix: one", START + DAY, {"app.py": self.changed(1, "    amount = 1")})
        self.git("reset", "-q", "--hard", base)
        self.commit("docs: local", START + 2 * DAY, {"README.md": "local\n"})
        self.git("merge", "-q", shared, "-m", "Merge branch 'main' of github.com:o/r", when=START + 3 * DAY)
        self.assertOutcome(self.outcome(), "fixed", 5, 1, 1)

    def test_a_linked_worktree_inside_the_repository(self):
        tree = self.repo / ".claude" / "worktrees" / "one"
        self.git("worktree", "add", "-q", "-b", "one", str(tree))
        self.write(path=".claude/worktrees/one/app.py")
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.assertOutcome(self.outcome(), "untouched", 5)

    def test_a_removed_worktree_is_read_from_the_clone_with_the_same_remote(self):
        self.git("remote", "add", "origin", "https://github.com/o/r.git")
        self.write(cwd="/gone/checkout-1234")
        meta = self.store.list_sessions()[0]
        meta.attribution["git_repo"] = "git@github.com:o/r.git"
        self.store.update_meta(meta)
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.commit("drop", START + DAY, {"app.py": None})
        with patch("os.getcwd", return_value=str(self.repo)):
            self.assertOutcome(self.outcome(), "rewritten", 5, 5)

    def test_origin_default_branch_is_read_before_the_checked_out_one(self):
        self.write()
        self.git("checkout", "-q", "-b", "develop")
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        clone = self.root / "clone"
        self.git("clone", "-q", str(self.repo), str(clone))
        history = outcomes._default_branch(str(clone))
        self.assertEqual(history, ("refs/heads/develop", "develop"))
        self.commit("feat: more", START + 90, {"b.py": "x = 1\n"})
        self.git("fetch", "-q", cwd=clone)
        self.assertEqual(
            outcomes._default_branch(str(clone)), ("refs/remotes/origin/develop", "origin/develop"),
        )

    def test_no_default_branch_is_not_a_guess(self):
        self.git("branch", "-m", "trunk")
        self.write()
        self.git("checkout", "-q", "-b", "feature")
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        for checkout in (("feature",), ("--detach",)):
            with self.subTest(checkout=checkout):
                self.git("checkout", "-q", *checkout)
                found = self.outcome()
                self.assertOutcome(found, "unknown", 0)
                self.assertIn("no default branch", found.reason)

    def shallow(self, depth):
        clone = self.root / "clone"
        self.git("clone", "-q", "--depth", str(depth), self.repo.as_uri(), str(clone))
        self.repo.rename(self.root / "old")
        clone.rename(self.repo)

    def test_a_shallow_clone_does_not_say_not_merged(self):
        before = self.write()
        after = self.write(path="other.py", start=START + 2 * DAY)
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        self.commit("feat: more", START + DAY, {"b.py": "x = 1\n"})
        self.shallow(1)
        found = self.outcome(before)
        self.assertOutcome(found, "unknown", 0)
        self.assertIn("shallow", found.reason)
        # The clone has every commit since this one was written.
        self.assertOutcome(self.outcome(after), "not_merged", 0)

    def test_a_shallow_clone_that_holds_the_merge(self):
        self.write()
        self.commit("docs: more", START + 30, {"README.md": "more\n"})
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        self.shallow(2)
        self.assertOutcome(self.outcome(), "untouched", 5)

    def test_no_repository_is_unknown(self):
        plain = self.root / "plain"
        plain.mkdir()
        # A file in no repository is not repository code, so name none.
        meta = SessionMeta(agent_name="codex", attribution={"working_dir": str(plain)})
        meta.started_at = START
        self.store.create_session(meta)
        self.store.append_event(meta.session_id, TraceEvent(
            event_type=EventType.FILE_WRITE, timestamp=START + 1, data={"path": "a.py", "content": "x = 1"},
        ))
        found = self.outcome()
        self.assertOutcome(found, "unknown", 0)
        self.assertIn("repository", found.reason)

    def test_a_git_failure_is_unknown_and_does_not_stop_the_report(self):
        self.write()
        self.commit("feat: total", START + 60, {"app.py": _text(LINES)})
        with patch("agent_trace.outcomes._run_git", return_value=None):
            report = self.report()
        self.assertOutcome(report.outcomes.sessions[0], "unknown", 0)
        self.assertEqual(report.outcomes.sessions[0].reason, "git history could not be read")
        self.assertEqual(report.total_agent_written_lines, 5)


class TestGitHub(OutcomesCase):
    def setUp(self):
        super().setUp()
        self.git("remote", "add", "origin", "https://github.com/o/r.git")
        self.write()
        self.landed = self.commit("Add totals", START + 60, {"app.py": _text(LINES)})
        self.asked = []

    def answer(self, pulls):
        def github(path, token):
            self.asked.append(path)
            commit = path.split("/")[-2] if path.endswith("/pulls") else ""
            if isinstance(pulls.get(commit), Exception):
                raise pulls[commit]
            return pulls.get(commit, []) if commit else {
                "total_count": 0, "incomplete_results": False, "items": []}
        return patch("agent_trace.cognitive_debt._github_json", side_effect=github)

    @staticmethod
    def pull(number, title, body=None, sha=None):
        return {"number": number, "title": title, "body": body, "merged_at": "2026-01-01T00:00:00Z",
                "merge_commit_sha": sha}

    def test_the_pull_request_title_gives_the_fix_wording(self):
        later = self.commit("Start at one", START + DAY, {"app.py": self.changed(1, "    amount = 1")})
        self.assertOutcome(self.outcome(), "rewritten", 5, 1)
        with self.answer({
            self.landed: [self.pull(7, "Add totals")], later: [self.pull(8, "Fix the first total")],
        }):
            found = self.outcome(github_token="t")
        self.assertOutcome(found, "fixed", 5, 1, 1)
        self.assertEqual(found.merges[0]["pull_request"], 7)
        self.assertEqual(found.changes[0]["pull_request"], 8)

    def test_the_pull_request_description_links_the_revert(self):
        later = self.commit("Take totals out", START + DAY, {"app.py": None})
        with self.answer({
            self.landed: [self.pull(7, "Add totals")],
            later: [self.pull(8, "Take totals out", "Reverts o/r#7\r\n", later), self.pull(9, "Other")],
        }):
            self.assertOutcome(self.outcome(github_token="t"), "reverted", 5, 5)
        with self.answer({
            self.landed: [self.pull(7, "Add totals")],
            later: [self.pull(8, "Take totals out", "Reverts other/repo#7")],
        }):
            self.assertOutcome(self.outcome(github_token="t"), "rewritten", 5, 5)

    def test_commits_of_one_rebased_pull_request_are_before_the_merge(self):
        later = self.commit("fix: review comments", START + 60, {"app.py": self.changed(1, "    amount = 1")})
        self.assertOutcome(self.outcome(), "fixed", 5, 1, 1)
        with self.answer({
            self.landed: [self.pull(7, "Add totals")], later: [self.pull(7, "Add totals")],
        }):
            self.assertOutcome(self.outcome(github_token="t"), "untouched", 4)

    def test_only_commits_that_matter_are_asked_for(self):
        self.commit("feat: other", START + DAY, {"b.py": "x = 1\n"})
        with self.answer({}):
            self.outcome(github_token="t")
        self.assertEqual(
            [path for path in self.asked if path.endswith("/pulls")],
            [f"/repos/o/r/commits/{self.landed}/pulls"],
        )

    def test_a_failed_request_falls_back_to_git_with_one_warning(self):
        self.commit("fix: one", START + DAY, {"app.py": self.changed(1, "    amount = 1")})
        with self.answer({self.landed: http.client.IncompleteRead(b"")}), patch("sys.stderr", io.StringIO()) as err:
            found = self.outcome(github_token="t")
        self.assertOutcome(found, "fixed", 5, 1, 1)
        self.assertEqual(err.getvalue().count("1 GitHub request(s) for pull request titles failed"), 1)


class TestOutput(OutcomesCase):
    def setUp(self):
        super().setUp()
        self.fixed = self.write()
        self.commit("feat: total (#7)", START + 60, {"app.py": _text(LINES)})
        self.commit("fix: zero (#8)", START + 60 + DAY, {"app.py": self.changed(1, "    amount = 1")})
        self.other = self.write(path="other.py", start=START + 2 * DAY)

    def test_json(self):
        report = self.report()
        payload = json.loads(format_cognitive_debt_json(report))
        self.assertEqual(payload["schema_version"], 1)
        found = payload["outcomes"]
        self.assertEqual(found["days"], 14)
        self.assertEqual(found["totals"], {
            "judged_sessions": 1,
            "sessions": {"reverted": 0, "fixed": 1, "rewritten": 0, "untouched": 0,
                         "too_recent": 0, "not_merged": 1, "unknown": 0},
            "merged_lines": 5, "rewritten_lines": 1, "rewritten_percent": 20.0,
            "fixed_lines": 1, "untouched_lines": 4,
        })
        by_id = {item["session_id"]: item for item in found["sessions"]}
        self.assertEqual(set(by_id), {self.fixed, self.other})
        self.assertEqual(by_id[self.fixed]["outcome"], "fixed")
        self.assertEqual(by_id[self.other]["outcome"], "not_merged")
        self.assertIsNone(by_id[self.other]["rewritten_percent"])

    def test_text(self):
        out = io.StringIO()
        format_cognitive_debt_text(self.report(), out)
        text = out.getvalue()
        self.assertIn("After merge (first 14 days on the default branch):\n", text)
        self.assertIn("  Sessions: 0 reverted, 1 fixed, 0 rewritten, 0 untouched of 1 judged\n", text)
        self.assertIn("  Not judged: 1 not merged\n", text)
        self.assertIn("  Lines: 1 of 5 merged lines rewritten (20%), 1 of them by a fix\n", text)
        self.assertRegex(
            text, rf"  {self.fixed[:12]}: fixed, 1 of 5 lines rewritten, 1d after merge "
                  r"by [0-9a-f]{12} \(#8\)\n")

    def test_the_command(self):
        def run(*flags):
            args = build_parser().parse_args(["cognitive-debt", "--since", "300d", "--format", "json", *flags])
            args.trace_dir = str(self.store.base_dir)
            with patch("sys.stdout", io.StringIO()) as out:
                self.assertEqual(cmd_cognitive_debt(args), 0)
            return json.loads(out.getvalue())

        without = run()
        self.assertIsNone(without["outcomes"])
        self.assertIsNone(run("--outcome-days", "0")["outcomes"])
        found = run("--outcome-days", "14")
        self.assertEqual(found["outcomes"]["days"], 14)
        self.assertEqual(found["coverage"], without["coverage"])
        with self.assertRaisesRegex(CognitiveDebtInputError, "outcome days must be between 0 and 3650"):
            run("--outcome-days", "-1")
        with self.assertRaises(CognitiveDebtInputError):
            run("--outcome-days", "9" * 400)

    def test_a_badge_does_not_follow_the_lines(self):
        for flags, read in (([], False), (["--json-output", str(self.root / "debt.json")], True)):
            with self.subTest(flags=flags):
                args = build_parser().parse_args(["cognitive-debt", "--outcome-days", "14", "--format", "badge", *flags])
                args.trace_dir = str(self.store.base_dir)
                with patch("sys.stdout", io.StringIO()), patch(
                    "agent_trace.outcomes.OutcomeCollector", wraps=outcomes.OutcomeCollector,
                ) as collector:
                    self.assertEqual(cmd_cognitive_debt(args), 0)
                self.assertEqual(collector.called, read)


class TestHunks(unittest.TestCase):
    def test_parse(self):
        diff = (
            "diff --git a/x b/x\n--- a/x\n+++ b/x\n"
            "@@ -2 +2,2 @@ def f():\n--- old\n+++ new\n+two \n"
            "@@ -5,2 +6,0 @@\n-a\n-b\n\\ No newline at end of file\n"
        )
        self.assertEqual(_parse_hunks(diff), [_Hunk(2, 1, 2, ("++ new", "two")), _Hunk(5, 2, 6, ())])

    def test_move(self):
        hunks = [_Hunk(0, 0, 1, ("new",)), _Hunk(3, 2, 4, ("x",)), _Hunk(6, 0, 7, ("y", "z"))]
        lines = list(enumerate("abcdefg", 1))
        self.assertEqual(
            _move(lines, hunks), ([(2, "a"), (3, "b"), (5, "e"), (6, "f"), (9, "g")], [("c", ("x",)), ("d", ("x",))]),
        )
        self.assertEqual(_move([], hunks), ([], []))


if __name__ == "__main__":
    unittest.main()
