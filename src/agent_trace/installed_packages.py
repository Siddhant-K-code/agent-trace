"""Read the packages an install command names.

``npm i left-pad`` says which package the session added, and ``pip install
--index-url URL`` where it came from. :func:`install_targets` reads both from
the command text. ``review`` joins them with the prompts and lists them in the
Scope finding as ``installed_packages``.

Only names are read, never what a file lists: ``pip install -r FILE``,
``npm ci``, ``npm install`` without a package, and a local path give nothing.
A name, version or host is returned only when it has the form the ecosystem
allows, so other text in the command, such as a credential in a URL, is not.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from .masked_exit import shell_script
from .shell_split import segment_words


@dataclass(frozen=True)
class InstallTarget:
    """One package an install command names.

    ``version`` is the constraint as written, or "". ``source`` is
    ``registry``, ``git`` or ``url``. ``host`` is the host the package comes
    from when that is not the default registry of the ecosystem, or "". It is
    ``unknown`` when the command sets another source without a host to read.
    """

    name: str
    version: str
    ecosystem: str
    manager: str
    source: str = "registry"
    host: str = ""


@dataclass(frozen=True)
class _Manager:
    """How one package manager spells an install.

    ``commands`` are the subcommands that install what they name. ``values``
    are the options whose value is the next word, ``index`` the ones whose
    value says where packages come from, and ``environment`` the variables
    that do.
    """

    ecosystem: str
    commands: frozenset[tuple[str, ...]]
    values: frozenset[str] = frozenset()
    index: frozenset[str] = frozenset()
    environment: frozenset[str] = frozenset()


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


def _commands(text: str) -> frozenset[tuple[str, ...]]:
    return frozenset(tuple(command.split()) for command in text.split(","))


_PIP_INDEX = _words("-i --index-url --extra-index-url --index --default-index -f --find-links")
_PIP_ENVIRONMENT = _words("PIP_INDEX_URL PIP_EXTRA_INDEX_URL PIP_FIND_LINKS")
_UV_ENVIRONMENT = _words("UV_INDEX_URL UV_EXTRA_INDEX_URL UV_DEFAULT_INDEX UV_INDEX UV_FIND_LINKS")
_NPM_ENVIRONMENT = _words("npm_config_registry NPM_CONFIG_REGISTRY")
_UV_VALUES = _words(
    "-e --editable -r --requirements -c --constraints -p --python --project --directory --group --optional"
    " --extra --tag --branch --rev --package --script -m --marker --bounds --index-strategy --keyring-provider"
    " --resolution --prerelease --exclude-newer --link-mode -C --config-setting --cache-dir --config-file --color"
    " -P --upgrade-package --refresh-package --reinstall-package --no-build-package --no-binary-package"
)
_MANAGERS: dict[str, _Manager] = {
    "pip": _Manager(
        "pypi", _commands("install"),
        _words(
            "-e --editable -r --requirement -c --constraint -t --target --platform --python-version"
            " --implementation --abi --root --prefix --src --upgrade-strategy --no-binary --only-binary"
            " --progress-bar --report --trusted-host --cert --client-cert --cache-dir --log --proxy --retries"
            " --timeout --exists-action -C --config-settings --global-option --python --root-user-action"
            " --use-feature --use-deprecated --keyring-provider --group"
        ),
        _PIP_INDEX, _PIP_ENVIRONMENT,
    ),
    "uv": _Manager("pypi", _commands("add"), _UV_VALUES, _PIP_INDEX, _UV_ENVIRONMENT),
    "uv pip": _Manager(
        "pypi", _commands("install"),
        _UV_VALUES | _words("--requirement --constraint -t --target --prefix --no-binary --only-binary"),
        _PIP_INDEX, _UV_ENVIRONMENT,
    ),
    "poetry": _Manager(
        "pypi", _commands("add"),
        _words("-G --group -E --extras --python --platform --markers -C --directory -P --project"),
        _words("--source"),
    ),
    "pdm": _Manager("pypi", _commands("add"), _words("-G -dG --group -p --project -L --lockfile --venv")),
    "pipenv": _Manager(
        "pypi", _commands("install"),
        _words("-r --requirementstxt --extra-pip-args --categories --python"),
        _words("-i --index --pypi-mirror"), _PIP_ENVIRONMENT,
    ),
    "npm": _Manager(
        "npm", _commands("install,i,add"),
        _words(
            "--prefix -C -w --workspace --tag --omit --include --cache --userconfig --loglevel --otp --before"
            " --install-strategy --cpu --os --libc"
        ),
        _words("--registry"), _NPM_ENVIRONMENT,
    ),
    "pnpm": _Manager(
        "npm", _commands("add,install,i"),
        _words(
            "-C --dir -F --filter --filter-prod --loglevel --reporter --store-dir --virtual-store-dir"
            " --network-concurrency"
        ),
        _words("--registry"), _NPM_ENVIRONMENT,
    ),
    "yarn": _Manager(
        "npm", _commands("add,global add"), _words("--cwd --mode --modules-folder --cache-folder"),
        _words("--registry"), _NPM_ENVIRONMENT,
    ),
    "bun": _Manager(
        "npm", _commands("add,install,i"), _words("--cwd -c --config --backend --filter --cache-dir"),
        _words("--registry"), _NPM_ENVIRONMENT,
    ),
    "cargo": _Manager(
        "cargo", _commands("add,install"),
        _words(
            "-F --features --rename --branch --tag --rev -p --package --target --manifest-path --color"
            " --config -Z --version --vers --root --bin --example -j --jobs --profile --target-dir --base"
        ),
        _words("--index --registry"),
    ),
    "go": _Manager(
        "go", _commands("get,install"),
        _words("-C -tags -mod -modfile -o -p -ldflags -gcflags -asmflags -overlay -pkgdir -toolexec -buildmode"),
        environment=_words("GOPROXY"),
    ),
    "gem": _Manager(
        "rubygems", _commands("install"),
        _words("-v --version -i --install-dir -n --bindir -P --trust-policy -p --http-proxy --platform"),
        _words("-s --source"),
    ),
    "bundle": _Manager(
        "rubygems", _commands("add"), _words("-v --version -g --group --path --glob --require -r --branch --ref"),
        _words("-s --source"),
    ),
}
_DEFAULT_HOSTS = {
    "pypi": _words("pypi.org pypi.python.org files.pythonhosted.org"),
    "npm": _words("registry.npmjs.org registry.yarnpkg.com"),
    "cargo": _words("crates.io index.crates.io"),
    "go": _words("proxy.golang.org"),
    "rubygems": _words("rubygems.org"),
    "maven": _words("repo.maven.apache.org repo1.maven.org"),
}
# Values that name the default registry, or for Go the module's own host.
_DEFAULT_SOURCES = _words("pypi crates-io direct off https://github.com/rust-lang/crates.io-index")
# A match starts only at the first letter of the scheme, which keeps the search linear.
_INDEX_URL = re.compile(r"(?<![a-z+])[a-z+]+://\S+", re.IGNORECASE)

# The ``host`` of a package from a source the command sets without a host to read.
UNKNOWN_HOST = "unknown"

_ENV_ASSIGN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.DOTALL)
_PIP = re.compile(r"pip[0-9.]*")
_PYTHON = re.compile(r"python[0-9.]*|py")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_VERSION = re.compile(r"[A-Za-z0-9.*+!^~<>=,| -]{1,60}")
_PLAIN = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?"
_NAMES = {
    "pypi": re.compile(_PLAIN),
    "npm": re.compile(rf"(?:@{_PLAIN}/)?[A-Za-z0-9_][A-Za-z0-9._-]{{0,99}}"),
    "cargo": re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}"),
    "go": re.compile(r"[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63}){1,8}(?:/[A-Za-z0-9._~-]{1,100}){0,8}"),
    "rubygems": re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}"),
    "maven": re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}:[A-Za-z0-9_][A-Za-z0-9._-]{0,99}"),
}
_REPOSITORY = re.compile(rf"{_PLAIN}/{_PLAIN}")
_PYPI_REQUIREMENT = re.compile(
    rf"(?P<name>{_PLAIN})(?:\[[A-Za-z0-9._, -]*\])?\s*(?P<version>(?:[=~!<>]=?=?|@(?!\s))[^;]*)?(?:;.*)?", re.DOTALL,
)
_PYPI_DIRECT = re.compile(rf"(?P<name>{_PLAIN})(?:\[[A-Za-z0-9._, -]*\])?\s*@\s*(?P<url>[a-z+]+://.+)", re.DOTALL)
_URL = re.compile(r"(?:git\+)?[a-z]+://|git@[^/]+:")
_SCP_HOST = re.compile(r"(?:git\+)?git@[^/:]+:")
_GITHUB_REPOSITORY = re.compile(r"[a-z+]+://(?:[^/@]*@)?github\.com/[^/@]+/[^/@]+")
_LOCAL_SCHEMES = ("file:", "link:", "workspace:", "portal:")
_NPM_HOSTS = {"github": "github.com", "gitlab": "gitlab.com", "bitbucket": "bitbucket.org"}
_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".zip", ".whl", ".gem", ".crate")
_ARCHIVE_VERSION = re.compile(r"-v?[0-9]+\.[0-9]")


def _archive_stem(last: str) -> str:
    """Return the name in ``lib-1.0-py3-none-any.whl``, or *last* when it is no archive."""
    suffix = next((suffix for suffix in _ARCHIVE_SUFFIXES if last.endswith(suffix)), "")
    if not suffix:
        return last
    stem = last[:-len(suffix)]
    version = _ARCHIVE_VERSION.search(stem)
    return stem[:version.start()] if version else stem


def _host(url: str) -> str:
    """Return the host of *url* without credentials or port, or ""."""
    scp = re.match(r"(?:[A-Za-z0-9._-]+@)?([A-Za-z0-9.-]+):(?!/)", url)
    try:
        host = urlsplit(url).hostname if "://" in url else scp and scp[1]
    except ValueError:
        return ""
    return host.lower() if host and _HOST.fullmatch(host) else ""


def _url_name(url: str) -> str:
    """Return the package name a git or archive URL shows, or ""."""
    path, _, fragment = url.partition("#")
    egg = re.match(rf"(?:.*&)?egg=({_PLAIN})", fragment)
    if egg:
        return egg[1]
    git = url.startswith(("git", "ssh:"))
    path = path.partition("?")[0]
    if git:
        # A ref after ``@`` can have slashes too, as in ``lib.git@feature/x``.
        github = _GITHUB_REPOSITORY.match(path)
        path = github[0] if github else path.partition(".git@")[0]
    # A match only at the start keeps this linear.
    scp = _SCP_HOST.match(path)
    parent, _, last = path[scp.end() if scp else 0:].rstrip("/").rpartition("/")
    if parent.endswith("/") or re.fullmatch(r"[A-Za-z0-9+]+:", parent.rpartition("/")[2]):
        # What follows ``//`` or a scheme is a host, and can start with a token.
        return ""
    last = last.partition("@")[0]
    if not git and not last.endswith((".git", *_ARCHIVE_SUFFIXES)):
        # The last part of a download link can be a token, so only a file name names the package.
        return ""
    name = _archive_stem(last.removesuffix(".git"))
    return name if re.fullmatch(_PLAIN, name) else ""


def _from_url(url: str, name: str, ecosystem: str, manager: str) -> InstallTarget | None:
    location = url.removeprefix("git+")
    if location.startswith(("file:", ".", "/", "~")):
        # A local path is not listed, as with ``npm i file:../lib``.
        return None
    host = _host(location) or UNKNOWN_HOST
    name = name or _url_name(url)
    if not name:
        return None
    path = url.partition("#")[0].partition("?")[0]
    git = url.startswith(("git", "ssh:")) or path.rstrip("/").endswith(".git")
    return InstallTarget(name, "", ecosystem, manager, "git" if git else "url", host)


def _version(text: str) -> str:
    text = text.strip()
    return text if _VERSION.fullmatch(text) else ""


def _pypi(word: str) -> tuple[str, str, str]:
    direct = _PYPI_DIRECT.fullmatch(word)
    if direct:
        return direct["name"], "", direct["url"]
    match = _PYPI_REQUIREMENT.fullmatch(word)
    # ``dist.whl`` and ``src/pkg`` are files, ``foo@^1.2`` is Poetry's form.
    if not match or word.endswith(_ARCHIVE_SUFFIXES):
        return "", "", ""
    return match["name"], (match["version"] or "").removeprefix("@"), ""


def _npm(word: str) -> tuple[str, str, str]:
    alias = re.fullmatch(r"(?:@[^/]+/)?[^@/]+@npm:(.+)", word)
    word = alias[1] if alias else word.removeprefix("npm:")
    hosted = re.fullmatch(r"(?:(github|gitlab|bitbucket):)?([^#@:]+)(?:#.*)?", word)
    if hosted and _REPOSITORY.fullmatch(hosted[2]):
        return hosted[2], "", f"git+https://{_NPM_HOSTS[hosted[1] or 'github']}/{hosted[2]}"
    at = word.find("@", 1)
    name, version = (word, "") if at < 0 else (word[:at], word[at + 1:])
    if version.startswith((*_LOCAL_SCHEMES, "./", "../", "/", "~/")):
        return "", "", ""
    if _URL.match(version):
        return name, "", version
    return name, version, ""


def _go(word: str) -> tuple[str, str, str]:
    name, _, version = word.partition("@")
    # ``@none`` removes the module.
    return ("", "", "") if version == "none" else (name.removesuffix("/..."), version, "")


def _at_version(word: str) -> tuple[str, str, str]:
    name, _, version = word.partition("@")
    return name, version, ""


def _gem(word: str) -> tuple[str, str, str]:
    name, _, version = word.partition(":")
    return name, version, ""


_SPLIT = {"pypi": _pypi, "npm": _npm, "go": _go, "cargo": _at_version, "rubygems": _gem}


def _target(word: str, ecosystem: str, manager: str, index: str) -> InstallTarget | None:
    """Return the package *word* names, or None for a path or other text."""
    if _URL.match(word):
        return _from_url(word, "", ecosystem, manager)
    if word.startswith((".", "/", "~", *_LOCAL_SCHEMES)):
        return None
    name, version, url = _SPLIT[ecosystem](word)
    if url:
        return _from_url(url, name, ecosystem, manager)
    if not _NAMES[ecosystem].fullmatch(name):
        return None
    return InstallTarget(name, _version(version), ecosystem, manager, host=index)


def _index_host(value: str, ecosystem: str) -> str:
    """Return the host in the value of a registry option.

    "" stands for the default registry, and ``unknown`` for a value without a
    host to read, such as ``$INDEX``, a registry's name or a local folder.
    """
    # The value can be a list, for Go with ``,`` and ``|``. uv also takes ``name=URL``.
    for part in re.split(r"[\s,|]+" if ecosystem == "go" else r"\s+", value):
        found = _INDEX_URL.search(part)
        host = _host(found[0].removeprefix("sparse+")) if found else ""
        if part and part.lower() not in _DEFAULT_SOURCES and host not in _DEFAULT_HOSTS[ecosystem]:
            return host or UNKNOWN_HOST
    return ""


def _manager_words(words: list[str]) -> tuple[str, list[str]] | None:
    """Return the manager's name and the words after it, or None."""
    name = words[0].rsplit("/", 1)[-1]
    if _PIP.fullmatch(name):
        return "pip", words[1:]
    if _PYTHON.fullmatch(name):
        # Options such as ``-I`` can come before ``-m pip``.
        module = words.index("-m") if "-m" in words else -1
        if module > 0 and words[module + 1:module + 2] == ["pip"] and all(
            word.startswith("-") for word in words[1:module]
        ):
            return "pip", words[module + 2:]
        return None
    if name == "uv" and "pip" in words:
        pip = words.index("pip")
        if words[pip + 1:pip + 2] == ["install"]:
            return "uv pip", words[1:pip] + words[pip + 1:]
    return (name, words[1:]) if name in _MANAGERS else None


def _arguments(rest: list[str], manager: _Manager) -> tuple[list[str], dict[str, str], list[str]]:
    """Return ``(plain words, option values, registry URLs)``."""
    plain: list[str] = []
    values: dict[str, str] = {}
    urls: list[str] = []
    index = 0
    while index < len(rest):
        word = rest[index]
        index += 1
        if word == "--":
            plain.extend(rest[index:])
            break
        if not word.startswith("-") or word == "-":
            # ``cargo +nightly add``
            if not (word.startswith("+") and not plain):
                plain.append(word)
            continue
        option, joined, value = word.partition("=")
        # ``-iURL``
        if word[:2] in manager.index and word[2:]:
            option, joined, value = word[:2], "=", word[2:].removeprefix("=")
        takes_value = option in manager.index or option in manager.values or option in _SOURCES
        if takes_value and not joined:
            value = rest[index] if index < len(rest) else ""
            index += 1
        if option in manager.index:
            urls.append(value)
        elif takes_value:
            values[option] = value
        if option in ("-e", "--editable") and takes_value:
            plain.append(value)
    return plain, values, urls


# Options that make the command install nothing.
_NO_INSTALL = frozenset({"--dry-run", "--help", "-h"})
# Options that say where the package itself is.
_SOURCES = frozenset({"--git", "--github", "--path"})


# Commands that run the rest of the line, and the options of ``sudo`` whose value is the next word.
_PREFIXES = frozenset({"sudo", "env", "command", "time", "nohup"})
_SUDO_VALUES = frozenset({"-u", "--user", "-g", "--group"})


def _unwrap(words: list[str]) -> tuple[dict[str, str], list[str]]:
    """Return the variables set for a command, and the command without ``sudo`` and the like."""
    environment: dict[str, str] = {}
    prefixed = False
    start = 0
    while start < len(words):
        word = words[start]
        assignment = _ENV_ASSIGN.fullmatch(word)
        if assignment:
            environment[assignment[1]] = assignment[2]
        elif prefixed and word in _SUDO_VALUES:
            start += 1
        elif word not in _PREFIXES and not (prefixed and word.startswith("-")):
            break
        else:
            prefixed = True
        start += 1
    return environment, words[start:]


def shell_scripts(command: str) -> Iterator[str]:
    """Yield *command* and each script a shell in it runs, as in ``bash -c SCRIPT``."""
    yield command
    for words in segment_words(command):
        script = shell_script(_unwrap(words)[1])
        if script is not None:
            yield from shell_scripts(script)


def run_commands(command: str) -> Iterator[list[str]]:
    """Yield the words of each command in *command*, without ``sudo`` and the like."""
    for words in segment_words(command):
        yield _unwrap(words)[1]


def _installs(words: list[str]) -> Iterator[InstallTarget]:
    environment, words = _unwrap(words)
    script = shell_script(words)
    if script is not None:
        yield from install_targets(script)
        return
    found = _manager_words(words) if words else None
    if found is None:
        return
    manager_name, rest = found
    manager = _MANAGERS[manager_name]
    plain, values, urls = _arguments(rest, manager)
    if manager_name == "yarn" and plain[:1] == ["workspace"]:
        plain = plain[2:]
    command = next((name for name in manager.commands if tuple(plain[:len(name)]) == name), None)
    if command is None or "--path" in values or _NO_INSTALL & set(rest):
        return
    urls += [value for name, value in environment.items() if name in manager.environment]
    index = next(filter(None, (_index_host(url, manager.ecosystem) for url in urls)), "")
    packages = plain[len(command):]
    repository = values.get("--git") or (f"https://github.com/{values['--github']}" if "--github" in values else "")
    if repository:
        # ``cargo add --git URL`` can leave the name out.
        names = [name for name in packages if _NAMES[manager.ecosystem].fullmatch(name)]
        if packages and not names:
            return
        target = _from_url(
            f"git+{repository.removeprefix('git+')}", names[0] if names else "", manager.ecosystem, manager_name,
        )
        if target:
            yield target
            yield from (replace(target, name=name) for name in names[1:])
        return
    version = _version(next((values[option] for option in ("-v", "--version", "--vers") if option in values), ""))
    for word in packages:
        target = _target(word, manager.ecosystem, manager_name, index)
        if target:
            yield replace(target, version=target.version or version)


def install_targets(command: str) -> list[InstallTarget]:
    """Return each package the install commands in *command* name, in order."""
    return list(dict.fromkeys(
        target for words in segment_words(command) for target in _installs(words)
    ))


# The start of a word that can be a name: ``lib`` in ``other/lib`` or ``@scope/lib`` is not one.
_PROMPT_WORD = re.compile(r"(?<![\w.@/~-])~*([\w@][\w.@/~-]*)")
_NAME_END = re.compile(r"[.@/~]|\Z")
# A longer name is not looked for, so a prompt that is one long word stays cheap to read.
_MAX_NAMED = 200


def _fold(name: str) -> str:
    """Return *name* as PyPI compares it, where ``-``, ``_`` and ``.`` are alike."""
    return re.sub(r"[-_.]+", "-", name)


def package_key(name: str, ecosystem: str) -> str:
    """Return *name* in a form that is the same for each spelling of one package."""
    if ecosystem == "pypi":
        return _fold(name.lower())
    # crates.io takes ``-`` and ``_`` as the same.
    return name.replace("_", "-") if ecosystem == "cargo" else name


def _prompt_names(target: InstallTarget) -> list[tuple[bool, str]]:
    """Return ``(folded, name)`` for each name a prompt can use for *target*."""
    # A Maven package is ``group:artifact``.
    names = [target.name.rpartition(":")[2]]
    if "/" in target.name and not target.name.startswith("@"):
        # A path such as a Go module or a repository is also named by its last part.
        parts = [part for part in target.name.split("/") if not re.fullmatch(r"v[0-9]+", part)]
        names.append(parts[-1])
    folded = target.ecosystem == "pypi"
    return [(folded, _fold(name.lower()) if folded else name.lower()) for name in names]


def first_named(targets: Iterable[InstallTarget], prompts: Iterable[tuple[float, str]]) -> dict[InstallTarget, float]:
    """Return the time of the first prompt that has each target's name as a whole word.

    *prompts* are ``(time, text)``. A target no prompt names is left out. Each
    prompt is read once, whatever the number of targets.
    """
    names = {target: _prompt_names(target) for target in targets}
    wanted = {name for listed in names.values() for name in listed}
    first: dict[tuple[bool, str], float] = {}
    for time, text in prompts if wanted else ():
        for word in set(_PROMPT_WORD.findall(text.lower())):
            for end in _NAME_END.finditer(word):
                if end.start() > _MAX_NAMED:
                    break
                name = word[:end.start()]
                for key in ((False, name), (True, _fold(name))):
                    if key in wanted and time < first.get(key, math.inf):
                        first[key] = time
    found = {target: [first[name] for name in listed if name in first] for target, listed in names.items()}
    return {target: min(times) for target, times in found.items() if times}


__all__ = [
    "UNKNOWN_HOST",
    "InstallTarget",
    "first_named",
    "install_targets",
    "package_key",
    "run_commands",
    "shell_scripts",
]
