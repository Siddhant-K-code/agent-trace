"""External evidence signals for ``health`` and ``review``.

Reads evidence that other tools captured and reports one signal per item, with
a source, a status, and a confidence:

- Entire checkpoints: the ``Entire-Checkpoint`` commit trailer and the local
  checkpoint store, including a trailer whose checkpoint is not pushed.
- Copilot cloud agent: the ``Agent-Logs-Url`` commit trailer, and commits the
  agent authored or co-authored when no trailer is present.
- Claude Code sessions: the ``Claude-Session`` commit trailer.
- Amp threads: the ``Amp-Thread-ID`` commit trailer.
- Declared assistance: ``Assisted-by``, ``Generated-by`` and ``Made-with``
  trailers, ``Co-authored-by`` lines that name a known agent (including
  aider's ``aider@aider.chat`` and VS Code's ``copilot@github.com``, which is
  low confidence), Google Jules as author or committer, and aider's
  `` (aider)`` name suffix (low confidence). They show an agent took part,
  never what evidence exists, and their absence never shows that no agent did.
- Claude Code OpenTelemetry: an exported logs file, including ``safety_event``.
- Line attribution: git-ai notes (``refs/notes/ai``) on the commits in the
  range, and Agent Trace records. See ``line_attribution``.

Statuses are ``present``, ``missing``, ``unpushed``, and ``inconclusive``.
Signals are facts. They never change an evidence-health status, a review
finding, the review threshold, or an exit code. A trailer alone never shows
that evidence is complete.

Everything is local: ``git`` reads of this clone and the given file. No
network. The output never contains prompt text, command strings, or tool
input; it reports counts, fixed labels, checkpoint IDs, and session links.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, NamedTuple, Sequence

from .fileutil import split_lf_lines

SIGNAL_STATUSES = ("present", "missing", "unpushed", "inconclusive")
SIGNAL_CONFIDENCES = ("low", "medium", "high")

SOURCE_ENTIRE = "entire_checkpoint"
SOURCE_COPILOT = "copilot_agent_logs"
SOURCE_CLAUDE_OTEL = "claude_code_otel"
SOURCE_COMMITS = "commit_trailers"
SOURCE_CLAUDE_SESSION = "claude_session"
SOURCE_AMP_THREAD = "amp_thread"
SOURCE_ASSISTED_BY = "assisted_by"
SOURCE_GENERATED_BY = "generated_by"
SOURCE_AGENT_COAUTHOR = "agent_coauthor"
SOURCE_MADE_WITH = "made_with"
SOURCE_AGENT_AUTHOR = "agent_author"
SOURCE_AIDER_NAME = "aider_name"
SOURCE_GIT_AI = "git_ai_notes"
SOURCE_AGENT_TRACE = "agent_trace_records"
SOURCE_LABELS = {
    SOURCE_ENTIRE: "Entire checkpoint",
    SOURCE_COPILOT: "Copilot agent logs",
    SOURCE_CLAUDE_OTEL: "Claude Code OTel",
    SOURCE_COMMITS: "Commit trailers",
    SOURCE_CLAUDE_SESSION: "Claude Code session",
    SOURCE_AMP_THREAD: "Amp thread",
    SOURCE_ASSISTED_BY: "Assisted-by trailer",
    SOURCE_GENERATED_BY: "Generated-by trailer",
    SOURCE_AGENT_COAUTHOR: "Agent co-author",
    SOURCE_MADE_WITH: "Made-with trailer",
    SOURCE_AGENT_AUTHOR: "Agent author",
    SOURCE_AIDER_NAME: "aider name suffix",
    SOURCE_GIT_AI: "git-ai notes",
    SOURCE_AGENT_TRACE: "Agent Trace records",
}

AGENT_CLAUDE_CODE = "claude_code"
AGENT_CODEX = "codex"
AGENT_CURSOR = "cursor"
AGENT_COPILOT = "copilot"
AGENT_COPILOT_CLOUD = "copilot_cloud_agent"
AGENT_JULES = "jules"
AGENT_AIDER = "aider"
AGENT_NAMES = {
    AGENT_CLAUDE_CODE: "Claude Code",
    AGENT_CODEX: "OpenAI Codex",
    AGENT_CURSOR: "Cursor",
    AGENT_COPILOT: "GitHub Copilot",
    AGENT_COPILOT_CLOUD: "Copilot cloud agent",
    AGENT_JULES: "Google Jules",
    AGENT_AIDER: "aider",
}
# The fixed address each agent writes in its default co-author line. Claude
# Code puts the model in the name, such as "Claude Opus 4.5"; the address is
# what identifies the agent. 223556219 is the GitHub Copilot CLI and app;
# copilot@github.com is VS Code's git.addAICoAuthor line.
AGENT_EMAILS = {
    "noreply@anthropic.com": AGENT_CLAUDE_CODE,
    "noreply@openai.com": AGENT_CODEX,
    "cursoragent@cursor.com": AGENT_CURSOR,
    "223556219+copilot@users.noreply.github.com": AGENT_COPILOT,
    "aider@aider.chat": AGENT_AIDER,
    "copilot@github.com": AGENT_COPILOT,
}
# Co-author lines are medium confidence unless their address is listed here.
AGENT_EMAIL_CONFIDENCE = {"copilot@github.com": "low"}
# Why a low-confidence address is weak, for the signal's detail.
_WEAK_EMAIL_REASONS = {
    "copilot@github.com": (
        "VS Code adds this line through its git.addAICoAuthor setting. VS Code 1.117 "
        "turned it on for inline completions by default, and a bug added it with AI "
        "features turned off (microsoft/vscode#313064), so the line alone does not "
        "show that Copilot wrote part of the change."
    ),
}

NOT_GRADED = "Reported, not graded: never changes a status or the exit code."

MAX_COMMITS = 500
SAFETY_EVENT_MIN_VERSION = (2, 1, 307)

ENTIRE_TRAILER = "Entire-Checkpoint"
COPILOT_TRAILER = "Agent-Logs-Url"
COPILOT_AGENT_NAME = "copilot-swe-agent[bot]"
COPILOT_AGENT_ID = "198982749"
JULES_AGENT_NAME = "google-labs-jules[bot]"
JULES_AGENT_ID = "161369871"
CLAUDE_SESSION_TRAILER = "Claude-Session"
AMP_THREAD_TRAILER = "Amp-Thread-ID"
AMP_THREAD_URL = "https://ampcode.com/threads/"
ASSISTED_BY_TRAILER = "Assisted-by"
GENERATED_BY_TRAILER = "Generated-by"
MADE_WITH_TRAILER = "Made-with"
ENTIRE_REF_PREFIX = "refs/entire/checkpoints/"
ENTIRE_FETCH_REFSPEC = "refs/entire/checkpoints/*:refs/entire/checkpoints/*"
ENTIRE_V1_BRANCH = "entire/checkpoints/v1"
ENTIRE_PUSH_QUEUE = "entire-checkpoint-push-queue.jsonl"
ENTIRE_PUSH_POLICY = os.path.join("entire", "checkpoint-push-policy")
ENTIRE_SETTINGS = (".entire/settings.json", ".entire/settings.local.json")

_RANGE_RE = re.compile(r"^[A-Za-z0-9._/~^@{}+-]{1,256}$")
_LEGACY_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_ULID_RE = re.compile(r"^[0-7][0-9ABCDEFGHJKMNPQRSTVWXYZ]{25}$")
_ENTIRE_LINE_RE = re.compile(
    r"^" + ENTIRE_TRAILER + r":\s*([0-9a-f]{12}|[0-9ABCDEFGHJKMNPQRSTVWXYZ]{26})\s*$"
)
_ENTIRE_ANY_RE = re.compile(r"^\s*(?:[*-]\s+)?" + ENTIRE_TRAILER + r":", re.IGNORECASE)
_TRAILER_LINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*:\s?\S")
_GIT_GENERATED = ("Signed-off-by: ", "(cherry picked from commit ")
_COPILOT_LINE_RE = re.compile(
    r"^\s*(?:[*-]\s+)?" + COPILOT_TRAILER + r":\s*(\S+)\s*$", re.IGNORECASE
)
_COPILOT_URL_RE = re.compile(
    r"^https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
    r"/sessions/[A-Za-z0-9_-]{1,128}/?$"
)
# Greedy groups with the name stripped by the caller keep matching linear in
# the line; a lazy group before ``\s*`` is quadratic on a long space run.
_COAUTHOR_LINE_RE = re.compile(
    r"^\s*(?:[*-]\s+)?Co-authored-by:(.*)<([^<>\s]*)>\s*$", re.IGNORECASE
)
# The agent's GitHub noreply address. Other Copilot identities, such as the
# Copilot App (223556219), have a different numeric ID and do not match.
_COPILOT_AGENT_EMAIL_RE = re.compile(
    r"^" + COPILOT_AGENT_ID + r"\+[A-Za-z0-9-]+(?:\[bot\])?@users\.noreply\.github\.com$",
    re.IGNORECASE,
)
_JULES_AGENT_EMAIL_RE = re.compile(
    r"^" + JULES_AGENT_ID + r"\+[A-Za-z0-9-]+(?:\[bot\])?@users\.noreply\.github\.com$",
    re.IGNORECASE,
)
# aider's --attribute-author and --attribute-committer form, as aider writes
# it. A name is easy to edit, so this stays exact and low confidence.
_AIDER_NAME_RE = re.compile(r"\s\(aider\)$")
_CLAUDE_SESSION_LINE_RE = re.compile(
    r"^\s*(?:[*-]\s+)?" + CLAUDE_SESSION_TRAILER + r":\s*(\S.*)$", re.IGNORECASE
)
_CLAUDE_SESSION_URL_RE = re.compile(r"^https://claude\.ai/code/session_[A-Za-z0-9_-]{1,128}/?$")
_AMP_THREAD_LINE_RE = re.compile(
    r"^\s*(?:[*-]\s+)?" + AMP_THREAD_TRAILER + r":\s*(\S.*)$", re.IGNORECASE
)
_AMP_THREAD_URL_RE = re.compile(
    "^" + re.escape(AMP_THREAD_URL) + r"T-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
)
_ASSISTED_BY_LINE_RE = re.compile(
    r"^\s*(?:[*-]\s+)?" + ASSISTED_BY_TRAILER + r":\s*(\S.*)$", re.IGNORECASE
)
_GENERATED_BY_LINE_RE = re.compile(
    r"^\s*(?:[*-]\s+)?" + GENERATED_BY_TRAILER + r":\s*(\S.*)$", re.IGNORECASE
)
_MADE_WITH_LINE_RE = re.compile(
    r"^\s*(?:[*-]\s+)?" + MADE_WITH_TRAILER + r":\s*(\S.*)$", re.IGNORECASE
)
# The Linux kernel 7.2 form: AGENT_NAME:MODEL_VERSION, then optional tools.
_KERNEL_AGENT_MODEL_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]{0,63}):([A-Za-z0-9][A-Za-z0-9._:-]{0,127})$"
)
_PRINTABLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:+/()\[\],@-]{0,99}$")
_SAFE_URL_RE = re.compile(r"^https://[A-Za-z0-9._~:/?#@!$&'*+,;=%-]{1,512}$")
_LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_VERSION_RE = re.compile(r"^(\d{1,4})\.(\d{1,4})\.(\d{1,6})(?:[-+][0-9A-Za-z.-]{0,32})?$")

_CLAUDE_EVENT_NAMES = frozenset({
    "user_prompt", "assistant_response", "tool_result", "tool_decision",
    "api_request", "api_error", "api_refusal", "api_request_body",
    "api_response_body", "safety_event",
})
_SAFETY_DECISIONS = ("reject", "accept", "sent_back")


class ExternalEvidenceError(ValueError):
    """An external evidence flag is not valid."""


@dataclass(frozen=True)
class ExternalSignal:
    """One piece of evidence another tool captured."""

    source: str
    status: str
    confidence: str
    detail: str
    subject: str = ""
    facts: dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return SOURCE_LABELS[self.source]

    @property
    def shows_agent(self) -> bool:
        """True when the signal shows that an agent took part in the change.

        ``present``, ``unpushed``, and ``inconclusive`` count. Commit trailer
        signals only describe the range (unreadable or empty), a ``read_error``
        signal only says a read failed, and a ``committed_only`` signal only
        says aider committed a change it did not make, so none of them counts.
        """
        if self.status not in ("present", "unpushed", "inconclusive"):
            return False
        return (
            self.source != SOURCE_COMMITS
            and not self.facts.get("read_error")
            and not self.facts.get("committed_only")
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "subject": self.subject or None,
            "status": self.status,
            "confidence": self.confidence,
            "detail": self.detail,
            "facts": self.facts,
        }


@dataclass(frozen=True)
class ExternalEvidence:
    """The signals read for one ``health`` or ``review`` run."""

    commits: str
    otel_logs: str
    signals: tuple[ExternalSignal, ...]
    agent_trace_records: str = ""
    # line_attribution.AttributionSet values, for the review scope comparison.
    attributions: tuple[Any, ...] = ()

    @property
    def shows_agent(self) -> bool:
        """True when at least one signal shows agent involvement."""
        return any(signal.shows_agent for signal in self.signals)

    def to_dict(self) -> dict[str, Any]:
        return {
            "commits": self.commits or None,
            "otel_logs": Path(self.otel_logs).name if self.otel_logs else None,
            "agent_trace_records": (
                Path(self.agent_trace_records).name if self.agent_trace_records else None
            ),
            "graded": False,
            "shows_agent": self.shows_agent,
            "signals": [signal.to_dict() for signal in self.signals],
        }

    def inputs(self, code: Any = None) -> str:
        wrap = code or (lambda text: text)
        parts = []
        if self.commits:
            parts.append(f"commits {wrap(self.commits)}")
        if self.otel_logs:
            parts.append(f"OTel logs {wrap(Path(self.otel_logs).name)}")
        if self.agent_trace_records:
            parts.append(f"Agent Trace records {wrap(Path(self.agent_trace_records).name)}")
        return ", ".join(parts)


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------

def _git(
    args: Sequence[str], cwd: str | Path | None, *, clean_repo: bool = False,
) -> str | None:
    """Run a read-only git command. Return stdout, or None on any failure."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    if clean_repo:
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX"):
            env.pop(key, None)
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def validate_range(value: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ExternalEvidenceError("--commits needs a git revision range, such as origin/main..HEAD")
    if text.startswith("-") or not _RANGE_RE.match(text):
        raise ExternalEvidenceError(
            "--commits must be a plain git revision range, such as origin/main..HEAD"
        )
    return text


class CommitRecord(NamedTuple):
    """One commit as ``read_commit_records`` returns it."""

    sha: str
    author_name: str
    author_email: str
    committer_name: str
    committer_email: str
    message: str


def read_commit_records(rev_range: str, cwd: str | None = None) -> list[CommitRecord] | None:
    """Return each commit in the range with its author and committer, newest
    first, or None. Stops one past ``MAX_COMMITS``."""
    out = _git(
        ["log", f"--max-count={MAX_COMMITS + 1}",
         "--format=%x1e%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%B", rev_range, "--"],
        cwd,
    )
    if out is None:
        return None
    commits: list[CommitRecord] = []
    for chunk in out.split("\x1e"):
        parts = chunk.split("\x1f", 5)
        if len(parts) != 6:
            continue
        sha, *people, message = parts
        commits.append(CommitRecord(sha.strip(), *people, message))
    return commits


def read_commits(
    rev_range: str, cwd: str | None = None
) -> list[tuple[str, str, str, str]] | None:
    """Return ``(sha, author name, author email, message)`` for the range, newest
    first, or None."""
    records = read_commit_records(rev_range, cwd)
    if records is None:
        return None
    return [
        (commit.sha, commit.author_name, commit.author_email, commit.message)
        for commit in records
    ]


# ---------------------------------------------------------------------------
# Trailers
# ---------------------------------------------------------------------------

def final_trailer_block(message: str) -> list[str]:
    """Return the lines of the message's final trailer block, if it has one.

    Follows git's rule as Entire 0.13.1 applies it: the last paragraph, never
    the subject, where every line is a trailer or a continuation, or where a
    git-generated trailer allows up to three other lines per trailer line.
    """
    lines = message.replace("\r\n", "\n").split("\n")
    end = len(lines)
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    start = end
    while start > 0 and lines[start - 1].strip():
        start -= 1
    if start == 0 or start == end:
        return []
    block = lines[start:end]
    trailers = others = 0
    generated = continuable = False
    for line in block:
        if line.startswith(_GIT_GENERATED):
            trailers += 1
            generated = continuable = True
        elif _TRAILER_LINE_RE.match(line):
            trailers += 1
            continuable = True
        elif line[:1] in (" ", "\t") and continuable:
            continue
        else:
            others += 1
            continuable = False
    if trailers == 0:
        return []
    if others and not (generated and others <= 3 * trailers):
        return []
    return block


def is_checkpoint_id(value: str) -> bool:
    return bool(_LEGACY_ID_RE.match(value) or _ULID_RE.match(value))


def entire_checkpoints(message: str) -> tuple[list[str], int]:
    """Return linked checkpoint IDs and the count of unlinked trailer lines.

    Only lines in the final trailer block link a commit. An
    ``Entire-Checkpoint`` line elsewhere, or with an invalid ID, does not.
    """
    linked: list[str] = []
    block_lines = final_trailer_block(message)
    block = set(block_lines)
    for line in block_lines:
        match = _ENTIRE_LINE_RE.match(line)
        if match and is_checkpoint_id(match.group(1)) and match.group(1) not in linked:
            linked.append(match.group(1))
    unlinked = 0
    for line in message.replace("\r\n", "\n").split("\n"):
        if not _ENTIRE_ANY_RE.match(line):
            continue
        match = _ENTIRE_LINE_RE.match(line)
        if line in block and match and is_checkpoint_id(match.group(1)):
            continue
        unlinked += 1
    return linked, unlinked


def copilot_log_urls(message: str) -> list[str]:
    """Return every ``Agent-Logs-Url`` value, including squash-merge bodies."""
    urls: list[str] = []
    for line in message.replace("\r\n", "\n").split("\n"):
        match = _COPILOT_LINE_RE.match(line)
        if match and match.group(1) not in urls:
            urls.append(match.group(1))
    return urls


def is_copilot_agent(name: str, email: str) -> bool:
    """True for the Copilot cloud agent identity: its bot name or noreply ID."""
    return (
        name.strip().lower() == COPILOT_AGENT_NAME
        or bool(_COPILOT_AGENT_EMAIL_RE.match(email.strip()))
    )


def is_jules_agent(name: str, email: str) -> bool:
    """True for the Google Jules identity: its bot name or noreply ID."""
    return (
        name.strip().lower() == JULES_AGENT_NAME
        or bool(_JULES_AGENT_EMAIL_RE.match(email.strip()))
    )


def aider_name(name: str) -> bool:
    """True when a git name ends in aider's `` (aider)`` suffix."""
    return bool(_AIDER_NAME_RE.search(name))


def copilot_agent_coauthored(message: str) -> bool:
    """True when a ``Co-authored-by`` line names the Copilot cloud agent.

    Reads every line, so squash-merge bodies count, as for ``Agent-Logs-Url``.
    """
    for line in message.replace("\r\n", "\n").split("\n"):
        match = _COAUTHOR_LINE_RE.match(line)
        if match and is_copilot_agent(match.group(1), match.group(2)):
            return True
    return False


def _trailer_values(message: str, pattern: re.Pattern[str]) -> list[str]:
    """Return each distinct value of one trailer on any line, whitespace collapsed."""
    values: dict[str, None] = {}
    for line in message.replace("\r\n", "\n").split("\n"):
        match = pattern.match(line)
        if match:
            values.setdefault(" ".join(match.group(1).split()), None)
    return list(values)


def claude_session_urls(message: str) -> list[str]:
    """Return every ``Claude-Session`` value, including squash-merge bodies."""
    return _trailer_values(message, _CLAUDE_SESSION_LINE_RE)


def amp_thread_urls(message: str) -> list[str]:
    """Return every ``Amp-Thread-ID`` value, including squash-merge bodies."""
    return _trailer_values(message, _AMP_THREAD_LINE_RE)


def assisted_by_tools(message: str) -> list[str]:
    """Return the tool each ``Assisted-by`` trailer names, as written.

    Reads every line, as for ``Agent-Logs-Url``. Values are whitespace
    collapsed and not otherwise cleaned: pass one through ``printable_value``
    before printing it.
    """
    return _trailer_values(message, _ASSISTED_BY_LINE_RE)


def generated_by_tools(message: str) -> list[str]:
    """Return the tool each ``Generated-by`` trailer names, as written.

    The ASF's form of ``Assisted-by``, such as ``Generated-by: ChatGPT 4o``.
    Read and returned the same way as ``assisted_by_tools``.
    """
    return _trailer_values(message, _GENERATED_BY_LINE_RE)


def made_with_tools(message: str) -> list[str]:
    """Return the tool each ``Made-with`` trailer names, as written.

    Grok Build (formerly Cursor) adds ``Made-with: Cursor`` to agent commits.
    Read and returned the same way as ``assisted_by_tools``.
    """
    return _trailer_values(message, _MADE_WITH_LINE_RE)


def agent_identity(name: str, email: str) -> str | None:
    """Return the agent label for a known agent identity, or None.

    The Copilot cloud agent and Google Jules match by bot name or noreply ID.
    Other agents match only by the fixed address in ``AGENT_EMAILS``, never
    by name.
    """
    if is_copilot_agent(name, email):
        return AGENT_COPILOT_CLOUD
    if is_jules_agent(name, email):
        return AGENT_JULES
    return AGENT_EMAILS.get(email.strip().lower())


def _agent_coauthor_lines(message: str) -> list[tuple[str, str, str]]:
    """Return distinct ``(agent label, co-author name, address)`` triples, on any line.

    The address is lowercased, and kept only when ``AGENT_EMAIL_CONFIDENCE``
    lists it; otherwise it is ``""``.
    """
    found: dict[tuple[str, str, str], None] = {}
    for line in message.replace("\r\n", "\n").split("\n"):
        match = _COAUTHOR_LINE_RE.match(line)
        if not match:
            continue
        agent = agent_identity(match.group(1), match.group(2))
        if agent:
            email = match.group(2).strip().lower()
            weak = email if email in AGENT_EMAIL_CONFIDENCE else ""
            found.setdefault((agent, " ".join(match.group(1).split()), weak), None)
    return list(found)


def agent_coauthors(message: str) -> list[str]:
    """Return the label of each known agent a ``Co-authored-by`` line names.

    Reads every line, so squash-merge bodies count. Includes the Copilot cloud
    agent, which ``assess_commits`` reports under its own source.
    """
    labels: list[str] = []
    for agent, _, _ in _agent_coauthor_lines(message):
        if agent not in labels:
            labels.append(agent)
    return labels


def printable_value(value: str) -> str:
    """Return a trailer value if it is short plain text, else ``""``."""
    return value if _PRINTABLE_RE.fullmatch(value) else ""


def _assisted_by_facts(value: str) -> dict[str, Any]:
    """Split the kernel ``AGENT:MODEL [TOOL...]`` form; keep any value as written."""
    facts: dict[str, Any] = {"value": value}
    first, *tools = value.split(" ")
    match = _KERNEL_AGENT_MODEL_RE.match(first)
    if match:
        facts.update(agent=match.group(1), model=match.group(2), tools=tools)
    return facts


# ---------------------------------------------------------------------------
# Entire local checkpoint store
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EntireStore:
    """What this clone holds for Entire, read without the network."""

    refs: dict[str, str]
    queued: frozenset[str]
    queue_found: bool
    policy: str
    push_sessions: bool | None
    v1_branch: bool
    v1_tracking: tuple[str, ...]

    def ref_for(self, checkpoint_id: str) -> str:
        return f"{ENTIRE_REF_PREFIX}{checkpoint_id[-2:]}/{checkpoint_id}"

    def find_ref(self, checkpoint_id: str) -> str | None:
        """Return the local ref holding the checkpoint, in either shard case.

        On a case-insensitive filesystem Entire stores the ref with its shard
        lowercased, while the remote gets the ID's own case.
        """
        for ref in entire_ref_spellings(checkpoint_id):
            if ref in self.refs:
                return ref
        return None

    def is_queued(self, checkpoint_id: str) -> bool:
        return any(ref in self.queued for ref in entire_ref_spellings(checkpoint_id))


def entire_ref_spellings(checkpoint_id: str) -> list[str]:
    """Return the ref names a checkpoint can have: the shard as written, lower, upper."""
    shard = checkpoint_id[-2:]
    names: list[str] = []
    for spelling in (shard, shard.lower(), shard.upper()):
        name = f"{ENTIRE_REF_PREFIX}{spelling}/{checkpoint_id}"
        if name not in names:
            names.append(name)
    return names


def _common_dir(cwd: str | None) -> Path | None:
    out = _git(["rev-parse", "--git-common-dir"], cwd)
    if out is None or not out.strip():
        return None
    path = Path(out.strip())
    if not path.is_absolute():
        path = Path(cwd or os.getcwd()) / path
    return path


def _read_queue(common: Path) -> tuple[frozenset[str], bool]:
    path = common / ENTIRE_PUSH_QUEUE
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return frozenset(), False
    except OSError:
        return frozenset(), False
    refs = set()
    for line in split_lf_lines(text):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        ref = entry.get("ref") if isinstance(entry, dict) else None
        if isinstance(ref, str) and ref.startswith(ENTIRE_REF_PREFIX):
            refs.add(ref)
    return frozenset(refs), True


def _read_policy(common: Path) -> str:
    """Return automatic, manual, or unreadable. A missing file is automatic."""
    try:
        text = (common / ENTIRE_PUSH_POLICY).read_text(encoding="utf-8")
    except FileNotFoundError:
        return "automatic"
    except (OSError, UnicodeDecodeError):
        return "unreadable"
    value = text.strip()
    return value if value in ("automatic", "manual") else "unreadable"


def _read_push_sessions(toplevel: Path | None) -> bool | None:
    """Return ``strategy_options.push_sessions``; the local file wins."""
    if toplevel is None:
        return None
    value: bool | None = None
    for name in ENTIRE_SETTINGS:
        try:
            data = json.loads((toplevel / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        options = data.get("strategy_options") if isinstance(data, dict) else None
        if isinstance(options, dict) and isinstance(options.get("push_sessions"), bool):
            value = options["push_sessions"]
    return value


def read_entire_store(cwd: str | None = None) -> EntireStore | None:
    common = _common_dir(cwd)
    if common is None:
        return None
    refs: dict[str, str] = {}
    out = _git(["for-each-ref", "--format=%(refname) %(objectname)", ENTIRE_REF_PREFIX], cwd)
    for line in (out or "").splitlines():
        name, _, sha = line.partition(" ")
        if name.startswith(ENTIRE_REF_PREFIX):
            refs[name] = sha
    queued, queue_found = _read_queue(common)
    top = _git(["rev-parse", "--show-toplevel"], cwd)
    toplevel = Path(top.strip()) if top and top.strip() else None
    v1 = _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{ENTIRE_V1_BRANCH}^{{commit}}"], cwd)
    tracking_out = _git(
        ["for-each-ref", "--format=%(refname)", f"refs/remotes/*/{ENTIRE_V1_BRANCH}"], cwd
    )
    tracking = tuple(sorted(line for line in (tracking_out or "").splitlines() if line))
    return EntireStore(
        refs=refs,
        queued=queued,
        queue_found=queue_found,
        policy=_read_policy(common),
        push_sessions=_read_push_sessions(toplevel),
        v1_branch=v1 is not None,
        v1_tracking=tracking,
    )


def _v1_path(checkpoint_id: str) -> str:
    return f"{checkpoint_id[:2]}/{checkpoint_id[2:]}/metadata.json"


def _tree_has(rev: str, path: str, cwd: str | None) -> bool:
    return _git(["cat-file", "-e", f"{rev}:{path}"], cwd) is not None


def assess_entire_checkpoint(
    checkpoint_id: str,
    commits: Sequence[str],
    store: EntireStore | None,
    cwd: str | None = None,
) -> ExternalSignal:
    """Resolve one linked checkpoint against the local Entire store."""
    facts: dict[str, Any] = {"commits": list(commits)}
    trailer = f"Trailer present in {_plural(len(commits), 'commit')}"
    if store is None:
        return ExternalSignal(
            SOURCE_ENTIRE, "inconclusive", "low",
            f"{trailer}. Not a git clone, so the checkpoint store was not read.",
            checkpoint_id, facts,
        )
    facts.update(push_policy=store.policy, push_sessions=store.push_sessions)
    held = []
    if store.policy == "manual":
        held.append("push policy manual: only entire checkpoint push uploads")
    elif store.policy == "unreadable":
        held.append("push policy unreadable: Entire fails closed and holds pushes")
    if store.push_sessions is False:
        held.append("push_sessions is false: checkpoints stay local")
    hold = f" ({'; '.join(held)})" if held else ""

    ref = store.find_ref(checkpoint_id)
    if ref is not None:
        queued = store.is_queued(checkpoint_id)
        facts.update(backend="git-refs", ref=ref, queued=queued)
        if queued:
            return ExternalSignal(
                SOURCE_ENTIRE, "unpushed", "high",
                f"{trailer}, not pushed: the checkpoint ref is local and waiting in "
                f"Entire's push queue{hold}.",
                checkpoint_id, facts,
            )
        if store.push_sessions is False:
            return ExternalSignal(
                SOURCE_ENTIRE, "unpushed", "medium",
                f"{trailer}. The checkpoint ref is local and push_sessions is false, so "
                "Entire does not push it.",
                checkpoint_id, facts,
            )
        return ExternalSignal(
            SOURCE_ENTIRE, "present", "medium",
            f"{trailer}. The checkpoint ref is local and not queued for push{hold}. "
            "The remote was not checked.",
            checkpoint_id, facts,
        )

    if store.v1_branch and _tree_has(f"refs/heads/{ENTIRE_V1_BRANCH}", _v1_path(checkpoint_id), cwd):
        facts.update(backend="git-branch", branch=ENTIRE_V1_BRANCH)
        on_remote = [
            tracking for tracking in store.v1_tracking
            if _tree_has(tracking, _v1_path(checkpoint_id), cwd)
        ]
        facts["remote_tracking"] = list(store.v1_tracking)
        if on_remote:
            facts["on_remote_tracking"] = on_remote
            return ExternalSignal(
                SOURCE_ENTIRE, "present", "medium",
                f"{trailer}. The checkpoint is on {ENTIRE_V1_BRANCH} and on the "
                "remote-tracking branch as of the last fetch.",
                checkpoint_id, facts,
            )
        if store.v1_tracking:
            return ExternalSignal(
                SOURCE_ENTIRE, "unpushed", "medium",
                f"{trailer}, not pushed: the checkpoint is on the local {ENTIRE_V1_BRANCH} "
                f"branch but not on its remote-tracking branch{hold}. A stale fetch can "
                "overstate this.",
                checkpoint_id, facts,
            )
        return ExternalSignal(
            SOURCE_ENTIRE, "unpushed", "low",
            f"{trailer}. The checkpoint is on the local {ENTIRE_V1_BRANCH} branch with no "
            f"remote-tracking branch, which Entire counts as not pushed{hold}. A fetch may "
            "show otherwise.",
            checkpoint_id, facts,
        )

    # A reviewer clone or CI fetch has only the remote-tracking v1 branch.
    fetched = [
        tracking for tracking in store.v1_tracking
        if _tree_has(tracking, _v1_path(checkpoint_id), cwd)
    ]
    if fetched:
        facts.update(
            backend="git-branch", branch=ENTIRE_V1_BRANCH,
            remote_tracking=list(store.v1_tracking), on_remote_tracking=fetched,
        )
        return ExternalSignal(
            SOURCE_ENTIRE, "present", "medium",
            f"{trailer}. The checkpoint is on the remote-tracking {ENTIRE_V1_BRANCH} "
            "branch as of the last fetch.",
            checkpoint_id, facts,
        )

    facts["backend"] = None
    return ExternalSignal(
        SOURCE_ENTIRE, "inconclusive", "low",
        f"{trailer}. The checkpoint is not in this clone. It may be on the remote; "
        f"fetch it with git fetch origin '{ENTIRE_FETCH_REFSPEC}'.",
        checkpoint_id, facts,
    )


# ---------------------------------------------------------------------------
# Commit trailer signals
# ---------------------------------------------------------------------------

def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def assess_commits(rev_range: str, cwd: str | None = None) -> list[ExternalSignal]:
    """Read agent trailers in the range and resolve each one.

    A range with Copilot cloud agent commits but no ``Agent-Logs-Url`` trailer
    is ``inconclusive``, not ``missing``: the agent was involved, and the
    session log is not linked from the commits.

    ``Claude-Session``, ``Amp-Thread-ID``, ``Assisted-by``, ``Generated-by``,
    ``Made-with``, agent co-author lines, a Google Jules author or committer,
    and aider's `` (aider)`` name suffix add signals only when found. They are
    optional and easy to strip, so a range without them gets no ``missing``
    signal for them.
    """
    commits = read_commit_records(rev_range, cwd)
    if commits is None:
        return [ExternalSignal(
            SOURCE_COMMITS, "inconclusive", "low",
            "Could not read the commit range in this clone. A shallow checkout or a "
            "missing base ref causes this; fetch more history.",
            rev_range, {"commits_read": 0, "read_error": True},
        )]
    truncated = len(commits) > MAX_COMMITS
    commits = commits[:MAX_COMMITS]
    if not commits:
        return [ExternalSignal(
            SOURCE_COMMITS, "inconclusive", "medium",
            "The range has no commits, so no trailer was read.",
            rev_range, {"commits_read": 0},
        )]
    read = f"{_plural(len(commits), 'commit')} read"
    if truncated:
        read += f" (capped at {MAX_COMMITS})"
    absent_confidence = "medium" if truncated else "high"

    checkpoint_commits: dict[str, list[str]] = {}
    unlinked_commits: list[str] = []
    url_commits: dict[str, list[str]] = {}
    agent_commits: list[str] = []
    agent_authored = agent_coauthored = 0
    session_commits: dict[str, list[str]] = {}
    thread_commits: dict[str, list[str]] = {}
    assisted_commits: dict[str, list[str]] = {}
    generated_commits: dict[str, list[str]] = {}
    made_commits: dict[str, list[str]] = {}
    coauthor_commits: dict[tuple[str, str], list[str]] = {}
    coauthor_names: dict[tuple[str, str], dict[str, None]] = {}
    author_commits: dict[str, list[str]] = {}
    author_roles: dict[str, Counter[str]] = {}
    aider_authored: list[str] = []
    aider_committed: list[str] = []
    for sha, name, email, committer, committer_email, message in reversed(commits):
        authored = is_copilot_agent(name, email)
        coauthor_lines = _agent_coauthor_lines(message)
        coauthored = any(agent == AGENT_COPILOT_CLOUD for agent, _, _ in coauthor_lines)
        if authored or coauthored:
            agent_commits.append(sha)
            agent_authored += authored
            agent_coauthored += coauthored
        linked, unlinked = entire_checkpoints(message)
        for checkpoint_id in linked:
            checkpoint_commits.setdefault(checkpoint_id, []).append(sha)
        if unlinked:
            unlinked_commits.append(sha)
        for url in copilot_log_urls(message):
            url_commits.setdefault(url, []).append(sha)
        for url in claude_session_urls(message):
            session_commits.setdefault(url, []).append(sha)
        for url in amp_thread_urls(message):
            thread_commits.setdefault(url, []).append(sha)
        for declared, values in (
            (assisted_commits, assisted_by_tools(message)),
            (generated_commits, generated_by_tools(message)),
            (made_commits, made_with_tools(message)),
        ):
            for value in values:
                shas = declared.setdefault(printable_value(value), [])
                if not shas or shas[-1] != sha:
                    shas.append(sha)
        for agent, coauthor, weak in coauthor_lines:
            if agent == AGENT_COPILOT_CLOUD:
                continue
            shas = coauthor_commits.setdefault((agent, weak), [])
            if not shas or shas[-1] != sha:
                shas.append(sha)
            names = coauthor_names.setdefault((agent, weak), {})
            if printable_value(coauthor):
                names.setdefault(coauthor, None)
        for role, person, address in (("authored", name, email),
                                      ("committed", committer, committer_email)):
            if is_jules_agent(person, address):
                shas = author_commits.setdefault(AGENT_JULES, [])
                if not shas or shas[-1] != sha:
                    shas.append(sha)
                author_roles.setdefault(AGENT_JULES, Counter())[role] += 1
        if aider_name(name):
            aider_authored.append(sha)
        elif aider_name(committer):
            aider_committed.append(sha)

    signals: list[ExternalSignal] = []
    if checkpoint_commits:
        store = read_entire_store(cwd)
        for checkpoint_id, shas in checkpoint_commits.items():
            signals.append(assess_entire_checkpoint(checkpoint_id, shas, store, cwd))
    if unlinked_commits:
        signals.append(ExternalSignal(
            SOURCE_ENTIRE, "inconclusive", "medium",
            f"{_plural(len(unlinked_commits), 'commit')} "
            f"{'carries' if len(unlinked_commits) == 1 else 'carry'} an {ENTIRE_TRAILER} line "
            "outside the final trailer block or with an invalid ID. Entire 0.13.1 and "
            "later do not link those commits.",
            "", {"commits": unlinked_commits},
        ))
    if not checkpoint_commits and not unlinked_commits:
        signals.append(ExternalSignal(
            SOURCE_ENTIRE, "missing", absent_confidence,
            f"No {ENTIRE_TRAILER} trailer; {read}.",
            "", {"commits_read": len(commits), "truncated": truncated},
        ))

    for url, shas in url_commits.items():
        facts = {"commits": shas}
        if _COPILOT_URL_RE.match(url):
            signals.append(ExternalSignal(
                SOURCE_COPILOT, "present", "low",
                f"{COPILOT_TRAILER} in {_plural(len(shas), 'commit')}. The session log is "
                "on GitHub and was not read; the trailer alone does not show complete "
                "evidence.",
                url, facts,
            ))
        else:
            signals.append(ExternalSignal(
                SOURCE_COPILOT, "inconclusive", "medium",
                f"{COPILOT_TRAILER} in {_plural(len(shas), 'commit')} is not a GitHub "
                "agent session link.",
                url if _SAFE_URL_RE.match(url) else "", facts,
            ))
    if not url_commits and agent_commits:
        count = len(agent_commits)
        signals.append(ExternalSignal(
            SOURCE_COPILOT, "inconclusive", "medium",
            f"{count} of {read} {'names' if count == 1 else 'name'} the Copilot cloud "
            f"agent as author or co-author, but no commit has an {COPILOT_TRAILER} "
            "trailer, so no session log link was found.",
            "", {
                "commits": agent_commits,
                "agent_authored": agent_authored,
                "agent_coauthored": agent_coauthored,
                "commits_read": len(commits),
                "truncated": truncated,
            },
        ))
    elif not url_commits:
        signals.append(ExternalSignal(
            SOURCE_COPILOT, "missing", absent_confidence,
            f"No {COPILOT_TRAILER} trailer and no Copilot cloud agent author or "
            f"co-author; {read}.",
            "", {"commits_read": len(commits), "truncated": truncated},
        ))

    for source, trailer, url_re, linked_commits, where, link in (
        (SOURCE_CLAUDE_SESSION, CLAUDE_SESSION_TRAILER, _CLAUDE_SESSION_URL_RE, session_commits,
         "The session is on claude.ai", "a claude.ai session link"),
        (SOURCE_AMP_THREAD, AMP_THREAD_TRAILER, _AMP_THREAD_URL_RE, thread_commits,
         "The thread is on ampcode.com", "an ampcode.com thread link"),
    ):
        for url, shas in linked_commits.items():
            facts = {"commits": shas}
            in_commits = f"{trailer} in {_plural(len(shas), 'commit')}"
            if url_re.match(url):
                signals.append(ExternalSignal(
                    source, "present", "low",
                    f"{in_commits}. {where} and was not read; it may be "
                    "private, and the trailer alone does not show complete evidence.",
                    url, facts,
                ))
            else:
                signals.append(ExternalSignal(
                    source, "inconclusive", "medium",
                    f"{in_commits} is not {link}.",
                    url if _SAFE_URL_RE.match(url) else "", facts,
                ))
    for source, trailer, declared in (
        (SOURCE_ASSISTED_BY, ASSISTED_BY_TRAILER, assisted_commits),
        (SOURCE_GENERATED_BY, GENERATED_BY_TRAILER, generated_commits),
        (SOURCE_MADE_WITH, MADE_WITH_TRAILER, made_commits),
    ):
        for value, shas in declared.items():
            in_commits = f"{trailer} in {_plural(len(shas), 'commit')}"
            if value:
                detail = (
                    f"{in_commits} declares AI assistance. A declaration links no "
                    "session log, so it does not show what evidence exists."
                )
                facts = (
                    _assisted_by_facts(value) if source == SOURCE_ASSISTED_BY
                    else {"value": value}
                )
                if source == SOURCE_MADE_WITH and value.lower() == AGENT_CURSOR:
                    facts["agent"] = AGENT_CURSOR
                facts["commits"] = shas
            else:
                detail = (
                    f"{in_commits} declares AI assistance in text this report does not "
                    "print."
                )
                facts = {"value": None, "commits": shas}
            signals.append(ExternalSignal(
                source, "inconclusive", "medium", detail, value, facts,
            ))
    for (agent, weak), shas in coauthor_commits.items():
        facts = {
            "agent": agent,
            "names": list(coauthor_names[(agent, weak)]),
            "commits": shas,
        }
        names = f"{AGENT_NAMES[agent]} in {_plural(len(shas), 'commit')}"
        if weak:
            facts["address"] = weak
            names = f"{AGENT_NAMES[agent]} as {weak} in {_plural(len(shas), 'commit')}"
        signals.append(ExternalSignal(
            SOURCE_AGENT_COAUTHOR, "inconclusive", AGENT_EMAIL_CONFIDENCE.get(weak, "medium"),
            f"Co-authored-by names {names}. "
            + (f"{_WEAK_EMAIL_REASONS[weak]} " if weak else "")
            + "A co-author line links no session log, so it does not show what evidence "
            "exists.",
            agent, facts,
        ))
    for agent, shas in author_commits.items():
        roles = author_roles[agent]
        signals.append(ExternalSignal(
            SOURCE_AGENT_AUTHOR, "inconclusive", "medium",
            f"{AGENT_NAMES[agent]} is the author or committer of "
            f"{_plural(len(shas), 'commit')}. The commits link no session log, so they do "
            "not show what evidence exists.",
            agent, {
                "agent": agent,
                "commits": shas,
                "authored": roles["authored"],
                "committed": roles["committed"],
            },
        ))
    if aider_authored:
        signals.append(ExternalSignal(
            SOURCE_AIDER_NAME, "inconclusive", "low",
            f"The author name ends in (aider) in {_plural(len(aider_authored), 'commit')}. "
            "aider adds this when it commits a change it made, by default before aider "
            "0.85.0. A name is easy to edit and links no session log, so it does not show "
            "what evidence exists.",
            "", {"agent": AGENT_AIDER, "role": "author", "commits": aider_authored},
        ))
    if aider_committed:
        signals.append(ExternalSignal(
            SOURCE_AIDER_NAME, "inconclusive", "low",
            f"Only the committer name ends in (aider) in "
            f"{_plural(len(aider_committed), 'commit')}. aider marks only the committer "
            "when it commits changes it did not make, so this does not show that an agent "
            "took part in them.",
            "", {
                "agent": AGENT_AIDER,
                "role": "committer",
                "commits": aider_committed,
                "committed_only": True,
            },
        ))
    return signals


# ---------------------------------------------------------------------------
# Claude Code OpenTelemetry logs
# ---------------------------------------------------------------------------

def _any_value(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    for key in ("stringValue", "boolValue", "intValue", "doubleValue"):
        if key in value:
            return value[key]
    return None


def _attributes(raw: Any) -> dict[str, Any]:
    if isinstance(raw, list):
        out: dict[str, Any] = {}
        for item in raw:
            if isinstance(item, dict) and isinstance(item.get("key"), str):
                out[item["key"]] = _any_value(item.get("value"))
        return out
    if isinstance(raw, dict):
        return {str(key): _any_value(value) for key, value in raw.items()}
    return {}


def _otlp_records(payload: dict[str, Any]) -> Iterator[tuple[dict[str, Any], Any, dict[str, Any]]]:
    for resource_logs in payload.get("resourceLogs") or ():
        if not isinstance(resource_logs, dict):
            continue
        raw_resource = resource_logs.get("resource")
        resource = _attributes(raw_resource.get("attributes")) if isinstance(raw_resource, dict) else {}
        for scope_logs in resource_logs.get("scopeLogs") or ():
            if not isinstance(scope_logs, dict):
                continue
            for record in scope_logs.get("logRecords") or ():
                if isinstance(record, dict):
                    yield _attributes(record.get("attributes")), _any_value(record.get("body")), resource


def _flat_record(item: dict[str, Any]) -> tuple[dict[str, Any], Any, dict[str, Any]]:
    attrs = _attributes(item.get("attributes")) if "attributes" in item else {}
    for key, value in item.items():
        if key not in ("attributes", "resource", "body"):
            attrs.setdefault(key, _any_value(value))
    resource = _attributes(item.get("resource")) if isinstance(item.get("resource"), (dict, list)) else {}
    return attrs, _any_value(item.get("body")), resource


def _records(payload: Any) -> Iterator[tuple[dict[str, Any], Any, dict[str, Any]]]:
    if isinstance(payload, dict):
        if "resourceLogs" in payload:
            yield from _otlp_records(payload)
        else:
            yield _flat_record(payload)
    elif isinstance(payload, list):
        for item in payload:
            yield from _records(item)


def read_otel_records(path: str) -> tuple[list[tuple[dict[str, Any], Any, dict[str, Any]]], int]:
    """Read an OTLP/JSON logs export or JSON Lines. Return records and bad lines."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    try:
        return list(_records(json.loads(text))), 0
    except ValueError:
        pass
    records: list[tuple[dict[str, Any], Any, dict[str, Any]]] = []
    bad = 0
    for line in split_lf_lines(text):
        if not line.strip():
            continue
        try:
            records.extend(_records(json.loads(line)))
        except ValueError:
            bad += 1
    return records, bad


def _claude_event(attrs: dict[str, Any], body: Any, resource: dict[str, Any]) -> str | None:
    name = attrs.get("event.name")
    body_text = body if isinstance(body, str) else ""
    if not isinstance(name, str) or not name:
        name = body_text
    if name.startswith("claude_code."):
        name = name[len("claude_code."):]
    service = resource.get("service.name") or attrs.get("service.name")
    if body_text.startswith("claude_code.") or service == "claude-code":
        return name if _LABEL_RE.match(name or "") else "unrecognized"
    if not service and name in _CLAUDE_EVENT_NAMES:
        return name
    return None


def _label(value: Any) -> str:
    text = str(value) if value is not None else ""
    return text if _LABEL_RE.match(text) else "unrecognized"


def _version(value: Any) -> tuple[int, int, int] | None:
    match = _VERSION_RE.match(str(value or ""))
    return (int(match.group(1)), int(match.group(2)), int(match.group(3))) if match else None


def _counts(counter: Counter[str]) -> dict[str, int]:
    return dict(sorted(counter.items()))


def assess_otel_logs(path: str) -> ExternalSignal:
    """Summarize Claude Code ``safety_event`` records in an exported logs file."""
    name = Path(path).name
    try:
        records, bad = read_otel_records(path)
    except OSError:
        return ExternalSignal(
            SOURCE_CLAUDE_OTEL, "inconclusive", "low",
            "Could not read the logs file.", name, {"records": 0, "read_error": True},
        )

    events: Counter[str] = Counter()
    categories: Counter[str] = Counter()
    decisions: Counter[str] = Counter()
    sessions: set[str] = set()
    versions: set[tuple[int, int, int]] = set()
    safety_tool_uses: set[str] = set()
    rejected_tool_uses: list[str] = []
    rejects_untracked = 0
    for attrs, body, resource in records:
        event = _claude_event(attrs, body, resource)
        if event is None:
            continue
        events[event] += 1
        session = attrs.get("session.id")
        if isinstance(session, str) and session:
            sessions.add(session)
        version = _version(attrs.get("app.version") or resource.get("service.version"))
        if version:
            versions.add(version)
        tool_use = attrs.get("tool_use_id")
        if event == "safety_event":
            categories[_label(attrs.get("category"))] += 1
            decision = _label(attrs.get("decision"))
            decisions[decision if decision in _SAFETY_DECISIONS else "unrecognized"] += 1
            if isinstance(tool_use, str) and tool_use:
                safety_tool_uses.add(tool_use)
        elif event == "tool_decision" and attrs.get("decision") == "reject":
            if isinstance(tool_use, str) and tool_use:
                rejected_tool_uses.append(tool_use)
            else:
                rejects_untracked += 1

    total = sum(events.values())
    rejects = len(rejected_tool_uses) + rejects_untracked
    without = sum(1 for tool_use in rejected_tool_uses if tool_use not in safety_tool_uses)
    facts: dict[str, Any] = {
        "records": len(records),
        "unparsed_lines": bad,
        "claude_code_events": total,
        "event_counts": _counts(events),
        "sessions": len(sessions),
        "versions": [".".join(str(part) for part in v) for v in sorted(versions)],
        "safety_events": events.get("safety_event", 0),
        "safety_categories": _counts(categories),
        "safety_decisions": _counts(decisions),
        "tool_decision_rejects": rejects,
        "rejects_without_safety_event": without,
    }
    if total == 0:
        return ExternalSignal(
            SOURCE_CLAUDE_OTEL, "missing", "high" if not bad else "medium",
            "No Claude Code events in the file.", name, facts,
        )

    scope = f"{_plural(total, 'Claude Code event')} across {_plural(len(sessions), 'session')}"
    unmatched = (
        f" {_plural(without, 'rejected tool decision')} "
        f"{'has' if without == 1 else 'have'} no matching safety event."
        if without else ""
    )
    safety = events.get("safety_event", 0)
    if safety:
        shown = ", ".join(f"{decisions[d]} {d.replace('_', ' ')}" for d in _SAFETY_DECISIONS if decisions[d])
        kinds = ", ".join(f"{kind} {count}" for kind, count in sorted(categories.items()))
        return ExternalSignal(
            SOURCE_CLAUDE_OTEL, "present", "medium",
            f"{_plural(safety, 'safety event')} ({shown or 'no decision'}); categories: "
            f"{kinds}. {scope}.{unmatched} Some refusals log no safety event, so the "
            "count is a floor.",
            name, facts,
        )
    minimum = ".".join(str(part) for part in SAFETY_EVENT_MIN_VERSION)
    if versions and max(versions) < SAFETY_EVENT_MIN_VERSION:
        return ExternalSignal(
            SOURCE_CLAUDE_OTEL, "inconclusive", "medium",
            f"No safety events. {scope}. Every recorded Claude Code version predates "
            f"{minimum}, which added safety_event.",
            name, facts,
        )
    rejected = f" {_plural(rejects, 'tool decision')} rejected." if rejects else ""
    return ExternalSignal(
        SOURCE_CLAUDE_OTEL, "inconclusive", "medium",
        f"No safety events. {scope}.{rejected} Absence does not show that nothing was "
        f"refused: some refusals log only tool_decision, and safety_event needs Claude "
        f"Code {minimum} or later.",
        name, facts,
    )


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def collect_external_evidence(
    commits: str = "",
    otel_logs: str = "",
    *,
    cwd: str | None = None,
    agent_trace_records: str = "",
) -> ExternalEvidence | None:
    """Read the requested sources. Return None when none was requested."""
    from .line_attribution import attribution_signal, read_attributions

    rev_range = validate_range(commits) if commits else ""
    if not rev_range and not otel_logs and not agent_trace_records:
        return None
    signals: list[ExternalSignal] = []
    if rev_range:
        signals.extend(assess_commits(rev_range, cwd))
    if otel_logs:
        signals.append(assess_otel_logs(otel_logs))
    attributions = read_attributions(rev_range, agent_trace_records, cwd=cwd)
    for attribution in attributions:
        signal = attribution_signal(attribution)
        if signal is not None:
            signals.append(signal)
    return ExternalEvidence(
        rev_range, otel_logs, tuple(signals), agent_trace_records, tuple(attributions)
    )


def add_external_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the external evidence flags shared by ``health``, ``review``, and ``pr-comment``."""
    parser.add_argument(
        "--commits", default="", metavar="RANGE",
        help="git revision range to read Entire-Checkpoint, Agent-Logs-Url, Claude-Session, "
             "Amp-Thread-ID, Assisted-by, Generated-by and Made-with trailers, agent co-authors, "
             "Copilot cloud agent authors, Google Jules authors and committers, aider's "
             "\"(aider)\" name suffix, and git-ai notes (refs/notes/ai) from, such as "
             "origin/main..HEAD (reported, not graded)",
    )
    parser.add_argument(
        "--otel-logs", dest="otel_logs", default="", metavar="FILE",
        help="Claude Code OpenTelemetry logs export (OTLP JSON or JSON Lines) to read "
             "safety_event from (reported, not graded)",
    )
    parser.add_argument(
        "--agent-trace-records", dest="agent_trace_records", default="", metavar="FILE",
        help="Agent Trace (agent-trace.dev) records to read line attribution from: one "
             "JSON record, a JSON array, or JSON Lines (reported, not graded)",
    )


def external_from_args(args: argparse.Namespace, *, cwd: str | None = None) -> ExternalEvidence | None:
    return collect_external_evidence(
        getattr(args, "commits", "") or "",
        getattr(args, "otel_logs", "") or "",
        cwd=cwd,
        agent_trace_records=getattr(args, "agent_trace_records", "") or "",
    )


def signal_lines(evidence: ExternalEvidence, *, code: Any = None) -> list[str]:
    """One line per signal: ``label subject: status (confidence). detail``."""
    wrap = code or (lambda text: text)
    lines = []
    for signal in evidence.signals:
        subject = f" {wrap(signal.subject)}" if signal.subject else ""
        lines.append(
            f"{signal.label}{subject}: {signal.status} ({signal.confidence}). {signal.detail}"
        )
    return lines


__all__ = [
    "AGENT_EMAILS",
    "AGENT_EMAIL_CONFIDENCE",
    "AGENT_NAMES",
    "CommitRecord",
    "ExternalEvidence",
    "ExternalEvidenceError",
    "ExternalSignal",
    "SIGNAL_CONFIDENCES",
    "SIGNAL_STATUSES",
    "SOURCE_AGENT_AUTHOR",
    "SOURCE_AGENT_COAUTHOR",
    "SOURCE_AIDER_NAME",
    "SOURCE_AMP_THREAD",
    "SOURCE_ASSISTED_BY",
    "SOURCE_CLAUDE_SESSION",
    "SOURCE_GENERATED_BY",
    "SOURCE_LABELS",
    "SOURCE_MADE_WITH",
    "add_external_arguments",
    "agent_coauthors",
    "agent_identity",
    "aider_name",
    "amp_thread_urls",
    "assess_commits",
    "assess_entire_checkpoint",
    "assess_otel_logs",
    "assisted_by_tools",
    "claude_session_urls",
    "collect_external_evidence",
    "copilot_agent_coauthored",
    "copilot_log_urls",
    "entire_checkpoints",
    "entire_ref_spellings",
    "external_from_args",
    "final_trailer_block",
    "generated_by_tools",
    "is_copilot_agent",
    "is_jules_agent",
    "made_with_tools",
    "printable_value",
    "read_commit_records",
    "read_entire_store",
    "signal_lines",
]
