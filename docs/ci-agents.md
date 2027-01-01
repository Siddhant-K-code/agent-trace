# Agents that run in CI

An agent that runs in a GitHub Actions job has no local hooks, and its files
are gone when the job ends. This page shows how to get each one's run into the
trace store, so that [`review`](review.md) reads it as the pull request's
session instead of seeing only a co-author line.

| Agent | How its run gets into agent-trace | Coverage |
|---|---|---|
| [Claude Code GitHub Action](#claude-code-github-action) | `import-claude-action` input, or `import --claude-action` | partial, not verified in a live run |
| [Codex GitHub Action](#codex-github-action) | `import` of the rollout Codex writes | not verified in a live run |
| [Copilot cloud agent](#copilot-cloud-agent) | repository hooks that stream to a collector | partial, not verified in a live run |
| [GitHub Agentic Workflows](#github-agentic-workflows) | `import` of `aw_session.jsonl` from the `usage` artifact | see [gh-aw](gh-aw.md) |

## Claude Code GitHub Action

[`anthropics/claude-code-action`](https://github.com/anthropics/claude-code-action)
writes every message of the run to `$RUNNER_TEMP/claude-execution-output.json`
and gives its path as the `execution_file` output. The agent-trace Action's
`import-claude-action` input imports that file into `trace-dir` with
[`import --claude-action`](commands.md#claude-code-github-action-runs) before
the review, so the check reviews the run.

The file exists only in the job that ran Claude, and only when the run got
that far: the Action writes none when its job is cancelled or times out, or
when `RUNNER_TEMP` is unset. A path that does not exist is a warning, and the
review runs without it.

### Same job

```yaml
on: pull_request

jobs:
  claude:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: anthropics/claude-code-action@v1
        id: claude
        with:
          anthropic_api_key: ${{ secrets.ANTHROPIC_API_KEY }}
          prompt: "Fix the failing tests and push the fix to this branch."
      - uses: Siddhant-K-code/agent-trace@v0.164.0
        if: always()
        with:
          import-claude-action: ${{ steps.claude.outputs.execution_file }}
          review-commits: origin/${{ github.base_ref }}..HEAD
```

`if: always()` reviews a run that failed too. The execution file has no
branch, so the session is linked to the pull request by
[the files it changed](review.md#the-prs-changed-files); `review-commits`
gives the check those files.

`github.base_ref` is set only on `pull_request` and `pull_request_target`
events. A workflow that runs Claude on `issue_comment`, such as an `@claude`
mention, has an empty `github.base_ref`, so `review-commits` becomes
`origin/..HEAD`, which names no base branch. Run the review on
`pull_request`, or build `review-commits` from the pull request's base branch
some other way.

### Separate jobs

Upload the file in the job that ran Claude and download it in the review job:

```yaml
on: pull_request

jobs:
  claude:
    runs-on: ubuntu-latest
    steps:
      # ... checkout and anthropics/claude-code-action with id: claude
      - uses: actions/upload-artifact@v4
        if: always() && steps.claude.outputs.execution_file != ''
        with:
          name: claude-execution
          path: ${{ steps.claude.outputs.execution_file }}
          retention-days: 1

  review:
    needs: claude
    if: always()
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.head_ref }}
          fetch-depth: 0
      - uses: actions/download-artifact@v4
        continue-on-error: true
        with:
          name: claude-execution
          path: claude-execution
      - uses: Siddhant-K-code/agent-trace@v0.164.0
        with:
          import-claude-action: claude-execution/claude-execution-output.json
          review-commits: origin/${{ github.base_ref }}..HEAD
```

The file holds every tool result in full, whatever `show_full_output` is set
to. `import` redacts secrets before it stores anything, but the artifact keeps
the raw file, so keep its retention short. `continue-on-error` lets the review
run when there is no artifact, as after a cancelled Claude job.

The review job checks out the pull request's branch, `github.head_ref`, not
the commit the workflow started on. That commit is from before Claude pushed,
so the review would miss Claude's commits and could not link the session by
the files it changed. Like `github.base_ref`, `github.head_ref` is empty on
`issue_comment` events.

### What the import records

The session ID is the run's `session_id`, the one the Action outputs. Tool
calls, their results, the model's text, errors, token usage and cost are
imported. The prompt is not in the file, so the Rationale
[finding](review.md#findings) is `inconclusive`. Only assistant
messages carry a time, so most times are inferred. When the run stopped before
Claude Code finished, the session ends with status `error`.

Evidence health is at most `partial`: the run is read from the Action's output
after it ended, not recorded by hooks while it ran. See
[Sessions imported from a Claude Code Action run](evidence-health.md#sessions-imported-from-a-claude-code-action-run)
and the [capture matrix](capture-matrix.md#claude-code-github-action).

On a pull request, the Action reads `.claude/` settings from the base branch,
not from the pull request. Settings the pull request adds did not apply to the
run.

### The native transcript

The Agent SDK keeps sessions by default, and the Action does not turn that
off, so the runner most likely also has Claude Code's own transcript at
`~/.claude/projects/<encoded workspace>/<session_id>.jsonl`. It has a time on
every record and the git branch. This has not been confirmed in a live run.
When it is there, import it in the same job before the execution file:

```yaml
      - name: Import the Claude Code transcript
        if: always()
        env:
          SESSION_ID: ${{ steps.claude.outputs.session_id }}
        run: |
          pipx install agent-strace
          for f in "$HOME"/.claude/projects/*/"$SESSION_ID".jsonl; do
            [ -f "$f" ] && agent-strace import "$f"
          done
```

Both carry the same session ID, so the execution file is then reported as
already imported and nothing is written twice.

## Codex GitHub Action

[`openai/codex-action`](https://github.com/openai/codex-action) runs
`codex exec`, which writes a rollout file under `sessions/` in the Codex home.
The Codex home is the `codex-home` input, else `$CODEX_HOME`, else `~/.codex`;
with `safety-strategy: unprivileged-user`, it is that user's `~/.codex`.
[`import`](commands.md#copilot-and-codex-transcripts) reads the rollout. Do not
pass `--ephemeral` in `codex-args`: it stops Codex from writing the rollout.

```yaml
      - uses: openai/codex-action@v1
        id: codex
        with:
          openai-api-key: ${{ secrets.OPENAI_API_KEY }}
          prompt-file: .github/codex/prompt.md
      - name: Import the Codex rollout
        if: always()
        run: |
          pipx install agent-strace
          find "${CODEX_HOME:-$HOME/.codex}/sessions" -name 'rollout-*.jsonl' \
            -exec agent-strace import {} \;
      - uses: Siddhant-K-code/agent-trace@v0.164.0
        if: always()
        with:
          review-commits: origin/${{ github.base_ref }}..HEAD
```

`agent-strace import --discover --codex-dir DIR` lists the rollouts in a
Codex home. To review in a separate job, upload only the `sessions/`
directory, never the whole Codex home, which can hold credentials and the
Action's proxy settings.

## Copilot cloud agent

Copilot cloud agent runs in a sandbox that is discarded when the job ends, and
only the repository's `.github/hooks/` apply there.
`agent-strace setup --cli copilot-cloud` writes hooks that stream the run to an
[`agent-strace server`](server.md) collector while it runs. See
[Copilot cloud agent capture](copilot-cloud-agent.md).

## GitHub Agentic Workflows

gh-aw writes each run as `aw_session.jsonl` in the run's `usage` artifact, and
`import` reads it. See [Import GitHub Agentic Workflows runs](gh-aw.md).

## Approvals and signed records

An agent in CI can approve a pull request with the job's token, and GitHub
then shows the approval under the token's account. With
`review-approvals: "true"`, the Action marks an approval that a tool call of a
linked session submitted with `submitted_by_session: true`, and never counts it
as independent. The run must be in the trace store, as above. See
[Approvals a session submitted](review.md#approvals-a-session-submitted).

`review-attest: "true"` signs the change record with `actions/attest`, so an
auditor can check later that it is the file a workflow run in this repository
wrote, unchanged. Pull requests from forks are skipped. See [Sign the change record](review.md#sign-the-change-record).

## Not covered yet

Installing agent-strace hooks inside the Claude Code Action, through its
`settings` input, would record the run live with real times. It needs an
install step and a way to get the session out of the job, and on a pull
request the base branch's `.claude/` settings apply. It has not been tested,
so it is not documented as a setup yet.
