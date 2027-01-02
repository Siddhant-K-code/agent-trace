# agent-trace

<img align="right" src="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/agent-trace-mascot.png" alt="AgentTrace robot mascot with blue eyes and a verification check" width="112">

[![PyPI](https://img.shields.io/pypi/v/agent-strace)](https://pypi.org/project/agent-strace/)
[![Python](https://img.shields.io/pypi/pyversions/agent-strace)](https://pypi.org/project/agent-strace/)
[![CI](https://github.com/Siddhant-K-code/agent-trace/actions/workflows/test.yml/badge.svg)](https://github.com/Siddhant-K-code/agent-trace/actions/workflows/test.yml)
[![GitHub Marketplace](https://img.shields.io/badge/Marketplace-agent--trace%20review-blue?logo=github)](https://github.com/marketplace/actions/agent-trace-eval)
[![Open VSX](https://img.shields.io/open-vsx/v/Siddhant-K-code/agent-strace)](https://open-vsx.org/extension/Siddhant-K-code/agent-strace)
[![VS Marketplace](https://img.shields.io/visual-studio-marketplace/v/Siddhant-K-code.agent-strace?label=VS%20Marketplace&logo=visual-studio-code)](https://marketplace.visualstudio.com/items?itemName=Siddhant-K-code.agent-strace)
[![License](https://img.shields.io/github/license/Siddhant-K-code/agent-trace)](LICENSE)
[![Contributors](https://img.shields.io/github/contributors/Siddhant-K-code/agent-trace?logo=github)](https://github.com/Siddhant-K-code/agent-trace/graphs/contributors)
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/agent-strace?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/agent-strace)
[![Docs](https://img.shields.io/badge/docs-agent--trace-f2633f)](https://siddhant-k-code.github.io/agent-trace/)
[![Discord](https://img.shields.io/badge/Discord-join-5865F2?logo=discord&logoColor=white)](https://discord.gg/fBDMYxYHWh)

**Before you merge an agent's pull request, see what its session did and did not prove.**
<p>Used by Meta, ByteDance, Zama.ai &amp; more<br><br><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/logos/meta-dark.svg"><img src="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/logos/meta.svg" alt="Meta" height="26"></picture>&emsp;&emsp;&emsp;<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/logos/bytedance-dark.svg"><img src="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/logos/bytedance.svg" alt="ByteDance" height="24"></picture>&emsp;&emsp;&emsp;<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/logos/zama-dark.svg"><img src="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/logos/zama.svg" alt="Zama" height="18"></picture></p>

The project is agent-trace. Its package and command are `agent-strace`, with an extra `s`, after the Linux tracer `strace`. It records a coding agent's session as local files, then reads that recording for the pull request.

<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/readme/how-it-works-dark.svg"><img src="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/readme/how-it-works.svg" alt="How it works: one recording, read three ways. Hooks save the agent's session as local files in .agent-traces/, with secrets redacted. Each command reads that recording, with no LLM: review posts findings on the pull request, share writes one HTML file that needs no server, and cognitive-debt shows what merged without review, keeping reviewed, not reviewed, and unknown lines apart."></picture>

- [`review`](docs/review.md) posts findings on the pull request.
- [`share`](docs/commands.md#share) writes a privacy-minimized evidence packet for the reviewer.
- [`cognitive-debt`](docs/cognitive-debt.md) shows how much agent-written code merged without review.

`agent-strace` is not the [Agent Trace](https://agent-trace.dev/) spec from Cursor and Cognition, but `review` and `cognitive-debt` [read its records and git-ai notes](docs/git-ai-and-agent-trace.md).

[Entire](https://github.com/entireio/cli) records agent sessions and can review them with LLM agents. agent-strace grades what a session proved, with no model, and can [read Entire checkpoints](docs/review.md#review-prs-from-entire-users).

> [!WARNING]
> Experimental. Do not treat it as a production security boundary without your own threat model, controls, and testing.

## Quick start

```bash
uv tool install agent-strace
# For Codex, save any custom hooks first. Setup replaces hooks.json.
agent-strace setup --cli copilot   # or claude, codex, gemini, cursor
```

Restart the agent to load the hooks.

> [!IMPORTANT]
> **Codex users** need to review and enable the `agent-strace` hooks in **Settings > Hooks** in the app or `/hooks` in the terminal. `codex exec` silently skips untrusted hooks. [Verify your first session](docs/setup.md#trust-the-hooks-and-verify-capture).

Do one task on a branch, end the session, then run the following commands.

```bash
agent-strace replay   # the latest session, in order
agent-strace health   # what the capture recorded and what it missed
agent-strace review   # findings for this branch
```

Later, `agent-strace blame FILE:LINE` names the session behind a line and, when a recorded write added it, the event and the prompt ([blame](docs/commands.md#blame)).

The hooks also record the git [working tree](docs/commands.md#recorded-working-tree) at a session's start and end, with no file content, so `health`, `explain` and `review` list files that changed with no recorded write. Claude Code, Codex and Copilot CLI hooks record the [setup a session starts with](docs/commands.md#recorded-setup) too, as digests.

For Claude Code, `setup` prints the hooks to merge into `~/.claude/settings.json`. A [plugin](#agents) installs the hooks instead: use one or the other, not both.

`agent-strace setup --global` sets up every agent at once for every git repository on the machine, with a per-repository opt-out ([Global setup](docs/setup.md#global-setup)).

New here? [Get started](https://siddhant-k-code.github.io/agent-trace/get-started/) covers uv, pipx and pip installs and each agent's setup.

<details>
<summary><a id="install-with-your-coding-agent"></a>Or let your coding agent install it</summary>

Paste this into Claude Code, Copilot CLI, Codex, Gemini CLI, or Cursor (now Grok Build); it lists the commands before running them:

```text
Set up agent-strace (https://github.com/Siddhant-K-code/agent-trace) to record this coding agent's sessions as local traces. First, say which agent you are and list the commands you'll run. Never use sudo or hand-edit config files; if a step fails, stop and show me the error. 1. Install or upgrade the CLI: `uv tool install --upgrade agent-strace` (no uv: use pipx). If `agent-strace --version` fails, run `uv tool update-shell` (or `pipx ensurepath`), since the hooks call it from PATH. 2. Connect only this agent's capture path: Claude Code: `claude plugin marketplace add Siddhant-K-code/agent-trace`, then `claude plugin install agent-strace@agent-trace`. Copilot CLI: `copilot plugin marketplace add Siddhant-K-code/agent-trace`, then `copilot plugin install agent-strace@agent-trace`. Codex: `codex plugin marketplace add Siddhant-K-code/agent-trace`, then `codex plugin add agent-strace@agent-trace`. Gemini CLI: `agent-strace setup --cli gemini`. Cursor or the Grok Build app: `agent-strace setup --cli cursor`. Grok Build terminal UI (grok): add the hooks `agent-strace setup --cli claude` prints to ~/.claude/settings.json. Other agents: stop and point me to the agent-trace docs/setup.md guide. 3. Tell me to restart this agent from a new terminal (for Codex, remind me to review and enable the agent-strace hooks in Settings > Hooks in the app or /hooks in the terminal), do one task, then run `agent-strace replay` and `agent-strace health`. Traces stay local in .agent-traces/; `agent-strace telemetry disable` turns off anonymous telemetry.
```

</details>

<details>
<summary>See it on a real session</summary>

<img src="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/demo.svg" alt="Terminal output of agent-strace replay, health and review on a real GitHub Copilot CLI session that fixes a small bug: replay lists the prompt, tool calls and results; health reports the evidence status and the provider's capture gaps; review reports rationale, scope, validation, stewardship and evidence health for the branch.">

</details>

## On the pull request

<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/readme/review-comment-dark.svg"><img src="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/readme/review-comment.svg" alt="Five findings, posted on the pull request: the comment on the demo pull request, trimmed. A GitHub Copilot CLI session with 7 tool calls, recorded by agent-strace hooks. Rationale: present, high confidence, 1 prompt captured. Scope: present, medium, all 4 written files were named in a prompt or read. Validation: present, medium, unittest passed in the session. Stewardship: partial, medium, 1 human turn and no approval decisions. Evidence health: partial, high, redaction on, linked by branch. Check: pass; by default it fails on missing at medium or higher confidence."></picture>

The GitHub Action posts this comment (from a [demo pull request](https://github.com/Siddhant-K-code/agent-trace-demo/pull/1)) and uploads the evidence packet as an artifact. It reads `.agent-traces/`, so the branch has to carry the traces. When the Claude Code GitHub Action wrote the change, set `import-claude-action` to its `execution_file` instead; see [agents that run in CI](docs/ci-agents.md).

```yaml
on: pull_request

permissions:
  contents: read
  pull-requests: write

jobs:
  reviewability:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          fetch-depth: 0
      - uses: Siddhant-K-code/agent-trace@v0.166.0
        with:
          review-commits: origin/${{ github.base_ref }}..HEAD
```

With the defaults, the Action reviews on every run and comments on `pull_request` events. A comment it cannot post is a warning, not a failure. Set `publish-pr-artifact: "true"` to also publish the review and the session's interactive evidence packet to the pull request's [Artifacts tab](docs/review.md#artifacts-tab), tied to the commit it reviewed.

On GitLab, Azure Pipelines, Bitbucket Pipelines or Jenkins, `agent-strace review --junit FILE` writes the findings as a JUnit test report, and the job's exit code gates the merge. `--change-record FILE` also writes a JSON record of the change for change-management evidence. On GitLab, the [`agent-review` CI/CD component](docs/review.md#gitlab-component) adds the job. See [gate merges on any forge](docs/review.md#gate-merges-on-any-forge).

No CI? Paste `agent-strace review --format markdown` into the pull request body. That is the author's own claim, so the Action is the stronger path. See the [pull request evidence workflow](docs/ai-agent-pr-evidence.md) and the [Action reference](docs/review.md#github-action).

Have a PR URL and no session ID? [Find recorded approvals, merge attempts and reviewer replies](docs/review.md#investigate-a-github-pr) across the trace stores your team selects.

## What review checks

<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/readme/review-checks-dark.svg"><img src="https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/main/assets/readme/review-checks.svg" alt="It checks the session, not the code. What review looks for: rationale, the prompt that asked for the change; scope, files written versus files asked for or read; validation, tests and checks run in the session; stewardship, human turns and approvals; evidence health, capture gaps, redaction, and the session link. What it can't tell you: CI results, which it does not read; whether the code is right; what the hooks did not record, which is reported as a gap; and which session it was, if the session is linked by time only. Each finding is present, partial, missing, or inconclusive, with low, medium, or high confidence."></picture>

With no linked session, every finding is `inconclusive` at `low` confidence. By default the check fails only on `missing` at `medium` confidence or higher ([threshold](docs/review.md#threshold)). A session picked by commit time, or as the latest one, is a [weak link](docs/review.md#how-sessions-are-linked). [How to read the findings](docs/review.md#findings). It can also compare the AI assistance a pull request [declares](docs/review.md#disclosure) with that evidence.

The findings also list what a diff does not show: a passing retry that [ran fewer tests](docs/review.md#a-passing-retry-ran-fewer-tests) or [changed the failing assertion](docs/review.md#a-passing-retry-changed-the-failing-assertion), a [suppression or test skip added after a failing run](docs/review.md#added-suppressions-and-test-skips), [packages the session installed](docs/review.md#packages-the-session-installed), [network activity](docs/review.md#network-activity), and [approvals and merges the session submitted](docs/review.md#approvals-and-merges-the-session-submitted).

## Share and team view

```bash
agent-strace share --dry-run   # what it would disclose; writes nothing
agent-strace share             # writes session-<first 12 characters of the ID>.html
agent-strace cognitive-debt --since 30d --by repository
```

The packet leaves out prompts, responses, commands, paths, and tool values unless you pass `--include-content`. Do not commit it. See the [disclosure preview](docs/share-disclosure-preview.md).

`cognitive-debt` keeps reviewed, unreviewed, and unknown lines apart; unknown never counts as reviewed. It is a workflow metric, not a code quality score. See [cognitive debt](docs/cognitive-debt.md), and the Action's [weekly team view](docs/cognitive-debt.md#team-view-in-ci).

To run a session's work again against another model or instruction file, [`export --format task --commits RANGE`](docs/commands.md#export) writes it as one task with its base commit, reference patch and the tests it fixed. `export` also writes [ATIF trajectories](docs/atif.md) and OCSF events for a SIEM.

## Agents

| Agent | What its hooks record |
|---|---|
| Claude Code | Prompts, the final response and its model, tool calls, failed tools. No tokens. |
| OpenAI Codex | Prompts, responses, tool calls; tokens from 0.164.0. A failed shell command is a result. |
| GitHub Copilot CLI | Prompts and tool calls. No response text, model, or tokens. |
| Copilot cloud agent | Partial and unverified, only through a [collector](docs/copilot-cloud-agent.md). |
| Claude Code GitHub Action | No hooks. Partial and unverified: tool calls and results [imported](docs/ci-agents.md) from the run's execution file. No prompt. |
| OpenCode | A [plugin](docs/setup.md#opencode): prompts, tool calls, final replies, subagents, each model step's tokens. Unverified. |
| Amp | The [plugin example](docs/amp.md) records each thread, and compares a Python test run with the commit about to ship. `import` reads a thread export. |
| Gemini CLI, Cursor (now [Grok Build](https://docs.grok.com/build/)) | Hooks via [setup](docs/setup.md); not in the capture matrix yet. |

Details: [capture matrix](docs/capture-matrix.md). Plugins install the hooks plus a skill that runs `review` before a pull request opens:

```bash
claude plugin marketplace add Siddhant-K-code/agent-trace && claude plugin install agent-strace@agent-trace
copilot plugin marketplace add Siddhant-K-code/agent-trace && copilot plugin install agent-strace@agent-trace
codex plugin marketplace add Siddhant-K-code/agent-trace && codex plugin add agent-strace@agent-trace
```

After each Codex plugin install or update, [review and trust its hooks](docs/codex-plugin.md#trust-the-hooks). Guides: [Claude Code](docs/claude-code-plugin.md) · [Copilot CLI](docs/copilot-plugin.md) · [Codex](docs/codex-plugin.md). Also: an [MCP server](docs/mcp.md) (`agent-strace mcp`), a [VS Code extension](docs/vscode.md), [machine-wide installs](docs/platform-install.md), [Nix packages](https://github.com/sudosubin/agents.nix) of the skill and plugins, and a Python library for your own agent:

```python
from agent_trace import trace_tool, start_session, end_session
```

## Privacy and telemetry

Traces stay local by default in `.agent-traces/`, with secret redaction on ([security](docs/security.md)). Anonymous CLI telemetry is on after a [one-time notice](docs/telemetry.md#when-sending-starts) and off in CI and test environments. It never sends prompts, arguments, paths, repository data, or trace contents. Turn it off with `agent-strace telemetry disable` or `DO_NOT_TRACK=1`.

[`agent-strace update`](docs/commands.md#update) shows what changed in a newer release and upgrades. Interactive commands ask PyPI once a day and print a one-line notice; this is not telemetry, and `agent-strace update --disable-check` turns it off ([update check](docs/security.md#update-check)).

Use [`export --anonymize --relative-tags`](docs/security.md#number-repeated-identifiers) to follow the same invoice or receipt across a prompt, tool result and recommendation in a local JSON export.

[`agent-strace login`](docs/commands.md#login) saves a machine key for a collector you choose. [Opt in to automatic metadata uploads](docs/setup.md#upload-sessions-across-repositories) for new hook sessions across repositories at login or later with `agent-strace push on --all`. Use [`push`](docs/commands.md#push) to review and upload older recordings. Add `--verification` for check outcomes and retry comparisons, with optional [Git revision and CI evidence](docs/commands.md#push). Preview one standalone summary without event rows with [`push --evidence-only SESSION_ID --dry-run --show`](docs/commands.md#push). Add `--explain` for local line numbers and next steps. `logout` removes the key.

For a GitHub Agentic Workflows run, [`agent-strace import --grade-firewall aw_session.jsonl`](docs/gh-aw.md#grade-firewall-evidence-locally) checks token coverage and network denials locally without storing the trace or sending telemetry.

## Labs

`agent-strace --help` shows the core commands. Experimental and specialist ones are in [labs](docs/labs.md) (`agent-strace labs`), including [OpenTelemetry export](docs/production.md), the [collector server](docs/server.md), [auto-instrumentation](docs/integrations.md), `eval` gates, and `watch`. The Action runs `eval` only when `.agent-evals.yaml` exists, or with `run-eval: "true"`.

## Docs

Read the docs at **[siddhant-k-code.github.io/agent-trace](https://siddhant-k-code.github.io/agent-trace/)**, or browse them in [`docs/`](docs/index.md).

[Get started](docs/get-started.md) · [Review](docs/review.md) · [Command reference](docs/commands.md) · [Setup](docs/setup.md) · [Capture matrix](docs/capture-matrix.md) · [Action inputs](action.yml)

What's planned is on the [roadmap](https://github.com/users/Siddhant-K-code/projects/2): open features and bugs, ranked by priority.

Run the tests with `python -m unittest discover -s tests -v`.

## License

MIT. Use it however you want.

---

<!-- mcp-name: io.github.Siddhant-K-code/agent-trace -->
[Sponsor](https://github.com/sponsors/Siddhant-K-code) · [Roadmap](https://github.com/users/Siddhant-K-code/projects/2) · [ADRs](ADRs/) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Share your use case](docs/index.md#share-your-use-case) · [Release guide](docs/releases.md) · [PyPI](https://pypi.org/project/agent-strace/)
