"""Git output is read as UTF-8, whatever the locale encoding is.

Each value under test also holds a lone 0x81, which is not valid UTF-8. So a
helper that decodes git output strictly fails these tests in a UTF-8 locale too.
TestUnderNonUtf8Locale runs them again where the locale encoding is not UTF-8.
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

from agent_trace import (
    attribution,
    cognitive_debt,
    global_scope,
    oncall,
    pr_comment,
    shadow_ai,
    team_report,
)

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
            ("shadow_ai", lambda: shadow_ai._git(Path(self.repo), *args).strip()),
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

    def test_log_text_when_the_repository_sets_another_log_encoding(self):
        with (Path(self.repo) / ".git" / "config").open("ab") as config:
            config.write(
                "[user]\n\temail = café@example.com\n"
                "[i18n]\n\tlogOutputEncoding = ISO-8859-1\n".encode()
            )
        (Path(self.repo) / "app.py").write_bytes(b"pass\n")
        self.git("add", "app.py")
        self.git("commit", "-q", "--no-verify", "-F", "-", stdin="Fix café\n".encode())
        self.assertEqual(self.git("log", "--format=%s").strip(), b"Fix caf\xe9")
        self.assertEqual(shadow_ai._git_log(Path(self.repo), "", "%s"), ["Fix café"])
        # Not 0: git reads --since=@0 as the current time.
        log = cognitive_debt._review_log(self.repo, "app.py", 1_000_000_000)
        self.assertIn("Fix café", log)
        self.assertEqual(team_report._author_for_file("app.py", self.repo), "café@example.com")


class TestUnderNonUtf8Locale(unittest.TestCase):
    """In a UTF-8 locale, the tests above also pass without encoding="utf-8"."""

    def test_git_output_is_read_as_utf8(self):
        env = {**os.environ, "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "LC_ALL": "C"}
        encoding = subprocess.run(
            [sys.executable, "-c",
             "import codecs, locale; print(codecs.lookup(locale.getpreferredencoding(False)).name)"],
            capture_output=True, encoding="utf-8", env=env, timeout=60, check=True,
        ).stdout.strip()
        if encoding == "utf-8":
            self.skipTest("the locale encoding is UTF-8 here")
        result = subprocess.run(
            [sys.executable, __file__, "TestGitOutputEncoding"],
            capture_output=True, encoding="utf-8", errors="replace", env=env, timeout=120,
        )
        self.assertEqual(result.returncode, 0, f"locale encoding {encoding}\n{result.stderr}")


if __name__ == "__main__":
    unittest.main()
