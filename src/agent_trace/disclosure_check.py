"""Disclosure-vs-evidence check for ``agent-strace review``.

Compares the AI assistance a pull request declares with the agent evidence
that was observed. A project's disclosure policy usually asks for one of two
things: a line or a ticked checkbox in the PR description, or a trailer in the
commit message. The check reads both, then compares them with the linked
sessions and the external evidence signals.

It reports one of five states. ``declared_no_evidence`` is inconclusive,
because evidence can live elsewhere, and ``not_compared`` means a declared
source could not be read. Neither ever fails the check.

The PR description is untrusted input. It is matched with case-insensitive
substrings, never regular expressions, and its text is never printed.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from .external_evidence import (
    AGENT_COPILOT_CLOUD,
    AGENT_NAMES,
    MAX_COMMITS,
    SOURCE_AGENT_COAUTHOR,
    SOURCE_AIDER_NAME,
    SOURCE_ASSISTED_BY,
    SOURCE_COPILOT,
    SOURCE_GENERATED_BY,
    SOURCE_LABELS,
    SOURCE_MADE_WITH,
    CommitRecord,
    ExternalEvidence,
    ExternalSignal,
    agent_coauthors,
    agent_identity,
    aider_name,
    amp_thread_urls,
    assisted_by_tools,
    claude_session_urls,
    copilot_agent_coauthored,
    copilot_log_urls,
    entire_checkpoints,
    final_trailer_block,
    generated_by_tools,
    is_copilot_agent,
    is_jules_agent,
    made_with_tools,
    read_commit_records,
)

MODES = ("off", "report", "check")
SOURCES = ("pr_body", "commits")
SOURCE_NAMES = {"pr_body": "PR description", "commits": "commit messages"}
# Grok Build (formerly Cursor) ends the PR descriptions it writes with
# "Made with [Cursor](https://cursor.com)", and its commits with Made-with.
DEFAULT_PATTERNS = (
    "Assisted-by:",
    "Generated-by:",
    "Generated with [Claude Code]",
    "Made with [Cursor]",
    "Made-with:",
)
CONFIG_KEYS = ("disclosure", "disclosure_patterns", "disclosure_sources")

STATES = (
    "consistent",
    "declared_no_evidence",
    "evidence_not_declared",
    "agent_signoff",
    "not_compared",
)
STATE_LABELS = {
    "consistent": "consistent",
    "declared_no_evidence": "declared, no evidence found",
    "evidence_not_declared": "evidence, not declared",
    "agent_signoff": "agent Signed-off-by present",
    "not_compared": "not compared",
}
FAILING_STATES = frozenset({"evidence_not_declared", "agent_signoff"})

MAX_PR_BODY = 262_144
MAX_PATTERNS = 50
MAX_PATTERN_LENGTH = 200

# review's strong session links (including commit_trailer), plus "note" (a review note on the head commit).
_STRONG_LINKS = frozenset({
    "explicit", "branch", "file_overlap", "commit_trailer", "note", "entire_checkpoint",
})
# review --from-note links. Only "note" (on the head commit) counts.
_NOTE_LINKS = frozenset({"note", "note_rewritten", "note_commit", "note_patch_id"})
_TASK_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+\[([ xX])\]")
# A backtick fence's info string may not hold a backtick (CommonMark), so
# ```` ```make test``` ```` is inline code, not a fence.
_FENCE_RE = re.compile(r"^(?:(`{3,})[^`]*|(~{3,}).*)$")
_COMMENT_START_RE = re.compile(r"^ {0,3}<!--")
_BACKTICKS_RE = re.compile(r"`+")
_INLINE_TOKEN_RE = re.compile(r"`+|<!--")
_SIGNOFF = "signed-off-by:"


class DisclosureConfigError(ValueError):
    """A disclosure setting, flag, or input file is not valid."""


# ---------------------------------------------------------------------------
# Commit declarations and agent identities
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CommitDeclaration:
    """One way a commit message or author declares agent assistance.

    ``evidence`` is True when the same line is also agent evidence, such as a
    session link. A pure declaration, such as a co-author line, never counts
    as evidence.
    """

    kind: str
    label: str
    test: Callable[[CommitRecord], bool]
    evidence: bool


def _entire_trailer(message: str) -> bool:
    linked, unlinked = entire_checkpoints(message)
    return bool(linked) or unlinked > 0


COMMIT_DECLARATIONS: tuple[CommitDeclaration, ...] = (
    CommitDeclaration(
        "copilot_author", "Copilot cloud agent author",
        lambda commit: is_copilot_agent(commit.author_name, commit.author_email), True,
    ),
    CommitDeclaration(
        "copilot_coauthor", "Copilot cloud agent co-author",
        lambda commit: copilot_agent_coauthored(commit.message), False,
    ),
    CommitDeclaration(
        "agent_logs_url", "Agent-Logs-Url trailer",
        lambda commit: bool(copilot_log_urls(commit.message)), True,
    ),
    CommitDeclaration(
        "entire_checkpoint", "Entire-Checkpoint trailer",
        lambda commit: _entire_trailer(commit.message), True,
    ),
    CommitDeclaration(
        "claude_session", "Claude-Session trailer",
        lambda commit: bool(claude_session_urls(commit.message)), True,
    ),
    CommitDeclaration(
        "amp_thread", "Amp-Thread-ID trailer",
        lambda commit: bool(amp_thread_urls(commit.message)), True,
    ),
    CommitDeclaration(
        "assisted_by", "Assisted-by trailer",
        lambda commit: bool(assisted_by_tools(commit.message)), False,
    ),
    CommitDeclaration(
        "generated_by", "Generated-by trailer",
        lambda commit: bool(generated_by_tools(commit.message)), False,
    ),
    CommitDeclaration(
        "agent_coauthor", "agent co-author",
        lambda commit: any(
            label != AGENT_COPILOT_CLOUD for label in agent_coauthors(commit.message)
        ),
        False,
    ),
    CommitDeclaration(
        "made_with", "Made-with trailer",
        lambda commit: bool(made_with_tools(commit.message)), False,
    ),
    # Jules's platform sets the bot identity, as GitHub does for the Copilot
    # cloud agent, so it counts as evidence too.
    CommitDeclaration(
        "jules", "Google Jules author or committer",
        lambda commit: (
            is_jules_agent(commit.author_name, commit.author_email)
            or is_jules_agent(commit.committer_name, commit.committer_email)
        ),
        True,
    ),
    # A committer-only suffix is left out: aider adds it when it commits a
    # user's uncommitted changes.
    CommitDeclaration(
        "aider_author", "aider author name",
        lambda commit: aider_name(commit.author_name), False,
    ),
)
_DECLARATION_LABELS = {item.kind: item.label for item in COMMIT_DECLARATIONS}

# External signal sources that only restate a declaration, so they are not
# evidence while commit messages are a declared source.
_DECLARATION_ONLY_SOURCES = frozenset({
    SOURCE_ASSISTED_BY, SOURCE_GENERATED_BY, SOURCE_AGENT_COAUTHOR, SOURCE_MADE_WITH,
    SOURCE_AIDER_NAME,
})
# The commit line each declaration-only signal rests on.
_DECLARATION_SIGNAL_LABELS = {
    SOURCE_ASSISTED_BY: _DECLARATION_LABELS["assisted_by"],
    SOURCE_GENERATED_BY: _DECLARATION_LABELS["generated_by"],
    SOURCE_AGENT_COAUTHOR: _DECLARATION_LABELS["agent_coauthor"],
    SOURCE_MADE_WITH: _DECLARATION_LABELS["made_with"],
    SOURCE_AIDER_NAME: _DECLARATION_LABELS["aider_author"],
    SOURCE_COPILOT: _DECLARATION_LABELS["copilot_coauthor"],
}


def agent_name(label: str) -> str:
    return AGENT_NAMES.get(label, label)


def agent_signoffs(message: str) -> list[str]:
    """Return the agent labels named by ``Signed-off-by`` in the final trailer block.

    Agents are known by a fixed identity (``agent_identity``), never by name
    alone, except the Copilot cloud agent's and Google Jules's bot names.
    """
    labels: list[str] = []
    for line in final_trailer_block(message):
        if not line.lower().startswith(_SIGNOFF):
            continue
        value = line[len(_SIGNOFF):].strip()
        if not value.endswith(">") or "<" not in value:
            continue
        name, _, email = value[:-1].rpartition("<")
        label = agent_identity(name.strip(), email.strip())
        if label and label not in labels:
            labels.append(label)
    return labels


def declaration_only(signal: ExternalSignal) -> bool:
    """True when an external signal rests only on a declaration line.

    The Copilot signal without a log link counts only when the agent authored
    a commit. Co-author lines alone are a declaration, not evidence.
    """
    if signal.source in _DECLARATION_ONLY_SOURCES:
        return True
    return (
        signal.source == SOURCE_COPILOT
        and signal.status == "inconclusive"
        and bool(signal.facts.get("agent_coauthored"))
        and not signal.facts.get("agent_authored")
    )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DisclosureConfig:
    """Disclosure settings and the PR description to match.

    The PR description is kept out of ``repr`` and never written to output.
    """

    mode: str = "off"
    patterns: tuple[str, ...] = DEFAULT_PATTERNS
    sources: tuple[str, ...] = SOURCES
    source: str = "default"
    pr_body: str | None = field(default=None, repr=False)
    pr_body_from: str = ""
    pr_body_truncated: bool = False

    @property
    def enabled(self) -> bool:
        return self.mode != "off"


def _parse_mode(value: Any) -> str:
    text = value.strip().lower() if isinstance(value, str) else None
    if text not in MODES:
        raise DisclosureConfigError(f"invalid disclosure {value!r}; use off, report, or check")
    return text


def _parse_patterns(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        if not all(isinstance(item, str) for item in value):
            raise DisclosureConfigError("disclosure_patterns list items must be strings")
        items = list(value)
    elif value is None:
        raise DisclosureConfigError("disclosure_patterns is empty; give at least one pattern")
    else:
        raise DisclosureConfigError("disclosure_patterns must be a string or a list of strings")
    patterns: list[str] = []
    for item in items:
        text = item.strip()
        if not text:
            raise DisclosureConfigError("disclosure_patterns has an empty pattern")
        if len(text) > MAX_PATTERN_LENGTH:
            raise DisclosureConfigError(
                f"disclosure_patterns: a pattern is longer than {MAX_PATTERN_LENGTH} characters"
            )
        if any(ord(char) < 32 or ord(char) == 127 for char in text):
            raise DisclosureConfigError("disclosure_patterns: a pattern has a control character")
        if text not in patterns:
            patterns.append(text)
    if not patterns:
        raise DisclosureConfigError("disclosure_patterns is empty; give at least one pattern")
    if len(patterns) > MAX_PATTERNS:
        raise DisclosureConfigError(f"disclosure_patterns has more than {MAX_PATTERNS} patterns")
    return tuple(patterns)


def _parse_sources(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        if not all(isinstance(item, str) for item in value):
            raise DisclosureConfigError("disclosure_sources list items must be strings")
        items = list(value)
    else:
        raise DisclosureConfigError("disclosure_sources must be pr_body, commits, or both")
    names = [item.strip().lower() for item in items]
    if not names or any(not name for name in names):
        raise DisclosureConfigError("disclosure_sources has an empty value")
    for name in names:
        if name not in SOURCES:
            raise DisclosureConfigError(
                f"invalid disclosure source {name!r}; use pr_body, commits, or both"
            )
    return tuple(name for name in SOURCES if name in names)


def parse_config(values: dict[str, Any], *, mode: str | None = None, source: str = "default") -> DisclosureConfig:
    """Build the settings from the ``review`` block values, then the mode flag."""
    config_mode = _parse_mode(values["disclosure"]) if "disclosure" in values else "off"
    patterns = (
        _parse_patterns(values["disclosure_patterns"])
        if "disclosure_patterns" in values else DEFAULT_PATTERNS
    )
    sources = (
        _parse_sources(values["disclosure_sources"])
        if "disclosure_sources" in values else SOURCES
    )
    if mode is not None:
        config_mode = _parse_mode(mode)
        source = "flags" if source == "default" else f"{source} + flags"
    return DisclosureConfig(config_mode, patterns, sources, source)


def read_pr_body(path: str = "") -> tuple[str | None, str, bool]:
    """Return ``(text, origin, truncated)`` for the PR description.

    Reads ``path`` when given, then the GitHub ``pull_request`` event, then
    GitLab's ``CI_MERGE_REQUEST_DESCRIPTION``. The text is None when no
    description can be read. An empty description is read as ``""``.
    """
    if path:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read(MAX_PR_BODY + 1)
        except OSError as exc:
            raise DisclosureConfigError(
                f"could not read --pr-body {path}: {exc.strerror or exc}"
            ) from exc
        return text[:MAX_PR_BODY], "file", len(text) > MAX_PR_BODY
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if event_path:
        try:
            payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        pull = payload.get("pull_request") if isinstance(payload, dict) else None
        if isinstance(pull, dict) and "body" in pull:
            body = pull.get("body")
            if body is None:
                return "", "github_event", False
            if isinstance(body, str):
                return body[:MAX_PR_BODY], "github_event", len(body) > MAX_PR_BODY
    if os.environ.get("CI_MERGE_REQUEST_IID"):
        body = os.environ.get("CI_MERGE_REQUEST_DESCRIPTION")
        if body is not None:
            truncated = (
                os.environ.get("CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED", "").lower() == "true"
            )
            return body[:MAX_PR_BODY], "gitlab_ci", truncated or len(body) > MAX_PR_BODY
    return None, "", False


def with_pr_body(config: DisclosureConfig, path: str = "") -> DisclosureConfig:
    """Read the PR description when the check needs it."""
    if not config.enabled or "pr_body" not in config.sources:
        if path:
            raise DisclosureConfigError(
                "--pr-body needs the disclosure check on with pr_body as a source"
            )
        return config
    text, origin, truncated = read_pr_body(path)
    return DisclosureConfig(
        config.mode, config.patterns, config.sources, config.source, text, origin, truncated,
    )


# ---------------------------------------------------------------------------
# PR description matching
# ---------------------------------------------------------------------------

def _without_inline_comments(line: str) -> str:
    """Drop ``<!-- -->`` comments closed on the line, outside code spans.

    An unclosed ``<!--`` inside a line is text, as GitHub shows it. Linear in
    the line: closing backtick runs are looked up, not rescanned.
    """
    if "<!--" not in line:
        return line
    runs: dict[int, list[int]] = {}
    for run in _BACKTICKS_RE.finditer(line):
        runs.setdefault(run.end() - run.start(), []).append(run.start())
    parts: list[str] = []
    kept = position = 0
    closes = True
    while token := _INLINE_TOKEN_RE.search(line, position):
        if token.group() == "<!--":
            close = line.find("-->", token.end()) if closes else -1
            if close < 0:
                closes = False
                position = token.end()
                continue
            parts.append(line[kept:token.start()])
            position = kept = close + 3
            continue
        length = token.end() - token.start()
        starts = runs[length]
        later = bisect.bisect_right(starts, token.start())
        position = starts[later] + length if later < len(starts) else token.end()
    parts.append(line[kept:])
    return "".join(parts)


def visible_lines(text: str) -> list[str]:
    """Return the lines a reader sees, without HTML comments or fenced code.

    A line that starts with ``<!--`` opens a comment that hides every line up
    to the one holding ``-->``, or the rest of the text if none does. Comment
    markers inside fenced code are code.
    """
    lines: list[str] = []
    fence = ""
    in_comment = False
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if in_comment:
            close = line.find("-->")
            if close < 0:
                continue
            in_comment = False
            line = line[close + 3:]
        elif fence:
            stripped = line.lstrip()
            if stripped.startswith(fence) and not stripped.rstrip().strip(fence[0]):
                fence = ""
            continue
        else:
            match = _FENCE_RE.match(line.lstrip())
            if match:
                fence = match.group(1) or match.group(2)
                continue
            if _COMMENT_START_RE.match(line):
                close = line.find("-->", line.index("<!--") + 4)
                if close < 0:
                    in_comment = True
                    continue
                line = line[close + 3:]
        lines.append(_without_inline_comments(line))
    return lines


def match_patterns(text: str, patterns: Sequence[str]) -> list[str]:
    """Return the patterns found in the visible text, in configured order.

    Matching is a case-insensitive substring per line. A task-list line
    counts only when its box is ticked.
    """
    lowered = [(pattern, pattern.lower()) for pattern in patterns]
    found: set[str] = set()
    for line in visible_lines(text):
        task = _TASK_RE.match(line)
        if task and task.group(1) == " ":
            continue
        low = line.lower()
        for pattern, needle in lowered:
            if pattern not in found and needle in low:
                found.add(pattern)
    return [pattern for pattern in patterns if pattern in found]


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CommitSide:
    """What the commit messages declare, and which commits an agent signed off."""

    read: bool
    rev_range: str = ""
    read_error: bool = False
    commits_read: int = 0
    truncated: bool = False
    declaring: tuple[str, ...] = ()
    kinds: dict[str, int] = field(default_factory=dict)
    signoffs: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"read": self.read, "range": self.rev_range or None}
        if self.read_error:
            payload["read_error"] = True
        if self.read:
            payload.update(
                commits_read=self.commits_read,
                truncated=self.truncated,
                declaring=list(self.declaring),
                kinds=dict(self.kinds),
            )
        return payload


def read_commit_side(external: ExternalEvidence | None, cwd: str | None = None) -> CommitSide:
    """Read commit declarations and agent sign-offs from the external evidence range."""
    rev_range = external.commits if external is not None else ""
    if not rev_range:
        return CommitSide(False)
    commits = read_commit_records(rev_range, cwd)
    if commits is None:
        return CommitSide(False, rev_range, read_error=True)
    truncated = len(commits) > MAX_COMMITS
    commits = commits[:MAX_COMMITS]
    declaring: list[str] = []
    counts = {item.kind: 0 for item in COMMIT_DECLARATIONS}
    signoffs: list[tuple[str, str]] = []
    for commit in reversed(commits):
        found = [item.kind for item in COMMIT_DECLARATIONS if item.test(commit)]
        if found:
            declaring.append(commit.sha)
            for kind in found:
                counts[kind] += 1
        signoffs.extend((commit.sha, label) for label in agent_signoffs(commit.message))
    kinds = {kind: count for kind, count in counts.items() if count}
    return CommitSide(
        True, rev_range, False, len(commits), truncated, tuple(declaring), kinds, tuple(signoffs),
    )


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _join(items: Sequence[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


@dataclass(frozen=True)
class DisclosureResult:
    """The declared side, the observed side, and the state they give."""

    mode: str
    state: str
    comparison: str
    sources: tuple[str, ...]
    patterns: tuple[str, ...]
    pr_body_read: bool = False
    pr_body_from: str = ""
    pr_body_truncated: bool = False
    matched: tuple[str, ...] = ()
    commits: CommitSide | None = None
    sessions: tuple[str, ...] = ()
    weak_sessions: tuple[str, ...] = ()
    signals: tuple[str, ...] = ()
    unread: tuple[str, ...] = ()
    config_source: str = "default"
    # Observed signals that rest only on a commit declaration line. Counted
    # only while commit messages are not a declared source.
    declaration_signals: tuple[str, ...] = ()
    # The sessions came from a review note (review --from-note).
    from_note: bool = False

    @property
    def label(self) -> str:
        return STATE_LABELS[self.state]

    @property
    def graded(self) -> bool:
        return self.mode == "check"

    @property
    def fails_check(self) -> bool:
        return self.graded and self.state in FAILING_STATES

    @property
    def declared(self) -> bool:
        commit_declared = "commits" in self.sources and bool(self.commits and self.commits.declaring)
        return bool(self.matched) or commit_declared

    @property
    def shows_agent(self) -> bool:
        return bool(self.sessions or self.signals)

    @property
    def only_commit_declarations(self) -> bool:
        """True when every observed signal is a commit declaration line."""
        return (
            not self.sessions
            and bool(self.signals)
            and all(name in self.declaration_signals for name in self.signals)
        )

    @property
    def signoffs(self) -> tuple[tuple[str, str], ...]:
        return self.commits.signoffs if self.commits is not None else ()

    @property
    def detail(self) -> str:
        if self.state == "agent_signoff":
            agents = sorted({agent_name(label) for _, label in self.signoffs})
            commits = len({sha for sha, _ in self.signoffs})
            return (
                f"A Signed-off-by trailer names an AI agent ({_join(agents)}) in "
                f"{_plural(commits, 'commit')}. Some projects, such as the Linux kernel, "
                "accept Signed-off-by only from a person, because it certifies the Developer "
                "Certificate of Origin."
            )
        if self.state == "not_compared":
            parts: list[str] = []
            missing: list[str] = []
            read = [SOURCE_NAMES[name] for name in self.sources if name not in self.unread]
            hints = []
            if "pr_body" in self.unread:
                if self.pr_body_read:
                    parts.append("the PR description was truncated before any pattern matched")
                    hints.append("the full PR description (--pr-body FILE)")
                else:
                    missing.append(SOURCE_NAMES["pr_body"])
                    hints.append("the PR description (--pr-body FILE, or a pull_request event)")
            if "commits" in self.unread:
                missing.append(SOURCE_NAMES["commits"])
                if self.commits is not None and self.commits.read_error:
                    hints.append("the history the commit range needs (fetch-depth: 0)")
                else:
                    hints.append("a commit range (--commits, or review-commits in the Action)")
            declared = (
                f", and the {_join(read)} declare{'s' if len(read) == 1 else ''} no AI assistance"
                if read else ""
            )
            if missing:
                parts.append(f"the {_join(missing)} could not be read")
            return f"Not compared: {_join(parts)}{declared}. To compare, give {_join(hints)}."
        if self.state == "declared_no_evidence":
            return (
                "AI assistance is declared, and no agent evidence was found in the sources "
                "read. Inconclusive: evidence can live elsewhere, such as a session that was "
                "not recorded."
            )
        if self.state == "evidence_not_declared" and self.only_commit_declarations:
            lines = _join([_DECLARATION_SIGNAL_LABELS[name] for name in self.signals])
            return (
                f"The commits declare agent assistance ({lines}), and the PR description has "
                "no matching declaration. Commit messages are not a disclosure source in this "
                "project's settings, so only the PR description counts."
            )
        if self.state == "evidence_not_declared":
            return (
                "Agent evidence was found, and no declaration matched the project's disclosure "
                "settings in the sources read. Evidence alone does not show how much of the "
                "change an agent wrote."
            )
        if self.declared and self.only_commit_declarations:
            lines = _join([_DECLARATION_SIGNAL_LABELS[name] for name in self.signals])
            return (
                f"AI assistance is declared in the PR description, and the commits declare it "
                f"too ({lines}). No other agent evidence was found in the sources read."
            )
        if self.declared:
            return "AI assistance is declared and agent evidence was found."
        return "No AI assistance is declared and no agent evidence was found in the sources read."

    def lines(self, code: Callable[[str], str] | None = None) -> list[tuple[str, str]]:
        """``(label, text)`` pairs for the declared and observed sides."""
        wrap = code or (lambda text: text)
        declared: list[str] = []
        if "pr_body" in self.sources:
            name = "PR description (truncated)" if self.pr_body_truncated else "PR description"
            if not self.pr_body_read:
                declared.append("PR description not read")
            elif self.matched:
                declared.append(f"{name} matches " + ", ".join(wrap(item) for item in self.matched))
            else:
                declared.append(f"{name} matches no pattern")
        if "commits" in self.sources:
            side = self.commits
            if side is None or not side.read:
                declared.append("commit messages not read")
            elif side.declaring:
                kinds = [_DECLARATION_LABELS.get(kind, kind) for kind in side.kinds]
                declared.append(
                    f"{len(side.declaring)} of {_plural(side.commits_read, 'commit')} "
                    f"({', '.join(kinds)})"
                )
            else:
                declared.append(f"no declaration in {_plural(side.commits_read, 'commit')}")
        observed: list[str] = []
        if self.sessions:
            observed.append(
                f"{_plural(len(self.sessions), 'session')} in the review note on the head commit"
                if self.from_note else _plural(len(self.sessions), "linked session")
            )
        evidence = [name for name in self.signals if name not in self.declaration_signals]
        declarations = [name for name in self.signals if name in self.declaration_signals]
        if evidence:
            observed.append(", ".join(SOURCE_LABELS.get(name, name) for name in evidence))
        if declarations:
            observed.append(
                "commit declaration lines ("
                + ", ".join(_DECLARATION_SIGNAL_LABELS[name] for name in declarations) + ")"
            )
        if not observed:
            observed.append("none found")
        if self.weak_sessions:
            count = len(self.weak_sessions)
            observed.append(
                f"{_plural(count, 'session')} in a review note found by a weak link, not counted"
                if self.from_note else
                f"{_plural(count, 'session')} found by a weak link, such as commit time, "
                "not counted"
            )
        rows = [("Declared", "; ".join(declared)), ("Observed", "; ".join(observed))]
        if self.signoffs:
            agents = sorted({agent_name(label) for _, label in self.signoffs})
            commits = len({sha for sha, _ in self.signoffs})
            rows.append(("Signed-off-by", f"{_join(agents)} in {_plural(commits, 'commit')}"))
        return rows

    def to_dict(self) -> dict[str, Any]:
        declared: dict[str, Any] = {"declared": self.declared, "sources": list(self.sources)}
        if "pr_body" in self.sources:
            declared["pr_body"] = {
                "read": self.pr_body_read,
                "from": self.pr_body_from or None,
                "truncated": self.pr_body_truncated,
                "patterns": list(self.patterns),
                "matched": list(self.matched),
            }
        if "commits" in self.sources:
            declared["commits"] = (self.commits or CommitSide(False)).to_dict()
        return {
            "mode": self.mode,
            "graded": self.graded,
            "source": self.config_source,
            "state": self.state,
            "label": self.label,
            "comparison": self.comparison,
            "fails_check": self.fails_check,
            "detail": self.detail,
            "declared": declared,
            "observed": {
                "shows_agent": self.shows_agent,
                "sessions": list(self.sessions),
                "weak_sessions": list(self.weak_sessions),
                "from_note": self.from_note,
                "signals": list(self.signals),
                "declaration_signals": list(self.declaration_signals),
            },
            "not_read": list(self.unread),
            "agent_signoffs": [
                {"commit": sha, "agent": label, "name": agent_name(label)}
                for sha, label in self.signoffs
            ],
        }


def assess_disclosure(
    config: DisclosureConfig,
    linked: Sequence[Any],
    external: ExternalEvidence | None,
    *,
    cwd: str | None = None,
) -> DisclosureResult:
    """Compare what the PR declares with what was observed.

    ``linked`` holds objects with ``session_id`` and ``link``. Only sessions
    linked explicitly, by branch, by the files the PR changes (``file_overlap``),
    by a review note on the head commit, or read from an Entire checkpoint that
    ``--commits`` names count as evidence.
    """
    pr_read = "pr_body" in config.sources and config.pr_body is not None
    matched = tuple(match_patterns(config.pr_body, config.patterns)) if pr_read else ()
    # Sign-offs are read from any --commits range, whichever sources declare.
    commits = read_commit_side(external, cwd)
    commit_source = "commits" in config.sources

    sessions = tuple(item.session_id for item in linked if item.link in _STRONG_LINKS)
    weak = tuple(item.session_id for item in linked if item.link not in _STRONG_LINKS)
    signals: list[str] = []
    declaration_signals: list[str] = []
    for signal in external.signals if external is not None else ():
        if not signal.shows_agent:
            continue
        if declaration_only(signal):
            if commit_source:
                continue
            if signal.source not in declaration_signals:
                declaration_signals.append(signal.source)
        if signal.source not in signals:
            signals.append(signal.source)

    unread = []
    if "pr_body" in config.sources and (
        not pr_read or (config.pr_body_truncated and not matched)
    ):
        unread.append("pr_body")
    if commit_source and not commits.read:
        unread.append("commits")

    declared = bool(matched) or (commit_source and bool(commits.declaring))
    observed = bool(sessions or signals)
    if declared:
        comparison = "consistent" if observed else "declared_no_evidence"
    elif unread:
        comparison = "not_compared"
    else:
        comparison = "evidence_not_declared" if observed else "consistent"
    state = "agent_signoff" if commits.signoffs else comparison
    return DisclosureResult(
        config.mode, state, comparison, config.sources, config.patterns,
        pr_read, config.pr_body_from if pr_read else "", config.pr_body_truncated and pr_read,
        matched, commits, sessions, weak, tuple(signals), tuple(unread), config.source,
        tuple(name for name in declaration_signals if name in signals),
        any(item.link in _NOTE_LINKS for item in linked),
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def add_disclosure_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the disclosure flags shared by ``review`` and ``pr-comment --review``."""
    parser.add_argument(
        "--disclosure", default=None, choices=MODES,
        help="compare the declared AI assistance with the agent evidence: report adds it, "
             "check also fails on evidence, not declared or an agent Signed-off-by "
             "(default: off, or the config file)",
    )
    parser.add_argument(
        "--pr-body", dest="pr_body", default="", metavar="FILE",
        help="PR description to match disclosure patterns in (default: the pull request "
             "event or GitLab CI_MERGE_REQUEST_DESCRIPTION)",
    )


__all__ = [
    "COMMIT_DECLARATIONS",
    "CONFIG_KEYS",
    "DEFAULT_PATTERNS",
    "DisclosureConfig",
    "DisclosureConfigError",
    "DisclosureResult",
    "MODES",
    "SOURCES",
    "STATES",
    "STATE_LABELS",
    "add_disclosure_arguments",
    "agent_name",
    "agent_signoffs",
    "assess_disclosure",
    "declaration_only",
    "match_patterns",
    "parse_config",
    "read_commit_side",
    "read_pr_body",
    "visible_lines",
    "with_pr_body",
]
