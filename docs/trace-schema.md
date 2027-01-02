# Public trace schema

agent-trace publishes JSON Schema draft 2020-12 contracts for the two canonical session records:

- [`meta.json`](https://github.com/Siddhant-K-code/agent-trace/blob/main/src/agent_trace/schemas/trace/v1/meta.schema.json)
- One [`events.ndjson`](https://github.com/Siddhant-K-code/agent-trace/blob/main/src/agent_trace/schemas/trace/v1/event.schema.json) record

The schemas are language-neutral release assets. They also ship inside the Python wheel under `agent_trace/schemas/trace/v1/`.

Use this page to read sessions from another tool, to write sessions that agent-trace commands can read, or to check a trace with [`validate`](#independent-validator). It lists the fields each record holds and links to the page that explains each one.

## Where sessions are stored

A trace store is a directory: `.agent-traces/` in the agent's working directory, or the directory that `AGENT_TRACE_DIR` or `--trace-dir` names (see [global options](commands.md#global-options)). Each session is a directory named by its session ID:

```text
.agent-traces/
├── .gitignore
├── .store.lock
└── 11111111-2222-33/
    ├── meta.json
    └── events.ndjson
```

- A hook session ID is the first 16 characters of the agent's own session ID, which `meta.json` keeps whole as `conversation_id`. An Amp session ID is the whole thread ID, because its first 16 characters are only the time the thread was created.
- With `AGENT_STRACE_WORKSPACE` set, sessions go under `workspaces/<workspace-id>/` in the store. See [Workspace isolation](security.md#workspace-isolation).
- Names that start with a dot, such as `.store.lock`, `.active-session.*`, `.pending-calls.*` and `.working-tree.*`, are locks and hook state, not sessions. The hooks remove their state files when the session ends. `.active-session` holds only the ID of the session that the latest hook `session-start` began. A hook payload that names no session is recorded there only when that session's `meta.json` has the same `agent_name` and `attribution.working_dir` as the hook, and never for OpenCode or Amp. See [`hook`](commands.md#hook). Other files in the store, such as `push-ledger.json`, are listed in [Local config and credential files](security.md#local-config-and-credential-files).
- agent-trace creates a session only with an ID of 1 to 128 ASCII letters, digits, `.`, `_` and `-`. It still reads an existing directory with another name, but refuses one that is empty, `.` or `..`, or holds `/`, `\` or a control character, and on Windows one that path normalization would rewrite, such as one that ends in a dot or a space. See [Session IDs](commands.md#session-ids) and [tenancy](tenancy.md#tag-every-customer-session).

## Session metadata

`meta.json` is one JSON object. agent-trace leaves out a field that is an empty string, zero, `false`, `null` or an empty `tickets` list when it writes the file, so a missing count reads as 0.

| Field | Contents |
|---|---|
| `session_id` | Required. The name of the session's directory |
| `started_at`, `ended_at` | Required start, and the end, as Unix times in seconds. A session that has not ended has no `ended_at` |
| `agent_name`, `command` | What recorded the session, such as `claude-code` and `claude-code (startup)` |
| `tool_calls`, `llm_requests`, `errors`, `total_tokens`, `total_duration_ms` | Summaries of the events. `validate` checks them against the events ([rules](#rules)). Hooks record no `llm_request`, so `llm_requests` stays 0 for them |
| `parent_session_id`, `parent_event_id`, `depth` | The link from a subagent's session to its parent. See [subagents](capture-matrix.md#github-copilot-cli) |
| `team`, `workspace_id`, `tenant_id` | Grouping and isolation. See [tenancy](tenancy.md) |
| `attribution` | Who and where: OS user, host name, process IDs and ancestry, the agent and its version, git remote, branch and commit, and the working directory |
| `trace_id`, `parent_span_id`, `trace_flags` | Upstream W3C trace context. See [Temporal workflows](integrations.md#temporal-workflows) |
| `redacted` | `true` when secret redaction changed the metadata |
| `conversation_id` | The agent's own session ID in full, exported as `gen_ai.conversation.id` |
| `tickets` | Ticket IDs, each with `id` and `source` (`env`, `branch` or `prompt`). See [`list`](commands.md#list) |
| `inventory_digest` | The `digest` of the latest session start's `config_inventory`. See [Recorded setup](commands.md#recorded-setup) |

## Event records

Each line of `events.ndjson` is one event. agent-trace leaves out a field that is an empty string or `null`, and `redacted` when it is `false`.

| Field | Contents |
|---|---|
| `event_type` | Required. One of the [event types](#event-types) |
| `timestamp` | Required. Unix time in seconds |
| `event_id` | Required. Unique in the session |
| `session_id` | The session. Legacy events may omit it |
| `parent_id` | The event this one answers or belongs to: a `tool_result` or `error` names its `tool_call`, an `llm_response` its `llm_request`, and a `subagent_start`, `subagent_stop` or `shell_completion` the `tool_call` that started it |
| `duration_ms` | How long the call took, such as the time from a `tool_call` to its `tool_result`. The hooks record a session's length in the `data` of `session_end` instead |
| `data` | Required object. Its keys depend on the event type and on what recorded it |
| `prev_hash` | SHA-256 of the previous line. See [Hash-chain states](#hash-chain-states) |
| `redacted` | `true` when secret redaction changed this event, or [metadata-only capture](platform-install.md#metadata-only-capture) omitted a value |
| `tenant_id` | The tenant, when one is set |

### Event types

Any event that hooks write can have `masking_error` in its `data`: its content was
left out because [identifier masking](security.md#identifier-masking-at-capture)
could not run.

| `event_type` | Written by | Main `data` keys |
|---|---|---|
| `session_start`, `session_end` | Hooks, importers, `record`, the SDK and framework integrations | Hooks: `mode`, `provider`, `source`, `model` and `redaction` on start, `masking`, `masking_identifiers` and `masking_patterns` when [identifier masking](security.md#identifier-masking-at-capture) is on, `reason` and `duration_ms` on end, and the fields below |
| `user_prompt` | Hooks and importers | `prompt` |
| `assistant_response` | The hooks' stop event, and importers | `text`, and the `model` for Claude Code |
| `tool_call` | Hooks, the MCP proxy, `@trace_tool` and integrations | `tool_name`, `arguments`, `tool_use_id` |
| `tool_result` | The same | `tool_name`, `result`, `tool_use_id` |
| `error` | Failed tools, MCP errors and exceptions | `tool_name` and `error` from hooks, `code` and `message` from the MCP proxy, `message` and `exception_type` from `@trace_tool` and `@trace_llm_call` |
| `shell_completion` | The OpenCode plugin | The end of a background shell. See [OpenCode](setup.md#opencode) |
| `llm_request` | `@trace_llm_call`, integrations and MCP sampling | `model`, `message_count` |
| `llm_response` | Codex `PostModelRequest`, OpenCode model steps and integrations | `model`, `status`, `token_usage`, `input_tokens`, `output_tokens`, `total_tokens`. See [Codex model requests](capture-matrix.md#openai-codex) |
| `file_read` | The MCP proxy (`resources/read`) | `uri` |
| `file_write` | Cursor's `afterFileEdit` hook, the MCP proxy and the Entire reader | `path` or `uri`, and `edits` for Cursor |
| `decision` | `log_decision` and LangGraph nodes | `choice`, `reason`, `alternatives` |
| `subagent_start`, `subagent_stop` | Codex, Copilot CLI and OpenCode hooks, in the parent's trace, and the Copilot `events.jsonl` and gh-aw importers | `agent_id` or `child_session_id`, `agent_type`, and `child_link`. See [capture matrix](capture-matrix.md#github-copilot-cli) |

### Fields the hooks add

| Key | On | Contents | Reference |
|---|---|---|---|
| `hook_config` | `session_start`, except for Amp | The hook config files in use, each with `path`, `digest` and `agent_strace` | [`health`](commands.md#health) |
| `config_inventory` | `session_start` of Claude Code, Codex and Copilot CLI | The instruction files, skills, plugins, hook settings and MCP servers, as digests | [Recorded setup](commands.md#recorded-setup) |
| `working_tree` | `session_start` and `session_end` in a git repository, except with `--metadata-only`, `AGENT_STRACE_ENDPOINT` or `AGENT_STRACE_WORKING_TREE=0` | What differs from `HEAD`, with line counts, and at the end what changed since the start | [Recorded working tree](commands.md#recorded-working-tree) |
| `code_state` | A test's `tool_call` and its `tool_result` or `error`, with `--code-state` | The git tree the test or check ran on | [Code state around checks](setup.md#code-state-around-checks) |
| `output_chars`, `output_sha256` | A `tool_result` or `error` whose output was cut | The length and SHA-256 of the whole output. `--metadata-only` records no `output_sha256` | [`hook`](commands.md#hook) |
| `output_counts` | A cut `tool_result` of a test, as [`hook`](commands.md#hook) lists, except with `--metadata-only` | What the runner summaries in the whole output counted | [`hook`](commands.md#hook) |
| `background_shell` | The `tool_result` of an OpenCode or Amp shell command that went on in the background | `true`: the result is the launch, not the end. OpenCode records the end as `shell_completion` | [OpenCode](setup.md#opencode) |
| `read` | The `tool_result` of a file read or web fetch | The path or URL, line and byte counts, and `sha256` | [`hook`](commands.md#hook) |
| `exit_code` | An Amp `tool_result` or `error` | The command's exit code | [Amp](amp.md#record-threads) |
| `agent_id`, `agent_type` | Tool events of a Codex or Claude Code subagent | The subagent that made the call | [capture matrix](capture-matrix.md#openai-codex) |
| `codex_patch_lines` | A Codex `session_end` | The original line numbers of changed assertions | [Codex assertion locations](security.md#codex-assertion-locations) |
| `capture` | Every event of `hook --metadata-only` | `metadata-only` | [Metadata-only capture](platform-install.md#metadata-only-capture) |
| `is_test`, `output_truncated` | `tool_call` and `tool_result` of `hook --metadata-only`, and of what `push` sends in its metadata tier, with `AGENT_STRACE_METADATA_FACTS` set | A recognized test command, and a cut reply | [`push`](commands.md#push) |

v1 accepts any keys in `data`, so a reader must allow keys it does not know, and a missing key means the recorder did not supply it.

## Version and compatibility policy

Schema v1 describes the existing on-disk session layout. It does not add a version field to stored records and does not rewrite a session.

Compatibility rules:

1. Existing session directories remain `meta.json` plus append-only `events.ndjson`.
2. Fields omitted by the existing serializers remain optional unless they identify the record. `meta.json` requires `session_id` and `started_at`. Each event requires `event_type`, `timestamp`, `event_id`, and object-valued `data`.
3. Legacy events may omit `session_id` and every `prev_hash`. The containing metadata identity is authoritative.
4. v1 grows only by addition. A release may add an optional top-level field or a new event type to v1, as later releases added `conversation_id`, `tickets`, `inventory_digest` and `shell_completion`. Every record that v1 accepted before stays valid.
5. The v1 schemas refuse a top-level field they do not list. To check records with your own copy of the schemas, take it from the release that wrote them or a later one: an older copy refuses the fields added since. The schemas accept any key inside `data`.
6. Removing a field, renaming a field, changing a field type, changing an event type meaning, or changing parent semantics is breaking. It needs maintainer approval and a major release of agent-strace, and publishes a new schema version.
7. Storage migrations are separate from schema publication. A new schema version does not require rewriting historical sessions.

The schema version is carried by the schema URI and validation report. It is not injected into historical records.

## Independent validator

```bash
agent-strace validate [TARGET] [--format text|json] [--allow-active] [--replay-baseline FILE]
agent-strace validate --corpus [--format text|json]
```

For example, on a finished Claude Code session recorded by the hooks:

```text
Trace validation: valid
Session: 11111111-2222-33
Schema: 1.0.0
Hash chain: unanchored
Labels: complete, conformant, current, hash_chain_unanchored, schema_valid, usage_missing, valid
Findings: 0
```

`TARGET` can be a session ID, a session prefix, or a session directory. The default is the latest session in the selected trace store. The command exits `0` only for a conformant `valid` report. It exits `1` for `partial` or `invalid`.

The validator uses the packaged JSON Schemas for record shape, then reuses the bounded assignment reader, compliance record checks, evidence-health relationships, hash-chain verifier, and regression fixture projection. It never writes metadata, events, hashes, or derived files.

### Rules

| Area | Rule |
|---|---|
| JSON | UTF-8 JSON, no duplicate object keys, finite numbers, bounded record sizes, no blank NDJSON records. agent-strace writes a NaN or infinite number in an event as `null` and leaves out a NaN or infinite `duration_ms`. Older versions wrote the bare `NaN`, `Infinity` or `-Infinity` token, which fails this rule |
| Metadata identity | `meta.json.session_id` equals the containing directory name |
| Event identity | A present event `session_id` equals metadata; an omitted legacy value inherits metadata for validation |
| Event type | `event_type` is one of the published v1 enum values |
| Event data | `data` is a JSON object |
| Event IDs | Every ID is non-empty and unique |
| Parent links | Tool and LLM outcomes use the existing evidence-health request relationships; other parent links must name an earlier event. LLM results with no `parent_id` are a declared gap, not orphans, when the hook provider's [capture matrix](capture-matrix.md) entry lists them in `results_without_requests` |
| Ordering | Timestamps do not decrease, and outcomes or children do not precede their parent |
| Terminal outcomes | Finalized tool and LLM requests have one recorded result or terminal error |
| Session boundaries | A finalized trace has valid start and end boundaries. Events before the first start are invalid unless the hook provider's [capture matrix](capture-matrix.md) entry lists every one of their types in `events_before_start` |
| Hash chain | The existing byte-level `prev_hash` rule is checked without changing legacy records |
| Metadata summaries | Explicit tool-call, LLM-request, and error counts must equal observed events. The error count is `error` events plus [failed model requests](production.md#session-error-counts). A count equal to the `error` events alone, as earlier versions wrote it, is the `info` finding `legacy_error_summary`, not a contradiction |
| Usage presence | Missing `total_tokens` means unreported; explicit `0` means reported zero |
| Replay baseline | `--replay-baseline` uses the existing regression fixture tool-call projection |

`--allow-active` treats absent terminal outcomes as in-flight evidence. It does not claim that an active trace is complete.

### Hash-chain states

| State | Meaning |
|---|---|
| `empty` | No event records |
| `legacy` | Multiple records and no stored hash links |
| `partial` | Linked and legacy records are mixed |
| `unanchored` | Every available link is valid, but the terminal digest is not externally signed or anchored |
| `broken` | A stored link does not match the previous exact NDJSON line |

`agent-strace verify` and `audit --verify-chain` use the same states and pass
only `unanchored`. `verify` also reports `missing` for a session with no
`events.ndjson`. See [`verify`](commands.md#verify).

JSON key order and whitespace affect line hashes. A producer that intentionally reserializes events must rebuild the chain as one explicit storage operation. The validator never does this.

A line hash covers the line's bytes without its line ending. agent-strace writes `\n` line endings on every OS. Older versions wrote `\r\n` on Windows; those files still verify, and new events appended to them end in `\n`.

## Status and labels

`valid` means the trace conforms to the independent rules. `partial` means the records are parseable but evidence is incomplete or has a non-fatal relationship gap. `invalid` means shape, identity, uniqueness, ordering, integrity, summary, or replay checks failed.

Findings have severity `error`, `warning` or `info`. Any `error` makes the report `invalid`, and any `warning` makes it `partial`. An `info` finding records a gap the provider's capture metadata declares, such as `declared_events_before_session_start` or `declared_results_without_requests`, or a metadata error count written before failed model requests were counted (`legacy_error_summary`), and does not change the status.

Labels are stable machine-readable facts used by the conformance corpus. Examples include `legacy`, `current`, `missing_outcome`, `terminal_absent`, `tampered`, `redacted`, `recovered`, `summary_contradiction`, `usage_missing`, `usage_zero`, `declared_events_before_session_start`, `declared_results_without_requests`, and `replay_drift`.

The validator reports evidence consistency. It does not prove that the agent completed the user task, that a provider exposed every action, or that an unsigned trace is authentic.
