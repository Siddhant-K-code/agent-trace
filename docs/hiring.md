# Assignment submissions and review

Assignment mode creates a deliberately minimized process-telemetry bundle for
human review. It is not a hiring decision, a correctness test, or a measure of
candidate or task quality.

## Create a submission

```bash
agent-strace share --assignment SESSION_ID --output submission.zip
```

When `SESSION_ID` is omitted, the latest session is used. Without `--output`,
the file is `assignment-submission.zip`. The output must end in lowercase
`.zip`. It is written atomically with owner-only permissions. `--assignment`
cannot be combined with `--stdout`, `--open`, `--postmortem`, `--dry-run` or
`--include-content`. To try the whole flow on a synthetic session, see the
[assignment example](https://github.com/Siddhant-K-code/agent-trace/blob/main/examples/hiring/README.md).
Do not use ordinary `agent-strace share` for this workflow: ordinary replay
HTML can contain prompts, results, commands, and paths.

Bundle schema v1 has exactly these members:

| Member | Contents |
|---|---|
| `manifest.json` | Version, privacy/limitations, summary, and SHA-256 consistency digests |
| `trace.ndjson` | Allowlisted events with relative time and anonymous references |
| `replay.html` | Offline viewer regenerated only from the sanitized trace and aggregates |
| `stats.json` | Process status, duration, counts, and documented metric semantics |
| `cost.json` | Aggregate token estimate and frozen offline pricing profile |
| `lint.json` | Frozen deterministic signals over minimized telemetry |

The bundle omits raw identity, prompts, results, commands, paths, file contents,
environment data, URLs, and custom model identifiers. Event, tool, resource,
and model references are first-use aliases such as `Tool-001`. Timestamps are
relative to the earliest recorded event. `completed` means only that a
successful process termination was recorded; it does not establish that the
assignment was completed or correct.

The manifest hashes provide internal consistency, not a signature, provenance,
or issuer authenticity. Cost is an offline estimate: assignment v1 serializes
selected input/output event payloads canonically, estimates one token per four
characters (minimum one per input/output event), and applies the named frozen
pricing profile. It is not a tokenizer result or provider bill.

## Treat submissions as hostile

Do not extract a received ZIP or open its HTML first. Validate and score it:

```bash
agent-strace score submission.zip --rubric examples/hiring/rubric.yaml
agent-strace score submissions/ --rubric examples/hiring/rubric.yaml --compare
```

The scorer reads members in memory without extraction and rejects noncanonical
members, paths, metadata, compression streams, sizes, duplicate keys, digest
mismatches, derived-report changes, and regenerated-viewer differences.
Comparison reads only direct lowercase `.zip` children and reports anonymous
`Submission-NNN` references rather than source filenames.

A score of any value exits 0. An invalid bundle or rubric, or two identical
bundles in `--compare`, prints `Error:` and exits 1. The example rubric below
gives the example submission 100.00/100, with this table (trimmed):

```text
Criterion                    Scorer                       Evidence   Weight     Result
--------------------------------------------------------------------------------------
task-completed               session_status              completed     3.00        MET
cost-efficiency              cost_usd                      2.7e-05     2.00        MET
no-tool-loops                lint_violations                     0     2.00        MET
```

## Rubric format

Rubrics use a deliberately small YAML subset parsed with the standard library.
Keys, indentation, scalar types, duplicates, Unicode controls, and bounds are
strictly checked. Lines may end with LF or CRLF; a lone carriage return is
rejected, and so are tabs and inline comments (use a full comment line). Weights must be positive whole numbers. Every criterion is
binary: it receives its full weight when met and zero otherwise. The displayed
percentage is `100 × awarded weight / total weight`; comparison ranking uses
the exact fraction, then the bundle digest for stable ordering. Displayed
percentages use decimal half-up rounding to two places; ranking never uses the
rounded display value. Equal exact fractions share a rank.

```yaml
task: "Implement rate limiting middleware"
max_cost_usd: 0.50
max_duration_minutes: 30
criteria:
  - name: task-completed
    scorer: session_status
    expected: completed
    weight: 3
  - name: cost-efficiency
    scorer: cost_usd
    threshold: 0.50
    fail_on: above
    weight: 2
  - name: no-tool-loops
    scorer: lint_violations
    rule: tool-loop
    threshold: 0
    weight: 2
```

`max_cost_usd` and `max_duration_minutes` are report context only; criteria must
declare thresholds explicitly. `session_status` requires `expected`, and its
`fail_on` can only be `not_equal`, the default. Numeric scorers require `threshold` and default to
`fail_on: above`; `below` reverses the boundary. Boundaries are inclusive: an
`above` criterion is met at or below the threshold, and a `below` criterion is
met at or above it.

| Scorer | Evidence | Extra fields |
|---|---|---|
| `session_status` | Recorded `completed`, `timeout`, `terminated`, or `not_recorded` | `expected` |
| `cost_usd` | Frozen-profile offline estimate | `threshold`, optional `fail_on` |
| `duration_seconds` | Span between earliest and latest validated events | `threshold`, optional `fail_on` |
| `error_count` | Explicit error-event count | `threshold`, optional `fail_on` |
| `tool_call_count` | Recorded tool-call count | `threshold`, optional `fail_on` |
| `redundant_read_ratio` | Repeated anonymous reads after the first / all reads | `threshold`, optional `fail_on` |
| `lint_violations` | All available findings or one `rule` | `threshold`, optional `fail_on`, optional `rule` |

Assignment-v1 rule scoring supports `tool-loop`, `reasoning-spiral`,
`context-saturation`, `redundant-read`, `error-retry-loop`, and `no-output`.
`budget-proximity` and `post-compaction-regression` are unavailable because
their required raw context is intentionally omitted; absence is not evidence
that no such behavior occurred, and rubrics naming them are rejected.

## Responsible interpretation

Review the declared arithmetic and its evidence alongside an independent review
of the actual work product. Do not infer identity, protected attributes, skill,
intent, task correctness, or outcome quality from anonymous process telemetry.
Establish a documented human-review process and apply it consistently. JSON
output is versioned for audit-friendly downstream handling, but it should not
be wired directly to an automated employment decision.
