"""Explicit, local review of existing project stores for a manual push."""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

from . import login, push, push_controls
from .fileutil import has_untrusted_symlink
from .inert import inert
from .store import DEFAULT_TRACE_DIR, TraceStore

_PRUNE = {"node_modules", "vendor", "venv", "__pycache__", "build", "dist",
          "target", "coverage", "bower_components", "DerivedData"}
_Stores = list[tuple[TraceStore, dict[str, str]]]


def _skip(name: str) -> bool:
    return name.startswith(".") or name in _PRUNE


def _directory(path: Path) -> bool:
    return not path.is_symlink() and not has_untrusted_symlink(path) and path.is_dir()


def _workspace_check() -> None:
    if os.environ.get("AGENT_STRACE_WORKSPACE"):
        raise push.PushError("project discovery and --all require flat stores; unset AGENT_STRACE_WORKSPACE")


def _find(roots: list[str]) -> tuple[list[Path], dict[Path, set[str] | None]]:
    """Scan only named roots. Never recurse into a trace store."""
    def failed(exc: OSError) -> None:
        raise exc

    scopes: list[Path] = []
    found: dict[Path, set[str] | None] = {}
    for value in roots:
        if not value:
            raise push.PushError("give a directory after --discover")
        root = Path(value).expanduser().absolute()
        if not _directory(root):
            raise push.PushError(f"not a safe directory for --discover: {inert(root)}")
        root = Path(os.path.abspath(root))
        if root.name == DEFAULT_TRACE_DIR:
            scopes.append(root.parent)
            found[root] = None
            continue
        scopes.append(root)
        for folder, dirs, _ in os.walk(root, onerror=failed):
            parent = Path(folder)
            if DEFAULT_TRACE_DIR in dirs:
                path = parent / DEFAULT_TRACE_DIR
                if not path.is_symlink():
                    found[path] = None
            dirs[:] = [d for d in dirs if not _skip(d) and not (parent / d).is_symlink()]
    return scopes, found


def _under_roots(path: Path, roots: list[Path]) -> bool:
    return any(path.is_relative_to(root) and not any(map(_skip, path.relative_to(root).parts))
               for root in roots)


def _collect(stores: dict[Path, set[str] | None], settings: push.Settings, out,
             roots: list[Path] | None = None) -> _Stores:
    """Validate *all* stores before the first request. Count IDs even in excluded projects.

    Nothing of a project turned off in push.json is sent, so its
    configuration is not read: its sessions are kept, for the review to list
    and for push to count as turned off. A store's own configuration is read
    first, unless every session here is of a project turned off: then it is
    read only when one of their directories is missing, so that a store
    turned off in it is skipped, not refused.
    """
    occurrences: Counter[str] = Counter()
    result: _Stores = []
    enabled: dict[Path, bool] = {}

    def allowed(directory: Path, what: str = "") -> bool:
        if directory not in enabled:
            enabled[directory] = push.project_allows_upload(directory, settings.endpoint, what=what)
            if not enabled[directory]:
                out.write(f"Skipping {inert(directory)}: uploads are disabled by project configuration.\n")
        return enabled[directory]

    for path, reviewed in sorted(stores.items()):
        if path.name != DEFAULT_TRACE_DIR or not _directory(path):
            raise push.PushError("missing or unsafe trace store; review projects again with --discover")
        store = TraceStore(path, read_only=True, use_workspace_env=False)
        fallback = login.project_fallback(store)
        candidates = []
        for meta in store.list_sessions():
            occurrences[meta.session_id] += 1
            project = login.session_project(meta, fallback)
            if reviewed is not None and project not in reviewed:
                continue
            directory = Path(project)
            if roots is not None and not _under_roots(directory, roots):
                continue
            candidates.append((meta.session_id, project, directory,
                               push_controls.excluded(settings.projects, project)))

        what = f"store {inert(path)}"
        pairs: dict[str, str] = {}
        if (not candidates or not all(off for *_, off in candidates)) and not allowed(path.parent, what):
            candidates = []
        for session_id, project, directory, off in candidates:
            if directory not in enabled and not _directory(directory):
                if reviewed is None:
                    continue
                if not allowed(path.parent, what):
                    # A store turned off in its configuration is skipped, whatever it holds.
                    pairs = {}
                    break
                raise push.PushError("missing or unsafe project directory; review again with --discover")
            if off or allowed(directory):
                pairs[session_id] = project
        result.append((store, pairs))

    duplicates = {sid for sid, count in occurrences.items() if count > 1}
    if duplicates:
        out.write(f"Warning: {len(duplicates)} duplicate session IDs across stores. "
                  "push --all skips every copy.\n")
    # Keep duplicate-only stores in the review so every --all still sees the collision.
    if duplicates and roots is None:
        for _, pairs in result:
            for sid in duplicates.intersection(pairs):
                del pairs[sid]
    return [(store, pairs) for store, pairs in result if pairs]


def _saved_path(value: object) -> Path:
    if not isinstance(value, str) or not os.path.isabs(value) or os.path.normpath(value) != value:
        raise push.PushError("invalid path in project_stores; review again with --discover")
    return Path(value)


def reviewed_stores(settings: push.Settings, out) -> _Stores:
    """Return exact session/project pairs matching the most recent review."""
    _workspace_check()
    saved = settings.project_stores
    if not isinstance(saved, dict) or not saved:
        raise push.PushError("no reviewed stores; run agent-strace push --discover DIR first")
    stores: dict[Path, set[str] | None] = {}
    try:
        for name, projects in saved.items():
            if not isinstance(projects, list) or not projects:
                raise push.PushError("invalid project_stores; review again with --discover")
            stores[_saved_path(name)] = {str(_saved_path(p)) for p in projects}
        return _collect(stores, settings, out)
    except (OSError, ValueError, RuntimeError):
        raise push.PushError("could not read reviewed stores safely; review again with --discover") from None


def discover(args, settings: push.Settings, out, err) -> int:
    """Review every age of saved session. Never sign in, upload or start automatic pushes."""
    _workspace_check()
    path = login.push_file()
    try:
        if not args.dry_run:
            if settings.problem or not settings.key:
                raise push.PushError(settings.problem or "sign in with agent-strace login first")
            before = login.read_push_file(path)
            if (not before or before.get("key") != settings.key
                    or login._usable_endpoint(before.get("endpoint")) != settings.endpoint
                    or before.get("projects", {}) != settings.projects
                    or before.get("project_stores") != settings.project_stores):
                raise push.PushError("login changed; review again with --discover")
        roots, stores = _find(args.discover)
        rows = _collect(stores, settings, out, roots)
        counts = Counter(p for _, pairs in rows for p in pairs.values())
        projects = [
            login.Project(p, count, upload=not push_controls.excluded(settings.projects, p))
            for p, count in sorted(counts.items())
        ]
        out.write(f"Found {len(projects)} projects in {len(rows)} stores. This includes older sessions.\n")
        for store, pairs in rows:
            for project in sorted(set(pairs.values()) - {login.project_fallback(store)}):
                out.write(f"Sessions for {inert(project)} also use {inert(store.storage_root)}.\n")
        if args.dry_run:
            for line in login._project_lines(projects):
                out.write(line + "\n")
            out.write("Dry run: nothing was saved or sent.\n")
            return 0
        if not rows:
            out.write("No eligible sessions. The saved selection is unchanged.\n")
            return 0
        out.write("This review replaces the set of stores for push --all. It sends nothing.\n")
        if settings.auto_push:
            out.write("Turning a project on or off also changes automatic uploads for that directory.\n")
        login.choose_projects(projects, "the discovered stores", accept=False, out=out, all_history=True)
        with login._locked(path, "agent-strace push --discover"):
            if login.read_push_file(path) != before:
                raise push.PushError("login or project choices changed during review; run --discover again")
            choices = before.setdefault("projects", {})
            for project in projects:
                push_controls.set_project(choices, project.directory, project.upload)
            before["project_stores"] = {
                str(store.storage_root): sorted(set(pairs.values())) for store, pairs in rows
            }
            login._write_push_file(path, before)
    except login.LoginError as exc:
        raise push.PushError(str(exc), exc.code) from None
    except (login._UnreadablePushFile, OSError, RuntimeError, ValueError):
        raise push.PushError("could not safely read the directories or save the project choices") from None
    out.write("Saved the reviewed stores. Nothing sent. Preview with agent-strace push --all --dry-run.\n")
    return 0
