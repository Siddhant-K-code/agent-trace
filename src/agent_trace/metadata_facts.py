"""Optional, fixed Boolean annotations computed before metadata omission."""

from __future__ import annotations

from .read_context import OUTPUT_CHARS_KEY

_SHELL_TOOLS = frozenset({
    "bash", "shell", "shell_command", "mac_shell", "execute_command",
    "exec_command", "terminal", "run_command",
})
_MAX_COMMAND = 4096


def _test_command(data: dict) -> bool:
    tool = data.get("tool_name")
    if not isinstance(tool, str) or tool.lower() not in _SHELL_TOOLS:
        return False
    args = data.get("arguments")
    if not isinstance(args, dict):
        args = data.get("tool_input")
    args = args if isinstance(args, dict) else {}
    command = args.get("command") or args.get("cmd") or data.get("command")
    if not isinstance(command, str) or not 0 < len(command) <= _MAX_COMMAND:
        return False

    # Use review's recognizer on simple commands only. Strip the executable
    # path here, before the metadata transform discards the command.
    from .review import is_test_argv
    from .shell_split import has_quoted_operator, is_literal_word, simple_commands

    if has_quoted_operator(command):
        return False
    for words, _separator in simple_commands(command) or ():
        # Never turn an assignment like BIN=/path/to/pytest into an invocation.
        executable = words[0]
        if executable.startswith("/") and is_literal_word(executable):
            executable = executable.rsplit("/", 1)[-1]
        if is_test_argv([executable, *words[1:]]):
            return True
    return False


def annotate_metadata(setting: str, event_type: str, original: dict, sent: dict) -> None:
    """Add only the selected facts, never a command, output or free-form label.

    An unknown option disables the entire selection. Never overwrite an
    existing field or turn missing evidence into an explicit negative.
    """
    selected = {part.strip() for part in setting.split(",")}
    if not selected <= {"tests", "truncation"}:
        return
    if event_type == "tool_call" and "tests" in selected and "is_test" not in original:
        if _test_command(original):
            sent["is_test"] = True
    if event_type == "tool_result" and "truncation" in selected and "output_truncated" not in original:
        # Hooks record the original character count on a cut. A literal
        # suffix in untrusted output alone isn't evidence of a cut.
        size = original.get(OUTPUT_CHARS_KEY)
        result = original.get("result")
        if (type(size) is int and isinstance(result, str) and size > len(result)
                and result.endswith("... (truncated)")):
            sent["output_truncated"] = True
