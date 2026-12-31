"""A standalone report is a closed JSON object and never creates a trace."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import http.client
from http.server import HTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

try:
    import _no_telemetry  # noqa: F401
except ImportError:
    from tests import _no_telemetry  # noqa: F401

from agent_trace import evidence_contract
from agent_trace.models import SessionMeta
from agent_trace.server import _make_handler
from agent_trace.store import TraceStore


SID = "ev1_" + "a1" * 16
OTHER = "ev1_" + "b2" * 16
PATH = "/evidence/" + SID
SUMMARY = {
    "version": 1, "chain_ok": True, "ended": True,
    "gaps": 0, "errors": 0, "unclassified": 0,
    "passed": 3, "failed": 2, "unknown": 1, "matched_retries": 2,
    "later_edits": 1, "clean_retries": 1, "clean_passes": 2, "stale_passes": 1,
}


def report(**changes):
    return {"session_id": SID, "upload_tier": "evidence-only", "evidence": {**SUMMARY, **changes}}


class TestEvidenceContract(unittest.TestCase):
    def test_exact_fields_and_types(self):
        valid = evidence_contract.valid_envelope
        self.assertTrue(valid(report()))
        for name in report():
            body = report()
            del body[name]
            self.assertFalse(valid(body))
        for name in SUMMARY:
            body = report()
            del body["evidence"][name]
            self.assertFalse(valid(body))
        for invalid in (
            None, [], {}, dict(report(), extra="text"), dict(report(), evidence=[]),
            dict(report(), upload_tier="metadata"), report(extra="text"),
            report(version=True), report(version=1.0), report(version=2),
            report(chain_ok=1), report(ended=0),
        ):
            self.assertFalse(valid(invalid))
        for sid in (None, 123, "", "normal-session", SID.upper(), SID[:-1], SID + "0", SID + "\n", "../" + SID):
            self.assertFalse(valid(dict(report(), session_id=sid)))
        for value in (True, None, -1, 50_001, 0.0, "1", [], {}):
            self.assertFalse(valid(report(gaps=value)))

    def test_counter_bounds(self):
        valid = evidence_contract.valid_envelope
        self.assertTrue(valid(report(unknown=49_995, gaps=50_000)))
        self.assertTrue(valid(report(chain_ok=False, clean_retries=0, clean_passes=0)))
        for changes in (
            dict(unknown=49_996), dict(matched_retries=3), dict(failed=1), dict(passed=1, clean_passes=1),
            dict(later_edits=3, stale_passes=3), dict(stale_passes=0), dict(clean_retries=3, clean_passes=3),
            dict(clean_passes=0), dict(clean_passes=4), dict(stale_passes=4), dict(chain_ok=False),
            dict(clean_passes=3), dict(stale_passes=3),
        ):
            with self.subTest(changes=changes):
                self.assertFalse(valid(report(**changes)))


class TestEvidenceServer(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = TraceStore(root.name, use_workspace_env=False)
        self.path = Path(root.name) / f".{SID}.json"
        self.httpd = self.serve()

    def serve(self):
        handler = _make_handler(self.store, threading.Lock(), auth_key="test-key")
        server = HTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    def request(self, path, status, data=None, **headers):
        conn = http.client.HTTPConnection(*self.httpd.server_address, timeout=5)
        try:
            headers = {"Authorization": "Bearer test-key", "Agent-Strace-Contract": "1",
                       "Content-Type": "application/json", **headers}
            if data is not None and not isinstance(data, bytes):
                data = json.dumps(data).encode()
            conn.request("GET" if data is None else "POST", path, data, headers)
            response = conn.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, raw)
            result = json.loads(raw)
            if status >= 400:
                self.assertNotIn(b"private-value", raw)
                self.assertEqual(result["error"]["request_id"], response.getheader("X-Request-Id"))
            return result
        finally:
            conn.close()

    def test_shared_fixture_on_a_keyless_loopback_collector(self):
        self.httpd.RequestHandlerClass._auth_key = ""
        raw = (Path(__file__).parent / "fixtures" / "evidence-only.json").read_bytes()
        expected = json.loads(raw)
        sid = expected["session_id"]
        self.assertEqual(self.request("/evidence", 200, raw, Authorization=""),
                         {"session_id": sid, "status": "ok"})
        self.assertEqual(self.request("/evidence/" + sid, 200, Authorization=""), expected)
        self.request("/evidence/" + sid, 403, Authorization="", Host="remote.invalid")

    def test_isolated_storage_retry_and_conflict(self):
        self.request(PATH, 404)
        ok = {"session_id": SID, "status": "ok"}
        self.assertEqual(self.request("/evidence", 200, report()), ok)
        self.assertEqual(self.request(PATH, 200), report())
        self.assertEqual(json.loads(self.path.read_bytes()), report())
        if os.name != "nt":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        retry = json.dumps(report(), sort_keys=True, indent=2).encode()
        self.assertEqual(self.request("/evidence", 200, retry), ok)
        self.request("/evidence", 409, report(ended=False))
        self.assertEqual(self.request(PATH, 200), report())
        self.request(PATH[:-1], 400)
        self.request("/evidence/" + OTHER, 404)
        self.assertEqual(self.request("/sessions", 200), [])
        self.request("/sessions/" + SID, 404)
        self.request("/sessions/" + SID + "/events", 404)
        self.assertEqual(self.store.list_sessions_strict(), [])
        self.assertFalse((self.store.base_dir / SID).exists())

    def test_interrupted_write_leaves_no_partial_record_and_can_retry(self):
        with mock.patch("agent_trace.server.os.link", side_effect=OSError("private-value")):
            self.request("/evidence", 500, report())
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.store.base_dir.glob("*" + SID + "*")), [])
        self.request("/evidence", 200, report())
        self.assertEqual(self.request(PATH, 200), report())

    def test_concurrent_collectors_preserve_the_first_complete_report(self):
        # Independent handlers sharing a store, even without its advisory lock.
        second = self.serve()
        rendezvous = threading.Barrier(2)
        link = os.link

        def publish(src, dst):
            rendezvous.wait(timeout=5)
            link(src, dst)

        def upload(server, data):
            conn = http.client.HTTPConnection(*server.server_address, timeout=10)
            try:
                conn.request("POST", "/evidence", json.dumps(data).encode(),
                             {"Authorization": "Bearer test-key", "Content-Type": "application/json"})
                response = conn.getresponse()
                response.read()
                return response.status, data
            finally:
                conn.close()

        with mock.patch.object(self.store, "write_lock", side_effect=threading.Lock), \
                mock.patch("agent_trace.server.os.link", side_effect=publish), \
                ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(upload, self.httpd, report()), pool.submit(upload, second, report(ended=False))]
            outcomes = [f.result() for f in futures]
        self.assertCountEqual([status for status, _ in outcomes], [200, 409])
        self.assertEqual(self.request(PATH, 200), dict(outcomes)[200])

    def test_auth_and_origin_before_read_and_write(self):
        self.request("/evidence", 401, report(), Authorization="")
        self.request("/evidence", 403, report(), Origin="https://example.org")
        self.assertFalse(self.path.exists())
        self.request("/evidence", 200, report())
        self.request(PATH, 401, Authorization="Bearer other")
        self.request("/evidence/" + OTHER, 401, Authorization="")

    def test_access_log_excludes_report_id_and_invalid_values(self):
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.request("/evidence", 400, report(command="private-value"))
            self.request(PATH, 404)
            self.request("/evidence/private-value", 400)
            self.request("http://collector.invalid" + PATH, 404)
        self.assertIn("/evidence", errors.getvalue())
        self.assertNotIn(SID, errors.getvalue())
        self.assertNotIn("private-value", errors.getvalue())

    def test_caps_and_invalid_reports_leave_no_record(self):
        raw = json.dumps(report()).encode()
        for malformed in (
            raw + raw, b"\xff", raw[:-2], report(command="private-value"),
            dict(report(), prompt="private-value"), raw.replace(b'"gaps": 0', b'"gaps": -0'),
            b'{"session_id":"private-value",' + raw[1:],
            raw.replace(b'"passed":', b'"passed":"private-value","passed":'),
        ):
            self.request("/evidence", 400, malformed)
        self.request("/evidence", 413, raw.ljust(4097))
        self.httpd.RequestHandlerClass._max_body_bytes = len(raw) - 1
        self.request("/evidence", 413, raw)
        self.assertFalse(self.path.exists())

    def test_unrelated_legacy_evidence_extensions_are_accepted(self):
        for i, value in enumerate(("legacy", {}, {"version": 1, "note": "legacy"})):
            session = {"session_id": f"ordinary{i}", "evidence": value}
            self.request("/sessions", 200, session)
            event = {**session, "event_type": "tool_call", "event_id": "one", "timestamp": 123, "data": {}}
            answer = self.request("/events", 200, event)
            self.assertEqual((answer["accepted"], answer["errors"]), (1, 0))

    def test_no_mixing_with_old_session_or_regular_writes(self):
        event = {"session_id": SID, "event_type": "tool_call", "data": {"command": "private-value"}}
        for obj in ({"session_id": SID}, {"session_id": "session", "upload_tier": "evidence-only"},
                    {"session_id": "session", "evidence": SUMMARY}):
            self.request("/sessions", 400, obj)
            answer = self.request("/events", 202, {**event, **obj})
            self.assertEqual((answer["accepted"], answer["errors"]), (0, 1))
        self.assertEqual(self.store.list_sessions(), [])
        self.store.create_session(SessionMeta(session_id=SID))
        self.request("/evidence", 409, report())
        self.request(PATH, 404)

    def test_recheck_stored_shape_and_id_before_returning(self):
        for data in (dict(report(), session_id=OTHER), report(command="private-value")):
            self.path.write_text(json.dumps(data))
            self.request(PATH, 500)
            self.request("/evidence", 500, report())
            self.assertEqual(json.loads(self.path.read_bytes()), data)

    @unittest.skipIf(os.name == "nt", "creating symlinks requires privileges on Windows")
    def test_refuse_symlinked_report(self):
        self.path.symlink_to("private-value")
        self.request(PATH, 500)
        self.request("/evidence", 500, report())
        self.assertTrue(self.path.is_symlink())
        self.assertFalse(self.path.exists())
