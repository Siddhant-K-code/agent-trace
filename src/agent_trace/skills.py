"""Skill adoption evidence: available -> loaded -> followed -> outcome.

This module reports what recorded trace events show about agent skills
(``SKILL.md`` packages).  It deliberately produces **no grades, composite
scores, or verdicts**:

* *available* is a filesystem fact observed **now**, not at session time;
* *loaded* is a recorded tool call, file read, or user prompt;
* *followed* is a set of signals (resource reads, script runs, command
  signature matches), never a judgement that guidance was obeyed or ignored;
* *outcome* lists facts recorded after the load and is never causal.

Prompt text and ``SKILL.md`` bodies are never emitted.  Only skill names,
two-token command signatures, and paths relative to a skill directory are
reported.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import statistics
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, TextIO

from .capture_settings import config_lines
from .cost import parse_since
from .event_data import (
    EDIT_TOOLS as _EDIT_TOOLS,
    PATH_KEYS as _PATH_KEYS,
    editor_access,
    event_arguments,
    event_paths,
    is_editor_view,
)
from .inert import inert
from .models import EventType, SessionMeta, TraceEvent, usable_time
from .review import is_test_argv
from .shell_split import is_break, split_tokens
from .store import TraceStore

SCHEMA_VERSION = 1

# ``skills eval`` runs each case in ``<tmp>/<prefix><case id>-<random>/workspace``.
# The agent records that directory as the session's working directory, which
# is how ``skills --from-*`` tells eval runs from real use.
SKILLS_EVAL_DIR_PREFIX = "agent-strace-skills-eval-"
_SKILLS_EVAL_DIR = re.compile(
    "^" + re.escape(SKILLS_EVAL_DIR_PREFIX) + r"[A-Za-z0-9][A-Za-z0-9._-]*-[a-z0-9_]{8}$"
)


def is_skills_eval_workspace(path: str) -> bool:
    """True when ``path`` is, or is inside, a ``skills eval`` run workspace."""
    parts = re.split(r"[\\/]+", path or "")
    return any(
        _SKILLS_EVAL_DIR.match(part) and parts[index + 1] == "workspace"
        for index, part in enumerate(parts[:-1])
    )


REPO_SKILL_DIRS = (
    ".github/skills",
    ".claude/skills",
    ".agents/skills",
    ".gemini/skills",
    ".codex/skills",
    ".cursor/skills",
)


def _codex_skill_root() -> str:
    """Return the Codex user skill directory for the current environment.

    Codex reads user skills from ``$CODEX_HOME/skills``.  It uses a non-empty
    ``CODEX_HOME`` as given, without expanding ``~``, else ``~/.codex``.  This
    mirrors ``cli._codex_config_dir``, which cannot be imported here because
    cli.py imports this module.  A relative value is joined to the current
    directory, so ``discover_skills`` never expands a leading ``~`` in it.
    """
    codex_home = os.environ.get("CODEX_HOME")
    if not codex_home:
        return "~/.codex/skills"
    root = Path(codex_home, "skills")
    return str(root if root.is_absolute() else Path.cwd() / root)


class _UserSkillDirs(Sequence[str]):
    """User skill directories, resolved again on every read.

    Functions bind ``USER_SKILL_DIRS`` as a default argument at import time,
    so a plain tuple would freeze ``CODEX_HOME`` at that moment.
    """

    def _dirs(self) -> tuple[str, ...]:
        return (
            "~/.copilot/skills",
            "~/.claude/skills",
            "~/.agents/skills",
            "~/.gemini/skills",
            _codex_skill_root(),
            "~/.cursor/skills",
        )

    def __getitem__(self, index):
        return self._dirs()[index]

    def __len__(self) -> int:
        return len(self._dirs())

    def __iter__(self) -> Iterator[str]:
        return iter(self._dirs())

    def __repr__(self) -> str:
        return repr(self._dirs())


USER_SKILL_DIRS: Sequence[str] = _UserSkillDirs()
CONTEXT_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".github/copilot-instructions.md",
)

NOT_MEASURABLE = (
    "Availability is read from the filesystem now, not as it was when the session ran.",
    "Context files (AGENTS.md, CLAUDE.md, GEMINI.md, copilot-instructions.md) are "
    "auto-injected by most agents; their load is not observable from hooks.",
    "Skills injected by a provider without a tool call, file read, or prompt "
    "mention leave no event and are invisible here.",
    "Whether non-command guidance (style, judgement, ordering) was followed is "
    "not observable from tool events.",
    "Model reasoning is not used: summarized or omitted thinking is not reliable evidence.",
    "Outcome facts after a load are not causal; task mix is not controlled.",
)

NEVER_LOADED_CAVEATS = (
    "Availability is not relevance: a skill that was never loaded may simply not "
    "match any task in the window.",
    "Availability reflects today's filesystem, so sessions from before a skill was "
    "installed are over-counted as available.",
    "Skills whose SKILL.md sets disable-model-invocation: true can only be invoked by "
    "the user, so they are listed under user_only_not_invoked instead of never_loaded. "
    "Invocation settings are read from SKILL.md frontmatter now; client settings that "
    "override them are not read.",
    "A hint marks a skill whose description says it is an alias of another skill, or "
    "whose short body only points to another skill. The model may load the other skill "
    "instead. Hints are text pattern matches, not judgements.",
)

HINT_KINDS = ("description_alias", "forwarder")

_AVAILABILITY_NOTES = {
    "recorded": "Availability is the skill list each session recorded when it ran. "
    "Definitions (commands, resources, invocation settings) are read from SKILL.md on disk now.",
    "mixed": "Availability is the skill list each session recorded when it ran; sessions that "
    "recorded none use skill directories on disk now. Definitions are read from SKILL.md on disk now.",
}
_AVAILABILITY_CAVEATS = {
    "recorded": "Availability is the list each session recorded, so skills installed later are "
    "not counted for earlier sessions.",
    "mixed": "Sessions that recorded no skill list use today's filesystem, so for those sessions "
    "skills installed later are over-counted as available.",
}


def _not_measurable(basis: str) -> list[str]:
    lines = list(NOT_MEASURABLE)
    if basis in _AVAILABILITY_NOTES:
        lines[0] = _AVAILABILITY_NOTES[basis]
    return lines


def _never_loaded_caveats(basis: str) -> list[str]:
    lines = list(NEVER_LOADED_CAVEATS)
    if basis in _AVAILABILITY_CAVEATS:
        lines[1] = _AVAILABILITY_CAVEATS[basis]
    return lines

_SKILL_FILE = "SKILL.md"
_MAX_RESOURCE_FILES = 500
_MAX_REPORTED_PATHS = 10
_MAX_COMMAND_CHARS = 100_000

_SKILL_TOOLS = {"skill": ("skill", "command", "name"), "activate_skill": ("name", "skill")}
_SHELL_FENCE_LANGS = frozenset({"bash", "sh", "shell", "zsh", "console", "shell-session", "text"})
_LEADING_KEYWORDS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!", "{", "}", "time", "done", "fi", "esac"})
_SKIPPED_KEYWORDS = frozenset({"for", "case", "select", "function"})
_LOW_SIGNAL_PROGRAMS = frozenset({
    ".", ":", "[", "[[", "alias", "cd", "echo", "eval", "exit", "export", "false",
    "local", "printf", "read", "return", "set", "shift", "sleep", "source", "test",
    "true", "unset", "wait",
})
_INTERPRETERS = frozenset({
    "bash", "bun", "deno", "node", "npx", "perl", "pwsh", "python", "python3",
    "ruby", "sh", "ts-node", "tsx", "uv", "zsh",
})
_READ_PROGRAMS = frozenset({"awk", "bat", "cat", "head", "less", "more", "nl", "sed", "tail"})
_GIT_PAGER_FLAGS = frozenset({"--no-pager", "-P", "--paginate"})
_RESOURCE_PROGRAMS = _READ_PROGRAMS | frozenset({"cp", "diff", "egrep", "grep", "jq", "rg", "rsync", "wc", "yq"})
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_INTERPRETER_VERSION = re.compile(r"^(python|ruby|perl|node)[0-9.]*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*([A-Za-z0-9_+-]*)")
_FENCE_CLOSE = re.compile(r"\s*(`{3,}|~{3,})\s*")
_FRONTMATTER_BOOL = re.compile(r"""(['"]?)(true|false)\1(?:\s+#.*)?""", re.IGNORECASE)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_MARKDOWN_HEADING = re.compile(r"^\s{0,3}#{1,6}(?:\s|$)")
_MARKDOWN_RULE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
# A forwarder body is at most this many substantive lines and words.  Fixed
# limits that define "short"; they are not a similarity threshold.
_MAX_FORWARD_LINES = 3
_MAX_FORWARD_WORDS = 40
_ALIAS_LEAD = re.compile(
    r"\s*(?:(?:this\s+skill|this|it)\s+is\s+|is\s+)?(?:(?:an?|the)\s+)?"
    r"(?:(?:shorthand|short-hand|short\s+form|shortcut|alias|abbreviation|synonym)\s+(?:for|of|to)"
    r"|same\s+as)\s+(?:the\s+)?[`'\"]?[/$]?",
    re.IGNORECASE,
)
_NAME_CONTINUES = re.compile(r"[\w-]|[.:/]\w")


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SkillDefinition:
    """A ``SKILL.md`` found on disk.  ``skill_dir`` is never emitted."""

    name: str
    skill_dir: str
    skill_file: str
    source: str
    source_dir: str
    commands: tuple[str, ...]
    resources: tuple[str, ...]
    model_invocable: bool = True
    user_invocable: bool = True
    # Used only to compute hints; never emitted.
    description: str = field(default="", repr=False, compare=False)
    forward_lines: tuple[str, ...] = field(default=(), repr=False, compare=False)
    # False for a skill a transcript listed whose SKILL.md is not on disk now.
    found: bool = field(default=True, repr=False, compare=False)

    def summary(self) -> dict[str, object]:
        return {
            "name": self.name,
            "source": self.source,
            "dir": self.source_dir,
            "definition_commands": len(self.commands),
            "definition_resources": len(self.resources),
            "model_invocable": self.model_invocable,
            "user_invocable": self.user_invocable,
        }


@dataclass(frozen=True)
class ScannedDir:
    display: str
    source: str
    exists: bool
    skills: int


@dataclass
class SkillCatalog:
    skills: dict[str, SkillDefinition] = field(default_factory=dict)
    also_in: dict[str, list[str]] = field(default_factory=dict)
    scanned: list[ScannedDir] = field(default_factory=list)
    _hints: dict[str, tuple[tuple[str, str], ...]] | None = field(
        default=None, init=False, repr=False, compare=False,
    )

    def by_file(self) -> dict[str, SkillDefinition]:
        return {_real(defn.skill_file): defn for defn in self.skills.values() if defn.skill_file}

    def hints(self) -> dict[str, tuple[tuple[str, str], ...]]:
        """Return ``name -> ((kind, target), ...)``; computed once per catalog."""
        if self._hints is None:
            self._hints = skill_hints(self.skills)
        return self._hints


@dataclass(frozen=True)
class SkillLoad:
    name: str
    method: str  # skill_tool | file_read | user_prompt
    invoked_by: str  # model | user
    detail: str
    event_id: str
    timestamp: float
    seconds_since_start: float
    loaded_before_first_edit: bool | None
    load_succeeded: bool | None

    def to_dict(self) -> dict[str, object]:
        return {
            "method": self.method,
            "invoked_by": self.invoked_by,
            "detail": self.detail,
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "seconds_since_start": round(self.seconds_since_start, 3),
            "loaded_before_first_edit": self.loaded_before_first_edit,
            "load_succeeded": self.load_succeeded,
        }


@dataclass(frozen=True)
class _Segment:
    """One simple command with paths pre-resolved against its effective cwd.

    Candidate paths are ``(resolved, bare)`` pairs; ``bare`` marks a token
    without a path separator, which only counts when it names a known
    resource of the skill.
    """

    signature: str
    script: tuple[str, bool] | None
    resources: tuple[tuple[str, bool], ...]


@dataclass(frozen=True)
class _Prepared:
    """Per-event facts computed once and shared by every loaded skill."""

    event: TraceEvent
    paths: tuple[str, ...]
    segments: tuple[_Segment, ...]
    is_test: bool


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #


def _expanduser(path: str) -> str:
    try:
        return os.path.expanduser(path)
    except (OSError, ValueError):
        return path


def _real(path: str | os.PathLike[str]) -> str:
    try:
        return os.path.realpath(os.path.expanduser(str(path)))
    except (OSError, ValueError):
        return ""


def _display_path(path: str) -> str:
    home = os.path.expanduser("~")
    if path == home or path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def _frontmatter_name(text: str) -> str:
    """Return the ``name`` in the frontmatter of SKILL.md *text*, or ``""``.

    Lines end only at CRLF, CR or LF, as in YAML, and a byte order mark
    before the first ``---`` is dropped. Another character str.splitlines()
    ends a line at, such as U+2028 in a description, stays in its line as
    text, so it cannot start a key.
    """
    lines = config_lines(text)
    if lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        match = re.match(r"^name\s*:\s*(.*?)\s*$", line)
        if match:
            value = match.group(1)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            return value.strip()
    return ""


def _split_frontmatter(text: str) -> tuple[list[str], list[str]]:
    """Return ``(frontmatter lines, body lines)``, scanning like ``_frontmatter_name``.

    Frontmatter without a closing ``---`` runs to the end, leaving no body.
    """
    lines = config_lines(text)
    if lines[0].strip() != "---":
        return [], lines
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return lines[1:index], lines[index + 1:]
    return lines[1:], []


def _frontmatter_bool(lines: list[str], key: str, default: bool) -> bool:
    """Read a top-level ``key: true|false``.  The first occurrence wins.

    Accepts true/false in any case, quoted or not, with an optional trailing
    comment.  Anything else (including YAML's yes/no/on/off) keeps the default.
    """
    pattern = re.compile(rf"^{re.escape(key)}\s*:(.*)$")
    for line in lines:
        match = pattern.match(line)
        if match:
            value = _FRONTMATTER_BOOL.fullmatch(match.group(1).strip())
            return value.group(2).lower() == "true" if value else default
    return default


def _frontmatter_description(lines: list[str]) -> str:
    """Read the top-level ``description``: plain, quoted, folded or literal."""
    for index, line in enumerate(lines):
        match = re.match(r"^description\s*:(.*)$", line)
        if not match:
            continue
        value = match.group(1).strip()
        continuation = []
        for follow in lines[index + 1:]:
            if follow.strip() and not follow[:1].isspace():
                break
            continuation.append(follow.strip())
        parts = continuation if value[:1] in ("|", ">") else [value, *continuation]
        text = " ".join(" ".join(parts).split())
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
            text = text[1:-1].strip()
        return text
    return ""


def _short_body_lines(body: list[str]) -> tuple[str, ...]:
    """Return the substantive lines of a short body without code, else ``()``.

    Blank lines, headings, horizontal rules and HTML comments are not
    substantive.  "Short" is at most ``_MAX_FORWARD_LINES`` lines and
    ``_MAX_FORWARD_WORDS`` words.
    """
    lines: list[str] = []
    for line in _HTML_COMMENT.sub("", "\n".join(body)).splitlines():
        if _FENCE.match(line):
            return ()
        if not line.strip() or _MARKDOWN_HEADING.match(line) or _MARKDOWN_RULE.match(line):
            continue
        lines.append(line.strip())
    if not lines or len(lines) > _MAX_FORWARD_LINES:
        return ()
    if sum(len(line.split()) for line in lines) > _MAX_FORWARD_WORDS:
        return ()
    return tuple(lines)


def _reference_pattern(name: str) -> re.Pattern[str]:
    """Match a formatted reference to skill ``name``, never a bare word.

    Accepted forms: a backtick span holding ``name``, ``/name`` or ``$name``;
    ``"name"``; ``'name'``; ``/name``; ``$name``; ``name skill``; ``Skill(name)``.
    """
    n = re.escape(name)
    end = r"(?![\w-]|[.:/]\w)"
    return re.compile(
        rf"(?<!`)`[/$]?{n}`(?!`)"
        rf"|(?P<quote>[\"']){n}(?P=quote)"
        rf"|(?<![\w./~-])/{n}{end}"
        rf"|(?<![\w$])\${n}{end}"
        rf"|(?<![\w./$-]){n}\s+(?i:skills?)\b"
        rf"|\bSkill\([`'\"]?{n}[`'\"]?\)"
    )


def _description_alias(description: str, own: str, names: Iterable[str]) -> str:
    """Return the skill a description says this one is shorthand for, else ``""``."""
    match = _ALIAS_LEAD.match(description)
    if not match:
        return ""
    start = match.end()
    best = ""
    for name in names:
        if name == own or len(name) <= len(best) or not description.startswith(name, start):
            continue
        if not _NAME_CONTINUES.match(description, start + len(name)):
            best = name
    return best


def _forward_target(lines: tuple[str, ...], own: str, patterns: Mapping[str, re.Pattern[str]]) -> str:
    """Return the one skill every line references, else ``""``."""
    target = ""
    for line in lines:
        refs = {name for name, pattern in patterns.items() if name != own and pattern.search(line)}
        if len(refs) != 1:
            return ""
        (ref,) = refs
        if target and ref != target:
            return ""
        target = ref
    return target


def skill_hints(skills: Mapping[str, SkillDefinition]) -> dict[str, tuple[tuple[str, str], ...]]:
    """Return alias and forwarder hints as ``name -> ((kind, target), ...)``.

    * ``description_alias``: the description starts by saying the skill is
      shorthand for, an alias of, or the same as another discovered skill.
    * ``forwarder``: the body is short, has no code block, and every
      substantive line references the same single other discovered skill.

    Names match exactly (case-sensitive).  No similarity scoring.
    """
    names = sorted(skills)
    patterns: dict[str, re.Pattern[str]] | None = None
    hints: dict[str, tuple[tuple[str, str], ...]] = {}
    for name in names:
        definition = skills[name]
        found: list[tuple[str, str]] = []
        alias = _description_alias(definition.description, name, names)
        if alias:
            found.append(("description_alias", alias))
        if definition.forward_lines:
            if patterns is None:
                patterns = {other: _reference_pattern(other) for other in names}
            target = _forward_target(definition.forward_lines, name, patterns)
            if target:
                found.append(("forwarder", target))
        if found:
            hints[name] = tuple(found)
    return hints


def extract_skill_commands(text: str) -> tuple[str, ...]:
    """Return sorted unique command signatures from fenced shell blocks."""
    signatures: set[str] = set()
    fence = ""
    capture = False
    lines: list[str] = []
    for line in text.splitlines():
        if not fence:
            match = _FENCE.match(line)
            if match:
                fence = match.group(1)[0]
                capture = match.group(2).lower() in _SHELL_FENCE_LANGS
                lines = []
            continue
        if _FENCE_CLOSE.fullmatch(line) and line.strip()[0] == fence:
            if capture:
                signatures.update(command_signatures(_strip_prompts("\n".join(lines))))
            fence = ""
            continue
        if capture:
            lines.append(line)
    return tuple(sorted(signatures))


def _strip_prompts(block: str) -> str:
    cleaned = []
    for line in block.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("$ "):
            stripped = stripped[2:]
        elif stripped.startswith("> ") or stripped.startswith("% "):
            stripped = stripped[2:]
        cleaned.append(stripped)
    return "\n".join(cleaned)


def _skill_resources(skill_dir: Path, skill_file: Path) -> tuple[str, ...]:
    resources: list[str] = []
    root = str(skill_dir)
    for current, dirs, files in os.walk(root):
        # A nested SKILL.md belongs to a different skill; never count it here.
        dirs[:] = sorted(
            d for d in dirs
            if not d.startswith(".")
            and d != "node_modules"
            and not os.path.isfile(os.path.join(current, d, _SKILL_FILE))
        )
        for name in sorted(files):
            if name.startswith("."):
                continue
            full = os.path.join(current, name)
            if os.path.abspath(full) == os.path.abspath(skill_file):
                continue
            resources.append(os.path.relpath(full, root))
            if len(resources) >= _MAX_RESOURCE_FILES:
                return tuple(resources)
    return tuple(resources)


def _load_definition(skill_file: Path, source: str, source_dir: str) -> SkillDefinition | None:
    try:
        text = skill_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    skill_dir = skill_file.parent
    name = _frontmatter_name(text) or skill_dir.name
    frontmatter, body = _split_frontmatter(text)
    return SkillDefinition(
        name=name,
        skill_dir=_real(skill_dir),
        skill_file=_real(skill_file),
        source=source,
        source_dir=source_dir,
        commands=extract_skill_commands(text),
        resources=_skill_resources(skill_dir, skill_file),
        model_invocable=not _frontmatter_bool(frontmatter, "disable-model-invocation", False),
        user_invocable=_frontmatter_bool(frontmatter, "user-invocable", True),
        description=_frontmatter_description(frontmatter),
        forward_lines=_short_body_lines(body),
    )


def _definitions_in(directory: Path, source: str, display: str) -> list[SkillDefinition]:
    found: list[SkillDefinition] = []
    # os.path.isfile/isdir return False on any OSError (e.g. EACCES); pathlib's
    # methods re-raise some errnos before Python 3.13.
    root_file = directory / _SKILL_FILE
    if os.path.isfile(root_file):
        definition = _load_definition(root_file, source, display)
        if definition:
            found.append(definition)
    try:
        children = sorted(directory.iterdir())
    except OSError:
        return found
    for child in children:
        candidate = child / _SKILL_FILE
        if not child.name.startswith(".") and os.path.isdir(child) and os.path.isfile(candidate):
            definition = _load_definition(candidate, source, display)
            if definition:
                found.append(definition)
    return found


def discover_skills(
    workspace: str | os.PathLike[str] | None,
    extra_dirs: Iterable[str] = (),
    *,
    user_dirs: Iterable[str] = USER_SKILL_DIRS,
) -> SkillCatalog:
    """Discover skills from repo, user, and extra directories.

    Precedence for duplicate names is repo, then user, then extra.  Later
    duplicates are recorded in ``also_in`` instead of replacing the first.
    """
    catalog = SkillCatalog()
    candidates: list[tuple[Path, str, str]] = []
    if workspace:
        root = Path(os.path.expanduser(str(workspace)))
        for rel in REPO_SKILL_DIRS:
            candidates.append((root / rel, "repo", rel))
    for user_dir in user_dirs:
        candidates.append((Path(os.path.expanduser(user_dir)), "user", _display_path(os.path.expanduser(user_dir))))
    for extra in extra_dirs:
        expanded = os.path.abspath(os.path.expanduser(extra))
        candidates.append((Path(expanded), "extra", _display_path(expanded)))

    seen_dirs: set[str] = set()
    for directory, source, display in candidates:
        exists = os.path.isdir(directory)
        key = _real(directory) if exists else str(directory)
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        definitions = _definitions_in(directory, source, display) if exists else []
        catalog.scanned.append(ScannedDir(display=display, source=source, exists=exists, skills=len(definitions)))
        for definition in definitions:
            if definition.name in catalog.skills:
                catalog.also_in.setdefault(definition.name, []).append(display)
            else:
                catalog.skills[definition.name] = definition
    return catalog


def context_files(workspace: str | os.PathLike[str] | None) -> list[dict[str, object]]:
    root = Path(os.path.expanduser(str(workspace))) if workspace else None
    return [
        {
            "path": rel,
            "present": bool(root and os.path.isfile(root / rel)),
            "load_observable": False,
        }
        for rel in CONTEXT_FILES
    ]


# --------------------------------------------------------------------------- #
# Shell parsing
# --------------------------------------------------------------------------- #


def _tokenize(command: str) -> list[str]:
    return split_tokens(command[:_MAX_COMMAND_CHARS])[0]


def _segments(command: str) -> list[list[str]]:
    """Split a shell command into simple-command word lists.

    Leading env assignments, ``env``, ``sudo`` (and its flags), and shell
    keywords are stripped.  Words stop at the first redirection operator.
    """
    segments: list[list[str]] = []
    current: list[str] = []
    for token in _tokenize(command):
        if is_break(token):
            if current:
                segments.append(current)
            current = []
        else:
            current.append(token)
    if current:
        segments.append(current)

    cleaned: list[list[str]] = []
    for words in segments:
        while words and words[0] in _LEADING_KEYWORDS:
            words = words[1:]
        if not words or words[0] in _SKIPPED_KEYWORDS:
            continue
        while words and (_ENV_ASSIGNMENT.match(words[0]) or words[0] == "env"):
            words = words[1:]
        if words and words[0] == "sudo":
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[1:]
        if words and _program_name(words[0]) == "git":
            # Display-only pager flags do not change which git command ran.
            while len(words) > 1 and words[1] in _GIT_PAGER_FLAGS:
                words = [words[0]] + words[2:]
        trimmed: list[str] = []
        for word in words:
            if word and set(word) <= set("<>&"):
                break
            trimmed.append(word)
        if trimmed:
            cleaned.append(trimmed)
    return cleaned


def _signature(words: list[str]) -> str:
    program = words[0]
    if (
        not program
        or program in _LOW_SIGNAL_PROGRAMS
        or program.startswith(("$", "#", "<", "{"))
    ):
        return ""
    return " ".join(words[:2])


def command_signatures(command: str) -> list[str]:
    """Return normalized two-token signatures for each simple command."""
    signatures = []
    for words in _segments(command):
        signature = _signature(words)
        if signature:
            signatures.append(signature)
    return signatures


def _program_name(word: str) -> str:
    base = os.path.basename(word)
    match = _INTERPRETER_VERSION.match(base)
    return match.group(1) if match else base


def _resolve(token: str, cwd: str) -> str:
    if "\x00" in token or "\x00" in cwd:
        return ""
    if token.startswith("file://"):
        token = token[len("file://"):]
    expanded = _expanduser(token)
    if not os.path.isabs(expanded):
        if not cwd:
            return ""
        expanded = os.path.join(cwd, expanded)
    return _real(os.path.normpath(expanded))


def _inside(path: str, directory: str) -> bool:
    return bool(path) and bool(directory) and path != directory and path.startswith(directory.rstrip(os.sep) + os.sep)


def _is_skill_file(token: str) -> bool:
    return "\x00" not in token and re.split(r"[\\/]", token)[-1] == _SKILL_FILE


def _looks_like_path(token: str) -> bool:
    return "/" in token or token.startswith(("~", ".")) or _is_skill_file(token)


# --------------------------------------------------------------------------- #
# Event helpers
# --------------------------------------------------------------------------- #


def _coerce_timestamp(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return None
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _sanitize_events(events: Iterable[TraceEvent]) -> tuple[list[TraceEvent], int]:
    """Return events with well-typed fields, plus the count of unusable events.

    Trace files are not schema-checked on load, so ``data`` may be a non-dict,
    ``timestamp`` a string, or ids non-strings.  Events whose timestamp cannot
    be read as a finite number are skipped; other fields are normalized.
    """
    clean: list[TraceEvent] = []
    skipped = 0
    for event in events:
        if not isinstance(event, TraceEvent) or not isinstance(event.event_type, EventType):
            skipped += 1
            continue
        timestamp = _coerce_timestamp(event.timestamp)
        if timestamp is None:
            skipped += 1
            continue
        changes: dict[str, Any] = {}
        if type(event.timestamp) not in (int, float):
            changes["timestamp"] = timestamp
        if not isinstance(event.data, dict):
            changes["data"] = {}
        if not isinstance(event.event_id, str):
            changes["event_id"] = ""
        if not isinstance(event.parent_id, str):
            changes["parent_id"] = ""
        clean.append(replace(event, **changes) if changes else event)
    return clean, skipped


def _tool_name(event: TraceEvent) -> str:
    return str(event.data.get("tool_name") or event.data.get("tool") or "")


def _event_command(event: TraceEvent) -> str:
    if event.event_type != EventType.TOOL_CALL:
        return ""
    if _tool_name(event).lower() in _SKILL_TOOLS:
        return ""
    args = event_arguments(event)
    command = args.get("command") or args.get("cmd") or event.data.get("command")
    if isinstance(command, (list, tuple)) and all(isinstance(part, str) for part in command):
        return shlex.join(command)
    return command if isinstance(command, str) else ""


def _event_paths(event: TraceEvent) -> list[str]:
    if event.event_type == EventType.FILE_READ:
        source: Mapping[str, Any] = event.data
    elif event.event_type == EventType.TOOL_CALL:
        name = _tool_name(event).lower()
        if name in _EDIT_TOOLS or name in _SKILL_TOOLS:
            return []
        source = event_arguments(event)
    else:
        return []
    paths = []
    for key in _PATH_KEYS:
        value = source.get(key)
        if isinstance(value, str) and value:
            paths.append(value)
    return paths


def _is_edit(event: TraceEvent) -> bool:
    if event.event_type == EventType.FILE_WRITE:
        return True
    if event.event_type != EventType.TOOL_CALL:
        return False
    name = _tool_name(event).lower()
    # A text editor view reads the file (see editor_access).
    return name in _EDIT_TOOLS and editor_access(event, name) != "read"


def _session_cwd(events: list[TraceEvent]) -> str:
    for event in events:
        if event.event_type == EventType.SESSION_START:
            cwd = event.data.get("cwd")
            if isinstance(cwd, str) and cwd:
                return cwd
    return ""


# Lower-cased names of tools that read the files their path arguments name.
READ_TOOLS = frozenset({"get_file_contents", "open_file", "read", "read_file", "view"})


def shell_reads(command: str, cwd: str) -> list[tuple[str, str]]:
    """Return ``(word, resolved)`` for each file a shell command reads, once each.

    The command is parsed the way a skill load is. A simple command that runs
    a read program reads each word after the program that is not an option.
    ``sed -i`` edits, so it reads nothing. ``cd`` changes the directory that
    later words resolve against.
    """
    reads: list[tuple[str, str]] = []
    effective = cwd
    for words in _segments(command):
        program = _program_name(words[0])
        if program == "cd" and len(words) > 1:
            effective = _resolve(words[1], effective) or effective
            continue
        if program not in _READ_PROGRAMS:
            continue
        if program == "sed" and any(word.startswith("-i") for word in words[1:]):
            continue
        for word in words[1:]:
            if word and not word.startswith("-"):
                reads.append((word, _resolve(word, effective)))
    return list(dict.fromkeys(read for read in reads if read[1]))


def file_reads(event: TraceEvent, cwd: str) -> list[tuple[str, str]]:
    """Return ``(as_stored, resolved)`` for each file *event* reads, once each.

    An event reads the path of a FILE_READ event, each path argument of a
    call to a READ_TOOLS tool or of an editor call whose command is "view",
    and each file a shell read in its command names (see :func:`shell_reads`).
    Relative paths resolve against *cwd*.
    """
    if not isinstance(event.data, Mapping):
        return []
    name = _tool_name(event).lower()
    reads: list[tuple[str, str]] = []
    if event.event_type == EventType.FILE_READ or (
        event.event_type == EventType.TOOL_CALL and (name in READ_TOOLS or is_editor_view(event, name))
    ):
        reads.extend((raw, _resolve(raw, cwd)) for raw in event_paths(event, name))
    reads.extend(shell_reads(_event_command(event), cwd))
    return list(dict.fromkeys(read for read in reads if read[1]))


def _linked_results(events: list[TraceEvent]) -> dict[str, TraceEvent]:
    linked: dict[str, TraceEvent] = {}
    for event in events:
        if event.parent_id and event.event_type in (EventType.TOOL_RESULT, EventType.ERROR):
            linked.setdefault(event.parent_id, event)
    return linked


def _result_facts(result: TraceEvent | None) -> dict[str, object]:
    if result is None:
        return {"linked_result": None, "exit_code": None, "success": None}
    exit_code = result.data.get("exit_code")
    success = result.data.get("success")
    return {
        "linked_result": "error" if result.event_type == EventType.ERROR else "tool_result",
        "exit_code": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
        "success": success if isinstance(success, bool) else None,
    }


def _load_succeeded(result: TraceEvent | None) -> bool | None:
    facts = _result_facts(result)
    if facts["linked_result"] is None:
        return None
    if facts["linked_result"] == "error" or facts["success"] is False:
        return False
    exit_code = facts["exit_code"]
    if isinstance(exit_code, int) and exit_code != 0:
        return False
    return True


# --------------------------------------------------------------------------- #
# Per-session analysis
# --------------------------------------------------------------------------- #


def _skill_call_argument(event: TraceEvent) -> str:
    """Return the skill argument of a dedicated skill tool call, as stored.

    The call is a ``tool_call`` of a tool in ``_SKILL_TOOLS``: Claude Code's
    and GitHub Copilot CLI's ``Skill``/``skill`` or Gemini CLI's
    ``activate_skill``. The argument is the first of the tool's keys whose
    value is a string that is not blank. Anything else gives "".
    """
    if event.event_type != EventType.TOOL_CALL or not isinstance(event.data, Mapping):
        return ""
    keys = _SKILL_TOOLS.get(_tool_name(event).lower())
    if keys is None:
        return ""
    args = event_arguments(event)
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def skill_call_name(event: TraceEvent) -> str:
    """Return the skill a dedicated skill tool call names, or "".

    The name is the call's skill argument (see ``_skill_call_argument``)
    without surrounding spaces or a leading ``/`` or ``$``, as the
    ``skills`` report reads it. A plugin skill keeps its ``plugin:`` prefix:
    no skill catalog is read. The name comes from the call alone, so a call
    whose skill failed to load still has it.
    """
    value = _skill_call_argument(event)
    return _match_skill_name(value, ()).strip() if value else ""


def _match_skill_name(raw: str, known: Iterable[str]) -> str:
    candidate = raw.strip().lstrip("/$")
    known_set = set(known)
    if candidate in known_set:
        return candidate
    if ":" in candidate:
        tail = candidate.rsplit(":", 1)[1]
        if tail in known_set:
            return tail
    return candidate


# Claude Code transcripts store "/name args" as <command-name>/name</command-name>.
_CLAUDE_COMMAND_NAME = re.compile(r"<command-name>\s*(/[^<\s]+)\s*</command-name>")


def _prompt_loads(prompt: str, names: Iterable[str]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    stripped = prompt.lstrip()
    if stripped.startswith("<command-"):
        tagged = _CLAUDE_COMMAND_NAME.search(stripped)
        if tagged:
            stripped = tagged.group(1)
    first = re.match(r"^/(?:[A-Za-z0-9_.-]+:)?([A-Za-z0-9_.-]+)(?=\s|$)", stripped)
    for name in sorted(names):
        if first and first.group(1) == name:
            found.append((name, "slash_command"))
        elif re.search(r"(?<![\w$])\$" + re.escape(name) + r"(?![\w-])", prompt):
            found.append((name, "dollar_mention"))
    return found


def _find_loads(
    ordered: list[tuple[int, TraceEvent]],
    catalog: SkillCatalog,
    cwd: str,
    recorded: bool = False,
) -> list[tuple[str, str, str, str, int, TraceEvent]]:
    """Return (name, method, invoked_by, detail, index, event) tuples.

    ``recorded`` means the catalog is the skill list the session recorded.
    """
    loads = []
    by_file = catalog.by_file()
    names = list(catalog.skills)
    for index, event in ordered:
        if event.event_type == EventType.USER_PROMPT:
            prompt = event.data.get("prompt")
            if isinstance(prompt, str) and prompt:
                for name, detail in _prompt_loads(prompt, names):
                    loads.append((name, "user_prompt", "user", detail, index, event))
            continue

        tool = _tool_name(event).lower()
        if event.event_type == EventType.TOOL_CALL and tool in _SKILL_TOOLS:
            value = _skill_call_argument(event)
            if value:
                name = _match_skill_name(value, names)
                loads.append((name, "skill_tool", "model", tool, index, event))
            continue

        for raw in _event_paths(event):
            if _is_skill_file(raw):
                name = _skill_name_for_path(raw, cwd, by_file, catalog, recorded)
                if name is not None:
                    loads.append((name, "file_read", "model", "read_tool", index, event))
                break
        else:
            command = _event_command(event)
            if command:
                for name in _shell_skill_reads(command, cwd, by_file, catalog, recorded):
                    loads.append((name, "file_read", "model", "shell_read", index, event))
    return loads


def _skill_name_for_path(
    raw: str, cwd: str, by_file: Mapping[str, SkillDefinition], catalog: SkillCatalog, recorded: bool,
) -> str | None:
    """Name the skill a SKILL.md read loads, or ``None`` when it loads none.

    When the session recorded its skill list, only a listed skill counts: a
    SKILL.md read by its recorded path, or by directory name when no path is
    known.  Other SKILL.md reads (for example, editing skills in a repo) are
    file reads, not loads.  Unresolved paths such as ``$d/SKILL.md`` load none.
    """
    resolved = _resolve(raw, cwd)
    if resolved in by_file:
        return by_file[resolved].name
    source = resolved or os.path.normpath(_expanduser(raw))
    parent = os.path.basename(os.path.dirname(source))
    if not parent or re.search(r"[$*?{}\[\]`]", parent):
        return None
    if recorded:
        definition = catalog.skills.get(parent)
        return parent if definition is not None and not definition.skill_file else None
    return parent


def _shell_skill_reads(
    command: str, cwd: str, by_file: Mapping[str, SkillDefinition], catalog: SkillCatalog, recorded: bool,
) -> list[str]:
    names: list[str] = []
    effective = cwd
    for words in _segments(command):
        program = _program_name(words[0])
        if program == "cd" and len(words) > 1:
            effective = _resolve(words[1], effective) or effective
            continue
        if program not in _READ_PROGRAMS:
            continue
        if program == "sed" and any(word.startswith("-i") for word in words[1:]):
            continue
        for word in words[1:]:
            if _is_skill_file(word) and not word.startswith("-"):
                name = _skill_name_for_path(word, effective, by_file, catalog, recorded)
                if name is not None and name not in names:
                    names.append(name)
    return names


def _empty_signals() -> dict[str, dict[str, object]]:
    return {
        "resource_read": {"count": 0, "paths": []},
        "script_run": {"count": 0, "paths": []},
        "command_match": {"count": 0, "signatures": [], "by_signature": {}},
    }


def _candidate(token: str, effective: str) -> tuple[str, bool] | None:
    """Return ``(resolved, bare)`` for a command argument, or ``None``."""
    if not token or token.startswith("-"):
        return None
    if _looks_like_path(token):
        resolved = _resolve(token, effective)
        return (resolved, False) if resolved else None
    if not effective or "\x00" in token:
        return None
    # A bare name (e.g. after ``cd <skill dir>``) is joined, not resolved; it
    # only counts later if it names a known resource of the skill.
    return os.path.join(effective, token), True


def _segment_candidates(words: list[str], program: str, effective: str) -> _Segment:
    script = None
    if _looks_like_path(words[0]):
        resolved = _resolve(words[0], effective)
        script = (resolved, False) if resolved else None
    elif program in _INTERPRETERS:
        for word in words[1:]:
            if word.startswith("-") or word == "run":
                continue
            script = _candidate(word, effective)
            break
    resources: tuple[tuple[str, bool], ...] = ()
    if program in _RESOURCE_PROGRAMS and not (
        program == "sed" and any(word.startswith("-i") for word in words[1:])
    ):
        resources = tuple(
            candidate for candidate in (_candidate(word, effective) for word in words[1:]) if candidate
        )
    return _Segment(signature=_signature(words), script=script, resources=resources)


def _prepare_event(event: TraceEvent, cwd: str, *, resolve: bool) -> _Prepared:
    """Parse one event once.  Paths are only resolved when ``resolve`` is set."""
    paths: tuple[str, ...] = ()
    if resolve:
        paths = tuple(path for path in (_resolve(raw, cwd) for raw in _event_paths(event)) if path)
    segments: list[_Segment] = []
    is_test = False
    if event.event_type == EventType.TOOL_CALL:
        is_test = event.data.get("is_test") is True or event.data.get("category") == "test"
        command = _event_command(event)
        effective = cwd
        for words in _segments(command) if command else []:
            if not is_test and is_test_argv(words):
                is_test = True
            if not resolve:
                continue
            program = _program_name(words[0])
            if program == "cd" and len(words) > 1:
                effective = _resolve(words[1], effective) or effective
                continue
            segments.append(_segment_candidates(words, program, effective))
    return _Prepared(event=event, paths=paths, segments=tuple(segments), is_test=is_test)


def _follow_signals(
    definition: SkillDefinition | None,
    load_event: TraceEvent,
    after: list[_Prepared],
) -> dict[str, object]:
    """Report follow signals after a load.  Never a verdict."""
    base: dict[str, object] = {
        "status": "not_measurable",
        "reason": None,
        "signals": _empty_signals(),
        "seconds_to_first_signal": None,
        "first_signal_before_next_prompt": None,
    }
    if definition is None:
        base["reason"] = "definition_not_found"
        return base
    if not definition.commands and not definition.resources:
        base["reason"] = "definition_has_no_commands_or_resources"
        return base

    commands = set(definition.commands)
    resource_set = frozenset(definition.resources)
    skill_dir = definition.skill_dir
    skill_file = definition.skill_file
    signals = _empty_signals()
    by_signature: dict[str, int] = {}
    first_ts: float | None = None
    prompt_seen = False
    first_before_prompt: bool | None = None

    def relative(candidate: tuple[str, bool]) -> str:
        resolved, bare = candidate
        if resolved == skill_file or not _inside(resolved, skill_dir):
            return ""
        rel = os.path.relpath(resolved, skill_dir)
        return "" if bare and rel not in resource_set else rel

    def record(kind: str, rel_path: str) -> None:
        bucket = signals[kind]
        bucket["count"] = int(bucket["count"]) + 1
        paths = bucket["paths"]
        if rel_path not in paths and len(paths) < _MAX_REPORTED_PATHS:
            paths.append(rel_path)

    for prepared in after:
        event = prepared.event
        if event.event_type == EventType.USER_PROMPT:
            prompt_seen = True
            continue
        observed = False
        for resolved in prepared.paths:
            rel = relative((resolved, False))
            if rel:
                record("resource_read", rel)
                observed = True
                break

        matched_here: set[str] = set()
        for segment in prepared.segments:
            if segment.signature and segment.signature in commands:
                matched_here.add(segment.signature)
            if segment.script:
                rel = relative(segment.script)
                if rel:
                    record("script_run", rel)
                    observed = True
                    continue
            for candidate in segment.resources:
                rel = relative(candidate)
                if rel:
                    record("resource_read", rel)
                    observed = True
                    break
        if matched_here:
            signals["command_match"]["count"] = int(signals["command_match"]["count"]) + 1
            for signature in matched_here:
                by_signature[signature] = by_signature.get(signature, 0) + 1
            observed = True
        if observed and first_ts is None:
            first_ts = event.timestamp
            first_before_prompt = not prompt_seen

    signals["command_match"]["signatures"] = sorted(by_signature)
    signals["command_match"]["by_signature"] = dict(sorted(by_signature.items()))
    base["signals"] = signals
    base["status"] = "signals_observed" if first_ts is not None else "no_signal"
    if first_ts is not None:
        base["seconds_to_first_signal"] = round(max(0.0, first_ts - load_event.timestamp), 3)
        base["first_signal_before_next_prompt"] = first_before_prompt
    return base


def _outcome(
    after: list[_Prepared],
    linked: Mapping[str, TraceEvent],
) -> dict[str, object]:
    tests = [prepared.event for prepared in after if prepared.is_test]
    last_test = None
    if tests:
        from .reviewability import runner_summaries

        last = tests[-1]
        result = linked.get(last.event_id)
        last_test = {
            "event_id": last.event_id,
            **_result_facts(result),
            "runner_summary": runner_summaries(_event_command(last), result),
        }
    return {
        "tests_run": len(tests),
        "last_test": last_test,
        "errors": sum(1 for prepared in after if _is_error(prepared.event)),
        "session_end_recorded": any(prepared.event.event_type == EventType.SESSION_END for prepared in after),
    }


def _is_error(event: TraceEvent) -> bool:
    """An error event, or a failed tool result as transcript readers record it.

    Hooks record a failed tool call as an ERROR event; transcripts record it as
    a TOOL_RESULT with ``success: false``, ``is_error: true`` or a non-zero exit.
    """
    if event.event_type == EventType.ERROR:
        return True
    if event.event_type != EventType.TOOL_RESULT:
        return False
    data = event.data
    exit_code = data.get("exit_code")
    return (
        data.get("success") is False
        or data.get("is_error") is True
        or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
    )


def _session_facts(prepared: list[_Prepared]) -> dict[str, bool]:
    return {
        "tests_run": any(item.is_test for item in prepared),
        "errors": any(_is_error(item.event) for item in prepared),
        "session_end_recorded": any(item.event.event_type == EventType.SESSION_END for item in prepared),
    }


def _recorded_skills(events: Iterable[TraceEvent]) -> list[Mapping[str, Any]] | None:
    """Return the skill list a transcript importer recorded, or ``None``."""
    for event in events:
        if event.event_type != EventType.SESSION_START or event.data.get("availability") != "recorded":
            continue
        entries = event.data.get("available_skills")
        if isinstance(entries, list):
            return [
                entry for entry in entries
                if isinstance(entry, Mapping) and isinstance(entry.get("name"), str) and entry["name"].strip()
            ]
    return None


def _recorded_catalog(
    entries: list[Mapping[str, Any]],
    fs_catalog: SkillCatalog,
    cache: dict[str, SkillDefinition | None],
) -> SkillCatalog:
    """Build a catalog of exactly the recorded skills.

    Each entry is matched to a SKILL.md by its recorded path, else by name
    against the skill directories on disk, so follow signals still work.
    An entry with no SKILL.md on disk now is kept with ``found=False``.
    """
    by_file = fs_catalog.by_file()
    catalog = SkillCatalog(scanned=list(fs_catalog.scanned))
    for entry in entries:
        name = entry["name"].strip()
        if name in catalog.skills:
            continue
        recorded_source = str(entry.get("source") or "recorded")
        raw_path = entry.get("path")
        path = _real(raw_path) if isinstance(raw_path, str) and raw_path.strip() else ""
        if path and os.path.isdir(path):
            path = os.path.join(path, _SKILL_FILE)
        definition: SkillDefinition | None = None
        if path:
            definition = by_file.get(path)
            if definition is None:
                if path not in cache:
                    cache[path] = _load_definition(
                        Path(path), recorded_source, _display_path(os.path.dirname(os.path.dirname(path))),
                    ) if os.path.isfile(path) else None
                definition = cache[path]
        else:
            definition = fs_catalog.skills.get(name) or fs_catalog.skills.get(name.rsplit(":", 1)[-1])
        if definition is None:
            definition = SkillDefinition(
                name=name,
                skill_dir=os.path.dirname(path) if path else "",
                skill_file=path,
                source=recorded_source,
                source_dir=_display_path(os.path.dirname(os.path.dirname(path))) if path else "",
                commands=(),
                resources=(),
                found=False,
            )
        else:
            definition = replace(definition, name=name)
        if entry.get("listed") is True and not definition.model_invocable:
            # The agent listed it to the model, so the model could load it.
            definition = replace(definition, model_invocable=True)
        catalog.skills[name] = definition
    return catalog


def analyze_session(
    events: list[TraceEvent],
    *,
    session_id: str = "",
    started_at: float | None = None,
    workspace: str = "",
    extra_dirs: Iterable[str] = (),
    user_dirs: Iterable[str] = USER_SKILL_DIRS,
    catalog: SkillCatalog | None = None,
    definition_cache: dict[str, SkillDefinition | None] | None = None,
) -> dict[str, Any]:
    """Build the available -> loaded -> followed -> outcome report for one session."""
    events, skipped = _sanitize_events(events)
    ordered = sorted(enumerate(events), key=lambda pair: (pair[1].timestamp, pair[0]))
    session_cwd = _session_cwd([event for _, event in ordered])
    cwd = session_cwd or workspace or os.getcwd()
    cwd_source = "session_start" if session_cwd else ("--workspace" if workspace else "current_directory")
    if catalog is None:
        catalog = discover_skills(cwd, extra_dirs, user_dirs=user_dirs)
    basis = "filesystem_now"
    recorded = _recorded_skills(event for _, event in ordered)
    if recorded is not None:
        catalog = _recorded_catalog(recorded, catalog, definition_cache if definition_cache is not None else {})
        basis = "recorded"
    base = _real(cwd) or cwd

    candidates = [event.timestamp for _, event in ordered]
    meta_start = usable_time(started_at)
    if meta_start:
        candidates.append(meta_start)
    start = min(candidates) if candidates else 0.0
    resume_starts = [
        (pos, event.timestamp)
        for pos, (_, event) in enumerate(ordered)
        if event.event_type == EventType.SESSION_START
        and event.data.get("source") == "resume"
    ]
    first_edit = next((pos for pos, (_, event) in enumerate(ordered) if _is_edit(event)), None)
    linked = _linked_results([event for _, event in ordered])
    position = {index: pos for pos, (index, _) in enumerate(ordered)}

    grouped: dict[str, list[SkillLoad]] = {}
    first_pos: dict[str, int] = {}
    first_event: dict[str, TraceEvent] = {}
    for name, method, invoked_by, detail, index, event in _find_loads(ordered, catalog, base, basis == "recorded"):
        pos = position[index]
        activation_start = next(
            (timestamp for start_pos, timestamp in reversed(resume_starts) if start_pos <= pos),
            start,
        )
        load = SkillLoad(
            name=name,
            method=method,
            invoked_by=invoked_by,
            detail=detail,
            event_id=event.event_id,
            timestamp=event.timestamp,
            seconds_since_start=max(0.0, event.timestamp - activation_start),
            loaded_before_first_edit=None if first_edit is None else pos < first_edit,
            load_succeeded=_load_succeeded(linked.get(event.event_id)) if method != "user_prompt" else None,
        )
        grouped.setdefault(name, []).append(load)
        first_pos.setdefault(name, pos)
        first_event.setdefault(name, event)

    measurable_from = min((first_pos[n] for n in grouped if n in catalog.skills), default=None)
    prepared = [
        _prepare_event(event, base, resolve=measurable_from is not None and pos > measurable_from)
        for pos, (_, event) in enumerate(ordered)
    ]

    loaded = []
    for name in sorted(grouped, key=lambda n: first_pos[n]):
        definition = catalog.skills.get(name)
        found = definition is not None and definition.found
        after = prepared[first_pos[name] + 1:]
        loaded.append({
            "name": name,
            "definition_found": found,
            "source": definition.source if definition else None,
            "dir": definition.source_dir if definition else None,
            "model_invocable": definition.model_invocable if definition else None,
            "user_invocable": definition.user_invocable if definition else None,
            "loads": [load.to_dict() for load in grouped[name]],
            "follow": _follow_signals(definition if found else None, first_event[name], after),
            "outcome_after_load": _outcome(after, linked),
        })

    hints = catalog.hints()
    available = []
    for name in sorted(catalog.skills):
        entry = catalog.skills[name].summary()
        if basis == "recorded":
            entry["definition_found"] = catalog.skills[name].found
        entry["also_in"] = list(catalog.also_in.get(name, []))
        entry["hints"] = [
            {"kind": kind, "target": target, "target_loaded": target in grouped}
            for kind, target in hints.get(name, ())
        ]
        available.append(entry)

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "session",
        "session_id": session_id,
        "workspace": _display_path(cwd),
        "workspace_source": cwd_source,
        "availability_basis": basis,
        "scanned_dirs": [
            {"dir": scanned.display, "source": scanned.source, "exists": scanned.exists, "skills": scanned.skills}
            for scanned in catalog.scanned
        ],
        "context_files": context_files(cwd),
        "available": available,
        "loaded": loaded,
        "available_not_loaded": [name for name in sorted(catalog.skills) if name not in grouped],
        "first_edit_recorded": first_edit is not None,
        "session_facts": _session_facts(prepared),
        "events_skipped_malformed": skipped,
        "not_measurable": _not_measurable(basis),
    }


# --------------------------------------------------------------------------- #
# Aggregate analysis
# --------------------------------------------------------------------------- #


def _ratio(numerator: int, denominator: int) -> dict[str, object]:
    return {"count": numerator, "n": denominator}


def _any_known(values: Iterable[object]) -> bool | None:
    """True if any session says true, False if all say false, None if none say."""
    known = [value for value in values if isinstance(value, bool)]
    return any(known) if known else None


def aggregate_reports(
    reports: list[dict[str, Any]],
    *,
    min_sessions: int = 5,
) -> dict[str, Any]:
    """Aggregate per-session reports into per-skill counts.  No scores."""
    names: set[str] = set()
    for report in reports:
        names.update(entry["name"] for entry in report["available"])
        names.update(entry["name"] for entry in report["loaded"])

    skills = []
    hint_keys: dict[str, list[tuple[str, str]]] = {}
    for name in sorted(names):
        available_sessions = [r for r in reports if any(e["name"] == name for e in r["available"])]
        definitions = [e for r in available_sessions for e in r["available"] if e["name"] == name]
        hint_keys[name] = sorted({
            (str(hint["kind"]), str(hint["target"])) for entry in definitions for hint in entry.get("hints", ())
        })
        loaded_entries = []
        for report in reports:
            for entry in report["loaded"]:
                if entry["name"] == name:
                    loaded_entries.append((report, entry))
        loaded_ids = {report["session_id"] for report, _ in loaded_entries}
        loaded_while_available = sum(1 for r in available_sessions if r["session_id"] in loaded_ids)

        user = model = 0
        first_offsets = []
        before_edit = before_edit_n = 0
        follow = follow_n = 0
        kinds = {"resource_read": 0, "script_run": 0, "command_match": 0}
        tests_after = 0
        for _, entry in loaded_entries:
            loads = entry["loads"]
            user += sum(1 for load in loads if load["invoked_by"] == "user")
            model += sum(1 for load in loads if load["invoked_by"] == "model")
            first = loads[0]
            first_offsets.append(first["seconds_since_start"])
            if first["loaded_before_first_edit"] is not None:
                before_edit_n += 1
                before_edit += 1 if first["loaded_before_first_edit"] else 0
            if entry["follow"]["status"] != "not_measurable":
                follow_n += 1
                follow += 1 if entry["follow"]["status"] == "signals_observed" else 0
                for kind in kinds:
                    if entry["follow"]["signals"][kind]["count"]:
                        kinds[kind] += 1
            if entry["outcome_after_load"]["tests_run"]:
                tests_after += 1

        not_loaded = [r for r in available_sessions if r["session_id"] not in loaded_ids]
        loaded_reports = [report for report, _ in loaded_entries]
        comparison: dict[str, Any] = {
            "label": "correlational; session-level facts; task mix is not controlled",
            "loaded_n": len(loaded_reports),
            "available_not_loaded_n": len(not_loaded),
            "suppressed": len(loaded_reports) < min_sessions or len(not_loaded) < min_sessions,
        }
        if not comparison["suppressed"]:
            for fact in ("tests_run", "errors", "session_end_recorded"):
                comparison[fact] = {
                    "loaded": _ratio(sum(1 for r in loaded_reports if r["session_facts"][fact]), len(loaded_reports)),
                    "available_not_loaded": _ratio(sum(1 for r in not_loaded if r["session_facts"][fact]), len(not_loaded)),
                }

        skills.append({
            "name": name,
            "sessions_available": len(available_sessions),
            "sessions_loaded": len(loaded_entries),
            "load_rate": _ratio(loaded_while_available, len(available_sessions)),
            "invocations": {"user": user, "model": model},
            "median_seconds_to_load": round(statistics.median(first_offsets), 3) if first_offsets else None,
            "loaded_before_first_edit": _ratio(before_edit, before_edit_n),
            "follow_signals": _ratio(follow, follow_n),
            "follow_signal_kinds": {kind: _ratio(count, follow_n) for kind, count in kinds.items()},
            "tests_after_load": _ratio(tests_after, len(loaded_entries)),
            "definition_found": any(entry["definition_found"] for _, entry in loaded_entries)
            or any(entry.get("definition_found", True) for entry in definitions),
            "model_invocable": _any_known(entry.get("model_invocable") for entry in definitions),
            "user_invocable": _any_known(entry.get("user_invocable") for entry in definitions),
            "hints": [],
            "comparison": comparison,
        })

    loaded_names = {skill["name"] for skill in skills if skill["sessions_loaded"]}
    for skill in skills:
        skill["hints"] = [
            {"kind": kind, "target": target, "target_loaded": target in loaded_names}
            for kind, target in hint_keys[skill["name"]]
        ]

    eligible = [
        skill for skill in skills
        if skill["sessions_available"] >= min_sessions and skill["sessions_loaded"] == 0
    ]
    never_loaded = [
        {"name": skill["name"], "sessions_available": skill["sessions_available"], "hints": skill["hints"]}
        for skill in eligible
        if skill["model_invocable"] is not False
    ]
    user_only = [
        {
            "name": skill["name"],
            "sessions_available": skill["sessions_available"],
            "user_invocable": skill["user_invocable"],
            "hints": skill["hints"],
        }
        for skill in eligible
        if skill["model_invocable"] is False
    ]

    def _order(item: Mapping[str, Any]) -> tuple[int, str]:
        return (-item["sessions_available"], item["name"])

    basis_counts: dict[str, int] = {}
    for report in reports:
        key = str(report.get("availability_basis", "filesystem_now"))
        basis_counts[key] = basis_counts.get(key, 0) + 1
    basis = next(iter(basis_counts)) if len(basis_counts) == 1 else ("mixed" if basis_counts else "filesystem_now")

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "aggregate",
        "sessions": len(reports),
        "min_sessions": min_sessions,
        "events_skipped_malformed": sum(report.get("events_skipped_malformed", 0) for report in reports),
        "availability_basis": basis,
        "availability_basis_sessions": basis_counts,
        "skills": skills,
        "never_loaded": sorted(never_loaded, key=_order),
        "user_only_not_invoked": sorted(user_only, key=_order),
        "caveats": {"never_loaded": _never_loaded_caveats(basis)},
        "not_measurable": _not_measurable(basis),
    }


def build_session_report(
    store: TraceStore,
    session_id: str,
    *,
    workspace: str = "",
    extra_dirs: Iterable[str] = (),
    user_dirs: Iterable[str] = USER_SKILL_DIRS,
    catalogs: dict[str, SkillCatalog] | None = None,
    definition_cache: dict[str, SkillDefinition | None] | None = None,
) -> dict[str, Any]:
    meta: SessionMeta | None
    try:
        meta = store.load_meta(session_id)
    except Exception:
        meta = None
    events = store.load_events(session_id)
    clean, _ = _sanitize_events(events)
    cwd = _session_cwd(sorted(clean, key=lambda event: event.timestamp)) or workspace or os.getcwd()
    catalog = None
    if catalogs is not None:
        catalog = catalogs.get(cwd)
        if catalog is None:
            catalog = catalogs[cwd] = discover_skills(cwd, extra_dirs, user_dirs=user_dirs)
    return analyze_session(
        events,
        session_id=session_id,
        started_at=meta.started_at if meta else None,
        workspace=workspace,
        extra_dirs=extra_dirs,
        user_dirs=user_dirs,
        catalog=catalog,
        definition_cache=definition_cache,
    )


def build_aggregate_report(
    store: TraceStore,
    *,
    since: float,
    workspace: str = "",
    extra_dirs: Iterable[str] = (),
    user_dirs: Iterable[str] = USER_SKILL_DIRS,
    min_sessions: int = 5,
    exclude_skills_eval: bool = False,
) -> dict[str, Any]:
    """Aggregate the sessions that started at or after ``since``.

    A session whose start time is not usable counts as unreadable or
    malformed. With ``exclude_skills_eval``, sessions that ran in a
    ``skills eval`` workspace are left out and counted in
    ``sessions_excluded``.
    """
    catalogs: dict[str, SkillCatalog] = {}
    definitions: dict[str, SkillDefinition | None] = {}
    extra = list(extra_dirs)
    reports = []
    skipped = before_window = eval_runs = 0
    listed = store.list_sessions()
    for meta in listed:
        try:
            started = usable_time(meta.started_at)
            if started is None:
                skipped += 1
                continue
            if started < since:
                before_window += 1
                continue
            report = build_session_report(
                store, meta.session_id, workspace=workspace, extra_dirs=extra,
                user_dirs=user_dirs, catalogs=catalogs, definition_cache=definitions,
            )
        except Exception:  # one unreadable or malformed session must not abort the report
            skipped += 1
            continue
        if (exclude_skills_eval and report.get("workspace_source") == "session_start"
                and is_skills_eval_workspace(str(report.get("workspace") or ""))):
            eval_runs += 1
            continue
        reports.append(report)
    report = aggregate_reports(reports, min_sessions=min_sessions)
    report["since"] = since
    report["sessions_skipped_unreadable"] = skipped
    report["sessions_total"] = len(listed)
    report["sessions_excluded"] = {
        "before_window": before_window,
        "unreadable": skipped,
    }
    if exclude_skills_eval:
        report["sessions_excluded"]["skills_eval"] = eval_runs
    return report


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #


def _frac(ratio: Mapping[str, object]) -> str:
    return f"{ratio['count']}/{ratio['n']}" if ratio["n"] else "-"


def _fmt_seconds(value: float | None) -> str:
    if value is None:
        return "-"
    if value < 120:
        return f"{value:.0f}s"
    if value < 7200:
        return f"{value / 60:.0f}m"
    return f"{value / 3600:.1f}h"


def _describe_result(facts: Mapping[str, object] | None) -> str:
    if not facts or facts.get("linked_result") is None:
        return "no linked result"
    if facts["linked_result"] == "error":
        return "error event recorded"
    parts = []
    if facts.get("exit_code") is not None:
        parts.append(f"exit_code={facts['exit_code']}")
    if facts.get("success") is not None:
        parts.append(f"success={str(facts['success']).lower()}")
    summaries = facts.get("runner_summary")
    if isinstance(summaries, Mapping):
        parts.extend(f"{runner} summary {outcome}" for runner, outcome in summaries.items())
    return ", ".join(parts) if parts else "result recorded without exit status"


def _yes_no(value: bool | None, unknown: str = "n/a") -> str:
    return unknown if value is None else ("yes" if value else "no")


_HINT_PHRASES = {
    "description_alias": "description says it is an alias of",
    "forwarder": "body only points to",
}


def _invocation_label(model_invocable: object, user_invocable: object) -> str:
    if model_invocable is False and user_invocable is False:
        return "not invocable (disable-model-invocation: true, user-invocable: false)"
    if model_invocable is False:
        return "user-only (disable-model-invocation: true)"
    if user_invocable is False:
        return "model-only (user-invocable: false)"
    return ""


def _write_hints(out: TextIO, hints: Iterable[Mapping[str, Any]], indent: str, scope: str) -> None:
    for hint in hints:
        kind = str(hint["kind"])
        # An unknown kind is its own phrase, and a phrase is free text.
        phrase = inert(" ".join(_HINT_PHRASES.get(kind, kind).split()))
        target = inert(hint["target"])
        loaded = "was loaded" if hint["target_loaded"] else "was not loaded"
        out.write(f"{indent}hint ({inert(kind)}): {phrase} {target}; {target} {loaded} {scope}\n")


def format_session_text(report: Mapping[str, Any], out: TextIO | None = None) -> None:
    """Write the skills report for one session.

    Paths, skill names, load details and signals come from the trace and
    from skill files, so each goes through inert() and an escape code or a
    line break in it shows as text. In a follow reason, a hint phrase and a
    test result, each run of whitespace becomes one space first.
    """
    out = out or sys.stdout
    w = out.write
    w(f"Skills - session {str(report['session_id'])[:16]}\n")
    w(f"Workspace: {inert(report['workspace'])} (from {inert(report['workspace_source'])})\n")
    if report.get("events_skipped_malformed"):
        w(f"Skipped {report['events_skipped_malformed']} event(s) without a usable timestamp.\n")
    existing = [d for d in report["scanned_dirs"] if d["exists"]]
    if report.get("availability_basis") == "recorded":
        w(f"Availability is the skill list this session recorded. Definitions are read from SKILL.md on disk "
          f"now ({len(report['scanned_dirs'])} skill directories scanned, {len(existing)} exist).\n\n")
    else:
        w(f"Scanned {len(report['scanned_dirs'])} skill directories ({len(existing)} exist). "
          "Availability reflects the filesystem now, not session time.\n\n")

    w("Context files (auto-injected by most agents; load not observable from hooks):\n")
    for item in report["context_files"]:
        w(f"  {inert(item['path']):<34} {'present' if item['present'] else 'absent'}\n")

    w(f"\nAvailable skills ({len(report['available'])}):\n")
    for entry in report["available"]:
        label = _invocation_label(entry.get("model_invocable"), entry.get("user_invocable"))
        w(f"  {inert(entry['name']):<28} {inert(entry['dir'])}{'  [' + label + ']' if label else ''}\n")
        _write_hints(out, entry.get("hints", ()), "    ", "in this session")
    if not report["available"]:
        w("  (none found)\n")

    w(f"\nLoaded skills ({len(report['loaded'])}):\n")
    if not report["loaded"]:
        w("  (no load recorded)\n")
    for entry in report["loaded"]:
        w(f"  {inert(entry['name'])}\n")
        for load in entry["loads"]:
            w(f"    load: {inert(load['method'])} by {inert(load['invoked_by'])} ({inert(load['detail'])}) "
              f"at +{_fmt_seconds(load['seconds_since_start'])}"
              f"; before first edit: {_yes_no(load['loaded_before_first_edit'], 'no edit recorded')}"
              f"; load result: {_yes_no(load['load_succeeded'], 'not recorded')}\n")
        if not entry["definition_found"]:
            w("    definition: not found in scanned directories (use --skills-dir)\n")
        follow = entry["follow"]
        reason = f" ({inert(' '.join(str(follow['reason']).split()))})" if follow.get("reason") else ""
        timing = ""
        if follow.get("seconds_to_first_signal") is not None:
            turn = "same turn" if follow["first_signal_before_next_prompt"] else "after a later prompt"
            timing = f"; first signal +{_fmt_seconds(follow['seconds_to_first_signal'])} after load ({turn})"
        w(f"    follow: {inert(follow['status'])}{reason}{timing}\n")
        signals = follow["signals"]
        if signals["resource_read"]["count"]:
            paths = ", ".join(inert(path) for path in signals["resource_read"]["paths"])
            w(f"      resource_read x{signals['resource_read']['count']}: {paths}\n")
        if signals["script_run"]["count"]:
            paths = ", ".join(inert(path) for path in signals["script_run"]["paths"])
            w(f"      script_run x{signals['script_run']['count']}: {paths}\n")
        if signals["command_match"]["count"]:
            matched = ", ".join(f"{inert(sig)} x{n}" for sig, n in signals["command_match"]["by_signature"].items())
            w(f"      command_match in {signals['command_match']['count']} command(s): {matched}\n")
        outcome = entry["outcome_after_load"]
        last = inert(" ".join(_describe_result(outcome["last_test"]).split())) if outcome["last_test"] else "n/a"
        w(f"    after load: tests run {outcome['tests_run']} (last: {last}); "
          f"errors {outcome['errors']}; session_end recorded: {_yes_no(outcome['session_end_recorded'])}\n")

    not_loaded = report["available_not_loaded"]
    names = ", ".join(inert(name) for name in not_loaded) if not_loaded else "-"
    w(f"\nAvailable but not loaded ({len(not_loaded)}): {names}\n")
    _write_not_measurable(report, out)


_EXCLUSION_LABELS = (
    ("before_window", "started before the window"),
    ("unreadable", "unreadable or malformed"),
    ("skills_eval", "from agent-strace skills eval"),
)


def _session_count(report: Mapping[str, Any], window: str) -> str:
    """``2 sessions since D``, or ``2 of 7 sessions since D (5 started before the window)``."""
    sessions = report["sessions"]
    excluded = report.get("sessions_excluded") or {}
    reasons = [f"{excluded[key]} {label}" for key, label in _EXCLUSION_LABELS if excluded.get(key)]
    if not reasons:
        return f"{sessions} sessions{window}"
    total = report.get("sessions_total") or sessions + sum(excluded.get(key, 0) for key, _ in _EXCLUSION_LABELS)
    return f"{sessions} of {total} sessions{window} ({', '.join(reasons)})"


def format_aggregate_text(report: Mapping[str, Any], out: TextIO | None = None) -> None:
    """Write the skills report across sessions.

    Skill names and hints come from skill files and the trace, so each goes
    through inert() after the cut and an escape code or a line break in it
    shows as text. In a hint phrase, each run of whitespace becomes one space
    first.
    """
    import datetime

    out = out or sys.stdout
    w = out.write
    since = report.get("since")
    window = ""
    if since:
        window = f" since {datetime.datetime.fromtimestamp(since, datetime.timezone.utc).strftime('%Y-%m-%d')}"
    basis = report.get("availability_basis", "filesystem_now")
    if basis == "recorded":
        availability = "Availability is the skill list each session recorded."
    elif basis == "mixed":
        unrecorded = (report.get("availability_basis_sessions") or {}).get("filesystem_now", 0)
        availability = (f"Availability is the skill list each session recorded; {unrecorded} session(s) "
                        "recorded none and use the filesystem now.")
    else:
        availability = "Availability reflects the filesystem now, not session time."
    w(f"Skills across {_session_count(report, window)}. {availability}\n")
    if report.get("events_skipped_malformed"):
        w(f"Skipped {report['events_skipped_malformed']} malformed event(s).\n")
    w("Counts are shown as count/n. There is no score or grade.\n\n")
    if not report["skills"]:
        w("No skills available or loaded in the selected sessions.\n")
        _write_not_measurable(report, out)
        return

    width = max(5, min(48, max(len(skill["name"]) + 1 for skill in report["skills"])))
    header = (f"{'skill':<{width}} {'avail':>5} {'loaded':>6} {'load rate':>9} {'user':>5} {'model':>5} "
              f"{'median t':>8} {'pre-edit':>8} {'follow':>7} {'tests':>6}\n")
    w(header)
    w("-" * (len(header) - 1) + "\n")
    missing = False
    for skill in report["skills"]:
        inv = skill["invocations"]
        unfound = skill["sessions_loaded"] > 0 and not skill["definition_found"]
        label = skill["name"] + "*" if unfound else skill["name"]
        missing = missing or unfound
        w(f"{inert(label[:width]):<{width}} {skill['sessions_available']:>5} {skill['sessions_loaded']:>6} "
          f"{_frac(skill['load_rate']):>9} {inv['user']:>5} {inv['model']:>5} "
          f"{_fmt_seconds(skill['median_seconds_to_load']):>8} {_frac(skill['loaded_before_first_edit']):>8} "
          f"{_frac(skill['follow_signals']):>7} {_frac(skill['tests_after_load']):>6}\n")
    w("\nColumns: load rate = sessions loaded while available / sessions available; "
      "user, model = load invocations by each (not sessions); "
      "median t = time from latest session start or resume to first load; "
      "pre-edit = loaded before first edit (n = loaded sessions with an edit); "
      "follow = sessions with follow signals (n = measurable loads); "
      "tests = sessions with a test command after the load.\n")
    if missing:
        w("* loaded, but no definition found in the scanned directories; follow is not measurable "
          "(add the directory with --skills-dir).\n")

    with_kinds = [skill for skill in report["skills"] if skill["follow_signals"]["count"]]
    if with_kinds:
        w("\nFollow signal kinds (sessions with each kind / measurable loads):\n")
        for skill in with_kinds:
            kinds = skill["follow_signal_kinds"]
            w(f"  {inert(skill['name']):<{width}} resource_read {_frac(kinds['resource_read']):>7}  "
              f"script_run {_frac(kinds['script_run']):>7}  command_match {_frac(kinds['command_match']):>7}\n")

    w(f"\nNever loaded (available in >= {report['min_sessions']} sessions, loaded in 0):\n")
    if report["never_loaded"]:
        if basis == "recorded":
            w("  Caveat: availability is not relevance (no task in the window may have needed the skill). "
              "Pair with a trigger eval on tasks where the skill applies.\n")
        elif basis == "mixed":
            w("  Caveat: availability is not relevance (no task in the window may have needed the skill), and "
              "sessions that recorded no skill list use today's filesystem, so for those sessions skills installed "
              "later are over-counted. Pair with a trigger eval on tasks where the skill applies.\n")
        else:
            w("  Caveat: availability is not relevance (no task in the window may have needed the skill), and it "
              "reflects today's filesystem, so sessions before install are over-counted. Pair with a trigger "
              "eval on tasks where the skill applies.\n")
        for item in report["never_loaded"]:
            w(f"  {inert(item['name'])} (available in {item['sessions_available']} sessions)\n")
            _write_hints(out, item.get("hints", ()), "    ", "in the window")
    else:
        w("  (none)\n")

    user_only = report.get("user_only_not_invoked") or []
    if user_only:
        w(f"\nUser-only, never invoked (available in >= {report['min_sessions']} sessions, invoked in 0; "
          "disable-model-invocation: true):\n")
        w("  The model cannot load these skills, so they are not trigger misses. Only the user can invoke them.\n")
        for item in user_only:
            extra = "; user-invocable: false, so nobody can invoke it" if item.get("user_invocable") is False else ""
            w(f"  {inert(item['name'])} (available in {item['sessions_available']} sessions{extra})\n")
            _write_hints(out, item.get("hints", ()), "    ", "in the window")

    listed = {item["name"] for item in report["never_loaded"]} | {item["name"] for item in user_only}
    hinted = [skill for skill in report["skills"] if skill.get("hints") and skill["name"] not in listed]
    if hinted:
        w("\nOther skills with alias or forwarder hints:\n")
        for skill in hinted:
            w(f"  {inert(skill['name'])} (available in {skill['sessions_available']}, loaded in {skill['sessions_loaded']})\n")
            _write_hints(out, skill["hints"], "    ", "in the window")

    compared = [skill for skill in report["skills"] if not skill["comparison"]["suppressed"]]
    w("\nLoaded vs available-but-not-loaded (correlational; session-level facts; task mix not controlled):\n")
    if not compared:
        w(f"  suppressed: needs n >= {report['min_sessions']} in both groups for a skill\n")
    for skill in compared:
        comp = skill["comparison"]
        w(f"  {inert(skill['name'])}: loaded n={comp['loaded_n']}, not loaded n={comp['available_not_loaded_n']}\n")
        for fact in ("tests_run", "errors", "session_end_recorded"):
            w(f"    {fact:<22} {_frac(comp[fact]['loaded']):>8} vs {_frac(comp[fact]['available_not_loaded']):>8}\n")
    _write_not_measurable(report, out)


def _write_not_measurable(report: Mapping[str, Any], out: TextIO) -> None:
    out.write("\nNot measurable here:\n")
    for line in report["not_measurable"]:
        out.write(f"  - {line}\n")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def default_claude_dir() -> str:
    """Claude Code's config directory: ``$CLAUDE_CONFIG_DIR`` when set, else ``~/.claude``."""
    return os.environ.get("CLAUDE_CONFIG_DIR", "").strip() or "~/.claude"


def load_claude_history(claude_dir: str, trace_dir: str) -> tuple[TraceStore, int, int]:
    """Import every top-level Claude Code transcript under ``claude_dir/projects``.

    Sessions go into ``trace_dir``, which the caller owns and deletes. Events
    are redacted the same way as ``import`` and hook capture.
    Returns ``(store, imported, failed)``.
    """
    import contextlib
    import io

    from .jsonl_import import discover_claude_sessions, import_jsonl

    store = TraceStore(trace_dir, use_workspace_env=False)
    imported = failed = 0
    for found in discover_claude_sessions(claude_dir):
        try:
            # Silences the per-event redaction notices.
            with contextlib.redirect_stderr(io.StringIO()):
                import_jsonl(found["path"], store=store, merge=True, agent_transcripts=False)
            imported += 1
        # OSError: the log cannot be read. ValueError: the log is not a
        # Claude Code transcript (NotClaudeTranscript), neither the log nor
        # its file name holds a usable session ID, or the store refuses the
        # session. AttributeError and TypeError guard against a log shape the
        # importer does not handle.
        except (OSError, ValueError, AttributeError, TypeError):
            failed += 1
    return store, imported, failed


_IMPORT_ERRORS = (OSError, ValueError, AttributeError, TypeError, KeyError)


def load_copilot_history(copilot_dir: str, trace_dir: str) -> tuple[TraceStore, dict[str, int], list[str]]:
    """Import every GitHub Copilot session under ``copilot_dir/session-state``.

    Returns ``(store, counts, skill_roots)``; ``counts`` has ``recorded``,
    ``unrecorded``, ``duplicate``, ``empty``, and ``failed``.  ``skill_roots``
    are the skill directories that recorded loads point to and that exist
    now; scan them so a skill listed by name alone still finds its SKILL.md.
    """
    import functools

    from .transcript_import import copilot_skill_index, discover_copilot_sessions, import_copilot_session

    paths = discover_copilot_sessions(copilot_dir)
    known_paths, skill_roots = copilot_skill_index(paths)
    importer = functools.partial(import_copilot_session, known_paths=known_paths)
    store, counts = _load_history(paths, importer, trace_dir)
    return store, counts, skill_roots


def load_codex_history(codex_dir: str, trace_dir: str) -> tuple[TraceStore, dict[str, int]]:
    """Import every Codex rollout under ``codex_dir/sessions`` and ``archived_sessions``.

    ``counts`` also has ``not_rollout`` and ``review`` (skipped files).
    """
    from .transcript_import import discover_codex_rollouts, import_codex_rollout

    return _load_history(discover_codex_rollouts(codex_dir), import_codex_rollout, trace_dir)


def _load_history(paths: Iterable[Path], importer: Any, trace_dir: str) -> tuple[TraceStore, dict[str, int]]:
    import contextlib
    import io

    store = TraceStore(trace_dir, use_workspace_env=False)
    counts: dict[str, int] = {"recorded": 0, "unrecorded": 0, "duplicate": 0, "failed": 0}
    for path in paths:
        try:
            # Silences the per-event redaction notices.
            with contextlib.redirect_stderr(io.StringIO()):
                status = importer(path, store)
        except _IMPORT_ERRORS:
            status = "failed"
        counts[status] = counts.get(status, 0) + 1
    return store, counts


def _write_empty_hint(store: TraceStore, report: Mapping[str, Any], out: TextIO, from_history: bool) -> None:
    if report.get("sessions_skipped_unreadable"):
        out.write(f"Skipped {report['sessions_skipped_unreadable']} unreadable or malformed session(s).\n")
    if from_history or store.list_sessions():
        out.write("No sessions in the window. Widen it with --since, for example --since 90d.\n")
        return
    out.write(
        f"No sessions recorded in {store.base_dir}.\n"
        "  Claude Code history, no setup: agent-strace skills --from-claude\n"
        "  GitHub Copilot history, no setup: agent-strace skills --from-copilot\n"
        "  Codex history, no setup: agent-strace skills --from-codex\n"
        "  Record new sessions: agent-strace setup --cli claude|codex|gemini|cursor|copilot\n"
        "  Guide: https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/skills.md\n"
    )


_NO_STORE = "No persistent trace store was written; the temporary directory is deleted on exit."


def _skip_note(counts: Mapping[str, int]) -> str:
    skipped = []
    if counts.get("not_rollout"):
        skipped.append(f"{counts['not_rollout']} file(s) that are not Codex rollouts")
    if counts.get("review"):
        skipped.append(f"{counts['review']} approval review thread(s)")
    if counts.get("empty"):
        skipped.append(f"{counts['empty']} file(s) with no session records")
    if counts.get("failed"):
        skipped.append(f"{counts['failed']} unreadable")
    if counts.get("duplicate"):
        skipped.append(f"{counts['duplicate']} duplicate session ID(s)")
    return f"; skipped {', '.join(skipped)}" if skipped else ""


def _transcript_summary(agent: str, where: str, counts: Mapping[str, int]) -> str | None:
    imported = counts.get("recorded", 0) + counts.get("unrecorded", 0)
    if not imported:
        return None
    return (f"Read {imported} {agent} session(s) from {where}{_skip_note(counts)}. "
            f"{counts.get('recorded', 0)} recorded their available skills; the rest use skill directories "
            f"on disk now. {_NO_STORE}\n")


def cmd_skills(args: argparse.Namespace) -> int:
    min_sessions = int(getattr(args, "min_sessions", 5))
    if min_sessions < 1:
        sys.stderr.write("--min-sessions must be at least 1\n")
        return 2
    if getattr(args, "from_copilot", False) or getattr(args, "from_codex", False):
        return _cmd_skills_transcripts(args, min_sessions)
    if not getattr(args, "from_claude", False):
        return _run_skills(TraceStore(args.trace_dir), args, min_sessions, from_history=False)

    import tempfile

    claude_dir = getattr(args, "claude_dir", None) or default_claude_dir()
    with tempfile.TemporaryDirectory(prefix="agent-strace-skills-") as tmp:
        store, imported, failed = load_claude_history(claude_dir, tmp)
        projects = str(Path(claude_dir).expanduser() / "projects")
        if not imported:
            sys.stderr.write(f"No Claude Code sessions found in {projects}. Set --claude-dir if Claude Code "
                             "uses another config directory.\n")
            return 1
        note = f"; skipped {failed} unreadable" if failed else ""
        merged = imported - len(store.list_sessions())
        if merged > 0:
            note += f"; {merged} shared a session ID with another file and were merged into it"
        sys.stderr.write(f"Read {imported} Claude Code session(s) from {projects}{note}. {_NO_STORE}\n")
        return _run_skills(store, args, min_sessions, from_history=True)


def _cmd_skills_transcripts(args: argparse.Namespace, min_sessions: int) -> int:
    import tempfile

    from .transcript_import import default_codex_dir, default_copilot_dir

    if getattr(args, "from_copilot", False):
        agent, flag = "GitHub Copilot", "--copilot-dir"
        home = getattr(args, "copilot_dir", None) or default_copilot_dir()
        where = str(Path(home).expanduser() / "session-state")
    else:
        agent, flag = "Codex", "--codex-dir"
        home = getattr(args, "codex_dir", None) or default_codex_dir()
        where = str(Path(home) / "sessions")
    skill_roots: list[str] = []
    with tempfile.TemporaryDirectory(prefix="agent-strace-skills-") as tmp:
        if getattr(args, "from_copilot", False):
            store, counts, skill_roots = load_copilot_history(home, tmp)
        else:
            store, counts = load_codex_history(home, tmp)
        summary = _transcript_summary(agent, where, counts)
        if summary is None:
            note = _skip_note(counts)
            note = f" ({note[2:]})" if note else ""
            sys.stderr.write(f"No {agent} sessions found in {where}{note}. Set {flag} if {agent} uses "
                             "another config directory.\n")
            return 1
        sys.stderr.write(summary)
        return _run_skills(store, args, min_sessions, from_history=True, skill_roots=skill_roots)


def _run_skills(
    store: TraceStore,
    args: argparse.Namespace,
    min_sessions: int,
    from_history: bool,
    skill_roots: Iterable[str] = (),
) -> int:
    workspace = getattr(args, "workspace", "") or ""
    extra_dirs = list(getattr(args, "skills_dirs", None) or [])
    extra_dirs += [root for root in skill_roots if root not in extra_dirs]
    as_json = getattr(args, "format", "text") == "json"

    raw_session = getattr(args, "session_id", None)
    if raw_session:
        session_id = store.find_session(raw_session)
        if not session_id:
            sys.stderr.write(f"Session not found: {raw_session}\n")
            return 1
        try:
            report = build_session_report(store, session_id, workspace=workspace, extra_dirs=extra_dirs)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Only the exception type: messages can echo trace content.
            sys.stderr.write(f"Could not read session {session_id}: {type(exc).__name__}\n")
            return 1
        if as_json:
            sys.stdout.write(json.dumps(report, indent=2) + "\n")
        else:
            format_session_text(report)
        return 0

    try:
        since = parse_since(getattr(args, "since", "30d"))
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    report = build_aggregate_report(
        store,
        since=since,
        workspace=workspace,
        extra_dirs=extra_dirs,
        min_sessions=min_sessions,
        exclude_skills_eval=from_history,
    )
    eval_runs = report["sessions_excluded"].get("skills_eval", 0)
    if eval_runs:
        sys.stderr.write(f"Excluded {eval_runs} session(s) that agent-strace skills eval ran in its "
                         "temporary workspaces.\n")
    if as_json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        if not report["sessions"]:
            _write_empty_hint(store, report, sys.stderr, from_history)
    elif not report["sessions"]:
        _write_empty_hint(store, report, sys.stdout, from_history)
    else:
        format_aggregate_text(report)
    return 0


__all__ = [
    "CONTEXT_FILES",
    "HINT_KINDS",
    "NOT_MEASURABLE",
    "READ_TOOLS",
    "REPO_SKILL_DIRS",
    "SKILLS_EVAL_DIR_PREFIX",
    "USER_SKILL_DIRS",
    "SkillCatalog",
    "SkillDefinition",
    "aggregate_reports",
    "analyze_session",
    "build_aggregate_report",
    "build_session_report",
    "cmd_skills",
    "command_signatures",
    "default_claude_dir",
    "discover_skills",
    "event_arguments",
    "extract_skill_commands",
    "file_reads",
    "is_skills_eval_workspace",
    "load_claude_history",
    "load_codex_history",
    "load_copilot_history",
    "shell_reads",
    "skill_call_name",
    "skill_hints",
]
