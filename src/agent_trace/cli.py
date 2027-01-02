"""CLI entry point.

Usage:
    agent-strace record [--no-redact] -- <server-command> [args...]
    agent-strace record-http [--no-redact] --url <remote-url> [--port <local-port>] [--ca-file <file>] [--allow-host <name>]
    agent-strace setup [--no-redact] [--code-state] [--global]
    agent-strace hook <event>
    agent-strace replay [session-id]
    agent-strace list
    agent-strace inspect <session-id>
    agent-strace export <session-id> [--format json|csv|otlp]
"""

from __future__ import annotations

import argparse
import codecs
import csv
import json
import math
import os
import re
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import TextIO

from . import __version__
from .store import default_trace_dir
from .setup_verify import (
    CodexPlugin,
    codex_has_agenttrace_hooks,
    codex_hooks_cleanup,
    codex_plugin_remove_commands,
    find_codex_plugins,
    find_copilot_plugins,
    grok_build_claude_hook_files,
    grok_build_cursor_hook_files,
    verify_claude_managed,
    verify_claude_setup,
    verify_codex_setup,
    verify_copilot_managed,
)
from .live_verify import (
    CODEX_CAPTURE_GUIDANCE,
    CODEX_TRUST_GUIDANCE,
    LiveCaptureError,
    format_live_capture_text,
    inspect_live_capture,
    live_capture_failure_diagnostic,
)
from .entry import HOOK_PROVIDERS, HOOK_SCOPES
from .hook_config import claude_config_dir as _claude_config_dir
from .hook_config import claude_managed_settings_dir as _claude_managed_settings_dir
from .hook_config import codex_config_dir as _codex_config_dir
from .hook_config import gemini_config_dir as _gemini_config_dir
from .hooks import CODE_STATE_FLAG, HOOK_EVENTS, METADATA_ONLY_FLAG, hook_main
from .http_proxy import HTTPProxyServer
from .a2a import cmd_a2a_tree
from .mcp_server import cmd_mcp
from .annotate import cmd_annotate
from .approval import APPROVAL_STATES, cmd_approval
from .rbac import cmd_rbac
from .iac import cmd_apply, cmd_config_diff
from .sso import cmd_auth
from .login import cmd_login, cmd_logout
from .push import cmd_push
from .baseline import _mean, cmd_baseline
from .blame import cmd_blame
from .compliance import (
    _parse_time_bound,
    cmd_audit_readiness,
    cmd_compliance,
    cmd_export_eu_ai_act,
    cmd_verify_export,
)
from .compliance_report import cmd_compliance_report
from .drift import cmd_drift, cmd_fingerprint
from .identity import cmd_identity
from .workspace import cmd_workspace
from .langfuse_export import SINCE_DAYS_FORM, cmd_export_scores, parse_since_days
from .oncall import cmd_oncall
from .optimize import cmd_optimize
from .freshness import cmd_freshness
from .standup import cmd_standup
from .audit import cmd_audit, verify_chain
from .cost import PRICING, cmd_cost
from .cognitive_debt import CognitiveDebtInputError, cmd_cognitive_debt
from .context_score import cmd_context_score
from .skills import cmd_skills
from .skills_eval import DEFAULT_RUNS as _SKILLS_EVAL_DEFAULT_RUNS
from .skills_eval import DEFAULT_TIMEOUT as _SKILLS_EVAL_DEFAULT_TIMEOUT
from .skills_eval import PRESETS as _SKILLS_EVAL_PRESETS
from .skills_eval import cmd_skills_eval
from .curve import cmd_curve
from .dashboard import cmd_dashboard
from .shadow_ai import cmd_audit_tools
from .inflation import cmd_inflation
from .diff import cmd_diff
from .eval import cmd_eval
from .explain import cmd_explain
from .jsonl_import import cmd_import
from .policy import cmd_policy
from .policy_backtest import (
    cmd_policy_backtest,
    cmd_policy_coverage,
    cmd_policy_diff,
)
from .pr_comment import cmd_pr_comment
from .disclosure_check import add_disclosure_arguments as add_review_disclosure_arguments
from .reviewability import add_artifact_arguments as add_review_artifact_arguments
from .reviewability import add_ci_arguments as add_review_ci_arguments
from .reviewability import add_coverage_arguments as add_review_coverage_arguments
from .reviewability import add_link_arguments as add_review_link_arguments
from .reviewability import add_threshold_arguments as add_review_threshold_arguments
from .reviewability import cmd_review
from .review_gate import add_gate_arguments as add_review_gate_arguments
from .postmortem import cmd_postmortem
from .project_budget import (
    ProjectBudgetConfigError,
    enforce_new_session_budget,
    load_project_budget_config,
)
from .share import cmd_share
from .assignment import cmd_score
from .token_budget import cmd_token_budget
from . import telemetry as _product_telemetry
from .anonymize import cmd_anonymize_export
from .integrations import _INTEGRATIONS
from .budget_report import cmd_budget_report
from .team_report import cmd_team_report
from .org_report import cmd_org_report
from .tenancy import cmd_tenant
from .tickets import start_tickets
from .compare import cmd_compare
from .compaction import cmd_compaction
from .freeze import cmd_freeze, cmd_regression
from .timeline import cmd_timeline
from .config_watch import cmd_config_watch
from .lint import cmd_lint
from .mcp_scan import cmd_mcp_scan
from .retention import cmd_retention
from .backfill import cmd_backfill_meta
from .health import cmd_health
from .external_evidence import add_external_arguments
from .review_note import NOTES_REF, add_note_arguments, cmd_verify_note
from .sample import cmd_sample
from .server import DEFAULT_MAX_BODY_BYTES, allowed_host_name, cmd_server, max_body_bytes
from .validation import cmd_validate
from .watch import cmd_watch
from .why import cmd_why
from .event_data import (
    NonObjectEventDataError,
    UnusableTenantError,
    UnusableTimestampError,
    duration_ms_of,
    event_id_of,
    parent_id_of,
    require_object_event_data,
    require_otlp_session_times,
    require_otlp_timestamps,
    require_usable_session_times,
    require_usable_tenant,
    require_usable_timestamps,
    str_field,
)
from .failures import llm_failure, session_errors
from .http_post import parse_header, url_problem
from .inert import escape_surrogates, inert
from .models import EventType, SessionMeta, TraceEvent, usable_count
from .otlp_proto import PROTOCOL_JSON, resolve_protocol
from .proxy import MCPProxy
from .replay import for_stream, format_event, format_summary, list_sessions, replay_session
from .review_hint import maybe_print_review_hint
from .style import Style, style_for
from . import update as _update_notice
from .update import cmd_update
from .store import (
    AmbiguousSessionPrefixError,
    CorruptSessionMetaError,
    InvalidSessionIDError,
    RefusedSessionError,
    TraceStore,
)
from .subagent import (
    cmd_replay_tree,
    cmd_stats_tree,
    cmd_tree,
    in_session_subagents,
    short_agent_id,
)


def _print_live_event(event: TraceEvent) -> None:
    """Print event to stderr during recording."""
    line = for_stream(format_event(event), sys.stderr)
    sys.stderr.write(f"\r{line}\n")
    sys.stderr.flush()


def _redact_setting(args: argparse.Namespace) -> bool | None:
    """Return explicit redaction setting, or None to use env/defaults."""
    if getattr(args, "no_redact", False):
        return False
    if getattr(args, "redact", False):
        return True
    return None


def _parent_session_id(args: argparse.Namespace) -> str:
    return (
        getattr(args, "parent", None)
        or os.environ.get("AGENT_STRACE_PARENT_SESSION", "")
    )


def _resolve_parent_session_id(store: TraceStore, args: argparse.Namespace) -> str | None:
    """Return the parent's full session ID, or "" when no parent is given.

    When no session matches, print one line and return None. The caller
    then exits before it creates a session.
    """
    raw = _parent_session_id(args)
    if not raw:
        return ""
    found = store.find_session(raw)
    if found is None:
        sys.stderr.write(f"Parent session not found: {raw}\n")
    return found


def _parent_event_id() -> str:
    return os.environ.get("AGENT_STRACE_PARENT_EVENT", "")


def _parent_depth(store: TraceStore, parent_session_id: str) -> int:
    if not parent_session_id:
        return 0
    try:
        parent_meta = store.load_meta(parent_session_id)
        return usable_count(parent_meta.depth) + 1
    except Exception:
        return 1


def cmd_record(args: argparse.Namespace) -> int:
    """Record an MCP server session."""
    server_cmd = args.server_cmd
    # Strip leading '--' separator added by argparse REMAINDER
    if server_cmd and server_cmd[0] == "--":
        server_cmd = server_cmd[1:]
    if not server_cmd:
        sys.stderr.write("agent-strace: record needs a server command, as in: record -- <command>\n")
        return 2

    # Read the budget before the store is opened: a budget config that
    # cannot be used is refused, and nothing is written, not even the trace
    # directory's .gitignore.
    try:
        budget_config = load_project_budget_config()
    except ProjectBudgetConfigError as exc:
        sys.stderr.write(f"agent-strace: {exc}\n")
        return 1
    store = TraceStore(args.trace_dir, redact=_redact_setting(args))
    if budget_config.enabled and not enforce_new_session_budget(
        store, budget_config, sys.stderr
    ):
        return 1

    parent_session_id = _resolve_parent_session_id(store, args)
    if parent_session_id is None:
        return 1
    meta = SessionMeta(
        agent_name=args.name or "",
        command=" ".join(server_cmd),
        parent_session_id=parent_session_id,
        parent_event_id=_parent_event_id(),
        depth=_parent_depth(store, parent_session_id),
        tickets=start_tickets(),
    )

    def start() -> None:
        store.create_session(meta)
        if not args.quiet:
            sys.stderr.write(
                f"agent-strace: recording session {meta.session_id}\n"
                f"agent-strace: command: {' '.join(server_cmd)}\n"
            )

    def summary(meta: SessionMeta) -> str:
        return (
            f"\nagent-strace: session {meta.session_id} complete\n"
            f"agent-strace: {meta.tool_calls} tool calls, "
            f"{meta.llm_requests} llm requests, "
            f"{meta.errors} errors\n"
            f"agent-strace: replay with: agent-strace replay {meta.session_id}\n"
        )

    # The proxy writes these to the agent's stderr, never after session_end.
    proxy = MCPProxy(
        server_command=server_cmd,
        store=store,
        session_meta=meta,
        redact=args.redact,
        summary=None if args.quiet else summary,
    )
    if args.verbose:
        proxy.on_event = lambda event: proxy.notice(
            f"\r{for_stream(format_event(event), sys.stderr)}\n"
        )

    # The session is created once the stop signal handlers are in, so a stop
    # signal never leaves it without an end.
    return proxy.run(prepare=start)


def cmd_record_http(args: argparse.Namespace) -> int:
    """Record a remote MCP server session over HTTP/SSE."""
    # Read the budget before the store is opened: a budget config that
    # cannot be used is refused, and nothing is written, not even the trace
    # directory's .gitignore.
    try:
        budget_config = load_project_budget_config()
    except ProjectBudgetConfigError as exc:
        sys.stderr.write(f"agent-strace: {exc}\n")
        return 1
    store = TraceStore(args.trace_dir, redact=_redact_setting(args))
    if budget_config.enabled and not enforce_new_session_budget(
        store, budget_config, sys.stderr
    ):
        return 1

    parent_session_id = _resolve_parent_session_id(store, args)
    if parent_session_id is None:
        return 1
    meta = SessionMeta(
        agent_name=args.name or "",
        command=f"http-proxy -> {args.url}",
        parent_session_id=parent_session_id,
        parent_event_id=_parent_event_id(),
        depth=_parent_depth(store, parent_session_id),
        tickets=start_tickets(),
    )

    on_event = _print_live_event if args.verbose else None

    try:
        proxy = HTTPProxyServer(
            remote_url=args.url,
            local_port=args.port,
            store=store,
            session_meta=meta,
            on_event=on_event,
            redact=args.redact,
            ca_file=args.ca_file or "",
            allowed_hosts=args.allow_host or (),
            max_body_bytes=args.max_body_bytes,
        )
    except ValueError as exc:
        sys.stderr.write(f"record-http: {exc}\n")
        return 2

    store.create_session(meta)

    if not args.quiet:
        sys.stderr.write(
            f"agent-strace: recording HTTP session {meta.session_id}\n"
            f"agent-strace: proxying http://127.0.0.1:{args.port} -> {args.url}\n"
        )

    proxy.run()

    if not args.quiet:
        sys.stderr.write(
            f"\nagent-strace: session {meta.session_id} complete\n"
            f"agent-strace: {meta.tool_calls} tool calls, "
            f"{meta.llm_requests} llm requests, "
            f"{meta.errors} errors\n"
            f"agent-strace: replay with: agent-strace replay {meta.session_id}\n"
        )

    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    """Replay a recorded session."""
    # Delegate to tree replay when subagent flags are set
    if getattr(args, "expand_subagents", False) or getattr(args, "tree", False):
        return cmd_replay_tree(args)

    store = TraceStore(args.trace_dir)

    session_id = args.session_id
    if not session_id:
        session_id = store.get_latest_session_id()
        if not session_id:
            sys.stderr.write("No sessions found.\n")
            return 1

    # support prefix matching
    if not store.session_exists(session_id):
        found = store.find_session(session_id)
        if found:
            session_id = found
        else:
            sys.stderr.write(f"Session not found: {session_id}\n")
            return 1

    event_filter = None
    if args.filter:
        try:
            event_filter = {EventType(f) for f in args.filter.split(",")}
        except ValueError as e:
            sys.stderr.write(f"Invalid filter: {e}\n")
            return 1

    fmt = getattr(args, "format", "terminal") or "terminal"

    # --diff: side-by-side HTML diff viewer
    diff_session_id = getattr(args, "diff", "") or ""
    if diff_session_id:
        from .replay import replay_to_html_diff
        diff_full = store.find_session(diff_session_id)
        if diff_full is None:
            sys.stderr.write(f"Session not found: {diff_session_id}\n")
            return 1
        output_path = getattr(args, "output", "") or \
            f"diff-{session_id[:8]}-vs-{diff_full[:8]}.html"
        replay_to_html_diff(store, session_id, diff_full, output_path=output_path)
        sys.stdout.write(f"Diff HTML written to {output_path}\n")
        return 0

    if fmt == "html":
        from .replay import replay_to_html
        output_path = getattr(args, "output", "") or f"session-{session_id[:12]}.html"
        replay_to_html(store, session_id, output_path=output_path)
        sys.stdout.write(f"HTML replay written to {output_path}\n")
        maybe_print_review_hint(store, session_id, args.trace_dir)
        return 0

    # --live plays at the recorded pace unless --speed gives another; an
    # explicit --speed 0 prints every event at once.
    speed = 1.0 if args.speed is None else args.speed
    replay_session(
        store=store,
        session_id=session_id,
        event_filter=event_filter,
        speed=speed,
        live=args.live,
        limit=getattr(args, "limit", None),
    )
    maybe_print_review_hint(store, session_id, args.trace_dir)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    """List all recorded sessions."""
    store = TraceStore(args.trace_dir)
    tenant_id = getattr(args, "tenant", None)
    if tenant_id is not None:
        from .store import validate_tenant_id
        try:
            tenant_id = validate_tenant_id(tenant_id)
        except ValueError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
    list_sessions(store, tenant_id=tenant_id, ticket=getattr(args, "ticket", None))
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    """Inspect a session: show full event data as JSON."""
    event_id = getattr(args, "event", None)
    store = TraceStore(args.trace_dir, read_only=event_id is not None)

    session_id = args.session_id
    if not store.session_exists(session_id):
        found = store.find_session(session_id)
        if found:
            session_id = found
        else:
            sys.stderr.write(f"Session not found: {session_id}\n")
            return 1

    if event_id is not None:
        events = store.load_events(session_id, validate_tenant_ids=True, strict_event_tenants=True)
        matches = [e for e in events if event_id and event_id_of(e) == event_id]
        if len(matches) != 1:
            sys.stderr.write("Expected exactly one matching event in the session.\n")
            return 1
        print(matches[0].to_json())
        return 0

    meta = store.load_meta(session_id)
    events = store.load_events(session_id)

    output = {
        "session": json.loads(meta.to_json()),
        "events": [json.loads(e.to_json()) for e in events],
    }

    sys.stdout.write(json.dumps(output, indent=2) + "\n")
    return 0


# Export formats whose --endpoint POSTs the spans to an OTLP/HTTP collector.
_ENDPOINT_FORMATS = ("otlp", "otlp-genai", "temporal")


def _export_endpoint_not_used(args: argparse.Namespace) -> str | None:
    """Return why export would ignore --endpoint with these flags, or None.

    The checks follow cmd_export's routing, and each line names the flag to
    use instead.
    """
    backend = getattr(args, "backend", None)
    if backend == "otlp":
        return "--endpoint is not used with --backend otlp; use --otlp-endpoint"
    if backend:
        return "--endpoint is not used with --backend langfuse; use --langfuse-host"
    for flag in ("scores", "metrics"):
        # Without --backend these send to Langfuse.
        if getattr(args, flag, False):
            return (
                f"--endpoint is not used with --{flag}; "
                "use --langfuse-host, or --otlp-endpoint with --backend otlp"
            )
    fmt = getattr(args, "format", "json")
    if getattr(args, "anonymize", False):
        # --output works only with the formats that --anonymize writes.
        output = "--output" if fmt in _ANONYMIZE_FORMATS else "--output with --format json, ocsf or atif"
        return f"--endpoint is not used with --anonymize, which only writes a file; use {output}"
    if fmt not in _ENDPOINT_FORMATS:
        return (
            f"--endpoint is not used with --format {fmt}; "
            "use --format otlp, otlp-genai or temporal"
        )
    return None


# The export formats that --anonymize writes: json as one anonymized JSON
# document, and ocsf and atif in their own format.
_ANONYMIZE_FORMATS = ("json", "ocsf", "atif")


def _anonymize_format_problem(fmt: str) -> str | None:
    """Return why --anonymize cannot be used with --format *fmt*, or None.

    Any other format would get no anonymized output in its own format, so
    export refuses the flag there instead of writing something else.
    """
    if fmt in _ANONYMIZE_FORMATS:
        return None
    return f"--anonymize is not used with --format {fmt}; use --format json, ocsf or atif"


def _export_anonymize_not_used(args: argparse.Namespace) -> str | None:
    """Return why export would ignore --anonymize, or None.

    --scores, --metrics and --backend send the session as recorded, so the
    flag is refused there instead of dropped. --anonymize-config without
    --anonymize is refused too, since the export would then not be anonymized.
    """
    tags = getattr(args, "relative_tags", None)
    if tags is not None:
        if not getattr(args, "anonymize", False) or getattr(args, "format", "json") != "json":
            return "--relative-tags requires --anonymize with --format json"
        if len(tags) != 1:
            return "give --relative-tags only once"
        if getattr(args, "anonymize_config", None) is not None:
            return "--relative-tags cannot be combined with --anonymize-config"
    if not getattr(args, "anonymize", False):
        if getattr(args, "anonymize_config", None) is not None:
            return "--anonymize-config requires --anonymize"
        return None
    for flag in ("scores", "metrics", "backend"):
        if getattr(args, flag, None):
            return (
                f"--anonymize is not used with --{flag}, which sends the session as recorded; "
                "use --format json, ocsf or atif to write it anonymized"
            )
    return None


def _export_dry_run_problem(args: argparse.Namespace) -> str | None:
    """Return why export cannot use --dry-run, or None.

    --dry-run previews --anonymize: it prints what would be replaced and
    writes nothing. Without --anonymize every path would write or send the
    export, so the flag is refused instead. --format changes and changes-csv
    refuse it in _export_changes_problem.
    """
    if not getattr(args, "dry_run", False) or getattr(args, "anonymize", False):
        return None
    for flag in ("scores", "metrics", "backend"):
        if getattr(args, flag, None):
            return f"--dry-run is not used with --{flag}, which does not take --anonymize; drop it"
    fmt = getattr(args, "format", "json")
    if fmt in _ANONYMIZE_FORMATS:
        return f"--dry-run is not used with --format {fmt} without --anonymize; add --anonymize or drop --dry-run"
    return f"--dry-run is not used with --format {fmt}, which does not take --anonymize; drop it"


def _export_include_subagents_not_used(args: argparse.Namespace) -> str | None:
    """Return why export would ignore --include-subagents, or None."""
    if not getattr(args, "include_subagents", False):
        return None
    for flag in ("scores", "metrics", "backend", "anonymize"):
        if getattr(args, flag, None):
            return (
                f"--include-subagents is not used with --{flag}; "
                "it exports one OTLP trace with --format otlp or otlp-genai"
            )
    fmt = getattr(args, "format", "json")
    if fmt not in ("otlp", "otlp-genai"):
        return (
            f"--include-subagents is not used with --format {fmt}; "
            "use --format otlp or otlp-genai"
        )
    return None


def _export_endpoint_checks(args: argparse.Namespace) -> tuple[dict[str, str], str | None]:
    """Check export's --endpoint and --header values.

    Returns the headers to send and the refusal line, which is None when
    export may go on. --header is checked only when --endpoint is given. A
    line never repeats any part of a value, because the URL and the headers
    can carry tokens.
    """
    endpoint = getattr(args, "endpoint", None)
    if endpoint is None:
        return {}, None
    problem = _export_endpoint_not_used(args)
    if problem:
        return {}, problem
    if not endpoint.strip():
        return {}, "invalid --endpoint value: it is empty"
    problem = url_problem(endpoint)
    if problem:
        return {}, f"invalid --endpoint value: {problem}"
    headers: dict[str, str] = {}
    positions: dict[str, int] = {}
    for position, header in enumerate(getattr(args, "header", None) or [], start=1):
        try:
            name, value = parse_header(header)
        except ValueError as exc:
            return {}, f"invalid --header {position}: {exc}"
        first = positions.setdefault(name.lower(), position)
        if first != position:
            return {}, (
                f"invalid --header {position}: it has the same name as "
                f"--header {first} (names ignore case)"
            )
        headers[name] = value
    return headers, None


def _export_protocol(args: argparse.Namespace) -> tuple[str, str | None]:
    """Return the OTLP/HTTP protocol for --endpoint and the refusal line.

    --protocol wins, then OTEL_EXPORTER_OTLP_TRACES_PROTOCOL, then
    OTEL_EXPORTER_OTLP_PROTOCOL, then http/json. The variables are read only
    with --endpoint: OTLP files are always JSON.
    """
    flag = getattr(args, "protocol", None)
    if getattr(args, "endpoint", None) is None:
        if flag is not None:
            return PROTOCOL_JSON, (
                "--protocol is used only with --endpoint; OTLP files are always JSON"
            )
        return PROTOCOL_JSON, None
    try:
        return resolve_protocol(flag, os.environ), None
    except ValueError as exc:
        return PROTOCOL_JSON, str(exc)


def _export_agent_id(args: argparse.Namespace) -> tuple[str, str | None]:
    """Return the gen_ai.agent.id export sends and the refusal line.

    --agent-id wins, then AGENT_STRACE_AGENT_ID. The variable is read only
    when export sends OTLP spans; elsewhere it is ignored and the flag is
    refused.
    """
    from .otlp import resolve_agent_id

    flag = getattr(args, "agent_id", None)
    for name in ("scores", "metrics", "backend", "anonymize"):
        if getattr(args, name, None):
            if flag is None:
                return "", None
            return "", (
                f"--agent-id is not used with --{name}; "
                "use --format otlp, otlp-genai or temporal"
            )
    fmt = getattr(args, "format", "json")
    if fmt not in _ENDPOINT_FORMATS:
        if flag is None:
            return "", None
        return "", (
            f"--agent-id is not used with --format {fmt}; "
            "use --format otlp, otlp-genai or temporal"
        )
    try:
        return resolve_agent_id(flag, os.environ), None
    except ValueError as exc:
        return "", str(exc)


# The default _parse_time_bound returns when it cannot read a value.
_UNREAD_TIME_BOUND = object()

_TIME_BOUND_FORM = (
    "use a duration such as 7d or 12h, a date such as 2026-03-31, "
    "a time such as 2026-03-31T12:00:00Z, or Unix seconds"
)


def _readable_time_bound(value: str) -> float | None:
    """Return the time --format eu-ai-act --all reads from *value*, or None.

    None means select_sessions cannot read the value, so it would drop the
    bound or fail, or that the time is not finite.
    """
    try:
        bound = _parse_time_bound(value, _UNREAD_TIME_BOUND)
    except (ValueError, OverflowError, OSError):
        return None
    if bound is _UNREAD_TIME_BOUND or not math.isfinite(bound):
        return None
    return bound


# One list of changes, as JSON lines or as CSV.
_CHANGES_FORMATS = ("changes", "changes-csv")


def _export_window_problem(args: argparse.Namespace) -> str | None:
    """Return why export would ignore or cannot read --all, --since or --until.

    The checks follow cmd_export's routing. --scores, --metrics and --backend
    read only --since, as a number of days, and only without a session ID.
    --format eu-ai-act reads --since and --until only with --all, and then no
    session ID. Every other path exports one session and reads none of the
    three. An empty --since or --until counts as given. A line never repeats
    a value.
    """
    every = bool(getattr(args, "all", False))
    since = getattr(args, "since", None)
    until = getattr(args, "until", None)
    if not every and since is None and until is None:
        return None
    if getattr(args, "format", "") in _CHANGES_FORMATS:
        return None  # _export_changes_problem checks them
    session_id = getattr(args, "session_id", None)

    for flag in ("scores", "metrics", "backend"):
        if getattr(args, flag, None):
            path = f"--{flag}"
            days = "use --since Nd for the last N days"
            if every:
                return f"--all is not used with {path}; {days}"
            if since is not None and session_id:
                return (
                    f"--since is not used with {path} and a session ID; "
                    "drop the session ID for the last N days"
                )
            if until is not None:
                return f"--until is not used with {path}; {days}"
            if parse_since_days(since) is None:
                return f"invalid --since value: with {path}, {SINCE_DAYS_FORM}"
            return None

    fmt = getattr(args, "format", "json")
    if getattr(args, "anonymize", False) or fmt != "eu-ai-act":
        flag = "--all" if every else "--since" if since is not None else "--until"
        if getattr(args, "anonymize", False):
            path, instead = "--anonymize", "use --format eu-ai-act --all without --anonymize"
        else:
            path, instead = f"--format {fmt}", "use --format eu-ai-act --all"
        exports = (
            "one session and its subagents"
            if getattr(args, "include_subagents", False) else "one session"
        )
        return f"{flag} is not used with {path}, which exports {exports}; {instead}"

    if every and session_id:
        return (
            "a session ID is not used with --format eu-ai-act --all; drop it to export "
            "the sessions in the window, or drop --all to export that session"
        )
    bounds = (("--since", since), ("--until", until))
    for flag, value in bounds:
        if value is not None and not every:
            add = "add --all and drop the session ID" if session_id else "add --all"
            return (
                f"{flag} is not used with --format eu-ai-act without --all; "
                f"{add} to export the sessions in the window"
            )
    for flag, value in bounds:
        if value is not None and _readable_time_bound(value) is None:
            return f"invalid {flag} value: with --format eu-ai-act --all, {_TIME_BOUND_FORM}"
    return None


def _write_events(out: TextIO, fmt: str, events: list[TraceEvent]) -> None:
    """Write *events* to *out* as json, csv or ndjson."""
    if fmt == "json":
        output = [json.loads(e.to_json()) for e in events]
        out.write(json.dumps(output, indent=2) + "\n")
    elif fmt == "csv":
        writer = csv.writer(out)
        writer.writerow(["timestamp", "event_type", "event_id", "parent_id", "duration_ms", "data"])
        for e in events:
            # json.dumps escapes a lone surrogate in the data. The other
            # cells hold stored strings as they are, so escape it there.
            writer.writerow([escape_surrogates(cell) for cell in (
                e.timestamp,
                e.event_type.value,
                e.event_id,
                e.parent_id,
                e.duration_ms or "",
                json.dumps(e.data),
            )])
    else:
        for e in events:
            out.write(e.to_json() + "\n")


def _export_otlp_tree(
    args: argparse.Namespace,
    store: TraceStore,
    session_id: str,
    headers: dict[str, str],
    protocol: str = PROTOCOL_JSON,
    agent_id: str = "",
) -> int:
    """Export a session and its subagent sessions as one OTLP trace."""
    from .otlp import (
        OTLP_GENAI_TIMESTAMP_EVENT_TYPES,
        OTLP_TIMESTAMP_EVENT_TYPES,
        export_otlp_payload,
        node_tree_to_otlp,
        otlp_data_indexes,
        otlp_genai_data_indexes,
        set_agent_id,
    )
    from .eval.results import load_stored_evaluations
    from .subagent import SessionNode, build_tree

    use_genai = args.format == "otlp-genai"
    try:
        tree = build_tree(store, session_id)
    except KeyError as exc:
        sys.stderr.write(f"Error: {exc.args[0] if exc.args else exc}\n")
        return 1
    except (NonObjectEventDataError, UnusableTimestampError):
        raise
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    # Each session once, in export order; only a parent link cycle repeats one.
    nodes: list[SessionNode] = []
    seen: set[str] = set()

    def _walk(node: SessionNode) -> None:
        if node.meta.session_id in seen:
            return
        seen.add(node.meta.session_id)
        nodes.append(node)
        for child in node.children:
            _walk(child)

    _walk(tree)
    event_types = OTLP_GENAI_TIMESTAMP_EVENT_TYPES if use_genai else OTLP_TIMESTAMP_EVENT_TYPES
    for node in nodes:
        node_id = node.meta.session_id
        if use_genai:
            indexes = otlp_genai_data_indexes(node.events)
        else:
            indexes = otlp_data_indexes(node.events)
        require_object_event_data(node.events, indexes=indexes, session_id=node_id)
        require_usable_timestamps(node.events, event_types=event_types, session_id=node_id)
        require_usable_session_times(node.meta, session_id=node_id)
    # A tree these checks refuse keeps its message, so the OTLP time limit
    # comes after them for every session.
    for node in nodes:
        node_id = node.meta.session_id
        require_otlp_session_times(node.meta, session_id=node_id)
        require_otlp_timestamps(node.events, event_types=event_types, session_id=node_id)
    # The tenant check comes last for the same reason.
    for node in nodes:
        require_usable_tenant(node.meta, session_id=node.meta.session_id)

    evaluations = None
    if use_genai:
        evaluations = {
            node.meta.session_id: load_stored_evaluations(store, node.meta.session_id)
            for node in nodes
        }
    try:
        payload = node_tree_to_otlp(
            tree, args.service_name, genai=use_genai, evaluations=evaluations,
            skills_and_compaction=use_genai,
        )
    except (NonObjectEventDataError, UnusableTimestampError):
        raise
    except ValueError as exc:
        sys.stderr.write(f"OTLP export failed: {exc}\n")
        return 1
    # Every subagent's spans carry the same ID as the root session's.
    set_agent_id(payload, agent_id)
    event_count = sum(len(node.events) for node in nodes)

    if not args.endpoint:
        output_path = getattr(args, "output", "") or f"trace-{session_id[:12]}-{args.format}.json"
        try:
            with open(output_path, "w") as f:
                f.write(json.dumps(payload, indent=2) + "\n")
        except OSError as exc:
            sys.stderr.write(f"Error: cannot write {output_path}: {exc.strerror or exc}\n")
            return 1
        sys.stderr.write(
            f"OTLP payload for {len(nodes)} session{'s' if len(nodes) != 1 else ''}"
            f" written to {output_path}\n"
        )
        sys.stderr.write(
            f"Send to a collector: agent-strace export --format {args.format}"
            " --include-subagents --endpoint <url>\n"
        )
        return 0

    ok = export_otlp_payload(
        payload, args.endpoint, headers=headers, event_count=event_count, protocol=protocol,
    )
    return 0 if ok else 1


def _export_aw_session(
    args: argparse.Namespace, store: TraceStore, session_id: str, events: list[TraceEvent],
) -> int:
    """Write the session as a gh-aw aw_session.jsonl file, to --output or stdout."""
    from .aw_session_export import session_to_aw_session, summary_lines

    # Tool pairing reads each event's data, so a session with a non-object one
    # is refused in one line, as the OTLP exports refuse it.
    require_object_event_data(events, session_id=session_id)
    raw, summary = session_to_aw_session(events, store.load_meta(session_id))
    output_path = getattr(args, "output", "") or ""
    if output_path:
        try:
            # Bytes, so no newline translation changes what the checkpoint covers.
            with open(output_path, "wb") as f:
                f.write(raw)
        except OSError as exc:
            sys.stderr.write(f"Error: cannot write {output_path}: {exc.strerror or exc}\n")
            return 1
        sys.stderr.write(f"aw_session export written to {output_path}\n")
    else:
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is not None:
            sys.stdout.flush()
            buffer.write(raw)
            buffer.flush()
        else:
            sys.stdout.write(raw.decode("utf-8"))
    sys.stderr.write(summary_lines(summary))
    return 0


def _export_autofa(
    args: argparse.Namespace, store: TraceStore, session_id: str, events: list[TraceEvent],
) -> int:
    """Write the session as one AutoFA trajectory JSONL row, to --output or stdout."""
    from .autofa_export import (
        checks_path_for,
        integrity_facts,
        read_checks,
        review_checks,
        session_to_autofa,
        summary_lines,
        write_checks,
    )

    # Tool pairing reads each event's data, so a session with a non-object one
    # is refused in one line, as aw-session refuses it.
    require_object_event_data(events, session_id=session_id)
    meta = store.load_meta(session_id)
    label = getattr(args, "label", None)
    label_from = getattr(args, "label_from", None)
    checks: dict | None = None
    label_reason = ""
    if label_from == "review":
        from .reviewability import review_session_findings

        findings = review_session_findings(store, session_id)
        label, checks = review_checks(findings, integrity_facts(events, meta))
        label_reason = checks.get("reason", "")
    raw, summary = session_to_autofa(
        events, meta, session_id=session_id, label=label,
    )
    summary.label_from = label_from
    summary.label_reason = label_reason
    output_path = getattr(args, "output", "") or ""
    checks_path = ""
    if checks is not None:
        # The side file is read, checked and written before the row: a side
        # file that is invalid or cannot be written must leave nothing in
        # --output or on stdout, or a rerun after fixing it appends the row
        # twice to a dataset built with >>. A row write that fails after it
        # leaves an entry the next run overwrites.
        checks_path = checks_path_for(output_path)
        try:
            existing = read_checks(checks_path)
            write_checks(checks_path, session_id, checks, existing=existing)
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"Error: checks file {checks_path}: {exc}\n")
            return 1
        summary.checks_file = checks_path
    if output_path:
        try:
            with open(output_path, "wb") as f:
                f.write(raw)
        except OSError as exc:
            sys.stderr.write(f"Error: cannot write {output_path}: {exc.strerror or exc}\n")
            return 1
        sys.stderr.write(f"AutoFA row written to {output_path} (experimental)\n")
    else:
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is not None:
            sys.stdout.flush()
            buffer.write(raw)
            buffer.flush()
        else:
            sys.stdout.write(raw.decode("utf-8"))
        sys.stderr.write("AutoFA row written to stdout (experimental)\n")
    sys.stderr.write(summary_lines(summary))
    return 0


def _export_task_flags_not_used(args: argparse.Namespace) -> str | None:
    """Return why export would ignore or cannot use the flags of --format task, or None."""
    given = [
        flag for flag, name in (("--commits", "commits"), ("--split", "split"), ("--include-prompt", "include_prompt"))
        if getattr(args, name, None)
    ]
    if getattr(args, "format", "") != "task":
        return f"{given[0]} is used only with --format task" if given else None
    if "--commits" not in given:
        return (
            "--format task needs --commits RANGE, such as origin/main..HEAD: the reference patch is "
            "git's diff of that range, since recorded edits miss what a shell command changed"
        )
    if "--split" in given and not getattr(args, "output", ""):
        return "--split needs --output FILE: the grading file is written next to it"
    return None


def _export_task(
    args: argparse.Namespace, store: TraceStore, session_id: str, events: list[TraceEvent],
) -> int:
    """Write the session as one task row, to --output or stdout, or as two files with --split."""
    from .task_export import TaskExportError, grading_path_for, session_to_task, split_row, task_line

    require_object_event_data(events, session_id=session_id)
    try:
        row, summary = session_to_task(
            store, session_id, events, store.load_meta(session_id), args.commits,
            include_prompt=args.include_prompt,
        )
    except TaskExportError as exc:
        sys.stderr.write(f"Error: {session_id} cannot be exported as a task: {exc}\n")
        return 1
    output_path = args.output
    if not output_path:
        sys.stdout.write(task_line(row))
        sys.stderr.write("Task written to stdout. It holds the reference patch\n" + summary)
        return 0
    outputs = {output_path: row}
    if args.split:
        # The grader's file first, so a task file is never there without it.
        task, grading = split_row(row)
        outputs = {grading_path_for(output_path): grading, output_path: task}
    for path, part in outputs.items():
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(task_line(part))
        except OSError as exc:
            sys.stderr.write(f"Error: cannot write {path}: {exc.strerror or exc}\n")
            return 1
    if args.split:
        sys.stderr.write(
            f"Task written to {output_path}, and its reference patch and tests to {grading_path_for(output_path)}\n"
        )
    else:
        sys.stderr.write(f"Task written to {output_path}. It holds the reference patch\n")
    sys.stderr.write(summary)
    return 0


def _anonymized_session(
    args: argparse.Namespace, store: TraceStore, session_id: str,
) -> tuple[list[TraceEvent], SessionMeta] | None:
    """Return the session's events and metadata with the anonymization rules applied.

    Returns None after one ``Error:`` line on stderr when the
    --anonymize-config file cannot be read.
    """
    from .anonymize import RulesFileError, _load_custom_rules, anonymize_meta, anonymize_session

    try:
        rules = _load_custom_rules(getattr(args, "anonymize_config", None))
    except RulesFileError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return None
    events, result = anonymize_session(store, session_id, custom_rules=rules)
    meta = anonymize_meta(store, session_id, result, custom_rules=rules)
    return events, SessionMeta.from_json(json.dumps(meta))


def _export_changes_problem(args: argparse.Namespace) -> str | None:
    """Return why export would ignore or cannot use the flags of --format changes and changes-csv, or None."""
    given = [
        flag for flag, name in (
            ("--change-records", "change_records"), ("--sample", "sample"), ("--seed", "seed"),
        )
        if getattr(args, name, None) is not None
    ]
    fmt = f"--format {getattr(args, 'format', '')}"
    if getattr(args, "format", "") not in _CHANGES_FORMATS:
        return f"{given[0]} is used only with --format changes or changes-csv" if given else None
    for flag in ("scores", "metrics", "backend"):
        if getattr(args, flag, None):
            return f"--{flag} is not used with {fmt}, which sends nothing to a backend"
    if getattr(args, "anonymize", False):
        return _anonymize_format_problem(args.format)
    if getattr(args, "dry_run", False):
        return f"--dry-run is not used with {fmt}, which does not take --anonymize; drop it"
    if getattr(args, "session_id", None):
        return f"a session ID is not used with {fmt}, which lists the changes of a period"
    if getattr(args, "all", False):
        return f"--all is not used with {fmt}, which lists every change from --since to --until"
    if getattr(args, "since", None) is None:
        return f"{fmt} needs --since, such as --since 2026-10-01 --until 2026-12-31"
    from .changes_export import PERIOD_FORM, period_bound

    for flag, value in (("--since", args.since), ("--until", getattr(args, "until", None))):
        if value is not None and period_bound(value) is None:
            return f"invalid {flag} value: with {fmt}, {PERIOD_FORM}"
    if "--sample" in given and args.sample < 1:
        return "invalid --sample value: use a number of pull requests from 1"
    if "--seed" in given:
        if "--sample" not in given:
            return "--seed needs --sample N"
        if not 0 < len(args.seed) <= 100 or not args.seed.isprintable():
            return "invalid --seed value: use 1 to 100 printable characters"
    return None


def _export_changes(args: argparse.Namespace) -> int:
    """Write the changes merged in a period, to --output or stdout."""
    from .changes_export import ChangesExportError, export_changes, period_bound

    until = period_bound(args.until, end_of_day=True) if args.until is not None else None
    try:
        export, text = export_changes(
            TraceStore(args.trace_dir), period_bound(args.since) or 0.0, until,
            change_records=args.change_records or "", sample=args.sample or 0, seed=args.seed or "",
            as_csv=args.format == "changes-csv",
        )
    except ChangesExportError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    output_path = args.output
    data = text.encode("utf-8")
    if output_path:
        try:
            with open(output_path, "wb") as f:
                f.write(data)
        except OSError as exc:
            sys.stderr.write(f"Error: cannot write {output_path}: {exc.strerror or exc}\n")
            return 1
    else:
        # As bytes, so the SHA-256 in the header also holds where text gets other line ends.
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is not None:
            sys.stdout.flush()
            buffer.write(data)
            buffer.flush()
        else:
            sys.stdout.write(text)
    sys.stderr.write(export.summary(output_path or "stdout"))
    return 0


def _export_ocsf(
    args: argparse.Namespace, store: TraceStore, session_id: str, events: list[TraceEvent],
    *, anonymize: bool,
) -> int:
    """Write the session as OCSF JSON lines, to --output or stdout."""
    from .ocsf_export import ocsf_lines, session_to_ocsf

    require_object_event_data(events, session_id=session_id)
    require_usable_timestamps(events)
    meta = store.load_meta(session_id)
    if anonymize:
        anonymized = _anonymized_session(args, store, session_id)
        if anonymized is None:
            return 1
        events, meta = anonymized
    records, summary = session_to_ocsf(
        events, meta, session_id=session_id, user_name="<user>" if anonymize else "",
    )
    text = ocsf_lines(records)
    output_path = getattr(args, "output", "") or ""
    if output_path:
        try:
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError as exc:
            sys.stderr.write(f"Error: cannot write {output_path}: {exc.strerror or exc}\n")
            return 1
        sys.stderr.write(f"OCSF export written to {output_path}\n")
    else:
        sys.stdout.write(text)
    sys.stderr.write(summary.line() + "\n")
    return 0


def _export_atif(
    args: argparse.Namespace, store: TraceStore, session_id: str, events: list[TraceEvent],
    *, anonymize: bool,
) -> int:
    """Write the session as an ATIF v2.0 trajectories document, to --output or stdout."""
    from .atif_export import SCHEMA_VERSION, RecordTooLarge, session_to_atif, summary_lines

    # Step folding reads each event's data, and tool pairing and step times
    # read each event's timestamp, so a session with non-object data or an
    # unusable timestamp is refused in one line, as ocsf refuses it.
    require_object_event_data(events, session_id=session_id)
    require_usable_timestamps(events)
    meta = store.load_meta(session_id)
    if anonymize:
        anonymized = _anonymized_session(args, store, session_id)
        if anonymized is None:
            return 1
        events, meta = anonymized
    try:
        raw, summary = session_to_atif(events, meta, session_id=session_id, anonymized=anonymize)
    except RecordTooLarge as exc:
        # The document is built before anything is written, so nothing is.
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    output_path = getattr(args, "output", "") or ""
    if output_path:
        try:
            with open(output_path, "wb") as f:
                f.write(raw)
        except OSError as exc:
            sys.stderr.write(f"Error: cannot write {output_path}: {exc.strerror or exc}\n")
            return 1
        sys.stderr.write(f"ATIF ({SCHEMA_VERSION}) trajectories written to {output_path}\n")
    else:
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is not None:
            sys.stdout.flush()
            buffer.write(raw)
            buffer.flush()
        else:
            sys.stdout.write(raw.decode("utf-8"))
        sys.stderr.write(f"ATIF ({SCHEMA_VERSION}) trajectories written to stdout\n")
    sys.stderr.write(summary_lines(summary))
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """Export a session to JSON, CSV, OTLP, OCSF, ATIF, a gh-aw aw_session file, an AutoFA row, a task or the changes of a period."""
    # Check --endpoint, --header, --protocol, --agent-id and the window
    # flags before routing and before anything is read or written, so a bad
    # value costs one line and exit status 1.
    headers, problem = _export_endpoint_checks(args)
    if problem:
        sys.stderr.write(f"{problem}\n")
        return 1
    problem = _export_include_subagents_not_used(args)
    if problem:
        sys.stderr.write(f"{problem}\n")
        return 1
    problem = _export_anonymize_not_used(args)
    if problem:
        sys.stderr.write(f"{problem}\n")
        return 1
    protocol, problem = _export_protocol(args)
    if problem:
        sys.stderr.write(f"{problem}\n")
        return 1
    agent_id, problem = _export_agent_id(args)
    if problem:
        sys.stderr.write(f"{problem}\n")
        return 1
    problem = _export_window_problem(args)
    if problem:
        sys.stderr.write(f"{problem}\n")
        return 1
    if getattr(args, "label", None) is not None and getattr(args, "format", "") != "autofa":
        sys.stderr.write("--label is used only with --format autofa\n")
        return 1
    if getattr(args, "label_from", None) is not None and getattr(args, "format", "") != "autofa":
        sys.stderr.write("--label-from is used only with --format autofa\n")
        return 1
    if getattr(args, "label", None) is not None and getattr(args, "label_from", None) is not None:
        sys.stderr.write("--label and --label-from cannot be used together\n")
        return 1
    problem = _export_task_flags_not_used(args) or _export_changes_problem(args)
    if problem:
        sys.stderr.write(f"{problem}\n")
        return 1
    # After every other flag check, so each earlier refusal keeps its line.
    problem = _export_dry_run_problem(args)
    if problem:
        sys.stderr.write(f"{problem}\n")
        return 1

    # Route to Langfuse/OTLP export when --scores, --metrics, or --backend is set
    if getattr(args, "scores", False) or getattr(args, "metrics", False) or getattr(args, "backend", None):
        return cmd_export_scores(args)

    # Route to anonymized export when --anonymize is set
    anonymize = getattr(args, "anonymize", False)
    if anonymize:
        # Refused before anything is read or written, with --dry-run and
        # --output too: every other format would get the JSON document.
        problem = _anonymize_format_problem(getattr(args, "format", "json"))
        if problem:
            sys.stderr.write(f"{problem}\n")
            return 1
    # These formats anonymize the events and write their own format.
    anonymize_here = (
        anonymize and getattr(args, "format", "") in ("ocsf", "atif")
        and not getattr(args, "dry_run", False)
    )
    if anonymize and not anonymize_here:
        return cmd_anonymize_export(args)

    if getattr(args, "format", "") == "eu-ai-act":
        return cmd_export_eu_ai_act(args)
    if getattr(args, "format", "") in _CHANGES_FORMATS:
        return _export_changes(args)
    store = TraceStore(args.trace_dir)

    session_id = args.session_id
    if not session_id:
        session_id = store.get_latest_session_id()
        if not session_id:
            sys.stderr.write("No sessions found.\n")
            return 1
    elif not store.session_exists(session_id):
        found = store.find_session(session_id)
        if found:
            session_id = found
        else:
            sys.stderr.write(f"Session not found: {session_id}\n")
            return 1

    if getattr(args, "include_subagents", False):
        return _export_otlp_tree(args, store, session_id, headers, protocol, agent_id)

    events = store.load_events(session_id)

    if args.format == "aw-session":
        return _export_aw_session(args, store, session_id, events)
    if args.format == "autofa":
        return _export_autofa(args, store, session_id, events)
    if args.format == "task":
        return _export_task(args, store, session_id, events)
    if args.format == "ocsf":
        return _export_ocsf(args, store, session_id, events, anonymize=anonymize_here)
    if args.format == "atif":
        return _export_atif(args, store, session_id, events, anonymize=anonymize_here)

    if args.format in ("json", "csv", "ndjson"):
        output_path = getattr(args, "output", "") or ""
        if not output_path:
            _write_events(sys.stdout, args.format, events)
            return 0
        # newline="" keeps the csv module's own line endings.
        newline = "" if args.format == "csv" else None
        try:
            with open(output_path, "w", encoding="utf-8", newline=newline) as f:
                _write_events(f, args.format, events)
        except OSError as exc:
            sys.stderr.write(f"Error: cannot write {output_path}: {exc.strerror or exc}\n")
            return 1
        sys.stderr.write(f"{args.format.upper()} export written to {output_path}\n")
        return 0

    elif args.format in ("otlp", "otlp-genai", "temporal"):
        from .eval.results import load_stored_evaluations
        from .otlp import (
            OTLP_GENAI_TIMESTAMP_EVENT_TYPES,
            OTLP_TIMESTAMP_EVENT_TYPES,
            export_otlp,
            export_otlp_payload,
            otlp_data_indexes,
            otlp_genai_data_indexes,
            session_to_otlp,
            session_to_otlp_genai,
            set_agent_id,
        )

        use_genai = args.format == "otlp-genai"
        use_temporal = args.format == "temporal"
        # session_to_temporal_otlp checks the data and the times after it
        # validates the session's Temporal context, so a session without one
        # keeps its message.
        if use_genai:
            require_object_event_data(events, indexes=otlp_genai_data_indexes(events))
            require_usable_timestamps(events, event_types=OTLP_GENAI_TIMESTAMP_EVENT_TYPES)
        elif not use_temporal:
            require_object_event_data(events, indexes=otlp_data_indexes(events))
            require_usable_timestamps(events, event_types=OTLP_TIMESTAMP_EVENT_TYPES)
        if not use_temporal:
            session_meta = store.load_meta(session_id)
            require_usable_session_times(session_meta)
            require_otlp_session_times(session_meta)
            require_otlp_timestamps(
                events,
                event_types=(
                    OTLP_GENAI_TIMESTAMP_EVENT_TYPES if use_genai else OTLP_TIMESTAMP_EVENT_TYPES
                ),
            )
            require_usable_tenant(session_meta)
        endpoint = args.endpoint

        # When --endpoint is set and format is plain otlp, default to otlp-genai
        # for better backend compatibility (backwards-compat: explicit --format otlp
        # always uses the legacy mapping)
        if endpoint and not use_genai:
            use_genai = False  # explicit --format otlp keeps legacy behaviour

        if not endpoint:
            # No endpoint: write the OTLP JSON to --output or to a file named
            # from the session ID. Nothing goes to stdout.
            meta = store.load_meta(session_id)
            try:
                if use_temporal:
                    from .temporal import session_to_temporal_otlp
                    payload = session_to_temporal_otlp(meta, events, service_name=args.service_name)
                elif use_genai:
                    payload = session_to_otlp_genai(
                        meta, events, service_name=args.service_name,
                        evaluations=load_stored_evaluations(store, session_id),
                        skills_and_compaction=True,
                    )
                else:
                    payload = session_to_otlp(meta, events, service_name=args.service_name)
            except (NonObjectEventDataError, UnusableTimestampError, UnusableTenantError):
                raise
            except ValueError as exc:
                label = "Temporal" if use_temporal else "OTLP"
                sys.stderr.write(f"{label} export failed: {exc}\n")
                return 1
            set_agent_id(payload, agent_id)
            output_path = getattr(args, "output", "") or ""
            if not output_path:
                fmt_suffix = args.format
                output_path = f"trace-{session_id[:12]}-{fmt_suffix}.json"
            try:
                with open(output_path, "w") as f:
                    f.write(json.dumps(payload, indent=2) + "\n")
            except OSError as exc:
                sys.stderr.write(f"Error: cannot write {output_path}: {exc.strerror or exc}\n")
                return 1
            sys.stderr.write(f"OTLP payload written to {output_path}\n")
            sys.stderr.write(f"Send to a collector: agent-strace export --format {args.format} --endpoint <url>\n")
            return 0

        if use_temporal:
            from .temporal import export_temporal_otlp
            ok = export_temporal_otlp(
                store=store,
                session_id=session_id,
                endpoint=endpoint,
                headers=headers,
                service_name=args.service_name,
                protocol=protocol,
                agent_id=agent_id,
            )
            return 0 if ok else 1
        elif use_genai:
            # Export using GenAI conventions
            meta = store.load_meta(session_id)
            try:
                payload = session_to_otlp_genai(
                    meta, events, service_name=args.service_name,
                    evaluations=load_stored_evaluations(store, session_id),
                    skills_and_compaction=True,
                )
            except (NonObjectEventDataError, UnusableTimestampError):
                raise
            except ValueError as exc:
                sys.stderr.write(f"OTLP export failed: {exc}\n")
                return 1
            set_agent_id(payload, agent_id)
            ok = export_otlp_payload(
                payload, endpoint, headers=headers, event_count=len(events), protocol=protocol,
            )
            return 0 if ok else 1
        else:
            ok = export_otlp(
                store=store,
                session_id=session_id,
                endpoint=endpoint,
                headers=headers,
                service_name=args.service_name,
                protocol=protocol,
                agent_id=agent_id,
            )
            return 0 if ok else 1

    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Verify a session hash chain or an exported EU AI Act package."""
    if getattr(args, "note", None) is not None:
        if getattr(args, "from_export", "") or getattr(args, "session_id", None):
            sys.stderr.write(
                "verify: --note checks the sessions the note names; "
                "do not give a session or --from-export\n"
            )
            return 2
        return cmd_verify_note(args)
    if getattr(args, "from_export", ""):
        return cmd_verify_export(args)

    store = TraceStore(args.trace_dir)
    session_id = getattr(args, "session_id", None) or store.get_latest_session_id()
    if not session_id:
        sys.stderr.write("No sessions found.\n")
        return 1
    try:
        full_id = store.find_session(session_id) or session_id
    except CorruptSessionMetaError as exc:
        # verify reads only events.ndjson, so a full ID with a corrupt
        # meta.json still verifies. A prefix that matches only such a session
        # names it.
        if exc.session_id != session_id:
            raise
        full_id = session_id
    # session_exists returns False for a session the store refuses to read.
    if not store.session_exists(full_id):
        sys.stderr.write(f"Session not found: {session_id}\n")
        return 1

    result = verify_chain(store, full_id)
    if getattr(args, "format", "text") == "json":
        sys.stdout.write(json.dumps({
            "session_id": result.session_id,
            "ok": result.ok,
            "total_events": result.total_events,
            "broken_at": result.broken_at,
            "broken_event_id": result.broken_event_id,
            "state": result.state,
            "links_verified": result.links_verified,
            "first_unlinked_at": result.first_unlinked_at,
            "root_hash": result.root_hash,
        }, indent=2) + "\n")
    else:
        result.format(sys.stdout)
    return 0 if result.ok else 1


# cmd_stats reads the data of every event of these types.
STATS_DATA_EVENT_TYPES = frozenset({EventType.TOOL_CALL, EventType.ERROR})


def cmd_stats(args: argparse.Namespace) -> int:
    """Show statistics for a session."""
    if getattr(args, "include_subagents", False):
        return cmd_stats_tree(args)

    store = TraceStore(args.trace_dir)

    session_id = args.session_id
    if not session_id:
        session_id = store.get_latest_session_id()
        if not session_id:
            sys.stderr.write("No sessions found.\n")
            return 1

    if not store.session_exists(session_id):
        found = store.find_session(session_id)
        if found:
            session_id = found
        else:
            sys.stderr.write(f"Session not found: {session_id}\n")
            return 1

    events = store.load_events(session_id)
    require_object_event_data(events, event_types=STATS_DATA_EVENT_TYPES)
    meta = store.load_meta(session_id)

    # tool call frequency
    tool_counts: dict[str, int] = {}
    tool_durations: dict[str, list[float]] = {}
    result_events = {
        parent_id_of(e): e for e in events if e.event_type == EventType.TOOL_RESULT
    }

    for e in events:
        if e.event_type == EventType.TOOL_CALL:
            name = str_field(e.data, "tool_name", "unknown")
            tool_counts[name] = tool_counts.get(name, 0) + 1
            # find matching result
            event_id = event_id_of(e)
            result = result_events.get(event_id) if event_id else None
            duration = duration_ms_of(result) if result else None
            if duration:
                tool_durations.setdefault(name, []).append(duration)

    print(for_stream(format_summary(meta), sys.stdout))
    print()

    if tool_counts:
        print("  Tool Call Frequency:")
        for name, count in sorted(tool_counts.items(), key=lambda x: -x[1]):
            avg_ms = ""
            if name in tool_durations:
                durations = tool_durations[name]
                avg = _mean(durations)
                if math.isinf(avg):
                    # Dividing each value first can still round past the
                    # float limit, and no mean is above the largest value.
                    avg = max(durations)
                avg_ms = f"  avg: {avg:.0f}ms"
            print(f"    {inert(name):<30} {count:>4}x{avg_ms}")

    subagents = [sub for sub in in_session_subagents(events) if sub.tool_calls or sub.errors]
    if subagents:
        print("\n  Subagent Tool Calls:")
        for sub in subagents:
            label = f"{inert(sub.agent_type)} {inert(short_agent_id(sub.agent_id))}".strip()
            errors_str = f"  {sub.errors} errors" if sub.errors else ""
            print(f"    {label:<30} {sub.tool_calls:>4}x{errors_str}")

    # error summary: error events and failed model requests, in order
    failed_requests = session_errors(events).failed_responses
    errors = [
        e for i, e in enumerate(events)
        if e.event_type == EventType.ERROR or i in failed_requests
    ]
    if errors:
        print(f"\n  Errors ({len(errors)}):")
        for e in errors:
            if e.event_type == EventType.ERROR:
                msg = str_field(e.data, "message", "unknown")
            else:
                failure = llm_failure(e)
                detail = failure.message if failure else ""
                msg = f"model request failed: {detail or 'no message'}"
            print(f"    {inert(' '.join(msg.split())[:80])}")

    print()
    return 0


def _hook_command_prefix(args: argparse.Namespace, provider: str = "claude") -> str:
    redact_env = ""
    if args.no_redact:
        redact_env = "AGENT_TRACE_NO_REDACT=1 "
    elif args.redact:
        redact_env = "AGENT_TRACE_REDACT=1 "
    # Marks hooks written by setup --global, so the hook applies global_scope's rules.
    scope_arg = "--scope user " if getattr(args, "global_config", False) else ""
    provider_arg = "" if provider == "claude" else f"--provider {provider} "
    return f"{redact_env}agent-strace hook {scope_arg}{provider_arg}".rstrip()


def _code_state_arg(args: argparse.Namespace) -> str:
    """Return the ``setup --code-state`` argument of the hook that runs before a tool."""
    return f" {CODE_STATE_FLAG}" if getattr(args, "code_state", False) else ""


def _claude_hooks_config(args: argparse.Namespace) -> dict:
    cmd_prefix = _hook_command_prefix(args, provider="claude")
    config = {
        "hooks": {
            "UserPromptSubmit": [{
                "hooks": [{"type": "command", "command": f"{cmd_prefix} user-prompt"}],
            }],
            "PreToolUse": [{
                "matcher": "",
                "hooks": [{"type": "command", "command": f"{cmd_prefix}{_code_state_arg(args)} pre-tool"}],
            }],
            "PostToolUse": [{
                "matcher": "",
                "hooks": [{"type": "command", "command": f"{cmd_prefix} post-tool"}],
            }],
            "PostToolUseFailure": [{
                "matcher": "",
                "hooks": [{"type": "command", "command": f"{cmd_prefix} post-tool-failure"}],
            }],
            "Stop": [{
                "hooks": [{"type": "command", "command": f"{cmd_prefix} stop"}],
            }],
            "SessionStart": [{
                "hooks": [{"type": "command", "command": f"{cmd_prefix} session-start"}],
            }],
            "SessionEnd": [{
                "hooks": [{"type": "command", "command": f"{cmd_prefix} session-end"}],
            }],
        }
    }
    return config


def _claude_settings_target() -> str:
    """Name the user settings file for setup output: the file --verify reads."""
    if os.environ.get("CLAUDE_CONFIG_DIR") is None:
        return "~/.claude/settings.json"
    return str(_claude_config_dir() / "settings.json")


def _label(stream: TextIO, text: str, colour: str) -> str:
    """Return a status label, in bold *colour* when *stream* is a terminal."""
    return style_for(stream).paint(text, "bold", colour)


def _verify_claude_setup(args: argparse.Namespace) -> int:
    settings_path = _claude_config_dir() / "settings.json"
    details: dict = {}
    ok, messages = verify_claude_setup(
        settings_path,
        _claude_hooks_config(args),
        __version__,
        project_dir=Path.cwd(),
        managed_dir=_claude_managed_settings_dir(),
        details=details,
    )
    if not ok:
        failed = _label(sys.stderr, "Setup verification failed:", "red")
        for message in messages:
            sys.stderr.write(f"{failed} {message}\n")
        _note_grok_build_double_hooks("claude")
        return 1
    from .git_trailer import format_git_trailer_status, verify_git_trailer_hook

    trailer_summary = format_git_trailer_status(verify_git_trailer_hook(Path.cwd()))
    lines = [
        _label(sys.stdout, "Claude Code static hook setup verified.", "green"),
        f"settings:   {settings_path} ({details['event_count']}/{details['event_total']} events, "
        f"redaction: {details['redaction']})",
    ]
    lines += [f"{scope + ':':<12}{path} ({state})" for scope, path, state in details["layers"]]
    lines += [
        f"executable: {details['executable']} ({details['version']})",
        f"git trailer: {trailer_summary}",
        "Not checked: other settings values (run claude doctor), the --settings, "
        "--setting-sources, --bare and --safe-mode flags, MDM and server-managed policy, "
        "plugin and skill hooks, and settings.local.json at the repository root when run "
        "from a subdirectory or worktree.",
        "This does not prove Claude Code trusted this folder, ran the hooks or captured an "
        "event; run a local session and inspect its trace to check actual capture.",
    ]
    sys.stdout.write("\n".join(lines) + "\n")
    _note_grok_build_double_hooks("claude")
    if getattr(args, "live", False):
        return _verify_live_capture(args, "claude")
    return 0


def _verify_live_capture(args: argparse.Namespace, provider: str) -> int:
    try:
        result = inspect_live_capture(
            getattr(args, "trace_dir", default_trace_dir()),
            provider,
            getattr(args, "session", None),
        )
    except LiveCaptureError as exc:
        sys.stderr.write(f"Live capture verification failed: {exc}\n")
        return 1

    format_live_capture_text(result, sys.stdout)
    if result.exit_code:
        diagnostic = live_capture_failure_diagnostic(result)
        if diagnostic:
            sys.stderr.write(f"Live capture verification failed: {diagnostic}\n")
    return result.exit_code


def _codex_hooks_config(args: argparse.Namespace) -> dict:
    cmd_prefix = _hook_command_prefix(args, provider="codex")
    return {
        "hooks": {
            "SessionStart": [{
                "matcher": "startup|resume|clear|compact",
                "hooks": [{
                    "type": "command",
                    "command": f"{cmd_prefix} session-start",
                }],
            }],
            "UserPromptSubmit": [{
                "hooks": [{
                    "type": "command",
                    "command": f"{cmd_prefix} user-prompt",
                }],
            }],
            "PreToolUse": [{
                "matcher": ".*",
                "hooks": [{
                    "type": "command",
                    "command": f"{cmd_prefix}{_code_state_arg(args)} pre-tool",
                }],
            }],
            "PostToolUse": [{
                "matcher": ".*",
                "hooks": [{
                    "type": "command",
                    "command": f"{cmd_prefix} post-tool",
                }],
            }],
            "Stop": [{
                "hooks": [{
                    "type": "command",
                    "command": f"{cmd_prefix} stop",
                }],
            }],
            "SubagentStart": [{
                "hooks": [{
                    "type": "command",
                    "command": f"{cmd_prefix} subagent-start",
                }],
            }],
            "SubagentStop": [{
                "hooks": [{
                    "type": "command",
                    "command": f"{cmd_prefix} subagent-stop",
                }],
            }],
            # Codex gives SessionEnd hooks 1 second by default and allows at
            # most 3; use the maximum so a slow start-up still records the end.
            "SessionEnd": [{
                "hooks": [{
                    "type": "command",
                    "command": f"{cmd_prefix} session-end",
                    "timeout": 3,
                }],
            }],
            # Codex 0.164.0 and later. Older releases ignore the unknown key.
            "PostModelRequest": [{
                "hooks": [{
                    "type": "command",
                    "command": f"{cmd_prefix} post-model-request",
                }],
            }],
        }
    }


def _copilot_hooks_config(args: argparse.Namespace) -> dict:
    cmd_prefix = _hook_command_prefix(args, provider="copilot")
    return {
        "version": 1,
        "hooks": {
            "sessionStart": [{
                "type": "command",
                "command": f"{cmd_prefix} session-start",
                "timeoutSec": 10,
            }],
            "userPromptSubmitted": [{
                "type": "command",
                "command": f"{cmd_prefix} user-prompt",
                "timeoutSec": 10,
            }],
            "preToolUse": [{
                "type": "command",
                "command": f"{cmd_prefix}{_code_state_arg(args)} pre-tool",
                "timeoutSec": 10,
            }],
            "postToolUse": [{
                "type": "command",
                "command": f"{cmd_prefix} post-tool",
                "timeoutSec": 10,
            }],
            "postToolUseFailure": [{
                "type": "command",
                "command": f"{cmd_prefix} post-tool-failure",
                "timeoutSec": 10,
            }],
            "agentStop": [{
                "type": "command",
                "command": f"{cmd_prefix} stop",
                "timeoutSec": 10,
            }],
            "subagentStart": [{
                "type": "command",
                "command": f"{cmd_prefix} subagent-start",
                "timeoutSec": 10,
            }],
            "subagentStop": [{
                "type": "command",
                "command": f"{cmd_prefix} subagent-stop",
                "timeoutSec": 10,
            }],
            "sessionEnd": [{
                "type": "command",
                "command": f"{cmd_prefix} session-end",
                "timeoutSec": 10,
            }],
        }
    }


def _gemini_hooks_config(args: argparse.Namespace) -> dict:
    cmd_prefix = _hook_command_prefix(args, provider="gemini")
    return {
        "hooks": {
            "SessionStart": [{
                "matcher": "*",
                "hooks": [{
                    "name": "agent-strace-session-start",
                    "type": "command",
                    "command": f"{cmd_prefix} session-start",
                    "timeout": 5000,
                }],
            }],
            "BeforeAgent": [{
                "matcher": "*",
                "hooks": [{
                    "name": "agent-strace-user-prompt",
                    "type": "command",
                    "command": f"{cmd_prefix} user-prompt",
                    "timeout": 5000,
                }],
            }],
            "BeforeTool": [{
                "matcher": "*",
                "hooks": [{
                    "name": "agent-strace-tool-call",
                    "type": "command",
                    "command": f"{cmd_prefix}{_code_state_arg(args)} pre-tool",
                    "timeout": 5000,
                }],
            }],
            "AfterTool": [{
                "matcher": "*",
                "hooks": [{
                    "name": "agent-strace-tool-result",
                    "type": "command",
                    "command": f"{cmd_prefix} post-tool",
                    "timeout": 5000,
                }],
            }],
            "AfterAgent": [{
                "matcher": "*",
                "hooks": [{
                    "name": "agent-strace-assistant-response",
                    "type": "command",
                    "command": f"{cmd_prefix} stop",
                    "timeout": 5000,
                }],
            }],
            "SessionEnd": [{
                "matcher": "*",
                "hooks": [{
                    "name": "agent-strace-session-end",
                    "type": "command",
                    "command": f"{cmd_prefix} session-end",
                    "timeout": 5000,
                }],
            }],
        }
    }


def _cursor_hooks_config(args: argparse.Namespace) -> dict:
    cmd_prefix = _hook_command_prefix(args, provider="cursor")
    return {
        "version": 1,
        "hooks": {
            "sessionStart": [{
                "type": "command",
                "command": f"{cmd_prefix} session-start",
            }],
            "beforeSubmitPrompt": [{
                "type": "command",
                "command": f"{cmd_prefix} before-submit-prompt",
            }],
            "beforeShellExecution": [{
                "type": "command",
                "command": f"{cmd_prefix}{_code_state_arg(args)} before-shell-execution",
            }],
            "afterShellExecution": [{
                "type": "command",
                "command": f"{cmd_prefix} after-shell-execution",
            }],
            "afterFileEdit": [{
                "type": "command",
                "command": f"{cmd_prefix} after-file-edit",
            }],
            "afterAgentResponse": [{
                "type": "command",
                "command": f"{cmd_prefix} after-agent-response",
            }],
            "stop": [{
                "type": "command",
                "command": f"{cmd_prefix} stop",
            }],
            "sessionEnd": [{
                "type": "command",
                "command": f"{cmd_prefix} session-end",
            }],
        },
    }


def _gemini_extension_manifest() -> dict:
    # Gemini CLI passes declared settings to extension hooks as env vars.
    # The MCP server gets the same value through ${AGENT_TRACE_DIR:-}, which
    # Gemini resolves from the extension settings or the shell, and starts in
    # the workspace so both read the same .agent-traces by default.
    return {
        "name": "agent-strace",
        "version": __version__,
        "description": "Capture and replay Gemini CLI sessions with agent-strace",
        "settings": [{
            "name": "Trace directory",
            "description": (
                "Where agent-strace stores traces (AGENT_TRACE_DIR). "
                "Leave empty for .agent-traces in the workspace."
            ),
            "envVar": "AGENT_TRACE_DIR",
            "sensitive": False,
        }],
        "mcpServers": {
            "agent-strace": {
                "command": "agent-strace",
                "args": ["mcp"],
                "cwd": "${workspacePath}",
                "env": {"AGENT_TRACE_DIR": "${AGENT_TRACE_DIR:-}"},
            },
        },
    }


def _note_ignored_gemini_config_dir(config_dir: Path) -> None:
    """Note a GEMINI_CONFIG_DIR that older agent-strace versions installed under."""
    legacy = os.environ.get("GEMINI_CONFIG_DIR")
    if not legacy:
        return
    # GEMINI_CONFIG_DIR named the .gemini directory itself, not its parent.
    legacy_dir = Path(legacy).expanduser()
    if os.path.realpath(legacy_dir) != os.path.realpath(config_dir):
        sys.stderr.write(
            f"Note: ignoring GEMINI_CONFIG_DIR={legacy}. Gemini CLI does not read it; "
            "it reads GEMINI_CLI_HOME, else your home directory. Older agent-strace "
            "versions may have installed the extension under "
            f"{legacy_dir / 'extensions' / 'agent-strace'}, which Gemini CLI does not load.\n"
        )


def _codex_dir_problem(config_dir: Path) -> str | None:
    """Note an ignored CODEX_CONFIG_DIR; return why Codex would reject CODEX_HOME."""
    legacy = os.environ.get("CODEX_CONFIG_DIR")
    if legacy:
        legacy_dir = Path(legacy).expanduser()
        if os.path.realpath(legacy_dir) != os.path.realpath(config_dir):
            sys.stderr.write(
                f"Note: ignoring CODEX_CONFIG_DIR={legacy}. Codex does not read it; "
                "it reads CODEX_HOME, else ~/.codex. Older agent-strace versions may "
                f"have written {legacy_dir / 'hooks.json'}, which Codex does not load.\n"
            )
    if os.environ.get("CODEX_HOME") and not os.path.isdir(config_dir):
        return (
            f"CODEX_HOME is set to {config_dir}, which is not an existing directory. "
            "Codex rejects that value. Point CODEX_HOME at an existing directory or unset it."
        )
    return None


def _codex_hooks_needing_trust(previous: object, config: dict) -> list[str]:
    """Return events whose agent-trace hook is new or changed since *previous*.

    Codex keys a hook's trust to its event, position, matcher and handler, so
    each of these starts untrusted. ``codex exec`` skips untrusted hooks
    without a warning.
    """
    old_hooks = previous.get("hooks") if isinstance(previous, dict) else None
    if not isinstance(old_hooks, dict):
        old_hooks = {}
    changed = []
    for event, groups in config["hooks"].items():
        new_group = groups[0]
        old_groups = old_hooks.get(event)
        old_group = old_groups[0] if isinstance(old_groups, list) and old_groups else None
        old_handlers = old_group.get("hooks") if isinstance(old_group, dict) else None
        if (
            not isinstance(old_handlers, list)
            or not old_handlers
            or old_group.get("matcher") != new_group.get("matcher")
            or old_handlers[0] != new_group["hooks"][0]
        ):
            changed.append(event)
    return changed


def _read_json_or_none(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None


def _write_codex_hooks_config(args: argparse.Namespace) -> tuple[Path, Path | None, bool]:
    config_dir = _codex_config_dir()
    # cmd_setup rejects a missing CODEX_HOME first, so this only creates ~/.codex.
    config_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = config_dir / "hooks.json"
    backup_path = hooks_path.with_name(f"{hooks_path.name}.agent-strace.bak")
    existing_backup = None
    backup_created = False

    if hooks_path.exists():
        original_bytes = hooks_path.read_bytes()
        original_mode = hooks_path.stat().st_mode & 0o777
        try:
            backup_fd = os.open(
                backup_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                original_mode,
            )
        except FileExistsError:
            existing_backup = backup_path
        else:
            try:
                with os.fdopen(backup_fd, "wb") as backup_file:
                    backup_file.write(original_bytes)
            except Exception:
                backup_path.unlink(missing_ok=True)
                raise
            existing_backup = backup_path
            backup_created = True

    hooks_path.write_text(
        json.dumps(_codex_hooks_config(args), indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return hooks_path, existing_backup, backup_created


def _write_gemini_extension(args: argparse.Namespace) -> tuple[Path, Path]:
    extension_dir = _gemini_config_dir() / "extensions" / "agent-strace"
    hooks_dir = extension_dir / "hooks"
    # Like Gemini CLI, create a missing GEMINI_CLI_HOME and .gemini directory.
    hooks_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = extension_dir / "gemini-extension.json"
    hooks_path = hooks_dir / "hooks.json"
    manifest_path.write_text(json.dumps(_gemini_extension_manifest(), indent=2) + "\n", newline="\n")
    hooks_path.write_text(json.dumps(_gemini_hooks_config(args), indent=2) + "\n", newline="\n")
    return manifest_path, hooks_path


def _cursor_config_dir() -> Path:
    return Path(os.environ.get("CURSOR_CONFIG_DIR", ".cursor")).expanduser()


def _copilot_config_dir() -> Path:
    from .transcript_import import default_copilot_dir

    # Match session discovery. Path("") would install user hooks in the workspace.
    return Path(default_copilot_dir()).expanduser()


def _plan_cursor_hooks(args: argparse.Namespace):
    """Plan the merge of the agent-strace hooks into the project Cursor hooks file.

    Hooks that do not run agent-strace, and other keys, are kept, as
    ``setup --global`` keeps them in ~/.cursor/hooks.json. Raises SetupError
    when the file cannot be merged. Writes nothing.
    """
    from .global_setup import plan_hook_merge

    return plan_hook_merge(
        _cursor_config_dir() / "hooks.json", _cursor_hooks_config(args), grouped=False
    )


def _note_grok_build_double_hooks(cli: str) -> None:
    """Warn when Grok Build would run both the Cursor and the Claude Code hooks."""
    if cli == "all":
        found = "This sets up both"
    else:
        project, home = Path.cwd(), Path.home()
        if cli == "cursor":
            kind, paths = "Claude Code", grok_build_claude_hook_files(project, home)
        else:
            kind, paths = "Cursor", grok_build_cursor_hook_files(project, home)
        if not paths:
            return
        found = f"agent-strace {kind} hooks are already in {', '.join(str(p) for p in paths)}"
    sys.stderr.write(
        "\nThe Grok Build (formerly Cursor) app runs .cursor/hooks.json and, by default, Claude "
        f"Code hooks from .claude/settings.json and ~/.claude/settings.json. {found}, so the app "
        "would record each session twice, as cursor-agent and as claude-code. To keep one "
        "copy, turn off Settings > Agents > Third-Party Imports > Include Third-Party Plugins, "
        "Skills, and Other Configs (this also drops its other Claude imports, such as skills "
        "and plugins). The grok terminal UI records once, through the Claude Code hooks, "
        "unless cursor_hook_entries is on in ~/.grok/config.toml.\n"
    )


def _write_copilot_hooks_config(args: argparse.Namespace) -> Path:
    hooks_dir = _copilot_config_dir() / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = hooks_dir / "agent-strace.json"
    hooks_path.write_text(json.dumps(_copilot_hooks_config(args), indent=2) + "\n", newline="\n")
    return hooks_path


def _install_opencode(args: argparse.Namespace, hook_args: tuple[str, ...] = ()):
    """Write the OpenCode plugin and report it. Returns (install, executable), or None on failure."""
    from . import opencode_setup

    executable = opencode_setup.find_executable()
    if getattr(args, "code_state", False):
        hook_args += (CODE_STATE_FLAG,)
    try:
        result = opencode_setup.install_plugin(_redact_setting(args), executable, hook_args=hook_args)
    except OSError as exc:
        sys.stderr.write(f"Setup failed: could not write the OpenCode plugin: {exc}\n")
        return None
    if result.backup_created:
        sys.stderr.write(f"Backed up the existing OpenCode plugin: {result.backup}\n")
    elif result.backup is not None:
        sys.stderr.write(
            f"Preserved existing OpenCode plugin backup (not overwritten): {result.backup}\n"
        )
    if result.unchanged:
        sys.stderr.write(f"OpenCode plugin is up to date: {result.path}\n")
    else:
        sys.stderr.write(f"Wrote OpenCode plugin: {result.path}\n")
    if not executable:
        sys.stderr.write(
            "agent-strace is not on PATH. The plugin runs AGENT_STRACE_BIN, else "
            "~/.local/bin/agent-strace, else agent-strace from OpenCode's PATH.\n"
        )
    return result, executable


def _setup_opencode(args: argparse.Namespace) -> int:
    """Install the OpenCode plugin that sends OpenCode events to agent-strace."""
    from . import opencode_setup

    installed = _install_opencode(args)
    if installed is None:
        return 1
    result, executable = installed
    config_path = result.path.parent.parent / "opencode.json"
    sys.stderr.write(
        "\nOpenCode loads the plugin from its plugins folder on the next start. It records "
        "sessions in git repositories; set AGENT_STRACE_OPENCODE_SCOPE=all to record every session.\n"
        "To turn it off, add \"-agent-trace\" to \"plugins\" in opencode.json, or delete the file.\n"
        f"To query traces from OpenCode chat, add this MCP server to {config_path}:\n\n"
    )
    sys.stdout.write(json.dumps(opencode_setup.mcp_config(executable), indent=2) + "\n")
    sys.stderr.write("\nReplay with: agent-strace replay\n")
    return 0


def _skipped_plugin_flags(args: argparse.Namespace, cli: str, product: str) -> tuple[str, str]:
    """Return a note about unused flags and the re-run command for a plugin report.

    The plugin hooks never get --redact, --no-redact or --code-state. The note
    says so, and is empty without any of them. The re-run command keeps them.
    """
    redact = _redact_setting(args)
    flag = "" if redact is None else "--redact" if redact else "--no-redact"
    note = ""
    if flag:
        note = (
            f"Did not apply {flag} to {product}. The plugin hooks use the default, "
            "which redacts secrets.\n"
        )
    if getattr(args, "code_state", False):
        note += (
            f"Did not apply {CODE_STATE_FLAG} to {product}. The plugin hooks do not record "
            "code state.\n"
        )
        flag = f"{flag} {CODE_STATE_FLAG}".strip()
    scope = " --global" if getattr(args, "global_config", False) else ""
    return note, f"agent-strace setup{scope} --cli {cli} {flag}".rstrip()


def _report_copilot_plugin(plugin_dirs: list[Path], args: argparse.Namespace) -> None:
    """Explain why setup leaves Copilot CLI hooks to an installed plugin."""
    user_hooks = _copilot_config_dir() / "hooks" / "agent-strace.json"
    flag_note, rerun = _skipped_plugin_flags(args, "copilot", "Copilot CLI")
    for plugin_dir in plugin_dirs:
        sys.stderr.write(
            f"Found the agent-trace Copilot CLI plugin at {plugin_dir}; it already registers "
            "the agent-strace hooks.\n"
        )
    sys.stderr.write(
        f"Did not write {user_hooks}: Copilot CLI would run both and record every event twice.\n"
        f"{flag_note}"
        "To use user-level hooks instead, run `copilot plugin uninstall agent-strace`, "
        f"then run `{rerun}` again.\n"
    )
    if user_hooks.is_file():
        sys.stderr.write(
            f"{user_hooks} already exists and duplicates the plugin hooks. Remove it with: "
            f"rm {shlex.quote(str(user_hooks))}\n"
        )


def _report_codex_trust(details: dict, out: TextIO, *, plugin: bool, live: bool) -> None:
    """Report saved approvals separately from static setup and observed events."""
    out.write(f"Configured: {details['event_count']}/{details['event_total']} events")
    if not details["event_count"]:
        out.write("\n")
        return
    out.write(f", redaction: {details['redaction']}\n")
    statuses = details.get("hook_trust")
    if plugin:
        out.write("Trusted: unknown (plugin trust also depends on plugin contents).\n")
        if not details["missing_events"]:
            out.write("Trust the plugin hooks after every plugin install or update.\n")
    elif not statuses or all(status == "unknown" for status in statuses.values()):
        out.write("Trusted: unknown (unable to compare saved user approvals).\n")
    else:
        approval_count = sum(1 for status in statuses.values() if status == "trusted")
        installed_count = details["event_count"]
        out.write(
            f"Trusted: {approval_count}/{installed_count} confirmed and enabled in user config.\n"
        )
        if approval_count == installed_count:
            return
        for status, label in (
            ("untrusted", "Needs review"),
            ("modified", "Changed since approval"),
            ("disabled", "Disabled"),
            ("unknown", "Unknown trust"),
        ):
            events = [event for event, value in statuses.items() if value == status]
            if events:
                out.write(f"{label}: {', '.join(events)}\n")
    # Live verification and missing-hook diagnostics include their own guidance.
    if not live and not details["missing_events"]:
        out.write(f"{CODEX_TRUST_GUIDANCE}\n")


def _report_codex_hooks(changed: list[str] | None) -> None:
    """Show the same trust and capture steps for regular and global setup."""
    sys.stderr.write("\nCodex hook checklist\n")
    if changed:
        sys.stderr.write(f"New or changed hooks to review: {', '.join(changed)}.\n")
    elif changed is not None:
        sys.stderr.write(
            "The agent-trace hooks are unchanged since the previous hooks.json. "
            "Hooks you already trusted stay trusted.\n"
        )
    sys.stderr.write(f"{CODEX_CAPTURE_GUIDANCE}\n")


_CODEX_PLUGIN_GUIDANCE = (
    "Review the plugin hooks after every install or update.\n"
    f"{CODEX_CAPTURE_GUIDANCE}\n"
)


def _report_codex_plugin(plugins: list[CodexPlugin], args: argparse.Namespace) -> None:
    """Explain why setup leaves Codex hooks to an enabled agent-trace plugin."""
    hooks_path = _codex_config_dir() / "hooks.json"
    flag_note, rerun = _skipped_plugin_flags(args, "codex", "Codex")
    for plugin in plugins:
        sys.stderr.write(
            f"Found the agent-trace Codex plugin {plugin.key} at {plugin.root}. "
            "It already registers the agent-strace hooks.\n"
        )
    sys.stderr.write(
        f"Did not write {hooks_path}: Codex would run both and record every event twice.\n"
        f"{flag_note}"
    )
    sys.stderr.write(
        f"To use {hooks_path} instead, run {codex_plugin_remove_commands(plugins)}, "
        f"then run `{rerun}` again.\n"
    )
    if len(plugins) > 1:
        sys.stderr.write(
            "These plugins also duplicate each other. To keep only "
            f"{plugins[0].key}, run {codex_plugin_remove_commands(plugins[1:])}.\n"
        )
    if codex_has_agenttrace_hooks(hooks_path):
        sys.stderr.write(
            f"{hooks_path} already has agent-trace hooks, which duplicate the plugin hooks. "
            f"To keep only the plugin, {codex_hooks_cleanup(hooks_path)}\n"
        )
    sys.stderr.write(
        "Check the plugin hooks with: agent-strace setup --cli codex --verify\n"
        f"{_CODEX_PLUGIN_GUIDANCE}"
    )


def _copilot_cloud_redact_env(args: argparse.Namespace) -> dict[str, str]:
    if getattr(args, "no_redact", False):
        return {"AGENT_TRACE_NO_REDACT": "1"}
    if getattr(args, "redact", False):
        return {"AGENT_TRACE_REDACT": "1"}
    return {}


def _setup_copilot_cloud(args: argparse.Namespace) -> int:
    if getattr(args, "code_state", False):
        sys.stderr.write(
            f"setup --cli copilot-cloud sends events to a collector; {CODE_STATE_FLAG} records "
            "only in a local trace.\n"
        )
        return 2
    from .copilot_cloud import (
        SETUP_STEPS_RELATIVE_PATH,
        find_repo_root,
        hooks_config,
        setup_steps_workflow,
        write_repository_files,
    )

    repo_root = find_repo_root(Path.cwd())
    if not (repo_root / ".git").exists():
        sys.stderr.write(
            f"No git repository found; writing under {repo_root}. Copilot cloud agent reads "
            ".github/hooks/*.json only from the repository's default branch.\n"
        )
    redact_env = _copilot_cloud_redact_env(args)
    hooks_path, script_path = write_repository_files(repo_root, redact_env)
    sys.stderr.write(
        f"Wrote GitHub Copilot cloud agent hooks config: {hooks_path}\n"
        f"Wrote GitHub Copilot cloud agent hook script: {script_path}\n"
    )
    sys.stdout.write(json.dumps(hooks_config(redact_env), indent=2) + "\n")
    sys.stderr.write(
        "\nCopilot cloud agent checklist:\n"
        "- Commit both files and merge them to the default branch; the cloud agent ignores hooks on other branches.\n"
        "- The sandbox filesystem is discarded when the job ends. To keep events, run "
        "`agent-strace server` on a host the agent can reach, then add Agents secrets "
        "AGENT_STRACE_ENDPOINT (collector URL) and AGENT_STRACE_AUTH_KEY (collector key).\n"
        "- Add the collector host to the Copilot cloud agent firewall allowlist.\n"
        "- The agent can read Agents secrets; use a collector key that guards nothing else.\n"
        "- Workflow artifact and pull request attachment upload are not supported.\n"
        f"- Optional, for sessions on GitHub Actions only: {SETUP_STEPS_RELATIVE_PATH.as_posix()} "
        "that preinstalls agent-strace. Merge the step into an existing file instead of replacing it:\n\n"
    )
    sys.stderr.write(setup_steps_workflow())
    sys.stderr.write(
        "\nCoverage is partial and not verified in a live cloud agent job. "
        "See docs/copilot-cloud-agent.md.\n"
    )
    return 0


_MANAGED_FILE_NAME = "agent-strace.json"
_MANAGED_PRODUCTS = {"copilot": "GitHub Copilot CLI", "claude": "Claude Code"}


def _copilot_policy_dir() -> Path:
    if sys.platform == "win32":
        return Path(r"C:\ProgramData\GitHub\Copilot\policy.d")
    return Path("/etc/github-copilot/policy.d")


def _managed_hooks_path(cli: str) -> Path:
    if cli == "copilot":
        return _copilot_policy_dir() / _MANAGED_FILE_NAME
    return _claude_managed_settings_dir() / "managed-settings.d" / _MANAGED_FILE_NAME


def _hook_event_arg(command: str) -> str:
    return command.rsplit(" ", 1)[1]


def _managed_hooks_config(cli: str, executable: str) -> dict:
    """Machine-wide hooks in exec form: no shell, metadata-only capture."""
    plain = argparse.Namespace(redact=False, no_redact=False)
    if cli == "copilot":
        return {
            "version": 1,
            "hooks": {
                event: [{
                    "type": "command",
                    "exec": executable,
                    "args": [
                        "hook", "--provider", "copilot", METADATA_ONLY_FLAG,
                        _hook_event_arg(entry["command"]),
                    ],
                    "timeoutSec": entry["timeoutSec"],
                } for entry in entries]
                for event, entries in _copilot_hooks_config(plain)["hooks"].items()
            },
        }
    hooks: dict = {}
    for event, groups in _claude_hooks_config(plain)["hooks"].items():
        hooks[event] = [
            {
                **{key: value for key, value in group.items() if key != "hooks"},
                "hooks": [{
                    "type": "command",
                    "command": executable,
                    "args": ["hook", METADATA_ONLY_FLAG, _hook_event_arg(handler["command"])],
                } for handler in group["hooks"]],
            }
            for group in groups
        ]
    return {"hooks": hooks}


def _managed_executable(args: argparse.Namespace) -> tuple[str | None, str | None]:
    """Return (absolute agent-strace path, problem)."""
    executable = getattr(args, "executable", None)
    if executable:
        if not os.path.isabs(executable):
            return None, f"--executable must be an absolute path: {executable}"
        return executable, None
    found = shutil.which("agent-strace")
    if found is None:
        return None, (
            "agent-strace is not on PATH. Install it system-wide and pass its absolute "
            "path with --executable."
        )
    return os.path.abspath(found), None


def _setup_managed(args: argparse.Namespace, cli: str, verify: bool, live: bool) -> int:
    if cli not in _MANAGED_PRODUCTS:
        sys.stderr.write("setup --managed supports only --cli copilot or --cli claude.\n")
        return 2
    if getattr(args, "no_redact", False):
        sys.stderr.write("setup --managed always redacts; --no-redact is not allowed.\n")
        return 2
    if getattr(args, "code_state", False):
        sys.stderr.write(
            f"setup --managed records metadata only; {CODE_STATE_FLAG} is not allowed.\n"
        )
        return 2
    if live and cli != "claude":
        sys.stderr.write("setup --managed --verify --live supports only --cli claude.\n")
        return 2
    product = _MANAGED_PRODUCTS[cli]

    if verify:
        details: dict = {}
        def expected_for(executable: str) -> dict:
            return _managed_hooks_config(cli, executable)
        if cli == "copilot":
            location = _copilot_policy_dir()
            ok, problems, warnings = verify_copilot_managed(
                location,
                expected_for,
                __version__,
                user_hooks_dir=_copilot_config_dir() / "hooks",
                plugin_dirs=find_copilot_plugins(_copilot_config_dir()),
                details=details,
            )
            not_checked = (
                "Not checked: Windows Registry policy (HKLM\\Software\\Policies\\GitHub\\Copilot), "
                "repository hooks, and Copilot in the cloud (policy hooks do not run there)."
            )
        else:
            location = _claude_managed_settings_dir()
            ok, problems, warnings = verify_claude_managed(
                location,
                expected_for,
                __version__,
                user_settings_path=_claude_config_dir() / "settings.json",
                details=details,
            )
            not_checked = (
                "Not checked: server-managed settings and MDM or registry policy. By default "
                "Claude Code uses only the highest-ranked managed source, so a file under "
                f"{location} is ignored when one of those delivers policy; see /status. "
                "Project hooks and the --bare flag are not checked."
            )
        for warning in warnings:
            sys.stderr.write(f"{_label(sys.stderr, 'Warning:', 'yellow')} {warning}\n")
        if not ok:
            failed = _label(sys.stderr, "Managed setup verification failed:", "red")
            for problem in problems:
                sys.stderr.write(f"{failed} {problem}\n")
            return 1
        lines = [
            _label(sys.stdout, f"{product} managed hook setup verified", "green")
            + " (metadata-only, redaction: on)."
        ]
        lines += [f"file:       {path}" for path in details["files"]]
        lines += [
            f"events:     {details['event_count']}/{details['event_total']}",
            f"executable: {details['executable']} ({details['version']})",
        ]
        if cli == "claude":
            lines.append(
                f"allowManagedHooksOnly: {'true' if details['allow_managed_hooks_only'] else 'false'}"
            )
        lines += [
            not_checked,
            "This does not prove a session ran the hooks; run a session and check its "
            "session_start event for capture: metadata-only.",
        ]
        sys.stdout.write("\n".join(lines) + "\n")
        if live:
            return _verify_live_capture(args, "claude")
        return 0

    executable, problem = _managed_executable(args)
    if problem:
        sys.stderr.write(f"{_label(sys.stderr, 'Setup failed:', 'red')} {problem}\n")
        return 1
    home = Path.home()
    try:
        inside_home = Path(executable).resolve().is_relative_to(home.resolve())
    except OSError:
        inside_home = False
    if inside_home:
        sys.stderr.write(
            f"Warning: {executable} is inside {home}; a user can replace or remove it. "
            "Install agent-strace in a root-owned location and pass --executable.\n"
        )
    target = _managed_hooks_path(cli)
    sys.stderr.write(
        f"Install this as {target} for {product} (owner root, mode 0644). "
        "Nothing was written. See docs/platform-install.md.\n\n"
    )
    sys.stdout.write(json.dumps(_managed_hooks_config(cli, executable), indent=2) + "\n")
    return 0


GLOBAL_AGENTS = ("claude", "codex", "gemini", "cursor", "copilot", "opencode")


def _setup_cli(args: argparse.Namespace) -> str:
    """Return the agent(s) setup targets: --cli, else all with --global, else claude."""
    cli = getattr(args, "cli", None)
    if cli:
        return cli
    return "all" if getattr(args, "global_config", False) else "claude"


def _user_cursor_hooks_path() -> Path:
    # Cursor reads user hooks only from ~/.cursor; CURSOR_CONFIG_DIR is agent-strace's own setting.
    return Path.home() / ".cursor" / "hooks.json"


def _setup_here(enable: bool) -> int:
    from .global_setup import disable_here, enable_here

    return (enable_here if enable else disable_here)(Path.cwd(), sys.stderr)


def _write_planned(name: str, plan, written: str = "hooks") -> None:
    from .global_setup import write_hook_file

    backup, created = write_hook_file(plan)
    if plan.unchanged:
        sys.stderr.write(f"{name} hooks are up to date: {plan.path}\n")
        return
    if created:
        sys.stderr.write(f"Backed up the existing {name} hooks file: {backup}\n")
    elif backup is not None:
        sys.stderr.write(f"Preserved existing {name} backup (not overwritten): {backup}\n")
    sys.stderr.write(f"Wrote {name} {written}: {plan.path}\n")
    if plan.replaced:
        sys.stderr.write(
            f"Replaced {plan.replaced} agent-strace hook{'s' if plan.replaced != 1 else ''} "
            f"already in {plan.path}\n"
        )


def _setup_global(args: argparse.Namespace, cli: str) -> int:
    """Write user-level hooks that record only in git repositories (setup --global)."""
    from .global_scope import claude_plugin_keys
    from .global_setup import SetupError, plan_hook_merge

    agents = GLOBAL_AGENTS if cli == "all" else (cli,)
    claude_settings = _claude_config_dir() / "settings.json"
    claude_plugins: list[str] = []
    plans = {}
    # Check everything that can refuse before writing anything.
    try:
        if "codex" in agents:
            problem = _codex_dir_problem(_codex_config_dir())
            if problem:
                raise SetupError(problem)
        if "claude" in agents:
            claude_plugins = claude_plugin_keys(_read_json_or_none(claude_settings))
            if not claude_plugins:
                plans["claude"] = plan_hook_merge(claude_settings, _claude_hooks_config(args), grouped=True)
        if "cursor" in agents:
            plans["cursor"] = plan_hook_merge(
                _user_cursor_hooks_path(), _cursor_hooks_config(args), grouped=False
            )
    except SetupError as exc:
        sys.stderr.write(f"Setup failed: {exc}\nNothing was written.\n")
        return 1

    written: set[str] = set()
    codex_needing_trust: list[str] | None = None
    try:
        if "claude" in agents:
            if claude_plugins:
                plugin = claude_plugins[0]
                sys.stderr.write(
                    f"Found the agent-trace Claude Code plugin {plugin} in {claude_settings}; "
                    "it already registers the agent-strace hooks.\n"
                    "Did not write Claude Code hooks: Claude Code would run both and record every "
                    "event twice.\n"
                    f"To use global hooks instead, turn the plugin off in /plugin (or set "
                    f"\"{plugin}\": false under enabledPlugins), then run "
                    "`agent-strace setup --global --cli claude` again.\n"
                )
            else:
                _write_planned("Claude Code", plans["claude"])
                written.add("claude")
        if "codex" in agents:
            codex_plugins = find_codex_plugins(_codex_config_dir())
            if codex_plugins:
                _report_codex_plugin(codex_plugins, args)
            else:
                previous_path = _codex_config_dir() / "hooks.json"
                if previous_path.exists():
                    codex_needing_trust = _codex_hooks_needing_trust(
                        _read_json_or_none(previous_path), _codex_hooks_config(args)
                    )
                hooks_path, backup_path, backup_created = _write_codex_hooks_config(args)
                if backup_created:
                    sys.stderr.write(f"Backed up existing OpenAI Codex hooks config: {backup_path}\n")
                elif backup_path is not None:
                    sys.stderr.write(
                        f"Preserved existing OpenAI Codex hooks backup (not overwritten): {backup_path}\n"
                    )
                sys.stderr.write(f"Wrote OpenAI Codex hooks: {hooks_path}\n")
                written.add("codex")
        if "gemini" in agents:
            _note_ignored_gemini_config_dir(_gemini_config_dir())
            manifest_path, hooks_path = _write_gemini_extension(args)
            sys.stderr.write(f"Wrote Gemini CLI extension: {manifest_path.parent}\n")
            written.add("gemini")
        if "cursor" in agents:
            _write_planned("Cursor (Grok Build)", plans["cursor"])
            written.add("cursor")
        if "copilot" in agents:
            copilot_plugins = find_copilot_plugins(_copilot_config_dir())
            if copilot_plugins:
                _report_copilot_plugin(copilot_plugins, args)
            else:
                hooks_path = _write_copilot_hooks_config(args)
                sys.stderr.write(f"Wrote GitHub Copilot CLI hooks: {hooks_path}\n")
                written.add("copilot")
    except OSError as exc:
        sys.stderr.write(f"Setup failed: {exc}\n")
        return 1
    if "opencode" in agents:
        if _install_opencode(args, ("--scope", "user")) is None:
            return 1
        written.add("opencode")
    if not written:
        return 0

    sys.stderr.write(
        "\nGlobal hooks record only inside git repositories, into .agent-traces/ (which "
        "ignores itself in git) in the agent's working directory: an agent started in a "
        "subdirectory records there, not at the repository root. Where a repository has its own "
        "agent-strace hooks for an agent, the global copy for that agent steps aside.\n"
        "Turn them off for one repository with: agent-strace setup --disable-here\n"
        "See what records where with:           agent-strace setup --verify --global\n"
    )
    if "codex" in written:
        _report_codex_hooks(codex_needing_trust)
    if "cursor" in written:
        sys.stderr.write(
            "Grok Build's terminal UI (grok) skips Cursor hooks unless cursor_hook_entries = true "
            "is under [features] in ~/.grok/config.toml.\n"
        )
    if cli in ("cursor", "claude", "all"):
        _note_grok_build_double_hooks(cli)
    sys.stderr.write("Replay with: agent-strace replay\n")
    return 0


def _verify_global_scope(cli: str) -> int:
    """Report which agent-strace hooks record in the current directory (setup --verify --global)."""
    from . import opencode_setup
    from .global_scope import claude_plugin_keys
    from .global_setup import AgentSources, scope_report

    def json_files(directory: Path) -> tuple[Path, ...]:
        try:
            return tuple(sorted(directory.glob("*.json")))
        except OSError:
            return ()

    claude_settings = _claude_config_dir() / "settings.json"
    claude_managed = _claude_managed_settings_dir()
    sources = {
        "claude": AgentSources(
            "claude", "Claude Code", (claude_settings,),
            tuple(claude_plugin_keys(_read_json_or_none(claude_settings))),
            (claude_managed / "managed-settings.json", *json_files(claude_managed / "managed-settings.d")),
        ),
        "codex": AgentSources(
            "codex", "OpenAI Codex", (_codex_config_dir() / "hooks.json",),
            tuple(plugin.key for plugin in find_codex_plugins(_codex_config_dir())),
        ),
        "gemini": AgentSources(
            "gemini", "Gemini CLI",
            (_gemini_config_dir() / "extensions" / "agent-strace" / "hooks" / "hooks.json",
             _gemini_config_dir() / "settings.json"),
        ),
        "cursor": AgentSources("cursor", "Cursor", (_user_cursor_hooks_path(),)),
        "copilot": AgentSources(
            "copilot", "GitHub Copilot CLI", json_files(_copilot_config_dir() / "hooks"),
            tuple(str(path) for path in find_copilot_plugins(_copilot_config_dir())),
            json_files(_copilot_policy_dir()),
        ),
        "opencode": AgentSources("opencode", "OpenCode", (opencode_setup.plugin_path(),)),
    }
    agents = [sources[name] for name in (GLOBAL_AGENTS if cli == "all" else (cli,))]
    status = scope_report(Path.cwd(), agents, sys.stdout, sys.stderr)
    project, home = Path.cwd(), Path.home()
    if (
        {"claude", "cursor"} & {agent.provider for agent in agents}
        and grok_build_claude_hook_files(project, home)
        and grok_build_cursor_hook_files(project, home)
    ):
        _note_grok_build_double_hooks("claude")
    return status


def cmd_setup(args: argparse.Namespace) -> int | None:
    """Generate hooks configuration, or verify Codex or Claude Code setup read-only."""
    cli = _setup_cli(args)
    verify = getattr(args, "verify", False)
    live = getattr(args, "live", False)
    global_config = getattr(args, "global_config", False)
    git_trailer = getattr(args, "git_trailer", False)
    requested_session = getattr(args, "session", None)
    if live and not verify:
        sys.stderr.write("setup --live requires --verify.\n")
        return 2
    if requested_session and not live:
        sys.stderr.write("setup --session requires --verify --live.\n")
        return 2
    if getattr(args, "executable", None) and not getattr(args, "managed", False):
        sys.stderr.write("setup --executable requires --managed.\n")
        return 2
    if git_trailer:
        others = [
            name for name, given in (
                ("--global", global_config),
                ("--managed", getattr(args, "managed", False)),
                ("--disable-here", getattr(args, "disable_here", False)),
                ("--enable-here", getattr(args, "enable_here", False)),
                ("--live", live),
                ("--cli", getattr(args, "cli", None) is not None),
                ("--redact", getattr(args, "redact", False)),
                ("--no-redact", getattr(args, "no_redact", False)),
                ("--code-state", getattr(args, "code_state", False)),
            ) if given
        ]
        if others:
            sys.stderr.write(f"setup --git-trailer cannot be combined with {', '.join(others)}.\n")
            return 2
        from .git_trailer import (
            GitTrailerError,
            format_git_trailer_status,
            install_git_trailer_hook,
            verify_git_trailer_hook,
        )

        if verify:
            status = verify_git_trailer_hook(Path.cwd())
            sys.stdout.write(f"git trailer: {format_git_trailer_status(status)}\n")
            return 0 if status.installed else 1
        try:
            result = install_git_trailer_hook(Path.cwd())
        except (GitTrailerError, OSError) as exc:
            sys.stderr.write(f"setup --git-trailer failed: {exc}\n")
            return 1
        if result.unchanged:
            sys.stdout.write(f"Git trailer hook already installed: {result.hook_path}\n")
        elif result.created:
            sys.stdout.write(f"Installed git trailer hook: {result.hook_path}\n")
        else:
            sys.stdout.write(f"Updated git trailer hook: {result.hook_path}\n")
        if result.chained_path is not None:
            sys.stdout.write(f"Chained existing hook: {result.chained_path}\n")
        if result.hooks_path_configured:
            sys.stdout.write(f"core.hooksPath: {result.hooks_path_configured}\n")
        return 0
    here = getattr(args, "disable_here", False) or getattr(args, "enable_here", False)
    if here:
        flag = "--disable-here" if getattr(args, "disable_here", False) else "--enable-here"
        others = [
            name for name, given in (
                ("--global", global_config),
                ("--cli", getattr(args, "cli", None)),
                ("--verify", verify),
                ("--managed", getattr(args, "managed", False)),
                # They change the hooks setup writes, and this writes none.
                ("--redact", getattr(args, "redact", False)),
                ("--no-redact", getattr(args, "no_redact", False)),
                (CODE_STATE_FLAG, getattr(args, "code_state", False)),
            ) if given
        ]
        if others:
            sys.stderr.write(f"setup {flag} cannot be combined with {', '.join(others)}.\n")
            return 2
        return _setup_here(getattr(args, "enable_here", False))
    if global_config:
        if getattr(args, "managed", False):
            sys.stderr.write(
                "setup --global writes your user-level hooks; --managed writes machine policy. "
                "Use one.\n"
            )
            return 2
        if cli == "copilot-cloud":
            sys.stderr.write(
                "setup --global writes user-level hooks; --cli copilot-cloud writes files into "
                "this repository. Run them separately.\n"
            )
            return 2
        if verify:
            if live:
                sys.stderr.write(
                    "setup --verify --global reports where hooks record and cannot be combined "
                    "with --live.\n"
                )
                return 2
            return _verify_global_scope(cli)
        return _setup_global(args, cli)
    if getattr(args, "managed", False):
        return _setup_managed(args, cli, verify, live)
    if verify:
        if cli == "claude":
            return _verify_claude_setup(args)
        if cli != "codex":
            sys.stderr.write(
                "Setup verification supports only --cli codex or --cli claude, one provider per run.\n"
            )
            return 2
        config_dir = _codex_config_dir()
        problem = _codex_dir_problem(config_dir)
        if problem:
            sys.stderr.write(f"{_label(sys.stderr, 'Setup verification failed:', 'red')} {problem}\n")
            return 1
        hooks_path = config_dir / "hooks.json"
        config_path = config_dir / "config.toml"
        plugins = find_codex_plugins(config_dir)
        details: dict = {}
        warnings: list[str] = []
        ok, messages = verify_codex_setup(
            hooks_path,
            _codex_hooks_config(args),
            __version__,
            config_path=config_path,
            details=details,
            plugins=plugins,
            warnings=warnings,
        )
        for warning in warnings:
            sys.stderr.write(f"{_label(sys.stderr, 'Warning:', 'yellow')} {warning}\n")
        plugin_files = ", ".join(str(path) for path in plugins[0].hooks_files) if plugins else ""
        if ok:
            from .git_trailer import format_git_trailer_status, verify_git_trailer_hook

            trailer_summary = format_git_trailer_status(verify_git_trailer_hook(Path.cwd()))
            if plugins:
                checked = f"plugin:     {plugins[0].key} ({plugins[0].root})\nhooks:      {plugin_files}"
            else:
                checked = f"hooks:      {hooks_path}"
            sys.stdout.write(
                f"{_label(sys.stdout, 'Codex static hook setup verified.', 'green')}\n"
                f"{checked}\n"
                f"config:     {config_path} ({details['hooks_feature']})\n"
                f"executable: {details['executable']} ({details['version']})\n"
                f"git trailer: {trailer_summary}\n"
                "Not checked: Codex profiles, -c overrides, and project, system, "
                "or managed config layers.\n"
            )
            _report_codex_trust(details, sys.stdout, plugin=bool(plugins), live=live)
            if live:
                return _verify_live_capture(args, "codex")
            sys.stdout.write(
                "Live capture: not checked. Static setup does not prove that Codex recorded a session.\n"
                "Finish a new session here, then run agent-strace setup --cli codex --verify --live\n"
            )
            return 0
        if plugins:
            sys.stderr.write(
                f"Checked the hooks of the agent-trace Codex plugin {plugins[0].key}: {plugin_files}\n"
            )
        failed = _label(sys.stderr, "Setup verification failed:", "red")
        for message in messages:
            sys.stderr.write(f"{failed} {message}\n")
        if "event_count" in details:
            _report_codex_trust(details, sys.stderr, plugin=bool(plugins), live=live)
        if details.get("missing_events"):
            if plugins:
                key = plugins[0].key
                sys.stderr.write(
                    "Update the plugin to add the missing hooks. For a git marketplace, run "
                    f"`codex plugin marketplace upgrade {key.rpartition('@')[2]}`. For a local "
                    f"marketplace, update its checkout, then run `codex plugin add {key}`. "
                    "For an install made with npx codex-marketplace, run its add command again.\n"
                    f"{_CODEX_PLUGIN_GUIDANCE}"
                )
            else:
                sys.stderr.write(
                    "Save any custom hooks first. Setup replaces hooks.json.\n"
                    "Run agent-strace setup --cli codex to add the missing hooks. "
                    "Keep your original options, including --global if used.\n"
                    f"{CODEX_CAPTURE_GUIDANCE}\n"
                )
        elif any(message.startswith("Missing Codex hooks config:") for message in messages):
            sys.stderr.write(f"{CODEX_CAPTURE_GUIDANCE}\n")
        return 1

    if cli == "copilot-cloud":
        return _setup_copilot_cloud(args)
    if cli == "opencode":
        return _setup_opencode(args)

    configs: list[tuple[str, str, dict]] = []
    codex_needing_trust: list[str] | None = None
    codex_plugins: list[CodexPlugin] = []
    if cli in ("claude", "all"):
        configs.append(("Claude Code", _claude_settings_target(), _claude_hooks_config(args)))
    if cli in ("codex", "all"):
        problem = _codex_dir_problem(_codex_config_dir())
        if problem:
            sys.stderr.write(f"{_label(sys.stderr, 'Setup failed:', 'red')} {problem}\n")
            return 1
        codex_plugins = find_codex_plugins(_codex_config_dir())
        if codex_plugins:
            _report_codex_plugin(codex_plugins, args)
    cursor_plan = None
    if cli in ("cursor", "all"):
        from .global_setup import SetupError

        # Plan before any write, so a file that cannot be merged stops setup
        # with nothing changed.
        try:
            cursor_plan = _plan_cursor_hooks(args)
        except SetupError as exc:
            sys.stderr.write(
                f"{_label(sys.stderr, 'Setup failed:', 'red')} {exc}\nNothing was written.\n"
            )
            return 1
    if cli in ("codex", "all") and not codex_plugins:
        previous_path = _codex_config_dir() / "hooks.json"
        if previous_path.exists():
            codex_needing_trust = _codex_hooks_needing_trust(
                _read_json_or_none(previous_path), _codex_hooks_config(args)
            )
        hooks_path, backup_path, backup_created = _write_codex_hooks_config(args)
        if backup_created:
            sys.stderr.write(
                f"Backed up existing OpenAI Codex hooks config: {backup_path}\n"
            )
        elif backup_path is not None:
            sys.stderr.write(
                f"Preserved existing OpenAI Codex hooks backup (not overwritten): {backup_path}\n"
            )
        else:
            sys.stderr.write(
                f"No existing OpenAI Codex hooks config to back up at {hooks_path}\n"
            )
        sys.stderr.write(f"Wrote OpenAI Codex hooks config: {hooks_path}\n")
        configs.append(("OpenAI Codex", str(hooks_path), _codex_hooks_config(args)))
    if cli in ("gemini", "all"):
        _note_ignored_gemini_config_dir(_gemini_config_dir())
        manifest_path, hooks_path = _write_gemini_extension(args)
        sys.stderr.write(
            f"Wrote Gemini CLI extension manifest: {manifest_path}\n"
            f"Wrote Gemini CLI hooks config: {hooks_path}\n"
        )
    if cursor_plan is not None:
        _write_planned("Cursor (Grok Build)", cursor_plan, "hooks config")
    copilot_plugins: list[Path] = []
    if cli in ("copilot", "all"):
        copilot_plugins = find_copilot_plugins(_copilot_config_dir())
        if copilot_plugins:
            _report_copilot_plugin(copilot_plugins, args)
        else:
            hooks_path = _write_copilot_hooks_config(args)
            sys.stderr.write(f"Wrote GitHub Copilot hooks config: {hooks_path}\n")

    for idx, (name, path, config) in enumerate(configs):
        if idx:
            sys.stdout.write("\n")
        if name == "OpenAI Codex":
            sys.stderr.write(f"Installed {name} hooks at {path}; JSON:\n\n")
        else:
            sys.stderr.write(f"Add this to {path} for {name}:\n\n")
        sys.stdout.write(json.dumps(config, indent=2) + "\n")

    if cli in ("codex", "all") and not codex_plugins:
        codex_hooks_path = _codex_config_dir() / "hooks.json"
        _report_codex_hooks(codex_needing_trust)
        sys.stderr.write(
            "\nCodex configuration and recovery\n"
            f"- Codex reads {codex_hooks_path} or <repo>/.codex/hooks.json. "
            f"It ignores {codex_hooks_path.parent / 'hooks' / 'hooks.json'}.\n"
            f"- In {codex_hooks_path.with_name('config.toml')}, [features].hooks = false disables hooks.\n"
        )
        if backup_path is not None and backup_path.is_file():
            sys.stderr.write(
                f"- To restore a previous backup, run cp {shlex.quote(str(backup_path))} "
                f"{shlex.quote(str(codex_hooks_path))}\n"
            )

    if cli == "gemini":
        sys.stdout.write(json.dumps(_gemini_hooks_config(args), indent=2) + "\n")
    if cli == "cursor":
        sys.stdout.write(json.dumps(_cursor_hooks_config(args), indent=2) + "\n")
    if cli == "copilot" and not copilot_plugins:
        sys.stdout.write(json.dumps(_copilot_hooks_config(args), indent=2) + "\n")

    sys.stderr.write(
        "\nThis captures hook-visible agent sessions: user prompts, assistant "
        "responses, and tool calls or edits exposed by the provider.\n"
    )
    if cli in ("cursor", "all"):
        sys.stderr.write(
            "For Cursor, MCP proxy tracing still captures MCP calls; native hooks "
            "capture only the prompt, shell, file-edit, and response events Cursor emits.\n"
            "Grok Build's terminal UI (grok) skips these hooks unless cursor_hook_entries = true "
            "is under [features] in ~/.grok/config.toml, and even then it skips "
            "afterShellExecution and afterFileEdit.\n"
        )
        if cli == "cursor":
            sys.stderr.write(
                "For grok sessions, add the hooks agent-strace setup --cli claude prints to "
                "~/.claude/settings.json. grok runs them by default, in trusted folders.\n"
            )
    if cli in ("cursor", "claude", "all"):
        _note_grok_build_double_hooks(cli)
    sys.stderr.write("Replay with: agent-strace replay\n")


JOB_SENTENCE = (
    "Before you merge an agent's pull request, see what its session did and did not prove."
)

# The commands `agent-strace --help` lists, in groups.
HELP_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Review an agent pull request", ("review", "share", "cognitive-debt")),
    ("Capture sessions", ("setup", "health", "import", "login", "logout", "push")),
    ("Look at a session", ("list", "replay", "explain", "blame")),
    ("Other", ("mcp", "telemetry", "update", "labs")),
)

# Stable commands that agent hooks, the GitHub Action, share and other tools
# call. They work as before; only `--help-all` lists them.
PLUMBING_COMMANDS: tuple[str, ...] = (
    "hook", "pr-comment", "export", "inspect", "tree", "annotate", "validate", "backfill-meta",
)

# Experimental and specialist commands. They keep their names, flags and
# output; `agent-strace labs` and `--help-all` list them.
LABS_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Capture without hooks", ("record", "record-http", "auto")),
    ("Session analysis", (
        "stats", "timeline", "diff", "why", "compare", "lint", "postmortem", "standup",
    )),
    ("Context and skills", (
        "context-score", "skills", "skills-eval", "compaction", "token-budget",
        "freshness", "config-watch", "optimize", "a2a-tree",
    )),
    ("Evaluation and fixtures", (
        "eval", "score", "baseline", "freeze", "regression", "sample", "drift", "fingerprint",
    )),
    ("Guardrails and security", (
        "watch", "approval", "audit", "audit-tools", "mcp-scan", "policy", "verify",
        "identity", "workspace",
    )),
    ("Cost and reports", (
        "cost", "budget-report", "team-report", "dashboard", "oncall", "curve", "inflation",
    )),
    ("Collector, administration and compliance", (
        "server", "auth", "rbac", "apply", "config-diff", "tenant", "retention",
        "org-report", "compliance", "compliance-report", "audit-readiness",
    )),
)

LABS_DOCS_URL = "https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/labs.md"

# Deprecated commands: name -> (replacement or None, release that removes it).
# A name is a command, or a command and one of its subcommands, such as
# "auth login". Each still parses and runs as before, and prints one line on
# stderr only.
DEPRECATED: dict[str, tuple[str | None, str]] = {
    "skills-eval": ("agent-strace skills eval", "1.0.0"),
    "standup": ("agent-strace explain", "1.0.0"),
    "curve": (None, "1.0.0"),
    "inflation": (None, "1.0.0"),
    "auth login": ("agent-strace login", "1.0.0"),
    "auth logout": ("agent-strace logout", "1.0.0"),
    "auth status": ("agent-strace login --status", "1.0.0"),
}
NO_DEPRECATION_ENV = "AGENT_STRACE_NO_DEPRECATION"


def _deprecation_line(name: str) -> str:
    replacement, removed_in = DEPRECATED[name]
    line = f"agent-strace: {name} is deprecated and will be removed in {removed_in}"
    return f"{line}; use {replacement}" if replacement else line


def _warn_if_deprecated(raw_argv: list[str], command: str) -> None:
    """Print the deprecation line when the user typed a deprecated command.

    ``skills eval`` is routed to ``skills-eval``, so the check uses the name
    in the raw arguments, not the parsed command. A deprecated subcommand,
    such as ``auth login``, is the command and the word after it.
    """
    if os.environ.get(NO_DEPRECATION_ENV, "") == "1":
        return
    index = _command_index(raw_argv)
    if index >= len(raw_argv) or raw_argv[index] != command:
        return
    for name in (" ".join(raw_argv[index:index + 2]), command):
        if name in DEPRECATED:
            sys.stderr.write(_deprecation_line(name) + "\n")
            return


_HELP_EPILOG = (
    "Run 'agent-strace <command> -h' for a command's options.\n"
    "Run 'agent-strace labs' for experimental and specialist commands,\n"
    "or 'agent-strace --help-all' for every command."
)


class _RootHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Root help formatter: the description carries the grouped command list,
    so the subcommand action lists no choices of its own."""

    def _iter_indented_subactions(self, action):
        if isinstance(action, argparse._SubParsersAction):
            return
        yield from super()._iter_indented_subactions(action)


# A command or positional name, at the indent help lists them at.
_HELP_NAME = re.compile(r"^( {2}| {4})([a-z][a-z0-9_-]*)(?= {2}|$)")
# An option's flags and metavar, before the two spaces that start its help.
_HELP_OPTION = re.compile(r"^( {2})(-\S.*?)(?= {2}|$)")


def _colour_help(text: str, style: Style) -> str:
    """Colour the headings, command names and options of help *text*.

    Returns *text* unchanged when *style* has colour off.
    """
    if not style.enabled:
        return text
    lines = []
    for line in text.split("\n"):
        if line.startswith("usage: "):
            line = style.bold("usage:") + line[len("usage:"):]
        elif line and not line[0].isspace() and line.endswith(":"):
            line = style.paint(line, "bold", "yellow")
        elif match := _HELP_OPTION.match(line):
            line = match.group(1) + style.cyan(match.group(2)) + line[match.end():]
        elif match := _HELP_NAME.match(line):
            line = match.group(1) + style.green(match.group(2)) + line[match.end():]
        lines.append(line)
    return "\n".join(lines)


class _Parser(argparse.ArgumentParser):
    """An ArgumentParser whose printed help is coloured on a terminal.

    Colour follows style.py's rules on every Python version. Python 3.14's
    own help colour is turned off, so 3.10 to 3.14 look the same.
    ``format_help()`` stays plain text. Subparsers use this class too.
    """

    def __init__(self, *args, **kwargs):
        if sys.version_info >= (3, 14):
            kwargs.setdefault("color", False)
        super().__init__(*args, **kwargs)

    def print_help(self, file=None):
        file = sys.stdout if file is None else file
        self._print_message(_colour_help(self.format_help(), style_for(file)), file)


def _command_summaries(parser: argparse.ArgumentParser) -> dict[str, str]:
    """Map each top-level command to its one-line help."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return {
                choice.dest: (choice.help or "").replace("%%", "%")
                for choice in action._choices_actions
            }
    return {}


def _subcommand_parsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    """Map each subcommand of *parser* to its parser."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _deprecated_commands(parser: argparse.ArgumentParser) -> set[str]:
    """Return the commands help marks (deprecated).

    A command is marked when it is deprecated, or when each of its
    subcommands is. A command with one deprecated subcommand of two is not.
    """
    marked = set()
    for name, command in _subcommand_parsers(parser).items():
        subcommands = _subcommand_parsers(command)
        if name in DEPRECATED or (
            subcommands and all(f"{name} {sub}" in DEPRECATED for sub in subcommands)
        ):
            marked.add(name)
    return marked


def _format_command_groups(
    groups: tuple[tuple[str, tuple[str, ...]], ...],
    summaries: dict[str, str],
    deprecated: set[str],
) -> str:
    import textwrap

    names = [name for _, members in groups for name in members]
    column = max(len(name) for name in names) + 4
    width = max(min(shutil.get_terminal_size().columns - 2, 100), column + 30)
    lines: list[str] = []
    for title, members in groups:
        if lines:
            lines.append("")
        lines.append(f"{title}:")
        for name in members:
            indent = f"  {name}".ljust(column)
            summary = summaries.get(name, "")
            if name in deprecated:
                summary = f"{summary} (deprecated)".lstrip()
            lines.append(textwrap.fill(
                summary,
                width=width,
                initial_indent=indent,
                subsequent_indent=" " * column,
            ) or indent.rstrip())
    return "\n".join(lines)


def _help_groups(include_all: bool) -> tuple[tuple[str, tuple[str, ...]], ...]:
    if not include_all:
        return HELP_GROUPS
    return (
        *HELP_GROUPS,
        ("Plumbing that hooks, the GitHub Action and share rely on", PLUMBING_COMMANDS),
        *((f"Labs: {title}", members) for title, members in LABS_GROUPS),
    )


def _root_description(parser: argparse.ArgumentParser, include_all: bool = False) -> str:
    return JOB_SENTENCE + "\n\n" + _format_command_groups(
        _help_groups(include_all), _command_summaries(parser), _deprecated_commands(parser),
    )


class _HelpAllAction(argparse.Action):
    """``--help-all``: print the root help with every command, then exit."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS,
                 help=None):
        super().__init__(option_strings=option_strings, dest=dest, default=default,
                         nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        parser.description = _root_description(parser, include_all=True)
        parser.print_help()
        parser.exit()


def cmd_labs(args: argparse.Namespace) -> int:
    """List the labs commands by group."""
    parser = build_parser()
    summaries = _command_summaries(parser)
    print("Experimental and specialist commands. Each works as before, with the same")
    print("flags and output, but is left out of 'agent-strace --help'.")
    print(f"Docs: {LABS_DOCS_URL}")
    print()
    print(_colour_help(
        _format_command_groups(LABS_GROUPS, summaries, _deprecated_commands(parser)),
        style_for(sys.stdout),
    ))
    print()
    print("Run 'agent-strace <command> -h' for a command's options.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="agent-strace",
        description=JOB_SENTENCE,
        epilog=_HELP_EPILOG,
        formatter_class=_RootHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"agent-strace {__version__}")
    parser.add_argument(
        "--help-all",
        action=_HelpAllAction,
        help="show help that lists every command, including plumbing and labs, and exit",
    )
    parser.add_argument(
        "--trace-dir",
        default=default_trace_dir(),
        help=(
            "trace store directory to read and write "
            "(default: $AGENT_TRACE_DIR if set and non-empty, else .agent-traces)"
        ),
    )

    sub = parser.add_subparsers(
        dest="command",
        metavar="<command>",
        help="a command listed above, from 'agent-strace labs', or from --help-all",
    )

    # record
    p_record = sub.add_parser("record", help="record an MCP server session (stdio)")
    p_record.add_argument("--name", "-n", help="name for this agent/session")
    record_redaction = p_record.add_mutually_exclusive_group()
    record_redaction.add_argument(
        "--redact",
        action="store_true",
        help="redact secrets from trace data (default)",
    )
    record_redaction.add_argument(
        "--no-redact",
        action="store_true",
        help="disable automatic secret redaction",
    )
    p_record.add_argument("--verbose", "-v", action="store_true", help="print events to stderr during recording")
    p_record.add_argument("--quiet", "-q", action="store_true", help="suppress all output except errors")
    p_record.add_argument("--parent", metavar="SESSION",
                          help="parent session ID for subagent correlation")
    p_record.add_argument("server_cmd", nargs=argparse.REMAINDER, help="MCP server command to run")

    # record-http
    p_record_http = sub.add_parser("record-http", help="record a remote MCP server session (HTTP/SSE)")
    p_record_http.add_argument("--url", "-u", required=True, help="remote MCP server URL")
    p_record_http.add_argument("--port", "-p", type=int, default=5100, help="local proxy port (default: 5100)")
    p_record_http.add_argument("--name", "-n", help="name for this agent/session")
    record_http_redaction = p_record_http.add_mutually_exclusive_group()
    record_http_redaction.add_argument(
        "--redact",
        action="store_true",
        help="redact secrets from trace data (default)",
    )
    record_http_redaction.add_argument(
        "--no-redact",
        action="store_true",
        help="disable automatic secret redaction",
    )
    p_record_http.add_argument("--verbose", "-v", action="store_true", help="print events to stderr during recording")
    p_record_http.add_argument("--quiet", "-q", action="store_true", help="suppress all output except errors")
    p_record_http.add_argument("--parent", metavar="SESSION",
                               help="parent session ID for subagent correlation")
    p_record_http.add_argument(
        "--ca-file", metavar="FILE",
        help="custom CA bundle for an HTTPS upstream; replaces the system CA store",
    )
    p_record_http.add_argument(
        "--allow-host",
        metavar="NAME",
        dest="allow_host",
        action="append",
        type=allowed_host_name,
        default=None,
        help=(
            "also accept requests whose Host is NAME, on any port, and "
            "requests from pages on NAME (repeatable). Use it for a client "
            "that connects by another name, such as host.docker.internal or "
            "a tunnel. Exact match, no wildcards"
        ),
    )
    p_record_http.add_argument(
        "--max-body-bytes",
        metavar="N",
        dest="max_body_bytes",
        type=max_body_bytes,
        default=DEFAULT_MAX_BODY_BYTES,
        help=(
            "answer 413, without reading it, to a POST body over N bytes "
            f"(default: {DEFAULT_MAX_BODY_BYTES}, which is 16 MiB)"
        ),
    )

    # replay
    p_replay = sub.add_parser("replay", help="replay a recorded session")
    p_replay.add_argument("session_id", nargs="?", help="session ID (default: latest)")
    p_replay.add_argument("--filter", "-f", help="comma-separated event types to show")
    p_replay.add_argument("--speed", "-s", type=float, default=None,
                          help="speed multiplier for --live (default: 1, the recorded pace; 0 = no pauses)")
    p_replay.add_argument("--live", "-l", action="store_true",
                          help="pause between events for the recorded time, divided by --speed")
    p_replay.add_argument("--limit", "-n", type=int, default=None, metavar="N",
                          help="cap output at N events (default: all); useful for quick inspection of large sessions")
    p_replay.add_argument("--format", choices=["terminal", "html"], default="terminal",
                          help="output format: terminal timeline or self-contained HTML viewer (default: terminal)")
    p_replay.add_argument("--diff", metavar="SESSION_B",
                         help="generate side-by-side HTML diff against SESSION_B")
    p_replay.add_argument("--output", "-o", default="",
                          help="output file path for --format html "
                               "(default: session-<first 12 characters of the ID>.html)")
    p_replay.add_argument("--expand-subagents", action="store_true",
                          help="inline subagent sessions under their parent tool_call")
    p_replay.add_argument("--tree", action="store_true",
                          help="show session hierarchy tree without full event replay")

    # tree
    p_tree = sub.add_parser("tree", help="show a parent/child session hierarchy")
    p_tree.add_argument("session_id", nargs="?", help="root session ID or prefix (default: latest)")
    p_tree.add_argument("--format", choices=["text", "json"], default="text",
                        help="output format (default: text)")

    # list
    p_list = sub.add_parser("list", help="list all recorded sessions")
    p_list.add_argument("--tenant", metavar="ID", help="show only sessions for this tenant")
    p_list.add_argument("--ticket", metavar="ID", help="show only sessions that name this ticket")

    # inspect
    p_inspect = sub.add_parser("inspect", help="inspect a session as raw JSON")
    p_inspect.add_argument("session_id", help="session ID or prefix")
    p_inspect.add_argument("--event", metavar="ID", help="show just this exact event as raw JSON (may contain sensitive text)")

    # export
    p_export = sub.add_parser("export", help="export a session")
    p_export.add_argument("session_id", nargs="?", help="session ID or prefix")
    p_export.add_argument("--format", choices=["json", "csv", "ndjson", "otlp", "otlp-genai", "temporal", "eu-ai-act",
                                               "ocsf", "aw-session", "autofa", "atif", "task", "changes",
                                               "changes-csv"],
                          default="json",
                          help="output format (temporal preserves an upstream activity parent span; ocsf "
                               "writes commands, file changes and tool calls as OCSF 1.10.0 JSON lines "
                               "for a SIEM; aw-session "
                               "writes a gh-aw Unified Agent Session file for gh aw graders run; autofa, "
                               "experimental, writes one row of NVIDIA AutoFA's trajectory JSONL; atif "
                               "writes an ATIF v2.0 trajectories document, .atif.jsonl; task writes a "
                               "task to run again, with its base commit, reference patch and tests; "
                               "changes lists every change merged to the default branch from --since to "
                               "--until with its evidence, as JSON lines, and changes-csv as CSV)")
    p_export.add_argument("--label", choices=["pass", "fail"], default=None,
                          help="with --format autofa: the session's outcome, written as is_correct and "
                               "reward (pass is true and 1.0, fail is false and 0.0); without it AutoFA "
                               "treats the outcome as unknown")
    p_export.add_argument("--label-from", dest="label_from", choices=["review"], default=None,
                          help="with --format autofa: derive the outcome from the deterministic review "
                               "findings (Validation present at medium or high confidence is pass, missing "
                               "or partial is fail, inconclusive leaves the outcome unknown with the reason "
                               "recorded); a pass means the session's evidence held up, not that the code "
                               "is right; checks go to a side file keyed by problem_id because AutoFA "
                               "drops unknown row fields; cannot be combined with --label")
    p_export.add_argument("--commits", default="", metavar="RANGE",
                          help="with --format task: the revision range whose diff is the reference patch, "
                               "such as origin/main..HEAD, read in the current directory's clone (required)")
    p_export.add_argument("--split", action="store_true",
                          help="with --format task: write what the agent may see to --output, and the "
                               "reference patch and tests to a .grading.jsonl file next to it")
    p_export.add_argument("--include-prompt", dest="include_prompt", action="store_true",
                          help="with --format task: add the first prompt as the problem statement; without "
                               "it the field is empty, because a prompt can hold private text")
    p_export.add_argument("--change-records", dest="change_records", default=None, metavar="DIR",
                          help="with --format changes or changes-csv: read the change records that review --change-record "
                               "wrote, from the .json files in DIR and below it")
    p_export.add_argument("--sample", type=int, default=None, metavar="N",
                          help="with --format changes or changes-csv: mark N pull requests drawn at random and spread over "
                               "the period; the same pull requests and seed give the same sample")
    p_export.add_argument("--seed", default=None, metavar="S",
                          help="with --sample: the seed of the draw (default: a random one, written to the header)")
    p_export.add_argument("--endpoint",
                          help="OTLP/HTTP collector base URL for --format otlp, otlp-genai or temporal; "
                               "spans are POSTed to its /v1/traces path (e.g. http://localhost:4318)")
    p_export.add_argument("--header", action="append",
                          help="HTTP header sent with --endpoint, as 'NAME: VALUE' "
                               "(e.g. 'x-honeycomb-team: KEY'); repeat for more headers")
    p_export.add_argument("--protocol", metavar="{http/json,http/protobuf}",
                          help="OTLP/HTTP encoding for --endpoint (default: "
                               "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL, then OTEL_EXPORTER_OTLP_PROTOCOL, "
                               "then http/json); Phoenix needs http/protobuf. --output files are "
                               "always JSON")
    p_export.add_argument("--agent-id", dest="agent_id", metavar="ID",
                          help="send gen_ai.agent.id=ID on every span with --format otlp, "
                               "otlp-genai or temporal, such as a Foundry external agent's ID "
                               "(default: AGENT_STRACE_AGENT_ID; none when unset)")
    p_export.add_argument("--service-name", default="agent-trace", help="OTel service name (default: agent-trace)")
    # Langfuse / OTLP metrics flags
    p_export.add_argument("--scores", action="store_true",
                          help="include eval scores in export")
    p_export.add_argument("--metrics", action="store_true",
                          help="export behavioral metrics as OTLP gauges")
    p_export.add_argument("--backend", choices=["langfuse", "otlp"],
                          help="export backend: langfuse or otlp")
    p_export.add_argument("--since", metavar="Nd",
                          help="with --scores, --metrics or --backend and no session ID: export the "
                               "sessions of the last N days, as N or Nd (e.g. 7d); with --format "
                               "eu-ai-act --all: also 12h, a date such as 2026-01-01, a time such "
                               "as 2026-01-01T12:00:00Z, or Unix seconds; a date, or a time with "
                               "no offset, is UTC; with --format changes or changes-csv: the start of the period, a "
                               "date, a time, or a duration back from now as N, Nd or Nh, where N is "
                               "days (required)")
    p_export.add_argument("--until", metavar="DATE",
                          help="with --format changes or changes-csv, the end of the period, in the same forms as "
                               "--since (default: now); with "
                               "--format eu-ai-act --all: export the sessions that started by "
                               "this time: a duration back from now such as 1d, a date such as "
                               "2026-03-31, a time such as 2026-03-31T12:00:00Z, or Unix seconds; "
                               "a date, or a time with no offset, is UTC, and a date covers that "
                               "whole UTC day")
    p_export.add_argument("--all", action="store_true",
                          help="with --format eu-ai-act: export every session in the --since and "
                               "--until window instead of one session")
    p_export.add_argument("--langfuse-public-key", dest="langfuse_public_key", metavar="KEY",
                          help="Langfuse public key (overrides LANGFUSE_PUBLIC_KEY)")
    p_export.add_argument("--langfuse-secret-key", dest="langfuse_secret_key", metavar="KEY",
                          help="Langfuse secret key (overrides LANGFUSE_SECRET_KEY)")
    p_export.add_argument("--langfuse-host", dest="langfuse_host", metavar="URL",
                          help="Langfuse host (default: https://cloud.langfuse.com)")
    p_export.add_argument("--otlp-endpoint", dest="otlp_endpoint", metavar="URL",
                          help="OTLP metrics endpoint (overrides OTEL_EXPORTER_OTLP_ENDPOINT)")
    p_export.add_argument("--otlp-headers", dest="otlp_headers", metavar="HEADERS",
                          help="OTLP headers as key=value,key=value")
    p_export.add_argument("--anonymize", action="store_true",
                          help="strip identifying information (paths, hostnames, emails, usernames) from the "
                               "export; with --format json, ocsf or atif only")
    p_export.add_argument("--anonymize-config", dest="anonymize_config", metavar="FILE",
                          help="path to custom anonymization rules YAML file")
    p_export.add_argument("--relative-tags", action="append", metavar="FILE",
                          help="use local JSON rules to number repeated identifiers within one "
                               "export (requires --anonymize with --format json)")
    p_export.add_argument("--output", "-o", default="", metavar="FILE",
                          help="write the export to FILE (json, csv, ndjson, eu-ai-act, ocsf, aw-session, autofa, atif, "
                               "task, changes and changes-csv default to stdout; "
                               "otlp, otlp-genai and temporal without --endpoint, and --anonymize, "
                               "default to a file named from the session ID)")
    p_export.add_argument("--dry-run", action="store_true",
                          help="with --anonymize: show what would be anonymized without writing output; "
                               "refused without --anonymize")
    p_export.add_argument("--include-subagents", action="store_true",
                          help="with --format otlp or otlp-genai, export the session and its subagent "
                               "sessions as one trace, each subagent under the span that spawned it")

    # stats
    p_stats = sub.add_parser("stats", help="show session statistics")
    p_stats.add_argument("session_id", nargs="?", help="session ID (default: latest)")
    p_stats.add_argument("--include-subagents", action="store_true",
                         help="roll up stats across all subagent sessions")

    # hook (called by agent CLI hooks systems)
    p_hook = sub.add_parser(
        "hook", help="handle an agent CLI hook event (internal)",
        epilog="Git invokes hook prepare-commit-msg <file> [source] [sha] after setup --git-trailer.",
    )
    p_hook.add_argument("--provider", choices=list(HOOK_PROVIDERS), default="claude",
                        help="hook provider (default: claude)")
    p_hook.add_argument(
        METADATA_ONLY_FLAG,
        dest="metadata_only",
        action="store_true",
        help="record event types, timing, IDs and tool names only; omit prompts, responses, "
             "tool input and output, errors, paths and diffs; always redact secrets",
    )
    p_hook.add_argument(
        CODE_STATE_FLAG,
        dest="code_state",
        action="store_true",
        help="with pre-tool, record the git state of the code before and after each test or check "
             "(written by setup --code-state)",
    )
    # Written by `setup --global`; the hook then applies the global-scope rules.
    p_hook.add_argument("--scope", choices=list(HOOK_SCOPES), help=argparse.SUPPRESS)
    p_hook.add_argument("event", nargs="?", help=f"hook event: {', '.join(HOOK_EVENTS)}")
    p_hook.add_argument("hook_args", nargs="*", help=argparse.SUPPRESS)

    # setup (generate agent CLI hooks config)
    p_setup = sub.add_parser("setup", help="generate agent CLI hooks configuration")
    setup_redaction = p_setup.add_mutually_exclusive_group()
    setup_redaction.add_argument(
        "--redact",
        action="store_true",
        help="enable secret redaction explicitly (default)",
    )
    setup_redaction.add_argument(
        "--no-redact",
        action="store_true",
        help="disable automatic secret redaction in generated hooks",
    )
    p_setup.add_argument(
        CODE_STATE_FLAG,
        dest="code_state",
        action="store_true",
        help="also record which code each test or check ran on: the HEAD commit, the git tree of "
             "the working files, and the path and blob ID of each changed file; runs git before "
             "and after each check, for up to 1 second each time; stays in the local trace",
    )
    p_setup.add_argument(
        "--global",
        dest="global_config",
        action="store_true",
        help="write user-level hooks for every agent (or the one --cli names) that record only "
             "inside git repositories, and step aside where a repository has its own hooks",
    )
    setup_here = p_setup.add_mutually_exclusive_group()
    setup_here.add_argument(
        "--disable-here",
        action="store_true",
        help="stop global hooks recording in this repository (sets git config "
             "agent-trace.enabled false in this clone)",
    )
    setup_here.add_argument(
        "--enable-here",
        action="store_true",
        help="undo --disable-here for this repository",
    )
    p_setup.add_argument("--cli", choices=["claude", "codex", "gemini", "cursor", "copilot", "copilot-cloud",
                                           "opencode", "all"],
                         default=None,
                         help="agent CLI to configure (default: claude, or all with --global); "
                              "copilot-cloud writes repository hooks for Copilot cloud agent, and "
                              "opencode installs an OpenCode plugin; neither is part of all "
                              "without --global")
    p_setup.add_argument("--verify", action="store_true",
                         help="verify installed hooks without changing files: Codex user or plugin "
                              "hooks, the hooks feature flag and saved user approvals, or Claude Code "
                              "settings files (requires --cli codex or --cli claude); with "
                              "--global, report which hooks record in this folder for each agent")
    p_setup.add_argument(
        "--live",
        action="store_true",
        help="with --verify, inspect recorded evidence from the selected provider; "
             "uses the newest matching session unless --session is given",
    )
    p_setup.add_argument(
        "--session",
        metavar="SESSION_ID",
        help="session ID or prefix for --verify --live",
    )
    p_setup.add_argument(
        "--managed",
        action="store_true",
        help="print machine-wide, metadata-only hooks for Copilot CLI policy or Claude Code "
             "managed settings, and the path to install them at (writes nothing); with "
             "--verify, check the installed files (requires --cli copilot or --cli claude)",
    )
    p_setup.add_argument(
        "--executable",
        metavar="PATH",
        help="with --managed, the absolute agent-strace path the hooks run "
             "(default: agent-strace on PATH)",
    )
    p_setup.add_argument(
        "--git-trailer",
        action="store_true",
        help="install an opt-in git prepare-commit-msg hook in this repository to append "
             "Agent-Strace-Session trailers for active sessions touching staged files; "
             "with --verify, check whether the hook is installed without writing",
    )

    # anonymous product telemetry controls
    p_telemetry = sub.add_parser(
        "telemetry",
        help="show, enable, or disable anonymous product telemetry",
    )
    telemetry_sub = p_telemetry.add_subparsers(dest="telemetry_command")
    telemetry_sub.add_parser("status", help="show telemetry status and collected fields")
    telemetry_sub.add_parser("enable", help="explicitly enable anonymous product telemetry")
    telemetry_sub.add_parser("disable", help="opt out and delete the anonymous installation ID")

    # update (check PyPI for a newer release and upgrade)
    p_update = sub.add_parser(
        "update",
        help="show what changed in a newer agent-strace release and upgrade to it",
        description=(
            "Ask PyPI for the latest agent-strace, show what changed since this version, "
            "and upgrade with the tool that installed it (uv tool, pipx or pip)."
        ),
    )
    p_update.add_argument(
        "--check", action="store_true",
        help="only report: exit 0 when up to date, 1 when a newer release exists, 2 on error",
    )
    p_update.add_argument("--yes", "-y", action="store_true", help="upgrade without asking")
    update_check = p_update.add_mutually_exclusive_group()
    update_check.add_argument(
        "--disable-check", action="store_true",
        help="stop other commands checking for a new version and printing a notice",
    )
    update_check.add_argument(
        "--enable-check", action="store_true",
        help="let interactive commands check PyPI once a day and print a one-line notice (default)",
    )

    # import (Claude Code, gh-aw, GitHub Copilot and Codex session logs)
    p_import = sub.add_parser(
        "import",
        help="import a Claude Code transcript, gh-aw aw_session.jsonl, GitHub Copilot "
             "events.jsonl, Codex rollout, Claude Code Action run, Amp thread export or Entire checkpoints")
    p_import.add_argument(
        "path", nargs="?",
        help="path to a Claude Code .jsonl session file, a gh-aw aw_session.jsonl, a GitHub "
             "Copilot events.jsonl, a Codex rollout-*.jsonl, a Claude Code Action "
             "execution file or the JSON `amp threads export` prints")
    p_import.add_argument(
        "--grade-firewall", action="store_true",
        help="grade an original gh-aw session locally (or - for stdin), print only "
             "aggregate token coverage and network denials, and skip import")
    p_import.add_argument(
        "--format", choices=["text", "json"], default=None,
        help="output format of the --grade-firewall report (default: text)")
    p_import.add_argument(
        "--discover", action="store_true",
        help="list available Claude Code, GitHub Copilot and Codex sessions")
    p_import.add_argument("--claude-dir", default="~/.claude", help="Claude config directory (default: ~/.claude)")
    p_import.add_argument(
        "--copilot-dir", default=None,
        help="Copilot config directory for --discover (default: $COPILOT_HOME or ~/.copilot)")
    p_import.add_argument(
        "--codex-dir", default=None,
        help="Codex home for --discover (default: $CODEX_HOME or ~/.codex)")
    p_import.add_argument(
        "--enrich", action="store_true",
        help="add a Copilot events.jsonl's token usage and missing tool outcomes to the "
             "session the hooks captured")
    p_import.add_argument(
        "--with-text", action="store_true",
        help="with --enrich, also add assistant response text (content-bearing)")
    p_import.add_argument(
        "--entire", nargs="*", default=None, metavar="CHECKPOINT_ID",
        help="import sessions from Entire checkpoints in this git clone instead: the "
             "checkpoint IDs named and those that --commits names")
    p_import.add_argument(
        "--commits", default=None, metavar="RANGE",
        help="with --entire, also import the checkpoints that Entire-Checkpoint trailers "
             "in this git revision range name, such as origin/main..HEAD")
    p_import.add_argument(
        "--claude-action", default=None, metavar="FILE",
        help="import a Claude Code GitHub Action run from its execution file "
             "(the execution_file output, claude-execution-output.json)")

    # explain
    p_explain = sub.add_parser("explain", help="explain a session in plain English")
    p_explain.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")

    # blame
    p_blame = sub.add_parser("blame", help="find the session and event that wrote a line")
    p_blame.add_argument("target", metavar="FILE:LINE",
                         help="a file in a git checkout and a line number, such as src/app.py:42")
    p_blame.add_argument("--json", action="store_true", help="print the result as JSON")

    # timeline
    p_timeline = sub.add_parser("timeline",
                                 help="structured chronological view of a session by phase")
    p_timeline.add_argument("session_id", nargs="?",
                             help="session ID or prefix (default: latest)")
    p_timeline.add_argument("--model", default="sonnet",
                             choices=["sonnet", "opus", "haiku", "gpt4", "gpt4o"],
                             help="model pricing for cost estimates (default: sonnet)")
    p_timeline.add_argument("--format", choices=["text", "json"], default="text",
                             help="output format (default: text)")

    # diff
    p_diff = sub.add_parser("diff", help="compare two sessions structurally")
    p_diff.add_argument("session_a", help="first session ID or prefix")
    p_diff.add_argument("session_b", help="second session ID or prefix")

    # why
    p_why = sub.add_parser("why", help="trace the causal chain for a specific event")
    p_why.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_why.add_argument("event_number", type=int, help="1-based event number (from replay output)")

    # cost
    p_cost = sub.add_parser("cost", help="estimate token cost for a session")
    p_cost.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_cost.add_argument("--model", default="sonnet",
                        choices=["sonnet", "opus", "haiku", "gpt4", "gpt4o"],
                        help="model pricing to use (default: sonnet)")
    p_cost.add_argument("--input-price", type=float, dest="input_price",
                        help="custom input price per 1M tokens (overrides --model)")
    p_cost.add_argument("--output-price", type=float, dest="output_price",
                        help="custom output price per 1M tokens (overrides --model)")
    p_cost.add_argument("--breakdown", choices=["provider"],
                        help="aggregate stored sessions by provider and model")
    p_cost.add_argument("--since", default="30d", metavar="DATE_OR_DURATION",
                        help="provider report start date or duration (default: 30d)")
    p_cost.add_argument("--csv", action="store_true",
                        help="export raw provider cost rows as CSV")
    p_cost.add_argument("--live-pricing", dest="live_pricing", action="store_true",
                        help="request live prices; fail safely when authoritative APIs are unavailable")
    p_cost.add_argument("--tenant", metavar="ID",
                        help="scope session lookup or aggregate cost to one tenant")

    # audit
    p_audit = sub.add_parser("audit", help="check session tool calls against a policy file")
    p_audit.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_audit.add_argument("--verify-chain", dest="verify_chain", action="store_true",
                         help="verify SHA-256 hash chain integrity before policy audit")
    # None tells a given --policy, which must name a usable file, from the
    # default .agent-scope.json, which may be missing.
    p_audit.add_argument("--policy", default=None,
                         help="path to policy file (default: .agent-scope.json); "
                              "a given file that is missing or not a JSON object exits 2")

    # verify
    p_verify = sub.add_parser("verify", help="verify session or exported trace integrity")
    p_verify.add_argument("session_id", nargs="?", help="session ID or prefix")
    p_verify.add_argument("--from-export", dest="from_export", metavar="FILE",
                          help="verify hash chain from an EU AI Act export")
    p_verify.add_argument(
        "--note", nargs="?", const="HEAD", default=None, metavar="REV",
        help=f"compare the review note in {NOTES_REF} on REV (default: HEAD) "
             "with the local sessions it names",
    )
    p_verify.add_argument("--format", choices=["text", "json"], default="text")

    # validate
    p_validate = sub.add_parser(
        "validate",
        help="validate a trace against the public schema and conformance rules",
    )
    p_validate.add_argument(
        "target",
        nargs="?",
        help="session ID, session prefix, or trace directory (default: latest)",
    )
    p_validate.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="output format (default: text)",
    )
    p_validate.add_argument(
        "--allow-active",
        action="store_true",
        help="treat missing terminal outcomes as in-flight rather than incomplete",
    )
    p_validate.add_argument(
        "--replay-baseline",
        metavar="FILE",
        help="compare tool-call behavior with an existing regression fixture",
    )
    p_validate.add_argument(
        "--corpus",
        action="store_true",
        help="validate every packaged Agent Evidence Corpus case",
    )

    # health
    p_health = sub.add_parser(
        "health",
        help="assess evidence health of a session against the capture matrix",
    )
    p_health.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_health.add_argument("--format", choices=["text", "json"], default="text")
    p_health.add_argument(
        "--tool-evidence", action="store_true",
        help="show each tool call's linked result or error and whether reply content was recorded",
    )
    add_external_arguments(p_health)

    # share
    p_share = sub.add_parser(
        "share",
        help="generate a self-contained privacy-minimized HTML evidence packet",
    )
    p_share.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_share.add_argument("--output", "-o",
                         help="output file path (default: session-<first 12 characters of the ID>.html)")
    p_share.add_argument("--stdout", action="store_true", help="write HTML to stdout instead of a file")
    p_share.add_argument("--open", action="store_true", help="open the HTML file in the browser after creation")
    p_share.add_argument(
        "--postmortem",
        action="store_true",
        help="include postmortem analysis in full-content HTML (requires --include-content)",
    )
    p_share.add_argument(
        "--include-content",
        action="store_true",
        dest="include_content",
        help="include full prompts, responses, commands, paths, tool inputs, and results",
    )
    p_share.add_argument(
        "--assignment", action="store_true",
        help="create a privacy-minimized deterministic assignment ZIP instead of ordinary HTML",
    )
    p_share.add_argument(
        "--dry-run", action="store_true", dest="dry_run",
        help="print a value-free disclosure preview (category counts only) instead of writing HTML",
    )
    p_share.add_argument(
        "--format", choices=["text", "json"], default=None,
        help="format for the --dry-run preview (default: text)",
    )

    # score (assignment bundles; separate from session eval)
    p_score = sub.add_parser(
        "score", help="review assignment bundle process telemetry against a rubric"
    )
    p_score.add_argument(
        "submission", help="assignment .zip, or a directory of direct .zip files with --compare"
    )
    p_score.add_argument("--rubric", required=True, metavar="FILE", help="strict assignment rubric YAML")
    p_score.add_argument(
        "--compare", action="store_true",
        help="rank direct lowercase .zip files in the submission directory with stable ties",
    )
    p_score.add_argument(
        "--format", choices=("text", "json"), default="text",
        help="output format (default: text)",
    )

    # pr-comment
    p_pr_comment = sub.add_parser(
        "pr-comment", help="post a session summary to the current pull request"
    )
    p_pr_comment.add_argument(
        "session_id", nargs="?", help="session ID or prefix (default: sessions attributed to this branch)"
    )
    p_pr_comment.add_argument(
        "--dry-run", action="store_true",
        help="print the comment; send no request to GitHub, GitLab or a git remote",
    )
    p_pr_comment.add_argument(
        "--platform", choices=("github", "gitlab"), default="github",
        help="review platform (default: github)",
    )
    p_pr_comment.add_argument(
        "--repo", default="", metavar="OWNER/REPO",
        help="repository or GitLab project (default: inferred from CI or git)",
    )
    p_pr_comment.add_argument(
        "--pr", type=int, metavar="NUMBER",
        help="pull/merge request number (default: inferred from CI or branch)",
    )
    p_pr_comment.add_argument(
        "--api-url", default="", metavar="URL",
        help="GitHub Enterprise or self-hosted GitLab API URL",
    )
    p_pr_comment.add_argument(
        "--share-url", default="", metavar="URL",
        help="optional replay URL; {session_id} is replaced per session",
    )
    p_pr_comment.add_argument(
        "--review", action="store_true",
        help="add the reviewability check to the comment and exit 1 when it fails the threshold",
    )
    add_review_threshold_arguments(p_pr_comment)
    add_review_disclosure_arguments(p_pr_comment)
    add_review_artifact_arguments(p_pr_comment)
    add_review_link_arguments(p_pr_comment)
    add_review_ci_arguments(p_pr_comment)
    add_review_coverage_arguments(p_pr_comment)
    add_external_arguments(p_pr_comment)
    add_note_arguments(p_pr_comment, publish=False)
    p_pr_comment.add_argument(
        "--entire", action="store_true",
        help="with --review, when no agent-trace session is linked by name, branch or the "
             "PR's changed files, review the Entire checkpoints that the --commits range's "
             "Entire-Checkpoint trailers name",
    )

    # review
    p_review = sub.add_parser(
        "review",
        help="check the reviewability evidence of the sessions linked to this branch",
    )
    p_review.add_argument(
        "session_id", nargs="*",
        help="session IDs or prefixes (default: sessions attributed to this branch)",
    )
    p_review.add_argument(
        "--format", choices=("text", "json", "markdown"), default="text",
        help="output format (default: text)",
    )
    p_review.add_argument(
        "--branch", default="", metavar="NAME",
        help="branch to link sessions by (default: from CI or git)",
    )
    p_review.add_argument(
        "--pr", metavar="URL", help="look up local actions by GitHub PR URL or OWNER/REPO#N (read only)",
    )
    p_review.add_argument(
        "--pr-store", action="append", metavar="DIR",
        help="store to search with --pr, repeat for multiple stores (replaces the default store)",
    )
    p_review.add_argument(
        "--pr-metadata", metavar="FILE", help="optional gh pr view JSON for --pr, or - for stdin",
    )
    add_review_threshold_arguments(p_review)
    add_review_disclosure_arguments(p_review)
    add_review_artifact_arguments(p_review)
    add_review_link_arguments(p_review)
    add_review_ci_arguments(p_review)
    add_review_coverage_arguments(p_review)
    add_external_arguments(p_review)
    add_note_arguments(p_review, publish=True)
    p_review.add_argument(
        "--entire", action="store_true",
        help="when no agent-trace session is linked by name, branch or the PR's changed "
             "files, review the Entire checkpoints that the --commits range's "
             "Entire-Checkpoint trailers name",
    )
    add_review_gate_arguments(p_review)
    p_review.add_argument(
        "--pr-artifact", dest="pr_artifact", action="store_true",
        help="also publish the review Markdown to the GitHub pull request's Artifacts tab, "
             "tied to the reviewed head commit (needs GITHUB_TOKEN or GH_TOKEN); a report "
             "that cannot be published is one line on stderr and never changes the exit code",
    )

    # postmortem
    p_postmortem = sub.add_parser("postmortem", help="generate a structured postmortem for a failed session")
    p_postmortem.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_postmortem.add_argument("--list", action="store_true", help="list crashed sessions")
    p_postmortem.add_argument("--stale-after", type=float, default=30.0, metavar="SECONDS",
                              help="heartbeat age before a live session is treated as crashed (default: 30)")
    p_postmortem.add_argument("--agents-md", default="AGENTS.md",
                              help="path to AGENTS.md for violation detection (default: AGENTS.md)")

    # eval
    p_eval = sub.add_parser("eval", help="score, compare, and regression-test agent sessions")
    eval_sub = p_eval.add_subparsers(dest="eval_command")

    p_eval_gate = eval_sub.add_parser("gate", help="evaluate named criteria (default)")
    p_eval_gate.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_eval_gate.add_argument("--config", default=".agent-evals.yaml",
                             help="named eval config file (default: .agent-evals.yaml)")
    p_eval_gate.add_argument("--baseline", metavar="FILE",
                             help="fail on score regressions from a saved baseline")
    p_eval_gate.add_argument("--save-baseline", dest="save_baseline", metavar="FILE",
                             help="write current named scores to a baseline JSON file")
    p_eval_gate.add_argument("--tolerance", type=float, default=0.0, metavar="N",
                             help="allowed fractional regression from baseline (default: 0)")
    p_eval_gate.add_argument("--format", choices=["table", "text", "json"], default="table",
                             help="output format (default: table)")

    p_eval_run = eval_sub.add_parser("run", help="score a session against configured scorers")
    p_eval_run.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_eval_run.add_argument("--format", choices=["table", "json"], default="table")
    p_eval_run.add_argument("--config", default=".agent-evals.yaml",
                            help="eval config file (default: .agent-evals.yaml)")

    p_eval_compare = eval_sub.add_parser("compare", help="compare two sessions across all scorers")
    p_eval_compare.add_argument("session_a", help="first session ID or prefix")
    p_eval_compare.add_argument("session_b", help="second session ID or prefix")
    p_eval_compare.add_argument("--config", default=".agent-evals.yaml")

    p_eval_ci = eval_sub.add_parser("ci", help="run evals and exit 1 if any scorer fails")
    p_eval_ci.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_eval_ci.add_argument("--config", default=".agent-evals.yaml")
    p_eval_ci.add_argument("--baseline", metavar="FILE",
                           help="compare scores against a saved baseline JSON")
    p_eval_ci.add_argument("--save-baseline", dest="save_baseline", metavar="FILE",
                           help="save current scores as a baseline and exit")
    p_eval_ci.add_argument("--tolerance", type=float, default=0.0, metavar="N",
                           help="allow up to N regression vs baseline before failing (default: 0)")
    p_eval_ci.add_argument("--github-summary", dest="github_summary", action="store_true",
                           help="write PR-comment Markdown to .agent-traces/eval-summary.md")

    p_eval_dataset = eval_sub.add_parser("dataset", help="manage eval datasets")
    dataset_sub = p_eval_dataset.add_subparsers(dest="dataset_command")
    dataset_default = ".agent-traces/datasets/default.jsonl"
    dataset_help = "dataset file (default: %(default)s)"
    p_ds_add = dataset_sub.add_parser("add", help="add a session to the dataset")
    p_ds_add.add_argument("--session", required=True, help="session ID to add")
    p_ds_add.add_argument("--label", default="", help="human-readable label")
    p_ds_add.add_argument("--dataset", default=dataset_default, help=dataset_help)
    p_ds_list = dataset_sub.add_parser("list", help="list dataset entries")
    p_ds_list.add_argument("--dataset", default=dataset_default, help=dataset_help)
    p_ds_export = dataset_sub.add_parser("export", help="export dataset to JSONL")
    p_ds_export.add_argument("--dataset", default=dataset_default, help=dataset_help)
    p_ds_auto = dataset_sub.add_parser("auto", help="auto-populate dataset from sessions by signal filter")
    p_ds_auto.add_argument("--name", default="default",
                           help="dataset name, written to datasets/NAME.jsonl in the trace "
                                "store (default: default)")
    p_ds_auto.add_argument("--dataset", default="", help="explicit dataset path (overrides --name)")
    p_ds_auto.add_argument("--filter", default="has-errors",
                           help="filter: has-errors, high-retry, cost-above:N, wide-blast, "
                                "long-duration:Ns, low-eval-score:N (default: has-errors)")
    p_ds_auto.add_argument("--since", default="7d", metavar="Nd",
                           help="look back N days (default: 7d)")
    p_ds_auto.add_argument("--label", default="", help="label for added entries")

    # watch
    p_watch = sub.add_parser("watch", help="monitor a live session with circuit breakers")
    p_watch.add_argument("session_id", nargs="?", help="session ID to watch (default: latest active)")
    p_watch.add_argument("--tenant-id", dest="tenant_id", metavar="ID",
                         help="tag this session and its events with a tenant ID; "
                              "defaults to AGENT_STRACE_TENANT_ID")
    p_watch.add_argument("--agent-pid", dest="agent_pid", type=int, metavar="PID",
                         help="agent process to pause, resume and kill; without it watch "
                              "only alerts (the process must exist at startup)")
    # Flags that a --config file can also set default to None, so cmd_watch
    # can tell a given flag (which overrides the file) from an absent one.
    p_watch.add_argument("--max-retries", type=int, help="max retries before alert (default: 5)")
    p_watch.add_argument("--max-cost", type=float,
                         help="cost limit in dollars; crossing it acts with --on-violation "
                              "(default: 10)")
    p_watch.add_argument("--max-duration", type=int,
                         help="time limit in seconds from when watch starts; crossing it "
                              "acts with --on-violation (default: 1800)")
    p_watch.add_argument("--timeout", metavar="DURATION",
                         help="wall-clock timeout before killing the agent (e.g. 30m, 2h, 90s), "
                              "counted from when watch starts; kills whatever --on-violation "
                              "says, even if the agent writes no events; needs --agent-pid; "
                              "replaces --max-duration")
    p_watch.add_argument("--budget", type=float, metavar="DOLLARS",
                         help="token-cost ceiling in dollars before killing the agent; kills "
                              "whatever --on-violation says; needs --agent-pid; replaces "
                              "--max-cost; 0 kills at any spend")
    p_watch.add_argument("--loop-threshold", type=int, metavar="N",
                         help="alert when an identical tool call repeats N times (default: 3)")
    p_watch.add_argument("--loop-window", type=int, metavar="N",
                         help="events to scan for repeated identical tool calls (default: 10)")
    p_watch.add_argument("--on-death", dest="on_death", metavar="CMD",
                         help="command to run once, after watch sends the agent SIGTERM, "
                              "and only if it sent it; {post_mortem_path} is substituted "
                              "with the post-mortem JSON path")
    p_watch.add_argument("--on-violation", choices=["terminal", "file", "kill"],
                         help="action on violation (default: terminal)")
    p_watch.add_argument("--webhook", metavar="URL",
                         help="POST each alert as JSON to this http:// or https:// URL, after "
                              "any pause or kill (no user name or password; redirects are not "
                              "followed; errors name only scheme://host[:port])")
    p_watch.add_argument("--config", metavar="FILE",
                         help="JSON watch config file; watch refuses one it cannot use, "
                              "and flags given on the command line override it")
    p_watch.add_argument("--max-context-pct", type=int, dest="max_context_pct", metavar="N",
                         help="alert when context window is this %% full, 1 to 100 (default: 90)")
    p_watch.add_argument(
        "--compaction-checkpoint", action="store_true",
        help="write a recovery checkpoint before context saturation",
    )
    p_watch.add_argument(
        "--checkpoint-at", type=float, default=0.80, metavar="RATIO",
        help="context fill ratio for compaction checkpoints (default: 0.80)",
    )
    p_watch.add_argument("--policy", metavar="POLICY_FILE",
                         help="path to scope policy file (default: .agent-scope.json); "
                              "a given file that is missing or not a JSON object exits 2")
    p_watch.add_argument("--rules", metavar="FILE_OR_BUILTINS",
                         help="JSON or YAML rules file for rule-based kill switch (nanny mode), "
                              "or comma-separated built-in rules (mcp-poisoning, loop[:N[/W]], "
                              "budget:N, timeout:D, cognitive-debt[:N], destructive); watch refuses a value "
                              "it cannot use")
    p_watch.add_argument("--dry-run", action="store_true", dest="dry_run",
                         help="evaluate rules without taking action (for testing)")
    p_watch.add_argument("--stream-otlp", dest="stream_otlp", action="store_true",
                         help="with --stream-to, send OTLP/HTTP spans instead of NDJSON; "
                              "/v1/traces is appended to the URL path unless it already "
                              "ends with it, and the query is kept")
    p_watch.add_argument("--protocol", metavar="{http/json,http/protobuf}",
                         help="OTLP/HTTP encoding for --stream-otlp (default: "
                              "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL, then OTEL_EXPORTER_OTLP_PROTOCOL, "
                              "then http/json); Phoenix needs http/protobuf")
    p_watch.add_argument("--agent-id", dest="agent_id", metavar="ID",
                         help="with --stream-otlp, send gen_ai.agent.id=ID on every span, such "
                              "as a Foundry external agent's ID (default: "
                              "AGENT_STRACE_AGENT_ID; none when unset)")
    p_watch.add_argument("--stream-to", dest="stream_to", metavar="URL",
                         help="POST events as NDJSON to this http:// or https:// URL while "
                              "watching (no user name or password; redirects are not "
                              "followed; errors name only scheme://host[:port])")
    p_watch.add_argument("--stream-batch-size", dest="stream_batch_size", type=int, default=10,
                         metavar="N",
                         help="max events per POST when streaming (default: 10)")
    p_watch.add_argument("--stream-flush-interval", dest="stream_flush_interval", type=float,
                         default=2.0, metavar="SECONDS",
                         help="max seconds between POSTs while events wait when streaming "
                              "(default: 2.0; 0 sends each event at once)")

    # cognitive-debt
    p_debt = sub.add_parser(
        "cognitive-debt",
        help="report review coverage for agent-written code",
    )
    p_debt.add_argument("--session", metavar="ID", default="",
                        help="session ID or prefix to score (default: recent sessions)")
    p_debt.add_argument("--since", default="30d", metavar="DATE",
                        help="start of reporting window, ISO date or duration (default: 30d)")
    p_debt.add_argument("--until", default="", metavar="DATE",
                        help="end of reporting window, ISO date or duration (default: now)")
    p_debt.add_argument("--by", choices=["repository", "branch", "author"],
                        default="repository",
                        help="group rows by repository or branch; author is a repository alias")
    p_debt.add_argument("--threshold", type=float, default=0.7,
                        help="label workflows above this unreviewed ratio (default: 0.7)")
    p_debt.add_argument("--format", choices=["text", "json", "badge"], default="text",
                        help="output format (default: text)")
    p_debt.add_argument("--output", "-o", default="", metavar="FILE",
                        help="atomically write output to a file")
    p_debt.add_argument("--json-output", dest="json_output", default="", metavar="FILE",
                        help="also write the JSON report, from the same run, to this file")
    p_debt.add_argument("--badge-output", dest="badge_output", default="", metavar="FILE",
                        help="also write the badge JSON, from the same run, to this file")
    p_debt.add_argument("--github-token", default="",
                        help="GitHub token for optional PR review/comment enrichment; "
                             "defaults to AGENT_STRACE_GITHUB_TOKEN")
    p_debt.add_argument("--commits", default="", metavar="RANGE",
                        help="also count the agent lines git-ai notes (refs/notes/ai) "
                             "attribute in this revision range, such as origin/main..HEAD")
    p_debt.add_argument("--agent-trace-records", dest="agent_trace_records", default="",
                        metavar="FILE",
                        help="also count the agent lines these Agent Trace (agent-trace.dev) "
                             "records attribute: JSON, a JSON array, or JSON Lines")
    p_debt.add_argument("--outcome-days", dest="outcome_days", type=int, default=0, metavar="N",
                        help="also follow each session's lines for N days after merge: "
                             "reverted, fixed, rewritten or untouched (default: 0, off)")

    # context-score
    p_context_score = sub.add_parser(
        "context-score",
        help="compare efficiency stats across AGENTS.md / CLAUDE.md versions (not an outcome score)",
        description=(
            "Compare efficiency stats (cost, tool calls, lint, scope) across AGENTS.md / CLAUDE.md "
            "versions. Not an outcome score: 50 = no change vs baseline, lower cost or fewer "
            "tool calls scores higher, and differences are not causal. For skill adoption, "
            "see 'agent-strace skills'. For controlled instruction evidence, see "
            "'agent-strace skills eval'."
        ),
    )
    p_context_score.add_argument("--file", default="",
                                 help="context file to score (default: AGENTS.md, CLAUDE.md, or GEMINI.md)")
    p_context_score.add_argument("--history", type=int, default=30,
                                 help="days of session history to analyse (default: 30)")
    p_context_score.add_argument("--compare", action="store_true",
                                 help="compare current context version against the previous version")
    p_context_score.add_argument("--min-sessions", type=int, default=5,
                                 help="minimum sessions per version before scoring (default: 5)")
    p_context_score.add_argument("--format", choices=["text", "json"], default="text",
                                 help="output format (default: text)")

    # skills
    p_skills = sub.add_parser(
        "skills",
        help="report skill availability, loads, follow signals, and post-load facts (no scores)",
        epilog=(
            "To test whether a skill or repository instruction loads and has observable follow evidence, run "
            "'agent-strace skills eval CASES_FILE'. See docs/skills-eval.md."
        ),
    )
    p_skills.add_argument("session_id", nargs="?",
                          help="session ID or prefix (default: aggregate across sessions)")
    p_skills.add_argument("--since", default="30d", metavar="DATE",
                          help="aggregate window start, ISO date or duration (default: 30d)")
    p_skills.add_argument("--workspace", default="", metavar="PATH",
                          help="repo root for skill discovery when a session has no recorded cwd "
                               "(default: current directory)")
    p_skills.add_argument("--skills-dir", action="append", default=[], dest="skills_dirs",
                          metavar="DIR", help="extra skill directory to scan (repeatable)")
    p_skills.add_argument("--min-sessions", type=int, default=5,
                          help="minimum sessions for never-loaded, user-only, and comparison output (default: 5)")
    skills_history = p_skills.add_mutually_exclusive_group()
    skills_history.add_argument("--from-claude", action="store_true",
                                help="read existing Claude Code transcripts instead of the trace store; "
                                     "writes no persistent trace store; uses a temporary directory "
                                     "deleted on exit")
    skills_history.add_argument("--from-copilot", action="store_true",
                                help="read existing GitHub Copilot CLI and app session transcripts "
                                     "instead of the trace store; same temporary handling as --from-claude")
    skills_history.add_argument("--from-codex", action="store_true",
                                help="read existing Codex rollout transcripts instead of the trace store; "
                                     "same temporary handling as --from-claude")
    p_skills.add_argument("--claude-dir", default=None, metavar="DIR",
                          help="Claude Code config directory for --from-claude "
                               "(default: $CLAUDE_CONFIG_DIR, else ~/.claude)")
    p_skills.add_argument("--copilot-dir", default=None, metavar="DIR",
                          help="Copilot config directory for --from-copilot "
                               "(default: $COPILOT_HOME, else ~/.copilot)")
    p_skills.add_argument("--codex-dir", default=None, metavar="DIR",
                          help="Codex home directory for --from-codex "
                               "(default: $CODEX_HOME, else ~/.codex)")
    p_skills.add_argument("--format", choices=["text", "json"], default="text",
                          help="output format (default: text)")

    # skills eval (routed from `skills eval` by _normalise_skills_argv)
    p_skills_eval = sub.add_parser(
        "skills-eval",
        prog="agent-strace skills eval",
        help="(experimental) same as 'skills eval': count skill loads over should/should-not trigger cases",
        description=(
            "Experimental. Run each case's prompt through a headless agent several times, "
            "capture each run with agent-strace hooks, and count the runs in which the model "
            "loaded the case's skill. Reports counts only. See docs/skills-eval.md."
        ),
    )
    p_skills_eval.add_argument("cases_file", metavar="CASES_FILE",
                               help="JSON cases with skill trigger expectations and optional instruction compliance evidence")
    eval_source = p_skills_eval.add_mutually_exclusive_group(required=True)
    eval_source.add_argument("--agent", choices=sorted(_SKILLS_EVAL_PRESETS),
                             help="run a preset headless agent command")
    eval_source.add_argument("--agent-cmd", default="", metavar="TEMPLATE",
                             help="custom agent command; placeholders: {prompt} (required), {workspace}, "
                                  "{trace_dir}, {hooks_plugin_dir}, {claude_settings}")
    eval_source.add_argument("--from-traces", default="", metavar="DIR",
                             help="score recorded runs in DIR/<case_id>/<run>/ instead of running an agent")
    p_skills_eval.add_argument("--runs", type=int, default=None,
                               help=f"runs per case without its own 'runs' (default: {_SKILLS_EVAL_DEFAULT_RUNS})")
    p_skills_eval.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                               help=f"per-run timeout (default: {_SKILLS_EVAL_DEFAULT_TIMEOUT:g})")
    p_skills_eval.add_argument("--case", action="append", default=[], dest="case_ids", metavar="ID",
                               help="run only this case id (repeatable)")
    p_skills_eval.add_argument("--workspace", default="", metavar="PATH",
                               help="with --from-traces: repo root for skill discovery when a run has no recorded cwd")
    p_skills_eval.add_argument("--skills-dir", action="append", default=[], dest="skills_dirs",
                               metavar="DIR", help="extra skill directory to scan (repeatable)")
    p_skills_eval.add_argument("--save-traces", default=None, metavar="DIR",
                               help="copy each run's trace store to DIR/<case_id>/run-<n>/ (new or empty dir)")
    p_skills_eval.add_argument("--keep-workspaces", action="store_true",
                               help="keep each run's temp workspace, traces, and agent logs")
    p_skills_eval.add_argument("--format", choices=["text", "json", "markdown"], default="text",
                               help="output format (default: text)")
    p_skills_eval.add_argument("--fail-on-miss", action="store_true",
                               help="exit 1 if any should-trigger run missed or was unscored")
    p_skills_eval.add_argument("--fail-on-false-trigger", action="store_true",
                               help="exit 1 if any should-not-trigger run loaded the skill or was unscored")

    # compaction
    p_compaction = sub.add_parser(
        "compaction", help="detect and analyse context compaction events"
    )
    p_compaction.add_argument(
        "session_id", nargs="?", help="session ID or prefix (default: latest)"
    )
    p_compaction.add_argument(
        "--diff", action="store_true", help="show constraints and decisions that survived or dropped"
    )
    p_compaction.add_argument(
        "--behavior-diff", action="store_true", help="compare behavior and lint findings around compaction"
    )
    p_compaction.add_argument(
        "--compaction-threshold", type=float, default=0.50, metavar="RATIO",
        help="minimum input-token drop ratio (default: 0.50)",
    )

    # mcp-scan
    p_mcp_scan = sub.add_parser("mcp-scan", help="scan runtime MCP tool poisoning indicators")
    p_mcp_scan.add_argument("--session", metavar="ID",
                            help="session ID or prefix to scan (default: all recent sessions)")
    p_mcp_scan.add_argument("--since", default="7d", metavar="DURATION_OR_DATE",
                            help="scan sessions since this duration/date (default: 7d)")
    p_mcp_scan.add_argument("--watch", action="store_true",
                            help="watch the latest or selected session for live MCP poisoning alerts")
    p_mcp_scan.add_argument("--patterns", metavar="FILE",
                            help="additional regex pattern file (default: ~/.agent-strace/mcp-patterns.txt)")
    p_mcp_scan.add_argument("--project-root", default=".",
                            help="project root for shadow-write detection (default: .)")
    p_mcp_scan.add_argument("--format", choices=["text", "json"], default="text",
                            help="output format (default: text)")

    # policy
    p_policy = sub.add_parser("policy", help="generate and test .agent-scope.json policies")
    policy_sub = p_policy.add_subparsers(dest="policy_command")

    p_policy_generate = policy_sub.add_parser(
        "generate", help="suggest a policy from observed traces"
    )
    p_policy_generate.add_argument(
        "session_ids", nargs="*", help="session IDs to analyse (default: all)"
    )
    p_policy_generate.add_argument(
        "--output", "-o", default=".agent-scope.json",
        help="output path (default: .agent-scope.json)",
    )
    p_policy_generate.add_argument(
        "--dry-run", action="store_true", help="print policy without writing"
    )

    p_policy_backtest = policy_sub.add_parser(
        "backtest", help="simulate a policy against historical sessions"
    )
    p_policy_backtest.add_argument(
        "--policy", default=None,
        help="policy file (default: .agent-scope.json); "
             "a given file that is missing or not a JSON object exits 2",
    )
    p_policy_backtest.add_argument(
        "--days", type=int, default=30, help="history window in days (default: 30)"
    )
    p_policy_backtest.add_argument(
        "--show-sessions", action="store_true", help="list sessions the policy would block"
    )
    p_policy_backtest.add_argument(
        "--format", choices=("text", "json"), default="text",
        help="output format (default: text)",
    )

    p_policy_diff = policy_sub.add_parser(
        "diff", help="compare two policies against the same session history"
    )
    p_policy_diff.add_argument("old_policy", help="current policy file")
    p_policy_diff.add_argument("new_policy", help="proposed policy file")
    p_policy_diff.add_argument(
        "--days", type=int, default=30, help="history window in days (default: 30)"
    )
    p_policy_diff.add_argument(
        "--format", choices=("text", "json"), default="text",
        help="output format (default: text)",
    )

    p_policy_coverage = policy_sub.add_parser(
        "coverage", help="measure explicit-rule coverage over historical sessions"
    )
    p_policy_coverage.add_argument(
        "--policy", default=None,
        help="policy file (default: .agent-scope.json); "
             "a given file that is missing or not a JSON object exits 2",
    )
    p_policy_coverage.add_argument(
        "--days", type=int, default=30, help="history window in days (default: 30)"
    )
    p_policy_coverage.add_argument(
        "--show-uncovered", action="store_true", help="list tool calls with no explicit rule"
    )
    p_policy_coverage.add_argument(
        "--format", choices=("text", "json"), default="text",
        help="output format (default: text)",
    )

    # dashboard
    p_dash = sub.add_parser("dashboard", help="aggregate view across sessions")
    p_dash.add_argument("--limit", type=int, default=50, help="max sessions to show (default: 50)")
    p_dash.add_argument("--agent", default="", help="filter by agent name")
    p_dash.add_argument("--output", "-o", help="write HTML dashboard to this file")
    p_dash.add_argument("--trend", action="store_true",
                        help="show quality and behavioral metrics over time")
    p_dash.add_argument("--since", metavar="Nd",
                        help="limit trend to sessions from the last N days (e.g. 30d)")
    p_dash.add_argument("--html", metavar="FILE",
                        help="write self-contained HTML trend report to FILE")
    dash_sub = p_dash.add_subparsers(dest="dash_command")
    p_dash_ann = dash_sub.add_parser("annotate", help="add a timeline annotation")
    p_dash_ann.add_argument("--date", required=True, help="date in YYYY-MM-DD format")
    p_dash_ann.add_argument("--note", required=True, help="annotation text")

    # annotate
    p_ann = sub.add_parser("annotate", help="attach notes, labels, and bookmarks to trace events")
    p_ann.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_ann.add_argument("--event", help="event ID to annotate")
    p_ann.add_argument("--at", help="time offset to annotate (e.g. 2m14s)")
    p_ann.add_argument("--note", help="text note to attach")
    p_ann.add_argument("--label", help="label chip (e.g. root-cause, decision, retry)")
    p_ann.add_argument("--author", help="author name or email")
    p_ann.add_argument(
        "--shareable",
        action="store_true",
        help="allow this annotation to appear in privacy-minimized share packets",
    )
    p_ann.add_argument("--list", action="store_true", help="list all annotations for the session")
    p_ann.add_argument("--delete", metavar="ANNOTATION_ID", help="delete an annotation by ID")
    p_ann.add_argument("--filter-label", dest="filter_label", metavar="LABEL",
                       help="filter listed annotations by label")
    p_ann.add_argument("--filter-author", dest="filter_author", metavar="AUTHOR",
                       help="filter listed annotations by author")
    p_ann.add_argument("--since", metavar="Nd",
                       help="filter listed annotations created in the last N days (e.g. 7d)")
    p_ann.add_argument("--export-format", dest="export_format", choices=["json"],
                       help="output format for --list (default: terminal)")

    # token-budget
    p_tb = sub.add_parser("token-budget", help="show context window usage for a session")
    p_tb.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_tb.add_argument("--warning-threshold", type=float, default=0.9, dest="warning_threshold",
                      help="warn at this fraction of context limit (default: 0.9)")

    # audit-tools (shadow AI detection)
    p_at = sub.add_parser("audit-tools", help="detect which AI tools are active in a repository")
    p_at.add_argument("--repo", default=".", help="path to git repository (default: .)")
    p_at.add_argument("--since", default="90 days ago",
                      help="how far back to scan git history (default: '90 days ago')")
    p_at.add_argument("--approved", default="",
                      help="comma-separated list of approved tool names")

    # curve (personal cost curve)
    p_curve = sub.add_parser("curve", help="show your personal agent cost-efficiency curve by task type")
    p_curve.add_argument("--min-sessions", type=int, default=20, dest="min_sessions",
                         help="minimum sessions for meaningful analysis (default: 20)")
    p_curve.add_argument("--export", choices=["csv"], default="",
                         help="export results (csv)")

    # inflation (token inflation calculator)
    p_inf = sub.add_parser("inflation", help="measure tokenizer cost impact across model versions")
    p_inf.add_argument("--compare", default="claude-opus-4-6,claude-opus-4-7",
                       help="two model names separated by one comma, each with a tokenizer factor "
                            "(default: claude-opus-4-6,claude-opus-4-7)")
    p_inf.add_argument("--sessions", type=int, default=30,
                       help="number of recent sessions to analyse, 1 or more (default: 30)")
    p_inf.add_argument("--daily-sessions", type=float, default=8.0, dest="daily_sessions",
                       help="assumed sessions per day for projections, a finite number "
                            "0 or more (default: 8)")

    # a2a-tree (A2A agent call graph)
    p_a2a = sub.add_parser("a2a-tree", help="show the agent-to-agent call graph for a session")
    p_a2a.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_a2a.add_argument("--format", choices=["text", "json"], default="text",
                       help="output format: text tree or OTLP-compatible JSON spans (default: text)")

    # oncall (on-call readiness report)
    p_oncall = sub.add_parser("oncall", help="list the files agents wrote recently, to read before on-call")
    p_oncall.add_argument("--rotation-start", required=True, dest="rotation_start",
                          metavar="DATE", help="on-call rotation start date (YYYY-MM-DD)")
    p_oncall.add_argument("--scope", default="**", help="file glob to limit scope (default: **)")
    p_oncall.add_argument("--repo", default=".", help="path to git repository (default: .)")
    p_oncall.add_argument("--since-days", type=int, default=30, dest="since_days",
                          help="how many days of sessions to scan (default: 30)")

    # freshness (context freshness check)
    p_fresh = sub.add_parser("freshness", help="check how stale the agent context is since last session")
    p_fresh.add_argument("--since", default="", help="check changes since this date (YYYY-MM-DD)")
    p_fresh.add_argument("--scope", default="", help="file glob to limit scope")
    p_fresh.add_argument("--repo", default=".", help="path to git repository (default: .)")

    # baseline (statistical baseline and anomaly detection)
    p_baseline = sub.add_parser("baseline", help="build and check statistical session baselines")
    baseline_sub = p_baseline.add_subparsers(dest="baseline_cmd")

    p_bl_update = baseline_sub.add_parser("update", help="build baseline from recent sessions")
    p_bl_update.add_argument("--since", default="30d", dest="since_days", metavar="Nd",
                             help="sessions from the last N days, as N or Nd (default: 30d)")
    p_bl_update.add_argument("--output", default=".agent-traces/baseline.json",
                             help="output path (default: .agent-traces/baseline.json)")

    p_bl_check = baseline_sub.add_parser("check", help="check a session against the baseline")
    p_bl_check.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_bl_check.add_argument("--baseline", dest="baseline_path",
                            default=".agent-traces/baseline.json",
                            help="baseline file (default: .agent-traces/baseline.json)")
    p_bl_check.add_argument("--sigma", type=float, default=2.0,
                            help="anomaly threshold in standard deviations (default: 2.0)")

    p_bl_show = baseline_sub.add_parser("show", help="show baseline statistics")
    p_bl_show.add_argument("--baseline", dest="baseline_path",
                           default=".agent-traces/baseline.json",
                           help="baseline file (default: .agent-traces/baseline.json)")

    # approval (human-in-the-loop)
    p_appr = sub.add_parser("approval", help="manage human-in-the-loop approval requests")
    appr_sub = p_appr.add_subparsers(dest="approval_cmd")

    p_appr_list = appr_sub.add_parser("list", help="list approval requests")
    p_appr_list.add_argument("--state", choices=sorted(APPROVAL_STATES),
                             help="filter by state (default: all)")

    p_appr_show = appr_sub.add_parser("show", help="show details of a request")
    p_appr_show.add_argument("request_id", help="request ID or prefix")

    p_appr_approve = appr_sub.add_parser("approve", help="approve a pending request")
    p_appr_approve.add_argument("request_id", help="request ID or prefix")
    p_appr_approve.add_argument("--by", default="", help="approver name")
    p_appr_approve.add_argument("--no-resume", dest="no_resume", action="store_true",
                                help="approve without sending SIGCONT to the agent")

    p_appr_deny = appr_sub.add_parser("deny", help="deny a pending request")
    p_appr_deny.add_argument("request_id", help="request ID or prefix")
    p_appr_deny.add_argument("--reason", default="", help="reason for denial")
    p_appr_deny.add_argument("--by", default="", help="reviewer name")
    p_appr_deny.add_argument("--no-kill", dest="no_kill", action="store_true",
                             help="deny without sending SIGTERM to the agent")

    # rbac (role-based access control)
    p_rbac = sub.add_parser("rbac", help="manage role-based access control assignments")
    rbac_sub = p_rbac.add_subparsers(dest="rbac_cmd")

    p_rbac_assign = rbac_sub.add_parser("assign", help="assign a role to a user or group")
    p_rbac_assign.add_argument("--user", metavar="EMAIL", default="", help="user email")
    p_rbac_assign.add_argument("--group", metavar="GROUP", default="", help="group identifier")
    p_rbac_assign.add_argument("--role", required=True,
                               help="role to assign (owner/admin/member/viewer/machine or workspace:*)")
    p_rbac_assign.add_argument("--workspace", metavar="ID", default="",
                               help="workspace ID for workspace-scoped role")
    p_rbac_assign.add_argument("--by", default="", help="assigner name for audit trail")

    p_rbac_revoke = rbac_sub.add_parser("revoke", help="revoke a role assignment")
    p_rbac_revoke.add_argument("--user", metavar="EMAIL", default="", help="user email")
    p_rbac_revoke.add_argument("--group", metavar="GROUP", default="", help="group identifier")
    p_rbac_revoke.add_argument("--workspace", metavar="ID", default="",
                               help="workspace ID (omit for org-level)")

    p_rbac_list = rbac_sub.add_parser("list", help="list all role assignments")
    p_rbac_list.add_argument("--workspace", metavar="ID", default="",
                             help="filter by workspace ID")

    p_rbac_check = rbac_sub.add_parser("check", help="check if a user can perform an action")
    p_rbac_check.add_argument("--user", metavar="EMAIL", required=True)
    p_rbac_check.add_argument("--action", required=True,
                              help="action to check (e.g. read_sessions, manage_policies)")
    p_rbac_check.add_argument("--workspace", metavar="ID", default="",
                              help="workspace context for the check")

    # login / logout (this machine's collector key)
    p_login = sub.add_parser(
        "login", help="sign this machine in to a collector and save its key",
    )
    p_login.add_argument(
        "--endpoint", metavar="URL", default=None,
        help="collector base URL to sign in to (required, except with --status)",
    )
    p_login.add_argument(
        "--machine-name", metavar="NAME", default=None,
        help="name of this machine's key, 1 to 64 characters from A-Z a-z 0-9 . _ - "
             "(default: the host name, cleaned to those characters)",
    )
    p_login.add_argument(
        "--key-stdin", action="store_true",
        help="read the key from standard input instead of signing in",
    )
    p_login.add_argument(
        "--yes", action="store_true",
        help="replace a saved key without asking, and keep the project list as shown",
    )
    p_login.add_argument(
        "--allow-insecure-http", action="store_true",
        help="allow plain HTTP to a collector that is not on loopback",
    )
    p_login.add_argument(
        "--status", action="store_true",
        help="say whether this machine has a saved key, with its collector and key_id, "
             "and change nothing",
    )

    sub.add_parser("logout", help="remove this machine's saved collector key")

    # push (upload sessions with this machine's collector key)
    # Short prefixes must not opt into identifier sharing or a GitHub lookup.
    p_push = sub.add_parser(
        "push", allow_abbrev=False, help="upload sessions to the collector this machine is signed in to",
    )
    p_push.add_argument("push_action", nargs="?", choices=("on", "off"),
                        help="allow or exclude this project, or toggle automatic uploads with --all")
    scope = p_push.add_mutually_exclusive_group()
    scope.add_argument("--all", dest="all_stores", action="store_true",
                       help="push from reviewed stores, or apply on/off to automatic uploads on this machine")
    scope.add_argument("--evidence-only", metavar="SESSION_ID",
                       help="send one check summary with a fresh case code and no event rows or source identifiers")
    scope.add_argument("--discover", metavar="DIR", action="append",
                       help="review saved projects under DIR without uploading (repeat for more roots)")
    p_push.add_argument(
        "--endpoint", metavar="URL", default=None,
        help="collector base URL to push to; it must be the one login saved the key for "
             "(default: AGENT_STRACE_PUSH_ENDPOINT, push.endpoint in .agent-strace.yaml, "
             "then push.json)",
    )
    p_push.add_argument(
        "--dry-run", action="store_true",
        help="preview without uploading to the collector (--github-run still queries GitHub)",
    )
    p_push.add_argument(
        "--show", action="store_true",
        help="with --dry-run, also print each body and event line that would be sent",
    )
    p_push.add_argument(
        "--explain", action="store_true",
        help="with --evidence-only and --dry-run, show local line numbers and next steps on stderr",
    )

    p_push.add_argument(
        "--verification", action="store_true",
        help="include local check outcomes and retry comparisons on linked metadata results",
    )

    p_push.add_argument(
        "--revision", action="store_true",
        help="with --verification, include local revision evidence and clean commit and tree IDs when available",
    )
    p_push.add_argument(
        "--github-run", metavar="URL",
        help="with --verification, query a GitHub Actions run once, even on dry runs, and include --revision",
    )

    # auth (SSO login/logout/status)
    p_auth = sub.add_parser("auth", help="authenticate with a hosted collector via SSO")
    auth_sub = p_auth.add_subparsers(dest="auth_cmd")

    p_auth_login = auth_sub.add_parser("login", help="log in to a hosted collector")
    p_auth_login.add_argument("--server", metavar="URL", required=True,
                              help="hosted collector URL")
    p_auth_login.add_argument("--force", action="store_true",
                              help="re-authenticate even if already logged in")

    p_auth_logout = auth_sub.add_parser("logout", help="remove stored token")
    p_auth_logout.add_argument("--server", metavar="URL", required=True,
                               help="hosted collector URL")

    p_auth_status = auth_sub.add_parser("status", help="show stored token status")
    p_auth_status.add_argument("--server", metavar="URL", default="",
                               help="check a specific server (omit for all)")

    # apply (IaC — apply .agent-strace.yaml to local store or hosted collector)
    p_apply = sub.add_parser("apply", help="apply .agent-strace.yaml config to local store or hosted collector")
    p_apply.add_argument("--config", metavar="FILE", default=".agent-strace.yaml",
                         help="config file (default: .agent-strace.yaml)")
    p_apply.add_argument("--server", metavar="URL", default="",
                         help="hosted collector URL (omit for local apply)")
    p_apply.add_argument("--auth-key", metavar="KEY", dest="auth_key", default="",
                         help="API key for hosted collector")
    p_apply.add_argument("--dry-run", action="store_true", dest="dry_run",
                         help="show planned changes without applying")
    p_apply.add_argument("--dir", metavar="DIR", default=None,
                         help="trace store directory (default: the global --trace-dir)")

    # config-diff (IaC — show drift between config file and local store)
    p_cdiff = sub.add_parser("config-diff",
                              help="show drift between .agent-strace.yaml and current store state")
    p_cdiff.add_argument("--config", metavar="FILE", default=".agent-strace.yaml",
                         help="config file (default: .agent-strace.yaml)")
    p_cdiff.add_argument("--dir", metavar="DIR", default=None,
                         help="trace store directory (default: the global --trace-dir)")

    # compliance (compliance export)
    p_comp = sub.add_parser("compliance", help="export compliance reports (EU AI Act, SOC 2, HIPAA)")
    comp_sub = p_comp.add_subparsers(dest="compliance_cmd")
    p_comp_exp = comp_sub.add_parser("export", help="export compliance report")
    p_comp_exp.add_argument("session_id", nargs="?",
                            help="session ID or prefix (default: all recent sessions)")
    p_comp_exp.add_argument("--framework", choices=["eu-ai-act", "soc2", "hipaa", "all"],
                            default="all", help="compliance framework (default: all)")
    p_comp_exp.add_argument("--since", metavar="Nd",
                            help="export sessions from last N days (e.g. 30d)")
    p_comp_exp.add_argument("--output", "-o", metavar="FILE",
                            help="write JSON report to FILE instead of stdout")

    # compliance-report (isolated heuristic evidence crosswalk)
    p_compliance_report = sub.add_parser(
        "compliance-report",
        help="generate a heuristic framework evidence crosswalk",
    )
    p_compliance_report.add_argument(
        "--framework", required=True,
        choices=["aicpa-tsc", "owasp-agentic", "eu-ai-act"],
        help="framework evidence crosswalk to use",
    )
    p_compliance_report.add_argument(
        "--since", default="90d", metavar="UTC_OR_DURATION",
        help="inclusive UTC start or relative duration (default: 90d)",
    )
    p_compliance_report.add_argument(
        "--until", metavar="UTC",
        help="exclusive UTC end (default: snapshot time)",
    )
    p_compliance_report.add_argument(
        "--format", choices=["json", "sarif", "pdf"], default="json",
        help="output projection (default: authoritative JSON)",
    )
    p_compliance_report.add_argument(
        "--output", "-o", metavar="FILE",
        help="atomically write a private (0600) report file",
    )
    p_compliance_report.add_argument(
        "--policy", metavar="FILE",
        help="evaluate a local policy retrospectively (never historical authorization); "
             "a file that is missing or not a JSON object exits 2",
    )
    p_compliance_report.add_argument(
        "--rescan", nargs="?", const="installed", metavar="INSTALLED_OR_FILE",
        help="re-run using 'installed' or an explicit local JSON manifest",
    )

    # audit-readiness
    p_ready = sub.add_parser("audit-readiness", help="check EU AI Act audit export readiness")
    p_ready.add_argument("--retention-days", type=float, default=90.0,
                         help="required retention coverage in days (default: 90)")
    p_ready.add_argument("--format", choices=["text", "json"], default="text")

    # workspace (workspace isolation)
    p_ws = sub.add_parser("workspace", help="manage isolated workspaces")
    ws_sub = p_ws.add_subparsers(dest="workspace_cmd")
    ws_sub.add_parser("list", help="list all workspaces")
    p_ws_use = ws_sub.add_parser("use", help="print shell export for a workspace")
    p_ws_use.add_argument("workspace_id", help="workspace ID to activate")
    p_ws_new = ws_sub.add_parser("new", help="create a new workspace")
    p_ws_new.add_argument("workspace_id", help="workspace ID to create")
    p_ws_rm = ws_sub.add_parser("rm", help="delete a workspace and all its sessions")
    p_ws_rm.add_argument("workspace_id", help="workspace ID to delete")
    p_ws_rm.add_argument("--force", action="store_true", help="skip confirmation")

    # identity (per-agent machine identity and session signing)
    p_identity = sub.add_parser("identity", help="manage agent machine identity and sign sessions")
    identity_sub = p_identity.add_subparsers(dest="identity_cmd")

    identity_sub.add_parser("show", help="show or create the machine identity")

    p_id_sign = identity_sub.add_parser("sign", help="sign a session with the machine identity")
    p_id_sign.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_id_sign.add_argument("--agent-name", dest="agent_name", default="",
                           help="agent name to embed in the identity")

    p_id_verify = identity_sub.add_parser("verify", help="verify a session's signature")
    p_id_verify.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")

    # drift (behavioral drift detection)
    p_drift = sub.add_parser("drift", help="detect behavioral drift across sessions")
    p_drift.add_argument("--since", metavar="Nd", help="analyse sessions from the last N days (e.g. 30d)")
    p_drift.add_argument("--baseline", metavar="FILE",
                         help="path to a saved behavioral fingerprint JSON "
                              "(use --baseline-range for a date range)")
    p_drift.add_argument("--current", metavar="RANGE",
                         help="current window as YYYY-MM-DD:YYYY-MM-DD")
    p_drift.add_argument("--baseline-range", metavar="RANGE", dest="baseline_range",
                         help="baseline window as YYYY-MM-DD:YYYY-MM-DD")
    p_drift.add_argument("--save-baseline", metavar="FILE", dest="save_baseline",
                         help="save current fingerprint to FILE and exit")
    p_drift.add_argument("--threshold", type=float, default=0.20,
                         help="drift score above which to alert (default: 0.20)")
    p_drift.add_argument("--format", choices=["table", "json"], default="table",
                         help="output format (default: table)")

    # fingerprint (behavioral profile)
    p_fingerprint = sub.add_parser("fingerprint", help="characterize an agent's behavioral profile")
    p_fingerprint.add_argument("--sessions", type=int, default=20, metavar="N",
                               help="number of recent sessions to analyze (default: 20)")
    p_fingerprint.add_argument("--output", "-o", metavar="FILE",
                               help="write fingerprint JSON to FILE")
    p_fingerprint.add_argument("--id", default="", metavar="ID",
                               help="fingerprint ID to store in JSON")
    p_fingerprint.add_argument("--compare", nargs=2, metavar=("A.json", "B.json"),
                               help="compare two saved fingerprint JSON files")
    p_fingerprint.add_argument("--threshold", type=float, default=0.20,
                               help="comparison score above which to alert (default: 0.20)")
    p_fingerprint.add_argument("--format", choices=["text", "json"], default="text",
                               help="output format (default: text)")

    # freeze/regression (tool-call sequence fixtures)
    p_freeze = sub.add_parser("freeze", help="freeze a session's tool-call sequence as a fixture")
    p_freeze.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_freeze.add_argument("--output", "-o", metavar="FILE",
                          help="write fixture JSON to FILE")
    p_freeze.add_argument("--task", default="", help="task description to store in the fixture")
    p_freeze.add_argument("--format", choices=["text", "json"], default="text",
                          help="output format (default: text)")

    p_regression = sub.add_parser("regression", help="compare a session against a frozen fixture")
    p_regression.add_argument("fixture_file", help="fixture JSON written by agent-strace freeze")
    p_regression.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_regression.add_argument("--threshold", type=float, default=0.0,
                              help="allowed divergence before failing (default: 0.0)")
    p_regression.add_argument("--format", choices=["text", "json"], default="text",
                              help="output format (default: text)")

    # optimize (propose AGENTS.md / skill file improvements from trace failures)
    p_opt = sub.add_parser("optimize", help="propose instruction file improvements from trace failures")
    p_opt.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_opt.add_argument("--target", default="AGENTS.md",
                       help="instruction file to improve (default: AGENTS.md)")
    p_opt.add_argument("--dataset", metavar="NAME",
                       help="use a named dataset instead of a single session")
    p_opt.add_argument("--dry-run", action="store_true", dest="dry_run",
                       help="print the proposal and write nothing, even with --apply")
    p_opt.add_argument("--apply", action="store_true",
                       help="write proposed additions to the target file")
    p_opt.add_argument("--base-url", dest="base_url", metavar="URL",
                       help="OpenAI-compatible LLM base URL (overrides OPENAI_BASE_URL)")
    p_opt.add_argument("--model", metavar="MODEL",
                       help="LLM model name (overrides AGENT_STRACE_LLM_MODEL; default: gpt-4o-mini)")
    p_opt.add_argument("--api-key", dest="api_key", metavar="KEY",
                       help="LLM API key (overrides OPENAI_API_KEY)")

    # standup (agent standup report)
    p_standup = sub.add_parser("standup", help="plain-English summary of what the agent did")
    p_standup.add_argument("session_id", nargs="?", help="session ID or prefix (default: latest)")
    p_standup.add_argument("--no-llm", action="store_true", dest="no_llm",
                           help="structured output only, no LLM narrative (default)")

    # mcp (MCP server — expose traces as queryable tools)
    p_mcp = sub.add_parser(
        "mcp",
        help="start an MCP server that exposes session traces as queryable tools",
    )
    p_mcp.add_argument(
        "--transport",
        choices=["stdio"],
        default="stdio",
        help="transport protocol (default: stdio)",
    )
    p_mcp.add_argument(
        "--feedback",
        action="store_true",
        help="add a send_feedback tool and log each call's intent and feedback to "
             "<trace-dir>/mcp-feedback.jsonl (local only)",
    )
    mcp_sub = p_mcp.add_subparsers(dest="mcp_command")
    p_mcp_feedback = mcp_sub.add_parser(
        "feedback", help="list what agents logged through mcp --feedback, newest first",
    )
    p_mcp_feedback.add_argument(
        "--format", choices=["text", "json"], default="text", help="output format (default: text)",
    )
    p_mcp_feedback.add_argument(
        "--issue-url", dest="issue_url", type=int, metavar="N",
        help="print a prefilled GitHub issue URL for entry N. It is not opened or sent",
    )

    # auto (auto-instrumentation)
    p_auto = sub.add_parser(
        "auto",
        help="run a command with auto-instrumentation for agent frameworks",
    )
    p_auto.add_argument(
        "--framework", "-f",
        metavar="NAME",
        help=(
            "framework to instrument: "
            + ", ".join(sorted(set(_INTEGRATIONS.keys())))
            + " (or 'detect' to auto-detect)"
        ),
    )
    p_auto.add_argument("--detect", action="store_true",
                        help="auto-detect and instrument all installed frameworks")
    p_auto.add_argument("server_cmd", nargs=argparse.REMAINDER,
                        help="command to run with instrumentation")

    # server (event collector)
    p_server = sub.add_parser(
        "server",
        help="start a server-side event collector (receives events from remote agents)",
    )
    p_server.add_argument("--port", type=int, default=4317,
                          help="port to listen on (default: 4317)")
    p_server.add_argument(
        "--host",
        default=None,
        help=(
            "host to bind to (default: 127.0.0.1 with --dashboard, "
            "otherwise 0.0.0.0)"
        ),
    )
    p_server.add_argument("--storage", metavar="DIR",
                          help="storage directory for traces "
                               "(default: $AGENT_STRACE_STORAGE or .agent-traces)")
    p_server.add_argument("--dashboard", action="store_true",
                          help="serve a browser-based session dashboard at /")
    p_server.add_argument("--auth-key", metavar="KEY", dest="auth_key",
                          help="require Authorization: Bearer <KEY> on all requests "
                               "(also read from AGENT_STRACE_AUTH_KEY env var)")
    p_server.add_argument(
        "--allow-host",
        metavar="NAME",
        dest="allow_host",
        action="append",
        type=allowed_host_name,
        default=None,
        help=(
            "also accept GET requests whose Host is NAME, on any port "
            "(repeatable). Use it for a tunnel or proxy that passes its own "
            "name. Exact match, no wildcards. No effect with --auth-key or "
            "when the server listens on a non-loopback address"
        ),
    )
    p_server.add_argument(
        "--max-body-bytes",
        metavar="N",
        dest="max_body_bytes",
        type=max_body_bytes,
        default=None,
        help=(
            "answer 413, without reading it, to a POST body over N bytes "
            "(default: $AGENT_STRACE_MAX_BODY_BYTES, "
            f"else {DEFAULT_MAX_BODY_BYTES}, which is 16 MiB)"
        ),
    )
    # The server has no SSO. These flags from #163 stay accepted but hidden, so
    # cmd_server can refuse them by name; None means the flag was not given.
    p_server.add_argument("--auth", choices=["oidc"], default=None,
                          help=argparse.SUPPRESS)
    p_server.add_argument("--oidc-issuer", metavar="URL", dest="oidc_issuer", default=None,
                          help=argparse.SUPPRESS)
    p_server.add_argument("--oidc-client-id", metavar="ID", dest="oidc_client_id", default=None,
                          help=argparse.SUPPRESS)
    p_server.add_argument("--oidc-client-secret", metavar="SECRET",
                          dest="oidc_client_secret", default=None,
                          help=argparse.SUPPRESS)
    p_server.add_argument("--enforce-sso", action="store_true", dest="enforce_sso",
                          help=argparse.SUPPRESS)
    p_server_sub = p_server.add_subparsers(dest="server_subcommand")
    p_server_sub.add_parser("keygen", help="generate a new ast_-prefixed API key")

    # sample
    p_sample = sub.add_parser(
        "sample",
        help="export worst/diverse/random/recent sessions as a JSONL regression suite",
    )
    p_sample.add_argument(
        "--strategy",
        choices=["worst", "diverse", "random", "recent"],
        default="worst",
        help="sampling strategy (default: worst)",
    )
    p_sample.add_argument("--n", type=int, default=20, metavar="N",
                          help="number of sessions to sample (default: 20)")
    p_sample.add_argument("--output", "-o", default="sample.jsonl",
                          help="output JSONL file path (default: sample.jsonl)")
    p_sample.add_argument("--deduplicate", action="store_true",
                          help="skip sessions with identical tool call sequences")
    p_sample.add_argument("--seed", type=int, default=None,
                          help="random seed for reproducible random sampling")

    # config-watch
    p_cw = sub.add_parser("config-watch",
                          help="detect AGENTS.md and config file changes between sessions")
    cw_sub = p_cw.add_subparsers(dest="config_watch_command")

    cw_snap = cw_sub.add_parser("snapshot",
                                help="record a snapshot of the config files in the current directory")
    cw_snap.add_argument("--label", metavar="TEXT",
                         help="human-readable label for this snapshot")
    cw_snap.add_argument("--watch", metavar="PATH", action="append",
                         help="additional file to watch (repeatable)")

    cw_check = cw_sub.add_parser("check",
                                  help="check whether the config files in the current directory "
                                       "changed since its last snapshot")
    cw_check.add_argument("--watch", metavar="PATH", action="append",
                          help="additional file to watch (repeatable)")
    cw_check.add_argument("--format", choices=["text", "json"], default="text")

    cw_hist = cw_sub.add_parser("history", help="show full snapshot history")
    cw_hist.add_argument("--format", choices=["text", "json"], default="text")

    cw_aff = cw_sub.add_parser("affected",
                                help="list sessions that ran after a config change")
    cw_aff.add_argument("--since", metavar="DURATION",
                        help="only sessions newer than this (e.g. 7d, 24h)")
    cw_aff.add_argument("--format", choices=["text", "json"], default="text")

    # compare
    p_compare = sub.add_parser("compare", help="session-to-session regression report")
    p_compare.add_argument("session_id_a", nargs="?",
                           help="first session ID (baseline)")
    p_compare.add_argument("session_id_b", nargs="?",
                           help="second session ID (candidate)")
    p_compare.add_argument("--rerun", action="store_true",
                           help="print the session's first recorded user prompt to stderr "
                                "and exit 1; the rerun is not automated yet")
    p_compare.add_argument("--model", metavar="MODEL",
                           help="accepted for --rerun but not used yet")
    p_compare.add_argument("--tag", metavar="TAG",
                           help="compare the two newest sessions whose name or command "
                                "contains TAG, ignoring case; the older one is the baseline")
    p_compare.add_argument("--last", type=int, default=2, metavar="N",
                           help="with --tag, take the N newest matches (default: 2); "
                                "only the two newest are compared")
    p_compare.add_argument("--format", choices=["text", "json"], default="text",
                           dest="format", help="output format (default: text)")

    # budget-report
    p_budget = sub.add_parser("budget-report", help="weekly spend digest across sessions")
    p_budget.add_argument("--since", metavar="DATE",
                          help="start of window (ISO date or duration like 7d; default: 7 days ago)")
    p_budget.add_argument("--until", metavar="DATE",
                          help="end of window (ISO date; default: now)")
    p_budget.add_argument("--team", metavar="TEAM",
                         help="filter report to a specific team name")
    p_budget.add_argument("--format", choices=["text", "markdown", "json"], default="text",
                          dest="format", help="output format (default: text)")
    p_budget.add_argument("--endpoint", metavar="URL",
                          help="remote collector endpoint (not yet implemented)")

    # team-report
    p_team_report = sub.add_parser("team-report", help="cost attribution by git author, branch, or PR")
    p_team_report.add_argument("--since", metavar="DATE",
                               help="start of window (ISO date or duration like 7d; default: 7 days ago)")
    p_team_report.add_argument("--until", metavar="DATE",
                               help="end of window (ISO date or duration like 7d; default: now)")
    p_team_report.add_argument("--by", choices=["author", "branch", "pr"], default="author",
                               help="group by git author, branch, or PR (default: author)")
    p_team_report.add_argument("--export", choices=["text", "csv", "json"], default="text",
                               help="output format (default: text)")
    p_team_report.add_argument("--outlier-threshold", type=float, default=2.0,
                               help="flag sessions above N times average cost (default: 2.0)")

    # organization-wide estimated usage/cost digest
    p_org_report = sub.add_parser(
        "org-report", help="organization-wide estimated agent usage and cost digest"
    )
    p_org_report.add_argument(
        "--month", metavar="YYYY-MM",
        help="UTC report month (default: current month)",
    )
    p_org_report.add_argument(
        "--team", metavar="SELECTOR",
        help="team tag or workspace; use tag:NAME/workspace:NAME if ambiguous",
    )
    p_org_report.add_argument(
        "--format", choices=["text", "json", "html"], default="text",
        help="output format (default: text)",
    )
    p_org_report.add_argument(
        "--anonymize", action="store_true",
        help="replace team and attributed identity labels with report-local aliases",
    )
    p_org_report.add_argument(
        "--output", "-o", metavar="FILE",
        help="atomically write the complete report to a file",
    )
    p_org_report.add_argument(
        "--endpoint", metavar="URL",
        help="explicit authenticated collector instance to read instead of --trace-dir",
    )
    p_org_report.add_argument(
        "--auth-key-file", metavar="FILE",
        help="read collector bearer key from FILE (or use AGENT_STRACE_AUTH_KEY)",
    )
    p_org_report.add_argument(
        "--ca-file", metavar="FILE",
        help="custom CA bundle for an HTTPS collector",
    )
    p_org_report.add_argument(
        "--allow-insecure-http", action="store_true",
        help="allow plain HTTP to a non-loopback collector",
    )
    p_org_report.add_argument(
        "--model", default="sonnet", choices=sorted(PRICING),
        help="pricing model for offline estimates (default: sonnet)",
    )

    # lint
    p_lint = sub.add_parser("lint", help="analyse a session for bad behaviour patterns")
    p_lint.add_argument("session_id", nargs="?",
                        help="session ID to lint (default: latest)")
    p_lint.add_argument("--all", action="store_true", dest="all",
                        help="lint all sessions in the store")
    p_lint.add_argument("--since", metavar="DURATION",
                        help="with --all, only sessions newer than this (e.g. 7d, 24h)")
    p_lint.add_argument("--strict", action="store_true",
                        help="exit with code 1 on any WARN or ERROR (for CI)")
    p_lint.add_argument("--format", choices=["text", "json"], default="text",
                        help="output format (default: text)")
    p_lint.add_argument("--config", metavar="FILE",
                        help="path to .agent-strace-lint.json config file")

    # retention
    p_ret = sub.add_parser("retention", help="manage session data retention")
    ret_sub = p_ret.add_subparsers(dest="retention_command")

    status = ret_sub.add_parser("status", help="show retention status and what would be deleted")
    status.add_argument("--retention-days", type=float,
                        help="compare the configured floor with N days")
    hold = ret_sub.add_parser("hold", help="protect sessions from retention cleanup")
    actions = hold.add_subparsers(dest="hold_command", required=True)
    add = actions.add_parser("add", help="hold sessions by ID or inclusive UTC date range")
    add.add_argument("sessions", nargs="*", metavar="SESSION")
    add.add_argument("--since", metavar="YYYY-MM-DD")
    add.add_argument("--until", metavar="YYYY-MM-DD")
    add.add_argument("--reason", required=True)
    actions.add_parser("list", help="list active holds")
    release = actions.add_parser("release", help="release an active hold")
    release.add_argument("hold_id", metavar="HOLD_ID")
    release.add_argument("--reason", required=True)

    p_ret_clean = ret_sub.add_parser("clean", help="delete sessions that exceed retention limits")
    p_ret_clean.add_argument("--dry-run", action="store_true",
                             help="show what would be deleted without deleting")
    p_ret_clean.add_argument("--max-age-days", type=int, dest="max_age_days", metavar="N",
                             help="delete sessions older than N days")
    p_ret_clean.add_argument("--max-sessions", type=int, dest="max_sessions", metavar="N",
                             help="keep only the most recent N sessions")
    p_ret_clean.add_argument("--max-size-mb", type=float, dest="max_size_mb", metavar="MB",
                             help="delete oldest sessions when storage exceeds MB")
    p_ret_clean.add_argument("--config", metavar="FILE",
                             help="path to .agent-strace.yaml config file")

    # tenant isolation, reporting, and GDPR workflows
    p_tenant = sub.add_parser("tenant", help="report, export, or delete tenant trace data")
    tenant_sub = p_tenant.add_subparsers(dest="tenant_command")

    p_tenant_report = tenant_sub.add_parser("report", help="cost rollup across all tenants")
    p_tenant_report.add_argument("--month", metavar="YYYY-MM",
                                 help="UTC report month (default: current month)")
    p_tenant_report.add_argument("--model", default="sonnet",
                                 choices=["sonnet", "opus", "haiku", "gpt4", "gpt4o"],
                                 help="pricing model for estimates (default: sonnet)")
    p_tenant_report.add_argument("--format", choices=["text", "json"], default="text")

    p_tenant_export = tenant_sub.add_parser("export", help="export all sessions for one tenant")
    p_tenant_export.add_argument("tenant_id", metavar="ID")
    p_tenant_export.add_argument("--format", choices=["json"], default="json")
    p_tenant_export.add_argument("--output", "-o", metavar="FILE",
                                 help="write JSON to a file instead of stdout")

    p_tenant_delete = tenant_sub.add_parser("delete", help="hard-delete all data for one tenant")
    p_tenant_delete.add_argument("tenant_id", metavar="ID")
    p_tenant_delete.add_argument("--confirm", action="store_true",
                                 help="confirm the irreversible deletion")

    # backfill-meta
    p_backfill = sub.add_parser(
        "backfill-meta",
        help="write missing meta.json for session dirs that only have events",
    )
    p_backfill.add_argument("--apply", action="store_true",
                            help="write metadata (default: dry run that writes nothing)")
    p_backfill.add_argument("--agent-name", default="", dest="agent_name", metavar="NAME",
                            help="agent name when the events do not identify one "
                                 "(default: agent-cli)")
    p_backfill.add_argument("--format", choices=["text", "json"], default="text",
                            help="output format (default: text)")

    # diff --semantic and --eval-config flags (extend existing diff parser)
    p_diff.add_argument("--semantic", action="store_true",
                        help="semantic outcome-level diff (files, cost, errors)")
    p_diff.add_argument("--compare", action="store_true",
                        help="rich side-by-side comparison table with verdict")
    p_diff.add_argument("--eval-config", default=".agent-evals.yaml", dest="eval_config",
                        help="eval config for score comparison")

    sub.add_parser("labs", help="list experimental and specialist commands")

    parser.description = _root_description(parser)
    return parser


def cmd_auto(args: argparse.Namespace) -> int:
    """Run a command with every Python interpreter it starts auto-instrumented.

    See :mod:`agent_trace.auto_bootstrap` for how the child is instrumented.
    """
    from . import auto_bootstrap, auto_runner

    command = getattr(args, "server_cmd", [])
    # Strip leading '--' separator
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        sys.stderr.write("Usage: agent-strace auto [--framework NAME] -- <command>\n")
        return 1

    # Determine which frameworks to instrument
    if getattr(args, "detect", False):
        env_val = "detect"
    elif getattr(args, "framework", None):
        env_val = args.framework
    else:
        env_val = "detect"

    # The stop-signal handlers go in before the hook directory exists, so a
    # signal cannot kill agent-strace before the directory is removed.
    with auto_runner.CommandRunner() as runner:
        bootstrap_dir = auto_bootstrap.create_bootstrap_dir()
        try:
            env = auto_bootstrap.child_env(os.environ, bootstrap_dir, env_val)
            # The global --trace-dir names the store the child's events go to.
            trace_dir = getattr(args, "trace_dir", None)
            if trace_dir and trace_dir != default_trace_dir():
                env["AGENT_TRACE_DIR"] = os.path.abspath(trace_dir)
            return runner.run(command, env)
        finally:
            auto_bootstrap.remove_bootstrap_dir(bootstrap_dir)


_TELEMETRY_SUBCOMMAND_ATTRS = (
    "eval_command",
    "dataset_command",
    "dash_command",
    "baseline_cmd",
    "approval_cmd",
    "rbac_cmd",
    "auth_cmd",
    "compliance_cmd",
    "workspace_cmd",
    "identity_cmd",
    "server_subcommand",
    "config_watch_command",
    "retention_command",
    "tenant_command",
    "mcp_command",
)


def _telemetry_command_properties(args: argparse.Namespace) -> dict:
    """Return only low-cardinality, non-user-authored CLI properties."""
    properties = {"command": args.command}
    subcommands = [
        getattr(args, name, "")
        for name in _TELEMETRY_SUBCOMMAND_ATTRS
        if getattr(args, name, "")
    ]
    if subcommands:
        properties["subcommand"] = ".".join(subcommands)

    if args.command == "setup":
        if getattr(args, "disable_here", False):
            properties["subcommand"] = "disable-here"
        elif getattr(args, "enable_here", False):
            properties["subcommand"] = "enable-here"
        else:
            # The here flags configure no agent, so only real setups name one.
            properties["integration"] = _setup_cli(args)
            if getattr(args, "verify", False):
                properties["subcommand"] = "verify"
            elif getattr(args, "global_config", False):
                properties["subcommand"] = "global"
    elif args.command == "auto":
        framework = getattr(args, "framework", "") or (
            "detect" if getattr(args, "detect", False) else ""
        )
        if framework:
            properties["integration"] = framework
    elif args.command == "export":
        properties["export_format"] = getattr(args, "format", "json")
        backend = getattr(args, "backend", "") or ""
        if backend:
            properties["backend"] = backend
    elif args.command == "share" and getattr(args, "dry_run", False):
        properties["subcommand"] = "dry_run"
    return properties


def _normalise_exit_code(value) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    return 1


def _run_handler(args: argparse.Namespace, handler):
    """Run a CLI handler, turning refused input into a one-line error.

    Commands check event data and timestamps before they print or write
    anything, so the refusal matches ``share``: one ``Error:`` line on stderr
    and exit code 1. A session whose meta.json cannot be read is refused the
    same way. So is a session ID prefix that matches several sessions, a
    session whose events name another session or tenant, a session whose
    events.ndjson holds a line that is not an event, and a session whose
    tenant_id an OTLP export refuses. So is a session argument that cannot
    name a session, such as ``..`` or a path.
    """
    try:
        return handler(args)
    except (
        NonObjectEventDataError,
        UnusableTimestampError,
        UnusableTenantError,
        CognitiveDebtInputError,
        CorruptSessionMetaError,
        AmbiguousSessionPrefixError,
        RefusedSessionError,
        InvalidSessionIDError,
    ) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


def _run_with_product_telemetry(args: argparse.Namespace, handler):
    """Run a CLI handler and emit one best-effort completion event."""
    started_at = time.monotonic()
    base = _telemetry_command_properties(args)
    try:
        result = _run_handler(args, handler)
    except SystemExit as exc:
        exit_code = _normalise_exit_code(exc.code)
        _product_telemetry.capture(
            _product_telemetry.CLI_COMMAND_COMPLETED,
            {
                **base,
                "success": exit_code == 0,
                "exit_code": exit_code,
                "duration_ms": _product_telemetry.monotonic_ms_since(started_at),
                "error_type": "SystemExit",
            },
        )
        raise
    except BaseException as exc:
        _product_telemetry.capture(
            _product_telemetry.CLI_COMMAND_COMPLETED,
            {
                **base,
                "success": False,
                "exit_code": 1,
                "duration_ms": _product_telemetry.monotonic_ms_since(started_at),
                "error_type": type(exc).__name__,
            },
        )
        raise

    exit_code = _normalise_exit_code(result)
    _product_telemetry.capture(
        _product_telemetry.CLI_COMMAND_COMPLETED,
        {
            **base,
            "success": exit_code == 0,
            "exit_code": exit_code,
            "duration_ms": _product_telemetry.monotonic_ms_since(started_at),
        },
    )
    return result


# Commands that never check for a new version or print the notice: agent
# hooks, the MCP server, plumbing other tools parse, and update itself.
NO_UPDATE_NOTICE_COMMANDS = frozenset({"hook", "mcp", "telemetry", "update", *PLUMBING_COMMANDS})
_HUMAN_FORMATS = frozenset({"text", "table", "terminal"})


def _machine_output(args: argparse.Namespace) -> bool:
    """Whether the command prints a format for programs, such as JSON or markdown."""
    fmt = getattr(args, "format", None)
    return (fmt is not None and fmt not in _HUMAN_FORMATS) or getattr(args, "json", False) is True


def _start_update_notice(args: argparse.Namespace):
    """Prepare the new version notice for this command, or return None."""
    try:
        return _update_notice.start_notice_check(
            args.command,
            excluded=NO_UPDATE_NOTICE_COMMANDS,
            machine_output=_machine_output(args),
        )
    except Exception:
        return None


def _setup_star_applies(args: argparse.Namespace) -> bool:
    """Whether this setup run configured hooks, as opposed to checking or printing them."""
    return not any(
        getattr(args, name, False)
        for name in ("verify", "managed", "disable_here", "enable_here")
    )


def _after_command(args: argparse.Namespace, shown: bool, pending, exit_code: int) -> None:
    """Print at most one of the one-time lines after a command finishes."""
    shown = _product_telemetry.maybe_show_research_invite(args.command) or shown
    if not shown and args.command == "setup" and exit_code == 0 and _setup_star_applies(args):
        shown = _update_notice.maybe_show_setup_star()
    _update_notice.finish_notice(pending, show=not shown)


_EVAL_EXPLICIT_SUBCOMMANDS = {"gate", "run", "compare", "ci", "dataset"}
_POLICY_EXPLICIT_SUBCOMMANDS = {"generate", "backtest", "diff", "coverage"}


def _command_index(argv: list[str]) -> int:
    """Return the first non-global-option argument index."""
    command_index = 0
    while command_index < len(argv):
        current = argv[command_index]
        if current == "--trace-dir":
            command_index += 2
            continue
        if current.startswith("--trace-dir=") or current in {"--version"}:
            command_index += 1
            continue
        break
    return command_index


def _normalise_policy_argv(argv: list[str]) -> list[str]:
    """Route the legacy bare ``policy`` form through ``policy generate``."""
    normalised = list(argv)
    command_index = _command_index(normalised)
    if command_index >= len(normalised) or normalised[command_index] != "policy":
        return normalised

    next_index = command_index + 1
    if next_index >= len(normalised):
        normalised.insert(next_index, "generate")
        return normalised

    next_arg = normalised[next_index]
    if next_arg in {"-h", "--help"} or next_arg in _POLICY_EXPLICIT_SUBCOMMANDS:
        return normalised
    normalised.insert(next_index, "generate")
    return normalised


def _normalise_eval_argv(argv: list[str]) -> list[str]:
    """Insert the default ``eval gate`` action for the direct CLI form.

    Keeping the explicit legacy subcommands preserves compatibility while
    allowing ``agent-strace eval [SESSION_ID] --baseline ...`` as documented.
    """
    normalised = list(argv)
    command_index = _command_index(normalised)

    if command_index >= len(normalised) or normalised[command_index] != "eval":
        return normalised

    next_index = command_index + 1
    if next_index >= len(normalised):
        normalised.insert(next_index, "gate")
        return normalised

    next_arg = normalised[next_index]
    if next_arg in {"-h", "--help"} or next_arg in _EVAL_EXPLICIT_SUBCOMMANDS:
        return normalised
    normalised.insert(next_index, "gate")
    return normalised


def _normalise_skills_argv(argv: list[str]) -> list[str]:
    """Route ``skills eval ...`` to the ``skills-eval`` subparser.

    ``skills`` takes an optional positional session id, so ``eval`` cannot be
    a nested subparser without breaking ``skills <session-id>``.
    """
    normalised = list(argv)
    command_index = _command_index(normalised)
    if normalised[command_index:command_index + 2] == ["skills", "eval"]:
        normalised[command_index:command_index + 2] = ["skills-eval"]
    return normalised


def _parse_cli_args(parser: argparse.ArgumentParser, argv: list[str]) -> argparse.Namespace:
    # argparse accepts abbreviated options. Even the command position can be
    # ambiguous when a global option is abbreviated or missing its argument.
    if "import" not in argv or not any(
        arg.startswith("--g") and "--grade-firewall".startswith(arg.partition("=")[0]) for arg in argv
    ):
        return parser.parse_args(argv)

    # argparse normally echoes unrecognized arguments, including private paths.
    from contextlib import redirect_stderr
    from io import StringIO

    try:
        with redirect_stderr(StringIO()):
            return parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code:
            sys.stderr.write("Invalid firewall grading arguments. See agent-strace import --help.\n")
        raise


def _escape_unencodable(error: UnicodeError) -> tuple[str, int]:
    # \uXXXX per UTF-16 unit, so piped --format json output stays valid JSON.
    units = error.object[error.start:error.end].encode("utf-16-be", "surrogatepass")
    escaped = "".join(f"\\u{units[i]:02x}{units[i + 1]:02x}" for i in range(0, len(units), 2))
    return escaped, error.end


def main() -> None:
    # A redirected stream on Windows is often cp1252, which lacks the rules and
    # check marks in reports. Escape those characters instead of crashing.
    # Keep UTF-8 strict so a missed lone surrogate still raises.
    if (
        getattr(sys.stdout, "errors", None) == "strict"
        and hasattr(sys.stdout, "reconfigure")
        and codecs.lookup(sys.stdout.encoding).name != "utf-8"
    ):
        codecs.register_error("agent_strace_escape", _escape_unencodable)
        sys.stdout.reconfigure(errors="agent_strace_escape")

    parser = build_parser()
    raw_argv = sys.argv[1:]
    argv = _normalise_skills_argv(_normalise_policy_argv(raw_argv))
    args = _parse_cli_args(parser, _normalise_eval_argv(argv))

    if not args.command:
        parser.print_help()
        sys.exit(1)

    if args.command == "inspect" and args.event is not None:
        try:
            sys.exit(cmd_inspect(args))
        except (OSError, ValueError, TypeError, RecursionError):
            sys.stderr.write("Cannot read the requested event. Check the session and store.\n")
            sys.exit(1)

    # Local PR investigations must never publish, invoke git, or send telemetry.
    if args.command == "review" and any(
        value is not None for value in (args.pr, args.pr_store, args.pr_metadata)
    ):
        from .pr_lookup import cmd_pr_lookup

        allowed = {"pr", "pr_store", "pr_metadata", "format", "trace_dir"}
        defaults = vars(parser.parse_args(["review"]))
        if not args.pr or args.format == "markdown" or any(
            key not in allowed and value != defaults.get(key) for key, value in vars(args).items()
        ):
            parser.error("PR lookup takes --pr, --pr-store, --pr-metadata and --format text|json only")
        sys.exit(cmd_pr_lookup(args))

    # hook subcommand is handled separately (reads stdin except prepare-commit-msg)
    if args.command == "hook":
        extra = list(getattr(args, "hook_args", None) or ())
        if args.event == "prepare-commit-msg":
            if not (1 <= len(extra) <= 3):
                parser.error(
                    "hook prepare-commit-msg expects 1 to 3 arguments: "
                    "<commit-msg-file> [source] [sha]"
                )
            from .git_trailer import prepare_commit_msg

            try:
                prepare_commit_msg(
                    extra[0],
                    extra[1] if len(extra) > 1 else "",
                    extra[2] if len(extra) > 2 else "",
                )
            except Exception as exc:
                sys.stderr.write(f"agent-strace hook error: {exc}\n")
            sys.exit(0)
        if extra:
            parser.error(f"unrecognized arguments: {' '.join(extra)}")
        hook_args = ["--provider", getattr(args, "provider", "claude")]
        if getattr(args, "scope", None):
            hook_args += ["--scope", args.scope]
        if getattr(args, "metadata_only", False):
            hook_args.append(METADATA_ONLY_FLAG)
        if getattr(args, "code_state", False):
            hook_args.append(CODE_STATE_FLAG)
        if args.event:
            hook_args.append(args.event)
        hook_main(hook_args)
        sys.exit(0)

    if args.command == "telemetry":
        sys.exit(_product_telemetry.cmd_telemetry(args))

    # A missing destination and a local status check must stay offline,
    # including the update check and product telemetry.
    if args.command == "login" and (args.status or not (args.endpoint or "").strip()):
        sys.exit(cmd_login(args))

    # A standalone report must be the only possible request, even on refusal.
    if args.command == "push" and (args.evidence_only is not None or args.explain):
        sys.exit(_run_handler(args, cmd_push))

    # Keep private tag policies local, including previews and failed requests.
    if args.command == "export" and args.relative_tags is not None:
        sys.exit(_run_handler(args, cmd_export))

    # Even failed grade-only requests must bypass notice, telemetry and invitations.
    if args.command == "import" and (args.grade_firewall or args.format is not None):
        sys.exit(cmd_import(args))

    one_time_line = _product_telemetry.maybe_show_telemetry_notice()
    pending_notice = _start_update_notice(args)

    handlers = {
        "setup": cmd_setup,
        "record": cmd_record,
        "record-http": cmd_record_http,
        "replay": cmd_replay,
        "list": cmd_list,
        "inspect": cmd_inspect,
        "export": cmd_export,
        "stats": cmd_stats,
        "import": cmd_import,
        "explain": cmd_explain,
        "blame": cmd_blame,
        "timeline": cmd_timeline,
        "cost": cmd_cost,
        "cognitive-debt": cmd_cognitive_debt,
        "context-score": cmd_context_score,
        "skills": cmd_skills,
        "skills-eval": cmd_skills_eval,
        "compaction": cmd_compaction,
        "diff": cmd_diff,
        "why": cmd_why,
        "audit": cmd_audit,
        "verify": cmd_verify,
        "validate": cmd_validate,
        "health": cmd_health,
        "share": cmd_share,
        "score": cmd_score,
        "pr-comment": cmd_pr_comment,
        "review": cmd_review,
        "postmortem": cmd_postmortem,
        "eval": cmd_eval,
        "watch": cmd_watch,
        "mcp-scan": cmd_mcp_scan,
        "policy": {
            "backtest": cmd_policy_backtest,
            "diff": cmd_policy_diff,
            "coverage": cmd_policy_coverage,
        }.get(getattr(args, "policy_command", ""), cmd_policy),
        "dashboard": cmd_dashboard,
        "annotate": cmd_annotate,
        "token-budget": cmd_token_budget,
        "audit-tools": cmd_audit_tools,
        "curve": cmd_curve,
        "inflation": cmd_inflation,
        "a2a-tree": cmd_a2a_tree,
        "baseline": cmd_baseline,
        "drift": cmd_drift,
        "fingerprint": cmd_fingerprint,
        "tree": cmd_tree,
        "identity": cmd_identity,
        "workspace": cmd_workspace,
        "compliance": cmd_compliance,
        "compliance-report": cmd_compliance_report,
        "audit-readiness": cmd_audit_readiness,
        "approval": cmd_approval,
        "rbac": cmd_rbac,
        "apply": cmd_apply,
        "config-diff": cmd_config_diff,
        "auth": cmd_auth,
        "login": cmd_login,
        "logout": cmd_logout,
        "push": cmd_push,
        "optimize": cmd_optimize,
        "oncall": cmd_oncall,
        "freshness": cmd_freshness,
        "standup": cmd_standup,
        "mcp": cmd_mcp,
        "auto": cmd_auto,
        "budget-report": cmd_budget_report,
        "team-report": cmd_team_report,
        "org-report": cmd_org_report,
        "compare": cmd_compare,
        "freeze": cmd_freeze,
        "regression": cmd_regression,
        "config-watch": cmd_config_watch,
        "lint": cmd_lint,
        "retention": cmd_retention,
        "tenant": cmd_tenant,
        "backfill-meta": cmd_backfill_meta,
        "sample": cmd_sample,
        "server": cmd_server,
        "labs": cmd_labs,
        "update": cmd_update,
    }

    handler = handlers.get(args.command)
    if handler:
        _warn_if_deprecated(raw_argv, args.command)
        try:
            result = _run_with_product_telemetry(args, handler)
        except SystemExit as exc:
            _after_command(args, one_time_line, pending_notice, _normalise_exit_code(exc.code))
            raise
        _after_command(args, one_time_line, pending_notice, _normalise_exit_code(result))
        sys.exit(result)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
