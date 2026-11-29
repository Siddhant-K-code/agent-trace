"""Fuzz secret redaction.

Secrets reach a trace inside prompts, tool arguments and tool output, next to
text an agent or a tool controls. Whatever surrounds a secret, redaction must
remove it, and the string and the JSON redactors must agree.

Input: any bytes, read as UTF-8 text (bytes that are not UTF-8 become lone
surrogates, as a JSON string escape can give).

Run: PYTHONPATH=src python fuzz/fuzz_redact.py CORPUS_DIR [libFuzzer flags]
"""

from __future__ import annotations

import json
import re
import sys

from agent_trace.redact import redact_data, redact_value, redaction_marker

# Fake secrets in formats the redactor knows. Each input gets one of them.
CANARIES = (
    "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijkl",
    "AKIAIOSFODNN7EXAMPLE",
    "xoxb-fake-test-token-value",
    "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWX",
)
SENSITIVE = redaction_marker("sensitive")
# redact_data keeps a policy digest of this shape under one schema. It is
# not a secret.
POLICY_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# redact_data recurses, so the store and the hooks never give it data this deep.
MAX_DEPTH = 100


def _too_deep(value: object) -> bool:
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if depth > MAX_DEPTH:
                return True
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)
    return False


def _string_values(value: object):
    """Yield every string in ``value`` that is not a key."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def test_one_input(data: bytes) -> None:
    text = data.decode("utf-8", "surrogateescape")
    canary = CANARIES[len(data) % len(CANARIES)]

    redacted = redact_value(text)
    if not isinstance(redacted, str):
        raise AssertionError("redact_value did not return a string")
    if redact_data(text) != redacted:
        raise AssertionError("redact_data and redact_value disagree on a string")
    if canary not in text and canary in redact_value(f"{text} {canary} {text}"):
        raise AssertionError("a secret survived redaction")

    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return
    if _too_deep(parsed):
        return
    for value in _string_values(redact_data({"password": parsed})):
        if value != SENSITIVE and not POLICY_DIGEST.fullmatch(value):
            raise AssertionError("a string under a sensitive key survived redaction")
    if canary not in json.dumps(parsed):
        redacted_data = redact_data({"note": canary, "nested": parsed})
        if canary in json.dumps(redacted_data):
            raise AssertionError("a secret survived redaction next to JSON data")


def main() -> None:
    import atheris

    atheris.instrument_all()
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
