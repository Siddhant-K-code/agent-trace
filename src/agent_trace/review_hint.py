"""Point the reader of a replay or an explanation at ``agent-strace review``.

Returning installs mostly run ``replay`` and ``explain`` and rarely run
``review``. When the session ran on a git branch or commit, ``replay`` and
``explain`` end with one line that names the review command for it. The
dashboard session page and the VS Code session view show the same line.

The line goes to stderr, and only when stdout and stderr are both terminals,
so piped and redirected output never changes.
"""

from __future__ import annotations

import shlex
import sys
from typing import TextIO

from .inert import inert
from .models import usable_object, usable_text
from .store import TraceStore, default_trace_dir

REVIEW_HINT = "Review what this session proved before you open a PR:"


def session_has_git_context(attribution: object) -> bool:
    """Return whether the session's attribution names a git branch or commit.

    A detached HEAD records the branch as ``HEAD``, which names no branch.
    """
    attribution = usable_object(attribution)
    branch = usable_text(attribution.get("git_branch")).strip()
    commit = usable_text(attribution.get("git_commit")).strip()
    return bool(commit) or (bool(branch) and branch != "HEAD")


def review_command(session_id: str, trace_dir: str | None = None) -> str:
    """Return the ``agent-strace review`` command line for one session.

    ``--trace-dir`` is added only when *trace_dir* is not the default store.
    """
    argv = ["agent-strace"]
    if trace_dir is not None and str(trace_dir) != default_trace_dir():
        argv += ["--trace-dir", str(trace_dir)]
    argv += ["review", session_id]
    return shlex.join(argv)


def session_review_hint(
    attribution: object, session_id: str, trace_dir: str | None = None
) -> dict[str, str] | None:
    """Return the hint text and command, or None for a session without git context."""
    if not session_has_git_context(attribution):
        return None
    return {"text": REVIEW_HINT, "command": review_command(session_id, trace_dir)}


def _is_tty(stream: object) -> bool:
    try:
        return stream is not None and stream.isatty() is True  # type: ignore[attr-defined]
    except Exception:
        return False


def maybe_print_review_hint(
    store: TraceStore,
    session_id: str,
    trace_dir: str | None = None,
    *,
    output_stream: TextIO | None = None,
    stdout: TextIO | None = None,
) -> bool:
    """Write the review hint on stderr after replay or explain. Never raises."""
    try:
        output_stream = output_stream if output_stream is not None else sys.stderr
        stdout = stdout if stdout is not None else sys.stdout
        if not (_is_tty(stdout) and _is_tty(output_stream)):
            return False
        hint = session_review_hint(
            store.load_meta(session_id).attribution, session_id, trace_dir
        )
        if hint is None:
            return False
        # Keep the command's own output above the hint.
        stdout.flush()
        output_stream.write(f"{hint['text']} {inert(hint['command'])}\n")
        output_stream.flush()
        return True
    except Exception:
        return False
