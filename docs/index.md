# agent-trace

**Before you merge an agent's pull request, see what its session did and did
not prove.**

agent-trace records Claude Code, Copilot CLI, Codex, Gemini CLI, Cursor
(now Grok Build), OpenCode and Amp sessions as local traces. `review` then
checks a branch against them for rationale, scope, validation, stewardship
and evidence health. It runs no model and has no runtime dependencies.

## Install

```bash
uv tool install agent-strace
# Or --cli claude, codex, gemini, cursor or opencode
agent-strace setup --cli copilot
```

[Get started](get-started.md) covers pipx and pip, each agent's setup, and
your first session. The [command reference](commands.md) lists every flag.

## Start: review an agent pull request

- [AI agent pull request evidence](ai-agent-pr-evidence.md): the workflow, in
  CI with the GitHub Action or without CI in the pull request body.
- [PR reviewability check](review.md): the five findings, how sessions are
  linked to a branch, the threshold, the Action, and its artifacts.
- [Review PRs from Entire users](review.md#review-prs-from-entire-users):
  grade the sessions in Entire checkpoints with `review --entire`, in CI or a
  local clone, and import them for `share` and `cognitive-debt`.
- [Share disclosure preview](share-disclosure-preview.md): what `share` puts
  in the evidence packet you hand to a reviewer, before it writes anything.
- [Cognitive debt and review coverage](cognitive-debt-review-coverage.md): how
  much agent-written code merged with review evidence, by repository or
  branch, and the [report schema and badge](cognitive-debt.md).

## Share your use case

How do you review agent pull requests today? Choose your closest current use
in the
[use-case poll](https://github.com/Siddhant-K-code/agent-trace/discussions/556).
You can also reply with a question you want the docs to answer.
Participation is optional.

| Main use | Start here |
|---|---|
| Review an agent-produced change | [PR evidence workflow](ai-agent-pr-evidence.md) |
| Debug an agent run | [Session replay](commands.md#replay) and [evidence health](evidence-health.md) |
| Evaluate agents | [Evaluation command and limits](commands.md#eval) |
| Integrate or export evidence | [Integrations](integrations.md) and [OTLP export](production.md) |

Still exploring? Choose the last poll option. Use public or synthetic
examples in replies. Do not post private code, transcripts, customer
information, or contact details. The poll and replies are public; voting
and posting require a GitHub account. Voting or commenting does not opt
you into outreach.

## Capture

A review can only use what the agent's session recorded.

- [Setup](setup.md): hook, proxy, and library capture paths.
- [Capture matrix](capture-matrix.md): provider event coverage, verification
  status, and known gaps.
- [Live capture verification](setup.md#live-capture-verification): local
  recorded-evidence verification for Claude Code and Codex.
- [Evidence health](evidence-health.md): what a trace could not prove, and
  [external evidence](evidence-health.md#external-evidence) from Entire,
  Copilot cloud agent commits, Claude Code session and Amp thread links, `Assisted-by`,
  `Generated-by` and `Made-with` trailers, agent co-authors, Google Jules and
  aider commits, and Claude Code OpenTelemetry.
- [git-ai notes and Agent Trace records](git-ai-and-agent-trace.md): line
  attribution other tools record, read by `review` and `cognitive-debt`.
  This project is not the Agent Trace spec.
- [Platform-team install](platform-install.md): machine-wide, metadata-only
  capture through Copilot CLI policy hooks and Claude Code managed settings.
- [Upgrade, move or remove](setup.md#upgrade-move-or-remove): the steps after
  `agent-strace update`, on a new machine, and to take the hooks out.

Provider guides:

- [Claude Code session replay](claude-code-session-replay.md) and the
  [Claude Code plugin](claude-code-plugin.md)
- [OpenAI Codex trace viewer and verified capture](codex-trace-viewer.md) and
  the [OpenAI Codex plugin](codex-plugin.md)
- [GitHub Copilot CLI observability](github-copilot-cli-observability.md) and
  the [Copilot CLI plugin](copilot-plugin.md)
- [Copilot cloud agent capture](copilot-cloud-agent.md): partial, unverified
  repository hooks that stream events to a collector.
- [GitHub Agentic Workflows runs](gh-aw.md): import a run's `aw_session.jsonl`.
- [Amp](amp.md): record threads with the project plugin example, or import
  a thread export.
- [Setup](setup.md): Gemini CLI, Cursor (now Grok Build) and
  [OpenCode](setup.md#opencode) are also covered here.

## Reference

- [Command reference](commands.md): every command and flag. Run
  `agent-strace --help` for the core commands.
- [Action inputs](https://github.com/Siddhant-K-code/agent-trace/blob/main/action.yml) and the
  [Action section of the review guide](review.md#github-action).
- [MCP client setup and published server metadata](mcp.md)
- [VS Code evidence review](vscode.md#evidence-review) and the
  [session evidence review](session-review-projection.md) schema it shares
  with the dashboard.
- [Local review workflow](v1-workflow.md)
- [Public trace schema and validator](trace-schema.md)
- [Maintainer release runbook](releases.md): independent core and VS Code
  release lines, version parity, publishing, and recovery.

## Privacy and telemetry

- [Security](security.md): local data, redaction, authentication, and sharing
  boundaries.
- [Product telemetry](telemetry.md): what the CLI and editor extension send,
  when sending starts, and how to turn it off.
- To stop every request the CLI makes on its own, set `DO_NOT_TRACK=1`: it
  turns off [product telemetry](telemetry.md#user-controls) and the
  [new version check](commands.md#new-version-notice). Hooks upload traces
  only after you [turn on uploads](setup.md#upload-sessions-across-repositories)
  or set `AGENT_STRACE_ENDPOINT`.

## Labs

[Labs](labs.md) lists the commands that `agent-strace --help` does not show.
They work as before. Run `agent-strace labs` to list them. Their pages:

- Export and integration:
  [OTLP GenAI and OpenInference export](production.md#openinference-compatibility),
  [Telemetry.dev export and its limits](telemetry-dev.md),
  [collector server](server.md),
  [framework integrations](integrations.md),
  [MCP trace recording and trace-reader server](mcp-trace-recording.md),
  [Agent Evidence Corpus](agent-evidence-corpus.md).
- Analysis:
  [AGENTS.md and CLAUDE.md instruction compliance](agent-instruction-compliance.md),
  [instruction compliance benchmark](instruction-compliance.md),
  [skill adoption](skills.md),
  [skill trigger evaluation](skills-eval.md),
  [organization reporting](org-report.md).
- Other evidence handoff:
  [compliance evidence crosswalk](compliance-report.md),
  [assignment review](hiring.md).

Labs reports are review aids. They do not prove causation, task success,
policy compliance, or complete provider capture.
