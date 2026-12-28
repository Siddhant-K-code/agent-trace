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
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import parse_qsl, unquote

from .installed_packages import _unwrap
from .masked_exit import _command_words, _skip_options, shell_script
from .shell_split import is_break, segment_words, split_tokens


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


def _path(value: str) -> str:
    """Return the path of a URL, or *value* when it is not one.

    ``urlsplit`` raises for some of the words that a command can have here.
    """
    if "://" in value:
        value = re.split("[?#]", value.partition("://")[2], maxsplit=1)[0].partition("/")[2]
    return value.strip("/")


def _repository(value: str, forge: str) -> str:
    """Return *value* as ``OWNER/NAME``, or "" when it is not a repository."""
    path = _path(value).removesuffix(".git")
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
    match = _PULL_PATH[forge].fullmatch(_path(word))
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
        elif word.startswith("-"):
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


def _tool(words: Sequence[str]) -> str:
    """Return ``gh`` or ``glab`` when the command is one of them, else ""."""
    name = words[0].rsplit("/", 1)[-1] if words else ""
    return name if name in ("gh", "glab") else ""


def _command_actions(words: Sequence[str], repository: str, body: str) -> list[ForgeAction]:
    """Return what a command submits. *repository* is its ``GH_REPO``."""
    tool = _tool(words)
    if not tool:
        return []
    if tool == "glab":
        repository = ""
    # ``gh pr --repo OWNER/NAME merge``
    group, pairs, read = _parse(words[1:], _REPO, 1)
    if group == ["api"]:
        return _api_actions("github" if tool == "gh" else "gitlab", words[1 + read:], repository, body)
    command, more, further = _parse(words[1 + read:], _REPO, 1)
    known = _COMMANDS.get((tool, *group, *command))
    if known is None:
        return []
    action, forge, options = known
    submitted = _pull_command(
        action, forge, words[1 + read + further:], options, dict([*pairs, *more]).get("--repo", repository),
    )
    return [submitted] if submitted else []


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
_JSON_EVENT = re.compile(r'"event"\s*:\s*"([A-Za-z_]*)"')
_JSON_AUTO = re.compile(r'"(?:merge_when_pipeline_succeeds|auto_merge)"\s*:\s*true\b')
# ``gh`` fills these in from ``GH_REPO``.
_PLACEHOLDERS = frozenset({"{owner}/{repo}", ":owner/:repo"})


def _approves(body: str) -> bool:
    """Whether each event in the text that holds a body is an approval."""
    return {match[1] for match in _JSON_EVENT.finditer(body)} == {"APPROVE"}


def _waits(fields: Mapping[str, Any]) -> bool:
    """Whether the fields of a GitLab merge make it wait for the pipeline."""
    return any(
        str(fields.get(name)).lower() in ("true", "1") for name in ("merge_when_pipeline_succeeds", "auto_merge")
    )


def _api_actions(forge: str, words: Sequence[str], repository: str, body: str) -> list[ForgeAction]:
    plain, pairs, _ = _parse(words, _API)
    options = dict(pairs)
    if not plain or "--help" in options:
        return []
    endpoint, _, query = plain[0].partition("?")
    fields = dict(parse_qsl(query)) if forge == "gitlab" else {}
    for name, value in pairs:
        if name in ("--field", "--raw-field"):
            key, _, text = value.partition("=")
            fields[key] = text
    if "--input" not in options:
        body = ""
    elif forge == "github":
        # ``gh`` puts the fields in the query then, where GitHub reads none of them.
        fields = {}
    path = re.sub(r"\Aapi/v[0-9]+/", "", _path(endpoint))
    if path in ("graphql", "api/graphql"):
        return _graphql_actions(fields, body) if forge == "github" else []
    sends = {"--field", "--raw-field", "--input"} & options.keys()
    method = options.get("--method", "POST" if sends else "GET").upper()
    for pattern, verb, action in _REST[forge]:
        match = pattern.fullmatch(path)
        if match is None or method != verb:
            continue
        if forge == "github" and action == "approve" and not (
            fields.get("event") == "APPROVE" or _approves(body)
        ):
            return []
        return [ForgeAction(
            action, forge,
            _repository(repository if match[1] in _PLACEHOLDERS else unquote(match[1]), forge),
            _number(match[2]),
            auto=forge == "gitlab" and action == "merge" and (_waits(fields) or bool(_JSON_AUTO.search(body))),
        )]
    return []


# A string or a comment in a GraphQL document, which can hold any other word. One
# that does not end is read to the end, so each character is read once.
_GRAPHQL_TEXT = re.compile(r'"""(?s:.*?)(?:"""|\Z)|"[^"\\\n]*(?:\\.[^"\\\n]*)*"?|#[^\n]*')
_GRAPHQL_ACTIONS = (
    (re.compile(r"\b(?:addPullRequestReview|submitPullRequestReview)\s*\("), ForgeAction("approve", "github")),
    (re.compile(r"\b(?:mergePullRequest|enqueuePullRequest)\s*\("), ForgeAction("merge", "github")),
    (re.compile(r"\benablePullRequestAutoMerge\s*\("), ForgeAction("merge", "github", auto=True)),
)
_GRAPHQL_EVENT = re.compile(r"\bevent\s*:\s*(?:([A-Z_]+)\b|\$(\w+))")


def _graphql_actions(fields: Mapping[str, str], body: str) -> list[ForgeAction]:
    """Return what the mutations of a document submit, in their order.

    A mutation names the pull request by a node ID, which does not give its number.
    """
    query = _GRAPHQL_TEXT.sub(" ", fields.get("query", "")) if "query" in fields else body
    if not re.search(r"\bmutation\b", query):
        return []
    found = [(match.start(), action) for pattern, action in _GRAPHQL_ACTIONS if (match := pattern.search(query))]
    events = {event[1] or fields.get(event[2]) for event in _GRAPHQL_EVENT.finditer(query)}
    if "query" in fields:
        # ``input: $input`` comes with ``-f input[event]=APPROVE``.
        events.update(value for name, value in fields.items() if name.endswith("[event]"))
        approves = "APPROVE" in events
    else:
        # The text can hold more than the body, so no other event may be in it.
        events.update(match[1] for match in _JSON_EVENT.finditer(body))
        approves = events - {None} == {"APPROVE"}
    return [
        action for _, action in sorted(found, key=lambda item: item[0]) if approves or action.action != "approve"
    ]


# ---------------------------------------------------------------------------
# Shell calls
# ---------------------------------------------------------------------------

# Commands that run the rest of the line, more than once or for each line of their
# input, with the options of each that take a value.
_REPEATERS = {
    "xargs": frozenset(
        "-I -n -L -P -d -E -s -a -J -R -S --max-args --max-procs --max-chars --delimiter --arg-file".split()
    ),
    "watch": frozenset({"-n", "--interval", "-q", "--equexit"}),
}
# More of them in a row are not followed, so a long line of them is read only so often.
_MAX_WRAPPERS = 8


def _run_command(words: list[str]) -> tuple[list[str], str]:
    """Return the command that a line runs in the end, and the ``GH_REPO`` set for it.

    That is without ``sudo``, ``timeout``, ``xargs`` and the like.
    """
    rest = words
    for _ in range(_MAX_WRAPPERS):
        start = rest
        rest = _command_words(_unwrap(rest)[1])
        if rest and rest[0] in _REPEATERS:
            rest = rest[_skip_options(rest, 1, _REPEATERS[rest[0]]):]
        if len(rest) == len(start):
            break
    repository = ""
    for word in words[:len(words) - len(rest)]:
        if word.startswith("GH_REPO="):
            repository = word.partition("=")[2]
    if "watch" in words[:-1] and len(rest) == 1:
        # ``watch 'gh pr merge 5'`` gives its words to a shell.
        rest = ["sh", "-c", rest[0]]
    return rest, repository


def run_scripts(command: str) -> Iterator[tuple[str, list[tuple[list[str], str]]]]:
    """Yield *command* and each script a shell in it runs, with the commands of each.

    A command is its words and the ``GH_REPO`` set for it.
    """
    commands = [_run_command(words) for words in segment_words(command)]
    yield command, commands
    for words, _ in commands:
        script = shell_script(words)
        if script is not None:
            yield from run_scripts(script)


def has_repeater(script: str) -> bool:
    """Whether ``xargs`` or ``watch`` is in *script*. Its exit status is not that of one run."""
    return any(_REPEATERS.keys() & words for words in segment_words(script))


def _has_body(words: Sequence[str]) -> bool:
    """Whether a command is a request whose body comes from a file or stdin."""
    return bool(_tool(words)) and any(word == "--input" or word.startswith("--input=") for word in words)


def _body_source(script: str) -> str:
    """Return the file that the one request of *script* reads its body from, or "-".

    That is also the file of ``--input - < r.json`` and ``cat r.json | gh api``.
    "-" is a heredoc, a here-string or what another command prints.
    """
    before: list[str] = []
    part: list[str] = []
    for token in [*split_tokens(script)[0], "\n"]:
        if not is_break(token):
            part.append(token)
            continue
        if any(_tool([word]) for word in part):
            for word, value in zip(part, [*part[1:], ""]):
                name, joined, rest = word.partition("=")
                if name != "--input":
                    continue
                source = rest if joined else value
                if source == "-" and "<" in part[:-1]:
                    source = part[part.index("<") + 1]
                elif source == "-" and before[:1] == ["cat"] and "<<" not in before:
                    source = before[-1]
                return source
        before = part if token in ("|", "|&") else []
        part = []
    return ""


def _body(script: str) -> str:
    """Return the part of *script* that can hold the body of its one request, or "".

    A file counts when the script names it before the request, as ``cat > r.json``
    does. Its text is then before the request too.
    """
    source = _body_source(script)
    if source == "-":
        return script
    if not source:
        return ""
    name = rf"(?<![\w./-])(?:\./)?{re.escape(source.removeprefix('./'))}(?![\w./-])"
    request = re.search(rf"(?:--input[=\s]\s*|<\s*|\bcat\s+)[\"']?{name}", script)
    if request is None or not re.search(name, script[:request.start()]):
        return ""
    return script[:request.start()]


_TOOL = re.compile(r"\b(?:gh|glab)\b")


def shell_actions(command: str) -> list[ForgeAction]:
    """Return each approval and merge that *command* submits, in order."""
    if not _TOOL.search(command):
        return []
    scripts = list(run_scripts(command))
    # With two requests it is not known which one a body belongs to.
    sources = [script for script, commands in scripts for words, _ in commands if _has_body(words)]
    body = _body(sources[0]) if len(sources) == 1 else ""
    return list(dict.fromkeys(
        action
        for _, commands in scripts
        for words, repository in commands
        for action in _command_actions(words, repository, body)
    ))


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


def _agreed(values: Iterable[str], read: Callable[[str], str]) -> str:
    """Return what all of *values* that are not empty name, as *read* gives it, or "".

    It is "" when one of them names nothing or two name different things. GitHub
    ignores the case of a repository, so names that differ only in case agree.
    """
    named = [read(value) for value in values if value]
    return named[0] if named and all(named) and len({name.lower() for name in named}) == 1 else ""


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
        owner, repo = _argument(arguments, "owner"), _argument(arguments, "repo")
        # Two spellings that differ do not say which pull request the call is for.
        repository = _agreed(
            (f"{owner}/{repo}" if owner or repo else "", _argument(arguments, "repository_full_name")),
            # OWNER/NAME: o/r/x is not HOST/OWNER/NAME here, as it can be after gh -R.
            lambda name: _repository(name, "github") if _path(name).count("/") == 1 else "",
        )
        number = _agreed((_argument(arguments, name) for name in ("pullNumber", "pull_number", "pr_number")), _number)
    return replace(
        action,
        repository=_repository(repository, action.forge),
        number=_number(number),
        auto=action.forge == "gitlab" and action.action == "merge" and _waits(arguments),
    )


__all__ = ["ForgeAction", "has_repeater", "mcp_action", "run_scripts", "shell_actions"]
