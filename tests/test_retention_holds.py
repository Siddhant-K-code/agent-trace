"""End-to-end retention protections on a synthetic store."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path

try:
    import _no_telemetry  # noqa: F401
    from test_retention import _add_session
except ImportError:
    from tests import _no_telemetry  # noqa: F401
    from tests.test_retention import _add_session

from agent_trace.cli import build_parser
from agent_trace.compliance import build_audit_readiness, format_audit_readiness
from agent_trace.retention import (
    RetentionConfig, _store_size_bytes, cmd_retention,
    compute_sessions_to_delete, delete_sessions,
)
from agent_trace.store import TraceStore


class TestProtections(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = build_parser()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.store = TraceStore("traces")
        self.history = self.store.base_dir / "retention-holds.ndjson"
        self.policy = Path(".agent-strace.yaml")
        self.old = _add_session(self.store, age_days=50)
        self.new = _add_session(self.store, age_days=2)

    def run_cli(self, *args, code=0):
        args = self.parser.parse_args(["--trace-dir", "traces", "retention", *args])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cmd_retention(args, out), code, err.getvalue())
        return err.getvalue() if code else out.getvalue()

    def test_floor_and_hold_survive_preview_and_cleanup(self):
        self.policy.write_text("retention:\n  min_age_days: 10\n")
        self.run_cli("hold", "add", self.old.session_id, "--reason", "case 42")
        extra = _add_session(self.store, age_days=30)
        for options in (["--dry-run"], []):
            out = self.run_cli("clean", "--max-size-mb", "0", *options)
            self.assertIn("1 held", out)
            self.assertIn("1 below", out)
            self.assertEqual(self.store._session_dir(extra.session_id).exists(), bool(options))
        self.assertEqual(self.store.list_sessions(), [self.new, self.old])

    def test_floor_cannot_be_weakened_by_flags_or_alternate_config(self):
        self.policy.write_text("retention:\n  min_age_days: 7\n")
        Path("other.yml").write_text("retention:\n  min_age_days: 1\n")
        self.assertIn("max_age_days", self.run_cli("clean", "--max-age-days", "1", code=2))
        self.assertEqual(len(self.store.list_sessions()), 2)
        self.run_cli("clean", "--config", "other.yml", "--max-sessions", "0")
        self.assertEqual(self.store.list_sessions(), [self.new])

    def test_invalid_policy_never_falls_back_to_unprotected_clean(self):
        for floor in ("yes", "-1", "2.5", "NaN", "null", "31"):
            with self.subTest(floor=floor):
                self.policy.write_text(f"retention:\n  min_age_days: {floor}\n  max_age_days: 30\n")
                self.run_cli("clean", "--max-sessions", "0", code=2)
                self.assertEqual(len(self.store.list_sessions()), 2)

    def test_held_sessions_consume_neither_limit(self):
        self.run_cli("hold", "add", self.new.session_id, "--reason", "case")
        mb = _store_size_bytes(self.store, [self.old]) / (1024 * 1024)
        self.run_cli("clean", "--max-sessions", "1", "--max-size-mb", str(mb))
        self.assertEqual(len(self.store.list_sessions()), 2)

    def test_date_snapshot_overlapping_holds_and_release_history(self):
        day = datetime.fromtimestamp(self.old.started_at, timezone.utc).date().isoformat()
        self.run_cli("hold", "add", "--since", day, "--until", day, "--reason", "date")
        first = self.history.read_bytes()
        entry = json.loads(first)
        self.assertEqual(entry["session_ids"], [self.old.session_id])
        self.run_cli("hold", "add", self.old.session_id, self.new.session_id, "--reason", "IDs")
        self.assertIn(entry["hold_id"], self.run_cli("hold", "list"))
        self.run_cli("hold", "release", entry["hold_id"], "--reason", "resolved")
        self.assertNotIn(entry["hold_id"], self.run_cli("hold", "list"))
        self.run_cli("hold", "release", entry["hold_id"], "--reason", "again", code=2)
        self.run_cli("clean", "--max-age-days", "0")
        self.assertEqual(len(self.store.list_sessions()), 2)
        self.assertTrue(self.history.read_bytes().startswith(first))
        rows = [json.loads(line) for line in self.history.read_text().splitlines()]
        self.assertEqual([r["reason"] for r in rows], ["date", "IDs", "resolved"])
        self.assertTrue(all(r["timestamp"] for r in rows))
        self.run_cli("hold", "release", rows[1]["hold_id"], "--reason", "closed")
        self.run_cli("clean", "--max-age-days", "0")
        self.assertFalse(self.store.list_sessions())

    def test_recheck_at_deletion(self):
        config = RetentionConfig(max_sessions=0)
        selected = compute_sessions_to_delete(self.store, config)
        self.run_cli("hold", "add", self.old.session_id, "--reason", "late")
        config.min_age_days = 3
        self.assertEqual(delete_sessions(self.store, selected, config), 0)
        self.assertEqual(len(self.store.list_sessions()), 2)

    def test_invalid_selection_or_blank_reason_never_adds(self):
        day = "2026-01-01"
        for selection in ([], [self.old.session_id, "missing"], ["--since", day],
                          ["--since", "bad", "--until", day],
                          ["--since", day, "--until", "2025-01-01"],
                          [self.new.session_id, "--since", day, "--until", day]):
            self.run_cli("hold", "add", *selection, "--reason", "case", code=2)
        self.run_cli("hold", "add", self.new.session_id, "--reason", "  ", code=2)
        self.assertFalse(self.history.exists())

    def test_corrupt_or_symlinked_history_stops_cleanup(self):
        self.run_cli("hold", "add", self.old.session_id, "--reason", "case")
        with self.history.open("ab") as stream:
            stream.write(b'{"action":"release"')
        self.run_cli("clean", "--max-sessions", "0", code=2)
        self.assertEqual(len(self.store.list_sessions()), 2)
        self.history.unlink()
        self.history.symlink_to(Path("elsewhere"))
        self.run_cli("clean", "--max-sessions", "0", code=2)
        self.assertEqual(len(self.store.list_sessions()), 2)

    def test_status_only_reads_the_claude_setting_when_a_floor_applies(self):
        from unittest.mock import patch
        with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(Path.cwd())):
            settings = Path("settings.json")
            settings.write_text('{"cleanupPeriodDays": 10}')
            self.assertNotIn("cleanupPeriodDays", self.run_cli("status"))
            self.policy.write_text("retention:\n  min_age_days: 60\n")
            self.assertIn("10 days", self.run_cli("status"))
            settings.write_text('{"cleanupPeriodDays": true}')
            self.assertNotIn("cleanupPeriodDays", self.run_cli("status"))
            settings.write_text('{}')
            self.assertIn("30 days", self.run_cli("status"))

    def test_status_and_audit_distinguish_floor_from_history(self):
        self.policy.write_text("retention:\n  min_age_days: 30\n")
        self.run_cli("hold", "add", self.old.session_id, "--reason", "private reason")
        status = self.run_cli("status", "--retention-days", "30")
        self.assertIn("30 days", status)
        self.assertIn("Active holds: 1", status)
        self.assertIn("meets", status)
        report = build_audit_readiness(self.store, retention_days=40)
        coverage = report["checks"]["retention_coverage"]
        self.assertTrue(coverage["ok"])
        self.assertFalse(coverage["floor_meets_requirement"])
        self.assertEqual(coverage["active_holds"], 1)
        self.assertEqual(coverage["min_age_days"], 30)
        self.assertNotIn("private reason", json.dumps(report))
        out = io.StringIO()
        format_audit_readiness(report, out)
        self.assertIn("Active holds: 1", out.getvalue())
        self.assertIn("below", out.getvalue())
