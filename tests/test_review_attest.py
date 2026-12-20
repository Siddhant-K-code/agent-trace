"""Tests for the review-attest Action input (Issue #772).

The Action signs change-record.json with actions/attest. These tests check
the wiring in action.yml and the predicate the check step writes; the signing
itself runs only on GitHub.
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

try:
    from _no_telemetry import without_telemetry
    from _planted_modules import plant_modules
    from test_reviewability import BRANCH, _SHIM, _good_session
except ImportError:  # pragma: no cover - package-style test discovery
    from tests._no_telemetry import without_telemetry
    from tests._planted_modules import plant_modules
    from tests.test_reviewability import BRANCH, _SHIM, _good_session

from agent_trace.store import TraceStore

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pr-evidence.sh"
PREDICATE_TYPE = "https://siddhant-k-code.github.io/agent-trace/attestations/change-record/v1"
# Any v4 release pinned by commit, so a Dependabot bump within v4 passes. A
# new major needs the docs' permission and privacy statements checked again.
ATTEST_PIN_RE = r"actions/attest@[0-9a-f]{40} # v4\.\d+\.\d+"
PREDICATE_KEYS = {"record", "change", "gate", "generated_by"}
CHANGE_KEYS = {"forge", "ci", "repository", "id", "url", "head_sha", "event", "pipeline_url"}


def _steps(action: str) -> dict[str, str]:
    steps = {}
    for block in action.split("\n    - name: ")[1:]:
        name, _, body = block.partition("\n")
        steps[name] = body
    return steps


class TestActionWiring(unittest.TestCase):
    def setUp(self):
        self.action = (ROOT / "action.yml").read_text(encoding="utf-8")
        self.steps = _steps(self.action)

    def test_input_is_off_by_default(self):
        self.assertRegex(
            self.action, r'\n  review-attest:\n    description: [^\n]+\n    default: "false"\n')
        description = re.search(r"\n  review-attest:\n    description: ([^\n]+)\n", self.action)[1]
        self.assertIn(PREDICATE_TYPE, description)
        self.assertIn("id-token write and attestations write", description)
        self.assertNotIn("—", self.action)

    def test_only_the_check_step_reads_the_input(self):
        self.assertEqual(self.action.count("inputs.review-attest "), 1)
        self.assertIn("REVIEW_ATTEST: ${{ inputs.review-attest }}", self.steps["Reviewability check"])

    def test_attest_step_signs_the_record_with_the_predicate(self):
        names = list(self.steps)
        self.assertEqual(
            names[names.index("Reviewability check"):names.index("Upload review report") + 1],
            ["Reviewability check", "Attest change record", "Keep attestation bundle",
             "Upload review report"],
        )
        step = self.steps["Attest change record"]
        self.assertIn("      id: attest\n", step)
        self.assertRegex(step, rf"\n      uses: {ATTEST_PIN_RE}\n")
        # A failing check still has a record to sign; a cancelled run signs
        # nothing. The check emits the predicate path only with a record.
        self.assertIn("if: ${{ !cancelled() && steps.resolve.outputs.review == 'true' "
                      "&& steps.review.outputs.attest-predicate-path != '' }}", step)
        self.assertNotIn("continue-on-error", step)
        self.assertIn("subject-path: ${{ steps.review.outputs.change-record-path }}", step)
        self.assertIn(f"predicate-type: {PREDICATE_TYPE}\n", step)
        self.assertIn("predicate-path: ${{ steps.review.outputs.attest-predicate-path }}", step)
        # Custom mode only: no SBOM, no registry push, no inline predicate.
        for key in ("sbom-path", "push-to-registry", "predicate:", "subject-digest"):
            self.assertNotIn(key, step)
        # actions/attest signs with the workflow token, which the job's
        # id-token and attestations permissions apply to.
        self.assertNotIn("github-token", step)

    def test_bundle_is_kept_and_uploaded(self):
        step = self.steps["Keep attestation bundle"]
        self.assertIn("      id: attest-bundle\n", step)
        self.assertIn("if: ${{ !cancelled() && steps.attest.outcome == 'success' }}", step)
        self.assertIn("ATTEST_BUNDLE: ${{ steps.attest.outputs.bundle-path }}", step)
        self.assertIn('run: bash "$GITHUB_ACTION_PATH/scripts/pr-evidence.sh" bundle', step)
        upload = self.steps["Upload review report"]
        self.assertIn("${{ steps.attest-bundle.outputs.change-record-bundle-path }}", upload)

    def test_outputs(self):
        for output, value in (
            ("change-record-attestation-url", "steps.attest.outputs.attestation-url"),
            ("change-record-attestation-id", "steps.attest.outputs.attestation-id"),
            ("change-record-bundle-path", "steps.attest-bundle.outputs.change-record-bundle-path"),
        ):
            with self.subTest(output=output):
                self.assertRegex(
                    self.action,
                    rf"\n  {output}:\n    description: [^\n]+\n    value: \$\{{\{{ {re.escape(value)} \}}\}}\n",
                )

    def test_docs_name_the_same_predicate_type_and_inputs(self):
        review = (ROOT / "docs" / "review.md").read_text(encoding="utf-8")
        commands = (ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
        self.assertIn("#### Sign the change record", review)
        self.assertIn(PREDICATE_TYPE, review)
        self.assertIn("`actions/attest` v4, pinned by commit", review)
        self.assertIn("A job with\n`id-token: write` must not check out a fork's code", review)
        for name in ("review-attest", "change-record-attestation-url",
                     "change-record-attestation-id", "change-record-bundle-path"):
            with self.subTest(name=name):
                self.assertIn(f"| `{name}` |", commands)
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('"agent-strace-change-record/v1"', script)
        # The predicate writer imports nothing from the working directory.
        writer = script.partition("write_attest_predicate() {")[2]
        self.assertIn("\n  python3 -I -c '", writer.partition("\n}\n")[0])
        self.assertNotIn("—", script)


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class TestAttestScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.work = root / "work"
        self.work.mkdir()
        self.trace_dir = self.work / ".agent-traces"
        self.store = TraceStore(str(self.trace_dir))
        self.out_dir = root / "runner temp" / "agent-trace-pr-evidence"
        bin_dir = root / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "agent-strace"
        shim.write_text(_SHIM.format(python=sys.executable, src=str(ROOT / "src")))
        shim.chmod(0o755)
        self.output = root / "github_output"
        event = root / "event.json"
        event.write_text(json.dumps({"pull_request": {
            "number": 7, "head": {"ref": BRANCH, "sha": "a1b2c3d" + "0" * 33}}}))
        self.env = without_telemetry({
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": self.tmp.name,
            "TMPDIR": self.tmp.name,
            "SHIM_LOG": str(root / "calls.log"),
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_HEAD_REF": BRANCH,
            "GITHUB_ACTIONS": "true",
            "GITHUB_REPOSITORY": "octo/demo",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "99",
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": str(event),
            "PR_BASE_REPOSITORY": "octo/demo",
            "PR_HEAD_REPOSITORY": "octo/demo",
            "AGENT_TRACE_DIR": str(self.trace_dir),
            "PR_EVIDENCE_DIR": str(self.out_dir),
            "COGNITIVE_DEBT_MODE": "false",
            "REVIEW_NOTE": "false",
        })

    def run_script(self, mode: str = "check", **env: str) -> subprocess.CompletedProcess:
        self.output.write_text("")
        return subprocess.run(
            ["bash", str(SCRIPT), mode], cwd=self.work, env={**self.env, **env},
            capture_output=True, text=True, timeout=120,
        )

    def outputs(self) -> dict[str, str]:
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines() if line)

    def test_off_by_default(self):
        _good_session(self.store)
        checked = self.run_script()
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        out = self.outputs()
        self.assertIn("change-record-path", out)
        self.assertNotIn("attest-predicate-path", out)
        self.assertFalse((self.out_dir / "change-record.predicate.json").exists())

    def test_predicate_names_the_record_and_nothing_else(self):
        sid = _good_session(self.store)
        checked = self.run_script(REVIEW_ATTEST="true")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        out = self.outputs()
        self.assertEqual(out["review-result"], "pass")
        predicate_path = Path(out["attest-predicate-path"])
        self.assertEqual(predicate_path, self.out_dir / "change-record.predicate.json")
        record = json.loads(Path(out["change-record-path"]).read_text(encoding="utf-8"))
        text = predicate_path.read_text(encoding="utf-8")
        predicate = json.loads(text)
        self.assertEqual(set(predicate), PREDICATE_KEYS)
        self.assertEqual(predicate["record"], {
            "schema": "agent-strace-change-record/v1",
            "record_sha256": record["integrity"]["record_sha256"],
        })
        self.assertEqual(set(predicate["change"]), CHANGE_KEYS)
        self.assertEqual(predicate["change"], {key: record["change"][key] for key in CHANGE_KEYS})
        self.assertEqual(predicate["change"]["id"], "7")
        self.assertEqual(predicate["change"]["repository"], "octo/demo")
        self.assertEqual(predicate["gate"], {
            "result": "pass",
            "review_result": "pass",
            "exit_code": 0,
            "failing": [],
            "threshold": {key: record["gate"]["threshold"][key]
                          for key in ("fail_on", "min_confidence", "findings")},
            "cognitive_debt_fails": None,
            "disclosure_fails": None,
        })
        self.assertNotIn("source", predicate["gate"]["threshold"])
        self.assertEqual(predicate["generated_by"]["tool"], "agent-strace")
        self.assertEqual(predicate["generated_by"]["version"], record["generated_by"]["version"])
        # No session, branch, path or finding text from the record.
        self.assertNotIn(sid, text)
        self.assertNotIn(BRANCH, text)
        self.assertNotIn("auth.py", text)
        self.assertNotIn("detail", text)

    def test_the_writer_skips_modules_in_the_checkout(self):
        _good_session(self.store)
        marker = Path(self.tmp.name) / "imported.log"
        plant_modules(self.work, marker)
        checked = self.run_script(REVIEW_ATTEST="true")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertTrue(Path(self.outputs()["attest-predicate-path"]).is_file())
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")

    def test_a_failing_record_is_signed_too(self):
        checked = self.run_script(REVIEW_ATTEST="true", REVIEW_FAIL_ON="inconclusive",
                                  REVIEW_MIN_CONFIDENCE="low")
        self.assertEqual(checked.returncode, 1, checked.stdout + checked.stderr)
        out = self.outputs()
        self.assertEqual(out["review-result"], "fail")
        predicate = json.loads(Path(out["attest-predicate-path"]).read_text(encoding="utf-8"))
        record = json.loads(Path(out["change-record-path"]).read_text(encoding="utf-8"))
        gate = predicate["gate"]
        self.assertEqual((gate["result"], gate["review_result"], gate["exit_code"]),
                         ("fail", "fail", 1))
        self.assertTrue(gate["failing"])
        self.assertEqual(gate["failing"], record["gate"]["failing"])
        self.assertEqual(gate["threshold"]["fail_on"], ["inconclusive"])
        self.assertEqual(gate["threshold"]["min_confidence"], "low")

    def test_the_predicate_names_a_failing_cognitive_debt_check(self):
        _good_session(self.store)
        prepared = self.run_script("prepare", COGNITIVE_DEBT_MODE="check",
                                   SHIM_COGNITIVE_STATUS="above_threshold")
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
        checked = self.run_script(REVIEW_ATTEST="true", COGNITIVE_DEBT_MODE="check",
                                  SHIM_COGNITIVE_STATUS="above_threshold")
        self.assertEqual(checked.returncode, 1, checked.stdout + checked.stderr)
        gate = json.loads(Path(self.outputs()["attest-predicate-path"]).read_text())["gate"]
        self.assertEqual((gate["result"], gate["review_result"], gate["failing"]),
                         ("fail", "pass", []))
        self.assertIs(gate["cognitive_debt_fails"], True)

    def test_a_record_with_unexpected_gate_values_is_not_attested(self):
        _good_session(self.store)
        self.assertEqual(self.run_script(REVIEW_ATTEST="true").returncode, 0)
        record_path = Path(self.outputs()["change-record-path"])
        record = json.loads(record_path.read_text(encoding="utf-8"))
        predicate = self.out_dir / "pred.json"
        # Run the script's own writer on a record changed by hand.
        script = SCRIPT.read_text(encoding="utf-8")
        start = script.index("write_attest_predicate() {")
        end = script.index('\' "$1" "$2"\n}\n', start) + len('\' "$1" "$2"\n}\n')
        writer = script[start:end] + 'write_attest_predicate "$1" "$2"\n'
        good = subprocess.run(["bash", "-c", writer, "_", str(record_path), str(predicate)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        self.assertTrue(predicate.exists())
        def threshold(key, value):
            return ("gate", "threshold", key, value)
        for path in [("gate", "failing", ["someone@example.com"]),
                     ("gate", "failing", "validation"),
                     ("gate", "failing", ["scope"] * 21),
                     ("gate", "exit_code", "0"),
                     ("gate", "exit_code", True),
                     ("gate", "review_result", "Pass by Jane"),
                     threshold("fail_on", ["Missing"]),
                     threshold("min_confidence", "jane@example.com"),
                     threshold("findings", None),
                     ("gate", "disclosure", {"fails_check": "yes"}),
                     ("gate", "artifacts", {"cognitive_debt": {"fails_check": 1}}),
                     ("change", "id", {"name": "Jane Doe"}),
                     ("change", "url", "mailto:jane.doe@example.com"),
                     ("change", "head_sha", "not a sha"),
                     ("change", "repository", "octo demo"),
                     ("generated_by", "version", "1" * 1400),
                     ("change", None, ["not", "a", "dict"])]:
            *keys, value = path
            with self.subTest(path=keys, value=str(value)[:40]):
                changed = json.loads(json.dumps(record))
                target = changed
                for key in keys[:-1]:
                    target = target[key]
                if keys[-1] is None:
                    changed[keys[0]] = value
                else:
                    target[keys[-1]] = value
                predicate.unlink(missing_ok=True)
                bad = self.out_dir / "bad-record.json"
                bad.write_text(json.dumps(changed), encoding="utf-8")
                written = subprocess.run(
                    ["bash", "-c", writer, "_", str(bad), str(predicate)],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(written.returncode, 1, written.stdout + written.stderr)
                self.assertFalse(predicate.exists())
                self.assertNotIn("Traceback", written.stderr)

    def test_forks_are_skipped_on_every_event(self):
        _good_session(self.store)
        for event in ("pull_request", "pull_request_target", "pull_request_review"):
            with self.subTest(event=event):
                fork = self.run_script(REVIEW_ATTEST="true", PR_HEAD_REPOSITORY="someone/demo",
                                       GITHUB_EVENT_NAME=event)
                self.assertEqual(fork.returncode, 0, fork.stdout + fork.stderr)
                self.assertIn("::notice::Skipping the change record attestation for a pull "
                              "request from a fork.", fork.stdout)
                self.assertNotIn("attest-predicate-path", self.outputs())
                self.assertIn("change-record-path", self.outputs())

    def test_an_unknown_head_repository_is_treated_as_a_fork(self):
        _good_session(self.store)
        deleted = self.run_script(REVIEW_ATTEST="true", PR_HEAD_REPOSITORY="",
                                  GITHUB_EVENT_NAME="pull_request_target")
        self.assertEqual(deleted.returncode, 0, deleted.stdout + deleted.stderr)
        self.assertIn("head repository is unknown", deleted.stdout)
        self.assertNotIn("attest-predicate-path", self.outputs())
        # An event with no pull request has no head repository to compare.
        pushed = self.run_script(REVIEW_ATTEST="true", PR_HEAD_REPOSITORY="",
                                 GITHUB_EVENT_NAME="workflow_dispatch")
        self.assertNotIn("head repository is unknown", pushed.stdout)
        self.assertIn("attest-predicate-path", self.outputs())

    def test_a_predicate_that_cannot_be_written_keeps_the_review_result(self):
        _good_session(self.store)
        shim = Path(self.tmp.name) / "bin" / "python3"
        shim.write_text(
            "#!/bin/bash\n"
            'case "$*" in *record_sha256*) exit 1 ;; esac\n'
            f'exec "{sys.executable}" "$@"\n'
        )
        shim.chmod(0o755)
        checked = self.run_script(REVIEW_ATTEST="true", REVIEW_POST_COMMENT="true",
                                  SHIM_COMMENT_POSTED="1")
        self.assertEqual(checked.returncode, 2, checked.stdout + checked.stderr)
        calls = [json.loads(line) for line in
                 (Path(self.tmp.name) / "calls.log").read_text().splitlines()]
        self.assertTrue(any("pr-comment" in call for call in calls), calls)
        self.assertIn("::error::The change record could not be read or holds an unexpected "
                      "value, so it is not attested.",
                      checked.stdout)
        out = self.outputs()
        self.assertEqual(out["review-result"], "pass")
        self.assertEqual(out["passed"], "true")
        self.assertIn("change-record-path", out)
        self.assertNotIn("attest-predicate-path", out)
        # A failing review keeps its own exit code. No session links, so
        # every finding is inconclusive.
        empty = Path(self.tmp.name) / "no-traces"
        failing = self.run_script(REVIEW_ATTEST="true", REVIEW_FAIL_ON="inconclusive",
                                  REVIEW_MIN_CONFIDENCE="low", AGENT_TRACE_DIR=str(empty))
        self.assertEqual(failing.returncode, 1, failing.stdout + failing.stderr)
        self.assertEqual(self.outputs()["review-result"], "fail")

    def test_a_stale_predicate_is_removed(self):
        _good_session(self.store)
        self.assertEqual(self.run_script(REVIEW_ATTEST="true").returncode, 0)
        predicate = self.out_dir / "change-record.predicate.json"
        self.assertTrue(predicate.exists())
        self.assertEqual(self.run_script().returncode, 0)
        self.assertFalse(predicate.exists())
        self.assertNotIn("attest-predicate-path", self.outputs())

    def test_no_record_means_nothing_to_sign(self):
        _good_session(self.store)
        # An unknown --fail-on value makes review exit 2, which writes no record.
        checked = self.run_script(REVIEW_ATTEST="true", REVIEW_FAIL_ON="bogus")
        self.assertEqual(checked.returncode, 2, checked.stdout + checked.stderr)
        self.assertIn("::notice::review-attest is true, but the review wrote no change record",
                      checked.stdout)
        self.assertNotIn("attest-predicate-path", self.outputs())

    def test_bad_value_fails_before_the_review(self):
        bad = self.run_script(REVIEW_ATTEST="yes")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("::error::review-attest must be true or false.", bad.stdout)
        self.assertNotIn("review-result", self.outputs())

    def test_bundle_is_copied_next_to_the_record(self):
        bundle = Path(self.tmp.name) / "attestation.json"
        bundle.write_text('{"mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json"}')
        copied = self.run_script("bundle", ATTEST_BUNDLE=str(bundle))
        self.assertEqual(copied.returncode, 0, copied.stdout + copied.stderr)
        target = self.out_dir / "change-record.sigstore.json"
        self.assertEqual(self.outputs(), {"change-record-bundle-path": str(target)})
        self.assertEqual(target.read_text(), bundle.read_text())
        missing = self.run_script("bundle", ATTEST_BUNDLE=str(bundle) + ".missing")
        self.assertEqual(missing.returncode, 0)
        self.assertIn("::warning::actions/attest named no bundle file", missing.stdout)
        self.assertEqual(self.outputs(), {})


if __name__ == "__main__":
    unittest.main()
