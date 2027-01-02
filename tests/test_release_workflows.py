"""Static checks for release and repository trust configuration."""

import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


class TestReleaseWorkflows(unittest.TestCase):
    def test_core_release_dispatches_only_pypi_at_created_tag(self):
        workflow = (WORKFLOWS / "release.yml").read_text()

        self.assertIn("Verify release version parity", workflow)
        self.assertIn("gh workflow run publish.yml", workflow)
        self.assertNotIn("gh workflow run publish-vscode.yml", workflow)
        self.assertEqual(workflow.count('--ref "$TAG"'), 1)
        self.assertEqual(workflow.count('-f tag="$TAG"'), 1)
        self.assertNotIn("vscode-extension", workflow)
        self.assertIn('--exclude="vscode-v*"', workflow)
        self.assertIn("--generate-notes", workflow)
        self.assertIn('--notes-start-tag "$PREVIOUS_TAG"', workflow)
        self.assertIn("plugins/agent-strace/plugin.json", workflow)
        self.assertIn(".claude-plugin/plugin.json", workflow)
        self.assertIn(".claude-plugin/marketplace.json", workflow)
        self.assertIn("plugins/agent-strace-codex/.codex-plugin/plugin.json", workflow)
        self.assertIn("server.json PyPI package", workflow)
        self.assertIn("generated Gemini extension", workflow)
        self.assertIn("Action pin", workflow)
        self.assertIn("GitLab component", workflow)
        self.assertIn("agent-strace-interoperability-v1.zip", workflow)
        self.assertIn("src/agent_trace/corpus/v1", workflow)
        self.assertIn("scripts/generate_release_sbom.py", workflow)
        self.assertIn("dist/agent-strace-${VERSION}.cdx.json", workflow)

    def test_core_release_runs_one_at_a_time(self):
        workflow = (WORKFLOWS / "release.yml").read_text()
        top = workflow.partition("\njobs:\n")[0]
        # One group for every run, never cancelled: a second push waits, then
        # finds the release the first run created and skips.
        self.assertIn(
            "\nconcurrency:\n  group: ${{ github.workflow }}\n  cancel-in-progress: false\n",
            top,
        )

    def test_action_and_component_pins_match_package_version(self):
        from agent_trace import __version__

        # Action pins (owner/repo@vX.Y.Z) and GitLab component include URLs
        # (raw.githubusercontent.com/owner/repo/vX.Y.Z/templates/...).
        pin = re.compile(r"Siddhant-K-code/agent-trace(@|/)v(\d+\.\d+\.\d+)")
        paths = [ROOT / "README.md", *(ROOT / "docs").rglob("*"), *(ROOT / "examples").rglob("*")]
        found = {}
        for path in sorted(p for p in paths if p.is_file()):
            text = path.read_text(encoding="utf-8", errors="ignore")
            for number, line in enumerate(text.splitlines(), 1):
                for match in pin.finditer(line):
                    kind = "Action pin" if match.group(1) == "@" else "component URL"
                    found[(path.relative_to(ROOT).as_posix(), number, kind)] = match.group(2)

        self.assertTrue(
            {("README.md", "Action pin"), ("docs/commands.md", "Action pin"),
             ("docs/review.md", "Action pin"), ("examples/ci/agent-eval.yml", "Action pin"),
             ("docs/review.md", "component URL")}
            <= {(path, kind) for path, _, kind in found}
        )
        stale = {f"{path}:{number} {kind}": version
                 for (path, number, kind), version in found.items() if version != __version__}
        self.assertEqual(stale, {}, f"Action pins and component URLs must name v{__version__}")

        component = (ROOT / "templates" / "agent-review.yml").read_text()
        default = re.search(r'^    version:\n      default: "([^"]*)"$', component, re.M)
        self.assertIsNotNone(default)
        self.assertEqual(default.group(1), __version__,
                         "the GitLab component must install the package it ships with")

    def test_publish_workflows_require_tag_and_checkout_that_tag(self):
        for name in ("publish.yml", "publish-vscode.yml"):
            with self.subTest(workflow=name):
                workflow = (WORKFLOWS / name).read_text()
                self.assertIn("workflow_dispatch:", workflow)
                self.assertIn("required: true", workflow)
                self.assertIn("PUBLISH_TAG:", workflow)
                self.assertIn("ref: ${{ env.PUBLISH_TAG }}", workflow)
                self.assertIn("Verify publish target", workflow)

    def test_pypi_publish_ignores_extension_releases(self):
        workflow = (WORKFLOWS / "publish.yml").read_text()

        self.assertIn(
            "!startsWith(github.event.release.tag_name, 'vscode-v')",
            workflow,
        )

    def test_pypi_publish_attests_provenance_and_uses_trusted_publishing(self):
        workflow = (WORKFLOWS / "publish.yml").read_text()
        _, _, jobs = workflow.partition("\njobs:\n")
        publish_job, _, _ = jobs.partition("\n  mcp-registry:\n")

        self.assertIn(
            "permissions:\n      contents: read\n      id-token: write\n      attestations: write\n",
            publish_job,
        )
        self.assertIn("persist-credentials: false", publish_job)
        self.assertIn("actions/attest-build-provenance@", publish_job)
        self.assertIn("dist/*.whl", publish_job)
        self.assertIn("dist/*.tar.gz", publish_job)
        self.assertNotIn("subject-path: dist/*", publish_job)
        self.assertIn("pypa/gh-action-pypi-publish@", publish_job)
        self.assertIn("skip-existing: true", publish_job)
        self.assertIn("attestations: true", publish_job)
        self.assertLess(
            publish_job.index("run: uv build"),
            publish_job.index("actions/attest-build-provenance@"),
        )
        self.assertLess(
            publish_job.index("actions/attest-build-provenance@"),
            publish_job.index("pypa/gh-action-pypi-publish@"),
        )

    def test_security_docs_cover_release_provenance_and_sbom(self):
        security_doc = (ROOT / "docs" / "security.md").read_text()

        self.assertIn("PEP 740", security_doc)
        self.assertIn("https://pypi.org/integrity/agent-strace/", security_doc)
        self.assertIn("gh attestation verify", security_doc)
        self.assertIn("agent-strace-<version>.cdx.json", security_doc)

    def test_mcp_registry_publish_follows_pypi_with_oidc(self):
        workflow = (WORKFLOWS / "publish.yml").read_text()
        header, _, jobs = workflow.partition("\njobs:\n")
        pypi_job, _, registry_job = jobs.partition("\n  mcp-registry:\n")

        self.assertNotIn("id-token", header)
        self.assertIn("id-token: write", pypi_job)
        self.assertTrue(registry_job)
        self.assertIn("needs: publish", registry_job)
        self.assertIn("id-token: write", registry_job)
        self.assertNotIn("contents: write", registry_job)
        self.assertNotIn("attestations: write", registry_job)
        self.assertIn("ref: ${{ env.PUBLISH_TAG }}", registry_job)
        self.assertIn("persist-credentials: false", registry_job)
        self.assertRegex(registry_job, r"MCP_PUBLISHER_VERSION: v\d+\.\d+\.\d+\n")
        self.assertRegex(
            registry_job, r"MCP_PUBLISHER_SHA256_LINUX_AMD64: [0-9a-f]{64}\n"
        )
        self.assertRegex(
            registry_job, r"MCP_PUBLISHER_SHA256_LINUX_ARM64: [0-9a-f]{64}\n"
        )
        self.assertIn("sha256sum -c", registry_job)
        self.assertIn('["packages"][0]["version"]', registry_job)
        self.assertIn("https://pypi.org/pypi/agent-strace/${VERSION}/json", registry_job)
        self.assertIn("seq 1 30", registry_job)
        self.assertIn("registry.modelcontextprotocol.io/v0/servers/", registry_job)
        self.assertNotIn("continue-on-error", registry_job)
        self.assertLess(
            registry_job.index("mcp-publisher login github-oidc"),
            registry_job.index("mcp-publisher publish"),
        )
        for step in (
            "Wait for PyPI to serve this version",
            "Install mcp-publisher",
            "Log in to MCP Registry",
            "Publish to MCP Registry",
        ):
            with self.subTest(step=step):
                block = registry_job.split(f"- name: {step}\n", 1)[1]
                self.assertTrue(
                    block.lstrip().startswith(
                        "if: steps.registry.outputs.published != 'true'"
                    )
                )

    def test_extension_publish_is_deterministic_and_reports_failures(self):
        workflow = (WORKFLOWS / "publish-vscode.yml").read_text()

        self.assertIn('tags:\n      - "vscode-v*"', workflow)
        self.assertNotIn("types: [published]", workflow)
        self.assertIn('test "$PUBLISH_TAG" = "vscode-v$VERSION"', workflow)
        self.assertIn("npm ci", workflow)
        self.assertEqual(workflow.count("--skip-duplicate"), 2)
        self.assertNotIn("continue-on-error", workflow)
        self.assertNotIn("npm install sharp", workflow)

    def test_extension_publish_tools_are_locked(self):
        tools = ROOT / ".github" / "vscode-publish-tools"
        manifest = json.loads((tools / "package.json").read_text())
        lock = json.loads((tools / "package-lock.json").read_text())

        self.assertTrue(manifest["private"])
        self.assertEqual(set(manifest["dependencies"]), {"@vscode/vsce", "ovsx"})
        self.assertEqual(lock["packages"][""]["dependencies"], manifest["dependencies"])
        for name, version in manifest["dependencies"].items():
            with self.subTest(package=name):
                self.assertRegex(version, r"^\d+\.\d+\.\d+$")
                self.assertEqual(lock["packages"][f"node_modules/{name}"]["version"], version)
        for path, entry in lock["packages"].items():
            if path:
                with self.subTest(locked=path):
                    self.assertTrue(
                        entry.get("resolved", "").startswith("https://registry.npmjs.org/")
                    )
                    self.assertIn("integrity", entry)

    def test_extension_publish_uses_trusted_publishing_in_isolated_job(self):
        workflow = (WORKFLOWS / "publish-vscode.yml").read_text()
        header, _, jobs = workflow.partition("\njobs:\n")
        build_job, _, publish_job = jobs.partition("\n  publish:\n")

        self.assertIn("\npermissions:\n  contents: read\n", header)
        self.assertNotIn("id-token", header)
        self.assertTrue(publish_job)

        self.assertNotIn("id-token", build_job)
        self.assertIn("npm ci", build_job)
        self.assertIn("Verify publish target", build_job)
        self.assertIn("vsce package --out agent-strace.vsix", build_job)
        self.assertIn("name: agent-strace-vsix", build_job)
        self.assertNotIn("vsce publish", build_job)
        self.assertNotIn("ovsx publish", build_job)

        self.assertIn("needs: build", publish_job)
        self.assertIn("environment: vscode-publish", publish_job)
        self.assertIn(
            "permissions:\n      contents: read\n      id-token: write\n",
            publish_job,
        )
        # The OIDC job checks out only the locked publishing tools, at the
        # commit the build job verified, before it downloads the VSIX.
        self.assertIn("commit: ${{ steps.target.outputs.commit }}", build_job)
        self.assertEqual(publish_job.count("actions/checkout@"), 1)
        self.assertIn("ref: ${{ needs.build.outputs.commit }}", publish_job)
        self.assertIn("sparse-checkout: .github/vscode-publish-tools\n", publish_job)
        self.assertIn("sparse-checkout-cone-mode: false", publish_job)
        self.assertIn("persist-credentials: false", publish_job)
        self.assertLess(
            publish_job.index("actions/checkout@"),
            publish_job.index("actions/download-artifact@"),
        )
        self.assertEqual(
            re.findall(r"\bnpm [^\n]*", publish_job), ["npm ci --ignore-scripts"]
        )
        self.assertNotIn("vscode-extension", publish_job)
        self.assertIn("name: agent-strace-vsix", publish_job)
        self.assertIn(
            "vsce publish --oidc --packagePath agent-strace.vsix --skip-duplicate",
            publish_job,
        )
        self.assertIn(
            "ovsx publish agent-strace.vsix --trusted-publishing --skip-duplicate",
            publish_job,
        )

        for credential in ("VSCE_PAT", "OVSX_PAT", "secrets.", "--pat", "--azure-credential"):
            with self.subTest(credential=credential):
                self.assertNotIn(credential, workflow)

    def test_extension_manifest_and_lock_versions_match(self):
        manifest = json.loads(
            (ROOT / "vscode-extension" / "package.json").read_text()
        )
        lock = json.loads(
            (ROOT / "vscode-extension" / "package-lock.json").read_text()
        )

        self.assertEqual(manifest["version"], lock["version"])
        self.assertEqual(manifest["version"], lock["packages"][""]["version"])

    def test_scorecard_publishes_public_results_with_limited_permissions(self):
        workflow = (WORKFLOWS / "scorecard.yml").read_text()

        self.assertIn("publish_results: true", workflow)
        self.assertIn("contents: read", workflow)
        self.assertIn("id-token: write", workflow)
        self.assertIn("security-events: write", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertNotIn("contents: write", workflow)

    def test_codeql_scans_every_language_on_each_commit(self):
        workflow = (WORKFLOWS / "codeql.yml").read_text()
        triggers = workflow.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]

        for trigger in ("push:", "pull_request:", "schedule:"):
            self.assertIn(trigger, triggers)
        self.assertIn("\npermissions:\n  contents: read\n\njobs:", workflow)
        self.assertEqual(re.findall(r"\b[\w-]+: write\b", workflow), ["security-events: write"])
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("language: [actions, javascript-typescript, python]", workflow)
        self.assertIn("build-mode: none", workflow)

    def test_pull_request_runs_skip_drafts_and_cancel_superseded_commits(self):
        skip = "    if: github.event_name != 'pull_request' || !github.event.pull_request.draft\n"
        for name, jobs in (
            ("test.yml", ("test", "lint", "windows", "action-install", "vscode-extension")),
            ("codeql.yml", ("analyze",)),
            ("conformance.yml", ("conformance",)),
        ):
            workflow = (WORKFLOWS / name).read_text()
            triggers = workflow.split("\non:\n", 1)[1].split("\njobs:\n", 1)[0]
            with self.subTest(workflow=name):
                self.assertIn(
                    "    types: [opened, synchronize, reopened, ready_for_review]\n", triggers
                )
                # A run on main or on a schedule has a group of its own, so it
                # is never cancelled or replaced while it waits.
                self.assertIn(
                    "  group: ${{ github.workflow }}-"
                    "${{ github.event.pull_request.number || github.run_id }}\n",
                    triggers,
                )
                self.assertIn(
                    "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n",
                    triggers,
                )
            parts = re.split(r"\n  ([\w-]+):\n", "\n" + workflow.partition("\njobs:\n")[2])
            sections = dict(zip(parts[1::2], parts[2::2]))
            # A new job has to skip drafts too, or this list has to change.
            self.assertEqual(sorted(sections), sorted(jobs))
            for job in jobs:
                with self.subTest(workflow=name, job=job):
                    self.assertIn(skip, sections[job])

    def test_capture_matrix_freshness_runs_only_on_schedule_or_dispatch(self):
        workflow = (WORKFLOWS / "capture-matrix-freshness.yml").read_text()
        triggers = workflow.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]

        self.assertIn("schedule:", triggers)
        self.assertIn("workflow_dispatch:", triggers)
        self.assertNotIn("pull_request", triggers)
        self.assertNotIn("push:", triggers)
        self.assertIn("\npermissions:\n  contents: read\n", workflow)
        self.assertNotIn(": write", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn(
            "python scripts/check_capture_matrix_freshness.py --check", workflow
        )
        self.assertIn("GITHUB_STEP_SUMMARY", workflow)
        self.assertIn('exit "$status"', workflow)

    def test_entire_drift_runs_only_on_schedule_or_dispatch_and_verifies_checksums(self):
        workflow = (WORKFLOWS / "entire-drift.yml").read_text()
        triggers = workflow.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]

        self.assertIn("schedule:", triggers)
        self.assertIn("workflow_dispatch:", triggers)
        self.assertNotIn("pull_request", triggers)
        self.assertNotIn("push:", triggers)
        self.assertNotIn(": write", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("- channel: pinned", workflow)
        self.assertIn("- channel: latest", workflow)
        self.assertRegex(workflow, r"\n          PINNED_SHA256: [0-9a-f]{64}\n")
        self.assertIn("sha256sum -c --strict expected.sha256", workflow)
        self.assertLess(
            workflow.index("sha256sum -c"), workflow.index("tar -xzf entire_linux_amd64.tar.gz")
        )
        self.assertIn("python scripts/entire_drift_check.py", workflow)
        for name in ("ENTIRE_TELEMETRY_OPTOUT", "ENTIRE_NO_AUTO_UPDATE", "DO_NOT_TRACK"):
            self.assertIn(f'{name}: "1"', workflow)
        self.assertIn('AGENT_STRACE_TELEMETRY: "0"', workflow)

    def test_conformance_workflow_runs_the_documented_versions(self):
        workflow = (WORKFLOWS / "conformance.yml").read_text()
        readme = (ROOT / "experiments" / "semconv-conformance" / "README.md").read_text()

        for name, pattern, line in (
            (
                "runner",
                r"^\| Conformance runner \| .* at `([0-9a-f]{40})` \|$",
                "repository: open-telemetry/semantic-conventions-conformance\n          ref: {}\n",
            ),
            (
                "registry",
                r"^\| GenAI registry \| .*? tag `v[0-9.]+` \(`([0-9a-f]{40})`",
                "repository: open-telemetry/semantic-conventions-genai\n          ref: {} #",
            ),
            (
                "core conventions",
                r"^\| Core conventions \| .*? tag `v[0-9.]+` \(`([0-9a-f]{40})`",
                "repository: open-telemetry/semantic-conventions\n          ref: {} #",
            ),
            ("weaver", r"^\| Weaver \| `(v[0-9.]+)` release binary \|$", "WEAVER_TAG: {}\n"),
            (
                "weaver checksum",
                r"^([0-9a-f]{64})  weaver-x86_64-unknown-linux-gnu\.tar\.xz$",
                "WEAVER_SHA256: {}\n",
            ),
        ):
            with self.subTest(pin=name):
                documented = re.findall(pattern, readme, re.MULTILINE)
                self.assertEqual(len(documented), 1)
                self.assertIn(line.format(documented[0]), workflow)

    def test_workflow_actions_are_pinned_to_commits(self):
        workflows = sorted(WORKFLOWS.glob("*.y*ml"))
        self.assertLessEqual(
            {"release.yml", "publish.yml", "publish-vscode.yml", "test.yml"},
            {path.name for path in workflows},
        )
        for path in workflows:
            refs = re.findall(
                r"^\s*(?:-\s+)?uses:\s*['\"]?([^\s'\"]+)", path.read_text(), re.MULTILINE
            )
            actions = [ref for ref in refs if not ref.startswith("./")]
            with self.subTest(workflow=path.name):
                self.assertTrue(actions)
            for action in actions:
                with self.subTest(workflow=path.name, action=action):
                    self.assertRegex(action, r"^[^@\s]+@[0-9a-f]{40}$")

    def test_workflow_tokens_are_read_only_unless_a_job_asks(self):
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            header = path.read_text().partition("\njobs:\n")[0]
            with self.subTest(workflow=path.name):
                self.assertIn("\npermissions:\n  contents: read\n", header)
                self.assertNotIn(": write", header)

        release_job = (WORKFLOWS / "release.yml").read_text().partition("\n  release:\n")[2]
        self.assertIn("permissions:\n      contents: write\n      actions: write\n", release_job)

    def test_workflow_package_installs_are_pinned(self):
        # The forms OpenSSF Scorecard counts as pinned: npm ci, and pip with
        # --require-hashes or an editable --no-deps install of this checkout.
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                code = line.split("#", 1)[0]
                if re.search(r"\bnpm (install|i|add|update)\b", code):
                    with self.subTest(location=f"{path.name}:{number}"):
                        self.fail(f"use npm ci with a lockfile: {line.strip()}")
                if re.search(r"\bpip3? install\b", code):
                    with self.subTest(location=f"{path.name}:{number}"):
                        self.assertTrue(
                            "--require-hashes" in code
                            or ("--no-deps" in code and re.search(r"(-e|--editable) \.", code)),
                            line.strip(),
                        )

    def test_pdf_minimum_requirements_pin_the_supported_floor(self):
        pyproject = (ROOT / "pyproject.toml").read_text()
        floor = re.search(r'"reportlab>=([0-9.]+)"', pyproject).group(1)
        requirements = ROOT / ".github" / "requirements"
        for name in ("pdf-minimum.in", "pdf-minimum.txt"):
            with self.subTest(file=name):
                self.assertIn(f"reportlab=={floor}", (requirements / name).read_text())
        self.assertIn(
            "pip install --require-hashes -r .github/requirements/pdf-minimum.txt",
            (WORKFLOWS / "test.yml").read_text(),
        )

    def test_lint_job_runs_hash_pinned_ruff(self):
        requirements = ROOT / ".github" / "requirements"
        pin = re.search(r"^ruff==(\S+)$", (requirements / "lint.in").read_text(), re.MULTILINE)
        self.assertIsNotNone(pin)
        self.assertRegex((requirements / "lint.txt").read_text(), rf"(?m)^ruff=={re.escape(pin.group(1))} \\$")

        workflow = (WORKFLOWS / "test.yml").read_text()
        lint_job = workflow.split("\n  lint:\n", 1)[1].split("\n  windows:\n", 1)[0]
        self.assertIn("pip install --require-hashes -r .github/requirements/lint.txt", lint_job)
        self.assertIn("run: ruff check", lint_job)

        # CI and dev only (ADR-0003): no package metadata names ruff.
        pyproject = (ROOT / "pyproject.toml").read_text()
        self.assertNotIn("ruff", pyproject.partition("\n[tool.")[0])
        self.assertIn('select = ["E4", "E7", "E9", "F"]', pyproject)

    def test_tests_run_on_windows_with_read_only_token(self):
        workflow = (WORKFLOWS / "test.yml").read_text()

        self.assertIn("\npermissions:\n  contents: read\n", workflow)
        windows_job = workflow.split("\n  windows:\n", 1)[1].split("\n  vscode-extension:", 1)[0]
        self.assertIn("runs-on: windows-latest", windows_job)
        for target in (
            "tests.test_fileutil",
            "tests.test_store.TestStoreWriteLock",
            "tests.test_config_watch",
            "tests.test_store.TestStoredSeq",
            "tests.test_store.TestSeqRuns",
            "tests.test_store.TestEventIndex",
            "tests.test_store.TestAppendEventOnce",
            "tests.test_server.TestDuplicateSafeEvents",
            "tests.test_code_state",
            "tests.test_login.TestNotARegularFile",
            # push's ledger lock, atomic writes and the reset proxy.
            "tests.test_push",
        ):
            self.assertIn(target, windows_job)
        self.assertIn("persist-credentials: false", windows_job)

    def test_jobs_run_on_github_hosted_runners(self):
        hosted = {"ubuntu-latest", "windows-latest"}
        linux = set()
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            text = path.read_text()
            for retired in ("namespace-profile", "AGENT_TRACE_LINUX_RUNNER"):
                with self.subTest(workflow=path.name, retired=retired):
                    self.assertNotIn(retired, text)
            for number, line in enumerate(text.splitlines(), 1):
                match = re.match(r"\s+runs-on:\s*(.*?)\s*$", line)
                if not match:
                    continue
                with self.subTest(location=f"{path.name}:{number}"):
                    self.assertIn(match.group(1), hosted)
                if match.group(1) == "ubuntu-latest":
                    linux.add(path.name)

        self.assertLessEqual(
            {"publish-vscode.yml", "publish.yml", "release.yml", "test.yml"},
            linux,
        )

    def test_repository_trust_files_exist(self):
        paths = (
            "SECURITY.md",
            "CONTRIBUTING.md",
            "CODE_OF_CONDUCT.md",
            ".github/PULL_REQUEST_TEMPLATE.md",
            ".github/ISSUE_TEMPLATE/bug_report.yml",
            ".github/ISSUE_TEMPLATE/feature_request.yml",
            ".github/ISSUE_TEMPLATE/config.yml",
            ".github/dependabot.yml",
        )

        for path in paths:
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).is_file())


if __name__ == "__main__":
    unittest.main()
