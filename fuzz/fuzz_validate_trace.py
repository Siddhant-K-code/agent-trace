"""Fuzz `agent-strace validate` on a trace directory.

Input: meta.json bytes, a NUL byte, then events.ndjson bytes. See
trace_input.py.

The validator reads traces it does not trust, so it must report every
problem as a finding and never raise. Its report must render as JSON and as
text, as `validate --format json` and `validate` print it.

Run: PYTHONPATH=src python fuzz/fuzz_validate_trace.py CORPUS_DIR [libFuzzer flags]
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from pathlib import Path

from trace_input import write_trace

from agent_trace.validation import format_validation_text, validate_trace_directory


def test_one_input(data: bytes) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _, directory = write_trace(Path(tmp), data)
        report = validate_trace_directory(directory, allow_active=len(data) % 2 == 1)
    json.dumps(report.to_dict())
    format_validation_text(report, out=io.StringIO())


def main() -> None:
    import atheris

    atheris.instrument_all()
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
