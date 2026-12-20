"""Modules a repository checkout could plant to shadow the real ones."""

from __future__ import annotations

from pathlib import Path


def plant_modules(directory: Path, marker: Path) -> None:
    """Plant modules in *directory* that a checkout could hold.

    Each one appends its name to *marker* and exits 97, so a Python call
    that imports from its working directory fails.
    """
    body = f"open({str(marker)!r}, 'a').write(__name__ + '\\n')\nraise SystemExit(97)\n"
    for name in ("json", "re", "math", "datetime", "runpy", "typing"):
        (directory / f"{name}.py").write_text(body, encoding="utf-8")
    for name in ("agent_trace", "pip", "importlib"):
        package = directory / name
        package.mkdir()
        (package / "__init__.py").write_text(body, encoding="utf-8")
        (package / "__main__.py").write_text(body, encoding="utf-8")
