# agent-trace for VS Code

Live session overlay for [agent-trace](https://github.com/Siddhant-K-code/agent-trace). See what your agent is doing without leaving the editor.

Works in VS Code, Cursor, and any Open VSX-compatible editor.

## Features

**Status bar** — live cost, tool call count, and active tool name, updated on every event. Click to open the evidence review.

```
$(pulse) agent  $0.0042  47 calls  [Read]
```

**Gutter annotations** — files the agent has read or modified get a colored left border and inline label.

```
src/auth/middleware.ts  ← agent read 3×, modified 1× this session
src/db/schema.ts        ← agent read 1× this session
```

**Evidence review**: the Agent Trace Review view in the Explorer sidebar shows the active or selected session's events in order, with evidence health, gaps, raw fields and reviewer filters. See [Evidence review](https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/vscode.md#evidence-review).

**Session browser**: the Agent Trace Sessions tree in the Explorer sidebar lists sessions by day, with each one's status, short ID, estimated cost and agent name. Click a session to open it in the evidence review.

**Post-mortem viewer** — when `agent-strace watch` kills a session (timeout, budget, or rule), the viewer opens automatically. Shows kill reason, cost at death, last tool call, and a copyable recovery context for pasting into a new session.

**Pause button** — stop the agent mid-session without killing it. Sends SIGSTOP to the agent process via `agent-strace watch`. Resume resumes it.

## Requirements

- [agent-strace](https://pypi.org/project/agent-strace/) installed: `pip install agent-strace` or `uv tool install agent-strace`
- A session recorded by agent-strace hooks or plugins ([setup](https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/setup.md) for Claude Code, Codex, Copilot CLI and other agents) or by `agent-strace record` (MCP proxy)

The extension activates automatically when a `.agent-traces/` directory exists in the workspace root.

## Setup

```bash
# 1. Install agent-strace
pip install agent-strace

# 2. Print the Claude Code hooks and add them to ~/.claude/settings.json (one-time)
agent-strace setup

# 3. Open your project in VS Code / Cursor
# Extension activates automatically when .agent-traces/ exists

# 4. Start Claude Code — status bar appears immediately
```

## Commands

All commands are available from the Command Palette (`Cmd/Ctrl+Shift+P`):

| Command | Description |
|---|---|
| `agent-trace: Open Live Stream` | Open a window that reads server-sent events from `<agentTrace.collectorEndpoint>/events/stream`. `agent-strace server` does not serve that path, so it shows no events from it |
| `agent-trace: Open Evidence Review` | Open the Agent Trace Review view for the active or selected session |
| `agent-trace: View Post-Mortem` | Open a session's watchdog post-mortem. From the Command Palette it asks for the session ID |
| `agent-trace: Refresh Session Browser` | Reload the session list |
| `agent-trace: Reveal Session in Browser` | Reload the session browser. It does not select a session |
| `agent-trace: Pause Agent` | Send SIGSTOP to the agent (requires `watch --agent-pid` running) |
| `agent-trace: Resume Agent` | Send SIGCONT to resume a paused agent (requires `watch` running) |
| `agent-trace: Clear File Decorations` | Remove all gutter annotations from the editor |
| `agent-trace: Enable Product Telemetry` | Enable anonymous extension usage telemetry |
| `agent-trace: Disable Product Telemetry` | Opt out and delete the extension's anonymous ID |

## Watchdog integration

Run `agent-strace watch` alongside your session to enable the pause button and post-mortem viewer. Pass the agent's PID so watch can stop and kill it:

```bash
# Kill session after 30 minutes or $5 spend
agent-strace watch --agent-pid "$(pgrep -n claude)" --timeout 30m --budget 5.00 --on-violation kill
```

When the watchdog kills a session, the post-mortem viewer opens automatically. The "Copy recovery context" button copies a summary you can paste into a new session to resume where the agent left off.

## Configuration

| Setting | Default | Description |
|---|---|---|
| `agentTrace.traceDir` | `.agent-traces` | Path to trace store, relative to workspace root |
| `agentTrace.collectorEndpoint` | `""` | Collector URL for Open Live Stream only. Everything else reads the local trace directory |
| `agentTrace.watchdogPollIntervalSeconds` | `5` | How often (seconds) the watchdog status bar redraws elapsed time and cost |
| `agentTrace.sessionBrowserRefreshInterval` | `5` | How often (seconds) the session browser refreshes |
| `agentTrace.showGutterAnnotations` | `true` | Gutter icons on agent-touched files |
| `agentTrace.showInlineText` | `true` | Inline read/write counts at top of file |
| `agentTrace.telemetry.enabled` | `true` | Send privacy-preserving anonymous extension usage events |

## Product telemetry

Anonymous extension telemetry is enabled by default with a one-time,
non-blocking disclosure, and nothing is sent before that disclosure is shown
unless telemetry was explicitly enabled. Disable it using
`agentTrace.telemetry.enabled`, the Command Palette, VS Code's editor-wide
telemetry switch, `DO_NOT_TRACK=1`, or `AGENT_STRACE_TELEMETRY=0`.

The extension sends activation, fixed command names/outcomes, and session
success/duration with aggregate tool/error counts. It never sends prompts,
responses, trace contents, paths, repository data, session IDs, command
arguments, endpoints, usernames, hostnames, or exception messages. See the
[full telemetry schema](../docs/telemetry.md).

## How it works

The extension watches `.agent-traces/.active-session` for the current session ID, then tails `events.ndjson` for new events using `fs.watch`. No polling when idle and no new processes. Its only outbound network path, other than an explicitly configured live-stream collector, is the documented best-effort anonymous product telemetry above.

Pause works by writing the session ID to `.agent-traces/.pause-request`. `agent-strace watch` checks this file on every poll cycle and sends SIGSTOP / SIGCONT to the agent PID. Pause needs a running `watch --agent-pid PID` for the session. Resume also needs a running `watch`, and without it the agent stays stopped. A pause held by a `require_approval` rule is released only by the approval decision or a watch kill.

The post-mortem viewer reads `watchdog-postmortem.json` from the session directory, written by `agent-strace watch` on kill.
