"""Local feedback log for ``agent-strace mcp --feedback``.

With the flag, the MCP server appends one JSON line per tool call to
``<trace-dir>/mcp-feedback.jsonl``: the time, the tool, whether it returned an
error, the agent's ``telemetry.intent`` if it gave one, and for
``send_feedback`` the feedback text and context. Every value is redacted and
capped before it is written, the file stops growing at 1 MiB, and nothing is
sent anywhere.

``agent-strace mcp feedback`` reads the file back, newest first, and
``--issue-url N`` prints a prefilled GitHub issue URL for entry N.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlencode, quote

from . import __version__
from .fileutil import split_lf_lines
from .inert import inert
from .redact import redact_data, redact_value
from .store import ensure_trace_dir_gitignore

FEEDBACK_FILE = "mcp-feedback.jsonl"
INTENT_MAX = 500
TEXT_MAX = 2000
CONTEXT_TOOL_MAX = 200
FILE_MAX_BYTES = 1024 * 1024

# Blank issues are off in this repo, so the URL opens an issue form and fills
# its fields by id.
ISSUE_FORM_URL = "https://github.com/Siddhant-K-code/agent-trace/issues/new"
ISSUE_TEMPLATE = "feature_request.yml"
ISSUE_FIELD = "problem"
ISSUE_URL_MAX = 8000

_TITLE_MAX = 70
_LIST_ARGUMENTS_MAX = 200


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def stated_intent(arguments: Any) -> str:
    """Return ``telemetry.intent`` from tool call arguments, or ""."""
    if not isinstance(arguments, dict):
        return ""
    telemetry = arguments.get("telemetry")
    intent = telemetry.get("intent") if isinstance(telemetry, dict) else None
    return intent.strip() if isinstance(intent, str) else ""


def build_entry(
    tool: str,
    *,
    is_error: bool,
    intent: str = "",
    feedback: str = "",
    context: dict | None = None,
) -> dict:
    """Return one log line as a dict, redacted and capped.

    Redaction runs before the cap, so a cut never splits a secret into a piece
    the patterns no longer match. ``truncated`` names each field that was cut.
    A ``context.arguments`` object whose JSON is too long is kept as the first
    TEXT_MAX characters of that JSON, as a string.
    """
    truncated: list[str] = []

    def capped(field: str, text: str, limit: int) -> str:
        text = redact_value(text)
        if len(text) > limit:
            truncated.append(field)
            return text[:limit]
        return text

    entry: dict[str, Any] = {"time": _now(), "tool": tool, "is_error": is_error}
    if intent:
        entry["intent"] = capped("intent", intent, INTENT_MAX)
    if feedback:
        entry["feedback"] = capped("feedback", feedback, TEXT_MAX)
    if context:
        kept: dict[str, Any] = {}
        if context.get("tool"):
            kept["tool"] = capped("context.tool", context["tool"], CONTEXT_TOOL_MAX)
        if "arguments" in context:
            try:
                arguments = redact_data(context["arguments"])
                text = json.dumps(arguments, ensure_ascii=False)
            except (RecursionError, ValueError):
                arguments, text = None, ""
                truncated.append("context.arguments")
            if len(text) > TEXT_MAX:
                truncated.append("context.arguments")
                arguments = text[:TEXT_MAX]
            kept["arguments"] = arguments
        if kept:
            entry["context"] = kept
    if truncated:
        entry["truncated"] = truncated
    return entry


class FeedbackLog:
    """Append-only writer for the feedback file. It never raises.

    The first write creates the trace directory and its .gitignore if they are
    missing. When a line would take the file past ``max_bytes``, or a write
    fails, it stops for the rest of the run and says why once on stderr.
    """

    def __init__(self, trace_dir: str | Path, max_bytes: int = FILE_MAX_BYTES) -> None:
        self.trace_dir = Path(trace_dir)
        self.path = self.trace_dir / FEEDBACK_FILE
        self.max_bytes = max_bytes
        self.stopped = ""
        self._prepared = False

    def append(self, entry: dict) -> bool:
        """Write *entry* as one line. Return False if it was not written."""
        if self.stopped:
            return False
        data = (json.dumps(entry) + "\n").encode("utf-8")
        flags = (
            os.O_WRONLY | os.O_APPEND | os.O_CREAT
            | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            if not self._prepared:
                self.trace_dir.mkdir(parents=True, exist_ok=True)
                ensure_trace_dir_gitignore(self.trace_dir)
                self._prepared = True
            descriptor = os.open(self.path, flags, 0o600)
            try:
                if os.fstat(descriptor).st_size + len(data) > self.max_bytes:
                    self._stop(
                        f"{self.path} reached {self.max_bytes // 1024} KiB. "
                        "Not saving more MCP feedback this run. Move or delete the file to start again."
                    )
                    return False
                os.write(descriptor, data)
            finally:
                os.close(descriptor)
        except OSError as exc:
            self._stop(f"cannot write {self.path}: {exc.strerror or exc}. Not saving more MCP feedback this run.")
            return False
        return True

    def _stop(self, reason: str) -> None:
        self.stopped = reason
        sys.stderr.write(f"agent-strace mcp: {inert(reason)}\n")


# ---------------------------------------------------------------------------
# Reading it back
# ---------------------------------------------------------------------------

def read_entries(path: Path) -> tuple[list[dict], int]:
    """Return (entries newest first, count of unreadable lines)."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return [], 0
    entries: list[dict] = []
    skipped = 0
    for line in split_lf_lines(data.decode("utf-8", errors="replace")):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            entry = None
        if isinstance(entry, dict):
            entries.append(entry)
        else:
            skipped += 1
    entries.reverse()
    return entries, skipped


def _text(entry: dict, key: str) -> str:
    value = entry.get(key)
    return value if isinstance(value, str) else ""


def _context(entry: dict) -> dict:
    context = entry.get("context")
    return context if isinstance(context, dict) else {}


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _arguments_text(arguments: Any, indent: int | None = None) -> str:
    """Return context.arguments as text, redacted again."""
    if isinstance(arguments, str):
        return redact_value(arguments)
    try:
        return json.dumps(redact_data(arguments), indent=indent, ensure_ascii=False)
    except (RecursionError, ValueError):
        return "(not shown: nested too deeply)"


def format_entries(entries: list[dict], path: Path, out: TextIO = sys.stdout) -> None:
    """Write the entries as text. Recorded text goes through inert()."""
    w = out.write
    if not entries:
        w(f"No MCP feedback in {inert(path)}. Start the server with "
          "`agent-strace mcp --feedback` to save it.\n")
        return
    w(f"MCP feedback in {inert(path)}, newest first:\n\n")
    for number, entry in enumerate(entries, 1):
        flag = "  error" if entry.get("is_error") is True else ""
        w(f"{number:>3}  {inert(_text(entry, 'time'))}  {inert(_text(entry, 'tool'))}{flag}\n")
        feedback = _text(entry, "feedback")
        if feedback:
            w(f"     Feedback: {inert(_one_line(feedback))}\n")
        context = _context(entry)
        about = context.get("tool") if isinstance(context.get("tool"), str) else ""
        if "arguments" in context:
            shown = _arguments_text(context["arguments"])
            if len(shown) > _LIST_ARGUMENTS_MAX:
                shown = shown[:_LIST_ARGUMENTS_MAX] + "..."
            about = f"{about} {shown}".strip()
        if about:
            w(f"     About: {inert(_one_line(about))}\n")
        intent = _text(entry, "intent")
        if intent:
            w(f"     Intent: {inert(_one_line(intent))}\n")
    w("\nRun agent-strace mcp feedback --issue-url N to print a prefilled GitHub issue for entry N.\n")


def _issue_title(entry: dict) -> str:
    summary = _one_line(_text(entry, "feedback")) or f"{_text(entry, 'tool') or 'tool'} call"
    # Redact before the cut. A cut token no longer matches its pattern.
    summary = redact_value(summary)
    if len(summary) > _TITLE_MAX:
        summary = summary[:_TITLE_MAX].rstrip() + "..."
    return f"[Feature]: MCP feedback: {summary}"


def _issue_body(entry: dict) -> str:
    lines = [f"An agent reported this through `agent-strace mcp --feedback` (agent-strace {__version__})."]
    feedback = _text(entry, "feedback")
    if feedback:
        lines += ["", "**Feedback**", "", feedback]
    context = _context(entry)
    tool = context.get("tool") if isinstance(context.get("tool"), str) else ""
    if tool or "arguments" in context:
        lines += ["", "**About**", ""]
        if tool:
            lines.append(f"Tool: `{tool}`")
        if "arguments" in context:
            lines += ["", "```json", _arguments_text(context["arguments"], indent=2), "```"]
    intent = _text(entry, "intent")
    if intent:
        lines += ["", f"**Intent:** {intent}"]
    call = f"`{_text(entry, 'tool')}`"
    if entry.get("is_error") is True:
        call += ", which returned an error"
    when = _text(entry, "time")
    lines += ["", f"**Call:** {call}" + (f" at {when}" if when else "")]
    return "\n".join(lines)


def _form_url(title: str, body: str) -> str:
    query = urlencode(
        {"template": ISSUE_TEMPLATE, "title": title, ISSUE_FIELD: body}, quote_via=quote,
    )
    return f"{ISSUE_FORM_URL}?{query}"


def issue_url(entry: dict) -> str:
    """Return a prefilled issue form URL for *entry*, at most ISSUE_URL_MAX long.

    The text is redacted again here, in case the file was edited or the
    patterns have grown since it was written. A body too long for the URL is
    cut and says so.
    """
    title = _issue_title(entry)
    body = redact_value(_issue_body(entry))
    url = _form_url(title, body)
    if len(url) <= ISSUE_URL_MAX:
        return url
    note = "\n\n(Cut to fit in a URL. `agent-strace mcp feedback --format json` shows the whole entry.)"

    def cut(length: int) -> str:
        kept = body[:length]
        if kept.count("```") % 2:
            kept += "\n```"
        return kept + note

    low, high = 0, len(body)
    while low < high:
        middle = (low + high + 1) // 2
        if len(_form_url(title, cut(middle))) <= ISSUE_URL_MAX:
            low = middle
        else:
            high = middle - 1
    return _form_url(title, cut(low))


def cmd_mcp_feedback(args: argparse.Namespace) -> int:
    path = Path(args.trace_dir) / FEEDBACK_FILE
    try:
        entries, skipped = read_entries(path)
    except OSError as exc:
        sys.stderr.write(f"agent-strace: cannot read {inert(path)}: {inert(exc.strerror or exc)}\n")
        return 1
    if skipped:
        sys.stderr.write(f"agent-strace: skipped {skipped} unreadable line(s) in {inert(path)}\n")

    number = getattr(args, "issue_url", None)
    if number is not None:
        if not 1 <= number <= len(entries):
            sys.stderr.write(
                f"agent-strace: no entry {number}. `agent-strace mcp feedback` lists {len(entries)}.\n"
            )
            return 1
        sys.stdout.write(issue_url(entries[number - 1]) + "\n")
        return 0

    if getattr(args, "format", "text") == "json":
        numbered = [
            {"number": n, **{k: v for k, v in entry.items() if k != "number"}}
            for n, entry in enumerate(entries, 1)
        ]
        sys.stdout.write(json.dumps(numbered, indent=2) + "\n")
        return 0
    format_entries(entries, path, out=sys.stdout)
    return 0
