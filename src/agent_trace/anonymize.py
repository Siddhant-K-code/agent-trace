"""Trace anonymization: strip identifying information from exported traces.

Applied at export time — original session data is never modified.
Complements secret redaction (redact.py), which strips secrets at capture
time. Anonymization strips identity: paths, hostnames, usernames, emails.

Rules applied:
  - Home directory paths → ~/relative/path
  - Hostnames (from socket.gethostname()) → <hostname>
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
from typing import Any, TextIO

from .attribution import ATTRIBUTION_IDENTITY_FIELDS
from .event_data import without_code_state
from .models import TraceEvent
from .store import TraceStore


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
    replacement: str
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


def _build_recorded_rules(attribution: Any) -> list[AnonymizationRule]:
    """Build rules from the identity a session recorded about itself."""
    if not isinstance(attribution, dict):
        return []
    recorded = [
        (key, value) for key in ATTRIBUTION_IDENTITY_FIELDS
        if isinstance(value := attribution.get(key), str) and value.strip()
    ]
    rules: list[AnonymizationRule] = []
    for key, value in recorded:
        if key == "os_user":
            rules.append(AnonymizationRule(
                pattern=re.compile(
                    r"(?<!\w)/(?:Users|home)/" + re.escape(value) + r"(?![\w.\-])"
                ),
                replacement="~",
                description="home directory paths",
            ))
    # Longest first: "alice-mbp" is replaced before "alice".
    for key, value in sorted(recorded, key=lambda item: -len(item[1])):
        if len(value) < 3:
            continue
        marker, description = _IDENTITY_MARKERS.get(key, _USER_MARKER)
        rules.append(AnonymizationRule(
            pattern=re.compile(
                _NOT_A_MARKER + r"(?<!\w)" + re.escape(value) + r"(?!\w)",
                re.IGNORECASE if key == "hostname" else 0,
            ),
            replacement=marker,
            description=description,
        ))
    return rules


def _build_builtin_rules(attribution: Any = None) -> list[AnonymizationRule]:
    """Build the default rules from the current environment and *attribution*,
    the identity recorded in the session."""
    rules: list[AnonymizationRule] = []

    # Home directory paths
    home = _get_home_dir()
    if home and home != "/":
        # Match the home dir prefix in paths, replace with ~
        escaped = re.escape(home)
        rules.append(AnonymizationRule(
            pattern=re.compile(escaped + r"(?!\.?[\w\-])(/[^\s\"']*)?"),
            replacement=lambda m: "~" + (m.group(1) or ""),
            description="home directory paths",
        ))

    # Email addresses. Before the hostname and username rules: an address that
    # already holds <user> or <hostname> no longer matches.
    rules.append(AnonymizationRule(
        pattern=_EMAIL_RE,
        replacement="<email>",
        description="email addresses",
    ))

    # Before the hostname and username rules, which can match a part of a
    # recorded value.
    rules += _build_recorded_rules(attribution)

    # Hostname
    hostname = _get_hostname()
    if hostname:
        rules.append(AnonymizationRule(
            pattern=re.compile(
                _NOT_A_MARKER + r"(?<![^\W_])" + re.escape(hostname) + r"(?![^\W_])",
                re.IGNORECASE,
            ),
            replacement="<hostname>",
            description="hostname",
        ))

    # Username
    username = _get_username()
    if username and len(username) >= 3:
        # Only replace when it looks like a standalone word to avoid false positives
        rules.append(AnonymizationRule(
            pattern=re.compile(_NOT_A_MARKER + r"\b" + re.escape(username) + r"\b"),
            replacement="<user>",
            description="username",
        ))

    return rules


def _load_custom_rules(config_path: str | Path | None = None) -> list[AnonymizationRule]:
    """Load custom rules from .agent-strace/anonymize.yaml or the given path."""
    paths = []
    if config_path:
        paths.append(Path(config_path))
    paths += [
        Path(".agent-strace/anonymize.yaml"),
        Path(".agent-strace/anonymize.yml"),
    ]

    for p in paths:
        if p.exists():
            try:
                return _parse_custom_rules(p.read_text())
            except Exception:
                pass
    return []


def _parse_custom_rules(text: str) -> list[AnonymizationRule]:
    """Parse a minimal YAML rules file into AnonymizationRule objects.

    Expected format:
        rules:
          - pattern: "regex here"
            replacement: "<REDACTED>"
    """
    rules: list[AnonymizationRule] = []
    current: dict = {}
    in_rules = False

    for raw_line in text.splitlines():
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
                current[k.strip()] = v.strip().strip('"').strip("'")
        elif current is not None and ":" in stripped:
            k, _, v = stripped.partition(":")
            current[k.strip()] = v.strip().strip('"').strip("'")

    if current:
        _try_add_rule(current, rules)

    return rules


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
) -> Any:
    """Recursively anonymize a value (str, dict, list, or scalar)."""
    if isinstance(value, str):
        return _apply_rules_to_string(value, rules, result)
    if isinstance(value, dict):
        return {k: _anonymize_value(v, rules, result) for k, v in value.items()}
    if isinstance(value, list):
        return [_anonymize_value(item, rules, result) for item in value]
    return value


def anonymize_event(
    event: TraceEvent,
    rules: list[AnonymizationRule],
    result: AnonymizationResult,
) -> TraceEvent:
    """Return a new TraceEvent with anonymized data. Original is unchanged."""
    # The commit ID in code_state names the repository when it is public.
    new_data = _anonymize_value(without_code_state(event.data), rules, result)
    # Build a new event with the same fields but anonymized data
    import copy
    new_event = copy.copy(event)
    new_event.data = new_data
    return new_event


def anonymize_session(
    store: TraceStore,
    session_id: str,
    custom_config: str | Path | None = None,
) -> tuple[list[TraceEvent], AnonymizationResult]:
    """Load and anonymize all events for a session.

    Returns (anonymized_events, result_summary). Original store is unchanged.
    """
    events = store.load_events(session_id)
    attribution = store.load_meta(session_id).attribution
    rules = _build_builtin_rules(attribution) + _load_custom_rules(custom_config)
    result = AnonymizationResult()
    anonymized = [anonymize_event(ev, rules, result) for ev in events]
    return anonymized, result


def anonymize_meta(
    store: TraceStore,
    session_id: str,
    result: AnonymizationResult,
    custom_config: str | Path | None = None,
) -> dict[str, Any]:
    """Return the session metadata as a dict with every rule applied.

    Recorded identity fields are replaced whole, because the export may run
    on another machine where the built-in rules look for other names.
    Replacements are added to *result*. The stored metadata is unchanged.
    """
    meta = json.loads(store.load_meta(session_id).to_json())
    attribution = meta.get("attribution")
    rules = _build_builtin_rules(attribution) + _load_custom_rules(custom_config)
    markers: dict[str, str] = {}
    if isinstance(attribution, dict):
        for key in ATTRIBUTION_IDENTITY_FIELDS:
            if attribution.get(key):
                marker, description = _IDENTITY_MARKERS.get(key, _USER_MARKER)
                # No rule matches None, and the key keeps its place.
                attribution[key] = None
                markers[key] = marker
                result.record(description)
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

    custom_config = getattr(args, "anonymize_config", None)
    dry_run = getattr(args, "dry_run", False)

    anonymized_events, result = anonymize_session(store, session_id, custom_config)
    anonymized_meta = anonymize_meta(store, session_id, result, custom_config)

    if dry_run:
        out.write(f"Anonymizing session {session_id[:16]}...\n\n")
        if result.total_replacements == 0:
            out.write("Nothing to anonymize.\n")
        else:
            out.write("Would redact:\n")
            for desc, count in sorted(result.rules_applied.items()):
                out.write(f"  {count:3d} {desc}\n")
        return 0

    output_path = getattr(args, "output", "") or f"session-{session_id[:12]}-anon.json"

    export_data = {
        "session_id": session_id,
        "meta": anonymized_meta,
        "anonymized": True,
        "events": [json.loads(ev.to_json()) for ev in anonymized_events],
    }

    try:
        Path(output_path).write_text(json.dumps(export_data, indent=2))
    except OSError as exc:
        sys.stderr.write(f"Error: cannot write {output_path}: {exc.strerror or exc}\n")
        return 1

    out.write(f"Anonymizing session {session_id[:16]}...\n\n")
    if result.total_replacements == 0:
        out.write("Nothing to anonymize.\n")
    else:
        out.write("Redacted:\n")
        for desc, count in sorted(result.rules_applied.items()):
            out.write(f"  {count:3d} {desc}\n")
    out.write(f"\nExported anonymized trace to {output_path}\n")
    return 0
