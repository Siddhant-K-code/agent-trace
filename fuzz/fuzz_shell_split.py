"""Fuzz the shell command parser that hooks run on an agent's Bash commands.

An agent writes these commands, and text it read can steer them, so the
parser must return its documented types for any text, never raise, and
never hang. libFuzzer's -timeout flag reports a slow input.

Input: any bytes, read as UTF-8 text (bytes that are not UTF-8 become lone
surrogates, as a JSON string escape can give).

Run: PYTHONPATH=src python fuzz/fuzz_shell_split.py CORPUS_DIR [libFuzzer flags]
"""

from __future__ import annotations

import sys

from agent_trace.shell_split import (
    command_segments,
    read_targets,
    split_tokens,
    strip_comments,
    strip_heredocs,
    write_targets,
)


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def test_one_input(data: bytes) -> None:
    command = data.decode("utf-8", "surrogateescape")
    tokens, parsed = split_tokens(command)
    if not _strings(tokens) or not isinstance(parsed, bool):
        raise AssertionError("split_tokens returned the wrong types")
    if not all(_strings(segment) and segment for segment in command_segments(command)):
        raise AssertionError("command_segments returned an empty or non-string segment")
    if not _strings(write_targets(command)) or not _strings(read_targets(command)):
        raise AssertionError("a target list holds something other than strings")
    if not isinstance(strip_heredocs(command), str):
        raise AssertionError("strip_heredocs did not return a string")
    if not isinstance(strip_comments(command), str):
        raise AssertionError("strip_comments did not return a string")


def main() -> None:
    import atheris

    atheris.instrument_all()
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
