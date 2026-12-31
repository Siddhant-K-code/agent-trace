# ADR-0019: Count Test Results Before Cutting the Output

**Status:** Proposed (RFC, comments welcome)
**Date:** 2026-12
**Deciders:** Siddhant Khare

## Context

`push --verification` sends a short label, such as "test passed", instead of
private text. It makes the label from the saved output.

The hook cuts a long output before saving it. It keeps the start and the end,
so the runner's last summary line usually survives. The missing middle can
still hide that no test ran, so a long passing test reads `unknown`.

Today:

```mermaid
flowchart LR
    A[Test runs] --> B[Hook cuts the output] --> C[Save] --> D[push makes the label] --> E[Pass reads unknown]
```

## Proposed decision

When the hook cuts the output of a check, it first counts the test results in
the whole output. It saves the counts next to the cut text, and `push` makes
the label from them.

```mermaid
flowchart LR
    A[Test runs] --> B[Hook counts the results] --> C[Hook cuts the output] --> D[Save both] --> E[push makes the label]
```

The event gets one new field, with one entry per runner summary found:

```json
"runner_summaries": [{"passed": 212, "failed": 0, "skipped": 3}]
```

An entry also says when the run was stopped early or missed a coverage limit,
because the runner can still print a passing summary then.

**Counts, not a verdict.** The rules that decide pass or fail are still
changing. A verdict saved by an older hook could not be read again by a newer
`push`. Counts can, and the rules stay in one place.

**Only when needed.** The hook runs on every tool call, so it counts only when
the output is cut and the call is a check. First measurements on one laptop:

| Tool call | Extra time |
|---|---|
| Output not cut | none |
| Output cut, not a check | about 10 ms |
| Output cut, a test with 1 MB of output | about 30 ms |

## Alternatives

- **Save the label itself.** Simpler, but it freezes the rules of the hook
  version that wrote it.
- **Keep more output.** Longer output would still be cut, and more private text
  would sit on the laptop.

## Consequences

- A long passing test can read `passed`.
- Only numbers and fixed words are added, never text from the output.
- Uploads keep the same seven keys. The
  [collector contract](../docs/collector-contract.md#optional-verification-evidence)
  must allow a pass with a `truncated` reply.
- Recordings made before this change still read `unknown`.
- Runners without one summary line for the whole run, such as `go test`, are
  not covered.

## Not in this ADR

- **Labels in automatic uploads.** An opt-in follow-up once this lands.
- **Replacing tool and field names.** A collector is the team's own server.
  `export --anonymize` covers sharing outside the team.
- **Labels for other actions.** Only tests and checks get a label today. In 259
  public Claude Code sessions, that was 363 of 10,399 actions. An upload shows
  the rest as a tool name and `[OMITTED]`, so an edit to a test looks the same
  as an edit to the code. A short fixed list of words could tell them apart
  without sending any text:

| What the agent did | Sent today | With a label |
|---|---|---|
| Edited `refund.py` | `Edit`, `[OMITTED]` | `edited_code` |
| Edited `test_refund.py` | `Edit`, `[OMITTED]` | `edited_test` |
| Deleted a folder | `Bash`, `[OMITTED]` | `deleted_files` |
| Ran `git push --force` | `Bash`, `[OMITTED]` | `force_pushed` |

A team can already name risky commands in `.agent-scope.json`. Sending labels
for them needs its own issue first, to agree on the words.
