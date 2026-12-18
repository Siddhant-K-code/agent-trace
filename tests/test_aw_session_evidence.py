"""Round trips of original trajectory and attempt evidence, including missing evidence."""

import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
    from test_aw_session_harness import _attempt, _source
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401
    from tests.test_aw_session_harness import _attempt, _source

from agent_trace.aw_session_checkpoint import VALID, checkpoint_line, verify
from agent_trace.aw_session_evidence import source_evidence
from agent_trace.aw_session_export import canonical_json, session_to_aw_session
from agent_trace.jsonl_import import import_jsonl
from agent_trace.store import TraceStore


def _agent(index, kind, stamp, **data):
    return {
        "type": kind, "timestamp": stamp, "data": data,
        "provenance": {"component": "agent", "phase": "agent",
                       "path": "agent-session.jsonl", "index": index, "timestampMs": stamp},
    }


def _fixture():
    rows = _source(_attempt(1, 17), _attempt(2, 17), _attempt(3))
    # Two equal signatures, different class order, recorded time gaps.
    for i in (0, 1):
        for entry in (rows[0]["data"]["attemptResults"][i], rows[i+1]["data"]):
            entry["failureClasses"].insert(i, "watchdog")
    return [
        _agent(0, "session.init", 50),
        *rows[:2],
        _agent(1, "session.info", 130),
        _agent(2, "assistant.reasoning", 150, content="private reasoning"),
        _agent(3, "assistant.message", 180, content="first"),
        rows[2],
        _agent(4, "dynamicWorkflows.task_progress", 220, workflowName="private update"),
        _agent(5, "assistant.message", 230, content="second"),
        rows[3],
        _agent(6, "session.result", 400, status="success"),
    ]


def _file(rows):
    header = {"type": "session.format", "data": {"version": 1}, "provenance": {
        "component": "collector", "phase": "conclusion", "path": "usage/aw_session.jsonl", "index": 0,
    }}
    prefix = b"".join(canonical_json(r).encode() + b"\n" for r in [header, *rows])
    return prefix + checkpoint_line(prefix, len(rows)+1)


def _records(raw, *kinds):
    return [r for r in map(json.loads, raw.splitlines()) if not kinds or r["type"] in kinds]


class TestSourceObservations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _import(self, raw):
        path = self.root / "aw_session.jsonl"
        path.write_bytes(raw)
        store = TraceStore(tempfile.mkdtemp(dir=self.root), use_workspace_env=False)
        with contextlib.redirect_stderr(io.StringIO()):
            sid = import_jsonl(str(path), store=store)
        path.unlink()  # Re-export must work from the store alone.
        return store.load_events(sid)

    def _export(self, events):
        raw, summary = session_to_aw_session(events)
        self.assertEqual(verify(raw).state, VALID)
        self.assertEqual(summary.total, len(raw.splitlines()) - 1)
        return raw

    def test_projection_is_minimal_and_harness_is_source_ordered(self):
        rows = _fixture()
        events = self._import(_file(rows))
        output = self._export(events)
        for private in ("private reasoning", "private update"):
            self.assertNotIn(private, output.decode())
            self.assertNotIn(private, "".join(e.to_json() for e in events))
        trajectory, = _records(output, "trajectory.ir")
        kinds = [r["type"] for r in rows if r["provenance"]["component"] == "agent"]
        self.assertEqual(trajectory["data"], {
            "events": [{"index": i, "kind": k} for i, k in enumerate(kinds)],
        })
        self.assertEqual(_records(output, "harness.retry", "harness.attempt"),
                         [r for r in rows if r["provenance"]["component"] == "harness"])
        self.assertEqual([r["type"] for r in _records(output)[1:-2]], [
            "session.init", "harness.retry", "harness.attempt", "assistant.message",
            "harness.attempt", "assistant.message", "harness.attempt", "session.result",
        ])
        self.assertFalse(_records(output, "firewall.token_usage", "firewall.http_access"))

    def test_detection_has_its_own_indices_and_never_contributes_to_the_sequence(self):
        rows = _fixture()
        detection = _agent(0, "usage.report", 190, usage={"inputTokens": 5})
        detection["provenance"]["phase"] = "detection"
        rows.insert(6, detection)
        raw = self._export(self._import(_file(rows)))
        self.assertEqual(_records(raw, "usage.report")[0]["provenance"]["index"], 0)
        self.assertNotIn(b'"kind":"usage.report"', raw)
        again = self._export(self._import(raw))
        for kind in ("trajectory.ir", "harness.retry", "harness.attempt"):
            self.assertTrue(_records(raw, kind))
            self.assertEqual(_records(again, kind), _records(raw, kind))

    def test_integrity_check_uses_the_redacted_event(self):
        rows = _fixture()
        message = next(r for r in rows if r["type"] == "assistant.message")
        token = "ghp_" + "a1B2" * 9
        message["data"]["content"] = "example " + token
        events = self._import(_file(rows))
        raw = self._export(events)
        self.assertNotIn(token, "".join(e.to_json() for e in events))
        self.assertNotIn(token.encode(), raw)
        self.assertIn(b"[REDACTED:github-token]", raw)
        self.assertTrue(_records(raw, "harness.retry"))
        self.assertTrue(_records(raw, "trajectory.ir"))

    def test_edited_filtered_and_legacy_sessions_do_not_reuse_evidence(self):
        events = self._import(_file(_fixture()))
        edited = copy.deepcopy(events)
        edited[1].data["text"] = "edited"
        legacy = copy.deepcopy(events)
        del legacy[-1].data["aw_evidence"]
        tampered = copy.deepcopy(events)
        tampered[-1].data["aw_evidence"]["kinds"][0] = "user.message"
        for changed in (edited, events[:1] + events[2:], [*events, *events], legacy, tampered):
            self.assertFalse(_records(self._export(changed), "trajectory.ir", "harness.retry", "harness.attempt"))

    def test_explicit_rich_ir_is_never_overridden_with_an_approximation(self):
        rows = _fixture()
        rows.append(_agent(7, "trajectory.ir", 400, events=[{"index": 0, "kind": "tool_call", "ref": "private"}]))
        output = self._export(self._import(_file(rows)))
        self.assertNotIn(b"private", output)
        self.assertFalse(_records(output, "trajectory.ir"))
        self.assertTrue(_records(output, "harness.retry"))

    def test_no_partial_projection(self):
        rows = _fixture()
        incomplete = [r for r in rows if r["type"] != "session.info"]
        self.assertFalse(source_evidence(incomplete))
        inventory = {"type": "session.collection", "provenance": {"component": "collector", "phase": "conclusion"},
                     "data": {"sources": [{"component": "agent", "phase": "agent",
                                           "path": "agent-session.jsonl", "events": 8}]}}
        self.assertFalse(source_evidence(rows + [inventory]))
        self.assertFalse(source_evidence(rows + [dict(inventory, data={"sources": None})]))
        self.assertFalse(source_evidence(rows + [dict(inventory, type="session.collection_warning")]))
        self.assertNotIn("kinds", source_evidence([_agent(0, "unknown.private", 0)]))
        self.assertNotIn("kinds", source_evidence([_agent(i, "session.info", i) for i in range(5001)]))
        gap = _agent(7, "trajectory.ir", 400, events=[{"index": 1, "kind": "tool_call"}])
        self.assertNotIn("kinds", source_evidence(rows + [gap]))

    def test_observed_empty_trajectory_does_not_grade_synthetic_session_boundaries(self):
        for rows in (_source(_attempt(1)), _fixture() + [_agent(7, "trajectory.ir", 400, events=[])]):
            exported = self._export(self._import(_file(rows)))
            self.assertEqual(_records(exported, "trajectory.ir")[0]["data"], {"events": []})
            self.assertTrue(_records(exported, "harness.retry"))

    def test_collector_warnings_apply_to_their_source_only(self):
        rows = _fixture()
        prov = {"component": "collector", "phase": "conclusion", "path": "usage/aw_session.jsonl"}
        warning = {"type": "session.collection_warning", "provenance": dict(prov, index=1)}
        inventory = {"type": "session.collection", "provenance": dict(prov, index=2), "data": {
            "warnings": 1, "sources": [
                {"component": "agent", "phase": "agent", "path": "agent-session.jsonl", "events": 7},
                {"component": "harness", "phase": "agent", "path": "agent/harness_retry.json", "events": 4},
            ],
        }}
        for code, path, expected in (
            ("invalid_harness_retry", "threat-detection/detection_harness_retry.json", {"harness", "kinds"}),
            ("pi_harness_retries_incomplete", "agent-session.jsonl", {"harness"}),
            ("invalid_harness_retry", "agent/harness_retry.json", {"kinds"}),
            ("unreadable", "", set()),
        ):
            with self.subTest(path=path):
                item = dict(warning, data={"code": code, "path": path})
                self.assertEqual(set(source_evidence(rows + [item, inventory])), expected)
        self.assertFalse(source_evidence(rows + [inventory]))

    def test_matching_event_order_needs_no_additional_record(self):
        rows = [_agent(0, "session.init", 1), _agent(1, "session.result", 2)]
        self.assertFalse(_records(self._export(self._import(_file(rows))), "trajectory.ir"))

    @unittest.skipUnless(os.environ.get("GH_AW_BIN"), "set GH_AW_BIN to gh-aw v1.4.15")
    def test_upstream_grades_the_same_sequence_and_nonzero_retries(self):
        binary = Path(os.environ["GH_AW_BIN"]).resolve()
        (self.root / "grade.md").write_text("---\non: workflow_dispatch\n---\n# Offline\n", encoding="utf-8")

        def grade(name, content):
            result = json.loads(subprocess.check_output(
                [binary, "graders", "run", "grade.md", name], input=content, cwd=self.root, timeout=30,
            ))
            self.assertEqual(result["status"], "pass")
            return result["value"]

        original = _file(_fixture())
        exported = self._export(self._import(original))
        for name, expected in [
            ("event-entropy-rate", None), ("lempel-ziv-trajectory-complexity", None),
            ("retry-duration-overhead", 20), ("repeated-failure-signature-count", 1),
        ]:
            with self.subTest(name=name):
                value = grade(name, original)
                if expected is not None:
                    self.assertEqual(value, expected)
                self.assertEqual(grade(name, exported), value)
