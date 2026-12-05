"""Keep the docs site config in step with the pages it builds.

The strict Zensical build in .github/workflows/docs.yml fails on a link to a
missing page or anchor. These checks cover what it does not: a page left out
of the nav, and a relative link out of docs/, which works on GitHub but 404s
on the site. The build only checks links to Markdown pages.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
REQUIREMENTS = ROOT / ".github" / "requirements"

_RELATIVE_OUT = re.compile(r"(?:\]\(|^\[[^\]]+\]:\s*|(?:href|src)=\")\.\./", re.MULTILINE)


def _nav_pages(entries: list) -> list[str]:
    pages: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            pages.append(entry)
        elif isinstance(entry, dict):
            for value in entry.values():
                pages.extend(_nav_pages(value) if isinstance(value, list) else [value])
        else:
            raise AssertionError(f"unexpected nav entry: {entry!r}")
    return pages


def find_relative_links_out_of_docs(markdown: str) -> list[int]:
    """Return the line numbers of links that leave docs/ by a relative path."""
    return [markdown.count("\n", 0, m.start()) + 1 for m in _RELATIVE_OUT.finditer(markdown)]


class DocsSiteTest(unittest.TestCase):
    @unittest.skipIf(tomllib is None, "tomllib needs Python 3.11+")
    def test_nav_lists_every_docs_page_once(self):
        config = tomllib.loads((ROOT / "zensical.toml").read_text(encoding="utf-8"))
        nav = _nav_pages(config["project"]["nav"])
        pages = {path.relative_to(DOCS).as_posix() for path in DOCS.rglob("*.md")}

        self.assertEqual(len(nav), len(set(nav)), "zensical.toml nav lists a page twice")
        self.assertEqual(
            sorted(pages - set(nav)), [], "docs pages missing from the nav in zensical.toml"
        )
        self.assertEqual(
            sorted(set(nav) - pages), [], "zensical.toml nav names pages that do not exist"
        )

    def test_docs_links_do_not_leave_docs_by_relative_path(self):
        problems = []
        for path in sorted(DOCS.rglob("*.md")):
            for line in find_relative_links_out_of_docs(path.read_text(encoding="utf-8")):
                problems.append(f"{path.relative_to(ROOT).as_posix()}:{line}")
        self.assertEqual(
            problems,
            [],
            "link to a file outside docs/ with its GitHub URL, "
            "https://github.com/Siddhant-K-code/agent-trace/blob/main/<path>, "
            "since the site does not publish it",
        )

    def test_relative_link_check(self):
        markdown = "\n".join(
            [
                "See [ADR-0003](../ADRs/0003-zero-runtime-dependencies.md).",
                "[Action]: ../action.yml",
                '<img src="../assets/demo.svg">',
                "[Setup](setup.md) and [ADRs](https://github.com/o/r/tree/main/ADRs).",
            ]
        )
        self.assertEqual(find_relative_links_out_of_docs(markdown), [1, 2, 3])

    def test_docs_workflow_builds_strict_with_hash_pinned_zensical(self):
        pin = re.search(
            r"^zensical==(\S+)$", (REQUIREMENTS / "docs.in").read_text(), re.MULTILINE
        )
        self.assertIsNotNone(pin)
        self.assertRegex(
            (REQUIREMENTS / "docs.txt").read_text(),
            rf"(?m)^zensical=={re.escape(pin.group(1))} \\$",
        )

        workflow = (ROOT / ".github" / "workflows" / "docs.yml").read_text()
        self.assertIn("pip install --require-hashes -r .github/requirements/docs.txt", workflow)
        self.assertIn("run: zensical build --strict --clean", workflow)

        # CI and dev only (ADR-0003): no package metadata names zensical.
        pyproject = (ROOT / "pyproject.toml").read_text()
        self.assertNotIn("zensical", pyproject.partition("\n[tool.")[0])


if __name__ == "__main__":
    unittest.main()
