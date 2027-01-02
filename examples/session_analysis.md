# Session analysis: explain, cost, and import

Three commands for understanding what an agent session did and what it cost.

## `agent-strace explain`

Groups the raw event stream into human-readable phases, detects retries, and
reports wasted time. Useful after any session, live-captured or imported.

```bash
agent-strace explain           # latest session
agent-strace explain abc123    # by session ID or prefix
```

### How phases work

The event stream is split at each `USER_PROMPT` boundary. Each phase is named
by the first 50 characters of its prompt. Events before the first prompt form
phase 1, named by its most common tool or `Phase 1`. Each phase is annotated
with:

- Files read and written (from `Read`, `Write`, `Edit` tool calls)
- Bash commands run
- Retry count (same command appearing more than once in the phase)
- Failed flag (any `ERROR` event in the phase)

### Example output

For a synthetic session with three prompts:

```
Session: abc1230000000000 (4m 12s, 20 events)

Phase 1: Phase 1 (0:00–0:00, 1 events)

Phase 2: set up the project (0:01–0:04, 7 events)
  Read: AGENTS.md, pyproject.toml, src/auth.py

Phase 3: run tests — FAILED (0:05–1:15, 8 events)
  Ran: python -m pytest
  Ran: python -m pytest  ← retry
  Ran: pip install pytest  ← retry

Phase 4: try uv (1:20–4:12, 4 events)
  Ran: uv run pytest

Files touched: 3 read, 0 written
Retries: 1 (wasted 1m 10s, 28% of session)
```

### What counts as a retry

Only exact duplicate Bash commands within the same phase are counted. Semantically
similar commands (`pytest` vs `python -m pytest`) are not detected as retries,
which avoids false positives. Repeated file reads are not counted as retries.
In a failed phase, the last command is also marked `← retry`, but it is not
counted.

---

## `agent-strace cost`

Estimates token usage and dollar cost per phase. Flags wasted spend on failed phases.

```bash
agent-strace cost                          # latest session, sonnet pricing
agent-strace cost abc123                   # specific session
agent-strace cost abc123 --model opus      # different model pricing
agent-strace cost abc123 --model haiku
agent-strace cost abc123 --input-price 3.0 --output-price 15.0  # custom pricing
```

### Supported models

| Flag | Input (per 1M tokens) | Output (per 1M tokens) |
|---|---|---|
| `sonnet` (default) | $3.00 | $15.00 |
| `opus` | $15.00 | $75.00 |
| `haiku` | $0.25 | $1.25 |
| `gpt4` | $30.00 | $60.00 |
| `gpt4o` | $5.00 | $15.00 |

Use `--input-price` and `--output-price` to override with any custom pricing.

### Example output

For the same session:

```
Session: abc1230000000000 — Estimated cost: $0.0091
Model: sonnet  |  130 input tokens, 583 output tokens

  Phase 1: Phase 1                                   $0.0000  (0%)  0in 0out
  Phase 2: set up the project                        $0.0050  (55%)  55in 324out
  Phase 3: run tests                                 $0.0039  (43%)  54in 249out  ← wasted
  Phase 4: try uv                                    $0.0002  (2%)  21in 10out

Wasted on failed phases: $0.0039 (43%)
```

### Accuracy

Most sessions recorded by hooks carry no token usage, so `cost` estimates
tokens from event size, about 4 characters per token. It is useful for
identifying expensive phases and wasted spend, not for billing reconciliation.
A Codex or OpenCode session, and a Claude Code session read by `import`,
record each response's usage, and `cost` prices those counts instead. See
[`cost`](https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/commands.md#cost).

---

## `agent-strace import`

Import an existing Claude Code session without re-running it. Claude Code stores
session logs in `~/.claude/projects/` as JSONL files.

### Discover available sessions

```bash
agent-strace import --discover
```

It lists the Claude Code sessions it finds, with the path of each log, and
GitHub Copilot and Codex sessions too:

```
Found 1 Claude Code sessions:

  a1b2c3d4e5f6       1 KB  /home/me/.claude/projects/-home-me-shop/a1b2c3d4e5f6-0000-4000-8000-000000000001.jsonl

Import with: agent-strace import <path-to-session.jsonl>
```

### Import a session

```bash
agent-strace import ~/.claude/projects/-home-me-shop/a1b2c3d4e5f6-0000-4000-8000-000000000001.jsonl
```

It prints, on stderr:

```
Imported session a1b2c3d4e5f6-0000-4000-8000-000000000001
  1 tool calls, 2 LLM requests, 12940 tokens
  7 events
  Replay with: agent-strace replay a1b2c3d4e5f6-0000-4000-8000-000000000001
```

### Use the imported session

Once imported, the session works like any live-captured session:

```bash
agent-strace replay a1b2c3d4e5f6
agent-strace explain a1b2c3d4e5f6
agent-strace cost a1b2c3d4e5f6
agent-strace stats a1b2c3d4e5f6
agent-strace export a1b2c3d4e5f6 --format json
agent-strace export a1b2c3d4e5f6 --format otlp --endpoint http://localhost:4318
```

### What gets imported

| Claude Code data | agent-strace event |
|---|---|
| User message text | `user_prompt` |
| Assistant text response | `assistant_response` |
| `tool_use` content block | `tool_call` |
| `tool_result` content block | `tool_result` |
| `toolUseResult` field | `tool_result` (if no content-block result) |
| `turn_duration` system entry | contributes to session duration |
| Token usage (`input_tokens`, `output_tokens`, cache) | `SessionMeta.total_tokens` |
| `isSidechain`, `subagent_type`, `caller.type` | tagged on `tool_call` data |
| `queue-operation` entries | skipped |

---

## Combining the three commands

A typical post-session workflow:

```bash
# 1. Import if you didn't have hooks set up
agent-strace import --discover
agent-strace import ~/.claude/projects/.../session.jsonl

# 2. Get the high-level picture
agent-strace explain

# 3. Find out what it cost and where
agent-strace cost

# 4. Drill into the raw events for a specific phase
agent-strace replay --filter tool_call,error

# 5. Export to your observability platform
agent-strace export <session-id> --format otlp --endpoint http://localhost:4318
```
