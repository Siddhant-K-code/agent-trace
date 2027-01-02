# MCP server

`agent-strace mcp` runs a local MCP server over stdio. It lets an agent query the sessions agent-strace has already recorded. It makes no network calls and does not write to the trace store: it opens the store read-only, so it does not create `.agent-traces/` or its `.gitignore`, and it leaves interrupted tag or delete journals for the next writing command to recover. The one exception is [`--feedback`](#feedback), which you turn on yourself and which writes one local file next to the sessions, never inside one.

Registry name: `io.github.Siddhant-K-code/agent-trace` (PyPI package `agent-strace`). See [MCP Registry publishing](#mcp-registry-publishing).

## Tools

| Tool | Returns |
|---|---|
| `list_sessions` | Sessions with tool calls, LLM requests, errors, tokens, estimated cost |
| `get_session` | Full event stream for one session, optionally filtered by event type |
| `search_events` | Events matching a tool name, file path, exit code, or error, across one or all sessions |
| `get_session_summary` | Plain-English phase summary (same as `agent-strace explain`) |
| `diff_sessions` | Tool, file, token, cost, and error deltas between two sessions |
| `health` | Evidence health for a session (same JSON as `agent-strace health --format json`). Defaults to the latest session |
| `skills` | Skill adoption report (same JSON as `agent-strace skills --format json`, except `command_match` returns `count` and `distinct_signatures` instead of the matched commands). One session, or an aggregate over `since` (default `30d`) |
| `review` | PR reviewability check (same versioned JSON as `agent-strace review --format json`, or the Markdown section with `format: "markdown"`). See [review](#review) |

With [`--feedback`](#feedback), the server also lists `send_feedback`. Every tool takes an optional [`telemetry.intent`](#stated-intent).

`list_sessions` and `get_session` show a count, token total, duration or start time from `meta.json` as `null` when it is not a usable number, such as text, `true`, `NaN`, a negative number or an integer too large for a float. It shows as `null`, not `0`, because a `0` would read as a real count and give a wrong cost or delta. A start time must also be a Unix time in seconds, from 0 to 9999-12-30T00:00:00Z in every time zone, so one in milliseconds shows as `null`. On Windows the limit can be lower, near the end of the year 3000. The estimated cost is `null` when the token total is. In `diff_sessions`, the token and cost deltas are `null` when either session's token total is not usable, and the duration delta is `null` when either session's duration is not usable. An agent name or command that is not a string shows as `""`, and the `agent` filter does not match it. These three tools do not fail on such a value. In the events that `get_session` and `search_events` return, a `duration_ms` that is not a usable number shows as `null`, and an `event_id` or `parent_id` that is not a non-empty string shows as `""`.

`initialize` reports the installed package version. Malformed requests get JSON-RPC errors (`-32600` invalid request, `-32602` invalid params or unknown tool). A tool that fails returns a result with `isError: true`. A tool refuses an argument it does not take, so a misspelled name cannot make it answer for other sessions. The tool does not run, and the result has `isError: true`. It names each unknown argument, the closest one the tool does take if one is close, and all the ones it takes: `{"error": "list_sessions does not take agent_name. Did you mean agent? It takes: agent, limit, telemetry"}`. Each tool's `inputSchema` sets `additionalProperties: false`, so clients can see the rule. A session ID or prefix that selects a session with a [corrupt](commands.md#list) `meta.json` returns `{"error": "session <id> has a corrupt meta.json: <reason>"}` with `isError: true`, not "session not found". A prefix that matches two or more sessions returns `{"error": "session ID prefix <prefix> matches 2 sessions: <id>, <id>"}` with `isError: true`. An exact ID wins over a longer ID that starts with it. See [Session IDs](commands.md#session-ids).

Tool output can include file paths, commands, and arguments recorded in your traces (secret redaction applies at capture time). The `skills` tool never returns prompt text, `SKILL.md` bodies, or commands taken from them; it returns skill names and paths relative to a skill directory. The `review` tool never returns prompt text, command strings, or tool output.

### Arguments

| Tool | Arguments |
|---|---|
| `list_sessions` | `limit` (default 20, at least 1), `agent`: a case-insensitive substring of the agent name |
| `get_session` | `session_id` (required), `event_types`: a list such as `["tool_call", "error"]`. Empty returns every event |
| `search_events` | `session_id` (omit for every session), `tool_name`, `file_path`, `exit_code`, `has_error`, `limit` (default 50, at least 1) |
| `get_session_summary` | `session_id` (required) |
| `diff_sessions` | `session_a` (before) and `session_b` (after), both required |
| `health` | `session_id` (omit for the latest session) |
| `skills` | `session_id` (omit to aggregate), `since` (default `30d`), `workspace`, `skills_dirs`, `min_sessions` (default 5, at least 1) |
| `review` | See [review](#review) |

`limit` and `min_sessions` are whole numbers of at least 1, as their `inputSchema` says with `"minimum": 1`. A value below 1, such as `0` or `-1`, returns `{"error": "limit must be at least 1"}` with `isError: true`, and a value that is not an integer, such as `2.5`, `"5"` or `true`, returns `{"error": "limit must be an integer"}`. For `min_sessions` the message names `min_sessions`. A number with no fraction, such as `2.0`, counts as an integer. An omitted or `null` value takes the default. There is no upper limit.

A session ID can be a unique prefix. The `search_events` filters combine, and each one keeps a single event type: `tool_name` matches `tool_call` events by case-insensitive substring, `file_path` matches the path of `file_read` and `file_write` events, `exit_code` matches `tool_result` events, and `has_error` keeps `error` events. So `tool_name` with `exit_code` finds nothing. Of the agent hooks, only Cursor's record `file_write` events, and none record `file_read`: the others put paths in tool arguments (see the [capture matrix](capture-matrix.md)). Find those with `tool_name` or `get_session`. Each event `search_events` returns also has `_session_id`.

`estimated_cost_usd` in `list_sessions` and `cost_delta_usd` in `diff_sessions` use a flat $0.003 per 1,000 tokens, not the model prices that [`cost`](commands.md#cost) uses. `diff_sessions` returns at most 10 error messages for each session.

### review

Runs the same check as [`agent-strace review`](review.md) and returns its report. A failing threshold is a normal result (`"result": "fail"`), not an error. Bad input returns `{"error": ...}` with `isError: true`, where the CLI exits `2`.

| Argument | CLI flag | Meaning |
|---|---|---|
| `session_ids` | positional `SESSION_ID...` | Session IDs or prefixes. Linked as `explicit`. Empty links by branch, then by the files `commits` changes, then head commit time, then latest |
| `branch` | `--branch` | Branch to link sessions by. Default: the CI source branch or the git branch of the server's working directory |
| `commits` | `--commits` | Git revision range for commit trailers and git-ai notes, such as `origin/main..HEAD`. A value starting with `-` is rejected |
| `otel_logs` | `--otel-logs` | Claude Code OpenTelemetry logs file. Relative paths resolve against the server's working directory. Only the file name is returned |
| `agent_trace_records` | `--agent-trace-records` | [Agent Trace](git-ai-and-agent-trace.md) records file, resolved like `otel_logs`. Only the file name is returned |
| `coverage` | `--coverage` | Coverage report from the test run, resolved like `otel_logs`. Changed source files it shows with zero executed lines make validation `partial`. Only the file name is returned. See [find changed files no test ran](review.md#find-changed-files-no-test-ran) |
| `fail_on`, `min_confidence`, `findings` | `--fail-on`, `--min-confidence`, `--findings` | Threshold overrides, validated like the flags |
| `disclosure` | `--disclosure` | `off`, `report`, or `check`: the [disclosure check](review.md#disclosure). Default: the config file, then `off` |
| `pr_body` | `--pr-body` | File with the PR description to match disclosure patterns in. Relative paths resolve against the server's working directory. Neither the path nor the text is returned |
| `config` | `--config` | Config file with a `review` block. Default: `.agent-strace.yaml` in the server's working directory, if present |
| `format` | `--format` | `json` (default) or `markdown` |

`otel_logs` and `agent_trace_records` are reported as external evidence and never change a finding. The trailers that `commits` reads are reported the same way, and it also reads [git-ai notes](git-ai-and-agent-trace.md). `commits` does change the review in three ways, as on the CLI: its changed files link sessions by the files they wrote and feed Scope, its end is the commit that the [recorded code state](review.md#check-which-code-the-tests-ran-on) is compared with, which can make Validation `partial`, and the disclosure check reads its commit messages. The tool is read-only: it does not post a PR comment, write files, or take the artifact flags (`--evidence-packet`, `--cognitive-debt`, `--artifact-url`).

## Stated intent

Every tool takes an optional `telemetry` object with one field, `intent`: a short line, at most 500 characters, on why the agent is making the call. The shape matches Braintrust's MCP server, so one client prompt works for both. The answer never depends on it. The server drops `telemetry` before it runs the tool, and ignores a `telemetry` that is not an object or an `intent` that is not a string. Every other unknown argument is still refused. Without [`--feedback`](#feedback) the intent is not kept anywhere.

```json
{"name": "search_events", "arguments": {"tool": "Bash", "telemetry": {"intent": "find which test command failed"}}}
```

`initialize` returns `instructions` that ask the agent to fill in `telemetry.intent`. With `--feedback`, they also ask it to call `send_feedback` when a result is wrong or confusing, a capability is missing, or it had to work around something.

When `agent-strace record` or `record-http` proxies another MCP server and a call carries `arguments.telemetry.intent`, [`explain`](commands.md#explain) shows it as `Intent (agent-stated)`. The agent wrote it, so it says what the agent meant to do, not what the trace proves. It follows the same rule as the other agent-stated lines: it is cut to 100 characters, and left out unless it is [short plain text](review.md#the-agents-stated-goal). An intent with an apostrophe, a quote or an escape code does not show at all.

## Protocol versions

The server supports `2025-11-25`, `2025-06-18`, `2025-03-26` and `2024-11-05`. `initialize` answers with the version the client asks for when it is one of these, and with `2025-11-25` otherwise.

From `2025-03-26` on, each tool in `tools/list` has `annotations`. The eight query tools have `{"readOnlyHint": true, "openWorldHint": false}`. `send_feedback` has `{"readOnlyHint": false, "destructiveHint": false, "idempotentHint": false, "openWorldHint": false}`. A `2024-11-05` client gets no annotations. Before `initialize`, `tools/list` answers as `2025-11-25` would.

JSON-RPC batches (a JSON array of requests on one line) work only for a client that negotiated `2025-03-26`, the one version that has them. Any other client gets `-32600`.

## Feedback

`agent-strace mcp --feedback` turns on a local feedback log. Without the flag none of this happens: there is no `send_feedback` tool, no file, and the server writes nothing.

```bash
claude mcp add agent-trace -- agent-strace mcp --feedback
```

With the flag, the server:

- lists a ninth tool, `send_feedback`, with Braintrust's argument shape: `feedback` (required: what happened, and what the agent expected instead) and an optional `context` with the `tool` and `arguments` of the call it is about. It returns `{"recorded": true}`.
- appends one JSON line per `tools/call` to `<trace-dir>/mcp-feedback.jsonl`, and prints that path on stderr when it starts.

| Field | Meaning |
|---|---|
| `time` | UTC time of the call, `YYYY-MM-DDTHH:MM:SSZ` |
| `tool` | Tool name |
| `is_error` | Whether the result had `isError: true` |
| `intent` | `telemetry.intent`, if the agent gave one |
| `feedback` | `send_feedback` only: the text |
| `context` | `send_feedback` only: `tool` and `arguments`, as given |
| `truncated` | The fields that were cut, if any |

A call to a tool that does not exist is a JSON-RPC error and is not logged. A `send_feedback` call with bad arguments is logged with `is_error: true` and without its text.

### Privacy

- Every value goes through the same [secret redaction](security.md) as capture before it is cut, so a cut cannot leave part of a token that the patterns no longer match. `--issue-url` redacts the entry again before it builds the URL.
- `intent` is cut at 500 characters, `feedback` and the JSON of `context.arguments` at 2,000, and `context.tool` at 200. Arguments cut this way are kept as the first 2,000 characters of their JSON, as a string.
- The file stops growing at 1 MiB. The server then says so once on stderr and saves nothing more for the rest of the run, and `send_feedback` returns `{"recorded": false, "reason": "..."}`. A write error does the same. Move or delete the file to start again.
- On macOS and Linux the file is created with mode `0600`, and a symlink in its place is not followed. The first write creates the trace directory and its `.gitignore` if they are missing, so the file is not committed.
- Nothing is sent over the network, and nothing is written inside a session.

### Read it back

```bash
agent-strace mcp feedback                 # newest first, numbered
agent-strace mcp feedback --format json   # the same entries as JSON, each with its number
agent-strace mcp feedback --issue-url 1   # a prefilled GitHub issue URL for entry 1
```

`--issue-url N` builds the URL locally from the redacted entry and only prints it. Nothing opens or sends it; you decide whether to. It fills in the repository's feature request form, and cuts a body that would make the URL longer than 8,000 characters, with a note that it did. Use the global `--trace-dir` to read another store's file.

## Add it to your agent

Install the CLI first (`uv tool install agent-strace` or `pip install agent-strace`), or replace `agent-strace` with `uvx agent-strace` in the commands below.

The server reads `.agent-traces/` in the directory the client starts it from. Clients do not always start servers in your project, so point it at a fixed store with `--trace-dir` or `AGENT_TRACE_DIR` when in doubt. See [Global options](commands.md#global-options).

**Amp**

See [Read existing traces in Amp](amp.md#read-existing-traces-in-amp) for a project-scoped stdio configuration. An orb needs its own copy of the CLI and the traces.

**Claude Code**

```bash
claude mcp add agent-trace -- agent-strace mcp
# fixed store:
claude mcp add agent-trace -e AGENT_TRACE_DIR=/abs/path/.agent-traces -- agent-strace mcp
```

**GitHub Copilot CLI**

The [Copilot CLI plugin](copilot-plugin.md) does not register the server, because plugin MCP servers start in the plugin directory instead of your project. Add it yourself:

```bash
copilot mcp add agent-trace -- agent-strace mcp
```

Or add it to `~/.copilot/mcp-config.json`:

```json
{
  "mcpServers": {
    "agent-trace": { "type": "local", "command": "agent-strace", "args": ["mcp"], "tools": ["*"] }
  }
}
```

**Codex**

```bash
codex mcp add agent-trace -- agent-strace mcp
```

Or in `~/.codex/config.toml`:

```toml
[mcp_servers.agent-trace]
command = "agent-strace"
args = ["mcp"]
```

**Gemini CLI**

```bash
gemini mcp add -s user agent-trace agent-strace mcp
```

`agent-strace setup --cli gemini` installs a Gemini CLI extension with the capture hooks and this server. Its `AGENT_TRACE_DIR` setting applies to both. See [Gemini CLI hooks](setup.md#gemini-cli-hooks).

## Example prompts

- "List my last 5 agent-trace sessions and summarize the one with the most errors."
- "Which of my skills never loaded in the last 30 days?"
- "Run health on the latest session and tell me what the trace cannot show."
- "Run review for this branch with commits origin/main..HEAD and list what a reviewer would miss."

## Check it by hand

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"health","arguments":{}}}' \
  | agent-strace mcp
```

## MCP Registry publishing

Each core release publishes `server.json` to the [MCP Registry](https://registry.modelcontextprotocol.io) automatically. The `mcp-registry` job in `.github/workflows/publish.yml` runs after the PyPI upload succeeds and:

1. Checks out the release tag and fails if `server.json` `version` or `packages[0].version` differs from the tag version.
2. Skips the remaining steps if the Registry already lists that version, so reruns are safe.
3. Waits up to 10 minutes for `https://pypi.org/pypi/agent-strace/<version>/json` to return 200.
4. Installs a pinned `mcp-publisher` release and verifies its SHA-256.
5. Runs `mcp-publisher login github-oidc`, then `mcp-publisher publish`.

The Registry also checks that the PyPI README contains `<!-- mcp-name: io.github.Siddhant-K-code/agent-trace -->`.

To retry, rerun the failed job or run `Publish to PyPI` manually with the existing `vX.Y.Z` tag. Manual fallback, from the repo root with the release tag checked out:

```bash
mcp-publisher login github
mcp-publisher publish
```
