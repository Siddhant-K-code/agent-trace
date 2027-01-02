"""Regression tests for evidence linked to a recorded git command."""

import unittest
from unittest.mock import patch

try:
    import _no_telemetry  # noqa: F401
except ImportError:
    from tests import _no_telemetry  # noqa: F401

from agent_trace.git_activity import broad_commits, swept_files


class TestGitActivity(unittest.TestCase):
    def test_broad_index_is_consumed_by_one_commit(self):
        for stage in ("git add .", "git add -u", "git add -A"):
            with self.subTest(stage=stage):
                calls = [("/repo", stage, ""), ("/repo", "git commit -m first", "[main abc1234] first"),
                         ("/repo", "git commit -m second", "[main def5678] second")]
                self.assertEqual(broad_commits(calls), {"abc1234"})
        self.assertEqual(broad_commits([("/repo", "git commit -am test", "[main abc1234] test")]), {"abc1234"})

    def test_directory_options_in_a_chain_and_root_commit(self):
        command = "git -C repo add . && git -C repo commit -m first"
        self.assertEqual(broad_commits([("/repo", command, "[main (root-commit) abc1234] first")]), {"abc1234"})

    def test_message_and_path_are_not_flags(self):
        for command in ("git commit -m -data", "git commit -- -a", "git commit --amend"):
            self.assertFalse(broad_commits([("/repo", command, "[main abc1234] msg")]))

    def test_staging_in_a_different_repository_is_not_carried_over(self):
        for command in ("git -C other add -A && git commit", "git add . && git -C other commit",
                        "cd vendor/lib && git add -A && cd ../.. && git commit"):
            self.assertEqual(broad_commits([("/repo", command, "[main abc1234] msg")]), set())

    def test_no_inference_from_text_or_uncertain_results(self):
        for command in ("echo git commit -a", "git add -A && git reset && git commit",
                        "git add --dry-run . && git commit", "git add src/api.py && git commit",
                        "git commit -a || echo ok", "git commit --dry-run -a"):
            with self.subTest(command=command):
                self.assertEqual(broad_commits([("/repo", command, "[main abc1234] msg")]), set())
        self.assertEqual(broad_commits([("/repo", "git commit -a", "unrelated abc1234")]), set())

    def test_multiple_results_or_unreadable_history_are_quiet(self):
        output = "[main abcdef1] first\n[main abcdef2] next"
        self.assertFalse(broad_commits([("/repo", "git commit -a", output)]))
        with patch("agent_trace.git_activity._git", return_value=None) as git:
            self.assertFalse(swept_files({"abcd"}, "base...head", ["x"]))
            self.assertFalse(swept_files({"abcd"}, "--all", ["x"]))
            self.assertEqual(git.call_count, 1)

    @patch("agent_trace.git_activity._git")
    def test_files_require_an_unambiguous_commit_in_the_range(self, git):
        git.return_value = "abcd" + "1" * 36 + "\nabcd" + "2" * 36 + "\n"
        for prefix in ("abcd", "deadbeef"):
            self.assertEqual(swept_files({prefix}, "main...HEAD", [".env"]), [])
        self.assertEqual(git.call_count, 2)

    @patch("agent_trace.git_activity._git")
    def test_paths_and_ids_only_with_sensitive_names_first(self, git):
        oid = "abcd" + "1" * 36
        paths = ["app.py", ".env", "cert.pem", "dev.key", ".claude/settings.local.json", "other.local.json"]
        git.side_effect = [oid + "\n", "\0".join(paths) + "\0"]
        items = swept_files({"abcd"}, "main...HEAD", paths)
        self.assertEqual([item["path"] for item in items if item["sensitive"]], sorted(paths[1:]))
        self.assertEqual(items[-1], {"path": "app.py", "commit": oid, "sensitive": False})
