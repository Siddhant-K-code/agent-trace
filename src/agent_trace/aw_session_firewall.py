"""Recompute two gh-aw firewall measurements from the original UAS bytes.

Follow github/gh-aw v1.4.15 pkg/cli/graders_native_firewall.go (v3). Require
the source inventory and checkpoint even when the upstream reader would
accept their absence. A freshly counted subset could otherwise turn a lost
denial into a zero or missing usage into perfect coverage.

Only fixed labels and aggregate counts cross the reporting boundary. Never
pass through a record, exception, filename, stored grade or grader message.
"""

from __future__ import annotations

import argparse
import io
import json
import ntpath
import posixpath
import sys
from pathlib import Path
from typing import Any

from .aw_session_checkpoint import ABSENT, INVALID, _no_duplicates, _reject_constant, verify
from .aw_session_import import FORMAT_VERSION, AwSessionFormatError, check_header
from .aw_session_usage import MAX_SAFE_TOKENS
from .jsonl_import import _too_deep
from .redact import contains_redaction_marker

_TOKEN = "token-accounting-coverage"
_NETWORK = "network-denial-count"
_ROOTS = ("sandbox/firewall/logs/", "sandbox/firewall/audit/")
_PROXY = tuple(root + "api-proxy-logs/token-usage.jsonl" for root in _ROOTS)
_AUDIT = tuple(root + "audit.jsonl" for root in _ROOTS)
_ALLOWED = ("TCP_TUNNEL", "TCP_MISS", "TCP_HIT", "TCP_MEM_HIT", "TCP_REFRESH_HIT", "TCP_REFRESH_MODIFIED")
# ECMAScript String.trim includes the byte order mark.
_SPACE = (
    " \t\r\n\v\f\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_Record = dict[str, Any]

_ERRORS = {
    "invalid_checkpoint": "Checkpoint verification failed. Obtain the original unmodified file.",
    "invalid_header": "Expected an original gh-aw session with a session.format header.",
    "unsupported_version": "Newer session or checkpoint version. Check for an agent-strace update.",
    "malformed_record": "The session contains an invalid record. Check the original artifact.",
    "unreadable_input": "Cannot read the session. Check the file or standard input.",
}


class GradeError(ValueError):
    """Only fixed category codes may cross the CLI error boundary."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _count(value: Any) -> int | None:
    if type(value) is float and value.is_integer():
        value = int(value)
    return value if type(value) is int and 0 <= value <= MAX_SAFE_TOKENS else None


def _unavailable(reason: str) -> _Record:
    return {"status": "unavailable", "value": None, "reason": reason}


def _measured(value: float | int, **counts: int) -> _Record:
    return {"status": "pass", "value": value, "counts": counts}


def _coverage(rows: list[_Record]) -> _Record:
    requests = {}
    for row in rows:
        data = row["data"]
        request_id = data.get("requestId")
        if (not isinstance(request_id, str) or not request_id
                or request_id.strip(_SPACE) != request_id or "***" in request_id
                or contains_redaction_marker(request_id)):
            return _unavailable("missing_request_id")
        usage = data.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        # Only the two canonical base counters matter. An observed zero counts.
        overflow = usage.get("overflowedTokens", [])
        pair = tuple(
            _count(usage.get(key)) if isinstance(overflow, list) and key not in overflow else None
            for key in ("inputTokens", "outputTokens")
        )
        if requests.setdefault(request_id, pair) != pair:
            return _unavailable("conflicting_request_counts")

    total = len(requests)
    covered = sum(None not in pair for pair in requests.values())
    return _measured(covered / total, coveredRequests=covered, recordedRequests=total,
                     duplicateRows=len(rows) - total, unidentifiedRows=0)


def _denials(rows: list[_Record]) -> _Record:
    allowed = denied = ignored = 0
    for row in rows:
        decision = row["data"].get("decision")
        if decision == "TCP_DENIED":
            denied += 1
        elif decision in _ALLOWED:
            allowed += 1
        elif decision in ("NONE", "NONE_NONE"):
            ignored += 1
        else:
            return _unavailable("unrecognized_decision")
    if allowed + denied == 0:
        return _unavailable("no_decisions")
    return _measured(denied, allowedRecords=allowed, deniedRecords=denied, ignoredRecords=ignored)


def _main_source(source: _Record, paths: tuple[str, ...]) -> bool:
    return (source.get("component") == "firewall" and source.get("phase") == "agent"
            and source.get("path") in paths)


def _grade(rows: list[_Record], sources: list[_Record], warnings: list[str],
           paths: tuple[str, ...], kind: str) -> _Record:
    """Check the original population independently for each grader."""
    audit = kind == "firewall.http_access"

    def inconsistent(reason: str) -> _Record:
        # With an inventory, gh-aw catches coordinate conflicts and gaps
        # before it runs the network grader's decision checks.
        return _unavailable("inconsistent_capture" if audit else reason)

    # A warning for the containing directory can mean a missing source, too.
    if any(path == warning or path.startswith(warning + "/") for warning in warnings for path in paths):
        return inconsistent("source_warning")
    declared = {}
    for source in sources:
        if not _main_source(source, paths):
            continue
        path = source["path"]
        count = _count(source.get("events"))
        if path in declared or count is None:
            return inconsistent("invalid_inventory")
        declared[path] = count

    indexed: dict[tuple[str, int], _Record] = {}
    observed = []
    for row in rows:
        prov = row["provenance"]
        if not _main_source(prov, paths):
            continue
        path, index = prov["path"], _count(prov.get("index"))
        if index is None or index >= declared.get(path, 0):
            return inconsistent("inconsistent_source")
        key = (path, index)
        if key in indexed:
            # Compare the entire record before discarding hosts or other data.
            # Ordinary Python equality would equate a boolean with a number.
            if json.dumps(indexed[key], sort_keys=True) != json.dumps(row, sort_keys=True):
                return inconsistent("conflicting_coordinate")
        else:
            indexed[key] = row
        observed.append(row)

    # Distinct in-range coordinates exhaust each declared zero-based stream.
    if len(indexed) != sum(declared.values()):
        return inconsistent("incomplete_source")
    if not indexed:
        return _unavailable("missing_access" if audit else "no_records")
    if any(row["type"] != kind for row in observed):
        return _unavailable("malformed_audit" if audit else "inconsistent_source")
    if not audit:
        return _coverage(observed)
    if len({path for path, _ in indexed}) != 1:
        return _unavailable("multiple_streams")
    return _denials(list(indexed.values()))


def _both_unavailable(reason: str) -> _Record:
    return {name: _unavailable(reason) for name in (_TOKEN, _NETWORK)}


def _record(line: bytes) -> _Record:
    # Use the same numeric representation as gh-aw for comparisons of repeated
    # source coordinates (200 and 200.0 agree, true and 1 do not).
    row = json.loads(line.decode("utf-8"), object_pairs_hook=_no_duplicates,
                     parse_constant=_reject_constant, parse_int=float)
    if (not isinstance(row, dict) or _too_deep(row)
            or not isinstance(row.get("type"), str) or not row["type"]
            or not isinstance(row.get("data"), dict) or not isinstance(row.get("provenance"), dict)):
        raise ValueError
    return row


def _collector(prov: _Record) -> bool:
    return (prov.get("component") == "collector" and prov.get("phase") == "conclusion"
            and prov.get("path") == "usage/aw_session.jsonl")


def _valid_inventory(inventory: _Record, warnings: int) -> bool:
    sources = inventory.get("sources")
    absent = inventory.get("absentComponents")
    if (not isinstance(sources, list) or _count(inventory.get("warnings")) != warnings
            or _count(inventory.get("untimedEvents")) is None
            or not isinstance(absent, list) or not all(isinstance(c, str) for c in absent)):
        return False
    for source in sources:
        if (not isinstance(source, dict) or _count(source.get("events")) is None
                or not all(isinstance(source.get(k), str) for k in ("component", "phase", "path"))):
            return False
        if source["component"] == "firewall" and "firewall" in absent:
            return False
    return True


def _warning_paths(collected: list[_Record], persisted: list[_Record]) -> list[str] | None:
    """Match finalizeUnifiedSession's warning count before normalizing paths."""
    paths = []
    reported = set()
    for warnings in (collected, persisted):
        for data in warnings:
            path, code, line = data.get("path"), data.get("code"), data.get("line")
            if (not isinstance(path, str) or "***" in path or contains_redaction_marker(path)
                    or not isinstance(code, str) or ("line" in data and _count(line) is None)):
                return None
            # A persisted warning without a line matches any collector line.
            # Repeated collector warnings still count separately.
            if warnings is collected:
                reported.add((path, code, line))
                reported.add((path, code, None))
            elif (path, code, line) in reported:
                continue
            path = posixpath.normpath(path.strip().replace("\\", "/"))
            if path in (".", "..") or path.startswith(("/", "../")) or ntpath.splitdrive(path)[0]:
                return None
            paths.append(path)
    return paths


def _check_format(line: bytes) -> None:
    try:
        header = _record(line)
    except (ValueError, RecursionError, OverflowError):
        raise GradeError("invalid_header") from None
    try:
        check_header(header)
    except AwSessionFormatError:
        version = _count(header["data"].get("version"))
        if header["type"] == "session.format" and version is not None and version > FORMAT_VERSION:
            raise GradeError("unsupported_version") from None
        raise GradeError("invalid_header") from None
    if not _collector(header["provenance"]) or _count(header["provenance"].get("index")) != 0:
        raise GradeError("invalid_header")


def _recompute(stream: io.BytesIO, checkpoint: str) -> _Record:
    inventory = None
    collected = []
    persisted = []
    next_index = 1
    rows = []
    for line in stream:
        row = _record(line)
        if row["type"] == "session.format":
            raise ValueError
        prov = row["provenance"]
        if _main_source(prov, _PROXY + _AUDIT):
            rows.append(row)
        if _collector(prov) and row["type"] != "session.checkpoint":
            # Header, warnings, optional routing events, then inventory.
            # The checkpoint uses the whole file's event count instead.
            if inventory is not None or _count(prov.get("index")) != next_index:
                return _both_unavailable("invalid_inventory")
            next_index += 1
            if row["type"] == "session.collection":
                inventory = row["data"]
            elif row["type"] == "session.collection_warning":
                collected.append(row["data"])
        elif row["type"] == "session.collection_warning":
            persisted.append(row["data"])

    if checkpoint == ABSENT:
        return _both_unavailable("missing_checkpoint")
    if inventory is None:
        return _both_unavailable("missing_inventory")
    warnings = _warning_paths(collected, persisted)
    if warnings is None:
        return _both_unavailable("unscoped_warning")
    if not _valid_inventory(inventory, len(warnings)):
        return _both_unavailable("invalid_inventory")
    sources = inventory["sources"]
    return {
        _TOKEN: _grade(rows, sources, warnings, _PROXY, "firewall.token_usage"),
        _NETWORK: _grade(rows, sources, warnings, _AUDIT, "firewall.http_access"),
    }


def grade_firewall(raw: bytes) -> _Record:
    """Read the same bytes we check. Return aggregates without importing a trace."""
    try:
        stream = io.BytesIO(raw)
        _check_format(stream.readline())
        checkpoint = verify(raw)
        if checkpoint.state == INVALID:
            raise GradeError("unsupported_version" if checkpoint.newer_version else "invalid_checkpoint")
        grades = _recompute(stream, checkpoint.state)
    except GradeError:
        raise
    except (ValueError, RecursionError, OverflowError):
        # The decoder and checkpoint verifier can name an offending member.
        raise GradeError("malformed_record") from None
    return {"gh_aw_reference": "v1.4.15", "implementation_version": 3,
            "checkpoint": checkpoint.state, "recomputed": grades}


def _summary(report: _Record) -> str:
    lines = ["Local firewall grades (gh-aw v1.4.15 rules, v3)"]
    for key, label in ((_TOKEN, "Token accounting coverage"), (_NETWORK, "Network denials")):
        grade = report["recomputed"][key]
        if grade["value"] is None:
            text = "unavailable (" + grade["reason"].replace("_", " ") + ")"
        elif key == _TOKEN:
            counts = grade["counts"]
            percent = f"{grade['value']:.2%}"
            if 0 < counts["coveredRequests"] < counts["recordedRequests"]:
                if percent == "100.00%":
                    percent = ">99.99%"
                elif percent == "0.00%":
                    percent = "<0.01%"
            text = f"{percent} ({counts['coveredRequests']}/{counts['recordedRequests']} requests)"
        else:
            counts = grade["counts"]
            text = f"{grade['value']} ({counts['allowedRecords']} allowed, {counts['ignoredRecords']} ignored)"
        lines.append(f"  {label:<27} {text}")
    return "\n".join(lines)


def cmd_grade_firewall(args: argparse.Namespace) -> int:
    if (not getattr(args, "grade_firewall", False) or not args.path
            or any(getattr(args, k, False) for k in ("discover", "enrich", "with_text"))
            or any(getattr(args, k, None) is not None for k in ("entire", "commits", "claude_action"))):
        sys.stderr.write("Usage: agent-strace import --grade-firewall <aw_session.jsonl|-> [--format text|json]\n")
        return 2
    try:
        if args.path == "-":
            stream = getattr(sys.stdin, "buffer", None)
            if stream is None:
                raise OSError
            raw = stream.read()
        else:
            raw = Path(args.path).expanduser().read_bytes()
        report = grade_firewall(raw)
    except (OSError, ValueError, RuntimeError) as exc:
        code = exc.code if isinstance(exc, GradeError) else "unreadable_input"
        sys.stderr.write(f"Cannot grade firewall evidence ({code}). {_ERRORS[code]}\n")
        return 1
    print(json.dumps(report, allow_nan=False) if getattr(args, "format", None) == "json" else _summary(report))
    return 0
