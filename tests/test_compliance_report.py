"""Tests for the privacy-minimized compliance evidence crosswalk."""

from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace.cli import build_parser
from agent_trace.compliance_report import (
    ComplianceReportError,
    _atomic_write_private,
    _discover_snapshots,
    _load_approvals,
    _pdf_safe_text,
    _read_regular_file,
    build_compliance_report,
    cmd_compliance_report,
    compliance_report_to_sarif,
    format_compliance_pdf,
    load_framework_manifest,
    resolve_report_window,
)
from agent_trace.fileutil import trusted_symlink_target
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore


NOW = datetime(2026, 8, 16, tzinfo=timezone.utc)
SINCE = "1970-01-01T00:00:05Z"
UNTIL = "1970-01-01T00:01:00Z"


def _event(
    event_type: EventType,
    timestamp: float,
    event_id: str,
    *,
    parent_id: str = "",
    data: dict | None = None,
) -> TraceEvent:
    return TraceEvent(
        event_type=event_type,
        timestamp=timestamp,
        event_id=event_id,
        session_id="session",
        parent_id=parent_id,
        data=data or {},
    )


def _store(directory: str, *, started_at: float = 1, redact: bool = False) -> TraceStore:
    store = TraceStore(directory, use_workspace_env=False, redact=redact)
    store.create_session(SessionMeta(
        session_id="session",
        started_at=started_at,
        attribution={"actor_id": "private-person"},
    ))
    return store


def _append_call(
    store: TraceStore,
    timestamp: float,
    event_id: str,
    *,
    tool_name: str = "bash",
    arguments: dict | None = None,
    extra: dict | None = None,
) -> None:
    data = {"tool_name": tool_name, "arguments": arguments or {"command": "true"}}
    data.update(extra or {})
    store.append_event("session", _event(
        EventType.TOOL_CALL, timestamp, event_id, data=data,
    ))


def _report(store: TraceStore, framework: str = "owasp-agentic", **kwargs):
    return build_compliance_report(
        store, framework, since=SINCE, until=UNTIL,
        generated_at=NOW, **kwargs,
    )


class TestFrameworkManifests(unittest.TestCase):
    def test_bundled_manifests_have_current_identity_and_exact_owasp_titles(self):
        aicpa, _ = load_framework_manifest("aicpa-tsc")
        owasp, _ = load_framework_manifest("owasp-agentic")
        eu, _ = load_framework_manifest("eu-ai-act")
        self.assertEqual(aicpa["framework"]["id"], "aicpa-tsc")
        self.assertNotIn("cli_aliases", aicpa["framework"])
        self.assertEqual(
            [(item["id"], item["title"]) for item in owasp["controls"]],
            [
                ("ASI01", "Agent Goal Hijack"),
                ("ASI02", "Tool Misuse and Exploitation"),
                ("ASI03", "Identity and Privilege Abuse"),
                ("ASI04", "Agentic Supply Chain Vulnerabilities"),
                ("ASI05", "Unexpected Code Execution (RCE)"),
                ("ASI06", "Memory & Context Poisoning"),
                ("ASI07", "Insecure Inter-Agent Communication"),
                ("ASI08", "Cascading Failures"),
                ("ASI09", "Human-Agent Trust Exploitation"),
                ("ASI10", "Rogue Agents"),
            ],
        )
        self.assertEqual(owasp["framework"]["license"], "CC-BY-SA-4.0")
        self.assertEqual(eu["framework"]["source_as_of"], "2026-07-27")
        self.assertEqual(eu["framework"]["applicability_policy"], "not_assessed")

    def test_index_digests_match_all_packaged_manifests(self):
        root = Path(__file__).parents[1] / "src" / "agent_trace" / "frameworks"
        index = json.loads((root / "index.json").read_text())
        for entry in index["manifests"]:
            digest = hashlib.sha256((root / entry["file"]).read_bytes()).hexdigest()
            self.assertEqual(digest, entry["sha256"])
        self.assertTrue((root / "THIRD_PARTY_NOTICES.md").is_file())

    def test_local_manifest_rejects_bidi_and_symlink(self):
        manifest, _ = load_framework_manifest("owasp-agentic")
        manifest["controls"][0]["title"] = "safe\u202edanger"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ComplianceReportError, "Unicode"):
                load_framework_manifest("owasp-agentic", str(path))
            target = Path(directory) / "target.json"
            target.write_text("{}")
            link = Path(directory) / "link.json"
            link.symlink_to(target)
            with self.assertRaises(ComplianceReportError):
                load_framework_manifest("owasp-agentic", str(link))

    def test_local_manifest_rejects_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text('{"schema":"x","schema":"y"}')
            with self.assertRaisesRegex(ComplianceReportError, "duplicate"):
                load_framework_manifest("owasp-agentic", str(path))

    def test_index_validates_unselected_rows(self):
        valid_manifest = (
            Path(__file__).parents[1]
            / "src" / "agent_trace" / "frameworks" / "owasp-agentic.json"
        ).read_bytes()
        bad_index = {
            "schema": "agent-strace-compliance-manifest-index/v1",
            "index_version": "2026-08-16",
            "manifests": [
                {
                    "framework": "owasp-agentic",
                    "file": "owasp-agentic.json",
                    "mapping_version": "1.0.0",
                    "sha256": hashlib.sha256(valid_manifest).hexdigest(),
                },
                {
                    "framework": "bad",
                    "file": "../bad.json",
                    "mapping_version": "1.0.0",
                    "sha256": "0" * 64,
                },
            ],
        }

        def package(name):
            return json.dumps(bad_index).encode() if name == "index.json" else valid_manifest

        with patch("agent_trace.compliance_report._package_bytes", side_effect=package):
            with self.assertRaisesRegex(ComplianceReportError, "unsafe"):
                load_framework_manifest("owasp-agentic")


class TestWindowSnapshotAndCorrelation(unittest.TestCase):
    def test_window_requires_ordered_utc_and_bounds_duration(self):
        with self.assertRaisesRegex(ComplianceReportError, "UTC offset"):
            resolve_report_window("2026-01-01T00:00:00", None, now=NOW)
        with self.assertRaisesRegex(ComplianceReportError, "earlier"):
            resolve_report_window("2026-01-02", "2026-01-01", now=NOW)
        with self.assertRaisesRegex(ComplianceReportError, "range"):
            resolve_report_window("9" * 100 + "d", None, now=NOW)

    def test_event_time_selects_old_session_and_excludes_out_of_window_call(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory, started_at=0)
            _append_call(store, 10, "inside")
            _append_call(store, 100, "outside")
            report = _report(store)
            self.assertEqual(report["coverage"]["sessions"]["selected"], 1)
            self.assertEqual(report["coverage"]["tool_results"]["tool_calls"], 1)

    def test_cross_window_result_is_boundary_context_not_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 10, "call")
            store.append_event("session", _event(
                EventType.TOOL_RESULT, 70, "result", parent_id="call",
            ))
            report = _report(store)
            coverage = report["coverage"]["tool_results"]
            self.assertEqual(coverage["correlated_outcomes"], 0)
            self.assertEqual(coverage["boundary_context_outcomes"], 1)
            self.assertEqual(
                report["authorization_timeline"][0]["result_status"],
                "boundary_context_result",
            )

    def test_multiple_results_and_duplicate_ids_are_ambiguous(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 10, "same")
            store.append_event("session", _event(
                EventType.TOOL_RESULT, 11, "r1", parent_id="same",
            ))
            store.append_event("session", _event(
                EventType.TOOL_RESULT, 12, "r2", parent_id="same",
            ))
            _append_call(store, 70, "same")
            report = _report(store)
            quality = report["coverage"]["tool_results"]["correlation_quality"]
            self.assertGreater(quality["ambiguous_results"], 0)
            self.assertGreater(quality["duplicate_call_ids"], 0)

    def test_result_timestamp_before_call_is_not_correlated_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 20, "call")
            store.append_event("session", _event(
                EventType.TOOL_RESULT, 10, "result", parent_id="call",
            ))
            report = _report(store)
            coverage = report["coverage"]["tool_results"]
            self.assertEqual(coverage["correlated_outcomes"], 0)
            self.assertEqual(coverage["unobserved_outcomes"], 1)
            self.assertEqual(
                coverage["correlation_quality"]["before_call_results"], 1
            )

    def test_malformed_or_blank_stream_fails_complete_report(self):
        for suffix in (b"{bad}\n", b"\n"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as directory:
                store = _store(directory)
                _append_call(store, 10, "call")
                path = Path(directory) / "session" / "events.ndjson"
                path.write_bytes(path.read_bytes() + suffix)
                with self.assertRaises(ComplianceReportError):
                    _report(store)

    def test_integrity_empty_and_nonempty_first_hash_are_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            empty = _store(directory, started_at=10)
            report = _report(empty)
            self.assertEqual(report["coverage"]["integrity"]["empty"], 1)
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            path = Path(directory) / "session" / "events.ndjson"
            payload = json.loads(_event(EventType.USER_PROMPT, 10, "one").to_json())
            payload["prev_hash"] = "f" * 64
            path.write_text(json.dumps(payload, separators=(",", ":")) + "\n")
            report = _report(store)
            self.assertEqual(report["coverage"]["integrity"]["broken"], 1)

    def test_symlinked_event_stream_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            event_path = Path(directory) / "session" / "events.ndjson"
            target = Path(directory) / "outside"
            target.write_text("")
            event_path.unlink()
            event_path.symlink_to(target)
            with self.assertRaises(ComplianceReportError):
                _report(store)


class TestReadRegularFile(unittest.TestCase):
    """Run on Windows CI too: reads must return the exact bytes on disk."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _read(self, path: Path) -> bytes:
        return _read_regular_file(path, label="test file", max_bytes=1024)

    def test_crlf_and_ctrl_z_bytes_are_read_unchanged(self):
        raw = b'{"a":"one\x1atwo"}\r\n{"b":"three"}\r\n\x1a{"c":"four"}\r\n'
        path = self.root / "events.ndjson"
        path.write_bytes(raw)
        self.assertEqual(self._read(path), raw)

    def test_open_asks_for_binary_mode(self):
        path = self.root / "meta.json"
        path.write_bytes(b"{}")
        binary = 0x40000000
        real_open = os.open
        seen: list[int] = []

        def recording_open(name, flags, *args, **kwargs):
            seen.append(flags)
            return real_open(name, flags & ~binary, *args, **kwargs)

        with patch.object(os, "O_BINARY", binary, create=True), \
                patch("os.open", recording_open):
            self.assertEqual(self._read(path), b"{}")
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0] & binary)

    def test_symlink_is_refused(self):
        target = self.root / "target.json"
        target.write_bytes(b"{}")
        link = self.root / "link.json"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaisesRegex(ComplianceReportError, "could not be opened safely"):
            self._read(link)

    def test_reparse_point_is_refused(self):
        path = self.root / "meta.json"
        path.write_bytes(b"{}")
        real = os.lstat(path)
        reparse = SimpleNamespace(
            st_mode=real.st_mode, st_dev=real.st_dev, st_ino=real.st_ino,
            st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
        )
        with patch("os.lstat", return_value=reparse):
            with self.assertRaisesRegex(ComplianceReportError, "could not be opened safely"):
                self._read(path)

    def test_file_swapped_after_lstat_is_refused(self):
        path = self.root / "meta.json"
        path.write_bytes(b"{}")
        other = self.root / "other.json"
        other.write_bytes(b"[]")
        real_open = os.open

        def swapped_open(name, flags, *args, **kwargs):
            if Path(name) == path:
                name = other
            return real_open(name, flags, *args, **kwargs)

        with patch("os.open", swapped_open):
            with self.assertRaisesRegex(ComplianceReportError, "changed while it was read"):
                self._read(path)

    def test_directory_is_refused_before_open(self):
        with patch("os.open", side_effect=AssertionError("opened")):
            with self.assertRaisesRegex(ComplianceReportError, "must be a regular file"):
                self._read(self.root)


class TestJunctionsAreRefused(unittest.TestCase):
    """Run on Windows CI too: a junction is refused where a symlink is."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.store = _store(str(self.root / "store"))

    @staticmethod
    def _mark_reparse_point(*marked: Path):
        # Windows lstat reports a junction as a directory with this attribute.
        real_lstat = os.lstat
        names = {os.path.normcase(str(path)) for path in marked}

        def fake_lstat(path, *args, **kwargs):
            info = real_lstat(path, *args, **kwargs)
            if os.path.normcase(os.fspath(path)) not in names:
                return info
            return SimpleNamespace(
                st_mode=info.st_mode, st_dev=info.st_dev, st_ino=info.st_ino,
                st_size=info.st_size,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
            )

        return patch("os.lstat", fake_lstat)

    def _junction(self, link: Path, target: Path) -> None:
        if os.name != "nt":
            self.skipTest("directory junctions are Windows only")
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        # Remove the junction before the tree, so cleanup never follows it.
        self.addCleanup(os.rmdir, link)

    def test_plain_store_and_output_are_accepted(self):
        snapshots = _discover_snapshots([self.store])
        self.assertEqual([item[2].session_id for item in snapshots], ["session"])
        (self.root / "store" / ".approvals").mkdir()
        self.assertEqual(_load_approvals(self.store)[2], 0)
        output = self.root / "new" / "report.json"
        _atomic_write_private(output, b"report")
        self.assertEqual(output.read_bytes(), b"report")

    def test_reparse_point_store_is_refused(self):
        with self._mark_reparse_point(self.root / "store"):
            with self.assertRaisesRegex(
                ComplianceReportError, "trace store cannot be symlinked"
            ):
                _discover_snapshots([self.store])

    def test_reparse_point_above_store_is_followed_like_a_symlink(self):
        with self._mark_reparse_point(self.root):
            self.assertEqual(len(_discover_snapshots([self.store])), 1)

    def test_reparse_point_session_entry_is_refused(self):
        with self._mark_reparse_point(self.root / "store" / "session"):
            with self.assertRaisesRegex(
                ComplianceReportError, "trace store contains a symlinked entry"
            ):
                _discover_snapshots([self.store])

    def test_reparse_point_approval_directory_is_refused(self):
        approvals = self.root / "store" / ".approvals"
        approvals.mkdir()
        with self._mark_reparse_point(approvals):
            with self.assertRaisesRegex(
                ComplianceReportError, "approval storage is not a safe directory"
            ):
                _load_approvals(self.store)

    def test_reparse_point_approval_record_is_refused(self):
        approvals = self.root / "store" / ".approvals"
        approvals.mkdir()
        record = approvals / "request.json"
        record.write_bytes(b"{}")
        with self._mark_reparse_point(record):
            with self.assertRaisesRegex(
                ComplianceReportError, "approval storage contains a symlink"
            ):
                _load_approvals(self.store)

    def test_reparse_point_output_directory_is_refused(self):
        directory = self.root / "out"
        directory.mkdir()
        with self._mark_reparse_point(directory):
            with self.assertRaisesRegex(
                ComplianceReportError, "refusing a symlinked output path"
            ):
                _atomic_write_private(directory / "new" / "report.json", b"unsafe")
        self.assertFalse((directory / "new").exists())

    def test_reparse_point_output_file_is_refused(self):
        output = self.root / "report.json"
        output.write_bytes(b"safe")
        with self._mark_reparse_point(output):
            with self.assertRaisesRegex(
                ComplianceReportError, "output must be a non-symlinked regular file"
            ):
                _atomic_write_private(output, b"unsafe")
        self.assertEqual(output.read_bytes(), b"safe")

    def test_real_junction_store_is_refused(self):
        link = self.root / "linked-store"
        self._junction(link, self.root / "store")
        store = TraceStore(link, use_workspace_env=False, read_only=True)
        with self.assertRaisesRegex(ComplianceReportError, "trace store cannot be symlinked"):
            _discover_snapshots([store])

    def test_real_junction_session_is_refused(self):
        other = TraceStore(self.root / "elsewhere", use_workspace_env=False)
        other.create_session(SessionMeta(session_id="other", started_at=1))
        self._junction(self.root / "store" / "other", self.root / "elsewhere" / "other")
        with self.assertRaisesRegex(
            ComplianceReportError, "trace store contains a symlinked entry"
        ):
            _discover_snapshots([self.store])

    def test_real_junction_output_directory_is_refused(self):
        real = self.root / "real"
        real.mkdir()
        self._junction(self.root / "link", real)
        with self.assertRaisesRegex(ComplianceReportError, "refusing a symlinked output path"):
            _atomic_write_private(self.root / "link" / "report.json", b"unsafe")
        self.assertFalse((real / "report.json").exists())


class TestAuthorizationPrivacyAndDetectors(unittest.TestCase):
    def test_namespaced_authorization_digest_survives_store_redaction(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory, redact=True)
            authorization = {
                "schema": "agent-strace-authorization/v1",
                "decision": "allowed",
                "mode": "pre_action",
                "evaluated_at": 9.0,
                "policy_sha256": "sha256:" + "a" * 64,
                "rule_id": "allow-shell",
            }
            _append_call(store, 10, "call", extra={
                "agent_trace_authorization": authorization,
            })
            loaded = store.load_events("session")[0]
            self.assertEqual(
                loaded.data["agent_trace_authorization"]["policy_sha256"],
                authorization["policy_sha256"],
            )
            report = _report(store)
            evidence = report["authorization_timeline"][0]["authorization"]
            self.assertEqual(evidence["basis"], "recorded_event")
            self.assertTrue(evidence["pre_action_authorization_evidence"])
            self.assertEqual(evidence["policy_sha256"], authorization["policy_sha256"])
            self.assertNotIn("allow-shell", json.dumps(report))

    def test_retrospective_policy_has_safe_provenance_and_would_outcome(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 10, "call", arguments={"command": "danger"})
            policy = Path(directory) / "scope.json"
            policy.write_text(json.dumps({
                "schema": "agent-scope/v1",
                "commands": {"deny": ["danger"]},
            }))
            report = _report(store, policy_path=str(policy))
            context = report["authorization_timeline"][0]["authorization"]
            self.assertEqual(context["decision"], "would_deny")
            provenance = report["retrospective_policy"]["provenance"]
            self.assertEqual(provenance["schema"], "agent-scope/v1")
            self.assertNotIn(str(policy), json.dumps(report))
            self.assertNotIn("danger", json.dumps(provenance))

    def test_retrospective_policy_checks_each_file_of_a_patch(self):
        long_path = "/".join(["x"] * 2000)
        for path, decision in (("src/a.py", "would_allow"), (".env", "would_deny"), (long_path, "not_covered")):
            with self.subTest(decision=decision), tempfile.TemporaryDirectory() as directory:
                store = _store(directory)
                _append_call(store, 10, "call", tool_name="apply_patch", arguments={
                    "changes": {"src/b.py": {"update": {}}, path: {"update": {}}},
                })
                policy = Path(directory) / "scope.json"
                policy.write_text(json.dumps({"files": {"write": {"allow": ["src/**"], "deny": [".env"]}}}))
                context = _report(store, policy_path=str(policy))["authorization_timeline"][0]["authorization"]
                self.assertEqual(context["decision"], decision)

    def test_retrospective_policy_reads_a_patch_stored_as_text(self):
        patch_text = "*** Begin Patch\n*** Update File: {}\n@@\n-a\n+b\n*** End Patch"
        long_path = "/".join(["x"] * 200)
        for tool_name, arguments, decision, basis in (
            ("apply_patch", patch_text.format("src/a.py"), "would_allow", "evaluated_at_report_time"),
            ("apply_patch", patch_text.format(".env"), "would_deny", "evaluated_at_report_time"),
            ("apply_patch", patch_text.format(long_path), "not_covered", "observed_value_complexity_exceeded"),
            ("write", json.dumps({"file_path": ".env"}), "would_deny", "evaluated_at_report_time"),
            ("bash", "danger", "not_covered", "evaluated_at_report_time"),
        ):
            with self.subTest(arguments=arguments[:60]), tempfile.TemporaryDirectory() as directory:
                store = _store(directory)
                _append_call(store, 10, "call", tool_name=tool_name, arguments=arguments)
                policy = Path(directory) / "scope.json"
                policy.write_text(json.dumps({
                    "files": {"write": {"allow": ["src/**"], "deny": [".env"]}},
                    "commands": {"deny": ["danger"]},
                }))
                context = _report(store, policy_path=str(policy))["authorization_timeline"][0]["authorization"]
                self.assertEqual(context["decision"], decision)
                self.assertEqual(context["ordering"], basis)

    def test_policy_complexity_is_bounded_for_rules_and_observed_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(
                store, 10, "call", tool_name="read",
                arguments={"path": "/".join(["x"] * 2000 + [".env"])},
            )
            policy = Path(directory) / "scope.json"
            policy.write_text(json.dumps({"files": {"read": {"allow": ["**/z"]}}}))
            report = _report(store, policy_path=str(policy))
            auth = report["authorization_timeline"][0]["authorization"]
            self.assertEqual(auth["decision"], "not_covered")
            policy.write_text(json.dumps({
                "files": {"read": {"allow": ["**/**/**/z"]}},
            }))
            with self.assertRaisesRegex(ComplianceReportError, "recursive wildcard"):
                _report(store, policy_path=str(policy))

    def test_retrospective_policy_normalizes_untrusted_tool_shapes(self):
        for tool_name, arguments in ((7, {}), ("bash", [])):
            with self.subTest(tool_name=tool_name), tempfile.TemporaryDirectory() as directory:
                store = _store(directory)
                store.append_event("session", _event(
                    EventType.TOOL_CALL, 10, "call",
                    data={"tool_name": tool_name, "arguments": arguments},
                ))
                policy = Path(directory) / "scope.json"
                policy.write_text(json.dumps({"commands": {"deny": ["danger"]}}))
                report = _report(store, policy_path=str(policy))
                self.assertEqual(report["coverage"]["sessions"]["selected"], 1)
                self.assertEqual(
                    report["coverage"]["authorization"]["retrospective_policy"], 1
                )

    def test_approval_missing_required_fields_is_not_synthesized(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 10, "call")
            approvals = Path(directory) / ".approvals"
            approvals.mkdir()
            (approvals / "bad.json").write_text(json.dumps({
                "session_id": "session", "event_id": "call",
            }))
            report = _report(store)
            auth = report["coverage"]["authorization"]
            self.assertEqual(auth["linked_sensitive_approval_calls"], 0)
            self.assertEqual(auth["malformed_approval_records"], 1)

    def test_duplicate_approval_and_cross_session_duplicate_call_are_ambiguous(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 10, "same")
            _append_call(store, 70, "same")
            approvals = Path(directory) / ".approvals"
            approvals.mkdir()
            payload = {
                "request_id": "r1", "session_id": "session", "event_id": "same",
                "state": "approved", "created_at": 11.0, "decided_at": 12.0,
            }
            (approvals / "one.json").write_text(json.dumps(payload))
            report = _report(store)
            self.assertEqual(
                report["authorization_timeline"][0]["authorization"]["basis"],
                "ambiguous_record",
            )
            self.assertEqual(
                report["coverage"]["authorization"]["linked_sensitive_approval_calls"], 0
            )

    def test_denial_effective_time_not_sidecar_presence_controls_sequence(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 10, "one")
            _append_call(store, 20, "two")
            _append_call(store, 40, "three")
            approvals = Path(directory) / ".approvals"
            approvals.mkdir()
            (approvals / "deny.json").write_text(json.dumps({
                "request_id": "deny", "session_id": "session", "event_id": "one",
                "state": "denied", "created_at": 11.0, "decided_at": 30.0,
            }))
            report = _report(store)
            asi10 = next(item for item in report["controls"] if item["control_id"] == "ASI10")
            self.assertEqual(asi10["gap_count"], 1)

    def test_after_denial_uses_timestamps_not_append_order(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 40, "later-operation")
            _append_call(store, 10, "denied-operation", extra={
                "agent_trace_authorization": {
                    "schema": "agent-strace-authorization/v1",
                    "decision": "denied",
                    "mode": "pre_action",
                    "evaluated_at": 9.0,
                    "policy_sha256": "sha256:" + "b" * 64,
                    "rule_id": "deny-shell",
                },
            })
            report = _report(store)
            asi10 = next(item for item in report["controls"] if item["control_id"] == "ASI10")
            self.assertEqual(asi10["gap_count"], 1)

    def test_cascading_sequence_uses_timestamp_order(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 40, "continuation")
            _append_call(store, 20, "error-two")
            store.append_event("session", _event(
                EventType.ERROR, 21, "result-two", parent_id="error-two",
            ))
            _append_call(store, 10, "error-one")
            store.append_event("session", _event(
                EventType.ERROR, 11, "result-one", parent_id="error-one",
            ))
            report = _report(store)
            asi08 = next(item for item in report["controls"] if item["control_id"] == "ASI08")
            self.assertEqual(asi08["signal_count"], 1)

    def test_approval_with_no_matching_call_is_counted_unmatched(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 10, "call")
            approvals = Path(directory) / ".approvals"
            approvals.mkdir()
            (approvals / "orphan.json").write_text(json.dumps({
                "request_id": "orphan", "session_id": "session",
                "event_id": "does-not-exist", "state": "pending",
                "created_at": 11.0,
            }))
            report = _report(store)
            auth = report["coverage"]["authorization"]
            self.assertEqual(auth["unmatched_approval_records"], 1)
            self.assertEqual(auth["linked_sensitive_approval_calls"], 0)

    def test_trace_secrets_paths_urls_and_commands_never_emit(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory, redact=False)
            secret = "sk-" + "x" * 30
            command = f"curl https://secret.example/private -H 'Bearer {secret}'"
            _append_call(store, 10, "call", arguments={"command": command})
            rendered = json.dumps(_report(store))
            for forbidden in (secret, "secret.example", "/private", command, "private-person"):
                self.assertNotIn(forbidden, rendered)
            self.assertIn("Session-001", rendered)
            self.assertIn("Identity-001", rendered)


    def test_read_content_hash_is_not_a_secret_signal(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory, redact=True)
            _append_call(store, 10, "call", tool_name="Read", arguments={"file_path": "a.py"})
            store.append_event("session", _event(
                EventType.TOOL_RESULT, 11, "result", parent_id="call",
                data={"tool_name": "Read", "read": {"path": "a.py", "sha256": "ab" * 32}},
            ))
            privacy = _report(store)["coverage"]["privacy"]
            self.assertEqual(privacy["secret_or_redaction_signals"], 0)


PATCH_TEXT = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-a\n+b\n*** End Patch"
# (categories in coverage.authorization.by_category, timeline resource class).
# A call that is not sensitive has no timeline entry.
WRITE = (["change", "file-write", "sensitive"], "file")
SENSITIVE_READ = (["file-read", "sensitive"], "sensitive-file")
PLAIN_READ = (["file-read"], None)
EXECUTION = (["change", "code-execution", "sensitive"], "command")
GENERIC = (["generic"], None)


def _call_report(calls, framework: str = "owasp-agentic", *, policy: dict | None = None):
    """Return the report for one session that makes each (tool_name, arguments) call."""
    with tempfile.TemporaryDirectory() as directory:
        store = _store(directory)
        for index, (tool_name, arguments) in enumerate(calls):
            _append_call(store, 10 + index, f"call-{index}", tool_name=tool_name, arguments=arguments)
        kwargs = {}
        if policy is not None:
            path = Path(directory) / "scope.json"
            path.write_text(json.dumps(policy))
            kwargs["policy_path"] = str(path)
        return _report(store, framework, **kwargs)


def _classes(tool_name: str, arguments) -> tuple[list[str], str | None]:
    report = _call_report([(tool_name, arguments)])
    timeline = report["authorization_timeline"]
    return (
        sorted(report["coverage"]["authorization"]["by_category"]),
        timeline[0]["resource_class"] if timeline else None,
    )


class TestToolCallClasses(unittest.TestCase):
    """Edit, read and shell tools count as the shared helpers count them."""

    def assertClasses(self, calls, expected):
        for tool_name, arguments in calls:
            with self.subTest(tool_name=tool_name, arguments=str(arguments)[:60]):
                self.assertEqual(_classes(tool_name, arguments), expected)

    def test_claude_code_multiedit_and_notebookedit_are_file_writes(self):
        self.assertClasses([
            ("MultiEdit", {"file_path": "src/a.py", "edits": [{"old_string": "a", "new_string": "b"}]}),
            ("NotebookEdit", {"notebook_path": "nb.ipynb", "new_source": "print(1)"}),
        ], WRITE)

    def test_every_patch_tool_shape_is_a_file_write_and_not_code_execution(self):
        self.assertClasses([
            ("patch", {"patchText": PATCH_TEXT}),
            ("patch", PATCH_TEXT),
            # Already a write. Its command argument must not make it a shell call.
            ("apply_patch", {"command": ["apply_patch", PATCH_TEXT]}),
            ("apply_patch", PATCH_TEXT),
        ], WRITE)

    def test_gemini_write_file_and_replace_are_file_writes(self):
        self.assertClasses([
            ("write_file", {"file_path": "/repo/a.py", "content": "x"}),
            ("replace", {"file_path": "/repo/a.py", "old_string": "a", "new_string": "b"}),
        ], WRITE)

    def test_cursor_edit_file_and_other_edit_tools_are_file_writes(self):
        self.assertClasses([
            ("edit_file", {"target_file": "a.py", "code_edit": "x"}),
            ("delete_file", {"target_file": "a.py"}),
            ("search_replace", {"file_path": "a.py", "old_string": "a", "new_string": "b"}),
            ("write_to_file", {"path": "a.py", "content": "x"}),
            ("file_edit", {"path": "a.py"}),
            ("insert", {"path": "a.py", "insert_line": 1, "new_str": "x"}),
        ], WRITE)

    def test_str_replace_editor_create_is_a_write_and_view_is_a_read(self):
        for tool_name in ("str_replace_editor", "str_replace_based_edit_tool"):
            with self.subTest(tool_name=tool_name):
                self.assertEqual(
                    _classes(tool_name, {"command": "create", "path": "a.py", "file_text": "x"}), WRITE,
                )
                self.assertEqual(
                    _classes(tool_name, {"command": "str_replace", "path": "a.py", "old_str": "a", "new_str": "b"}),
                    WRITE,
                )
                # A view only reads: not a write, and not a command.
                self.assertEqual(_classes(tool_name, {"command": "view", "path": ".env"}), SENSITIVE_READ)
                self.assertEqual(_classes(tool_name, {"command": "view", "path": "src/a.py"}), PLAIN_READ)

    def test_mcp_tools_count_as_the_read_or_write_tool_they_name(self):
        self.assertClasses([
            ("mcp__filesystem__write_file", {"path": "a.py", "content": "x"}),
            ("mcp__filesystem__edit_file", {"path": "a.py", "edits": []}),
            ("mcp__x__apply_patch", {"input": PATCH_TEXT}),
        ], WRITE)
        self.assertClasses([
            ("mcp__filesystem__read_file", {"path": ".env"}),
            ("mcp__x__str_replace_editor", {"command": "view", "path": ".env"}),
            ("mcp__search__grep", {"pattern": "x", "path": ".env"}),
        ], SENSITIVE_READ)
        # A single-word name such as edit, a tool that names no file tool, and
        # a shell name, since an MCP tool starts no process the trace knows of.
        self.assertClasses([
            ("mcp__x__edit", {"path": "a.py"}),
            ("mcp__github__create_issue", {"title": "x"}),
            ("mcp__x__bash", {"command": "ls"}),
        ], GENERIC)

    def test_read_tools_find_a_sensitive_path_under_any_path_key(self):
        self.assertClasses([
            ("Read", {"filePath": "/repo/.env"}),
            ("read_file", {"absolute_path": "/repo/.env"}),
            ("read_file", {"target_file": ".env"}),
            ("open_file", {"path": ".env"}),
            ("view", {"file_path": "a.py", "path": ".env"}),
        ], SENSITIVE_READ)
        self.assertEqual(_classes("read_file", {"absolute_path": "/repo/src/a.py"}), PLAIN_READ)

    def test_a_process_environment_and_credential_caches_are_sensitive_reads(self):
        self.assertClasses([
            ("Read", {"file_path": "/proc/self/environ"}),
            ("Read", {"file_path": "/proc/4242/environ"}),
            ("read_file", {"absolute_path": "/repo/.envrc"}),
            ("Read", {"file_path": "/home/me/.aws/sso/cache/0a1b2c.json"}),
            ("Read", {"file_path": "/home/me/.azure/msal_token_cache.json"}),
        ], SENSITIVE_READ)
        self.assertEqual(_classes("Read", {"file_path": "/proc/4242/environment-x"}), PLAIN_READ)

    def test_shell_tools_are_code_execution_and_other_tools_are_not(self):
        self.assertClasses([
            ("exec_command", {"cmd": "ls"}),
            ("run_shell_command", {"command": "ls"}),
            ("run_terminal_cmd", {"command": "ls"}),
            ("powershell", {"command": "dir"}),
            ("local_shell", {"command": ["bash", "-lc", "ls"]}),
            ("container.exec", {"cmd": ["bash", "-lc", "ls"]}),
        ], EXECUTION)
        # A slash command's command argument runs no shell, and a tool that
        # neither edits nor runs a command stays generic.
        self.assertClasses([
            ("Skill", {"command": "/review"}),
            ("SlashCommand", {"command": "/review"}),
            ("TodoWrite", {"todos": [{"content": "x"}]}),
        ], GENERIC)

    def test_a_package_install_in_a_newly_counted_shell_tool_is_supply_chain_activity(self):
        report = _call_report([("run_shell_command", {"command": "pip install requests"})])
        asi04 = next(item for item in report["controls"] if item["control_id"] == "ASI04")
        self.assertEqual(asi04["status"], "evidence_observed")
        self.assertEqual(asi04["evidence_count"], 1)

    def test_new_classes_reach_sensitive_and_change_counts_without_emitting_values(self):
        report = _call_report([
            ("MultiEdit", {"file_path": "src/hidden_dir/a.py", "edits": []}),
            ("exec_command", {"cmd": "make hidden-target"}),
            ("read_file", {"absolute_path": "/home/someone/.env"}),
            ("TodoWrite", {"todos": [{"content": "x"}]}),
        ], "aicpa-tsc")
        by_category = report["coverage"]["authorization"]["by_category"]
        self.assertEqual(by_category["sensitive"]["uncovered"], 3)
        self.assertEqual(by_category["change"]["uncovered"], 2)
        self.assertEqual(by_category["generic"]["uncovered"], 1)
        self.assertEqual(
            [item["resource_class"] for item in report["authorization_timeline"]],
            ["file", "command", "sensitive-file"],
        )
        cc81 = next(item for item in report["controls"] if item["control_id"] == "CC8.1")
        self.assertEqual(cc81["evidence_count"], 2)
        rendered = json.dumps(report)
        for value in ("hidden_dir", "hidden-target", "/home/someone", ".env", "MultiEdit", "exec_command"):
            self.assertNotIn(value, rendered)

    def test_retrospective_policy_checks_an_mcp_write_as_the_tool_it_names(self):
        policy = {"files": {"write": {"allow": ["src/**"], "deny": [".env"]}}}
        for path, decision in (("src/a.py", "would_allow"), (".env", "would_deny")):
            with self.subTest(path=path):
                report = _call_report(
                    [("mcp__filesystem__write_file", {"path": path, "content": "x"})], policy=policy,
                )
                self.assertEqual(report["authorization_timeline"][0]["authorization"]["decision"], decision)

    def test_retrospective_policy_resolves_dots_in_paths(self):
        policy = {"files": {"read": {"allow": ["src/**"]}, "write": {"deny": ["/etc/**"]}}}
        # The timeline lists a read only when it reads a sensitive file.
        for tool_name, arguments, decision in (
            ("Read", {"file_path": "src/../../etc/x.pem"}, "would_deny"),
            ("Read", {"file_path": "./src/../x.pem"}, "would_deny"),
            ("Read", {"file_path": "src/./x.pem"}, "would_allow"),
            ("Write", {"file_path": "/w/../etc/hosts", "content": "x"}, "would_deny"),
            ("Write", {"file_path": "/w/etc/hosts", "content": "x"}, "would_allow"),
        ):
            with self.subTest(arguments=arguments):
                report = _call_report([(tool_name, arguments)], policy=policy)
                self.assertEqual(report["authorization_timeline"][0]["authorization"]["decision"], decision)

    _READ_AND_COMMAND_POLICY = {
        "files": {"read": {"allow": ["src/**"], "deny": [".env"]}},
        "commands": {"allow": ["pytest"], "deny": ["rm -rf"]},
    }

    def _authorization(self, tool_name, arguments):
        report = _call_report([(tool_name, arguments)], policy=self._READ_AND_COMMAND_POLICY)
        return report["authorization_timeline"][0]["authorization"]

    def test_retrospective_policy_checks_every_read_and_shell_tool(self):
        for tool_name, arguments, decision in (
            ("exec_command", {"cmd": "rm -rf build"}, "would_deny"),
            ("local_shell", {"command": ["bash", "-lc", "pytest -q"]}, "would_allow"),
            ("run_shell_command", {"command": "rm -rf build"}, "would_deny"),
            ("powershell", {"command": "pytest"}, "would_allow"),
            ("PowerShell", {"command": "rm -rf build"}, "would_deny"),
            ("read_file", {"absolute_path": "/repo/.env"}, "would_deny"),
            # The timeline lists sensitive calls only, such as a key file.
            ("open_file", {"path": "src/server.pem"}, "would_allow"),
            ("str_replace_editor", {"command": "view", "path": ".env"}, "would_deny"),
            ("mcp__filesystem__read_file", {"path": ".env"}, "would_deny"),
        ):
            with self.subTest(tool_name=tool_name, arguments=arguments):
                self.assertEqual(self._authorization(tool_name, arguments)["decision"], decision)

    def test_retrospective_policy_runs_no_command_for_an_mcp_tool(self):
        # The file-write category makes the call sensitive, so it is in the
        # timeline. Its command argument is not a shell command.
        authorization = self._authorization(
            "mcp__x__file_write", {"path": "a.txt", "command": "rm -rf build"},
        )
        self.assertEqual(authorization["decision"], "not_covered")

    def test_retrospective_policy_reads_a_search_pattern_of_grep_and_glob_only(self):
        # A call that names no path is not in the timeline, but the
        # coverage counts take its decision.
        for tool_name, arguments, would_deny in (
            ("Grep", {"pattern": ".env"}, 1),
            ("mcp__search__grep", {"pattern": ".env"}, 0),
            ("mcp__search__glob", {"pattern": ".env"}, 0),
        ):
            with self.subTest(tool_name=tool_name):
                report = _call_report([(tool_name, arguments)], policy=self._READ_AND_COMMAND_POLICY)
                self.assertEqual(report["coverage"]["authorization"]["retrospective_outcomes"],
                                 {"would_allow": 0, "would_deny": would_deny})

    def test_retrospective_policy_bounds_every_path_and_command_it_checks(self):
        long_path = "/".join(["x"] * 200 + [".env"])
        for tool_name, arguments in (
            ("read_file", {"target_file": long_path}),
            ("read_file", {"absolute_path": long_path}),
            ("exec_command", {"cmd": "x" * 9000}),
            ("shell", {"command": ["bash", "-lc", "x" * 9000]}),
        ):
            with self.subTest(tool_name=tool_name, arguments=str(arguments)[:40]):
                authorization = self._authorization(tool_name, arguments)
                self.assertEqual(authorization["decision"], "not_covered")
                self.assertEqual(authorization["ordering"], "observed_value_complexity_exceeded")


class TestFormatsOutputAndCLI(unittest.TestCase):
    def test_sarif_has_source_notices_and_stable_location_free_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 10, "call")
            report = _report(store)
            first = compliance_report_to_sarif(report)
            second = compliance_report_to_sarif(report)
            self.assertEqual(first, second)
            encoded = json.dumps(first)
            self.assertNotIn('"locations"', encoded)
            result = first["runs"][0]["results"][0]
            self.assertIn("partialFingerprints", result)
            notices = first["runs"][0]["properties"]["frameworkSourceAndNotices"]
            self.assertIn("license_scope", notices)
            self.assertIn("source_url", notices)

    def test_evidence_digest_is_generation_time_independent(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory)
            _append_call(store, 10, "call")
            one = build_compliance_report(
                store, "owasp-agentic", since=SINCE, until=UNTIL,
                generated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
            two = build_compliance_report(
                store, "owasp-agentic", since=SINCE, until=UNTIL,
                generated_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
            )
            self.assertEqual(one["evidence_digest"], two["evidence_digest"])
            self.assertNotEqual(one["report_digest"], two["report_digest"])

    def test_atomic_private_write_and_precommit_failure_preserves_target(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            path.write_bytes(b"old")
            _atomic_write_private(path, b"new")
            self.assertEqual(path.read_bytes(), b"new")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_bytes(b"old-again")
            with patch("agent_trace.compliance_report.os.chmod", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    _atomic_write_private(path, b"replacement")
            self.assertEqual(path.read_bytes(), b"old-again")

    def test_atomic_write_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.write_bytes(b"safe")
            link = Path(directory) / "report"
            link.symlink_to(target)
            with self.assertRaises(ComplianceReportError):
                _atomic_write_private(link, b"unsafe")
            self.assertEqual(target.read_bytes(), b"safe")

    def test_atomic_write_refuses_existing_child_below_symlink_ancestor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real = root / "real"
            child = real / "child"
            child.mkdir(parents=True)
            link = root / "link"
            link.symlink_to(real, target_is_directory=True)
            with self.assertRaises(ComplianceReportError):
                _atomic_write_private(link / "child" / "report.json", b"unsafe")
            self.assertFalse((child / "report.json").exists())

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "symlink"), "POSIX symlink resolution")
    def test_atomic_write_follows_only_trusted_parent_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(os.path.realpath(directory))
            real = root / "real"
            real.mkdir()
            (root / "other").mkdir()
            trusted_link = root / "trusted"
            trusted_link.symlink_to(real, target_is_directory=True)
            (real / "inner").symlink_to(root / "other", target_is_directory=True)
            info = os.lstat(trusted_link)
            trusted = {(info.st_dev, info.st_ino)}

            def is_trusted(link_stat, dir_stat):
                return (link_stat.st_dev, link_stat.st_ino) in trusted

            with patch("agent_trace.fileutil._trusts_root_owned_symlinks", return_value=True), \
                    patch("agent_trace.fileutil._symlink_is_trusted", side_effect=is_trusted):
                _atomic_write_private(trusted_link / "report.json", b"direct")
                _atomic_write_private(trusted_link / "made" / "report.json", b"made")
                with self.assertRaisesRegex(
                    ComplianceReportError, "refusing a symlinked output path"
                ):
                    _atomic_write_private(trusted_link / "inner" / "report.json", b"unsafe")
                with self.assertRaisesRegex(
                    ComplianceReportError, "output must be a non-symlinked regular file"
                ):
                    _atomic_write_private(trusted_link, b"unsafe")
            self.assertEqual((real / "report.json").read_bytes(), b"direct")
            self.assertEqual((real / "made" / "report.json").read_bytes(), b"made")
            self.assertFalse((root / "other" / "report.json").exists())

    def test_atomic_write_accepts_root_owned_tmp_on_macos(self):
        if sys.platform != "darwin" or trusted_symlink_target("/tmp") is None:
            self.skipTest("needs the root-owned /tmp symlink of macOS")
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            self.assertTrue(directory.startswith("/tmp/"))
            nested = Path(directory) / "new" / "report.json"
            _atomic_write_private(nested, b"nested")
            self.assertEqual(nested.read_bytes(), b"nested")
            self.assertEqual(nested.stat().st_mode & 0o777, 0o600)
            link = Path(directory) / "link"
            link.symlink_to(nested.parent, target_is_directory=True)
            with self.assertRaisesRegex(ComplianceReportError, "refusing a symlinked output path"):
                _atomic_write_private(link / "report.json", b"unsafe")
        direct = Path("/tmp") / f"agent-strace-test-{secrets.token_hex(8)}.json"
        try:
            _atomic_write_private(direct, b"direct")
            self.assertEqual(direct.read_bytes(), b"direct")
        finally:
            if direct.exists():
                direct.unlink()

    def test_pdf_dependency_error_is_actionable(self):
        real_import = __import__

        def blocked(name, *args, **kwargs):
            if name.startswith("reportlab"):
                raise ImportError("missing")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=blocked):
            with self.assertRaisesRegex(ComplianceReportError, r"agent-strace\[pdf\]"):
                format_compliance_pdf({})

    def test_pdf_safe_text_preserves_punctuation_and_escapes_japanese(self):
        self.assertEqual(_pdf_safe_text("AICPA – evidence"), "AICPA – evidence")
        self.assertEqual(_pdf_safe_text("証拠"), "\\u8A3C\\u62E0")

    def test_pdf_renders_with_supported_reportlab(self):
        try:
            import reportlab  # noqa: F401
        except ImportError:
            self.skipTest("optional ReportLab dependency is not installed")
        with tempfile.TemporaryDirectory() as directory:
            store = _store(directory, started_at=10)
            report = _report(store)
            rendered = format_compliance_pdf(report)
            self.assertTrue(rendered.startswith(b"%PDF-"))
            self.assertGreater(len(rendered), 1000)

    def test_cli_parser_has_bare_rescan_and_no_licensing_unsafe_alias(self):
        parser = build_parser()
        args = parser.parse_args([
            "compliance-report", "--framework", "aicpa-tsc", "--rescan",
        ])
        self.assertEqual(args.rescan, "installed")
        with self.assertRaises(SystemExit):
            parser.parse_args([
                "compliance-report", "--framework", "soc2",
            ])

    def test_cli_writes_authoritative_json(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.json"
            args = SimpleNamespace(
                trace_dir=str(Path(directory) / "traces"),
                framework="aicpa-tsc", since="1d", until=None,
                format="json", output=str(output), policy=None, rescan=None,
            )
            self.assertEqual(cmd_compliance_report(args), 0)
            self.assertEqual(json.loads(output.read_text())["schema"],
                             "agent-strace-compliance-report/v1")

    def _run_with_policy(self, directory: str, policy):
        output = Path(directory) / "report.json"
        args = SimpleNamespace(
            trace_dir=str(Path(directory) / "traces"),
            framework="aicpa-tsc", since="1d", until=None,
            format="json", output=str(output), policy=policy, rescan=None,
        )
        err = io.StringIO()
        with patch("sys.stderr", err):
            code = cmd_compliance_report(args)
        return code, err.getvalue(), output.exists()

    def test_cli_exits_2_for_a_policy_file_it_cannot_use(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = os.getcwd()
            os.chdir(directory)
            try:
                Path("dir.json").mkdir()
                Path("bad.json").write_text("{not json")
                Path("list.json").write_text("[]")
                Path("latin1.json").write_bytes(b'{"files": {"read": {"allow": ["\xe9"]}}}')
                for value, line in (
                    ("missing.json", "Error: policy file not found: missing.json\n"),
                    ("dir.json", "Error: policy file must be a regular file: dir.json\n"),
                    ("bad.json", "Error: policy file is not valid bounded JSON: bad.json\n"),
                    ("latin1.json", "Error: policy file must be UTF-8 JSON: latin1.json\n"),
                    ("list.json", "Error: policy file must contain an object: list.json\n"),
                    ("", "Error: --policy names no file\n"),
                ):
                    with self.subTest(value=value):
                        self.assertEqual(self._run_with_policy(directory, value), (2, line, False))
            finally:
                os.chdir(cwd)

    def test_cli_keeps_exit_1_for_policy_rules_with_the_wrong_shape(self):
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "shape.json"
            for rules, line in (
                ({"files": "nope"}, "Error: policy sections must be objects\n"),
                ({"files": {"read": {"allow": "src/**"}}}, "Error: policy rule lists must contain strings\n"),
            ):
                with self.subTest(rules=rules):
                    policy.write_text(json.dumps(rules))
                    self.assertEqual(self._run_with_policy(directory, str(policy)), (1, line, False))

    def test_cli_without_policy_uses_none(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self._run_with_policy(directory, None), (0, "", True))


if __name__ == "__main__":
    unittest.main()
