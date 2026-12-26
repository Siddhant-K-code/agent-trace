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

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from .masked_exit import shell_script
from .shell_split import segment_words


@dataclass(frozen=True)
class InstallTarget:
    """One package an install command names.

    ``version`` is the constraint as written, or "". ``source`` is
    ``registry``, ``git`` or ``url``. ``host`` is the host the package comes
    from when that is not the default registry of the ecosystem, or "".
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
    value is a registry URL, and ``environment`` the variables that hold one.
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


_PIP_INDEX = _words("-i --index-url --extra-index-url --index --default-index")
_PIP_ENVIRONMENT = _words("PIP_INDEX_URL PIP_EXTRA_INDEX_URL")
_UV_ENVIRONMENT = _words("UV_INDEX_URL UV_EXTRA_INDEX_URL UV_DEFAULT_INDEX UV_INDEX")
_NPM_ENVIRONMENT = _words("npm_config_registry NPM_CONFIG_REGISTRY")
_UV_VALUES = _words(
    "-e --editable -f --find-links -r --requirements -c --constraints -p --python --project --directory --group --optional"
    " --extra --tag --branch --rev --package --script -m --marker --bounds --index-strategy --keyring-provider"
    " --resolution --prerelease --exclude-newer --link-mode -C --config-setting --cache-dir --config-file --color"
    " -P --upgrade-package --refresh-package --reinstall-package --no-build-package --no-binary-package"
)
_MANAGERS: dict[str, _Manager] = {
    "pip": _Manager(
        "pypi", _commands("install"),
        _words(
            "-e --editable -f --find-links -r --requirement -c --constraint -t --target --platform --python-version"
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
        _words("-G --group -E --extras --python --platform --source --markers -C --directory -P --project"),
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
            "-F --features --rename --branch --tag --rev --registry -p --package --target --manifest-path --color"
            " --config -Z --version --vers --root --bin --example -j --jobs --profile --target-dir --base"
        ),
        _words("--index"),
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
    "cargo": _words("crates.io index.crates.io github.com"),
    "go": _words("proxy.golang.org"),
    "rubygems": _words("rubygems.org"),
}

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
    "go": re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[A-Za-z0-9._~-]{1,100}){0,8}"),
    "rubygems": re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}"),
}
_REPOSITORY = re.compile(rf"{_PLAIN}/{_PLAIN}")
_PYPI_REQUIREMENT = re.compile(
    rf"(?P<name>{_PLAIN})(?:\[[A-Za-z0-9._, -]*\])?\s*(?P<version>(?:[=~!<>]=?=?|@(?!\s))[^;]*)?(?:;.*)?", re.DOTALL,
)
_PYPI_DIRECT = re.compile(rf"(?P<name>{_PLAIN})(?:\[[A-Za-z0-9._, -]*\])?\s*@\s*(?P<url>[a-z+]+://.+)", re.DOTALL)
_URL = re.compile(r"(?:git\+)?[a-z]+://|git@[^/]+:")
_NPM_HOSTS = {"github": "github.com", "gitlab": "gitlab.com", "bitbucket": "bitbucket.org"}
# ``-1.0-py3-none-any.whl``: the version and what follows it in the name of an archive.
_ARCHIVE = re.compile(r"(?:-v?[0-9]+\.[0-9][^/]*)?\.(?:tar\.gz|tgz|tar\.bz2|zip|whl|gem|crate)$")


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
    last = path.partition("?")[0].rstrip("/").rsplit("/", 1)[-1]
    name = _ARCHIVE.sub("", re.sub(r"@.*$", "", last).removesuffix(".git"))
    return name if re.fullmatch(_PLAIN, name) else ""


def _from_url(url: str, name: str, ecosystem: str, manager: str) -> InstallTarget | None:
    host = _host(url.removeprefix("git+"))
    name = name or _url_name(url)
    if not host or not name:
        return None
    path = url.partition("#")[0].partition("?")[0]
    git = url.startswith(("git", "ssh:")) or ".git" in path.rsplit("/", 1)[-1]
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
    if not match or _ARCHIVE.search(word):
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
    if word.startswith((".", "/", "~", "file:", "link:", "workspace:", "portal:")):
        return None
    name, version, url = _SPLIT[ecosystem](word)
    if url:
        return _from_url(url, name, ecosystem, manager)
    if not _NAMES[ecosystem].fullmatch(name):
        return None
    return InstallTarget(name, _version(version), ecosystem, manager, host=index)


def _index_host(url: str, ecosystem: str) -> str:
    """Return the host of a registry option's value, or "" for the default one."""
    # uv takes ``name=URL`` and Go a list with ``,`` and ``|``.
    found = re.search(r"[a-z+]+://[^\s,|]+", url)
    host = _host(found[0].removeprefix("sparse+")) if found else ""
    return "" if host in _DEFAULT_HOSTS[ecosystem] else host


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


def _installs(words: list[str]) -> Iterator[InstallTarget]:
    environment: dict[str, str] = {}
    prefixed = False
    while words:
        assignment = _ENV_ASSIGN.fullmatch(words[0])
        if assignment:
            environment[assignment[1]] = assignment[2]
        elif prefixed and words[0] in _SUDO_VALUES:
            words = words[1:]
        elif words[0] not in _PREFIXES and not (prefixed and words[0].startswith("-")):
            break
        else:
            prefixed = True
        words = words[1:]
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
        for name in packages or [""]:
            if not name or _NAMES[manager.ecosystem].fullmatch(name):
                target = _from_url(f"git+{repository.removeprefix('git+')}", name, manager.ecosystem, manager_name)
                if target:
                    yield target
        return
    version = _version(next((values[option] for option in ("-v", "--version", "--vers") if option in values), ""))
    for word in packages:
        target = _target(word, manager.ecosystem, manager_name, index)
        if target:
            yield InstallTarget(
                target.name, target.version or version, target.ecosystem, target.manager, target.source, target.host,
            )


def install_targets(command: str) -> list[InstallTarget]:
    """Return each package the install commands in *command* name, in order."""
    return list(dict.fromkeys(
        target for words in segment_words(command) for target in _installs(words)
    ))


def is_named(target: InstallTarget, texts: Sequence[str]) -> bool:
    """Return True when one of *texts* has the package's name as a whole word.

    PyPI treats ``-``, ``_`` and ``.`` alike. A path such as a Go module or a
    repository is also named by its last part.
    """
    names = [target.name]
    if "/" in target.name and not target.name.startswith("@"):
        parts = [part for part in target.name.split("/") if not re.fullmatch(r"v[0-9]+", part)]
        names.append(parts[-1])
    for name in names:
        words = re.split(r"[-_.]+", name) if target.ecosystem == "pypi" else [name]
        pattern = re.compile(
            r"(?<![\w.@/-])" + r"[-_.]+".join(map(re.escape, words)) + r"(?![\w-])", re.IGNORECASE,
        )
        if any(pattern.search(text) for text in texts):
            return True
    return False


__all__ = ["InstallTarget", "install_targets", "is_named"]
