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
  --output artifacts/cognitive-debt.json \
  --badge-output artifacts/cognitive-debt-badge.json
```

One run writes both, so they describe the same report. Both files are complete static JSON. CI can upload them without an agent-trace service.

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

## Outcomes after merge

Review coverage says who looked at a change before it merged. With
`--outcome-days 14`, the `outcomes` section says what happened to the lines
in the 14 days afterwards, for each captured session in the window and in
total:

```
After merge (first 14 days on the default branch):
  Sessions: 1 reverted, 1 fixed, 0 rewritten, 1 untouched of 3 judged
  Not judged: 1 too recent, 1 not merged
  Lines: 7 of 15 merged lines rewritten (47%), 2 of them by a fix
  8f2c1d0a94be: reverted, 5 of 5 lines rewritten, 3d after merge by 3b1f0c9d2e44 (#12)
  51e07c3b6a2d: fixed, 2 of 5 lines rewritten, 1d after merge by a94d7e1f0b35 (#9)
```

| `outcome` | Meaning |
|---|---|
| `reverted` | A later commit says it reverts the session's commit or pull request, and changes one of its files: `This reverts commit SHA`, GitHub's `revert-NUMBER-` branch, `Revert "Title (#NUMBER)"`, `Reverts #NUMBER`, or GitLab's `This reverts merge request`. It counts whenever it came, also after `--outcome-days`. |
| `fixed` | Within the days, a commit changed lines the session wrote, and its subject or pull request title has fix wording (`fix`, `bugfix`, `hotfix`, `bug` or `regression`, but not a bug report or a regression test), or it names the original pull request |
| `rewritten` | Within the days, a commit changed lines the session wrote, without either |
| `untouched` | The days have passed and every line is still as written |
| `too_recent` | The days since the session's last merge have not passed. Not judged, whatever happened so far |
| `not_merged` | No commit on the default branch adds the lines |
| `unknown` | Git history could not be read or has no default branch, a shallow clone may lack the commit that merged the lines, or no recorded write holds the text of a file in the repository |

The first that fits is the session's outcome. The section is off by default,
because it reads the branch's history commit by commit, and `outcomes` is then
`null` in the JSON. `--outcome-days N` turns it on and sets the days. The section never changes `status`, the badge, or a
check that reads the report.

The JSON has `outcomes.days`, `outcomes.totals` and one entry per session in
`outcomes.sessions`:

| Field | Value |
|---|---|
| `session_id`, `outcome`, `reason`, `branch` | `reason` is set for `not_merged` and `unknown` |
| `merged_lines` | The session's lines that commits on the branch added |
| `rewritten_lines`, `rewritten_percent` | The lines that anyone but the session changed within the days, by a fix or not |
| `fixed_lines` | The part of `rewritten_lines` that a fix changed |
| `untouched_lines` | The other merged lines |
| `merges` | The commits that added the lines, with `pull_request`, `merged_at`, `lines` and `link`: `run` when three of the lines or more are in a row, `half` when they are only half of what the session wrote |
| `changes` | The commits that changed them: `kind`, `commit`, `pull_request`, `changed_commit`, `days_after_merge`, `lines` and `by_session`: `true` for lines the session changed itself, when the commit puts in what the session wrote there, or nothing. Those are not in the counts above |

`totals.sessions` counts every outcome. The line counts in `totals` are of the
judged sessions only: `reverted`, `fixed`, `rewritten` and `untouched`.

The result can label an [AutoFA export](commands.md#export) with what happened.
Here a session that fixed its own merged lines fails too:

```bash
agent-strace cognitive-debt --outcome-days 14 --format json --output debt.json
jq -r '.outcomes.sessions[]
  | (if .outcome == "untouched" and any(.changes[]; .by_session and .kind == "fixed")
     then "fixed" else .outcome end) as $outcome
  | {reverted: "fail", fixed: "fail", untouched: "pass"}[$outcome] as $label
  | select($label) | "\(.session_id) \($label)"' debt.json |
while read -r session label; do
  agent-strace export "$session" --format autofa --label "$label" >> rollouts.jsonl
done
```

### How lines are followed

- The branch is the one `origin` names as its default, else `main` or
  `master`. Without any of these the outcome is `unknown`. The local branch is
  read when it has everything `origin`'s has, so fetch first.
- One step is one commit on that branch: a squash, a direct commit, or a
  merge with everything it brings. For a merge, the subjects of the commits in
  it that changed the file are read too. In a merge that `git pull` made, the
  shared branch is followed, not the local commits.
- The subject that git or a forge writes for a merge names the branch, so it
  is not fix wording: `Merge pull request #13 from acme/fix-typo`,
  `Merge branch 'fix-typo'`, or Bitbucket Cloud's `Merged in fix-typo (pull
  request #13)`, which a squash there gets too. The first line below it, where
  the forge puts the pull request title, is read instead. For Gitea and
  Forgejo, the title in `Merge pull request 'TITLE' (#13) from BRANCH into main`
  is read, without the branch. A subject a person wrote, such as `Merge fix for
  the zero case`, is read as it is.
- What happens inside a pull request is before the merge and does not count.
  A rebase merge puts each commit on the branch, and only `--github-token`
  shows that they are one pull request.
- Lines are matched by text, so squash and rebase merges work. A commit holds
  a session's work when it adds at least half of the lines the session had
  written to that file and that were not in it yet, or three of them in a row.
  Lines without a word, such as a lone brace, do not link a commit. Lines that
  were written before such a commit but are not in it are only looked for again
  in the commits of the next minute, since a rebase merge can hold them.
- Renamed files are followed. A change of spaces only leaves a line as
  written. A line moved to another place is rewritten.
- A line that two sessions wrote belongs to the first. A line the session
  itself took out again in a later commit is not counted, but the commit is
  listed in `changes` with `by_session`.
- With `--github-token`, the title and description of the pull requests that
  added or changed the lines are read, one request each.

### Outcome limits

- An outcome is an association, not a cause: a fix can touch a correct line,
  and `untouched` does not mean correct.
- Not followed: lines written by a shell command or a formatter, redacted
  lines, sessions recorded without file content, and lines from git-ai notes
  or Agent Trace records.
- `merged_lines` can be lower than `agent_written_lines`, which counts every
  write.
- A later commit with the same text links a session that never merged, for
  example three equal imports, or one line of a small session. A `link` of
  `half` is the weaker sign.
- A fix in another file or that only adds lines is not found.
- A write of a whole file counts every line that is new on the branch, also
  the ones from an unmerged branch the session started from.
- Work in a linked worktree inside the repository is found while git still
  lists the worktree. After its removal such a session reads `not_merged`.
- In a shallow clone, commits before the cut are missing. A session that wrote
  before the cut and has no merge after it reads `unknown`. `actions/checkout`
  is shallow unless `fetch-depth: 0` is set.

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
`auto` is `false` on `pull_request`, `pull_request_target` and `merge_group`
events and `report` otherwise: cognitive debt reads GitHub reviews of merged pull requests
only, so before merge it cannot see the review. Run it on the default branch
after merge, or use the [team view](#team-view-in-ci) on a schedule. The check
reads `schema_version` and `status`. `unknown` is unavailable and never a pass.

## Team view in CI

The PR check grades one session before merge, when its review cannot be seen
yet. The team view is the report after merge: how much agent-written code
reached a branch without review over a window, grouped by repository. Set the
Action's `cognitive-debt-team` input to `true` in a workflow that runs on
`schedule` or `workflow_dispatch`:

```yaml
permissions:
  contents: read
  pull-requests: read

on:
  schedule:
    - cron: "0 6 * * 1"
  workflow_dispatch:

jobs:
  cognitive-debt:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: Siddhant-K-code/agent-trace@v0.164.0
        with:
          cognitive-debt-team: "true"
          cognitive-debt-window: "30d"
```

[examples/ci/cognitive-debt-weekly.yml](https://github.com/Siddhant-K-code/agent-trace/blob/main/examples/ci/cognitive-debt-weekly.yml)
is the full workflow. Team mode runs instead of the eval, the review and the
PR comment.

### What it reads in CI

A runner has none of the sessions recorded on developer machines. Team mode
reads what the repository carries for the commits on the checked-out branch in
the window:

| Source | How it is read |
|---|---|
| Entire checkpoints | The checkpoints that `Entire-Checkpoint` trailers in those commits name are fetched from `origin` (their `refs/entire/checkpoints/` refs, or the `entire/checkpoints/v1` branch) and imported into `trace-dir` with `agent-strace import --entire --commits RANGE`. Each becomes a session, with its branch, so the reviews of its merged pull request are read. A checkpoint that cannot be read or imported is skipped, the log names it, and the rest are still counted. |
| git-ai notes | `refs/notes/ai` is fetched from `origin` and read with `--commits RANGE`. See [git-ai notes](git-ai-and-agent-trace.md#cognitive-debt). |
| Agent Trace records | The `review-agent-trace-records` file, when set, read with `--agent-trace-records`. |
| Sessions in `trace-dir` | Any sessions already there, for example restored from an artifact. |

Review notes (`refs/notes/agent-strace`) hold review findings, not file writes,
so they are not a source. `review-fetch-agent-refs: "false"` skips both fetches;
the step then reads only what the checkout already has.

### Window, range and permissions

`cognitive-debt-window` (default `30d`) is passed as `--since`: a duration
such as `30d` or `12h`, or an ISO date before now. Any other value fails the
step before anything is fetched. The range is `BASE..HEAD`, where `BASE` is the
newest first-parent commit made before the window starts, so commits merged in
the window count. The range needs the full history: a shallow clone fails the
step and asks for `fetch-depth: 0`.

The job needs `contents: read` and `pull-requests: read`. `github-token`, the
workflow token by default, reads the reviews of merged pull requests. The
step passes it to `cognitive-debt` in `AGENT_STRACE_GITHUB_TOKEN`, not on the
command line. Without a token those reviews are not read, and only local
review evidence counts. One `cognitive-debt` run writes the text, JSON and
badge reports, and asks GitHub for each pull request once. When a GitHub
request fails, for example on a rate limit, the files that needed it count no
GitHub review and the log has one warning with the number of failed requests.

### Results

| Result | Contents |
|---|---|
| Job summary | The text report under "Cognitive debt: team view", with the window and the number of commits |
| `cognitive-debt-json-path` | `cognitive-debt-team.json`, the schema v1 report grouped by repository |
| `cognitive-debt-badge-path` | `cognitive-debt-team-badge.json`, the [Shields endpoint](#shields-badge) JSON |
| `cognitive-debt-status` | The report's `status` |
| `agent-trace-cognitive-debt-team` artifact | Both JSON files |

Team mode reports. Debt never fails the job; a bad input, a shallow clone, or
a report that was not written does. On `pull_request`, `pull_request_target`
and `merge_group` it warns that it cannot see the open pull request's review,
and still runs.

### Limits

- Work never pushed as an Entire checkpoint, a git-ai note, or an Agent Trace
  record is not counted. Sessions that stay on developer machines are
  invisible to CI.
- A session counts when it started in the window, so a session that started
  before the window is left out even when its commit is in the window.
- git-ai note and Agent Trace record lines are matched to merged pull requests
  by the checked-out branch, not the branch that wrote them, so on the default
  branch their GitHub reviews are not found. `Reviewed-by:` trailers still
  count.
- A window with more than 500 commits on the branch adds a notice: Entire
  checkpoints are not imported, and git-ai notes are read from 500 commits
  only. Shorten the window.

## CI and release assets

A release job can generate immutable evidence and upload both files:

```bash
mkdir -p artifacts
agent-strace cognitive-debt \
  --since 30d \
  --by repository \
  --format json \
  --output artifacts/cognitive-debt.json \
  --badge-output artifacts/cognitive-debt-badge.json
gh release upload "$GITHUB_REF_NAME" \
  artifacts/cognitive-debt.json \
  artifacts/cognitive-debt-badge.json \
  --clobber
```

For an always-current badge, publish the badge JSON to a stable branch path. For release evidence, keep both JSON files as release assets. A later PR Evidence Check can read `artifacts/cognitive-debt.json`, require `schema_version == 1`, and treat `status == "unknown"` as unavailable evidence rather than a passing result.

A CI job runs in a different directory from the one the session recorded. The command then reads the current checkout's git history when its remote names the session's repository and the session started at the repository root; see [Reading a trace from another checkout](cognitive-debt-review-coverage.md#reading-a-trace-from-another-checkout). Check out with `fetch-depth: 0` so the branch history is available.
