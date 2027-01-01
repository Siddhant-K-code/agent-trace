# VS Code extension

The **agent-strace** extension shows live session activity without leaving the editor. Works in VS Code, Cursor, and any Open VSX-compatible editor.

- [Open VSX](https://open-vsx.org/extension/Siddhant-K-code/agent-strace)
- [VS Marketplace](https://marketplace.visualstudio.com/items?itemName=Siddhant-K-code.agent-strace)

---

## Features

| Feature | Description |
|---|---|
| Status bar | Live cost, tool call count, and active tool name. Click to open the evidence review. |
| Gutter annotations | Blue border on files the agent read, amber on files it modified. Inline label shows read/write counts. |
| Evidence review | Ordered local evidence with capture identity, evidence health, gaps, raw fields, annotations, relationships, and reviewer filters. |
| Pause button | Stops the agent mid-session via SIGSTOP. Requires `agent-strace watch --agent-pid PID` running in a terminal. |
| Watchdog status bar | Elapsed time against a timeout and cost against a budget, redrawn every 5 seconds (configurable). It reads them from `watchdog_timeout_seconds` (or `max_duration_seconds`) and `watchdog_budget_dollars` (or `max_cost_dollars`) in the session's `meta.json`. `agent-strace` does not write these fields yet, so the item stays hidden. |
| Post-mortem viewer | Auto-opens when a session is killed by the watchdog. Shows kill reason, cost at death, and a copyable recovery context. |
| Session browser | Explorer sidebar tree listing all sessions. Select one to open its evidence review. |

---

## Setup

```bash
# 1. Install agent-strace
pip install agent-strace

# 2. Print the Claude Code hooks and add them to ~/.claude/settings.json (one-time)
agent-strace setup

# 3. Open your project in VS Code / Cursor
# The extension activates automatically when .agent-traces/ exists

# 4. Start Claude Code. The status bar item appears immediately.
```

The extension activates automatically when a `.agent-traces/` directory exists in the workspace root. No configuration required. For other agents, or hooks for every agent at once, see [Setup](setup.md).

---

## Commands

All commands are available from the Command Palette (`Cmd/Ctrl+Shift+P`):

| Command | Description |
|---|---|
| `agent-trace: Open Live Stream` | Open a window that reads server-sent events from `<agentTrace.collectorEndpoint>/events/stream`. Without an endpoint it asks you to set one. `agent-strace server` does not serve that path, so the window shows no events from it |
| `agent-trace: View Post-Mortem` | Open the watchdog post-mortem of a session. From the Command Palette it asks for the session ID. In the session browser it is an inline action on a session that has one |
| `agent-trace: Refresh Session Browser` | Reload the session list in the Explorer sidebar |
| `agent-trace: Reveal Session in Browser` | Reload the session browser. It does not select a session |
| `agent-trace: Pause Agent` | Send SIGSTOP to the agent process (requires `watch --agent-pid` running) |
| `agent-trace: Resume Agent` | Send SIGCONT to resume a paused agent (requires `watch` running) |
| `agent-trace: Open Evidence Review` | Open the review panel for the active or selected session |
| `agent-trace: Clear File Decorations` | Remove all gutter annotations from the editor |
| `agent-trace: Enable Product Telemetry` | Enable anonymous extension usage telemetry |
| `agent-trace: Disable Product Telemetry` | Opt out and delete the extension's anonymous ID |

---

## Pause / resume

The pause button requires `agent-strace watch` running in a separate terminal, with the agent's process ID:

```bash
# In a separate terminal, start the watcher with the agent's PID
agent-strace watch --agent-pid "$(pgrep -n claude)"

# Then use the Pause button in the Agent Trace Review panel,
# or run: agent-trace: Pause Agent from the command palette
```

When paused, the agent process receives SIGSTOP and freezes. Resume it with the Resume command while `agent-strace watch` runs. Pause and Resume signal only the agent process, and a command the agent is running goes on until it ends.

The Resume command only removes the pause request, and `watch` sends SIGCONT on its next poll. Without a running `watch`, the agent stays stopped, even though the status bar shows "resume requested". If `watch` stopped while it held a pause, it printed and wrote to the alert log (`.agent-traces/alerts.log`) how to resume the agent: `kill -CONT PID`, or `agent-strace approval approve REQUEST_ID` while an approval request is pending.

Pause shows a warning and does nothing if `agent-strace watch` is not running for the session (no heartbeat in the last 15 seconds), or if it was started without `--agent-pid` or has found that the agent's PID now belongs to another process, and so cannot signal the agent. The pause request file holds the session ID, so Resume and session end never clear another session's pause.

`watch` tracks who paused the agent. Resume only releases a pause that the editor started. A pause from a `pause` rule is handed to the editor when you run Pause Agent, so Pause then Resume releases it. A pause from a `require_approval` rule stays until the request is decided with `agent-strace approval`; Resume shows the pending request ID instead. After a denial the agent stays stopped and Pause then Resume releases it. A kill from `watch` ends any pause: it sends SIGCONT right after SIGTERM, so a stopped agent can shut down. After the kill, `watch` ignores Pause and Resume.

---

## Evidence review

The review panel works for the active session and for stored sessions selected in **Agent Trace Sessions**. It shows:

- session, provider, capture method, agent identity, start, end, and duration
- evidence-health status, observed reasons, declared provider limits, and unresolved links
- redaction mode and whether recorded content is full, mixed, redacted, or metadata-only
- ordered source event IDs, raw provider fields, parent and child links, annotations, and corrections
- filters for files, commands, tools, tests, failures, retries, recovery, privacy changes, and gaps

Missing, ambiguous, and wrong-type relationships stay unresolved. The extension does not invent a parent or terminal result.

A session resumed after it ended has no end or duration until it ends again.

When the session recorded a git branch or commit, the header ends with the next step, `Review what this session proved before you open a PR: agent-strace review <id>`. When `agentTrace.traceDir` is not `.agent-traces`, the command names it with `--trace-dir`. Run it from the workspace root. See [review](review.md).

The extension asks the installed `agent-strace` CLI for exact evidence health. If the CLI is unavailable, the panel still shows local structural relationship checks and reports health as unknown or partial.

For Claude Code and Codex sessions, **Verify live capture** runs the complete local `setup --verify --live` check against the selected session. The result stays in the panel and includes static hook setup plus recorded evidence.

### Keyboard navigation

| Key | Action |
|---|---|
| `J`, `K`, arrow keys | Move through visible evidence |
| `Enter` | Open or close raw provider fields |
| `/` | Focus evidence search |
| `Escape` | Clear search |

### Local actions

**Compare** runs the existing local `compare` command. **Save minimized share** writes a value-free local review ledger with verified capture identifiers and fixed annotation categories. Use `agent-strace share` for the canonical Evidence Packet. **Export OTLP JSON** calls the existing export path without an endpoint, so nothing is uploaded. Compare and Save minimized share use the session shown when you started them. If you switch sessions before Compare finishes, its result or error is dropped. If the selected session fails to load, the panel clears the previous review and hides these actions, and they refuse to run until a session loads.

---

## Settings

All settings are under `agentTrace.*` in VS Code settings:

| Setting | Default | Description |
|---|---|---|
| `agentTrace.traceDir` | `.agent-traces` | Path to trace directory, relative to workspace root |
| `agentTrace.collectorEndpoint` | `""` | Collector URL for **Open Live Stream** only. Everything else reads the local trace directory |
| `agentTrace.watchdogPollIntervalSeconds` | `5` | How often (in seconds) the watchdog status bar redraws elapsed time and cost |
| `agentTrace.sessionBrowserRefreshInterval` | `5` | How often (in seconds) the session browser refreshes |
| `agentTrace.showGutterAnnotations` | `true` | Show gutter icons on files the agent read or modified |
| `agentTrace.showInlineText` | `true` | Show inline read/write counts at the top of agent-touched files |
| `agentTrace.telemetry.enabled` | `true` | Send privacy-preserving anonymous extension usage events |

---

## Product telemetry

Anonymous extension telemetry is enabled by default. On first activation, the
extension displays a non-blocking disclosure and an immediate disable action.
Nothing is sent before that disclosure is shown unless telemetry was explicitly
enabled.
Disable it at any time with the `agentTrace.telemetry.enabled` application
setting or **agent-trace: Disable Product Telemetry**. The editor-wide telemetry
switch, `DO_NOT_TRACK=1`, and `AGENT_STRACE_TELEMETRY=0` are also respected.

The extension measures activation, fixed command names and outcomes, and
session success/duration with aggregate tool and error counts. It never sends
prompts, responses, event or trace contents, paths, repository data, session
IDs, command arguments, endpoints, usernames, hostnames, or exception messages.
PostHog person profiles and GeoIP enrichment are disabled. See
[Product telemetry](telemetry.md) for the exact schema.

---

## Post-mortem viewer

When `agent-strace watch` kills a session, a `watchdog-postmortem.json` is written to the session directory. The extension detects the new file and opens the post-mortem viewer. It does not open a file that was already there when the extension started; use **View Post-Mortem** for that one.

The viewer shows:
- Kill reason (timeout, budget, rule)
- Elapsed time and cost at death
- Last tool call and LLM response
- Recovery context (copyable, for pasting into a new session)

---

## Session browser

The session browser appears in the Explorer sidebar when `.agent-traces/` exists. It lists all sessions with timestamp, cost estimate, status, and agent name. Select a session to open the review panel. The panel remains available when no session is active.

---

## Release checks

The extension release workflow installs locked dependencies, runs lint, compiles TypeScript, runs extension tests, and then packages the VSIX. A separate job publishes that VSIX to the VS Code Marketplace and Open VSX with OIDC trusted publishing; no registry token is stored. See [extension trusted publishing setup](releases.md#extension-trusted-publishing-setup). The extension version remains independent from the Python package version. Release preparation must bump it in a separate release change when a new marketplace build is intended.
