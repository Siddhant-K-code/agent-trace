# GitHub Copilot CLI plugin

The `agent-strace` Copilot CLI plugin records lifecycle events and adds a trace
analyst agent and skill for investigating sessions. It does not register the
[MCP server](mcp.md); add that separately.

## Install

Install the zero-dependency Python CLI first so the plugin hooks can invoke it:

```bash
uv tool install agent-strace
# or: pip install agent-strace
```

Add this repository as a marketplace, then install its plugin:

```bash
copilot plugin marketplace add Siddhant-K-code/agent-trace
copilot plugin install agent-strace@agent-trace
```

Restart Copilot CLI after installation. Do not also install the hooks with
`agent-strace setup --cli copilot`; both approaches register the same hooks and
would record duplicate events. When this plugin is installed and enabled,
`agent-strace setup --cli copilot` skips writing `~/.copilot/hooks/agent-strace.json`
and tells you to remove that file if an earlier setup created it.
While the plugin is installed, setup does not apply `--redact`,
`--no-redact` or [`--code-state`](setup.md#code-state-around-checks) to
Copilot CLI and says so. The plugin hooks do not record code state, so `review`
cannot tell which code a test ran on. To use any of these flags, uninstall the
plugin first.

## Verify

```bash
copilot plugin list
agent-strace --version
```

In an interactive Copilot CLI session, use `/agent` to select
`agent-strace:trace-analyst` or run `/skills list` to confirm the `agent-strace`
skill loaded. New sessions are written to `.agent-traces/` in the working
directory.

`agent-strace setup --verify` does not check Copilot CLI. To see whether the
plugin's hooks are found, run `agent-strace setup --verify --global --cli copilot`.
It reports `plugin` with the installed plugin directory. See the
[capture matrix](capture-matrix.md#github-copilot-cli) for what each hook
records, and [Copilot CLI observability](github-copilot-cli-observability.md)
for the capture gaps.

## Use

Ask Copilot to analyze the latest agent trace, or run commands directly:

```bash
agent-strace list
agent-strace replay
agent-strace explain
agent-strace timeline
agent-strace lint
```

The skill and the trace analyst also cover the step before a pull request
opens: `agent-strace review --format markdown` for the PR body, and
`agent-strace share --dry-run` before writing an evidence packet. See
[review.md](review.md).

The hooks capture session starts and ends, prompts, successful and failed tool
calls, agent-stop events, and subagent starts and stops exposed by Copilot CLI.
Subagents started with the `task` tool are linked to their parent session, so
`agent-strace tree` shows them. Secret redaction remains enabled by default.

Plugins installed before the subagent hooks were added do not register them.
Upgrade agent-strace, run `copilot plugin marketplace update agent-trace` and
`copilot plugin update agent-strace`, then restart Copilot CLI. An older
agent-strace rejects the new hook names with "Unknown hook event"; in a test
`copilot -p` run, Copilot CLI 1.0.103-0 ignored the failed hooks and finished
normally. Sessions
captured before the update stay unlinked.

## Develop locally

From a clone of this repository:

```bash
pip install -e .
copilot plugin marketplace add "$PWD"
copilot plugin install agent-strace@agent-trace
```

The repository ships the Copilot plugin twice, plus a separate Codex package:

| Package | Manifest | Agent | Hooks | Used by |
|---|---|---|---|---|
| Repo root | `plugin.json` (legacy) | `agents/` | `hooks.json` | This repo's marketplace, all Copilot CLI versions |
| `plugins/agent-strace/` | `plugin.json` ([Agent Plugins 1.0](https://github.com/agentplugins/agent-plugins-spec/blob/main/spec/1.0.0.md)) | `com.github.copilot/agents/` | `com.github.copilot/hooks/hooks.json` | Marketplaces that require Agent Plugins 1.0 |
| `plugins/agent-strace-codex/` | `.codex-plugin/plugin.json` | none | `hooks/hooks.json` | OpenAI Codex only; see the [Codex plugin guide](codex-plugin.md) |

The repo root is also the Claude Code plugin (`.claude-plugin/`, `hooks/hooks.json`). The root `plugin.json` names `hooks.json` explicitly, so Copilot CLI never falls back to the Claude-format `hooks/hooks.json`. Codex reads `.agents/plugins/marketplace.json`, which lists only the Codex package. No package registers the MCP server: plugin MCP servers start in the plugin directory, not your project, so they would read the wrong `.agent-traces/`.

`plugins/agent-strace/` holds copies of `skills/`, `agents/`, and `hooks.json`. Edit both copies together; `tests/test_plugin.py` checks them. `plugins/agent-strace-codex/skills/` holds a third copy of the skill, which `tests/test_codex_plugin.py` checks.

Copilot caches installed plugin components. Run
`copilot plugin marketplace update agent-trace` followed by
`copilot plugin update agent-strace` after changing the manifest, hooks, agent,
or skill.

## Uninstall

```bash
copilot plugin uninstall agent-strace
```

Locally installed plugins run only in Copilot CLI. Copilot cloud agent does not
load plugins installed on a developer machine. For partial cloud agent capture
through repository hooks, see [Copilot cloud agent capture](copilot-cloud-agent.md).
