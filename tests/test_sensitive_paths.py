"""Tests for the "**" glob matcher in sensitive_paths, and for the path
matching that policy rules use."""

import fnmatch
import itertools
import random
import unittest
from unittest import mock

from agent_trace.sensitive_paths import (
    _glob_match,
    _match_parts,
    allow_rule_matches,
    deny_rule_matches,
    is_capture_config_folder,
    is_capture_config_path,
    is_sensitive_path,
    normalize_path,
    path_readings,
)


def _recursive_match_parts(path_parts: list[str], pat_parts: list[str]) -> bool:
    """The recursive matcher _match_parts replaced, kept as the reference."""
    if not pat_parts:
        return not path_parts
    if not path_parts:
        return all(p == "**" for p in pat_parts)
    if pat_parts[0] == "**":
        return (
            _recursive_match_parts(path_parts, pat_parts[1:])
            or _recursive_match_parts(path_parts[1:], pat_parts)
        )
    if fnmatch.fnmatch(path_parts[0], pat_parts[0]):
        return _recursive_match_parts(path_parts[1:], pat_parts[1:])
    return False


PATH_PARTS = ["a", "b", "", ".env", "x.py"]
PATTERN_PARTS = ["a", "", "**", "*", "?", "[ab]", ".env", "a*"]


class TestMatchParts(unittest.TestCase):
    def test_it_agrees_with_the_recursive_matcher_on_every_short_input(self):
        for path_len in range(4):
            for path in itertools.product(PATH_PARTS, repeat=path_len):
                for pat_len in range(4):
                    for pat in itertools.product(PATTERN_PARTS, repeat=pat_len):
                        self.assertEqual(
                            _match_parts(list(path), list(pat)),
                            _recursive_match_parts(list(path), list(pat)),
                            (path, pat),
                        )

    def test_it_agrees_with_the_recursive_matcher_on_longer_random_inputs(self):
        rng = random.Random(7)
        for _ in range(20000):
            path = [rng.choice(PATH_PARTS) for _ in range(rng.randint(0, 9))]
            pat = [rng.choice(PATTERN_PARTS) for _ in range(rng.randint(0, 7))]
            self.assertEqual(_match_parts(path, pat), _recursive_match_parts(path, pat), (path, pat))

    def test_a_very_deep_path_does_not_recurse(self):
        deep = ["d"] * 5000
        self.assertTrue(_match_parts(deep + [".env"], ["**", ".env"]))
        self.assertFalse(_match_parts(deep + ["a.py"], ["**", ".env"]))
        # fnmatch matches the whole path first, so only a path that the
        # pattern does not match reaches the "**" matcher.
        self.assertFalse(_glob_match("/".join(deep + ["a.py"]), ["**/.env"]))
        self.assertFalse(_glob_match("/".join(deep + [".env"]), ["**/x/**"]))

    def test_repeated_double_stars_compare_each_part_once_per_pattern_part(self):
        path = ["a"] * 40 + ["x"]
        pattern = "**/a/**/a/**/a/**/b".split("/")
        with mock.patch("fnmatch.fnmatch", wraps=fnmatch.fnmatch) as compared:
            self.assertFalse(_match_parts(path, pattern))
        # The recursive matcher made 112,791 fnmatch calls here, and many
        # more for a longer path.
        self.assertLessEqual(compared.call_count, len(path) * len(pattern))


class TestNormalizePath(unittest.TestCase):
    """normalize_path resolves ".", ".." and repeated slashes as text."""

    def test_dots_and_slashes_collapse(self):
        for path, normalized in (
            ("src/a.py", "src/a.py"),
            ("src/./a.py", "src/a.py"),
            ("src//a.py", "src/a.py"),
            ("./src/../x", "x"),
            ("src/../../etc/passwd", "../etc/passwd"),
            ("/w/src/../../etc/shadow", "/etc/shadow"),
            ("/w/../etc/passwd", "/etc/passwd"),
            ("/../etc", "/etc"),
            ("///etc/passwd", "/etc/passwd"),
            ("src/", "src/"),
            ("src/../", "./"),
            (".", "."),
            ("..", ".."),
            ("", ""),
        ):
            with self.subTest(path=path):
                self.assertEqual(normalize_path(path), normalized)

    def test_the_start_of_the_path_stays(self):
        for path, normalized in (
            (r"C:\w\..\etc\x", "C:/etc/x"),
            ("C:/..", "C:/"),
            ("C:x/../..", "C:.."),
            ("C://a//b", "C:/a/b"),
            ("s3://b/x/../y", "s3://b/y"),
            (r"\\server\share\..\x", "//server/x"),
            ("//server/share/a", "//server/share/a"),
            ("~/.ssh/../.ssh/id_rsa", "~/.ssh/id_rsa"),
            ("~/a/../../src/a.py", "~/../src/a.py"),
            ("~user/x/..", "~user"),
            ("file:///w/../etc/passwd", "file:///etc/passwd"),
            ("file://host/a/../../b", "file://host/b"),
        ):
            with self.subTest(path=path):
                self.assertEqual(normalize_path(path), normalized)

    def test_the_file_system_is_not_read(self):
        with mock.patch("os.path.realpath") as realpath, mock.patch("os.lstat") as lstat:
            normalize_path("/w/link/../x")
            path_readings(r"\\server\share\..\x")
        realpath.assert_not_called()
        lstat.assert_not_called()

    def test_a_double_slash_path_is_read_as_each_system_reads_it(self):
        self.assertEqual(
            path_readings(r"\\server\share\..\x"),
            [r"\\server\share\..\x", "//server/x", "/server/x", "//server/share/x"],
        )
        self.assertEqual(path_readings("//etc/passwd"), ["//etc/passwd", "/etc/passwd"])
        self.assertEqual(path_readings("src/a.py"), ["src/a.py"])

    def test_every_reading_keeps_a_trailing_slash(self):
        # A path that names a folder still names it once its "~" is read as
        # an ordinary part, as normalize_path keeps the slash.
        self.assertEqual(path_readings("~/../secret/"), ["~/../secret/", "secret/"])
        self.assertTrue(deny_rule_matches("~/../secret/", ["secret/"]))


class TestAllowRules(unittest.TestCase):
    """An allow rule admits a path only once its "." and ".." are resolved."""

    def test_a_dot_dot_out_of_the_allowed_folder_is_not_admitted(self):
        for path in ("src/../../etc/passwd", "./src/../x", "src/../x", "src/a/../../b.py"):
            with self.subTest(path=path):
                self.assertFalse(allow_rule_matches(path, ["src/**"]))
        self.assertFalse(allow_rule_matches("/w/src/../../etc/shadow", ["/w/src/**"]))

    def test_a_path_inside_the_allowed_folder_is_admitted(self):
        for path in ("src/a.py", "src/./a.py", "src//a.py", "./src/a.py", "src/x/../a.py"):
            with self.subTest(path=path):
                self.assertTrue(allow_rule_matches(path, ["src/**"]))
        self.assertTrue(allow_rule_matches("/w/src/x/../a.py", ["/w/src/**"]))

    def test_a_path_above_the_start_is_outside_every_wildcard(self):
        for path in ("../x.py", "src/../../x.py", "./../x.py"):
            for pattern in ("**", "*", "*.py", "x.py", "**/x.py", "*/x.py"):
                with self.subTest(path=path, pattern=pattern):
                    self.assertFalse(allow_rule_matches(path, [pattern]))
        self.assertFalse(allow_rule_matches("~/a/../../src/a.py", ["src/**"]))
        self.assertFalse(allow_rule_matches("~/../x", ["~/**"]))
        self.assertFalse(allow_rule_matches("C:x/../../y", ["C:*"]))

    def test_the_same_dot_dot_in_the_pattern_admits_it(self):
        self.assertTrue(allow_rule_matches("../shared/a.py", ["../shared/**"]))
        self.assertTrue(allow_rule_matches("src/../../shared/a.py", ["../shared/**"]))
        self.assertFalse(allow_rule_matches("../../shared/a.py", ["../shared/**"]))
        self.assertFalse(allow_rule_matches("../shared/../../x", ["../*"]))
        # The ".." parts count only after the same start.
        self.assertFalse(allow_rule_matches("~/../shared/a.py", ["../shared/**"]))
        self.assertFalse(allow_rule_matches("C:../shared/a.py", ["../shared/**"]))
        self.assertTrue(allow_rule_matches("~/../shared/a.py", ["~/../shared/**"]))

    def test_a_pattern_with_dots_is_read_as_a_path(self):
        # policy generate writes paths from a trace as literals.
        self.assertTrue(allow_rule_matches("./src/a.py", ["./src/a.py"]))
        self.assertTrue(allow_rule_matches("src/../x", ["src/../x"]))
        self.assertTrue(allow_rule_matches("x", ["./x"]))
        # A ".." after a wildcard part is not resolved, so it admits nothing more.
        self.assertFalse(allow_rule_matches("src/x", ["src/*/../x"]))

    def test_windows_shapes(self):
        self.assertFalse(allow_rule_matches(r"C:\w\..\etc\x", ["C:/w/**"]))
        self.assertTrue(allow_rule_matches(r"C:\w\src\.\a.py", ["C:/w/src/**"]))
        # The share root is read as macOS and Linux read it, the reading that
        # climbs highest, so an allow rule on the share does not admit it.
        self.assertFalse(allow_rule_matches(r"\\server\share\..\x", ["//server/share/**"]))
        self.assertTrue(allow_rule_matches(r"\\server\share\a\..\x", ["//server/share/**"]))

    def test_paths_without_dots_match_as_before(self):
        for path, patterns in (
            ("src/a.py", ["src/**"]), ("config/.env", [".env"]), ("README.md", ["src/**"]),
            ("/w/src/a.py", ["/w/src/**"]), ("/etc/passwd", ["**"]), ("~/x", ["~/*"]),
            (r"src\a.py", ["src/*"]), ("src/", ["src/*"]), ("pages/[id].tsx", ["pages/[[]id].tsx"]),
        ):
            with self.subTest(path=path, patterns=patterns):
                self.assertEqual(allow_rule_matches(path, patterns), _glob_match(path, patterns))


class TestDenyRules(unittest.TestCase):
    """A deny rule matches the path as given or with "." and ".." resolved."""

    def test_a_dot_dot_into_the_denied_folder_is_caught(self):
        for path in ("/w/../etc/passwd", "/w/./../etc/passwd", "/w//../etc/passwd", "/etc/passwd"):
            with self.subTest(path=path):
                self.assertTrue(deny_rule_matches(path, ["/etc/**"]))
        self.assertTrue(deny_rule_matches("x/../.env", [".env"]))
        self.assertTrue(deny_rule_matches("src/../secrets/a", ["secrets/**"]))

    def test_an_unrelated_path_is_not_caught(self):
        for path in ("/w/etc/passwd", "/w/a/../b", "src/a.py", "../etc/passwd"):
            with self.subTest(path=path):
                self.assertFalse(deny_rule_matches(path, ["/etc/**"]))
        self.assertFalse(deny_rule_matches("/etc/passwd", []))

    def test_resolving_never_removes_a_match(self):
        # The path as given still matches, even where the resolved one does not.
        self.assertTrue(deny_rule_matches("secrets/../a.py", ["secrets/**"]))
        self.assertTrue(deny_rule_matches("src/*/../x", ["src/*/../x"]))

    def test_windows_shapes(self):
        self.assertTrue(deny_rule_matches(r"C:\w\..\etc\x", ["C:/etc/**"]))
        self.assertTrue(deny_rule_matches(r"C:\w\..\etc\x", [r"C:\etc\**"]))
        self.assertTrue(deny_rule_matches(r"\\server\share\..\x", ["//server/x"]))
        # Windows keeps a UNC path in its share.
        self.assertTrue(deny_rule_matches(r"\\server\share\..\secret\x", ["//server/share/secret/**"]))
        self.assertFalse(deny_rule_matches(r"\\server\share\x", ["//server/other/**"]))

    def test_a_double_slash_is_caught_as_posix_reads_it(self):
        self.assertTrue(deny_rule_matches("//etc/passwd", ["/etc/**"]))

    def test_a_start_that_a_tool_reads_as_a_folder_is_resolved_too(self):
        # A tool that does not expand them reads a drive letter, "~" or a
        # "scheme://" start as an ordinary folder, which a ".." can leave.
        for path in (
            "C:x/../secrets/a", "C:/../secrets/a", r"C:x\..\secrets\a", "~x/../secrets/a",
            "~/../secrets/a", "ab://h/../../secrets/a",
        ):
            with self.subTest(path=path):
                self.assertTrue(deny_rule_matches(path, ["secrets/**"]))
        self.assertFalse(deny_rule_matches("~x/secrets/a", ["secrets/**"]))
        for path in ("C:/../.aws/credentials", "~x/../.aws/credentials", "ab://h/../../.aws/credentials"):
            with self.subTest(path=path):
                self.assertTrue(is_sensitive_path(path))

    def test_a_deny_pattern_with_dots_is_read_as_a_path(self):
        self.assertTrue(deny_rule_matches("secrets/a", ["./secrets/**"]))
        self.assertTrue(deny_rule_matches("secrets/a", ["x/../secrets/**"]))


class TestSensitivePathsResolveDots(unittest.TestCase):
    def test_a_dot_dot_does_not_hide_a_sensitive_file(self):
        for path in (
            "x/../.env", "~/.ssh/../.ssh/id_rsa", ".aws/./credentials", ".aws/x/../credentials",
            "/home/me/.kube//config", r"C:\Users\me\.aws\x\..\credentials",
        ):
            with self.subTest(path=path):
                self.assertTrue(is_sensitive_path(path))

    def test_a_path_that_names_a_sensitive_file_stays_sensitive(self):
        self.assertTrue(is_sensitive_path(".ssh/../notes.txt"))

    def test_an_ordinary_path_is_not_sensitive(self):
        for path in ("src/a.py", "src/../README.md", "docs/./guide.md"):
            with self.subTest(path=path):
                self.assertFalse(is_sensitive_path(path))

    def test_capture_config_checks_resolve_dots(self):
        self.assertTrue(is_capture_config_path(".claude/x/../settings.json"))
        self.assertTrue(is_capture_config_folder(".claude/."))
        self.assertFalse(is_capture_config_folder(".claude/.."))


if __name__ == "__main__":
    unittest.main()
