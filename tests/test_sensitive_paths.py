"""Tests for the "**" glob matcher in sensitive_paths."""

import fnmatch
import itertools
import random
import unittest
from unittest import mock

from agent_trace.sensitive_paths import _glob_match, _match_parts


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


if __name__ == "__main__":
    unittest.main()
