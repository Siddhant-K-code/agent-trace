# Cognitive debt review coverage

`agent-strace cognitive-debt` reports how much observed agent-written code has review evidence. It is a workflow and repository metric. It does not measure code quality, claim that agent use caused an outcome, or rank individuals.

## Local generation

Generate both the versioned report and a Shields-compatible static badge:

```bash
mkdir -p artifacts
agent-strace cognitive-debt \
  --since 30d \
  --by repository \
  --format json \
  --output artifacts/cognitive-debt.json
agent-strace cognitive-debt \
  --since 30d \
  --by repository \
  --format badge \
  --output artifacts/cognitive-debt-badge.json
```

Both files are complete static JSON. CI can upload them without an AgentTrace service.

## Status and coverage

The report keeps reviewed, unreviewed, and unknown lines separate. Unknown authorship or review state never becomes zero debt.

| Status | Meaning |
|---|---|
| `clean` | All observed agent-written lines have review evidence |
| `partial` | Review is known and some lines lack review evidence, within the configured threshold |
| `above_threshold` | Review is known and the unreviewed ratio is above `--threshold` |
| `unknown` | No agent-written lines were observed, or authorship or review state is incomplete |

The JSON report has `schema_version: 1`. Its root `coverage` object includes:

- `agent_written_lines`
- `reviewed_lines` and `reviewed_percent`
- `unreviewed_lines` and `unreviewed_percent`
- `unknown_review_lines` and `unknown_review_percent`
- `unknown_authorship_lines`
- `authorship_state` and `review_state`
- `unreviewed_ratio`, which is `null` when review state is unknown

`workflows` contains per-session detail. `groups` contains repository or branch aggregates. Neither contains author rankings. The `interpretation` object records that this is review coverage, not code quality or causal evidence.

## File paths

Each entry in `workflows[].files` and the legacy `sessions[].files` has two path fields:

| Field | Value |
|---|---|
| `path` | The path as the trace recorded it, often an absolute path on the recording machine |
| `relative_path` | `path` relative to the session's recorded `working_dir`, with `/` separators, or `null` when the session recorded no absolute `working_dir` or the file is not below it |

`relative_path` is computed from the recorded text alone. Symlinks and the current directory are not resolved, so a path written through a symlinked name of the working directory is not below it. A relative `path` is read as relative to `working_dir`. A local `file://` URI is decoded first.

The text report prints `relative_path` when it is set and `path` otherwise, so a report pasted into a pull request names `src/app.py` instead of the recording machine's directory layout.

[Agent-written lines](cognitive-debt-review-coverage.md#agent-written-lines) lists the write tools and argument shapes counted for each agent. [Review evidence](cognitive-debt-review-coverage.md#review-evidence) lists every review signal and its weight. Commits, merged pull requests, co-author trailers and words in commit messages are not review evidence.

`--commits RANGE` and `--agent-trace-records FILE` also count agent lines from [git-ai notes and Agent Trace records](git-ai-and-agent-trace.md#cognitive-debt). The JSON report then has a top-level `external_attribution` list, and each workflow and session has a `source`.

Malformed trace data, malformed write-tool arguments, malformed local review records, and malformed GitHub review responses fail closed. The command writes no report or badge when input validation fails.

## Shields badge

The badge output follows the Shields endpoint schema:

```json
{
  "schemaVersion": 1,
  "label": "cognitive debt",
  "message": "60% reviewed, 40% unreviewed",
  "color": "yellow"
}
```

Commit or publish `cognitive-debt-badge.json`, then point Shields at its raw URL:

```text
https://img.shields.io/endpoint?url=URL_ENCODED_RAW_JSON_URL
```

Use the versioned report for automation. Use the badge only for presentation.

## PR check

The GitHub Action can add the cognitive debt result for the linked review
session to the [reviewability check](review.md#cognitive-debt). Set the
`cognitive-debt` input to `auto` (the default), `false`, `report`, or `check`.
`auto` is `false` on `pull_request` and `pull_request_target` events and
`report` otherwise: cognitive debt reads GitHub reviews of merged pull requests
only, so before merge it cannot see the review. Run it on the default branch
after merge or on a schedule. The check reads `schema_version` and `status`.
`unknown` is unavailable and never a pass.

## CI and release assets

A release job can generate immutable evidence and upload both files:

```bash
mkdir -p artifacts
agent-strace cognitive-debt \
  --since 30d \
  --by repository \
  --format json \
  --output artifacts/cognitive-debt.json
agent-strace cognitive-debt \
  --since 30d \
  --by repository \
  --format badge \
  --output artifacts/cognitive-debt-badge.json
gh release upload "$GITHUB_REF_NAME" \
  artifacts/cognitive-debt.json \
  artifacts/cognitive-debt-badge.json \
  --clobber
```

For an always-current badge, publish the badge JSON to a stable branch path. For release evidence, keep both JSON files as release assets. A later PR Evidence Check can read `artifacts/cognitive-debt.json`, require `schema_version == 1`, and treat `status == "unknown"` as unavailable evidence rather than a passing result.

A CI job runs in a different directory from the one the session recorded. The command then reads the current checkout's git history when its remote names the session's repository and the session started at the repository root; see [Reading a trace from another checkout](cognitive-debt-review-coverage.md#reading-a-trace-from-another-checkout). Check out with `fetch-depth: 0` so the branch history is available.
