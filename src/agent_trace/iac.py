"""Infrastructure-as-code support for agent-trace.

Reads ``.agent-strace.yaml`` (or a custom path) and applies the declared
configuration to a local store or a hosted collector via HTTP.

Supported config sections:
    workspaces:   list of workspace IDs to create
    identities:   agent identities (name, team, workspace)
    team_budgets: team spending limits
    rbac:         role assignments

CLI:
    agent-strace apply [--config FILE] [--server URL] [--auth-key KEY] [--dry-run] [--dir DIR]
    agent-strace config-diff [--config FILE] [--dir DIR]

When ``--server`` is omitted the config is applied to the local store only
(workspaces, RBAC, identities and team budgets are written to disk). With
``--server`` only workspaces and RBAC are pushed to the collector.
``config-diff`` compares workspaces and RBAC against the local store.

Example ``.agent-strace.yaml``:

    workspaces:
      - name: production
      - name: staging

    identities:
      - name: billing-agent
        team: backend
        workspace: production

    team_budgets:
      - team: backend
        workspace: production
        monthly: 500.0
        alert_threshold: 0.8

    rbac:
      - user: alice@example.com
        role: admin
      - group: eng@example.com
        role: member
      - user: bob@example.com
        role: workspace:member
        workspace: production
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .capture_settings import LineBreakError, strict_config_lines
from .fileutil import file_lock, write_atomic
from .http_post import (
    no_redirect_opener,
    origin_redirect_hint,
    printable_ascii,
    redirect_hint,
    same_origin_opener,
)
from .inert import inert
from .reviewability import _strip_yaml_comment
from .store import resolve_trace_dir
from .workspace import create_workspace, list_workspaces
from .rbac import RBACStore

DEFAULT_CONFIG = ".agent-strace.yaml"

# ---------------------------------------------------------------------------
# YAML-free parser (stdlib only)
# ---------------------------------------------------------------------------

class ConfigError(ValueError):
    """A config that is not UTF-8, holds a line-breaking character that YAML
    readers refuse or disagree on, or whose sections are not plain lists of items."""


# The sections that ``apply`` and ``config-diff`` read. Other blocks belong to
# other commands and may hold any YAML.
_SECTIONS = ("workspaces", "identities", "team_budgets", "rbac")

# ``key: value`` or ``key:``. The key may not start with a YAML indicator.
_ITEM_KEY_RE = re.compile(r"""([^\s\-?:,\[\]{}#&*!|>'"%@`][^:]*):(?:\s+(.*))?""")

# A quoted value that ends at its closing quote. ``\"`` and ``''`` do not close one.
_QUOTED_RE = re.compile(r""""(?:[^"\\]|\\.)*"|'(?:[^']|'')*'(?!')""")


def _parse_yaml(text: str) -> dict:
    """Minimal YAML parser for the subset used in .agent-strace.yaml.

    Supports:
    - Top-level keys
    - In each of ``_SECTIONS``, a list of ``- key: value`` items at any indent,
      also level with the section key
    - Further ``key: value`` lines of an item, in the column of its first key
    - String, float, int, bool values
    - Inline comments (#)

    Any other line in one of ``_SECTIONS`` raises ``ConfigError``, so a line
    that YAML refuses or nests under another key never changes an item. So does
    a section key in quotes, with an anchor or a tag, or with a value on its
    line, and an item value that does not close its quote or uses an anchor, an
    alias, a tag or ``<<``. A value on the line of any other top-level key must
    close its quote there too, and so must a top-level key that starts with one.
    Lines in other blocks are skipped.

    Lines end only at CRLF, CR or LF, as in YAML. A file that holds another
    character str.splitlines() ends a line at (U+000B, U+000C, U+001C to
    U+001E, NEL, U+2028 or U+2029) raises ``ConfigError`` naming its line,
    wherever it is: YAML does not allow the first five, and YAML 1.1 and 1.2
    readers disagree on whether the last three end a line.

    Does NOT support: anchors, multi-line strings, flow style, nested dicts.
    """
    result: dict[str, Any] = {}
    section = ""  # The section being read, or "" in any other block.
    item: dict[str, Any] = {}
    # Column of the section's dashes, set by its first item.
    dash_column: int | None = None
    # Column of the item's keys, set by its first key.
    key_column: int | None = None

    # Editors such as Notepad write a byte order mark before the first key;
    # strict_config_lines drops it.
    try:
        lines = strict_config_lines(text)
    except LineBreakError as exc:
        raise ConfigError(str(exc)) from None

    for number, raw_line in enumerate(lines, start=1):
        line = _strip_yaml_comment(raw_line).rstrip()
        if not line:
            continue

        # Only spaces indent, so a tab stays in body and matches nothing below.
        body = line.lstrip(" ")
        column = len(line) - len(body)
        is_dash = body == "-" or body.startswith("- ")

        if column == 0 and not is_dash and not body[0].isspace():
            # Top-level key
            # A quoted key ends at its closing quote, so a ':' inside it is kept.
            key_end = _QUOTED_RE.match(line) if line[0] in "\"'" else None
            if line[0] in "\"'" and key_end is None:
                raise ConfigError(f"line {number}: expected the closing quote at the end of the key")
            cut = line.find(":", key_end.end() if key_end else 0)
            k, colon, v = (line[:cut], ":", line[cut + 1:]) if cut >= 0 else (line, "", "")
            if colon:
                k = k.strip()
                v = v.strip()
                # YAML also reads ``&anchor rbac:`` and ``!tag rbac:`` as this section.
                name = re.sub(r"^(?:[&!]\S*\s+)+", "", k).strip("\"'")
                if name in _SECTIONS and (v or k != name):
                    raise ConfigError(
                        f"line {number}: write '{name}:' alone on its line, without quotes, "
                        "and its items below it as '- key: value'"
                    )
                # YAML reads on to the closing quote, past any section key below.
                if v.startswith(('"', "'")) and not _QUOTED_RE.fullmatch(v):
                    raise ConfigError(
                        f"line {number}: expected the closing quote at the end of the value"
                    )
                result[k] = _coerce(v) if v else []
                section = k if k in _SECTIONS else ""
                dash_column = None
                continue
        if not section:
            continue

        if is_dash:
            if dash_column not in (None, column):
                raise ConfigError(
                    f"line {number}: this '-' is not in the column of the first '-' in {section}"
                )
            dash_column = column
            key_column = None
            item = {}
            result[section].append(item)
            body = body[1:].lstrip(" ")
            if not body:
                continue
            column = len(line) - len(body)

        match = _ITEM_KEY_RE.fullmatch(body)
        if dash_column is None or not match:
            raise ConfigError(
                f"line {number}: expected '- key: value' or 'key: value' in {section}"
            )
        if key_column is None and column > dash_column:
            key_column = column
        if column != key_column:
            raise ConfigError(
                f"line {number}: this key is not in the column of the item's first key in {section}"
            )
        key = match[1].strip()
        value = (match[2] or "").strip()
        if value.startswith(('"', "'")) and not _QUOTED_RE.fullmatch(value):
            raise ConfigError(
                f"line {number}: expected the closing quote at the end of the value in {section}"
            )
        if key == "<<" or value.startswith(("&", "*", "!")):
            raise ConfigError(
                f"line {number}: anchors, aliases, tags and '<<' are not supported in {section}"
            )
        item[key] = _coerce(value)

    return result


def _coerce(v: str) -> Any:
    """Convert a string value to int, float, bool, or str."""
    if v.lower() == "true":
        return True
    if v.lower() == "false":
        return False
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        pass
    # Strip surrounding quotes
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        return v[1:-1]
    return v


def load_config(path: str | Path) -> dict:
    """Load and parse an .agent-strace.yaml file. Returns empty dict if missing.

    Raises ``ConfigError`` when the file is not UTF-8, holds a character such as
    U+000C or U+2028 that str.splitlines() ends a line at and YAML does not, or
    a declared section holds a line it cannot read.
    """
    p = Path(path)
    if not p.exists():
        return {}
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ConfigError("it is not valid UTF-8") from None
    return _parse_yaml(text)


# ---------------------------------------------------------------------------
# Local apply helpers
# ---------------------------------------------------------------------------

def _apply_workspaces(cfg: dict, base_dir: str, dry_run: bool) -> list[str]:
    changes = []
    existing = set(list_workspaces(base_dir))
    for ws in cfg.get("workspaces", []):
        name = ws.get("name", "")
        if not name:
            continue
        if name not in existing:
            if not dry_run:
                create_workspace(name, base_dir)
            changes.append(f"+ workspace: {name}")
        else:
            changes.append(f"  workspace: {name} (exists)")
    return changes


def _apply_rbac(cfg: dict, base_dir: str, dry_run: bool) -> list[str]:
    changes = []
    store = RBACStore(base_dir)
    for entry in cfg.get("rbac", []):
        principal = entry.get("user") or entry.get("group", "")
        if not principal:
            continue
        ptype = "group" if "group" in entry else "user"
        role = entry.get("role", "")
        workspace_id = entry.get("workspace", "")
        if not role:
            continue
        existing = store.get_role(principal, workspace_id)
        if existing == role:
            changes.append(f"  rbac: {principal} → {role} (no change)")
        else:
            if not dry_run:
                try:
                    store.assign(principal, ptype, role, workspace_id=workspace_id,
                                 assigned_by="agent-strace apply")
                except ValueError as exc:
                    changes.append(f"! rbac: {principal} → {role}: {exc}")
                    continue
            action = "+" if existing is None else "~"
            changes.append(f"{action} rbac: {principal} → {role}"
                           + (f" (workspace: {workspace_id})" if workspace_id else ""))
    return changes


def _update_lock(path: Path, dry_run: bool):
    """Lock a read-modify-write of *path*. A dry run writes nothing, so skip it."""
    if dry_run:
        return contextlib.nullcontext()
    return file_lock(path)


def _apply_identities(cfg: dict, base_dir: str, dry_run: bool) -> list[str]:
    """Write identity entries to <base_dir>/identities.json."""
    changes = []
    identities_path = Path(base_dir) / "identities.json"
    with _update_lock(identities_path, dry_run):
        existing: dict = {}
        if identities_path.exists():
            try:
                existing = json.loads(identities_path.read_text())
            except Exception:
                existing = {}

        for entry in cfg.get("identities", []):
            name = entry.get("name", "")
            if not name:
                continue
            if existing.get(name) == entry:
                changes.append(f"  identity: {name} (no change)")
            else:
                action = "+" if name not in existing else "~"
                if not dry_run:
                    existing[name] = entry
                changes.append(f"{action} identity: {name}")

        if not dry_run and changes:
            write_atomic(identities_path, json.dumps(existing, indent=2), allow_symlinks=True)
    return changes


def _apply_team_budgets(cfg: dict, base_dir: str, dry_run: bool) -> list[str]:
    """Write team budget entries to <base_dir>/team_budgets.json."""
    changes = []
    budgets_path = Path(base_dir) / "team_budgets.json"
    with _update_lock(budgets_path, dry_run):
        existing: dict = {}
        if budgets_path.exists():
            try:
                existing = json.loads(budgets_path.read_text())
            except Exception:
                existing = {}

        for entry in cfg.get("team_budgets", []):
            team = entry.get("team", "")
            if not team:
                continue
            key = f"{team}/{entry.get('workspace', '')}"
            if existing.get(key) == entry:
                changes.append(f"  team_budget: {key} (no change)")
            else:
                action = "+" if key not in existing else "~"
                if not dry_run:
                    existing[key] = entry
                changes.append(f"{action} team_budget: {key} monthly={entry.get('monthly', '?')}")

        if not dry_run and changes:
            write_atomic(budgets_path, json.dumps(existing, indent=2), allow_symlinks=True)
    return changes


# ---------------------------------------------------------------------------
# Remote apply (HTTP)
# ---------------------------------------------------------------------------

def _http_get(url: str, auth_key: str = "") -> Any:
    headers = {}
    if auth_key:
        headers["Authorization"] = f"Bearer {auth_key}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with same_origin_opener().open(req, timeout=10) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        e.close()
        raise RuntimeError(f"GET {url} → {e.code}{origin_redirect_hint(e)}") from e


def _http_post(url: str, data: dict, auth_key: str = "") -> Any:
    body = json.dumps(data).encode()
    headers = {"Content-Type": "application/json"}
    if auth_key:
        headers["Authorization"] = f"Bearer {auth_key}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with no_redirect_opener().open(req, timeout=10) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        e.close()
        raise RuntimeError(f"POST {url} → {e.code}{redirect_hint(e)}") from e


_LIST_FAILED = "! workspaces: could not list them on the server, so nothing was applied: "


def _is_workspace_list(reply: Any) -> bool:
    """Tell whether *reply* is a list of objects that each have a string name."""
    return isinstance(reply, list) and all(
        isinstance(item, dict) and isinstance(item.get("name"), str) for item in reply
    )


def _apply_remote(cfg: dict, server: str, auth_key: str, dry_run: bool) -> list[str]:
    """Push config sections to a hosted collector via HTTP.

    When the config declares a workspace with a name, the server's workspaces
    are listed first. If that GET fails, or its reply is not a list of
    workspaces with names, no POST is sent and the only change is one ``!``
    line.
    """
    changes = []
    base = server.rstrip("/")

    # Workspaces
    remote_ws: set[str] = set()
    if any(ws.get("name", "") for ws in cfg.get("workspaces", [])):
        try:
            listing = _http_get(f"{base}/api/workspaces", auth_key)
        except Exception as exc:
            return [f"{_LIST_FAILED}{inert(exc)}"]
        if not _is_workspace_list(listing):
            return [f"{_LIST_FAILED}the reply is not a list of workspaces with names"]
        remote_ws = {item["name"] for item in listing}

    for ws in cfg.get("workspaces", []):
        name = ws.get("name", "")
        if not name:
            continue
        if name in remote_ws:
            changes.append(f"  workspace: {name} (exists on server)")
        else:
            if not dry_run:
                try:
                    _http_post(f"{base}/api/workspaces", {"name": name}, auth_key)
                except Exception as exc:
                    changes.append(f"! workspace: {name}: {inert(exc)}")
                    continue
            changes.append(f"+ workspace: {name}")

    # RBAC
    for entry in cfg.get("rbac", []):
        principal = entry.get("user") or entry.get("group", "")
        role = entry.get("role", "")
        workspace_id = entry.get("workspace", "")
        if not principal or not role:
            continue
        if not dry_run:
            try:
                _http_post(f"{base}/api/rbac", {
                    "principal": principal,
                    "principal_type": "group" if "group" in entry else "user",
                    "role": role,
                    "workspace_id": workspace_id,
                }, auth_key)
            except Exception as exc:
                changes.append(f"! rbac: {principal} → {role}: {inert(exc)}")
                continue
        changes.append(f"+ rbac: {principal} → {role}")

    return changes


# ---------------------------------------------------------------------------
# Config diff
# ---------------------------------------------------------------------------

def config_diff(cfg: dict, base_dir: str) -> list[str]:
    """Compare local config against the current local store state."""
    lines = []

    # Workspaces
    existing_ws = set(list_workspaces(base_dir))
    declared_ws = {ws.get("name", "") for ws in cfg.get("workspaces", [])} - {""}
    for name in sorted(declared_ws - existing_ws):
        lines.append(f"+ workspace: {name}  (declared, not created)")
    for name in sorted(existing_ws - declared_ws):
        lines.append(f"- workspace: {name}  (exists, not in config)")

    # RBAC
    store = RBACStore(base_dir)
    existing_rbac = {(a.principal, a.workspace_id): a.role
                     for a in store.list_assignments()}
    for entry in cfg.get("rbac", []):
        principal = entry.get("user") or entry.get("group", "")
        role = entry.get("role", "")
        workspace_id = entry.get("workspace", "")
        if not principal or not role:
            continue
        current = existing_rbac.get((principal, workspace_id))
        if current is None:
            lines.append(f"+ rbac: {principal} → {role}  (declared, not assigned)")
        elif current != role:
            lines.append(f"~ rbac: {principal}: {current} → {role}  (role changed)")

    if not lines:
        lines.append("No drift detected.")
    return lines


# ---------------------------------------------------------------------------
# CLI handlers
# ---------------------------------------------------------------------------

def cmd_apply(args: argparse.Namespace) -> int:
    config_path = getattr(args, "config", DEFAULT_CONFIG) or DEFAULT_CONFIG
    dry_run = getattr(args, "dry_run", False)
    server = getattr(args, "server", "") or ""
    auth_key = getattr(args, "auth_key", "") or ""
    base_dir = getattr(args, "dir", None) or resolve_trace_dir(getattr(args, "trace_dir", None))

    if server and auth_key and not printable_ascii(auth_key):
        sys.stderr.write(
            "--auth-key holds a character that is not printable ASCII, such as a newline\n"
        )
        return 1

    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        sys.stderr.write(f"Invalid config {config_path}: {exc}\n")
        return 1
    if not cfg:
        sys.stderr.write(f"No config found at {config_path}\n")
        return 1

    prefix = "[dry-run] " if dry_run else ""
    sys.stdout.write(f"{prefix}Applying {config_path}...\n")

    all_changes: list[str] = []

    if server:
        all_changes += _apply_remote(cfg, server, auth_key, dry_run)
    else:
        all_changes += _apply_workspaces(cfg, base_dir, dry_run)
        all_changes += _apply_rbac(cfg, base_dir, dry_run)
        all_changes += _apply_identities(cfg, base_dir, dry_run)
        all_changes += _apply_team_budgets(cfg, base_dir, dry_run)

    for line in all_changes:
        sys.stdout.write(f"  {line}\n")

    added = sum(1 for change in all_changes if change.strip().startswith("+"))
    changed = sum(1 for change in all_changes if change.strip().startswith("~"))
    errors = sum(1 for change in all_changes if change.strip().startswith("!"))

    sys.stdout.write(
        f"\n{prefix}Done. +{added} added, ~{changed} updated, !{errors} errors\n"
    )
    return 1 if errors else 0


def cmd_config_diff(args: argparse.Namespace) -> int:
    config_path = getattr(args, "config", DEFAULT_CONFIG) or DEFAULT_CONFIG
    base_dir = getattr(args, "dir", None) or resolve_trace_dir(getattr(args, "trace_dir", None))

    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        sys.stderr.write(f"Invalid config {config_path}: {exc}\n")
        return 1
    if not cfg:
        sys.stderr.write(f"No config found at {config_path}\n")
        return 1

    lines = config_diff(cfg, base_dir)
    for line in lines:
        sys.stdout.write(f"  {line}\n")
    return 0
