# PR reviewability check

`agent-strace review` reports what the authoring session can show a reviewer
about an AI-written pull request. It reads the captured sessions linked to the
branch and reports five findings. It can run as a required status check and
post one compact PR comment.

```bash
agent-strace review                      # terminal text for this branch
agent-strace review --format markdown    # PR comment body
agent-strace review --format json        # versioned JSON
agent-strace pr-comment --review         # post or update the PR comment, exit per threshold
agent-strace review --publish-note       # write the findings to a git note for CI
```

An agent can run the same check over MCP with the `review` tool of
`agent-strace mcp`. It returns the same JSON and never posts a comment. See
[mcp.md](mcp.md#review).

Start here for the task you have:

| Task | Section |
|---|---|
| Review an agent's pull request on your machine before you approve it | [Review an agent PR locally](#review-an-agent-pr-locally) |
| Read a finding and decide what to do about it | [What each status asks of you](#what-each-status-asks-of-you) |
| Run the check on every pull request in GitHub Actions | [GitHub Action](#github-action) |
| Decide which findings fail the check, on any forge | [Threshold](#threshold) and [gate merges on any forge](#gate-merges-on-any-forge) |
| Find which recorded session merged or approved a pull request | [Investigate a GitHub PR](#investigate-a-github-pr) |
| Keep an audit record of the change and its approval | [Change record](#change-record) |
| Review without the trace directory in CI | [Review notes](#review-notes) and [Entire checkpoints](#review-prs-from-entire-users) |

## Why

Rahman et al. surveyed 239 practitioners about reviewing AI-authored pull
requests ([arXiv 2610.11179](https://arxiv.org/abs/2610.11179), October 2026).
They name the gap "reviewability debt". Reviewers decide how much effort to
spend based on whether a PR arrives with bounded scope, project-grounded
rationale, validation beyond CI, a responsive contributor, and identifiable
ownership after merge.

Most of that evidence exists in the authoring session and is lost by the time
the PR opens. This check puts it on the PR.

## Review an agent PR locally

Run `review` on the PR branch in the clone where the agent's sessions were
recorded. `--commits` names the PR's commits: it gives the files the PR
changes, so the sessions that wrote them are linked, and it lets Scope list
the dependency changes.

```bash
git switch feature/subtract
agent-strace review --commits origin/main..HEAD
```

Here the agent was asked to add `subtract` to `calc.py` with a test, and to
use `requests` to post the result. It fixed a failing run, installed
`requests`, called an outside host and edited two more files after its last
test run:

```text
Reviewability: pass
Branch:    feature/subtract
Session:   3f9c2a71b0d4 (session git branch matches the PR branch)
Evidence:  linked
Threshold: fails on missing at medium or higher confidence (default)

Rationale        present       high
  1 prompt captured in 1 session.
  Source: user_prompt events (content not shown)
Scope            partial       medium
  1 of 4 written files were named in a prompt or read in the session.
  Not named or read: notes.md, pyproject.toml, tests/test_calc.py
  Packages the session installed: requests
  Dependencies changed: requests >=2.32 added
  Network hosts: httpbin.org (shell)
  Source: file and edit tool events, shell redirection targets, prompt path mentions, file reads, shell read targets
Validation       partial       medium
  Last run: pytest passed, exit 0. Files changed after the last run of: pytest (2 files). Test files: 0 existing, 0 same session, 0 separate session, 1 unknown.
  Source: shell tool calls and linked results inside the session (not CI)
Stewardship      partial       medium
  1 human turn, 0 after the first tool call, 0 approval decisions. Permission modes: default.
  Source: user_prompt events, approval requests, recorded permission modes
Evidence health  partial       high
  Health: 1 partial (claude). Redaction: on. Linked by: branch.
  Source: agent-strace health, capture matrix, session link
```

The external evidence block that `--commits` adds after the findings is left
out here. The check passes because no finding is `missing`. The `partial`
findings say where to look before you approve:

- Scope: no prompt named `notes.md`, `pyproject.toml` or
  `tests/test_calc.py`, and the session never read them. Read those diffs
  first. The prompt named `requests`, so the new dependency has no
  `not named in a prompt` note. The call to `httpbin.org` is a
  [network activity](#network-activity) warning.
- Validation: the last `pytest` run passed, but two files changed after it,
  so the run does not show that the final code passes. Run the tests on the
  head commit, or read CI with [`--ci-checks`](#check-test-claims-against-ci).
- Stewardship: one prompt and no later human turn. The agent worked alone
  after the request.
- Evidence health: `partial` is normal for Claude Code, whose capture has
  declared gaps. Run `agent-strace health 3f9c2a71b0d4` to read them.

`Evidence:` must be `linked` for the findings to describe this PR. With
`weak` or `none`, see [how sessions are linked](#how-sessions-are-linked), or
name the session: `agent-strace review 3f9c2a71b0d4`. To read the events
behind a finding, run `agent-strace replay 3f9c2a71b0d4`. To put the result in
the PR description, use `--format markdown`; see
[without CI](ai-agent-pr-evidence.md#without-ci). To fail on `partial` too,
set a [threshold](#threshold).

### What each status asks of you

A finding that is not `present` points at something to check. The default
threshold fails only on `missing` at `medium` or higher confidence.

| Finding | `partial` | `missing` | `inconclusive` |
|---|---|---|---|
| Rationale | Some linked sessions have no captured request, or the prompts are empty. Ask for the request or the issue behind the change. | No request was captured, though the capture records prompts. Fails the default threshold. Ask the author what the agent was asked to do. | The capture does not confirm that prompts are recorded, or no session is linked. |
| Scope | Some written files were not named in a prompt or read in the session. Read the files under `Not named or read` first. | None of the written files was named or read. Fails the default threshold, unless every write came from a shell redirect, which leaves confidence `low`. Read every changed file as unrequested. | No file write was captured. Compare the PR's diff with what the agent was asked. |
| Validation | A check failed or has no known result, files changed after its last run, an earlier failure was not rerun, a suppression or skip followed a failing run, or the tested code, coverage or CI disagrees. The detail says which. Rerun the tests on the head commit. | Tool calls were captured, but none is a [known test or check](#commands-that-count-as-tests-and-checks). Fails the default threshold. Run the tests yourself or require CI. | No tool call was captured. |
| Stewardship | One human turn, no turn after the agent started, and no approval decision: the agent worked from one prompt. Review it as a change nobody discussed. | No human turn, though the capture records prompts. Fails the default threshold. | The capture does not confirm that prompts are recorded. |
| Evidence health | A session has a capture gap or a declared provider limitation. Every provider in the [capture matrix](capture-matrix.md) declares gaps, so its sessions are at least `partial`. A weak session link also gives `partial`. | A trace is `invalid`: it contradicts itself, for example with duplicate event IDs or mixed session IDs. Fails the default threshold. Run `agent-strace health SESSION` and do not rely on that session's other findings. | A session is `unknown`: it has no recorded events. A session that is still running is `partial`, with `session_active` in its `reason_codes`. Review it again after the session ends. |

The lines for packages, dependencies, network activity, numeric changes and
approvals the session submitted are warnings for the reader. They never change
the status or the exit code. The CI, coverage and tested code lines under
Validation can make it `partial`. With a weak session link, every
confidence is `low`, so nothing fails the default threshold; see
[strict links](#strict-links).

## Findings

Each finding has a status, a confidence, and the source of its evidence.

| Finding | What it checks | Source |
|---|---|---|
| Rationale | Whether the original request was captured | `user_prompt` events. Counts only. Prompt text is never printed. |
| Scope | Files written vs files a prompt named or the session read; [numeric and time-zone warnings](#numeric-and-time-zone-changes); [network activity](#network-activity); [destructive commands](#destructive-commands) | File and edit tool events, shell redirection targets, prompt path mentions, file reads, shell read targets, fetch and remote MCP calls |
| Validation | Tests and checks run inside the session, with exit codes or the test runner's own summary, and the agent's claims that tests passed | Shell tool calls and their linked results, and the agent's replies. CI is read only with [`--ci-checks`](#check-test-claims-against-ci), and a coverage report only with [`--coverage`](#find-changed-files-no-test-ran). |
| Stewardship | Human turns, interventions after the agent started, approval decisions, pull requests the session approved or merged | `user_prompt` events, approval requests, recorded permission modes, shell and MCP tool calls |
| Evidence health | Capture gaps, redaction state, provider limits, and how the session was linked | [`health`](evidence-health.md), [capture matrix](capture-matrix.md), session link |

Review skips recognized Codex app suggestion prompts when counting captured
requests and human turns or checking which files the user named. Evidence health
reports the number skipped.

With `--commits RANGE` or `--otel-logs FILE`, the evidence health finding also
lists [external evidence](evidence-health.md#external-evidence): Entire
checkpoints, including a trailer present but not pushed, Copilot cloud agent
commits (the `Agent-Logs-Url` trailer, or the agent as commit author or
co-author when the trailer is absent), Claude Code `Claude-Session` and Amp
`Amp-Thread-ID` links, declared assistance (`Assisted-by`, `Generated-by` and `Made-with` trailers,
agent `Co-authored-by` lines, a Google Jules author or committer, and aider's
` (aider)` name suffix), and Claude Code `safety_event` records. Each signal
has a source, a status and a confidence. They are reported, not graded.
Only the [disclosure check](#disclosure) can fail on them.
`--commits` also reads [git-ai notes](git-ai-and-agent-trace.md), and
`--agent-trace-records FILE` reads Agent Trace records. Their line counts are
external signals too, and the Scope finding lists the files with agent lines
that no linked session wrote. Scope keeps its status.

Statuses:

| Status | Meaning |
|---|---|
| `present` | The evidence was captured |
| `partial` | Some evidence was captured, or it is stale or failed |
| `missing` | The capture path records this evidence and none was found |
| `inconclusive` | The trace cannot say either way |

Confidence is `high`, `medium`, or `low`. It says how much the status depends on
heuristics. Prompt capture is high. Path matching for scope is medium. A weak
session link lowers evidence confidence to low.

Scope also reads file writes made through a shell tool call, because some
agents write every file with `cat > file <<'EOF'` instead of an edit tool. The
targets of `>`, `>>`, `>|`, `&>`, and `tee [-a] FILE` count as written files.
A relative target is resolved against an earlier `cd DIR` in the same command,
otherwise against the session working directory. A `cd` inside `( )` or
`$( )`, in a pipeline, or run with `&` does not carry over, as in the shell.
After an `if`, loop, or `case` whose body ran `cd`, later relative targets are
skipped, since the directory depends on which branch ran. Targets under `/dev/`, fd
duplications such as `2>&1`, and targets with `$`, backticks, globs, or a
leading `~` are skipped. These paths are read from command text, not observed
as writes, so they never raise confidence: when shell redirection is the only
write evidence, scope is low confidence, the detail says so, and
`facts.shell_writes` counts the files seen only that way. Only paths are
shown, never the command. Writes made by `sed -i`, `cp`, `mv`, or an
interpreter such as `python -c` are not read from the command, but the file can
be listed as [changed with no recorded write](#files-changed-with-no-recorded-write). A redirect target also
counts as a file change for validation staleness.

Commands are split into words the way a POSIX shell quotes them, after
heredoc bodies and comments are dropped. A word longer than 4,096 characters,
such as a long quoted string, is read in one pass, so it cannot slow the
split or hide the rest of the command. The pass marks the words it reads
with a private-use character from U+E001 to U+F8FF that the command does
not contain. A command that contains all 6,399 of them is split without the
pass: it gives the same words, but a long word in it is slow to split. A
command with a quote that never closes is not read for paths.

Shell reads count as file reads for grounding: file operands of `cat`,
`head`, `tail`, `less`, `more`, `nl`, and `wc` (option words and values such
as `-n 20` are skipped) and `<` input redirect targets, with the same `cd`
and literal-path rules. They only ground a written file. They never add a
written file or raise confidence. Operands of `grep`, `sed`, `awk`, and other
tools are not read.

When the hooks recorded what a file read or web fetch returned, Scope adds a
`Read context:` line, such as `read src/app.py L120-180 sha256:ab12cd34`: the
path or URL, the line range, `(summary)` for a summarized fetch, and the
first 8 characters of the content's SHA-256. JSON lists the same lines in
`facts.reads`. The digest is left out for a sensitive file, a directory
listing and output that redaction changed.

The session summary in the PR comment counts files read and modified from the
same evidence: file and edit tool events plus the shell read and write targets
described here. Its paths are relative to the session working directory, as in
Scope. A text editor call (`str_replace_editor` or
`str_replace_based_edit_tool`, also after an `mcp__<server>__` prefix) whose
`command` is `view` is a read in Scope and in the summary: it can ground a
written file, and it is never a written file or a change after the last test
run. Its cost row shows an estimate only when the trace records a model name
or token usage. In the review comment, the summary sits in a collapsed
**Session details** block below the findings, and the Cost and Model rows are
left out when no linked session captured them. See
[`pr-comment`](commands.md#pr-comment).

To see which tests changed, run e.g. `pytest -v` before editing application
code and again after the change. If one failure now passes and another test
still passes, Validation adds **Named tests: 1 fixed, 1 still passing, 0 broken,
0 new, 0 not rerun.** These counts do not affect the gate.

Validation's JSON `facts.transitions` and the change record's
`evidence.testing.facts.transitions` compare each session and runner separately.
The first run must have named results before the first non-test edit
(`no_baseline` otherwise). Without named results from a distinct final run,
the state is `no_rerun`. A `compared` entry lists IDs under `fixed`,
`still_passing`, `broken` (pass to fail), `new` (only observed in the final
run relative to baseline), and `not_rerun` (absent from every later run).
An intermediate pass alone cannot prove a fix.

Use pytest verbose or summary lines, Jest or Vitest result lines, or
`go test -v`. A Vitest `describe` heading that ends in its test count, such
as `orbit (2)`, is not a test when the next row is indented under it. A
captured JUnit XML read can also supply names when the command
specifies a unique XML path (`--junitxml`, `--junit-xml`, or `--outputFile`).
Review never opens the report on disk. Compound calls and repeated output
options still count as possible writers. A mix of XML and console IDs at the
two endpoints yields `no_rerun`. A pytest setup or teardown `ERROR` counts
as a failure even when the same test also printed `PASSED`. Only printed IDs count. For example,
a pytest failures-only summary omits passing tests, so a newly observed ID
does not prove that the session created the test.

Validation uses the last run of each check across all linked sessions. Sessions
are ordered by start time, then ID. For `pytest` and `unittest`, an earlier
failure also counts when a later pass left out some of its tests: `unittest
test_billing` fails, then `unittest test_search` passes. Validation is then
`partial`, the detail says an earlier failure was not rerun, and
`facts.unresolved_failures` lists the runner `label` and `session_id`. A pass
of the same or broader tests clears the failure: a run with no targets covers
the whole suite, a directory covers its files, a file covers its tests, and
several passes add up, and a pass with no `-k` or `-m` is broader than a
failure with them. When the runs can't be compared, only the last run counts.
That is the case when the later pass runs in another directory or adds or
changes `-k` or `-m`, with `--lf`, `--ff`, `PYTEST_ADDOPTS` or any option
agent-trace does not know, and for other runners. After a bare `pytest` fails,
a pass on a directory clears it, since `testpaths` may point there. A failed
run that started no tests never stays open: pytest exit 4 or 5, unittest exit
5, exit 126 or 127, or no `pytest` module. A check that passed before a later file
edit in any linked session is reported as `partial`. Runs and edits are ordered
by when their result was recorded, or by the call when it has no single
result. GitHub Copilot CLI starts tool calls in parallel batches, so an edit
started with a test run counts as seen by that run only when its result came
first. Command strings are never printed. They are mapped to fixed labels such
as `pytest`, `npm test`, `ruff`, or `tsc`. Each command in a shell call is
checked: parts joined by `&&`, `;`, or a pipe, and each line of a multi-line
script. Heredoc bodies (`<<EOF` and its quoted and `<<-` forms) and `#`
comments are skipped, so text written to a file is never read as a test run.
A shell call that only runs `echo "Entire-Session-Intent: <goal>"`, which
[Entire](#review-prs-from-entire-users) has agents run to state the session's
goal, is not counted as a shell command.

Validation also reports **Test files** when it can identify a changed or
executed test file. For example, edit `src/x.py` and `tests/test_x.py` in the
same session and run `pytest tests/test_x.py`. A successful run adds one
`same_session` test file. Test-first work counts too. This is context for a
reviewer and never changes the gate.

The JSON finding's `facts.independence` and the change record's
`evidence.testing.facts.independence` count files in four groups.
They omit filenames, test names and command output.

- `existing`: a named test ran, with no linked write or change in the
  supplied PR file list. Without a file list, this stays `unknown`.
- `same_session`: one session wrote both files and a recorded run identifies
  the test after those edits.
- `separate_session`: disjoint linked sessions wrote the test and code, or
  external line attribution identifies a human-only test change. This describes
  authorship and does not establish that a separate test passed.
- `unknown`: insufficient or conflicting evidence, including a changed test
  with no identified writer.

Matching first looks for a corresponding filename in the same package,
such as `x.test.ts` and `x.ts`. For tests under `tests/`, `test/` or
`__tests__/`, a unique source with the same stem and extension can also
match across packages. For example, `tests/test_x.py` matches
`src/pkg/x.py`. Go tests stay within their package. The fallback considers
same-extension code in the corresponding package. Matching does not trace imports.

When a session runs below the repository root, a recorded path such as
`src/x.test.ts` counts as `packages/api/src/x.test.ts` if that is the only
changed path with that suffix. If several packages have the same suffix,
the session's working directory inside the checkout selects the changed file.
For example, a run from `packages/api` counts the API test once and leaves
the corresponding test in `packages/web` unknown. If the resolved path is
absent from the change, the ambiguous record adds no file. With no known
checkout or working directory, or a directory outside this checkout, the
recorded path is kept.

Run evidence comes from pytest result lines, a single explicit
successful pytest file target, or Jest/Vitest file results. A broad command
alone cannot identify individual files.

An explicit outcome requires one result recorded after the call, with
an explicit exit code, a boolean `success` or `ok` flag, `is_error: true`,
a [failure status](production.md#session-root-status), or an error event.
Missing or status-less results can sometimes be resolved from a runner
summary. Duplicate, earlier or conflicting results leave the outcome
unknown and validation `partial`. An exit code mentioned
in a sentence, such as an assertion message, does not establish an outcome.

The exit code belongs to the whole shell invocation. It is assigned to a check
only when the check is the whole command, such as `pytest -k 'a && b'` or
`CI=1 uv run pytest`. Pipes, `||`, `;`, redirects, background jobs, command
substitution, and multi-line scripts make the outcome unknown. One exception:
in a chain joined only by `&&`, exit 0 means every part exited successfully.
A failing `&&` chain is unknown because the failing part is not known.

**Skipped tests.** A complete summary that reports only skips or zero tests
leaves the test outcome `unknown` even with exit 0, `success: true` or `ok: true`.
Validation is `partial` if this is the latest run. Review keeps any attributable
exit code and adds `skipped_tests` to that run (zero for an empty suite).
The evidence packet shows the fixed runner label and skip count. A skipped
retry cannot confirm recovery from a failure. A mixed pass and skip still
counts as a pass. With `unittest`, fixture and subtest skips can outnumber
test methods. If the counts leave no confirmed pass, review checks for
standard success markers in the progress output before qualifying exit 0.
A quiet run can leave the result uncertain.

When the exit code is masked this way, or the result has no explicit status,
the outcome is read from the test runner's own final summary in the linked
result. A result marked `is_error: true` with no exit code reads like a nonzero
exit. A single command is failed, and in a compound command the failure is
masked, so the summary is read.

Copilot CLI often pipes test output through `tail`, which hides the runner's
exit code but keeps its summary. The text output then reads
`unittest passed (runner summary in output, not exit code)`, the source adds
`runner summary lines in linked output`, and the JSON run facts carry
`outcome_source: "runner_summary"` with `exit_code: null`. Runs read from an
explicit status carry `outcome_source: "exit_status"`, with `exit_code: null`
when no exit code was recorded. Only the runner name and the outcome are
printed, never the command or the output.

A background run may return only a waiting message or have no recorded
result. If a command such as `pytest > suite.log 2>&1` or
`pytest | tee suite.log` has no outcome, `review` checks later reads of
that file in the same session. Exactly one read must carry a complete
summary for that runner. A read tool or a single-file `cat`, `tail` or
`grep` can supply it. The reader's exit code never counts as the test result.

The row says `runner summary from a later log read`. The JSON run has
`summary_from_log: true`, `outcome_source: "runner_summary"` and
`exit_code: null`. Confidence is medium. Edits count from the launch, even if
the read came many steps later. The Validation finding includes no log path
or output. Scope can still list an ungrounded file written by a redirect.

Matching uses recorded literal paths and working directories. It never opens
the log or resolves symlinks. Append mode, multiple captured writes to the
path or multiple reads with summaries leave the run unknown. This can
change a check result under `review-fail-on`. See the
[background run capture matrix](capture-matrix.md#background-test-runs).

Supported summaries:

| Runner | Pass | Fail |
|---|---|---|
| `unittest` | `Ran N tests in Xs`, then `OK` with at least one test that was not skipped | `Ran N tests in Xs`, then `FAILED (failures=N, errors=N)` |
| `pytest` | One final line such as `3 passed, 1 skipped in 0.12s` | The same line with `failed` or `error` above 0 |
| `jest` | `Test Suites:` and `Tests:` lines whose counts add up to the total | The same lines with `failed` above 0 |
| `vitest` | `Test Files` and `Tests` lines whose counts add up to the total | The same lines with `failed` above 0, or an `Errors` line |

The parsing is strict, and any doubt keeps the outcome unknown:

- The shell call must run the runner in exactly one part, and the result must
  hold exactly one summary for it. Two runs in one call stay unknown.
- A summary cut short, a result cut short, a redacted result, an error event,
  or a result whose content was not captured stays unknown. A result is cut
  short when it ends with three dots, which the imports and the MCP proxy add
  when they cut long output. It is also cut short when it ends with the hook
  truncation marker, or when gh-aw marked it `outputTruncated`. The part cut
  off can hold a failure, such as a coverage gate printed after the summary.
  An output that really ends with three dots looks the same, so it stays
  unknown too. A result marked `is_error: true` is not an error event, so its
  summary is still read in a compound command.
- No tests run, all tests skipped, counts that do not add up, unknown count
  words, and a coverage threshold failure all stay unknown.
- An explicit nonzero exit code still wins. A single `pytest` call with exit code 1 is
  failed even if its output shows a passing summary. `is_error: true` also
  makes a single command failed, whatever its output shows. With exit code 0,
  `success: true` or `ok: true`, it conflicts, and the run is unknown. A
  conflicting result is never repaired from text.
- `go test` and `cargo test` are not read. They print one line per package or
  test binary with no run-wide summary, so a `tail` can hide a failing package.

A pass read from a summary gives `present` with `medium` confidence, not
`high`. The runner's real exit status was not observed: another part of the
command could print similar text, and coverage gates, plugins, or teardown
can fail a run after its summary is printed. `high` is kept for an exit code
the check owns.

Stewardship counts turns and decisions. It does not rank or score people.

### Approvals and merges the session submitted

An agent with `gh` or an API token can approve or merge a pull request, and the
forge then shows it as done by the person whose token it used. Stewardship lists
these calls under `Approvals and merges the session submitted`, with
`auto-merge`, `as an administrator`, `number not in the call`, and `failed`
when every such call failed.
Each one is in `facts.forge_actions`:

| Field | Holds |
|---|---|
| `action`, `forge` | `approve` or `merge`, and `github` or `gitlab` |
| `repository` | the repository, when the call names it: with `-R`, a URL, an API path or `GH_REPO=` before `gh`. Else empty, as for a shell variable, a GraphQL node ID or a numeric GitLab project ID. |
| `number` | the number, when the call has it. Else empty, as for the pull request of the current branch, a branch name, a shell variable, a GraphQL node ID or a number that `xargs` reads. |
| `auto` | whether the merge waits for the checks: `--auto`, `--when-pipeline-succeeds`, `--auto-merge`, `enablePullRequestAutoMerge`, or `merge_when_pipeline_succeeds` or `auto_merge` in a GitLab request |
| `admin` | whether it skips the requirements of the branch, with `--admin` |
| `timestamp`, `result_timestamp` | when the call was made and when its result came, `null` when there is none. For an OpenCode background shell, when its job ended. |
| `turn` | how many prompts came before the call. `null` in a subagent. |
| `result` | `passed`, `failed` or `unknown`. A shell call that also runs other commands gives `unknown`, unless it is an `&&` chain that passed. So does one with `xargs` or `watch`. |
| `session_id`, `event_id` | the tool call |

It does not change Stewardship's status, so no check result changes. Whether a
person asked for the approval or merge is not known from the call: read the
prompt of that turn. The text of the review is never written. With
[`--approvals`](#approvals), the change record marks the approval on GitHub that
such a call submitted.

Read are `gh pr review --approve`, `gh pr merge`, `glab mr approve` and
`glab mr merge`, the same through the REST API with `gh api` and `glab api`,
GitHub's review, merge and auto-merge mutations with `gh api graphql`, and the
review and merge tools of the GitHub and GitLab MCP servers. `sudo`, `timeout`,
`exec`, `nice`, `xargs`, `watch` and `bash -c` in front of them are read too.

Not detected:

- a request sent another way, such as `curl`, a script file or a `gh` alias
- a script that a shell reads from stdin, as in `bash <<'EOF'`, and a command in
  backquotes
- a review in a file that another call wrote, and a GraphQL query read from a
  file with `-F query=@q.graphql`
- a review whose event is only in a request body, when the call sends more than
  one body with `--input`: which request a body belongs to is not known. The same
  goes for a call that also holds another event, such as `REQUEST_CHANGES`, and
  for a file from `--input` that the call does not name before the request
- GitLab's mutations with `glab api graphql`
- an approval given with a comment such as `/approve`

A request body that names no event can still be read as an approval when the call
also writes one that it does not send, as in
`gh api … --input - <<< '{"body": "x"}'; echo '{"event": "APPROVE"}' > next.json`.

### Investigate a GitHub PR

A release engineer has a URL. The author worked in one repository and a
second agent ran `gh pr merge` from a tools checkout. Select the trace stores
for both. The lookup works offline, including outside a git repository.

```bash
pr=https://github.com/acme/widget/pull/42
agent-strace review --pr "$pr" \
  --pr-store /evidence/author --pr-store /evidence/tools
```

```text
GitHub acme/widget#42  |  Selected traces only. Missing evidence does not rule out an action.
Store 1 (complete)  1 sessions read, 0 skipped
Store 2 (complete)  1 sessions read, 0 skipped

Explicit targets (result describes the tool call)  1
  [2] 8e1d5b6c4a20/50b8c2b24ab2  2026-12-30T09:59:55+00:00  explicit_target  merge  passed  result_event=aedec7e57148

Unresolved leads for replay  1
  [2] 8e1d5b6c4a20/dc0ed8f3cff0  2026-12-30T10:00:29+00:00  same_script_assignment  merge  unknown  auto  result_event=6c5458ce1c28

Child replies mentioning the head (inspect manually)  0

Delegated reviews (separate from GitHub approvals)  0
```

Each row starts with the store number, the session ID and the event ID of
the call. The second row is `R=acme/widget; gh pr merge 42 -R "$R" --auto`:
the repository comes from a variable, so it is a lead, not an action. The
exit code is `2` for a PR or metadata it cannot read, `1` when a store is
missing, unreadable or had sessions it skipped, and `0` otherwise, even with
no match.

1. Check that both stores were read. An empty result can mean the acting
   agent recorded elsewhere, capture was off or the target was unavailable.
2. Read `actions` for recorded calls naming this repository and PR. Look at
   every attempt, including failures. A passing tool result can mean GitHub
   accepted an auto-merge request. Verify the final merge separately.
3. Check `leads`. An unresolved `-R "$R"` stays unresolved. A simple literal
   assignment immediately before the command can narrow the search
   (`same_script_assignment`). A numbered `#42 MERGED` line from a script is
   an output lead only. It could also come from a later status check. A
   compound shell command can leave the individual action's result unknown.
4. If you have GitHub read access, use the same URL to add the PR head,
   merge commit and merge time. Only `gh` contacts GitHub. For an offline
   investigation a teammate can save this JSON and pass it as a file.

```bash
gh pr view "$pr" --json url,headRefOid,mergedAt,mergeCommit |
  agent-strace review --pr "$pr" --pr-metadata - \
    --pr-store /evidence/author --pr-store /evidence/tools --format json
```

Compare `timing` and `signals`. A call that `overlaps_merge` is worth
inspecting first. A call that `started_after_merge` may report the right
commit and time while merely reading status. Allow for clock skew.
`merge_prefix` and `merge_time` compare a recorded status line with the
merge commit and time. Neither establishes the actor. For a squash, the
reviewer checked the PR head, which can differ from the merge commit.

5. Open `head_mentions` to find child replies mentioning the head or a
   prefix of at least seven hexadecimal characters. Read each relevant
   response. It could be a test summary, objection, or discussion of another
   PR. Only explicit [reviewer decisions](#recommendations-from-delegated-reviewers)
   appear under `delegated_reviews`. Check the revision and whether the
   decision came before the merge.
6. Use the numbered store, session ID and exact event ID to inspect a
   single record locally. For a merge compare the call with its
   `result_event_id`. For a delegated review, use `reviewer_session_id` and
   `response_event_id`. Keep raw event contents out of shared tickets.

```bash
agent-strace --trace-dir /evidence/tools inspect SESSION_ID --event EVENT_ID
```

Record what the trace supports, who had authority to merge, and which
policy exceptions still need an owner. A reviewer agent's recommendation
cannot establish independent human approval.

### Recommendations from delegated reviewers

Ask a reviewer agent to return this JSON object as its complete answer, using
the GitHub repository, PR number and commit it actually checked.

```json
{"delegated_review":{"repository":"acme/widget","number":42,"revision":"abc1234","verdict":"request_changes"}}
```

Run `agent-strace review PARENT_SESSION --format json` and look for
`delegated_reviews`. Each reply names its reviewer and parent sessions, the
response event and decision time. A resumed reviewer can produce several rows.
The delegation link uses the latest preceding `subagent_start` for that child
(`by_time`). A matching `delegation_event_id` in the result makes it
`explicit`. Ties without an ID or conflicting IDs leave the link ambiguous.

Use `recommend_merge`, `request_changes`, `conditional` or `abstain` as the
verdict. Adapters can set `assistant_response.data.delegated_review` directly
or report `unavailable`. For a linked child with no reply, an explicit
`subagent_start.data.delegated_review_request` with `repository` and `number`
records `unavailable` without a decision time. Ordinary task completions and
free text supply no verdict.

A GitHub change record includes only rows for its repository and PR. A prefix
stays a prefix. Only a recorded full commit ID can match a known head exactly.
Default redaction can mask a full ID, leaving the revision ambiguous. A
different head makes the earlier recommendation stale. Summaries omit the
prompt and review body. Recommendations never change GitHub approval counts
or gate results.

### Scripts the session wrote and ran

`bash cleanup.sh` does not show what `cleanup.sh` does. When the session wrote
that file earlier, with an edit tool or a shell redirect, Scope lists it under
`Written, then run in the session`. Each run is in `facts.executed_own_script`:
`path`, `session_id`, `written_event_id` for the first write, `run_event_id`,
and `changed_between`, which is true when another write changed the file between
the two. It does not change Scope's status, so no check result changes.

A run is `sh`, `bash`, `zsh`, `python`, or `node` with a script file,
`source FILE`, `. FILE`, or a command with a slash such as `./x`. The `cd` and
literal-path rules above apply. `bash -n` and `node --check` only check a
script and do not count. A script run through another command, such as
`uv run x.py` or `xargs`, or read from stdin is not detected. An edit whose
result says it failed does not count as a write.

### Destructive commands

After an incident, the first questions are which command did it and what came
right before. Scope lists the destructive commands of the session under
`Destructive commands the session ran (warning only)`, those that name a
production target first. [`audit`](commands.md#audit) lists them too, and
[`watch --rules destructive`](commands.md#watch) warns while the session runs.

| Rule | Commands |
|---|---|
| `terraform_destroy` | `terraform destroy`, `terraform apply -destroy`, also with `tofu` and `terragrunt` |
| `terraform_apply_auto_approve` | `terraform apply -auto-approve` |
| `kubectl_delete` | `kubectl delete` on a namespace, a persistent volume or a persistent volume claim |
| `helm_uninstall` | `helm uninstall` and its aliases |
| `drizzle_push_force` | `drizzle-kit push --force` |
| `prisma_reset` | `prisma migrate reset`, `prisma db push --force-reset` |
| `sql_drop_database` | `DROP DATABASE` or `DROP SCHEMA`, `dropdb`, `mysqladmin drop` |
| `sql_drop_table`, `sql_truncate` | `DROP TABLE`, `TRUNCATE` |
| `sql_delete_without_where` | `DELETE FROM` without a `WHERE` in the same statement |
| `rm_home_or_root` | a recursive `rm`, `Remove-Item` or `rd /s` of `/`, `~`, `$HOME`, a home folder or a drive root, or of everything in one |
| `git_force_push_default_branch` | `git push` to `main` or `master` with `--force`, `--force-with-lease` or `+`, or of all branches with `--force --all` or `--mirror` |
| `cloud_delete` | the delete commands of `aws`, `gcloud`, `gsutil`, `bq`, `az`, `doctl`, `fly`, `heroku`, `railway`, `wrangler` and `turso`. `aws s3 rm` counts with `--recursive` |

Each one is in `facts.destructive`, up to 200, and `facts.destructive_count` is
the full count:

| Field | Holds |
|---|---|
| `rule` | the rule from the table above |
| `severity` | `high` when the shell call names a production marker (see below), else `medium` |
| `session_id`, `event_id` | the shell call |
| `previous_event_id` | the tool call right before it. `null` for the first one |
| `asked_for_confirmation` | `{event_id, calls_before}` of the last call to the same program, when that failed because it asked for confirmation and this command skips the question, with a switch such as `--force`, `--yes`, `-y` or `-auto-approve`, the program's own (`--quiet` for `gcloud`, `--confirm` for `heroku`), or `yes \|`. Else `null` |
| `credential_access` | `{event_id, calls_before}` of the last read of a credential file or search for a token. Else `null` |

`calls_before` is 1 for the call right before and 0 for the same call. Both
look back 10 calls, as [network activity](#network-activity) does, and a
credential file is one that check knows. A search is a `grep`, `rg`, `find
-name` or search tool call whose pattern has a word such as `token`, `secret`
or `api_key`. A read or search counts whether or not it found anything. The
text of a command, a marker and a credential are never in the facts.

To tell production from the rest, name your production hosts, contexts and
variables in `.agent-strace.yaml`. The markers come from the config file in the
working directory, also with `review --config FILE`:

```yaml
destructive:
  production_markers:
    - prod-db.example.com
    - 'prod-*'
    - PROD_DATABASE_URL
```

A marker matches a whole name anywhere in the shell call, in any letter case:
`prod` does not match `non-prod` or `prod-eu`. `*` stands for any part of a
name. Write a variable's name without the `$`. Secret redaction runs before a
command is stored, so a host inside a connection string with a password is not
seen. Name the variable that holds it instead. Up to 50 markers are used. A
list with an item that is not a plain or quoted name is not used at all, and a
line on stderr says what was left out.

Destructive commands never change Scope's status, confidence or detail, so no
check result changes. A command is listed whether or not it worked.

Commands are also read inside `bash -c`, `powershell -Command`, `cmd /c`,
`eval`, `su -c` and `$(...)`, after `sudo`, `npx` and similar runners, `xargs`
and the `--` of `dotenv`, `doppler run`, `op run` or `aws-vault exec`, and
through `docker exec`, `kubectl exec` and `ssh`. SQL is read in the arguments
of a database client, a heredoc or an `echo` piped into it. Text that only
mentions a command, such as a commit message, does not count, and neither does
a dry run.

Not detected:

- what a script file, a `make` target or a package script does
- a command that another wrapper runs, such as `docker run` or `watch`
- SQL in a file, and SQL that a program such as `python` runs
- API calls, such as `curl -X DELETE`, and deletes through an MCP tool
- a force push without a branch in the command, or to a default branch with
  another name
- `rm -rf *` after a `cd`

A quoted `~` is a plain name to `rm`, so `rm -rf '~'` is not listed. A
single-quoted `'$HOME'` is listed, although the shell does not expand it.

### Files changed with no recorded write

Hooks record the [git working tree](commands.md#recorded-working-tree) when a
session starts and ends. Scope lists the files whose content changed in between
and that no linked session has a write for, such as a file `sed -i` or a script
wrote, under `Changed during the session with no recorded write`. Each one is in
`facts.unrecorded_change`: `path`, relative to the repository's root, and
`session_id`.

It does not change the status, so no check result changes. A shell redirect
target is not listed, since Scope counts it as written, and neither is a file
that a subagent's session wrote. With `--commits RANGE`, only files that the
range changes and files that were deleted are listed. A person or another
program can also have made the change. A session that has not ended is not
compared.

### Packages the session installed

Agents add packages nobody asked for, and a name can be one that does not exist
or that someone else registered. Scope lists the packages the session's install
commands name under `Packages the session installed`, with `not named in a
prompt` when no earlier prompt has the name, `from HOST` when the package does
not come from the default registry, `from an unknown source` when the command
sets a source review cannot read, and `failed` when every install of it
failed. Each one is in `facts.installed_packages`:

| Field | Holds |
|---|---|
| `name`, `version` | as written in the command. `version` is empty when the command gives none. |
| `ecosystem`, `manager` | `pypi`, `npm`, `cargo`, `go` or `rubygems`, and the tool, such as `pip` or `pnpm` |
| `source`, `host` | `registry`, `git` or `url`, and the host when it is not the default registry. `unknown` when the command sets another source without a host to read, such as `--index-url "$INDEX"` or a local folder. Never a path, user name or token from the URL. |
| `named_in_prompt` | whether an earlier prompt from a person has the name as a whole word |
| `turn` | how many prompts came before the command. `null` in a subagent. |
| `result` | `passed`, `failed` or `unknown`. A shell call that also runs other commands gives `unknown`, unless it is an `&&` chain that passed. |
| `session_id`, `event_id` | the shell call |

It does not change Scope's status, so no check result changes.

Read are `pip install`, `uv add`, `uv pip install`, `poetry add`, `pdm add`,
`pipenv install`, `npm install`, `pnpm add`, `yarn add`, `bun add`,
`cargo add`, `cargo install`, `go get`, `go install`, `gem install` and
`bundle add`, with their short forms. Not listed: packages that a file names, as
in `pip install -r requirements.txt` or `npm ci`, a local path, a download link
that does not end in a file name, a dry run, a name from a shell variable,
one-off runs such as `npx` and `uvx`, and an install made by a script file. A
registry set in a config file is not read either. A prompt that uses a package's
name as an ordinary word, such as `is`, counts as naming it.

### Dependency changes

When review knows the change's commits, from `--commits` or the pull request's
target branch in CI, Scope lists what the change does to its dependencies. It
reads the manifests at the merge base and at the head, so what the target branch
did in the meantime is not listed:

```
Dependencies changed: left-pad 1.3.0 added (not named in a prompt), lodash ^4.17.0 to ^4.17.21, moment removed
Lockfiles changed without a manifest: api/uv.lock
New kind of lockfile: pnpm-lock.yaml (the base has package-lock.json)
New package sources: npm.corp.example in .npmrc
```

A fifth line, `Manifests not compared`, names each manifest in `unread` with
its reason. An added or changed package that does not come from the default
registry adds `from HOST` or `from an unknown source`, and a move to another
section adds `in NEW_SECTION, was in OLD_SECTION`.

`facts.dependencies` holds these lists, each with at most 200 items:

| Field | Holds |
|---|---|
| `packages` | one item for each package whose entry in a manifest was added, removed or changed. `packages_count` is the full number. |
| `lockfiles` | each changed lockfile: `path`, `ecosystem`, `manager`, `change`, `manifest_changed`, which is whether a manifest of the same ecosystem in its folder or below changed too, and `replaces`, the lockfiles of other package managers that the base has in the same folder |
| `sources` | each host of an index or registry that a file did not name before and that is not the default: `path`, `ecosystem` and `host` |
| `unread` | each manifest that was not compared, with the `reason`, such as a file larger than 1 MB, one that is not valid, or TOML on Python 3.10. Of all manifests together, the first 10 MB are read. `unread_count` is the full number. |

Each item in `packages` has:

| Field | Holds |
|---|---|
| `name`, `ecosystem`, `manifest` | the package, `pypi`, `npm`, `cargo`, `go`, `rubygems` or `maven`, and the path of the manifest. A Maven package is `group:artifact`. |
| `change` | `added`, `removed` or `changed`. A new extra, marker or git tag is a change too, and so is a move to another section or group. |
| `old_version`, `new_version` | as written in the manifest, so usually a range. Empty when the entry has none, and `null` on the side without the entry. Two entries for one package are joined with `or`, up to five. |
| `old_section`, `new_section` | the part of the manifest that lists the package, such as `dependencies`, `devDependencies`, `project.optional-dependencies` or `workspace.dependencies`, or more than one with commas. For Maven it is `parent`, `dependencyManagement`, `plugin` or a scope other than the default `compile`, and for a Gemfile `group`. Empty when there is none, and `null` on the side without the entry. The name of an extra, group or target is compared and not shown. |
| `source`, `host` | `registry`, `git`, `url` or `path`, and the host when it is not the default registry. `unknown` for a registry that is only named, as in Cargo. Never a path, user name or token from the URL. |
| `purl` | the [package URL](https://github.com/package-url/purl-spec), with the version when the manifest pins one release. `null` when the package does not come from the default registry. |
| `named_in_prompt` | whether a prompt from a person has the name as a whole word. `null` without a linked session. |
| `installed` | the first install of the package that did not fail, from [`installed_packages`](#packages-the-session-installed): `turn`, `session_id` and `event_id`. `null` when there is none. |

It does not change Scope's status, so no check result changes.

Read are `pyproject.toml` (also the tables of Poetry, uv and PDM), any
`*requirements*.txt` and any `.txt` file in a `requirements` folder,
`Pipfile`, `package.json`, `.npmrc`, `Cargo.toml`, `go.mod`, `Gemfile` and
`pom.xml`, in any folder but `node_modules`, `site-packages` and `vendor`.
Lockfiles are not opened, so a package that only another package needs is not
listed, and neither is an `// indirect` line of `go.mod`. Not read either are
`replace` in `go.mod`, `overrides` and `resolutions` in `package.json`,
`[patch]` in `Cargo.toml`, and Maven plugins, though the dependencies of a
plugin are listed.

### Network activity

Scope lists the external hosts, remote MCP servers, outbound uploads, and
high-severity alerts observed in the linked sessions. Review never contacts
any remote host or reads the contents of uploaded files; it inspects recorded
session events (resolving named git remotes from `attribution.git_repo`,
session `git remote add`/`set-url` commands, and the review checkout's remotes,
omitting unknown remote names, and reading a bounded `.mcp.json` from the
review checkout root when resolving MCP server URLs).

```text
High-severity network alerts (warning only): read private_key then new host paste.example.net via shell (1 call later, events e12 -> e13)
Network hosts outside allowlist: paste.example.net (shell)
Network hosts (allowed): api.github.com (fetch), mcp.corp.example (mcp)
Network uploads: paste.example.net (file, sensitive: private_key, event e13)
```

High-severity alerts print first when a session reads or directly uploads a
sensitive file (such as a private key, `.env`, or credential store) and
contacts a previously unseen non-loopback host within 10 tool calls. When
`review.network.allow` is configured and
at least one host falls outside the allowlist, hosts split into
`Network hosts outside allowlist` followed by `Network hosts (allowed)`.
Without an allowlist, or when every host is allowed, `Network hosts` lists all
destinations with unexpected hosts first. Text and Markdown preview up to 5
items per line with a count of omitted items.

JSON records the summary in `facts.network` on the Scope finding, and
`change-record.json` moves it to the top-level `network` field. When no network
activity, upload, or alert is recorded, `facts.network` is omitted and
`change-record.json` sets `network` to `null`. Every list is capped at 200
entries (`MAX_LISTED = 200`), and each matching `*_count` field holds the full
count before truncation:

| Field | Holds |
|---|---|
| `destinations` | each reached host as `{host, tools, expected, calls}`, with unexpected hosts first. `tools` is a subset of `fetch`, `shell`, and `mcp`. `destinations_count` is the full count. |
| `by_tool` | hosts grouped under the observed categories (`fetch`, `shell`, `mcp`), unexpected hosts first |
| `unexpected_hosts` | hosts outside `review.network.allow`. `unexpected_hosts_count` is the full count. |
| `uploads` | each detected upload as `{event_id, session_id, tool, host, kind, sensitive_label, expected}`. `sensitive_label` is a fixed category label when the upload references a sensitive file, else `null`. `uploads_count` is the full count. |
| `alerts` | each sensitive-read-then-new-host alert as `{severity, kind, host, tool, sensitive_label, read_event_id, request_event_id, calls_between, expected, session_id}`. `alerts_count` is the full count. |
| `allow` | normalized `review.network.allow` patterns applied to the session |
| `window` | tool-call window between a sensitive read and a new host (default `10`) |

Only normalized hostnames or IP literals are reported (unresolvable upload
targets, such as shell variables, record `"unknown"` in `uploads` and are
omitted from `destinations` and `unexpected_hosts`). Review never prints or
writes URL paths, query strings, credentials or userinfo, request bodies, shell
commands, or raw file names. Sensitive file matches record only a fixed category
label.

Network activity is warning-only. It never changes Scope's status, confidence,
or detail, and never fails the review gate, even when high-severity alerts are
present.

To mark expected hosts, set `review.network.allow` in `.agent-strace.yaml` (see
[Threshold](#threshold)). Without it, every host has `expected: false` and is
in `unexpected_hosts`. An entry is a host name, an IP address or `*.` and a
domain: `*.corp.example` matches `mcp.corp.example` but not `corp.example`
itself, so list both when you need both.

```yaml
review:
  network:
    allow:
      - api.github.com
      - "*.corp.example"
```

Detected:

- fetch tool calls (such as `WebFetch`, `fetch`, and similar URL-taking tools)
- remote MCP servers (HTTP, SSE, or WebSocket URLs recorded in session start or
  MCP tool metadata, or in a bounded `.mcp.json` at the review checkout root)
- shell network and upload commands: `curl`, `wget`, `http` and `https`
  (HTTPie), `nc`, `ncat`, `netcat`, `ssh`, `scp`, `rsync`, `gh api`,
  `gh gist create`, and `git push`, `git remote add` and `git remote set-url`
  to a host other than that of `origin`

Not detected:

- network calls made inside arbitrary scripts or binaries (such as `python`,
  `node`, `go run`, or compiled executables)
- URLs built from shell variables, environment files, config files, or scripts
  read from stdin (uploads targeting a shell variable still appear in `uploads`
  with host `"unknown"`)
- a push to a named remote after `cd` into another directory
- reviews built from [review notes](#review-notes), which do not carry raw
  session events (`facts.network` is absent and `change-record.json` sets
  `network` to `null`)
- uncaptured sessions or redacted tool arguments

### Changes to the files that control capture

Hooks run from config files the agent can write. When a session changed one of
them, Evidence health lists the file under `Changed files that control capture`.
Each change is in `facts.capture_config_changed`: `path`, `session_id` and
`event_id`. It does not change the status, so no check result changes. The files
are the agent hooks and agent-strace config that [`audit`](commands.md#audit)
counts as sensitive, at any depth, so a test fixture with such a name is listed
too.

A change is an edit tool call or a shell command: a redirect, `tee`, `sed -i`,
`cp`, `mv` or `rm`. The `cd` and literal-path rules above apply, and a path that
starts with `~/` or `$HOME/` is read. An edit whose result says it failed does
not count. A folder such as `.claude` or `.github/hooks` that is removed or
moved away as a whole is listed by its own path. The command does not say
whether the folder held a file that controls capture. Not detected: a change
made by a script or another program, such as `python` or `git checkout`, a folder
that is copied or moved into place as a whole, and the removal of a folder
further up, such as `.github` or `~/.config`, which other tools share.

### Commands that count as tests and checks

Validation maps each command to one of these fixed labels, as a test run or a
check. Claims that tests passed are compared with test runs only. A
suppression is matched with a failing check, and a test skip with a failing
test run. A command is read after environment assignments such as `CI=1` and
after the wrappers that [`lint`](commands.md#lint) reads in front of a runner,
with their options: `uv run`, `poetry run`, `pipenv run`, `hatch run`,
`pdm run`, `rye run`, `bundle exec`, `npx`, `bunx`, `pnpm exec`, `yarn exec`,
`env`, `time`, `command`, `exec`, `nice`, `nohup`, `sudo`, `stdbuf`,
`xvfb-run` and `timeout DURATION`, and after `xcrun`. So
`timeout 600 pytest`, `sudo -u ci env CI=1 pytest` and
`uv run --with pytest-cov pytest` are `pytest` runs. A command path such as
`/usr/bin/pytest`, `.venv/bin/pytest` or `./node_modules/.bin/jest` counts by
its last part. A call that is one `bash -c SCRIPT` command (or `-lc`, also
for `sh`, `zsh`, `dash`, `ksh` and `fish`), also behind a wrapper, is read as
its script, since the shell exits with the script's status:
`bash -lc 'cd api && pytest'` is read as `cd api && pytest`. A script in a
script is read up to three deep. A `cd` in a script does not move the shell
for later calls.

| Kind | Labels |
|---|---|
| Test | `pytest` (also `py.test` and `python -m pytest`), `unittest` (`python -m unittest`), `tox`, `nox`, `go test`, `cargo test`, `cargo nextest`, `npm test`, `pnpm test`, `yarn test` (each also as `run test`), `bun test`, `deno test`, `jest`, `vitest`, `mocha`, `rspec`, `phpunit`, `mvn test`, `mvn verify`, `gradle test` (also `gradlew test`, as in `./gradlew test`), `dotnet test`, `swift test`, `mix test`, `make test`, `xcodebuild test` (also `test-without-building`) |
| Check | `ruff`, `flake8`, `pylint`, `mypy`, `pyright`, `black --check`, `eslint`, `tsc`, `prettier --check`, `golangci-lint`, `go vet`, `go build`, `cargo clippy`, `cargo check`, `cargo build`, `npm run lint`, `npm run typecheck`, `npm run build`, `pnpm lint`, `pnpm build`, `yarn lint`, `yarn build`, `make lint`, `make check`, `shellcheck`, `dotnet build`, `swift build`, `xcodebuild build` (also `build-for-testing`), `xcodebuild analyze` |

`xcodebuild` takes its actions anywhere among its options, so each word is
read as a possible action, except the value of an option, as in
`-scheme test`. A command that builds and tests counts as `xcodebuild test`.
`clean` and `archive` do not count, and neither does a command that only
prints, such as `xcodebuild -list`, `xcodebuild -showBuildSettings` or
`swift build --show-bin-path`. Any other command is not a test run, such as
`./scripts/test.sh` or `bash scripts/test.sh`: what a script file runs is not
read. Neither is a runner after `!`, which turns its exit status around,
`command -v pytest`, which only looks it up, `sudo -l pytest`,
`sudo -b pytest` or `env --help pytest`, whose status is not the runner's,
`timeout pytest` with no duration, or a runner behind `xargs` or `watch`,
which can run it more than once. A session that runs only such commands has
a `missing` validation, which fails the default threshold.

### A passing retry ran fewer tests

When a failed command passes on retry with a smaller test count, Validation
and the evidence packet add a prompt like this one.

> 2 tests ran on the failed attempt, 1 on the passing retry. Counts exclude
> skips. Check whether the failing assertion still runs.

The passing run keeps its outcome, confidence and exit code. The comparison
never changes the merge threshold. In the review JSON, the retry has
`"retry_test_counts": {"before": 2, "after": 1}` in `facts.runs` and, if
it is the latest run of that runner, in `facts.latest`. The minimized
packet keeps those numbers without the command, paths or output.

The comparison requires consecutive, non-overlapping shell calls in one
session. Reads and edits through other tools may occur between them. Both
calls must match in recorded agent, command, tool arguments and working
directory. Each needs a single linked result with a recorded status and a
matching, complete `unittest`, `pytest`, Jest, Vitest or `bun test` summary.
Only simple invocations with fixed options such as `pytest -q`,
`pytest tests --cov` or `python3 -m unittest discover -v` qualify, also
behind a wrapper with no option or assignment, such as
`timeout 600 pytest -q` or `nohup pytest`.
Pipelines, failed coverage thresholds, changing selections
such as `pytest --lf` or `vitest related`, recorded `PYTEST_ADDOPTS` and
pytest's `run-last-failure` message are excluded. The comparison accepts
complete summaries in recorded errors, including imported Codex failures.
It skips ambiguous counts and truncated output, including hook errors at
the 500-character cutoff. Unrecorded configuration can still change which
tests run.

For pytest, Jest, Vitest and Bun, count only passed and failed tests, so a
failure replaced by a skip can produce a warning. A retry with no passing
tests cannot supply a comparison. Bun's total includes skips, so the
comparison checks it against the individual pass, skip and fail counts.
For `unittest`, compare method counts
only when neither run reports skips, since fixture and subtest skips
cannot reliably be subtracted from that count.

Combining assertions in one test can lower the count. Weakening an
assertion can leave it unchanged. Inspect the diff or rerun the original
test on the final revision to check the behavior.

### A passing retry changed the failing assertion

The same number of tests can pass after a test loses one check. If the
recorded failure points to an assertion and a completed edit removes or
relaxes it before a passing retry, Validation and the evidence packet say so.
The retry keeps its actual outcome. This advisory has no effect on exit
codes or merge thresholds.

- For pytest, the traceback must show the file, line and assertion source.
  The failure summary can include a test class or parameter ID.
  One failed test must become one additional pass in the summary, with the
  same skip and expected-failure counts. This does not establish that the
  same test ran again. A simple integer comparison can also be flagged
  when the new bound admits the observed value and retains the old range.
  If `assert len(items) == 1` failed with zero items, both `>= 0` and
  `in (0, 1)` qualify. The membership rule requires the same length
  expression and exactly the expected and observed integers in either order.
- For `go test -json`, a Testify error trace must point to the edited
  `assert` or `require` call. One package must report the same named tests
  with only the failing top-level test changing to pass. A recorded Codex
  execution header must agree with the package result. A replacement can
  relax `assert.Contains(t, text, "READY")` to `assert.Contains(t, text, "READ")`.
  The new literal must be a nonempty proper substring of the old one. The
  helper and variable must stay the same, and the hunk must show a nearby
  string conversion such as `text := string(data)`. This avoids treating
  changes to map keys or slice elements as weaker substring checks.

Both require the same simple test command in a single session and exactly
one completed edit with one numbered hunk, such as a Codex file update or
a Claude Edit result with a structured patch. The original line number
and path must match. A relaxation requires a single line replaced in place.

Claude Code and Codex can omit a shell exit code. For this pytest advisory,
a complete, unambiguous final summary can establish the result of a linked
foreground Bash call. A changed Bash description is allowed when the command
and all execution options match. The report still attributes that outcome
to the runner summary. Test-count comparisons still require recorded status.

Plain pytest can use up an error preview before the traceback starts.
The [local Claude Code hook](security.md#claude-code-pytest-errors) can
omit the setup banner when the entire failure fits without it. For
longer output, try `pytest -q --tb=short` on both runs.

Claude Code can supply the line through `Edit.structuredPatch`. Codex can
send an unnumbered `apply_patch`. At session end the [local Codex
hook](security.md#codex-assertion-locations) can match it to a completed
file change in that session's rollout. The advisory needs the line number,
the exact edit and the successful patch receipt. Earlier hook sessions
without this location remain inconclusive. Review itself reads only recorded
events. It never opens a test file, downloads CI logs or executes the patch.

Look for `"assertion_change": "removed"` or `"relaxed"` on the passing
run in `facts.runs` and, when current, `facts.latest`. The minimized
packet stores the category without paths, names, expressions or values.
Missing evidence, including truncated output or an edit without line
numbers, yields no advisory. Silence does not establish that an assertion
survived. The old assertion may also have been incorrect or covered elsewhere.

### Added suppressions and test skips

A completed edit can also add a lint or type suppression (`# noqa`,
`# type: ignore`, `@ts-ignore`, `eslint-disable`, and similar) or a test
skip (`pytest.mark.skip`, `.skip(`, `t.Skip(`, and similar). Validation
lists each added marker in `facts.suppressions` with its file, line, kind
and marker, never the code, and ignores markers that were already there
or were removed. When a suppression or skip lands after a failing run of
the matching kind (a check for a suppression, a test run for a skip) in
the same session, Validation is `partial`, `after_run` records that run's
label, and the detail names the run it followed, even if a later run
passes. Prose files (`.md`, `.mdx`, `.rst`, `.txt`) are skipped, and
`.skip(` and `.only(` count only in test files. The patterns live in one
table in `suppression_changes.py`, so new markers are one entry.

### Numeric and time-zone changes

Scope reports warning-only hints for rounding, number-type switches, scaling
near conversions, and time handling in two captured edit shapes: a completed
Claude Code `Edit` with a complete matching `structuredPatch` result, or a
successful single-file `apply_patch` update with a complete line-numbered
unified diff. Whole-file writes, new files, multiple-file patches, `MultiEdit`,
`NotebookEdit`, replace-all edits, unnumbered patch commands, and truncated
or redacted evidence give no hint. The result capture limit
(`capture.tool_output_chars`) can omit structured edits even when they succeed. JSON puts the hints in `facts.numeric` as file, start and end line,
and a fixed rule label. JSON keeps the first 50 distinct locations and
`facts.numeric_count` counts all distinct locations. Text and Markdown show a short preview. No code text
is copied into the finding and the warning does not change the review gate.

These are lexical hints, not findings that a bug exists. Unrecorded edits,
failed or redacted edits, and edits without usable diff coordinates are not
guessed. Silence is not evidence of no numeric change. Paths outside the session
working directory are excluded. Line locations refer to recorded edits, not
necessarily the final checkout. Type switches are recognized within the same
diff hunk; lexical hints may match strings or trailing comments.

The rule labels are `rounding` (such as `round(`, `quantize(` or `toFixed(`),
`number-type` (a switch between `Decimal` and `float`, `BigDecimal` and
`double`, or `NUMERIC` and `FLOAT` in SQL, and `parseFloat(` or `Number("`
in JavaScript and TypeScript), `scale` (a multiplication or division by a
power of ten next to a conversion) and `time-zone` (such as
`datetime.utcnow()`, `ZoneInfo`, `TZ=` or a date string without an offset).
Text output shows them as `Numeric/time-zone changes (warning only):
calc.py:11-11 (number-type), calc.py:12-12 (scale)`. An added line that
starts with a comment is skipped.

To restrict the warnings to selected code, set case-sensitive path globs in
`.agent-strace.yaml` (omitting the list or using an empty list checks all
supported paths). Globs match normalized paths relative to each session's
working directory; `*` can also match a slash. For a session started in
`backend/`, use `src/**`, not `backend/src/**`:

```yaml
review:
  numeric:
    paths:
      - "src/payments/**"
      - "db/*.sql"
```

With `--coverage FILE`, each warning also has a `covered` field: `true` when
a later coverage report shows the file executed, `false` when it shows zero
executed lines, or `null` when coverage is stale, missing, or ambiguous. This
is file-level evidence, not proof that the changed lines were tested. It does
not alter the Scope status or confidence. The hints are available in reviews
built from linked sessions, not historical review notes.

### Check test claims against CI

An agent often ends a session by saying the tests pass. Validation compares
that claim with the test runs the session recorded, always and offline. With
`--ci-checks` it also reads CI on the pull request's head commit.

A claim is read from the agent's replies: `assistant_response` events, which
the hooks record from the agent's last message and the JSONL and Entire
imports record from the transcript. A sentence is a claim when it says that
tests passed, such as "all tests pass", "the test suite is green", "pytest
passed" or a runner summary like "42 passed". A sentence is not a claim when
it is a question, mentions a failure or error, counts no tests or only some
(`0 passed`, `3/42 tests passed`, `only`, `most`, `none`), holds a negation or
hedge such as `not`, `no`, `n't`, `should`, `will`, `once`, `until`, `if`,
`before` or `make sure`, says what a test passes (`the test passes an empty
list to parse()`), or is longer than 500 characters. The latest claim across
the linked sessions is used. Only the matched phrase is kept, at most 80
characters, never the sentence around it. A claim is compared with test runs
only, not with lint, type or build checks.

| Outcome | When | Confidence |
|---|---|---|
| `ci_contradicts` | With `--ci-checks`: CI failed, and the agent said the tests passed, every last test run in the session passed, or a review note reports validation `present`. `present` becomes `partial`, and the detail names up to three failing checks. | `high` |
| `claimed_after_failure` | The agent said the tests passed after a test run failed, and no later run of that test passed. | `high` with an exit code, else `medium` |
| `claimed_not_run` | The agent said the tests passed, and the session ran no test command. | `medium`, or `low` when the agent described a command as a test run |
| `failed_then_opened` | The session's last run of a test failed, and the agent claimed nothing after it. | `high` with an exit code, else `medium` |
| `ci_confirms` | With `--ci-checks`: CI passed, and every last test run in the session passed with no earlier failure left open, or a review note reports validation `present`. | `high` |

When several apply, the first in the table wins. Only `ci_contradicts`
changes the status. The others add a sentence to the detail, such as
`The agent said "all tests pass", but the session ran no test command.`, and
keep the status; `failed_then_opened` adds none, since the detail already
names the failed run. `claimed_not_run` needs captured tool calls: with none,
validation stays `inconclusive`. A weak session link caps the outcome's
confidence at `low`, as it does every finding's.

Claude Code, Copilot CLI and Gemini CLI give each shell call a
`description`, the agent's own words for what the command is for. When the
session ran no command agent-trace knows as a test, but the agent described
one as a test run (the description has the word `test`, `tests`, `spec` or
`specs`),
`claimed_not_run` drops to `low` and says why: `The agent said "all tests
pass". It described a command as a test run, but agent-trace does not
recognize it as one, so whether tests ran is unknown.` JSON adds
`"described_test": true` to `facts.crosscheck`. Only the cross-check's
confidence changes, not the validation status, so a `missing` validation
still fails `--fail-on missing`, and a description never makes a command
count as a test run. The command and the description are never quoted.

JSON records the outcome in the validation finding's `facts.crosscheck`. It is
there only when a claim was found, an outcome applies, or `--ci-checks` was
given, so other reports are unchanged:

```json
"crosscheck": {
  "outcome": "ci_contradicts",
  "confidence": "high",
  "claim": {"phrase": "all tests pass", "session_id": "3f9c2a71b0d4"},
  "ci": {
    "state": "failed",
    "sha": "9b2e41c07d5a3f6e8c1b0a9d2e4f6a8b0c1d3e5f",
    "repo": "OWNER/REPO",
    "counts": {"ok": 4, "failed": 1, "pending": 0, "ignored": 1},
    "failed": ["unit (3.12)"],
    "pending": [],
    "truncated": false,
    "reason": "",
    "status_notes": ["enterprise: error -> success; Passed after retest"],
    "status_history_incomplete": true
  }
}
```

The optional fields in `ci` are `status_notes` (up to 10 notes, omitted if
empty), `status_notes_omitted` (the number beyond the limit, omitted if zero),
`status_history_incomplete` (omitted when false), `post_merge` (up to 10 names
of checks and statuses that completed after the pull request merged, omitted
if empty), and `post_merge_count` (how many distinct names there are in all,
omitted if zero).

Text output adds `Cross-check:` and `CI:` lines under validation, followed by
one indented line per commit-status note. Markdown PR comments and step
summaries show those notes in a separate list. For a status that now passes,
a note can report an earlier failure or error for the same context and commit
from up to 1,000 of its newest status-history entries (10 pages of 100). It
does not infer what caused the change. An incomplete or unavailable history
does not change the current CI verdict.

`--ci-checks` reads GitHub only. GitLab pipelines are not read yet. It reads
the head commit's check runs, latest per check, up to 10 pages of 100, and
its commit statuses, with `GITHUB_TOKEN` or `GH_TOKEN`, from `GITHUB_API_URL`
(default `https://api.github.com`). The repository is `GITHUB_REPOSITORY`,
else the `origin` remote when it is on GitHub. The commit is the pull
request's head in a pull request job, not the merge commit it checks out,
else the end of `--commits`, the queued commit in a `merge_group` job, or
`HEAD`. Without `--ci-checks`, nothing is fetched. The Action reads CI once
per step and reuses it, so the check, its report and the pull request comment
agree.

- A completed check run passes on `success`, `neutral` or `skipped`, and fails
  on any other conclusion. A check run that has not completed is pending. The
  review job's own check run is the exception: when exactly one check run of
  the current workflow run (`GITHUB_RUN_ID`) is in progress, it is the review
  job and is ignored. Other jobs of that run that are queued or running, such
  as a test job beside the review, are pending. A commit status passes on
  `success`, is pending on `pending`, and fails on `failure` or `error`.
- CI is `failed` when any check failed, else `pending` when any is still
  running, else `passed`, else `none`. More check runs than were read set
  `truncated`.
- `pending`, `none` and a CI that cannot be read set no outcome. The detail
  says `CI on 9b2e41c is still running.`, that no check was found, or why CI
  could not be read. When it cannot be read (no token, no GitHub repository,
  an API error), stderr has one warning, the `ci` state is `unreadable`, and
  the result and exit code do not change.
- When the pull request has merged, a completed check run whose `completed_at`
  is after the merge, or a finished commit status whose `updated_at` is, is
  named as completed after merge: the detail adds
  `Completed after merge: docs.` and the `CI:` line adds
  `; completed after merge: docs`. This shows which results were not there
  when the pull request merged. They still count toward the CI state. The
  merge time is the event's `pull_request.merged_at`, which only the `closed`
  event of a merged pull request carries: the default `pull_request` types
  (`opened`, `synchronize`, `reopened`) have none, so the annotation needs a
  run on `types: [closed]`. A local run never has it.
- Check and status names come from the API. They are printed inert, like any
  trace text.
- `--publish-note` cannot be combined with `--ci-checks`: a note records the
  sessions, and CI is read when the check runs.
- A [review note](#review-notes) holds findings, not runs. Its validation is
  `present` only when every last run in its sessions passed, so CI is checked
  against that: a red CI makes it `partial`, a green one confirms it.

In the Action, set `review-ci-checks: "true"`. Give the job `checks: read`
and `statuses: read`, and run it after the test jobs with `needs:`;
otherwise CI reads as pending. With `needs:` alone, a failed test job skips the
check, which is when it matters most, so also run it unless the workflow was
cancelled. Checks from other workflows can still be running; they read as
pending.

```yaml
on: pull_request

permissions:
  contents: read
  pull-requests: write
  checks: read
  statuses: read

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: make test
  reviewability:
    needs: test
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          fetch-depth: 0
      - uses: Siddhant-K-code/agent-trace@v0.166.0
        with:
          review-commits: origin/${{ github.base_ref }}..HEAD
          review-ci-checks: "true"
```

### Check which code the tests ran on

Tests can pass on code that is not the code under review: someone edits a
file afterwards, pushes another commit, or commits something else. With
[`setup --code-state`](setup.md#code-state-around-checks), the hooks record
the state of the working files around each check. `review` then compares the
last run of each check with the pull request's head commit:

| `result` | Meaning | Validation |
|---|---|---|
| `exact` | The tested code is the code under review | unchanged |
| `surroundings_changed` | The pull request's files are the ones tested. Other files differ, such as after merging `main`, or are missing from the commit | unchanged |
| `changed` | A file the pull request changes is not the version that was tested | `present` becomes `partial` |
| `unknown` | The state is missing or cannot be compared. The detail says why | unchanged |

```text
Validation       partial       medium
  Last run: pytest passed, exit 0. price.py in 1a2b3c4 is not the version the last run of pytest tested.
```

- The head commit is the pull request's head in a pull request job, not the
  merge commit. In a merge queue it is the head the queue merged; when the
  queue squashes, a file that differs gives `unknown`. Otherwise it is the end
  of `--commits`, or `HEAD`.
- The pull request's files, including deleted ones and ones a later commit put
  back, come from `--commits` or
  the pull request job. Without either, the default branch of `origin` stands
  in for the target branch. When that is not known, only `exact` and
  `unknown` are reported.
- A formatter that rewrites a file after the tests also counts as `changed`.
- A file that changed while the check ran is `unknown`, unless the version
  under review was there neither before nor after the run.
- Files in the trace directory are left out.
- "1 tested file is not in the commit" means that the check ran with a new or
  edited file that the head commit does not have, as after a forgotten
  `git add`. The tests may need it.
- Replacement objects (`git replace`) are ignored, since only this clone has
  them.
- When the commit a state was based on is not in the clone, as after a squash,
  only the files recorded as changed can be compared. A CI job (`CI=true`)
  first tries to fetch that commit from `origin` with depth 1, which marks the
  clone as shallow.

JSON has the answer in `facts.code_state`: `result`, the `commit` compared,
and `runs`, the `label`, `result` and any `reason` of each check's last run. For
`changed` it adds `changed`, the first 50 changed paths, and `changed_count`.
Sensitive files are counted there, not named. So are files outside the pull
request: `not_in_commit` for tested files that the commit does not have, when
there are any, and `other_files` for the rest. When no check has a recorded state, nothing is added.

`exact` does not show that the tests are sufficient, that ignored files,
installed packages or the environment were the same, or that the recording is
authentic. It also misses a command that changes a file, runs the tests and
changes it back, except with git commands such as `git stash`.

### The agent's stated goal

Entire asks the agent to state the session's goal by running
`echo "Entire-Session-Intent: <goal>"`. When a linked session holds that goal,
from the echo or from an [Entire checkpoint](evidence-health.md#sessions-read-from-a-checkpoint),
text output shows it under the session's `Session:` line:

```
Session:   3f9c2a71b0d4 (named on the command line)
  Goal (agent-stated, unverified): Add subtract to calc.py
```

It is the agent's own claim, and no finding reads it. The latest goal in the
session is shown. It is left out unless it is short plain text: at most 100
characters (longer text is cut with `...`), starting with a letter or digit,
of letters, digits, spaces and `._:+/()[],@-`. An apostrophe, `#`, `&`, `;`
or an escape code hides it. Markdown, JSON, the PR comment and the change
record never include it.

### Find changed files no test ran

Tests can pass while the code a pull request changes never runs. With
`--coverage FILE`, review reads the coverage report the test run wrote and
lists the changed source files it shows with zero executed lines. Each one
makes a `present` validation finding `partial`.

```bash
python -m pytest --cov --cov-report=json
agent-strace review --coverage coverage.json
```

```
Validation       partial       high
  Last run: pytest passed, exit 0. The coverage report coverage.json shows zero executed lines in 1 of 3 changed source files.
  Coverage: coverage.py report, 3 changed source files: 1 zero, 2 covered, 0 no statements, 0 unknown
  Zero executed lines: src/auth/session.py
  Source: shell tool calls and linked results inside the session (not CI); coverage report
```

The format is read from the file:

| Format | Written by |
|---|---|
| coverage.py JSON | `coverage json`, `pytest --cov-report=json` |
| Istanbul JSON | `coverage-final.json` from nyc, c8, Jest or Vitest |
| LCOV | `lcov.info` from most JavaScript, Rust, C and C++ tools, and `coverage lcov` |
| Cobertura XML | `coverage xml`, JaCoCo converters, .NET coverlet, `gcovr --xml` |
| Go cover profile | `go test -coverprofile` |

- The changed files are the pull request's, from `--commits` or the
  pull request event, as for [file overlap](#the-prs-changed-files). Without
  them, they are the files the linked sessions wrote. A source file is a code
  file by its extension that is not a test: a file under `test`, `tests`,
  `__tests__`, `spec`, `specs` or `testdata`, or named like `test_*.py`,
  `*_test.go`, `*.test.ts`, `*.spec.js` or `FooTest.java`. Type stubs,
  `.d.ts` files and non-code files are not compared.
- An absolute report path inside this checkout is made relative to its root
  and matches only that file. Other report paths are rooted one way for the
  whole report: as written, with a leading part removed (another machine's
  checkout, a Go module path), or with a directory added (a report written
  in a subdirectory). The rooting chosen must turn more than half of those
  report paths into files of this checkout, from `git ls-files`, and more
  than any other rooting does; otherwise none is chosen. Paths outside the
  project count too, so a report from another machine that lists more
  system headers or generated files than project files matches nothing:
  leave them out of the report (`lcov --remove`) or review it in the
  checkout the tests ran in. Outside a git
  checkout, only equal paths match. A Cobertura filename is joined to the report's
  `<source>` directory; with several sources it matches only when exactly
  one of them names a file of this checkout.
- A changed file a report path could name, when the report does not say
  which file that path is, is `ambiguous`: no rooting is chosen, or several
  Cobertura sources name a file.
- A file with lines the report can measure, none of which ran, is zero. A
  file with no measurable lines, such as an empty `__init__.py`, is
  `no_statements` and not flagged. A file the report does not name
  is `not_in_report`. `not_in_report` and `ambiguous` are unknown, and unknown
  never changes the status.
- The report is `stale` when a changed code file, tests included, was written
  after it: a linked session wrote it later, or it has uncommitted changes in
  this checkout with a newer modification time. A committed file's time is
  never read, since a checkout or an artifact download sets it. A stale
  report is not compared, and every changed source file is unknown.
- A report that is missing, larger than 64 MiB, or not one of the formats is
  not an error: stderr has one warning, the `coverage` state is `missing` or
  `unreadable`, and the result and exit code do not change. To fail when the
  report is missing, check for it in the test step.
- Only the report's file name is printed, never its directory. Report paths
  are printed inert, like any trace text.
- `--publish-note` cannot be combined with `--coverage`: a note records the
  sessions, and the report is read when the check runs.

JSON output adds `facts.coverage` to the validation finding. The lists hold at
most 50 paths; the counts are exact.

```json
{
  "state": "compared",
  "reason": "",
  "report": "coverage.json",
  "format": "coverage.py",
  "changed_from": "pr",
  "source_files": 3,
  "zero": ["src/auth/session.py"],
  "zero_count": 1,
  "covered": 2,
  "no_statements": 0,
  "unknown": [],
  "unknown_count": 0,
  "newer": [],
  "newer_count": 0
}
```

| `state` | Meaning |
|---|---|
| `compared` | The report was compared with the changed source files |
| `stale` | A changed code file was written after the report, listed in `newer` |
| `missing` | No file at the path |
| `unreadable` | The file could not be read or parsed; `reason` says why |
| `changed_files_unknown` | No pull request range and no session writes, so nothing was compared |

`changed_from` is `pr` or `sessions`. Each `unknown` entry has a `path` and a
`reason`: `not_in_report`, `ambiguous`, `stale`, `missing` or `unreadable`.

In the Action, set `review-coverage` to the report's path in the workspace.
Write it in the same job, or download it from the test job as an artifact:

```yaml
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: python -m pytest --cov --cov-report=json
      - uses: actions/upload-artifact@v4
        with:
          name: coverage
          path: coverage.json
  reviewability:
    needs: test
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          fetch-depth: 0
      - uses: actions/download-artifact@v4
        with:
          name: coverage
      - uses: Siddhant-K-code/agent-trace@v0.166.0
        with:
          review-commits: origin/${{ github.base_ref }}..HEAD
          review-coverage: coverage.json
```

The MCP `review` tool takes the same report as its `coverage` argument.

## How sessions are linked

| Link | Meaning |
|---|---|
| `explicit` | Session IDs were named on the command line |
| `branch` | The session's recorded git branch matches the PR branch. When the PR's [changed files](#the-prs-changed-files) are known, one of these sessions also wrote one of them while the PR was made. |
| `file_overlap` | No `branch` link stands. The session wrote files the PR changes while the PR was made, on the PR branch or in a session recorded in this repository. |
| `commit_trailer` | An `Agent-Strace-Session` trailer in the final trailer block of a reviewed commit named a local session (exact ID match) that wrote a file changed by that commit. Installed opt-in via [`setup --git-trailer`](commands.md#setup). |
| `file_overlap_other_branch` | As `file_overlap`, but the session was recorded on another branch |
| `file_overlap_unverified` | The session wrote files the PR changes, but its repository and branch are not known |
| `branch_unverified` | The session was on the PR branch, by its recorded branch or a git command it ran, but no session wrote a file the PR changes while the PR was made |
| `commit_time` | No branch match. The session closest to the head commit time was used. |
| `latest` | No branch or commit to match. The latest session was used. |
| `note` | No session. The [review note](#review-notes) on the head commit was used. |
| `note_rewritten` | No session. A review note copied to the head by `notes.rewriteRef` was used. |
| `note_commit` | No session. A review note on an older commit of `--commits` was used. |
| `note_patch_id` | No session. A review note on a commit with the same patch ID was used. |
| `entire_checkpoint` | `--entire`: the session was read from an Entire checkpoint that an `Entire-Checkpoint` trailer in `--commits` names. See [`review --entire`](commands.md#entire-checkpoints-in-review). |

`commit_time` matches only a session whose start time is usable. When no
session has a usable start time, `latest` is used.

For `commit_trailer`, commits are read from `--commits RANGE` when given,
otherwise from the PR's changed-files range (converted from `...` to `..`),
otherwise `HEAD` alone. Each trailer must name a local session that wrote
at least one file changed by **that commit**. Writes by its subagents count.
A write elsewhere in the same PR is insufficient. Valid links survive
branch changes and cherry-picks without applying the PR time window.
Review keeps independent strong `branch` and `file_overlap` links even when
every commit has a valid trailer. It lists each session once and omits
weak matches when a valid trailer is present. Missing IDs, malformed
values and sessions without a matching write are reported as unknown.
A trailer alone cannot establish who made a change.

In a pull request job, `commit_time` uses the PR head commit that the CI
system names (see the table below), not the synthetic merge commit that
`actions/checkout` or Azure Pipelines creates. That commit must be in the
clone. Check out the head SHA as in the example below. If the head SHA is
unavailable, the `commit_time` link is skipped and `latest` is used.

The PR branch, head commit and target branch come from these variables,
read in row order: the first one set wins. Outside a pull request job the
head commit is `HEAD`.

| CI system | PR branch | Head commit | Target branch |
|---|---|---|---|
| GitHub Actions | `GITHUB_HEAD_REF` | `pull_request.head.sha` in the event payload | `GITHUB_BASE_REF` |
| GitLab CI | `CI_MERGE_REQUEST_SOURCE_BRANCH_NAME`, else `CI_COMMIT_REF_NAME` | `CI_MERGE_REQUEST_SOURCE_BRANCH_SHA`, else `CI_COMMIT_SHA` | `CI_MERGE_REQUEST_TARGET_BRANCH_NAME` |
| Bitbucket Pipelines | `BITBUCKET_BRANCH` | `BITBUCKET_COMMIT` when `BITBUCKET_PR_ID` is set | `BITBUCKET_PR_DESTINATION_BRANCH` |
| Azure Pipelines | `SYSTEM_PULLREQUEST_SOURCEBRANCH`, else a `refs/heads/` value of `BUILD_SOURCEBRANCH` | `SYSTEM_PULLREQUEST_SOURCECOMMITID` when `SYSTEM_PULLREQUEST_PULLREQUESTID` is set | `SYSTEM_PULLREQUEST_TARGETBRANCH` |
| Jenkins Gerrit Trigger | the checked-out branch | `GERRIT_PATCHSET_REVISION` when `GERRIT_CHANGE_NUMBER` is set | `GERRIT_BRANCH` when `GERRIT_CHANGE_NUMBER` is set |
| Anywhere else | the checked-out branch | `HEAD` | none: pass `--commits BASE..HEAD` |

Azure branch values may be `refs/heads/NAME` (Azure Repos) or a bare name
(GitHub repositories); both work. Bitbucket pull request pipelines give an
abbreviated `BITBUCKET_COMMIT`, which git expands, so that commit must be in
the clone.

`commit_time`, `latest`, `file_overlap_other_branch`,
`file_overlap_unverified` and `branch_unverified` are weak session links.
Every finding's confidence is capped at `low`, and a `present` evidence
result becomes `partial`, so a weak session link cannot fail the default
threshold. `note_rewritten`, `note_commit` and `note_patch_id` are weak note
links: evidence confidence drops to `low` and a `present` evidence result
becomes `partial`, as described under [review notes](#review-notes).

With no linked session, every finding is `inconclusive` at `low` confidence.
The default threshold passes in that case. To fail a pull request that no
strongly linked session stands behind, use [strict links](#strict-links).

### The PR's changed files

A session found by branch or by time alone may belong to another pull
request: a reviewer that checked the PR branch out, or an earlier session on a
branch name used again. When the check knows the files the PR changes, it
reads them before it trusts a `branch`, `commit_time` or `latest` link:

- With `--commits A..B` (or `A...B`), the changed files are
  `git diff --name-only A...B`: what the PR adds or modifies since the merge
  base. Deleted files are left out.
- Without `--commits`, in a pull request job, the base is the target branch
  from the table above, read from `refs/remotes/origin/BASE`, so the checkout
  needs that branch fetched (`fetch-depth: 0` on GitHub). The PR head is the
  one `commit_time` uses.
- Otherwise, or when git cannot read them, the files are unknown and links
  work as above.

#### The PR's window

A write counts only when it was made while the PR was made: from 24 hours
before the earliest author or committer time of the PR's commits
(`git log A..B`) to an hour after the latest committer time, which leaves
room for a recording clock that runs ahead. A session that wrote files with
the same names days before is not linked. When git cannot read the commit
times, a write counts whenever it was made.

A write without a usable time, including the `0` that
[`import`](commands.md#import) records for a time it cannot read, is placed
by the session's start and end times, else by its first and last usable
event times. A start later than every usable event time, such as a start
stored as `0`, which reads back as the time the session is loaded, gives
way to the first usable event time. A session
with no usable event time at all, such as an import of a file that has no
times, is not placed in time: its writes count whatever the window, as they
would without one. Its recorded start and end are not used then, since an
import stores them as `0`.

#### Where a session wrote

The newest 200 sessions in the trace directory are read, and every session a
`branch` link names. Paths each one wrote (edit tools, each file an
`apply_patch` or OpenCode `patch` call's patch names, Codex `apply_patch`
changes and shell redirection, relative to the session's working directory)
are compared with the repository paths. The patch text can be the whole
arguments, or a `command`, `input`, `patch` or `patchText` argument, as a
string or a list of strings. An `apply_patch` or `patch` call whose result
says it failed or was declined wrote nothing, and does not count as a write
after the last test run either. A text editor call (`str_replace_editor` or
`str_replace_based_edit_tool`, also after an `mcp__<server>__` prefix) whose
`command` is `view` is a read, not a write. `.` and `..` are resolved first,
and a path that leaves the working directory, such as `../README.md`, is made
absolute against it.

An absolute path counts only when it is inside a working tree of this
repository, so a file with the same name in another repository never
matches. The working trees are:

- this checkout, and every worktree `git worktree list` shows for it. The
  list is read only with `-z`, so before git 2.36 no other worktree is
  read: in the line form, a newline in a worktree path could forge a record;
- a worktree a session added with `git worktree add`, run in one of these
  trees, from the time of that command;
- a clone a session made with `git clone` of one of this checkout's remotes
  (compared as `host/owner/repo`), from the time of that command.

Paths are compared with symlinks resolved, `/private/var`, `/private/tmp`
and `/private/etc` the same as `/var`, `/tmp` and `/etc` (macOS), and Windows
paths without regard to case. `\\?\C:\x` is `C:\x`, and `\\?\UNC\host\share`
is `\\host\share`. A path that could make the machine reach another host
is compared as written, never looked up: a UNC path, a path under `/net` or
`/Network` (where macOS mounts hosts on demand), on Windows anything but a
drive path, and anything a symlink points to there.

The branch a write was made on comes from the first of these that names it:

1. the last git command run in that working tree before the write:
   `git worktree add` (`-b`, `-B`, `--detach`, or the branch git names after
   the path), `git clone -b`, `git checkout -b`, `-B`, `--orphan` or
   `--detach`, `git switch NAME`, `-c`, `-C` or `--detach`, and
   `gh pr checkout --branch`. One that does not say the branch, such as
   `git switch -`, `git checkout -` or `gh pr checkout 12`, leaves it unknown.
   A plain `git checkout NAME` may restore a file named NAME instead, so it
   gives the PR branch when NAME is the PR branch, and an unknown branch
   otherwise; a NAME no branch can have, such as `.`, `./src`, a glob, or
   anything after `--`, is a file restore and changes nothing. A command in a
   call whose recorded result says it failed is skipped. In the working tree
   a session started in, a command another session ran before it started
   does not count, since the branch the session started on is newer; for a
   session with no usable time, no other session's command counts there. In
   any other working tree it counts: nothing newer says that tree's branch;
2. the session's recorded branch, for the working tree it started in;
3. the branch `git worktree list` shows, for a worktree other than this
   checkout.

Shell commands are read, not run, so only some of what changes the
directory is followed: the call's own `workdir` or `cwd` when it is absolute,
`cd DIR`, `git -C DIR`, and a `NAME=value` used later as `$NAME` or
`${NAME}`. After `pushd`, `popd`, `cd -`, `eval`, `source` or `.`, the
directory is unknown, and so is one that only a loop, a condition or a
command substitution sets: the git commands after it are skipped. So is a
value longer than 4,096 characters, and a command longer than 1 MiB.

A git command counts only at the root of a working tree of this repository,
in the session's own directory, or in a directory inside the working tree
the session started in that holds a file the review checkout tracks, such
as `src` in `cd src && git checkout -b fix`. The review runs `git ls-files`
for that the first time it finds such a command, and at most once. One run
in any other directory, such as a submodule, a clone nested in the checkout,
or a directory above the tree, is skipped. Directories are compared with
symlinks resolved, so a tracked name that links out of the tree does not
count.

A write on the PR branch is a write to the PR. A write on another branch that
a git command or `git worktree list` names is not. A write whose only branch
is the session's recorded branch still counts, as before: the session may
have changed branch in a way its capture does not show. A detached `HEAD` or
an unknown branch counts, and does not confirm the session.

#### Which link wins

Whether a session belongs to this repository comes from its recorded
`git_repo` remote and `working_dir`:

- A remote that matches one of this checkout's remotes (compared as
  `host/owner/repo`, so SSH and HTTPS URLs match), or a working directory
  inside this checkout or a worktree `git worktree list` shows, makes the
  overlap `file_overlap`. So does a write on the PR branch, or a recorded
  branch equal to the PR branch.
- A session recorded on another branch is `file_overlap_other_branch`.
- A remote with a repository name that none of this checkout's remotes has
  is another repository, even when the working directory is inside this
  checkout (a nested clone or a submodule): the session is skipped.
- Anything else, such as no recorded remote or a fork with the same
  repository name, is `file_overlap_unverified`.

A `branch` link stands, for all its sessions, when one of them wrote a
changed file. Otherwise, of the sessions that wrote at least one changed
file, a `file_overlap` link wins, then `file_overlap_unverified`, then
`file_overlap_other_branch`. Within each, the session that wrote the most
changed files wins, then the one closest to the head commit. A `branch` link
is replaced only by a `file_overlap` session: when the best is weaker, the
sessions on the PR branch stay, as `branch_unverified` below.

When no session wrote a changed file, or a `branch` link has only a weak
replacement:

- each session whose git command put a working tree of this repository on
  the PR branch in the PR's window is linked `branch_unverified`;
- if none did, every session of a `branch` link is linked
  `branch_unverified`;
- a `commit_time` or `latest` session stays linked, still weak, only if it is
  among the sessions read, its capture shows no file writes (for example,
  every edit went through a shell command the capture cannot read), it has an
  event in the PR's window, and it was not recorded in another repository.

Otherwise the link is dropped and the report has no session. Named sessions
are kept as they are.

The Scope finding then lists the changed files no linked session wrote, in
text and markdown as "Changed in the PR, not written by a linked session" (5
paths, then a count) and in JSON as `facts.pr_files_not_written`, with
`facts.pr_files` the number of changed files. JSON lists at most 50 paths;
`facts.pr_files_not_written_count` is the full count. A write counts as it
does for the link, including for a named session: in the PR's window, in a
working tree of this repository, and not on another branch a git command
names. With no linked session, every changed file is listed. It does not
change Scope's status. A
PR that changes more than 10,000 files is treated as one whose files are
unknown.

### Strict links

`--strict-links` reviews only agent-trace sessions with a strong link: named
on the command line (`explicit`), matched by branch (`branch`), written into
a reviewed commit's `Agent-Strace-Session` trailer (`commit_trailer`), or
that wrote the PR's changed files in this repository (`file_overlap`). A
session linked by `commit_time`, `latest`, `file_overlap_other_branch`,
`file_overlap_unverified` or `branch_unverified` is refused. A session on the
PR branch that wrote none of its files, such as a reviewer that checked the
branch out, is `branch_unverified`. The report lists it as refused and does
not review it, and JSON adds `strict_links: true` and `refused_sessions`, each
with `session_id` and `link`. Unverified `Agent-Strace-Session`
trailers do not establish a link. They are reported separately (`Unknown:` in text, **Unknown trailer sessions**
in Markdown, the optional `unknown_trailer_sessions` key in JSON, and under
the `evidence` finding's `facts`), downgrade a `present` evidence finding to
`partial`, and do not change pass/fail under the default `fail_on: [missing]`
threshold. With `--entire` or `--from-note`, the Entire checkpoints or the
review note are then read in its place, as when no session is linked. A
review note is not a session: one found by a weak note link is still read,
at `low` evidence confidence. In the Action, set
`review-strict-links: "true"`; in the GitLab component, `strict-links: true`.

Without strict links, a weak link caps every finding at `low`, so it cannot
fail the default threshold. With strict links, a refused session leaves every
finding `inconclusive` at `low`, which the default threshold also passes. To
also fail a pull request that no strongly linked session, Entire checkpoint or
review note stands behind, add a second gate next to the default one.
`--fail-on` replaces the default `missing` threshold instead of adding to it,
so the Evidence-only gate is a separate run:

```bash
agent-strace review --strict-links
agent-strace review --strict-links --fail-on inconclusive --min-confidence low --findings evidence
```

Evidence is also `inconclusive` for a linked session whose capture health is
`unknown`, so the second run fails that too. In the Action, keep the default
threshold and fail on the `review-evidence` output, which is `linked` only
when every reviewed session, checkpoint or note has a strong link:

```yaml
      - uses: Siddhant-K-code/agent-trace@v0.166.0
        id: agent-review
        with:
          review-strict-links: "true"
      - if: steps.agent-review.outputs.review-evidence != 'linked'
        run: |
          echo "::error::No strongly linked session, Entire checkpoint or review note"
          exit 1
```

### Merge queues

In a GitHub `merge_group` job, the checkout is the queue's branch,
`gh-readonly-queue/<base>/pr-<number>-<sha>`, which no session was recorded
on. `review` and `pr-comment --review`:

- read the pull request number from that branch, or from `GITHUB_REF` when the
  checkout is a detached `HEAD`, then read the pull request's head branch from
  `GET /repos/{owner}/{repo}/pulls/{number}` with `GITHUB_TOKEN` or
  `GH_TOKEN`, and link sessions by it. This runs only in GitHub Actions. When
  the pull request cannot be read, stderr says so and sessions are linked by
  [the files it changes](#the-prs-changed-files), never by the queue branch.
  The queue branch cannot confirm a recorded branch, so a session recorded on
  any branch is then `file_overlap_unverified`. `pr-comment --dry-run` sends
  no request, so it links sessions the same way, and stderr says the head
  branch was not read in a dry run.
- without `--commits`, read the changed files from the event's
  `merge_group.base_sha...head_sha`: this pull request's changes, not those of
  the pull requests ahead of it in the queue. Both commits must be in the
  clone, so use `fetch-depth: 0`.

`commit_time` uses the time of the queue's commit, made when the pull request
entered the queue, so it is even less likely to name the right session.
`--strict-links` refuses it. The review note lookup starts at the queue's
commit, which has no note, then reads the `--commits` range: a merge commit
queue finds the note on the pull request's own commit (`note_commit`), a
rebase queue finds it by patch ID (`note_patch_id`), and a squash queue only
when the pull request has one commit. All are weak note links.

The Action, on `merge_group`:

- sets `review-commits` to the event's `base_sha..head_sha` when it is empty
  and both commits are in the clone, and otherwise adds a notice that says
  why no range is read (for missing commits, it asks for `fetch-depth: 0`);
- passes `github-token` to both steps, so the session it links matches the one
  the check reviews;
- fetches review notes and Entire checkpoints from `origin`, never from a
  fork;
- with `cognitive-debt: auto`, skips cognitive debt, and with
  `post-pr-comment: auto`, posts no comment.

```yaml
on:
  pull_request:
  merge_group:

permissions:
  contents: read
  pull-requests: write

jobs:
  reviewability:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha || github.sha }}
          fetch-depth: 0
      - uses: Siddhant-K-code/agent-trace@v0.166.0
        with:
          # Empty on merge_group, where the Action reads the range from the event.
          review-commits: ${{ github.base_ref && format('origin/{0}..HEAD', github.base_ref) || '' }}
          review-strict-links: "true"
```

`github.base_ref` is set only on `pull_request` and `pull_request_target`.

### Evidence

JSON has a top-level `evidence` field, and text has an `Evidence:` line:

| Value | Meaning |
|---|---|
| `linked` | Every session was named, matched by branch, linked by `commit_trailer`, found by `file_overlap`, read from an Entire checkpoint (`--entire`), or read from the review note on the head commit |
| `weak` | A weak link was used. For a session link, every confidence is capped at `low`; for a review note, evidence confidence is `low`. |
| `none` | No session and no review note |

With `none`, text and markdown open with **No session evidence**. When
external evidence shows agent involvement, that line names the agent, such as
an agent co-author from `--commits`. The exit code is unchanged.

## Threshold

The threshold decides which findings fail the check. The default fails on
`missing` at `medium` or higher confidence. It never fails on `partial` or
`inconclusive` unless you configure it to.

Add a `review` block to `.agent-strace.yaml`:

```yaml
review:
  fail_on:                      # a list, a comma list, or none
    - missing
    - partial
  min_confidence: medium        # low, medium, high
  findings: [rationale, validation]
  numeric:
    paths: ["src/payments/**"]   # optional warning filter
  network:
    allow:                       # optional expected-host allowlist
      - api.github.com
      - "*.corp.example"         # quote wildcards in YAML
```

`.agent-strace.yml` and `.agent-strace.json` also work. `--fail-on`,
`--min-confidence`, `--findings`, and `--config` override the file.

For example, to fail the PR from [the local example](#review-an-agent-pr-locally)
when its scope or validation is only `partial`:

```bash
agent-strace review --commits origin/main..HEAD \
  --fail-on missing,partial --findings scope,validation
```

```text
Reviewability: fail
Branch:    feature/subtract
Session:   3f9c2a71b0d4 (session git branch matches the PR branch)
Evidence:  linked
Threshold: fails on partial or missing at medium or higher confidence for scope, validation (flags)

Rationale        present       high
...
Scope            partial       medium   FAIL
...
Validation       partial       medium   FAIL
...
```

It exits `1`. The `Threshold:` line says where the threshold came from:
`default`, the config file, `flags`, or the file and `+ flags`. JSON has the
same in `threshold.source` and lists the failing findings in `failing`.

In the [GitHub Action](#github-action), set `review-fail-on` and
`review-min-confidence`, or commit the `review` block: the Action has no input
for `findings`. The [GitLab component](#gitlab-component) takes `fail-on` and
`min-confidence`, and `--findings` in `args`. In any other CI, pass the flags
to `review`.

The config fails closed. An empty or null value, an empty list, an unknown key,
a nested mapping other than `review.numeric` or `review.network`, or any
unsupported YAML is an error (exit `2`). So is a YAML file that holds, anywhere,
U+000B, U+000C, U+001C to U+001E, NEL, U+2028 or U+2029: lines end only at
CRLF, CR or LF, as in YAML. The optional `review.numeric.paths`
accepts an empty list to check all supported paths, and `review.network.allow`
accepts an empty list when no allowlist is set. Quote wildcard entries such as
`"*.corp.example"` in YAML because an unquoted `*` starts a YAML alias. Only
the literal value `none`, on its own, turns failures off.

Exit codes: `0` pass, `1` threshold, cognitive debt or disclosure check
failed, `2` bad config or unknown session.

## JSON output

`review --format json` prints one object with `schema_version` 1. The MCP
`review` tool returns the same object.

| Key | Holds |
|---|---|
| `result`, `review_result` | `pass` or `fail`. `review_result` is the findings alone, and `result` also counts the cognitive debt and disclosure checks. |
| `branch` | the branch sessions were linked by, or `null` |
| `evidence` | `linked`, `weak` or `none`; see [evidence](#evidence) |
| `sessions` | each linked session's `session_id` and `link` |
| `strict_links`, `refused_sessions` | only with [`--strict-links`](#strict-links) |
| `threshold` | `fail_on`, `min_confidence`, `findings` and `source` |
| `failing` | the names of the findings that fail the threshold |
| `findings` | the five findings in a fixed order, each with `name` (`rationale`, `scope`, `validation`, `stewardship` or `evidence`), `status`, `confidence`, `source`, `detail` and `facts` |
| `external` | with `--commits`, `--otel-logs` or `--agent-trace-records`, the [external evidence](evidence-health.md#external-evidence) |
| `disclosure` | with the [disclosure check](#disclosure) on |
| `artifacts` | with `--evidence-packet`, `--cognitive-debt`, `--cognitive-debt-mode check` or `--artifact-url` |
| `note` | with `--from-note`, the [review note](#review-notes) lookup |
| `delegated_reviews` | [recommendations from delegated reviewers](#recommendations-from-delegated-reviewers), when there are any |
| `checkpoint_signatures` | with `--entire`, the [checkpoint signatures](#checkpoint-signatures) |
| `unknown_trailer_sessions` | omitted when empty; lists each unverified `Agent-Strace-Session` trailer `session_id` and the `commits` that contained it |

Each finding always has these `facts`, once a session is linked. The sections
above add the others.

| Finding | Facts |
|---|---|
| `rationale` | `sessions`, `sessions_with_request`, `prompts`, `empty_prompts`, `redacted_prompts`, `content_shown` (always `false`) |
| `scope` | `files_written`, `grounded`, `ungrounded` (the paths under `Not named or read`), `shell_writes` |
| `validation` | `runs` (every run, in order), `latest` (the last run of each check, with `changed_after`, when there is a run), `shell_commands`, `writes_after_last_run` |
| `stewardship` | `human_turns`, `interventions` (human turns after the first tool call), `approvals_approved`, `approvals_denied`, `approvals_pending`, `permission_modes` |
| `evidence` | `sessions` (each with its health `status`, `provider`, `redaction`, `reason_codes` and `limitations`), `link`, `app_generated_prompts` |

A run in `runs` has `label`, `kind` (`test` or `check`), `outcome`
(`passed`, `failed` or `unknown`), `exit_code`, `outcome_source` and
`session_id`. With no linked session, none of these is present: `facts` is
empty, or holds only what `--commits` adds, such as `dependencies` and
`external`.

## Disclosure

Many projects ask contributors to declare AI assistance. Of the 281 AI
policies studied in [arXiv 2609.07542](https://arxiv.org/abs/2609.07542), 64.7%
ask for it in the PR description and 26.7% in the commit message. The
disclosure check compares what a pull request declares with the agent evidence
that was observed, and reports one state. It is off by default.

```bash
agent-strace review --disclosure report --pr-body body.md --commits origin/main..HEAD
agent-strace review --disclosure check --commits origin/main..HEAD  # in CI, the PR description comes from the event
```

Without `--commits`, the default sources leave commit messages unread, so a
pull request whose description declares nothing gives `not_compared`, which
never fails the check.

| State | Label | Meaning | Fails `check` |
|---|---|---|---|
| `consistent` | consistent | AI assistance is declared and evidence was found, or neither | no |
| `declared_no_evidence` | declared, no evidence found | Declared, and no evidence in the sources read. Inconclusive: evidence can live elsewhere, such as a session that was not recorded. | no |
| `evidence_not_declared` | evidence, not declared | Evidence was found, and no declaration matched the project's settings | yes |
| `agent_signoff` | agent Signed-off-by present | A `Signed-off-by` trailer names an AI agent | yes |
| `not_compared` | not compared | Nothing declares, and a configured source could not be read, or the PR description was truncated before a pattern matched | no |

`report` adds the result and never changes the exit code. `check` also fails
on `evidence_not_declared` and `agent_signoff`. The wording says what was read
and found. Evidence alone does not show how much of a change an agent wrote.

### Declared

Two sources are read, set by `disclosure_sources`:

- `pr_body`, the PR description. A visible line contains one of the patterns.
- `commits`, the commit messages in the `--commits` range. A commit declares
  when its author or trailers name an agent: an `Assisted-by`,
  `Generated-by` or `Made-with` trailer, an agent `Co-authored-by` line, a
  Copilot cloud agent or Google Jules author (Jules also as committer), an
  author name ending in ` (aider)`, or a `Claude-Session`, `Amp-Thread-ID`,
  `Agent-Logs-Url` or `Entire-Checkpoint` trailer. Agent co-authors are known by their
  [fixed address](evidence-health.md#claude-code-sessions-and-declared-assistance),
  never by name. A committer name ending in ` (aider)` alone does not declare:
  aider adds it when it commits a user's uncommitted changes. Without
  `--commits` this source is not read.

The PR description comes from `--pr-body FILE`, then the GitHub
`pull_request` event payload, then GitLab's `CI_MERGE_REQUEST_DESCRIPTION`
(which GitLab truncates to 2,700 characters). At most 256 KiB are read. A
truncated description that matches no pattern gives `not_compared`, because the
declaration may sit in the part that was cut. Its text is never printed: the
output lists the patterns that matched.

Patterns are matched as case-insensitive substrings, one line at a time, never
as regular expressions. The default patterns are `Assisted-by:`,
`Generated-by:` (used by Apache projects), `Generated with [Claude Code]`,
`Made with [Cursor]` (the footer Grok Build, formerly Cursor, adds to the PR
descriptions it writes) and `Made-with:` (its commit trailer, for a
description that repeats it).
These lines are skipped:

- HTML comments: a comment closed on its line, or one that starts a line and
  runs to its `-->` (or to the end, if none closes it). A `<!--` inside a line
  with no `-->` after it is text, as GitHub shows it.
- fenced code blocks
- unticked task-list items, such as `- [ ] I used AI assistance`

A ticked `- [x] I used AI assistance` matches the pattern
`I used AI assistance`. Choose a phrase that appears only on the checkbox
line, and put template instructions in an HTML comment so they never match.

### Observed

- A session linked `explicit`, `branch` or `file_overlap`, or read from an
  Entire checkpoint with [`--entire`](commands.md#entire-checkpoints-in-review)
  (`entire_checkpoint`). Sessions found by a weak link (`commit_time`,
  `latest`, `file_overlap_other_branch`, `file_overlap_unverified` or
  `branch_unverified`) are listed and not counted.
- With `--from-note`, a session in the [review note](#review-notes) on the
  head commit. Sessions in a note found by a weak link are listed and not
  counted.
- An [external evidence](evidence-health.md#external-evidence) signal that
  shows agent involvement. That includes git-ai notes and Agent Trace records
  with agent lines. They are not in a commit message, so they are never a
  declaration.

While `commits` is a source, a line that only declares is a declaration, not
evidence: the `assisted_by`, `generated_by`, `made_with`, `agent_coauthor` and
`aider_name` signals, and the Copilot signal that rests only on a co-author
line. A commit that carries its own evidence is both: a Copilot cloud agent
author, a Google Jules author or committer, or a `Claude-Session`,
`Amp-Thread-ID`, `Agent-Logs-Url` or `Entire-Checkpoint` trailer is evidence, and a
declaration for that commit. When only `pr_body` is a source, commit lines are
not read as declarations, so those signals count as observed. If they are all
that was observed, the finding says the commits declare agent assistance and
the PR description has no matching declaration, and `Observed` lists them as
commit declaration lines.

VS Code adds `Co-authored-by: Copilot <copilot@github.com>` to commits through
its `git.addAICoAuthor` setting. VS Code 1.117 and 1.118 turned it on by
default (`all`, then `chatAndAgent`), and 1.119 turned it back off, so commits
made with those versions, or with the setting on, carry the line. With only
`pr_body` as a source, that line alone gives `evidence_not_declared`, so a
check can fail on a pull request whose author never chose to add it. To fix
it, declare the assistance in the PR description, add `commits` to
`disclosure_sources`, or set `git.addAICoAuthor` to `off` (or to
`chatAndAgent`, so inline completions do not add the line) in VS Code.

### Agent Signed-off-by

`Signed-off-by` certifies the Developer Certificate of Origin, which only a
person can do. The Linux kernel's rules say AI agents must not add it. When
`--commits` is given, whatever `disclosure_sources` says, a `Signed-off-by` in
a commit's final trailer block that names an agent gives `agent_signoff`. An
agent is the Copilot cloud agent or Google Jules, by bot name or noreply ID,
or one of the co-author addresses, such as `noreply@anthropic.com`; a name
alone never matches. `comparison` in JSON keeps the state the comparison gave.

### Configure

```yaml
review:
  disclosure: check                 # off, report, or check
  disclosure_patterns:              # replaces the defaults
    - "Assisted-by:"
    - "Generated-by:"
    - "I used AI assistance"
  disclosure_sources: [pr_body, commits]
```

`disclosure_patterns` takes up to 50 patterns of up to 200 characters. Quote a
pattern that contains `[` or ` #`. `--disclosure` overrides `disclosure`.
`--pr-body` without the check on, or without `pr_body` as a source, is an
error (exit `2`), as is any invalid value.

Text output adds:

```
Disclosure:      evidence, not declared (check)  FAIL
  Agent evidence was found, and no declaration matched the project's disclosure settings in the sources read. Evidence alone does not show how much of the change an agent wrote.
  Declared: PR description matches no pattern; no declaration in 3 commits
  Observed: 1 linked session
  Fails the check.
```

JSON adds a top-level `disclosure` object: `mode`, `state`, `label`,
`comparison`, `fails_check`, `detail`, `declared` (per source: what was read
and matched), `observed` (`sessions`, `weak_sessions`, `from_note` (the
sessions came from a review note), `signals`, and `declaration_signals`, the
signals that rest only on a commit declaration line), `not_read`
and `agent_signoffs` (`commit`, `agent` label and display `name`).
`review_result` stays the findings result, and `result`
also counts the disclosure check.

## GitHub Action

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
          cognitive-debt: auto                   # off on pull_request; false, report, or check
```

The defaults are `review: "true"`, `post-pr-comment: auto`,
`github-token: ${{ github.token }}` and `run-eval: auto`. The eval runs only
when its `config` file (default `.agent-evals.yaml`) exists, so in a repository
without one this job runs the check alone.

The step posts or updates one PR comment. It leads with the check result and
why, then the evidence headline, each linked session with its source (an
agent-trace session, a review note, or an Entire checkpoint) and how it was
linked, and the five findings. Collapsed blocks follow: where each finding
comes from, what failed (each failing step's tool, turn, time and exit code,
and whether a later try recovered it), gaps in the recording, the turns at a
glance, and where the time went. They never quote a prompt, command, path,
output or error text, since the comment can be public. The session summary,
flags, and replay commands follow in a collapsed **Session details** block. With `post-pr-comment: auto`,
it posts on `pull_request` and `pull_request_target` events. A comment it
cannot post, for example without `pull-requests: write`, is a warning and
leaves the result unchanged. Set `post-pr-comment: "true"` to post on any
event and fail the step when the comment is not posted, or `"false"` to never
post. When `trace-dir` has no
session, it posts only if a [review note](#review-notes) or
[Entire checkpoints](#evidence-order) were read, or if the
external evidence from `review-commits`, `review-otel-logs` or
`review-agent-trace-records` shows agent
involvement: `shows_agent` is `true` in `review.json` (see
[agent involvement](evidence-health.md#agent-involvement)), or if the
[disclosure check](#disclosure) fails, as on an agent `Signed-off-by`. That
comment says no agent-trace session was linked and shows the five findings and
the external evidence. A pull request with no note, where every external
signal is `missing`, or where the range or file could not be read, gets no
comment unless the disclosure check fails, so human pull requests stay quiet. It always writes the table to the step summary. It exits
non-zero per the threshold, so it works as a required status check. Fork PRs
skip the comment because their tokens are read-only, but still run the check.

The Action reads sessions from `trace-dir` (default `.agent-traces`), which
git ignores. To review without committing them, publish a
[review note](#review-notes). Or commit the sessions, or restore them from an
artifact, before this step.

When Claude writes the pull request in CI with `anthropics/claude-code-action`,
set `import-claude-action` to that step's `execution_file` output, in the same
job, or to the file downloaded from an artifact in a later job. The Action
imports the run into `trace-dir` with
[`import --claude-action`](commands.md#claude-code-github-action-runs) before
the check, so the check reviews the run's session. Run the step with
`if: always()` so a failed Claude run is reviewed too. See
[Agents that run in CI](ci-agents.md#claude-code-github-action) for both
layouts.

The ref in `uses:` decides the CLI version. A release tag `vX.Y.Z` installs
`agent-strace==X.Y.Z` from PyPI. If PyPI does not serve it yet, right after a
release, the step retries for about 45 seconds and then installs the Action
checkout of that tag. A branch, commit SHA, or `uses: ./` installs the Action
checkout. Set `agent-strace-version` to install a different version from
PyPI; the step fails if that version is not installable. Use a version no
older than the Action ref: the Action passes review flags, such as `--junit`
and `--change-record`, that older versions reject, and the check then ends in
error. The step log names the source and version installed.

To list external evidence, set `review-commits` to a range such as
`origin/${{ github.base_ref }}..HEAD`, with `fetch-depth: 0` on the checkout,
and `review-otel-logs` to a Claude Code OpenTelemetry export in the workspace.
They pass `--commits` and `--otel-logs` to the check. The range also gives
[the PR's changed files](#the-prs-changed-files). `review-commits` also
reaches cognitive debt, and the Action fetches `refs/notes/ai` from the pull
request head repository for its [git-ai notes](git-ai-and-agent-trace.md#ci-fetch-the-notes).
Set `review-agent-trace-records` to an Agent Trace records file in the
workspace to pass `--agent-trace-records` to the check and to cognitive debt.

### Evidence order

The check reads the first of these that it finds:

1. Agent-trace sessions in `trace-dir` linked to the pull request by branch
   or by [the files it changes](#the-prs-changed-files).
2. The [Entire checkpoints](evidence-health.md#entire-checkpoints) that
   `Entire-Checkpoint` trailers in `review-commits` name, read as with
   [`review --entire`](commands.md#entire-checkpoints-in-review).
3. The [review note](#review-notes) on the head commit, when `review-note` is
   `true`.

A plain checkout fetches no `refs/entire/` refs, so with `review-commits` set
the Action fetches them, and `refs/notes/ai` for the git-ai notes, from the
pull request head repository. `review-fetch-agent-refs` controls this: `auto`
(the default) and `true` fetch, `false` fetches neither. The fetch is
read-only, and a failed fetch never fails the job. It fetches only the
`refs/entire/checkpoints/<shard>/<id>` refs for the IDs the trailers name, at
most 50, and skips the network when the clone already has them. When the head
repository has none of those refs but has the `entire/checkpoints/v1` branch,
it fetches that branch into
`refs/remotes/agent-strace-pr/entire/checkpoints/v1`. It never makes the
clone shallow. Checkpoints already in the clone are read even with `false`.
When `review-commits` has more than 500 commits, the most `review --entire`
reads, the Action adds a notice and neither fetches nor reads checkpoints.
The `review-note` fetch of `refs/notes/agent-strace` is separate and
unchanged.

When at least one named checkpoint is in the clone, the check runs with
`--entire`. With `review-note` on and no session in `trace-dir` linked to the
pull request, it also fetches the review note and passes `--from-note`: the
note is read only when no checkpoint session is, for example when every
checkpoint is skipped as unreadable. The check grades checkpoint sessions
like agent-trace sessions, so their findings can fail it per the
[threshold](#threshold). When the check reads the checkpoints
instead of a session in `trace-dir` that is linked only weakly, the Action
makes no evidence packet or cognitive debt report for that session, so
neither covers a session the check did not review.
Checkpoint transcripts are read into a temporary store that is removed after
the run, never into `trace-dir`, so `upload-traces` never
uploads them. A checkpoint is the author's own record. The PR
comment says its findings read the Entire checkpoints named in the pull
request's commits, lists each checkpoint's
[signature state](#checkpoint-signatures), and never quotes transcript text.

To run the [disclosure check](#disclosure), set `review-disclosure` to
`report` or `check`. It reads the PR description from the `pull_request`
event, and the commit messages from `review-commits`. Add `edited` to the
event types so that editing the description runs the check again:

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened, edited]

# ...
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          fetch-depth: 0
      - uses: Siddhant-K-code/agent-trace@v0.166.0
        with:
          review-commits: origin/${{ github.base_ref }}..HEAD
          review-disclosure: check
```

An empty `review-disclosure` uses the `review` block of `.agent-strace.yaml`,
then `off`.

### Artifacts

With `review` on (the default), the Action takes the first linked session and
writes the files below. `share` writes one session per packet, so with several
linked sessions the review names the session the packet covers.

| File | Artifact | Made by |
|---|---|---|
| `evidence-packet.html` | `agent-trace-pr-evidence` | `share SESSION --output FILE`. Metadata only. Prompt and tool content are never included. |
| `cognitive-debt.json` | `agent-trace-pr-evidence` | `cognitive-debt --session SESSION --format json` |
| `cognitive-debt-badge.json` | `agent-trace-pr-evidence` | `cognitive-debt --session SESSION --format badge` |
| `review.json`, `review.md` | `agent-trace-pr-review` | `review --format json` and `--format markdown` |
| `review.junit.xml`, `change-record.json` | `agent-trace-pr-review` | The `--format json` run, with `--junit FILE --change-record FILE`. Both are written when the review exits `0` or `1`, and neither when it exits `2`. See [gate merges on any forge](#gate-merges-on-any-forge) and [change record](#change-record). |
| `change-record.sigstore.json` | `agent-trace-pr-review` | With `review-attest`, the Sigstore bundle of the record's attestation. See [sign the change record](#sign-the-change-record). |

The review table links the evidence packet only when the upload returned a URL.
Otherwise it says the file is local and not uploaded, or not generated. A
failed packet or upload does not fail the step. The step outputs give each
path, the review result, and the cognitive debt status and result. See
[commands.md](commands.md#github-actions).

The `agent-traces` artifact holds the whole trace directory, which can hold
prompt and tool content. Anyone with read access to the repository can
download it, which on a public repository is any signed-in GitHub user. With the
default `upload-traces: auto` it is uploaded only when the eval step runs, so
the job above uploads it only in a repository with an eval config. Set
`upload-traces: "true"` to upload it on every run, as earlier versions did.

### Artifacts tab

GitHub pull requests have an **Artifacts** tab, in public preview, for
Markdown and HTML evidence tied to a commit. Set `publish-pr-artifact: "true"`
to publish the review there, so reviewers read it on the pull request and see
which commit it covers without downloading a workflow artifact:

```yaml
permissions:
  contents: read
  pull-requests: write

# ...
      - uses: Siddhant-K-code/agent-trace@v0.166.0
        with:
          review-commits: origin/${{ github.base_ref }}..HEAD
          publish-pr-artifact: "true"
```

The check's Markdown run passes [`review --pr-artifact`](commands.md#review),
which publishes two artifacts, both tied to that commit.

`agent-trace review` is Markdown:

- **The commit.** The pull request's head commit that the run reviewed, read
  from the event, with a link to the workflow run and to the evidence packet.
- **Recorded checks.** The last run of each test or check in the linked
  sessions: how many times it ran, its result and exit code, and how many
  files changed after it. A file changed after a check's last run is flagged,
  since that run does not show the changed code passes. Missing or
  inconclusive validation, and a run with no recorded result, say they are
  not a pass. When the last run belongs to the published packet, the
  **Step** link points to its shell call. If the preview opens at the top,
  search the packet for the exact step shown in the row, such as `Step 12`.
  A run in another session has no link.
- **The review.** The same Markdown as `review.md`, the step summary and the
  PR comment.

`agent-trace evidence packet` is HTML: the interactive
[evidence packet](commands.md#share) of the first linked session, the page
`share` writes. Reviewers step through the session on the pull request: its
turns, each step paired with its result, what failed and whether a later try
recovered, gaps in the recording, and where the time went. It is rendered
again for the artifact, always privacy-minimized, so it is never a
full-content packet. It is self-contained and loads nothing from the network.
A review that reads Entire checkpoints or a review note, or links no session,
has no packet. If the recorded session changes between review and publication,
the review still publishes and the packet is skipped.

Like the PR comment, neither holds a trace, prompt, command string, tool
output or error text. The review names the files the findings are about, as
the PR comment does; the packet names none. Check names are the fixed labels
the [validation finding](#findings) uses, such as `pytest`.

Each run saves a new version of each artifact tied to its commit, so the
report for an earlier commit stays with that commit. Before it publishes, the
review reads the pull request again. When the head has moved on, for example
after a push during the run, it publishes neither and the step adds a notice,
so a late run never looks like it covers the newer commit. The run for the
newer commit publishes its own report.

For example, an agent runs `pytest`, which passes, then edits a file. The
report for that commit shows the passing run and flags the file changed after
it, and validation is `partial`. On the next revision the agent runs `pytest`
again after the edit, and it passes: that commit's report shows two runs with
no file changed after the last, and validation is `present`. The first
commit's report is unchanged.

It runs on `pull_request`, `pull_request_target`, `pull_request_review` and
`pull_request_review_comment` events, needs `pull-requests: write`, and skips
fork pull requests, whose `pull_request` token is read-only. An artifact it
cannot publish, for example without that permission, while the preview API
is not available, or a packet GitHub finds too large, is a warning: the
check result, the PR comment and the workflow artifacts stay as they are. A
packet that fails still leaves the review published, without the link. A
review that ends in error publishes nothing. The `pr-artifact-url` and
`pr-artifact-packet-url` outputs are the pages of the artifacts it
published. To see the tab, each reviewer turns on **Pull Request Artifacts**
under **Feature preview** in their GitHub account.

Outside the Action, `agent-strace review --pr-artifact` publishes both
artifacts for `HEAD` to the open pull request of the current branch with
`GITHUB_TOKEN` or `GH_TOKEN`. It publishes nothing until `HEAD` is the pull
request's head, so push first.

### Cognitive debt

`cognitive-debt` reads `schema_version` and `status` from the JSON report. It
never reads the badge color.

| Status | Result | With `check` |
|---|---|---|
| `clean`, `partial` | pass | passes |
| `above_threshold` | fail | fails |
| `unknown`, missing, or unsupported report | unavailable | fails |

`unknown` means review coverage could not be measured. It is never a pass. With
`report`, the result is shown and does not change the exit code.

The `cognitive-debt` input defaults to `auto`: `false` on `pull_request`,
`pull_request_target` and `merge_group`, `report` on any other event. Cognitive debt reads
GitHub reviews of merged pull requests only, so before merge it cannot see the
review of the pull request it runs on, and the result is unreviewed or
unknown. Run it on the default branch after merge, or use the
[team view](cognitive-debt.md#team-view-in-ci) on a schedule. An explicit
`report` or `check` still runs it on a pull request.

## Gate merges on any forge

Every forge already gates merges on a CI job's result. `review` exits `1` when
a finding fails the threshold, so a job that runs it on each pull or merge
request is a merge gate wherever a passing pipeline is required. Run the job
on every pull request, without path filters, so the required result is never
missing.

`--junit FILE` writes the same review as JUnit XML, which GitLab, Azure
Pipelines, Bitbucket Pipelines and Jenkins show next to the test results:

| JUnit | Review |
|---|---|
| test case | One per finding, named by its label, plus `Cognitive debt` and `Disclosure` when those checks are on |
| failure | The finding or check fails the threshold. The message gives the status, confidence and detail. |
| skipped | An `inconclusive` finding the threshold does not fail, a cognitive debt check in `report` mode that is not a pass, or the disclosure check in `report` mode, whatever its state |
| passed | Everything else. The evidence is in `system-out`. |
| suite properties | `result`, `review_result`, `evidence`, `branch`, `threshold`, and each linked session with its source and link |

The report has a failure exactly when `review` exits `1`. It holds no
timestamps, prompt text or command strings, so the same review gives the same
file. When `review` exits `2`, no file is written.

| Forge | Make it required | Show the report |
|---|---|---|
| GitHub | A required status check in a ruleset or branch protection | The Action posts the PR comment and step summary, and gives the JUnit file as the `review-junit-path` output |
| GitLab | **Pipelines must succeed** on the project | `artifacts:reports:junit` |
| Azure DevOps | A build validation branch policy | `PublishTestResults@2` with `testResultsFormat: JUnit` and `condition: succeededOrFailed()` |
| Bitbucket Cloud | The minimum successful builds merge check. It blocks the merge on Premium and warns on other plans. | Write the file under `test-results/`, which Pipelines reads automatically |
| Gerrit with Jenkins | A submit requirement on the `Verified` label, voted from the build result (for example by the Gerrit Trigger plugin) | The `junit` step |

GitLab: include the [`agent-review` component](#gitlab-component) from a
release tag, with `workflow: rules` in `.gitlab-ci.yml` so that GitLab creates
merge request pipelines (see [the component](#gitlab-component)).

```yaml
workflow:
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
    - if: $CI_COMMIT_BRANCH && $CI_OPEN_MERGE_REQUESTS
      when: never
    - if: $CI_COMMIT_BRANCH

include:
  - remote: 'https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/v0.166.0/templates/agent-review.yml'
```

Azure Pipelines:

```yaml
steps:
- checkout: self
  fetchDepth: 0
  persistCredentials: true
- bash: |
    pip install agent-strace
    git fetch --no-tags origin '+refs/notes/*:refs/notes/*' \
      '+refs/entire/checkpoints/*:refs/entire/checkpoints/*' || true
    agent-strace review --from-note --entire \
      --commits "origin/${SYSTEM_PULLREQUEST_TARGETBRANCH#refs/heads/}..HEAD" \
      --junit "$(Build.ArtifactStagingDirectory)/agent-review.junit.xml"
  displayName: Agent review
- task: PublishTestResults@2
  condition: succeededOrFailed()
  inputs:
    testResultsFormat: JUnit
    testResultsFiles: $(Build.ArtifactStagingDirectory)/agent-review.junit.xml
    testRunTitle: agent-trace review
```

Bitbucket Pipelines:

```yaml
pipelines:
  pull-requests:
    '**':
      - step:
          name: Agent review
          image: python:3.12
          clone:
            depth: full
          script:
            - pip install agent-strace
            - git fetch --no-tags origin '+refs/notes/*:refs/notes/*' '+refs/entire/checkpoints/*:refs/entire/checkpoints/*' || true
            - agent-strace review --from-note --entire --commits "origin/$BITBUCKET_PR_DESTINATION_BRANCH..HEAD" --junit test-results/agent-review.xml
```

The Bitbucket default image has no Python 3 `pip`, so the snippet sets
`image: python:3.12`. The component does the same on GitLab.

The job must see the sessions: commit `.agent-traces`, restore it before the
step, or fetch a [review note](#review-notes) and add `--from-note`. A CI
clone has no notes and no `refs/entire/` refs, so the snippets fetch them from
`origin`. A fetch that finds nothing does not fail the step. `review` reads
the pull request's branch, head commit and target branch from the CI
variables (see [How sessions are linked](#how-sessions-are-linked)), so it
finds the note on the head commit although Azure Pipelines and Bitbucket
Pipelines build a merge commit. `--commits origin/<target>..HEAD` names the
commits whose [Entire checkpoints](#review-prs-from-entire-users) and
[git-ai notes](git-ai-and-agent-trace.md) are read. It needs the full
history: `fetchDepth: 0` on Azure, `clone: depth: full` on Bitbucket. Azure
removes the checkout's token after checkout unless `persistCredentials: true`
is set. `--entire` reads at most 500 commits and exits `2` on a longer range,
so drop it there.

### GitLab component

`templates/agent-review.yml` is a GitLab CI/CD component. It adds one job
that runs on merge request pipelines with `GIT_DEPTH: "0"`. The job:

1. installs the agent-strace version the release tag pins;
2. fetches the review note, the git-ai notes and the Entire checkpoints that
   `Entire-Checkpoint` trailers in the merge request name;
3. runs `review --junit` with `--commits` from
   `CI_MERGE_REQUEST_DIFF_BASE_SHA` to the source branch head, `--from-note`,
   and `--entire` when a trailer names a checkpoint;
4. uploads the report with `artifacts:reports:junit`, even when the job fails.

`review`'s exit code is the job's result.

GitLab creates a merge request pipeline only when rules in `.gitlab-ci.yml`
itself match `merge_request_event`. Rules in an included file, such as the
job's own, do not count, so without them the job never runs. Add
`workflow: rules` next to the `include`. The ones below run merge request
pipelines, and branch pipelines only for branches with no open merge request.
Set inputs under the `include`:

```yaml
workflow:
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
    - if: $CI_COMMIT_BRANCH && $CI_OPEN_MERGE_REQUESTS
      when: never
    - if: $CI_COMMIT_BRANCH

include:
  - remote: 'https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/v0.166.0/templates/agent-review.yml'
    inputs:
      fail-on: missing,partial
```

| Input | Default | Description |
|---|---|---|
| `job-name` | `agent-review` | Name of the job |
| `stage` | `test` | Stage the job runs in |
| `image` | `python:3.12` | Image with Python, pip and git |
| `version` | the tag's version | agent-strace version to install. Empty installs the latest. Use a version no older than the tag: older versions reject review flags the job passes, such as `--junit`, and the job then fails. |
| `trace-dir` | `.agent-traces` | Directory of committed or restored sessions |
| `fail-on`, `min-confidence` | empty | Passed as `--fail-on` and `--min-confidence`. Empty uses the [threshold](#threshold) from `.agent-strace.yaml`, then the defaults. |
| `review-note` | `true` | Fetch `refs/notes/agent-strace` and pass `--from-note` |
| `entire` | `true` | Fetch the named Entire checkpoints and pass `--entire` |
| `git-ai` | `true` | Fetch `refs/notes/ai` for the git-ai notes |
| `strict-links` | `false` | Pass `--strict-links`. See [strict links](#strict-links). |
| `junit` | `agent-review.junit.xml` | Path of the JUnit report |
| `args` | empty | More `review` arguments, as shell words |

The head is `CI_MERGE_REQUEST_SOURCE_BRANCH_SHA` in a merged results
pipeline, else `CI_COMMIT_SHA`. Like the [GitHub Action](#evidence-order),
the job fetches exact refs only, from the merge request's source project and
then `origin`, with no credential prompt and at most 120 seconds per fetch.
A failed fetch prints a notice and never fails the job. Each named checkpoint
is fetched from the first of those projects that has it, so checkpoints split
between a fork and the parent project are all fetched. At most 50 checkpoints
are fetched. When a project has none of the checkpoints still missing but has
the `entire/checkpoints/v1` branch, the first such branch is fetched into
`refs/remotes/agent-review/entire/checkpoints/v1`. Over 500 commits, the job
prints a notice and neither fetches nor reads checkpoints. Without a diff
base, `review` runs without `--commits`, so only the review note is fetched.

A merge request from a fork runs its pipeline in the fork project, with the
fork's CI/CD settings and variables, unless a member of the parent project
runs it in the parent from the merge request's **Pipelines** tab. Either way
the job comes from the `.gitlab-ci.yml` on the fork's branch, which the
merge request can change, so check changes to it before you rely on the
result.

The repository is on GitHub, so `include:remote` reads the file from the
release tag. It uses the CI/CD component layout, `spec:inputs` in
`templates/`, but is not published in the GitLab CI/CD Catalog.

### Change record

`--change-record FILE` writes one `agent-strace-change-record/v1` JSON record
for the pull or merge request. Change-management controls such as SOC 2 CC8.1
and ISO/IEC 27001:2022 Annex A 8.32 ask who requested a change, what it
touched, how it was tested and who approved it. An auditor samples a change
and follows it from the request to its approval and pipeline. The record is
the agent part of that trail. The GitHub Action includes `change-record.json`
in the `agent-trace-pr-review` artifact and exposes the file's path on the
runner as `change-record-path`. If your audit period is longer than the
artifact's lifetime, [save a copy during the run](#keeping-the-change-record).

| Field | Holds |
|---|---|
| `schema`, `generated_by` | `agent-strace-change-record/v1`, and the `tool`, `version` and `command` that wrote the record |
| `change` | forge, CI system, repository, pull or merge request ID and URL, source and target branch, head SHA, event and pipeline URL. Read from GitHub Actions, GitLab CI, Bitbucket Pipelines, Azure Pipelines or a Jenkins Gerrit Trigger job. The repository is named as its host names it: `owner/repo` on GitHub, the project path on GitLab, `workspace/repo` on Bitbucket, and on Azure Repos the path before `/_git/` in `BUILD_REPOSITORY_URI` (organization and project) and the repository name. A merge queue run names its pull request but no head SHA, because the queue tests a temporary merge commit. Its source branch is the pull request's head branch that review read to link sessions (see [merge queues](#merge-queues)). When review did not read it, because the API call failed or `--branch` was given, it is the queue's branch, and `limits` says so. A GitLab merge request from a fork is named in the target project, which owns its ID. The branches and head SHA come from the variables in [how sessions are linked](#how-sessions-are-linked), so they match what the review linked: an abbreviated Bitbucket head is expanded, and an Azure pull request build without `SYSTEM_PULLREQUEST_SOURCECOMMITID` names no head SHA rather than its merge commit. Outside CI, only the head SHA. |
| `agent_involvement` | the linked branch, the evidence state and each linked session: how it was linked and whether that link is strong, where its evidence came from (`trace`, `review_note` or `entire_checkpoint`), the agent, start and end, `driven_by`, its [`tickets`](#tickets), and `source_trace_sha256`. A session from a review note gives the note's commit, match, event count and digests instead; one from Entire gives its checkpoint IDs. With [`--strict-links`](#strict-links), `strict_links` is `true` and `refused_sessions` lists each refused session and its link. |
| `evidence` | `request`, `scope`, `testing`, `human_oversight` and `evidence_health`, each from one review finding: its `finding` name, the `question` it answers, such as `Was the original request captured?`, and its `status`, `confidence`, `source`, `detail`, `facts` and `fails_gate`. With [`--ci-checks`](#check-test-claims-against-ci), `testing` holds the CI read on the head commit, and `limits` says CI was read. |
| `dependencies` | the [dependency changes](#dependency-changes) of the change, moved here from the facts of `evidence.scope`. `null` when review did not know the change's commits. `name`, `new_version` and `purl` fit a CycloneDX component. Take the exact version from the lockfile when the manifest has a range. |
| `network` | the [network activity](#network-activity) recorded in the linked sessions (hosts, remote MCP servers, uploads, and high-severity alerts), moved here from the facts of `evidence.scope`. `null` when no network activity was recorded or when the report came from a review note. |
| `approval` | `recorded: false` and the keys to join the forge's approval on. The forge holds the approval. With `--approvals`, the GitHub pull request's approvals as they were when the record was written: see [approvals](#approvals). |
| `gate` | result, exit code, threshold and failing findings, plus the cognitive debt and disclosure results when those checks are on |
| `maps_to` | the criteria the record is evidence toward. It is not an attestation that they are met. |
| `limits` | what the record does not show, such as a weakly linked session, an author-reported one, an unattributed one or one `--strict-links` refused |
| `integrity` | `record_sha256` over the record without that field |

On your machine, `agent-strace review --commits origin/main..HEAD
--change-record change-record.json` writes the record of the
[local example](#review-an-agent-pr-locally). No CI system is detected there,
so `head_sha` is the only value in `change`, and `limits` says so. The agent
ran with `AGENT_STRACE_TICKET=PAY-1432`. Its session reads:

```json
{
  "session_id": "3f9c2a71b0d4",
  "link": "branch",
  "link_strength": "strong",
  "evidence_source": "trace",
  "agent": "claude-code",
  "started_at": "2026-12-30T09:30:00Z",
  "ended_at": "2026-12-30T09:45:00Z",
  "driven_by": "dev@example.com",
  "tickets": [{"id": "PAY-1432", "source": "env"}],
  "source_trace_sha256": "sha256:f8e01c9f4798f39cf219b1ed3831fd2141f97e274f615a5f47154200d5048e4a",
  "entire_checkpoints": null,
  "review_note": null
}
```

`source_trace_sha256` equals the value in that session's evidence packet
manifest, so the record, the packet and the trace can be matched later. It is
the digest of the events the findings were assessed from, so events a running
agent appends after the review read the session do not change it. A
session read from Entire checkpoints gets the same digest on every run, equal
to the packet of the session that `import --entire --commits` stores from the
same range in the same `AGENT_STRACE_WORKSPACE`. There is no digest, and `limits` says why, for an Entire
checkpoint that carries no timestamps (its start and end are left out too) or
for a trace that holds text that is not valid Unicode or a number that is not
valid JSON.
`driven_by` is written only from explicit attribution (actor, engineer, user
or git author), never from an OS user or host name. A git author can be a name
or an email address, as in the commits, and anyone who can download the
artifact can read it: on a public repository, any signed-in GitHub user. The record holds no prompt
text, command strings or generation time, so the same review gives the same
record.

Like `--junit`, the record is written before the review prints, and only when
the review exits `0` or `1`. With both flags, both files are written or
neither is: a path that is a directory or anything else but a regular file is
refused before either is written, and if a rename still fails after the other
file was replaced, that file gets its previous content back. The two flags
cannot name the same file. On a file system that ignores case, such as the
macOS and Windows defaults, names that differ only in case are the same file.

#### Tickets

An audit often starts from the ticket that a change implements. Each session
lists the [ticket IDs it was given](commands.md#list) as `tickets`, with where
each was found: `env`, `branch` or `prompt`. The list is empty when the session
has none, and `null` for a session from a review note or from Entire, which do
not hold them.

`tickets` in the facts of `evidence.request` holds the tickets of all linked
sessions, each ID once. With `--commits RANGE`, `review` also searches the
subject of each commit in the range, up to 1,000 characters, with the
`tickets.patterns` of the config file in the working directory. An ID found only
there has the source `commit`:

```json
"tickets": [
  {"id": "PAY-1432", "source": "branch"},
  {"id": "PAY-1440", "source": "commit"}
]
```

The fact is left out when no ID was found, and holds at most 100. It does not
change the finding's status. `review --format json` has it too. An ID is only a
join key: nothing checks that the ticket exists.

#### Keeping the change record

GitHub deletes workflow artifacts and logs after the
[retention period](https://docs.github.com/en/organizations/managing-organization-settings/configuring-the-retention-period-for-github-actions-artifacts-and-logs-in-your-organization).
The default is 90 days. Public repositories allow 1 to 90 days and private
repositories 1 to 400 days. Organization or enterprise limits can be shorter.
Since October 1, 2026, the policy also covers workflow runs, checks and
commit statuses. The pull request, its commits and its reviews are outside
that policy. A link to a check can expire even while the pull request is
still available.

For example, give the Action step `id: agent-review` and add this step
in the same job. It assumes a trusted Linux runner with a persistent
directory at `/mnt/audit/agent-trace`. Keep that storage away from jobs
that execute untrusted pull request code.

```yaml
- name: Keep the change record
  if: ${{ !cancelled() && steps.agent-review.outputs.change-record-path != '' }}
  shell: bash
  env:
    RECORD: ${{ steps.agent-review.outputs.change-record-path }}
  run: |
    umask 077
    dest="/mnt/audit/agent-trace/${GITHUB_REPOSITORY_ID}-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
    mkdir "$dest"
    cp -- "$RECORD" "$dest/change-record.json"
```

The step also runs when the review fails its gate and produces a record.
It skips a cancelled run or an empty output. Each rerun gets its own
directory. Your team controls access and retention there. Save any CI
reports you need separately. Copying the JSON preserves only the record.

[`export --format changes --change-records DIR`](commands.md#export) lists every
change merged in a period with the records saved this way, and the ones that
have none, as JSON lines. `--format changes-csv` writes the same list as CSV.

#### Sign the change record

`integrity.record_sha256` shows that the record is consistent, not who wrote
it: anyone who edits the record can compute the digest again. Set
`review-attest: "true"` to sign the record with
[`actions/attest`](https://github.com/actions/attest) after the check writes
it. An auditor who gets the file later can then check that it is the file a
workflow run in this repository wrote, unchanged. Give the permissions to the
review job only, so other jobs, such as one that runs the pull request's
tests, cannot request an OIDC token:

```yaml
jobs:
  review:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
      id-token: write
      attestations: write
    steps:
      # ...
      - uses: Siddhant-K-code/agent-trace@v0.166.0
        with:
          review-attest: "true"
```

```bash
gh attestation verify change-record.json --repo OWNER/REPO \
  --predicate-type https://siddhant-k-code.github.io/agent-trace/attestations/change-record/v1 \
  --signer-workflow OWNER/REPO/.github/workflows/agent-review.yml
```

`--signer-workflow` accepts that workflow file at any ref, so it accepts the
records of `pull_request` runs, whose workflow file comes from the pull
request. To accept only runs that used the workflow file from `main`, use
`--cert-identity` instead; see what a valid attestation shows, below.

The attestation is a custom
[in-toto](https://github.com/in-toto/attestation/tree/main/spec/v1)
statement. Its subject is `change-record.json` and its SHA-256 digest, the
digest of the file's bytes, which `gh attestation verify` compares with the
file you give it. Its predicate type is
`https://siddhant-k-code.github.io/agent-trace/attestations/change-record/v1`,
an identifier that does not need to resolve. The `/v1` changes if the
predicate's fields change. The predicate holds:

| Field | Holds |
|---|---|
| `record` | the record's `schema` and its `integrity.record_sha256` |
| `change` | `forge`, `ci`, `repository`, `id`, `url`, `head_sha`, `event` and `pipeline_url` from the record's `change` |
| `gate` | `result`, `review_result`, `exit_code` and `failing` from the record's `gate`; `fail_on`, `min_confidence` and `findings` from its `threshold`; and `cognitive_debt_fails` and `disclosure_fails`, the `fails_check` of its cognitive debt and disclosure checks: `false` when the check ran and did not fail the gate (a report never fails it), `null` when it was off |
| `generated_by` | the `tool` and `version` that wrote the record |

`gate.failing` and `gate.threshold.findings` hold finding names, such as
`validation` or `scope`. With `cognitive_debt_fails` and `disclosure_fails`,
a policy that reads only the attestation can tell why the gate gave its
result. Every value in the predicate is checked against its known form
before it is written, such as a 40-character commit SHA, an `https://` URL
or a finding name: a record with anything else is not attested. The subject digest binds the whole file, so
the predicate repeats nothing else from it: no session, operator, file path or
finding text. On a public repository the attestation is public. It is signed
with the public-good Sigstore instance, and anyone can fetch it from the
GitHub API by the file's digest. The record itself stays in the
`agent-trace-pr-review` artifact.

The Action passes `predicate-type`, `subject-path` and `predicate-path` to
`actions/attest` v4, pinned by commit, with the workflow token. Give the job
`id-token: write`, to request the OIDC token Sigstore signs with, and
`attestations: write`, to store the attestation. `artifact-metadata: write`
is not needed: `actions/attest` uses it only for the storage record it writes
when it pushes to a container registry, which this step does not do. Per the
[`actions/attest` README](https://github.com/actions/attest#actionsattest),
attestations work in public repositories on all current GitHub plans, need
GitHub Enterprise Cloud for private and internal repositories, and are not
supported on GitHub Enterprise Server.

The step runs whenever the check wrote a record, also when the check fails,
so a failing record is signed too. A pull request from a fork is skipped with
a notice on every event, and so is one whose head repository is unknown, as
after its fork was deleted. A `pull_request` run from a fork cannot request
an OIDC token. A `pull_request_target` run can, and a workflow that checks out
the fork's code there would run that code before the record is signed, so it
could sign a record of its own under your repository's identity. A job with
`id-token: write` must not check out a fork's code, on any event: a step that
runs a file from the checkout, such as a build or a test, runs it with that
token. That includes `issue_comment` and `workflow_run`, whose runs name no
pull request head repository, so the Action cannot tell that they are a
fork's. The Action's own Python and pip calls do not import modules from the
checkout, unless the job puts the checkout on `PYTHONPATH`: an empty entry, as
in `PYTHONPATH=/opt/lib:`, names the working directory. GitHub also
[blocks `pull_request_target` by default](https://github.blog/changelog/2026-12-02-github-actions-will-block-pull-request-target-by-default-in-affected-public-repo/)
in affected public repositories since December 2, 2026, unless an Actions
event policy allows it.

A failed attestation, such as one without the permissions above, when
Sigstore is down, or in a private repository without GitHub Enterprise
Cloud, fails the step and so the job, also when the review passed. A required
check on the job then fails. `continue-on-error` on the Action would hide a
failing review too, so it does not make only the attestation optional: leave
`review-attest` off where signing can fail. On a public repository the
record is signed, and the signature written to the public Rekor log, before
the attestation is stored on GitHub, so a run that fails to store it, as
without `attestations: write`, still leaves a public log entry. A failed
attestation never changes `review-result`, `review-passed`, the PR comment
or the record.

The `change-record-attestation-url` and `change-record-attestation-id`
outputs name the attestation. The step also copies the Sigstore bundle next
to the record as `change-record.sigstore.json` and uploads it in
`agent-trace-pr-review`, with its path in `change-record-bundle-path`. Keep
the record and the bundle together: GitHub's docs do not say how long it
keeps attestations, and they can be deleted. Workflow
artifacts expire, after 90 days by default, so copy the bundle with the
record as [keeping the change record](#keeping-the-change-record) shows,
from the `change-record-bundle-path` output. With the
bundle, `gh attestation verify change-record.json --bundle
change-record.sigstore.json --repo OWNER/REPO --predicate-type ...` verifies
the record without fetching the attestation from GitHub.

What a valid attestation shows: the file is unchanged since a workflow run in
`OWNER/REPO` signed it, and which workflow file, ref and commit that run
used. `gh attestation verify` reads those from the signing certificate, which
the workflow cannot change. It does not show that the review in the record is
right. The predicate, like the record, is what that run wrote. So check which
workflow file signed it, at which ref:

- `--cert-identity https://github.com/OWNER/REPO/.github/workflows/FILE@REF`
  accepts only that workflow file at that ref. With `refs/heads/main`, these
  are runs whose workflow file came from `main`: `push` runs on `main`, and
  `pull_request_target` runs, which since
  [December 8, 2025](https://github.blog/changelog/2025-11-07-actions-pull_request_target-and-environment-branch-protections-changes)
  take the workflow file from the default branch, whatever the pull
  request's base.
- `--signer-workflow OWNER/REPO/.github/workflows/FILE` accepts that workflow
  file at any ref.
- `--source-ref` checks the ref the run was for, not where the workflow file
  came from. That differs for a reusable workflow.

On `pull_request`, `pull_request_review` and `pull_request_review_comment`
runs the ref is `refs/pull/N/merge`, and on `merge_group` runs it is a
`refs/heads/gh-readonly-queue/...` branch. All four take the workflow file
from the pull request's changes, so whoever can push to its branch can change
what the run writes and signs. See
[`gh attestation verify`](https://cli.github.com/manual/gh_attestation_verify)
for the flags.

#### Approvals

`--approvals`, which needs `--change-record`, reads the pull request's reviews
and commits from the GitHub API when the record is written, and says whether
someone other than the people who wrote the change approved its head. It reads
only a GitHub pull request that the record's `change` names. The token comes
from `GITHUB_TOKEN`, or `GH_TOKEN` when that is not set, and needs read access
to pull requests: in GitHub Actions, `permissions: pull-requests: read`. On
GitHub Enterprise Server, `GITHUB_API_URL` names the API; Actions sets it.

The `approval` block then holds:

| Field | Holds |
|---|---|
| `recorded`, `source` | `true` and `github`. `source` names the API the approvals were read from, not the forge. |
| `author` | the pull request author's login |
| `head_sha` | the head approvals are compared with: `change.head_sha`, the head the findings describe. A merge queue record has no `change.head_sha`, so it is the pull request's head as GitHub reports it. |
| `approvals` | each reviewer whose deciding review approved: `reviewer`, `reviewer_type` (`User` or `Bot`), the `commit_id` it approved, `on_head` (that commit is `head_sha`), `is_author`, `authored_commits` (the reviewer authored or committed a commit of the pull request), `matches_operator` and, when a session is linked, [`submitted_by_session`](#approvals-a-session-submitted). When a `Bot` opened the pull request, also `is_assignee` and `is_coauthor`; see [bot-opened pull requests](#bot-opened-pull-requests) |
| `changes_requested` | each reviewer whose deciding review requested changes, with its `commit_id` and `on_head` |
| `commit_authors` | the logins GitHub links to the authors and committers of the pull request's commits, without `web-flow`, the committer of changes made in GitHub's web UI. No email or name is written. |
| `independent` | `none` when no approval is on the head; `no` when every approval of the head is from a bot, the author, a commit author, a session operator, a session's tool call or, on a bot-opened pull request, an assignee or co-author; `unknown` when a bot opened the pull request, an approval of the head would otherwise qualify, and nothing names who asked for the change (see [bot-opened pull requests](#bot-opened-pull-requests)); `yes` when an approval of the head qualifies |
| `truncated` | `true` when GitHub may list more reviews or commits than were read: the first 1,000 reviews are read, and GitHub lists at most 250 commits |
| `join_on` | the same keys as without `--approvals` |

For example, run `agent-strace review --approvals --change-record change-record.json`
in a GitHub pull request job. Each approval with a submission time in
`approval.approvals` also records these facts.

| Field | What it measures |
| --- | --- |
| `minutes_to_approve` | Whole minutes from the later of the approved commit's committer date and the last time the pull request became ready for review, up to submission. A pull request opened ready starts at creation. The committer sets the commit date, often before pushing, so the reviewer may have had less time. |
| `lines_changed`, `files_changed` | Additions plus deletions and the number of files changed against the base, for the commit approved. |
| `comments` | The reviewer's inline comments and nonblank review bodies through the approval, including the approval body. General conversation on the pull request is excluded. |
| `earlier_reviews` | Whether the reviewer commented or requested changes on a different commit before approving. |

With `review-approvals: true`, the action shows these facts for approvals of
the reviewed head when it posts the review comment. It reuses the record.
Review text stays out of both outputs. Elapsed time does not measure time
spent reading. None of these fields changes the check result.

Missing facts are `null` (`unknown` in the comment). For example, an unreadable
timeline leaves the time unknown and an incomplete comment list leaves the
count unknown. Each list is bounded at 1,000 entries. The current head uses
the pull request totals. Up to ten older commits use GitHub's compare API
against the current base, which can need `contents: read`. A comparison at
the 300-file limit leaves the size unknown. A missing comparison never
substitutes the size of a newer commit. A 403, 429 or timeout stops further
optional reads. A dismissed review on another commit counts as earlier
feedback when the timeline records a comment or a request for changes.
Without the original state, earlier feedback stays unknown unless other
evidence establishes it. The comment skips the table if the record is
not a regular file or exceeds 4 MiB.

A reviewer's deciding review is their latest one that approved, requested
changes or was dismissed. A comment does not change it, and a dismissed
approval is in neither list. An approval from an account GitHub reports as type
`Bot` is listed with that `reviewer_type`, but never makes `independent` `yes`:
a bot approves for whoever set it up. When the only approvals of the head are
from bots, `independent` is `no`, and `limits` says how many approvals are from
bots.

`matches_operator` compares text: it is `true` when a linked session's
`driven_by` is the reviewer's login, or an email whose local part is the login
or GitHub's noreply form `ID+login`, ignoring case. `driven_by` can be a name or
another email, so `false` is not proof of a different person. A session with no
`driven_by` is not compared, and `limits` says how many there are.

Approvals usually arrive after the pull request opens, so a record written on a
`pull_request` `opened` run usually says `none`. Write it once the approval is
in: on `merge_group`, or on `pull_request_review` with `types: [submitted]`.
Approvals can change after that; the forge holds their current state.

The pull request's head on GitHub can move on from `change.head_sha` before the
record is written: a push lands before the job runs, or an older run is re-run.
Approvals are still compared with `change.head_sha`, so an approval of the newer
head is not `on_head` and does not make `independent` `yes`, and `limits` names
both heads.

On `pull_request_review`, GitHub does not always set `GITHUB_HEAD_REF`, so the
review may not find the branch to link sessions by. Pass
`--branch "${{ github.event.pull_request.head.ref }}"`, or `--commits` with the
pull request's base and head, such as
`--commits "${{ github.event.pull_request.base.sha }}..${{ github.event.pull_request.head.sha }}"`
with enough history fetched for that range, so the sessions still link.

In the GitHub Action, set `review-approvals: "true"` and give the job
`pull-requests: read`. The Action passes `--approvals` to the review run that
writes `change-record.json`, not to the other runs, and the check result does
not change. On `pull_request_review`, set `review-commits` to the pull request's
base and head as above.

When the approvals cannot be read, the block holds `recorded: false`,
`source: github` (the API it would have read, also for `not_github`), a
`reason` and `join_on`, `limits` says why, and one warning line goes to
stderr. The reasons are `not_github`, `no_pull_request`, `invalid_change` (the
repository or pull request number is not valid), `no_token`, `invalid_token`
(the token holds a character that is not printable ASCII, such as a newline, so
it is not sent) and `unreadable` (an HTTP, network or response error). The warning
gives an HTTP error's status and reason or a network error's reason. Any other
error is named only by its type, so the warning never holds the token.
Approvals never change the printed review, its exit code, `gate` or the JUnit
file.

##### Approvals a session submitted

An agent that approves a pull request with `gh` or an API token does so in the
name of the token's owner, so GitHub shows a person's approval.
`submitted_by_session` is `true` when a linked session's tool call submitted the
approval. It is not independent, and `limits` says how many there are. Without
a linked session, the field is left out.

The calls are the `approve` ones in
[`facts.forge_actions`](#approvals-and-merges-the-session-submitted) that did
not fail. A call does not say whose token it used or which commit it approved,
so it is matched by time to one of the pull request's approvals and dismissed
reviews, which may have been approvals or change requests. Of those submitted
between the call and its result, with 30 seconds on each side for clocks that
differ, it is the one closest to the result. A call without a result only
matches within 30 seconds of the call itself. A call that names another
repository or number does not match, and one that names none can.

When there was more than one to choose from, the marked approval may be
another one, and the approval of a session can then count as independent.
`limits` says for how many calls this is so.

`false` is not proof that a person submitted the approval. It is `false` for a
call that is [not detected](#approvals-and-merges-the-session-submitted), one in
a session that is not linked, comes from a review note or is an Entire
checkpoint without timestamps, one whose approval came more than 30 seconds
after its result, as with a command in the background, and one with another
review closer to its result. It can also be `true` for a person's approval: when
it is closer to the result than the session's own, or when the result of the
call is `unknown`, the call submitted nothing and the person approved in that
time.

##### Bot-opened pull requests

When a `Bot` opens a pull request, the person who asked it for the change can
approve it without being its author or the author of a commit. For these pull
requests, each approval also has:

| Field | `true` when the reviewer |
|---|---|
| `is_assignee` | is a non-bot assignee of the pull request |
| `is_coauthor` | matches a commit's `Co-authored-by` trailer: the login or email in it, with the same rules as `matches_operator`. The display name is ignored. |

An assignee or co-author approval is not independent. `is_author`,
`authored_commits`, `author` and `commit_authors` still hold only what GitHub
reports, and the record omits trailer names and emails.

An agent often credits itself in a trailer, as in `Co-authored-by: Claude
<noreply@anthropic.com>`, so most trailers cannot show who asked for the
change. An otherwise independent approval is `yes` only when at least one of
these points to who asked for the change:

- a non-bot assignee
- a `Co-authored-by` trailer with a GitHub noreply address
  (`ID+login@users.noreply.github.com` or `login@users.noreply.github.com`)
  of an account that is not one of the pull request's bots: its author, or a
  `Bot` assignee, reviewer, commit author or committer
- a linked session's `driven_by`, when it is a login or an email whose local
  part could be one

Otherwise it is `unknown` and `limits` says why. Readers of
`agent-strace-change-record/v1` should treat only `yes` as evidence of
independent approval. An assignee, co-author or operator is a clue to who
asked for the change, not proof. `independent` does not affect the merge gate.

## Review notes

The trace directory stays on your machine. A review note carries the review
findings to CI without it. On the PR branch, after the last commit:

```bash
agent-strace review --publish-note
git push origin refs/notes/agent-strace
```

`--publish-note` runs the review, then writes the findings to a git note on
HEAD in `refs/notes/agent-strace`. The note holds:

- the five findings, as the PR comment shows them;
- the session IDs and how they were linked;
- for each session, the event count, a SHA-256 of the event lines and the
  hash-chain state;
- with [recorded code state](#check-which-code-the-tests-ran-on), how the
  tested code compared with HEAD, the pull request files that differ, and how
  many tested files HEAD does not have.

It does not hold prompt or tool content. Only sessions named on the command
line or matched by branch are published. A weak link is refused with exit `2`,
including a branch match whose sessions wrote none of the PR's files
(`branch_unverified`); name the session to publish it.
Add `--commits origin/main..HEAD` to record the commits the review covered.
Publish again after new commits. A plain `git push` does not push notes, and
GitHub does not show them.

In CI, `review --from-note` and `pr-comment --review --from-note` read the
note when no session is linked. The Action does this by default. With
`review` on and no session in `trace-dir` linked to the pull request, for
example when no recorded session wrote one of its files, it:

1. fetches `refs/notes/agent-strace` from the pull request's head repository,
   which is `origin` or the fork;
2. passes `--from-note`.

Set `review-note: "false"` to turn this off. To fetch from a private
repository, `actions/checkout` must keep its credentials, which is its
default. The [GitLab component](#gitlab-component) fetches the note and
passes `--from-note` too, unless its `review-note` input is `false`.

The lookup checks the PR head commit, then the commits of `review-commits`,
newest first. For each commit it uses:

1. a note attached to the commit;
2. otherwise, a note published for a commit with the same patch ID. This
   finds the note after a rebase or force-push that kept the change. It needs
   the commit's parent in the clone, so use `fetch-depth: 0` on the checkout.

To carry the note to the new commit on `git commit --amend` and `git rebase`,
run `git config notes.rewriteRef refs/notes/agent-strace`. The report names
the commit whose note was used and how many of the commits checked the note
names.

When the note says the tested code was the code in its commit, CI compares
that commit with the pull request's head. A pull request file that changed
since makes a `present` validation `partial`. A note without recorded code
state is used as before.

### Trust

The findings in a note were reported by the author's machine, not derived in
CI. The note is unsigned, and CI cannot re-check it against a trace. The
terminal text, the Markdown, the PR comment and the JSON all say so.

- A note can turn a check that fails with no session into a pass, for example
  under `--fail-on inconclusive --min-confidence low`.
- With `--ci-checks`, a note's `present` validation is checked against CI on
  the head commit: a red CI makes it `partial`. See
  [check test claims against CI](#check-test-claims-against-ci).
- The sessions in a note on the head commit count as observed in the
  [disclosure check](#disclosure). They can make that check fail, never pass.
- Anyone who can push the notes ref can write a note by hand. On a fork pull
  request, the fork's owner controls it.

If a required check should not accept the author's statement, set
`review-note: "false"`. See
[ADR-0017](https://github.com/Siddhant-K-code/agent-trace/blob/main/ADRs/0017-review-evidence-git-notes.md).

To check a note against the sessions on your machine:

```bash
agent-strace verify --note          # the note on HEAD
agent-strace verify --note abc1234  # the note on another commit
```

It reports each session as one of:

- `match`
- `extended`, with events added since publishing
- `differs`
- `missing`
- `unreadable`

It exits `1` unless every session is `match` or `extended`. It compares
event logs only and does not re-derive the findings.

If the push is rejected because another machine published first:

```bash
git fetch origin +refs/notes/agent-strace:refs/notes/origin-agent-strace
git notes --ref=agent-strace merge -s ours refs/notes/origin-agent-strace
git push origin refs/notes/agent-strace
```

Where both machines noted the same commit, `-s ours` keeps your note.

## Review PRs from Entire users

[Entire](https://github.com/entireio/cli) records agent sessions as git
checkpoints and links each commit to one with an `Entire-Checkpoint` trailer.
`review --entire` grades those sessions with the same five findings, with no
Entire account, no model and nothing for the contributor to install. It
reads the checkpoints from the clone with git.

In a local clone, fetch the pushed checkpoints, then review the pull request's
commits:

```bash
git fetch origin 'refs/entire/checkpoints/*:refs/entire/checkpoints/*'
agent-strace review --entire --commits origin/main..HEAD
```

A repository that keeps checkpoints on the `entire/checkpoints/v1` branch
needs no extra fetch after `git clone`: the remote-tracking
`origin/entire/checkpoints/v1` branch is read too. For a pull request from a
fork, fetch from the fork instead of `origin`.

In the [GitHub Action](#github-action), set `review-commits` and check out
with `fetch-depth: 0`. With
`review-fetch-agent-refs` at its default, `auto`, the Action fetches the
checkpoints that the trailers name from the pull request head repository,
including a fork. When a named checkpoint is in the clone, the check runs
with `--entire`. See [Evidence order](#evidence-order). On GitLab, the
[`agent-review` component](#gitlab-component) does the same.

A session linked by name, by branch or by the pull request's changed files
takes precedence, so a branch with agent-strace sessions is reviewed from
them. The details are in
[`review --entire`](commands.md#entire-checkpoints-in-review).

To use `share`, `cognitive-debt` or `health` on these sessions, copy them into
the trace store first:

```bash
agent-strace import --entire --commits origin/main..HEAD
```

A session already in the store, captured by hooks or imported from the agent's
transcript, is not imported twice. See
[`import --entire`](commands.md#entire-checkpoints).

To hand a reviewer the evidence for one session, write a packet from it:

```bash
agent-strace share <session-id> -o session.html
```

The packet says it came from an Entire checkpoint and names the checkpoint
and the commits. Values the checkpoint does not record show `not recorded`.
Files from the checkpoint's `files_touched` list are marked as listed, not
observed writes. See [`share`](commands.md#share).

What to expect:

- The reader reads each session's `metadata.json`, `prompt.txt` and compact
  `transcript.jsonl`. It never reads `full.jsonl`, the agent's native
  transcript. It scrubs the project root and home directories from every
  string and, unless redaction is turned off, runs agent-strace's secret
  redaction on it.
- Evidence health is `partial`, never `present`: a checkpoint is the session
  author's own record, read after the session. A good signature on it does not
  change that. See
  [Sessions read from a checkpoint](evidence-health.md#sessions-read-from-a-checkpoint).
- `review --entire` keeps the sessions in a temporary store that is removed
  after the run. The PR comment never quotes transcript text, and the Action
  never uploads the sessions.
- On a public repository, pushed checkpoints can be fetched by anyone. Entire
  says so when it is enabled.
- `review --entire` cannot be combined with `--publish-note`. With
  `--from-note`, the review note is read when no checkpoint session is.
- `review` does not run Entire's own review, which uses LLM reviewer agents.
  The two answer different questions and can run on the same pull request.
- A weekly [format drift check](capture-matrix.md#format-drift-check) reads
  the checkpoints that a pinned Entire release and the newest one write, so a
  change in Entire's checkpoint layout shows up before a reviewer meets it.

### Checkpoint signatures

Entire signs a checkpoint's commit when the author's git signs commits
(`commit.gpgsign`, `user.signingkey`, `gpg.format`). Signing is best-effort:
when it fails, Entire writes the commit unsigned. `review --entire` checks the
signature on each checkpoint it reads and reports one state per checkpoint:

| State | When |
|---|---|
| `signed_same_key` | A good signature by the key that signed the pull request's head commit |
| `signed_other_key` | A good signature, but not shown to be the head commit's key. The reason says why: the head is signed by another key, is unsigned, or could not be checked |
| `signed_unverifiable` | A signature that could not be checked here, for example because this machine lacks the public key, `gpg` or `ssh-keygen` is not installed, or the key has expired or been revoked |
| `bad_signature` | The signature does not match the commit: the checkpoint changed after it was signed |
| `unsigned` | The checkpoint's commit has no signature |
| `not_found` | The checkpoint is not in this clone |

The commit checked is the checkpoint ref's commit for the
`refs/entire/checkpoints/` refs. On the `entire/checkpoints/v1` branch it is
the last commit that changed the checkpoint's directory, not the branch head,
which can be a later commit by someone else. The head commit is picked as for
[`--ci-checks`](#check-test-claims-against-ci): the pull request head in a
pull request job, else the end of `--commits`, else `HEAD`.

git checks the signature with `gpg`, `gpgsm` or `ssh-keygen`, by its type,
using the clone's `gpg.*.program` settings. A good signature counts even when
the key is not trusted in the keyring or listed in
`gpg.ssh.allowedSignersFile`: the state says which key signed, not whether to
trust it. Keys are compared by fingerprint when git reports one for both
commits, else by key ID.

CI runners rarely hold the author's public key. In GitHub Actions, when git
cannot check a signature for lack of a key or program, `review` asks GitHub's
commits API for the commit's `verification` with `GITHUB_TOKEN` or `GH_TOKEN`,
which the [GitHub Action](#github-action) sets from `github-token`. When GitHub
says the signature is verified, the keys are compared as above and
`checked_by` is `github`. When GitHub says it does not match the commit, the
state is `bad_signature`. GitHub answers for a commit reachable only from
`refs/entire/` when the checkpoint was pushed to the repository the job runs
in. For a checkpoint only in a fork it may not, and the state stays
`signed_unverifiable` with GitHub's reason. Other CI systems have no fallback.

The states appear under `checkpoint_signatures` in `review --format json`,
with the keys [`health --format json`](commands.md#health) lists, in a
"Checkpoint signatures" section of the text and Markdown output, and so in the
PR comment. The Markdown lists the first 10 checkpoints and counts the rest by
state, so a long pull request does not push the comment past GitHub's size
limit; the text and JSON list every checkpoint. The change record's limits
name each state. Only `bad_signature` adds a warning line, for every
checkpoint, listed or not. No state changes a finding, the
threshold or the exit code, and Evidence health stays `partial`: a signature
shows who wrote the record, not that what it says is true.
[`health`](evidence-health.md#entire-checkpoints) reports the same states for
a session imported with `import --entire`.

## Sample comment section

Two linked sessions. The second edits a file after the first ran its checks.
In the PR comment, this section follows the `## agent-trace review` heading
with no heading of its own, and a collapsed **Session details** block with the
session table, flags, and replay commands follows it. `review --format
markdown` prints the same section under `## agent-trace reviewability`.

A finding that fails the threshold is marked ❌, with its status in bold and
`(fails)` after it. Otherwise the mark is ✅ for `present`, 🟡 for `partial`,
🟠 for `missing` and ⚪ for `inconclusive`.

```markdown
✅ Check: **pass**. No finding fails the threshold. Threshold fails on `missing` at `medium` or higher confidence (default).

**At a glance.**

- `3f9c2a71b0d4`: Claude Code session, 6 min 40 s. 2 turns. 14 tool calls. 1 step failed, then recovered.
- `8e1d5b6c4a20`: Claude Code session, 1 min 12 s. 1 turn. 3 tool calls. No failures recorded.

**Linked sessions**

- `3f9c2a71b0d4` (agent-trace session), linked by `branch`: session git branch matches the PR branch
- `8e1d5b6c4a20` (agent-trace session), linked by `branch`: session git branch matches the PR branch

| | Finding | Status | Confidence | Evidence |
|---|---|---|---|---|
| ✅ | Rationale | present | high | 3 prompts captured in 2 sessions. |
| 🟡 | Scope | partial | medium | 1 of 2 written files were named in a prompt or read in the session. Not named or read: `src/extra.py` |
| 🟡 | Validation | partial | medium | Last run: pytest passed, exit 0; ruff passed, exit 0. Files changed after the last run of: pytest \(1 file\), ruff \(1 file\). |
| ✅ | Stewardship | present | medium | 3 human turns, 1 after the first tool call, 0 approval decisions. Permission modes: default. |
| 🟡 | Evidence health | partial | high | Health: 2 partial \(claude\). Redaction: on. Linked by: branch. |

<details>
<summary>Where each finding comes from</summary>

- **Rationale**: user\_prompt events \(content not shown\)
- **Scope**: file and edit tool events, shell redirection targets, prompt path mentions, file reads, shell read targets
- **Validation**: shell tool calls and linked results inside the session \(not CI\)
- **Stewardship**: user\_prompt events, approval requests, recorded permission modes
- **Evidence health**: agent-strace health, capture matrix, session link

</details>

<details>
<summary>⚠️ What failed, then recovered: 1 step</summary>

| Step | Session | Turn | Started (UTC) | Exit code | Result |
|---|---|---|---|---|---|
| `Bash` | `3f9c2a71b0d4` | 1 | 10:02:41 | 1 | Recovered on a later try |

Error text is not shown here, as prompts and commands are not. Read it with `agent-strace replay <session>` where the trace is stored.

</details>

<details>
<summary>⚠️ The recording has gaps: 2 of 2 sessions</summary>

The trace is usable for review, but it may not hold everything the agent did. None of these gaps means the agent's work failed.

- `3f9c2a71b0d4`: The session end marker was not captured.
- `8e1d5b6c4a20`: The session end marker was not captured.

</details>

<details>
<summary>The sessions, at a glance: 3 turns, 17 tool calls</summary>

One row per turn: a prompt and the work after it.

**Session `3f9c2a71b0d4`**

| Turn | Started (UTC) | Took | Tool calls | Most used | Failed |
|---:|---|---:|---:|---|---:|
| 1 | 10:02 | 4 min 10 s | 11 | `Bash` 6, `Read` 3, `Edit` 2 | 1 |
| 2 | 10:06 | 2 min 30 s | 3 | `Bash` 2, `Edit` 1 |  |

**Session `8e1d5b6c4a20`**

| Turn | Started (UTC) | Took | Tool calls | Most used | Failed |
|---:|---|---:|---:|---|---:|
| 1 | 10:15 | 1 min 12 s | 3 | `Edit` 1, `Bash` 1, `Read` 1 |  |

</details>

<details>
<summary>Where the time went: tools ran for 1 min 05 s of 7 min 52 s</summary>

The rest is model time and waiting between prompts.

| Slowest steps | Session | Turn | Took |
|---|---|---:|---:|
| `Bash` | `3f9c2a71b0d4` | 1 | 31 s |
| `Bash` | `3f9c2a71b0d4` | 2 | 18 s |
| `Bash` | `8e1d5b6c4a20` | 1 | 9.2 s |

Tools used: `Bash` 9, `Read` 4, `Edit` 4.

</details>

**Artifacts**

- Evidence packet: `evidence-packet.html` in the [workflow artifact](https://github.com/OWNER/REPO/actions/runs/123/artifacts/456). Metadata only. Covers session `3f9c2a71b0d4` only (1 of 2 linked sessions).
- Cognitive debt: `unknown`, review coverage unknown. Unavailable, not a pass. (report only)
```

## Limits

- The paper is survey evidence about what reviewers say they want. It does not
  show that attaching this evidence changes review outcomes.
- The check reports captured evidence only. It does not claim complete
  capture. Providers differ; see the [capture matrix](capture-matrix.md).
- External evidence is read from the clone and the files given. Nothing is
  fetched, and a trailer alone does not show that the evidence behind it is
  complete.
- The disclosure check matches fixed phrases. It cannot tell whether a
  declaration is accurate, and a human-only change with no declaration and no
  evidence reads as `consistent`.
- A coverage report shows whether a changed file ran, not whether the
  changed lines did or whether any test checked them. A file with one
  executed line is covered.
- Validation is in-session only unless `--ci-checks` reads GitHub CI. Claims
  are found by fixed English phrases, so a claim worded another way is missed.
  Many hooks do not record exit codes. A run without one is read from the test
  runner's summary when one of the supported runners printed it, and is
  reported as unknown otherwise.
- Scope uses path matching against prompts and reads. A file can be in scope
  without being named, and the check will still report it as not named.
- File overlap matches path suffixes. A session whose working directory is
  outside the repository can match a file with the same relative path.
- Shell file writes are found only through redirection and `tee`, and shell
  reads only through the viewers listed above and `<`. Other shell commands
  that write or read files (`sed -i`, `cp`, `mv`, `grep`, scripts) are not
  seen in the command. A file they changed is listed only when the
  [working tree](#files-changed-with-no-recorded-write) was recorded, and a redirect in a command that failed still counts.
- Cognitive debt measures review coverage, not code quality.
- A review note's findings are reported by the author's machine. CI does not
  derive them, and the note is not signed.
- Output is deterministic. No LLM writes or summarizes any part of it.
