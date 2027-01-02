"""Unit tests for scripts/generate_release_sbom.py."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "generate_release_sbom.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("generate_release_sbom", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_SAMPLE_UV_SBOM = {
    "bomFormat": "CycloneDX",
    "specVersion": "1.5",
    "version": 1,
    "metadata": {
        "component": {
            "type": "library",
            "bom-ref": "agent-strace-build-env-1@0.0.0",
            "name": "agent-strace-build-env",
            "version": "0.0.0",
        }
    },
    "components": [
        {
            "type": "library",
            "bom-ref": "hatchling-2@1.33.0",
            "name": "hatchling",
            "version": "1.33.0",
            "purl": "pkg:pypi/hatchling@1.33.0",
        },
        {
            "type": "library",
            "bom-ref": "packaging-3@26.4",
            "name": "packaging",
            "version": "26.4",
            "purl": "pkg:pypi/packaging@26.4",
            "properties": [{"name": "existing", "value": "yes"}],
        },
    ],
    "dependencies": [
        {
            "ref": "agent-strace-build-env-1@0.0.0",
            "dependsOn": ["hatchling-2@1.33.0"],
        },
        {
            "ref": "hatchling-2@1.33.0",
            "dependsOn": ["packaging-3@26.4"],
        },
        {
            "ref": "packaging-3@26.4",
            "dependsOn": [],
        },
    ],
}


class TestGenerateReleaseSbom(unittest.TestCase):
    def setUp(self):
        self.mod = _load_script()
        self.expected_version = self.mod.read_package_version(
            ROOT / "src" / "agent_trace" / "__init__.py"
        )

    def test_generates_transformed_cyclonedx_sbom_offline(self):
        recorded_calls: list[tuple[list[str], str]] = []

        def fake_run_uv(args: list[str], cwd: Path) -> str:
            pyproject_text = (cwd / "pyproject.toml").read_text(encoding="utf-8")
            recorded_calls.append((args, pyproject_text))
            if args[0] == "lock":
                return ""
            if args[0] == "export":
                return json.dumps(_SAMPLE_UV_SBOM)
            raise AssertionError(f"Unexpected uv args: {args}")

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "nested" / "out.cdx.json"
            with mock.patch.object(self.mod, "run_uv", side_effect=fake_run_uv):
                rc = self.mod.main(
                    [
                        "--root",
                        str(ROOT),
                        "--output",
                        str(out_path),
                        "--version",
                        self.expected_version,
                    ]
                )

            self.assertEqual(rc, 0)
            self.assertTrue(out_path.is_file())
            raw_text = out_path.read_text(encoding="utf-8")
            self.assertTrue(raw_text.endswith("\n"))
            bom = json.loads(raw_text)

        self.assertEqual(len(recorded_calls), 2)
        self.assertEqual(recorded_calls[0][0], ["lock", "--quiet"])
        self.assertEqual(
            recorded_calls[1][0],
            ["export", "--frozen", "--format", "cyclonedx1.5", "--preview-features", "sbom-export"],
        )
        self.assertIn('name = "agent-strace-build-env"', recorded_calls[0][1])
        self.assertIn('dependencies = ["hatchling"]', recorded_calls[0][1])

        expected_purl = f"pkg:pypi/agent-strace@{self.expected_version}"
        root_comp = bom["metadata"]["component"]
        self.assertEqual(root_comp["type"], "library")
        self.assertEqual(root_comp["bom-ref"], expected_purl)
        self.assertEqual(root_comp["name"], "agent-strace")
        self.assertEqual(root_comp["version"], self.expected_version)
        self.assertEqual(root_comp["purl"], expected_purl)
        self.assertEqual(root_comp["licenses"], [{"license": {"id": "MIT"}}])
        self.assertIn(
            {"name": "agent-strace:runtime-dependencies", "value": "none"},
            root_comp["properties"],
        )
        ref_types = {ref["type"]: ref["url"] for ref in root_comp["externalReferences"]}
        self.assertEqual(ref_types["website"], "https://github.com/Siddhant-K-code/agent-trace")
        self.assertEqual(ref_types["vcs"], "https://github.com/Siddhant-K-code/agent-trace")
        self.assertEqual(
            ref_types["issue-tracker"],
            "https://github.com/Siddhant-K-code/agent-trace/issues",
        )
        self.assertEqual(
            ref_types["documentation"],
            "https://github.com/Siddhant-K-code/agent-trace#readme",
        )

        for comp in bom["components"]:
            self.assertIn(
                {"name": "agent-strace:dependency-scope", "value": "build"},
                comp["properties"],
            )
        self.assertIn({"name": "existing", "value": "yes"}, bom["components"][1]["properties"])

        dep_refs = [dep["ref"] for dep in bom["dependencies"]]
        self.assertEqual(dep_refs[0], expected_purl)
        self.assertNotIn("agent-strace-build-env-1@0.0.0", dep_refs)
        self.assertEqual(bom["dependencies"][0]["dependsOn"], ["hatchling-2@1.33.0"])

    def test_version_mismatch_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "out.cdx.json"
            with mock.patch.object(self.mod, "run_uv") as mock_uv:
                rc = self.mod.main(
                    [
                        "--root",
                        str(ROOT),
                        "--output",
                        str(out_path),
                        "--version",
                        "0.0.0-mismatch",
                    ]
                )
            self.assertNotEqual(rc, 0)
            mock_uv.assert_not_called()
            self.assertFalse(out_path.exists())

    def test_python_310_toml_fallback_parses_pyproject(self):
        parsed = self.mod._parse_pyproject_fallback(
            (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(parsed["build-system"]["requires"], ["hatchling"])
        self.assertEqual(parsed["project"]["name"], "agent-strace")
        self.assertEqual(parsed["project"]["license"], "MIT")
        self.assertEqual(parsed["project"]["requires-python"], ">=3.10")
        self.assertEqual(
            parsed["project"]["urls"]["Homepage"],
            "https://github.com/Siddhant-K-code/agent-trace",
        )

    def test_uv_failure_prints_stderr(self):
        import io
        import subprocess
        from contextlib import redirect_stderr

        err = subprocess.CalledProcessError(
            2, ["uv", "lock", "--quiet"], output="", stderr="No solution found for hatchling"
        )
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir, mock.patch.object(
            self.mod, "run_uv", side_effect=err
        ), redirect_stderr(buf):
            rc = self.mod.main(["--root", str(ROOT), "--output", str(Path(tmpdir) / "out.cdx.json")])
        self.assertEqual(rc, 1)
        self.assertIn("No solution found for hatchling", buf.getvalue())

    def test_fallback_array_of_tables_does_not_overwrite_project_table(self):
        sample = '[project]\nname = "agent-strace"\nlicense = "MIT"\n\n[[project.authors]]\nname = "Alice"\n'
        parsed = self.mod._parse_pyproject_fallback(sample)
        self.assertEqual(parsed["project"]["name"], "agent-strace")
        self.assertEqual(parsed["project"]["license"], "MIT")

    def test_transform_sbom_uses_name_for_non_spdx_license_entry(self):
        bom = self.mod._transform_sbom(
            json.loads(json.dumps(_SAMPLE_UV_SBOM)),
            name="agent-strace",
            version="0.165.0",
            description="desc",
            license_entry={"name": "MIT License"},
            urls={},
        )
        self.assertEqual(bom["metadata"]["component"]["licenses"], [{"license": {"name": "MIT License"}}])


if __name__ == "__main__":
    unittest.main()
