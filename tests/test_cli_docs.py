"""CLI docs must only document flags that the CLI parser accepts."""

from __future__ import annotations

import argparse
import ast
import re
import unittest
from pathlib import Path

from agent_trace.cli import (
    LABS_GROUPS,
    PLUMBING_COMMANDS,
    _command_index,
    _help_groups,
    _normalise_eval_argv,
    _normalise_policy_argv,
    _normalise_skills_argv,
    build_parser,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMANDS_MD = REPO_ROOT / "docs" / "commands.md"
OTHER_DOCS = (
    "README.md",
    "docs/agents-md-integration.md",
    "docs/security.md",
    "docs/server.md",
)
DOCSTRING_MODULES = (
    "a2a.py",
    "config_watch.py",
    "iac.py",
    "mcp_server.py",
    "server.py",
    "standup.py",
)

_HEADING = re.compile(r"^###\s+`([^`]+)`")
_FLAG = re.compile(r"(?<![\w-])(--?[A-Za-z][\w-]*)")
_CHOICES = re.compile(r"(?<![\w-])(--?[A-Za-z][\w-]*)[ =]([\w.-]+(?:\\?\|[\w.-]+)+)")
_SEPARATOR = re.compile(r"(?:^|\s)--(?:\s|$)")
_INLINE_COMMAND = re.compile(r"`agent-strace ([^`]+)`")
_POSITIONAL_PARAM = re.compile(r"\$\d")


def _subparsers(parser: argparse.ArgumentParser) -> dict:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return {}


def _parser_tree(root: argparse.ArgumentParser) -> dict[tuple[str, ...], argparse.ArgumentParser]:
    tree = {}

    def walk(parser, path):
        tree[path] = parser
        for name, child in _subparsers(parser).items():
            walk(child, path + (name,))

    walk(root, ())
    return tree


def _resolve(root, tokens: list[str]) -> tuple[str, ...]:
    """Return the deepest subcommand path named by *tokens*."""
    tokens = tokens[_command_index(tokens):]
    path: tuple[str, ...] = ()
    parser = root
    for token in tokens:
        children = _subparsers(parser)
        if token in children:
            path += (token,)
            parser = children[token]
        elif not token.startswith("-"):
            break
    return path


def _usage_tokens(text: str) -> list[str]:
    tokens = text.split()
    return _normalise_eval_argv(_normalise_skills_argv(_normalise_policy_argv(tokens)))


def find_mismatches(markdown: str) -> tuple[list[str], int]:
    """Return (mismatches, flags_checked) for usage blocks, inline
    `agent-strace ...` spans, and flag tables."""
    root = build_parser()
    tree = _parser_tree(root)
    root_actions = list(root._actions)

    def actions_for(path, subtree):
        actions = list(root_actions)
        for key, parser in tree.items():
            if key == path or (subtree and key[: len(path)] == path):
                actions.extend(parser._actions)
        return actions

    def check(lineno, label, text, actions):
        nonlocal checked
        options = {opt for action in actions for opt in action.option_strings}
        for flag in _FLAG.findall(text):
            checked += 1
            if flag not in options:
                problems.append(f"line {lineno}: {label}: {flag} is not a CLI option")
        for flag, values in _CHOICES.findall(text):
            action = next((a for a in actions if flag in a.option_strings), None)
            if action is None or not action.choices:
                continue
            documented = {v for v in values.replace("\\|", "|").split("|") if v}
            unknown = documented - {str(c) for c in action.choices}
            if unknown:
                problems.append(
                    f"line {lineno}: {label}: {flag} does not accept {sorted(unknown)}"
                )

    def check_span(lineno, text):
        path = _resolve(root, _usage_tokens(text))
        text = _SEPARATOR.split(text)[0]
        label = "agent-strace " + " ".join(path)
        check(lineno, label, text, actions_for(path, subtree=False))

    problems: list[str] = []
    checked = 0
    heading: tuple[str, ...] | None = None
    in_code = False
    usage_path: tuple[str, ...] | None = None

    for lineno, line in enumerate(markdown.splitlines(), 1):
        if line.startswith("```"):
            in_code = not in_code
            usage_path = None
            continue

        if in_code:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                usage_path = None
                continue
            spans = _INLINE_COMMAND.findall(line)
            if spans:
                # Prose in a text block, such as a copyable prompt: check
                # each `agent-strace ...` span, not the rest of the line.
                usage_path = None
                for text in spans:
                    check_span(lineno, text)
                continue
            index = line.find("agent-strace ")
            if index >= 0:
                text = line[index + len("agent-strace "):]
                usage_path = _resolve(root, _usage_tokens(text.split(" | ")[0]))
            elif usage_path is not None and line[:1].isspace():
                text = line
            else:
                usage_path = None
                continue
            text = _SEPARATOR.split(text)[0]
            label = "agent-strace " + " ".join(usage_path)
            check(lineno, label, text, actions_for(usage_path, subtree=False))
            continue

        for text in _INLINE_COMMAND.findall(line):
            check_span(lineno, text)

        match = _HEADING.match(line)
        if match:
            heading = _resolve(root, _normalise_skills_argv(match.group(1).split()))
            continue

        if heading is not None and re.match(r"^\|\s*`-", line):
            first_cell = line.split("|")[1]
            flags = " ".join(re.findall(r"`([^`]+)`", first_cell))
            label = "table for agent-strace " + " ".join(heading)
            check(lineno, label, flags, actions_for(heading, subtree=True))

    return problems, checked


def _docstring_usage(path: Path) -> str:
    """Return the ``agent-strace`` lines of a module docstring as a code block."""
    doc = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8"))) or ""
    lines = [line for line in doc.splitlines() if "agent-strace " in line]
    return "\n".join(["```", *lines, "```"])


def find_positional_params(markdown: str) -> list[str]:
    """Return ``agent-strace`` commands that use ``$1``-style shell parameters.

    The shell expands an unquoted ``$5`` to an empty string, so a pasted
    ``--budget $5`` loses its value.
    """
    problems = []
    in_code = False
    for lineno, line in enumerate(markdown.splitlines(), 1):
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            index = line.find("agent-strace ")
            commands = [line[index:]] if index >= 0 else []
        else:
            commands = ["agent-strace " + m for m in _INLINE_COMMAND.findall(line)]
        for command in commands:
            if _POSITIONAL_PARAM.search(re.sub(r"'[^']*'", "''", command)):
                problems.append(f"line {lineno}: {command.strip()}")
    return problems


def _markdown_section(text: str, heading: str) -> str:
    """Return the whitespace-normalised body of the section under *heading*."""
    lines = text.splitlines()
    start = lines.index(heading)
    level = len(heading) - len(heading.lstrip("#"))
    body, in_code = [], False
    for line in lines[start + 1:]:
        if line.startswith("```"):
            in_code = not in_code
        elif not in_code and re.match(rf"#{{1,{level}}} ", line):
            break
        body.append(line)
    return " ".join(" ".join(body).split())


class CommandsDocFlagsTest(unittest.TestCase):
    def test_commands_md_flags_exist_in_parser(self):
        problems, checked = find_mismatches(COMMANDS_MD.read_text(encoding="utf-8"))
        self.assertGreater(checked, 200)
        self.assertEqual(problems, [], "\n" + "\n".join(problems))

    def test_other_docs_flags_exist_in_parser(self):
        for name in OTHER_DOCS:
            with self.subTest(doc=name):
                text = (REPO_ROOT / name).read_text(encoding="utf-8")
                problems, checked = find_mismatches(text)
                self.assertGreater(checked, 0)
                self.assertEqual(problems, [], "\n" + "\n".join(problems))

    def test_module_docstring_flags_exist_in_parser(self):
        for name in DOCSTRING_MODULES:
            with self.subTest(module=name):
                usage = _docstring_usage(REPO_ROOT / "src" / "agent_trace" / name)
                self.assertIn("agent-strace ", usage)
                problems, _ = find_mismatches(usage)
                self.assertEqual(problems, [], "\n" + "\n".join(problems))

    def test_checker_reports_unknown_flags_and_choices(self):
        markdown = "\n".join([
            "### `auth`",
            "```",
            "agent-strace auth login --host URL",
            "agent-strace mcp [--transport stdio|http]",
            "agent-strace record --name N -- npx -y server",
            "```",
            "| Flag | Description |",
            "|---|---|",
            "| `--client-id ID` | Not an auth option |",
        ])
        problems, _ = find_mismatches(markdown)
        self.assertEqual(len(problems), 3, problems)
        self.assertIn("--host", problems[0])
        self.assertIn("['http']", problems[1])
        self.assertIn("--client-id", problems[2])

    def test_checker_follows_cli_argv_normalisation(self):
        markdown = "\n".join([
            "```",
            "agent-strace policy [SESSION_ID ...] [--output FILE] [--dry-run]",
            "agent-strace eval [session-id] [--baseline FILE]",
            "agent-strace skills eval CASES_FILE --runs N",
            "agent-strace --trace-dir DIR list",
            "```",
        ])
        problems, checked = find_mismatches(markdown)
        self.assertEqual(problems, [])
        self.assertEqual(checked, 5)

    def test_checker_reads_inline_command_spans(self):
        markdown = "\n".join([
            "| [`agent-strace watch --timeout 30m --budget 5`](docs/commands.md) | ok |",
            "Run `agent-strace drift --baseline-file old.json` to compare.",
            "Then `agent-strace record -- python app.py -x`.",
        ])
        problems, checked = find_mismatches(markdown)
        self.assertEqual(checked, 3)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("agent-strace drift: --baseline-file", problems[0])

    def test_checker_reads_command_spans_on_text_block_lines(self):
        markdown = "\n".join([
            "```text",
            "Set up agent-strace (url): `uv tool install --upgrade agent-strace`, then "
            "`agent-strace setup --cli gemini` and `agent-strace replay --no-such-flag`.",
            "```",
        ])
        problems, checked = find_mismatches(markdown)
        self.assertEqual(checked, 2)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("agent-strace replay: --no-such-flag", problems[0])

    def test_docs_do_not_use_positional_shell_parameters(self):
        for path in (COMMANDS_MD, *(REPO_ROOT / name for name in OTHER_DOCS)):
            with self.subTest(doc=path.name):
                problems = find_positional_params(path.read_text(encoding="utf-8"))
                self.assertEqual(problems, [], "\n" + "\n".join(problems))

    def test_positional_parameter_check(self):
        markdown = "\n".join([
            "| [`agent-strace watch --budget $5`](x) | inline |",
            "```",
            "agent-strace watch --rules mcp-poisoning,budget:$5",
            "agent-strace search 'cost: $5'",
            'agent-strace watch --agent-pid "$(pgrep -n claude)" --budget 5',
            "```",
            "Pass `5`, not `$5`.",
        ])
        problems = find_positional_params(markdown)
        self.assertEqual([p.split(":", 1)[0] for p in problems], ["line 1", "line 3"])


class AuditToolsDocTest(unittest.TestCase):
    """Every shadow AI tool signature must be named wherever the tools are listed."""

    def setUp(self):
        from agent_trace import shadow_ai

        self.tools = list(shadow_ai.FILE_SIGNALS)
        self.listings = {
            "docs/commands.md": _markdown_section(
                COMMANDS_MD.read_text(encoding="utf-8"), "### `audit-tools`"),
            "docs/security.md": _markdown_section(
                (REPO_ROOT / "docs" / "security.md").read_text(encoding="utf-8"),
                "## Shadow AI detection"),
            "shadow_ai.py": " ".join((shadow_ai.__doc__ or "").split()),
        }

    def test_detected_tools_are_listed(self):
        for source, text in self.listings.items():
            for tool in self.tools:
                with self.subTest(source=source, tool=tool):
                    self.assertIn(tool, text)

    def test_audit_tools_does_not_claim_mcp_detection(self):
        self.assertNotIn("MCP", self.listings["docs/commands.md"])


class LabsDocTest(unittest.TestCase):
    def test_labs_md_lists_every_hidden_command(self):
        text = (REPO_ROOT / "docs" / "labs.md").read_text(encoding="utf-8")
        hidden = [
            *PLUMBING_COMMANDS,
            *(name for _, members in LABS_GROUPS for name in members),
        ]
        missing = [name for name in hidden if f"| [`{name}`](" not in text]
        self.assertEqual(missing, [])


class CommandsDocOrderTest(unittest.TestCase):
    def test_command_sections_follow_help_all(self):
        listed = [
            name for _, members in _help_groups(True) for name in members
            if name != "labs"
        ]
        documented, in_code = [], False
        for line in COMMANDS_MD.read_text(encoding="utf-8").splitlines():
            if line.startswith("```"):
                in_code = not in_code
            elif not in_code and (match := _HEADING.match(line)) and match.group(1) in listed:
                documented.append(match.group(1))
        self.assertEqual(documented, [name for name in listed if name in documented])


if __name__ == "__main__":
    unittest.main()
