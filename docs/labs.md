# Labs commands

The agent-strace job is this: before you merge an agent's pull request, see
what its session did and did not prove. `agent-strace --help` lists the commands for
that job: [`review`](review.md), [`share`](commands.md#share) and
[`cognitive-debt`](cognitive-debt.md), and the capture and session commands
they need.

The commands on this page are labs: experimental or specialist commands
outside that job. They keep their names, flags, output and exit codes, and
print no warning unless they are [deprecated](#deprecated-commands). They are
left out of the default help, and that is the only change.

List them with one-line help:

```bash
agent-strace labs
```

List every command, labs and plumbing included:

```bash
agent-strace --help-all
```

## Plumbing

These stable commands are also left out of the default help, because other
tools call them rather than people:

| Command | Called by |
|---|---|
| [`hook`](commands.md#hook) | Agent hook configs and the plugins |
| [`pr-comment`](commands.md#pr-comment) | The GitHub Action, to post the review |
| [`export`](commands.md#export) | Scripts that read sessions as JSON or NDJSON |
| [`inspect`](commands.md#inspect) | Debugging capture |
| [`tree`](commands.md#tree) | Subagent trees, which `share` embeds |
| [`annotate`](commands.md#annotate) | Notes that `share` puts in the packet |
| [`validate`](commands.md#validate) | Other tools that write traces in the public schema |
| [`backfill-meta`](commands.md#backfill-meta) | Repairing sessions so `health` and `review` can read them |
| [`mask-tag`](commands.md#mask-tag) | Searching a trace for a value that identifier masking replaced |

## Capture without hooks

| Command | What it does |
|---|---|
| [`record`](commands.md#record) | Record an MCP server session over stdio |
| [`record-http`](commands.md#record-http) | Record a remote MCP server session over HTTP or SSE |
| [`auto`](commands.md#auto) | Run a command with auto-instrumentation for agent frameworks |

`record` and `record-http` proxy an MCP server. They write no prompt and no git
branch, so `review` can link their sessions to a pull request only by commit
time or as the latest session. For review, capture with
[`setup`](setup.md) hooks instead.

## Session analysis

| Command | What it does |
|---|---|
| [`stats`](commands.md#stats) | Session statistics |
| [`timeline`](commands.md#timeline) | Chronological view of a session by phase |
| [`diff`](commands.md#diff) | Compare two sessions structurally |
| [`why`](commands.md#why) | Trace the causal chain for one event |
| [`compare`](commands.md#compare) | Session-to-session regression report |
| [`lint`](commands.md#lint) | Bad behavior patterns in a session |
| [`postmortem`](commands.md#postmortem) | Structured postmortem for a failed session |
| [`standup`](commands.md#standup) | Plain-English summary of what the agent did. Deprecated: use `explain` |

## Context and skills

| Command | What it does |
|---|---|
| [`context-score`](commands.md#context-score) | Efficiency stats across AGENTS.md, CLAUDE.md or GEMINI.md versions |
| [`skills`](skills.md) | Skill availability, loads and follow signals |
| [`skills-eval`](skills-eval.md) | Same as `skills eval`. Deprecated: use `skills eval` |
| [`compaction`](compaction.md) | Context compaction events |
| [`token-budget`](commands.md#token-budget) | Context window use for a session |
| [`freshness`](commands.md#freshness) | How stale the agent context is since the last session |
| [`config-watch`](commands.md#config-watch) | AGENTS.md and config changes between sessions |
| [`optimize`](commands.md#optimize) | Instruction file changes proposed from trace failures |
| [`a2a-tree`](commands.md#a2a-tree) | Agent-to-agent call graph for a session |

## Evaluation and fixtures

| Command | What it does |
|---|---|
| [`eval`](commands.md#eval) | Score, compare and regression-test sessions |
| [`score`](commands.md#score) | Review assignment bundle telemetry against a rubric |
| [`baseline`](commands.md#baseline) | Build and check statistical session baselines |
| [`freeze`](commands.md#freeze) | Freeze a session's tool-call sequence as a fixture |
| [`regression`](commands.md#freeze) | Compare a session against a frozen fixture |
| [`sample`](commands.md#sample) | Export sessions as a JSONL regression suite |
| [`drift`](commands.md#drift) | Behavior drift across sessions |
| [`fingerprint`](commands.md#fingerprint) | An agent's behavior profile |

## Guardrails and security

| Command | What it does |
|---|---|
| [`watch`](commands.md#watch) | Monitor a live session with circuit breakers |
| [`approval`](commands.md#approval) | Human-in-the-loop approval requests |
| [`audit`](commands.md#audit) | Check session tool calls against a policy file |
| [`audit-tools`](commands.md#audit-tools) | Which AI tools are active in a repository |
| [`mcp-scan`](commands.md#mcp-scan) | Runtime MCP tool poisoning indicators |
| [`policy`](commands.md#policy) | Generate and test `.agent-scope.json` policies |
| [`verify`](commands.md#verify) | Session or exported trace integrity |
| [`identity`](commands.md#identity) | Agent machine identity and session signing |
| [`workspace`](commands.md#workspace) | Isolated workspaces |

## Cost and reports

| Command | What it does |
|---|---|
| [`cost`](commands.md#cost) | Estimated token cost for a session |
| [`budget-report`](commands.md#budget-report) | Weekly spend digest across sessions |
| [`team-report`](commands.md#team-report) | Cost by git author, branch or pull request |
| [`dashboard`](commands.md#dashboard) | Aggregate view across sessions |
| [`oncall`](commands.md#oncall) | Files agents wrote recently, to read before on-call |
| [`curve`](commands.md#curve) | Personal cost-efficiency curve by task type. Deprecated |
| [`inflation`](commands.md#inflation) | Tokenizer cost across model versions. Deprecated |

## Collector, administration and compliance

| Command | What it does |
|---|---|
| [`server`](server.md) | Server-side event collector |
| [`auth`](commands.md#auth) | Sign in to a hosted collector with SSO. Deprecated: use `login`, `logout` and `login --status` |
| [`rbac`](commands.md#rbac) | Role-based access control assignments |
| [`apply`](commands.md#apply) | Apply `.agent-strace.yaml` to a store or collector |
| [`config-diff`](commands.md#config-diff) | Drift between `.agent-strace.yaml` and the store |
| [`tenant`](tenancy.md) | Report, export or delete tenant trace data |
| [`retention`](commands.md#retention) | Session data retention |
| [`org-report`](org-report.md) | Organization-wide usage and cost digest |
| [`compliance`](commands.md#compliance) | Compliance report exports |
| [`compliance-report`](compliance-report.md) | Heuristic framework evidence crosswalk |
| [`audit-readiness`](commands.md#audit-readiness) | EU AI Act audit export readiness |

OpenTelemetry export (`export --format otlp`, `--format otlp-genai` and
`--backend`) is labs too, though `export` itself is plumbing. See
[production.md](production.md).

## Labs freeze

No new labs commands. The default help is for reviewing an agent's pull
request, and most returning installs still stop at `replay` and `explain`.
Until `review` use shows up in the real-installs cohort of
[product telemetry](telemetry.md#real-installs), new work goes into the core commands, as a
flag or a subcommand, not into a new labs command. The maintainer lifts the
freeze based on that cohort.

A labs command can still move into the default help, or be deprecated as
described below. Before 1.0.0, the same cohort data decides which labs
commands are kept, moved into the default help or deprecated. `stats` and
`watch` are the first candidates to move.

## What changes later

A labs command that is later deprecated prints a one-line warning on stderr,
never on stdout, for at least two minor releases first. Nothing is removed
before 1.0.0. The release notes announce each change.

## Deprecated commands

These labs commands are deprecated and will be removed in 1.0.0. Each still
parses and runs as before, with the same flags, output and exit code.
`agent-strace labs` and `agent-strace --help-all` mark them `(deprecated)`. They
mark a command with subcommands only when each of its subcommands is
deprecated, as all three of `auth`'s are.

| Command | Use instead |
|---|---|
| `skills-eval` | [`agent-strace skills eval`](skills-eval.md), the same command |
| `standup` | [`agent-strace explain`](commands.md#explain) |
| `curve` | No replacement |
| `inflation` | No replacement |
| `auth login` | [`agent-strace login`](commands.md#login) |
| `auth logout` | [`agent-strace logout`](commands.md#logout) |
| `auth status` | [`agent-strace login --status`](commands.md#login) |

When one of them runs, it prints one line on stderr, never on stdout, so JSON
output still parses:

```
agent-strace: standup is deprecated and will be removed in 1.0.0; use agent-strace explain
```

Set `AGENT_STRACE_NO_DEPRECATION=1` to leave the line out. `skills eval`, spelled
as two words, prints no line.
