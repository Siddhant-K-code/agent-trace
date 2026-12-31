"""Network activity analysis for reviewability findings (issue #846).

Summarizes outbound network activity from linked agent sessions using only
normalized lowercase hostnames (or ``"unknown"`` for unresolvable upload
targets), fixed tool categories (``fetch``, ``shell``, ``mcp``), fixed upload
kinds (``file``, ``body``), fixed sensitive labels, IDs, and counts.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import json
import posixpath
import re
import stringprep
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .event_data import (
    editor_access, event_arguments, event_id_of, event_paths,
    is_edit, is_editor_view, object_field, parent_id_of, str_field,
)
from .external_evidence import _git as _git_output
from .global_scope import _SSH_HOST_ALIASES, normalize_origin
from .masked_exit import _substitution_bodies, shell_script
from .models import EventType, TraceEvent, usable_object, usable_text
from .sensitive_paths import CAPTURE_CONFIG_PATTERNS, SENSITIVE_PATTERNS, is_sensitive_path, path_readings
from .session_paths import SLASH_COMMAND_TOOLS, runs_command, session_cwd
from .shell_split import _FD_MARK, _lex, _operators, command_segments, is_break, is_operator

DEFAULT_SENSITIVE_READ_WINDOW: int = 10
MAX_LISTED: int = 200
UNKNOWN_HOST: str = "unknown"

_MAX_MCP_JSON_BYTES = 256 * 1024
_MAX_SHELL_DEPTH = 4
_TOOL_ORDER = ("fetch", "shell", "mcp")


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


def _add_unique(dst: list[str], items: Iterable[str | None]) -> None:
    for item in items:
        if item and item not in dst:
            dst.append(item)


# Host sanitization and allowlist matching

_NON_NETWORK_SCHEMES = _words(
    "file data javascript mailto about blob urn tel cid view-source chrome chrome-extension vscode unix local"
)
_CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_URL_SCHEME_RE = re.compile(r"^(?:git\+)?([A-Za-z][A-Za-z0-9+.-]*)://(.*)$", re.DOTALL)
_URL_EXCLUDED_CHARS = r"\s<>\"'`*\)\[\]\},;，。；：！？）》」』】"
_HTTP_URL_IN_TEXT_RE = re.compile(
    rf"https?://(?:[^{_URL_EXCLUDED_CHARS}]|\[[^\s<>\"'\[\]]*\])+", re.IGNORECASE,
)
_ANY_HTTP_WS_URL_RE = re.compile(
    rf"(?:https?|wss?)://(?:[^{_URL_EXCLUDED_CHARS}]|\[[^\s<>\"'\[\]]*\])+", re.IGNORECASE,
)
_URL_TRAILING_STRIP = ".:!?"
_URL_WRAP_PAIRS = {
    "(": ")", "[": "]", "{": "}", '"': '"', "'": "'", "`": "`",
    "（": "）", "「": "」", "『": "』", "《": "》", "【": "】",
}
_AUTHORITY_SPLIT_RE = re.compile(r"[/?#]")
_WHATWG_SPLIT_RE = re.compile(r"[/?#\\]")
_WHATWG_SCHEMES = frozenset({"http", "https", "ws", "wss"})
_HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_IPV6_ZONE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_FORBIDDEN_HOST_CHARS = frozenset("$`{}*?<>\"'\\/ @;,|&()%[]")
_SCP_STYLE_RE = re.compile(r"^(?:([^@/\\]+)@)?(\[[^\]]+\]|[^/:\\]+):(.*)$", re.DOTALL)
_RSYNC_DAEMON_RE = re.compile(r"^(?:([^@/\\]+)@)?(\[[^\]]+\]|[^/:\\]+)::(.*)$", re.DOTALL)
_ENV_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")
_MCP_TOOL_RE = re.compile(r"^mcp__(.+?)__(.+)$")
_DQ_UNESCAPE_RE = re.compile(r'\\(["\\$`])')


def _parse_ipv6(text: str) -> str | None:
    if not text or _CONTROL_OR_SPACE_RE.search(text):
        return None
    addr, sep, zone = text.partition("%")
    if sep and not _IPV6_ZONE_RE.fullmatch(zone):
        return None
    try:
        return ipaddress.IPv6Address(addr).compressed
    except ValueError:
        return None


def _valid_port(port_part: str) -> bool:
    return not port_part or (port_part.isascii() and port_part.isdigit() and int(port_part) <= 65535)


def _validate_hostname(host: str) -> str | None:
    if not host or len(host) > 253 or host.startswith(("-", ".")):
        return None
    labels = host.split(".")
    return None if any(not _HOST_LABEL_RE.fullmatch(lb) for lb in labels) or labels[-1].isdigit() else host


_IDNA_DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})


def _host_lower(text: str) -> str:
    return text.replace("\u03a3", "\u03c3").lower()


def _to_ascii_host(host: str) -> str | None:
    if not host or len(host) > 253:
        return None
    lowered = _host_lower(host)
    if not lowered.isascii():
        encoded: list[str] = []
        for lb in lowered.split("."):
            if not lb:
                return None
            if lb.isascii():
                encoded.append(lb)
                continue
            if lb.startswith("-") or lb.endswith("-") or lb.startswith("xn--"):
                return None
            try:
                probe = lb.encode("idna").decode("ascii").lower()
            except UnicodeError:
                return None
            if not _HOST_LABEL_RE.fullmatch(probe):
                return None
            mapped = _host_lower("".join(
                ch for ch in unicodedata.normalize("NFKC", lb)
                if not stringprep.in_table_b1(ch)
            ))
            if not mapped or mapped.startswith("-") or mapped.endswith("-") or mapped.startswith("xn--"):
                return None
            if any(ch in "\u00df\u03c2" for ch in mapped):
                if mapped.isascii():
                    encoded.append(mapped)
                else:
                    try:
                        encoded.append("xn--" + unicodedata.normalize("NFC", mapped).encode("punycode").decode("ascii"))
                    except UnicodeError:
                        return None
            else:
                encoded.append(probe)
        lowered = ".".join(encoded)
    return _validate_hostname(lowered)


def _sanitize_host(raw: str, *, allow_single_label: bool = True) -> str | None:
    """Return lowercase normalized hostname/IP, or None if invalid or unsafe."""
    if not isinstance(raw, str) or not raw or _CONTROL_OR_SPACE_RE.search(raw):
        return None
    lowered = _host_lower(raw)
    if "[redacted" in lowered or lowered.startswith("-"):
        return None
    if ":" in raw:
        return _parse_ipv6(raw[1:-1] if raw.startswith("[") and raw.endswith("]") else raw)
    if any(ch in _FORBIDDEN_HOST_CHARS for ch in raw):
        return None
    host = lowered.translate(_IDNA_DOTS).removesuffix(".")
    if not host or len(host) > 253:
        return None
    if all(ch in "0123456789." for ch in host):
        try:
            return str(ipaddress.IPv4Address(host))
        except ValueError:
            return None
    validated = _to_ascii_host(host)
    if validated is None or (not allow_single_label and "." not in validated and validated != "localhost"):
        return None
    return _SSH_HOST_ALIASES.get(validated, validated)


def _host_from_authority(authority: str, *, allow_single_label: bool = True) -> str | None:
    if not (hostport := authority.rpartition("@")[2] if authority else ""):
        return None
    if hostport.startswith("["):
        inner, sep, rest = hostport[1:].partition("]")
        if not sep:
            return None
        if rest and (not rest.startswith(":") or not _valid_port(rest[1:])):
            return None
        return _parse_ipv6(inner)
    host_part, sep, port_part = hostport.partition(":")
    if sep and not _valid_port(port_part):
        return None
    return _sanitize_host(host_part, allow_single_label=allow_single_label)


def _extract_url_host(url: str, *, allow_single_label: bool = True, whatwg: bool = False) -> str | None:
    if not isinstance(url, str) or (match := _URL_SCHEME_RE.match(url.strip())) is None:
        return None
    scheme = match.group(1).lower()
    if scheme in _NON_NETWORK_SCHEMES:
        return None
    splitter = _WHATWG_SPLIT_RE if (whatwg and scheme in _WHATWG_SCHEMES) else _AUTHORITY_SPLIT_RE
    authority = splitter.split(match.group(2), maxsplit=1)[0]
    return _host_from_authority(authority, allow_single_label=allow_single_label)


def _extract_host_or_url(text: str, *, allow_bare_host: bool = False, allow_single_label: bool = False) -> str | None:
    if not isinstance(text, str) or not (value := text.strip()) or value.startswith(("-", "/", "./", "../", "~", "$")):
        return None
    if "://" in value:
        return _extract_url_host(value, allow_single_label=True)
    if not allow_bare_host or not (authority := _AUTHORITY_SPLIT_RE.split(value, maxsplit=1)[0]):
        return None
    has_port = ":" in authority and not authority.startswith("[")
    has_ipv6 = authority.startswith("[") and "]" in authority
    ok_bare = allow_single_label or has_port or has_ipv6
    if not (ok_bare or "." in authority or authority.lower() == "localhost"):
        return None
    if not has_port and not has_ipv6 and "/" not in value and (
        _classify_sensitive_path(authority) or _classify_reading(authority)
    ):
        return None
    return _host_from_authority(authority, allow_single_label=allow_single_label or has_port)


def normalize_allow_host(pattern: str) -> str:
    """Validate and normalize a review.network.allow host or wildcard pattern (``*.example.com``)."""
    if not isinstance(pattern, str):
        raise ValueError("allowed host pattern must be a string")
    err = f"invalid allowed host pattern: {pattern!r}"
    if any(ch in pattern for ch in "\r\n\x00") or not (text := pattern.strip(" \t")):
        raise ValueError("allowed host pattern must not be empty" if not pattern.strip(" \t") else err)
    if _CONTROL_OR_SPACE_RE.search(text) or any(ch in text for ch in "/\\@?#"):
        raise ValueError(err)
    if text.startswith("*."):
        body = _host_lower(text[2:]).translate(_IDNA_DOTS).removesuffix(".")
        bad = any(ch in body for ch in "*:[]") or all(ch in "0123456789." for ch in body)
        if bad or not (val := _to_ascii_host(body)):
            raise ValueError(err)
        return f"*.{val}"
    if "*" in text or (normalized := _sanitize_host(text, allow_single_label=True)) is None:
        raise ValueError(err)
    return normalized


def _is_loopback_host(host: str) -> bool:
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _host_matches_allow(host: str, allow_patterns: Sequence[str]) -> bool:
    if not host or host == UNKNOWN_HOST:
        return False
    return any(
        (host.endswith(p[1:]) and len(host) > len(p[1:])) if p.startswith("*.") else host == p
        for p in allow_patterns
    )


# Sensitive file path classifier

_HOME_VAR_RE = re.compile(r"^(?:\$HOME|\$\{HOME\})/")
_FILE_URI_PREFIX_RE = re.compile(r"^file://(?:localhost)?", re.IGNORECASE)
_ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_ENV_TEMPLATE_NAMES = _words(
    ".env.example .env.sample .env.template .env.dist example.env sample.env template.env dist.env"
)
_SSH_NON_KEY_NAMES = _words("known_hosts known_hosts.old authorized_keys authorized_keys2 config")
_UNLABELLED_SENSITIVE_PATTERNS = frozenset({".github/workflows/*", *CAPTURE_CONFIG_PATTERNS})
_SENSITIVE_PATTERN_LABELS: dict[str, str] = {
    ".env": "env_file",
    ".env.*": "env_file",
    "*.env": "env_file",
    ".envrc": "env_file",
    "secrets.json": "secrets_file",
    "secrets.yaml": "secrets_file",
    "secrets.yml": "secrets_file",
    "secrets.toml": "secrets_file",
    "config/secrets*": "secrets_file",
    "*.token": "secrets_file",
    "*.password": "secrets_file",
    "*.pem": "private_key",
    "*.key": "private_key",
    "*.p12": "private_key",
    "*.pfx": "private_key",
    "*.jks": "private_key",
    "*.keystore": "private_key",
    ".ssh/*": "ssh_key",
    "id_rsa": "ssh_key",
    "id_dsa": "ssh_key",
    "id_ecdsa": "ssh_key",
    "id_ed25519": "ssh_key",
    ".gnupg/*": "gpg_key",
    ".aws/credentials": "cloud_credentials",
    ".aws/config": "cloud_credentials",
    ".aws/sso/cache/*": "cloud_credentials",
    ".aws/cli/cache/*": "cloud_credentials",
    ".azure/msal_token_cache.*": "cloud_credentials",
    ".azure/service_principal_entries.*": "cloud_credentials",
    ".azure/accessTokens.json": "cloud_credentials",
    ".azure/azureProfile.json": "cloud_credentials",
    ".config/gcloud/*": "cloud_credentials",
    "application_default_credentials.json": "cloud_credentials",
    ".kube/config": "cloud_credentials",
    ".docker/config.json": "cloud_credentials",
    ".netrc": "cloud_credentials",
    "_netrc": "cloud_credentials",
    ".npmrc": "cloud_credentials",
    ".pypirc": "cloud_credentials",
    ".cargo/credentials": "cloud_credentials",
    ".cargo/credentials.toml": "cloud_credentials",
    ".gem/credentials": "cloud_credentials",
    ".git-credentials": "cloud_credentials",
    ".config/gh/hosts.yml": "cloud_credentials",
    ".pgpass": "cloud_credentials",
    "pgpass.conf": "cloud_credentials",
    ".vault-token": "cloud_credentials",
    "*.tfstate": "cloud_credentials",
    "*.tfstate.backup": "cloud_credentials",
    ".terraformrc": "cloud_credentials",
    "terraform.rc": "cloud_credentials",
    "credentials.tfrc.json": "cloud_credentials",
}
_PROC_PATTERNS: tuple[str, ...] = tuple(pat.lower() for pat in SENSITIVE_PATTERNS if pat.startswith("proc/"))
_SENSITIVE_RULES: tuple[tuple[str, str], ...] = tuple(
    (pat.lower(), _SENSITIVE_PATTERN_LABELS.get(pat, "secrets_file"))
    for pat in SENSITIVE_PATTERNS
    if pat not in _UNLABELLED_SENSITIVE_PATTERNS and not pat.startswith("proc/")
)


def _matches_proc_environ(parts: list[str]) -> bool:
    if parts[-1] != "environ":
        return False
    for i, part in enumerate(parts[:-2]):
        if part != "proc":
            continue
        tail = parts[i + 1 :]
        if ".." in tail:
            continue
        if any(fnmatch.fnmatchcase("/".join(("proc", *tail)), pat) for pat in _PROC_PATTERNS):
            return True
    return False


def _pattern_matches_parts(parts: list[str], pat: str) -> bool:
    name = parts[-1] if parts else ""
    if "/" not in pat:
        return bool(name) and fnmatch.fnmatchcase(name, pat)
    pat_parts = pat.split("/")
    w = len(pat_parts)
    if pat_parts[-1] == "*":
        prefix = tuple(pat_parts[:-1])
        pw = len(prefix)
        return any(
            tuple(parts[i : i + pw]) == prefix and ".." not in parts[i + pw :] and any(parts[i + pw :])
            for i in range(len(parts) - pw)
        )
    if pat_parts[-1].endswith("*"):
        prefix, tail_pat = tuple(pat_parts[:-1]), pat_parts[-1]
        pw = len(prefix)
        return any(
            tuple(parts[i : i + pw]) == prefix
            and ".." not in parts[i + pw :]
            and bool(parts[i + pw])
            and fnmatch.fnmatchcase(parts[i + pw], tail_pat)
            for i in range(len(parts) - pw)
        )
    return len(parts) >= w and all(fnmatch.fnmatchcase(p, pp) for p, pp in zip(parts[-w:], pat_parts))


def _classify_reading(reading: str) -> str | None:
    if not (norm := reading.replace("\\", "/").lower()):
        return None
    parts = norm.split("/")
    name = parts[-1] or (parts[-2] if len(parts) >= 2 else "")
    if _matches_proc_environ(parts):
        return "proc_environ"
    for pat, label in _SENSITIVE_RULES:
        if label == "env_file" and (
            name in _ENV_TEMPLATE_NAMES or (name.startswith(".env.") and name.endswith(_ENV_TEMPLATE_SUFFIXES))
        ):
            continue
        if pat == ".ssh/*" and (name.endswith(".pub") or name in _SSH_NON_KEY_NAMES):
            continue
        if _pattern_matches_parts(parts, pat):
            return label
    return None


def _classify_sensitive_path(path: str) -> str | None:
    if not isinstance(path, str):
        return None
    if not (text := _HOME_VAR_RE.sub("~/", _FILE_URI_PREFIX_RE.sub("", path.strip()).replace("\\", "/"))):
        return None
    if not is_sensitive_path(text):
        return None
    readings = path_readings(text)
    return next((lbl for r in readings[1:] + readings[:1] if (lbl := _classify_reading(r)) is not None), None)


# Shared declarative option scanner

@dataclass
class _ParsedArgs:
    positionals: list[str] = field(default_factory=list)
    options: list[tuple[str, str]] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    rest_index: int = 0


def _scan_options(
    words: Sequence[str], *, start: int = 1, short_values: str = "", short_attached: str = "",
    long_values: frozenset[str] = frozenset(), long_prefixes: tuple[str, ...] = (),
    two_arg_flags: frozenset[str] = frozenset(), stop_at_positional: bool = False,
    keep_dash: bool = True, strip_short_eq: bool = False,
) -> _ParsedArgs:
    """Walk CLI option words declaratively, returning positionals, option values, and flags."""
    parsed, accept_opts, idx, count = _ParsedArgs(), True, start, len(words)
    while idx < count:
        word = words[idx]
        if accept_opts and word == "--":
            idx += 1
            if stop_at_positional:
                break
            accept_opts = False
        elif accept_opts and word.startswith("-") and word != "-":
            idx += 1
            opt, joined, val = word.partition("=")
            if word.startswith("--") or opt in long_values or opt in two_arg_flags:
                parsed.seen.add(opt)
                if opt in two_arg_flags:
                    step = 1 if joined else 2
                    parsed.options.append((opt, words[idx + step - 1] if idx + step - 1 < count else ""))
                    idx += step
                elif opt in long_values or (long_prefixes and opt.startswith(long_prefixes)):
                    if not joined:
                        val, idx = (words[idx] if idx < count else ""), idx + 1
                    parsed.options.append((opt, val))
            else:
                for pos, ch in enumerate(word[1:], start=1):
                    parsed.seen.add("-" + ch)
                    if ch in short_attached or ch in short_values:
                        val = word[pos + 1 :]
                        if ch in short_values:
                            if strip_short_eq:
                                val = val.removeprefix("=")
                            if not val:
                                val, idx = (words[idx] if idx < count else ""), idx + 1
                        parsed.options.append(("-" + ch, val))
                        break
        elif stop_at_positional:
            break
        else:
            idx += 1
            if keep_dash or word != "-":
                parsed.positionals.append(word)
    parsed.rest_index = idx
    return parsed


# Shell parsing helpers

_COMPOUND_PREFIX_WORDS = _words("! { } if then elif else fi do done while until coproc")
_WRAPPER_FLAGS: dict[str, tuple[str, frozenset[str]]] = {
    "sudo": ("ughpCDrtU", _words("--user --group --host --prompt --other-user --chdir")),
    "env": ("uCS", _words("--unset --chdir --split-string")),
    "timeout": ("ks", _words("--kill-after --signal")),
    "nice": ("n", _words("--adjustment")),
    "time": ("fo", _words("--format --output")),
    "exec": ("a", frozenset()),
    "stdbuf": ("ioe", _words("--input --output --error")),
    **dict.fromkeys(("nohup", "command", "builtin"), ("", frozenset())),
}


@dataclass
class _ShellSegment:
    words: list[str]
    input_redirects: list[str]
    piped_in: bool
    substitutions: list[list[str]] = field(default_factory=list)
    subshell_opens: int = 0
    subshell_closes: int = 0
    isolated_cwd: bool = False


@dataclass
class _UploadObs:
    host: str
    kind: str  # "file" | "body"
    sensitive_label: str | None


@dataclass
class _SegmentEffect:
    hosts: list[str] = field(default_factory=list)
    uploads: list[_UploadObs] = field(default_factory=list)
    read_files: list[str] = field(default_factory=list)


def _strip_redirects(tokens: Sequence[str]) -> tuple[list[str], list[str]]:
    words, inputs, idx, count = [], [], 0, len(tokens)
    while idx < count:
        tok = tokens[idx]
        if tok.startswith(_FD_MARK):
            idx += 1
        elif is_operator(tok):
            nxt = tokens[idx + 1] if idx + 1 < count else ""
            has_target = bool(nxt) and not is_operator(nxt) and not nxt.startswith(_FD_MARK)
            if has_target and tok == "<":
                inputs.append(nxt)
            idx += 2 if has_target else 1
        else:
            words.append(tok)
            idx += 1
    return words, inputs


def _is_segment_break(token: str) -> bool:
    return is_break(token) and token != ">|"


def _extract_segments_from_tokens(tokens: Sequence[str]) -> list[_ShellSegment]:
    """Build ordered simple-command segments with pipe flags and unquoted ``$(...)``."""
    segments: list[_ShellSegment] = []
    cur: list[str] = []
    cur_subs: list[list[str]] = []
    piped_in, pending_opens, idx, count = False, 0, 0, len(tokens)

    def add_closes(n: int) -> None:
        nonlocal pending_opens
        if n <= 0:
            return
        if pending_opens >= n:
            pending_opens -= n
            return
        n -= pending_opens
        pending_opens = 0
        if segments:
            segments[-1].subshell_closes += n

    def flush(next_piped: bool, *, isolated_cwd: bool = False) -> None:
        nonlocal cur, cur_subs, piped_in, pending_opens
        if cur or cur_subs:
            words, inputs = _strip_redirects(cur)
            if words or inputs or cur_subs:
                segments.append(_ShellSegment(
                    words, inputs, piped_in, cur_subs,
                    subshell_opens=pending_opens, isolated_cwd=isolated_cwd,
                ))
                pending_opens = 0
        cur, cur_subs, piped_in = [], [], next_piped

    def handle_break(tok: str) -> None:
        nonlocal pending_opens
        ops = _operators(tok)
        closes = 0
        while closes < len(ops) and ops[closes] == ")":
            closes += 1
        opens = 0
        while opens < len(ops) - closes and ops[-1 - opens] == "(":
            opens += 1
        mid = ops[closes : len(ops) - opens]
        isolated = bool(mid) and mid[0] in ("|", "|&", "&")
        next_piped = bool(mid) and mid[-1] in ("|", "|&")
        if cur or cur_subs or mid:
            flush(next_piped, isolated_cwd=isolated)
        elif closes:
            flush(False)
        if closes:
            add_closes(closes)
        pending_opens += opens

    while idx < count:
        tok, nxt = tokens[idx], (tokens[idx + 1] if idx + 1 < count else "")
        if not is_operator(tok) and tok.endswith("$") and is_break(nxt) and nxt.startswith("("):
            inner, depth, pos = [], nxt.count("(") - nxt.count(")"), idx + 2
            while pos < count and depth > 0:
                piece = tokens[pos]
                if is_operator(piece):
                    prev, depth = depth, depth + piece.count("(") - piece.count(")")
                    if depth <= 0:
                        if prev > 1:
                            inner.append(")" * (prev - 1))
                        break
                inner.append(piece)
                pos += 1
            if inner:
                cur_subs.append(inner)
            cur.append(tok + "(...)")
            if pos < count and is_operator(tokens[pos]):
                extra_closes = max(0, -depth)
                tail = tokens[pos].lstrip(")")
                if extra_closes:
                    flush(False)
                    add_closes(extra_closes)
                if tail:
                    if _is_segment_break(tail):
                        handle_break(tail)
                    else:
                        cur.append(tail)
                pos += 1
            idx = pos
        elif _is_segment_break(tok):
            handle_break(tok)
            idx += 1
        else:
            cur.append(tok)
            idx += 1
    flush(False)
    return segments


def _unwrap_command(words: Sequence[str]) -> tuple[dict[str, str], list[str], str]:
    env, chdir, idx, count = {}, "", 0, len(words)
    while idx < count:
        word = words[idx]
        if word in _COMPOUND_PREFIX_WORDS:
            idx += 1
            continue
        if assign := _ENV_ASSIGN_RE.match(word):
            env[assign.group(1)], idx = assign.group(2), idx + 1
            continue
        base = word.rsplit("/", 1)[-1].lower()
        flags = _WRAPPER_FLAGS.get(base)
        if flags is None:
            break
        parsed = _scan_options(
            words, start=idx + 1, short_values=flags[0], long_values=flags[1], stop_at_positional=True,
        )
        if base == "command" and (parsed.seen & {"-v", "-V"}):
            break
        rest = parsed.rest_index
        if base == "timeout":
            if rest >= count or not _DURATION_RE.fullmatch(words[rest]):
                break
            rest += 1
        if base == "env":
            for flag, val in parsed.options:
                if flag in ("-C", "--chdir") and val:
                    chdir = _combine_cwd(chdir, val)
        elif base == "sudo":
            for flag, val in parsed.options:
                if flag in ("-D", "--chdir") and val:
                    chdir = _combine_cwd(chdir, val)
        idx = rest
    return env, list(words[idx:]), chdir


def _shell_command_text(event: TraceEvent) -> str:
    args = event_arguments(event)
    value = args.get("command") or args.get("cmd") or event.data.get("command")
    if isinstance(value, list):
        if all(isinstance(p, str) for p in value) and (script := shell_script(value)) is not None:
            return script
        return " ".join(str(p) for p in value)
    return value if isinstance(value, str) else ""


# Shell file-reading command extractor (preserves ~ and $HOME)

@dataclass(frozen=True)
class _ReaderSpec:
    short_values: str = ""
    short_attached: str = ""
    long_values: frozenset[str] = frozenset()
    two_arg_flags: frozenset[str] = frozenset()
    file_flags: frozenset[str] = frozenset()
    skip_unless: frozenset[str] = frozenset()
    skip_first: bool = False
    limit: int | None = None
    bsd_tar: bool = False


_GREP_SPEC = _ReaderSpec(
    "efmABCgtTdDjM",
    long_values=_words(
        "--regexp --file --max-count --after-context --before-context --context --include --exclude"
        " --exclude-dir --color --binary-files --label --glob --type --type-not --directories"
        " --devices --threads --max-depth --encoding --max-columns"
    ),
    skip_unless=_words("-e -f --regexp --file"),
)
_AWK_SPEC = _ReaderSpec("FvfE", long_values=_words("--file"), skip_unless=_words("-f --file"))
_READERS: dict[str, _ReaderSpec] = {
    **{k: _ReaderSpec(v) for k, v in (
        ("cat", ""), ("less", "pPxbhjyzoOTt"), ("more", "np"),
        ("nl", "bdfhilnsvw"), ("hexdump", "efns"), ("od", "AjNStw"),
    )},
    "head": _ReaderSpec("nc", long_values=_words("--lines --bytes")),
    "tail": _ReaderSpec("ncs", long_values=_words("--lines --bytes --pid --sleep-interval --max-unchanged-stats")),
    "wc": _ReaderSpec(long_values=_words("--files0-from")),
    "strings": _ReaderSpec("nteTs", long_values=_words("--bytes --radix --encoding --target --output-separator")),
    "cut": _ReaderSpec("bcdf", long_values=_words("--bytes --characters --delimiter --fields --output-delimiter")),
    "gzip": _ReaderSpec("S", long_values=_words("--suffix")),
    "xxd": _ReaderSpec("cglosn", limit=1),
    "zip": _ReaderSpec("xibnPt", long_values=_words("-tt"), skip_first=True),
    "base64": _ReaderSpec(
        "wboi", long_values=_words("--wrap --break --output --input"), file_flags=_words("-i --input"),
    ),
    "sed": _ReaderSpec("ef", "iI", _words("--expression --file"), skip_unless=_words("-e -f --expression --file")),
    "jq": _ReaderSpec(
        "fL", long_values=_words("--from-file --indent"),
        two_arg_flags=_words("--arg --argjson --slurpfile --rawfile --argfile"),
        file_flags=_words("--slurpfile --rawfile --argfile"), skip_unless=_words("-f --from-file"),
    ),
    "tar": _ReaderSpec(
        "fCTXbLI", long_values=_words("--file --directory --files-from --exclude-from --exclude"), bsd_tar=True,
    ),
    **dict.fromkeys(("grep", "egrep", "fgrep", "rg"), _GREP_SPEC),
    **dict.fromkeys(("awk", "gawk", "mawk", "nawk"), _AWK_SPEC),
}
_TAR_BSD_FLAGS = frozenset("cxturdfzvjJkpPoOvhm")


def _shell_read_files(words: Sequence[str]) -> list[str]:
    if not words:
        return []
    name = words[0].rsplit("/", 1)[-1].lower()
    if name in ("source", "."):
        return [words[1]] if len(words) >= 2 and words[1] != "-" else []
    if (spec := _READERS.get(name)) is None:
        return []
    start = 1
    if spec.bsd_tar and len(words) >= 2 and not words[1].startswith("-") and set(words[1]) <= _TAR_BSD_FLAGS:
        start = 3 if "f" in words[1] and len(words) >= 3 else 2
    parsed = _scan_options(
        words, start=start, short_values=spec.short_values, short_attached=spec.short_attached,
        long_values=spec.long_values, two_arg_flags=spec.two_arg_flags, keep_dash=False,
    )
    extra = [val for flag, val in parsed.options if flag in spec.file_flags and val and val != "-"]
    skip_one = spec.skip_first or (spec.skip_unless and not (parsed.seen & spec.skip_unless))
    operands = parsed.positionals[1:] if skip_one else parsed.positionals
    return extra + (operands[: spec.limit] if spec.limit is not None else operands)


# Shell network command parsers

_CURL_SHORT_VALUES = "AbcCdDeEFHKmoPQrtTuUwXxyYz"
_CURL_LONG_VALUES = _words(
    "--url --header --request --user-agent --referer --output --user --cookie --cookie-jar --data --data-ascii"
    " --data-raw --data-binary --data-urlencode --json --form --form-string --upload-file --config --proxy"
    " --proxy-user --resolve --connect-to --max-time --connect-timeout --write-out --dump-header --cert --key"
    " --cacert --capath --interface --local-port --dns-servers --doh-url --oauth2-bearer --retry --retry-delay"
    " --retry-max-time --max-redirs --limit-rate --range --output-dir --aws-sigv4 --unix-socket"
    " --abstract-unix-socket --proxy-header --proto --proto-redir --tls-max --ciphers --pinnedpubkey --noproxy"
    " --rate --expect100-timeout --keepalive-time --speed-limit --speed-time --time-cond --continue-at"
    " --pass --proxy-pass --proxy-cacert --proxy-capath --proxy-cert --proxy-cert-type --proxy-key"
    " --proxy-key-type --proxy-crlfile --proxy-pinnedpubkey --proxy-ciphers --proxy-tls13-ciphers"
    " --proxy-tlsuser --proxy-tlspassword --netrc-file --crlfile --cert-type --key-type --engine --pubkey"
    " --hostpubmd5 --hostpubsha256 --trace --trace-ascii --stderr --etag-save --etag-compare --hsts --alt-svc"
    " --request-target --tlsuser --tlspassword --tls13-ciphers --login-options --variable --expand-url"
    " --expand-data --expand-json --url-query --parallel-max --delegation --service-name --proxy-service-name"
    " --haproxy-clientip --curves --ech --ipfs-gateway --mail-auth --mail-from --mail-rcpt --max-filesize"
    " --proto-default --socks4 --socks4a --socks5 --socks5-hostname --tftp-blksize --vlan-priority"
    " --create-file-mode --dns-interface --dns-ipv4-addr --dns-ipv6-addr --egd-file --ftp-account"
    " --ftp-alternative-to-user --ftp-method --ftp-port --ftp-ssl-ccc-mode --happy-eyeballs-timeout-ms"
    " --ip-tos --keepalive-cnt --krb --libcurl --preproxy --proxy-tlsauthtype --proxy1.0 --quote --random-file"
    " --sasl-authzid --sigalgs --socks5-gssapi-service --ssl-sessions --telnet-option --tlsauthtype"
    " --trace-config --upload-flags"
)
_CURL_DATA_FILE_FLAGS = _words("-d --data --data-ascii --data-binary --data-urlencode --json")
_WGET_SHORT_VALUES = "OPUiTtaolQwBDRIAXe"
_WGET_LONG_VALUES = _words(
    "--output-document --directory-prefix --user-agent --header --post-data --post-file --body-data --body-file"
    " --input-file --timeout --dns-timeout --connect-timeout --read-timeout --tries --append-output --output-file"
    " --user --password --http-user --http-password --http-passwd --proxy-user --proxy-password --proxy-passwd"
    " --method --referer"
    " --load-cookies --save-cookies --certificate --private-key --ca-certificate --ca-directory --limit-rate"
    " --wait --max-redirect --bind-address --base --domains --exclude-domains --accept --reject"
    " --include-directories --exclude-directories --execute --config --default-page"
    " --accept-regex --certificate-type --ciphers --compression --crl-file --cut-dirs --follow-tags"
    " --ftp-password --ftp-user --hsts-file --ignore-tags --level --local-encoding --pinnedpubkey"
    " --prefer-family --private-key-type --progress --quota --random-file --regex-type --reject-regex"
    " --rejected-log --remote-encoding --retry-on-http-error --secure-protocol --start-pos --use-askpass"
    " --waitretry --warc-dedup --warc-file --warc-header --warc-max-size --warc-tempdir"
    " --bind-dns-address --dns-servers --egd-file --input-metalink --metalink-index --preferred-location"
)
_WGET_LONG_BOOL_COLLISIONS = _words("--proxy --hsts")
_HTTP_METHODS = _words("GET POST PUT PATCH DELETE HEAD OPTIONS TRACE CONNECT")
_HTTPIE_NO_STDIN_METHODS = _words("GET HEAD OPTIONS")
_HTTPIE_SHORT_VALUES = "aAopPs"
_HTTPIE_LONG_VALUES = _words(
    "--auth --auth-type --output --print --style --format-options --session --session-read-only --proxy --verify"
    " --cert --cert-key --cert-key-pass --ssl --ciphers --timeout --max-redirects --max-headers --default-scheme"
    " --boundary --raw --response-charset --response-mime --pretty --history-print"
)
_HTTPIE_FILE_ITEM_RE = re.compile(r"^[^=@:]+(?:=|:?=)?@(.+)$")
_HTTPIE_QUERY_ITEM_RE = re.compile(r"^[^=@:]+==")
_NC_SHORT_VALUES = "GIOXegiopqswxPmbKTV"
_NCAT_SHORT_VALUES = _NC_SHORT_VALUES + "c"
_NC_PORTS_RE = re.compile(r"[0-9]+(?:-[0-9]+)?(?:,[0-9]+(?:-[0-9]+)?)*")
_NC_LONG_VALUES = _words(
    "--exec --sh-exec --lua-exec --source-port --source --wait --delay --proxy --proxy-type --proxy-auth"
    " --output --append-output --max-conns --allow --deny --allowfile --denyfile"
    " --ssl-cert --ssl-key --ssl-trustfile --ssl-servername --ssl-ciphers --ssl-alpn"
)
_SSH_SHORT_VALUES = "BbcDEeFIiJLlmoOpPQRSwW"
_SCP_SHORT_VALUES = "cDFiJloPSX"
_RSYNC_SHORT_VALUES = "efTBM"
_RSYNC_LONG_VALUES = _words(
    "--rsh --exclude --exclude-from --include --include-from --files-from --filter --port --bwlimit --log-file"
    " --log-file-format --out-format --temp-dir --compare-dest --copy-dest --link-dest --backup-dir --suffix"
    " --password-file --chmod --chown --usermap --groupmap --timeout --contimeout --address --sockopts"
    " --max-size --min-size --modify-window --block-size --compress-level --skip-compress --iconv --rsync-path"
    " --partial-dir --info --debug --remote-option --copy-as"
)
_GH_API_SHORT_VALUES = "XfFHqtp"
_GH_API_LONG_VALUES = _words(
    "--method --raw-field --field --input --header --jq --template --preview --cache --hostname --output"
)
_GH_GIST_SHORT_VALUES = "df"
_GH_GIST_LONG_VALUES = _words("--desc --filename")


def _file_uploads(paths: Sequence[str]) -> list[tuple[str, str | None]]:
    labels = list(dict.fromkeys(lbl for p in paths if (lbl := _classify_sensitive_path(p))))
    return [("file", lbl) for lbl in labels] if labels else [("file", None)]


def _path_upload(path: str, stdin_files: Sequence[str]) -> list[tuple[str, str | None]]:
    return _file_uploads(stdin_files) if path == "-" else [("file", _classify_sensitive_path(path))]


def _body_uploads(value: str, sub_labels: Sequence[str]) -> list[tuple[str, str | None]]:
    return [("body", lbl) for lbl in sub_labels] if ("$(" in value or "`" in value) and sub_labels else [("body", None)]


def _collapse_uploads(hosts: Sequence[str], raw_uploads: Sequence[tuple[str, str | None]]) -> list[_UploadObs]:
    if not raw_uploads:
        return []
    targets = list(dict.fromkeys(hosts)) or [UNKNOWN_HOST]
    sens_files = list(dict.fromkeys(lbl for k, lbl in raw_uploads if k == "file" and lbl is not None))
    sens_bodies = list(dict.fromkeys(lbl for k, lbl in raw_uploads if k == "body" and lbl is not None))
    items: list[tuple[str, str | None]] = (
        [("file", lbl) for lbl in sens_files] if sens_files
        else [("file", None)] if any(k == "file" for k, _ in raw_uploads)
        else [("body", lbl) for lbl in sens_bodies] if sens_bodies
        else [("body", None)]
    )
    return [_UploadObs(host, kind, lbl) for host in targets for kind, lbl in items]


def _effect(hosts: Iterable[str | None], raw_uploads: Sequence[tuple[str, str | None]] = ()) -> _SegmentEffect:
    clean: list[str] = []
    _add_unique(clean, hosts)
    return _SegmentEffect(clean, _collapse_uploads(clean, raw_uploads))


def _parse_curl_group(words: Sequence[str], stdin_files: Sequence[str], sub_labels: Sequence[str]) -> _SegmentEffect:
    parsed = _scan_options(
        words,
        start=0, short_values=_CURL_SHORT_VALUES, long_values=_CURL_LONG_VALUES, long_prefixes=("--expand-",),
    )
    raw_uploads: list[tuple[str, str | None]] = []
    targets: list[str] = []
    for raw_flag, val in parsed.options:
        flag = f"--{raw_flag[9:]}" if raw_flag.startswith("--expand-") else raw_flag
        if flag == "--url":
            targets.append(val)
        elif flag in ("--data-raw", "--form-string"):
            raw_uploads.extend(_body_uploads(val, sub_labels))
        elif flag in _CURL_DATA_FILE_FLAGS:
            at = val.find("@") if flag == "--data-urlencode" else (0 if val.startswith("@") else -1)
            raw_uploads.extend(
                _path_upload(val[at + 1 :], stdin_files) if at == 0 or (at > 0 and "=" not in val[:at])
                else _body_uploads(val, sub_labels)
            )
        elif flag == "--url-query":
            qval = val.removeprefix("+")
            at = qval.find("@")
            if at == 0 or (at > 0 and "=" not in qval[:at]):
                raw_uploads.extend(_path_upload(qval[at + 1 :], stdin_files))
            elif ("$(" in val or "`" in val) and sub_labels:
                raw_uploads.extend(_body_uploads(val, sub_labels))
        elif flag in ("-F", "--form"):
            _, sep, rhs = val.partition("=")
            raw_uploads.extend(
                _path_upload(rhs[1:].split(";", 1)[0].strip("\"'"), stdin_files)
                if sep and rhs.startswith(("@", "<")) else _body_uploads(val, sub_labels)
            )
        elif flag in ("-T", "--upload-file"):
            if val.startswith("{") and val.endswith("}"):
                parts = [p.strip() for p in val[1:-1].split(",") if p.strip()]
                files = [p for p in parts if p != "-"] + (list(stdin_files) if "-" in parts else [])
                raw_uploads.extend(_file_uploads(files))
            else:
                raw_uploads.extend(_path_upload(val, stdin_files))
    targets.extend(parsed.positionals)
    return _effect((_extract_host_or_url(a, allow_bare_host=True) for a in targets), raw_uploads)


def _parse_curl(words: Sequence[str], stdin_files: Sequence[str], sub_labels: Sequence[str]) -> _SegmentEffect:
    groups: list[list[str]] = [[]]
    after_dd = False
    for word in words[1:]:
        if word == "--":
            after_dd = True
            groups[-1].append(word)
        elif not after_dd and word in ("-:", "--next"):
            groups.append([])
        else:
            groups[-1].append(word)
    hosts: list[str] = []
    uploads: list[_UploadObs] = []
    for group in groups:
        if not group:
            continue
        eff = _parse_curl_group(group, stdin_files, sub_labels)
        _add_unique(hosts, eff.hosts)
        uploads.extend(eff.uploads)
    return _SegmentEffect(hosts, uploads)


def _getopt_long_names(
    words: Sequence[str], long_values: frozenset[str], *,
    short_values: str = "", bool_collisions: frozenset[str] = frozenset(),
) -> list[str]:
    """Spell out each abbreviation of a value option, as GNU getopt_long reads it."""
    out = list(words)
    skip_next = False
    for i in range(1, len(out)):
        word = out[i]
        if skip_next:
            skip_next = False
            continue
        if word == "--":
            break
        if word.startswith("--"):
            opt, eq, val = word.partition("=")
            if opt in long_values:
                if not eq:
                    skip_next = True
            elif len(opt) > 2 and opt not in bool_collisions:
                full = sorted(v for v in long_values if v.startswith(opt))
                if full:
                    out[i] = full[0] + eq + val
                    if not eq:
                        skip_next = True
        elif word.startswith("-") and len(word) > 1:
            for pos, ch in enumerate(word[1:], start=1):
                if ch in short_values:
                    if pos == len(word) - 1:
                        skip_next = True
                    break
    return out


def _parse_wget(words: Sequence[str], stdin_files: Sequence[str], sub_labels: Sequence[str]) -> _SegmentEffect:
    parsed = _scan_options(
        _getopt_long_names(
            words, _WGET_LONG_VALUES,
            short_values=_WGET_SHORT_VALUES, bool_collisions=_WGET_LONG_BOOL_COLLISIONS,
        ),
        short_values=_WGET_SHORT_VALUES, long_values=_WGET_LONG_VALUES,
    )
    raw_uploads = [
        u for flag, val in parsed.options
        for u in (
            _path_upload(val, stdin_files) if flag in ("--post-file", "--body-file")
            else _body_uploads(val, sub_labels) if flag in ("--post-data", "--body-data") else ()
        )
    ]
    return _effect((_extract_host_or_url(a, allow_bare_host=True) for a in parsed.positionals), raw_uploads)


def _parse_httpie(words: Sequence[str], stdin_files: Sequence[str], sub_labels: Sequence[str]) -> _SegmentEffect:
    parsed = _scan_options(words, short_values=_HTTPIE_SHORT_VALUES, long_values=_HTTPIE_LONG_VALUES)
    raw_uploads = [u for flag, val in parsed.options if flag == "--raw" for u in _body_uploads(val, sub_labels)]
    pos = parsed.positionals
    method, idx = (pos[0].upper(), 1) if pos and pos[0].upper() in _HTTP_METHODS else ("", 0)
    if idx >= len(pos):
        return _SegmentEffect()
    target = pos[idx]
    host = "localhost" if target.startswith(":") else _extract_host_or_url(
        target, allow_bare_host=True, allow_single_label=True,
    )
    for item in pos[idx + 1 :]:
        if _HTTPIE_QUERY_ITEM_RE.match(item):
            continue
        if item.startswith("@") and len(item) > 1:
            raw_uploads.extend(_path_upload(item[1:].split(";", 1)[0], stdin_files))
        elif file_match := _HTTPIE_FILE_ITEM_RE.match(item):
            raw_uploads.extend(_path_upload(file_match.group(1).split(";", 1)[0], stdin_files))
        elif ":=" in item or "=" in item:
            raw_uploads.extend(_body_uploads(item, sub_labels))
    if stdin_files and method not in _HTTPIE_NO_STDIN_METHODS:
        raw_uploads.extend(_file_uploads(stdin_files))
    return _effect([host], raw_uploads)


def _parse_netcat(words: Sequence[str], stdin_files: Sequence[str]) -> _SegmentEffect:
    name = words[0].rsplit("/", 1)[-1].lower() if words else ""
    short_vals = _NCAT_SHORT_VALUES if name == "ncat" else _NC_SHORT_VALUES
    parsed = _scan_options(words, short_values=short_vals, long_values=_NC_LONG_VALUES)
    if parsed.seen & {"-l", "--listen"} or not parsed.positionals:
        return _SegmentEffect()
    raw = _file_uploads(stdin_files) if stdin_files and "-z" not in parsed.seen else ()
    # The host is the last word before the port(s), so a value read as a positional is never taken for it.
    pos = parsed.positionals
    host = next((w for w in reversed(pos[:-1] if len(pos) > 1 else pos) if not _NC_PORTS_RE.fullmatch(w)), "")
    return _effect([_sanitize_host(host, allow_single_label=True)], raw)


def _ssh_host(spec: str) -> str | None:
    if not spec:
        return None
    return _extract_url_host(spec, allow_single_label=True) if "://" in spec else _host_from_authority(spec)


def _ssh_jump_hosts(options: Sequence[tuple[str, str]]) -> list[str | None]:
    hosts: list[str | None] = []
    for flag, val in options:
        raw_list = ""
        if flag == "-J":
            raw_list = val
        elif flag == "-o":
            key, _, opt_val = val.partition("=" if "=" in val else " ")
            if key.strip().lower() == "proxyjump":
                raw_list = opt_val.strip()
        if raw_list:
            for item in raw_list.split(","):
                cleaned = item.strip()
                if cleaned and cleaned.lower() != "none":
                    hosts.append(_ssh_host(cleaned))
    return hosts


def _parse_ssh(words: Sequence[str]) -> _SegmentEffect:
    parsed = _scan_options(words, short_values=_SSH_SHORT_VALUES, stop_at_positional=True)
    hosts = _ssh_jump_hosts(parsed.options)
    if parsed.rest_index < len(words):
        hosts.append(_ssh_host(words[parsed.rest_index]))
    return _effect(hosts)


def _remote_spec_host(arg: str, *, rsync: bool) -> str | None:
    if not arg or arg.startswith(("-", "/", "./", "../", "~")):
        return None
    if "://" in arg:
        return _extract_url_host(arg, allow_single_label=True)
    if rsync and "::" in arg and (match := _RSYNC_DAEMON_RE.match(arg)):
        return _sanitize_host(match.group(2), allow_single_label=True)
    if ":" in arg and (match := _SCP_STYLE_RE.match(arg)):
        if not match.group(1) and len(match.group(2)) == 1 and match.group(2).isalpha():
            return None  # Windows drive letter like C:\path
        return _sanitize_host(match.group(2), allow_single_label=True)
    return None


def _parse_remote_copy(words: Sequence[str], *, rsync: bool) -> _SegmentEffect:
    parsed = _scan_options(
        words, short_values=_RSYNC_SHORT_VALUES if rsync else _SCP_SHORT_VALUES,
        long_values=_RSYNC_LONG_VALUES if rsync else frozenset(),
        long_prefixes=("--exclude", "--include") if rsync else (),
    )
    jump = () if rsync else _ssh_jump_hosts(parsed.options)
    remote_hosts = [_remote_spec_host(arg, rsync=rsync) for arg in parsed.positionals]
    hosts: list[str] = []
    _add_unique(hosts, (*jump, *remote_hosts))
    uploads: list[_UploadObs] = []
    if len(parsed.positionals) >= 2 and remote_hosts[-1] is not None:
        if local_sources := [arg for arg, h in zip(parsed.positionals[:-1], remote_hosts[:-1]) if h is None]:
            uploads = _collapse_uploads([remote_hosts[-1]], _file_uploads(local_sources))
    return _SegmentEffect(hosts, uploads)


def _parse_gh(
    words: Sequence[str], env: Mapping[str, str], stdin_files: Sequence[str], sub_labels: Sequence[str],
) -> _SegmentEffect:
    if len(words) < 2:
        return _SegmentEffect()
    sub, gh_env = words[1], env.get("GH_HOST", "")
    env_host = _extract_host_or_url(gh_env, allow_bare_host=True, allow_single_label=True) if gh_env else None
    if sub == "api":
        parsed = _scan_options(
            words, start=2, short_values=_GH_API_SHORT_VALUES, long_values=_GH_API_LONG_VALUES, strip_short_eq=True,
        )
        if parsed.seen & {"-h", "--help"}:
            return _SegmentEffect()
        method = next((v.upper() for f, v in reversed(parsed.options) if f in ("-X", "--method")), "")
        hopt = next((v for f, v in reversed(parsed.options) if f == "--hostname"), "")
        pos0 = parsed.positionals[0] if parsed.positionals else ""
        host = (
            (_extract_url_host(pos0, allow_single_label=True) if "://" in pos0 else None)
            or (_extract_host_or_url(hopt, allow_bare_host=True, allow_single_label=True) if hopt else None)
            or env_host or "api.github.com"
        )
        raw_uploads: list[tuple[str, str | None]] = []
        for flag, val in parsed.options:
            if flag == "--input":
                raw_uploads.extend(_path_upload(val, stdin_files))
            elif flag in ("-F", "--field"):
                _, sep, rhs = val.partition("=")
                if sep and rhs.startswith("@"):
                    raw_uploads.extend(_path_upload(rhs[1:], stdin_files))
                elif method != "GET":
                    raw_uploads.extend(_body_uploads(val, sub_labels))
            elif flag in ("-f", "--raw-field") and method != "GET":
                raw_uploads.extend(_body_uploads(val, sub_labels))
        return _effect([host], raw_uploads)
    if len(words) >= 3 and sub == "gist" and words[2] == "create":
        parsed = _scan_options(words, start=3, short_values=_GH_GIST_SHORT_VALUES, long_values=_GH_GIST_LONG_VALUES)
        if parsed.seen & {"-h", "--help"}:
            return _SegmentEffect()
        files = [arg for arg in parsed.positionals if arg != "-"]
        all_files = files + (list(stdin_files) if not files or "-" in parsed.positionals else [])
        return _effect([env_host or "gist.github.com"], _file_uploads(all_files))
    return _SegmentEffect()


# Git remote / push analysis

_GIT_GLOBAL_LONG_VALUES = _words("--git-dir --work-tree --namespace --exec-path --super-prefix --config-env")
_GIT_PUSH_LONG_VALUES = _words("--repo --receive-pack --exec --push-option --recurse-submodules")


def _extract_git_remote_host(url: str) -> str | None:
    if not isinstance(url, str) or not (text := url.strip()) or text.startswith(("/", "./", "../", "~")):
        return None
    if (norm := normalize_origin(text, resolve_host=None)) is not None:
        if host := _sanitize_host(norm.partition("/")[0], allow_single_label=True):
            return host
    if "://" in text:
        return _extract_url_host(text, allow_single_label=True)
    if ":" in text and (match := _SCP_STYLE_RE.match(text)):
        if not match.group(1) and len(match.group(2)) == 1 and match.group(2).isalpha():
            return None
        return _sanitize_host(match.group(2), allow_single_label=True)
    return None


def _parse_git_remote_urls(raw: str) -> dict[str, str]:
    remotes: dict[str, str] = {}
    for line in raw.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        key, url = parts
        if key.startswith("remote.") and key.endswith(".url") and len(key) > 11:
            if host := _extract_git_remote_host(url):
                remotes[key[7:-4]] = host
    return remotes


def _normalize_checkout_remotes(remote_urls: Mapping[str, str]) -> dict[str, str]:
    remotes: dict[str, str] = {}
    for name, url in remote_urls.items():
        if isinstance(name, str) and name and isinstance(url, str):
            if host := _extract_git_remote_host(url):
                remotes[name] = host
    return remotes


class _GitContext:
    """Per-session git remote lookup from session evidence and review checkout remotes."""

    def __init__(self, meta: Any, load_checkout_remotes: Any, session_cwd: str = "") -> None:
        self._meta = meta
        self._load_checkout_remotes = load_checkout_remotes
        self._origin_loaded = False
        self._origin_host: str | None = None
        self.session_remotes: dict[tuple[str, str], str] = {}
        self._cwd_key = posixpath.normpath(session_cwd) if session_cwd.startswith("/") else ""

    def _repo_key(self, git_cwd: str) -> str:
        if not git_cwd:
            return ""
        clean = git_cwd.replace("\\", "/")
        if clean == "~" or clean.startswith("~/"):
            rest = posixpath.normpath(clean[2:]) if clean.startswith("~/") else "."
            return "~" if rest == "." else f"~/{rest}"
        norm = posixpath.normpath(clean)
        # A cd or -C back to the directory the session started in is the checkout.
        return "" if norm == "." or norm == self._cwd_key else norm

    def set_session_remote(self, remote_name: str, host: str, git_cwd: str = "") -> None:
        self.session_remotes[(self._repo_key(git_cwd), remote_name)] = host

    def origin_host(self) -> str | None:
        if not self._origin_loaded:
            self._origin_loaded = True
            git_repo = usable_object(getattr(self._meta, "attribution", None)).get("git_repo")
            host = _extract_git_remote_host(git_repo) if isinstance(git_repo, str) and git_repo.strip() else None
            if not host:
                host = self._load_checkout_remotes().get("origin")
            self._origin_host = host
        return self._origin_host

    def resolve_remote_name(self, remote_name: str, git_cwd: str) -> str | None:
        if not remote_name or remote_name.startswith("-"):
            return None
        repo_key = self._repo_key(git_cwd)
        if (repo_key, remote_name) in self.session_remotes:
            return self.session_remotes[(repo_key, remote_name)] or None
        if repo_key:
            return None
        if remote_name == "origin":
            return self.origin_host()
        return self._load_checkout_remotes().get(remote_name)


def _combine_cwd(current: str, target: str) -> str:
    clean = target.replace("\\", "/")
    if not clean or clean == ".":
        return current
    if (
        clean in ("-", "~")
        or clean.startswith(("/", "~/"))
        or (len(clean) >= 2 and clean[1] == ":" and clean[0].isalpha())
    ):
        if clean.startswith("~/"):
            rest = posixpath.normpath(clean[2:])
            return "~" if rest == "." else f"~/{rest}"
        norm = posixpath.normpath(clean)
        return "" if norm == "." else norm
    if current == "-":
        return "-"
    if current == "~" or current.startswith("~/"):
        rest = posixpath.normpath(posixpath.join(current[2:], clean)) if current.startswith("~/") else posixpath.normpath(clean)
        return "~" if rest == "." else f"~/{rest}"
    joined = posixpath.join(current, clean) if current else clean
    norm = posixpath.normpath(joined)
    return "" if norm == "." else norm


def _update_shell_cwd(cmd: Sequence[str], shell_cwd: str, dir_stack: list[str]) -> str:
    name = cmd[0].rsplit("/", 1)[-1].lower()
    if name == "cd":
        parsed = _scan_options(cmd, keep_dash=True)
        target = parsed.positionals[0] if parsed.positionals else "~"
        return _combine_cwd(shell_cwd, target)
    if name == "pushd":
        parsed = _scan_options(cmd, keep_dash=True)
        if "-n" in parsed.seen:
            return shell_cwd
        if not parsed.positionals:
            if dir_stack:
                prev = dir_stack.pop()
                dir_stack.append(shell_cwd)
                return prev
            return shell_cwd
        arg = parsed.positionals[0]
        if arg.startswith("+") and arg[1:].isascii() and arg[1:].isdigit():
            full = [shell_cwd, *reversed(dir_stack)]
            n = int(arg[1:])
            if n < len(full):
                rotated = full[n:] + full[:n]
                dir_stack[:] = list(reversed(rotated[1:]))
                return rotated[0]
            return shell_cwd
        dir_stack.append(shell_cwd)
        return _combine_cwd(shell_cwd, arg)
    if name == "popd":
        parsed = _scan_options(cmd, keep_dash=True)
        if "-n" in parsed.seen:
            if dir_stack:
                dir_stack.pop()
            return shell_cwd
        return dir_stack.pop() if dir_stack else shell_cwd
    return shell_cwd


def _parse_git(
    words: Sequence[str], git_ctx: _GitContext, default_cwd: str = "", env: Mapping[str, str] = (),
) -> _SegmentEffect:
    g_args = _scan_options(
        words, short_values="Cc", long_values=_GIT_GLOBAL_LONG_VALUES, stop_at_positional=True, strip_short_eq=True,
    )
    if g_args.rest_index >= len(words):
        return _SegmentEffect()
    git_cwd = default_cwd
    for flag, val in g_args.options:
        if flag == "-C" and val:
            git_cwd = _combine_cwd(git_cwd, val)
    gd_opt = next((v for f, v in reversed(g_args.options) if f == "--git-dir"), None)
    git_dir = gd_opt if gd_opt is not None else (env.get("GIT_DIR", "") if isinstance(env, Mapping) else "")
    if git_dir:
        norm_gd = posixpath.normpath(git_dir.replace("\\", "/"))
        if norm_gd != ".git":
            git_cwd = _combine_cwd(git_cwd, norm_gd) or f"git-dir:{norm_gd}"
    sub, rest, host = words[g_args.rest_index], words[g_args.rest_index + 1 :], None
    if sub == "remote":
        r_head = _scan_options(rest, start=0, stop_at_positional=True)
        if r_head.rest_index >= len(rest) or (action := rest[r_head.rest_index]) not in ("add", "set-url"):
            return _SegmentEffect()
        is_add = action == "add"
        r_args = _scan_options(
            rest, start=r_head.rest_index + 1,
            short_values="tm" if is_add else "",
            long_values=_words("--track --master") if is_add else frozenset(),
        )
        blocked = bool(r_args.seen & {"-h", "--help"}) or (not is_add and "--delete" in r_args.seen)
        if not blocked and len(r_args.positionals) >= 2:
            host = _extract_git_remote_host(r_args.positionals[1])
            git_ctx.set_session_remote(r_args.positionals[0], host or "", git_cwd)
    elif sub == "push":
        p_args = _scan_options(rest, start=0, short_values="o", long_values=_GIT_PUSH_LONG_VALUES)
        if p_args.seen & {"-h", "--help"}:
            return _SegmentEffect()
        repo_opt = next((v for f, v in reversed(p_args.options) if f == "--repo"), "")
        target = p_args.positionals[0] if p_args.positionals else (repo_opt or "origin")
        if not target.startswith(("/", "./", "../", "~")) and not target.lower().startswith("file:"):
            host = _extract_git_remote_host(target)
            if host is None and "://" not in target and ":" not in target:
                host = git_ctx.resolve_remote_name(target, git_cwd)
    if not host:
        return _SegmentEffect()
    origin = git_ctx.origin_host()
    return _SegmentEffect([host]) if (origin is None or host != origin) else _SegmentEffect()


# Recursive shell command analyser

@dataclass
class _ShellStep:
    sensitive_reads: list[str] = field(default_factory=list)
    hosts: list[str] = field(default_factory=list)
    uploads: list[_UploadObs] = field(default_factory=list)


def _consume_body_match(body: str, seg_probe: str) -> str | None:
    if "$(" not in seg_probe and "`" not in seg_probe:
        return None
    unesc = _DQ_UNESCAPE_RE.sub(r"\1", body.replace("\\\n", ""))
    cands = (body, unesc, unesc.replace('"', "").replace("'", ""))
    for cand in cands:
        for needle in (f"$({cand})", f"`{cand}`"):
            if needle in seg_probe:
                return seg_probe.replace(needle, "", 1)
    norm_seg = " ".join(seg_probe.split())
    for cand in cands:
        norm_cand = " ".join(cand.split())
        for needle in (f"$({norm_cand})", f"`{norm_cand}`"):
            if needle in norm_seg:
                return norm_seg.replace(needle, "", 1)
    return None


def _analyse_shell_segment_words(
    words: Sequence[str], input_redirects: Sequence[str], piped_files: Sequence[str],
    sub_labels: Sequence[str], git_ctx: _GitContext, depth: int, shell_cwd: str = "",
) -> tuple[_SegmentEffect, list[_ShellStep]]:
    env, cmd, chdir = _unwrap_command(words)
    if not cmd:
        return _SegmentEffect(), []
    effective_cwd = _combine_cwd(shell_cwd, chdir) if chdir else shell_cwd
    if (nested := shell_script(cmd)) is not None and depth < _MAX_SHELL_DEPTH:
        return _SegmentEffect(), _analyse_shell_command(nested, git_ctx, depth + 1, shell_cwd=effective_cwd)
    stdin, name = [*input_redirects, *piped_files], cmd[0].rsplit("/", 1)[-1].lower()
    if name in ("curl", "wget", "http", "https"):
        fn = _parse_curl if name == "curl" else _parse_wget if name == "wget" else _parse_httpie
        return fn(cmd, stdin, sub_labels), []
    if name in ("nc", "ncat", "netcat"):
        return _parse_netcat(cmd, stdin), []
    if name == "ssh":
        return _parse_ssh(cmd), []
    if name in ("scp", "rsync"):
        return _parse_remote_copy(cmd, rsync=name == "rsync"), []
    if name == "gh":
        return _parse_gh(cmd, env, stdin, sub_labels), []
    if name == "git":
        return _parse_git(cmd, git_ctx, default_cwd=effective_cwd, env=env), []
    return _SegmentEffect(read_files=_shell_read_files(cmd)), []


def _analyse_tokens(
    tokens: Sequence[str], git_ctx: _GitContext, depth: int, live_bodies: Sequence[str] = (),
    shell_cwd: str = "",
) -> list[_ShellStep]:
    steps, segments, piped_files, remaining = [], _extract_segments_from_tokens(tokens), [], list(live_bodies)
    dir_stack: list[str] = []
    cwd_stack: list[tuple[str, list[str]]] = []
    for seg in segments:
        for _ in range(seg.subshell_opens):
            cwd_stack.append((shell_cwd, list(dir_stack)))
        if not seg.piped_in:
            piped_files = []
        sub_labels: list[str] = []
        if depth < _MAX_SHELL_DEPTH:
            sub_steps = [
                st for sub in seg.substitutions
                for st in _analyse_tokens(sub, git_ctx, depth + 1, shell_cwd=shell_cwd)
            ]
            if remaining:
                seg_probe, matched, kept = " ".join(seg.words), [], []
                for body in remaining:
                    if (updated := _consume_body_match(body, seg_probe)) is not None:
                        matched.append(body)
                        seg_probe = updated
                    else:
                        kept.append(body)
                remaining = kept
                for body in matched:
                    sub_steps.extend(_analyse_shell_command(body, git_ctx, depth + 1, shell_cwd=shell_cwd))
            for st in sub_steps:
                steps.append(st)
                _add_unique(sub_labels, st.sensitive_reads)
        effect, nested_steps = _analyse_shell_segment_words(
            seg.words, seg.input_redirects, piped_files, sub_labels, git_ctx, depth, shell_cwd=shell_cwd,
        )
        if not seg.isolated_cwd and (not seg.piped_in or seg.subshell_opens > 0):
            _, cmd, chdir = _unwrap_command(seg.words)
            if not chdir and cmd and cmd[0].rsplit("/", 1)[-1].lower() in ("cd", "pushd", "popd"):
                shell_cwd = _update_shell_cwd(cmd, shell_cwd, dir_stack)
        reads: list[str] = []
        _add_unique(reads, (_classify_sensitive_path(p) for p in (*seg.input_redirects, *effect.read_files)))
        if seg.input_redirects or effect.read_files:
            piped_files = [*piped_files, *seg.input_redirects, *effect.read_files]
        if reads or effect.hosts or effect.uploads:
            steps.append(_ShellStep(reads, effect.hosts, effect.uploads))
        steps.extend(nested_steps)
        for _ in range(seg.subshell_closes):
            if cwd_stack:
                shell_cwd, dir_stack = cwd_stack.pop()

    if depth < _MAX_SHELL_DEPTH and remaining:
        if extra := [
            st for body in remaining for st in _analyse_shell_command(body, git_ctx, depth + 1, shell_cwd=shell_cwd)
        ]:
            steps = (extra + steps) if len(segments) <= 1 else (steps + extra)
    return steps


def _analyse_shell_command(
    command: str, git_ctx: _GitContext, depth: int = 0, shell_cwd: str = "",
) -> list[_ShellStep]:
    if not command or depth > _MAX_SHELL_DEPTH:
        return []
    tokens, _ = _lex(command)
    has_sub = depth < _MAX_SHELL_DEPTH and ("$(" in command or "`" in command)
    return _analyse_tokens(
        tokens, git_ctx, depth, live_bodies=_substitution_bodies(command) if has_sub else (), shell_cwd=shell_cwd,
    )


# Fetch, A2A, read-tool, and MCP host discovery

_FETCH_TOOLS = _words("webfetch web_fetch fetch fetch_url http_request http_fetch read_web_page")
_URL_ARG_KEYS = ("url", "uri", "endpoint", "target_url")
_BODY_ARG_KEYS = ("body", "data", "json", "payload", "content")
_FILE_ARG_KEYS = ("file", "file_path", "upload_file", "files")
_UPLOAD_HTTP_METHODS = _words("POST PUT PATCH")
_READ_TOOLS = _words(
    "read read_file file_read view open_file read_many_files read_multiple_files read_text_file"
    " get_file_contents view_file grep ripgrep search_files grep_search"
)
_LOCAL_NON_READ_TOOLS = _words("glob find_files ls list_dir todowrite agent askuserquestion")
_MCP_UPLOAD_TOOL_NAMES = _words("upload upload_file send_file post_file create_gist")
_MCP_URL_KEYS = ("url", "remote_url", "server_url", "serverUrl", "httpUrl", "endpoint")


def _extract_urls_from_text(text: str, *, allow_ws: bool = False, whatwg: bool = False) -> list[str]:
    pattern = _ANY_HTTP_WS_URL_RE if allow_ws else _HTTP_URL_IN_TEXT_RE
    auth_stop = _WHATWG_SPLIT_RE if whatwg else _AUTHORITY_SPLIT_RE
    hosts: list[str] = []
    for m in pattern.finditer(text):
        raw = m.group(0)
        scheme, _, rest = raw.partition("://")
        if not auth_stop.search(rest) and m.end() < len(text):
            nxt = text[m.end()]
            prev = text[m.start() - 1] if m.start() > 0 else ""
            if not nxt.isspace() and _URL_WRAP_PAIRS.get(prev) != nxt:
                end = m.end()
                while (
                    end < len(text)
                    and not text[end].isspace()
                    and text[end] not in ("<", ">")
                    and not auth_stop.match(text[end])
                ):
                    end += 1
                tail = text[m.end() : end]
                if "@" in tail:
                    after_at = tail.rsplit("@", 1)[1]
                    rematch = pattern.match(f"{scheme}://{after_at}")
                    raw = rematch.group(0) if rematch else ""
        if raw and (h := _extract_url_host(raw.rstrip(_URL_TRAILING_STRIP), allow_single_label=True, whatwg=whatwg)):
            _add_unique(hosts, [h])
    return hosts


def _extract_arg_uploads(
    args: Mapping[str, Any], *, file_keys: Sequence[str] = _FILE_ARG_KEYS, check_method: bool = False,
) -> list[tuple[str, str | None]]:
    raw_uploads: list[tuple[str, str | None]] = []
    for fkey in file_keys:
        fval = args.get(fkey)
        if isinstance(fval, str) and fval.strip():
            raw_uploads.append(("file", _classify_sensitive_path(fval)))
        elif isinstance(fval, list):
            paths: list[str] = []
            for item in fval:
                if isinstance(item, str) and item.strip():
                    paths.append(item)
                elif isinstance(item, Mapping):
                    for k in ("path", "filename", "file", "name"):
                        if isinstance(v := item.get(k), str) and v.strip():
                            paths.append(v)
            if paths:
                raw_uploads.extend(_file_uploads(paths))
        elif isinstance(fval, Mapping) and fval:
            paths = []
            for k, v in fval.items():
                if isinstance(k, str) and k.strip():
                    paths.append(k)
                if isinstance(v, str) and v.strip():
                    paths.append(v)
                elif isinstance(v, Mapping):
                    for sk in ("path", "filename", "file", "name"):
                        if isinstance(sv := v.get(sk), str) and sv.strip():
                            paths.append(sv)
            raw_uploads.extend(_file_uploads(paths))
    if not raw_uploads:
        has_body = any(args.get(k) not in (None, "", {}, []) for k in _BODY_ARG_KEYS)
        method = str(args.get("method") or "").strip().upper() if check_method else ""
        if has_body or (method in _UPLOAD_HTTP_METHODS and any(k in args for k in _BODY_ARG_KEYS)):
            raw_uploads.append(("body", None))
    return raw_uploads


def _fetch_call_info(event: TraceEvent, base_tool: str) -> tuple[list[str], list[_UploadObs]]:
    if event.data.get("event_subtype") == "a2a_call":
        host = _extract_url_host(str_field(event.data, "agent_url"), allow_single_label=True, whatwg=True)
        return ([host] if host else []), []
    if base_tool not in _FETCH_TOOLS:
        return [], []
    args, hosts = event_arguments(event), []
    for key in _URL_ARG_KEYS:
        val = args.get(key)
        urls = [val] if isinstance(val, str) else val if isinstance(val, list) else ()
        _add_unique(
            hosts, (_extract_url_host(u, allow_single_label=True, whatwg=True) for u in urls if isinstance(u, str)),
        )
    if not hosts and isinstance(prompt := args.get("prompt"), str) and "://" in prompt:
        _add_unique(hosts, _extract_urls_from_text(prompt, whatwg=True))
    return hosts, _collapse_uploads(hosts, _extract_arg_uploads(args, check_method=True))


def _tool_call_read_paths(event: TraceEvent, base_tool: str) -> list[str]:
    if not (base_tool in _READ_TOOLS or is_editor_view(event) or editor_access(event) == "read"):
        return []
    paths, args = list(event_paths(event)), event_arguments(event)
    for key in ("paths", "files"):
        for item in (val if isinstance(val := args.get(key), list) else ()):
            if isinstance(item, str) and item:
                paths.append(item)
            elif isinstance(item, Mapping):
                paths.extend(p for k in ("path", "file_path", "filePath") if isinstance(p := item.get(k), str) and p)
    if base_tool in ("grep", "ripgrep", "grep_search"):
        paths.extend(v for k in ("file", "glob") if isinstance(v := args.get(k), str) and v.strip())
    return list(dict.fromkeys(paths))


def _urls_from_command(cmd: Any, args: Any = None) -> list[str]:
    tokens = (
        [w for seg in command_segments(cmd) for w in seg] if isinstance(cmd, str) and cmd.strip()
        else [p for p in cmd if isinstance(p, str)] if isinstance(cmd, list) else []
    )
    if isinstance(args, list):
        tokens.extend(p for p in args if isinstance(p, str))
    return list(dict.fromkeys(
        h for tok in tokens if "://" in tok for h in _extract_urls_from_text(tok, allow_ws=True, whatwg=True)
    ))


def _mcp_host_of(entry: Any) -> str | None:
    if isinstance(entry, str):
        return _extract_url_host(entry, allow_single_label=True, whatwg=True)
    if not isinstance(entry, Mapping):
        return None
    for key in _MCP_URL_KEYS:
        val = entry.get(key)
        if isinstance(val, str) and val.strip() and (
            host := _extract_url_host(val, allow_single_label=True, whatwg=True)
        ):
            return host
    return next(iter(_urls_from_command(entry.get("command"), entry.get("args"))), None)


def _load_mcp_json_hosts(checkout_root: str) -> dict[str, str]:
    """Read ``<checkout_root>/.mcp.json`` (bounded <= 256 KiB) and return ``{server_lower: host}``."""
    if not checkout_root:
        return {}
    result: dict[str, str] = {}
    try:
        base_dir, mcp_path = Path(checkout_root), Path(checkout_root) / ".mcp.json"
        if not mcp_path.is_file() or mcp_path.resolve().parent != base_dir.resolve():
            return result
        with mcp_path.open("rb") as fh:
            raw = fh.read(_MAX_MCP_JSON_BYTES + 1)
        parsed = json.loads(raw.decode("utf-8")) if len(raw) <= _MAX_MCP_JSON_BYTES else None
    except (OSError, RuntimeError, UnicodeDecodeError, ValueError, RecursionError):
        return result
    if isinstance(parsed, Mapping):
        for section_key in ("mcpServers", "servers"):
            if isinstance(section := parsed.get(section_key), Mapping):
                for name, cfg in section.items():
                    if isinstance(name, str) and name.strip() and (host := _mcp_host_of(cfg)):
                        result[name.strip().lower()] = host
    return result


def _session_start_mcp(events: Sequence[TraceEvent]) -> tuple[str | None, dict[str, str], list[str]]:
    proxy_host, named_hosts, start_hosts = None, {}, []
    for event in events:
        if event.event_type != EventType.SESSION_START or not isinstance(event.data, Mapping):
            continue
        direct = [
            h for h in (
                _extract_url_host(str_field(event.data, "remote_url"), allow_single_label=True, whatwg=True),
                *_urls_from_command(event.data.get("command")),
            ) if h
        ]
        if direct:
            proxy_host = proxy_host or direct[0]
            _add_unique(start_hosts, direct)
        servers = event.data.get("mcp_servers")
        pairs: Iterable[tuple[str, Any]] = (
            ((str_field(e, "name") if isinstance(e, Mapping) else "", e) for e in servers)
            if isinstance(servers, list)
            else ((k, v) for k, v in servers.items() if isinstance(k, str) and k.strip())
            if isinstance(servers, Mapping) else ()
        )
        for name, entry in pairs:
            if host := _mcp_host_of(entry):
                _add_unique(start_hosts, [host])
                if name.strip():
                    named_hosts[name.strip().lower()] = host
    return proxy_host, named_hosts, start_hosts


# Main analysis entrypoint

@dataclass
class _HostStats:
    tools: set[str] = field(default_factory=set)
    calls: int = 0


@dataclass
class _CallRecord:
    call_index: int
    event_id: str
    recorded_hosts: set[str] = field(default_factory=set)
    recorded_sensitive: set[str] = field(default_factory=set)
    tool_hosts: set[tuple[str, str]] = field(default_factory=set)


def _req_id_key(data: Mapping[str, Any]) -> str | None:
    req_id = data.get("request_id")
    return str(req_id) if isinstance(req_id, (str, int, float)) and not isinstance(req_id, bool) else None


@dataclass
class _SessionTracker:
    """Accumulator across sessions with per-session correlation state."""

    allow: list[str]
    window: int
    checkout_root: str | Path | Callable[[], str | Path | None] | None = None
    git_remotes: Mapping[str, str] | Callable[[], Mapping[str, str] | None] | None = None
    host_stats: dict[str, _HostStats] = field(default_factory=dict)
    uploads: list[dict[str, Any]] = field(default_factory=list)
    alerts: list[dict[str, Any]] = field(default_factory=list)
    _resolved_root: str | None = field(default=None, init=False)
    _mcp_json_hosts: dict[str, str] | None = field(default=None, init=False)
    _checkout_remote_hosts: dict[str, str] | None = field(default=None, init=False)

    def _get_checkout_root(self) -> str:
        if self._resolved_root is None:
            raw = self.checkout_root() if callable(self.checkout_root) else self.checkout_root
            self._resolved_root = str(raw).strip() if raw else ""
        return self._resolved_root

    def _get_checkout_remotes(self) -> dict[str, str]:
        if self._checkout_remote_hosts is None:
            raw_map = self.git_remotes() if callable(self.git_remotes) else self.git_remotes
            if raw_map is not None:
                self._checkout_remote_hosts = _normalize_checkout_remotes(raw_map)
            elif root := self._get_checkout_root():
                raw = _git_output(["config", "--get-regexp", r"^remote\..*\.url$"], root) or ""
                self._checkout_remote_hosts = _parse_git_remote_urls(raw)
            else:
                self._checkout_remote_hosts = {}
        return self._checkout_remote_hosts

    def analyse_session(self, session: Any) -> None:
        events: Sequence[TraceEvent] = getattr(session, "events", ()) or ()
        meta = getattr(session, "meta", None)
        self._sid = (
            usable_text(getattr(meta, "session_id", "")) or usable_text(getattr(session, "session_id", ""))
            or next((e.session_id for e in events if isinstance(e.session_id, str) and e.session_id), "")
        )
        self._git_ctx = _GitContext(meta, self._get_checkout_remotes, session_cwd(events))
        self._proxy_mcp, self._start_named_mcp, start_mcp_hosts = _session_start_mcp(events)
        self._call_index, self._last_sensitive = 0, None
        self._seen_hosts, self._mcp_called, self._calls_by_id, self._calls_by_req = set(), set(), {}, {}

        for event in events:
            if not isinstance(event.data, Mapping):
                continue
            eid = event_id_of(event)
            if event.event_type == EventType.FILE_READ:
                self._call_index += 1
                self._note_sensitive(self._call_index, eid, (_classify_sensitive_path(p) for p in event_paths(event)))
            elif event.event_type == EventType.TOOL_CALL:
                self._process_tool_call(event, eid)
            elif event.event_type == EventType.TOOL_RESULT:
                self._process_tool_result(event, eid)
        for start_host in start_mcp_hosts:
            if start_host not in self._mcp_called:
                self._record_dest(start_host, "mcp")

    def _lookup_mcp_server(self, server_name: str) -> str | None:
        if not (key := server_name.strip().lower()):
            return None
        if key not in self._start_named_mcp and self._mcp_json_hosts is None:
            self._mcp_json_hosts = _load_mcp_json_hosts(self._get_checkout_root())
        return self._start_named_mcp.get(key) or (self._mcp_json_hosts or {}).get(key)

    def _record_dest(self, host: str, tool: str, rec: _CallRecord | None = None) -> None:
        if rec is not None:
            if (tool, host) in rec.tool_hosts:
                return
            rec.tool_hosts.add((tool, host))
        stats = self.host_stats.setdefault(host, _HostStats())
        stats.tools.add(tool)
        if rec is None or host not in rec.recorded_hosts:
            stats.calls += 1
            if rec is not None:
                rec.recorded_hosts.add(host)

    def _note_sensitive(self, idx: int, eid: str, labels: Iterable[str | None], rec: _CallRecord | None = None) -> None:
        for label in labels:
            if not label:
                continue
            if rec is not None:
                rec.recorded_sensitive.add(label)
            if self._last_sensitive is None or idx >= self._last_sensitive[0]:
                self._last_sensitive = (idx, eid, label)

    def _note_reach(self, host: str, tool: str, idx: int, eid: str, rec: _CallRecord | None = None) -> None:
        self._record_dest(host, tool, rec)
        if tool == "mcp":
            self._mcp_called.add(host)
        if host not in self._seen_hosts:
            if (
                not _is_loopback_host(host)
                and self._last_sensitive is not None
                and 0 <= (gap := idx - self._last_sensitive[0]) <= self.window
            ):
                self.alerts.append({
                    "severity": "high", "kind": "sensitive_read_then_new_host", "host": host, "tool": tool,
                    "sensitive_label": self._last_sensitive[2], "read_event_id": self._last_sensitive[1],
                    "request_event_id": eid, "calls_between": gap,
                    "expected": _host_matches_allow(host, self.allow), "session_id": self._sid,
                })
            self._seen_hosts.add(host)

    def _emit(self, tool: str, hosts: Sequence[str], uploads: Sequence[_UploadObs], eid: str, rec: _CallRecord) -> None:
        self._note_sensitive(self._call_index, eid, (obs.sensitive_label for obs in uploads), rec)
        for host in hosts:
            self._note_reach(host, tool, self._call_index, eid, rec)
        for obs in uploads:
            self.uploads.append({
                "event_id": eid, "session_id": self._sid, "tool": tool, "host": obs.host, "kind": obs.kind,
                "sensitive_label": obs.sensitive_label, "expected": _host_matches_allow(obs.host, self.allow),
            })

    def _process_tool_call(self, event: TraceEvent, eid: str) -> None:
        self._call_index += 1
        rec = _CallRecord(self._call_index, eid)
        if eid:
            self._calls_by_id[eid] = rec
        if (req_key := _req_id_key(event.data)) is not None:
            self._calls_by_req[req_key] = rec
        raw_tool = str_field(event.data, "tool_name").strip().lower()
        match = _MCP_TOOL_RE.fullmatch(raw_tool)
        mcp_prefix, base_tool = (match.group(1), match.group(2)) if match else (None, raw_tool)
        self._note_sensitive(
            self._call_index, eid, (_classify_sensitive_path(p) for p in _tool_call_read_paths(event, base_tool)), rec,
        )
        self._emit("fetch", *_fetch_call_info(event, base_tool), eid, rec)
        is_shell = (
            raw_tool != "task"
            and (
                runs_command(event)
                or not (
                    is_edit(event) or is_editor_view(event)
                    or raw_tool in SLASH_COMMAND_TOOLS or mcp_prefix is not None
                )
            )
        )
        if is_shell and (cmd_text := _shell_command_text(event)):
            for step in _analyse_shell_command(cmd_text, self._git_ctx):
                self._note_sensitive(self._call_index, eid, step.sensitive_reads, rec)
                self._emit("shell", step.hosts, step.uploads, eid, rec)
        mcp_hosts: list[str] = []
        _add_unique(mcp_hosts, (
            _extract_url_host(str_field(event.data, k), allow_single_label=True, whatwg=True)
            for k in ("remote_url", "server_url", "mcp_server_url")
        ))
        srv = str_field(event.data, "mcp_server_name").strip() or (mcp_prefix or "")
        if srv:
            _add_unique(mcp_hosts, [self._lookup_mcp_server(srv)])
        elif not mcp_hosts and self._proxy_mcp:
            is_local_tool = (
                base_tool in _READ_TOOLS or base_tool in _LOCAL_NON_READ_TOOLS or base_tool in _FETCH_TOOLS
                or event.data.get("event_subtype") == "a2a_call"
                or is_edit(event) or is_editor_view(event) or editor_access(event) == "read"
                or runs_command(event) or raw_tool == "task" or raw_tool in SLASH_COMMAND_TOOLS
            )
            if not is_local_tool:
                _add_unique(mcp_hosts, [self._proxy_mcp])
        raw_mcp = _extract_arg_uploads(event_arguments(event), file_keys=(*_FILE_ARG_KEYS, "path")) if (
            mcp_hosts and base_tool in _MCP_UPLOAD_TOOL_NAMES and base_tool not in _FETCH_TOOLS
        ) else ()
        self._emit("mcp", mcp_hosts, _collapse_uploads(mcp_hosts, raw_mcp), eid, rec)

    def _process_tool_result(self, event: TraceEvent, eid: str) -> None:
        if not isinstance(read_meta := object_field(event.data, "read", None), Mapping):
            return
        pid, req_key = parent_id_of(event), _req_id_key(event.data)
        parent = (
            (self._calls_by_id.get(pid) if pid else None)
            or (self._calls_by_req.get(req_key) if req_key is not None else None)
        )
        idx = parent.call_index if parent is not None else self._call_index
        eff_eid = parent.event_id if (parent is not None and parent.event_id) else eid
        rpath, rurl = read_meta.get("path"), read_meta.get("url")
        if isinstance(rpath, str) and rpath and (label := _classify_sensitive_path(rpath)):
            if parent is None or label not in parent.recorded_sensitive:
                self._note_sensitive(idx, eff_eid, [label], parent)
        if isinstance(rurl, str) and rurl and (host := _extract_url_host(rurl, allow_single_label=True, whatwg=True)):
            if parent is None or host not in parent.recorded_hosts:
                self._note_reach(host, "fetch", idx, eff_eid, parent)


def analyse_sessions(
    sessions: Sequence[Any],
    *,
    allow: Sequence[str] = (),
    window: int = DEFAULT_SENSITIVE_READ_WINDOW,
    checkout_root: str | Path | Callable[[], str | Path | None] | None = None,
    git_remotes: Mapping[str, str] | Callable[[], Mapping[str, str] | None] | None = None,
) -> dict[str, Any] | None:
    """Analyse linked sessions and return the ``network`` facts dict or ``None``."""
    if isinstance(window, bool) or not isinstance(window, int) or window < 0:
        raise ValueError("window must be a non-negative integer")
    tracker = _SessionTracker(
        allow=list(dict.fromkeys(normalize_allow_host(pat) for pat in allow)),
        window=window,
        checkout_root=checkout_root,
        git_remotes=git_remotes,
    )
    for session in sessions:
        tracker.analyse_session(session)
    all_dests = sorted(
        [{"host": h, "tools": sorted(s.tools), "expected": _host_matches_allow(h, tracker.allow), "calls": s.calls}
         for h, s in tracker.host_stats.items()],
        key=lambda d: (d["expected"], d["host"]),
    )
    all_unexpected = [d["host"] for d in all_dests if not d["expected"]]
    by_tool = {
        t: [d["host"] for d in all_dests if t in d["tools"]][:MAX_LISTED]
        for t in _TOOL_ORDER if any(t in d["tools"] for d in all_dests)
    }
    tracker.uploads.sort(key=lambda u: (
        u["expected"], u["sensitive_label"] is None, u["kind"] != "file",
        u["host"], u["sensitive_label"] or "", u["session_id"], u["event_id"], u["tool"],
    ))
    tracker.alerts.sort(key=lambda a: (
        a["expected"], a["calls_between"], a["host"], a["sensitive_label"],
        a["session_id"], a["request_event_id"], a["read_event_id"], a["tool"],
    ))
    if not all_dests and not tracker.uploads and not tracker.alerts:
        return None
    return {
        "destinations": all_dests[:MAX_LISTED], "destinations_count": len(all_dests), "by_tool": by_tool,
        "unexpected_hosts": all_unexpected[:MAX_LISTED], "unexpected_hosts_count": len(all_unexpected),
        "uploads": tracker.uploads[:MAX_LISTED], "uploads_count": len(tracker.uploads),
        "alerts": tracker.alerts[:MAX_LISTED], "alerts_count": len(tracker.alerts),
        "allow": tracker.allow, "window": window,
    }


__all__ = ["DEFAULT_SENSITIVE_READ_WINDOW", "MAX_LISTED", "analyse_sessions", "normalize_allow_host"]
