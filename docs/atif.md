# ATIF export

`agent-strace export --format atif` writes a session in the
[Agent Trajectory Interchange Format](https://atif.harborframework.com/)
(ATIF), version `ATIF-v2.0`, so a tool that reads ATIF can take an agent-strace
session directly:

```
agent-strace export <session-id> --format atif --output session.atif.jsonl
```

Without `--output` the document goes to stdout. A summary goes to stderr: the
trajectories, steps and actions written, the session status, and the events
that were not exported.

The export follows the
[ATIF v2.0 specification](https://github.com/harbor-framework/atif/blob/8fae085020bd737a3fc712cfbcae032cb8433c49/spec/v2.0/SPEC.md),
final, released 2026-12-18. The output is checked with the official `atif`
validator, version 2.0.0.

## Check a document

The `atif` package on PyPI has the official validator and converters. It is
not an agent-strace dependency:

```
pip install 'atif[cli]'
atif validate --strict session.atif.jsonl
atif inspect session.atif.jsonl
```

To get a single ATIF v1.8 trajectory file for a reader that only takes v1:

```
atif convert session.atif.jsonl --to atif@1.8 -o trajectory.json
```

The conversion drops the fields v1 does not have, such as stop reasons,
errors, canonical actions, `modified_fields` and extensions, and prints a
warning for each kind it drops.

`--strict` also fails on warnings. A session whose recorded times go backward,
for example from two clocks, gets a `chronology-inversion` warning, because
the export writes the times as recorded and keeps the steps in trace order.

## Document layout

The file is an ATIF `trajectories` document, `.atif.jsonl`, with one JSON
record per line:

1. A `meta` record with `schema_version` `ATIF-v2.0`, `document_type`
   `trajectories`, and a manifest that previews each trajectory.
2. The session's `trajectory` record, then its `step` records.
3. The same for each subagent recorded inside the session.

The session's trajectory has the agent-strace session ID as its
`trajectory_id`. Every record carries the agent's own session ID, the session's
`conversation_id`, as `session_id` when the agent recorded one. A subagent
recorded inside the session, through `agent_id` or a Claude Code sidechain, is
a child trajectory `<session-id>#subagent-<agent-id>` with
`parent_trajectory_id` the session and `parent_reason` `subagent`. IDs are
written with lone surrogates replaced, as text is, so two agent IDs can turn
into one. The later subagent then gets `#2`, `#3` and so on, as SPEC.md
wants each `trajectory_id` unique in the document. A child session that
agent-strace recorded on its own is exported on its own, with
`parent_trajectory_id` and `parent_event_id` naming the parent session and
the tool call that started it. That event ID is in the `event_ids` of the
call's action in the parent's export.

The output has no write time, so exporting the same session twice gives the
same bytes.

## Mapping

| In the trace | In ATIF |
|---|---|
| `user_prompt` | A `user` step with the prompt as `content`: text, or a `data` part for an object |
| `user_prompt` that an import marked as a compaction summary | A `system` step with `compaction.summary` |
| `assistant_response`, `llm_response` | An `agent` step with `text` and `reasoning` parts, `stop_reason`, `model` and `metrics` |
| `tool_call` | An `action` of the agent step, with `name`, `arguments`, `start_time`, and a `{"type": "action"}` part in `content` |
| `tool_result`, or an `error` of a tool | The `output`, `errored`, `error` and `end_time` of the call's action |
| `error` linked to a model request | An `agent` step with `stop_reason` `errored` and `error` |
| Any other `error` | A `system` step with `error` |
| `session_start` | `agent.name`, `agent.version` and `agent.model` |
| Final `session_end` | `status` and `error` of the session's trajectory; a cost the agent reported is `final_metrics.total_cost_usd` |
| `config_inventory` of a `session_start` | The trajectory extension's `config_inventory`. See [Recorded setup](#recorded-setup) |
| `meta.json` attribution | `environments[0]`: `cwd`, and `vcs` with the git repository, branch and commit |

Steps follow the trace order, one per model turn:

- Events with the same `message_id` or `response_id` are one step.
- Without an ID, a response joins the open agent step unless that step
  already holds what the response brings, text or token counts, or it stopped
  for a reason other than tool use.
- A tool call joins the open agent step. A call after a recorded result opens
  a new step, because the model saw the result first.

A result joins its call's action when the trace pairs them by ID. A result
with no call to pair with, or one of two results that claim the same call, is
an action of its own, without arguments. The summary counts them.

Action IDs are the tool's `tool_use_id`, else the agent-strace event ID,
else that event ID with `#2`, `#3` and so on, so each is unique in its
trajectory as written. A step's `metrics.response_id` is the response's
`message_id` or `response_id`, and every event of that response shares it.
Two responses whose IDs are one once cleaned get `#2`, `#3` and so on, in the
order they are first seen, as SPEC.md puts events that share a
`response_id` in one step. Step and action `event_ids` are agent-strace
event IDs, so a step can be found in the trace. An event ID is listed once
in a trajectory's steps, and once in an action.

### Fields

- **Times** are RFC 3339 UTC with milliseconds, written only when the event
  recorded a usable time. An import that inferred a time, or found none, gives
  no time. The trajectory's `start_time` and `end_time` are the earliest step
  start and the latest step or action time, as ATIF derives them.
- **`stop_reason`** maps the provider's value: `end_turn`, `stop`,
  `stop_sequence`, `completed` and `complete` are `completed`. `tool_use`,
  `tool_calls`, `function_call` and `tools` are `tools`. `max_tokens`,
  `max_output_tokens` and `length` are `max_tokens`.
  `model_context_window_exceeded` and `context_limit` are `context_limit`.
  `refusal`, `content_filter` and `safety` are `refused`. `cancelled` and
  `canceled` are `cancelled`. A response that failed is `errored`. Any other
  value is left out.
- **`metrics`** has the token counts the trace recorded, through the same
  normalization as `cost`. `input_tokens` includes cached input.
  `cache_read_tokens` is written only when the provider recorded a cache split.
  `cache_write_tokens` is written only when it is above zero, because not every
  provider counts cache writes. `reasoning_tokens` is the part of
  `output_tokens` the provider counted as reasoning. `cost_usd` is a cost the
  provider recorded, with `cost_source` `reported`, or `estimated` for a
  recorded `estimated_cost_usd`. `duration_ms` and `response_id` are as
  recorded. A count over the int64 range is left out.
- **`final_metrics`** is the rollup ATIF derives from the steps.
  `total_cost_usd` is there only when every step that made a model call
  recorded a cost, or when the final `session_end` has the agent's
  `reported_cost_usd`.
- **`status`**: a `session_end` that says the session completed is
  `completed`. A timeout is `failed` with error code `timeout`. A session that
  was terminated is `failed` with code `terminated`, or `cancelled` when its
  status was `cancelled`, `canceled` or `interrupted`. Without a final
  `session_end`, or when a later `session_start` resumed the session, there is
  no status, and ATIF readers derive one from the last step. A child
  trajectory has no status.
- **Actions** have `errored` `true` only when the trace recorded a failure or
  a non-zero exit code, and `error` only when there is an error message or
  code. A shell tool (such as `Bash`) has `canonical.shell_command` with the
  command, and the working directory and the exit code when they were
  recorded. An MCP tool has `canonical`
  type `mcp_tool` with the server and tool name, and `executor` `external`.
  `arguments` is the call's arguments object. A raw text input, such as an
  `apply_patch` patch, is `{"input": "<text>"}`.
- **Text** is written as stored, after agent-strace's
  [redaction](security.md). Each object that holds a `[REDACTED]` or
  `[REDACTED:<kind>]` marker lists it in its `modified_fields`, with `strategy`
  `masked`, `reason` `secret`, the kind as `code`, and the count. A call or
  result that capture cut short has a `truncation` entry under `arguments` or
  `output`. Text UTF-8 cannot encode, and numbers JSON cannot hold, are
  replaced and counted in the summary.
- **Size**: ATIF readers must take lines of at least 16 MiB, so long values
  are cut to a preview of their own type, as SPEC.md's Field Modifications
  rule 3 asks. A text, a `data` object or an `arguments` object over 1 MiB of
  JSON keeps its head: the first characters of a text, or the first members
  and items of an object, with the one that does not fit cut the same way.
  Error messages, compaction summaries and shell commands are cut the same
  way. Each cut value gets `modified_fields["<field>"].truncation` with
  `strategy` `head` and its `original_bytes`. `original_bytes` is left out
  for arguments or a result that capture had already cut, whose action has a
  `truncation` entry under `arguments` or `output`: the stored copy is not
  the original, so the original size is not known. The summary counts the
  values cut.
- **Line limit**: no line of the document is over 15 MiB. A step whose
  record would be over 15 MiB, such as one with many large results, has its
  values cut further: all to at most one preview size, the largest that
  fits, down to an empty text or object. A value is kept whole when cutting
  it would not save more than its `truncation` entry adds. IDs, names,
  codes, paths and times are never cut, so a record they alone put over
  15 MiB is not written. Such a record is a step with tens of thousands of
  actions, or any record, the `meta` record included, that holds a name,
  ID or path of many megabytes. The export then stops with one line and
  writes nothing:

  ```
  Error: session cannot be written as ATIF: step 2 of the session's trajectory, with 80000 actions, would be 22.2 MiB even with every value cut, over the 15 MiB limit for one line
  ```

  For a record with no value to cut, the line ends instead with `because of
  IDs, names, codes, paths and times in it, which the export does not cut`.
  The size is rounded up, so it is never the limit itself. The export does
  not split a step to make it fit, as SPEC.md puts events that share a
  `response_id` in one step.

Fields ATIF has no place for are under the `extensions` key
`io.github.siddhant-k-code.agent-trace`: the `exporter_version` and, with
`--anonymize`, `anonymized` on the `meta` record; on the session's trajectory,
`redacted` when the session was redacted, the session's `tickets`, and its
recorded setup.

### Recorded setup

When hooks recorded the [setup](commands.md#recorded-setup) the session started
with, the extension of the session's trajectory has it as `config_inventory`:
the names, versions and digests of the instruction files, skills, plugins, hook
settings and MCP servers. Two trajectories with the same
`config_inventory.digest` started with the same setup.

- It is the setup of the latest start that recorded one.
  `config_inventory_changed` is `true` when an earlier start of the session
  recorded another.
- A field that is `null` in the trace, such as the `pinned` of a local MCP
  server, is left out, as ATIF does.
- A setup over 1 MiB keeps its digest and its other single values, and has
  `lists_omitted` `true`.
- It holds the names of your own skills, plugins and MCP servers.
  `--anonymize` replaces users, hosts and paths in them, not the names.

## What does not map

### agent-strace data that is not in the document

| In the trace | Why |
|---|---|
| `session_start`, `session_end` | Not steps. Their agent, model, status and reported cost are trajectory fields |
| `llm_request` | Its model and token counts go on its response's step. A request with no linked response or error is not exported |
| `file_read`, `file_write` | The tool call that read or wrote the file is the action |
| `decision`, `subagent_start`, `subagent_stop`, `user_prompt` with no text, a response with no text or usage, and other event types | ATIF has no step for them. The summary counts each |
| `prev_hash`, the hash chain | ATIF has no integrity chain. Use [`verify`](commands.md#verify) on the session |
| `tenant_id`, `team`, `workspace_id` | Not trajectory data |
| `hostname`, `os_user`, the principal and other attribution identity | Left out so a document does not identify a person or host |
| Tool call status and duration | The action's `start_time`, `end_time` and `errored` carry them |
| agent-strace's cost estimates | Only costs the agent or provider recorded are written |
| Prompts and parameters in `llm_request` | ATIF records each turn's input as the earlier steps |
| An event's `redacted` flag | Summed up as the trajectory extension's `redacted` |

### ATIF fields the export does not write

| ATIF field | Why |
|---|---|
| `meta.create_time` | Left out so the output is deterministic |
| `Trajectory.title`, `tags`, `notes`, `principal`, `version` | The trace has no source for them |
| `ancestor_trajectory_ids`, `child_trajectory_ids`, `trajectory_depth`, `parent_step_id` | Derived fields; ATIF readers compute them |
| `parent_action_id` on a subagent trajectory | The trace does not link a sidechain to the call that started it |
| `agent.system_instructions`, `tools`, `subagents` | Not recorded |
| `agent.skills`, `mcp_servers` | The recorded setup lists what was present, not what the agent registered, so it is in the [extension](#recorded-setup) |
| `Step.agent_name`, `citations` | Not recorded |
| `compaction.boundary`, `trigger` | Imports keep only the summary |
| `ContentPart` `image`, `audio`, `video`, `document` and blob references | The trace keeps text; a binary block is written as JSON text |
| `Action.approval`, `task_id`, `task_detached`, `environment_name`, `metrics` | Not recorded per call |
| Canonical actions other than `shell_command` and `mcp_tool`, such as file reads and edits | The tool arguments are written as recorded instead |
| `StepMetrics.retry_count`, `time_to_first_token_ms`, `granular`, token IDs and `logprobs` | Not recorded |
| Event streams (`atif-e`), branches and Delta Mode | The export writes one trajectories document of the recorded trunk |

## Flags

- `--output FILE` writes the document to a file instead of stdout.
- `--anonymize` replaces users, hosts and paths as it does for JSON before
  the document is written, and marks the document `anonymized`.
  `--anonymize-config FILE` adds custom rules, as for JSON.
  `--anonymize --dry-run` prints what would be replaced and writes no
  document.
- `--relative-tags` is refused; it works only with `--anonymize --format json`.
- `--include-subagents` is refused. Export each recorded child session on its
  own; its trajectory names its parent.

A session with an event whose `data` is not a JSON object, or whose
`timestamp` is not a Unix time in seconds, is refused in one line before
anything is written, as described in
[Sessions with non-object event data](commands.md#sessions-with-non-object-event-data)
and [Sessions with unusable event timestamps](commands.md#sessions-with-unusable-event-timestamps).
Imports store `0` for an event they found no time for, which is usable, and
the export writes no time for it.

Read the file before you share it: it holds prompts, responses, tool
arguments and results as stored, after redaction.
