"""Tests for the GitLab CI/CD component in templates/agent-review.yml.

The tests read the template line by line, without a YAML library, substitute
its inputs the way GitLab does, and run the job's variables and script in a
shell against a local origin repository.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    from _no_telemetry import without_telemetry
except ImportError:  # pragma: no cover - run as a package module
    from tests._no_telemetry import without_telemetry

from agent_trace.review_note import TRUST_TEXT
from agent_trace.store import TraceStore

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "templates" / "agent-review.yml"
INPUT = re.compile(r"\$\[\[\s*inputs\.([A-Za-z0-9_-]+)\s*\]\]")

CHECKPOINT = "01JABCDEFGHJKMNPQRSTVWXYZA"
# Entire may write the shard in either case.
CHECKPOINT_REF = f"refs/entire/checkpoints/{CHECKPOINT[-2:].lower()}/{CHECKPOINT}"
UNNAMED_REF = "refs/entire/checkpoints/21/abcdef654321"
NOTES_REF = "refs/notes/agent-strace"
GIT_AI_REF = "refs/notes/ai"
LEGACY_BRANCH = "refs/heads/entire/checkpoints/v1"
LEGACY_FETCHED = "refs/remotes/agent-review/entire/checkpoints/v1"
FORK_URL = "https://git.example.test/fork/r"
# Variables a CI runner sets that review reads to find the branch and head.
# The author's local run must not see the runner's own pull request.
_RUNNER_PREFIXES = ("GITHUB_", "GH_", "CI_", "GITLAB_", "BITBUCKET_", "SYSTEM_", "BUILD_",
                    "GERRIT_")

_SHIM = """#!{python}
import json, os, sys
with open(os.environ["SHIM_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\\n")
if os.path.basename(sys.argv[0]) == "agent-strace":
    sys.exit(int(os.environ.get("SHIM_EXIT", "0")))
"""

# Stands in for the installed CLI: run this checkout's agent-strace.
_CLI_SHIM = """#!{python}
import sys
sys.path.insert(0, {src!r})
from agent_trace.cli import main
sys.argv = ["agent-strace"] + sys.argv[1:]
main()
"""


def _scalar(text: str) -> str:
    """Return a plain or double-quoted YAML scalar as a string."""
    return json.loads(text) if text.startswith('"') else text


def _template() -> tuple[dict[str, dict[str, str]], list[str]]:
    """Return the declared inputs and the job's lines."""
    spec, job = TEMPLATE.read_text(encoding="utf-8").split("\n---\n")
    inputs: dict[str, dict[str, str]] = {}
    name = ""
    for line in spec.splitlines():
        if re.fullmatch(r"    [A-Za-z0-9_-]+:", line):
            name = line.strip()[:-1]
            inputs[name] = {}
        elif line.startswith("      ") and name:
            key, _, value = line.strip().partition(": ")
            inputs[name][key] = _scalar(value)
    return inputs, job.splitlines()


def _section(job: list[str], key: str) -> list[str]:
    """Return the lines under the job's *key*, less their indentation."""
    start = job.index(f"  {key}:")
    lines = []
    for line in job[start + 1:]:
        if line and not line.startswith("    "):
            break
        lines.append(line[4:])
    return lines


def _variables(job: list[str]) -> dict[str, str]:
    pairs = (line.split(": ", 1) for line in _section(job, "variables")
             if line and not line.startswith("#"))
    return {key: _scalar(value) for key, value in pairs}


def _script(job: list[str]) -> str:
    """Join the script items, single lines and literal blocks, in order."""
    items: list[list[str]] = []
    for line in _section(job, "script"):
        if line == "- |":
            items.append([])
        elif line.startswith("- "):
            items.append([line[2:]])
        else:
            items[-1].append(line[2:])
    return "\n".join("\n".join(item) for item in items)


def render(**inputs: str) -> tuple[dict[str, str], str]:
    """Return the job's variables and script with *inputs* over the defaults."""
    declared, job = _template()
    values = {name: spec.get("default", "") for name, spec in declared.items()}
    values.update(inputs)

    def interpolate(text: str) -> str:
        return INPUT.sub(lambda match: values[match.group(1)], text)

    variables = {key: interpolate(value) for key, value in _variables(job).items()}
    return variables, interpolate(_script(job))


class TestTemplate(unittest.TestCase):
    def test_every_input_is_declared_and_used(self):
        declared, job = _template()
        text = "\n".join(job)
        used = set(INPUT.findall(text))
        self.assertEqual(text.count("$[["), len(INPUT.findall(text)))
        self.assertEqual(used, set(declared))
        for name, spec in declared.items():
            with self.subTest(input=name):
                self.assertIn("description", spec)
                self.assertIn("default", spec)
                if spec.get("type") == "boolean":
                    self.assertIn(spec["default"], ("true", "false"))
        # Inputs that hold paths and flag values reach the shell only through
        # quoted variables; booleans are compared as strings.
        script = _script(job)
        for name in INPUT.findall(script):
            self.assertIn(declared[name].get("type"), ("boolean", None))
            if declared[name].get("type") == "boolean":
                self.assertIn(f'[ "$[[ inputs.{name} ]]" = true ]', script)
        self.assertEqual(set(INPUT.findall(script)) - {"review-note", "entire", "git-ai",
                                                       "strict-links"},
                         {"args"})

    def test_job_runs_on_merge_requests_and_uploads_the_report(self):
        _, job = _template()
        self.assertEqual(_section(job, "rules"),
                         ['- if: $CI_PIPELINE_SOURCE == "merge_request_event"'])
        self.assertEqual(_variables(job)["GIT_DEPTH"], "0")
        self.assertEqual(_section(job, "artifacts"),
                         ["when: always", "reports:", "  junit: $[[ inputs.junit ]]"])


@unittest.skipUnless(shutil.which("bash") and shutil.which("git"), "bash and git are required")
@unittest.skipIf(os.name == "nt", "the shims run as POSIX executables")
class TestJobScript(unittest.TestCase):
    """Run the job's script in a CI clone of a local origin."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        config = self.tmp / "gitconfig"
        config.write_text("", encoding="utf-8")
        self.git_env = {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(config),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name in ("agent-strace", "pip"):
            self.shim(name, _SHIM)
        self.log = self.tmp / "calls.log"
        self.author = self.tmp / "author"
        self.origin = self.tmp / "origin.git"
        self.ci = self.tmp / "ci"
        self.git(self.tmp, "init", "-q", "-b", "main", str(self.author))
        self.git(self.author, "commit", "-q", "--allow-empty", "-m", "base")
        self.base = self.git(self.author, "rev-parse", "HEAD")
        self.git(self.author, "checkout", "-q", "-b", "feature/review")
        self.git(self.author, "commit", "-q", "--allow-empty", "-m",
                 f"agent change\n\nEntire-Checkpoint: {CHECKPOINT}")
        self.head = self.git(self.author, "rev-parse", "HEAD")
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))

    def shim(self, name: str, text: str) -> None:
        path = self.bin / name
        path.write_text(text.format(python=sys.executable, src=str(ROOT / "src")))
        path.chmod(0o755)

    def git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args], cwd=cwd, input="", capture_output=True,
            text=True, check=True, env={**os.environ, **self.git_env},
        )
        return proc.stdout.strip()

    def add_refs(self) -> None:
        """Add the review note, git-ai notes and Entire checkpoint refs to the author clone."""
        self.git(self.author, "notes", "--ref=agent-strace", "add", "-m", "review note", "HEAD")
        self.git(self.author, "notes", "--ref=ai", "add", "-m", "git-ai note", "HEAD")
        tree = self.git(self.author, "mktree")
        for ref in (CHECKPOINT_REF, UNNAMED_REF):
            checkpoint = self.git(self.author, "commit-tree", tree, "-m", "checkpoint")
            self.git(self.author, "update-ref", ref, checkpoint)

    def publish(self, *refs: str, remote: Path | None = None) -> None:
        """Push the branches and *refs*, then clone the source branch as the runner does."""
        remote = remote or self.origin
        if remote != self.origin:
            self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(remote))
        self.git(self.author, "push", "-q", str(remote), "main", "feature/review", *refs)
        if not self.ci.exists():
            self.git(self.tmp, "clone", "-q", "--single-branch", "--branch", "feature/review",
                     str(self.origin), str(self.ci))
            self.git(self.ci, "checkout", "-q", "--detach", self.head)

    def ci_refs(self) -> list[str]:
        out = self.git(self.ci, "for-each-ref", "--format=%(refname)", "refs/notes/",
                       "refs/entire/", "refs/remotes/agent-review/")
        return out.split()

    def clear_refs(self) -> None:
        for ref in self.ci_refs():
            self.git(self.ci, "update-ref", "-d", ref)

    def calls(self, command: str) -> list[list[str]]:
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return [row for row in rows if row[0] == command]

    def run_job(self, inputs: dict[str, str] | None = None, shell: str = "bash",
                **env: str) -> subprocess.CompletedProcess:
        """Run the job as the runner does: its variables in the environment,
        then every script item in one shell that stops at the first failure."""
        variables, script = render(**(inputs or {}))
        options = "set -eo pipefail" if shell == "bash" else "set -e"
        job = self.tmp / "job.sh"
        job.write_text(f"{options}\n{script}\n", encoding="utf-8")
        ci = {
            "CI_PIPELINE_SOURCE": "merge_request_event",
            "CI_PROJECT_ID": "1",
            "CI_MERGE_REQUEST_IID": "1",
            "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "1",
            "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": "feature/review",
            "CI_MERGE_REQUEST_DIFF_BASE_SHA": self.base,
            "CI_COMMIT_SHA": self.head,
        }
        merged = without_telemetry({
            **self.git_env,
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.tmp),
            "SHIM_LOG": str(self.log),
            **variables, **ci, **env,
        })
        return subprocess.run([shell, str(job)], cwd=self.ci, env=merged,
                              capture_output=True, text=True, timeout=120)

    def review_args(self) -> list[str]:
        [call] = self.calls("agent-strace")[-1:]
        return call[1:]

    def default_args(self, *tail: str) -> list[str]:
        return ["--trace-dir", ".agent-traces", "review", "--junit", "agent-review.junit.xml",
                "--commits", f"{self.base}..{self.head}", *tail]

    def test_defaults_fetch_named_refs_and_run_review(self):
        self.add_refs()
        self.publish(NOTES_REF, GIT_AI_REF, CHECKPOINT_REF, UNNAMED_REF)
        self.assertEqual(self.ci_refs(), [])
        shells = ["bash"] + (["dash"] if shutil.which("dash") else [])
        for shell in shells:
            with self.subTest(shell=shell):
                self.clear_refs()
                job = self.run_job(shell=shell)
                self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
                self.assertEqual(self.calls("pip")[-1][1:],
                                 ["install", "--quiet",
                                  f"agent-strace=={_template()[0]['version']['default']}"])
                self.assertEqual(self.review_args(), self.default_args("--entire", "--from-note"))
                # Only the checkpoint a trailer names is fetched.
                self.assertEqual(sorted(self.ci_refs()),
                                 sorted([NOTES_REF, GIT_AI_REF, CHECKPOINT_REF]))
                for line in (f"Fetched {NOTES_REF} from origin.",
                             f"Fetched {GIT_AI_REF} from origin.",
                             "Fetched 1 of 1 Entire checkpoint refs from origin."):
                    self.assertIn(line, job.stdout)

    def test_each_input_turns_off_its_fetch_and_flag(self):
        self.add_refs()
        self.publish(NOTES_REF, GIT_AI_REF, CHECKPOINT_REF)
        cases = {
            "review-note": (NOTES_REF, "--from-note"),
            "entire": (CHECKPOINT_REF, "--entire"),
            "git-ai": (GIT_AI_REF, None),
        }
        for name, (ref, flag) in cases.items():
            with self.subTest(input=name):
                self.clear_refs()
                job = self.run_job({name: "false"})
                self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
                self.assertNotIn(ref, self.ci_refs())
                self.assertEqual(len(self.ci_refs()), 2)
                args = self.review_args()
                if flag:
                    self.assertNotIn(flag, args)
                self.assertEqual(len([a for a in args if a in ("--entire", "--from-note")]),
                                 1 if flag else 2)

    def test_string_inputs_reach_review(self):
        self.publish()
        job = self.run_job({"review-note": "false", "entire": "false", "git-ai": "false",
                            "trace-dir": "agent traces", "fail-on": "missing,partial",
                            "min-confidence": "high", "junit": "reports/agent review.xml",
                            "args": "--format json --config 'a b.json'", "version": ""})
        self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
        self.assertEqual(self.review_args(), [
            "--trace-dir", "agent traces", "review", "--junit", "reports/agent review.xml",
            "--fail-on", "missing,partial", "--min-confidence", "high",
            "--commits", f"{self.base}..{self.head}", "--format", "json", "--config", "a b.json",
        ])
        self.assertEqual(self.calls("pip")[-1][1:], ["install", "--quiet", "agent-strace"])
        self.assertNotIn("Fetched", job.stdout)

    def test_strict_links_input_passes_the_flag(self):
        self.publish()
        job = self.run_job({"review-note": "false", "entire": "false", "git-ai": "false",
                            "strict-links": "true"})
        self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
        self.assertEqual(self.review_args(), self.default_args("--strict-links"))

    def test_missing_refs_are_notices(self):
        self.publish()
        job = self.run_job()
        self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
        for line in (f"No review note fetched: the merge request's project has no {NOTES_REF}",
                     f"No git-ai notes fetched: the merge request's project has no {GIT_AI_REF}",
                     "No Entire checkpoints fetched: the merge request's project has none of "
                     "the 1 named"):
            self.assertIn(line, job.stdout)
        self.assertEqual(self.ci_refs(), [])
        # review --entire says which checkpoints are not in the clone.
        self.assertEqual(self.review_args(), self.default_args("--entire", "--from-note"))

    def test_review_exit_code_is_the_job_result(self):
        self.publish()
        for code in (1, 2):
            with self.subTest(code=code):
                job = self.run_job(SHIM_EXIT=str(code))
                self.assertEqual(job.returncode, code, job.stderr + job.stdout)

    def test_merged_results_pipeline_reviews_the_source_branch(self):
        self.add_refs()
        self.publish(NOTES_REF, CHECKPOINT_REF)
        job = self.run_job(CI_COMMIT_SHA="f" * 40, CI_MERGE_REQUEST_SOURCE_BRANCH_SHA=self.head)
        self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
        self.assertEqual(self.review_args(), self.default_args("--entire", "--from-note"))

    def test_no_diff_base_still_reads_the_review_note(self):
        self.add_refs()
        self.publish(NOTES_REF, GIT_AI_REF, CHECKPOINT_REF)
        for base in ("", "not-a-sha; rm -rf ."):
            with self.subTest(base=base):
                self.clear_refs()
                job = self.run_job(CI_MERGE_REQUEST_DIFF_BASE_SHA=base)
                self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
                self.assertIn("No merge request diff base, so review runs without --commits.",
                              job.stdout)
                self.assertEqual(self.ci_refs(), [NOTES_REF])
                self.assertEqual(self.review_args(),
                                 ["--trace-dir", ".agent-traces", "review", "--junit",
                                  "agent-review.junit.xml", "--from-note"])

    def test_fork_refs_come_from_the_source_project_then_origin(self):
        self.add_refs()
        self.publish(GIT_AI_REF)
        fork = self.tmp / "fork.git"
        self.publish(NOTES_REF, CHECKPOINT_REF, remote=fork)
        rewrite = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{fork}.insteadOf",
                   "GIT_CONFIG_VALUE_0": f"{FORK_URL}.git"}
        fork_mr = {"CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "2",
                   "CI_MERGE_REQUEST_SOURCE_PROJECT_URL": FORK_URL}
        job = self.run_job(**fork_mr, **rewrite)
        self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
        for line in (f"Fetched {NOTES_REF} from {FORK_URL}.git.",
                     f"Fetched {GIT_AI_REF} from origin.",
                     f"Fetched 1 of 1 Entire checkpoint refs from {FORK_URL}.git."):
            self.assertIn(line, job.stdout)
        self.assertEqual(sorted(self.ci_refs()), sorted([NOTES_REF, GIT_AI_REF, CHECKPOINT_REF]))

        for url in ("file:///srv/fork", "https://git.example.test/../fork/r",
                    "https://git.example.test/fork/r x", "https://git.example.test"):
            with self.subTest(url=url):
                self.clear_refs()
                job = self.run_job(**{**fork_mr, **rewrite,
                                      "CI_MERGE_REQUEST_SOURCE_PROJECT_URL": url})
                self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
                self.assertIn("Not fetching from the merge request's source project: its URL "
                              "is not valid.", job.stdout)
                self.assertEqual(self.ci_refs(), [GIT_AI_REF])

    def test_checkpoints_split_between_fork_and_origin_are_all_fetched(self):
        other = "0123456789ab"
        other_ref = f"refs/entire/checkpoints/{other[-2:]}/{other}"
        self.git(self.author, "commit", "-q", "--allow-empty", "-m",
                 f"second agent change\n\nEntire-Checkpoint: {other}")
        self.head = self.git(self.author, "rev-parse", "HEAD")
        tree = self.git(self.author, "mktree")
        for ref in (CHECKPOINT_REF, other_ref):
            self.git(self.author, "update-ref", ref,
                     self.git(self.author, "commit-tree", tree, "-m", "checkpoint"))
        self.publish(other_ref)
        fork = self.tmp / "fork.git"
        self.publish(CHECKPOINT_REF, remote=fork)
        fork_mr = {"CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "2",
                   "CI_MERGE_REQUEST_SOURCE_PROJECT_URL": FORK_URL,
                   "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{fork}.insteadOf",
                   "GIT_CONFIG_VALUE_0": f"{FORK_URL}.git"}
        shells = ["bash"] + (["dash"] if shutil.which("dash") else [])
        for shell in shells:
            with self.subTest(shell=shell):
                self.clear_refs()
                job = self.run_job(shell=shell, **fork_mr)
                self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
                for line in (f"Fetched 1 of 2 Entire checkpoint refs from {FORK_URL}.git.",
                             "Fetched 1 of 2 Entire checkpoint refs from origin."):
                    self.assertIn(line, job.stdout)
                self.assertNotIn("No Entire checkpoints fetched", job.stdout)
                self.assertEqual(sorted(r for r in self.ci_refs() if r.startswith("refs/entire/")),
                                 sorted([CHECKPOINT_REF, other_ref]))
                self.assertIn("--entire", self.review_args())

        # Once the fork has both, origin is not asked for checkpoints.
        self.git(self.author, "push", "-q", str(fork), other_ref)
        for shell in shells:
            with self.subTest(shell=shell, fork_has="both"):
                self.clear_refs()
                job = self.run_job(shell=shell, **fork_mr)
                self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
                self.assertIn(f"Fetched 2 of 2 Entire checkpoint refs from {FORK_URL}.git.",
                              job.stdout)
                self.assertNotIn("Entire checkpoint refs from origin", job.stdout)

    def test_legacy_branch_is_fetched_when_no_checkpoint_ref_matches(self):
        tree = self.git(self.author, "mktree")
        legacy = self.git(self.author, "commit-tree", tree, "-m", "checkpoints")
        self.git(self.author, "update-ref", LEGACY_BRANCH, legacy)
        self.publish(LEGACY_BRANCH)
        job = self.run_job()
        self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
        self.assertIn("Fetched the legacy Entire branch entire/checkpoints/v1 from origin.",
                      job.stdout)
        self.assertEqual(self.ci_refs(), [LEGACY_FETCHED])
        self.assertIn("--entire", self.review_args())

    def test_range_over_the_commit_cap_skips_checkpoints(self):
        self.add_refs()
        stream = "".join(
            f"commit refs/heads/feature/review\ncommitter t <t@example.com> {n} +0000\n"
            f"data 2\nc\n" + (f"from {self.head}\n" if n == 0 else "") + "\n"
            for n in range(500)
        )
        subprocess.run(["git", "fast-import", "--quiet"], cwd=self.author, input=stream,
                       text=True, check=True, env={**os.environ, **self.git_env})
        # The newest commit names the checkpoint, so the trailer is read.
        self.git(self.author, "commit", "-q", "--allow-empty", "-m",
                 f"agent change\n\nEntire-Checkpoint: {CHECKPOINT}")
        self.head = self.git(self.author, "rev-parse", "HEAD")
        self.publish(CHECKPOINT_REF)
        job = self.run_job()
        self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
        self.assertIn("The merge request has more than 500 commits, so Entire checkpoints are "
                      "not fetched or read.", job.stdout)
        self.assertNotIn(CHECKPOINT_REF, self.ci_refs())
        self.assertEqual(self.review_args(), self.default_args("--from-note"))

    def test_review_reads_the_fetched_note(self):
        try:
            from test_reviewability import BRANCH, _good_session
        except ImportError:  # pragma: no cover - run as a package module
            from tests.test_reviewability import BRANCH, _good_session
        self.assertEqual(BRANCH, "feature/review")
        author_traces = TraceStore(str(self.tmp / "author traces"))
        _good_session(author_traces)
        published = subprocess.run(
            [sys.executable, "-m", "agent_trace.entry", "--trace-dir", str(author_traces.base_dir),
             "review", "--publish-note"],
            cwd=self.author, capture_output=True, text=True,
            env=without_telemetry({
                **{key: value for key, value in os.environ.items()
                   if not key.startswith(_RUNNER_PREFIXES)},
                **self.git_env, "PYTHONPATH": str(ROOT / "src"),
            }),
        )
        self.assertEqual(published.returncode, 0, published.stderr)
        self.publish(NOTES_REF)
        self.shim("agent-strace", _CLI_SHIM)
        job = self.run_job()
        self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
        self.assertIn(TRUST_TEXT, job.stdout)
        junit = (self.ci / "agent-review.junit.xml").read_text(encoding="utf-8")
        self.assertIn("<testsuite", junit)


if __name__ == "__main__":
    unittest.main()
