"""Approvals and merges of pull requests that a session submitted."""

import io
import json
import tempfile
import time
import unittest
from pathlib import Path

from agent_trace.forge_actions import ForgeAction, mcp_action, shell_actions
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.reviewability import LinkedSession, Threshold, build_report, format_text, render_markdown
from agent_trace.store import TraceStore


def approve(number="", repository="", forge="github"):
    return ForgeAction("approve", forge, repository, number)


def merge(number="", repository="", forge="github", **flags):
    return ForgeAction("merge", forge, repository, number, **flags)


REVIEW_MUTATION = "mutation($id:ID!,$e:PullRequestReviewEvent!){addPullRequestReview(input:{pullRequestId:$id,event:%s})}"


class ShellActionsTest(unittest.TestCase):
    def check(self, cases):
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(shell_actions(command), expected if isinstance(expected, list) else [expected])

    def test_gh(self):
        self.check((
            ("gh pr review 12 --approve", approve("12")),
            ("gh pr review --approve -b 'Looks good, see #9'", approve()),
            ("gh pr review 5 -ab LGTM", approve("5")),
            ("gh pr review -a -bLGTM '#5'", approve("5")),
            ("gh pr review feature/x -a", approve()),
            ("gh pr merge 12 --squash --auto -d", merge("12", auto=True)),
            ("gh pr merge --admin -t 'Fix 7' https://github.com/o/r/pull/12", merge("12", "o/r", admin=True)),
            ("gh pr merge https://github.com/o/r/pull/12/files", merge("12", "o/r")),
            ("gh pr merge -sR o/r 12", merge("12", "o/r")),
            ("gh pr --repo=ghe.example.com/o/r merge 12", merge("12", "o/r")),
            ("gh -R https://github.com/o/r.git pr merge 12", merge("12", "o/r")),
            ("gh pr merge --auto=false 12", merge("12")),
            ("gh pr merge -- 12", merge("12")),
            ('gh pr merge "$PR" -R "$REPO"', merge()),
            ("cd web && sudo GH_TOKEN=x /usr/local/bin/gh pr merge 12 && git pull", merge("12")),
            ("for n in 1 2; do gh pr merge $n --squash; done", merge()),
            ("gh pr merge 5 || gh pr merge 5", merge("5")),
            ("bash -lc 'gh pr review 8 --approve; gh pr merge 8'", [approve("8"), merge("8")]),
        ))

    def test_glab(self):
        self.check((
            ("glab mr approve 4 --sha abc", approve("4", forge="gitlab")),
            ("glab mr merge '!4' --yes -R g/s/p", merge("4", "g/s/p", "gitlab")),
            ("glab mr accept 4 -m 'Merge 9' --when-pipeline-succeeds", merge("4", forge="gitlab", auto=True)),
            ("glab mr merge https://gitlab.com/g/s/p/-/merge_requests/4", merge("4", "g/s/p", "gitlab")),
            ("glab api -X POST projects/g%2Fs%2Fp/merge_requests/4/approve", approve("4", "g/s/p", "gitlab")),
            ("glab api --method PUT projects/:id/merge_requests/4/merge", merge("4", forge="gitlab")),
        ))

    def test_rest(self):
        self.check((
            ("gh api repos/o/r/pulls/5/reviews -f event=APPROVE -f body=ok", approve("5", "o/r")),
            ("gh api repos/o/r/pulls/5/reviews/77/events -F event=APPROVE", approve("5", "o/r")),
            ("gh api -XPUT /repos/{owner}/{repo}/pulls/5/merge", merge("5")),
            ("gh api --method put https://api.github.com/repos/o/r/pulls/5/merge", merge("5", "o/r")),
            ("gh api repos/o/r/pulls/5/reviews --input - <<'EOF'\n{\"event\": \"APPROVE\"}\nEOF", approve("5", "o/r")),
            ("echo '{\"event\":\"APPROVE\"}' | gh api repos/o/r/pulls/5/reviews --input -", approve("5", "o/r")),
            # Reads whether the pull request is merged.
            ("gh api repos/o/r/pulls/5/merge", []),
            ("gh api repos/o/r/pulls/5/reviews", []),
            ("gh api -X GET repos/o/r/pulls/5/reviews -f event=APPROVE", []),
            ("gh api repos/o/r/pulls/5/reviews -f event=COMMENT -f body=APPROVE", []),
            ("gh api repos/o/r/pulls/5/reviews --input - <<'EOF'\n{\"event\": \"COMMENT\"}\nEOF", []),
            ("gh api -X PUT repos/o/r/pulls/5/update-branch", []),
        ))

    def test_graphql(self):
        self.check((
            (f"gh api graphql -f query='{REVIEW_MUTATION % 'APPROVE'}' -f id=PR_x", approve()),
            (f"gh api graphql -f query='{REVIEW_MUTATION % '$e'}' -f id=PR_x -f e=APPROVE", approve()),
            (
                "gh api graphql -f query='mutation($i:SubmitPullRequestReviewInput!){submitPullRequestReview(input:$i)}'"
                " -f 'i[event]=APPROVE'", approve(),
            ),
            ("gh api graphql -f query='mutation{mergePullRequest(input:{pullRequestId:\"x\"})}'", merge()),
            ("gh api graphql -f query='mutation{enablePullRequestAutoMerge(input:{})}'", merge(auto=True)),
            (f"gh api graphql -f query='{REVIEW_MUTATION % '$e'}' -f id=PR_x -f e=COMMENT", []),
            (
                "gh api graphql -f query='mutation{addPullRequestReview(input:{event:COMMENT,body:\"event:APPROVE\"})}'",
                [],
            ),
            ("gh api graphql -f query='query{search(query:\"mutation mergePullRequest(\")}'", []),
            ("gh api graphql -f query='mutation{addStar(input:{}) # mergePullRequest(\n}'", []),
        ))

    def test_other_commands_give_nothing(self):
        self.check((command, []) for command in (
            "", "gh", "gh pr", "gh pr view 5", "gh pr review 5 -r -b '--approve'", "gh pr review 5 --body --approve",
            "gh pr review 5 --comment", "gh pr review 5 -- --approve", "gh pr review 5 --approve=false", "gh pr review --approve --help",
            "gh pr merge --help", "gh pr merge 5 --disable-auto", "echo gh pr merge 5", "git commit -m 'gh pr merge 5'",
            "git merge main", "gh api", "glab mr view 4", "cat > x.sh <<'EOF'\ngh pr merge 5\nEOF", "gh pr merge 'x",
        ))

    def test_only_a_repository_and_a_number_are_returned(self):
        self.check((
            ("gh pr merge https://x:token@github.com/o/r/pull/5", merge("5", "o/r")),
            ("gh pr merge https://github.com/o/r/issues/5", merge()),
            ("gh pr merge 5 -R 'not a repository'", merge("5")),
            ("gh pr merge 0", merge()),
            ("glab api -X PUT projects/278964/merge_requests/4/merge", merge("4", forge="gitlab")),
        ))

    def test_a_long_document_is_read_in_linear_time(self):
        for text in ('"' + '\\"' * 200_000, '"""' * 200_001, "#" * 400_000, "event:" * 60_000, "a/merge_requests/1" * 20_000):
            with self.subTest(text=text[:8]):
                start = time.process_time()
                shell_actions(f"gh api graphql -f query='mutation {text}'; gh pr merge 'https://x/{text}'")
                self.assertLess(time.process_time() - start, 5)


class McpActionTest(unittest.TestCase):
    def test_tools(self):
        pull = {"owner": "o", "repo": "r", "pullNumber": 5}
        for tool, arguments, expected in (
            ("mcp__github__merge_pull_request", pull, merge("5", "o/r")),
            ("merge_pull_request", {"owner": "o", "repo": "r", "pull_number": "5"}, merge("5", "o/r")),
            ("mcp__github__pull_request_review_write", {**pull, "event": "APPROVE"}, approve("5", "o/r")),
            ("mcp__github__pull_request_review_write", {**pull, "event": "COMMENT"}, None),
            ("mcp__github__pull_request_review_write", {**pull, "method": "create"}, None),
            ("mcp__gitlab__approve_merge_request", {"project_id": "g/s/p", "merge_request_iid": 4},
             approve("4", "g/s/p", "gitlab")),
            ("mcp__gitlab__merge_merge_request", {"project_id": 278964, "merge_request_iid": 4},
             merge("4", forge="gitlab")),
            ("mcp__github__merge_pull_request", {"owner": True, "repo": ["r"], "pullNumber": None}, merge()),
            ("mcp__github__merge_pull_request", None, None),
            ("mcp__github__get_pull_request", pull, None),
            ("Bash", {"command": "merge_pull_request"}, None),
        ):
            with self.subTest(tool=tool, arguments=arguments):
                self.assertEqual(mcp_action(tool, arguments), expected)


class StewardshipTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = TraceStore(str(Path(directory.name) / "traces"))

    def session(self, session_id, *steps, parent=""):
        """Record a session. A step is a prompt, or a call's tool, arguments and exit code."""
        self.store.create_session(
            SessionMeta(session_id=session_id, agent_name="claude-code", parent_session_id=parent)
        )
        for index, step in enumerate(steps):
            if isinstance(step, str):
                self.event(session_id, EventType.USER_PROMPT, index * 10, {"prompt": step})
                continue
            tool, arguments, code = step
            call = self.event(
                session_id, EventType.TOOL_CALL, index * 10 + 1,
                {"tool_name": tool, "tool_use_id": f"{session_id}{index}", "arguments": arguments},
            )
            self.event(
                session_id, EventType.TOOL_RESULT, index * 10 + 2,
                {"tool_name": tool, "tool_use_id": f"{session_id}{index}", "exit_code": code}, parent=call.event_id,
            )

    def event(self, session_id, event_type, at, data, parent=""):
        event = TraceEvent(
            event_type=event_type, timestamp=float(at), session_id=session_id, data=data, parent_id=parent,
        )
        self.store.append_event(session_id, event)
        return event

    def review(self, *session_ids):
        links = [LinkedSession(session_id, "branch") for session_id in session_ids]
        report = build_report(self.store, links, Threshold(), branch="b")
        return report, next(finding for finding in report.findings if finding.name == "stewardship")

    @staticmethod
    def shell(command, code=0):
        return "Bash", {"command": command}, code

    def test_facts_and_output(self):
        self.session(
            "s", "Fix the bug", self.shell("gh pr review 12 -R o/r --approve -b 'Reviewed by me'"), "Ship it",
            self.shell("gh pr merge --auto", 1),
            ("mcp__github__merge_pull_request", {"owner": "o", "repo": "r", "pullNumber": 12}, 0),
        )
        report, stewardship = self.review("s")
        actions = stewardship.facts["forge_actions"]
        self.assertEqual(
            [(item["action"], item["repository"], item["number"], item["auto"], item["turn"], item["result"])
             for item in actions],
            [("approve", "o/r", "12", False, 1, "passed"), ("merge", "", "", True, 2, "failed"),
             ("merge", "o/r", "12", False, 2, "passed")],
        )
        calls = [event.event_id for event in self.store.load_events("s") if event.event_type == EventType.TOOL_CALL]
        self.assertEqual([item["event_id"] for item in actions], calls)
        self.assertNotIn("Reviewed by me", json.dumps(report.to_dict()))
        out = io.StringIO()
        format_text(report, out)
        self.assertIn(
            "Approvals and merges the session submitted: approve o/r#12, "
            "merge (auto-merge, number not in the call, failed), merge o/r#12\n", out.getvalue(),
        )
        self.assertIn(
            "Approvals and merges the session submitted: approve `o/r#12`, "
            "merge (auto-merge, number not in the call, failed), merge `o/r#12`", render_markdown(report),
        )

    def test_a_retry_that_worked_is_not_shown_as_failed(self):
        self.session("s", "Ship it", self.shell("gh pr merge 3 --admin", 1), self.shell("gh pr merge 3 --admin"))
        report, stewardship = self.review("s")
        self.assertEqual([item["result"] for item in stewardship.facts["forge_actions"]], ["failed", "passed"])
        out = io.StringIO()
        format_text(report, out)
        self.assertIn("submitted: merge #3 (as an administrator)\n", out.getvalue())

    def test_the_result_is_that_of_the_command(self):
        self.session(
            "s", "Ship it", self.shell("git push && gh pr merge 3"), self.shell("git push && gh pr merge 3", 1),
            self.shell("gh pr merge 3 || true"),
        )
        _, stewardship = self.review("s")
        self.assertEqual(
            [item["result"] for item in stewardship.facts["forge_actions"]], ["passed", "unknown", "unknown"],
        )

    def test_a_subagent_has_no_turn(self):
        self.session("root", "Fix it")
        self.session("child", "Merge it", self.shell("glab mr merge 3"), parent="root")
        report, stewardship = self.review("root", "child")
        (item,) = stewardship.facts["forge_actions"]
        self.assertEqual((item["turn"], item["session_id"]), (None, "child"))
        out = io.StringIO()
        format_text(report, out)
        self.assertIn("submitted: merge !3\n", out.getvalue())

    def test_the_status_stays_and_no_action_gives_no_fact(self):
        self.session("a", "Fix it", self.shell("gh pr merge 3"))
        self.session("b", "Fix it", self.shell("gh pr view 3"))
        (_, with_merge), (report, without) = self.review("a"), self.review("b")
        self.assertEqual((with_merge.status, with_merge.detail), (without.status, without.detail))
        self.assertNotIn("forge_actions", without.facts)
        self.assertNotIn("Approvals and merges", render_markdown(report))


if __name__ == "__main__":
    unittest.main()
