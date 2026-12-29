"""Approvals and merges of pull requests that a session submitted."""

import io
import json
import tempfile
import time
import unittest
from pathlib import Path

from agent_trace.forge_actions import ForgeAction, literal_repository, mcp_action, shell_actions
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
            ("gh pr merge 5 --auto=0", merge("5")),
            ("gh pr merge 5 -t", merge("5")),
            ("gh pr merge 5 --subject", merge("5")),
            ("gh pr review 5 -ba", []),
            ("gh pr merge 5 --auto=F", merge("5")),
        ))

    def test_the_value_of_an_option_is_not_the_number(self):
        for command, options in (
            ("gh pr review -a", "-R --repo -b --body -F --body-file"),
            ("gh pr merge", "-R --repo -b --body -F --body-file -t --subject -A --author-email --match-head-commit"),
            ("glab mr approve", "-R --repo -s --sha"),
            ("glab mr merge", "-R --repo -m --message --sha --squash-message"),
            ("gh api -X PUT", "-f --raw-field -F --field --input -H --header -q --jq -t --template -p --preview "
                              "--cache --hostname --output"),
            ("xargs", "-I -n -L -P -d -E -s -a -J -R -S --max-args --max-procs --max-chars --delimiter --arg-file"),
            ("watch", "-n --interval -q --equexit"),
        ):
            rest = {"gh api -X PUT": "repos/o/r/pulls/5/merge", "xargs": "gh pr merge 5", "watch": "gh pr merge 5"}
            for option in options.split():
                with self.subTest(command=command, option=option):
                    (action,) = shell_actions(f"{command} {option} 7 {rest.get(command, '5')}")
                    self.assertEqual(action.number, "5")

    def test_help_submits_nothing(self):
        self.check((f"{command} {option}", []) for option in ("-h", "--help") for command in (
            "gh pr review 5 -a", "gh pr merge 5", "glab mr approve 5", "glab mr merge 5",
            "gh api -X PUT repos/o/r/pulls/5/merge",
        ))

    def test_a_command_that_runs_the_rest_of_the_line(self):
        self.check((
            ("gh pr list --json number -q '.[].number' | xargs -n1 gh pr merge --squash", merge()),
            ("xargs -I {} -P 4 gh pr merge {} -R o/r < list", merge("", "o/r")),
            ("xargs -a list -I% sh -c 'gh pr review % -a; gh pr merge %'", [approve(), merge()]),
            ("timeout 60 gh pr merge 5", merge("5")),
            ("timeout -k 5 60 bash -c 'gh pr merge 5'", merge("5")),
            ("exec gh pr merge 5", merge("5")),
            ("xargs -n1 sudo gh pr merge --squash", merge()),
            ("xargs -I{} timeout 60 gh pr merge {}", merge()),
            ("nice gh pr merge 5", merge("5")),
            ("sudo -u me nice -n 10 gh pr merge 5", merge("5")),
            ("watch -n 10 gh pr merge 5", merge("5")),
            ("watch -n10 'gh pr merge 5 --auto'", merge("5", auto=True)),
            ("command -v gh", []),
            ("gh version; xargs", []),
            ("gh version; watch -n 5", []),
            ("xargs echo gh pr merge 5", []),
            ("'gh pr merge 5'", []),
        ))

    def test_literal_repository_is_a_separate_lead(self):
        for command, action in (
            ("R=acme/widget; gh pr merge 17 -R $R --squash; gh pr view 17 -R $R --json state", merge("17")),
            ('export GH_PAGER=cat; R="acme/widget"; gh pr merge 17 -R "$R" --admin', merge("17", admin=True)),
            ("repo_2='acme/widget'\ngh pr review --repo ${repo_2} 17 -a", approve("17")),
            ('R=acme/widget; gh pr merge 17 --repo="${R}"', merge("17")),
        ):
            with self.subTest(command=command):
                self.assertEqual(shell_actions(command), [action])
                self.assertEqual(literal_repository(command, action), "acme/widget")

    def test_literal_repository_stays_unresolved_when_uncertain(self):
        call = "gh pr merge 17 -R $R"
        pair = "R=acme/widget; " + call
        for command in (
            call, "R=acme/widget " + call, "R=acme/widget | " + call, "R=acme/widget; echo x; " + call,
            "R=$(get_repo); " + call, "R=acme/$name; " + call, "R=x/acme/widget; " + call,
            "export R=foo/bar; " + pair, "export IFS=/; " + pair, "if true; then " + pair + "; fi",
            "sh -c '" + pair + "'", pair + " | cat", pair + " && gh pr merge 18", pair + " -R $R",
            pair + "; " + call, pair + "; gh pr review 17 -a", pair + " --repo other/repo",
            pair.replace("$R", "'$R'"), pair.replace("$R", r"\$R"), pair.replace("$R", "$OTHER"),
            pair.replace("$R", "${R:-other/repo}"), pair.replace("17", "18"), pair + " --admin",
            "R=acme/widget; gh pr merge 17 -b '-R $R'", "R=acme/widget; gh pr merge 17; gh pr view 17 -R $R",
        ):
            with self.subTest(command=command):
                self.assertEqual(literal_repository(command, merge("17")), "")
        for action in (merge(), approve("17"), merge("17", "acme/widget"), merge("17", forge="gitlab")):
            with self.subTest(action=action):
                self.assertEqual(literal_repository(pair, action), "")

    def test_gh_repo(self):
        self.check((
            ("GH_REPO=o/r gh pr merge 5", merge("5", "o/r")),
            ("env GH_REPO=ghe.example.com/o/r gh pr review --approve 5", approve("5", "o/r")),
            ("GH_REPO=o/r timeout 60 gh pr merge 5", merge("5", "o/r")),
            ("GH_REPO=o/r gh pr merge 5 -R a/b", merge("5", "a/b")),
            ("GH_REPO=o/r gh pr merge https://github.com/a/b/pull/5", merge("5", "a/b")),
            ("GH_REPO=o/r gh api -X PUT repos/{owner}/{repo}/pulls/5/merge", merge("5", "o/r")),
            ("GH_REPO=o/r gh api -X PUT repos/:owner/:repo/pulls/5/merge", merge("5", "o/r")),
            ("GH_REPO=o/r gh api -X PUT repos/a/b/pulls/5/merge", merge("5", "a/b")),
            ("GH_REPO=o/r gh pr view 5; gh pr merge 5", merge("5")),
            ("GH_REPO=o/r glab mr merge 5", merge("5", forge="gitlab")),
            ("GH_REPO='not a repository' gh pr merge 5", merge("5")),
            ("gh pr merge 5 -t GH_REPO=a/b", merge("5")),
        ))

    def test_glab(self):
        self.check((
            ("glab mr approve 4 --sha abc", approve("4", forge="gitlab")),
            ("glab mr merge '!4' --yes -R g/s/p", merge("4", "g/s/p", "gitlab")),
            ("glab mr accept 4 -m 'Merge 9' --when-pipeline-succeeds", merge("4", forge="gitlab", auto=True)),
            ("glab mr merge https://gitlab.com/g/s/p/-/merge_requests/4", merge("4", "g/s/p", "gitlab")),
            ("glab api -X POST projects/g%2Fs%2Fp/merge_requests/4/approve", approve("4", "g/s/p", "gitlab")),
            ("glab api --method PUT projects/:id/merge_requests/4/merge", merge("4", forge="gitlab")),
            ("glab mr merge 4 --auto-merge", merge("4", forge="gitlab", auto=True)),
            ("glab mr merge -m 5 4", merge("4", forge="gitlab")),
            ("glab mr merge --squash-message 5 4", merge("4", forge="gitlab")),
            ("glab mr approve -s 5 4", approve("4", forge="gitlab")),
            ("glab mr merge https://gitlab.com/g/p/-/merge_requests/4 -R a/b", merge("4", "g/p", "gitlab")),
            ("glab api projects/1/merge_requests/4/approve", []),
            ("glab api graphql -f query='mutation{mergePullRequest(input:{})}'", []),
        ))

    def test_a_gitlab_merge_that_waits(self):
        path = "projects/1/merge_requests/4/merge"
        waits, now = merge("4", forge="gitlab", auto=True), merge("4", forge="gitlab")
        self.check((
            (f"glab api -X PUT {path} -f merge_when_pipeline_succeeds=true", waits),
            (f"glab api -X PUT {path} -F auto_merge=true", waits),
            (f"glab api -X PUT '{path}?auto_merge=true'", waits),
            (f"glab api -X PUT {path} -F auto_merge=1", waits),
            (f"glab api -X PUT {path} --input - <<< '{{\"auto_merge\": true}}'", waits),
            (f"glab api -X PUT {path} --input - <<< '{{\"merge_when_pipeline_succeeds\": true}}'", waits),
            (f"glab api -X PUT {path} --input x.json -f auto_merge=true", waits),
            (f"glab api -X PUT {path} -f auto_merge=false", now),
            (f"glab api -X PUT {path} --input - <<< '{{\"auto_merge\": false}}'", now),
            # Only GitLab has these fields.
            ("gh api -X PUT repos/o/r/pulls/5/merge -f auto_merge=true", merge("5", "o/r")),
            ("glab api -X POST projects/1/merge_requests/4/approve -f auto_merge=true", approve("4", forge="gitlab")),
        ))

    def test_rest(self):
        self.check((
            ("gh api repos/o/r/pulls/5/reviews -f event=APPROVE -f body=ok", approve("5", "o/r")),
            ("gh api repos/o/r/pulls/5/reviews/77/events -F event=APPROVE", approve("5", "o/r")),
            ("gh api -XPUT /repos/{owner}/{repo}/pulls/5/merge", merge("5")),
            ("gh api --method put https://api.github.com/repos/o/r/pulls/5/merge", merge("5", "o/r")),
            ("gh api repos/o/r/pulls/5/reviews --input - <<'EOF'\n{\"event\": \"APPROVE\"}\nEOF", approve("5", "o/r")),
            ("echo '{\"event\":\"APPROVE\"}' | gh api repos/o/r/pulls/5/reviews --input -", approve("5", "o/r")),
            ("cat > r.json <<'EOF'\n{\"event\": \"APPROVE\"}\nEOF\ngh api repos/o/r/pulls/5/reviews --input=r.json",
             approve("5", "o/r")),
            ("gh api -X=PUT repos/o/r/pulls/5/merge", merge("5", "o/r")),
            ("gh api -X PUT https://ghe.example.com/api/v3/repos/o/r/pulls/5/merge", merge("5", "o/r")),
            ("gh api -H 'Accept: x' -X PUT repos/o/r/pulls/5/merge", merge("5", "o/r")),
            ("gh api -iXPUT repos/o/r/pulls/5/merge", merge("5", "o/r")),
            ("gh api 'repos/o/r/pulls/5/reviews?per_page=100' -f event=APPROVE", approve("5", "o/r")),
            # Reads whether the pull request is merged.
            ("gh api repos/o/r/pulls/5/merge", []),
            ("gh api repos/o/r/pulls/5/reviews", []),
            ("gh api -X GET repos/o/r/pulls/5/reviews -f event=APPROVE", []),
            ("gh api repos/o/r/pulls/5/reviews -f event=COMMENT -f body=APPROVE", []),
            ("gh api repos/o/r/pulls/5/reviews --input - <<'EOF'\n{\"event\": \"COMMENT\"}\nEOF", []),
            ("gh api -X POST 'repos/o/r/pulls/5/reviews?event=APPROVE'", []),
            ("gh api -X PUT repos/o/r/pulls/5/update-branch", []),
        ))

    def test_two_bodies_are_not_mixed_up(self):
        call = "gh api repos/o/r/pulls/%s/reviews --input - <<'EOF'\n{\"event\": \"%s\"}\nEOF\n"
        self.check((
            (call % (5, "COMMENT") + call % (6, "APPROVE"), []),
            (call % (5, "COMMENT") + "bash -c 'gh api repos/o/r/pulls/6/reviews --input r.json'", []),
            (call % (5, "APPROVE") + "gh api repos/o/r/pulls/6/reviews -f event=APPROVE",
             [approve("5", "o/r"), approve("6", "o/r")]),
            (call % (5, "APPROVE") + "convert --input x", approve("5", "o/r")),
            ("convert --input x; " + call % (5, "APPROVE"), approve("5", "o/r")),
            *(
                (call % (5, first) + "bash -c \"" + (call % (6, second)).replace('"', '\\"') + "\"", [])
                for first, second in (("COMMENT", "APPROVE"), ("APPROVE", "COMMENT"))
            ),
            # A body of another request.
            ("gh api -X POST repos/o/r/pulls/5/reviews; gh api repos/o/r/issues --input - <<< '{\"event\": \"APPROVE\"}'",
             []),
        ))

    def test_an_approval_elsewhere_in_the_call_is_not_the_body(self):
        reviews = "gh api repos/o/r/pulls/5/reviews"
        approval, changes = '{"event": "APPROVE"}', '{"event": "REQUEST_CHANGES", "body": "tests fail"}'
        write = "cat > %s <<'EOF'\n%s\nEOF\n"
        self.check((command, []) for command in (
            write % ("approve.json", approval) + write % ("changes.json", changes) + f"{reviews} --input changes.json",
            f"{reviews} --input - <<'EOF'\n{changes}\nEOF\n# template for later: {approval}",
            f"{reviews} --input review.json && echo '{approval}' > next.json",
            f"{reviews} --input review.json && echo '{approval}' > next.json && rm review.json",
            f"{reviews} --input - < review.json && echo '{approval}' > next.json && rm review.json",
            f"echo '{approval}' > next.json; {reviews} --input - < review.json",
            f"echo '{approval}' > next.json; cat review.json | {reviews} --input -",
            f"cat review.json |& {reviews} --input -; echo '{approval}' > next.json",
            f"ls review.json; {reviews} --input review.json && echo '{approval}' > next.json",
            f"echo '{approval}' > preview.json; {reviews} --input review.json",
            f"echo '{approval}' > review.json5; {reviews} --input review.json",
            f"{reviews} --input review.json -f event=APPROVE",
            f"echo '{approval}'; {reviews} --input",
            "gh api graphql --input - <<'EOF'\n{\"query\": \"mutation{addPullRequestReview(input:{event:COMMENT})}\"}\nEOF\n"
            "# event: APPROVE",
        ))

    def test_where_a_body_comes_from(self):
        reviews = "gh api repos/o/r/pulls/5/reviews"
        approval = '{"event": "APPROVE"}'
        write = f"cat > %s <<'EOF'\n{approval}\nEOF\n"
        self.check((command, approve("5", "o/r")) for command in (
            write % "./r.json" + f"cat r.json; {reviews} --input r.json && rm r.json",
            write % "r.json" + f"{reviews} --input ./r.json",
            write % "/tmp/r.json" + f"cd x; sudo {reviews} --input /tmp/r.json",
            'tmp=$(mktemp); ' + write % '"$tmp"' + f'{reviews} --input "$tmp"; rm "$tmp"',
            write % "r.json" + f"{reviews} --input - < r.json",
            write % "r.json" + f"cat r.json | {reviews} --input -",
            f"cat <<'EOF' | {reviews} --input -\n{approval}\nEOF",
            f"BODY='{approval}'; echo \"$BODY\" | {reviews} --input -",
            f"while read n; do {reviews} --input - <<< '{approval}'; done < list",
            f"cat README.md; {reviews} --input - <<< '{approval}'",
            f"bash -c \"{reviews} --input - <<< '{{\\\"event\\\": \\\"APPROVE\\\"}}'\"",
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
            ("gh api graphql -f query='mutation{enqueuePullRequest(input:{})}'", merge()),
            ("gh api https://ghe.example.com/api/graphql -f query='mutation{mergePullRequest(input:{})}'", merge()),
            ("gh api graphql -f query='mutation{addPullRequestReview(input:{event:APPROVE}) enablePullRequestAutoMerge(input:{})}'",
             [approve(), merge(auto=True)]),
            ("gh api graphql -f query='mutation{mergePullRequest(input:{}) addPullRequestReview(input:{event:APPROVE})}'",
             [merge(), approve()]),
            ("gh api graphql -f query='mutation{addPullRequestReview(input:{event:COMMENT}) mergePullRequest(input:{})}'",
             merge()),
            ("gh api graphql -f query='mutation{a:addPullRequestReview(input:{event:COMMENT}) b:addPullRequestReview(input:{event:APPROVE})}'",
             approve()),
            ("gh api graphql --input - <<'EOF'\n{\"query\": \"mutation{mergePullRequest(input:{})}\"}\nEOF", merge()),
            (
                "gh api graphql --input - <<'EOF'\n{\"query\": \"mutation($i:X!){addPullRequestReview(input:$i)}\","
                " \"variables\": {\"i\": {\"event\": \"APPROVE\"}}}\nEOF", approve(),
            ),
            (
                "gh api graphql --input - <<'EOF'\n{\"query\": \"mutation($i:X!){addPullRequestReview(input:$i)}\","
                " \"variables\": {\"i\": {\"event\": \"COMMENT\"}}}\nEOF", [],
            ),
            (
                "gh api graphql --input - <<'EOF'\n{\"query\": \"mutation($event:PullRequestReviewEvent!){addPullRequestReview(input:{event:$event})}\","
                " \"variables\": {\"event\": \"APPROVE\"}}\nEOF", approve(),
            ),
            (f"gh api graphql -f query='{REVIEW_MUTATION % '$e'}' -f id=PR_x -f e=COMMENT", []),
            ("gh api graphql -f query='mutation($i:X!){addPullRequestReview(input:$i)}' -f 'i[event]=COMMENT' -f x=APPROVE",
             []),
            ("gh api graphql --input - <<< '{\"query\": \"{search(query:\\\"mergePullRequest(\\\")}\"}'", []),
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
            "git merge main", "gh api", "glab mr view 4", "gh version; x api -X PUT projects/1/merge_requests/4/merge", "cat > x.sh <<'EOF'\ngh pr merge 5\nEOF", "gh pr merge 'x",
        ))

    def test_only_a_repository_and_a_number_are_returned(self):
        self.check((
            ("gh pr merge https://x:token@github.com/o/r/pull/5", merge("5", "o/r")),
            ("gh pr merge https://github.com/o/r/issues/5", merge()),
            ("gh pr merge 5 -R 'not a repository'", merge("5")),
            ("gh pr merge 5 -R 'release notes/v2'", merge("5")),
            ("glab mr merge 5 -R 'release notes/v2'", merge("5", forge="gitlab")),
            ("gh pr merge 0", merge()),
            ("gh pr merge 'https://github.com/o/r/pull/5?a=/b#c'", merge("5", "o/r")),
            # Words that urllib.parse.urlsplit does not accept.
            ("gh pr merge 'https://[x/o/r/pull/5'", merge("5", "o/r")),
            ("gh pr merge 5 -R 'https://a\u2100b/o/r'", merge("5", "o/r")),
            ("gh api -X PUT 'https://[x/repos/o/r/pulls/5/merge'", merge("5", "o/r")),
            ("glab api -X PUT projects/278964/merge_requests/4/merge", merge("4", forge="gitlab")),
        ))

    def test_a_long_document_is_read_in_linear_time(self):
        for text in ('"' + '\\"' * 200_000, '"""' * 200_001, "#" * 400_000, "event:" * 60_000, "a/merge_requests/1" * 20_000):
            with self.subTest(text=text[:8]):
                start = time.process_time()
                shell_actions(f"gh api graphql -f query='mutation {text}'; gh pr merge 'https://x/{text}'")
                self.assertLess(time.process_time() - start, 5)

    def test_many_commands_are_read_in_linear_time(self):
        for text in (
            "gh api graphql --input x; # mutation\n" * 20_000, "gh api repos/o/r/pulls/5/reviews --input x;" * 20_000,
            "gh api repos/o/r/pulls/5/reviews --input r.json " + "cat r.json " * 60_000,
            "<" * 300_000 + "gh api repos/o/r/pulls/5/reviews --input r.json",
            "xargs " * 100_000 + "gh", "watch " * 100_000 + "gh", "GH_REPO=o/r " * 50_000 + "gh",
        ):
            with self.subTest(text=text[:20]):
                start = time.process_time()
                self.assertEqual(shell_actions(text), [])
                self.assertLess(time.process_time() - start, 10)


class McpActionTest(unittest.TestCase):
    def test_github_target_spellings(self):
        target = {"repository_full_name": "acme/widget", "pr_number": 17}
        for arguments in (
            target,
            {"owner": "acme", "repo": "widget", "pr_number": "17"},
            {"repository_full_name": "acme/widget", "pull_number": 17},
            {**target, "owner": "Acme", "repo": "Widget", "pullNumber": "17", "pull_number": 17},
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(mcp_action("mcp__github__merge_pull_request", arguments), merge("17", "acme/widget"))
                self.assertEqual(
                    mcp_action("mcp__codex_apps__github__create_pull_request_review", {**arguments, "event": "APPROVE"}),
                    approve("17", "acme/widget"),
                )
        for event in ("COMMENT", "REQUEST_CHANGES", "", True, None):
            with self.subTest(event=event):
                self.assertIsNone(mcp_action("create_pull_request_review", {**target, "event": event}))

    def test_github_unknown_or_conflicting_targets(self):
        target = {"repository_full_name": "acme/widget", "pr_number": 17}
        for extra in (
            {"owner": "other", "repo": "widget"}, {"repo": "other"}, {"owner": True},
            {"repository_full_name": "acme/widget/private"}, {"repository_full_name": "acme/$REPO"},
            {"repository_full_name": ["acme/widget"]},
        ):
            with self.subTest(extra=extra):
                self.assertEqual(mcp_action("merge_pull_request", {**target, **extra}), merge("17"))
        for extra in (
            {"pull_number": "18"}, {"pullNumber": 18}, {"pull_number": True},
            *({"pr_number": value} for value in (True, False, 0, -1, 1.5, None, "017", "17x", "12345678901")),
        ):
            with self.subTest(extra=extra):
                self.assertEqual(mcp_action("merge_pull_request", {**target, **extra}), merge("", "acme/widget"))

    def test_gitlab_target_spellings(self):
        for arguments in (
            {"project_id": "acme/widget", "merge_request_iid": 17},
            {"projectId": "acme/widget", "mergeRequestIid": "17"},
            {"project_id": "acme/widget", "projectId": "acme/widget", "merge_request_iid": 17, "mergeRequestIid": "17"},
            {"project_id": "acme%2Fwidget", "projectId": "acme/widget", "merge_request_iid": 17, "mergeRequestIid": 17},
            {"projectId": "acme%2Fwidget", "mergeRequestIid": 17},
            {"project_id": "acme/widget", "projectId": "Acme/Widget", "merge_request_iid": 17},
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(
                    mcp_action("mcp__gitlab__merge_merge_request", arguments), merge("17", "acme/widget", "gitlab")
                )
                self.assertEqual(
                    mcp_action("mcp__gitlab__approve_merge_request", arguments),
                    approve("17", "acme/widget", "gitlab"),
                )

    def test_gitlab_unknown_or_conflicting_targets(self):
        for arguments, expected in (
            ({"project_id": "acme/widget", "projectId": "acme/other", "merge_request_iid": 17},
             merge("17", "", "gitlab")),
            ({"project_id": "acme/widget", "merge_request_iid": 17, "mergeRequestIid": 18},
             merge("", "acme/widget", "gitlab")),
            ({"project_id": "acme/widget", "projectId": "acme/other", "merge_request_iid": 17, "mergeRequestIid": 18},
             merge("", "", "gitlab")),
            ({"merge_request_iid": 17}, merge("17", "", "gitlab")),
            ({"project_id": "acme/widget"}, merge("", "acme/widget", "gitlab")),
            ({}, merge("", "", "gitlab")),
            ({"project_id": True, "merge_request_iid": 17}, merge("17", "", "gitlab")),
            ({"project_id": "acme/widget", "projectId": True, "merge_request_iid": 17}, merge("17", "", "gitlab")),
            ({"project_id": "acme/widget", "merge_request_iid": True}, merge("", "acme/widget", "gitlab")),
            ({"project_id": "acme/widget", "merge_request_iid": 17, "mergeRequestIid": True},
             merge("", "acme/widget", "gitlab")),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(mcp_action("mcp__gitlab__merge_merge_request", arguments), expected)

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
            ("mcp__github__create_pull_request_review", {**pull, "event": "APPROVE"}, approve("5", "o/r")),
            ("create_and_submit_pull_request_review", {**pull, "event": "approve"}, approve("5", "o/r")),
            ("submit_pending_pull_request_review", {**pull, "event": "APPROVE"}, approve("5", "o/r")),
            ("mcp__gitlab__approve_merge_request", {"projectId": "g%2Fp", "mergeRequestIid": "4"},
             approve("4", "g/p", "gitlab")),
            ("mcp__gitlab__merge_merge_request",
             {"project_id": "g/p", "merge_request_iid": 4, "merge_when_pipeline_succeeds": True},
             merge("4", "g/p", "gitlab", auto=True)),
            ("mcp__gitlab__merge_merge_request", {"project_id": "g/p", "merge_request_iid": 4, "auto_merge": True},
             merge("4", "g/p", "gitlab", auto=True)),
            ("mcp__gitlab__merge_merge_request", {"project_id": "g/p", "merge_request_iid": 4, "auto_merge": False},
             merge("4", "g/p", "gitlab")),
            ("mcp__gitlab__approve_merge_request", {"project_id": "g/p", "merge_request_iid": 4, "auto_merge": True},
             approve("4", "g/p", "gitlab")),
            ("mcp__gitlab__merge_merge_request", {"project_id": "https://[x/g/p", "merge_request_iid": 4},
             merge("4", "g/p", "gitlab")),
            ("mcp__github__merge_pull_request", {**pull, "auto_merge": True}, merge("5", "o/r")),
            ("mcp__github__merge_pull_request", {"owner": True, "repo": "r", "pullNumber": ["5"]}, merge()),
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
        calls = [event for event in self.store.load_events("s") if event.event_type == EventType.TOOL_CALL]
        self.assertEqual(
            [(item["event_id"], item["timestamp"]) for item in actions],
            [(event.event_id, event.timestamp) for event in calls],
        )
        self.assertTrue(stewardship.source.endswith(", shell and MCP tool calls"))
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
            self.shell("gh pr merge 3 || true"), self.shell("timeout 60 bash -c 'gh pr merge 3; date'"),
            self.shell("timeout 60 gh pr merge 3", 1), self.shell("xargs -a list gh pr merge", 1),
            self.shell("timeout 60 bash -c 'watch gh pr merge 3'"),
        )
        _, stewardship = self.review("s")
        self.assertEqual(
            [item["result"] for item in stewardship.facts["forge_actions"]],
            ["passed", "unknown", "unknown", "unknown", "failed", "unknown", "unknown"],
        )

    def test_which_calls_and_prompts_count(self):
        self.session(
            "s", "Ship it", "# Overview\n\nGenerate 0 to 3 hyperpersonalized suggestions",
            self.shell("gh pr merge 3"),
            ("apply_patch", {"command": "gh pr merge 4"}, 0),
        )
        self.event(
            "s", EventType.TOOL_CALL, 90, {"tool_name": "merge_pull_request", "tool_input": {"pullNumber": 6}},
        )
        _, stewardship = self.review("s")
        self.assertEqual(
            [(item["number"], item["turn"]) for item in stewardship.facts["forge_actions"]], [("3", 1), ("6", 1)],
        )

    def test_a_long_list_is_cut(self):
        self.session("s", "Ship it", *(self.shell(f"gh pr merge {number}") for number in range(1, 8)))
        report, _ = self.review("s")
        out = io.StringIO()
        format_text(report, out)
        self.assertIn("submitted: merge #1, merge #2, merge #3, merge #4, merge #5 (+2 more)\n", out.getvalue())
        self.assertIn("merge `#4`, merge `#5` +2 more", render_markdown(report))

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
