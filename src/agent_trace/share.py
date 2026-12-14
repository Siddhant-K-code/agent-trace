"""Portable HTML evidence packet generator.

Produces a self-contained HTML file from a session trace. No external
dependencies, no CDN links, no web fonts: all CSS and JS are inlined. The
page uses the shared look in :mod:`agent_trace.html_view`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

from .cost import cost_inputs_captured, estimate_cost
from .disclosure import (
    DisclosurePreview,
    NonObjectEventDataError,
    require_object_event_data,
)
from .event_data import (
    UnusableTimestampError,
    require_usable_session_times,
    require_usable_timestamps,
)
from .evidence_packet import EvidencePacket, build_evidence_packet
from .explain import ExplainResult, build_phases
from .html_view import (
    SHARE_JS,
    Health,
    SessionView,
    agent_title,
    build_view,
    esc,
    fmt_date,
    fmt_duration,
    plural,
    render_checks,
    render_cover,
    render_status,
    render_footer,
    render_glance,
    render_health_pill,
    render_notice,
    render_panel,
    render_skyline,
    render_trace,
    session_tagline,
    status_pill,
)
from .html_view import page as html_page
from .models import usable_count, usable_number, usable_text
from .store import TraceStore
from .subagent import build_tree, aggregate_stats, SessionNode


def _esc(text: object) -> str:
    return esc(text)


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------

def _render_subagent_tree_html(tree: "SessionNode", stats: object) -> str:
    """Render the subagent hierarchy section for the share HTML.

    The counts, the duration and the depth come from each session's
    meta.json, which can hold any JSON value. One that is not a usable
    number shows as 0. The totals in *stats* go through _esc().
    """

    def _node_html(node: "SessionNode") -> str:
        sid = node.meta.session_id[:12]
        dur = (usable_number(node.meta.total_duration_ms) or 0) / 1000
        errors = usable_count(node.meta.errors)
        err_tag = f'<span class="tag">{errors} errors</span>' if errors else ""
        children = "".join(_node_html(child) for child in node.children)
        children_html = f'<ol class="agents">{children}</ol>' if children else ""
        return (
            f'<li><div class="agent"><span><span class="agent-id">{_esc(sid)}</span> '
            f'<span class="small">depth {usable_count(node.meta.depth)}</span>{err_tag}</span>'
            f'<span class="small">{dur:.1f}s / {usable_count(node.meta.tool_calls)} tools'
            f' / {usable_count(node.meta.total_tokens):,} tokens</span></div>{children_html}</li>'
        )

    agg = stats
    errors = getattr(agg, "errors", 0)
    errors_html = f' / <span class="tag">{_esc(errors)} errors</span>' if errors else ""
    return f"""
<section class="section" id="subagents">
  <h2>Subagents.</h2>
  <p class="lede">
    {_esc(getattr(agg, "session_count", 1))} sessions /
    {_esc(getattr(agg, "tool_calls", 0))} tool calls in all /
    {getattr(agg, "total_tokens", 0):,} tokens{errors_html}
  </p>
  <ol class="agents">{_node_html(tree)}</ol>
</section>"""


def _packet_explain(packet: EvidencePacket) -> ExplainResult:
    events = list(packet.events)
    base_ts = events[0].timestamp if events else packet.meta.started_at
    phases = build_phases(events, base_ts)
    for phase in phases:
        if not phase.name:
            phase.name = f"Phase {phase.index}"
    duration = (usable_number(packet.meta.total_duration_ms) or 0) / 1000
    return ExplainResult(
        session_id=packet.meta.session_id,
        total_duration=duration,
        total_events=len(events),
        phases=phases,
        total_retries=packet.behavior.retry_count,
        wasted_seconds=sum(phase.duration for phase in phases if phase.failed),
    )


_BEHAVIOR_ROWS = (
    ("Failure events", "failure_event_count"),
    ("Failed operations", "failed_operation_count"),
    ("Retries", "retry_count"),
    ("Recovery attempts", "recovery_attempt_count"),
    ("Recovered operations", "recovered_operation_count"),
    ("Unresolved failed operations", "unresolved_failed_operation_count"),
    ("Orphan outcomes", "orphan_outcome_count"),
    ("Ambiguous outcomes", "ambiguous_outcome_count"),
    ("Duplicate call ID events", "duplicate_call_id_event_count"),
    ("Operations without outcomes", "unobserved_operation_count"),
)

_LABEL_TONES = {"root-cause": "brick", "decision": "river", "retry": "sun", "fix": "green"}


def _label_html(label: str) -> str:
    if not label:
        return ""
    return f'<span class="label label-{_LABEL_TONES.get(label, "ink")}">{_esc(label)}</span>'


def _render_bookmarks(packet: EvidencePacket, view: SessionView) -> str:
    if not packet.annotations:
        return ""
    items = []
    for ann in packet.annotations:
        note = ann.note[:200] if ann.note else ann.annotation_id
        author = f'<span class="small"> by {_esc(ann.author)}</span>' if ann.author else ""
        inner = f'{_label_html(ann.label)}<span class="bm-note">{_esc(note)}</span>{author}'
        key = view.step_of_event.get(ann.event_id, "")
        if key:
            items.append(f'<li><a class="bm" href="#p-{key}" data-goto="{key}">{inner}</a></li>')
        else:
            items.append(f'<li><div class="bm">{inner}</div></li>')
    return f"""
<section class="section" id="notes">
  <h2>Notes on this session.</h2>
  <p class="lede">Annotations a reviewer added to the trace. Select one to open its step.</p>
  <ol class="bookmarks">{"".join(items)}</ol>
</section>"""


def _panel_notes(packet: EvidencePacket, view: SessionView) -> dict[str, str]:
    notes: dict[str, list[str]] = {}
    for ann in packet.annotations:
        key = view.step_of_event.get(ann.event_id, "")
        if key:
            notes.setdefault(key, []).append(
                f'<li class="note">{_label_html(ann.label)}{_esc(ann.note or ann.annotation_id)}</li>'
            )
    return {key: f'<ul class="notes">{"".join(items)}</ul>' for key, items in notes.items()}


def _render_cost(cost_result, explain: ExplainResult, view: SessionView, content_included: bool,
                 total_cost_str: str, wasted_cost: float) -> str:
    if not (cost_result and cost_result.phase_costs):
        return ""
    labels = {turn.index: turn.label for turn in view.turns}
    rows = ""
    for pc in cost_result.phase_costs:
        phase_name = pc.phase_name
        if not content_included and 0 < pc.phase_index <= len(explain.phases):
            phase_name = explain.phases[pc.phase_index - 1].name
        failed = ' class="is-failed"' if pc.failed else ""
        wasted = '<span class="tag">Wasted</span>' if pc.failed else ""
        rows += (
            f"<tr{failed}><td>{_esc(labels.get(pc.phase_index, f'Turn {pc.phase_index}'))}</td><td>{_esc(phase_name[:60])}{wasted}</td>"
            f'<td class="num">{pc.input_tokens:,}</td><td class="num">{pc.output_tokens:,}</td>'
            f'<td class="num">${pc.cost_dollars:.4f}</td></tr>'
        )
    wasted_html = f" Wasted on failed turns: <b>${wasted_cost:.4f}</b>." if wasted_cost > 0 else ""
    return f"""
<section class="section" id="cost">
  <h2>Estimated cost, by turn.</h2>
  <p class="lede">From the model names and token counts the trace records.</p>
  <table class="table">
    <thead><tr><th>Turn</th><th>Started with</th><th class="num">Input tokens</th><th class="num">Output tokens</th><th class="num">Cost</th></tr></thead>
    <tbody>{rows}</tbody>
  </table>
  <p class="total">Total: {cost_result.input_tokens:,} input and {cost_result.output_tokens:,} output tokens, <b>{total_cost_str}</b>.{wasted_html}</p>
</section>"""


def _render_evidence(packet: EvidencePacket, meta_items: list[tuple[str, str]],
                     manifest_json: str) -> str:
    facts = "".join(
        f"<dt>{_esc(label)}</dt><dd>{_esc(value)}</dd>" for label, value in meta_items
    )
    behavior = "".join(
        f'<tr><td>{_esc(label)}</td><td class="num">{getattr(packet.behavior, name)}</td></tr>'
        for label, name in _BEHAVIOR_ROWS
    )
    privacy = packet.manifest["privacy"]
    disclosure = (
        ("Content", privacy["content"]),
        ("Annotations", privacy["annotations"]),
        ("Redaction", privacy["redaction"]["mode"]),
        ("Anonymization", privacy["anonymization"]["mode"]),
    )
    disclosure_html = "".join(
        f"<dt>{_esc(label)}</dt><dd>{_esc(value)}</dd>" for label, value in disclosure
    )
    return f"""
<section class="section" id="evidence">
  <h2>How this packet was made.</h2>
  <p class="lede">The record this packet keeps about itself, for audit.</p>
  <dl class="facts-table">{facts}</dl>
  <details class="more">
    <summary>Failure, retry and recovery counts</summary>
    <div><table class="table"><tbody>{behavior}</tbody></table></div>
  </details>
  <details class="more">
    <summary>Disclosure manifest, schema {_esc(packet.manifest["schema"])} v{packet.manifest["schema_version"]}</summary>
    <div>
      <dl class="facts-table">{disclosure_html}</dl>
      <div class="box" style="margin-top:14px"><pre class="code">{_esc(manifest_json)}</pre></div>
    </div>
  </details>
</section>"""


# ---------------------------------------------------------------------------
# HTML assembly
# ---------------------------------------------------------------------------

def render_html(
    store: TraceStore,
    session_id: str,
    postmortem_html: str = "",
    *,
    include_content: bool = False,
    packet: EvidencePacket | None = None,
) -> str:
    packet = packet or build_evidence_packet(
        store,
        session_id,
        include_content=include_content,
    )
    content_included = packet.preview.mode == "include_content"
    if postmortem_html and not content_included:
        raise ValueError("postmortem HTML requires include_content mode")
    meta = packet.meta
    events = list(packet.events)
    require_object_event_data(events)
    explain = _packet_explain(packet)

    cost_result = None
    total_cost_str = "not captured"
    wasted_cost = 0.0
    try:
        if cost_inputs_captured(store.load_events(session_id)):
            cost_result = estimate_cost(store, session_id)
            total_cost_str = f"${cost_result.total_cost:.4f}"
            wasted_cost = cost_result.wasted_cost
    except Exception:
        cost_result = None
        total_cost_str = "n/a"
        wasted_cost = 0.0

    started = datetime.fromtimestamp(meta.started_at, tz=timezone.utc)
    duration = (usable_number(meta.total_duration_ms) or 0.0) / 1000
    status = "FAILED" if any(p.failed for p in explain.phases) else "OK"
    provenance = packet.manifest["provenance"]
    entire = provenance.get("entire_checkpoint") or {}
    not_recorded = set(entire.get("not_recorded") or ())

    def recorded(field: str, value: str) -> str:
        return "not recorded" if field in not_recorded else value

    # The packet's record of itself, in the evidence section.
    meta_items = [
        ("Session", meta.session_id),
        ("Mode", packet.preview.mode),
        ("Evidence source", provenance.get("evidence_source") or "unknown"),
        ("Started", recorded("started_at", started.strftime("%Y-%m-%d %H:%M:%S UTC"))),
        ("Duration", recorded("duration", f"{duration:.1f}s")),
        ("Events", str(len(events))),
        ("Tool calls", recorded("tool_calls", str(usable_count(meta.tool_calls)))),
        ("LLM requests", recorded("llm_requests", str(usable_count(meta.llm_requests)))),
        ("Errors", recorded("errors", str(usable_count(meta.errors)))),
        ("Est. cost", total_cost_str),
        ("Status", status),
        ("Evidence health", packet.health.result.status.value),
        ("Provider", packet.health.result.provider or "unknown"),
        ("Capture", packet.health.result.capture_method or "unknown"),
        ("Redaction", packet.health.redaction.mode),
    ]
    links = [
        (label, ", ".join(entire.get(key) or ()))
        for label, key in (("Checkpoint", "checkpoint_ids"), ("Commits", "commits"))
    ]
    meta_items[3:3] = [(label, value) for label, value in links if value]
    agent = usable_text(meta.agent_name)
    if content_included and (agent or "agent" in not_recorded):
        meta_items.insert(1, ("Agent", agent or "not recorded"))

    view = build_view(events, content=content_included, behavior=packet.behavior)
    if "duration" not in not_recorded and duration > 0:
        view.recorded_seconds = duration
    health_manifest = packet.manifest["evidence_health"]
    health = Health(
        status=health_manifest["status"],
        reasons=[
            (str(r.get("code", "")), str(r.get("message") or ""))
            for r in health_manifest["reasons"]
        ],
        provider=str(provenance.get("provider") or ""),
        capture=str(provenance.get("capture_method") or ""),
        source=str(provenance.get("evidence_source") or "unknown"),
    )
    status_text, status_tone = status_pill(view)
    if status == "FAILED" and status_tone == "green":
        status_text, status_tone = "Failed", "brick"
    started_text = recorded("started_at", fmt_date(meta.started_at))
    cover = render_cover(
        running=("agent-strace evidence packet", meta.session_id),
        mode="Full content" if content_included else "Privacy-minimized",
        title=agent_title(
            agent if content_included and agent else packet.health.result.provider or ""
        ),
        tagline=session_tagline(view),
        pills=(
            ("Start time not recorded" if started_text == "not recorded" else started_text, "sun"),
            render_status(view, status_text, status_tone),
            render_health_pill(health),
        ),
        stats=(
            ("Duration", recorded("duration", fmt_duration(duration))),
            ("Turns", f"{sum(1 for turn in view.turns if turn.prompted):,}"),
            ("Tool calls", recorded("tool_calls", f"{usable_count(meta.tool_calls):,}")),
            ("Errors", recorded("errors", f"{usable_count(meta.errors):,}")),
            ("Est. cost", total_cost_str),
        ),
        skyline=render_skyline(view),
    )

    checks = render_checks(view, health)

    notes = _panel_notes(packet, view)
    panels = "".join(render_panel(view, step, notes.get(step.key, "")) for step in view.steps)

    tree_html = ""
    if content_included:
        try:
            tree = build_tree(store, session_id)
            if tree.children:
                tree_html = _render_subagent_tree_html(tree, aggregate_stats(tree))
        except Exception:
            pass

    manifest_json = json.dumps(
        packet.manifest,
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    ).replace("</", "<\\/")
    generated = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    version = packet.manifest["tool"]["version"]

    body = f"""{cover}
<main class="wrap">
{render_notice(content_included)}
{postmortem_html}
{render_glance(view)}
{checks}
{_render_bookmarks(packet, view)}
{render_trace(view, panels)}
{_render_cost(cost_result, explain, view, content_included, total_cost_str, wasted_cost)}
{tree_html}
{_render_evidence(packet, meta_items, manifest_json)}
<script type="application/json" id="agent-evidence-manifest">{manifest_json}</script>
{render_footer(("agent-strace evidence packet", f"Generated {generated}", plural(len(events), "event")), f"agent-strace {version}")}
</main>"""
    return html_page(f"agent-trace: {meta.session_id}", body, SHARE_JS)


# ---------------------------------------------------------------------------
# Disclosure preview (--dry-run)
# ---------------------------------------------------------------------------

_DISCLOSURE_TEXT_ROWS = (
    ("events", "event_count"),
    ("prompts", "prompt_count"),
    ("responses", "response_count"),
    ("tool inputs", "tool_input_count"),
    ("tool results", "tool_result_count"),
    ("command-bearing events", "command_count"),
    ("path-bearing events", "path_count"),
    ("included annotations", "annotation_count"),
    ("source annotations", "source_annotation_count"),
    ("omitted annotations", "omitted_annotation_count"),
    ("content-rich events", "content_rich_event_count"),
    ("minimized content-rich events", "minimized_content_rich_event_count"),
    ("redacted events", "redacted_event_count"),
    ("unredacted content-rich events", "unredacted_content_rich_event_count"),
    ("sensitive-field warnings", "unresolved_sensitive_field_warning_count"),
    ("anonymization actions", "anonymization_action_count"),
    ("known evidence gaps", "known_gap_count"),
)


def build_share_disclosure_preview(
    store: TraceStore,
    session_id: str,
    *,
    include_content: bool = False,
) -> DisclosurePreview:
    """Count what the selected share mode would disclose."""
    return build_evidence_packet(
        store,
        session_id,
        include_content=include_content,
    ).preview


def format_disclosure_preview(session_id: str, preview: DisclosurePreview) -> str:
    """Render a disclosure preview as text. Prints counts, never values."""
    counts = preview.to_dict()
    width = max(len(label) for label, _ in _DISCLOSURE_TEXT_ROWS) + 1
    lines = [
        "Share disclosure preview (dry run): no HTML written or opened.",
        f"Session: {session_id}",
        f"Mode: {preview.mode}",
        f"Evidence health: {preview.evidence_health_status}",
        f"Provider: {preview.provider}",
        f"Capture method: {preview.capture_method}",
        f"Capture matrix: {preview.capture_matrix_version}",
        f"Redaction: {preview.redaction_mode}",
        f"Anonymization: {preview.anonymization_mode}",
        "",
    ]
    lines.extend(
        f"  {label + ':':<{width}}  {counts[key]}" for label, key in _DISCLOSURE_TEXT_ROWS
    )
    lines.extend([
        "",
        "Included field categories:",
        *(f"  - {category}" for category in preview.included_field_categories),
        "",
        "Omitted field categories:",
        *(
            (f"  - {category}" for category in preview.omitted_field_categories)
            if preview.omitted_field_categories
            else ("  - none",)
        ),
        "",
        "Warnings:",
        *(f"  - {warning}" for warning in preview.warnings),
        "",
        "Counts only. No prompt, response, command, path, result, or annotation text is shown.",
        "Re-run without --dry-run to write the selected evidence packet.",
    ])
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI handler
# ---------------------------------------------------------------------------

def cmd_share(args: argparse.Namespace) -> int:
    dry_run = getattr(args, "dry_run", False)
    preview_format = getattr(args, "format", None)
    include_content = bool(getattr(args, "include_content", False))
    if preview_format is not None and not dry_run:
        sys.stderr.write("Error: --format requires --dry-run\n")
        return 1

    if getattr(args, "assignment", False):
        if include_content:
            sys.stderr.write(
                "Error: --include-content cannot be combined with --assignment; "
                "assignment bundles use their own privacy format\n"
            )
            return 1
        if dry_run:
            sys.stderr.write(
                "Error: --dry-run previews ordinary share HTML and cannot be combined "
                "with --assignment\n"
            )
            return 1
        assignment_store = TraceStore(args.trace_dir)
        assignment_session_id = args.session_id or assignment_store.get_latest_session_id()
        if assignment_session_id:
            assignment_full_id = assignment_store.find_session(assignment_session_id)
            if assignment_full_id:
                try:
                    require_object_event_data(
                        assignment_store.load_events(assignment_full_id)
                    )
                except NonObjectEventDataError:
                    sys.stderr.write("Error: session event data must be an object\n")
                    return 1
        from .assignment import cmd_share_assignment
        return cmd_share_assignment(args)

    store = TraceStore(args.trace_dir)

    session_id = args.session_id
    if not session_id:
        session_id = store.get_latest_session_id()
    if not session_id:
        sys.stderr.write("No sessions found.\n")
        return 1
    full_id = store.find_session(session_id)
    if not full_id:
        sys.stderr.write(f"Session not found: {session_id}\n")
        return 1

    # One check before any mode runs, so --dry-run refuses exactly the sessions
    # that share refuses, and nothing is written, printed, or opened.
    try:
        events = store.load_events(full_id)
        require_object_event_data(events)
        require_usable_timestamps(events)
        require_usable_session_times(store.load_meta(full_id))
    except (NonObjectEventDataError, UnusableTimestampError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    if getattr(args, "postmortem", False) and not include_content:
        sys.stderr.write(
            "Error: --postmortem includes content-rich values and now requires "
            "--include-content. The default packet already preserves value-free "
            "failure, retry, and recovery signals.\n"
        )
        return 1

    try:
        packet = build_evidence_packet(
            store,
            full_id,
            include_content=include_content,
        )
    except (TypeError, ValueError) as exc:
        sys.stderr.write(f"Error: could not build evidence packet: {exc}\n")
        return 1

    if dry_run:
        preview = packet.preview
        if preview_format == "json":
            payload = {"session_id": full_id, **preview.to_dict()}
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        else:
            sys.stdout.write(format_disclosure_preview(full_id, preview))
        ignored = [
            flag
            for flag, attr in (("--output", "output"), ("--stdout", "stdout"), ("--open", "open"))
            if getattr(args, attr, None)
        ]
        if ignored:
            sys.stderr.write(
                f"Note: --dry-run ignores {', '.join(ignored)}; no HTML was written or opened.\n"
            )
        return 0

    postmortem_html = ""
    if getattr(args, "postmortem", False):
        from .postmortem import analyze_session, render_postmortem_html
        report = analyze_session(store, full_id)
        postmortem_html = render_postmortem_html(report)

    content = render_html(
        store,
        full_id,
        postmortem_html=postmortem_html,
        include_content=include_content,
        packet=packet,
    )

    if getattr(args, "stdout", False):
        if include_content:
            sys.stderr.write(
                "Warning: writing a full-content evidence packet to stdout; "
                "review it for sensitive values before sharing.\n"
            )
        else:
            sys.stderr.write(
                "Writing a privacy-minimized evidence packet. Use --include-content "
                "only when a full replay is required.\n"
            )
        sys.stdout.write(content)
        return 0

    out_path = getattr(args, "output", None) or f"session-{full_id[:12]}.html"
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(content)

    size_kb = len(content.encode()) // 1024
    mode_label = "full-content" if include_content else "privacy-minimized"
    sys.stderr.write(f"Created {mode_label} evidence packet: {out_path} ({size_kb}KB)\n")
    if include_content:
        sys.stderr.write(
            "Warning: this packet may contain sensitive values. Review it before sharing.\n"
        )
    else:
        sys.stderr.write(
            "For the legacy full replay, re-run with --include-content.\n"
        )

    if getattr(args, "open", False):
        try:
            if sys.platform == "darwin":
                subprocess.run(["open", out_path], check=False)
            elif sys.platform.startswith("linux"):
                subprocess.run(["xdg-open", out_path], check=False)
            elif sys.platform == "win32":
                os.startfile(out_path)  # type: ignore[attr-defined]
        except Exception:
            pass

    return 0
