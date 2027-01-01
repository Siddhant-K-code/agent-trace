"""Git actions recorded by linked sessions. Keep only commit IDs and repository paths."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from .external_evidence import MAX_COMMITS, _git, validate_range
from .pr_comment import _display_path
from .sensitive_paths import is_sensitive_path
from .shell_split import simple_commands

# Only accept git's result lines. A command argument or a commit subject may
# contain an unrelated SHA, a private remote URL or shell text.
_COMMIT = re.compile(r"^\[.+? ([0-9a-f]{4,64})\](?: |$)", re.M)


def _git_words(words: list[str]) -> tuple[tuple[str, ...], list[str]]:
    """Skip directory options without mistaking an argument for a command."""
    if not words or words[0] not in ("git", "git.exe"):
        return (), []
    i = 1
    while i < len(words) and words[i] == "-C":
        i += 2
    return tuple(words[2:i:2]), words[i:]


def _commit_all(args: list[str]) -> bool:
    # Stop before a message or a path. In particular, "-m -data" is not "-a".
    for arg in args:
        if arg == "--all":
            return True
        if arg in ("--", "-m", "--message", "-F", "--file"):
            break
        if re.fullmatch(r"-[vqsn]*a[a-zA-Z]*", arg):
            return True
    return False


def broad_commits(calls: Iterable[tuple[str | None, str, str]]) -> set[str]:
    """Track staging within one linked session until the next commit or reset."""
    # Staging in a nested repository must not carry over to its parent.
    staged: set[tuple[str | None, tuple[str, ...]]] = set()
    commits = set()
    for cwd, command, output in calls:
        if "git" not in command:
            continue
        parts = simple_commands(command) or []
        # Pipelines and fallbacks can succeed even when staging failed.
        if not parts or any(sep not in ("", "&&", ";", "\n") for _, sep in parts):
            staged.clear()
            continue
        # A shell directory change can cross a repository boundary within this call.
        if any(words[:1] in (["cd"], ["pushd"], ["popd"]) for words, _ in parts):
            staged.clear()
            continue
        commands = [_git_words(words) for words, _ in parts]
        ids = _COMMIT.findall(output)
        single = sum(words[:1] == ["commit"] for _, words in commands) == 1
        for options, words in commands:
            if not words:
                continue
            directory = (cwd, options)
            action, args = words[0], words[1:]
            if "--dry-run" in args or "--help" in args:
                continue
            if action == "add" and cwd is not None and "-n" not in args:
                if any(a in (".", "-A", "-u", "--all", "--update") for a in args):
                    staged.add(directory)
            elif action == "commit":
                if (directory in staged or _commit_all(args)) and single and len(ids) == 1:
                    commits.add(ids[0])
                staged.discard(directory)
            elif action in ("reset", "switch", "checkout", "restore", "stash"):
                staged.discard(directory)
    return commits


def swept_files(prefixes: set[str], spec: str, missing: Sequence[str]) -> list[dict]:
    """Join a captured SHA to a unique commit in the PR, never to an arbitrary local ref."""
    if not prefixes or not spec or not missing:
        return []
    try:
        commit_range = validate_range(spec).replace("...", "..", 1)
    except ValueError:
        return []
    history = _git(["rev-list", f"--max-count={MAX_COMMITS + 1}", commit_range, "--"], None)
    if not history:
        return []
    commits = history.splitlines()
    if len(commits) > MAX_COMMITS:
        return []
    swept = []
    # Include each commit once even if two sessions captured different prefix lengths.
    broad = set()
    for prefix in prefixes:
        matches = [sha for sha in commits if sha.startswith(prefix)]
        if len(matches) == 1:
            broad.add(matches[0])
    for sha in sorted(broad):
        # A merge lists paths once per parent. The set below folds duplicate names.
        paths = _git(["diff-tree", "-m", "--root", "--no-commit-id", "--name-only", "-r", "-z", sha, "--"], None)
        if not paths:
            continue
        for path in set(paths.split("\0")).intersection(missing):
            swept.append({"commit": sha, "path": _display_path(path), "sensitive": is_sensitive_path(path)})
    return sorted(swept, key=lambda row: (not row["sensitive"], row["path"], row["commit"]))
