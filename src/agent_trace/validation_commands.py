"""Shared shell splitting and fixed check labels for review and tool outcomes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from .masked_exit import _WRAPPERS as _LINT_WRAPPERS, _command_words, shell_script
from .shell_split import is_operator, split_tokens

_SUBSTITUTION_RE = re.compile(r"\$\(|`|<\(|>\(")

# Each entry is (token prefix, label, kind). The label is a fixed string, so
# the report never repeats a recorded command.
_VALIDATION_PREFIXES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("pytest",), "pytest", "test"),
    (("py.test",), "pytest", "test"),
    (("python", "-m", "pytest"), "pytest", "test"),
    (("python3", "-m", "pytest"), "pytest", "test"),
    (("python", "-m", "unittest"), "unittest", "test"),
    (("python3", "-m", "unittest"), "unittest", "test"),
    (("tox",), "tox", "test"),
    (("nox",), "nox", "test"),
    (("go", "test"), "go test", "test"),
    (("cargo", "test"), "cargo test", "test"),
    (("cargo", "nextest"), "cargo nextest", "test"),
    (("npm", "test"), "npm test", "test"),
    (("npm", "run", "test"), "npm test", "test"),
    (("pnpm", "test"), "pnpm test", "test"),
    (("pnpm", "run", "test"), "pnpm test", "test"),
    (("yarn", "test"), "yarn test", "test"),
    (("yarn", "run", "test"), "yarn test", "test"),
    (("bun", "test"), "bun test", "test"),
    (("deno", "test"), "deno test", "test"),
    (("jest",), "jest", "test"),
    (("vitest",), "vitest", "test"),
    (("mocha",), "mocha", "test"),
    (("rspec",), "rspec", "test"),
    (("phpunit",), "phpunit", "test"),
    (("mvn", "test"), "mvn test", "test"),
    (("mvn", "verify"), "mvn verify", "test"),
    (("gradle", "test"), "gradle test", "test"),
    (("gradlew", "test"), "gradle test", "test"),
    (("dotnet", "test"), "dotnet test", "test"),
    (("swift", "test"), "swift test", "test"),
    (("swift", "build"), "swift build", "check"),
    (("mix", "test"), "mix test", "test"),
    (("make", "test"), "make test", "test"),
    (("ruff",), "ruff", "check"),
    (("flake8",), "flake8", "check"),
    (("pylint",), "pylint", "check"),
    (("mypy",), "mypy", "check"),
    (("pyright",), "pyright", "check"),
    (("black", "--check"), "black --check", "check"),
    (("eslint",), "eslint", "check"),
    (("tsc",), "tsc", "check"),
    (("prettier", "--check"), "prettier --check", "check"),
    (("golangci-lint",), "golangci-lint", "check"),
    (("go", "vet"), "go vet", "check"),
    (("go", "build"), "go build", "check"),
    (("cargo", "clippy"), "cargo clippy", "check"),
    (("cargo", "check"), "cargo check", "check"),
    (("cargo", "build"), "cargo build", "check"),
    (("npm", "run", "lint"), "npm run lint", "check"),
    (("npm", "run", "typecheck"), "npm run typecheck", "check"),
    (("npm", "run", "build"), "npm run build", "check"),
    (("pnpm", "lint"), "pnpm lint", "check"),
    (("pnpm", "run", "lint"), "pnpm lint", "check"),
    (("pnpm", "build"), "pnpm build", "check"),
    (("pnpm", "run", "build"), "pnpm build", "check"),
    (("yarn", "lint"), "yarn lint", "check"),
    (("yarn", "build"), "yarn build", "check"),
    (("make", "lint"), "make lint", "check"),
    (("make", "check"), "make check", "check"),
    (("shellcheck",), "shellcheck", "check"),
    (("dotnet", "build"), "dotnet build", "check"),
    # Tests first: "xcodebuild build test" builds, and then tests.
    (("xcodebuild", "test"), "xcodebuild test", "test"),
    (("xcodebuild", "test-without-building"), "xcodebuild test", "test"),
    (("xcodebuild", "build"), "xcodebuild build", "check"),
    (("xcodebuild", "build-for-testing"), "xcodebuild build", "check"),
    (("xcodebuild", "analyze"), "xcodebuild analyze", "check"),
)
# xcodebuild options whose value could read as an action: "-scheme test".
_XCODE_VALUE_OPTIONS = frozenset({
    "-arch", "-archive", "-archivepath", "-authenticationkeyid", "-authenticationkeyissuerid",
    "-authenticationkeypath", "-clonedsourcepackagesdirpath", "-codesizeprofileoutputdir",
    "-configuration", "-deriveddatapath", "-destination", "-exportlanguage", "-exportoptionsplist",
    "-exportpath", "-framework", "-headers", "-library", "-localizationpath",
    "-only-test-configuration", "-only-testing", "-output", "-packagecachepath", "-project",
    "-resultbundlepath", "-resultstreampath", "-scheme", "-sdk", "-skip-test-configuration",
    "-skip-testing", "-target", "-test-enumeration-output-path", "-testlanguage", "-testplan",
    "-testproductspath", "-testregion", "-toolchain", "-workspace", "-xcconfig", "-xctestrun",
})
# xcodebuild flags that print something and exit, whatever action is named.
_XCODE_PRINT_ONLY = frozenset({
    "-dry-run", "-enumerate-tests", "-help", "-list", "-n", "-showbuildsettings",
    "-showbuildsettingsforindex", "-showdestinations", "-showsdks", "-showtestplans", "-usage",
    "-version",
})
_SWIFT_PRINT_ONLY = frozenset({"--help", "-h", "--print-manifest-job-graph", "--show-bin-path", "--version"})
# Wrappers read here on top of the ones lint reads (masked_exit._WRAPPERS).
_WRAPPERS: tuple[tuple[str, ...], ...] = (("xcrun",),)
# How many ``bash -c`` scripts inside each other are read.
_MAX_SCRIPTS = 3
# Wrapper options after which the exit status is not the command's: help and
# version, and sudo's list, edit, validate, background and timestamp options.
_PRINTS_ONLY = frozenset({"--help", "--version"})
_SUDO_NO_RUN = frozenset({"--list", "--edit", "--validate", "--background", "--remove-timestamp"})
_SUDO_NO_RUN_LETTERS = frozenset("levbKV")
_SUDO_VALUES = dict(_LINT_WRAPPERS)[("sudo",)]
# command -pv looks a command up, as command -v does.
_LOOKUP_RE = re.compile(r"-[pvV]*[vV][pvV]*")


def _runs_nothing(words: Sequence[str]) -> bool:
    """True when the wrapper *words* in front of a command do not exit with its status.

    ``sudo -l pytest`` and ``env --help pytest`` run no test, and
    ``sudo -b pytest`` returns before it ends.
    """
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word in _PRINTS_ONLY or (
            word.lower() == "command" and index < len(words) and _LOOKUP_RE.fullmatch(words[index])
        ):
            return True
        if word.lower() != "sudo":
            continue
        while index < len(words) and words[index].startswith("-") and words[index] != "--":
            option = words[index]
            index += 1
            if option.partition("=")[0] in _SUDO_NO_RUN:
                return True
            for letter in "" if option.startswith("--") else option[1:]:
                if letter in _SUDO_NO_RUN_LETTERS:
                    return True
                if "-" + letter in _SUDO_VALUES:
                    break  # the rest of the word is its value, as in -ulev
            if option in _SUDO_VALUES:
                index += 1
    return False


def strip_prefixes(tokens: Sequence[str]) -> list[str]:
    """Return the words of the command that a segment runs, from its end.

    Environment assignments are skipped, and so are the wrappers that lint
    reads for a test runner, with their options: ``env``, ``sudo``,
    ``timeout DURATION``, ``nohup``, ``uv run`` and the rest (see
    :func:`masked_exit._command_words`), and ``xcrun``. A reserved word such
    as ``!`` is not skipped, since it changes the exit status, and neither is
    a wrapper whose options keep its status from being the command's, as in
    ``sudo -l``, ``sudo -b`` or ``--help``.
    """
    tokens = list(tokens)
    while tokens:
        rest = _command_words(tokens, reserved=False)
        if _runs_nothing(tokens[:len(tokens) - len(rest)]):
            break
        for wrapper in _WRAPPERS:
            if tuple(token.lower() for token in rest[: len(wrapper)]) == wrapper:
                rest = rest[len(wrapper):]
                break
        if len(rest) == len(tokens):
            break
        tokens = rest
    return tokens


@dataclass(frozen=True)
class ShellShape:
    """Quote-aware command segments and the operators between them."""

    segments: tuple[tuple[str, ...], ...]
    operators: tuple[str, ...]
    exact: bool

    @property
    def single(self) -> bool:
        return self.exact and len(self.segments) == 1 and not self.operators

    @property
    def and_chain(self) -> bool:
        return (
            self.exact
            and len(self.segments) == len(self.operators) + 1
            and all(op == "&&" for op in self.operators)
        )


def shell_shape(command: str) -> ShellShape:
    """Split a command into segments for classification.

    Newlines separate commands, and heredoc bodies and comments are skipped,
    so a test run on the last line of a script is found and file contents are
    never read as commands. A multi-line command, one that does not tokenize,
    or one with command substitution is never exact: its exit status is not
    assigned to any one segment.
    """
    text = command.strip()
    if not text:
        return ShellShape((), (), True)
    tokens, parsed = split_tokens(text)
    segments: list[tuple[str, ...]] = []
    operators: list[str] = []
    current: list[str] = []
    for token in tokens:
        if is_operator(token):
            operators.append(token)
            if current:
                segments.append(tuple(current))
                current = []
        else:
            current.append(token)
    if current:
        segments.append(tuple(current))
    exact = (
        parsed
        and "\n" not in text
        and "\r" not in text
        and not _SUBSTITUTION_RE.search(text)
    )
    return ShellShape(tuple(segments), tuple(operators), exact)


def _run(command: str) -> tuple[str, ShellShape]:
    shape = shell_shape(command)
    for _ in range(_MAX_SCRIPTS):
        if not shape.single:
            break
        script = shell_script(strip_prefixes(shape.segments[0]))
        if script is None:
            break
        command, shape = script, shell_shape(script)
    return command, shape


def run_script(command: str) -> str:
    """Return the text of what a shell call runs.

    For a call that is one ``bash -c SCRIPT`` command (also ``sh``, ``zsh``,
    ``-lc`` and the other forms lint reads), after any wrapper such as
    ``timeout``, that is its script. Otherwise it is *command*. A script is
    run by a child shell, so a ``cd`` in it does not move the caller's.
    """
    return _run(command)[0]


def run_shape(command: str) -> ShellShape:
    """Return :func:`shell_shape` of what a shell call runs (:func:`run_script`).

    The shell exits with its script's status, so the script's commands own
    that status as a command's own would. A call with more in it than one
    ``bash -c`` command keeps its own shape.
    """
    return _run(command)[1]


def segment_label(segment: Sequence[str]) -> tuple[str, str] | None:
    tokens = [token.lower() for token in strip_prefixes(segment)]
    if not tokens:
        return None
    # A command path counts by its last part: .venv/bin/pytest, ./node_modules/.bin/jest.
    tokens[0] = tokens[0].rsplit("/", 1)[-1]
    if tokens[:2] == ["swift", "build"] and not _SWIFT_PRINT_ONLY.isdisjoint(tokens):
        return None
    starts = [tokens]
    if tokens[0] == "xcodebuild":
        if not _XCODE_PRINT_ONLY.isdisjoint(tokens):
            return None
        # It takes one or more actions before, between or after its options.
        starts = [
            ["xcodebuild", token] for before, token in zip(tokens, tokens[1:])
            if before not in _XCODE_VALUE_OPTIONS
        ]
    for prefix, label, kind in _VALIDATION_PREFIXES:
        if any(tuple(start[: len(prefix)]) == prefix for start in starts):
            return label, kind
    return None
