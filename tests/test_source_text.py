"""The repository's text files hold no raw invisible or line-breaking characters.

A raw line separator, right-to-left override or zero width space reads as
nothing, or as a line break, in an editor, a diff or a review, while Python
and a browser still see it. Code and tests write such characters as escapes
or with chr() instead.
"""

import unicodedata
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DIRECTORIES = (
    "ADRs",
    "agents",
    "docs",
    "examples",
    "fuzz",
    "hooks",
    "plugins",
    "scripts",
    "skills",
    "src",
    "templates",
    "tests",
    "vscode-extension/src",
)
SUFFIXES = {
    ".cfg", ".css", ".html", ".ini", ".js", ".json", ".md", ".ndjson",
    ".py", ".sh", ".toml", ".ts", ".txt", ".yaml", ".yml",
}
SKIP_PARTS = {"__pycache__", "node_modules"}


def text_files():
    for name in sorted(ROOT.glob("*")):
        if name.is_file() and name.suffix in SUFFIXES:
            yield name
    for directory in DIRECTORIES:
        for path in sorted((ROOT / directory).rglob("*")):
            if (
                path.is_file()
                and path.suffix in SUFFIXES
                and not SKIP_PARTS.intersection(path.parts)
            ):
                yield path


def hidden(character):
    """Whether *character* is invisible or breaks a line where it should not."""
    category = unicodedata.category(character)
    if category in ("Cf", "Zl", "Zp"):
        return True
    return category == "Cc" and character not in "\t\n\r"


class TestSourceText(unittest.TestCase):
    def test_text_files_write_invisible_characters_as_escapes(self):
        files = list(text_files())
        # The scan has to reach the tree, or it passes for nothing.
        self.assertGreater(len(files), 100)
        for path in files:
            text = path.read_bytes().decode("utf-8", errors="replace")
            for number, line in enumerate(text.split("\n"), 1):
                found = sorted({f"U+{ord(c):04X}" for c in line if hidden(c)})
                with self.subTest(location=f"{path.relative_to(ROOT)}:{number}"):
                    self.assertEqual(found, [])

    def test_the_check_sees_each_kind(self):
        # Line and paragraph separators, a right-to-left override, a zero
        # width space, a byte order mark, NEL, ESC and NUL.
        for code in (0x2028, 0x2029, 0x202E, 0x200B, 0xFEFF, 0x85, 0x1B, 0x00):
            with self.subTest(character=f"U+{code:04X}"):
                self.assertTrue(hidden(chr(code)))
        # Tab, carriage return, plain text, an accented letter, a dash and a
        # check mark are fine as they are.
        for code in (0x09, 0x0D, 0x61, 0x20, 0xE9, 0x2014, 0x2713):
            with self.subTest(character=f"U+{code:04X}"):
                self.assertFalse(hidden(chr(code)))


if __name__ == "__main__":
    unittest.main()
