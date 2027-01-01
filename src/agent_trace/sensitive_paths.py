"""Sensitive-file glob matching, and the path matching that policy rules use.

Kept free of CLI imports so the hook fast path can use it.
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
from pathlib import Path

# ---------------------------------------------------------------------------
# Sensitive file patterns (auto-flagged regardless of policy)
# ---------------------------------------------------------------------------

# Files that control capture and the checks on it.
CAPTURE_CONFIG_PATTERNS: list[str] = [
    ".claude/settings*.json", ".codex/config.toml", ".codex/hooks.json",
    ".cursor/hooks.json",
    ".gemini/settings.json", ".gemini/extensions/*/hooks/hooks.json",
    ".github/hooks/*.json", ".github/hooks/agent-strace-cloud.sh", ".copilot/hooks/*.json",
    ".opencode/plugins/*.js", ".opencode/plugin/*.js", ".config/opencode/plugins/*.js",
    ".agent-strace.yaml", ".agent-strace.yml", ".agent-strace.json",
    ".agent-strace-lint.json", ".agent-strace-policy.json", ".agent-strace-watch.json",
    ".agent-scope.json", ".config/agent-trace/settings.json",
]

# The folders those files are in, without the ones that other tools share.
CAPTURE_CONFIG_FOLDERS: list[str] = sorted({
    "/".join(parts[:end])
    for parts in (pattern.split("/") for pattern in CAPTURE_CONFIG_PATTERNS)
    for end in range(1, len(parts))
} - {".config", ".github"})
_FOLDER_PARTS = [folder.split("/") for folder in CAPTURE_CONFIG_FOLDERS]

SENSITIVE_PATTERNS: list[str] = [
    ".env", ".env.*", "*.env", ".envrc",
    # A process's environment, as /proc/<pid>/environ, /proc/self/environ,
    # /proc/thread-self/environ or a task's, such as
    # /proc/<pid>/task/<tid>/environ: fnmatch's * also matches a /. A proc
    # folder in a project, such as docs/proc/pid/environ, is not.
    "proc/[0-9]*/environ", "proc/self/environ", "proc/self/task/*/environ",
    "proc/thread-self/environ",
    "secrets.json", "secrets.yaml", "secrets.yml", "secrets.toml",
    "config/secrets*",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.local.json",
    "*.jks", "*.keystore",
    ".ssh/*", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    ".gnupg/*",
    ".aws/credentials", ".aws/config", ".aws/sso/cache/*", ".aws/cli/cache/*",
    # The Azure CLI's token caches and account profile. Its other files, and
    # the .azure folder the Azure Developer CLI keeps in a project, are not.
    ".azure/msal_token_cache.*", ".azure/service_principal_entries.*",
    ".azure/accessTokens.json", ".azure/azureProfile.json",
    ".config/gcloud/*", "application_default_credentials.json",
    ".kube/config", ".docker/config.json",
    ".netrc", "_netrc", ".npmrc", ".pypirc",
    ".cargo/credentials", ".cargo/credentials.toml", ".gem/credentials",
    ".git-credentials", ".config/gh/hosts.yml",
    ".pgpass", "pgpass.conf",
    ".vault-token", "*.tfstate", "*.tfstate.backup",
    ".terraformrc", "terraform.rc", "credentials.tfrc.json",
    ".github/workflows/*",
    *CAPTURE_CONFIG_PATTERNS,
    "*.token", "*.password",
]

# ---------------------------------------------------------------------------
# Matching helpers
# ---------------------------------------------------------------------------

def _glob_match(path: str, patterns: list[str]) -> bool:
    """Match *path* against any of *patterns*.

    Supports ``**`` as a recursive wildcard (matches zero or more path
    components) in addition to the standard fnmatch ``*`` and ``?``.
    Also matches against the bare filename so ``.env`` catches
    ``config/.env``. It matches the text as given: policy rules go through
    :func:`allow_rule_matches` and :func:`deny_rule_matches`, which resolve
    ``.`` and ``..`` first.
    """
    name = Path(path).name
    norm_path = path.replace("\\", "/")
    for pat in patterns:
        norm_pat = pat.replace("\\", "/")
        if fnmatch.fnmatch(norm_path, norm_pat):
            return True
        if fnmatch.fnmatch(name, norm_pat):
            return True
        if "**" in norm_pat and _glob_match_recursive(norm_path, norm_pat):
            return True
    return False


def _glob_match_recursive(path: str, pattern: str) -> bool:
    """Match path against a pattern that may contain ``**`` wildcards.

    ``**`` matches zero or more path components (including none).
    """
    path_parts = path.split("/")
    pat_parts = pattern.split("/")
    return _match_parts(path_parts, pat_parts)


def _match_parts(path_parts: list[str], pat_parts: list[str]) -> bool:
    """Match path_parts against pat_parts, where "**" matches zero or more parts.

    Each other part matches one path part with fnmatch. The match is built
    from the last path part back, one row per part, so it takes time in
    proportion to the two lengths multiplied and never recurses: a very deep
    path or a pattern with many ``**`` stays fast.
    """
    n, m = len(path_parts), len(pat_parts)
    # nxt[j]: whether path_parts[i + 1:] matches pat_parts[j:]. For the
    # empty rest of the path, only a rest of the pattern that is all "**".
    nxt = [False] * (m + 1)
    nxt[m] = True
    for j in range(m - 1, -1, -1):
        nxt[j] = pat_parts[j] == "**" and nxt[j + 1]
    for i in range(n - 1, -1, -1):
        cur = [False] * (m + 1)
        for j in range(m - 1, -1, -1):
            if pat_parts[j] == "**":
                # "**" matches no part here, or this part and maybe more.
                cur[j] = cur[j + 1] or nxt[j]
            else:
                cur[j] = nxt[j + 1] and fnmatch.fnmatch(path_parts[i], pat_parts[j])
        nxt = cur
    return nxt[0]


# ---------------------------------------------------------------------------
# Resolving "." and ".." before a policy rule or a sensitive-file check
# ---------------------------------------------------------------------------

# A URI's scheme and host, such as "file://" or "file://host".
_URI_ROOT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+://[^/]*")
_DRIVE_RE = re.compile(r"[A-Za-z]:")
_WILDCARD_RE = re.compile(r"[*?[]")


def _from_root(rest: str) -> str:
    """Return *rest* normalized as a path from a root: ``/`` and its parts."""
    return posixpath.normpath("/" + rest.lstrip("/"))


def _below(rest: str) -> str:
    """Return *rest* normalized as a path below a start that stays, or ""."""
    rest = posixpath.normpath(rest) if rest else ""
    return "" if rest == "." else rest


def normalize_path(path: str) -> str:
    r"""Return *path* with ``/`` for ``\`` and ``.``, ``..`` and repeated slashes collapsed.

    It reads the text as ``posixpath.normpath`` does: it never reads the file
    system and does not follow a symlink. The start of the path stays:

    - a URI's scheme and host, such as ``file://``, and its path is read from the root;
    - a drive letter, such as ``C:``;
    - ``~`` or ``~user``, which a ``..`` does not remove;
    - a leading ``//``, as in a UNC path such as ``//server/share``.

    A ``..`` above ``/`` or above a drive's root is dropped, as the system
    drops it. One at the start of a relative path, or right after ``~`` or a
    drive with no slash, stays: the text does not say where it leads. A
    trailing slash stays.
    """
    text = path.replace("\\", "/")
    if not text:
        return text
    uri = _URI_ROOT_RE.match(text)
    if uri:
        rest = text[uri.end():]
        result = uri.group() + (_from_root(rest) if rest else "")
    elif _DRIVE_RE.match(text):
        rest = text[2:]
        result = text[:2] + (_from_root(rest) if rest.startswith("/") else _below(rest))
    elif text.startswith("~"):
        home, _, rest = text.partition("/")
        rest = _below(rest)
        result = f"{home}/{rest}" if rest else home
    else:
        # normpath keeps exactly two leading slashes and makes three or more one.
        result = posixpath.normpath(text)
    if text.endswith("/") and not result.endswith("/"):
        result += "/"
    return result


def _unc_share_reading(text: str) -> str:
    """Return a ``//server/share`` path with the share as its root, or "".

    Windows reads a UNC path that way: a ``..`` does not leave the share.
    """
    if not text.startswith("//") or text.startswith("///"):
        return ""
    server, _, rest = text[2:].partition("/")
    share, _, rest = rest.partition("/")
    if server in ("", ".", "..") or share in ("", ".", ".."):
        return ""
    reading = f"//{server}/{share}" + (_from_root(rest) if rest else "")
    if text.endswith("/") and not reading.endswith("/"):
        reading += "/"
    return reading


def path_readings(path: str) -> list[str]:
    """Return *path* as given and as each system reads it once ``.`` and ``..`` are resolved.

    The first is *path*, the second :func:`normalize_path`. A path that
    starts with ``//`` is also read with one leading slash, as macOS and
    Linux read it, and a UNC path with ``//server/share`` as its root, as
    Windows reads it. The path is also read with every part as an ordinary
    name, as a tool that does not expand them reads a drive letter, ``~`` or
    a ``scheme://`` start: a ``..`` can then leave that part. A deny rule or a
    sensitive-file check matches the path when it matches any of them, so
    resolving ``..`` never removes a match.
    """
    text = path.replace("\\", "/")
    normalized = normalize_path(path)
    readings = [path, normalized]
    if normalized.startswith("//"):
        readings += [normalized[1:], _unc_share_reading(text)]
    plain = posixpath.normpath(text) if text else ""
    if text.endswith("/") and not plain.endswith("/"):
        plain += "/"
    readings.append(plain)
    return list(dict.fromkeys(reading for reading in readings if reading)) or [path]


def _normalized_pattern(pattern: str) -> str:
    """Return *pattern* as :func:`normalize_path` reads a path.

    A pattern with a ``..`` after a part that holds ``*``, ``?`` or ``[``
    only gets ``/`` for ``\\``: resolving that ``..`` would remove a wildcard.
    """
    text = pattern.replace("\\", "/")
    wildcard = False
    for part in text.split("/"):
        if part == ".." and wildcard:
            return text
        wildcard = wildcard or bool(_WILDCARD_RE.search(part))
    return normalize_path(text)


def _leading_parents(normalized: str) -> tuple[str, int, str]:
    """Split a normalized path into its start, the ``..`` parts after it, and the rest.

    Only a relative path, a path below ``~`` and a drive with no slash can
    start with ``..`` once normalized. The start is "", ``~/`` or ``C:``.
    """
    if normalized.startswith("~"):
        home, slash, rest = normalized.partition("/")
        start = home + slash
    elif _DRIVE_RE.match(normalized) and normalized[2:3] != "/":
        start, rest = normalized[:2], normalized[2:]
    else:
        start, rest = "", normalized
    parts = rest.split("/")
    count = 0
    while count < len(parts) and parts[count] == "..":
        count += 1
    return start, count, "/".join(parts[count:])


def allow_rule_matches(path: str, patterns: list[str]) -> bool:
    """Return True when an allow rule in *patterns* admits *path*.

    Only *path* as :func:`normalize_path` resolves it is matched, against each
    pattern read the same way. A ``..`` that stays at the start, as in
    ``../x`` or ``~/../x``, is matched only by the same ``..`` parts at the
    start of a pattern, never by a wildcard or a bare file name. So a ``..``
    only ever narrows what an allow rule admits.
    """
    normalized = normalize_path(path)
    start, parents, rest = _leading_parents(normalized)
    for pattern in patterns:
        pat = _normalized_pattern(pattern)
        if not parents:
            if _glob_match(normalized, [pat]):
                return True
            continue
        pat_start, pat_parents, pat_rest = _leading_parents(pat)
        if (pat_start, pat_parents) == (start, parents) and _glob_match(rest, [pat_rest]):
            return True
    return False


def deny_rule_matches(path: str, patterns: list[str]) -> bool:
    """Return True when a deny rule in *patterns* matches *path*.

    A rule matches when *path* or any of its :func:`path_readings` matches the
    pattern as written or read as a path. So resolving ``.`` and ``..`` only
    ever adds a match.
    """
    if not patterns:
        return False
    forms = list(dict.fromkeys(
        form for pattern in patterns for form in (pattern, _normalized_pattern(pattern))
    ))
    return any(_glob_match(reading, forms) for reading in path_readings(path))


def is_sensitive_path(path: str) -> bool:
    """Return True when ``path`` matches a sensitive-file glob pattern.

    The path as given and each of its :func:`path_readings` are checked.
    """
    return _matches_at_any_depth(path, SENSITIVE_PATTERNS)


def is_capture_config_path(path: str) -> bool:
    """Return True when ``path`` is a file that controls capture."""
    return _matches_at_any_depth(path, CAPTURE_CONFIG_PATTERNS)


def is_capture_config_folder(path: str) -> bool:
    """Return True if path is a folder that holds files that control capture.

    A ``*`` stands for one name, so a folder below it does not match. The
    path as given and each of its :func:`path_readings` are checked.
    """
    return any(_is_capture_config_folder_text(reading) for reading in path_readings(path))


def _is_capture_config_folder_text(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    return any(
        len(parts) >= len(folder)
        and all(map(fnmatch.fnmatch, parts[-len(folder):], folder))
        for folder in _FOLDER_PARTS
    )


def _matches_at_any_depth(path: str, patterns: list[str]) -> bool:
    return any(_text_matches_at_any_depth(reading, patterns) for reading in path_readings(path))


def _text_matches_at_any_depth(path: str, patterns: list[str]) -> bool:
    if _glob_match(path, patterns):
        return True
    norm_path = path.replace("\\", "/")
    name = norm_path.rsplit("/", 1)[-1]
    return any(
        fnmatch.fnmatch(norm_path, "*/" + pat.replace("\\", "/"))
        if "/" in pat
        else fnmatch.fnmatch(name, pat)
        for pat in patterns
    )
