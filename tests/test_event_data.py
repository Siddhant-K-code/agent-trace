"""Tests for the shared event data checks and typed field readers."""

import json
import types
import unittest

from agent_trace import disclosure
from agent_trace.event_data import (
    NonObjectEventDataError,
    edited_paths,
    is_edit,
    left_out_event_warning,
    list_field,
    number_field,
    object_field,
    refused_event_warning,
    refused_timestamp_warning,
    require_object_event_data,
    skipped_event_warning,
    str_field,
    str_list_field,
)
from agent_trace.models import EventType, TraceEvent

_PREFIX = "session event data must be an object: "

_NON_OBJECT_DATA = (
    (["SECRET-ARRAY", {"command": "SECRET-COMMAND"}], "array"),
    ("SECRET-STRING", "string"),
    (42, "number"),
    (4.5, "number"),
    (False, "boolean"),
    (None, "null"),
)


def _events() -> list[TraceEvent]:
    return [
        TraceEvent(event_type=EventType.SESSION_START, data={}),
        TraceEvent(event_type=EventType.USER_PROMPT, data="SECRET-PROMPT"),
        TraceEvent(event_type=EventType.TOOL_CALL, data={"tool_name": "Bash"}),
        TraceEvent(event_type=EventType.TOOL_RESULT, data=["SECRET-RESULT"]),
        TraceEvent(event_type=EventType.ERROR, data=7),
        TraceEvent(event_type=EventType.SESSION_END, data={"exit_code": 0}),
    ]


class TestRequireObjectEventData(unittest.TestCase):
    def _message(self, events, **kwargs) -> str:
        with self.assertRaises(NonObjectEventDataError) as caught:
            require_object_event_data(events, **kwargs)
        self.assertIsInstance(caught.exception, ValueError)
        self.assertNotIn("SECRET", str(caught.exception))
        return str(caught.exception)

    def test_old_disclosure_import_path_still_works(self):
        self.assertIs(disclosure.NonObjectEventDataError, NonObjectEventDataError)
        self.assertIs(disclosure.require_object_event_data, require_object_event_data)

    def test_every_event_is_checked_by_default(self):
        self.assertEqual(
            self._message(_events()),
            _PREFIX + "event 2 of 6 (user_prompt) has string data; "
            "2 more events have non-object data",
        )

    def test_every_json_type_is_named_without_its_value(self):
        for data, json_type in _NON_OBJECT_DATA:
            with self.subTest(json_type=json_type, data=data):
                events = [
                    TraceEvent(event_type=EventType.SESSION_START, data={}),
                    TraceEvent(event_type=EventType.TOOL_CALL, data=data),
                ]
                self.assertEqual(
                    self._message(events),
                    _PREFIX + f"event 2 of 2 (tool_call) has {json_type} data",
                )

    def test_event_types_limit_which_events_are_checked(self):
        events = _events()
        self.assertEqual(
            self._message(events, event_types={EventType.ERROR, EventType.TOOL_RESULT}),
            _PREFIX + "event 4 of 6 (tool_result) has array data; "
            "2 more events have non-object data",
        )
        require_object_event_data(events, event_types={EventType.TOOL_CALL, EventType.SESSION_END})
        require_object_event_data(events, event_types=())

    def test_indexes_limit_which_events_are_checked(self):
        events = _events()
        self.assertEqual(
            self._message(events, indexes=[5, 4]),
            _PREFIX + "event 5 of 6 (error) has number data; 2 more events have non-object data",
        )
        require_object_event_data(events, indexes=[0, 2, 5])
        require_object_event_data(events, indexes=[])

    def test_event_types_and_indexes_must_both_match(self):
        events = _events()
        require_object_event_data(events, event_types={EventType.USER_PROMPT}, indexes=[3, 4])
        self.assertEqual(
            self._message(events, event_types={EventType.TOOL_RESULT}, indexes=[1, 3]),
            _PREFIX + "event 4 of 6 (tool_result) has array data; "
            "2 more events have non-object data",
        )

    def test_count_covers_one_and_several_other_events(self):
        events = _events()
        self.assertEqual(
            self._message(events[:4]),
            _PREFIX + "event 2 of 4 (user_prompt) has string data; 1 more event has non-object data",
        )
        self.assertEqual(
            self._message(events[2:4]),
            _PREFIX + "event 2 of 2 (tool_result) has array data",
        )

    def test_session_id_names_the_session(self):
        self.assertEqual(
            self._message(_events(), session_id="0123456789abcdef"),
            "session 0123456789abcdef event data must be an object: event 2 of 6 "
            "(user_prompt) has string data; 2 more events have non-object data",
        )

    def test_event_with_an_unknown_type_is_still_named(self):
        events = [TraceEvent(event_type="not-a-type", data="SECRET-STRING")]
        self.assertEqual(
            self._message(events),
            _PREFIX + "event 1 of 1 (unknown type) has string data",
        )

    def test_objects_pass_the_check(self):
        require_object_event_data([])
        require_object_event_data([
            TraceEvent(event_type=EventType.SESSION_START),
            TraceEvent(event_type=EventType.TOOL_CALL, data={"command": "SECRET-COMMAND"}),
            TraceEvent(
                event_type=EventType.TOOL_RESULT,
                data=types.MappingProxyType({"result": "ok"}),
            ),
        ])


class TestSkippedEventWarning(unittest.TestCase):
    def test_warning_names_the_event_type_and_json_type_only(self):
        for data, phrase in (
            (["SECRET-ARRAY"], "an array"),
            ("SECRET-STRING", "a string"),
            (42, "a number"),
            (False, "a boolean"),
            (None, "null"),
        ):
            with self.subTest(data=data):
                event = TraceEvent(event_type=EventType.TOOL_RESULT, data=data)
                self.assertEqual(
                    skipped_event_warning("watch", event),
                    "[watch] Skipped checks for one tool_result event because its data "
                    f"is {phrase}, not an object.\n",
                )


class TestRefusedEventWarning(unittest.TestCase):
    def test_warning_names_the_event_type_and_json_type_only(self):
        for data, phrase in (
            (["SECRET-ARRAY"], "an array"),
            ("SECRET-STRING", "a string"),
            ("", "a string"),
            (42, "a number"),
            (0, "a number"),
            (True, "a boolean"),
            (None, "null"),
        ):
            with self.subTest(data=data):
                event = TraceEvent(
                    event_type=EventType.TOOL_CALL,
                    event_id="SECRET-EVENT-ID",
                    data=data,
                )
                self.assertEqual(
                    refused_event_warning("server", event),
                    "[server] Refused one tool_call event because its data "
                    f"is {phrase}, not an object.\n",
                )


class TestRefusedTimestampWarning(unittest.TestCase):
    def test_warning_names_the_event_type_only(self):
        for timestamp in ("SECRET-TIME", None, float("nan"), -5, 1767225600000):
            with self.subTest(timestamp=timestamp):
                event = TraceEvent(
                    event_type=EventType.TOOL_CALL,
                    timestamp=timestamp,
                    event_id="SECRET-EVENT-ID",
                    data={"command": "SECRET-COMMAND"},
                )
                self.assertEqual(
                    refused_timestamp_warning("server", event),
                    "[server] Refused one tool_call event because its timestamp "
                    "is not a Unix time in seconds.\n",
                )


class TestLeftOutEventWarning(unittest.TestCase):
    def test_warning_names_the_event_type_and_json_type_only(self):
        for data, phrase in (
            (["SECRET-ARRAY"], "an array"),
            ("SECRET-STRING", "a string"),
            (42, "a number"),
            (True, "a boolean"),
            (None, "null"),
        ):
            with self.subTest(data=data):
                event = TraceEvent(
                    event_type=EventType.TOOL_RESULT,
                    event_id="SECRET-EVENT-ID",
                    data=data,
                )
                self.assertEqual(
                    left_out_event_warning("stream", event),
                    "[stream] Left one tool_result event out of the OTLP stream because "
                    f"its data is {phrase}, not an object.\n",
                )


_MISSING = object()
_SAMPLES = {
    "string": "Bash",
    "empty string": "",
    "numeric string": "12",
    "int": 12,
    "float": 1.5,
    "true": True,
    "false": False,
    "null": None,
    "array": ["x", 1],
    "string array": ["x", "y"],
    "tuple": ("x", "y"),
    "object": {"k": "v"},
}


class TestTypedFieldReaders(unittest.TestCase):
    """A value of another JSON type reads the same as an absent key."""

    def _check(self, reader, accepted: set[str]) -> None:
        for name, value in _SAMPLES.items():
            with self.subTest(reader=reader.__name__, value=name):
                expected = value if name in accepted else _MISSING
                self.assertIs(reader({"key": value}, "key", _MISSING), expected)
        with self.subTest(reader=reader.__name__, value="absent"):
            self.assertIs(reader({}, "key", _MISSING), _MISSING)

    def test_str_field_accepts_strings_only(self):
        self._check(str_field, {"string", "empty string", "numeric string"})

    def test_number_field_accepts_int_and_float_but_not_bool_or_numeric_strings(self):
        self._check(number_field, {"int", "float"})

    def test_object_field_accepts_objects_only(self):
        self._check(object_field, {"object"})

    def test_list_field_accepts_arrays_only(self):
        self._check(list_field, {"array", "string array", "tuple"})

    def test_str_list_field_accepts_arrays_of_strings_only(self):
        self._check(str_list_field, {"string array", "tuple"})
        self.assertEqual(str_list_field({"key": []}, "key", _MISSING), [])

    def test_defaults_match_the_absent_key_defaults_callers_used(self):
        self.assertEqual(str_field({}, "key"), "")
        self.assertEqual(number_field({}, "key"), 0)
        self.assertIsNone(object_field({}, "key"))
        self.assertIsNone(list_field({}, "key"))
        self.assertIsNone(str_list_field({}, "key"))

    def test_non_object_data_still_raises(self):
        # require_object_event_data alone decides which sessions are refused,
        # so the readers must fail on non-object data where dict.get did.
        for data in (None, ["key"], "key", 42, True):
            for reader in (str_field, number_field, object_field, list_field, str_list_field):
                with self.subTest(data=data, reader=reader.__name__):
                    with self.assertRaises(AttributeError):
                        reader(data, "key", _MISSING)


# The arguments GitHub Copilot CLI 1.0.112 sent for an apply_patch call.
_PATCH = (
    "*** Begin Patch\n*** Add File: notes/hello.txt\n+hi\n*** Delete File: README.md\n"
    "*** Add File: README.md\n+demo\n*** End Patch\n"
)


def _tool_call(data) -> TraceEvent:
    return TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1.0, data=data)


class TestToolArguments(unittest.TestCase):
    """tool_arguments decodes the stored arguments and keeps the text stored."""

    def test_objects_serialized_objects_and_text(self):
        from agent_trace.event_data import tool_arguments

        args = {"path": "/app/a.py"}
        cases = (
            ("object", {"arguments": args}, (args, None)),
            ("JSON text", {"arguments": json.dumps(args)}, (args, json.dumps(args))),
            ("Python literal", {"arguments": repr(args)}, (args, repr(args))),
            ("patch text", {"arguments": _PATCH}, ({}, _PATCH)),
            ("tool_input object", {"tool_input": args}, (args, None)),
            ("tool_input JSON text", {"tool_input": json.dumps(args)}, (args, json.dumps(args))),
            ("patch text, then a tool_input object", {"arguments": _PATCH, "tool_input": args}, (args, _PATCH)),
            ("array text", {"arguments": "[1]"}, ({}, "[1]")),
            ("number", {"arguments": 42}, ({}, None)),
            ("absent", {}, ({}, None)),
        )
        for label, data, expected in cases:
            with self.subTest(label):
                self.assertEqual(tool_arguments(_tool_call({"tool_name": "t", **data})), expected)

    def test_data_that_is_not_an_object(self):
        from agent_trace.event_data import tool_arguments

        for data in ("text", 42, None, ["arguments"]):
            with self.subTest(data=data):
                self.assertEqual(tool_arguments(_tool_call(data)), ({}, None))

    def test_over_the_limit_only_json_text_is_decoded(self):
        from agent_trace.event_data import MAX_ARGUMENT_CHARS, tool_arguments

        args = {"path": "/app/a.py", "content": "x" * MAX_ARGUMENT_CHARS}
        text = json.dumps(args)
        self.assertEqual(tool_arguments(_tool_call({"arguments": text})), (args, text))
        literal = repr(args)
        self.assertTrue(literal.startswith("{'path': "), literal[:20])
        self.assertEqual(tool_arguments(_tool_call({"arguments": literal})), ({}, literal))


class TestPatchPaths(unittest.TestCase):
    """patch_paths reads the path on each patch marker line, once each."""

    def test_marker_lines(self):
        from agent_trace.event_data import patch_paths

        cases = (
            ("captured Copilot patch", _PATCH, ["notes/hello.txt", "README.md"]),
            (
                "move",
                "*** Begin Patch\n*** Update File: src/old.env\n*** Move to: config/new.env\n"
                "@@\n-a\n+b\n*** End Patch\n",
                ["src/old.env", "config/new.env"],
            ),
            ("CRLF", "*** Begin Patch\r\n*** Add File: a.py\r\n+x\r\n*** End Patch\r\n", ["a.py"]),
            ("no Begin Patch", "*** Update File: a.py\n@@\n-a\n+b\n", ["a.py"]),
            ("trailing spaces", "*** Add File: a.py  \n", ["a.py"]),
            ("space in the path", "*** Add File: docs/my notes.md\n", ["docs/my notes.md"]),
        )
        for label, text, expected in cases:
            with self.subTest(label):
                self.assertEqual(patch_paths(text), expected)

    def test_content_and_malformed_lines_name_no_path(self):
        from agent_trace.event_data import patch_paths

        for text in (
            "-*** Add File: a.py",
            "+*** Add File: a.py",
            " *** Delete File: a.py",
            "@@ *** Move to: a.py",
            "  *** Update File: a.py",
            "*** Add File: ",
            "*** Add File:a.py",
            "*** End Patch",
            "",
        ):
            with self.subTest(text=text):
                self.assertEqual(patch_paths(text), [])


_TWO_FILE_PATCH = (
    "*** Begin Patch\n*** Update File: src/app.py\n@@\n-a\n+b\n"
    "*** Add File: src/new.py\n+x\n*** End Patch\n"
)


class TestPatchShapes(unittest.TestCase):
    """edited_paths and patch_targets read every recorded patch shape."""

    def test_each_shape_edits_every_file_the_patch_names(self):
        from agent_trace.event_data import edited_paths, patch_targets

        cases = (
            ("apply_patch command string", "apply_patch", {"arguments": {"command": _TWO_FILE_PATCH}}),
            ("apply_patch patch text", "apply_patch", {"arguments": _TWO_FILE_PATCH}),
            ("apply_patch command list", "apply_patch",
             {"arguments": {"command": ["apply_patch", _TWO_FILE_PATCH]}}),
            ("apply_patch patchText", "apply_patch", {"arguments": {"patchText": _TWO_FILE_PATCH}}),
            ("OpenCode patch tool", "patch", {"arguments": {"patchText": _TWO_FILE_PATCH}}),
            ("patch tool with patch text", "patch", {"arguments": _TWO_FILE_PATCH}),
        )
        for label, tool_name, data in cases:
            event = _tool_call({"tool_name": tool_name, **data})
            with self.subTest(label):
                self.assertEqual(edited_paths(event), ["src/app.py", "src/new.py"])
                self.assertEqual(patch_targets(event), ["src/app.py", "src/new.py"])

    def test_a_list_item_that_is_not_a_string_is_skipped(self):
        from agent_trace.event_data import edited_paths, patch_texts

        args = {"command": ["apply_patch", 7, None, {"x": 1}, ["nested"], _TWO_FILE_PATCH]}
        event = _tool_call({"tool_name": "apply_patch", "arguments": args})
        self.assertEqual(edited_paths(event), ["src/app.py", "src/new.py"])
        self.assertEqual(list(patch_texts(args)), ["apply_patch", _TWO_FILE_PATCH])

    def test_patch_texts_reads_each_key_in_order(self):
        from agent_trace.event_data import patch_texts

        args = {
            "patchText": "d", "patch": ["c"], "input": "b", "command": ["a", 1],
            "content": "not patch text",
        }
        self.assertEqual(list(patch_texts(args)), ["a", "b", "c", "d"])
        self.assertEqual(list(patch_texts({"command": 5, "patchText": {"x": "y"}})), [])

    def test_a_patch_call_with_only_a_path_edits_that_path(self):
        from agent_trace.event_data import edited_paths

        event = _tool_call({"tool_name": "patch", "arguments": {"filePath": "src/app.py"}})
        self.assertEqual(edited_paths(event), ["src/app.py"])

    def test_event_paths_names_every_file_in_each_patch_shape(self):
        # Checks that read reads as well as edits, such as watch's file_path
        # matches rule, see each file a patch names, both ends of a move too.
        from agent_trace.event_data import event_paths

        move = "*** Begin Patch\n*** Update File: src/old.py\n*** Move to: src/new.py\n@@\n-a\n+b\n*** End Patch\n"
        cases = (
            ("whole arguments", "apply_patch", move),
            ("command string", "apply_patch", {"command": move}),
            ("command list", "apply_patch", {"command": ["apply_patch", move]}),
            ("apply_patch patchText", "apply_patch", {"patchText": move}),
            ("OpenCode patch tool", "patch", {"patchText": move}),
            ("tool name in another case", "Apply_Patch", {"command": move}),
        )
        for label, tool_name, arguments in cases:
            event = _tool_call({"tool_name": tool_name, "arguments": arguments})
            with self.subTest(label):
                self.assertEqual(event_paths(event), ["src/old.py", "src/new.py"])

    def test_event_paths_names_path_arguments_then_patch_files_then_changes(self):
        from agent_trace.event_data import event_paths

        arguments = {
            "path": "a.py", "command": ["apply_patch", _TWO_FILE_PATCH],
            "changes": {"b.py": {"update": {"move_path": "c.py"}}},
        }
        event = _tool_call({"tool_name": "apply_patch", "arguments": arguments})
        self.assertEqual(event_paths(event), ["a.py", "src/app.py", "src/new.py", "b.py", "c.py"])

    def test_a_list_command_names_patch_files_only_for_a_patch_tool(self):
        from agent_trace.event_data import edited_paths, event_paths

        arguments = {"command": ["apply_patch", _TWO_FILE_PATCH], "patchText": _TWO_FILE_PATCH}
        patch = _tool_call({"tool_name": "apply_patch", "arguments": arguments})
        self.assertEqual(event_paths(patch), ["src/app.py", "src/new.py"])
        for tool_name in ("bash", "shell", "exec_command", "Write", "read"):
            event = _tool_call({"tool_name": tool_name, "arguments": arguments})
            with self.subTest(tool_name=tool_name):
                self.assertEqual(event_paths(event), [])
                self.assertEqual(edited_paths(event), [])

    def test_edited_paths_takes_the_tool_name_to_use(self):
        # Callers that read the tool name from another field, such as "tool",
        # pass it in.
        from agent_trace.event_data import edited_paths

        event = _tool_call({"tool": "patch", "arguments": {"patchText": _TWO_FILE_PATCH}})
        self.assertEqual(edited_paths(event), [])
        self.assertEqual(edited_paths(event, "patch"), ["src/app.py", "src/new.py"])
        self.assertEqual(edited_paths(event, "bash"), [])
        write = _tool_call({"tool": "write", "arguments": {"file_path": "a.py"}})
        self.assertEqual(edited_paths(write, "write"), ["a.py"])


class TestChangePaths(unittest.TestCase):
    """change_paths reads both Codex change shapes, including move targets."""

    def test_rollout_mapping_and_app_server_list(self):
        from agent_trace.event_data import change_paths

        cases = (
            ({"a.py": {"add": {}}, "b.py": {"update": {"move_path": "c.py"}}},
             ["a.py", "b.py", "c.py"]),
            ([{"path": "a.py", "kind": {"type": "update", "move_path": "d.py"}},
              {"path": "a.py"}, "x", {"path": 3}],
             ["a.py", "d.py"]),
        )
        for changes, expected in cases:
            with self.subTest(changes=changes):
                self.assertEqual(change_paths(changes), expected)

    def test_other_values_name_no_path(self):
        from agent_trace.event_data import change_paths

        for changes in (None, 5, True, "a.py", {}, [], {"": {}}):
            with self.subTest(changes=changes):
                self.assertEqual(change_paths(changes), [])


_EDITOR_NAMES = (
    "str_replace_editor", "Str_Replace_Editor", " STR_REPLACE_EDITOR ",
    "str_replace_based_edit_tool", "Str_Replace_Based_Edit_Tool",
    "mcp__editor__str_replace_editor", "MCP__Editor__Str_Replace_Based_Edit_Tool",
    "mcp__a__b__str_replace_editor",
)


class TestEditorAccess(unittest.TestCase):
    """editor_access reads a text editor call's command: view reads, the rest write."""

    def test_each_command_of_each_editor_name(self):
        from agent_trace.event_data import editor_access

        commands = (
            ("view", "read"), ("create", "write"), ("str_replace", "write"),
            ("insert", "write"), ("undo_edit", "write"),
        )
        for name in _EDITOR_NAMES:
            for command, expected in commands:
                with self.subTest(name=name, command=command):
                    event = _tool_call({"tool_name": name, "arguments": {"command": command, "path": "a.py"}})
                    self.assertEqual(editor_access(event), expected)

    def test_a_view_of_a_directory_is_a_read(self):
        from agent_trace.event_data import editor_access

        for path in ("src", "src/", "/work/repo"):
            with self.subTest(path=path):
                event = _tool_call({"tool_name": "str_replace_editor",
                                    "arguments": {"command": "view", "path": path}})
                self.assertEqual(editor_access(event), "read")

    def test_an_unknown_or_missing_command_is_left_to_the_caller(self):
        from agent_trace.event_data import editor_access

        for arguments in (
            {"command": "View", "path": "a.py"}, {"command": "delete", "path": "a.py"},
            {"command": "rename", "path": "a.py"}, {"command": " view", "path": "a.py"},
            {"command": "", "path": "a.py"}, {"command": None, "path": "a.py"},
            {"command": ["view"], "path": "a.py"}, {"command": {"view": 1}, "path": "a.py"},
            {"path": "a.py"}, {},
        ):
            with self.subTest(arguments=arguments):
                event = _tool_call({"tool_name": "str_replace_editor", "arguments": arguments})
                self.assertEqual(editor_access(event), "")

    def test_stored_argument_shapes(self):
        from agent_trace.event_data import editor_access

        view = {"command": "view", "path": "a.py"}
        create = {"command": "create", "path": "a.py"}
        for data, expected in (
            ({"arguments": json.dumps(view)}, "read"),
            ({"arguments": repr(create)}, "write"),
            ({"tool_input": view}, "read"),
            ({"tool_input": json.dumps(create)}, "write"),
        ):
            with self.subTest(data=data):
                event = _tool_call({"tool_name": "str_replace_editor", **data})
                self.assertEqual(editor_access(event), expected)

    def test_other_tools_and_events_are_left_to_the_caller(self):
        from agent_trace.event_data import editor_access

        # A write command as well as a view: is_editor_view checks the name
        # and the event type again for a view, but not for a write.
        commands = ({"command": "view", "path": "a.py"}, {"command": "create", "path": "a.py"})
        for name in ("view", "Edit", "edit", "str_replace", "create", "bash",
                     "mcp__str_replace_editor", "mcp_x__str_replace_editor", "mcp__x__view",
                     "plugin__str_replace_editor", "my_str_replace_editor",
                     "str_replace_editor_v2", "x__str_replace_editor", "", None, 3):
            for arguments in commands:
                with self.subTest(name=name, arguments=arguments):
                    event = _tool_call({"tool_name": name, "arguments": arguments})
                    self.assertEqual(editor_access(event), "")
        for kind in (EventType.FILE_READ, EventType.FILE_WRITE, EventType.TOOL_RESULT):
            for arguments in commands:
                with self.subTest(kind=kind, arguments=arguments):
                    event = TraceEvent(event_type=kind, timestamp=1.0,
                                       data={"tool_name": "str_replace_editor", "arguments": arguments})
                    self.assertEqual(editor_access(event), "")
        for data in ("text", ["str_replace_editor"], None, 4):
            with self.subTest(data=data):
                self.assertEqual(editor_access(_tool_call(data)), "")

    def test_create_file_is_an_edit(self):
        event = _tool_call({"tool_name": "create_file", "arguments": {"path": "a.py", "content": "x"}})
        self.assertTrue(is_edit(event))
        self.assertEqual(edited_paths(event), ["a.py"])

    def test_it_agrees_with_is_editor_view_and_is_edit(self):
        from agent_trace.event_data import editor_access, is_edit, is_editor_view

        commands = ("view", "View", " view", "create", "str_replace", "insert", "undo_edit",
                    "rename", "", None, ["view"])
        for name in ("str_replace_editor", "str_replace_based_edit_tool",
                     "mcp__x__str_replace_editor", "mcp__a__b__str_replace_based_edit_tool"):
            # The name audit and compliance-report classify the call by.
            suffix = name.split("__")[-1]
            for command in commands:
                for data in ({"arguments": {"command": command, "path": "a.py"}},
                             {"tool_input": {"command": command, "path": "a.py"}},
                             {"arguments": json.dumps({"command": command, "path": "a.py"})}):
                    with self.subTest(name=name, command=command, data=data):
                        event = _tool_call({"tool_name": name, **data})
                        access = editor_access(event)
                        self.assertEqual(access == "read", is_editor_view(event, suffix))
                        if access == "write":
                            self.assertTrue(is_edit(event, suffix))

    def test_a_given_tool_name_is_used_instead_of_the_event_field(self):
        from agent_trace.event_data import editor_access

        event = _tool_call({"tool": "str_replace_editor", "arguments": {"command": "view", "path": "a.py"}})
        self.assertEqual(editor_access(event), "")
        self.assertEqual(editor_access(event, "str_replace_editor"), "read")
        self.assertEqual(editor_access(event, "Mcp__x__Str_Replace_Editor"), "read")
        named = _tool_call({"tool_name": "str_replace_editor", "arguments": {"command": "create"}})
        self.assertEqual(editor_access(named, "edit"), "")


if __name__ == "__main__":
    unittest.main()
