"""Tests for agent_trace.style: colour only on a terminal, by NO_COLOR, FORCE_COLOR and TERM."""

import io
import os
import re
import sys
import types
import unittest
from unittest import mock

# Imported before any test sets os.name to "nt": ctypes reads it on import.
try:
    from ctypes import wintypes  # noqa: F401
except (ImportError, ValueError):  # pragma: no cover - a platform without it
    wintypes = None

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import style
from agent_trace.style import GRADIENT, PLAIN, Style, colour_enabled, pad, style_for

SGR = re.compile(r"\x1b\[[0-9;]*m")
COLOUR_ENV = ("NO_COLOR", "FORCE_COLOR", "TERM")


class TTY(io.StringIO):
    def isatty(self):
        return True


class BrokenTTY(io.StringIO):
    def isatty(self):
        raise OSError("closed")


class _ColourEnv(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in COLOUR_ENV:
            os.environ.pop(name, None)
        # Colour on a terminal is the POSIX path unless a test says otherwise.
        name = mock.patch.object(style.os, "name", "posix")
        name.start()
        self.addCleanup(name.stop)


class ColourRulesTest(_ColourEnv):
    def test_a_terminal_gets_colour(self):
        self.assertTrue(colour_enabled(TTY()))
        self.assertTrue(style_for(TTY()).enabled)

    def test_a_pipe_or_file_gets_none(self):
        self.assertFalse(colour_enabled(io.StringIO()))
        self.assertFalse(colour_enabled(None))
        self.assertFalse(colour_enabled(object()))

    def test_no_color_with_any_value_turns_colour_off(self):
        for value in ("1", "0", "false", "yes", " "):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"NO_COLOR": value}):
                self.assertFalse(colour_enabled(TTY()))
                # NO_COLOR wins over FORCE_COLOR.
                with mock.patch.dict(os.environ, {"FORCE_COLOR": "1"}):
                    self.assertFalse(colour_enabled(io.StringIO()))

    def test_an_empty_no_color_changes_nothing(self):
        with mock.patch.dict(os.environ, {"NO_COLOR": ""}):
            self.assertTrue(colour_enabled(TTY()))

    def test_term_dumb_turns_colour_off(self):
        with mock.patch.dict(os.environ, {"TERM": "dumb"}):
            self.assertFalse(colour_enabled(TTY()))
            with mock.patch.dict(os.environ, {"FORCE_COLOR": "1"}):
                self.assertFalse(colour_enabled(io.StringIO()))
        with mock.patch.dict(os.environ, {"TERM": "xterm-256color"}):
            self.assertTrue(colour_enabled(TTY()))

    def test_force_color_turns_colour_on_off_a_terminal(self):
        for value in ("1", "2", "3", "true", "yes"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"FORCE_COLOR": value}):
                self.assertTrue(colour_enabled(io.StringIO()))
        for value in ("", "0", "false", "FALSE", " 0 "):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"FORCE_COLOR": value}):
                self.assertFalse(colour_enabled(io.StringIO()))
                self.assertTrue(colour_enabled(TTY()))

    def test_a_stream_that_raises_gets_no_colour(self):
        self.assertFalse(colour_enabled(BrokenTTY()))

    def test_style_for_defaults_to_stdout(self):
        with mock.patch.object(sys, "stdout", TTY()):
            self.assertTrue(style_for().enabled)
        with mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertFalse(style_for().enabled)


@unittest.skipIf(wintypes is None, "ctypes.wintypes is not available")
class WindowsTest(_ColourEnv):
    def setUp(self):
        super().setUp()
        style._windows_vt.clear()
        self.addCleanup(style._windows_vt.clear)

    def fake_windows(self, get_mode, set_mode=1, mode=0):
        calls = []

        class Kernel32:
            def GetConsoleMode(self, handle, pointer):
                calls.append("get")
                pointer._obj.value = mode
                return get_mode

            def SetConsoleMode(self, handle, value):
                calls.append(("set", value))
                return set_mode

        msvcrt = types.ModuleType("msvcrt")
        msvcrt.get_osfhandle = lambda fd: 7
        patches = [
            mock.patch.object(style.os, "name", "nt"),
            mock.patch.dict(sys.modules, {"msvcrt": msvcrt}),
            mock.patch("ctypes.WinDLL", lambda *a, **k: Kernel32(), create=True),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return calls

    def test_virtual_terminal_processing_is_turned_on(self):
        calls = self.fake_windows(get_mode=1, set_mode=1, mode=0x3)
        stream = TTY()
        stream.fileno = lambda: 1
        self.assertTrue(colour_enabled(stream))
        self.assertEqual(calls, ["get", ("set", 0x3 | 0x4)])

    def test_a_console_that_has_it_on_is_left_alone(self):
        calls = self.fake_windows(get_mode=1, mode=0x7)
        stream = TTY()
        stream.fileno = lambda: 1
        self.assertTrue(colour_enabled(stream))
        self.assertEqual(calls, ["get"])

    def test_no_colour_when_the_console_refuses(self):
        for get_mode, set_mode in ((0, 1), (1, 0)):
            style._windows_vt.clear()
            with self.subTest(get_mode=get_mode, set_mode=set_mode):
                self.fake_windows(get_mode=get_mode, set_mode=set_mode)
                stream = TTY()
                stream.fileno = lambda: 1
                self.assertFalse(colour_enabled(stream))

    def test_no_colour_and_no_error_when_ctypes_fails(self):
        with mock.patch.object(style.os, "name", "nt"), \
                mock.patch.dict(sys.modules, {"msvcrt": None}):
            self.assertFalse(colour_enabled(TTY()))

    def test_force_color_needs_no_console(self):
        with mock.patch.object(style.os, "name", "nt"), \
                mock.patch.dict(os.environ, {"FORCE_COLOR": "1"}), \
                mock.patch.object(style, "_enable_windows_vt", side_effect=AssertionError):
            self.assertTrue(colour_enabled(io.StringIO()))


class HelpersTest(unittest.TestCase):
    NAMES = ("bold", "dim", "underline", "red", "green", "yellow", "blue", "magenta", "cyan", "gray")

    def test_colour_off_returns_the_text_unchanged(self):
        for text in ("", "plain", "multi\nline", "\x1b[31m already", "ünïcode ★"):
            for name in self.NAMES:
                with self.subTest(text=text, name=name):
                    self.assertIs(getattr(PLAIN, name)(text), text)
            self.assertIs(PLAIN.paint(text, "bold", "red"), text)
        lines = ["one", " two "]
        self.assertEqual(PLAIN.gradient(lines), lines)

    def test_colour_on_wraps_the_text_in_one_sgr_sequence(self):
        on = Style(True)
        self.assertEqual(on.red("x"), "\x1b[31mx\x1b[0m")
        self.assertEqual(on.green("x"), "\x1b[32mx\x1b[0m")
        self.assertEqual(on.dim("x"), "\x1b[2mx\x1b[0m")
        self.assertEqual(on.gray("x"), "\x1b[90mx\x1b[0m")
        self.assertEqual(on.paint("x", "bold", "red"), "\x1b[1;31mx\x1b[0m")
        for name in self.NAMES:
            with self.subTest(name=name):
                self.assertEqual(SGR.sub("", getattr(on, name)("text")), "text")
        # Empty text and no style name stay as they are.
        self.assertEqual(on.red(""), "")
        self.assertEqual(on.paint("x"), "x")

    def test_gradient_keeps_the_text_and_uses_256_colour_codes(self):
        lines = ["#### ##", " ##  ###", "", "#"]
        coloured = Style(True).gradient(lines)
        self.assertEqual(len(coloured), len(lines))
        self.assertEqual([SGR.sub("", line) for line in coloured], lines)
        codes = {int(code) for code in re.findall(r"\x1b\[1;38;5;(\d+)m", "".join(coloured))}
        self.assertTrue(codes)
        self.assertLessEqual(codes, set(GRADIENT))
        self.assertGreater(len(codes), 2)
        for line, plain in zip(coloured, lines):
            if plain.strip():
                self.assertTrue(line.endswith("\x1b[0m"))
            else:
                self.assertEqual(line, plain)
            # A space never starts a colour of its own.
            self.assertNotRegex(line, r"\x1b\[1;38;5;\d+m ")

    def test_pad_counts_only_the_visible_text(self):
        for text in ("present", "inconclusive", "a-longer-status-word"):
            with self.subTest(text=text):
                self.assertEqual(pad(text, 13, text), f"{text:<13}")
                self.assertEqual(SGR.sub("", pad(text, 13, Style(True).red(text))), f"{text:<13}")


if __name__ == "__main__":
    unittest.main()
