"""Sensitive-file glob matching.

Kept free of CLI imports so the hook fast path can use it.
"""

from __future__ import annotations

import fnmatch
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
    ".env", ".env.*", "*.env",
    "secrets.json", "secrets.yaml", "secrets.yml", "secrets.toml",
    "config/secrets*",
    "*.pem", "*.key", "*.p12", "*.pfx",
    "*.jks", "*.keystore",
    ".ssh/*", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    ".gnupg/*",
    ".aws/credentials", ".aws/config",
    ".config/gcloud/*", "application_default_credentials.json",
    ".kube/config", ".docker/config.json",
    ".netrc", ".npmrc", ".pypirc",
    ".git-credentials", ".config/gh/hosts.yml",
    ".vault-token", "*.tfstate", "*.tfstate.backup",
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
    ``config/.env``.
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


def is_sensitive_path(path: str) -> bool:
    """Return True when ``path`` matches a sensitive-file glob pattern."""
    return _matches_at_any_depth(path, SENSITIVE_PATTERNS)


def is_capture_config_path(path: str) -> bool:
    """Return True when ``path`` is a file that controls capture."""
    return _matches_at_any_depth(path, CAPTURE_CONFIG_PATTERNS)


def is_capture_config_folder(path: str) -> bool:
    """Return True if path is a folder that holds files that control capture.

    A ``*`` stands for one name, so a folder below it does not match.
    """
    parts = path.replace("\\", "/").split("/")
    return any(
        len(parts) >= len(folder)
        and all(map(fnmatch.fnmatch, parts[-len(folder):], folder))
        for folder in _FOLDER_PARTS
    )


def _matches_at_any_depth(path: str, patterns: list[str]) -> bool:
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
