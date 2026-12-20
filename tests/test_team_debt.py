"""Tests for scripts/team-debt.sh, the Action's cognitive-debt-team step."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

try:
    from _no_telemetry import without_telemetry
    from _planted_modules import plant_modules
    from test_entire_checkpoint import (
        CLAUDE_ID,
        LEGACY_B,
        PROMPT,
        _claude_lines,
        _EntireRepo,
        _session,
    )
except ImportError:  # pragma: no cover - run as a package module
    from tests._no_telemetry import without_telemetry
    from tests._planted_modules import plant_modules
    from tests.test_entire_checkpoint import (
        CLAUDE_ID,
        LEGACY_B,
        PROMPT,
        _claude_lines,
        _EntireRepo,
        _session,
    )

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "team-debt.sh"
GIT_AI_REF = "refs/notes/ai"
# Before the Entire sessions in the fixtures start, and after the old base.
WINDOW = "2025-12-01T00:00:00+00:00"
OLD = "2025-11-01T00:00:00+00:00"

# Logs each call, then runs the CLI. SHIM_TEXT replaces the text report, and
# SHIM_FAIL_DEBT makes cognitive-debt fail.
_SHIM = """#!{python}
import json, os, sys
sys.path.insert(0, {src!r})
args = sys.argv[1:]
with open(os.environ["SHIM_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if "cognitive-debt" in args:
    with open(os.environ["SHIM_LOG"] + ".token", "a", encoding="utf-8") as log:
        log.write(os.environ.get("AGENT_STRACE_GITHUB_TOKEN", "") + "\\n")
    if os.environ.get("SHIM_FAIL_DEBT"):
        sys.exit(1)
from agent_trace.cli import main
sys.argv = ["agent-strace"] + args
try:
    main()
    code = 0
except SystemExit as exc:
    code = exc.code
if "cognitive-debt" in args and os.environ.get("SHIM_TEXT") is not None and not code:
    with open(args[args.index("--output") + 1], "w", encoding="utf-8") as out:
        out.write(os.environ["SHIM_TEXT"])
sys.exit(code)
"""


@unittest.skipUnless(shutil.which("bash") and shutil.which("git"), "bash and git are required")
@unittest.skipIf(os.name == "nt", "the shim runs as a POSIX executable")
class TestTeamDebt(_EntireRepo):
    def setUp(self):
        super().setUp()
        # The base commit predates the window, so the window's range is base..HEAD.
        self.git("commit", "-q", "--amend", "--allow-empty", "--no-edit",
                 env={"GIT_AUTHOR_DATE": OLD, "GIT_COMMITTER_DATE": OLD})
        self.base = self.git("rev-parse", "HEAD")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "agent-strace"
        shim.write_text(_SHIM.format(python=sys.executable, src=str(ROOT / "src")))
        shim.chmod(0o755)
        self.log = self.tmp / "calls.log"
        self.output = self.tmp / "github_output"
        self.summary = self.tmp / "summary.md"
        self.out_dir = self.tmp / "team"
        self.origin = self.tmp / "origin.git"
        self.ci = self.tmp / "ci"
        scratch = self.tmp / "scratch"
        scratch.mkdir()
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin))
        keep = ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")
        self.env = without_telemetry({
            **{key: os.environ[key] for key in keep},
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(ROOT / "src"),
            "HOME": str(self.tmp),
            "TMPDIR": str(scratch),
            "SHIM_LOG": str(self.log),
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "AGENT_TRACE_DIR": self.trace_dir,
            "TEAM_DEBT_DIR": str(self.out_dir),
            "COGNITIVE_DEBT_WINDOW": WINDOW,
        })

    def publish(self, *refspecs: str, single_branch: bool = False, depth: int = 0) -> None:
        """Push the branch and *refspecs* to origin, then clone it as CI does."""
        self.git("push", "-q", str(self.origin), "HEAD:refs/heads/main", *refspecs)
        clone = ["clone", "-q", *(["--single-branch"] if single_branch else []),
                 *([f"--depth={depth}", f"file://{self.origin}"] if depth else [str(self.origin)]),
                 str(self.ci)]
        self.git(*clone)

    def run_script(self, cwd: Path | None = None, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT)], cwd=cwd or self.ci, env={**self.env, **env},
            capture_output=True, text=True, timeout=120,
        )

    def ci_git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.ci, capture_output=True, text=True,
                              env=self.env, check=True).stdout.strip()

    def calls(self, command: str) -> list[list[str]]:
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [row for row in rows if command in row]

    def outputs(self) -> dict[str, str]:
        if not self.output.exists():
            return {}
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines() if line)

    def agent_commit(self, *checkpoint_ids: str) -> str:
        """Commit a file the agent wrote, with a git-ai note and Entire trailers."""
        Path(self.repo, "f.py").write_text("".join(f"x{i} = {i}\n" for i in range(5)))
        self.git("add", "f.py")
        sha = self.linked_commit(*checkpoint_ids)
        session = "s_" + "a" * 14
        metadata = {"schema_version": "authorship/3.0.0", "base_commit_sha": "0" * 40,
                    "prompts": {},
                    "sessions": {session: {"agent_id": {"tool": "claude", "id": "conv-1",
                                                        "model": "model-x"}}}}
        note = f"f.py\n  {session}::t_{'b' * 14} 1-5\n---\n{json.dumps(metadata)}\n"
        self.git("notes", "--ref=ai", "add", "-m", note, "HEAD")
        return sha

    def test_imports_window_checkpoints_and_reports_by_repository(self):
        self.checkpoint(CLAUDE_ID, [_session(_claude_lines(), prompts=[PROMPT])])
        self.agent_commit(CLAUDE_ID)
        self.publish("refs/entire/checkpoints/*:refs/entire/checkpoints/*", GIT_AI_REF)

        result = self.run_script(GITHUB_TOKEN="test-token")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rev_range = f"{self.base}..HEAD"
        self.assertIn(f"commits {rev_range} (1).", result.stdout)
        self.assertIn(f"Fetched {GIT_AI_REF} from origin.", result.stdout)
        self.assertIn("Fetched the Entire checkpoint refs for 1 of 1 checkpoints named in the "
                      "window from origin.", result.stdout)
        self.assertNotIn("::error::", result.stdout)
        self.assertEqual(self.calls("import"),
                         [["--trace-dir", self.trace_dir, "import", "--entire", "--commits",
                           rev_range]])
        # One run writes all three reports, so they agree.
        (call,) = self.calls("cognitive-debt")
        self.assertEqual(call[call.index("--format") + 1], "text")
        self.assertEqual(call[call.index("--output") + 1],
                         str(self.out_dir / "cognitive-debt-team.txt"))
        self.assertEqual(call[call.index("--json-output") + 1],
                         str(self.out_dir / "cognitive-debt-team.json"))
        self.assertEqual(call[call.index("--badge-output") + 1],
                         str(self.out_dir / "cognitive-debt-team-badge.json"))
        self.assertEqual(call[call.index("--by") + 1], "repository")
        self.assertEqual(call[call.index("--commits") + 1], rev_range)
        self.assertNotIn("--github-token", call)
        self.assertEqual(call[call.index("--since") + 1], WINDOW)
        self.assertEqual(Path(f"{self.log}.token").read_text().splitlines(), ["test-token"])
        self.assertNotIn("test-token", result.stdout + result.stderr + self.summary.read_text())

        outputs = self.outputs()
        report = json.loads(Path(outputs["cognitive-debt-json-path"]).read_text())
        self.assertEqual(outputs["cognitive-debt-json-path"],
                         str(self.out_dir / "cognitive-debt-team.json"))
        self.assertEqual(outputs["cognitive-debt-badge-path"],
                         str(self.out_dir / "cognitive-debt-team-badge.json"))
        self.assertEqual(outputs["artifacts-dir"], str(self.out_dir))
        self.assertEqual(outputs["cognitive-debt-status"], report["status"])
        self.assertEqual((report["schema_version"], report["scope"]["group_by"]),
                         (1, "repository"))
        self.assertIn("captured_session", {item["source"] for item in report["workflows"]})
        [entry] = report["external_attribution"]
        self.assertEqual((entry["source"], entry["commits_with_notes"]), ("git_ai_notes", 1))
        badge = json.loads(Path(outputs["cognitive-debt-badge-path"]).read_text())
        self.assertEqual(badge["schemaVersion"], 1)

        summary = self.summary.read_text()
        self.assertIn("## Cognitive debt: team view", summary)
        self.assertIn("Commits on the checked-out branch: 1.", summary)
        self.assertEqual(summary.count("\n```\n"), 2)

    def test_legacy_branch_is_fetched_for_checkpoints_without_a_ref(self):
        self.checkpoint(LEGACY_B, [_session(_claude_lines())], v1=True)
        self.agent_commit(LEGACY_B)
        self.publish("refs/heads/entire/checkpoints/v1:refs/heads/entire/checkpoints/v1",
                     single_branch=True)

        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Fetched the legacy Entire branch refs/heads/entire/checkpoints/v1",
                      result.stdout)
        self.assertNotIn("::notice::Not every Entire checkpoint", result.stdout)
        report = json.loads((self.out_dir / "cognitive-debt-team.json").read_text())
        self.assertTrue(report["workflows"])

    def test_no_fetch_when_review_fetch_agent_refs_is_false(self):
        self.checkpoint(CLAUDE_ID, [_session(_claude_lines(), prompts=[PROMPT])])
        self.agent_commit(CLAUDE_ID)
        self.publish("refs/entire/checkpoints/*:refs/entire/checkpoints/*", GIT_AI_REF)

        result = self.run_script(REVIEW_FETCH_AGENT_REFS="false")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Fetched", result.stdout)
        self.assertEqual(self.ci_git("for-each-ref", "refs/entire", GIT_AI_REF), "")
        # The checkpoint is not in the clone, so the import reads nothing.
        self.assertIn("::notice::Not every Entire checkpoint named in the window was imported",
                      result.stdout)
        self.assertTrue((self.out_dir / "cognitive-debt-team.json").exists())

    def test_window_without_commits_still_reports(self):
        self.publish()

        result = self.run_script(COGNITIVE_DEBT_WINDOW="30d")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("No commits on the checked-out branch in the window", result.stdout)
        self.assertEqual(self.calls("import"), [])
        self.assertEqual(self.outputs()["cognitive-debt-status"], "unknown")
        self.assertIn("Commits on the checked-out branch: 0.", self.summary.read_text())

    def test_modules_in_the_checkout_are_not_imported(self):
        self.publish()
        marker = self.tmp / "imported.log"
        plant_modules(self.ci, marker)

        result = self.run_script(COGNITIVE_DEBT_WINDOW="30d")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("::error::", result.stdout)
        self.assertEqual(self.outputs()["cognitive-debt-status"], "unknown")
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")
        # The empty directory window_bounds ran in is gone.
        self.assertEqual(list((self.tmp / "scratch").iterdir()), [])

    def test_window_with_too_many_commits_skips_the_import(self):
        stream = "".join(
            f"commit refs/heads/main\ncommitter t <dev@example.com> {int(time.time())} +0000\n"
            f"data 2\nc\n{'from ' + self.base + chr(10) if i == 0 else ''}\n"
            for i in range(501)
        )
        self.git("fast-import", "--quiet", input=stream)
        self.git("reset", "-q", "--hard", "refs/heads/main")
        self.publish()

        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("commits " + f"{self.base}..HEAD (more than 500).", result.stdout)
        self.assertIn("::notice::The window has more than 500 commits", result.stdout)
        self.assertEqual(self.calls("import"), [])
        self.assertIn("Commits on the checked-out branch: more than 500.",
                      self.summary.read_text())

    def test_invalid_window_fails_before_any_report(self):
        self.publish()
        future = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 10 * 86400))
        for window in ("bogus", "infd", "nand", "-5d", future, "$(touch pwned)"):
            with self.subTest(window=window):
                self.output.write_text("")
                result = self.run_script(COGNITIVE_DEBT_WINDOW=window)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("::error::cognitive-debt-window must be a duration such as 30d",
                              result.stdout)
                self.assertEqual(self.outputs(), {})
                self.assertEqual(self.calls("cognitive-debt"), [])
        self.assertFalse((self.ci / "pwned").exists())

    def test_shallow_clone_fails_with_a_fix(self):
        self.agent_commit()
        self.publish(depth=1)

        result = self.run_script()

        self.assertEqual(result.returncode, 2)
        self.assertIn("::error::cognitive-debt-team needs the full history, and this clone is "
                      "shallow. Set fetch-depth: 0 on actions/checkout.", result.stdout)
        self.assertEqual((self.outputs(), self.calls("cognitive-debt")), ({}, []))

    def test_needs_a_checkout(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        result = self.run_script(cwd=empty, GIT_CEILING_DIRECTORIES=str(self.tmp))
        self.assertEqual(result.returncode, 2)
        self.assertIn("::error::cognitive-debt-team needs the repository", result.stdout)

    def test_invalid_fetch_mode_fails(self):
        self.publish()
        result = self.run_script(REVIEW_FETCH_AGENT_REFS="TRUE")
        self.assertEqual(result.returncode, 2)
        self.assertIn("::error::review-fetch-agent-refs must be auto, true, or false.",
                      result.stdout)

    def test_pull_request_warns_and_still_reports(self):
        self.publish()
        for event in ("pull_request", "pull_request_target", "merge_group"):
            with self.subTest(event=event):
                result = self.run_script(GITHUB_EVENT_NAME=event)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"::warning::cognitive-debt-team reads the reviews of merged pull "
                              f"requests, so on {event} it cannot see", result.stdout)
                self.assertTrue((self.out_dir / "cognitive-debt-team.json").exists())
        result = self.run_script(GITHUB_EVENT_NAME="schedule")
        self.assertNotIn("::warning::", result.stdout)

    def test_unreadable_records_are_left_out(self):
        self.agent_commit()
        self.publish(GIT_AI_REF)
        records = "$(touch pwned).jsonl"

        result = self.run_script(REVIEW_AGENT_TRACE_RECORDS=records)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("::notice::Cognitive debt leaves out "
                                             "review-agent-trace-records, which could not be "
                                             "read."), 1)
        self.assertEqual(["--agent-trace-records" in call for call in self.calls("cognitive-debt")],
                         [True, False])
        report = json.loads((self.out_dir / "cognitive-debt-team.json").read_text())
        self.assertEqual(report["external_attribution"][0]["source"], "git_ai_notes")
        self.assertFalse((self.ci / "pwned").exists())

    def test_summary_fence_outlasts_backticks_in_the_report(self):
        self.publish()
        text = "src/````evil.py\n```\n## injected\n"

        result = self.run_script(SHIM_TEXT=text)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        summary = self.summary.read_text()
        fence = "`````"
        self.assertEqual(summary.split("\n").count(fence), 2)
        body = summary.split(fence + "\n", 1)[1].rsplit("\n" + fence + "\n", 1)[0]
        self.assertEqual(body + "\n", text)

    def test_failed_report_fails_the_step(self):
        self.publish()
        result = self.run_script(SHIM_FAIL_DEBT="1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("::error::The team cognitive debt report was not generated.", result.stdout)
        self.assertEqual(set(self.outputs()), {"artifacts-dir"})
        for name in ("cognitive-debt-team.json", "cognitive-debt-team-badge.json",
                     "cognitive-debt-team.txt"):
            self.assertFalse((self.out_dir / name).exists(), name)

    def test_script_hygiene(self):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#!/usr/bin/env bash\n"))
        self.assertIn("set -euo pipefail", text)
        self.assertNotIn("eval ", text)
        self.assertNotIn("${{", text)
        self.assertNotIn("\u2014", text)


if __name__ == "__main__":
    unittest.main()
