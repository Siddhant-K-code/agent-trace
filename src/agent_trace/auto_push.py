"""Queue new local hook sessions. Only a detached worker contacts the collector."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from . import login, push, push_controls
from .fileutil import file_lock, has_untrusted_symlink, write_atomic
from .models import TraceEvent, usable_number
from .store import DEFAULT_TRACE_DIR, TRACE_DIR_ENV, TraceStore

INTERVAL = 300
MAX_PENDING = 4096


def _state_file() -> Path:
    return login.push_file().with_name("push-pending.json")


def _read(path: Path, generation: str) -> dict:
    # Same private directory and regular-file checks as the login. A fresh
    # opt-in can never inherit pending work from an earlier login or machine.
    data = login.read_push_file(path)
    if not data or data.get("id") != generation:
        return {"id": generation, "pending": {}, "last": 0}
    if not isinstance(data.get("pending"), dict) or usable_number(data.get("last")) is None:
        raise ValueError("invalid pending uploads")
    return data


def _save(path: Path, state: dict) -> None:
    write_atomic(path, json.dumps(state, separators=(",", ":")) + "\n", mode=0o600)


def _launch() -> None:
    # An agent can start a hook in an arbitrary checkout. Import this same
    # installation without consulting that directory, PYTHONPATH or user site.
    script = ("import sys; sys.path.insert(0, sys.argv[1]); "
              "from agent_trace.auto_push import drain; drain()")
    subprocess.Popen(
        [sys.executable, "-I", "-c", script, str(Path(__file__).resolve().parents[1])],
        cwd=Path.home(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True,
    )


def _authorized(base: Path, project: Path, started: float, generation: str) -> push.Settings | None:
    if os.environ.get("AGENT_STRACE_PUSH") == "0" or login.push_file().parent.is_symlink():
        return None
    if any(not p.is_absolute() or not p.is_dir() or has_untrusted_symlink(p) for p in (base, project)):
        return None
    if base.name != DEFAULT_TRACE_DIR or not base.parent.samefile(project):
        return None
    settings = push.load_settings(argparse.Namespace(), project)
    opt = settings.auto_push
    if (settings.problem or not opt or opt["id"] != generation
            or not usable_number(started) or not opt["since"] <= started <= time.time()):
        return None
    for root in {project, base.parent}:
        if (not push.project_allows_upload(root, settings.endpoint)
                or push_controls.excluded(settings.projects, str(root))):
            return None
    # This is in memory only. The automatic grant is for this single hook
    # session. Never add a permanent manual choice for the project's history.
    settings.projects = {str(project): {"upload": True}}
    return settings


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def _receipt(session_id: str) -> Path:
    directory = _state_file().with_name("push-receipts")
    if directory.is_symlink():
        raise ValueError("refusing symlinked upload receipts")
    return directory / (_digest(session_id) + ".json")


def _approve(session_id: str, item: list, event: TraceEvent, generation: str) -> str:
    """Link only events recorded with consent, under the queue lock.

    Each append already carries the digest of the previous line. If two
    hooks finish out of order, hold the second link until the first arrives.
    A missing link (e.g. a disabled hook) keeps the session local. Retain
    the binding after a drain so a different store cannot reuse the ID.
    """
    path = _receipt(session_id)
    scope = _digest(json.dumps(item))
    receipt = login.read_push_file(path)
    if not receipt or receipt.get("id") != generation:
        receipt = {"id": generation, "scope": scope, "tip": "", "waiting": {}}
    if receipt.get("scope") != scope:
        _save(path, {"id": generation, "scope": None})
        return ""
    tip = receipt["tip"]
    digest = _digest(event.to_json())
    if tip == digest:
        return tip
    waiting = receipt["waiting"]
    if len(waiting) >= 128 and event.prev_hash != tip:
        return ""
    waiting[event.prev_hash] = digest
    while tip in waiting:
        tip = waiting.pop(tip)
    receipt["tip"] = tip
    path.parent.mkdir(mode=0o700, exist_ok=True)
    _save(path, receipt)
    return tip if not waiting else ""


def note(store: TraceStore, session_id: str, event: TraceEvent, *, final: bool) -> None:
    """Called after append. No scan, network, or wait for a previous upload."""
    if store.workspace_id or os.environ.get(TRACE_DIR_ENV) or os.environ.get("AGENT_STRACE_PUSH") == "0":
        return
    path = _state_file()
    if path.parent.is_symlink():
        return
    opt = push_controls.auto_config(login.read_push_file(login.push_file()))
    if not opt or not usable_number(event.timestamp) or event.timestamp < opt["since"]:
        return
    meta = store.load_meta(session_id)
    project = Path(login.session_project(meta, login.project_fallback(store)))
    base = store.base_dir.absolute()
    if not _authorized(base, project, meta.started_at, opt["id"]):
        return
    now = time.time()
    with file_lock(path, timeout=0.1):
        if push_controls.auto_config(login.read_push_file(login.push_file())) != opt:
            return
        state = _read(path, opt["id"])
        pending = state["pending"]
        item = [str(base), str(project), meta.started_at]
        tip = _approve(session_id, item, event, opt["id"])
        if not tip:
            pending.pop(session_id, None)
        elif len(pending) < MAX_PENDING or session_id in pending:
            pending[session_id] = [*item, tip, secrets.token_hex(8)]
        due = bool(pending) and (final or now - state["last"] >= INTERVAL or now < state["last"])
        if due:
            state["last"] = now
            state["request"] = secrets.token_hex(8)
        _save(path, state)
    if due:
        _launch()


class _CheckedOpener:
    """Recheck consent after a ledger wait and before each request or retry."""

    def __init__(self, settings, base, project, started, generation, session_id):
        self.receipt = _receipt(session_id)
        self.owner = _digest(json.dumps([str(base), str(project), started]))
        self.settings = settings
        self.scope = base, project, started, generation
        self.opener = push.Client(settings.endpoint, settings.key).opener

    def open(self, request, **kwargs):
        current = _authorized(*self.scope)
        receipt = login.read_push_file(self.receipt) or {}
        if (not current or receipt.get("scope") != self.owner or receipt.get("id") != self.scope[-1]
                or current.key != self.settings.key or current.endpoint != self.settings.endpoint):
            raise push.PushError("automatic uploads no longer enabled for this session")
        return self.opener.open(request, **kwargs)


def _send(session_id: str, item: list, generation: str) -> bool:
    """True means settled or deliberately excluded. Retry failures on a later trigger."""
    if not item:
        return True
    base, project, started, tip, _ = item
    base, project = Path(base), Path(project)
    settings = _authorized(base, project, started, generation)
    if not settings:
        return True
    store = TraceStore(base, read_only=True, use_workspace_env=False)
    if not store._session_file(session_id, "meta.json", "session metadata").is_file():
        return True
    opener = _CheckedOpener(settings, base, project, started, generation, session_id)
    with open(os.devnull, "w", encoding="utf-8") as sink:
        result = push.push_store(store, settings, sink, sink, [], opener=opener,
                                 allowed={session_id: str(project)}, started=started, authorized_tip=tip)
    return result == 0


def drain() -> None:
    """One worker per machine. Never hold the queue lock over a request."""
    path = _state_file()
    if path.parent.is_symlink():
        return
    with contextlib.ExitStack() as worker:
        try:
            worker.enter_context(file_lock(path.with_name("push-worker"), timeout=0))
        except TimeoutError:
            return
        while True:
            with file_lock(path, timeout=1):
                opt = push_controls.auto_config(login.read_push_file(login.push_file()))
                if not opt:
                    return
                generation = opt["id"]
                snapshot = _read(path, generation)
            for sid, item in snapshot["pending"].items():
                try:
                    if not _send(sid, item, generation):
                        continue
                except (OSError, ValueError, push.PushError, login.LoginError, login._UnreadablePushFile):
                    continue
                with file_lock(path, timeout=1):
                    current = _read(path, generation)
                    if current["pending"].get(sid) == item:
                        del current["pending"][sid]
                        _save(path, current)
            with file_lock(path, timeout=1):
                current = _read(path, generation)
                if current.get("request") == snapshot.get("request"):
                    # Release before unlocking the queue. Otherwise an end
                    # hook could signal a worker just as it exited.
                    worker.close()
                    return
