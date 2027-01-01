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
    LineBreakError,
    ToolOutputLimits,
    config_lines,
    load_tool_output_limits,
    strict_config_lines,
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

    def test_form_feed_stays_in_its_line(self):
        limits = self.load("capture:\n  tool_output_chars: 3000 # x\x0c  tool_output_chars: 9000\n")
        self.assertEqual(limits.result, 3000)


# Each character str.splitlines() ends a line at, other than CR and LF.
_OTHER_BREAKS = (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029)


class TestConfigLines(unittest.TestCase):
    def test_only_crlf_cr_and_lf_end_a_line(self):
        self.assertEqual(config_lines("a\r\nb\rc\nd"), ["a", "b", "c", "d"])
        self.assertEqual(config_lines("a\n"), ["a", ""])
        self.assertEqual(config_lines(""), [""])
        self.assertEqual(config_lines("a\r\r\nb"), ["a", "", "b"])
        for code in _OTHER_BREAKS:
            with self.subTest(character=f"U+{code:04X}"):
                text = f"key: 1 # x{chr(code)}key: 2"
                self.assertEqual(config_lines(text + "\n"), [text, ""])
                self.assertEqual(len(text.splitlines()), 2)

    def test_strict_lines_refuse_the_other_line_breaks(self):
        self.assertEqual(strict_config_lines("a\r\nb\rc\td\n"), ["a", "b", "c\td", ""])
        for code in _OTHER_BREAKS:
            why = ("YAML does not allow it" if code < 0x20
                   else "YAML 1.1 ends a line at it and YAML 1.2 does not")
            with self.subTest(character=f"U+{code:04X}"):
                with self.assertRaises(LineBreakError) as caught:
                    strict_config_lines(f"a: 1\r\nb: 2\rc: secret{chr(code)}value\nd: 4\n")
                error = caught.exception
                self.assertIsInstance(error, ValueError)
                self.assertEqual(error.number, 3)
                self.assertEqual(str(error), f"line 3: remove the U+{code:04X} character; {why}")
                self.assertNotIn("secret", str(error))
                # The last line is checked too, also with no line end after it.
                with self.assertRaises(LineBreakError) as caught:
                    strict_config_lines(f"a: 1\nb: 2 # x{chr(code)}")
                self.assertEqual(caught.exception.number, 2)

    def test_a_byte_order_mark_is_dropped_only_at_the_start(self):
        # Before, a mark kept the first key from reading as itself, so a
        # reader skipped a first-line review: or retention: block.
        bom = chr(0xFEFF)
        self.assertEqual(config_lines(f"{bom}review:\r\n  fail_on: none\n"),
                         ["review:", "  fail_on: none", ""])
        self.assertEqual(config_lines(bom), [""])
        self.assertEqual(config_lines(f"{bom}{bom}a\n{bom}b"), [f"{bom}a", f"{bom}b"])
        self.assertEqual(strict_config_lines(f"{bom}a: 1\rb: 2"), ["a: 1", "b: 2"])
        # A refusal still counts lines from the first.
        with self.assertRaises(LineBreakError) as caught:
            strict_config_lines(f"{bom}a: 1 # x{chr(0x2028)}b: 2\n")
        self.assertEqual(caught.exception.number, 1)

    def test_other_characters_are_not_refused(self):
        # A tab, a byte order mark, other controls and a no-break space are
        # not line ends to str.splitlines(); other checks handle them.
        for char in ("\t", chr(0xFEFF), "\x1f", "\x00", chr(0xA0), chr(0x2027)):
            with self.subTest(character=f"U+{ord(char):04X}"):
                self.assertEqual(strict_config_lines(f"a: {char}\n"), [f"a: {char}", ""])
                self.assertEqual(len(f"a: {char}".splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
