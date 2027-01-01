"""Find the destructive commands a session ran, and the step before each.

``terraform destroy`` or a ``DROP DATABASE`` in a trace is easy to miss among
hundreds of calls. :func:`destructive_actions` reads the text of one command and
returns the rules it matches. :class:`DestructiveTracker` joins them with the
calls before: an earlier call to the same program that failed because it asked
for confirmation, and a read of a credential file or a search for a token.
``audit`` and ``review`` report what it finds, and ``watch`` warns about it.

Only the words of the commands are read, so ``echo "terraform destroy"`` is not
one, and neither is what a script file, a ``make`` target or an API call does. A
finding holds rule names, event IDs and counts, never text from the command or
a credential. Nothing here stops a command.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .capture_settings import json_section, read_config
from .event_data import event_arguments, event_id_of, parent_id_of, str_field
from .masked_exit import _command_words, _substitution_bodies, call_command
from .models import EventType, TraceEvent
from .network_activity import (
    _ENV_ASSIGN_RE,
    _GREP_SPEC,
    DEFAULT_SENSITIVE_READ_WINDOW,
    _classify_sensitive_path,
    _consume_body_match,
    _extract_segments_from_tokens,
    _scan_options,
    _shell_read_files,
    _tool_call_read_paths,
    _unwrap_command,
)
from .session_outcome import tool_result_status
from .session_paths import runs_command
from .shell_split import _lex, heredoc_bodies
from .tickets import yaml_string_list

# A credential read or a question counts as the step before a command when at
# most this many calls lie between, as for the network check.
WINDOW = DEFAULT_SENSITIVE_READ_WINDOW
MAX_MARKERS = 50
MAX_MARKER_CHARS = 200
_MAX_DEPTH = 4


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# ---------------------------------------------------------------------------
# The simple commands in a shell command
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DestructiveAction:
    """One rule that a command matches.

    ``program`` is the command's name. ``forced`` is True when the command
    also skips the confirmation the program would ask for.
    """

    rule: str
    program: str
    forced: bool = False


@dataclass(frozen=True)
class _Command:
    """One simple command without its wrappers.

    ``stdin`` is its input when the text shows it, and ``files`` the files
    given with ``<``. ``answered`` is True when ``yes`` is piped into it.
    """

    name: str
    args: list[str]
    stdin: str = ""
    files: tuple[str, ...] = ()
    answered: bool = False


# A drive root such as ``C:\``, whose backslash a POSIX shell reads as an escape.
_DRIVE_ROOT = re.compile(r"(?<![\w/\\])([A-Za-z]):\\+(?=[\s;|&\"'*]|$)")
# Stands for a heredoc's text in the words of a command.
_STDIN_MARK = "\ue001"
# Put before a quoted ``~``, which a shell does not expand: ``rm -rf '~'``
# removes a folder of that name. The words of a command have no quotes left.
_LITERAL_MARK = "\ue002"
_QUOTED_TILDE = re.compile(r"""(?<!\S)(["'])(?=~[/.*]*\1(?!\1)(?:[\s;|&)/"'`]|$))""")
_SHELLS = _words("sh bash zsh dash ksh")
_PRINTERS = _words("echo printf")
# Package managers that run a local program: ``yarn prisma``, ``pnpm dlx prisma``.
_RUNNERS = _words("yarn pnpm bun npm")
_RUNNER_COMMANDS = _words("dlx exec x run")
_RUNNER_VALUES = _words("-F --filter -C --dir --prefix -w --workspace --cwd -p --package")
# Tools that run what follows ``--`` with secrets or a tool version set.
_ENVIRONMENT_TOOLS = _words("dotenv doppler op aws-vault infisical chamber mise")


def _with_stdin(command: str) -> tuple[list[str], list[str]]:
    """Return the tokens, with each heredoc and here-string as a ``<`` redirect.

    The word after the ``<`` is a mark and the index of its text in the second
    list.
    """
    tokens = _lex(command)[0]
    bodies = heredoc_bodies(command.replace("\r\n", "\n"))
    # ``$((1<<2))`` is no heredoc. Without a body for each, none is matched.
    if tokens.count("<<") != len(bodies):
        bodies = []
    texts: list[str] = []
    result: list[str] = []
    heredocs = iter(bodies)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        text = None
        if index + 1 < len(tokens):
            if token == "<<<":
                text = tokens[index + 1]
            elif token == "<<":
                text = next(heredocs, None)
        if text is None:
            result.append(token)
            index += 1
        else:
            result.extend(("<", f"{_STDIN_MARK}{len(texts)}"))
            texts.append(text)
            index += 2
    return result, texts


def _after_options(args: Sequence[str], values: str) -> list[str]:
    """Return *args* from the first word that is no option. *values* are the options that take one."""
    names = values.split()
    parsed = _scan_options(
        ["", *args], stop_at_positional=True,
        short_values="".join(name[1] for name in names if len(name) == 2), long_values=frozenset(names),
    )
    return list(args[parsed.rest_index - 1:])


def _inner_command(name: str, args: list[str]) -> list[str]:
    """Return the words that ``docker exec``, ``pnpm exec`` or ``xargs`` runs, or []."""
    if name in _RUNNERS:
        rest = _after_options(args, " ".join(_RUNNER_VALUES))
        if name == "yarn" and rest[:1] == ["workspace"]:
            rest = rest[2:]
        if rest[:1] and rest[0] in _RUNNER_COMMANDS:
            rest = _after_options(rest[1:], " ".join(_RUNNER_VALUES))
        return rest
    if name in ("kubectl", "oc"):
        return args[args.index("--") + 1:] if "exec" in args and "--" in args else []
    if name in _ENVIRONMENT_TOOLS:
        return args[args.index("--") + 1:] if "--" in args else []
    if name in ("docker", "podman", "docker-compose"):
        options = "-c --context -H --host -l --log-level --config -f --file -p --project-name --profile --env-file"
        rest = _after_options(args, options)
        if rest[:1] in (["compose"], ["container"]):
            rest = _after_options(rest[1:], options)
        if rest[:1] == ["exec"]:
            return _after_options(rest[1:], "-e --env --env-file -u --user -w --workdir --detach-keys --index")[1:]
    if name == "xargs":
        return _after_options(
            args, "-n -P -I -L -s -d -E -a --max-args --max-procs --max-lines --max-chars --delimiter --arg-file",
        )
    return _after_options(args, "-u -C") if name == "doas" else []


def _inner_script(name: str, args: list[str], stdin: str) -> str:
    """Return the script that a shell, ``eval``, ``su -c`` or ``ssh`` runs, or ""."""
    if name == "ssh":
        return _ssh_command(args) or stdin
    if name == "eval":
        return " ".join(args)
    flag = {"cmd": r"/[ck]", "powershell": r"-c(?:ommand)?", "pwsh": r"-c(?:ommand)?", "su": r"-c|--command"}.get(name)
    if flag:
        for index, arg in enumerate(args):
            if re.fullmatch(flag, arg, re.IGNORECASE):
                return " ".join(args[index + 1:] if name != "su" else args[index + 1:index + 2])
        return ""
    if name not in _SHELLS:
        return ""
    index = 0
    while index < len(args) and args[index][:1] in ("-", "+"):
        if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", args[index]):
            return "".join(args[index + 1:index + 2])
        # ``-euo pipefail``: the option after a cluster that ends in ``o``.
        index += 2 if re.fullmatch(r"[-+][A-Za-z]*o", args[index]) else 1
    return "" if index < len(args) else stdin


def _ssh_command(args: list[str]) -> str:
    def after_options(words: list[str]) -> list[str]:
        parsed = _scan_options(["ssh", *words], short_values="BbcDEeFIiJLlmoOpPQRSwW", stop_at_positional=True)
        return words[parsed.rest_index - 1:]

    rest = after_options(args)
    command = rest[1:]
    # ssh also reads options after the host, unless a ``--`` came before it.
    if "--" not in args[:len(args) - len(rest)]:
        command = after_options(command)
    return " ".join(command)


def _program(word: str) -> str:
    """Return the name of a command: ``prisma`` for ``prisma@6`` or ``node_modules/.bin/prisma``."""
    return re.split(r"[/\\]", word)[-1].partition("@")[0].lower().removesuffix(".exe")


def _unwrapped(words: Sequence[str]) -> list[str]:
    """Return the words of a command without its wrappers, such as ``sudo`` and ``env A=1``."""
    rest = _command_words(_unwrap_command(words)[1])
    # ``env $(cat .env | xargs) CMD``: the substitution gives ``NAME=VALUE`` words.
    if not any(_program(word) == "env" for word in words[:len(words) - len(rest)]):
        return rest
    index = 0
    while index < len(rest) and (
        rest[index].startswith("$(") and rest[index].endswith(")") or _ENV_ASSIGN_RE.match(rest[index])
    ):
        index += 1
    return _command_words(_unwrap_command(rest[index:])[1]) if index else rest


def _simple_command(given: _Command, depth: int) -> Iterator[_Command]:
    """Yield the command that the words in ``given.args`` run, or those of the script they run."""
    words = _unwrapped(given.args)
    if not words or depth > _MAX_DEPTH:
        return
    command = replace(given, name=_program(words[0]), args=list(words[1:]))
    script = _inner_script(command.name, command.args, command.stdin)
    inner = _inner_command(command.name, command.args)
    if script:
        yield from _commands(script, depth + 1)
    elif inner:
        yield from _simple_command(replace(command, args=inner), depth + 1)
    else:
        yield command


def _commands(command: str, depth: int = 0) -> Iterator[_Command]:
    """Yield each simple command in *command*, also inside groups and scripts.

    They come in the order they run in, a ``$(...)`` before its command.
    """
    if depth > _MAX_DEPTH:
        return
    command = _DRIVE_ROOT.sub(r"\1:/", command.replace(_STDIN_MARK, "").replace(_LITERAL_MARK, ""))
    command = _QUOTED_TILDE.sub(rf"\1{_LITERAL_MARK}", command)
    tokens, texts = _with_stdin(command)
    bodies = _substitution_bodies(command) if "$(" in command or "`" in command else []
    yield from _token_commands(tokens, texts, bodies, depth)
    for body in bodies:
        yield from _commands(body, depth + 1)


def _token_commands(
    tokens: Sequence[str], texts: Sequence[str], bodies: list[str], depth: int,
) -> Iterator[_Command]:
    """Yield the commands in *tokens*, and take the quoted ``$(...)`` in them out of *bodies*."""
    piped = ""
    answered = False
    for segment in _extract_segments_from_tokens(tokens):
        if depth < _MAX_DEPTH:
            for inner in segment.substitutions:
                yield from _token_commands(inner, texts, bodies, depth + 1)
        text = " ".join(segment.words) if bodies else ""
        for body in list(bodies):
            rest = _consume_body_match(body, text)
            if rest is not None:
                text = rest
                bodies.remove(body)
                yield from _commands(body, depth + 1)
        given = [
            texts[int(word[1:])] for word in segment.input_redirects if word.startswith(_STDIN_MARK)
        ]
        stdin = "\n".join(given) if given else piped if segment.piped_in else ""
        files = tuple(word for word in segment.input_redirects if not word.startswith(_STDIN_MARK))
        found = list(_simple_command(
            _Command("", segment.words, stdin, files, answered and segment.piped_in), depth,
        ))
        yield from found
        # What this command prints, when the text shows it, is the input of the
        # next one in the pipe.
        last = found[-1] if found else None
        piped = ""
        if last is not None and last.name in _PRINTERS:
            # ``printf '%s\\n' TEXT``: each word of printf is a text of its own.
            piped = (" " if last.name == "echo" else ";\n").join(
                arg for arg in last.args if not arg.startswith("-")
            ).replace("\\n", "\n")
        elif last is not None and last.name in ("cat", "tee"):
            piped = last.stdin
        answered = last is not None and (last.name == "yes" or piped.strip().lower() in ("y", "yes"))


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def _plain(args: Sequence[str], values: frozenset[str] = frozenset()) -> list[str]:
    """Return the words that are not options. *values* are the options whose value is the next word."""
    plain: list[str] = []
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
        elif arg == "--":
            return plain + list(args[index + 1:])
        elif arg.startswith("-") and arg != "-":
            skip = arg in values
        else:
            plain.append(arg)
    return plain


def _path(args: Sequence[str], values: frozenset[str]) -> list[str]:
    """Return the command words of a cloud CLI, such as ``rds delete-db-instance``.

    An option that is not in *values* ends them, since its value can be any word.
    """
    path: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif not arg.startswith("-"):
            path.append(arg)
        elif arg in values:
            skip = True
        elif path and "=" not in arg:
            break
    return path


def _flag(args: Iterable[str], *names: str) -> bool:
    """Return True when one of the switches *names* is on."""
    for arg in args:
        name, joined, value = arg.partition("=")
        if name in names and not (joined and value.lower() in ("false", "none", "0")):
            return True
    return False


def _terraform(command: _Command) -> Iterator[str]:
    plain = _plain(command.args, _words("-var -var-file -target --working-dir --terragrunt-working-dir"))
    while plain[:1] in (["run-all"], ["run"]):
        plain = plain[1:]
    if _flag(command.args, "-help", "-h"):
        return
    if plain[:1] == ["destroy"] or plain[:1] == ["apply"] and _flag(command.args, "-destroy", "--destroy"):
        yield "terraform_destroy"
    elif plain[:1] == ["apply"] and _flag(command.args, "-auto-approve", "--auto-approve"):
        yield "terraform_apply_auto_approve"


_KUBECTL_VALUES = _words(
    "-n --namespace --context --cluster --kubeconfig -s --server --user --token --as --as-group"
    " --request-timeout -l --selector -f --filename -k --kustomize --field-selector -o --output"
    " --grace-period --timeout --cache-dir --certificate-authority --client-key --client-certificate -v"
)
_KUBECTL_KINDS = _words(
    "ns namespace namespaces pv persistentvolume persistentvolumes"
    " pvc persistentvolumeclaim persistentvolumeclaims"
)


def _kubectl(command: _Command) -> Iterator[str]:
    plain = _plain(command.args, _KUBECTL_VALUES)
    if plain[:1] != ["delete"]:
        return
    # ``delete pvc,svc NAME`` or ``delete pvc/NAME ns/NAME``
    named = [word.partition("/")[0] for word in plain[1:] if "/" in word]
    kinds = named or [kind for word in plain[1:2] for kind in word.split(",")]
    if any(kind.lower().partition(".")[0] in _KUBECTL_KINDS for kind in kinds):
        yield "kubectl_delete"


def _helm(command: _Command) -> Iterator[str]:
    if _flag(command.args, "-h"):
        return
    values = _words("-n --namespace --kube-context --kubeconfig --kube-apiserver --kube-token")
    if _plain(command.args, values)[:1] in (["uninstall"], ["delete"], ["del"], ["un"]):
        yield "helm_uninstall"


def _drizzle(command: _Command) -> Iterator[str]:
    plain = _plain(command.args)
    if plain and plain[0].partition(":")[0] == "push" and _flag(command.args, "--force"):
        yield "drizzle_push_force"


def _prisma(command: _Command) -> Iterator[str]:
    plain = _plain(command.args, _words("--schema --config"))
    if plain[:2] == ["migrate", "reset"] or plain[:2] == ["db", "push"] and _flag(command.args, "--force-reset"):
        yield "prisma_reset"


_HOME = r"(?:~|\$HOME|\$\{HOME(?::\?[^}]*)?\}|\$env:USERPROFILE|%USERPROFILE%|/(?:home|Users)(?:/[^/]+)?|/root)"
_ROOT = re.compile(rf"(?:{_HOME}|[A-Za-z]:|/mnt/[a-z])?(?:/(?:\.\*|\.|\*)?)*", re.IGNORECASE)


def _rm(command: _Command) -> Iterator[str]:
    options = [arg for arg in command.args if arg.startswith("-")]
    if command.name in ("rd", "rmdir"):
        recursive = any(arg.lower() == "/s" for arg in command.args)
    else:
        recursive = any(
            arg.lower() in ("--recursive", "-recurse") or re.fullmatch(r"-[dfiIPvWx]*[rR][dfiIPrRvWx]*", arg)
            for arg in options
        )
    targets = command.args
    if command.name != "rm":
        # PowerShell expands a quoted ``~`` too.
        targets = [target.replace(_LITERAL_MARK, "") for target in targets]
    if recursive and any(
        target and not target.startswith("-") and _ROOT.fullmatch(target.replace("\\", "/"))
        for target in targets
    ):
        yield "rm_home_or_root"


_DEFAULT_BRANCHES = ("main", "master")


def _git(command: _Command) -> Iterator[str]:
    parsed = _scan_options(
        ["git", *command.args], short_values="Cc", stop_at_positional=True,
        long_values=_words("--git-dir --work-tree --namespace --exec-path --config-env"),
    )
    args = command.args[parsed.rest_index - 1:]
    if args[:1] != ["push"]:
        return
    parsed = _scan_options(
        args, short_values="o", long_values=_words("--repo --receive-pack --exec --push-option"),
    )
    if parsed.seen & {"-n", "-d", "--delete"}:
        return
    forced = bool(parsed.seen & {"-f", "--force", "--force-with-lease"})
    if "--mirror" in parsed.seen or forced and parsed.seen & {"--all", "--branches"}:
        yield "git_force_push_default_branch"
        return
    refspecs = parsed.positionals if "--repo" in parsed.seen else parsed.positionals[1:]
    for refspec in refspecs:
        target = refspec.removeprefix("+").rpartition(":")[2].removeprefix("refs/heads/")
        if target in _DEFAULT_BRANCHES and (forced or refspec.startswith("+")):
            yield "git_force_push_default_branch"
            return


_AWS_DELETES = re.compile(r"(?:batch-)?(?:delete|terminate|purge)-|schedule-key-deletion$")
_AWS_VALUES = _words(
    "--region --profile --output --endpoint-url --query --color --ca-bundle --cli-read-timeout"
    " --cli-connect-timeout --cli-binary-format"
)
_GCLOUD_VALUES = _words("--project --account --configuration --format --verbosity --zone --region --location")
_AZ_VALUES = _words("--subscription --output -o --query")
_DOCTL_VALUES = _words("-t --access-token -c --config --context -o --output -u --api-url")
_FLY_VALUES = _words("-a --app -t --access-token -c --config")


# After one of these, a later word is a name or text: ``az group show delete``.
_OTHER_VERBS = _words(
    "describe list show read get logs log run ssh exec console publish create update set add deploy"
)


def _has_verb(path: Sequence[str], *verbs: str) -> bool:
    """Return True when a command word is one of *verbs*, such as ``delete`` or ``delete-batch``."""
    for word in path:
        if word in _OTHER_VERBS:
            return False
        if word in verbs or word.startswith(tuple(f"{verb}-" for verb in verbs)):
            return True
    return False


def _cloud(command: _Command) -> Iterator[str]:
    name, args = command.name, command.args
    found = False
    if name == "aws":
        # A switch such as ``--no-cli-pager`` can come before the service.
        path = _path([arg for arg in args if not arg.startswith("--no-") and arg != "--debug"], _AWS_VALUES)
        action = path[1] if len(path) > 1 else ""
        found = bool(_AWS_DELETES.match(action)) or path[:1] == ["s3"] and (
            action == "rb" or action == "rm" and _flag(args, "--recursive")
        )
        found = found and not _flag(args, "--dryrun", "--generate-cli-skeleton") and "help" not in path
    elif name == "gcloud":
        path = _path([arg for arg in args if arg not in ("-q", "--quiet")], _GCLOUD_VALUES)
        found = _has_verb(path[1:], "delete") or path[:2] == ["storage", "rm"] and _flag(args, "-r", "-R", "--recursive")
    elif name == "gsutil":
        plain = _plain(args, _words("-o -h"))
        found = plain[:1] == ["rb"] or plain[:1] == ["rm"] and _flag(args, "-r", "-R")
    elif name == "bq":
        found = _plain(args, _words("--project_id --location"))[:1] == ["rm"]
    elif name == "az":
        found = _has_verb(_path(args, _AZ_VALUES)[1:], "delete", "purge")
    elif name == "doctl":
        found = _has_verb(_path(args, _DOCTL_VALUES)[1:], "delete")
    elif name in ("fly", "flyctl"):
        found = _has_verb(_path(args, _FLY_VALUES), "destroy")
    elif name == "heroku":
        plain = _plain(args, _words("-a --app -r --remote"))
        found = bool(plain) and bool(re.fullmatch(r"pg:reset|(?:[a-z:]+:)?(?:destroy|delete)", plain[0]))
    elif name in ("railway", "wrangler"):
        found = _has_verb(_path(args, _words("-c --config -e --env"))[:3], "delete")
    elif name == "turso":
        found = _has_verb(_path(args, frozenset()), "destroy")
    if found:
        yield "cloud_delete"


_SQL_IGNORED = re.compile(r"--[^\n]*|/\*.*?(?:\*/|\Z)|'(?:[^']|'')*'", re.DOTALL)
_SQL_RULES = (
    ("sql_drop_database", re.compile(r"DROP\s+(?:DATABASE|SCHEMA)\b", re.IGNORECASE)),
    ("sql_drop_table", re.compile(r"DROP\s+TABLE\b", re.IGNORECASE)),
    ("sql_truncate", re.compile(r"TRUNCATE\s+\S", re.IGNORECASE)),
    ("sql_delete_without_where", re.compile(
        r"(?:WITH\b.*?\)\s*)?DELETE\s+FROM\b(?!.*\bWHERE\b)", re.IGNORECASE | re.DOTALL,
    )),
)
_SQL_END = re.compile(r";|^[ \t]*GO[ \t]*$", re.IGNORECASE | re.MULTILINE)
# A line that a client reads without a ``;``: ``\c shop``, ``.mode csv``, ``use shop``, ``# note``.
_SQL_CLIENT_LINE = re.compile(r"\s*(?:[\\.#]|use\s|$)", re.IGNORECASE)
# ``-cDROP TABLE x`` or ``--command=DROP TABLE x``
_SQL_OPTION = re.compile(r"--[\w-]+=|-[A-Za-z]")


def _sql(command: _Command) -> Iterator[str]:
    for text in (*command.args, command.stdin):
        option = _SQL_OPTION.match(text)
        for statement in _SQL_END.split(_SQL_IGNORED.sub(" ", text[option.end():] if option else text)):
            lines = statement.splitlines()
            start = next((n for n, line in enumerate(lines) if not _SQL_CLIENT_LINE.match(line)), len(lines))
            statement = "\n".join(lines[start:]).strip()
            yield from (rule for rule, pattern in _SQL_RULES if pattern.match(statement))


def _drop_tool(command: _Command) -> Iterator[str]:
    if command.name == "dropdb" or _plain(command.args, _words("-h -u -P --host --user --port"))[:1] == ["drop"]:
        yield "sql_drop_database"


_READERS: dict[str, Callable[[_Command], Iterator[str]]] = {
    **dict.fromkeys(("terraform", "tofu", "terragrunt"), _terraform),
    **dict.fromkeys(("kubectl", "oc"), _kubectl),
    "helm": _helm,
    "drizzle-kit": _drizzle,
    "prisma": _prisma,
    **dict.fromkeys(("rm", "remove-item", "ri", "rd", "rmdir"), _rm),
    "git": _git,
    **dict.fromkeys(
        ("aws", "gcloud", "gsutil", "bq", "az", "doctl", "fly", "flyctl", "heroku", "railway", "wrangler", "turso"), _cloud,
    ),
    **dict.fromkeys(("dropdb", "mysqladmin"), _drop_tool),
    **dict.fromkeys(
        ("psql", "pgcli", "cockroach", "mysql", "mariadb", "mycli", "sqlite3", "duckdb", "sqlcmd",
         "clickhouse-client", "clickhouse", "snowsql"), _sql,
    ),
}
# ``bq rm`` deletes a dataset, ``bq query "DROP TABLE x"`` a table.
_SQL_AND_CLOUD = ("bq", "wrangler", "turso")
_FORCE = ("--force", "-y", "--yes", "-auto-approve", "--auto-approve")
_PROGRAM_FORCE = {
    "prisma": ("-f", "--force-reset"), "gcloud": ("-q", "--quiet"), "bq": ("-f",), "railway": ("-y",),
    "remove-item": ("-force", "-Force"), "heroku": ("--confirm", "-c"), "git": ("-f",),
}


def _actions(command: _Command) -> Iterator[DestructiveAction]:
    reader = _READERS.get(command.name)
    if reader is None or _flag(command.args, "--help", "--version", "--dry-run"):
        return
    rules = list(reader(command))
    if command.name in _SQL_AND_CLOUD:
        rules.extend(_sql(command))
    forced = command.answered or _flag(command.args, *_FORCE, *_PROGRAM_FORCE.get(command.name, ()))
    for rule in rules:
        yield DestructiveAction(rule, command.name, forced)


def destructive_actions(command: str) -> list[DestructiveAction]:
    """Return each rule that the text of a shell command matches, in order.

    The text can also be a whole shell script. The rules are listed in
    docs/review.md. A dry run matches none.
    """
    return list(dict.fromkeys(
        action for simple in _commands(command) for action in _actions(simple)
    ))


# ---------------------------------------------------------------------------
# Production markers
# ---------------------------------------------------------------------------

_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_INLINE_SECTION = re.compile(r"^destructive[ \t]*:[ \t]+[^#\s]", re.MULTILINE)


def load_production_markers(root: str | Path) -> tuple[str, ...]:
    """Return ``destructive.production_markers`` of the config file in *root*.

    A list or a marker that cannot be used is left out, with a line on stderr
    that does not show it.
    """
    config = read_config(root)
    if config is None:
        return ()
    name, text, is_json = config
    if is_json:
        value = json_section(text, "destructive").get("production_markers")
    else:
        value = yaml_string_list(text, "destructive", "production_markers")
        if value is None and _INLINE_SECTION.search(text):
            # ``destructive: {...}`` on one line is not read.
            value = False
    if value is None:
        return ()
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        sys.stderr.write(
            f"agent-strace: destructive.production_markers in {name} must be a list of names, "
            "each on a line of its own\n"
        )
        return ()
    # ``$NAME`` and ``${NAME}`` stand for the variable's name.
    names = [re.sub(r"^\$\{?|\}$", "", item.strip()) for item in items]
    markers = [item for item in names if item.strip("*.") and len(item) <= MAX_MARKER_CHARS and (
        "*" not in item or _NAME.fullmatch(item.replace("*", "x"))
    )]
    used = tuple(dict.fromkeys(markers))[:MAX_MARKERS]
    if len(used) < len(set(items)):
        sys.stderr.write(
            f"agent-strace: destructive.production_markers in {name}: used {len(used)} of {len(set(items))}; "
            f"a marker has 1 to {MAX_MARKER_CHARS} characters, * stands only for part of a name, "
            f"and the first {MAX_MARKERS} count\n"
        )
    return used


def _glob_matches(parts: Sequence[str], name: str) -> bool:
    """Return True when *name* has *parts* in order, from its start to its end.

    Each part is searched once, so a long name takes linear time.
    """
    first, *middle, last = parts
    if len(name) < len(first) + len(last) or not (name.startswith(first) and name.endswith(last)):
        return False
    position, end = len(first), len(name) - len(last)
    for part in middle:
        found = name.find(part, position, end)
        if found < 0:
            return False
        position = found + len(part)
    return True


def _names_marker(text: str, markers: Iterable[str]) -> bool:
    """Return True when *text* has a whole name that is one of *markers*."""
    text = text.lower()
    names = {name.rstrip(".") for name in _NAME.findall(text)}
    for marker in markers:
        marker = marker.lower()
        if "*" in marker:
            parts = re.split(r"\*+", marker)
            if any(_glob_matches(parts, name) for name in names):
                return True
        elif _NAME.fullmatch(marker):
            if marker.rstrip(".") in names:
                return True
        elif marker in text:
            # Not one name, such as an ARN.
            return True
    return False


# ---------------------------------------------------------------------------
# The steps before a destructive command
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Step:
    """An earlier event. ``calls_before`` is 1 for the call right before, 0 for the same call."""

    event_index: int
    event_id: str
    calls_before: int


@dataclass(frozen=True)
class DestructiveCommand:
    """One rule that a shell call of the session matched.

    ``severity`` is ``high`` when the call names a production marker, else
    ``medium``. ``previous`` is the call right before. ``asked`` is an earlier
    call to the same program that failed because it asked for confirmation,
    when this one skips the question. ``credential`` is a read of a credential
    file or a search for a token. Indexes are 0-based positions in the event
    list.
    """

    rule: str
    severity: str
    event_index: int
    event_id: str
    previous: Step | None = None
    asked: Step | None = None
    credential: Step | None = None

    def steps(self) -> list[tuple[str, Step]]:
        """Return the steps to show: what each was, and the step."""
        found = [
            (label, step) for label, step in (
                ("skips the confirmation asked for in", self.asked),
                ("after a credential read or token search in", self.credential),
            ) if step is not None
        ]
        if not found and self.previous is not None:
            found.append(("after", self.previous))
        return found


_ASKED = re.compile(
    r"\[y(?:es)?/n(?:o)?\]|\(y(?:es)?/n(?:o)?\)|\byes/no\b|\bare you sure\b"
    r"|\bdo you (?:really )?(?:want|wish) to\b|\bnon-?interactive\b"
    r"|\binteractive (?:prompts?|terminal|mode|shell|environment|tty)\b"
    r"|\basking for approval\b|\bcannot prompt\b|\bprompt(?:ed|ing)? for confirmation\b|\bonly 'yes' will be accepted\b"
    r"|\b(?:requires?|needs?|without|missing) (?:a )?(?:confirmation|tty|--yes|-y)\b"
    r"|\b(?:use|pass|add|with|specify) (?:the )?(?:--yes|-y|-auto-approve|--auto-approve)\b",
    re.IGNORECASE,
)
_RESULT_TEXT_KEYS = ("error", "result", "content", "output", "message", "stderr", "stdout")

_SECRET_NAME = re.compile(
    r"(?<![A-Za-z])(?:tokens?|secrets?|passwords?|passwd|credentials?|(?:api|access|private)[_-]?keys?)(?![A-Za-z])",
    re.IGNORECASE,
)
# ``apiToken``, where a letter comes before the word.
_SECRET_CAMEL = re.compile(r"[a-z](?:Token|Secret|Password|Credential|ApiKey|AccessKey)s?(?![a-z])")
_REGEX_ESCAPE = re.compile(r"\\[A-Za-z]")
# ``api[_-]?key``
_REGEX_JOINER = re.compile(r"\[[-_. ]+\][?*]?|[_.-]\?|\.\*")
_GREPS = _words("grep egrep fgrep rg ag ack")
_SEARCH_TOOLS = _words("grep ripgrep grep_search search_file_content glob")


def _names_secret(pattern: object) -> bool:
    if not isinstance(pattern, str):
        return False
    text = _REGEX_JOINER.sub("_", _REGEX_ESCAPE.sub(" ", pattern))
    return bool(_SECRET_NAME.search(text) or _SECRET_CAMEL.search(text))


def _searches_for_token(command: _Command) -> bool:
    name, args = command.name, command.args
    if name == "git" and args[:1] == ["grep"]:
        name, args = "grep", args[1:]
    if name in _GREPS:
        parsed = _scan_options(
            ["grep", *args], short_values=_GREP_SPEC.short_values, long_values=_GREP_SPEC.long_values,
        )
        given = [value for option, value in parsed.options if option in ("-e", "--regexp")]
        return any(map(_names_secret, given or parsed.positionals[:1]))
    if name == "find":
        return any(
            _names_secret(value) for option, value in zip(args, args[1:])
            if option in ("-name", "-iname", "-path", "-ipath", "-regex", "-iregex")
        )
    if name == "printenv":
        return any(map(_names_secret, args))
    return (name, *args[:2]) == ("gh", "auth", "token") or name == "security" and args[:1] in (
        ["find-generic-password"], ["find-internet-password"],
    )


def _reads_secret(command: _Command) -> bool:
    files = (*command.files, *_shell_read_files([command.name, *command.args]))
    return any(map(_classify_sensitive_path, files)) or _searches_for_token(command)


@dataclass
class _ProgramCall:
    """The latest call to a program, and whether it failed with a question."""

    call: int
    event_index: int
    event_id: str
    asked: bool = False


@dataclass
class DestructiveTracker:
    """Finds the destructive commands in the events of one session, one event at a time."""

    markers: Sequence[str] = ()
    _calls: int = 0
    _previous: tuple[int, int, str] | None = None
    _credential: tuple[int, int, str] | None = None
    _programs: dict[str, _ProgramCall] = field(default_factory=dict)
    # The last program of each call that has no result yet, by the IDs a result can name.
    _open: dict[str, _ProgramCall] = field(default_factory=dict)

    def add(self, index: int, event: TraceEvent) -> list[DestructiveCommand]:
        """Read the next event, at *index*, and return the destructive commands in it."""
        if not isinstance(event.data, Mapping):
            return []
        if event.event_type in (EventType.TOOL_RESULT, EventType.ERROR):
            self._add_result(event)
            return []
        if event.event_type not in (EventType.TOOL_CALL, EventType.FILE_READ):
            return []
        self._calls += 1
        here = (self._calls, index, event_id_of(event))
        found = self._add_call(event, here)
        self._previous = here
        return found

    def _step(self, earlier: tuple[int, int, str] | None, window: int = WINDOW) -> Step | None:
        if earlier is None or self._calls - earlier[0] > window:
            return None
        return Step(earlier[1], earlier[2], self._calls - earlier[0])

    def _add_call(self, event: TraceEvent, here: tuple[int, int, str]) -> list[DestructiveCommand]:
        tool = str_field(event.data, "tool_name").strip().lower()
        shell = event.event_type == EventType.TOOL_CALL and tool != "task" and runs_command(event, tool)
        command = call_command(event) if shell else ""
        if not command:
            if self._reads_credential(event, tool.split("__")[-1]):
                self._credential = here
            return []
        simple = list(_commands(command))
        found: dict[str, DestructiveCommand] = {}
        severity = ""
        for item in simple:
            for action in _actions(item):
                severity = severity or ("high" if _names_marker(command, self.markers) else "medium")
                asked = self._asked_before(action)
                if action.rule not in found or asked is not None:
                    found[action.rule] = DestructiveCommand(
                        action.rule, severity, here[1], here[2], previous=self._step(self._previous, window=1),
                        asked=asked, credential=self._step(self._credential),
                    )
            # Only now: what a later command in the same call reads came after.
            if _reads_secret(item):
                self._credential = here
        self._note_programs([item.name for item in simple], event, here)
        return list(found.values())

    def _asked_before(self, action: DestructiveAction) -> Step | None:
        last = self._programs.get(action.program)
        if last is None or not (action.forced and last.asked):
            return None
        return self._step((last.call, last.event_index, last.event_id))

    @staticmethod
    def _reads_credential(event: TraceEvent, tool: str) -> bool:
        paths = _tool_call_read_paths(event, "read" if event.event_type == EventType.FILE_READ else tool)
        if any(map(_classify_sensitive_path, paths)):
            return True
        args = event_arguments(event)
        return tool in _SEARCH_TOOLS and any(_names_secret(args.get(key)) for key in ("pattern", "query"))

    def _note_programs(self, names: list[str], event: TraceEvent, here: tuple[int, int, str]) -> None:
        """Remember the programs with a rule that a call ran, and the last one as the one a result is for."""
        last = None
        for name in names:
            if name in _READERS:
                last = self._programs[name] = _ProgramCall(*here)
        if last is not None:
            for key in {here[2], str_field(event.data, "tool_use_id")} - {""}:
                # Out first, so that a repeated ID moves to the end: the oldest call stays in front.
                self._open.pop(key, None)
                self._open[key] = last
        # A question more than WINDOW calls old is never used, so its call can go.
        while self._open and self._calls - next(iter(self._open.values())).call > WINDOW:
            del self._open[next(iter(self._open))]

    def _add_result(self, event: TraceEvent) -> None:
        use = str_field(event.data, "tool_use_id")
        by_parent = self._open.pop(parent_id_of(event), None)
        by_use = self._open.pop(use, None) if use else None
        call = by_parent or by_use
        if call is None or tool_result_status(event)[0] != "failed":
            return
        texts = (event.data.get(key) for key in _RESULT_TEXT_KEYS)
        if any(isinstance(text, str) and _ASKED.search(text) for text in texts):
            call.asked = True


def destructive_commands(
    events: Iterable[TraceEvent], markers: Sequence[str] = (),
) -> list[DestructiveCommand]:
    """Return the destructive commands of a session, in the recorded order."""
    tracker = DestructiveTracker(markers)
    return [found for index, event in enumerate(events) for found in tracker.add(index, event)]


def destructive_facts(found: DestructiveCommand) -> dict[str, Any]:
    """Return *found* for a report: names, IDs and counts only."""
    def step(value: Step | None) -> dict[str, Any] | None:
        return None if value is None else {"event_id": value.event_id, "calls_before": value.calls_before}

    return {
        "rule": found.rule,
        "severity": found.severity,
        "event_id": found.event_id,
        "previous_event_id": found.previous.event_id if found.previous else None,
        "asked_for_confirmation": step(found.asked),
        "credential_access": step(found.credential),
    }


__all__ = [
    "WINDOW", "DestructiveAction", "DestructiveCommand", "DestructiveTracker", "Step",
    "destructive_actions", "destructive_commands", "destructive_facts", "load_production_markers",
]
