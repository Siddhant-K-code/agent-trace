"""Tests for scripts/entire_drift_check.py that need no Entire binary."""

import importlib.util
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from agent_trace.entire_checkpoint import EntireRead


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "entire_drift_check.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("entire_drift_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


drift_check = _load_script()


class TestDriftNotes(unittest.TestCase):
    def test_every_reader_note_is_drift(self):
        read = EntireRead(
            missing=["0123456789ab"], unreadable=[("ba9876543210", "bad metadata")],
            skipped_sessions=1, unsupported_lines=1, duplicate_sessions=1,
        )
        notes = read.notes()
        self.assertEqual(len(notes), 5)
        for note in notes:
            with self.subTest(note=note):
                self.assertEqual(drift_check.drift_notes(f"review: {note}\n"), [f"review: {note}"])
        self.assertTrue(drift_check.drift_notes("import: no Entire session was read\n"))
        self.assertEqual(drift_check.drift_notes("review: 1 session read\n"), [])


@unittest.skipUnless(os.name == "posix", "the drift check runs on Linux and macOS only")
class TestSetupErrors(unittest.TestCase):
    def test_missing_work_dir_is_a_setup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = ["--entire", sys.executable, "--work-dir", str(Path(tmp) / "missing")]
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                status = drift_check.main(argv)
        self.assertEqual(status, 2)
        self.assertIn("cannot create a temporary directory", err.getvalue())
        self.assertIn("result: error", out.getvalue())


if __name__ == "__main__":
    unittest.main()
