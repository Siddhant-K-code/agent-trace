"""Compare recorded check snapshots with one explicitly chosen GitHub run.

Never run a command from a recording, resolve a short ID or consult today's
checkout. A workflow's reported head can differ from the ref its jobs tested.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Sequence

from .models import EventType, TraceEvent

_MAX_ID = (1 << 53) - 1
_RUN_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100})/actions/runs/([1-9][0-9]{0,15})/?"
)
_REMOTE = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,104})/?", re.ASCII | re.IGNORECASE,
)
_ERROR = "Cannot verify this GitHub Actions run. Check the run URL and read access."
_URL_SHAPE = "Expected https://github.com/OWNER/REPO/actions/runs/ID"
# A run object is a few kilobytes. Stop reading long before memory matters.
_MAX_RESPONSE = 1024 * 1024


@dataclass(frozen=True)
class GitHubRun:
    repository: str
    repository_id: int
    run_id: int
    attempt: int
    commit: str
    tree: str
    ci: str
    event: str


def _positive(value: object) -> bool:
    return type(value) is int and 0 < value <= _MAX_ID


def _object_id(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{40}", value)) and value != "0" * 40


def _run(repository: str, run_id: int, response: object) -> GitHubRun:
    if not isinstance(response, dict):
        raise ValueError(_ERROR)
    repo = response.get("repository")
    head = response.get("head_repository")
    commit = response.get("head_commit")
    if not all(isinstance(part, dict) for part in (repo, head, commit)):
        raise ValueError(_ERROR)
    # Refuse forks and redirects to a different repository. Do not attribute
    # the base repository's run to a different source with the same object.
    for source in (repo, head):
        name = source.get("full_name")
        if (not isinstance(name, str) or not name.isascii() or name.lower() != repository.lower()
                or not _positive(source.get("id")) or source["id"] != repo["id"]):
            raise ValueError(_ERROR)
    if (not _positive(response.get("id")) or response["id"] != run_id
            or not _positive(response.get("run_attempt"))
            or not _object_id(commit.get("id")) or commit["id"] != response.get("head_sha")
            or not _object_id(commit.get("tree_id")) or commit["tree_id"] == commit["id"]):
        raise ValueError(_ERROR)
    event = response.get("event")
    status = response.get("status")
    conclusion = response.get("conclusion")
    if not isinstance(event, str) or not event or "conclusion" not in response:
        raise ValueError(_ERROR)
    if status == "completed" and isinstance(conclusion, str) and conclusion:
        ci = conclusion if conclusion in ("success", "failure") else "inconclusive"
    elif status in ("queued", "in_progress", "waiting", "requested", "pending") and conclusion is None:
        ci = "pending"
    else:
        raise ValueError(_ERROR)
    return GitHubRun(
        repository.lower(), repo["id"], run_id, response["run_attempt"], commit["id"], commit["tree_id"],
        ci, event if event in ("pull_request", "push") else "other",
    )


def parse_run_url(url: object) -> tuple[str, int]:
    """Return the repository and run ID of a run URL, without any request."""
    match = _RUN_URL.fullmatch(url) if isinstance(url, str) else None
    if (not match or match[1].split("/")[1] in (".", "..") or not _positive(int(match[2]))):
        raise ValueError(_URL_SHAPE)
    return match[1], int(match[2])


def read_github_run(url: str) -> GitHubRun:
    """Read one current attempt from the fixed GitHub API origin."""
    from .pr_comment import PRCommentError, _platform_token, _request_json

    repository, number = parse_run_url(url)
    token, _ = _platform_token("github")
    try:
        response = _request_json(
            "GET", f"https://api.github.com/repos/{repository}/actions/runs/{number}", token, platform="github",
            max_bytes=_MAX_RESPONSE,
        )
    except (PRCommentError, ValueError, RecursionError):
        # Neither an error page nor the supplied URL belongs in a push diagnostic.
        raise ValueError(_ERROR) from None
    return _run(repository, number, response)


def _snapshot(state: object, *, before: bool) -> bool:
    if not isinstance(state, dict):
        return False
    required = {"version", "duration_ms", "base", "tree"}
    if before or "files" in state:
        required.add("files")
    return (state.keys() == required and type(state["version"]) is int and state["version"] == 1
            and type(state["duration_ms"]) is int and state["duration_ms"] >= 0
            and _object_id(state["base"]) and _object_id(state["tree"]) and state["base"] != state["tree"]
            and isinstance(state.get("files", []), list))


def _compare(before: object, after: object, remote: object, run: GitHubRun | None) -> dict:
    if not _snapshot(before, before=True) or not _snapshot(after, before=False):
        return {"state": "unavailable"}
    commit, tree = before["base"], before["tree"]
    if (commit, tree) != (after["base"], after["tree"]):
        return {"state": "changed"}
    if before["files"] or after.get("files"):
        return {"state": "dirty"}
    if run is None:
        return {"state": "local", "commit": commit, "tree": tree}
    origin = _REMOTE.fullmatch(remote) if isinstance(remote, str) else None
    if not origin:
        # No recorded origin, or one this client cannot read, is missing
        # evidence. "different" claims a mismatch it never saw.
        return {"state": "unavailable"}
    if (origin[1].lower() not in (run.repository, run.repository + ".git")
            or commit != run.commit or tree != run.tree):
        return {"state": "different"}
    return {
        "state": "matched", "commit": commit, "tree": tree, "repository_id": run.repository_id,
        "run_id": run.run_id, "attempt": run.attempt, "ci": run.ci, "event": run.event,
    }


def revisions_for(events: Sequence[TraceEvent], facts: dict[int, dict], *, chain_ok: bool,
                  attribution: dict, github_run: GitHubRun | None) -> dict[int, dict]:
    """Use only links already checked for unique IDs and order by verification_for."""
    if not chain_ok:
        return {index: {"state": "unverified"} for index in facts}
    remote = attribution.get("git_repo") if isinstance(attribution, dict) else None
    calls = {e.event_id: e for e in events if e.event_type == EventType.TOOL_CALL}
    reports = {}
    for index in facts:
        result = events[index]
        call = calls[result.parent_id]
        # A failed pre-capture produces no handle for after_check. Keep
        # that failure distinct from sessions recorded without snapshots.
        before = call.data.get("code_state")
        if isinstance(before, dict) and "unavailable" in before:
            reports[index] = {"state": "unavailable"}
        elif "code_state" not in call.data or "code_state" not in result.data:
            reports[index] = {"state": "missing"}
        elif result.redacted or result.data.get("capture") == "metadata-only":
            reports[index] = {"state": "unavailable"}
        else:
            reports[index] = _compare(
                before, result.data.get("code_state"), remote, github_run,
            )
    return reports
