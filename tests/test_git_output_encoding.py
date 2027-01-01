"""Git output is read as UTF-8, whatever the locale encoding is.

Each value under test also holds a lone 0x81, which is not valid UTF-8. So a
helper that decodes git output strictly fails these tests in a UTF-8 locale too.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import attribution, cognitive_debt, global_scope, oncall, pr_comment, team_report

RAW = b"caf\xc3\xa9\x81"
TEXT = "café\ufffd"


class TestGitOutputEncoding(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = temp.name
        self.git("init", "-q")
        # Written as bytes: Windows cannot pass the raw byte as an argument.
        with (Path(self.repo) / ".git" / "config").open("ab") as config:
            config.write(
                b'[remote "origin"]\n\turl = https://example.com/' + RAW + b"/app.git\n"
                b"[user]\n\tname = Dev\n\temail = " + RAW + b"@example.com\n"
                b"[core]\n\tquotePath = false\n[commit]\n\tgpgsign = false\n"
            )

    def git(self, *args: str, stdin: bytes = b"") -> bytes:
        return subprocess.run(
            ["git", "-C", self.repo, *args], input=stdin, check=True, capture_output=True,
        ).stdout

    def test_git_helpers(self):
        args = ("remote", "get-url", "origin")
        url = f"https://example.com/{TEXT}/app.git"
        for name, read in (
            ("attribution", lambda: attribution._detect_git_context(self.repo)[0]),
            ("cognitive_debt", lambda: cognitive_debt._git(self.repo, *args)),
            ("global_scope", lambda: global_scope.run_git(Path(self.repo), *args).stdout.strip()),
            ("pr_comment", lambda: pr_comment._git(self.repo, *args)),
            ("team_report", lambda: team_report._git(self.repo, *args)),
        ):
            with self.subTest(name):
                self.assertEqual(read(), url)

    def test_oncall_helpers(self):
        blob = self.git("hash-object", "-w", "--stdin", stdin=b"one\ntwo\n").strip()
        self.git("update-index", "--index-info", stdin=b"100644 " + blob + b"\t" + RAW + b".py\n")
        self.git("commit", "-q", "--no-verify", "-m", "Add a file")
        self.assertEqual(oncall._git_user_email(self.repo), f"{TEXT}@example.com")
        self.assertEqual(
            oncall._git_author_files(self.repo, "example.com", "1 day ago"), {f"{TEXT}.py"}
        )
        self.assertEqual(oncall._git_lines_changed(self.repo, ".", 0), 2)


if __name__ == "__main__":
    unittest.main()
