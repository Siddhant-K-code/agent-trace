"""Tests for the capture section of the project config file."""

import os
import tempfile
import unittest
from pathlib import Path

try:
    import _no_telemetry  # noqa: F401
except ImportError:
    from tests import _no_telemetry  # noqa: F401

from agent_trace.capture_settings import (
    MAX_CHARS,
    MIN_CHARS,
    TOOL_ERROR_CHARS,
    TOOL_OUTPUT_CHARS,
    ToolOutputLimits,
    load_tool_output_limits,
)

DEFAULT = ToolOutputLimits(TOOL_OUTPUT_CHARS, TOOL_ERROR_CHARS)


class TestLoadToolOutputLimits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def load(self, text, name=".agent-strace.yaml"):
        path = self.root / name
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8", newline="")
        return load_tool_output_limits(self.root)

    def test_defaults_without_a_file_or_a_section(self):
        self.assertEqual(load_tool_output_limits(self.root), DEFAULT)
        self.assertEqual(load_tool_output_limits(self.root / "missing"), DEFAULT)
        for text in ("", "retention:\n  max_age_days: 30\n", "capture:\n", "# capture:\n#  tool_output_chars: 9\n"):
            with self.subTest(text=text):
                limits = self.load(text)
                self.assertEqual(limits, DEFAULT)
                self.assertEqual(limits.problems, ())

    def test_yaml_section(self):
        limits = self.load(
            "retention:\n"
            "  max_age_days: 30\n"
            "capture:   # how much of each tool result to keep\n"
            "  tool_output_chars: 4000  # results\n"
            "  tool_error_chars: 2000\n"
            "review:\n"
            "  tool_output_chars: 9\n"
        )
        self.assertEqual((limits.result, limits.error), (4000, 2000))
        self.assertEqual(limits.problems, ())

    def test_yaml_forms(self):
        for text, expected in (
            ("capture:\n    tool_output_chars: 3000\n", (3000, TOOL_ERROR_CHARS)),
            ("capture:\n\ttool_error_chars: 300\n", (TOOL_OUTPUT_CHARS, 300)),
            ('"capture":\n  "tool_output_chars": 3000\n', (3000, TOOL_ERROR_CHARS)),
            ("\ufeffcapture:\r\n  tool_output_chars: 3000\r\n", (3000, TOOL_ERROR_CHARS)),
            ("---\ncapture:\n  tool_output_chars: 3000\n...\n", (3000, TOOL_ERROR_CHARS)),
            # Deeper lines belong to a nested value, not to capture.
            ("capture:\n  other:\n    tool_output_chars: 3000\n", (1000, 500)),
            # A key at the top level, or under another section, is not read.
            ("tool_output_chars: 3000\n", (1000, 500)),
            ("review:\n  capture:\n    tool_output_chars: 3000\n", (1000, 500)),
            ("capture:\n  tool_output_chars: ~\n  tool_error_chars:\n", (1000, 500)),
        ):
            with self.subTest(text=text):
                limits = self.load(text)
                self.assertEqual((limits.result, limits.error), expected)
                self.assertEqual(limits.problems, ())

    def test_json(self):
        limits = self.load('{"capture": {"tool_output_chars": 5000, "tool_error_chars": 900}}', ".agent-strace.json")
        self.assertEqual((limits.result, limits.error), (5000, 900))
        # A .yaml file that holds JSON is read as JSON.
        os.remove(self.root / ".agent-strace.json")
        limits = self.load('{"capture": {"tool_output_chars": 5000}}')
        self.assertEqual(limits.result, 5000)
        os.remove(self.root / ".agent-strace.yaml")
        for text in ("[1, 2]", '{"capture": [1]}', "{not json", '{"capture": {"tool_output_chars": true}}'):
            with self.subTest(text=text):
                self.assertEqual(self.load(text, ".agent-strace.json"), DEFAULT)

    def test_first_file_found_is_the_only_one_read(self):
        self.load("capture:\n  tool_output_chars: 2000\n", ".agent-strace.json")
        self.assertEqual(load_tool_output_limits(self.root).result, TOOL_OUTPUT_CHARS)
        self.load("capture:\n  tool_output_chars: 3000\n", ".agent-strace.yml")
        self.assertEqual(load_tool_output_limits(self.root).result, 3000)
        self.load("retention:\n  max_age_days: 30\n")
        self.assertEqual(load_tool_output_limits(self.root), DEFAULT)

    def test_values_that_are_not_whole_numbers_keep_the_default(self):
        for value in ("lots", "1.5", "1e3", "1_000", '"2000"', "true", "-5", "0x400", "[2000]"):
            with self.subTest(value=value):
                limits = self.load(f"capture:\n  tool_output_chars: {value}\n")
                self.assertEqual(limits, DEFAULT)
                self.assertEqual(limits.problems, (
                    "capture.tool_output_chars in .agent-strace.yaml is not a whole number; using 1000",
                ))
        limits = self.load('{"capture": {"tool_error_chars": 750.0}}', ".agent-strace.json")
        self.assertEqual(limits.error, TOOL_ERROR_CHARS)
        self.assertEqual(len(limits.problems), 1)

    def test_numbers_out_of_range_move_to_the_nearest_bound(self):
        for value, kept in (
            ("0", MIN_CHARS), ("199", MIN_CHARS), ("200", 200), ("100000", 100000),
            ("100001", MAX_CHARS), ("9" * 5000, MAX_CHARS),
        ):
            with self.subTest(value=value[:12]):
                limits = self.load(f"capture:\n  tool_error_chars: {value}\n")
                self.assertEqual(limits.error, kept)
                if kept == int(value[:7]):
                    self.assertEqual(limits.problems, ())
                else:
                    self.assertEqual(limits.problems, (
                        f"capture.tool_error_chars in .agent-strace.yaml must be from 200 to 100000; using {kept}",
                    ))

    def test_unreadable_files_keep_the_defaults(self):
        for raw in (b"\xff\xfecapture:\n", b"capture:\n  tool_output_chars: 3000\n" + b"#" * (1 << 20)):
            with self.subTest(size=len(raw)):
                self.assertEqual(self.load(raw), DEFAULT)
        os.remove(self.root / ".agent-strace.yaml")
        (self.root / ".agent-strace.yaml").mkdir()
        self.assertEqual(load_tool_output_limits(self.root), DEFAULT)

    def test_a_long_file_is_read_quickly(self):
        import time

        text = "capture:\n" + "  other: x\n" * 50000 + "  tool_output_chars: 3000\n"
        start = time.perf_counter()
        self.assertEqual(self.load(text).result, 3000)
        self.assertLess(time.perf_counter() - start, 2)

    def test_a_long_line_is_read_quickly(self):
        import time

        # A lazy value regex took time in the square of the line's length:
        # 1.2 s for 40,000 spaces on main, and minutes for 100,000.
        spaces = " " * 100_000
        for line, result in (
            (f"tool_output_chars: 3{spaces}x", TOOL_OUTPUT_CHARS),
            (f"tool_output_chars: 3000{spaces}# a comment", 3000),
        ):
            with self.subTest(line=line[:24]):
                start = time.thread_time()
                limits = self.load(f"capture:\n  {line}\n")
                self.assertLess(time.thread_time() - start, 1.0)
                self.assertEqual(limits.result, result)


if __name__ == "__main__":
    unittest.main()
