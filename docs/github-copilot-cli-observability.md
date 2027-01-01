# GitHub Copilot CLI observability

agent-trace records the lifecycle events that GitHub Copilot CLI exposes through
hooks. You can install the Copilot plugin or install only the agent-trace hooks.
Do not use both at the same time because duplicate hooks can duplicate events.

## Capture limits

Copilot CLI does not expose assistant response text in the recorded stop hook.
It also does not expose model or token usage in the observed hook payloads.
The hooks cannot record those fields or hidden reasoning.
[`agent-strace import --enrich`](commands.md#enriching-a-copilot-hook-session)
adds the model and token usage, and with `--with-text` the response text, from
Copilot's own `events.jsonl` to a session the hooks captured. Hidden reasoning
stays out of reach.

The [capture matrix](capture-matrix.md#github-copilot-cli) names the Copilot CLI
release last exercised and lists the current provider gaps. Other releases can
behave differently.

## Install

Plugin installation adds hooks, a trace analyst agent, and a trace analysis
skill:

```bash
uv tool install agent-strace
copilot plugin marketplace add Siddhant-K-code/agent-trace
copilot plugin install agent-strace@agent-trace
```

For hooks without the plugin:

```bash
agent-strace setup --cli copilot
```

See the [Copilot plugin guide](copilot-plugin.md) for upgrade and uninstall
commands.

## Review captured sessions

```bash
agent-strace list
agent-strace health SESSION_ID
agent-strace replay SESSION_ID
agent-strace tree SESSION_ID
agent-strace stats SESSION_ID --include-subagents
```

Parent `subagentStart` and `subagentStop` events can link a `task` subagent
session to its parent. Sessions captured before those hooks were installed
remain unlinked.

## Known capture gaps

- The first prompt can arrive before the session-start event.
- A tool denied at the permission prompt can remain without a result or error.
- Before Copilot CLI 1.0.107, tool hooks have no call ID, so results are
  paired by tool name. From 1.0.107 they are paired by `toolCallId`.
- A shell command that exits non-zero is recorded as a tool result, not an
  error; the exit code is only in the result text.
- File and command activity is visible only when tool arguments or results
  contain it.
- Local Copilot plugins do not run in Copilot cloud agent. Repository hooks
  from `agent-strace setup --cli copilot-cloud` give partial, unverified
  coverage; see [Copilot cloud agent capture](copilot-cloud-agent.md).

Run `health` to see both observed trace defects and declared provider
limitations. A partial trace can still be reviewable, but it is not complete
evidence.

For reviewer-facing inspection, the shipped
[session evidence review](session-review-projection.md) is available in the
local dashboard and [VS Code extension](vscode.md#evidence-review).

## Related documentation

- [Copilot CLI plugin](copilot-plugin.md)
- [Copilot cloud agent capture](copilot-cloud-agent.md)
- [Copilot setup](setup.md#github-copilot-cli-hooks)
- [Capture matrix](capture-matrix.md#github-copilot-cli)
- [Evidence health](evidence-health.md)
- [VS Code evidence review](vscode.md#evidence-review)
