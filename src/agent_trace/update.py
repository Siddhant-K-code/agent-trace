"""``agent-strace update``, the new version notice and the setup star line.

``agent-strace update`` asks PyPI for the latest version, shows what changed
since the installed one from the GitHub release notes, and upgrades through
the installer that installed agent-strace: ``uv tool``, ``pipx`` or ``pip``.

Interactive commands also print one line on stderr when a newer version is
out. That line comes from a cached answer, so a command never waits on the
network for it. When the cache is a day old, a daemon thread asks PyPI again
while the command runs; the command waits at most ``NOTICE_WAIT`` seconds at
exit for the answer, and a later run shows it.

Only two requests are ever made, each with nothing but a ``User-Agent``
header: a GET for PyPI's JSON about the package, and, from ``agent-strace
update`` only, a GET for the repository's releases on api.github.com. No
token, cookie, installation ID or other identifier is sent. Text from either
service is untrusted: what is printed loses its escape sequences, control
and format characters (bidirectional, zero-width and tag characters among
them), and is cut to a fixed length and line count. A release body splits
into lines only where markdown ends a line.

The update check is not product telemetry; see docs/security.md.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, Iterable, Sequence, TextIO

from . import __version__
from . import telemetry as _telemetry
from .fileutil import file_lock, write_atomic
from .style import Style, style_for

if TYPE_CHECKING:
    import argparse

PACKAGE = "agent-strace"
REPO_URL = "https://github.com/Siddhant-K-code/agent-trace"
RELEASES_URL = f"{REPO_URL}/releases"
DISCUSSIONS_URL = f"{REPO_URL}/discussions"
X_URL = "https://x.com/siddhant_K_code"
LINKEDIN_URL = "https://linkedin.com/in/siddhantkhare24"

PYPI_ORIGIN = "https://pypi.org"
GITHUB_API_ORIGIN = "https://api.github.com"
PYPI_PATH = f"/pypi/{PACKAGE}/json"
RELEASES_PATH = "/repos/Siddhant-K-code/agent-trace/releases?per_page=100"

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
COMMAND_TIMEOUT = 10.0
NOTICE_TIMEOUT = 3.0
NOTICE_WAIT = 0.3
CHECK_INTERVAL = 24 * 60 * 60
# A notice may not wait long on a lock another agent-strace process holds.
_NOTICE_LOCK_TIMEOUT = 0.1
_LOCK_TIMEOUT = 2.0
# A timestamp this far in the future came from a clock that moved back.
_CLOCK_SLACK = 5 * 60

NO_CHECK_ENV = "AGENT_STRACE_NO_UPDATE_CHECK"
STATE_ENV = "AGENT_STRACE_UPDATE_STATE"
# For tests and local previews only: a loopback origin that stands in for
# both pypi.org and api.github.com. Any other value is refused.
BASE_URL_ENV = "AGENT_STRACE_UPDATE_BASE_URL"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_UPGRADE_COMMANDS = {
    "uv-tool": ("uv", "tool", "upgrade", PACKAGE),
    "pipx": ("pipx", "upgrade", PACKAGE),
}

# Caps on what release notes can put on the screen.
_MAX_BODY_CHARS = 64 * 1024
_MAX_BODY_LINES = 400
_MAX_CHANGES = 40
_MAX_NOTES = 20
_LINE_LIMIT = 160
_SCOPE_LIMIT = 32
_AUTHOR_LIMIT = 40

SETUP_STAR = (
    "★ If agent-strace is useful to you, a star on the repo helps others find it: "
    f"{REPO_URL}"
)
NOTICE_HINT = (
    "Turn this notice off with 'agent-strace update --disable-check' "
    f"or {NO_CHECK_ENV}=1."
)


class UpdateCheckError(Exception):
    """A version or release notes request failed. The message names no secret."""


# ---------------------------------------------------------------------------
# Versions: the X.Y.Z subset of PEP 440, with aN, bN and rcN pre-releases.
# ---------------------------------------------------------------------------

# ASCII digits only: \d also matches other scripts' digits, which int() reads.
_VERSION = re.compile(r"v?([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(?:(a|b|rc)([0-9]{1,9}))?")
_PRE_RANK = {"a": 0, "b": 1, "rc": 2, None: 3}


def parse_version(text: object) -> tuple[int, int, int, int, int] | None:
    """Return a sortable key for ``X.Y.Z`` or ``X.Y.Z(a|b|rc)N``, or None.

    A leading ``v``, as in a release tag, is accepted.
    """
    if not isinstance(text, str):
        return None
    match = _VERSION.fullmatch(text.strip())
    if match is None:
        return None
    major, minor, patch, pre, number = match.groups()
    return int(major), int(minor), int(patch), _PRE_RANK[pre], int(number or 0)


def is_prerelease(key: tuple[int, ...]) -> bool:
    return key[3] < _PRE_RANK[None]


def newer_available(current: str, latest: str) -> bool:
    """Return whether *latest* is newer than *current*.

    A pre-release counts only when *current* is a pre-release too.
    """
    current_key = parse_version(current)
    latest_key = parse_version(latest)
    if current_key is None or latest_key is None:
        return False
    if is_prerelease(latest_key) and not is_prerelease(current_key):
        return False
    return latest_key > current_key


# ---------------------------------------------------------------------------
# Untrusted text
# ---------------------------------------------------------------------------

_ESCAPES = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]?"           # CSI
    r"|\x1b\][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"  # OSC, such as OSC 8 links
    r"|\x1b[PX^_][^\x1b\x9c]*(?:\x1b\\|\x9c)?"  # DCS, SOS, PM, APC
    r"|\x1b[ -/]*[0-~]?"                   # other escapes
    r"|\x9b[0-?]*[ -/]*[@-~]?"             # C1 CSI
    r"|[\x90\x98\x9d\x9e\x9f][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"  # C1 strings
)
# Characters that break or space a line; each becomes one space. 0x2028 and
# 0x2029 are the line and paragraph separators.
_BREAKS = frozenset(map(chr, (
    0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029,
)))
# Removed characters: controls (Cc), lone surrogates (Cs) and format
# characters (Cf). Cf holds the bidirectional controls, zero-width spaces and
# joiners, the byte order mark, soft hyphens and the invisible tag
# characters, which can hide text from a reader but not from a program.
_REMOVED_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})
# Where a release body's lines end. GitHub renders the body as markdown,
# which ends a line only at \n, \r\n or \r. str.splitlines() also splits at
# \x0b, \x0c, \x1c-\x1e, \x85, U+2028 and U+2029, which a pull request title
# can carry into the generated notes to forge a heading or an upgrade note.
_LINE_END = re.compile(r"\r\n|\r|\n")
_LINK = re.compile(r"!?\[([^\]\n]{1,200})\]\((https?://[^\s)]{1,300})\)")
_EMPHASIS = re.compile(r"\*\*|__")


def clean_text(value: object, limit: int = _LINE_LIMIT) -> str:
    """Return *value* as one short, inert line for a terminal.

    Removes escape sequences, C0 and C1 control characters, lone surrogates
    and format characters (bidirectional controls, zero-width and tag
    characters), turns line breaks and tabs into spaces, collapses runs of
    spaces, and cuts the result to *limit* characters. A value that is not
    a str gives "".
    """
    if not isinstance(value, str):
        return ""
    # Bound the work a huge line can cause before any pattern runs.
    text = _ESCAPES.sub("", value[: max(limit, 1) * 8])
    kept = []
    for char in text:
        if char in _BREAKS:
            kept.append(" ")
        elif unicodedata.category(char) in _REMOVED_CATEGORIES:
            continue
        else:
            kept.append(char)
    text = " ".join("".join(kept).split())
    if len(text) > limit:
        text = text[: max(limit - 1, 0)].rstrip() + "…"
    return text


def _markdown_text(text: str) -> str:
    """Show a markdown link as its text and URL, and drop bold markers."""
    text = _LINK.sub(lambda m: m.group(1) if m.group(1) == m.group(2) else f"{m.group(1)} ({m.group(2)})", text)
    return _EMPHASIS.sub("", text)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _origin(kind: str) -> str:
    override = os.environ.get(BASE_URL_ENV, "").strip()
    if not override:
        return PYPI_ORIGIN if kind == "pypi" else GITHUB_API_ORIGIN
    import urllib.parse

    refused = UpdateCheckError(f"{BASE_URL_ENV} must be an http URL on 127.0.0.1, localhost or ::1")
    try:
        parts = urllib.parse.urlsplit(override)
        host = (parts.hostname or "").lower()
        parts.port
    except ValueError:
        raise refused from None
    if parts.scheme not in ("http", "https") or host not in _LOOPBACK_HOSTS or "@" in parts.netloc:
        raise refused
    if parts.query or parts.fragment:
        raise refused
    return override.rstrip("/")


def _rate_limited(exc: Any) -> bool:
    headers = getattr(exc, "headers", None)
    remaining = headers.get("X-RateLimit-Remaining") if headers is not None else None
    return exc.code == 429 or (exc.code == 403 and (remaining or "").strip() == "0")


def get_json(
    url: str,
    *,
    timeout: float,
    accept: str = "application/json",
    max_bytes: int = MAX_RESPONSE_BYTES,
    opener: Callable[..., Any] | None = None,
) -> Any:
    """GET *url* and return its JSON body.

    Sends only ``User-Agent`` and ``Accept``. Follows a redirect only to the
    same scheme, host and port. Refuses a body over *max_bytes* instead of
    cutting it, and gives up once *timeout* seconds have passed in total.
    Raises UpdateCheckError.
    """
    import http.client
    import urllib.error
    import urllib.request

    from .http_post import origin_redirect_hint, post_error_detail, same_origin_opener

    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"agent-strace/{__version__}", "Accept": accept},
        method="GET",
    )
    open_url = opener if opener is not None else same_origin_opener().open
    deadline = time.monotonic() + timeout
    too_large = f"the response is larger than the {max_bytes}-byte limit"
    try:
        with open_url(request, timeout=timeout) as response:
            length = (response.headers.get("Content-Length") or "").strip()
            if length.isdigit() and int(length) > max_bytes:
                raise UpdateCheckError(too_large)
            # read1 returns what one read of the socket gives, so a body that
            # trickles in cannot hold the loop past the deadline.
            read = getattr(response, "read1", None) or response.read
            chunks: list[bytes] = []
            total = 0
            while True:
                if time.monotonic() > deadline:
                    raise UpdateCheckError("timed out")
                chunk = read(min(64 * 1024, max_bytes + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > max_bytes:
                    raise UpdateCheckError(too_large)
    except UpdateCheckError:
        raise
    except urllib.error.HTTPError as exc:
        exc.close()
        if _rate_limited(exc):
            raise UpdateCheckError(
                "the limit of 60 unauthenticated GitHub API requests an hour was reached"
            ) from None
        raise UpdateCheckError(f"HTTP {exc.code}{origin_redirect_hint(exc)}") from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError) as exc:
        raise UpdateCheckError(post_error_detail(exc)) from None
    try:
        return json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise UpdateCheckError("the response is not valid JSON") from None


def fetch_latest(*, timeout: float = COMMAND_TIMEOUT, opener: Callable[..., Any] | None = None) -> str:
    """Return the latest agent-strace version on PyPI."""
    data = get_json(_origin("pypi") + PYPI_PATH, timeout=timeout, opener=opener)
    info = data.get("info") if isinstance(data, dict) else None
    version = info.get("version") if isinstance(info, dict) else None
    if parse_version(version) is None:
        raise UpdateCheckError("PyPI did not name a version agent-strace can compare")
    return version.strip()


def fetch_releases(
    *, timeout: float = COMMAND_TIMEOUT, opener: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Return the newest 100 GitHub releases, without any token."""
    data = get_json(
        _origin("github") + RELEASES_PATH,
        timeout=timeout,
        accept="application/vnd.github+json",
        opener=opener,
    )
    if not isinstance(data, list):
        raise UpdateCheckError("GitHub did not return a list of releases")
    return [item for item in data if isinstance(item, dict)]


# ---------------------------------------------------------------------------
# Release notes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Change:
    kind: str  # feat, fix, docs or other
    description: str
    scope: str = ""
    pr: str = ""
    author: str = ""
    breaking: bool = False


@dataclass
class Release:
    version: str
    notes: list[str] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)


_HEADING = re.compile(r"#{1,6}\s+(.*?)\s*#*")
_BULLET = re.compile(r"(?:[-*+]|\d{1,3}[.)])\s+(.*)")
_GENERATED = re.compile(
    r"(?P<title>.+?) by @(?P<user>[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?)"
    r" in https://github\.com/[^\s/]+/[^\s/]+/pull/(?P<number>[0-9]{1,7})"
)
_CONVENTIONAL = re.compile(
    r"(?P<type>[A-Za-z]{2,12})(?:\((?P<scope>[^()]{1,60})\))?(?P<bang>!)?:\s*(?P<rest>.+)"
)
_KINDS = {"feat": "feat", "feature": "feat", "fix": "fix", "bugfix": "fix", "docs": "docs", "doc": "docs"}
# Other conventional commit types. Their changes go under Other changes.
_OTHER_TYPES = frozenset({
    "chore", "build", "ci", "perf", "refactor", "revert", "style", "test", "tests",
})
SECTIONS = (
    ("feat", "Features", "green"),
    ("fix", "Bug fixes", "yellow"),
    ("docs", "Docs", "blue"),
    ("other", "Other changes", "magenta"),
)


def _section_of(title: str) -> str | None:
    title = title.strip().lower().replace("’", "'")
    if title.startswith(("upgrade note", "breaking change")):
        return "notes"
    if title.startswith("what's changed"):
        return "changes"
    return None


def parse_change(line: str) -> Change | None:
    """Return the change one release notes bullet names, or None to skip it.

    Skips release pull requests and Dependabot dependency bumps.
    """
    match = _GENERATED.fullmatch(line.strip())
    title, author, number = (
        (match.group("title"), match.group("user"), match.group("number"))
        if match else (line.strip(), "", "")
    )
    if author.lower().startswith("dependabot"):
        return None
    title = _markdown_text(title).strip()
    if not title or re.match(r"release\b", title, re.IGNORECASE):
        return None
    conventional = _CONVENTIONAL.fullmatch(title)
    if conventional is None:
        return Change("other", title, pr=number, author=author)
    kind = conventional.group("type").lower()
    scope = (conventional.group("scope") or "").strip()
    if kind in ("chore", "build") and scope.lower().startswith("deps"):
        return None
    if kind not in _KINDS and kind not in _OTHER_TYPES:
        # A colon in a plain title, such as "Note: ...", is not a prefix.
        return Change("other", title, pr=number, author=author)
    return Change(
        _KINDS.get(kind, "other"),
        conventional.group("rest").strip(),
        scope=scope if kind in _KINDS else (scope or kind),
        pr=number,
        author=author,
        breaking=bool(conventional.group("bang")),
    )


def parse_release_body(body: object) -> tuple[list[str], list[Change]]:
    """Return the upgrade notes and the changes a release body lists."""
    if not isinstance(body, str):
        return [], []
    notes: list[str] = []
    changes: list[Change] = []
    section = None
    open_note = False
    for raw in _LINE_END.split(body[:_MAX_BODY_CHARS])[:_MAX_BODY_LINES]:
        line = raw.strip()
        heading = _HEADING.fullmatch(line)
        if heading:
            section = _section_of(heading.group(1))
            open_note = False
            continue
        if section == "notes":
            if not line:
                open_note = False
                continue
            bullet = _BULLET.fullmatch(line)
            if bullet:
                notes.append(bullet.group(1))
            elif open_note and notes:
                # A wrapped bullet or paragraph goes on.
                notes[-1] += " " + line
            else:
                notes.append(line)
            open_note = True
        elif section == "changes":
            bullet = _BULLET.fullmatch(line)
            if bullet:
                change = parse_change(bullet.group(1))
                if change is not None:
                    changes.append(change)
    return notes, changes


def select_releases(releases: Iterable[dict[str, Any]], current: str, latest: str) -> list[Release]:
    """Return the releases after *current* up to *latest*, newest first."""
    current_key = parse_version(current)
    latest_key = parse_version(latest)
    if current_key is None or latest_key is None:
        return []
    allow_pre = is_prerelease(current_key)
    picked: list[tuple[tuple[int, ...], Release]] = []
    seen = set()
    for item in releases:
        key = parse_version(item.get("tag_name"))
        if key is None or key in seen or item.get("draft") is True:
            continue
        if (item.get("prerelease") is True or is_prerelease(key)) and not allow_pre:
            continue
        if current_key < key <= latest_key:
            seen.add(key)
            notes, changes = parse_release_body(item.get("body"))
            picked.append((key, Release(item["tag_name"].strip().lstrip("v"), notes, changes)))
    picked.sort(key=lambda pair: pair[0], reverse=True)
    return [release for _, release in picked]


def _older_than_page(releases: Sequence[dict[str, Any]], current: str) -> bool:
    """Whether the page of releases may not reach back to *current*."""
    current_key = parse_version(current)
    keys = [key for item in releases if (key := parse_version(item.get("tag_name")))]
    return bool(current_key and keys) and len(releases) >= 100 and min(keys) > current_key


def _change_line(change: Change, s: Style) -> str:
    parts = ["  -"]
    if change.pr:
        parts.append(s.green(f"#{change.pr}"))
    scope = clean_text(change.scope, _SCOPE_LIMIT)
    if scope:
        parts.append(s.cyan(f"[{scope}]"))
    parts.append(clean_text(change.description))
    if change.breaking:
        parts.append(s.paint("(breaking)", "bold", "red"))
    author = clean_text(change.author, _AUTHOR_LIMIT)
    if author:
        parts.append(s.dim(f"@{author}"))
    return " ".join(part for part in parts if part)


def render_changelog(
    releases: Sequence[dict[str, Any]],
    current: str,
    latest: str,
    s: Style,
    *,
    max_changes: int = _MAX_CHANGES,
    max_notes: int = _MAX_NOTES,
) -> list[str]:
    """Return the lines that show what changed after *current* up to *latest*."""
    selected = select_releases(releases, current, latest)
    lines = [s.bold(f"Changes since {current}:")]
    if not selected:
        lines.append(f"  No release notes found. Read them at {s.cyan(RELEASES_URL)}")
        return lines
    several = len(selected) > 1
    notes = [
        (release.version, note) for release in selected for note in release.notes if clean_text(note)
    ]
    if notes:
        lines += ["", s.paint("Upgrade notes", "bold", "red")]
        for version, note in notes[:max_notes]:
            tag = s.dim(f"({version}) ") if several else ""
            lines.append(f"  {s.red('!')} {tag}{clean_text(_markdown_text(note))}")
        if len(notes) > max_notes:
            lines.append(f"  {s.dim(f'and {len(notes) - max_notes} more')}")
    shown = hidden = 0
    for kind, title, colour in SECTIONS:
        changes = [change for release in selected for change in release.changes if change.kind == kind]
        changes = [change for change in changes if clean_text(change.description)]
        if not changes:
            continue
        room = max(0, max_changes - shown)
        if not room:
            hidden += len(changes)
            continue
        lines += ["", s.paint(title, "bold", colour)]
        lines += [_change_line(change, s) for change in changes[:room]]
        shown += min(room, len(changes))
        hidden += max(0, len(changes) - room)
    if hidden:
        lines += ["", f"  {s.dim(f'and {hidden} more changes')}"]
    if not notes and not shown and not hidden:
        lines.append("  The release notes list no changes.")
    if _older_than_page(releases, current):
        lines += ["", f"  Older releases are not shown: {s.cyan(RELEASES_URL)}"]
    lines += ["", f"Full release notes: {s.cyan(RELEASES_URL)}"]
    return lines


# ---------------------------------------------------------------------------
# State: the cached latest version and the one-time lines
# ---------------------------------------------------------------------------

def state_path() -> Path:
    """Return the update state file, beside the telemetry config."""
    override = os.environ.get(STATE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return _telemetry._config_path().parent / "update.json"


def read_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def update_state(
    update: Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    lock_timeout: float = _LOCK_TIMEOUT,
) -> dict[str, Any] | None:
    """Run one read-modify-write of the state under a cross-process lock.

    *update* returns the dict to write, or None to leave the file as it is.
    Returns the state now on disk, or None if the lock or the write failed.
    Never raises.
    """
    try:
        path = state_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with file_lock(path, timeout=lock_timeout):
            current = read_state()
            updated = update(current)
            if updated is None:
                return current
            write_atomic(
                path,
                json.dumps(updated, indent=2, sort_keys=True) + "\n",
                mode=0o600,
                allow_symlinks=True,
            )
            return updated
    except Exception:
        return None


def _timestamp(value: object, now: float) -> float | None:
    """Return *value* as a past time in seconds, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value > now + _CLOCK_SLACK:
        return None
    return float(value)


def _within(value: object, now: float, seconds: float) -> bool:
    stamp = _timestamp(value, now)
    return stamp is not None and now - stamp < seconds


def _fetch_due(state: dict[str, Any], now: float) -> bool:
    """Whether a day has passed since the last request to PyPI, or none was made."""
    return not (
        _within(state.get("checked_at"), now, CHECK_INTERVAL)
        or _within(state.get("attempted_at"), now, CHECK_INTERVAL)
    )


def _cached_latest(state: dict[str, Any]) -> str | None:
    latest = state.get("latest")
    return latest if parse_version(latest) is not None else None


def save_latest(latest: str, now: float | None = None, *, lock_timeout: float = _LOCK_TIMEOUT) -> bool:
    now = time.time() if now is None else now

    def record(current: dict[str, Any]) -> dict[str, Any]:
        current["latest"] = latest
        current["checked_at"] = now
        return current

    return update_state(record, lock_timeout=lock_timeout) is not None


def automatic_check_enabled(state: dict[str, Any] | None = None) -> bool:
    state = read_state() if state is None else state
    return state.get("automatic_check") is not False


def set_automatic_check(enabled: bool) -> bool:
    def record(current: dict[str, Any]) -> dict[str, Any]:
        current["automatic_check"] = bool(enabled)
        return current

    return update_state(record) is not None


# ---------------------------------------------------------------------------
# The automatic notice
# ---------------------------------------------------------------------------

def _is_tty(stream: Any) -> bool:
    try:
        return stream is not None and stream.isatty() is True
    except Exception:
        return False


def _true(name: str) -> bool:
    return _telemetry._parse_bool(os.environ.get(name)) is True


def notice_check_due(
    command: str,
    *,
    excluded: Collection[str],
    machine_output: bool,
    stdout: Any,
    stderr: Any,
) -> bool:
    """Whether *command* may check for, and show, a new version notice."""
    return not (
        command in excluded
        or machine_output
        or not (_is_tty(stdout) and _is_tty(stderr))
        or _true("DO_NOT_TRACK")
        or _true(NO_CHECK_ENV)
        or _telemetry._in_ci()
        or _telemetry._throwaway_env()
        or parse_version(__version__) is None
    )


@dataclass
class PendingNotice:
    """The notice a command may show at exit, and the check started for it."""

    latest: str | None
    thread: Any = None
    result: dict[str, Any] = field(default_factory=dict)
    stderr: Any = None
    stdout: Any = None


def _background_fetch(result: dict[str, Any], fetch: Callable[..., str]) -> None:
    try:
        result["latest"] = fetch(timeout=NOTICE_TIMEOUT)
    except Exception:
        result["failed"] = True


def start_notice_check(
    command: str,
    *,
    excluded: Collection[str] = (),
    machine_output: bool = False,
    stdout: Any = None,
    stderr: Any = None,
    now: float | None = None,
    fetch: Callable[..., str] | None = None,
) -> PendingNotice | None:
    """Prepare the notice for a command that is about to run.

    Returns None when the command shows no notice. When the cached answer
    is a day old, claims the next check in the state file and starts it in a
    daemon thread. Never raises.
    """
    try:
        stdout = sys.stdout if stdout is None else stdout
        stderr = sys.stderr if stderr is None else stderr
        if not notice_check_due(
            command, excluded=excluded, machine_output=machine_output, stdout=stdout, stderr=stderr,
        ):
            return None
        state = read_state()
        if not automatic_check_enabled(state):
            return None
        pending = PendingNotice(_cached_latest(state), stderr=stderr, stdout=stdout)
        now = time.time() if now is None else now
        if not _fetch_due(state, now):
            return pending
        claimed = False

        def claim(current: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal claimed
            # Another process may have checked, or claimed the check, since.
            if not automatic_check_enabled(current) or not _fetch_due(current, now):
                return None
            current["attempted_at"] = now
            claimed = True
            return current

        if update_state(claim, lock_timeout=_NOTICE_LOCK_TIMEOUT) is None or not claimed:
            return pending
        import threading

        pending.thread = threading.Thread(
            target=_background_fetch,
            args=(pending.result, fetch or fetch_latest),
            name="agent-strace-update-check",
            daemon=True,
        )
        pending.thread.start()
        return pending
    except Exception:
        return None


def notice_line(latest: str, s: Style) -> str:
    return (
        f"agent-strace {s.green(latest)} is available (you have {__version__}). "
        f"Run {s.cyan(repr('agent-strace update'))} to see what changed."
    )


def _show_notice(pending: PendingNotice, now: float) -> bool:
    latest = pending.latest
    if not latest or not newer_available(__version__, latest):
        return False
    marked = False
    hint = False

    def mark(current: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal marked, hint
        if not automatic_check_enabled(current):
            return None
        if current.get("notice_version") == latest and _within(
            current.get("notice_shown_at"), now, CHECK_INTERVAL
        ):
            return None
        hint = current.get("notice_hint_shown") is not True
        current["notice_version"] = latest
        current["notice_shown_at"] = now
        current["notice_hint_shown"] = True
        marked = True
        return current

    if update_state(mark, lock_timeout=_NOTICE_LOCK_TIMEOUT) is None or not marked:
        return False
    s = style_for(pending.stderr)
    # Keep the command's own output above the notice.
    pending.stdout.flush()
    pending.stderr.write(notice_line(latest, s) + "\n")
    if hint:
        pending.stderr.write(s.dim(NOTICE_HINT) + "\n")
    pending.stderr.flush()
    return True


def finish_notice(pending: PendingNotice | None, *, show: bool = True, now: float | None = None) -> bool:
    """Show the notice if one is due, and save a check that finished in time.

    Waits at most ``NOTICE_WAIT`` seconds for a check still running. Ctrl-C
    during that wait only ends the wait, since the command has finished.
    Returns whether the notice was shown. Never raises.
    """
    if pending is None:
        return False
    shown = False
    try:
        now = time.time() if now is None else now
        if show:
            shown = _show_notice(pending, now)
        if pending.thread is not None:
            try:
                pending.thread.join(NOTICE_WAIT)
            except KeyboardInterrupt:
                return shown
            latest = pending.result.get("latest")
            if isinstance(latest, str):
                save_latest(latest, now, lock_timeout=_NOTICE_LOCK_TIMEOUT)
    except Exception:
        pass
    return shown


def maybe_show_setup_star(*, stdout: Any = None, stderr: Any = None) -> bool:
    """Show the star line once ever, after a successful interactive setup.

    Marked in the state file before it is written, so it never shows twice;
    if the mark cannot be saved, nothing is written. Never raises.
    """
    try:
        stdout = sys.stdout if stdout is None else stdout
        stderr = sys.stderr if stderr is None else stderr
        if not (_is_tty(stdout) and _is_tty(stderr)):
            return False
        if _true("DO_NOT_TRACK") or _telemetry._in_ci() or _telemetry._throwaway_env():
            return False
        marked = False

        def mark(current: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal marked
            if current.get("setup_star_shown") is True:
                return None
            current["setup_star_shown"] = True
            marked = True
            return current

        if update_state(mark) is None or not marked:
            return False
        s = style_for(stderr)
        star, _, rest = SETUP_STAR.partition(" ")
        star = star if _encodes(stderr, star) else "*"
        text, _, url = rest.rpartition(" ")
        stdout.flush()
        stderr.write(f"{s.yellow(star)} {text} {s.cyan(url)}\n")
        stderr.flush()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# How agent-strace was installed
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Install:
    kind: str  # uv-tool, pipx, pip, source, uvx or unknown
    argv: tuple[str, ...] = ()
    location: str = ""


def _parts(path: str) -> list[str]:
    return [part.lower() for part in Path(path).parts]


def _inside(path: str, root: str) -> bool:
    try:
        path = os.path.normcase(os.path.abspath(path))
        root = os.path.normcase(os.path.abspath(root))
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _default_user_site() -> str:
    try:
        import site

        return site.getusersitepackages() or ""
    except Exception:
        return ""


def _default_has_pip() -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec("pip") is not None
    except Exception:
        return False


def detect_install(
    *,
    prefix: str | None = None,
    base_prefix: str | None = None,
    executable: str | None = None,
    package_file: str | None = None,
    user_site: str | None = None,
    has_pip: bool | None = None,
) -> Install:
    """Tell how this agent-strace was installed, from paths alone."""
    prefix = sys.prefix if prefix is None else prefix
    base_prefix = getattr(sys, "base_prefix", prefix) if base_prefix is None else base_prefix
    executable = sys.executable if executable is None else executable
    if package_file is None:
        package_file = str(Path(__file__).resolve().parent / "__init__.py")
    package_parts = _parts(package_file)
    prefix_parts = _parts(prefix)
    if not any(part in ("site-packages", "dist-packages") for part in package_parts):
        return Install("source", location=str(Path(package_file).parent))
    uv_index = prefix_parts.index("uv") if "uv" in prefix_parts else -1
    after_uv = prefix_parts[uv_index + 1:] if uv_index >= 0 else []
    # uv keeps each tool in <tool dir>/<name> and writes uv-receipt.toml there;
    # the tool dir is uv/tools, or uv/data/tools on Windows, unless moved.
    if after_uv[-2:] == ["tools", PACKAGE] or Path(prefix, "uv-receipt.toml").is_file():
        return Install("uv-tool", _UPGRADE_COMMANDS["uv-tool"], prefix)
    # uvx runs from a throwaway environment in uv's cache.
    if any(part.startswith(("archive-v", "builds-v")) for part in after_uv):
        return Install("uvx", location=prefix)
    if prefix_parts[-3:] == ["pipx", "venvs", PACKAGE] or Path(prefix, "pipx_metadata.json").is_file():
        return Install("pipx", _UPGRADE_COMMANDS["pipx"], prefix)
    has_pip = _default_has_pip() if has_pip is None else has_pip
    if not has_pip or not executable:
        return Install("unknown", location=prefix)
    pip = (executable, "-m", "pip", "install", "--upgrade")
    if os.path.normcase(os.path.abspath(prefix)) != os.path.normcase(os.path.abspath(base_prefix)):
        return Install("pip", (*pip, PACKAGE), prefix)
    user_site = _default_user_site() if user_site is None else user_site
    if user_site and _inside(package_file, user_site):
        return Install("pip", (*pip, "--user", PACKAGE), user_site)
    return Install("unknown", location=prefix)


def _display(argv: Sequence[str]) -> str:
    return shlex.join(argv)


def _manual_commands(out: TextIO, s: Style) -> None:
    out.write("Upgrade it with the command for the tool that installed it:\n")
    for argv in (*_UPGRADE_COMMANDS.values(), ("python", "-m", "pip", "install", "--upgrade", PACKAGE)):
        out.write(f"  {s.cyan(_display(argv))}\n")


def installed_executable() -> str | None:
    """Return the agent-strace program to ask for its version after an upgrade."""
    name = "agent-strace.exe" if os.name == "nt" else "agent-strace"
    candidates = []
    if sys.argv and Path(sys.argv[0]).name.lower().startswith("agent-strace"):
        candidates.append(sys.argv[0])
    if sys.executable:
        candidates.append(str(Path(sys.executable).parent / name))
    found = shutil.which("agent-strace")
    if found:
        candidates.append(found)
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    return None


def installed_version() -> str | None:
    """Run the installed ``agent-strace --version`` and return the version it prints.

    This process still has the old modules loaded, so only a new process can
    tell which version is installed now.
    """
    executable = installed_executable()
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "--version"],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    match = re.search(r"^agent-strace (\S+)\s*$", result.stdout or "", re.MULTILINE)
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------

# Our own pixel letters, five rows each.
_GLYPHS = {
    "a": (".##.", "#..#", "####", "#..#", "#..#"),
    "g": (".###", "#...", "#.##", "#..#", ".###"),
    "e": ("####", "#...", "###.", "#...", "####"),
    "n": ("#..#", "##.#", "#.##", "#..#", "#..#"),
    "t": ("#####", "..#..", "..#..", "..#..", "..#.."),
    "-": ("...", "...", "###", "...", "..."),
    "s": (".###", "#...", ".##.", "...#", "###."),
    "r": ("###.", "#..#", "###.", "#.#.", "#..#"),
    "c": (".###", "#...", "#...", "#...", ".###"),
}
TAGLINE = "every agent session, on the record"


def banner_lines(unicode: bool = True) -> list[str]:
    """Return the agent-strace banner: five rows of pixel letters.

    *unicode* draws with full blocks; otherwise with ``#``, for a stream
    that cannot encode them.
    """
    pixel = "█" if unicode else "#"
    rows = []
    for row in range(5):
        glyphs = (_GLYPHS[letter][row] for letter in PACKAGE)
        rows.append("  " + " ".join(glyphs).replace("#", pixel).replace(".", " ").rstrip())
    return rows


def _encodes(stream: Any, text: str) -> bool:
    try:
        text.encode(getattr(stream, "encoding", None) or "ascii")
        return True
    except (LookupError, UnicodeError):
        return False


def write_updated(latest: str, out: TextIO) -> None:
    """Write the banner, the updated line and the project links."""
    s = style_for(out)
    lines = s.gradient(banner_lines(_encodes(out, "█")))
    out.write("\n" + "\n".join(lines) + "\n")
    out.write(f"  {s.dim(TAGLINE)}\n\n")
    out.write(f"{s.bold('agent-strace has been updated to')} {s.paint(latest, 'bold', 'green')}{s.bold('.')}\n\n")
    star = "★" if _encodes(out, "★") else "*"
    out.write(f"{s.yellow(star)} Enjoying agent-strace? Star it on {s.cyan(REPO_URL)}\n")
    out.write(f"Follow along on X ({s.cyan(X_URL)}) or LinkedIn ({s.cyan(LINKEDIN_URL)})\n")
    out.write(f"Questions or ideas? {s.cyan(DISCUSSIONS_URL)}\n")


def _confirm(prompt: str, out: TextIO) -> bool:
    out.write(prompt)
    out.flush()
    try:
        answer = sys.stdin.readline()
    except (OSError, ValueError, KeyboardInterrupt):
        answer = ""
    if not answer:
        out.write("\n")
        return False
    return answer.strip().lower() in ("", "y", "yes")


def _write_changelog(current: str, latest: str, out: TextIO, s: Style) -> None:
    try:
        releases = fetch_releases(timeout=COMMAND_TIMEOUT)
    except UpdateCheckError as exc:
        out.write(
            f"Could not load the release notes from GitHub ({clean_text(str(exc))}).\n"
            f"Read them at {s.cyan(RELEASES_URL)}\n"
        )
        return
    out.write("\n".join(render_changelog(releases, current, latest, s)) + "\n")


def _cmd_set_check(enabled: bool, out: TextIO, err: TextIO) -> int:
    if not set_automatic_check(enabled):
        err.write(f"Could not save the update check setting to {state_path()}\n")
        return 1
    if enabled:
        out.write(
            "Automatic update check on: interactive commands ask PyPI at most once a day "
            "and print one line when a new version is out.\n"
        )
    else:
        out.write(
            "Automatic update check off. 'agent-strace update' still checks when you run it.\n"
        )
    return 0


def _resolve_program(argv: tuple[str, ...]) -> list[str] | None:
    if argv[0] in ("uv", "pipx"):
        program = shutil.which(argv[0])
        return None if program is None else [program, *argv[1:]]
    return list(argv)


def cmd_update(args: argparse.Namespace) -> int:
    """Check PyPI for a newer agent-strace, show what changed, and upgrade."""
    out, err = sys.stdout, sys.stderr
    s = style_for(out)
    check_only = bool(getattr(args, "check", False))
    assume_yes = bool(getattr(args, "yes", False))
    disable = bool(getattr(args, "disable_check", False))
    enable = bool(getattr(args, "enable_check", False))
    if disable or enable:
        if check_only or assume_yes:
            err.write("update --disable-check and --enable-check cannot be combined with --check or --yes.\n")
            return 2
        return _cmd_set_check(enable, out, err)

    current = __version__
    try:
        latest = fetch_latest(timeout=COMMAND_TIMEOUT)
    except UpdateCheckError as exc:
        err.write(f"Could not check PyPI for a new version: {clean_text(str(exc))}\n")
        return 2
    save_latest(latest)
    if parse_version(current) is None:
        err.write(f"Cannot compare this agent-strace version ({clean_text(current)}) with PyPI's ({latest}).\n")
        return 2
    if not newer_available(current, latest):
        if parse_version(latest) < parse_version(current) and not is_prerelease(parse_version(latest)):
            out.write(s.green(f"agent-strace {current} is newer than the latest release on PyPI ({latest}).") + "\n")
        else:
            out.write(s.green(f"agent-strace {current} is up to date.") + "\n")
        out.write(f"Release notes: {s.cyan(RELEASES_URL)}\n")
        return 0

    out.write(f"agent-strace {s.paint(latest, 'bold', 'green')} is available (you have {current}).\n\n")
    _write_changelog(current, latest, out, s)
    if check_only:
        out.write(f"\nRun {s.cyan(repr('agent-strace update'))} to upgrade.\n")
        return 1

    install = detect_install()
    out.write("\n")
    if install.kind == "source":
        out.write(
            f"agent-strace runs from a source checkout or an editable install ({install.location}), "
            "so nothing was changed. Update it with git pull.\n"
        )
        return 1
    if install.kind == "uvx":
        out.write(
            "agent-strace runs through uvx, which keeps no installed copy to upgrade. "
            f"Run {s.cyan('uvx agent-strace@latest')} to use {latest}.\n"
        )
        return 1
    if not install.argv:
        out.write("Could not tell how agent-strace was installed, so nothing was changed.\n")
        _manual_commands(out, s)
        return 1
    argv = _resolve_program(install.argv)
    if argv is None:
        out.write(
            f"{install.argv[0]} installed agent-strace but is not on PATH, so nothing was changed. "
            f"Run {s.cyan(_display(install.argv))} where {install.argv[0]} is available.\n"
        )
        return 1
    shown = _display(install.argv)
    if not assume_yes:
        if not (_is_tty(sys.stdin) and _is_tty(out)):
            out.write(
                f"Would run: {shown}\n"
                "Nothing was changed. Run 'agent-strace update --yes' to upgrade without a prompt.\n"
            )
            return 0
        if not _confirm(f"Update agent-strace {current} to {latest}? [Y/n] ", out):
            out.write("Not updated.\n")
            return 0
    out.write(f"Running: {s.cyan(shown)}\n")
    out.flush()
    err.flush()
    try:
        result = subprocess.run(argv, check=False)
    except OSError as exc:
        err.write(f"Could not run {shown}: {clean_text(str(exc))}\n")
        return 1
    if result.returncode != 0:
        err.write(
            f"{shown} failed with exit code {result.returncode}. "
            f"agent-strace {current} is still installed.\n"
        )
        return 1
    installed = installed_version()
    if installed != latest:
        err.write(
            f"{shown} finished, but agent-strace --version reports "
            f"{clean_text(installed or 'no version', 40)} instead of {latest}. "
            "Check which agent-strace comes first on your PATH.\n"
        )
        return 1
    write_updated(latest, out)
    return 0
