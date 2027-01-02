"""Permission audit trail for agent sessions.

Checks every tool_call event against a policy file (.agent-scope.json)
and auto-flags sensitive file access even without a policy.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple, TextIO

from .capture_config import CaptureConfigChange, capture_config_changes
from .event_data import (
    EDIT_TOOLS,
    edited_paths,
    event_paths,
    is_edit,
    is_editor_view,
    object_field,
    require_object_event_data,
    str_field,
)
from .fileutil import NotRegularFileError, open_regular_file
from .inert import inert
from .masked_exit import call_command
from .models import EventType, TraceEvent
from .own_scripts import OwnScriptRun, own_script_runs
from .read_context import FILE_READ_TOOLS
from .sensitive_paths import (  # noqa: F401  re-exported for callers and tests
    SENSITIVE_PATTERNS,
    _glob_match,
    _glob_match_recursive,
    _match_parts,
    allow_rule_matches,
    deny_rule_matches,
    is_sensitive_path,
)
from .session_paths import runs_command
from .skills import READ_TOOLS
from .store import TraceStore

if TYPE_CHECKING:
    from .recorded_setup import UnpinnedServer


Verdict = Literal["allowed", "denied", "no_policy"]


# ---------------------------------------------------------------------------
# Policy loading
# ---------------------------------------------------------------------------

# The policy file audit, policy backtest, policy coverage and watch read when
# no --policy is given. A missing default file means no policy.
DEFAULT_POLICY_PATH = ".agent-scope.json"


class PolicyFileError(ValueError):
    """A policy file named with ``--policy`` that can't be used.

    The message names the file: it does not exist, can't be read, or does not
    hold a JSON object.
    """


class PolicyFileNotFoundError(PolicyFileError):
    """A policy file that does not exist."""


class PolicyShapeError(ValueError):
    """A policy whose sections or rule lists have the wrong shape."""


def shown_policy_path(path: str | Path) -> str:
    """Return *path* as an error shows it: as given when it is printable."""
    text = str(path)
    return text if text and text.isprintable() else repr(text)


def _read_regular_text(path: str | Path) -> str:
    """Return the UTF-8 text of the regular file at *path* (see open_regular_file)."""
    with open(open_regular_file(path), encoding="utf-8") as f:
        return f.read()


def read_policy_file(path: str | Path, *, regular_only: bool = False) -> dict:
    """Return the JSON object in the policy file at *path*.

    Raises PolicyFileError when *path* is empty, the file does not exist or
    can't be read, or it does not hold a JSON object. A file that does not
    exist raises PolicyFileNotFoundError.

    With *regular_only*, as watch reads its policy, the file is opened
    without waiting for a writer and must be a regular file: a pipe or a
    device raises PolicyFileError.
    """
    shown = shown_policy_path(path)
    if not str(path):
        raise PolicyFileError("--policy names no file")
    if "\0" in str(path):
        # No file name holds one, and the open would raise ValueError.
        raise PolicyFileError(
            f"could not read policy file {shown}: the name holds a NUL character"
        )
    try:
        if regular_only:
            text = _read_regular_text(path)
        else:
            text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise PolicyFileNotFoundError(f"policy file not found: {shown}") from None
    except NotRegularFileError:
        raise PolicyFileError(f"policy file {shown} is not a regular file") from None
    except OSError as exc:
        raise PolicyFileError(
            f"could not read policy file {shown}: {exc.strerror or exc}"
        ) from None
    except UnicodeDecodeError as exc:
        raise PolicyFileError(f"policy file {shown} is not valid JSON: {exc}") from None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise PolicyFileError(f"policy file {shown} is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise PolicyFileError(f"policy file {shown} does not hold a JSON object")
    return data


def _policy_mapping(value: object, field_name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise PolicyShapeError(f"policy field {field_name!r} must be an object")
    return value


def _policy_patterns(section: Mapping[str, object], key: str, field_name: str) -> list[str]:
    value = section.get(key, [])
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise PolicyShapeError(f"policy field {field_name!r} must be a list of strings")
    return value


def checked_policy(data: object) -> Policy:
    """Return the policy in *data*, checking the shape of every rule.

    Raises PolicyShapeError when a section is not an object, a rule list is
    not a list of strings, or ``network.deny_all`` is not a boolean.
    """
    root = _policy_mapping(data, "<root>")
    files = _policy_mapping(root.get("files", {}), "files")
    reads = _policy_mapping(files.get("read", {}), "files.read")
    writes = _policy_mapping(files.get("write", {}), "files.write")
    commands = _policy_mapping(root.get("commands", {}), "commands")
    network = _policy_mapping(root.get("network", {}), "network")

    deny_all = network.get("deny_all", False)
    if not isinstance(deny_all, bool):
        raise PolicyShapeError("policy field 'network.deny_all' must be a boolean")

    return Policy(
        file_read_allow=_policy_patterns(reads, "allow", "files.read.allow"),
        file_read_deny=_policy_patterns(reads, "deny", "files.read.deny"),
        file_write_allow=_policy_patterns(writes, "allow", "files.write.allow"),
        file_write_deny=_policy_patterns(writes, "deny", "files.write.deny"),
        cmd_allow=_policy_patterns(commands, "allow", "commands.allow"),
        cmd_deny=_policy_patterns(commands, "deny", "commands.deny"),
        network_deny_all=deny_all,
        network_allow=_policy_patterns(network, "allow", "network.allow"),
    )


@dataclass
class Policy:
    file_read_allow: list[str] = field(default_factory=list)
    file_read_deny: list[str] = field(default_factory=list)
    file_write_allow: list[str] = field(default_factory=list)
    file_write_deny: list[str] = field(default_factory=list)
    cmd_allow: list[str] = field(default_factory=list)
    cmd_deny: list[str] = field(default_factory=list)
    network_deny_all: bool = False
    network_allow: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict) -> Policy:
        files = d.get("files", {})
        read = files.get("read", {})
        write = files.get("write", {})
        cmds = d.get("commands", {})
        net = d.get("network", {})
        return cls(
            file_read_allow=read.get("allow", []),
            file_read_deny=read.get("deny", []),
            file_write_allow=write.get("allow", []),
            file_write_deny=write.get("deny", []),
            cmd_allow=cmds.get("allow", []),
            cmd_deny=cmds.get("deny", []),
            network_deny_all=net.get("deny_all", False),
            network_allow=net.get("allow", []),
        )

    @classmethod
    def load(cls, path: str | Path, *, required: bool = False) -> Policy | None:
        """Return the policy in the file at *path*.

        By default a missing file gives None, and a file that can't be read
        or is not JSON gives None and a warning. With *required*, as for a
        file named with ``--policy``, each of them raises PolicyFileError,
        and rules of the wrong shape raise PolicyShapeError naming the file.
        """
        if required:
            data = read_policy_file(path)
            try:
                return checked_policy(data)
            except PolicyShapeError as exc:
                raise PolicyShapeError(f"policy file {shown_policy_path(path)}: {exc}") from None
        p = Path(path)
        if not p.exists():
            return None
        try:
            return cls.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"Warning: malformed policy file {p}: {exc}\n")
            return None
        except OSError as exc:
            sys.stderr.write(f"Warning: could not read policy file {p}: {exc}\n")
            return None


# ---------------------------------------------------------------------------
# Audit result types
# ---------------------------------------------------------------------------

@dataclass
class AuditEntry:
    event: TraceEvent
    event_index: int          # 1-based
    action: str               # human-readable description
    verdict: Verdict
    reason: str               # why this verdict was reached
    sensitive: bool = False   # auto-flagged as sensitive


@dataclass
class AuditReport:
    session_id: str
    total_events: int
    total_tool_calls: int
    entries: list[AuditEntry]
    policy_loaded: bool
    # Files the session wrote and later ran. Not a policy violation.
    executed_own_scripts: list[OwnScriptRun] = field(default_factory=list)
    # Changes to the files that control capture. Not a policy violation.
    capture_config_changed: list[CaptureConfigChange] = field(default_factory=list)
    # MCP servers that can run other code at the next start. Not a policy violation.
    unpinned_mcp_servers: list[UnpinnedServer] = field(default_factory=list)

    @property
    def allowed(self) -> list[AuditEntry]:
        return [e for e in self.entries if e.verdict == "allowed"]

    @property
    def denied(self) -> list[AuditEntry]:
        return [e for e in self.entries if e.verdict == "denied"]

    @property
    def no_policy(self) -> list[AuditEntry]:
        return [e for e in self.entries if e.verdict == "no_policy"]

    @property
    def sensitive_accesses(self) -> list[AuditEntry]:
        return [e for e in self.entries if e.sensitive]


_is_sensitive = is_sensitive_path


def _cmd_matches(cmd: str, patterns: list[str]) -> bool:
    cmd_lower = cmd.lower().strip()
    for pat in patterns:
        pat_lower = pat.lower().strip()
        if cmd_lower == pat_lower:
            return True
        # Prefix match only at a word boundary (followed by space or end of string)
        if cmd_lower.startswith(pat_lower) and (
            len(cmd_lower) == len(pat_lower)
            or cmd_lower[len(pat_lower)] == " "
        ):
            return True
        if fnmatch.fnmatch(cmd_lower, pat_lower):
            return True
    return False


# One piece of a shell word: single-quoted, double-quoted, escaped or plain text.
# Then what separates words, and a quote or backslash that has no partner.
_SHELL_PIECE_RE = re.compile(
    r"""'([^']*)'|"([^"\\]*(?:\\.[^"\\]*)*)"|\\(.)|([^\s;|&<>()'"\\]+)|([\s;|&<>()]+)|(.)""",
    re.DOTALL | re.ASCII,
)
# Syntax that _shell_words does not follow, with comments and "$(...)".
_SHELL_UNFOLLOWED_RE = re.compile(r"`|\$[{'\"]|<<")

# curl accepts one to three slashes, and the scheme in any case. The second part
# leaves out "sed 's/http:/https:/g'", which has no URL.
_URL_START_RE = re.compile(r"https?://{1,2}|(?<![/|#])https?:/", re.ASCII | re.IGNORECASE)
_RAW_HOST_RE = re.compile(r"[^/\s]*", re.ASCII)
_AUTHORITY_RE = re.compile(r"[^/?#\s]*", re.ASCII)
_UNQUOTED_RE = re.compile(r"[^;|&<>()]*")
# Text the shell or curl can still turn into something else.
_UNRESOLVED_RE = re.compile(r"""["'`\\${}*?]""")
_HOST_PORT_RE = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[^\[\]:]+)(?::[0-9]*)?")


def _shell_words(command: str) -> list[str]:
    """Split ``command`` into words and remove the quotes, as a shell does.

    Return the command itself as the only word if it holds syntax that this
    function does not follow. Its quotes then stay in the text.
    """
    if _SHELL_UNFOLLOWED_RE.search(command):
        return [command]
    words: list[str] = []
    word: list[str] = []
    for piece in _SHELL_PIECE_RE.finditer(command):
        single, double, escaped, plain, separator, unclosed = piece.groups()
        comment = plain and plain.startswith("#") and not word
        if unclosed or comment or (double and "$(" in double):
            return [command]
        if separator:
            words.append("".join(word))
            word = []
        elif double is not None:
            word.append(re.sub(r"\\(?:\n|([\"\\$`]))", r"\1", double))
        elif escaped != "\n":  # A backslash before a line break joins the lines.
            word.append(single or escaped or plain or "")
    words.append("".join(word))
    return words


def _has_glob(raw: str) -> bool:
    """Return whether the shell can replace this text of a URL with a file name.

    Any bracket counts, also around an IPv6 address: unquoted, ``[::1]`` matches
    a file named ``1``. The marker of a redacted password counts too: the
    password may have held a glob.
    """
    return "*" in raw or "?" in raw or "[" in raw


def _authority_host(authority: str) -> str | None:
    """Return the host of ``user:password@host:port``, or None if it is not certain."""
    if _UNRESOLVED_RE.search(authority):
        return None
    match = _HOST_PORT_RE.fullmatch(authority.rpartition("@")[2])
    return match.group(1) if match else None


def _extract_urls(text: str) -> list[str]:
    """Return the host of each http or https URL in a shell command, without a port.

    A URL whose host is not certain gives its raw text without the password, which
    no allow rule matches by accident. A shell operator ends a URL, but not inside quotes. If
    that makes a difference, both hosts are returned and both must be allowed.
    """
    hosts: list[str] = []
    for word in _shell_words(text):
        for start in _URL_START_RE.finditer(word):
            raw = _RAW_HOST_RE.match(word, start.end()).group()
            if not raw:
                continue
            glob = _has_glob(raw)
            user, at, host = raw.rpartition("@")
            if ":" in user and user != "[REDACTED:basic-auth]":
                # "*" keeps a password with a glob apart from one without.
                raw = user.partition(":")[0] + ":" + "*" * glob + at + host
            if glob:
                hosts.append(raw)
                continue
            quoted = _AUTHORITY_RE.match(word, start.end()).group()
            unquoted = _UNQUOTED_RE.match(quoted).group()
            hosts.append(_authority_host(unquoted) or raw)
            rest = quoted[len(unquoted):]
            if rest and (start.start() == 0 or re.search(r"[@.]", rest) or _UNRESOLVED_RE.search(rest)):
                hosts.append(_authority_host(quoted) or raw)
    return hosts


def _host_matches(host: str, allowed: str) -> bool:
    if allowed == "*":
        return True
    if _authority_host(host) == host and not _has_glob(host):
        return host == allowed or fnmatch.fnmatch(host, allowed)
    # Raw text of an uncertain host: no pattern matches it, and a glob never passes.
    return host == allowed and not _has_glob(host)


def _url_allowed(host: str, policy: Policy) -> bool:
    if not policy.network_deny_all:
        return True
    return any(_host_matches(host, allowed) for allowed in policy.network_allow)


# ---------------------------------------------------------------------------
# What a policy checks in a tool call
# ---------------------------------------------------------------------------

# Lower-cased names of tools that read files: the shared read tool sets, and
# the search tools audit has always checked as reads. An editor call whose
# command is "view" reads too (see is_editor_view).
_READ_TOOLS = FILE_READ_TOOLS | READ_TOOLS | {"grep", "glob"}
# Tools that write files besides those is_edit counts. compliance-report
# counts them as writes. No policy rule checks them.
_EXTRA_WRITE_TOOLS = frozenset({"file_write"})
# Write tools that still count as the last part of an MCP tool name, such as
# mcp__filesystem__write_file. Single words such as "edit" or "create" are
# too common in other MCP tools to count there, as in cognitive-debt.
_MCP_WRITE_TOOLS = frozenset(
    name for name in EDIT_TOOLS | _EXTRA_WRITE_TOOLS if "_" in name
)
# The tools audit checked before it used the shared definitions. A call to
# one of them that names no path or command still adds no entry.
_FIRST_CHECKED_TOOLS = frozenset({"read", "view", "grep", "glob", "bash"})
# Tools with a "command" argument that start an agent, not a process:
# OpenCode's task tool records the slash command that started a subtask.
_NOT_SHELL_TOOLS = frozenset({"task"})
# Read tools whose path is a file in another repository, such as GitHub's
# get_file_contents with its owner and repo. No local files.read rule
# checks them.
_REMOTE_READ_TOOLS = frozenset({"get_file_contents"})
# A path such as https://host/x or s3://bucket/x names no local file. A
# file:// URI does.
_URL_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+://")


def _is_local_path(value: str) -> bool:
    """Return False for a URL with a scheme other than ``file``."""
    match = _URL_SCHEME_RE.match(value.lstrip())
    return match is None or match.group().lower() == "file://"


def _operation_name(name: str) -> str:
    """Return the tool name that classifies a call to *name*.

    *name* is lower-cased. An MCP tool, ``mcp__<server>__<tool>``, counts as
    its last part when that part is a _READ_TOOLS tool, as hooks read it for
    read metadata (see read_context), or a _MCP_WRITE_TOOLS tool. Any other
    name stays as given. audit, the policy commands and compliance-report
    all classify a call by this name.
    """
    if name.startswith("mcp__") and "__" in name[5:]:
        suffix = name.split("__")[-1]
        if suffix in _READ_TOOLS or suffix in _MCP_WRITE_TOOLS:
            return suffix
    return name


class PolicyCheck(NamedTuple):
    """The policy rule that checks one tool call, and what it checks."""

    # "read" for files.read, "write" for files.write, "command" for commands
    # and network, or "" when no rule checks the call.
    rule: str
    # The tool name the call counts as (see _operation_name).
    tool: str
    # The paths the files rule checks, in order, or the one command.
    values: list[str]


def policy_check(event: TraceEvent) -> PolicyCheck:
    """Return the rule that checks a tool call, and the paths or command it checks.

    The tool name is the call's ``tool_name``, lower-cased, read as
    :func:`_operation_name` reads it.

    - ``grep`` and ``glob`` are reads of their ``file_path``, ``path`` or
      ``pattern`` argument, the first one set. A pattern is a search
      pattern, but it can name a file. No other tool's pattern is a path,
      not even that of an MCP ``grep`` or ``glob``.
    - Any other _READ_TOOLS tool, and an editor call whose command is
      "view", reads every local path :func:`event_paths` returns. A URL
      with a scheme other than ``file``, such as ``https://`` or ``s3://``,
      is not a local path. A read that names only such URLs, and a
      _REMOTE_READ_TOOLS call, is checked by no rule.
    - A call :func:`is_edit` counts writes every path :func:`edited_paths`
      returns, each file of a patch included.
    - A call :func:`runs_command` counts runs the command
      :func:`call_command` returns, stripped. That is a SHELL_TOOLS call,
      or another tool with a ``command`` or ``cmd`` argument. A list such
      as ``["ls", "-la"]`` is joined, and ``["bash", "-lc", SCRIPT]`` gives
      its script. An edit, an editor view, a slash command, a
      _NOT_SHELL_TOOLS call and an MCP tool run no command.

    ``values`` is empty when the call names no path or command.
    """
    name = str_field(event.data, "tool_name", "").lower()
    tool = _operation_name(name)
    # The recorded name: an MCP search tool's pattern is a search pattern.
    if name in ("grep", "glob"):
        args = object_field(event.data, "arguments", {}) or {}
        path = str(args.get("file_path") or args.get("path") or args.get("pattern") or "")
        return PolicyCheck("read", tool, [path] if path else [])
    if tool in _REMOTE_READ_TOOLS:
        return PolicyCheck("", tool, [])
    if tool in _READ_TOOLS or is_editor_view(event, tool):
        paths = event_paths(event, tool)
        local = [path for path in paths if _is_local_path(path)]
        return PolicyCheck("read" if local or not paths else "", tool, local)
    if is_edit(event, tool):
        return PolicyCheck("write", tool, edited_paths(event, tool))
    # The recorded name, so that an MCP tool never counts as a shell call.
    if name not in _NOT_SHELL_TOOLS and runs_command(event, name):
        command = call_command(event).strip()
        return PolicyCheck("command", tool, [command] if command else [])
    return PolicyCheck("", tool, [])


# ---------------------------------------------------------------------------
# Per-event audit logic
# ---------------------------------------------------------------------------

def _audit_event(
    event: TraceEvent,
    index: int,
    policy: Policy | None,
) -> list[AuditEntry]:
    """Return zero or more AuditEntry objects for a single tool_call event.

    :func:`policy_check` decides which rule checks the call. A read adds one
    entry per local path and an edit one per file. A command adds one entry
    per URL host and one for the command. Any other call, and a read, edit
    or command that names nothing to check, adds one generic entry, except a
    Read, View, Grep, Glob or Bash call that names nothing, which adds none.

    A path is checked once its ``.`` and ``..`` are resolved, as text: an
    allow rule admits only the resolved path, and a deny rule matches the
    path as given or resolved (see :func:`deny_rule_matches`).
    """
    entries: list[AuditEntry] = []
    data = event.data
    rule, tool, values = policy_check(event)

    # --- File read: Read, Grep, read_file, an editor view, an MCP read ---
    if rule == "read" and values:
        action_verb = "Glob" if tool == "glob" else ("Grep" if tool == "grep" else "Read")
        for path in values:
            sensitive = _is_sensitive(path)
            if policy and (policy.file_read_allow or policy.file_read_deny):
                if deny_rule_matches(path, policy.file_read_deny):
                    verdict, reason = "denied", "denied by files.read.deny"
                elif policy.file_read_allow and not allow_rule_matches(path, policy.file_read_allow):
                    verdict, reason = "denied", "not in files.read.allow"
                else:
                    verdict, reason = "allowed", "matches files.read.allow"
            else:
                verdict, reason = "no_policy", "no file read policy"
            entries.append(AuditEntry(
                event=event, event_index=index,
                action=f"{action_verb} {path}",
                verdict=verdict, reason=reason, sensitive=sensitive,
            ))

    # --- File write / edit ---
    elif rule == "write" and values:
        for path in values:
            sensitive = _is_sensitive(path)
            if policy and (policy.file_write_allow or policy.file_write_deny):
                if deny_rule_matches(path, policy.file_write_deny):
                    verdict, reason = "denied", "denied by files.write.deny"
                elif policy.file_write_allow and not allow_rule_matches(path, policy.file_write_allow):
                    verdict, reason = "denied", "not in files.write.allow"
                else:
                    verdict, reason = "allowed", "matches files.write.allow"
            else:
                verdict, reason = "no_policy", "no file write policy"
            entries.append(AuditEntry(
                event=event, event_index=index,
                action=f"Write {path}",
                verdict=verdict, reason=reason, sensitive=sensitive,
            ))

    # --- Shell command: Bash, exec_command, run_shell_command, powershell ---
    elif rule == "command" and values:
        for cmd in values:
            # Network access check: scan command for URLs
            urls = _extract_urls(cmd)
            network_denied = False
            for url_host in urls:
                if policy:
                    net_ok = _url_allowed(url_host, policy)
                    net_verdict: Verdict = "allowed" if net_ok else "denied"
                    net_reason = (
                        "allowed by network.allow"
                        if net_ok
                        else "denied by network.deny_all"
                    )
                    if not net_ok:
                        network_denied = True
                else:
                    net_verdict = "no_policy"
                    net_reason = "no network policy"
                entries.append(AuditEntry(
                    event=event, event_index=index,
                    action=f"Network access {url_host}",
                    verdict=net_verdict, reason=net_reason,
                ))

            # Command policy check — skip if a network violation already covers
            # this event to avoid double-counting the same command.
            if network_denied:
                pass
            elif policy and (policy.cmd_allow or policy.cmd_deny):
                if _cmd_matches(cmd, policy.cmd_deny):
                    verdict, reason = "denied", "denied by commands.deny"
                elif policy.cmd_allow and not _cmd_matches(cmd, policy.cmd_allow):
                    verdict, reason = "denied", "not in commands.allow"
                else:
                    verdict, reason = "allowed", "matches commands.allow"
            else:
                verdict, reason = "no_policy", "no command policy"

            if not network_denied:
                entries.append(AuditEntry(
                    event=event, event_index=index,
                    action=f"Ran: {cmd[:80]}{'...' if len(cmd) > 80 else ''}",
                    verdict=verdict, reason=reason,
                ))

    # A Read, View, Grep, Glob or Bash call that names nothing, as before.
    elif rule and str_field(data, "tool_name", "").lower() in _FIRST_CHECKED_TOOLS:
        pass

    # --- Generic tool call (MCP tools, Agent, TodoWrite, etc.) ---
    # No policy rules cover arbitrary tool types; always no_policy regardless
    # of whether a policy file is loaded. Add explicit tool rules to the policy
    # file's "commands" section to cover these if needed.
    else:
        entries.append(AuditEntry(
            event=event, event_index=index,
            action=f"Tool: {str_field(data, 'tool_name', '?')}",
            verdict="no_policy",
            reason="no policy rule for this tool type",
        ))

    return entries


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

# The policy check reads the data of every event of these types. own_script_runs
# and capture_config_changes read other types too, but skip data that is not an
# object.
AUDIT_DATA_EVENT_TYPES = frozenset({EventType.TOOL_CALL})


def audit_session(
    store: TraceStore,
    session_id: str,
    policy_path: str | Path = DEFAULT_POLICY_PATH,
) -> AuditReport:
    """Audit all tool_call events in *session_id* against *policy_path*.

    A missing policy file means no policy, as for the default file.
    """
    events = store.load_events(session_id)
    return _audit_events(session_id, events, Policy.load(policy_path))


def _audit_events(
    session_id: str,
    events: list[TraceEvent],
    policy: Policy | None,
) -> AuditReport:
    """Audit the tool_call events in *events* against *policy*."""
    # Imported here: it loads the hook modules, which importers of audit may not need.
    from .recorded_setup import unpinned_mcp_servers

    entries: list[AuditEntry] = []
    tool_call_count = 0

    for i, event in enumerate(events):
        if event.event_type != EventType.TOOL_CALL:
            continue
        tool_call_count += 1
        entries.extend(_audit_event(event, i + 1, policy))

    return AuditReport(
        session_id=session_id,
        total_events=len(events),
        total_tool_calls=tool_call_count,
        entries=entries,
        policy_loaded=policy is not None,
        executed_own_scripts=own_script_runs(events),
        capture_config_changed=capture_config_changes(events),
        unpinned_mcp_servers=unpinned_mcp_servers(events),
    )


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def format_audit(report: AuditReport, out: TextIO = sys.stdout) -> None:
    """Write a human-readable audit report to *out*.

    Each action and reason goes through inert(), so an escape code or a line
    break from the trace or the policy file shows as text.
    """
    w = out.write
    policy_note = "" if report.policy_loaded else " (no policy file)"
    w(f"\nAUDIT: Session {report.session_id[:12]}"
      f" ({report.total_events} events, {report.total_tool_calls} tool calls)"
      f"{policy_note}\n\n")

    if report.allowed:
        w(f"✅ Allowed ({len(report.allowed)}):\n")
        for e in report.allowed[:20]:
            w(f"  {inert(e.action)}\n")
        if len(report.allowed) > 20:
            w(f"  ... and {len(report.allowed) - 20} more\n")
        w("\n")

    if report.no_policy:
        w(f"⚠️  No policy ({len(report.no_policy)}):\n")
        for e in report.no_policy[:20]:
            w(f"  {inert(e.action)}  ({inert(e.reason)})\n")
        if len(report.no_policy) > 20:
            w(f"  ... and {len(report.no_policy) - 20} more\n")
        w("\n")

    if report.denied:
        w(f"❌ Violations ({len(report.denied)}):\n")
        for e in report.denied:
            w(f"  {inert(e.action)}  ← {inert(e.reason)}\n")
        w("\n")

    if report.sensitive_accesses:
        w(f"🔐 Sensitive files accessed ({len(report.sensitive_accesses)}):\n")
        for e in report.sensitive_accesses:
            w(f"  {inert(e.action)}  (event #{e.event_index})\n")
        w("\n")

    if report.capture_config_changed:
        w(f"⚙️  Changed files that control capture ({len(report.capture_config_changed)}):\n")
        for change in report.capture_config_changed:
            w(f"  {inert(change.path)}  "
              f"(event #{change.event_index + 1} {inert(change.event_id)})\n")
        w("\n")

    if report.executed_own_scripts:
        w(f"📜 Ran a script this session wrote ({len(report.executed_own_scripts)}):\n")
        for run in report.executed_own_scripts:
            changed = ", changed in between" if run.changed else ""
            w(f"  {inert(run.path)}  "
              f"(written in event #{run.written_index + 1} {inert(run.written_event_id)}, "
              f"run in event #{run.run_index + 1} {inert(run.run_event_id)}{changed})\n")
        w("\n")

    if report.unpinned_mcp_servers:
        w(f"📌 MCP servers not pinned to a version ({len(report.unpinned_mcp_servers)}):\n")
        for server in report.unpinned_mcp_servers:
            package = " ".join(filter(None, (server.program, server.package)))
            version = "version unknown" if server.version in ("", "unknown") else server.version
            detail = ", ".join(filter(None, (package, version)))
            w(f"  {inert(server.name or 'unnamed')}  "
              f"({inert(server.scope or 'unknown scope')}: {inert(detail)})\n")
        w("\n")

    if not (report.denied or report.sensitive_accesses or report.capture_config_changed):
        w("No violations found.\n\n")


# ---------------------------------------------------------------------------
# Hash-chain verification
# ---------------------------------------------------------------------------

@dataclass
class ChainVerifyResult:
    """The hash-chain check of one session.

    ``state`` is one of the hash-chain states in docs/trace-schema.md, or
    ``missing`` when the session has no events.ndjson. ``ok`` is true only
    for ``unanchored``: every event after the first links to the exact
    previous line. ``broken`` is true when a link does not match, a line
    can't be read, or events.ndjson is missing. A stream with missing links
    is neither ``ok`` nor ``broken``.
    """

    session_id: str
    ok: bool
    total_events: int
    broken_at: int | None = None   # 0-based index of first broken link
    broken_event_id: str = ""
    state: str = ""
    broken: bool = False
    # Links that are present and match, counted up to a broken link.
    links_verified: int = 0
    # 0-based index of the first event after the first with no prev_hash.
    first_unlinked_at: int | None = None
    # SHA-256 of the last line, as in the EU AI Act export. "" for no lines.
    root_hash: str = ""

    def format(self, out: TextIO = sys.stdout) -> None:
        """Write the result to *out*.

        The event ID comes from the event line and can be any JSON value, so
        it goes through inert() and an escape code in it shows as text.
        """
        if self.ok:
            out.write(f"✅ Chain intact — {self.total_events} events verified\n")
        elif self.state == "partial":
            out.write(
                f"❌ Chain incomplete: event #{self.first_unlinked_at} has no hash link "
                f"({self.links_verified} of {self.total_events - 1} links present)\n"
                "   An edit to the event before a missing link can't be detected.\n"
            )
        elif self.state == "legacy":
            out.write(
                f"❌ No hash links in {self.total_events} events\n"
                "   The session was recorded before v0.62.0, or its links were removed. "
                "An edit can't be detected.\n"
            )
        elif self.state == "empty":
            out.write("❌ No events to verify\n")
        elif self.state == "missing":
            out.write("❌ No event stream to verify: events.ndjson is missing\n")
        else:
            out.write(
                f"❌ Chain broken at event #{self.broken_at} "
                f"(id={inert(self.broken_event_id)})\n"
                f"   {self.total_events} events checked — session may have been tampered with\n"
            )


def verify_chain(store: TraceStore, session_id: str) -> ChainVerifyResult:
    """Verify the SHA-256 hash chain for a session's event log.

    Each event after the first stores prev_hash = SHA-256 of the previous
    event's exact JSON line. See verify_chain_lines for the states.
    """
    events_path = store._session_file(session_id, "events.ndjson", "event stream")
    if not events_path.exists():
        return ChainVerifyResult(
            session_id=session_id, ok=False, total_events=0,
            state="missing", broken=True,
        )

    # Split the bytes the way validate does, so both see the same lines.
    # surrogateescape keeps a line that is not UTF-8, so the check reports
    # it as broken instead of raising.
    lines = [
        line.decode("utf-8", "surrogateescape")
        for line in events_path.read_bytes().splitlines()
        if line.strip()
    ]
    return verify_chain_lines(lines, session_id=session_id)


def verify_chain_lines(
    lines: list[str],
    *,
    session_id: str = "",
) -> ChainVerifyResult:
    """Check the hash links in already-read event lines, one event per line.

    The first event must have no ``prev_hash``. Each later event must hold
    the SHA-256 of the exact previous line. The state is:

    - ``empty``: no lines
    - ``legacy``: two or more events and no links
    - ``partial``: some links missing, and every present link matches
    - ``unanchored``: every link present and matching. One event is
      ``unanchored``.
    - ``broken``: a link does not match, the first event has a
      ``prev_hash``, a ``prev_hash`` is not a string, or a line is not a
      UTF-8 JSON object. The check stops at that line.

    Only ``unanchored`` sets ``ok``. Only ``broken`` sets ``broken``.
    ChainVerifier runs the same check one line at a time.
    """
    verifier = ChainVerifier()
    for line in lines:
        verifier.add(line)
    return verifier.result(session_id=session_id)


class ChainVerifier:
    """verify_chain_lines for a reader that has one line at a time.

    Call add() with each line, in order, then result(). Only the last line
    and the digest of the one before it are held, so a reader of a large
    file never holds all of it.
    """

    def __init__(self) -> None:
        self.total = 0
        self._last: str | None = None
        self._links = 0
        self._unlinked = 0
        self._first_unlinked: int | None = None
        self._broken_at: int | None = None
        self._broken_event_id = ""
        self._prev_digest = ""

    def add(self, line: str) -> None:
        import hashlib

        i = self.total
        self.total += 1
        self._last = line
        if self._broken_at is not None:
            return
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            self._broken_at = i
            return
        if not isinstance(obj, dict):
            self._broken_at = i
            return
        event_id = obj.get("event_id", "")
        stored = obj.get("prev_hash", "")
        try:
            raw = line.encode("utf-8")
        except UnicodeEncodeError:
            self._broken_at, self._broken_event_id = i, event_id
            return
        if i == 0:
            if stored != "":
                self._broken_at, self._broken_event_id = i, event_id
                return
        elif not isinstance(stored, str) or (stored and stored != self._prev_digest):
            self._broken_at, self._broken_event_id = i, event_id
            return
        elif stored:
            self._links += 1
        else:
            self._unlinked += 1
            if self._first_unlinked is None:
                self._first_unlinked = i
        self._prev_digest = hashlib.sha256(raw).hexdigest()

    def result(self, *, session_id: str = "") -> ChainVerifyResult:
        import hashlib

        total = self.total
        root_hash = ""
        if self._last is not None:
            try:
                root_hash = hashlib.sha256(
                    self._last.encode("utf-8", "surrogateescape")
                ).hexdigest()
            except UnicodeEncodeError:
                root_hash = ""
        if self._broken_at is not None:
            state = "broken"
        elif total == 0:
            state = "empty"
        elif self._unlinked == 0:
            state = "unanchored"
        elif self._unlinked == total - 1:
            state = "legacy"
        else:
            state = "partial"
        return ChainVerifyResult(
            session_id=session_id,
            ok=state == "unanchored",
            total_events=total,
            broken_at=self._broken_at,
            broken_event_id=self._broken_event_id,
            state=state,
            broken=state == "broken",
            links_verified=self._links,
            first_unlinked_at=self._first_unlinked,
            root_hash=root_hash,
        )


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------

def cmd_audit(args: argparse.Namespace) -> int:
    """CLI handler for ``audit``.

    A file named with ``--policy`` must exist and hold a JSON object, or
    audit exits 2 before it reads the session. If its rules have the wrong
    shape, audit exits 1, as ``policy backtest`` does. With no ``--policy``,
    a missing .agent-scope.json means no policy, as before.
    """
    policy_arg = getattr(args, "policy", None)
    policy: Policy | None = None
    if policy_arg is not None:
        try:
            policy = Policy.load(policy_arg, required=True)
        except PolicyFileError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 2
        except PolicyShapeError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1

    store = TraceStore(args.trace_dir)

    session_id = args.session_id
    if not session_id:
        session_id = store.get_latest_session_id()
    if not session_id:
        sys.stderr.write("No sessions found.\n")
        return 1
    full_id = store.find_session(session_id)
    if not full_id:
        sys.stderr.write(f"Session not found: {session_id}\n")
        return 1

    # --verify-chain: check hash chain integrity before policy audit
    chain_result = None
    if getattr(args, "verify_chain", False):
        chain_result = verify_chain(store, full_id)
        if not chain_result.ok:
            chain_result.format()
            return 1

    events = store.load_events(full_id)
    require_object_event_data(events, event_types=AUDIT_DATA_EVENT_TYPES)
    if chain_result is not None:
        chain_result.format()

    if policy_arg is None:
        policy = Policy.load(DEFAULT_POLICY_PATH)
    report = _audit_events(full_id, events, policy)
    format_audit(report)

    # Exit 1 if there are violations so CI can catch them
    return 1 if report.denied else 0
