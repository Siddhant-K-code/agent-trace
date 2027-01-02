"""Tool calls that write a file, for tests of the commands that count writes.

lint's no-output rule, compaction's modified files, the team report and
oncall each once kept their own list of write tools, and each missed some of
these calls. The tests of each command, and of agent_trace.file_writes, use
them.
"""


def patch_text(*sections: tuple[str, str]) -> str:
    """An apply_patch text with one (kind, path) section each, such as ("Update", "a.py")."""
    body = "".join(f"*** {kind} File: {path}\n@@\n-a\n+b\n" for kind, path in sections)
    return f"*** Begin Patch\n{body}*** End Patch\n"


def listed_write_calls(path: str) -> list[tuple[str, dict]]:
    """Calls that write *path*: apply_patch, the text editor, write_file and
    NotebookEdit, each plain, in mixed case and after an MCP prefix, and
    Amp's edit_file and create_file as its hook records them, as (tool name,
    arguments)."""
    patch = patch_text(("Update", path))
    return [
        ("apply_patch", {"command": patch}),
        ("Apply_Patch", {"input": patch}),
        ("mcp__codex__apply_patch", {"command": patch}),
        ("str_replace_editor", {"command": "create", "path": path, "file_text": "x"}),
        ("STR_REPLACE_EDITOR", {"command": "insert", "path": path, "insert_line": 1, "new_str": "x"}),
        ("mcp__editor__str_replace_editor", {"command": "str_replace", "path": path, "old_str": "a",
                                             "new_str": "b"}),
        ("mcp__editor__Str_Replace_Based_Edit_Tool", {"command": "undo_edit", "path": path}),
        ("write_file", {"file_path": path, "content": "x"}),
        ("Write_File", {"path": path, "content": "x"}),
        ("mcp__filesystem__write_file", {"path": path, "content": "x"}),
        ("NotebookEdit", {"notebook_path": path, "new_source": "x"}),
        ("NOTEBOOKEDIT", {"notebook_path": path, "new_source": "x"}),
        ("mcp__jupyter__NotebookEdit", {"notebook_path": path, "new_source": "x"}),
        ("edit_file", {"path": path, "old_str": "a", "new_str": "b"}),
        ("create_file", {"path": path, "content": "x"}),
    ]
