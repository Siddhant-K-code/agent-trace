"""Tests for examples/ci/agent-eval.yml.

Following the example's setup must leave the Action a session to score and a
baseline whose scores it compares.
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry

from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "ci" / "agent-eval.yml"
SRC = str(ROOT / "src")

CONFIG = (
    "evals:\n"
    "  - name: tool-calls\n"
    "    scorer: tool_call_count\n"
    "    threshold: 50\n"
    "    fail_on: above\n"
    "  - name: no-errors\n"
    "    scorer: error_count\n"
    "    threshold: 0\n"
    "    fail_on: above\n"
)


def _save_args(text):
    match = re.search(r"^#.*?agent-strace (eval [^\n]*--save-baseline \S+)", text, re.M)
    if match is None:
        raise AssertionError("the header shows no command that saves a baseline")
    return shlex.split(match.group(1))


def _action_inputs(text):
    """Return the inputs the eval step passes, with action.yml's defaults."""
    inputs = {"config": ".agent-evals.yaml", "trace-dir": ".agent-traces", "tolerance": "0.05"}
    block = re.search(r"uses: Siddhant-K-code/agent-trace@\S+\n( +)with:\n((?:\1  .+\n)+)", text)
    for line in block.group(2).splitlines():
        name, _, value = line.strip().partition(": ")
        inputs[name] = value.strip('"')
    return inputs


def _trigger_paths(text):
    block = re.search(r"^    paths:\n((?:      - .+\n)+)", text, re.M).group(1)
    return [line.strip()[2:].strip('"') for line in block.splitlines()]


def _matches_path_filter(name, pattern):
    """GitHub's paths filter: * stops at a slash, ** does not."""
    regex = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    return re.fullmatch(regex, name) is not None


def _add_session(trace_dir, session_id, started_at, tool_calls):
    store = TraceStore(trace_dir)
    store.create_session(SessionMeta(session_id=session_id, started_at=started_at))
    for index in range(tool_calls):
        store.append_event(session_id, TraceEvent(
            event_type=EventType.TOOL_CALL,
            timestamp=started_at + index + 1,
            session_id=session_id,
            data={"tool_name": "Read", "arguments": {"file_path": f"src/f{index}.py"}},
        ))


def _agent_strace(cwd, *argv):
    env = _no_telemetry.without_telemetry({
        key: value
        for key, value in os.environ.items()
        if not key.startswith("AGENT_STRACE_")
        and key not in ("AGENT_TRACE_DIR", "GITHUB_STEP_SUMMARY")
    })
    env["PYTHONPATH"] = os.pathsep.join(item for item in (SRC, env.get("PYTHONPATH", "")) if item)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-m", "agent_trace.entry", *argv],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", env=env,
        stdin=subprocess.DEVNULL, timeout=120,
    )


def _action_eval(cwd, inputs):
    """Run the command that action.yml's Run evals step runs."""
    args = ["--config", inputs["config"], "--tolerance", inputs["tolerance"]]
    if inputs.get("baseline"):
        args += ["--baseline", inputs["baseline"]]
    return _agent_strace(cwd, "--trace-dir", inputs["trace-dir"], "eval", *args)


def _git(cwd, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=120,
    )


class TestAgentEvalExample(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.text = EXAMPLE.read_text(encoding="utf-8")
        self.inputs = _action_inputs(self.text)

    def _set_up_project(self, project):
        (project / self.inputs["config"]).write_text(CONFIG, encoding="utf-8")
        _add_session(project / self.inputs["trace-dir"], "s1-baseline", 1_000.0, tool_calls=4)
        saved = _agent_strace(project, *_save_args(self.text))
        self.assertEqual(saved.returncode, 0, saved.stdout + saved.stderr)

    def test_saved_baseline_catches_a_regression(self):
        self._set_up_project(self.root)
        same = _action_eval(self.root, self.inputs)
        self.assertEqual(same.returncode, 0, same.stdout + same.stderr)

        _add_session(self.root / self.inputs["trace-dir"], "s2-regressed", 2_000.0, tool_calls=8)
        regressed = _action_eval(self.root, self.inputs)
        output = regressed.stdout + regressed.stderr
        self.assertEqual(regressed.returncode, 1, output)
        self.assertIn("regressed from baseline", output)

    @unittest.skipUnless(shutil.which("git"), "git binary not available")
    def test_commit_steps_give_a_fresh_checkout_its_session_and_baseline(self):
        repo = self.root / "repo"
        repo.mkdir()
        self.assertEqual(_git(repo, "init", "-q").returncode, 0)
        self._set_up_project(repo)

        adds = re.findall(r"^#\s+git (add .+)$", self.text, re.M)
        self.assertTrue(adds, "the header shows no git add commands")
        for line in adds:
            added = _git(repo, *shlex.split(line.replace("<session-id>", "s1-baseline")))
            self.assertEqual(added.returncode, 0, f"git {line}: {added.stderr}")
        committed = _git(
            repo, "-c", "user.name=agent-trace", "-c", "user.email=agent-trace@example.com",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", "Add the agent eval",
        )
        self.assertEqual(committed.returncode, 0, committed.stderr)

        clone = self.root / "clone"
        cloned = _git(self.root, "clone", "-q", str(repo), str(clone))
        self.assertEqual(cloned.returncode, 0, cloned.stderr)
        result = _action_eval(clone, self.inputs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        patterns = _trigger_paths(self.text)
        committed_files = _git(clone, "ls-files").stdout.splitlines()
        self.assertEqual(
            [name for name in committed_files
             if not any(_matches_path_filter(name, pattern) for pattern in patterns)],
            [],
            "a PR that changes these files does not run the workflow",
        )


if __name__ == "__main__":
    unittest.main()
