"""Read the approvals and merges of pull requests in a session's tool calls.

An agent with ``gh`` or an API token can approve or merge a pull request, and
the forge shows it as done by the owner of the token. :func:`shell_actions`
reads such commands from the text of a shell call, and :func:`mcp_action`
reads the call of a forge's MCP tool. ``review`` lists them in the Stewardship
finding as ``forge_actions``.

Only the kind of action, the repository and the number of the pull request are
returned, each when it has the form the forge gives it. The text of a review,
a branch name or a token in the command is not.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import unquote, urlsplit

from .installed_packages import run_commands, shell_scripts


@dataclass(frozen=True)
class ForgeAction:
    """One approval or merge of a pull request.

    ``action`` is ``approve`` or ``merge``, and ``forge`` is ``github`` or
    ``gitlab``. ``repository`` and ``number`` are "" when the call does not say
    them, as when ``gh pr merge`` takes the pull request of the current branch.
    ``auto`` is True for a merge that waits for the checks, and ``admin`` for
    one that skips the requirements of the branch.
    """

    action: str
    forge: str
    repository: str = ""
    number: str = ""
    auto: bool = False
    admin: bool = False


_NUMBER = re.compile(r"[1-9][0-9]{0,9}")
_REPOSITORY = {
    "github": re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}"),
    "gitlab": re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}(?:/[A-Za-z0-9_.-]{1,255}){1,20}"),
}
_PULL_PATH = {
    "github": re.compile(r"(?P<repository>[^/]+/[^/]+)/pull/(?P<number>[0-9]+)(?:/.*)?"),
    "gitlab": re.compile(r"(?P<repository>.+?)(?:/-)?/merge_requests/(?P<number>[0-9]+)(?:/.*)?"),
}


def _repository(value: str, forge: str) -> str:
    """Return *value* as ``OWNER/NAME``, or "" when it is not a repository."""
    path = urlsplit(value).path.strip("/") if "://" in value else value
    path = path.removesuffix(".git")
    if forge == "github" and path.count("/") == 2:
        # ``HOST/OWNER/NAME``
        path = path.partition("/")[2]
    return path if _REPOSITORY[forge].fullmatch(path) else ""


def _number(value: str) -> str:
    return value if _NUMBER.fullmatch(value) else ""


def _pull(word: str, forge: str) -> tuple[str, str]:
    """Return ``(repository, number)`` from the pull request a command names."""
    if "://" not in word:
        return "", _number(word.removeprefix("#" if forge == "github" else "!"))
    match = _PULL_PATH[forge].fullmatch(urlsplit(word).path.strip("/"))
    return (_repository(match["repository"], forge), _number(match["number"])) if match else ("", "")


# ---------------------------------------------------------------------------
# gh and glab
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Options:
    """The options of a command that matter here, with every one that takes a value.

    Each maps to its long name. An option that is in neither is a switch.
    """

    values: Mapping[str, str]
    switches: Mapping[str, str]


def _names(text: str) -> dict[str, str]:
    """Return ``{"-b": "--body", "--body": "--body"}`` for ``-b--body``."""
    names = {}
    for word in text.split():
        short, _, long = word.rpartition("--")
        names["--" + long] = "--" + long
        if short:
            names[short] = "--" + long
    return names


_REPO = _Options(_names("-R--repo"), {})
_GH_REVIEW = _Options(_names("-R--repo -b--body -F--body-file"), _names("-a--approve -h--help"))
_GH_MERGE = _Options(
    _names("-R--repo -b--body -F--body-file -t--subject -A--author-email --match-head-commit"),
    _names("--auto --admin --disable-auto -h--help"),
)
_GLAB_APPROVE = _Options(_names("-R--repo -s--sha"), _names("-h--help"))
_GLAB_MERGE = _Options(
    _names("-R--repo -m--message --sha --squash-message"),
    _names("--auto-merge --when-pipeline-succeeds -h--help"),
)
_API = _Options(
    _names(
        "-X--method -f--raw-field -F--field --input -H--header -q--jq -t--template -p--preview "
        "--cache --hostname --output"
    ),
    _names("-h--help"),
)
_OFF = frozenset({"0", "f", "false"})


def _parse(words: Sequence[str], options: _Options, plain_words: int = -1) -> tuple[list[str], list[tuple[str, str]], int]:
    """Return ``(plain words, (option, value) pairs, words read)``.

    Read as ``gh`` and ``glab`` do: ``--name VALUE``, ``--name=VALUE``, ``-nVALUE``
    and switches in one word, ``-ab VALUE``. Stops after *plain_words* plain
    words when that is not negative. A switch that is on has the value "".
    """
    plain: list[str] = []
    found: list[tuple[str, str]] = []
    index = 0
    while index < len(words) and len(plain) != plain_words:
        word = words[index]
        index += 1
        if word == "--":
            plain.extend(words[index:])
            index = len(words)
        elif word.startswith("--"):
            name, joined, value = word.partition("=")
            if name in options.values:
                if not joined:
                    value = words[index] if index < len(words) else ""
                    index += 1
                found.append((options.values[name], value))
            elif name in options.switches and value.lower() not in _OFF:
                found.append((options.switches[name], ""))
        elif word.startswith("-") and word != "-":
            for place, letter in enumerate(word[1:], start=2):
                name = "-" + letter
                if name in options.values:
                    value = word[place:].removeprefix("=")
                    if not value:
                        value = words[index] if index < len(words) else ""
                        index += 1
                    found.append((options.values[name], value))
                    break
                if name in options.switches:
                    found.append((options.switches[name], ""))
        else:
            plain.append(word)
    return plain, found, index


def _pull_command(
    action: str, forge: str, words: Sequence[str], options: _Options, repository: str,
) -> ForgeAction | None:
    plain, pairs, _ = _parse(words, options)
    found = dict(pairs)
    if "--help" in found or "--disable-auto" in found:
        return None
    if options is _GH_REVIEW and "--approve" not in found:
        return None
    named, number = _pull(plain[0], forge) if plain else ("", "")
    return ForgeAction(
        action, forge,
        named or _repository(found.get("--repo", repository), forge),
        number,
        auto=bool({"--auto", "--auto-merge", "--when-pipeline-succeeds"} & found.keys()),
        admin="--admin" in found,
    )


_COMMANDS = {
    ("gh", "pr", "review"): ("approve", "github", _GH_REVIEW),
    ("gh", "pr", "merge"): ("merge", "github", _GH_MERGE),
    ("glab", "mr", "approve"): ("approve", "gitlab", _GLAB_APPROVE),
    ("glab", "mr", "merge"): ("merge", "gitlab", _GLAB_MERGE),
    ("glab", "mr", "accept"): ("merge", "gitlab", _GLAB_MERGE),
}


def _command_action(words: Sequence[str], script: str) -> ForgeAction | None:
    tool = words[0].rsplit("/", 1)[-1] if words else ""
    if tool not in ("gh", "glab"):
        return None
    # ``gh pr --repo OWNER/NAME merge``
    group, pairs, read = _parse(words[1:], _REPO, 1)
    if group == ["api"]:
        return _api_action("github" if tool == "gh" else "gitlab", words[1 + read:], script)
    command, more, further = _parse(words[1 + read:], _REPO, 1)
    known = _COMMANDS.get((tool, *group, *command))
    if known is None:
        return None
    action, forge, options = known
    return _pull_command(
        action, forge, words[1 + read + further:], options, dict([*pairs, *more]).get("--repo", ""),
    )


# ---------------------------------------------------------------------------
# gh api and glab api
# ---------------------------------------------------------------------------

_REST = {
    "github": (
        (re.compile(r"repos/([^/]+/[^/]+)/pulls/([^/]+)/reviews(?:/[^/]+/events)?"), "POST", "approve"),
        (re.compile(r"repos/([^/]+/[^/]+)/pulls/([^/]+)/merge"), "PUT", "merge"),
    ),
    "gitlab": (
        (re.compile(r"projects/([^/]+)/merge_requests/([^/]+)/approve"), "POST", "approve"),
        (re.compile(r"projects/([^/]+)/merge_requests/([^/]+)/merge"), "PUT", "merge"),
    ),
}
_JSON_APPROVE = re.compile(r'"event"\s*:\s*"APPROVE"')


def _api_action(forge: str, words: Sequence[str], script: str) -> ForgeAction | None:
    plain, pairs, _ = _parse(words, _API)
    options = dict(pairs)
    if not plain or "--help" in options:
        return None
    fields: dict[str, str] = {}
    for name, value in pairs:
        if name in ("--field", "--raw-field"):
            key, _, text = value.partition("=")
            fields[key] = text
    # The request body of ``--input -`` is in the script when a heredoc holds it.
    body = script if "--input" in options else ""
    endpoint = plain[0]
    path = (urlsplit(endpoint).path if "://" in endpoint else endpoint.partition("?")[0]).strip("/")
    path = re.sub(r"\Aapi/v[0-9]+/", "", path)
    if path in ("graphql", "api/graphql"):
        return _graphql_action(fields, body) if forge == "github" else None
    method = options.get("--method", "POST" if fields or body else "GET").upper()
    for pattern, verb, action in _REST[forge]:
        match = pattern.fullmatch(path)
        if match is None or method != verb:
            continue
        if forge == "github" and action == "approve" and not (
            fields.get("event") == "APPROVE" or _JSON_APPROVE.search(body)
        ):
            return None
        return ForgeAction(action, forge, _repository(unquote(match[1]), forge), _number(match[2]))
    return None


# A string or a comment in a GraphQL document, which can hold any other word. One
# that does not end is read to the end, so each character is read once.
_GRAPHQL_TEXT = re.compile(r'"""(?s:.*?)(?:"""|\Z)|"[^"\\\n]*(?:\\.[^"\\\n]*)*"?|#[^\n]*')
_GRAPHQL_ACTIONS = (
    (re.compile(r"\b(?:addPullRequestReview|submitPullRequestReview)\s*\("), ForgeAction("approve", "github")),
    (re.compile(r"\b(?:mergePullRequest|enqueuePullRequest)\s*\("), ForgeAction("merge", "github")),
    (re.compile(r"\benablePullRequestAutoMerge\s*\("), ForgeAction("merge", "github", auto=True)),
)
_GRAPHQL_EVENT = re.compile(r"\bevent\s*:\s*(?:(APPROVE)\b|\$(\w+))")


def _graphql_action(fields: Mapping[str, str], body: str) -> ForgeAction | None:
    query = _GRAPHQL_TEXT.sub(" ", fields.get("query", "")) if "query" in fields else body
    if not re.search(r"\bmutation\b", query):
        return None
    for pattern, action in _GRAPHQL_ACTIONS:
        if not pattern.search(query):
            continue
        if action.action == "approve":
            event = _GRAPHQL_EVENT.search(query)
            given = event and (event[1] or fields.get(event[2]))
            # ``input: $input`` with ``-f input[event]=APPROVE``, or variables in a body.
            nested = any(name.endswith("[event]") and value == "APPROVE" for name, value in fields.items())
            if given != "APPROVE" and not nested and not _JSON_APPROVE.search(body):
                continue
        # A mutation names the pull request by a node ID, which does not give its number.
        return action
    return None


_TOOL = re.compile(r"\b(?:gh|glab)\b")


def shell_actions(command: str) -> list[ForgeAction]:
    """Return each approval and merge that *command* submits, in order."""
    found: list[ForgeAction] = []
    if not _TOOL.search(command):
        return found
    for script in shell_scripts(command):
        for words in run_commands(script):
            action = _command_action(words, script)
            if action is not None:
                found.append(action)
    return list(dict.fromkeys(found))


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------

# The tools of GitHub's MCP server, now and in earlier versions, and of the GitLab ones.
_MCP_TOOLS = {
    "pull_request_review_write": ForgeAction("approve", "github"),
    "create_pull_request_review": ForgeAction("approve", "github"),
    "create_and_submit_pull_request_review": ForgeAction("approve", "github"),
    "submit_pending_pull_request_review": ForgeAction("approve", "github"),
    "merge_pull_request": ForgeAction("merge", "github"),
    "approve_merge_request": ForgeAction("approve", "gitlab"),
    "merge_merge_request": ForgeAction("merge", "gitlab"),
}


def _argument(arguments: Mapping[str, Any], *names: str) -> str:
    for name in names:
        value = arguments.get(name)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            return str(value)
    return ""


def mcp_action(tool_name: str, arguments: Any) -> ForgeAction | None:
    """Return the approval or merge that a call of an MCP tool submits, or None.

    *tool_name* can have the server in front, as in ``mcp__github__merge_pull_request``.
    """
    action = _MCP_TOOLS.get(tool_name.rsplit("__", 1)[-1].lower())
    if action is None or not isinstance(arguments, Mapping):
        return None
    if action.forge == "gitlab":
        repository = unquote(_argument(arguments, "project_id", "projectId"))
        number = _argument(arguments, "merge_request_iid", "mergeRequestIid")
    else:
        if action.action == "approve" and _argument(arguments, "event").upper() != "APPROVE":
            return None
        repository = f"{_argument(arguments, 'owner')}/{_argument(arguments, 'repo')}"
        number = _argument(arguments, "pullNumber", "pull_number")
    return replace(action, repository=_repository(repository, action.forge), number=_number(number))


__all__ = ["ForgeAction", "mcp_action", "shell_actions"]
