"""Main-agent retry evidence carried through gh-aw session imports."""

import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.aw_session_harness import harness_records


def _attempt(n, code=0):
    return {
        "attempt": n, "attemptId": f"harness:{n}", "exitCode": code,
        "failureClasses": ["server_error"] if code else [],
        "startedAt": n * 100, "finishedAt": n * 100 + 10,
        "outcome": "failure" if code else "success", "strategy": "restart",
    }


def _source(*attempts, startup=False):
    prov = {"component": "harness", "phase": "agent", "path": "agent/harness_retry.json"}
    data = {"attempts": len(attempts), "exitCode": 0, "attemptResults": list(attempts)}
    if startup:
        wrapper = dict(_attempt(1), attemptId="startup:1", startedAt=0, finishedAt=1000)
        data["startupAttemptResults"] = [wrapper]
        for row in attempts:
            row["startupAttemptId"] = wrapper["attemptId"]
    rows = [{"type": "harness.retry", "provenance": dict(prov, index=0), "data": data}]
    for layer, key in (("startup", "startupAttemptResults"), ("harness", "attemptResults")):
        for entry in data.get(key, []):
            rows.append({
                "type": "harness.attempt", "timestamp": entry["startedAt"],
                "provenance": dict(prov, index=len(rows), timestampMs=entry["startedAt"]),
                "data": dict(copy.deepcopy(entry), layer=layer),
            })
    return rows


class TestHarnessRecords(unittest.TestCase):
    def test_main_scope_and_observed_fields_only(self):
        expected = _source(_attempt(1), startup=True)
        observed = copy.deepcopy(expected)
        observed[0]["data"]["diagnostics"] = "private"
        observed[0]["data"]["attemptResults"][0]["command"] = "private"
        observed[1]["data"]["stderr"] = "private"
        observed[2]["provenance"]["native"] = "private"
        detection = _source(_attempt(1, 8), _attempt(2))
        for row in detection:
            row["provenance"]["phase"] = "detection"
        self.assertEqual(harness_records(detection), [])
        kept = harness_records([*observed, *detection, {"type": "engine.retry"}])
        self.assertEqual(kept, expected)
        self.assertEqual(harness_records(kept), expected)

    def test_retries_keep_process_intervals_and_failure_sets(self):
        rows = _source(_attempt(1, 17), _attempt(2, 17), _attempt(3), startup=True)
        for row in rows:
            row["provenance"]["path"] = "usage/agent/harness_retry.json"
        for i, attempt in enumerate(rows[0]["data"]["attemptResults"]):
            if i < 2:
                attempt["failureClasses"].insert(i, "watchdog")
            if i:
                attempt.update(strategy="resume", backoffMs=30, reason="server_error")
            rows[i + 2]["data"] = dict(attempt, layer="harness")
        self.assertEqual(harness_records(rows), rows)
        self.assertEqual(harness_records(rows[:1]), rows[:1])
        self.assertEqual(harness_records(rows[1:]), [])

    def test_only_the_observed_clocks_are_kept(self):
        summary = _source(_attempt(1, 8), _attempt(2))[:1]
        del summary[0]["data"]["attemptResults"][1]["finishedAt"]
        self.assertEqual(harness_records(summary), summary)

    def test_censored_attempt_and_unsealed_failure(self):
        records = _source(_attempt(1, 7), _attempt(2, 7))
        self.assertEqual(harness_records(records), [])
        records[0]["data"]["attemptResults"][1].update(exitCode=None, outcome="interrupted")
        records[2]["data"].update(exitCode=None, outcome="interrupted")
        self.assertEqual(harness_records(records), records)

    def test_startup_wrapper_must_cover_its_child(self):
        records = _source(_attempt(1, 7), startup=True)
        records[0]["data"]["attemptResults"][0]["attemptId"] = "startup:1:harness:1"
        records[2]["data"]["attemptId"] = "startup:1:harness:1"
        self.assertEqual(harness_records(records), records)
        records[0]["data"]["startupAttemptResults"][0]["finishedAt"] = 109
        self.assertEqual(harness_records(records[:1]), [])

    def test_conflicts_never_leave_a_gradeable_summary(self):
        source = _source(_attempt(1, 7), _attempt(2))
        for location, change in [
            ("data", {"exitCode": 8}), ("data", {"attempt": True}),
            ("data", {"exit_code": 9}), ("data", {"failureClasses": ["watchdog"]}),
            ("provenance", {"path": "../agent/harness_retry.json"}),
            ("provenance", {"attemptId": "harness:2"}), ("provenance", {"index": 0}),
            ("provenance", {"timestampMs": "private"}),
        ]:
            with self.subTest(change=change):
                records = copy.deepcopy(source)
                records[1][location].update(change)
                self.assertEqual(harness_records(records), [])
        for records in [source[:-1], source[::-1], source + source, [source[0], source[2]]]:
            self.assertEqual(harness_records(records), [])

    def test_invalid_or_unbounded_manifest_is_discarded_as_a_unit(self):
        for change in [
            {"failureClasses": ["private"]}, {"failureClasses": [{}]},
            {"failureClasses": ["watchdog"] * 17}, {"reason": "private"},
            {"attemptId": "user text"}, {"attempt": 2}, {"exitCode": True},
            {"outcome": "success"}, {"startedAt": -1}, {"finishedAt": 0},
            {"startedAt": "100"}, {"finishedAt": 201}, {"startedAt": 2**53},
            {"startupAttemptId": "startup:2"}, {"strategy": "private"},
        ]:
            with self.subTest(change=change):
                summary = _source(_attempt(1, 7), _attempt(2), startup=True)[:1]
                summary[0]["data"]["attemptResults"][0].update(change)
                self.assertEqual(harness_records(summary), [])
        at_limit = [_attempt(i, 8) for i in range(1, 101)] + [_attempt(101)]
        summary = _source(*at_limit)[:1]
        self.assertEqual(harness_records(summary), summary)
        extra = [_attempt(i, 8) for i in range(1, 102)] + [_attempt(102)]
        self.assertEqual(harness_records(_source(*extra)[:1]), [])
        for change in [{"attempts": True}, {"attempts": 0}, {"exitCode": None},
                       {"decisionResults": ["private"]}, {"attempt_results": []}, {"attemptResults": [{}]}]:
            summary = _source(_attempt(1))[:1]
            summary[0]["data"].update(change)
            self.assertEqual(harness_records(summary), [])
