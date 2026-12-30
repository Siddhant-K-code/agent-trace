"""Tests for agent_trace.file_writes: which events wrote files, and which files."""

from __future__ import annotations

import json
import re
import unittest

from agent_trace.compaction import build_checkpoint_markdown
from agent_trace.file_writes import (
    MCP_WRITE_TOOLS,
    PATCH_RESULT_DATA_EVENT_TYPES,
    WRITE_DATA_EVENT_TYPES,
    failed_patches,
    is_patch_call,
    patch_refused,
    session_writes,
    write_data_event_types,
    write_tool_name,
    writes_files,
    written_paths,
)
from agent_trace.lint import _rule_no_output
from agent_trace.models import EventType, TraceEvent
from agent_trace.pr_comment import _file_activity
from agent_trace.team_report import _modified_files

try:
    from _write_calls import listed_write_calls, patch_text
except ImportError:  # pragma: no cover - package-style test discovery
    from tests._write_calls import listed_write_calls, patch_text


def _call(name, arguments, *, event_id="", timestamp=1.0, **data):
    return TraceEvent(event_type=EventType.TOOL_CALL, timestamp=timestamp, event_id=event_id,
                      data={"tool_name": name, "arguments": arguments, **data})


def _result(parent_id, *, event_type=EventType.TOOL_RESULT, timestamp=2.0, **data):
    return TraceEvent(event_type=event_type, timestamp=timestamp, parent_id=parent_id, data=data)


def _end():
    return TraceEvent(event_type=EventType.SESSION_END, timestamp=99.0, data={})


class TestWriteToolName(unittest.TestCase):
    def test_stripped_lower_cased_and_resolved_after_an_mcp_prefix(self):
        for name, expected in (
            ("  Write ", "write"),
            ("NotebookEdit", "notebookedit"),
            ("mcp__filesystem__Write_File", "write_file"),
            ("mcp__a__b__apply_patch", "apply_patch"),
            ("mcp__editor__str_replace_editor", "str_replace_editor"),
            ("mcp__jupyter__notebookedit", "notebookedit"),
        ):
            with self.subTest(name=name):
                self.assertEqual(write_tool_name(_call(name, {})), expected)

    def test_a_common_word_after_an_mcp_prefix_stays_whole(self):
        for word in ("create", "edit", "insert", "patch", "replace", "write"):
            with self.subTest(word=word):
                self.assertNotIn(word, MCP_WRITE_TOOLS)
                self.assertEqual(write_tool_name(_call(f"mcp__db__{word}", {})), f"mcp__db__{word}")
        for name in ("mcp__write_file", "mcp_x__write_file", "x__write_file", "mcp__x__read_file"):
            with self.subTest(name=name):
                self.assertEqual(write_tool_name(_call(name, {})), name)

    def test_a_name_that_is_not_a_string_is_empty(self):
        self.assertEqual(write_tool_name(_call(3, {})), "")


class TestWritesFiles(unittest.TestCase):
    def test_every_listed_tool_writes(self):
        for name, arguments in listed_write_calls("src/a.py"):
            with self.subTest(name=name):
                self.assertTrue(writes_files(_call(name, arguments)))
                self.assertEqual(written_paths(_call(name, arguments)), ["src/a.py"])

    def test_calls_that_do_not_write(self):
        for name, arguments in (
            ("str_replace_editor", {"command": "view", "path": "a.py"}),
            ("mcp__editor__str_replace_based_edit_tool", {"command": "view", "path": "a.py"}),
            ("Read", {"file_path": "a.py"}),
            ("Bash", {"command": "echo x > a.py"}),
            ("TodoWrite", {"todos": []}),
            ("mcp__db__insert", {"path": "a.py"}),
            ("notebook_edit", {"file_path": "a.py"}),
        ):
            with self.subTest(name=name):
                self.assertFalse(writes_files(_call(name, arguments)))
                self.assertEqual(written_paths(_call(name, arguments)), [])

    def test_a_dry_run_writes_nothing(self):
        # As blame and cognitive-debt read it: a preview changes no file.
        for name, arguments in (
            ("mcp__filesystem__edit_file", {"path": "a.py", "edits": [], "dryRun": True}),
            ("apply_patch", {"command": patch_text(("Update", "a.py")), "dryRun": True}),
            ("Write", json.dumps({"file_path": "a.py", "dryRun": True})),
        ):
            with self.subTest(name=name):
                self.assertFalse(writes_files(_call(name, arguments)))
                self.assertEqual(written_paths(_call(name, arguments)), [])
        for value in (False, "true", 1, None):
            with self.subTest(dryRun=value):
                self.assertTrue(writes_files(_call("edit_file", {"path": "a.py", "dryRun": value})))

    def test_a_write_call_that_names_no_file_still_writes(self):
        self.assertTrue(writes_files(_call("Write", {})))
        self.assertEqual(written_paths(_call("Write", {})), [])
        # So no-output, which kept that rule, does not fire for it.
        for name, arguments in (("Write", {}), ("NotebookEdit", {"new_source": "x"})):
            with self.subTest(name=name):
                self.assertEqual(_rule_no_output([_call(name, arguments), _end()], {}), [])

    def test_file_write_events_write_and_other_events_do_not(self):
        event = TraceEvent(event_type=EventType.FILE_WRITE, timestamp=1.0,
                           data={"path": "a.py", "uri": "file:///b.py"})
        self.assertTrue(writes_files(event))
        self.assertEqual(written_paths(event), ["a.py", "file:///b.py"])
        # Lint does not check a file write event's data, so one that is not an
        # object still counts as output and names no file.
        broken = TraceEvent(event_type=EventType.FILE_WRITE, timestamp=1.0, data=[])
        self.assertTrue(writes_files(broken))
        self.assertEqual(session_writes([broken]), {0: []})
        self.assertEqual(_rule_no_output([broken, _end()], {}), [])
        for kind in (EventType.FILE_READ, EventType.TOOL_RESULT, EventType.USER_PROMPT):
            with self.subTest(kind=kind):
                event = TraceEvent(event_type=kind, timestamp=1.0, data={"tool_name": "Write", "path": "a.py"})
                self.assertFalse(writes_files(event))
        self.assertFalse(writes_files(TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1.0, data=[])))


class TestWrittenPaths(unittest.TestCase):
    def test_a_patch_writes_every_file_it_names(self):
        patch = patch_text(("Add", "new.py"), ("Update", "old.py")) + "*** Move to: moved.py\n"
        for name, arguments in (
            ("apply_patch", {"command": patch}),
            ("apply_patch", {"command": ["apply_patch", patch]}),
            ("apply_patch", patch),
            ("patch", {"patchText": patch}),
            ("mcp__codex__apply_patch", {"input": patch}),
        ):
            with self.subTest(name=name, arguments=type(arguments).__name__):
                self.assertEqual(written_paths(_call(name, arguments)), ["new.py", "old.py", "moved.py"])

    def test_a_patch_names_its_files_stripped(self):
        # As review reads them: padded paths are stripped and blank ones dropped.
        arguments = {"path": " p.py ", "changes": {" a.py ": {"add": {}}, "  ": {"add": {}}}}
        for name in ("apply_patch", "patch", "mcp__codex__apply_patch"):
            with self.subTest(name=name):
                self.assertEqual(written_paths(_call(name, arguments)), ["p.py", "a.py"])

    def test_an_imported_codex_change_writes_its_files(self):
        changes = {"a.py": {"update": {"move_path": "b.py"}}, "c.py": {"add": {}}}
        self.assertEqual(written_paths(_call("apply_patch", {"changes": changes})), ["a.py", "b.py", "c.py"])
        listed = [{"path": "d.py", "kind": {"type": "add"}}]
        self.assertEqual(written_paths(_call("apply_patch", {"changes": listed})), ["d.py"])

    def test_every_path_key_and_argument_shape(self):
        for name, arguments, expected in (
            ("edit", {"filePath": "/repo/a.py"}, ["/repo/a.py"]),
            ("edit_file", {"target_file": "a.py", "code_edit": "x"}, ["a.py"]),
            ("write_file", {"absolute_path": "/a.py"}, ["/a.py"]),
            ("Write", json.dumps({"file_path": "a.py", "content": "x"}), ["a.py"]),
            ("Write", {"file_path": "a.py", "path": "b.py"}, ["a.py", "b.py"]),
        ):
            with self.subTest(name=name, arguments=arguments):
                self.assertEqual(written_paths(_call(name, arguments)), expected)
        event = TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1.0,
                           data={"tool_name": "Write", "tool_input": {"file_path": "a.py"}})
        self.assertEqual(written_paths(event), ["a.py"])


class TestFailedPatches(unittest.TestCase):
    def _session(self, name="apply_patch", **result):
        patch = patch_text(("Update", "a.py"))
        events = [_call(name, {"command": patch}, event_id="c1")]
        if result:
            event_type = result.pop("event_type", EventType.TOOL_RESULT)
            events.append(_result("c1", event_type=event_type, **result))
        return events

    def test_a_patch_whose_result_says_it_failed(self):
        for result in ({"is_error": True}, {"success": False}, {"ok": False}, {"declined": True},
                       {"exit_code": 1}, {"event_type": EventType.ERROR, "error": "no match"},
                       {"is_error": True, "exit_code": False}):
            with self.subTest(result=result):
                events = self._session(**dict(result))
                self.assertEqual(failed_patches(events), {0})
                self.assertEqual(session_writes(events), {})
        events = self._session("mcp__codex__Apply_Patch", is_error=True)
        self.assertEqual(failed_patches(events), {0})

    def test_a_patch_that_applied_or_has_no_result(self):
        # No sign of failure, or a sign that it applied, which wins over one
        # of failure. A bool is not an exit code.
        for result in ({}, {"result": "ok"}, {"exit_code": 0}, {"success": True, "is_error": True},
                       {"ok": True, "is_error": True}, {"exit_code": 0, "is_error": True},
                       {"exit_code": 0, "error": "warning"}, {"exit_code": True}):
            with self.subTest(result=result):
                events = self._session(**dict(result))
                self.assertEqual(failed_patches(events), set())
                self.assertEqual(session_writes(events), {0: ["a.py"]})

    def test_only_patch_calls_can_fail(self):
        # As in review's file activity, a failed edit is still a write.
        events = [_call("Edit", {"file_path": "a.py"}, event_id="c1"), _result("c1", is_error=True)]
        self.assertEqual(failed_patches(events), set())
        self.assertEqual(session_writes(events), {0: ["a.py"]})
        events += [_call("apply_patch", {"command": patch_text(("Update", "p.py"))}, event_id="c2"),
                   _result("c2", exit_code=0)]
        self.assertEqual(failed_patches(events), set())
        self.assertEqual(session_writes(events), {0: ["a.py"], 2: ["p.py"]})

    def test_patch_refused_is_the_one_review_uses(self):
        from agent_trace import pr_comment

        self.assertIs(pr_comment._patch_refused, patch_refused)
        self.assertTrue(is_patch_call(_call(" Patch ", {})))
        self.assertFalse(is_patch_call(_call("mcp__db__patch", {})))


class TestWriteDataEventTypes(unittest.TestCase):
    def test_results_are_read_only_in_a_session_with_a_patch_call(self):
        write = [_call("Write", {"file_path": "a.py"})]
        self.assertEqual(write_data_event_types(write), WRITE_DATA_EVENT_TYPES)
        patched = write + [_call("mcp__x__apply_patch", {"input": ""})]
        self.assertEqual(write_data_event_types(patched), WRITE_DATA_EVENT_TYPES | PATCH_RESULT_DATA_EVENT_TYPES)
        broken = [TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1.0, data=["apply_patch"])]
        self.assertEqual(write_data_event_types(broken), WRITE_DATA_EVENT_TYPES)
        # The team report refused a file write event that is not an object
        # before, and still does.
        self.assertEqual(WRITE_DATA_EVENT_TYPES, {EventType.TOOL_CALL, EventType.FILE_WRITE})
        # Only a call is a patch call, not a result or file write that names the tool.
        for kind in (EventType.TOOL_RESULT, EventType.ERROR, EventType.FILE_WRITE):
            with self.subTest(kind=kind):
                event = TraceEvent(event_type=kind, timestamp=1.0, data={"tool_name": "apply_patch"})
                self.assertFalse(is_patch_call(event))
                self.assertEqual(write_data_event_types(write + [event]), WRITE_DATA_EVENT_TYPES)


class TestSessionWrites(unittest.TestCase):
    def test_indexes_of_the_events_that_wrote(self):
        events = [
            _call("Read", {"file_path": "r.py"}),
            _call("Write", {}),
            _call("str_replace_editor", {"command": "view", "path": "v.py"}),
            TraceEvent(event_type=EventType.FILE_WRITE, timestamp=1.0, data={"path": "f.py"}),
            _call("NotebookEdit", {"notebook_path": "n.ipynb"}),
        ]
        self.assertEqual(session_writes(events), {1: [], 3: ["f.py"], 4: ["n.ipynb"]})


def _checkpoint_files(events):
    match = re.search(r"Modified files: (.*)", build_checkpoint_markdown(events, "s", timestamp=99.0))
    return match.group(1).split(", ") if match else []


class TestCallersAgree(unittest.TestCase):
    """lint, compaction and the team report read writes the same way, and as review does."""

    # Review's file activity reads a path only from file_path and path, and
    # finds a patch call by its name alone, so it sees no file for these.
    REVIEW_SEES_NO_FILE = {"NotebookEdit", "NOTEBOOKEDIT", "mcp__jupyter__NotebookEdit", "mcp__codex__apply_patch"}

    def _check(self, events, expected, *, review=True):
        files = _modified_files(events)
        self.assertEqual(files, expected)
        self.assertEqual(_checkpoint_files(events), expected)
        self.assertEqual(bool(_rule_no_output(events + [_end()], {})), not expected)
        if review:
            self.assertEqual(_file_activity(events)[1], sorted(expected))

    def test_on_each_listed_write(self):
        for name, arguments in listed_write_calls("src/a.py"):
            with self.subTest(name=name):
                self._check([_call(name, arguments)], ["src/a.py"],
                            review=name not in self.REVIEW_SEES_NO_FILE)

    def test_on_calls_that_write_nothing(self):
        patch = patch_text(("Update", "a.py"))
        for events in (
            [_call("str_replace_editor", {"command": "view", "path": "a.py"})],
            [_call("Read", {"file_path": "a.py"}), _call("Bash", {"command": "ls"})],
            [_call("apply_patch", {"command": patch}, event_id="c1"), _result("c1", is_error=True)],
            [_call("Apply_Patch", patch, event_id="c1"),
             _result("c1", event_type=EventType.ERROR, error="no match")],
        ):
            with self.subTest(tool=events[0].data["tool_name"]):
                self._check(events, [])

    def test_on_a_dry_run(self):
        # Review's file activity still counts a dry run, so it is left out here.
        for name in ("mcp__filesystem__edit_file", "edit_file"):
            with self.subTest(name=name):
                self._check([_call(name, {"path": "a.py", "edits": [], "dryRun": True})], [], review=False)

    def test_on_a_session_with_many_writes(self):
        patch = patch_text(("Add", "p1.py"), ("Update", "p2.py"))
        events = [
            _call("str_replace_editor", {"command": "view", "path": "viewed.py"}),
            _call("Write", {"file_path": "w.py", "content": "x"}),
            _call("apply_patch", {"command": patch}, event_id="ok"),
            _result("ok", exit_code=0),
            _call("apply_patch", {"command": patch_text(("Update", "failed.py"))}, event_id="bad"),
            _result("bad", event_type=EventType.ERROR, error="no match"),
            _call("mcp__editor__str_replace_editor", {"command": "create", "path": "made.py"}),
            _call("Bash", {"command": "echo x > shell.py"}),
            TraceEvent(event_type=EventType.FILE_WRITE, timestamp=3.0, data={"path": "w.py"}),
        ]
        self._check(events, ["w.py", "p1.py", "p2.py", "made.py"])


if __name__ == "__main__":
    unittest.main()
