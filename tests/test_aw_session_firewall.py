"""Local firewall grades use the protected source streams before import."""

import copy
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
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.aw_session_checkpoint import checkpoint_line
from agent_trace.aw_session_firewall import _summary, grade_firewall

TOKEN = "token-accounting-coverage"
NETWORK = "network-denial-count"
PROXY = "sandbox/firewall/logs/api-proxy-logs/token-usage.jsonl"
AUDIT = "sandbox/firewall/logs/audit.jsonl"


def _record(kind, index, data, path):
    return {"type": kind, "data": data, "provenance": {
        "component": "firewall", "phase": "agent", "path": path, "index": index,
    }}


def _usage(i, request_id, **usage):
    return _record("firewall.token_usage", i, {"requestId": request_id, "usage": usage}, PROXY)


def _audit(i, decision, **extra):
    return _record("firewall.http_access", i, dict(extra, decision=decision), AUDIT)


def _collector(kind, index, **data):
    return {"type": kind, "data": data, "provenance": {
        "component": "collector", "phase": "conclusion", "path": "usage/aw_session.jsonl", "index": index,
    }}


def _inventory(rows):
    sources = {}
    for row in rows:
        p = row["provenance"]
        key = (p["component"], p["phase"], p["path"])
        sources.setdefault(key, set()).add(p["index"])
    return [dict(component=c, phase=p, path=k, events=len(v)) for (c, p, k), v in sources.items()]


def _file(rows, *, inventory=None, warnings=(), checkpoint=True):
    records = [_collector("session.format", 0, version=1), *rows]
    for i, path in enumerate(warnings, 1):
        records.append(_collector("session.collection_warning", i, code="malformed_json", path=path))
    if inventory is not False:
        records.append(_collector(
            "session.collection", 1 + len(warnings), warnings=len(warnings),
            sources=_inventory(rows) if inventory is None else inventory,
            untimedEvents=len(rows), absentComponents=[],
        ))
    body = b"".join(json.dumps(r, sort_keys=True, separators=(",", ":")).encode() + b"\n" for r in records)
    return body + checkpoint_line(body, len(records)) if checkpoint else body


def _grades(rows, **options):
    return grade_firewall(_file(rows, **options))["recomputed"]


def _mixed():
    return [_usage(0, "one", inputTokens=0, outputTokens=0), _usage(1, "two", inputTokens=4),
            _audit(0, "TCP_TUNNEL", status=403), _audit(1, "TCP_DENIED", status=403),
            _audit(2, "NONE_NONE")]


class TestFirewallGrades(unittest.TestCase):
    def test_missing_output_stays_in_population_and_http_status_is_not_a_decision(self):
        result = _grades(_mixed())
        self.assertEqual(result[TOKEN], {
            "status": "pass", "value": 0.5,
            "counts": {"coveredRequests": 1, "recordedRequests": 2, "duplicateRows": 0, "unidentifiedRows": 0},
        })
        self.assertEqual(result[NETWORK], {
            "status": "pass", "value": 1,
            "counts": {"allowedRecords": 1, "deniedRecords": 1, "ignoredRecords": 1},
        })

    def test_partial_coverage_never_displays_as_complete_or_zero(self):
        grades = _grades(_mixed())
        for covered, expected in ((0, "0.00%"), (1, "<0.01%"), (20000, ">99.99%"), (20001, "100.00%")):
            grades[TOKEN]["counts"].update(coveredRequests=covered, recordedRequests=20001)
            grades[TOKEN]["value"] = covered / 20001
            self.assertIn(f" {expected} ({covered}/20001 requests)", _summary({"recomputed": grades}))

    def test_base_counts_only_no_alias_or_cache_fallback(self):
        for count in (-1, 1.5, 2**53, True, "3", None):
            with self.subTest(count=count):
                row = _usage(0, "a", inputTokens=count, input_tokens=3, outputTokens=1)
                self.assertEqual(_grades([row])[TOKEN]["value"], 0)
        row = _usage(0, "a", inputTokens=3.0, outputTokens=5, cacheReadInputTokens=99)
        for marker, value in ((["inputTokens"], 0), (["outputTokens"], 0), (["cacheReadInputTokens"], 1),
                              ([], 1), ("invalid", 0)):
            row["data"]["usage"]["overflowedTokens"] = marker
            self.assertEqual(_grades([row])[TOKEN]["value"], value)

    def test_unknown_identity_cannot_shrink_the_denominator(self):
        for identity in ("", "  ", " x", "x\ufeff", "x***x", "[REDACTED:github-token]", None, [], 7):
            with self.subTest(identity=identity):
                result = _grades(_mixed() + [_usage(2, identity)])
                self.assertIsNone(result[TOKEN]["value"])
                self.assertEqual(result[NETWORK]["value"], 1)

    def test_proxy_mirrors_and_conflicts_are_checked_before_deduplication(self):
        rows = _mixed()
        mirror = _usage(0, "one", inputTokens=0, outputTokens=0, cacheReadInputTokens=1)
        mirror["provenance"]["path"] = PROXY.replace("/logs/", "/audit/")
        result = _grades(rows + [mirror])[TOKEN]
        self.assertEqual(result["value"], 0.5)
        self.assertEqual(result["counts"]["duplicateRows"], 1)
        mirror["data"]["usage"]["outputTokens"] = 1
        self.assertIsNone(_grades(rows + [mirror])[TOKEN]["value"])

    def test_denials_count_indexes_and_compare_full_rows_before_discarding_hosts(self):
        one = _audit(0, "TCP_DENIED", host="first.invalid")
        two = _audit(1, "TCP_DENIED", host="first.invalid")
        self.assertEqual(_grades([one, one, two])[NETWORK]["value"], 2)
        for different in (_audit(0, "TCP_DENIED", host="other.invalid"),
                          _audit(0, "TCP_DENIED", host="first.invalid", status=500)):
            self.assertIsNone(_grades([one, different])[NETWORK]["value"])
        self.assertIsNone(_grades([_audit(0, "TCP_DENIED", status=1),
                                   _audit(0, "TCP_DENIED", status=True)])[NETWORK]["value"])

    def test_numeric_spellings_at_one_coordinate_are_the_same_observation(self):
        rows = [_audit(0, "TCP_TUNNEL", status=200), _audit(0, "TCP_TUNNEL", status=200.0),
                _usage(0, "one", inputTokens=3, outputTokens=0),
                _usage(0, "one", inputTokens=3.0, outputTokens=0.0)]
        grades = _grades(rows)
        self.assertEqual(grades[NETWORK]["counts"]["allowedRecords"], 1)
        self.assertEqual(grades[TOKEN]["value"], 1)
        self.assertEqual(grades[TOKEN]["counts"]["duplicateRows"], 1)
        self.assertIsNone(_grades([_audit(0, "TCP_DENIED", status=-0.0),
                                   _audit(0, "TCP_DENIED", status=0)])[NETWORK]["value"])

    def test_only_recognized_decisions_can_establish_zero(self):
        for tag in ("TCP_TUNNEL", "TCP_MISS", "TCP_HIT", "TCP_MEM_HIT",
                    "TCP_REFRESH_HIT", "TCP_REFRESH_MODIFIED"):
            self.assertEqual(_grades([_audit(0, tag), _audit(1, "NONE")])[NETWORK]["value"], 0)
        for rows in ([], [_audit(0, "NONE_NONE")], [_audit(0, "TCP_DENIED"), _audit(1, "unknown")]):
            self.assertIsNone(_grades(rows)[NETWORK]["value"])
        other = _audit(0, "TCP_TUNNEL")
        other["provenance"]["path"] = AUDIT.replace("/logs/", "/audit/")
        self.assertEqual(_grades([other])[NETWORK]["value"], 0)
        self.assertIsNone(_grades([other, _audit(0, "TCP_DENIED")])[NETWORK]["value"])

    def test_network_reasons_follow_gh_aw_with_collector_inventory(self):
        other = _audit(0, "TCP_TUNNEL")
        other["provenance"]["path"] = AUDIT.replace("/logs/", "/audit/")
        for rows, reason in (
            ([], "missing_access"),
            ([_audit(0, "unknown")], "unrecognized_decision"),
            ([_audit(0, "NONE")], "no_decisions"),
            ([_audit(0, "TCP_DENIED"), other], "multiple_streams"),
            ([_audit(0, "TCP_DENIED"), _audit(0, "TCP_HIT")], "inconsistent_capture"),
            ([_record("firewall.event", 0, {}, AUDIT)], "malformed_audit"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(_grades(rows)[NETWORK]["reason"], reason)

    def test_require_original_inventory_and_checkpoint_before_scoring(self):
        rows = _mixed()
        survivors = [rows[0], rows[2]]
        for options in ({"inventory": _inventory(rows)}, {"inventory": False}, {"inventory": []},
                        {"checkpoint": False}):
            for grade in _grades(survivors, **options).values():
                self.assertEqual(grade["status"], "unavailable")
                self.assertIsNone(grade["value"])
                self.assertNotIn("counts", grade)
        # A freshly recounted file can be internally consistent. It cannot prove origin.
        self.assertEqual(_grades(survivors)[TOKEN]["value"], 1)
        self.assertEqual(_grades(survivors)[NETWORK]["value"], 0)

    def test_source_specific_warning_gap_and_unexpected_record(self):
        for path, key, other in ((PROXY, TOKEN, NETWORK), (AUDIT, NETWORK, TOKEN)):
            for warning in (path, path.replace("/logs/", "/audit/")):
                results = _grades(_mixed(), warnings=[warning])
                self.assertIsNone(results[key]["value"])
                self.assertEqual(results[other]["status"], "pass")
            rows = _mixed()
            counts = _inventory(rows)
            duplicate = next(p for p in counts if p["path"] == path)
            self.assertIsNone(_grades(rows, inventory=counts + [duplicate])[key]["value"])
            row = next(r for r in rows if r["provenance"]["path"] == path)
            row["provenance"]["index"] = 5
            self.assertIsNone(_grades(rows)[key]["value"])
            row["provenance"]["index"] = 0
            row["type"] = "firewall.event"
            self.assertIsNone(_grades(rows)[key]["value"])

    def test_unscoped_and_directory_warnings_do_not_silently_disappear(self):
        for warning in ("", ".", "sandbox/firewall/logs/", "./sandbox//firewall", "sandbox\\firewall",
                        "***", "[REDACTED:secret]", "sandbox/firewall/logs/***", "C:/tmp/" + PROXY):
            with self.subTest(warning=warning):
                for grade in _grades(_mixed(), warnings=[warning]).values():
                    self.assertIsNone(grade["value"])

    def test_collector_indexes_cannot_hide_a_missing_warning(self):
        rows = _mixed()
        warning = _collector("session.collection_warning", 1, code="malformed_json", path="other.jsonl")
        for second in (warning, _collector("routing.observation", 2, outcome="success")):
            summary = _collector("session.collection", 3, sources=_inventory(rows),
                                 warnings=2 if second is warning else 1, absentComponents=[], untimedEvents=len(rows))
            grades = _grades([*rows, warning, second, summary], inventory=False)
            if second is warning:
                self.assertTrue(all(g["reason"] == "invalid_inventory" for g in grades.values()))
            else:
                self.assertEqual(grades, _grades(rows))

    def test_persisted_warnings_count_unless_already_reported_by_collector(self):
        rows = _mixed()
        path = "threat-detection/session.jsonl"
        warning = _record("session.collection_warning", 0, {"path": path, "code": "malformed_json"}, path)
        warning["provenance"].update(component="detection", phase="detection")
        sources = _inventory([*rows, warning])
        summary = _collector("session.collection", 1, sources=sources, warnings=1,
                             absentComponents=[], untimedEvents=len(rows) + 1)
        self.assertEqual(_grades([*rows, warning, summary], inventory=False), _grades(rows))
        self.assertEqual(_grades([*rows, warning], warnings=[path]), _grades(rows))
        warning["data"]["line"] = 2
        self.assertTrue(all(g["value"] is None for g in _grades([*rows, warning], warnings=[path]).values()))
        warning["data"]["path"] = AUDIT
        grades = _grades([*rows, warning, summary], inventory=False)
        self.assertIsNone(grades[NETWORK]["value"])
        self.assertEqual(grades[TOKEN], _grades(rows)[TOKEN])

    def test_cannot_silently_repair_a_malformed_collector_inventory(self):
        rows = _mixed()
        prefix = _file(rows, inventory=False, checkpoint=False)
        for override in ({"warnings": 1}, {"absentComponents": ["firewall"]},
                         {"untimedEvents": False}, {"sources": _inventory(rows) + [{"path": AUDIT}]}):
            data = dict(sources=_inventory(rows), warnings=0, absentComponents=[], untimedEvents=len(rows))
            data.update(override)
            record = _collector("session.collection", 1, **data)
            body = prefix + json.dumps(record).encode() + b"\n"
            grades = grade_firewall(body + checkpoint_line(body, len(rows)+2))["recomputed"]
            self.assertTrue(all(g["reason"] == "invalid_inventory" for g in grades.values()))

    def test_ignore_detection_local_reports_and_nonprotected_sources(self):
        rows = _mixed()
        other = copy.deepcopy(rows)
        for row in other:
            row["provenance"]["phase"] = "detection"
        other[0]["data"]["usage"]["outputTokens"] = 999
        extra = _record("usage.report", 0, rows[0]["data"], "agent-strace/events.ndjson")
        extra["provenance"]["component"] = "agent"
        self.assertEqual(_grades(rows + other + [extra], warnings=["threat-detection/" + AUDIT]), _grades(rows))
        for row in rows:
            row["provenance"]["path"] = "local/" + row["provenance"]["path"]
        for grade in _grades(rows + [extra]).values():
            self.assertIsNone(grade["value"])

    @unittest.skipUnless(os.environ.get("GH_AW_BIN"), "set GH_AW_BIN to gh-aw v1.4.15")
    def test_pinned_gh_aw_grades_same_bytes_and_counts(self):
        binary = Path(os.environ["GH_AW_BIN"]).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "grade.md").write_text("---\non: workflow_dispatch\n---\n# Offline\n", encoding="utf-8")
            other = _audit(0, "TCP_TUNNEL")
            other["provenance"]["path"] = AUDIT.replace("/logs/", "/audit/")
            for raw in (_file(_mixed()), _file(_mixed()[:1] + [_audit(0, "TCP_TUNNEL")]),
                        _file([]), _file([_audit(0, "NONE")]), _file([_audit(0, "unknown")]),
                        _file([_audit(0, "TCP_DENIED"), other]), _file([_record("firewall.event", 0, {}, AUDIT)]),
                        _file([_audit(0, "TCP_DENIED"), _audit(0, "TCP_HIT")]),
                        _file(_mixed(), warnings=[AUDIT]),
                        _file(_mixed()[:-1], inventory=_inventory(_mixed()))):
                for name, result in grade_firewall(raw)["recomputed"].items():
                    expected = json.loads(subprocess.check_output(
                        [binary, "graders", "run", "grade.md", name], input=raw, cwd=tmp, timeout=30,
                    ))
                    self.assertEqual(expected["implementation"]["version"], 3)
                    self.assertEqual((result["status"], result["value"]), (expected["status"], expected["value"]))
                    if result["value"] is not None:
                        self.assertEqual(result["counts"], expected["diagnostics"])
                    elif name == NETWORK:
                        self.assertEqual(result["reason"], expected["diagnostics"]["reason"])
