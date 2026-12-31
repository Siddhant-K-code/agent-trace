"""Explicit, local reviewer recommendations. Never a source of forge approvals.

The event carrying the answer supplies its clock and identity. A resumed child
can answer for many different changes, so neither the first task in the
session nor the latest answer in it identifies what was reviewed.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from .event_data import event_id_of
from .models import EventType, SessionMeta, TraceEvent, usable_object, usable_text, usable_time
from .redact import redact_value
from .store import TraceStore

_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
_NUMBER = re.compile(r"[1-9][0-9]{0,9}")
_REVISION = re.compile(r"[0-9a-fA-F]{7,40}")
_VERDICTS = {"recommend_merge", "request_changes", "conditional", "abstain", "unavailable"}


def _identifier(value: Any) -> str:
    text = usable_text(value)
    return text if _ID.fullmatch(text) and text not in {".", ".."} and redact_value(text) == text else ""


def _number(value: Any) -> str:
    if type(value) is int and 0 < value < 10**10:
        return str(value)
    text = usable_text(value)
    return text if _NUMBER.fullmatch(text) else ""


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("ambiguous reviewer result")
    return obj


def _target(data: dict[str, Any]) -> tuple[str, str] | None:
    repo = usable_text(data.get("repository"))
    pr = _number(data.get("number"))
    if pr and _REPO.fullmatch(repo) and repo.partition("/")[2].strip("."):
        return repo, pr
    return None


def _answer(event: TraceEvent) -> tuple[dict[str, Any], str]:
    data = usable_object(event.data)
    if "delegated_review" in data:
        return usable_object(data["delegated_review"]), "assistant_response.delegated_review"
    # No scanning Markdown, quoted examples, tool output, or the reviewer's prompt.
    text = usable_text(data.get("text"))
    if len(text) <= 8192 and text.lstrip().startswith("{"):
        try:
            body = json.loads(text, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            return {}, ""
        if isinstance(body, dict) and body.keys() == {"delegated_review"}:
            return usable_object(body["delegated_review"]), "assistant_response.text"
    return {}, ""


def _revision(value: Any, head: str) -> tuple[str | None, str]:
    if value is None or value == "":
        return None, "missing"
    if not _REVISION.fullmatch(usable_text(value)):
        return None, "ambiguous"
    observed = value.lower()
    if len(head) == 40 and _REVISION.fullmatch(head):
        if not head.lower().startswith(observed):
            return observed, "stale"
        if len(observed) == 40:
            return observed, "exact"
    return observed, "prefix" if len(observed) < 40 else "unknown"


def _child(event: TraceEvent) -> str:
    if event.event_type != EventType.SUBAGENT_START:
        return ""
    return _identifier(usable_object(event.data).get("child_session_id"))


def _delegation(
    starts: list[TraceEvent], answer: dict[str, Any], when: float,
) -> tuple[str | None, str]:
    """Use the recorded start of this turn. Don't guess between tied starts."""
    previous = [s for s in starts if s.timestamp <= when]
    if not previous:
        return None, "missing"
    latest = max(s.timestamp for s in previous)
    matches = [s for s in previous if s.timestamp == latest]
    explicit = "delegation_event_id" in answer
    if explicit:
        claimed = _identifier(answer["delegation_event_id"])
        matches = [s for s in matches if event_id_of(s) == claimed]
    if len(matches) != 1:
        return None, "ambiguous"
    turn = matches[0]
    request = _target(usable_object(turn.data.get("delegated_review_request")))
    if request and (
        request[0].lower() != answer["repository"].lower()
        or request[1] != _number(answer["number"])
    ):
        return None, "ambiguous"
    return event_id_of(turn), "explicit" if explicit else "by_time"


def delegated_reviews(
    parent_session_id: str,
    parent_events: Iterable[TraceEvent],
    children: Mapping[str, Iterable[TraceEvent]],
    *,
    repository: str = "",
    number: str | int = "",
    head_sha: str = "",
    merged_at: float | None = None,
) -> list[dict[str, Any]]:
    """Read standalone decisions from the parent's linked reviewer sessions.

    The caller supplies only direct children verified to share the parent's
    tenant. The parent must also record the delegation. Pass both repository
    and number to compare a particular GitHub change's head and merge time
    (Unix seconds). A timestamp tie does not establish pre-merge review.
    """
    if not _identifier(parent_session_id):
        return []
    starts: dict[str, list[TraceEvent]] = defaultdict(list)
    parent_events = list(parent_events)
    ids = Counter(map(event_id_of, parent_events))
    for event in parent_events:
        child = _child(event)
        if (
            child and child != parent_session_id
            and event.session_id in ("", parent_session_id)
            and _identifier(event_id_of(event)) and ids[event_id_of(event)] == 1
            and usable_time(event.timestamp) is not None
        ):
            starts[child].append(event)

    rows = []
    for child, turns in starts.items():
        if child not in children:
            continue
        events = list(children[child])
        counts = Counter(map(event_id_of, events))
        answers = [e for e in events if e.event_type == EventType.ASSISTANT_RESPONSE]
        # Only adapters explicitly marking a review request can report a
        # missing reply. An ordinary child may have been doing anything.
        turns.sort(key=lambda s: s.timestamp)
        for index, turn in enumerate(turns):
            request = usable_object(turn.data.get("delegated_review_request"))
            target = _target(request)
            if not target:
                continue
            end = turns[index + 1].timestamp if index + 1 < len(turns) else float("inf")
            if end == turn.timestamp or (index and turns[index - 1].timestamp == turn.timestamp):
                continue
            if any(
                usable_time(e.timestamp) is None or turn.timestamp <= e.timestamp < end
                for e in answers
            ):
                continue
            rows.append({
                "repository": target[0], "number": target[1], "revision": None,
                "revision_match": "missing", "verdict": "unavailable",
                "source": "subagent_start.delegated_review_request",
                "decided_at": None, "timing": "unknown",
                "parent_session_id": parent_session_id, "reviewer_session_id": child,
                "delegation_event_id": event_id_of(turn), "response_event_id": None,
                "linkage": "explicit",
            })
        for event in answers:
            response = _identifier(event_id_of(event))
            when = usable_time(event.timestamp)
            if (
                not response or counts[response] != 1 or when is None
                or event.session_id not in ("", child)
            ):
                continue
            answer, source = _answer(event)
            verdict = usable_text(answer.get("verdict"))
            target = _target(answer)
            if verdict not in _VERDICTS or not target:
                continue
            repo, pr = target
            start, linkage = _delegation(turns, answer, when)
            if linkage == "missing":
                continue
            revision, match = _revision(answer.get("revision"), "")
            rows.append({
                "repository": repo, "number": pr, "revision": revision,
                "revision_match": match, "verdict": verdict, "source": source,
                "decided_at": when, "timing": "unknown",
                "parent_session_id": parent_session_id, "reviewer_session_id": child,
                "delegation_event_id": start, "response_event_id": response, "linkage": linkage,
            })
    rows.sort(key=lambda row: (
        row["decided_at"] is None, row["decided_at"], row["reviewer_session_id"],
        row["response_event_id"] or row["delegation_event_id"],
    ))
    if repository or number:
        return for_pull_request(rows, repository, number, head_sha, merged_at)
    return rows


def for_pull_request(
    rows: Iterable[dict[str, Any]], repository: str, number: str | int,
    head_sha: str = "", merged_at: float | None = None,
) -> list[dict[str, Any]]:
    """Scope existing summaries without rereading live traces or changing the session report."""
    matches = []
    merged = usable_time(merged_at)
    for row in rows:
        if (
            row["repository"].lower() != usable_text(repository).lower()
            or row["number"] != _number(number)
        ):
            continue
        result = dict(row)
        if row["revision"]:
            _, result["revision_match"] = _revision(row["revision"], usable_text(head_sha))
        when = row["decided_at"]
        result["timing"] = "unknown"
        if merged is not None and when is not None and when != merged:
            result["timing"] = "before_merge" if when < merged else "after_merge"
        matches.append(result)
    return matches


def _replies(store: TraceStore, child: str) -> list[TraceEvent]:
    # A parent can start hundreds of children. Release each child's tool
    # payloads before loading the next one. Keep collisions for the ID check.
    events = store.load_events(child, validate_tenant_ids=True, strict_event_tenants=True)
    ids = Counter(map(event_id_of, events))
    return [
        e for e in events
        if e.event_type == EventType.ASSISTANT_RESPONSE or ids[event_id_of(e)] > 1
    ]


def session_reviews(
    store: TraceStore, parent: SessionMeta, events: list[TraceEvent],
) -> list[dict[str, Any]]:
    """Follow only reciprocal direct links. An unreadable child cannot fail the gate."""
    children = {}
    for child in {_child(e) for e in events}:
        if not child or child == parent.session_id:
            continue
        try:
            meta = store.load_meta(child)
            if meta.parent_session_id != parent.session_id or meta.tenant_id != parent.tenant_id:
                continue
            children[child] = _replies(store, child)
        except (OSError, ValueError, TypeError, RecursionError):
            continue
    return delegated_reviews(parent.session_id, events, children) if children else []
