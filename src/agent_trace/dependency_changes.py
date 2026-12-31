"""Compare what the manifests and lockfiles of a change declare, before and after.

:func:`dependency_changes` reads each manifest at the two ends of a git range
and returns the packages that were added, removed or changed, the lockfiles
that changed, and the hosts of new package sources. ``review`` joins them with
the prompts and the installs of the session.

The files come from the change under review, so their text is not trusted. As
in :mod:`agent_trace.installed_packages`, a name, version or host is returned
only when it has the form the ecosystem allows. A URL gives its host and
nothing else.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree

from .capture_settings import config_lines
from .installed_packages import (
    _LOCAL_SCHEMES,
    _NAMES,
    _NPM_HOSTS,
    _PIP_INDEX,
    _REPOSITORY,
    _URL,
    UNKNOWN_HOST,
    InstallTarget,
    _from_url,
    _index_host,
    _npm,
    _target,
    _version,
    package_key,
)
from .line_attribution import _blob_sizes, _git_bytes, _read_blobs

try:
    import tomllib as _tomllib
except ImportError:  # Python 3.10
    _tomllib = None

# A larger manifest is listed as unread.
MAX_MANIFEST_BYTES = 1_000_000
# Read of all manifests together, both ends, in path order.
MAX_TOTAL_BYTES = 10_000_000
# Manifests compared, and changes, lockfiles and sources listed.
MAX_MANIFESTS = 200
MAX_LISTED = 200
# Many entries can share a group name or a Maven property, so a long one is cut or not filled in.
_MAX_SHARED_CHARS = 200
# Versions shown of a package that one manifest lists many times.
_MAX_VERSIONS = 5
# Up to Python 3.14, tomllib takes quadratic time for a key with many dots. A key is on one line.
_MAX_LINE_DOTS = 500


class _Unreadable(Exception):
    """A manifest that cannot be compared. The message says why."""


@dataclass(frozen=True)
class _Entry:
    """One package a manifest names.

    ``section`` is the part of the manifest that lists it, such as
    ``devDependencies``, or "". ``text`` is the whole entry and where it is, to
    compare and never to show.
    """

    target: InstallTarget
    text: str
    section: str = ""


@dataclass
class _Manifest:
    entries: list[_Entry] = field(default_factory=list)
    hosts: list[str] = field(default_factory=list)

    def add(self, target: InstallTarget | None, text: Any, section: str = "", group: str = "") -> None:
        """Add an entry of *section*. *group* is a name the author chose for a part of it."""
        if target is not None and _NAMES[target.ecosystem].fullmatch(target.name):
            shown = text if isinstance(text, str) else json.dumps(text, sort_keys=True, default=str)
            # Spaces and another spelling of the name change nothing.
            shown = "".join(shown.removeprefix(target.name).split())
            text = json.dumps([section, group[:_MAX_SHARED_CHARS], shown])
            self.entries.append(_Entry(target, text, section))

    def index(self, url: Any, ecosystem: str) -> None:
        host = _index_host(url, ecosystem) if isinstance(url, str) else ""
        if host:
            self.hosts.append(host)


def _table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _tables(value: Any) -> list[dict[str, Any]]:
    """Return the tables in *value*, which can be one table or an array of them."""
    return [item for item in (value if isinstance(value, list) else [value]) if isinstance(item, dict)]


def _strings(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _toml(text: str) -> dict[str, Any]:
    if _tomllib is None:
        raise _Unreadable("reading TOML needs Python 3.11 or later")
    if any(line.count(".") > _MAX_LINE_DOTS for line in text.split("\n")):
        raise _Unreadable(f"has a line with more than {_MAX_LINE_DOTS} dots")
    try:
        return _tomllib.loads(text)
    except (ValueError, RecursionError):
        raise _Unreadable("not valid TOML") from None


def _located(target: InstallTarget, spec: Mapping[str, Any], indexes: Mapping[str, str]) -> InstallTarget:
    """Return *target* from where a table such as ``{git = URL}`` says it is."""
    if spec.get("path") or spec.get("file") or spec.get("workspace") is True and target.ecosystem == "pypi":
        return replace(target, source="path", host="")
    for key in ("git", "url"):
        url = spec.get(key)
        if isinstance(url, str):
            found = _from_url(f"git+{url}" if key == "git" else url, target.name, target.ecosystem, "")
            return replace(target, source=found.source, host=found.host) if found else replace(target, source="path")
    named = next((spec[key] for key in ("source", "registry", "index") if isinstance(spec.get(key), str)), None)
    return target if named is None else replace(target, host=indexes.get(named, UNKNOWN_HOST))


def _table_entries(
    manifest: _Manifest, packages: Any, ecosystem: str, indexes: Mapping[str, str], section: str, group: str = "",
) -> None:
    """Add the packages of a table such as ``[dependencies]``, by name."""
    for name, value in _table(packages).items():
        for spec in value if isinstance(value, list) else [value]:
            if isinstance(spec, str):
                spec = {"version": spec}
            if not isinstance(spec, dict):
                continue
            # ``package`` is the crate that a Cargo entry with another name stands for.
            renamed = spec.get("package")
            version = spec.get("version")
            target = InstallTarget(
                renamed if ecosystem == "cargo" and isinstance(renamed, str) else name,
                _version(version) if isinstance(version, str) else "", ecosystem, "",
            )
            manifest.add(_located(target, spec, indexes), spec, section, group)


def _indexes(manifest: _Manifest, sources: Any, ecosystem: str) -> dict[str, str]:
    """Add the hosts of tables with a ``url``, and return them by the table's ``name``."""
    hosts = {}
    for source in _tables(sources):
        url = source.get("url")
        manifest.index(url, ecosystem)
        if isinstance(source.get("name"), str) and isinstance(url, str):
            hosts[source["name"]] = _index_host(url, ecosystem)
    return hosts


def _pyproject(text: str) -> _Manifest:
    data = _toml(text)
    manifest = _Manifest()
    project = _table(data.get("project"))
    tool = _table(data.get("tool"))
    uv, poetry, pdm = (_table(tool.get(name)) for name in ("uv", "poetry", "pdm"))
    indexes = {
        **_indexes(manifest, uv.get("index"), "pypi"),
        **_indexes(manifest, poetry.get("source"), "pypi"),
        **_indexes(manifest, pdm.get("source"), "pypi"),
        # Poetry's own name for the default registry.
        "pypi": "", "PyPI": "",
    }
    for url in (uv.get("index-url"), *_strings(uv.get("extra-index-url"))):
        manifest.index(url, "pypi")
    sources = {}
    for name, tables in _table(uv.get("sources")).items():
        # The first table that applies says where uv takes the package from.
        source = next(iter(_tables(tables)), None)
        if source is not None:
            located = _located(InstallTarget(name, "", "pypi", ""), source, indexes)
            # A hash, because many requirements can name one long table.
            digest = hashlib.sha256(json.dumps(source, sort_keys=True, default=str).encode()).hexdigest()
            sources[package_key(name, "pypi")] = located, digest
    groups = (
        ("project.optional-dependencies", project.get("optional-dependencies")),
        ("dependency-groups", data.get("dependency-groups")),
        ("tool.pdm.dev-dependencies", pdm.get("dev-dependencies")),
    )
    lists = [
        ("project.dependencies", "", project.get("dependencies")),
        *((section, group, listed) for section, table in groups for group, listed in _table(table).items()),
        ("build-system.requires", "", _table(data.get("build-system")).get("requires")),
        ("tool.uv.dev-dependencies", "", uv.get("dev-dependencies")),
    ]
    for section, group, requirement in (
        (section, group, item.strip()) for section, group, listed in lists for item in _strings(listed)
    ):
        target = _target(requirement, "pypi", "", "")
        if target is None:
            continue
        if package_key(target.name, "pypi") in sources:
            located, digest = sources[package_key(target.name, "pypi")]
            target = replace(target, source=located.source, host=located.host)
            requirement = f"{requirement} {digest}"
        manifest.add(target, requirement, section, group)
    tables = [("tool.poetry." + name, "", poetry.get(name)) for name in ("dependencies", "dev-dependencies")]
    for group, table in _table(poetry.get("group")).items():
        tables.append(("tool.poetry.group", group, _table(table).get("dependencies")))
    for section, group, packages in tables:
        named = {name: spec for name, spec in _table(packages).items() if name.lower() != "python"}
        _table_entries(manifest, named, "pypi", indexes, section, group)
    return manifest


def _pipfile(text: str) -> _Manifest:
    data = _toml(text)
    manifest = _Manifest()
    indexes = _indexes(manifest, data.get("source"), "pypi")
    for section in ("packages", "dev-packages"):
        _table_entries(manifest, data.get(section), "pypi", indexes, section)
    return manifest


def _cargo(text: str) -> _Manifest:
    data = _toml(text)
    manifest = _Manifest()
    owners = [("", "", data), ("workspace.", "", data.get("workspace"))]
    owners += [("target.", platform, table) for platform, table in _table(data.get("target")).items()]
    for prefix, platform, owner in owners:
        for section in ("dependencies", "dev-dependencies", "build-dependencies"):
            packages = _table(owner).get(section)
            _table_entries(manifest, packages, "cargo", {"crates-io": ""}, prefix + section, platform)
    return manifest


# A comment starts a line or follows a space: ``lib @ git+https://host/lib#egg=lib`` has none.
_REQUIREMENT_COMMENT = re.compile(r"(?:^|\s)#.*")


def _requirements(text: str) -> _Manifest:
    manifest = _Manifest()
    for raw in re.sub(r"\\\r?\n", " ", text).splitlines():
        line = _REQUIREMENT_COMMENT.sub("", raw).strip()
        if line.startswith("-"):
            option, value = re.fullmatch(r"([^\s=]*)[\s=]*(.*)", line).groups()
            if option in _PIP_INDEX:
                manifest.index(value, "pypi")
            if option not in ("-e", "--editable"):
                continue
            line = value
        # Options of one requirement, such as ``--hash``.
        line = line.partition(" --")[0].strip()
        if line:
            manifest.add(_target(line, "pypi", "", ""), line)
    return manifest


def _npm_target(name: str, value: str) -> InstallTarget | None:
    if value.startswith((*_LOCAL_SCHEMES, "./", "../", "/", "~/")):
        return InstallTarget(name, "", "npm", "", "path")
    hosted = re.fullmatch(r"(?:(github|gitlab|bitbucket):)?([^#@:\s]+)(?:#.*)?", value)
    if hosted and _REPOSITORY.fullmatch(hosted[2]):
        return InstallTarget(name, "", "npm", "", "git", _NPM_HOSTS[hosted[1] or "github"])
    if _URL.match(value):
        return _from_url(value, name, "npm", "")
    if value.startswith("npm:"):
        # An alias: the package is the one the value names.
        name, value, _ = _npm(value)
    return InstallTarget(name, _version(value), "npm", "")


def _package_json(text: str) -> _Manifest:
    try:
        data = _table(json.loads(text))
    except (ValueError, RecursionError):
        raise _Unreadable("not valid JSON") from None
    manifest = _Manifest()
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        for name, value in _table(data.get(section)).items():
            if isinstance(value, str):
                manifest.add(_npm_target(name, value.strip()), value, section)
    return manifest


# pip reads requirements files with str.splitlines(), so _requirements does
# too. npm ends a line at CR or LF, and Go and Ruby at LF. None of them ends
# one at U+000C or the other characters str.splitlines() also ends a line
# at: they keep such a character inside a comment, and elsewhere read it as
# a space or as text, or refuse it. So their readers here split with
# config_lines: a gem written as gem<U+000C>"name" is kept, and text those
# tools keep in a comment is not read as a line.
def _npmrc(text: str) -> _Manifest:
    manifest = _Manifest()
    for line in config_lines(text):
        key, _, value = line.partition("=")
        if key.strip().rpartition(":")[2] == "registry":
            manifest.index(value.strip().strip("\"'"), "npm")
    return manifest


def _go_mod(text: str) -> _Manifest:
    manifest = _Manifest()
    block = False
    for raw in config_lines(text):
        line, _, comment = raw.partition("//")
        words = line.split()
        if block and words[:1] == [")"]:
            block = False
        elif words[:2] in (["require", "("], ["require("]):
            block = True
        elif comment.strip().startswith("indirect"):
            # Needed by another module, which is what a lockfile holds elsewhere.
            continue
        else:
            words = words if block else words[1:] if words[:1] == ["require"] else []
            if len(words) == 2:
                manifest.add(InstallTarget(words[0].strip('"'), _version(words[1]), "go", ""), words[1])
    return manifest


_GEM = re.compile(r"""\s*gem[\s(]\s*(['"])([^'"]+)\1()""")
# Each run of spaces has one place to match, so that a long one takes no quadratic time.
_GEM_VERSION = re.compile(r"""\s*,\s*(?:\[\s*)?(['"])([^'"]*)\1(?!\s*(?:\]\s*)?=>)(?:\s*\])?""")
_GEM_OPTION = re.compile(r"""(?::(\w+)\s*=>|\b(\w+):)\s*(['"])([^'"]+)\3""")
_GEM_SOURCE = re.compile(r"""\s*source[\s(]\s*(['"])([^'"]+)\1""")
_GEM_GROUPS = re.compile(r"""(?::groups?\s*=>|\bgroups?:)\s*(\[[^\[\]]*\]|[:'"][^\s,)]+)""")
_GEM_BLOCKS = frozenset({"if", "unless", "case", "begin", "def", "class", "module", "while", "until", "for"})


def _gem_groups(*texts: str) -> str:
    """Return the group names in *texts*, in one order whatever the order of the file."""
    return " ".join(sorted({name for text in texts for name in re.findall(r"\w+", text)}))[:_MAX_SHARED_CHARS]


def _gemfile(text: str) -> _Manifest:
    manifest = _Manifest()
    # The names of the groups that apply in each open block.
    blocks = [""]
    for line in config_lines(text):
        words = line.partition("#")[0].replace("(", " ").split()
        if "do" in words:
            named = " ".join(words[1:words.index("do")]) if words[0] == "group" else ""
            blocks.append(_gem_groups(blocks[-1], named))
        elif words[:1] == ["end"]:
            blocks = blocks[:-1] or [""]
        elif words and words[0] in _GEM_BLOCKS and words[-1] != "end":
            blocks.append(blocks[-1])
        source = _GEM_SOURCE.match(line)
        if source:
            manifest.index(source[2], "rubygems")
        gem = _GEM.match(line)
        if not gem:
            continue
        versions, end = [], gem.start(3)
        while found := _GEM_VERSION.match(line, end):
            versions.append(found[2])
            end = found.end()
        options = {found[1] or found[2]: found[4] for found in _GEM_OPTION.finditer(line, end)}
        target = InstallTarget(gem[2], _version(", ".join(versions)), "rubygems", "")
        hosted = next((name for name in _NPM_HOSTS if name in options), "")
        if hosted:
            target = replace(target, source="git", host=_NPM_HOSTS[hosted])
        elif "source" in options:
            target = replace(target, host=_index_host(options["source"], "rubygems"))
        else:
            target = _located(target, options, {})
        inline = _GEM_GROUPS.search(line, end)
        groups = _gem_groups(blocks[-1], inline[1] if inline else "")
        manifest.add(target, [versions, options], "group" if groups else "", groups)
    return manifest


_PROPERTY = re.compile(r"\$\{([^}]{1,200})\}")
_MAVEN_SCOPES = frozenset({"compile", "provided", "runtime", "test", "system", "import"})


def _pom(text: str) -> _Manifest:
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        # Maven's own files have none, and entities can make a small file huge.
        raise _Unreadable("has a document type")
    try:
        root = ElementTree.fromstring(text)
    except (ElementTree.ParseError, ValueError):
        raise _Unreadable("not valid XML") from None

    def children(element: ElementTree.Element) -> dict[str, ElementTree.Element]:
        return {str(child.tag).rpartition("}")[2]: child for child in element}

    def value(element: ElementTree.Element | None) -> str:
        return ((element.text or "") if element is not None else "").strip()

    top = children(root)
    properties = {
        name: found for name, child in children(top["properties"]).items()
        if len(found := value(child)) <= _MAX_SHARED_CHARS
    } if "properties" in top else {}
    manifest = _Manifest()
    # Each element in the order of the file, and the part of the file that holds it.
    waiting = [(root, "")]
    while waiting:
        element, part = waiting.pop()
        kind = str(element.tag).rpartition("}")[2]
        if kind in ("dependencyManagement", "plugin", "parent"):
            part = kind
        waiting += [(child, part) for child in reversed(element)]
        if kind in ("repository", "pluginRepository"):
            manifest.index(value(children(element).get("url")), "maven")
        elif kind in ("dependency", "parent"):
            parts = children(element)
            group, artifact, version, scope, optional, *rest = (
                _PROPERTY.sub(lambda found: properties.get(found[1], found[0]), value(parts.get(name)))
                for name in ("groupId", "artifactId", "version", "scope", "optional", "type", "classifier")
            )
            target = InstallTarget(f"{group}:{artifact}", _version(version), "maven", "")
            # Without a scope Maven takes compile, and without optional false.
            scope, optional = scope or "compile", optional or "false"
            section = part or (scope if scope in _MAVEN_SCOPES - {"compile"} else "")
            manifest.add(target, [version, scope, optional, *rest], section)
    return manifest


# File name pattern -> ecosystem and reader. The first match counts.
_MANIFESTS: tuple[tuple[str, str, Callable[[str], _Manifest]], ...] = (
    ("pyproject.toml", "pypi", _pyproject),
    ("*requirements*.txt", "pypi", _requirements),
    ("Pipfile", "pypi", _pipfile),
    ("package.json", "npm", _package_json),
    (".npmrc", "npm", _npmrc),
    ("Cargo.toml", "cargo", _cargo),
    ("go.mod", "go", _go_mod),
    ("Gemfile", "rubygems", _gemfile),
    ("pom.xml", "maven", _pom),
)
_LOCKFILES = {
    "poetry.lock": ("pypi", "poetry"),
    "uv.lock": ("pypi", "uv"),
    "pdm.lock": ("pypi", "pdm"),
    "Pipfile.lock": ("pypi", "pipenv"),
    "package-lock.json": ("npm", "npm"),
    "npm-shrinkwrap.json": ("npm", "npm"),
    "yarn.lock": ("npm", "yarn"),
    "pnpm-lock.yaml": ("npm", "pnpm"),
    "bun.lock": ("npm", "bun"),
    "bun.lockb": ("npm", "bun"),
    "Cargo.lock": ("cargo", "cargo"),
    "go.sum": ("go", "go"),
    "Gemfile.lock": ("rubygems", "bundler"),
    "pylock.toml": ("pypi", "pylock"),
}
# The standard Python lockfile can have a name of its own, such as ``pylock.dev.toml``.
_PYLOCK = re.compile(r"pylock\.[^.]+\.toml")
# Folders that hold the files of installed packages.
_INSTALLED_FOLDERS = frozenset({"node_modules", "site-packages", "vendor"})


def _reader(path: str) -> tuple[str, Callable[[str], _Manifest]] | None:
    name = posixpath.basename(path)
    found = next(((eco, read) for pattern, eco, read in _MANIFESTS if fnmatchcase(name, pattern)), None)
    if found is None and name.endswith(".txt") and posixpath.basename(posixpath.dirname(path)) == "requirements":
        return "pypi", _requirements
    return found


def _lockfile(path: str) -> tuple[str, str] | None:
    """Return the ecosystem and the package manager of the lockfile *path*."""
    name = posixpath.basename(path)
    return _LOCKFILES.get("pylock.toml" if _PYLOCK.fullmatch(name) else name)


def is_dependency_file(path: str) -> bool:
    """Tell whether *path* is a manifest, lockfile or registry config that is compared."""
    if _INSTALLED_FOLDERS & set(path.split("/")[:-1]):
        return False
    return _lockfile(path) is not None or _reader(path) is not None


@dataclass(frozen=True)
class _Changed:
    """One regular file of the diff, with its blob at each end or ""."""

    path: str
    old: str
    new: str

    @property
    def change(self) -> str:
        return "changed" if self.old and self.new else "added" if self.new else "removed"


def _changed_files(spec: str, cwd: str | None) -> list[_Changed] | None:
    out = _git_bytes(["diff", "--raw", "--no-abbrev", "--no-renames", "--no-ext-diff", "-z", spec, "--"], cwd)
    if out is None:
        return None
    parts = out.decode("utf-8", "replace").split("\0")
    files = []
    for header, path in zip(parts[::2], parts[1::2]):
        old_mode, new_mode, old, new, *_ = header.lstrip(":").split()
        # The blob of a symbolic link is a path, and a submodule has none.
        found = _Changed(
            path, old if old_mode.startswith("100") else "", new if new_mode.startswith("100") else "",
        )
        if (found.old or found.new) and is_dependency_file(path):
            files.append(found)
    return files


def _merged(entries: Iterable[_Entry]) -> dict[str, _Entry]:
    """Return one entry for each package. One listed twice gets both versions."""
    grouped: dict[str, list[_Entry]] = {}
    for entry in entries:
        grouped.setdefault(package_key(entry.target.name, entry.target.ecosystem), []).append(entry)
    merged = {}
    for key, listed in grouped.items():
        versions = list(dict.fromkeys(entry.target.version for entry in listed if entry.target.version))
        # A source that is not the registry is the one to know about.
        target = next((entry.target for entry in listed if entry.target.source != "registry" or entry.target.host),
                      listed[0].target)
        merged[key] = _Entry(
            replace(target, version=" or ".join(versions[:_MAX_VERSIONS])),
            "\n".join(sorted({entry.text for entry in listed})),
            ", ".join(sorted({entry.section for entry in listed if entry.section})),
        )
    return merged


# A version that stands for exactly one release.
_PINNED = {
    "pypi": re.compile(r"={2,3}\s*([0-9][A-Za-z0-9.+!-]*)"),
    "npm": re.compile(r"=?([0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9.+-]*)"),
    "cargo": re.compile(r"=\s*([0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9.+-]*)"),
    "go": re.compile(r"(v[0-9][A-Za-z0-9.+-]*)"),
    "rubygems": re.compile(r"(?:=\s*)?([0-9][A-Za-z0-9.]*)"),
    "maven": re.compile(r"([0-9][A-Za-z0-9.+-]*)"),
}
_PURL_TYPES = {"go": "golang", "rubygems": "gem"}


def package_url(target: InstallTarget) -> str | None:
    """Return the package URL (purl) of *target*, with its version when that is one release.

    None for a package from elsewhere than the default registry, which is what
    a purl without a repository stands for.
    """
    if target.source != "registry" or target.host:
        return None
    name = package_key(target.name, "pypi") if target.ecosystem == "pypi" else target.name
    path = "/".join(quote(part, safe="") for part in name.replace(":", "/").split("/"))
    pinned = _PINNED[target.ecosystem].fullmatch(target.version)
    version = f"@{quote(pinned[1], safe='')}" if pinned else ""
    return f"pkg:{_PURL_TYPES.get(target.ecosystem, target.ecosystem)}/{path}{version}"


@dataclass(frozen=True)
class PackageChange:
    """One package whose entry in *manifest* differs between the two ends."""

    manifest: str
    old: InstallTarget | None
    new: InstallTarget | None
    old_section: str | None = None
    new_section: str | None = None

    @property
    def target(self) -> InstallTarget:
        found = self.new or self.old
        assert found is not None
        return found

    def facts(self) -> dict[str, Any]:
        target = self.target
        return {
            "name": target.name,
            "ecosystem": target.ecosystem,
            "change": "changed" if self.old and self.new else "added" if self.new else "removed",
            "old_version": self.old.version if self.old else None,
            "new_version": self.new.version if self.new else None,
            "old_section": self.old_section,
            "new_section": self.new_section,
            "source": target.source,
            "host": target.host,
            "purl": package_url(target),
            "manifest": self.manifest,
        }


@dataclass(frozen=True)
class DependencyChanges:
    """What :func:`dependency_changes` found, in path order.

    ``packages`` holds the first :data:`MAX_LISTED` of ``packages_count``.
    """

    packages: tuple[PackageChange, ...]
    packages_count: int
    lockfiles: tuple[dict[str, Any], ...] = ()
    sources: tuple[dict[str, str], ...] = ()
    unread: tuple[dict[str, str], ...] = ()


def _compare(
    file: _Changed, contents: Mapping[str, bytes], large: set[str],
) -> tuple[list[PackageChange], list[dict[str, str]]]:
    ecosystem, read = _reader(file.path) or ("", _requirements)
    sides = []
    for blob in (file.old, file.new):
        if blob in large:
            raise _Unreadable(f"larger than {MAX_MANIFEST_BYTES:,} bytes")
        if blob and blob not in contents:
            raise _Unreadable("git could not read it")
        sides.append(read(contents[blob].decode("utf-8-sig", "replace")) if blob else _Manifest())
    old, new = (_merged(side.entries) for side in sides)
    packages = []
    for key in sorted({*old, *new}):
        before, after = old.get(key), new.get(key)
        if before is None or after is None or before.text != after.text:
            packages.append(PackageChange(
                file.path, before and before.target, after and after.target,
                before and before.section, after and after.section,
            ))
    added = sorted(set(sides[1].hosts) - set(sides[0].hosts))
    return packages, [{"path": file.path, "ecosystem": ecosystem, "host": host} for host in added]


def _lockfiles(files: list[_Changed], spec: str, cwd: str | None) -> Iterator[dict[str, Any]]:
    locks = [file for file in files if _lockfile(file.path)][:MAX_LISTED]
    manifests = [
        (found[0], posixpath.dirname(file.path)) for file in files
        if (found := _reader(file.path)) and posixpath.basename(file.path) != ".npmrc"
    ]
    before = _lockfiles_before([file.path for file in locks if file.change == "added"], spec, cwd)
    for file in locks:
        folder = posixpath.dirname(file.path)
        ecosystem, manager = _lockfile(file.path) or ("", "")
        yield {
            "path": file.path,
            "ecosystem": ecosystem,
            "manager": manager,
            "change": file.change,
            # The lockfile of a workspace is above the manifests of its packages.
            "manifest_changed": any(
                eco == ecosystem and (not folder or where == folder or where.startswith(f"{folder}/"))
                for eco, where in manifests
            ),
            "replaces": sorted(
                posixpath.basename(path) for path in before
                if file.change == "added" and posixpath.dirname(path) == folder
                and _LOCKFILES[posixpath.basename(path)][0] == ecosystem
                and _LOCKFILES[posixpath.basename(path)][1] != manager
            ),
        }


def _lockfiles_before(added: list[str], spec: str, cwd: str | None) -> list[str]:
    """Return the lockfiles the base has next to those in *added*."""
    if not added:
        return []
    ends = [end or "HEAD" for end in spec.split("...", 1)]
    base = (_git_bytes(["merge-base", *ends], cwd) or b"").decode("ascii", "replace").strip()
    if not base:
        return []
    wanted = sorted({posixpath.join(posixpath.dirname(path), name) for path in added for name in _LOCKFILES})
    out = _git_bytes(["--literal-pathspecs", "ls-tree", "--full-tree", "--name-only", "-z", base, "--", *wanted], cwd)
    return [path for path in (out or b"").decode("utf-8", "replace").split("\0") if path]


def dependency_changes(spec: str, cwd: str | None = None) -> DependencyChanges | None:
    """Return the dependency changes between the merge base and the head of *spec* (``A...B``).

    None means that git could not compare the two.
    """
    files = _changed_files(spec, cwd)
    if files is None:
        return None
    manifests = [file for file in files if _reader(file.path)]
    unread = [
        {"path": file.path, "reason": f"only {MAX_MANIFESTS} manifests are read"} for file in manifests[MAX_MANIFESTS:]
    ]
    manifests = manifests[:MAX_MANIFESTS]
    blobs = sorted({blob for file in manifests for blob in (file.old, file.new) if blob})
    sizes = (_blob_sizes(blobs, cwd) or {}) if blobs else {}
    large = {blob for blob, size in sizes.items() if size > MAX_MANIFEST_BYTES}
    left, wanted, compared = MAX_TOTAL_BYTES, set(), []
    for file in manifests:
        # Copies of one file count each time, because each is parsed.
        ends = {blob for blob in (file.old, file.new) if blob in sizes and blob not in large}
        cost = sum(sizes[blob] for blob in ends)
        if cost > left:
            unread.append({"path": file.path, "reason": f"only {MAX_TOTAL_BYTES:,} bytes of manifests are read"})
            continue
        left -= cost
        wanted |= ends
        compared.append(file)
    contents = (_read_blobs(sorted(wanted), cwd) or {}) if wanted else {}
    packages: list[PackageChange] = []
    count = 0
    sources: list[dict[str, str]] = []
    for file in compared:
        try:
            found, hosts = _compare(file, contents, large)
        except _Unreadable as error:
            unread.append({"path": file.path, "reason": str(error)})
            continue
        packages += found[:MAX_LISTED - len(packages)]
        count += len(found)
        sources += hosts
    return DependencyChanges(
        tuple(packages), count, tuple(_lockfiles(files, spec, cwd)), tuple(sources), tuple(unread),
    )


__all__ = [
    "MAX_LISTED",
    "DependencyChanges",
    "PackageChange",
    "dependency_changes",
    "is_dependency_file",
    "package_url",
]
