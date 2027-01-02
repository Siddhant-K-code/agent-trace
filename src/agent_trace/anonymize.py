"""Trace anonymization: strip identifying information from exported traces.

Applied at export time — original session data is never modified.
Complements secret redaction (redact.py), which strips secrets at capture
time. Anonymization strips identity: paths, hostnames, usernames, emails.

Rules applied:
  - Home directory paths → ~/relative/path
  - Hostnames (from socket.gethostname(), and the short form of a full
    name) → <hostname>
  - Email addresses → <email>
  - OS username (from os.getlogin / env) → <user>
  - The identity recorded in the session's attribution → the same markers
  - Custom regex patterns from .agent-strace/anonymize.yaml

Usage:
    agent-strace export <session-id> --anonymize --output trace.json
    agent-strace export <session-id> --anonymize --dry-run
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TextIO

from .attribution import ATTRIBUTION_IDENTITY_FIELDS
from .capture_settings import config_lines
from .event_data import without_code_state
from .inert import inert
from .models import EventType, TraceEvent, extra_fields, usable_time
from .redact import redact_data
from .relative_tags import RelativeTags, TagError
from .store import TraceStore, validate_session_id


# ---------------------------------------------------------------------------
# Built-in anonymization rules
# ---------------------------------------------------------------------------

_EMAIL_RE = re.compile(
    r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b"
)


def _get_home_dir() -> str:
    return str(Path.home())


def _get_hostname() -> str:
    try:
        return socket.gethostname()
    except Exception:
        return ""


def _get_username() -> str:
    for key in ("USER", "USERNAME", "LOGNAME"):
        val = os.environ.get(key, "")
        if val:
            return val
    try:
        return os.getlogin()
    except Exception:
        return ""


@dataclass
class AnonymizationRule:
    """A single find-and-replace rule."""
    pattern: re.Pattern
    replacement: str | Callable[[re.Match], str]
    description: str = ""


@dataclass
class AnonymizationResult:
    """Summary of what was anonymized."""
    rules_applied: dict[str, int] = field(default_factory=dict)  # description → count

    @property
    def total_replacements(self) -> int:
        return sum(self.rules_applied.values())

    def record(self, description: str, count: int = 1) -> None:
        self.rules_applied[description] = self.rules_applied.get(description, 0) + count


# How each recorded identity field is replaced. Every other field is a user.
_IDENTITY_MARKERS = {
    "hostname": ("<hostname>", "hostname"),
    "git_author_email": ("<email>", "email addresses"),
}
_USER_MARKER = ("<user>", "username")
# A recorded or local value such as "user" must not match inside a marker.
_NOT_A_MARKER = r"(?!(?<=<)(?:user|hostname|email)>)"
# Shorter user and host names are not replaced in text, where they would match
# common words.
_MIN_TEXT_LENGTH = 3

# Text that ends right before a name and leaves it a word of its own: a
# terminal escape sequence, an escape written out as text, the way JSON, C,
# Python, Rust, terminfo and shells write one, or a URL-encoded byte. A rule
# puts it back in front of the marker. Any number of backslashes starts an
# escape, as in text escaped more than once, such as JSON inside JSON, and a
# URL-encoded backslash counts as one. The look-behinds change no match: they
# start a run of backslashes at its first one, so a long run is read once.
#
# What follows the ESC: a CSI such as "[32m", also URL-encoded as
# "%5B1%3B32m", an SS3 such as "OA", or one character after any intermediate
# bytes, as in "(B" or "7".
_ESCAPE_TAIL = (
    r"(?:\[[0-?]*[ -/]*[@-~]|O[ -~]|[ -/]*[0-~]"
    + r"|%5[Bb](?:[0-?]|%3[0-9A-Fa-f])*(?:[ -$&-/]|%2[0-9A-Fa-f])*[@-~])"
)
# ESC itself: raw, in caret notation, URL-encoded or as an HTML character
# reference.
_ESC = r"(?:\x1b|\^\[|%1[Bb]|&#(?:0*27|[xX]0*1[bB]);)"
# ESC written as text after a backslash.
_ESC_AS_TEXT = r"(?:u001[bB]|u\{0*1[bB]\}|U0000001[bB]|x1[bB]|0?33|[eE])"
_BEFORE_A_NAME = (
    r"(?P<pre>" + _ESC + _ESCAPE_TAIL
    # Another control character in caret notation, as "cat -v" shows a "\r"
    # as "^M".
    + r"|\^[A-Z]"
    + r"|(?<!\\)(?<!%5[Cc])(?:\\|%5[Cc])+(?:" + _ESC_AS_TEXT + _ESCAPE_TAIL
    + r"|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|x[0-9A-Fa-f]{2}|[0-7]{1,3}|[abefnrtvE])"
    + r"|%[0-9A-Fa-f]{2})"
)
# A character that makes a name part of the word next to it. "_" splits host
# names, as in "mybox_backup", and joins a user name to the next word.
_JOINS_A_HOST = r"[^\W_]"
_JOINS_A_USER = r"\w"

# Home paths match with "/" or "\" between their folder names, as JSON writes
# them ("\/", "\\") and URL-encoded. A Windows home matches on any drive, as
# "C:", "c%3A" or "/c". Another drive letter starts a word, so the "n:" of
# "bin:/Users/al" in a PATH is no drive. The whole run of backslashes in front
# of a separator, also URL-encoded, is part of the match, as text escaped more
# than once writes it, so the "~" never follows half of an escape. As above,
# the look-behinds only start the run at its first backslash, so a long run is
# read once.
_BACKSLASHES = r"(?<!\\)(?<!%5[Cc])(?:\\|%5[Cc])*"
_FIRST_SEPARATOR = r"(?:" + _BACKSLASHES + r"(?:[\\/]|%2[Ff]|%5[Cc]))"
_SEPARATOR = r"(?:[\\/]|%2[Ff]|%5[Cc])+"
_DRIVES = r"(?<!\w)[A-Za-z](?::|%3[Aa])|" + _BACKSLASHES + r"/[A-Za-z]"
_DRIVE = r"(?:" + _DRIVES + r")?"
# A home written as "~alice", or "%7Ealice" in a URL.
_TILDE = r"(?:~|%7[Ee])"
# The home ends where its last folder name does, and before a sentence end.
_HOME_END = r"(?!\.?[\w\-])"


def _word_pattern(names: list[str], joins: str, flags: int = 0) -> re.Pattern:
    """Match any of *names* (longest first) as a word of its own."""
    # The look-ahead holds every character a match can start with. It changes
    # no match; the search only skips other text faster.
    first = "".join(sorted({re.escape(name[0]) for name in names}))
    return re.compile(
        r"(?=[\x1b\\%^&" + first + r"])"
        + r"(?:" + _BEFORE_A_NAME + r"|(?<!" + joins + r"))" + _NOT_A_MARKER
        + r"(?:" + "|".join(map(re.escape, names)) + r")(?!" + joins + r")",
        flags,
    )


def _path_pattern(path: str) -> str:
    """Match *path* with any separators between its folder names."""
    first, *names = re.split(r"[\\/]+", path)
    if first:
        return _SEPARATOR.join(map(re.escape, [first, *names]))
    return _FIRST_SEPARATOR + _SEPARATOR.join(map(re.escape, names))


def _keep_escape(marker: str) -> Callable[[re.Match], str]:
    """Replace a match with *marker*, after the escape it starts with."""
    return lambda match: (match.group("pre") or "") + marker


def _short_host_name(hostname: str) -> str:
    """The first label of a full host name, as a shell prompt shows it, or "".

    A label of digits (an IP address) or "localhost" names no one.
    """
    label, dot, _ = hostname.partition(".")
    if (
        not dot or len(label) < _MIN_TEXT_LENGTH
        or label.isdigit() or label.lower() == "localhost"
    ):
        return ""
    return label


def _splits(label: str, name: str) -> bool:
    """Whether the rule for the short host name *label* matches inside *name*."""
    return len(name) > len(label) and bool(
        _word_pattern([label], _JOINS_A_HOST, re.IGNORECASE).search(name)
    )


def _build_recorded_rules(
    attribution: Any, local_hosts: list[str] | None = None, local_user: str = "",
) -> tuple[list[AnonymizationRule], list[AnonymizationRule]]:
    """Build rules from the identity a session recorded about itself.

    *local_hosts* and *local_user* name the machine that runs the export.
    Returns the rules, and the rules for a short host name that would match
    inside the longer *local_user*, such as "john" in "john.smith", which go
    after the rule for that user name.
    """
    local_hosts = local_hosts or []
    if not isinstance(attribution, dict):
        return [], []
    recorded = [
        (key, value) for key in ATTRIBUTION_IDENTITY_FIELDS
        if isinstance(value := attribution.get(key), str) and value.strip()
    ]
    rules: list[AnonymizationRule] = []
    for key, value in recorded:
        if key == "os_user":
            # Anywhere in a path, like the home of the machine that runs the
            # export: "/var/home/al" and a backup's "/Volumes/x/Users/al" too.
            rules.append(AnonymizationRule(
                pattern=re.compile(
                    r"(?:" + _DRIVE + _FIRST_SEPARATOR + r"(?:Users|home)" + _SEPARATOR
                    + r"|" + _TILDE + r")" + re.escape(value) + _HOME_END,
                    re.IGNORECASE,
                ),
                replacement="~",
                description="home directory paths",
            ))
    labels = [
        label for key, value in recorded
        if key == "hostname" and (label := _short_host_name(value))
    ]
    # The short host name comes last, so a user name of the same length wins.
    words = [(key, value, False) for key, value in recorded]
    words += [("hostname", label, True) for label in labels]
    # A short host name that would match inside a longer local host name, as
    # "mybox" in "mybox.corp.example", comes after it: the local host names
    # are replaced here too, in order of length.
    if any(_splits(label, host) for label in labels for host in local_hosts):
        words += [("hostname", host, False) for host in local_hosts]
    later: list[AnonymizationRule] = []
    # Longest first: "alice-mbp" is replaced before "alice".
    for key, value, short in sorted(words, key=lambda item: -len(item[1])):
        if len(value) < _MIN_TEXT_LENGTH:
            continue
        marker, description = _IDENTITY_MARKERS.get(key, _USER_MARKER)
        host = key == "hostname"
        rule = AnonymizationRule(
            pattern=_word_pattern(
                [value],
                _JOINS_A_HOST if host else _JOINS_A_USER,
                re.IGNORECASE if host else 0,
            ),
            replacement=_keep_escape(marker),
            description=description,
        )
        (later if short and _splits(value, local_user) else rules).append(rule)
    return rules, later


def _build_builtin_rules(attribution: Any = None) -> list[AnonymizationRule]:
    """Build the default rules from the current environment and *attribution*,
    the identity recorded in the session."""
    rules: list[AnonymizationRule] = []

    # Home directory paths, in any case: macOS and Windows ignore it.
    home = _get_home_dir()
    username = _get_username()
    drive = re.match(r"[A-Za-z]:", home)
    path = (home[drive.end():] if drive else home).rstrip("\\/")
    if path:
        # The home's own drive letter also matches inside a word, as in the
        # JSON text "\nC:\Users\al".
        drives = r"(?:" + re.escape(drive.group()) + r"|" + _DRIVES + r")?" if drive else ""
        tilde = r"|" + _TILDE + re.escape(username) if username else ""
        rules.append(AnonymizationRule(
            pattern=re.compile(
                r"(?:" + drives + _path_pattern(path) + tilde + r")" + _HOME_END,
                re.IGNORECASE,
            ),
            replacement="~",
            description="home directory paths",
        ))

    # Email addresses. Before the hostname and username rules: an address that
    # already holds <user> or <hostname> no longer matches.
    rules.append(AnonymizationRule(
        pattern=_EMAIL_RE,
        replacement="<email>",
        description="email addresses",
    ))

    # Hostname, and its first label when it is a full name such as
    # "alices-mbp.local". A label that would match inside the longer user
    # name, such as "john" in "john.smith", is replaced after the user name.
    hostname = _get_hostname()
    label = _short_host_name(hostname)
    later: list[AnonymizationRule] = []
    if label and _splits(label, username):
        later.append(AnonymizationRule(
            pattern=_word_pattern([label], _JOINS_A_HOST, re.IGNORECASE),
            replacement=_keep_escape("<hostname>"),
            description="hostname",
        ))
        label = ""
    hosts = [name for name in (hostname, label) if name]

    # Before the hostname and username rules, which can match a part of a
    # recorded value.
    recorded, recorded_later = _build_recorded_rules(attribution, hosts, username)
    rules += recorded

    if hosts:
        rules.append(AnonymizationRule(
            pattern=_word_pattern(hosts, _JOINS_A_HOST, re.IGNORECASE),
            replacement=_keep_escape("<hostname>"),
            description="hostname",
        ))

    # Username, as a standalone word to avoid false positives
    if username and len(username) >= _MIN_TEXT_LENGTH:
        rules.append(AnonymizationRule(
            pattern=_word_pattern([username], _JOINS_A_USER),
            replacement=_keep_escape("<user>"),
            description="username",
        ))

    return rules + recorded_later + later


_PROJECT_RULE_PATHS = (Path(".agent-strace/anonymize.yaml"), Path(".agent-strace/anonymize.yml"))


class RulesFileError(ValueError):
    """The --anonymize-config file cannot be read or holds no usable rule. The message names it."""


def _read_rules_text(path: Path) -> str:
    """Return the rules file as text, or raise ValueError saying why it cannot be read.

    The file is read as UTF-8 with or without a byte order mark, whatever
    the locale's encoding is.
    """
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ValueError("it does not exist") from None
    except OSError as exc:
        raise ValueError(str(exc.strerror or exc)) from None
    except UnicodeDecodeError:
        raise ValueError("it is not UTF-8 text") from None


def _load_custom_rules(
    config_path: str | Path | None = None, warn: TextIO | None = None,
) -> list[AnonymizationRule]:
    """Return the custom rules from *config_path*, else from the project file.

    A *config_path* that is missing, cannot be read or is not UTF-8, or that
    holds no rule with a valid pattern, raises RulesFileError, so export
    never runs with other rules than the ones named. Without one, the first
    of .agent-strace/anonymize.yaml and
    .agent-strace/anonymize.yml that exists is read. When it cannot be read
    or is not UTF-8, one warning line that names it goes to *warn*
    (default: stderr) and no custom rule is applied.
    """
    if config_path is not None:
        path = Path(config_path)
        try:
            text = _read_rules_text(path)
        except ValueError as exc:
            raise RulesFileError(
                f"cannot read --anonymize-config file {inert(str(path))}: {exc}"
            ) from None
        rules = _parse_custom_rules(text)
        if not rules:
            # A file read without a usable rule would export as if unnamed.
            raise RulesFileError(
                f"cannot use --anonymize-config file {inert(str(path))}: "
                "it holds no rule with a valid pattern"
            )
        return rules

    for path in _PROJECT_RULE_PATHS:
        try:
            found = path.exists()
        except OSError:
            found = True
        if not found:
            continue
        try:
            text = _read_rules_text(path)
        except ValueError as exc:
            (warn or sys.stderr).write(
                f"Warning: cannot read {path}: {exc}; its custom rules were not applied\n"
            )
            return []
        return _parse_custom_rules(text)
    return []


def _parse_custom_rules(text: str) -> list[AnonymizationRule]:
    """Parse a minimal YAML rules file into AnonymizationRule objects.

    Expected format:
        rules:
          - pattern: "regex here"
            replacement: "<REDACTED>"

    Lines end only at CRLF, CR or LF, as in YAML. Another character that
    str.splitlines() ends a line at, such as U+000C or U+2028, stays in its
    line, so it cannot start a top-level key that ends the rules list early.
    Each value is read by _rule_value.
    """
    rules: list[AnonymizationRule] = []
    current: dict = {}
    in_rules = False

    for raw_line in config_lines(text):
        line = raw_line.rstrip()
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped == "rules:":
            in_rules = True
            continue
        # An unindented key starts a new top-level section, which ends the
        # rules list. A "- " item at column 0 is still a rule.
        if line == stripped and not stripped.startswith("- "):
            if current:
                _try_add_rule(current, rules)
            current = {}
            in_rules = False
            continue
        if not in_rules:
            continue
        if stripped.startswith("- "):
            if current:
                _try_add_rule(current, rules)
            current = {}
            rest = stripped[2:].strip()
            if ":" in rest:
                k, _, v = rest.partition(":")
                current[k.strip()] = _rule_value(v)
        elif current is not None and ":" in stripped:
            k, _, v = stripped.partition(":")
            current[k.strip()] = _rule_value(v)

    if current:
        _try_add_rule(current, rules)

    return rules


def _double_quoted(body: str) -> str | None:
    """Return the text of a double-quoted value with \\" read as a quote.

    Every other backslash is kept as written, \\\\ too: files that work
    today write regular expressions such as "192\\.168\\.\\d+" or
    "C:\\\\Users" verbatim, and a YAML decode would change them. \\" reads
    the same in a regular expression as the quote alone. Returns None when
    *body* holds an unescaped quote, or ends with a backslash that escapes
    the closing quote, so the value is not one double-quoted string.
    """
    out: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == '"':
            return None
        if char != "\\":
            out.append(char)
            index += 1
            continue
        if index + 1 == len(body):
            return None
        following = body[index + 1]
        out.append('"' if following == '"' else char + following)
        index += 2
    return "".join(out)


def _single_quoted(body: str) -> str | None:
    """Return the text of a single-quoted value with '' read as one quote.

    Backslashes are kept as written, as in YAML. Returns None when *body*
    holds a quote that is not doubled, so the value is not one
    single-quoted string.
    """
    if "'" in body.replace("''", ""):
        return None
    return body.replace("''", "'")


def _rule_value(raw: str) -> str:
    """Return a rules-file value as the rules read it.

    A value that is one double-quoted string reads \\" as a quote, and one
    that is one single-quoted string reads '' as one quote; other
    backslashes are kept as written in both. Apostrophes at either end of
    the text are dropped, as before. Any other value is read as before:
    quote marks at either end are dropped and the rest is kept as written.
    """
    value = raw.strip()
    text = None
    if len(value) >= 2 and value[0] == value[-1] == '"':
        text = _double_quoted(value[1:-1])
    elif len(value) >= 2 and value[0] == value[-1] == "'":
        text = _single_quoted(value[1:-1])
    if text is None:
        return value.strip('"').strip("'")
    return text.strip("'")


def _try_add_rule(d: dict, rules: list[AnonymizationRule]) -> None:
    pattern_str = d.get("pattern", "")
    replacement = d.get("replacement", "<REDACTED>")
    description = d.get("description", f"custom: {pattern_str[:40]}")
    if pattern_str:
        try:
            rules.append(AnonymizationRule(
                pattern=re.compile(pattern_str),
                replacement=replacement,
                description=description,
            ))
        except re.error:
            pass


# ---------------------------------------------------------------------------
# Core anonymization engine
# ---------------------------------------------------------------------------

def _apply_rules_to_string(
    text: str,
    rules: list[AnonymizationRule],
    result: AnonymizationResult,
) -> str:
    """Apply all rules to a string, recording replacement counts."""
    for rule in rules:
        new_text, count = rule.pattern.subn(rule.replacement, text)
        if count:
            result.record(rule.description, count)
            text = new_text
    return text


def _anonymize_value(
    value: Any,
    rules: list[AnonymizationRule],
    result: AnonymizationResult,
    tags: RelativeTags | None = None,
) -> Any:
    """Recursively anonymize a value (str, dict, list, or scalar)."""
    if isinstance(value, str):
        text = _apply_rules_to_string(value, rules, result)
        return tags.replace(text) if tags else text
    if isinstance(value, dict):
        return {k: _anonymize_value(v, rules, result, tags) for k, v in value.items()}
    if isinstance(value, list):
        return [_anonymize_value(item, rules, result, tags) for item in value]
    return value


def anonymize_event(
    event: TraceEvent,
    rules: list[AnonymizationRule],
    result: AnonymizationResult,
    *,
    tags: RelativeTags | None = None,
) -> TraceEvent:
    """Return a new TraceEvent with anonymized data. Original is unchanged."""
    # The commit ID in code_state names the repository when it is public.
    data = without_code_state(event.data)
    import copy
    new_event = copy.deepcopy(event) if tags and extra_fields(event) else copy.copy(event)
    if tags:
        # Recheck even a session captured without secret redaction. Preserve
        # the same validated evidence digests as TraceStore does at capture.
        from .read_context import pop_content_digests, restore_content_digests

        data, saved = pop_content_digests(event.event_type, data)
        data = redact_data(data)
        fixed = {}
        if (event.event_type == EventType.TOOL_CALL and isinstance(data, dict)
                and "agent_trace_authorization" in data and usable_time(event.timestamp) is not None):
            from .compliance_report import _recorded_authorization

            authorization = _recorded_authorization(event)
            if authorization and authorization[0] == "recorded_event":
                # Work on the redacted copy. The rule ID is free text and
                # still takes part in tagging in its original position.
                record = data["agent_trace_authorization"]
                fixed = {k: record.pop(k) for k in ("schema", "mode", "decision", "policy_sha256")}
        data = _anonymize_value(data, rules, result, tags)
        if fixed:
            data["agent_trace_authorization"].update(_anonymize_value(fixed, rules, result))
        if saved:
            # Apply existing masks but keep digit rules from numbering parts
            # of valid evidence digests as if they were business identifiers.
            read, output, ids = saved
            saved = (_anonymize_value(read, rules, result), _anonymize_value(output, rules, result), ids)
        new_event.data = restore_content_digests(data, saved)
        new_event.tenant_id = _anonymize_value(redact_data(event.tenant_id), rules, result, tags)
        extra = extra_fields(new_event)
        extra.update(_anonymize_value(redact_data(extra), rules, result, tags))
    else:
        new_event.data = _anonymize_value(data, rules, result)
    return new_event


def anonymize_session(
    store: TraceStore,
    session_id: str,
    custom_config: str | Path | None = None,
    *,
    tags: RelativeTags | None = None,
    custom_rules: list[AnonymizationRule] | None = None,
) -> tuple[list[TraceEvent], AnonymizationResult]:
    """Load and anonymize all events for a session.

    Returns (anonymized_events, result_summary). Original store is unchanged.
    *custom_rules*, when given, are used instead of loading the rules file
    again, so a caller that also calls anonymize_meta reads it once.
    """
    events = store.load_events(session_id)
    attribution = store.load_meta(session_id).attribution
    if custom_rules is None:
        custom_rules = _load_custom_rules(custom_config)
    rules = _build_builtin_rules(attribution) + custom_rules
    result = AnonymizationResult()
    anonymized = [anonymize_event(ev, rules, result, tags=tags) for ev in events]
    return anonymized, result


def anonymize_meta(
    store: TraceStore,
    session_id: str,
    result: AnonymizationResult,
    custom_config: str | Path | None = None,
    *,
    tags: RelativeTags | None = None,
    custom_rules: list[AnonymizationRule] | None = None,
) -> dict[str, Any]:
    """Return the session metadata as a dict with every rule applied.

    Recorded identity fields are replaced whole, because the export may run
    on another machine where the built-in rules look for other names.
    Replacements are added to *result*. The stored metadata is unchanged.
    *custom_rules* works as for anonymize_session.
    """
    meta = json.loads(store.load_meta(session_id).to_json())
    attribution = meta.get("attribution")
    if custom_rules is None:
        custom_rules = _load_custom_rules(custom_config)
    rules = _build_builtin_rules(attribution) + custom_rules
    markers: dict[str, str] = {}
    if isinstance(attribution, dict):
        for key in ATTRIBUTION_IDENTITY_FIELDS:
            if attribution.get(key):
                marker, description = _IDENTITY_MARKERS.get(key, _USER_MARKER)
                # No rule matches None, and the key keeps its place.
                attribution[key] = None
                markers[key] = marker
                result.record(description)
    if tags:
        # Only structural IDs skip tagging. Do not exempt arbitrary text or
        # nested values under a malformed parent link.
        links = {"session_id"}
        for key in ("parent_session_id", "parent_event_id"):
            value = meta.get(key)
            if not isinstance(value, str) or not value:
                break
            try:
                validate_session_id(value)
            except ValueError:
                break
            links.add(key)
        meta = {
            key: _anonymize_value(value, rules, result, None if key in links else tags)
            for key, value in redact_data(meta).items()
        }
    else:
        meta = _anonymize_value(meta, rules, result)
    # Set the markers after the rules, so no rule matches inside one.
    if markers:
        meta["attribution"].update(markers)
    return meta


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------

def cmd_anonymize_export(args, out: TextIO = sys.stdout) -> int:
    """Export a session with anonymization applied."""
    store = TraceStore(args.trace_dir)

    session_id = getattr(args, "session_id", None)
    if not session_id:
        session_id = store.get_latest_session_id()
    if not session_id:
        sys.stderr.write("No sessions found.\n")
        return 1

    if not store.session_exists(session_id):
        found = store.find_session(session_id)
        if found:
            session_id = found
        else:
            sys.stderr.write(f"Session not found: {session_id}\n")
            return 1

    dry_run = getattr(args, "dry_run", False)

    paths = getattr(args, "relative_tags", None)
    try:
        tags = RelativeTags(paths[0]) if paths is not None else None
        # Read once, so a warning about the project file prints once.
        custom_rules = _load_custom_rules(getattr(args, "anonymize_config", None))
        anonymized_events, result = anonymize_session(
            store, session_id, tags=tags, custom_rules=custom_rules,
        )
        anonymized_meta = anonymize_meta(
            store, session_id, result, tags=tags, custom_rules=custom_rules,
        )
    except RulesFileError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    except TagError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    except (re.error, IndexError, OverflowError):
        if paths is None:
            raise
        # Invalid replacement group names can include private text.
        sys.stderr.write("Error: cannot apply project anonymization before --relative-tags\n")
        return 1

    def summary() -> None:
        if tags:
            # Project rule descriptions can include the pattern itself.
            out.write(f"Relative tag matches\t{tags.matches}\nDistinct values\t{tags.distinct}\n")
            return
        out.write(f"Anonymizing session {session_id[:16]}...\n\n")
        if result.total_replacements == 0:
            out.write("Nothing to anonymize.\n")
        else:
            out.write("Would redact:\n" if dry_run else "Redacted:\n")
            for desc, count in sorted(result.rules_applied.items()):
                out.write(f"  {count:3d} {desc}\n")

    if dry_run:
        summary()
        return 0

    output_path = getattr(args, "output", "") or f"session-{session_id[:12]}-anon.json"

    export_data = {
        "session_id": session_id,
        "meta": anonymized_meta,
        "anonymized": True,
        "events": [json.loads(ev.to_json()) for ev in anonymized_events],
    }

    try:
        output = Path(output_path)
        if tags and output.exists():
            session = store._session_dir(session_id)
            inputs = (Path(paths[0]), *_PROJECT_RULE_PATHS, session / "meta.json", session / "events.ndjson")
            if any(p.exists() and output.samefile(p) for p in inputs):
                sys.stderr.write("Error: --output would overwrite a session or rules file\n")
                return 1
        output.write_text(json.dumps(export_data, indent=2))
    except OSError as exc:
        sys.stderr.write(f"Error: cannot write {output_path}: {exc.strerror or exc}\n")
        return 1

    summary()
    out.write(f"\nExported anonymized trace to {output_path}\n")
    return 0
