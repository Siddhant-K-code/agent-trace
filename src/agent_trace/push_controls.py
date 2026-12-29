"""Local project choices and consent to automatic uploads for this login."""

from __future__ import annotations

import os
import sys

AUTO_ON = "Automatic uploads are on. Run agent-strace push off --all to stop them."


def auto_config(data: dict | None) -> dict | None:
    """Read an explicit opt-in. Older logins and malformed values stay off."""
    config = data.get("auto_push") if isinstance(data, dict) else None
    if not isinstance(config, dict):
        return None
    generation = config.get("id")
    if (
        not isinstance(generation, str) or len(generation) != 32
        or any(c not in "0123456789abcdef" for c in generation)
    ):
        return None
    from .models import usable_number

    if not usable_number(config.get("since")):
        return None
    return config


def _same_directory(left: str, right: str) -> bool:
    if left == right:
        return True
    try:
        return os.path.samefile(left, right)
    except (OSError, ValueError):
        # A saved directory may have been moved or removed since login.
        return False


def excluded(projects: dict, project: str) -> bool:
    """A different casing or spelling must never undo an exclusion."""
    for name, choice in projects.items():
        if isinstance(choice, dict) and choice.get("upload") is True:
            continue
        if _same_directory(name, project):
            return True
    return False


def set_project(projects: dict, directory: str, enabled: bool) -> None:
    for name in {directory, *projects}:
        if _same_directory(name, directory):
            old = projects.get(name)
            projects[name] = {**(old if isinstance(old, dict) else {}), "upload": enabled}


def _interactive() -> bool:
    return bool(sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty())


def _display(text: str, data: dict) -> str:
    from . import login

    secrets = [data["key"]] if login._has_key(data) else []
    return login.inert(login.redact(text, secrets))


def offer(data: dict, out) -> bool:
    """Ask separately from the manual project choices. The caller saves the result."""
    if not _interactive():
        return False
    import secrets
    import time

    from . import login

    out.write(
        f"\nAutomatically send metadata for new hook sessions to {_display(data['endpoint'], data)}?\n"
        "This covers all projects, including new ones, except projects turned off. "
        "Uploads can start immediately, then every 5 minutes during activity, on assistant replies "
        "(Stop) and at session end. "
        "Older sessions are never uploaded automatically.\n"
        "Run agent-strace push off in a project to exclude it, or "
        "agent-strace push off --all to stop automatic uploads.\n"
    )
    answer = login._ask("Enable automatic uploads? [y/N] ", out)
    if not answer or answer.lower() not in ("yes", "y"):
        return False
    # Older logins may have no manual choices. Keep the worker's shape explicit.
    data.setdefault("projects", {})
    data["auto_push"] = {"id": secrets.token_hex(16), "since": time.time()}
    return True


def _update(data: dict, *, enable: bool, all_stores: bool, out) -> str:
    """Return the message to display after a save, or an empty string on cancellation."""
    from . import login

    if enable and not _interactive():
        command = "agent-strace push on --all" if all_stores else "agent-strace push on"
        raise login.LoginError(f"run {command} in a terminal to confirm")
    if all_stores:
        if not enable:
            data.pop("auto_push", None)
            return "Automatic uploads are off. Manual project choices are unchanged."
        if not offer(data, out):
            return ""
        return AUTO_ON

    directory = os.getcwd()
    project = _display(directory, data)
    if enable:
        out.write(
            f"Future manual pushes to {_display(data['endpoint'], data)} can include all older sessions "
            f"retained in {project}, including sessions recorded while uploads were off.\n"
        )
        if auto_config(data):
            out.write(
                "Automatic uploads will resume for this project. Continuing a session started "
                "after opt-in can also send metadata recorded while uploads were off.\n"
            )
        answer = login._ask("Allow uploads for this directory, including retained sessions? [y/N] ", out)
        if not answer or answer.lower() not in ("y", "yes"):
            return ""
    set_project(data.setdefault("projects", {}), directory, enable)
    return f"Uploads are {'on' if enable else 'off'} for {project}."


def change(args, out, err) -> int:
    """Change push settings locally under the same lock as login and logout."""
    from . import login

    if (
        getattr(args, "endpoint", None) is not None or getattr(args, "dry_run", False)
        or getattr(args, "show", False) or getattr(args, "discover", None)
    ):
        err.write("Error: push on and off accept only --all.\n")
        return login.EXIT_USAGE
    enable = args.push_action == "on"
    path = login.push_file()
    try:
        command = f"agent-strace push {args.push_action}" + (" --all" if args.all_stores else "")
        with login._locked(path, command):
            data = login.read_push_file(path)
            if data is None:
                data = {"version": login.PUSH_FILE_VERSION}
            if data.get("version", login.PUSH_FILE_VERSION) != login.PUSH_FILE_VERSION:
                raise login.LoginError("unsupported push.json version")
            if enable and not (
                login._has_key(data) and login._PASTED_KEY.fullmatch(data["key"])
                and login._usable_endpoint(data.get("endpoint"))
            ):
                raise login.LoginError("run agent-strace login --endpoint URL first")
            if (enable or not args.all_stores) and not isinstance(data.get("projects", {}), dict):
                raise login.LoginError("could not read project choices in push.json")
            if args.all_stores:
                if enable and auto_config(data):
                    out.write("Automatic uploads are already on.\n")
                    return 0
                if not enable and "auto_push" not in data:
                    out.write("Automatic uploads are already off.\n")
                    return 0
            message = _update(data, enable=enable, all_stores=args.all_stores, out=out)
            if not message:
                out.write("Nothing changed.\n")
                return 1
            login._write_push_file(path, data)
        out.write(message + "\n")
        return 0
    except login.LoginError as exc:
        err.write(f"Error: {exc}.\n")
        return exc.code
    except (login._UnreadablePushFile, OSError, RecursionError):
        err.write("Error: could not update push.json.\n")
        return 1
    except KeyboardInterrupt:
        err.write("\nStopped. Run agent-strace login --status to check this login.\n")
        return login.EXIT_INTERRUPTED
