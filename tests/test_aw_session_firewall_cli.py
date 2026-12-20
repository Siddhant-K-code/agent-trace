"""Local firewall grading never falls back to a normal, content-bearing import."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

try:
    import _no_telemetry  # noqa: F401
    from test_aw_session_firewall import _audit, _file, _usage
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401
    from tests.test_aw_session_firewall import _audit, _file, _usage

from agent_trace import entry
from agent_trace.aw_session_checkpoint import checkpoint_line
from agent_trace.store import TraceStore

_PRIVATE = "private-canary-bd92"
_COVERAGE = "token-accounting-coverage"
_DENIALS = "network-denial-count"


class TestLocalFirewallCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / (_PRIVATE + ".jsonl")
        self.store = Path(tmp.name) / "traces"

    def _cli(self, *args, stdin=b"", expected=0, prefix=None, error=None):
        out, err = io.StringIO(), io.StringIO()
        if prefix is None:
            prefix = ["--trace-dir", str(self.store)]
        argv = ["agent-strace", *prefix, "import", *args]
        with (
            patch.object(sys, "argv", argv),
            patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin))),
            patch.object(TraceStore, "__init__", return_value=None) as store,
            patch("agent_trace.cli._product_telemetry") as telemetry,
            patch("subprocess.Popen", side_effect=AssertionError("external process")),
            redirect_stdout(out), redirect_stderr(err),
            self.assertRaises(SystemExit) as exit_code,
        ):
            entry.main()
        store.assert_not_called()
        self.assertFalse(self.store.exists())
        self.assertEqual(telemetry.mock_calls, [])
        self.assertNotIn(_PRIVATE, out.getvalue() + err.getvalue())
        self.assertEqual(exit_code.exception.code, expected, err.getvalue())
        if expected:
            self.assertEqual(out.getvalue(), "")
            self.assertTrue(err.getvalue().strip())
            if error:
                self.assertIn(error, err.getvalue())
        else:
            self.assertEqual(err.getvalue(), "")
        return out.getvalue()

    def test_aggregate_only_from_file_and_stdin(self):
        usage = _usage(0, _PRIVATE, inputTokens=123456, outputTokens=98765)
        usage["data"]["path"] = "/messages?secret=" + _PRIVATE
        audit = _audit(0, "TCP_DENIED", host=_PRIVATE + ".example")
        raw = _file([usage, audit])
        self.path.write_bytes(raw)
        text = self._cli("--grade-firewall", str(self.path))
        self.assertEqual(text, self._cli("--grade-firewall", "-", "--format", "text", stdin=raw))
        encoded = self._cli("--grade-firewall", "-", "--format", "json", stdin=raw)
        self.assertEqual(encoded, self._cli("--grade-firewall", str(self.path), "--format", "json"))
        self.assertTrue(text.strip())
        for token_count in ("123456", "98765"):
            self.assertNotIn(token_count, text + encoded)
        grades = json.loads(encoded)["recomputed"]
        self.assertEqual(set(grades), {_COVERAGE, _DENIALS})
        for grade in grades.values():
            self.assertEqual((grade["status"], grade["value"]), ("pass", 1))
        self.assertEqual(self.path.read_bytes(), raw)

    def test_embedded_grades_cannot_replace_missing_observations(self):
        reported = {
            "type": "grader.result",
            "provenance": {"component": "grader", "phase": "conclusion",
                           "path": "usage/graders/grader_results.json", "index": 0},
            "data": {"results": [{"id": _DENIALS, "source": "builtin", "status": "pass",
                                  "implementation": {"id": "gh-aw/graders", "version": 2},
                                  "value": 98765, "message": _PRIVATE}]},
        }
        raw = _file([_audit(0, "NONE_NONE", host=_PRIVATE), reported])
        encoded = self._cli("--grade-firewall", "-", "--format", "json", stdin=raw)
        self.assertNotIn("98765", encoded)
        grades = json.loads(encoded)["recomputed"]
        for name in (_DENIALS, _COVERAGE):
            self.assertEqual(grades[name]["status"], "unavailable")
            self.assertIsNone(grades[name]["value"])

    def test_errors_hide_filenames_parse_details_and_duplicate_checkpoint_members(self):
        self._cli("--grade-firewall", str(self.path), expected=1, error="unreadable_input")
        raw = _file([_audit(0, "TCP_TUNNEL")])
        prefix, checkpoint, _ = raw.rsplit(b"\n", 2)
        key = json.dumps(_PRIVATE).encode()
        duplicate = prefix + b"\n{" + key + b":0," + key + b":1," + checkpoint[1:] + b"\n"
        bad_header = prefix.replace(b'"component":"collector"', b'"component":"firewall"', 1) + b"\n"
        bad_member = prefix.replace(b'"decision":', b'"decision":' + key + b',"decision":') + b"\n"
        for content in (duplicate, _PRIVATE.encode(), raw.replace(b"TCP_TUNNEL", _PRIVATE.encode()),
                        prefix + b"\n" + _PRIVATE.encode(),
                        bad_header + checkpoint_line(bad_header, 3),
                        bad_member + checkpoint_line(bad_member, 3)):
            self.path.write_bytes(content)
            self._cli("--grade-firewall", str(self.path), "--format", "json", expected=1)

    def test_failure_codes_never_include_the_path_or_input(self):
        raw = _file([_audit(0, "TCP_TUNNEL", host=_PRIVATE)])
        header = raw.splitlines(keepends=True)[0]
        newer = header.replace(b'"version":1', b'"version":2')

        def future_checkpoint(prefix):
            return checkpoint_line(prefix, 1).replace(b'"version":1', b'"version":2')

        cases = (
            (raw.replace(b"TCP_TUNNEL", b"TCP_DENIED"), "invalid_checkpoint"),
            (newer, "unsupported_version"),
            (newer + checkpoint_line(newer, 1), "unsupported_version"),
            (newer + future_checkpoint(newer), "unsupported_version"),
            (header + future_checkpoint(header), "unsupported_version"),
            (newer + checkpoint_line(header, 1), "unsupported_version"),
            (json.dumps({"type": "assistant", "text": _PRIVATE}).encode(), "invalid_header"),
            (header + _PRIVATE.encode(), "malformed_record"),
        )
        for index, (data, code) in enumerate(cases):
            with self.subTest(case=index, code=code):
                self._cli("--grade-firewall", "-", "--format", "json", stdin=data, expected=1, error=code)

    def test_parser_errors_hide_paths_even_with_abbreviated_or_incomplete_options(self):
        for prefix, args in (([], ["--grade=" + _PRIVATE]),
                             (["--trace-d", "traces"], ["--grade-firewall", "-", _PRIVATE]),
                             (["--trace-dir"], ["--grade-firewall", _PRIVATE])):
            with self.subTest(prefix=prefix):
                self._cli(*args, prefix=prefix, expected=2)

    def test_bad_flag_combinations_never_start_an_import(self):
        self.path.write_bytes(_file([_audit(0, "TCP_TUNNEL")]))
        self._cli("--grade-firewall", expected=2)
        self._cli("--grade-firewall", "-", "--format", _PRIVATE, expected=2)
        self._cli("--grade-firewall", str(self.path), "--json", expected=2)
        self._cli(str(self.path), "--format", "text", expected=2)
        self._cli(str(self.path), "--format", "json", expected=2)
        self._cli("--grade-firewall=" + _PRIVATE, expected=2)
        self._cli("--grade-firewall", "-" + _PRIVATE, expected=2)
        self._cli("--grade-firewall", str(self.path), _PRIVATE, expected=2)
        for extra in (["--discover"], ["--enrich"], ["--with-text"], ["--entire"],
                      ["--commits", _PRIVATE], ["--claude-action", _PRIVATE]):
            with self.subTest(mode=extra[0]):
                self._cli("--grade-firewall", str(self.path), *extra, expected=2)
