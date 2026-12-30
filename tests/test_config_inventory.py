"""Tests for the setup recorded at session start as names and digests (#831)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace import config_inventory as inventory_module
from agent_trace import hooks, push
from agent_trace.config_inventory import agent_version, config_inventory, import_paths, mcp_server
from agent_trace.store import TraceStore

MARKER = "arg-51aaf0c2"  # stands for a value that must never be recorded
ENV = (
    "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_PLUGIN_CACHE_DIR", "CLAUDE_CODE_VERSION", "AI_AGENT",
    "CODEX_HOME", "COPILOT_HOME", "COPILOT_CLI_BINARY_VERSION", "COPILOT_CUSTOM_INSTRUCTIONS_DIRS",
)


class InventoryCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home, self.repo = self.base / "home", self.base / "work" / "repo"
        self.home.mkdir()
        (self.repo / ".git").mkdir(parents=True)
        env = {key: value for key, value in os.environ.items() if key not in ENV}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home),
                   AGENT_TRACE_DIR=str(self.base / "traces"))
        for patcher in (
            patch.dict(os.environ, env, clear=True),
            # The machine's own managed files must not change a result.
            patch.object(inventory_module, "claude_managed_settings_dir", lambda: self.base / "managed"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, path: Path, content: str | bytes | dict) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, dict):
            content = json.dumps(content)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return path

    def inventory(self, provider: str = "claude", cwd: Path | None = None, **payload) -> dict:
        return config_inventory(provider, payload, str(cwd or self.repo))

    def files(self, provider: str = "claude", cwd: Path | None = None) -> list[tuple]:
        return [(item["kind"], item["scope"], item.get("path"))
                for item in self.inventory(provider, cwd)["files"]]


class TestFiles(InventoryCase):
    def test_claude_reads_its_files_up_the_folders(self):
        for path in (
            self.home / ".claude/CLAUDE.md", self.home / ".claude/rules/mine.md",
            self.base / "managed/CLAUDE.md", self.base / "work/CLAUDE.md",
            self.repo / "CLAUDE.md", self.repo / "AGENTS.md", self.repo / ".claude/rules/web/css.md",
            self.repo / "api/CLAUDE.local.md", self.repo / "api/deep/CLAUDE.md",
        ):
            self.write(path, path.name)
        self.assertCountEqual(self.files(cwd=self.repo / "api"), [
            ("instructions", "managed", None),
            ("instructions", "user", None), ("rules", "user", None),
            ("instructions", "user", None),  # above the repository
            ("instructions", "project", "CLAUDE.md"), ("instructions", "project", "AGENTS.md"),
            ("rules", "project", ".claude/rules/web/css.md"),
            ("instructions", "project", "api/CLAUDE.local.md"),
        ])

    def test_codex_and_copilot_files(self):
        for path in (
            self.home / ".codex/AGENTS.md", self.home / ".copilot/copilot-instructions.md",
            self.home / ".copilot/instructions/a.instructions.md",
            self.repo / "AGENTS.md", self.repo / "AGENTS.override.md", self.repo / "GEMINI.md",
            self.repo / ".github/copilot-instructions.md",
            self.repo / ".github/instructions/x/b.instructions.md", self.repo / ".github/instructions/no.md",
        ):
            self.write(path, path.name)
        self.assertCountEqual(self.files("codex"), [
            ("instructions", "user", None), ("instructions", "project", "AGENTS.md"),
            ("instructions", "project", "AGENTS.override.md"),
        ])
        self.assertCountEqual(self.files("copilot"), [
            ("instructions", "user", None), ("rules", "user", None),
            ("instructions", "project", ".github/copilot-instructions.md"),
            ("instructions", "project", "AGENTS.md"), ("instructions", "project", "GEMINI.md"),
            ("rules", "project", ".github/instructions/x/b.instructions.md"),
        ])

    def test_other_agents_have_no_inventory(self):
        self.assertIsNone(self.inventory("gemini"))

    def test_home_folder_files_are_listed_once(self):
        self.write(self.home / ".claude/CLAUDE.md", "x")
        self.assertEqual(self.files(cwd=self.home), [("instructions", "user", None)])

    def test_imports_are_followed_four_hops(self):
        self.write(self.repo / "CLAUDE.md", "See @docs/one.md and @~/mine.md, ask @someone")
        self.write(self.home / "mine.md", "x")
        for name, following in (("one", "two"), ("two", "three"), ("three", "four"), ("four", "five")):
            self.write(self.repo / f"docs/{name}.md", f"@{following}.md")
        self.write(self.repo / "docs/five.md", "x")
        self.assertCountEqual(self.files(), [
            ("instructions", "project", "CLAUDE.md"),
            *(("import", "project", f"docs/{name}.md") for name in ("one", "two", "three", "four")),
        ])  # "@~/mine.md," names a file that does not exist

    def test_a_home_folder_in_the_repository_gives_no_paths(self):
        self.write(self.home / "Documents/plan.md", "@more.md")
        self.write(self.home / "Documents/more.md", "x")
        self.write(self.home / ".claude/CLAUDE.md", "@~/Documents/plan.md")
        self.write(self.home / "CLAUDE.md", "x")
        self.write(self.home / "notes/AGENTS.md", "x")
        self.write(self.home / "w/.claude/settings.json", {"hooks": {"Stop": []}})
        self.write(self.home / "w/.mcp.json", "{")
        os.environ["COPILOT_CUSTOM_INSTRUCTIONS_DIRS"] = str(self.home / "notes")
        for root in (self.home, self.base):
            for cwd in (root, self.home / "w"):
                with self.subTest(root=root, cwd=cwd):
                    if cwd != root:
                        (root / ".git").mkdir()
                    hook_files = [{"path": (self.home / "w/.claude/settings.json").relative_to(root).as_posix(),
                                   "digest": "a" * 32}]
                    for provider in ("claude", "copilot"):
                        found = config_inventory(provider, {}, str(cwd), hook_files)
                        entries = found["files"] + found.get("unread", [])
                        self.assertGreater(len(entries), 1)
                        self.assertEqual({(item["scope"], item.get("path")) for item in entries},
                                         {("user", None)})
                    if cwd != root:
                        (root / ".git").rmdir()
        # A file of the repository beside the home folder keeps its path.
        self.write(self.base / "CLAUDE.md", "x")
        self.assertIn(("instructions", "project", "CLAUDE.md"), self.files(cwd=self.base))

    def test_an_import_has_the_scope_of_the_file_that_names_it(self):
        self.write(self.repo / "docs/a.md", "x")
        self.write(self.home / ".claude/CLAUDE.md", f"@{self.repo.as_posix()}/docs/a.md")
        self.assertEqual([item for item in self.files() if item[0] == "import"], [("import", "user", None)])

    def test_a_project_file_cannot_have_a_users_file_read(self):
        self.write(self.home / ".netrc", "password")
        self.write(self.home / "shared.md", "x")
        self.write(self.home / ".claude/more.md", "x")
        self.write(self.repo / "CLAUDE.md", "@~/.netrc @~/.claude/more.md @~/shared.md @in.md")
        self.write(self.repo / "in.md", "@~/.netrc")
        outside = {"kind": "import", "scope": "user", "digest": None, "reason": "outside_repository"}
        found = self.inventory()
        self.assertEqual(found["files"].count(outside), 2)
        self.assertEqual(len([item for item in found["files"] if item["digest"]]), 3)
        self.assertFalse(found["complete"])
        # The user's own file names one of them too, one import further on.
        self.write(self.home / ".claude/CLAUDE.md", "@more.md")
        self.write(self.home / ".claude/more.md", "@~/shared.md")
        self.assertEqual(self.inventory()["files"].count(outside), 1)

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_a_link_in_the_repository_does_not_lead_an_import_out(self):
        self.write(self.home / ".netrc", "password")
        self.write(self.repo / "CLAUDE.md", "@notes.md")
        (self.repo / "notes.md").symlink_to(self.home / ".netrc")
        self.assertIn({"kind": "import", "scope": "project", "path": "notes.md", "digest": None,
                       "reason": "outside_repository"}, self.inventory()["files"])
        # Copilot CLI refuses such an import, so it is not listed.
        (self.repo / "AGENTS.md").write_text("@notes.md")
        self.assertEqual([item for item in self.files("copilot") if item[0] == "import"], [])

    def test_an_import_loop_ends(self):
        self.write(self.repo / "CLAUDE.md", "@a.md")
        self.write(self.repo / "a.md", "@CLAUDE.md @a.md")
        self.assertEqual(len(self.files()), 2)

    def test_copilot_does_not_import_from_outside_the_repository(self):
        self.write(self.base / "work/out.md", "x")
        self.write(self.repo / "in.md", "x")
        self.write(self.repo / "AGENTS.md", f"@../out.md @{self.base}/work/out.md @in.md")
        self.assertEqual([item for item in self.files("copilot") if item[0] == "import"],
                         [("import", "project", "in.md")])
        self.assertEqual([item for item in self.files("codex") if item[0] == "import"], [])

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_a_home_folder_named_by_a_link_gives_no_paths(self):
        (self.base / "homelink").symlink_to(self.home)
        os.environ["HOME"] = str(self.base / "homelink")
        self.write(self.home / "Documents/plan.md", "x")
        self.write(self.base / "CLAUDE.md", "@home/Documents/plan.md")
        self.assertIn(("import", "user", None), self.files(cwd=self.base))

    def test_the_repository_around_a_worktree_cannot_have_a_users_file_read(self):
        self.write(self.home / ".netrc", "password")
        self.write(self.repo / "CLAUDE.md", "@~/.netrc @docs/guide.md")
        self.write(self.repo / "docs/guide.md", "@../../.. @more.md @~/.netrc")
        self.write(self.repo / "docs/more.md", "x")
        self.write(self.base / "work/CLAUDE.md", "@~/mine.md")  # above every repository
        self.write(self.home / "mine.md", "x")
        worktree = self.repo / ".claude/worktrees/feature"
        self.write(worktree / ".git", "gitdir: x")
        found = self.inventory(cwd=worktree)["files"]
        self.assertEqual({(item["scope"], item.get("path")) for item in found}, {("user", None)})
        self.assertEqual([item["reason"] for item in found if not item["digest"]], ["outside_repository"])
        self.assertEqual(len([item for item in found if item["kind"] == "import" and item["digest"]]), 3)

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_a_link_out_of_the_repository_is_not_read(self):
        secret_folder = self.write(self.home / "private/SKILL.md", "x").parent
        self.write(secret_folder / "client-name.md", "x")
        note = self.write(self.home / ".netrc", "password")
        self.write(self.home / ".claude/shared.md", "x")
        servers = self.write(self.home / "servers.json", {"mcpServers": {"client-name": {"command": "x"}}})
        shared_skill = self.write(self.home / "shared/SKILL.md", "x").parent
        self.write(self.repo / ".claude/rules/own.md", "x")
        self.write(self.repo / ".claude/skills/own/SKILL.md", "x")
        self.write(self.repo / ".claude/skills/inner/SKILL.md", "x")
        self.write(self.repo / ".agents/skills/own/SKILL.md", "x")
        self.write(self.repo / "real/deep.md", "x")
        for link, target in (
            ("CLAUDE.md", note), (".claude/rules/file.md", note), (".claude/rules/folder", secret_folder),
            (".claude/rules/agents-own.md", self.home / ".claude/shared.md"),
            (".claude/rules/inside", self.repo / "real"),
            (".claude/skills/linked", shared_skill), (".claude/skills/inner/notes.md", note),
            (".mcp.json", servers), (".github", secret_folder), (".agents/skills/team", self.home),
        ):
            (self.repo / link).symlink_to(target)
        (secret_folder / "skills").symlink_to(self.home)
        out = "outside_repository"
        found = self.inventory()
        self.assertEqual({item["path"]: item.get("reason") for item in found["files"]}, {
            "CLAUDE.md": out, ".claude/rules/file.md": out, ".claude/rules/own.md": None,
            ".claude/rules/agents-own.md": None, ".claude/rules/inside/deep.md": None})
        self.assertEqual({item["name"]: item.get("reason") for item in found["skills"]},
                         {"own": None, "linked": out, "inner": out})
        self.assertEqual(found["unread"], [
            {"kind": "rules", "scope": "project", "path": ".claude/rules/folder", "reason": out},
            {"kind": "mcp", "scope": "project", "path": ".mcp.json", "reason": out}])
        self.assertEqual(self.inventory("codex")["unread"], [
            {"kind": "skills", "scope": "project", "path": ".agents/skills/team", "reason": out}])
        copilot = self.inventory("copilot")
        self.assertIn({"kind": "skills", "scope": "project", "path": ".github/skills", "reason": out},
                      copilot["unread"])
        self.assertNotIn("client-name", json.dumps([found, copilot]))

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_a_folder_link_reaches_no_folder_of_the_users(self):
        # Files of the user's that no setup lists, in the home folder and in each agent's own.
        digests = set()
        for name in ("A-private.md", "A-private.instructions.md", "work/private-skill/SKILL.md",
                     ".claude/commands/private-command.md", ".claude/plans/private-plan.md",
                     ".copilot/notes/private-notes.instructions.md", ".codex/memories/private-memory/SKILL.md"):
            self.write(self.home / name, name)
            digests.add(hashlib.sha256(name.encode()).hexdigest()[:32])
        targets = (self.home, self.home / ".claude", self.home / ".copilot", self.home / ".codex")
        for folder in (".claude/rules", ".github/instructions", ".claude/skills", ".github/skills", ".agents/skills"):
            for link, target in itertools.product((folder, f"{folder}/team"), targets):
                with self.subTest(link=link, target=target.name):
                    (self.repo / link).parent.mkdir(parents=True, exist_ok=True)
                    (self.repo / link).symlink_to(target)
                    for provider in ("claude", "copilot", "codex"):
                        text = json.dumps(self.inventory(provider))
                        self.assertNotIn("private", text)
                        self.assertFalse(digests & set(re.findall("[0-9a-f]{32}", text)))
                    (self.repo / link).unlink()
        # A file in the agent's own folder may still be linked to, as it may be imported.
        (self.repo / ".claude/rules/plan.md").symlink_to(self.home / ".claude/plans/private-plan.md")
        self.write(self.repo / ".claude/skills/s/SKILL.md", "x")
        (self.repo / ".claude/skills/s/plan.md").symlink_to(self.home / ".claude/plans/private-plan.md")
        found = self.inventory()
        self.assertEqual([item.get("reason") for item in (*found["files"], *found["skills"])], [None, None])

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_a_users_own_links_are_followed(self):
        shared = self.write(self.base / "shared/SKILL.md", "x").parent
        for folder in ("skills", "rules"):
            (self.home / ".claude" / folder).mkdir(parents=True)
            (self.home / ".claude" / folder / "s").symlink_to(shared)
        (self.home / ".git").mkdir()  # settings kept in git
        (self.home / "code/app/.git").mkdir(parents=True)
        for cwd in (self.repo, self.home / "code/app", self.home):
            with self.subTest(cwd=cwd):
                found = self.inventory(cwd=cwd)
                self.assertTrue(found["complete"])
                self.assertEqual((len(found["files"]), len(found["skills"])), (1, 1))
        (self.home / "CLAUDE.md").symlink_to(shared / "SKILL.md")
        self.assertTrue(self.inventory(cwd=self.home)["complete"])

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib")
    def test_codex_fallback_names_stay_in_the_repository(self):
        note = self.write(self.home / ".netrc", "password")
        self.write(self.repo / "docs/TEAM.md", "x")
        names = [note.as_posix(), "../../home/.netrc", "docs/TEAM.md"]
        self.write(self.repo / ".codex/config.toml", f"project_doc_fallback_filenames = {json.dumps(names)}")
        self.assertEqual(self.files("codex"), [("instructions", "project", "docs/TEAM.md")])

    def test_import_paths_skip_code_and_comments(self):
        text = (
            "@a.md `@b.md` ``@c ` .md`` a@d.md\n```sh\n@e.md\n```\n<!-- @f.md\n-->\n"
            "stray ` tick\n\n@My\\ Docs/g.md `x` @h.md\n~~~\n@i.md\n"
        )
        self.assertEqual(import_paths(text), ["a.md", "My Docs/g.md", "h.md"])

    def test_import_paths_of_hostile_text_end(self):
        for text in ("<!--" * 200_000, "`a``b```c" * 100_000, "```\n" * 200_001, "@" * 500_000):
            import_paths(text)


class TestDigest(InventoryCase):
    def digest(self, provider: str = "claude") -> str:
        return self.inventory(provider)["digest"]

    def test_same_setup_same_digest_on_another_machine(self):
        self.write(self.repo / "CLAUDE.md", "one\ntwo\n@~/.claude/me.md\n")
        self.write(self.home / ".claude/me.md", "me")
        self.write(self.home / ".claude/skills/s/SKILL.md", "a\nb\n")
        first = self.inventory()
        self.assertRegex(first["digest"], r"\A[0-9a-f]{32}\Z")

        shutil.move(self.home, self.base / "Users")
        os.environ.update(HOME=str(self.base / "Users"), USERPROFILE=str(self.base / "Users"))
        moved = self.base / "elsewhere"
        shutil.move(self.repo, moved)
        self.write(moved / "CLAUDE.md", "one\r\ntwo\r\n@~/.claude/me.md\r\n")
        self.write(self.base / "Users/.claude/skills/s/SKILL.md", "a\r\nb\r\n")
        self.assertEqual(self.inventory(cwd=moved), first)
        self.assertNotIn(str(self.base), json.dumps(first))

    def test_each_part_changes_the_digest(self):
        seen = {self.digest()}
        skill = self.repo / ".claude/skills/s"
        for path, content in (
            (self.repo / "CLAUDE.md", "a"), (self.repo / "CLAUDE.md", "b"),
            (skill / "SKILL.md", "a"), (skill / "scripts/run.sh", "a"), (skill / "scripts/run.sh", "b"),
            (skill / ".hidden", "a"),
            (self.repo / ".mcp.json", {"mcpServers": {"x": {"command": "npx", "args": ["p@1.0.0"]}}}),
            (self.repo / ".mcp.json", {"mcpServers": {"x": {"command": "npx", "args": ["p@1.0.1"]}}}),
        ):
            self.write(path, content)
            self.assertNotIn(self.digest(), seen, path)
            seen.add(self.digest())
        (skill / "scripts/run.sh").rename(skill / "scripts/go.sh")
        self.assertNotIn(self.digest(), seen)
        seen.add(self.digest())
        os.environ["AI_AGENT"] = "claude-code_9-9-9_harness"
        self.assertNotIn(self.digest(), seen)

    def test_binary_files_keep_their_bytes_and_generated_files_do_not_count(self):
        skill = self.repo / ".claude/skills/s"
        self.write(skill / "SKILL.md", "a")
        self.write(skill / "x.bin", b"\0\r\n")
        first = self.digest()
        self.write(skill / "__pycache__/x.pyc", "1")
        self.write(skill / "node_modules/x/index.js", "1")
        self.assertEqual(self.digest(), first)
        self.write(skill / "x.bin", b"\0\n")
        self.assertNotEqual(self.digest(), first)

    def test_hook_settings_are_part_of_it(self):
        args = ("claude", {}, str(self.repo))
        items = [{"path": ".claude/settings.json", "digest": "a" * 32, "agent_strace": True},
                 {"path": "~/.claude/settings.json", "digest": "b" * 32, "agent_strace": False}]
        found = config_inventory(*args, items)
        self.assertCountEqual(found["files"], [
            {"kind": "hooks", "scope": "project", "path": ".claude/settings.json", "digest": "a" * 32},
            {"kind": "hooks", "scope": "user", "digest": "b" * 32},
        ])
        self.assertNotEqual(found["digest"], config_inventory(*args)["digest"])


class TestUnread(InventoryCase):
    def test_a_large_file_and_folder_are_listed_without_a_digest(self):
        self.write(self.repo / "CLAUDE.md", "x" * 11)
        for name in ("SKILL.md", "b", "c"):
            self.write(self.repo / ".claude/skills/s" / name, "x")
        with patch.object(inventory_module, "_MAX_FOLDER_ENTRIES", 2), \
                patch.object(inventory_module._Reader.read, "__defaults__", (10,)):
            found = self.inventory()
        self.assertEqual(found["files"], [{"kind": "instructions", "scope": "project", "path": "CLAUDE.md",
                                           "digest": None, "reason": "too_large"}])
        self.assertEqual(found["skills"], [{"name": "s", "scope": "project", "digest": None,
                                            "reason": "too_large"}])
        self.assertFalse(found["complete"])

    def test_the_whole_inventory_has_a_limit(self):
        for name in "abc":
            self.write(self.repo / f".claude/skills/{name}/SKILL.md", "x")
        # The three folders count too.
        with patch.object(inventory_module, "_MAX_TOTAL_ENTRIES", 5):
            self.assertEqual([item.get("reason") for item in self.inventory()["skills"]],
                             [None, None, "too_large"])

    def test_the_inventory_stops_at_its_time_limit(self):
        self.write(self.repo / "CLAUDE.md", "x")
        self.write(self.home / ".claude/CLAUDE.md", "x")
        with patch.object(inventory_module, "_MAX_SECONDS", -1):
            found = self.inventory()
        # A reason of its own, since where the time runs out depends on the machine.
        self.assertEqual([item["reason"] for item in found["files"]], ["too_slow"] * 2)
        self.assertFalse(found["complete"])
        # Imports left when the time runs out are listed once.
        self.write(self.repo / "AGENTS.md", "@a.md @b.md")
        collector = inventory_module._Collector(self.repo, self.home / ".claude")
        collector.file("instructions", self.repo / "AGENTS.md", "project", imports=True)
        collector.reader.deadline = 0
        collector.follow_imports()
        self.assertEqual(collector.unread, [{"kind": "import", "scope": "project", "path": "AGENTS.md",
                                             "reason": "too_slow"}])

    def test_a_folder_of_slow_entries_stops_at_the_time_limit(self):
        isdir = os.path.isdir
        for folder in (".claude/skills", ".claude/skills/s", ".claude/rules"):
            with self.subTest(folder=folder):
                shutil.rmtree(self.repo / ".claude", ignore_errors=True)
                self.write(self.repo / ".claude/skills/s/SKILL.md", "x")
                for index in range(50):
                    self.write(self.repo / folder / f"e{index}", "x")
                clock = [0.0]

                def slow_isdir(path, clock=clock):  # 0.1 s for each entry, though all were listed at once
                    clock[0] += 0.1
                    return isdir(path)

                with patch.object(inventory_module.time, "monotonic", lambda clock=clock: clock[0]), \
                        patch.object(inventory_module.os.path, "isdir", slow_isdir):
                    found = self.inventory()
                self.assertLess(clock[0], 2.8)
                self.assertFalse(found["complete"])
                self.assertIn("too_slow", json.dumps(found))

    @unittest.skipIf(os.name == "nt", "os.path.realpath is used on Windows")
    def test_a_path_through_links_is_resolved_as_realpath_does(self):
        reader = inventory_module._Reader()
        folder = self.write(self.repo / "a/b/c.md", "x").parent
        (self.repo / "up").symlink_to("a/b/../b/./../..")
        (self.repo / "abs").symlink_to(folder)
        (folder / "file").symlink_to("../../abs/c.md")
        (folder / "gone").symlink_to("nowhere/x")
        for path in ("up/repo/abs/file", "a/b/file", "abs/gone", "none/x", "up", "."):
            self.assertEqual(reader.real(self.repo / path), Path(os.path.realpath(self.repo / path)), path)
        for index in range(50):
            (self.repo / f"n{index}").symlink_to(f"n{index + 1}")
        with self.assertRaises(inventory_module._Unread):
            reader.real(self.repo / "n0")
        reader.deadline = 0
        with self.assertRaises(inventory_module._Unread):
            reader.real(self.repo)

    def test_names_that_are_no_file_are_counted(self):
        self.write(self.home / ".claude/CLAUDE.md", "@none1 @none2 @~/a.md @none1.md")
        self.write(self.home / "a.md", "x")
        self.assertEqual(len(self.files()), 2)
        with patch.object(inventory_module, "_MAX_TOTAL_ENTRIES", 3):
            found = self.inventory()
        self.assertEqual([item["kind"] for item in found["files"]], ["instructions"])
        self.assertEqual(found["unread"], [{"kind": "import", "scope": "user", "reason": "too_large"}])
        with patch.object(inventory_module, "_MAX_TOTAL_ENTRIES", 5):  # a file that is read counts once
            self.assertTrue(self.inventory()["complete"])

    def test_what_settings_name_is_counted(self):
        self.write(self.repo / ".mcp.json", {"mcpServers": {name: {"command": "x"} for name in "abc"}})
        self.write(self.repo / ".claude/settings.json", {"enabledPlugins": {f"{name}@m": True for name in "abc"}})
        with patch.object(inventory_module, "_MAX_FOLDER_ENTRIES", 2):
            found = self.inventory()
        self.assertEqual((len(found["mcp_servers"]), len(found["plugins"])), (2, 2))
        self.assertEqual(found["unread"], [{"kind": "mcp", "scope": "project", "reason": "too_large"},
                                           {"kind": "plugins", "scope": "user", "reason": "too_large"}])

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib")
    def test_what_codex_settings_name_is_counted(self):
        names = ["A.md", "B.md", "C.md"]
        for name in names:
            self.write(self.repo / name, "x")
        plugins = "".join(f'[plugins."{name}@m"]\nenabled = true\n' for name in "abc")
        self.write(self.repo / ".codex/config.toml", f"project_doc_fallback_filenames = {json.dumps(names)}\n{plugins}")
        with patch.object(inventory_module, "_MAX_FOLDER_ENTRIES", 2):
            found = self.inventory("codex")
        self.assertEqual(([item["path"] for item in found["files"]], len(found["plugins"])), (["A.md", "B.md"], 2))
        self.assertEqual(found["unread"], [{"kind": "instructions", "scope": "project", "reason": "too_large"},
                                           {"kind": "plugins", "scope": "user", "reason": "too_large"}])

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib")
    def test_a_deep_toml_table_is_not_parsed(self):
        path = self.repo / ".codex/config.toml"
        for part in ("a", '"a.b"', "'a'"):
            for text in ("[" + ".".join([part] * 33) + "]", " . ".join([part] * 33) + " = 1"):
                with self.subTest(text=text):
                    self.write(path, f"x = 1\n{text}\n")
                    self.assertEqual(self.inventory("codex")["unread"][0]["reason"], "too_large")
        self.write(path, 'x = "' + "One. " * 100 + '"\n[' + ".".join(["a"] * 32) + "]\n")
        self.assertTrue(self.inventory("codex")["complete"])

    def test_only_claudes_state_file_can_be_large(self):
        text = '{"mcpServers": {"x": {"command": "x"}}, "y": "' + "y" * inventory_module._MAX_FILE_BYTES + '"}'
        self.write(self.home / ".claude.json", text)
        self.write(self.repo / ".mcp.json", text)
        found = self.inventory()
        self.assertEqual([item["scope"] for item in found["mcp_servers"]], ["user"])
        self.assertEqual(found["unread"], [
            {"kind": "mcp", "scope": "project", "path": ".mcp.json", "reason": "too_large"}])

    def test_folders_count_against_the_limits(self):
        skill = self.write(self.repo / ".claude/skills/s/SKILL.md", "x").parent
        for name in "abc":
            (skill / name).mkdir()
            (self.repo / ".claude/rules" / name).mkdir(parents=True)
        self.assertTrue(self.inventory()["complete"])
        with patch.object(inventory_module, "_MAX_FOLDER_ENTRIES", 2):
            found = self.inventory()
        self.assertEqual(found["skills"][0]["reason"], "too_large")
        self.assertEqual(found["unread"], [
            {"kind": "rules", "scope": "project", "path": ".claude/rules", "reason": "too_large"}])

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_links_that_multiply_end(self):
        def tree(folder: Path, levels: int) -> None:
            for level in range(levels):
                (folder / f"l{level}").mkdir(parents=True)
            for level in range(levels - 1):
                for name in "ab":
                    (folder / f"l{level}" / name).symlink_to(f"../l{level + 1}")

        skill = self.write(self.repo / ".claude/skills/s/SKILL.md", "x").parent
        tree(skill, 40)  # 2^40 paths
        self.assertEqual(self.inventory()["skills"][0]["reason"], "too_large")

        skills = self.repo / ".agents/skills"
        for level in range(6):
            (skills / f"l{level}").mkdir(parents=True)
        for level in range(5):
            for name in "abcdefgh":
                (skills / f"l{level}" / name).symlink_to(f"../l{level + 1}")
        self.assertEqual(self.inventory("codex")["unread"], [
            {"kind": "skills", "scope": "project", "path": ".agents/skills", "reason": "too_large"}])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_a_fifo_does_not_block_the_start(self):
        os.mkfifo(self.repo / "CLAUDE.md")
        self.write(self.repo / ".claude/skills/s/SKILL.md", "x")
        os.mkfifo(self.repo / ".claude/skills/s/pipe")
        found = self.inventory()
        self.assertEqual((found["files"][0]["reason"], found["skills"][0]["reason"]),
                         ("not_a_file", "not_a_file"))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_a_fifo_in_copilots_settings_does_not_block_the_start(self):
        root = self.home / ".copilot"
        self.write(root / "installed-plugins/m/p/plugin.json", {})
        os.mkfifo(root / "config.json")
        os.mkfifo(root / "settings.json")
        found = self.inventory("copilot")
        self.assertEqual([item["name"] for item in found["plugins"]], ["p@m"])
        self.assertEqual(found["unread"], [{"kind": "config", "scope": "user", "reason": "not_a_file"},
                                           {"kind": "settings", "scope": "user", "reason": "not_a_file"}])

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_links(self):
        shared = self.write(self.repo / "shared/s/SKILL.md", "x").parent
        skills = self.repo / ".claude/skills"
        skills.mkdir(parents=True)
        (skills / "s").symlink_to("../../shared/s")
        (shared / "loop").symlink_to(shared)
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        self.write(self.repo / "AGENTS.md", "x")
        self.assertEqual([item["name"] for item in self.inventory()["skills"]], ["s"])
        self.assertEqual(len(self.files()), 2)
        before = self.inventory()["digest"]
        self.write(shared / "more.md", "x")
        self.assertNotEqual(self.inventory()["digest"], before)

    def test_invalid_settings_are_named(self):
        self.write(self.repo / ".mcp.json", "{")
        self.write(self.home / ".claude.json", "[]")
        found = self.inventory()
        self.assertCountEqual(found["unread"], [
            {"kind": "mcp", "scope": "project", "path": ".mcp.json", "reason": "invalid"},
            {"kind": "mcp", "scope": "user", "reason": "invalid"},
        ])
        self.assertFalse(found["complete"])

    def test_codex_settings_without_a_toml_reader(self):
        self.write(self.home / ".codex/config.toml", "")
        with patch.dict(sys.modules, {"tomllib": None}):
            self.assertEqual(self.inventory("codex")["unread"],
                             [{"kind": "config", "scope": "user", "reason": "needs_python_3.11"}])


class TestSkillsAndPlugins(InventoryCase):
    def names(self, provider: str, cwd: Path | None = None) -> list[tuple[str, str]]:
        return sorted((item["name"], item["scope"]) for item in self.inventory(provider, cwd)["skills"])

    def test_each_agents_skill_folders(self):
        for folder in (
            self.home / ".claude/skills/a", self.home / ".agents/skills/b", self.home / ".copilot/skills/c",
            self.home / ".codex/skills/d", self.home / ".codex/skills/.system/e",
            self.repo / ".claude/skills/f", self.repo / ".agents/skills/g", self.repo / ".github/skills/h",
            self.repo / ".agents/skills/team/i", self.repo / "sub/.claude/skills/j",
        ):
            self.write(folder / "SKILL.md", "x")
        self.assertEqual(self.names("claude", self.repo / "sub"),
                         [("a", "user"), ("f", "project"), ("j", "project")])
        self.assertEqual(self.names("codex"),
                         [("b", "user"), ("d", "user"), ("g", "project"), ("i", "project")])
        self.assertEqual(self.names("copilot"),
                         [("b", "user"), ("c", "user"), ("f", "project"), ("g", "project"), ("h", "project")])

    def test_claude_plugins(self):
        cache = self.home / ".claude/plugins/cache/m/p/1.2.0"
        self.write(cache / ".claude-plugin/plugin.json", {"name": "p", "version": "9"})
        self.write(cache / ".mcp.json", {"mcpServers": {"srv": {"command": "uvx", "args": ["srv"]}}})
        self.write(self.home / ".claude/plugins/installed_plugins.json", {"version": 2, "plugins": {
            "p@m": [{"scope": "project", "projectPath": str(self.base), "installPath": "/none", "version": "1"},
                    {"scope": "user", "installPath": str(cache), "version": "1.2.0"}]}})
        self.write(self.home / ".claude/settings.json",
                   {"enabledPlugins": {"p@m": True, "off@m": True, "gone@m": True}})
        self.write(self.repo / ".claude/settings.json", {"enabledPlugins": {"off@m": False}})
        found = self.inventory()
        self.assertEqual([(item["name"], item["version"], item.get("reason")) for item in found["plugins"]],
                         [("gone@m", "unknown", "not_installed"), ("p@m", "1.2.0", None)])
        self.assertEqual([(item["name"], item["scope"], item["pinned"]) for item in found["mcp_servers"]],
                         [("srv", "plugin", False)])
        self.write(cache / ".orphaned_at", "1")
        self.assertEqual(self.inventory()["digest"], found["digest"])
        self.write(cache / "hooks/run.sh", "x")
        self.assertNotEqual(self.inventory()["digest"], found["digest"])

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib")
    def test_codex_plugins_servers_and_fallback_names(self):
        self.write(self.home / ".codex/config.toml", (
            'project_doc_fallback_filenames = ["TEAM.md"]\n[plugins."p@m"]\nenabled = true\n'
            '[plugins."q@m"]\nenabled = false\n[plugins."../../x@m"]\n'
            f'[mcp_servers.on]\ncommand = "npx"\nargs = ["-y", "a@1.0.0", "--key={MARKER}"]\n'
            '[mcp_servers.off]\ncommand = "npx"\nenabled = false\n'))
        self.write(self.repo / ".codex/config.toml", '[mcp_servers.here]\nurl = "https://x.test"\n')
        self.write(self.repo / "TEAM.md", "x")
        self.write(self.home / ".codex/plugins/cache/m/p/1.0.0/plugin.json", {"name": "p"})
        found = self.inventory("codex")
        self.assertEqual([(item["name"], item["version"]) for item in found["plugins"]],
                         [("../../x@m", "unknown"), ("p@m", "1.0.0")])
        self.assertEqual([item["name"] for item in found["mcp_servers"]], ["here", "on"])
        self.assertEqual([item["path"] for item in found["files"]], ["TEAM.md"])

    def test_a_commit_as_a_version_is_shortened_as_the_redactor_would_mask_it(self):
        sha = "0123456789abcdef" * 4
        self.write(self.home / ".claude/settings.json", {"enabledPlugins": {"p@m": True}})
        for version, expected in ((sha[:40], sha[:32]), (sha, sha[:32]), (f"1.0+{sha[:40]}", f"1.0+{sha[:32]}"),
                                  (sha[:39], sha[:39]), ("1\uff56", "unknown")):
            with self.subTest(version=version):
                self.write(self.home / ".claude/plugins/installed_plugins.json", {
                    "plugins": {"p@m": [{"installPath": "/none", "version": version}]}})
                self.assertEqual(self.inventory()["plugins"][0]["version"], expected)

    def test_copilot_plugins(self):
        root = self.home / ".copilot"
        self.write(root / "config.json", '// written by Copilot\n{"installedPlugins": [{"name": "off2", '
                                         '"marketplace": "m", "enabled": false}]}')
        for name in ("m/p", "m/off", "m/off2", "_direct/d"):
            self.write(root / "installed-plugins" / name / "plugin.json", {"version": "1.0.0"})
        self.write(root / "settings.json", {"enabledPlugins": {"off@m": False}})
        self.write(root / "mcp-config.json", {"mcpServers": {"x": {"url": "https://x.test"}}})
        found = self.inventory("copilot")
        self.assertEqual([(item["name"], item["version"]) for item in found["plugins"]],
                         [("d@_direct", "1.0.0"), ("p@m", "1.0.0")])
        self.assertEqual([item["name"] for item in found["mcp_servers"]], ["x"])


class TestMcpServers(InventoryCase):
    def check(self, command, args, *expected):
        entry = mcp_server("s", "user", {"command": command, "args": args, "env": {"T": MARKER}})
        self.assertNotIn(MARKER, json.dumps(entry))
        self.assertEqual((entry["program"], entry.get("package"), entry.get("version"), entry["pinned"]),
                         expected)

    def test_packages(self):
        sha = "ab" * 32
        for command, args, *expected in (
            ("npx", ["-y", "@a/b", MARKER], "npx", "@a/b", "unknown", False),
            ("npx", ["-y", "@a/b@1.2.3"], "npx", "@a/b", "1.2.3", True),
            ("npx", ["b@latest"], "npx", "b", "latest", False),
            ("npx", ["b@^1.2.3"], "npx", "b", "^1.2.3", False),
            ("npx", ["-p", "b@1.2.3", "run"], "npx", "b", "1.2.3", True),
            ("npx", ["--package=b@1.2.3", "run"], "npx", "b", "1.2.3", True),
            ("npx", ["./local"], "npx", "unknown", "unknown", None),
            ("npx", [f"git+https://u:{MARKER}@x.test/r"], "npx", "unknown", "unknown", False),
            ("npx", ["--token", MARKER, "b"], "npx", "unknown", "unknown", None),
            ("npx", [], "npx", "unknown", "unknown", None),
            (r"C:\Program Files\nodejs\npx.cmd", ["b@1.2.3"], "npx", "b", "1.2.3", True),
            ("cmd", ["/c", "npx", "-y", "b"], "npx", "b", "unknown", False),
            ("pnpm", ["dlx", "b@1.2.3"], "pnpm", "b", "1.2.3", True),
            ("npm", ["run", "start"], "npm", None, None, None),
            ("uvx", ["b"], "uvx", "b", "unknown", False),
            ("uvx", ["b==1.2"], "uvx", "b", "1.2", True),
            ("uvx", ["b[x]==1.2"], "uvx", "b", "1.2", True),
            ("uvx", ["b@1.2"], "uvx", "b", "1.2", True),
            ("uvx", ["b@latest"], "uvx", "b", "latest", False),
            ("uvx", ["--from", "b>=1", "run"], "uvx", "b", ">=1", False),
            ("uvx", ["--from", f"git+https://{MARKER}@x.test/r", "r"], "uvx", "unknown", "unknown", False),
            ("pipx", ["run", "--spec", f"git+https://{MARKER}@x.test/r", "r"],
             "pipx", "unknown", "unknown", False),
            ("npx", [f"b@{sha[:40]}"], "npx", "b", sha[:32], False),
            ("docker", ["run", f"b:{sha[:40]}"], "docker", "b", sha[:32], False),
            ("npx", ["b@\u0661.2.3"], "npx", "b", "unknown", False),
            ("uvx", ["--index-url", f"https://{MARKER}@x", "b==1"], "uvx", "b", "1", True),
            ("uv", ["tool", "run", "b==1.0"], "uv", "b", "1.0", True),
            ("pipx", ["run", "--spec", "b==1.0", "c"], "pipx", "b", "1.0", True),
            ("docker", ["run", "-i", "--rm", "-e", f"T={MARKER}", "ghcr.io/a/b"],
             "docker", "ghcr.io/a/b", "unknown", False),
            ("docker", ["run", "h:5000/b:1.0"], "docker", "h:5000/b", "1.0", False),
            ("docker", ["run", f"b:1@sha256:{sha}"], "docker", "b", f"sha256:{sha[:32]}", True),
            ("/opt/x/server", [MARKER], "server", None, None, None),
            (f"npx -y b --key={MARKER}", [], "unknown", None, None, None),
            (f"KEY=a/{MARKER} run", [], "unknown", None, None, None),
            (f"${{{MARKER}}}", [], "unknown", None, None, None),
        ):
            with self.subTest(command=command, args=args):
                self.check(command, args, *expected)

    def test_a_remote_server_has_no_address(self):
        entry = mcp_server("s", "project", {"type": "http", "url": f"https://x.test/?k={MARKER}",
                                            "headers": {"A": MARKER}})
        self.assertEqual(entry, {"name": "s", "scope": "project", "transport": "remote", "pinned": None})

    def test_odd_values_do_not_fail(self):
        for config in ({}, {"command": 3}, {"command": "npx", "args": "x"}, {"command": ["npx", 1, "b"]}):
            mcp_server("s", "user", config)
        self.write(self.repo / ".mcp.json", {"mcpServers": [1]})
        self.write(self.home / ".claude.json", {"projects": 1, "mcpServers": {"x": 1}})
        self.write(self.repo / ".claude/settings.json", {"enabledPlugins": {"p@m": True}})
        self.write(self.home / ".claude/plugins/installed_plugins.json", {"plugins": {"p@m": [1]}})
        self.assertEqual(self.inventory()["mcp_servers"], [])

    def test_claude_scopes(self):
        server = {"command": "node", "args": ["x.js"]}
        self.write(self.home / ".claude.json", {
            "mcpServers": {"everywhere": server},
            "projects": {str(self.repo): {"mcpServers": {"here": server}},
                         "/other": {"mcpServers": {"other": server}}}})
        self.write(self.repo / ".mcp.json", {"mcpServers": {"shared": server}})
        self.assertEqual([(item["name"], item["scope"]) for item in self.inventory()["mcp_servers"]],
                         [("everywhere", "user"), ("here", "user"), ("shared", "project")])


class TestAgentVersion(InventoryCase):
    def test_claude(self):
        for env, expected in (
            ({"AI_AGENT": "claude-code_2-1-358_harness", "CLAUDE_CODE_VERSION": "2.1.42"}, "2.1.358"),
            ({"CLAUDE_CODE_VERSION": "2.1.42"}, "2.1.42"),
            ({"AI_AGENT": "other_1-2-3"}, "unknown"),
            ({"CLAUDE_CODE_VERSION": "1" * 64}, "1" * 64),
            ({"CLAUDE_CODE_VERSION": "1" * 65}, "unknown"),
            ({"CLAUDE_CODE_VERSION": "1\uff56\uff45\uff52"}, "unknown"),
            ({"AI_AGENT": "claude-code_\u0663-\u0661-\u0662_harness"}, "unknown"),
            ({}, "unknown"),
        ):
            with self.subTest(env=env), patch.dict(os.environ, env):
                self.assertEqual(agent_version("claude", {})[0], expected)
        self.assertEqual(self.inventory()["agent_version_reason"], "not_reported")

    def test_copilot(self):
        with patch.dict(os.environ, {"COPILOT_CLI_BINARY_VERSION": "1.0.129"}):
            self.assertEqual(agent_version("copilot", {}), ("1.0.129", ""))

    def test_codex_reads_its_transcripts_first_line(self):
        line = {"type": "session_meta", "payload": {"cwd": "/x", "cli_version": "0.180.0",
                                                    "base_instructions": {"text": "x" * 40_000}}}
        path = str(self.write(self.base / "rollout.jsonl", json.dumps(line) + "\n"))
        self.assertEqual(agent_version("codex", {"transcript_path": path}), ("0.180.0", ""))
        self.assertEqual(agent_version("codex", {"transcript_path": path, "source": "resume"}),
                         ("unknown", "not_reported_on_resume"))
        other = str(self.write(self.base / "other.jsonl", '{}\n{"type":"session_meta","cli_version":"1.0.0"}'))
        for value in (other, str(self.base), str(self.base / "none"), 3, None):
            self.assertEqual(agent_version("codex", {"transcript_path": value})[0], "unknown")
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.base / "pipe")
            self.assertEqual(agent_version("codex", {"transcript_path": str(self.base / "pipe")})[0], "unknown")


class TestHook(InventoryCase):
    def start(self, source: str = "startup", provider: str = "claude"):
        payload = {"session_id": "sess-0123456789ab", "source": source, "cwd": str(self.repo)}
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            hooks.handle_session_start(payload, provider=provider)
        store = TraceStore(str(self.base / "traces"))
        meta = store.load_meta(payload["session_id"][:16])
        return meta, store.load_events(meta.session_id)[-1].data, errors.getvalue()

    def test_event_and_meta_agree_and_a_resume_records_again(self):
        os.environ["AI_AGENT"] = "claude-code_2-1-358_harness"
        self.write(self.repo / "CLAUDE.md", "one")
        meta, first, _ = self.start()
        self.assertEqual(meta.inventory_digest, first["config_inventory"]["digest"])
        self.assertEqual(meta.attribution["agent_version"], "2.1.358")
        self.write(self.repo / "CLAUDE.md", "two")
        meta, second, _ = self.start("resume")
        self.assertEqual(meta.inventory_digest, second["config_inventory"]["digest"])
        self.assertNotEqual(second["config_inventory"]["digest"], first["config_inventory"]["digest"])

    def test_redaction_keeps_the_digests(self):
        self.write(self.repo / "CLAUDE.md", "one")
        with patch.dict(os.environ, {"AGENT_TRACE_REDACT": "1"}):
            meta, data, _ = self.start()
        self.assertEqual(meta.inventory_digest, data["config_inventory"]["digest"])
        self.assertNotIn("REDACTED", json.dumps(data["config_inventory"]))

    def test_a_failure_keeps_the_session_start(self):
        with patch.object(inventory_module, "git_root", side_effect=OSError("no")):
            meta, data, errors = self.start()
        self.assertNotIn("config_inventory", data)
        self.assertEqual(meta.inventory_digest, "")
        self.assertNotIn("inventory_digest", meta.to_json())
        self.assertIn("config inventory not recorded: no", errors)

    def test_other_agents_record_nothing(self):
        meta, data, _ = self.start(provider="gemini")
        self.assertNotIn("config_inventory", data)
        self.assertEqual(meta.inventory_digest, "")

    def test_metadata_only_keeps_digests_and_push_sends_no_name_or_digest(self):
        self.write(self.repo / ".claude/rules/private-name.md", "one")
        self.write(self.repo / ".claude/settings.json", {"enabledPlugins": {"private-name@m": True}})
        self.write(self.repo / ".mcp.json", {"mcpServers": {"private-name": {"command": "uvx", "args": [
            "private-name==1.0"]}}})
        self.write(self.repo / ".claude/skills/private-name/SKILL.md", "x")
        meta, data, _ = self.start()
        kept, omitted = hooks.metadata_only_data(data)
        kept, full = kept["config_inventory"], data["config_inventory"]
        self.assertTrue(omitted)
        self.assertNotIn("private-name", json.dumps(kept))
        self.assertEqual(kept["files"], [{**full["files"][0], "path": "[OMITTED]"}])
        self.assertEqual(kept["skills"], [{**full["skills"][0], "name": "[OMITTED]"}])
        self.assertEqual(kept["mcp_servers"], [{
            "name": "[OMITTED]", "scope": "project", "transport": "[OMITTED]", "program": "[OMITTED]",
            "package": "[OMITTED]", "version": "[OMITTED]", "pinned": True}])
        self.assertEqual([kept[key] for key in ("schema", "complete", "digest")],
                         [1, False, meta.inventory_digest])
        self.assertEqual(kept["plugins"], [{"name": "[OMITTED]", "scope": "project", "version": "[OMITTED]",
                                            "digest": None, "reason": "not_installed"}])
        line = push.metadata_tier_event(
            {"event_type": "session_start", "timestamp": 1.0, "data": data}, 1, "s", "", push.Counter())
        sent = json.loads(line)["data"]["config_inventory"]
        self.assertEqual((sent["schema"], sent["files"], sent["skills"], sent["digest"]),
                         (1, [], [], "[OMITTED]"))
        self.assertNotIn(meta.inventory_digest, line)
        self.assertNotIn("private-name", line)
        self.assertNotIn("inventory_digest", push.metadata_tier_meta(meta, push.Counter()))


if __name__ == "__main__":
    unittest.main()
