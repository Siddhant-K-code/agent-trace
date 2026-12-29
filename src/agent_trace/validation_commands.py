"""Shared shell splitting and fixed check labels for review and tool outcomes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from .shell_split import is_operator, split_tokens

_SUBSTITUTION_RE = re.compile(r"\$\(|`|<\(|>\(")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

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
    (("./gradlew", "test"), "gradle test", "test"),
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
_WRAPPERS: tuple[tuple[str, ...], ...] = (
    ("uv", "run"), ("poetry", "run"), ("pipenv", "run"), ("hatch", "run"),
    ("bundle", "exec"), ("xcrun",), ("npx",), ("bunx",), ("pnpm", "exec"), ("yarn", "exec"),
)


def strip_prefixes(tokens: Sequence[str]) -> list[str]:
    tokens = list(tokens)
    while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
        tokens.pop(0)
    changed = True
    while changed and tokens:
        changed = False
        for wrapper in _WRAPPERS:
            if tuple(token.lower() for token in tokens[: len(wrapper)]) == wrapper:
                tokens = tokens[len(wrapper):]
                changed = True
                break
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


def segment_label(segment: Sequence[str]) -> tuple[str, str] | None:
    tokens = [token.lower() for token in strip_prefixes(segment)]
    if not tokens:
        return None
    if "/" in tokens[0] and not tokens[0].startswith("./"):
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
