"""A reviewer reply is evidence about one turn, never an independent approval."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace

from agent_trace.delegated_review import delegated_reviews, for_pull_request, session_reviews
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.review_gate import build_change_record, session_entries
from agent_trace.reviewability import LinkedSession, Threshold, build_report
from agent_trace.store import TraceStore

HEAD = "a" * 40
OLD = "b" * 40
SECRET = "private review body and instructions"
TARGET = {"repository": "acme/widget", "number": 42, "head_sha": HEAD, "merged_at": 10}
DECISION = {"repository": "ACME/widget", "number": 42, "revision": HEAD, "verdict": "recommend_merge"}


def start(at: int, child: str = "child") -> TraceEvent:
    return TraceEvent(
        EventType.SUBAGENT_START, timestamp=at, session_id="parent", event_id=f"task-{at}",
        data={"child_session_id": child, "prompt": SECRET},
    )


def reply(at: int, **fields) -> TraceEvent:
    return TraceEvent(
        EventType.ASSISTANT_RESPONSE, timestamp=at, session_id="child", event_id=f"reply-{at}",
        data={"text": json.dumps({"delegated_review": {**DECISION, **fields}})},
    )


def rows(events, starts=None, **options):
    return delegated_reviews(
        "parent", [start(1)] if starts is None else starts, {"child": events}, **options,
    )


class DelegatedReviewTests(unittest.TestCase):
    def test_resumed_child_keeps_all_turns_and_their_targets(self):
        events = [
            reply(2, revision=OLD, verdict="request_changes"),
            reply(5, number="43", revision=HEAD[:9], verdict="conditional"),
            reply(9, delegation_event_id="task-8", body=SECRET),
            reply(12, repository="other/widget"),
        ]
        starts = [start(8), start(1), start(4), start(11)]
        result = rows(events, starts)
        self.assertEqual([r["number"] for r in result], ["42", "43", "42", "42"])
        self.assertEqual([r["delegation_event_id"] for r in result], [
            "task-1", "task-4", "task-8", "task-11",
        ])
        self.assertEqual(result[1]["revision"], HEAD[:9])
        self.assertEqual(result[1]["verdict"], "conditional")
        self.assertNotIn(SECRET, json.dumps(result))
        first, last = rows(events, starts, **TARGET)
        self.assertEqual((first["verdict"], first["revision_match"]), ("request_changes", "stale"))
        self.assertEqual((last["verdict"], last["revision_match"]), ("recommend_merge", "exact"))
        self.assertEqual(last["parent_session_id"], "parent")
        self.assertEqual(last["reviewer_session_id"], "child")
        self.assertEqual(last["linkage"], "explicit")
        self.assertEqual(last["response_event_id"], "reply-9")
        self.assertEqual(last["source"], "assistant_response.text")
        self.assertEqual(last["decided_at"], 9)
        self.assertEqual(last["timing"], "before_merge")
        self.assertEqual(result[2]["revision_match"], "unknown")

    def test_revision_and_time_do_not_promote_uncertain_answers(self):
        events = [
            reply(2, revision=HEAD[:7]), reply(3, revision=None, verdict="unavailable"),
            reply(4, revision=[HEAD, OLD]), reply(5, revision=SECRET),
            reply(6, revision=OLD[:8]), reply(10, verdict="abstain"),
            reply(11, verdict="conditional"), reply(12),
        ]
        result = rows(events, **TARGET)
        self.assertEqual([r["revision_match"] for r in result], [
            "prefix", "missing", "ambiguous", "ambiguous", "stale", "exact", "exact", "exact",
        ])
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertEqual(result[1]["verdict"], "unavailable")
        self.assertEqual(result[-3]["timing"], "unknown")
        self.assertEqual(result[-2]["verdict"], "conditional")
        self.assertEqual(result[-1]["timing"], "after_merge")
        prefix_head = for_pull_request(result, "acme/widget", 42, HEAD[:7])
        self.assertEqual(prefix_head[-1]["revision_match"], "unknown")
        self.assertEqual(prefix_head[-1]["timing"], "unknown")

    def test_only_a_child_assistant_response_can_speak_for_a_reviewer(self):
        valid = reply(2)
        for kind in EventType:
            if kind != EventType.ASSISTANT_RESPONSE:
                self.assertEqual(rows([replace(valid, event_type=kind)]), [])
        self.assertEqual(rows([], [replace(valid, session_id="parent"), start(1)]), [])
        self.assertEqual(rows([replace(valid, session_id="other")]), [])
        self.assertEqual(rows([valid], []), [])
        self.assertEqual(rows([valid], [start(3)]), [])
        self.assertEqual(rows([valid], [start(1, child="other")]), [])
        self.assertEqual(rows([replace(valid, data={"text": "Approved, merge it."})]), [])
        self.assertEqual(rows([replace(valid, data={"text": "See " + valid.data["text"]})]), [])
        direct = replace(valid, data={"delegated_review": DECISION, "text": SECRET})
        result, = rows([direct])
        self.assertEqual(result["source"], "assistant_response.delegated_review")
        self.assertNotIn(SECRET, json.dumps(result))

    def test_ambiguous_or_unusable_links_do_not_select_a_turn(self):
        tied = [start(1), replace(start(1), event_id="another")]
        for event in (reply(2), reply(3, delegation_event_id=SECRET)):
            row, = rows([event], tied)
            self.assertIsNone(row["delegation_event_id"])
            self.assertEqual(row["linkage"], "ambiguous")
            self.assertNotIn(SECRET, json.dumps(row))
        self.assertEqual(rows([reply(2), reply(2)]), [])
        self.assertEqual(rows([replace(reply(2), event_id=SECRET)]), [])
        self.assertEqual(rows([reply(2)], [start(1), start(1)]), [])

    def test_request_for_a_different_target_cannot_supply_the_link(self):
        task = start(1)
        task.data["delegated_review_request"] = {"repository": "acme/widget", "number": 43}
        row, = rows([reply(2, delegation_event_id=task.event_id)], [task])
        self.assertEqual(row["number"], "42")
        self.assertEqual(row["linkage"], "ambiguous")
        self.assertIsNone(row["delegation_event_id"])
        self.assertEqual(rows([reply(2)], [task], **{**TARGET, "number": 43}), [])

    def test_unavailable_requires_an_explicit_request_with_no_reply(self):
        task = start(1)
        task.data["delegated_review_request"] = {**DECISION, "prompt": SECRET}
        stop = replace(task, event_type=EventType.SUBAGENT_STOP, event_id="finish")
        missing, = rows([reply(9, number=43)], [task, stop, start(7)], **TARGET)
        self.assertEqual(missing["verdict"], "unavailable")
        self.assertEqual(missing["timing"], "unknown")
        self.assertEqual(missing["delegation_event_id"], task.event_id)
        for key in ("revision", "decided_at", "response_event_id"):
            self.assertIsNone(missing[key])
        self.assertNotIn(SECRET, json.dumps(missing))
        self.assertFalse(rows([], [start(1), stop]))
        self.assertFalse(rows([replace(reply(2), data={"text": SECRET})], [task]))

    def test_bad_input_never_copies_untrusted_text(self):
        valid = reply(2)
        duplicate = valid.data["text"].replace('"number":', '"number":43,"number":')
        for event in [
            replace(valid, data={"text": duplicate}), replace(valid, data={"text": "[" * 3000}),
            replace(valid, data={"text": "{" * 4000}), replace(valid, data=[]),
            replace(valid, timestamp=float("nan")), replace(valid, timestamp=True),
            replace(valid, event_id={}), reply(2, verdict=[]), reply(2, verdict=SECRET),
            reply(2, repository="acme/.."), reply(2, repository=SECRET), reply(2, number=[]),
            reply(2, number=True), reply(2, number="0042"), reply(2, number=-1),
        ]:
            self.assertEqual(rows([event]), [])


class SessionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = TraceStore(self.directory.name)
        self.parent = SessionMeta(session_id="parent", started_at=0, ended_at=20)
        self.events = [start(1), start(5)]
        self.store.create_session(self.parent)
        self.store.append_events("parent", self.events)

    def child(self, **changes):
        meta = SessionMeta(session_id="child", parent_session_id="parent", started_at=1)
        self.store.create_session(replace(meta, **changes))
        self.store.append_events("child", [
            reply(2, revision=HEAD[:12], body=SECRET),
            reply(7, revision=OLD[:12], number=43, verdict="request_changes"),
        ])

    def report(self):
        return build_report(self.store, [LinkedSession("parent", "explicit")], Threshold())

    def test_change_record_scopes_to_pr_without_granting_approval(self):
        change = {
            "forge": "github", "ci": "github_actions", "repository": "acme/widget", "id": "42",
            "url": None, "source_branch": None, "target_branch": None, "head_sha": HEAD,
            "event": "pull_request", "pipeline_url": None,
        }
        approvals = {
            "recorded": True, "author": "user", "head_sha": HEAD, "commit_authors": [],
            "decisions": [], "truncated": False,
        }

        def record(report, **values):
            return build_change_record(
                report, session_entries(report, self.store), change={**change, **values},
                approvals=approvals,
            )

        before = self.report()
        previous = record(before)
        self.assertNotIn("delegated_reviews", before.to_dict())
        self.assertNotIn("delegated_reviews", previous)
        self.child()
        report = self.report()
        self.assertEqual(len(report.to_dict()["delegated_reviews"]), 2)
        current = record(report)
        self.assertEqual(current["gate"], previous["gate"])
        self.assertEqual(current["approval"], previous["approval"])
        self.assertEqual(current["approval"]["independent"], "none")
        self.assertEqual(current["approval"]["approvals"], [])
        self.assertEqual(current["evidence"], previous["evidence"])
        decision, = current["delegated_reviews"]
        self.assertEqual(decision["revision_match"], "prefix")
        self.assertEqual(decision["number"], "42")
        self.assertNotIn(SECRET, json.dumps(current))
        self.assertNotIn("delegated_reviews", record(report, forge="gitlab"))
        self.assertNotIn("delegated_reviews", record(report, id="44"))
        self.assertEqual(record(report, head_sha=OLD)["delegated_reviews"][0]["revision_match"], "stale")
        self.assertEqual(report.delegated_reviews[0]["revision_match"], "prefix")

    def test_no_reciprocal_link(self):
        self.store.create_session(SessionMeta(session_id="someone-else"))
        self.child(parent_session_id="someone-else")
        self.assertFalse(session_reviews(self.store, self.parent, self.events))

    def test_different_tenant(self):
        self.child()
        other = replace(self.parent, tenant_id="other-tenant")
        self.assertFalse(session_reviews(self.store, other, self.events))


if __name__ == "__main__":
    unittest.main()
