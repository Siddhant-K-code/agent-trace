# CLI capture matrix

agent-trace can only report events exposed by a provider's hook surface, or recorded in the checkpoint it reads. This matrix keeps those boundaries explicit instead of treating every adapter as equivalent.

The machine-readable source is [`src/agent_trace/capture_matrix.json`](https://github.com/Siddhant-K-code/agent-trace/blob/main/src/agent_trace/capture_matrix.json). It ships inside the package so [`agent-strace health`](commands.md#health) can read the same entries this page describes. An entry marked **unverified** is documentation of the current adapter contract, not proof that a specific provider release was exercised in a clean environment. An entry marked **verified** names the provider release that was exercised; other releases may behave differently.

## Verify one local capture

After recording one local Claude Code or Codex session, run:

```bash
agent-strace setup --cli claude --verify --live
agent-strace setup --cli codex --verify --live
```

The command first verifies the provider config and agent-trace executable. It
then selects the newest matching recorded session, or the session passed with
`--session SESSION_ID`, and applies this packaged matrix through the same
evidence-health assessment used by `agent-strace health`. Its known-gap list
comes directly from the selected provider entry. The verifier does not infer a
gap from a missing event and does not start a provider or model request.

Local live verification and matrix `verification_status` answer different
questions. Live verification proves that this installation recorded one
reviewable session. Matrix status records whether the repository contains a
versioned, reproducible provider fixture for the adapter contract.

| Provider | Setup | Session | Prompt/response | Tools | File/command/error | Verification |
|---|---|---|---|---|---|---|
| Claude Code | `agent-strace setup --cli claude` | start + end | captured | captured | provider-defined; errors captured | verified, 2.1.353 |
| OpenAI Codex | `agent-strace setup --cli codex` | start + end | captured | captured | provider-defined | verified, 0.179.0 |
| GitHub Copilot CLI | `agent-strace setup --cli copilot` | start + end, first prompt can arrive before start | prompt only | captured | provider-defined; errors captured | verified, 1.0.129 |
| GitHub Copilot cloud agent | `agent-strace setup --cli copilot-cloud` | **partial**: start + end per job, only when streamed to a collector | prompt only | captured | provider-defined; errors captured | unverified |
| OpenCode | `agent-strace setup --cli opencode` | **partial**: start + end per run | captured | captured | provider-defined; errors captured | unverified |
| Entire checkpoints | none: read by `agent-strace review --entire` and `import --entire` | written by agent-strace, not recorded | captured, from the compact transcript | captured | provider-defined | unverified |
| Claude Code GitHub Action | none: read by `agent-strace import --claude-action FILE` | **partial**: written by agent-strace from the run's output | response only | captured | provider-defined | unverified |
| Amp thread export | none: read by `agent-strace import FILE` | **partial**: written by agent-strace from the export | captured | captured | provider-defined | unverified |

Gemini CLI, Cursor (now Grok Build) and the Amp plugin have no entry; see [Agents without an entry](#agents-without-an-entry).

## Background test runs

[`review`](review.md#findings) can recover a test outcome from a later log
read when the launch has no outcome. The match uses the recorded command
and path. No particular background flag is required.

| Recorded shape | What can supply the summary |
|---|---|
| Copilot CLI `bash` with `background: true` and a waiting response | A later single-file `grep`, `cat`, `tail` or `view` of the log |
| Claude Code `Bash` with `run_in_background: true` | A later `Read` including the file content, or a shell read |
| Codex `exec_command` or another shell call, including a trailing `&` | A later shell or file read of the same literal path, even without a launch result |

These are supported recording shapes covered by synthetic regression tests.
They do not establish that every provider version records a background job.
A job ID, a background flag, an agent's description or a read without
captured output supplies no result on its own. Live verification of each
provider's hooks is tracked separately below.

## Claude Code

- Config: `~/.claude/settings.json`
- Setup only **prints** Claude hook JSON: manually copy or merge the generated `hooks` into `~/.claude/settings.json`; it does not write the file. [`setup --global`](setup.md#global-setup) is the exception: it merges its hooks into the file and backs up an existing file once as `settings.json.agent-strace.bak`.
- Rollback: remove only the agent-trace command hooks you manually merged into that file, retaining unrelated hooks. After `setup --global`, remove its hooks the same way or restore the backup.
- Privacy: captured fields still pass through agent-trace redaction, but agent-trace cannot expose fields Claude Code never emits.
- Coverage: session start and end, user prompts, the final response (`Stop`, recorded as an `assistant_response` with `last_assistant_message` as its text), tool calls and results paired by `tool_use_id`, and failed tools (`PostToolUseFailure`, recorded as `error` events). Setup registers 7 hooks: `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `Stop` and `SessionEnd`.
- Verified with Claude Code `2.1.353` on 2026-12-19 using the seven hooks printed by `agent-strace setup --cli claude`. Five `claude -p` sessions covered a plain prompt, a read followed by a shell command and an edit, two failed tools, a denied write and a `general-purpose` subagent running a shell command. The [sanitized recording](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/fixtures/capture_matrix/claude-2.1.353.json) uses synthetic values. Replay tests also cover `2.1.325`.
- The runs used a throwaway workspace and trace directory, `--setting-sources project,local`, `--settings`, `--no-session-persistence` and scoped tool grants. Extra recorder hooks observed events outside the setup configuration.
- Event order: `SessionStart` (source `startup`), `UserPromptSubmit`, the tool hooks, `Stop`, then `SessionEnd` (reason `other` in every `claude -p` run). `PreToolUse` and `PostToolUse` carry `tool_use_id`, and each result pairs with its call by that ID. Every hook that agent-strace needs fired in `-p` mode.
- Failed tools: a read of a missing file and a shell command that exits 1 both fire `PostToolUseFailure` with the failure text in a top-level `error` field (for the shell command it starts with `Exit code 1`, followed by the command's error output), `is_interrupt` and `duration_ms`, and no `tool_response` or separate exit code. Each becomes an `error` event paired with its call and counted in the session's errors, with the `error` text as its text, cut to 500 characters by default that keep its start and end. `is_interrupt` and `duration_ms` are not recorded; the event's duration is measured from its `PreToolUse`.
- For an uninterrupted pytest failure, the [local Claude Code hook](security.md#claude-code-pytest-errors) can omit the setup banner to keep a complete traceback within the error limit: 500 characters by default, or `capture.tool_error_chars` (see [`hook`](commands.md#hook)).
- Tool results: `PostToolUse` sends `tool_response` as an object, for example `{"type": "text", "file": {...}}` for a read and `{"stdout": ..., "stderr": ..., "interrupted": ..., "isImage": ..., "noOutputExpected": ...}` for a shell command. The result stores it as compact JSON, cut to 1000 characters by default that keep its start and end; see [`hook`](commands.md#hook).
- Subagents: a subagent is not a separate session. Its hooks arrive under the parent `session_id` with `agent_id` and `agent_type`. Its tool calls are recorded in the parent trace with those two fields, between the parent's `Agent` tool call and result; the parent's own tool events carry neither. `SubagentStart` and `SubagentStop` fire but are not registered, so no `subagent_start` or `subagent_stop` events are recorded. `SubagentStop` carries `agent_transcript_path` and `last_assistant_message`.
- Hooks setup does not register: recorder-only hooks in the verification runs showed:
  - `PostToolBatch` fired after each batch of tool calls, with a `tool_calls` list.
  - `MessageDisplay` fired before every `Stop` with the response text in `delta`.
  - `PermissionRequest` fired for the denied write, with `permission_suggestions`.
  - `SubagentStart` and `SubagentStop` fired around the subagent.
  - The recorder also watched `Notification`, `StopFailure`, `PreCompact` and `PostCompact`. None fired in these runs.
- Known gaps:
  - `PostToolUseFailure` has no separate exit code; a shell command's exit code is only in the recorded `error` text. `is_interrupt` is not recorded, so an `error` event does not say whether the user interrupted the call (no call was interrupted in the verification runs).
  - `SessionStart` still has no model. In 2.1.353, `Stop` supplies the model recorded on `assistant_response`. Older recordings may omit it. The context window size is a capacity limit. Usage in the `Agent` result belongs to the child. Neither field gives the session token total.
  - `SubagentStart` and `SubagentStop` are not registered, so a subagent is visible only through the `agent_id` and `agent_type` on its tool events.
  - The denied `Write` fired `PreToolUse` and `PermissionRequest` without a result or error. Health reports `unpaired_tool_call`.
  - File and command activity is visible only in tool arguments and results (`tool_input.command` for `Bash`, `tool_input.file_path` for `Read`, `Edit` and `Write`); no `file_write` events are recorded.
- Local verification: accept workspace trust, record one small session, exit it
  cleanly, then run `agent-strace setup --cli claude --verify --live`.

## OpenAI Codex

- Config: `$CODEX_HOME/hooks.json (default ~/.codex/hooks.json)`
- Backup: before overwriting an existing config, setup preserves its original bytes once at `hooks.json.agent-strace.bak` in the same directory. Repeated setup runs do not overwrite that pre-agent-trace snapshot.
- Rollback: run `cp ~/.codex/hooks.json.agent-strace.bak ~/.codex/hooks.json`, replacing `~/.codex` with `"$CODEX_HOME"` when it is set. If no config existed before setup, no backup is created; remove the generated `hooks.json` instead.
- Coverage: session start and end, user prompts, assistant responses, `PreToolUse`/`PostToolUse` tool activity, `Stop` (recorded as an `assistant_response`), `SubagentStart`/`SubagentStop` (recorded as `subagent_start`/`subagent_stop` events in the parent trace) and `PostModelRequest` (one `llm_response` event with token usage per model request).
- Verified with `codex-cli 0.179.0` on 2026-12-19 through `agent-strace setup --cli codex`. Three read-only `codex exec` runs read a file, ran `false`, and spawned and waited for a subagent to read the file. All reached `SessionEnd`. The runs used a throwaway workspace, an isolated `CODEX_HOME` and trace directory, and individually trusted hooks. All nine setup hooks fired across the runs. Fixtures for `0.167.0-alpha.3.2` and `0.163.0-alpha.11` remain in the replay tests.
- [Review and enable the hooks](setup.md#trust-the-hooks-and-verify-capture) in **Settings > Hooks** in the app or `/hooks` in the terminal. `codex exec` silently skips each untrusted command, so a trace can be incomplete. `0.167.0-alpha.3.2` also offers the review when the interactive CLI starts with untrusted hooks.
- [Check for missing hooks after an upgrade](setup.md#upgrading-codex-hooks). Older installs may lack `SessionEnd`, `SubagentStart`, `SubagentStop` or `PostModelRequest`. Sessions recorded without `SessionEnd` keep their active-session markers, so `health` reports them as `session_active`.
- Session end: `SessionEnd` fires once after the last `Stop` of a `codex exec` run and records a `session_end` event, so `health` can tell a finished session from an active one. A resumed run (`codex exec resume`) records a `session_start` with source `resume` and continues the same trace. Codex gives `SessionEnd` hooks a 1 second timeout by default and caps it at 3 seconds; setup sets 3.
- Subagents: a subagent is not a separate session. Its hooks arrive under the parent `session_id`, so everything is recorded in the parent trace:
  - `SubagentStart` and `SubagentStop` are recorded as `subagent_start` and `subagent_stop` events with `agent_id`, `agent_type` and `turn_id`. No child session is created or linked, and these events have no `child_session_id` or `child_link`.
  - `subagent_stop` also records the subagent's final message (`last_assistant_message`) as `text` and its transcript as `agent_transcript_path`, both redacted like the `Stop` fields. The event is recorded even when `stop_hook_active` is true. Session summaries and exports take the session's final answer from response events, never from `subagent_stop`.
  - The subagent's tool calls are recorded as `tool_call`/`tool_result` events in the parent trace with the subagent's `agent_id` and `agent_type`. Parent tool events carry neither. [`replay`](commands.md#replay), `replay --tree`, [`tree`](commands.md#tree), [`stats`](commands.md#stats) and [`explain`](commands.md#explain) mark these events with `[subagent <agent_type> <last 8 characters of agent_id>]` or list the subagent with its tool count.
  - Event order observed: the parent's `spawn_agent` tool call and result, `SubagentStart`, the parent's `wait_agent` tool call, the subagent's tool calls, `SubagentStop`, the `wait_agent` result, `Stop`, then `SessionEnd`. In one `0.163.0-alpha.11` recording `SubagentStart` fired after the `wait_agent` call instead, so do not rely on that position.
  - A subagent's model requests are recorded as `llm_response` events with its `agent_id` and `agent_type`.
  - Payload fields observed. `SubagentStart`: `session_id` (parent), `agent_id`, `agent_type`, `turn_id` (the subagent's turn), `transcript_path`, `cwd`, `model`, `permission_mode`. `SubagentStop`: the same plus `agent_transcript_path`, `last_assistant_message` and `stop_hook_active`. `SessionEnd`: `session_id`, `reason`, `transcript_path`, `cwd`. Subagent `PreToolUse`/`PostToolUse` payloads also carry `agent_id` and `agent_type`. The recorded `spawn_agent` input on `0.179.0` contained `task_name` and `message`. The `0.167.0-alpha.3.2` recording also included `fork_turns`.
- Model requests: `PostModelRequest` fires after every model request, a subagent's included, on Codex `0.164.0` and later. Older releases ignore the hook in `hooks.json`. Each request is recorded as one `llm_response` event:
  - Fields: `model`, `status` (`completed`, `failed` or `cancelled`), `error` when Codex sends one, `turn_id` and `token_usage` as sent, plus `input_tokens`, `output_tokens` and `total_tokens` copied from it. A subagent's request also has its `agent_id` and `agent_type`.
  - `token_usage` has `input_tokens`, `cached_input_tokens`, `cache_write_input_tokens`, `output_tokens`, `reasoning_output_tokens` and `total_tokens`. `input_tokens` already includes the cached and cache-write tokens, `output_tokens` already includes the reasoning tokens, and `total_tokens` is `input_tokens + output_tokens`. Do not add the parts to the totals.
  - The session's `total_tokens` is the sum of `total_tokens` over its requests. Its `llm_requests` stays 0, because it counts `llm_request` events and this hook records none; `validate` and `backfill` rely on that.
  - A failed request has the error text and no `token_usage`; a cancelled request has neither. Neither is recorded as an `error` event.
  - A failed request counts as a session error: the hook adds it to the session's `errors`, and `timeline`, `stats`, `dashboard`, error rates and the other session error counts include it. A cancelled request, which Codex records when the user interrupts or the turn is aborted, is not an error. See [Session error counts](production.md#session-error-counts).
  - The exports report a failed or cancelled request as an error (ERROR span status and `error.type` in OTLP GenAI, level `ERROR` in Langfuse); see [Failed and cancelled model requests](production.md#failed-and-cancelled-model-requests).
  - `cost` and the exports use these recorded counts for the request; see [Responses recorded without a request](production.md#responses-recorded-without-a-request).
  - A tool result can arrive before `PostModelRequest`. In the `0.179.0` recording of `false`, both tool hooks ran before the first model response hook. Do not infer request boundaries from adjacent events.
- The verification also recorded `PreModelRequest` separately. Setup registers only `PostModelRequest` for model activity.
  - The nine recorded requests on `0.179.0` each had matching `request_id`, `thread_id`, `turn_id`, `kind` and `attempt_number` on the pre and post hooks. The post hook also supplied `response_id`. AgentTrace records usage and `turn_id` from the post hook. It omits the `request_id`, `thread_id` and `response_id` fields. There is no `llm_request`, parent event or request duration. The entry declares this with `results_without_requests`, and `health` reports one `declared_results_without_requests` provider limitation.
- Codex can also replay an action for review. The [0.179.0 hook schema](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/hooks/src/schema.rs#L311-L314) specifies that `PreToolUse` with `review_only: true` has no execution or result. AgentTrace ignores that preview. This case has a separate regression test and did not occur in the live runs.
- Known gaps:
  - `SessionEnd` reported `other` in all three runs, so the event did not explain why the session ended.
  - No event links a subagent to the `spawn_agent` call that started it (that result names only the task).
  - A failed shell command can produce a normal `PostToolUse` without an exit code. For `false` the `tool_response` was empty. AgentTrace records a `tool_result`, which alone cannot establish success.
  - Token usage is recorded only on Codex `0.164.0` and later, and only once `PostModelRequest` is trusted. `llm_response` events have no request event, `parent_id` or duration.
  - Shell calls arrive as tool `Bash` with `tool_input.command`; file and command detail depends on those payloads.
- For a run without hooks, [`agent-strace import`](commands.md#copilot-and-codex-transcripts) builds a session from its rollout in `$CODEX_HOME/sessions`. The local Codex `SessionEnd` hook can also [recover an assertion's line number](security.md#codex-assertion-locations) from a matching completed file change. This requires the rollout at capture time. Remote collectors and metadata-only hooks skip it.
- To verify capture, finish a new local session and run `agent-strace setup --cli codex --verify --live` in the same directory. Confirm the selected session matches the new run.

## GitHub Copilot CLI

- Config: `~/.copilot/hooks/agent-strace.json`, or `$COPILOT_HOME/hooks/agent-strace.json` when `COPILOT_HOME` is nonblank. Setup and session discovery preserve leading and trailing spaces in a directory name. The [agent-strace Copilot CLI plugin](copilot-plugin.md) registers the same hooks. Use one or the other.
- Rollback: setup writes a dedicated file and leaves other Copilot hook files unchanged. Remove it with `rm ~/.copilot/hooks/agent-strace.json` or, for a nonblank custom path, `rm "$COPILOT_HOME/hooks/agent-strace.json"`. If you installed the plugin instead, run `copilot plugin uninstall agent-strace`.
- Coverage: session start and end, user prompts, tool calls and results, failed tools (`postToolUseFailure`, recorded as `error` events), `agentStop` (recorded as an `assistant_response` with empty text) and the parent's `subagentStart`/`subagentStop` hooks (recorded as `subagent_start`/`subagent_stop` events). Response text is unavailable.
- Verified with Copilot CLI `1.0.129` on 2026-12-19 through `agent-strace setup --cli copilot`. Five `copilot -p` runs covered a plain prompt, a file read followed by a shell command and edit, a missing file and `false`, an explicitly denied shell call, and a `task` using an `explore` subagent. An interactive file read ended with `/exit`. The runs used a throwaway workspace, temporary hooks, package cache and trace directories, and scoped tool permissions. All nine setup hooks fired across the runs. The replay tests retain recordings for `1.0.107`, `1.0.103-0` and `1.0.94-3`.
- The two startup hooks can race. In all six runs on `1.0.129`, `sessionStart` had the earlier timestamp. The prompt followed 8 to 16 ms later in the five non-interactive runs, yet one trace recorded `user_prompt` first. This also happened in four of five runs on `1.0.107`. The entry declares `events_before_start`, so `health` and OTLP GenAI report the provider limitation `declared_events_before_session_start` and `validate` reports an informational finding.
- Interactive mode: no hook fires when the CLI starts. `sessionStart` (source `new`, with `initialPrompt`) fires with the first prompt, and `/exit` ends the session with `sessionEnd` reason `user_exit`. A `copilot -p` run ends with reason `complete`.
- Tool calls: from `1.0.107`, `preToolUse`, `postToolUse` and `postToolUseFailure` carry `toolCallId`, the same value on a call's pre and post hooks. agent-strace records it as `tool_use_id` and pairs each result or error with the call that has the same ID, so concurrent calls of the same tool pair correctly. Earlier versions send no call ID; their results are paired with calls by tool name. In the recordings, two calls could start before either result arrived.
- Subagents: an `explore` subagent started with the `task` tool records prompt, tool and stop events under its own session ID, with no `session_start` and no `session_end`. Its metadata is written as `github-copilot (no session-start)`, which `health` maps to this entry; the session is `partial`. The parent fired `subagentStart` and `subagentStop`. [GitHub documents an exception](https://docs.github.com/en/copilot/reference/hooks-reference#subagentstart) for the built-in `general-purpose` agent, which emits neither lifecycle hook.
  - The parent's trace gets `subagent_start` and `subagent_stop` events with `agent_type`, `agent_name`, `stop_reason` (stop only) and, when the payload names the child, `child_session_id`. The `response` text is not recorded; the `task` tool result already carries it.
  - When the payload names the child, the child's `meta.json` gets `parent_session_id`, `depth` (parent depth + 1) and, when exactly one `task` call is pending in the parent, `parent_event_id` pointing at that `tool_call`. Otherwise `parent_event_id` stays empty. [`tree`](commands.md#tree), `replay --tree`, `replay --expand-subagents` and `stats --include-subagents` then show the child under its parent.
  - Only the child's metadata is changed, atomically under the store write lock; its hash-chained `events.ndjson` is never rewritten. A missing child is never created, an existing link to a different parent is kept, and erased, pending-deletion, pending-tag and cross-tenant children are skipped with the same checks as `backfill-meta`. The outcome is recorded as `child_link` on the parent event (`linked`, `already_linked`, `missing_child`, `different_parent`, `erased`, `tenant_mismatch`, ...). Later hook writes to the child's metadata, including a late `sessionStart`, keep the link.
  - Payload fields observed on `1.0.129` and `1.0.107`. `subagentStop`: `sessionId` (parent), `agentId` (child session ID), `agentType`, `agentName`, `parentAgentId`, `response`, `stopReason`, `stop_hook_active` and `transcriptPath`. `subagentStart`: `sessionId`, `agentId`, `agentType`, `agentName`, `parentAgentId` and `transcriptPath`. Neither carries the `task` call's `toolCallId`. On `1.0.103-0`, `subagentStart` sent only `sessionId`, `agentName` and `transcriptPath` in some runs; when `subagentStart` does not name the child, as in `1.0.94-3`, the link is made at `subagentStop`.
  - Existing installs do not have these hooks: re-run `agent-strace setup --cli copilot`, or update the plugin. Sessions captured before then stay unlinked; `backfill-meta` does not link them.
- Additional recorder-only hooks showed the following behavior on `1.0.129`.
  - `userPromptTransformed` fired after every `userPromptSubmitted`, in the parent and in subagents, with `prompt` and `transformedPrompt` (the prompt with a `<current_datetime>` block prepended).
  - `permissionRequest` fired for granted shell and file-writing calls and for the command blocked by `--deny-tool`. The explicit denial produced no `notification`. A permission prompt in the `1.0.107` recording did produce one.
  - `preMcpToolCall`, `preCompact` and `errorOccurred` did not fire in these runs.
- Transcript: Copilot writes every session to `~/.copilot/session-state/<sessionId>/events.jsonl` (under `$COPILOT_HOME` when nonblank), with response text, models, token usage and the outcome of every tool call. [`agent-strace import`](commands.md#copilot-and-codex-transcripts) builds a full session from that file when no hooks ran, and [`import --enrich`](commands.md#enriching-a-copilot-hook-session) adds what the hooks missed to a hook-captured session. The format is undocumented, so both read it defensively.
- Known gaps:
  - `agentStop` carries a stop reason and transcript path but no response text, so stop events have empty text. [`import --enrich --with-text`](commands.md#enriching-a-copilot-hook-session), or `AGENT_STRACE_ENRICH=text` at session end, adds the response text from the session's `events.jsonl`.
  - Hook payloads carry no model name or token usage. [`import --enrich`](commands.md#enriching-a-copilot-hook-session), or `AGENT_STRACE_ENRICH=1` at session end, adds both from the session's `events.jsonl`.
  - Subagent hooks carry no tool call ID, so a subagent's `parent_event_id` is set only when exactly one `task` call is pending. Before `1.0.107`, tool hooks carry no call ID either, and results are paired with calls by tool name.
  - A shell command that exits non-zero arrives as `postToolUse` with `resultType` `success`. The exit code is only in the result text, so it is recorded as a `tool_result`, not an `error`.
  - Denied tools can leave a `tool_call` without a result or error. Setup omits `permissionRequest`, `notification`, `userPromptTransformed`, `preCompact` and `errorOccurred`. [`import --enrich`](commands.md#enriching-a-copilot-hook-session) can add the outcome from the session's `events.jsonl`.
  - Child hooks in `1.0.129`, `1.0.107` and some `1.0.103-0` runs carry `agentId`, `agentType` and `parentAgentId`; agent-strace links only from the parent's subagent hooks and does not use them.
  - File and command activity is visible only in tool arguments and results; no `file_write` events are recorded.
  - Stores written before agent-strace 0.97.0 have no metadata for subagent sessions. Run `agent-strace backfill-meta --apply` to make them visible.

## GitHub Copilot cloud agent

Coverage is **partial**, and the entry is **unverified**: no live cloud agent job has been recorded. See [Copilot cloud agent capture](copilot-cloud-agent.md) for setup and the GitHub documentation it relies on.

- Config: `.github/hooks/agent-strace.json` plus `.github/hooks/agent-strace-cloud.sh`, on the repository's default branch. The cloud agent loads only `.github/hooks/*.json` from the cloned repository; local Copilot plugins and `~/.copilot` hooks do not run there.
- Rollback: delete both files from the default branch, then remove the `AGENT_STRACE_ENDPOINT` and `AGENT_STRACE_AUTH_KEY` Agents secrets and the collector firewall allow rule.
- Transport: the sandbox filesystem is discarded when the job ends. Events survive only when each hook streams them to an [`agent-strace server`](server.md) collector named by the `AGENT_STRACE_ENDPOINT` Agents secret and allowed by the cloud agent firewall.
- Privacy: by default events are redacted before they leave the sandbox. Agents secrets are readable by the agent, so the collector key must guard nothing else.
- Captured, when events reach the collector (`captured_signals`):
  - Session start, once per job (sessionStart)
  - The job prompt, at most once per job (userPromptSubmitted)
  - Tool calls with tool name and arguments (preToolUse)
  - Tool results (postToolUse)
  - Failed tool calls (postToolUseFailure)
  - Agent stop reason (agentStop)
  - Subagent start and stop (subagentStart, subagentStop)
  - Session end with reason complete, error, or timeout (sessionEnd)
- Not captured (`not_captured_signals`):
  - Assistant response text and reasoning
  - Model name and token usage
  - errorOccurred, userPromptTransformed, and preCompact events, which fire in cloud agent but are not registered
  - permissionRequest and notification events, which do not fire in cloud agent
  - Setup steps, firewall blocks, and other job log output that does not pass through a hook
  - Any event recorded while AGENT_STRACE_ENDPOINT is unset or the collector is unreachable; it is discarded with the sandbox
  - Every event of a job in which agent-strace is not on PATH and the one-time install fails
  - Links between sessions of separate jobs on the same pull request; each job is recorded as its own session
  - Workflow artifact or pull request attachment upload
- Known gaps: the Copilot CLI gaps for `agentStop` text, model and token usage, tool call IDs, and file and command activity also apply. Recorded sessions name the `github-copilot` agent, so `health` and evidence reports apply the GitHub Copilot CLI entry rather than this one.

## OpenCode

Coverage is **partial**, and the entry is **unverified**: runs with OpenCode 2.4.3 were checked by hand, but no recording has been added as a fixture for a [verification run](#verification-policy). OpenCode has no command hooks. `agent-strace setup --cli opencode` installs a plugin that OpenCode loads on its own; see [OpenCode setup](setup.md#opencode).

- Config: `~/.config/opencode/plugins/agent-trace.js`, under `$OPENCODE_CONFIG_DIR` or `$XDG_CONFIG_HOME/opencode` when set. Setup backs up a different `agent-trace.js` it did not write to `agent-trace.js.agent-strace.bak`, and never overwrites that backup.
- Rollback: delete the file, or add `"-agent-trace"` to `"plugins"` in `opencode.json` to turn it off without deleting it.
- Transport: the plugin runs `agent-strace hook --provider opencode` with each event on stdin. Sessions are labelled `opencode`, and `health` applies this entry.
- Scope: only sessions whose directory is in a git repository are recorded, because [`review`](review.md) matches sessions to branches. Set `AGENT_STRACE_OPENCODE_SCOPE=all` in OpenCode's environment to record every session.
- Captured (`captured_signals`):
  - Session start when a run begins, with source resume for a session recorded before (session.execution.started)
  - User prompts (prompt hook)
  - Tool calls with tool name and arguments (tool.execute.before)
  - Tool results and failed tool calls (tool.execute.after)
  - The last assistant reply and the run outcome when a run ends (session.execution.succeeded, failed or interrupted)
  - Session end when a run ends, or when the session is deleted or archived
  - Subagent start and stop in the parent's trace, with the child session linked to its parent
  - Each model step's model, token counts (input, cache reads and writes, output and reasoning) and the cost OpenCode recorded, as one llm_response (session.step.started, session.step.ended and session.step.failed)
- Model steps: each step OpenCode runs (one model request) is recorded when it ends, as an `llm_response` with the same fields a Codex `PostModelRequest` gives: the model, and `token_usage` with cached input inside `input_tokens` and reasoning inside `output_tokens`. OpenCode reports input without the cache and output without reasoning, so the plugin's counts are added up that way, and the cost report and evidence packet price them. The record keeps the step's message ID, its finish reason, the model's provider, and `cost_usd`, the cost OpenCode recorded: what the endpoint reported it charged, else its catalog price, which can be zero, as under a subscription. A failed step is a failed request and counts as a session error, with only the error's type, message and HTTP status kept, never the provider's response body. A step you interrupt is a cancelled request, not an error. A step is recorded only into a run in progress, so it never reopens one.
- Runs: an OpenCode session never ends; it waits for the next prompt. The plugin records each run (the agent's work on one prompt) as a `session_start` and `session_end` pair in the same trace. A subagent can run in the background: the parent's run may end first, and when the subagent's result arrives OpenCode starts a new run with it, which the plugin records the same way. The first run starts the session, later runs resume it, and the end reason is `completed`, `error`, `interrupted`, `deleted` or `archived`. While a run is in progress, `health` reports the session as still active. The reply recorded at the end of a run is the assistant text after the run's prompt or subagent result, so a run that ends before it replies records no reply.
- Subagents: OpenCode runs a subagent in a child session with its own ID. The plugin records the child as its own session, adds `subagent_start` and `subagent_stop` events to the parent's trace, and links the child's `meta.json` to the parent, as for [GitHub Copilot CLI](#github-copilot-cli). [`tree`](commands.md#tree) and `replay --expand-subagents` then show the child under its parent. When the parent run ends first, for example when you interrupt it while a subagent works, the subagent's later start or stop is added to the parent only if a new parent run has begun, as when a background subagent's result arrives, so nothing follows a `session_end` outside a run.
- Not captured (`not_captured_signals`):
  - Reasoning text, and the session's model at session start: each model step records its own model
  - Sessions outside a git repository, unless AGENT_STRACE_OPENCODE_SCOPE=all
  - Tool calls that a provider runs itself, such as the subagent tool under the claude-agent provider, which do not pass through OpenCode's tool hooks
  - Token usage OpenCode records outside model steps, such as title generation and compaction (session.usage.recorded)
  - Events from an OpenCode version whose plugin API differs from 2.4
- Known gaps:
  - Checked by hand with OpenCode 2.4.3 (opencode run: prompts, tools, a resumed session and a background subagent), but no recording has been added as a fixture. Tests replay the hook payloads the plugin sends.
  - OpenCode sessions have no end. Each run (the agent's work on one prompt or one background subagent result) is recorded as a start and end pair, so a session that is still running shows as active and a later run resumes it.
  - A subagent session is linked to its parent only when the parent session is recorded too.
  - Model steps follow the event schema and token fields of OpenCode 2.5.1, checked against its API description and a 2.5.1 session's messages; no recording of the step events has been added as a fixture.
  - A session that records model steps is priced from them alone, as for Codex. An OpenCode session resumes across runs, so in a session whose earlier runs were recorded before the plugin sent model steps, those runs add no tokens.

## Entire checkpoints

Entire records agent sessions as git checkpoints. `agent-strace review --entire --commits RANGE` reads the checkpoints that `Entire-Checkpoint` trailers in the range name as sessions, and [`agent-strace import --entire`](commands.md#entire-checkpoints) stores them in the trace store; nothing is installed. Every session read this way is graded `partial`: see [sessions read from a checkpoint](evidence-health.md#sessions-read-from-a-checkpoint). The entry is **unverified**: the unit tests build checkpoints from Entire's format in temporary repositories, and a weekly [format drift check](#format-drift-check) reads checkpoints that real Entire releases write from a synthetic session, but no agent session has been recorded with Entire for a [verification run](#verification-policy). For the reviewer workflow, in CI and in a local clone, see [Review PRs from Entire users](review.md#review-prs-from-entire-users).

- Config: refs/entire/checkpoints/ or the entire/checkpoints/v1 branch, in the clone. A normal clone or fetch does not bring the refs; fetch them with `git fetch origin 'refs/entire/checkpoints/*:refs/entire/checkpoints/*'`.
- Rollback: nothing to roll back. agent-strace reads checkpoints with git and changes nothing in the repository, in Entire's settings or in any agent's hooks. `import --entire` writes only to the trace store; delete a session's directory there to remove it.
- Read: each checkpoint's `metadata.json` and, for each session, its `metadata.json`, its compact transcript `transcript.jsonl` and its `prompt.txt`. When a session has no compact transcript, its prompts come from `prompt.txt` and its file writes from the files its metadata lists.
- Never read: `full.jsonl`, the agent's native transcript.
- Privacy: Entire redacts secrets before it writes a checkpoint. agent-strace removes the project root and home directories from every string and runs its own secret redaction before any text is cut.
- Coverage: prompts, assistant text, tool calls and tool results from the compact transcript, with the model and token counts the checkpoint carries. The token total adds fresh input, output, cache reads and cache writes. The session start and end are written by agent-strace from the checkpoint metadata. File and command activity is visible in tool arguments and results; a Codex `FileChange` whose result is a success is also recorded as file writes.
- Known gaps:
  - Read from a checkpoint after the session, not captured by agent-strace hooks while it ran. A checkpoint is the session author's own record. Entire signs its commit when the author's git signs commits; a good signature shows who wrote the record, not that it is true, so its state is reported and not graded.
  - Reasoning, system prompts and anything else the compact transcript leaves out are absent.
  - Long tool results keep only their start and end, and long prompts and assistant text only their start. Text is cut after secret redaction.
  - Approval decisions, permission modes and subagent transcripts are not read.
  - Turn timestamps can be missing or shared by several events; an event without one takes the time of the event before it.
  - Exit codes are recorded only when the agent's compact transcript carries them. Failed tool calls are tool results marked as errors, not `error` events.
  - The checkpoint records no session start, end or stop.

### Format drift check

Entire publishes nightly pre-releases and its checkpoint layout can change between releases. The [`Entire format drift`](https://github.com/Siddhant-K-code/agent-trace/blob/main/.github/workflows/entire-drift.yml) workflow checks that agent-strace still reads what Entire writes. It runs every Tuesday and can be started manually from the Actions tab. It does not run on pushes or pull requests, so a new Entire release never fails an unrelated change.

The workflow runs twice on `ubuntu-latest`: once with a pinned Entire release, `v0.13.5`, whose `entire_linux_amd64.tar.gz` SHA-256 is written in the workflow, and once with the newest release, pre-releases included, checked against that release's `checksums.txt`. A tarball whose checksum does not match fails the run before it is unpacked. For each release, [`scripts/entire_drift_check.py`](https://github.com/Siddhant-K-code/agent-trace/blob/main/scripts/entire_drift_check.py):

1. creates a temporary git repository with its own `HOME`, XDG directories and git config, and enables Entire for Claude Code with telemetry, the update check and session pushes off;
2. replays a synthetic Claude Code transcript, [`tests/fixtures/entire_drift/claude-code-transcript.jsonl`](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/fixtures/entire_drift/claude-code-transcript.jsonl), through Entire's Claude Code hooks (`entire hooks claude-code session-start`, `user-prompt-submit` and `stop`), applies the session's edits and commits them, so Entire's git hooks add the `Entire-Checkpoint` trailer and write the checkpoint. No model, account or network is used;
3. runs `agent-strace review --entire --format json` and `agent-strace import --entire` on the commit, and fails unless the session is read from the checkpoint with its prompt and its `Read`, `Edit` and `Bash` tool calls, review finds rationale, scope or validation evidence, and neither command reports a checkpoint or session it skipped.

It does this once with the `refs/entire/checkpoints/` refs and once with the `entire/checkpoints/v1` branch. The report, with the Entire version, its SHA-256 and what drifted, is written to the run summary. The check passed with Entire 0.11.6, 0.12.0, 0.13.1, 0.13.5 and 0.13.6-nightly.202611280615 on 2026-11-30. A passing run does not make the entry verified: the session is synthetic and no agent ran.

Run it locally on macOS or Linux with Python 3.10 or newer, from the repository root:

```bash
ENTIRE_BIN=/path/to/entire python3 scripts/entire_drift_check.py
python3 scripts/entire_drift_check.py --entire /path/to/entire --backend refs --keep
```

The script never uses your home directory, your git config or an existing repository. `--backend` checks one backend (`refs` or `branch`) instead of both, and `--keep` keeps the temporary repositories for inspection. Exit status 0 means every backend passed, 1 means agent-strace did not read what that Entire release wrote, and 2 means invalid arguments, a missing tool or a work directory that cannot be created.

When the newest release fails, compare the kept repository's checkpoint with the reader in `src/agent_trace/entire_checkpoint.py`. To move the pin, set `PINNED_TAG` and `PINNED_SHA256` in the workflow to a release tag and the SHA-256 on the `entire_linux_amd64.tar.gz` line of that release's `checksums.txt`.

## Claude Code GitHub Action

`anthropics/claude-code-action` writes every message of a run to an execution file and names it in its `execution_file` output. [`agent-strace import --claude-action`](commands.md#claude-code-github-action-runs) stores the run as a session, and the GitHub Action does it with the `import-claude-action` input; nothing is installed. Coverage is **partial**, and every session imported this way is graded `partial` at best: see [sessions imported from a Claude Code Action run](evidence-health.md#sessions-imported-from-a-claude-code-action-run). The entry is **unverified**: the unit tests build execution files from the Action's and the Agent SDK's source, but no live run has been recorded. For the workflow, see [Agents that run in CI](ci-agents.md#claude-code-github-action).

- Config: $RUNNER_TEMP/claude-execution-output.json (the Action's execution_file output). The file exists only in the job that ran Claude; to review in another job, upload it as an artifact.
- Rollback: nothing to roll back. agent-strace reads the file the Action wrote and changes nothing in the workflow, the Action or Claude Code's settings. Delete the session's directory in the trace store to remove an import.
- Privacy: the file holds full tool output whatever `show_full_output` is set to. agent-strace runs its secret redaction on import, before any text is cut, unless the trace store turns redaction off.
- Captured (`captured_signals`):
  - Session ID, working directory, model, Claude Code version, permission mode, tools and MCP server status (system/init)
  - Tool calls with tool name and arguments (tool_use blocks of assistant messages)
  - Tool results, including failed ones (tool_result blocks of user messages)
  - Assistant text and token usage, counted once per model response
  - Subagent messages, in their own context stream
  - API errors on assistant messages
  - Run outcome, turn count, reported cost, permission denials and errors (result)
- Not captured (`not_captured_signals`):
  - The prompt and the GitHub context the Action builds, which are not in the file
  - Reasoning and system prompts
  - A per-event time for anything but assistant messages
  - Any run whose job was cancelled or timed out, or ran with RUNNER_TEMP unset, since the Action writes no file then
  - Steps of the job outside Claude Code
- Known gaps:
  - Read from the Action's output after the run, not captured by agent-strace hooks while it ran. The file is the workflow's own record and carries no signature.
  - Only assistant messages may carry a timestamp, and the Agent SDK says it is for display only. Other events take the latest time before them and are marked inferred.
  - The file is missing when the job is cancelled or times out, or when `RUNNER_TEMP` is unset. When the Agent SDK fails mid-run, the file has no result message and the session ends with status `error`.
  - The prompt is not in the file, so review cannot find the stated rationale in it.
  - On pull requests, the run's `.claude/` settings come from the base branch.
  - Not yet checked in a live run: whether the job also leaves Claude Code's native transcript under `~/.claude/projects/`, and agent-strace hooks passed through the Action's `settings` input.

## Amp thread export

`amp threads export` prints a finished or running Amp thread as one JSON object. [`agent-strace import FILE`](commands.md#amp-threads) stores it as a session; nothing is installed. Coverage is **partial**, and every session imported this way is graded `partial` at best. The entry is **unverified**: the tests read one [real export](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/fixtures/amp_export/thread.json), trimmed and redacted, which is not a full [verification run](#verification-policy). The [plugin example](amp.md) is separate: it runs live.

- Config: The file `amp threads export THREAD_ID` prints
- Rollback: nothing to roll back: agent-strace reads the exported file and changes nothing in Amp. Delete the session's directory in the trace store to remove an import.
- Privacy: the export holds full prompts and tool output. agent-strace runs its secret redaction on import, before any text is cut, unless the trace store turns redaction off.
- Captured (`captured_signals`):
  - Thread ID, working directory, model and Amp version
  - Prompts a person sent
  - Assistant text, and token usage with that of Task subagents
  - Tool calls with tool name and arguments
  - Tool results, exit codes, and why a call failed or was cancelled
- Not captured (`not_captured_signals`):
  - Reasoning and the text Amp injects
  - Messages from other threads, schedules and events (counted)
  - The steps of a Task subagent
  - The results of calls made inside code_exec
  - Which tools ran on Amp's servers
- Known gaps:
  - Read from Amp's export after the run, not captured by agent-strace hooks while it ran. The file is Amp's own record and carries no signature.
  - A thread can still be running, so the session ends at its last exported message.
  - A command that went on in the background, or timed out on a Mac satellite, has no exit code on its own call.
  - The export does not say which code a command ran on.

## Agents without an entry

Gemini CLI, Cursor (now Grok Build) and the [Amp plugin](amp.md#record-threads) record through `agent-strace hook`, but no entry describes what their hooks leave out. `health` assesses no provider limitations for their sessions and says so, so a session whose events all pair up reads `healthy`:

```text
Evidence health: healthy
Provider:  gemini (from hook events)
...
Provider limitations (0):
  not assessed

Capture matrix: no entry applied
Note: The capture matrix has no entry for provider 'gemini'; provider limitations were not assessed.
```

`healthy` here does not mean the agent sent every event. See [Gemini CLI hooks](setup.md#gemini-cli-hooks), [Cursor hooks](setup.md#cursor-hooks) and [Amp](amp.md#record-threads) for what each one records. An Amp thread read with `import` gets the [Amp thread export](#amp-thread-export) entry, also when the plugin later adds turns to it.

## Evidence from other tools

The matrix covers what agent-strace hooks capture, the Entire checkpoints
that `review --entire` reads as sessions, the Claude Code Action runs that
`import --claude-action` reads and the Amp threads that `import` reads. Other evidence that tools recorded
is read separately and reported as
[external evidence](evidence-health.md#external-evidence), never as capture
coverage: Entire checkpoint trailers and their push state, Copilot cloud agent
commits (`Agent-Logs-Url` trailers, or the agent as author or co-author when
no trailer is present, the format observed on 2026-11-16), Claude Code
`Claude-Session` links, Amp `Amp-Thread-ID` links, declared assistance (`Assisted-by`, `Generated-by`
and `Made-with` trailers, agent `Co-authored-by` lines, Google Jules commits
and aider's ` (aider)` name suffix), and Claude Code
OpenTelemetry `safety_event` records. Pass `--commits RANGE` or `--otel-logs FILE` to `health` or
`review`.

## Machine-readable coverage values

The values below are copied from `src/agent_trace/capture_matrix.json`. The fixture test
checks every provider/capability pair so these examples cannot drift from the
published matrix.

| Provider | session_start | session_end | prompt | response | tool | file | command | error | stop | verification_status |
|---|---|---|---|---|---|---|---|---|---|---|
| claude | captured | captured | captured | captured | captured | provider_defined | provider_defined | captured | captured | verified |
| codex | captured | captured | captured | captured | captured | provider_defined | provider_defined | provider_defined | captured | verified |
| copilot | captured | captured | captured | unavailable | captured | provider_defined | provider_defined | captured | captured | verified |
| copilot-cloud | captured | captured | captured | unavailable | captured | provider_defined | provider_defined | captured | captured | unverified |
| opencode | captured | captured | captured | captured | captured | provider_defined | provider_defined | captured | captured | unverified |
| entire | provider_defined | provider_defined | captured | captured | captured | provider_defined | provider_defined | provider_defined | unavailable | unverified |
| claude-code-action | provider_defined | provider_defined | unavailable | captured | captured | provider_defined | provider_defined | provider_defined | unavailable | unverified |
| amp-export | provider_defined | provider_defined | captured | captured | captured | provider_defined | provider_defined | provider_defined | unavailable | unverified |

An entry with incomplete coverage may also set `coverage_status` to `partial` and list `captured_signals` and `not_captured_signals`: plain-language lists of what the template records and what it cannot. They are documentation for readers and are not read by `health` or `validate`. `copilot-cloud`, `opencode`, `claude-code-action` and `amp-export` are partial.

An entry may also list `events_before_start`: event types the provider is known to send before its session start hook. `agent-strace health` reports events of those types before the first `session_start` as the provider limitation `declared_events_before_session_start`. Any other event before the start is still the observed `events_before_session_start`, which makes the session `invalid`.

An entry may also list `results_without_requests`: result event types the provider records with no request event. `agent-strace health` and the dashboard's evidence review report result events of those types with no `parent_id` once, as the provider limitation `declared_results_without_requests`, instead of one orphan each. A result that names a missing request is still an orphan. Codex lists `llm_response`.

`agent-strace validate` reads only these two fields of the entry, for the provider named by hook-written events. It reports each declared gap as one `info` finding and a label of the same name, `declared_events_before_session_start` or `declared_results_without_requests`, which do not change the status: a Copilot trace that begins with its first `user_prompt` and a Codex trace with model requests stay `valid`. An undeclared event type before the start is still an `events_before_session_start` error. A trace with no hook provider, such as an SDK session or an import, gets no exemption, and neither does any trace when the capture matrix cannot be loaded. `validate` does not read the known gaps.

## Verification policy

A provider entry may move to `verified` only when `tested_version`, `last_verified`, and `fixture_test_reference` are all populated from a reproducible verification run. Keeping unknown values explicit prevents stale compatibility claims from looking current.

A verification run uses the provider's real CLI with agent-strace hooks, a throwaway workspace, a temporary trace directory, a harmless prompt and no flags that approve every tool. `tested_version` is the provider's `--version` output and `last_verified` is the date of the run. The hook payloads it records are sanitized into [`tests/fixtures/capture_matrix/`](https://github.com/Siddhant-K-code/agent-trace/tree/main/tests/fixtures/capture_matrix): every value that could identify a person, machine, repository or prompt is replaced with a synthetic one, keeping the payload shape and event order. The `fixture_test_reference`, [`tests/test_capture_matrix_fixtures.py`](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/test_capture_matrix_fixtures.py), replays each fixture through the hook handlers and checks the resulting trace against the entry's coverage and known gaps. To re-verify a provider, repeat the run, refresh its fixture and update `tested_version` and `last_verified`.

## Freshness

A verified entry becomes **stale** when its `last_verified` date is more than 30 days before the check date. The same time limit applies to every provider regardless of release cadence. Hook fields and event order can change within a month. Unverified entries have no date to age and never fail the check.

The [`Capture matrix freshness`](https://github.com/Siddhant-K-code/agent-trace/blob/main/.github/workflows/capture-matrix-freshness.yml) workflow runs the check every Monday and can be started manually from the Actions tab. It fails when a verified entry is stale or its `last_verified` is not a valid `YYYY-MM-DD` date, and writes the report to the run summary. It does not run on pushes or pull requests, so an aging entry never fails an unrelated change. The [release runbook](releases.md#release-order) includes the same check.

Run it locally from the repository root:

```bash
python scripts/check_capture_matrix_freshness.py           # report only, exits 0
python scripts/check_capture_matrix_freshness.py --check   # exits 1 on a stale or malformed entry
python scripts/check_capture_matrix_freshness.py --format json --today 2026-12-01 --max-age-days 45
```

`--today` defaults to the current UTC date and `--max-age-days` to 30. A `last_verified` date one day after the check date counts as verified that day, allowing for a maintainer's time zone. A later date is malformed. If the threshold puts the first stale date beyond year 9999, the JSON report returns `null` for `stale_from`. Exit status 2 means invalid arguments or an unreadable matrix. The script runs from the repository.

To refresh a stale entry:

1. Repeat the verification run described in [Verification policy](#verification-policy) with the provider's current release.
2. Refresh the provider's fixtures in `tests/fixtures/capture_matrix/`, and update its coverage and known gaps if behavior changed.
3. Set `tested_version` and `last_verified` in `src/agent_trace/capture_matrix.json`, and update the provider's row and "Verified with" text on this page.
4. Run `python -m unittest discover -s tests -p 'test_capture_matrix*.py' -v` and the freshness check.

Do not change `last_verified` without a verification run. If a provider cannot be re-verified, leave its entry stale so the report keeps showing it.
