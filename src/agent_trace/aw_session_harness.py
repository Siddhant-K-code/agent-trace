"""Keep an imported gh-aw harness manifest and its observed attempts together.

The retry graders need the complete manifest even to report a measured zero.
Validate on both import and export. Never reconstruct a missing attempt from
messages, errors or another phase of the run.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

# gh-aw v1.4.15, actions/setup/js/harness_retry_record.cjs. A failure
# signature is a set of known identifiers, never an arbitrary error string.
_MAX_ATTEMPTS = 101
_CLASSES = frozenset("""
    cancelled runtime_guard watchdog unknown_error no_output content_filter
    model_endpoint_mismatch model_routing_failed invocation_cap_exceeded ai_credits_exhausted
    api_proxy_guard_rejected capi_quota_exceeded capi_server_error mcp_policy_blocked
    model_not_supported tool_call_id_schema_error incomplete_tool_call_stream
    http_400_response_error null_type_tool_call no_auth_info authentication_failed
    transient_error sdk_session_idle_timeout mcp_gateway_shutdown permission_denied
    capi_error_400 long_run_exit partial_execution copilot_model_verification
    overloaded_error rate_limit_error rate_limit_wait_exceeded max_turns no_deferred_marker
    invalid_model invalid_json_body connection_refused sandbox_runtime_crash
    cancelled_or_timed_out token_per_minute_rate_limit missing_api_key server_error
    unsupported_model_tools invalid_request startup_error agent_time_limit_exceeded
""".split())
_PATHS = ("agent/harness_retry.json", "usage/agent/harness_retry.json")
_ATTEMPT_FIELDS = (
    "attempt", "attemptId", "startupAttemptId", "exitCode", "failureClasses",
    "startedAt", "finishedAt", "outcome", "strategy", "backoffMs", "reason",
)
# These aliases take precedence in gh-aw. Dropping one while keeping the
# camelCase field could turn a conflict into a valid-looking observation.
_ALIASES = (
    "exit_code", "attempt_id", "startup_attempt_id", "failure_classes", "started_at",
    "finished_at", "backoff_ms", "attempt_results", "startup_attempt_results", "decision_results",
)


def _integer(value: Any) -> bool:
    return type(value) is int and abs(value) < 2**53


def _time(value: Any) -> bool:
    return _integer(value) and 0 <= value <= 8_640_000_000_000_000


def _failure(value: Any) -> bool:
    return isinstance(value, str) and value in _CLASSES


def _attempts(rows: Any, layer: str, parent: str = "") -> list[dict[str, Any]]:
    """Keep bounded, causal process observations in their reported order."""
    if not isinstance(rows, list) or len(rows) > _MAX_ATTEMPTS:
        raise ValueError
    result = []
    latest = 0
    for i, row in enumerate(rows, 1):
        if not isinstance(row, Mapping) or any(key in row for key in _ALIASES):
            raise ValueError
        number, code = row.get("attempt"), row.get("exitCode")
        classes, outcome = row.get("failureClasses"), row.get("outcome")
        local_id = f"{layer}:{i}"
        scoped = parent and row.get("attemptId") == f"{parent}:{local_id}"
        if (
            not _integer(number) or number != i
            or (not scoped and row.get("attemptId") != local_id)
            or (not parent and "startupAttemptId" in row)
            or row.get("startupAttemptId", parent if scoped else "") != parent
        ):
            raise ValueError
        if not isinstance(classes, list) or len(classes) > 16 or not all(map(_failure, classes)):
            raise ValueError
        if (
            outcome not in ("success", "failure", "cancelled", "interrupted")
            or (outcome != "failure" and i < len(rows))
            or "exitCode" not in row
            or (code is not None and not _integer(code))
            or (code is None) != (outcome == "interrupted")
            or (outcome == "success" and (code != 0 or classes))
            or (outcome == "failure" and code == 0)
        ):
            raise ValueError
        if (
            ("strategy" in row and row["strategy"] not in ("restart", "resume"))
            or ("reason" in row and not _failure(row["reason"]))
            or ("backoffMs" in row and not _time(row["backoffMs"]))
        ):
            raise ValueError
        for key in ("startedAt", "finishedAt"):
            if key in row:
                if not _time(row[key]) or row[key] < latest:
                    raise ValueError
                latest = row[key]
        kept = {k: row[k] for k in _ATTEMPT_FIELDS if k in row}
        kept["failureClasses"] = list(classes)
        result.append(kept)
    return result


def _manifest(data: Mapping[str, Any]) -> dict[str, Any]:
    # A decision list has its own validation rules and additional source rows.
    # Accept only manifests whose validity we can establish.
    if any(k in data for k in _ALIASES) or data.get("decisionResults", []) != []:
        raise ValueError
    # Accept the collector's single manifest. An earlier startup may have
    # failed before reaching the harness, otherwise its inner history is lost.
    parents = _attempts(data.get("startupAttemptResults", []), "startup")
    if any("startup_error" not in row["failureClasses"] for row in parents[:-1]):
        raise ValueError
    parent = parents[-1] if parents else {}
    rows = _attempts(data.get("attemptResults"), "harness", parent.get("attemptId", ""))
    if (
        not rows or not _integer(data.get("attempts")) or data["attempts"] != len(rows)
        or not _integer(data.get("exitCode")) or "startup_error" in parent.get("failureClasses", [])
    ):
        raise ValueError
    # A failure-ending chain is final only after the enclosing process exits.
    if rows[-1]["outcome"] == "failure" and (
        "finishedAt" not in parent or parent["outcome"] not in ("success", "failure")
    ):
        raise ValueError
    for row in rows:
        for key in ("startedAt", "finishedAt"):
            if key in row and not parent.get("startedAt", 0) <= row[key] <= parent.get("finishedAt", 2**53):
                raise ValueError
    result = {"attempts": data["attempts"], "exitCode": data["exitCode"], "attemptResults": rows}
    if "startupAttemptResults" in data:
        result["startupAttemptResults"] = parents
    return result


def harness_records(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Project the main harness source only. Ambiguity drops the whole group."""
    if not isinstance(records, Sequence):
        return []
    kept: list[dict[str, Any]] = []
    expected: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, Mapping):
            return []
        kind = record.get("type")
        if kind not in ("harness.retry", "harness.attempt"):
            continue
        source = record.get("provenance")
        if not isinstance(source, Mapping):
            return []
        if source.get("component") != "harness" or source.get("phase") != "agent":
            continue
        path, index = source.get("path"), source.get("index")
        data = record.get("data")
        if path not in _PATHS or not _integer(index) or index != len(kept) or not isinstance(data, Mapping):
            return []
        if not kept:
            if kind != "harness.retry":
                return []
            try:
                payload = _manifest(data)
            except ValueError:
                return []
            for layer, key in (("startup", "startupAttemptResults"), ("harness", "attemptResults")):
                expected.extend(dict(row, layer=layer) for row in payload.get(key, []))
        else:
            if kind != "harness.attempt" or path != kept[0]["provenance"]["path"] or index > len(expected):
                return []
            # Only emit an actual matching observation. Check types too:
            # Python would otherwise treat True as equal to 1.
            payload = expected[index - 1]
            if any(k in data for k in _ALIASES):
                return []
            for key in (*_ATTEMPT_FIELDS, "layer"):
                if (key in payload) != (key in data):
                    return []
                if type(data.get(key)) is not type(payload.get(key)) or data.get(key) != payload.get(key):
                    return []
        prov = {key: source[key] for key in ("component", "phase", "path", "index")}
        for key in ("attemptId", "startupAttemptId"):
            if key in source:
                if key not in payload or source[key] != payload[key]:
                    return []
                prov[key] = source[key]
        event = {"type": kind, "data": payload, "provenance": prov}
        observed = payload.get("startedAt", record.get("timestamp", source.get("timestampMs")))
        for obj, name, target in ((record, "timestamp", event), (source, "timestampMs", prov)):
            if name in obj:
                stamp = obj[name]
                if not _time(stamp) or stamp != observed:
                    return []
                target[name] = stamp
        kept.append(event)
    # Older collectors wrote just the summary. Never emit a partial set of
    # projected attempts from a newer source.
    return kept if len(kept) in (1, len(expected) + 1) else []
