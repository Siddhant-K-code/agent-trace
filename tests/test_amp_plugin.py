"""Exercise the Amp example's Python helper in a disposable Git project."""

import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

try:
    import _no_telemetry
except ImportError:  # run as a package module
    from tests import _no_telemetry

SUITE = """\
import unittest
from settings import FREE_OVER

class Checkout(unittest.TestCase):
    def test_shipping(self):
        print("sensitive test output")
        self.assertLessEqual(FREE_OVER, 50, "sensitive test assertion")
"""


class AmpPluginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.repo = home / "checkout sample"
        self.probe = self.repo / ".amp/plugins/agent-trace/probe.py"
        self.probe.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / "examples/amp/agent-trace/probe.py", self.probe)
        self.env = _no_telemetry.without_telemetry({
            key: value for key, value in os.environ.items()
            if not key.startswith(("GIT_", "AGENT_TRACE_", "AGENT_STRACE_"))
        })
        self.env.update(
            HOME=str(home), PYTHONPATH=str(ROOT / "src"),
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="Tester", GIT_AUTHOR_EMAIL="tester@example.org",
            GIT_COMMITTER_NAME="Tester", GIT_COMMITTER_EMAIL="tester@example.org",
        )
        self.git("init", "-q", "-b", "main")
        (self.repo / ".git/info/exclude").write_text(".amp/\n")
        (self.repo / "settings.py").write_text("FREE_OVER = 50\n")
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-qb", "feature")
        self.suite = self.repo / "test_shipping.py"
        self.suite.write_text(SUITE)
        self.commit()

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.repo, env=self.env, text=True, stderr=subprocess.PIPE,
        ).strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "checkout")

    def check(self, mode, thread="T-checkout"):
        run = subprocess.run(
            [sys.executable, str(self.probe), mode, thread],
            cwd=self.repo, env=self.env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("sensitive test", run.stdout + run.stderr)
        return json.loads(run.stdout)

    def test_rebase_changes_settings_then_rerun_fails(self):
        first = self.check("test")
        self.assertEqual((first["outcome"], first["match"], first["action"]),
                         ("passed", "exact", "matches"))
        self.git("checkout", "-q", "main")
        (self.repo / "settings.py").write_text("FREE_OVER = 100\n")
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-q", "feature")
        self.git("rebase", "origin/main")
        stale = self.check("compare")
        self.assertEqual(stale["test_base"], first["candidate"])
        self.assertEqual(stale["candidate"], self.git("rev-parse", "HEAD"))
        self.assertEqual((stale["match"], stale["action"]), ("surroundings_changed", "rerun"))
        failed = self.check("test")
        self.assertEqual((failed["outcome"], failed["match"], failed["action"]),
                         ("failed", "exact", "stop"))
        self.assertEqual(self.check("compare")["session"], failed["session"])
        logs = list((self.repo / ".git").rglob("events.ndjson"))
        self.assertEqual(len(logs), 2)
        for log in logs:
            self.assertNotIn("sensitive test", log.read_text())

    def test_only_this_threads_evidence_can_match_a_clean_tree(self):
        self.assertEqual(self.check("compare")["action"], "stop")
        self.check("test")
        self.assertEqual(self.check("compare", "T-other")["action"], "stop")
        self.git("commit", "--amend", "-qm", "same tree")
        self.assertEqual(self.check("compare")["action"], "matches")
        extra = self.repo / "extra.py"
        extra.write_text("x = 1\n")
        self.assertEqual(self.check("compare")["action"], "stop")
        extra.unlink()
        self.suite.write_text(SUITE + "# edit\n")
        self.assertEqual(self.check("compare")["action"], "stop")
        self.commit()
        changed = self.check("compare")
        self.assertEqual((changed["match"], changed["action"]), ("changed", "rerun"))

    def test_interrupted_run_supersedes_a_pass(self):
        from agent_trace.models import SessionMeta
        from agent_trace.store import TraceStore

        self.assertEqual(self.check("test")["action"], "matches")
        log, = (self.repo / ".git").rglob("events.ndjson")
        TraceStore(log.parent.parent).create_session(SessionMeta(agent_name="amp-unittest"))
        result = self.check("compare")
        self.assertEqual((result["outcome"], result["action"]), ("unknown", "stop"))

    def test_same_size_edit_cannot_reuse_old_bytecode(self):
        settings = self.repo / "settings.py"
        stamp = settings.stat().st_mtime_ns
        with (self.repo / ".git/info/exclude").open("a") as exclude:
            exclude.write("__pycache__/\n")
        py_compile.compile(str(settings), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        settings.write_text("FREE_OVER = 60\n")
        os.utime(settings, ns=(stamp, stamp))
        self.commit()
        result = self.check("test")
        self.assertEqual((result["outcome"], result["action"]), ("failed", "stop"))

    def test_compare_cannot_certify_a_hidden_change(self):
        self.assertEqual(self.check("test")["action"], "matches")
        self.git("update-index", "--assume-unchanged", "settings.py")
        (self.repo / "settings.py").write_text("FREE_OVER = 100\n")
        self.assertEqual(self.git("status", "--porcelain"), "")
        result = self.check("compare")
        self.assertEqual((result["match"], result["action"]), ("unknown", "stop"))

    def test_empty_and_skipped_suites_cannot_match(self):
        failing = SUITE.replace("assertLessEqual", "assertGreater")
        cases = {
            "empty": "",
            "all skipped": SUITE.replace("class Checkout", "@unittest.skip('later')\nclass Checkout"),
            "only expected failures": failing.replace("class Checkout", "@unittest.expectedFailure\nclass Checkout"),
            "ambiguous output": SUITE + "\nimport atexit, sys\natexit.register(sys.stderr.write, 'extra')\n",
        }
        for name, suite in cases.items():
            with self.subTest(suite=name):
                self.suite.write_text(suite)
                self.commit()
                result = self.check("test")
                self.assertEqual(result["action"], "stop")
                if name != "empty":  # Empty discovery exits 5 on recent Python versions.
                    self.assertEqual(result["exit_code"], 0)
                self.assertNotEqual(result["outcome"], "passed")
                self.assertNotEqual(result["validation"], "present")
