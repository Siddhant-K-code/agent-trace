import copy
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

try:
    import _escapes
except ImportError:  # pragma: no cover - run as a package module
    from tests import _escapes

from agent_trace.cli import _codex_config_dir, build_parser
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.review import is_test_command
from agent_trace.skills import (
    USER_SKILL_DIRS,
    _codex_skill_root,
    aggregate_reports,
    analyze_session,
    build_session_report,
    cmd_skills,
    command_signatures,
    discover_skills,
    event_arguments,
    extract_skill_commands,
    format_aggregate_text,
    format_session_text,
    load_claude_history,
)
from agent_trace.store import TraceStore

BODY_SENTINEL = "SKILLBODYSENTINEL7731"
PROMPT_SENTINEL = "PROMPTSENTINEL4402"
T0 = 1_700_000_000.0


def _write_skill(base: Path, name: str, body: str, *, frontmatter_name: str | None = None,
                 resources: dict[str, str] | None = None) -> Path:
    skill_dir = base / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    header = f"---\nname: {frontmatter_name}\ndescription: test\n---\n" if frontmatter_name else ""
    (skill_dir / "SKILL.md").write_text(header + body)
    for rel, text in (resources or {}).items():
        path = skill_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return skill_dir


DEPLOY_BODY = f"""# Deploy check

{BODY_SENTINEL} prose that must never be printed.

```bash
$ make deploy-check --target {BODY_SENTINEL}
./scripts/check.sh
```

See reference.md for details.
"""


class _Events:
    """Builds a time-ordered synthetic event stream."""

    def __init__(self, cwd: str | None = None):
        self.events: list[TraceEvent] = []
        self.t = T0
        if cwd is not None:
            self.add(EventType.SESSION_START, cwd=cwd)

    def add(self, event_type, parent_id="", **data) -> TraceEvent:
        self.t += 1
        event = TraceEvent(event_type=event_type, timestamp=self.t, parent_id=parent_id, data=data)
        self.events.append(event)
        return event

    def tool(self, name, arguments=None, *, key="arguments", result=None, error=False, **extra):
        event = self.add(EventType.TOOL_CALL, tool_name=name, **{key: arguments if arguments is not None else {}}, **extra)
        if error:
            self.add(EventType.ERROR, parent_id=event.event_id, error="failed")
        elif result is not None:
            self.add(EventType.TOOL_RESULT, parent_id=event.event_id, tool_name=name, **result)
        return event

    def bash(self, command, **kwargs):
        return self.tool("bash", {"command": command}, **kwargs)

    def prompt(self, text):
        return self.add(EventType.USER_PROMPT, prompt=text)


class SkillsTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.skills_root = self.repo / ".github" / "skills"
        self.deploy_dir = _write_skill(
            self.skills_root,
            "deploy-check",
            DEPLOY_BODY,
            resources={"reference.md": "ref", "scripts/check.sh": "#!/bin/sh\n"},
        )

    def analyze(self, events, **kwargs):
        kwargs.setdefault("user_dirs", ())
        return analyze_session(events, session_id="s1", **kwargs)

    def loaded(self, report, name):
        for entry in report["loaded"]:
            if entry["name"] == name:
                return entry
        self.fail(f"{name} not loaded: {[e['name'] for e in report['loaded']]}")


class TestDiscovery(SkillsTestBase):
    def test_frontmatter_name_fallback_and_source(self):
        _write_skill(self.repo / ".claude" / "skills", "dir-name", "plain body\n")
        _write_skill(self.repo / ".agents" / "skills", "folder", "body\n", frontmatter_name="pretty-name")

        catalog = discover_skills(self.repo, user_dirs=())

        self.assertIn("deploy-check", catalog.skills)
        self.assertIn("dir-name", catalog.skills)
        self.assertIn("pretty-name", catalog.skills)
        self.assertNotIn("folder", catalog.skills)
        self.assertEqual(catalog.skills["deploy-check"].source, "repo")
        self.assertEqual(catalog.skills["deploy-check"].source_dir, ".github/skills")
        self.assertEqual(catalog.skills["pretty-name"].source_dir, ".agents/skills")

    def test_root_skill_md_and_depth_limit(self):
        extra = self.tmp / "extra"
        extra.mkdir()
        (extra / "SKILL.md").write_text("---\nname: rooty\n---\nbody\n")
        _write_skill(self.skills_root / "group", "too-deep", "body\n")

        catalog = discover_skills(self.repo, [str(extra)], user_dirs=())

        self.assertIn("rooty", catalog.skills)
        self.assertEqual(catalog.skills["rooty"].source, "extra")
        self.assertNotIn("too-deep", catalog.skills)

    def test_missing_directories_are_reported_not_fatal(self):
        empty = self.tmp / "empty-repo"
        empty.mkdir()
        catalog = discover_skills(empty, [str(self.tmp / "nope")], user_dirs=(str(self.tmp / "no-user"),))

        self.assertEqual(catalog.skills, {})
        self.assertTrue(catalog.scanned)
        self.assertFalse(any(item.exists for item in catalog.scanned))

    def test_duplicate_name_keeps_repo_precedence(self):
        user = self.tmp / "user-skills"
        _write_skill(user, "deploy-check", "user copy\n")

        catalog = discover_skills(self.repo, user_dirs=(str(user),))

        self.assertEqual(catalog.skills["deploy-check"].source, "repo")
        self.assertEqual(len(catalog.also_in["deploy-check"]), 1)

    def test_definition_commands_and_resources(self):
        catalog = discover_skills(self.repo, user_dirs=())
        definition = catalog.skills["deploy-check"]

        self.assertIn("make deploy-check", definition.commands)
        self.assertIn("reference.md", definition.resources)
        self.assertIn(os.path.join("scripts", "check.sh"), definition.resources)

    def test_extract_skill_commands_fences(self):
        text = (
            "```bash\n$ FOO=1 sudo -E npm run build\ngh api repos/x/y \\\n  --jq .z\n```\n"
            "```python\nimport os\n```\n"
            "~~~sh\ngit --no-pager log -1\n~~~\n"
            "```text\n> pytest -q tests/\n```\n"
            "```\nunlabelled fences are ignored\n```\n"
        )
        signatures = extract_skill_commands(text)

        self.assertEqual(set(signatures), {"npm run", "gh api", "git log", "pytest -q"})

    def test_command_signatures_split_segments(self):
        signatures = command_signatures("cd /tmp && FOO=bar git status -s | grep x; echo done")
        self.assertIn("git status", signatures)
        self.assertIn("grep x", signatures)
        self.assertNotIn("echo done", signatures)
        self.assertNotIn("cd /tmp", signatures)

    def test_command_signatures_multiline_and_comments(self):
        for command in ("make a\n\nmake b", "make a;\nmake b", "make a &&\nmake b", "make a |\nmake b",
                        "(make a);make b", "make a # note\nmake b", "make a 2>&1 | make b"):
            with self.subTest(command=command):
                self.assertEqual(command_signatures(command), ["make a", "make b"])
        self.assertEqual(command_signatures("git log --format=%H#%s -1 && make b"), ["git log", "make b"])
        self.assertEqual(command_signatures("make 'a # b'\nmake c"), ["make a # b", "make c"])
        self.assertEqual(
            extract_skill_commands("```bash\nnpm ci  # install deps\n\nnpm test\n```\n"),
            ("npm ci", "npm test"),
        )

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores permissions")
    def test_unreadable_skill_dir_is_not_fatal(self):
        locked = _write_skill(self.skills_root, "locked", "```bash\nmake locked\n```\n")
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o755)

        catalog = discover_skills(self.repo, user_dirs=())

        self.assertIn("deploy-check", catalog.skills)
        self.assertNotIn("locked", catalog.skills)


class TestCodexHomeSkillRoot(SkillsTestBase):
    """Codex reads user skills from $CODEX_HOME/skills, else ~/.codex/skills."""

    def setUp(self):
        super().setUp()
        base = Path(os.path.realpath(self.tmp))
        self.home = base / "home"
        self.cwd = base / "cwd"
        self.codex_home = base / "codex-home"
        self.trace_dir = base / ".agent-traces"
        for path in (self.home, self.cwd, self.codex_home):
            path.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "AGENT_STRACE_TELEMETRY": "0"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CODEX_HOME", None)
        previous_cwd = os.getcwd()
        os.chdir(self.cwd)
        self.addCleanup(os.chdir, previous_cwd)
        _write_skill(self.home / ".codex" / "skills", "codex-default", "body\n")
        _write_skill(self.codex_home / "skills", "codex-custom", "body\n")

    def user_dirs(self, catalog):
        return [item.display for item in catalog.scanned if item.source == "user"]

    def test_unset_or_empty_uses_home_codex(self):
        for env in ({}, {"CODEX_HOME": ""}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                catalog = discover_skills(None)

                self.assertEqual(catalog.skills["codex-default"].source_dir, "~/.codex/skills")
                self.assertNotIn("codex-custom", catalog.skills)
                self.assertIn("~/.codex/skills", self.user_dirs(catalog))

    def test_absolute_codex_home_replaces_default(self):
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}):
            catalog = discover_skills(None)

        expected = str(self.codex_home / "skills")
        self.assertEqual(catalog.skills["codex-custom"].source_dir, expected)
        self.assertNotIn("codex-default", catalog.skills)
        self.assertIn(expected, self.user_dirs(catalog))
        self.assertNotIn("~/.codex/skills", self.user_dirs(catalog))

    def test_codex_home_under_home_is_shown_with_tilde(self):
        _write_skill(self.home / "alt-codex" / "skills", "codex-alt", "body\n")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / "alt-codex")}):
            catalog = discover_skills(None)

        self.assertEqual(catalog.skills["codex-alt"].source_dir, "~/alt-codex/skills")

    def test_tilde_in_codex_home_is_not_expanded(self):
        _write_skill(self.cwd / "~" / "x" / "skills", "literal-tilde", "body\n")
        _write_skill(self.home / "x" / "skills", "expanded-tilde", "body\n")
        with mock.patch.dict(os.environ, {"CODEX_HOME": "~/x"}):
            catalog = discover_skills(None)

        expected = str(self.cwd / "~" / "x" / "skills")
        self.assertEqual(catalog.skills["literal-tilde"].source_dir, expected)
        self.assertNotIn("expanded-tilde", catalog.skills)
        self.assertIn(expected, self.user_dirs(catalog))

    def test_missing_codex_home_is_reported_without_fallback(self):
        missing = self.cwd / "missing"
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(missing)}):
            catalog = discover_skills(None)

        scanned = {item.display: item.exists for item in catalog.scanned}
        self.assertIs(scanned[str(missing / "skills")], False)
        self.assertNotIn("codex-default", catalog.skills)

    def test_explicit_user_dirs_ignore_codex_home(self):
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}):
            empty = discover_skills(None, user_dirs=())
            literal = discover_skills(None, user_dirs=("~/.codex/skills",))

        self.assertEqual((empty.skills, empty.scanned), ({}, []))
        self.assertEqual(list(literal.skills), ["codex-default"])
        self.assertEqual(self.user_dirs(literal), ["~/.codex/skills"])

    def test_codex_home_is_read_at_call_time(self):
        self.assertIn("~/.codex/skills", USER_SKILL_DIRS)
        self.assertIn("codex-default", discover_skills(None).skills)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}):
            self.assertIn(str(self.codex_home / "skills"), USER_SKILL_DIRS)
            self.assertNotIn("~/.codex/skills", USER_SKILL_DIRS)
            self.assertIn("codex-custom", discover_skills(None).skills)
        self.assertIn("codex-default", discover_skills(None).skills)

    def test_matches_cli_codex_config_dir(self):
        for value in (None, "", str(self.codex_home), "~/x", "relative/codex"):
            env = {} if value is None else {"CODEX_HOME": value}
            with self.subTest(value=value), mock.patch.dict(os.environ, env):
                self.assertEqual(
                    os.path.expanduser(_codex_skill_root()),
                    str(Path.cwd() / _codex_config_dir() / "skills"),
                )

    def test_reports_show_resolved_codex_dir(self):
        store = TraceStore(self.trace_dir)
        meta = SessionMeta(agent_name="codex")
        meta.session_id = "codex001"
        meta.started_at = time.time()
        store.create_session(meta)
        ev = _Events(str(self.repo))
        ev.prompt("use $codex-custom here")
        for event in ev.events:
            store.append_event(meta.session_id, event)

        outputs = {}
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}):
            for fmt in ("json", "text"):
                args = build_parser().parse_args(
                    ["--trace-dir", str(self.trace_dir), "skills", meta.session_id, "--format", fmt]
                )
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    self.assertEqual(cmd_skills(args), 0)
                outputs[fmt] = out.getvalue()

        expected = str(self.codex_home / "skills")
        report = json.loads(outputs["json"])
        self.assertIn(expected, [item["dir"] for item in report["scanned_dirs"]])
        self.assertEqual(self.loaded(report, "codex-custom")["dir"], expected)
        self.assertIn(expected, outputs["text"])


class TestLoads(SkillsTestBase):
    def test_copilot_skill_tool_with_string_arguments(self):
        ev = _Events(str(self.repo))
        call = ev.tool("skill", "{'skill': 'deploy-check'}", result={"result": "Skill loaded"})

        report = self.analyze(ev.events)
        entry = self.loaded(report, "deploy-check")
        load = entry["loads"][0]

        self.assertEqual(event_arguments(call), {"skill": "deploy-check"})
        self.assertEqual(load["method"], "skill_tool")
        self.assertEqual(load["invoked_by"], "model")
        self.assertTrue(load["load_succeeded"])
        self.assertEqual(load["event_id"], call.event_id)
        self.assertTrue(entry["definition_found"])
        self.assertEqual(report["workspace_source"], "session_start")

    def test_claude_skill_tool_newer_and_older_shapes(self):
        for key in ("skill", "command"):
            with self.subTest(key=key):
                ev = _Events(str(self.repo))
                ev.tool("Skill", {key: "plugin:deploy-check"}, key="tool_input")
                load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]
                self.assertEqual(load["method"], "skill_tool")
                self.assertIsNone(load["load_succeeded"])

    def test_claude_transcript_command_name_tag_is_user_load(self):
        ev = _Events(str(self.repo))
        ev.prompt("<command-name>/deploy-check</command-name>\n<command-message>deploy-check</command-message>\n"
                  "<command-args>now</command-args>")
        ev.prompt("<command-message>model</command-message>\n<command-name>/model</command-name>")

        report = self.analyze(ev.events)
        entry = self.loaded(report, "deploy-check")

        self.assertEqual(len(report["loaded"]), 1)
        self.assertEqual([(load["method"], load["detail"]) for load in entry["loads"]],
                         [("user_prompt", "slash_command")])

    def test_claude_slash_prompt_is_user_load(self):
        ev = _Events(str(self.repo))
        ev.prompt("/deploy-check please")
        ev.prompt("/deploy-checker is not a skill")
        ev.prompt("/unknown-skill too")

        report = self.analyze(ev.events)
        entry = self.loaded(report, "deploy-check")

        self.assertEqual(len(report["loaded"]), 1)
        self.assertEqual(len(entry["loads"]), 1)
        self.assertEqual(entry["loads"][0]["method"], "user_prompt")
        self.assertEqual(entry["loads"][0]["invoked_by"], "user")
        self.assertEqual(entry["loads"][0]["detail"], "slash_command")
        self.assertIsNone(entry["loads"][0]["load_succeeded"])

    def test_codex_dollar_mention(self):
        ev = _Events(str(self.repo))
        ev.prompt("use $deploy-check for this, cost is $5")

        load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]
        self.assertEqual(load["detail"], "dollar_mention")
        self.assertEqual(load["invoked_by"], "user")

    def test_gemini_activate_skill(self):
        ev = _Events(str(self.repo))
        ev.tool("activate_skill", {"name": "deploy-check"}, result={"success": True})

        load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]
        self.assertEqual(load["method"], "skill_tool")
        self.assertEqual(load["detail"], "activate_skill")
        self.assertTrue(load["load_succeeded"])

    def test_file_read_loads(self):
        skill_md = str(self.deploy_dir / "SKILL.md")
        cases = [
            ("read_tool", lambda ev: ev.tool("Read", {"file_path": skill_md})),
            ("read_tool", lambda ev: ev.tool("view", {"path": ".github/skills/deploy-check/SKILL.md"})),
            ("read_tool", lambda ev: ev.add(EventType.FILE_READ, path=skill_md)),
            ("shell_read", lambda ev: ev.bash("cd .github/skills && cat deploy-check/SKILL.md")),
        ]
        for detail, emit in cases:
            with self.subTest(detail=detail):
                ev = _Events(str(self.repo))
                emit(ev)
                load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]
                self.assertEqual(load["method"], "file_read")
                self.assertEqual(load["detail"], detail)

    def test_editing_skill_md_is_not_a_load(self):
        ev = _Events(str(self.repo))
        ev.tool("edit", {"path": str(self.deploy_dir / "SKILL.md")})
        ev.bash("sed -i 's/a/b/' .github/skills/deploy-check/SKILL.md")

        self.assertEqual(self.analyze(ev.events)["loaded"], [])

    def test_unresolved_skill_md_paths_are_not_loads(self):
        ev = _Events(str(self.repo))
        ev.bash('for d in .github/skills/*; do cat $d/SKILL.md; done')
        ev.bash("cat */SKILL.md")

        self.assertEqual(self.analyze(ev.events)["loaded"], [])

    def test_bare_skill_md_read_names_the_working_directory(self):
        ev = _Events(str(self.deploy_dir))
        ev.bash("cat SKILL.md")

        self.loaded(self.analyze(ev.events), "deploy-check")

    def test_recorded_list_counts_only_listed_skill_md_reads(self):
        other = _write_skill(self.tmp / "authoring" / "skills", "writing-style", "body\n")
        ev = _Events()
        ev.add(EventType.SESSION_START, cwd=str(self.repo), availability="recorded",
               available_skills=[{"name": "deploy-check", "listed": True},
                                 {"name": "unfound", "listed": True}])
        ev.tool("view", {"path": str(other / "SKILL.md")})
        ev.tool("view", {"path": ".github/skills/deploy-check/SKILL.md"})
        ev.tool("view", {"path": str(self.tmp / "elsewhere" / "unfound" / "SKILL.md")})

        report = self.analyze(ev.events)

        self.assertEqual(sorted(entry["name"] for entry in report["loaded"]), ["deploy-check", "unfound"])

    def test_multiline_shell_reads_are_loads(self):
        for command in ("git status\n\ncat .github/skills/deploy-check/SKILL.md",
                        "git status &&\ncat .github/skills/deploy-check/SKILL.md",
                        "ls .github/skills  # list\ncat .github/skills/deploy-check/SKILL.md"):
            with self.subTest(command=command):
                ev = _Events(str(self.repo))
                ev.bash(command)
                self.loaded(self.analyze(ev.events), "deploy-check")

    def test_similar_filenames_are_not_loads(self):
        ev = _Events(str(self.repo))
        ev.tool("view", {"path": "docs/WRITING_A_SKILL.md"})
        ev.bash("cat guides/NEW_SKILL.md")

        self.assertEqual(self.analyze(ev.events)["loaded"], [])

    def test_unknown_skill_is_still_a_load(self):
        ev = _Events(str(self.repo))
        ev.tool("skill", {"skill": "app-bundled"}, result={"result": "ok"})

        entry = self.loaded(self.analyze(ev.events), "app-bundled")
        self.assertFalse(entry["definition_found"])
        self.assertEqual(entry["follow"]["status"], "not_measurable")
        self.assertEqual(entry["follow"]["reason"], "definition_not_found")

    def test_failed_load_from_linked_error(self):
        ev = _Events(str(self.repo))
        ev.tool("skill", {"skill": "deploy-check"}, error=True)

        load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]
        self.assertFalse(load["load_succeeded"])

    def test_loaded_before_first_edit_and_timing(self):
        ev = _Events(str(self.repo))
        ev.tool("skill", {"skill": "deploy-check"})
        ev.tool("edit", {"path": "src/app.py"})
        ev.prompt("/deploy-check again")

        loads = self.loaded(self.analyze(ev.events), "deploy-check")["loads"]
        self.assertTrue(loads[0]["loaded_before_first_edit"])
        self.assertFalse(loads[1]["loaded_before_first_edit"])
        self.assertAlmostEqual(loads[0]["seconds_since_start"], 1.0)

        ev = _Events(str(self.repo))
        ev.tool("skill", {"skill": "deploy-check"})
        load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]
        self.assertIsNone(load["loaded_before_first_edit"])

    def test_a_text_editor_view_is_not_the_first_edit(self):
        for name in ("str_replace_editor", "Str_Replace_Based_Edit_Tool"):
            with self.subTest(name=name):
                ev = _Events(str(self.repo))
                ev.tool(name, {"command": "view", "path": "src/app.py"})
                ev.tool("skill", {"skill": "deploy-check"})
                load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]
                self.assertIsNone(load["loaded_before_first_edit"])

                ev.tool(name, {"command": "str_replace", "path": "src/app.py",
                               "old_str": "a", "new_str": "b"})
                load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]
                self.assertTrue(load["loaded_before_first_edit"])

        # A call that names its tool under "tool" instead of "tool_name".
        ev = _Events(str(self.repo))
        ev.add(EventType.TOOL_CALL, tool="str_replace_editor",
               arguments={"command": "view", "path": "src/app.py"})
        ev.tool("skill", {"skill": "deploy-check"})
        load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]
        self.assertIsNone(load["loaded_before_first_edit"])

    def test_a_text_editor_call_with_another_command_is_still_an_edit(self):
        # Only a view changes: an unknown or missing command keeps the old rule.
        for arguments in ({"command": "rename", "path": "src/app.py"}, {"path": "src/app.py"}):
            with self.subTest(arguments=arguments):
                ev = _Events(str(self.repo))
                ev.tool("str_replace_based_edit_tool", arguments)
                ev.tool("skill", {"skill": "deploy-check"})
                load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]
                self.assertIs(load["loaded_before_first_edit"], False)

    def test_resume_resets_load_timing(self):
        ev = _Events(str(self.repo))
        ev.t += 100
        ev.add(EventType.SESSION_START, source="resume", cwd=str(self.repo))
        ev.tool("skill", {"skill": "deploy-check"})

        load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]

        self.assertAlmostEqual(load["seconds_since_start"], 1.0)

    def test_compact_does_not_reset_load_timing(self):
        ev = _Events(str(self.repo))
        ev.t += 100
        ev.add(EventType.SESSION_START, source="compact", cwd=str(self.repo))
        ev.tool("skill", {"skill": "deploy-check"})

        load = self.loaded(self.analyze(ev.events), "deploy-check")["loads"][0]

        self.assertAlmostEqual(load["seconds_since_start"], 102.0)

    def test_load_timing_uses_latest_resume_before_load(self):
        ev = _Events(str(self.repo))
        ev.t += 49
        ev.tool("skill", {"skill": "deploy-check"})
        ev.t += 48
        ev.add(EventType.SESSION_START, source="resume", cwd=str(self.repo))
        ev.t += 99
        ev.add(EventType.SESSION_START, source="resume", cwd=str(self.repo))
        ev.tool("skill", {"skill": "deploy-check"})

        loads = self.loaded(self.analyze(ev.events), "deploy-check")["loads"]

        self.assertEqual([load["seconds_since_start"] for load in loads], [50.0, 1.0])

    def test_workspace_fallback_without_session_start(self):
        ev = _Events()
        ev.tool("skill", {"skill": "deploy-check"})

        report = self.analyze(ev.events, workspace=str(self.repo))
        self.assertEqual(report["workspace_source"], "--workspace")
        self.assertTrue(self.loaded(report, "deploy-check")["definition_found"])


class TestFollowSignals(SkillsTestBase):
    def _follow(self, *emitters, before=()):
        ev = _Events(str(self.repo))
        for emit in before:
            emit(ev)
        ev.tool("skill", {"skill": "deploy-check"})
        for emit in emitters:
            emit(ev)
        return self.loaded(self.analyze(ev.events), "deploy-check")["follow"]

    def test_resource_read(self):
        follow = self._follow(lambda ev: ev.tool("view", {"path": str(self.deploy_dir / "reference.md")}))

        self.assertEqual(follow["status"], "signals_observed")
        self.assertEqual(follow["signals"]["resource_read"], {"count": 1, "paths": ["reference.md"]})

    def test_script_run(self):
        follow = self._follow(
            lambda ev: ev.bash("bash .github/skills/deploy-check/scripts/check.sh --fast"),
            lambda ev: ev.bash(f"cd {self.deploy_dir} && ./scripts/check.sh"),
        )

        self.assertEqual(follow["signals"]["script_run"]["count"], 2)
        self.assertEqual(follow["signals"]["script_run"]["paths"], [os.path.join("scripts", "check.sh")])

    def test_command_match_reports_only_signatures(self):
        follow = self._follow(lambda ev: ev.bash("CI=1 make deploy-check --target prod"))

        match = follow["signals"]["command_match"]
        self.assertEqual(match["count"], 1)
        self.assertEqual(match["signatures"], ["make deploy-check"])
        self.assertEqual(match["by_signature"], {"make deploy-check": 1})
        self.assertTrue(follow["first_signal_before_next_prompt"])
        self.assertEqual(follow["seconds_to_first_signal"], 1.0)

    def test_signal_after_later_prompt_is_labelled(self):
        follow = self._follow(lambda ev: ev.prompt("next task"), lambda ev: ev.bash("make deploy-check"))
        self.assertFalse(follow["first_signal_before_next_prompt"])

    def test_no_signal_and_pre_load_activity_ignored(self):
        follow = self._follow(
            lambda ev: ev.bash("ls -la"),
            before=(lambda ev: ev.bash("make deploy-check"),),
        )

        self.assertEqual(follow["status"], "no_signal")
        self.assertIsNone(follow["seconds_to_first_signal"])
        self.assertNotIn("violated", json.dumps(follow))
        self.assertNotIn("ignored", json.dumps(follow))

    def test_not_measurable_without_commands_or_resources(self):
        _write_skill(self.skills_root, "prose-only", "Be careful and kind.\n```python\nprint(1)\n```\n")
        ev = _Events(str(self.repo))
        ev.tool("skill", {"skill": "prose-only"})
        ev.bash("make deploy-check")

        follow = self.loaded(self.analyze(ev.events), "prose-only")["follow"]
        self.assertEqual(follow["status"], "not_measurable")
        self.assertEqual(follow["reason"], "definition_has_no_commands_or_resources")

    def test_cd_then_bare_resource_names(self):
        follow = self._follow(
            lambda ev: ev.bash("cd .github/skills/deploy-check && cat reference.md"),
            lambda ev: ev.bash("cd .github/skills/deploy-check/scripts && bash check.sh"),
        )

        self.assertEqual(follow["signals"]["resource_read"]["paths"], ["reference.md"])
        self.assertEqual(follow["signals"]["script_run"]["paths"], [os.path.join("scripts", "check.sh")])

    def test_bare_tokens_must_name_known_resources(self):
        follow = self._follow(
            lambda ev: ev.bash("cd .github/skills/deploy-check && grep -rn reference ."),
            lambda ev: ev.bash("cat reference.md"),
        )

        self.assertEqual(follow["status"], "no_signal")


class TestRobustness(SkillsTestBase):
    def test_build_session_report_counts_malformed_events(self):
        store = TraceStore(self.tmp / ".agent-traces")
        meta = SessionMeta(session_id="malformed-report", agent_name="claude-code", started_at=T0)
        store.create_session(meta)
        store.append_event(
            meta.session_id,
            TraceEvent(
                event_type=EventType.SESSION_START,
                timestamp=str(T0),
                data={"cwd": str(self.repo)},
            ),
        )
        store.append_event(
            meta.session_id,
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp="not a time", data={}),
        )

        report = build_session_report(store, meta.session_id, user_dirs=())

        self.assertEqual(report["events_skipped_malformed"], 1)
        self.assertEqual(report["workspace_source"], "session_start")

    def test_malformed_event_fields_do_not_crash(self):
        events = [
            TraceEvent(event_type=EventType.SESSION_START, timestamp="1700000000", data={"cwd": str(self.repo)}),
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp=T0 + 1, data="not a dict"),
            TraceEvent(event_type=EventType.USER_PROMPT, timestamp=T0 + 2, data=None),
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp=T0 + 3, data=[]),
            TraceEvent(event_type=EventType.TOOL_RESULT, timestamp=T0 + 4, parent_id=["x"], event_id={"a": 1}, data={}),
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp="not a time", data={}),
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp=T0 + 5,
                       data={"tool_name": "skill", "arguments": {"skill": "deploy-check"}}),
        ]

        report = self.analyze(events)

        self.assertEqual(report["events_skipped_malformed"], 1)
        self.assertEqual(report["workspace_source"], "session_start")
        self.loaded(report, "deploy-check")

    def test_deeply_nested_and_nul_arguments_do_not_crash(self):
        ev = _Events(str(self.repo))
        ev.tool("bash", '{"command":' + "[" * 50000)
        ev.tool("view", {"path": "x\x00/SKILL.md"})
        ev.bash("cat ~x\x00y/SKILL.md; cd /tmp\x00; cat a/b")
        ev.tool("skill", {"skill": "deploy-check"})
        ev.tool("view", {"path": "y\x00/reference.md"})

        report = self.analyze(ev.events)

        self.assertEqual([entry["name"] for entry in report["loaded"]], ["deploy-check"])


class TestOutcome(SkillsTestBase):
    def test_tests_after_load_use_linked_results(self):
        ev = _Events(str(self.repo))
        ev.bash("pytest -q", result={"exit_code": 0})
        ev.tool("skill", {"skill": "deploy-check"})
        ev.bash("npm test", result={"exit_code": 0})
        last = ev.bash("python -m pytest tests/", result={"exit_code": 1, "success": False})
        ev.add(EventType.ERROR, error="unrelated")
        ev.add(EventType.SESSION_END)

        report = self.analyze(ev.events)
        outcome = self.loaded(report, "deploy-check")["outcome_after_load"]

        self.assertEqual(outcome["tests_run"], 2)
        self.assertEqual(outcome["last_test"]["event_id"], last.event_id)
        self.assertEqual(outcome["last_test"]["linked_result"], "tool_result")
        self.assertEqual(outcome["last_test"]["exit_code"], 1)
        self.assertIs(outcome["last_test"]["success"], False)
        # The failed pytest result and the error event.
        self.assertEqual(outcome["errors"], 2)
        self.assertTrue(outcome["session_end_recorded"])
        self.assertTrue(report["session_facts"]["tests_run"])

    def test_test_linked_to_error_and_no_session_end(self):
        ev = _Events(str(self.repo))
        ev.tool("skill", {"skill": "deploy-check"})
        ev.bash("go test ./...", error=True)

        outcome = self.loaded(self.analyze(ev.events), "deploy-check")["outcome_after_load"]
        self.assertEqual(outcome["last_test"]["linked_result"], "error")
        self.assertIsNone(outcome["last_test"]["exit_code"])
        self.assertEqual(outcome["errors"], 1)
        self.assertFalse(outcome["session_end_recorded"])

    def test_last_test_reports_runner_summary_when_exit_code_is_masked(self):
        ev = _Events(str(self.repo))
        ev.tool("skill", {"skill": "deploy-check"})
        ev.bash("pytest -q", result={"exit_code": 0})
        ev.bash("python3 -m unittest 2>&1 | tail -5",
                result={"result": "..\n" + "-" * 70 + "\nRan 2 tests in 0.000s\n\nOK\n"})
        ev.add(EventType.SESSION_END)

        report = self.analyze(ev.events)
        last_test = self.loaded(report, "deploy-check")["outcome_after_load"]["last_test"]
        self.assertEqual(last_test["runner_summary"], {"unittest": "passed"})
        self.assertIsNone(last_test["exit_code"])
        out = io.StringIO()
        format_session_text(report, out)
        self.assertIn("(last: unittest summary passed)", out.getvalue())
        self.assertNotIn("Ran 2 tests", out.getvalue())

    def test_is_test_command_is_public(self):
        self.assertTrue(is_test_command("python -m pytest -q"))
        self.assertTrue(is_test_command("npm test"))
        self.assertFalse(is_test_command("git status"))


class TestAggregate(SkillsTestBase):
    def setUp(self):
        super().setUp()
        _write_skill(self.skills_root, "never-used", "```sh\nmake never\n```\n")

    def _reports(self, loaded_sessions, total):
        reports = []
        for index in range(total):
            ev = _Events(str(self.repo))
            if index < loaded_sessions:
                ev.tool("skill", {"skill": "deploy-check"})
                ev.bash("make deploy-check")
                ev.bash("pytest", result={"exit_code": 0})
            ev.add(EventType.SESSION_END)
            reports.append(analyze_session(ev.events, session_id=f"s{index}", user_dirs=()))
        return reports

    def _skill(self, report, name):
        return next(skill for skill in report["skills"] if skill["name"] == name)

    def test_never_loaded_and_counts(self):
        report = aggregate_reports(self._reports(2, 5), min_sessions=5)
        deploy = self._skill(report, "deploy-check")

        self.assertEqual(report["never_loaded"], [{"name": "never-used", "sessions_available": 5, "hints": []}])
        self.assertEqual(report["user_only_not_invoked"], [])
        self.assertEqual(deploy["sessions_available"], 5)
        self.assertEqual(deploy["sessions_loaded"], 2)
        self.assertEqual(deploy["load_rate"], {"count": 2, "n": 5})
        self.assertEqual(deploy["invocations"], {"user": 0, "model": 2})
        self.assertEqual(deploy["follow_signals"], {"count": 2, "n": 2})
        self.assertEqual(deploy["follow_signal_kinds"]["command_match"], {"count": 2, "n": 2})
        self.assertEqual(deploy["tests_after_load"], {"count": 2, "n": 2})
        self.assertEqual(deploy["median_seconds_to_load"], 1.0)
        self.assertNotIn("score", json.dumps(report))
        self.assertNotIn("grade", json.dumps(report))

    def test_counts_malformed_events_across_sessions(self):
        reports = []
        for index, malformed in enumerate((1, 2)):
            events = _Events(str(self.repo)).events
            events.extend(
                TraceEvent(event_type=EventType.TOOL_CALL, timestamp="not a time", data={})
                for _ in range(malformed)
            )
            reports.append(analyze_session(events, session_id=f"s{index}", user_dirs=()))

        report = aggregate_reports(reports, min_sessions=1)
        out = io.StringIO()
        format_aggregate_text(report, out)

        self.assertEqual(report["events_skipped_malformed"], 3)
        self.assertIn("Skipped 3 malformed event(s).", out.getvalue())

    def test_never_loaded_respects_min_sessions(self):
        report = aggregate_reports(self._reports(0, 3), min_sessions=5)
        self.assertEqual(report["never_loaded"], [])

    def test_never_loaded_carries_caveats(self):
        report = aggregate_reports(self._reports(2, 5), min_sessions=5)
        caveats = report["caveats"]["never_loaded"]

        self.assertEqual(len(caveats), 4)
        self.assertIn("not relevance", caveats[0])
        self.assertIn("over-counted", caveats[1])
        self.assertIn("disable-model-invocation", caveats[2])
        self.assertIn("hint", caveats[3])
        out = io.StringIO()
        format_aggregate_text(report, out)
        section = out.getvalue().split("Never loaded", 1)[1].splitlines()
        self.assertTrue(section[1].strip().startswith("Caveat:"))
        self.assertIn("trigger eval", section[1])
        self.assertIn("never-used", section[2])

        empty = aggregate_reports(self._reports(0, 3), min_sessions=5)
        self.assertEqual(empty["caveats"]["never_loaded"], caveats)
        out = io.StringIO()
        format_aggregate_text(empty, out)
        self.assertNotIn("Caveat:", out.getvalue())

    def test_comparison_suppressed_below_min_n(self):
        report = aggregate_reports(self._reports(2, 8), min_sessions=3)
        comparison = self._skill(report, "deploy-check")["comparison"]

        self.assertTrue(comparison["suppressed"])
        self.assertNotIn("tests_run", comparison)
        out = io.StringIO()
        format_aggregate_text(report, out)
        self.assertIn("suppressed", out.getvalue())

    def test_comparison_present_at_min_n_and_labelled(self):
        report = aggregate_reports(self._reports(3, 6), min_sessions=3)
        comparison = self._skill(report, "deploy-check")["comparison"]

        self.assertFalse(comparison["suppressed"])
        self.assertIn("correlational", comparison["label"])
        self.assertEqual(comparison["tests_run"], {
            "loaded": {"count": 3, "n": 3},
            "available_not_loaded": {"count": 0, "n": 3},
        })


def _write_raw_skill(base: Path, name: str, text: str) -> Path:
    skill_dir = base / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(text)
    return skill_dir


def _skill_text(name: str, *, description: str = "test", extra: str = "", body: str = "") -> str:
    return f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}"


class TestInvocationFrontmatter(SkillsTestBase):
    def _definition(self, text, name="interview-me"):
        _write_raw_skill(self.skills_root, name, text)
        return discover_skills(self.repo, user_dirs=()).skills[name]

    def test_disable_model_invocation_values(self):
        cases = {
            "true": False, "TRUE": False, "True": False, '"true"': False, "'TrUe'": False,
            "true   # user only": False, "false": True, "FALSE": True, "'false'": True,
            "yes": True, "on": True, "1": True, "": True, "truthy": True, '"true': True,
        }
        for value, model_invocable in cases.items():
            with self.subTest(value=value):
                definition = self._definition(_skill_text("interview-me", extra=f"disable-model-invocation: {value}\n"))
                self.assertIs(definition.model_invocable, model_invocable)
                self.assertTrue(definition.user_invocable)

    def test_user_invocable_values(self):
        for value, user_invocable in {"false": False, "'False'": False, "true": True, "no": True, "0": True}.items():
            with self.subTest(value=value):
                definition = self._definition(_skill_text("helper", extra=f"user-invocable: {value}\n"), "helper")
                self.assertIs(definition.user_invocable, user_invocable)
                self.assertTrue(definition.model_invocable)

    def test_only_first_top_level_frontmatter_key_counts(self):
        nested = _skill_text("a", extra="metadata:\n  disable-model-invocation: true\n")
        first_wins = _skill_text("b", extra="disable-model-invocation: false\ndisable-model-invocation: true\n")
        in_body = _skill_text("c", body="disable-model-invocation: true\nuser-invocable: false\n")
        no_frontmatter = "disable-model-invocation: true\n---\n"
        for name, text in {"a": nested, "b": first_wins, "c": in_body, "d": no_frontmatter}.items():
            with self.subTest(name=name):
                definition = self._definition(text, name)
                self.assertTrue(definition.model_invocable)
                self.assertTrue(definition.user_invocable)

    def _catalog_with(self, folder, text):
        skill_dir = self.skills_root / folder
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_bytes(text.encode("utf-8"))
        return discover_skills(self.repo, user_dirs=()).skills

    def test_line_break_in_frontmatter_stays_in_its_line(self):
        # str.splitlines() ended the line at each of these, so the report
        # listed the skill as user-only and named it other.
        for code in (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029):
            with self.subTest(character=f"U+{code:04X}"):
                folder = f"folder-{code:x}"
                skills = self._catalog_with(folder, (
                    f"---\ndescription: Ask questions{chr(code)}disable-model-invocation: true\n"
                    f"tagline: short{chr(code)}name: other\nname: {folder}-skill\n---\nBody\n"
                ))
                self.assertNotIn("other", set(skills))
                definition = skills[f"{folder}-skill"]
                self.assertTrue(definition.model_invocable)
                self.assertEqual(definition.description, "Ask questions disable-model-invocation: true")

    def test_byte_order_mark_before_the_frontmatter(self):
        # The mark kept the first line from reading as ---, so the name, the
        # description and disable-model-invocation were all skipped.
        for end in ("\n", "\r\n"):
            with self.subTest(end=repr(end)):
                folder = f"folder-{len(end)}"
                skills = self._catalog_with(folder, chr(0xFEFF) + end.join((
                    "---", f"name: {folder}-skill", "description: Ask questions",
                    "disable-model-invocation: true", "---", "Body", "",
                )))
                self.assertNotIn(folder, set(skills))
                definition = skills[f"{folder}-skill"]
                self.assertFalse(definition.model_invocable)
                self.assertEqual(definition.description, "Ask questions")

    def test_defaults_and_summary_fields(self):
        catalog = discover_skills(self.repo, user_dirs=())
        summary = catalog.skills["deploy-check"].summary()

        self.assertIs(summary["model_invocable"], True)
        self.assertIs(summary["user_invocable"], True)
        self.assertNotIn("description", summary)
        self.assertNotIn("forward_lines", summary)


class TestHints(SkillsTestBase):
    def _hints(self, skills):
        for name, text in skills.items():
            _write_raw_skill(self.skills_root, name, text)
        return discover_skills(self.repo, user_dirs=()).hints()

    def test_description_alias_forms(self):
        descriptions = [
            "Shorthand for finder. Find files by pattern.",
            "shorthand for finder",
            "An alias of `finder`.",
            "Alias for /finder: find files.",
            "Same as finder.",
            "The same as $finder",
            "This skill is a shortcut to the finder skill.",
            "It is an abbreviation of 'finder'.",
            '"Shorthand for finder."',
            ">-\n  Shorthand for\n  finder. Find files.",
        ]
        for description in descriptions:
            with self.subTest(description=description):
                shutil.rmtree(self.skills_root)
                hints = self._hints({
                    "finder": _skill_text("finder", description="Find files by pattern."),
                    "f": _skill_text("f", description=description),
                })
                self.assertEqual(hints, {"f": (("description_alias", "finder"),)})

    def test_description_alias_false_positives(self):
        descriptions = [
            "Shorthand for finders.",
            "Shorthand for finder.py and friends.",
            "Shorthand for finder-v2.",
            "Shorthand for Finder.",
            "Shorthand for searching with finder.",
            "Find files fast; shorthand for finder.",
            "Use finder for large repos.",
            "A shorthand way to search files.",
        ]
        for description in descriptions:
            with self.subTest(description=description):
                shutil.rmtree(self.skills_root)
                hints = self._hints({
                    "finder": _skill_text("finder", description="Find files by pattern."),
                    "f": _skill_text("f", description=description),
                })
                self.assertEqual(hints, {})

    def test_description_alias_prefers_exact_longest_name_and_ignores_self(self):
        hints = self._hints({
            "find": _skill_text("find", description="Shorthand for find."),
            "finder": _skill_text("finder", description="Find files."),
            "f": _skill_text("f", description="Shorthand for finder. Find files."),
            "g": _skill_text("g", description="Same as find, but quieter."),
        })
        self.assertEqual(hints, {
            "f": (("description_alias", "finder"),),
            "g": (("description_alias", "find"),),
        })

    def test_forwarder_forms(self):
        bodies = [
            "# interview-me\n\nInvoke the `interview` skill with the user's arguments.\n",
            "Run /interview.\n",
            "Use the interview skill.\n",
            "Call Skill(interview) now.\n",
            "Use `$interview`.\n<!-- forwards to the other skill -->\n",
            "Load \"interview\".\n\n---\n\nPass the arguments to 'interview' unchanged.\n",
            "Use the `interview` skill " + "and keep going " * 12 + "\n",  # exactly 40 words
        ]
        for body in bodies:
            with self.subTest(body=body):
                shutil.rmtree(self.skills_root)
                hints = self._hints({
                    "interview": _skill_text("interview", body="Ask one question at a time.\n"),
                    "interview-me": _skill_text("interview-me", extra="disable-model-invocation: true\n", body=body),
                })
                self.assertEqual(hints, {"interview-me": (("forwarder", "interview"),)})

    def test_forwarder_false_positives(self):
        long_body = "Use the `interview` skill for the opening questions.\n" + "".join(
            f"Step {n}: check the draft against the plan and note gaps.\n" for n in range(8)
        )
        bodies = {
            "long body mentions another skill": long_body,
            "line without the target": "Use the `interview` skill.\nThen summarize the answers.\n",
            "code fence": "Use the `interview` skill.\n```sh\nmake interview\n```\n",
            "bare word": "Run an interview with the user.\n",
            "bare word at start": "interview the user about the plan.\n",
            "path not a reference": "See docs/interview/notes.md.\n",
            "file name not a reference": "Read `interview.md` first.\n",
            "name inside another name": "Use the `interview-prep` skill.\n",
            "two skills": "Use `interview` or `finder`.\n",
            "too many words": "Use the `interview` skill " + "and keep going " * 13 + "\n",
            "empty body": "",
        }
        for label, body in bodies.items():
            with self.subTest(label=label):
                shutil.rmtree(self.skills_root)
                hints = self._hints({
                    "interview": _skill_text("interview"),
                    "finder": _skill_text("finder"),
                    "helper": _skill_text("helper", body=body),
                })
                self.assertEqual(hints, {})

    def test_name_that_is_a_substring_of_another_name(self):
        hints = self._hints({
            "f": _skill_text("f", body="Use the `finder` skill.\n"),
            "find": _skill_text("find", body="Use the finder skill.\n"),
            "finder": _skill_text("finder", body="Run /find-all for big repos.\n"),
            "find-all": _skill_text("find-all"),
        })
        self.assertEqual(hints, {
            "f": (("forwarder", "finder"),),
            "find": (("forwarder", "finder"),),
            "finder": (("forwarder", "find-all"),),
        })

    def test_session_report_fields_and_text(self):
        _write_raw_skill(self.skills_root, "interview", _skill_text("interview", body="Ask questions.\n"))
        _write_raw_skill(self.skills_root, "interview-me", _skill_text(
            "interview-me", description=f"Shorthand for interview. {BODY_SENTINEL}",
            extra="disable-model-invocation: true\n", body=f"Use the `interview` skill. {BODY_SENTINEL}\n",
        ))
        _write_raw_skill(self.skills_root, "auto-only", _skill_text("auto-only", extra="user-invocable: false\n"))
        ev = _Events(str(self.repo))
        ev.tool("skill", {"skill": "interview"})
        ev.tool("skill", {"skill": "ghost"})
        report = self.analyze(ev.events)
        available = {entry["name"]: entry for entry in report["available"]}

        self.assertEqual((available["interview-me"]["model_invocable"], available["interview-me"]["user_invocable"]),
                         (False, True))
        self.assertEqual(available["interview-me"]["hints"], [
            {"kind": "description_alias", "target": "interview", "target_loaded": True},
            {"kind": "forwarder", "target": "interview", "target_loaded": True},
        ])
        self.assertEqual(available["auto-only"]["user_invocable"], False)
        self.assertEqual(available["deploy-check"]["hints"], [])
        self.assertEqual(self.loaded(report, "interview")["model_invocable"], True)
        self.assertIsNone(self.loaded(report, "ghost")["model_invocable"])
        self.assertIsNone(self.loaded(report, "ghost")["user_invocable"])
        self.assertIn("interview-me", report["available_not_loaded"])

        out = io.StringIO()
        format_session_text(report, out)
        text = out.getvalue()
        self.assertIn("user-only (disable-model-invocation: true)", text)
        self.assertIn("model-only (user-invocable: false)", text)
        self.assertIn("hint (forwarder): body only points to interview; interview was loaded in this session", text)
        self.assertNotIn(BODY_SENTINEL, text + json.dumps(report))
        self.assertNotRegex(text + json.dumps(report), r"\bscore\b")


class TestUserOnlyAggregate(SkillsTestBase):
    def setUp(self):
        super().setUp()
        _write_raw_skill(self.skills_root, "interview", _skill_text("interview", body="Ask questions.\n"))
        _write_raw_skill(self.skills_root, "interview-me", _skill_text(
            "interview-me", extra="disable-model-invocation: true\n", body="Invoke the `interview` skill.\n",
        ))
        _write_raw_skill(self.skills_root, "locked", _skill_text(
            "locked", extra="disable-model-invocation: true\nuser-invocable: false\n",
        ))
        _write_raw_skill(self.skills_root, "finder", _skill_text("finder", description="Find files."))
        _write_raw_skill(self.skills_root, "f", _skill_text("f", description="Shorthand for finder. Find files."))

    def _reports(self, total=5, *, interview_sessions=2, user_invoked=0):
        reports = []
        for index in range(total):
            ev = _Events(str(self.repo))
            if index < interview_sessions:
                ev.tool("skill", {"skill": "interview"})
            if index < user_invoked:
                ev.prompt("/interview-me about the release plan")
            reports.append(analyze_session(ev.events, session_id=f"s{index}", user_dirs=()))
        return reports

    def _skill(self, report, name):
        return next(skill for skill in report["skills"] if skill["name"] == name)

    def test_user_only_skills_move_out_of_never_loaded(self):
        report = aggregate_reports(self._reports(), min_sessions=5)
        eligible = sorted(s["name"] for s in report["skills"] if s["sessions_available"] >= 5 and not s["sessions_loaded"])

        self.assertEqual([item["name"] for item in report["never_loaded"]], ["deploy-check", "f", "finder"])
        self.assertEqual(report["user_only_not_invoked"], [
            {"name": "interview-me", "sessions_available": 5, "user_invocable": True,
             "hints": [{"kind": "forwarder", "target": "interview", "target_loaded": True}]},
            {"name": "locked", "sessions_available": 5, "user_invocable": False, "hints": []},
        ])
        self.assertEqual(
            sorted(item["name"] for item in report["never_loaded"] + report["user_only_not_invoked"]), eligible,
        )
        f_entry = next(item for item in report["never_loaded"] if item["name"] == "f")
        self.assertEqual(f_entry["hints"], [{"kind": "description_alias", "target": "finder", "target_loaded": False}])
        interview_me = self._skill(report, "interview-me")
        self.assertEqual((interview_me["model_invocable"], interview_me["user_invocable"]), (False, True))
        self.assertEqual((interview_me["sessions_available"], interview_me["sessions_loaded"]), (5, 0))
        self.assertEqual(interview_me["load_rate"], {"count": 0, "n": 5})
        self.assertEqual(self._skill(report, "interview")["sessions_loaded"], 2)

    def test_user_invoked_user_only_skill_is_in_neither_group(self):
        report = aggregate_reports(self._reports(user_invoked=1), min_sessions=5)
        interview_me = self._skill(report, "interview-me")

        self.assertEqual(interview_me["sessions_loaded"], 1)
        self.assertEqual(interview_me["invocations"], {"user": 1, "model": 0})
        self.assertNotIn("interview-me", [item["name"] for item in report["user_only_not_invoked"]])
        self.assertNotIn("interview-me", [item["name"] for item in report["never_loaded"]])

    def test_invocation_combines_across_sessions(self):
        other = self.tmp / "other"
        _write_raw_skill(other / ".github" / "skills", "interview-me", _skill_text("interview-me"))
        mixed = self._reports(3) + [
            analyze_session(_Events(str(other)).events, session_id=f"o{index}", user_dirs=()) for index in range(2)
        ]
        ghost = _Events(str(self.repo))
        ghost.tool("skill", {"skill": "ghost"})
        report = aggregate_reports(mixed + [analyze_session(ghost.events, session_id="g", user_dirs=())],
                                   min_sessions=5)

        self.assertIs(self._skill(report, "interview-me")["model_invocable"], True)
        self.assertIn("interview-me", [item["name"] for item in report["never_loaded"]])
        self.assertIs(self._skill(report, "locked")["model_invocable"], False)
        self.assertIsNone(self._skill(report, "ghost")["model_invocable"])
        self.assertIsNone(self._skill(report, "ghost")["user_invocable"])
        self.assertEqual(self._skill(report, "ghost")["hints"], [])

    def test_text_output(self):
        out = io.StringIO()
        format_aggregate_text(aggregate_reports(self._reports(), min_sessions=5), out)
        text = out.getvalue()
        never, user_only = text.split("Never loaded", 1)[1].split("User-only, never invoked", 1)

        self.assertNotIn("interview-me", never)
        self.assertIn("f (available in 5 sessions)\n    hint (description_alias): description says it is an "
                      "alias of finder; finder was not loaded in the window", never)
        self.assertIn("not trigger misses", user_only)
        self.assertIn("interview-me (available in 5 sessions)\n    hint (forwarder): body only points to "
                      "interview; interview was loaded in the window", user_only)
        self.assertIn("locked (available in 5 sessions; user-invocable: false, so nobody can invoke it)", user_only)
        self.assertNotIn("Other skills with alias or forwarder hints", text)

    def test_text_lists_other_hinted_skills(self):
        out = io.StringIO()
        format_aggregate_text(aggregate_reports(self._reports(), min_sessions=10), out)
        text = out.getvalue()

        self.assertNotIn("User-only, never invoked", text)
        other = text.split("Other skills with alias or forwarder hints:", 1)[1]
        self.assertIn("f (available in 5, loaded in 0)", other)
        self.assertIn("interview-me (available in 5, loaded in 0)", other)


class TestCli(SkillsTestBase):
    def setUp(self):
        super().setUp()
        home = self.tmp / "home"
        home.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(home), "AGENT_STRACE_TELEMETRY": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.trace_dir = self.tmp / ".agent-traces"
        self.store = TraceStore(self.trace_dir)

    def _session(self, sid, events, started_at):
        meta = SessionMeta(agent_name="claude-code")
        meta.session_id = sid
        meta.started_at = started_at
        self.store.create_session(meta)
        for event in events:
            self.store.append_event(sid, event)
        return sid

    def _run(self, *argv):
        args = build_parser().parse_args(["--trace-dir", str(self.trace_dir), "skills", *argv])
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cmd_skills(args)
        return code, out.getvalue()

    def _seed(self):
        now = time.time()
        ev = _Events(str(self.repo))
        for event in ev.events:
            event.timestamp = now - 60
        ev.t = now - 50
        ev.prompt(f"/deploy-check {PROMPT_SENTINEL}")
        ev.bash(f"make deploy-check --target {BODY_SENTINEL}")
        ev.tool("Read", {"file_path": str(self.deploy_dir / "SKILL.md")}, key="tool_input")
        return self._session("cli00001", ev.events, now - 60)

    def test_session_json_smoke(self):
        sid = self._seed()
        code, output = self._run(sid, "--format", "json")

        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(report["mode"], "session")
        self.assertEqual(report["availability_basis"], "filesystem_now")
        entry = report["loaded"][0]
        self.assertEqual(entry["name"], "deploy-check")
        self.assertEqual([load["method"] for load in entry["loads"]], ["user_prompt", "file_read"])
        self.assertEqual(entry["follow"]["signals"]["command_match"]["signatures"], ["make deploy-check"])
        self.assertTrue(all(not item["load_observable"] for item in report["context_files"]))

    def test_session_json_counts_malformed_events(self):
        events = [
            TraceEvent(
                event_type=EventType.SESSION_START,
                timestamp=str(T0),
                data={"cwd": str(self.repo)},
            ),
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp="not a time", data={}),
        ]
        sid = self._session("malformed-cli", events, T0)

        code, output = self._run(sid, "--format", "json")

        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(report["events_skipped_malformed"], 1)
        self.assertEqual(report["workspace_source"], "session_start")

    def test_aggregate_json_smoke(self):
        self._seed()
        code, output = self._run("--since", "1d", "--min-sessions", "1", "--format", "json")

        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(report["mode"], "aggregate")
        self.assertEqual(report["sessions"], 1)
        self.assertEqual(report["min_sessions"], 1)

    def test_aggregate_counts_malformed_events(self):
        now = time.time()
        events = [
            TraceEvent(
                event_type=EventType.SESSION_START,
                timestamp=str(now),
                data={"cwd": str(self.repo)},
            ),
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp="not a time", data={}),
        ]
        self._session("malformed-aggregate", events, now)

        json_code, json_output = self._run("--since", "1d", "--min-sessions", "1", "--format", "json")
        text_code, text_output = self._run("--since", "1d", "--min-sessions", "1")

        self.assertEqual((json_code, text_code), (0, 0))
        self.assertEqual(json.loads(json_output)["events_skipped_malformed"], 1)
        self.assertIn("Skipped 1 malformed event(s).", text_output)

    def test_unknown_session_and_bad_min_sessions(self):
        code, _ = self._run("doesnotexist")
        self.assertEqual(code, 1)
        code, _ = self._run("--min-sessions", "0")
        self.assertEqual(code, 2)

    def test_aggregate_skips_unreadable_session(self):
        self._seed()
        bad = self._session("bad00001", _Events(str(self.repo)).events, time.time() - 30)
        events_file = next(self.trace_dir.rglob(f"*{bad}*/events.ndjson"))
        with events_file.open("a") as handle:
            handle.write('{"event_type": "not_an_event_type"}\n')

        code, output = self._run("--since", "1d", "--min-sessions", "1", "--format", "json")

        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(report["sessions"], 1)
        self.assertEqual(report["sessions_skipped_unreadable"], 1)

    def test_no_content_leak(self):
        sid = self._seed()
        outputs = [
            self._run(sid)[1],
            self._run(sid, "--format", "json")[1],
            self._run("--since", "1d", "--min-sessions", "1")[1],
            self._run("--since", "1d", "--min-sessions", "1", "--format", "json")[1],
        ]
        for output in outputs:
            self.assertIn("deploy-check", output)
            self.assertNotIn(BODY_SENTINEL, output)
            self.assertNotIn(PROMPT_SENTINEL, output)
            self.assertNotIn("prose that must never be printed", output)
            self.assertNotIn(str(self.deploy_dir), output)

    def _run_both(self, *argv):
        args = build_parser().parse_args(["--trace-dir", str(self.trace_dir), "skills", *argv])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cmd_skills(args)
        return code, out.getvalue(), err.getvalue()

    def test_empty_store_prints_setup_hint_instead_of_report(self):
        code, out, err = self._run_both()

        self.assertEqual(code, 0)
        self.assertIn("No sessions recorded", out)
        self.assertIn("agent-strace skills --from-claude", out)
        self.assertIn("agent-strace setup --cli", out)
        self.assertNotIn("Skills across", out)
        self.assertEqual(err, "")

    def test_empty_store_json_keeps_stdout_parseable(self):
        code, out, err = self._run_both("--format", "json")

        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["sessions"], 0)
        self.assertIn("agent-strace skills --from-claude", err)

    def test_sessions_outside_window_suggest_wider_since(self):
        ev = _Events(str(self.repo))
        self._session("old00001", ev.events, time.time() - 90 * 86400)

        code, out, _ = self._run_both("--since", "1d")

        self.assertEqual(code, 0)
        self.assertIn("No sessions in the window", out)
        self.assertNotIn("No sessions recorded", out)

    def test_aggregate_header_counts_excluded_sessions_by_reason(self):
        self._seed()
        self._session("old00001", _Events(str(self.repo)).events, time.time() - 90 * 86400)
        self._session("old00002", _Events(str(self.repo)).events, time.time() - 60 * 86400)
        bad = self._session("bad00001", _Events(str(self.repo)).events, time.time() - 30)
        events_file = next(self.trace_dir.rglob(f"*{bad}*/events.ndjson"))
        with events_file.open("a") as handle:
            handle.write('{"event_type": "not_an_event_type"}\n')

        _, out = self._run("--since", "1d", "--min-sessions", "1")
        _, output = self._run("--since", "1d", "--min-sessions", "1", "--format", "json")

        header = out.splitlines()[0]
        self.assertRegex(
            header,
            r"^Skills across 1 of 4 sessions since \d{4}-\d{2}-\d{2} "
            r"\(2 started before the window, 1 unreadable or malformed\)\. ",
        )
        self.assertNotIn("Skipped", out)
        report = json.loads(output)
        self.assertEqual(report["sessions_total"], 4)
        self.assertEqual(report["sessions_excluded"], {"before_window": 2, "unreadable": 1})

    def test_aggregate_header_without_exclusions_is_unchanged(self):
        self._seed()

        _, out = self._run("--since", "1d", "--min-sessions", "1")

        self.assertRegex(out.splitlines()[0], r"^Skills across 1 sessions since \d{4}-\d{2}-\d{2}\. Availability")

    def _claude_transcript(self, claude_dir: Path) -> Path:
        project = claude_dir / "projects" / "-tmp-repo"
        project.mkdir(parents=True)
        now = time.time()

        def ts(offset):
            return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - 60 + offset))

        base = {"sessionId": "c1a0de00-0000-4000-8000-000000000001", "cwd": str(self.repo),
                "version": "2.1.0", "gitBranch": "main"}
        lines = [
            {**base, "type": "user", "uuid": "u1", "timestamp": ts(0),
             "message": {"role": "user", "content": f"<command-name>/deploy-check</command-name>\n"
                                                    f"<command-args>{PROMPT_SENTINEL}</command-args>"}},
            {**base, "type": "assistant", "uuid": "a1", "parentUuid": "u1", "timestamp": ts(1),
             "message": {"role": "assistant", "model": "claude", "content": [
                 {"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": "deploy-check"}}]}},
            {**base, "type": "assistant", "uuid": "a2", "parentUuid": "a1", "timestamp": ts(2),
             "message": {"role": "assistant", "model": "claude", "content": [
                 {"type": "tool_use", "id": "t2", "name": "Bash",
                  "input": {"command": f"make deploy-check --target {BODY_SENTINEL}"}}]}},
        ]
        path = project / f"{base['sessionId']}.jsonl"
        path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        return path

    def test_from_claude_reads_transcripts_without_writing_store(self):
        claude_dir = self.tmp / "claude"
        self._claude_transcript(claude_dir)

        code, out, err = self._run_both("--from-claude", "--claude-dir", str(claude_dir),
                                        "--min-sessions", "1", "--format", "json")

        self.assertEqual(code, 0)
        self.assertIn("Read 1 Claude Code session(s)", err)
        report = json.loads(out)
        self.assertEqual(report["sessions"], 1)
        skill = next(item for item in report["skills"] if item["name"] == "deploy-check")
        self.assertEqual(skill["sessions_available"], 1)
        self.assertEqual(skill["sessions_loaded"], 1)
        self.assertEqual(skill["invocations"], {"user": 1, "model": 1})
        self.assertFalse(self.trace_dir.exists() and any(self.trace_dir.iterdir()))
        self.assertNotIn(PROMPT_SENTINEL, out + err)
        self.assertNotIn(BODY_SENTINEL, out + err)

    def test_from_claude_session_mode_uses_transcript_cwd(self):
        claude_dir = self.tmp / "claude"
        self._claude_transcript(claude_dir)

        code, out, _ = self._run_both("c1a0de00", "--from-claude", "--claude-dir", str(claude_dir),
                                      "--format", "json")

        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report["workspace_source"], "session_start")
        entry = report["loaded"][0]
        self.assertEqual(entry["name"], "deploy-check")
        self.assertEqual(sorted(load["method"] for load in entry["loads"]), ["skill_tool", "user_prompt"])

    def test_from_claude_reports_window_exclusions_and_merged_transcripts(self):
        claude_dir = self.tmp / "claude"
        path = self._claude_transcript(claude_dir)
        (path.parent / "resumed.jsonl").write_text(path.read_text())
        old = json.loads(path.read_text().splitlines()[0])
        old.update(sessionId="c1a0de00-0000-4000-8000-000000000002", timestamp="2020-01-01T00:00:00.000Z")
        (path.parent / f"{old['sessionId']}.jsonl").write_text(json.dumps(old) + "\n")

        code, out, err = self._run_both("--from-claude", "--claude-dir", str(claude_dir), "--min-sessions", "1")

        self.assertEqual(code, 0)
        self.assertIn("Read 3 Claude Code session(s)", err)
        self.assertIn("; 1 shared a session ID with another file and were merged into it.", err)
        self.assertIn("Skills across 1 of 2 sessions since ", out)
        self.assertIn(" (1 started before the window). ", out)

    def test_from_claude_leaves_out_skills_eval_runs(self):
        claude_dir = self.tmp / "claude"
        path = self._claude_transcript(claude_dir)
        workspace = self.tmp / "agent-strace-skills-eval-deploy-k3x9_q2a" / "workspace"
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        for line in lines:
            line.update(sessionId="c1a0de00-0000-4000-8000-000000000003", cwd=str(workspace))
        (path.parent / "c1a0de00-0000-4000-8000-000000000003.jsonl").write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n")

        code, out, err = self._run_both("--from-claude", "--claude-dir", str(claude_dir),
                                        "--min-sessions", "1", "--format", "json")

        self.assertEqual(code, 0, err)
        self.assertIn("Excluded 1 session(s) that agent-strace skills eval ran", err)
        report = json.loads(out)
        self.assertEqual((report["sessions"], report["sessions_excluded"]["skills_eval"]), (1, 1))
        skill = next(item for item in report["skills"] if item["name"] == "deploy-check")
        self.assertEqual(skill["invocations"], {"user": 1, "model": 1})

    def test_from_claude_defaults_to_claude_config_dir(self):
        claude_dir = self.tmp / "custom-claude"
        self._claude_transcript(claude_dir)

        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_dir)}):
            code, out, _ = self._run_both("--from-claude", "--min-sessions", "1", "--format", "json")

        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["sessions"], 1)

    def test_from_claude_redacts_events_in_temporary_store(self):
        claude_dir = self.tmp / "claude"
        path = self._claude_transcript(claude_dir)
        secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijkl"
        path.write_text(path.read_text().replace(BODY_SENTINEL, secret))

        with mock.patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "", "AGENT_STRACE_NO_REDACT": ""}):
            store, imported, failed = load_claude_history(str(claude_dir), str(self.tmp / "imported"))

        self.assertEqual((imported, failed), (1, 0))
        session_id = store.list_sessions()[0].session_id
        dumped = json.dumps([event.data for event in store.load_events(session_id)])
        self.assertNotIn(secret, dumped)
        self.assertIn("[REDACTED:", dumped)

    def test_from_claude_counts_malformed_transcript_as_skipped(self):
        claude_dir = self.tmp / "claude"
        self._claude_transcript(claude_dir)
        (claude_dir / "projects" / "-tmp-repo" / "no id.jsonl").write_bytes(b"[1]\n\xff\xfe\n")

        code, out, err = self._run_both("--from-claude", "--claude-dir", str(claude_dir),
                                        "--min-sessions", "1", "--format", "json")

        self.assertEqual(code, 0)
        self.assertIn("Read 1 Claude Code session(s)", err)
        self.assertIn("skipped 1 unreadable", err)
        self.assertEqual(json.loads(out)["sessions"], 1)

    def test_from_claude_skips_logs_without_claude_records(self):
        claude_dir = self.tmp / "claude"
        self._claude_transcript(claude_dir)
        project = claude_dir / "projects" / "-tmp-repo"
        (project / "empty1.jsonl").write_bytes(b"")
        (project / "rollout1.jsonl").write_text(json.dumps(
            {"type": "session_meta", "payload": {"id": "r1", "cwd": str(self.repo)}}) + "\n")

        code, out, err = self._run_both("--from-claude", "--claude-dir", str(claude_dir),
                                        "--min-sessions", "1", "--format", "json")

        self.assertEqual(code, 0)
        self.assertIn("Read 1 Claude Code session(s)", err)
        self.assertIn("skipped 2 unreadable", err)
        self.assertEqual(json.loads(out)["sessions"], 1)

    def test_from_claude_reads_transcript_with_a_line_it_cannot_use(self):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 30))

        def line(sid, **over):
            entry = {"type": "user", "sessionId": sid, "uuid": "u1", "timestamp": stamp,
                     "cwd": str(self.repo), "message": {"role": "user", "content": "hello"}}
            entry.update(over)
            return json.dumps(entry).encode() + b"\n"

        # json.loads raises RecursionError on this on every CI Python (see test_optimize.py).
        too_deep = b"[" * 1_000_000 + b"]" * 1_000_000
        # json.loads parses this, but the store cannot redact it.
        deep_input = b'{"k":' * 600 + b'"x"' + b"}" * 600
        tool_use = {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": "@"}]}
        transcripts = {
            "stdout": line("kx1", message={"role": "user", "content": [{"type": "text", "text": "x"}]},
                           toolUseResult={"stdout": {"a": 1}}),
            "cut": line("cut2") + b'{"type":"user","message":{"content":"caf\xc3',
            "deep": line("deep2") + too_deep + b"\n",
            "input": line("deepin1") + line("deepin1", type="assistant", uuid="a1",
                                            message=tool_use).replace(b'"@"', deep_input),
        }
        for name, data in transcripts.items():
            with self.subTest(name=name):
                claude_dir = self.tmp / f"claude-{name}"
                self._claude_transcript(claude_dir)
                (claude_dir / "projects" / "-tmp-repo" / f"{name}.jsonl").write_bytes(data)

                code, out, err = self._run_both("--from-claude", "--claude-dir", str(claude_dir),
                                                "--min-sessions", "1", "--format", "json")

                self.assertEqual(code, 0)
                self.assertIn("Read 2 Claude Code session(s)", err)
                self.assertNotIn("skipped", err)

    @unittest.skipIf(os.name == "nt", "POSIX symlinks")
    def test_from_claude_does_not_count_entries_that_are_not_files(self):
        claude_dir = self.tmp / "claude"
        self._claude_transcript(claude_dir)
        project = claude_dir / "projects" / "-tmp-repo"
        os.symlink(self.tmp / "nowhere.jsonl", project / "dangle.jsonl")
        (project / "dir.jsonl").mkdir()

        code, out, err = self._run_both("--from-claude", "--claude-dir", str(claude_dir),
                                        "--min-sessions", "1", "--format", "json")

        self.assertEqual(code, 0)
        self.assertIn("Read 1 Claude Code session(s)", err)
        self.assertNotIn("skipped", err)

    def test_from_claude_does_not_swallow_unexpected_errors(self):
        claude_dir = self.tmp / "claude"
        self._claude_transcript(claude_dir)

        with mock.patch("agent_trace.jsonl_import.import_jsonl", side_effect=RuntimeError("bug")):
            with self.assertRaises(RuntimeError):
                load_claude_history(str(claude_dir), str(self.tmp / "imported"))

    def test_from_claude_missing_dir_fails_with_hint(self):
        code, out, err = self._run_both("--from-claude", "--claude-dir", str(self.tmp / "nope"))

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("No Claude Code sessions found", err)
        self.assertIn("--claude-dir", err)

    def test_text_formatter_mentions_limits(self):
        ev = _Events(str(self.repo))
        ev.tool("skill", {"skill": "app-bundled"})
        out = io.StringIO()
        format_session_text(self.analyze(ev.events), out)
        text = out.getvalue()

        self.assertIn("not found in scanned directories", text)
        self.assertIn("Not measurable here", text)
        self.assertNotIn("score", text.lower())


def _skills_reports():
    """Return a session report and an aggregate report that show every value
    the text prints: hints, loads, follow signals, a test result and a
    comparison."""
    tmp = Path(tempfile.mkdtemp())
    try:
        repo = tmp / "repo"
        repo.mkdir()
        root = repo / ".github" / "skills"
        deploy_dir = _write_skill(root, "deploy-check", DEPLOY_BODY,
                                  resources={"reference.md": "ref", "scripts/check.sh": "#!/bin/sh\n"})
        _write_skill(root, "deploy-alias", "Use the deploy-check skill.\n")
        _write_skill(root, "never-used", "```sh\nmake never\n```\n")
        reports = []
        for index in range(3):
            ev = _Events(str(repo))
            if index < 2:
                ev.tool("skill", {"skill": "deploy-check"})
                ev.tool("Read", {"file_path": str(deploy_dir / "reference.md")}, key="tool_input")
                ev.bash("make deploy-check")
                ev.bash("pytest -q", result={"exit_code": 0})
            ev.add(EventType.SESSION_END)
            reports.append(analyze_session(ev.events, session_id=f"s{index}", user_dirs=()))
        return reports[0], aggregate_reports(reports, min_sessions=1)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _built(base, cases):
    """Turn each (label, kind or cut, set_value) into (label, kind or cut, build).
    build(value) returns a copy of base with value set where the label says."""
    def build(set_value):
        def make(value):
            report = copy.deepcopy(base)
            set_value(report, value)
            return report
        return make
    return [(label, second, build(set_value)) for label, second, set_value in cases]


def _named(entries, name):
    return next(entry for entry in entries if entry["name"] == name)


def _hint_to(target):
    return {"kind": "forwarder", "target": target, "target_loaded": False}


def _user_only(name, target):
    return {"name": name, "sessions_available": 3, "hints": [_hint_to(target)]}


def _session_hint(report):
    return _named(report["available"], "deploy-alias")["hints"][0]


def _session_load(report):
    return report["loaded"][0]["loads"][0]


def _session_follow(report):
    return report["loaded"][0]["follow"]


def _aggregate_hint(report):
    return _named(report["never_loaded"], "deploy-alias")["hints"][0]


def _render_session(report):
    out = io.StringIO()
    format_session_text(report, out)
    return out.getvalue()


def _render_aggregate(report):
    out = io.StringIO()
    format_aggregate_text(report, out)
    return out.getvalue()


# (label, kind, set_value): set_value(report, value) puts value in the place
# the label names. The kinds are in tests/_escapes.py.
SESSION_CASES = [
    ("workspace", "text", lambda r, v: r.update(workspace=v)),
    ("workspace source", "text", lambda r, v: r.update(workspace_source=v)),
    ("context file path", "text", lambda r, v: r["context_files"][0].update(path=v)),
    ("available skill name", "text", lambda r, v: _named(r["available"], "never-used").update(name=v)),
    ("available skill directory", "text", lambda r, v: _named(r["available"], "never-used").update(dir=v)),
    ("hint kind", "text", lambda r, v: _session_hint(r).update(kind=v)),
    ("hint phrase", "free", lambda r, v: _session_hint(r).update(kind=v)),
    ("hint target", "text", lambda r, v: _session_hint(r).update(target=v)),
    ("loaded skill name", "text", lambda r, v: r["loaded"][0].update(name=v)),
    ("load method", "text", lambda r, v: _session_load(r).update(method=v)),
    ("load invoker", "text", lambda r, v: _session_load(r).update(invoked_by=v)),
    ("load detail", "text", lambda r, v: _session_load(r).update(detail=v)),
    ("follow status", "text", lambda r, v: _session_follow(r).update(status=v)),
    ("follow reason", "free", lambda r, v: _session_follow(r).update(reason=v)),
    ("resource path", "text", lambda r, v: _session_follow(r)["signals"]["resource_read"].update(paths=[v])),
    ("script path", "text",
     lambda r, v: _session_follow(r)["signals"]["script_run"].update(count=1, paths=[v])),
    ("command signature", "text",
     lambda r, v: _session_follow(r)["signals"]["command_match"].update(by_signature={v: 1})),
    ("test result", "free",
     lambda r, v: r["loaded"][0]["outcome_after_load"]["last_test"].update(runner_summary={v: "passed"})),
    ("available but not loaded", "text", lambda r, v: r.update(available_not_loaded=[v])),
]

AGGREGATE_CASES = [
    ("skill name in the table", "text", lambda r, v: _named(r["skills"], "never-used").update(name=v)),
    ("skill name in follow kinds and comparison", "text",
     lambda r, v: _named(r["skills"], "deploy-check").update(name=v)),
    ("never loaded skill name", "text", lambda r, v: _named(r["never_loaded"], "never-used").update(name=v)),
    ("user-only skill name", "text", lambda r, v: r.update(user_only_not_invoked=[_user_only(v, "t")])),
    ("skill name with hints", "text",
     lambda r, v: _named(r["skills"], "never-used").update(name=v, hints=[_hint_to("t")])),
    ("hint kind", "text", lambda r, v: _aggregate_hint(r).update(kind=v)),
    ("hint phrase", "free", lambda r, v: _aggregate_hint(r).update(kind=v)),
    ("hint target, never loaded", "text", lambda r, v: _aggregate_hint(r).update(target=v)),
    ("hint target, user-only", "text", lambda r, v: r.update(user_only_not_invoked=[_user_only("u", v)])),
    ("hint target, other hints", "text",
     lambda r, v: _named(r["skills"], "deploy-check").update(hints=[_hint_to(v)])),
]

# (label, cut, set_value): the table cuts a skill name to the column width,
# at most 48 characters, with no marker.
AGGREGATE_CUTS = [
    ("skill name in the table", 48, lambda r, v: _named(r["skills"], "never-used").update(name=v)),
]


class TestTraceTextShowsAsText(SkillsTestBase):
    """Skill names, paths, hints and load details come from skill files and
    the trace, and can hold escape codes and line breaks. The text reports show
    them as text. The JSON keeps the raw text."""

    @classmethod
    def setUpClass(cls):
        cls.session, cls.aggregate = _skills_reports()

    def setUp(self):
        super().setUp()
        home = self.tmp / "home"
        home.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(home), "AGENT_STRACE_TELEMETRY": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.trace_dir = self.tmp / ".agent-traces"

    def test_base_reports_show_each_section(self):
        session = _render_session(self.session)
        aggregate = _render_aggregate(self.aggregate)
        self.assertIn("hint (forwarder)", session)
        self.assertIn("command_match in", session)
        self.assertIn("Follow signal kinds", aggregate)
        self.assertIn("  deploy-check: loaded n=2, not loaded n=1", aggregate)

    def test_each_value_shows_escapes_as_text(self):
        _escapes.check_each_value(self, _built(self.session, SESSION_CASES), _render_session)
        _escapes.check_each_value(self, _built(self.aggregate, AGGREGATE_CASES), _render_aggregate)

    def test_plain_text_prints_unchanged(self):
        _escapes.check_plain_text_unchanged(self, _built(self.session, SESSION_CASES), _render_session)
        _escapes.check_plain_text_unchanged(self, _built(self.aggregate, AGGREGATE_CASES), _render_aggregate)

    def test_whitespace_in_free_text_shows_as_one_space(self):
        _escapes.check_whitespace_in_free_text(self, _built(self.session, SESSION_CASES), _render_session)
        _escapes.check_whitespace_in_free_text(self, _built(self.aggregate, AGGREGATE_CASES), _render_aggregate)

    def test_cut_counts_characters_not_escapes(self):
        _escapes.check_each_cut(self, _built(self.aggregate, AGGREGATE_CUTS), _render_aggregate)

    def test_sgr_code_shows_as_text(self):
        session = copy.deepcopy(self.session)
        session["loaded"][0]["name"] = "a\x1b[8mhidden"
        aggregate = copy.deepcopy(self.aggregate)
        _named(aggregate["skills"], "never-used")["name"] = "a\x1b[8mhidden"
        for output in (_render_session(session), _render_aggregate(aggregate)):
            self.assertIn(r"a\x1b[8mhidden", output)
            self.assertNotIn("\x1b", output)

    def _run(self, *argv):
        args = build_parser().parse_args(["--trace-dir", str(self.trace_dir), "skills", *argv])
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            cmd_skills(args)
        return out.getvalue()

    def _seed(self, skill):
        now = time.time()
        ev = _Events(str(self.repo))
        for event in ev.events:
            event.timestamp = now - 60
        ev.t = now - 50
        ev.tool("skill", {"skill": skill})
        meta = SessionMeta(agent_name="claude-code")
        meta.session_id = "esc00001"
        meta.started_at = now - 60
        store = TraceStore(self.trace_dir)
        store.create_session(meta)
        for event in ev.events:
            store.append_event(meta.session_id, event)
        return meta.session_id

    def test_skill_name_in_trace_shows_as_text(self):
        sid = self._seed(_escapes.PAYLOAD)
        for argv in ((sid,), ("--since", "1d", "--min-sessions", "1")):
            with self.subTest(argv=argv):
                output = self._run(*argv)
                self.assertIn(_escapes.PAYLOAD_TEXT, output)
                for line in output.split("\n"):
                    self.assertTrue(line.isprintable(), ascii(line))

    def test_json_keeps_the_raw_skill_name(self):
        sid = self._seed(_escapes.PAYLOAD)
        report = json.loads(self._run(sid, "--format", "json"))
        self.assertEqual(report["loaded"][0]["name"], _escapes.PAYLOAD)
        report = json.loads(self._run("--since", "1d", "--min-sessions", "1", "--format", "json"))
        self.assertIn(_escapes.PAYLOAD, [skill["name"] for skill in report["skills"]])


if __name__ == "__main__":
    unittest.main()
