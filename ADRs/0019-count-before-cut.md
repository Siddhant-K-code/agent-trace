# ADR-0019: Count Test Results Before Cutting the Output

**Status:** Accepted
**Date:** 2027-01
**Deciders:** Siddhant Khare

## Context

`push --verification` sends a short label, such as "test passed", instead of
private text. It makes the label from the saved output.

The hook cuts a long output before saving it. It keeps the start and the end,
so the runner's last summary line usually survives. The missing middle can
still hide a second summary or a failure, so a long passing test reads
`unknown`.

Today:

```mermaid
flowchart LR
    A[Test runs] --> B[Hook cuts the output] --> C[Save] --> D[push makes the label] --> E[Pass reads unknown]
```

## Decision

When the hook cuts the output of a test, it first counts the results in the
whole output. It saves the counts next to the cut text, and `push` makes the
label from them. It does this even when the kept end shows the summary,
because only the hook can see that the middle holds nothing else.

```mermaid
flowchart LR
    A[Test runs] --> B[Hook counts the results] --> C[Hook cuts the output] --> D[Save both] --> E[push makes the label]
```

**Counts, not a verdict.** The rules that decide pass or fail are still
changing. A verdict saved by an older hook could not be read again by a newer
`push`. Counts can, and the rules stay in one place.

### What is saved

A cut `tool_result` gets one new field, beside `output_chars` and
`output_sha256`:

```json
"output_counts": {
  "found": 1,
  "summaries": [{"runner": "pytest", "counts": {"passed": 212, "skipped": 3}}]
}
```

| Key | Value |
|---|---|
| `found` | How many summaries the output has. `0` when there are none. For unittest, the `Ran N tests` line and its result line are one. For Jest and Vitest, each line is one |
| `summaries` | The first 8 of them, in order |
| `runner` | `unittest`, `pytest`, `jest` or `vitest` |
| `counts` | Whole numbers under the runner's own words, such as `error`, `xpassed`, `deselected` or `expected failures`. `{}` for pytest's `no tests ran` |
| `line` | Jest and Vitest only, which print several lines: `Test Suites`, `Test Files`, `Tests` or `Errors` |
| `result` | unittest only: `OK`, `FAILED` or `NO TESTS RAN` |
| `stopped_early` | `true` when pytest says the run was interrupted or crashed |
| `coverage_missed` | `true` when pytest, Jest or Vitest says a coverage limit was not met |
| `no_tests` | `true` when pytest is not installed (`No module named pytest`), or Jest or Vitest says `No tests found` or `No test files found` |
| `unparsed` | `true` for a line that looks like a summary but does not parse. It has no `counts` |

The last four are left out when they do not apply. A line looks like a summary
when it matches `runner_summary._RETRY_FOOTERS`, which also catches one that is
cut off. The runner prints a stop, a missed coverage limit or that it found no
tests on a line of its own, so that flag goes on every entry of that runner.
Plurals are stored as `runner_summary` reads them today, so pytest's `errors` is
`error`. `counts` also holds the totals needed to check that the numbers add up:
`ran` for unittest, `total` for Jest and Vitest, and both for Jest's
`1 of 2 total`.

`push` makes no label from the counts when a line of the test's own runner is
`unparsed`, when `found` is larger than the list, or when that runner has more
summaries than one run prints.

### What is counted

- **The text.** The output streams, joined as `output_text` joins them, not
  the JSON the hook stores. In that JSON every newline is escaped, so no
  summary line would match.
- **As the hook received it.** Nothing is counted when the agent says it cut the
  output itself, as `output_text` checks it: `truncated`, `output_truncated` or
  `content_omitted` is set, or a stream ends in `...` or `... (truncated)`. An
  agent that shortens the middle of a long output without such a mark can hide
  a summary. That is a known limit.
- **Before redaction.** Only numbers and fixed words are saved, so no secret
  can pass through. A result marked `redacted` can therefore get a label from
  its counts. Today one redacted value, such as a commit ID, makes it
  `unknown`. An output that is not cut gets no counts, so with a redacted value
  it still reads `unknown`. This ADR does not change that rule.
- **Only tests.** The command comes from `tool_input`, which Claude Code sends
  with the result. The hook sorts it with `is_shell_call`, `run_shape` and
  `segment_label`, as `code_state.before_check` and review do, so
  `timeout 600 pytest` and one `bash -c` script count. An agent that does not
  send the command gets no counts and reads `unknown`, as today.
- **All four formats, whatever the command.** `npm test` can run Jest, and a
  later `push` could then read it.
- **Not failed calls.** Since
  [#1072](https://github.com/Siddhant-K-code/agent-trace/pull/1072), a cut error
  reads `failed` when the tool reported the failure and the exit code belongs to
  the test. Any other cut error, such as one from `cd src && pytest`, stays
  `unknown` and has no counts to fall back on.
- **Not when the output reports a failure.** Some agents put the exit code inside
  the result object or on its last line, where the cut can drop it. The counts
  alone could then read as a pass. So the hook reads the whole output with
  `tool_result_status` first, and counts nothing when that finds a nonzero or a
  conflicting status.
- **Not with `hook --metadata-only`.** `push` cannot label those calls, because
  their command is not saved.

### How `push` uses the counts

`push` keeps its own rules for which calls get a label. It ignores counts on
any other call. Some agents send a nonzero exit code with a normal result, so
for a cut result:

| Exit code | Counts | Label | Source |
|---|---|---|---|
| Zero, or none that belongs to the test | Pass | `passed` | `runner_summary` |
| None that belongs to the test | Failure | `failed` | `runner_summary` |
| Zero | Failure | `unknown` | `conflict` |
| Not zero | Pass | `unknown` | `conflict` |
| Not zero | Failure | `failed` | `exit_code` |
| Any | No tests ran, `no_tests`, `stopped_early` or `coverage_missed`, with no failure counted | As without counts | As without counts |

The exit code is the one the event still has after the cut. A zero that the cut
drops counts as none. The hook saves no counts when the output holds a nonzero
code, so the two "Not zero" rows apply only when the code is outside the output,
such as Amp's `exit_code` field.

### Cost

The hook runs on every tool call, so it counts only after a cut. It first looks
for a `command` or `cmd` in `tool_input`, so a cut `Read` or `Grep` loads
nothing. Only then does it load `session_paths`, `validation_commands`,
`masked_exit`, `session_outcome` and `runner_summary`, and the small modules
they import. It never loads `code_state` or `verification`.

| Tool call | Extra time |
|---|---|
| Output not cut | none |
| Output cut, no command, such as `Read` | none |
| Output cut, a command that is not a test | about 6.5 ms |
| Output cut, a test with 20 KB of output | about 7 ms |
| Output cut, a test with 1 MB of output | about 25 ms |

Most of the 6.5 ms is loading those modules. These are medians of 40 runs of the
step 1 code, each in a new process, with Python 3.14 on one Apple M5 laptop.

## Alternatives considered

- **Save the label itself.** Simpler, but it freezes the rules of the hook
  version that wrote it.
- **Keep more output.** A project can do this today with
  `capture.tool_output_chars`, up to 100000. It applies to every tool, so much
  more private text sits on the laptop, and a longer output is still cut.

## Consequences

- A long passing test can read `passed`, in `push --verification` and in
  `push --evidence-only` reports.
- This covers unittest, pytest, Jest and Vitest when the command names them,
  also behind a wrapper or in one `bash -c` script. Everything else stays
  `unknown` when a pass is cut: `go test`, `cargo test`, Mocha, RSpec, Deno,
  Bun, `npm test`, `pnpm test`, `yarn test`, and linters and type checkers such
  as `ruff` and `tsc`.
- The seven keys of `data.verification` do not change. The
  [collector contract](../docs/collector-contract.md#optional-verification-evidence)
  does. A failure from `exit_code` can have a `truncated` reply (#1072), and so
  can a pass or a failure from `runner_summary` (this ADR). A pass from
  `exit_code` still needs a `recorded` one.
  `tests/fixtures/verification.ndjson` gets a cut pass.
- The metadata tier drops `output_counts`, as it drops `verification`.
  Otherwise it would send the key with its values omitted.
- `validate` and collectors need no change for the new field. Both accept
  fields they do not know.
- `docs/commands.md` describes the field next to `output_chars`.
- A cut pass recorded before this change still reads `unknown`. So does one
  from an import, such as Claude Code's JSONL files, because the import cuts
  the output itself.

## Not in this ADR

- **Labels in automatic uploads.** An opt-in follow-up once this lands.
- **Replacing tool and field names.** A collector is the team's own server.
  `export --anonymize` covers sharing outside the team.
- **Labels for other actions.** An edit to a test looks the same as an edit to
  the code in an upload. `edited_code` and `edited_test` could tell them apart,
  and need their own issue first. Labels for deletes and force pushes wait for
  [#822](https://github.com/Siddhant-K-code/agent-trace/issues/822) and
  [#841](https://github.com/Siddhant-K-code/agent-trace/issues/841).
