#!/usr/bin/env python3
"""Generate a CycloneDX 1.5 JSON SBOM for agent-strace and its build tools."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None  # type: ignore[assignment]


_URL_REF_TYPES = {
    "Homepage": "website",
    "Repository": "vcs",
    "Issues": "issue-tracker",
    "Documentation": "documentation",
}


def _strip_toml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "'" and not in_double:
            in_single = not in_single
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _parse_pyproject_fallback(text: str) -> dict[str, Any]:
    """Minimal stdlib TOML parser for pyproject.toml on Python 3.10."""
    data: dict[str, Any] = {}
    section: dict[str, Any] = data
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        raw = _strip_toml_comment(lines[idx]).strip()
        idx += 1
        if not raw:
            continue
        if raw.startswith("[") and raw.endswith("]"):
            header = raw[1:-1].strip()
            if header.startswith("[") and header.endswith("]"):
                # Detach so entries inside [[array-of-tables]] cannot overwrite the previous table.
                section = {}
                continue
            target: dict[str, Any] = data
            for part in header.split("."):
                part = part.strip().strip('"').strip("'")
                target = target.setdefault(part, {})
            section = target
            continue
        if "=" not in raw:
            continue
        key, value_part = raw.split("=", 1)
        key = key.strip().strip('"').strip("'")
        value_str = value_part.strip()
        while value_str.startswith("[") and not value_str.endswith("]") and idx < len(lines):
            next_line = _strip_toml_comment(lines[idx]).strip()
            idx += 1
            if next_line:
                value_str = f"{value_str} {next_line}"
        if value_str.startswith("[") and value_str.endswith("]"):
            try:
                parsed = ast.literal_eval(value_str)
                if isinstance(parsed, list):
                    section[key] = parsed
            except (SyntaxError, ValueError):
                pass
        elif (value_str.startswith('"') and value_str.endswith('"')) or (
            value_str.startswith("'") and value_str.endswith("'")
        ):
            section[key] = value_str[1:-1]
    return data


def read_pyproject(path: Path) -> dict[str, Any]:
    """Parse pyproject.toml using tomllib or the Python 3.10 fallback."""
    raw_bytes = path.read_bytes()
    if tomllib is not None:
        return tomllib.loads(raw_bytes.decode("utf-8"))
    return _parse_pyproject_fallback(raw_bytes.decode("utf-8"))


def read_package_version(init_path: Path) -> str:
    """Read __version__ from src/agent_trace/__init__.py using AST."""
    source = init_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(init_path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        return node.value.value
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', source, re.MULTILINE)
    if match:
        return match.group(1)
    raise ValueError(f"Could not find __version__ in {init_path}")


def run_uv(args: list[str], cwd: Path) -> str:
    """Run a uv command in cwd and return stdout."""
    proc = subprocess.run(
        ["uv", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def _build_synthetic_pyproject(requires_python: str, build_requires: list[str]) -> str:
    lines = [
        "[project]",
        'name = "agent-strace-build-env"',
        'version = "0.0.0"',
        f"requires-python = {json.dumps(requires_python)}",
        f"dependencies = {json.dumps(build_requires)}",
        "",
    ]
    return "\n".join(lines)


def _transform_sbom(
    bom: dict[str, Any],
    *,
    name: str,
    version: str,
    description: str,
    license_entry: dict[str, str] | None,
    urls: dict[str, str],
) -> dict[str, Any]:
    root_purl = f"pkg:pypi/{name}@{version}"
    metadata = bom.setdefault("metadata", {})
    old_component = metadata.get("component") or {}
    old_root_ref = old_component.get("bom-ref")

    external_refs = [
        {"type": ref_type, "url": urls[key]}
        for key, ref_type in _URL_REF_TYPES.items()
        if key in urls
    ]
    root_component: dict[str, Any] = {
        "type": "library",
        "bom-ref": root_purl,
        "name": name,
        "version": version,
        "description": description,
        "purl": root_purl,
    }
    if license_entry:
        root_component["licenses"] = [{"license": license_entry}]
    if external_refs:
        root_component["externalReferences"] = external_refs
    root_component["properties"] = [
        {"name": "agent-strace:runtime-dependencies", "value": "none"}
    ]
    metadata["component"] = root_component

    for component in bom.get("components", []):
        props = list(component.get("properties") or [])
        props.append({"name": "agent-strace:dependency-scope", "value": "build"})
        component["properties"] = props

    def _is_synthetic_root(ref: Any) -> bool:
        if not isinstance(ref, str):
            return False
        if old_root_ref and ref == old_root_ref:
            return True
        return ref.startswith("agent-strace-build-env-") or ref == "agent-strace-build-env"

    for dep in bom.get("dependencies", []):
        if _is_synthetic_root(dep.get("ref")):
            dep["ref"] = root_purl
        if "dependsOn" in dep and isinstance(dep["dependsOn"], list):
            dep["dependsOn"] = [
                root_purl if _is_synthetic_root(item) else item
                for item in dep["dependsOn"]
            ]

    return bom


def generate_sbom(root: Path, output: Path | None = None, expected_version: str | None = None) -> Path:
    """Generate the CycloneDX 1.5 SBOM and write it to output."""
    pyproject = read_pyproject(root / "pyproject.toml")
    project = pyproject.get("project", {})
    build_system = pyproject.get("build-system", {})

    name = project["name"]
    requires_python = project.get("requires-python", ">=3.10")
    description = project.get("description", "")
    license_val = project.get("license", "")
    license_entry: dict[str, str] | None = None
    if isinstance(license_val, dict):
        if license_val.get("text"):
            license_entry = {"name": str(license_val["text"])}
    elif license_val:
        license_entry = {"id": str(license_val)}
    urls = {str(k): str(v) for k, v in (project.get("urls") or {}).items()}
    build_requires = [str(req) for req in build_system.get("requires", [])]

    version = read_package_version(root / "src" / "agent_trace" / "__init__.py")
    if expected_version is not None and expected_version != version:
        raise ValueError(
            f"Version mismatch: --version={expected_version!r} does not match "
            f"__version__={version!r}"
        )

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        (tmp_path / "pyproject.toml").write_text(
            _build_synthetic_pyproject(requires_python, build_requires),
            encoding="utf-8",
        )
        run_uv(["lock", "--quiet"], cwd=tmp_path)
        raw_sbom = run_uv(
            ["export", "--frozen", "--format", "cyclonedx1.5", "--preview-features", "sbom-export"],
            cwd=tmp_path,
        )

    bom = json.loads(raw_sbom)
    transformed = _transform_sbom(
        bom,
        name=name,
        version=version,
        description=description,
        license_entry=license_entry,
        urls=urls,
    )

    out_path = output if output is not None else root / "dist" / f"agent-strace-{version}.cdx.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(transformed, indent=2) + "\n", encoding="utf-8")
    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate a CycloneDX 1.5 JSON SBOM for agent-strace and its build tools."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output SBOM path (default: dist/agent-strace-<version>.cdx.json).",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Expected package version; fails if it does not match __version__.",
    )
    args = parser.parse_args(argv)
    try:
        generate_sbom(
            root=args.root.resolve(),
            output=args.output,
            expected_version=args.version,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        msg = f"{exc}\n{detail}" if detail else str(exc)
        print(f"error: {msg}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
