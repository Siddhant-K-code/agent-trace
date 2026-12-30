"""One GitHub run is evidence about its reported head, never a session verdict."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from agent_trace import pr_comment
from agent_trace.revision_evidence import read_github_run, revisions_for
from agent_trace.verification import verification_for

try:
    from test_verification import pair
except ImportError:
    from tests.test_verification import pair

URL = "https://github.com/Acme/Widget/actions/runs/345"
REMOTE = "git@github.com:acme/widget.git"
PROJECT = {"id": 12, "full_name": "Acme/Widget"}
COMMIT, TREE = "a" * 40, "b" * 40
BEFORE = dict(version=1, duration_ms=9, base=COMMIT, tree=TREE, files=[])
AFTER = dict(version=1, duration_ms=5, base=COMMIT, tree=TREE)


def read(**changes):
    raw = dict(id=345, run_attempt=2, event="pull_request", status="completed", conclusion="success",
               repository=PROJECT, head_repository=PROJECT, head_sha=COMMIT, head_commit=dict(id=COMMIT, tree_id=TREE))
    with patch.object(pr_comment, "_request_json", return_value={**raw, **changes}) as fetch:
        run = read_github_run(URL)
    fetch.assert_called_once()
    return run


def report(before=BEFORE, after=AFTER, *, run=None, remote=REMOTE, chain=True):
    events = pair(exit_code=0)
    for e, snapshot in zip(events, (before, after)):
        if snapshot is not None:
            e.data["code_state"] = snapshot
    facts = verification_for(events, [1, 2])
    return revisions_for(events, facts, chain_ok=chain, attribution={"git_repo": remote, "git_commit": COMMIT},
                         github_run=run)[1]


class RevisionEvidenceTests(unittest.TestCase):
    def test_read_one_fixed_origin_only(self):
        with patch.object(pr_comment, "_request_json", return_value={}) as fetch:
            for bad in (URL + "?foo=x", URL + "#ok", URL + "/job/1", URL.replace("Acme/Widget", "Acme/.."),
                        URL.replace("github.com", "github.com.example"), URL.replace("github", "t@github"),
                        URL.replace("https", "http"), URL[:-3] + "0", URL[:-3] + "01", URL[:-3] + "9007199254740992"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    read_github_run(bad)
            fetch.assert_not_called()
            with patch.dict(os.environ, GITHUB_TOKEN="abc"), self.assertRaises(ValueError):
                read_github_run(URL)
            fetch.assert_called_once_with("GET", "https://api.github.com/repos/Acme/Widget/actions/runs/345",
                                          "abc", platform="github")
            fetch.side_effect = pr_comment.PRCommentError("private diagnostic")
            with self.assertRaises(ValueError) as cm:
                read_github_run(URL)
            self.assertNotIn("private", str(cm.exception))

    def test_unusable_or_contradictory_github_response(self):
        for delta in (
            dict(repository={}), dict(id=1), dict(id=345.0), dict(run_attempt=True),
            dict(run_attempt=2**53), dict(head_sha=COMMIT[:8]), dict(head_sha="d" * 40),
            dict(head_commit=None), dict(head_commit=dict(id=COMMIT, tree_id="0" * 40)),
            dict(head_commit=dict(id=COMMIT, tree_id=COMMIT)), dict(head_repository=None),
            dict(repository=dict(PROJECT, id=True)), dict(head_repository=dict(PROJECT, id=54)),
            dict(head_repository=dict(PROJECT, full_name="Fork/Widget")), dict(event=None),
            dict(status="in_progress"), dict(status="done"), dict(conclusion=None),
        ):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                read(**delta)

    def test_only_the_reported_run_and_attempt(self):
        for end, expected in (("skipped", "inconclusive"), ("neutral", "inconclusive"), ("cancelled", "inconclusive"),
                              ("failure", "failure"), ("success", "success")):
            row = report(run=read(conclusion=end))
            self.assertEqual((row["state"], row["attempt"], row["ci"]), ("matched", 2, expected))
        self.assertEqual(report(run=read(event="schedule"))["event"], "other")
        self.assertEqual(report(run=read(status="queued", conclusion=None))["ci"], "pending")
        self.assertEqual(report(run=read(event="push"), remote="https://github.com/Acme/Widget")["event"], "push")

    def test_no_ids_without_a_clean_pair(self):
        run = read()
        for before, after, reason in (
            (None, None, "missing"), (BEFORE, None, "missing"),
            ({"version": 1, "unavailable": "timeout", "duration_ms": 1001}, None, "unavailable"),
            (dict(BEFORE, version=True), AFTER, "unavailable"), (AFTER, AFTER, "unavailable"),
            (BEFORE, {"unavailable": "timeout"}, "unavailable"),
            (BEFORE, dict(AFTER, unavailable="timeout"), "unavailable"),
            (BEFORE, dict(AFTER, duration_ms=False), "unavailable"),
            (BEFORE, dict(AFTER, files=None), "unavailable"),
            (BEFORE, dict(AFTER, tree=TREE[:8]), "unavailable"),
            (BEFORE, dict(AFTER, base="c" * 40), "changed"), (BEFORE, dict(AFTER, tree="c" * 40), "changed"),
            (dict(BEFORE, files=[{"path": "private"}]), AFTER, "dirty"),
            (BEFORE, dict(AFTER, files=[{}]), "dirty"),
            (dict(BEFORE, tree="c" * 40), dict(AFTER, tree="c" * 40), "different"),
            (dict(BEFORE, base="c" * 40), dict(AFTER, base="c" * 40), "different"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(report(before, after, run=run), {"state": reason})
        self.assertEqual(report(chain=False, run=run), {"state": "unverified"})
        for remote in ("https://x@github.com/acme/widget", "github.com/acme/widget", REMOTE + "/x", "", "unknown"):
            self.assertEqual(report(remote=remote, run=run), {"state": "different"})

    def test_closed_wire_examples(self):
        path = Path(__file__).parent / "fixtures" / "verification-revision.ndjson"
        examples = [json.loads(line)["data"]["verification_revision"]
                    for line in path.read_text(encoding="utf-8").splitlines()[1::2]]
        self.assertEqual(examples, [report(None, None), report(), report(run=read())])

    def test_only_the_paired_call_can_supply_a_snapshot(self):
        a, b = pair(exit_code=0), pair(1, exit_code=0)
        a[0].data["code_state"] = BEFORE
        b[1].data["code_state"] = AFTER
        events = a + b
        reports = revisions_for(events, verification_for(events, [1, 2, 3, 4]),
                                chain_ok=True, attribution={"git_repo": REMOTE}, github_run=read())
        self.assertEqual(reports, {1: {"state": "missing"}, 3: {"state": "missing"}})
