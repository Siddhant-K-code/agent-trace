# Using agent-trace with Claude Code

## How it works

Claude Code has a [hooks system](https://code.claude.com/docs/en/hooks) that fires
events before and after every tool call. agent-trace registers hooks for these events
to capture the full session: every Bash command, file edit, file read, web fetch,
subagent spawn, and MCP tool call.

```
Claude Code agentic loop
  ├── UserPromptSubmit   → agent-strace hook user-prompt        (logs user prompt)
  ├── PreToolUse         → agent-strace hook pre-tool           (logs tool_call)
  ├── PostToolUse        → agent-strace hook post-tool          (logs tool_result)
  ├── PostToolUseFailure → agent-strace hook post-tool-failure  (logs error)
  ├── Stop               → agent-strace hook stop               (logs assistant response)
  ├── SessionStart       → agent-strace hook session-start      (starts trace)
  └── SessionEnd         → agent-strace hook session-end        (closes trace)
                               ↓
                         .agent-traces/
```

This captures the full conversation: user prompts, assistant responses, and all tool
calls. Claude Code's built-in tools (Bash, Edit, Write, Read, Agent, Grep, Glob,
WebFetch, WebSearch) and all MCP tools are traced.

## Setup

### 1. Install agent-trace

```bash
# With uv (recommended)
uv tool install agent-strace

# Or with pip
pip install agent-strace
```

### 2. Generate the hooks config

```bash
# Print the hooks JSON to add to a settings file
agent-strace setup

# Or write user-level Claude Code hooks that record in every git repository
agent-strace setup --global --cli claude
```

`agent-strace setup` prints the JSON you need to add to your settings file. It
does not edit any file. `agent-strace setup --global --cli claude` merges hooks
into `~/.claude/settings.json` itself, and those hooks record only inside git
repositories. Without `--cli claude`, `--global` writes hooks for every
supported agent. See [Global setup](https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/setup.md#global-setup).

The [Claude Code plugin](https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/claude-code-plugin.md)
installs the same hooks without editing settings. Use one of these, not both.

### 3. Add to Claude Code settings

**Per-project** (`.claude/settings.json`):

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          { "type": "command", "command": "agent-strace hook user-prompt" }
        ]
      }
    ],
    "PreToolUse": [
      {
        "matcher": "",
        "hooks": [
          { "type": "command", "command": "agent-strace hook pre-tool" }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "",
        "hooks": [
          { "type": "command", "command": "agent-strace hook post-tool" }
        ]
      }
    ],
    "PostToolUseFailure": [
      {
        "matcher": "",
        "hooks": [
          { "type": "command", "command": "agent-strace hook post-tool-failure" }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          { "type": "command", "command": "agent-strace hook stop" }
        ]
      }
    ],
    "SessionStart": [
      {
        "hooks": [
          { "type": "command", "command": "agent-strace hook session-start" }
        ]
      }
    ],
    "SessionEnd": [
      {
        "hooks": [
          { "type": "command", "command": "agent-strace hook session-end" }
        ]
      }
    ]
  }
}
```

**Global** (`~/.claude/settings.json`): same structure, traces every project.

### 4. Use Claude Code normally

Every tool call is now traced. Claude Code does not know the hooks exist.

### 5. Replay the session

```bash
# List all sessions
agent-strace list

# Replay the latest
agent-strace replay

# Show stats
agent-strace stats
```

## What gets captured

| Source | Trace event type | Data |
|---|---|---|
| User prompt | user_prompt | the text the user typed |
| Assistant response | assistant_response | Claude's final text response |
| `Bash` | tool_call / tool_result | command, output |
| `Edit` | tool_call / tool_result | file path, old/new text |
| `Write` | tool_call / tool_result | file path, content |
| `Read` | tool_call / tool_result | file path |
| `Agent` | tool_call / tool_result | subagent task |
| `Grep` | tool_call / tool_result | pattern, matches |
| `Glob` | tool_call / tool_result | pattern, files found |
| `WebFetch` | tool_call / tool_result | URL, response |
| `WebSearch` | tool_call / tool_result | query, results |
| `mcp__*` | tool_call / tool_result | any MCP server tool |

Failed tool calls are logged as `error` events with the failure message.

## Secret redaction

Secret redaction is on by default: API keys, tokens and credentials are
redacted before events are stored. `agent-strace setup --redact` prefixes each
hook command with `AGENT_TRACE_REDACT=1`. `agent-strace setup --no-redact`
prefixes `AGENT_TRACE_NO_REDACT=1`, which turns redaction off; use it for
trusted local traces only. See [Security](https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/security.md).

## Trace storage

Traces are stored in `.agent-traces/` in the directory Claude Code works in,
or in `AGENT_TRACE_DIR` when it is set. Each session gets a directory with
`meta.json` and `events.ndjson`. The store writes its own `.gitignore`, so git
ignores the traces.

## Comparison with MCP proxy mode

| | Hooks mode | MCP proxy mode |
|---|---|---|
| What it captures | All Claude Code tool calls | Only MCP server messages |
| Setup | Add hooks to settings.json | Wrap MCP server command |
| Works with | Claude Code only | Any MCP client |
| Overhead | One process spawn per tool call | Persistent proxy process |

Use hooks mode when you want the full picture of a Claude Code session.
Use MCP proxy mode when you want to trace a specific MCP server across any client.
