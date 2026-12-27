"""Tests for export --format ocsf.

Every record a test exports is checked against the OCSF definitions in
tests/fixtures/ocsf/schema.json: known attributes only, no deprecated ones,
the required ones there, the right types and known enum values.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_trace import __version__
from agent_trace.cli import build_parser, cmd_export
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.ocsf_export import OCSF_VERSION
from agent_trace.store import TraceStore

SCHEMA = json.loads(
    (Path(__file__).parent / "fixtures" / "ocsf" / "schema.json").read_text(encoding="utf-8")
)
INTEGERS = {"integer_t", "long_t", "timestamp_t", "port_t"}
SESSION = "ocsf00000000"
START = 1_766_600_000.0
PATCH = """*** Begin Patch
*** Add File: added.py
+1
*** Update File: old.py
*** Move to: new.py
@@
-1
+2
*** Update File: /etc/app.conf
@@
-1
+2
*** Delete File: gone.py
*** End Patch"""


def schema_problems(value, definition, path=""):
    """Return what is wrong with ``value``, an object, by its OCSF definition."""
    problems = []
    attributes = definition["attributes"]
    for name, attribute in attributes.items():
        if attribute.get("required") and name not in value:
            problems.append(f"{path}{name} is missing")
    any_of = definition.get("at_least_one")
    if any_of and not any(name in value for name in any_of):
        problems.append(f"{path} needs one of {any_of}")
    for name, item in value.items():
        attribute = attributes.get(name)
        if attribute is None:
            problems.append(f"{path}{name} is not in the schema")
            continue
        if attribute.get("deprecated"):
            problems.append(f"{path}{name} is deprecated")
        if attribute.get("list"):
            if not isinstance(item, list):
                problems.append(f"{path}{name} is not a list")
                continue
            items = item
        else:
            items = [item]
        for entry in items:
            problems += value_problems(entry, attribute, f"{path}{name}")
    return problems


def value_problems(value, attribute, path):
    kind = attribute["type"]
    if kind == "json_t":
        return []
    if kind in INTEGERS:
        if type(value) is not int:
            return [f"{path} is not an integer"]
        if "enum" in attribute and value not in attribute["enum"]:
            return [f"{path} has no value {value}"]
        return []
    if kind == "boolean_t":
        return [] if isinstance(value, bool) else [f"{path} is not a boolean"]
    if kind.endswith("_t"):
        return [] if isinstance(value, str) and value else [f"{path} is not a text"]
    if kind not in SCHEMA["objects"]:
        return [f"{path} is a {kind}, which build_schema.py does not include"]
    if not isinstance(value, dict):
        return [f"{path} is not an object"]
    return schema_problems(value, SCHEMA["objects"][kind], f"{path}.")


class OcsfCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = temp.name
        self.store = TraceStore(os.path.join(self.root, "traces"))
        self.count = 0

    def start(self, **fields) -> None:
        fields.setdefault("agent_name", "claude-code")
        self.store.create_session(
            SessionMeta(session_id=SESSION, started_at=START, tenant_id="", **fields)
        )

    def add(self, event_type: EventType, data: dict, parent: str = "") -> str:
        self.count += 1
        event = TraceEvent(
            event_type=event_type, session_id=SESSION, timestamp=START + self.count,
            event_id=f"event-{self.count}", parent_id=parent, data=data, tenant_id="",
        )
        self.store.append_event(SESSION, event)
        return event.event_id

    def call(self, tool: str, arguments: dict | None = None, **data) -> str:
        return self.add(EventType.TOOL_CALL, {"tool_name": tool, "arguments": arguments or {}, **data})

    def export(self, *flags: str) -> tuple[list[dict], str]:
        """Export the session, check each record by the schema, and return them and stderr."""
        args = build_parser().parse_args(
            ["--trace-dir", str(self.store.base_dir), "export", SESSION, "--format", "ocsf", *flags]
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cmd_export(args)
        self.assertEqual(code, 0, err.getvalue())
        records = [json.loads(line) for line in out.getvalue().splitlines()]
        for record in records:
            definition = SCHEMA["classes"][str(record["class_uid"])]
            self.assertEqual(schema_problems(record, definition), [])
        return records, err.getvalue()

    def only(self) -> dict:
        records, _ = self.export()
        self.assertEqual(len(records), 1)
        return records[0]


class TestClasses(OcsfCase):
    def test_a_shell_command_is_a_process_launch(self):
        self.start(attribution={"working_dir": "/srv/app"})
        self.call("Bash", {"command": "pytest -q"})
        record = self.only()
        self.assertEqual(record["type_uid"], 100701)
        self.assertEqual(record["type_name"], "Process Activity: Launch")
        self.assertEqual(
            record["process"],
            {"uid": "event-1", "cmd_line": "pytest -q", "working_directory": "/srv/app"},
        )
        self.assertEqual(record["time"], 1_766_600_001_000)

    def test_a_shell_tool_of_another_agent_is_known_by_its_command(self):
        self.start(agent_name="gemini-cli")
        self.call("run_shell_command", {"command": "ls"})
        self.assertEqual(self.only()["process"]["cmd_line"], "ls")

    def test_file_tools_are_file_activities(self):
        cases = (
            ("Read", {"file_path": "a.py"}, 2),
            ("Edit", {"file_path": "a.py"}, 3),
            ("Write", {"file_path": "a.py"}, 3),
            ("create", {"path": "a.py"}, 1),
            ("delete_file", {"path": "a.py"}, 4),
            ("str_replace_editor", {"command": "view", "path": "a.py"}, 2),
            ("str_replace_editor", {"command": "create", "path": "a.py"}, 1),
            ("str_replace_editor", {"command": "str_replace", "path": "a.py"}, 3),
        )
        self.start(attribution={"working_dir": "/srv/app"})
        for tool, arguments, _ in cases:
            self.call(tool, arguments)
        records, _ = self.export()
        self.assertEqual([record["activity_id"] for record in records], [case[2] for case in cases])
        for record in records:
            self.assertEqual(record["class_uid"], 1001)
            self.assertEqual(
                record["file"], {"name": "a.py", "path": "/srv/app/a.py", "type_id": 0}
            )

    def test_file_events_are_file_activities(self):
        self.start()
        self.add(EventType.FILE_READ, {"uri": "file:///srv/app/a.py"})
        self.add(EventType.FILE_WRITE, {"path": "C:\\repo\\b.py"})
        self.add(EventType.FILE_WRITE, {})
        records, err = self.export()
        self.assertEqual([record["activity_name"] for record in records], ["Read", "Update"])
        self.assertEqual([record["file"]["name"] for record in records], ["a.py", "b.py"])
        self.assertIn("1 file_write", err)

    def test_a_patch_has_a_record_for_each_file(self):
        self.start(attribution={"working_dir": "/srv/app"})
        self.call("apply_patch", {"command": PATCH})
        records, _ = self.export()
        self.assertEqual(
            [(r["activity_name"], r["file"]["path"], r.get("file_result", {}).get("path"))
             for r in records],
            [
                ("Create", "/srv/app/added.py", None),
                ("Rename", "/srv/app/old.py", "/srv/app/new.py"),
                ("Update", "/etc/app.conf", None),
                ("Delete", "/srv/app/gone.py", None),
            ],
        )
        uids = [record["metadata"]["uid"] for record in records]
        self.assertEqual(uids[:2], [f"{SESSION}:event-1", f"{SESSION}:event-1:2"])
        self.assertEqual(len(set(uids)), 4)
        self.assertEqual({r["metadata"]["original_event_uid"] for r in records}, {"event-1"})

    def test_embedded_line_separators_do_not_create_file_records(self):
        self.start(attribution={"working_dir": "/srv/app"})
        expected = []
        for index, separator in enumerate("\v\f\x1c\x1d\x1e\x85\u2028\u2029\r"):
            for newline in ("\n", "\r\n"):
                path = f"app{index}.py"
                patch_text = newline.join((
                    "*** Begin Patch", "*** Update File: example.py", "@@", "+text",
                    f"*** Update File: {path}", "@@",
                    f"+text{separator}*** Delete File: example.py",
                    "*** End Patch",
                ))
                self.call("apply_patch", {"command": patch_text})
                expected.extend((("Update", "/srv/app/example.py"), ("Update", f"/srv/app/{path}")))
        records, _ = self.export()
        self.assertEqual([(r["activity_name"], r["file"]["path"]) for r in records], expected)

    def test_every_patch_shape_has_a_record_for_each_file(self):
        self.start(attribution={"working_dir": "/srv/app"})
        # OpenCode's patch tool, then apply_patch with patchText and with a list command.
        self.call("patch", {"patchText": PATCH})
        self.call("apply_patch", {"patchText": PATCH})
        self.call("apply_patch", {"command": ["apply_patch", PATCH]})
        records, _ = self.export()
        self.assertEqual(
            [(r["activity_name"], r["file"]["path"], r.get("file_result", {}).get("path"))
             for r in records],
            [
                ("Create", "/srv/app/added.py", None),
                ("Rename", "/srv/app/old.py", "/srv/app/new.py"),
                ("Update", "/etc/app.conf", None),
                ("Delete", "/srv/app/gone.py", None),
            ] * 3,
        )

    def test_recorded_codex_changes_have_their_activity(self):
        self.start()
        self.call("apply_patch", {"changes": {
            "/a": {"type": "add"},
            "/b": {"update": {"move_path": "/c"}},
            "/d": {"type": "delete"},
        }})
        self.call("apply_patch", {"changes": [
            {"path": "/e", "kind": {"type": "update", "move_path": None}},
            {"path": "/f", "kind": "add"},
        ]})
        records, _ = self.export()
        self.assertEqual(
            [(r["activity_name"], r["file"]["path"]) for r in records],
            [("Create", "/a"), ("Rename", "/b"), ("Delete", "/d"), ("Update", "/e"), ("Create", "/f")],
        )
        self.assertEqual(records[1]["file_result"]["path"], "/c")

    def test_other_tools_are_api_calls(self):
        self.start(attribution={"hostname": "build-7"})
        self.call("mcp__github__create_issue", {"title": "x"})
        self.call("WebFetch", {"url": "https://example.com/a"})
        self.call("TodoWrite")
        records, _ = self.export()
        self.assertEqual({record["type_uid"] for record in records}, {600399})
        mcp, fetch, todo = records
        self.assertEqual(mcp["api"], {
            "operation": "create_issue",
            "service": {"name": "github"},
            "request": {"uid": "event-1", "data": {"title": "x"}},
        })
        self.assertEqual(mcp["ai_capability"], {
            "name": "create_issue", "type_id": 1, "source_id": 1, "service": {"name": "github"},
        })
        self.assertEqual(mcp["src_endpoint"], {"hostname": "build-7"})
        self.assertEqual(fetch["http_request"], {"url": {"url_string": "https://example.com/a"}})
        self.assertEqual(todo["api"], {"operation": "TodoWrite", "request": {"uid": "event-3"}})
        self.assertEqual(todo["ai_capability"], {"name": "TodoWrite", "type_id": 1})

    def test_a_command_argument_alone_is_not_a_process(self):
        self.start()
        self.call("SlashCommand", {"command": "/review"})
        self.call("Skill", {"command": "pdf"})
        self.call("str_replace_editor", {"command": "view"})
        self.call("mcp__docker__exec", {"command": "rm -rf /"})
        records, _ = self.export()
        self.assertEqual({record["class_name"] for record in records}, {"API Activity"})
        self.assertEqual(records[-1]["api"]["service"], {"name": "docker"})


class TestOutcome(OcsfCase):
    def outcome(self, event_type: EventType | None, data: dict | None = None) -> dict:
        self.start()
        call = self.call("Bash", {"command": "make"})
        if event_type is not None:
            self.add(event_type, data or {}, parent=call)
        record = self.only()
        return {
            key: record[key]
            for key in ("status_id", "status", "status_detail", "exit_code") if key in record
        }

    def test_an_error_is_a_failure(self):
        self.assertEqual(
            self.outcome(EventType.ERROR, {"message": "no rule to make target", "exit_code": 2}),
            {"status_id": 2, "status": "Failure", "status_detail": "no rule to make target",
             "exit_code": 2},
        )

    def test_a_result_with_another_exit_code_is_a_failure(self):
        self.assertEqual(
            self.outcome(EventType.TOOL_RESULT, {"exit_code": 1}),
            {"status_id": 2, "status": "Failure", "exit_code": 1},
        )

    def test_exit_code_zero_is_a_success(self):
        self.assertEqual(
            self.outcome(EventType.TOOL_RESULT, {"exit_code": 0}),
            {"status_id": 1, "status": "Success", "exit_code": 0},
        )

    def test_a_result_that_does_not_say_has_no_status(self):
        self.assertEqual(self.outcome(EventType.TOOL_RESULT, {"result": "ok"}), {})

    def test_a_call_without_a_result_has_no_status(self):
        self.assertEqual(self.outcome(None), {})


class TestCommonAttributes(OcsfCase):
    def test_agent_model_session_and_user(self):
        self.start(
            attribution={"actor_id": "octocat", "os_user": "svc", "agent_version": "2.1.0"},
            conversation_id="native-id",
        )
        self.add(EventType.LLM_REQUEST, {"model": "claude-opus-5-6"})
        self.call("Bash", {"command": "ls"})
        self.call("Bash", {"command": "ls"}, agent_id="sub-1")
        records, _ = self.export()
        self.assertEqual(records[0]["actor"], {
            "application": {"name": "claude-code"},
            "session": {"uid": SESSION, "created_time": 1_766_600_000_000},
            "user": {"name": "octocat"},
        })
        self.assertEqual(records[0]["ai_agent"], {
            "name": "claude-code", "version": "2.1.0", "instance_uid": "native-id",
            "ai_model": {"name": "claude-opus-5-6", "ai_provider": "anthropic"},
        })
        self.assertEqual(records[1]["ai_agent"]["instance_uid"], "sub-1")

    def test_the_os_user_is_not_the_user(self):
        self.start(attribution={"os_user": "svc", "hostname": "build-7"})
        self.call("Bash", {"command": "ls"})
        record = self.only()
        self.assertNotIn("user", record["actor"])
        self.assertNotIn("svc", json.dumps(record))
        self.assertEqual(record["device"], {"hostname": "build-7", "type_id": 0})

    def test_metadata_names_the_event_and_its_place_in_the_hash_chain(self):
        self.start()
        self.add(EventType.USER_PROMPT, {"prompt": "go"})
        self.call("Bash", {"command": "ls"})
        previous = self.store.load_events(SESSION)[1].prev_hash
        self.assertTrue(previous)
        self.assertEqual(self.only()["metadata"], {
            "version": OCSF_VERSION,
            "profiles": ["ai_operation", "host"],
            "product": {"name": "agent-strace", "version": __version__},
            "uid": f"{SESSION}:event-2",
            "original_event_uid": "event-2",
            "correlation_uid": SESSION,
            "sequence": 2,
            "tags": [{"name": "agent_strace.previous_hash", "value": previous}],
        })

    def test_a_session_without_attribution_is_valid(self):
        self.start(agent_name="")
        self.call("Bash", {"command": "ls"})
        record = self.only()
        self.assertEqual(record["device"]["name"], "unknown")
        self.assertEqual(record["ai_agent"]["name"], "unknown")
        self.assertNotIn("application", record["actor"])


class TestCommand(OcsfCase):
    def test_events_without_a_record_are_counted(self):
        self.start()
        self.add(EventType.SESSION_START, {})
        self.add(EventType.USER_PROMPT, {"prompt": "a"})
        self.add(EventType.USER_PROMPT, {"prompt": "b"})
        call = self.call("Bash", {"command": "ls"})
        self.add(EventType.TOOL_RESULT, {}, parent=call)
        records, err = self.export()
        self.assertEqual(len(records), 1)
        self.assertEqual(
            err,
            "OCSF 1.10.0: 1 record (1 Process Activity); "
            "events without a record: 1 session_start, 2 user_prompt\n",
        )

    def test_output_writes_the_file(self):
        self.start()
        self.call("Bash", {"command": "ls"})
        records, _ = self.export()
        path = os.path.join(self.root, "events.jsonl")
        printed, err = self.export("--output", path)
        self.assertEqual(printed, [])
        self.assertIn(f"OCSF export written to {path}\n", err)
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line) for line in lines], records)

    def test_anonymize_replaces_the_host_and_the_user(self):
        self.start(attribution={"actor_id": "dev@example.com", "hostname": "build-7"})
        self.call("Bash", {"command": "mail dev@example.com"})
        records, _ = self.export("--anonymize")
        text = json.dumps(records)
        self.assertNotIn("dev@example.com", text)
        self.assertNotIn("build-7", text)
        self.assertEqual(records[0]["device"]["name"], "<hostname>")

    def test_anonymize_replaces_a_user_name_that_is_not_an_email(self):
        self.start()
        self.call("Bash", {"command": "ls"})
        meta = self.store.load_meta(SESSION)
        for key in ("actor_id", "engineer_id", "user_id", "git_author"):
            with self.subTest(key=key):
                meta.attribution = {key: "octocat"}
                self.store.update_meta(meta)
                self.assertEqual(self.export()[0][0]["actor"]["user"], {"name": "octocat"})
                records, _ = self.export("--anonymize")
                self.assertEqual(records[0]["actor"]["user"], {"name": "<user>"})
                self.assertNotIn("octocat", json.dumps(records))

    def test_anonymize_adds_no_user(self):
        self.start(attribution={"os_user": "octocat"})
        self.call("Bash", {"command": "ls"})
        records, _ = self.export("--anonymize")
        self.assertNotIn("user", records[0]["actor"])

    def test_anonymize_dry_run_writes_no_records(self):
        self.start(attribution={"hostname": "build-7"})
        self.call("Bash", {"command": "ls"})
        args = build_parser().parse_args([
            "--trace-dir", str(self.store.base_dir), "export", SESSION, "--format", "ocsf",
            "--anonymize", "--dry-run",
        ])
        out = io.StringIO()
        with patch("agent_trace.cli.cmd_anonymize_export", return_value=0) as preview:
            with redirect_stdout(out):
                self.assertEqual(cmd_export(args), 0)
        preview.assert_called_once_with(args)
        self.assertEqual(out.getvalue(), "")


class TestSchemaCheck(unittest.TestCase):
    """The check itself finds what it is there for."""

    def test_it_reports_each_kind_of_problem(self):
        definition = SCHEMA["objects"]["actor"]
        self.assertEqual(
            schema_problems({"app_name": "x", "nmae": "y", "session": {"uid": 1}}, definition),
            ["app_name is deprecated", "nmae is not in the schema", "session.uid is not a text"],
        )
        self.assertIn("name is missing", schema_problems({}, SCHEMA["objects"]["file"]))
        self.assertEqual(SCHEMA["version"], OCSF_VERSION)


if __name__ == "__main__":
    unittest.main()
