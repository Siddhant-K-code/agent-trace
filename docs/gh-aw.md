# GitHub Agentic Workflows sessions

[GitHub Agentic Workflows](https://github.github.com/gh-aw/) (gh-aw) writes each
run as one `aw_session.jsonl` file in the run's `usage` artifact. The file
follows the
[Unified Agent Session specification](https://github.github.com/gh-aw/specs/unified-agent-session-specification/)
and covers the Claude, Copilot, Codex, Gemini, Pi and custom engines.
`agent-strace import` reads file-format version 1 (specification draft 2.21.0)
and stores the run as an agent-strace session, so `replay`, `explain`, `cost`,
`health`, evidence packets and `export --format otlp|otlp-genai` work on it.
It verifies the file's [checkpoint](#the-checkpoint) and keeps the run's
[grader results and outcome](#grades-and-run-outcome).

`agent-strace export --format aw-session` goes the other way: it writes a
session that agent-strace recorded, from any coding agent, as an
`aw_session.jsonl` file that gh-aw's graders read. See
[Export a session for gh-aw](#export-a-session-for-gh-aw).

## Import a run

```bash
gh run download <run-id> -n usage -D usage
agent-strace import usage/aw_session.jsonl
agent-strace cost claude-run-0001
agent-strace export claude-run-0001 --format otlp-genai --output run.json
```

`gh run download` needs read access to the repository's Actions artifacts and
fails once the artifact has expired. agent-strace does not download artifacts
itself.

On GitHub.com, gh-aw also publishes the same file unzipped as a `uas.jsonl`
artifact. `gh run download -n uas.jsonl` cannot fetch it, because it expects a
ZIP archive (GitHub CLI 2.107.0). Fetch it through the API instead:

```bash
id=$(gh api repos/<owner>/<repo>/actions/runs/<run-id>/artifacts \
  --jq '.artifacts[] | select(.name | endswith("uas.jsonl")) | .id')
gh api repos/<owner>/<repo>/actions/artifacts/$id/zip > uas.jsonl
agent-strace import uas.jsonl
```

A run started by a reusable workflow call prefixes both artifact names with
`call-<id>-`. The file inside the `usage` ZIP is still `aw_session.jsonl`.
GitHub Enterprise Server publishes only the `usage` ZIP.

For a Claude-engine run (the skipped list is shortened here):

```
Imported session claude-run-0001
  8 tool calls, 14 LLM requests, 354166 tokens
  39 events
  Checkpoint verified: sha256 a3632efd898f…, 721 records
  Skipped 663 records not imported: firewall.event 483, firewall.http_access 80, github_api.rate_limit 46, session.info 17, …
  gh-aw graders: 70 results (53 unavailable, 17 pass)
  Safe outputs: noop success
  Replay with: agent-strace replay claude-run-0001
```

The session ID is the main agent's `session.init` or `session.start`
`sessionId` when it is usable (see [`import`](commands.md#import)), else `aw-`
and the first 16 hex digits of the file's SHA-256. Importing the same file
again writes nothing and prints `Session <id> is already imported; nothing
written.`

The gh-aw CLI (`gh extension install github/gh-aw`) can fetch the file too.
Its [`sessions download`](https://github.github.com/gh-aw/setup/cli/#sessions)
command is experimental, and its output may change:

```bash
gh aw sessions download <run-id> -o aw_session.jsonl
agent-strace import aw_session.jsonl
```

It writes the run's published `usage/aw_session.jsonl` unchanged. For a run from
an older gh-aw version, whose `usage` artifact has no `aw_session.jsonl`, it
reconstructs the file from the agent artifact. Reconstruction needs Node.js;
downloading a published file does not. Add `--repo owner/repo` for a run in
another repository. Keep the default JSONL output: agent-strace cannot import
the `--format markdown` or `--atif` output.

agent-strace was tested on files that gh-aw v1.2.2 reconstructed for Claude,
Codex, Copilot and Pi runs, and on a published Claude-engine `aw_session.jsonl`
from December 16, 2026 (specification draft 2.21.0, with a checkpoint and 70
grader results). All of them import, and `cost`, `explain` and `export` work on
them. A file rebuilt from a raw log, such as Copilot's
`agent-stdio.log`, can have no `toolCallId` and no times. Its tool calls and
results then stay unpaired (see [Tool calls](#tool-calls)), and their times are
inferred (see [Times](#times)).

### Review the pull request a run opened

An imported run records no git branch, so name its session when you review
the pull request it opened. From a checkout of the pull request's branch:

```bash
agent-strace review <session-id> --commits origin/main..HEAD
```

The text report then says `(named on the command line)` after the session.
Without the ID, `review` can only link the session by the files it wrote or by
time, and either link is reported as `Evidence:  weak`. See
[How sessions are linked](review.md#how-sessions-are-linked).

## Grade firewall evidence locally

To check the two firewall grades without saving the run, give the original
file from the workflow artifact directly to the command. Use `-` to read
the original bytes from standard input.

```bash
agent-strace import --grade-firewall usage/aw_session.jsonl
agent-strace import --grade-firewall - --format json < usage/aw_session.jsonl
```

On [run 49714745813](https://github.com/github/gh-aw/actions/runs/49714745813)
the text report reads

```text
Local firewall grades (gh-aw v1.4.15 rules, v3)
  Token accounting coverage   100.00% (12/12 requests)
  Network denials             0 (21 allowed, 26 ignored)
```

AgentTrace calculates both measurements in memory using the
[gh-aw v1.4.15 rules](https://github.com/github/gh-aw/blob/v1.4.15/pkg/cli/graders_native_firewall.go).
It reads the agent phase of the two protected firewall sources before any
import transformations. It excludes detection records and ignores embedded
grades and workflow thresholds. No gh-aw installation is needed.

- `token-accounting-coverage` is the fraction of distinct recorded proxy
  request IDs with valid base input and output counts. A recorded zero counts.
  A request missing a count stays in the denominator. An unknown or masked ID
  or conflicting counts for the same ID make coverage unavailable.
- `network-denial-count` counts explicit `TCP_DENIED` decisions by source
  index in one audit stream. A remote HTTP 403 alone proves nothing about
  enforcement. An observed allow can establish zero denials. A stream
  containing only `NONE` or `NONE_NONE` cannot.

The local check requires a valid [checkpoint](#the-checkpoint) and the
original collector inventory even when gh-aw can grade a file without
them. A missing checkpoint or inventory makes both results unavailable.
Each stream must match its declared counts and indexes. Conflicting rows
or a warning for a source or its directory invalidate the affected
measurement. The check accounts for warnings persisted in source records
as well as those reported by the collector. A masked or missing warning
path, a gap or duplicate in the collector indexes, or an inconsistent
warning count prevents both measurements. Use a trusted
artifact. A checkpoint and a recounted inventory can both be regenerated
after records are removed.

`--format json` returns `gh_aw_reference`, `implementation_version`,
`checkpoint` (`valid` or `absent`) and `recomputed` keyed by grader ID.
A measured result has `status: pass`,
`value` and aggregate `counts`. The status means the measurement was
available, even if the count of denials is positive. For an unavailable
measurement, `value` is null and `reason` is a fixed code. A normal import
separately retains the run's [recorded grades](#grades-and-run-outcome).

| Unavailable reason | Meaning |
| --- | --- |
| `missing_checkpoint` | No checkpoint was present. |
| `missing_inventory` | The collector summary is absent. |
| `invalid_inventory` | Collector indexes, source declarations or warning counts are inconsistent. |
| `unscoped_warning` | A warning cannot be safely attributed to a path. |
| `source_warning` | A warning affects the proxy source or its directory. |
| `inconsistent_source` | A proxy record has an unexpected type or an invalid source index. |
| `conflicting_coordinate` | Different proxy records claim one source index. |
| `incomplete_source` | The proxy stream has fewer distinct records than declared. |
| `no_records` | No protected proxy records were available. |
| `missing_request_id` | A request ID is missing, ambiguous or masked. |
| `conflicting_request_counts` | Base token counts disagree for a repeated request ID. |
| `inconsistent_capture` | An audit warning, conflicting index or inventory mismatch prevents a reliable count. |
| `missing_access` | No protected audit records were available. |
| `malformed_audit` | An audit record has an unexpected type. |
| `multiple_streams` | More than one audit stream contains access records. |
| `unrecognized_decision` | An audit decision is missing or unknown. |
| `no_decisions` | All audit records were ignored. |

This mode always requires the collector inventory. Conflicting audit
records therefore report `inconsistent_capture` before any decision is
evaluated, as in gh-aw v1.4.15 when an inventory is present.

An unreadable file (`unreadable_input`), failed checkpoint verification
(`invalid_checkpoint`), wrong header (`invalid_header`), newer session or checkpoint version
(`unsupported_version`) or invalid event (`malformed_record`) exits 1.
The command prints a fixed error on stderr and no report.

This mode skips the trace store and telemetry. It prints no request IDs,
token amounts, hosts, URLs, per-request times or source text. Aggregate
counts can still reveal activity levels. The command leaves the original
file and the contents of `export --format aw-session` unchanged.

## The header

The first record must be `session.format` with a whole-number `data.version`.
A file with that header is never read as a Claude Code transcript. These print
one line, exit 1 and write nothing:

- `Cannot import <path>: no session.format header; an aw_session.jsonl file
  starts with one`: the first record is shaped like a unified session event
  (a dotted `type` and a `provenance.component`) but is not the header.
- `Cannot import <path>: invalid session.format header: data.version must be a
  whole number of at least 1`
- `Cannot import <path>: unsupported aw_session format version 2; this
  agent-strace reads version 1`

## The checkpoint

Since specification draft 2.19.0, gh-aw ends each file with one
`session.checkpoint` record: the SHA-256 of every byte before that line and
the number of records those bytes hold (T-UAS-095 to T-UAS-097). The import
reads the file's original bytes and checks it before it writes anything:

| State | What the import does |
|---|---|
| Valid: well formed, last in the file, digest and record count match | Imports the run. Prints `Checkpoint verified: sha256 <first 12 hex digits>…, <n> records`. `session_start` keeps `source_checkpoint` with `state: valid`, `algorithm`, the first 16 hex digits as `digest_prefix`, and `event_count` |
| Absent, as in files from before draft 2.19.0 | Imports the run. Prints `No session.checkpoint: the file's integrity is not verified`. `session_start` keeps `source_checkpoint: {"state": "absent"}` |
| Invalid | Prints one line, exits 1 and writes nothing |

The hash covers the bytes as stored, so CRLF line endings or extra spaces
verify when the checkpoint was computed over them. Records are the file's
LF-delimited lines, read from the same bytes that were verified; a CR inside
a line is JSON whitespace. A checkpoint is invalid when its digest or record
count does not match, anything follows its line (even one blank line), its
line does not end with LF, there are two, a line before it is blank or not a
JSON record with a nonempty string `type` and object `data` (`NaN` and
`Infinity` are not JSON), or it is malformed: extra or missing fields, a
repeated member, an algorithm other than `sha256`, a digest that is not 64
lowercase hex digits, a `provenance` that is not the collector's
`usage/aw_session.jsonl` with `index` equal to `eventCount`, or a checkpoint
version other than 1. So is a file with a line that names `session.checkpoint`
but is not JSON, such as a download cut short inside the checkpoint, or a
record with more than one `type` member when one of them is
`session.checkpoint`. A legacy Agy engine step of the same type (from
`agent-stdio.log`, with empty `data` or `step_type: checkpoint`) is not a
checkpoint, as in gh-aw's own verifier; it is counted as
`session.checkpoint (legacy Agy step)`. The error names the reason, for
example:

```
Cannot import uas.jsonl: invalid session.checkpoint: digest mismatch: the checkpoint records a3632efd898f…, the bytes before it hash to 81f3919d76a4…
```

A checkpoint detects corruption and edits that did not recompute it. It does
not show who wrote the file: anyone who can rewrite it can write a new
checkpoint. To import a file you changed on purpose, delete its last line. It
then imports as unverified, which is what it is.

The store would redact a 64-digit hex string as a possible secret, so
`session_start` keeps only the first 16 digits of the digest. The full digest
stays in the file.

## What is kept

| Record | Stored as |
|---|---|
| `session.init`, `session.start`, `workflow.info`, `session.collection` | Session metadata: `session_start` holds `mode: aw-session-import`, `format_version`, `engine`, `model`, `cwd`, `workflow`, `repository`, `trigger_type`, `gh_aw_version`, `awf_version`, `agent_version` and `run_id` when recorded |
| `user.message` | `user_prompt` |
| `assistant.message`, `assistant.refusal` | `assistant_response` text (a refusal keeps `stop_reason`, `policy_category`, `explanation`; a partial refusal is skipped) |
| `tool.execution_start` | `tool_call` with `tool_name`, `arguments`, `tool_use_id` (the `toolCallId`) and `mcp_server_name` |
| `tool.execution_complete` | `tool_result`, or `error` when the call failed, linked to its call |
| `firewall.token_usage`, `usage.report` | `assistant_response` with the recorded token usage |
| `session.error` | `error` (warnings and lower severities are skipped) |
| `subagent.started`, `subagent.completed`, `subagent.failed` | `subagent_start`, `subagent_stop` |
| `session.result` | `session_end` fields, as a snapshot |
| `agent.execution` | `session_end` `exit_code`, `error_categories`, `error_codes`, `error_types` |
| `grader.manifest`, `grader.result` | `session_end` `graders` and `grader_run`; see [Grades and run outcome](#grades-and-run-outcome) |
| `workflow.job_result`, `detection.result`, `firewall.agent_runtime_outcome`, `routing.observation`, `safe_output.execution` | `session_end` `job_results`, `threat_detection`, `runtime_outcome`, `routing_verdict`, `safe_outputs` |
| `session.checkpoint` | Verified, not stored; see [The checkpoint](#the-checkpoint) |

Every stored event keeps its record `type` as `source_type`, its source
`provenance` (`component`, `phase`, `path`, `index`, `timestampMs`,
`attemptId`, `startupAttemptId` and a short `native`), and a `context_stream`:
`main` for the agent phase, the phase name (such as `detection`) for other
phases, or `sidechain:<agentId>` for a subagent's events. Text is redacted
before it is stored and cut at 2,000 characters, as in other imports. An
object kept as text, such as structured tool output, is redacted by key
(`password`, `token`, `authorization` and the like) before it becomes text.

### Tool calls

A completion pairs with the start that has the same `toolCallId` in the same
phase, artifact path and subagent. A paired result has `parent_id` set to its
call and `duration_ms` from the recorded `durationMs`, else from the two
timestamps when both are recorded. A completion with no matching start is
kept unpaired; a start with no completion stays a call with no result. Both
show as unpaired tool [evidence gaps](evidence-health.md#observed-checks).

`success: false`, `isError: true`, a non-zero `exitCode` or a failed `status`
(such as `error`, `cancelled` or `timeout`) makes the completion an `error`
event, which `explain`, `health` and the exporters treat as a failed tool.
`success: true` is stored as `success: true`. When the completion records no
outcome, the `tool_result` has no `success` field: the outcome is unknown, not
assumed.

`outputTruncated: true` is stored as `output_truncated: true`. The source kept
only part of the output, so `review` reads no
[runner summary](review.md#findings) from such a result. Nor does it read one
from output the import cut at 2,000 characters.

### Tokens and cost

Each `firewall.token_usage` record is one model request. Its usage is stored
on an `assistant_response` with `model`, `provider` and the `requestId` as
`message_id`; a record that repeats a `requestId` is skipped. A `usage.report`
without a `requestId` is skipped when the same phase has firewall usage, because
it would count the same request twice. `cost` prices these recorded tokens,
and `export --format otlp|otlp-genai` turns each into a `chat {model}` span
with its token counts and `gen_ai.response.id`. The span's start is inferred
(`agent.strace.timing` `inferred`), as for
[imported transcripts](production.md#model-responses-imported-from-a-transcript).

Cache reads and writes stay separate. When `inputTokensIncludeCache` is
`true`, `inputTokens` already includes both. When it is `false`, add both.
If the flag is absent, agent-strace follows
[gh-aw v1.4.15](https://github.com/github/gh-aw/blob/v1.4.15/actions/setup/js/input_token_accounting.cjs).
Anthropic reports uncached input, so 3 input tokens, 25,589 cache reads and
689 cache writes give 26,281 input tokens in total. OpenAI, Azure OpenAI,
GitHub Copilot and requests without a provider already include reads. Other
providers follow the Anthropic rule.

A request that failed (HTTP status 400 or more) is kept with `status: failed`
and `http_status`. Without usage it gets no `chat` span. Usage records with
`purpose: subagent` but no `agentName` stay on the main stream; agent-strace
does not guess which subagent made them.

`session.result` is a snapshot, not a sum. The main agent's last result
supplies `status`, `num_turns`, `reported_cost_usd` (the engine's
`totalCostUsd`), `duration_ms` and `result_usage`; each result's errors are
kept in order, up to 20. These do not add to `cost`, which counts only the
per-request usage. A run with no request usage is priced from event sizes,
like any session without recorded usage.

### Times

An event's time is its ISO 8601 `timestamp` with a time zone, a numeric
timestamp in the unit
`session.collection` gives for its source, or `provenance.timestampMs`. An
event with none of these is stored at its source's latest earlier time (or the
file's, when the source has none yet) with `timing: inferred`, and the import
counts it. When nothing in the file has a time, events are stored at `0.0`
with `timing: untimed`. File order is kept, as the specification requires, so
an event recorded earlier than the one before it shows as a
`timestamp_regression` [evidence gap](evidence-health.md#observed-checks). The session's start
and end come from recorded times only.

### Subagents

`subagent.started` and `subagent.completed`/`subagent.failed` become
`subagent_start`/`subagent_stop` in the parent session. Events with an
`agentId` are marked as that subagent's sidechain (`is_sidechain`,
`agent_id`, `agent_type`), as the Claude Code import marks sidechains.
`tree` lists the subagents, and the exporters keep these fields in each span's
provenance.
`subagent.request` records are skipped: they repeat requests the firewall
already counts.

## Grades and run outcome

gh-aw's conclusion job runs its
[graders](https://github.github.com/gh-aw/specs/graders-specification/) on
the run and records the results in the file. The import keeps them and the
records that say how the run ended, all on `session_end`. Each comes only
from the source gh-aw writes it from. The same record type from anywhere
else, such as the agent's own event stream, is counted as
`<type> (unexpected source)` and not kept.

| Field | From | Holds |
|---|---|---|
| `graders` | `grader.result` from the `grader` component in the `conclusion` phase, joined with `grader.manifest` from the same source | One entry per grader ID, the latest result: `id`, `name`, `source`, `status` (`pass`, `fail`, `unavailable`, `error` or `observed`), `value`, `unit`, `passed`, `threshold`, `severity`, and a `message` and `error`, each redacted and then cut at 500 characters, `implementation` (`id`, `version`, and the first 16 hex digits of a custom grader's source digest as `digest_prefix`) and `evidence` (`mode`, `interpretation`, `sampleSize`), plus the manifest's `direction`, `threshold`, `min`, `max` and `enabled`. Up to 200; more are counted in `graders_omitted` |
| `grader_run` | `grader.result` `run` | `grader_count`, `passed`, `failed`, `errors` |
| `job_results` | `workflow.job_result` from the `workflow` component in the `conclusion` phase | Each job's `job`, `result` and `duration_ms`. Up to 50; more are counted in `job_results_omitted` |
| `threat_detection` | `detection.result` from the `detection` component and phase | `conclusion`, `job_result`, a categorical `reason` (an empty one is kept), and `prompt_injection`, `secret_leak`, `malicious_patch` |
| `runtime_outcome` | `firewall.agent_runtime_outcome` from AWF's protected `host-outcome.json` path only (T-UAS-094) | `outcome` (such as `exited`, `timed_out` or `cancelled`), `exit_code`, `agent_timeout_minutes` |
| `routing_verdict` | `routing.observation` from the collector in the `conclusion` phase | `outcome` (`success`, `failure` or `skip`) and, with `skip`, its `reason` when it is one of the specification's: `cancelled`, `infrastructure`, `rate_limited`, `pair_mismatch`, `unknown_evidence` |
| `safe_outputs` | `safe_output.execution` from the `safe_output` component, outside the agent phase | What the run applied: `type`, `status`, `staged`, `repository` (the record's `repo`), `number`, `error_code`, and an HTTPS `url` of printable ASCII up to 2,048 characters, without credentials, a query or a free-form fragment. Up to 50; more are counted in `safe_outputs_omitted` |

A `null` grader value stays `null`: the grader recorded no measurement, which
is not zero. A missing `routing_verdict` means no verdict, never a failure. A
safe output records what gh-aw's handler did at run time, not whether anyone
later kept it. The agent's own `safe_output.request` records are skipped.
These fields do not change `status`, `cost` or the review.

## What is dropped

Records with no stored form are counted in the import output and in
`session_end` `skipped_records`; no placeholder events are written. They
include `assistant.reasoning`, `engine.heartbeat`, `firewall.model_routing`,
`firewall.event`, `firewall.http_access`, `otel.span` (exporting them would
duplicate agent-strace's own spans), unsupported harness records, MCP
gateway, guardrail and inventory records, `safe_output.request`,
`session.result` from a subagent or another phase, and a `session.format`
record after the header. Lines that are not JSON objects are counted as
`(unreadable line)`.

Not supported: the compact profile (specification section 3.8), the context
research records (`context.*`, compaction and history retrieval), and
modelling MCP gateway or firewall payloads beyond their provenance.

## Export a session for gh-aw

`agent-strace export --format aw-session` writes a session as an
`aw_session.jsonl` file: file-format version 1, specification draft 2.21.0.
It works for a session from any capture path: hooks, plugins, the proxy or an
import. gh-aw's tools then read a session recorded on a laptop, outside
GitHub Actions. `gh aw graders run` computes gh-aw's deterministic graders on
it, one grader per run, with no network access:

```bash
agent-strace export <session-id> --format aw-session -o aw_session.jsonl
printf -- '---\non: workflow_dispatch\ngraders:\n  tool-result-coverage: {}\n---\n# Grade local sessions\n' > grade.md
for grader in tool-success-rate tool-failure-count loops execution-step-count execution-duration \
              tool-result-coverage context-growth working-set-rebuild-factor; do
  gh aw graders run grade.md "$grader" < aw_session.jsonl
done
```

`graders run` needs a workflow file whose frontmatter has `on:`. Its default
graders are enabled without listing them; list others under `graders:`, as
`tool-result-coverage` is here for gh-aw v1.4.8, which does not enable it by
default. It prints one JSON result per grader, with `status` `pass`, `fail`
or `unavailable`.

gh-aw v1.4.8 skips checkpoint verification. Versions v1.4.13 and v1.4.15
refuse files with invalid checkpoints.

For a session captured by hooks that see tool calls but not model requests,
export prints:

```
aw_session export written to aw_session.jsonl
  201 records and a session.checkpoint
  No model request recorded its token usage: gh-aw's step, duration and context graders will be unavailable
```

Without `--output` the file goes to stdout, so it can be piped:
`agent-strace export <session-id> --format aw-session | gh aw graders run grade.md loops`.
The summary goes to stderr. The file is written as bytes: the checkpoint
covers them exactly. In Windows PowerShell 5.1, a pipe or `>` re-encodes the
bytes and breaks the checkpoint, so use `-o` there.

### What is written

| agent-strace event | Unified record |
|---|---|
| `session_start` | `session.init`: `sessionId` (the agent's own session ID, when recorded), `sourceEngine` (the engine or the agent that captured it), `model`, `agentVersion` |
| `user_prompt` | `user.message` `content` |
| `assistant_response` | `assistant.message` `content` and `model`; also `usage.report` when it recorded token usage |
| `llm_response` with token usage | `usage.report` |
| `tool_call` | `tool.execution_start`: `toolCallId` (the `tool_use_id`, else the event ID), `toolName`, `input`, `command`, `mcpServerName` |
| `tool_result`, or an `error` that pairs with a call or names a tool | `tool.execution_complete` with its call's `toolCallId`, `output` (or the MCP proxy's `content_preview`), `durationMs`, `exitCode` and `status`. A recorded failure (an `error` event, `is_error: true` or `success: false`) is `success: false` with its text as `error`. Otherwise `success` is written only when the trace recorded `success: true` |
| other `error`, such as a failed model request | `session.error` `message` and `errorType` |
| `session_end` | `session.result`: `status`, `durationMs`, `numTurns`, and `totalCostUsd` only when the agent reported a cost |

The file starts with the `session.format` header and ends with a
`session.checkpoint` over the bytes before it. Each record is RFC 8785
canonical JSON on one line. Events from the local trace have `component: agent`,
the path `agent-strace/events.ndjson` and a dense `index` within each phase.
The default phase is `agent`. An event imported from a gh-aw file
keeps its phase, such as `detection`, which the graders leave out. A
subagent's events in the session carry its `agentId`; a subagent recorded as
its own session, as the OpenCode and Copilot hooks record them, is not
included.

Nothing is invented:

- A record has a `timestamp` only when the event recorded one. A time that
  an import inferred is not written.
- A model request's `usage.report` comes only from token counts the request
  recorded, never from the size estimates `cost` falls back to. A message
  recorded on several `assistant_response` events is one request; each
  `llm_response` is its own. A message ID the store redacted is not used to
  match requests or as `requestId`. `durationMs` is written only when the
  request's duration was recorded.
- When the whole input is known, `inputTokens` includes cache reads and
  writes and `inputTokensIncludeCache` is `true`. If an imported gh-aw
  request lacks a required cache count, export keeps the original input,
  any recorded flag and the available counters. It leaves out `totalTokens`.
  A recorded zero stays zero. A counter marked in `overflowedTokens` stays
  unknown. If every counter overflowed or a request returned no usage,
  the request stays in the file with an empty usage object so the graders
  can see the gap.

Re-export uses the original counters in `native_usage` when available, even
for older gh-aw imports. It leaves stored session totals and costs unchanged.

New gh-aw imports can also preserve two observations on `session_end` for
regrading. Neither adds tool calls or model requests to the trace.

- For up to 5,000 recognized main-agent event kinds, the import keeps the
  sequence of names. For example, it can keep the position of
  `assistant.reasoning` without its text. The export adds a `trajectory.ir`
  record when its events would otherwise give a different sequence. This
  includes an observed empty sequence. An existing IR must contain only
  densely indexed event kinds. Richer IR with references or objectives is
  omitted, so gh-aw may grade the exported events differently.
- The export keeps a supported main-agent `harness.retry` manifest and
  matching `harness.attempt` records under their own harness source. An
  absent, conflicting or partial history cannot establish zero retries.
  Detection retries are excluded. Free-form diagnostics are discarded.

These observations apply to the unchanged import. Editing, filtering or
combining traces can invalidate them. Older stores need a fresh import
of the original file in a separate store to recover them. The check for
edits does not authenticate the producer.

A record that RFC 8785 cannot represent, such as one holding an infinite
number or an integer too large for a JSON number, is left out and counted. A
time out of range, such as milliseconds stored as seconds, is not written.
Not exported: `file_read`, `file_write`, `decision`, `llm_request` and
subagent start and stop events, and the session's working directory.

The file holds the session's prompts, responses, tool inputs and outputs, as
`export --format json` does. Text was redacted for secrets when it was
captured, but local paths in tool inputs and outputs remain. `--anonymize`
is refused with `--format aw-session`: it anonymizes only `--format json`,
`ocsf` and `atif`.

### What gh-aw's graders return

The [gh-aw v1.4.15 graders](https://github.com/github/gh-aw/blob/v1.4.15/docs/src/content/docs/specs/graders-specification.md#default-tool-and-token-evidence)
use implementation version 3. Regrade both files with the same version
when comparing results. Some graders need data only a gh-aw run has, such
as the firewall's request records or declared objectives.

- Without recorded token usage, as with hooks that see tool calls but not
  model requests, `execution-step-count`, `execution-duration`,
  `working-set-rebuild-factor` and `context-growth` are `unavailable`. So is
  `execution-duration` when any request recorded no duration.
- `context-growth` and `working-set-rebuild-factor` use the whole input.
  Both return `unavailable` if a main-agent request lacks a required cache
  count, even when `cost` can price the known tokens.
- With no tool calls, `tool-success-rate` and `trajectory-efficiency` return
  `unavailable` in v1.4.15. Both returned `1` in v1.4.13.
  `tool-failure-count` and `loops` return zero in both versions.

On [Claude run 49714745813](https://github.com/github/gh-aw/actions/runs/49714745813),
the original and the re-export had the same 310,303 input tokens across 12
main-agent requests. The graders exclude two detection requests. With
v1.4.15, 68 of 70 graders matched in status and value. Fifteen numeric
results matched, including `event-entropy-rate`,
`lempel-ziv-trajectory-complexity`, `retry-duration-overhead` and
`repeated-failure-signature-count`. Another 53 were unavailable on both
files. The export omits protected firewall records, so
`token-accounting-coverage` and `network-denial-count` became unavailable.
